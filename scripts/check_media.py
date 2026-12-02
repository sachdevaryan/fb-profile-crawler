"""Inspect a downloaded .mp4 using ffprobe and print duration, resolution, and audio presence."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path


def inspect_mp4(media_path: Path) -> int:
    """Run ffprobe on media_path and print duration, resolution, and audio stream status."""
    if not media_path.exists():
        print(f"File not found: {media_path}", file=sys.stderr)
        return 1

    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        print("ffprobe missing: install FFmpeg/ffprobe and ensure it is on PATH.")
        return 2

    cmd = [
        ffprobe,
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(media_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        print(f"ffprobe failed (exit {proc.returncode}): {proc.stderr.strip()}", file=sys.stderr)
        return proc.returncode

    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        print(f"Failed to parse ffprobe output: {exc}", file=sys.stderr)
        return 1

    fmt = data.get("format") or {}
    streams = data.get("streams") or []

    duration_raw = fmt.get("duration")
    duration_str = f"{float(duration_raw):.2f}s" if duration_raw else "unknown"

    video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    if video_stream and video_stream.get("width") and video_stream.get("height"):
        resolution = f"{video_stream['width']}x{video_stream['height']}"
    else:
        resolution = "none"

    has_audio = any(s.get("codec_type") == "audio" for s in streams)

    print(
        f"file={media_path.name} | duration={duration_str} | "
        f"resolution={resolution} | audio={'yes' if has_audio else 'no'}"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify a downloaded .mp4 file using ffprobe.")
    parser.add_argument("mp4_path", type=Path, help="Path to the .mp4 file to inspect")
    args = parser.parse_args(argv)
    return inspect_mp4(args.mp4_path)


if __name__ == "__main__":
    sys.exit(main())

