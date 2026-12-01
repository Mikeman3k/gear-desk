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
from .db import connect, load_kits
from . import photo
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


def _kits_file(backend: str) -> str | None:
    """Real kits live in data/kits.local.json (gitignored); the sample kits only fit the sample inventory."""
    p = os.environ.get("GEARDESK_KITS") or ("data/kits.local.json" if Path("data/kits.local.json").exists() else None)
    return p or ("data/kits.json" if backend == "sqlite" else None)


def main() -> None:
    load_dotenv()
    use_certifi_bundle()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    conn = connect(os.environ.get("GEARDESK_DB", "gear_desk.db"))
    inventory = from_env(conn)
    backend = os.environ.get("GEARDESK_BACKEND", "sqlite").lower()
    logging.info("inventory backend: %s%s", type(inventory).__name__,
                 f" ({os.environ.get('ASSETTIGER_MODE', 'sandbox')} mode)" if "AssetTiger" in type(inventory).__name__ else "")
    kits = _kits_file(backend)
    if kits:
        skipped = load_kits(conn, kits, {r["tag"] for r in inventory.rows()})
        logging.info("kits loaded from %s%s", kits, f"; tags not in the inventory, skipped: {skipped}" if skipped else "")
    agent = Agent(conn, shoots_dir=os.environ.get("GEARDESK_SHOOTS_DIR", "shoots"), inventory=inventory,
                  confirm_min=int(os.environ.get("GEARDESK_CONFIRM_MIN", "5")) or None)
    manager = os.environ.get("GEARDESK_MANAGER")          # Slack user or channel ID for damage reports etc.
    digest_channel = os.environ.get("GEARDESK_DIGEST_CHANNEL")
    app = App(token=os.environ["SLACK_BOT_TOKEN"])
    names: dict[str, str] = {}
    bot_id = app.client.auth_test()["user_id"]

    def display_name(client, user_id: str) -> str:
        if user_id not in names:
            u = client.users_info(user=user_id)["user"]
            names[user_id] = u["profile"].get("display_name") or u.get("real_name") or u["name"]
        return names[user_id]

    def clean(text: str) -> str:
        return re.sub(r"<@[A-Z0-9]+>", "", text or "").strip()

    def thread_history(client, event) -> list[dict]:
        """Earlier messages in this thread (or, in a DM, the last few minutes), so follow-ups make sense."""
        try:
            if event.get("thread_ts"):
                msgs = client.conversations_replies(channel=event["channel"], ts=event["thread_ts"], limit=20)["messages"]
            elif event.get("channel_type") == "im":
                msgs = list(reversed(client.conversations_history(channel=event["channel"], limit=8,
                                                                  oldest=str(float(event["ts"]) - 900))["messages"]))
            else:
                return []
        except Exception:
            logging.exception("could not read thread history")
            return []
        out = []
        for m in msgs:
            if m.get("ts") == event["ts"]:
                continue
            mine = m.get("user") == bot_id or m.get("bot_id")
            if mine or m.get("user") == event.get("user"):
                out.append({"role": "assistant" if mine else "user", "content": clean(m.get("text", ""))})
        return out[-8:]

    def photo_note(client, event, text: str) -> tuple[str, str | None]:
        """If the message has a photo, read any asset-tag barcode in it. Returns (text for the model, early reply)."""
        files = [f for f in event.get("files", []) if (f.get("mimetype") or "").startswith("image/")]
        if not files:
            return text, None
        if not photo.available():
            return text, "I can't read photos on this setup (zxing-cpp isn't installed). Type the tag number instead."
        codes = []
        for f in files[:4]:
            try:
                r = requests_get(f["url_private_download"], os.environ["SLACK_BOT_TOKEN"])
                codes += [c for c in photo.read_codes(r) if c not in codes]
            except Exception:
                logging.exception("could not read photo %s", f.get("id"))
        if not codes:
            return text, "I couldn't find a barcode in that photo. Try again closer to the sticker, or type the tag number."
        assets, unknown = photo.match_tags(codes, inventory.rows())
        logging.info("photo barcodes %s -> %s", codes, [a["tag"] for a in assets])
        if not assets:
            return text, f"I read the barcode {', '.join(unknown)}, but no gear has that tag."
        return photo.annotate(text or "What is this?", assets, unknown), None

    def send_notices(client, trace):
        for t in trace:
            for n in (t["result"].get("notify", []) if isinstance(t["result"], dict) else []):
                to = manager if n["to"] == "manager" else n["to"]
                if to:
                    client.chat_postMessage(channel=to, text=n["text"])

    def respond(event, client, say):
        text = clean(event.get("text", ""))
        text, early = photo_note(client, event, text)
        thread = event.get("thread_ts") or event["ts"]
        if early:
            say(text=early, thread_ts=thread)
            return
        if not text:
            return
        user = display_name(client, event["user"])
        reply, trace = agent.handle(text, user, user_id=event["user"], history=thread_history(client, event))
        logging.info("user=%s text=%r tools=%s", user, text, [t["tool"] for t in trace])
        for t in trace:
            if isinstance(t["result"], dict) and t["result"].get("error"):
                logging.warning("tool %s error: %s", t["tool"], t["result"]["error"])
        pending = next((t["result"] for t in trace if isinstance(t["result"], dict) and t["result"].get("confirm")), None)
        if pending:
            say(text=reply, thread_ts=thread, blocks=[
                {"type": "section", "text": {"type": "mrkdwn", "text": reply}},
                {"type": "actions", "elements": [
                    {"type": "button", "text": {"type": "plain_text", "text": "Confirm"}, "style": "primary",
                     "action_id": "gd_confirm", "value": pending["confirm"]},
                    {"type": "button", "text": {"type": "plain_text", "text": "Cancel"},
                     "action_id": "gd_cancel", "value": pending["confirm"]}]}])
        else:
            say(text=reply or "Done.", thread_ts=thread)
        send_notices(client, trace)

    @app.action("gd_confirm")
    def on_confirm(ack, body, client):
        ack()
        result = agent.confirm(body["actions"][0]["value"], user_id=body["user"]["id"])
        client.chat_update(channel=body["channel"]["id"], ts=body["message"]["ts"], text=result, blocks=[
            {"type": "section", "text": {"type": "mrkdwn", "text": result}}])

    @app.action("gd_cancel")
    def on_cancel(ack, body, client):
        ack()
        result = agent.cancel(body["actions"][0]["value"])
        client.chat_update(channel=body["channel"]["id"], ts=body["message"]["ts"], text=result, blocks=[
            {"type": "section", "text": {"type": "mrkdwn", "text": result}}])

    @app.event("app_mention")
    def on_mention(event, client, say):
        respond(event, client, say)

    @app.event("message")
    def on_dm(event, client, say):
        # Only answer direct messages here; channel messages need an @mention. Photos arrive as file_share.
        if event.get("channel_type") == "im" and not event.get("bot_id") and event.get("subtype") in (None, "file_share"):
            respond(event, client, say)

    emails: dict[str, str | None] = {}

    def find_slack_user(email: str) -> str | None:
        if email not in emails:
            try:
                emails[email] = app.client.users_lookupByEmail(email=email)["user"]["id"]
            except Exception:
                emails[email] = None  # not in this workspace (or the users:read.email scope is missing)
        return emails[email]

    def reminder_loop():
        """Every few minutes: send any due reminders as DMs (overdue gear, reservations) and the morning summary."""
        every = int(os.environ.get("GEARDESK_REMINDER_SECONDS", "300"))
        remind_all = os.environ.get("GEARDESK_REMIND_ALL", "on").lower() != "off"
        while True:
            try:
                with agent._lock:
                    msgs = run_reminders(inventory, datetime.now(), digest_channel=digest_channel,
                                         find_slack_user=find_slack_user if remind_all else None)
                for user_id, text in msgs:
                    app.client.chat_postMessage(channel=user_id, text=text)
                    logging.info("reminder to %s: %s", user_id, text[:120])
            except Exception:
                logging.exception("reminder pass failed")
            time.sleep(every)

    if os.environ.get("GEARDESK_REMINDERS", "on").lower() != "off":
        threading.Thread(target=reminder_loop, daemon=True, name="reminders").start()
    SocketModeHandler(app, os.environ["SLACK_APP_TOKEN"]).start()


def requests_get(url: str, token: str) -> bytes:
    """Download a Slack file (needs the files:read scope)."""
    import urllib.request
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read()


if __name__ == "__main__":
    main()
