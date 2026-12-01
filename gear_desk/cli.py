"""Try the agent in a terminal without Slack:  python -m gear_desk.cli --user Mike"""
import argparse
import os

from .agent import Agent
from .db import connect, load_inventory_csv, load_kits
from .inventory import from_env


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--user", default="Mike")
    ap.add_argument("--db", default=os.environ.get("GEARDESK_DB", "gear_desk.db"))
    ap.add_argument("--load", help="CSV of assets to load first (tag,name,category,aliases)")
    a = ap.parse_args()
    conn = connect(a.db)
    if a.load:
        print(f"loaded {load_inventory_csv(conn, a.load)} assets")
    inv = from_env(conn)
    kits = os.environ.get("GEARDESK_KITS") or ("data/kits.local.json" if os.path.exists("data/kits.local.json") else
                                               "data/kits.json" if os.environ.get("GEARDESK_BACKEND", "sqlite") == "sqlite" else None)
    if kits and os.path.exists(kits):
        load_kits(conn, kits, {r["tag"] for r in inv.rows()})
    agent = Agent(conn, inventory=inv)
    history = []
    print("Gear Desk. Type a request (Ctrl-D to quit).")
    while True:
        try:
            text = input("> ")
        except EOFError:
            break
        reply, trace = agent.handle(text, a.user, history=history)
        history += [{"role": "user", "content": text}, {"role": "assistant", "content": reply}]
        for t in trace:
            print(f"  [{t['tool']}] {t['args']}")
        print(reply)


if __name__ == "__main__":
    main()
