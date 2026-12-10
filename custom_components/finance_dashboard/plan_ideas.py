"""Budget-sheet positions as an idea source for the plan wizard.

The spreadsheet contributes **names only**: every amount in it is ignored. Names
are matched locally against the recurring series and category spend found in the
cached ledger (no bank call), amounts come from that data only. Names local
matching cannot place may go to the AI, but only with the one-time
``sheet_analysis`` consent and only as names. Nothing is written to the plan.
"""

from __future__ import annotations

import asyncio
import difflib
import re
import unicodedata
from collections import defaultdict
from datetime import date
from typing import Any

from .const import CATEGORY_OTHER, DOMAIN
from .recurring import IRREGULAR_INTERVALS, STATUS_ENDED, detect_series
from .spreadsheet_import import categorize_position, parse_workbook

MAX_SHEET_NAMES = 200
MIN_TOKEN = 4
FUZZY_RATIO = 0.84
HISTORY_MONTHS = 3

# Category -> idea kind. Variable everyday spending is a pot, the rest is a fixed cost.
_POT_CATEGORIES = frozenset({"groceries", "mobility", "leisure", "health", "other"})


def sheet_position_names(workbook: bytes) -> list[str]:
    """Distinct cost-position names of a workbook; amounts are dropped here."""
    plan, _report = parse_workbook(workbook)
    seen: dict[str, str] = {}
    for pos in plan.positions:
        name = " ".join(str(pos.name).split())
        if name and name.casefold() not in seen:
            seen[name.casefold()] = name
    return list(seen.values())[:MAX_SHEET_NAMES]


def normalize(text: str) -> str:
    """Lower-case, umlauts folded, only letters/digits and single spaces."""
    folded = unicodedata.normalize("NFKD", str(text).casefold().replace("ß", "ss"))
    folded = "".join(c for c in folded if not unicodedata.combining(c))
    return " ".join(re.sub(r"[^a-z0-9]+", " ", folded).split())


def _tokens(norm: str) -> set[str]:
    return {t for t in norm.split() if len(t) >= MIN_TOKEN}


def names_match(a: str, b: str) -> bool:
    """Loose equality of two names: containment, a shared long token or fuzzy ratio."""
    na, nb = normalize(a), normalize(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    if min(len(na), len(nb)) >= MIN_TOKEN and (na in nb or nb in na):
        return True
    if _tokens(na) & _tokens(nb):
        return True
    return difflib.SequenceMatcher(None, na, nb).ratio() >= FUZZY_RATIO


def category_monthly(
    transactions: list[dict[str, Any]],
    today: date,
    *,
    persons: list[dict[str, Any]] | None = None,
    clf: Any = None,
    ledger_earliest: dict[str, str | None] | None = None,
) -> dict[str, float]:
    """Mean spend per category and cycle over the last finished cycles (plan sign).

    One counting rule: ``transactions`` are counted and netted, the cycles are
    the last :data:`HISTORY_MONTHS` finished ones every view uses
    (``household_summary.closed_windows``; the running cycle stays out), only
    those every counted account's history covers (``year_view.covers``), and
    each cycle's spend is ``figures()``'s over all owners, so a refund lowers
    its category. A covered cycle without spend in a category counts as 0.
    No covered cycle: no amounts, nothing is guessed.
    """
    from .household_summary import Classifier, closed_windows, figures
    from .year_view import account_earliest, covers

    booked = [t for t in transactions if t.get("_status", "booked") == "booked"]
    earliest = account_earliest(booked, ledger_earliest)
    windows = [
        w
        for w in closed_windows(booked, today, persons, HISTORY_MONTHS)
        if covers(earliest, w[0])
    ]
    if not windows:
        return {}
    clf = clf or Classifier(None, None)
    totals: dict[str, float] = defaultdict(float)
    for window in windows:
        for (_owner, cat), spent in figures(booked, window, clf)["categories"].items():
            if cat and cat != CATEGORY_OTHER:
                totals[cat] += spent
    n = len(windows)
    return {cat: round(total / n, 2) for cat, total in totals.items() if total > 0}


def _series_idea(name: str, series: dict[str, Any]) -> dict[str, Any]:
    irregular = series["interval"] in IRREGULAR_INTERVALS
    return {
        "name": name,
        "matched": "series",
        "series_id": series["id"],
        "category": series.get("category") or None,
        "amount": round(series["annual_cost"] / 12, 2),  # monthly, plan sign
        "kind": "reserve" if irregular else "fixed",
    }


def _idea(name: str, matched: str | None = None, **extra: Any) -> dict[str, Any]:
    return {
        "name": name,
        "matched": matched,
        "series_id": None,
        "category": None,
        "amount": None,
        "kind": None,
        **extra,
    }


def match_locally(
    names: list[str],
    series: list[dict[str, Any]],
    monthly_by_category: dict[str, float],
) -> list[dict[str, Any]]:
    """One idea per name: series first, then category, else unmatched (matched=None)."""
    expenses = [s for s in series if s["direction"] == "out" and s["status"] != STATUS_ENDED]
    ideas: list[dict[str, Any]] = []
    for name in names:
        hit = next(
            (s for s in expenses if names_match(name, s["display_name"])),
            None,
        )
        if hit is not None:
            ideas.append(_series_idea(name, hit))
            continue
        category = categorize_position(name)
        if category != CATEGORY_OTHER:
            ideas.append(
                _idea(
                    name,
                    "category",
                    category=category,
                    amount=monthly_by_category.get(category),
                    kind="pot" if category in _POT_CATEGORIES else "fixed",
                )
            )
            continue
        ideas.append(_idea(name))
    return ideas


def _analysis_lock(hass: Any) -> asyncio.Lock:
    """One analysis at a time: two concurrent uploads must not share the one-time consent."""
    data = hass.data.setdefault(DOMAIN, {})
    lock = data.get("_sheet_analysis_lock")
    if lock is None:
        lock = data["_sheet_analysis_lock"] = asyncio.Lock()
    return lock


async def _ask_ai(hass: Any, manager: Any, names: list[str], today: date) -> dict[str, str] | None:
    """Kinds the AI names for ``names`` (None: no answer); the caller holds the consent."""
    from . import ai_provider
    from .own_accounts import household_name_tokens

    cfg = await ai_provider.async_load_config(hass)
    creds = getattr(manager, "_credential_manager", None)
    usable = ai_provider.provider_usable(
        cfg,
        has_key=bool(ai_provider.read_key(cfg, creds)),
        has_ai_task=hass.services.has_service("ai_task", "generate_data"),
        has_conversation=ai_provider.conversation_agent_safe(hass, cfg["ha_agent"]),
    )
    return await ai_provider.async_classify_names(
        hass,
        credentials=creds,
        names=names,
        today=today,
        usable=usable,
        # Never a person's name in the payload (security rule 6).
        household=household_name_tokens(
            getattr(manager, "persons", None), getattr(manager, "_accounts", None) or []
        ),
    )


async def async_sheet_ideas(
    hass: Any, manager: Any, workbook: bytes, today: date
) -> dict[str, Any]:
    """Ideas for a workbook. Cache only; AI only with ``sheet_analysis`` consent."""
    from . import ai_consent, ai_provider
    from .counted import counted_transactions, net_counted
    from .plan_wizard import earliest_booked_by_key

    names = await hass.async_add_executor_job(sheet_position_names, workbook)
    txns = counted_transactions(
        getattr(manager, "_transactions", None) or [], getattr(manager, "_accounts", None) or []
    )
    series = detect_series(txns, today=today)
    net = getattr(manager, "_net_matched_refunds", None)  # refunds lower their category
    netted = await net(txns) if net is not None else net_counted(txns)
    own = getattr(manager, "_classifier", None)
    monthly = category_monthly(
        netted,
        today,
        persons=getattr(manager, "persons", None),
        clf=own() if own is not None else None,
        ledger_earliest=earliest_booked_by_key(getattr(manager, "_ledger", None)),
    )
    ideas = match_locally(names, series, monthly)

    unmatched = [i for i in ideas if i["matched"] is None]
    needs_consent = False
    ai_used = False
    if unmatched:
        # Check, ask and consume as one step: a second upload waits, then sees
        # the consent spent.
        async with _analysis_lock(hass):
            if not await ai_consent.async_granted(hass, "sheet_analysis"):
                needs_consent = True
            else:
                kinds = await _ask_ai(hass, manager, [i["name"] for i in unmatched], today)
                if kinds is not None:
                    ai_used = True
                    for idea in unmatched:
                        kind = kinds.get(idea["name"])
                        if kind in ai_provider.POSITION_KINDS:
                            idea["matched"] = "ai"
                            idea["kind"] = kind
                    # A real answer consumes the one-time consent; a failed call keeps it.
                    await ai_consent.async_mark_used(hass, "sheet_analysis")
    return {"ideas": ideas, "needs_consent": needs_consent, "ai_used": ai_used}
