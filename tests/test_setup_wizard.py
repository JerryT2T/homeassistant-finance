"""Setup wizard, payday, pots from history, exception notifications, non-admin gating.

All figures are invented.
"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.finance_dashboard import notify
from custom_components.finance_dashboard import setup_wizard as wiz
from custom_components.finance_dashboard.pots import Pot

TODAY = date(2026, 4, 20)


def _tx(amount, day, name="Shop", cat="groceries", owner="Anna", month=None, **extra):
    d = date(2026, month or 4, day).isoformat()
    t = {
        "transactionAmount": {"amount": str(amount), "currency": "EUR"},
        "bookingDate": d,
        "creditorName" if amount < 0 else "debtorName": name,
        "category": cat,
        "_status": "booked",
        "_account_person": owner,
        "_account_type": "shared" if owner == "shared" else "personal",
    }
    t.update(extra)
    return t


def _salary(month, day=27, amount=2500.0, owner="Anna", year=2026):
    t = _tx(amount, day, "Employer GmbH", "income", owner)
    t["bookingDate"] = date(year, month, day).isoformat()
    return t


# --- wizard state -----------------------------------------------------------


def test_state_resumes_at_first_pending_step_and_data_upgrades() -> None:
    state = wiz.default_state()
    assert wiz.current_step(state, {}) == "persons"
    hints = {"persons": True, "accounts": True}
    assert wiz.current_step(state, hints) == "payday"
    state = wiz.apply_update(state, {"step": "payday", "status": "skipped"})
    assert wiz.current_step(state, hints) == "region"


def test_complete_ends_resume() -> None:
    state = wiz.apply_update(wiz.default_state(), {"complete": True})
    assert wiz.current_step(state, {}) == "done"


@pytest.mark.parametrize(
    "body,code",
    [
        ({"step": "nope"}, "unknown_step"),
        ({"step": "persons", "status": "skipped"}, "not_skippable"),
        ({"step": "ai", "status": "weird"}, "invalid_status"),
        ({"ai_opt_in": "yes"}, "invalid_ai_opt_in"),
        ({"notifications": {"bogus": True}}, "unknown_notification_setting"),
        ({"notifications": {"large_debit": 1}}, "invalid_notifications"),
        ({"notifications": {"large_debit_factor": 0.5}}, "invalid_notifications"),
        ({"notifications": {"large_debit_threshold": -1}}, "invalid_notifications"),
    ],
)
def test_update_validation(body, code) -> None:
    with pytest.raises(wiz.SetupError) as err:
        wiz.apply_update(wiz.default_state(), body)
    assert err.value.code == code


def test_ai_is_toggle_only_and_plan_skippable() -> None:
    state = wiz.apply_update(wiz.default_state(), {"ai_opt_in": True, "step": "ai",
                                                   "status": "skipped"})
    assert state["ai_opt_in"] is True and state["steps"]["ai"] == "skipped"


# --- payday -----------------------------------------------------------------


def test_payday_suggestion_is_largest_recurring_credit_per_person() -> None:
    txs = [_salary(m) for m in (1, 2, 3)]
    txs += [_tx(50.0, 5, "Cashback Co", "income", "Anna", month=m) for m in (1, 2, 3)]
    out = wiz.suggest_paydays(txs, [{"name": "Anna"}, {"name": "Max"}])
    anna = next(x for x in out if x["person"] == "Anna")
    assert (anna["suggested_day"], anna["source"]) == (27, "employer gmbh") or anna[
        "suggested_day"
    ] == 27
    assert anna["amount"] == 2500.0
    assert next(x for x in out if x["person"] == "Max")["suggested_day"] is None


def test_paydays_validate_and_store_on_person() -> None:
    persons = [{"name": "Anna", "ha_users": []}]
    assert wiz.validate_paydays([{"person": "Anna", "day": 27}], persons) == {"Anna": 27}
    for bad in ([{"person": "Zed", "day": 3}], [{"person": "Anna", "day": 32}],
                [{"person": "Anna", "day": True}], "x"):
        with pytest.raises(wiz.SetupError):
            wiz.validate_paydays(bad, persons)
    stored = wiz.apply_paydays(persons, {"Anna": 27})
    assert wiz.person_payday(stored[0]) == 27
    assert wiz.person_payday({"payday": {"day": 5, "confirmed": False}}) is None


def test_payday_cycle_windows() -> None:
    assert wiz.payday_cycle(27, date(2026, 4, 20)) == (date(2026, 3, 27), date(2026, 4, 26))
    assert wiz.payday_cycle(27, date(2026, 4, 27)) == (date(2026, 4, 27), date(2026, 5, 26))
    assert wiz.payday_cycle(31, date(2026, 2, 28)) == (date(2026, 2, 28), date(2026, 3, 30))
    assert wiz.payday_cycle(5, date(2026, 1, 2)) == (date(2025, 12, 5), date(2026, 1, 4))


def test_assignments_keep_confirmed_payday() -> None:
    from custom_components.finance_dashboard.manager import FinanceDashboardManager

    entry = SimpleNamespace(data={
        "accounts": [], "persons": [{"name": "Anna", "ha_users": [],
                                     "payday": {"day": 27, "confirmed": True}}]})
    hass = MagicMock()
    hass.config_entries.async_update_entry.side_effect = lambda e, data: setattr(e, "data", data)
    from custom_components.finance_dashboard.budget_plan import BudgetPlan

    mgr = SimpleNamespace(_entry=entry, _hass=hass, _demo_mode=False, _accounts=[],
                          budget_plan=BudgetPlan(persons=[]))
    mgr.persons = FinanceDashboardManager.persons.fget(mgr)
    FinanceDashboardManager.async_set_assignments(
        mgr, {"persons": [{"name": "Anna", "ha_users": []}], "accounts": []}, [])
    assert entry.data["persons"][0]["payday"] == {"day": 27, "confirmed": True}


# --- pots from history ------------------------------------------------------


def test_pot_suggestions_median_rounded_excluding_fixed_other_transfers() -> None:
    txs = [_salary(m, day=1) for m in (1, 2, 3, 4)]
    # food per cycle (1st..end): Jan 200, Feb 233, Mar 400 -> median 233 -> 230
    txs += [_tx(-200, 10, month=1), _tx(-233, 10, month=2), _tx(-400, 10, month=3)]
    txs += [_tx(-900, 3, "Landlord", "housing_cold", month=m) for m in (1, 2, 3)]
    txs += [_tx(-70, 4, "Misc", "other", month=m) for m in (1, 2, 3)]
    txs += [_tx(-70, 4, "Own acct", "transfers", month=m) for m in (1, 2, 3)]
    out = wiz.suggest_pots(txs, [], TODAY)
    assert [(s["owner"], s["category"], s["cycle_budget"], s["samples"]) for s in out] == [
        ("Anna", "groceries", 230.0, 3)
    ]


def test_pot_suggestions_need_two_samples_and_skip_existing() -> None:
    txs = [_salary(m, day=1) for m in (1, 2, 3, 4)]
    txs += [_tx(-100, 10, month=3)]
    assert wiz.suggest_pots(txs, [], TODAY) == []
    txs += [_tx(-100, 10, month=2)]
    assert len(wiz.suggest_pots(txs, [], TODAY)) == 1
    existing = [Pot(id="p", name="Food", owner="Anna", category_keys=["groceries"])]
    assert wiz.suggest_pots(txs, existing, TODAY) == []


def test_pot_suggestions_net_refunds_and_follow_the_owner_chain() -> None:
    txs = [_salary(m, day=1) for m in (1, 2, 3, 4)]
    txs += [_tx(-200, 10, month=m) for m in (1, 2, 3)]
    txs += [_tx(150, 12, month=1)]  # a shop credit nets January's groceries to 50
    # paid from Anna's account, but a merchant rule makes it the household's
    txs += [_tx(-100, 8, "Kino", "leisure", month=m, _owner_override="shared") for m in (1, 2, 3)]
    out = wiz.suggest_pots(txs, [], TODAY)
    got = {(s["owner"], s["category"]): (s["cycle_budget"], s["samples"]) for s in out}
    assert got == {("Anna", "groceries"): (200.0, 3), ("shared", "leisure"): (100.0, 3)}


def test_pot_suggestions_leave_out_accounts_without_an_owner() -> None:
    """Home keeps such spending "open", so a pot sized from it would stay empty."""
    txs = [_salary(m, day=1) for m in (1, 2, 3, 4)]
    txs += [_tx(-300, 10, owner="", month=m) for m in (1, 2, 3)]
    assert wiz.suggest_pots(txs, [], TODAY) == []
    # the joint account's spending still suggests a household pot, on its own
    txs += [_tx(-100, 11, owner="shared", month=m) for m in (1, 2, 3)]
    assert [(s["owner"], s["cycle_budget"]) for s in wiz.suggest_pots(txs, [], TODAY)] == [
        ("shared", 100.0)
    ]


def test_closed_windows_follow_the_cycle_rule_and_skip_the_running_cycle() -> None:
    from custom_components.finance_dashboard.household_summary import closed_windows

    txs = [_salary(m, day=27) for m in (2, 3, 4)]
    # today Apr 20: the running cycle Mar 27.. is out; the calendar stand-in
    # before the first salary (Feb 1-26) lacks the income that opened its real
    # cycle, so it is no finished cycle and the walk stops at the first salary
    assert closed_windows(txs, TODAY, None, 3) == [
        (date(2026, 2, 27), date(2026, 3, 26)),
    ]
    # without any known salary the calendar months are the cycles
    assert closed_windows([], TODAY, None, 2) == [
        (date(2026, 2, 1), date(2026, 2, 28)),
        (date(2026, 3, 1), date(2026, 3, 31)),
    ]
    assert closed_windows(txs, TODAY, None, 0) == []


def test_pot_acceptance_validation() -> None:
    assert wiz.validate_pot_acceptance(
        {"accept": [{"category": "groceries", "owner": "Anna", "cycle_budget": 230}]}
    )[0]["category_keys"] == ["groceries"]
    for bad in (None, {"accept": []}, {"accept": [{"x": 1}]}):
        with pytest.raises(wiz.SetupError):
            wiz.validate_pot_acceptance(bad)


# --- exceptions -------------------------------------------------------------

SET = {"large_debit": True, "large_debit_factor": 3.0, "large_debit_threshold": 500.0,
       "double_charge": True, "missing_salary": True}


def test_large_debit_relative_and_absolute() -> None:
    hist = [_tx(-20, d, "Cafe", month=3) for d in (1, 5, 9)]
    spike = _tx(-90, 18, "Cafe")
    found = notify.detect_large_debits(hist + [spike], TODAY, 3.0, 500.0)
    assert [e["kind"] for e in found] == ["large_debit"] and found[0]["amount"] == 90.0
    big = _tx(-600, 19, "Furniture")
    assert len(notify.detect_large_debits([big], TODAY, 3.0, 500.0)) == 1
    assert notify.detect_large_debits([big], TODAY, 3.0, 0) == []  # absolute rule off
    # no baseline and below threshold: silent; old transactions: silent
    assert notify.detect_large_debits([_tx(-90, 18, "New")], TODAY, 3.0, 500.0) == []
    assert notify.detect_large_debits([_tx(-600, 1, "Old")], TODAY, 3.0, 500.0) == []


def test_double_charge_within_three_days_only() -> None:
    twice = [_tx(-12.99, 17, "Stream"), _tx(-12.99, 19, "Stream")]
    assert [e["kind"] for e in notify.detect_double_charges(twice, TODAY)] == ["double_charge"]
    apart = [_tx(-12.99, 10, "Stream"), _tx(-12.99, 19, "Stream")]
    assert notify.detect_double_charges(apart, TODAY) == []


def test_missing_salary_after_grace_and_confirmed_payday() -> None:
    txs = [_salary(m, day=5, year=2026) for m in (1, 2, 3)]  # nothing in April
    persons = [{"name": "Anna"}]
    assert notify.detect_missing_salary(txs, persons, date(2026, 4, 8)) == []  # within grace
    found = notify.detect_missing_salary(txs, persons, date(2026, 4, 12))
    assert [e["kind"] for e in found] == ["missing_salary"] and found[0]["person"] == "Anna"
    assert "iban" not in str(found).lower()
    # a confirmed later payday moves the due date: not overdue yet
    later = [{"name": "Anna", "payday": {"day": 20, "confirmed": True}}]
    assert notify.detect_missing_salary(txs, later, date(2026, 4, 12)) == []
    # salary arrived
    txs.append(_salary(4, day=5))
    assert notify.detect_missing_salary(txs, persons, date(2026, 4, 12)) == []


def _salary_on(*days, owner="Anna"):
    out = []
    for d in days:
        t = _salary(1, day=1, owner=owner)  # _tx builds an April date first
        t["bookingDate"] = d.isoformat()
        out.append(t)
    return out


def test_missing_salary_for_month_end_paydays() -> None:
    """Payday 28: the overdue check used to stay in the calendar month and never fired."""
    txs = _salary_on(date(2026, 1, 28), date(2026, 2, 28), date(2026, 3, 28))
    persons = [{"name": "Anna"}]
    # cycle: 28 Mar + typical 30 days -> due 27 Apr, ±5 days tolerance
    assert notify.detect_missing_salary(txs, persons, date(2026, 4, 30)) == []
    found = notify.detect_missing_salary(txs, persons, date(2026, 5, 3))
    assert [(e["kind"], e["date"], e["person"]) for e in found] == [
        ("missing_salary", "2026-04-27", "Anna")
    ]
    assert found[0]["merchant"] == "Employer GmbH" and found[0]["amount"] == 2500.0
    # the id is per missed cycle: the same miss stays one alert
    assert notify.detect_missing_salary(txs, persons, date(2026, 5, 10))[0]["id"] == found[0]["id"]
    # an older miss is no news any more
    assert notify.detect_missing_salary(txs, persons, date(2026, 6, 15)) == []
    # the April salary arrived (a day late): nothing missing
    paid = [*txs, *_salary_on(date(2026, 4, 29))]
    assert notify.detect_missing_salary(paid, persons, date(2026, 5, 3)) == []


def test_missing_salary_confirmed_payday_31_in_short_month() -> None:
    txs = _salary_on(date(2025, 11, 28), date(2025, 12, 31), date(2026, 1, 30))
    persons = [{"name": "Anna", "payday": {"day": 31, "confirmed": True}}]
    assert notify.detect_missing_salary(txs, persons, date(2026, 3, 2)) == []  # within tolerance
    found = notify.detect_missing_salary(txs, persons, date(2026, 3, 6))
    assert [e["date"] for e in found] == ["2026-02-28"]


def test_salary_paid_early_before_a_weekend_raises_nothing() -> None:
    """Payday 1: paid on 31 Dec and on Friday 30 Jan / 27 Feb when the 1st is no workday."""
    txs = _salary_on(
        date(2025, 12, 1), date(2025, 12, 31), date(2026, 1, 30), date(2026, 2, 27)
    )
    confirmed = [{"name": "Anna", "payday": {"day": 1, "confirmed": True}}]
    for persons in (confirmed, [{"name": "Anna"}]):
        for today in (date(2026, 3, 9), date(2026, 3, 20)):
            assert notify.detect_missing_salary(txs, persons, today) == []
    # the April salary really is missing
    found = notify.detect_missing_salary(txs, confirmed, date(2026, 4, 7))
    assert [e["date"] for e in found] == ["2026-04-01"]


def test_salary_paid_a_week_early_before_christmas_raises_nothing() -> None:
    """Paid on 20 Dec against a usual 28th: too soon after November for a salary
    event of its own, but it is December's salary, not a missing one."""
    txs = _salary_on(
        date(2025, 9, 28), date(2025, 10, 28), date(2025, 11, 28), date(2025, 12, 20)
    )
    confirmed = [{"name": "Anna", "payday": {"day": 28, "confirmed": True}}]
    for persons in (confirmed, [{"name": "Anna"}]):
        for today in (date(2026, 1, 3), date(2026, 1, 20)):
            assert notify.detect_missing_salary(txs, persons, today) == []
    # the January salary really is missing
    found = notify.detect_missing_salary(txs, confirmed, date(2026, 2, 3))
    assert [e["date"] for e in found] == ["2026-01-28"]
    # without the early December credit, December is the missed one
    found = notify.detect_missing_salary(txs[:-1], confirmed, date(2026, 1, 3))
    assert [e["date"] for e in found] == ["2025-12-28"]


def test_four_weekly_salary_is_due_by_its_rhythm_not_a_calendar_day() -> None:
    txs = _salary_on(
        date(2026, 1, 2), date(2026, 1, 30), date(2026, 2, 27), date(2026, 3, 27),
        date(2026, 4, 24),
    )
    persons = [{"name": "Anna"}]
    for today in (date(2026, 5, 4), date(2026, 5, 21), date(2026, 5, 26)):
        assert notify.detect_missing_salary(txs, persons, today) == []
    found = notify.detect_missing_salary(txs, persons, date(2026, 5, 28))
    assert [e["date"] for e in found] == ["2026-05-22"]


def test_varying_salary_is_still_watched() -> None:
    """More than ±10 % apart: the old recurring guess found no pattern at all."""
    txs = [
        _salary(m, day=15, amount=a)
        for m, a in ((1, 2400.0), (2, 2900.0), (3, 2500.0))
    ]
    found = notify.detect_missing_salary(txs, [{"name": "Anna"}], date(2026, 4, 22))
    assert [e["kind"] for e in found] == ["missing_salary"]


def test_two_salaries_are_no_rhythm_yet() -> None:
    txs = _salary_on(date(2026, 2, 28), date(2026, 3, 28))
    assert notify.detect_missing_salary(txs, [{"name": "Anna"}], date(2026, 5, 3)) == []


def test_consent_exceptions() -> None:
    out = notify.consent_exceptions(
        [{"bank_id": "b", "title": "FakeBank", "consent_state": "expiring"},
         {"bank_id": "c", "consent_state": "ok"}], TODAY)
    assert [e["kind"] for e in out] == ["consent_expiring"]


def test_digest_text() -> None:
    txs = [_tx(-100, 18, cat="groceries"), _tx(-40, 10, cat="groceries")]
    d = notify.build_digest(txs, TODAY, {"status": "good", "remaining": 321.0, "questions_open": 2})
    assert d["questions_open"] == 2 and d["week"] == "2026-W17"
    assert "passt" in d["text"] and "Lebensmittel" in d["text"] and d["top_changes"][0]["category"] == "groceries"


def test_digest_follows_the_language_and_the_currency() -> None:
    txs = [_tx(-1100, 18, cat="groceries"), _tx(-40, 10, cat="mobility")]
    home = {"status": "knapp", "remaining": 1321.0, "questions_open": 2}
    de = notify.build_digest(txs, TODAY, home)["text"]
    assert de == (
        "Zyklus: knapp. Noch frei in diesem Zyklus: 1.321 €. "
        "Lebensmittel & Haushalt: +1.100 € zur Vorwoche. Mobilität: -40 € zur Vorwoche. "
        "Offene Fragen: 2."
    )
    en = notify.build_digest(txs, TODAY, home, "en")["text"]
    assert en == (
        "Cycle: tight. Still free in this cycle: €1,321. "
        "Groceries & household: +€1,100 vs. last week. Mobility: -€40 vs. last week. "
        "Open questions: 2."
    )
    chf = notify.build_digest(txs, TODAY, home, "en", "CHF")["text"]
    assert "CHF 1,321" in chf and "€" not in chf


def test_notification_texts_exist_in_both_languages() -> None:
    for table in (notify._TEXT, notify._STATUS, notify._CATEGORY, notify._KIND):
        assert table["de"].keys() == table["en"].keys()


def _hass_for_run(language="de"):
    hass = MagicMock()
    hass.config = SimpleNamespace(language=language, currency="EUR")
    hass.data = {}
    store = SimpleNamespace(saved=None)

    async def _load():
        return store.saved

    async def _save(data):
        store.saved = data

    hass.data["finance_dashboard"] = {
        "_setup_wizard_store": SimpleNamespace(async_load=_load, async_save=_save)}
    return hass, store


async def test_delivery_once_and_digest_once_per_week(monkeypatch) -> None:
    created = []
    monkeypatch.setattr(notify, "_persistent",
                        lambda h, i, t, m: created.append((i, m)))
    hass, _ = _hass_for_run()
    mgr = SimpleNamespace(
        demo_mode=False,
        _transactions=[_tx(-600, 19, "Furniture"), _tx(-30, 18, "Shop", owner="shared")],
        persons=[], get_bank_status=lambda: [], get_home=lambda **k: {"status": "good"})
    from datetime import datetime

    now = datetime(2026, 4, 20, 7, 0)
    await notify.async_after_refresh(hass, mgr, now)
    events = [c.args[0] for c in hass.bus.async_fire.call_args_list]
    assert events.count(notify.EVENT_EXCEPTION) == 1
    assert events.count(notify.EVENT_WEEKLY_DIGEST) == 1
    exc_payload = next(c.args[1] for c in hass.bus.async_fire.call_args_list
                       if c.args[0] == notify.EVENT_EXCEPTION)
    assert exc_payload["person"] == "Anna" and "iban" not in str(exc_payload).lower()
    # persistent text for a personal item carries neither merchant nor amount
    assert all("Furniture" not in m and "600" not in m for _, m in created)

    hass.bus.async_fire.reset_mock()
    await notify.async_after_refresh(hass, mgr, now)  # same day: nothing new
    assert hass.bus.async_fire.call_count == 0
    await notify.async_after_refresh(hass, mgr, datetime(2026, 4, 21, 7, 0))
    assert hass.bus.async_fire.call_count == 0  # same ISO week, exception deduped
    await notify.async_after_refresh(hass, mgr, datetime(2026, 4, 27, 7, 0))
    events = [c.args[0] for c in hass.bus.async_fire.call_args_list]
    assert events == [notify.EVENT_WEEKLY_DIGEST]


def _run_manager(transactions, banks=()):
    return SimpleNamespace(
        demo_mode=False, _transactions=transactions, persons=[],
        get_bank_status=lambda: list(banks), get_home=lambda **k: {"status": "good"})


def _payloads(hass, event):
    return [c.args[1] for c in hass.bus.async_fire.call_args_list if c.args[0] == event]


@pytest.mark.parametrize(
    ("language", "title", "digest", "message"),
    [
        ("de-CH", "Finance – Wochenüberblick", "Zyklus: passt.", "Bitte kurz ansehen für Anna"),
        ("en-GB", "Finance – Weekly overview", "Cycle: on track.", "Please take a look, for Anna"),
        ("fr", "Finance – Weekly overview", "Cycle: on track.", "Please take a look, for Anna"),
    ],
)
async def test_notifications_follow_the_ha_language(
    monkeypatch, language, title, digest, message
) -> None:
    from datetime import datetime

    created = []
    monkeypatch.setattr(notify, "_persistent", lambda h, i, t, m: created.append((t, m)))
    hass, _ = _hass_for_run(language)
    mgr = _run_manager([_tx(-600, 19, "Furniture")])
    await notify.async_after_refresh(hass, mgr, datetime(2026, 4, 20, 7, 0))
    assert created[0][0] == "Finance" and created[0][1].startswith(message)
    assert created[1][0] == title and created[1][1].startswith(digest)
    assert _payloads(hass, notify.EVENT_WEEKLY_DIGEST)[0]["text"] == created[1][1]


async def test_digest_counts_like_every_other_total(monkeypatch) -> None:
    """Refunds net into last week's order; a debit without a name is spending."""
    from datetime import datetime

    monkeypatch.setattr(notify, "_persistent", lambda *a: None)
    pair = {"_refund_pair_id": "p"}
    hass, _ = _hass_for_run()
    mgr = _run_manager([
        _tx(-120, 10, cat="leisure", transactionId="o", _refund_role="original", **pair),
        _tx(120, 18, cat="leisure", transactionId="r", _refund_role="refund", **pair),
        _tx(-25, 19, "", cat="mobility", transactionId="n"),
        _tx(-70, 19, "Soon", cat="health", transactionId="x", _status="pending"),
    ])
    await notify.async_after_refresh(hass, mgr, datetime(2026, 4, 20, 7, 0))
    (digest,) = _payloads(hass, notify.EVENT_WEEKLY_DIGEST)
    assert digest["top_changes"] == [{"category": "mobility", "delta": 25.0}]


async def test_an_expired_consent_is_reported_once(monkeypatch) -> None:
    """Its dedupe entry outlives the retention as long as the consent stays expired."""
    from datetime import datetime, timedelta

    monkeypatch.setattr(notify, "_persistent", lambda *a: None)
    hass, store = _hass_for_run()
    bank = {"bank_id": "b", "title": "FakeBank", "consent_state": "expired",
            "consent_valid_until": "2026-04-18T00:00:00+00:00"}
    mgr = _run_manager([], [bank])
    start = datetime(2026, 4, 20, 7, 0)
    step = notify.NOTIFIED_RETENTION_DAYS + 1
    for n in range(4):
        await notify.async_after_refresh(hass, mgr, start + timedelta(days=n * step))
    assert len(_payloads(hass, notify.EVENT_EXCEPTION)) == 1
    # renewed: the entry goes, and the next expiry is news
    bank["consent_state"] = "ok"
    await notify.async_after_refresh(hass, mgr, start + timedelta(days=5 * step))
    assert store.saved["notified"] == {}
    bank.update(consent_state="expired", consent_valid_until="2027-04-01T00:00:00+00:00")
    await notify.async_after_refresh(hass, mgr, start + timedelta(days=6 * step))
    assert len(_payloads(hass, notify.EVENT_EXCEPTION)) == 2


async def test_disabled_notifications_are_silent() -> None:
    hass, store = _hass_for_run()
    store.saved = {"notifications": {"enabled": False}}
    mgr = SimpleNamespace(demo_mode=False, _transactions=[_tx(-600, 19)], persons=[],
                          get_bank_status=lambda: [])
    from datetime import datetime

    await notify.async_after_refresh(hass, mgr, datetime(2026, 4, 20, 7, 0))
    assert hass.bus.async_fire.call_count == 0


# --- access / gating --------------------------------------------------------


class _Json:
    def json(self, data, status_code=200):
        return SimpleNamespace(_data=data, _status=status_code)


def _request(is_admin, user_id="u2", mgr=None, query=None, body=None):
    user = SimpleNamespace(id=user_id, name="Max", is_admin=is_admin)
    request = MagicMock()
    request.get.side_effect = lambda k, d=None: user if k == "hass_user" else d
    request.query = query or {}
    request.json = AsyncMock(return_value=body or {})
    hass = MagicMock()
    hass.data = {"finance_dashboard": {"entry": SimpleNamespace(entry_id="e"), "e": MagicMock()}}
    request.app = {"hass": hass}
    return request


def _patch_manager(monkeypatch, module, mgr):
    monkeypatch.setattr(module, "_get_manager", lambda hass: mgr)


@pytest.mark.parametrize("name,method", [
    ("FinanceDashboardSetupView", "get"), ("FinanceDashboardSetupView", "put"),
    ("FinanceDashboardPaydaySuggestionsView", "get"),
    ("FinanceDashboardPotSuggestionsView", "get"), ("FinanceDashboardPotSuggestionsView", "post"),
    ("FinanceDashboardTransferPlanView", "get"), ("FinanceDashboardBenchmarkView", "get"),
    ("FinanceDashboardTransferChainsView", "get"),
    ("FinanceDashboardAssignmentsView", "get"),
    ("FinanceDashboardPlanUploadView", "post"), ("FinanceDashboardPlanImportUrlView", "post"),
])
async def test_admin_only_endpoints_refuse_members(name, method, monkeypatch) -> None:
    from custom_components.finance_dashboard import api

    view = getattr(api, name)()
    view.json = _Json().json
    resp = await getattr(view, method)(_request(False))
    assert resp._status == 403


def _member_manager():
    accounts = [
        {"id": "a1", "type": "personal", "person": "Max"},
        {"id": "a2", "type": "personal", "person": "Anna"},
        {"id": "a3", "type": "shared"},
    ]
    return SimpleNamespace(
        _accounts=accounts,
        resolve_person=lambda u: "Max" if u and u.id == "u2" else None,
    )


async def test_member_sees_own_and_shared_balances_only(monkeypatch) -> None:
    from custom_components.finance_dashboard.api import data

    mgr = _member_manager()
    mgr.async_get_balance = AsyncMock(return_value={
        k: {"account_name": k, "iban_masked": "****1234", "balances": []} for k in ("a1", "a2", "a3")
    })
    mgr.get_balance_history = lambda key: []
    monkeypatch.setattr(data, "_get_manager", lambda hass: mgr)
    monkeypatch.setattr(data, "_account_keys_by_uid", lambda m: {})
    view = data.FinanceDashboardBalanceView()
    view.json = _Json().json
    resp = await view.get(_request(False))
    assert set(resp._data) == {"a1", "a3"}
    resp = await view.get(_request(True))
    assert set(resp._data) == {"a1", "a2", "a3"}


async def test_member_transactions_are_aggregate_only(monkeypatch) -> None:
    from custom_components.finance_dashboard.api import data

    mgr = SimpleNamespace(async_get_monthly_summary=AsyncMock(return_value={
        "categories": {"groceries": 10}, "total_income": 1, "total_expenses": 2,
        "transaction_count": 3}))
    monkeypatch.setattr(data, "_get_manager", lambda hass: mgr)
    view = data.FinanceDashboardTransactionsView()
    view.json = _Json().json
    resp = await view.get(_request(False))
    assert resp._status == 200 and resp._data["privacy"] == "aggregate_only"
    assert "transactions" not in resp._data


async def test_member_home_returns_own_person_view(monkeypatch) -> None:
    from custom_components.finance_dashboard.api import home

    calls = {}

    def _get_home(**kw):
        calls.update(kw)
        return {"view": kw["view"], "person": {"name": kw["person"]}}

    mgr = SimpleNamespace(resolve_person=lambda u: "Max", get_home=_get_home)
    monkeypatch.setattr(home, "_get_manager", lambda hass: mgr)
    view = home.FinanceDashboardHomeView()
    view.json = _Json().json
    resp = await view.get(_request(False, query={"view": "person", "horizon": "cycle"}))
    assert resp._status == 200 and calls["person"] == "Max"  # person comes from the login


async def test_admin_can_run_setup_endpoints(monkeypatch) -> None:
    from custom_components.finance_dashboard.api import setup

    hass_store = {}
    mgr = SimpleNamespace(persons=[{"name": "Anna"}], pots=[], _accounts=[], _transactions=[],
                          demo_mode=False)
    monkeypatch.setattr(setup, "_get_manager", lambda hass: mgr)

    async def _load(hass):
        return wiz._merge_state(hass_store.get("s"))

    async def _save(hass, state):
        hass_store["s"] = state

    monkeypatch.setattr(setup.wiz, "async_load_state", _load)
    monkeypatch.setattr(setup.wiz, "async_save_state", _save)
    from custom_components.finance_dashboard import ai_consent

    consents = {"categorize": False}

    async def _granted(hass, purpose):
        return consents[purpose]

    async def _set(hass, purpose, granted):
        consents[purpose] = granted
        return {}

    monkeypatch.setattr(ai_consent, "async_granted", _granted)
    monkeypatch.setattr(ai_consent, "async_set", _set)
    view = setup.FinanceDashboardSetupView()
    view.json = _Json().json
    resp = await view.get(_request(True))
    assert resp._status == 200 and resp._data["current_step"] == "accounts"
    resp = await view.put(_request(True, body={"step": "ai", "status": "skipped"}))
    assert resp._data["steps"]["ai"] == "skipped"
    resp = await view.put(_request(True, body={"step": "persons", "status": "skipped"}))
    assert resp._status == 400 and resp._data["error"] == "not_skippable"


def test_region_validation() -> None:
    from custom_components.finance_dashboard.api.setup import _region

    assert _region({"state": "rp", "postcode": "56179"}) == {
        "benchmark_state": "RP", "benchmark_postcode": "56179"}
    assert _region({"state": "DE-RP"})["benchmark_state"] == "DE-RP"
    assert _region({"state": "Rheinland"}) is None
    assert _region({"postcode": "5617"}) is None


async def test_invalid_region_rejects_before_any_write(monkeypatch) -> None:
    """A bad region must 400 without having stored paydays or wizard state."""
    from custom_components.finance_dashboard.api import setup

    updates, saved = [], []
    entry = SimpleNamespace(data={"persons": [{"name": "Anna"}]}, options={})
    mgr = SimpleNamespace(persons=[{"name": "Anna"}], pots=[], _accounts=[], _transactions=[],
                          demo_mode=False, _entry=entry)
    monkeypatch.setattr(setup, "_get_manager", lambda hass: mgr)

    async def _load(hass):
        return wiz._merge_state(None)

    async def _save(hass, state):
        saved.append(state)

    monkeypatch.setattr(setup.wiz, "async_load_state", _load)
    monkeypatch.setattr(setup.wiz, "async_save_state", _save)
    req = _request(True, body={"paydays": [{"person": "Anna", "day": 25}], "region": {"state": "Rheinland"}})
    req.app["hass"].config_entries = SimpleNamespace(
        async_update_entry=lambda *a, **kw: updates.append(kw))
    view = setup.FinanceDashboardSetupView()
    view.json = _Json().json
    resp = await view.put(req)
    assert resp._status == 400 and resp._data["error"] == "invalid_region"
    assert updates == [] and saved == []


# --- a refused request grants no AI consent ------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        {"paydays": [{"person": "Anna", "day": 25}]},
        {"nicknames": [{"person": "Anna", "display_name": "Anni"}]},
    ],
)
async def test_a_setup_refused_in_demo_mode_grants_no_consent(monkeypatch, body) -> None:
    from custom_components.finance_dashboard import ai_consent
    from custom_components.finance_dashboard.api import setup

    entry = SimpleNamespace(data={"persons": [{"name": "Anna"}]}, options={})
    mgr = SimpleNamespace(persons=[{"name": "Anna"}], demo_mode=True, _entry=entry)
    grant = AsyncMock()
    monkeypatch.setattr(setup, "_get_manager", lambda hass: mgr)
    monkeypatch.setattr(ai_consent, "async_set", grant)
    monkeypatch.setattr(
        setup.wiz, "async_load_state", AsyncMock(return_value=wiz._merge_state(None))
    )
    view = setup.FinanceDashboardSetupView()
    view.json = _Json().json
    resp = await view.put(_request(True, body={"ai_opt_in": True, **body}))
    assert resp._status == 400 and resp._data["error"] == "demo_mode"
    grant.assert_not_awaited()


async def test_an_ai_key_that_cannot_be_stored_grants_no_consent(monkeypatch) -> None:
    from custom_components.finance_dashboard import ai_consent
    from custom_components.finance_dashboard.api import setup

    grant = AsyncMock()
    monkeypatch.setattr(setup, "_get_manager", lambda hass: SimpleNamespace())
    monkeypatch.setattr(ai_consent, "async_set", grant)
    view = setup.FinanceDashboardAiView()
    view.json = _Json().json
    resp = await view.put(_request(True, body={"ai_opt_in": True, "api_key": "k-test"}))
    assert resp._status == 400 and resp._data["error"] == "unavailable"
    grant.assert_not_awaited()


async def test_new_ai_settings_let_refused_merchants_be_asked_again(monkeypatch) -> None:
    from custom_components.finance_dashboard.api import setup

    forget = MagicMock()
    monkeypatch.setattr(
        setup, "_get_manager", lambda hass: SimpleNamespace(forget_ai_refusals=forget)
    )
    monkeypatch.setattr(setup.ai, "async_update_config", AsyncMock())
    monkeypatch.setattr(setup.FinanceDashboardAiView, "_view", AsyncMock(return_value={}))
    view = setup.FinanceDashboardAiView()
    view.json = _Json().json
    await view.put(_request(True, body={"budget_cap": 50}))
    forget.assert_not_called()
    await view.put(_request(True, body={"model": "m"}))
    forget.assert_called_once_with()
