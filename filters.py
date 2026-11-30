"""Фильтрация писем по отправителю, теме и email.

Правила:
* пустой фильтр = условие не применяется;
* несколько значений в одном фильтре разделяются запятой/точкой с запятой —
  достаточно совпадения с любым из них;
* разные заполненные поля должны совпасть все (логическое И);
* режим ``contains`` — частичное совпадение (без учёта регистра),
  ``exact`` — полное совпадение строки.
"""
from __future__ import annotations

import re
from email.utils import parseaddr

from mail_parser import ParsedEmail

MATCH_MODES = ("contains", "exact")
MODE_LABELS = {"contains": "частичное", "exact": "полное"}


def split_patterns(value: str) -> list[str]:
    return [part.strip() for part in re.split(r"[,;]", value or "") if part.strip()]


def _match(haystack: str, needle: str, mode: str) -> bool:
    haystack = (haystack or "").strip().casefold()
    needle = needle.strip().casefold()
    if mode == "exact":
        return haystack == needle
    return needle in haystack


def _any_match(haystack: str, patterns: str, mode: str) -> bool:
    return any(_match(haystack, pattern, mode) for pattern in split_patterns(patterns))


def matches_filters(
    email: ParsedEmail,
    *,
    filter_from: str = "",
    filter_subject: str = "",
    filter_email: str = "",
    mode: str = "contains",
) -> bool:
    if mode not in MATCH_MODES:
        mode = "contains"

    conditions: list[bool] = []
    if filter_from.strip():
        conditions.append(_any_match(email.sender, filter_from, mode))
    if filter_subject.strip():
        conditions.append(_any_match(email.subject, filter_subject, mode))
    if filter_email.strip():
        address = parseaddr(email.sender)[1]
        conditions.append(_any_match(address, filter_email, mode))

    return all(conditions) if conditions else True


def describe_filters(
    filter_from: str, filter_subject: str, filter_email: str, mode: str
) -> str:
    parts = []
    if filter_from.strip():
        parts.append(f"от: {filter_from}")
    if filter_subject.strip():
        parts.append(f"тема: {filter_subject}")
    if filter_email.strip():
        parts.append(f"email: {filter_email}")
    if not parts:
        return "выключены — приходят все письма"
    return f"{MODE_LABELS.get(mode, mode)} совпадение — " + "; ".join(parts)
