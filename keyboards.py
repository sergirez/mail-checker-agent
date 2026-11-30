"""Клавиатуры и тексты кнопок Telegram-бота."""
from __future__ import annotations

from typing import TYPE_CHECKING

from aiogram.types import InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

if TYPE_CHECKING:
    from db import Account

BTN_START = "🚀 Старт"
BTN_STOP = "⏸ Стоп"
BTN_CHECK = "📩 Проверить сейчас"
BTN_SETTINGS = "⚙️ Настройки"
BTN_STATUS = "📊 Статус"
BTN_CANCEL = "❌ Отмена"

MAX_FOLDER_BUTTONS = 40


def _short(value: str, limit: int = 32) -> str:
    value = (value or "").strip()
    return value if len(value) <= limit else value[: limit - 1] + "…"


def main_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_START), KeyboardButton(text=BTN_STOP)],
            [KeyboardButton(text=BTN_SETTINGS), KeyboardButton(text=BTN_STATUS)],
            [KeyboardButton(text=BTN_CHECK)],
        ],
        resize_keyboard=True,
    )


def wizard_kb(options: list[str] | None = None) -> ReplyKeyboardMarkup:
    keyboard: list[list[KeyboardButton]] = []
    if options:
        keyboard.append([KeyboardButton(text=option) for option in options])
    keyboard.append([KeyboardButton(text=BTN_CANCEL)])
    return ReplyKeyboardMarkup(keyboard=keyboard, resize_keyboard=True)


def cancel_kb() -> ReplyKeyboardMarkup:
    return wizard_kb()


def folder_kb(
    folders: list[str], prefix: str, current: str | None = None
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for index, folder in enumerate(folders[:MAX_FOLDER_BUTTONS]):
        mark = "✅ " if current is not None and folder == current else ""
        builder.button(
            text=f"{mark}{_short(folder, 46)}",
            callback_data=f"{prefix}:{index}",
        )
    builder.button(text="✏️ Ввести вручную", callback_data=f"{prefix}:manual")
    builder.adjust(2)
    return builder.as_markup()


def settings_kb(account: "Account") -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(
        text=f"🖥 Сервер: {_short(account.imap_server, 24)}",
        callback_data="edit:imap_server",
    )
    builder.button(text=f"🔌 Порт: {account.imap_port}", callback_data="edit:imap_port")
    builder.button(
        text=f"👤 Логин: {_short(account.imap_user, 24)}",
        callback_data="edit:imap_user",
    )
    builder.button(
        text=f"📁 Папка: {_short(account.folder, 24)}",
        callback_data="edit:folder",
    )
    builder.button(
        text=f"⏱ Интервал: {account.interval_seconds} с",
        callback_data="edit:interval_seconds",
    )
    builder.button(
        text=f"✂️ Длина: {account.message_length}",
        callback_data="edit:message_length",
    )
    builder.button(text="🔑 Пароль: ••••••", callback_data="edit:imap_password")
    builder.button(text="🎯 Фильтры", callback_data="open_filters")
    builder.button(text="📩 Проверить сейчас", callback_data="check_now")
    builder.button(text="🔄 Перенастроить", callback_data="restart_setup")
    builder.button(text="🗑 Удалить настройки", callback_data="delete_account")
    builder.adjust(2, 2, 2, 1, 1, 1, 1, 1)
    return builder.as_markup()


def filters_kb(account: "Account") -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    from filters import MODE_LABELS  # локальный импорт, чтобы не плодить циклы

    builder.button(
        text=f"👤 От: {_short(account.filter_from) or '—'}",
        callback_data="edit:filter_from",
    )
    builder.button(
        text=f"📝 Тема: {_short(account.filter_subject) or '—'}",
        callback_data="edit:filter_subject",
    )
    builder.button(
        text=f"📧 Email: {_short(account.filter_email) or '—'}",
        callback_data="edit:filter_email",
    )
    mode_label = MODE_LABELS.get(account.filter_mode, account.filter_mode)
    builder.button(text=f"🔎 Режим: {mode_label}", callback_data="toggle_filter_mode")
    builder.button(text="🧹 Сбросить фильтры", callback_data="reset_filters")
    builder.button(text="↩️ Назад", callback_data="back_settings")
    builder.adjust(1)
    return builder.as_markup()


def delete_confirm_kb() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="✅ Да, удалить", callback_data="confirm_delete")
    builder.button(text="↩️ Отмена", callback_data="cancel_delete")
    builder.adjust(2)
    return builder.as_markup()
