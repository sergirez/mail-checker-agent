"""Работа с IMAP: подключение, список папок, выборка новых писем."""
from __future__ import annotations

import base64
import imaplib
import logging
import re
import socket
import ssl
from dataclasses import dataclass, field
from datetime import tzinfo

from mail_parser import ParsedEmail, parse_email

logger = logging.getLogger(__name__)

CONNECT_TIMEOUT = 30
MAX_MESSAGES_PER_CHECK = 50
MAX_FOLDERS = 300


class MailError(RuntimeError):
    """Ошибка, текст которой можно показать пользователю."""


@dataclass(slots=True)
class FetchResult:
    messages: list[ParsedEmail] = field(default_factory=list)
    last_uid: int = 0
    uidvalidity: int = 0
    reset: bool = False
    initial: bool = False


# --------------------------------------------------------------------------- #
# IMAP modified UTF-7 (RFC 3501, 5.1.3) — для папок с русскими буквами
# --------------------------------------------------------------------------- #
def imap_utf7_encode(value: str) -> str:
    out: list[str] = []
    buffer: list[str] = []

    def flush() -> None:
        if not buffer:
            return
        encoded = base64.b64encode("".join(buffer).encode("utf-16-be")).decode("ascii")
        encoded = encoded.rstrip("=").replace("/", ",")
        out.append("&" + encoded + "-")
        buffer.clear()

    for char in value:
        code = ord(char)
        if 0x20 <= code <= 0x7E:
            flush()
            out.append("&-" if char == "&" else char)
        else:
            buffer.append(char)
    flush()
    return "".join(out)


def imap_utf7_decode(value: str) -> str:
    out: list[str] = []
    index = 0
    while index < len(value):
        char = value[index]
        if char != "&":
            out.append(char)
            index += 1
            continue
        end = value.find("-", index + 1)
        if end == -1:
            out.append("&")
            break
        token = value[index + 1:end]
        if not token:
            out.append("&")
        else:
            try:
                padded = token.replace(",", "/")
                padded += "=" * (-len(padded) % 4)
                out.append(base64.b64decode(padded).decode("utf-16-be", errors="replace"))
            except Exception:
                out.append(value[index:end + 1])
        index = end + 1
    return "".join(out)


def normalize_folder_name(name: str) -> str:
    """Приводит имя папки к человекочитаемому виду.

    Если пользователь вставил уже закодированное modified UTF-7 имя
    (например, ``INBOX/&BBsEOARHBD0EPgQ1-``), декодируем его.
    """
    name = (name or "").strip().strip('"')
    if re.search(r"&[A-Za-z0-9+,]+-", name):
        decoded = imap_utf7_decode(name)
        if decoded != name and any(ord(char) > 127 for char in decoded):
            return decoded
    return name


def _quote_mailbox(name: str) -> str:
    return '"' + imap_utf7_encode(normalize_folder_name(name)).replace("\\", "\\\\").replace('"', '\\"') + '"'


# --------------------------------------------------------------------------- #
# Подключение
# --------------------------------------------------------------------------- #
def _short(exc: BaseException) -> str:
    text = re.sub(r"\s+", " ", str(exc)).strip()
    return text[:200] or exc.__class__.__name__


def _logout(imap: imaplib.IMAP4_SSL) -> None:
    try:
        imap.logout()
    except Exception:  # соединение могло уже закрыться
        pass


def _connect(host: str, port: int, login: str, password: str) -> imaplib.IMAP4_SSL:
    try:
        imap = imaplib.IMAP4_SSL(host=host, port=port, timeout=CONNECT_TIMEOUT)
    except ssl.SSLError as exc:
        raise MailError(f"Ошибка SSL при подключении к {host}:{port}: {_short(exc)}") from exc
    except socket.gaierror as exc:
        raise MailError(f"Сервер «{host}» не найден. Проверьте адрес.") from exc
    except (OSError, imaplib.IMAP4.error) as exc:
        raise MailError(f"Не удалось подключиться к {host}:{port}: {_short(exc)}") from exc

    try:
        imap.login(login, password)
    except (imaplib.IMAP4.error, OSError, ssl.SSLError) as exc:
        _logout(imap)
        raise MailError(
            "Не удалось войти в почтовый ящик. Проверьте логин и пароль "
            f"(для Gmail/Яндекс/Mail.ru нужен пароль приложения). Ответ сервера: {_short(exc)}"
        ) from exc
    return imap


def _list_folder_names(imap: imaplib.IMAP4_SSL) -> list[str]:
    try:
        status, data = imap.list()
    except imaplib.IMAP4.error as exc:
        raise MailError(f"Не удалось получить список папок: {_short(exc)}") from exc
    if status != "OK" or not data:
        return []

    folders: list[str] = []
    for line in data:
        parsed = _parse_list_line(line)
        if parsed:
            folders.append(parsed)
    return prepare_folders(folders)


_LIST_LINE_RE = re.compile(r'^\((?P<flags>[^)]*)\)\s+(?:"(?:[^"\\]|\\.)*"|NIL)\s+(?P<name>.+)$')


def _parse_list_line(line: object) -> str | None:
    if isinstance(line, bytes):
        text = line.decode("utf-8", "replace")
    else:
        text = str(line)
    match = _LIST_LINE_RE.match(text.strip())
    if not match:
        return None
    if "\\noselect" in match.group("flags").lower():
        return None
    name = match.group("name").strip()
    if name.startswith('"') and name.endswith('"') and len(name) >= 2:
        name = name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    if not name:
        return None
    return imap_utf7_decode(name)


def prepare_folders(folders: list[str]) -> list[str]:
    """Уникальные папки, INBOX первым, остальные по алфавиту."""
    unique = sorted({folder for folder in folders if folder}, key=lambda value: (value.upper() != "INBOX", value.casefold()))
    if not any(folder.upper() == "INBOX" for folder in unique):
        unique.insert(0, "INBOX")
    return unique[:MAX_FOLDERS]


def list_folders(host: str, port: int, login: str, password: str) -> list[str]:
    imap = _connect(host, port, login, password)
    try:
        return _list_folder_names(imap)
    finally:
        _logout(imap)


def _select_folder(imap: imaplib.IMAP4_SSL, folder: str) -> None:
    try:
        status, _ = imap.select(_quote_mailbox(folder), readonly=True)
    except imaplib.IMAP4.error as exc:
        raise MailError(f"Не удалось открыть папку «{folder}»: {_short(exc)}") from exc
    if status != "OK":
        hint = ""
        try:
            available = _list_folder_names(imap)
            if available:
                hint = " Доступные папки: " + ", ".join(available[:15]) + "."
        except MailError:
            pass
        raise MailError(f"Папка «{folder}» не найдена или недоступна.{hint}")


def test_connection(host: str, port: int, login: str, password: str, folder: str) -> None:
    """Проверяет подключение и доступ к выбранной папке. Бросает MailError."""
    imap = _connect(host, port, login, password)
    try:
        _select_folder(imap, folder)
    finally:
        _logout(imap)


def _read_status(imap: imaplib.IMAP4_SSL, folder: str) -> tuple[int, int]:
    try:
        status, data = imap.status(_quote_mailbox(folder), "(UIDVALIDITY UIDNEXT)")
    except imaplib.IMAP4.error as exc:
        raise MailError(f"Не удалось прочитать состояние папки «{folder}»: {_short(exc)}") from exc
    if status != "OK" or not data or not data[0]:
        raise MailError(f"Сервер не сообщил UIDVALIDITY/UIDNEXT для папки «{folder}».")

    text = data[0].decode("ascii", "replace") if isinstance(data[0], bytes) else str(data[0])
    uidvalidity_match = re.search(r"UIDVALIDITY (\d+)", text)
    uidnext_match = re.search(r"UIDNEXT (\d+)", text)
    if not uidvalidity_match or not uidnext_match:
        raise MailError(f"Сервер вернул неожиданный ответ для папки «{folder}»: {text[:120]}")
    return int(uidvalidity_match.group(1)), int(uidnext_match.group(1))


def _search_uids(imap: imaplib.IMAP4_SSL, criteria: str) -> list[int]:
    try:
        status, data = imap.uid("search", None, criteria)
    except imaplib.IMAP4.error as exc:
        raise MailError(f"Не удалось получить список писем: {_short(exc)}") from exc
    if status != "OK" or not data or not data[0]:
        return []
    result: list[int] = []
    for token in data[0].split():
        try:
            result.append(int(token))
        except ValueError:
            continue
    return sorted(set(result))


def _fetch_raw(imap: imaplib.IMAP4_SSL, uid: int) -> bytes | None:
    try:
        status, data = imap.uid("fetch", str(uid), "(BODY.PEEK[])")
    except imaplib.IMAP4.error as exc:
        logger.warning("Не удалось прочитать письмо UID %s: %s", uid, exc)
        return None
    if status != "OK" or not data:
        return None
    for item in data:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], bytes):
            return item[1]
    return None


def _fetch_and_parse(imap: imaplib.IMAP4_SSL, uids: list[int], tz: tzinfo) -> list[ParsedEmail]:
    messages: list[ParsedEmail] = []
    for uid in uids:
        raw = _fetch_raw(imap, uid)
        if raw is None:
            continue
        try:
            messages.append(parse_email(raw, tz))
        except Exception:  # pragma: no cover - одно битое письмо не должно ронять проверку
            logger.exception("Не удалось разобрать письмо UID %s", uid)
    return messages


def fetch_new_mail(
    host: str,
    port: int,
    login: str,
    password: str,
    folder: str,
    last_uid: int | None,
    stored_uidvalidity: int | None,
    tz: tzinfo,
) -> FetchResult:
    """Возвращает новые письма и новую точку отсчёта UID.

    * ``last_uid is None`` — первый запуск: отдаём текущие непрочитанные (UNSEEN);
    * смена UIDVALIDITY — папка переиндексирована, старые письма не трогаем;
    * иначе — все письма с UID больше сохранённого.
    """
    imap = _connect(host, port, login, password)
    try:
        _select_folder(imap, folder)
        uidvalidity, uidnext = _read_status(imap, folder)

        if stored_uidvalidity is not None and uidvalidity != stored_uidvalidity:
            logger.info("UIDVALIDITY изменился для папки «%s»: %s -> %s", folder, stored_uidvalidity, uidvalidity)
            return FetchResult(messages=[], last_uid=max(uidnext - 1, 0), uidvalidity=uidvalidity, reset=True)

        if last_uid is None:
            unseen = _search_uids(imap, "UNSEEN")
            uids = unseen[:MAX_MESSAGES_PER_CHECK]
            messages = _fetch_and_parse(imap, uids, tz)
            if len(unseen) > MAX_MESSAGES_PER_CHECK:
                # Не всё влезло в одну проверку: остаток заберём по UID.
                new_last = max(uids)
            else:
                # Иначе ставим точку отсчёта на конец папки, чтобы не
                # разослать уже прочитанные письма со старшими UID.
                new_last = max(uidnext - 1, 0)
            return FetchResult(messages=messages, last_uid=new_last, uidvalidity=uidvalidity, initial=True)

        uids = [uid for uid in _search_uids(imap, f"UID {last_uid + 1}:*") if uid > last_uid]
        uids = uids[:MAX_MESSAGES_PER_CHECK]
        messages = _fetch_and_parse(imap, uids, tz)
        new_last = max(uids + [last_uid]) if uids else last_uid
        return FetchResult(messages=messages, last_uid=new_last, uidvalidity=uidvalidity)
    finally:
        _logout(imap)
