"""Разбор email: заголовки, текст письма, вложения и календарные события (.ics)."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, tzinfo
from email import message_from_bytes
from email.header import decode_header
from email.message import Message
from email.utils import parsedate_to_datetime

from bs4 import BeautifulSoup
from icalendar import Calendar

CALENDAR_CONTENT_TYPES = {"text/calendar", "application/ics"}

DAY_NAMES = {
    "MO": "пн",
    "TU": "вт",
    "WE": "ср",
    "TH": "чт",
    "FR": "пт",
    "SA": "сб",
    "SU": "вс",
}

STATUS_LABELS = {
    "CONFIRMED": "✅ подтверждено",
    "TENTATIVE": "❔ предварительно",
    "CANCELLED": "❌ отменено",
    "NEEDS-ACTION": "требует действия",
}


@dataclass(slots=True)
class CalendarEvent:
    summary: str = ""
    when: str = ""
    location: str = ""
    organizer: str = ""
    attendees: int = 0
    description: str = ""
    recurrence: str = ""
    status: str = ""
    url: str = ""
    method: str = ""


@dataclass(slots=True)
class ParsedEmail:
    date: datetime | None
    sender: str
    subject: str
    body: str = ""
    events: list[CalendarEvent] = field(default_factory=list)
    attachments: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# Заголовки и текст
# --------------------------------------------------------------------------- #
def decode_header_value(value: object) -> str:
    """Декодирует MIME-заголовок (RFC 2047), включая несколько encoded-word."""
    if value is None:
        return ""
    raw = str(value)
    if not raw:
        return ""
    parts: list[str] = []
    for chunk, charset in decode_header(raw):
        if isinstance(chunk, bytes):
            encoding = charset or "utf-8"
            try:
                parts.append(chunk.decode(encoding, errors="replace"))
            except LookupError:  # неизвестная кодировка
                parts.append(chunk.decode("utf-8", errors="replace"))
        else:
            parts.append(chunk)
    return "".join(parts).strip()


def html_to_text(markup: str) -> str:
    """Грубое преобразование HTML в читаемый текст."""
    if not markup:
        return ""
    soup = BeautifulSoup(markup, "html.parser")
    for tag in soup(["script", "style", "head"]):
        tag.decompose()
    text = soup.get_text("\n")
    lines = []
    previous_blank = True
    for raw_line in text.splitlines():
        line = re.sub(r"[ \t\xa0]+", " ", raw_line).strip()
        if line:
            lines.append(line)
            previous_blank = False
        elif not previous_blank and lines:
            lines.append("")
            previous_blank = True
    return "\n".join(lines).strip()


def _decode_part(part: Message) -> str:
    payload = part.get_payload(decode=True)
    if payload is None:
        raw = part.get_payload()
        return raw if isinstance(raw, str) else ""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except LookupError:
        return payload.decode("utf-8", errors="replace")


def _payload_bytes(part: Message) -> bytes | None:
    payload = part.get_payload(decode=True)
    if payload is not None:
        return payload
    raw = part.get_payload()
    if isinstance(raw, str):
        charset = part.get_content_charset() or "utf-8"
        try:
            return raw.encode(charset, errors="replace")
        except LookupError:
            return raw.encode("utf-8", errors="replace")
    return None


def _parse_date_header(value: object, tz: tzinfo) -> datetime | None:
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(str(value))
    except (TypeError, ValueError, IndexError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
    return parsed.astimezone(tz)


# --------------------------------------------------------------------------- #
# Календарь (.ics)
# --------------------------------------------------------------------------- #
def _text(value: object) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _format_organizer(value: object) -> str:
    if value is None:
        return ""
    try:
        params = getattr(value, "params", {})
        common_name = _text(params.get("CN"))
    except Exception:  # pragma: no cover - защита от странных .ics
        common_name = ""
    address = _text(value)
    if address.lower().startswith("mailto:"):
        address = address[7:]
    if common_name and address:
        return f"{common_name} <{address}>"
    return common_name or address


def _get_datetime(component, name: str):
    prop = component.get(name)
    if prop is None:
        return None
    try:
        value = prop.dt
    except Exception:  # pragma: no cover
        return None
    if isinstance(value, (datetime, date)):
        return value
    return None


def _get_duration(component):
    prop = component.get("DURATION")
    if prop is None:
        return None
    value = getattr(prop, "dt", None)
    return value if isinstance(value, timedelta) else None


def _format_datetime(value: datetime, tz: tzinfo) -> str:
    if value.tzinfo is not None:
        value = value.astimezone(tz)
    return value.strftime("%d.%m.%Y %H:%M")


def _build_when(component, tz: tzinfo) -> str:
    start = _get_datetime(component, "DTSTART")
    end = _get_datetime(component, "DTEND")
    if end is None and start is not None:
        duration = _get_duration(component)
        if duration is not None:
            try:
                end = start + duration
            except TypeError:
                end = None

    if start is None and end is None:
        return ""

    start_is_date = isinstance(start, date) and not isinstance(start, datetime)
    end_is_date = isinstance(end, date) and not isinstance(end, datetime)

    if start_is_date:
        result = start.strftime("%d.%m.%Y")
        if end_is_date and end > start:
            inclusive_end = end - timedelta(days=1)
            if inclusive_end > start:
                result += " — " + inclusive_end.strftime("%d.%m.%Y")
        return result + " (весь день)"

    if isinstance(start, datetime):
        result = _format_datetime(start, tz)
        if isinstance(end, datetime):
            end_text = _format_datetime(end, tz)
            if end_text != result:
                result += " — " + end_text
        return result
    return ""


def _plural(number: int, one: str, few: str, many: str) -> str:
    n10 = number % 10
    n100 = number % 100
    if n10 == 1 and n100 != 11:
        return one
    if 2 <= n10 <= 4 and not 12 <= n100 <= 14:
        return few
    return many


def humanize_rrule(raw: str) -> str:
    """Превращает RRULE в короткое описание на русском. При ошибке — исходная строка."""
    if not raw:
        return ""
    try:
        parts: dict[str, str] = {}
        for item in raw.split(";"):
            if "=" in item:
                key, value = item.split("=", 1)
                parts[key.upper()] = value
        freq = parts.get("FREQ", "").upper()
        interval_raw = parts.get("INTERVAL", "1")
        interval = int(interval_raw) if interval_raw.isdigit() else 1
        if interval < 1:
            interval = 1

        if freq == "DAILY":
            base = "ежедневно" if interval == 1 else (
                f"каждые {interval} {_plural(interval, 'день', 'дня', 'дней')}"
            )
        elif freq == "WEEKLY":
            base = "еженедельно" if interval == 1 else (
                f"каждые {interval} {_plural(interval, 'неделю', 'недели', 'недель')}"
            )
        elif freq == "MONTHLY":
            base = "ежемесячно" if interval == 1 else (
                f"каждые {interval} {_plural(interval, 'месяц', 'месяца', 'месяцев')}"
            )
        elif freq == "YEARLY":
            base = "ежегодно" if interval == 1 else (
                f"каждые {interval} {_plural(interval, 'год', 'года', 'лет')}"
            )
        elif freq == "HOURLY":
            base = "ежечасно" if interval == 1 else f"каждые {interval} ч"
        elif freq == "MINUTELY":
            base = f"каждые {interval} мин"
        else:
            return raw

        byday = parts.get("BYDAY", "").strip()
        if byday:
            days = [DAY_NAMES.get(token[-2:].upper(), token) for token in byday.split(",") if token]
            if days:
                base += " по " + ", ".join(days)

        until = parts.get("UNTIL", "").strip()
        match = re.match(r"^(\d{4})(\d{2})(\d{2})", until)
        if match:
            base += f" до {match.group(3)}.{match.group(2)}.{match.group(1)}"

        count = parts.get("COUNT", "").strip()
        if count.isdigit():
            base += f", всего {count} раз"
        return base
    except Exception:  # pragma: no cover - защита от нестандартных RRULE
        return raw


def _event_from_component(component, method: str, tz: tzinfo) -> CalendarEvent:
    description = _text(component.get("DESCRIPTION"))
    if "<" in description and ">" in description:
        description = html_to_text(description)

    recurrence = ""
    rrule = component.get("RRULE")
    if rrule is not None:
        try:
            recurrence = humanize_rrule(rrule.to_ical().decode("utf-8", "replace"))
        except Exception:  # pragma: no cover
            recurrence = str(rrule)

    attendees = component.get("ATTENDEE")
    if isinstance(attendees, list):
        attendees_count = len(attendees)
    else:
        attendees_count = 1 if attendees is not None else 0
    status = _text(component.get("STATUS")).upper()

    return CalendarEvent(
        summary=_text(component.get("SUMMARY")),
        when=_build_when(component, tz),
        location=_text(component.get("LOCATION")),
        organizer=_format_organizer(component.get("ORGANIZER")),
        attendees=attendees_count,
        description=description,
        recurrence=recurrence,
        status=STATUS_LABELS.get(status, status.lower()),
        url=_text(component.get("URL")),
        method=method,
    )


def parse_calendar(raw: bytes, tz: tzinfo) -> list[CalendarEvent]:
    """Извлекает до трёх основных VEVENT из одного .ics."""
    try:
        calendar = Calendar.from_ical(raw)
    except Exception:
        return []

    method = _text(calendar.get("METHOD")).upper()
    events: list[CalendarEvent] = []
    seen: set[str] = set()

    for component in calendar.walk("VEVENT"):
        uid = _text(component.get("UID"))
        if uid and uid in seen:
            continue
        if component.get("RECURRENCE-ID"):
            # Исключения повторяющихся событий не показываем отдельно.
            continue
        if uid:
            seen.add(uid)
        events.append(_event_from_component(component, method, tz))

    if not events:
        # Остались только переопределения повторяющегося события.
        for component in calendar.walk("VEVENT")[:3]:
            events.append(_event_from_component(component, method, tz))

    return events[:3]


# --------------------------------------------------------------------------- #
# Письмо целиком
# --------------------------------------------------------------------------- #
def _extract_content(msg: Message):
    plain_parts: list[str] = []
    html_parts: list[str] = []
    calendar_payloads: list[bytes] = []
    attachments: list[str] = []

    for part in msg.walk():
        content_type = part.get_content_type()
        filename = decode_header_value(part.get_filename())
        is_calendar = content_type in CALENDAR_CONTENT_TYPES or (
            filename.lower().endswith(".ics")
        )
        if is_calendar:
            payload = _payload_bytes(part)
            if payload:
                calendar_payloads.append(payload)
            continue

        if filename and part.get_content_disposition() == "attachment":
            if filename not in attachments:
                attachments.append(filename)
            continue

        if part.get_content_maintype() != "text":
            continue
        if part.get_content_disposition() == "attachment":
            continue

        if content_type == "text/plain":
            text = _decode_part(part)
            if text.strip():
                plain_parts.append(text)
        elif content_type == "text/html":
            text = _decode_part(part)
            if text.strip():
                html_parts.append(text)

    body = "\n\n".join(part.strip() for part in plain_parts).strip()
    if not body and html_parts:
        body = html_to_text("\n".join(html_parts))
    return body, calendar_payloads, attachments


def parse_email(raw: bytes, tz: tzinfo) -> ParsedEmail:
    msg = message_from_bytes(raw)
    body, calendar_payloads, attachments = _extract_content(msg)

    events: list[CalendarEvent] = []
    seen: set[tuple[str, str, str]] = set()
    for payload in calendar_payloads:
        for event in parse_calendar(payload, tz):
            key = (event.summary, event.when, event.description)
            if key in seen:
                continue
            seen.add(key)
            events.append(event)

    return ParsedEmail(
        date=_parse_date_header(msg.get("Date"), tz),
        sender=decode_header_value(msg.get("From")) or "(отправитель не указан)",
        subject=decode_header_value(msg.get("Subject")),
        body=body,
        events=events,
        attachments=attachments,
    )
