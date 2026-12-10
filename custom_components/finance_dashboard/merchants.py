"""Merchant normalisation and learned merchant memory.

A bank booking names its counterparty in many shapes: DKB card payments carry
``Globus.Markthalle/Koblenz`` with a remittance ``VISA Debitkartenumsatz vom
27.10.2026``, PayPal prefixes ``PAYPAL...BOOKINGKIT/3060985033``, SumUp
terminals ``SumUp...The.Studio/Koblenz``.  :func:`merchant_key` reduces all of
them to one stable, lowercase key so one answered question teaches every
future (and past) booking of that merchant.

The memory stores only merchant keys, categories and an optional owner plus
bookings' ledger ids and counters -- never amounts, IBANs or dates.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import date
from typing import Any

from homeassistant.helpers.storage import Store

from .const import CATEGORY_OTHER, DOMAIN
from .storage_guard import StorageReadOnlyError
from .text_norm import (
    counterparty_name,
    is_processor_only,
    processor_merchant_text,
    remittance_text,
    without_paypal_reference,
)

STORAGE_KEY_MERCHANTS = f"{DOMAIN}_merchants"
STORAGE_VERSION = 1
POINT_EVERY = 7  # answered questions per point (product-concept § Points)
MAX_BOOKING_RULES = 5000

# Payment-processor prefixes that hide the real merchant.
_PROCESSOR_PREFIXES = ("paypal", "pp", "sumup", "sq", "zettle", "payone", "ssp", "lsp")
_LEGAL = {
    "gmbh", "mbh", "se", "ag", "kg", "ohg", "ug", "co", "eg", "ev", "inc",
    "ltd", "llc", "sarl", "bv", "gbr", "kgaa", "und",
}
_NOISE_WORDS = {
    "visa", "debitkartenumsatz", "kartenzahlung", "girocard", "kartenumsatz", "vom",
    "mastercard", "lastschrift", "sepa", "dankt", "danke", "vielen", "online",
    "payment", "zahlung", "debitkarte", "kreditkarte", "karte", "folgenr", "verfalld",
}
_CARD_NOISE = re.compile(
    r"(visa|mastercard|girocard|maestro)?\s*(debit|kredit)?kartenumsatz(\s+vom\s+[\d.]+)?"
    r"|kartenzahlung|\bvom\s+\d{1,2}\.\d{1,2}\.\d{2,4}",
    re.IGNORECASE,
)
_TRANS = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})


def _clean(raw: str) -> list[str]:
    """Raw counterparty text -> list of meaningful lowercase tokens."""
    text = _CARD_NOISE.sub(" ", raw.lower()).translate(_TRANS)
    # DKB card creditors: "Name/City" -- the part after the slash is city or a reference.
    text = text.split("/", 1)[0]
    text = re.sub(r"pp\.\d+\.pp", " ", text)
    text = re.sub(r"[^a-z0-9\s]", " ", text).strip()
    tokens = text.split()
    while len(tokens) > 1 and tokens[0] in _PROCESSOR_PREFIXES:
        tokens.pop(0)
    out = []
    for tok in tokens:
        if tok in _LEGAL or tok in _NOISE_WORDS:
            continue
        # Reference numbers: pure digits or long mixed alphanumerics with digits.
        if tok.isdigit() or (len(tok) >= 6 and any(c.isdigit() for c in tok)):
            continue
        out.append(tok)
    return out


# What a PayPal line without a merchant leaves over ("Ihr Einkauf bei" and nothing
# after it, "Zahlung an"): no merchant, so every such line is a question of its own.
_BARE_MARKERS = {("ihr", "einkauf", "bei"), ("ihr", "einkauf"), ("einkauf", "bei"),
                 ("purchase", "at"), ("an",)}

# Sign-aware counterparty name; kept under its old name for existing callers.
_counterparty = counterparty_name


def merchant_key(tx: dict[str, Any]) -> str:
    """Stable merchant key of a transaction ('' when nothing usable).

    A line whose counterparty is a payment processor itself ("PayPal Europe
    S.a r.l. et Cie") takes the merchant from the remittance text; otherwise
    every purchase through that processor would share one key and one answer.
    """
    counterparty = _counterparty(tx)
    remit = remittance_text(tx, first_line_only=True)
    if is_processor_only(counterparty):
        merchant = without_paypal_reference(processor_merchant_text(remit))
        tokens = _clean(merchant) if merchant else _clean(without_paypal_reference(remit))[:3]
        return "" if tuple(tokens) in _BARE_MARKERS else " ".join(tokens[:4])
    return _named_key(counterparty, remit)


def _named_key(counterparty: str, remit: str) -> str:
    tokens = _clean(counterparty)
    if not tokens:
        tokens = _clean(remit)[:3]
    return " ".join(tokens[:4])


def former_merchant_key(tx: dict[str, Any]) -> str:
    """The key a processor line was learned under before it was read for its merchant.

    "Klarna Bank AB (publ)" was one merchant for every purchase, and so was
    "Ihr Einkauf bei" of the PayPal lines that name none.
    """
    counterparty = _counterparty(tx)
    if not is_processor_only(counterparty):
        return merchant_key(tx)
    remit = remittance_text(tx, first_line_only=True)
    if not is_processor_only(counterparty, before_fillers=True):
        return _named_key(counterparty, remit)
    merchant = processor_merchant_text(remit)
    return " ".join((_clean(merchant) if merchant else _clean(remit)[:3])[:4])


def display_name(tx: dict[str, Any]) -> str:
    """Human-readable merchant name (title-cased key)."""
    key = merchant_key(tx)
    return key.title() if key else ""


def week_id(day: date) -> str:
    iso = day.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


class MerchantMemory:
    """Persisted learning: merchant -> category/owner, one-off booking answers."""

    def __init__(self, hass: Any | None = None, store: Any | None = None) -> None:
        self._store = (
            store if store is not None else Store(hass, STORAGE_VERSION, STORAGE_KEY_MERCHANTS)
        )
        self._data: dict[str, Any] = self._empty()
        # False after a load error: the file is kept, saves are refused.
        self.writable = True

    @staticmethod
    def _empty() -> dict[str, Any]:
        # One-off answers ("bookings") are keyed "<account_key>|<ledger_id>":
        # a ledger id is unique per account only.  ``bookings_scoped`` is False
        # while a file from before that still holds bare ledger ids.
        # ``processors_split`` is False while a rule may still be keyed by a
        # payment processor (see split_processor_rules).
        return {"merchants": {}, "bookings": {}, "bookings_scoped": True,
                "processors_split": True,
                "answered": 0, "points": 0,
                "week": "", "week_answered": 0,
                # answered questions per answerer (person name, "user:<id>" or "");
                # a point is earned by one answerer's own 7th answer
                "answered_by": {},
                # owner decided once for a recurring series:
                # id -> {owner, ledger_ids, explicit}; see series_owner
                "series": {},
                # AI tendency per merchant key: "shared" | "personal"
                "tendencies": {},
                # None = the defaults of ownership.DEFAULT_HOUSEHOLD_CATEGORIES
                "household_categories": None,
                # reconciliation review: confirmed group ids, reviewed_at, snapshots
                "review": {},
                # bank debits the user took out of their PayPal pair (booking refs)
                "paypal_rejected": []}

    async def async_load(self) -> None:
        try:
            data = await self._store.async_load()
        except Exception:
            # Keep the unreadable file: run empty, refuse every save (re-raised
            # so the caller can log it and raise the repair issue).
            self.writable = False
            raise
        self._data = self._empty()
        if isinstance(data, dict):
            for k in self._data:
                if k in data and isinstance(data[k], type(self._data[k])):
                    self._data[k] = data[k]
            hc = data.get("household_categories")
            if isinstance(hc, list):
                self._data["household_categories"] = [str(c) for c in hc]
            if "bookings_scoped" not in data:
                # a file from before: its one-off answers carry bare ledger ids
                self._data["bookings_scoped"] = not self._data["bookings"]
            if "processors_split" not in data:
                self._data["processors_split"] = not self._data["merchants"]
        self._migrate_owner_only_bookings()
        self._migrate_other_merchants()

    def _migrate_owner_only_bookings(self) -> None:
        """Booking rules that only set an owner used to pin the category.

        ``set_booking_owner`` stored the booking's category at that moment
        next to the owner, and a stored category beats merchant memory and
        keywords -- so a booking left at "other" stayed there for good.  A
        user answer can never be "other" (the questions reject it), so every
        "other" rule came from an owner correction: its category is cleared,
        and a rule left with nothing is dropped.  Other categories cannot be
        told apart from real one-off answers and stay.
        """
        bookings = self._data["bookings"]
        for lid in list(bookings):
            rule = bookings[lid]
            if not isinstance(rule, dict):
                bookings.pop(lid)
                continue
            if rule.get("category") == CATEGORY_OTHER:
                rule["category"] = None
                if not rule.get("owner"):
                    bookings.pop(lid)

    def _migrate_other_merchants(self) -> None:
        """Merchant rules with the category "other" block keywords and the AI.

        The review stored one when an uncategorised group was confirmed. A rule
        keeps its owner; one left with nothing is dropped, and with it the
        "confirmed" mark of its group: nothing was answered there.
        """
        merchants = self._data["merchants"]
        confirmed = self._data["review"].get("confirmed")
        for key, rule in list(merchants.items()):
            if rule.get("category") != CATEGORY_OTHER:
                continue
            rule["category"] = None
            rule.pop("source", None)
            if not rule.get("owner"):
                merchants.pop(key)
                if isinstance(confirmed, dict):
                    confirmed.pop(f"merchant:{key}", None)

    async def async_save(self) -> None:
        if not self.writable:
            # The refused change must not live on in memory either (a re-derive
            # would show it until the next restart): back to the empty state
            # the failed load left.
            self._data = self._empty()
            raise StorageReadOnlyError(STORAGE_KEY_MERCHANTS)
        await self._store.async_save(self._data)

    def check_writable(self) -> None:
        """Raise :class:`StorageReadOnlyError` before a change that could not be saved."""
        if not self.writable:
            raise StorageReadOnlyError(STORAGE_KEY_MERCHANTS)

    # --- one-off answers: keyed by account and ledger id --------------------
    @staticmethod
    def booking_ref(tx: dict[str, Any]) -> str | None:
        """``"<account_key>|<ledger_id>"`` of a booking, the key of its one-off answer."""
        lid = tx.get("_ledger_id")
        return f"{tx.get('_account_key') or ''}|{lid}" if lid else None

    @property
    def bookings_scoped(self) -> bool:
        return bool(self._data.get("bookings_scoped", True))

    def scope_bookings(self, holders: dict[str, list[str]]) -> bool:
        """Re-key bare-ledger-id answers to ``"<account_key>|<ledger_id>"``. Runs once.

        ``holders``: ledger id -> the account keys whose ledger holds it.  An
        answer on an id two accounts share used to apply to both, so it is
        copied to each (no answer changes meaning); from now on a new answer
        reaches one account only.  An answer on an id no account holds any
        more is dropped.  A key already carrying an account stays.
        """
        if self.bookings_scoped:
            return False
        bookings = self._data["bookings"]
        scoped: dict[str, Any] = {}
        for key, rule in bookings.items():
            if "|" in key:
                scoped[key] = rule
                continue
            for akey in holders.get(key, ()):
                ref = f"{akey}|{key}"
                if ref not in bookings:  # an answer already scoped is newer
                    scoped[ref] = dict(rule)
        # copies can outgrow the cap: keep the newest answers
        excess = len(scoped) - MAX_BOOKING_RULES
        if excess > 0:
            scoped = dict(list(scoped.items())[excess:])
        self._data["bookings"] = scoped
        self._data["bookings_scoped"] = True
        return True

    @property
    def processors_split(self) -> bool:
        return bool(self._data.get("processors_split", True))

    def split_processor_rules(self, rows: Iterable[tuple[str, dict[str, Any]]]) -> bool:
        """Hand a rule learned for a payment processor down to the merchants behind it. Once.

        ``rows``: ``(booking ref, booking)`` of the whole ledger. What the user
        answered keeps applying to every booking it reached: under the
        booking's merchant now, or as a one-off answer where the line names
        none or where that merchant also has bookings the rule never reached (a
        card payment made there directly). A category the AI gave is not handed
        down: it was asked about one of the merchants only, so the others are
        asked about on their own.
        Nothing a merchant or a booking already has is replaced.
        """
        if self.processors_split:
            return False
        merchants, bookings = self._data["merchants"], self._data["bookings"]
        before, current = dict(merchants), set()
        replaced: set[str] = set()
        keyed = [(ref, merchant_key(tx), former_merchant_key(tx)) for ref, tx in rows]
        formers: dict[str, set[str]] = {}
        for _ref, new, old in keyed:
            formers.setdefault(new, set()).add(old)
        for ref, new, old in keyed:
            current.add(new)
            rule = before.get(old) if old != new else None
            if not rule:
                continue
            replaced.add(old)
            category = None if rule.get("source") == "ai" else rule.get("category")
            owner = rule.get("owner")
            if not category and not owner:
                continue
            handed = {"category": category, **({"owner": owner} if owner else {})}
            if new in before:
                continue
            if new and formers[new] == {old}:
                merchants[new] = handed
            else:
                own = {k: v for k, v in (bookings.get(ref) or {}).items() if v}
                self._store_booking(ref, {**handed, **own})
        for old in replaced - current:
            merchants.pop(old, None)
        self._data["processors_split"] = True
        return True

    # --- lookups (used inside the categorisation chain) -------------------
    def booking_rule(self, tx: dict[str, Any]) -> dict[str, Any] | None:
        ref = self.booking_ref(tx)
        if not ref:
            return None
        bookings = self._data["bookings"]
        rule = bookings.get(ref)
        if rule is None and not self.bookings_scoped:
            # not yet re-keyed (no ledger to scope against): the old bare key
            rule = bookings.get(tx.get("_ledger_id"))
        return rule

    def merchant_rule(self, tx: dict[str, Any]) -> dict[str, Any] | None:
        key = merchant_key(tx)
        return self._data["merchants"].get(key) if key else None

    def resolve(self, tx: dict[str, Any]) -> dict[str, Any] | None:
        """Correction for ``tx``: a one-off booking answer beats merchant memory.

        Category and owner are resolved separately: an owner-only booking rule
        keeps the merchant's category, and a booking answer without an owner
        keeps the merchant's owner.
        """
        b = self.booking_rule(tx) or {}
        m = self.merchant_rule(tx) or {}
        category = b.get("category") or m.get("category")
        owner = b.get("owner") or m.get("owner")
        return {"category": category, "owner": owner} if (category or owner) else None

    # --- learning ---------------------------------------------------------
    def learn_merchant(
        self, key: str, category: str, owner: str | None = None, *, source: str | None = None
    ) -> None:
        """Store a merchant rule; ``source="ai"`` marks an AI suggestion.

        A user answer calls this without ``source`` and so always replaces an
        AI entry; the AI never replaces an existing entry (see
        :meth:`learn_ai_merchant`).
        """
        rule: dict[str, Any] = {"category": category}
        if owner:
            rule["owner"] = owner
        if source:
            rule["source"] = source
        # Re-insert so the merchant moves to the end: insertion order is the history order.
        self._data["merchants"].pop(key, None)
        self._data["merchants"][key] = rule

    def learn_ai_merchant(self, key: str, category: str) -> bool:
        """Learn an AI-sourced merchant category unless a rule already exists."""
        existing = self._data["merchants"].get(key)
        if existing is not None:
            if existing.get("category"):
                return False
            # an owner-only rule (a user's ownership answer) gains the AI category
            existing.update(category=category, source="ai")
            return True
        self.learn_merchant(key, category, source="ai")
        return True

    def set_merchant_owner(self, key: str, owner: str | None) -> None:
        """Owner of a merchant ("für alle von X merken"); category/source stay.

        ``None`` removes the owner; a rule left with nothing is dropped.
        """
        rules = self._data["merchants"]
        rule = rules.get(key)
        if owner:
            if rule is None:
                rules[key] = {"category": None, "owner": owner}
            else:
                rule["owner"] = owner
            return
        if rule is not None:
            rule.pop("owner", None)
            if not rule.get("category"):
                rules.pop(key, None)

    def set_booking_owner(self, ref: str, owner: str | None) -> None:
        """One-off owner of a booking; its category is left to the chain.

        ``ref`` is the booking's ``"<account_key>|<ledger_id>"`` (see
        :meth:`booking_ref`).  No category is stored: the booking keeps
        following merchant memory, keywords and AI.  ``None`` removes the
        owner; a rule left with nothing is dropped.
        """
        bookings = self._data["bookings"]
        rule = bookings.get(ref)
        if rule is None and not self.bookings_scoped:
            # not yet re-keyed: continue the old bare-id answer (its category stays)
            # (copied: another account may still hold the bare answer)
            bare = bookings.get(ref.partition("|")[2])
            if bare is not None:
                rule = dict(bare)
                self._store_booking(ref, rule)
        if owner:
            if rule is None:
                self._store_booking(ref, {"category": None, "owner": owner})
            else:
                rule["owner"] = owner
        elif rule is not None:
            rule.pop("owner", None)
            if not rule.get("category"):
                bookings.pop(ref, None)
                if not self.bookings_scoped:
                    bookings.pop(ref.partition("|")[2], None)  # else the bare owner comes back

    def learn_booking(self, ref: str, category: str, owner: str | None = None) -> None:
        """One-off category answer; an earlier owner stays unless ``owner`` is given.

        ``ref`` as in :meth:`set_booking_owner`.  ``owner=""`` is the explicit
        "like the account" choice and clears it.
        """
        prev = self._data["bookings"].get(ref)
        if prev is None and not self.bookings_scoped:
            prev = self._data["bookings"].get(ref.partition("|")[2])
        rule: dict[str, Any] = {"category": category}
        kept = (prev or {}).get("owner") if owner is None else owner
        if kept:
            rule["owner"] = kept
        self._store_booking(ref, rule)

    def _store_booking(self, ref: str, rule: dict[str, Any]) -> None:
        bookings = self._data["bookings"]
        if len(bookings) >= MAX_BOOKING_RULES and ref not in bookings:
            bookings.pop(next(iter(bookings)))
        bookings[ref] = rule

    def rename_bookings(self, renames: dict[str, str]) -> bool:
        """One-off answers and rejected PayPal pairs follow a booking whose ledger id changed.

        ``renames`` maps ``"<account_key>|<old id>"`` to ``"<account_key>|<new id>"``.
        A file not yet re-keyed (:meth:`scope_bookings`) still holds bare ids;
        those follow the bare rename, as before.
        """
        rejected = self._data["paypal_rejected"]
        moved = any(ref in renames for ref in rejected)
        if moved:
            self._data["paypal_rejected"] = list(
                dict.fromkeys(renames.get(ref, ref) for ref in rejected)
            )
        pairs = dict(renames)
        if not self.bookings_scoped:
            pairs.update({o.partition("|")[2]: n.partition("|")[2] for o, n in renames.items()})
        bookings = self._data["bookings"]
        if not any(k in pairs for k in bookings):
            return moved
        self._data["bookings"] = {pairs.get(k, k): v for k, v in bookings.items()}
        return True

    def rename_series_members(self, renames: dict[str, str]) -> bool:
        """Series member lists follow bookings whose ledger id changed.

        ``renames`` maps ``"<account_key>|<old id>"`` to ``"<account_key>|<new id>"``,
        the form ``learn_series_owner`` stores.
        """
        changed = False
        for rule in self._data["series"].values():
            members = rule.get("ledger_ids") or []
            if any(m in renames for m in members):
                rule["ledger_ids"] = sorted({renames.get(m, m) for m in members})
                changed = True
        return changed

    # --- ownership signals (series decision, AI tendency, category default) --
    def learn_series_owner(
        self, series_id: str, owner: str, ledger_ids: list[str] | None = None
    ) -> None:
        """A recurring series decided once: ``owner`` applies to all its bookings.

        ``ledger_ids`` are the series' bookings as ``"<account_key>|<ledger_id>"``
        (what ``recurring`` reports), so variants of the series are reached too.
        """
        self._data["series"][series_id] = {
            "owner": owner,
            "ledger_ids": sorted({str(i) for i in ledger_ids or []})[:2000],
            "explicit": True,
        }

    def forget_series_owner(self, series_id: str) -> bool:
        return self._data["series"].pop(series_id, None) is not None

    def forget_series_owners(self, refs: set[str], sids: set[str]) -> bool:
        """A later owner answer for the bookings ``refs`` ends what was decided for them.

        The series ``sids`` (those the detector finds the bookings in) lose their
        decision; any other decision only loses these member bookings.
        """
        changed = False
        for sid, rule in list(self._data["series"].items()):
            members = rule.get("ledger_ids") or []
            kept = [m for m in members if m not in refs]
            if sid in sids or (members and not kept):
                del self._data["series"][sid]
            elif len(kept) < len(members):
                rule["ledger_ids"] = kept
            else:
                continue
            changed = True
        return changed

    def series_owner(
        self, tx: dict[str, Any], sid: str = "", *, old: bool = False
    ) -> str | None:
        """Decided owner of the series ``tx`` belongs to (by id or by member booking).

        ``sid``: the series the detector finds the booking in. The payee alone
        is no member: a one-off purchase at the same payee is not the series.

        ``old``: the decisions without the ``explicit`` mark instead. The review
        used to store one for every series confirmed, also for an owner nobody
        picked, so they keep the rank they had then (``_series_owner_old``).
        """
        series = {
            s: rule for s, rule in self._data["series"].items() if bool(rule.get("explicit")) != old
        }
        if not series:
            return None
        if sid and sid in series:
            return series[sid].get("owner") or None
        lid = tx.get("_ledger_id")
        if lid:
            ref = f"{tx.get('_account_key') or ''}|{lid}"
            for rule in series.values():
                if ref in rule.get("ledger_ids", ()):
                    return rule.get("owner") or None
        return None

    def series_decisions(self) -> dict[str, dict[str, Any]]:
        return dict(self._data["series"])

    def learn_tendency(self, key: str, tendency: str) -> bool:
        if tendency not in ("shared", "personal") or not key:
            return False
        if self._data["tendencies"].get(key) == tendency:
            return False
        self._data["tendencies"][key] = tendency
        return True

    def tendency(self, tx: dict[str, Any]) -> str | None:
        key = merchant_key(tx)
        return self._data["tendencies"].get(key) if key else None

    def household_categories(self) -> tuple[str, ...]:
        from .ownership import DEFAULT_HOUSEHOLD_CATEGORIES

        cats = self._data["household_categories"]
        return tuple(cats) if cats is not None else DEFAULT_HOUSEHOLD_CATEGORIES

    def set_household_categories(self, categories: list[str] | None) -> None:
        """``None`` restores the defaults."""
        self._data["household_categories"] = None if categories is None else list(categories)

    def paypal_link_rejected(self, tx: dict[str, Any]) -> bool:
        """Whether the user said this bank debit is no mirror of a PayPal line."""
        rejected = self._data["paypal_rejected"]
        return bool(rejected) and self.booking_ref(tx) in rejected

    def set_paypal_link_rejected(self, ref: str, rejected: bool) -> bool:
        """Take a bank debit (its :meth:`booking_ref`) out of its PayPal pair, or put it back.

        False when nothing changed.
        """
        refs = self._data["paypal_rejected"]
        if rejected == (ref in refs):
            return False
        if not rejected:
            refs.remove(ref)
            return True
        if len(refs) >= MAX_BOOKING_RULES:
            refs.pop(0)
        refs.append(ref)
        return True

    def review_state(self) -> dict[str, Any]:
        """The reconciliation review's persisted state (live dict)."""
        return self._data["review"]

    def forget_merchant(self, key: str) -> bool:
        return self._data["merchants"].pop(key, None) is not None

    def record_answer(self, today: date, who: str | None = None) -> bool:
        """Count one answered question of ``who``; True when it earns a point.

        A point belongs to the person who answered (product-concept § Points):
        it is earned by that answerer's own 7th answer, not by whoever answers
        the household's 7th.  ``who`` is a person name, ``"user:<id>"`` for an
        HA user without a person, or ``None`` for an answer without a user.
        The household counters (``answered``, the weekly quota, ``points``)
        keep counting every answer.
        """
        wid = week_id(today)
        if self._data["week"] != wid:
            self._data["week"], self._data["week_answered"] = wid, 0
        self._data["answered"] += 1
        self._data["week_answered"] += 1
        by = self._data["answered_by"]
        key = who or ""
        by[key] = int(by.get(key) or 0) + 1
        if by[key] % POINT_EVERY == 0:
            self._data["points"] += 1
            return True
        return False

    def answered_of(self, who: str | None) -> int:
        """Answers counted for ``who`` (see :meth:`record_answer`)."""
        return int(self._data["answered_by"].get(who or "") or 0)

    def week_answered(self, today: date) -> int:
        return self._data["week_answered"] if self._data["week"] == week_id(today) else 0

    @property
    def answered(self) -> int:
        return int(self._data["answered"])

    @property
    def points(self) -> int:
        return int(self._data["points"])

    def known_merchants(self) -> dict[str, dict[str, Any]]:
        return dict(self._data["merchants"])

    def history(self, limit: int = 500) -> dict[str, Any]:
        """Learned merchant categories, newest first, plus per-source counts."""
        merchants = self._data["merchants"]
        items = [
            {
                "merchant": key,
                "category": rule.get("category"),
                "owner": rule.get("owner"),
                "source": "ai" if rule.get("source") == "ai" else "user",
            }
            for key, rule in reversed(merchants.items())
        ]
        ai = sum(1 for i in items if i["source"] == "ai")
        return {
            "items": items[:limit],
            "total": len(items),
            "by_user": len(items) - ai,
            "by_ai": ai,
            "bookings": len(self._data["bookings"]),
        }
