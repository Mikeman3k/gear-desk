"""Try the agent in a terminal without Slack:  python -m gear_desk.cli --user Mike"""
import argparse
import os

from .agent import Agent
from .db import connect, load_inventory_csv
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
    agent = Agent(conn, inventory=from_env(conn))
    print("Gear Desk. Type a request (Ctrl-D to quit).")
    while True:
        try:
            text = input("> ")
        except EOFError:
            break
        reply, trace = agent.handle(text, a.user)
        for t in trace:
            print(f"  [{t['tool']}] {t['args']}")
        print(reply)


if __name__ == "__main__":
    main()
