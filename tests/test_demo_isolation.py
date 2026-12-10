"""Demo mode never mixes with the real data (#25, #16).

The ledger holds the real bookings; in demo mode no path may derive them into
the demo view, write demo accounts into the entry or learn demo payees into
the real contract store. Switching demo off restores the real state, the last
import's stats included.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.finance_dashboard.const import DOMAIN
from tests.test_admin_gating import _FakeJsonMixin, _make_request
from tests.test_lifelong_history import _archive, _client, _manager, eb_tx

BAL = {"balances": [{"balance_type": "CLBD", "balance_amount": {"amount": "5", "currency": "EUR"}}]}


class _Entries:
    def async_update_entry(self, entry, options):
        entry.options = options


async def _real_manager_with_one_booking():
    client = _client(
        [
            (lambda p: "/transactions" in p, {"transactions": [eb_tx("r1", "2026-02-01")]}),
            (lambda p: "/balances" in p, BAL),
        ]
    )
    raw = _archive()
    mgr = _manager(client, raw)
    await mgr.async_refresh_transactions(psu_ip="10.0.0.9")
    await raw.async_flush()
    assert len(mgr._transactions) == 1
    return mgr, client


@pytest.mark.asyncio
async def test_reprocess_in_demo_keeps_the_demo_data_and_the_ledger() -> None:
    from custom_components.finance_dashboard import async_apply_demo_mode

    mgr, client = await _real_manager_with_one_booking()
    hass = SimpleNamespace(config_entries=_Entries())
    await async_apply_demo_mode(hass, mgr._entry, mgr, None, True)
    demo = list(mgr._transactions)
    assert len(demo) > 1
    calls = len(client.calls)

    stats = await mgr.async_reprocess_and_derive()
    assert stats == {"outcome": "demo", "transaction_count": len(demo)}
    assert mgr._transactions == demo  # no real booking in the demo view
    assert mgr._derive_from_ledger({}) == demo  # any other derive caller alike
    kinds = [e["kind"] for e in mgr._ledger.meta["import_log"]]
    assert kinds == ["import_attended"]  # nothing rebuilt
    assert len(client.calls) == calls


@pytest.mark.asyncio
async def test_demo_off_restores_the_real_state_and_stats() -> None:
    from custom_components.finance_dashboard import async_apply_demo_mode

    mgr, _unused = await _real_manager_with_one_booking()
    real_stats = mgr.last_refresh_stats
    assert real_stats["outcome"] != "demo"
    hass = SimpleNamespace(config_entries=_Entries())

    await async_apply_demo_mode(hass, mgr._entry, mgr, None, True)
    assert mgr.last_refresh_stats["outcome"] == "demo"
    await async_apply_demo_mode(hass, mgr._entry, mgr, None, False)

    assert mgr.demo_mode is False
    assert mgr.last_refresh_stats == real_stats
    assert mgr.get_refresh_status()["stats"]["outcome"] != "demo"
    assert len(mgr._transactions) == 1  # re-derived from the ledger
    assert mgr._entry.options == {"demo_mode": False}


@pytest.mark.asyncio
async def test_reprocess_waits_for_a_demo_switch_and_then_refuses() -> None:
    """Demo switched on while "Aktualisieren" waited for the lock: still nothing derived."""
    from custom_components.finance_dashboard.manager._persistence import PersistenceMixin

    mgr = SimpleNamespace(
        _demo_mode=False,
        _refresh_lock=asyncio.Lock(),
        _transactions=["demo-tx"],
        async_reprocess=AsyncMock(),
        _derive_from_ledger=MagicMock(),
    )
    await mgr._refresh_lock.acquire()
    task = asyncio.ensure_future(PersistenceMixin.async_reprocess_and_derive(mgr))
    await asyncio.sleep(0)
    mgr._demo_mode = True
    mgr._refresh_lock.release()
    assert (await task)["outcome"] == "demo"
    mgr.async_reprocess.assert_not_awaited()
    mgr._derive_from_ledger.assert_not_called()


@pytest.mark.asyncio
async def test_reprocess_view_reports_demo_mode() -> None:
    from custom_components.finance_dashboard.api import FinanceDashboardReprocessView

    view = FinanceDashboardReprocessView()
    view.json = _FakeJsonMixin().json
    mgr = MagicMock()
    mgr.async_reprocess_and_derive = AsyncMock(
        return_value={"outcome": "demo", "transaction_count": 3}
    )
    with patch("custom_components.finance_dashboard.api.refresh._get_manager", return_value=mgr):
        resp = await view.post(_make_request(is_admin=True))
    assert resp._data["ok"] is False and resp._data["reason"] == "demo_mode"


def _toggle_request(body):
    req = _make_request(is_admin=True)
    entry = SimpleNamespace(entry_id="e", options={})
    req.app["hass"].data = {DOMAIN: {"entry": entry}}
    if isinstance(body, Exception):
        req.json = AsyncMock(side_effect=body)
    else:
        req.json = AsyncMock(return_value=body)
    return req


async def _post_toggle(body, demo_on: bool):
    from custom_components.finance_dashboard.api.demo import (
        FinanceDashboardDemoToggleView,
    )

    view = FinanceDashboardDemoToggleView()
    view.json = _FakeJsonMixin().json
    mgr = SimpleNamespace(demo_mode=demo_on)
    apply = AsyncMock()
    with (
        patch("custom_components.finance_dashboard.api.demo._get_manager", return_value=mgr),
        patch("custom_components.finance_dashboard.async_apply_demo_mode", apply),
    ):
        resp = await view.post(_toggle_request(body))
    return resp, apply


@pytest.mark.asyncio
async def test_demo_stop_on_a_stale_panel_never_turns_the_demo_back_on() -> None:
    """The marker says "Demo beenden" but someone else already ended it: stays off."""
    resp, apply = await _post_toggle({"enabled": False}, demo_on=False)
    assert resp._status == 200 and resp._data == {"demo_mode": False}
    assert apply.await_args.args[-1] is False


@pytest.mark.asyncio
async def test_demo_start_on_a_stale_panel_keeps_the_demo_on() -> None:
    resp, apply = await _post_toggle({"enabled": True}, demo_on=True)
    assert resp._data == {"demo_mode": True}
    assert apply.await_args.args[-1] is True


@pytest.mark.asyncio
async def test_demo_toggle_without_a_state_still_flips() -> None:
    """An older cached panel posts no body: the legacy flip still works."""
    resp, apply = await _post_toggle(ValueError("no body"), demo_on=True)
    assert resp._data == {"demo_mode": False}
    assert apply.await_args.args[-1] is False


@pytest.mark.asyncio
async def test_demo_toggle_rejects_a_non_bool_state() -> None:
    resp, apply = await _post_toggle({"enabled": "false"}, demo_on=True)
    assert resp._status == 400
    apply.assert_not_awaited()


# -- accounts and contracts --------------------------------------------------------


def test_savings_flag_never_writes_demo_accounts() -> None:
    from custom_components.finance_dashboard.contracts import set_account_savings

    mgr = SimpleNamespace(
        demo_mode=True,
        _accounts=[{"id": "d1", "iban": "DE00DEMO", "name": "Demo"}],
        async_set_accounts=MagicMock(),
    )
    assert set_account_savings(mgr, "iban:DE00DEMO", True) is False
    mgr.async_set_accounts.assert_not_called()


@pytest.mark.asyncio
async def test_savings_view_refuses_in_demo() -> None:
    from custom_components.finance_dashboard.api.contracts import (
        FinanceDashboardAccountSavingsView,
    )

    view = FinanceDashboardAccountSavingsView()
    view.json = _FakeJsonMixin().json
    mgr = SimpleNamespace(demo_mode=True, _accounts=[], async_set_accounts=MagicMock())
    req = _make_request(is_admin=True)
    req.json = AsyncMock(return_value={"savings": True})
    with patch("custom_components.finance_dashboard.api.contracts._get_manager", return_value=mgr):
        resp = await view.put(req, "iban:DE00")
    assert resp._status == 400 and resp._data["error"] == "demo_mode"
    mgr.async_set_accounts.assert_not_called()


@pytest.mark.asyncio
async def test_booking_labels_refuse_in_demo_and_never_touch_the_real_store() -> None:
    from custom_components.finance_dashboard.api.labels import FinanceDashboardBookingLabelsView

    view = FinanceDashboardBookingLabelsView()
    view.json = _FakeJsonMixin().json
    demo_tx = {"_ledger_id": "id:d1", "_account_key": "demo-account"}
    mgr = SimpleNamespace(demo_mode=True, _transactions=[demo_tx])
    store = MagicMock()
    store.async_save = AsyncMock()
    get_store = AsyncMock(return_value=store)
    req = _make_request(is_admin=True)
    req.json = AsyncMock(return_value={"labels": ["urlaub"]})
    with (
        patch("custom_components.finance_dashboard.api.labels._get_manager", return_value=mgr),
        patch("custom_components.finance_dashboard.api.labels.async_get_label_store", get_store),
    ):
        resp = await view.put(req, "demo-account|id:d1")
    assert resp._status == 400 and resp._data["error"] == "demo_mode"
    get_store.assert_not_called()
    store.set_booking.assert_not_called()
    store.async_save.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["put", "delete"])
async def test_refund_writes_refuse_in_demo_and_never_touch_the_real_store(method) -> None:
    from custom_components.finance_dashboard.api.refunds import FinanceDashboardRefundView

    view = FinanceDashboardRefundView()
    view.json = _FakeJsonMixin().json
    mgr = SimpleNamespace(demo_mode=True, _transactions=[])
    store = MagicMock()
    store.async_save = AsyncMock()
    get_store = AsyncMock(return_value=store)
    req = _make_request(is_admin=True)
    req.json = AsyncMock(return_value={"expenses": ["demo-account|id:d2"]})
    with (
        patch("custom_components.finance_dashboard.api.refunds._get_manager", return_value=mgr),
        patch("custom_components.finance_dashboard.api.refunds.async_get_refund_store", get_store),
        patch("custom_components.finance_dashboard.api.refunds.async_get_label_store", AsyncMock()),
    ):
        resp = await getattr(view, method)(req, "demo-account|id:d1")
    assert resp._status == 400 and resp._data["error"] == "demo_mode"
    get_store.assert_not_called()
    store.set.assert_not_called()
    store.clear.assert_not_called()
    store.async_save.assert_not_called()


def test_transactions_dialog_explains_a_demo_refusal() -> None:
    src = _src("fd-transactions.js")
    assert src.count('"demo_mode" ? "tx.demo_not_saved"') == 2  # labels and refunds


@pytest.mark.asyncio
async def test_demo_contract_store_is_separate_and_never_saved() -> None:
    from custom_components.finance_dashboard import contracts

    real = MagicMock()
    manager = SimpleNamespace(demo_mode=True)
    hass = MagicMock()
    hass.data = {
        DOMAIN: {
            "entry": SimpleNamespace(entry_id="e"),
            "e": manager,
            contracts._STORE_KEY: real,
        }
    }
    demo = await contracts.async_get_store(hass)
    assert demo is not real
    assert await contracts.async_get_store(hass) is demo  # one per demo session
    demo.learn_alias("demo payee", "s1")
    await demo.async_save_if_changed()  # in memory only: no file, no error
    demo.structure.merge("a", "b")
    await demo.structure.async_save()
    assert real.mock_calls == []  # the real store never saw the demo

    manager.demo_mode = False
    assert await contracts.async_get_store(hass) is real
    assert contracts._DEMO_STORE_KEY not in hass.data[DOMAIN]  # next demo starts clean


# -- frontend (static guards; there is no JS test runner) ---------------------------

FRONTEND = (
    Path(__file__).resolve().parent.parent / "custom_components" / "finance_dashboard" / "frontend"
)


def _src(name: str) -> str:
    return (FRONTEND / name).read_text(encoding="utf-8")


def _method(src: str, head: str) -> str:
    """The body of a class method: from its head to the first closing brace at its indent."""
    start = src.index("\n  " + head)
    return src[start : src.index("\n  }\n", start)]


def test_panel_reads_the_persisted_demo_state_from_the_cache() -> None:
    src = _src("finance-dashboard-panel.js")
    loader = _method(src, "async _loadDemoState() {")
    assert 'callApi("GET", `${DOMAIN}/refresh_status`)' in loader
    assert "POST" not in loader  # never the bank, never a toggle
    assert 'id="demoBar"' in src and 'id="demoStop"' in src


def test_a_demo_import_answer_is_not_an_import_failure() -> None:
    src = _src("finance-dashboard-panel.js")
    body = _method(src, "_toastImport(d) {")
    assert body.index('reason === "demo"') < body.index("shell.toast.import_error")
    assert 'r.reason === "demo_mode"' in src  # the reprocess answer too


def test_panel_sends_the_promised_demo_state() -> None:
    body = _method(_src("finance-dashboard-panel.js"), "async _toggleDemo() {")
    assert "`${DOMAIN}/demo/toggle`, { enabled: !this._demo }" in body


def test_settings_uses_the_shells_demo_toggle() -> None:
    src = _src("fd-settings.js")
    assert "demo/toggle" not in src
    assert '"fd-demo-toggle"' in src


def test_first_run_cards_offer_the_demo() -> None:
    src = _src("fd-home.js")
    assert "this._demoBtn()" in _method(src, "_setupCard(d) {")
    assert _method(src, "_wizardCard(d) {").count("this._demoBtn()") == 2


def test_demo_strings_exist_in_both_locales() -> None:
    keys = (
        "shell.demo.badge",
        "shell.demo.body",
        "shell.demo.stop",
        "shell.toast.reprocess_demo",
        "toast.demo_started_local",
        "settings.adv.demo_on",
        "settings.adv.demo_off",
    )
    for lang in ("de", "en"):
        data = json.loads((FRONTEND / "locales" / f"{lang}.json").read_text(encoding="utf-8"))
        for key in keys:
            assert data.get(key), (lang, key)


# -- entities ------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("linked", [False, True])
async def test_demo_accounts_never_become_entities(linked) -> None:
    from custom_components.finance_dashboard.entity import async_bank_layout
    from tests.test_data_layer import FakeClient, _account, _sub
    from tests.test_data_layer import _manager as _bank_manager

    subs = [_sub("b1", ["u1"])] if linked else []
    mgr = _bank_manager(subs, [_account("u1", "DE111")] if linked else [], FakeClient())
    mgr._credential_manager.async_get_session.return_value = None
    mgr.set_demo_mode(True)
    assert mgr._accounts  # the demo's own
    layout = await async_bank_layout(mgr, mgr._entry)
    found = [(a["id"], a["name"]) for bank in layout for a in bank.accounts]
    assert found == ([("u1", "acc-u1")] if linked else [])
    assert len(layout) == len(subs)
