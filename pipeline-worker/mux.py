"""Mux helpers — build dub track, mix with original, mux with video (plan/009 T2.3).

The dub track is built from aligned wav clips placed at their start times.
We use ``anullsrc`` silence + ``adelay`` per clip + ``amix``. This keeps one
ffmpeg pass for dub+mix+mux when possible (T3.5).
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

from errors import MUX_FAILED, TransientError

FFMPEG_BIN = os.getenv("FFMPEG_BIN", "ffmpeg")
FFPROBE_BIN = os.getenv("FFPROBE_BIN", "ffprobe")


async def probe_duration(path: str | Path) -> float:
    import json

    proc = await asyncio.create_subprocess_exec(
        FFPROBE_BIN,
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, _ = await proc.communicate()
    data = json.loads(out.decode())
    return float(data.get("format", {}).get("duration") or 0)


async def build_dub_track(
    aligned_clips: list[tuple[Path, float]],  # (wav_path, slot_start_seconds)
    video_duration: float,
    out_path: str | Path,
) -> Path:
    """Build dub.wav by placing each clip on a silent track.

    Clips are laid out with a monotonic cursor (`start = max(slot_start,
    previous_clip_end)`) so two clips can never overlap — a clip that somehow
    overruns its slot pushes the next one, it never mixes over it. With align's
    exact-length fit, `start` equals `slot_start` and there is no drift.
    """
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(str(out_path) + ".tmp.wav")
    if not aligned_clips:
        # just silence
        proc = await asyncio.create_subprocess_exec(
            FFMPEG_BIN,
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"anullsrc=r=48000:cl=mono:d={video_duration:.3f}",
            "-c:a",
            "pcm_s16le",
            "-ar",
            "48000",
            "-ac",
            "1",
            str(tmp),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0:
            raise TransientError(MUX_FAILED, (stderr or b"").decode(errors="replace")[-600:])
        tmp.replace(out_path)
        return out_path

    # Input 0 is a silent track as long as the video; each clip is a further
    # input delayed to its start time, then everything is mixed with amix.
    # Probe every clip up front (concurrently) so we can compute an overlap-free
    # placement without blocking on ffprobe in the middle of filter building.
    durations = await asyncio.gather(*(probe_duration(wav) for wav, _ in aligned_clips))
    placements: list[tuple[Path, float]] = []
    cursor = 0.0
    for (wav, slot_start), dur in zip(aligned_clips, durations, strict=False):
        start = max(slot_start, cursor)
        placements.append((wav, start))
        cursor = start + (dur or 0.0)

    filter_parts = []
    cmd = [
        FFMPEG_BIN,
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"anullsrc=r=48000:cl=mono:d={video_duration:.3f}",
    ]
    for wav, _ in placements:
        cmd.extend(["-i", str(wav)])
    # [1:a]adelay=..[a1]; ...; [0:a][a1][a2]amix=inputs=N:normalize=0
    for idx, (_, start) in enumerate(placements, start=1):
        delay_ms = int(round(start * 1000))
        # adelay needs delay for each channel: 1 channel -> delay|delay
        filter_parts.append(f"[{idx}:a]adelay={delay_ms}|{delay_ms}[a{idx}]")
    # amix all
    amix_inputs = "".join(f"[a{idx}]" for idx in range(1, len(placements) + 1))
    n_inputs = len(placements) + 1
    filter_parts.append(
        f"[0:a]{amix_inputs}amix=inputs={n_inputs}"
        ":normalize=0:duration=longest:dropout_transition=0[dub]"
    )
    filter_complex = ";".join(filter_parts)
    cmd.extend(
        [
            "-filter_complex",
            filter_complex,
            "-map",
            "[dub]",
            "-c:a",
            "pcm_s16le",
            "-ar",
            "48000",
            "-ac",
            "1",
            str(tmp),
        ]
    )
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    _, stderr = await proc.communicate()
    if proc.returncode != 0:
        raise TransientError(MUX_FAILED, (stderr or b"").decode(errors="replace")[-800:])
    tmp.replace(out_path)
    return out_path


async def mix_and_mux(
    video_path: str | Path,
    dub_path: str | Path,
    out_path: str | Path,
    original_volume_db: int = -20,
    mute_original: bool = False,
) -> Path:
    """Mix dub with original audio (at -20dB) and mux with video.

    If ``mute_original`` is True, only dub is used. Otherwise:
        [0:a]volume=-20dB[orig];[orig][1:a]amix=inputs=2:normalize=0:duration=longest[mixed]
    Then loudnorm and mux -c:v copy -c:a aac -b:a 192k -movflags +faststart.
    """
    video_path, dub_path, out_path = Path(video_path), Path(dub_path), Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(str(out_path) + ".tmp.mp4")
    if mute_original:
        # just replace audio
        cmd = [
            FFMPEG_BIN,
            "-y",
            "-i",
            str(video_path),
            "-i",
            str(dub_path),
            "-filter_complex",
            "[1:a]loudnorm=I=-16:TP=-1.5:LRA=11[a]",
            "-map",
            "0:v",
            "-map",
            "[a]",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-movflags",
            "+faststart",
            "-map_metadata",
            "-1",
            "-map_chapters",
            "-1",
            str(tmp),
        ]
    else:
        # mix orig at volume + dub
        cmd = [
            FFMPEG_BIN,
            "-y",
            "-i",
            str(video_path),
            "-i",
            str(dub_path),
            "-filter_complex",
            f"[0:a]volume={original_volume_db}dB[orig];[orig][1:a]amix=inputs=2:normalize=0:duration=longest:dropout_transition=0[mixed];[mixed]loudnorm=I=-16:TP=-1.5:LRA=11[a]",
            "-map",
            "0:v",
            "-map",
            "[a]",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-movflags",
            "+faststart",
            "-map_metadata",
            "-1",
            "-map_chapters",
            "-1",
            str(tmp),
        ]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    _, stderr = await proc.communicate()
    if proc.returncode != 0:
        raise TransientError(MUX_FAILED, (stderr or b"").decode(errors="replace")[-800:])
    tmp.replace(out_path)
    return out_path


async def _video_fps(path: str | Path) -> float:
    """The video stream's frame rate (ffprobe ``avg_frame_rate``), 0 if unknown."""
    import json as _json

    proc = await asyncio.create_subprocess_exec(
        FFPROBE_BIN,
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=avg_frame_rate",
        str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, _ = await proc.communicate()
    try:
        rate = _json.loads(out.decode()).get("streams", [{}])[0].get("avg_frame_rate", "0/1")
        num, _, den = str(rate).partition("/")
        return float(num) / float(den) if float(den) else 0.0
    except Exception:
        return 0.0


def _atempo_chain(speed: float) -> str:
    """ffmpeg atempo per-filter range is 0.5-2.0; chain for values outside it."""
    if speed <= 0:
        speed = 1.0
    factors: list[float] = []
    remaining = speed
    while remaining > 2.0:
        factors.append(2.0)
        remaining /= 2.0
    while remaining < 0.5:
        factors.append(0.5)
        remaining /= 0.5
    factors.append(remaining)
    return ",".join(f"atempo={f:.4f}" for f in factors)


async def render_translated_video(
    video_path: str | Path,
    dub_path: str | Path,
    ass_path: str | Path | None,
    out_path: str | Path,
    *,
    blur_box: dict | None = None,
    watermark: str | None = None,
    original_volume_db: int = -20,
    mute_original: bool = False,
    subtitle_style: dict | None = None,
    slow_factor: float = 1.0,
    dub_speed: float = 1.0,
    flip_horizontal: bool = False,
) -> Path:
    """Single-pass render (plan/009 T3.5): blur old subs + burn new ASS + mix audio.

    Only one video encode. When ``ass_path`` is None no burn happens; when
    ``blur_box`` is None no blur happens. ``watermark`` is drawn last, moving
    diagonally across the frame (white, 40% opacity).

    ``slow_factor`` retimes the final output (``setpts=PTS*S``). ``dub_speed``
    tempo-changes the dub track (laid out on the base dub timeline) so it stays
    in sync when the user requests a faster/slower final output. Subtitles are
    burned on the source timeline and retimed by the final ``setpts``; the kept
    original audio (if any) is stretched with ``atempo`` to match.
    """
    video_path, dub_path, out_path = Path(video_path), Path(dub_path), Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(str(out_path) + ".tmp.mp4")

    parts: list[str] = []
    vlabel = "0:v"
    dims: dict | None = None

    if flip_horizontal:
        parts.append("[0:v]hflip[vflip]")
        vlabel = "vflip"

    # The whole render (blur, ASS burn, watermark) runs on the ORIGINAL timeline,
    # then `setpts` re-times the finished frames over the output clock. The retime
    # must be applied ONLY at the end: on this ffmpeg build the `overlay` filter
    # (used for the blur band) re-syncs to a CFR rate and, when fed already-
    # stretched timestamps, piles duplicate frames at EOF. Burning first keeps
    # regular timestamps inside overlay, and one final setpts preserves the frame
    # count. The ASS burn uses source-domain times via `write_ass(time_scale=1/S)`.

    if blur_box:
        dims = await _video_size(video_path)
        x, y, w, h = blur_box["x"], blur_box["y"], blur_box["w"], blur_box["h"]
        if dims:
            vw, vh = dims
            x = max(0, min(int(x), vw - 2))
            y = max(0, min(int(y), vh - 2))
            w = max(2, min(int(w), vw - x))
            h = max(2, min(int(h), vh - y))
            if flip_horizontal:
                # box was detected on the unflipped frame; mirror x after hflip
                x = vw - x - w
            # a too-short band makes boxblur impossible (radius must be < min(w,h)/2)
            # and would blur nothing anyway -> fall back to a default bottom band
            if h < 8 or w < 8:
                h = max(8, vh // 5)
                y = max(0, vh - h - max(2, vh // 20))
                w = vw
                x = 0
            # the OCR box can be far too tall, making the blur cover half the frame.
            # Cap the band height and anchor it to the box bottom (the text sits at
            # the bottom), so a tiny row of subtitles does not blur the whole video.
            max_blur_h = min(90, int(os.getenv("SUBTITLE_MAX_BLUR_HEIGHT", "90")))
            if h > max_blur_h:
                y += h - max_blur_h
                h = max_blur_h
                if y < 0:
                    y = 0
        # boxblur radius is bounded by min(w, h)/2; keep it valid for small crops
        radius = max(1, min(10, min(w, h) // 2 - 1))
        chroma = max(1, min(5, radius // 2)) if radius >= 2 else 1
        parts.append(
            f"[{vlabel}]crop={w}:{h}:{x}:{y},"
            f"boxblur=luma_radius={radius}:luma_power=2:chroma_radius={chroma}:chroma_power=2[bl];"
            f"[{vlabel}][bl]overlay={x}:{y}[vblur]"
        )
        vlabel = "vblur"

    if ass_path:
        # ass filter needs escaped path; use forward slashes and escape colons
        ass = str(Path(ass_path).resolve()).replace("\\", "/").replace(":", "\\:")
        parts.append(f"[{vlabel}]ass='{ass}'[vass]")
        vlabel = "vass"

    if watermark:
        if dims is None:
            dims = await _video_size(video_path)
        # _video_size returns a (width, height) tuple.
        vh = dims[1] if dims else 1080
        fs = max(22, min(48, int(vh * 0.04)))
        # drawtext reads the text from a file so no ffmpeg escaping is needed.
        wm_file = out_path.parent / "watermark.txt"
        wm_file.write_text(watermark, encoding="utf-8")
        wm = str(wm_file).replace("\\", "/").replace(":", "\\:")
        font = os.getenv("WATERMARK_FONT", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
        # White, 40% opacity, moving diagonally across the middle of the frame.
        parts.append(
            f"[{vlabel}]drawtext=fontfile={font}:textfile='{wm}':fontcolor=white@0.4:fontsize={fs}:"
            f"x='mod(t*W/9,W+tw)-tw':y='mod(t*H/12,H+th)-th'[wmv]"
        )
        vlabel = "wmv"

    # Retime the finished render LAST (see the note above): one final setpts over
    # already-burned frames preserves the frame count. Re-synchronize to the source
    # frame rate afterwards so the container is CFR — a VFR stream makes some
    # players stall early. `fps` must sit AFTER everything.
    if abs(slow_factor - 1.0) > 0.0001:
        fps = await _video_fps(video_path)
        if fps > 0.0:
            parts.append(f"[{vlabel}]setpts=PTS*{slow_factor:.4f},fps={fps:.6g}[vslow]")
        else:
            parts.append(f"[{vlabel}]setpts=PTS*{slow_factor:.4f}[vslow]")
        vlabel = "vslow"

    if not parts:
        # no video filters: copy video
        video_map = "0:v"
        vcodec = ["-c:v", "copy"]
    else:
        video_map = f"[{vlabel}]"
        vcodec = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p"]

    has_original_audio = await _has_audio(video_path)
    dub_in = "1:a"
    if abs(dub_speed - 1.0) > 0.0001:
        parts.append(f"[1:a]{_atempo_chain(dub_speed)}[dubt]")
        dub_in = "dubt"
    if mute_original or not has_original_audio:
        parts.append(f"[{dub_in}]loudnorm=I=-16:TP=-1.5:LRA=11[aout]")
    else:
        orig_chain = f"[0:a]volume={original_volume_db}dB[orig]"
        if abs(slow_factor - 1.0) > 0.0001:
            # Stretch the kept original audio with the retimed video (preserves pitch).
            orig_chain = (
                f"[0:a]{_atempo_chain(1.0 / slow_factor)},volume={original_volume_db}dB[orig]"
            )
        parts.append(orig_chain)
        parts.append(
            f"[orig][{dub_in}]amix=inputs=2:normalize=0:duration=longest:dropout_transition=0[mixed]"
        )
        parts.append("[mixed]loudnorm=I=-16:TP=-1.5:LRA=11[aout]")

    cmd = [FFMPEG_BIN, "-y", "-i", str(video_path), "-i", str(dub_path)]
    cmd += ["-filter_complex", ";".join(parts)]
    cmd += ["-map", video_map, "-map", "[aout]"]
    cmd += vcodec + ["-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart"]
    cmd += ["-map_metadata", "-1", "-map_chapters", "-1", str(tmp)]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    _, stderr = await proc.communicate()
    if proc.returncode != 0:
        raise TransientError(MUX_FAILED, (stderr or b"").decode(errors="replace")[-900:])
    tmp.replace(out_path)
    return out_path


async def _has_audio(path: str | Path) -> bool:
    import json

    proc = await asyncio.create_subprocess_exec(
        FFPROBE_BIN,
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_streams",
        str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, _ = await proc.communicate()
    try:
        data = json.loads(out.decode())
    except Exception:
        return False
    return any(s.get("codec_type") == "audio" for s in data.get("streams", []))


async def _video_size(path: str | Path) -> tuple[int, int] | None:
    import json

    proc = await asyncio.create_subprocess_exec(
        FFPROBE_BIN,
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_streams",
        str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, _ = await proc.communicate()
    try:
        data = json.loads(out.decode())
    except Exception:
        return None
    v = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), None)
    if not v:
        return None
    return int(v["width"]), int(v["height"])
