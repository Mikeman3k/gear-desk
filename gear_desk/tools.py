"""The actions the agent can take. Each function returns a plain dict the model can read.

Every write goes through these functions, so the database rules (no double check-outs,
no check-ins of gear that is already in) hold no matter what the model says.
"""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import date, timedelta
from pathlib import Path

from .db import now
from .inventory import Inventory, SQLiteInventory
from . import bookings as bk

SHOOT_SUBFOLDERS = ["01_Footage", "02_Audio", "03_Stills", "04_Docs"]


STOPWORDS = {"the", "a", "an", "my", "our", "one", "some", "please", "kit"}


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _tokens(s: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9]+", s.lower()) if t not in STOPWORDS]


def clean_items(items) -> list[str]:
    """Models sometimes send a list as a string ("['fx6']" or "fx6, tripod"). Normalize to a list of names."""
    if isinstance(items, str):
        txt = items.strip()
        if txt.startswith("["):
            try:
                parsed = json.loads(txt.replace("'", '"'))
                if isinstance(parsed, list):
                    items = parsed
            except ValueError:
                txt = txt.strip("[]")
        if isinstance(items, str):
            items = re.split(r",|\band\b", txt)
    out = []
    for i in items or []:
        i = str(i).strip().strip("'\"")
        i = re.sub(r"^(the|a|an|my)\s+", "", i, flags=re.I)
        if i:
            out.append(i)
    return out


def clean_shoot_id(conn, shoot_id) -> int | None:
    """Accept only the ID of a shoot that exists; anything else (None, "log_shoot", 0) means no shoot."""
    try:
        sid = int(shoot_id)
    except (TypeError, ValueError):
        return None
    return sid if conn.execute("SELECT 1 FROM shoots WHERE id=?", (sid,)).fetchone() else None


def inv_of(x) -> Inventory:
    """Tools accept an Inventory, or a plain SQLite connection (wrapped as the default local inventory)."""
    return x if isinstance(x, Inventory) else SQLiteInventory(x)


def find_assets(inv, query: str, limit: int = 8) -> list[dict]:
    """Match by exact tag first, then by name / alias / category containing the query."""
    q = _norm(query)
    if not q:
        return []
    rows = inv_of(inv).rows()
    exact = [r for r in rows if _norm(r["tag"]) == q]
    if exact:
        return [dict(r) for r in exact]
    # A full name or nickname match beats a partial one ("fx6" should not also hit "fx6 batteries").
    named = [r for r in rows if q in {_norm(f) for f in [r["name"], *r["aliases"].split(",")] if f}]
    if named:
        return [dict(r) for r in named][:limit]
    hits = []
    for r in rows:
        fields = [r["name"], r["category"], *r["aliases"].split(",")]
        if any(q in _norm(f) for f in fields if f):
            hits.append(dict(r))
    if not hits:
        # Every meaningful word must appear somewhere in the asset's fields ("200x light" -> both Amaran 200x units).
        toks = _tokens(query)
        if toks:
            for r in rows:
                blob = _norm(" ".join([r["tag"], r["name"], r["category"], r["aliases"]]))
                if all(t in blob for t in toks):
                    hits.append(dict(r))
    return hits[:limit]


def _describe(a: dict) -> str:
    if a["status"] == "in":
        return f"{a['tag']} {a['name']} (available)"
    if a["status"] == "out":
        return f"{a['tag']} {a['name']} (checked out to {a['holder']})"
    return f"{a['tag']} {a['name']} ({a['status']})"


def _summarize(lead: str, done: list[str], problems: list[dict]) -> str:
    parts = [f"{lead}: {', '.join(done)}."] if done else ["Nothing was changed."]
    if not done and problems:
        parts = []
    for p in problems:
        if p["error"] == "ambiguous":
            parts.append(f"\"{p['item']}\" matches several items: {'; '.join(p['candidates'])}. Which one? Reply with the tag.")
        elif p["error"] == "no matching asset":
            parts.append(f"I can't find \"{p['item']}\" in the inventory.")
        else:
            parts.append(p["error"] + ".")
    return " ".join(parts)


def search_assets(inv, query: str) -> dict:
    hits = find_assets(inv, query)
    if not hits:
        summary = f"No gear matches {query!r}."
    elif len(hits) == 1:
        summary = f"1 match: {_describe(hits[0])}."
    else:
        summary = (f"{len(hits)} matches: " + "; ".join(_describe(h) for h in hits)
                   + ". If the person wants one, ask which tag they mean.")
    return {"summary": summary, "matches": [
        {"tag": h["tag"], "name": h["name"], "status": h["status"], "holder": h["holder"]} for h in hits]}


def _resolve_one(inv, item: str) -> tuple[dict | None, dict | None]:
    hits = find_assets(inv, item)
    if len(hits) == 1:
        return hits[0], None
    if not hits:
        return None, {"item": item, "error": "no matching asset"}
    return None, {"item": item, "error": "ambiguous", "candidates": [f"{h['tag']} {h['name']} ({h['status']})" for h in hits]}


def _same_model(hits: list[dict]) -> bool:
    """True when every match is the same kind of item (e.g. 8 x 'Crucial X10 8TB SSD'), so any unit will do."""
    return len(hits) > 1 and len({_norm(h["name"]) for h in hits}) == 1


def _pick_unit(inv, item: str, want: str, person: str = "", ok=None) -> tuple[dict | None, dict | None]:
    """Resolve an item; if it names several identical units, the code picks one instead of asking.
    want='in' for check-out (lowest-tagged available unit), want='out' for check-in (a unit this person has)."""
    asset, err = _resolve_one(inv, item)
    if not err or err.get("error") != "ambiguous":
        return asset, err
    hits = find_assets(inv, item, limit=1000)
    if not _same_model(hits):
        return None, err
    units = sorted((h for h in hits if h["status"] == want), key=lambda h: h["tag"])
    if ok and want == "in":
        free = [u for u in units if ok(u) is None]
        if units and not free:
            return None, {"item": item, "error": ok(units[0])}
        units = free
    if want == "out" and len(units) > 1:
        mapped = getattr(inv, "people_map", {}).get(person.strip().lower(), person)
        mine = [h for h in units if (h["holder"] or "").strip().lower() in {person.strip().lower(), mapped.strip().lower()}]
        if len(mine) >= 1:
            units = mine
        else:
            return None, {"item": item, "error": "ambiguous",
                          "candidates": [f"{h['tag']} {h['name']} (with {h['holder']})" for h in units]}
    if units:
        return units[0], None
    label = hits[0]["name"]
    state = "available" if want == "in" else "checked out"
    return None, {"item": item, "error": f"none of the {len(hits)} {label} units are {state}"}


def check_out(inv, items: list[str], person: str, shoot_id: int | None = None, note: str = "",
              due=None, slack_user: str | None = None, today: date | None = None) -> dict:
    inv = inv_of(inv)
    today = today or date.today()
    done, problems = [], []
    shoot_id = clean_shoot_id(inv.conn, shoot_id)
    note = "" if str(note).strip().lower() in {"none", "null"} else str(note or "")
    due_d = bk.parse_day(due, today) if due else None
    if due and not due_d:
        return {"summary": f"I couldn't read the return date {due!r}. Nothing was changed.", "checked_out": [], "problems": []}
    if due_d and due_d < today:
        return {"summary": f"The return date {bk.fmt_day(due_d)} is in the past. Nothing was changed.", "checked_out": [], "problems": []}
    due_d = due_d or bk.default_due(today)
    pmap = getattr(inv, "people_map", {})

    def conflict(u):
        """None if this unit is free from today until it's due back; else why not."""
        r = bk.overlaps(inv.reservations(u), today, due_d, person)
        if r and not bk.same_person(r.get("person"), person, pmap):
            return (f"{u['tag']} {u['name']} is reserved for {r['person']} from {bk.fmt_day(date.fromisoformat(r['start']), today)}"
                    + (f"; you can take it if it's back by {bk.fmt_day(date.fromisoformat(r['start']) - timedelta(days=1), today)}"
                       if date.fromisoformat(r["start"]) > today else ""))
        return None

    for item in clean_items(items):
        hits = find_assets(inv, item, limit=1000)
        mine = bk.own_booking(inv.conn, person, {h["tag"] for h in hits}, today, pmap)
        if mine:  # they reserved one of these for today: hand them that exact unit
            asset = next(h for h in hits if h["tag"] == mine["tag"])
            err = None
        else:
            asset, err = _pick_unit(inv, item, "in", ok=conflict)
        if err:
            problems.append(err)
            continue
        if asset["status"] != "in":
            problems.append({"item": item, "error": f"{asset['tag']} {asset['name']} is {asset['status']}"
                             + (f" with {asset['holder']}" if asset["holder"] else "")})
            continue
        if not mine:
            why = conflict(asset)
            if why:
                problems.append({"item": item, "error": why})
                continue
        failure = inv.mark_out(asset, person, shoot_id, note, due=due_d.isoformat(), override=bool(mine))
        if failure:
            problems.append({"item": item, "error": failure})
            continue
        if mine:
            inv.cancel_reservation(asset, mine["ext_id"])  # the reservation became this check-out
            inv.conn.execute("UPDATE bookings SET status='done' WHERE id=?", (mine["id"],))
        bk.record_loan(inv.conn, asset["tag"], person, slack_user, due_d)
        done.append(f"{asset['tag']} {asset['name']}")
    out = {"summary": _summarize("Checked out to " + person, done, problems), "checked_out": done, "to": person,
           "problems": problems}
    if done:
        out["summary"] += f" Due back {bk.fmt_day(due_d, today)}."
        out["due"] = due_d.isoformat()
    return out


def check_in(inv, items: list[str], person: str, note: str = "") -> dict:
    inv = inv_of(inv)
    done, problems = [], []
    note = "" if str(note).strip().lower() in {"none", "null"} else str(note or "")
    for item in clean_items(items):
        asset, err = _pick_unit(inv, item, "out", person)
        if err:
            problems.append(err)
            continue
        if asset["status"] != "out":
            problems.append({"item": item, "error": f"{asset['tag']} {asset['name']} is not checked out; it is already on the shelf, so nothing was checked in"})
            continue
        failure = inv.mark_in(asset, person, note)
        if failure:
            problems.append({"item": item, "error": failure})
            continue
        bk.close_loan(inv.conn, asset["tag"])
        done.append(f"{asset['tag']} {asset['name']}")
    return {"summary": _summarize("Checked in from " + person, done, problems), "checked_in": done, "by": person,
            "problems": problems}


def who_has(inv, query: str = "") -> dict:
    inv = inv_of(inv)
    if query:
        hits = [h for h in find_assets(inv, query, limit=50)]
        out = [h for h in hits if h["status"] == "out"]
        if not hits:
            return {"query": query, "error": "no matching asset"}
    else:
        out = sorted((a for a in inv.rows() if a["status"] == "out"), key=lambda a: a["holder"] or "")
    return {"query": query, "out": [{"tag": a["tag"], "name": a["name"], "holder": a["holder"]} for a in out],
            "all_in": not out}


def log_shoot(inv, title: str, shoot_date: str, location: str = "", crew: str = "", notes: str = "",
              created_by: str = "", shoots_dir: str | Path = "shoots") -> dict:
    try:
        d = date.fromisoformat(shoot_date)
    except ValueError:
        return {"error": f"shoot_date must be YYYY-MM-DD, got {shoot_date!r}"}
    slug = re.sub(r"[^A-Za-z0-9]+", "-", title).strip("-")[:60] or "Shoot"
    folder = Path(shoots_dir) / f"{d.isoformat()}_{slug}"
    for sub in SHOOT_SUBFOLDERS:
        (folder / sub).mkdir(parents=True, exist_ok=True)
    conn = inv_of(inv).conn
    cur = conn.execute(
        "INSERT INTO shoots (title, shoot_date, location, crew, notes, folder, created_by, ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (title, d.isoformat(), location, crew, notes, str(folder), created_by, now()))
    conn.commit()
    shoot_id = cur.lastrowid
    (folder / "04_Docs" / "shoot_notes.md").write_text(
        f"# {title}\n\n- Shoot ID: {shoot_id}\n- Date: {d.isoformat()}\n- Location: {location or 'TBD'}\n"
        f"- Crew: {crew or 'TBD'}\n- Logged by: {created_by or 'unknown'}\n\n## Notes\n\n{notes or '(none yet)'}\n")
    return {"shoot_id": shoot_id, "folder": str(folder), "subfolders": SHOOT_SUBFOLDERS}


# JSON schemas the model sees (Ollama / OpenAI tool format)
TOOL_SPECS = [
    {"type": "function", "function": {
        "name": "search_assets", "description": "Look up gear by tag, name, nickname or category. Use before acting when unsure which item is meant.",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "check_out", "description": "Check gear OUT to a person (they are taking it).",
        "parameters": {"type": "object", "properties": {
            "items": {"type": "array", "items": {"type": "string"}, "description": "Each item as the user named it, or its tag"},
            "person": {"type": "string", "description": "Who is taking the gear. Default to the Slack user sending the message."},
            "shoot_id": {"type": "integer", "description": "Optional shoot ID from log_shoot"},
            "due": {"type": "string", "description": "When it comes back, in the person's words ('friday', 'tomorrow'). Omit if they didn't say."},
            "note": {"type": "string"}}, "required": ["items", "person"]}}},
    {"type": "function", "function": {
        "name": "check_in", "description": "Check gear back IN (returned).",
        "parameters": {"type": "object", "properties": {
            "items": {"type": "array", "items": {"type": "string"}},
            "person": {"type": "string", "description": "Who is returning it. Default to the Slack user."},
            "note": {"type": "string", "description": "Condition notes, e.g. 'battery door loose'"}}, "required": ["items", "person"]}}},
    {"type": "function", "function": {
        "name": "reserve", "description": "Reserve gear for a FUTURE day ('I need a tripod on Friday'). Picks a unit that is free then.",
        "parameters": {"type": "object", "properties": {
            "items": {"type": "array", "items": {"type": "string"}, "description": "Each item as the user named it"},
            "person": {"type": "string", "description": "Who it is for. Default to the Slack user."},
            "start": {"type": "string", "description": "The day, in the person's words: 'friday', 'next tuesday', 'dec 4'"},
            "end": {"type": "string", "description": "Last day, only for multi-day bookings ('friday to monday')"},
            "note": {"type": "string"}}, "required": ["items", "person", "start"]}}},
    {"type": "function", "function": {
        "name": "cancel_reservation", "description": "Cancel the person's reservation(s). items empty or ['all'] cancels all of theirs.",
        "parameters": {"type": "object", "properties": {
            "items": {"type": "array", "items": {"type": "string"}}, "person": {"type": "string"}}, "required": ["person"]}}},
    {"type": "function", "function": {
        "name": "list_reservations", "description": "List upcoming reservations, for one person or (person empty) everyone.",
        "parameters": {"type": "object", "properties": {"person": {"type": "string"}}}}},
    {"type": "function", "function": {
        "name": "keep_longer", "description": "Push back the return date on gear the person already has out ('keep the FX6 until Monday').",
        "parameters": {"type": "object", "properties": {
            "items": {"type": "array", "items": {"type": "string"}}, "person": {"type": "string"},
            "until": {"type": "string", "description": "New return day, in the person's words"}}, "required": ["items", "person", "until"]}}},
    {"type": "function", "function": {
        "name": "who_has", "description": "Show who has gear out. Give a query for one item, or leave empty for everything that is out.",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}}}}},
    {"type": "function", "function": {
        "name": "log_shoot", "description": "Log a shoot and create its standard folder (Footage, Audio, Stills, Docs) with a notes file.",
        "parameters": {"type": "object", "properties": {
            "title": {"type": "string"}, "shoot_date": {"type": "string", "description": "YYYY-MM-DD"},
            "location": {"type": "string"}, "crew": {"type": "string"}, "notes": {"type": "string"}},
            "required": ["title", "shoot_date"]}}},
]
