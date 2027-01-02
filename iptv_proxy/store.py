from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time
from typing import Any

log = logging.getLogger("iptv")

BUILTIN_LOCAL_SOURCE_ID = "builtin_local"
BUILTIN_MANUAL_SOURCE_ID = "builtin_manual"
_SAFE_SUB_SLUG_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _url_hash(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()[:8]


class IPTVStore:
    """Thread-safe SQLite persistence layer for sources, overrides, groups, rules, subscriptions, probes & settings."""

    SCHEMA_VERSION = 1

    def __init__(self, db_path: Path | None) -> None:
        self._db_path = db_path
        self._lock = threading.RLock()
        self._writable = False
        self._storage_error: str | None = None
        self._in_memory = False
        self._conn = self._open_connection(db_path)
        self._init_schema()

    @property
    def db_path(self) -> Path | None:
        return self._db_path

    @property
    def writable(self) -> bool:
        return self._writable and not self._in_memory

    @property
    def storage_error(self) -> str | None:
        return self._storage_error

    def storage_status(self) -> dict[str, Any]:
        return {
            "path": str(self._db_path) if self._db_path else ":memory:",
            "writable": self.writable,
            "persisted": self.writable,
            "in_memory": self._in_memory,
            "error": self._storage_error,
        }

    def _open_connection(self, db_path: Path | None) -> sqlite3.Connection:
        if db_path is None:
            self._in_memory = True
            self._writable = False
            conn = sqlite3.connect(":memory:", check_same_thread=False)
            conn.row_factory = sqlite3.Row
            return conn

        try:
            db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(db_path), timeout=5.0, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            # Verify actual write capability cleanly (catches :ro bind mounts immediately)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("CREATE TABLE IF NOT EXISTS _rw_probe (id INTEGER PRIMARY KEY)")
            conn.execute("DROP TABLE IF EXISTS _rw_probe")
            conn.commit()
            self._writable = True
            self._in_memory = False
            self._storage_error = None
            return conn
        except (OSError, sqlite3.Error) as exc:
            self._storage_error = str(exc)
            self._writable = False
            self._in_memory = True
            log.warning(
                "Cannot open writable SQLite DB at %s (%s); falling back to in-memory database.",
                db_path,
                exc,
            )
            conn = sqlite3.connect(":memory:", check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            return conn

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS schema_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sources (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    source_type TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    priority INTEGER NOT NULL DEFAULT 100,
                    proxy_mode TEXT NOT NULL DEFAULT 'ffmpeg',
                    url TEXT NOT NULL DEFAULT '',
                    refresh_interval_hours INTEGER NOT NULL DEFAULT 0,
                    user_agent TEXT NOT NULL DEFAULT '',
                    referer TEXT NOT NULL DEFAULT '',
                    video_mode TEXT NOT NULL DEFAULT '',
                    audio_mode TEXT NOT NULL DEFAULT '',
                    raw_content TEXT NOT NULL DEFAULT '',
                    epg_url TEXT NOT NULL DEFAULT '',
                    channel_count INTEGER NOT NULL DEFAULT 0,
                    last_updated_at REAL,
                    last_error TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS source_channels (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                    position INTEGER NOT NULL DEFAULT 0,
                    url TEXT NOT NULL,
                    url_hash TEXT NOT NULL,
                    name TEXT NOT NULL,
                    group_title TEXT NOT NULL DEFAULT '',
                    tvg_id TEXT NOT NULL DEFAULT '',
                    tvg_name TEXT NOT NULL DEFAULT '',
                    tvg_logo TEXT NOT NULL DEFAULT '',
                    user_agent TEXT NOT NULL DEFAULT '',
                    referer TEXT NOT NULL DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 1
                );
                CREATE INDEX IF NOT EXISTS idx_source_channels_source ON source_channels(source_id, position);
                CREATE INDEX IF NOT EXISTS idx_source_channels_url ON source_channels(url);

                CREATE TABLE IF NOT EXISTS channel_overrides (
                    url TEXT PRIMARY KEY,
                    custom_name TEXT,
                    custom_group TEXT,
                    custom_logo TEXT,
                    custom_tvg_name TEXT,
                    custom_tvg_id TEXT,
                    proxy_mode TEXT,
                    enabled INTEGER,
                    pinned INTEGER NOT NULL DEFAULT 0,
                    sort_order INTEGER,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS groups (
                    name TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL DEFAULT '',
                    sort_order INTEGER NOT NULL DEFAULT 1000,
                    enabled INTEGER NOT NULL DEFAULT 1
                );

                CREATE TABLE IF NOT EXISTS filter_rules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    pattern TEXT NOT NULL,
                    match_field TEXT NOT NULL DEFAULT 'any',
                    is_regex INTEGER NOT NULL DEFAULT 0,
                    action TEXT NOT NULL DEFAULT 'hide',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS subscriptions (
                    id TEXT PRIMARY KEY,
                    slug TEXT NOT NULL UNIQUE,
                    name TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    source_ids_json TEXT NOT NULL DEFAULT '[]',
                    groups_json TEXT NOT NULL DEFAULT '[]',
                    exclude_groups_json TEXT NOT NULL DEFAULT '[]',
                    proxy_mode_override TEXT NOT NULL DEFAULT '',
                    only_healthy INTEGER NOT NULL DEFAULT 0,
                    merge_lines INTEGER,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS probe_states (
                    url TEXT PRIMARY KEY,
                    ok INTEGER NOT NULL DEFAULT 0,
                    consecutive_failures INTEGER NOT NULL DEFAULT 0,
                    auto_hidden INTEGER NOT NULL DEFAULT 0,
                    video_codec TEXT NOT NULL DEFAULT '',
                    audio_codec TEXT NOT NULL DEFAULT '',
                    width INTEGER NOT NULL DEFAULT 0,
                    height INTEGER NOT NULL DEFAULT 0,
                    pix_fmt TEXT NOT NULL DEFAULT '',
                    can_copy_video INTEGER NOT NULL DEFAULT 0,
                    can_copy_audio INTEGER NOT NULL DEFAULT 0,
                    latency_ms INTEGER NOT NULL DEFAULT 0,
                    error TEXT NOT NULL DEFAULT '',
                    probed_at_wall REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS watch_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    slug TEXT NOT NULL,
                    name TEXT NOT NULL,
                    group_name TEXT NOT NULL DEFAULT '',
                    video TEXT NOT NULL DEFAULT '',
                    audio TEXT NOT NULL DEFAULT '',
                    started_at REAL NOT NULL,
                    ended_at REAL NOT NULL,
                    duration_s REAL NOT NULL DEFAULT 0,
                    clients_json TEXT NOT NULL DEFAULT '[]',
                    bitrate_kbps REAL,
                    bytes_served_mb REAL NOT NULL DEFAULT 0,
                    stall_restarts INTEGER NOT NULL DEFAULT 0,
                    reason TEXT NOT NULL DEFAULT ''
                );
                """
            )
            self._conn.execute(
                "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('schema_version', ?)",
                (str(self.SCHEMA_VERSION),),
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------
    def get_all_settings(self) -> dict[str, Any]:
        with self._lock:
            rows = self._conn.execute("SELECT key, value_json FROM settings").fetchall()
        out: dict[str, Any] = {}
        for r in rows:
            try:
                out[r["key"]] = json.loads(r["value_json"])
            except ValueError:
                pass
        return out

    def get_setting(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._conn.execute("SELECT value_json FROM settings WHERE key = ?", (key,)).fetchone()
        if row is None:
            return default
        try:
            return json.loads(row["value_json"])
        except ValueError:
            return default

    def set_settings(self, values: dict[str, Any]) -> None:
        if not values:
            return
        now = time.time()
        with self._lock:
            for k, v in values.items():
                if v is None:
                    self._conn.execute("DELETE FROM settings WHERE key = ?", (k,))
                else:
                    self._conn.execute(
                        "INSERT OR REPLACE INTO settings (key, value_json, updated_at) VALUES (?, ?, ?)",
                        (k, json.dumps(v, ensure_ascii=False), now),
                    )
            self._conn.commit()

    # ------------------------------------------------------------------
    # Sources & Source Channels
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_source(row: sqlite3.Row, *, include_raw: bool = False) -> dict[str, Any]:
        d: dict[str, Any] = {
            "id": row["id"],
            "name": row["name"],
            "source_type": row["source_type"],
            "enabled": bool(row["enabled"]),
            "priority": int(row["priority"]),
            "proxy_mode": row["proxy_mode"],
            "url": row["url"],
            "refresh_interval_hours": int(row["refresh_interval_hours"]),
            "user_agent": row["user_agent"],
            "referer": row["referer"],
            "video_mode": row["video_mode"],
            "audio_mode": row["audio_mode"],
            "epg_url": row["epg_url"],
            "channel_count": int(row["channel_count"]),
            "last_updated_at": row["last_updated_at"],
            "last_error": row["last_error"],
            "created_at": row["created_at"],
        }
        if include_raw:
            d["raw_content"] = row["raw_content"]
        return d

    def list_sources(self, *, include_raw: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM sources ORDER BY priority ASC, created_at ASC, id ASC"
            ).fetchall()
        return [self._row_to_source(r, include_raw=include_raw) for r in rows]

    def get_source(self, source_id: str, *, include_raw: bool = False) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM sources WHERE id = ?", (source_id,)).fetchone()
        return self._row_to_source(row, include_raw=include_raw) if row else None

    def ensure_builtin_source(
        self,
        source_id: str,
        *,
        name: str,
        source_type: str,
        priority: int,
        url: str = "",
    ) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            row = self._conn.execute("SELECT * FROM sources WHERE id = ?", (source_id,)).fetchone()
            if row is not None:
                if url and row["url"] != url:
                    self._conn.execute("UPDATE sources SET url = ? WHERE id = ?", (url, source_id))
                    self._conn.commit()
                    row = self._conn.execute("SELECT * FROM sources WHERE id = ?", (source_id,)).fetchone()
                return self._row_to_source(row)
            self._conn.execute(
                """
                INSERT INTO sources (
                    id, name, source_type, enabled, priority, proxy_mode, url,
                    refresh_interval_hours, user_agent, referer, video_mode, audio_mode,
                    raw_content, epg_url, channel_count, last_updated_at, last_error, created_at
                ) VALUES (?, ?, ?, 1, ?, 'ffmpeg', ?, 0, '', '', '', '', '', '', 0, NULL, '', ?)
                """,
                (source_id, name, source_type, priority, url, now),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM sources WHERE id = ?", (source_id,)).fetchone()
            assert row is not None
            return self._row_to_source(row)

    def create_source(
        self,
        *,
        name: str,
        source_type: str,
        enabled: bool = True,
        priority: int | None = None,
        proxy_mode: str = "ffmpeg",
        url: str = "",
        refresh_interval_hours: int = 0,
        user_agent: str = "",
        referer: str = "",
        video_mode: str = "",
        audio_mode: str = "",
        raw_content: str = "",
        epg_url: str = "",
        source_id: str | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        sid = source_id or f"src_{secrets.token_hex(4)}"
        with self._lock:
            if priority is None:
                row = self._conn.execute("SELECT COALESCE(MAX(priority), 0) AS mp FROM sources").fetchone()
                priority = int(row["mp"]) + 10 if row else 10
            self._conn.execute(
                """
                INSERT INTO sources (
                    id, name, source_type, enabled, priority, proxy_mode, url,
                    refresh_interval_hours, user_agent, referer, video_mode, audio_mode,
                    raw_content, epg_url, channel_count, last_updated_at, last_error, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, '', ?)
                """,
                (
                    sid,
                    name,
                    source_type,
                    1 if enabled else 0,
                    int(priority),
                    proxy_mode,
                    url,
                    max(0, int(refresh_interval_hours)),
                    user_agent,
                    referer,
                    video_mode,
                    audio_mode,
                    raw_content,
                    epg_url,
                    now,
                ),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM sources WHERE id = ?", (sid,)).fetchone()
            assert row is not None
            return self._row_to_source(row)

    def update_source(self, source_id: str, fields: dict[str, Any]) -> dict[str, Any] | None:
        allowed = {
            "name",
            "enabled",
            "priority",
            "proxy_mode",
            "url",
            "refresh_interval_hours",
            "user_agent",
            "referer",
            "video_mode",
            "audio_mode",
            "raw_content",
            "epg_url",
            "channel_count",
            "last_updated_at",
            "last_error",
        }
        updates: dict[str, Any] = {}
        for k, v in fields.items():
            if k not in allowed:
                continue
            if k == "enabled":
                updates[k] = 1 if v else 0
            elif k in {"priority", "refresh_interval_hours", "channel_count"}:
                updates[k] = int(v)
            else:
                updates[k] = v
        if not updates:
            return self.get_source(source_id)

        cols = ", ".join(f"{k} = ?" for k in updates)
        params = list(updates.values()) + [source_id]
        with self._lock:
            cur = self._conn.execute(f"UPDATE sources SET {cols} WHERE id = ?", params)
            self._conn.commit()
            if cur.rowcount == 0:
                return None
            row = self._conn.execute("SELECT * FROM sources WHERE id = ?", (source_id,)).fetchone()
            return self._row_to_source(row) if row else None

    def delete_source(self, source_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM sources WHERE id = ?", (source_id,))
            self._conn.commit()
            return cur.rowcount > 0

    def reorder_sources(self, source_ids: list[str]) -> None:
        with self._lock:
            for idx, sid in enumerate(source_ids):
                self._conn.execute(
                    "UPDATE sources SET priority = ? WHERE id = ?",
                    ((idx + 1) * 10, sid),
                )
            self._conn.commit()

    def replace_source_channels(
        self,
        source_id: str,
        channels: list[dict[str, Any]],
        *,
        epg_url: str | None = None,
        raw_content: str | None = None,
        last_error: str = "",
        updated_at: float | None = None,
    ) -> int:
        ts = updated_at if updated_at is not None else time.time()
        with self._lock:
            self._conn.execute("DELETE FROM source_channels WHERE source_id = ?", (source_id,))
            rows = []
            for pos, ch in enumerate(channels):
                ext = ch.get("extras") or {}
                url = str(ch["url"]).strip()
                rows.append((
                    source_id,
                    pos,
                    url,
                    _url_hash(url),
                    str(ch.get("name") or "").strip(),
                    str(ext.get("group-title") or ch.get("group_title") or "").strip(),
                    str(ext.get("tvg-id") or ch.get("tvg_id") or "").strip(),
                    str(ext.get("tvg-name") or ch.get("tvg_name") or "").strip(),
                    str(ext.get("tvg-logo") or ch.get("tvg_logo") or "").strip(),
                    str(ch.get("user_agent") or "").strip(),
                    str(ch.get("referer") or "").strip(),
                    1 if ch.get("enabled", True) else 0,
                ))
            self._conn.executemany(
                """
                INSERT INTO source_channels (
                    source_id, position, url, url_hash, name,
                    group_title, tvg_id, tvg_name, tvg_logo,
                    user_agent, referer, enabled
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            update_parts = ["channel_count = ?", "last_updated_at = ?", "last_error = ?"]
            params: list[Any] = [len(rows), ts, last_error]
            if epg_url is not None:
                update_parts.append("epg_url = ?")
                params.append(epg_url)
            if raw_content is not None:
                update_parts.append("raw_content = ?")
                params.append(raw_content)
            params.append(source_id)
            self._conn.execute(f"UPDATE sources SET {', '.join(update_parts)} WHERE id = ?", params)
            self._conn.commit()
            return len(rows)

    def append_source_channels(self, source_id: str, channels: list[dict[str, Any]]) -> int:
        ts = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(position), -1) AS mp FROM source_channels WHERE source_id = ?",
                (source_id,),
            ).fetchone()
            base_pos = int(row["mp"]) + 1 if row else 0
            rows = []
            for idx, ch in enumerate(channels):
                ext = ch.get("extras") or {}
                url = str(ch["url"]).strip()
                rows.append((
                    source_id,
                    base_pos + idx,
                    url,
                    _url_hash(url),
                    str(ch.get("name") or "").strip(),
                    str(ext.get("group-title") or ch.get("group_title") or "").strip(),
                    str(ext.get("tvg-id") or ch.get("tvg_id") or "").strip(),
                    str(ext.get("tvg-name") or ch.get("tvg_name") or "").strip(),
                    str(ext.get("tvg-logo") or ch.get("tvg_logo") or "").strip(),
                    str(ch.get("user_agent") or "").strip(),
                    str(ch.get("referer") or "").strip(),
                    1 if ch.get("enabled", True) else 0,
                ))
            self._conn.executemany(
                """
                INSERT INTO source_channels (
                    source_id, position, url, url_hash, name,
                    group_title, tvg_id, tvg_name, tvg_logo,
                    user_agent, referer, enabled
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            cnt_row = self._conn.execute(
                "SELECT COUNT(*) AS c FROM source_channels WHERE source_id = ?", (source_id,)
            ).fetchone()
            total = int(cnt_row["c"]) if cnt_row else len(rows)
            self._conn.execute(
                "UPDATE sources SET channel_count = ?, last_updated_at = ?, last_error = '' WHERE id = ?",
                (total, ts, source_id),
            )
            self._conn.commit()
            return len(rows)

    def update_manual_channel_by_url(self, old_url: str, *, new_url: str | None = None, fields: dict[str, Any] | None = None) -> bool:
        """Update a channel stored inside manual sources."""
        fields = fields or {}
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT sc.id, sc.source_id FROM source_channels sc
                JOIN sources s ON s.id = sc.source_id
                WHERE sc.url = ? AND s.source_type = 'manual'
                """,
                (old_url,),
            ).fetchall()
            if not rows:
                return False
            updates: dict[str, Any] = {}
            if new_url and new_url != old_url:
                updates["url"] = new_url
                updates["url_hash"] = _url_hash(new_url)
            for k in ("name", "group_title", "tvg_id", "tvg_name", "tvg_logo", "user_agent", "referer"):
                if k in fields and fields[k] is not None:
                    updates[k] = str(fields[k]).strip()
            if not updates:
                return True
            cols = ", ".join(f"{k} = ?" for k in updates)
            for r in rows:
                self._conn.execute(
                    f"UPDATE source_channels SET {cols} WHERE id = ?",
                    list(updates.values()) + [r["id"]],
                )
            # Migrate override & probe state when URL changed
            if new_url and new_url != old_url:
                ov = self._conn.execute("SELECT * FROM channel_overrides WHERE url = ?", (old_url,)).fetchone()
                if ov is not None:
                    self._conn.execute("DELETE FROM channel_overrides WHERE url = ?", (new_url,))
                    self._conn.execute("UPDATE channel_overrides SET url = ? WHERE url = ?", (new_url, old_url))
            self._conn.commit()
            return True

    def delete_manual_channels_by_urls(self, urls: list[str]) -> int:
        if not urls:
            return 0
        with self._lock:
            placeholders = ",".join("?" for _ in urls)
            affected_sources = [
                r["source_id"]
                for r in self._conn.execute(
                    f"""
                    SELECT DISTINCT sc.source_id FROM source_channels sc
                    JOIN sources s ON s.id = sc.source_id
                    WHERE sc.url IN ({placeholders}) AND s.source_type = 'manual'
                    """,
                    urls,
                ).fetchall()
            ]
            cur = self._conn.execute(
                f"""
                DELETE FROM source_channels
                WHERE url IN ({placeholders})
                  AND source_id IN (SELECT id FROM sources WHERE source_type = 'manual')
                """,
                urls,
            )
            now = time.time()
            for sid in affected_sources:
                cnt_row = self._conn.execute(
                    "SELECT COUNT(*) AS c FROM source_channels WHERE source_id = ?", (sid,)
                ).fetchone()
                cnt = int(cnt_row["c"]) if cnt_row else 0
                self._conn.execute(
                    "UPDATE sources SET channel_count = ?, last_updated_at = ? WHERE id = ?",
                    (cnt, now, sid),
                )
            self._conn.commit()
            return cur.rowcount

    def list_enabled_source_channels(self) -> list[dict[str, Any]]:
        """Return all source channels from enabled sources ordered by source priority and channel position."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT
                    sc.*,
                    s.name AS source_name,
                    s.source_type AS source_type,
                    s.priority AS source_priority,
                    s.proxy_mode AS source_proxy_mode,
                    s.user_agent AS source_user_agent,
                    s.referer AS source_referer,
                    s.video_mode AS source_video_mode,
                    s.audio_mode AS source_audio_mode
                FROM source_channels sc
                JOIN sources s ON s.id = sc.source_id
                WHERE s.enabled = 1 AND sc.enabled = 1
                ORDER BY s.priority ASC, s.created_at ASC, s.id ASC, sc.position ASC, sc.id ASC
                """
            ).fetchall()
        result: list[dict[str, Any]] = []
        for r in rows:
            extras: dict[str, str] = {}
            if r["tvg_id"]:
                extras["tvg-id"] = r["tvg_id"]
            if r["tvg_name"]:
                extras["tvg-name"] = r["tvg_name"]
            if r["tvg_logo"]:
                extras["tvg-logo"] = r["tvg_logo"]
            if r["group_title"]:
                extras["group-title"] = r["group_title"]
            result.append({
                "id": r["id"],
                "source_id": r["source_id"],
                "source_name": r["source_name"],
                "source_type": r["source_type"],
                "source_priority": int(r["source_priority"]),
                "source_proxy_mode": r["source_proxy_mode"],
                "source_video_mode": r["source_video_mode"],
                "source_audio_mode": r["source_audio_mode"],
                "position": int(r["position"]),
                "url": r["url"],
                "name": r["name"],
                "extras": extras,
                "user_agent": r["user_agent"] or r["source_user_agent"] or "",
                "referer": r["referer"] or r["source_referer"] or "",
            })
        return result

    # ------------------------------------------------------------------
    # Channel Overrides
    # ------------------------------------------------------------------
    def get_all_overrides(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM channel_overrides").fetchall()
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            out[r["url"]] = {
                "url": r["url"],
                "custom_name": r["custom_name"],
                "custom_group": r["custom_group"],
                "custom_logo": r["custom_logo"],
                "custom_tvg_name": r["custom_tvg_name"],
                "custom_tvg_id": r["custom_tvg_id"],
                "proxy_mode": r["proxy_mode"],
                "enabled": None if r["enabled"] is None else bool(r["enabled"]),
                "pinned": bool(r["pinned"]),
                "sort_order": r["sort_order"],
                "updated_at": r["updated_at"],
            }
        return out

    def upsert_override(self, url: str, patch: dict[str, Any]) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            existing = self._conn.execute("SELECT * FROM channel_overrides WHERE url = ?", (url,)).fetchone()
            cur: dict[str, Any] = {
                "custom_name": existing["custom_name"] if existing else None,
                "custom_group": existing["custom_group"] if existing else None,
                "custom_logo": existing["custom_logo"] if existing else None,
                "custom_tvg_name": existing["custom_tvg_name"] if existing else None,
                "custom_tvg_id": existing["custom_tvg_id"] if existing else None,
                "proxy_mode": existing["proxy_mode"] if existing else None,
                "enabled": existing["enabled"] if existing else None,
                "pinned": int(existing["pinned"]) if existing else 0,
                "sort_order": existing["sort_order"] if existing else None,
            }
            for k in ("custom_name", "custom_group", "custom_logo", "custom_tvg_name", "custom_tvg_id", "proxy_mode"):
                if k in patch:
                    val = patch[k]
                    if val is None or (isinstance(val, str) and not val.strip()):
                        cur[k] = None
                    else:
                        cur[k] = str(val).strip()
            if "enabled" in patch:
                val = patch["enabled"]
                cur["enabled"] = None if val is None else (1 if val else 0)
            if "pinned" in patch and patch["pinned"] is not None:
                cur["pinned"] = 1 if patch["pinned"] else 0
            if "sort_order" in patch:
                val = patch["sort_order"]
                cur["sort_order"] = None if val is None or val == "" else int(val)

            self._conn.execute(
                """
                INSERT OR REPLACE INTO channel_overrides (
                    url, custom_name, custom_group, custom_logo, custom_tvg_name,
                    custom_tvg_id, proxy_mode, enabled, pinned, sort_order, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    url,
                    cur["custom_name"],
                    cur["custom_group"],
                    cur["custom_logo"],
                    cur["custom_tvg_name"],
                    cur["custom_tvg_id"],
                    cur["proxy_mode"],
                    cur["enabled"],
                    cur["pinned"],
                    cur["sort_order"],
                    now,
                ),
            )
            self._conn.commit()
            return {
                "url": url,
                **cur,
                "enabled": None if cur["enabled"] is None else bool(cur["enabled"]),
                "pinned": bool(cur["pinned"]),
                "updated_at": now,
            }

    def delete_overrides(self, urls: list[str]) -> int:
        if not urls:
            return 0
        with self._lock:
            placeholders = ",".join("?" for _ in urls)
            cur = self._conn.execute(f"DELETE FROM channel_overrides WHERE url IN ({placeholders})", urls)
            self._conn.commit()
            return cur.rowcount

    # ------------------------------------------------------------------
    # Groups
    # ------------------------------------------------------------------
    def list_groups(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM groups ORDER BY sort_order ASC, name ASC").fetchall()
        return [
            {
                "name": r["name"],
                "display_name": r["display_name"],
                "sort_order": int(r["sort_order"]),
                "enabled": bool(r["enabled"]),
            }
            for r in rows
        ]

    def upsert_group(
        self,
        name: str,
        *,
        display_name: str | None = None,
        sort_order: int | None = None,
        enabled: bool | None = None,
    ) -> dict[str, Any]:
        clean = name.strip()
        with self._lock:
            existing = self._conn.execute("SELECT * FROM groups WHERE name = ?", (clean,)).fetchone()
            disp = (existing["display_name"] if existing else "") if display_name is None else display_name.strip()
            if disp == clean:
                disp = ""
            if sort_order is not None:
                order = int(sort_order)
            elif existing is not None:
                order = int(existing["sort_order"])
            else:
                row = self._conn.execute("SELECT COALESCE(MAX(sort_order), 0) AS mo FROM groups").fetchone()
                order = int(row["mo"]) + 10 if row else 10
            en = (int(existing["enabled"]) if existing else 1) if enabled is None else (1 if enabled else 0)
            self._conn.execute(
                "INSERT OR REPLACE INTO groups (name, display_name, sort_order, enabled) VALUES (?, ?, ?, ?)",
                (clean, disp, order, en),
            )
            self._conn.commit()
            return {
                "name": clean,
                "display_name": disp,
                "sort_order": order,
                "enabled": bool(en),
            }

    def reorder_groups(self, names: list[str]) -> None:
        with self._lock:
            for idx, name in enumerate(names):
                clean = name.strip()
                if not clean:
                    continue
                existing = self._conn.execute("SELECT * FROM groups WHERE name = ?", (clean,)).fetchone()
                if existing is not None:
                    self._conn.execute("UPDATE groups SET sort_order = ? WHERE name = ?", ((idx + 1) * 10, clean))
                else:
                    self._conn.execute(
                        "INSERT INTO groups (name, display_name, sort_order, enabled) VALUES (?, '', ?, 1)",
                        (clean, (idx + 1) * 10),
                    )
            self._conn.commit()

    def delete_group(self, name: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM groups WHERE name = ?", (name.strip(),))
            self._conn.commit()
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Filter Rules
    # ------------------------------------------------------------------
    def list_filter_rules(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM filter_rules ORDER BY id ASC").fetchall()
        return [
            {
                "id": int(r["id"]),
                "pattern": r["pattern"],
                "match_field": r["match_field"],
                "is_regex": bool(r["is_regex"]),
                "action": r["action"],
                "enabled": bool(r["enabled"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def create_filter_rule(
        self,
        *,
        pattern: str,
        match_field: str = "any",
        is_regex: bool = False,
        action: str = "hide",
        enabled: bool = True,
    ) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO filter_rules (pattern, match_field, is_regex, action, enabled, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (pattern.strip(), match_field, 1 if is_regex else 0, action, 1 if enabled else 0, now),
            )
            self._conn.commit()
            rid = int(cur.lastrowid)
            return {
                "id": rid,
                "pattern": pattern.strip(),
                "match_field": match_field,
                "is_regex": bool(is_regex),
                "action": action,
                "enabled": bool(enabled),
                "created_at": now,
            }

    def update_filter_rule(self, rule_id: int, fields: dict[str, Any]) -> dict[str, Any] | None:
        allowed = {"pattern", "match_field", "is_regex", "action", "enabled"}
        updates: dict[str, Any] = {}
        for k, v in fields.items():
            if k not in allowed:
                continue
            if k in {"is_regex", "enabled"}:
                updates[k] = 1 if v else 0
            else:
                updates[k] = str(v).strip()
        if not updates:
            return None
        cols = ", ".join(f"{k} = ?" for k in updates)
        with self._lock:
            cur = self._conn.execute(
                f"UPDATE filter_rules SET {cols} WHERE id = ?",
                list(updates.values()) + [rule_id],
            )
            self._conn.commit()
            if cur.rowcount == 0:
                return None
            r = self._conn.execute("SELECT * FROM filter_rules WHERE id = ?", (rule_id,)).fetchone()
            if r is None:
                return None
            return {
                "id": int(r["id"]),
                "pattern": r["pattern"],
                "match_field": r["match_field"],
                "is_regex": bool(r["is_regex"]),
                "action": r["action"],
                "enabled": bool(r["enabled"]),
                "created_at": r["created_at"],
            }

    def delete_filter_rule(self, rule_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM filter_rules WHERE id = ?", (rule_id,))
            self._conn.commit()
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Custom Subscriptions
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_sub(r: sqlite3.Row) -> dict[str, Any]:
        def _jlist(raw: str) -> list[str]:
            try:
                v = json.loads(raw)
                return [str(x) for x in v] if isinstance(v, list) else []
            except ValueError:
                return []

        return {
            "id": r["id"],
            "slug": r["slug"],
            "name": r["name"],
            "enabled": bool(r["enabled"]),
            "source_ids": _jlist(r["source_ids_json"]),
            "groups": _jlist(r["groups_json"]),
            "exclude_groups": _jlist(r["exclude_groups_json"]),
            "proxy_mode_override": r["proxy_mode_override"],
            "only_healthy": bool(r["only_healthy"]),
            "merge_lines": None if r["merge_lines"] is None else bool(r["merge_lines"]),
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }

    def list_subscriptions(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM subscriptions ORDER BY created_at ASC, id ASC").fetchall()
        return [self._row_to_sub(r) for r in rows]

    def get_subscription_by_slug(self, slug: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM subscriptions WHERE slug = ?", (slug,)).fetchone()
        return self._row_to_sub(row) if row else None

    def get_subscription(self, sub_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM subscriptions WHERE id = ?", (sub_id,)).fetchone()
        return self._row_to_sub(row) if row else None

    def create_subscription(
        self,
        *,
        name: str,
        slug: str,
        enabled: bool = True,
        source_ids: list[str] | None = None,
        groups: list[str] | None = None,
        exclude_groups: list[str] | None = None,
        proxy_mode_override: str = "",
        only_healthy: bool = False,
        merge_lines: bool | None = None,
    ) -> dict[str, Any]:
        clean_slug = slug.strip()
        if not _SAFE_SUB_SLUG_RE.fullmatch(clean_slug):
            raise ValueError("订阅标识仅支持字母、数字、下划线和短横线（1-64位）")
        now = time.time()
        sub_id = f"sub_{secrets.token_hex(4)}"
        with self._lock:
            try:
                self._conn.execute(
                    """
                    INSERT INTO subscriptions (
                        id, slug, name, enabled, source_ids_json, groups_json, exclude_groups_json,
                        proxy_mode_override, only_healthy, merge_lines, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sub_id,
                        clean_slug,
                        name.strip() or clean_slug,
                        1 if enabled else 0,
                        json.dumps(source_ids or [], ensure_ascii=False),
                        json.dumps(groups or [], ensure_ascii=False),
                        json.dumps(exclude_groups or [], ensure_ascii=False),
                        proxy_mode_override,
                        1 if only_healthy else 0,
                        None if merge_lines is None else (1 if merge_lines else 0),
                        now,
                        now,
                    ),
                )
                self._conn.commit()
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"订阅标识 '{clean_slug}' 已存在") from exc
            row = self._conn.execute("SELECT * FROM subscriptions WHERE id = ?", (sub_id,)).fetchone()
            assert row is not None
            return self._row_to_sub(row)

    def update_subscription(self, sub_id: str, fields: dict[str, Any]) -> dict[str, Any] | None:
        updates: dict[str, Any] = {}
        if "slug" in fields:
            clean_slug = str(fields["slug"]).strip()
            if not _SAFE_SUB_SLUG_RE.fullmatch(clean_slug):
                raise ValueError("订阅标识仅支持字母、数字、下划线和短横线（1-64位）")
            updates["slug"] = clean_slug
        if "name" in fields:
            updates["name"] = str(fields["name"]).strip()
        if "enabled" in fields:
            updates["enabled"] = 1 if fields["enabled"] else 0
        if "source_ids" in fields:
            updates["source_ids_json"] = json.dumps(list(fields["source_ids"] or []), ensure_ascii=False)
        if "groups" in fields:
            updates["groups_json"] = json.dumps(list(fields["groups"] or []), ensure_ascii=False)
        if "exclude_groups" in fields:
            updates["exclude_groups_json"] = json.dumps(list(fields["exclude_groups"] or []), ensure_ascii=False)
        if "proxy_mode_override" in fields:
            updates["proxy_mode_override"] = str(fields["proxy_mode_override"] or "").strip()
        if "only_healthy" in fields:
            updates["only_healthy"] = 1 if fields["only_healthy"] else 0
        if "merge_lines" in fields:
            v = fields["merge_lines"]
            updates["merge_lines"] = None if v is None else (1 if v else 0)
        if not updates:
            return self.get_subscription(sub_id)
        updates["updated_at"] = time.time()
        cols = ", ".join(f"{k} = ?" for k in updates)
        with self._lock:
            try:
                cur = self._conn.execute(
                    f"UPDATE subscriptions SET {cols} WHERE id = ?",
                    list(updates.values()) + [sub_id],
                )
                self._conn.commit()
            except sqlite3.IntegrityError as exc:
                raise ValueError("订阅标识已存在") from exc
            if cur.rowcount == 0:
                return None
            row = self._conn.execute("SELECT * FROM subscriptions WHERE id = ?", (sub_id,)).fetchone()
            return self._row_to_sub(row) if row else None

    def delete_subscription(self, sub_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM subscriptions WHERE id = ?", (sub_id,))
            self._conn.commit()
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Probe States
    # ------------------------------------------------------------------
    def get_all_probe_states(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM probe_states").fetchall()
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            out[r["url"]] = {
                "ok": bool(r["ok"]),
                "consecutive_failures": int(r["consecutive_failures"]),
                "auto_hidden": bool(r["auto_hidden"]),
                "video_codec": r["video_codec"],
                "audio_codec": r["audio_codec"],
                "width": int(r["width"]),
                "height": int(r["height"]),
                "pix_fmt": r["pix_fmt"],
                "can_copy_video": bool(r["can_copy_video"]),
                "can_copy_audio": bool(r["can_copy_audio"]),
                "latency_ms": int(r["latency_ms"]),
                "error": r["error"],
                "probed_at_wall": float(r["probed_at_wall"]),
            }
        return out

    def upsert_probe_state(self, url: str, state: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO probe_states (
                    url, ok, consecutive_failures, auto_hidden,
                    video_codec, audio_codec, width, height, pix_fmt,
                    can_copy_video, can_copy_audio, latency_ms, error, probed_at_wall
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    url,
                    1 if state.get("ok") else 0,
                    int(state.get("consecutive_failures") or 0),
                    1 if state.get("auto_hidden") else 0,
                    str(state.get("video_codec") or ""),
                    str(state.get("audio_codec") or ""),
                    int(state.get("width") or 0),
                    int(state.get("height") or 0),
                    str(state.get("pix_fmt") or ""),
                    1 if state.get("can_copy_video") else 0,
                    1 if state.get("can_copy_audio") else 0,
                    int(state.get("latency_ms") or 0),
                    str(state.get("error") or ""),
                    float(state.get("probed_at_wall") or time.time()),
                ),
            )
            self._conn.commit()

    def clear_auto_hidden(self, urls: list[str] | None = None) -> None:
        with self._lock:
            if urls is None:
                self._conn.execute("UPDATE probe_states SET auto_hidden = 0, consecutive_failures = 0")
            elif urls:
                placeholders = ",".join("?" for _ in urls)
                self._conn.execute(
                    f"UPDATE probe_states SET auto_hidden = 0, consecutive_failures = 0 WHERE url IN ({placeholders})",
                    urls,
                )
            self._conn.commit()

    # ------------------------------------------------------------------
    # Watch History
    # ------------------------------------------------------------------
    def append_history(self, entry: dict[str, Any], *, max_rows: int = 200) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO watch_history (
                    slug, name, group_name, video, audio, started_at, ended_at,
                    duration_s, clients_json, bitrate_kbps, bytes_served_mb, stall_restarts, reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry["slug"],
                    entry["name"],
                    entry.get("group", ""),
                    entry.get("video", ""),
                    entry.get("audio", ""),
                    float(entry.get("started_at") or time.time()),
                    float(entry.get("ended_at") or time.time()),
                    float(entry.get("duration_s") or 0.0),
                    json.dumps(entry.get("clients") or [], ensure_ascii=False),
                    entry.get("bitrate_kbps"),
                    float(entry.get("bytes_served_mb") or 0.0),
                    int(entry.get("stall_restarts") or 0),
                    str(entry.get("reason") or ""),
                ),
            )
            self._conn.execute(
                """
                DELETE FROM watch_history
                WHERE id NOT IN (SELECT id FROM watch_history ORDER BY id DESC LIMIT ?)
                """,
                (max_rows,),
            )
            self._conn.commit()

    def list_history(self, *, limit: int = 50) -> list[dict[str, Any]]:
        capped = max(1, min(limit, 200))
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM watch_history ORDER BY id DESC LIMIT ?",
                (capped,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                clients = json.loads(r["clients_json"])
            except ValueError:
                clients = []
            out.append({
                "slug": r["slug"],
                "name": r["name"],
                "group": r["group_name"],
                "video": r["video"],
                "audio": r["audio"],
                "started_at": r["started_at"],
                "ended_at": r["ended_at"],
                "duration_s": r["duration_s"],
                "clients": clients if isinstance(clients, list) else [],
                "bitrate_kbps": r["bitrate_kbps"],
                "bytes_served_mb": r["bytes_served_mb"],
                "stall_restarts": int(r["stall_restarts"]),
                "reason": r["reason"],
            })
        return out

    def clear_history(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM watch_history")
            self._conn.commit()

    # ------------------------------------------------------------------
    # Backup Export & Restore Import
    # ------------------------------------------------------------------
    def export_backup(self) -> dict[str, Any]:
        with self._lock:
            sources = self.list_sources(include_raw=True)
            channels_by_source: dict[str, list[dict[str, Any]]] = {}
            for s in sources:
                if s["source_type"] == "local":
                    continue
                rows = self._conn.execute(
                    "SELECT * FROM source_channels WHERE source_id = ? ORDER BY position ASC, id ASC",
                    (s["id"],),
                ).fetchall()
                channels_by_source[s["id"]] = [
                    {
                        "url": r["url"],
                        "name": r["name"],
                        "group_title": r["group_title"],
                        "tvg_id": r["tvg_id"],
                        "tvg_name": r["tvg_name"],
                        "tvg_logo": r["tvg_logo"],
                        "user_agent": r["user_agent"],
                        "referer": r["referer"],
                        "enabled": bool(r["enabled"]),
                    }
                    for r in rows
                ]
            settings = self.get_all_settings()
            # Never export salted password hash in portable JSON backups by default unless kept intentionally;
            # keep everything else cleanly.
            safe_settings = {k: v for k, v in settings.items() if k != "admin_password_hash"}
            return {
                "format": "fntv-iptv-backup",
                "version": 1,
                "exported_at": round(time.time(), 1),
                "sources": sources,
                "source_channels": channels_by_source,
                "channel_overrides": list(self.get_all_overrides().values()),
                "groups": self.list_groups(),
                "filter_rules": self.list_filter_rules(),
                "subscriptions": self.list_subscriptions(),
                "settings": safe_settings,
            }

    def import_backup(self, data: dict[str, Any]) -> dict[str, int]:
        if not isinstance(data, dict) or data.get("format") != "fntv-iptv-backup":
            raise ValueError("无效的备份文件格式（缺少 format=fntv-iptv-backup）")

        sources = data.get("sources") or []
        source_channels = data.get("source_channels") or {}
        overrides = data.get("channel_overrides") or []
        groups = data.get("groups") or []
        filter_rules = data.get("filter_rules") or []
        subscriptions = data.get("subscriptions") or []
        settings = data.get("settings") or {}

        now = time.time()
        with self._lock:
            try:
                # Preserve existing admin password hash if backup doesn't include one
                existing_pw_row = self._conn.execute(
                    "SELECT value_json FROM settings WHERE key = 'admin_password_hash'"
                ).fetchone()
                existing_pw_json = existing_pw_row["value_json"] if existing_pw_row else None

                self._conn.execute("DELETE FROM source_channels")
                self._conn.execute("DELETE FROM sources")
                self._conn.execute("DELETE FROM channel_overrides")
                self._conn.execute("DELETE FROM groups")
                self._conn.execute("DELETE FROM filter_rules")
                self._conn.execute("DELETE FROM subscriptions")
                self._conn.execute("DELETE FROM settings")

                imported_sources = 0
                for s in sources:
                    if not isinstance(s, dict) or not s.get("id"):
                        continue
                    sid = str(s["id"])
                    ch_list = [c for c in (source_channels.get(sid) or []) if isinstance(c, dict) and c.get("url")]
                    stype = str(s.get("source_type") or "upload")
                    ch_count = len(ch_list) if stype != "local" else int(s.get("channel_count") or 0)
                    self._conn.execute(
                        """
                        INSERT INTO sources (
                            id, name, source_type, enabled, priority, proxy_mode, url,
                            refresh_interval_hours, user_agent, referer, video_mode, audio_mode,
                            raw_content, epg_url, channel_count, last_updated_at, last_error, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            sid,
                            str(s.get("name") or sid),
                            stype,
                            1 if s.get("enabled", True) else 0,
                            int(s.get("priority", 100)),
                            str(s.get("proxy_mode") or "ffmpeg"),
                            str(s.get("url") or ""),
                            int(s.get("refresh_interval_hours") or 0),
                            str(s.get("user_agent") or ""),
                            str(s.get("referer") or ""),
                            str(s.get("video_mode") or ""),
                            str(s.get("audio_mode") or ""),
                            str(s.get("raw_content") or ""),
                            str(s.get("epg_url") or ""),
                            ch_count,
                            s.get("last_updated_at"),
                            str(s.get("last_error") or ""),
                            float(s.get("created_at") or now),
                        ),
                    )
                    imported_sources += 1
                    for pos, ch in enumerate(ch_list):
                        u = str(ch["url"]).strip()
                        self._conn.execute(
                            """
                            INSERT INTO source_channels (
                                source_id, position, url, url_hash, name,
                                group_title, tvg_id, tvg_name, tvg_logo,
                                user_agent, referer, enabled
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                sid,
                                pos,
                                u,
                                _url_hash(u),
                                str(ch.get("name") or ""),
                                str(ch.get("group_title") or ""),
                                str(ch.get("tvg_id") or ""),
                                str(ch.get("tvg_name") or ""),
                                str(ch.get("tvg_logo") or ""),
                                str(ch.get("user_agent") or ""),
                                str(ch.get("referer") or ""),
                                1 if ch.get("enabled", True) else 0,
                            ),
                        )

                for ov in overrides:
                    if not isinstance(ov, dict) or not ov.get("url"):
                        continue
                    self._conn.execute(
                        """
                        INSERT OR REPLACE INTO channel_overrides (
                            url, custom_name, custom_group, custom_logo, custom_tvg_name,
                            custom_tvg_id, proxy_mode, enabled, pinned, sort_order, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            str(ov["url"]),
                            ov.get("custom_name"),
                            ov.get("custom_group"),
                            ov.get("custom_logo"),
                            ov.get("custom_tvg_name"),
                            ov.get("custom_tvg_id"),
                            ov.get("proxy_mode"),
                            None if ov.get("enabled") is None else (1 if ov.get("enabled") else 0),
                            1 if ov.get("pinned") else 0,
                            ov.get("sort_order"),
                            float(ov.get("updated_at") or now),
                        ),
                    )

                for g in groups:
                    if not isinstance(g, dict) or not g.get("name"):
                        continue
                    gname = str(g["name"])
                    gdisp = str(g.get("display_name") or "")
                    if gdisp == gname:
                        gdisp = ""
                    self._conn.execute(
                        "INSERT OR REPLACE INTO groups (name, display_name, sort_order, enabled) VALUES (?, ?, ?, ?)",
                        (
                            gname,
                            gdisp,
                            int(g.get("sort_order", 1000)),
                            1 if g.get("enabled", True) else 0,
                        ),
                    )

                for fr in filter_rules:
                    if not isinstance(fr, dict) or not fr.get("pattern"):
                        continue
                    self._conn.execute(
                        """
                        INSERT INTO filter_rules (pattern, match_field, is_regex, action, enabled, created_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            str(fr["pattern"]),
                            str(fr.get("match_field") or "any"),
                            1 if fr.get("is_regex") else 0,
                            str(fr.get("action") or "hide"),
                            1 if fr.get("enabled", True) else 0,
                            float(fr.get("created_at") or now),
                        ),
                    )

                for sub in subscriptions:
                    if not isinstance(sub, dict) or not sub.get("slug"):
                        continue
                    self._conn.execute(
                        """
                        INSERT OR REPLACE INTO subscriptions (
                            id, slug, name, enabled, source_ids_json, groups_json, exclude_groups_json,
                            proxy_mode_override, only_healthy, merge_lines, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            str(sub.get("id") or f"sub_{secrets.token_hex(4)}"),
                            str(sub["slug"]),
                            str(sub.get("name") or sub["slug"]),
                            1 if sub.get("enabled", True) else 0,
                            json.dumps(sub.get("source_ids") or [], ensure_ascii=False),
                            json.dumps(sub.get("groups") or [], ensure_ascii=False),
                            json.dumps(sub.get("exclude_groups") or [], ensure_ascii=False),
                            str(sub.get("proxy_mode_override") or ""),
                            1 if sub.get("only_healthy") else 0,
                            None if sub.get("merge_lines") is None else (1 if sub.get("merge_lines") else 0),
                            float(sub.get("created_at") or now),
                            float(sub.get("updated_at") or now),
                        ),
                    )

                if isinstance(settings, dict):
                    for k, v in settings.items():
                        if k == "admin_password_hash":
                            continue
                        self._conn.execute(
                            "INSERT OR REPLACE INTO settings (key, value_json, updated_at) VALUES (?, ?, ?)",
                            (str(k), json.dumps(v, ensure_ascii=False), now),
                        )
                if existing_pw_json is not None:
                    self._conn.execute(
                        "INSERT OR REPLACE INTO settings (key, value_json, updated_at) VALUES ('admin_password_hash', ?, ?)",
                        (existing_pw_json, now),
                    )

                self._conn.commit()
            except Exception as exc:
                self._conn.rollback()
                raise ValueError(f"导入备份失败，已回滚原有配置: {exc}") from exc

            return {
                "sources": imported_sources,
                "overrides": len(overrides),
                "groups": len(groups),
                "filter_rules": len(filter_rules),
                "subscriptions": len(subscriptions),
            }
