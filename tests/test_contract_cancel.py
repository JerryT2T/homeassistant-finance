"""#157: a contract marked as cancelled ("gekündigt zum") stops warning and ends on its own."""

from __future__ import annotations

from datetime import date

import pytest

from custom_components.finance_dashboard.contracts import (
    Contract,
    ContractError,
    ContractStore,
    aggregate_view,
    build_contracts,
)
from custom_components.finance_dashboard.recurring import add_months


def txn(day: str, amount: float, name: str = "Fitnessstudio"):
    return {
        "_status": "booked",
        "bookingDate": day,
        "creditorName": name,
        "transactionAmount": {"amount": str(amount), "currency": "EUR"},
        "category": "leisure",
    }


def monthly(n: int, start=date(2026, 1, 10)):
    return [txn(add_months(start, i).isoformat(), -30) for i in range(n)]


def blank_store() -> ContractStore:
    store = ContractStore.__new__(ContractStore)
    store.contracts, store.notified, store.aliases, store.manual = {}, set(), {}, {}
    store._aliases_changed = False  # noqa: SLF001
    return store


def _one(rows, store, today):
    (item,) = build_contracts(rows, store, today=today)
    return item


def _cancel(store, rows, today, end):
    sid = _one(rows, store, today)["id"]
    c = store.get(sid)
    c.apply({"kind": "contract", "start": "2026-01-10", "min_term_months": 12,
             "renewal_months": 12, "notice_value": 1, "notice_unit": "months",
             "notice_reference": "end_of_term", "cancelled_to": end})
    store.contracts[sid] = c
    return _one(rows, store, today)


def test_cancel_date_is_validated_and_clearable() -> None:
    c = Contract(series_id="x")
    c.apply({"cancelled_to": "2026-09-30"})
    assert c.cancelled_to == "2026-09-30"
    assert c.to_dict()["cancelled_to"] == "2026-09-30"
    with pytest.raises(ContractError) as err:
        c.apply({"cancelled_to": "30.09.2026"})
    assert err.value.code == "invalid_cancelled_to"
    c.apply({"cancelled_to": None})
    assert c.cancelled_to is None


def test_uncancelled_contract_still_warns() -> None:
    store = blank_store()
    rows = monthly(6)  # payments Jan..Jun 2026
    sid = _one(rows, store, date(2026, 6, 15))["id"]
    c = store.get(sid)
    c.apply({"kind": "contract", "start": "2026-01-10", "min_term_months": 12,
             "renewal_months": 12, "notice_value": 1, "notice_unit": "months",
             "notice_reference": "end_of_term"})
    store.contracts[sid] = c
    item = _one(rows, store, date(2026, 12, 1))
    assert item["next_deadline"] is not None and item["cancelled"] is None


def test_cancelled_before_end_date_no_deadline_and_still_active() -> None:
    store = blank_store()
    rows = monthly(6)
    item = _cancel(store, rows, date(2026, 6, 15), "2026-07-31")
    assert item["cancelled"] == {"end": "2026-07-31", "paid_after": False}
    assert item["next_deadline"] is None and item["days_until_deadline"] is None
    assert item["notice_due_soon"] is False
    assert item["special_termination_available"] is False
    assert item["status"] == "active"
    assert item["next_expected"] == "2026-07-10"  # the last regular payment is still due


def test_cancelled_contract_ends_after_its_last_day() -> None:
    store = blank_store()
    rows = monthly(7)  # last payment 2026-07-10
    item = _cancel(store, rows, date(2026, 8, 5), "2026-07-31")
    assert item["status"] == "ended"
    assert item["next_expected"] is None  # nothing is due after the end


def test_payment_after_cancellation_is_flagged_and_keeps_it_open() -> None:
    store = blank_store()
    rows = monthly(8)  # a payment on 2026-08-10, after the end on 07-31
    item = _cancel(store, rows, date(2026, 8, 15), "2026-07-31")
    assert item["cancelled"]["paid_after"] is True
    assert item["status"] != "ended"
    # members see the same state in the reduced view
    view = aggregate_view(item)
    assert view["cancelled"] == {"end": "2026-07-31", "paid_after": True}


def test_unreadable_cancel_date_does_not_lose_the_terms() -> None:
    c = Contract.from_dict("x", {"min_term_months": 24, "cancelled_to": "garbage"})
    assert c.min_term_months == 24
    assert c.cancelled_to is None
