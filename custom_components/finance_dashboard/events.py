"""Event firing for Finance automation triggers.

Events of this module:
- finance_dashboard_transaction_new: New transaction detected
- finance_dashboard_balance_changed: Account balance changed significantly
- finance_dashboard_budget_exceeded: Category spending in the current income
  cycle exceeds its budget limit (once per category per cycle,
  ``budget_limits.py``)
- finance_dashboard_recurring_detected: New recurring payment pattern found

Further events live next to their feature: ``finance_dashboard_exception`` and
``finance_dashboard_weekly_digest`` (``notify.py``), ``finance_dashboard_notice_due``
(``contracts.py``), ``finance_dashboard_points_awarded`` (``points_target.py``).

Payload fields of all eight: ``docs/dev/entities-and-services.md`` § Events.
Every event except ``points_awarded`` carries amounts, balances, merchants or
names, and the recorder stores event payloads in plain text outside the Fernet
boundary; the README's recorder ``exclude`` list keeps them out. No event
carries an IBAN or account number.
"""

from __future__ import annotations

import logging

from homeassistant.core import HomeAssistant

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

EVENT_TRANSACTION_NEW = f"{DOMAIN}_transaction_new"
EVENT_BALANCE_CHANGED = f"{DOMAIN}_balance_changed"
EVENT_BUDGET_EXCEEDED = f"{DOMAIN}_budget_exceeded"
EVENT_RECURRING_DETECTED = f"{DOMAIN}_recurring_detected"


def fire_transaction_new(
    hass: HomeAssistant,
    amount: float,
    creditor: str,
    category: str,
    account_name: str = "",
    account_key: str = "",
    date: str = "",
) -> None:
    """Fire event when a new transaction is detected.

    ``creditor`` is the counterparty: the payee, or the payer of a credit.
    ``account_key`` is the account's stable hash, never its IBAN or bank uid.
    """
    hass.bus.async_fire(
        EVENT_TRANSACTION_NEW,
        {
            "amount": amount,
            "creditor": creditor,
            "category": category,
            "account_name": account_name,
            "account_key": account_key,
            "date": date,
        },
    )
    # No amount or counterparty in the log: log files leave the house in bug reports.
    _LOGGER.debug("Event fired: %s", EVENT_TRANSACTION_NEW)


def fire_balance_changed(
    hass: HomeAssistant,
    account_name: str,
    old_balance: float,
    new_balance: float,
    account_key: str = "",
) -> None:
    """Fire event when account balance changes."""
    change = new_balance - old_balance
    hass.bus.async_fire(
        EVENT_BALANCE_CHANGED,
        {
            "account_name": account_name,
            "account_key": account_key,
            "old_balance": round(old_balance, 2),
            "new_balance": round(new_balance, 2),
            "change": round(change, 2),
        },
    )


def fire_budget_exceeded(
    hass: HomeAssistant,
    category: str,
    limit: float,
    actual: float,
) -> None:
    """Fire event when spending exceeds budget limit for a category."""
    overshoot = actual - limit
    overshoot_pct = (overshoot / limit * 100) if limit > 0 else 0
    hass.bus.async_fire(
        EVENT_BUDGET_EXCEEDED,
        {
            "category": category,
            "limit": round(limit, 2),
            "actual": round(actual, 2),
            "overshoot": round(overshoot, 2),
            "overshoot_pct": round(overshoot_pct, 1),
        },
    )
    # No amounts in the log: log files leave the house in bug reports.
    _LOGGER.info("Budget exceeded for %s", category)


def fire_recurring_detected(
    hass: HomeAssistant,
    creditor: str,
    amount: float,
    frequency: str = "monthly",
) -> None:
    """Fire event when a new recurring payment pattern is detected."""
    hass.bus.async_fire(
        EVENT_RECURRING_DETECTED,
        {
            "creditor": creditor,
            "amount": round(amount, 2),
            "frequency": frequency,
        },
    )
    _LOGGER.debug("Recurring payment detected (%s)", frequency)
