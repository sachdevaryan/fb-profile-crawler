"""Verify downloaded .mp4 media integrity, audio/video streams, and metadata duration parity."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.table import Table


@dataclass(frozen=True)
class MediaCheckResult:
    """Verification outcome for one .mp4 file."""

    path: Path
    size_bytes: int
    duration_s: float | None
    meta_duration_s: float | None
    resolution: str
    audio: str
    status: str
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "PASS"


def _load_meta_durations(root: Path) -> dict[str, float]:
    """Load expected duration_ms (in seconds) keyed by item id or relative local_path."""
    durations: dict[str, float] = {}
    search_dirs: list[Path] = []
    if root.is_file():
        cur = root.parent
        for _ in range(4):
            search_dirs.append(cur)
            cur = cur.parent
    elif root.is_dir():
        search_dirs.append(root)
        search_dirs.extend(p for p in root.iterdir() if p.is_dir())

    seen_files: set[Path] = set()
    for d in search_dirs:
        for fname in ("reels.jsonl", "posts.jsonl", "videos.jsonl", "reels.json", "posts.json"):
            fpath = d / fname
            if not fpath.exists() or fpath in seen_files:
                continue
            seen_files.add(fpath)
            try:
                if fpath.suffix == ".jsonl":
                    items = [
                        json.loads(line)
                        for line in fpath.read_text(encoding="utf-8", errors="replace").splitlines()
                        if line.strip()
                    ]
                else:
                    loaded = json.loads(fpath.read_text(encoding="utf-8", errors="replace"))
                    items = loaded if isinstance(loaded, list) else []
            except (OSError, json.JSONDecodeError):
                continue
            for obj in items:
                if not isinstance(obj, dict):
                    continue
                dms = obj.get("duration_ms")
                if isinstance(dms, (int, float)) and dms > 0:
                    sec = float(dms) / 1000.0
                    if obj.get("id"):
                        durations[str(obj["id"])] = sec
                    if obj.get("local_path"):
                        durations[str(obj["local_path"])] = sec
    return durations


def _has_mp4_header(path: Path) -> bool:
    try:
        head = path.open("rb").read(32)
    except OSError:
        return False
    return len(head) >= 12 and b"ftyp" in head[:32]


def _inspect_single_mp4(
    mp4_path: Path,
    *,
    meta_durations: dict[str, float],
    ffprobe_path: str | None,
) -> MediaCheckResult:
    if not mp4_path.exists():
        return MediaCheckResult(mp4_path, 0, None, None, "none", "unknown", "FAIL", "File not found")

    size = mp4_path.stat().st_size
    if size <= 0:
        return MediaCheckResult(mp4_path, 0, None, None, "none", "unknown", "FAIL", "Zero-byte file")

    meta_dur = meta_durations.get(mp4_path.stem)
    if meta_dur is None:
        for key, val in meta_durations.items():
            if key.endswith("/" + mp4_path.name) or key == mp4_path.name:
                meta_dur = val
                break

    if not ffprobe_path:
        if not _has_mp4_header(mp4_path):
            return MediaCheckResult(
                mp4_path, size, None, meta_dur, "unknown", "unknown", "FAIL", "Truncated/corrupt MP4 header (ffprobe missing)"
            )
        return MediaCheckResult(
            mp4_path, size, None, meta_dur, "unknown", "unknown", "PASS", "ffprobe missing (header+size OK)"
        )

    cmd = [
        ffprobe_path,
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(mp4_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        return MediaCheckResult(
            mp4_path, size, None, meta_dur, "none", "unknown", "FAIL", f"ffprobe failed (exit {proc.returncode})"
        )

    try:
        data: dict[str, Any] = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return MediaCheckResult(mp4_path, size, None, meta_dur, "none", "unknown", "FAIL", f"ffprobe JSON error: {exc}")

    fmt = data.get("format") or {}
    streams = data.get("streams") or []
    dur_raw = fmt.get("duration")
    dur_s = float(dur_raw) if dur_raw is not None else None

    video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    if video_stream and video_stream.get("width") and video_stream.get("height"):
        resolution = f"{video_stream['width']}x{video_stream['height']}"
    else:
        resolution = "none"

    audio = "yes" if any(s.get("codec_type") == "audio" for s in streams) else "no"

    if dur_s is None or dur_s <= 0:
        return MediaCheckResult(mp4_path, size, dur_s, meta_dur, resolution, audio, "FAIL", "Missing or zero duration")
    if meta_dur is not None and abs(dur_s - meta_dur) > max(2.5, meta_dur * 0.15):
        return MediaCheckResult(
            mp4_path,
            size,
            dur_s,
            meta_dur,
            resolution,
            audio,
            "FAIL",
            f"Duration mismatch: actual={dur_s:.2f}s meta={meta_dur:.2f}s",
        )

    return MediaCheckResult(mp4_path, size, dur_s, meta_dur, resolution, audio, "PASS")


def check_media_target(target: Path, *, ffprobe_path: str | None = None) -> tuple[list[MediaCheckResult], bool]:
    """Inspect a single .mp4 or scan a directory recursively for .mp4 files."""
    probe = ffprobe_path if ffprobe_path is not None else shutil.which("ffprobe")
    if target.is_file():
        files = [target]
    elif target.is_dir():
        files = sorted(target.rglob("*.mp4"))
    else:
        return [MediaCheckResult(target, 0, None, None, "none", "unknown", "FAIL", f"Path not found: {target}")], False

    if not files:
        return [], True

    meta_durations = _load_meta_durations(target)
    results = [_inspect_single_mp4(f, meta_durations=meta_durations, ffprobe_path=probe) for f in files]
    return results, bool(probe)


def inspect_mp4(media_path: Path) -> int:
    """Backwards-compatible single-file inspection helper returning process exit code."""
    results, has_probe = check_media_target(media_path)
    res = results[0]
    if not res.ok:
        print(f"[FAIL] file={res.path.name} | reason={res.reason}", file=sys.stderr)
        return 1
    if not has_probe:
        print(f"ffprobe missing: {res.path.name} size={res.size_bytes}B header OK (install FFmpeg/ffprobe for full check).")
        return 0
    dur_str = f"{res.duration_s:.2f}s" if res.duration_s is not None else "unknown"
    print(f"file={res.path.name} | duration={dur_str} | resolution={res.resolution} | audio={res.audio}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify downloaded .mp4 files via size, header, and ffprobe.")
    parser.add_argument("target", nargs="?", type=Path, default=Path("output"), help="MP4 file or directory")
    args = parser.parse_args(argv)

    results, has_probe = check_media_target(args.target)
    if not results:
        print(f"No .mp4 files found under {args.target}")
        return 0

    console = Console()
    if not has_probe:
        console.print("[yellow]ffprobe missing: checking zero-byte, MP4 headers, and metadata presence only.[/yellow]")

    table = Table(title="Media Integrity Check")
    table.add_column("File", style="cyan")
    table.add_column("Bytes", justify="right")
    table.add_column("Duration", justify="right")
    table.add_column("Meta Dur", justify="right")
    table.add_column("Resolution", justify="center")
    table.add_column("Audio", justify="center")
    table.add_column("Status", justify="center")
    table.add_column("Notes")

    for res in results:
        dur_str = f"{res.duration_s:.2f}s" if res.duration_s is not None else "-"
        meta_str = f"{res.meta_duration_s:.2f}s" if res.meta_duration_s is not None else "-"
        badge = "[green]PASS[/green]" if res.ok else "[red bold]FAIL[/red bold]"
        table.add_row(res.path.name, f"{res.size_bytes:,}", dur_str, meta_str, res.resolution, res.audio, badge, res.reason)

    console.print(table)
    return 0 if all(r.ok for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
