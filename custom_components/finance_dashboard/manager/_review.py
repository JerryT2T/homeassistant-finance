"""ReviewMixin -- the reconciliation review (Abgleich) and the year view's extras.

Cache only: the groups, the check and the report are pure functions
(:mod:`review`) over the stored bookings; the only writes are merchant and
booking rules, series decisions, a contract's category, transfer-chain
confirmations, a plan position's owner and ``suspended`` flag and the review
state kept in the merchant memory. Never a
bank call. The AI pass reuses ``async_ai_review_pass`` (consent + budget).
"""

from __future__ import annotations

import logging
import re
from datetime import date
from typing import Any

from homeassistant.util import dt as dt_util

from .. import review as rv
from ..account_identity import account_key
from ..const import CATEGORY_OTHER, OWNER_SHARED
from ..counted import (
    MOVEMENT_PAYPAL,
    counted_transactions,
    movement_reasons,
    net_counted,
    refund_flows,
)
from ..household_summary import counted_transactions as _ct  # noqa: F401  (rule re-export)
from ..labels import booking_key
from ..merchants import merchant_key
from ..ownership import (
    SOURCE_ACCOUNT,
    SOURCE_CARD,
    SOURCE_CONTRACT,
    SOURCE_MERCHANT_RULE,
    SOURCE_PLAN,
    account_kind,
    apply_owner_set,
)
from ..tx_dates import effective_day
from ._questions import (
    QuestionError,
    async_answer_contract_owner,
    forget_series_decisions,
    merchant_refs,
    require_writable,
)

_LOGGER = logging.getLogger(__name__)

_SLUG = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_MAX_GROUP_IDS = 100
_KINDS = (
    rv.KIND_SERIES, rv.KIND_MERCHANT, rv.KIND_CATEGORY, rv.KIND_CHAIN,
    rv.KIND_POSITION, rv.KIND_ACCOUNT, rv.KIND_LINK,
)
_GROUP_KINDS = (rv.KIND_SERIES, rv.KIND_MERCHANT, rv.KIND_CATEGORY)
# The answers a group can keep; any other is refused, never shown as saved.
_ANSWERS = {
    **dict.fromkeys(_GROUP_KINDS, ("owner", "category")),
    rv.KIND_ACCOUNT: ("owner",),
    rv.KIND_POSITION: ("owner", "suspended"),
    rv.KIND_CHAIN: ("confirmed",),
    rv.KIND_LINK: ("confirmed",),
}
# What already decides a series' owner, also for its next payment.
_SETTLED_SOURCES = (SOURCE_CONTRACT, SOURCE_MERCHANT_RULE, SOURCE_PLAN, SOURCE_CARD)


def _refund_allocations_of(manager: Any) -> dict[str, dict[str, float]]:
    from . import _refund_allocations

    return _refund_allocations(manager)


class ReviewMixin:
    """Review endpoints' logic and the year payload's extra inputs."""

    # -- shared inputs ---------------------------------------------------
    def _review_memory(self) -> Any | None:
        return getattr(self, "_memory", None)

    def _review_state(self) -> dict[str, Any]:
        mem = self._review_memory()
        return mem.review_state() if mem is not None else {}

    async def _contracts_list(self) -> list[dict[str, Any]]:
        """Expense series with contract fields (cache; same input as the contracts tab).

        The one memoised contract list (``DerivedMixin.async_contracts``):
        repeated year/review/home requests with unchanged data run detection once.
        Never writes: ``GET /home`` reads it.
        """
        return await self.async_contracts(persist=False)

    def _ai_merchant_suggestions(self) -> dict[str, str]:
        mem = self._review_memory()
        if mem is None:
            return {}
        return {
            k: r["category"]
            for k, r in mem.known_merchants().items()
            if r.get("source") == "ai" and r.get("category")
        }

    def _review_build(
        self, series_list: list[dict[str, Any]]
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """``(review payload, netted counted bookings)``."""
        today = dt_util.now().date()
        txs = net_counted(
            counted_transactions(self._transactions, self._accounts), _refund_allocations_of(self)
        )
        from ..household_summary import plan_persons

        payload = rv.build_review(
            raw=self._transactions,
            txs=txs,
            accounts=self._accounts,
            plan=self.budget_plan,
            clf=self._classifier(),
            persons=plan_persons(self.budget_plan, self._accounts),
            series_list=series_list,
            state=self._review_state(),
            today=today,
            ai_merchants=self._ai_merchant_suggestions(),
            persons_cfg=self.persons,
            ledger_earliest=self._ledger_earliest(),
        )
        return payload, txs

    def _refund_flows(self) -> list[tuple[dict[str, Any], dict[str, Any], float]]:
        """Which account each netted refund went to (``counted.refund_flows``)."""
        return refund_flows(
            counted_transactions(self._transactions, self._accounts), _refund_allocations_of(self)
        )

    def _review_window(self, txs: list[dict[str, Any]], today: date) -> tuple[date, date]:
        return rv.review_window(txs, self.persons, today, self._ledger_earliest())

    # -- household home hint inputs -----------------------------------------
    async def async_home_insight_inputs(self, *, is_admin: bool) -> dict[str, Any]:
        """Contracts (+ benchmark rows for admins) for the household "Wusstest du schon?".

        Cache only. The benchmark stays admin-only, as on the year view.
        """
        out: dict[str, Any] = {"contracts": [], "benchmark": []}
        try:
            out["contracts"] = await self._contracts_list()
        except Exception:  # noqa: BLE001 - the hint is optional
            _LOGGER.debug("Contracts for the home hint unavailable", exc_info=True)
        if is_admin:
            try:
                out["benchmark"] = (await self.async_get_benchmarks()).get("comparisons", [])
            except Exception:  # noqa: BLE001 - the hint is optional
                _LOGGER.debug("Benchmark for the home hint unavailable", exc_info=True)
        return out

    # -- year view inputs --------------------------------------------------
    async def async_year_inputs(self, *, is_admin: bool) -> dict[str, Any]:
        """Contracts, benchmark teaser and review state for ``GET /home?horizon=year``."""
        out: dict[str, Any] = {}
        try:
            series_list = await self._contracts_list()
        except Exception:  # noqa: BLE001 - the year must not depend on contract detection
            series_list = []
        out["contracts"] = series_list
        state = self._review_state()
        out["review"] = {"reviewed_at": state.get("reviewed_at")}
        if not is_admin:
            return out
        try:
            bench = await self.async_get_benchmarks()
            out["benchmark_teaser"] = bench.get("teaser", [])
        except Exception:  # noqa: BLE001 - a teaser is optional
            out["benchmark_teaser"] = []
        try:
            payload, txs = self._review_build(series_list)
            today = dt_util.now().date()
            # One counting rule: the year's expenses are the sum of the cycle
            # figures over the cycles the year view counts.
            from ..year_view import year_basis

            basis = year_basis(
                txs, self._classifier(), self.persons, today, self._ledger_earliest()
            )
            year_expenses = sum(basis.figs[window]["expenses"] for _m, window in basis.used)
            out["review"]["hint"] = rv.hint(payload, state, year_expenses)
        except Exception:  # noqa: BLE001 - the hint is optional, the contracts are not
            # The error only, never a figure: it says why the hint is missing.
            _LOGGER.debug("Review hint skipped", exc_info=True)
            out["review"]["hint"] = None
        return out

    # -- review ------------------------------------------------------------
    async def async_get_review(self) -> dict[str, Any]:
        payload, _txs = self._review_build(await self._contracts_list())
        return payload

    async def async_review_start(self) -> dict[str, Any]:
        """Store the before-snapshot once per review (G6 diff). Idempotent."""
        mem = self._memory_or_raise()
        state = mem.review_state()
        if not state.get("started_snapshot"):
            payload, txs = self._review_build(await self._contracts_list())
            today = dt_util.now().date()
            state["started_snapshot"] = rv.snapshot(
                txs, self._classifier(), self._review_window(txs, today), payload,
                self._refund_flows(),
            )
            state["started"] = dt_util.now().isoformat()
            await mem.async_save()
        return {"started": state["started"], "snapshot": state["started_snapshot"]}

    async def async_review_complete(self) -> dict[str, Any]:
        """Store ``reviewed_at`` and the seen groups; keep before/after for the report."""
        mem = self._memory_or_raise()
        state = mem.review_state()
        series_list = await self._contracts_list()
        payload, txs = self._review_build(series_list)
        today = dt_util.now().date()
        state["last_before"] = state.pop("started_snapshot", None) or state.get("last_before")
        state["last_after"] = rv.snapshot(
            txs, self._classifier(), self._review_window(txs, today), payload,
            self._refund_flows(),
        )
        state["reviewed_at"] = dt_util.now().isoformat()
        state["seen"] = sorted({i for s in payload["steps"] for i in s.get("group_ids", [])})
        state.pop("started", None)
        await mem.async_save()
        return {"reviewed_at": state["reviewed_at"]}

    async def async_review_confirm(  # noqa: PLR0912, PLR0913, PLR0915
        self,
        *,
        group_id: str,
        kind: str,
        owner: str | None = None,
        category: str | None = None,
        confirmed: bool | None = None,
        suspended: bool | None = None,
    ) -> dict[str, Any]:
        """Confirm a group: write the rule (-> 95 % next time) and mark it done."""
        mem = self._memory_or_raise()
        if not isinstance(group_id, str) or not group_id or len(group_id) > 160:
            raise QuestionError("invalid_id")
        gkind, _, key = group_id.partition(":")
        if kind != gkind or kind not in _KINDS or not key:
            raise QuestionError("invalid_group")
        owner = self._check_owner(owner)
        if category is not None and (
            not isinstance(category, str)
            or not _SLUG.match(category)
            or category == CATEGORY_OTHER  # no answer: as a rule it would block keywords and AI
        ):
            raise QuestionError("invalid_category")
        given = {
            name
            for name, value in (
                ("owner", owner), ("category", category),
                ("confirmed", confirmed), ("suspended", suspended),
            )
            if value is not None
        }
        if given - set(_ANSWERS[kind]):
            raise QuestionError("invalid_body", "this group takes no such answer")
        series_list = await self._contracts_list()
        today = dt_util.now().date()
        if kind in _GROUP_KINDS:
            if not given:
                raise QuestionError("invalid_body", "owner or category is required")
            txs = net_counted(
                counted_transactions(self._transactions, self._accounts),
                _refund_allocations_of(self),
            )
            groups = rv.expense_groups(
                txs, self._classifier(), self._review_window(txs, today),
                rv.series_index(series_list), self._review_state(),
            )
            group = next((g for g in groups if g["group_id"] == group_id), None)
            if group is None:
                raise QuestionError("unknown_group")
            refs = group["ledger_refs"]  # "<account_key>|<ledger_id>", what the group shows
            if kind == rv.KIND_SERIES:
                if category:
                    await self._review_set_contract_category(key, category)
                if owner:
                    full = next((s for s in series_list if str(s["id"]) == key), None)
                    members = list((full or {}).get("ledger_ids") or refs)
                    settled = self._review_owner_settled(txs, set(refs), owner)
                    await async_answer_contract_owner(
                        self, owner, series_id=key, ledger_ids=members
                    )
                    if not settled:
                        mem.learn_series_owner(key, owner, members)
            elif kind == rv.KIND_MERCHANT:
                if owner:
                    # a series shown as a group of its own keeps its own answer
                    own_groups = rv.series_index(series_list)
                    reach = set(refs) | (merchant_refs(self, key) - own_groups.keys())
                    await async_answer_contract_owner(self, owner, ledger_ids=list(reach))
                    forget_series_decisions(self, mem, reach)
                    self._review_pin_series(mem, key, owner, groups, own_groups)
                    mem.set_merchant_owner(key, owner)
                if category:
                    known = mem.known_merchants().get(key, {})
                    mem.learn_merchant(key, category, owner=known.get("owner"))
            else:
                for ref in refs:
                    if owner:
                        mem.set_booking_owner(ref, owner)
                    if category:
                        mem.learn_booking(ref, category)
        elif kind == rv.KIND_ACCOUNT:
            if owner:
                self._review_set_account_owner(key, owner)
        elif kind == rv.KIND_LINK:
            # an information group (counted by the fixed rule): it can be
            # acknowledged, never answered "no" -- nothing would change.
            if confirmed is False:
                raise QuestionError("not_changeable", "this group follows the counting rule")
        elif kind == rv.KIND_CHAIN:
            if not isinstance(confirmed, bool):
                raise QuestionError("invalid_body", "confirmed (bool) is required for a chain")
            await self.async_confirm_transfer_chain(key, confirmed)
        elif kind == rv.KIND_POSITION:
            if suspended is not None and not isinstance(suspended, bool):
                raise QuestionError("invalid_body", "suspended must be a bool")
            await self._review_set_position(key, owner, suspended)
        self._review_mark_confirmed(mem, group_id, kind, given)
        if suspended is False:  # expected again: its missing booking is open again
            mem.review_state()["confirmed"].pop(group_id, None)
        await self._after_ownership_change(mem)
        return {"group_id": group_id, "kind": kind, "owner": owner, "confidence": rv.CONFIRMED_CONFIDENCE}

    @staticmethod
    def _review_mark_confirmed(mem: Any, group_id: str, kind: str, given: set[str]) -> None:
        """Remember what was answered; see :func:`review.is_confirmed`."""
        confirmed = mem.review_state().setdefault("confirmed", {})
        now = dt_util.now().isoformat()
        if kind not in _GROUP_KINDS:
            confirmed[group_id] = now
        elif kind != rv.KIND_CATEGORY:
            old = confirmed.get(group_id)
            entry = dict(old) if isinstance(old, dict) else ({rv.ASPECT_OWNER: old} if old else {})
            confirmed[group_id] = {**entry, **dict.fromkeys(sorted(given), now)}

    def _review_owner_settled(
        self, txs: list[dict[str, Any]], refs: set[str], owner: str
    ) -> bool:
        """Whether a confirmed series owner is only what already decides it.

        Then no rule is stored: a series decision outranks the plan and the
        account, and one nobody meant would stand in the way of a later change
        there. A guess, a mixed group or another owner is an answer.
        """
        wanted = OWNER_SHARED if owner == "shared" else owner
        members = [t for t in txs if rv.ref_of(t) in refs and effective_day(t)]
        if not members:
            return False
        clf = self._classifier()
        for tx in members:
            got, _fixed, source, confidence = clf.classify_detail(tx, effective_day(tx))
            by_account = source == SOURCE_ACCOUNT and confidence == 100
            if got != wanted or not (by_account or source in _SETTLED_SOURCES):
                return False
        return True

    def _review_pin_series(
        self,
        mem: Any,
        merchant: str,
        owner: str,
        groups: list[dict[str, Any]],
        own_groups: dict[str, dict[str, Any]],
    ) -> None:
        """Store the owner the user confirmed for the merchant's recurring series.

        Confirming what was settled anyway stores no decision, so the merchant
        rule about to be set for ``owner`` would take these bookings along.
        """
        own = {s["id"]: s for r in merchant_refs(self, merchant) if (s := own_groups.get(r))}
        decisions = mem.series_decisions()
        for sid, series in own.items():
            gid = rv.group_id(rv.KIND_SERIES, str(sid))
            group = next((g for g in groups if g["group_id"] == gid), {})
            if not group.get("confirmed") or decisions.get(str(sid), {}).get("explicit"):
                continue
            current = "shared" if group["owner"] == OWNER_SHARED else group["owner"]
            if current != owner:
                mem.learn_series_owner(str(sid), current, list(series.get("ledger_ids") or ()))

    async def _review_set_contract_category(self, series_id: str, category: str) -> None:
        """The category of a recurring series, stored as its contract's (as in its sheet)."""
        from ..contracts import Contract, ContractError, async_get_store

        store = await async_get_store(self._hass)
        require_writable(store)
        contract = Contract.from_dict(series_id, store.get(series_id).to_dict())  # a copy
        try:
            contract.apply({"category": category})
        except ContractError as err:
            raise QuestionError(err.code, err.detail) from err
        store.contracts[series_id] = contract
        await store.async_save()

    async def _review_set_position(
        self, position_id: str, owner: str | None, suspended: bool | None
    ) -> None:
        """Write a plan position's owner and whether a booking is expected for it."""
        require_writable(self._plan_store)
        plan = await self._plan_store.async_load()
        pos = next((p for p in plan.positions if p.id == position_id), None)
        if pos is None:
            raise QuestionError("unknown_group")
        wanted = (
            pos.owner if owner is None else (OWNER_SHARED if owner == "shared" else owner),
            pos.suspended if suspended is None else suspended,
        )
        if wanted == (pos.owner, pos.suspended):
            return
        pos.owner, pos.suspended = wanted
        await self._plan_store.async_save(plan)

    async def async_review_link(self, *, booking: Any, action: Any) -> dict[str, Any]:
        """Undo (``reject``) or bring back (``restore``) the PayPal pair of one bank debit.

        ``booking`` is the debit's ``"<account_key>|<ledger_id>"``. Rejected, the
        debit and the PayPal line it was paired with both count.
        """
        mem = self._memory_or_raise()
        if not isinstance(booking, str) or not booking or len(booking) > 160:
            raise QuestionError("invalid_id")
        if action not in ("reject", "restore"):
            raise QuestionError("invalid_action")
        if action == "reject":
            tx = next((t for t in self._transactions if booking_key(t) == booking), None)
            if tx is None:
                raise QuestionError("unknown_booking")
            if tx.get("_status", "booked") != "booked":
                raise QuestionError("not_changeable", "a pending booking has no lasting id yet")
            reason = movement_reasons(self._transactions, self._accounts).get(id(tx))
            rejected = tx.get("_paypal_link_rejected") is True
            if not rejected and reason != MOVEMENT_PAYPAL:
                raise QuestionError("not_changeable", "the booking is no PayPal mirror")
        if mem.set_paypal_link_rejected(booking, action == "reject"):
            await self._after_ownership_change(mem)
        return {"booking": booking, "action": action}

    def _review_set_account_owner(self, key: str, owner: str) -> None:
        """Write an account's owner set from the review (same rules as Settings).

        "shared" makes it household-only; a person keeps the account's
        "also household" flag when it had one. No bank call: the caller
        re-derives the stored bookings.
        """
        persons = {str(p.get("name")): p for p in self.persons if p.get("name")}
        if owner != "shared" and owner not in persons:
            raise QuestionError("invalid_owner")
        base = list(self._entry.data.get("accounts", []) or [])
        new_accounts, found = [], False
        for acc in base:
            acc = dict(acc)
            if account_key(acc) == key:
                found = True
                had_hh = bool(acc.get("person")) and bool(acc.get("household_use"))
                household = owner != "shared" and had_hh
                acc = apply_owner_set(acc, owner, household)
                if owner != "shared":
                    acc["ha_users"] = list(persons[owner].get("ha_users") or [])
                if account_kind(acc) != "household":
                    acc.pop("card_owners", None)
            new_accounts.append(acc)
        if not found:
            raise QuestionError("unknown_group")
        self._hass.config_entries.async_update_entry(
            self._entry, data={**self._entry.data, "accounts": new_accounts}
        )
        self._accounts = new_accounts

    async def async_review_ai(self, group_ids: list[str]) -> dict[str, Any]:
        """D3: the AI pass over the merchants of these groups, then the refreshed groups."""
        if (
            not isinstance(group_ids, list)
            or len(group_ids) > _MAX_GROUP_IDS
            or not all(isinstance(g, str) and len(g) <= 160 for g in group_ids)
        ):
            raise QuestionError("invalid_body")
        series_list = await self._contracts_list()
        today = dt_util.now().date()
        txs = net_counted(
            counted_transactions(self._transactions, self._accounts), _refund_allocations_of(self)
        )
        groups = rv.expense_groups(
            txs, self._classifier(), self._review_window(txs, today),
            rv.series_index(series_list), self._review_state(),
        )
        wanted = set(group_ids)
        by_ref = {rv.ref_of(t): t for t in txs}
        merchants: list[str] = []
        for g in groups:
            if g["group_id"] not in wanted:
                continue
            if g["kind"] == rv.KIND_MERCHANT:
                merchants.append(g["key"])
            elif g["kind"] == rv.KIND_SERIES:
                tx = next((by_ref[r] for r in g["ledger_refs"] if r in by_ref), None)
                if tx is not None and merchant_key(tx):
                    merchants.append(merchant_key(tx))
        result = await self.async_ai_review_pass(list(dict.fromkeys(merchants)))
        payload, _ = self._review_build(series_list)
        result["groups"] = [
            g for s in payload["steps"] for g in s["groups"] if g["group_id"] in wanted
        ]
        return result

    async def async_get_review_report(self, viewer_person: str | None) -> dict[str, Any]:
        """G6: the six report views."""
        series_list = await self._contracts_list()
        payload, txs = self._review_build(series_list)
        from ..household_summary import plan_persons

        names = sorted(
            {str(p.get("name") or "") for p in self.persons}
            | set(plan_persons(self.budget_plan, self._accounts))
        ) or []
        return rv.build_report(
            txs=txs,
            plan=self.budget_plan,
            clf=self._classifier(),
            persons_cfg=self.persons,
            person_names=[n for n in names if n],
            today=dt_util.now().date(),
            viewer_person=viewer_person,
            contracts=series_list,
            review=payload,
            state=self._review_state(),
            ledger_earliest=self._ledger_earliest(),
            split_options=self._split_options(),
            flows=self._refund_flows(),
        )
