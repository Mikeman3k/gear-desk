"""Reserving gear for a future day, and the reminders Gear Desk sends on its own.

All the rules live here in code: which unit is free on a date, when a reminder is due, and that
each reminder goes out once. run_reminders() is pure (it returns messages; the Slack app sends them),
so it can be tested with a fake clock.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from . import bookings as bk
from .db import now
from .tools import _norm, clean_items, find_assets, inv_of

REMIND_HOUR = 10       # overdue reminders go out from 10:00 on weekdays, once a day
DAY_OF_HOUR = 9        # "your reservation is today" from 09:00
EVE_HOUR = 15          # day-before check that reserved gear is actually back, from 15:00


def _free_on(inv, unit: dict, start: date, end: date, person: str) -> str | None:
    """None if this unit can be reserved for [start, end]; otherwise the reason it can't."""
    if unit["status"] not in ("in", "out"):
        return f"{unit['tag']} is {unit['status']}"
    if unit["status"] == "out":
        loan = bk.open_loan(inv.conn, unit["tag"])
        due = (loan["due"] if loan else None) or unit.get("due")
        if not due or date.fromisoformat(due[:10]) >= start:
            return f"{unit['tag']} is out with {unit['holder']}" + (f" until {bk.fmt_day(date.fromisoformat(due[:10]))}" if due else "")
    r = bk.overlaps(inv.reservations(unit), start, end)
    if r:
        return f"{unit['tag']} is reserved for {r['person']}"
    return None


def reserve(inv, items, person: str, start, end=None, note: str = "", slack_user: str | None = None,
            today: date | None = None) -> dict:
    inv = inv_of(inv)
    today = today or date.today()
    d1 = bk.parse_day(start, today)
    # "next tuesday to thursday": the end day is read from the start day, not from today
    d2 = (bk.parse_day(end, d1) if d1 else None) if end else d1
    if not d1 or not d2:
        return {"summary": f"I couldn't read the date {start if not d1 else end!r}. Nothing was reserved.", "reserved": []}
    if d1 < today:
        return {"summary": f"{bk.fmt_day(d1)} is in the past. Nothing was reserved.", "reserved": []}
    if d2 < d1:
        return {"summary": "The end date is before the start date. Nothing was reserved.", "reserved": []}
    when = bk.fmt_day(d1, today) + (f" to {bk.fmt_day(d2, today)}" if d2 != d1 else "")
    done, notes = [], []
    for item in clean_items(items):
        hits = find_assets(inv, item, limit=1000)
        if not hits:
            notes.append(f"I can't find \"{item}\" in the inventory.")
            continue
        models: dict[str, list[dict]] = {}
        for h in hits:
            models.setdefault(_norm(h["name"]), []).append(h)
        if len(models) > 1:  # different kinds of thing: ask, don't guess
            opts = "; ".join(f"{v[0]['name']} ({len(v)} unit{'s' if len(v) > 1 else ''})" for v in models.values())
            notes.append(f"\"{item}\" could be: {opts}. Which one?")
            continue
        units = sorted(hits, key=lambda h: (h["status"] != "in", h["tag"]))
        got, reasons = None, []
        for u in units:
            why = _free_on(inv, u, d1, d2, person)
            if why:
                reasons.append(why)
                continue
            err, ext = inv.reserve(u, person, d1.isoformat(), d2.isoformat(), note)
            if err == "already reserved for those dates":
                reasons.append(f"{u['tag']} is already reserved")
                continue
            if err:
                reasons.append(err)
                break
            inv.conn.execute("INSERT INTO bookings (tag, person, slack_user, start, end, note, ext_id, ts) VALUES (?,?,?,?,?,?,?,?)",
                             (u["tag"], person, slack_user, d1.isoformat(), d2.isoformat(), note, ext, now()))
            inv.conn.commit()
            got = u
            break
        if got:
            extra = ""
            if got["status"] == "out":
                extra = f" (it's out with {got['holder']} now and due back before then; I'll check the day before)"
            done.append(f"{got['tag']} {got['name']}{extra}")
        else:
            notes.append(f"No {hits[0]['name']} is free {when}: " + "; ".join(reasons) + ".")
    lead = f"Reserved for {person}, {when}: {', '.join(done)}." if done else ("" if notes else "Nothing was reserved.")
    summary = " ".join(x for x in [lead, *notes] if x)
    if done:
        summary += " I'll message you that morning."
    return {"summary": summary, "reserved": done}


def _active_bookings(conn, person: str | None, today: date, pmap=None):
    rows = conn.execute("SELECT * FROM bookings WHERE status='active' AND end>=? ORDER BY start, tag", (today.isoformat(),))
    return [b for b in rows if not person or bk.same_person(b["person"], person, pmap)]


def cancel_reservation(inv, items, person: str, today: date | None = None) -> dict:
    inv = inv_of(inv)
    today = today or date.today()
    mine = _active_bookings(inv.conn, person, today, getattr(inv, "people_map", {}))
    wanted = clean_items(items)
    rows = {r["tag"]: r for r in inv.rows()}
    done = []
    for b in mine:
        a = rows.get(b["tag"], {"tag": b["tag"], "name": b["tag"], "ref_id": None})
        if wanted and not any(w.lower() in {"all", "everything"} or _norm(w) in _norm(a["name"] + a["tag"] + a.get("aliases", ""))
                              for w in wanted):
            continue
        err = inv.cancel_reservation(a, b["ext_id"])
        if err:
            return {"summary": err + ". Nothing else was changed.", "cancelled": done}
        inv.conn.execute("UPDATE bookings SET status='cancelled' WHERE id=?", (b["id"],))
        done.append(f"{a['tag']} {a['name']} on {bk.fmt_day(date.fromisoformat(b['start']), today)}")
    inv.conn.commit()
    if not done:
        return {"summary": f"I don't see a matching reservation for {person}. Nothing was changed.", "cancelled": []}
    return {"summary": "Cancelled: " + "; ".join(done) + ".", "cancelled": done}


def list_reservations(inv, person: str = "", today: date | None = None) -> dict:
    inv = inv_of(inv)
    today = today or date.today()
    rows = {r["tag"]: r for r in inv.rows()}
    out = []
    for b in _active_bookings(inv.conn, person or None, today, getattr(inv, "people_map", {})):
        s, e = date.fromisoformat(b["start"]), date.fromisoformat(b["end"])
        name = rows.get(b["tag"], {}).get("name", "")
        out.append(f"{b['tag']} {name} for {b['person']}, {bk.fmt_day(s, today)}" + (f" to {bk.fmt_day(e, today)}" if e != s else ""))
    who = f" for {person}" if person else ""
    return {"summary": (f"Upcoming reservations{who}: " + "; ".join(out) + ".") if out else f"No upcoming reservations{who}.",
            "reservations": out}


def keep_longer(inv, items, person: str, until, today: date | None = None) -> dict:
    """Move the due date on gear this person has out."""
    inv = inv_of(inv)
    today = today or date.today()
    d = bk.parse_day(until, today)
    if not d or d < today:
        return {"summary": f"I couldn't use {until!r} as a return date. Nothing was changed.", "extended": []}
    rows = {r["tag"]: r for r in inv.rows()}
    done, notes = [], []
    for item in clean_items(items):
        cands = [h for h in find_assets(inv, item, limit=1000) if h["status"] == "out"]
        loans = [(h, bk.open_loan(inv.conn, h["tag"])) for h in cands]
        loans = [(h, l) for h, l in loans if l and bk.same_person(l["person"], person, getattr(inv, "people_map", {}))]
        if not loans:
            notes.append(f"You don't have \"{item}\" out through Gear Desk.")
            continue
        for h, l in loans:
            r = bk.overlaps(inv.reservations(h), today, d, person)
            if r:
                notes.append(f"{h['tag']} is reserved for {r['person']} from {bk.fmt_day(date.fromisoformat(r['start']), today)}, "
                             f"so it has to be back by {bk.fmt_day(date.fromisoformat(r['start']) - timedelta(days=1), today)}.")
                continue
            inv.conn.execute("UPDATE loans SET due=? WHERE id=?", (d.isoformat(), l["id"]))
            done.append(f"{h['tag']} {rows[h['tag']]['name']}")
    inv.conn.commit()
    lead = f"Now due back {bk.fmt_day(d, today)}: {', '.join(done)}." if done else "Nothing was changed."
    return {"summary": " ".join([lead, *notes]), "extended": done}


# ---------------------------------------------------------------- reminders

def _once(conn, key: str) -> bool:
    cur = conn.execute("INSERT OR IGNORE INTO reminders_sent (key, ts) VALUES (?, ?)", (key, now()))
    conn.commit()
    return cur.rowcount == 1


def _swap(inv, b, rows: dict, today: date) -> dict | None:
    """The reserved unit isn't back: move the reservation to an identical unit that is free, if there is one."""
    old = rows.get(b["tag"])
    if not old:
        return None
    s, e = date.fromisoformat(b["start"]), date.fromisoformat(b["end"])
    for u in sorted((r for r in rows.values() if _norm(r["name"]) == _norm(old["name"]) and r["tag"] != old["tag"]),
                    key=lambda r: r["tag"]):
        if u["status"] != "in" or _free_on(inv, u, s, e, b["person"]):
            continue
        err, ext = inv.reserve(u, b["person"], b["start"], b["end"], b["note"])
        if err:
            continue
        inv.cancel_reservation(old, b["ext_id"])
        inv.conn.execute("UPDATE bookings SET tag=?, ext_id=? WHERE id=?", (u["tag"], ext, b["id"]))
        inv.conn.commit()
        return u
    return None


def run_reminders(inv, at: datetime) -> list[tuple[str, str]]:
    """Messages due at this moment, as (slack_user_id, text). Each one is sent at most once."""
    inv = inv_of(inv)
    conn, today = inv.conn, at.date()
    rows = {r["tag"]: r for r in inv.rows()}
    msgs: list[tuple[str, str]] = []

    # 1. Overdue gear: weekdays from REMIND_HOUR, once a day, to whoever checked it out through Gear Desk.
    for l in conn.execute("SELECT * FROM loans WHERE returned_ts IS NULL").fetchall():
        a = rows.get(l["tag"])
        if not a or a["status"] != "out":  # checked in some other way (e.g. on the AssetTiger site)
            bk.close_loan(conn, l["tag"])
            continue
        due = date.fromisoformat(l["due"])
        if (l["slack_user"] and due < today and today.weekday() < 5 and at.hour >= REMIND_HOUR
                and _once(conn, f"overdue:{l['id']}:{today}")):
            days = (today - due).days
            who = "" if bk.same_person(l["person"], a["holder"]) or not a["holder"] else f" (checked out to {a['holder']})"
            msgs.append((l["slack_user"],
                         f"Reminder: {a['tag']} {a['name']}{who} was due back {bk.fmt_day(due)}, {days} day{'s' if days > 1 else ''} ago. "
                         f"When it's back, tell me \"returned {a['tag']}\". Need it longer? Say \"keep {a['tag']} until <day>\"."))

    # 2. Reservations: the day before, make sure the unit is back (swap or warn); on the day, tell the person.
    for b in conn.execute("SELECT * FROM bookings WHERE status='active'").fetchall():
        start, end = date.fromisoformat(b["start"]), date.fromisoformat(b["end"])
        if end < today:
            conn.execute("UPDATE bookings SET status='done' WHERE id=?", (b["id"],))
            conn.commit()
            continue
        a = rows.get(b["tag"])
        if not a:
            continue
        if start == today + timedelta(days=1) and at.hour >= EVE_HOUR and a["status"] != "in" and _once(conn, f"eve:{b['id']}"):
            new = _swap(inv, b, rows, today)
            if new:
                if b["slack_user"]:
                    msgs.append((b["slack_user"], f"Heads up: {a['tag']} isn't back yet, so I moved your reservation for tomorrow "
                                                  f"to {new['tag']} {new['name']}, which is on the shelf."))
            else:
                if b["slack_user"]:
                    msgs.append((b["slack_user"], f"Heads up: your reservation tomorrow is {a['tag']} {a['name']}, and it's still out"
                                                  + (f" with {a['holder']}" if a["holder"] else "") + ". I've asked for it back today."))
                loan = bk.open_loan(conn, a["tag"])
                if loan and loan["slack_user"]:
                    msgs.append((loan["slack_user"], f"{a['tag']} {a['name']} is reserved for {b['person']} tomorrow. "
                                                     f"Please return it today and tell me \"returned {a['tag']}\"."))
        if start == today and at.hour >= DAY_OF_HOUR and b["slack_user"] and _once(conn, f"dayof:{b['id']}"):
            b = conn.execute("SELECT * FROM bookings WHERE id=?", (b["id"],)).fetchone()  # may have been swapped
            a = rows.get(b["tag"], a)
            if a["status"] == "in":
                msgs.append((b["slack_user"], f"Your {a['name']} ({a['tag']}) is reserved for today. "
                                              f"Tell me \"check out {a['tag']}\" when you pick it up."))
            else:
                msgs.append((b["slack_user"], f"Your reservation today is {a['tag']} {a['name']}, but it's still out"
                                              + (f" with {a['holder']}" if a["holder"] else "") + "."))
    return msgs
