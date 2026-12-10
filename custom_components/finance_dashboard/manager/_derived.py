"""DerivedMixin -- one data-version cache for the views built over the whole ledger.

Contract detection, the refund matcher, the counted view and the movement
reasons each read every booking. Panel pages ask for them many times per
data change (the Start badge, every page of the booking list, every
keystroke of a search), so each is built once per data version and served
from the cache until an input changes.

The key (:func:`data_key`) holds every input that can change without the
ledger being derived again:

- ``_derive_version``: bumped by every re-derivation from the ledger
  (ingest, reprocess, an answer, an owner or transfer override);
- ``_contract_cat_rev``: bumped when contract categories or owners rewrite
  bookings in place (``remember_contract_categories``);
- the label and refund stores' ``revision``: bumped inside their own saves,
  so no write path can skip it;
- the ledger list's identity and length, the accounts and the transfer
  overrides, and the day (contract deadlines move with it).

The contract list additionally keys on the contract store's state instead of
a revision: an override is tried in memory before it is saved (``split``). It
also keys on the household plan and the valid owners, which decide who owns a
contract.
Every key is read in the same synchronous step as the build it belongs to: an
``await`` in between could file old data under a newer key. Demo mode bypasses
the cache. Cache only, never a bank call.
"""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Callable
from datetime import date
from typing import Any

from ..const import DOMAIN


def _revision(store: Any) -> tuple[int, int] | None:
    return None if store is None else (id(store), int(getattr(store, "revision", 0) or 0))


def data_key(host: Any) -> tuple[Any, ...]:
    """Everything a view over the whole ledger reads, as one comparable key."""
    hass_data = getattr(getattr(host, "_hass", None), "data", None)
    domain = hass_data.get(DOMAIN) if isinstance(hass_data, dict) else None
    domain = domain if isinstance(domain, dict) else {}
    txs = getattr(host, "_transactions", None)  # no "or []": a new list is a new id
    state = json.dumps(
        {
            "accounts": getattr(host, "_accounts", None) or [],
            "overrides": getattr(host, "_transfer_overrides", None) or {},
        },
        sort_keys=True,
        default=str,
    )
    return (
        getattr(host, "_derive_version", 0),
        getattr(host, "_contract_cat_rev", 0),
        id(txs),
        len(txs or ()),
        _revision(domain.get("_label_store")),
        _revision(domain.get("_refund_store")),
        hashlib.sha256(state.encode()).hexdigest(),
        date.today().isoformat(),
    )


def contract_store_digest(store: Any) -> str:
    """The user's contract decisions (fields, aliases, manual, merges, splits, assignments)."""
    structure = getattr(store, "structure", None)
    state = {
        "contracts": {sid: c.to_dict() for sid, c in store.contracts.items()},
        "aliases": store.aliases,
        "manual": getattr(store, "manual", {}),
        "merges": getattr(structure, "merges", None),
        "splits": getattr(structure, "splits", None),
        "assignments": getattr(structure, "assignments", None),
    }
    blob = json.dumps(state, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()


def plan_digest(host: Any) -> str | None:
    """The household plan: a position a contract pays decides who owns it."""
    plan = getattr(host, "budget_plan", None)
    if plan is None:
        return None
    blob = json.dumps(plan.to_dict(), sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()


class DerivedMixin:
    """``_derived`` (the cache) and the cached contract list."""

    def _data_key(self) -> tuple[Any, ...]:
        return data_key(self)

    def _derived_cache_dict(self) -> dict[str, tuple[Any, Any]]:
        cache = getattr(self, "_derived_cache", None)
        if cache is None:
            cache = {}
            self._derived_cache = cache
        return cache

    def _derived(
        self,
        name: str,
        build: Callable[[], Any],
        *,
        copier: Callable[[Any], Any] = copy.deepcopy,
    ) -> Any:
        """``build()`` once per data version; a copy of the cached value after that.

        ``copier`` keeps a caller's change out of the cache. An exception in
        ``build`` is not cached.
        """
        if getattr(self, "_demo_mode", False):
            return build()
        key = self._data_key()
        cache = self._derived_cache_dict()
        hit = cache.get(name)
        if hit is not None and hit[0] == key:
            return copier(hit[1])
        value = build()
        cache[name] = (key, copier(value))
        return value

    def movement_view(self) -> dict[int, str]:
        """``counted.movement_reasons`` of the whole ledger (``id(tx)`` -> reason), cached."""
        from ..counted import movement_reasons

        return self._derived(
            "movement",
            lambda: movement_reasons(self._transactions, self._accounts),
            copier=dict,
        )

    async def async_contracts(
        self, dismissed: list | None = None, *, persist: bool = True
    ) -> list[dict[str, Any]]:
        """Expense contracts (the contracts tab's list), built once per data version.

        A ``dismissed`` list collects the series answered "Kein Vertrag"
        (#158). ``persist=False`` never writes (the Start page): learned
        aliases stay in memory and the next persisting caller saves them.
        The caller gets its own copy.
        """
        from ..contracts import async_get_store, build_contracts, own_account_names
        from ..household_summary import counted_transactions, owner_lookup, pending_debits

        store = await async_get_store(self._hass)
        owners_of = getattr(self, "_valid_owners", None)
        valid = owners_of() if owners_of is not None else None

        def build() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
            found: list[dict[str, Any]] = []
            txns = counted_transactions(self._transactions, self._accounts)
            txns += pending_debits(self._transactions)
            contracts = build_contracts(
                txns,
                store,
                own_names=own_account_names(self._accounts),
                dismissed=found,
                owner_of=owner_lookup(self),
                valid_owners=valid,
            )
            return contracts, found

        def key() -> tuple[Any, ...]:
            return (
                self._data_key(),
                id(store),
                contract_store_digest(store),
                plan_digest(self),
                None if valid is None else tuple(sorted(valid)),
            )

        if getattr(self, "_demo_mode", False):
            contracts, found = build()
        else:
            cache = self._derived_cache_dict()
            hit = cache.get("contracts")
            if hit is not None and hit[0] == key():
                contracts, found = copy.deepcopy(hit[1])
            else:
                contracts, found = build()
                # keyed after the pass: learned aliases are part of the store state
                cache["contracts"] = (key(), copy.deepcopy((contracts, found)))
        if persist:
            await store.async_save_if_changed()
        if dismissed is not None:
            dismissed.extend(found)
        return contracts
