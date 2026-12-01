"""A small tool-calling loop over a local model served by Ollama (stdlib only)."""
from __future__ import annotations

import json
import os
import threading
import urllib.request
from datetime import date
from pathlib import Path

from . import tools
from .inventory import Inventory, SQLiteInventory

WRITE_TOOLS = {"check_out", "check_in"}

SYSTEM = """You are Gear Desk, the equipment desk for a small video production team, working inside Slack.
Today is {today}. The person messaging you is {user}.

Rules:
- Use the tools for every check-out, check-in, lookup and shoot log. Never claim something was done unless a tool result says so.
- When someone asks for one of several identical items ("a crucial ssd", "any of them"), call check_out with the item words; the tool picks a free unit and says which tag. Never ask them to pick between identical units.
- If the person does not name someone else, the gear is for them: use "{user}" as the person.
- If a tool reports "ambiguous" (different models match), reply with a short question that lists every candidate by tag and name. If it reports "no matching asset", say so. Do not guess.
- If gear is already out, say who has it.
- Only pass shoot_id when a log_shoot result gave you one.
- Convert relative dates ("tomorrow", "Friday") to YYYY-MM-DD before calling log_shoot.
- When a tool result has a "summary", base your reply on it; do not contradict it.
- Reply in one to three short lines, listing gear by tag and name. No preamble."""


class Agent:
    def __init__(self, conn, model: str | None = None, host: str | None = None,
                 shoots_dir: str | Path = "shoots", max_steps: int = 6, inventory: Inventory | None = None):
        self.conn = conn
        self.inv = inventory or SQLiteInventory(conn)
        self.model = model or os.environ.get("GEARDESK_MODEL", "llama3.1:8b")
        self.host = (host or os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434")).rstrip("/")
        self.shoots_dir = shoots_dir
        self.max_steps = max_steps
        self._lock = threading.Lock()  # one request at a time against the shared SQLite connection

    def _chat(self, messages: list[dict]) -> dict:
        body = json.dumps({"model": self.model, "messages": messages, "tools": tools.TOOL_SPECS,
                           "stream": False, "options": {"temperature": 0}}).encode()
        req = urllib.request.Request(f"{self.host}/api/chat", data=body, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=180) as r:
            return json.load(r)["message"]

    def _run_tool(self, name: str, args: dict, user: str) -> dict:
        try:
            if name == "search_assets":
                return tools.search_assets(self.inv, args.get("query", ""))
            if name == "check_out":
                return tools.check_out(self.inv, args.get("items") or [], args.get("person") or user,
                                       args.get("shoot_id"), args.get("note", ""))
            if name == "check_in":
                return tools.check_in(self.inv, args.get("items") or [], args.get("person") or user, args.get("note", ""))
            if name == "who_has":
                return tools.who_has(self.inv, args.get("query", ""))
            if name == "log_shoot":
                return tools.log_shoot(self.inv, args.get("title", ""), args.get("shoot_date", ""), args.get("location", ""),
                                       args.get("crew", ""), args.get("notes", ""), created_by=user, shoots_dir=self.shoots_dir)
            return {"error": f"unknown tool {name}"}
        except Exception as e:  # surface errors to the model instead of crashing the bot
            return {"error": f"{type(e).__name__}: {e}"}

    def handle(self, text: str, user: str, today: date | None = None) -> tuple[str, list[dict]]:
        """Return (reply, trace). trace lists each tool call with its args and result, for logs and evals."""
        with self._lock:
            return self._handle(text, user, today)

    def _handle(self, text: str, user: str, today: date | None = None) -> tuple[str, list[dict]]:
        messages = [{"role": "system", "content": SYSTEM.format(today=(today or date.today()).isoformat(), user=user)},
                    {"role": "user", "content": text}]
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
                result = self._run_tool(fn["name"], args, user)
                trace.append({"tool": fn["name"], "args": args, "result": result})
                messages.append({"role": "tool", "content": json.dumps(result)})
        return "Sorry, I got stuck on that one. Try rephrasing, or name the gear by tag.", trace
