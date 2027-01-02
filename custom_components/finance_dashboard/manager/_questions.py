"""QuestionsMixin -- open questions and learning from the user's answers.

Derivation always runs from the ledger (``_derive_from_ledger``); an answer
changes the memory and re-derives, it never mutates the ledger.
"""

from __future__ import annotations

import copy
import logging
import re
from collections import Counter
from datetime import date
from types import SimpleNamespace
from typing import Any

from homeassistant.util import dt as dt_util

from ..account_label import account_labels
from ..const import CATEGORY_OTHER, DEFAULT_CATEGORIES, DOMAIN
from ..labels import booking_key
from ..merchants import POINT_EVERY, _counterparty, merchant_key
from ..points_target import async_award, person_of_user
from ..questions import (
    BOOKING_PREFIX,
    MAX_CONTRACT_QUESTIONS,
    WEEKLY_QUESTIONS,
    contract_questions,
)
from ..refund_matcher import QUESTION_PREFIX, refund_questions
from ..runtime import is_shut_down
from ..storage_guard import StorageReadOnlyError, check_writable
from ..transfer_detector import transfer_questions

_LOGGER = logging.getLogger(__name__)

_SLUG = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_FALLBACK_SUGGESTIONS = ("groceries", "leisure", "media")
_NOT_SUGGESTED = (CATEGORY_OTHER, "transfers")
REACH_BOOKING = "booking"
REACH_MERCHANT = "merchant"
_MAX_ID = 120
TRANSFER_PREFIX = "transfer:"
MAX_TRANSFER_QUESTIONS = 5


class QuestionError(Exception):
    """Invalid answer; ``code`` is machine-readable."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail


_UNSURE_KINDS = ("refund", "transfer")


def merge_question_queue(
    data: dict[str, Any], contracts: list[dict[str, Any]] | None, today: date
) -> dict[str, Any]:
    """The one question queue the Fragen page shows and the Start badge counts.

    ``data`` is :meth:`QuestionsMixin.get_questions` (refund and transfer cards
    first, then the merchant cards). Contract questions (#117 B, G) go after the
    refund and transfer cards (#119, #174: outside the weekly quota) and before
    the merchant ones; contract and merchant questions share the weekly quota.
    ``contracts`` are the admin contract views (``None``: none known).
    """
    left = max(0, WEEKLY_QUESTIONS - int(data.get("week_answered") or 0))
    cq, total = contract_questions(
        contracts or [], today=today, limit=min(MAX_CONTRACT_QUESTIONS, left)
    )
    rest = list(data.get("questions") or [])
    unsure = [q for q in rest if q.get("kind") in _UNSURE_KINDS]
    merchants = [q for q in rest if q.get("kind") not in _UNSURE_KINDS]
    merged = unsure + cq + merchants[: max(0, left - len(cq))]
    return {
        **data,
        "questions": merged,
        "questions_open": len(merged),
        "questions_total": int(data.get("questions_total") or 0) + total,
    }


def require_writable(store: Any) -> None:
    """``QuestionError("storage_read_only")`` before a change the store would refuse.

    Checked before anything is changed: a refused save must not leave the
    change in memory, where a re-derive would show it until the next restart.
    """
    try:
        check_writable(store)
    except StorageReadOnlyError as err:
        raise QuestionError("storage_read_only", err.api_detail()) from err


def merchant_refs(manager: Any, merchant: str) -> set[str]:
    """The booking keys of every booking of a merchant."""
    return {
        key
        for tx in manager._transactions
        if (key := booking_key(tx)) and merchant_key(tx) == merchant
    }


def forget_series_decisions(manager: Any, mem: Any, refs: set[str]) -> None:
    """A later owner answer for these bookings beats what was decided for their series.

    A series decision outranks a merchant rule, so without this the answer would
    be stored and change nothing. The caller saves and re-derives.
    """
    series_of = getattr(manager, "_contract_series", None) or {}
    mem.forget_series_owners(refs, {series_of[r] for r in refs if r in series_of})


async def async_answer_contract_owner(
    manager: Any,
    owner: str | None,
    *,
    merchant: str = "",
    series_id: str = "",
    ledger_ids: list[str] | None = None,
) -> None:
    """The owner set in a contract's sheet follows a later merchant or series answer.

    Saved here, ahead of the answer itself; the caller re-derives the bookings.
    """
    from ..contracts import answer_contract_owner, async_get_store

    contracts_of = getattr(manager, "async_contracts", None)  # a slim host has no contracts
    if contracts_of is None:
        return
    store = await async_get_store(manager._hass)
    if not any(c.owner for c in store.contracts.values()):
        return
    keys = set(ledger_ids or ())
    if merchant:
        keys |= merchant_refs(manager, merchant)
    contracts = await contracts_of(persist=False)
    if answer_contract_owner(store, contracts, keys, owner, series_id=series_id):
        await store.async_save()


class QuestionsMixin:
    """Question list + answering for FinanceDashboardManager."""

    def _week_answered(self) -> int:
        mem = getattr(self, "_memory", None)
        return mem.week_answered(dt_util.now().date()) if mem else 0

    def _suggest_categories(self, _merchant_id: str) -> list[str]:
        """Top 3: categories the user taught most often, padded with defaults."""
        mem = getattr(self, "_memory", None)
        counts = Counter(
            r.get("category") for r in (mem.known_merchants().values() if mem else [])
        )
        out = [c for c, _ in counts.most_common() if c and c not in _NOT_SUGGESTED]
        for c in (*_FALLBACK_SUGGESTIONS, *DEFAULT_CATEGORIES):
            if len(out) >= 3:  # noqa: PLR2004
                break
            if c not in out and c not in _NOT_SUGGESTED:
                out.append(c)
        return out[:3]

    def _question_kwargs(self) -> dict[str, Any]:
        return {"week_answered": self._week_answered(), "suggest": self._suggest_categories}

    def _answerer(self, user_id: str | None) -> str | None:
        """Points key of an answering HA user: their person, else ``user:<id>``."""
        if not user_id:
            return None
        return person_of_user(self.persons, user_id) or f"user:{user_id}"

    def get_questions(self, user_id: str | None = None) -> dict[str, Any]:
        """Open questions of the household cycle (cache read, admin only).

        ``answered_total`` is the viewer's own count (a point is earned per
        answerer); ``answered_household`` counts every answer. ``accounts``
        names every account the cards refer to by ``account_key``.
        """
        data = self.get_home(
            person=None, view="household", horizon="cycle", include_questions=True
        )
        from ..home import resolve_person

        mem = getattr(self, "_memory", None)
        today = dt_util.now().date()
        accounts = getattr(self, "_accounts", None) or []
        viewer = SimpleNamespace(id=user_id) if user_id else None
        refunds = self.get_refund_questions()
        transfers = self.get_transfer_questions()
        return {
            # Unsure matches come first: one answer settles a whole bill (#119) or transfer (#174).
            "questions": [*refunds, *transfers, *data.get("questions", [])],
            "questions_open": data.get("questions_open", 0) + len(refunds) + len(transfers),
            "questions_total": data.get("questions_total", 0) + len(refunds) + len(transfers),
            # Built per request, outside the cached cards: whose account it is
            # depends on who is looking.
            "accounts": account_labels(
                accounts, self.persons, resolve_person(viewer, accounts, self.persons)
            ),
            "answered_total": mem.answered_of(self._answerer(user_id)) if mem else 0,
            "answered_household": mem.answered if mem else 0,
            "week_answered": mem.week_answered(today) if mem else 0,
            "points": mem.points if mem else 0,
            "points_every": POINT_EVERY,
        }

    def get_question_queue(
        self, user_id: str | None = None, contracts: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        """:meth:`get_questions` plus the contract questions: the whole queue.

        Cache read. ``questions_open`` is the number the Start badge and the
        weekly digest show, so they agree with the Fragen page.
        """
        return merge_question_queue(self.get_questions(user_id), contracts, dt_util.now().date())

    def get_question_history(self) -> dict[str, Any]:
        """Past categorisations (merchant memory, cache read, admin only)."""
        mem = getattr(self, "_memory", None)
        if mem is None:
            return {"items": [], "total": 0, "by_user": 0, "by_ai": 0, "bookings": 0}
        return mem.history()

    # --- opt-in AI categorisation (background, derive/import paths only) ----
    def schedule_ai_categorization(self) -> None:
        """Start the AI pass in the background; never blocks, never raises.

        Called after a derive that follows a reprocess or an import -- never
        from a GET or a page view.  One pass at a time.
        """
        if getattr(self, "_demo_mode", False) or getattr(self, "_memory", None) is None:
            return
        if is_shut_down(self):
            return
        running = getattr(self, "_ai_task", None)
        if running is not None and not running.done():
            return
        coro = self._async_ai_categorize()
        try:
            # Owned by the config entry: HA cancels the pass on unload or
            # reload, so an old manager never keeps calling the AI provider.
            self._ai_task = self._entry.async_create_background_task(
                self._hass, coro, "finance_dashboard_ai_categorize"
            )
        except Exception:  # noqa: BLE001 - AI is optional, never break a derive
            coro.close()
            _LOGGER.debug("AI categorisation could not be scheduled", exc_info=True)

    async def _async_ai_categorize(self) -> int:
        """Categorise leftover merchants via AI; returns how many were learned."""
        try:
            return await self._ai_pass()
        except Exception:  # noqa: BLE001
            _LOGGER.warning("AI categorisation pass failed", exc_info=True)
            return 0

    async def _ai_pass(self) -> int:
        from .. import ai_provider as ai
        from ..ai_consent import async_granted
        from ..contracts import is_own_name, own_account_names
        from ..counted import counted_transactions
        from ..own_accounts import household_name_tokens

        mem = self._memory
        if not getattr(mem, "writable", True):
            return 0  # the answers could not be saved: spend no AI call on them
        if not await async_granted(self._hass, "categorize"):
            return 0
        cfg = await ai.async_load_config(self._hass)
        creds = getattr(self, "_credential_manager", None)
        services = self._hass.services
        if not ai.provider_usable(
            cfg,
            has_key=bool(ai.read_key(cfg, creds)),
            has_ai_task=services.has_service("ai_task", "generate_data"),
            has_conversation=ai.conversation_agent_safe(self._hass, cfg["ha_agent"]),
        ):
            return 0
        tried: set[str] = self.__dict__.setdefault("_ai_tried", set())
        refused: set[str] = self.__dict__.setdefault("_ai_refused", set())
        candidates = ai.select_candidates(
            # What does not count (a PayPal debit, a transfer) is worth no AI call.
            counted_transactions(self._transactions, getattr(self, "_accounts", None) or []),
            key_of=merchant_key,
            counterparty_of=_counterparty,
            own_names=own_account_names(self._accounts),
            is_own=is_own_name,
            # Cached merchants stay candidates: a cached answer is learned below
            # without a call, so a result whose memory save got lost is not stranded.
            skip=tried,
            has_rule=lambda k: bool((mem.known_merchants().get(k) or {}).get("category")),
        )
        known = [
            *DEFAULT_CATEGORIES,
            *(self._categorizer.get_rules() if getattr(self, "_categorizer", None) else {}),
            *(r.get("category") for r in mem.known_merchants().values()),
        ]
        categories = list(dict.fromkeys(c for c in known if c and c not in ai.NEVER_AI))
        # Never a person's name in the payload (security rule 6).
        names = household_name_tokens(getattr(self, "persons", None), self._accounts)
        learned = refusals = 0
        for cand in candidates:
            # Read again for every merchant: a pass runs for minutes and a
            # revoked consent must stop it. `break` keeps what was learned.
            if not await async_granted(self._hass, "categorize"):
                break
            today = dt_util.now().date()
            current = await ai.async_load_config(self._hass)
            if cand["id"] not in current["cache"] and ai.usage_view(current, today)["remaining"] <= 0:
                continue  # monthly cap reached - only cached answers are still free
            tried.add(cand["id"])
            try:
                category, tendency = await ai.async_categorize_full(
                    self._hass,
                    credentials=creds,
                    merchant_id=cand["id"],
                    merchant=cand["merchant"],
                    remittance=cand["remittance"],
                    categories=categories,
                    today=today,
                    names=names,
                )
            except ai.AiError:
                # It stays tried, or one text the provider's filter refuses
                # would head every pass and keep the rest from being asked.
                refused.add(cand["id"])
                refusals += 1
                if refusals >= ai.MAX_REFUSALS:
                    break
                continue
            if cand["id"] not in current["cache"]:  # a cached answer proves nothing
                refusals = 0
            if (
                category
                and category not in ai.NEVER_AI
                and mem.learn_ai_merchant(cand["id"], category)
            ):
                learned += 1
            if tendency and mem.learn_tendency(cand["id"], tendency):
                learned += 1  # saved and re-derived below like a category
        if learned:
            await mem.async_save()
            self._derive_from_ledger(self._transfer_overrides)
            refresh = getattr(self, "_async_refresh_contract_categories", None)
            if refresh is not None:
                await refresh()
            await self._push_coordinator()
        return learned

    def forget_ai_refusals(self) -> None:
        """Ask the merchants the provider refused again (its model, key or agent changed)."""
        refused: set[str] = self.__dict__.get("_ai_refused") or set()
        self.__dict__.setdefault("_ai_tried", set()).difference_update(refused)
        refused.clear()

    def _coordinator(self) -> Any:
        data = self._hass.data.get(DOMAIN, {})
        entry = data.get("entry")
        return data.get(f"{entry.entry_id}_coordinator") if entry else None

    async def _push_coordinator(self) -> None:
        """Re-read the cache into the sensors now (never a bank call)."""
        try:
            coordinator = self._coordinator()
            if coordinator is not None:
                await coordinator.async_refresh()
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Coordinator push failed", exc_info=True)

    async def _request_push(self) -> None:
        """Like :meth:`_push_coordinator`, but a burst of corrections is one re-read.

        The coordinator's own debouncer: the first call runs at once, the
        next ones together once its cooldown is over.
        """
        try:
            coordinator = self._coordinator()
            if coordinator is not None:
                await coordinator.async_request_refresh()
        except Exception:  # the correction itself is saved
            _LOGGER.debug("Coordinator push after a correction failed", exc_info=True)

    def _valid_owners(self) -> set[str]:
        owners = {"shared"}
        owners |= {str(p.get("name")) for p in self.persons if p.get("name")}
        owners |= {str(a.get("person")) for a in self._accounts if a.get("person")}
        return owners

    async def async_answer_question(
        self,
        *,
        question_id: str,
        category: str,
        reach: str,
        owner: str | None = None,
        user_id: str | None = None,
        choice: str | None = None,
        expenses: list[str] | None = None,
        bookings: list[str] | None = None,
    ) -> dict[str, Any]:
        """Apply an answer; returns counters. Raises :class:`QuestionError`.

        ``bookings``: for ``reach="booking"`` the card's ``booking_refs``, the
        only bookings that answer may change. A ``booking:<ref>`` question is
        about that booking alone, whatever ``bookings`` says.
        """
        mem = getattr(self, "_memory", None)
        if mem is None or getattr(self, "_demo_mode", False):
            raise QuestionError("unavailable")
        if isinstance(question_id, str) and question_id.startswith(QUESTION_PREFIX):
            return await self._answer_refund(mem, question_id, choice, expenses, user_id)
        if isinstance(question_id, str) and question_id.startswith(TRANSFER_PREFIX):
            return await self._answer_transfer(mem, question_id, choice, user_id)
        single = isinstance(question_id, str) and question_id.startswith(BOOKING_PREFIX)
        limit = _MAX_ID * 2 if single else _MAX_ID  # account key + the bank's own booking id
        if not isinstance(question_id, str) or not question_id or len(question_id) > limit:
            raise QuestionError("invalid_id")
        if not isinstance(category, str) or not _SLUG.match(category) or category == CATEGORY_OTHER:
            raise QuestionError("invalid_category")
        if reach not in (REACH_BOOKING, REACH_MERCHANT) or (single and reach != REACH_BOOKING):
            raise QuestionError("invalid_reach")
        if owner not in (None, "") and (not isinstance(owner, str) or owner not in self._valid_owners()):
            raise QuestionError("invalid_owner")
        require_writable(mem)

        if reach == REACH_MERCHANT:
            # Like a one-off answer: an owner the card did not send keeps an
            # earlier owner correction ("für alle von X merken"); "" clears it.
            if owner is not None:
                await async_answer_contract_owner(self, owner or None, merchant=question_id)
                forget_series_decisions(self, mem, merchant_refs(self, question_id))
            else:
                owner = (mem.known_merchants().get(question_id) or {}).get("owner")
            mem.learn_merchant(question_id, category, owner or None)
        else:
            if single:
                bookings = [question_id[len(BOOKING_PREFIX) :]]
            if (
                not isinstance(bookings, list)
                or not bookings
                or not all(isinstance(ref, str) for ref in bookings)
            ):
                raise QuestionError("invalid_bookings")
            # only what the card showed: the merchant's older bookings stay as they
            # are, one answered elsewhere meanwhile is skipped
            asked = set(bookings)
            refs = [
                ref
                for tx in self._transactions
                if (ref := mem.booking_ref(tx)) in asked
                and tx.get("category") == CATEGORY_OTHER
                and not tx.get("_transfer_chain_id")
                and (single or merchant_key(tx) == question_id)
            ]
            if not refs:
                raise QuestionError("unknown_question")
            for ref in refs:
                mem.learn_booking(ref, category, owner)

        return await self._finish_answer(mem, user_id, derive=True)

    def get_refund_questions(self) -> list[dict[str, Any]]:
        """Question cards for the unsure refund matches (#119); cache only."""
        analysis = getattr(self, "get_refund_analysis", None)  # a host without refunds asks none
        if getattr(self, "_demo_mode", False) or analysis is None:
            return []
        result = analysis()
        labels = self._hass.data.get(DOMAIN, {}).get("_label_store")
        return refund_questions(
            self._transactions,
            result["proposals"],
            result["allocations"],
            labels.bookings if labels else None,
        )

    def _transfer_questions_key(self) -> tuple[Any, ...]:
        """Everything the transfer pair search reads (#60): the one data-version key.

        ``_derived.data_key`` covers a re-derive, a contract category that
        moved bookings afterwards (``_contract_cat_rev``, bumped by
        ``remember_contract_categories``: the search scores ``transfers``),
        the accounts and the overrides (an answer is stored before the
        re-derive).
        """
        from ._derived import data_key

        return data_key(self)

    def get_transfer_questions(self) -> list[dict[str, Any]]:
        """Question cards for pairs that match on amount and date only (#174); cache only.

        The pair search runs once per data version, not on every GET (#60).
        """
        if getattr(self, "_demo_mode", False):
            return []
        key = self._transfer_questions_key()
        cached = getattr(self, "_transfer_questions_cache", None)
        if cached is not None and cached[0] == key:
            return copy.deepcopy(cached[1])
        cards = self._build_transfer_questions()
        self._transfer_questions_cache = (key, copy.deepcopy(cards))
        return cards

    def _build_transfer_questions(self) -> list[dict[str, Any]]:
        from ..tx_dates import effective_date_str

        def row(tx: dict[str, Any]) -> dict[str, Any]:
            amount = float((tx.get("transactionAmount") or {}).get("amount", 0) or 0)
            return {
                "date": effective_date_str(tx),
                "amount": amount,
                "account": str(tx.get("_account_name") or ""),
                "account_key": str(tx.get("_account_key") or ""),
                "party": _counterparty(tx),
                # a credit may name only its creditor: that one is no sender
                "party_role": "payee" if amount < 0 else "payer" if tx.get("debtorName") else "",
                "description": str(tx.get("remittanceInformationUnstructured") or "")[:120],
            }

        cards = transfer_questions(
            self._transactions, self._accounts, getattr(self, "_transfer_overrides", None)
        )
        # Newest first and few at a time: an imported history must not flood the list.
        cards.sort(key=lambda card: effective_date_str(card["out"]), reverse=True)
        return [
            {
                "kind": "transfer",
                "id": f"{TRANSFER_PREFIX}{card['id']}",
                "merchant": _counterparty(card["out"]) or _counterparty(card["in"]),
                "out": row(card["out"]),
                "in": row(card["in"]),
            }
            for card in cards[:MAX_TRANSFER_QUESTIONS]
        ]

    async def _answer_transfer(
        self, mem: Any, question_id: str, choice: str | None, user_id: str | None
    ) -> dict[str, Any]:
        """``confirm`` links the pair for good, ``no`` keeps both bookings counted."""
        if choice not in ("confirm", "no"):
            raise QuestionError("invalid_choice")
        if question_id not in {q["id"] for q in self.get_transfer_questions()}:
            raise QuestionError("unknown_question")
        await self.async_confirm_transfer_chain(
            question_id[len(TRANSFER_PREFIX) :], choice == "confirm"
        )
        return await self._finish_answer(mem, user_id, derive=True)

    async def _answer_refund(
        self,
        mem: Any,
        question_id: str,
        choice: str | None,
        expenses: list[str] | None,
        user_id: str | None,
    ) -> dict[str, Any]:
        """``confirm`` the proposal, ``no`` (pays nothing back) or ``other`` expenses."""
        from ..labels import async_get_label_store
        from ..refund_store import RefundError, async_get_refund_store

        if len(question_id) > _MAX_ID * 2:
            raise QuestionError("invalid_id")
        await async_get_label_store(self._hass)
        store = await async_get_refund_store(self._hass)
        refund_id = question_id[len(QUESTION_PREFIX):]
        card = next((q for q in self.get_refund_questions() if q["id"] == question_id), None)
        if card is None:
            raise QuestionError("unknown_question")
        if choice == "confirm":
            picked = [p["id"] for p in card["proposed"]]
        elif choice == "no":
            picked = []
        elif choice == "other":
            allowed = {o["id"] for o in card["others"]} | {p["id"] for p in card["proposed"]}
            if not isinstance(expenses, list) or not expenses or not set(expenses) <= allowed:
                raise QuestionError("invalid_expenses")
            picked = expenses
        else:
            raise QuestionError("invalid_choice")
        try:
            store.set(refund_id, picked)
        except RefundError as err:
            raise QuestionError(err.code, err.detail) from err
        await store.async_save()
        return await self._finish_answer(mem, user_id, derive=False)

    async def async_count_contract_answer(self, user_id: str | None = None) -> dict[str, Any]:
        """A contract question was answered (#117 B, G): it counts towards
        the week and the points like a merchant answer. Raises :class:`QuestionError`."""
        mem = getattr(self, "_memory", None)
        if mem is None or getattr(self, "_demo_mode", False):
            raise QuestionError("unavailable")
        return await self._finish_answer(mem, user_id, derive=False)

    async def _finish_answer(self, mem: Any, user_id: str | None, *, derive: bool) -> dict[str, Any]:
        today = dt_util.now().date()
        who = self._answerer(user_id)
        point = False
        if getattr(mem, "writable", True):
            point = mem.record_answer(today, who)
            await mem.async_save()
        # else: the counters live in the unreadable memory and are not counted;
        # a refund, transfer or contract answer is in its own store and stays.
        if derive:
            self._derive_from_ledger(self._transfer_overrides)
            refresh = getattr(self, "_async_refresh_contract_categories", None)
            if refresh is not None:
                await refresh()
        if point:
            from ..setup_wizard import async_load_state

            state = await async_load_state(self._hass)
            await async_award(
                self._hass,
                target=state.get("points_target", ""),
                user_id=user_id,
                person=person_of_user(self.persons, user_id),
                answered=mem.answered_of(who),
            )
        await self._request_push()
        return {
            "answered_total": mem.answered_of(who),
            "answered_household": mem.answered,
            "week_answered": mem.week_answered(today),
            "point_awarded": point,
        }
