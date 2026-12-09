"""One data-version cache (``manager/_derived.py``) for the views over the whole ledger.

Contract detection, the refund matcher and the counted view run once per data
version; every write path that changes their input invalidates it: a
re-derive, a label / refund / contract store save, a contract category that
moved bookings in place, a contract decision kept in memory. Demo mode
bypasses the cache.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.finance_dashboard import contracts as contracts_mod
from custom_components.finance_dashboard import refund_matcher
from custom_components.finance_dashboard.const import DOMAIN
from custom_components.finance_dashboard.labels import LabelStore
from custom_components.finance_dashboard.manager import FinanceDashboardManager
from custom_components.finance_dashboard.manager._banks import BankMixin
from custom_components.finance_dashboard.manager._derived import DerivedMixin
from custom_components.finance_dashboard.manager._review import ReviewMixin
from custom_components.finance_dashboard.refund_store import RefundStore
from tests.fakes import FakeStore
from tests.test_contracts import blank_store


class _Host(ReviewMixin, DerivedMixin):
    def __init__(self) -> None:
        self._hass = SimpleNamespace(data={})
        self._transactions: list[dict] = []
        self._accounts = [{"id": "a1", "type": "personal", "person": "Anna"}]
        self._demo_mode = False


def _store():
    store = blank_store()
    store.structure = None
    store.async_save_if_changed = AsyncMock()
    return store


async def _contracts(host, store, calls):
    def fake_build(*_a, **_k):
        calls.append(1)
        return [{"id": "s1"}]

    with (
        patch.object(contracts_mod, "async_get_store", AsyncMock(return_value=store)),
        patch.object(contracts_mod, "build_contracts", fake_build),
    ):
        return await host._contracts_list()


async def test_two_requests_run_detection_once_and_a_rederive_invalidates() -> None:
    host, store, calls = _Host(), _store(), []
    first = await _contracts(host, store, calls)
    first[0]["id"] = "mutated"  # a caller must not poison the cache
    assert await _contracts(host, store, calls) == [{"id": "s1"}]
    assert len(calls) == 1

    host._derive_version = getattr(host, "_derive_version", 0) + 1  # what _derive_from_ledger does
    await _contracts(host, store, calls)
    assert len(calls) == 2


async def test_a_contract_decision_in_memory_invalidates() -> None:
    """``split`` is tried before it is saved: the store's state is part of the key."""
    host, store, calls = _Host(), _store(), []
    await _contracts(host, store, calls)
    store.aliases["netflix"] = "s1"
    await _contracts(host, store, calls)
    assert len(calls) == 2


async def test_a_contract_store_save_invalidates() -> None:
    host, store, calls = _Host(), _store(), []
    host._hass.data[DOMAIN] = {contracts_mod._STORE_KEY: store}  # noqa: SLF001
    await _contracts(host, store, calls)
    store.revision = getattr(store, "revision", 0) + 1  # what ContractStore.async_save does
    await _contracts(host, store, calls)
    assert len(calls) == 2


async def test_demo_mode_bypasses_the_contract_cache() -> None:
    host, store, calls = _Host(), _store(), []
    host._demo_mode = True
    await _contracts(host, store, calls)
    await _contracts(host, store, calls)
    assert len(calls) == 2


async def test_dismissed_series_come_from_the_cache_too() -> None:
    host, store = _Host(), _store()
    built = []

    def fake_build(*_a, dismissed=None, **_k):
        built.append(1)
        dismissed.append({"id": "gone"})
        return [{"id": "s1"}]

    with (
        patch.object(contracts_mod, "async_get_store", AsyncMock(return_value=store)),
        patch.object(contracts_mod, "build_contracts", fake_build),
    ):
        await host.async_contracts()
        dismissed: list = []
        assert await host.async_contracts(dismissed) == [{"id": "s1"}]
    assert dismissed == [{"id": "gone"}] and len(built) == 1


def test_derive_from_ledger_bumps_version() -> None:
    import inspect

    assert "_derive_version" in inspect.getsource(BankMixin._derive_from_ledger)


# ---------------------------------------------------------------------------
# Store revisions: bumped inside each store's own save
# ---------------------------------------------------------------------------


async def test_every_store_save_bumps_its_revision() -> None:
    labels = LabelStore(None, store=FakeStore())
    refunds = RefundStore(None, store=FakeStore())
    structure = contracts_mod.ContractStructure(None, store=FakeStore())
    for store in (labels, refunds, structure):
        before = store.revision
        await store.async_save()
        assert store.revision == before + 1

    contract_store = blank_store()
    contract_store._store = FakeStore()  # noqa: SLF001
    contract_store.revision = 0
    await contract_store.async_save()
    assert contract_store.revision == 1
    contract_store.learn_alias("netflix", "s1")  # a learned alias changes the detection input
    assert contract_store.revision == 2


# ---------------------------------------------------------------------------
# Refund analysis and counted view on the manager
# ---------------------------------------------------------------------------


def _manager():
    mgr = FinanceDashboardManager.__new__(FinanceDashboardManager)
    labels = LabelStore(None, store=FakeStore())
    refunds = RefundStore(None, store=FakeStore())
    hass = MagicMock()
    hass.data = {DOMAIN: {"_label_store": labels, "_refund_store": refunds}}
    mgr._hass = hass
    mgr._accounts = []
    mgr._transactions = [
        {"_account_key": "k", "_ledger_id": "E", "bookingDate": "2026-03-01",
         "transactionAmount": {"amount": "-40"}, "category": "shopping", "_status": "booked"},
        {"_account_key": "k", "_ledger_id": "R", "bookingDate": "2026-03-05",
         "transactionAmount": {"amount": "40"}, "category": "other", "_status": "booked"},
    ]
    mgr._transfer_overrides = {}
    mgr._demo_mode = False
    mgr._contract_categories = {}
    return mgr, labels, refunds


@pytest.fixture
def analyse_calls(monkeypatch):
    calls: list[dict] = []

    def fake_analyse(_txns, manual=None, labels=None):
        calls.append({"manual": dict(manual or {}), "labels": dict(labels or {})})
        allocations = {r: {e: 40.0 for e in exp} for r, exp in (manual or {}).items()}
        return {"allocations": allocations, "proposals": [], "confidence": {}}

    monkeypatch.setattr(refund_matcher, "analyse", fake_analyse)
    return calls


async def test_refund_analysis_runs_once_until_a_label_or_refund_write(analyse_calls) -> None:
    mgr, labels, refunds = _manager()
    assert mgr.get_refund_analysis()["allocations"] == {}
    mgr.get_refund_analysis()["allocations"]["x"] = {}  # a caller's change stays out
    assert mgr.get_refund_analysis()["allocations"] == {}
    assert len(analyse_calls) == 1

    # a refund write, no re-derive: the next read sees it
    refunds.set("k|R", ["k|E"])
    await refunds.async_save()
    assert mgr.get_refund_analysis()["allocations"] == {"k|R": {"k|E": 40.0}}
    assert len(analyse_calls) == 2

    labels.bookings["k|E"] = ["no_refund"]
    await labels.async_save()
    mgr.get_refund_analysis()
    assert len(analyse_calls) == 3 and analyse_calls[-1]["labels"] == {"k|E": ["no_refund"]}


async def test_the_counted_view_follows_the_refund_cache(analyse_calls) -> None:
    mgr, _labels, refunds = _manager()
    first = mgr._counted_view()
    first.clear()  # the caller's list is its own
    assert len(mgr._counted_view()) == 2 and len(analyse_calls) == 1
    refunds.set("k|R", ["k|E"])
    await refunds.async_save()
    mgr._counted_view()
    assert len(analyse_calls) == 2


def test_demo_mode_bypasses_the_refund_cache(analyse_calls) -> None:
    mgr, _labels, _refunds = _manager()
    mgr._demo_mode = True
    mgr.get_refund_analysis()
    mgr.get_refund_analysis()
    assert len(analyse_calls) == 2


def test_a_contract_category_change_invalidates_once(analyse_calls) -> None:
    mgr, _labels, _refunds = _manager()
    mgr.get_refund_analysis()
    contract = [{"id": "c1", "category": "media", "ledger_ids": ["k|E"], "display_name": "Abo"}]
    mgr.remember_contract_categories(contract)
    assert mgr._transactions[0]["category"] == "media"
    rev = mgr._contract_cat_rev
    mgr.get_refund_analysis()
    assert len(analyse_calls) == 2
    # the same contracts again change nothing: no rebuild
    mgr.remember_contract_categories(contract)
    assert mgr._contract_cat_rev == rev
    mgr.get_refund_analysis()
    assert len(analyse_calls) == 2


def test_the_manager_carries_the_cache() -> None:
    assert issubclass(FinanceDashboardManager, DerivedMixin)
