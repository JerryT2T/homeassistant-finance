"""One reader for amounts written as text (statement exports, spreadsheet cells).

German and English notations both occur in the same household's files:
"1.234,56", "1,234.56", "1.200" (German thousands), "12,50", "89,00-".
The history import and the budget-sheet import share this parser so the same
text never yields two different numbers.  Pure: no Home Assistant imports.
"""

from __future__ import annotations

import math
import re
from typing import Any

# What a spreadsheet cell holding nothing but an amount looks like once its
# whitespace is gone: optional sign, digits with separators, an optional
# trailing minus and an optional currency.  "2x50" or "50 (Hälfte)" is no amount.
_PLAIN_AMOUNT = re.compile(r"(?:€|EUR)?[+-]?(?:€|EUR)?[\d.,]*\d[\d.,]*-?(?:€|EUR)?", re.I)


def parse_amount(value: Any) -> float | None:
    """Signed amount from "1.234,56", "-89,00", "89,00-", "1,234.56", "+12.5 EUR"."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) else None
    text = str(value or "").strip().replace("\u00a0", " ")
    if not text:
        return None
    negative = bool(
        re.search(r"(^|[^\d])-\s*\d|\d\s*-$|\d\s*S$|\(", text.strip())
    )
    text = re.sub(r"[^\d.,]", "", text)
    if not text or not re.search(r"\d", text):
        return None
    if "," in text and "." in text:
        decimal = "," if text.rfind(",") > text.rfind(".") else "."
    elif "," in text:
        decimal = "," if _single_decimal(text, ",") else ""
    elif "." in text:
        decimal = "." if _single_decimal(text, ".") else ""
    else:
        decimal = ""
    if decimal:
        thousands = "." if decimal == "," else ","
        text = text.replace(thousands, "").replace(decimal, ".")
    else:
        text = text.replace(".", "").replace(",", "")
    try:
        number = float(text)
    except ValueError:
        return None
    return -number if negative else number


def _single_decimal(text: str, sep: str) -> bool:
    """Whether the only separator is a decimal mark, not a thousands group.

    Exactly three digits behind it are a thousands group ("1.200"), unless
    nothing but a zero stands before it ("0,125"), which no thousands
    notation writes.  Any other count is a decimal ("12,5", "12,50", "1,2345").
    """
    if text.count(sep) != 1:
        return False
    head, tail = text.split(sep)
    if not tail:
        return False
    return len(tail) != 3 or head in ("", "0")


def parse_plain_amount(value: Any) -> float | None:
    """:func:`parse_amount` for a cell that must hold an amount and nothing else.

    Free text with digits in it ("2x50", "50 (Hälfte)", "ab 2026") is refused
    (None) instead of being read as 250, -50 or 2026.
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return parse_amount(value)
    compact = re.sub(r"\s+", "", str(value).replace("\u00a0", ""))
    if not compact or not _PLAIN_AMOUNT.fullmatch(compact):
        return None
    return parse_amount(compact)
