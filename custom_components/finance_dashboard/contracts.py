"""Contracts, reserves and pot coverage (Phase 4d).

A *series* (``recurring.detect_series``) is what the bank shows: payments that
repeat. A *contract* is what the user knows about it: start, minimum term,
renewal and notice period. Contract fields are persisted per series id and
user-editable; everything else (next notice deadline, special-termination
right, monthly reserve) is derived on every read.

Notice deadline model
---------------------
``term_end`` = the last day of the term: the day before ``start`` +
``min_term_months`` (a term from 1 January 2025 over 24 months ends on
31 December 2026), rolled forward by ``renewal_months`` until it lies ahead.
With reference ``end_of_month`` the contract can only end at the last day of
the month containing ``term_end``. ``deadline`` = the last day on which the
notice still leaves the whole notice period before the effective end. If that
deadline has passed, the next renewal period is taken, so the result is always
the next *actionable* deadline.

SECURITY: contracts hold payee names and amounts. They live only in HA's
``.storage/`` and must never be committed. The notice event carries no amount.
"""

from __future__ import annotations

import calendar
import logging
import re
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .account_identity import account_key
from .const import DOMAIN, STORAGE_VERSION
from .labels import LabelError, booking_key, clean_ids
from .own_accounts import is_own_name, own_account_names  # noqa: F401 - re-exported
from .ownership import SOURCE_AI
from .tx_dates import effective_date_str
from .contract_kind import CATEGORY_DEFAULTS as KIND_CATEGORY_DEFAULTS
from .contract_kind import (
    KIND_CONTRACT,
    KIND_IRREGULAR,
    KIND_REGULAR,
    KIND_SUBSCRIPTION,
    KINDS,
    NO_NOTICE_KINDS,
    SUBSCRIPTION_DEFAULTS,
    kind_defaults,
)
from .recurring import (
    ANSWER_NEW_PRICE,
    ANSWER_ONE_OFF,
    INTERVALS,
    IRREGULAR_INTERVALS,
    PLAN_MODE_FIXED,
    PLAN_MODE_LAST,
    PLAN_MODE_MEDIAN,
    PLAN_MODES,
    SERIES_DATE_TOLERANCE_DAYS,
    SPLIT_MODES,
    STATUS_ACTIVE,
    STATUS_ENDED,
    add_months,
    add_period,
    detect_series,
    is_catch_up,
    overdue_status,
)
from .series_confidence import REASON_OWN_NAME, own_name_contract
from .settlement import MAX_MANUAL as MAX_MANUAL_SETTLEMENTS
from .settlement import TRAIT_USAGE_BASED
from .settlement import expected as expected_settlement
from .storage_guard import StorageReadOnlyError, clear_read_only_issue, raise_read_only_issue

_LOGGER = logging.getLogger(__name__)

STORAGE_KEY_CONTRACTS = f"{DOMAIN}_contracts"
EVENT_NOTICE_DUE = f"{DOMAIN}_notice_due"
NOTICE_EVENT_WINDOW_DAYS = 30
_STORE_KEY = "_contract_store"
_DEMO_STORE_KEY = "_contract_store_demo"

NOTICE_UNITS = ("days", "weeks", "months")
REF_END_OF_TERM = "end_of_term"
REF_END_OF_MONTH = "end_of_month"
NOTICE_REFERENCES = (REF_END_OF_TERM, REF_END_OF_MONTH)

# Legacy per-category table; the kind (#111) decides the defaults now.
CATEGORY_DEFAULTS: dict[str, tuple[int, int, int, str]] = {
    **KIND_CATEGORY_DEFAULTS,
    "media": SUBSCRIPTION_DEFAULTS,
}
_FALLBACK_DEFAULTS = SUBSCRIPTION_DEFAULTS


# Fields a bad stored value of must never cost the contract terms (QA #113, Codex #116).
_ADD_ONS = ("labels", "settlements", "usage_based", "cancelled_to", "price_answer")

REVIEW_CONTRACT = "contract"
REVIEW_NOT_CONTRACT = "not_contract"
REVIEW_ANSWERS = (REVIEW_CONTRACT, REVIEW_NOT_CONTRACT)

SOURCE_DETECTED = "detected"
SOURCE_MANUAL = "manual"
MAX_NAME = 80
MANUAL_EARLIEST = date(2000, 1, 1)
MANUAL_AHEAD_DAYS = 366
_SLUG_RE = re.compile(r"[^a-z0-9]+")


class ContractError(Exception):
    """Invalid contract input (``code`` is machine-readable)."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail


def category_defaults(category: str) -> dict[str, Any]:
    term, renewal, notice, unit = CATEGORY_DEFAULTS.get(category, _FALLBACK_DEFAULTS)
    return {
        "min_term_months": term,
        "renewal_months": renewal,
        "notice_value": notice,
        "notice_unit": unit,
        "notice_reference": REF_END_OF_TERM,
    }


@dataclass
class Contract:
    """User-owned contract fields; ``None`` means "use the prefilled default"."""

    series_id: str
    start: str | None = None
    min_term_months: int | None = None
    renewal_months: int | None = None
    notice_value: int | None = None
    notice_unit: str | None = None
    notice_reference: str | None = None
    owner: str | None = None
    category: str | None = None
    plan_position_id: str | None = None
    special_termination: bool | None = None  # None = derive from the pattern
    plan_mode: str | None = None
    plan_fixed_amount: float | None = None
    review: str | None = None  # the user's answer to a candidate (#130)
    kind: str | None = None  # None = follow the detector's suggestion (#111)
    labels: list[str] | None = None  # passed on to every booking of the series (#113)
    usage_based: bool | None = None  # None = follow the detected trait (#116)
    settlements: list[str] | None = None  # booking keys assigned by hand as settlements
    display_name: str | None = None  # the user's name for it (#117 A)
    interval: str | None = None  # None = the detected rhythm (#117 A)
    price_reviewed: str | None = None  # date of the price step the user answered (#117 G)
    price_answer: str | None = None  # what he answered: ANSWER_NEW_PRICE / ANSWER_ONE_OFF
    cancelled_to: str | None = None  # "gekündigt zum": the contract's last day (#157)

    _FIELDS = (
        "start",
        "min_term_months",
        "renewal_months",
        "notice_value",
        "notice_unit",
        "notice_reference",
        "owner",
        "category",
        "plan_position_id",
        "special_termination",
        "plan_mode",
        "plan_fixed_amount",
        "review",
        "kind",
        "labels",
        "usage_based",
        "settlements",
        "display_name",
        "interval",
        "price_reviewed",
        "price_answer",
        "cancelled_to",
    )

    def to_dict(self) -> dict[str, Any]:
        out = {f: getattr(self, f) for f in self._FIELDS}
        out["labels"] = list(self.labels) if self.labels else None
        out["settlements"] = list(self.settlements) if self.settlements else None
        return out

    def is_empty(self) -> bool:
        """True when no field holds a user answer (e.g. a "Kein Vertrag" taken back)."""
        return all(getattr(self, f) is None for f in self._FIELDS)

    def apply(self, data: dict[str, Any]) -> None:
        """Validate and apply a partial update. Raises ``ContractError``."""
        unknown = set(data) - set(self._FIELDS)
        if unknown:
            raise ContractError("unknown_field", "Unknown contract field")
        new = self.to_dict()
        new.update(data)
        _validate(new)
        for f in self._FIELDS:
            setattr(self, f, new[f])

    @classmethod
    def from_dict(cls, sid: str, data: dict[str, Any]) -> Contract:
        c = cls(series_id=sid)
        fields = {k: v for k, v in data.items() if k in cls._FIELDS}
        try:
            c.apply(fields)
        except ContractError:
            try:  # add-ons: never lose the contract terms over them
                c.apply(
                    {k: v for k, v in fields.items() if k not in _ADD_ONS}
                )
            except ContractError:
                _LOGGER.warning("Skipping unreadable contract fields")
        return c


def _int_in(value: Any, lo: int, hi: int, name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float) or value != int(value):
        raise ContractError("invalid_" + name, f"{name} must be a whole number")
    if not lo <= int(value) <= hi:
        raise ContractError("invalid_" + name, f"{name} out of range")
    return int(value)


def _validate(d: dict[str, Any]) -> None:
    if d["start"] is not None:
        try:
            date.fromisoformat(str(d["start"]))
        except ValueError as err:
            raise ContractError("invalid_start", "start must be YYYY-MM-DD") from err
        d["start"] = str(d["start"])
    d["min_term_months"] = _int_in(d["min_term_months"], 0, 240, "min_term_months")
    d["renewal_months"] = _int_in(d["renewal_months"], 1, 240, "renewal_months")
    d["notice_value"] = _int_in(d["notice_value"], 0, 3650, "notice_value")
    if d["notice_unit"] is not None and d["notice_unit"] not in NOTICE_UNITS:
        raise ContractError("invalid_notice_unit", "Unknown notice unit")
    if d["notice_reference"] is not None and d["notice_reference"] not in NOTICE_REFERENCES:
        raise ContractError("invalid_notice_reference", "Unknown notice reference")
    for name in ("owner", "category", "plan_position_id", "display_name"):
        v = d[name]
        if v is not None:
            # a position id is its name plus its owner, so longer than either
            if not isinstance(v, str) or len(v) > (200 if name == "plan_position_id" else 80):
                raise ContractError("invalid_" + name, f"{name} must be a short string")
            d[name] = v.strip() or None
    if d["special_termination"] is not None and not isinstance(d["special_termination"], bool):
        raise ContractError("invalid_special_termination", "Must be a boolean or null")
    if d["plan_mode"] is not None and d["plan_mode"] not in PLAN_MODES:
        raise ContractError("invalid_plan_mode", "Unknown plan mode")
    fixed = d["plan_fixed_amount"]
    if fixed is not None:
        if isinstance(fixed, bool) or not isinstance(fixed, int | float) or fixed != fixed:
            raise ContractError("invalid_plan_fixed_amount", "Must be a number")
        if not 0 <= fixed <= 1_000_000:
            raise ContractError("invalid_plan_fixed_amount", "Out of range")
        d["plan_fixed_amount"] = round(float(fixed), 2)
    if d["review"] is not None and d["review"] not in REVIEW_ANSWERS:
        raise ContractError("invalid_review", "Unknown review answer")
    if d["kind"] is not None and d["kind"] not in KINDS:
        raise ContractError("invalid_kind", "Unknown contract kind")
    try:
        d["labels"] = clean_ids(d["labels"]) or None
    except LabelError as err:
        raise ContractError(err.code, err.detail) from err
    if d["usage_based"] is not None and not isinstance(d["usage_based"], bool):
        raise ContractError("invalid_usage_based", "Must be a boolean or null")
    keys = d["settlements"]
    if keys is not None:
        if (
            not isinstance(keys, list)
            or len(keys) > MAX_MANUAL_SETTLEMENTS
            or any(not isinstance(k, str) or not 0 < len(k) <= 200 for k in keys)
        ):
            raise ContractError("invalid_settlements", "Must be a list of booking keys")
        d["settlements"] = list(dict.fromkeys(keys)) or None
    if d["interval"] is not None and d["interval"] not in INTERVALS:
        raise ContractError("invalid_interval", "Unknown interval")
    if d["price_reviewed"] is not None:
        try:
            date.fromisoformat(str(d["price_reviewed"]))
        except ValueError as err:
            raise ContractError("invalid_price_reviewed", "Must be YYYY-MM-DD") from err
        d["price_reviewed"] = str(d["price_reviewed"])
    if d["price_answer"] is not None and d["price_answer"] not in PRICE_ANSWERS:
        raise ContractError("invalid_price_answer", "Unknown price answer")
    if d["cancelled_to"] is not None:
        try:
            date.fromisoformat(str(d["cancelled_to"]))
        except ValueError as err:
            raise ContractError("invalid_cancelled_to", "Must be YYYY-MM-DD") from err
        d["cancelled_to"] = str(d["cancelled_to"])
    if d["plan_mode"] == PLAN_MODE_FIXED and d["plan_fixed_amount"] is None:
        raise ContractError("invalid_plan_fixed_amount", "Fixed mode needs an amount")


ANSWER_COINCIDENCE = "coincidence"
PRICE_ANSWERS = (ANSWER_NEW_PRICE, ANSWER_ONE_OFF)
# plan modes earlier versions stored with a price answer, freezing the plan
_ANSWERED_MODES = (PLAN_MODE_LAST, PLAN_MODE_MEDIAN)


def answer_fields(qtype: str, answer: str, item: dict[str, Any]) -> dict[str, Any]:
    """Contract fields a question answer writes (#117 B, G) - the same ones
    the contract sheet writes, so both paths stay one model.

    ``contract``: a kind confirms the candidate (the suggested kind is kept
    as ``null`` so a better suggestion still applies), ``coincidence`` is
    "Kein Vertrag". ``price``: the answer is stored with the date of the step
    and read by the automatic plan amount (a new price counts from that
    payment on, a one-off payment is left out); the plan mode stays automatic,
    so later price steps still count. ``last`` / ``median``, which such an
    answer used to store, go back to automatic.
    """
    if qtype == "contract":
        if answer == ANSWER_COINCIDENCE:
            return {"review": REVIEW_NOT_CONTRACT}
        if answer not in KINDS:
            raise ContractError("invalid_answer", "Unknown answer")
        return {
            "review": REVIEW_CONTRACT,
            "kind": None if answer == item.get("kind_suggested") else answer,
        }
    if qtype == "price":
        pc = item.get("price_change") or {}
        if answer not in (ANSWER_NEW_PRICE, ANSWER_ONE_OFF) or not pc.get("date"):
            raise ContractError("invalid_answer", "Unknown answer")
        stored = (item.get("contract") or {}).get("stored") or {}
        if stored.get("plan_mode") == PLAN_MODE_FIXED:  # the user's fixed amount stays
            return {"price_reviewed": pc["date"]}
        fields = {"price_reviewed": pc["date"], "price_answer": answer}
        if stored.get("plan_mode") in _ANSWERED_MODES:
            fields["plan_mode"] = None
        return fields
    raise ContractError("invalid_answer", "Unknown question type")


class ContractStore:
    """Persists contract fields and the already-notified deadlines.

    A file that could not be read is kept (``storage_guard``): the store runs
    empty and read-only, user edits are refused before anything changes, and
    the background paths (learned aliases, notified markers) keep their state
    in memory without saving.
    """

    def __init__(self, hass: HomeAssistant) -> None:
        self._store = Store(hass, STORAGE_VERSION, STORAGE_KEY_CONTRACTS)
        self.contracts: dict[str, Contract] = {}
        self.notified: set[str] = set()
        # canonical payee name -> series id; keeps ids stable across spellings
        self.aliases: dict[str, str] = {}
        # contracts added by hand (#117 D): id -> {name, interval, created}
        self.manual: dict[str, dict[str, str]] = {}
        self.structure = ContractStructure(hass)  # merges / splits / assignments, own store
        self._aliases_changed = False
        self._loaded = False
        # False after a load error: the file is kept, saves are refused.
        self.writable = True
        self.load_error: str | None = None

    async def async_load(self) -> None:
        try:
            raw = await self._store.async_load()
        except Exception as exc:
            _LOGGER.exception("Contract load failed - starting empty, the file is kept unwritten")
            self.writable = False
            self.load_error = type(exc).__name__
            raw = None
        if isinstance(raw, dict):
            for sid, item in (raw.get("contracts") or {}).items():
                if isinstance(item, dict):
                    self.contracts[str(sid)] = Contract.from_dict(str(sid), item)
            self.notified = {str(n) for n in raw.get("notified") or []}
            self.aliases = {
                str(k): str(v) for k, v in (raw.get("aliases") or {}).items() if k and v
            }
            for mid, rec in (raw.get("manual") or {}).items():
                if isinstance(rec, dict) and rec.get("name"):
                    self.manual[str(mid)] = {
                        "name": str(rec["name"])[:MAX_NAME],
                        "interval": rec.get("interval") if rec.get("interval") in INTERVALS else "yearly",
                        "created": str(rec.get("created") or ""),
                    }
        await self.structure.async_load()
        self._loaded = True

    def check_writable(self) -> None:
        """Raise :class:`StorageReadOnlyError` before an edit that could not be saved."""
        if not getattr(self, "writable", True):
            raise StorageReadOnlyError(STORAGE_KEY_CONTRACTS)

    async def async_save(self) -> None:
        """Persist the store; refused while the stored file could not be read.

        Callers check :meth:`check_writable` before editing; a refused save
        still drops the user's fields and manual contracts it would have
        written (back to the empty state the failed load left). Learned
        aliases and notified markers stay in memory: they are relearned, and
        a marker kept in memory stops an event from firing twice.
        """
        if not getattr(self, "writable", True):
            self.contracts, self.manual = {}, {}
            raise StorageReadOnlyError(STORAGE_KEY_CONTRACTS)
        await self._store.async_save(
            {
                "contracts": {sid: c.to_dict() for sid, c in self.contracts.items()},
                "notified": sorted(self.notified),
                "aliases": dict(sorted(self.aliases.items())),
                "manual": dict(sorted(self.manual.items())),
            }
        )
        self._aliases_changed = False

    def learn_alias(self, key: str, sid: str) -> None:
        """Remember which series id a payee name maps to (names only, no amounts)."""
        if key and self.aliases.get(key) != sid:
            self.aliases[key] = sid
            self._aliases_changed = True

    async def async_save_if_changed(self) -> None:
        """Persist aliases learned during a detection pass.

        A background save: while the file could not be read it is skipped
        (the aliases stay in memory and are learned again), never raised --
        a page load must not write the empty state over the user's file.
        """
        if self._aliases_changed and getattr(self, "writable", True):
            await self.async_save()

    def get(self, sid: str) -> Contract:
        return self.contracts.get(sid) or Contract(series_id=sid)

    def add_manual(
        self, data: dict[str, Any], today: date, owners: set[str] | None = None
    ) -> str:
        """Create a contract without booking evidence (#117 D); returns its id.

        The amount, kind, category, owner and start go into the contract
        fields the sheet edits (amount = fixed plan amount), so a manual
        contract is edited like any other. ``owners`` are the valid owners
        (persons + ``shared``); ``None`` skips that check. Without a start the
        next due date stays open. Raises ``ContractError``.
        """
        if not isinstance(data, dict):
            raise ContractError("invalid_body", "Body must be a JSON object")
        name = data.get("name")
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > MAX_NAME:
            raise ContractError("invalid_name", "name must be 1-80 characters")
        name = " ".join(name.split())
        if any(rec["name"].casefold() == name.casefold() for rec in self.manual.values()):
            raise ContractError("manual_duplicate", "A manual contract with this name exists")
        interval = data.get("interval") or "yearly"
        if interval not in INTERVALS:
            raise ContractError("invalid_interval", "Unknown interval")
        amount = data.get("amount")
        if isinstance(amount, bool) or not isinstance(amount, int | float) or not 0 < amount <= 1_000_000:
            raise ContractError("invalid_amount", "amount must be a positive number")
        owner = data.get("owner") or "shared"
        if owners is not None and owner not in owners:
            raise ContractError("invalid_owner", "owner must be a person or shared")
        start = data.get("start") or None
        if start is not None:
            try:
                day = date.fromisoformat(str(start))
            except ValueError as err:
                raise ContractError("invalid_start", "start must be YYYY-MM-DD") from err
            if not MANUAL_EARLIEST <= day <= today + timedelta(days=MANUAL_AHEAD_DAYS):
                raise ContractError("invalid_start", "start must lie between 2000 and a year ahead")
        contract = Contract(series_id="")
        contract.apply(
            {
                "kind": data.get("kind") or KIND_CONTRACT,
                "category": data.get("category") or "other",
                "owner": owner,
                "start": start,
                "labels": data.get("labels") or None,
                "plan_mode": PLAN_MODE_FIXED,
                "plan_fixed_amount": amount,
                "review": REVIEW_CONTRACT,
            }
        )
        base = "m_" + (_SLUG_RE.sub("_", name.lower()).strip("_")[:30] or "contract")
        mid, n = base, 1
        while mid in self.manual or mid in self.contracts:
            n += 1
            mid = f"{base}_{n}"
        contract.series_id = mid
        self.manual[mid] = {"name": name, "interval": interval, "created": today.isoformat()}
        self.contracts[mid] = contract
        return mid

    def remove_manual(self, mid: str) -> bool:
        """Delete a manual contract with its fields; False for a detected one."""
        if mid not in self.manual:
            return False
        del self.manual[mid]
        self.contracts.pop(mid, None)
        structure = getattr(self, "structure", None)
        if structure:  # its bookings go back to their payees
            for key in [k for k, v in structure.assignments.items() if v == mid]:
                del structure.assignments[key]
        return True

    def overrides(self) -> dict[str, dict[str, Any]]:
        return {
            sid: {
                "plan_mode": c.plan_mode,
                "plan_fixed_amount": c.plan_fixed_amount,
                "settlements": list(c.settlements or ()),
                "interval": c.interval,
                "price_reviewed": c.price_reviewed,
                "price_answer": c.price_answer,
            }
            for sid, c in self.contracts.items()
            if c.plan_mode or c.settlements or c.interval or c.price_answer
        }


STORAGE_KEY_OVERRIDES = f"{DOMAIN}_contract_overrides"
MAX_MERGES = 200
MAX_ASSIGNMENTS = 1000


class ContractStructure:
    """The user's merges, splits and booking assignments (#117 E, F).

    A store of its own (decision d-overrides), never the ledger. It holds
    series ids, payee keys and booking keys - no names, no amounts.
    """

    def __init__(self, hass: HomeAssistant | None, store: Any | None = None) -> None:
        self._store = store if store is not None else Store(hass, STORAGE_VERSION, STORAGE_KEY_OVERRIDES)
        self.merges: dict[str, list[str]] = {}  # target id -> merged ids
        self.splits: dict[str, str] = {}  # payee key -> split mode
        self.assignments: dict[str, str] = {}  # booking key -> series id
        # False after a load error: the file is kept, saves are refused.
        self.writable = True
        self.load_error: str | None = None

    async def async_load(self) -> None:
        try:
            raw = await self._store.async_load()
        except Exception as exc:
            _LOGGER.exception(
                "Contract overrides load failed - starting empty, the file is kept unwritten"
            )
            self.writable = False
            self.load_error = type(exc).__name__
            raw = None
        if not isinstance(raw, dict):
            return
        self.merges = {
            str(t): [str(s) for s in srcs if s]
            for t, srcs in (raw.get("merges") or {}).items()
            if isinstance(srcs, list)
        }
        self.splits = {
            str(k): str(v) for k, v in (raw.get("splits") or {}).items() if v in SPLIT_MODES
        }
        self.assignments = {str(k): str(v) for k, v in (raw.get("assignments") or {}).items() if k and v}

    def check_writable(self) -> None:
        """Raise :class:`StorageReadOnlyError` before an edit that could not be saved."""
        if not getattr(self, "writable", True):
            raise StorageReadOnlyError(STORAGE_KEY_OVERRIDES)

    async def async_save(self) -> None:
        """Persist; refused (and the in-memory edits dropped) while read-only."""
        if not getattr(self, "writable", True):
            self.merges, self.splits, self.assignments = {}, {}, {}
            raise StorageReadOnlyError(STORAGE_KEY_OVERRIDES)
        await self._store.async_save(
            {"merges": self.merges, "splits": self.splits, "assignments": self.assignments}
        )

    def final_target(self, sid: str) -> str:
        """The series ``sid`` ends up in: itself, or the target it was merged into."""
        return next((t for t, srcs in self.merges.items() if sid in srcs), sid)

    def merge(self, target: str, source: str) -> None:
        """Merge ``source`` into ``target``; the map stays flat: every source
        has exactly one final target, which is never a source itself."""
        if not target or not source:
            raise ContractError("invalid_merge", "Pick two different series")
        target = self.final_target(target)  # B is already in C: A -> B means A -> C
        if target == source:  # merging a series into its own source is a cycle
            raise ContractError("invalid_merge", "Pick two different series")
        if source in self.merges:  # a target merged on: its own sources come along
            for s in self.merges.pop(source):
                if s != target and s not in self.merges.setdefault(target, []):
                    self.merges[target].append(s)
        for t, srcs in list(self.merges.items()):
            if source in srcs and t != target:
                srcs.remove(source)
                if not srcs:
                    del self.merges[t]
        if sum(len(v) for v in self.merges.values()) >= MAX_MERGES:
            raise ContractError("too_many", "Too many merges")
        srcs = self.merges.setdefault(target, [])
        if source not in srcs:
            srcs.append(source)

    def unmerge(self, target: str, source: str) -> bool:
        srcs = self.merges.get(target) or []
        if source not in srcs:
            return False
        srcs.remove(source)
        if not srcs:
            del self.merges[target]
        return True

    def split(self, payee: str, mode: str) -> None:
        if mode not in SPLIT_MODES:
            raise ContractError("invalid_split", "Split by reference or amount")
        if not payee:
            raise ContractError("invalid_split", "Unknown payee")
        self.splits[payee] = mode

    def unsplit(self, payee: str) -> bool:
        return self.splits.pop(payee, None) is not None

    def assign(self, key: str, sid: str) -> None:
        if not key or not sid or len(key) > 200:
            raise ContractError("invalid_assignment", "Booking key and series id required")
        if key not in self.assignments and len(self.assignments) >= MAX_ASSIGNMENTS:
            raise ContractError("too_many", "Too many assignments")
        self.assignments[key] = sid

    def unassign(self, key: str) -> bool:
        return self.assignments.pop(key, None) is not None


def merge_mismatch(target: dict[str, Any], source: dict[str, Any]) -> str | None:
    """Why two contract views cannot be merged (error code), else None: a
    merge needs one direction and one rhythm, or the sum means nothing."""
    if target.get("direction", "out") != source.get("direction", "out"):
        return "merge_sign_mismatch"
    if target.get("interval") != source.get("interval"):
        return "merge_interval_mismatch"
    return None


class _MemoryOnlyStore:
    """A Store stand-in that never reads or writes a file (demo session)."""

    async def async_load(self) -> None:
        return None

    async def async_save(self, _data: Any) -> None:
        return None


def _demo_active(domain_data: dict) -> bool:
    entry = domain_data.get("entry")
    manager = domain_data.get(getattr(entry, "entry_id", None)) if entry is not None else None
    return getattr(manager, "demo_mode", False) is True


async def async_get_store(hass: HomeAssistant) -> ContractStore:
    """Lazily created, loaded store shared by the API and the daily hook.

    In demo mode this is a separate store that lives in memory only: demo
    payees must not be learned as aliases of the real store, and an edit made
    in the demo must not land on a real contract. It is dropped when the demo
    ends, so the next demo starts clean.
    """
    domain_data = hass.data.setdefault(DOMAIN, {})
    if _demo_active(domain_data):
        demo = domain_data.get(_DEMO_STORE_KEY)
        if demo is None:
            demo = ContractStore(hass)
            demo._store = _MemoryOnlyStore()
            demo.structure = ContractStructure(None, store=_MemoryOnlyStore())
            demo._loaded = True
            domain_data[_DEMO_STORE_KEY] = demo
        return demo
    domain_data.pop(_DEMO_STORE_KEY, None)
    store = domain_data.get(_STORE_KEY)
    if store is None:
        store = ContractStore(hass)
        domain_data[_STORE_KEY] = store
        await store.async_load()
        _report_load(hass, STORAGE_KEY_CONTRACTS, store)
        _report_load(hass, STORAGE_KEY_OVERRIDES, store.structure)
    return store


def _report_load(hass: HomeAssistant, storage_key: str, store: Any) -> None:
    """The read-only repair for a file that could not be read; cleared once it loads."""
    if getattr(store, "writable", True):
        clear_read_only_issue(hass, storage_key)
    else:
        raise_read_only_issue(hass, storage_key, str(getattr(store, "load_error", "") or "Exception"))


# ---------------------------------------------------------------------------
# Derivations (pure)
# ---------------------------------------------------------------------------


def _notice_delta_apply(day: date, value: int, unit: str) -> date:
    if unit == "months":
        return add_months(day, -value)
    if unit == "weeks":
        return day - timedelta(weeks=value)
    return day - timedelta(days=value)


def _end_of_month(day: date) -> date:
    return day.replace(day=calendar.monthrange(day.year, day.month)[1])


def next_notice_deadline(
    start: date, term_months: int, renewal_months: int, notice_value: int, notice_unit: str,
    reference: str, today: date,
) -> tuple[date, date]:
    """Return ``(deadline, effective_end)`` of the next actionable notice.

    ``effective_end`` is the contract's last day, ``deadline`` the last day a
    notice still counts.
    """
    renewal = max(1, renewal_months)
    first = max(term_months, 0) if term_months else renewal
    for k in range(1200):
        # Every term end counts from the start, never from the previous end:
        # a clamped Feb 28 must not pull a contract from the 31st onto the 28th.
        deadline, effective = _notice_for_term(
            start, first + k * renewal, notice_value, notice_unit, reference
        )
        if deadline >= today:
            return deadline, effective
    return deadline, effective


# notice of at most a month, whatever unit it is counted in
_MONTH_OF_NOTICE = {"months": 1, "weeks": 4, "days": 31}


def cancelable_any_time(
    start: date, term_months: int, renewal_months: int, notice_value: int, notice_unit: str,
    reference: str, today: date,
) -> bool:
    """Whether the contract can be ended every month by now.

    It renews by the month with at most a month's notice, and a longer first
    term can no longer be stopped: there is no deadline left to miss.
    """
    if renewal_months > 1 or notice_value > _MONTH_OF_NOTICE[notice_unit]:
        return False
    if term_months <= 1:
        return True
    return _notice_for_term(start, term_months, notice_value, notice_unit, reference)[0] < today


def _notice_for_term(
    start: date, months: int, notice_value: int, notice_unit: str, reference: str
) -> tuple[date, date]:
    """``(deadline, last day)`` of a contract that ends ``months`` after ``start``."""
    after = add_months(start, months)
    # The term ends the day before (BGB 188 II). In a month too short for the
    # start's day it ends on that month's last day, which is ``after`` (188 III).
    end = after - timedelta(days=1) if after.day == start.day else after
    effective = _end_of_month(end) if reference == REF_END_OF_MONTH else end
    # The period counts back from the first day without the contract: three
    # months before 1 January is 1 October, so the notice is due 30 September.
    day_after = effective + timedelta(days=1)
    deadline = _notice_delta_apply(day_after, notice_value, notice_unit) - timedelta(days=1)
    return deadline, effective


def special_termination_default(series: dict[str, Any]) -> bool:
    """Prefill for the special-termination right after a price increase.

    Looks at the last three payments and three traits: amount, booking day and
    gap. Even payments (at most one trait differs) -> a contractual price that
    changed -> checked. Differing in two or more of the three -> usage-based or
    irregular billing, not a fixed contract price -> unchecked. The single
    price step itself does not count as an amount difference.
    """
    dates = [date.fromisoformat(d) for d in series.get("dates", [])][-3:]
    amounts = [round(abs(a), 2) for a in series.get("amounts", [])][-3:]
    if len(dates) < 3:
        return True
    differing = 0
    if len(set(amounts)) > 2:
        differing += 1
    if max(d.day for d in dates) - min(d.day for d in dates) > 3:
        differing += 1
    gaps = [(dates[i + 1] - dates[i]).days for i in range(2)]
    if abs(gaps[0] - gaps[1]) > 3:
        differing += 1
    return differing < 2


# tx -> ``household_summary.owner_fields`` (the one owner chain)
OwnerLookup = Callable[[dict[str, Any]], dict[str, Any]]


def _chain_without_plan() -> OwnerLookup:
    from .household_summary import owner_lookup

    return owner_lookup(None)


def _owner_of(
    series: dict[str, Any],
    contract: Contract,
    bookings: dict[str, dict[str, Any]],
    owner_of: OwnerLookup,
    valid_owners: Collection[str] | None = None,
) -> tuple[str, str]:
    """``(owner, private)`` of a contract; owner is "shared", a person or "" (open).

    What the user set on the contract, else the owner of its newest payment
    from the one chain: a correction, rule or plan position counts here as in
    every total. An owner outside ``valid_owners`` (a person removed since) is
    ignored, as it is for the bookings. ``private`` names the account's person while nothing but an
    AI guess calls a contract on a personal account shared: until somebody
    confirms it, only that person (and an admin) sees it.
    """
    if contract.owner and (valid_owners is None or contract.owner in valid_owners):
        return contract.owner, ""
    own = [bookings[k] for k in series.get("ledger_ids") or () if k in bookings]
    if not own:  # added by hand and nothing booked yet
        return ("shared" if series.get("source") == SOURCE_MANUAL else ""), ""
    newest = max(own, key=lambda t: (_amount_of(t) < 0, effective_date_str(t)))
    # its stamps are this contract's own owner and plan position, set on an earlier read
    newest = {**newest, "_contract_owner": None, "_plan_position_id": contract.plan_position_id}
    found = owner_of(newest)
    if found["owner"] == "shared" and found["owner_source"] == SOURCE_AI:
        return "shared", str(owner_of({**newest, "_ai_tendency": None})["owner"])
    return str(found["owner"]), ""


def answer_contract_owner(
    store: ContractStore,
    contracts: list[dict[str, Any]],
    keys: set[str],
    owner: str | None,
    *,
    series_id: str = "",
) -> bool:
    """Carry a later owner answer over to the contracts it speaks about.

    A contract's own owner outranks a merchant rule and a series decision, so
    without this an answer given after it would be stored and change nothing.
    Reaches the contract ``series_id`` and every contract with a booking in
    ``keys`` (a booking moved there by hand does not count); only a contract
    that has an owner set changes. ``owner=None`` sets it back to automatic.
    Returns whether anything changed; the caller saves.
    """
    moved = getattr(getattr(store, "structure", None), "assignments", None) or {}
    changed = False
    for item in contracts:
        sid = str(item.get("id") or "")
        contract = store.contracts.get(sid)
        if contract is None or not contract.owner or item.get("source") == SOURCE_MANUAL:
            continue
        own = {k for k in item.get("ledger_ids") or () if k not in moved}
        if contract.owner == owner or (sid != series_id and not own & keys):
            continue
        contract.apply({"owner": owner})
        if contract.is_empty():  # as in the sheet: nothing left of the user's answers
            store.contracts.pop(sid)
        changed = True
    return changed


def _amount_of(txn: dict[str, Any]) -> float:
    try:
        return float((txn.get("transactionAmount") or {}).get("amount") or 0)
    except (TypeError, ValueError):
        return 0.0


def _live_merges(store: ContractStore, structure: Any) -> dict[str, list[str]] | None:
    """Merges whose target was not answered "Kein Vertrag": dismissing a
    target releases its sources, they show up as their own series again."""
    if not structure:
        return None
    return {
        t: srcs
        for t, srcs in structure.merges.items()
        if not (t in store.contracts and store.contracts[t].review == REVIEW_NOT_CONTRACT)
    }


def _confirmed_ids(store: ContractStore) -> set[str]:
    """Detected contracts the user confirmed or edited: these stay listed when
    a late or unusual payment breaks their series."""
    manual = getattr(store, "manual", {})
    return {
        sid
        for sid, c in store.contracts.items()
        if sid not in manual and not c.is_empty() and c.review != REVIEW_NOT_CONTRACT
    }


def build_contracts(
    transactions: list[dict[str, Any]],
    store: ContractStore,
    *,
    today: date | None = None,
    own_names: set[str] | frozenset[str] = frozenset(),
    dismissed: list[dict[str, Any]] | None = None,
    owner_of: OwnerLookup | None = None,
    valid_owners: Collection[str] | None = None,
) -> list[dict[str, Any]]:
    """Expense series with contract fields and derived deadlines.

    Sorted by next notice deadline (soonest first); contracts without a
    deadline come last. ``own_names`` are the household's account holder
    names (normalised): a payment to one of them is an own transfer the
    chain detector missed, never a contract. A list passed as ``dismissed``
    collects the series answered "Kein Vertrag" (see ``dismissed_view``),
    so they can be listed and restored (#158). ``owner_of`` resolves a
    booking's owner (``household_summary.owner_lookup``); without it the chain
    runs without the household plan. ``valid_owners`` are the owners a contract
    may name (``manager._valid_owners``); without it every stored one counts.
    """
    today = today or date.today()
    owner_of = owner_of or _chain_without_plan()
    bookings = {key: t for t in transactions if (key := booking_key(t))}

    def view(s: dict[str, Any], c: Contract) -> dict[str, Any]:
        return _contract_view(s, c, today, _owner_of(s, c, bookings, owner_of, valid_owners))

    structure = getattr(store, "structure", None)
    series_list = detect_series(
        transactions,
        today=today,
        overrides=store.overrides(),
        aliases=store.aliases,
        known_ids=set(store.contracts),
        merges=_live_merges(store, structure),
        splits=structure.splits if structure else None,
        assignments=structure.assignments if structure else None,
        external_ids=set(getattr(store, "manual", {})),
        confirmed_ids=_confirmed_ids(store),
    )
    out: list[dict[str, Any]] = []
    for s in series_list:
        for key in s.get("alias_keys") or [s["alias_key"]]:
            store.learn_alias(key, s["id"])
        if s["direction"] != "out":
            continue
        if is_own_name(s["creditor"], own_names):
            # usually a savings transfer; a contract word makes it a question (#109)
            if not own_name_contract(s.get("confidence") or {}):
                continue
            conf = s.get("confidence") or {"score": 0, "reasons": []}
            s = {
                **s,
                "candidate": True,
                "confidence": {**conf, "reasons": [REASON_OWN_NAME, *conf["reasons"]]},
            }
        stored = store.contracts.get(s["id"])
        if stored is not None and stored.review == REVIEW_NOT_CONTRACT:
            # "Kein Vertrag": never in the list again (#130), only under "Ausgeblendete" (#158)
            if dismissed is not None:
                dismissed.append(dismissed_view(s, stored))
            continue
        if s.get("candidate") and stored is not None and not stored.is_empty():
            # confirmed, or edited by the user: a contract, whatever the score says.
            # An empty record (an answer taken back, #158) stays a candidate.
            s = {**s, "candidate": False}
        out.append(view({**s, "source": SOURCE_DETECTED}, store.get(s["id"])))
    manual = getattr(store, "manual", {})
    by_manual: dict[str, list[dict[str, Any]]] = {}
    if manual and structure and structure.assignments:
        for txn in transactions:
            mid = structure.assignments.get(booking_key(txn) or "")
            # no status counts as booked, as in counted_transactions
            if mid in manual and txn.get("_status", "booked") == "booked":
                by_manual.setdefault(mid, []).append(txn)
    for mid, rec in manual.items():
        s = _manual_series(mid, rec, store.get(mid), today, by_manual.get(mid) or [])
        out.append(view(s, store.get(mid)))
    out.sort(key=lambda c: (c["next_deadline"] is None, c["next_deadline"] or ""))
    return out


def dismissed_view(series: dict[str, Any], contract: Contract) -> dict[str, Any]:
    """A series answered "Kein Vertrag" as the restore list shows it: name and monthly amount."""
    return {
        "id": series["id"],
        "creditor": series["creditor"],
        "display_name": contract.display_name or series.get("display_name") or series["creditor"],
        "category": contract.category or series.get("category"),
        "interval": series.get("interval"),
        "monthly_equivalent": round(float(series.get("annual_cost") or 0) / 12, 2),
        "last_seen": series.get("last_seen"),
    }


_MONTHS = {"monthly": 1, "quarterly": 3, "half_yearly": 6, "yearly": 12}


def next_due(start: date, interval: str, today: date) -> date:
    """First date on or after ``today`` in the rhythm that starts at ``start``
    (arithmetic, no loop; months are counted from ``start`` so no day drifts)."""
    if start >= today:
        return start
    if interval == "weekly":
        weeks = -(-(today - start).days // 7)
        return start + timedelta(weeks=weeks)
    step = _MONTHS[interval]
    months = (today.year - start.year) * 12 + today.month - start.month
    due = add_months(start, months // step * step)
    return due if due >= today else add_months(start, (months // step + 1) * step)


def _manual_series(
    mid: str, rec: dict[str, str], c: Contract, today: date, assigned: list[dict[str, Any]] = ()
) -> dict[str, Any]:
    """A series-shaped record for a contract added by hand (#117 D): the
    user's amount every interval from the start date on. Bookings assigned
    to it (#117 F) are linked (labels, category) but never move the amount."""
    created = rec.get("interval") or "yearly"
    interval = c.interval or created  # the sheet's override is the rhythm itself here
    nominal, per_year, _ = INTERVALS[interval]
    amount = abs(c.plan_fixed_amount or 0.0)
    start = date.fromisoformat(c.start) if c.start else None  # no start: next due unknown
    due = next_due(start, interval, today) if start else None
    iso = start.isoformat() if start else None
    return {
        "id": mid,
        "source": SOURCE_MANUAL,
        "creditor": rec["name"],
        "display_name": rec["name"],
        "direction": "out",
        "interval": interval,
        "interval_detected": created,
        "period_days": nominal,
        "occurrences": 0,
        "first_seen": iso,
        "last_seen": iso,
        "pending_since": None,
        "expected_day": start.day if start else None,
        "last_amount": -amount,
        "previous_amount": None,
        "amounts": [],
        "dates": [],
        "streams": [],
        "next_expected": due.isoformat() if due else None,
        "expected_amount": -amount,
        "plan_mode": PLAN_MODE_FIXED,
        "plan_fixed_amount": amount,
        "plan_amount": -amount,
        "annual_cost": round(amount * per_year, 2),
        "pauses": 0,
        "pauses_recent": 0,
        "pause_pattern": False,
        "status": STATUS_ACTIVE,
        "price_change": None,
        "category": "other",
        "ledger_ids": [k for k in (booking_key(t) for t in assigned) if k],
        "assigned": sorted(
            (
                {
                    "key": booking_key(t),
                    "date": effective_date_str(t),
                    "amount": round(float((t.get("transactionAmount") or {}).get("amount") or 0), 2),
                    "name": " ".join(str(t.get("creditorName") or t.get("debtorName") or "").split()),
                }
                for t in assigned
            ),
            key=lambda e: e["date"],
        ),
        "merged_from": [],
        "split_by": None,
        "payee_key": "",
        "account_key": "",
        "account_type": "shared",
        "account_person": "",
        "alias_key": "",
        "alias_keys": [],
        "confidence": None,
        "candidate": False,
        "kind_suggested": KIND_CONTRACT,
        "kind_trait": "",
        "settlements": [],
        "settlement_candidates": [],
        "advance_at_settlement": None,
    }


def _with_interval(s: dict[str, Any], interval: str | None, today: date) -> dict[str, Any]:
    """The series re-read with the rhythm the user set (#117 A): yearly cost,
    next date and status follow it; the detected one stays as ``interval_detected``."""
    out = {**s, "interval_detected": s.get("interval_detected") or s["interval"]}
    if not interval or interval == s["interval"]:
        return out
    nominal, per_year, _ = INTERVALS[interval]
    plan = abs(s["plan_amount"])
    nxt = add_period(date.fromisoformat(s["last_seen"]), interval)
    out.update(
        interval=interval,
        period_days=nominal,
        next_expected=nxt.isoformat(),
        annual_cost=round(plan * per_year, 2),
        status=overdue_status((today - nxt).days, nominal, SERIES_DATE_TOLERANCE_DAYS),
    )
    return out


def _contract_view(
    s: dict[str, Any], c: Contract, today: date, owner: tuple[str, str]
) -> dict[str, Any]:
    s = _with_interval(s, c.interval, today)
    category = c.category or s["category"]
    suggested = s.get("kind_suggested") or KIND_CONTRACT
    kind = c.kind or suggested
    trait = s.get("kind_trait") or ""
    has_notice = kind not in NO_NOTICE_KINDS
    # Kinds without notice keep the contract terms only for a later switch back.
    defaults = kind_defaults(kind, category, trait, s["interval"]) or kind_defaults(
        KIND_CONTRACT, category, trait
    )

    def eff(name: str) -> Any:
        v = getattr(c, name)
        return defaults[name] if v is None else v

    pc = s["price_change"]
    detected_usage = trait == TRAIT_USAGE_BASED
    usage_based = detected_usage if c.usage_based is None else c.usage_based
    history = s.get("settlements") or []
    exp = (
        expected_settlement(
            history, s.get("advance_at_settlement"), s["last_amount"],
            INTERVALS[s["interval"]][1], today,
        )
        if usage_based
        else None
    )
    # a back-payment adds to the yearly cost, a refund lowers it
    annual_total = round(s["annual_cost"] + (exp["amount"] if exp else 0.0), 2)
    special_default = special_termination_default(s)
    special_checked = special_default if c.special_termination is None else c.special_termination
    deadline = effective = None
    days_left = None
    any_time = False
    begin = c.start or s["first_seen"]  # a manual contract without a start has none
    if has_notice and begin:  # no notice deadline for regular or irregular spending
        start = date.fromisoformat(begin)
        terms = (
            eff("min_term_months"),
            eff("renewal_months"),
            eff("notice_value"),
            eff("notice_unit"),
            eff("notice_reference"),
        )
        deadline, effective = next_notice_deadline(start, *terms, today)
        if cancelable_any_time(start, *terms, today):
            any_time, deadline = True, None  # a deadline every month is no reminder
        else:
            days_left = (deadline - today).days
    # one doubled instalment is no price increase, unless the user said it is one
    confirmed_price = bool(pc) and c.price_reviewed == pc["date"] and (
        c.price_answer == ANSWER_NEW_PRICE or c.plan_mode == PLAN_MODE_LAST
    )
    catch_up = is_catch_up(s["amounts"]) and not confirmed_price
    status = s["status"]
    next_expected = s.get("next_expected")
    cancelled = None
    if c.cancelled_to:
        # Cancelled (#157): no more notice deadlines; after the last day it is ended,
        # unless money still went out after it - that is worth a look.
        end = c.cancelled_to
        paid_after = bool(s.get("last_seen")) and str(s["last_seen"]) > end
        cancelled = {"end": end, "paid_after": paid_after}
        deadline = effective = None
        days_left = None
        any_time = False
        if next_expected and next_expected > end:
            next_expected = None
        if today.isoformat() > end and not paid_after:
            status = STATUS_ENDED
    return {
        **s,
        "status": status,
        "next_expected": next_expected,
        "cancelled": cancelled,
        "display_name": c.display_name or s.get("display_name") or s["creditor"],
        "display_name_detected": s.get("display_name") or s["creditor"],
        "category": category,
        "kind": kind,
        "kind_suggested": suggested,
        "kind_trait": trait,
        "owner": owner[0],
        "owner_private": owner[1],  # see _owner_of; never sent to a member
        "contract": {
            "start": c.start,
            "min_term_months": eff("min_term_months"),
            "renewal_months": eff("renewal_months"),
            "notice_value": eff("notice_value"),
            "notice_unit": eff("notice_unit"),
            "notice_reference": eff("notice_reference"),
            "plan_position_id": c.plan_position_id,
            "special_termination": special_checked,
            "special_termination_prefilled": c.special_termination is None,
            "defaults": defaults,
            "defaults_by_kind": {
                k: kind_defaults(k, category, trait, s["interval"]) for k in KINDS
            },
            "has_notice": has_notice,
            "stored": c.to_dict(),
        },
        "labels": list(c.labels or []),
        "settlement": {
            "usage_based": usage_based,
            "usage_based_detected": detected_usage,
            "history": history,
            "expected": exp,
            "candidates": s.get("settlement_candidates") or [],
        },
        "annual_total": annual_total,
        "next_deadline": deadline.isoformat() if deadline else None,
        "cancel_any_time": any_time,
        "effective_end": effective.isoformat() if effective else None,
        "days_until_deadline": days_left,
        "notice_due_soon": days_left is not None and 0 <= days_left <= NOTICE_EVENT_WINDOW_DAYS,
        "special_termination_available": bool(
            has_notice
            and pc
            and pc["increase"]
            and special_checked
            and not cancelled
            and not catch_up
        ),
        "monthly_total": round(annual_total / 12, 2),
        "monthly_equivalent": round(s["annual_cost"] / 12, 2),  # the advance plan alone
    }


TOTAL_FIXED = "fixed"
TOTAL_REGULAR = "regular"
_TOTAL_GROUP = {
    KIND_CONTRACT: TOTAL_FIXED,
    KIND_SUBSCRIPTION: TOTAL_FIXED,
    KIND_REGULAR: TOTAL_REGULAR,
    KIND_IRREGULAR: TOTAL_REGULAR,
}


def contract_totals(contracts: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Monthly and yearly sums per group (#115).

    ``fixed`` = contracts and subscriptions, ``regular`` = regular and
    irregular spending. Unconfirmed candidates and ended series never count.
    """
    out = {g: {"monthly": 0.0, "yearly": 0.0, "count": 0} for g in (TOTAL_FIXED, TOTAL_REGULAR)}
    for c in contracts:
        if c.get("candidate") or c.get("status") == "ended":
            continue
        group = out[_TOTAL_GROUP.get(c.get("kind") or KIND_CONTRACT, TOTAL_FIXED)]
        yearly = c.get("annual_total", c.get("annual_cost"))
        group["yearly"] = round(group["yearly"] + float(yearly or 0), 2)
        group["count"] += 1
    for group in out.values():
        group["monthly"] = round(group["yearly"] / 12, 2)
    return out


def aggregate_view(item: dict[str, Any]) -> dict[str, Any]:
    """Reduced view for non-admins: no payment history, no amounts per payment."""
    keep = (
        "id",
        "creditor",
        "display_name",
        "interval",
        "status",
        "category",
        "kind",
        "owner",
        "annual_cost",
        "annual_total",
        "monthly_total",
        "monthly_equivalent",
        "next_expected",
        "last_seen",
        "pending_since",
        "next_deadline",
        "effective_end",
        "days_until_deadline",
        "notice_due_soon",
        "special_termination_available",
        "labels",
    )
    return {
        "source": item.get("source", SOURCE_DETECTED),
        **{k: item[k] for k in keep},
        "candidate": bool(item.get("candidate")),
        "confidence": item.get("confidence"),
        "cancel_any_time": bool(item.get("cancel_any_time")),
        "cancelled": item.get("cancelled"),  # #157: members see the end too
    }


def visible_to(item: dict[str, Any], person: str | None) -> bool:
    """Whether a member sees the contract: shared, or their own.

    One that only an AI guess calls shared stays with its person.
    """
    owner = item.get("owner_private") or item.get("owner")
    return owner == "shared" or (bool(person) and owner == person)


# ---------------------------------------------------------------------------
# Reserves
# ---------------------------------------------------------------------------


def build_reserves(contracts: list[dict[str, Any]]) -> dict[str, Any]:
    """Monthly reserve for every annual/irregular expense series, plus the
    expected back-payment of a usage-based contract (#116)."""
    items = []
    by_owner: dict[str, float] = {}
    for c in contracts:
        if c["status"] == "ended" or c.get("candidate"):  # no reserve for a guess (#129)
            continue
        exp = (c.get("settlement") or {}).get("expected")
        if exp and exp["monthly_reserve"] > 0:
            items.append(
                {
                    "series_id": c["id"],
                    "type": "settlement",
                    "creditor": c["creditor"],
                    "display_name": c.get("display_name", c["creditor"]),
                    "category": c["category"],
                    "owner": c["owner"],
                    "interval": "yearly",
                    "amount": exp["amount"],
                    "next_due": exp["next_due"],
                    "monthly_reserve": exp["monthly_reserve"],
                    "annual_cost": exp["amount"],
                }
            )
            by_owner[c["owner"]] = round(by_owner.get(c["owner"], 0.0) + exp["monthly_reserve"], 2)
        if c["interval"] not in IRREGULAR_INTERVALS:
            continue
        cancelled = c.get("cancelled")
        if (
            cancelled
            and not cancelled["paid_after"]
            and c["next_expected"] is None
            and c.get("last_seen")  # else only its start date is missing
        ):
            continue  # its last payment is behind it: nothing left to save for
        monthly = round(c["annual_cost"] / 12, 2)
        items.append(
            {
                "series_id": c["id"],
                "creditor": c["creditor"],
                "display_name": c.get("display_name", c["creditor"]),
                "category": c["category"],
                "owner": c["owner"],
                "interval": c["interval"],
                "amount": abs(c["plan_amount"]),
                "next_due": c["next_expected"],
                "monthly_reserve": monthly,
                "annual_cost": c["annual_cost"],
            }
        )
        by_owner[c["owner"]] = round(by_owner.get(c["owner"], 0.0) + monthly, 2)
    items.sort(key=lambda i: i["next_due"] or "9999")  # an open due date goes last
    return {
        "items": items,
        "by_owner": by_owner,
        "total_monthly": round(sum(by_owner.values()), 2),
    }


# ---------------------------------------------------------------------------
# Notice-due event hook
# ---------------------------------------------------------------------------


async def async_fire_contract_events(
    hass: HomeAssistant,
    transactions: list[dict[str, Any]],
    *,
    today: date | None = None,
    own_names: set[str] | frozenset[str] = frozenset(),
    owner_of: OwnerLookup | None = None,
    valid_owners: Collection[str] | None = None,
) -> dict[str, Any]:
    """Notice-due and recurring-detected events from one contract pass.

    Call after the ledger is updated (daily refresh, user import). Cache-only,
    once per deadline / series. Returns the counts (``notice_due``,
    ``recurring_detected``) and the built ``contracts``, so the caller can
    read them (price increases) without a second pass.
    """
    store = await async_get_store(hass)
    contracts = build_contracts(
        transactions,
        store,
        today=today,
        own_names=own_names,
        owner_of=owner_of,
        valid_owners=valid_owners,
    )
    before = set(store.notified)
    notice = _fire_notice_due(hass, store, contracts)
    recurring = _fire_recurring_detected(hass, store, contracts)
    await _save_notified(store, before, today)
    return {"notice_due": notice, "recurring_detected": recurring, "contracts": contracts}


def _fire_notice_due(hass: HomeAssistant, store: Any, contracts: list[dict[str, Any]]) -> int:
    fired = 0
    for c in contracts:
        if not c["notice_due_soon"] or c["status"] == "ended" or c.get("candidate"):
            continue
        marker = f"{c['id']}|{c['next_deadline']}"
        if marker in store.notified:
            continue
        hass.bus.async_fire(
            EVENT_NOTICE_DUE,
            {
                "series_id": c["id"],
                "creditor": c["creditor"],
                "display_name": c.get("display_name", c["creditor"]),
                "deadline": c["next_deadline"],
                "effective_end": c["effective_end"],
                "days_left": c["days_until_deadline"],
                # not "shared" while only an AI guess says so (see visible_to)
                "owner": c.get("owner_private") or c["owner"],
            },
        )
        store.notified.add(marker)
        fired += 1
    return fired


RECURRING_MARKER = "recurring:"
RECURRING_SEEDED = f"{RECURRING_MARKER}*"


def _fire_recurring_detected(
    hass: HomeAssistant, store: Any, contracts: list[dict[str, Any]]
) -> int:
    """``finance_dashboard_recurring_detected`` once per newly confirmed series.

    Only detected, confirmed (non-candidate) series that are not ended count.
    The first pass ever only remembers what already exists: an update must
    not announce every contract the household has had for years.
    """
    from .events import fire_recurring_detected

    seeded = RECURRING_SEEDED in store.notified
    fired = 0
    for c in contracts:
        if (
            c.get("candidate")
            or c.get("status") == STATUS_ENDED
            or c.get("source", SOURCE_DETECTED) != SOURCE_DETECTED
        ):
            continue
        marker = f"{RECURRING_MARKER}{c['id']}"
        if marker in store.notified:
            continue
        store.notified.add(marker)
        if not seeded:
            continue
        amount = c.get("plan_amount")
        if amount is None:
            amount = c.get("last_amount") or 0.0
        fire_recurring_detected(
            hass,
            str(c.get("display_name") or c.get("creditor") or ""),
            abs(float(amount)),
            str(c.get("interval") or "monthly"),
        )
        fired += 1
    if not seeded:
        store.notified.add(RECURRING_SEEDED)
    return fired


async def _save_notified(store: Any, before: set[str], today: date | None) -> None:
    """Persist new markers (an event fired, or the recurring set was seeded).

    While the file could not be read nothing is saved: the markers stay in
    memory, so no event fires twice before a restart, and the daily pass does
    not fail.
    """
    if not getattr(store, "writable", True):
        return
    if store.notified != before:
        # forget markers of deadlines long gone so the set cannot grow forever;
        # recurring markers carry no date and stay (one per series)
        cutoff = (today or date.today()).isoformat()
        store.notified = {
            m for m in store.notified
            if m.startswith(RECURRING_MARKER) or m.split("|")[-1] >= cutoff
        }
        await store.async_save()
    else:
        await store.async_save_if_changed()


# ---------------------------------------------------------------------------
# Savings accounts
# ---------------------------------------------------------------------------


def set_account_savings(manager: Any, key: str, savings: bool) -> bool:
    """Flag/unflag an account as savings account. False when the key is unknown.

    Refused (False) in demo mode: the manager then holds the demo accounts,
    and writing them would replace the real accounts in the entry.
    """
    if getattr(manager, "demo_mode", False) is True:
        return False
    accounts = [dict(a) for a in manager._accounts]  # noqa: SLF001 - same package
    found = False
    for acc in accounts:
        if account_key(acc) == key:
            acc["savings"] = bool(savings)
            found = True
    if found:
        manager.async_set_accounts(accounts)
    return found

