"""Telegram-обработчики: настройка, папки, фильтры, управление мониторингом."""
from __future__ import annotations

import asyncio
import html
import logging
import re
from contextlib import suppress

from aiogram import BaseMiddleware, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message, ReplyKeyboardRemove

import config
from crypto import SecretBox, SecretError
from db import Account, Database
from filters import MODE_LABELS, describe_filters
from keyboards import (
    BTN_CANCEL,
    BTN_CHECK,
    BTN_SETTINGS,
    BTN_START,
    BTN_STATUS,
    BTN_STOP,
    cancel_kb,
    delete_confirm_kb,
    filters_kb,
    folder_kb,
    main_kb,
    settings_kb,
    wizard_kb,
)
from mail_client import (
    MailError,
    list_folders,
    normalize_folder_name,
    prepare_folders,
    test_connection,
)
from scheduler import CheckResult, MailScheduler

logger = logging.getLogger(__name__)
router = Router()

MIN_INTERVAL, MAX_INTERVAL = 30, 86400
MIN_LENGTH, MAX_LENGTH = 100, 4000
MAX_FILTER_LENGTH = 200

INTERVAL_OPTIONS = ["300 (по умолчанию)", "60", "600", "900"]
LENGTH_OPTIONS = ["500 (по умолчанию)", "300", "1000", "2000"]

CONNECTION_FIELDS = {"imap_server", "imap_port", "imap_user", "imap_password"}
FILTER_FIELDS = {"filter_from", "filter_subject", "filter_email"}


class Setup(StatesGroup):
    server = State()
    login = State()
    password = State()
    interval = State()
    length = State()


class PickFolder(StatesGroup):
    pick = State()


class EditValue(StatesGroup):
    value = State()


# --------------------------------------------------------------------------- #
# Тексты
# --------------------------------------------------------------------------- #
WELCOME = (
    "👋 <b>Почтовый бот</b>\n\n"
    "Я слежу за выбранной папкой почтового ящика и присылаю уведомления "
    "о новых письмах. Если письмо содержит приглашение .ics, покажу событие: "
    "что, когда, где, организатора и повтор.\n\n"
    "Сейчас настроим подключение. Понадобятся адрес IMAP-сервера, логин "
    "и пароль приложения."
)

SERVER_PROMPT = (
    "🖥 <b>Шаг 1/5.</b> Введите адрес IMAP-сервера.\n\n"
    "Примеры: <code>imap.yandex.ru</code>, <code>imap.gmail.com</code>, "
    "<code>imap.mail.ru</code>.\n"
    "Можно сразу указать порт: <code>imap.example.com:993</code>."
)

LOGIN_PROMPT = (
    "👤 <b>Шаг 2/5.</b> Введите логин — обычно это полный адрес почты."
)

PASSWORD_PROMPT = (
    "🔑 <b>Шаг 3/5.</b> Введите пароль.\n\n"
    "Для Gmail, Яндекс и Mail.ru нужен «пароль приложения», а не обычный пароль "
    "от аккаунта.\nСообщение с паролем я удалю из чата."
)

FOLDER_PROMPT = (
    "📁 Выберите папку для отслеживания.\n\n"
    "По умолчанию — «Входящие» (INBOX). Если нужной папки нет в списке, "
    "отправьте её название сообщением, например <code>INBOX/Личное</code>."
)

INTERVAL_PROMPT = (
    "⏱ <b>Шаг 4/5.</b> Как часто проверять почту (в секундах)?\n\n"
    f"По умолчанию — {config.DEFAULT_INTERVAL}. Минимум — {MIN_INTERVAL}."
)

LENGTH_PROMPT = (
    "✂️ <b>Шаг 5/5.</b> Сколько символов текста письма показывать?\n\n"
    f"По умолчанию — {config.DEFAULT_MESSAGE_LENGTH} "
    f"(от {MIN_LENGTH} до {MAX_LENGTH})."
)

HELP_TEXT = (
    "ℹ️ <b>Как пользоваться</b>\n\n"
    f"{BTN_START} — настроить бота или возобновить мониторинг\n"
    f"{BTN_STOP} — остановить проверки\n"
    f"{BTN_SETTINGS} — сервер, логин, пароль, папка, интервал, длина текста, фильтры\n"
    f"{BTN_CHECK} — внеочередная проверка\n"
    f"{BTN_STATUS} — состояние мониторинга\n"
    "/setup — перенастроить подключение с нуля\n\n"
    "Приглашения .ics (вложением или частью письма) разбираются автоматически: "
    "бот показывает событие, время, место, организатора, повтор и описание.\n\n"
    "Фильтры позволяют получать уведомления только о письмах с нужным "
    "отправителем, темой и/или email. Несколько значений — через запятую, "
    "совпадение — частичное или полное."
)

EDIT_PROMPTS = {
    "imap_server": (
        "🖥 Введите новый адрес IMAP-сервера (можно с портом: imap.yandex.ru:993)."
    ),
    "imap_port": "🔌 Введите порт (обычно 993).",
    "imap_user": "👤 Введите логин (обычно полный адрес почты).",
    "imap_password": (
        "🔑 Введите новый пароль приложения. Сообщение с паролем я удалю из чата."
    ),
    "interval_seconds": (
        f"⏱ Введите интервал проверки в секундах ({MIN_INTERVAL}–{MAX_INTERVAL})."
    ),
    "message_length": (
        f"✂️ Введите длину текста письма в символах ({MIN_LENGTH}–{MAX_LENGTH})."
    ),
    "filter_from": (
        "👤 Введите фильтр по отправителю (имя или адрес). Несколько значений — "
        "через запятую. «-» — очистить фильтр."
    ),
    "filter_subject": (
        "📝 Введите фильтр по теме письма. Несколько значений — через запятую. "
        "«-» — очистить фильтр."
    ),
    "filter_email": (
        "📧 Введите фильтр по email отправителя. Несколько значений — через запятую. "
        "«-» — очистить фильтр."
    ),
}


# --------------------------------------------------------------------------- #
# Утилиты
# --------------------------------------------------------------------------- #
def esc(value: object) -> str:
    return html.escape(str(value), quote=False)


def _text(message: Message) -> str:
    return (message.text or "").strip()


def _parse_int(raw: str, minimum: int, maximum: int) -> int | None:
    match = re.search(r"\d+", raw or "")
    if not match:
        return None
    value = int(match.group())
    return value if minimum <= value <= maximum else None


def parse_server(raw: str) -> tuple[str, int | None]:
    value = (raw or "").strip()
    value = re.sub(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", "", value)
    value = value.split("/", 1)[0].rstrip("/")
    if not value:
        return "", None
    host, port = value, None
    if value.count(":") == 1:
        host_part, _, port_part = value.partition(":")
        if not port_part.isdigit():
            return "", None
        parsed_port = int(port_part)
        if not 1 <= parsed_port <= 65535:
            return "", None
        host, port = host_part.strip(), parsed_port
    if not host or any(char.isspace() for char in host):
        return "", None
    return host.lower(), port


def _clean_folder(raw: str) -> str:
    value = normalize_folder_name(raw)
    if not value or len(value) > 255:
        raise ValueError("Название папки пустое или слишком длинное.")
    return value


def _folder_by_choice(folders: list[str], choice: str) -> str | None:
    if not choice.isdigit():
        return None
    index = int(choice)
    if 0 <= index < len(folders):
        return folders[index]
    return None


def _settings_text(account: Account) -> str:
    state_label = "🟢 запущен" if account.enabled else "🔴 остановлен"
    return (
        "⚙️ <b>Настройки</b>\n\n"
        f"Мониторинг: {state_label}\n"
        f"🖥 Сервер: <code>{esc(account.imap_server)}:{account.imap_port}</code>\n"
        f"👤 Логин: <code>{esc(account.imap_user)}</code>\n"
        f"🔑 Пароль: <code>••••••••</code>\n"
        f"📁 Папка: <code>{esc(account.folder)}</code>\n"
        f"⏱ Интервал: <b>{account.interval_seconds}</b> сек\n"
        f"✂️ Длина текста: <b>{account.message_length}</b> символов\n"
        f"🎯 Фильтры: {esc(describe_filters(account.filter_from, account.filter_subject, account.filter_email, account.filter_mode))}\n\n"
        "Нажмите на поле, чтобы изменить его."
    )


def _filters_text(account: Account) -> str:
    mode_label = MODE_LABELS.get(account.filter_mode, account.filter_mode)
    return (
        "🎯 <b>Фильтры</b>\n\n"
        "Приходят только письма, подходящие под <b>все</b> заполненные условия. "
        "Пустое условие не применяется.\n\n"
        f"👤 Отправитель: {esc(account.filter_from) or '—'}\n"
        f"📝 Тема: {esc(account.filter_subject) or '—'}\n"
        f"📧 Email: {esc(account.filter_email) or '—'}\n"
        f"🔎 Режим: <b>{esc(mode_label)}</b> совпадение\n\n"
        "Несколько значений в одном поле — через запятую: подойдёт любое из них."
    )


def _status_text(account: Account, scheduler: MailScheduler) -> str:
    runtime = scheduler.runtime_state(account.chat_id)
    if account.enabled:
        state_label = "🟢 работает" if scheduler.is_running(account.chat_id) else "🟠 включён, но задача остановлена"
    else:
        state_label = "🔴 остановлен"

    last_check = runtime.last_check.strftime("%d.%m.%Y %H:%M:%S") if runtime.last_check else "—"
    next_check = runtime.next_check.strftime("%d.%m.%Y %H:%M:%S") if runtime.next_check else "—"
    lines = [
        "📊 <b>Статус</b>",
        "",
        f"Мониторинг: {state_label}",
        f"🖥 Сервер: <code>{esc(account.imap_server)}:{account.imap_port}</code>",
        f"👤 Логин: <code>{esc(account.imap_user)}</code>",
        f"📁 Папка: <code>{esc(account.folder)}</code>",
        f"⏱ Интервал: <b>{account.interval_seconds}</b> сек",
        f"Последняя проверка: {last_check}",
        f"Следующая проверка: {next_check}",
        f"Отправлено писем за сессию: {runtime.sent_messages}",
    ]
    if runtime.last_error:
        lines.append(f"⚠️ Последняя ошибка: {esc(runtime.last_error)}")
    return "\n".join(lines)


def _check_result_text(result: CheckResult) -> str:
    if result.busy:
        return "⏳ Проверка уже выполняется. Подождите."
    if not result.ok:
        return f"⚠️ Не удалось проверить почту:\n{esc(result.error or 'неизвестная ошибка')}"
    parts: list[str] = []
    if result.messages:
        parts.append(f"📬 Отправлено новых писем: {result.messages}.")
    elif result.initial:
        parts.append("Непрочитанных писем в папке нет.")
    else:
        parts.append("Новых писем нет.")
    if result.skipped:
        parts.append(f"Отфильтровано по правилам: {result.skipped}.")
    if result.reset:
        parts.append("Папка была переиндексирована сервером — старые письма не отправлялись.")
    return "\n".join(parts)


def _setup_summary(account: Account) -> str:
    return (
        "✅ <b>Настройки сохранены, мониторинг запущен.</b>\n\n"
        f"🖥 Сервер: <code>{esc(account.imap_server)}:{account.imap_port}</code>\n"
        f"👤 Логин: <code>{esc(account.imap_user)}</code>\n"
        f"📁 Папка: <code>{esc(account.folder)}</code>\n"
        f"⏱ Интервал: <b>{account.interval_seconds}</b> сек\n"
        f"✂️ Длина текста: <b>{account.message_length}</b> символов\n"
        f"🎯 Фильтры: {esc(describe_filters(account.filter_from, account.filter_subject, account.filter_email, account.filter_mode))}\n\n"
        "Первая проверка выполнится сразу. Параметры можно изменить в «⚙️ Настройки»."
    )


# --------------------------------------------------------------------------- #
# Доступ
# --------------------------------------------------------------------------- #
class AccessMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = data.get("event_from_user")
        if user is None:
            return await handler(event, data)

        chat_type = None
        if isinstance(event, Message):
            chat_type = event.chat.type
        elif isinstance(event, CallbackQuery) and event.message is not None:
            chat_type = event.message.chat.type

        if chat_type is not None and chat_type != "private":
            with suppress(TelegramAPIError):
                if isinstance(event, Message):
                    await event.answer("Бот работает только в личных сообщениях.")
                else:
                    await event.answer("Бот работает только в личных сообщениях.", show_alert=True)
            return

        if config.ALLOWED_USERS and user.id not in config.ALLOWED_USERS:
            logger.warning("Отказ в доступе пользователю %s", user.id)
            with suppress(TelegramAPIError):
                if isinstance(event, Message):
                    await event.answer("⛔ Доступ запрещён.")
                else:
                    await event.answer("⛔ Доступ запрещён.", show_alert=True)
            return

        return await handler(event, data)


# --------------------------------------------------------------------------- #
# Общие действия
# --------------------------------------------------------------------------- #
async def _begin_wizard(message: Message, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(Setup.server)
    await message.answer(SERVER_PROMPT, reply_markup=wizard_kb())


async def _activate(
    message: Message,
    db: Database,
    scheduler: MailScheduler,
    secrets: SecretBox,
    account: Account,
) -> None:
    wait = await message.answer("🔌 Проверяю подключение…", reply_markup=ReplyKeyboardRemove())
    try:
        password = secrets.decrypt(account.imap_password)
        await asyncio.to_thread(
            test_connection,
            account.imap_server,
            account.imap_port,
            account.imap_user,
            password,
            account.folder,
        )
    except (MailError, SecretError) as exc:
        await wait.edit_text(f"❌ {esc(exc)}")
        await message.answer(
            "Мониторинг не запущен. Исправьте настройки и попробуйте снова.",
            reply_markup=main_kb(),
        )
        return

    await db.set_enabled(account.chat_id, True)
    await scheduler.start_for(account.chat_id)
    await wait.edit_text(
        f"🟢 Мониторинг запущен. Проверка каждые {account.interval_seconds} сек."
    )
    await message.answer("Первая проверка выполнится сразу.", reply_markup=main_kb())


async def _start_or_setup(
    message: Message,
    state: FSMContext,
    db: Database,
    scheduler: MailScheduler,
    secrets: SecretBox,
) -> None:
    await state.clear()
    account = await db.get_account(message.chat.id)
    if account is None:
        await message.answer(WELCOME)
        await _begin_wizard(message, state)
        return
    if account.enabled:
        if not scheduler.is_running(account.chat_id):
            await scheduler.start_for(account.chat_id)
        await message.answer(
            "🟢 Мониторинг уже запущен. Нажмите «⏸ Стоп», чтобы остановить.",
            reply_markup=main_kb(),
        )
        return
    await _activate(message, db, scheduler, secrets, account)


async def _show_settings(message: Message, state: FSMContext, db: Database) -> None:
    await state.clear()
    account = await db.get_account(message.chat.id)
    if account is None:
        await message.answer(
            "Настройки ещё не заданы. Нажмите «🚀 Старт» или отправьте /start.",
            reply_markup=main_kb(),
        )
        return
    await message.answer(_settings_text(account), reply_markup=settings_kb(account))


async def _manual_check(
    message: Message, db: Database, scheduler: MailScheduler, chat_id: int
) -> None:
    account = await db.get_account(chat_id)
    if account is None:
        await message.answer(
            "Сначала настройте бота: отправьте /start.", reply_markup=main_kb()
        )
        return
    wait = await message.answer("📩 Проверяю почту…")
    result = await scheduler.check_account(chat_id)
    with suppress(TelegramAPIError):
        await wait.delete()
    await message.answer(_check_result_text(result), reply_markup=main_kb())


async def _show_folder_picker(
    message: Message,
    state: FSMContext,
    secrets: SecretBox,
    account: Account,
    purpose: str,
) -> None:
    wait = await message.answer("📂 Получаю список папок…")
    try:
        password = secrets.decrypt(account.imap_password)
        folders = await asyncio.to_thread(
            list_folders,
            account.imap_server,
            account.imap_port,
            account.imap_user,
            password,
        )
    except (MailError, SecretError) as exc:
        await wait.edit_text(f"❌ {esc(exc)}")
        return

    folders = prepare_folders(folders)
    await state.set_state(PickFolder.pick)
    await state.update_data(folders=folders, purpose=purpose)
    await wait.edit_text(
        FOLDER_PROMPT,
        reply_markup=folder_kb(
            folders, "sf", current=account.folder if purpose == "settings" else None
        ),
    )
    await message.answer(
        "Папку можно выбрать кнопкой выше или отправить название сообщением.",
        reply_markup=cancel_kb(),
    )


async def _apply_folder_settings(
    message: Message,
    state: FSMContext,
    db: Database,
    scheduler: MailScheduler,
    secrets: SecretBox,
    account: Account,
    folder: str,
) -> None:
    wait = await message.answer("🔌 Проверяю папку…")
    try:
        password = secrets.decrypt(account.imap_password)
        await asyncio.to_thread(
            test_connection,
            account.imap_server,
            account.imap_port,
            account.imap_user,
            password,
            folder,
        )
    except (MailError, SecretError) as exc:
        await wait.edit_text(
            f"❌ {esc(exc)}\n\nПапка не изменена. Выберите другую или введите название ещё раз."
        )
        return

    await db.update_field(account.chat_id, "folder", folder)
    if account.enabled:
        await scheduler.restart(account.chat_id)
    await state.clear()
    updated = await db.get_account(account.chat_id)
    await wait.edit_text(f"✅ Папка изменена: {esc(folder)}")
    if updated is not None:
        await message.answer(_settings_text(updated), reply_markup=settings_kb(updated))


# --------------------------------------------------------------------------- #
# Команды и главное меню
# --------------------------------------------------------------------------- #
@router.message(CommandStart())
async def cmd_start(
    message: Message,
    state: FSMContext,
    db: Database,
    scheduler: MailScheduler,
    secrets: SecretBox,
) -> None:
    await _start_or_setup(message, state, db, scheduler, secrets)


@router.message(Command("setup"))
async def cmd_setup(message: Message, state: FSMContext) -> None:
    await message.answer(WELCOME)
    await _begin_wizard(message, state)


@router.message(F.text == BTN_START, StateFilter(None))
async def btn_start(
    message: Message,
    state: FSMContext,
    db: Database,
    scheduler: MailScheduler,
    secrets: SecretBox,
) -> None:
    await _start_or_setup(message, state, db, scheduler, secrets)


@router.message(Command("cancel"))
@router.message(F.text == BTN_CANCEL)
async def cancel_any(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Действие отменено.", reply_markup=main_kb())


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(HELP_TEXT, reply_markup=main_kb())


@router.message(Command("settings"))
async def cmd_settings(message: Message, state: FSMContext, db: Database) -> None:
    await _show_settings(message, state, db)


@router.message(F.text == BTN_SETTINGS, StateFilter(None))
async def btn_settings(message: Message, state: FSMContext, db: Database) -> None:
    await _show_settings(message, state, db)


@router.message(Command("status"))
async def cmd_status(
    message: Message, state: FSMContext, db: Database, scheduler: MailScheduler
) -> None:
    await state.clear()
    account = await db.get_account(message.chat.id)
    if account is None:
        await message.answer("Настройки ещё не заданы. Отправьте /start.", reply_markup=main_kb())
        return
    await message.answer(_status_text(account, scheduler), reply_markup=main_kb())


@router.message(F.text == BTN_STATUS, StateFilter(None))
async def btn_status(
    message: Message, state: FSMContext, db: Database, scheduler: MailScheduler
) -> None:
    await cmd_status(message, state, db, scheduler)


@router.message(F.text == BTN_STOP, StateFilter(None))
async def btn_stop(
    message: Message, state: FSMContext, db: Database, scheduler: MailScheduler
) -> None:
    await state.clear()
    account = await db.get_account(message.chat.id)
    if account is None:
        await message.answer("Настройки ещё не заданы. Отправьте /start.", reply_markup=main_kb())
        return
    await db.set_enabled(account.chat_id, False)
    await scheduler.stop_for(account.chat_id)
    await message.answer(
        "🔴 Мониторинг остановлен. Возобновить — кнопкой «🚀 Старт».",
        reply_markup=main_kb(),
    )


@router.message(F.text == BTN_CHECK, StateFilter(None))
async def btn_check(message: Message, state: FSMContext, db: Database, scheduler: MailScheduler) -> None:
    await state.clear()
    await _manual_check(message, db, scheduler, message.chat.id)


# --------------------------------------------------------------------------- #
# Мастер настройки
# --------------------------------------------------------------------------- #
@router.message(Setup.server)
async def setup_server(message: Message, state: FSMContext) -> None:
    host, port = parse_server(_text(message))
    if not host:
        await message.answer(
            "Не похоже на адрес сервера. Пример: <code>imap.yandex.ru</code> "
            "или <code>imap.yandex.ru:993</code>.",
            reply_markup=wizard_kb(),
        )
        return
    await state.update_data(server=host, port=port or config.DEFAULT_IMAP_PORT)
    await state.set_state(Setup.login)
    await message.answer(LOGIN_PROMPT, reply_markup=wizard_kb())


@router.message(Setup.login)
async def setup_login(message: Message, state: FSMContext) -> None:
    login = _text(message)
    if not login or any(char.isspace() for char in login) or len(login) > 254:
        await message.answer(
            "Логин должен быть без пробелов. Пример: <code>user@example.com</code>.",
            reply_markup=wizard_kb(),
        )
        return
    await state.update_data(login=login)
    await state.set_state(Setup.password)
    await message.answer(PASSWORD_PROMPT, reply_markup=wizard_kb())


@router.message(Setup.password)
async def setup_password(message: Message, state: FSMContext) -> None:
    password = message.text or ""
    if not password.strip():
        await message.answer("Пароль пустой. Отправьте пароль.", reply_markup=wizard_kb())
        return

    with suppress(TelegramAPIError):
        await message.delete()

    data = await state.get_data()
    server, port, login = data.get("server"), data.get("port"), data.get("login")
    if not server or not port or not login:
        await state.clear()
        await message.answer(
            "Сессия настройки устарела. Отправьте /start.", reply_markup=main_kb()
        )
        return

    wait = await message.answer(
        "🔌 Проверяю доступ и получаю список папок…", reply_markup=ReplyKeyboardRemove()
    )
    try:
        folders = await asyncio.to_thread(list_folders, server, port, login, password)
    except MailError as exc:
        await wait.delete()
        await message.answer(
            f"❌ {esc(exc)}\n\nПроверьте данные и отправьте пароль ещё раз.",
            reply_markup=wizard_kb(),
        )
        return

    folders = prepare_folders(folders)
    await state.update_data(password=password, folders=folders, purpose="setup")
    await state.set_state(PickFolder.pick)
    await wait.delete()
    await message.answer(FOLDER_PROMPT, reply_markup=folder_kb(folders, "wf"))
    await message.answer(
        "Папку можно выбрать кнопкой выше или отправить название сообщением.",
        reply_markup=wizard_kb(),
    )


@router.message(Setup.interval)
async def setup_interval(message: Message, state: FSMContext) -> None:
    value = _parse_int(_text(message), MIN_INTERVAL, MAX_INTERVAL)
    if value is None:
        await message.answer(
            f"Введите целое число секунд от {MIN_INTERVAL} до {MAX_INTERVAL}.",
            reply_markup=wizard_kb(INTERVAL_OPTIONS),
        )
        return
    await state.update_data(interval=value)
    await state.set_state(Setup.length)
    await message.answer(LENGTH_PROMPT, reply_markup=wizard_kb(LENGTH_OPTIONS))


@router.message(Setup.length)
async def setup_length(
    message: Message,
    state: FSMContext,
    db: Database,
    scheduler: MailScheduler,
    secrets: SecretBox,
) -> None:
    value = _parse_int(_text(message), MIN_LENGTH, MAX_LENGTH)
    if value is None:
        await message.answer(
            f"Введите целое число от {MIN_LENGTH} до {MAX_LENGTH}.",
            reply_markup=wizard_kb(LENGTH_OPTIONS),
        )
        return

    data = await state.get_data()
    required = ("server", "port", "login", "password", "folder", "interval")
    if any(key not in data for key in required):
        await state.clear()
        await message.answer(
            "Сессия настройки устарела. Отправьте /start.", reply_markup=main_kb()
        )
        return

    wait = await message.answer("🔌 Проверяю подключение…", reply_markup=ReplyKeyboardRemove())
    try:
        await asyncio.to_thread(
            test_connection,
            data["server"],
            data["port"],
            data["login"],
            data["password"],
            data["folder"],
        )
    except MailError as exc:
        await state.clear()
        await wait.delete()
        await message.answer(
            f"❌ {esc(exc)}\n\nНастройки не сохранены. Отправьте /start, чтобы начать заново.",
            reply_markup=main_kb(),
        )
        return

    account = await db.upsert_account(
        chat_id=message.chat.id,
        imap_server=data["server"],
        imap_port=data["port"],
        imap_user=data["login"],
        imap_password=secrets.encrypt(data["password"]),
        folder=data["folder"],
        interval_seconds=data["interval"],
        message_length=value,
        enabled=True,
    )
    await state.clear()
    await scheduler.start_for(account.chat_id)
    await wait.delete()
    await message.answer(_setup_summary(account), reply_markup=main_kb())


# --------------------------------------------------------------------------- #
# Выбор папки (мастер и настройки)
# --------------------------------------------------------------------------- #
@router.callback_query(PickFolder.pick, F.data.startswith("wf:"))
async def wizard_pick_folder(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None:
        await callback.answer("Сообщение недоступно.", show_alert=True)
        return
    data = await state.get_data()
    folders = data.get("folders") or []
    choice = (callback.data or "").split(":", 1)[1]

    if choice == "manual":
        await callback.answer()
        await callback.message.answer(
            "Введите название папки сообщением, например <code>INBOX/Личное</code>.",
            reply_markup=wizard_kb(),
        )
        return

    folder = _folder_by_choice(folders, choice)
    if folder is None:
        await callback.answer("Список устарел, выберите ещё раз.", show_alert=True)
        return
    await callback.answer(f"Папка: {folder}")
    with suppress(TelegramAPIError):
        await callback.message.edit_reply_markup(reply_markup=None)
    await state.update_data(folder=folder)
    await state.set_state(Setup.interval)
    await callback.message.answer(INTERVAL_PROMPT, reply_markup=wizard_kb(INTERVAL_OPTIONS))


@router.callback_query(PickFolder.pick, F.data.startswith("sf:"))
async def settings_pick_folder(
    callback: CallbackQuery,
    state: FSMContext,
    db: Database,
    scheduler: MailScheduler,
    secrets: SecretBox,
) -> None:
    if callback.message is None:
        await callback.answer("Сообщение недоступно.", show_alert=True)
        return
    account = await db.get_account(callback.from_user.id)
    if account is None:
        await callback.answer("Настройки не найдены.", show_alert=True)
        return
    data = await state.get_data()
    folders = data.get("folders") or []
    choice = (callback.data or "").split(":", 1)[1]

    if choice == "manual":
        await callback.answer()
        await callback.message.answer(
            "Введите название папки сообщением, например <code>INBOX/Личное</code>.",
            reply_markup=cancel_kb(),
        )
        return

    folder = _folder_by_choice(folders, choice)
    if folder is None:
        await callback.answer("Список устарел, выберите ещё раз.", show_alert=True)
        return
    await callback.answer(f"Папка: {folder}")
    with suppress(TelegramAPIError):
        await callback.message.edit_reply_markup(reply_markup=None)
    await _apply_folder_settings(
        callback.message, state, db, scheduler, secrets, account, folder
    )


@router.message(PickFolder.pick)
async def manual_folder(
    message: Message,
    state: FSMContext,
    db: Database,
    scheduler: MailScheduler,
    secrets: SecretBox,
) -> None:
    raw = _text(message)
    if not raw:
        await message.answer("Отправьте название папки текстом.", reply_markup=wizard_kb())
        return
    try:
        folder = _clean_folder(raw)
    except ValueError as exc:
        await message.answer(f"⚠️ {esc(exc)}", reply_markup=wizard_kb())
        return

    data = await state.get_data()
    if data.get("purpose") == "settings":
        account = await db.get_account(message.chat.id)
        if account is None:
            await state.clear()
            await message.answer("Настройки не найдены. Отправьте /start.", reply_markup=main_kb())
            return
        await _apply_folder_settings(message, state, db, scheduler, secrets, account, folder)
        return

    server, port = data.get("server"), data.get("port")
    login, password = data.get("login"), data.get("password")
    if not all([server, port, login, password]):
        await state.clear()
        await message.answer(
            "Сессия настройки устарела. Отправьте /start.", reply_markup=main_kb()
        )
        return

    wait = await message.answer("🔌 Проверяю папку…", reply_markup=ReplyKeyboardRemove())
    try:
        await asyncio.to_thread(test_connection, server, port, login, password, folder)
    except MailError as exc:
        await wait.delete()
        await message.answer(
            f"❌ {esc(exc)}\n\nВведите другое название папки.",
            reply_markup=wizard_kb(),
        )
        return

    await wait.delete()
    await state.update_data(folder=folder)
    await state.set_state(Setup.interval)
    await message.answer(INTERVAL_PROMPT, reply_markup=wizard_kb(INTERVAL_OPTIONS))


# --------------------------------------------------------------------------- #
# Изменение полей настроек
# --------------------------------------------------------------------------- #
@router.callback_query(F.data.startswith("edit:"))
async def on_edit(
    callback: CallbackQuery,
    state: FSMContext,
    db: Database,
    secrets: SecretBox,
) -> None:
    if callback.message is None:
        await callback.answer("Сообщение недоступно.", show_alert=True)
        return
    field = (callback.data or "").split(":", 1)[1]
    account = await db.get_account(callback.from_user.id)
    if account is None:
        await callback.answer("Сначала настройте бота: /start", show_alert=True)
        return

    if field == "folder":
        await callback.answer()
        with suppress(TelegramAPIError):
            await callback.message.edit_reply_markup(reply_markup=None)
        await _show_folder_picker(callback.message, state, secrets, account, "settings")
        return

    if field not in EDIT_PROMPTS:
        await callback.answer("Неизвестное поле.", show_alert=True)
        return

    await state.set_state(EditValue.value)
    await state.update_data(field=field)
    with suppress(TelegramAPIError):
        await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer(EDIT_PROMPTS[field], reply_markup=cancel_kb())
    await callback.answer()


@router.message(EditValue.value)
async def edit_value(
    message: Message,
    state: FSMContext,
    db: Database,
    scheduler: MailScheduler,
    secrets: SecretBox,
) -> None:
    data = await state.get_data()
    field = data.get("field")
    account = await db.get_account(message.chat.id)
    if not field or account is None:
        await state.clear()
        await message.answer(
            "Сессия редактирования устарела. Откройте «⚙️ Настройки».",
            reply_markup=main_kb(),
        )
        return

    text = _text(message)

    if field in FILTER_FIELDS:
        if len(text) > MAX_FILTER_LENGTH:
            await message.answer(
                f"Фильтр слишком длинный (максимум {MAX_FILTER_LENGTH} символов).",
                reply_markup=cancel_kb(),
            )
            return
        value = "" if text in {"-", "—", "–"} else text
        await db.update_field(account.chat_id, field, value)
        await state.clear()
        updated = await db.get_account(account.chat_id)
        await message.answer("✅ Фильтр сохранён.", reply_markup=main_kb())
        if updated is not None:
            await message.answer(_filters_text(updated), reply_markup=filters_kb(updated))
        return

    updates: dict[str, object] = {}
    if field == "imap_server":
        host, port = parse_server(text)
        if not host:
            await message.answer(
                "Не похоже на адрес сервера. Пример: <code>imap.yandex.ru:993</code>.",
                reply_markup=cancel_kb(),
            )
            return
        updates["imap_server"] = host
        if port:
            updates["imap_port"] = port
    elif field == "imap_port":
        value = _parse_int(text, 1, 65535)
        if value is None:
            await message.answer("Порт должен быть числом от 1 до 65535.", reply_markup=cancel_kb())
            return
        updates["imap_port"] = value
    elif field == "imap_user":
        if not text or any(char.isspace() for char in text) or len(text) > 254:
            await message.answer(
                "Логин должен быть без пробелов. Пример: <code>user@example.com</code>.",
                reply_markup=cancel_kb(),
            )
            return
        updates["imap_user"] = text
    elif field == "imap_password":
        if not text:
            await message.answer("Пароль пустой. Отправьте пароль.", reply_markup=cancel_kb())
            return
        updates["imap_password"] = text
    elif field == "interval_seconds":
        value = _parse_int(text, MIN_INTERVAL, MAX_INTERVAL)
        if value is None:
            await message.answer(
                f"Введите число от {MIN_INTERVAL} до {MAX_INTERVAL} секунд.",
                reply_markup=cancel_kb(),
            )
            return
        updates["interval_seconds"] = value
    elif field == "message_length":
        value = _parse_int(text, MIN_LENGTH, MAX_LENGTH)
        if value is None:
            await message.answer(
                f"Введите число от {MIN_LENGTH} до {MAX_LENGTH}.",
                reply_markup=cancel_kb(),
            )
            return
        updates["message_length"] = value
    else:
        await state.clear()
        await message.answer("Неизвестное поле.", reply_markup=main_kb())
        return

    if CONNECTION_FIELDS.intersection(updates):
        try:
            current_password = secrets.decrypt(account.imap_password)
        except SecretError as exc:
            await message.answer(f"❌ {esc(exc)}", reply_markup=cancel_kb())
            return
        prospective = {
            "imap_server": account.imap_server,
            "imap_port": account.imap_port,
            "imap_user": account.imap_user,
            "imap_password": current_password,
            "folder": account.folder,
        }
        prospective.update(updates)

        wait = await message.answer("🔌 Проверяю подключение…", reply_markup=ReplyKeyboardRemove())
        try:
            await asyncio.to_thread(
                test_connection,
                prospective["imap_server"],
                prospective["imap_port"],
                prospective["imap_user"],
                prospective["imap_password"],
                prospective["folder"],
            )
        except MailError as exc:
            await wait.delete()
            await message.answer(
                f"❌ {esc(exc)}\n\nНовое значение не сохранено. "
                + EDIT_PROMPTS.get(field, ""),
                reply_markup=cancel_kb(),
            )
            return
        await wait.delete()

    for key, value in updates.items():
        stored = secrets.encrypt(str(value)) if key == "imap_password" else value
        await db.update_field(account.chat_id, key, stored)

    if field == "imap_password":
        with suppress(TelegramAPIError):
            await message.delete()

    await state.clear()
    updated = await db.get_account(account.chat_id)
    if updated is None:
        await message.answer("Настройки не найдены.", reply_markup=main_kb())
        return
    if updated.enabled:
        await scheduler.restart(updated.chat_id)
    await message.answer("✅ Сохранено.", reply_markup=main_kb())
    await message.answer(_settings_text(updated), reply_markup=settings_kb(updated))


# --------------------------------------------------------------------------- #
# Фильтры и сервисные кнопки
# --------------------------------------------------------------------------- #
@router.callback_query(F.data == "open_filters")
async def open_filters(callback: CallbackQuery, db: Database) -> None:
    if callback.message is None:
        await callback.answer("Сообщение недоступно.", show_alert=True)
        return
    account = await db.get_account(callback.from_user.id)
    if account is None:
        await callback.answer("Настройки не найдены.", show_alert=True)
        return
    with suppress(TelegramAPIError):
        await callback.message.edit_text(_filters_text(account), reply_markup=filters_kb(account))
    await callback.answer()


@router.callback_query(F.data == "toggle_filter_mode")
async def toggle_filter_mode(callback: CallbackQuery, db: Database) -> None:
    if callback.message is None:
        await callback.answer("Сообщение недоступно.", show_alert=True)
        return
    account = await db.get_account(callback.from_user.id)
    if account is None:
        await callback.answer("Настройки не найдены.", show_alert=True)
        return
    new_mode = "exact" if account.filter_mode == "contains" else "contains"
    await db.update_field(account.chat_id, "filter_mode", new_mode)
    updated = await db.get_account(account.chat_id)
    if updated is not None:
        with suppress(TelegramAPIError):
            await callback.message.edit_text(_filters_text(updated), reply_markup=filters_kb(updated))
    await callback.answer(f"Режим: {MODE_LABELS[new_mode]}")


@router.callback_query(F.data == "reset_filters")
async def reset_filters(callback: CallbackQuery, db: Database) -> None:
    if callback.message is None:
        await callback.answer("Сообщение недоступно.", show_alert=True)
        return
    account = await db.get_account(callback.from_user.id)
    if account is None:
        await callback.answer("Настройки не найдены.", show_alert=True)
        return
    for field in FILTER_FIELDS:
        await db.update_field(account.chat_id, field, "")
    updated = await db.get_account(account.chat_id)
    if updated is not None:
        with suppress(TelegramAPIError):
            await callback.message.edit_text(_filters_text(updated), reply_markup=filters_kb(updated))
    await callback.answer("Фильтры сброшены")


@router.callback_query(F.data == "back_settings")
async def back_settings(callback: CallbackQuery, db: Database) -> None:
    if callback.message is None:
        await callback.answer("Сообщение недоступно.", show_alert=True)
        return
    account = await db.get_account(callback.from_user.id)
    if account is None:
        await callback.answer("Настройки не найдены.", show_alert=True)
        return
    with suppress(TelegramAPIError):
        await callback.message.edit_text(_settings_text(account), reply_markup=settings_kb(account))
    await callback.answer()


@router.callback_query(F.data == "check_now")
async def check_now_callback(callback: CallbackQuery, db: Database, scheduler: MailScheduler) -> None:
    if callback.message is None:
        await callback.answer("Сообщение недоступно.", show_alert=True)
        return
    await callback.answer()
    await _manual_check(callback.message, db, scheduler, callback.from_user.id)


@router.callback_query(F.data == "delete_account")
async def delete_account_prompt(callback: CallbackQuery, db: Database) -> None:
    if callback.message is None:
        await callback.answer("Сообщение недоступно.", show_alert=True)
        return
    account = await db.get_account(callback.from_user.id)
    if account is None:
        await callback.answer("Настройки не найдены.", show_alert=True)
        return
    with suppress(TelegramAPIError):
        await callback.message.edit_text(
            "🗑 Удалить настройки и остановить мониторинг?\n\n"
            f"Сервер: <code>{esc(account.imap_server)}</code>, "
            f"логин: <code>{esc(account.imap_user)}</code>.",
            reply_markup=delete_confirm_kb(),
        )
    await callback.answer()


@router.callback_query(F.data == "cancel_delete")
async def cancel_delete(callback: CallbackQuery, db: Database) -> None:
    if callback.message is None:
        await callback.answer("Сообщение недоступно.", show_alert=True)
        return
    account = await db.get_account(callback.from_user.id)
    if account is not None:
        with suppress(TelegramAPIError):
            await callback.message.edit_text(_settings_text(account), reply_markup=settings_kb(account))
    await callback.answer()


@router.callback_query(F.data == "confirm_delete")
async def confirm_delete(
    callback: CallbackQuery, state: FSMContext, db: Database, scheduler: MailScheduler
) -> None:
    if callback.message is None:
        await callback.answer("Сообщение недоступно.", show_alert=True)
        return
    chat_id = callback.from_user.id
    await state.clear()
    await db.set_enabled(chat_id, False)
    await scheduler.stop_for(chat_id)
    await db.delete_account(chat_id)
    scheduler.clear_runtime(chat_id)
    with suppress(TelegramAPIError):
        await callback.message.edit_text("🗑 Настройки удалены.")
    await callback.message.answer(
        "Настройки удалены. Отправьте /start, чтобы настроить бота заново.",
        reply_markup=main_kb(),
    )
    await callback.answer()


@router.callback_query(F.data == "restart_setup")
async def restart_setup(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None:
        await callback.answer("Сообщение недоступно.", show_alert=True)
        return
    await callback.answer()
    with suppress(TelegramAPIError):
        await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer(WELCOME)
    await _begin_wizard(callback.message, state)


@router.callback_query()
async def fallback_callback(callback: CallbackQuery) -> None:
    await callback.answer(
        "Кнопка устарела. Откройте «⚙️ Настройки» заново.",
        show_alert=True,
    )
