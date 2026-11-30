"""Subtitle handling — detect original box, blur it, render new ASS (plan/009 T3.2-T3.4).

Detection prefers OCR (EasyOCR), ported from the legacy video-translator-saas
worker: it samples the 5-15s window, runs EasyOCR's text detector, clusters
detections into vertical lines and keeps the first (top) line — so the real
subtitle row is found accurately, a second caption line is ignored, and
watermarks are filtered out. The cv2 contour heuristic is kept as a fallback
when EasyOCR is not installed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
from pathlib import Path

import cv2
import numpy as np
from errors import SUBTITLE_DETECT_FAILED, PermanentError, TransientError
from schemas import TranscriptionResult

logger = logging.getLogger("pipeline-worker.subtitles")

FFMPEG_BIN = os.getenv("FFMPEG_BIN", "ffmpeg")
FFPROBE_BIN = os.getenv("FFPROBE_BIN", "ffprobe")
SAMPLE_FPS = float(os.getenv("SUBTITLE_SAMPLE_FPS", "1"))
MAX_SAMPLES = int(os.getenv("SUBTITLE_MAX_SAMPLES", "30"))
STABLE_RATIO = float(os.getenv("SUBTITLE_STABLE_RATIO", "0.6"))
# How much of the frame height is scanned for subtitles (bottom/top half).
# 0.5 scans the whole half so bands sitting above the classic bottom-third strip
# are still found.
REGION_RATIO = float(os.getenv("SUBTITLE_REGION_RATIO", "0.5"))

# OCR scan window (seconds): start after the opening and stop early. Titles /
# intro cards at 0-5s are usually centered text, and detecting them made the
# blur land in the middle of the clip. Real subtitles already show by 5s.
OCR_START_SECONDS = float(os.getenv("SUBTITLE_OCR_START_SECONDS", "5"))
OCR_MAX_DURATION = float(os.getenv("SUBTITLE_OCR_MAX_DURATION", "15"))
OCR_INTERVAL = float(os.getenv("SUBTITLE_OCR_INTERVAL", "1"))
OCR_CONFIRM_SECONDS = float(os.getenv("SUBTITLE_OCR_CONFIRM_SECONDS", "2"))

# Vertical tolerance (px) when clustering detections into lines. Kept well
# below the gap between two caption lines so a two-line caption splits into two
# clusters and only the first line is used.
LINE_CLUSTER_PX = float(os.getenv("SUBTITLE_LINE_CLUSTER_PX", "24"))

# Upper bound (px) for the detected subtitle band height; shared with mux.py so
# the blur band and the box never disagree. Hard-capped at 90px: the blur should
# stay a narrow strip, not cover a large part of the frame.
MAX_BLUR_HEIGHT = min(90, int(os.getenv("SUBTITLE_MAX_BLUR_HEIGHT", "90")))

# Subtitle typography. Fontsize is in ASS px on the PlayRes canvas. Long
# segments are split into shorter cues, and each cue wraps onto at most a few
# lines, so a caption never stretches across the whole frame.
FONT_SIZE = int(os.getenv("SUBTITLE_FONT_SIZE", "24"))
MAX_LINE_CHARS = int(os.getenv("SUBTITLE_MAX_LINE_CHARS", "42"))
MAX_LINES = max(1, int(os.getenv("SUBTITLE_MAX_LINES", "2")))

_OCR_READER: object | None = None
_OCR_READER_LOCK = threading.Lock()


def _ocr_reader() -> object:
    """Lazily build (and cache) the EasyOCR reader. Heavy first call (model download)."""
    global _OCR_READER
    if _OCR_READER is not None:
        return _OCR_READER
    with _OCR_READER_LOCK:
        if _OCR_READER is None:
            import easyocr

            _OCR_READER = easyocr.Reader(
                ["en"],
                gpu=False,
                verbose=False,
                model_storage_directory=os.getenv("EASYOCR_MODEL_DIR") or None,
            )
    return _OCR_READER


# Fixed ASS v4+ syntax lines (long by nature; see write_ass).
_ASS_FORMAT_LINE = (  # noqa: E501
    "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
    "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
    "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding"
)
_ASS_EVENT_FORMAT_LINE = (  # noqa: E501
    "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"
)


async def _probe(path: str | Path) -> dict:
    proc = await asyncio.create_subprocess_exec(
        FFPROBE_BIN,
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, _ = await proc.communicate()
    data = json.loads(out.decode())
    video = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), None)
    if not video:
        raise PermanentError(SUBTITLE_DETECT_FAILED, "no video stream")
    return {
        "duration": float(data.get("format", {}).get("duration") or 0),
        "width": int(video["width"]),
        "height": int(video["height"]),
    }


def _scan_window(duration: float) -> tuple[float, float]:
    """Seconds range to sample: skip the opening, stop before the clip ends.

    Very short clips fall back to scanning from 0 so detection still has frames.
    """
    start = max(0.0, OCR_START_SECONDS)
    if duration and start >= duration - 1.0:
        start = 0.0
    end = OCR_MAX_DURATION
    if duration:
        end = min(end, duration)
    return start, max(start, end)


def _detect_boxes_in_frame(
    gray: np.ndarray, region_y: int, region_h: int, width: int
) -> list[tuple[int, int, int, int]]:
    """Find high-contrast subtitle-line blobs in the given region.

    Subtitle lines are wide and short. After thresholding and a wide horizontal
    closing, keep only wide-and-short blobs and reject full-width solid bars
    (letterbox edges / watermarks) and tiny specks.
    """
    region = gray[region_y : region_y + region_h, 0:width]
    if region.size == 0:
        return []
    # adaptive threshold to catch text on varying backgrounds
    thr = cv2.adaptiveThreshold(
        region, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY_INV, 31, 10
    )
    # wide kernel merges characters into solid horizontal line blobs
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (35, 5))
    morph = cv2.morphologyEx(thr, cv2.MORPH_CLOSE, kernel)
    contours, _ = cv2.findContours(morph, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    min_w = max(40, int(width * 0.15))
    max_h = max(12, int(region_h * 0.4))
    boxes: list[tuple[int, int, int, int]] = []
    for c in contours:
        x, y, w, h = cv2.boundingRect(c)
        if h < 10 or w < min_w:
            continue
        if h > max_h:
            continue
        if w > int(width * 0.98):
            continue
        if w * h < (width * region_h) * 0.004:
            continue
        boxes.append((x, y + region_y, w, h))
    return boxes


async def _detect_box_cv2(
    video_path: str | Path,
    position: str = "bottom",
) -> dict:
    """cv2 contour fallback. Returns {x,y,w,h,position,confidence}."""
    video_path = Path(video_path)
    info = await _probe(video_path)
    width, height = info["width"], info["height"]
    duration = info["duration"]

    if position == "top":
        region_y, region_h = 0, int(height * REGION_RATIO)
    else:
        region_h = max(8, int(height * REGION_RATIO))
        region_y, region_h = height - region_h, region_h

    # sample frames at SAMPLE_FPS (cap MAX_SAMPLES) via ffmpeg -> rawvideo gray.
    # Only the 5-15s window is decoded, so a title card at the start cannot be
    # mistaken for the subtitle row.
    start, end = _scan_window(duration)
    window = max(0.5, end - start)
    fps = min(SAMPLE_FPS, MAX_SAMPLES / window)
    fps = max(fps, 0.2)
    proc = await asyncio.create_subprocess_exec(
        FFMPEG_BIN,
        "-v",
        "quiet",
        "-ss",
        f"{start:.3f}",
        "-t",
        f"{window:.3f}",
        "-i",
        str(video_path),
        "-vf",
        f"fps={fps}",
        "-pix_fmt",
        "gray",
        "-f",
        "rawvideo",
        "-",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    raw, stderr = await proc.communicate()
    if proc.returncode != 0:
        raise TransientError(
            SUBTITLE_DETECT_FAILED, (stderr or b"").decode(errors="replace")[-500:]
        )
    frame_size = width * height
    n_frames = len(raw) // frame_size
    if n_frames == 0:
        raise PermanentError(SUBTITLE_DETECT_FAILED, "no frames sampled")

    # Vote on the vertical band (rounded y, h) across frames, then take the
    # horizontal extent (min x .. max right edge) wherever that band appeared,
    # so the blur covers the whole row even if the subtitle is centered/varies.
    bands: dict[tuple[int, int], dict[str, float]] = {}
    for i in range(n_frames):
        frame = np.frombuffer(raw[i * frame_size : (i + 1) * frame_size], dtype=np.uint8).reshape(
            height, width
        )
        for b in _detect_boxes_in_frame(frame, region_y, region_h, width):
            key = (round(b[1] / 10) * 10, round(b[3] / 5) * 5)
            acc = bands.setdefault(
                key, {"n": 0, "min_x": float(width), "max_rx": 0.0, "y": 0.0, "h": 0.0}
            )
            acc["n"] += 1
            acc["min_x"] = min(acc["min_x"], float(b[0]))
            acc["max_rx"] = max(acc["max_rx"], float(b[0] + b[2]))
            acc["y"] += b[1]
            acc["h"] += b[3]

    if not bands:
        # no text detected -> low confidence, caller falls back to default position
        return {
            "x": 0,
            "y": region_y,
            "w": width,
            "h": region_h,
            "position": position,
            "confidence": 0.0,
        }

    _, acc = max(bands.items(), key=lambda kv: kv[1]["n"])
    confidence = acc["n"] / n_frames
    y = int(acc["y"] / acc["n"])
    h = max(1, int(acc["h"] / acc["n"]))
    x = max(0, int(acc["min_x"]))
    w = max(1, int(acc["max_rx"]) - x)
    # clamp
    x = max(0, min(x, width - 1))
    y = max(0, min(y, height - 1))
    w = max(1, min(w, width - x))
    h = max(1, min(h, height - y, MAX_BLUR_HEIGHT))
    return {
        "x": x,
        "y": y,
        "w": w,
        "h": h,
        "position": position,
        "confidence": round(confidence, 3),
    }


def _pick_first_line(boxes: list[list[int]]) -> list[list[int]]:
    """Return the boxes of the top-most supported text line.

    A two-line caption produces two vertical clusters; only the first (top)
    line is kept, so the second line underneath is not blurred.
    """
    centers = [(b[2] + b[3]) / 2 for b in boxes]
    clusters: list[dict] = []
    for c in sorted(centers):
        placed = False
        for cl in clusters:
            if abs(c - cl["mean"]) <= LINE_CLUSTER_PX:
                cl["vals"].append(c)
                cl["mean"] = sum(cl["vals"]) / len(cl["vals"])
                placed = True
                break
        if not placed:
            clusters.append({"vals": [c], "mean": c})

    # Lines of one caption sit close together: take the top-most cluster within
    # a couple of line heights of the dominant line. Text farther above it is
    # unrelated (logo/watermark) and is ignored.
    dominant = max(clusters, key=lambda cl: len(cl["vals"]))
    heights = sorted(b[3] - b[2] for b in boxes)
    line_height = max(1, heights[len(heights) // 2])
    caption = [cl for cl in clusters if abs(cl["mean"] - dominant["mean"]) <= 2.5 * line_height]
    best = min(caption, key=lambda cl: cl["mean"])
    band_min = min(best["vals"])
    band_max = max(best["vals"])
    return [b for b in boxes if band_min - 10 <= (b[2] + b[3]) / 2 <= band_max + 10]


def _box_from_line(
    boxes: list[list[int]],
    width: int,
    height: int,
    position: str,
    padding: int = 10,
) -> dict:
    """Tight blur box around one detected caption line.

    The width follows the detected text extent (plus a small pad) instead of a
    fixed percentage of the frame, so a short line does not blur a wide strip.
    The height is capped at ``MAX_BLUR_HEIGHT`` and anchored to the line bottom,
    so a tall detection keeps the actual caption row inside the band.
    """
    arr = np.asarray(boxes, dtype=int)
    line_left = max(0, int(arr[:, 0].min()) - padding)
    line_right = min(width, int(arr[:, 1].max()) + padding)
    line_top = max(0, int(arr[:, 2].min()) - padding)
    line_bottom = min(height, int(arr[:, 3].max()) + padding)

    result_x = line_left
    result_w = max(1, line_right - line_left)
    result_h = min(MAX_BLUR_HEIGHT, max(1, line_bottom - line_top), max(1, height))
    result_y = max(0, line_bottom - result_h)
    result_y = min(result_y, max(0, height - result_h))
    return {
        "x": result_x,
        "y": result_y,
        "w": result_w,
        "h": result_h,
        "position": position,
        "confidence": 0.9,
    }


def _detect_with_easyocr(video_path: Path, position: str) -> dict | None:
    """OCR-based detection, ported from the legacy video-translator-saas worker.

    Samples frames every ``OCR_INTERVAL`` seconds inside the 5-15s window,
    runs EasyOCR's text detector on the top/bottom region, clusters the detected
    boxes into vertical lines and keeps the first (top) line — so a two-line
    caption only blurs its first row and watermarks/one-off text are ignored.
    Returns None when no subtitle text is found.
    """
    reader = _ocr_reader()
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        raise TransientError(SUBTITLE_DETECT_FAILED, "cannot open video for OCR")

    all_boxes: list[list[int]] = []
    first_detect_frame: int | None = None
    try:
        fps = cap.get(cv2.CAP_PROP_FPS)
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        if width == 0 or height == 0 or fps == 0:
            raise TransientError(SUBTITLE_DETECT_FAILED, "cannot determine video dims for OCR")

        duration = total_frames / fps
        scan_start, scan_end = _scan_window(duration)
        sample_count = min(total_frames, int(fps * scan_end))
        sample_start = min(sample_count, int(fps * scan_start))
        step = max(1, int(fps * OCR_INTERVAL))
        region_h = max(8, int(height * REGION_RATIO))

        for frame_idx in range(sample_start, sample_count, step):
            cap.set(cv2.CAP_PROP_POS_FRAMES, frame_idx)
            ok, frame = cap.read()
            if not ok or frame is None:
                continue
            h, w, _ = frame.shape
            if position == "top":
                crop_y = 0
            else:
                crop_y = h - region_h
            region = frame[crop_y : crop_y + region_h, 0:w]

            detections = reader.detect(region)
            boxes = detections[0] if detections else None
            frame_has_text = False
            if boxes is not None and len(boxes) > 0 and boxes[0] is not None:
                for box in boxes[0]:
                    if box is None or len(box) < 4:
                        continue
                    x_min, x_max, y_min, y_max = box[0], box[1], box[2], box[3]
                    bw = x_max - x_min
                    bh = y_max - y_min
                    # Reject tiny fragments (logos, specks) that are not readable text.
                    if bw < 30 or bh < 10:
                        continue
                    frame_has_text = True
                    all_boxes.append(
                        [int(x_min), int(x_max), int(y_min + crop_y), int(y_max + crop_y)]
                    )

            if frame_has_text and first_detect_frame is None:
                first_detect_frame = frame_idx
            # Adaptive stop: once detected, scan `confirm_seconds` more then stop.
            if first_detect_frame is not None:
                elapsed = (frame_idx - first_detect_frame) / fps
                if elapsed >= OCR_CONFIRM_SECONDS:
                    break
    finally:
        cap.release()

    if not all_boxes:
        return None

    # Keep only the first (top) subtitle line; a second line is not blurred.
    best_boxes = _pick_first_line(all_boxes)

    box = _box_from_line(best_boxes, width, height, position)
    logger.info(
        "OCR subtitle region: x=%d y=%d w=%d h=%d (first line: %d detections, %d total)",
        box["x"],
        box["y"],
        box["w"],
        box["h"],
        len(best_boxes),
        len(all_boxes),
    )
    return box


async def detect_subtitle_box(
    video_path: str | Path,
    position: str = "bottom",
    work_dir: str | Path | None = None,
) -> dict:
    """Detect the original subtitle box. Returns {x,y,w,h,position,confidence}.

    Prefers OCR (EasyOCR); falls back to the cv2 contour heuristic when OCR is
    unavailable. ``confidence`` < 0.3 makes the caller skip the blur.
    """
    video_path = Path(video_path)
    try:
        box = await asyncio.to_thread(_detect_with_easyocr, video_path, position)
        if box is not None:
            return box
        logger.warning("OCR found no subtitle line; falling back to cv2 heuristic")
    except Exception as exc:
        logger.warning("OCR detection unavailable (%s); falling back to cv2", exc)
    return await _detect_box_cv2(video_path, position)


def default_box(width: int, height: int, position: str = "bottom") -> dict:
    """Fallback when detection confidence is low: a band at the bottom (or top)."""
    h = height // 5
    y = (height - h - int(height * 0.05)) if position != "top" else int(height * 0.05)
    return {"x": 0, "y": y, "w": width, "h": h, "position": position, "confidence": 0.0}


def _ass_color(rgb: tuple[int, int, int]) -> str:
    r, g, b = rgb
    return f"&H00{b:02X}{g:02X}{r:02X}"


def _ass_time(seconds: float) -> str:
    cs = int(round(seconds * 100))
    h, rem = divmod(cs, 360000)
    m, rem = divmod(rem, 6000)
    s, cs = divmod(rem, 100)
    return f"{h:d}:{m:02d}:{s:02d}.{cs:02d}"


def _split_words(text: str, max_chars: int) -> list[str]:
    """Break text on spaces into chunks no longer than ``max_chars``.

    A single word longer than the limit is kept intact (it cannot be broken on
    a space), but every other chunk stays within the limit.
    """
    words = " ".join(text.split()).split(" ")
    chunks: list[str] = []
    current = ""
    for word in words:
        if not word:
            continue
        candidate = f"{current} {word}".strip()
        if current and len(candidate) > max_chars:
            chunks.append(current)
            current = word
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks or [""]


def _wrap_text(text: str, max_chars: int) -> str:
    """Wrap text into ASS lines (``\\N``) no longer than ``max_chars``."""
    return "\\N".join(_split_words(text, max_chars))


def write_ass(
    result: TranscriptionResult,
    box: dict,
    out_path: str | Path,
    *,
    width: int,
    height: int,
    style: dict | None = None,
    time_scale: float = 1.0,
) -> Path:
    """Render new subtitles as ASS, positioned inside ``box``.

    ``time_scale`` maps the segment times to the frame domain the burn runs in.
    With video slowdown the burn happens BEFORE ``setpts`` (so overlay does not
    duplicate frames), so pass the reciprocal of the slow factor (1/S) here —
    the final ``setpts=PTS*S`` then puts the subtitles back on the output clock.
    """
    style = style or {}
    font = style.get("font", "Arial")
    # Fixed default (24px). An explicit "size" in subtitle_style or the
    # SUBTITLE_FONT_SIZE env still wins.
    size = int(style.get("size", 0)) or FONT_SIZE
    color = (
        _ass_color((255, 255, 255))
        if style.get("color", "white") == "white"
        else _ass_color((255, 255, 0))
    )
    # A thin outline at small sizes; 2px would swallow a 24px glyph.
    outline = int(style.get("outline", 1 if size <= 24 else 2))

    # ASS alignment 2 = bottom-center; place at the box bottom
    box_bottom = box["y"] + box["h"]
    margin_v = max(10, height - box_bottom + 10)
    align = 2
    # The Format/Style lines are fixed ASS syntax and legitimately exceed the
    # line length limit, so they are excluded from linting.
    style_line = (
        f"Style: Default,{font},{size},{color},&H000000FF,&H00000000,&H64000000,"
        f"0,0,0,0,100,100,0,0,1,{outline},1,{align},10,10,{margin_v},1"
    )
    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        f"PlayResX: {width}\n"
        f"PlayResY: {height}\n"
        "WrapStyle: 0\n"
        "ScaledBorderAndShadow: yes\n"
        "\n"
        "[V4+ Styles]\n"
        f"{_ASS_FORMAT_LINE}\n"
        f"{style_line}\n"
        "\n"
        "[Events]\n"
        f"{_ASS_EVENT_FORMAT_LINE}\n"
    )
    lines = []
    cue_limit = max(1, MAX_LINE_CHARS * MAX_LINES)
    for seg in result.segments:
        text = " ".join(seg.target_text.split())
        if not text:
            continue
        # Long segments are split into shorter cues over the same time span, so
        # the caption does not cover the whole screen for its entire duration.
        chunks = _split_words(text, cue_limit)
        total = sum(len(chunk) for chunk in chunks) or 1
        duration = max(0.0, seg.end - seg.start)
        cursor = seg.start
        for idx, chunk in enumerate(chunks):
            share = duration * len(chunk) / total
            start = cursor
            end = seg.end if idx == len(chunks) - 1 else cursor + share
            cursor = end
            lines.append(
                f"Dialogue: 0,{_ass_time(start * time_scale)},{_ass_time(end * time_scale)},"
                f"Default,,0,0,0,,{_wrap_text(chunk, MAX_LINE_CHARS)}"
            )
    out_path = Path(out_path)
    tmp = Path(str(out_path) + ".tmp")
    tmp.write_text(header + "\n".join(lines) + "\n", encoding="utf-8")
    tmp.replace(out_path)
    return out_path
