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
* ``price_increase``  a confirmed contract whose price rose after a steady
                      price (``recurring`` price step, the same rule as the
                      price question), at most 35 days ago; once per new price.
                      Says when a special termination is possible
* ``projected_shortfall`` the cycle's spend pots will end over budget:
                      spent + daily allowance x days left + known debits still
                      to come in those pots (home ``projection``), by at least
                      5 % of the budget and 20 EUR, from day 4 of the cycle.
                      Household (shared pots) and each person; once per scope
                      and cycle

Contract events: ``finance_dashboard_notice_due`` (deadline within 30 days)
and ``finance_dashboard_recurring_detected`` (a newly confirmed series, once
per series) fire from the same contract pass (``contracts.async_fire_contract_events``).
Like the budget limits they are automation triggers: they fire with in-app
notifications off, and the contract store keeps their markers.

Delivery
--------
* HA event ``finance_dashboard_exception``. Payload: ``kind``, ``person``
  (owner, ``"shared"`` or ``""`` while nobody is assigned), ``merchant``
  (display name), ``amount`` (rounded, allowed because ``events.py`` events carry amounts too), ``date``. Never an
  IBAN or account number.
* ``persistent_notification`` is visible to every HA user, so it is generic:
  kind + person, and the merchant only for shared items - by the booking's own
  owner (``plan_match.resolve_owner``), not the account's. Its text follows the
  Home Assistant language (de, else en).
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
from collections.abc import Callable
from datetime import date, datetime, timedelta
from statistics import median
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .budget_limits import async_check_budget_limits
from .const import CATEGORY_TRANSFERS, DOMAIN
from .counted import counted_transactions, is_income_line, net_counted
from .cycle import (
    SALARY_AMOUNT_RATIO,
    SALARY_TOLERANCE_DAYS,
    salary_level,
    salary_starts,
    typical_length,
)
from .entity import home_currency
from .household_summary import owner_lookup, person_incomes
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
PRICE_NOTICE_DAYS = 35  # below NOTIFIED_RETENTION_DAYS: a pruned id cannot come back
SHORTFALL_MIN_ELAPSED_DAYS = 3  # the first days of a cycle say nothing yet
SHORTFALL_MIN_SHARE = 0.05  # of the scope's cycle budget ...
SHORTFALL_MIN_GAP = 20.0  # ... and at least this many EUR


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


def _owner_resolver(manager: Any) -> Callable[[dict[str, Any]], str]:
    """``tx -> owner`` from the one chain: ``"shared"``, a person or ``""`` (open).

    With the manager's plan when it has one; without it the booking's own
    corrections, rules and account still decide.
    """
    lookup = owner_lookup(manager)
    return lambda tx: str(lookup(tx)["owner"])


def detect_large_debits(
    transactions: list[dict[str, Any]],
    today: date,
    factor: float,
    threshold: float,
    owner_of: Callable[[dict[str, Any]], str] | None = None,
) -> list[dict[str, Any]]:
    owner_of = owner_of or _owner_resolver(None)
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
            out.append(_exc("large_debit", _tx_id(t), owner_of(t), merchant_of(t), amount, day))
    return out


def detect_double_charges(
    transactions: list[dict[str, Any]],
    today: date,
    owner_of: Callable[[dict[str, Any]], str] | None = None,
) -> list[dict[str, Any]]:
    owner_of = owner_of or _owner_resolver(None)
    groups: dict[tuple[str, float], list[tuple[date, dict[str, Any]]]] = defaultdict(list)
    for t in _debits(transactions):
        day = day_of(t)
        groups[(merchant_of(t).lower(), round(amount_of(t), 2))].append((day, t))
    out = []
    for items in groups.values():
        items.sort(key=lambda x: x[0])
        for (d1, t1), (d2, t2) in zip(items, items[1:], strict=False):
            if 0 <= (d2 - d1).days <= DOUBLE_CHARGE_DAYS and 0 <= (today - d2).days <= LOOKBACK_DAYS:
                owner = owner_of(t2)
                if owner == "shared":
                    # one private booking of the pair keeps the merchant private
                    owner = owner_of(t1)
                out.append(
                    _exc("double_charge", _tx_id(t2), owner, merchant_of(t2), amount_of(t2), d2)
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
    owner_of: Callable[[dict[str, Any]], str] | None = None,
) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if settings.get("large_debit"):
        found += detect_large_debits(
            transactions, today,
            float(settings["large_debit_factor"]), float(settings["large_debit_threshold"]),
            owner_of,
        )
    if settings.get("double_charge"):
        found += detect_double_charges(transactions, today, owner_of)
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


def detect_price_increases(
    contracts: list[dict[str, Any]], today: date
) -> list[dict[str, Any]]:
    """Confirmed outgoing contracts whose price just went up.

    ``contracts`` are :func:`contracts.build_contracts` items. A price step
    counts only when the contracts page would ask about it too
    (``questions.price_rise_open``: the last payment differs after a steady
    price, or rises again on a contract paid by the quarter or year, nobody answered it yet, the amount is not fixed by the user), so
    amounts that always vary never raise it; nor does one doubled or catch-up
    instalment (``recurring.is_catch_up``) until that price is paid again.
    The id holds the series and the new price: a second increase is news again.
    """
    from .questions import price_rise_open

    out = []
    for c in contracts:
        pc = c.get("price_change") or {}
        if (
            c.get("candidate")
            or c.get("status") == "ended"
            or c.get("direction", "out") != "out"
            or not price_rise_open(c, today)
        ):
            continue
        day = date.fromisoformat(c["dates"][-1])  # the payment that made it news
        if not 0 <= (today - day).days <= PRICE_NOTICE_DAYS:
            continue
        last = round(abs(float(pc.get("last") or 0)), 2)
        exc = _exc(
            # "" = nobody assigned yet: not shared, so its name stays out of the notice;
            # nor is one only the AI calls shared (``contracts.visible_to``)
            "price_increase", f"{c['id']}:{last:.2f}",
            str(c.get("owner_private") or c.get("owner") or ""),
            str(c.get("display_name") or c.get("creditor") or ""), last, day,
        )
        exc["previous"] = round(abs(float(pc.get("previous") or 0)), 2)
        exc["change_pct"] = pc.get("change_pct")
        exc["special_termination"] = bool(c.get("special_termination_available"))
        out.append(exc)
    return out


def detect_projected_shortfall(
    home: dict[str, Any] | None, today: date, person: str, scope: str
) -> list[dict[str, Any]]:
    """The scope's spend pots will end the cycle over budget.

    ``home`` is a cycle home payload (``home.build_home``); its ``projection``
    holds the spend pots' budget, spent, daily allowance and the known debits
    still to come in those pots. Projected = spent + allowance x days left +
    upcoming. Reported from the fourth day of the cycle when the gap is at
    least ``SHORTFALL_MIN_SHARE`` of the budget and ``SHORTFALL_MIN_GAP`` EUR;
    the id holds the scope and the cycle start, so once per scope and cycle.
    ``amount`` is the gap (whole euros), ``date`` the cycle end.
    """
    proj = (home or {}).get("projection") or {}
    cyc = (home or {}).get("cycle") or {}
    try:
        start = date.fromisoformat(str(cyc["start"]))
        end = date.fromisoformat(str(cyc["end"]))
        budget = float(proj["budget"])
        spent = float(proj["spent"])
        per_day = float(proj["per_day"])
        upcoming = float(proj.get("upcoming") or 0)
    except (KeyError, TypeError, ValueError):
        return []
    if budget <= 0 or (today - start).days < SHORTFALL_MIN_ELAPSED_DAYS or today > end:
        return []
    projected = spent + per_day * (end - today).days + upcoming
    gap = projected - budget
    if gap < max(SHORTFALL_MIN_SHARE * budget, SHORTFALL_MIN_GAP):
        return []
    return [
        _exc("projected_shortfall", f"{scope}:{start.isoformat()}", person, "",
             round(gap), end)
    ]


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


# Texts of the in-app notifications and the digest, in the HA language (de/en).
_TEXT = {
    "de": {
        "exception": "Bitte kurz ansehen für {who}: {what}{detail}.",
        "exception_open": "Bitte kurz ansehen: {what}{detail}.",
        "household": "den Haushalt",
        "termination": ", Sonderkündigung möglich",
        "digest_title": "Finance – Wochenüberblick",
        "cycle": "Zyklus: {status}.",
        "remaining": "Noch frei in diesem Zyklus: {amount}.",
        "change": "{category}: {amount} zur Vorwoche.",
        "questions": "Offene Fragen: {n}.",
    },
    "en": {
        "exception": "Please take a look, for {who}: {what}{detail}.",
        "exception_open": "Please take a look: {what}{detail}.",
        "household": "the household",
        "termination": ", special termination possible",
        "digest_title": "Finance – Weekly overview",
        "cycle": "Cycle: {status}.",
        "remaining": "Still free in this cycle: {amount}.",
        "change": "{category}: {amount} vs. last week.",
        "questions": "Open questions: {n}.",
    },
}
_STATUS = {
    "de": {"good": "passt", "knapp": "knapp", "over": "drüber", "unknown": "unbekannt"},
    "en": {"good": "on track", "knapp": "tight", "over": "over budget", "unknown": "unknown"},
}
_CATEGORY = {
    "de": {
        "housing_cold": "Wohnen kalt", "housing_warm": "Wohnen warm",
        "groceries": "Lebensmittel & Haushalt", "mobility": "Mobilität",
        "health": "Gesundheit & Absicherung", "leisure": "Freizeit",
        "media": "Medien & Kommunikation", "finance": "Finanzen & Verpflichtungen",
        "cash": "Bargeld", "bank_fees": "Bankgebühren", "p2p": "An Privatpersonen",
        "income_work": "Einkommen Arbeit", "income_state": "Einkommen Staat",
        "income_capital": "Kapitalerträge", "income_refund": "Erstattungen",
        "income_private": "Einnahmen privat", "transfers": "Umbuchungen", "other": "Sonstiges",
    },
    "en": {
        "housing_cold": "Housing (cold)", "housing_warm": "Housing (warm)",
        "groceries": "Groceries & household", "mobility": "Mobility",
        "health": "Health & protection", "leisure": "Leisure",
        "media": "Media & communication", "finance": "Finance & obligations",
        "cash": "Cash", "bank_fees": "Bank fees", "p2p": "To private persons",
        "income_work": "Salary & wages", "income_state": "State benefits",
        "income_capital": "Capital income", "income_refund": "Refunds",
        "income_private": "From private persons", "transfers": "Transfers", "other": "Other",
    },
}
_KIND = {
    "de": {
        "large_debit": "ungewöhnlich hohe Abbuchung",
        "double_charge": "mögliche Doppelbuchung",
        "missing_salary": "erwartetes Gehalt fehlt",
        "consent_expiring": "Bankzugang läuft bald ab",
        "consent_expired": "Bankzugang abgelaufen",
        "pot_shortfall": "Rücklagen sind auf dem Konto nicht gedeckt",
        "price_increase": "Preiserhöhung bei einem Vertrag",
        "projected_shortfall": "das Budget reicht voraussichtlich nicht bis zum Zyklusende",
    },
    "en": {
        "large_debit": "unusually large debit",
        "double_charge": "possible double charge",
        "missing_salary": "expected salary is missing",
        "consent_expiring": "bank access expires soon",
        "consent_expired": "bank access has expired",
        "pot_shortfall": "reserves are not covered by the account balance",
        "price_increase": "a contract's price went up",
        "projected_shortfall": "the budget will probably not last until the end of the cycle",
    },
}
EXCEPTION_KINDS = tuple(_KIND["en"])


def _lang(hass: HomeAssistant) -> str:
    """``de`` or ``en``: the language of the texts every HA user sees."""
    language = getattr(getattr(hass, "config", None), "language", None)
    return "de" if str(language or "").lower().startswith("de") else "en"


def _money(value: float, lang: str, currency: str, *, signed: bool = False) -> str:
    """Whole amount in the format of ``lang``: ``1.234 €`` / ``€1,234``."""
    whole = round(value)
    sign = "-" if whole < 0 else "+" if signed else ""
    number = f"{abs(whole):,}"
    unit = "€" if currency == "EUR" else currency
    if lang == "de":
        return f"{sign}{number.replace(',', '.')} {unit}"
    return f"{sign}{unit}{'' if unit == '€' else ' '}{number}"


def build_digest(
    transactions: list[dict[str, Any]],
    today: date,
    home: dict[str, Any] | None,
    lang: str = "de",
    currency: str = "EUR",
) -> dict[str, Any]:
    """Household-level weekly summary: status, top category changes, open questions.

    ``transactions`` are booked and netted (``counted.net_counted``): every
    line that is no income is spending, as in all other totals.
    """
    this_start = today - timedelta(days=6)
    prev_start, prev_end = today - timedelta(days=13), today - timedelta(days=7)
    cur: dict[str, float] = defaultdict(float)
    prev: dict[str, float] = defaultdict(float)
    for t in transactions:
        day = day_of(t)
        if day is None or is_income_line(t):
            continue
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
    text = _TEXT[lang]
    lines = [text["cycle"].format(status=_STATUS[lang].get(status, status))]
    if "remaining" in home:
        amount = _money(home["remaining"], lang, currency)
        lines.append(text["remaining"].format(amount=amount))
    for c in changes:
        label = _CATEGORY[lang].get(c["category"], c["category"])
        amount = _money(c["delta"], lang, currency, signed=True)
        lines.append(text["change"].format(category=label, amount=amount))
    lines.append(text["questions"].format(n=questions))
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
    lang = _lang(hass)
    text = _TEXT[lang]
    who = exc["person"] if exc["person"] != "shared" else text["household"]
    detail = f" ({exc['merchant']})" if exc["person"] == "shared" and exc["merchant"] else ""
    if exc.get("special_termination"):
        detail += text["termination"]
    what = _KIND[lang].get(exc["kind"], exc["kind"].replace("_", " "))
    _persistent(
        hass,
        exc["id"],
        "Finance",
        text["exception" if who else "exception_open"].format(who=who, what=what, detail=detail),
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


async def _home_contracts(manager: Any) -> list[dict[str, Any]] | None:
    """The contracts the home payload reads its coming costs from (cache only)."""
    build = getattr(manager, "async_contracts", None)
    if build is None:
        return None
    try:
        return await build(persist=False)
    except Exception:  # noqa: BLE001 - the home falls back to the monthly patterns
        _LOGGER.exception("Contracts for the home figures failed")
        return None


def _projected_shortfalls(
    manager: Any, today: date, contracts: list[dict[str, Any]] | None = None
) -> list[dict[str, Any]]:
    """Household (shared pots) and every person, from cached cycle home payloads."""
    home = manager.get_home(
        person=None, view="household", horizon="cycle", contracts=contracts
    )
    out = detect_projected_shortfall(home, today, "shared", "household")
    for p in manager.persons or []:
        name = str(p.get("name") or "")
        if not name:
            continue
        home = manager.get_home(
            person=name, view="person", horizon="cycle", contracts=contracts
        )
        if home.get("view") == "person":
            out += detect_projected_shortfall(home, today, name, f"person:{name}")
    return out


async def _contract_pass(
    hass: HomeAssistant, manager: Any, today: date
) -> list[dict[str, Any]]:
    """Fire the contract automation events; returns the built contracts.

    Notice deadlines ≤30 days away (once per deadline) and newly confirmed
    recurring series (once per series). The contract store saves its own
    markers, so nothing here needs the notify state.
    """
    from .contracts import async_fire_contract_events, own_account_names

    accounts = getattr(manager, "_accounts", None) or []
    owners_of = getattr(manager, "_valid_owners", None)
    try:
        result = await async_fire_contract_events(
            hass,
            counted_transactions(manager._transactions, accounts),  # noqa: SLF001
            today=today,
            own_names=own_account_names(accounts),
            owner_of=owner_lookup(manager),
            valid_owners=owners_of() if owners_of is not None else None,
        )
    except Exception:  # noqa: BLE001 - a contract-store problem must not stop the rest
        _LOGGER.exception("Contract events failed")
        return []
    return list(result.get("contracts") or [])


async def async_after_refresh(hass: HomeAssistant, manager: Any, now: datetime | None = None) -> None:
    """Run exception checks + the weekly digest. Cache only; never raises."""
    try:
        await _run(hass, manager, now)
    except Exception:  # noqa: BLE001 - notifications must never break a refresh
        _LOGGER.exception("Exception notification run failed")


def _exceptions(
    manager: Any,
    transactions: list[dict[str, Any]],
    contracts: list[dict[str, Any]],
    today: date,
    settings: dict[str, Any],
    home_contracts: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Every enabled exception kind; one failing check does not stop the others."""
    found = detect_all(transactions, manager.persons, today, settings, _owner_resolver(manager))
    if settings.get("consent_expiring"):
        found += consent_exceptions(manager.get_bank_status(), today)
    if settings.get("pot_shortfall"):
        try:
            found += _pot_shortfalls(manager, transactions, today)
        except Exception:  # noqa: BLE001 - a coverage gap must not stop the other checks
            _LOGGER.exception("Pot coverage check failed")
    if settings.get("price_increase"):
        found += detect_price_increases(contracts, today)
    if settings.get("projected_shortfall"):
        try:
            found += _projected_shortfalls(manager, today, home_contracts)
        except Exception:  # noqa: BLE001 - a projection gap must not stop the other checks
            _LOGGER.exception("Projected shortfall check failed")
    return found


def _with_question_queue(
    manager: Any, home: dict[str, Any] | None, contracts: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """``home`` with ``questions_open`` of the whole queue the Fragen page shows.

    The home payload counts only merchant questions; the digest names the
    same number as the page (refund, transfer, contract and merchant cards).
    """
    queue = getattr(manager, "get_question_queue", None)
    if home is None or queue is None:
        return home
    try:
        count = queue(None, contracts)["questions_open"]
    except Exception:  # noqa: BLE001 - the digest keeps the merchant count
        _LOGGER.debug("Digest without the question queue", exc_info=True)
        return home
    return {**home, "questions_open": count} if isinstance(count, int) else home


async def _digest_bookings(manager: Any) -> list[dict[str, Any]]:
    """The bookings every other total reads: booked, counted, refunds netted."""
    net = getattr(manager, "_net_matched_refunds", None)  # a host without refunds has none
    if net is not None:
        return await net()
    accounts = getattr(manager, "_accounts", None) or []
    return net_counted(counted_transactions(manager._transactions, accounts))


async def _run(hass: HomeAssistant, manager: Any, now: datetime | None) -> None:
    if getattr(manager, "demo_mode", False):
        return
    state = await async_load_state(hass)
    now = now or dt_util.now()
    today = now.date()
    cutoff = (today - timedelta(days=NOTIFIED_RETENTION_DAYS)).isoformat()
    known = state["notified"]
    notified = {k: v for k, v in known.items() if str(v) >= cutoff}
    state["notified"] = notified

    # Automation triggers, not in-app notifications: they run with
    # notifications off (budget limits, contract notice / recurring events).
    budget_fired = False
    try:
        budget_fired = await async_check_budget_limits(hass, manager, notified, today)
    except Exception:  # noqa: BLE001 - a broken limit must not stop the exceptions
        _LOGGER.exception("Budget limit check failed")
    contracts = await _contract_pass(hass, manager, today)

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
    home_contracts = (
        await _home_contracts(manager) if settings.get("projected_shortfall") else None
    )
    found = _exceptions(manager, transactions, contracts, today, settings, home_contracts)
    for exc in found:
        if exc["id"] in notified:
            continue
        # A consent stays expired until it is renewed: its pruned id is kept,
        # or the same expiry would be news again every retention period.
        if exc["id"] not in known or not exc["kind"].startswith("consent_"):
            deliver_exception(hass, exc)
        notified[exc["id"]] = today.isoformat()

    week = iso_week(today)
    if settings.get("digest_enabled") and state["last_digest_week"] != week:
        home = None
        try:
            home = manager.get_home(person=None, view="household", horizon="cycle")
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Digest without home payload", exc_info=True)
        home = _with_question_queue(manager, home, contracts)
        lang = _lang(hass)
        digest = build_digest(
            await _digest_bookings(manager), today, home, lang, home_currency(hass)
        )
        hass.bus.async_fire(EVENT_WEEKLY_DIGEST, digest)
        _persistent(hass, f"digest_{week}", _TEXT[lang]["digest_title"], digest["text"])
        state["last_digest_week"] = week
    await async_save_state(hass, state)
