"""SQLite (WAL mode) persistence with v1->v3 migrations, multi-account folders, and hot caches."""

from __future__ import annotations

import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Sequence

SCHEMA_VERSION = 5

VALID_FORWARDING_MODES = ("instant", "timed")
VALID_SOURCE_MODES = ("memory", "stock", "latest", "both")
VALID_PROMO_SELECTION_MODES = ("round_robin", "random")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


@dataclass(frozen=True)
class ChatRecord:
    chat_id: int
    title: str
    chat_type: str
    is_forum: bool
    username: str | None = None
    updated_at: str = ""
    account_key: str = ""
    slowmode_seconds: int = 0


@dataclass(frozen=True)
class SelectableTargetItem:
    """Flattened row for checkmark Target Selection UI (chat or specific forum topic)."""

    chat_id: int
    topic_id: int
    title: str
    chat_type: str
    is_forum: bool
    account_key: str
    slowmode_seconds: int
    selected: bool


@dataclass(frozen=True)
class ForumTopicRecord:
    chat_id: int
    topic_id: int
    title: str
    updated_at: str = ""


@dataclass(frozen=True)
class FolderChatRecord:
    account_key: str
    folder_name: str
    chat_id: int
    chat_title: str
    updated_at: str = ""


@dataclass(frozen=True)
class EndpointRecord:
    id: int
    chat_id: int
    topic_id: int
    title: str
    enabled: bool
    created_at: str = ""
    account_key: str = ""

    @property
    def display_name(self) -> str:
        base = self.title or str(self.chat_id)
        if self.topic_id:
            return f"{base} [#{self.topic_id}]"
        return base


@dataclass(frozen=True)
class MessageMapping:
    source_chat_id: int
    source_msg_id: int
    target_chat_id: int
    target_topic_id: int
    target_msg_id: int
    account_key: str = ""


@dataclass(frozen=True)
class PromoItem:
    id: int
    chat_id: int
    msg_id: int
    grouped_id: int | None
    preview: str
    enabled: bool
    last_used_at: str | None
    created_at: str
    account_key: str = ""


@dataclass(frozen=True)
class PromoCopy:
    promo_id: int
    account_key: str
    chat_id: int
    msg_id: int
    grouped_id: int | None


class Database:
    """Thread-safe SQLite WAL database with schema migrations and hot-path caches."""

    def __init__(self, db_path: Path | str, default_interval_seconds: int = 900) -> None:
        self.db_path = Path(db_path)
        self.default_interval_seconds = default_interval_seconds
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None

        self._settings_cache: dict[str, str] | None = None
        self._target_chat_ids_cache: set[int] | None = None
        self._routes_cache: dict[tuple[int, int], list[EndpointRecord]] = {}
        self._whitelist_cache: list[str] | None = None

    def connect(self) -> None:
        with self._lock:
            if self._conn is not None:
                return
            if str(self.db_path) != ":memory:":
                self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                str(self.db_path),
                timeout=30.0,
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("PRAGMA busy_timeout=5000;")
            self._conn = conn
            self._run_migrations()
            self._seed_defaults()
            self.invalidate_caches()

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
            self.invalidate_caches()

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected. Call connect() first.")
        return self._conn

    def invalidate_caches(self) -> None:
        with self._lock:
            self._settings_cache = None
            self._target_chat_ids_cache = None
            self._routes_cache.clear()
            self._whitelist_cache = None

    def get_journal_mode(self) -> str:
        with self._lock:
            row = self.conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else ""

    def get_schema_version(self) -> int:
        with self._lock:
            row = self.conn.execute("PRAGMA user_version;").fetchone()
            return int(row[0]) if row else 0

    def _add_column_if_missing(self, table: str, column: str, definition: str) -> None:
        cols = {
            str(r["name"])
            for r in self.conn.execute(f"PRAGMA table_info({table});").fetchall()
        }
        if column not in cols:
            self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition};")

    def _run_migrations(self) -> None:
        with self._lock:
            current = self.get_schema_version()

            if current < 1:
                self.conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS settings (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS chats (
                        chat_id INTEGER PRIMARY KEY,
                        title TEXT NOT NULL,
                        chat_type TEXT NOT NULL,
                        is_forum INTEGER NOT NULL DEFAULT 0,
                        username TEXT,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS forum_topics (
                        chat_id INTEGER NOT NULL,
                        topic_id INTEGER NOT NULL,
                        title TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (chat_id, topic_id)
                    );

                    CREATE TABLE IF NOT EXISTS sources (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        chat_id INTEGER NOT NULL,
                        topic_id INTEGER NOT NULL DEFAULT 0,
                        title TEXT NOT NULL DEFAULT '',
                        enabled INTEGER NOT NULL DEFAULT 1,
                        created_at TEXT NOT NULL,
                        UNIQUE (chat_id, topic_id)
                    );

                    CREATE TABLE IF NOT EXISTS targets (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        chat_id INTEGER NOT NULL,
                        topic_id INTEGER NOT NULL DEFAULT 0,
                        title TEXT NOT NULL DEFAULT '',
                        enabled INTEGER NOT NULL DEFAULT 1,
                        created_at TEXT NOT NULL,
                        UNIQUE (chat_id, topic_id)
                    );

                    CREATE TABLE IF NOT EXISTS routes (
                        source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                        target_id INTEGER NOT NULL REFERENCES targets(id) ON DELETE CASCADE,
                        created_at TEXT NOT NULL,
                        PRIMARY KEY (source_id, target_id)
                    );

                    CREATE TABLE IF NOT EXISTS message_mappings (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        source_chat_id INTEGER NOT NULL,
                        source_msg_id INTEGER NOT NULL,
                        target_chat_id INTEGER NOT NULL,
                        target_topic_id INTEGER NOT NULL DEFAULT 0,
                        target_msg_id INTEGER NOT NULL,
                        created_at TEXT NOT NULL,
                        UNIQUE (source_chat_id, source_msg_id, target_chat_id, target_msg_id)
                    );

                    CREATE INDEX IF NOT EXISTS idx_mappings_source
                        ON message_mappings (source_chat_id, source_msg_id);

                    CREATE INDEX IF NOT EXISTS idx_mappings_created
                        ON message_mappings (created_at);

                    CREATE TABLE IF NOT EXISTS promo_pool (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        chat_id INTEGER NOT NULL,
                        msg_id INTEGER NOT NULL,
                        grouped_id INTEGER,
                        preview TEXT NOT NULL DEFAULT '',
                        enabled INTEGER NOT NULL DEFAULT 1,
                        last_used_at TEXT,
                        created_at TEXT NOT NULL,
                        UNIQUE (chat_id, msg_id)
                    );

                    CREATE TABLE IF NOT EXISTS ui_messages (
                        chat_id INTEGER NOT NULL,
                        msg_id INTEGER NOT NULL,
                        kind TEXT NOT NULL DEFAULT 'panel',
                        created_at TEXT NOT NULL,
                        PRIMARY KEY (chat_id, msg_id)
                    );
                    """
                )
                self.conn.execute("PRAGMA user_version = 1;")
                self.conn.commit()
                current = 1

            if current < 2:
                self.conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS url_whitelist (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        pattern TEXT NOT NULL UNIQUE,
                        created_at TEXT NOT NULL
                    );
                    """
                )
                self.conn.execute("PRAGMA user_version = 2;")
                self.conn.commit()
                current = 2

            if current < 3:
                # Multi-account scoping + Telegram folder targets + per-account promo copies.
                for tbl in ("chats", "sources", "targets", "message_mappings", "promo_pool"):
                    exists = self.conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tbl,)
                    ).fetchone()
                    if exists:
                        self._add_column_if_missing(tbl, "account_key", "TEXT NOT NULL DEFAULT ''")

                self.conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS account_folders (
                        account_key TEXT NOT NULL,
                        folder_name TEXT NOT NULL,
                        chat_id INTEGER NOT NULL,
                        chat_title TEXT NOT NULL DEFAULT '',
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (account_key, folder_name, chat_id)
                    );

                    CREATE TABLE IF NOT EXISTS target_folders (
                        folder_name TEXT PRIMARY KEY,
                        enabled INTEGER NOT NULL DEFAULT 1,
                        created_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS promo_copies (
                        promo_id INTEGER NOT NULL REFERENCES promo_pool(id) ON DELETE CASCADE,
                        account_key TEXT NOT NULL,
                        chat_id INTEGER NOT NULL,
                        msg_id INTEGER NOT NULL,
                        grouped_id INTEGER,
                        PRIMARY KEY (promo_id, account_key)
                    );
                    """
                )
                self.conn.execute("PRAGMA user_version = 3;")
                self.conn.commit()
                current = 3

            if current < 4:
                self.conn.execute("DROP TABLE IF EXISTS link_rules;")
                self.conn.execute("PRAGMA user_version = 4;")
                self.conn.commit()
                current = 4

            if current < 5:
                exists = self.conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chats'"
                ).fetchone()
                if exists:
                    self._add_column_if_missing(
                        "chats", "slowmode_seconds", "INTEGER NOT NULL DEFAULT 0"
                    )
                self.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")
                self.conn.commit()

    def _seed_defaults(self) -> None:
        defaults = {
            "master_enabled": "0",
            "forwarding_mode": "instant",
            "timed_memory_limit": "5",
            "live_enabled": "1",
            "edit_sync_enabled": "1",
            "delete_sync_enabled": "1",
            "schedule_enabled": "0",
            "auto_promo_enabled": "0",
            "auto_promo_cooldown_seconds": "300",
            "auto_promo_keywords": "",
            "url_whitelist_enabled": "0",
            "schedule_interval_seconds": str(self.default_interval_seconds),
            "schedule_source_mode": "memory",
            "promo_selection_mode": "round_robin",
            "promo_rr_index": "0",
            "schedule_last_run_at": "",
            "schedule_last_status": "Never run",
            "deployed_version": "",
        }
        with self._lock:
            self.conn.executemany(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                list(defaults.items()),
            )
            self.conn.commit()
            self._settings_cache = None

    # ------------------------------------------------------------------
    # Settings (with in-memory cache)
    # ------------------------------------------------------------------
    def _load_settings_cache(self) -> dict[str, str]:
        with self._lock:
            if self._settings_cache is None:
                rows = self.conn.execute("SELECT key, value FROM settings").fetchall()
                self._settings_cache = {str(r["key"]): str(r["value"]) for r in rows}
            return self._settings_cache

    def get_setting(self, key: str, default: str = "") -> str:
        cache = self._load_settings_cache()
        return cache.get(key, default)

    def set_setting(self, key: str, value: str) -> None:
        str_val = str(value)
        with self._lock:
            self.conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str_val),
            )
            self.conn.commit()
            if self._settings_cache is not None:
                self._settings_cache[key] = str_val

    def get_bool(self, key: str, default: bool = False) -> bool:
        raw = self.get_setting(key, "1" if default else "0").strip().lower()
        return raw in {"1", "true", "yes", "on"}

    def set_bool(self, key: str, value: bool) -> None:
        self.set_setting(key, "1" if value else "0")

    def toggle_bool(self, key: str) -> bool:
        with self._lock:
            new_val = not self.get_bool(key)
            self.set_bool(key, new_val)
            return new_val

    def get_int(self, key: str, default: int = 0) -> int:
        raw = self.get_setting(key, str(default)).strip()
        try:
            return int(raw)
        except ValueError:
            return default

    def set_int(self, key: str, value: int) -> None:
        self.set_setting(key, str(int(value)))

    def get_forwarding_mode(self) -> str:
        mode = self.get_setting("forwarding_mode", "instant")
        return mode if mode in VALID_FORWARDING_MODES else "instant"

    def set_forwarding_mode(self, mode: str) -> None:
        if mode not in VALID_FORWARDING_MODES:
            raise ValueError(f"Unsupported forwarding mode: {mode}")
        with self._lock:
            self.set_setting("forwarding_mode", mode)
            # Keep live_enabled / schedule_enabled aligned with the selected mode.
            self.set_bool("live_enabled", mode == "instant")
            self.set_bool("schedule_enabled", mode == "timed")

    def get_timed_memory_limit(self) -> int:
        return max(1, min(50, self.get_int("timed_memory_limit", 5)))

    def set_timed_memory_limit(self, limit: int) -> None:
        if limit < 1 or limit > 50:
            raise ValueError("Memory limit X must be between 1 and 50.")
        self.set_int("timed_memory_limit", limit)

    def is_master_enabled(self) -> bool:
        return self.get_bool("master_enabled", False)

    def is_live_active(self) -> bool:
        return self.is_master_enabled() and self.get_bool("live_enabled", True)

    def is_schedule_active(self) -> bool:
        return self.is_master_enabled() and (
            self.get_forwarding_mode() == "timed" or self.get_bool("schedule_enabled", False)
        )

    def is_auto_promo_active(self) -> bool:
        return self.is_master_enabled() and self.get_bool("auto_promo_enabled", False)

    def is_url_whitelist_enabled(self) -> bool:
        return self.get_bool("url_whitelist_enabled", False)

    def get_schedule_interval_seconds(self) -> int:
        return max(10, self.get_int("schedule_interval_seconds", self.default_interval_seconds))

    def set_schedule_interval_seconds(self, seconds: int) -> None:
        self.set_int("schedule_interval_seconds", seconds)

    def get_schedule_source_mode(self) -> str:
        mode = self.get_setting("schedule_source_mode", "memory")
        return mode if mode in VALID_SOURCE_MODES else "memory"

    def set_schedule_source_mode(self, mode: str) -> None:
        if mode not in VALID_SOURCE_MODES:
            raise ValueError(f"Unsupported schedule source mode: {mode}")
        self.set_setting("schedule_source_mode", mode)

    def get_promo_selection_mode(self) -> str:
        mode = self.get_setting("promo_selection_mode", "round_robin")
        return mode if mode in VALID_PROMO_SELECTION_MODES else "round_robin"

    def set_promo_selection_mode(self, mode: str) -> None:
        if mode not in VALID_PROMO_SELECTION_MODES:
            raise ValueError(f"Unsupported promo selection mode: {mode}")
        self.set_setting("promo_selection_mode", mode)

    def record_schedule_run(self, status: str, run_at: str | None = None) -> str:
        ts = run_at or utc_now_iso()
        with self._lock:
            self.conn.executemany(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                [
                    ("schedule_last_run_at", ts),
                    ("schedule_last_status", status),
                ],
            )
            self.conn.commit()
            if self._settings_cache is not None:
                self._settings_cache["schedule_last_run_at"] = ts
                self._settings_cache["schedule_last_status"] = status
        return ts

    def get_schedule_last_run_at(self) -> str:
        return self.get_setting("schedule_last_run_at", "")

    def get_schedule_last_status(self) -> str:
        return self.get_setting("schedule_last_status", "Never run")

    # ------------------------------------------------------------------
    # Synced Dialogs, Forum Topics & Telegram Folders (Multi-Account)
    # ------------------------------------------------------------------
    def upsert_chats(self, chats: Sequence[ChatRecord]) -> None:
        now = utc_now_iso()
        with self._lock:
            self.conn.executemany(
                """
                INSERT INTO chats (chat_id, title, chat_type, is_forum, username, updated_at, account_key, slowmode_seconds)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    title = excluded.title,
                    chat_type = excluded.chat_type,
                    is_forum = excluded.is_forum,
                    username = excluded.username,
                    updated_at = excluded.updated_at,
                    account_key = CASE WHEN excluded.account_key != '' THEN excluded.account_key ELSE chats.account_key END,
                    slowmode_seconds = CASE WHEN excluded.slowmode_seconds > 0 THEN excluded.slowmode_seconds ELSE chats.slowmode_seconds END
                """,
                [
                    (
                        c.chat_id,
                        c.title,
                        c.chat_type,
                        int(c.is_forum),
                        c.username,
                        c.updated_at or now,
                        c.account_key,
                        max(0, int(c.slowmode_seconds)),
                    )
                    for c in chats
                ],
            )
            self.conn.commit()

    def update_chat_slowmode(self, chat_id: int, slowmode_seconds: int) -> None:
        """Persist a learned group/channel slow-mode cooldown duration in SQLite."""
        seconds = max(0, int(slowmode_seconds))
        with self._lock:
            self.conn.execute(
                "UPDATE chats SET slowmode_seconds = ? WHERE chat_id = ?",
                (seconds, int(chat_id)),
            )
            self.conn.commit()

    def get_chat_slowmode_map(self) -> dict[int, int]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT chat_id, slowmode_seconds FROM chats WHERE slowmode_seconds > 0"
            ).fetchall()
            return {int(r["chat_id"]): int(r["slowmode_seconds"]) for r in rows}

    def list_chats(self, *, chat_types: Sequence[str] | None = None) -> list[ChatRecord]:
        with self._lock:
            if chat_types:
                placeholders = ",".join("?" for _ in chat_types)
                rows = self.conn.execute(
                    f"SELECT * FROM chats WHERE chat_type IN ({placeholders}) ORDER BY LOWER(title) ASC",
                    tuple(chat_types),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT * FROM chats ORDER BY LOWER(title) ASC"
                ).fetchall()
            return [
                ChatRecord(
                    chat_id=int(r["chat_id"]),
                    title=str(r["title"]),
                    chat_type=str(r["chat_type"]),
                    is_forum=bool(r["is_forum"]),
                    username=r["username"],
                    updated_at=str(r["updated_at"]),
                    account_key=str(r["account_key"]),
                    slowmode_seconds=int(r["slowmode_seconds"]),
                )
                for r in rows
            ]

    def get_chat(self, chat_id: int) -> ChatRecord | None:
        with self._lock:
            r = self.conn.execute(
                "SELECT * FROM chats WHERE chat_id = ?", (chat_id,)
            ).fetchone()
            if not r:
                return None
            return ChatRecord(
                chat_id=int(r["chat_id"]),
                title=str(r["title"]),
                chat_type=str(r["chat_type"]),
                is_forum=bool(r["is_forum"]),
                username=r["username"],
                updated_at=str(r["updated_at"]),
                account_key=str(r["account_key"]),
                slowmode_seconds=int(r["slowmode_seconds"]),
            )

    def replace_forum_topics(self, chat_id: int, topics: Sequence[ForumTopicRecord]) -> None:
        now = utc_now_iso()
        with self._lock:
            self.conn.execute("DELETE FROM forum_topics WHERE chat_id = ?", (chat_id,))
            self.conn.executemany(
                """
                INSERT INTO forum_topics (chat_id, topic_id, title, updated_at)
                VALUES (?, ?, ?, ?)
                """,
                [(chat_id, t.topic_id, t.title, t.updated_at or now) for t in topics],
            )
            self.conn.commit()

    def list_forum_topics(self, chat_id: int) -> list[ForumTopicRecord]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM forum_topics WHERE chat_id = ? ORDER BY topic_id ASC",
                (chat_id,),
            ).fetchall()
            return [
                ForumTopicRecord(
                    chat_id=int(r["chat_id"]),
                    topic_id=int(r["topic_id"]),
                    title=str(r["title"]),
                    updated_at=str(r["updated_at"]),
                )
                for r in rows
            ]

    def replace_account_folders(
        self, account_key: str, records: Sequence[FolderChatRecord]
    ) -> None:
        now = utc_now_iso()
        with self._lock:
            self.conn.execute(
                "DELETE FROM account_folders WHERE account_key = ?", (account_key,)
            )
            self.conn.executemany(
                """
                INSERT OR REPLACE INTO account_folders
                    (account_key, folder_name, chat_id, chat_title, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                [
                    (
                        account_key,
                        r.folder_name,
                        r.chat_id,
                        r.chat_title,
                        r.updated_at or now,
                    )
                    for r in records
                ],
            )
            self.conn.commit()
            self._invalidate_routing_caches()

    def list_synced_folder_names(self) -> list[str]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT DISTINCT folder_name FROM account_folders ORDER BY LOWER(folder_name) ASC"
            ).fetchall()
            return [str(r["folder_name"]) for r in rows]

    def list_folder_chats(self, folder_name: str) -> list[FolderChatRecord]:
        """Return all synced (account_key, chat_id) entries matching folder_name (case-insensitive)."""
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT account_key, folder_name, chat_id, chat_title, updated_at
                FROM account_folders
                WHERE LOWER(folder_name) = LOWER(?)
                ORDER BY account_key ASC, LOWER(chat_title) ASC
                """,
                (folder_name.strip(),),
            ).fetchall()
            return [
                FolderChatRecord(
                    account_key=str(r["account_key"]),
                    folder_name=str(r["folder_name"]),
                    chat_id=int(r["chat_id"]),
                    chat_title=str(r["chat_title"]),
                    updated_at=str(r["updated_at"]),
                )
                for r in rows
            ]

    def add_target_folder(self, folder_name: str) -> bool:
        clean = folder_name.strip()
        if not clean:
            return False
        with self._lock:
            cur = self.conn.execute(
                """
                INSERT INTO target_folders (folder_name, enabled, created_at)
                VALUES (?, 1, ?)
                ON CONFLICT(folder_name) DO UPDATE SET enabled = 1
                """,
                (clean, utc_now_iso()),
            )
            self.conn.commit()
            self._invalidate_routing_caches()
            return cur.rowcount > 0

    def remove_target_folder(self, folder_name: str) -> bool:
        with self._lock:
            cur = self.conn.execute(
                "DELETE FROM target_folders WHERE LOWER(folder_name) = LOWER(?)",
                (folder_name.strip(),),
            )
            self.conn.commit()
            self._invalidate_routing_caches()
            return cur.rowcount > 0

    def list_target_folders(self, *, enabled_only: bool = False) -> list[str]:
        with self._lock:
            sql = "SELECT folder_name FROM target_folders"
            if enabled_only:
                sql += " WHERE enabled = 1"
            sql += " ORDER BY LOWER(folder_name) ASC"
            return [str(r["folder_name"]) for r in self.conn.execute(sql).fetchall()]

    def resolve_all_propagation_targets(self) -> list[EndpointRecord]:
        """Resolve all enabled explicit targets + all chats inside enabled Target Folders across all accounts."""
        resolved: list[EndpointRecord] = []
        seen: set[tuple[str, int, int]] = set()

        for target in self.list_targets(enabled_only=True):
            key = (target.account_key, target.chat_id, target.topic_id)
            if key not in seen:
                seen.add(key)
                resolved.append(target)

        synthetic_id = -1
        for folder_name in self.list_target_folders(enabled_only=True):
            for entry in self.list_folder_chats(folder_name):
                key = (entry.account_key, entry.chat_id, 0)
                if key not in seen:
                    seen.add(key)
                    resolved.append(
                        EndpointRecord(
                            id=synthetic_id,
                            chat_id=entry.chat_id,
                            topic_id=0,
                            title=entry.chat_title or str(entry.chat_id),
                            enabled=True,
                            account_key=entry.account_key,
                        )
                    )
                    synthetic_id -= 1

        return resolved

    # ------------------------------------------------------------------
    # Shared Sources -> Targets Routing Table (with route cache)
    # ------------------------------------------------------------------
    def _invalidate_routing_caches(self) -> None:
        self._target_chat_ids_cache = None
        self._routes_cache.clear()

    def _row_to_endpoint(self, row: sqlite3.Row) -> EndpointRecord:
        return EndpointRecord(
            id=int(row["id"]),
            chat_id=int(row["chat_id"]),
            topic_id=int(row["topic_id"]),
            title=str(row["title"]),
            enabled=bool(row["enabled"]),
            created_at=str(row["created_at"]),
            account_key=str(row["account_key"]),
        )

    def add_source(
        self,
        chat_id: int,
        topic_id: int = 0,
        title: str = "",
        *,
        account_key: str = "",
        link_all_targets: bool = True,
    ) -> EndpointRecord:
        now = utc_now_iso()
        with self._lock:
            self.conn.execute(
                """
                INSERT INTO sources (chat_id, topic_id, title, enabled, created_at, account_key)
                VALUES (?, ?, ?, 1, ?, ?)
                ON CONFLICT(chat_id, topic_id) DO UPDATE SET
                    title = CASE WHEN excluded.title != '' THEN excluded.title ELSE sources.title END,
                    account_key = CASE WHEN excluded.account_key != '' THEN excluded.account_key ELSE sources.account_key END,
                    enabled = 1
                """,
                (chat_id, topic_id, title, now, account_key),
            )
            row = self.conn.execute(
                "SELECT * FROM sources WHERE chat_id = ? AND topic_id = ?",
                (chat_id, topic_id),
            ).fetchone()
            source_id = int(row["id"])
            if link_all_targets:
                target_rows = self.conn.execute("SELECT id FROM targets").fetchall()
                self.conn.executemany(
                    "INSERT OR IGNORE INTO routes (source_id, target_id, created_at) VALUES (?, ?, ?)",
                    [(source_id, int(t["id"]), now) for t in target_rows],
                )
            self.conn.commit()
            self._invalidate_routing_caches()
            return self._row_to_endpoint(row)

    def remove_source(self, source_id: int) -> bool:
        with self._lock:
            cur = self.conn.execute("DELETE FROM sources WHERE id = ?", (source_id,))
            self.conn.commit()
            self._invalidate_routing_caches()
            return cur.rowcount > 0

    def list_sources(self, *, enabled_only: bool = False) -> list[EndpointRecord]:
        with self._lock:
            sql = "SELECT * FROM sources"
            if enabled_only:
                sql += " WHERE enabled = 1"
            sql += " ORDER BY id ASC"
            return [self._row_to_endpoint(r) for r in self.conn.execute(sql).fetchall()]

    def add_target(
        self,
        chat_id: int,
        topic_id: int = 0,
        title: str = "",
        *,
        account_key: str = "",
        link_all_sources: bool = True,
    ) -> EndpointRecord:
        now = utc_now_iso()
        with self._lock:
            self.conn.execute(
                """
                INSERT INTO targets (chat_id, topic_id, title, enabled, created_at, account_key)
                VALUES (?, ?, ?, 1, ?, ?)
                ON CONFLICT(chat_id, topic_id) DO UPDATE SET
                    title = CASE WHEN excluded.title != '' THEN excluded.title ELSE targets.title END,
                    account_key = CASE WHEN excluded.account_key != '' THEN excluded.account_key ELSE targets.account_key END,
                    enabled = 1
                """,
                (chat_id, topic_id, title, now, account_key),
            )
            row = self.conn.execute(
                "SELECT * FROM targets WHERE chat_id = ? AND topic_id = ?",
                (chat_id, topic_id),
            ).fetchone()
            target_id = int(row["id"])
            if link_all_sources:
                source_rows = self.conn.execute("SELECT id FROM sources").fetchall()
                self.conn.executemany(
                    "INSERT OR IGNORE INTO routes (source_id, target_id, created_at) VALUES (?, ?, ?)",
                    [(int(s["id"]), target_id, now) for s in source_rows],
                )
            self.conn.commit()
            self._invalidate_routing_caches()
            return self._row_to_endpoint(row)

    def remove_target(self, target_id: int) -> bool:
        with self._lock:
            cur = self.conn.execute("DELETE FROM targets WHERE id = ?", (target_id,))
            self.conn.commit()
            self._invalidate_routing_caches()
            return cur.rowcount > 0

    def toggle_target(
        self,
        chat_id: int,
        topic_id: int = 0,
        title: str = "",
        *,
        account_key: str = "",
    ) -> bool:
        """Toggle a (chat_id, topic_id) target checkmark. Returns True if now selected."""
        with self._lock:
            existing = self.conn.execute(
                "SELECT id FROM targets WHERE chat_id = ? AND topic_id = ?",
                (int(chat_id), int(topic_id)),
            ).fetchone()
            if existing is not None:
                self.remove_target(int(existing["id"]))
                return False
            self.add_target(int(chat_id), int(topic_id), title, account_key=account_key)
            return True

    def list_selectable_target_items(
        self, *, category: str = "all"
    ) -> list[SelectableTargetItem]:
        """Return flattened selectable items (forum topics expanded inline) with checkmark status.

        Categories: 'all', 'forums', 'groups', 'channels'.
        """
        chats = self.list_chats()
        selected_pairs = {(t.chat_id, t.topic_id) for t in self.list_targets(enabled_only=True)}
        items: list[SelectableTargetItem] = []

        for chat in chats:
            if category == "forums" and not chat.is_forum:
                continue
            if category == "groups" and (chat.is_forum or chat.chat_type not in ("group", "supergroup")):
                continue
            if category == "channels" and chat.chat_type != "channel":
                continue

            if chat.is_forum:
                topics = self.list_forum_topics(chat.chat_id)
                if topics:
                    for topic in topics:
                        items.append(
                            SelectableTargetItem(
                                chat_id=chat.chat_id,
                                topic_id=topic.topic_id,
                                title=f"{chat.title} ▸ #{topic.topic_id} {topic.title}",
                                chat_type="forum_topic",
                                is_forum=True,
                                account_key=chat.account_key,
                                slowmode_seconds=chat.slowmode_seconds,
                                selected=(chat.chat_id, topic.topic_id) in selected_pairs,
                            )
                        )
                # Always also allow selecting the whole forum chat itself.
                items.append(
                    SelectableTargetItem(
                        chat_id=chat.chat_id,
                        topic_id=0,
                        title=f"{chat.title} (All Topics)",
                        chat_type="forum",
                        is_forum=True,
                        account_key=chat.account_key,
                        slowmode_seconds=chat.slowmode_seconds,
                        selected=(chat.chat_id, 0) in selected_pairs,
                    )
                )
            else:
                items.append(
                    SelectableTargetItem(
                        chat_id=chat.chat_id,
                        topic_id=0,
                        title=chat.title,
                        chat_type=chat.chat_type,
                        is_forum=False,
                        account_key=chat.account_key,
                        slowmode_seconds=chat.slowmode_seconds,
                        selected=(chat.chat_id, 0) in selected_pairs,
                    )
                )

        return items

    def list_targets(self, *, enabled_only: bool = False) -> list[EndpointRecord]:
        with self._lock:
            sql = "SELECT * FROM targets"
            if enabled_only:
                sql += " WHERE enabled = 1"
            sql += " ORDER BY id ASC"
            return [self._row_to_endpoint(r) for r in self.conn.execute(sql).fetchall()]

    def get_target_chat_ids(self, *, enabled_only: bool = False) -> set[int]:
        if not enabled_only:
            with self._lock:
                if self._target_chat_ids_cache is None:
                    ids = {t.chat_id for t in self.list_targets()}
                    for folder_name in self.list_target_folders(enabled_only=False):
                        for entry in self.list_folder_chats(folder_name):
                            ids.add(entry.chat_id)
                    self._target_chat_ids_cache = ids
                return set(self._target_chat_ids_cache)
        return {t.chat_id for t in self.resolve_all_propagation_targets()}

    def add_route(self, source_id: int, target_id: int) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT OR IGNORE INTO routes (source_id, target_id, created_at) VALUES (?, ?, ?)",
                (source_id, target_id, utc_now_iso()),
            )
            self.conn.commit()
            self._invalidate_routing_caches()

    def remove_route(self, source_id: int, target_id: int) -> bool:
        with self._lock:
            cur = self.conn.execute(
                "DELETE FROM routes WHERE source_id = ? AND target_id = ?",
                (source_id, target_id),
            )
            self.conn.commit()
            self._invalidate_routing_caches()
            return cur.rowcount > 0

    def list_routes(self) -> list[tuple[EndpointRecord, EndpointRecord]]:
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT
                    s.id AS s_id, s.chat_id AS s_chat_id, s.topic_id AS s_topic_id,
                    s.title AS s_title, s.enabled AS s_enabled, s.created_at AS s_created_at,
                    s.account_key AS s_account_key,
                    t.id AS t_id, t.chat_id AS t_chat_id, t.topic_id AS t_topic_id,
                    t.title AS t_title, t.enabled AS t_enabled, t.created_at AS t_created_at,
                    t.account_key AS t_account_key
                FROM routes r
                INNER JOIN sources s ON s.id = r.source_id
                INNER JOIN targets t ON t.id = r.target_id
                ORDER BY s.id ASC, t.id ASC
                """
            ).fetchall()
            result: list[tuple[EndpointRecord, EndpointRecord]] = []
            for r in rows:
                src = EndpointRecord(
                    id=int(r["s_id"]),
                    chat_id=int(r["s_chat_id"]),
                    topic_id=int(r["s_topic_id"]),
                    title=str(r["s_title"]),
                    enabled=bool(r["s_enabled"]),
                    created_at=str(r["s_created_at"]),
                    account_key=str(r["s_account_key"]),
                )
                dst = EndpointRecord(
                    id=int(r["t_id"]),
                    chat_id=int(r["t_chat_id"]),
                    topic_id=int(r["t_topic_id"]),
                    title=str(r["t_title"]),
                    enabled=bool(r["t_enabled"]),
                    created_at=str(r["t_created_at"]),
                    account_key=str(r["t_account_key"]),
                )
                result.append((src, dst))
            return result

    def get_mapped_targets(
        self, source_chat_id: int, source_topic_id: int = 0
    ) -> list[EndpointRecord]:
        """Return enabled targets mapped from a source chat/topic (plus active target folders)."""
        key = (int(source_chat_id), int(source_topic_id))
        with self._lock:
            cached = self._routes_cache.get(key)
            if cached is not None:
                return list(cached)

            # Check whether this chat/topic is configured as an enabled source at all.
            src_row = self.conn.execute(
                """
                SELECT id FROM sources
                WHERE enabled = 1 AND chat_id = ? AND (topic_id = 0 OR topic_id = ?)
                LIMIT 1
                """,
                key,
            ).fetchone()
            if src_row is None:
                self._routes_cache[key] = []
                return []

            rows = self.conn.execute(
                """
                SELECT DISTINCT t.*
                FROM targets t
                INNER JOIN routes r ON r.target_id = t.id
                INNER JOIN sources s ON s.id = r.source_id
                WHERE s.enabled = 1
                  AND t.enabled = 1
                  AND s.chat_id = ?
                  AND (s.topic_id = 0 OR s.topic_id = ?)
                ORDER BY t.id ASC
                """,
                key,
            ).fetchall()
            targets = [self._row_to_endpoint(r) for r in rows]
            seen = {(t.account_key, t.chat_id, t.topic_id) for t in targets}

            # Also fan out to any enabled Target Folders across all accounts.
            synthetic_id = -1
            for folder_name in self.list_target_folders(enabled_only=True):
                for entry in self.list_folder_chats(folder_name):
                    tkey = (entry.account_key, entry.chat_id, 0)
                    if tkey not in seen:
                        seen.add(tkey)
                        targets.append(
                            EndpointRecord(
                                id=synthetic_id,
                                chat_id=entry.chat_id,
                                topic_id=0,
                                title=entry.chat_title or str(entry.chat_id),
                                enabled=True,
                                account_key=entry.account_key,
                            )
                        )
                        synthetic_id -= 1

            self._routes_cache[key] = targets
            return list(targets)

    def get_targets_for_source_id(self, source_id: int) -> list[EndpointRecord]:
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT t.*
                FROM targets t
                INNER JOIN routes r ON r.target_id = t.id
                WHERE r.source_id = ? AND t.enabled = 1
                ORDER BY t.id ASC
                """,
                (source_id,),
            ).fetchall()
            return [self._row_to_endpoint(r) for r in rows]

    def count_routes(self) -> int:
        with self._lock:
            row = self.conn.execute("SELECT COUNT(*) AS cnt FROM routes").fetchone()
            return int(row["cnt"]) if row else 0

    # ------------------------------------------------------------------
    # Message Mappings (Edit & Delete Sync)
    # ------------------------------------------------------------------
    def save_message_mapping(
        self,
        source_chat_id: int,
        source_msg_id: int,
        target_chat_id: int,
        target_msg_id: int,
        target_topic_id: int = 0,
        *,
        account_key: str = "",
    ) -> None:
        with self._lock:
            self.conn.execute(
                """
                INSERT OR IGNORE INTO message_mappings
                    (source_chat_id, source_msg_id, target_chat_id, target_topic_id, target_msg_id, created_at, account_key)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    source_chat_id,
                    source_msg_id,
                    target_chat_id,
                    target_topic_id,
                    target_msg_id,
                    utc_now_iso(),
                    account_key,
                ),
            )
            self.conn.commit()

    def get_mappings_for_source_msg(
        self, source_chat_id: int, source_msg_id: int
    ) -> list[MessageMapping]:
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT source_chat_id, source_msg_id, target_chat_id, target_topic_id, target_msg_id, account_key
                FROM message_mappings
                WHERE source_chat_id = ? AND source_msg_id = ?
                ORDER BY id ASC
                """,
                (source_chat_id, source_msg_id),
            ).fetchall()
            return [
                MessageMapping(
                    source_chat_id=int(r["source_chat_id"]),
                    source_msg_id=int(r["source_msg_id"]),
                    target_chat_id=int(r["target_chat_id"]),
                    target_topic_id=int(r["target_topic_id"]),
                    target_msg_id=int(r["target_msg_id"]),
                    account_key=str(r["account_key"]),
                )
                for r in rows
            ]

    def get_mappings_for_source_msgs(
        self,
        source_msg_ids: Sequence[int],
        *,
        source_chat_id: int | None = None,
    ) -> list[MessageMapping]:
        if not source_msg_ids:
            return []
        placeholders = ",".join("?" for _ in source_msg_ids)
        params: list[int] = list(source_msg_ids)
        sql = (
            "SELECT source_chat_id, source_msg_id, target_chat_id, target_topic_id, target_msg_id, account_key "
            f"FROM message_mappings WHERE source_msg_id IN ({placeholders})"
        )
        if source_chat_id is not None:
            sql += " AND source_chat_id = ?"
            params.append(source_chat_id)
        with self._lock:
            rows = self.conn.execute(sql, tuple(params)).fetchall()
            return [
                MessageMapping(
                    source_chat_id=int(r["source_chat_id"]),
                    source_msg_id=int(r["source_msg_id"]),
                    target_chat_id=int(r["target_chat_id"]),
                    target_topic_id=int(r["target_topic_id"]),
                    target_msg_id=int(r["target_msg_id"]),
                    account_key=str(r["account_key"]),
                )
                for r in rows
            ]

    def delete_mappings_for_source_msgs(
        self,
        source_msg_ids: Sequence[int],
        *,
        source_chat_id: int | None = None,
    ) -> int:
        if not source_msg_ids:
            return 0
        placeholders = ",".join("?" for _ in source_msg_ids)
        params: list[int] = list(source_msg_ids)
        sql = f"DELETE FROM message_mappings WHERE source_msg_id IN ({placeholders})"
        if source_chat_id is not None:
            sql += " AND source_chat_id = ?"
            params.append(source_chat_id)
        with self._lock:
            cur = self.conn.execute(sql, tuple(params))
            self.conn.commit()
            return cur.rowcount

    def count_message_mappings(self) -> int:
        with self._lock:
            row = self.conn.execute("SELECT COUNT(*) AS cnt FROM message_mappings").fetchone()
            return int(row["cnt"]) if row else 0

    # ------------------------------------------------------------------
    # Stock Promo Pool + Per-Account Replicated Copies
    # ------------------------------------------------------------------
    def _row_to_promo(self, row: sqlite3.Row) -> PromoItem:
        return PromoItem(
            id=int(row["id"]),
            chat_id=int(row["chat_id"]),
            msg_id=int(row["msg_id"]),
            grouped_id=int(row["grouped_id"]) if row["grouped_id"] is not None else None,
            preview=str(row["preview"]),
            enabled=bool(row["enabled"]),
            last_used_at=row["last_used_at"],
            created_at=str(row["created_at"]),
            account_key=str(row["account_key"]),
        )

    def add_promo(
        self,
        chat_id: int,
        msg_id: int,
        *,
        grouped_id: int | None = None,
        preview: str = "",
        account_key: str = "",
    ) -> PromoItem:
        now = utc_now_iso()
        clean_preview = preview.strip().replace("\n", " ")[:80]
        with self._lock:
            self.conn.execute(
                """
                INSERT INTO promo_pool (chat_id, msg_id, grouped_id, preview, enabled, created_at, account_key)
                VALUES (?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT(chat_id, msg_id) DO UPDATE SET
                    grouped_id = excluded.grouped_id,
                    preview = excluded.preview,
                    account_key = CASE WHEN excluded.account_key != '' THEN excluded.account_key ELSE promo_pool.account_key END,
                    enabled = 1
                """,
                (chat_id, msg_id, grouped_id, clean_preview, now, account_key),
            )
            row = self.conn.execute(
                "SELECT * FROM promo_pool WHERE chat_id = ? AND msg_id = ?",
                (chat_id, msg_id),
            ).fetchone()
            self.conn.commit()
            return self._row_to_promo(row)

    def save_promo_copy(
        self,
        promo_id: int,
        account_key: str,
        chat_id: int,
        msg_id: int,
        *,
        grouped_id: int | None = None,
    ) -> None:
        with self._lock:
            self.conn.execute(
                """
                INSERT OR REPLACE INTO promo_copies
                    (promo_id, account_key, chat_id, msg_id, grouped_id)
                VALUES (?, ?, ?, ?, ?)
                """,
                (promo_id, account_key, chat_id, msg_id, grouped_id),
            )
            self.conn.commit()

    def get_promo_copies(self, promo_id: int) -> dict[str, PromoCopy]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM promo_copies WHERE promo_id = ?", (promo_id,)
            ).fetchall()
            return {
                str(r["account_key"]): PromoCopy(
                    promo_id=int(r["promo_id"]),
                    account_key=str(r["account_key"]),
                    chat_id=int(r["chat_id"]),
                    msg_id=int(r["msg_id"]),
                    grouped_id=int(r["grouped_id"]) if r["grouped_id"] is not None else None,
                )
                for r in rows
            }

    def get_promo(self, promo_id: int) -> PromoItem | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM promo_pool WHERE id = ?", (promo_id,)
            ).fetchone()
            return self._row_to_promo(row) if row else None

    def remove_promo(self, promo_id: int) -> bool:
        with self._lock:
            cur = self.conn.execute("DELETE FROM promo_pool WHERE id = ?", (promo_id,))
            self.conn.commit()
            return cur.rowcount > 0

    def list_promos(self, *, enabled_only: bool = False) -> list[PromoItem]:
        with self._lock:
            sql = "SELECT * FROM promo_pool"
            if enabled_only:
                sql += " WHERE enabled = 1"
            sql += " ORDER BY id ASC"
            return [self._row_to_promo(r) for r in self.conn.execute(sql).fetchall()]

    def mark_promo_used(self, promo_id: int) -> None:
        with self._lock:
            self.conn.execute(
                "UPDATE promo_pool SET last_used_at = ? WHERE id = ?",
                (utc_now_iso(), promo_id),
            )
            self.conn.commit()

    def next_round_robin_promo(self) -> PromoItem | None:
        with self._lock:
            promos = self.list_promos(enabled_only=True)
            if not promos:
                return None
            idx = self.get_int("promo_rr_index", 0) % len(promos)
            chosen = promos[idx]
            self.set_int("promo_rr_index", (idx + 1) % len(promos))
            return chosen

    # ------------------------------------------------------------------
    # URL Whitelist
    # ------------------------------------------------------------------
    def add_whitelist_pattern(self, pattern: str) -> bool:
        cleaned = pattern.strip().lower()
        if not cleaned:
            return False
        with self._lock:
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO url_whitelist (pattern, created_at) VALUES (?, ?)",
                (cleaned, utc_now_iso()),
            )
            self.conn.commit()
            self._whitelist_cache = None
            return cur.rowcount > 0

    def remove_whitelist_pattern(self, pattern: str) -> bool:
        cleaned = pattern.strip().lower()
        with self._lock:
            cur = self.conn.execute(
                "DELETE FROM url_whitelist WHERE pattern = ?", (cleaned,)
            )
            self.conn.commit()
            self._whitelist_cache = None
            return cur.rowcount > 0

    def remove_whitelist_by_id(self, entry_id: int) -> str | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT pattern FROM url_whitelist WHERE id = ?", (int(entry_id),)
            ).fetchone()
            if not row:
                return None
            pattern = str(row["pattern"])
            self.conn.execute("DELETE FROM url_whitelist WHERE id = ?", (int(entry_id),))
            self.conn.commit()
            self._whitelist_cache = None
            return pattern

    def list_whitelist_entries(self) -> list[tuple[int, str]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT id, pattern FROM url_whitelist ORDER BY pattern ASC"
            ).fetchall()
            return [(int(r["id"]), str(r["pattern"])) for r in rows]

    def list_whitelist_patterns(self) -> list[str]:
        with self._lock:
            if self._whitelist_cache is None:
                rows = self.conn.execute(
                    "SELECT pattern FROM url_whitelist ORDER BY pattern ASC"
                ).fetchall()
                self._whitelist_cache = [str(r["pattern"]) for r in rows]
            return list(self._whitelist_cache)

    # ------------------------------------------------------------------
    # Admin UI Tracked Messages (single-panel & version-bump cleanup)
    # ------------------------------------------------------------------
    def track_ui_message(self, chat_id: int, msg_id: int, kind: str = "panel") -> None:
        with self._lock:
            self.conn.execute(
                """
                INSERT OR REPLACE INTO ui_messages (chat_id, msg_id, kind, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (chat_id, msg_id, kind, utc_now_iso()),
            )
            self.conn.commit()

    def list_ui_messages(
        self, chat_id: int | None = None, *, kind: str | None = None
    ) -> list[tuple[int, int, str]]:
        clauses: list[str] = []
        params: list[object] = []
        if chat_id is not None:
            clauses.append("chat_id = ?")
            params.append(chat_id)
        if kind is not None:
            clauses.append("kind = ?")
            params.append(kind)
        sql = "SELECT chat_id, msg_id, kind FROM ui_messages"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY msg_id ASC"
        with self._lock:
            rows = self.conn.execute(sql, tuple(params)).fetchall()
            return [(int(r["chat_id"]), int(r["msg_id"]), str(r["kind"])) for r in rows]

    def untrack_ui_messages(
        self, chat_id: int, msg_ids: Iterable[int] | None = None
    ) -> None:
        with self._lock:
            if msg_ids is None:
                self.conn.execute("DELETE FROM ui_messages WHERE chat_id = ?", (chat_id,))
            else:
                ids = list(msg_ids)
                if ids:
                    placeholders = ",".join("?" for _ in ids)
                    self.conn.execute(
                        f"DELETE FROM ui_messages WHERE chat_id = ? AND msg_id IN ({placeholders})",
                        (chat_id, *ids),
                    )
            self.conn.commit()
