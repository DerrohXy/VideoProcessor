#!/usr/bin/env python3
"""
video_processor.py
==================

Probe a video file, then produce web-friendly (HTML5) renditions, extracted
subtitle files and extracted audio files next to it.

Required external tools (must be on PATH)
-----------------------------------------
* ffmpeg   (>= 4.2 recommended, built with libx264 and the native aac encoder)
* ffprobe  (ships with ffmpeg)

Install:
    Ubuntu/Debian : sudo apt install ffmpeg
    macOS (brew)  : brew install ffmpeg
    Windows       : winget install Gyan.FFmpeg   (or choco install ffmpeg)

Python: 3.9+, standard library only.

Output layout (inside the video's directory, or `output_dir` if given)
----------------------------------------------------------------------
    <video dir>/
        movie.mkv                      <- untouched original
        videos/    movie_1080p.mp4, movie_720p.mp4, movie_480p.mp4 ...
        subtitles/ movie.01.eng.vtt ...
        audios/    movie.audio01.eng.m4a ...
        metadata.json                  <- (optional) copy of returned metadata

Usage
-----
    from video_processor import process_video
    meta = process_video("/data/movie.mkv")                       # all lower resolutions
    meta = process_video("/data/movie.mkv", resolutions=[720, "360p"])
    print(meta.to_dict())

    # CLI
    python video_processor.py /data/movie.mkv -r 720p 480p
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import subprocess
from dataclasses import asdict, dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Union

__all__ = [
    "process_video",
    "probe_video",
    "VideoMetadata",
    "VideoProcessingError",
    "STANDARD_RESOLUTIONS",
]

log = logging.getLogger("video_processor")

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #

#: Resolution ladder (by height, in pixels).
STANDARD_RESOLUTIONS = (144, 240, 360, 480, 720, 1080, 1440, 2160)

#: Subtitle codecs that are images (cannot be converted to text without OCR).
BITMAP_SUBTITLE_CODECS = {
    "hdmv_pgs_subtitle",
    "dvd_subtitle",
    "dvb_subtitle",
    "dvb_teletext",
    "xsub",
}

#: Audio codecs that browsers play natively, mapped to (extension, extra ffmpeg args).
BROWSER_AUDIO_COPY = {
    "aac": ".m4a",
    "mp3": ".mp3",
    "flac": ".flac",
    "opus": ".opus",
    "vorbis": ".ogg",
}

ProgressCallback = Callable[[str, str], None]  # (stage, message)
Resolution = Union[int, str]


class VideoProcessingError(RuntimeError):
    """Raised when probing or an ffmpeg step fails."""


# --------------------------------------------------------------------------- #
# Metadata model
# --------------------------------------------------------------------------- #


@dataclass
class VideoTrack:
    index: int
    codec: Optional[str] = None
    codec_long_name: Optional[str] = None
    profile: Optional[str] = None
    pix_fmt: Optional[str] = None
    width: Optional[int] = None
    height: Optional[int] = None
    fps: Optional[float] = None
    bit_rate: Optional[int] = None
    bit_depth: Optional[int] = None
    color_space: Optional[str] = None
    color_transfer: Optional[str] = None
    color_primaries: Optional[str] = None
    is_hdr: bool = False
    rotation: int = 0
    language: Optional[str] = None
    title: Optional[str] = None
    is_default: bool = False
    html5_compatible: bool = False


@dataclass
class AudioTrack:
    index: int
    codec: Optional[str] = None
    codec_long_name: Optional[str] = None
    profile: Optional[str] = None
    channels: Optional[int] = None
    channel_layout: Optional[str] = None
    sample_rate: Optional[int] = None
    bit_rate: Optional[int] = None
    language: Optional[str] = None
    title: Optional[str] = None
    is_default: bool = False
    html5_compatible: bool = False
    output_file: Optional[str] = None


@dataclass
class SubtitleTrack:
    index: int
    codec: Optional[str] = None
    language: Optional[str] = None
    title: Optional[str] = None
    is_default: bool = False
    is_forced: bool = False
    is_text_based: bool = True
    output_file: Optional[str] = None
    text: Optional[str] = None  # WebVTT / SRT contents (if requested)
    error: Optional[str] = None


@dataclass
class VideoMetadata:
    source_path: str
    filename: str
    container: Optional[str] = None
    container_long_name: Optional[str] = None
    size_bytes: Optional[int] = None
    duration_seconds: Optional[float] = None
    duration_formatted: Optional[str] = None
    overall_bit_rate: Optional[int] = None
    width: Optional[int] = None  # display width (rotation applied)
    height: Optional[int] = None  # display height (rotation applied)
    resolution_label: Optional[str] = None  # e.g. "1080p"
    aspect_ratio: Optional[str] = None
    fps: Optional[float] = None
    video_tracks: List[VideoTrack] = field(default_factory=list)
    audio_tracks: List[AudioTrack] = field(default_factory=list)
    subtitle_tracks: List[SubtitleTrack] = field(default_factory=list)
    chapters: List[Dict[str, Any]] = field(default_factory=list)
    tags: Dict[str, str] = field(default_factory=dict)
    # Generated artefacts
    output_dir: Optional[str] = None
    generated_videos: Dict[str, str] = field(default_factory=dict)  # label -> path
    skipped_resolutions: Dict[str, str] = field(default_factory=dict)  # label -> reason
    warnings: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def to_json(self, **kwargs: Any) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, **kwargs)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _require_tools() -> Dict[str, str]:
    paths = {}
    missing = []
    for tool in ("ffmpeg", "ffprobe"):
        found = shutil.which(tool)
        if found:
            paths[tool] = found
        else:
            missing.append(tool)
    if missing:
        raise VideoProcessingError(
            f"Required tool(s) not found on PATH: {', '.join(missing)}. "
            "Install FFmpeg (e.g. `sudo apt install ffmpeg` / `brew install ffmpeg`)."
        )
    return paths


def _run(cmd: Sequence[str]) -> subprocess.CompletedProcess:
    log.debug("Running: %s", " ".join(cmd))
    proc = subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace"
    )
    if proc.returncode != 0:
        raise VideoProcessingError(
            f"Command failed ({proc.returncode}): {' '.join(cmd)}\n{proc.stderr.strip()}"
        )
    return proc


def _int(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _float(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _fps(rate: Optional[str]) -> Optional[float]:
    if not rate or rate in ("0/0", "N/A"):
        return None
    try:
        return round(float(Fraction(rate)), 3)
    except (ValueError, ZeroDivisionError):
        return None


def _format_duration(seconds: Optional[float]) -> Optional[str]:
    if seconds is None:
        return None
    total_ms = int(round(seconds * 1000))
    h, rem = divmod(total_ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def _slug(text: Optional[str], default: str = "und") -> str:
    if not text:
        return default
    return re.sub(r"[^A-Za-z0-9_-]+", "_", text).strip("_") or default


def _even(n: float) -> int:
    n = int(round(n))
    return max(2, n + (n % 2))


def _effective_height(width: int, height: int) -> int:
    """Height used to classify a video (handles cinematic letterboxed aspect ratios)."""
    return max(height, int(round(width * 9 / 16)))


def _label_for(width: int, height: int) -> str:
    eff = _effective_height(width, height)
    candidates = [r for r in STANDARD_RESOLUTIONS if r <= eff]
    return f"{candidates[-1] if candidates else eff}p"


def _parse_resolution(value: Resolution) -> int:
    if isinstance(value, int):
        return value
    match = re.fullmatch(r"\s*(\d{3,4}|\d{2,4})\s*p?\s*", str(value), re.IGNORECASE)
    if not match:
        raise ValueError(f"Invalid resolution: {value!r} (use e.g. 720, '720p')")
    return int(match.group(1))


def _rotation(stream: Dict[str, Any]) -> int:
    rot = None
    for sd in stream.get("side_data_list", []) or []:
        if "rotation" in sd:
            rot = sd["rotation"]
    if rot is None:
        rot = (stream.get("tags") or {}).get("rotate")
    rot = _int(rot) or 0
    return rot % 360


def _bit_depth(stream: Dict[str, Any]) -> Optional[int]:
    depth = _int(stream.get("bits_per_raw_sample"))
    if depth:
        return depth
    pix = stream.get("pix_fmt") or ""
    m = re.search(r"p(\d{2})(?:le|be)?$", pix)
    return int(m.group(1)) if m else (8 if pix else None)


# --------------------------------------------------------------------------- #
# Probing
# --------------------------------------------------------------------------- #


def probe_video(video_path: Union[str, os.PathLike]) -> VideoMetadata:
    """Run ffprobe and return a populated :class:`VideoMetadata` (no files written)."""
    tools = _require_tools()
    path = Path(video_path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"Video file not found: {path}")

    proc = _run(
        [
            tools["ffprobe"],
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            "-show_chapters",
            str(path),
        ]
    )
    data = json.loads(proc.stdout)
    fmt = data.get("format", {})
    streams = data.get("streams", [])

    meta = VideoMetadata(source_path=str(path), filename=path.name)
    meta.container = fmt.get("format_name")
    meta.container_long_name = fmt.get("format_long_name")
    meta.size_bytes = _int(fmt.get("size")) or path.stat().st_size
    meta.duration_seconds = _float(fmt.get("duration"))
    meta.overall_bit_rate = _int(fmt.get("bit_rate"))
    meta.tags = {k: str(v) for k, v in (fmt.get("tags") or {}).items()}

    for st in streams:
        ctype = st.get("codec_type")
        tags = st.get("tags") or {}
        disp = st.get("disposition") or {}
        lang = tags.get("language")
        lang = None if lang in (None, "und") else lang
        title = tags.get("title")

        if ctype == "video":
            if disp.get("attached_pic"):  # cover art, not a real video track
                continue
            rot = _rotation(st)
            codec = st.get("codec_name")
            transfer = st.get("color_transfer")
            vt = VideoTrack(
                index=st["index"],
                codec=codec,
                codec_long_name=st.get("codec_long_name"),
                profile=st.get("profile"),
                pix_fmt=st.get("pix_fmt"),
                width=_int(st.get("width")),
                height=_int(st.get("height")),
                fps=_fps(st.get("avg_frame_rate")) or _fps(st.get("r_frame_rate")),
                bit_rate=_int(st.get("bit_rate")),
                bit_depth=_bit_depth(st),
                color_space=st.get("color_space"),
                color_transfer=transfer,
                color_primaries=st.get("color_primaries"),
                is_hdr=transfer in ("smpte2084", "arib-std-b67"),
                rotation=rot,
                language=lang,
                title=title,
                is_default=bool(disp.get("default")),
                html5_compatible=(codec == "h264" and st.get("pix_fmt") == "yuv420p"),
            )
            meta.video_tracks.append(vt)

            # Duration fallback from stream
            if meta.duration_seconds is None:
                meta.duration_seconds = _float(st.get("duration"))

        elif ctype == "audio":
            codec = st.get("codec_name")
            meta.audio_tracks.append(
                AudioTrack(
                    index=st["index"],
                    codec=codec,
                    codec_long_name=st.get("codec_long_name"),
                    profile=st.get("profile"),
                    channels=_int(st.get("channels")),
                    channel_layout=st.get("channel_layout"),
                    sample_rate=_int(st.get("sample_rate")),
                    bit_rate=_int(st.get("bit_rate")),
                    language=lang,
                    title=title,
                    is_default=bool(disp.get("default")),
                    html5_compatible=codec in BROWSER_AUDIO_COPY,
                )
            )

        elif ctype == "subtitle":
            codec = st.get("codec_name")
            meta.subtitle_tracks.append(
                SubtitleTrack(
                    index=st["index"],
                    codec=codec,
                    language=lang,
                    title=title,
                    is_default=bool(disp.get("default")),
                    is_forced=bool(disp.get("forced")),
                    is_text_based=codec not in BITMAP_SUBTITLE_CODECS,
                )
            )

    for ch in data.get("chapters", []):
        meta.chapters.append(
            {
                "id": ch.get("id"),
                "start": _float(ch.get("start_time")),
                "end": _float(ch.get("end_time")),
                "title": (ch.get("tags") or {}).get("title"),
            }
        )

    meta.duration_formatted = _format_duration(meta.duration_seconds)

    if meta.video_tracks:
        primary = meta.video_tracks[0]
        w, h = primary.width or 0, primary.height or 0
        if primary.rotation in (90, 270):
            w, h = h, w
        meta.width, meta.height = w or None, h or None
        meta.fps = primary.fps
        if w and h:
            meta.resolution_label = _label_for(w, h)
            ratio = Fraction(w, h).limit_denominator(100)
            meta.aspect_ratio = f"{ratio.numerator}:{ratio.denominator}"

    return meta


# --------------------------------------------------------------------------- #
# Processing steps
# --------------------------------------------------------------------------- #


def _plan_resolutions(
    meta: VideoMetadata, requested: Optional[Iterable[Resolution]]
) -> List[int]:
    """Return the list of target heights (ladder rungs) strictly below the original."""
    assert meta.width and meta.height
    original_rung = int(meta.resolution_label[:-1])  # type: ignore[index]

    if requested is None:
        return [r for r in STANDARD_RESOLUTIONS if r < original_rung]

    plan: List[int] = []
    for item in requested:
        rung = _parse_resolution(item)
        if rung == original_rung:
            continue  # original always produced
        if rung > original_rung:
            meta.skipped_resolutions[f"{rung}p"] = (
                f"larger than source ({meta.resolution_label}); upscaling not performed"
            )
            continue
        if rung not in plan:
            plan.append(rung)
    return sorted(plan, reverse=True)


def _transcode_rendition(
    ffmpeg: str,
    meta: VideoMetadata,
    out_path: Path,
    target_rung: Optional[int],
    crf: int,
    preset: str,
    audio_bitrate: str,
    overwrite: bool,
) -> None:
    """Create one MP4 rendition. `target_rung=None` means original resolution."""
    if out_path.exists() and not overwrite:
        log.info("Skipping existing file: %s", out_path)
        return

    vt = meta.video_tracks[0]
    tmp_path = out_path.with_name(out_path.stem + ".partial.mp4")

    cmd = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-i",
        meta.source_path,
        "-map",
        f"0:{vt.index}",
    ]
    for a in meta.audio_tracks:
        cmd += ["-map", f"0:{a.index}"]

    # --- video ---
    if target_rung is None and vt.html5_compatible:
        cmd += ["-c:v", "copy"]  # already H.264/yuv420p: no re-encode needed
    else:
        vf = []
        if target_rung is not None:
            eff = _effective_height(meta.width, meta.height)  # type: ignore[arg-type]
            factor = target_rung / eff
            vf.append(f"scale={_even(meta.width * factor)}:{_even(meta.height * factor)}:flags=lanczos")  # type: ignore[operator]
        if vt.is_hdr:
            # Tone-map HDR to SDR so colours look right in browsers (needs zscale/tonemap filters).
            vf.append(
                "zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
                "tonemap=tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv"
            )
        vf.append("format=yuv420p")
        cmd += [
            "-vf",
            ",".join(vf),
            "-c:v",
            "libx264",
            "-preset",
            preset,
            "-crf",
            str(crf),
            "-profile:v",
            "high",
            "-pix_fmt",
            "yuv420p",
        ]

    # --- audio (per track: copy AAC, otherwise encode to AAC) ---
    for i, a in enumerate(meta.audio_tracks):
        if a.codec == "aac":
            cmd += [f"-c:a:{i}", "copy"]
        else:
            cmd += [f"-c:a:{i}", "aac", f"-b:a:{i}", audio_bitrate]

    cmd += [
        "-sn",
        "-dn",
        "-map_metadata",
        "0",
        "-map_chapters",
        "0",
        "-movflags",
        "+faststart",
        "-f",
        "mp4",
        str(tmp_path),
    ]

    try:
        _run(cmd)
        os.replace(tmp_path, out_path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink()


def _extract_subtitles(
    ffmpeg: str,
    meta: VideoMetadata,
    out_dir: Path,
    fmt: str,
    include_text: bool,
    overwrite: bool,
) -> None:
    stem = Path(meta.filename).stem
    codec_arg = {"vtt": "webvtt", "srt": "srt"}[fmt]
    for n, sub in enumerate(meta.subtitle_tracks, start=1):
        if not sub.is_text_based:
            sub.error = f"Bitmap subtitle ({sub.codec}); cannot be converted to text without OCR."
            meta.warnings.append(f"Subtitle #{sub.index}: {sub.error}")
            continue

        out_path = out_dir / f"{stem}.{n:02d}.{_slug(sub.language)}.{fmt}"
        try:
            if overwrite or not out_path.exists():
                _run(
                    [
                        ffmpeg,
                        "-hide_banner",
                        "-nostdin",
                        "-loglevel",
                        "error",
                        "-y",
                        "-i",
                        meta.source_path,
                        "-map",
                        f"0:{sub.index}",
                        "-c:s",
                        codec_arg,
                        str(out_path),
                    ]
                )
            sub.output_file = str(out_path)
            if include_text:
                sub.text = out_path.read_text(encoding="utf-8", errors="replace")
        except VideoProcessingError as exc:
            sub.error = str(exc)
            meta.warnings.append(f"Subtitle #{sub.index} extraction failed: {exc}")


def _extract_audios(
    ffmpeg: str,
    meta: VideoMetadata,
    out_dir: Path,
    audio_bitrate: str,
    overwrite: bool,
) -> None:
    stem = Path(meta.filename).stem
    for n, a in enumerate(meta.audio_tracks, start=1):
        base = f"{stem}.audio{n:02d}.{_slug(a.language)}"
        if a.codec in BROWSER_AUDIO_COPY:
            out_path = out_dir / (base + BROWSER_AUDIO_COPY[a.codec])
            codec_args = ["-c:a", "copy"]
        else:  # ac3, eac3, dts, truehd, ... -> AAC in .m4a
            out_path = out_dir / (base + ".m4a")
            codec_args = ["-c:a", "aac", "-b:a", audio_bitrate]

        try:
            if overwrite or not out_path.exists():
                _run(
                    [
                        ffmpeg,
                        "-hide_banner",
                        "-nostdin",
                        "-loglevel",
                        "error",
                        "-y",
                        "-i",
                        meta.source_path,
                        "-map",
                        f"0:{a.index}",
                        "-vn",
                        "-sn",
                        *codec_args,
                        str(out_path),
                    ]
                )
            a.output_file = str(out_path)
        except VideoProcessingError as exc:
            meta.warnings.append(f"Audio #{a.index} extraction failed: {exc}")


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #


def process_video(
    video_path: Union[str, os.PathLike],
    resolutions: Optional[Iterable[Resolution]] = None,
    *,
    output_dir: Optional[Union[str, os.PathLike]] = None,
    subtitle_format: str = "vtt",
    include_subtitle_text: bool = True,
    crf: int = 23,
    preset: str = "medium",
    audio_bitrate: str = "128k",
    overwrite: bool = False,
    write_metadata_json: bool = True,
    progress: Optional[ProgressCallback] = None,
) -> VideoMetadata:
    """
    Probe a video, then generate /videos, /subtitles and /audios next to it.

    Parameters
    ----------
    video_path : path to the source video.
    resolutions : optional iterable of target resolutions (e.g. ``[720, "480p"]``).
        If omitted, every standard resolution below the source's is generated.
        Values >= the source resolution are ignored (the original is always
        produced; no upscaling).
    output_dir : base directory for the three sub-directories. Defaults to the
        video's own directory.
    subtitle_format : ``"vtt"`` (default, HTML5 <track> compatible) or ``"srt"``.
    include_subtitle_text : embed each subtitle's text in the returned metadata.
    crf, preset : libx264 quality (lower crf = better) and speed settings.
    audio_bitrate : bitrate used whenever audio must be re-encoded to AAC.
    overwrite : regenerate outputs even if they already exist.
    write_metadata_json : also save ``metadata.json`` in the base directory.
    progress : optional ``callback(stage, message)`` for UI/progress reporting.

    Returns
    -------
    VideoMetadata  (call ``.to_dict()`` / ``.to_json()`` for plain data)

    Notes
    -----
    * Only the first video track is rendered into the /videos MP4s; all audio
      tracks are kept. Subtitles are not muxed into the MP4s (they live in
      /subtitles as sidecar files, which is the usual HTML5 <track> pattern).
    * Video is H.264 (yuv420p) + AAC in MP4 with ``+faststart``: plays in every
      major browser. If the source is already H.264/yuv420p, the original
      resolution is remuxed with no quality loss.
    * HDR sources are tone-mapped to SDR (requires an ffmpeg build with zscale).
    """
    if subtitle_format not in ("vtt", "srt"):
        raise ValueError("subtitle_format must be 'vtt' or 'srt'")

    def notify(stage: str, message: str) -> None:
        log.info("[%s] %s", stage, message)
        if progress:
            progress(stage, message)

    tools = _require_tools()
    notify("probe", f"Probing {video_path}")
    meta = probe_video(video_path)

    if not meta.video_tracks or not meta.width or not meta.height:
        raise VideoProcessingError("No video stream found in file.")

    base = (
        Path(output_dir).expanduser().resolve()
        if output_dir
        else Path(meta.source_path).parent
    )
    videos_dir, subs_dir, audios_dir = (
        base / "videos",
        base / "subtitles",
        base / "audios",
    )
    videos_dir.mkdir(parents=True, exist_ok=True)
    meta.output_dir = str(base)

    stem = Path(meta.filename).stem
    plan = _plan_resolutions(meta, resolutions)

    # 1. Videos: original resolution first, then each lower one
    jobs: List[tuple] = [(meta.resolution_label, None)] + [(f"{r}p", r) for r in plan]
    for i, (label, rung) in enumerate(jobs, start=1):
        out_path = videos_dir / f"{stem}_{label}.mp4"
        notify("video", f"({i}/{len(jobs)}) Creating {label} -> {out_path.name}")
        _transcode_rendition(
            tools["ffmpeg"], meta, out_path, rung, crf, preset, audio_bitrate, overwrite
        )
        meta.generated_videos[label] = str(out_path)

    # 2. Subtitles
    if meta.subtitle_tracks:
        subs_dir.mkdir(exist_ok=True)
        notify("subtitles", f"Extracting {len(meta.subtitle_tracks)} subtitle track(s)")
        _extract_subtitles(
            tools["ffmpeg"],
            meta,
            subs_dir,
            subtitle_format,
            include_subtitle_text,
            overwrite,
        )

    # 3. Audios
    if meta.audio_tracks:
        audios_dir.mkdir(exist_ok=True)
        notify("audio", f"Extracting {len(meta.audio_tracks)} audio track(s)")
        _extract_audios(tools["ffmpeg"], meta, audios_dir, audio_bitrate, overwrite)

    if write_metadata_json:
        (base / "metadata.json").write_text(
            json.dumps(meta.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8"
        )

    notify("done", "Processing complete")
    return meta


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def _main() -> None:
    p = argparse.ArgumentParser(
        description="Probe a video and generate HTML5-ready renditions."
    )
    p.add_argument("video")
    p.add_argument(
        "-r",
        "--resolutions",
        nargs="*",
        help="e.g. 720p 480p (default: all below source)",
    )
    p.add_argument("-o", "--output-dir")
    p.add_argument("--subtitle-format", choices=["vtt", "srt"], default="vtt")
    p.add_argument("--crf", type=int, default=23)
    p.add_argument("--preset", default="medium")
    p.add_argument("--overwrite", action="store_true")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(message)s",
    )
    meta = process_video(
        args.video,
        args.resolutions or None,
        output_dir=args.output_dir,
        subtitle_format=args.subtitle_format,
        crf=args.crf,
        preset=args.preset,
        overwrite=args.overwrite,
    )
    # Subtitle text can be huge; omit it from console output.
    d = meta.to_dict()
    for s in d["subtitle_tracks"]:
        s["text"] = f"<{len(s['text'])} chars>" if s["text"] else None
    print(json.dumps(d, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    _main()
