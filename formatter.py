"""Формирование HTML-сообщений для Telegram."""
from __future__ import annotations

import html
import re
import textwrap

from mail_parser import CalendarEvent, ParsedEmail

# Лимит Telegram — 4096 символов. Берём с запасом под префикс частей и разметку.
CHUNK_LIMIT = 3900
# Ширина строки для длинных текстов: так экранирование не раздувает одну строку.
WRAP_WIDTH = 200


def esc(value: object) -> str:
    return html.escape(str(value), quote=False)


def strip_html(text: str) -> str:
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    return html.unescape(text)


def normalize_text(text: str) -> str:
    if not text:
        return ""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines: list[str] = []
    previous_blank = True
    for raw_line in text.split("\n"):
        line = re.sub(r"[ \t\xa0]+", " ", raw_line).strip()
        if line:
            lines.append(line)
            previous_blank = False
        elif not previous_blank and lines:
            lines.append("")
            previous_blank = True
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines)


def truncate(text: str, limit: int) -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"


def _wrapped_escaped(text: str, limit: int) -> list[str]:
    """Ограничивает текст и разбивает его на короткие экранированные строки."""
    text = truncate(normalize_text(text), limit)
    if not text:
        return []
    result: list[str] = []
    for line in text.split("\n"):
        if not line:
            result.append("")
        else:
            result.extend(textwrap.wrap(line, width=WRAP_WIDTH) or [""])
    return [esc(line) for line in result]


def _format_date(value) -> str:
    if value is None:
        return "(дата не указана)"
    try:
        return value.strftime("%d.%m.%Y %H:%M")
    except (AttributeError, ValueError):
        return str(value)


def _event_lines(event: CalendarEvent, message_length: int) -> list[str]:
    lines = ["<b>📅 Событие</b>"]
    if event.method == "CANCEL":
        lines.append("⚠️ <b>Приглашение отменено</b>")
    elif event.method == "REPLY":
        lines.append("ℹ️ <b>Ответ на приглашение</b>")

    if event.summary:
        lines.append(f"<b>Что:</b> {esc(event.summary)}")
    if event.when:
        lines.append(f"<b>Когда:</b> {esc(event.when)}")
    if event.location:
        lines.append(f"<b>Где:</b> {esc(event.location)}")
    if event.organizer:
        lines.append(f"<b>Организатор:</b> {esc(event.organizer)}")
    if event.attendees:
        lines.append(f"<b>Участников:</b> {event.attendees}")
    if event.recurrence:
        lines.append(f"<b>Повтор:</b> {esc(event.recurrence)}")
    if event.status:
        lines.append(f"<b>Статус:</b> {esc(event.status)}")
    if event.url:
        url = html.escape(event.url, quote=True)
        lines.append(f'<b>Ссылка:</b> <a href="{url}">{esc(event.url)}</a>')
    if event.description:
        lines.append("<b>Описание:</b>")
        lines.extend(_wrapped_escaped(event.description, message_length))
    return lines


def _email_lines(parsed: ParsedEmail, message_length: int) -> list[str]:
    lines = [
        f"<b>Дата:</b> {esc(_format_date(parsed.date))}",
        f"<b>От:</b> {esc(parsed.sender)}",
        f"<b>Тема:</b> {esc(parsed.subject or '(без темы)')}",
    ]

    for event in parsed.events:
        lines.append("")
        lines.extend(_event_lines(event, message_length))

    if parsed.attachments:
        shown = parsed.attachments[:5]
        suffix = " …" if len(parsed.attachments) > len(shown) else ""
        lines.append("")
        lines.append(f"<b>📎 Вложения:</b> {esc(', '.join(shown))}{suffix}")

    body = normalize_text(parsed.body)
    if body and not body.lstrip().upper().startswith("BEGIN:VCALENDAR"):
        lines.append("")
        lines.append("<b>Текст письма:</b>")
        lines.extend(_wrapped_escaped(body, message_length))

    return lines


def chunk_lines(lines: list[str], limit: int = CHUNK_LIMIT) -> list[str]:
    chunks: list[str] = []
    current = ""
    for line in lines:
        candidate = line if not current else f"{current}\n{line}"
        if len(candidate) <= limit:
            current = candidate
            continue
        if current:
            chunks.append(current)
        while len(line) > limit:
            chunks.append(line[:limit])
            line = line[limit:]
        current = line
    if current:
        chunks.append(current)

    if len(chunks) > 1:
        total = len(chunks)
        chunks = [f"<i>часть {index}/{total}</i>\n{chunk}" for index, chunk in enumerate(chunks, 1)]
    return chunks


def build_digest(emails: list[ParsedEmail], message_length: int) -> list[str]:
    lines = [f"<b>📬 Новых писем: {len(emails)}</b>"]
    for index, parsed in enumerate(emails):
        lines.append("")
        if index:
            lines.append("────────────")
            lines.append("")
        lines.extend(_email_lines(parsed, message_length))
    return chunk_lines(lines)
