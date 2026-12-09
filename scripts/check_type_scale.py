#!/usr/bin/env python3
"""Fail on a text font size outside the type scale (#181).

Every panel component that includes SHARED_CSS gets the scale tokens
``--fd-fs-cap/body/sub/title/hero`` (12/13/14/16/30 px). A literal pixel size
below 20 px in such a file is a text size and must use a token instead; sizes
of 20 px and up are display numbers, emoji or illustrations and may stay
literal. A glyph that is sized like text (a chevron, a close cross) keeps its
literal size when its line carries ``/* icon */``. Nothing is ever below 12 px.

Usage: python scripts/check_type_scale.py   (exit 1 and a list on violations)
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

FRONTEND = Path(__file__).resolve().parent.parent / "custom_components" / "finance_dashboard"
FRONTEND = FRONTEND / "frontend"
_RE_SIZE = re.compile(r"font-size:\s*(\d+(?:\.\d+)?)px")
DISPLAY_MIN = 20.0
FLOOR = 12.0


def violations(root: Path = FRONTEND) -> list[str]:
    """Every literal text size in a component that has the tokens, as ``file:line: size``."""
    out: list[str] = []
    for path in sorted(root.glob("*.js")):
        if not path.name.startswith(("fd-", "finance-")):
            continue
        src = path.read_text(encoding="utf-8")
        has_tokens = "SHARED_CSS" in src
        for no, line in enumerate(src.splitlines(), 1):
            for m in _RE_SIZE.finditer(line):
                px = float(m.group(1))
                if px < FLOOR:
                    out.append(f"{path.name}:{no}: {m.group(0)} is below the {FLOOR:g}px floor")
                elif has_tokens and px < DISPLAY_MIN and "/* icon */" not in line:
                    out.append(f"{path.name}:{no}: {m.group(0)} - use var(--fd-fs-…)")
    return out


def main() -> int:
    found = violations()
    for v in found:
        print(v)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
