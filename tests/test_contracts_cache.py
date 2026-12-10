"""One data-version cache (``manager/_derived.py``) for the views over the whole ledger.

Contract detection, the refund matcher and the counted view run once per data
version; every write path that changes their input invalidates it: a
re-derive, a label / refund / contract store save, a contract category that
moved bookings in place, a contract decision kept in memory. Demo mode
bypasses the cache.
"""

from __future__ import annotations

from datetime import date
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
from custom_components.finance_dashboard.recurring import add_months
from custom_components.finance_dashboard.refund_store import RefundStore
from tests.fakes import FakeStore
from tests.test_contracts import blank_store, monthly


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


@pytest.mark.parametrize(
    "change",
    [
        lambda h, s: setattr(h, "_derive_version", 1),  # ledger, answer, owner: a re-derive
        lambda h, s: setattr(h, "_contract_cat_rev", 1),
        lambda h, s: h._accounts[0].update(person="Max"),
        lambda h, s: h._transfer_overrides.update({"chain:1": False}),
        lambda h, s: setattr(h, "_transactions", [{"bookingDate": "2026-01-01"}]),
        lambda h, s: s.contracts.update(s1=contracts_mod.Contract("s1", start="2026-01-01")),
        lambda h, s: s.manual.update(m={"name": "Hausrat", "interval": "yearly", "created": ""}),
        lambda h, s: s.structure.merges.update(a=["b"]),
        lambda h, s: s.structure.splits.update(payee="amount"),
        lambda h, s: s.structure.assignments.update(key="s1"),
    ],
)
async def test_every_input_of_the_contract_list_invalidates(change) -> None:
    host, store, calls = _Host(), _store(), []
    host._transfer_overrides = {}
    store.structure = contracts_mod.ContractStructure(None, store=FakeStore())
    await _contracts(host, store, calls)
    await _contracts(host, store, calls)
    assert len(calls) == 1
    change(host, store)
    await _contracts(host, store, calls)
    assert len(calls) == 2


async def test_the_start_page_never_saves_but_a_contracts_read_does() -> None:
    """GET /home reads the list without a write; what it learned is saved by the next reader."""
    from custom_components.finance_dashboard.api import questions

    host, store = _Host(), _store()
    host.get_questions = lambda _user: {"questions": []}
    request = MagicMock()
    with (
        patch.object(contracts_mod, "async_get_store", AsyncMock(return_value=store)),
        patch.object(contracts_mod, "build_contracts", lambda *_a, **_k: []),
    ):
        await questions.async_question_queue(request, host)  # the badge
        await host._contracts_list()  # the hint and year inputs
        store.async_save_if_changed.assert_not_awaited()
        await host.async_contracts()  # a cache hit still saves what was learned
        store.async_save_if_changed.assert_awaited_once()


async def test_a_rederive_during_the_save_is_not_cached_as_current() -> None:
    host, store, calls = _Host(), _store(), []

    async def save_while_rederiving():
        host._derive_version = 1

    store.async_save_if_changed = save_while_rederiving

    def fake_build(*_a, **_k):
        calls.append(1)
        return []

    with (
        patch.object(contracts_mod, "async_get_store", AsyncMock(return_value=store)),
        patch.object(contracts_mod, "build_contracts", fake_build),
    ):
        await host.async_contracts()
        await host.async_contracts()
    assert len(calls) == 2


async def test_a_chain_decision_reaches_the_rows_before_its_save() -> None:
    mgr, _labels, _refunds = _manager()
    for row in mgr._transactions:
        row.update(_transfer_chain_id="c1", _transfer_confirmed=None)
    assert mgr._counted_view() == []
    seen = []

    async def save(_overrides):
        seen.append(len(mgr._counted_view()))  # a read while the save is pending

    mgr._transfer_override_store = SimpleNamespace(async_save=save)
    await mgr.async_confirm_transfer_chain("c1", False)
    assert seen[0] > 0 and len(mgr._counted_view()) == seen[0]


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
    for store in (LabelStore(None, store=FakeStore()), RefundStore(None, store=FakeStore())):
        before = store.revision
        await store.async_save()
        assert store.revision == before + 1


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
    mgr._entry = SimpleNamespace(data={})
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


def _mixed_candidate_rows() -> list[dict]:
    """Card payments at one payee: a candidate, four times leisure and once other."""
    rows = monthly(
        [-20.0, -21.0, -20.0, -21.0, -20.0],
        name="Kletterhalle",
        start=add_months(date.today(), -5),
        category="leisure",
        remittanceInformationUnstructured="VISA Debitkartenumsatz",
        _account_key="k",
    )
    for i, row in enumerate(rows):
        row["_ledger_id"] = f"L{i}"
    rows[2]["category"] = "other"
    return rows


async def test_a_contract_answer_moves_its_bookings_without_a_contracts_read() -> None:
    """The question queue never applies contract categories, so the answer has to."""
    from custom_components.finance_dashboard.api import questions
    from custom_components.finance_dashboard.merchants import MerchantMemory

    mgr, _labels, _refunds = _manager()
    with patch.object(contracts_mod, "Store", FakeStore):
        store = contracts_mod.ContractStore(MagicMock())
    mgr._hass.data[DOMAIN]["_contract_store"] = store
    mgr._entry = SimpleNamespace(data={})
    mgr._memory = MerchantMemory(store=FakeStore())
    mgr._transactions = _mixed_candidate_rows()
    await mgr._async_refresh_contract_categories()
    (item,) = await mgr.async_contracts()
    assert item["candidate"] and item["category"] == "leisure"
    rev = mgr._contract_cat_rev
    assert [t["category"] for t in mgr._counted_view()].count("other") == 1

    request = MagicMock()
    request.app = {"hass": mgr._hass}
    request.__getitem__ = MagicMock(return_value=SimpleNamespace(id="u1"))
    body = {"type": "contract", "id": f"contract:{item['id']}", "answer": "subscription"}
    out = await questions._answer_contract_question(request, mgr, body)
    assert out["answered_household"] == 1

    assert mgr._contract_cat_rev == rev + 1
    assert mgr._transactions[2]["_own_category"] == "other"
    assert {t["category"] for t in mgr._counted_view()} == {"leisure"}


async def test_deleting_a_manual_contract_gives_its_bookings_back_at_once() -> None:
    """No contracts read follows the delete, and the totals must not wait for one."""
    from custom_components.finance_dashboard.api import contracts as api

    mgr, _labels, _refunds = _manager()
    with patch.object(contracts_mod, "Store", FakeStore):
        store = contracts_mod.ContractStore(MagicMock())
    mgr._hass.data[DOMAIN]["_contract_store"] = store
    row = mgr._transactions[0]
    mid = store.add_manual(
        {"name": "Sportverein", "amount": 40, "interval": "monthly", "category": "leisure"},
        date(2026, 4, 1),
    )
    store.structure.assignments["k|E"] = mid
    await mgr._async_refresh_contract_categories()
    assert (row["category"], row["_own_category"]) == ("leisure", "shopping")
    rev = mgr._contract_cat_rev

    request = MagicMock()
    request.app = {"hass": mgr._hass}
    request.get = lambda _key, _default=None: SimpleNamespace(id="u1", is_admin=True)
    view = api.FinanceDashboardContractView()
    view.json = lambda data, status_code=200: SimpleNamespace(data=data, status=status_code)
    with patch.object(api, "_get_manager", return_value=mgr):
        out = await view.delete(request, mid)
    assert out.status == 200 and out.data["deleted"] is True
    assert row["category"] == "shopping" and "_own_category" not in row
    assert mgr._contract_cat_rev == rev + 1


def test_the_manager_carries_the_cache() -> None:
    assert issubclass(FinanceDashboardManager, DerivedMixin)
