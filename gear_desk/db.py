"""SQLite storage for assets, people, transactions and shoots."""
from __future__ import annotations

import csv
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS assets (
    tag TEXT PRIMARY KEY,            -- barcode / asset tag, e.g. GD-0001
    name TEXT NOT NULL,              -- e.g. Sony FX6
    category TEXT NOT NULL DEFAULT '',
    aliases TEXT NOT NULL DEFAULT '',-- comma-separated nicknames crews use
    status TEXT NOT NULL DEFAULT 'in' CHECK (status IN ('in', 'out', 'repair')),
    holder TEXT,                     -- person who has it when out
    shoot_id INTEGER REFERENCES shoots(id)
);
CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tag TEXT NOT NULL REFERENCES assets(tag),
    action TEXT NOT NULL CHECK (action IN ('out', 'in')),
    person TEXT NOT NULL,
    shoot_id INTEGER REFERENCES shoots(id),
    note TEXT NOT NULL DEFAULT '',
    ts TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bookings (   -- reservations made through Gear Desk
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tag TEXT NOT NULL,
    person TEXT NOT NULL,
    slack_user TEXT,                 -- who to message about it
    start TEXT NOT NULL,             -- YYYY-MM-DD
    end TEXT NOT NULL,               -- YYYY-MM-DD, inclusive
    note TEXT NOT NULL DEFAULT '',
    ext_id TEXT,                     -- reservation id in the external inventory (AssetTiger), if any
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'cancelled', 'done')),
    ts TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS loans (      -- check-outs made through Gear Desk, for due dates and reminders
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tag TEXT NOT NULL,
    person TEXT NOT NULL,
    slack_user TEXT,
    due TEXT NOT NULL,               -- YYYY-MM-DD: back by the end of this day
    out_ts TEXT NOT NULL,
    returned_ts TEXT
);
CREATE TABLE IF NOT EXISTS reminders_sent (key TEXT PRIMARY KEY, ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS shoots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    shoot_date TEXT NOT NULL,        -- YYYY-MM-DD
    location TEXT NOT NULL DEFAULT '',
    crew TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    folder TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '',
    ts TEXT NOT NULL
);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(path: str | Path) -> sqlite3.Connection:
    # Slack Bolt answers events on worker threads; one shared connection is fine behind the agent's lock.
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    return conn


def load_inventory_csv(conn: sqlite3.Connection, csv_path: str | Path) -> int:
    """Load assets from a CSV with columns tag,name,category,aliases. Existing tags are updated."""
    n = 0
    with open(csv_path, newline="") as f:
        for row in csv.DictReader(f):
            conn.execute(
                "INSERT INTO assets (tag, name, category, aliases) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(tag) DO UPDATE SET name=excluded.name, category=excluded.category, aliases=excluded.aliases",
                (row["tag"].strip(), row["name"].strip(), row.get("category", "").strip(), row.get("aliases", "").strip()),
            )
            n += 1
    conn.commit()
    return n
