"""Dates, reservations and loans: the bookkeeping behind scheduling and reminders.

The model never does date math. It passes the words the person used ("friday", "next tuesday",
"dec 4") and parse_day turns them into a date relative to today.
"""
from __future__ import annotations

import re
from datetime import date, timedelta

from .db import now

WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]


def parse_day(text, today: date) -> date | None:
    """'2026-12-04', 'today', 'tomorrow', 'friday', 'fri', 'next friday', 'dec 4', 'december 4th', '12/4'."""
    if text is None:
        return None
    t = str(text).strip().lower().replace(",", " ")
    t = re.sub(r"^(on|by|until|till|til|through|thru)\s+", "", t).strip()
    if not t or t in {"none", "null"}:
        return None
    try:
        return date.fromisoformat(t[:10])
    except ValueError:
        pass
    if t in {"today", "tonight", "now"}:
        return today
    if t == "tomorrow":
        return today + timedelta(days=1)
    if t in {"day after tomorrow"}:
        return today + timedelta(days=2)
    if t in {"next week"}:
        return today + timedelta(days=7 - today.weekday())  # next Monday
    m = re.fullmatch(r"(next|this)?\s*([a-z]+)", t)
    if m:
        word = m.group(2)
        for i, name in enumerate(WEEKDAYS):
            if word == name or (len(word) >= 3 and name.startswith(word)):
                ahead = (i - today.weekday()) % 7
                if m.group(1) == "next" and ahead == 0:
                    ahead = 7
                return today + timedelta(days=ahead)
    m = re.fullmatch(r"([a-z]+)\.?\s+(\d{1,2})(st|nd|rd|th)?", t) or re.fullmatch(r"(\d{1,2})(st|nd|rd|th)?\s+([a-z]+)", t)
    if m:
        g = m.groups()
        mon, day = (g[0], g[1]) if g[0].isalpha() else (g[2], g[0])
        if mon[:3] in MONTHS:
            return _roll(today, MONTHS.index(mon[:3]) + 1, int(day))
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})", t)
    if m:
        return _roll(today, int(m.group(1)), int(m.group(2)))
    return None


def _roll(today: date, month: int, day: int) -> date | None:
    """Month/day with no year: the next one on or after today."""
    try:
        d = date(today.year, month, day)
        return d if d >= today else date(today.year + 1, month, day)
    except ValueError:
        return None


def fmt_day(d: date, today: date | None = None) -> str:
    label = d.strftime("%a %b ") + str(d.day)
    if today and d == today:
        return "today (" + label + ")"
    if today and d == today + timedelta(days=1):
        return "tomorrow (" + label + ")"
    return label


def default_due(today: date) -> date:
    """No return date given: due back the next day (Friday check-outs are due Monday)."""
    return today + timedelta(days=3 if today.weekday() == 4 else 2 if today.weekday() == 5 else 1)


def overlaps(res: list[dict], start: date, end: date, person: str | None = None) -> dict | None:
    """First reservation overlapping [start, end] that belongs to someone other than person."""
    for r in res:
        try:
            s, e = date.fromisoformat(r["start"][:10]), date.fromisoformat(r["end"][:10])
        except (KeyError, ValueError, TypeError):
            continue
        if s <= end and e >= start and not (person and same_person(r.get("person"), person)):
            return r
    return None


def same_person(a, b, people_map: dict | None = None) -> bool:
    def k(x):
        x = (x or "").strip().lower()
        return (people_map or {}).get(x, x).strip().lower()
    return bool(a) and bool(b) and k(a) == k(b)


def record_loan(conn, tag: str, person: str, slack_user: str | None, due: date) -> None:
    conn.execute("UPDATE loans SET returned_ts=? WHERE tag=? AND returned_ts IS NULL", (now(), tag))
    conn.execute("INSERT INTO loans (tag, person, slack_user, due, out_ts) VALUES (?, ?, ?, ?, ?)",
                 (tag, person, slack_user, due.isoformat(), now()))
    conn.commit()


def close_loan(conn, tag: str) -> None:
    conn.execute("UPDATE loans SET returned_ts=? WHERE tag=? AND returned_ts IS NULL", (now(), tag))
    conn.commit()


def open_loan(conn, tag: str):
    return conn.execute("SELECT * FROM loans WHERE tag=? AND returned_ts IS NULL ORDER BY id DESC", (tag,)).fetchone()


def own_booking(conn, person: str, tags: set[str], today: date, people_map: dict | None = None):
    """This person's active reservation covering today for one of these tags, if any."""
    for b in conn.execute("SELECT * FROM bookings WHERE status='active' AND start<=? AND end>=? ORDER BY start",
                          (today.isoformat(), today.isoformat())):
        if b["tag"] in tags and same_person(b["person"], person, people_map):
            return b
    return None
