"""Which plan position a booking belongs to, and who owns it.

Ownership resolves in the fixed chain from CLAUDE.md: the account's owner is the
default, a matched plan position overrides it, a user correction overrides both.
Every view resolves it here (#175); the chain itself, with the source and
confidence of each answer, lives in ``ownership.resolve_owner_detail``.

Matching: a contract the user linked to a position takes its bookings there
(``_plan_position_id``, stamped by the manager). Otherwise the distinctive words
(4+ letters) of a position name against the booking's text. A booking matches at
most one position, the most specific one: more of the name's words found, then
the longer words. Equally specific ones ("Google One" of Anna and of the household)
are told apart by the owner the booking has without the plan. A person's name or a
generic word in the position name is no evidence, so "Handy Anna" does not claim
every debit Anna is named on. Pure functions; no I/O.
"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Any

from .ownership import resolve_owner_detail

_TOKEN_RE = re.compile(r"[a-zäöüß]{4,}")
_GENERIC = frozenset({
    "kosten", "konto", "beitrag", "gebühr", "gebühren", "rate", "raten", "sonstiges",
    "sparen", "rücklage", "rücklagen", "gemeinsam", "haushalt", "person", "monat", "jahr",
    "euro", "zahlung", "abschlag",
})


def _haystack(tx: dict[str, Any]) -> str:
    return " ".join(
        str(tx.get(k) or "").lower()
        for k in ("remittanceInformationUnstructured", "creditorName", "debtorName")
    )


def position_tokens(name: str, persons: list[str] | None = None) -> list[str]:
    """Words of a position name that can identify a booking."""
    return list(_tokens(name, _people(persons)))


def _people(persons: list[str] | None) -> tuple[str, ...]:
    """``persons`` as the hashable cache key of :func:`_tokens`."""
    return tuple(str(p).lower() for p in persons or ())


@lru_cache(maxsize=1024)
def _tokens(name: str, people: tuple[str, ...]) -> tuple[str, ...]:
    """:func:`position_tokens`, computed once per name and household (#55)."""
    names = {w for p in people for w in _TOKEN_RE.findall(p)}
    words = [w for w in _TOKEN_RE.findall(name.lower()) if w not in names]
    # A name of generic words only ("Abschlag") has nothing better to go by.
    return tuple([w for w in words if w not in _GENERIC] or words)


def best_position(
    tx: dict[str, Any], positions: list[Any], persons: list[str] | None = None
) -> Any | None:
    """The single position ``tx`` belongs to, or None.

    A tie goes to the position of the booking's own owner, else to the first.
    The position its contract is linked to comes first; a link to a position
    that is gone or not active leaves the words of the name to decide.
    """
    linked = tx.get("_plan_position_id")
    if linked:
        for pos in positions:
            if pos.id == linked:
                return pos
    hay = _haystack(tx)
    people = _people(persons)
    best: list[Any] = []
    best_score = (0, 0)
    for pos in positions:
        hits = [t for t in _tokens(pos.name, people) if t in hay]
        score = (len(hits), sum(len(t) for t in hits))
        if score > best_score:
            best, best_score = [pos], score
        elif best and score == best_score:
            best.append(pos)
    if len(best) > 1:
        own = resolve_owner(tx, None)
        return next((p for p in best if resolve_owner({}, p) == own), best[0])
    return best[0] if best else None


class ActivePositions:
    """``plan.active_positions(month, year)``, once per month for one request (#55).

    The plan must not change while an instance is in use; build one per call.
    """

    __slots__ = ("_by_month", "plan")

    def __init__(self, plan: Any | None) -> None:
        self.plan = plan
        self._by_month: dict[tuple[int, int], list[Any]] = {}

    def at(self, month: int, year: int) -> list[Any]:
        key = (month, year)
        found = self._by_month.get(key)
        if found is None:
            found = self._by_month[key] = (
                self.plan.active_positions(month, year) if self.plan is not None else []
            )
        return found


def assign_positions(
    transactions: list[dict[str, Any]], positions: list[Any], persons: list[str] | None = None
) -> dict[str, list[dict[str, Any]]]:
    """Position id -> its bookings; each booking lands in at most one position."""
    out: dict[str, list[dict[str, Any]]] = {}
    for tx in transactions:
        pos = best_position(tx, positions, persons)
        if pos is not None:
            out.setdefault(pos.id, []).append(tx)
    return out


def resolve_owner(tx: dict[str, Any], position: Any | None, correction: str | None = None) -> str:
    """Owner of an expense (the one chain, see ``ownership``): a person, shared or open."""
    return resolve_owner_detail(tx, position, correction)[0]
