"""Costs still to come on Start: read from the contracts that still run.

A payment that ended long ago came up every month forever, while yearly
contracts and due days 29-31 never did. Invented figures only.
"""

from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.finance_dashboard import notify
from custom_components.finance_dashboard.budget_plan import BudgetPlan
from custom_components.finance_dashboard.contracts import Contract, build_contracts
from custom_components.finance_dashboard.home import (
    _upcoming_contracts,
    _upcoming_recurring,
    build_home,
)
from custom_components.finance_dashboard.household_summary import owner_lookup
from custom_components.finance_dashboard.pots import Pot
from tests.test_contracts import blank_store, monthly, txn

TODAY = date(2026, 4, 15)
END = date(2026, 4, 30)
NOW = datetime(2026, 4, 15, 12, 0).astimezone()
SHARED = {"_account_type": "shared", "_account_person": ""}
POTS = [Pot("fun", "Freizeit", "shared", 300.0, ["media"])]


def _contracts(rows, store=None, today=TODAY) -> list[dict]:
    rows = [
        {**SHARED, "_account_key": "acc0", "_ledger_id": f"l{i}", **row}
        for i, row in enumerate(rows)
    ]
    return build_contracts(
        rows, store or blank_store(), today=today, owner_of=owner_lookup(None)
    )


def _due(contracts, today=TODAY, end=END, viewer=None) -> list[tuple[str, float]]:
    rows = _upcoming_contracts(contracts, today, end, viewer)
    return [(r["date"].isoformat(), r["amount"]) for r in rows]


def _home(contracts, txs=(), *, person=None, admin=True, recurring=None):
    return build_home(
        accounts=[], transactions=list(txs), plan=BudgetPlan(), pots=POTS,
        recurring=recurring or [], banks=[], as_of=NOW, now=NOW, person=person,
        view="person" if person else "household", horizon="cycle",
        include_recent=admin, contracts=contracts,
    )


def _debits(day: int, months, amount=-20.0, name="Streamly") -> list[dict]:
    return [txn(date(2026, m, day).isoformat(), amount, name, "media") for m in months]


def test_a_running_contract_comes_up_once() -> None:
    assert _due(_contracts(_debits(20, (1, 2, 3)))) == [("2026-04-20", 20.0)]


def test_a_payment_that_ended_long_ago_is_not_upcoming() -> None:
    old = _contracts(monthly([-20] * 12, name="OldGym", start=date(2024, 1, 20)))
    assert [c["status"] for c in old] == ["ended"]
    assert _due(old) == []


def test_one_already_booked_this_month_is_not_shown() -> None:
    assert _due(_contracts(_debits(10, (1, 2, 3, 4)))) == []


def test_one_due_days_ago_and_not_booked_yet_counts_as_today() -> None:
    assert _due(_contracts(_debits(14, (1, 2, 3)))) == [("2026-04-15", 20.0)]
    # past the tolerance it is missing, not late
    (missing,) = _contracts(_debits(6, (1, 2, 3)))
    assert missing["status"] == "missing" and _due([missing]) == []


def test_due_days_at_the_end_of_the_month() -> None:
    rows = [
        txn(day, -800, "Vermieter", "housing_cold")
        for day in ("2025-12-31", "2026-01-31", "2026-02-28", "2026-03-31")
    ]
    assert _due(_contracts(rows)) == [("2026-04-30", 800.0)]


def test_yearly_and_quarterly_contracts_come_up() -> None:
    rows = [txn(f"{y}-04-25", -120, "Haftpflicht", "insurance") for y in (2024, 2025)]
    rows += [txn(d, -55, "Rundfunk", "media") for d in ("2025-07-20", "2025-10-20", "2026-01-20")]
    assert sorted(_due(_contracts(rows))) == [("2026-04-20", 55.0), ("2026-04-25", 120.0)]


def test_a_weekly_contract_comes_up_every_week() -> None:
    base = {
        "status": "active", "interval": "weekly", "plan_amount": -9.0, "kind": "subscription",
        "next_expected": "2026-04-16", "creditor": "kiste", "owner": "shared",
    }
    assert [d for d, _ in _due([base])] == ["2026-04-16", "2026-04-23", "2026-04-30"]
    # a habit is in the pots' daily spending already
    assert _due([{**base, "kind": "regular"}]) == []


def test_a_cancelled_contract_stops_after_its_end() -> None:
    store = blank_store()
    (c,) = _contracts(_debits(20, (1, 2, 3)), store)
    store.contracts[c["id"]] = Contract(c["id"], cancelled_to="2026-04-18")
    assert _due(_contracts(_debits(20, (1, 2, 3)), store)) == []
    store.contracts[c["id"]] = Contract(c["id"], cancelled_to="2026-05-31")
    running = _contracts(_debits(20, (1, 2, 3)), store)
    assert [d for d, _ in _due(running, end=date(2026, 7, 31))] == ["2026-04-20", "2026-05-20"]


def test_kein_vertrag_and_candidates_stay_out() -> None:
    store = blank_store()
    rows = _debits(20, (1, 2, 3))
    (c,) = _contracts(rows, store)
    store.contracts[c["id"]] = Contract(c["id"], review="not_contract")
    assert _due(_contracts(rows, store)) == []
    assert _due([{**c, "candidate": True}]) == []


def test_a_contract_added_by_hand_is_not_due_again_after_its_payment() -> None:
    manual = {
        "status": "active", "interval": "monthly", "plan_amount": -30.0, "kind": "contract",
        "next_expected": "2026-04-16", "creditor": "Verein", "owner": "shared", "assigned": [],
    }
    assert _due([manual]) == [("2026-04-16", 30.0)]
    assert _due([{**manual, "assigned": [{"date": "2026-04-14"}]}]) == []


def test_a_personal_contract_is_not_named_in_the_household() -> None:
    rows = [
        {**row, "_owner_override": "Anna", "_owner_scope": "merchant"}
        for row in _debits(20, (1, 2, 3))
    ]
    contracts = _contracts(rows)
    assert _home(contracts)["next_all"] == []
    (line,) = _home(contracts, person="Anna")["next_all"]
    assert line == {"date": "2026-04-20", "label": "Streamly", "amount": 20.0, "pending": False}
    # nobody's yet: no shared cost either
    assert _home([{**contracts[0], "owner": ""}])["next_all"] == []


def test_a_contract_only_the_ai_calls_shared_counts_but_is_not_named_to_others() -> None:
    (c,) = _contracts(_debits(20, (1, 2, 3)))
    private = [{**c, "owner_private": "Anna"}]
    member = _home(private, admin=False)
    assert member["next_all"] == [] and member["projection"]["upcoming"] == 20.0
    assert [r["label"] for r in _home(private)["next_all"]] == ["Streamly"]


def test_its_pending_booking_replaces_a_renamed_contract() -> None:
    (c,) = _contracts(_debits(20, (1, 2, 3)))
    pending = {**txn("2026-04-18", -20, "Streamly", "media"), **SHARED, "_status": "pending"}
    out = _home([{**c, "display_name": "Unser Streaming"}], [pending])
    assert [(r["label"], r["pending"]) for r in out["next_all"]] == [("Streamly", True)]
    assert out["projection"]["upcoming"] == 20.0


# --- without the contract view -------------------------------------------------


def _pattern(**kw) -> dict:
    return {
        "creditor": "Gym", "average_amount": -20.0, "expected_day": 20,
        "last_seen": "2026-03-20", "category": "media", **kw,
    }


@pytest.mark.parametrize(
    ("pattern", "dates"),
    [
        (_pattern(), ["2026-04-20"]),
        (_pattern(last_seen="2024-12-20"), []),
        (_pattern(expected_day=31, last_seen="2026-03-31"), ["2026-04-30"]),
        (_pattern(expected_day=14, last_seen="2026-03-14"), ["2026-04-15"]),
        (_pattern(expected_day=14, last_seen="2026-04-14"), []),
        (_pattern(expected_day=6, last_seen="2026-03-06"), []),
        (_pattern(expected_day=14, last_seen=None), []),
    ],
)
def test_the_monthly_patterns_stand_in(pattern, dates) -> None:
    rows = _upcoming_recurring([pattern], {}, TODAY, END)
    assert [r["date"].isoformat() for r in rows] == dates


def test_a_late_payment_of_last_month_counts_as_today() -> None:
    late = _pattern(expected_day=30, last_seen="2026-02-28")
    rows = _upcoming_recurring([late], {}, date(2026, 4, 2), END)
    assert [r["date"].isoformat() for r in rows] == ["2026-04-02", "2026-04-30"]


def test_the_contract_view_wins_over_the_patterns() -> None:
    assert _home([], recurring=[_pattern()])["next_all"] == []
    assert len(_home(None, recurring=[_pattern()])["next_all"]) == 1


async def test_the_shortfall_check_reads_the_contracts_without_writing() -> None:
    seen: list = []

    def get_home(**kw):
        seen.append(kw["contracts"])
        return {"view": kw["view"]}

    manager = SimpleNamespace(
        async_contracts=AsyncMock(return_value=["c"]), get_home=get_home,
        persons=[{"name": "Anna"}],
    )
    contracts = await notify._home_contracts(manager)
    notify._projected_shortfalls(manager, TODAY, contracts)
    assert seen == [["c"], ["c"]]
    manager.async_contracts.assert_awaited_once_with(persist=False)

    manager.async_contracts.side_effect = RuntimeError("no store")
    assert await notify._home_contracts(manager) is None
