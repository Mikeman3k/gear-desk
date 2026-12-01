"""Slack front end (Socket Mode: no public URL needed).

Run:  python -m gear_desk.slack_app
Needs SLACK_BOT_TOKEN (xoxb-...) and SLACK_APP_TOKEN (xapp-...) in the environment or a .env file.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path

from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler

from .agent import Agent
from .db import connect
from .inventory import from_env
from .schedule import run_reminders


def load_dotenv(path: str = ".env") -> None:
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def use_certifi_bundle() -> None:
    """python.org builds on macOS ship without system root certificates; point SSL at certifi's bundle."""
    try:
        import certifi
    except ImportError:
        return
    os.environ.setdefault("SSL_CERT_FILE", certifi.where())


def main() -> None:
    load_dotenv()
    use_certifi_bundle()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    conn = connect(os.environ.get("GEARDESK_DB", "gear_desk.db"))
    inventory = from_env(conn)
    logging.info("inventory backend: %s%s", type(inventory).__name__,
                 f" ({os.environ.get('ASSETTIGER_MODE', 'sandbox')} mode)" if "AssetTiger" in type(inventory).__name__ else "")
    agent = Agent(conn, shoots_dir=os.environ.get("GEARDESK_SHOOTS_DIR", "shoots"), inventory=inventory)
    app = App(token=os.environ["SLACK_BOT_TOKEN"])
    names: dict[str, str] = {}

    def display_name(client, user_id: str) -> str:
        if user_id not in names:
            u = client.users_info(user=user_id)["user"]
            names[user_id] = u["profile"].get("display_name") or u.get("real_name") or u["name"]
        return names[user_id]

    def respond(event, client, say):
        text = re.sub(r"<@[A-Z0-9]+>", "", event.get("text", "")).strip()
        if not text:
            return
        user = display_name(client, event["user"])
        reply, trace = agent.handle(text, user, user_id=event["user"])
        logging.info("user=%s text=%r tools=%s", user, text, [t["tool"] for t in trace])
        for t in trace:
            if isinstance(t["result"], dict) and t["result"].get("error"):
                logging.warning("tool %s error: %s", t["tool"], t["result"]["error"])
        say(text=reply or "Done.", thread_ts=event.get("thread_ts") or event["ts"])

    @app.event("app_mention")
    def on_mention(event, client, say):
        respond(event, client, say)

    @app.event("message")
    def on_dm(event, client, say):
        # Only answer direct messages here; channel messages need an @mention.
        if event.get("channel_type") == "im" and not event.get("bot_id") and not event.get("subtype"):
            respond(event, client, say)

    def reminder_loop():
        """Every few minutes: send any due reminders as DMs (overdue gear, reservations)."""
        every = int(os.environ.get("GEARDESK_REMINDER_SECONDS", "300"))
        while True:
            try:
                with agent._lock:
                    msgs = run_reminders(inventory, datetime.now())
                for user_id, text in msgs:
                    app.client.chat_postMessage(channel=user_id, text=text)
                    logging.info("reminder to %s: %s", user_id, text)
            except Exception:
                logging.exception("reminder pass failed")
            time.sleep(every)

    if os.environ.get("GEARDESK_REMINDERS", "on").lower() != "off":
        threading.Thread(target=reminder_loop, daemon=True, name="reminders").start()
    SocketModeHandler(app, os.environ["SLACK_APP_TOKEN"]).start()


if __name__ == "__main__":
    main()
