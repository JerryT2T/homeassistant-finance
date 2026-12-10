"""Transaction auto-categorizer.

Uses rule-based pattern matching to classify banking transactions
into budget categories. Users can customize rules via the UI.

No ML/AI dependencies — pure keyword matching for reliability and
transparency. Categories are deterministic and auditable.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from collections.abc import Iterable
from typing import Any

from .const import CATEGORIZATION_RULES, CATEGORY_OTHER
from .life_areas import (
    BANK_FEES,
    CASH,
    FINANCE,
    INCOME_REFUND,
    MOBILITY,
    P2P,
    TRANSFERS,
    earned_income_area,
    income_area_for,
    is_income,
    is_refund,
    is_spending,
)
from .own_accounts import OwnAccounts, is_business_name, is_own_name
from .text_norm import (
    fold,
    is_card_payment,
    is_processor_only,
    processor_remittance,
    remittance_text,
    without_city,
)

_LOGGER = logging.getLogger(__name__)

# German-retail keywords on top of ``CATEGORIZATION_RULES``.  Appended after the
# base rules of the same area, so the base order (and its priorities) never
# changes.  General retail (Amazon, eBay, fashion, electronics) has no life
# area of its own: it stays ``other`` and the question flow asks (#112).
EXTRA_RULES: dict[str, list[str]] = {
    "housing_cold": ["mietpool", "warmmiete", "kaltmiete", "grundsteuer", "hausverwaltung"],
    "housing_warm": [
        "vattenfall", "eon ", "e.on", "enbw", "rwe", "stadtwerke", "evm", "eprimo",
        "fernwärme", "müllabfuhr", "abfallwirtschaft",
        "lichtblick", "naturstrom", "yello", "e wie einfach", "tibber", "octopus energy",
        "entega", "mainova", "badenova", "energieversorg", "gasag", "energie gmbh",
        "stromanbieter", "abschlag strom", "abschlag gas", "ewe ", "swm ",
    ],
    "media": [
        "telefónica", "telefonica", "1&1", "1und1", "congstar", "o2 ", "mobilcom",
        "drillisch", "winsim", "klarmobil", "freenet", "otelo", "aldi talk", "ja!mobil",
        "rundfunk", "beitragsservice", "ard zdf", "pyur", "unitymedia",
        "kabel deutschland", "apple.com/bill", "apple services", "dazn", "sky ", "wow ",
        "rtl+", "joyn", "audible", "applemusic", "apple music", "disneyplus", "paramount",
        "crunchyroll", "openai", "chatgpt", "github", "dropbox", "microsoft 365", "adobe",
        "patreon", "playstation", "nintendo", "steam", "twitch", "zeit online", "spiegel+",
        "nordvpn", "1password", "mobilfunk", "streaming", "stream", "cloudspeicher",
        "appstore", "app store",
    ],
    "groceries": [
        "netto marken", "denn's", "denns", "alnatura", "bäckerei", "baeckerei", "bakery",
        "metzger", "fleischerei", "markthalle", "flink", "gorillas", "too good to go",
        "dm drogerie", "dm-drogerie", "dm fil", "rossmann", "müller drogerie",
        "muller drogerie", "ikea", "obi ", "bauhaus", "hornbach", "toom", "action ",
        "tedi",
    ],
    "leisure": [
        "mcdonald", "burger king", "subway", "starbucks", "dominos", "domino's", "pizza",
        "pizzeria", "döner", "doner", "cafe", "café", "bistro", "gastro", "wolt",
        "kino", "cinemaxx", "cineplex", "theater", "konzert", "eventim", "ticketmaster",
        "fitness", "mcfit", "urban sports", "john reebok", "schwimmbad", "freizeitpark",
        "booking.com", "bookingkit", "airbnb", "ryanair", "lufthansa", "eurowings",
        "easyjet", "hotel", "tui ", "museum", "zoo ", "ferienwohnung", "ferienhaus",
    ],
    "mobility": [
        "esso", "total energies", "totalenergies", "jet tank", "hem tank",
        "flixbus", "bolt", "freenow", "free now", "sixt", "parkhaus", "parkgebühr",
        "kvb", "bvg", "rmv", "vrs", "mvg", "hvv", "lime", "tier mobility", "autoclub",
    ],
    "health": [
        "allianz", "huk", "devk", "ergo", "axa", "generali", "signal iduna", "debeka",
        "hdi", "versicherungskammer", "r+v", "ruv", "techniker krankenkasse", "dak",
        "ikk", "hansemerkur", "cosmosdirekt", "check24 versicherung",
        "apotheke", "apothek", "docmorris", "shop-apotheke", "arzt", "zahnarzt",
        "praxis", "klinik", "krankenhaus", "optiker", "fielmann", "apollo", "physio",
        "sanitätshaus", "sanitaetshaus", "labor ",
    ],
}

# Checked ahead of every area: what the booking *is* says more than a word in its text
# ("Depotgebühr" is a fee, "Bargeld REWE" is cash). PayPal pay-later repays old purchases.
PRIORITY_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (CASH, (
        "bargeldauszahlung", "bargeldabhebung", "bargeldauszhlg", "geldautomat", "ga-auszahlung",
        "barauszahlung", "auszahlung bar", "atm withdrawal", "cash withdrawal", "bargeld",
    )),
    (BANK_FEES, (
        "kontoführung", "kontofuehrung", "kontoentgelt", "kontogebühr", "kontogebuehr",
        "entgeltabschluss", "abschlussentgelt", "rechnungsabschluss", "kartenentgelt",
        "kartengebühr", "kartengebuehr", "jahresentgelt", "jahresgebühr", "depotgebühr",
        "depotgebuehr", "depotentgelt", "überziehungszinsen", "ueberziehungszinsen", "dispozinsen",
        "bankgebühr", "bankgebuehr",
    )),
    (FINANCE, (
        "pay later", "paylater", "pay in 3", "pay in 30", "später bezahlen", "spaeter bezahlen",
        "wertpapier", "sparplan", "etf", "fondssparplan", "trade republic", "scalable capital",
        "depotübertrag", "depot übertrag", "wertpapierdepot", "aktienkauf",
    )),
    # last: cash drawn at a station stays cash, a supermarket's station is no shopping
    (MOBILITY, ("tankstelle",)),
)
# Evaluated after every area: says only how the money moved, so any real purpose wins.
FALLBACK_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (P2P, ("wero", "paypal an freunde", "an freunde", "dauerauftrag", "geldgeschenk")),
)

_WORD_MAX = 3  # keywords this short (after stripping) are whole words ("gez" never hits "gezahlt")
# Also words inside surnames and street names: "Huber", "Bahnhofstraße".
_WHOLE_WORD = frozenset({
    "uber", "bahn", "bolt", "lime", "shell", "aral", "esso", "ergo", "wolt", "sixt", "tier",
    "tedi", "toom", "steam", "stream", "apollo", "joyn", "evm", "adobe", "bargeld", "wero",
    "action",
})


_START = "(?<![a-z0-9äöüß])"
_END = "(?![a-z0-9äöüß])"
# Keywords that are a part of other words too, as patterns. Every other keyword
# longer than ``_WORD_MAX`` is found inside a word on purpose: German compounds
# ("Stromabschlag", "Arbeitslohn", "Kindesunterhalt") carry theirs anywhere.
_PATTERNS: dict[str, str] = {
    "aldi": rf"{_START}aldi",  # Vivaldi, Garibaldi
    "rewe": rf"{_START}rewe",  # Brewery
    "lohn": r"(?<!iser)(?<!be)lohn",  # Iserlohn, Belohnung
    "unterhalt": r"unterhalt(?!ung|sam)",  # Unterhaltungselektronik
    "kredit": r"kredit(?!kartenumsatz|kartenzahlung|or)",  # how a card paid; Kreditor
    "gastro": r"gastro(?!ent)",  # Gastroenterologie
    "wohnung": r"(?<!ferien)wohnung",  # Ferienwohnung
    "strom": r"strom(?!berg|boli)",  # Stromberg, Stromboli
}


def _prepare(keyword: str) -> tuple[str, bool]:
    """``(folded keyword, whole word only)``; umlauts count once for the length."""
    raw = keyword.lower().strip()
    kw = fold(raw)
    return kw, kw not in _PATTERNS and (len(raw) <= _WORD_MAX or kw in _WHOLE_WORD)


def _kw_match(keyword: str, haystack: str) -> bool:
    """Keyword hit in a :func:`text_norm.fold`-ed text.

    Short keywords ("gas", "dm", "o2") must be whole words, ``_PATTERNS`` are
    matched by their pattern.
    """
    kw, whole = _prepare(keyword)
    if not kw:
        return False
    if whole:
        return re.search(f"{_START}{re.escape(kw)}{_END}", haystack) is not None
    if kw in _PATTERNS:
        return re.search(_PATTERNS[kw], haystack) is not None
    return kw in haystack


class _Matcher:
    """Every keyword of one category, prepared once (#57).

    ``hits`` answers ``any(_kw_match(k, haystack) for k in keywords)``: the
    plain keywords folded for an ``in`` check, the whole-word and pattern ones
    joined into one compiled alternation. Within a category the keyword order
    never mattered (any hit returns the category), so the result is the same.
    """

    __slots__ = ("_plain", "_words")

    def __init__(self, keywords: Iterable[str]) -> None:
        plain: dict[str, None] = {}
        words: dict[str, None] = {}
        patterns: dict[str, None] = {}
        for keyword in keywords:
            kw, whole = _prepare(keyword)
            if not kw:
                continue
            if whole:
                words[re.escape(kw)] = None
            elif kw in _PATTERNS:
                patterns[_PATTERNS[kw]] = None
            else:
                plain[kw] = None
        self._plain = tuple(plain)
        parts = list(patterns)
        if words:
            parts.append(f"{_START}(?:{'|'.join(words)}){_END}")
        self._words = re.compile("|".join(parts)) if parts else None

    def hits(self, haystack: str) -> bool:
        if any(kw in haystack for kw in self._plain):
            return True
        return self._words is not None and self._words.search(haystack) is not None


def _compile(rules: Iterable[tuple[str, Iterable[str]]]) -> tuple[tuple[str, _Matcher], ...]:
    return tuple((category, _Matcher(keywords)) for category, keywords in rules)


_PRIORITY = _compile(PRIORITY_RULES)
_FALLBACK = _compile(FALLBACK_RULES)

# Words that say "moved between own accounts", over folded text. How the money was
# sent says nothing ("SEPA Credit Transfer"), and neither does a part of a word
# ("Flughafentransfer", "Übertragung").
_TRANSFER_SCHEME = re.compile(
    r"\b(?:sepa[\s-]*)?(?:credit|instant|bank|wire|money)[\s-]*transfers?\b|transferwise"
)
# the banks' own vocabulary for it, also as the end of a compound ("Kontoübertrag")
_TRANSFER_WORD = re.compile(r"(?:umbuchung(?:en)?|uebertrag(?:s|es)?)\b")
_REBOOKING_WORD = re.compile(r"umbuchung(?:en)?\b")
_TRANSFER_WEAK = re.compile(r"\btransfers?\b")
# An "Umbuchung" of a journey or an appointment costs a fee ("Termingeld" is an account).
_REBOOKING = re.compile(
    r"\b(?:flug|ticket|umbuchungsgebuehr)|\b(?:reise|hotel|buchungsnummer|termin)\b"
)
_BANK_NAME = re.compile(r"bank|sparkasse")


def _amount(transaction: dict[str, Any]) -> float:
    try:
        return float((transaction.get("transactionAmount") or {}).get("amount", 0) or 0)
    except (TypeError, ValueError):
        return 0.0


def _counterparty(transaction: dict[str, Any]) -> str:
    """Creditor (who receives money) of a debit, debtor (who sends money) of a credit.

    A credit whose bank names only the creditor keeps that name.
    """
    creditor = transaction.get("creditorName")
    if _amount(transaction) <= 0:
        return str(creditor or "")
    return str(transaction.get("debtorName") or creditor or "")


class TransactionCategorizer:
    """Categorize banking transactions by keyword matching."""

    def __init__(
        self,
        custom_rules: dict[str, list[str]] | None = None,
        memory: Any | None = None,
    ) -> None:
        """Initialize with default + optional custom rules.

        ``memory`` is a :class:`merchants.MerchantMemory`; its corrections
        (one-off booking answers, then learned merchants) outrank keywords.
        """
        self._memory = memory
        self._own: OwnAccounts | None = None
        self._household: frozenset[str] = frozenset()
        self._rules = {k: list(v) for k, v in CATEGORIZATION_RULES.items()}
        if custom_rules:
            for category, keywords in custom_rules.items():
                existing = self._rules.get(category, [])
                self._rules[category] = list(set(existing + keywords))
        for category, keywords in EXTRA_RULES.items():
            merged = self._rules.get(category, [])
            self._rules[category] = merged + [k for k in keywords if k not in merged]
        self._compile_rules()

    def _compile_rules(self) -> None:
        """Prepare the keyword matchers; call after every change to ``_rules``."""
        compiled = _compile(self._rules.items())
        self._income_rules = tuple((c, m) for c, m in compiled if is_income(c))
        self._area_rules = tuple((c, m) for c, m in compiled if not is_income(c))

    def set_own_accounts(
        self, own: OwnAccounts | None, persons: Iterable[dict[str, Any]] = ()
    ) -> None:
        """The household's accounts: a booking with them is a transfer (#171).

        ``persons`` are the configured household members; a "Transfer" to one
        of them is a transfer as well.
        """
        self._own = own
        names = set(own.names) if own is not None else set()
        for person in persons:
            for field in ("name", "display_name"):
                name = " ".join(str(person.get(field) or "").lower().split())
                if name:
                    names.add(name)
        self._household = frozenset(names)

    def categorize(self, transaction: dict[str, Any]) -> str:
        """Categorize a single transaction.

        Checks remittance info, creditor name, and debtor name
        against keyword patterns.

        Args:
            transaction: Transaction object (normalized format)

        Returns:
            Category slug (a life area, an income area, 'transfers' or 'other')
        """
        return self.resolve(transaction)[0]

    def resolve(self, transaction: dict[str, Any]) -> tuple[str, str | None]:
        """Run the chain; returns ``(category, owner_override)``.

        Order: user corrections / merchant memory -> own account -> keyword
        rules -> income fallback (positive amount) -> ``other``. A merchant's
        learned expense category steps back for a credit whose own words are
        income: the answer was given for what is paid there, not for a salary
        from there. Any other credit keeps netting into that category.
        """
        owner: str | None = None
        if self._memory is not None:
            rule = self._memory.resolve(transaction)
            if rule:
                owner = rule.get("owner") or None
                category = rule.get("category")
                if category and not self._is_income_of_a_payee(transaction, str(category)):
                    return str(category), owner
            # an owner-only rule pins no category: the chain goes on (#44)
        if self._own is not None and self._own.matches(transaction):
            return TRANSFERS, owner
        return self._by_keywords(transaction), owner

    def _is_income_of_a_payee(self, transaction: dict[str, Any], category: str) -> bool:
        """Income from someone whose learned *category* is an expense."""
        if _amount(transaction) <= 0 or not is_spending(category):
            return False
        if (self._memory.booking_rule(transaction) or {}).get("category"):
            return False  # answered for this very booking
        # Not the payee's own name: it is what was learned ("Lohnsteuerhilfeverein").
        text = self._search_text(transaction, with_name=False)
        if is_refund(text):
            return False
        return self._income_by_words(text, fold(text), transaction) is not None

    def _income_by_words(
        self, text: str, folded: str, transaction: dict[str, Any]
    ) -> str | None:
        """The income area a credit's words name, else None.

        An income rule's keyword beats a refund word in the same text; the state
        and wage words do not.
        """
        for category, matcher in self._income_rules:
            if matcher.hits(folded):
                return category
        if is_refund(text) or self._says_transfer(folded, transaction):
            return None
        return earned_income_area(text)

    def _says_transfer(self, folded: str, transaction: dict[str, Any]) -> bool:
        """The text says the money moved between the household's own accounts."""
        text = _TRANSFER_SCHEME.sub(" ", folded)
        if _TRANSFER_WORD.search(text):
            name = _counterparty(transaction)
            business = is_business_name(name) and not _BANK_NAME.search(fold(name))
            # a fee needs somebody to charge it: a company, not a member of the household
            fee = (
                not self._is_us(name)
                and _REBOOKING.search(text)
                and _REBOOKING_WORD.search(text)
            )
            if not business and not fee:
                return True
        # "Transfer" alone is said of any payment: only without a counterparty, or to a member
        return bool(_TRANSFER_WEAK.search(text)) and self._is_us(_counterparty(transaction))

    def _is_us(self, name: str) -> bool:
        """No counterparty named, or a member of the household."""
        name = " ".join(name.lower().split())
        return not name or is_own_name(name, self._household)

    def _search_text(self, transaction: dict[str, Any], *, with_name: bool = True) -> str:
        """The text the rules read, in lower case ("" when there is none).

        ``with_name=False`` leaves the counterparty's name out.
        """
        text = self._processor_text(transaction)
        if text is None:
            text = self._extract_searchable_text(transaction, with_name=with_name)
        return unicodedata.normalize("NFC", text).lower()

    def _by_keywords(self, transaction: dict[str, Any]) -> str:
        text = self._search_text(transaction)
        if not text:
            return CATEGORY_OTHER
        folded = fold(text)
        amount = _amount(transaction)

        if amount < 0:
            for category, matcher in _PRIORITY:
                if matcher.hits(folded):
                    return category

        # Money coming in: income words first, then a refund, only then the
        # areas (a shop's credit nets in its area). Income rules never match
        # money going out ("Zinsen" on a loan is a cost).
        if amount > 0:
            income = self._income_by_words(text, folded, transaction)
            if income:
                return income
            if is_refund(text):
                return INCOME_REFUND
        for category, matcher in self._area_rules:
            if matcher.hits(folded):
                return category
        if self._says_transfer(folded, transaction):
            return TRANSFERS

        if amount < 0:
            for category, matcher in _FALLBACK:
                if matcher.hits(folded):
                    return category

        # Fallback: positive amounts without category -> an income area
        if amount > 0:
            return income_area_for(text)

        return CATEGORY_OTHER

    def update_rules(self, category: str, keywords: list[str]) -> None:
        """Add or update categorization rules for a category."""
        existing = self._rules.get(category, [])
        self._rules[category] = list(set(existing + keywords))
        self._compile_rules()

    def get_rules(self) -> dict[str, list[str]]:
        """Get current categorization rules (deep copy — mutations are safe)."""
        return {category: list(keywords) for category, keywords in self._rules.items()}

    @staticmethod
    def _processor_text(transaction: dict[str, Any]) -> str | None:
        """Text to search for a processor-only line, None for any other line.

        The processor's own name ("PayPal Europe ...") never decides the
        category: only the remittance (the merchant, the order) does. Nothing
        recognisable -> "" -> ``other``, which the question flow picks up.
        """
        names = (transaction.get("creditorName"), transaction.get("debtorName"))
        name = (names[0] or names[1]) if _amount(transaction) <= 0 else (names[1] or names[0])
        if not is_processor_only(str(name or "")):
            return None
        remittance = str(transaction.get("remittanceInformationUnstructured") or "")
        return processor_remittance(remittance)

    @staticmethod
    def _extract_searchable_text(
        transaction: dict[str, Any],
        *,
        with_name: bool = True,
    ) -> str:
        """Extract all searchable text fields from a transaction, one per line.

        Only the counterparty's name is searched. The other side is usually
        the holder, and a surname must not tag every booking of an account.
        A card payment's name comes as "Burger.King/Koblenz": the city is no
        part of it, and it is searched with and without its dots.
        """
        parts = []

        # Remittance information (payment reference)
        remittance = transaction.get("remittanceInformationUnstructured", "")
        if remittance:
            parts.append(str(remittance))

        remittance_array = transaction.get("remittanceInformationUnstructuredArray", [])
        if remittance_array:
            parts.append(" ".join(str(line) for line in remittance_array))

        name = _counterparty(transaction) if with_name else ""
        if name:
            if _amount(transaction) < 0 and is_card_payment(remittance_text(transaction)):
                name = without_city(name)
            parts.append(name)
            if "." in name:
                parts.append(re.sub(r"\.+", " ", name))

        # Additional info
        additional = transaction.get("additionalInformation", "")
        if additional:
            parts.append(str(additional))

        # A line each: no keyword may match across two fields.
        return "\n".join(parts)
