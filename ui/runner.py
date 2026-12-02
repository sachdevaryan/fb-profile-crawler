"""Subprocess crawl runner with live structured log parsing and SSE fan-out."""

from __future__ import annotations

import os
import queue
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from crawler.main import parse_sections_arg

_LOG_LINE_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}(?:,\d+)?)\s+(?P<level>DEBUG|INFO|WARNING|ERROR|CRITICAL)\s+(?P<logger>[^:]+):\s*(?P<msg>.*)$"
)
_CTX_RE = re.compile(r"^\[(?P<profile>[^:\]]+):(?P<section>[^\]]+)\]\s*(?P<rest>.*)$")


def parse_log_line(raw: str, seq: int) -> dict[str, Any]:
    """Parse one crawler log line into a structured dict for rich UI presentation."""
    text = raw.rstrip("\r\n")
    m = _LOG_LINE_RE.match(text)
    if not m:
        level = "ERROR" if ("[ERROR]" in text or "[BLOCKED]" in text or "[CIRCUIT BREAKER]" in text) else "INFO"
        if "[WARNING]" in text:
            level = "WARNING"
        return {
            "seq": seq,
            "ts": "",
            "level": level,
            "logger": "stdout",
            "profile": None,
            "section": None,
            "message": text,
            "raw": text,
        }

    msg = m.group("msg")
    profile = None
    section = None
    cm = _CTX_RE.match(msg)
    if cm:
        profile = cm.group("profile")
        section = cm.group("section")
    return {
        "seq": seq,
        "ts": m.group("ts").split(" ")[-1],
        "level": m.group("level"),
        "logger": m.group("logger").strip(),
        "profile": profile,
        "section": section,
        "message": msg,
        "raw": text,
    }


@dataclass
class CrawlJobState:
    status: str = "idle"  # idle | running | completed | stopped | error
    urls: list[str] | None = None
    sections: list[str] | None = None
    started_at: float | None = None
    finished_at: float | None = None
    exit_code: int | None = None
    active_profile: str | None = None
    active_section: str | None = None
    error: str | None = None


class CrawlProcessManager:
    """Manage one sequential crawler subprocess and stream its logs to SSE listeners."""

    def __init__(
        self,
        *,
        repo_root: Path,
        python_exe: Path | None = None,
        config_path: Path | None = None,
        popen_fn: Callable[..., Any] = subprocess.Popen,
        max_log_lines: int = 1000,
    ) -> None:
        self.repo_root = repo_root
        self.python_exe = python_exe or Path(sys.executable)
        self.config_path = config_path or (repo_root / "config.yaml")
        self._popen = popen_fn
        self._lock = threading.Lock()
        self._proc: Any | None = None
        self._temp_urls_file: Path | None = None
        self._state = CrawlJobState()
        self._logs: deque[dict[str, Any]] = deque(maxlen=max_log_lines)
        self._seq = 0
        self._subscribers: set[queue.Queue[dict[str, Any] | None]] = set()

    def status(self) -> dict[str, Any]:
        with self._lock:
            now = time.time()
            elapsed = None
            if self._state.started_at is not None:
                end = self._state.finished_at if self._state.finished_at is not None else now
                elapsed = round(max(0.0, end - self._state.started_at), 1)
            return {
                "status": self._state.status,
                "urls": list(self._state.urls or []),
                "sections": list(self._state.sections or []),
                "started_at": self._state.started_at,
                "finished_at": self._state.finished_at,
                "elapsed_seconds": elapsed,
                "exit_code": self._state.exit_code,
                "active_profile": self._state.active_profile,
                "active_section": self._state.active_section,
                "error": self._state.error,
                "log_count": self._seq,
            }

    def recent_logs(self, after_seq: int = 0) -> list[dict[str, Any]]:
        with self._lock:
            return [entry for entry in self._logs if entry["seq"] > after_seq]

    def subscribe(self) -> tuple[queue.Queue[dict[str, Any] | None], list[dict[str, Any]]]:
        q: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=500)
        with self._lock:
            backlog = list(self._logs)
            self._subscribers.add(q)
        return q, backlog

    def unsubscribe(self, q: queue.Queue[dict[str, Any] | None]) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def _emit_log(self, raw_line: str) -> None:
        with self._lock:
            self._seq += 1
            entry = parse_log_line(raw_line, self._seq)
            if entry["profile"]:
                self._state.active_profile = entry["profile"]
            if entry["section"]:
                self._state.active_section = entry["section"]
            self._logs.append(entry)
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait(entry)
            except queue.Full:
                pass

    def _broadcast_status_marker(self) -> None:
        with self._lock:
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait({"event": "status", "status": self.status()})
            except queue.Full:
                pass

    def start(
        self,
        *,
        urls: list[str],
        sections: str = "all",
        max_items: int | None = None,
        resume: bool = True,
        skip_media: bool = False,
        mode: str = "normal",
        allow_fast: bool = False,
    ) -> dict[str, Any]:
        clean_urls = [u.strip() for u in urls if u and u.strip()]
        if not clean_urls:
            raise ValueError("Provide at least one Facebook URL.")
        parsed_sections = parse_sections_arg(sections)

        with self._lock:
            if self._state.status == "running" and self._proc is not None and self._proc.poll() is None:
                raise RuntimeError("A crawl is already running.")

            self._logs.clear()
            self._seq = 0
            fd, tmp_name = tempfile.mkstemp(prefix="fb_ui_urls_", suffix=".txt")
            os.close(fd)
            tmp_path = Path(tmp_name)
            tmp_path.write_text("\n".join(clean_urls) + "\n", encoding="utf-8")
            self._temp_urls_file = tmp_path

            cmd: list[str] = [
                str(self.python_exe),
                "-u",
                "-m",
                "crawler.main",
                "--config",
                str(self.config_path),
                "--urls-file",
                str(tmp_path),
                "--sections",
                ",".join(parsed_sections),
            ]
            if max_items is not None and int(max_items) > 0:
                cmd.extend(["--max-items", str(int(max_items))])
            if mode == "repair":
                cmd.append("--repair")
            elif mode == "repair_media":
                cmd.append("--repair-media")
            elif resume:
                cmd.append("--resume")
            if skip_media:
                cmd.append("--skip-media")
            if allow_fast:
                cmd.append("--allow-fast")

            env = dict(os.environ)
            env["PYTHONUNBUFFERED"] = "1"
            popen_kwargs: dict[str, Any] = {
                "cwd": str(self.repo_root),
                "stdout": subprocess.PIPE,
                "stderr": subprocess.STDOUT,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "bufsize": 1,
                "env": env,
            }
            if os.name == "nt":
                popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)

            proc = self._popen(cmd, **popen_kwargs)
            self._proc = proc
            self._state = CrawlJobState(
                status="running",
                urls=clean_urls,
                sections=list(parsed_sections),
                started_at=time.time(),
            )

        self._emit_log(f"Started crawl for {len(clean_urls)} URL(s) | sections={','.join(parsed_sections)}")
        t = threading.Thread(target=self._pump_output, args=(proc,), daemon=True)
        t.start()
        return self.status()

    def _pump_output(self, proc: Any) -> None:
        try:
            stdout = getattr(proc, "stdout", None)
            if stdout is not None:
                for line in stdout:
                    if line.strip():
                        self._emit_log(line)
            code = int(proc.wait())
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self._state.status = "error"
                self._state.error = str(exc)
                self._state.finished_at = time.time()
            self._emit_log(f"[ERROR] Runner exception: {exc}")
            self._broadcast_status_marker()
            return

        with self._lock:
            self._state.exit_code = code
            self._state.finished_at = time.time()
            if code == 0:
                self._state.status = "completed"
            elif code == 130:
                self._state.status = "stopped"
            else:
                self._state.status = "error"
            tmp = self._temp_urls_file
            self._temp_urls_file = None
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        self._emit_log(f"Process finished with exit code {code}")
        self._broadcast_status_marker()

    def stop(self) -> dict[str, Any]:
        """Request graceful shutdown (SIGINT / CTRL_BREAK_EVENT) so checkpoints flush cleanly."""
        with self._lock:
            proc = self._proc
            if proc is None or proc.poll() is not None:
                return self.status()
        self._emit_log("[WARNING] Stop requested — sending graceful interrupt to flush checkpoint...")
        try:
            if os.name == "nt" and hasattr(signal, "CTRL_BREAK_EVENT"):
                proc.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                proc.send_signal(signal.SIGINT)
        except (OSError, AttributeError, ValueError):
            proc.terminate()
        return self.status()

