"""Фоновые задачи проверки почты и доставка уведомлений."""
from __future__ import annotations

import asyncio
import html
import logging
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import LinkPreviewOptions

from crypto import SecretBox, SecretError
from db import Database
from filters import matches_filters
from formatter import build_digest, strip_html
from mail_client import MailError, fetch_new_mail

logger = logging.getLogger(__name__)

MIN_INTERVAL_SECONDS = 30


@dataclass(slots=True)
class RuntimeState:
    last_check: datetime | None = None
    next_check: datetime | None = None
    last_error: str | None = None
    last_notified_error: str | None = None
    sent_messages: int = 0


@dataclass(slots=True)
class CheckResult:
    ok: bool
    messages: int = 0
    skipped: int = 0
    error: str | None = None
    busy: bool = False
    reset: bool = False
    initial: bool = False


class MailScheduler:
    def __init__(self, bot: Bot, db: Database, secrets: SecretBox, tz: tzinfo) -> None:
        self.bot = bot
        self.db = db
        self.secrets = secrets
        self.tz = tz
        self._tasks: dict[int, asyncio.Task] = {}
        self._locks: dict[int, asyncio.Lock] = {}
        self._runtime: dict[int, RuntimeState] = {}

    # ------------------------------------------------------------------ tasks
    async def start_enabled(self) -> None:
        for account in await self.db.list_enabled():
            logger.info("Возобновляю мониторинг для чата %s", account.chat_id)
            await self.start_for(account.chat_id)

    def is_running(self, chat_id: int) -> bool:
        task = self._tasks.get(chat_id)
        return bool(task and not task.done())

    async def start_for(self, chat_id: int) -> None:
        await self.stop_for(chat_id)
        self._tasks[chat_id] = asyncio.create_task(
            self._loop(chat_id), name=f"mail-check-{chat_id}"
        )

    async def stop_for(self, chat_id: int) -> None:
        task = self._tasks.pop(chat_id, None)
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        runtime = self._runtime.get(chat_id)
        if runtime is not None:
            runtime.next_check = None

    async def restart(self, chat_id: int) -> None:
        await self.start_for(chat_id)

    async def shutdown(self) -> None:
        for chat_id in list(self._tasks):
            await self.stop_for(chat_id)

    def runtime_state(self, chat_id: int) -> RuntimeState:
        return self._runtime.setdefault(chat_id, RuntimeState())

    def clear_runtime(self, chat_id: int) -> None:
        self._runtime.pop(chat_id, None)

    async def _loop(self, chat_id: int) -> None:
        logger.info("Мониторинг запущен для чата %s", chat_id)
        try:
            while True:
                account = await self.db.get_account(chat_id)
                if account is None or not account.enabled:
                    break
                try:
                    await self.check_account(chat_id, notify_errors=True)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("Неожиданная ошибка при проверке почты для чата %s", chat_id)

                account = await self.db.get_account(chat_id)
                if account is None or not account.enabled:
                    break

                delay = max(account.interval_seconds, MIN_INTERVAL_SECONDS)
                runtime = self.runtime_state(chat_id)
                runtime.next_check = datetime.now(self.tz) + timedelta(seconds=delay)
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            raise
        finally:
            runtime = self._runtime.get(chat_id)
            if runtime is not None:
                runtime.next_check = None
            logger.info("Мониторинг остановлен для чата %s", chat_id)

    # ------------------------------------------------------------------ check
    async def check_account(self, chat_id: int, notify_errors: bool = False) -> CheckResult:
        lock = self._locks.setdefault(chat_id, asyncio.Lock())
        if lock.locked():
            return CheckResult(ok=False, busy=True)

        async with lock:
            account = await self.db.get_account(chat_id)
            if account is None:
                return CheckResult(ok=False, error="Настройки не найдены.")

            runtime = self.runtime_state(chat_id)
            runtime.last_check = datetime.now(self.tz)

            try:
                password = self.secrets.decrypt(account.imap_password)
                result = await asyncio.to_thread(
                    fetch_new_mail,
                    account.imap_server,
                    account.imap_port,
                    account.imap_user,
                    password,
                    account.folder,
                    account.last_uid,
                    account.uidvalidity,
                    self.tz,
                )
            except (MailError, SecretError) as exc:
                message = str(exc)
                runtime.last_error = message
                if notify_errors:
                    if runtime.last_notified_error != message:
                        await self._safe_send(
                            chat_id,
                            f"⚠️ <b>Ошибка проверки почты</b>\n{html.escape(message)}",
                        )
                    runtime.last_notified_error = message
                logger.warning("Ошибка проверки почты для чата %s: %s", chat_id, message)
                return CheckResult(ok=False, error=message)

            runtime.last_error = None
            if notify_errors and runtime.last_notified_error is not None:
                await self._safe_send(chat_id, "✅ Доступ к почте восстановлен.")
            runtime.last_notified_error = None

            if result.reset and notify_errors:
                await self._safe_send(
                    chat_id,
                    f"ℹ️ Папка «{html.escape(account.folder)}» была переиндексирована "
                    "сервером. Точка отсчёта обновлена, старые письма не отправлялись.",
                )

            matched = [
                email
                for email in result.messages
                if matches_filters(
                    email,
                    filter_from=account.filter_from,
                    filter_subject=account.filter_subject,
                    filter_email=account.filter_email,
                    mode=account.filter_mode,
                )
            ]
            skipped = len(result.messages) - len(matched)

            if matched:
                for chunk in build_digest(matched, account.message_length):
                    await self._safe_send(chat_id, chunk)
                runtime.sent_messages += len(matched)
                logger.info(
                    "Отправлено писем для чата %s: %s (отфильтровано: %s)",
                    chat_id,
                    len(matched),
                    skipped,
                )

            await self.db.save_runtime(chat_id, result.last_uid, result.uidvalidity)
            return CheckResult(
                ok=True,
                messages=len(matched),
                skipped=skipped,
                reset=result.reset,
                initial=result.initial,
            )

    # ------------------------------------------------------------------ send
    async def _safe_send(self, chat_id: int, text: str) -> None:
        try:
            await self.bot.send_message(
                chat_id,
                text,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        except TelegramBadRequest as exc:
            error_text = str(exc).lower()
            if "parse" in error_text or "entit" in error_text or "tag" in error_text:
                logger.warning("Telegram не смог разобрать HTML, отправляю как текст: %s", exc)
                try:
                    await self.bot.send_message(chat_id, strip_html(text))
                except TelegramAPIError:
                    logger.exception("Не удалось отправить сообщение в чат %s", chat_id)
            else:
                logger.error("Telegram отклонил сообщение для чата %s: %s", chat_id, exc)
        except TelegramAPIError as exc:
            logger.error("Не удалось отправить сообщение в чат %s: %s", chat_id, exc)
