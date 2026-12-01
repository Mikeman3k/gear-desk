"""Reserving gear for a future day, and the reminders Gear Desk sends on its own.

All the rules live here in code: which unit is free on a date, when a reminder is due, and that
each reminder goes out once. run_reminders() is pure (it returns messages; the Slack app sends them),
so it can be tested with a fake clock.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from . import bookings as bk
from .db import now
from .tools import _norm, _same_model, clean_items, find_assets, find_kit, inv_of, check_in

DIGEST_HOUR = 9        # morning summary for the gear manager, weekdays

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


def _book(inv, u, person, slack_user, d1, d2, note, shoot_id):
    err, ext = inv.reserve(u, person, d1.isoformat(), d2.isoformat(), note)
    if err:
        return err
    inv.conn.execute("INSERT INTO bookings (tag, person, slack_user, start, end, note, ext_id, shoot_id, ts) VALUES (?,?,?,?,?,?,?,?,?)",
                     (u["tag"], person, slack_user, d1.isoformat(), d2.isoformat(), note, ext, shoot_id, now()))
    inv.conn.commit()
    return None


def reserve(inv, items, person: str, start, end=None, note: str = "", slack_user: str | None = None,
            today: date | None = None, shoot_id: int | None = None) -> dict:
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
    rows = None
    for item in clean_items(items):
        kit = find_kit(inv.conn, item)
        if kit:  # all or nothing, like a kit check-out
            rows = rows or {r["tag"]: r for r in inv.rows()}
            members = [rows[t] for t in kit["tags"] if t in rows]
            blockers = [why for m in members if (why := _free_on(inv, m, d1, d2, person))]
            if blockers:
                notes.append(f"The {kit['name']} isn't free {when}: " + "; ".join(blockers) + ". Nothing from the kit was reserved.")
                continue
            booked = []
            for m in members:
                err = _book(inv, m, person, slack_user, d1, d2, note, shoot_id)
                if err:
                    for b in booked:  # undo the part that went through
                        cancel_reservation(inv, [b["tag"]], person, today=today)
                    notes.append(f"The {kit['name']} couldn't be reserved: {m['tag']}: {err}.")
                    booked = []
                    break
                booked.append(m)
            if booked:
                done.append(f"the {kit['name']} (" + ", ".join(f"{m['tag']} {m['name']}" for m in booked) + ")")
            continue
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
            err = _book(inv, u, person, slack_user, d1, d2, note, shoot_id)
            if err == "already reserved for those dates":
                reasons.append(f"{u['tag']} is already reserved")
                continue
            if err:
                reasons.append(err)
                break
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
        kit_tags = {t for w in wanted for t in ((find_kit(inv.conn, w) or {}).get("tags") or [])}
        in_kit = b["tag"] in kit_tags
        if wanted and not in_kit and not any(w.lower() in {"all", "everything"} or _norm(w) in _norm(a["name"] + a["tag"] + a.get("aliases", ""))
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


# ---------------------------------------------------------------- shoots

def book_shoot_gear(inv, shoot_id: int, gear, person: str, start, end=None, slack_user=None, today=None) -> dict:
    """Reserve gear for a logged shoot's dates; on the day, check-outs of it are due back the day after wrap."""
    r = reserve(inv, gear, person, start, end, note=f"shoot #{shoot_id}", slack_user=slack_user, today=today, shoot_id=shoot_id)
    return r


# ---------------------------------------------------------------- damage and repairs

def _recent_unit(inv, hits, person):
    """Among identical units, the one this person has or most recently had."""
    for h in hits:
        if h["status"] == "out" and bk.same_person(h["holder"], person, getattr(inv, "people_map", {})):
            return h
    tags = [h["tag"] for h in hits]
    q = f"SELECT tag FROM loans WHERE tag IN ({','.join('?' * len(tags))}) AND lower(person)=lower(?) ORDER BY id DESC LIMIT 1"
    row = inv.conn.execute(q, (*tags, person)).fetchone()
    return next((h for h in hits if row and h["tag"] == row["tag"]), None)


def report_damage(inv, items, note: str, person: str, today: date | None = None) -> dict:
    """Take damaged gear out of service: check it in if it's out, mark it for repair, move or warn
    anyone who has it reserved, and tell the gear manager."""
    inv = inv_of(inv)
    today = today or date.today()
    done, notes, notify = [], [], []
    for item in clean_items(items):
        hits = find_assets(inv, item, limit=1000)
        if not hits:
            notes.append(f"I can't find \"{item}\" in the inventory.")
            continue
        a = hits[0] if len(hits) == 1 else (_recent_unit(inv, hits, person) if _same_model(hits) else None)
        if not a:
            notes.append(f"\"{item}\" could be several items: " + "; ".join(f"{h['tag']} {h['name']}" for h in hits[:8]) + ". Which one?")
            continue
        if a["status"] == "repair":
            notes.append(f"{a['tag']} {a['name']} is already marked for repair.")
            continue
        if a["status"] == "out":
            r = check_in(inv, [a["tag"]], person, note=f"returned damaged: {note}")
            if not r["checked_in"]:
                notes.append(r["summary"])
                continue
        err, ext = inv.mark_repair(a, note)
        if err:
            notes.append(err + ".")
            continue
        inv.conn.execute("INSERT INTO repairs (tag, note, reported_by, ext_id, ts) VALUES (?,?,?,?,?)",
                         (a["tag"], note, person, ext, now()))
        inv.conn.commit()
        done.append(f"{a['tag']} {a['name']}")
        notify.append({"to": "manager", "text": f"Damage report from {person}: {a['tag']} {a['name']}: {note}. It's marked for repair."})
        rows = {r["tag"]: r for r in inv.rows()}
        for b in inv.conn.execute("SELECT * FROM bookings WHERE status='active' AND tag=? AND end>=?",
                                  (a["tag"], today.isoformat())).fetchall():
            new = _swap(inv, b, rows, today)
            when = bk.fmt_day(date.fromisoformat(b["start"]), today)
            if new:
                msg = f"{a['tag']} {a['name']} was reported damaged, so I moved your reservation on {when} to {new['tag']} {new['name']}."
            else:
                msg = f"{a['tag']} {a['name']}, reserved for you on {when}, was reported damaged and there's no spare. The gear manager knows."
                notify.append({"to": "manager", "text": f"{b['person']} has {a['tag']} reserved for {when} and there's no identical spare."})
            if b["slack_user"]:
                notify.append({"to": b["slack_user"], "text": msg})
            notes.append(f"{b['person']}'s reservation on {when} was " + ("moved to " + new["tag"] if new else "flagged") + ".")
    lead = ("Marked for repair: " + ", ".join(done) + ". The gear manager has been told.") if done else ""
    out = {"summary": " ".join(x for x in [lead, *notes] if x) or "Nothing was changed.", "repaired": done}
    if notify:
        out["notify"] = notify
    return out


def mark_fixed(inv, items, person: str) -> dict:
    inv = inv_of(inv)
    done, notes = [], []
    for item in clean_items(items):
        hits = [h for h in find_assets(inv, item, limit=1000) if h["status"] == "repair"]
        if not hits:
            notes.append(f"Nothing matching \"{item}\" is in repair.")
            continue
        if len(hits) > 1 and not _same_model(hits):
            notes.append(f"\"{item}\" could be: " + "; ".join(f"{h['tag']} {h['name']}" for h in hits) + ". Which one?")
            continue
        a = sorted(hits, key=lambda h: h["tag"])[0]
        rep = inv.conn.execute("SELECT * FROM repairs WHERE tag=? AND fixed_ts IS NULL ORDER BY id DESC", (a["tag"],)).fetchone()
        err = inv.mark_fixed(a, rep["ext_id"] if rep else None)
        if err:
            notes.append(err + ".")
            continue
        if rep:
            inv.conn.execute("UPDATE repairs SET fixed_ts=? WHERE id=?", (now(), rep["id"]))
            inv.conn.commit()
        done.append(f"{a['tag']} {a['name']}")
    lead = ("Back in service: " + ", ".join(done) + ".") if done else ""
    return {"summary": " ".join(x for x in [lead, *notes] if x) or "Nothing was changed.", "fixed": done}


# ---------------------------------------------------------------- reports

def digest(inv, today: date) -> str:
    """The gear manager's morning view."""
    inv = inv_of(inv)
    rows = inv.rows()
    out = [r for r in rows if r["status"] == "out"]
    loans = {l["tag"]: l for l in inv.conn.execute("SELECT * FROM loans WHERE returned_ts IS NULL")}

    def due(r):
        d = (loans[r["tag"]]["due"] if r["tag"] in loans else None) or r.get("due")
        return date.fromisoformat(d[:10]) if d else None
    overdue = sorted((r for r in out if due(r) and due(r) < today), key=due)
    due_today = [r for r in out if due(r) == today]
    repair = [r for r in rows if r["status"] == "repair"]
    names = {r["tag"]: r["name"] for r in rows}
    pickups = inv.conn.execute("SELECT * FROM bookings WHERE status='active' AND start=? ORDER BY tag", (today.isoformat(),)).fetchall()
    lines = [f"*Gear desk, {bk.fmt_day(today)}*: {len(out)} out, {len(overdue)} overdue, {len(pickups)} pickups today, {len(repair)} in repair."]
    if out:
        lines.append("Out: " + "; ".join(f"{r['tag']} {r['name']} ({r['holder']})" for r in sorted(out, key=lambda r: (r["holder"] or "", r["tag"]))[:20])
                     + (f"; and {len(out) - 20} more" if len(out) > 20 else ""))
    if overdue:
        lines.append("Overdue: " + "; ".join(f"{r['tag']} {r['name']} ({r['holder']}, due {bk.fmt_day(due(r))})" for r in overdue[:15])
                     + (f"; and {len(overdue) - 15} more" if len(overdue) > 15 else ""))
    if due_today:
        lines.append("Due back today: " + "; ".join(f"{r['tag']} {r['name']} ({r['holder']})" for r in due_today[:15]))
    if pickups:
        lines.append("Reserved for today: " + "; ".join(f"{b['tag']} {names.get(b['tag'], '')} ({b['person']})" for b in pickups))
    if repair:
        lines.append("In repair: " + "; ".join(f"{r['tag']} {r['name']}" for r in repair[:15]))
    return "\n".join(lines)


def usage_report(inv, days: int = 90, today: date | None = None) -> dict:
    """What gets used, what never leaves the shelf, what comes back late. Based on check-outs made
    through Gear Desk."""
    inv = inv_of(inv)
    today = today or date.today()
    since = (today - timedelta(days=days)).isoformat()
    rows = {r["tag"]: r for r in inv.rows()}
    stats: dict[str, dict] = {}
    for l in inv.conn.execute("SELECT * FROM loans WHERE out_ts >= ?", (since,)):
        name = rows.get(l["tag"], {}).get("name", l["tag"])
        s = stats.setdefault(name, {"outs": 0, "days": 0, "late": 0, "units": set()})
        s["outs"] += 1
        s["units"].add(l["tag"])
        start = date.fromisoformat(l["out_ts"][:10])
        end = date.fromisoformat(l["returned_ts"][:10]) if l["returned_ts"] else today
        s["days"] += max(1, (end - start).days)
        if end > date.fromisoformat(l["due"]):
            s["late"] += 1
    if not stats:
        return {"summary": f"No check-outs through Gear Desk in the last {days} days yet, so there's nothing to report."}
    unit_count: dict[str, int] = {}
    for r in rows.values():
        unit_count[r["name"]] = unit_count.get(r["name"], 0) + 1
    busiest = sorted(stats.items(), key=lambda kv: -kv[1]["days"] / unit_count.get(kv[0], 1))[:5]
    late = sorted(((n, s) for n, s in stats.items() if s["late"]), key=lambda kv: -kv[1]["late"])[:5]
    never = sorted(n for n in unit_count if n not in stats)
    parts = [f"Last {days} days, from check-outs made through Gear Desk:"]
    parts.append("Most used: " + "; ".join(
        f"{n} ({s['outs']} check-outs, out {round(100 * s['days'] / (days * unit_count.get(n, 1)))}% of the time"
        + (f" across {unit_count[n]} units" if unit_count.get(n, 1) > 1 else "") + ")" for n, s in busiest) + ".")
    if late:
        parts.append("Most often late: " + "; ".join(f"{n} ({s['late']} of {s['outs']})" for n, s in late) + ".")
    parts.append(f"Never checked out ({len(never)}): " + "; ".join(never[:12]) + ("; ..." if len(never) > 12 else "") + ".")
    return {"summary": " ".join(parts)}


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


def run_reminders(inv, at: datetime, digest_channel: str | None = None, find_slack_user=None) -> list[tuple[str, str]]:
    """Messages due at this moment, as (slack_user_or_channel_id, text). Each one is sent at most once.
    digest_channel: where the weekday morning summary goes. find_slack_user(email) -> Slack user ID, used to
    remind people about gear checked out outside Gear Desk (e.g. on the AssetTiger site)."""
    inv = inv_of(inv)
    conn, today = inv.conn, at.date()
    rows = {r["tag"]: r for r in inv.rows()}
    msgs: list[tuple[str, str]] = []

    if digest_channel and today.weekday() < 5 and at.hour >= DIGEST_HOUR and _once(conn, f"digest:{today}"):
        msgs.append((digest_channel, digest(inv, today)))

    # Gear checked out somewhere else, with a due date: find the holder in Slack by email.
    if find_slack_user and today.weekday() < 5 and at.hour >= REMIND_HOUR:
        bot_loans = {l["tag"] for l in conn.execute("SELECT tag FROM loans WHERE returned_ts IS NULL")}
        per_person: dict[str, list[dict]] = {}
        for a in rows.values():
            if a["status"] == "out" and a["tag"] not in bot_loans and a.get("due") and a["holder"] \
                    and date.fromisoformat(a["due"][:10]) < today:
                per_person.setdefault(a["holder"], []).append(a)
        for holder, items in per_person.items():
            if not _once(conn, f"overdue-ext:{holder.lower()}:{today}"):
                continue
            email = inv.person_email(holder)
            uid = find_slack_user(email) if email else None
            if uid:
                lst = "; ".join(f"{a['tag']} {a['name']} (due {bk.fmt_day(date.fromisoformat(a['due'][:10]))})" for a in items[:10])
                msgs.append((uid, f"Reminder: you still have gear that was due back: {lst}. "
                                  f"When it's back, tell me \"returned\" and the tag."))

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
