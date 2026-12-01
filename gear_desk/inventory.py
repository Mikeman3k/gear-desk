"""Where the gear lives. The agent's tools talk to an Inventory, never to a database or API directly.

- SQLiteInventory: the default. Local file, sample data, works with no accounts.
- AssetTigerInventory: reads assets and writes check-out / check-in events through the
  AssetTiger REST API (https://api.assettiger.com, paid plans). Sandbox mode by default.

Shoot logs always stay in the local SQLite file, whichever inventory is used.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date

from .db import now


class Inventory:
    """Interface. rows() returns dicts with tag, name, category, aliases, status ('in'/'out'/'repair'/...), holder."""

    conn: sqlite3.Connection  # local SQLite connection, used for shoots

    def rows(self) -> list[dict]:
        raise NotImplementedError

    def mark_out(self, asset: dict, person: str, shoot_id: int | None, note: str) -> str | None:
        """Check one asset out. Return None on success or an error string."""
        raise NotImplementedError

    def mark_in(self, asset: dict, person: str, note: str) -> str | None:
        raise NotImplementedError

    def reservations(self, asset: dict) -> list[dict]:
        """Reservations on one asset: dicts with id, start, end (YYYY-MM-DD), person."""
        raise NotImplementedError

    def reserve(self, asset: dict, person: str, start, end, note: str) -> tuple[str | None, str | None]:
        """Reserve one asset. Return (error, external reservation id)."""
        raise NotImplementedError

    def cancel_reservation(self, asset: dict, ext_id) -> str | None:
        raise NotImplementedError

    def mark_repair(self, asset: dict, note: str) -> tuple[str | None, str | None]:
        """Take an asset out of service. Return (error, external repair-event id)."""
        raise NotImplementedError

    def mark_fixed(self, asset: dict, ext_id) -> str | None:
        raise NotImplementedError

    def person_email(self, name: str) -> str | None:
        """Email for a person in the inventory system, used to find them in Slack."""
        return None


class SQLiteInventory(Inventory):
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def rows(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM assets")]

    def mark_out(self, asset, person, shoot_id, note, due=None, override=False):
        self.conn.execute("UPDATE assets SET status='out', holder=?, shoot_id=? WHERE tag=?", (person, shoot_id, asset["tag"]))
        self.conn.execute("INSERT INTO transactions (tag, action, person, shoot_id, note, ts) VALUES (?, 'out', ?, ?, ?, ?)",
                          (asset["tag"], person, shoot_id, note, now()))
        self.conn.commit()
        return None

    def mark_in(self, asset, person, note):
        self.conn.execute("UPDATE assets SET status='in', holder=NULL, shoot_id=NULL WHERE tag=?", (asset["tag"],))
        self.conn.execute("INSERT INTO transactions (tag, action, person, shoot_id, note, ts) VALUES (?, 'in', ?, ?, ?, ?)",
                          (asset["tag"], person, asset.get("shoot_id"), note, now()))
        self.conn.commit()
        return None

    # With no external system, Gear Desk's own bookings table is the reservation calendar.
    def reservations(self, asset):
        return [{"id": str(b["id"]), "start": b["start"], "end": b["end"], "person": b["person"]}
                for b in self.conn.execute("SELECT * FROM bookings WHERE tag=? AND status='active'", (asset["tag"],))]

    def reserve(self, asset, person, start, end, note):
        return None, None

    def cancel_reservation(self, asset, ext_id):
        return None

    def mark_repair(self, asset, note):
        self.conn.execute("UPDATE assets SET status='repair', holder=NULL, shoot_id=NULL WHERE tag=?", (asset["tag"],))
        self.conn.commit()
        return None, None

    def mark_fixed(self, asset, ext_id):
        self.conn.execute("UPDATE assets SET status='in' WHERE tag=? AND status='repair'", (asset["tag"],))
        self.conn.commit()
        return None


class AssetTigerError(RuntimeError):
    pass


class AssetTigerClient:
    """Minimal AssetTiger REST client (standard library only).

    mode="sandbox" uses /sandbox/... endpoints: validated like production, but writes are not saved.
    mode="live" uses /v1/... and changes real records.
    """

    BASE = "https://api.assettiger.com"

    def __init__(self, api_token: str, auth_token: str, mode: str = "sandbox", timeout: int = 30):
        if mode not in ("sandbox", "live"):
            raise ValueError("mode must be 'sandbox' or 'live'")
        self.api_token, self.auth_token, self.mode, self.timeout = api_token, auth_token, mode, timeout
        self.prefix = "/sandbox" if mode == "sandbox" else "/v1"
        self._access: str | None = None

    def _request(self, method: str, path: str, body: dict | None = None, auth: bool = True) -> dict:
        # AssetTiger's firewall rejects the default Python-urllib user agent with a 403 "Waf block".
        headers = {"Content-Type": "application/json", "Accept": "application/json",
                   "User-Agent": "gear-desk/0.1 (+https://github.com/Mikeman3k/gear-desk)"}
        if auth:
            if not self._access:
                self.authorize()
            headers["Authorization"] = f"Bearer {self._access}"
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.BASE + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                raw = r.read()
                return json.loads(raw) if raw else {"success": True}
        except urllib.error.HTTPError as e:
            if auth and e.code in (401, 498):  # expired access token: re-authorize once
                self._access = None
                self.authorize()
                headers["Authorization"] = f"Bearer {self._access}"
                req = urllib.request.Request(self.BASE + path, data=data, method=method, headers=headers)
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    raw = r.read()
                    return json.loads(raw) if raw else {"success": True}
            detail = e.read().decode(errors="replace")[:300]
            raise AssetTigerError(f"HTTP {e.code} on {method} {path}: {detail}") from None

    def authorize(self) -> None:
        r = self._request("POST", f"{self.prefix}/authorize",
                          {"apiToken": self.api_token, "authToken": self.auth_token}, auth=False)
        token = (r.get("data") or {}).get("accessToken")
        if not r.get("success") or not token:
            raise AssetTigerError(f"authorize failed: {r.get('message')}")
        self._access = token

    def get(self, path: str, **params) -> dict:
        q = urllib.parse.urlencode(params, doseq=True)
        return self._request("GET", f"{self.prefix}{path}" + (f"?{q}" if q else ""))

    def post(self, path: str, body: dict) -> dict:
        return self._request("POST", f"{self.prefix}{path}", body)

    def delete(self, path: str) -> dict:
        return self._request("DELETE", f"{self.prefix}{path}")


_STATUS = {"Available": "in", "Checkout": "out", "Repair": "repair", "UnderRepair": "repair", "Broken": "repair"}


class AssetTigerInventory(Inventory):
    """Assets and check-out/in events live in AssetTiger; people are matched by their AssetTiger person name."""

    def __init__(self, conn: sqlite3.Connection, client, cache_seconds: int = 30, page_size: int = 100,
                 people_map: dict[str, str] | None = None):
        self.conn, self.client = conn, client
        # Slack name -> AssetTiger person name, e.g. {"Mike": "Michael Trainor"}. Kept in a local,
        # gitignored file because it lists real people.
        self.people_map = {k.strip().lower(): v for k, v in (people_map or {}).items()}
        self.cache_seconds, self.page_size = cache_seconds, page_size
        self._cache: tuple[float, list[dict]] | None = None
        self._people: dict[str, int] | None = None
        self._emails: dict[str, str] | None = None

    def rows(self) -> list[dict]:
        if self._cache and time.time() - self._cache[0] < self.cache_seconds:
            return self._cache[1]
        out, offset = [], 0
        while True:
            r = self.client.get("/assets", offset=offset, limit=self.page_size, fetchEvent="true", fetchCategoryName="true")
            batch = r.get("data") or []
            for a in batch:
                status = a.get("status") or "Available"
                event = a.get("event") or {}
                out.append({
                    "tag": a.get("assetTagId") or str(a.get("refId")),
                    "name": a.get("description") or " ".join(x for x in [a.get("brand"), a.get("model")] if x) or "(unnamed)",
                    "category": a.get("categoryName") or "",
                    "aliases": ",".join(x for x in [a.get("model") or "", a.get("brand") or ""] if x),
                    "status": _STATUS.get(status, status.lower()),
                    "holder": event.get("personName") if status == "Checkout" else None,
                    "due": ((event.get("date2") or "")[:10] or None) if status == "Checkout" else None,
                    "shoot_id": None,
                    "ref_id": a.get("refId"),
                })
            total = r.get("totalRecords") or 0
            offset += len(batch)
            if not batch or offset >= total:
                break
        self._cache = (time.time(), out)
        return out

    def _person_ref(self, person: str) -> int | None:
        if self._people is None:
            people, emails, offset = {}, {}, 0
            while True:
                r = self.client.get("/persons", offset=offset, limit=self.page_size)
                batch = r.get("data") or []
                for p in batch:
                    name = (p.get("name") or p.get("fullName") or p.get("personName") or "").strip()
                    if name:
                        people[name.lower()] = p.get("refId")
                        if p.get("email"):
                            emails[name.lower()] = p["email"]
                offset += len(batch)
                if not batch or offset >= (r.get("totalRecords") or 0):
                    break
            self._people, self._emails = people, emails
        key = person.strip().lower()
        key = self.people_map.get(key, person).strip().lower()
        if key in self._people:
            return self._people[key]
        # Slack names and AssetTiger names often differ slightly ("Mike Trainor" vs "Mike Trainor (Post)").
        toks = [t for t in key.replace(".", " ").split() if t]
        hits = [ref for name, ref in self._people.items() if toks and all(t in name.split() for t in toks)]
        return hits[0] if len(hits) == 1 else None

    def mark_out(self, asset, person, shoot_id, note, due=None, override=False):
        ref = self._person_ref(person)
        if ref is None:
            return f"{person} is not a person in AssetTiger; add them under Persons/Employees, or name someone who is"
        body = {"checkoutTo": "Person", "personRefId": ref, "date1": date.today().isoformat(),
                "notes": (note or "via Gear Desk")[:1000], "sendEmail": False}
        if due:
            body["date2"] = str(due)
        if override:
            body["overrideReservation"] = True
        try:
            r = self.client.post(f"/assets/{asset['ref_id']}/events/checkout/add", body)
        except AssetTigerError as e:
            if "HTTP 409" in str(e):
                return f"{asset['tag']} {asset['name']} is reserved by someone else for those dates"
            return f"AssetTiger refused the check-out of {asset['tag']}: {e}"
        if r.get("success") is False:
            return f"AssetTiger refused the check-out of {asset['tag']}: {r.get('message')}"
        self._cache = None
        return None

    def mark_in(self, asset, person, note):
        body = {"date1": date.today().isoformat(), "notes": (note or f"returned by {person} via Gear Desk")[:1000],
                "sendEmail": False}
        try:
            r = self.client.post(f"/assets/{asset['ref_id']}/events/checkin/add", body)
        except AssetTigerError as e:
            return f"AssetTiger refused the check-in of {asset['tag']}: {e}"
        if r.get("success") is False:
            return f"AssetTiger refused the check-in of {asset['tag']}: {r.get('message')}"
        self._cache = None
        return None


    def reservations(self, asset):
        r = self.client.get(f"/assets/{asset['ref_id']}/reservations")
        return [{"id": str(x.get("refId")), "start": (x.get("startTime") or "")[:10], "end": (x.get("endTime") or "")[:10],
                 "person": x.get("reserveTo")} for x in (r.get("data") or [])]

    def reserve(self, asset, person, start, end, note):
        ref = self._person_ref(person)
        if ref is None:
            return f"{person} is not a person in AssetTiger; add them under Persons/Employees, or name someone who is", None
        body = {"reserveTo": "Person", "personRefId": ref, "date1": str(start), "date2": str(end),
                "notes": (note or "via Gear Desk")[:1000], "sendEmail": False}
        try:
            r = self.client.post(f"/assets/{asset['ref_id']}/reservations/add", body)
        except AssetTigerError as e:
            if "HTTP 409" in str(e):
                return "already reserved for those dates", None
            return f"AssetTiger refused the reservation of {asset['tag']}: {e}", None
        if r.get("success") is False:
            return f"AssetTiger refused the reservation of {asset['tag']}: {r.get('message')}", None
        return None, str((r.get("data") or {}).get("refId") or "") or None

    def mark_repair(self, asset, note):
        body = {"date1": date.today().isoformat(), "notes": (note or "reported via Gear Desk")[:1000]}
        try:
            r = self.client.post(f"/assets/{asset['ref_id']}/events/repair/add", body)
        except AssetTigerError as e:
            return f"AssetTiger refused to mark {asset['tag']} for repair: {e}", None
        self._cache = None
        return None, str((r.get("data") or {}).get("refId") or "") or None

    def mark_fixed(self, asset, ext_id):
        if not ext_id:
            return f"I don't have the AssetTiger repair record for {asset['tag']}; close the repair on the AssetTiger site"
        try:
            self.client.post(f"/assets/{asset['ref_id']}/events/repair/{ext_id}/update", {"date2": date.today().isoformat()})
        except AssetTigerError as e:
            return f"AssetTiger refused to close the repair on {asset['tag']}: {e}"
        self._cache = None
        return None

    def person_email(self, name):
        self._person_ref(name)  # loads the people list
        return (self._emails or {}).get((self.people_map.get(name.strip().lower(), name)).strip().lower())

    def cancel_reservation(self, asset, ext_id):
        if not ext_id:
            return None
        try:
            self.client.delete(f"/assets/{asset['ref_id']}/reservations/{ext_id}/delete")
        except AssetTigerError as e:
            return f"AssetTiger refused to cancel the reservation on {asset['tag']}: {e}"
        return None


def from_env(conn: sqlite3.Connection) -> Inventory:
    """GEARDESK_BACKEND=sqlite (default) or assettiger. For AssetTiger also set ASSETTIGER_API_TOKEN,
    ASSETTIGER_AUTH_TOKEN and ASSETTIGER_MODE=sandbox|live (default sandbox)."""
    backend = os.environ.get("GEARDESK_BACKEND", "sqlite").lower()
    if backend == "sqlite":
        return SQLiteInventory(conn)
    if backend == "assettiger":
        client = AssetTigerClient(os.environ["ASSETTIGER_API_TOKEN"], os.environ["ASSETTIGER_AUTH_TOKEN"],
                                  mode=os.environ.get("ASSETTIGER_MODE", "sandbox").lower())
        map_path = os.environ.get("GEARDESK_PEOPLE_MAP", "data/people.local.json")
        people_map = json.load(open(map_path)) if os.path.exists(map_path) else {}
        return AssetTigerInventory(conn, client, people_map=people_map)
    raise ValueError(f"unknown GEARDESK_BACKEND {backend!r}")
