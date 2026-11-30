"""Тесты разбора писем, фильтров, форматирования и хранилища."""
from __future__ import annotations

import base64
import tempfile
import unittest
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo

from db import Database
from filters import matches_filters
from formatter import build_digest, chunk_lines
from handlers import parse_server
from mail_client import (
    _parse_list_line,
    imap_utf7_decode,
    imap_utf7_encode,
    normalize_folder_name,
)
from mail_parser import (
    ParsedEmail,
    decode_header_value,
    humanize_rrule,
    parse_email,
)

UTC = ZoneInfo("UTC")

ICS = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//test//EN
METHOD:REQUEST
BEGIN:VEVENT
UID:event-1@example.com
SUMMARY:Встреча по проекту
DTSTART:20261201T100000Z
DTEND:20261201T110000Z
LOCATION:Онлайн
ORGANIZER;CN=Иван Петров:mailto:ivan@example.com
ATTENDEE;CN=Мария:mailto:maria@example.com
ATTENDEE;CN=Пётр:mailto:petr@example.com
DESCRIPTION:Обсуждение сроков и бюджета
STATUS:CONFIRMED
RRULE:FREQ=WEEKLY;BYDAY=MO,WE
END:VEVENT
END:VCALENDAR
"""

ICS_ALL_DAY = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:all-day@example.com
SUMMARY:Отпуск
DTSTART;VALUE=DATE:20261201
DTEND;VALUE=DATE:20261203
END:VEVENT
END:VCALENDAR
"""


def build_message(ics: str, *, inline: bool) -> bytes:
    msg = EmailMessage()
    msg["From"] = "Иван Петров <ivan@example.com>"
    msg["To"] = "user@example.com"
    msg["Subject"] = "Приглашение на встречу"
    msg["Date"] = "Tue, 01 Dec 2026 10:00:00 +0300"
    msg.set_content("Текст письма")
    if inline:
        msg.add_alternative(ics, subtype="calendar")
    else:
        msg.add_attachment(
            ics.encode("utf-8"),
            maintype="application",
            subtype="ics",
            filename="event.ics",
        )
    return msg.as_bytes()


class HeaderTests(unittest.TestCase):
    def test_multiple_encoded_words(self):
        first = base64.b64encode("Привет ".encode("utf-8")).decode()
        second = base64.b64encode("мир".encode("utf-8")).decode()
        value = f"=?utf-8?b?{first}?= =?utf-8?b?{second}?="
        self.assertEqual(decode_header_value(value), "Привет мир")

    def test_empty_header(self):
        self.assertEqual(decode_header_value(None), "")


class Utf7Tests(unittest.TestCase):
    def test_known_russian_folder(self):
        self.assertEqual(imap_utf7_encode("INBOX/Личное"), "INBOX/&BBsEOARHBD0EPgQ1-")

    def test_round_trip(self):
        for name in ["INBOX", "INBOX/Личное", "R&D", "Проекты/2026"]:
            self.assertEqual(imap_utf7_decode(imap_utf7_encode(name)), name)

    def test_normalize_encoded_input(self):
        self.assertEqual(
            normalize_folder_name("INBOX/&BBsEOARHBD0EPgQ1-"), "INBOX/Личное"
        )


class FolderListTests(unittest.TestCase):
    def test_plain_folder(self):
        self.assertEqual(_parse_list_line(b'(\\HasNoChildren) "/" "INBOX"'), "INBOX")

    def test_russian_folder(self):
        line = b'(\\HasChildren) "/" "INBOX/&BBsEOARHBD0EPgQ1-"'
        self.assertEqual(_parse_list_line(line), "INBOX/Личное")

    def test_noselect_skipped(self):
        line = b'(\\Noselect \\HasChildren) "/" "[Gmail]"'
        self.assertIsNone(_parse_list_line(line))


class CalendarTests(unittest.TestCase):
    def test_inline_calendar(self):
        parsed = parse_email(build_message(ICS, inline=True), UTC)
        self.assertEqual(len(parsed.events), 1)
        event = parsed.events[0]
        self.assertEqual(event.summary, "Встреча по проекту")
        self.assertEqual(event.when, "01.12.2026 10:00 — 01.12.2026 11:00")
        self.assertEqual(event.location, "Онлайн")
        self.assertEqual(event.organizer, "Иван Петров <ivan@example.com>")
        self.assertEqual(event.attendees, 2)
        self.assertEqual(event.recurrence, "еженедельно по пн, ср")
        self.assertEqual(event.status, "✅ подтверждено")
        self.assertEqual(event.method, "REQUEST")
        self.assertIn("Обсуждение", event.description)

    def test_ics_attachment(self):
        parsed = parse_email(build_message(ICS, inline=False), UTC)
        self.assertEqual(len(parsed.events), 1)
        self.assertEqual(parsed.events[0].summary, "Встреча по проекту")
        # .ics не дублируется в списке обычных вложений
        self.assertNotIn("event.ics", parsed.attachments)
        self.assertIn("Текст письма", parsed.body)

    def test_all_day_event(self):
        payload = ICS_ALL_DAY.replace("BEGIN:VCALENDAR\nVERSION:2.0", "BEGIN:VCALENDAR\nVERSION:2.0\nMETHOD:PUBLISH")
        parsed = parse_email(build_message(payload, inline=True), UTC)
        self.assertEqual(parsed.events[0].when, "01.12.2026 — 02.12.2026 (весь день)")

    def test_rrule_humanization(self):
        self.assertEqual(
            humanize_rrule("FREQ=WEEKLY;BYDAY=MO,WE;COUNT=10"),
            "еженедельно по пн, ср, всего 10 раз",
        )
        self.assertEqual(humanize_rrule("FREQ=DAILY"), "ежедневно")
        self.assertEqual(humanize_rrule("FREQ=MONTHLY;INTERVAL=2"), "каждые 2 месяца")
        self.assertEqual(humanize_rrule("НЕ-RRULE"), "НЕ-RRULE")


class FilterTests(unittest.TestCase):
    def setUp(self):
        self.email = ParsedEmail(
            date=datetime(2026, 11, 30, tzinfo=timezone.utc),
            sender="Иван Петров <ivan@example.com>",
            subject="Счёт за ноябрь",
            body="",
        )

    def test_no_filters_matches_all(self):
        self.assertTrue(matches_filters(self.email))

    def test_partial_from(self):
        self.assertTrue(matches_filters(self.email, filter_from="иван"))

    def test_partial_email(self):
        self.assertTrue(matches_filters(self.email, filter_email="ivan@"))

    def test_exact_email(self):
        self.assertTrue(
            matches_filters(self.email, filter_email="IVAN@EXAMPLE.COM", mode="exact")
        )
        self.assertFalse(
            matches_filters(self.email, filter_email="ivan@", mode="exact")
        )

    def test_multiple_values_any(self):
        self.assertTrue(
            matches_filters(self.email, filter_subject="договор, счёт")
        )
        self.assertFalse(
            matches_filters(self.email, filter_subject="договор, акт")
        )

    def test_fields_combined_with_and(self):
        self.assertTrue(
            matches_filters(self.email, filter_from="Петров", filter_subject="счёт")
        )
        self.assertFalse(
            matches_filters(self.email, filter_from="Петров", filter_subject="акт")
        )


class FormatterTests(unittest.TestCase):
    def test_html_is_escaped(self):
        parsed = ParsedEmail(
            date=None,
            sender="<b>bad</b>",
            subject="A & B",
            body="<script>alert(1)</script> & <b>жирный</b>",
        )
        chunks = build_digest([parsed], 500)
        text = "\n".join(chunks)
        self.assertIn("&lt;b&gt;bad&lt;/b&gt;", text)
        self.assertIn("A &amp; B", text)
        self.assertIn("&lt;script&gt;", text)
        self.assertNotIn("<script>", text)

    def test_long_message_is_chunked(self):
        parsed = ParsedEmail(
            date=None,
            sender="sender@example.com",
            subject="Длинное письмо",
            body="слово " * 5000,
        )
        chunks = build_digest([parsed], 4000)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 4096)
            self.assertIn("часть", chunk)

    def test_body_truncated_to_setting(self):
        parsed = ParsedEmail(
            date=None,
            sender="sender@example.com",
            subject="Тест",
            body="абвгд " * 500,
        )
        chunks = build_digest([parsed], 100)
        self.assertIn("…", "\n".join(chunks))

    def test_event_is_rendered(self):
        parsed = parse_email(build_message(ICS, inline=True), UTC)
        text = "\n".join(build_digest([parsed], 500))
        self.assertIn("📅 Событие", text)
        self.assertIn("Встреча по проекту", text)
        self.assertIn("01.12.2026 10:00", text)

    def test_chunk_lines_hard_split(self):
        chunks = chunk_lines(["x" * 9000])
        self.assertEqual(len(chunks), 3)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 4096)
        content = "".join(chunk.split("\n", 1)[1] for chunk in chunks)
        self.assertEqual(content, "x" * 9000)


class ParseServerTests(unittest.TestCase):
    def test_plain_host(self):
        self.assertEqual(parse_server("imap.yandex.ru"), ("imap.yandex.ru", None))

    def test_host_with_port(self):
        self.assertEqual(parse_server("imap.yandex.ru:993"), ("imap.yandex.ru", 993))

    def test_scheme_and_trailing_slash(self):
        self.assertEqual(parse_server("imaps://IMAP.Example.com/"), ("imap.example.com", None))

    def test_bad_port(self):
        self.assertEqual(parse_server("imap.example.com:abc"), ("", None))
        self.assertEqual(parse_server("imap.example.com:70000"), ("", None))

    def test_spaces_rejected(self):
        self.assertEqual(parse_server("imap example.com"), ("", None))


class DatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.sqlite3")
        await self.db.connect()

    async def asyncTearDown(self):
        await self.db.close()
        self.tmp.cleanup()

    async def _create(self, **overrides):
        params = dict(
            chat_id=1,
            imap_server="imap.example.com",
            imap_port=993,
            imap_user="user@example.com",
            imap_password="encrypted",
            folder="INBOX",
            interval_seconds=300,
            message_length=500,
            enabled=True,
        )
        params.update(overrides)
        return await self.db.upsert_account(**params)

    async def test_upsert_and_filters_preserved(self):
        account = await self._create()
        self.assertEqual(account.filter_mode, "contains")
        await self.db.update_field(1, "filter_from", "boss")
        await self.db.save_runtime(1, 42, 777)

        account = await self._create(interval_seconds=600)
        self.assertEqual(account.filter_from, "boss")
        self.assertEqual(account.last_uid, 42)
        self.assertEqual(account.uidvalidity, 777)
        self.assertEqual(account.interval_seconds, 600)

    async def test_identity_change_resets_tracking(self):
        await self._create()
        await self.db.save_runtime(1, 42, 777)
        await self.db.update_field(1, "folder", "INBOX/Личное")
        account = await self.db.get_account(1)
        self.assertIsNone(account.last_uid)
        self.assertIsNone(account.uidvalidity)

    async def test_invalid_field_rejected(self):
        await self._create()
        with self.assertRaises(ValueError):
            await self.db.update_field(1, "enabled; DROP TABLE accounts", 1)

    async def test_delete(self):
        await self._create()
        await self.db.delete_account(1)
        self.assertIsNone(await self.db.get_account(1))


if __name__ == "__main__":
    unittest.main()
