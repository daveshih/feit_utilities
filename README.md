# feit-media-extract

Tools for extracting playable MP4 videos from Feit Electric floodlight camera recordings.

## Background

Feit Electric cameras (e.g. the CAM/FLOODLT/WIFI series) store motion-triggered recordings on a local SD card in a undocumented `.media` format. When you access the SD card directly, recordings are organized under a `DCIM/` directory:

```
DCIM/
└── YYYY/
    └── MM/
        └── DD/
            └── <UNIX_TIMESTAMP>_<DURATION_SEC>/
                ├── 0000.media
                ├── 0010.media
                ├── 0020.media
                └── ...
```

Each timestamped directory represents one motion-triggered recording session. The directory name encodes the session's Unix start timestamp and total duration in seconds (e.g. `1780262223_0300` = started at Unix time 1780262223, ran for 300 seconds). The date directories (`YYYY/MM/DD`) reflect the camera's local timezone.

Inside each session directory, `.media` files are numbered in 10-second increments (`0000.media`, `0010.media`, etc.), each containing roughly 10 seconds of footage.

### The `.media` format

`.media` files are **not** standard video containers — they cannot be opened directly by ffmpeg, QuickTime, or any media player. Each file is a undocumented binary format consisting of a sequence of variable-length packets.

#### Packet structure

Every packet begins with a **24-byte header**. The first 4 bytes are a little-endian `uint32` containing a 1-based sequential packet index; the remaining 20 bytes appear to be metadata (timestamps, flags) whose full semantics are undocumented. The payload immediately follows the header and runs until the next packet's header begins.

```
Offset  Size  Type        Description
------  ----  ----------  ------------------------------------
0       4     LE uint32   Packet index (1, 2, 3, …)
4       20    bytes       Metadata (partially understood)
24      N     bytes       Payload (video NALs or sensor data)
```

Packet boundaries are found by scanning for the next occurrence of a valid sequential index, not by a length field. The extraction script (`find_packets`) walks the file byte-by-byte looking for headers where the index equals the next expected value.

#### Payload types

Each payload is one of two things:

1. **H.264 Annex B video data** — standard NAL units prefixed with the 4-byte start code `00 00 00 01`. A typical payload contains an SPS + PPS pair followed by IDR and P-frame slices, or just a run of P-frames. These are the payloads that contain actual video.

2. **Sensor / motion-vector data** — raw binary blobs with no H.264 start codes (or with start codes that happen to produce invalid NAL types). These are discarded during extraction.

#### Interspersed non-video data (newer firmware)

In older camera firmware, non-video data appears only as a prefix before the first `00 00 00 01` start code. A simple "find the first start code and take everything after it" approach works.

Newer firmware (observed in files from late 2025 onward) interleaves sensor data **between** video NAL units within the same packet payload. This means a payload might look like:

```
[00 00 00 01] [SPS NAL]
[00 00 00 01] [IDR NAL]
[binary sensor blob — looks like NAL data but type byte = 0x00]
[00 00 00 01] [P-frame NAL]
[binary sensor blob]
[00 00 00 01] [P-frame NAL]
...
```

If you concatenate everything from the first start code to the end of the payload, those sensor blobs produce **type-0 NAL units** — invalid in standard H.264. Software decoders (ffmpeg, VLC) silently skip them; Apple's VideoToolbox hardware decoder drops the surrounding frames, causing the "teleporting" effect where people appear to jump between positions.

The extraction script handles this by locating every `00 00 00 01` start code in the payload, reading the NAL type byte that follows (`payload[pos+4] & 0x1F`), and keeping only NAL units with a recognized video type:

| Type | Name    | Description              |
|------|---------|--------------------------|
| 1    | non-IDR | P-frame (inter-coded)    |
| 5    | IDR     | Keyframe (intra-coded)   |
| 7    | SPS     | Sequence parameter set   |
| 8    | PPS     | Picture parameter set    |
| 9    | AUD     | Access unit delimiter    |

Any NAL with a type not in this set is dropped. The surviving NALs are concatenated in order to form a clean Annex B stream.

#### Frame rate firmware bug

The camera writes **30 fps** into the H.264 SPS VUI timing fields (`num_units_in_tick` / `time_scale`), but physically captures at **15 fps**. Any player or muxer that trusts the SPS — including QuickTime, ffprobe, and most hardware decoders — will play the footage at 2× speed.

The extraction script corrects this by overriding the input frame rate to 15 fps when invoking ffmpeg, and by pinning the MP4 container's `video_track_timescale` to 90000 so QuickTime cannot re-derive the frame duration from the SPS. The underlying H.264 bitstream is fully re-encoded with libx264, which also eliminates any remaining decoder compatibility issues from the NAL filtering step.

---

## Requirements

- Python 3.8+
- [ffmpeg](https://ffmpeg.org/) (`brew install ffmpeg` on macOS)

Both scripts must be in the same directory, or you can point `feit_batch.py` at `feit_extract.py` with `--extract-script`.

---

## `feit_extract.py` — Extract and convert `.media` files

Converts one or more `.media` files into playable MP4s. Can process individual files, a batch of files, or merge a full session into a single MP4.

### Usage

```bash
# Single file
python3 feit_extract.py clip.media
python3 feit_extract.py clip.media -o output.mp4

# Multiple files → one MP4 each
python3 feit_extract.py *.media
python3 feit_extract.py *.media -o /path/to/output/dir/

# Merge all files into a single MP4 (recommended for whole sessions)
python3 feit_extract.py *.media --merge -o recording.mp4

# Extract raw H.264 without re-encoding (no ffmpeg needed)
python3 feit_extract.py *.media --merge --h264-only -o recording.h264
```

### Options

| Flag | Description |
|------|-------------|
| `-o, --output` | Output file (single/merge mode) or directory (batch mode) |
| `--merge` | Merge all inputs into one MP4 |
| `--h264-only` | Write raw `.h264` instead of MP4 (skips ffmpeg) |
| `--fps N` | Override frame rate (default: 15, which corrects the camera's firmware bug) |
| `--fast` | Stream-copy instead of re-encoding — faster, but may cause choppy playback in QuickTime |
| `--jobs N` | Parallel workers for batch/merge extraction (default: CPU count) |

---

## `feit_batch.py` — Convert recordings by date and time range

Walks the `DCIM/` directory tree and converts all sessions that fall within a specified date/time window. Output mirrors the input directory structure.

### Usage

```bash
# All recordings on a single day (output → ./feit_extract_output/)
python3 feit_batch.py ~/DCIM 2026-06-24

# Custom output directory
python3 feit_batch.py ~/DCIM 2026-06-24 -o ~/Videos/Feit

# Multi-day range
python3 feit_batch.py ~/DCIM 2026-06-24 --to 2026-06-26

# Narrow to a time window within the day(s)
python3 feit_batch.py ~/DCIM 2026-06-24 --start 5am --end noon

# Multi-day with time bounds
python3 feit_batch.py ~/DCIM 2026-06-24 --to 2026-06-26 --start 5am --end noon

# Preview what would be converted without doing any work
python3 feit_batch.py ~/DCIM 2026-06-24 --dry-run

# Re-convert sessions that already have output files
python3 feit_batch.py ~/DCIM 2026-06-24 --force
```

### Date and time formats

Dates accept `YYYY-MM-DD` or natural language: `"June 24, 2026"`, `"Jun 24 2026"`.

Times accept 12- or 24-hour format: `5am`, `5:30pm`, `noon`, `midnight`, `17:00`.

### Options

| Flag | Description |
|------|-------------|
| `--to DATE` | End date for a multi-day range (inclusive) |
| `-o, --output DIR` | Output root (default: `./feit_extract_output/`) |
| `--start TIME` | Start of daily time window (default: start of day) |
| `--end TIME` | End of daily time window (default: end of day) |
| `--dry-run` | Preview sessions that would be converted |
| `--force` | Re-convert even if output MP4 already exists |
| `--extract-script PATH` | Path to `feit_extract.py` if not in the same folder |

### Output structure

Each recording session becomes one merged MP4, organized to match the source:

```
feit_extract_output/
└── 2026/
    └── 06/
        └── 24/
            ├── 1780262183_0040.mp4
            └── 1780262223_0300.mp4
```

Sessions whose recording window partially overlaps the requested time range are included.
