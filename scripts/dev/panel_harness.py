"""Dev harness: the Finance frontend in a plain browser with demo data (not shipped).

Serves custom_components/finance_dashboard/frontend/ under /finance_dashboard_static/
and answers /api/finance_dashboard/* from the integration's demo generators, so a
component can be checked in light/dark, de/en, admin/member and at any width
without a Home Assistant instance. Writes (POST/PUT/DELETE) return {"ok": true}.

    python scripts/dev/panel_harness.py [--port 8765]
    http://localhost:8765/?el=fd-home            # Start (Heute/Woche/Zyklus/Jahr)
    http://localhost:8765/?el=fd-benchmark       # any other fd-* element
    &admin=0 &lang=en &theme=dark &width=375     # preset the toggles

Never loaded by the integration; nothing here talks to a bank.
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import sys
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "custom_components" / "finance_dashboard" / "frontend"
sys.path.insert(0, str(ROOT))

for _mod in ("fcntl", "resource"):  # POSIX-only stdlib modules some HA imports touch on Windows
    if _mod not in sys.modules:
        try:
            __import__(_mod)
        except ImportError:
            sys.modules[_mod] = types.ModuleType(_mod)


def api(method: str, path: str, query: dict[str, list[str]]):
    """Answer one API call from the demo generators; unknown reads give {}."""
    from custom_components.finance_dashboard import demo

    q = {k: v[0] for k, v in query.items()}
    if path == "home" and method == "GET":
        view = q.get("view", "person")
        return demo.generate_demo_home(
            person="Anna" if view == "person" else None, view=view,
            horizon=q.get("horizon", "cycle"), include_recent=q.get("admin", "1") == "1",
        )
    if path == "review" and method == "GET":
        return demo.generate_demo_review()
    if path == "review/report" and method == "GET":
        return demo.generate_demo_report()
    if path == "benchmark" and method == "GET":
        return demo.generate_demo_benchmark()
    if path == "assignments" and method == "GET":
        return _demo_assignments()
    if path == "contracts" and method == "GET":
        return _demo_contracts(admin=q.get("admin", "1") == "1")
    if path == "reserves" and method == "GET":
        return _demo_reserves()
    if path == "questions" and method == "GET":
        return _demo_questions()
    if path == "balances" and method == "GET":
        return {"a": {"account_key": "demo-joint", "custom_name": "Gemeinschaftskonto",
                      "institution": "Demo Bank", "iban_masked": "****0003", "savings": True}}
    if method != "GET":
        return {"ok": True}
    return {}


def _demo_assignments() -> dict:
    """Settings → Konten: two invented persons and three invented accounts, one per owner set."""
    persons = [
        {"name": "Anna", "display_name": "Anna", "ha_users": ["u-anna"]},
        {"name": "Ben", "display_name": "Ben", "ha_users": ["u-ben"]},
    ]
    users = [
        {"id": f"u-{p['name'].lower()}", "name": p["name"], "is_admin": p["name"] == "Anna",
         "suggested": True, "reason": "person"}
        for p in persons
    ]
    accounts = [
        {"key": "demo-giro-anna", "name": "Girokonto Anna", "institution": "Demo Bank",
         "iban_last4": "0001", "owner": "Anna", "household": True, "owner_kind": "person_household",
         "card_owners": {}},
        {"key": "demo-giro-ben", "name": "Girokonto Ben", "institution": "Demo Bank",
         "iban_last4": "0002", "owner": "Ben", "household": False, "owner_kind": "person",
         "card_owners": {}},
        {"key": "demo-joint", "name": "Gemeinschaftskonto", "institution": "Demo Bank",
         "iban_last4": "0003", "owner": "shared", "household": False, "owner_kind": "household",
         "card_owners": {"1111": "Anna", "2222": "Ben"}},
    ]
    return {"persons": persons, "ha_users": users, "accounts": accounts, "plan_persons": ["Anna", "Ben"]}


def _demo_questions() -> dict:
    """Fragen: invented transfer, refund and merchant cards over every way an account can be named."""
    def acc(name, last4, kind, person="", holder="", mine=False):
        return {"name": name, "institution": "Demo Bank", "iban_last4": last4, "holder": holder,
                "owner_kind": kind, "person": person, "person_name": person, "mine": mine}

    def row(key, day, amount, party, text):
        return {"account_key": key, "account": key, "date": f"2026-09-{day:02d}", "amount": amount,
                "party": party, "party_role": "payee" if amount < 0 else "payer", "description": text}

    def transfer(n, out, into):
        return {"kind": "transfer", "id": f"transfer:chain:{n}", "merchant": "", "out": out, "in": into}

    accounts = {
        "anna": acc("", "0001", "person", "Anna", holder="Anna Muster", mine=True),
        "ben": acc("", "0002", "person_household", "Ben", holder="Ben Beispiel"),
        "joint": acc("Haushaltskasse", "0003", "household", holder="Anna Muster und Ben Beispiel"),
        "card": acc("", "", "open") | {"institution": ""},
    }
    return {
        "questions": [
            transfer(1, row("anna", 2, -250.0, "Elektromarkt", "Rechnung 4711"),
                     row("joint", 1, 250.0, "Oma Erna", "")),
            transfer(2, row("ben", 3, -49.99, "", "Ausgleich"), row("card", 3, 49.99, "", "")),
            {"kind": "refund", "id": "refund:1", "merchant": "Versandhaus", "count": 1, "total": 30.0,
             "dates": ["2026-09-04"], "refund": row("joint", 4, 30.0, "Versandhaus", "Retoure"),
             "proposed": [row("anna", 1, -30.0, "Versandhaus", "Bestellung") | {"id": "e1", "refunded": 30.0}],
             "others": []},
            {"id": "kiosk", "merchant": "Kiosk", "count": 1, "total": 4.5, "dates": ["2026-09-05"],
             "booking_ids": ["k"], "booking_refs": ["joint|k"], "suggested": ["groceries"], "history": None,
             "bookings": [{"date": "2026-09-05", "amount": -4.5, "account": "joint", "account_key": "joint",
                           "counterparty": "Kiosk", "iban_last4": "", "text": "Kartenzahlung"}]},
        ],
        "accounts": accounts, "questions_open": 4, "questions_total": 4, "answered_total": 3,
        "week_answered": 3, "points": 2, "points_every": 7,
    }


def _demo_contracts(*, admin: bool) -> dict:
    """Verträge: invented series covering every kind, status and deadline urgency (no real data)."""
    from datetime import date, timedelta

    today = date.today()

    def c(cid, name, monthly, *, kind="contract", status="active", owner="shared", category="media",
          deadline_in=None, candidate=False, labels=None, interval="monthly", cancelled_in=None,
          paid_after=False):
        per_year = {"monthly": 12, "quarterly": 4, "yearly": 1}[interval]
        dl = today + timedelta(days=deadline_in) if deadline_in is not None else None
        item = {
            "id": cid, "creditor": name, "display_name": name, "interval": interval, "status": status,
            "category": category, "kind": kind, "owner": owner, "annual_cost": round(monthly * 12, 2),
            "annual_total": round(monthly * 12, 2), "monthly_equivalent": monthly,
            "next_expected": (today + timedelta(days=12)).isoformat(), "last_seen": today.isoformat(),
            "pending_since": None, "next_deadline": dl.isoformat() if dl else None, "effective_end": None,
            "days_until_deadline": deadline_in, "notice_due_soon": deadline_in is not None and 0 <= deadline_in <= 30,
            "special_termination_available": False, "labels": labels or [], "source": "detected",
            "candidate": candidate, "confidence": {"reasons": ["regular_amount"]} if candidate else None,
            "cancelled": None if cancelled_in is None else {
                "end": (today + timedelta(days=cancelled_in)).isoformat(), "paid_after": paid_after},
        }
        if admin:
            item["amounts"] = [-round(monthly * 12 / per_year, 2)] * 4
            item["remittance"] = [f"Kundennr {cid}"]
            item["contract"] = {"start": "2024-01-01", "min_term_months": 12, "renewal_months": 12,
                                "notice_value": 1, "notice_unit": "months", "notice_reference": "end_of_term",
                                "special_termination": False, "stored": {}}
        return item

    items = [
        c("c1", "Alpha Mobilfunk", 19.99, category="telecom", deadline_in=1, owner="Anna"),
        c("c2", "Beta Streaming", 12.99, kind="subscription", deadline_in=20),
        c("c3", "Gamma Fitness", 39.0, category="leisure", deadline_in=90, owner="Ben"),
        c("c4", "Delta Versicherung", 8.5, category="finance", interval="yearly", deadline_in=150),
        c("c5", "Epsilon Musik", 10.99, kind="subscription", status="missing"),
        c("c6", "Zeta Zeitung", 24.9, kind="subscription", status="ended"),
        c("c7", "Eta Supermarkt", 310.0, kind="regular", category="groceries"),
        c("c8", "Theta Cloud", 2.99, kind="subscription", candidate=True),
        c("c9", "Iota Verein", 5.0, candidate=True, category="leisure", owner="Anna"),
        c("c10", "Kappa Magazin", 6.9, kind="subscription", cancelled_in=40),
        c("c11", "Lambda Energie", 64.0, category="housing", cancelled_in=-20, paid_after=True),
    ]
    me = "Anna"
    if not admin:
        items = [i for i in items if i["owner"] in ("shared", me)]
    persons = ["Anna", "Ben"] if admin else [me]
    return {"contracts": items, "totals": {}, "viewer": {"me": me, "persons": persons}}


def _demo_reserves() -> dict:
    return {
        "reserves": {"items": [{"creditor": "Delta Versicherung", "display_name": "Delta Versicherung",
                                "interval": "yearly", "monthly_reserve": 8.5, "next_due": None}],
                     "by_owner": {"shared": 8.5}, "total_monthly": 8.5},
        "coverage": {"accounts": [{"account_key": "demo-joint", "name": "Gemeinschaftskonto",
                                   "status": "shortfall", "virtual_total": 400, "real_balance": 200,
                                   "top_up": 200, "savings": True}], "unassigned_pots": 0},
    }


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _handle(self, method: str) -> None:
        u = urlparse(self.path)
        if u.path.startswith("/api/finance_dashboard/"):
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            try:
                out = api(method, u.path[len("/api/finance_dashboard/"):].strip("/"), parse_qs(u.query))
                self._send(200, json.dumps(out, default=str).encode(), "application/json")
            except Exception as err:  # noqa: BLE001 - a dev tool: show the cause in the page
                self._send(500, json.dumps({"error": repr(err)}).encode(), "application/json")
            return
        if u.path.startswith("/finance_dashboard_static/"):
            f = (FRONTEND / u.path[len("/finance_dashboard_static/"):]).resolve()
            if FRONTEND in f.parents and f.is_file():
                ctype = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
                if ctype.startswith("text") or "javascript" in ctype or ctype.endswith("json"):
                    ctype += "; charset=utf-8"
                self._send(200, f.read_bytes(), ctype)
                return
        if u.path in ("/", "/index.html"):
            page = Path(__file__).with_name("panel_harness.html").read_text(encoding="utf-8")
            self._send(200, page.encode(), "text/html; charset=utf-8")
            return
        self._send(404, b"not found", "text/plain")

    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")

    def do_PUT(self) -> None:
        self._handle("PUT")

    def do_DELETE(self) -> None:
        self._handle("DELETE")

    def log_message(self, fmt, *args) -> None:  # quiet
        pass


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    port = ap.parse_args().port
    print(f"Finance harness on http://localhost:{port}/?el=fd-home")
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
