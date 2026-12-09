"""Refund allocation endpoints (#119): admin gate, validation, manual and auto source.

``GET /refunds``, ``GET/PUT/DELETE /refunds/{ledger_id}``. Invented figures.
"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.finance_dashboard.api import refunds as api
from custom_components.finance_dashboard.const import DOMAIN
from custom_components.finance_dashboard.labels import LabelStore, booking_key
from custom_components.finance_dashboard.refund_matcher import analyse
from custom_components.finance_dashboard.refund_store import MAX_EXPENSES, RefundStore
from tests.fakes import FakeStore


def _row(lid: str, day: date, amount: float, name: str) -> dict:
    return {
        "transactionId": lid,
        "_ledger_id": f"id:{lid}",
        "_account_key": "key-giro",
        "_status": "booked",
        "bookingDate": day.isoformat(),
        "transactionAmount": {"amount": f"{amount:.2f}", "currency": "EUR"},
        "creditorName" if amount < 0 else "debtorName": name,
        "remittanceInformationUnstructured": "",
    }


class _Env:
    """A manager over three bookings plus the stores the views read from hass.data."""

    def __init__(self) -> None:
        self.bill = _row("b1", date(2026, 5, 3), -100, "Praxis Dr. Muster")
        self.other = _row("b2", date(2026, 5, 10), -60, "Apotheke A")
        self.refund = _row("r1", date(2026, 5, 30), 60, "Krankenkasse Muster")
        self.txns = [self.bill, self.other, self.refund]
        self.store = RefundStore(None, store=FakeStore())
        self.hass = SimpleNamespace(
            data={DOMAIN: {"_refund_store": self.store, "_label_store": LabelStore(None, FakeStore())}}
        )
        self.manager = SimpleNamespace(
            _transactions=self.txns,
            get_refund_analysis=lambda: analyse(self.txns, manual=self.store.manual),
        )

    def key(self, txn: dict) -> str:
        return booking_key(txn)

    def request(self, body=None, *, admin: bool = True, bad_json: bool = False) -> MagicMock:
        user = SimpleNamespace(is_admin=admin, name="Anna")
        request = MagicMock()
        request.get.side_effect = lambda key, default=None: user if key == "hass_user" else default
        request.app = {"hass": self.hass}
        request.json = AsyncMock(side_effect=ValueError) if bad_json else AsyncMock(return_value=body)
        return request

    async def call(self, view_cls, method: str, *args, **kwargs) -> SimpleNamespace:
        view = view_cls()
        view.json = lambda data, status_code=200: SimpleNamespace(data=data, status=status_code)
        with patch.object(api, "_get_manager", return_value=self.manager):
            return await getattr(view, method)(*args, **kwargs)

    async def one(self, method: str, txn_or_id, body=None, **kwargs) -> SimpleNamespace:
        lid = txn_or_id if isinstance(txn_or_id, str) else self.key(txn_or_id)
        return await self.call(api.FinanceDashboardRefundView, method, self.request(body, **kwargs), lid)


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["get", "put", "delete"])
async def test_non_admin_is_refused_on_one_booking(method) -> None:
    env = _Env()
    res = await env.one(method, env.refund, {"expenses": []}, admin=False)
    assert res.status == 403 and res.data == {"error": "admin_required"}
    assert env.store.manual == {}


@pytest.mark.asyncio
async def test_non_admin_is_refused_on_the_list() -> None:
    env = _Env()
    res = await env.call(api.FinanceDashboardRefundsView, "get", env.request(admin=False))
    assert res.status == 403


@pytest.mark.asyncio
async def test_list_answers_for_an_admin() -> None:
    env = _Env()
    res = await env.call(api.FinanceDashboardRefundsView, "get", env.request())
    assert res.status == 200
    assert set(res.data) == {"open_claims", "proposals", "matched"}


@pytest.mark.asyncio
async def test_get_unknown_booking_is_404() -> None:
    env = _Env()
    res = await env.one("get", "key-giro|id:nope")
    assert res.status == 404 and res.data == {"error": "unknown_booking"}


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [None, [], "expenses", 5])
async def test_put_needs_an_object_body(body) -> None:
    env = _Env()
    res = await env.one("put", env.refund, body)
    assert res.status == 400 and res.data == {"error": "invalid_body"}


@pytest.mark.asyncio
async def test_put_with_unparsable_json_is_invalid_body() -> None:
    env = _Env()
    res = await env.one("put", env.refund, bad_json=True)
    assert res.status == 400 and res.data == {"error": "invalid_body"}


@pytest.mark.asyncio
async def test_put_on_an_unknown_booking_is_404() -> None:
    env = _Env()
    res = await env.one("put", "key-giro|id:nope", {"expenses": []})
    assert res.status == 404 and res.data == {"error": "unknown_booking"}


@pytest.mark.asyncio
async def test_put_on_an_expense_is_not_a_refund() -> None:
    env = _Env()
    res = await env.one("put", env.bill, {"expenses": []})
    assert res.status == 400 and res.data == {"error": "not_a_refund"}
    assert env.store.manual == {}


@pytest.mark.asyncio
async def test_put_naming_a_missing_or_positive_booking_is_unknown_expense() -> None:
    env = _Env()
    for expenses in (["key-giro|id:nope"], [env.key(env.refund)]):
        res = await env.one("put", env.refund, {"expenses": expenses})
        assert res.status == 400 and res.data == {"error": "unknown_expense"}
    assert env.store.manual == {}


@pytest.mark.asyncio
async def test_put_with_too_many_ids_is_invalid_expenses() -> None:
    env = _Env()
    res = await env.one("put", env.refund, {"expenses": "not-a-list"})
    assert res.status == 400 and res.data["error"] == "invalid_expenses"
    bills = [_row(f"x{i}", date(2026, 5, 1), -1, "Apotheke A") for i in range(MAX_EXPENSES + 1)]
    env.txns.extend(bills)
    res = await env.one("put", env.refund, {"expenses": [env.key(b) for b in bills]})
    assert res.status == 400 and res.data["error"] == "invalid_expenses"
    assert env.store.manual == {}


@pytest.mark.asyncio
async def test_valid_put_saves_and_reads_back_as_manual() -> None:
    env = _Env()
    rid, oid = env.key(env.refund), env.key(env.other)
    res = await env.one("put", env.refund, {"expenses": [oid]})
    assert res.status == 200
    assert env.store.manual == {rid: [oid]}
    assert env.store._store._data == {"manual": {rid: [oid]}}  # saved
    assert res.data["kind"] == "refund" and res.data["source"] == "manual"
    assert [(r["id"], r["refunded"]) for r in res.data["allocated"]] == [(oid, 60.0)]

    again = await env.one("get", env.refund)
    assert again.status == 200 and again.data["source"] == "manual"
    assert [r["id"] for r in again.data["allocated"]] == [oid]


@pytest.mark.asyncio
async def test_expense_side_lists_the_refund_that_pays_it_back() -> None:
    env = _Env()
    rid, oid = env.key(env.refund), env.key(env.other)
    await env.one("put", env.refund, {"expenses": [oid]})
    res = await env.one("get", env.other)
    assert res.status == 200 and res.data["kind"] == "expense"
    assert [(r["id"], r["refunded"]) for r in res.data["refunded"]] == [(rid, 60.0)]


@pytest.mark.asyncio
async def test_empty_put_is_a_manual_no_expense() -> None:
    env = _Env()
    rid = env.key(env.refund)
    res = await env.one("put", env.refund, {"expenses": []})
    assert res.status == 200
    assert env.store.manual == {rid: []}
    assert res.data["source"] == "manual" and res.data["allocated"] == []


@pytest.mark.asyncio
async def test_delete_goes_back_to_the_automatic_match() -> None:
    env = _Env()
    await env.one("put", env.refund, {"expenses": []})
    res = await env.one("delete", env.refund)
    assert res.status == 200
    assert env.store.manual == {}
    assert res.data["source"] != "manual"


@pytest.mark.asyncio
async def test_delete_on_an_unknown_booking_is_404() -> None:
    env = _Env()
    res = await env.one("delete", "key-giro|id:nope")
    assert res.status == 404 and res.data == {"error": "unknown_booking"}
