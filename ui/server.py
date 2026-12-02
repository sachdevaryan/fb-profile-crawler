"""Localhost-only HTTP + SSE server for the crawler launcher and stats dashboard."""

from __future__ import annotations

import argparse
import json
import mimetypes
import queue
import sys
import urllib.parse
import webbrowser
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from ui.data import (
    compute_estimate,
    load_overview,
    load_profile_detail,
    load_saved_urls,
    load_section_items,
    resolve_safe_media_path,
)
from ui.runner import CrawlProcessManager

REPO_ROOT = Path(__file__).resolve().parent.parent
STATIC_INDEX = Path(__file__).resolve().parent / "static" / "index.html"


@dataclass
class AppContext:
    """Shared server state for API handlers."""

    repo_root: Path
    output_dir: Path
    config_path: Path
    urls_file: Path
    manager: CrawlProcessManager


def create_server(
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    repo_root: Path = REPO_ROOT,
    output_dir: Path | None = None,
    config_path: Path | None = None,
    urls_file: Path | None = None,
    manager: CrawlProcessManager | None = None,
) -> ThreadingHTTPServer:
    """Create a ThreadingHTTPServer bound strictly to 127.0.0.1/localhost."""
    if host not in ("127.0.0.1", "localhost"):
        raise ValueError(f"Refusing non-loopback UI bind host {host!r}; only 127.0.0.1 is allowed.")

    out_dir = (output_dir or (repo_root / "output")).resolve()
    cfg_path = (config_path or (repo_root / "config.yaml")).resolve()
    u_file = (urls_file or (repo_root / "urls.txt")).resolve()
    venv_py = repo_root / ".venv" / "Scripts" / "python.exe"
    py_exe = venv_py if venv_py.exists() else Path(sys.executable)
    mgr = manager or CrawlProcessManager(repo_root=repo_root, python_exe=py_exe, config_path=cfg_path)
    ctx = AppContext(
        repo_root=repo_root,
        output_dir=out_dir,
        config_path=cfg_path,
        urls_file=u_file,
        manager=mgr,
    )

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def handle(self) -> None:
            try:
                super().handle()
            except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                return

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return None

        def _send_json(self, code: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict[str, Any] | None:
            raw_len = self.headers.get("Content-Length", "0")
            try:
                length = int(raw_len)
            except ValueError:
                return None
            if length <= 0 or length > 1_000_000:
                return {} if length == 0 else None
            raw = self.rfile.read(length)
            try:
                obj = json.loads(raw.decode("utf-8"))
                return obj if isinstance(obj, dict) else None
            except (UnicodeDecodeError, json.JSONDecodeError):
                return None

        def _serve_static_index(self) -> None:
            if not STATIC_INDEX.exists():
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "UI index.html not found"})
                return
            body = STATIC_INDEX.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _serve_media(self, rel_path: str) -> None:
            file_path = resolve_safe_media_path(ctx.output_dir, rel_path)
            if file_path is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Media file not found"})
                return
            ctype, _ = mimetypes.guess_type(str(file_path))
            content_type = ctype or "application/octet-stream"
            size = file_path.stat().st_size
            range_hdr = self.headers.get("Range")

            if range_hdr and range_hdr.startswith("bytes="):
                spec = range_hdr[6:].strip().split(",", 1)[0]
                start_s, _, end_s = spec.partition("-")
                try:
                    start = int(start_s) if start_s else 0
                    end = int(end_s) if end_s else size - 1
                except ValueError:
                    self.send_error(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    return
                start = max(0, start)
                end = min(size - 1, end)
                if start > end or start >= size:
                    self.send_error(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    return
                chunk_len = end - start + 1
                self.send_response(HTTPStatus.PARTIAL_CONTENT)
                self.send_header("Content-Type", content_type)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.send_header("Content-Length", str(chunk_len))
                self.end_headers()
                try:
                    with file_path.open("rb") as fh:
                        fh.seek(start)
                        remaining = chunk_len
                        while remaining > 0:
                            buf = fh.read(min(65536, remaining))
                            if not buf:
                                break
                            self.wfile.write(buf)
                            remaining -= len(buf)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    return
                return

            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(size))
            self.end_headers()
            try:
                with file_path.open("rb") as fh:
                    while True:
                        buf = fh.read(65536)
                        if not buf:
                            break
                        self.wfile.write(buf)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                return

        def _serve_sse(self) -> None:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()

            q, backlog = ctx.manager.subscribe()
            try:
                init_evt = json.dumps({"event": "status", "status": ctx.manager.status()}, ensure_ascii=False)
                self.wfile.write(f"data: {init_evt}\n\n".encode("utf-8"))
                for entry in backlog:
                    payload = json.dumps({"event": "log", "entry": entry}, ensure_ascii=False)
                    self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                self.wfile.flush()

                while True:
                    try:
                        item = q.get(timeout=10.0)
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        continue
                    if item is None:
                        break
                    if "event" in item:
                        payload = json.dumps(item, ensure_ascii=False)
                    else:
                        payload = json.dumps({"event": "log", "entry": item}, ensure_ascii=False)
                    self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                ctx.manager.unsubscribe(q)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = urllib.parse.unquote(parsed.path)
            qs = urllib.parse.parse_qs(parsed.query)

            if path in ("/", "/index.html"):
                self._serve_static_index()
                return
            if path == "/api/overview":
                self._send_json(HTTPStatus.OK, load_overview(ctx.output_dir, ctx.config_path))
                return
            if path == "/api/urls":
                self._send_json(HTTPStatus.OK, {"urls": load_saved_urls(ctx.urls_file)})
                return
            if path == "/api/crawl/status":
                self._send_json(HTTPStatus.OK, ctx.manager.status())
                return
            if path == "/api/logs":
                after_seq = int((qs.get("after") or ["0"])[0] or 0)
                self._send_json(HTTPStatus.OK, {"logs": ctx.manager.recent_logs(after_seq)})
                return
            if path == "/api/logs/stream":
                self._serve_sse()
                return
            if path.startswith("/api/profiles/"):
                parts = [p for p in path[len("/api/profiles/") :].split("/") if p]
                if len(parts) == 1:
                    detail = load_profile_detail(ctx.output_dir, parts[0])
                    if detail is None:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Profile not found"})
                    else:
                        self._send_json(HTTPStatus.OK, detail)
                    return
                if len(parts) == 2:
                    q = (qs.get("q") or [""])[0]
                    limit = int((qs.get("limit") or ["200"])[0] or 200)
                    offset = int((qs.get("offset") or ["0"])[0] or 0)
                    data = load_section_items(
                        ctx.output_dir,
                        parts[0],
                        parts[1],
                        query=q,
                        limit=limit,
                        offset=offset,
                    )
                    if data is None:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Section or profile not found"})
                    else:
                        self._send_json(HTTPStatus.OK, data)
                    return
            if path.startswith("/media/"):
                self._serve_media(path[len("/media/") :])
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = urllib.parse.unquote(parsed.path)
            body = self._read_json_body()
            if body is None:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON body"})
                return

            if path == "/api/crawl/start":
                raw_urls = body.get("urls")
                if isinstance(raw_urls, str):
                    urls = [u.strip() for u in raw_urls.splitlines() if u.strip() and not u.strip().startswith("#")]
                elif isinstance(raw_urls, list):
                    urls = [str(u).strip() for u in raw_urls if str(u).strip()]
                else:
                    raw_text = str(body.get("urls_text") or "")
                    urls = [u.strip() for u in raw_text.splitlines() if u.strip() and not u.strip().startswith("#")]

                raw_max = body.get("max_items")
                max_items = int(raw_max) if raw_max not in (None, "", 0, "0") else None
                try:
                    state = ctx.manager.start(
                        urls=urls,
                        sections=str(body.get("sections") or "all"),
                        max_items=max_items,
                        resume=bool(body.get("resume", True)),
                        skip_media=bool(body.get("skip_media", False)),
                        mode=str(body.get("mode") or "normal"),
                        allow_fast=bool(body.get("allow_fast", False)),
                    )
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except RuntimeError as exc:
                    self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
                    return
                self._send_json(HTTPStatus.ACCEPTED, state)
                return

            if path == "/api/crawl/stop":
                self._send_json(HTTPStatus.OK, ctx.manager.stop())
                return

            if path == "/api/estimate":
                raw_text = str(body.get("urls_text") or "")
                urls = [u.strip() for u in raw_text.splitlines() if u.strip() and not u.strip().startswith("#")]
                raw_max = body.get("max_items")
                max_items = int(raw_max) if raw_max not in (None, "", 0, "0") else None
                try:
                    est = compute_estimate(
                        urls=urls,
                        sections_raw=str(body.get("sections") or "all"),
                        max_items=max_items,
                        skip_media=bool(body.get("skip_media", False)),
                        config_path=ctx.config_path,
                        output_dir=ctx.output_dir,
                    )
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                self._send_json(HTTPStatus.OK, est)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    server = ThreadingHTTPServer((host, port), Handler)
    server.app_context = ctx  # type: ignore[attr-defined]
    return server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Start the localhost FB Profile Crawler UI.")
    parser.add_argument("--port", type=int, default=8765, help="Localhost port (default: 8765)")
    parser.add_argument("--output-dir", type=Path, default=REPO_ROOT / "output", help="Output directory")
    parser.add_argument("--config", type=Path, default=REPO_ROOT / "config.yaml", help="Config YAML path")
    parser.add_argument("--no-browser", action="store_true", help="Do not auto-open browser tab")
    args = parser.parse_args(argv)

    server = create_server(
        host="127.0.0.1",
        port=args.port,
        output_dir=args.output_dir,
        config_path=args.config,
    )
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"FB Profile Crawler Dashboard running at {url} (127.0.0.1 only)")
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down UI server.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

