"""Static guards for the design system (#152, #153, #154, #178, #181, #182, #183).

The frontend has no JS test runner; these read the component sources and keep
the shared tokens and classes from drifting back into per-component copies.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "custom_components" / "finance_dashboard" / "frontend"
LOVELACE_CARDS = (
    "fd-budget-config.js",
    "fd-categorize.js",
    "finance-dashboard-card.js",
    "finance-status-chip.js",
)


def _checker():
    path = ROOT / "scripts" / "check_type_scale.py"
    spec = importlib.util.spec_from_file_location("check_type_scale", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _src(name: str) -> str:
    return (FRONTEND / name).read_text(encoding="utf-8")


def test_type_and_radius_scale_have_no_literals() -> None:
    """#181 / #154: every text size and every radius in the frontend is a scale token."""
    found = _checker().violations()
    assert found == [], "\n".join(found)


def test_scale_check_flags_literals(tmp_path: Path) -> None:
    mod = _checker()
    (tmp_path / "fd-shared-styles.js").write_text(
        "const SCALE_TOKENS = `\n  --fd-fs-cap: 11px;\n  --fd-r-sm: 8px;\n`;\n", encoding="utf-8"
    )
    (tmp_path / "fd-x.js").write_text(
        ".a { font-size: 13px; }\n"
        ".b { font: 500 1.2em/1 sans-serif; }\n"
        ".c { border-radius: 18px 18px 0 0; }\n"
        'el.style.borderRadius = "4px";\n'
        '<text font-size="10px">\n'
        ".d { font-size: var(--fd-fs-gone); }\n"
        ".ok { font-size: clamp(var(--fd-fs-cap), 4cqw, var(--fd-fs-cap)); font: inherit; }\n"
        ".ok2 { border-radius: 50%; } .ok3 { border-radius: 0; width: 13px; }\n",
        encoding="utf-8",
    )
    found = mod.violations(tmp_path)
    assert "floor" in found[0]
    assert [f.split(" ")[0] for f in found[1:]] == [f"fd-x.js:{n}:" for n in range(1, 7)]


def test_lovelace_cards_carry_the_scale() -> None:
    """#181: these render outside the panel, so nothing else gives them the tokens."""
    for name in LOVELACE_CARDS:
        assert "window._fd.SCALE_TOKENS" in _src(name), name
    assert "  SCALE_TOKENS,\n" in _src("fd-shared-styles.js").split("window._fd = {")[1]


def _css_rules(src: str) -> list[tuple[str, str]]:
    """(selector, declarations) of every flat CSS rule in a component source."""
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    rule = re.compile(r"^\s*((?:@[^{}]*\{\s*)?[.#:\w\[][^{}]*)\{([^{}]*:[^{}]*)\}", re.M)
    return [(sel.strip(), body) for sel, body in rule.findall(src)]


def test_cards_come_from_the_shared_class() -> None:
    """#154: no component draws a card of its own (card background + radius + border/shadow)."""
    # overlays and form fields are no cards
    surfaces = re.compile(r"\.(sheet|dlg|pop|toast|live|rfq|celebrate)\b|\b(input|select|kbd)\b")
    drawn = re.compile(r"border-radius|box-shadow|background|(?<![-\w])border:")
    for path in sorted(FRONTEND.glob("*.js")):
        if path.name == "fd-shared-styles.js":
            continue
        for sel, body in _css_rules(path.read_text(encoding="utf-8")):
            where = f'{path.name}: {sel} - use class="card" and keep only spacing here'
            if re.search(r"(^|[\s>])\.card$", sel):
                assert not drawn.search(body), where
            own_box = (
                re.search(r"background:\s*var\(--fd-card(-bg)?\)", body)
                and re.search(r"border-radius:\s*var\(--fd-(r-md|r-lg|r-xl|card-r)\)", body)
                and re.search(r"box-shadow:|(?<![-\w])border:", body)
            )
            assert not own_box or surfaces.search(sel), where
    for name in ("fd-budget-config.js", "fd-categorize.js", "finance-dashboard-card.js"):
        assert "<ha-card" in _src(name), name


def test_dialogs_are_opaque() -> None:
    """#154: a modal is no .card - a theme's see-through ha-card-background would show the page."""
    src = _src("fd-questions.js")
    modal = re.search(r"\n  _celebrateHtml\(\) \{(.*?)\n  \}\n", src, re.S)
    assert modal is not None
    assert not re.search(r'class="(?:[^"]* )?card[ "]', modal.group(1))
    assert re.search(r"\.celebrate \.center \{[^}]*background: var\(--fd-card\);", src)


def test_text_is_never_dimmed_with_opacity() -> None:
    """#181: opacity takes a caption under 4.5:1; mute by colour. Controls that are disabled or
    busy may dim, and so may the parts listed here, which carry no text."""
    inactive = re.compile(r"disabled|busy")
    no_text = re.compile(r"\.(spark|col|confetti|spinner|dot)$|\.nm i$")
    for path in sorted(FRONTEND.glob("*.js")):
        src = re.sub(r"/\*.*?\*/", "", path.read_text(encoding="utf-8"), flags=re.S)
        for sels, body in re.findall(r"([^{};]*)\{([^{}]*)\}", src):
            if not re.search(r"(?<![-\w])opacity:\s*0?\.\d", body):
                continue
            for sel in re.split(r",(?![^(]*\))", sels):
                sel = sel.strip()
                assert inactive.search(sel) or no_text.search(sel), f"{path.name}: {sel}"


def test_no_literal_colours_in_the_components() -> None:
    """#154: colours are tokens. Black/white (mixing) and an HA variable's fallback may stay."""
    ha_fallback = re.compile(r"var\(--(?!fd-)[\w-]+,\s*(?:#[0-9a-fA-F]{3,8}|rgba?\([^()]*\))\)")
    colour = re.compile(
        r"(?<!&)#(?!(?:000|fff)\b)(?:[0-9a-fA-F]{6}|[0-9a-fA-F]{3})(?![\w-])|\b(?:rgb|hsl)a?\("
    )
    comment = re.compile(r"/\*.*?\*/", re.S)
    for path in sorted(FRONTEND.glob("*.js")):
        if path.name == "fd-shared-styles.js":
            continue
        src = path.read_text(encoding="utf-8")
        src = comment.sub(lambda m: "\n" * m.group(0).count("\n"), src)  # keep the line numbers
        for n, line in enumerate(src.splitlines(), 1):
            code = ha_fallback.sub("", re.sub(r"(^|\s)//.*", "", line))
            assert not colour.search(code), f"{path.name}:{n}: {line.strip()[:120]}"


def test_breakpoints_come_from_the_documented_list() -> None:
    """#154: 520 / 640 / 760 / 900 / 1024, nothing in between (fd-shared-styles)."""
    allowed = {519, 520, 639, 640, 759, 760, 899, 900, 1023, 1024}
    for path in sorted(FRONTEND.glob("*.js")):
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            for px in re.findall(r"\((?:min|max)-width:\s*(\d+)px\)", line):
                assert int(px) in allowed, f"{path.name}:{n}: {px}px"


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


CONTROLS = r"\.(?:btn|chip-btn|seg|sw|ib|lnk)"


def _flat_rules(src: str) -> list[tuple[str, str]]:
    """(one selector, declarations), rules inside @media and @container included."""
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    out = []
    for sels, body in re.findall(r"([^{};`]*)\{([^{}]*)\}", src):
        out += [(s.strip(), body) for s in re.split(r",(?![^(]*\))", sels) if s.strip()]
    return out


def test_controls_are_drawn_once() -> None:
    """#153: button, chip, segment, switch, icon button and link look the same on every page."""
    shared = _src("fd-shared-styles.js")
    for rule in (".btn {", ".chip-btn {", ".seg {", ".seg > button {", ".sw {", ".ib {", ".lnk {"):
        assert len(re.findall(r"^" + re.escape(rule), shared, re.M)) == 1, rule
    target = re.compile(rf"{CONTROLS}(?![\w-])[^\s>+~]*(?:\s*>?\s*button(?![\w-])[^\s>+~]*)?$")
    look = re.compile(
        r"(?<![-\w])(background(?:-color)?|color|font-weight|min-height|height|transition"
        r"|border|box-shadow|opacity|outline):"
    )
    # the AI button inside a text field: smaller to fit, .hit gives it the 44px target
    allowed = {("fd-contracts.js", ".aib.btn")}
    for path in sorted(FRONTEND.glob("*.js")):
        if path.name == "fd-shared-styles.js":
            continue
        for sel, body in _flat_rules(path.read_text(encoding="utf-8")):
            if not target.search(sel) or (path.name, sel) in allowed or "[aria-busy" in sel:
                continue
            found = look.findall(body)
            assert not found, f"{path.name}: {sel} sets {found} - that belongs to the shared class"


def test_control_look_alikes_stay_gone() -> None:
    """#153: the per-page copies of the shared controls."""
    gone = {
        "fd-contracts.js": r"fbtn",
        "fd-home.js": r"sgc",
        "fd-questions.js": r"primary|ghost|toggle|link",
        "fd-cycle-detail.js": r"link",
    }
    for name, classes in gone.items():
        assert not re.search(rf'class="(?:{classes})["\s]', _src(name)), name
    assert 'class="btn" data-act="planwizard"' in _src("fd-budget-plan.js")


def test_hidden_attribute_hides_every_control() -> None:
    """#153: .btn and friends set a display, which beats the browser's own [hidden] rule.

    Without the shared rule "Skip" showed on the last open question.
    """
    rules = _flat_rules(_src("fd-shared-styles.js"))
    assert ("[hidden]", "display: none !important;") in [(s, b.strip()) for s, b in rules]
    assert "${window._fd.SHARED_CSS}" in _src("fd-questions.js")


def test_local_rules_do_not_restyle_control_modifiers() -> None:
    """#153: a bare `.add { … }` in a component also hits every shared `.chip-btn.add`."""
    shared = _src("fd-shared-styles.js")
    modifiers = {
        m for sel, _ in _flat_rules(shared) for m in re.findall(rf"{CONTROLS}\.([\w-]+)", sel)
    }
    assert {"add", "ghost", "text", "danger", "sm", "inline"} <= modifiers
    for path in sorted(FRONTEND.glob("*.js")):
        if path.name == "fd-shared-styles.js" or "SHARED_CSS" not in path.read_text("utf-8"):
            continue
        for sel, _ in _flat_rules(path.read_text(encoding="utf-8")):
            own = re.fullmatch(r"\.([\w-]+)(?:[:\[].*)?", sel)
            assert not own or own.group(1) not in modifiers, f"{path.name}: scope {sel}"


def test_every_control_is_a_44px_target() -> None:
    """#153: no control shrinks its target, whatever its look."""
    shared = _src("fd-shared-styles.js")
    base = re.search(
        r"^:where\(button, select, summary, textarea, input[^{]*\{([^}]*)\}", shared, re.M
    )
    assert base is not None and "min-height: var(--fd-touch)" in base.group(1)
    assert "@media (pointer: coarse) { .btn.sm { min-height: var(--fd-touch); } }" in shared
    # these look smaller; the note says where the target comes from
    smaller = {
        ("fd-contracts.js", "aib"): 'class="btn ghost sm hit aib"',
        ("fd-owner-chip.js", "chip"): "chip hit",
        ("finance-status-chip.js", "chip"): '.chip[role="button"]::before',
    }
    tag = re.compile(r"<(?:button|select|summary|textarea|a|label)\b[^>]*?class=\"([^\"]*)\"")
    for path in sorted(FRONTEND.glob("*.js")):
        if path.name == "fd-shared-styles.js":
            continue
        src = path.read_text(encoding="utf-8")
        used = {c for m in tag.findall(src) for c in re.findall(r"[a-z][\w-]*", m)}
        for sel, body in _flat_rules(src):
            last = re.split(r"[\s>+~]+", sel)[-1]
            if "::" in last or "clip-path:" in body or "clip:" in body:  # not a target at all
                continue
            hits = [c for c in re.findall(r"\.([\w-]+)", last) if c in used]
            if not hits and not re.match(r"(button|select|summary|textarea)\b", last):
                continue
            for px in re.findall(r"(?<![-\w])(?:min-|max-)?height:\s*(\d+)px", body):
                if int(px) >= 44:
                    continue
                note = next((v for c in hits if (v := smaller.get((path.name, c)))), None)
                assert note and note in src, f"{path.name}: {sel} is {px}px high (min. 44px)"


def test_every_control_reacts_to_hover_and_press() -> None:
    """#153: one shared tint; hover never sticks on a touch screen."""
    shared = _src("fd-shared-styles.js")
    every = r":is\(button, summary, a\[href\], \[role=\"button\"\], \.chip-btn, \.tap\)"
    assert re.search(every + r":not\([^{]*:hover \{\s*background-image: [^;]*--fd-hover", shared)
    assert re.search(
        every + r":not\([^{]*:active[^{]*\{\s*background-image: [^;]*--fd-press", shared
    )
    assert re.search(r"prefers-reduced-motion: reduce\) \{\s*:host \{ --fd-dip: 1; \}", shared)
    for path in sorted(FRONTEND.glob("*.js")):
        src = re.sub(r"/\*.*?\*/", "", path.read_text(encoding="utf-8"), flags=re.S)
        media = re.compile(r"@media \(hover: hover\)[^{]*\{(?:[^{}]*\{[^{}]*\})*[^{}]*\}")
        src = media.sub("", src)
        for sel, _ in _flat_rules(src):
            if sel.startswith("[data-tip"):  # the tooltip's own :not(:hover)
                continue
            assert ":hover" not in sel, f"{path.name}: {sel} - put it inside @media (hover: hover)"


def test_one_focus_ring() -> None:
    """#153: a component may pull the ring inward, never restyle or remove it on a control."""
    shared = _src("fd-shared-styles.js")
    ring = re.search(r"^button:focus-visible,(.*?)\}", shared, re.M | re.S)
    assert ring is not None and "outline: 2px solid var(--fd-a700)" in ring.group(1)
    # receive focus only from script (dialog, list, page heading); the status chip has no SHARED_CSS
    scripted = {".sheet:focus", "#list:focus", ".ttl h1:focus", ".ttl h1:focus-visible"}
    for path in sorted(FRONTEND.glob("*.js")):
        if path.name in ("fd-shared-styles.js", "finance-status-chip.js"):
            continue
        for sel, body in _flat_rules(path.read_text(encoding="utf-8")):
            if ":focus" in sel and sel not in scripted:
                assert not re.search(r"outline(?:-color|-style|-width)?:", body), (
                    f"{path.name}: {sel}"
                )


# ---- Motion (#152) ---------------------------------------------------------
def _no_comments(src: str) -> str:
    return re.sub(r"^\s*//.*$", "", re.sub(r"/\*.*?\*/", "", src, flags=re.S), flags=re.M)


def test_motion_uses_the_tokens() -> None:
    """#152: every duration and easing is a token; only the token block holds numbers."""
    tokens = re.search(r"MOTION_TOKENS = `(.*?)`", _src("fd-shared-styles.js"), re.S)
    assert tokens is not None
    defined = set(re.findall(r"(--fd-[\w-]+)\s*:", tokens.group(1)))
    for path in sorted(FRONTEND.glob("*.js")):
        src = _no_comments(path.read_text(encoding="utf-8")).replace(tokens.group(0), "")
        for decl in re.findall(r"(?:transition|animation)[\w-]*\s*:\s*[^;}`]+", src):
            if "0.01ms !important" in decl:  # the reduced-motion rule
                continue
            # an inline `--x:${n}s` the sheet reads, e.g. a random confetti duration, is no literal
            literal = re.search(r"(?<![\w.-])\d*\.?\d+m?s\b", decl)
            assert literal is None, f"{path.name}: {decl} - use a --fd-dur-*/--fd-delay-* token"
            easing = re.search(r"(?<![\w-])(ease(-in)?(-out)?|cubic-bezier|steps)(?![\w-])", decl)
            assert easing is None, f"{path.name}: {decl} - use --fd-ease or --fd-ease-pop"
        used = set(re.findall(r"var\((--fd-(?:dur|delay|ease)[\w-]*)", src))
        assert used <= defined, f"{path.name}: undefined motion token {used - defined}"


def test_every_shadow_root_honours_reduced_motion() -> None:
    """#152: the shared rule travels with SHARED_CSS; a Lovelace card that moves brings its own."""
    shared = _src("fd-shared-styles.js")
    rule = re.search(
        r"prefers-reduced-motion: reduce\) \{[^}]*\}\s*\*,\s*\*::before[^{]*\{([^}]*)\}", shared
    )
    assert rule is not None and "animation-duration: 0.01ms !important" in rule.group(1)
    for path in sorted(FRONTEND.glob("*.js")):
        src = _no_comments(path.read_text(encoding="utf-8"))
        moves = bool(re.search(r"(?:transition|animation)[\w-]*\s*:", src))
        if path.name in LOVELACE_CARDS:
            if moves:
                assert "MOTION_TOKENS" in src, f"{path.name}: moves without the motion tokens"
                assert "prefers-reduced-motion: reduce" in src, (
                    f"{path.name}: no reduced-motion rule"
                )
        elif moves or "attachShadow(" in src:
            assert "SHARED_CSS" in src, f"{path.name}: shadow root without SHARED_CSS"


def test_layers_open_and_close_the_same_way() -> None:
    """#152: one enter animation for every scrim, sheet, dialog and popover; closing fades."""
    shared = _src("fd-shared-styles.js")
    assert re.search(r"^\.scrim \{ animation: fd-fade ", shared, re.M)
    assert re.search(
        r"^\.scrim > :is\(\.sheet, \.dlg\), \.pop \{ animation: fd-rise ", shared, re.M
    )
    for path in sorted(FRONTEND.glob("*.js")):
        if path.name == "fd-shared-styles.js":
            continue
        src = _no_comments(path.read_text(encoding="utf-8"))
        for sel, body in _flat_rules(src):
            if re.search(r"\.(?:scrim|sheet|dlg|pop)$", sel):
                assert "animation" not in body, f"{path.name}: {sel} animates itself"
        if re.search(r"class=\\?\"scrim", src) or '"scrim"' in src:
            assert "leaveLayer(" in src, f"{path.name}: its layer does not fade out (leaveLayer)"


def test_closing_celebration_does_not_play_its_entry_again() -> None:
    """#152: leaveLayer() re-inserts the node, which restarts every animation inside it."""
    rules = [
        (sel, " ".join(body.split()))
        for sel, body in _flat_rules(_no_comments(_src("fd-questions.js")))
    ]
    stop = rules.index((".celebrate.leaving *", "animation: none;"))
    for name in (".celebrate .center", ".star", ".confetti"):
        at = [i for i, (sel, body) in enumerate(rules) if sel == name and "animation:" in body]
        assert at and max(at) < stop, f"{name}: its entry outranks the exit rule"


def test_closed_layers_cannot_get_stuck() -> None:
    """#152: an exit is cut short by a timer and skipped under reduced motion."""
    shared = _src("fd-shared-styles.js")
    layer = re.search(r"^function leaveLayer\(.*?^\}", shared, re.M | re.S).group(0)
    assert "if (calm())" in layer and "setTimeout(" in layer and "inert = true" in layer
    shell = _src("finance-dashboard-panel.js")
    close = re.search(r"\n  _closeSub\(\) \{(.*?)\n  \}\n", shell, re.S).group(1)
    assert "calm()" in close and "setTimeout(() => this._endLeave()" in close
    assert "host.inert = true" in close, "the fading subpage must not take input"
    opened = re.search(r"\n  _openSub\(.*?\) \{(.*?)\n  \}\n", shell, re.S).group(1)
    assert "this._endLeave()" in opened, "opening again must end a running exit"
    assert re.search(r"#viewSub\.leave \{[^}]*pointer-events: none", shell)


def test_bars_grow_by_transform() -> None:
    """#152: a fill is fillBar() + playFills(); only a stacked bar sizes its parts by width."""
    stacked = {"fd-cycle-detail.js": 1, "fd-home.js": 2}
    for path in sorted(FRONTEND.glob("*.js")):
        src = _no_comments(path.read_text(encoding="utf-8"))
        lines = [ln for ln in src.splitlines() if re.search(r"style=\\?\"width:\$\{", ln)]
        assert len(lines) <= stacked.get(path.name, 0), (
            f"{path.name}: use fillBar():\n" + "\n".join(lines)
        )
        assert not re.search(r"transition(?:-property)?:[^;}]*\b(?:width|height)\b", src), path.name
        if "fillBar(" in src and path.name != "fd-shared-styles.js":
            assert "playFills(" in src, f"{path.name}: fillBar() without playFills()"


def test_loading_pages_keep_their_place() -> None:
    """#152: a page that loads shows blocks of the coming size, not one line that jumps."""
    pages = "home contracts transactions budget-plan benchmark review freshness settings questions"
    for page in f"{pages} cycle-detail history-import".split():
        name = f"fd-{page}.js"
        src = _src(name)
        assert "skeleton(" in src, f"{name}: no skeleton while loading"
        line = re.search(r"class=\"(?:msg|empty|muted)\"[^>]*>\$\{[^}]*loading\"\)", src)
        assert line is None, f"{name}: one-line loading state"


def test_subpages_share_one_width() -> None:
    """#183: the shell sets the width; a subpage's frame never narrows it."""
    shell = _src("finance-dashboard-panel.js")
    assert re.search(r"^\.fd \{[^}]*max-width: 1200px", shell, re.M)
    # full-screen layers of their own, and a chip
    other = ("fd-setup.js", "fd-plan-wizard.js", "fd-owner-chip.js")
    for path in sorted(FRONTEND.glob("fd-*.js")):
        if path.name in other:
            continue
        for sel, body in _flat_rules(_no_comments(path.read_text(encoding="utf-8"))):
            if sel in (":host", ".root"):
                assert not re.search(r"(?<![\w-])max-width", body), (
                    f"{path.name}: {sel} has its own width"
                )


# ---- Start (#178) ----------------------------------------------------------
def test_status_words_share_their_limits() -> None:
    """#178: "Knapp" ends at 110 % of the target line, in Python and in the panel alike."""
    pots = (FRONTEND.parent / "pots.py").read_text(encoding="utf-8")
    tolerance = float(re.search(r"^KNAPP_TOLERANCE = ([\d.]+)", pots, re.M).group(1))
    fn = re.search(
        r"\n  _statusOf\(spent, linear\) \{(.*?)\n  \}\n", _src("fd-home.js"), re.S
    ).group(1)
    assert (
        float(re.search(r"linear \* ([\d.]+) \? \"knapp\" : \"over\"", fn).group(1))
        == 1 + tolerance
    )
    concept = (ROOT / "docs" / "dev" / "product-concept.md").read_text(encoding="utf-8")
    assert "110 %" in concept, "docs/dev/product-concept.md names the limit of 'Knapp im Rahmen'"


def test_setup_hints_live_in_one_strip() -> None:
    """#178: one collapsible strip for every setup hint; it can be dismissed for the session."""
    src = _src("fd-home.js")
    assert src.count('<details class="strip"') == 1
    assert 'data-act="stripoff"' in src and "sessionStorage" in src
    for hint in ("wizard", "connect", "assign", "pot", "plan", "history"):
        assert f'add("{hint}"' in src, f"the {hint} hint left the strip"
