# videoprocessor

A single-file Python utility that probes a video with `ffprobe`, then uses `ffmpeg` to produce HTML5-ready renditions, extracted subtitle files and extracted audio files next to the original.

- Reads resolution, duration, video/audio/subtitle track details and more
- Creates the original resolution plus every lower standard resolution (or only the ones you choose)
- Outputs H.264 + AAC MP4s that play in all major browsers
- Extracts subtitles as text (WebVTT or SRT) and audio tracks as separate files
- Returns all metadata as a dataclass (or plain dict / JSON)
- No third-party Python dependencies

---

## Requirements

| Requirement | Notes |
|---|---|
| Python | 3.9 or newer |
| `ffmpeg` | On your `PATH`, built with `libx264` and the native `aac` encoder |
| `ffprobe` | Ships with ffmpeg |

Install ffmpeg:

```bash
# Ubuntu / Debian
sudo apt install ffmpeg

# macOS (Homebrew)
brew install ffmpeg

# Windows
winget install Gyan.FFmpeg      # or: choco install ffmpeg
```

Check the install with `ffmpeg -version` and `ffprobe -version`. If either tool is missing, the utility raises a `VideoProcessingError` naming it.

HDR tone-mapping additionally needs an ffmpeg build that includes the `zscale` filter (libzimg). Most full builds have it.

---

## Quick start

Copy `video_processor.py` into your project, then:

```python
from video_processor import process_video

meta = process_video("/data/movie.mkv")

print(meta.resolution_label)      # "1080p"
print(meta.duration_formatted)    # "01:42:17.320"
print(meta.generated_videos)      # {"1080p": ".../videos/movie_1080p.mp4", "720p": ..., ...}
```

Only some resolutions:

```python
meta = process_video("/data/movie.mkv", resolutions=[720, "360p"])
```

Command line:

```bash
python video_processor.py /data/movie.mkv
python video_processor.py /data/movie.mkv -r 720p 480p --overwrite
```

---

## Output layout

Given `/data/movie.mkv`, the following is created in `/data` (or in `output_dir` if you pass one):

```
/data
├── movie.mkv                         # untouched original
├── metadata.json                     # copy of the returned metadata
├── videos/
│   ├── movie_1080p.mp4               # original resolution
│   ├── movie_720p.mp4
│   ├── movie_480p.mp4
│   ├── movie_360p.mp4
│   ├── movie_240p.mp4
│   └── movie_144p.mp4
├── subtitles/                        # only created if the source has subtitles
│   ├── movie.01.eng.vtt
│   └── movie.02.fra.vtt
└── audios/                           # only created if the source has audio
    ├── movie.audio01.eng.m4a
    └── movie.audio02.fra.mp3
```

### How each folder is produced

**`videos/`**
- Standard resolution ladder (by height): 144, 240, 360, 480, 720, 1080, 1440, 2160.
- The original resolution is always included. If you omit `resolutions`, every ladder rung below it is also generated.
- Video is encoded to H.264 (`yuv420p`, High profile) with `-movflags +faststart`. If the source is already H.264 + `yuv420p`, the original-resolution file is a lossless remux (no re-encode).
- All audio tracks are kept. Tracks already in AAC are copied; others are encoded to AAC (`audio_bitrate`, default 128k).
- Only the first video track is rendered. Embedded cover art is ignored.
- Subtitles are not muxed into the MP4s; they live in `subtitles/` (use them with an HTML5 `<track>` element).
- Lanczos scaling, dimensions rounded to even numbers, source aspect ratio preserved.
- Files are written to a `.partial.mp4` temp file and renamed on success, so you never get a half-written output.

**`subtitles/`**
- One file per text-based subtitle track, converted to WebVTT (`.vtt`, default) or SRT.
- Image-based subtitles (PGS, DVD, DVB) can't be converted to text without OCR. They are skipped and noted in `warnings` and in the track's `error` field.

**`audios/`**
- One file per audio track. AAC, MP3, FLAC, Opus and Vorbis are copied as-is (`.m4a`, `.mp3`, `.flac`, `.opus`, `.ogg`).
- Other codecs (AC3, E-AC3, DTS, TrueHD, ...) are converted to AAC in `.m4a`.

File names contain the track's ordinal number and ISO language tag (`und` if unknown).

---

## API

### `process_video(...)`

```python
process_video(
    video_path,
    resolutions=None,
    *,
    output_dir=None,
    subtitle_format="vtt",
    include_subtitle_text=True,
    crf=23,
    preset="medium",
    audio_bitrate="128k",
    overwrite=False,
    write_metadata_json=True,
    progress=None,
) -> VideoMetadata
```

| Argument | Default | Description |
|---|---|---|
| `video_path` | required | Path to the source video. |
| `resolutions` | `None` | Iterable of targets, e.g. `[720, "480p"]`. `None` means all standard resolutions below the source. Values at or above the source are skipped (no upscaling) and listed in `skipped_resolutions`. |
| `output_dir` | video's folder | Base directory in which `videos/`, `subtitles/` and `audios/` are created. |
| `subtitle_format` | `"vtt"` | `"vtt"` or `"srt"`. |
| `include_subtitle_text` | `True` | Put each subtitle file's text in the returned metadata. Set `False` for very large subtitle sets. |
| `crf` | `23` | libx264 quality; lower is better and larger. Roughly 18 to 28 is the useful range. |
| `preset` | `"medium"` | libx264 speed/size trade-off (`ultrafast` to `veryslow`). |
| `audio_bitrate` | `"128k"` | Used whenever audio must be re-encoded to AAC. |
| `overwrite` | `False` | Regenerate files that already exist. Otherwise existing outputs are reused, so re-runs are cheap. |
| `write_metadata_json` | `True` | Save `metadata.json` in the base directory. |
| `progress` | `None` | Callback `fn(stage: str, message: str)`. Stages: `probe`, `video`, `subtitles`, `audio`, `done`. |

Raises `FileNotFoundError` if the file doesn't exist, `ValueError` for invalid arguments, and `VideoProcessingError` if ffmpeg/ffprobe is missing, there is no video stream, or an ffmpeg step fails (individual subtitle/audio failures are recorded in `warnings` instead).

### `probe_video(video_path) -> VideoMetadata`

Same metadata extraction, but writes nothing to disk. Useful for inspecting a file first.

### `VideoMetadata`

Returned by both functions. Use `.to_dict()` or `.to_json()` for plain data.

| Field | Description |
|---|---|
| `source_path`, `filename` | Resolved path and file name |
| `container`, `container_long_name` | e.g. `matroska,webm` |
| `size_bytes`, `overall_bit_rate` | File size and total bitrate |
| `duration_seconds`, `duration_formatted` | e.g. `6137.32` and `"01:42:17.320"` |
| `width`, `height` | Display size (rotation applied) |
| `resolution_label` | `"1080p"`, `"720p"`, ... |
| `aspect_ratio`, `fps` | e.g. `"16:9"`, `23.976` |
| `video_tracks` | List of `VideoTrack` (see below) |
| `audio_tracks` | List of `AudioTrack` |
| `subtitle_tracks` | List of `SubtitleTrack` |
| `chapters` | `[{id, start, end, title}, ...]` |
| `tags` | Container tags (title, encoder, creation time, ...) |
| `output_dir` | Base directory used |
| `generated_videos` | `{label: path}` for each MP4 |
| `skipped_resolutions` | `{label: reason}` for requested resolutions that were skipped |
| `warnings` | Non-fatal problems |

**`VideoTrack`**: `index`, `codec`, `codec_long_name`, `profile`, `pix_fmt`, `width`, `height`, `fps`, `bit_rate`, `bit_depth`, `color_space`, `color_transfer`, `color_primaries`, `is_hdr`, `rotation`, `language`, `title`, `is_default`, `html5_compatible`

**`AudioTrack`**: `index`, `codec`, `codec_long_name`, `profile`, `channels`, `channel_layout`, `sample_rate`, `bit_rate`, `language`, `title`, `is_default`, `html5_compatible`, `output_file`

**`SubtitleTrack`**: `index`, `codec`, `language`, `title`, `is_default`, `is_forced`, `is_text_based`, `output_file`, `text`, `error`

Here `index` is the stream index in the source file. Fields ffprobe can't determine are `None`.

### Example result (abridged)

```json
{
  "filename": "movie.mkv",
  "container": "matroska,webm",
  "duration_seconds": 6137.32,
  "duration_formatted": "01:42:17.320",
  "width": 1920,
  "height": 1080,
  "resolution_label": "1080p",
  "fps": 23.976,
  "video_tracks": [{"index": 0, "codec": "hevc", "pix_fmt": "yuv420p10le", "html5_compatible": false}],
  "audio_tracks": [
    {"index": 1, "codec": "eac3", "channels": 6, "language": "eng", "output_file": ".../audios/movie.audio01.eng.m4a"}
  ],
  "subtitle_tracks": [
    {"index": 3, "codec": "subrip", "language": "eng", "output_file": ".../subtitles/movie.01.eng.vtt", "text": "WEBVTT\n\n..."}
  ],
  "generated_videos": {"1080p": ".../videos/movie_1080p.mp4", "720p": ".../videos/movie_720p.mp4"}
}
```

---

## Command-line reference

```
python video_processor.py VIDEO [-r RES [RES ...]] [-o OUTPUT_DIR]
                          [--subtitle-format {vtt,srt}] [--crf N]
                          [--preset NAME] [--overwrite] [-v]
```

The full metadata is printed as JSON. Subtitle text is replaced by a character count in the console output only.

---

## Using the output in HTML5

```html
<video controls width="960">
  <source src="videos/movie_720p.mp4" type="video/mp4">
  <track kind="subtitles" src="subtitles/movie.01.eng.vtt" srclang="en" label="English" default>
</video>
```

Pick the rendition per viewer (for example with a quality selector or a streaming player) using the `generated_videos` map. For adaptive streaming (HLS/DASH) you would need an additional packaging step; this utility produces progressive MP4s only.

---

## Notes and limitations

- **Processing time:** transcoding is CPU-heavy. Long 1080p+ files can take a long time, especially with slower presets. Renditions are produced one after another. Use a faster `preset` or higher `crf` to speed things up.
- **Multiple audio tracks in MP4:** all audio tracks are included, but most browsers only play the default one in a plain `<video>` element. Use the separate files in `audios/` if you need track switching.
- **Multiple video tracks:** only the first is rendered.
- **No upscaling:** requested resolutions above the source are skipped.
- **Resolution labels** use the larger of the real height and a 16:9 height derived from the width, so a letterboxed 1920x800 film is labelled `1080p` and scaled accordingly.
- **HDR:** HDR sources (PQ / HLG) are tone-mapped to SDR when re-encoded. This path needs `zscale` support in your ffmpeg and is less thoroughly exercised than the SDR path.
- **Re-runs:** existing outputs are reused unless `overwrite=True`.
- **Paths:** input is never modified. Make sure you have write permission in the target directory.

## Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| `Required tool(s) not found on PATH` | Install ffmpeg and restart your shell/IDE so `PATH` updates. |
| `Unknown encoder 'libx264'` | Your ffmpeg build lacks x264. Install a full build (apt/brew/Gyan builds include it). |
| HDR tone-mapping error (`No such filter: 'zscale'`) | Use an ffmpeg build with libzimg, or pre-convert the HDR file. |
| Subtitle listed with `error` about bitmap | Image-based subtitle; needs OCR (e.g. Subtitle Edit, `pgsrip`) outside this tool. |
| No `subtitles/` or `audios/` folder | The source has no such tracks; those folders are only created when needed. |