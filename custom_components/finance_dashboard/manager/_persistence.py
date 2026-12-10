"""PersistenceMixin — storage read/write for FinanceDashboardManager.

Handles:
- Persisting transactions, balances, rate-limit state, and stats to
  HA's encrypted .storage/ directory.
- Loading per-account transfer-chain overrides.
- Surfacing Repair issues for corrupt storage files (R8).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    pass

from ..transfer_detector import is_stable_chain_id, renamed_decisions

_LOGGER = logging.getLogger(__name__)


LID_RENAMES_META = "lid_renames"
LEDGER_BACKUPS_META = "ledger_backups"
LEDGER_BACKUPS_KEEP = 3
RAW_ARCHIVE_ISSUE = "raw_archive"


def _merge_pending_renames(
    pending: dict[str, dict[str, str]], fresh: dict[str, dict[str, str]]
) -> None:
    """Add ``fresh`` to the still-pending renames, collapsing chains.

    a->b pending and b->c fresh must end as a->c plus b->c: a store that has
    not followed a->b yet cannot land on b, the rebuilt ledger no longer has it.
    """
    for akey, ids in fresh.items():
        queued = pending.setdefault(akey, {})
        for old_id, mid in list(queued.items()):
            if mid in ids:
                queued[old_id] = ids[mid]
        queued.update(ids)


def _rename_keys(mapping: dict[str, Any], renames: dict[str, str]) -> bool:
    """Move the entries of ``mapping`` to their new keys; True when one moved."""
    moved = [k for k in mapping if k in renames]
    for key in moved:
        mapping[renames[key]] = mapping.pop(key)
    return bool(moved)


def _rename_settlements(contracts: dict[str, Any], renames: dict[str, str]) -> bool:
    """Hand-assigned settlements of ``contracts`` follow their bookings; True when one moved."""
    changed = False
    for contract in contracts.values():
        keys = contract.settlements or []
        moved = list(dict.fromkeys(renames.get(key, key) for key in keys))
        if moved != keys:
            contract.settlements = moved
            changed = True
    return changed


def _dropped_bank_rows(old_accounts: dict[str, Any], new_accounts: dict[str, Any]) -> int:
    """Booked bank rows of the old ledger whose id the rebuilt one lacks.

    Reversals the archive proves and bookings re-identified by the new
    processing; reported in the rebuild stats so a loss is visible.
    """
    dropped = 0
    for key, old in old_accounts.items():
        rebuilt = (new_accounts.get(key) or {}).get("transactions") or []
        kept = {t.get("_ledger_id") for t in rebuilt}
        dropped += sum(
            1
            for t in old.get("transactions") or []
            if t.get("_status") == "booked" and t.get("_ledger_id") not in kept
        )
    return dropped


def _backup_version(key: str) -> str:
    """The ``<old>`` processing version a rebuild backup key was taken at."""
    from ..const import STORAGE_KEY_LEDGER_BACKUP

    if not key.startswith(STORAGE_KEY_LEDGER_BACKUP):
        return ""
    return key[len(STORAGE_KEY_LEDGER_BACKUP) :].split("_", 1)[0]


def _rotate_backup_keys(
    keys: list[str], new_key: str, current_version: int
) -> tuple[list[str], list[str]]:
    """Split the recorded backups into ``(kept, stale)`` after adding ``new_key``.

    The newest ``LEDGER_BACKUPS_KEEP`` are kept, plus the newest backup taken
    across a version change (``<old>`` differs from ``current_version``): that
    is the only copy of the ledger from before the processing changed, and
    repeated forced rebuilds ("Aktualisieren") at the current version must
    not push it out.
    """
    keys = [k for k in keys if k != new_key] + [new_key]
    kept = keys[-LEDGER_BACKUPS_KEEP:]
    upgrade = next((k for k in reversed(keys) if _backup_version(k) != str(current_version)), None)
    if upgrade is not None and upgrade not in kept:
        kept = [upgrade, *kept]
    return kept, [k for k in keys if k not in kept]


class PersistenceMixin:
    """Mixin that adds persistence methods to FinanceDashboardManager."""

    async def _persist_transactions(self) -> None:
        """Write the ledger (encrypted) with refresh stamps and budget state.

        Only the ledger layer is stored: transactions and balance series.
        Categories, account tags and transfer enrichment are derived on load
        and never persisted.  Demo data is never written.
        """
        if self._demo_mode or not self._ledger_writable:
            return
        meta = self._ledger.meta
        meta["balances"] = self._balances
        meta["last_refresh"] = self._last_refresh.isoformat() if self._last_refresh else None
        meta["last_refresh_stats"] = self._last_refresh_stats
        meta["account_count"] = len(self._accounts)
        meta["bank_budget"] = self._budget.to_dict()
        meta["consent_errors"] = dict(self._consent_errors)
        try:
            await self._async_finish_write(self._ledger.async_save())
        except Exception:
            _LOGGER.exception("Ledger write failed — data stays in memory only")

    async def _async_finish_write(self, write: Coroutine[Any, Any, Any]) -> None:
        """Await a store write that runs to its end even when the caller is cancelled.

        A cancelled save would leave its executor job behind, whose older
        content could reach the disk after ``async_shutdown``'s final save.
        """
        writes = getattr(self, "_writes", None)
        if writes is None:
            writes = self._writes = set()
        task = asyncio.create_task(write)
        writes.add(task)
        task.add_done_callback(writes.discard)
        await asyncio.shield(task)

    async def async_reprocess(self, *, force: bool = False) -> dict:
        """Rebuild the ledger from the raw archive and log the run (no bank call)."""
        import time

        from ..const import PROCESSING_VERSION
        from ..freshness import make_entry

        t0 = time.monotonic()
        result = await self._reprocess_core(force=force)
        if result.get("outcome") != "current":
            self._log_run(
                make_entry(
                    "reprocess" if force else "processing_upgrade",
                    at=self._utc_iso(),
                    total=int(result.get("transactions") or 0),
                    processing_version=PROCESSING_VERSION,
                    outcome=str(result.get("outcome")),
                    duration_ms=int((time.monotonic() - t0) * 1000),
                )
            )
        return result

    async def _reprocess_core(self, *, force: bool = False) -> dict:
        """Rebuild the ledger from the raw archive when processing changed.

        Runs when the ledger's ``processing_version`` differs from
        ``PROCESSING_VERSION`` (or on ``force``).  No bank call.  The previous
        ledger is saved to ``…_ledger_backup_v<old>_<UTC stamp>`` first (the
        last three are kept, plus the newest one taken across a version
        change, so repeated "Aktualisieren" never removes the pre-upgrade
        copy) and history the archive does not cover is carried over.  An
        unreadable archive month is skipped and raises a repair; the rebuild
        then takes no booking of the old ledger for gone.  Only an archive
        without any readable snapshot aborts it.
        """
        from datetime import UTC, datetime

        from ..account_identity import account_key
        from ..const import (
            LEDGER_STORAGE_MINOR_VERSION,
            LEDGER_STORAGE_VERSION,
            PROCESSING_VERSION,
            STORAGE_KEY_LEDGER_BACKUP,
        )
        from ..reprocess import merge_uncovered, replay

        meta = self._ledger.meta
        old_version = int(meta.get("processing_version") or 0)
        if not force and old_version == PROCESSING_VERSION:
            return {"outcome": "current", "version": PROCESSING_VERSION}
        if self._raw is None or not self._ledger_writable:
            return {"outcome": "unavailable"}

        snapshots, unreadable, missing = await self._raw.async_read_all()
        if unreadable:
            _LOGGER.error("Raw archive unreadable: %s", ", ".join(unreadable))
            self._raise_raw_archive_issue(unreadable)
            if not snapshots:
                return {"outcome": "error", "reason": "raw_unreadable"}
        else:
            self._clear_storage_corrupt_issue(RAW_ARCHIVE_ISSUE)
        # index names are ``YYYY_MM`` or ``YYYY_MM_recovered``
        lost_months = {m[:7].replace("_", "-") for m in (*unreadable, *missing)}

        if not snapshots:
            meta["processing_version"] = PROCESSING_VERSION
            await self._ledger.async_save()
            return {"outcome": "empty", "version": PROCESSING_VERSION}

        stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S%f")
        backup_key = f"{STORAGE_KEY_LEDGER_BACKUP}{old_version}_{stamp}"
        backup = self._credential_manager.encrypted_store(
            backup_key,
            LEDGER_STORAGE_VERSION,
            LEDGER_STORAGE_MINOR_VERSION,
        )
        await backup.async_save(self._ledger.data)
        await self._async_rotate_ledger_backups(backup_key)

        uid_to_key = {a["id"]: account_key(a) for a in self._accounts if a.get("id")}
        accounts, coverage, stats = replay(snapshots, uid_to_key)
        old_accounts = self._ledger.data.get("accounts", {})
        renames: dict[str, dict[str, str]] = {}
        stats["unreadable_months"] = len(unreadable)
        stats["carried"] = merge_uncovered(
            old_accounts, accounts, coverage, renames, lost_months
        )
        stats["dropped"] = _dropped_bank_rows(old_accounts, accounts)
        stats["renamed"] = sum(len(ids) for ids in renames.values())

        self._ledger.data["accounts"] = accounts
        rename_covers = getattr(self._ledger, "rename_covers", None)
        if rename_covers is not None:
            rename_covers(renames)
        # imported history the rebuilt bank rows now cover: the bank wins (#121)
        reconcile = getattr(self._ledger, "reconcile_imports", None)
        if reconcile is not None:
            stats["imports_covered"] = reconcile()
        meta["processing_version"] = PROCESSING_VERSION
        log = list(meta.get("reprocessed") or [])
        log.append(
            {
                "at": datetime.now(UTC).isoformat(),
                "from": old_version,
                "to": PROCESSING_VERSION,
                **stats,
            }
        )
        meta["reprocessed"] = log[-20:]
        # Re-identified bookings: what the user attached to the old id follows
        # it.  Saved with the ledger first, so a crash before the stores have
        # followed is retried at the next start (_async_migrate_ledger_ids).
        pending: dict[str, dict[str, str]] = meta.get(LID_RENAMES_META) or {}
        _merge_pending_renames(pending, renames)
        if pending:
            meta[LID_RENAMES_META] = pending
        await self._ledger.async_save()
        if pending:
            await self._async_follow_renames(pending)
        _LOGGER.info(
            "Ledger rebuilt from %d raw snapshots (v%d → v%d, %d windows, %d carried over)",
            stats["snapshots"],
            old_version,
            PROCESSING_VERSION,
            stats["windows"],
            stats["carried"],
        )
        total = sum(len(a.get("transactions") or []) for a in accounts.values())
        return {"outcome": "rebuilt", "version": PROCESSING_VERSION, "transactions": total, **stats}

    async def _async_rotate_ledger_backups(self, backup_key: str) -> None:
        """Record a new rebuild backup and delete the stale ones.

        Keeps the newest few plus the newest pre-upgrade backup
        (:func:`_rotate_backup_keys`).
        """
        from ..const import (
            LEDGER_STORAGE_MINOR_VERSION,
            LEDGER_STORAGE_VERSION,
            PROCESSING_VERSION,
        )

        meta = self._ledger.meta
        kept, stale = _rotate_backup_keys(
            list(meta.get(LEDGER_BACKUPS_META) or []), backup_key, PROCESSING_VERSION
        )
        meta[LEDGER_BACKUPS_META] = kept
        for key in stale:
            try:
                await self._credential_manager.encrypted_store(
                    key, LEDGER_STORAGE_VERSION, LEDGER_STORAGE_MINOR_VERSION
                ).async_remove()
            except Exception:
                _LOGGER.debug("Old ledger backup not removed", exc_info=True)

    @staticmethod
    def _utc_iso() -> str:
        from datetime import UTC, datetime

        return datetime.now(UTC).isoformat()

    def _log_run(self, entry: dict) -> None:
        """Append to the import log in the ledger meta (saved with the next ledger write)."""
        from ..freshness import append_log

        if self._demo_mode:
            return
        append_log(self._ledger.meta, entry)

    async def async_reprocess_and_derive(self) -> dict:
        """User-triggered "Aktualisieren": forced replay + full re-derivation.

        Never touches the bank or the fetch budget.  Serialised with live
        refreshes through ``_refresh_lock``.  The caller pushes the coordinator.
        In demo mode nothing is rebuilt or derived: the ledger holds the real
        bookings, and deriving them would put them into the demo view (and
        match them against the demo accounts).
        """
        async with self._refresh_lock:
            # checked under the lock: demo may have been switched on meanwhile
            if getattr(self, "_demo_mode", False) is True:
                return {"outcome": "demo", "transaction_count": len(self._transactions)}
            result = await self.async_reprocess(force=True)
            overrides = await self._async_load_transfer_overrides()
            derived = self._derive_from_ledger(overrides)
            await self._async_refresh_contract_categories()
            try:
                from ..counted import counted_transactions
                from ..recurring import detect_recurring

                self._recurring_patterns = detect_recurring(
                    counted_transactions(derived, self._accounts)
                )
            except Exception:
                _LOGGER.exception("Recurring detection failed — skipping")
            await self._persist_transactions()  # also saves the log entry
        self.schedule_ai_categorization()
        return {**result, "transaction_count": len(derived)}

    # -- imported booking history (#121) ----------------------------------

    def history_accounts(self) -> list[dict]:
        """Accounts a history file can be imported into (key, name, IBAN tail)."""
        from ..account_identity import account_key
        from ..iban_mask import mask_iban

        out = []
        for a in self._accounts:
            out.append(
                {
                    "key": account_key(a),
                    "name": a.get("custom_name") or a.get("name", ""),
                    "iban_masked": mask_iban(a.get("iban")),
                }
            )
        return out

    def history_ledger_transactions(self, key: str) -> list[dict]:
        return self._ledger.transactions(key)

    def history_import_allowed(self) -> bool:
        return not self._demo_mode and self._ledger_writable

    async def _after_ledger_edit(self) -> None:
        overrides = await self._async_load_transfer_overrides()
        derived = self._derive_from_ledger(overrides)
        await self._async_refresh_contract_categories()
        try:
            from ..counted import counted_transactions
            from ..recurring import detect_recurring

            self._recurring_patterns = detect_recurring(
                counted_transactions(derived, self._accounts)
            )
        except Exception:
            _LOGGER.exception("Recurring detection failed - skipping")
        await self._persist_transactions()

    async def async_commit_history_import(
        self, key: str, batch_id: str, txs: list[dict], info: dict
    ) -> int:
        """Store an import batch in the ledger and re-derive.  No bank call.

        The ledger reconciles right away: a row a bank row already covers is
        dropped now, not counted twice until the next fetch runs ``ingest``.
        The preview applies the same rule, so this is a safety net; the bank
        rows the preview's duplicates used up (``info["covers"]``) take no
        part in it, or they would swallow a row the preview let in.  Returns
        how many rows the batch keeps.
        """
        async with self._refresh_lock:
            added = self._ledger.add_import_batch(key, batch_id, txs, info)
            self._ledger.reconcile_imports(key)
            kept = next(
                (int(b.get("count") or 0) for b in self._ledger.import_batches()
                 if b.get("id") == batch_id),
                added,
            )
            await self._after_ledger_edit()
        return kept

    async def async_undo_history_import(self, batch_id: str) -> int:
        async with self._refresh_lock:
            removed = self._ledger.remove_import_batch(batch_id)
            await self._after_ledger_edit()
        return removed

    def history_batches(self) -> list[dict]:
        return self._ledger.import_batches()

    def get_freshness(self, *, admin: bool) -> dict:
        """Freshness payload (cache read only, no bank call)."""
        from datetime import date

        from homeassistant.util import dt as dt_util

        from ..account_identity import account_key
        from ..const import PROCESSING_VERSION
        from ..freshness import (
            LOG_KEY,
            build_freshness,
            daily_refresh_info,
            derivation_check,
            monthly_validity,
            undated_accounts,
        )
        from ..home import daily_refresh_schedule

        meta = self._ledger.meta
        log = list(meta.get(LOG_KEY) or [])
        as_of = self._last_refresh.isoformat() if self._last_refresh else self._utc_iso()
        validity: list = []
        check: dict = {}
        quality: list = []
        if admin:
            names = {
                account_key(a): a.get("custom_name") or a.get("name", "") for a in self._accounts
            }
            accounts = self._ledger.data.get("accounts", {})
            validity = monthly_validity(accounts, names, today=date.today())
            ledger_txs = [t for a in accounts.values() for t in a.get("transactions") or []]
            check = derivation_check(ledger_txs, self._transactions)
            quality = undated_accounts(accounts, names)
        return build_freshness(
            as_of=as_of,
            log=log,
            processing_version=int(meta.get("processing_version") or PROCESSING_VERSION),
            validity=validity,
            check=check,
            admin=admin,
            data_quality=quality,
            daily_refresh=daily_refresh_info(
                daily_refresh_schedule(getattr(getattr(self, "_entry", None), "options", None)),
                dt_util.now(),
            ),
            last_bank_success=max(
                (b["last_success"] for b in self.get_bank_status() if b.get("last_success")),
                default=None,
            ),
        )

    async def _async_load_transfer_overrides(
        self,
    ) -> dict[str, bool]:
        """Load user overrides for transfer chains from storage."""
        data = await self._transfer_override_store.async_load()
        if data and isinstance(data, dict):
            # Chain ids used to be random per derive, so an old id points at
            # nothing any more and no decision can be recovered from it.
            kept = {k: v for k, v in data.items() if is_stable_chain_id(k)}
            if len(kept) != len(data):
                _LOGGER.info("Dropped %d stale transfer decisions", len(data) - len(kept))
                await self._transfer_override_store.async_save(kept)
            self._transfer_overrides = kept
            return kept
        return {}

    async def _async_migrate_ledger_ids(self) -> None:
        """New identity for rows with only a transaction date, and whatever points at them.

        The renames stay in the ledger's meta until every store has followed, so
        a failure or a crash halfway is picked up at the next start.
        """
        migrate = getattr(self._ledger, "migrate_fingerprint_ids", None)
        if migrate is None or not self._ledger_writable:
            return
        fresh = migrate()
        meta = self._ledger.meta
        pending: dict[str, dict[str, str]] = meta.get(LID_RENAMES_META) or {}
        for akey, ids in fresh.items():
            pending.setdefault(akey, {}).update(ids)
        if not pending:
            return
        if fresh:
            meta[LID_RENAMES_META] = pending
            await self._ledger.async_save()
        await self._async_follow_renames(pending)

    async def _async_follow_renames(self, pending: dict[str, dict[str, str]]) -> None:
        """Move the booking references, then drop the pending renames from the meta."""
        from ..storage_guard import StorageReadOnlyError

        try:
            await self._async_rename_booking_refs(pending)
        except StorageReadOnlyError as err:
            # A store could not be read: its references stay under the old
            # ids until it can, so the renames are kept for that start.
            _LOGGER.info(
                "Booking references not migrated, %s is read-only; retrying at next start",
                err.storage_key,
            )
            return
        except Exception:  # noqa: BLE001 - retried at the next start, must not stop this one
            _LOGGER.warning(
                "Booking references not migrated, retrying at next start", exc_info=True
            )
            return
        self._ledger.meta.pop(LID_RENAMES_META, None)
        await self._ledger.async_save()

    async def _async_scope_booking_answers(self) -> None:
        """Re-key one-off answers from a bare ledger id to account + id, once.

        Needs the loaded ledger to know which accounts hold an id; without
        one (nothing stored, or a ledger that could not be read) the answers
        keep their old keys, still found by their bare id, until a start that
        has the ledger.
        """
        memory = getattr(self, "_memory", None)
        if (
            memory is None
            or memory.bookings_scoped
            or not memory.writable
            or not self._ledger_writable
        ):
            return
        holders: dict[str, list[str]] = {}
        for akey in self._ledger.account_keys():
            for tx in self._ledger.transactions(akey):
                lid = tx.get("_ledger_id")
                if lid:
                    holders.setdefault(str(lid), []).append(akey)
        if not holders:
            return
        memory.scope_bookings(holders)
        try:
            await memory.async_save()
        except Exception:  # noqa: BLE001 - kept in memory, repeated at the next start
            _LOGGER.warning("One-off answers not re-keyed on disk", exc_info=True)

    async def _async_split_processor_rules(self) -> None:
        """Rules learned for a payment processor go to the merchants behind it, once.

        Like :meth:`_async_scope_booking_answers` it waits for a start that has
        the ledger.
        """
        memory = getattr(self, "_memory", None)
        if (
            memory is None
            or memory.processors_split
            or not memory.writable
            or not self._ledger_writable
        ):
            return
        rows = [
            (f"{akey}|{tx['_ledger_id']}", tx)
            for akey in self._ledger.account_keys()
            for tx in self._ledger.transactions(akey)
            if tx.get("_ledger_id")
        ]
        if not rows:
            return
        memory.split_processor_rules(rows)
        try:
            await memory.async_save()
        except Exception:  # noqa: BLE001 - kept in memory, repeated at the next start
            _LOGGER.warning("Processor rules not split on disk", exc_info=True)

    async def _async_rename_booking_refs(self, renames: dict[str, dict[str, str]]) -> None:
        """One-off answers, series members, labels, manual refunds, assignments,
        hand-assigned settlements and transfer decisions follow a new ledger id.

        Raises :class:`StorageReadOnlyError` when the merchant memory, the
        contracts or the contract overrides could not be read: such a store
        runs on an empty state then, so finding nothing to move proves nothing,
        and the caller must keep the renames for a later start.  The other
        stores still follow (moving a key is idempotent).
        """
        from ..contracts import async_get_store
        from ..labels import async_get_label_store
        from ..refund_store import async_get_refund_store
        from ..storage_guard import check_writable

        by_key = {
            f"{akey}|{old}": f"{akey}|{new}"
            for akey, ids in renames.items()
            for old, new in ids.items()
        }
        memory = getattr(self, "_memory", None)
        memory_read_only = memory is not None and not getattr(memory, "writable", True)
        if memory is not None and not memory_read_only:
            moved = memory.rename_bookings(by_key)
            moved = memory.rename_series_members(by_key) or moved
            if moved:
                await memory.async_save()
        labels = await async_get_label_store(self._hass)
        if _rename_keys(labels.bookings, by_key):
            await labels.async_save()
        refunds = await async_get_refund_store(self._hass)
        changed = _rename_keys(refunds.manual, by_key)
        for key, expenses in refunds.manual.items():
            moved = [by_key.get(e, e) for e in expenses]
            changed = changed or moved != expenses
            refunds.manual[key] = moved
        if changed:
            await refunds.async_save()
        contracts = await async_get_store(self._hass)
        contracts_read_only = not getattr(contracts, "writable", True)
        if not contracts_read_only:  # a save while read-only would wipe its memory state
            if _rename_settlements(getattr(contracts, "contracts", None) or {}, by_key):
                await contracts.async_save()
        structure = contracts.structure
        structure_read_only = not getattr(structure, "writable", True)
        if not structure_read_only and _rename_keys(structure.assignments, by_key):
            await structure.async_save()
        await self._async_move_transfer_decisions(by_key)
        if memory_read_only:
            check_writable(memory)
        if structure_read_only:  # its assignments follow at a start that can read the file
            check_writable(structure)
        if contracts_read_only:
            check_writable(contracts)

    async def _async_move_transfer_decisions(self, by_key: dict[str, str]) -> None:
        """A chain's id hashes its bookings' ids: a decision moves to the new id.

        Read from the file: at startup this runs before the decisions are in
        memory.  A load error propagates, so the caller keeps the renames.
        """
        decided = await self._async_load_transfer_overrides()
        rows = {key: self._ledger.transactions(key) for key in self._ledger.account_keys()}
        renamed = renamed_decisions(rows, decided, by_key)
        if not renamed:
            return
        answers = {new_id: decided.pop(old_id) for old_id, new_id in renamed.items()}
        for new_id, answer in answers.items():
            decided.setdefault(new_id, answer)  # asked and answered again meanwhile: that one wins
        await self._transfer_override_store.async_save(decided)

    def _clear_storage_corrupt_issue(self, storage_key: str) -> None:
        """Drop the repair of a store that loads fine again (a persistent issue
        would keep claiming that Finance refuses every change)."""
        try:
            from homeassistant.helpers import issue_registry as ir

            from ..const import DOMAIN

            ir.async_delete_issue(self._hass, DOMAIN, f"storage_corrupt_{storage_key}")
        except Exception:
            _LOGGER.debug("Could not clear storage_corrupt repair issue", exc_info=True)

    def _raise_raw_archive_issue(self, months: list[str]) -> None:
        """The repair naming the raw-archive files that cannot be read."""
        from ..const import STORAGE_KEY_RAW_PREFIX

        self._raise_storage_corrupt_issue(
            RAW_ARCHIVE_ISSUE,
            "StorageDecryptError",
            translation_key="raw_archive_unreadable",
            placeholders={"files": ", ".join(f"`{STORAGE_KEY_RAW_PREFIX}{m}`" for m in months)},
        )

    def _raise_storage_corrupt_issue(
        self,
        storage_key: str,
        error_class: str,
        *,
        translation_key: str = "storage_corrupt",
        placeholders: dict[str, str] | None = None,
        persistent: bool = True,
    ) -> None:
        """Raise a Repair issue for a corrupt .storage/ file (R8).

        ``translation_key="storage_read_only"`` is the wording for a store that
        keeps its unreadable file and refuses saves (budget plan, merchant memory).
        ``placeholders`` replaces the default ones; ``persistent=False`` is for
        a state that every start finds out anew.

        Only the storage key name and Python exception class are included
        in the repair issue — never raw exception text or stack traces.

        ``is_persistent=True`` by default — a corrupt cache file requires manual
        intervention (the user must delete the corrupt file or re-configure)
        and must remain visible across HA restarts.
        """
        try:
            from homeassistant.helpers import issue_registry as ir

            from ..const import DOMAIN

            ir.async_create_issue(
                self._hass,
                DOMAIN,
                f"storage_corrupt_{storage_key}",
                is_fixable=False,
                is_persistent=persistent,
                severity=ir.IssueSeverity.WARNING,
                translation_key=translation_key,
                translation_placeholders=placeholders
                or {"storage_key": storage_key, "error_class": error_class},
            )
        except Exception:
            _LOGGER.debug("Could not create storage_corrupt repair issue", exc_info=True)
