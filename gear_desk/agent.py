"""A small tool-calling loop over a local model served by Ollama (stdlib only)."""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
import urllib.request
from datetime import date
from pathlib import Path

from . import schedule, tools
from .inventory import Inventory, SQLiteInventory

WRITE_TOOLS = {"check_out", "check_in", "reserve", "cancel_reservation", "keep_longer", "list_reservations",
               "report_damage", "mark_fixed", "desk_summary", "usage_report", "log_shoot"}
DAMAGE_WORDS = ("broken", "broke", "cracked", "damaged", "loose", "not working", "doesn't work", "won't", "dead", "bent", "busted", "smashed", "shattered", "fried")

SYSTEM = """You are Gear Desk, the equipment desk for a small video production team, working inside Slack.
Today is {today}. The person messaging you is {user}.

Rules:
- Use the tools for every check-out, check-in, lookup and shoot log. Never claim something was done unless a tool result says so.
- When someone asks for one of several identical items ("a crucial ssd", "any of them"), call check_out with the item words; the tool picks a free unit and says which tag. Never ask them to pick between identical units.
- If the person does not name someone else, the gear is for them: use "{user}" as the person.
- If a tool reports "ambiguous" (different models match), reply with a short question that lists every candidate by tag and name. If it reports "no matching asset", say so. Do not guess.
- If gear is already out, say who has it.
- "Who has X?" or "what's out?" -> who_has. desk_summary is only for an overview of the whole desk ("how does the desk look today?").
- Taking gear now -> check_out. Wanting gear on a LATER day ("I want a tripod on Friday", "need the FX6 next Tuesday") -> reserve. Never check_out for a future day.
- For reserve, check_out "due" and keep_longer, pass days exactly as the person said them ("friday", "next tuesday"); the tools work out the dates.
- Kits ("the FX6 kit", "audio kit") are named bundles: pass the kit name as one item. To leave a piece out, use "without".
- When gear comes back damaged or not working, call check_in with that item in "damaged" and the problem in "note". Gear found broken on the shelf: report_damage. Repaired: mark_fixed.
- When a returned kit is missing a piece, call check_in with the kit and the piece in "missing".
- Logging a shoot that names gear ("log the chef shoot Thursday, we need the FX6 kit"): log_shoot with "gear"; it reserves the gear for the shoot.
- Earlier messages in the conversation are context. A follow-up ("the first one", "any of them", "make it Monday", "yes") refers to the request before it: repeat that action with the detail filled in.
- Only pass shoot_id when a log_shoot result gave you one.
- When a tool result has a "summary", base your reply on it; do not contradict it.
- Reply in one to three short lines, listing gear by tag and name. No preamble."""


class Agent:
    def __init__(self, conn, model: str | None = None, host: str | None = None,
                 shoots_dir: str | Path = "shoots", max_steps: int = 6, inventory: Inventory | None = None,
                 confirm_min: int | None = None):
        self.conn = conn
        self.inv = inventory or SQLiteInventory(conn)
        self.model = model or os.environ.get("GEARDESK_MODEL", "llama3.1:8b")
        self.host = (host or os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434")).rstrip("/")
        self.shoots_dir = shoots_dir
        self.max_steps = max_steps
        self._lock = threading.Lock()  # one request at a time against the shared SQLite connection
        # Check-outs of this many items or more wait for a Confirm button (Slack only; None = never ask).
        self.confirm_min = confirm_min
        self.pending: dict[str, dict] = {}

    def _chat(self, messages: list[dict]) -> dict:
        body = json.dumps({"model": self.model, "messages": messages, "tools": tools.TOOL_SPECS,
                           "stream": False, "options": {"temperature": 0}}).encode()
        req = urllib.request.Request(f"{self.host}/api/chat", data=body, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=180) as r:
            return json.load(r)["message"]

    def _no_invented_kits(self, args: dict, text: str) -> dict:
        """The model sometimes turns "the FX6" into "the FX6 kit". A kit only counts if the person said
        "kit" (or the kit's own alias); otherwise the kit words are dropped and the item is the asset."""
        low = (text or "").lower()
        for key in ("items", "without", "missing", "damaged", "gear"):
            if not args.get(key):
                continue
            fixed = []
            for it in tools.clean_items(args[key]):
                kit = tools.find_kit(self.conn, it)
                if kit:
                    aliases = [kit["name"], *[x for r in self.conn.execute("SELECT aliases FROM kits WHERE name=?", (kit["name"],))
                                              for x in r["aliases"].split(",") if x]]
                    said = any(w in low for w in tools.KIT_WORDS) or any(al.lower() in low for al in aliases)
                    if not said:
                        it = " ".join(w for w in it.split() if w.lower() not in tools.KIT_WORDS)
                fixed.append(it)
            args[key] = fixed
        return args

    def _run_tool(self, name: str, args: dict, user: str, user_id: str | None = None, today: date | None = None,
                  text: str | None = None) -> dict:
        today = today or date.today()
        if text is not None:
            args = self._no_invented_kits(dict(args), text)
        try:
            if name == "reserve":
                return schedule.reserve(self.inv, args.get("items") or [], args.get("person") or user, args.get("start"),
                                        args.get("end"), args.get("note", ""), slack_user=user_id, today=today)
            if name == "cancel_reservation":
                return schedule.cancel_reservation(self.inv, args.get("items") or [], args.get("person") or user, today=today)
            if name == "list_reservations":
                return schedule.list_reservations(self.inv, args.get("person") or "", today=today)
            if name == "keep_longer":
                return schedule.keep_longer(self.inv, args.get("items") or [], args.get("person") or user, args.get("until"), today=today)
            if name == "search_assets":
                return tools.search_assets(self.inv, args.get("query", ""))
            if name == "check_out":
                kw = dict(items=args.get("items") or [], person=args.get("person") or user, shoot_id=args.get("shoot_id"),
                          note=args.get("note", ""), due=args.get("due"), slack_user=user_id, today=today,
                          without=args.get("without"))
                if self.confirm_min:
                    plan = tools.check_out(self.inv, dry_run=True, **kw)
                    if len(plan.get("planned", [])) >= self.confirm_min:
                        pid = uuid.uuid4().hex[:12]
                        kw.update(items=plan["planned"], without=None)
                        self.pending[pid] = {"kw": kw, "ts": time.time(), "user_id": user_id}
                        return {"summary": plan["summary"] + " Confirm with the button below.", "confirm": pid,
                                "planned_names": plan["planned_names"]}
                return tools.check_out(self.inv, **kw)
            if name == "check_in":
                person = args.get("person") or user
                note = args.get("note", "") or ""
                r = tools.check_in(self.inv, args.get("items") or [], person, note, missing=args.get("missing"))
                damaged = tools.clean_items(args.get("damaged") or [])
                if not damaged and len(r["checked_in"]) == 1 and any(w in note.lower() for w in DAMAGE_WORDS):
                    damaged = [r["checked_in"][0].split()[0]]  # the note says it's broken: treat the item as damaged
                if damaged and r["checked_in"]:
                    returned = {x.split()[0] for x in r["checked_in"]}
                    hit = [d for d in damaged if d in returned or any(h["tag"] in returned for h in tools.find_assets(self.inv, d, 50))]
                    tags = [d if d in returned else next(h["tag"] for h in tools.find_assets(self.inv, d, 50) if h["tag"] in returned)
                            for d in hit]
                    if tags:
                        d = schedule.report_damage(self.inv, tags, note or "reported damaged on return", person, today=today)
                        r["summary"] += " " + d["summary"]
                        r["notify"] = r.get("notify", []) + d.get("notify", [])
                return r
            if name == "report_damage":
                return schedule.report_damage(self.inv, args.get("items") or [], args.get("note", "") or "reported damaged",
                                              args.get("person") or user, today=today)
            if name == "mark_fixed":
                return schedule.mark_fixed(self.inv, args.get("items") or [], user)
            if name == "desk_summary":
                return {"summary": schedule.digest(self.inv, today)}
            if name == "usage_report":
                return schedule.usage_report(self.inv, int(args.get("days") or 90), today=today)
            if name == "who_has":
                return tools.who_has(self.inv, args.get("query", ""))
            if name == "log_shoot":
                r = tools.log_shoot(self.inv, args.get("title", ""), args.get("shoot_date", ""), args.get("location", ""),
                                    args.get("crew", ""), args.get("notes", ""), created_by=user, shoots_dir=self.shoots_dir,
                                    today=today)
                gear = tools.clean_items(args.get("gear") or [])
                if gear and r.get("shoot_id"):
                    b = schedule.book_shoot_gear(self.inv, r["shoot_id"], gear, user, args.get("shoot_date"),
                                                 args.get("end_date"), slack_user=user_id, today=today)
                    r["gear_reservation"] = b["summary"]
                    r["summary"] = r.get("summary", "") + " " + b["summary"]
                return r
            return {"error": f"unknown tool {name}"}
        except Exception as e:  # surface errors to the model instead of crashing the bot
            return {"error": f"{type(e).__name__}: {e}"}

    def handle(self, text: str, user: str, today: date | None = None, user_id: str | None = None,
               history: list[dict] | None = None) -> tuple[str, list[dict]]:
        """Return (reply, trace). trace lists each tool call with its args and result, for logs and evals.
        user_id (the Slack user ID) is where reminders about this request get sent. history: earlier
        messages in the same Slack thread, as [{"role": "user"|"assistant", "content": ...}], oldest first."""
        with self._lock:
            return self._handle(text, user, today, user_id, history)

    def confirm(self, pid: str, user_id: str | None = None) -> str:
        """Run a check-out that was waiting for its Confirm button."""
        with self._lock:
            p = self.pending.pop(pid, None)
            if not p or time.time() - p["ts"] > 30 * 60:
                return "That request expired. Ask again and I'll check what's free now."
            if user_id and p["user_id"] and user_id != p["user_id"]:
                self.pending[pid] = p
                return "Only the person who asked can confirm this check-out."
            return tools.check_out(self.inv, **p["kw"])["summary"]

    def cancel(self, pid: str) -> str:
        self.pending.pop(pid, None)
        return "Cancelled. Nothing was checked out."

    def _handle(self, text: str, user: str, today: date | None = None, user_id: str | None = None,
                history: list[dict] | None = None) -> tuple[str, list[dict]]:
        messages = [{"role": "system", "content": SYSTEM.format(today=(today or date.today()).strftime("%A %Y-%m-%d"), user=user)}]
        for h in (history or [])[-8:]:
            if h.get("content"):
                messages.append({"role": "assistant" if h["role"] == "assistant" else "user", "content": h["content"][:1500]})
        messages.append({"role": "user", "content": text})
        trace: list[dict] = []
        for _ in range(self.max_steps):
            msg = self._chat(messages)
            calls = msg.get("tool_calls") or []
            messages.append(msg)
            if not calls:
                # For writes, the reply is built from what the database actually did, not from the model's wording.
                writes = [t["result"]["summary"] for t in trace
                          if t["tool"] in WRITE_TOOLS and isinstance(t["result"], dict) and t["result"].get("summary")]
                if writes:
                    return " ".join(writes), trace
                return (msg.get("content") or "").strip(), trace
            for c in calls:
                fn = c["function"]
                args = fn.get("arguments") or {}
                if isinstance(args, str):
                    args = json.loads(args or "{}")
                key = (fn["name"], json.dumps(args, sort_keys=True))
                prev = next((t for t in trace if (t["tool"], json.dumps(t["args"], sort_keys=True)) == key), None)
                if prev:  # the model repeated a call it already made this turn: don't run it twice
                    messages.append({"role": "tool", "content": json.dumps({"note": "already done", **prev["result"]})})
                    continue
                result = self._run_tool(fn["name"], args, user, user_id, today, text=text)
                trace.append({"tool": fn["name"], "args": args, "result": result})
                messages.append({"role": "tool", "content": json.dumps(result)})
        return "Sorry, I got stuck on that one. Try rephrasing, or name the gear by tag.", trace
