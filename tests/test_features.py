"""Kits, damage and repairs, confirmations, shoot bookings, reports, photo tags and thread follow-ups.
Sample inventory and sample kits, fake clock (2026-12-01 is a Tuesday), no model needed."""
import io
from datetime import date, datetime
from pathlib import Path

import pytest

from gear_desk import photo, schedule, tools
from gear_desk.agent import Agent
from gear_desk.db import connect, load_inventory_csv, load_kits
from gear_desk.inventory import AssetTigerInventory

from test_assettiger import FakeClient

ROOT = Path(__file__).resolve().parents[1]
TUE = date(2026, 12, 1)


def make():
    c = connect(":memory:")
    load_inventory_csv(c, ROOT / "data" / "sample_inventory.csv")
    load_kits(c, ROOT / "data" / "kits.json")
    return c


def status(c, tag):
    r = c.execute("SELECT status, holder FROM assets WHERE tag=?", (tag,)).fetchone()
    return r["status"], r["holder"]


# ---------------------------------------------------------------- kits

def test_kit_goes_out_complete():
    c = make()
    r = tools.check_out(c, ["fx6 kit"], "Ana", today=TUE)
    assert sorted(x.split()[0] for x in r["checked_out"]) == ["GD-0001", "GD-0004", "GD-0016", "GD-0018"]
    assert tools.find_kit(c, "the FX6 package")["name"] == "FX6 kit"
    assert tools.find_kit(c, "fx6") is None  # the camera alone is not the kit


def test_kit_is_all_or_nothing_and_can_go_without_a_piece():
    c = make()
    tools.check_out(c, ["bpu70"], "Ben", today=TUE)
    r = tools.check_out(c, ["fx6 kit"], "Ana", today=TUE)
    assert r["checked_out"] == [] and "can't go out complete" in r["summary"] and "GD-0018" in r["summary"]
    assert status(c, "GD-0001") == ("in", None)
    r = tools.check_out(c, ["fx6 kit"], "Ana", without=["batteries"], today=TUE)
    assert len(r["checked_out"]) == 3 and status(c, "GD-0018") == ("out", "Ben")


def test_kit_returned_with_a_missing_piece_flags_it():
    c = make()
    tools.check_out(c, ["audio kit"], "Ana", today=TUE)
    r = tools.check_in(c, ["audio kit"], "Ana", missing=["wireless pro"])
    assert len(r["checked_in"]) == 2 and status(c, "GD-0008") == ("out", "Ana")
    assert "flagged as missing" in r["summary"]
    assert r["notify"][0]["to"] == "manager" and "without GD-0008" in r["notify"][0]["text"]


def test_kit_reservation_is_all_or_nothing():
    c = make()
    schedule.reserve(c, ["GD-0012"], "Ben", "friday", today=TUE)
    r = schedule.reserve(c, ["lighting kit"], "Mike", "friday", today=TUE)
    assert r["reserved"] == [] and "Nothing from the kit was reserved" in r["summary"]
    r = schedule.reserve(c, ["lighting kit"], "Mike", "monday", today=TUE)
    assert r["reserved"] and "GD-0010" in r["summary"] and "GD-0012" in r["summary"]
    assert len(schedule.cancel_reservation(c, ["lighting kit"], "Mike", today=TUE)["cancelled"]) == 3


# ---------------------------------------------------------------- damage

def test_returned_damaged_goes_to_repair_and_tells_the_manager():
    c = make()
    tools.check_out(c, ["fx3"], "Ana", today=TUE)
    a = Agent(c)
    r = a._run_tool("check_in", {"items": ["fx3"], "note": "battery door is loose", "damaged": ["fx3"]}, "Ana", today=TUE)
    assert status(c, "GD-0002") == ("repair", None)
    assert "Marked for repair" in r["summary"] and r["notify"][0]["to"] == "manager"
    assert tools.check_out(c, ["fx3"], "Ben", today=TUE)["checked_out"] == []  # out of service


def test_damage_words_in_the_note_count_even_without_the_damaged_field():
    c = make()
    tools.check_out(c, ["fx3"], "Ana", today=TUE)
    Agent(c)._run_tool("check_in", {"items": ["fx3"], "note": "screen is cracked"}, "Ana", today=TUE)
    assert status(c, "GD-0002")[0] == "repair"


def test_damage_moves_reservations_to_a_spare_or_warns():
    c = make()
    schedule.reserve(c, ["GD-0010"], "Mike", "friday", slack_user="U1", today=TUE)
    r = schedule.report_damage(c, ["GD-0010"], "fan rattles", "Ana", today=TUE)
    assert any(n["to"] == "U1" and "moved your reservation" in n["text"] and "GD-0011" in n["text"] for n in r["notify"])
    schedule.reserve(c, ["c70"], "Mike", "friday", slack_user="U1", today=TUE)
    r = schedule.report_damage(c, ["c70"], "won't power on", "Ana", today=TUE)
    assert any(n["to"] == "U1" and "no spare" in n["text"] for n in r["notify"])
    assert schedule.mark_fixed(c, ["c70"], "Mike")["fixed"] == ["GD-0003 Canon C70"]
    assert status(c, "GD-0003") == ("in", None)


def test_assettiger_repair_and_fix_use_the_api():
    inv = AssetTigerInventory(connect(":memory:"), FakeClient())
    schedule.report_damage(inv, ["fx6"], "cracked LCD", "Ana Ruiz", today=TUE)
    assert inv.client.posts[-1][0] == "/assets/11/events/repair/add"
    assert inv.client.posts[-1][1]["notes"] == "cracked LCD"


# ---------------------------------------------------------------- confirmations

def test_big_checkouts_wait_for_confirm():
    c = make()
    a = Agent(c, confirm_min=3)
    r = a._run_tool("check_out", {"items": ["fx6 kit"]}, "Ana", user_id="U9", today=TUE)
    assert r.get("confirm") and "Ready to check out" in r["summary"] and status(c, "GD-0001") == ("in", None)
    assert "Only the person who asked" in a.confirm(r["confirm"], user_id="U2")
    assert a.confirm(r["confirm"], user_id="U9").startswith("Checked out to Ana")
    assert status(c, "GD-0001") == ("out", "Ana")
    small = a._run_tool("check_out", {"items": ["c70"]}, "Ana", user_id="U9", today=TUE)
    assert "confirm" not in small and small["checked_out"]


def test_cancel_writes_nothing():
    c = make()
    a = Agent(c, confirm_min=3)
    r = a._run_tool("check_out", {"items": ["lighting kit"]}, "Ana", today=TUE)
    a.cancel(r["confirm"])
    assert status(c, "GD-0010") == ("in", None) and "expired" in a.confirm(r["confirm"])


# ---------------------------------------------------------------- shoots

def test_logging_a_shoot_with_gear_reserves_it_and_sets_the_due_date(tmp_path):
    c = make()
    a = Agent(c, shoots_dir=tmp_path)
    r = a._run_tool("log_shoot", {"title": "Chef profile", "shoot_date": "thursday", "end_date": "friday",
                                  "gear": ["fx6 kit"]}, "Mike", today=TUE)
    assert "Reserved for Mike, Thu Dec 3 to Fri Dec 4" in r["gear_reservation"]
    assert {b["shoot_id"] for b in c.execute("SELECT shoot_id FROM bookings")} == {r["shoot_id"]}
    out = tools.check_out(c, ["fx6 kit"], "Mike", today=date(2026, 12, 3))
    assert len(out["checked_out"]) == 4 and "Due back Sat Dec 5" in out["summary"]  # the day after wrap


# ---------------------------------------------------------------- reports and reminders

def test_morning_digest_once_per_weekday():
    c = make()
    tools.check_out(c, ["fx3"], "Ana", today=TUE)
    schedule.reserve(c, ["c70"], "Mike", "thursday", today=TUE)
    schedule.report_damage(c, ["GD-0017"], "won't mount", "Ben", today=TUE)
    msgs = schedule.run_reminders(c, datetime(2026, 12, 3, 9, 5), digest_channel="C1")
    d = next(t for to, t in msgs if to == "C1")
    assert "1 out, 1 overdue, 1 pickups today, 1 in repair" in d
    assert "GD-0002 Sony FX3 (Ana, due Wed Dec 2)" in d and "GD-0003" in d and "GD-0017" in d
    assert not [m for m in schedule.run_reminders(c, datetime(2026, 12, 3, 11), digest_channel="C1") if m[0] == "C1"]
    assert not [m for m in schedule.run_reminders(c, datetime(2026, 12, 5, 9, 5), digest_channel="C1") if m[0] == "C1"]


def test_usage_report():
    c = make()
    assert "nothing to report" in schedule.usage_report(c, today=TUE)["summary"]
    tools.check_out(c, ["fx3"], "Ana", today=TUE)
    c.execute("UPDATE loans SET out_ts='2026-11-20T10:00:00+00:00', due='2026-11-21'")
    tools.check_in(c, ["fx3"], "Ana")
    r = schedule.usage_report(c, today=TUE)["summary"]
    assert "Most used: Sony FX3 (1 check-outs" in r and "Most often late: Sony FX3 (1 of 1)" in r
    assert "Never checked out" in r and "Canon C70" in r


class OutsideCheckouts(FakeClient):
    """Gear checked out on the AssetTiger website, with due dates; people have emails."""
    def __init__(self):
        super().__init__()
        self.assets[1]["event"]["date2"] = "2026-11-28T00:00:00"
        self.persons = [{"refId": 7, "name": "Ana Ruiz", "email": "ana@example.com"}, {"refId": 8, "name": "Ben Ortiz"}]


def test_overdue_reminders_for_gear_checked_out_outside_gear_desk():
    inv = AssetTigerInventory(connect(":memory:"), OutsideCheckouts())
    lookup = {"ana@example.com": "UANA"}.get
    m = schedule.run_reminders(inv, datetime(2026, 12, 1, 10, 30), find_slack_user=lookup)
    assert m and m[0][0] == "UANA" and "0000102 Sachtler Ace XL tripod (due Sat Nov 28)" in m[0][1]
    assert schedule.run_reminders(inv, datetime(2026, 12, 1, 15), find_slack_user=lookup) == []  # once a day
    assert schedule.run_reminders(inv, datetime(2026, 12, 1, 10, 30)) == []  # off unless a lookup is given


# ---------------------------------------------------------------- photos

barcode = pytest.importorskip("barcode")
pytest.importorskip("zxingcpp")


def _photo(value, symbology="code128", angle=6):
    from barcode.writer import ImageWriter
    from PIL import Image, ImageFilter
    buf = io.BytesIO()
    barcode.get(symbology, value, writer=ImageWriter()).write(buf)
    buf.seek(0)
    tag = Image.open(buf).convert("RGB")
    scene = Image.new("RGB", (tag.width + 600, tag.height + 500), (196, 188, 176))
    scene.paste(tag, (300, 250))
    scene = scene.rotate(angle, expand=True, fillcolor=(196, 188, 176)).filter(ImageFilter.GaussianBlur(1))
    out = io.BytesIO()
    scene.save(out, "JPEG", quality=85)
    return out.getvalue()


def test_photo_of_a_barcode_finds_the_asset():
    c = make()
    rows = tools.inv_of(c).rows()
    codes = photo.read_codes(_photo("GD-0002"))
    assets, unknown = photo.match_tags(codes, rows)
    assert [a["tag"] for a in assets] == ["GD-0002"] and unknown == []
    text = photo.annotate("I want to check out this", assets, unknown)
    assert "GD-0002 (Sony FX3)" in text and text.startswith("I want to check out this")


def test_photo_tag_variants_and_unknown_codes():
    rows = [{"tag": "0000123", "name": "Crucial X10 8TB SSD"}, {"tag": "0000012", "name": "Other"}]
    assert [a["tag"] for a in photo.match_tags(["123"], rows)[0]] == ["0000123"]          # zeros dropped by a scanner
    assert [a["tag"] for a in photo.match_tags(["00001236"], rows)[0]] == ["0000123"]     # Code 39 check digit
    assert photo.match_tags(["0000999"], rows) == ([], ["0000999"])                       # never "close enough"
    assert [a["tag"] for a in photo.match_tags(photo.read_codes(_photo("0000123", "code39")), rows)[0]] == ["0000123"]


# ---------------------------------------------------------------- follow-ups in a thread

def test_thread_history_reaches_the_model():
    c = make()
    a = Agent(c)
    seen = {}

    def fake_chat(messages):
        seen["messages"] = list(messages)
        return {"role": "assistant", "content": "ok"}
    a._chat = fake_chat
    hist = [{"role": "user", "content": "check out a sony fe lens"},
            {"role": "assistant", "content": '"sony fe lens" matches several items: GD-0004 ...; GD-0005 .... Which one?'}]
    a.handle("the first one", "Ana", today=TUE, history=hist)
    roles = [m["role"] for m in seen["messages"]]
    assert roles == ["system", "user", "assistant", "user"] and seen["messages"][-1]["content"] == "the first one"


def test_model_cannot_turn_an_asset_into_a_kit():
    c = make()
    a = Agent(c)
    r = a._run_tool("reserve", {"items": ["the FX6 kit"], "start": "friday"}, "Ana", today=TUE,
                    text="can you hold the FX6 for me on friday")
    assert r["reserved"] == ["GD-0001 Sony FX6"]
    r = a._run_tool("reserve", {"items": ["the FX6 kit"], "start": "monday"}, "Ana", today=TUE,
                    text="hold the fx6 kit for monday")
    assert "the FX6 kit" in r["summary"]
