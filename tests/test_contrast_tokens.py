"""Contrast of the shared colour tokens (WCAG 2.x, sRGB) in HA's light and dark theme.

The frontend has no JS test runner. This evaluates the colour-mix() tokens of the
panel's :host block with Home Assistant's default theme colours and checks the pairs
that carry text (>= 4.5:1) or identify an owner as a bar or dot (>= 3:1), plus static
guards that keep text off the tokens that are meant for fills and bars.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "custom_components" / "finance_dashboard" / "frontend"

_BASE = {
    "--error-color": "#db4437",
    "--success-color": "#43a047",
    "--warning-color": "#ffa000",
    "--text-primary-color": "#ffffff",
}
THEMES = {
    "light": {
        **_BASE,
        "--primary-color": "#03a9f4",
        "--primary-text-color": "#212121",
        "--secondary-text-color": "#727272",
        "--card-background-color": "#ffffff",
        "--primary-background-color": "#fafafa",
    },
    "dark": {
        **_BASE,
        "--primary-color": "#03a9f4",
        "--primary-text-color": "#e1e1e1",
        "--secondary-text-color": "#9b9b9b",
        "--card-background-color": "#1c1c1c",
        "--primary-background-color": "#111111",
    },
    "light-new-primary": {
        **_BASE,
        "--primary-color": "#009ac7",
        "--primary-text-color": "#212121",
        "--secondary-text-color": "#727272",
        "--card-background-color": "#ffffff",
        "--primary-background-color": "#fafafa",
    },
    "dark-new-primary": {
        **_BASE,
        "--primary-color": "#009ac7",
        "--primary-text-color": "#e1e1e1",
        "--secondary-text-color": "#9b9b9b",
        "--card-background-color": "#1c1c1c",
        "--primary-background-color": "#111111",
    },
}


def _src(name: str) -> str:
    return (FRONTEND / name).read_text(encoding="utf-8")


def _tokens() -> dict[str, str]:
    """The custom properties of the first :host block in SHARED_CSS."""
    css = _src("fd-shared-styles.js")
    block = re.search(r"\n:host \{\n(.*?)\n\}\n", css, re.S)
    assert block is not None
    body = re.sub(r"/\*.*?\*/", "", block.group(1), flags=re.S)
    return dict(re.findall(r"^\s*(--fd-[\w-]+):\s*(.+?);\s*$", body, re.M))


def _split_top(text: str, sep: str) -> list[str]:
    parts, depth, cur = [], 0, ""
    for ch in text:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == sep and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    parts.append(cur)
    return [p.strip() for p in parts]


def _hex(value: str) -> tuple[float, float, float]:
    v = value.lstrip("#")
    if len(v) == 3:
        v = "".join(c * 2 for c in v)
    return tuple(float(int(v[i : i + 2], 16)) for i in (0, 2, 4))  # type: ignore[return-value]


def _eval(expr: str, toks: dict[str, str], theme: dict[str, str]) -> tuple[float, float, float]:
    expr = expr.strip()
    if expr.startswith("#"):
        return _hex(expr)
    if expr.startswith("var(") and expr.endswith(")"):
        args = _split_top(expr[4:-1], ",")
        name = args[0]
        if name in theme:
            return _eval(theme[name], toks, theme)
        if name in toks:
            return _eval(toks[name], toks, theme)
        assert len(args) > 1, f"unresolved {name}"
        return _eval(",".join(args[1:]), toks, theme)
    if expr.startswith("color-mix(") and expr.endswith(")"):
        space, first, second = _split_top(expr[len("color-mix(") : -1], ",")
        assert space == "in srgb", expr
        colour, pct = first.rsplit(" ", 1)
        p = float(pct.rstrip("%")) / 100
        a, b = _eval(colour, toks, theme), _eval(second, toks, theme)
        return tuple(a[i] * p + b[i] * (1 - p) for i in range(3))  # type: ignore[return-value]
    raise AssertionError(f"cannot evaluate {expr!r}")


def _lum(rgb: tuple[float, float, float]) -> float:
    def ch(v: float) -> float:
        v /= 255
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4

    r, g, b = (ch(v) for v in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _ratio(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    la, lb = _lum(a), _lum(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


TEXT_PAIRS = [
    # text on the accent fill: primary buttons, selected chips, badges (#45)
    ("--fd-on-accent", "--fd-a-fill"),
    ("--fd-on-accent", "--fd-a-fill-hi"),
    # accent as text: links, ghost buttons, accent labels, on the card and its tints
    ("--fd-a-tx", "--fd-card"),
    ("--fd-a-tx", "--fd-a50"),
    ("--fd-a-tx", "--fd-sunk"),
    ("--fd-a-tx", "--fd-page"),
    # status text on its tint, the card and the sunk surface (#47)
    ("--fd-ok-tx", "--fd-ok-bg"),
    ("--fd-near-tx", "--fd-near-bg"),
    ("--fd-over-tx", "--fd-over-bg"),
    ("--fd-ok-tx", "--fd-card"),
    ("--fd-near-tx", "--fd-card"),
    ("--fd-over-tx", "--fd-card"),
    ("--fd-over-tx", "--fd-sunk"),
    ("--fd-danger-tx", "--fd-card"),
    ("--fd-danger-tx", "--fd-sunk"),
    # white text on an identity fill, the desktop chip's text (#48)
    ("--fd-on-person", "--fd-person-a-fill"),
    ("--fd-on-person", "--fd-person-b-fill"),
    ("--fd-on-person", "--fd-person-c-fill"),
    ("--fd-on-person", "--fd-person-d-fill"),
    ("--fd-on-person", "--fd-household-fill"),
    ("--fd-desktop-tx", "--fd-desktop-bg"),
    # "something is missing" badges and the review banner
    ("--fd-attn-tx", "--fd-attn-bg"),
    # accent text on the stronger accent tint (badges)
    ("--fd-a900", "--fd-a50"),
    ("--fd-a900", "--fd-a100"),
    # money in, on the card and on a hovered (sunk) row
    ("--fd-ok-tx", "--fd-sunk"),
    # captions (#181) on every surface and tint they are used on
    *(
        ("--fd-t2", f"--fd-{bg}")
        for bg in ("card", "page", "sunk", "a50", "a100", "ok-bg", "near-bg", "over-bg", "attn-bg")
    ),
]
IDENTITY_HUES = (
    "--fd-person-a",
    "--fd-person-b",
    "--fd-person-c",
    "--fd-person-d",
    "--fd-household",
)
LINE_PAIRS = [(hue, "--fd-card") for hue in IDENTITY_HUES]


@pytest.mark.parametrize("theme", sorted(THEMES))
def test_text_tokens_reach_4_5_to_1(theme: str) -> None:
    toks, colours = _tokens(), THEMES[theme]
    for fg, bg in TEXT_PAIRS:
        ratio = _ratio(_eval(f"var({fg})", toks, colours), _eval(f"var({bg})", toks, colours))
        assert ratio >= 4.5, f"{theme}: {fg} on {bg} is {ratio:.2f}:1"


@pytest.mark.parametrize("theme", sorted(THEMES))
def test_identity_hues_reach_3_to_1_as_bars(theme: str) -> None:
    toks, colours = _tokens(), THEMES[theme]
    for fg, bg in LINE_PAIRS:
        ratio = _ratio(_eval(f"var({fg})", toks, colours), _eval(f"var({bg})", toks, colours))
        assert ratio >= 3.0, f"{theme}: {fg} on {bg} is {ratio:.2f}:1"


def test_on_accent_text_sits_on_the_accent_fill() -> None:
    """#45: --fd-a700 lightens on dark themes; text on an accent background uses --fd-a-fill."""
    for path in sorted(FRONTEND.glob("fd-*.js")):
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r"(?<![-\w])color:\s*var\(--fd-on-accent\)", line):
                assert "var(--fd-a-fill" in line, f"{path.name}:{n}"


def test_states_keep_the_accent_fill_behind_on_accent_text() -> None:
    """#45: :hover / :active inherit the --fd-on-accent text, so a background they set is a fill too
    (the questions page's hover put white on --fd-a900, 1.96:1 in the dark theme)."""
    state = re.compile(r":(?:hover|active|focus-visible|focus|not\(:disabled\))")

    for path in sorted(FRONTEND.glob("*.js")):
        src = re.sub(r"/\*.*?\*/", "", path.read_text(encoding="utf-8"), flags=re.S)
        rules = [
            (sel.strip(), body)
            for sels, body in re.findall(r"([^{};]*)\{([^{}]*)\}", src)
            for sel in sels.split(",")
        ]
        on_accent = {
            state.sub("", sel)
            for sel, body in rules
            if re.search(r"(?<![-\w])color:\s*var\(--fd-on-accent\)", body)
        }
        for sel, body in rules:
            background = re.search(r"(?<![-\w])background(?:-color)?:\s*([^;]+)", body)
            if background and state.sub("", sel) in on_accent:
                assert background.group(1).startswith("var(--fd-a-fill"), f"{path.name}: {sel}"


def test_lovelace_primary_buttons_do_not_put_white_on_the_raw_primary_colour() -> None:
    """The Lovelace cards sit on HA's theme: white on --primary-color (#03a9f4) is 2.6:1."""
    pattern = re.compile(r"background:\s*var\(--primary-color\)[^;]*;\s*color:\s*var\(--text-primary-color")
    for path in sorted(FRONTEND.glob("*.js")):
        assert not pattern.search(path.read_text(encoding="utf-8")), path.name


def test_accent_text_uses_the_text_token() -> None:
    """--fd-a700 and the lighter accent steps are lines and fills; as text --fd-a700 was 3.8:1
    on the card in HA's default light theme, so accent text reads --fd-a-tx."""
    raw = re.compile(r"(?<![-\w])color:\s*var\(--fd-a(?:500|700|300|100|50)\b")
    for path in sorted(FRONTEND.glob("*.js")):
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            assert not raw.search(line), f"{path.name}:{n}"


def test_status_text_uses_the_text_tokens() -> None:
    """#47: the raw status hues are for bars and fills, never 12-13px text."""
    raw = re.compile(r"(?<![-\w])color:\s*var\(--fd-(?:ok|near|over|danger|attn|desktop)[,)]")
    for path in sorted(FRONTEND.glob("fd-*.js")):
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            assert not raw.search(line), f"{path.name}:{n}"


def test_decoration_colour_is_never_text() -> None:
    """#181: --fd-t3 is under 4.5:1; only a chevron may take it as its colour."""
    raw = re.compile(r"(?<![-\w])color:\s*var\(--fd-t3\b")
    for path in sorted(FRONTEND.glob("*.js")):
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            assert not raw.search(line) or ".chev" in line, f"{path.name}:{n}"


def test_status_chip_works_outside_the_panel() -> None:
    """#50: the Lovelace chip has no SHARED_CSS, so it must not read the panel's status tokens."""
    chip = _src("finance-status-chip.js")
    assert "var(--fd-near" not in chip
    assert "var(--fd-over" not in chip
    assert "--chip-wn: var(--warning-color" in chip
    assert "--chip-dg: var(--error-color" in chip
    # loading / success text and the check mark read the mixed token, not HA's raw accent
    assert re.search(r"\.chip\.loading \.label \{ color: var\(--chip-ac-tx\)", chip)
    assert re.search(r"\.chip\.success \.label \{ color: var\(--chip-ac-tx\)", chip)
    assert re.search(r'\.chip\[role="button"\]::before \{[^}]*height: 44px', chip)
