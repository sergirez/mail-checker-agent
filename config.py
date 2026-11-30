"""Конфигурация приложения.

Все секреты и параметры окружения читаются из .env (или переменных окружения).
В коде никаких паролей и токенов быть не должно.
"""
from __future__ import annotations

import os
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_ids(name: str) -> set[int]:
    raw = os.getenv(name, "")
    ids: set[int] = set()
    for chunk in raw.replace(";", ",").split(","):
        chunk = chunk.strip()
        if chunk.lstrip("-").isdigit():
            ids.add(int(chunk))
    return ids


# --- Telegram -----------------------------------------------------------------
TG_TOKEN: str = os.getenv("TG_TOKEN", "").strip()
# Пустой список = бот открыт всем. Для личного бота лучше указать свой ID.
ALLOWED_USERS: set[int] = _env_ids("ALLOWED_USERS")

# --- Данные -------------------------------------------------------------------
DATA_DIR: Path = Path(os.getenv("DATA_DIR", str(BASE_DIR / "data")))
DB_PATH: Path = Path(os.getenv("DB_PATH", str(DATA_DIR / "mailbot.sqlite3")))
SECRET_KEY_FILE: Path = Path(
    os.getenv("SECRET_KEY_FILE", str(DATA_DIR / "secret.key"))
)
# Ключ Fernet для шифрования паролей почты. Если не задан — генерируется файл.
SECRET_KEY: str = os.getenv("SECRET_KEY", "").strip()

# --- Значения по умолчанию ----------------------------------------------------
DEFAULT_IMAP_PORT: int = _env_int("DEFAULT_IMAP_PORT", 993)
DEFAULT_INTERVAL: int = _env_int("DEFAULT_INTERVAL", 300)
DEFAULT_MESSAGE_LENGTH: int = _env_int("DEFAULT_MESSAGE_LENGTH", 500)

# --- Прочее -------------------------------------------------------------------
LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO").upper()
LOCAL_TZ_NAME: str = os.getenv("TZ", "Europe/Moscow").strip() or "UTC"
try:
    LOCAL_TZ = ZoneInfo(LOCAL_TZ_NAME)
except (ZoneInfoNotFoundError, ValueError):
    LOCAL_TZ = ZoneInfo("UTC")
