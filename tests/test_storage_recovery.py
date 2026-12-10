"""R8 — Corrupt storage file must not crash async_initialize.

Simulates a JSONDecodeError from the storage layer and verifies the
manager starts cleanly with empty state and raises a repair issue.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_mock_hass() -> MagicMock:
    hass = MagicMock()
    hass.data = {}
    return hass


def _make_mock_entry() -> MagicMock:
    entry = MagicMock()
    entry.data = {"accounts": []}
    entry.options = {}
    return entry


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_corrupt_storage_does_not_raise() -> None:
    """async_initialize must complete without raising when storage is corrupt."""
    from custom_components.finance_dashboard.data_store import Ledger
    from custom_components.finance_dashboard.manager import FinanceDashboardManager
    from tests.fakes import FakeEncryptedStore, FakeStore

    hass = _make_mock_hass()
    entry = _make_mock_entry()

    # Mock CredentialManager and TransactionCategorizer so we don't need HA;
    # plan and merchant memory read fine, only the transaction cache is corrupt
    with (
        patch(
            "custom_components.finance_dashboard.credential_manager.CredentialManager"
        ) as MockCred,
        patch(
            "custom_components.finance_dashboard.categorizer.TransactionCategorizer"
        ) as MockCat,
        patch("custom_components.finance_dashboard.merchants.Store", FakeStore),
    ):
        mock_cred_inst = AsyncMock()
        MockCred.return_value = mock_cred_inst
        MockCat.return_value = MagicMock()

        mgr = FinanceDashboardManager(hass, entry)
        mgr._plan_store._store = FakeStore()
        mgr._ledger = Ledger(FakeEncryptedStore())

        # Inject corrupt storage — Store.async_load raises JSONDecodeError
        mgr._transaction_store = AsyncMock()
        mgr._transaction_store.async_load.side_effect = json.JSONDecodeError(
            "Expecting value", "", 0
        )

        # Patch repair issue creation so it doesn't call real HA helpers
        with patch.object(mgr, "_raise_storage_corrupt_issue") as mock_repair:
            # Must NOT raise
            await mgr.async_initialize()

        # Manager must start with empty state
        assert mgr._transactions == [], (
            "Expected empty transactions after corrupt storage"
        )
        assert mgr._tx_by_account == {}, (
            "Expected empty tx_by_account after corrupt storage"
        )

        # Repair issue must have been raised
        mock_repair.assert_called_once()
        call_args = mock_repair.call_args
        assert call_args is not None
        # First arg is storage_key, second is error_class
        error_class_arg = call_args[0][1] if call_args[0] else call_args[1].get("error_class", "")
        assert error_class_arg == "JSONDecodeError", (
            f"Expected error_class='JSONDecodeError', got '{error_class_arg}'"
        )


@pytest.mark.asyncio
async def test_valid_storage_loads_normally() -> None:
    """async_initialize with valid storage must populate transactions."""
    from custom_components.finance_dashboard.data_store import Ledger
    from custom_components.finance_dashboard.manager import FinanceDashboardManager
    from tests.fakes import FakeEncryptedStore

    hass = _make_mock_hass()
    entry = _make_mock_entry()

    valid_cache = {
        "tx_by_account": {
            "acc1": [
                {
                    "transactionId": "t1",
                    "_account_id": "acc1",
                    "bookingDate": "2024-01-01",
                }
            ]
        },
        "balances": {},
        "last_refresh": "2024-01-01T12:00:00",
        "last_refresh_stats": {},
    }

    with (
        patch(
            "custom_components.finance_dashboard.credential_manager.CredentialManager"
        ) as MockCred,
        patch(
            "custom_components.finance_dashboard.categorizer.TransactionCategorizer"
        ) as MockCat,
    ):
        MockCred.return_value = AsyncMock()
        MockCat.return_value = MagicMock()

        mgr = FinanceDashboardManager(hass, entry)
        mgr._ledger = Ledger(FakeEncryptedStore())
        mgr._transaction_store = AsyncMock()
        mgr._transaction_store.async_load.return_value = valid_cache

        await mgr.async_initialize()

    assert len(mgr._transactions) == 1
    assert mgr._transactions[0]["transactionId"] == "t1"
    assert "acc1" in mgr._tx_by_account


# ---------------------------------------------------------------------------
# A store that could not be read is kept: saves are refused, never an
# empty state written over the user's file.
# ---------------------------------------------------------------------------


class _UnreadableStore:
    """Store whose file cannot be read (OS error / newer on-disk version)."""

    def __init__(self, *args, **kwargs):
        self.saved = []

    async def async_load(self):
        raise OSError("read failed")

    async def async_save(self, data):
        self.saved.append(data)


@pytest.mark.asyncio
async def test_unreadable_budget_plan_is_never_overwritten() -> None:
    from custom_components.finance_dashboard.budget_plan import BudgetPlan, BudgetPlanStore
    from custom_components.finance_dashboard.storage_guard import StorageReadOnlyError

    store = BudgetPlanStore.__new__(BudgetPlanStore)
    store._store = _UnreadableStore()
    store._plan = None
    store.writable, store.load_error = True, None

    plan = await store.async_load()
    assert plan.is_empty() and store.writable is False and store.load_error == "OSError"
    with pytest.raises(StorageReadOnlyError) as err:
        await store.async_save(BudgetPlan())
    assert err.value.translation_key == "storage_read_only"
    assert store._store.saved == []


@pytest.mark.asyncio
async def test_unreadable_merchant_memory_refuses_every_save() -> None:
    from custom_components.finance_dashboard.merchants import MerchantMemory
    from custom_components.finance_dashboard.storage_guard import StorageReadOnlyError

    raw = _UnreadableStore()
    mem = MerchantMemory(store=raw)
    with pytest.raises(OSError):
        await mem.async_load()
    assert mem.writable is False
    mem.learn_merchant("rewe", "groceries")
    with pytest.raises(StorageReadOnlyError):
        await mem.async_save()
    assert raw.saved == []
    # the refused change does not live on in memory (a re-derive would show it)
    assert mem.known_merchants() == {}
    with pytest.raises(StorageReadOnlyError):
        mem.check_writable()


@pytest.mark.asyncio
async def test_unreadable_stores_raise_a_repair_and_answers_are_not_saved() -> None:
    """Startup keeps both files and raises the read-only repair; an answer is refused."""
    from custom_components.finance_dashboard.const import STORAGE_KEY_BUDGET_PLAN
    from custom_components.finance_dashboard.data_store import Ledger
    from custom_components.finance_dashboard.manager import FinanceDashboardManager
    from custom_components.finance_dashboard.manager._questions import QuestionError
    from custom_components.finance_dashboard.merchants import STORAGE_KEY_MERCHANTS
    from custom_components.finance_dashboard.storage_guard import StorageReadOnlyError
    from tests.fakes import FakeEncryptedStore, FakeStore

    stores: list[_UnreadableStore] = []

    def _memory_store(*args, **kwargs):
        stores.append(_UnreadableStore())
        return stores[-1]

    with (
        patch(
            "custom_components.finance_dashboard.credential_manager.CredentialManager"
        ) as MockCred,
        patch(
            "custom_components.finance_dashboard.categorizer.TransactionCategorizer"
        ) as MockCat,
        patch("custom_components.finance_dashboard.merchants.Store", _memory_store),
    ):
        MockCred.return_value = AsyncMock()
        MockCat.return_value = MagicMock()
        mgr = FinanceDashboardManager(_make_mock_hass(), _make_mock_entry())
        plan_raw = _UnreadableStore()
        mgr._plan_store._store = plan_raw
        mgr._ledger = Ledger(FakeEncryptedStore())
        mgr._transaction_store = FakeStore()
        with patch.object(mgr, "_raise_storage_corrupt_issue") as mock_repair:
            await mgr.async_initialize()

    raised = {c.args[0]: c.kwargs.get("translation_key") for c in mock_repair.call_args_list}
    assert raised[STORAGE_KEY_MERCHANTS] == "storage_read_only"
    assert raised[STORAGE_KEY_BUDGET_PLAN] == "storage_read_only"
    assert mgr._memory.writable is False and mgr._plan_store.writable is False

    mgr._transactions = [
        {"_ledger_id": "L1", "_account_key": "k", "creditorName": "Kiosk", "category": "other"}
    ]
    with pytest.raises(QuestionError) as answer_err:
        await mgr.async_answer_question(
            question_id="kiosk", category="food", reach="merchant", user_id="u1"
        )
    assert answer_err.value.code == "storage_read_only"
    assert mgr._memory.known_merchants() == {}  # refused before anything changed
    with pytest.raises(StorageReadOnlyError):
        await mgr._plan_store.async_save(mgr._plan_store.plan)
    assert plan_raw.saved == [] and all(not s.saved for s in stores)

    # a plan edit is refused before the cached plan changes
    with pytest.raises(StorageReadOnlyError):
        await mgr.async_set_cost_position({"name": "Rent", "amount": 900.0, "owner": "shared"})
    with pytest.raises(StorageReadOnlyError):
        await mgr.async_set_income({"person": "Anna", "deposit": 2000.0})
    assert mgr.budget_plan.is_empty() and plan_raw.saved == []


@pytest.mark.asyncio
async def test_refused_plan_save_drops_the_in_place_edit() -> None:
    """A caller that edits the cached plan and then saves leaves nothing behind."""
    from custom_components.finance_dashboard.budget_plan import BudgetPlanStore
    from custom_components.finance_dashboard.storage_guard import StorageReadOnlyError

    store = BudgetPlanStore.__new__(BudgetPlanStore)
    store._store = _UnreadableStore()
    store._plan = None
    store.writable, store.load_error = True, None

    plan = await store.async_load()
    plan.edit_position({"name": "Rent", "amount": 900.0, "owner": "shared"})
    with pytest.raises(StorageReadOnlyError):
        await store.async_save(plan)
    assert store.plan.is_empty() and (await store.async_load()).is_empty()
    with pytest.raises(StorageReadOnlyError):
        store.check_writable()


class _ReadOnlyQMgr:
    """Questions + ownership on a merchant memory whose file could not be read."""

    def __init__(self):
        from custom_components.finance_dashboard.merchants import MerchantMemory

        self._memory = MerchantMemory(store=_UnreadableStore())
        self._memory.writable = False
        self._demo_mode = False
        self._transactions = [
            {"_ledger_id": "L1", "_account_key": "k", "creditorName": "Kiosk", "category": "other"}
        ]
        self._transfer_overrides = {}
        self._accounts = []
        self.persons = [{"name": "Anna"}]
        self._hass = MagicMock()
        self.derived = 0

    def _derive_from_ledger(self, _o=None):
        self.derived += 1

    async def async_apply_owner_change(self):
        self.derived += 1


def _read_only_mgr():
    from custom_components.finance_dashboard.manager import FinanceDashboardManager
    from custom_components.finance_dashboard.manager._ownership import OwnershipMixin
    from custom_components.finance_dashboard.manager._questions import QuestionsMixin

    class _M(_ReadOnlyQMgr, OwnershipMixin, QuestionsMixin):
        def _valid_owners(self):
            return FinanceDashboardManager._valid_owners(self)

    return _M()


@pytest.mark.asyncio
async def test_read_only_memory_refuses_owner_corrections_before_any_change() -> None:
    from custom_components.finance_dashboard.manager._questions import QuestionError

    m = _read_only_mgr()
    with pytest.raises(QuestionError) as err:
        await m.async_correct_owner(ledger_id="k|L1", owner="Anna", reach="merchant")
    assert err.value.code == "storage_read_only"
    with pytest.raises(QuestionError):
        await m.async_set_series_owner(series_id="series:x", owner="Anna")
    assert m._memory.known_merchants() == {} and m.derived == 0


@pytest.mark.asyncio
async def test_read_only_memory_keeps_a_contract_answer_without_counting_it() -> None:
    """The answer lives in its own store; only the counters (in memory) are skipped."""
    m = _read_only_mgr()
    with patch("custom_components.finance_dashboard.manager._questions.dt_util") as du:
        from datetime import datetime

        du.now.return_value = datetime(2026, 10, 28, 12, 0).astimezone()
        out = await m.async_count_contract_answer("u1")
    assert out["point_awarded"] is False and out["answered_household"] == 0
    assert m._memory._store.saved == []


@pytest.mark.asyncio
async def test_a_readable_memory_and_plan_clear_an_old_read_only_repair() -> None:
    """The persistent repair must not outlive the unreadable file."""
    from custom_components.finance_dashboard.const import (
        STORAGE_KEY_BUDGET_PLAN,
        STORAGE_KEY_LEDGER,
    )
    from custom_components.finance_dashboard.data_store import Ledger
    from custom_components.finance_dashboard.manager import FinanceDashboardManager
    from custom_components.finance_dashboard.merchants import STORAGE_KEY_MERCHANTS
    from tests.fakes import FakeEncryptedStore, FakeStore

    with (
        patch(
            "custom_components.finance_dashboard.credential_manager.CredentialManager"
        ) as MockCred,
        patch(
            "custom_components.finance_dashboard.categorizer.TransactionCategorizer"
        ) as MockCat,
        patch("custom_components.finance_dashboard.merchants.Store", FakeStore),
    ):
        MockCred.return_value = AsyncMock()
        MockCat.return_value = MagicMock()
        mgr = FinanceDashboardManager(_make_mock_hass(), _make_mock_entry())
        mgr._plan_store._store = FakeStore()
        mgr._ledger = Ledger(FakeEncryptedStore())
        mgr._transaction_store = FakeStore()
        with (
            patch.object(mgr, "_raise_storage_corrupt_issue") as raised,
            patch.object(mgr, "_clear_storage_corrupt_issue") as cleared,
        ):
            await mgr.async_initialize()

    assert not [c for c in raised.call_args_list if c.kwargs.get("translation_key")]
    assert {c.args[0] for c in cleared.call_args_list} == {
        STORAGE_KEY_MERCHANTS,
        STORAGE_KEY_BUDGET_PLAN,
        STORAGE_KEY_LEDGER,
        "finance_dashboard_transactions",
    }


@pytest.mark.parametrize("module", ["ownership", "review"])
def test_question_endpoints_answer_409_for_a_read_only_store(module) -> None:
    """One store state, one status: like the plan paths, not a 400 bad request."""
    import importlib

    from custom_components.finance_dashboard.manager._questions import QuestionError
    from tests.test_admin_gating import _FakeJsonMixin

    mod = importlib.import_module(f"custom_components.finance_dashboard.api.{module}")
    base = mod._OwnershipView if module == "ownership" else mod._ReviewView
    view = base()
    view.json = _FakeJsonMixin().json
    resp = view._bad(QuestionError("storage_read_only", "finance_dashboard_merchants"))
    assert resp._status == 409 and resp._data["error"] == "storage_read_only"
    resp = view._bad(QuestionError("unknown_question"))
    assert resp._status == 400 and resp._data["error"] == "unknown_question"


@pytest.mark.asyncio
async def test_question_answer_view_answers_409_for_a_read_only_store() -> None:
    from custom_components.finance_dashboard.api.questions import (
        FinanceDashboardQuestionAnswerView,
    )
    from custom_components.finance_dashboard.manager._questions import QuestionError
    from tests.test_admin_gating import _FakeJsonMixin, _make_request

    view = FinanceDashboardQuestionAnswerView()
    view.json = _FakeJsonMixin().json
    manager = MagicMock()
    manager.async_answer_question = AsyncMock(side_effect=QuestionError("storage_read_only"))
    req = _make_request(is_admin=True)
    req.json = AsyncMock(return_value={"id": "kiosk", "category": "food"})
    req.__getitem__ = MagicMock(return_value=MagicMock(id="u1"))
    with patch(
        "custom_components.finance_dashboard.api.questions._get_manager", return_value=manager
    ):
        resp = await view.post(req)
    assert resp._status == 409 and resp._data["error"] == "storage_read_only"
