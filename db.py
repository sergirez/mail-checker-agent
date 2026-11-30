"""Хранилище настроек пользователей (SQLite через aiosqlite)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    chat_id          INTEGER PRIMARY KEY,
    imap_server      TEXT    NOT NULL,
    imap_port        INTEGER NOT NULL DEFAULT 993,
    imap_user        TEXT    NOT NULL,
    imap_password    TEXT    NOT NULL,
    folder           TEXT    NOT NULL DEFAULT 'INBOX',
    interval_seconds INTEGER NOT NULL DEFAULT 300,
    message_length   INTEGER NOT NULL DEFAULT 500,
    filter_from      TEXT    NOT NULL DEFAULT '',
    filter_subject   TEXT    NOT NULL DEFAULT '',
    filter_email     TEXT    NOT NULL DEFAULT '',
    filter_mode      TEXT    NOT NULL DEFAULT 'contains',
    enabled          INTEGER NOT NULL DEFAULT 0,
    last_uid         INTEGER,
    uidvalidity      INTEGER,
    created_at       TEXT    NOT NULL,
    updated_at       TEXT    NOT NULL
);
"""

# Поля, которые разрешено менять через update_field (защита от SQL-инъекций).
EDITABLE_FIELDS = {
    "imap_server",
    "imap_port",
    "imap_user",
    "imap_password",
    "folder",
    "interval_seconds",
    "message_length",
    "filter_from",
    "filter_subject",
    "filter_email",
    "filter_mode",
}
# При смене этих полей точку отсчёта UID нужно сбросить.
RESET_TRACKING_FIELDS = {"imap_server", "imap_port", "imap_user", "folder"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(slots=True)
class Account:
    chat_id: int
    imap_server: str
    imap_port: int
    imap_user: str
    imap_password: str  # зашифровано
    folder: str
    interval_seconds: int
    message_length: int
    filter_from: str
    filter_subject: str
    filter_email: str
    filter_mode: str
    enabled: bool
    last_uid: int | None
    uidvalidity: int | None
    created_at: str
    updated_at: str


def _row_to_account(row: aiosqlite.Row) -> Account:
    return Account(
        chat_id=row["chat_id"],
        imap_server=row["imap_server"],
        imap_port=row["imap_port"],
        imap_user=row["imap_user"],
        imap_password=row["imap_password"],
        folder=row["folder"],
        interval_seconds=row["interval_seconds"],
        message_length=row["message_length"],
        filter_from=row["filter_from"],
        filter_subject=row["filter_subject"],
        filter_email=row["filter_email"],
        filter_mode=row["filter_mode"],
        enabled=bool(row["enabled"]),
        last_uid=row["last_uid"],
        uidvalidity=row["uidvalidity"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class Database:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._conn: aiosqlite.Connection | None = None

    async def connect(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL")
        await self._conn.executescript(SCHEMA)
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("База данных не подключена")
        return self._conn

    async def get_account(self, chat_id: int) -> Account | None:
        async with self.conn.execute(
            "SELECT * FROM accounts WHERE chat_id = ?", (chat_id,)
        ) as cursor:
            row = await cursor.fetchone()
        return _row_to_account(row) if row else None

    async def list_enabled(self) -> list[Account]:
        async with self.conn.execute(
            "SELECT * FROM accounts WHERE enabled = 1"
        ) as cursor:
            rows = await cursor.fetchall()
        return [_row_to_account(row) for row in rows]

    async def upsert_account(
        self,
        *,
        chat_id: int,
        imap_server: str,
        imap_port: int,
        imap_user: str,
        imap_password: str,
        folder: str,
        interval_seconds: int,
        message_length: int,
        enabled: bool,
    ) -> Account:
        """Создаёт/обновляет конфигурацию.

        Фильтры при повторной настройке сохраняются. Точка отсчёта UID
        сохраняется, если не изменились сервер, логин и папка.
        """
        now = _now()
        await self.conn.execute(
            """
            INSERT INTO accounts (
                chat_id, imap_server, imap_port, imap_user, imap_password, folder,
                interval_seconds, message_length, enabled,
                last_uid, uidvalidity, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                imap_server      = excluded.imap_server,
                imap_port        = excluded.imap_port,
                imap_user        = excluded.imap_user,
                imap_password    = excluded.imap_password,
                folder           = excluded.folder,
                interval_seconds = excluded.interval_seconds,
                message_length   = excluded.message_length,
                enabled          = excluded.enabled,
                last_uid = CASE
                    WHEN imap_server = excluded.imap_server
                     AND imap_user = excluded.imap_user
                     AND folder = excluded.folder
                    THEN last_uid ELSE NULL END,
                uidvalidity = CASE
                    WHEN imap_server = excluded.imap_server
                     AND imap_user = excluded.imap_user
                     AND folder = excluded.folder
                    THEN uidvalidity ELSE NULL END,
                updated_at = excluded.updated_at
            """,
            (
                chat_id,
                imap_server,
                imap_port,
                imap_user,
                imap_password,
                folder,
                interval_seconds,
                message_length,
                int(enabled),
                now,
                now,
            ),
        )
        await self.conn.commit()
        account = await self.get_account(chat_id)
        if account is None:  # pragma: no cover - защита от гонок
            raise RuntimeError("Не удалось сохранить настройки")
        return account

    async def update_field(self, chat_id: int, field: str, value: object) -> None:
        if field not in EDITABLE_FIELDS:
            raise ValueError(f"Недопустимое поле: {field}")
        reset = ", last_uid = NULL, uidvalidity = NULL" if field in RESET_TRACKING_FIELDS else ""
        await self.conn.execute(
            f"UPDATE accounts SET {field} = ?, updated_at = ?{reset} WHERE chat_id = ?",
            (value, _now(), chat_id),
        )
        await self.conn.commit()

    async def save_runtime(
        self, chat_id: int, last_uid: int | None, uidvalidity: int | None
    ) -> None:
        await self.conn.execute(
            "UPDATE accounts SET last_uid = ?, uidvalidity = ? WHERE chat_id = ?",
            (last_uid, uidvalidity, chat_id),
        )
        await self.conn.commit()

    async def set_enabled(self, chat_id: int, enabled: bool) -> None:
        await self.conn.execute(
            "UPDATE accounts SET enabled = ?, updated_at = ? WHERE chat_id = ?",
            (int(enabled), _now(), chat_id),
        )
        await self.conn.commit()

    async def delete_account(self, chat_id: int) -> None:
        await self.conn.execute("DELETE FROM accounts WHERE chat_id = ?", (chat_id,))
        await self.conn.commit()
