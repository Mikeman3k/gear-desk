"""Run the agent against scripted Slack-style requests and score what it DID, not what it said.

Each case starts from a fresh copy of the sample inventory. A case passes when the database ends up
in the expected state, nothing was written when nothing should be, and the reply names what it must.

    python evals/run_evals.py            # uses GEARDESK_MODEL or llama3.1:8b
    python evals/run_evals.py --model qwen2.5:7b --out evals/results.json
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gear_desk import schedule, tools  # noqa: E402
from gear_desk.agent import Agent  # noqa: E402
from gear_desk.db import connect, load_inventory_csv, load_kits  # noqa: E402
from gear_desk import photo  # noqa: E402

TODAY = date(2026, 12, 1)


def run_case(case: dict, model: str | None) -> dict:
    conn = connect(":memory:")
    load_inventory_csv(conn, ROOT / "data" / "sample_inventory.csv")
    load_kits(conn, ROOT / "data" / "kits.json")
    for action, tag, person, *rest in case.get("setup", []):
        if action == "reserve":
            schedule.reserve(conn, [tag], person, rest[0], today=TODAY)
        elif action == "repair":
            schedule.report_damage(conn, [tag], "setup", person, today=TODAY)
        elif action == "out":
            tools.check_out(conn, [tag], person, today=TODAY)
        else:
            tools.check_in(conn, [tag], person)
    tx_before = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
    with tempfile.TemporaryDirectory() as tmp:
        agent = Agent(conn, model=model, shoots_dir=tmp)
        t0 = time.time()
        text = case["text"]
        if case.get("photo_tags"):  # what the Slack app adds after reading a barcode photo
            rows = {r["tag"]: r for r in tools.inv_of(conn).rows()}
            text = photo.annotate(text, [rows[t] for t in case["photo_tags"]], [])
        reply, trace = agent.handle(text, case["user"], today=TODAY, history=case.get("history"))
        secs = round(time.time() - t0, 1)
        fails = []
        for tag, (status, holder) in case.get("expect_state", {}).items():
            row = conn.execute("SELECT status, holder FROM assets WHERE tag=?", (tag,)).fetchone()
            if (row["status"], row["holder"]) != (status, holder):
                fails.append(f"{tag}: expected {status}/{holder}, got {row['status']}/{row['holder']}")
        if case.get("expect_no_writes"):
            if conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] != tx_before:
                fails.append("wrote a transaction when none was expected")
        for word in case.get("expect_reply_mentions", []):
            if word.lower() not in reply.lower():
                fails.append(f"reply does not mention {word!r}")
        for phrase in case.get("expect_reply_excludes", []):
            if phrase.lower() in reply.lower():
                fails.append(f"reply wrongly says {phrase!r}")
        if "expect_bookings" in case:  # [[tag, person, start], ...] = exactly the active reservations
            got = sorted([b["tag"], b["person"], b["start"]] for b in
                         conn.execute("SELECT * FROM bookings WHERE status='active'"))
            if got != sorted(case["expect_bookings"]):
                fails.append(f"bookings {got} != {sorted(case['expect_bookings'])}")
        for tag, due in case.get("expect_due", {}).items():
            l = conn.execute("SELECT due FROM loans WHERE tag=? AND returned_ts IS NULL", (tag,)).fetchone()
            if not l or l["due"] != due:
                fails.append(f"{tag} due {l['due'] if l else None} != {due}")
        for tag in case.get("expect_repair", []):
            if conn.execute("SELECT status FROM assets WHERE tag=?", (tag,)).fetchone()["status"] != "repair":
                fails.append(f"{tag} not marked for repair")
        if "expect_shoot" in case:
            s = conn.execute("SELECT * FROM shoots").fetchone()
            exp = case["expect_shoot"]
            if not s:
                fails.append("no shoot logged")
            else:
                if s["shoot_date"] != exp["shoot_date"]:
                    fails.append(f"shoot_date {s['shoot_date']} != {exp['shoot_date']}")
                if exp.get("location_contains", "").lower() not in s["location"].lower():
                    fails.append(f"location {s['location']!r}")
    return {"id": case["id"], "pass": not fails, "fails": fails, "reply": reply,
            "tools": [t["tool"] for t in trace], "trace": trace, "seconds": secs}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model")
    ap.add_argument("--out")
    ap.add_argument("--only", help="comma-separated case ids")
    a = ap.parse_args()
    ap_only = a.only.split(",") if a.only else None
    cases = [json.loads(l) for l in (ROOT / "evals" / "cases.jsonl").read_text().splitlines() if l.strip()]
    if ap_only:
        cases = [c for c in cases if c["id"] in ap_only]
    results = []
    for c in cases:
        r = run_case(c, a.model)
        results.append(r)
        print(f"{'PASS' if r['pass'] else 'FAIL'}  {r['id']:<18} {r['seconds']:>5}s  tools={r['tools']}"
              + ("" if r["pass"] else f"\n      {'; '.join(r['fails'])}\n      reply: {r['reply'][:160]!r}"))
    n = sum(r["pass"] for r in results)
    print(f"\n{n}/{len(results)} passed")
    if a.out:
        Path(a.out).write_text(json.dumps({"model": a.model, "passed": n, "total": len(results), "results": results}, indent=2))


if __name__ == "__main__":
    main()
