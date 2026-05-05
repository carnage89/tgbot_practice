from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class Database:
    def __init__(self, path: str) -> None:
        self.path = path
        self.init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        return conn

    def init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    telegram_user_id INTEGER PRIMARY KEY,
                    reminder_minutes INTEGER NOT NULL DEFAULT 30,
                    calendar_id TEXT NOT NULL DEFAULT 'all',
                    token_encrypted TEXT,
                    token_updated_at TEXT,
                    last_history_sync TEXT
                );

                CREATE TABLE IF NOT EXISTS oauth_states (
                    telegram_user_id INTEGER PRIMARY KEY,
                    state TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS notified_events (
                    telegram_user_id INTEGER NOT NULL,
                    event_id TEXT NOT NULL,
                    event_start TEXT NOT NULL,
                    reminder_minutes INTEGER NOT NULL,
                    notified_at TEXT NOT NULL,
                    PRIMARY KEY (telegram_user_id, event_id, event_start, reminder_minutes)
                );

                CREATE TABLE IF NOT EXISTS meetings_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    telegram_user_id INTEGER NOT NULL,
                    event_id TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    start_time TEXT NOT NULL,
                    end_time TEXT NOT NULL,
                    link TEXT,
                    inserted_at TEXT NOT NULL,
                    UNIQUE (telegram_user_id, event_id, end_time)
                );
                """
            )

    def ensure_user(self, telegram_user_id: int) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO users (telegram_user_id, reminder_minutes, calendar_id)
                VALUES (?, 30, 'all')
                ON CONFLICT(telegram_user_id) DO NOTHING
                """,
                (telegram_user_id,),
            )

    def migrate_primary_to_all(self) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET calendar_id = 'all' WHERE calendar_id = 'primary'"
            )

    def get_user(self, telegram_user_id: int) -> sqlite3.Row | None:
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM users WHERE telegram_user_id = ?",
                (telegram_user_id,),
            ).fetchone()

    def set_user_reminder(self, telegram_user_id: int, minutes: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET reminder_minutes = ? WHERE telegram_user_id = ?",
                (minutes, telegram_user_id),
            )

    def set_user_calendar(self, telegram_user_id: int, calendar_id: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET calendar_id = ? WHERE telegram_user_id = ?",
                (calendar_id, telegram_user_id),
            )

    def save_oauth_state(self, telegram_user_id: int, state: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO oauth_states (telegram_user_id, state, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(telegram_user_id) DO UPDATE SET
                    state = excluded.state,
                    created_at = excluded.created_at
                """,
                (telegram_user_id, state, utc_now_iso()),
            )

    def get_oauth_state(self, telegram_user_id: int) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT state FROM oauth_states WHERE telegram_user_id = ?",
                (telegram_user_id,),
            ).fetchone()
            return row["state"] if row else None

    def clear_oauth_state(self, telegram_user_id: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM oauth_states WHERE telegram_user_id = ?",
                (telegram_user_id,),
            )

    def save_user_token(self, telegram_user_id: int, encrypted_token: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE users
                SET token_encrypted = ?, token_updated_at = ?
                WHERE telegram_user_id = ?
                """,
                (encrypted_token, utc_now_iso(), telegram_user_id),
            )

    def clear_user_token(self, telegram_user_id: int) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE users
                SET token_encrypted = NULL, token_updated_at = NULL
                WHERE telegram_user_id = ?
                """,
                (telegram_user_id,),
            )

    def get_connected_users(self) -> list[sqlite3.Row]:
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM users WHERE token_encrypted IS NOT NULL"
            ).fetchall()

    def was_event_notified(
        self,
        telegram_user_id: int,
        event_id: str,
        event_start: str,
        reminder_minutes: int,
    ) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM notified_events
                WHERE telegram_user_id = ?
                  AND event_id = ?
                  AND event_start = ?
                  AND reminder_minutes = ?
                """,
                (telegram_user_id, event_id, event_start, reminder_minutes),
            ).fetchone()
            return row is not None

    def mark_event_notified(
        self,
        telegram_user_id: int,
        event_id: str,
        event_start: str,
        reminder_minutes: int,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO notified_events (
                    telegram_user_id, event_id, event_start, reminder_minutes, notified_at
                )
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(telegram_user_id, event_id, event_start, reminder_minutes) DO NOTHING
                """,
                (telegram_user_id, event_id, event_start, reminder_minutes, utc_now_iso()),
            )

    def add_history_item(
        self,
        telegram_user_id: int,
        event_id: str,
        summary: str,
        start_time: str,
        end_time: str,
        link: str | None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO meetings_history (
                    telegram_user_id, event_id, summary, start_time, end_time, link, inserted_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(telegram_user_id, event_id, end_time) DO NOTHING
                """,
                (telegram_user_id, event_id, summary, start_time, end_time, link, utc_now_iso()),
            )

    def prune_history(self, telegram_user_id: int, keep_last: int = 10) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                DELETE FROM meetings_history
                WHERE telegram_user_id = ?
                  AND id NOT IN (
                    SELECT id FROM meetings_history
                    WHERE telegram_user_id = ?
                    ORDER BY datetime(end_time) DESC
                    LIMIT ?
                  )
                """,
                (telegram_user_id, telegram_user_id, keep_last),
            )

    def get_history(self, telegram_user_id: int, limit: int = 10) -> list[sqlite3.Row]:
        with self._connect() as conn:
            return conn.execute(
                """
                SELECT summary, start_time, end_time, link
                FROM meetings_history
                WHERE telegram_user_id = ?
                ORDER BY datetime(end_time) DESC
                LIMIT ?
                """,
                (telegram_user_id, limit),
            ).fetchall()

    def get_last_history_sync(self, telegram_user_id: int) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT last_history_sync FROM users WHERE telegram_user_id = ?",
                (telegram_user_id,),
            ).fetchone()
            return row["last_history_sync"] if row else None

    def set_last_history_sync(self, telegram_user_id: int, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET last_history_sync = ? WHERE telegram_user_id = ?",
                (value, telegram_user_id),
            )

    def get_user_value(self, telegram_user_id: int, column: str) -> Any:
        if column not in {"token_encrypted", "calendar_id", "reminder_minutes"}:
            raise ValueError(f"Unsupported column: {column}")
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT {column} FROM users WHERE telegram_user_id = ?",
                (telegram_user_id,),
            ).fetchone()
            return row[column] if row else None
