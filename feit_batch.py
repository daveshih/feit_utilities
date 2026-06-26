#!/usr/bin/env python3
"""
feit_batch.py — Convert Feit Electric camera recordings by date/time range.

Both scripts (feit_batch.py and feit_extract.py) must live in the same folder,
or point feit_batch at the extract script with --extract-script.

DATE formats:  2026-06-24  |  "June 24, 2026"  |  "Jun 24 2026"
TIME formats:  5am  |  5:30pm  |  noon  |  midnight  |  17:00

Usage:
    # All recordings on June 24 (output goes to ./feit_extract_output/)
    python3 feit_batch.py ~/DCIM 2026-06-24

    # Custom output directory
    python3 feit_batch.py ~/DCIM 2026-06-24 --output ~/Videos/Feit

    # Recordings between 5am and noon on June 24
    python3 feit_batch.py ~/DCIM 2026-06-24 --start 5am --end noon

    # Multi-day range: June 24 through June 26
    python3 feit_batch.py ~/DCIM 2026-06-24 --to 2026-06-26

    # Multi-day with time bounds (5am on the 24th through noon on the 26th)
    python3 feit_batch.py ~/DCIM 2026-06-24 --to 2026-06-26 --start 5am --end noon

    # Preview without converting
    python3 feit_batch.py ~/DCIM 2026-06-24 --dry-run

Output mirrors the input structure:
    OUTPUT_DIR/YYYY/MM/DD/UNIX_TIMESTAMP_DURATION.mp4
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path


# ── Time parsing ──────────────────────────────────────────────────────────────

def parse_date(s: str) -> date:
    for fmt in ("%Y-%m-%d", "%B %d, %Y", "%b %d, %Y", "%b %d %Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(s.strip(), fmt).date()
        except ValueError:
            pass
    raise argparse.ArgumentTypeError(
        f"Cannot parse date: {s!r}. Try YYYY-MM-DD or 'June 24, 2026'."
    )


def parse_time_arg(s: str) -> time:
    s = s.strip().lower()
    aliases = {"noon": "12:00 pm", "midnight": "12:00 am"}
    s = aliases.get(s, s)
    for fmt in ("%H:%M", "%I:%M %p", "%I %p", "%I%p", "%I:%M%p"):
        try:
            return datetime.strptime(s, fmt).time()
        except ValueError:
            pass
    raise argparse.ArgumentTypeError(
        f"Cannot parse time: {s!r}. Try '5am', '5:30pm', '17:00', or 'noon'."
    )


# ── Session discovery ─────────────────────────────────────────────────────────

_SESSION_RE = re.compile(r'^(\d+)_(\d+)$')


def find_sessions(
    dcim: Path,
    range_start: datetime,
    range_end: datetime,
) -> list[tuple[Path, datetime, int]]:
    """
    Return all session dirs whose recording window overlaps [range_start, range_end).

    A session overlaps if:  session_start < range_end  AND  session_end > range_start
    (i.e. any part of the session falls within the window).

    Returns a sorted list of (session_dir, session_start_local, duration_seconds).
    """
    results: list[tuple[Path, datetime, int]] = []

    # Walk date directories that could contain overlapping sessions.
    cur = range_start.date()
    end = range_end.date()
    while cur <= end:
        date_dir = dcim / str(cur.year) / f"{cur.month:02d}" / f"{cur.day:02d}"
        if date_dir.is_dir():
            for subdir in sorted(date_dir.iterdir()):
                if not subdir.is_dir():
                    continue
                m = _SESSION_RE.match(subdir.name)
                if not m:
                    continue
                ts, dur = int(m.group(1)), int(m.group(2))
                sess_start = datetime.fromtimestamp(ts)
                sess_end = sess_start + timedelta(seconds=dur)
                if sess_start < range_end and sess_end > range_start:
                    results.append((subdir, sess_start, dur))
        cur += timedelta(days=1)

    return results


# ── Conversion ────────────────────────────────────────────────────────────────

def find_extract_script(hint: Path | None) -> Path:
    if hint is not None:
        p = Path(hint)
        if p.exists():
            return p
        sys.exit(f"ERROR: extract script not found at {hint}")
    candidate = Path(__file__).parent / "feit_extract.py"
    if candidate.exists():
        return candidate
    sys.exit(
        "ERROR: feit_extract.py not found beside this script.\n"
        "       Place both scripts in the same folder or use --extract-script PATH."
    )


def convert_session(
    session_dir: Path,
    sess_start: datetime,
    output_root: Path,
    extract_script: Path,
    *,
    dry_run: bool,
    force: bool,
) -> str:
    """
    Convert one session directory to a merged MP4.
    Returns one of: 'ok', 'skipped', 'exists', 'empty', 'error'.
    """
    media = sorted(session_dir.glob("*.media"))
    if not media:
        print(f"  SKIP     {session_dir.name}  (no .media files)")
        return "skipped"

    out_dir = (
        output_root
        / str(sess_start.year)
        / f"{sess_start.month:02d}"
        / f"{sess_start.day:02d}"
    )
    out_file = out_dir / f"{session_dir.name}.mp4"

    time_str = sess_start.strftime("%H:%M:%S")
    print(
        f"\n  {time_str}  {session_dir.name}"
        f"  ({len(media)} clip{'s' if len(media) != 1 else ''})"
    )
    print(f"           → {out_file}")

    if out_file.exists() and not force:
        print(f"           EXISTS — skipping (use --force to overwrite)")
        return "exists"

    if dry_run:
        return "ok"

    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable, str(extract_script),
        *[str(f) for f in media],
        "--merge", "-o", str(out_file),
    ]
    result = subprocess.run(cmd)
    if result.returncode != 0:
        print(f"           FAILED (feit_extract.py exited {result.returncode})")
        return "error"
    return "ok"


# ── CLI ───────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Convert Feit camera recordings for a date/time range",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "dcim", type=Path, metavar="DCIM_DIR",
        help="Root of the camera's DCIM directory",
    )
    parser.add_argument(
        "date", type=parse_date, metavar="DATE",
        help="Start date, e.g. 2026-06-24 or 'June 24, 2026'",
    )
    parser.add_argument(
        "--to", type=parse_date, default=None, metavar="DATE",
        help="End date for a multi-day range (inclusive, default: same as DATE)",
    )
    parser.add_argument(
        "--output", "-o", type=Path, default=None, metavar="OUTPUT_DIR",
        help="Root output directory (default: ./feit_extract_output/)",
    )
    parser.add_argument(
        "--start", type=parse_time_arg, default=None, metavar="TIME",
        help="Start of daily time window (default: midnight, start of day)",
    )
    parser.add_argument(
        "--end", type=parse_time_arg, default=None, metavar="TIME",
        help="End of daily time window (default: midnight, end of day)",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Show what would be converted without doing any work",
    )
    parser.add_argument(
        "--force", action="store_true",
        help="Re-convert even if the output MP4 already exists",
    )
    parser.add_argument(
        "--extract-script", type=Path, default=None, metavar="PATH",
        help="Path to feit_extract.py (default: same folder as this script)",
    )
    args = parser.parse_args()

    # Resolve output directory
    output_root = args.output or Path("feit_extract_output")

    # Resolve date range
    end_date = args.to or args.date

    # Resolve time window within each day
    t_start = args.start or time(0, 0, 0)
    range_start = datetime.combine(args.date, t_start)

    if args.end is not None:
        range_end = datetime.combine(end_date, args.end)
        if range_end <= range_start:
            range_end += timedelta(days=1)   # e.g. --start 10pm --end 2am
    else:
        range_end = datetime.combine(end_date + timedelta(days=1), time(0, 0, 0))

    extract_script = find_extract_script(args.extract_script)

    # Header
    if args.dry_run:
        print("DRY RUN — no files will be converted\n")
    print(f"DCIM:    {args.dcim.resolve()}")
    print(f"Output:  {output_root.resolve()}")
    print(f"Window:  {range_start.strftime('%A %b %d %Y, %H:%M')} → "
          f"{range_end.strftime('%H:%M') if range_end.date() == range_start.date() else range_end.strftime('%A %b %d %Y, %H:%M')}")
    print()

    sessions = find_sessions(args.dcim, range_start, range_end)
    if not sessions:
        print("No recordings found for this time range.")
        return

    print(f"Found {len(sessions)} session(s):")

    counts: dict[str, int] = {"ok": 0, "skipped": 0, "exists": 0, "empty": 0, "error": 0}
    for session_dir, sess_start, _dur in sessions:
        status = convert_session(
            session_dir, sess_start, output_root, extract_script,
            dry_run=args.dry_run, force=args.force,
        )
        counts[status] = counts.get(status, 0) + 1

    parts = []
    if counts["ok"]:
        parts.append(f"{counts['ok']} converted")
    if counts["exists"]:
        parts.append(f"{counts['exists']} already existed")
    if counts["skipped"] + counts.get("empty", 0):
        parts.append(f"{counts['skipped'] + counts.get('empty', 0)} skipped")
    if counts["error"]:
        parts.append(f"{counts['error']} failed")
    print(f"\nDone: {', '.join(parts)}.")


if __name__ == "__main__":
    main()
