"""Whose account is on the other side of a booking?

A payment to an account holder's own name or to an IBAN of a linked account is
money moved, not money spent (#171). Only the side that names the counterparty
decides: the creditor of a debit, the debtor of a credit. Banks fill the other
side with the holder's own name, which says nothing.

Pure functions; no I/O.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from typing import Any

from .account_identity import normalize_iban
from .text_norm import is_processor_only

# Words that make a name a business: "Anna Muster Immobilien GmbH" carries the
# holder's full name and is still a company, not the holder's own account.
_BUSINESS_MARKERS = frozenset(
    {
        "gmbh", "mbh", "ag", "kg", "ug", "ohg", "gbr", "ek", "ekfm", "ekfr", "ev",
        "kgaa", "partg", "partgmbb", "mbb", "co", "se", "ltd", "inc", "llc", "plc",
        "haftungsbeschränkt", "immobilien", "praxis", "kanzlei", "steuerberatung",
        "steuerberater", "steuerbüro", "rechtsanwalt", "rechtsanwälte", "rechtsanwaltskanzlei",
        "notar", "versicherung", "versicherungen", "verwaltung", "hausverwaltung",
        "consulting", "beratung", "service", "services", "handel", "bau", "gartenbau",
        "handwerk", "zahnarztpraxis", "arztpraxis", "physiotherapie", "fahrschule",
        "werkstatt", "agentur", "studio", "shop", "gastronomie", "restaurant",
    }
)


def _name_words(text: str) -> set[str]:
    """Words of a name without punctuation ("e.K." -> "ek", "GmbH," -> "gmbh")."""
    for ch in ",&()/":
        text = text.replace(ch, " ")
    return {w for raw in text.split() if (w := raw.replace(".", "").strip("-'"))}


_TO_DIGRAPH = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})
_TO_BASE = str.maketrans({"ä": "a", "ö": "o", "ü": "u", "ß": "ss"})


def _spellings(word: str) -> tuple[str, str]:
    """A word under the two ways banks spell umlauts ("Müller": "mueller", "muller").

    SEPA transliterates ("MUELLER JOERG"), some banks just drop the dots
    ("MULLER JORG"). One folded form cannot meet both, so a word is compared
    twice: once with digraphs, once with bare vowels. Only the umlaut itself
    is folded, never a written "ae"/"oe"/"ue": "Michael" must not meet "Michal".
    """
    word = unicodedata.normalize("NFC", word.lower())
    return word.translate(_TO_DIGRAPH), word.translate(_TO_BASE)


def _folded(words: set[str] | frozenset[str]) -> tuple[set[str], set[str]]:
    pairs = [_spellings(w) for w in words]
    return {d for d, _b in pairs}, {b for _d, b in pairs}


_BUSINESS_FOLDED = _folded(_BUSINESS_MARKERS)


def _in(word: str, folded: tuple[set[str], set[str]]) -> bool:
    """*word* equals one of *folded* under the same spelling."""
    digraph, base = _spellings(word)
    return digraph in folded[0] or base in folded[1]


def is_own_name(creditor: str, own_names: set[str] | frozenset[str]) -> bool:
    """Every word of an own name appears in the creditor ("Jeremy Tim Treder").

    The remaining words may be a middle name or a title, but not a legal form
    or a business word: "Max Beispiel e.K." is a company, not Max's account.
    Umlauts compare under both bank spellings (:func:`_spellings`), so the
    SEPA "MUELLER JOERG" is Jörg Müller's own account too.
    """
    words = _name_words(creditor)
    creditor_folded = _folded(words)
    for name in own_names:
        parts = _name_words(name) if name else set()
        if not parts or not all(_in(p, creditor_folded) for p in parts):
            continue
        parts_folded = _folded(parts)
        rest = [w for w in words if not _in(w, parts_folded)]
        if not any(_in(w, _BUSINESS_FOLDED) for w in rest):
            return True
    return False


def is_business_name(name: str) -> bool:
    """The name carries a legal form or a business word ("Muster Gartenbau GmbH")."""
    return any(_in(w, _BUSINESS_FOLDED) for w in _name_words(name))


def own_account_names(accounts: list[dict[str, Any]]) -> frozenset[str]:
    """Normalised account holder names ("Jeremy Treder und X" -> both parts)."""
    names: set[str] = set()
    for acc in accounts or []:
        raw = " ".join(str(acc.get("name") or acc.get("account_name") or "").lower().split())
        institution = " ".join(str(acc.get("institution") or "").lower().split())
        for part in raw.replace(" und ", ",").replace(" & ", ",").split(","):
            part = part.strip()
            # a full name, never a bare bank or product word
            if len(part.split()) >= 2 and part not in institution:
                names.add(part)
    return frozenset(names)


# Account-name words that name a product, not a person ("Max Muster Girokonto").
_PRODUCT_WORDS = frozenset(
    {
        "konto", "girokonto", "gemeinschaftskonto", "sparkonto", "tagesgeld",
        "tagesgeldkonto", "festgeld", "depot", "kreditkarte", "karte", "card",
        "account", "giro", "visa", "mastercard", "gold", "plus", "premium",
        "extra", "online", "direkt", "privat", "business", "joint", "savings",
    }
)


def is_product_name(name: str, institution: str = "") -> bool:
    """The bank's account name names a product ("Tagesgeld"), not its holder."""
    words = name.lower().split()
    bank = set(institution.lower().split())
    return bool(words) and (
        len(words) == 1 or any(w in _PRODUCT_WORDS or w in bank for w in words)
    )


def household_name_tokens(
    persons: list[dict[str, Any]] | None, accounts: list[dict[str, Any]] | None
) -> frozenset[str]:
    """The household's own names, masked out of every AI payload.

    Each configured person's ``name`` and ``display_name`` and every holder
    name from :func:`own_account_names`, as the full string and as single
    words of three or more letters, so "Lisa" is caught on its own too. Bank
    and product words are left out: they name no one.
    """
    institutions = " ".join(
        str(a.get("institution") or "").lower() for a in accounts or []
    ).split()
    full: set[str] = set(own_account_names(accounts or []))
    for person in persons or []:
        for field in ("name", "display_name"):
            value = " ".join(str(person.get(field) or "").lower().split())
            if value:
                full.add(value)
    tokens: set[str] = set()
    for name in full:
        if len(name) >= 3:
            tokens.add(name)
        for word in name.replace(",", " ").replace("-", " ").split():
            if len(word) >= 3 and word not in _PRODUCT_WORDS and word not in institutions:
                tokens.add(word)
    return frozenset(tokens)


def own_ibans(accounts: list[dict[str, Any]]) -> frozenset[str]:
    return frozenset(iban for a in accounts or [] if (iban := normalize_iban(a.get("iban"))))


@dataclass(frozen=True)
class OwnAccounts:
    """The household's holder names and linked IBANs."""

    names: frozenset[str] = frozenset()
    ibans: frozenset[str] = frozenset()

    @classmethod
    def of(cls, accounts: list[dict[str, Any]]) -> OwnAccounts:
        return cls(own_account_names(accounts), own_ibans(accounts))

    def matches(self, tx: dict[str, Any]) -> bool:
        """The counterparty of ``tx`` is an account of the household."""
        try:
            amount = float((tx.get("transactionAmount") or {}).get("amount", 0) or 0)
        except (TypeError, ValueError):
            return False
        if amount == 0:
            return False
        name_key, account_key = (
            ("creditorName", "creditorAccount") if amount < 0 else ("debtorName", "debtorAccount")
        )
        iban = normalize_iban((tx.get(account_key) or {}).get("iban"))
        if iban and iban in self.ibans:
            return True
        name = " ".join(str(tx.get(name_key) or "").lower().split())
        # A processor carries the merchant in its text; PayPal is settled by the mirror.
        return bool(name) and not is_processor_only(name) and is_own_name(name, self.names)
