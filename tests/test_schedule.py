"""Scheduling and reminders, on the sample inventory with a fake clock (2026-12-01 is a Tuesday)."""
from datetime import date, datetime
from pathlib import Path

from gear_desk import schedule, tools
from gear_desk.bookings import parse_day
from gear_desk.db import connect, load_inventory_csv
from gear_desk.inventory import AssetTigerInventory

from test_assettiger import ManySSDs

DATA = Path(__file__).resolve().parents[1] / "data" / "sample_inventory.csv"
TUE = date(2026, 12, 1)


def make():
    c = connect(":memory:")
    load_inventory_csv(c, DATA)
    return c


def test_parse_day():
    assert parse_day("friday", TUE) == date(2026, 12, 4)
    assert parse_day("Fri", TUE) == date(2026, 12, 4)
    assert parse_day("on Friday", TUE) == date(2026, 12, 4)
    assert parse_day("tuesday", TUE) == TUE and parse_day("next tuesday", TUE) == date(2026, 12, 8)
    assert parse_day("tomorrow", TUE) == date(2026, 12, 2)
    assert parse_day("dec 4", TUE) == date(2026, 12, 4) and parse_day("12/4", TUE) == date(2026, 12, 4)
    assert parse_day("nov 3", TUE) == date(2027, 11, 3)  # month/day already passed: next year
    assert parse_day("2026-12-09", TUE) == date(2026, 12, 9)
    assert parse_day("whenever", TUE) is None


def test_reserve_tripod_on_friday():
    c = make()
    r = schedule.reserve(c, ["tripod"], "Mike", "friday", slack_user="U1", today=TUE)
    assert r["reserved"] == ["GD-0013 Sachtler Ace XL tripod"] and "Fri Dec 4" in r["summary"]
    # someone else can't take it out over Friday...
    r2 = tools.check_out(c, ["tripod"], "Ana", due="friday", today=TUE)
    assert r2["checked_out"] == [] and "reserved for Mike" in r2["summary"]
    # ...but can if it's back before then
    assert tools.check_out(c, ["tripod"], "Ana", due="wednesday", today=TUE)["checked_out"]


def test_second_reservation_gets_the_other_unit_then_runs_out():
    c = make()
    assert schedule.reserve(c, ["200x"], "Mike", "friday", today=TUE)["reserved"] == ["GD-0010 Aputure Amaran 200x"]
    assert schedule.reserve(c, ["200x"], "Ana", "friday", today=TUE)["reserved"] == ["GD-0011 Aputure Amaran 200x"]
    r = schedule.reserve(c, ["200x"], "Ben", "friday", today=TUE)
    assert r["reserved"] == [] and "No Aputure Amaran 200x is free" in r["summary"]
    assert schedule.reserve(c, ["200x"], "Ben", "monday", today=TUE)["reserved"]  # a different day is fine


def test_reserve_asks_between_different_models_and_rejects_past_dates():
    c = make()
    assert "Which one?" in schedule.reserve(c, ["sony fe"], "Mike", "friday", today=TUE)["summary"]
    assert "in the past" in schedule.reserve(c, ["fx6"], "Mike", "2026-11-30", today=TUE)["summary"]


def test_reserving_gear_that_is_out_depends_on_its_due_date():
    c = make()
    tools.check_out(c, ["ace xl"], "Ana", due="thursday", today=TUE)
    assert schedule.reserve(c, ["tripod"], "Mike", "friday", today=TUE)["reserved"]  # back Thursday: OK
    c = make()
    tools.check_out(c, ["ace xl"], "Ana", due="friday", today=TUE)
    assert schedule.reserve(c, ["tripod"], "Mike", "friday", today=TUE)["reserved"] == []


def test_checkout_on_the_day_uses_your_reservation():
    c = make()
    schedule.reserve(c, ["200x"], "Mike", "friday", today=TUE)  # gets GD-0010
    fri = date(2026, 12, 4)
    r = tools.check_out(c, ["200x"], "Mike", today=fri)
    assert r["checked_out"] == ["GD-0010 Aputure Amaran 200x"] and "Due back Mon Dec 7" in r["summary"]
    assert schedule.list_reservations(c, "Mike", today=fri)["reservations"] == []


def test_cancel_and_list():
    c = make()
    schedule.reserve(c, ["fx6"], "Mike", "friday", today=TUE)
    schedule.reserve(c, ["c70"], "Mike", "monday", today=TUE)
    assert len(schedule.list_reservations(c, "Mike", today=TUE)["reservations"]) == 2
    assert schedule.cancel_reservation(c, ["fx6"], "Mike", today=TUE)["cancelled"]
    assert len(schedule.list_reservations(c, "", today=TUE)["reservations"]) == 1
    assert schedule.cancel_reservation(c, ["fx6"], "Ana", today=TUE)["cancelled"] == []


def test_overdue_reminder_once_a_weekday_and_stops_when_returned():
    c = make()
    tools.check_out(c, ["fx3"], "Mike", slack_user="U1", today=TUE)  # due Wed Dec 2
    assert schedule.run_reminders(c, datetime(2026, 12, 2, 18)) == []  # due day: no nag
    assert schedule.run_reminders(c, datetime(2026, 12, 3, 9)) == []   # before 10:00
    m = schedule.run_reminders(c, datetime(2026, 12, 3, 10, 5))
    assert len(m) == 1 and m[0][0] == "U1" and "GD-0002 Sony FX3 was due back Wed Dec 2, 1 day ago" in m[0][1]
    assert schedule.run_reminders(c, datetime(2026, 12, 3, 14)) == []  # once a day
    assert schedule.run_reminders(c, datetime(2026, 12, 5, 11)) == []  # Saturday: quiet
    assert len(schedule.run_reminders(c, datetime(2026, 12, 7, 10))) == 1  # Monday again
    tools.check_in(c, ["fx3"], "Mike")
    assert schedule.run_reminders(c, datetime(2026, 12, 8, 10)) == []


def test_keep_longer_moves_the_reminder():
    c = make()
    tools.check_out(c, ["fx3"], "Mike", slack_user="U1", today=TUE)
    assert schedule.keep_longer(c, ["fx3"], "Mike", "friday", today=TUE)["extended"]
    assert schedule.run_reminders(c, datetime(2026, 12, 3, 10)) == []
    assert len(schedule.run_reminders(c, datetime(2026, 12, 7, 10))) == 1


def test_keep_longer_cannot_run_into_someone_elses_reservation():
    c = make()
    tools.check_out(c, ["c70"], "Ana", slack_user="U2", today=TUE)
    schedule.reserve(c, ["c70"], "Mike", "friday", today=TUE)
    r = schedule.keep_longer(c, ["c70"], "Ana", "monday", today=TUE)
    assert r["extended"] == [] and "has to be back by Thu Dec 3" in r["summary"]


def test_reservation_day_of_and_day_before_messages():
    c = make()
    tools.check_out(c, ["c70"], "Ana", slack_user="U2", today=TUE)  # due Wed
    schedule.reserve(c, ["c70"], "Mike", "friday", slack_user="U1", today=TUE)
    eve = schedule.run_reminders(c, datetime(2026, 12, 3, 15, 30))  # Thursday afternoon, C70 still out
    to = {u: t for u, t in eve if "reserved" in t or "Heads up" in t}
    assert "still out with Ana" in to["U1"] and "reserved for Mike tomorrow" in to["U2"]
    tools.check_in(c, ["c70"], "Ana")
    day = schedule.run_reminders(c, datetime(2026, 12, 4, 9, 1))
    assert day == [("U1", "Your Canon C70 (GD-0003) is reserved for today. Tell me \"check out GD-0003\" when you pick it up.")]


def test_day_before_swaps_to_an_identical_unit_that_is_back():
    c = make()
    tools.check_out(c, ["GD-0010"], "Ana", slack_user="U2", today=TUE)  # due Wed
    schedule.reserve(c, ["GD-0010"], "Mike", "friday", slack_user="U1", today=TUE)
    msgs = schedule.run_reminders(c, datetime(2026, 12, 3, 16))
    assert any(u == "U1" and "moved your reservation for tomorrow to GD-0011" in t for u, t in msgs)
    assert "GD-0011" in schedule.list_reservations(c, "Mike", today=TUE)["summary"]


def test_assettiger_reservation_and_due_date_go_to_the_api():
    inv = AssetTigerInventory(connect(":memory:"), ManySSDs())
    r = schedule.reserve(inv, ["crucial ssd"], "Ben Ortiz", "friday", today=TUE)
    assert r["reserved"] == ["0000002 Crucial X10 8TB SSD"]
    path, body = inv.client.posts[-1]
    assert path == "/assets/22/reservations/add" and body["date1"] == body["date2"] == "2026-12-04"
    assert body["reserveTo"] == "Person" and body["personRefId"] == 8
    # AssetTiger now shows it reserved, so Ana's check-out through Friday gets the other free unit
    out = tools.check_out(inv, ["crucial ssd"], "Ana Ruiz", due="friday", today=TUE)
    assert out["checked_out"] == ["0000004 Crucial X10 8TB SSD"]
    assert inv.client.posts[-1][1]["date2"] == "2026-12-04"
    assert schedule.cancel_reservation(inv, ["crucial"], "Ben Ortiz", today=TUE)["cancelled"]
    assert inv.client.deleted and inv.client.deleted[0].startswith("/assets/22/reservations/")


def test_multi_day_end_is_read_from_the_start_day():
    c = make()
    r = schedule.reserve(c, ["fx6"], "Ana", "next tuesday", "thursday", today=TUE)
    assert r["reserved"] and "Tue Dec 8 to Thu Dec 10" in r["summary"]
    assert schedule.reserve(c, ["fx6"], "Ben", "wednesday", today=date(2026, 12, 7))["reserved"] == []
