#!/usr/bin/env python3
"""Fail on a text size or corner radius outside the scales (#181, #154).

``SCALE_TOKENS`` in ``fd-shared-styles.js`` is the only place where a text size
(``--fd-fs-*``) or a radius (``--fd-r-*``) is a number. Every other ``font-size``,
``font:`` shorthand, ``font-size="…"`` attribute and ``border-radius`` in
``frontend/*.js`` has to use a token; ``0`` and ``50%`` are fine as radius.
A token that is used but not defined, and a text token below 12 px, fail too.

Usage: python scripts/check_type_scale.py   (exit 1 and a list on violations)
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

FRONTEND = Path(__file__).resolve().parent.parent / "custom_components" / "finance_dashboard"
FRONTEND = FRONTEND / "frontend"
SHARED = "fd-shared-styles.js"
FLOOR = 12.0
_SIZE = r"\d*\.?\d+(?:px|r?em|pt|%)"
_CHECKS = (
    ("--fd-fs-", re.compile(r"\bfont(?:-size)?\s*:\s*([^;{}\"`]*)")),
    ("--fd-fs-", re.compile(r"\bfont-?size\s*=\s*([\"'][^\"']*[\"']|[^;]*)", re.I)),
    ("--fd-r-", re.compile(r"\bborder(?:-\w+)*-radius\s*:\s*([^;{}\"`]*)")),
    ("--fd-r-", re.compile(r"\bborder\w*Radius\s*=\s*([^;]*)")),
)
_LITERAL = re.compile(_SIZE)
_USED = re.compile(r"var\((--fd-(?:fs|r)-[\w-]+)")
_DEFINED = re.compile(r"^\s*(--fd-(?:fs|r)-[\w-]+):\s*(\d+)px;", re.M)


def tokens(root: Path = FRONTEND) -> dict[str, float]:
    """The scale tokens and their pixel values."""
    src = (root / SHARED).read_text(encoding="utf-8")
    block = re.search(r"SCALE_TOKENS = `(.*?)`;", src, re.S)
    return {k: float(v) for k, v in _DEFINED.findall(block.group(1))} if block else {}


def violations(root: Path = FRONTEND) -> list[str]:
    """Every literal size, unknown token and too small text token, as ``file:line: …``."""
    known = tokens(root)
    out = [
        f"{SHARED}: {name} is {px:g}px, below the {FLOOR:g}px floor"
        for name, px in known.items()
        if name.startswith("--fd-fs-") and px < FLOOR
    ]
    for path in sorted(root.glob("*.js")):
        for no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            for prefix, rule in _CHECKS:
                for m in rule.finditer(line):
                    if any(lit != "50%" for lit in _LITERAL.findall(m.group(1))):
                        out.append(f"{path.name}:{no}: {m.group(0).strip()} - use var({prefix}…)")
            for name in _USED.findall(line):
                if name not in known:
                    out.append(f"{path.name}:{no}: {name} is not in SCALE_TOKENS")
    return out


def main() -> int:
    found = violations()
    for v in found:
        print(v)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
