"""Static guards for the design system (#152, #153, #154, #181, #182).

The frontend has no JS test runner; these read the component sources and keep
the shared tokens and classes from drifting back into per-component copies.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "custom_components" / "finance_dashboard" / "frontend"


def _checker():
    path = ROOT / "scripts" / "check_type_scale.py"
    spec = importlib.util.spec_from_file_location("check_type_scale", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _src(name: str) -> str:
    return (FRONTEND / name).read_text(encoding="utf-8")


def test_type_scale_has_no_literal_text_sizes() -> None:
    """#181: text sizes below 20px come from the --fd-fs-* tokens."""
    mod = _checker()
    assert mod.violations() == []


def test_type_scale_check_flags_a_literal(tmp_path: Path) -> None:
    mod = _checker()
    (tmp_path / "fd-x.js").write_text(
        "const S = SHARED_CSS;\n.a { font-size: 13px; }\n"
        ".b { font-size: 18px; } /* icon */\n.c { font-size: 40px; }\n",
        encoding="utf-8",
    )
    (tmp_path / "fd-y.js").write_text(".d { font-size: 11px; }\n", encoding="utf-8")
    found = mod.violations(tmp_path)
    assert len(found) == 2
    assert found[0].startswith("fd-x.js:2:")
    assert found[1].startswith("fd-y.js:1:") and "floor" in found[1]


def test_person_colours_come_from_one_list() -> None:
    """#154: no component keeps its own person palette (person 3 was the over-budget orange)."""
    for path in FRONTEND.glob("fd-*.js"):
        src = path.read_text(encoding="utf-8")
        m = re.search(r"const PERSON_COLORS = (.*);", src)
        if m:
            assert "MEMBER_COLORS" in m.group(1), path.name
            assert "#" not in m.group(1), path.name


def test_scrim_and_status_text_are_tokens() -> None:
    shared = _src("fd-shared-styles.js")
    for token in ("--fd-scrim:", "--fd-on-status:", "--fd-on-person:"):
        assert token in shared
    for name in ("fd-contracts.js", "fd-home.js", "fd-transactions.js", "fd-owner-chip.js"):
        assert not re.search(r"\.scrim \{[^}]*rgba\(", _src(name)), name
    assert "color: #fff" not in _src("fd-review.js")


def test_review_uses_the_shared_buttons() -> None:
    """#153: fd-review's parallel .b/.b.pri/.b.sm system is gone."""
    src = _src("fd-review.js")
    assert not re.search(r'class="b[ "]', src)
    assert not re.search(r"^\.b[\s.\[{:]", src, re.M)
    assert ".chip-btn {" in _src("fd-shared-styles.js")


def test_choice_chips_keep_one_weight() -> None:
    """#153: a selection never switches the font weight (that reflowed the row)."""
    css = re.search(r"const CSS = `(.*?)`;", _src("fd-settings.js"), re.S).group(1)
    selected = r"[^\n]*\[aria-(?:checked|pressed|current)=\"true\"\][^{]*\{[^}]*\}"
    for rule in re.findall(selected, css):
        assert "font-weight" not in rule, rule


def test_account_default_owner_chip_is_not_repeated() -> None:
    """#182: a booking whose owner only comes from its account gets no chip of its own."""
    src = _src("fd-transactions.js")
    body = re.search(r"\n  _ownerChip\(x, idx\) \{(.*?)\n  \}\n", src, re.S)
    assert body is not None
    assert 'owner_source === "account"' in body.group(1)
    assert "tx.desktop_only" not in src
    assert 'params.set("status", "pending")' in src


def test_subpage_motion_and_scroll_restore() -> None:
    """#152: subpages fade in, back restores Start's scroll, the spinner honours reduced motion."""
    shell = _src("finance-dashboard-panel.js")
    assert "_homeScroll = window.scrollY" in shell
    close = re.search(r"\n  _closeSub\(\) \{(.*?)\n  \}\n", shell, re.S)
    assert close is not None and "scrollTo" in close.group(1)
    assert "#viewSub.enter" in shell
    chip = _src("finance-status-chip.js")
    assert re.search(r"prefers-reduced-motion: reduce\)\s*\{\s*\.spinner", chip)
    assert "transition: width" not in _src("fd-questions.js")
