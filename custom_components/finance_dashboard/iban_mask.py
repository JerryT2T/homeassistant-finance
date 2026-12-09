"""The one IBAN masking rule: in free text, and for display.

A spaced IBAN has no fixed end: "DE89 3704 0044 0532 0130 00 Juni" looks to a
plain pattern like one long IBAN, so a greedy pattern also eats the next word
("Juni", "Lohn", "vom", a year) that categorisation needs. The candidate
pattern stays broad (an unspaced Malta IBAN ends in letters, a spaced one has
letter-only groups), and the ISO 13616 checksum picks the real end: the
longest prefix ending at a group boundary whose mod-97 check passes is
masked, the rest of the text stays. When no prefix passes, the candidate is
masked up to the first word that cannot be an IBAN group (letters only and
longer than four, e.g. "Stadtwerke"), so privacy stays the default without
eating the merchant behind a mistyped IBAN. A candidate that is masked
neither way ("KW45 Miete DE89 ...") is rescanned right after its first token,
so a real IBAN it swallowed is still found.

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
_TOKEN = re.compile(r"[A-Z0-9]+", re.I)
_GROUP_LEN = 4  # a spaced IBAN group never has more characters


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


def _fallback_end(candidate: str) -> int:
    """End of a candidate without a valid checksum: before the first plain word.

    A word of letters only that is longer than an IBAN group is never part of
    the IBAN (the candidate pattern split "Stadtwerke" into groups). The first
    token is the country code with what follows it and is never cut.
    """
    for i, token in enumerate(_TOKEN.finditer(candidate)):
        if i and token.group(0).isalpha() and len(token.group(0)) > _GROUP_LEN:
            return len(_SEPARATORS.sub(" ", candidate[: token.start()]).rstrip())
    return len(candidate)


def mask_ibans(text: str, placeholder: str = "[IBAN]") -> str:
    """Replace every IBAN in ``text`` with ``placeholder``; keep what follows it."""
    out: list[str] = []
    pos = 0
    while (match := _IBAN_CAND.search(text, pos)) is not None:
        out.append(text[pos : match.start()])
        candidate = match.group(0)
        end = _iban_end(candidate)
        cut = _fallback_end(candidate) if end is None else end
        if end is not None:
            out.append(placeholder)
            # scan on right behind the IBAN: the rest may start a second one
            pos = match.start() + end
        elif len(_compact(candidate[:cut])) >= _FALLBACK_MIN:
            out.append(placeholder)
            pos = match.start() + cut
        else:
            # No IBAN starts here. Keep only the first token ("KW45") and scan
            # on behind it: the candidate may have swallowed a real IBAN after
            # the plain word ("KW45 Miete DE89 ..."), and no IBAN can start
            # inside the first token (a word boundary is needed).
            first = _TOKEN.match(candidate)
            step = first.end() if first else len(candidate)
            out.append(candidate[:step])
            pos = match.start() + step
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
