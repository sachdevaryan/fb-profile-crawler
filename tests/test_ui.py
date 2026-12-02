"""Offline tests for the localhost Dashboard UI, SSE/log runner, safe media serving, and stats APIs."""

from __future__ import annotations

import io
import json
import threading
import time
from pathlib import Path
from typing import Any

import httpx

from crawler.checkpoint import CheckpointStore
from ui.data import resolve_safe_media_path
from ui.runner import CrawlProcessManager, parse_log_line
from ui.server import create_server


class _FakeProcess:
    def __init__(self, lines: list[str], *, block_until_signal: bool = False) -> None:
        self._lines = lines
        self._block = block_until_signal
        self._stopped = threading.Event()
        self.signals: list[int] = []
        self.returncode: int | None = None
        self.stdout = self._iter_lines()

    def _iter_lines(self) -> Any:
        for line in self._lines:
            yield line
        if self._block:
            self._stopped.wait(timeout=3.0)

    def poll(self) -> int | None:
        return self.returncode

    def send_signal(self, sig: int) -> None:
        self.signals.append(sig)
        self.returncode = 130
        self._stopped.set()

    def terminate(self) -> None:
        self.returncode = 130
        self._stopped.set()

    def wait(self) -> int:
        if self._block:
            self._stopped.wait(timeout=3.0)
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


def test_ui_server_refuses_non_loopback_bind(tmp_path: Path) -> None:
    """create_server rejects non-loopback bind hosts."""
    raised = False
    try:
        create_server(host="0.0.0.0", port=0, output_dir=tmp_path)
    except ValueError:
        raised = True
    assert raised is True


def test_ui_overview_profile_detail_and_safe_media_serving(tmp_path: Path) -> None:
    """Dashboard APIs return profile stats/items and /media rejects path traversal and non-media files."""
    out_dir = tmp_path / "output"
    pdir = out_dir / "prof_ui"
    (pdir / "media" / "reels").mkdir(parents=True)
    mp4_bytes = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"
    (pdir / "media" / "reels" / "r1.mp4").write_bytes(mp4_bytes)

    db_path = out_dir / "checkpoints.sqlite"
    store = CheckpointStore(db_path)
    store.add_daily_actions(12)
    store.close()

    secret_file = tmp_path / "secret.mp4"
    secret_file.write_bytes(b"outside_output_dir")

    (pdir / "profile.json").write_text(
        json.dumps(
            {
                "id": "prof_ui",
                "name": "UI Brand",
                "username": "uibrand",
                "category": "Creator",
                "bio": "Testing UI",
                "url": "https://www.facebook.com/uibrand",
                "follower_count": 4200,
                "follower_count_text": "4.2K followers",
            }
        ),
        encoding="utf-8",
    )
    (pdir / "about.json").write_text(
        json.dumps([{"id": "ab1", "title": "Category", "values": ["Creator"], "fields": []}]),
        encoding="utf-8",
    )
    (pdir / "posts.jsonl").write_text(
        json.dumps({"id": "p1", "text": "Launch post", "reaction_count": 5, "comment_count": 1, "share_count": 0}) + "\n",
        encoding="utf-8",
    )
    (pdir / "reels.jsonl").write_text(
        json.dumps(
            {
                "id": "r1",
                "title": "Demo clip",
                "local_path": "media/reels/r1.mp4",
                "quality_chosen": "HD",
                "reaction_count": 9,
                "comment_count": 2,
                "share_count": 1,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (pdir / "summary.json").write_text(
        json.dumps(
            {
                "profile_id": "prof_ui",
                "availability": "OK",
                "counts": {"posts": 1, "reels": 1, "about": 1},
                "count_fill_rate": {"reels": {"total": 1, "reaction_count": 1.0}},
                "media_counts": {"overall": {"done": 1, "failed": 0, "expired": 0, "pending": 0}, "by_section": {}},
                "stop_reasons": {"posts": "END_OF_FEED", "reels": "END_OF_FEED"},
                "gaps": [],
            }
        ),
        encoding="utf-8",
    )

    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(f"paths:\n  output_dir: {out_dir}\n  checkpoint_db: {db_path}\n", encoding="utf-8")

    server = create_server(host="127.0.0.1", port=0, repo_root=tmp_path, output_dir=out_dir, config_path=cfg_path)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    try:
        with httpx.Client(base_url=base, timeout=5.0) as client:
            html_res = client.get("/")
            assert html_res.status_code == 200 and "FB Profile Crawler" in html_res.text

            ov = client.get("/api/overview").json()
            assert ov["totals"]["profiles"] == 1
            assert ov["totals"]["posts"] == 1
            assert ov["totals"]["reels"] == 1
            assert ov["daily_budget"]["used"] == 12

            detail = client.get("/api/profiles/prof_ui").json()
            assert detail["card"]["name"] == "UI Brand"
            assert len(detail["about"]) == 1

            reels = client.get("/api/profiles/prof_ui/reels?q=Demo").json()
            assert reels["total"] == 1
            assert reels["items"][0]["local_url"] == "/media/prof_ui/media/reels/r1.mp4"

            vid_res = client.get("/media/prof_ui/media/reels/r1.mp4")
            assert vid_res.status_code == 200 and vid_res.content == mp4_bytes

            range_res = client.get("/media/prof_ui/media/reels/r1.mp4", headers={"Range": "bytes=0-3"})
            assert range_res.status_code == 206 and range_res.content == mp4_bytes[:4]

            # Path traversal and non-media files must be blocked
            assert resolve_safe_media_path(out_dir, "../secret.mp4") is None
            assert client.get("/media/prof_ui/../../secret.mp4").status_code == 404
            assert client.get("/media/checkpoints.sqlite").status_code == 404
    finally:
        server.shutdown()
        server.server_close()


def test_ui_launcher_start_logs_conflict_and_stop(tmp_path: Path) -> None:
    """Launcher starts fake subprocess, parses logs, blocks concurrent start (409), and stops cleanly."""
    launched_cmds: list[list[str]] = []
    fake_proc = _FakeProcess(
        [
            "2026-12-03 00:30:01,100 INFO crawler.sections.engine: [prof1:posts] scroll=1 new=5 total=5\n",
        ],
        block_until_signal=True,
    )

    def fake_popen(cmd: list[str], **_: Any) -> _FakeProcess:
        launched_cmds.append(cmd)
        return fake_proc

    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text("paths:\n  output_dir: out\n", encoding="utf-8")
    urls_path = tmp_path / "urls.txt"
    urls_path.write_text("https://www.facebook.com/brandone\n", encoding="utf-8")

    mgr = CrawlProcessManager(repo_root=tmp_path, config_path=cfg_path, popen_fn=fake_popen)
    server = create_server(
        host="127.0.0.1",
        port=0,
        repo_root=tmp_path,
        output_dir=tmp_path / "out",
        config_path=cfg_path,
        urls_file=urls_path,
        manager=mgr,
    )
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    try:
        with httpx.Client(base_url=base, timeout=5.0) as client:
            saved = client.get("/api/urls").json()
            assert saved["urls"] == ["https://www.facebook.com/brandone"]

            est = client.post(
                "/api/estimate",
                json={"urls_text": "https://www.facebook.com/brandone", "sections": "posts,reels", "max_items": 20},
            )
            assert est.status_code == 200 and est.json()["profile_count"] == 1

            start_res = client.post(
                "/api/crawl/start",
                json={"urls_text": "https://www.facebook.com/brandone", "sections": "posts,reels", "max_items": 10},
            )
            assert start_res.status_code == 202
            assert start_res.json()["status"] == "running"

            # Second start while running returns 409 Conflict
            dup_res = client.post(
                "/api/crawl/start",
                json={"urls_text": "https://www.facebook.com/brandtwo"},
            )
            assert dup_res.status_code == 409

            time.sleep(0.05)
            logs_res = client.get("/api/logs").json()
            assert any(entry.get("profile") == "prof1" and entry.get("section") == "posts" for entry in logs_res["logs"])

            stop_res = client.post("/api/crawl/stop", json={})
            assert stop_res.status_code == 200
            time.sleep(0.05)
            assert len(fake_proc.signals) == 1
            assert client.get("/api/crawl/status").json()["status"] == "stopped"
    finally:
        server.shutdown()
        server.server_close()

    parsed = parse_log_line("2026-12-03 00:30:01,100 WARNING crawler.main: [prof1:reels] end signal retracted", 1)
    assert parsed["level"] == "WARNING" and parsed["profile"] == "prof1" and parsed["section"] == "reels"
    assert len(launched_cmds) == 1 and "--max-items" in launched_cmds[0]


def test_ui_renders_empty_output_and_fixture_states(tmp_path: Path) -> None:
    """UI HTML template and APIs render cleanly for both an empty output dir and a partial fixture dir."""
    empty_out = tmp_path / "empty_output"
    empty_out.mkdir()
    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(f"paths:\n  output_dir: {empty_out}\n", encoding="utf-8")

    server_empty = create_server(host="127.0.0.1", port=0, repo_root=tmp_path, output_dir=empty_out, config_path=cfg_path)
    t1 = threading.Thread(target=server_empty.serve_forever, daemon=True)
    t1.start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{server_empty.server_address[1]}", timeout=5.0) as client:
            html_res = client.get("/")
            assert html_res.status_code == 200
            for expected in (
                "FB Profile Crawler",
                "No crawled profiles in output yet",
                "Not crawled yet.",
                "Known gaps",
                "No caption",
                "Stall level:",
                "Stop reason:",
            ):
                assert expected in html_res.text
            ov_empty = client.get("/api/overview")
            assert ov_empty.status_code == 200
            assert ov_empty.json()["totals"]["profiles"] == 0
            assert ov_empty.json()["profiles"] == []
    finally:
        server_empty.shutdown()
        server_empty.server_close()

    # Fixture directory with missing avatar/cover, uncaught sections, and uncaptioned reel
    fix_out = tmp_path / "fixture_output"
    pdir = fix_out / "prof_partial"
    pdir.mkdir(parents=True)
    (pdir / "profile.json").write_text(json.dumps({"id": "prof_partial", "name": "Quiet Archive"}), encoding="utf-8")
    (pdir / "reels.jsonl").write_text(json.dumps({"id": "reel_no_cap"}) + "\n", encoding="utf-8")
    (pdir / "summary.json").write_text(
        json.dumps(
            {
                "profile_id": "prof_partial",
                "availability": "OK",
                "counts": {"reels": 1},
                "stop_reasons": {"reels": "CAP"},
                "gaps": ["reels.reaction_count missing on 1/1 items"],
            }
        ),
        encoding="utf-8",
    )

    server_fix = create_server(host="127.0.0.1", port=0, repo_root=tmp_path, output_dir=fix_out, config_path=cfg_path)
    t2 = threading.Thread(target=server_fix.serve_forever, daemon=True)
    t2.start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{server_fix.server_address[1]}", timeout=5.0) as client:
            assert client.get("/").status_code == 200
            ov = client.get("/api/overview").json()
            assert ov["totals"]["profiles"] == 1
            detail = client.get("/api/profiles/prof_partial").json()
            assert detail["card"]["profile_photo_local_url"] is None
            assert detail["card"]["cover_photo_local_url"] is None
            assert detail["summary"]["gaps"] == ["reels.reaction_count missing on 1/1 items"]
            reels = client.get("/api/profiles/prof_partial/reels").json()
            assert reels["total"] == 1 and reels["items"][0]["id"] == "reel_no_cap"
    finally:
        server_fix.shutdown()
        server_fix.server_close()


