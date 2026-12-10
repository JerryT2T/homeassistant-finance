"""Series detection: broken rhythms, confirmed contracts, parallel contracts, current price, merges.

The thread through all of it: a contract keeps its id, and with it everything
the user stored about it, and irregular shopping never becomes a contract.
Invented figures.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from custom_components.finance_dashboard.contracts import (
    Contract,
    ContractError,
    ContractStructure,
    answer_fields,
    build_contracts,
)
from custom_components.finance_dashboard.home import _price_insight
from custom_components.finance_dashboard.notify import detect_price_increases
from custom_components.finance_dashboard.questions import contract_questions
from custom_components.finance_dashboard.recurring import (
    add_months,
    detect_series,
    is_catch_up,
    plan_amount,
    price_level,
    series_id,
)
from tests.test_contracts import blank_store, monthly, txn


def _last(rows) -> date:
    return max(date.fromisoformat(r["bookingDate"]) for r in rows)


def _soon(rows, days: int = 5) -> date:
    return _last(rows) + timedelta(days=days)


def _find(contracts, sid):
    return next((c for c in contracts if c["id"] == sid), None)


# --- a gap anywhere in the history ---------------------------------------------


def _moved_day(after: int, first_after: date = date(2025, 12, 15)):
    rent = monthly([-800] * 12, name="Vermieter Muster", start=date(2024, 12, 1))
    return rent + monthly([-800] * after, name="Vermieter Muster", start=first_after)


def _paused_gym():
    gym = monthly([-30] * 12, name="Gym Muster", start=date(2024, 1, 10))
    return gym + monthly([-30] * 6, name="Gym Muster", start=date(2025, 7, 10))


def _phone_with_a_missed_month():
    amounts = [-50.2, -56.1, -52.4, -54.9, -51.3, -57.0, -53.3, -50.8, -55.6]
    rows = monthly(amounts, name="Telefon Muster", start=date(2025, 1, 12))
    return [r for i, r in enumerate(rows) if i != 4]


@pytest.mark.parametrize(
    "rows",
    [
        _moved_day(5),  # 45 days between two debits
        _moved_day(5, date(2025, 11, 15)),  # 14 days
        _moved_day(1),  # the first debit on the new day
        _paused_gym(),
        _phone_with_a_missed_month(),
    ],
)
def test_one_irregular_gap_does_not_hide_a_contract(rows):
    rows = sorted(rows, key=lambda r: r["bookingDate"])
    (s,) = detect_series(rows, today=_soon(rows))
    assert s["interval"] == "monthly"
    assert s["id"] == series_id(rows[0]["creditorName"], True)
    assert s["first_seen"] == rows[0]["bookingDate"] and s["occurrences"] == len(rows)
    assert s["status"] == "active"


def test_a_contract_with_a_gap_keeps_what_the_user_stored():
    rows = _moved_day(3)
    store = blank_store()
    (before,) = build_contracts(rows[:12], store, today=_soon(rows[:12]))
    store.contracts[before["id"]] = Contract(
        before["id"], display_name="Wohnung", owner="Alex", notice_value=3, notice_unit="months"
    )
    (after,) = build_contracts(rows, store, today=_soon(rows))
    assert after["id"] == before["id"]
    assert after["display_name"] == "Wohnung" and after["owner"] == "Alex"
    assert after["contract"]["notice_value"] == 3


def test_one_of_two_loans_with_a_gap_stays_a_contract_of_its_own():
    def loan(ref, amount, start, n):
        return monthly(
            [amount] * n, name="Musterbank AG", start=start,
            remittanceInformationUnstructured=f"Darlehen {ref}",
        )

    rows = loan("4711001", -250, date(2025, 1, 1), 14)
    rows += loan("4711002", -180, date(2025, 1, 1), 8) + loan("4711002", -180, date(2026, 1, 1), 2)
    out = detect_series(rows, today=_soon(rows))
    assert sorted((s["plan_amount"], s["occurrences"]) for s in out) == [(-250.0, 14), (-180.0, 10)]


@pytest.mark.parametrize(
    "offsets",
    [
        (0, 31, 59, 73, 121, 140, 204, 291),  # one chance run of three monthly purchases
        (0, 30, 58, 267),  # three in a row and one more
        (0, 12, 61, 75, 140, 171, 250),
        (0, 45, 52, 110, 119, 190, 201, 240),
    ],
)
def test_same_price_purchases_at_random_dates_are_no_contract(offsets):
    start = date(2025, 1, 4)
    rows = [txn((start + timedelta(days=o)).isoformat(), -19.99, "Buchladen") for o in offsets]
    assert detect_series(rows, today=_soon(rows)) == []


def test_irregular_weekly_shopping_is_no_contract():
    offsets = [0, 5, 13, 16, 27, 31, 45, 47, 52, 70, 74, 80]
    amounts = [-43.1, -38.9, -71.2, -40.0, -17.5, -39.4, -64.8, -12.3, -55.0, -48.2, -20.1, -33.3]
    rows = [
        txn((date(2026, 1, 3) + timedelta(days=o)).isoformat(), a, "Supermarkt")
        for o, a in zip(offsets, amounts, strict=True)
    ]
    for i, row in enumerate(rows):  # both partners shop there
        row["_account_key"] = f"acc{i % 2}"
    assert detect_series(rows, today=_soon(rows)) == []


# --- confirmed contracts stay listed ------------------------------------------------


def _yearly(days, amounts=(-480, -480), name="Versicherung Muster"):
    return [txn(d, a, name) for d, a in zip(days, amounts, strict=True)]


LATE_YEARLY = _yearly(("2025-01-10", "2026-01-22"))  # 377 days apart
LATE_MONTHLY = [txn(d, -40, "Verein Muster") for d in ("2026-01-05", "2026-02-17", "2026-03-17")]
JUMPY_YEARLY = _yearly(("2023-03-01", "2024-03-01", "2025-03-01"), (-400, -300, -380))
VERY_LATE = _yearly(("2024-01-10", "2025-03-10"))  # 60 days late


@pytest.mark.parametrize(
    ("rows", "fields"),
    [
        (LATE_YEARLY, {"review": "contract", "kind": "contract"}),
        (LATE_MONTHLY, {"review": "contract"}),
        (JUMPY_YEARLY, {"notice_value": 1, "notice_unit": "months"}),
        (VERY_LATE, {"interval": "yearly"}),
    ],
)
def test_a_confirmed_contract_survives_a_late_or_unusual_payment(rows, fields):
    today = _soon(rows)
    sid = series_id(rows[0]["creditorName"], True)
    assert build_contracts(rows, blank_store(), today=today) == []  # nobody confirmed it
    store = blank_store()
    store.contracts[sid] = Contract(sid)  # an answer taken back confirms nothing
    assert build_contracts(rows, store, today=today) == []
    store.contracts[sid].apply(fields)
    (c,) = build_contracts(rows, store, today=today)
    assert c["id"] == sid and not c["candidate"] and c["status"] == "active"
    assert c["occurrences"] == len(rows)
    if fields.get("kind") == "contract":
        assert c["interval"] == "yearly" and c["next_deadline"]
    store.contracts[sid].apply({"review": "not_contract"})
    assert build_contracts(rows, store, today=today) == []


def test_a_confirmed_subscription_does_not_absorb_the_shops_other_purchases():
    rows = monthly([-9.99, -9.99, -9.99], name="Marktplatz", start=date(2026, 1, 5))
    offsets = (3, 9, 14, 22, 33, 40, 47, 58, 66, 71, 80)
    amounts = (-31.2, -8.4, -120.0, -15.5, -44.0, -7.2, -63.0, -19.9, -5.5, -88.0, -27.0)
    rows += [
        txn((date(2026, 1, 5) + timedelta(days=o)).isoformat(), a, "Marktplatz")
        for o, a in zip(offsets, amounts, strict=True)
    ]
    rows = [r for r in rows if r["bookingDate"] != "2026-02-05"]  # the subscription breaks
    store = blank_store()
    sid = series_id("marktplatz", True)
    store.contracts[sid] = Contract(sid, review="contract")
    assert build_contracts(rows, store, today=_soon(rows)) == []


def test_many_similar_purchases_do_not_revive_a_confirmed_contract():
    # every amount near the median, but far more payments than a month allows
    offsets = [0, 11, 19, 35, 42, 58, 61, 79, 88, 104, 110, 127]
    rows = [
        txn((date(2026, 1, 2) + timedelta(days=o)).isoformat(), -20 - i % 5, "Marktplatz")
        for i, o in enumerate(offsets)
    ]
    store = blank_store()
    sid = series_id("marktplatz", True)
    store.contracts[sid] = Contract(sid, review="contract", interval="monthly")
    assert build_contracts(rows, store, today=_soon(rows)) == []


# --- two contracts with one payee -----------------------------------------------------


def _insurer(flip=False):
    rows = []
    for i in range(11):
        day = add_months(date(2025, 7, 1), i).isoformat()
        pair = [txn(day, -45, "Versicherer Muster"), txn(day, -120, "Versicherer Muster")]
        rows += pair[::-1] if flip else pair
    for i, row in enumerate(rows):
        row["_ledger_id"] = f"i{i}"
    return rows


@pytest.mark.parametrize("flip", [False, True])
def test_two_amounts_on_one_day_are_two_contracts(flip):
    rows = _insurer(flip)
    out = detect_series(rows, today=_soon(rows))
    assert sorted(s["annual_cost"] for s in out) == [540.0, 1440.0]
    assert series_id("versicherer muster", True) in {s["id"] for s in out}


def test_a_contract_split_off_later_keeps_the_first_ones_id_and_data():
    rows = _insurer()
    first = [r for r in rows if r["transactionAmount"]["amount"] == "-45"][:4]
    store = blank_store()
    (alone,) = build_contracts(first, store, today=_soon(first))
    store.contracts[alone["id"]] = Contract(alone["id"], display_name="Hausrat", owner="Alex")
    for data in (rows, _insurer(flip=True), rows[2:]):
        out = {c["plan_amount"]: c for c in build_contracts(data, store, today=_soon(rows))}
        assert set(out) == {-45.0, -120.0}
        assert out[-45.0]["id"] == alone["id"] and out[-45.0]["display_name"] == "Hausrat"
        assert out[-120.0]["display_name"] != "Hausrat" and out[-120.0]["owner"] != "Alex"
    # and the new one keeps its own id from then on
    ids = {c["plan_amount"]: c["id"] for c in build_contracts(rows, store, today=_soon(rows))}
    store.contracts[ids[-120.0]] = Contract(ids[-120.0], display_name="Haftpflicht")
    again = build_contracts(_insurer(flip=True), store, today=_soon(rows))
    assert {c["plan_amount"]: c["id"] for c in again} == ids


def _one_day_apart_in_length(n_a, n_b, start_b, flip):
    """-45 for ``n_a`` months and, on the same days, -120 for ``n_b`` from ``start_b`` on."""
    first = date(2025, 1, 1)
    a = monthly([-45] * n_a, name="Versicherer Muster", start=first)
    b = monthly([-120] * n_b, name="Versicherer Muster", start=add_months(first, start_b))
    rows = _keyed(a, "a") + _keyed(b, "b")
    return rows[::-1] if flip else rows


@pytest.mark.parametrize("flip", [False, True])
@pytest.mark.parametrize("n_b", [3, 5])
def test_a_second_contract_that_started_later_is_found(n_b, flip):
    rows = _one_day_apart_in_length(17, n_b, 17 - n_b, flip)
    alone = [r for r in rows if r["_ledger_id"].startswith("a")]
    store = blank_store()
    (first,) = build_contracts(alone, store, today=_soon(alone))
    store.contracts[first["id"]] = Contract(first["id"], display_name="Hausrat", owner="Alex")
    out = {c["plan_amount"]: c for c in build_contracts(rows, store, today=_soon(rows))}
    assert set(out) == {-45.0, -120.0}
    assert out[-45.0]["id"] == first["id"] and out[-45.0]["display_name"] == "Hausrat"
    assert out[-45.0]["price_change"] is None and out[-120.0]["price_change"] is None
    assert sum(c["annual_cost"] for c in out.values()) == 1980.0


@pytest.mark.parametrize("flip", [False, True])
def test_a_second_contract_that_ended_earlier_is_no_price_cut(flip):
    rows = _one_day_apart_in_length(14, 6, 0, flip)
    out = {s["plan_amount"]: s for s in detect_series(rows, today=_soon(rows))}
    assert set(out) == {-45.0, -120.0}
    assert out[-45.0]["status"] == "active" and out[-45.0]["price_change"] is None
    assert out[-120.0]["status"] == "ended"


@pytest.mark.parametrize("flip", [False, True])
def test_the_first_shared_days_never_pass_as_a_price_rise(flip):
    rows = _one_day_apart_in_length(17, 2, 15, flip)  # too young for a contract of its own
    (s,) = detect_series(rows, today=_soon(rows))
    assert s["plan_amount"] == -45.0 and s["price_change"] is None


def _two_accounts(day_a, day_b, amount, n=11):
    rows = []
    for account, day in (("a", day_a), ("b", day_b)):
        for i in range(n):
            rows.append(
                txn(
                    add_months(date(2025, 7, day), i).isoformat(), amount, "Dienst Muster",
                    _account_key=f"acc-{account}", _ledger_id=f"{account}{i}",
                )
            )
    return rows


@pytest.mark.parametrize(("day_b", "amount"), [(3, -29.99), (20, -10.99)])
def test_the_same_price_from_two_accounts_is_two_contracts(day_b, amount):
    rows = _two_accounts(3, day_b, amount)
    out = detect_series(rows, today=_soon(rows))
    assert len(out) == 2 and len({s["id"] for s in out}) == 2
    assert {s["account_key"] for s in out} == {"acc-a", "acc-b"}
    assert sum(s["annual_cost"] for s in out) == round(-amount * 24, 2)
    assert all("acc-" not in key for s in out for key in s["alias_keys"])
    aliases = {key: s["id"] for s in out for key in s["alias_keys"]}
    again = detect_series(rows[::-1], today=_soon(rows), aliases=aliases)
    assert {s["account_key"]: s["id"] for s in again} == {s["account_key"]: s["id"] for s in out}


def test_the_second_persons_contract_leaves_the_first_ones_data_alone():
    rows = _two_accounts(3, 20, -10.99)
    only_a = rows[:11]
    store = blank_store()
    (a,) = build_contracts(only_a, store, today=_soon(only_a))
    store.contracts[a["id"]] = Contract(a["id"], display_name="Musik Alex", owner="Alex")
    both = build_contracts(only_a + rows[15:], store, today=_soon(rows))
    out = {c["account_key"]: c for c in both}
    assert out["acc-a"]["id"] == a["id"] and out["acc-a"]["display_name"] == "Musik Alex"
    assert out["acc-b"]["id"] != a["id"] and out["acc-b"]["owner"] != "Alex"


def test_a_contract_that_moves_to_another_account_stays_one():
    for extra in (0, 1):  # one month paid from both is still a move
        rows = monthly([-29.99] * 8, name="Gym", start=date(2025, 7, 3), _account_key="a")
        start = add_months(date(2025, 7, 3), 8 - extra)
        rows += monthly([-29.99] * 4, name="Gym", start=start, _account_key="b")
        (s,) = detect_series(rows, today=_soon(rows))
        assert s["id"] == series_id("gym", True) and s["status"] == "active"


@pytest.mark.parametrize("doubled", [(3,), (3, 7), (1, 4, 7)])
def test_a_stray_double_charge_is_no_second_contract(doubled):
    rows = monthly([-20] * 10, name="Gym", start=date(2025, 7, 3))
    rows += [dict(rows[i]) for i in doubled]
    (s,) = detect_series(rows, today=_soon(rows))
    assert s["occurrences"] == 10 and s["id"] == series_id("gym", True)
    assert s["alias_keys"] == ["gym|out"]


def test_two_equal_debits_on_one_account_and_day_are_two_contracts():
    rows = _two_accounts(3, 3, -15.0)
    for row in rows:
        row["_account_key"] = "one"
    out = detect_series(rows, today=_soon(rows))
    assert sorted(s["annual_cost"] for s in out) == [180.0, 180.0]
    assert len({k for s in out for k in s["ledger_ids"]}) == 22


def test_a_pending_debit_revives_the_contract_of_its_account():
    rows = _two_accounts(3, 20, -10.99)
    day = add_months(date(2025, 7, 3), 11).isoformat()
    pend = txn(day, -10.99, "Dienst Muster", _status="pending", _account_key="acc-a")
    out = detect_series([*rows, pend], today=date.fromisoformat(day) + timedelta(days=2))
    pending = {s["account_key"]: s["pending_since"] for s in out}
    assert pending == {"acc-a": day, "acc-b": None}


# --- several price rises -----------------------------------------------------------------


@pytest.mark.parametrize("paid", [1, 2, 3, 8])
def test_two_price_rises_stay_one_contract(paid):
    amounts = [-9.99] * 8 + [-12.99] * 8 + [-17.99] * paid
    rows = monthly(amounts, name="Streamly", start=date(2024, 8, 5))
    store = blank_store()
    (before,) = build_contracts(rows[:16], store, today=_soon(rows[:16]))
    store.contracts[before["id"]] = Contract(before["id"], owner="Alex", display_name="Serien")
    (c,) = build_contracts(rows, store, today=_soon(rows))
    assert c["id"] == before["id"] == series_id("streamly", True)
    assert c["status"] == "active" and c["occurrences"] == len(rows)
    assert c["display_name"] == "Serien" and c["owner"] == "Alex"
    assert c["price_change"]["increase"] and c["price_change"]["last"] == -17.99
    assert c["plan_amount"] == -17.99


def test_what_the_user_stored_on_the_new_price_survives_the_join():
    # the second rise used to end the contract and start a new one under its own id
    from custom_components.finance_dashboard.recurring import _digest

    rows = monthly(
        [-9.99] * 8 + [-12.99] * 8 + [-17.99] * 8, name="Streamly", start=date(2024, 8, 5)
    )
    payee, newer = series_id("streamly", True), "s_newerprice"
    aliases = {"streamly|out": payee, f"streamly~{_digest('17.99')}|out": newer}

    def build(*stored):
        store = blank_store()
        store.aliases = dict(aliases)
        for sid in stored:
            store.contracts[sid] = Contract(sid, display_name=sid)
        build_contracts(rows, store, today=_soon(rows))
        (c,) = build_contracts(rows, store, today=_soon(rows))  # and it stays
        return c["id"], c["display_name"]

    assert build(newer) == (newer, newer)
    assert build(payee) == (payee, payee) == build(payee, newer)
    assert build()[0] == payee


def test_a_price_rise_of_one_of_two_contracts_keeps_both_ids():
    def rows(n):
        out = []
        for i in range(n):
            day = add_months(date(2025, 1, 7), i)
            out.append(txn(day.isoformat(), -80, "Versicherer Muster"))
            price = -45 if i < 9 else -58
            out.append(txn(day.replace(day=19).isoformat(), price, "Versicherer Muster"))
        return out

    store = blank_store()
    first = build_contracts(rows(9), store, today=_soon(rows(9)))
    ids = {c["plan_amount"]: c["id"] for c in first}
    for sid in ids.values():
        store.contracts[sid] = Contract(sid, display_name=sid)
    out = {c["plan_amount"]: c for c in build_contracts(rows(16), store, today=_soon(rows(16)))}
    assert set(out) == {-80.0, -58.0}
    assert out[-80.0]["id"] == ids[-80.0]
    assert out[-58.0]["id"] == out[-58.0]["display_name"] == ids[-45.0]


def test_a_price_that_goes_up_and_down_again_stays_one_series():
    rows = monthly([-10] * 4 + [-15] * 4 + [-10] * 4, name="Streamly", start=date(2025, 1, 5))
    (s,) = detect_series(rows, today=_soon(rows))
    assert s["occurrences"] == 12 and s["plan_amount"] == -10.0


def test_two_price_rises_beside_a_one_off_purchase_stay_one_series():
    amounts = [-9.99] * 8 + [-12.99] * 8 + [-17.99] * 8
    rows = monthly(amounts, name="Streamly", start=date(2024, 1, 5))
    rows.append(txn("2024-06-20", -45.0, "Streamly"))
    (s,) = detect_series(rows, today=_soon(rows))
    assert s["occurrences"] == 24 and s["last_amount"] == -17.99
    assert s["id"] == series_id("streamly", True)


# --- the current price -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("amounts", "expected"),
    [
        ([10] * 8 + [12] * 3 + [24], 12),  # a doubled instalment after a price step
        ([10] * 8 + [12] * 3 + [13], 13),
        ([10] * 24 + [12] * 6, 12),
        ([19, 21, 20, 22] * 6 + [29, 31, 30, 32] * 3, 30.5),  # varying: the last year
    ],
)
def test_the_plan_amount_follows_the_current_price(amounts, expected):
    assert plan_amount([-a for a in amounts]) == expected


def _streamly(amounts):
    return monthly(amounts, name="Streamly", start=date(2026, 1, 10))


def _answered(amounts, answer):
    """The contract store after a price question about the last of ``amounts``."""
    rows = _streamly(amounts)
    store = blank_store()
    (c,) = build_contracts(rows, store, today=_soon(rows))
    (q,), _ = contract_questions([c], today=_soon(rows))
    assert q["type"] == "price"
    contract = store.get(c["id"])
    contract.apply(answer_fields("price", answer, c))
    store.contracts[c["id"]] = contract
    return store


def _plan_after(store, amounts):
    rows = _streamly(amounts)
    (c,) = build_contracts(rows, store, today=_soon(rows))
    assert c["plan_mode"] == "auto"
    return c["plan_amount"]


def test_a_new_price_answer_does_not_freeze_the_plan():
    store = _answered([-10] * 4 + [-20], "new_price")
    assert _plan_after(store, [-10] * 4 + [-20]) == -20.0  # counts at once, even doubled
    assert _plan_after(store, [-10] * 4 + [-20, -40]) == -20.0  # a doubled instalment does not
    assert _plan_after(store, [-10] * 4 + [-20, -20, -20, -25]) == -25.0
    assert _plan_after(store, [-10] * 4 + [-20, -20, -20, -24, -24]) == -24.0


def test_a_one_off_answer_does_not_freeze_the_plan():
    store = _answered([-10] * 4 + [-12], "one_off")
    assert _plan_after(store, [-10] * 4 + [-12]) == -10.0
    assert _plan_after(store, [-10] * 4 + [-12, -10]) == -10.0
    assert _plan_after(store, [-10] * 4 + [-12] * 6) == -12.0  # it was a new price after all


def test_a_plan_frozen_by_an_earlier_answer_follows_the_price_again():
    rows = _streamly([-10] * 4 + [-15])
    store = blank_store()
    (c,) = build_contracts(rows, store, today=_soon(rows))
    frozen = Contract(c["id"], plan_mode="median", price_reviewed="2025-01-10")
    store.contracts[c["id"]] = frozen
    (c,) = build_contracts(rows, store, today=_soon(rows))
    frozen.apply(answer_fields("price", "new_price", c))
    (c,) = build_contracts(rows, store, today=_soon(rows))
    assert (c["plan_mode"], c["plan_amount"]) == ("auto", -15.0)
    # a mode a price answer never stored is the user's own
    own = {"price_change": {"date": "2026-05-10"}, "contract": {"stored": {"plan_mode": "average"}}}
    assert "plan_mode" not in answer_fields("price", "one_off", own)


def test_a_later_price_step_is_asked_again():
    def asked(store, amounts):
        rows = _streamly(amounts)
        (c,) = build_contracts(rows, store, today=_soon(rows))
        return contract_questions([c], today=_soon(rows))[1]

    store = _answered([-10] * 4 + [-12], "new_price")
    assert asked(store, [-10] * 4 + [-12]) == 0
    assert asked(store, [-10] * 4 + [-12, -13]) == 1
    assert asked(blank_store(), [-10] * 4 + [-12] * 3 + [-13]) == 1
    one_off = _answered([-10] * 4 + [-12], "one_off")
    assert asked(one_off, [-10] * 4 + [-12, -10]) == 0  # back to normal is no news
    assert asked(one_off, [-10] * 4 + [-12, -10, -11]) == 1


def test_price_answer_is_validated_and_never_costs_the_terms():
    with pytest.raises(ContractError) as err:
        Contract("s").apply({"price_answer": "maybe"})
    assert err.value.code == "invalid_price_answer"
    c = Contract.from_dict("s", {"min_term_months": 24, "price_answer": "garbage"})
    assert c.min_term_months == 24 and c.price_answer is None


# --- a doubled instalment is no price increase ---------------------------------------------


def _priced(amounts, **fields):
    rows = _streamly(amounts)
    store = blank_store()
    sid = series_id("streamly", True)
    store.contracts[sid] = Contract(sid, kind="contract", owner="shared", **fields)
    (c,) = build_contracts(rows, store, today=_soon(rows))
    return c, _soon(rows)


def test_a_catch_up_instalment_raises_no_price_notice():
    c, today = _priced([-10, -10, -10, -20])
    assert detect_price_increases([c], today) == [] and _price_insight([c], today) == []
    assert c["special_termination_available"] is False
    assert contract_questions([c], today=today)[1] == 1  # the card still asks


def test_a_real_price_rise_is_still_announced():
    c, today = _priced([-10, -10, -10, -15])
    assert len(detect_price_increases([c], today)) == 1 and len(_price_insight([c], today)) == 1
    assert c["special_termination_available"] is True
    c, _ = _priced([-10, -10, -20, -20])  # paid twice: a new price
    assert c["special_termination_available"] is True
    c, _ = _priced(
        [-10, -10, -10, -20], price_reviewed="2026-04-10", price_answer="new_price"
    )
    assert c["special_termination_available"] is True


@pytest.mark.parametrize("rise", [-18, -20, -35])
def test_a_doubled_price_is_announced_once_it_is_paid_twice(rise):
    steady = [-10, -10, -10, -10]
    c, today = _priced([*steady, rise])
    assert detect_price_increases([c], today) == [] and _price_insight([c], today) == []
    c, today = _priced([*steady, rise, rise])
    (notice,) = detect_price_increases([c], today)
    assert (notice["previous"], notice["amount"]) == (10.0, -rise)
    (hint,) = _price_insight([c], today)
    assert hint["euro_impact"] == (-rise - 10) * 12
    assert contract_questions([c], today=today)[1] == 0  # asked on the first payment only
    later = today + timedelta(days=70)
    assert detect_price_increases([c], later) == [] and _price_insight([c], later) == []
    c, today = _priced([*steady, rise, rise], price_reviewed="2026-05-10", price_answer="new_price")
    assert detect_price_increases([c], today) == [] and _price_insight([c], today) == []
    c, today = _priced([*steady, rise, rise, rise])
    assert detect_price_increases([c], today) == []  # no longer news


def test_two_equal_payments_after_a_small_rise_are_no_second_notice():
    c, today = _priced([-10, -10, -10, -10, -15, -15])
    assert detect_price_increases([c], today) == [] and _price_insight([c], today) == []


def test_a_doubled_yearly_price_is_announced_a_year_later():
    days = ("2023-01-10", "2024-01-10", "2025-01-10", "2026-01-12")
    rows = _yearly(days, (-200, -200, -400, -400))
    store = blank_store()
    sid = series_id("versicherung muster", True)
    store.contracts[sid] = Contract(sid, kind="contract", owner="shared")
    (c,) = build_contracts(rows[:3], store, today=_soon(rows[:3]))
    assert detect_price_increases([c], _soon(rows[:3])) == []
    (c,) = build_contracts(rows, store, today=_soon(rows))
    assert len(detect_price_increases([c], _soon(rows))) == 1
    assert len(_price_insight([c], _soon(rows))) == 1


def test_the_payment_after_a_catch_up_is_no_price_cut():
    c, _ = _priced([-10, -10, -10, -20, -10])
    assert c["price_change"] is None


def test_catch_up_needs_a_steady_price_before():
    assert is_catch_up([-10, -10, -10, -20])
    assert is_catch_up([-10, -10, -10, -12, -12, -24])
    assert not is_catch_up([-10, -10, -10, -15])
    assert not is_catch_up([-10, -10, -20, -20])
    assert not is_catch_up([-10, -31, -14, -40])
    assert not is_catch_up([-10]) and not is_catch_up([])
    assert price_level([-10, -10, -12, -12]) == [12, 12] and price_level([]) == []


# --- merging contracts --------------------------------------------------------------------


def _merge_store():
    store = blank_store()
    store.structure = ContractStructure(None, store=object())
    return store


def _keyed(rows, prefix):
    for i, row in enumerate(rows):
        row.update(_ledger_id=f"{prefix}{i}", _account_key="acc0")
    return rows


def _pair(a=-45, b=-120, day_b=15, n_a=8, n_b=8):
    one = _keyed(monthly([a] * n_a, name="Versicherer Nord", start=date(2026, 1, 1)), "n")
    two = _keyed(monthly([b] * n_b, name="Versicherer Sued", start=date(2026, 1, day_b)), "s")
    return one + two


def _merged(rows, today, **fields):
    store = _merge_store()
    ids = {c["creditor"]: c["id"] for c in build_contracts(rows, store, today=today)}
    target, source = ids["versicherer nord"], ids["versicherer sued"]
    if fields:
        store.contracts[target] = Contract(target, **fields)
    store.structure.merge(target, source)
    (c,) = build_contracts(rows, store, today=today)
    assert c["id"] == target
    assert store.structure.unmerge(target, source)
    back = {x["creditor"]: x["id"] for x in build_contracts(rows, store, today=today)}
    assert back == ids
    return c


@pytest.mark.parametrize("day_b", [15, 1])
def test_merged_contracts_that_run_in_parallel_cost_the_sum(day_b):
    rows = _pair(day_b=day_b)
    c = _merged(rows, _soon(rows))
    assert (c["plan_amount"], c["annual_cost"], c["interval"]) == (-165.0, 1980.0, "monthly")
    assert c["price_change"] is None and c["pauses"] == 0
    assert len(c["ledger_ids"]) == 16 and len(c["streams"]) == 2


def test_merged_equal_amounts_on_one_day_cost_the_sum():
    rows = _pair(b=-45, day_b=1)
    assert _merged(rows, _soon(rows))["annual_cost"] == 1080.0


@pytest.mark.parametrize("b", [-120, -45])
def test_two_yearly_contracts_with_two_payments_each_cost_the_sum(b):
    one = _yearly(("2025-01-10", "2026-01-10"), (-45, -45), "Versicherer Nord")
    two = _yearly(("2025-06-10", "2026-06-10"), (b, b), "Versicherer Sued")
    rows = _keyed(one, "n") + _keyed(two, "s")
    c = _merged(rows, _soon(rows))
    assert (c["plan_amount"], c["annual_cost"]) == (b - 45.0, 45.0 - b)
    assert len(c["streams"]) == 2 and c["price_change"] is None


@pytest.mark.parametrize("day_b", [3, 15])
@pytest.mark.parametrize(("n_a", "n_b"), [(2, 2), (3, 2)])
def test_young_monthly_contracts_cost_the_sum(n_a, n_b, day_b):
    rows = _pair(n_a=n_a, n_b=n_b, day_b=day_b)
    c = _merged(rows, _soon(rows))
    assert c["annual_cost"] == 1980.0 and len(c["streams"]) == 2


def test_a_parallel_contract_that_ended_no_longer_counts():
    rows = _pair(n_b=3)
    c = _merged(rows, _soon(rows))
    assert c["plan_amount"] == -45.0 and c["status"] == "active"


def test_a_price_rise_of_one_merged_contract_moves_the_sum():
    rows = _pair(n_a=0)
    rows += _keyed(monthly([-45] * 7 + [-50], name="Versicherer Nord", start=date(2026, 1, 1)), "n")
    c = _merged(rows, _soon(rows))
    assert c["plan_amount"] == -170.0
    pc = c["price_change"]
    assert (pc["previous"], pc["last"], pc["increase"]) == (-165.0, -170.0, True)


def test_a_fixed_amount_is_the_total_of_the_merged_contract():
    rows = _pair()
    c = _merged(rows, _soon(rows), plan_mode="fixed", plan_fixed_amount=150)
    assert c["plan_amount"] == -150.0


def test_a_pending_debit_of_one_merged_contract_counts_as_alive():
    rows = _pair()
    day = add_months(date(2026, 1, 1), 8).isoformat()
    pend = txn(day, -45, "Versicherer Nord", _status="pending")
    c = _merged([*rows, pend], date.fromisoformat(day) + timedelta(days=1))
    assert c["pending_since"] == day


def test_merged_successors_stay_one_stream():
    for start in (date(2026, 9, 1), date(2026, 8, 15)):  # also with one month paid twice
        one = _keyed(monthly([-45] * 8, name="Versicherer Nord", start=date(2026, 1, 1)), "n")
        two = _keyed(monthly([-45] * 4, name="Versicherer Sued", start=start), "s")
        c = _merged(one + two, _soon(two))
        assert c["plan_amount"] == -45.0 and c["streams"] == []


@pytest.mark.parametrize("n_b", [2, 3, 6])
def test_a_switch_with_one_month_paid_twice_stays_one_stream(n_b):
    one = _keyed(monthly([-45] * 8, name="Versicherer Nord", start=date(2026, 1, 20)), "n")
    two = _keyed(monthly([-45] * n_b, name="Versicherer Sued", start=date(2026, 8, 5)), "s")
    c = _merged(one + two, _soon(two))
    assert c["plan_amount"] == -45.0 and c["streams"] == []


def test_a_switch_and_back_stays_one_stream():
    one = monthly([-45] * 5, name="Versicherer Nord", start=date(2026, 1, 1))
    one += monthly([-45] * 4, name="Versicherer Nord", start=date(2026, 9, 1))
    two = _keyed(monthly([-45] * 3, name="Versicherer Sued", start=date(2026, 6, 1)), "s")
    c = _merged(_keyed(one, "n") + two, _soon(one))
    assert c["plan_amount"] == -45.0 and c["streams"] == []
