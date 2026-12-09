"""The one IBAN masking rule: in free text, and for display.

A spaced IBAN has no fixed end: "DE89 3704 0044 0532 0130 00 Juni" looks to a
plain pattern like one long IBAN, so a greedy pattern also eats the next word
("Juni", "Lohn", "vom", a year) that categorisation needs. The candidate
pattern stays broad (an unspaced Malta IBAN ends in letters, a spaced one has
letter-only groups), and the ISO 13616 checksum picks the real end: the
longest prefix ending at a group boundary whose mod-97 check passes is
masked, the rest of the text stays. When no prefix passes the whole candidate
is masked, so privacy stays the default.

Groups may be separated by one or two spaces or by a dash
("DE89-3704-0044-0532-0130-00"): all three are written in remittance text.

Every free-text masker (AI categorisation, contract query, history import)
and every display mask ("****1234") goes through this module.
"""

from __future__ import annotations

import re

from .account_identity import normalize_iban

# Country code, check digits, then up to nine groups, separated by one or two
# whitespace characters, a dash, or nothing.
_IBAN_CAND = re.compile(r"\b[A-Z]{2}\d{2}(?:(?:\s{1,2}|-)?[A-Z0-9]{1,4}){2,9}\b", re.I)
_SEPARATORS = re.compile(r"[\s-]")
_MIN_LEN = 15  # Norway, the shortest IBAN
_MAX_LEN = 34
# A candidate with no valid checksum is still masked from this length on (the
# old pattern's minimum: country, check digits and three groups of three).
_FALLBACK_MIN = 13


def _compact(text: str) -> str:
    return _SEPARATORS.sub("", text).upper()


def iban_checksum_ok(text: str) -> bool:
    """ISO 13616 mod-97 check of an IBAN (spaces/dashes ignored, any case)."""
    compact = _compact(text)
    if not _MIN_LEN <= len(compact) <= _MAX_LEN or not compact.isalnum():
        return False
    rearranged = compact[4:] + compact[:4]
    try:
        digits = "".join(str(int(ch, 36)) for ch in rearranged)
    except ValueError:
        return False
    return int(digits) % 97 == 1


def _iban_end(candidate: str) -> int | None:
    """Length of the longest prefix of ``candidate`` that is a valid IBAN."""
    for end in range(len(candidate), 3, -1):
        # only at a group boundary inside the candidate, never mid-word
        boundary = end == len(candidate) or candidate[end].isspace() or candidate[end] == "-"
        if boundary and iban_checksum_ok(candidate[:end]):
            return end
    return None


def mask_ibans(text: str, placeholder: str = "[IBAN]") -> str:
    """Replace every IBAN in ``text`` with ``placeholder``; keep what follows it."""
    out: list[str] = []
    pos = 0
    while (match := _IBAN_CAND.search(text, pos)) is not None:
        out.append(text[pos : match.start()])
        end = _iban_end(match.group(0))
        if end is not None:
            out.append(placeholder)
            # scan on right behind the IBAN: the rest may start a second one
            pos = match.start() + end
        elif len(_compact(match.group(0))) >= _FALLBACK_MIN:
            out.append(placeholder)
            pos = match.end()
        else:
            out.append(match.group(0))
            pos = match.end()
    out.append(text[pos:])
    return "".join(out)


def iban_last4(value: object) -> str:
    """The IBAN's last four characters, never more; "" when it has fewer."""
    iban = normalize_iban(str(value) if value is not None else None)
    return iban[-4:] if len(iban) >= 4 else ""


def mask_iban(value: object, empty: str = "") -> str:
    """Display mask "****1234"; ``empty`` when there is no IBAN to show."""
    last4 = iban_last4(value)
    return f"****{last4}" if last4 else empty
