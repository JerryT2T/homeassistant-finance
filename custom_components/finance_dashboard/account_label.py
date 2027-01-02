"""How a card names one of the household's own accounts.

Banks often deliver only the holder's name ("Anna Muster") as the account name.
Next to a counterparty that reads like a second person, not like an account.
So the name the user gave, the bank's product name and the holder are kept
apart here, and the owner is told relative to the viewer.

Pure functions; no I/O. Never more than the last four IBAN digits leave here.
"""

from __future__ import annotations

from typing import Any

from .account_identity import account_key
from .iban_mask import iban_last4
from .own_accounts import is_product_name
from .ownership import account_kind

MAX_ACCOUNT_NAME = 40


def _clean(value: Any) -> str:
    return " ".join(str(value or "").split())


def account_label(
    account: dict[str, Any], persons: list[dict[str, Any]] | None = None, viewer: str | None = None
) -> dict[str, Any]:
    """The facts a card needs to name ``account`` to ``viewer`` (a person's stable name).

    ``name`` is the user's own name for it, else the bank's product name
    ("Tagesgeld"), else "". ``holder`` is the bank's account name when that is a
    person. ``mine`` is true only for a personal account of the viewer.
    """
    bank_name = _clean(account.get("name"))
    institution = _clean(account.get("institution"))
    product = is_product_name(bank_name, institution)
    person = str(account.get("person") or "") if account.get("type") != "shared" else ""
    nick = next(
        (_clean(p.get("display_name")) for p in persons or [] if str(p.get("name") or "") == person),
        "",
    )
    return {
        "name": _clean(account.get("custom_name")) or (bank_name if product else ""),
        "institution": institution,
        "iban_last4": iban_last4(account.get("iban")),
        "holder": "" if product else bank_name,
        "owner_kind": account_kind(account),
        "person": person,
        "person_name": nick or person,
        "mine": bool(person) and person == viewer,
    }


def account_labels(
    accounts: list[dict[str, Any]],
    persons: list[dict[str, Any]] | None = None,
    viewer: str | None = None,
) -> dict[str, dict[str, Any]]:
    """:func:`account_label` of every account by its stable key."""
    return {account_key(a): account_label(a, persons, viewer) for a in accounts or []}
