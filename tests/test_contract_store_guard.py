"""A contract file that could not be read is kept, never overwritten (``storage_guard``).

The contract store and the contract overrides used to start empty and
writable after a read error: the next page load that learned an alias (the
Start badge, the booking list) wrote that empty state over the user's
contracts, notified markers and manual contracts. Now both run read-only:
user edits answer 409 before anything changes, background saves are skipped.
"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.finance_dashboard import contracts as contracts_mod
from custom_components.finance_dashboard.api import contracts as api
from custom_components.finance_dashboard.contracts import (
    STORAGE_KEY_CONTRACTS,
    STORAGE_KEY_OVERRIDES,
    Contract,
    ContractStore,
    _save_notified,
)
from custom_components.finance_dashboard.manager._derived import DerivedMixin
from custom_components.finance_dashboard.recurring import add_months
from custom_components.finance_dashboard.storage_guard import StorageReadOnlyError
from tests.fakes import FakeStore
from tests.test_contracts import TODAY, monthly


class _UnreadableStore:
    """Store whose file cannot be read (OS error / newer on-disk version)."""

    def __init__(self, *args, **kwargs):
        self.saved = []

    async def async_load(self):
        raise OSError("read failed")

    async def async_save(self, data):
        self.saved.append(data)


async def _unreadable() -> ContractStore:
    with patch.object(contracts_mod, "Store", _UnreadableStore):
        store = ContractStore(MagicMock())
    await store.async_load()
    return store


def _recent_rows() -> list[dict]:
    """Five monthly payments up to last month: a series whatever day the test runs."""
    return monthly([-12.99] * 5, name="Streamingdienst", start=add_months(date.today(), -5))


def _saved(store: ContractStore) -> list:
    return [*store._store.saved, *store.structure._store.saved]  # noqa: SLF001


async def test_unreadable_contract_files_refuse_every_save() -> None:
    store = await _unreadable()
    assert store.writable is False and store.load_error == "OSError"
    assert store.structure.writable is False and store.structure.load_error == "OSError"

    # background: a learned alias and a notified marker stay in memory, nothing is written
    store.learn_alias("netflix", "s1")
    await store.async_save_if_changed()
    before = set(store.notified)
    store.notified.add("s1|2026-07-01")
    await _save_notified(store, before, TODAY)
    assert "s1|2026-07-01" in store.notified and store.aliases == {"netflix": "s1"}

    # user edits: refused, and a refused save leaves nothing behind
    with pytest.raises(StorageReadOnlyError):
        store.check_writable()
    with pytest.raises(StorageReadOnlyError):
        store.structure.check_writable()
    store.contracts["s1"] = Contract("s1", start="2026-01-01")
    with pytest.raises(StorageReadOnlyError) as err:
        await store.async_save()
    assert err.value.storage_key == STORAGE_KEY_CONTRACTS and store.contracts == {}
    store.structure.assign("k|L1", "s1")
    with pytest.raises(StorageReadOnlyError) as err:
        await store.structure.async_save()
    assert err.value.storage_key == STORAGE_KEY_OVERRIDES and store.structure.assignments == {}
    assert _saved(store) == []


async def test_a_readable_store_stays_writable() -> None:
    with patch.object(contracts_mod, "Store", FakeStore):
        store = ContractStore(MagicMock())
    await store.async_load()
    assert store.writable is True and store.structure.writable is True
    store.check_writable()
    store.learn_alias("netflix", "s1")
    await store.async_save_if_changed()
    assert store._store._data["aliases"] == {"netflix": "s1"}  # noqa: SLF001


async def test_contract_events_on_an_unreadable_store_save_nothing(monkeypatch) -> None:
    store = await _unreadable()

    async def _get(_hass):
        return store

    monkeypatch.setattr(contracts_mod, "async_get_store", _get)
    hass = SimpleNamespace(bus=SimpleNamespace(async_fire=lambda *_a: None))
    rows = monthly([-12.99] * 5, name="Streamingdienst")
    await contracts_mod.async_fire_contract_events(hass, rows, today=TODAY)
    await contracts_mod.async_fire_contract_events(hass, rows, today=TODAY)
    assert _saved(store) == []
    assert contracts_mod.RECURRING_SEEDED in store.notified  # kept in memory: no second seed


class _Host(DerivedMixin):
    def __init__(self, rows):
        self._hass = SimpleNamespace(data={})
        self._transactions = rows
        self._accounts = []
        self._demo_mode = False
        self.remembered = 0

    def remember_contract_categories(self, _contracts):
        self.remembered += 1


@pytest.mark.parametrize("cached", [True, False])
async def test_a_contracts_read_on_an_unreadable_store_saves_nothing(cached) -> None:
    """The Start badge and the booking list read contracts: never a write over the file."""
    store = await _unreadable()
    rows = _recent_rows()
    manager = _Host(rows) if cached else SimpleNamespace(_transactions=rows, _accounts=[])
    request = MagicMock()
    request.app = {"hass": MagicMock()}
    with (
        patch.object(contracts_mod, "async_get_store", AsyncMock(return_value=store)),
        patch.object(api, "async_get_store", AsyncMock(return_value=store)),
    ):
        _store, first = await api._contracts_for(request, manager)
        await api._contracts_for(request, manager)
    assert first and store.aliases  # detection ran, the aliases were learned in memory
    assert _saved(store) == []


async def test_async_get_store_raises_and_clears_the_read_only_repair() -> None:
    raised, cleared = MagicMock(), MagicMock()
    hass = SimpleNamespace(data={})
    with (
        patch.object(contracts_mod, "Store", _UnreadableStore),
        patch.object(contracts_mod, "raise_read_only_issue", raised),
        patch.object(contracts_mod, "clear_read_only_issue", cleared),
    ):
        store = await contracts_mod.async_get_store(hass)
    assert store.writable is False
    assert {c.args[1:] for c in raised.call_args_list} == {
        (STORAGE_KEY_CONTRACTS, "OSError"),
        (STORAGE_KEY_OVERRIDES, "OSError"),
    }
    assert not cleared.called

    raised.reset_mock()
    hass = SimpleNamespace(data={})
    with (
        patch.object(contracts_mod, "Store", FakeStore),
        patch.object(contracts_mod, "raise_read_only_issue", raised),
        patch.object(contracts_mod, "clear_read_only_issue", cleared),
    ):
        await contracts_mod.async_get_store(hass)
    assert not raised.called
    assert {c.args[1] for c in cleared.call_args_list} == {
        STORAGE_KEY_CONTRACTS,
        STORAGE_KEY_OVERRIDES,
    }


# ---------------------------------------------------------------------------
# Write endpoints answer 409 before anything changes
# ---------------------------------------------------------------------------


def _request(body: dict | None = None) -> MagicMock:
    user = SimpleNamespace(is_admin=True, name="Anna", id="u1")
    request = MagicMock()
    request.get.side_effect = lambda key, default=None: user if key == "hass_user" else default
    request.__getitem__ = MagicMock(return_value=user)
    request.app = {"hass": MagicMock()}
    request.json = AsyncMock(return_value=body or {})
    return request


def _view(cls):
    view = cls()
    view.json = lambda data, status_code=200: SimpleNamespace(data=data, status=status_code)
    return view


async def test_contract_edit_answers_409_on_an_unreadable_store() -> None:
    store = await _unreadable()
    rows = _recent_rows()
    mgr = MagicMock()
    mgr._transactions, mgr._accounts = rows, []
    sid = "s1"  # refused before the series is even looked up
    with (
        patch.object(api, "_get_manager", return_value=mgr),
        patch.object(api, "async_get_store", AsyncMock(return_value=store)),
    ):
        put = await _view(api.FinanceDashboardContractView).put(
            _request({"review": "not_contract"}), sid
        )
        post = await _view(api.FinanceDashboardContractsView).post(
            _request({"name": "Hausrat", "amount": 90, "interval": "yearly"})
        )
        merge = await _view(api.FinanceDashboardContractOverridesView).post(
            _request({"action": "unsplit", "series_id": sid})
        )
        delete = await _view(api.FinanceDashboardContractView).delete(_request(), "m_hausrat")
    for resp in (put, post, merge, delete):
        assert resp.status == 409 and resp.data["error"] == "storage_read_only"
    assert store.contracts == {} and store.manual == {} and _saved(store) == []


async def test_contract_question_answer_is_refused_before_any_change() -> None:
    from custom_components.finance_dashboard.api import questions
    from custom_components.finance_dashboard.manager._questions import QuestionError

    store = await _unreadable()
    manager = SimpleNamespace(_memory=object(), _demo_mode=False)
    body = {"type": "contract", "id": "contract:s1", "answer": "subscription"}
    with (
        patch.object(api, "_contracts_for", AsyncMock(return_value=(store, [{"id": "s1"}]))),
        pytest.raises(QuestionError) as err,
    ):
        await questions._answer_contract_question(_request(body), manager, body)
    assert err.value.code == "storage_read_only"
    assert store.contracts == {} and _saved(store) == []


async def test_label_delete_keeps_the_label_while_the_contracts_are_unreadable() -> None:
    from custom_components.finance_dashboard.api import labels as labels_api
    from custom_components.finance_dashboard.labels import LabelStore

    contract_store = await _unreadable()
    label_store = LabelStore(None, store=FakeStore())
    lid = label_store.add("Urlaub")
    with (
        patch.object(labels_api, "async_get_label_store", AsyncMock(return_value=label_store)),
        patch.object(labels_api, "async_get_store", AsyncMock(return_value=contract_store)),
    ):
        resp = await _view(labels_api.FinanceDashboardLabelView).delete(_request(), lid)
    assert resp.status == 409 and resp.data["error"] == "storage_read_only"
    assert lid in label_store.custom


async def test_renames_are_kept_while_the_contract_overrides_are_unreadable() -> None:
    """Finding nothing to move in an empty, unreadable store proves nothing."""
    from custom_components.finance_dashboard.labels import LabelStore
    from custom_components.finance_dashboard.manager._persistence import PersistenceMixin
    from custom_components.finance_dashboard.refund_store import RefundStore

    store = await _unreadable()
    host = SimpleNamespace(
        _hass=MagicMock(), _memory=None, _async_move_transfer_decisions=AsyncMock()
    )
    labels = LabelStore(None, store=FakeStore())
    refunds = RefundStore(None, store=FakeStore())
    with (
        patch.object(contracts_mod, "async_get_store", AsyncMock(return_value=store)),
        patch(
            "custom_components.finance_dashboard.labels.async_get_label_store",
            AsyncMock(return_value=labels),
        ),
        patch(
            "custom_components.finance_dashboard.refund_store.async_get_refund_store",
            AsyncMock(return_value=refunds),
        ),
        pytest.raises(StorageReadOnlyError) as err,
    ):
        await PersistenceMixin._async_rename_booking_refs(host, {"k": {"old": "new"}})
    assert err.value.storage_key == STORAGE_KEY_OVERRIDES and _saved(store) == []
