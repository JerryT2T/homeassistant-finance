"""Pots: model, store, status thresholds, carry-over and week status. Invented figures."""

from __future__ import annotations

from datetime import date
from unittest.mock import MagicMock, patch

import pytest

from custom_components.finance_dashboard.pots import (
    Pot,
    PotStore,
    pot_status,
    status_for,
    week_status,
)
from tests.fakes import FakeStore

# Cycle of 30 days, pot budget 300 -> 10 EUR per day.
CYCLE = (date(2026, 4, 1), date(2026, 4, 30))


def _pot(budget: float = 300.0, kind: str = "spend") -> Pot:
    return Pot(id="p", name="Food", owner="shared", cycle_budget=budget,
               category_keys=["food"], kind=kind)


def _b(day: int, amount: float, *, pending: bool = False, month: int = 4) -> dict:
    return {"date": date(2026, month, day), "amount": amount, "category": "food",
            "pending": pending, "label": "x"}


def test_balance_carries_unspent_days_forward_inside_the_cycle() -> None:
    # Day 10: 100 earned, 40 spent -> 60 available.
    st = pot_status(_pot(), [_b(3, 40.0)], CYCLE, date(2026, 4, 10))
    assert st["balance"] == 60.0
    assert st["per_day_typical"] == 10.0
    assert st["linear_to_date"] == 100.0
    assert st["spent"] == 40.0


def test_balance_resets_at_cycle_start() -> None:
    # Previous-cycle spending (in March) does not touch the new cycle.
    st = pot_status(_pot(), [_b(28, 500.0, month=3)], CYCLE, date(2026, 4, 1))
    assert st["balance"] == 10.0
    assert st["spent"] == 0.0


def test_status_thresholds_are_ten_percent() -> None:
    assert status_for(100.0, 100.0) == "good"
    assert status_for(110.0, 100.0) == "knapp"
    assert status_for(110.01, 100.0) == "over"
    assert status_for(0.01, 0.0) == "over"


def test_pot_status_values_good_knapp_over() -> None:
    today = date(2026, 4, 10)  # linear 100
    assert pot_status(_pot(), [_b(2, 100.0)], CYCLE, today)["status"] == "good"
    assert pot_status(_pot(), [_b(2, 108.0)], CYCLE, today)["status"] == "knapp"
    assert pot_status(_pot(), [_b(2, 130.0)], CYCLE, today)["status"] == "over"


def test_pending_bookings_are_not_spent() -> None:
    st = pot_status(_pot(), [_b(10, 50.0, pending=True)], CYCLE, date(2026, 4, 10))
    assert st["spent"] == 0.0


def test_carry_in_week_only_counts_earlier_weeks_of_the_cycle() -> None:
    # 2026-04-13 is a Monday; before it: 12 days earned = 120, spent 30.
    st = pot_status(_pot(), [_b(5, 30.0), _b(14, 20.0)], CYCLE, date(2026, 4, 15))
    assert st["carry_in_week"] == 90.0
    # First week of the cycle: nothing carried in.
    first = pot_status(_pot(), [_b(2, 5.0)], CYCLE, date(2026, 4, 2))
    assert first["carry_in_week"] == 0.0


def test_reserve_pot_accumulates_like_a_spend_pot() -> None:
    st = pot_status(_pot(150.0, "reserve"), [], CYCLE, date(2026, 4, 10))
    assert st["balance"] == 50.0


def test_week_status_daily_actual_and_carry() -> None:
    pots = [_pot()]
    bookings = [_b(5, 30.0), _b(14, 12.0), _b(15, 8.0)]
    ws = week_status(pots, bookings, CYCLE, date(2026, 4, 15))  # Wed
    assert ws["start"] == "2026-04-13" and ws["end"] == "2026-04-19"
    assert [d["actual"] for d in ws["days"]][:3] == [0.0, 12.0, 8.0]
    assert ws["daily_budget"] == 10.0
    assert ws["carry_over"] == 90.0  # 12 earlier days x 10 minus 30
    assert ws["days"][3]["future"] is True


def test_week_carry_never_reaches_before_the_cycle_start() -> None:
    # Overspend in March must not leak into the first week of April.
    ws = week_status([_pot()], [_b(28, 900.0, month=3)], CYCLE, date(2026, 4, 2))
    assert ws["carry_over"] == 0.0
    assert [d["in_cycle"] for d in ws["days"]][:2] == [False, False]  # Mon/Tue 30/31 Mar


def test_zero_carry_line_is_clamped_at_zero_when_carry_eats_the_week() -> None:
    # Overspent 400 in the first 12 days -> carry deeply negative.
    bookings = [_b(3, 400.0)]
    ws = week_status([_pot()], bookings, CYCLE, date(2026, 4, 15))
    assert ws["carry_over"] < -70
    assert ws["week_budget"] == 0.0
    assert ws["zero_carry_line"] == [0.0] * 7
    assert ws["linear_line"] == [0.0] * 7


def test_zero_carry_line_is_linear_when_budget_left() -> None:
    ws = week_status([_pot()], [], CYCLE, date(2026, 4, 15))
    assert ws["zero_carry_line"][:3] == [10.0, 20.0, 30.0]
    assert ws["zero_carry_line"][6] == 70.0


def test_week_upcoming_includes_pending_with_flag() -> None:
    bookings = [_b(16, 25.0, pending=True), _b(15, 4.0)]
    ws = week_status([_pot()], bookings, CYCLE, date(2026, 4, 15))
    assert ws["upcoming"]["sum"] == 25.0
    assert ws["upcoming"]["items"][0]["pending"] is True


def test_week_counts_a_booking_only_for_a_pot_of_its_owner_and_category() -> None:
    # Shared pot covers food, Alice's pot leisure. Alice's own food purchase got
    # in through her pot but no pot of hers covers food: it counts nowhere.
    pots = [
        _pot(),
        Pot(id="f", name="Freizeit", owner="Alice", cycle_budget=300.0, category_keys=["leisure"]),
    ]
    alice_food = {**_b(14, 50.0), "owner": "Alice"}
    shared_food = {**_b(14, 7.0), "owner": "shared"}
    alice_fun = {**_b(14, 3.0), "owner": "Alice", "category": "leisure"}
    early = {**_b(3, 40.0), "owner": "Alice"}  # earlier this cycle: no carry effect
    ws = week_status(pots, [alice_food, shared_food, alice_fun, early], CYCLE, date(2026, 4, 15))
    assert ws["spent"] == 10.0
    assert ws["carry_over"] == 240.0  # 12 days x 20, nothing spent by the pots
    pending = {**_b(16, 9.0, pending=True), "owner": "Alice"}
    ws = week_status(pots, [pending], CYCLE, date(2026, 4, 15))
    assert ws["upcoming"]["items"] == []


def test_week_respects_a_pot_bound_to_an_account() -> None:
    # Pot A (cat1) only counts account X; unbound pot B (cat2) of the same owner
    # pulls in a cat1 booking from account Y, which must not count for A.
    pots = [
        Pot(id="a", name="A", owner="shared", cycle_budget=300.0, category_keys=["cat1"],
            account_keys=["X"]),
        Pot(id="b", name="B", owner="shared", cycle_budget=300.0, category_keys=["cat2"]),
    ]
    other_account = {**_b(14, 25.0), "category": "cat1", "owner": "shared", "account_key": "Y"}
    own_account = {**_b(14, 5.0), "category": "cat1", "owner": "shared", "account_key": "X"}
    ws = week_status(pots, [other_account, own_account], CYCLE, date(2026, 4, 15))
    assert ws["spent"] == 5.0


@pytest.mark.parametrize(
    "bad",
    [
        {"name": ""},
        {"name": "x", "cycle_budget": -1},
        {"name": "x", "cycle_budget": "abc"},
        {"name": "x", "kind": "bogus"},
        {"name": "x", "category_keys": "food"},
    ],
)
def test_pot_validation_rejects_bad_input(bad: dict) -> None:
    with pytest.raises(ValueError):
        Pot.from_dict(bad)


@pytest.mark.asyncio
async def test_pot_store_roundtrip_and_unique_ids() -> None:
    with patch("custom_components.finance_dashboard.pots.Store", FakeStore):
        store = PotStore(MagicMock())
        await store.async_load()
        a = await store.async_upsert(Pot.from_dict({"name": "Food", "owner": "Anna"}),
                                     replace_existing=False)
        b = await store.async_upsert(Pot.from_dict({"name": "Food", "owner": "Anna"}),
                                     replace_existing=False)
        assert a.id != b.id
        again = PotStore(MagicMock())
        again._store = store._store
        assert len(await again.async_load()) == 2
        assert await store.async_delete(a.id) is True
        assert await store.async_delete("nope") is False


async def _manager_with_store():
    """A bare manager whose pot store is a real ``PotStore`` on a fake Store."""
    from custom_components.finance_dashboard.manager import FinanceDashboardManager

    mgr = FinanceDashboardManager.__new__(FinanceDashboardManager)
    mgr._pot_store = PotStore(MagicMock())
    await mgr._pot_store.async_load()
    return mgr


@pytest.mark.asyncio
async def test_pot_edit_keeps_account_binding_and_auto_marker() -> None:
    """A sheet edit or budget shift sends only the sheet's fields: the rest stays."""
    with patch("custom_components.finance_dashboard.pots.Store", FakeStore):
        mgr = await _manager_with_store()
        created = await mgr.async_save_pot({
            "name": "Taschengeld", "owner": "Anna", "cycle_budget": 100,
            "account_keys": ["k1"], "auto": "remainder",
        }, replace=False)
        reserve = await mgr.async_save_pot({
            "name": "Rücklage", "kind": "reserve", "cycle_budget": 50, "account_key": "k2",
        }, replace=False)

        await mgr.async_save_pot({
            "id": created["id"], "name": "Taschengeld", "owner": "Anna", "kind": "spend",
            "category_keys": ["food"], "cycle_budget": 80,
        }, replace=True)
        await mgr.async_save_pot({
            "id": reserve["id"], "name": "Rücklage", "owner": "shared", "kind": "reserve",
            "category_keys": [], "cycle_budget": 60,
        }, replace=True)

        pot = mgr._pot_store.get(created["id"])
        assert pot.cycle_budget == 80 and pot.category_keys == ["food"]
        assert pot.account_keys == ["k1"] and pot.auto == "remainder"
        assert mgr._pot_store.get(reserve["id"]).account_key == "k2"
        assert len(mgr._pot_store.pots) == 2


@pytest.mark.asyncio
async def test_pot_edit_can_still_clear_a_field_explicitly() -> None:
    with patch("custom_components.finance_dashboard.pots.Store", FakeStore):
        mgr = await _manager_with_store()
        created = await mgr.async_save_pot(
            {"name": "Food", "account_keys": ["k1"]}, replace=False)
        await mgr.async_save_pot(
            {"id": created["id"], "name": "Food", "account_keys": None}, replace=True)
        assert mgr._pot_store.get(created["id"]).account_keys is None
        with pytest.raises(KeyError):
            await mgr.async_save_pot({"id": "nope", "name": "X"}, replace=True)


def test_pot_category_keys_are_bounded() -> None:
    from custom_components.finance_dashboard.pots import MAX_CATEGORY_KEYS, MAX_KEY_LEN

    with pytest.raises(ValueError):
        Pot.from_dict(
            {"name": "x", "category_keys": [f"c{i}" for i in range(MAX_CATEGORY_KEYS + 1)]}
        )
    pot = Pot.from_dict({"name": "x", "category_keys": ["a" * 5000, "food"]})
    assert pot.category_keys == ["a" * MAX_KEY_LEN, "food"]
    # unknown (custom) categories stay allowed: stored pots use them
    custom = Pot.from_dict({"name": "x", "category_keys": ["my_custom"]})
    assert custom.category_keys == ["my_custom"]


@pytest.mark.asyncio
async def test_pot_store_refuses_a_pot_past_the_cap() -> None:
    from custom_components.finance_dashboard.pots import MAX_POTS

    with patch("custom_components.finance_dashboard.pots.Store", FakeStore):
        store = PotStore(MagicMock())
        await store.async_load()
        store._pots = [Pot(f"p{i}", f"P{i}", "shared", 1.0, []) for i in range(MAX_POTS)]
        with pytest.raises(ValueError):
            await store.async_upsert(Pot.from_dict({"name": "One more"}), replace_existing=False)
        # editing an existing pot is still possible at the cap
        edited = Pot.from_dict({"id": "p0", "name": "P0", "cycle_budget": 5})
        assert (await store.async_upsert(edited, replace_existing=True)).cycle_budget == 5
