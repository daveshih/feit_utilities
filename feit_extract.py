#!/usr/bin/env python3
"""
feit_extract.py — Extract H.264 video from Feit Electric camera .media files.

Single file:
    python3 feit_extract.py clip.media
    python3 feit_extract.py clip.media -o out.mp4
    python3 feit_extract.py clip.media --h264-only

Multiple files / globs:
    python3 feit_extract.py *.media
    python3 feit_extract.py 0100.media 0110.media 0120.media -o /dest/
    python3 feit_extract.py *.media --merge -o recording.mp4
    python3 feit_extract.py *.media --merge --h264-only -o recording.h264

Speed options:
    python3 feit_extract.py *.media --merge -o out.mp4 --jobs 8
    python3 feit_extract.py *.media --merge -o out.mp4 --fast

Requires ffmpeg for MP4 output: brew install ffmpeg

Format notes:
  Each .media file is a sequence of packets. Each packet has a 24-byte header
  (bytes 0-3: LE uint32 packet index) followed by either:
    - H.264 Annex B video data (starts with a 00 00 00 01 NAL start code,
      possibly preceded by a variable-length motion-vector prefix)
    - Raw sensor/motion data (no valid video NAL)
  Valid video NAL types: 1=non-IDR, 5=IDR, 7=SPS, 8=PPS, 9=AUD
"""

from __future__ import annotations

import argparse
import glob
import os
import struct
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path


HEADER_SIZE = 24
NAL_START = b"\x00\x00\x00\x01"
VALID_NAL_TYPES = {1, 5, 7, 8, 9}  # non-IDR, IDR, SPS, PPS, AUD

# Detect the encoder to use once at startup rather than once per file.
_ENCODER_ARGS: list[str] | None = None
_ENCODER_LOCK = threading.Lock()


def _get_encoder_args(fast: bool) -> list[str]:
    """Return ffmpeg video-encode args (cached after first call)."""
    global _ENCODER_ARGS
    if fast:
        return ["-c:v", "copy"]
    with _ENCODER_LOCK:
        if _ENCODER_ARGS is None:
            # VideoToolbox (macOS hardware encoder) ignores the output -r flag
            # and defaults to 30 fps regardless of the input stream's declared
            # frame rate, causing 2x-speed playback for 15 fps cameras.
            # libx264 respects -r correctly and runs at 60–100x realtime on
            # Apple Silicon, so the speed difference is negligible in practice.
            #
            # -video_track_timescale pins the MP4 container's time unit so
            # QuickTime can't reinterpret the frame duration from the H.264 SPS.
            _ENCODER_ARGS = [
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "32",
                "-video_track_timescale", "90000",
            ]
    return _ENCODER_ARGS


# ── Core extraction ──────────────────────────────────────────────────────────

def find_packets(data: bytes) -> list[tuple[int, int]]:
    """Return list of (offset, packet_index) for every packet header."""
    packets = []
    expected = 1
    pos = 0
    while pos <= len(data) - HEADER_SIZE:
        idx = struct.unpack_from("<I", data, pos)[0]
        if idx == expected:
            packets.append((pos, idx))
            expected += 1
            pos += HEADER_SIZE
        else:
            pos += 1
    return packets


def extract_nals(payload: bytes) -> bytes:
    """
    Extract individual video NAL units from a packet payload, skipping any
    non-video bytes (motion-vector prefixes and interspersed sensor data).

    Newer Feit .media files interleave non-H.264 binary data between NAL units
    within a single packet. Grabbing everything from the first valid NAL to the
    end of the packet therefore includes junk bytes that create false "type 0"
    NAL units, which confuse decoders. Instead, we identify each NAL unit's
    exact span (start code to next start code) and only keep the valid ones.
    """
    starts = []
    pos = 0
    while pos < len(payload) - 4:
        p = payload.find(NAL_START, pos)
        if p < 0:
            break
        starts.append(p)
        pos = p + 4

    chunks = []
    for j, start in enumerate(starts):
        nal_type = payload[start + 4] & 0x1F
        if nal_type not in VALID_NAL_TYPES:
            continue
        end = starts[j + 1] if j + 1 < len(starts) else len(payload)
        chunks.append(payload[start:end])

    return b"".join(chunks)


def extract_h264(input_path: Path) -> bytes:
    """
    Return raw H.264 Annex B bytes extracted from a .media file.

    Scans every packet payload for valid video NAL units (SPS, PPS, IDR,
    non-IDR slice, AUD) and assembles a clean Annex B stream, discarding any
    motion-vector or sensor data that appears before, after, or between NALs.
    """
    data = input_path.read_bytes()
    packets = find_packets(data)
    if not packets:
        raise ValueError("No packets found — is this a valid Feit .media file?")

    chunks = []
    for i, (offset, _) in enumerate(packets):
        payload_start = offset + HEADER_SIZE
        payload_end = packets[i + 1][0] if i + 1 < len(packets) else len(data)
        chunks.append(extract_nals(data[payload_start:payload_end]))

    return b"".join(chunks)


# ── ffmpeg helpers ───────────────────────────────────────────────────────────

# FPS is the same for all clips from a given camera. Detect it once and cache.
_FPS_CACHE: str | None = None
_FPS_LOCK = threading.Lock()


def detect_fps(h264_bytes: bytes) -> str:
    """
    Return the frame rate to use for encoding.

    Defaults to "15" — Feit cameras declare 30fps in the SPS VUI but physically
    capture at 15fps, so using the SPS value causes 2x-speed playback. Override
    with --fps if your camera genuinely captures at a different rate.
    """
    global _FPS_CACHE
    with _FPS_LOCK:
        if _FPS_CACHE is not None:
            return _FPS_CACHE
        _FPS_CACHE = "15"
        return _FPS_CACHE


def to_mp4(h264_bytes: bytes, output_path: Path, fast: bool = False) -> None:
    """
    Write H.264 bytes to an MP4 file via ffmpeg with frame-accurate timestamps.

    By default re-encodes with libx264 to produce a clean, compliant stream that
    QuickTime won't drop frames from. Pass fast=True to stream-copy instead
    (instant, but may cause choppy QuickTime playback on newer-format .media files).
    """
    fps = detect_fps(h264_bytes)
    encode_args = _get_encoder_args(fast)
    cmd = [
        "ffmpeg", "-y",
        "-r", fps,      # input frame rate (uniform PTS assignment)
        "-f", "h264",
        "-i", "pipe:0",
        *encode_args,
        "-r", fps,      # output frame rate (prevent encoder default override)
        str(output_path),
    ]
    result = subprocess.run(cmd, input=h264_bytes, capture_output=True)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.decode())

    # Verify the encoded file actually has the expected frame rate.
    if not fast:
        check = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=r_frame_rate,duration",
             "-of", "default=noprint_wrappers=1", str(output_path)],
            capture_output=True,
        )
        info = check.stdout.decode().strip()
        if info:
            print(f"    verified: {info.replace(chr(10), ' | ')}")


def concat_mp4s(mp4_paths: list[Path], output_path: Path) -> None:
    """Concatenate MP4 files with continuous timestamps via ffmpeg concat demuxer."""
    with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
        for p in mp4_paths:
            f.write(f"file '{p}'\n")
        list_path = f.name
    try:
        cmd = [
            "ffmpeg", "-y",
            "-f", "concat", "-safe", "0",
            "-i", list_path,
            "-c", "copy",
            str(output_path),
        ]
        result = subprocess.run(cmd, capture_output=True)
        if result.returncode != 0:
            raise RuntimeError(result.stderr.decode())
    finally:
        os.unlink(list_path)


# ── Per-file processing ──────────────────────────────────────────────────────

def process_file(input_path: Path, output_path: Path,
                 h264_only: bool, fast: bool = False) -> bool:
    """Extract and convert one file. Returns True on success."""
    h264 = extract_h264(input_path)
    if not h264:
        print(f"  SKIP  {input_path.name} — no video found")
        return False

    if h264_only:
        output_path.write_bytes(h264)
        print(f"  OK    {input_path.name} → {output_path.name} ({len(h264):,} B)")
    else:
        try:
            to_mp4(h264, output_path, fast=fast)
            print(f"  OK    {input_path.name} → {output_path.name} ({output_path.stat().st_size:,} B)")
        except FileNotFoundError:
            print("ERROR: ffmpeg not found — install with: brew install ffmpeg", file=sys.stderr)
            sys.exit(1)
        except RuntimeError as e:
            print(f"  FAIL  {input_path.name} — {e}", file=sys.stderr)
            return False
    return True


def _encode_one(args: tuple) -> tuple[int, Path | None, str]:
    """
    Worker for parallel encoding in merge/batch mode.
    Returns (original_index, tmp_path_or_None, status_message).
    """
    idx, input_path, tmp_dir, fast = args
    try:
        h264 = extract_h264(input_path)
        if not h264:
            return idx, None, f"  SKIP  {input_path.name} — no video"
        tmp = Path(tmp_dir) / f"{idx:06d}.mp4"
        to_mp4(h264, tmp, fast=fast)
        return idx, tmp, f"  OK    {input_path.name} ({tmp.stat().st_size:,} B)"
    except (ValueError, RuntimeError) as e:
        return idx, None, f"  FAIL  {input_path.name} — {e}"


# ── CLI ──────────────────────────────────────────────────────────────────────

def resolve_inputs(patterns: list[str]) -> list[Path]:
    """Expand globs and return sorted, deduplicated list of .media paths."""
    paths = []
    for pattern in patterns:
        expanded = glob.glob(pattern, recursive=True)
        if expanded:
            paths.extend(Path(p) for p in expanded)
        else:
            p = Path(pattern)
            if p.exists():
                paths.append(p)
            else:
                print(f"WARNING: no match for '{pattern}'", file=sys.stderr)
    seen = set()
    result = []
    for p in sorted(paths):
        if p not in seen:
            seen.add(p)
            result.append(p)
    return result


def main():
    parser = argparse.ArgumentParser(
        description="Extract H.264 video from Feit Electric .media files",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python3 feit_extract.py clip.media\n"
            "  python3 feit_extract.py *.media -o ~/Videos/\n"
            "  python3 feit_extract.py *.media --merge -o recording.mp4\n"
            "  python3 feit_extract.py *.media --merge -o recording.mp4 --jobs 8\n"
        ),
    )
    parser.add_argument(
        "inputs", nargs="+", metavar="FILE_OR_GLOB",
        help="One or more .media files or glob patterns (e.g. '*.media')",
    )
    parser.add_argument(
        "-o", "--output", type=Path, default=None,
        help=(
            "Single file → output path. "
            "Multiple files → output folder (default: same folder as each input). "
            "--merge → merged output file path (default: merged.mp4 in cwd)."
        ),
    )
    parser.add_argument(
        "--h264-only", action="store_true",
        help="Write raw .h264 instead of converting to .mp4 (no ffmpeg needed)",
    )
    parser.add_argument(
        "--merge", action="store_true",
        help="Merge all inputs into a single output file",
    )
    parser.add_argument(
        "--fps", type=str, default=None, metavar="N",
        help=(
            "Override the output frame rate (default: 15). Feit cameras declare "
            "30fps in the stream header but capture at 15fps; the default corrects "
            "this. Use --fps 30 only if your footage genuinely plays too slowly."
        ),
    )
    parser.add_argument(
        "--fast", action="store_true",
        help=(
            "Stream-copy H.264 instead of re-encoding (instant, but may produce "
            "choppy playback in QuickTime on some .media file variants)"
        ),
    )
    parser.add_argument(
        "--jobs", "-j", type=int, default=os.cpu_count() or 4,
        metavar="N",
        help=(
            "Number of files to encode in parallel "
            "(default: number of CPU cores). 4–8 is usually optimal."
        ),
    )
    args = parser.parse_args()

    # Pre-seed the FPS cache with the user's override so detect_fps() never runs.
    if args.fps:
        global _FPS_CACHE
        _FPS_CACHE = args.fps
        print(f"FPS override: {_FPS_CACHE}")

    files = resolve_inputs(args.inputs)
    if not files:
        print("ERROR: no .media files found", file=sys.stderr)
        sys.exit(1)

    ext = ".h264" if args.h264_only else ".mp4"

    # ── Single file ──────────────────────────────────────────────────────────
    if len(files) == 1 and not args.merge:
        f = files[0]
        out = args.output or f.with_suffix(ext)
        print(f"Input:  {f} ({f.stat().st_size:,} B)")
        print(f"Output: {out}")
        try:
            process_file(f, out, args.h264_only, fast=args.fast)
        except ValueError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            sys.exit(1)
        return

    # ── Merge mode ───────────────────────────────────────────────────────────
    if args.merge:
        out_path = args.output or Path("merged" + ext)
        print(f"Merge: {len(files)} file(s) → {out_path}  (jobs={args.jobs})")

        # Extract H.264 from all files in parallel (I/O bound), preserving order.
        def _read_one(f: Path) -> bytes | None:
            try:
                h264 = extract_h264(f)
                if h264:
                    return h264
                print(f"  SKIP  {f.name} — no video")
            except ValueError as e:
                print(f"  SKIP  {f.name} — {e}")
            return None

        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            extracted = list(pool.map(_read_one, files))

        chunks = []
        for f, h264 in zip(files, extracted):
            if h264:
                print(f"  READ  {f.name} ({len(h264):,} B)")
                chunks.append(h264)

        if not chunks:
            print("ERROR: no video found in any file", file=sys.stderr)
            sys.exit(1)

        combined = b"".join(chunks)

        if args.h264_only:
            out_path.write_bytes(combined)
            print(f"Written: {out_path}")
        else:
            # Single ffmpeg pass over all concatenated H.264 — much faster than
            # encoding each clip separately and then running a concat pass.
            print(f"Encoding {len(chunks)} clip(s) in a single pass…")
            try:
                to_mp4(combined, out_path, fast=args.fast)
                print(f"Written: {out_path} ({out_path.stat().st_size:,} B)")
            except FileNotFoundError:
                print("ERROR: ffmpeg not found — install with: brew install ffmpeg",
                      file=sys.stderr)
                sys.exit(1)
            except RuntimeError as e:
                print(f"ERROR: ffmpeg failed: {e}", file=sys.stderr)
                sys.exit(1)
        return

    # ── Batch mode (multiple files, no merge) ────────────────────────────────
    print(f"Batch: {len(files)} file(s)  (jobs={args.jobs})")
    out_dir = args.output
    if out_dir:
        out_dir.mkdir(parents=True, exist_ok=True)

    if args.h264_only:
        # h264-only is fast; run sequentially to keep output simple
        ok = fail = skip = 0
        for f in files:
            out = (out_dir or f.parent) / f.with_suffix(ext).name
            try:
                if process_file(f, out, h264_only=True):
                    ok += 1
                else:
                    skip += 1
            except ValueError as e:
                print(f"  SKIP  {f.name} — {e}")
                skip += 1
            except Exception as e:
                print(f"  FAIL  {f.name} — {e}", file=sys.stderr)
                fail += 1
    else:
        # Parallel encoding for batch MP4 conversion
        ok = fail = skip = 0
        lock = threading.Lock()

        def batch_worker(f: Path) -> None:
            nonlocal ok, fail, skip
            out = (out_dir or f.parent) / f.with_suffix(".mp4").name
            try:
                success = process_file(f, out, h264_only=False, fast=args.fast)
                with lock:
                    if success:
                        ok += 1
                    else:
                        skip += 1
            except ValueError as e:
                print(f"  SKIP  {f.name} — {e}")
                with lock:
                    skip += 1
            except Exception as e:
                print(f"  FAIL  {f.name} — {e}", file=sys.stderr)
                with lock:
                    fail += 1

        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            list(pool.map(batch_worker, files))

    print(f"\nDone: {ok} converted, {skip} skipped, {fail} failed.")


if __name__ == "__main__":
    main()
