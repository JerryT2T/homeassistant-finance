"""Exception notifications and the weekly digest.

Rhythm (product concept): the integration speaks only when something is off,
plus one calm digest per calendar week. Detection is pure (``detect_*``);
delivery (``async_after_refresh``) runs after the scheduled daily refresh and
after every user-triggered import (button, service, "Neu importieren") - it
reads the cache the fetch just wrote, never the bank, and never from a poll.

Exceptions
----------
* ``large_debit``     a debit above ``factor`` x the merchant's median, or above
                      an absolute threshold
* ``double_charge``   same merchant + amount twice within 3 days
* ``missing_salary``  a salary past its expected cycle date by more than the
                      ±5-day salary tolerance
* ``consent_expiring`` a bank consent that is expiring/expired (the repair issue
                      from ``manager/_banks.py`` stays the fix path)
* ``pot_shortfall``   the reserve pots on an account add up to more than its
                      real balance (``pots.pot_coverage``); ``amount`` is the
                      top-up. Once per account, cycle and top-up (10 EUR steps)

Contract events: ``finance_dashboard_notice_due`` (deadline within 30 days)
and ``finance_dashboard_recurring_detected`` (a newly confirmed series, once
per series) fire from the same contract pass (``contracts.async_fire_contract_events``).

Delivery
--------
* HA event ``finance_dashboard_exception``. Payload: ``kind``, ``person``
  (owner or ``"shared"``), ``merchant`` (display name), ``amount`` (rounded,
  allowed because ``events.py`` events carry amounts too), ``date``. Never an
  IBAN or account number.
* ``persistent_notification`` is visible to every HA user, so it is generic:
  kind + person, and the merchant only for shared items.
* Each exception is delivered once (hashed id in the wizard store, pruned).

Budget limits: ``finance_dashboard_budget_exceeded`` (``budget_limits.py``) is
checked first, also with notifications off, because it is an automation
trigger; once per category per cycle, deduped in the same store.

Digest: ``finance_dashboard_weekly_digest`` event + persistent notification,
once per ISO week; household level only (cycle status, top category changes
week over week, open questions).
"""

from __future__ import annotations

import hashlib
import logging
from collections import defaultdict
from datetime import date, datetime, timedelta
from statistics import median
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .budget_limits import async_check_budget_limits
from .const import CATEGORY_TRANSFERS, DOMAIN
from .counted import counted_transactions
from .cycle import (
    SALARY_AMOUNT_RATIO,
    SALARY_TOLERANCE_DAYS,
    salary_level,
    salary_starts,
    typical_length,
)
from .household_summary import person_incomes
from .life_areas import is_income
from .setup_wizard import (
    amount_of,
    async_load_state,
    async_save_state,
    day_of,
    iso_week,
    person_payday,
    tx_owner,
)
from .tx_dates import effective_date_str

_LOGGER = logging.getLogger(__name__)

EVENT_EXCEPTION = f"{DOMAIN}_exception"
EVENT_WEEKLY_DIGEST = f"{DOMAIN}_weekly_digest"

LOOKBACK_DAYS = 7  # only transactions this fresh can raise an exception
DOUBLE_CHARGE_DAYS = 3
SALARY_MIN_EVENTS = 3  # salary events before a rhythm is trusted
SALARY_STALE_DAYS = 31  # a missed salary is reported within one cycle only
MIN_MERCHANT_HISTORY = 3
NOTIFIED_RETENTION_DAYS = 60


def merchant_of(tx: dict[str, Any]) -> str:
    """Display name of the counterparty (debit: creditor)."""
    name = tx.get("creditorName") if amount_of(tx) < 0 else tx.get("debtorName")
    name = name or tx.get("creditorName") or tx.get("debtorName") or ""
    return str(name).strip()


def _tx_id(tx: dict[str, Any]) -> str:
    base = str(tx.get("_ledger_id") or "") or "|".join(
        str(x)
        for x in (
            tx.get("_account_key"),
            effective_date_str(tx),
            tx.get("transactionAmount"),
            merchant_of(tx),
            str(tx.get("remittanceInformationUnstructured") or "")[:30],
        )
    )
    return hashlib.sha1(base.encode()).hexdigest()[:16]  # noqa: S324 - dedupe key only


def _exc(kind: str, ident: str, tx_owner_: str, merchant: str, amount: float, day: date) -> dict:
    key = hashlib.sha1(f"{kind}:{ident}".encode()).hexdigest()[:20]  # noqa: S324
    return {
        "id": key,
        "kind": kind,
        "person": tx_owner_,
        "merchant": merchant,
        "amount": round(abs(amount), 2),
        "date": day.isoformat(),
    }


def _debits(transactions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        t
        for t in transactions
        if amount_of(t) < 0
        and t.get("_status", "booked") == "booked"
        and t.get("category") != CATEGORY_TRANSFERS
        and not is_income(t.get("category"))
        and merchant_of(t)
        and day_of(t) is not None
    ]


def detect_large_debits(
    transactions: list[dict[str, Any]], today: date, factor: float, threshold: float
) -> list[dict[str, Any]]:
    debits = _debits(transactions)
    history: dict[str, list[float]] = defaultdict(list)
    for t in debits:
        history[merchant_of(t).lower()].append(-amount_of(t))
    out = []
    for t in debits:
        day = day_of(t)
        if day is None or (today - day).days > LOOKBACK_DAYS or day > today:
            continue
        amount = -amount_of(t)
        past = list(history[merchant_of(t).lower()])
        past.remove(amount)  # the transaction itself is not its own baseline
        relative = len(past) >= MIN_MERCHANT_HISTORY and amount > factor * median(past)
        absolute = threshold > 0 and amount > threshold
        if relative or absolute:
            out.append(_exc("large_debit", _tx_id(t), tx_owner(t), merchant_of(t), amount, day))
    return out


def detect_double_charges(transactions: list[dict[str, Any]], today: date) -> list[dict[str, Any]]:
    groups: dict[tuple[str, float], list[tuple[date, dict[str, Any]]]] = defaultdict(list)
    for t in _debits(transactions):
        day = day_of(t)
        groups[(merchant_of(t).lower(), round(amount_of(t), 2))].append((day, t))
    out = []
    for items in groups.values():
        items.sort(key=lambda x: x[0])
        for (d1, _), (d2, t2) in zip(items, items[1:], strict=False):
            if 0 <= (d2 - d1).days <= DOUBLE_CHARGE_DAYS and 0 <= (today - d2).days <= LOOKBACK_DAYS:
                out.append(
                    _exc("double_charge", _tx_id(t2), tx_owner(t2), merchant_of(t2),
                         amount_of(t2), d2)
                )
    return out


def _due_in_month(day: int, ref: date) -> date:
    import calendar

    return date(ref.year, ref.month, min(day, calendar.monthrange(ref.year, ref.month)[1]))


def _next_payday(day: int, earliest: date) -> date:
    """First date on the confirmed payday ``day`` on or after ``earliest``."""
    due = _due_in_month(day, earliest)
    if due < earliest:
        due = _due_in_month(day, (earliest.replace(day=1) + timedelta(days=32)).replace(day=1))
    return due


def _due_after(last: date, rhythm: timedelta, payday: int | None) -> date:
    """The salary due one cycle after ``last``.

    A payday confirmed in the setup wizard pins the day: the first such
    payday a cycle (less the ±5-day tolerance) after ``last``, so a salary
    paid early before a weekend does not skip a month.
    """
    if payday:
        return _next_payday(payday, last + rhythm - timedelta(days=SALARY_TOLERANCE_DAYS))
    return last + rhythm


def _expected_salary(
    rows: list[tuple], starts: list[date], payday: int | None, today: date
) -> date:
    """When the next salary is due, from the person's income cycle.

    The rhythm is the typical length between salary events (monthly,
    4-weekly, ...). A salary paid more than a few days early (before
    Christmas, say) lands too soon after the last one to be a salary event of
    its own, so ``salary_starts`` drops it. A salary-sized credit in the
    second half of the running cycle therefore counts as that cycle's salary,
    and the next one is due a cycle later.
    """
    rhythm = timedelta(days=typical_length(starts))
    due = _due_after(starts[-1], rhythm, payday)
    floor = salary_level(rows) * SALARY_AMOUNT_RATIO
    since = max(starts[-1] + timedelta(days=SALARY_TOLERANCE_DAYS), due - rhythm // 2)
    if any(since < row[0] <= today and float(row[1]) >= floor for row in rows):
        return _due_after(due, rhythm, payday)
    return due


def _salary_payer(transactions: list[dict[str, Any]], name: str, start: date) -> str:
    """Display name of who paid the person's last salary ("" when unknown)."""
    paid = [
        t
        for t in transactions
        if tx_owner(t) == name
        and amount_of(t) > 0
        and (d := day_of(t)) is not None
        and 0 <= (d - start).days <= SALARY_TOLERANCE_DAYS
    ]
    return merchant_of(max(paid, key=amount_of)) if paid else ""


def detect_missing_salary(
    transactions: list[dict[str, Any]], persons: list[dict[str, Any]], today: date
) -> list[dict[str, Any]]:
    """A person's salary that is past its expected date plus the cycle tolerance.

    Reads the same salary events as every cycle view (``cycle.salary_starts``
    over ``household_summary.person_incomes``), so a weekend shift, a varying
    amount or a 4-weekly rhythm is judged like the home screen judges it.
    """
    incomes = person_incomes(transactions)
    out = []
    for p in persons:
        name = str(p.get("name") or "")
        rows = incomes.get(name) or []
        starts = salary_starts(rows)
        if len(starts) < SALARY_MIN_EVENTS:
            continue  # no rhythm yet: nothing can be overdue
        due = _expected_salary(rows, starts, person_payday(p), today)
        late = (today - due).days
        # Past the tolerance, and only for one cycle: an older miss is no news
        # and must not come back once its dedupe entry is pruned.
        if not SALARY_TOLERANCE_DAYS < late <= SALARY_STALE_DAYS:
            continue
        merchant = _salary_payer(transactions, name, starts[-1])
        out.append(
            _exc("missing_salary", f"{name}:{due.isoformat()}", name, merchant,
                 salary_level(rows), due)
        )
    return out


def detect_all(
    transactions: list[dict[str, Any]],
    persons: list[dict[str, Any]],
    today: date,
    settings: dict[str, Any],
) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if settings.get("large_debit"):
        found += detect_large_debits(
            transactions, today,
            float(settings["large_debit_factor"]), float(settings["large_debit_threshold"]),
        )
    if settings.get("double_charge"):
        found += detect_double_charges(transactions, today)
    if settings.get("missing_salary"):
        found += detect_missing_salary(transactions, persons, today)
    return found


SHORTFALL_STEP = 10  # EUR: the top-up is rounded to this before it becomes part of the id


def detect_pot_shortfall(
    coverage: dict[str, Any],
    accounts: list[dict[str, Any]],
    cycle_start: date,
    today: date,
) -> list[dict[str, Any]]:
    """Accounts whose reserve pots are not covered by the real balance.

    ``coverage`` is :func:`pots.pot_coverage`. The id holds the account, the
    cycle and the top-up rounded to ``SHORTFALL_STEP``: the same gap is
    reported once per cycle, a clearly larger one again. No account name in
    the exception - the persistent notification is visible to every user.
    """
    from .account_identity import account_key

    owner_of = {
        account_key(a): (
            "shared"
            if a.get("type") == "shared"
            else str(a.get("person") or "") or "shared"
        )
        for a in accounts
    }
    out = []
    for row in coverage.get("accounts") or []:
        top_up = float(row.get("top_up") or 0)
        if row.get("status") != "shortfall" or top_up <= 0:
            continue
        key = str(row.get("account_key") or "")
        step = round(top_up / SHORTFALL_STEP) * SHORTFALL_STEP
        out.append(
            _exc("pot_shortfall", f"{key}:{cycle_start.isoformat()}:{step}",
                 owner_of.get(key, "shared"), "", top_up, today)
        )
    return out


def consent_exceptions(banks: list[dict[str, Any]], today: date) -> list[dict[str, Any]]:
    out = []
    for b in banks:
        state = b.get("consent_state")
        if state in ("expiring", "expired"):
            valid = str(b.get("consent_valid_until") or "")[:10]
            out.append(
                {
                    "id": hashlib.sha1(f"consent:{b.get('bank_id')}:{state}:{valid}".encode())  # noqa: S324
                    .hexdigest()[:20],
                    "kind": f"consent_{state}",
                    "person": "shared",
                    "merchant": str(b.get("title") or ""),
                    "amount": None,
                    "date": today.isoformat(),
                }
            )
    return out


_CATEGORY_DE = {
    "housing_cold": "Wohnen kalt", "housing_warm": "Wohnen warm",
    "groceries": "Lebensmittel & Haushalt", "mobility": "Mobilität",
    "health": "Gesundheit & Absicherung", "leisure": "Freizeit",
    "media": "Medien & Kommunikation", "finance": "Finanzen & Verpflichtungen",
    "income_work": "Einkommen Arbeit", "income_state": "Einkommen Staat",
    "income_capital": "Kapitalerträge", "income_refund": "Erstattungen",
    "income_private": "Einnahmen privat", "transfers": "Umbuchungen", "other": "Sonstiges",
}
_KIND_DE = {
    "large_debit": "ungewöhnlich hohe Abbuchung",
    "double_charge": "mögliche Doppelbuchung",
    "missing_salary": "erwartetes Gehalt fehlt",
    "consent_expiring": "Bankzugang läuft bald ab",
    "consent_expired": "Bankzugang abgelaufen",
    "pot_shortfall": "Rücklagen sind auf dem Konto nicht gedeckt",
}


def build_digest(
    transactions: list[dict[str, Any]], today: date, home: dict[str, Any] | None
) -> dict[str, Any]:
    """Household-level weekly summary: status, top category changes, open questions."""
    this_start = today - timedelta(days=6)
    prev_start, prev_end = today - timedelta(days=13), today - timedelta(days=7)
    cur: dict[str, float] = defaultdict(float)
    prev: dict[str, float] = defaultdict(float)
    for t in _debits(transactions):
        day = day_of(t)
        cat = str(t.get("category") or "other")
        if this_start <= day <= today:
            cur[cat] += -amount_of(t)
        elif prev_start <= day <= prev_end:
            prev[cat] += -amount_of(t)
    changes = sorted(
        ({"category": c, "delta": round(cur[c] - prev[c], 2)} for c in set(cur) | set(prev)),
        key=lambda x: abs(x["delta"]),
        reverse=True,
    )[:3]
    home = home or {}
    status = home.get("status", "unknown")
    questions = int(home.get("questions_open") or 0)
    status_de = {"good": "passt", "near": "knapp", "over": "drüber"}.get(status, status)
    lines = [f"Zyklus: {status_de}."]
    if "remaining" in home:
        lines.append(f"Noch frei in diesem Zyklus: {home['remaining']:.0f} €.")
    for c in changes:
        label = _CATEGORY_DE.get(c["category"], c["category"])
        lines.append(f"{label}: {c['delta']:+.0f} € zur Vorwoche.")
    lines.append(f"Offene Fragen: {questions}.")
    return {
        "week": iso_week(today),
        "status": status,
        "top_changes": changes,
        "questions_open": questions,
        "text": " ".join(lines),
    }


# ---------------------------------------------------------------------------
# Delivery
# ---------------------------------------------------------------------------


def _persistent(hass: HomeAssistant, notification_id: str, title: str, message: str) -> None:
    from homeassistant.components import persistent_notification

    persistent_notification.async_create(
        hass, message, title=title, notification_id=f"{DOMAIN}_{notification_id}"
    )


def deliver_exception(hass: HomeAssistant, exc: dict[str, Any]) -> None:
    payload = {k: v for k, v in exc.items() if k != "id" and v is not None}
    hass.bus.async_fire(EVENT_EXCEPTION, payload)
    who = exc["person"] if exc["person"] != "shared" else "den Haushalt"
    detail = f" ({exc['merchant']})" if exc["person"] == "shared" and exc["merchant"] else ""
    _persistent(
        hass,
        exc["id"],
        "Finance",
        f"Bitte kurz ansehen für {who}: {_KIND_DE.get(exc['kind'], exc['kind'].replace('_', ' '))}{detail}.",
    )


def _pot_shortfalls(
    manager: Any, transactions: list[dict[str, Any]], today: date
) -> list[dict[str, Any]]:
    """Pot coverage from the cached balances, as the reserves card computes it."""
    from .household_summary import cycle_windows
    from .pots import pot_coverage

    pots = getattr(manager, "pots", None) or []
    if not pots:
        return []
    accounts = getattr(manager, "_accounts", None) or []
    coverage = pot_coverage(pots, accounts, manager.get_cached_balances())
    booked = [t for t in transactions if t.get("_status", "booked") == "booked"]
    window = cycle_windows(booked, today, manager.persons)[0][0]
    return detect_pot_shortfall(coverage, accounts, window[0] if window else today, today)


async def async_after_refresh(hass: HomeAssistant, manager: Any, now: datetime | None = None) -> None:
    """Run exception checks + the weekly digest. Cache only; never raises."""
    try:
        await _run(hass, manager, now)
    except Exception:  # noqa: BLE001 - notifications must never break a refresh
        _LOGGER.exception("Exception notification run failed")


async def _run(hass: HomeAssistant, manager: Any, now: datetime | None) -> None:
    if getattr(manager, "demo_mode", False):
        return
    state = await async_load_state(hass)
    now = now or dt_util.now()
    today = now.date()
    cutoff = (today - timedelta(days=NOTIFIED_RETENTION_DAYS)).isoformat()
    notified = {k: v for k, v in state["notified"].items() if str(v) >= cutoff}
    state["notified"] = notified

    # Automation trigger, not an in-app notification: runs with notifications off.
    budget_fired = False
    try:
        budget_fired = await async_check_budget_limits(hass, manager, notified, today)
    except Exception:  # noqa: BLE001 - a broken limit must not stop the exceptions
        _LOGGER.exception("Budget limit check failed")

    settings = state["notifications"]
    if not settings.get("enabled"):
        if budget_fired:
            await async_save_state(hass, state)
        return
    transactions = counted_transactions(
        manager._transactions,  # noqa: SLF001
        getattr(manager, "_accounts", None) or [],
        include_pending=True,
    )
    found = detect_all(transactions, manager.persons, today, settings)
    if settings.get("consent_expiring"):
        found += consent_exceptions(manager.get_bank_status(), today)
    if settings.get("pot_shortfall"):
        try:
            found += _pot_shortfalls(manager, transactions, today)
        except Exception:  # noqa: BLE001 - a coverage gap must not stop the other checks
            _LOGGER.exception("Pot coverage check failed")

    for exc in found:
        if exc["id"] in notified:
            continue
        deliver_exception(hass, exc)
        notified[exc["id"]] = today.isoformat()

    # Contract notice deadlines ≤30 days away (once per deadline) and newly
    # confirmed recurring series (once per series), from one contract pass.
    from .contracts import async_fire_contract_events, own_account_names

    accounts = getattr(manager, "_accounts", []) or []
    try:
        await async_fire_contract_events(
            hass,
            counted_transactions(manager._transactions, accounts),  # noqa: SLF001
            own_names=own_account_names(accounts),
        )
    except Exception:  # noqa: BLE001 - a contract-store problem must not stop the digest
        _LOGGER.exception("Contract events failed")

    week = iso_week(today)
    if settings.get("digest_enabled") and state["last_digest_week"] != week:
        home = None
        try:
            home = manager.get_home(person=None, view="household", horizon="cycle")
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Digest without home payload", exc_info=True)
        digest = build_digest(transactions, today, home)
        hass.bus.async_fire(EVENT_WEEKLY_DIGEST, digest)
        _persistent(hass, f"digest_{week}", "Finance – Wochenüberblick", digest["text"])
        state["last_digest_week"] = week
    await async_save_state(hass, state)
