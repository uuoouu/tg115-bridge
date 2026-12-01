"""SQLite persistence for tasks and per-chat settings.

A single connection is used from the asyncio event loop; all database calls are
short and synchronous, so this is enough for a personal NAS deployment.
"""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    kind              TEXT    NOT NULL,
    bot               TEXT    NOT NULL DEFAULT 'ingest',
    chat_id           INTEGER NOT NULL,
    user_id           INTEGER,
    message_id        INTEGER,
    status_message_id INTEGER,
    status            TEXT    NOT NULL,
    filename          TEXT    NOT NULL DEFAULT '',
    local_path        TEXT    NOT NULL DEFAULT '',
    remote_dir        TEXT    NOT NULL DEFAULT '',
    remote_path       TEXT    NOT NULL DEFAULT '',
    remote_id         TEXT    NOT NULL DEFAULT '',
    remote_state      TEXT    NOT NULL DEFAULT '',
    downloaded_at     TEXT    NOT NULL DEFAULT '',
    downloaded_bytes  INTEGER NOT NULL DEFAULT 0,
    stats_counted     INTEGER NOT NULL DEFAULT 0,
    size              INTEGER NOT NULL DEFAULT 0,
    expected_size     INTEGER,
    payload           TEXT    NOT NULL DEFAULT '',
    error             TEXT,
    created_at        TEXT    NOT NULL,
    updated_at        TEXT    NOT NULL,
    finished_at       TEXT
);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_tasks_chat ON tasks(chat_id, id);

CREATE TABLE IF NOT EXISTS chat_settings (
    chat_id    INTEGER NOT NULL,
    bot        TEXT    NOT NULL,
    key        TEXT    NOT NULL,
    value      TEXT    NOT NULL,
    updated_at TEXT    NOT NULL,
    PRIMARY KEY (chat_id, bot, key)
);

CREATE TABLE IF NOT EXISTS stats_daily (
    day              TEXT    PRIMARY KEY,
    downloaded_files INTEGER NOT NULL DEFAULT 0,
    downloaded_bytes INTEGER NOT NULL DEFAULT 0,
    offline_files    INTEGER NOT NULL DEFAULT 0
);
"""

EDITABLE_FIELDS = frozenset(
    {
        "status",
        "status_message_id",
        "filename",
        "local_path",
        "remote_dir",
        "remote_path",
        "remote_id",
        "remote_state",
        "size",
        "expected_size",
        "payload",
        "error",
        "finished_at",
    }
)

FINISHED_STATUSES = frozenset({"done", "failed"})
UNFINISHED_STATUSES = ("queued", "downloading", "uploading", "offline_submitting")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            self.path, timeout=30.0, isolation_level=None
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(SCHEMA)
        columns = {
            row["name"] for row in self._conn.execute("PRAGMA table_info(tasks)")
        }
        for name, ddl in (
            ("remote_id", "TEXT NOT NULL DEFAULT ''"),
            ("remote_state", "TEXT NOT NULL DEFAULT ''"),
            ("downloaded_at", "TEXT NOT NULL DEFAULT ''"),
            ("downloaded_bytes", "INTEGER NOT NULL DEFAULT 0"),
            ("stats_counted", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if name not in columns:
                self._conn.execute(
                    f"ALTER TABLE tasks ADD COLUMN {name} {ddl}"
                )

    def close(self) -> None:
        self._conn.close()

    # ------------------------------------------------------------------ tasks
    def create_task(
        self,
        *,
        kind: str,
        chat_id: int,
        bot: str = "ingest",
        user_id: int | None = None,
        message_id: int | None = None,
        status_message_id: int | None = None,
        status: str = "queued",
        filename: str = "",
        local_path: str = "",
        remote_dir: str = "",
        remote_path: str = "",
        remote_id: str = "",
        size: int = 0,
        expected_size: int | None = None,
        payload: str = "",
        error: str | None = None,
    ) -> int:
        payload = payload or ""
        now = iso(utcnow())
        cursor = self._conn.execute(
            """
            INSERT INTO tasks (
                kind, bot, chat_id, user_id, message_id, status_message_id, status,
                filename, local_path, remote_dir, remote_path, remote_id, size,
                expected_size, payload, error, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                kind,
                bot,
                chat_id,
                user_id,
                message_id,
                status_message_id,
                status,
                filename,
                local_path,
                remote_dir,
                remote_path,
                remote_id,
                size,
                expected_size,
                payload,
                error,
                now,
                now,
            ),
        )
        return int(cursor.lastrowid)

    def get_task(self, task_id: int) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        return dict(row) if row else None

    def update_task(self, task_id: int, **fields: Any) -> None:
        unknown = set(fields) - EDITABLE_FIELDS
        if unknown:
            raise ValueError(f"cannot update task fields: {sorted(unknown)}")
        if not fields:
            return
        if fields.get("status") in FINISHED_STATUSES and "finished_at" not in fields:
            fields["finished_at"] = iso(utcnow())
        fields["updated_at"] = iso(utcnow())
        assignments = ", ".join(f"{name} = ?" for name in fields)
        values = [*fields.values(), task_id]
        self._conn.execute(
            f"UPDATE tasks SET {assignments} WHERE id = ?", values
        )

    def delete_task(self, task_id: int) -> bool:
        cursor = self._conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        return cursor.rowcount > 0

    def pause_unfinished(self) -> int:
        """Mark every queued/downloading task as paused."""

        cursor = self._conn.execute(
            "UPDATE tasks SET status = 'paused', updated_at = ? "
            "WHERE status IN ('queued', 'downloading')",
            (iso(utcnow()),),
        )
        return cursor.rowcount

    def delete_tasks(self, statuses: tuple[str, ...] | None = None) -> int:
        """Delete tasks (optionally only those in given statuses)."""

        if statuses:
            placeholders = ", ".join("?" for _ in statuses)
            cursor = self._conn.execute(
                f"DELETE FROM tasks WHERE status IN ({placeholders})", statuses
            )
        else:
            cursor = self._conn.execute("DELETE FROM tasks")
        return cursor.rowcount

    # ------------------------------------------------------------------ stats
    def record_download(self, task_id: int, size: int, day: str) -> bool:
        """Count a finished Telegram download once (survives task deletion)."""

        row = self.get_task(task_id)
        if not row or row["downloaded_at"]:
            return False
        now = iso(utcnow())
        self._conn.execute(
            "UPDATE tasks SET downloaded_at = ?, downloaded_bytes = ?, updated_at = ? "
            "WHERE id = ?",
            (now, int(size), now, task_id),
        )
        self._conn.execute(
            """
            INSERT INTO stats_daily (day, downloaded_files, downloaded_bytes, offline_files)
            VALUES (?, 1, ?, 0)
            ON CONFLICT(day) DO UPDATE SET
                downloaded_files = downloaded_files + 1,
                downloaded_bytes = downloaded_bytes + excluded.downloaded_bytes
            """,
            (day, int(size)),
        )
        return True

    def record_offline(self, task_id: int, count: int, day: str) -> bool:
        """Count accepted offline links once (one magnet/torrent per link)."""

        row = self.get_task(task_id)
        if not row or row["stats_counted"]:
            return False
        self._conn.execute(
            "UPDATE tasks SET stats_counted = 1, updated_at = ? WHERE id = ?",
            (iso(utcnow()), task_id),
        )
        self._conn.execute(
            """
            INSERT INTO stats_daily (day, downloaded_files, downloaded_bytes, offline_files)
            VALUES (?, 0, 0, ?)
            ON CONFLICT(day) DO UPDATE SET
                offline_files = offline_files + excluded.offline_files
            """,
            (day, int(count)),
        )
        return True

    def stats(self, today: str, days: int = 7) -> dict[str, Any]:
        row = self._conn.execute(
            "SELECT * FROM stats_daily WHERE day = ?", (today,)
        ).fetchone()
        totals = self._conn.execute(
            "SELECT COALESCE(SUM(downloaded_files), 0) AS downloaded_files, "
            "COALESCE(SUM(downloaded_bytes), 0) AS downloaded_bytes, "
            "COALESCE(SUM(offline_files), 0) AS offline_files FROM stats_daily"
        ).fetchone()
        def block(item: Any) -> dict[str, int]:
            if item is None:
                return {"files": 0, "bytes": 0, "offline": 0}
            return {
                "files": int(item["downloaded_files"]),
                "bytes": int(item["downloaded_bytes"]),
                "offline": int(item["offline_files"]),
            }

        # Return a continuous range (oldest -> newest) so the chart keeps a
        # stable 7-day axis even on days without activity.
        days = max(1, int(days))
        end = date.fromisoformat(today)
        start = end - timedelta(days=days - 1)
        rows = self._conn.execute(
            "SELECT * FROM stats_daily WHERE day >= ? AND day <= ?",
            (start.isoformat(), end.isoformat()),
        ).fetchall()
        by_day = {item["day"]: item for item in rows}
        recent = []
        for offset in range(days):
            day = (start + timedelta(days=offset)).isoformat()
            recent.append({"day": day, **block(by_day.get(day))})

        return {
            "day": today,
            "today": block(row),
            "total": block(totals),
            "recent": recent,
        }

    def list_tasks(
        self,
        *,
        chat_id: int | None = None,
        limit: int = 10,
        statuses: tuple[str, ...] | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if chat_id is not None:
            clauses.append("chat_id = ?")
            params.append(chat_id)
        if statuses:
            placeholders = ", ".join("?" for _ in statuses)
            clauses.append(f"status IN ({placeholders})")
            params.extend(statuses)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._conn.execute(
            f"SELECT * FROM tasks {where} ORDER BY id DESC LIMIT ?",
            (*params, max(1, limit)),
        ).fetchall()
        return [dict(row) for row in rows]

    def unfinished_tasks(self) -> list[dict[str, Any]]:
        placeholders = ", ".join("?" for _ in UNFINISHED_STATUSES)
        rows = self._conn.execute(
            f"SELECT * FROM tasks WHERE status IN ({placeholders}) ORDER BY id",
            UNFINISHED_STATUSES,
        ).fetchall()
        return [dict(row) for row in rows]

    def counts_by_status(self) -> dict[str, int]:
        rows = self._conn.execute(
            "SELECT status, COUNT(*) AS n FROM tasks GROUP BY status"
        ).fetchall()
        return {row["status"]: int(row["n"]) for row in rows}

    def fail_unfinished(self, reason: str) -> int:
        """Mark leftover tasks as failed (used for unrecoverable states)."""

        placeholders = ", ".join("?" for _ in UNFINISHED_STATUSES)
        now = iso(utcnow())
        cursor = self._conn.execute(
            f"""
            UPDATE tasks
            SET status = 'failed', error = ?, updated_at = ?, finished_at = ?
            WHERE status IN ({placeholders})
            """,
            (reason, now, now, *UNFINISHED_STATUSES),
        )
        return int(cursor.rowcount)

    # --------------------------------------------------------------- settings
    def get_setting(self, chat_id: int, bot: str, key: str) -> str | None:
        row = self._conn.execute(
            "SELECT value FROM chat_settings WHERE chat_id = ? AND bot = ? AND key = ?",
            (chat_id, bot, key),
        ).fetchone()
        return str(row["value"]) if row else None

    def set_setting(self, chat_id: int, bot: str, key: str, value: str) -> None:
        self._conn.execute(
            """
            INSERT INTO chat_settings (chat_id, bot, key, value, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(chat_id, bot, key) DO UPDATE SET
                value = excluded.value,
                updated_at = excluded.updated_at
            """,
            (chat_id, bot, key, value, iso(utcnow())),
        )

    def get_dir(self, chat_id: int, bot: str, default: str) -> str:
        return self.get_setting(chat_id, bot, "remote_dir") or default

    def close(self) -> None:
        self._conn.close()
