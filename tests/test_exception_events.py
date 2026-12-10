"""Exception events: pot shortfall, newly confirmed recurring series, user imports.

All figures are invented.
"""

from __future__ import annotations

import asyncio
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.finance_dashboard import notify
from custom_components.finance_dashboard.account_identity import account_key
from custom_components.finance_dashboard.contracts import Contract, ContractStore
from custom_components.finance_dashboard.pots import Pot, pot_coverage
from custom_components.finance_dashboard.recurring import add_months, series_id
from custom_components.finance_dashboard.setup_wizard import DEFAULT_NOTIFICATIONS

TODAY = date(2026, 6, 20)
CYCLE = date(2026, 6, 1)

ACC_SHARED = {"id": "u1", "name": "Rücklagen", "type": "shared"}
ACC_ANNA = {"id": "u2", "name": "Anna Spar", "type": "personal", "person": "Anna"}


def _bal(amount: str) -> dict:
    return {"balances": [{"balanceType": "closingBooked", "balanceAmount": {"amount": amount}}]}


def _coverage(shared: str, anna: str) -> dict:
    pots = [
        Pot(id="a", name="Urlaub", cycle_budget=300, kind="reserve",
            account_key=account_key(ACC_SHARED)),
        Pot(id="b", name="Auto", cycle_budget=200, kind="reserve",
            account_key=account_key(ACC_ANNA), owner="Anna"),
    ]
    return pot_coverage(pots, [ACC_SHARED, ACC_ANNA], {"u1": _bal(shared), "u2": _bal(anna)})


def test_pot_shortfall_names_owner_and_top_up_only() -> None:
    found = notify.detect_pot_shortfall(
        _coverage("250.00", "500.00"), [ACC_SHARED, ACC_ANNA], CYCLE, TODAY
    )
    assert len(found) == 1
    exc = found[0]
    assert exc["kind"] == "pot_shortfall" and exc["person"] == "shared"
    assert exc["amount"] == 50.0
    assert exc["merchant"] == ""  # no account name: the notification reaches every user

    anna = notify.detect_pot_shortfall(
        _coverage("900.00", "120.00"), [ACC_SHARED, ACC_ANNA], CYCLE, TODAY
    )
    assert [e["person"] for e in anna] == ["Anna"]


def test_pot_shortfall_id_is_stable_per_cycle_and_step() -> None:
    accounts = [ACC_SHARED, ACC_ANNA]
    first = notify.detect_pot_shortfall(_coverage("250.00", "500.00"), accounts, CYCLE, TODAY)
    # a few euros more or less is the same gap ...
    same = notify.detect_pot_shortfall(_coverage("252.00", "500.00"), accounts, CYCLE, TODAY)
    assert first[0]["id"] == same[0]["id"]
    # ... a clearly larger one and the next cycle are news
    larger = notify.detect_pot_shortfall(_coverage("150.00", "500.00"), accounts, CYCLE, TODAY)
    later = notify.detect_pot_shortfall(
        _coverage("250.00", "500.00"), accounts, date(2026, 7, 1), TODAY
    )
    assert larger[0]["id"] != first[0]["id"] and later[0]["id"] != first[0]["id"]
    assert notify.detect_pot_shortfall(_coverage("900.00", "900.00"), accounts, CYCLE, TODAY) == []


def test_pot_shortfall_is_a_default_notification() -> None:
    assert DEFAULT_NOTIFICATIONS["pot_shortfall"] is True
    assert all(notify._KIND[lang]["pot_shortfall"] for lang in ("de", "en"))  # generic text


def _txn(day: date, amount: float, name: str) -> dict:
    return {
        "_status": "booked",
        "bookingDate": day.isoformat(),
        "creditorName": name,
        "transactionAmount": {"amount": str(amount), "currency": "EUR"},
        "category": "media",
    }


def _monthly(name: str, amount: float, n: int = 5) -> list[dict]:
    start = date(2026, 1, 10)
    return [_txn(add_months(start, i), amount, name) for i in range(n)]


def _store() -> ContractStore:
    store = ContractStore.__new__(ContractStore)
    store.contracts, store.notified, store.aliases, store.manual = {}, set(), {}, {}
    store._aliases_changed = False
    saves = []

    async def _save():
        saves.append(1)

    store.async_save = _save
    store.saves = saves
    return store


async def test_recurring_detected_seeds_silently_then_fires_once_per_new_series(
    monkeypatch,
) -> None:
    from custom_components.finance_dashboard import contracts as mod

    store = _store()

    async def _get(_hass):
        return store

    monkeypatch.setattr(mod, "async_get_store", _get)
    fired = []
    hass = SimpleNamespace(bus=SimpleNamespace(async_fire=lambda e, d: fired.append((e, d))))
    for name in ("Streamingdienst", "Mobilfunk"):
        sid = series_id(name.lower(), True)
        store.contracts[sid] = Contract(sid, start="2025-10-01")

    old = _monthly("Streamingdienst", -12.99)
    first = await mod.async_fire_contract_events(hass, old, today=TODAY)
    # the first pass only remembers what exists: no flood after an update
    assert first["recurring_detected"] == 0
    assert not [e for e, _ in fired if e.endswith("_recurring_detected")]
    assert store.saves  # the seeded markers are persisted

    both = old + _monthly("Mobilfunk", -20.0)
    second = await mod.async_fire_contract_events(hass, both, today=TODAY)
    assert second["recurring_detected"] == 1
    event, data = next((e, d) for e, d in fired if e.endswith("_recurring_detected"))
    assert event == "finance_dashboard_recurring_detected"
    assert data["amount"] == 20.0 and data["frequency"] == "monthly"
    assert "iban" not in str(data).lower()

    third = await mod.async_fire_contract_events(hass, both, today=TODAY)
    assert third["recurring_detected"] == 0


async def test_candidates_are_not_announced(monkeypatch) -> None:
    from custom_components.finance_dashboard import contracts as mod

    store = _store()
    store.notified.add(mod.RECURRING_SEEDED)

    async def _get(_hass):
        return store

    monkeypatch.setattr(mod, "async_get_store", _get)
    monkeypatch.setattr(
        mod, "build_contracts",
        lambda *a, **k: [{"id": "s1", "candidate": True, "status": "active",
                          "notice_due_soon": False, "source": "detected"}],
    )
    hass = SimpleNamespace(bus=MagicMock())
    out = await mod.async_fire_contract_events(hass, [], today=TODAY)
    assert out["recurring_detected"] == 0
    hass.bus.async_fire.assert_not_called()


async def test_refresh_trigger_runs_the_notification_pass(monkeypatch) -> None:
    """A user import delivers exceptions too, not only the scheduled refresh."""
    from custom_components.finance_dashboard.api import refresh

    calls = []

    async def _after(hass, manager, now=None):
        calls.append(manager)

    monkeypatch.setattr(notify, "async_after_refresh", _after)

    class _Mgr:
        rate_limited_until = None
        demo_mode = False

        async def async_refresh_transactions(self, **kw):
            return []

        def get_refresh_status(self):
            return {"is_refreshing": False}

    mgr = _Mgr()
    monkeypatch.setattr(refresh, "_get_manager", lambda hass: mgr)
    user = SimpleNamespace(id="u1", is_admin=True)
    request = MagicMock()
    request.get.side_effect = lambda k, d=None: user if k == "hass_user" else d
    request.remote = "192.0.2.10"
    request.headers = {"User-Agent": "test"}

    async def _json():
        return {"trigger": "user_import"}

    request.json = _json
    tasks = []
    hass = SimpleNamespace(
        data={},
        async_create_background_task=lambda c, name: tasks.append(asyncio.ensure_future(c)),
    )
    request.app = {"hass": hass}
    view = refresh.FinanceDashboardRefreshTriggerView()
    view.json = lambda data, status_code=200: SimpleNamespace(_data=data, _status=status_code)
    resp = await view.post(request)
    assert resp._status == 200 and resp._data["ok"] is True
    await asyncio.gather(*tasks)
    assert calls == [mgr]


# --- contract events with notifications off (#12) ---------------------------


def _notify_hass(saved: dict | None = None):
    from custom_components.finance_dashboard.const import DOMAIN

    fired: list[tuple[str, dict]] = []
    box = SimpleNamespace(saved=saved)

    async def _load():
        return box.saved

    async def _save(data):
        box.saved = data

    hass = SimpleNamespace(
        bus=SimpleNamespace(async_fire=lambda e, d: fired.append((e, d))),
        data={DOMAIN: {"_setup_wizard_store": SimpleNamespace(async_load=_load, async_save=_save)}},
    )
    return hass, fired, box


def _notify_manager(transactions: list[dict]) -> SimpleNamespace:
    return SimpleNamespace(
        demo_mode=False,
        _transactions=transactions,
        _accounts=[],
        persons=[],
        get_bank_status=lambda: [],
        get_home=lambda **k: {"status": "good"},
    )


def _insurance() -> tuple[list[dict], str]:
    rows = [
        {**_txn(add_months(date(2026, 3, 10), i), -30.0, "Versicherung"), "category": "health"}
        for i in range(4)
    ]
    return rows, series_id("versicherung", True)


async def _no_limits(*_a, **_k) -> bool:
    return False


async def test_contract_events_fire_with_notifications_off(monkeypatch) -> None:
    from datetime import datetime

    from custom_components.finance_dashboard import contracts as mod

    store = _store()
    rows, sid = _insurance()
    store.contracts[sid] = Contract(sid, start="2025-10-01")

    async def _get(_hass):
        return store

    monkeypatch.setattr(mod, "async_get_store", _get)
    monkeypatch.setattr(notify, "async_check_budget_limits", _no_limits)
    persistent = []
    monkeypatch.setattr(notify, "_persistent", lambda *a: persistent.append(a))
    hass, fired, _box = _notify_hass({"notifications": {"enabled": False}})

    await notify.async_after_refresh(hass, _notify_manager(rows), datetime(2026, 6, 20, 6, 30))

    assert [e for e, _ in fired] == [mod.EVENT_NOTICE_DUE]
    assert fired[0][1]["series_id"] == sid
    assert persistent == []  # in-app notifications stay off


async def test_first_pass_with_notifications_off_seeds_recurring(monkeypatch) -> None:
    from datetime import datetime

    from custom_components.finance_dashboard import contracts as mod

    store = _store()
    rows = _monthly("Streamingdienst", -12.99)
    sid = series_id("streamingdienst", True)
    store.contracts[sid] = Contract(sid, start="2025-10-01")

    async def _get(_hass):
        return store

    monkeypatch.setattr(mod, "async_get_store", _get)
    monkeypatch.setattr(notify, "async_check_budget_limits", _no_limits)
    monkeypatch.setattr(notify, "_persistent", lambda *a: None)
    hass, fired, box = _notify_hass({"notifications": {"enabled": False}})
    mgr = _notify_manager(rows)

    await notify.async_after_refresh(hass, mgr, datetime(2026, 6, 20, 6, 30))
    assert mod.RECURRING_SEEDED in store.notified
    assert f"{mod.RECURRING_MARKER}{sid}" in store.notified

    # turning notifications on later does not announce the known contract
    box.saved = {**(box.saved or {}), "notifications": {"enabled": True}}
    await notify.async_after_refresh(hass, mgr, datetime(2026, 6, 21, 6, 30))
    assert not [e for e, _ in fired if e.endswith("_recurring_detected")]


# --- price increase (#75) -----------------------------------------------------


def _priced(amounts: list[float], today: date = TODAY) -> list[dict]:
    from custom_components.finance_dashboard.contracts import build_contracts

    store = _store()
    sid = series_id("streamingdienst", True)
    store.contracts[sid] = Contract(sid, start="2025-10-01")
    rows = [
        _txn(add_months(date(2026, 3, 10), i), a, "Streamingdienst")
        for i, a in enumerate(amounts)
    ]
    return build_contracts(rows, store, today=today)


def test_price_increase_after_a_steady_price() -> None:
    found = notify.detect_price_increases(_priced([-10.0, -10.0, -10.0, -12.0]), TODAY)
    assert len(found) == 1
    exc = found[0]
    # the contract's account has no owner yet: nobody's, not the household's
    assert exc["kind"] == "price_increase" and exc["person"] == ""
    assert exc["amount"] == 12.0 and exc["previous"] == 10.0 and exc["change_pct"] == 20.0
    assert exc["date"] == "2026-06-10" and exc["special_termination"] in (True, False)
    assert "iban" not in str(exc).lower()
    # same price again: same id; a second increase is news
    again = notify.detect_price_increases(_priced([-10.0, -10.0, -10.0, -12.0]), TODAY)
    assert again[0]["id"] == exc["id"]
    higher = notify.detect_price_increases(_priced([-10.0, -10.0, -10.0, -14.0]), TODAY)
    assert higher[0]["id"] != exc["id"]


def test_a_second_price_increase_is_news_again() -> None:
    first = _priced([-10.0] * 4 + [-12.0], date(2026, 7, 20))
    (one,) = notify.detect_price_increases(first, date(2026, 7, 20))
    second = _priced([-10.0] * 4 + [-12.0] * 4 + [-14.0], date(2026, 11, 20))
    (two,) = notify.detect_price_increases(second, date(2026, 11, 20))
    assert (one["amount"], two["amount"]) == (12.0, 14.0) and one["id"] != two["id"]


def _every(months: int, amounts: list[float]) -> list[dict]:
    """The contract paid every ``months`` months, last on 2026-06-10."""
    from custom_components.finance_dashboard.contracts import build_contracts

    store = _store()
    sid = series_id("musterschutz", True)
    store.contracts[sid] = Contract(sid, start="2022-06-10")
    rows = [
        {
            **_txn(add_months(date(2026, 6, 10), -months * i), -a, "Musterschutz"),
            "category": "insurance",
        }
        for i, a in enumerate(reversed(amounts))
    ]
    return build_contracts(rows, store, today=TODAY)


@pytest.mark.parametrize(
    ("months", "amounts", "news"),
    [
        (12, [400.0, 420.0], True),
        (12, [400.0, 420.0, 450.0], True),
        (12, [400.0, 350.0, 450.0], False),  # up and down: no price to speak of
        (12, [450.0, 420.0], False),
        (12, [400.0, 800.0], False),  # two payments in one, not a new price
        (3, [50.0, 52.0, 55.0], True),
        (3, [50.0, 46.0, 55.0], False),
    ],
)
def test_a_price_set_anew_each_year_is_news_when_it_rises(months, amounts, news) -> None:
    from custom_components.finance_dashboard.questions import contract_questions

    contracts = _every(months, amounts)
    assert [c["interval"] for c in contracts] == ["yearly" if months == 12 else "quarterly"]
    assert bool(notify.detect_price_increases(contracts, TODAY)) is news
    cards = contract_questions(contracts, today=TODAY)[0]
    assert [c["type"] for c in cards] == (["price"] if news else [])


def test_price_decrease_varying_amounts_and_old_steps_stay_quiet() -> None:
    assert notify.detect_price_increases(_priced([-12.0, -12.0, -12.0, -10.0]), TODAY) == []
    assert notify.detect_price_increases(_priced([-10.0, -11.5, -9.0, -12.0]), TODAY) == []
    # the step is older than PRICE_NOTICE_DAYS
    late = date(2026, 7, 20)
    assert (late - date(2026, 6, 10)).days > notify.PRICE_NOTICE_DAYS
    assert notify.detect_price_increases(_priced([-10.0, -10.0, -10.0, -12.0], late), late) == []


def test_price_increase_skips_candidates_and_ended() -> None:
    (item,) = _priced([-10.0, -10.0, -10.0, -12.0])
    assert notify.detect_price_increases([{**item, "candidate": True}], TODAY) == []
    assert notify.detect_price_increases([{**item, "status": "ended"}], TODAY) == []


def test_price_increase_mentions_special_termination(monkeypatch) -> None:
    messages = []
    monkeypatch.setattr(notify, "_persistent", lambda _h, _i, _t, msg: messages.append(msg))
    config = SimpleNamespace(language="de-CH")
    hass = SimpleNamespace(bus=MagicMock(), config=config)
    (exc,) = notify.detect_price_increases(_priced([-10.0, -10.0, -10.0, -12.0]), TODAY)
    notify.deliver_exception(hass, {**exc, "special_termination": True})
    assert "Sonderkündigung möglich" in messages[0]
    assert "12" not in messages[0]  # no amount in the notification every user sees

    config.language = "en-GB"
    notify.deliver_exception(hass, {**exc, "person": "shared", "special_termination": True})
    assert messages[1].startswith("Please take a look, for the household: a contract's price")
    assert messages[1].endswith(", special termination possible.")


# --- whose booking: the merchant is shown for shared items only ----------------

SECRET = "Juwelier Geheim"


def _big(**stamp) -> dict:
    return {**_txn(date(2026, 6, 19), -900.0, SECRET), "category": "leisure", **stamp}


SHARED_ACCOUNT = {"_account_type": "shared"}
ANNAS_ACCOUNT = {"_account_type": "personal", "_account_person": "Anna"}


def _notice(monkeypatch, found: list[dict]) -> tuple[dict, str]:
    messages: list[str] = []
    monkeypatch.setattr(notify, "_persistent", lambda _h, _i, _t, msg: messages.append(msg))
    hass = SimpleNamespace(bus=MagicMock(), config=SimpleNamespace(language="de"))
    (exc,) = found
    notify.deliver_exception(hass, exc)
    return hass.bus.async_fire.call_args.args[1], messages[0]


@pytest.mark.parametrize(
    ("stamp", "owner"),
    [
        ({}, ""),  # freshly linked account, nobody assigned yet
        ({"_account_type": "personal", "_account_person": ""}, ""),
        ({**SHARED_ACCOUNT, "_owner_override": "Anna"}, "Anna"),  # the user's correction
        ({**SHARED_ACCOUNT, "_card_person": "Anna"}, "Anna"),
        (ANNAS_ACCOUNT, "Anna"),
    ],
)
def test_private_purchase_keeps_its_merchant_out_of_the_notice(monkeypatch, stamp, owner) -> None:
    for found in (
        notify.detect_large_debits([_big(**stamp)], TODAY, 3.0, 500.0),
        notify.detect_double_charges([_big(**stamp), _big(**stamp)], TODAY),
    ):
        event, message = _notice(monkeypatch, found)
        assert event["person"] == owner
        assert SECRET not in message and "Haushalt" not in message
        assert "für :" not in message and "  " not in message  # no empty name


def test_household_purchase_names_the_merchant(monkeypatch) -> None:
    # the household's cost on Anna's account is announced for the household
    for stamp in (SHARED_ACCOUNT, {**ANNAS_ACCOUNT, "_owner_override": "shared"}):
        event, message = _notice(
            monkeypatch, notify.detect_large_debits([_big(**stamp)], TODAY, 3.0, 500.0)
        )
        assert event["person"] == "shared"
        assert SECRET in message and "den Haushalt" in message


def test_one_private_booking_of_a_double_charge_keeps_it_private(monkeypatch) -> None:
    pair = [_big(**SHARED_ACCOUNT, _owner_override="Anna"), _big(**SHARED_ACCOUNT)]
    event, message = _notice(monkeypatch, notify.detect_double_charges(pair, TODAY))
    assert event["person"] == "Anna" and SECRET not in message


def test_owner_comes_from_the_managers_classifier() -> None:
    """The household plan decides too: a plan position makes the booking Anna's."""
    clf = SimpleNamespace(classify_detail=lambda tx, day: ("Anna", False, "plan", 90))
    mgr = SimpleNamespace(persons=[], _classifier=lambda: clf)
    found = notify._exceptions(
        mgr, [_big(**SHARED_ACCOUNT)], [], TODAY,
        {"large_debit": True, "large_debit_factor": 3.0, "large_debit_threshold": 500.0},
    )
    assert [e["person"] for e in found] == ["Anna"]

    def broken():
        raise RuntimeError("no plan")

    mgr._classifier = broken  # no plan: the booking's own account still decides
    assert notify._owner_resolver(mgr)(_big(**SHARED_ACCOUNT)) == "shared"


def test_price_increase_of_an_unassigned_contract_names_nothing(monkeypatch) -> None:
    event, message = _notice(
        monkeypatch, notify.detect_price_increases(_priced([-10.0, -10.0, -10.0, -12.0]), TODAY)
    )
    assert event["person"] == "" and "Streamingdienst" not in message
    assert message.startswith("Bitte kurz ansehen: ")


# --- projected shortfall (#76) ------------------------------------------------


def _home_payload(spent: float, upcoming: float = 0.0) -> dict:
    return {
        "view": "household",
        "cycle": {"start": "2026-06-01", "end": "2026-06-30"},
        "projection": {"budget": 300.0, "spent": spent, "per_day": 10.0, "upcoming": upcoming},
    }


def test_projected_shortfall_from_pace_and_known_debits() -> None:
    # 250 spent + 10/day x 10 days left = 350 -> 50 over a 300 budget
    (exc,) = notify.detect_projected_shortfall(_home_payload(250.0), TODAY, "Anna", "person:Anna")
    assert exc["kind"] == "projected_shortfall" and exc["person"] == "Anna"
    assert exc["amount"] == 50.0 and exc["date"] == "2026-06-30" and exc["merchant"] == ""
    # upcoming debits in the pots push an on-pace cycle over
    (up,) = notify.detect_projected_shortfall(
        _home_payload(200.0, upcoming=40.0), TODAY, "shared", "household"
    )
    assert up["amount"] == 40.0


def test_projected_shortfall_threshold_and_early_cycle() -> None:
    detect = notify.detect_projected_shortfall
    # 10 EUR over: below max(5 %, 20 EUR)
    assert detect(_home_payload(210.0), TODAY, "shared", "household") == []
    # day 3 of the cycle is too early to judge
    assert detect(_home_payload(300.0), date(2026, 6, 3), "shared", "household") == []
    # no spend pots, no payload: nothing
    assert notify.detect_projected_shortfall({"cycle": {}}, TODAY, "shared", "household") == []
    none_budget = {**_home_payload(500.0), "projection": {"budget": 0, "spent": 500, "per_day": 0}}
    assert notify.detect_projected_shortfall(none_budget, TODAY, "shared", "household") == []


def test_projected_shortfall_once_per_scope_and_cycle() -> None:
    first = notify.detect_projected_shortfall(_home_payload(250.0), TODAY, "shared", "household")
    worse = notify.detect_projected_shortfall(_home_payload(280.0), TODAY, "shared", "household")
    anna = notify.detect_projected_shortfall(_home_payload(250.0), TODAY, "Anna", "person:Anna")
    assert first[0]["id"] == worse[0]["id"] != anna[0]["id"]


def test_home_projection_counts_only_debits_the_pots_cover() -> None:
    from custom_components.finance_dashboard.budget_plan import BudgetPlan
    from custom_components.finance_dashboard.home import build_home
    from tests.test_home import ACCOUNTS, NOW, POTS, TXS, _tx

    txs = [*TXS, _tx("a3", -900.0, "housing_cold", 15, "Landlord", status="pending")]
    out = build_home(
        accounts=ACCOUNTS, transactions=txs, plan=BudgetPlan(), pots=POTS, recurring=[], banks=[],
        as_of=NOW, now=NOW, person=None, view="household", horizon="cycle",
    )
    proj = out["projection"]
    # shared food pot: 80 spent, the 12 EUR pending market counts, the rent does not
    assert proj["budget"] == 300.0 and proj["spent"] == 80.0 and proj["upcoming"] == 12.0
    assert proj["per_day"] > 0


def test_new_kinds_are_default_notifications() -> None:
    for kind in ("price_increase", "projected_shortfall"):
        assert DEFAULT_NOTIFICATIONS[kind] is True
        assert all(notify._KIND[lang][kind] for lang in ("de", "en"))
