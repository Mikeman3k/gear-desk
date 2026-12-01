import sqlite3
from pathlib import Path

from gear_desk import tools
from gear_desk.db import connect, load_inventory_csv

DATA = Path(__file__).resolve().parents[1] / "data" / "sample_inventory.csv"


def make():
    conn = connect(":memory:")
    load_inventory_csv(conn, DATA)
    return conn


def test_exact_tag_and_alias():
    c = make()
    assert [a["tag"] for a in tools.find_assets(c, "gd-0001")] == ["GD-0001"]
    assert [a["tag"] for a in tools.find_assets(c, "FX6")] == ["GD-0001"]


def test_ambiguous_items_are_not_guessed():
    c = make()
    r = tools.check_out(c, ["sony fe"], "Ana")  # two different lenses
    assert r["checked_out"] == [] and r["problems"][0]["error"] == "ambiguous"


def test_identical_units_are_picked_not_asked():
    c = make()
    assert tools.check_out(c, ["200x"], "Ana")["checked_out"] == ["GD-0010 Aputure Amaran 200x"]
    assert tools.check_out(c, ["200x"], "Ben")["checked_out"] == ["GD-0011 Aputure Amaran 200x"]
    r = tools.check_out(c, ["200x"], "Cy")
    assert r["checked_out"] == [] and "none of the 2 Aputure Amaran 200x units are available" in r["summary"]


def test_no_double_checkout():
    c = make()
    assert tools.check_out(c, ["fx6"], "Ana")["checked_out"] == ["GD-0001 Sony FX6"]
    r = tools.check_out(c, ["fx6"], "Ben")
    assert r["checked_out"] == [] and "with Ana" in r["problems"][0]["error"]


def test_round_trip_and_who_has():
    c = make()
    tools.check_out(c, ["fx3", "GD-0013"], "Ana")
    out = tools.who_has(c)["out"]
    assert {o["tag"] for o in out} == {"GD-0002", "GD-0013"} and all(o["holder"] == "Ana" for o in out)
    tools.check_in(c, ["fx3", "ace xl"], "Ana", note="all good")
    assert tools.who_has(c)["all_in"]
    actions = [r["action"] for r in c.execute("SELECT action FROM transactions ORDER BY id")]
    assert actions == ["out", "out", "in", "in"]


def test_check_in_of_gear_already_in_is_refused():
    c = make()
    r = tools.check_in(c, ["c70"], "Ana")
    assert r["checked_in"] == [] and "already on the shelf" in r["problems"][0]["error"]


def test_log_shoot_creates_folder(tmp_path):
    c = make()
    r = tools.log_shoot(c, "Chef profile: Arthur Ave", "2026-12-04", "Bronx", "Ana, Ben", "2 cams", shoots_dir=tmp_path)
    folder = Path(r["folder"])
    assert folder.name == "2026-12-04_Chef-profile-Arthur-Ave"
    assert all((folder / s).is_dir() for s in tools.SHOOT_SUBFOLDERS)
    assert "Bronx" in (folder / "04_Docs" / "shoot_notes.md").read_text()


def test_bad_date_rejected(tmp_path):
    c = make()
    assert "error" in tools.log_shoot(c, "x", "sometime soon", shoots_dir=tmp_path)
    assert "shoot_id" in tools.log_shoot(c, "x", "next friday", shoots_dir=tmp_path)  # the code reads day words


def test_sloppy_model_arguments_are_cleaned():
    c = make()
    assert tools.clean_items("['fx6']") == ["fx6"]
    assert tools.clean_items("the fx3 and the ace xl tripod") == ["fx3", "ace xl tripod"]
    r = tools.check_out(c, "['fx6']", "Ana", shoot_id="log_shoot", note="None")
    assert r["checked_out"] == ["GD-0001 Sony FX6"]


def test_word_match_finds_both_identical_lights():
    c = make()
    assert {a["tag"] for a in tools.find_assets(c, "200x light")} == {"GD-0010", "GD-0011"}


def test_summaries_are_user_facing():
    c = make()
    assert tools.check_in(c, ["c70"], "Ana")["summary"].startswith("GD-0003 Canon C70 is not checked out")
    assert "Which one?" in tools.check_out(c, ["sony fe"], "Ana")["summary"]
    assert tools.check_out(c, ["fx3"], "Ana")["summary"].startswith("Checked out to Ana: GD-0002 Sony FX3. Due back")


def test_connection_usable_from_worker_thread(tmp_path):
    import threading
    c = connect(tmp_path / "t.db")
    load_inventory_csv(c, DATA)
    out = {}
    th = threading.Thread(target=lambda: out.update(tools.check_out(c, ["fx6"], "Ana")))
    th.start(); th.join()
    assert out["checked_out"] == ["GD-0001 Sony FX6"]
