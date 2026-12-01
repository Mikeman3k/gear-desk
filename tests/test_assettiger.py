"""AssetTigerInventory against a fake client: checks the field mapping and the exact API calls."""
from gear_desk import tools
from gear_desk.db import connect
from gear_desk.inventory import AssetTigerInventory


class FakeClient:
    def __init__(self):
        self.posts = []
        self.assets = [
            {"refId": 11, "assetTagId": "0000101", "description": "Sony FX6", "brand": "Sony", "model": "ILME-FX6",
             "categoryName": "Camera", "status": "Available", "event": None},
            {"refId": 12, "assetTagId": "0000102", "description": "Sachtler Ace XL tripod", "categoryName": "Support",
             "status": "Checkout", "event": {"eventType": "Checkout", "personName": "Ana Ruiz"}},
        ]
        self.persons = [{"refId": 7, "name": "Ana Ruiz"}, {"refId": 8, "name": "Ben Ortiz"}]

    def get(self, path, **params):
        data = {"/assets": self.assets, "/persons": self.persons}[path]
        off, lim = params.get("offset", 0), params.get("limit", 100)
        return {"success": True, "data": data[off:off + lim], "totalRecords": len(data)}

    def post(self, path, body):
        self.posts.append((path, body))
        return {"success": True, "statusCode": 201}


def make():
    return AssetTigerInventory(connect(":memory:"), FakeClient())


def test_rows_map_status_and_holder():
    inv = make()
    rows = {r["tag"]: r for r in inv.rows()}
    assert rows["0000101"]["status"] == "in" and rows["0000101"]["holder"] is None
    assert rows["0000102"]["status"] == "out" and rows["0000102"]["holder"] == "Ana Ruiz"


def test_check_out_posts_person_event():
    inv = make()
    r = tools.check_out(inv, ["fx6"], "Ben Ortiz")
    assert r["checked_out"] == ["0000101 Sony FX6"]
    path, body = inv.client.posts[0]
    assert path == "/assets/11/events/checkout/add"
    assert body["checkoutTo"] == "Person" and body["personRefId"] == 8 and body["sendEmail"] is False


def test_unknown_person_is_refused_not_guessed():
    inv = make()
    r = tools.check_out(inv, ["fx6"], "Zed Nobody")
    assert r["checked_out"] == [] and "not a person in AssetTiger" in r["summary"]
    assert inv.client.posts == []


def test_check_in_and_rules_still_apply():
    inv = make()
    assert tools.check_in(inv, ["fx6"], "Ana Ruiz")["checked_in"] == []  # it is not out
    r = tools.check_in(inv, ["ace xl"], "Ana Ruiz")
    assert r["checked_in"] == ["0000102 Sachtler Ace XL tripod"]
    assert inv.client.posts[-1][0] == "/assets/12/events/checkin/add"
    assert tools.who_has(inv)["out"][0]["holder"] == "Ana Ruiz"


def test_loose_person_match():
    inv = make()
    assert inv._person_ref("ana ruiz") == 7 and inv._person_ref("Ana") == 7 and inv._person_ref("Ruiz Ben") is None


def test_people_map_translates_slack_names():
    inv = AssetTigerInventory(connect(":memory:"), FakeClient(), people_map={"Benny": "Ben Ortiz"})
    assert inv._person_ref("benny") == 8
    r = tools.check_out(inv, ["fx6"], "Benny")
    assert r["checked_out"] and inv.client.posts[0][1]["personRefId"] == 8
