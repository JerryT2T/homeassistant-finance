"""The PayPal mirror: pending debits, and the user undoing an automatic pair. Invented figures."""

from __future__ import annotations

import asyncio
from datetime import date, timedelta

import pytest

from custom_components.finance_dashboard import review as rv
from custom_components.finance_dashboard.counted import (
    MOVEMENT_PAYPAL,
    MOVEMENT_TOPUP,
    counted_transactions,
    is_income_line,
    movement_reasons,
    paypal_mirrors,
)
from custom_components.finance_dashboard.data_store import strip_derived
from custom_components.finance_dashboard.home import build_home
from custom_components.finance_dashboard.household_summary import Classifier
from custom_components.finance_dashboard.labels import booking_key
from custom_components.finance_dashboard.manager._questions import QuestionError
from custom_components.finance_dashboard.merchants import MerchantMemory
from custom_components.finance_dashboard.pots import Pot
from tests.fakes import FakeStore
from tests.test_numbers_overhaul import ACCOUNTS, NOW, SALARIES, _ledger_manager, pp_line, tx

PAYPAL = "PayPal Europe S.a r.l."


def _pending(amount, day, acc="a1", **extra):
    return tx(acc, amount, day, PAYPAL, _status="pending", **extra)


# ---------------------------------------------------------------------------
# pending lines
# ---------------------------------------------------------------------------


def test_pending_debit_is_the_mirror_of_its_booked_paypal_line():
    line = pp_line(-85, 14, "Modehaus", cat="clothing")
    debit = _pending(-85, 16)
    assert movement_reasons([debit, line], ACCOUNTS) == {id(debit): MOVEMENT_PAYPAL}
    assert counted_transactions([debit, line], ACCOUNTS, include_pending=True) == [line]


def _home(txs):
    pot = Pot("clothes", "Kleidung", "shared", 300.0, ["clothing"])
    return build_home(accounts=ACCOUNTS, transactions=txs, plan=None, pots=[pot], recurring=[],
                      banks=[], as_of=NOW, now=NOW, person=None, view="household",
                      horizon="cycle")


def test_pending_debit_of_a_booked_paypal_purchase_is_not_upcoming():
    salaries = [dict(t) for t in SALARIES]
    line = pp_line(-85, 14, "Modehaus", cat="clothing")
    out = _home([*salaries, line, _pending(-85, 16, "s1", cat="clothing")])
    assert out["next"] == [] and out["next_all"] == [] and out["next_total"] == 0
    assert "85" not in str(out["projection"])

    # Without the PayPal line the pending debit is the only trace: still to come.
    alone = _home([*salaries, _pending(-85, 16, "s1", cat="clothing")])
    assert alone["next_total"] == 1
    assert alone["projection"] != out["projection"]


def test_booked_debit_is_not_dropped_for_a_pending_paypal_line():
    debit = tx("a1", -85, 10, PAYPAL)
    line = pp_line(-85, 10, "Modehaus", _status="pending")
    # the debit counts; the pending line is the same spend, no cost to come
    assert movement_reasons([debit, line], ACCOUNTS) == {id(line): MOVEMENT_PAYPAL}
    assert counted_transactions([debit, line], ACCOUNTS) == [debit]
    assert counted_transactions([debit, line], ACCOUNTS, include_pending=True) == [debit]


def test_pending_debit_pairs_with_a_pending_paypal_line():
    debit, line = _pending(-85, 10), pp_line(-85, 10, "Modehaus", _status="pending")
    assert movement_reasons([debit, line], ACCOUNTS) == {id(debit): MOVEMENT_PAYPAL}


def test_booked_debit_chooses_before_a_pending_one():
    line = pp_line(-85, 10, "Modehaus")
    pending, debit = _pending(-85, 10), tx("a1", -85, 12, PAYPAL)
    assert movement_reasons([pending, debit, line], ACCOUNTS) == {id(debit): MOVEMENT_PAYPAL}


# ---------------------------------------------------------------------------
# a rejected pair
# ---------------------------------------------------------------------------


def test_rejected_pair_counts_both_lines_once_and_restore_undoes_it():
    debit, line = tx("a1", -85, 10, PAYPAL), pp_line(-85, 10, "Modehaus")
    txs = [debit, line]
    assert counted_transactions(txs, ACCOUNTS) == [line]
    debit["_paypal_link_rejected"] = True
    assert counted_transactions(txs, ACCOUNTS) == [debit, line]
    assert movement_reasons(txs, ACCOUNTS) == {}
    debit.pop("_paypal_link_rejected")
    assert counted_transactions(txs, ACCOUNTS) == [line]


def test_rejected_debit_leaves_its_line_to_another_debit():
    first, second = tx("a1", -85, 10, PAYPAL), tx("a1", -85, 11, PAYPAL)
    line = pp_line(-85, 10, "Modehaus")
    first["_paypal_link_rejected"] = True
    assert movement_reasons([first, second, line], ACCOUNTS) == {id(second): MOVEMENT_PAYPAL}


def test_rejected_pair_never_turns_its_funding_credit_into_income():
    debit, line = tx("a1", -85, 10, PAYPAL), pp_line(-85, 10, "Modehaus")
    credit = pp_line(85, 10, "Bank Einzug")
    txs = [debit, credit, line]
    reasons = movement_reasons(txs, ACCOUNTS)
    assert reasons == {id(debit): MOVEMENT_PAYPAL, id(credit): MOVEMENT_TOPUP}
    assert is_income_line(credit)  # only its pairing keeps it out of the income
    debit["_paypal_link_rejected"] = True
    assert movement_reasons(txs, ACCOUNTS) == {id(credit): MOVEMENT_TOPUP}
    assert counted_transactions(txs, ACCOUNTS) == [debit, line]


def test_the_stamp_is_derived_and_never_stored():
    assert "_paypal_link_rejected" not in strip_derived({"_paypal_link_rejected": True, "x": 1})


# ---------------------------------------------------------------------------
# memory
# ---------------------------------------------------------------------------


def test_memory_keeps_the_rejection_across_a_restart():
    store = FakeStore()
    mem = MerchantMemory(store=store)
    row = {"_account_key": "k", "_ledger_id": "L1"}
    assert mem.set_paypal_link_rejected("k|L1", True) and mem.paypal_link_rejected(row)
    assert not mem.set_paypal_link_rejected("k|L1", True)  # nothing changed
    asyncio.run(mem.async_save())
    again = MerchantMemory(store=store)
    asyncio.run(again.async_load())
    assert again.paypal_link_rejected(row)
    assert not again.paypal_link_rejected({**row, "_account_key": "other"})
    # a booking that got a new ledger id keeps the decision
    assert again.rename_bookings({"k|L1": "k|L2"})
    assert again.paypal_link_rejected({**row, "_ledger_id": "L2"})
    assert again.set_paypal_link_rejected("k|L2", False)
    assert not again.paypal_link_rejected({**row, "_ledger_id": "L2"})


# ---------------------------------------------------------------------------
# review groups
# ---------------------------------------------------------------------------


def _links(txs):
    clf = Classifier(None, [], None, ["Anna", "Max"])
    return [g for g in rv.link_groups(txs, ACCOUNTS, {}, clf) if g["label"] != "own_transfers"]


def test_review_lists_each_pair_with_both_bookings():
    debit, line = tx("a1", -85, 10, PAYPAL), pp_line(-85, 10, "Modehaus")
    (group,) = _links([debit, line])
    assert group["kind"] == rv.KIND_PAYPAL and group["key"] == booking_key(debit)
    assert group["label"] == "Modehaus" and group["amount"] == 85
    assert [b["ledger_id"] for b in group["bookings"]] == [booking_key(debit), booking_key(line)]
    assert group["auto"] and not group["rejected"]

    debit["_paypal_link_rejected"] = True
    (group,) = _links([debit, line])
    assert group["rejected"] and group["confirmed"] and group["auto"]
    assert len(group["bookings"]) == 2  # what it was paired with
    (group,) = _links([debit])  # still listed, so it can be restored
    assert group["rejected"]


def test_review_keeps_the_pairs_reachable():
    first = date(2026, 1, 1)
    txs = []
    for i in range(rv.MAX_MIRROR_GROUPS + 5):
        day = (first + timedelta(days=i)).isoformat()
        for row in (tx("a1", -(10 + i), 1, PAYPAL), tx("pp", -(10 + i), 1, f"Shop {i}")):
            txs.append({**row, "bookingDate": day})
    oldest = txs[0]
    oldest["_paypal_link_rejected"] = True
    step = rv._step("links", _links(txs), set())
    pairs = [g for g in step["groups"] if g["kind"] == rv.KIND_PAYPAL]
    assert len(pairs) == rv.MAX_MIRROR_GROUPS + 1  # the rejected one is always there
    assert any(g["rejected"] and g["key"] == booking_key(oldest) for g in pairs)
    (rest,) = [g for g in step["groups"] if g["kind"] == rv.KIND_LINK]
    assert rest["count"] == 4
    assert len(paypal_mirrors(txs, ACCOUNTS)) == len(pairs) + rest["count"]


def test_pending_pair_is_shown_but_not_offered():
    line = pp_line(-85, 14, "Modehaus")
    (group,) = _links([_pending(-85, 16), line])
    assert group["kind"] == rv.KIND_LINK and group["key"] == "paypal"


# ---------------------------------------------------------------------------
# manager: reject and restore through the derive step
# ---------------------------------------------------------------------------


@pytest.fixture
def paypal_manager(monkeypatch):
    import custom_components.finance_dashboard.account_identity as identity

    monkeypatch.setattr(identity, "account_key", lambda a: f"key-{a.get('id')}")
    debit, line = tx("a1", -85, 10, PAYPAL), pp_line(-85, 10, "Modehaus")
    other = tx("a1", -12, 11, "Bäckerei")
    waiting, waiting_line = _pending(-9, 12), pp_line(-9, 12, "Streaming")
    mgr = _ledger_manager({"a1": [debit, other, waiting], "pp": [line, waiting_line]})
    mgr._memory = MerchantMemory(store=FakeStore())

    async def noop():
        return None

    mgr._async_refresh_contract_categories = noop
    mgr._push_coordinator = noop
    mgr._derive_from_ledger({})
    keys = {name: booking_key(row) for name, row in
            (("debit", debit), ("other", other), ("waiting", waiting), ("line", line))}
    return mgr, keys


def _counted_amounts(mgr):
    rows = counted_transactions(mgr._transactions, ACCOUNTS)
    return sorted(float(t["transactionAmount"]["amount"]) for t in rows)


def test_manager_rejects_and_restores_a_pair(paypal_manager):
    mgr, keys = paypal_manager
    before = _counted_amounts(mgr)
    assert before == [-85, -12, -9]
    out = asyncio.run(mgr.async_review_link(booking=keys["debit"], action="reject"))
    assert out == {"booking": keys["debit"], "action": "reject"}
    assert _counted_amounts(mgr) == [-85, -85, -12, -9]
    # a second press changes nothing, a re-derive keeps it, the ledger never stores it
    asyncio.run(mgr.async_review_link(booking=keys["debit"], action="reject"))
    mgr._derive_from_ledger({})
    assert _counted_amounts(mgr) == [-85, -85, -12, -9]
    rows = [t for acc in mgr._ledger.data["accounts"].values() for t in acc["transactions"]]
    assert not any("_paypal_link_rejected" in t for t in rows)
    asyncio.run(mgr.async_review_link(booking=keys["debit"], action="restore"))
    assert _counted_amounts(mgr) == before


@pytest.mark.parametrize(
    ("which", "action", "code"),
    [
        ("other", "reject", "not_changeable"),  # an ordinary purchase
        ("line", "reject", "not_changeable"),  # the counted side
        ("waiting", "reject", "not_changeable"),  # pending: its id will change
        ("nowhere", "reject", "unknown_booking"),
        ("debit", "confirm", "invalid_action"),
        (None, "reject", "invalid_id"),
    ],
)
def test_manager_refuses_what_is_no_pair(paypal_manager, which, action, code):
    mgr, keys = paypal_manager
    booking = None if which is None else keys.get(which, "key-a1|nowhere")
    with pytest.raises(QuestionError) as err:
        asyncio.run(mgr.async_review_link(booking=booking, action=action))
    assert err.value.code == code
    assert _counted_amounts(mgr) == [-85, -12, -9]
