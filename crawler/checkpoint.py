"""SQLite checkpoint store for idempotent, resumable crawling."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel


def _utc_now_iso() -> str:
    return datetime.now(tz=timezone.utc).isoformat()


def merge_payload_dicts(
    existing: dict[str, Any] | None,
    incoming: dict[str, Any],
    *,
    overwrite_fields: frozenset[str] = frozenset(),
) -> tuple[dict[str, Any], bool]:
    """Fill None/empty fields in existing from incoming (or overwrite explicit fields)."""
    if not existing:
        return dict(incoming), True

    merged = dict(existing)
    changed = False
    for key, nxt in incoming.items():
        if key in overwrite_fields:
            if merged.get(key) != nxt:
                merged[key] = nxt
                changed = True
            continue
        if nxt is None:
            continue
        cur = merged.get(key)
        if cur is None or (isinstance(cur, (list, dict)) and not cur and nxt):
            merged[key] = nxt
            changed = True

    if any(k in merged for k in ("reaction_count", "comment_count", "share_count", "counts_missing_reason")):
        r = merged.get("reaction_count")
        c = merged.get("comment_count")
        s = merged.get("share_count")
        if r is not None and c is not None and s is not None:
            if merged.get("counts_missing_reason") is not None:
                merged["counts_missing_reason"] = None
                changed = True
        else:
            if merged.get("counts_missing_reason") != "not_in_response":
                merged["counts_missing_reason"] = "not_in_response"
                changed = True

    return merged, changed


@dataclass(frozen=True)
class SectionResumeState:
    """Persisted checkpoint status for a single profile section."""

    profile_id: str
    section_name: str
    status: str
    last_cursor: str | None
    stop_reason: str | None
    updated_at: str


class CheckpointStore:
    """SQLite-backed idempotent checkpoint and deduplication store."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path))
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def __enter__(self) -> CheckpointStore:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def flush(self) -> None:
        """Commit any pending SQLite work and checkpoint the WAL safely."""
        try:
            self._conn.commit()
            if str(self.db_path) != ":memory:":
                self._conn.execute("PRAGMA wal_checkpoint(PASSIVE);")
        except sqlite3.Error:
            pass

    def close(self) -> None:
        """Flush and close the underlying SQLite connection."""
        self.flush()
        self._conn.close()

    def _init_schema(self) -> None:
        with self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS profiles (
                    profile_id TEXT PRIMARY KEY,
                    url TEXT,
                    name TEXT,
                    status TEXT NOT NULL DEFAULT 'in_progress',
                    updated_at TEXT NOT NULL
                );
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sections (
                    profile_id TEXT NOT NULL,
                    section_name TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    last_cursor TEXT,
                    stop_reason TEXT,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (profile_id, section_name)
                );
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS items (
                    profile_id TEXT NOT NULL,
                    item_type TEXT NOT NULL,
                    fb_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (profile_id, item_type, fb_id)
                );
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS media (
                    profile_id TEXT NOT NULL,
                    url TEXT NOT NULL,
                    item_id TEXT,
                    media_type TEXT,
                    local_path TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    bytes_written INTEGER NOT NULL DEFAULT 0,
                    sha256 TEXT,
                    section_name TEXT,
                    last_error TEXT,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (profile_id, url)
                );
                """
            )
            existing_cols = {
                row["name"]
                for row in self._conn.execute("PRAGMA table_info(media);").fetchall()
            }
            for col_name, col_def in (
                ("bytes_written", "INTEGER NOT NULL DEFAULT 0"),
                ("sha256", "TEXT"),
                ("section_name", "TEXT"),
            ):
                if col_name not in existing_cols:
                    self._conn.execute(f"ALTER TABLE media ADD COLUMN {col_name} {col_def};")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS daily_usage (
                    day_utc TEXT PRIMARY KEY,
                    actions_used INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_items_lookup ON items (profile_id, item_type, fb_id);"
            )

    def upsert_profile(
        self,
        profile_id: str,
        *,
        url: str | None = None,
        name: str | None = None,
        status: str = "in_progress",
    ) -> None:
        """Create or update a profile tracking record."""
        now = _utc_now_iso()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO profiles (profile_id, url, name, status, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(profile_id) DO UPDATE SET
                    url = COALESCE(excluded.url, profiles.url),
                    name = COALESCE(excluded.name, profiles.name),
                    status = excluded.status,
                    updated_at = excluded.updated_at;
                """,
                (profile_id, url, name, status, now),
            )

    def save_cursor(
        self,
        profile_id: str,
        section_name: str,
        cursor: str | None,
        *,
        status: str = "in_progress",
        stop_reason: str | None = None,
    ) -> None:
        """Persist the latest pagination cursor for a section."""
        now = _utc_now_iso()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO sections (profile_id, section_name, status, last_cursor, stop_reason, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(profile_id, section_name) DO UPDATE SET
                    status = excluded.status,
                    last_cursor = COALESCE(excluded.last_cursor, sections.last_cursor),
                    stop_reason = COALESCE(excluded.stop_reason, sections.stop_reason),
                    updated_at = excluded.updated_at;
                """,
                (profile_id, section_name, status, cursor, stop_reason, now),
            )

    def mark_section_done(
        self,
        profile_id: str,
        section_name: str,
        *,
        stop_reason: str = "completed",
        last_cursor: str | None = None,
    ) -> None:
        """Mark a section as completed with its terminal stop reason."""
        now = _utc_now_iso()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO sections (profile_id, section_name, status, last_cursor, stop_reason, updated_at)
                VALUES (?, ?, 'done', ?, ?, ?)
                ON CONFLICT(profile_id, section_name) DO UPDATE SET
                    status = 'done',
                    last_cursor = COALESCE(excluded.last_cursor, sections.last_cursor),
                    stop_reason = excluded.stop_reason,
                    updated_at = excluded.updated_at;
                """,
                (profile_id, section_name, last_cursor, stop_reason, now),
            )

    def get_resume_state(
        self,
        profile_id: str,
        section_name: str | None = None,
    ) -> SectionResumeState | dict[str, SectionResumeState] | None:
        """Load persisted section state(s) for resuming an interrupted crawl."""
        if section_name is not None:
            row = self._conn.execute(
                """
                SELECT profile_id, section_name, status, last_cursor, stop_reason, updated_at
                FROM sections
                WHERE profile_id = ? AND section_name = ?;
                """,
                (profile_id, section_name),
            ).fetchone()
            if row is None:
                return None
            return SectionResumeState(
                profile_id=row["profile_id"],
                section_name=row["section_name"],
                status=row["status"],
                last_cursor=row["last_cursor"],
                stop_reason=row["stop_reason"],
                updated_at=row["updated_at"],
            )

        rows = self._conn.execute(
            """
            SELECT profile_id, section_name, status, last_cursor, stop_reason, updated_at
            FROM sections
            WHERE profile_id = ?;
            """,
            (profile_id,),
        ).fetchall()
        return {
            row["section_name"]: SectionResumeState(
                profile_id=row["profile_id"],
                section_name=row["section_name"],
                status=row["status"],
                last_cursor=row["last_cursor"],
                stop_reason=row["stop_reason"],
                updated_at=row["updated_at"],
            )
            for row in rows
        }

    def upsert_item(
        self,
        profile_id: str,
        item_type: str,
        fb_id: str,
        payload: BaseModel | dict[str, Any],
    ) -> bool:
        """Insert an item deduplicated by (profile_id, item_type, fb_id); returns True if new."""
        if isinstance(payload, BaseModel):
            serialized = payload.model_dump_json()
        else:
            serialized = json.dumps(payload, default=str)

        now = _utc_now_iso()
        with self._conn:
            cursor = self._conn.execute(
                """
                INSERT OR IGNORE INTO items (profile_id, item_type, fb_id, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?);
                """,
                (profile_id, item_type, fb_id, serialized, now),
            )
        return cursor.rowcount > 0

    def get_item(self, profile_id: str, item_type: str, fb_id: str) -> dict[str, Any] | None:
        """Fetch the persisted JSON dict for a single item, if present."""
        row = self._conn.execute(
            "SELECT payload_json FROM items WHERE profile_id = ? AND item_type = ? AND fb_id = ? LIMIT 1;",
            (profile_id, item_type, fb_id),
        ).fetchone()
        return json.loads(row["payload_json"]) if row is not None else None

    def merge_item(
        self,
        profile_id: str,
        item_type: str,
        fb_id: str,
        payload: BaseModel | dict[str, Any],
        *,
        overwrite_fields: frozenset[str] = frozenset(),
    ) -> tuple[dict[str, Any], bool]:
        """Merge non-empty fields from payload into an existing item row (or insert if missing)."""
        if isinstance(payload, BaseModel):
            incoming = json.loads(payload.model_dump_json())
        else:
            incoming = dict(payload)

        existing = self.get_item(profile_id, item_type, fb_id)
        if existing is None:
            inserted = self.upsert_item(profile_id, item_type, fb_id, incoming)
            return incoming, inserted

        merged, changed = merge_payload_dicts(existing, incoming, overwrite_fields=overwrite_fields)
        if not changed:
            return existing, False

        serialized = json.dumps(merged, default=str)
        with self._conn:
            self._conn.execute(
                """
                UPDATE items
                SET payload_json = ?
                WHERE profile_id = ? AND item_type = ? AND fb_id = ?;
                """,
                (serialized, profile_id, item_type, fb_id),
            )
        return merged, True

    def is_item_seen(self, profile_id: str, item_type: str, fb_id: str) -> bool:
        """Check whether an item with the given Facebook ID has already been checkpointed."""
        row = self._conn.execute(
            """
            SELECT 1 FROM items
            WHERE profile_id = ? AND item_type = ? AND fb_id = ?
            LIMIT 1;
            """,
            (profile_id, item_type, fb_id),
        ).fetchone()
        return row is not None

    def get_seen_ids(self, profile_id: str, item_type: str) -> set[str]:
        """Return all persisted Facebook IDs for a profile and item_type."""
        rows = self._conn.execute(
            "SELECT fb_id FROM items WHERE profile_id = ? AND item_type = ?;",
            (profile_id, item_type),
        ).fetchall()
        return {str(row["fb_id"]) for row in rows}

    def get_items(self, profile_id: str, item_type: str | None = None) -> list[dict[str, Any]]:
        """Return deserialized item payloads stored for a profile."""
        if item_type is not None:
            rows = self._conn.execute(
                "SELECT payload_json FROM items WHERE profile_id = ? AND item_type = ? ORDER BY rowid;",
                (profile_id, item_type),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT payload_json FROM items WHERE profile_id = ? ORDER BY rowid;",
                (profile_id,),
            ).fetchall()
        return [json.loads(row["payload_json"]) for row in rows]

    def record_media(
        self,
        profile_id: str,
        url: str,
        status: str,
        *,
        item_id: str | None = None,
        media_type: str | None = None,
        local_path: str | None = None,
        bytes_written: int | None = None,
        sha256: str | None = None,
        section_name: str | None = None,
        error: str | None = None,
        increment_attempts: bool = True,
    ) -> None:
        """Record or update media download state, byte count, sha256, and attempt counter."""
        now = _utc_now_iso()
        attempt_inc = 1 if increment_attempts else 0
        written_val = int(bytes_written or 0)
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO media (
                    profile_id, url, item_id, media_type, local_path, status, attempts,
                    bytes_written, sha256, section_name, last_error, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(profile_id, url) DO UPDATE SET
                    item_id = COALESCE(excluded.item_id, media.item_id),
                    media_type = COALESCE(excluded.media_type, media.media_type),
                    local_path = COALESCE(excluded.local_path, media.local_path),
                    status = excluded.status,
                    attempts = media.attempts + ?,
                    bytes_written = CASE WHEN excluded.bytes_written > 0 THEN excluded.bytes_written ELSE media.bytes_written END,
                    sha256 = COALESCE(excluded.sha256, media.sha256),
                    section_name = COALESCE(excluded.section_name, media.section_name),
                    last_error = excluded.last_error,
                    updated_at = excluded.updated_at;
                """,
                (
                    profile_id,
                    url,
                    item_id,
                    media_type,
                    local_path,
                    status,
                    attempt_inc,
                    written_val,
                    sha256,
                    section_name,
                    error,
                    now,
                    attempt_inc,
                ),
            )
            if status == "done" and item_id and media_type and media_type != "image":
                self._conn.execute(
                    """
                    DELETE FROM media
                    WHERE profile_id = ? AND item_id = ? AND media_type = ? AND status = 'expired' AND url != ?;
                    """,
                    (profile_id, item_id, media_type, url),
                )

    def clear_expired_for_item(self, profile_id: str, item_id: str) -> None:
        """Remove obsolete expired media rows for an item after all of its assets download cleanly."""
        with self._conn:
            self._conn.execute(
                "DELETE FROM media WHERE profile_id = ? AND item_id = ? AND status = 'expired';",
                (profile_id, item_id),
            )

    def get_daily_actions(self, day_utc: str | None = None) -> int:
        """Return total network actions recorded for a UTC calendar day (defaults to today)."""
        day_key = day_utc or datetime.now(tz=timezone.utc).date().isoformat()
        row = self._conn.execute(
            "SELECT actions_used FROM daily_usage WHERE day_utc = ?;",
            (day_key,),
        ).fetchone()
        return int(row["actions_used"]) if row is not None else 0

    def add_daily_actions(self, delta: int = 1, *, day_utc: str | None = None) -> int:
        """Atomically increment recorded network actions for today (UTC) and return the new total."""
        if delta <= 0:
            return self.get_daily_actions(day_utc)
        day_key = day_utc or datetime.now(tz=timezone.utc).date().isoformat()
        now = _utc_now_iso()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO daily_usage (day_utc, actions_used, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(day_utc) DO UPDATE SET
                    actions_used = daily_usage.actions_used + excluded.actions_used,
                    updated_at = excluded.updated_at;
                """,
                (day_key, int(delta), now),
            )
        return self.get_daily_actions(day_key)

    def get_last_profile_finished_epoch(self) -> float | None:
        """Return UTC epoch seconds when the most recent profile completed, if any."""
        row = self._conn.execute(
            "SELECT MAX(updated_at) AS last_ts FROM profiles WHERE status = 'done';"
        ).fetchone()
        raw = row["last_ts"] if row is not None else None
        if not raw:
            return None
        try:
            return datetime.fromisoformat(str(raw)).timestamp()
        except ValueError:
            return None

    def get_media_record(self, profile_id: str, url: str) -> dict[str, Any] | None:
        """Return the checkpointed media row for (profile_id, url) if present."""
        row = self._conn.execute(
            "SELECT * FROM media WHERE profile_id = ? AND url = ?;",
            (profile_id, url),
        ).fetchone()
        return dict(row) if row is not None else None

    def get_media_by_status(self, profile_id: str, status: str) -> list[dict[str, Any]]:
        """Return all media rows matching status for a profile."""
        rows = self._conn.execute(
            "SELECT * FROM media WHERE profile_id = ? AND status = ? ORDER BY rowid;",
            (profile_id, status),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_media_status_counts(self, profile_id: str) -> dict[str, Any]:
        """Return per-section and overall media counts grouped by download status."""
        rows = self._conn.execute(
            "SELECT section_name, status, COUNT(*) AS cnt FROM media WHERE profile_id = ? GROUP BY section_name, status;",
            (profile_id,),
        ).fetchall()
        overall: dict[str, int] = {"done": 0, "failed": 0, "expired": 0, "pending": 0}
        by_section: dict[str, dict[str, int]] = {}
        for row in rows:
            sec = str(row["section_name"] or "other")
            st = str(row["status"])
            cnt = int(row["cnt"])
            overall[st] = overall.get(st, 0) + cnt
            sec_map = by_section.setdefault(sec, {"done": 0, "failed": 0, "expired": 0, "pending": 0})
            sec_map[st] = sec_map.get(st, 0) + cnt
        return {"overall": overall, "by_section": by_section}
