"""Точка входа: запуск Telegram-бота и планировщика проверки почты."""
from __future__ import annotations

import asyncio
import logging
import sys

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramUnauthorizedError
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand

import config
from crypto import SecretBox, SecretError
from db import Database
from handlers import AccessMiddleware, router
from scheduler import MailScheduler

logger = logging.getLogger("mailbot")

BOT_COMMANDS = [
    BotCommand(command="start", description="Настроить бота / запустить мониторинг"),
    BotCommand(command="setup", description="Перенастроить подключение с нуля"),
    BotCommand(command="settings", description="Настройки подключения и фильтров"),
    BotCommand(command="status", description="Состояние мониторинга"),
    BotCommand(command="cancel", description="Отменить текущий ввод"),
    BotCommand(command="help", description="Справка"),
]


def setup_logging() -> None:
    logging.basicConfig(
        level=getattr(logging, config.LOG_LEVEL, logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )


async def main() -> int:
    setup_logging()

    if not config.TG_TOKEN or config.TG_TOKEN.upper() in {"TOKEN", "NONE"}:
        logger.error("Не задан TG_TOKEN. Укажите его в .env (см. .env.example).")
        return 2

    config.DATA_DIR.mkdir(parents=True, exist_ok=True)

    try:
        secrets = SecretBox(config.SECRET_KEY_FILE, config.SECRET_KEY)
    except SecretError as exc:
        logger.error("Ошибка инициализации шифрования: %s", exc)
        return 2

    db = Database(config.DB_PATH)
    await db.connect()

    bot = Bot(
        token=config.TG_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    scheduler = MailScheduler(bot, db, secrets, config.LOCAL_TZ)

    dispatcher = Dispatcher(storage=MemoryStorage())
    dispatcher["db"] = db
    dispatcher["scheduler"] = scheduler
    dispatcher["secrets"] = secrets
    dispatcher.message.outer_middleware(AccessMiddleware())
    dispatcher.callback_query.outer_middleware(AccessMiddleware())
    dispatcher.include_router(router)

    try:
        await bot.set_my_commands(BOT_COMMANDS)
        await scheduler.start_enabled()
        logger.info(
            "Бот запущен. База: %s, часовой пояс: %s",
            config.DB_PATH,
            config.LOCAL_TZ_NAME,
        )
        await dispatcher.start_polling(
            bot, allowed_updates=dispatcher.resolve_used_update_types()
        )
    except TelegramUnauthorizedError:
        logger.error("Telegram отклонил TG_TOKEN. Проверьте токен в .env.")
        return 3
    except asyncio.CancelledError:
        raise
    finally:
        await scheduler.shutdown()
        await db.close()
        await bot.session.close()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        pass
