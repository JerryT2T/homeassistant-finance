"""Household budget model — N-person split engine.

Supports:
- N household members with individual income and costs
- 4 split modes:
  * ``pooled_equal`` (default) — the household spreadsheet's model: shared
    costs are paid from the POOLED net income, the remainder is split equally,
    and each person then pays their own individual fixed costs out of that
    share. A person with negative net income is carried by the pool.
  * ``equal`` — shared costs split evenly, each person keeps their own income
  * ``proportional`` — shared costs split by income ratio
  * ``custom`` — manual percentages
- Remainder split: no split (each keeps own) or equal distribution
- Category-level split overrides (optional): ``{life_area: {person: pct}}``
  for the ratio modes (equal / proportional / custom); ``pooled_equal`` pays
  shared costs from the pool and ignores them by design
- Bonus detection and separation from regular income
- Month cycle: calendar or salary-based per person

The difference between ``pooled_equal`` and ``equal`` is not cosmetic. With
incomes 4874.39 / -275.40 and shared costs 3851.56, ``equal`` yields wildly
asymmetric pocket money (each person nets their own income minus half the
shared costs), while ``pooled_equal`` yields 196.21 / 186.07 — the two persons
differ only by their individual costs. The spreadsheet uses the latter.

SECURITY: This module operates purely on in-memory data.
No financial values are persisted by this module — persistence
is handled by the Manager via .storage/.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from .const import (
    DEFAULT_SPLIT_MODEL,
    OWNER_SHARED,
    SPLIT_MODEL_CUSTOM,
    SPLIT_MODEL_EQUAL,
    SPLIT_MODEL_POOLED_EQUAL,
    SPLIT_MODEL_PROPORTIONAL,
    SPLIT_MODELS,
)

_LOGGER = logging.getLogger(__name__)


@dataclass
class HouseholdMember:
    """A person in the household."""

    name: str
    gross_income: float = 0.0
    net_income: float = 0.0
    individual_costs: float = 0.0
    individual_cost_items: list[dict[str, Any]] = field(default_factory=list)
    account_ids: list[str] = field(default_factory=list)
    # Month cycle: "calendar" or "salary"
    month_cycle: str = "calendar"
    # Expected salary day (1-31), used for salary-based cycle
    salary_day: int = 25
    # 3-month income average for bonus detection
    income_history: list[float] = field(default_factory=list)

    @property
    def income_average_3m(self) -> float:
        """3-month rolling average income."""
        recent = self.income_history[-3:] if self.income_history else []
        return sum(recent) / len(recent) if recent else 0.0


@dataclass
class SplitResult:
    """Result of a budget split calculation for one person."""

    person: str
    gross_income: float
    net_income: float
    income_ratio: float  # 0.0 - 1.0
    shared_costs_share: float
    individual_costs: float
    spielgeld: float  # Free budget after all deductions
    bonus_amount: float = 0.0  # Detected bonus (not in balance)
    # Pooled models only: this person's equal share of the pooled income that
    # remains after shared costs, before their own individual costs.
    remainder_share: float = 0.0

class HouseholdModel:
    """N-person household budget calculator.

    Calculates how shared costs are distributed across household
    members based on the selected split model.
    """

    def __init__(
        self,
        members: list[HouseholdMember] | None = None,
        split_mode: str = DEFAULT_SPLIT_MODEL,
        custom_ratios: dict[str, float] | None = None,
        remainder_mode: str = "none",
        category_overrides: dict[str, dict[str, float]] | None = None,
        bonus_threshold: float = 0.15,
        shared_cost_items: list[dict[str, Any]] | None = None,
    ) -> None:
        """Initialize the household model.

        Args:
            members: List of household members
            split_mode: "equal", "proportional", or "custom"
            custom_ratios: {person_name: percentage} for custom mode
            remainder_mode: "none" (each keeps own) or "equal_split"
            category_overrides: {category: {person: pct}} optional per-category split
            bonus_threshold: Income increase % to trigger bonus detection (default 15%)
            shared_cost_items: Default itemized shared costs ``[{category, amount}]``
                (plan sign: expense positive) used when ``calculate_split`` gets none
        """
        self.members = members or []
        self.split_mode = split_mode
        self.custom_ratios = custom_ratios or {}
        self.remainder_mode = remainder_mode
        self.category_overrides = category_overrides or {}
        self.bonus_threshold = bonus_threshold
        self.shared_cost_items = shared_cost_items

    def calculate_split(
        self,
        shared_costs: float,
        shared_cost_items: list[dict[str, Any]] | None = None,
    ) -> list[SplitResult]:
        """Calculate the budget split for all members.

        Args:
            shared_costs: Total shared fixed costs for the month
            shared_cost_items: Optional itemized shared costs with categories
                (plan sign: expense positive, a credit negative); defaults to
                the items the model was built with

        Returns:
            List of SplitResult, one per member
        """
        if not self.members:
            return []
        if shared_cost_items is None:
            shared_cost_items = self.shared_cost_items

        # Calculate income ratios
        ratios = self._calculate_ratios()

        # Detect bonuses and adjust incomes
        adjusted_incomes: dict[str, float] = {}
        bonuses: dict[str, float] = {}
        for member in self.members:
            bonus = self._detect_bonus(member)
            bonuses[member.name] = bonus
            adjusted_incomes[member.name] = member.net_income - bonus

        # The pooled model does not distribute shared costs by ratio at all —
        # it pools the net income FIRST, pays the shared costs out of the pool,
        # and only then splits what is left. Handle it before the ratio modes.
        if self.split_mode == SPLIT_MODEL_POOLED_EQUAL:
            return self._calculate_pooled_equal(shared_costs, adjusted_incomes, bonuses, ratios)

        # Calculate shared cost distribution
        if shared_cost_items and self.category_overrides:
            # Category-level split: apply per-category overrides
            cost_shares = self._calculate_category_split(shared_cost_items, ratios)
        else:
            # Global split: one ratio for all shared costs
            cost_shares = {m.name: shared_costs * ratios.get(m.name, 0) for m in self.members}

        # Build results
        results = []
        for member in self.members:
            share = cost_shares.get(member.name, 0)
            spielgeld = adjusted_incomes[member.name] - share - member.individual_costs
            results.append(
                SplitResult(
                    person=member.name,
                    gross_income=member.gross_income,
                    net_income=member.net_income,
                    income_ratio=ratios.get(member.name, 0),
                    shared_costs_share=round(share, 2),
                    individual_costs=member.individual_costs,
                    spielgeld=round(spielgeld, 2),
                    bonus_amount=round(bonuses[member.name], 2),
                )
            )

        # Apply remainder split if configured
        if self.remainder_mode == "equal_split":
            results = self._apply_equal_remainder(results)

        return results

    def shared_cost_ratios(self, shared_costs: float) -> dict[str, float]:
        """Each member's fraction of the shared costs, as :meth:`calculate_split` charges them.

        Unrounded, so it can be applied to another total of shared spending
        (the actual one of a year). Without shared costs to weight the category
        overrides by, the model's own ratios decide.
        """
        n = len(self.members)
        if not n:
            return {}
        if self.split_mode == SPLIT_MODEL_POOLED_EQUAL:
            return {m.name: 1.0 / n for m in self.members}
        ratios = self._calculate_ratios()
        if shared_costs > 0 and self.shared_cost_items and self.category_overrides:
            shares = self._calculate_category_split(self.shared_cost_items, ratios)
            return {name: share / shared_costs for name, share in shares.items()}
        return {m.name: ratios.get(m.name, 0.0) for m in self.members}

    def _calculate_pooled_equal(
        self,
        shared_costs: float,
        adjusted_incomes: dict[str, float],
        bonuses: dict[str, float],
        ratios: dict[str, float],
    ) -> list[SplitResult]:
        """The household spreadsheet's split model.

        ``rest_total       = pooled_net_income - shared_costs``
        ``remainder_share  = rest_total / n``
        ``spielgeld[P]     = remainder_share - individual_costs[P]``

        Two consequences that the ratio-based modes cannot reproduce:

        - a person with negative net income is carried by the pool instead of
          ending up with an absurd negative Spielgeld
        - the only difference between two persons' Spielgeld is their own
          individual costs

        ``remainder_mode`` is deliberately ignored here: the remainder is
        already split equally by definition, so applying it again would flatten
        the individual-cost differences that this model exists to preserve.
        """
        n = len(self.members)
        if not n:
            return []

        pooled_income = sum(adjusted_incomes.values())
        rest_total = pooled_income - shared_costs
        remainder_share = rest_total / n
        # Reported for transparency: everyone carries the same share of the
        # shared costs in this model.
        equal_cost_share = shared_costs / n

        return [
            SplitResult(
                person=member.name,
                gross_income=member.gross_income,
                net_income=member.net_income,
                income_ratio=ratios.get(member.name, 0.0),
                shared_costs_share=round(equal_cost_share, 2),
                individual_costs=member.individual_costs,
                spielgeld=round(remainder_share - member.individual_costs, 2),
                bonus_amount=round(bonuses.get(member.name, 0.0), 2),
                remainder_share=round(remainder_share, 2),
            )
            for member in self.members
        ]

    def _calculate_ratios(self) -> dict[str, float]:
        """Calculate split ratios based on the selected mode.

        For ``pooled_equal`` the returned ratio is the person's actual share of
        the pooled net income. It is informational only — the pooled model does
        not use it to distribute costs — and it may be negative or exceed 1.0
        when another person's net income is negative.
        """
        n = len(self.members)

        if self.split_mode == SPLIT_MODEL_POOLED_EQUAL:
            total = sum(m.net_income for m in self.members)
            if total == 0:
                return {m.name: 1.0 / n for m in self.members} if n else {}
            return {m.name: m.net_income / total for m in self.members}

        if self.split_mode == SPLIT_MODEL_EQUAL:
            return {m.name: 1.0 / n for m in self.members} if n else {}

        elif self.split_mode == SPLIT_MODEL_PROPORTIONAL:
            total_income = sum(max(m.net_income, 0) for m in self.members)
            if total_income <= 0:
                # Fallback to equal if no positive income
                return {m.name: 1.0 / n for m in self.members} if n else {}
            return {m.name: max(m.net_income, 0) / total_income for m in self.members}

        elif self.split_mode == SPLIT_MODEL_CUSTOM:
            # The shares of the current members, normalized to sum to 1.0. A
            # member without one (a person renamed or added since) makes the
            # whole set stale: equal shares, so no part of the cost goes to no one.
            shares = {m.name: self.custom_ratios.get(m.name) for m in self.members}
            values = [v for v in shares.values() if isinstance(v, int | float)]
            total = sum(values)
            if n and len(values) == n and min(values) >= 0 and total > 0:
                return {name: pct / total for name, pct in shares.items()}
            return {m.name: 1.0 / n for m in self.members} if n else {}

        # Fallback
        n = len(self.members)
        return {m.name: 1.0 / n for m in self.members} if n else {}

    def _calculate_category_split(
        self,
        cost_items: list[dict[str, Any]],
        default_ratios: dict[str, float],
    ) -> dict[str, float]:
        """Calculate per-category split with overrides.

        Amounts keep their sign (plan sign): a shared credit lowers the share
        like it lowers ``cost_shared``, so the shares still add up to it. An
        override whose members' shares do not add up to the whole (a stored
        row naming a person the household no longer has, after a plan import
        or a rename) is not applied: the model's ratios decide that category
        rather than part of its cost going to no one.
        """
        shares: dict[str, float] = {m.name: 0 for m in self.members}

        for item in cost_items:
            category = item.get("category", "other")
            amount = float(item.get("amount", 0))

            # Use category override if available, else default ratios
            ratios = self.category_overrides.get(category, default_ratios)
            covered = sum(ratios.get(m.name, 0) for m in self.members)
            if abs(covered - 1) > OVERRIDE_TOLERANCE / 100:
                ratios = default_ratios

            for member in self.members:
                ratio = ratios.get(member.name, 0)
                shares[member.name] += amount * ratio

        return shares

    def _detect_bonus(self, member: HouseholdMember) -> float:
        """Detect if current income contains a bonus.

        Returns the bonus amount (excess over average) or 0.
        Bonus = income that is ≥ threshold% above 3-month average.
        """
        avg = member.income_average_3m
        if avg <= 0 or member.net_income <= 0:
            return 0.0

        increase_pct = (member.net_income - avg) / avg
        if increase_pct >= self.bonus_threshold:
            bonus = member.net_income - avg
            _LOGGER.info(
                "Bonus detected for %s: %.2f EUR (%.0f%% above average)",
                member.name,
                bonus,
                increase_pct * 100,
            )
            return bonus
        return 0.0

    @staticmethod
    def _apply_equal_remainder(
        results: list[SplitResult],
    ) -> list[SplitResult]:
        """Redistribute Spielgeld equally across all members."""
        total_spielgeld = sum(r.spielgeld for r in results)
        equal_share = total_spielgeld / len(results) if results else 0

        for r in results:
            r.spielgeld = round(equal_share, 2)

        return results

    def to_dict(self) -> dict[str, Any]:
        """Serialize the model configuration (no financial data)."""
        return {
            "split_mode": self.split_mode,
            "custom_ratios": self.custom_ratios,
            "remainder_mode": self.remainder_mode,
            "category_overrides": self.category_overrides,
            "bonus_threshold": self.bonus_threshold,
            "member_count": len(self.members),
            "members": [
                {
                    "name": m.name,
                    "month_cycle": m.month_cycle,
                    "salary_day": m.salary_day,
                    "account_count": len(m.account_ids),
                }
                for m in self.members
            ],
        }


def configured_split_model(options: Any) -> str:
    """The split model the entry options select (one rule: engine, select entity, cards)."""
    model = (options or {}).get("split_model")
    return model if model in SPLIT_MODELS else DEFAULT_SPLIT_MODEL


def model_from_plan(
    plan: Any,
    month: int,
    year: int,
    split_mode: str = DEFAULT_SPLIT_MODEL,
    remainder_mode: str = "none",
    custom_ratios: dict[str, float] | None = None,
    category_overrides: dict[str, dict[str, float]] | None = None,
) -> tuple[HouseholdModel, float]:
    """Build a household model from a :class:`~.budget_plan.BudgetPlan`.

    This is the bridge between the PLAN side (what the household budgeted) and
    the split engine. Income and individual costs come from the plan's own
    per-person figures rather than being inferred from which account a debit
    happened to land on.

    Returns the model plus the month's net shared costs, ready to pass to
    :meth:`HouseholdModel.calculate_split`. The model carries the month's
    shared positions as its default cost items, so a category override
    (``category_overrides``, fractions per person) applies without the caller
    passing them.
    """
    members = [
        HouseholdMember(
            name=person,
            gross_income=plan.income[person].deposit if person in plan.income else 0.0,
            net_income=plan.income_net(person),
            individual_costs=plan.cost_individual(person, month, year),
            individual_cost_items=[
                p.to_dict() for p in plan.positions_for(person) if p.is_active(month, year)
            ],
        )
        for person in plan.persons
    ]

    model = HouseholdModel(
        members=members,
        split_mode=split_mode,
        remainder_mode=remainder_mode,
        custom_ratios=custom_ratios or {},
        category_overrides=category_overrides or {},
        shared_cost_items=[
            {"category": p.category, "amount": p.effective_amount(month, year)}
            for p in plan.positions_for(OWNER_SHARED)
            if p.is_active(month, year)
        ],
    )
    return model, plan.cost_shared(month, year)


def split_model(
    plan: Any, month: int, year: int, split_options: tuple | None
) -> tuple[HouseholdModel, float]:
    """The configured split model of that plan month and its planned shared costs.

    ``split_options`` is the manager's ``(split_mode, remainder_mode, ratios,
    category overrides)``; the 4th value is optional, ``None`` = the defaults.
    """
    opts = tuple(split_options or (DEFAULT_SPLIT_MODEL, "none", {}))
    mode, remainder, ratios = opts[:3]
    return model_from_plan(
        plan, month, year, split_mode=mode, remainder_mode=remainder, custom_ratios=ratios,
        category_overrides=opts[3] if len(opts) > 3 else {},
    )


def plan_split(
    plan: Any, month: int, year: int, split_options: tuple | None
) -> dict[str, SplitResult]:
    """The plan's split of that month, keyed by person (the configured model)."""
    model, shared = split_model(plan, month, year, split_options)
    return {r.person: r for r in model.calculate_split(shared)}


def shared_share(
    plan: Any | None,
    person: str | None,
    persons_seen: list[str],
    split_options: tuple | None,
    month: int,
    year: int,
) -> float:
    """The person's part (0..1) of that month's shared spending.

    The one rule behind "a person's income also pays their part of the shared
    costs" (year view, review, savings goals). The configured split model
    decides, as on the split card; without a plan everyone in ``persons_seen``
    carries the same part.
    """
    equal = 1 / len(persons_seen) if person in persons_seen else 0.0
    if plan is None or plan.is_empty() or not plan.persons:
        return equal
    try:
        model, shared = split_model(plan, month, year, split_options)
        return model.shared_cost_ratios(shared).get(person or "", 0.0)
    except Exception:  # noqa: BLE001 - a broken split must not break a view
        return equal


OVERRIDE_TOLERANCE = 0.01  # percentage points a category's shares may miss 100 by


def _clean_shares(shares: dict[Any, Any], persons: list[str], label: str) -> dict[str, float]:
    """``{person: pct}`` with known persons, values 0-100 and a total of 100 (±0.01)."""
    clean: dict[str, float] = {}
    for person, pct in shares.items():
        if person not in persons:
            raise ValueError(f"{label}: unknown person")
        if isinstance(pct, bool) or not isinstance(pct, int | float) or not 0 <= pct <= 100:
            raise ValueError(f"{label}: share must be 0-100")
        clean[person] = round(float(pct), 2)
    if abs(sum(clean.values()) - 100) > OVERRIDE_TOLERANCE:
        raise ValueError(f"{label}: shares must add up to 100")
    return clean


def validate_custom_ratios(raw: Any, persons: list[str]) -> dict[str, float]:
    """``{person: pct}`` of the ``custom`` split model as stored in the entry options.

    Every person the split pays needs a share (0 is one); ``{}`` clears the
    shares, so the model splits equally. Raises ``ValueError`` with a short reason.
    """
    if not isinstance(raw, dict):
        raise ValueError("custom_ratios must be an object")
    if not raw:
        return {}
    clean = _clean_shares(raw, persons, "custom_ratios")
    if set(clean) != set(persons):
        raise ValueError("custom_ratios: every person needs a share")
    return clean


def validate_category_overrides(raw: Any, persons: list[str]) -> dict[str, dict[str, float]]:
    """``{life_area: {person: pct}}`` as stored in the entry options.

    Keys must be life areas, persons must be known, every value 0-100 and each
    category's shares must add up to 100 (±0.01). An empty mapping for a
    category drops it. Raises ``ValueError`` with a short reason.
    """
    from .life_areas import LIFE_AREAS

    if not isinstance(raw, dict):
        raise ValueError("category_overrides must be an object")
    out: dict[str, dict[str, float]] = {}
    for category, shares in raw.items():
        if category not in LIFE_AREAS:
            raise ValueError(f"unknown category {category}")
        if not isinstance(shares, dict):
            raise ValueError(f"{category}: shares must be an object")
        if not shares:
            continue
        out[category] = _clean_shares(shares, persons, category)
    return out


def override_fractions(stored: Any) -> dict[str, dict[str, float]]:
    """Stored percentages -> the fractions :class:`HouseholdModel` multiplies by.

    Tolerant of a hand-edited option: anything malformed is skipped.
    """
    out: dict[str, dict[str, float]] = {}
    if not isinstance(stored, dict):
        return out
    for category, shares in stored.items():
        if not isinstance(shares, dict):
            continue
        row = {
            str(p): float(v) / 100
            for p, v in shares.items()
            if isinstance(v, int | float) and not isinstance(v, bool)
        }
        if row:
            out[str(category)] = row
    return out
