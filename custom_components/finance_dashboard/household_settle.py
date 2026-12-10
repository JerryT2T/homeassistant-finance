"""Settlement between the persons and the household (F1).

Money moves between a person and the household whenever the payer and the
owner differ:

* **personal spend paid from a household account** -> the person *owes* the
  household that amount;
* **household spend paid from a personal account** ({P} or {P,H}) -> the
  household *owes* the person that amount.

One counting rule: ``txs`` are the counted, netted bookings
(``counted.counted_transactions`` -> ``counted.net_counted``), dated through
``tx_dates``; a refund comes out as a negative spend and nets itself. A refund
that landed on another account than the bill it repays (``counted.refund_flows``)
is settled by cash position: whoever holds the money owes it to whoever paid. The
owner of each booking is the one chain (``Classifier.classify_detail`` ->
``ownership.resolve_owner_detail``), so what the review shows and what is
settled can never disagree. A person's expense paid from *another* person's
account is not settled here (no household in between). Pure; no I/O.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from .const import OWNER_SHARED
from .counted import amount_of, is_income_line
from .household_summary import Classifier
from .ownership import KIND_HOUSEHOLD, KIND_OPEN, OWNER_OPEN, tx_kind
from .tx_dates import effective_day


def settlement_balances(
    txs: list[dict[str, Any]],
    clf: Classifier,
    window: tuple[date, date] | None = None,
    flows: list[tuple[dict[str, Any], dict[str, Any], float]] | tuple[()] = (),
) -> dict[str, dict[str, float]]:
    """Per person ``{owes_household, household_owes, net}`` (euro, 2 decimals).

    ``net`` > 0: the person owes the household; ``net`` < 0: the household
    owes the person. ``window`` (inclusive) limits the bookings, e.g. a cycle
    from ``household_summary.cycle_windows``; ``None`` takes all of ``txs``.

    ``flows`` (``counted.refund_flows`` of the same bookings before netting):
    each refund part adds the money back where the bill was paid and takes it
    off where it arrived, for the bill's owner and on the bill's day. On one
    account the two cancel out. The refund itself is never classified (its
    payer is an insurer).
    """
    out: dict[str, dict[str, float]] = {}

    def row(person: str) -> dict[str, float]:
        return out.setdefault(person, {"owes_household": 0.0, "household_owes": 0.0, "net": 0.0})

    def in_window(day: date | None) -> bool:
        return day is not None and (window is None or window[0] <= day <= window[1])

    def book(kind: str, payer: str, owner: str, spent: float) -> None:
        if kind == KIND_HOUSEHOLD:
            if owner != OWNER_SHARED:  # someone's own spend from the joint account
                row(owner)["owes_household"] += spent
        elif owner == OWNER_SHARED and payer:  # the household's spend from a personal account
            row(payer)["household_owes"] += spent

    for tx in txs:
        day = effective_day(tx)
        if not in_window(day) or is_income_line(tx):
            continue
        kind = tx_kind(tx)
        if kind == KIND_OPEN:
            continue
        owner = clf.classify_detail(tx, day)[0]
        if owner != OWNER_OPEN:
            book(kind, str(tx.get("_account_person") or ""), owner, -amount_of(tx))

    booked = set(out)
    for expense, refund, amount in flows:
        day = effective_day(expense)
        kinds = tx_kind(expense), tx_kind(refund)
        if not in_window(day) or KIND_OPEN in kinds:
            continue
        owner = clf.classify_detail(expense, day)[0]
        if owner == OWNER_OPEN:
            continue
        book(kinds[0], str(expense.get("_account_person") or ""), owner, amount)
        book(kinds[1], str(refund.get("_account_person") or ""), owner, -amount)

    for vals in out.values():
        # + 0.0: a pair that cancelled out must not leave a "-0.0"
        vals["owes_household"] = round(vals["owes_household"], 2) + 0.0
        vals["household_owes"] = round(vals["household_owes"], 2) + 0.0
        vals["net"] = round(vals["owes_household"] - vals["household_owes"], 2) + 0.0
    # A refund on the bill's own account changes nothing, so it adds no empty row.
    return {p: vals for p, vals in out.items() if p in booked or any(vals.values())}
