"""Mask IBANs in free text, and only the IBAN.

A spaced IBAN has no fixed end: "DE89 3704 0044 0532 0130 00 Juni" looks to a
plain pattern like one long IBAN, so a greedy pattern also eats the next word
("Juni", "Lohn", "vom") that categorisation needs. The candidate pattern stays
broad (an unspaced Malta IBAN ends in letters), and the ISO 13616 checksum
picks the real end: the longest prefix ending at a word boundary whose mod-97
check passes is masked, the rest of the text stays. When no prefix passes the
whole candidate is masked, so privacy stays the default.
"""

from __future__ import annotations

import re

# Country code, check digits, then up to nine groups (optionally spaced).
_IBAN_CAND = re.compile(r"\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]{1,4}){2,9}\b", re.I)
_MIN_LEN = 15  # Norway, the shortest IBAN
_MAX_LEN = 34
# A candidate with no valid checksum is still masked from this length on (the
# old pattern's minimum: country, check digits and three groups of three).
_FALLBACK_MIN = 13


def iban_checksum_ok(text: str) -> bool:
    """ISO 13616 mod-97 check of an IBAN (spaces ignored, case-insensitive)."""
    compact = "".join(text.split()).upper()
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
        # only at a word boundary inside the candidate, never mid-word
        if (end == len(candidate) or candidate[end].isspace()) and iban_checksum_ok(
            candidate[:end]
        ):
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
        elif len("".join(match.group(0).split())) >= _FALLBACK_MIN:
            out.append(placeholder)
            pos = match.end()
        else:
            out.append(match.group(0))
            pos = match.end()
    out.append(text[pos:])
    return "".join(out)
