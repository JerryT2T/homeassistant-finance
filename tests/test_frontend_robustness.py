"""Static guards for frontend dead ends, error states and escaping.

The frontend has no JS test runner; like test_design_system these read the
component sources and keep the fixed paths from drifting back.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "custom_components" / "finance_dashboard" / "frontend"


def _src(name: str) -> str:
    return (FRONTEND / name).read_text(encoding="utf-8")


def _locale(lang: str) -> dict[str, str]:
    return json.loads((FRONTEND / "locales" / f"{lang}.json").read_text(encoding="utf-8"))


NEW_KEYS = (
    "hist.retry",
    "chip.loading",
    "chip.success",
    "chip.error",
    "chip.retry_hint",
    "chip.as_of",
    "chip.no_data",
    "chip.ready",
    "chip.editor_hint",
    "cz.reload",
    "card.error",
    "pw.result.load_error",
)


def test_new_keys_exist_in_both_locales() -> None:
    de, en = _locale("de"), _locale("en")
    for key in NEW_KEYS:
        assert de.get(key), key
        assert en.get(key), key


def test_locales_have_the_same_keys_and_placeholders() -> None:
    de, en = _locale("de"), _locale("en")
    assert de.keys() == en.keys()
    for key, text in de.items():
        assert set(re.findall(r"\$\w+", text)) == set(re.findall(r"\$\w+", en[key])), key


def test_every_locale_key_is_used() -> None:
    """A dead or misspelled key fails: each is a literal or starts like a built one."""
    paths = [*FRONTEND.glob("*.js"), *FRONTEND.parent.rglob("*.py")]
    src = "\n".join(p.read_text(encoding="utf-8") for p in paths)
    src = re.sub(r"^const FB = \{.*?^\};$", "", src, flags=re.S | re.M)  # a fallback copy is no use
    literals = set(re.findall(r"""["'`]([a-z]\w*(?:\.\w+)+)["'`]""", src))
    # `prefix.${x}` and "prefix." + x
    built = tuple(set(re.findall(r"""["'`]([a-z]\w*\.[\w.]*)(?:\$\{|["']\s*\+)""", src)))
    dead = [
        key
        for key in _locale("de")
        if key not in literals
        and not key.startswith(built)
        and not (key.endswith("_one") and key.removesuffix("_one") in literals)  # _plural()
    ]
    assert dead == []


def test_every_text_comes_from_the_locales() -> None:
    """No fallback copy in a component, and every key handed to a text function exists."""
    de = _locale("de")
    key = r'"([a-z]\w*(?:\.\w+)+)"'
    missing = []
    for path in sorted(FRONTEND.glob("*.js")):
        src = path.read_text(encoding="utf-8")
        if path.name == "finance-status-chip.js":  # may render before the kit is ready
            src = re.sub(r"^const FB = \{.*?^\};$", "", src, flags=re.S | re.M)
        assert not re.search(r"^const (?:FB|KEY) = \{", src, re.M), path.name
        call = r"\b(?:tr|t|tSync|_t)\("
        used = set(re.findall(rf"{call}\s*{key}(?!\s*\+)", src))
        used |= {k for pair in re.findall(rf'{call}[^"`]*\? {key} : {key}', src) for k in pair}
        plural = re.findall(rf"\b_plural\(\s*{key}", src)
        used |= {*plural, *(f"{k}_one" for k in plural)}
        missing += [f"{path.name}: {k}" for k in sorted(used) if k not in de]
    assert missing == []


ERROR_CODES = {
    "no_credentials": (),
    "app_key_rejected": (),
    "clock_skew": ("seconds",),
    "consent_expired": ("bank",),
    "budget_exhausted": ("bank", "limit"),
    "rate_limited": ("bank",),
    "http": ("account", "status"),
    "timeout": ("account",),
    "network": ("account",),
    "malformed_response": ("account",),
    "pagination_loop": ("account",),
    "page_limit": ("account",),
    "unexpected": ("account", "error"),
}


def test_every_import_error_has_a_text() -> None:
    """The codes of ``_refresh.py`` and the placeholders of their panel texts."""
    refresh = (FRONTEND.parent / "manager" / "_refresh.py").read_text(encoding="utf-8")
    assert set(re.findall(r'"code": "(\w+)"', refresh)) <= ERROR_CODES.keys()
    for lang in ("de", "en"):
        texts = {k: v for k, v in _locale(lang).items() if k.startswith("shell.err.")}
        assert {k.removeprefix("shell.err.") for k in texts} == ERROR_CODES.keys()
        for code, params in ERROR_CODES.items():
            assert set(re.findall(r"\$(\w+)", texts[f"shell.err.{code}"])) == set(params), code


def test_every_ai_dialog_names_a_refused_request() -> None:
    for lang in ("de", "en"):
        texts = _locale(lang)
        for prefix in ("ai.err.", "hist.err.", "ct.ai.err."):
            assert texts[f"{prefix}rejected"]


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_internal_error_codes_never_reach_the_user() -> None:
    shown = ("fr.bank.err.", "shell.err.")
    texts = json.dumps({k: v for k, v in _locale("de").items() if k.startswith(shown)})
    fr = _src("fd-freshness.js")
    panel = _src("finance-dashboard-panel.js")
    harness = f"""
const L = {texts};
const tSync = (key, vars = {{}}) => {{
  let text = L[key] || key;
  for (const [k, v] of Object.entries(vars)) text = text.replace("$" + k, String(v));
  return text;
}};
const tr = tSync;
globalThis.window = {{ _fd: {{ tSync }} }};
{_block(fr, r"^const BANK_ERRORS = .*?;$")}
{_block(fr, r"^function bankError.*?^}$")}
const p = {{ {_block(panel, r"^  _importErrors.*?^  }$")} }};
console.log(JSON.stringify({{
  bank: [
    "timeout", "http_429", "http_403", "http_503", "http_422", "ClientConnectorError", "KeyError",
  ].map(bankError),
  coded: p._importErrors([
    {{ code: "consent_expired", bank: "Testbank" }}, {{ code: "http", account: "Giro", status: 403 }},
  ]),
  old: p._importErrors(["Giro: HTTP 403"]),
  none: p._importErrors([]),
}}));
"""
    assert _run_node(harness) == {
        "bank": [
            "Bank nicht erreichbar (Zeitüberschreitung)",
            "Bank-Limit erreicht (HTTP 429)",
            "Zugriff abgelehnt (HTTP 403)",
            "Fehler auf dem Bank-Server (HTTP 503)",
            "unerwarteter Fehler (HTTP 422)",
            "keine Verbindung zu Enable Banking",
            "unerwarteter Fehler",
        ],
        "coded": " Testbank: Zustimmung abgelaufen – bitte die Bank neu verbinden."
        " · Giro: HTTP 403",
        "old": " Giro: HTTP 403",
        "none": "",
    }


def test_card_picker_and_editor_are_localised() -> None:
    src = _src("finance-dashboard-card.js")
    assert "Transaktionen" not in src and "Kontostand" not in src
    for key in re.findall(r'data-t="([^"]+)"', src):
        assert _locale("de").get(key) and _locale("en").get(key), key


def test_history_import_account_change_drops_the_old_preview() -> None:
    src = _src("fd-history-import.js")
    m = re.search(r'ev\.target\.id === "hist-acc"\) \{(.*?)\n      \}', src, re.S)
    assert m is not None
    branch = m.group(1)
    assert "this._preview = null" in branch and "this._needsAi = null" in branch
    # the screen follows the new account: either re-read the held file or render
    assert "this._runPreview(false)" in branch and "this._render()" in branch


def test_history_import_load_error_has_a_retry() -> None:
    src = _src("fd-history-import.js")
    assert re.search(r"this\._loadFailed\) body = `[^`]*data-retry", src, re.S)
    assert 'hasAttribute("data-retry")' in src


def test_status_chip_reads_freshness_and_is_localised() -> None:
    src = _src("finance-status-chip.js")
    assert 'callApi("GET", "finance_dashboard/freshness")' in src
    # no hard-coded German labels outside the fallback table
    body = src.split("function tr(", 1)[1]
    for literal in ('"Bereit"', "`Stand ", '"Fehler"', "Klicken zum Wiederholen"):
        assert literal not in body, literal
    card = re.search(r"registerCard\(\{(.*?)\}\);", src, re.S)
    assert card is not None and "Zeigt" not in card.group(1)


def test_status_chip_clickable_states_are_keyboard_operable() -> None:
    src = _src("finance-status-chip.js")
    assert 'setAttribute("role", "button")' in src
    assert 'setAttribute("tabindex", "0")' in src
    assert 'addEventListener("keydown"' in src
    assert 'ev.key === "Enter"' in src and 'ev.key === " "' in src


def test_categorize_all_done_only_when_nothing_is_left() -> None:
    src = _src("fd-categorize.js")
    # one request: the server leaves out what the card cannot sort (#52), no page loop
    assert "sortable=1" in src and "MAX_PAGES" not in src
    assert re.search(r'more \|\| `<div class="fdc-none"[^`]*cz\.none', src)
    assert 'data-act="retry">${this._e(tr("cz.reload"))}' in src
    # focus stays near the row that was just sorted, not on the first select
    assert 'this.querySelector("select[data-pick]")?.focus()' not in src
    assert "preventScroll: true" in src


def test_dashboard_card_tells_load_error_from_missing_setup() -> None:
    src = _src("finance-dashboard-card.js")
    assert "catch {" not in src
    assert "e.status_code === 404" in src
    assert '"card.error"' in src
    assert "CARD_ERROR_RETRY_MS" in src


def test_plan_wizard_result_and_partial_save_recover() -> None:
    src = _src("fd-plan-wizard.js")
    assert 'data-a="reload_result"' in src
    assert 'a === "reload_result"' in src
    assert 'step === "fixed" && this._fixed === null) this._enter()' in src


def test_setup_summary_escapes_person_names_once() -> None:
    src = _src("fd-setup.js")
    assert 'escHtml(persons.map((p) => this._dn(p)).join(", "))' in src
    region = re.search(r"\n  _regionLabel\(\) \{(.*?)\n  \}\n", src, re.S)
    assert region is not None and "escHtml" not in region.group(1)


# ---- keyboard and focus (one helper set on window._fd) ----------------------


def test_shared_focus_helpers_are_exported() -> None:
    src = _src("fd-shared-styles.js")
    for name in ("isTextTarget", "deepActive", "trapTab", "focusKey", "restoreFocus"):
        assert re.search(rf"^function {name}\(", src, re.M), name
        assert re.search(rf"^  {name},$", src, re.M), name
    assert "isContentEditable" in src


def test_shift_tab_from_the_parked_container_wraps_to_the_last_control() -> None:
    src = _src("fd-shared-styles.js")
    assert "_beforeFirst(act, first, f)" in src
    assert "DOCUMENT_POSITION_PRECEDING" in src


def test_esc_in_a_field_does_not_leave_the_subpage() -> None:
    """Esc in the search, the nickname or the API key field must not close the page."""
    shell = _src("finance-dashboard-panel.js")
    m = re.search(
        r'getElementById\("viewSub"\)\.addEventListener\("keydown", \(e\) => \{(.*?)\n    \}\);',
        shell,
        re.S,
    )
    assert m is not None
    body = m.group(1)
    assert "window._fd.isTextTarget(e)" in body
    assert body.index("isTextTarget") < body.index("this._back()")
    assert "e.preventDefault()" in body
    header = _src("fd-subpage-header.js")
    assert "window._fd.isTextTarget(e)" in header


def test_leaving_settings_with_an_unsaved_draft_asks_first() -> None:
    shell = _src("finance-dashboard-panel.js")
    back = re.search(r"\n  _back\(\) \{(.*?)\n  \}\n", shell, re.S)
    assert back is not None
    assert "if (!this._leaveSettingsOk()) return;" in back.group(1)
    ask = _block(shell, r"^  _leaveSettingsOk\(\) \{.*?^  \}$")
    assert 'this._sub === "settings"' in ask
    assert "hasUnsaved" in ask and "settings.leave_unsaved" in ask
    # in-app navigation to another subpage asks as well
    nav = re.search(r'addEventListener\("fd-navigate", (.*?)\n    \}\);', shell, re.S)
    assert nav is not None
    assert nav.group(1).index("_leaveSettingsOk") < nav.group(1).index("_openSub")
    # the setup wizard reloads Settings when it closes
    setup = _block(shell, r"^  _openSetup\(\) \{.*?^  \}$")
    assert setup.index("if (!this._leaveSettingsOk()) return;") < setup.index("createElement")
    # opening the page that is already open adds no second history entry
    opened = _block(shell, r"^  _openSub\(target, detail, push\) \{.*?^  \}$")
    assert re.search(r"if \(push && fresh\) \{\s*try \{ history\.pushState", opened)
    settings = _src("fd-settings.js")
    assert re.search(r"^  hasUnsaved\(\) \{", settings, re.M)
    de, en = _locale("de"), _locale("en")
    assert de["settings.leave_unsaved"] and en["settings.leave_unsaved"]


def test_questions_celebration_closes_on_esc_and_traps_tab() -> None:
    src = _src("fd-questions.js")
    key = re.search(r"\n  _key\(e\) \{(.*?)\n  \}\n", src, re.S)
    assert key is not None
    body = key.group(1)
    assert body.lstrip().startswith("if (this._celebrate)")
    assert 'e.key === "Escape"' in body and "e.stopPropagation()" in body
    assert "trapTab(e, box)" in body


def test_aria_modal_sheets_trap_tab() -> None:
    modals = (
        "fd-home.js",
        "fd-budget-plan.js",
        "fd-contracts.js",
        "fd-transactions.js",
        "fd-questions.js",
        "fd-plan-wizard.js",
        "fd-setup.js",
        "finance-dashboard-panel.js",
    )
    for name in modals:
        assert "window._fd.trapTab(" in _src(name), name
    # one implementation: the old hand-rolled loop in the transactions dialog is gone
    assert "f[f.length - 1].focus()" not in _src("fd-transactions.js")


def test_wizards_keep_focus_across_rerenders() -> None:
    for name in ("fd-plan-wizard.js", "fd-setup.js"):
        src = _src(name)
        render = re.search(r"\n  _render\(\) \{(.*?)\n  \}\n", src, re.S)
        assert render is not None, name
        body = render.group(1)
        assert "window._fd.focusKey(sh, FOCUS_ATTRS)" in body, name
        assert "window._fd.restoreFocus(sh, keep" in body, name
        # the key is taken before the markup is replaced
        assert body.index("focusKey") < body.index("sh.innerHTML"), name
        # a new step is not restored: _enter() focuses its heading
        assert "this._view === view" in body, name
    assert '"data-pot-acc+data-key"' in _src("fd-plan-wizard.js")


def _block(src: str, pattern: str) -> str:
    m = re.search(pattern, src, re.S | re.M)
    assert m is not None, pattern
    return m.group(0)


def test_panel_returns_focus_to_the_opener_of_a_layer() -> None:
    shell = _src("finance-dashboard-panel.js")
    for method in ("_openSetup", "_openPlanWizard", "_openCategorize"):
        m = re.search(rf"\n  {method}\(\) \{{(.*?)\n  \}}\n", shell, re.S)
        assert m is not None, method
        body = m.group(1)
        assert "const opener = this._opener()" in body, method
        # focus goes back again once the reloads the close started have painted
        settle = r"this\._returnFocus\(opener, (Promise\.allSettled\(\[|this\._reloadSub\(\))"
        assert re.search(settle, body), method
        assert "this._reloadSub();" not in body, method
    sub = _block(shell, r"^  _reloadSub\(\) \{.*?^  \}$")
    assert "return Promise.allSettled(done)" in sub


def test_rerenders_keep_keyboard_focus() -> None:
    """A repaint after a reload must not drop focus to <body> (#keyboard-focus)."""
    home = _block(_src("fd-home.js"), r"^  _paint\(dir\) \{.*?^  \}$")
    assert "window._fd.focusKey(sh, FOCUS_ATTRS)" in home
    assert home.index("focusKey") < home.index("main.innerHTML")
    assert "if (keep && !sh.activeElement) window._fd.restoreFocus(sh, keep)" in home
    q = _block(_src("fd-questions.js"), r"^  _keepRender\(\) \{.*?^  \}$")
    assert q.index("focusKey") < q.index("this._render()")
    assert "window._fd.restoreFocus(sh, keep)" in q


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_return_focus_survives_the_reload_that_rerenders_the_opener() -> None:
    """Run the panel's real _opener/_returnFocus/_focusOpener against a fake DOM."""
    shell = _src("finance-dashboard-panel.js")
    shared = _src("fd-shared-styles.js")
    parts = [
        _block(shared, r"^function keyOf\(el, attrs\) \{.*?^\}$"),
        _block(shell, r"^const OPENER_ATTRS = .*?;$"),
        "class P {",
        *(
            _block(shell, rf"^  {m}\(.*?\) \{{.*?^  \}}$")
            for m in ("_opener", "_returnFocus", "_focusOpener")
        ),
        "}",
    ]
    harness = (Path(__file__).parent / "fixtures" / "focus_return_harness.js").read_text("utf-8")
    script = "\n".join([*parts, harness])
    done = subprocess.run(
        ["node", "-e", script],
        capture_output=True, text=True, encoding="utf-8", check=True, timeout=60,
    )
    got = {r["name"]: r for r in json.loads(done.stdout)}
    # Start: the opener gets focus at once and its replacement after the repaint
    assert got["home"]["placedOpener"] and got["home"]["onReplacement"]
    # Questions: the opener is gone at once (loading state): title first, then the replacement
    assert got["questions"]["placedTitle"] and got["questions"]["onReplacement"]
    # a user who moved focus during the reload keeps it
    assert got["moved"]["onOther"] and not got["moved"]["onReplacement"]
    # nothing identifies the opener: no replacement is guessed (the fake title is gone too)
    assert not got["nokey"]["onReplacement"] and got["nokey"]["onBody"]


def test_categorize_select_does_not_save_while_arrowing() -> None:
    """ArrowDown on a closed select fires change per keypress: that must not save a rule."""
    src = _src("fd-categorize.js")
    change = re.search(r'addEventListener\("change", \(ev\) => \{(.*?)\n    \}\);', src, re.S)
    assert change is not None
    body = change.group(1)
    # only a pointer pick saves from change; otherwise the row's button is armed
    assert "this._ptrPick === sel" in body
    assert "btn.disabled = !sel.value" in body
    assert 'data-act="assign"' in src and "_commit(" in src
    de, en = _locale("de"), _locale("en")
    for key in ("cz.assign", "cz.assign_for"):
        assert de.get(key) and en.get(key), key
    cfg = _src("fd-budget-config.js")
    assert 'addEventListener("blur", commit)' in cfg
    assert 'addEventListener("change", () => { if (ptr)' in cfg


def test_settings_toasts_name_what_was_saved() -> None:
    de, en = _locale("de"), _locale("en")
    assert de["settings.saved"] == "Gespeichert" and en["settings.saved"] == "Saved"
    for sec in ("assign", "payday", "region", "notifications", "ai", "points", "split"):
        assert de.get(f"settings.saved_{sec}") and en.get(f"settings.saved_{sec}"), sec
    for key in ("settings.consent_granted", "settings.consent_revoked"):
        assert de.get(key) and en.get(key), key
    src = _src("fd-settings.js")
    done = re.search(r"\n  _done\(sec, payload\) \{(.*?)\n  \}\n", src, re.S)
    assert done is not None and "settings.saved_${sec}" in done.group(1)
    consent = re.search(r"\n  async _toggleConsent\(purpose, again\) \{(.*?)\n  \}\n", src, re.S)
    assert consent is not None
    assert 'tr("settings.saved")' not in consent.group(1)
    assert "settings.consent_granted" in consent.group(1)


def test_only_admins_are_offered_to_renew_a_bank_consent() -> None:
    """Renewing opens HA's integration page, which a member may not see."""
    src = _src("fd-home.js")
    action = _block(src, r"^  _alertAction\(x\) \{.*?^  \}$")
    renew = re.search(r'if \(id === "renew_consent"\) return ([^\n]*)', action)
    assert renew is not None
    assert renew.group(1).startswith("this._isAdmin ?")
    assert re.search(r'case "renew":\s+case "connect": if \(this\._isAdmin\)', src)


def test_subpage_reload_keeps_what_is_shown() -> None:
    """reload() marks the page busy instead of blanking it to a loading line."""
    for name in ("fd-contracts.js", "fd-benchmark.js", "fd-review.js", "fd-questions.js"):
        body = _block(_src(name), r"^  reload\(\) \{[^\n]*\}$")
        assert "window._fd.refreshing(this, () => this.load())" in body, name
    assert "if (failed || !this._items) this._render()" in _src("fd-contracts.js")
    assert 'if (this._state !== "ok") { this._state = "loading"' in _src("fd-benchmark.js")
    assert 'if (!again) { this._state = "loading"' in _src("fd-review.js")
    assert 'if (this._state !== "ready") { this._state = "loading"' in _src("fd-questions.js")
    plan = _src("fd-budget-plan.js")
    assert "this._loaded = false" in plan  # the constructor, and only there
    assert plan.count("this._loaded = false") == 1
    # a call during a running load reads once more instead of being dropped
    assert "if (this._loading) { this._again = true; return this._run; }" in plan
    shared = _src("fd-shared-styles.js")
    assert ':host([aria-busy="true"]) .root' in shared
    assert 'el.removeAttribute("aria-busy")' in _block(
        shared, r"^async function refreshing\(.*?^\}$"
    )


def test_review_confirm_repaints_only_its_group() -> None:
    src = _src("fd-review.js")
    for method in (r"async _confirm\(", r"async _confirmAll\(", r"_togglePick\("):
        body = _block(src, rf"^  {method}.*?^  \}}$")
        assert "this._render(" not in body, method
    assert "this._paintCounts" in _block(src, r"^  async _confirmAll\(.*?^  \}$")
    # a full repaint keeps the focus and the unfolded "automatisch erkannt" list
    assert "_render(fallback) { this._kept(() => this._paint(), fallback); }" in src
    assert '<details class="autos"${this._autosOpen ? " open" : ""}>' in src
    # the module's own `const CSS` (the stylesheet) hides the global one
    assert not re.search(r"(?<!window\.)\bCSS\.escape", src)


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_review_saves_the_group_of_the_shown_step() -> None:
    """One group id stands in several steps: run fd-review's real confirm and AI code."""
    src = _src("fd-review.js")
    parts = [
        _block(src, r"^const DOMAIN = .*?;$"),
        _block(src, r"^const STEPS = .*?;$"),
        "const tr = (k, v) => (v ? `${k}:${v.n}` : k);",
        "class R {",
        *(
            _block(src, rf"^  {m}\(.*?\) \{{.*?\}}$")
            for m in ("_stepData", "_openGroups", "_cat")
        ),
        *(
            _block(src, rf"^  {m}\(.*?\) \{{.*?^  \}}$")
            for m in (
                "_findGroup", "async _confirm", "async _confirmAll",
                "async _askAi", "async _refresh",
            )
        ),
        "}",
    ]
    harness = """
const M = "merchant:hornbach", S = "series:1";
const grp = (id, o) =>
  ({ group_id: id, kind: id.split(":")[0], auto: false, confirmed: false, ...o });
const other = () => grp(M, { owner: "__shared__", category: "other" });
const data = () => ({ steps: [
  { id: "fixed", groups: [grp(S, { owner: "Ben" })] },
  { id: "owner", groups: [other(), grp(S, { owner: "Anna" })] },
  { id: "cat", groups: [other(), grp(S, { category: "other", suggested_category: "media" })] },
] });
const make = (step, answers = {}) => {
  const r = Object.assign(new R(), {
    _state: "ok", _seq: 0, _busy: new Set(), _pick: null, _i: STEPS.indexOf(step),
    _data: data(), sent: [], _q: (p) => p, _li: () => null,
    _paintGroup() {}, _paintCounts() {}, _render() {}, _toast() {},
    shadowRoot: { querySelector: () => null },
  });
  r._hass = { callApi: async (m, p, b) => {
    if (b) r.sent.push(b);
    r.during?.();
    return answers[p] || {};
  } };
  return r;
};
const marked = (r) =>
  r._data.steps.filter((s) => s.groups.some((g) => g.confirmed)).map((s) => s.id).join();
const out = {};
(async () => {
  let r = make("cat");
  await r._confirm(M, { category: "housing" });
  out.cat = [r.sent[0], marked(r)];
  r = make("cat");
  // "other" is no answer: nothing is sent for it, nothing shows as saved
  out.other = [await r._confirm(M), r.sent.length, marked(r)];
  r._data.steps[2].groups.shift();
  await r._confirmAll("cat");
  out.all = [r.sent[0].category, r.sent[0].owner, marked(r)];
  r = make("owner");
  await r._confirm(S);
  out.owner = [r.sent[0].owner, marked(r)];
  // "Alle bestätigen" keeps to its step when the user moves on meanwhile
  r = make("owner");
  r.during = () => { r._i = STEPS.indexOf("cat"); };
  await r._confirmAll("owner");
  out.moved = [r.sent.map((b) => b.owner), marked(r)];
  // the AI answer has one entry per step; only the re-read knows which is which
  const fresh = data();
  Object.assign(fresh.steps[2].groups[0], { suggested_category: "housing", confidence: 60 });
  const own = grp(M, { auto: true });
  const cat = grp(M, { suggested_category: "housing", confidence: 60 });
  r = make("cat", { "review/ai": { categorized: 1, groups: [own, cat] }, review: fresh });
  await r._askAi("cat");
  const [, o, c] = r._data.steps.map((s) => s.groups[0]);
  out.ai = [o.suggested_category === undefined, o.auto, c.suggested_category, c.auto, r._ai.text];
  console.log(JSON.stringify(out));
})();
"""
    done = subprocess.run(
        ["node", "-e", "\n".join([*parts, harness])],
        capture_output=True, text=True, encoding="utf-8", check=True, timeout=60,
    )
    assert json.loads(done.stdout) == {
        "cat": [
            {"group_id": "merchant:hornbach", "kind": "merchant", "category": "housing"}, "cat",
        ],
        "other": [False, 0, ""],
        "all": ["media", None, "cat"],
        "owner": ["Anna", "owner"],
        "moved": [["__shared__", "Anna"], "owner"],
        "ai": [True, False, "housing", False, "review.ai_done_one:1"],
    }


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_review_offers_only_answers_that_can_be_saved() -> None:
    src = _src("fd-review.js")
    methods = ("_hasValue", "_actions", "_picker", "_bulk", "async _confirm", "_findGroup")
    out = _run_node(
        _block(src, r"^const STEPS = .*?;$"),
        'const SHARED = "__shared__";',
        "const tr = (k, v) => (v && v.what ? `${k}:${v.what}` : k);",
        "const CAT_COLORS = { food: 1, other: 1, income_work: 1 };",
        "const window = { _fd: { escHtml: String, CAT_COLORS } };",
        "class R {",
        *(
            _block(src, rf"^  {m}\(.*?\) \{{.*?\}}$")
            for m in ("_stepData", "_openGroups", "_cat")
        ),
        *(_block(src, rf"^  {m}\(.*?\) \{{.*?^  \}}$") for m in methods),
        "}",
        """
const r = Object.assign(new R(), {
  _persons: [], _busy: new Set(), _i: STEPS.indexOf("links"), _q: (p) => p, _li: () => null,
  _paintGroup() {}, _paintCounts() {},
  _ownerLabel: (o) => o, _ownerColor: () => "", _catLabel: (c) => c,
  _hass: { callApi: async () => ({}) },
});
const has = (html, ...words) => words.map((w) => html.includes(w));
const other = { group_id: "merchant:x", kind: "merchant", category: "other" };
const food = { ...other, suggested_category: "food" };
const chain = { group_id: "chain:c", kind: "chain", confirmed: true, rejected: true };
const out = {
  other: has(r._actions("cat", other), "data-confirm", "data-change", "choose_cat"),
  food: has(r._actions("cat", food), "data-confirm", "data-change", "confirm_as:food"),
  bulk: [[other, food], [food, food]].map((g) => r._bulk("cat", { groups: g }).includes("data-all")),
  pick: has(r._picker("cat", other), 'data-v="food"', 'data-v="other"', "income_work"),
  open: has(r._actions("owner", { ...other, owner: "open" }), "data-confirm", "choose_owner"),
  susp: ["series", "position"].map((kind) =>
    r._actions("fixed", { group_id: `${kind}:1`, kind, owner: "Anna", plan_position: {} })
      .includes("data-susp")),
  rejected: has(r._actions("links", chain), "review.transfer_isnt", 'data-v="1"'),
};
(async () => {
  r._data = { steps: [{ id: "links", groups: [chain] }] };
  await r._confirm("chain:c", { confirmed: true });
  out.restored = has(r._actions("links", chain), "transfer_isnt", 'data-v="0"');
  console.log(JSON.stringify(out));
})();
""",
    )
    assert out == {
        "other": [False, True, True],
        "food": [True, True, True],
        "bulk": [False, True],
        "pick": [True, False, False],
        "open": [False, True],
        "susp": [False, True],
        "rejected": [True, True],
        "restored": [False, True],
    }


def test_question_card_offers_expense_categories_and_sends_its_bookings() -> None:
    src = _src("fd-questions.js")
    card = _block(src, r"^  _cardHtml\(\) \{.*?^  \}$")
    assert 'k !== "other" && k !== "transfers" && !k.startsWith("income")' in card
    assert "credit" not in card  # the total is an amount spent, never a credit
    answer = _block(src, r"^  async _answer\(.*?^  \}$")
    assert 'if (this._reach === "booking") body.bookings = c.booking_refs;' in answer


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_home_reload_keeps_figures_and_drops_stale_answers() -> None:
    """Run fd-home's real reload/summary/accounts code with controllable answers."""
    home = _src("fd-home.js")
    parts = [
        'const DOMAIN = "finance_dashboard";',
        "class H {",
        *(
            _block(home, rf"^  (?:async )?{m}\(.*?\) \{{.*?\}}$")
            if one_line
            else _block(home, rf"^  (?:async )?{m}\(.*?\) \{{.*?^  \}}$")
            for m, one_line in (
                ("reload", False),
                ("_needsSummary", False),
                ("_ownBudget", False),
                ("_needsAccounts", True),
                ("_loadSummary", False),
                ("_loadAccounts", False),
            )
        ),
        "}",
    ]
    harness = """
const open = [];
const h = Object.assign(new H(), {
  _gen: 0, _sum: {}, _sumGen: {}, _sumPend: {}, _acc: undefined, _accGen: -1, _accPend: -1,
  _isAdmin: false, _data: { view: "household" },
  _hass: { callApi: () => new Promise((ok, no) => open.push({ ok, no })) },
  _budgetTotals: () => ({ budget: 0 }), _paint() {}, _paintSide() {}, _load() {},
});
const d = h._data, tick = () => new Promise((r) => setTimeout(r, 0)), out = {};
(async () => {
  out.first = h._needsSummary(d);
  h._loadSummary("household");
  out.loading = h._sum.household === null;
  out.once = !h._needsSummary(d);
  open[0].ok({ income: 1 }); await tick();
  out.shown = h._sum.household.income;
  h.reload();
  out.kept = h._sum.household.income;
  out.again = h._needsSummary(d);
  h._loadSummary("household"); h.reload(); h._loadSummary("household");
  out.keptWhileLoading = h._sum.household.income;
  open[2].ok({ income: 3 }); await tick();
  open[1].ok({ income: 2 }); await tick();
  out.newest = h._sum.household.income;
  out.settled = !h._needsSummary(d);

  h._loadAccounts();
  h.reload();
  out.accounts = h._needsAccounts();
  h._loadAccounts();
  open[4].ok({ b: {} }); await tick();
  open[3].ok({ a: {} }); await tick();
  out.account = h._acc.accounts.map((x) => x.id).join();
  console.log(JSON.stringify(out));
})();
"""
    done = subprocess.run(
        ["node", "-e", "\n".join([*parts, harness])],
        capture_output=True, text=True, encoding="utf-8", check=True, timeout=60,
    )
    assert json.loads(done.stdout) == {
        "first": True, "loading": True, "once": True, "shown": 1,
        "kept": 1, "again": True, "keptWhileLoading": 1,
        "newest": 3, "settled": True, "accounts": True, "account": "b",
    }


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_home_side_column_leaves_no_empty_container() -> None:
    """#178: a member whose side cards are all empty gets no blank column and no bare "Mehr"."""
    home = _src("fd-home.js")
    parts = [
        "class H {",
        *(
            _block(home, rf"^  {m}\(.*?\) \{{.*?^  \}}$")
            for m in ("_sideHtml", "_paintSide")
        ),
        "}",
    ]
    harness = """
const out = {};
for (const card of ["", "<section></section>"]) {
  for (const horizon of ["today", "week", "cycle"]) {
    const side = { innerHTML: "", querySelector: () => null };
    let solo = null;
    const layout = { classList: { toggle: (c, on) => { if (c === "solo") solo = on; } } };
    const none = () => "";
    const h = Object.assign(new H(), {
      _horizon: horizon, _t: (k) => k, _current: () => ({}), _placeCycleDetail() {},
      _optimise: none, _history: none, _accounts: none, _adjust: none, _manage: () => card,
      shadowRoot: { getElementById: (id) => (id === "side" ? side : layout) },
    });
    h._paintSide();
    out[`${horizon}${card ? "+" : ""}`] = [
      solo, side.innerHTML.includes("moreset"), side.innerHTML.includes("cdslot"),
    ];
  }
}
console.log(JSON.stringify(out));
"""
    done = subprocess.run(
        ["node", "-e", "\n".join([*parts, harness])],
        capture_output=True, text=True, encoding="utf-8", check=True, timeout=60,
    )
    assert json.loads(done.stdout) == {
        "today": [True, False, False], "week": [True, False, False],
        "cycle": [False, False, True],
        "today+": [False, False, False], "week+": [False, False, False],
        "cycle+": [False, True, True],
    }
    assert re.search(r"^  \.layout\.hl, \.layout\.solo \{ display: block; \}$", home, re.M)
    assert re.search(r"^  \.layout\.solo \.side \{ display: none; \}$", home, re.M)


def test_cycle_detail_follows_a_home_reload() -> None:
    src = _src("fd-home.js")
    place = _block(src, r"^  _placeCycleDetail\(\) \{.*?^  \}$")
    assert "this._cdGen !== this._gen" in place and "this._cd.reload?.()" in place
    # pot and owner changes made on Start go through reload(), not a bare _load()
    assert 'addEventListener("fd-owner-changed", () => this.reload())' in src
    for method in ("_savePot", "_deletePot", "_doCarry", "_doAdjust"):
        body = _block(src, rf"^  async {method}\(.*?^  \}}$")
        assert "this.reload()" in body and "this._load()" not in body, method


def _run_node(*parts: str) -> dict:
    done = subprocess.run(
        ["node", "-e", "\n".join(parts)],
        capture_output=True, text=True, encoding="utf-8", check=True, timeout=60,
    )
    return json.loads(done.stdout)


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_browser_back_keeps_an_unsaved_settings_draft() -> None:
    """Run the panel's real back and popstate code: one question per way out of Settings."""
    shell = _src("finance-dashboard-panel.js")
    methods = ("_back", "_leaveSettingsOk", "_syncFromLocation")
    harness = """
const SUBPAGES = { settings: {}, review: {} };
const run = ({ dirty = true, stay = true, back = false, path = "/fin", hash = "" }) => {
  let asked = 0;
  const pushed = [];
  const p = Object.assign(new P(), {
    _rendered: true, _sub: "settings", _subPath: "/fin", closed: 0, opened: [],
    _subEl: { hasUnsaved: () => dirty },
    _closeSub() { this._sub = null; this.closed++; },
    _openSub(t) { this._sub = t; this.opened.push(t); },
  });
  const loc = { pathname: "/fin", search: "", hash: "#sub=settings" };
  const pop = () => { loc.pathname = path; loc.hash = hash; p._syncFromLocation(); };
  globalThis.window = { _fd: { tSync: (k) => k }, confirm: () => { asked++; return !stay; } };
  globalThis.location = loc;
  globalThis.history = { state: { fdSub: "settings" }, back: pop,
    pushState: (s, _, url) => pushed.push([s.fdSub, url]) };
  if (back) p._back(); else pop();
  return [asked, p.closed, p.opened.join(), pushed.map((x) => x.join(" ")).join()];
};
console.log(JSON.stringify({
  stay: run({}), leave: run({ stay: false }), clean: run({ dirty: false }),
  toReview: run({ hash: "#sub=review" }), again: run({ hash: "#sub=settings" }),
  otherPath: run({ path: "/lovelace" }),
  backStay: run({ back: true }), backLeave: run({ back: true, stay: false }),
}));
process.exit(0);
"""
    got = _run_node(
        "class P {", *(_block(shell, rf"^  {m}\(\) \{{.*?^  \}}$") for m in methods), "}", harness
    )
    restored = "settings /fin#sub=settings"
    assert got == {
        "stay": [1, 0, "", restored],
        "leave": [1, 1, "", ""],
        "clean": [0, 1, "", ""],
        "toReview": [1, 0, "", restored],
        # Settings again (an HA dialog closed): no question, nothing reopened
        "again": [0, 0, "", ""],
        # Home Assistant is leaving the panel: its history stays untouched
        "otherPath": [0, 1, "", ""],
        "backStay": [1, 0, "", ""],
        "backLeave": [1, 1, "", ""],
    }


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_settings_sections_sharing_a_payload_all_paint_it() -> None:
    """Payday, region and notifications read the same GET: none may stay at "…"."""
    src = _src("fd-settings.js")
    harness = """
const tr = (k) => k;
console.warn = () => {};
const DOMAIN = "finance_dashboard";
const open = [];
const s = Object.assign(new S(), {
  _d: {}, _msg: {}, _pending: {}, _stale: new Set(), painted: [], _initDraft() {},
  _renderSec(sec) { this.painted.push(`${sec}:${this._d.setup ? this._d.setup.v : "…"}`); },
  _hass: { callApi: (m, p) => new Promise((ok, no) => open.push({ p, ok, no })) },
});
const tick = () => new Promise((r) => setTimeout(r, 0)), out = {};
const ensure = () => { for (const x of ["payday", "region", "notifications"]) s._ensure(x); };
const step = async (name, go) => {
  s.painted = [];
  go();
  await tick();
  out[name] = [open.length, s.painted.join(" ")];
};
(async () => {
  await step("loading", ensure);
  await step("failed", () => open[0].no(new Error("x")));
  out.msg = Object.keys(s._msg).join(" ");
  await step("retry", ensure);
  await step("done", () => open[1].ok({ v: 1 }));
  await step("cached", ensure);
  await step("stale", () => { s._stale.add("setup"); s._ensure("payday"); });
  out.kept = s._d.setup.v;
  await step("again", () => open[2].ok({ v: 2 }));
  // an answer from before reload() must not bring the old payload back
  s._stale.add("setup");
  s._ensure("region");
  s._d = {}; s._pending = {}; s._stale = new Set();
  await step("dropped", () => open[3].ok({ v: 3 }));
  out.gone = s._d.setup === undefined;
  console.log(JSON.stringify(out));
})();
"""
    methods = ("async _ensure", "_fetch")
    got = _run_node(
        "class S {", *(_block(src, rf"^  {m}\(.*?\) \{{.*?^  \}}$") for m in methods), "}", harness
    )
    blank = "payday:… region:… notifications:…"
    assert got == {
        "loading": [1, ""], "failed": [1, blank], "msg": "payday region notifications",
        "retry": [2, ""], "done": [2, "payday:1 region:1 notifications:1"],
        "cached": [2, "payday:1 region:1 notifications:1"],
        "stale": [3, ""], "kept": 1, "again": [3, "payday:2"],
        "dropped": [4, "region:…"], "gone": True,
    }


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_settings_draft_outlives_the_answer_of_another_section() -> None:
    """Payday, region and notifications share a payload; only the saved one is overwritten."""
    src = _src("fd-settings.js")
    methods = (r"_initDraft\(key, saved = \"\"\)", r"_snap\(action\)", r"hasUnsaved\(\)")
    harness = """
const s = Object.assign(new S(), {
  _d: {}, _base: {}, _dr: { payday: {}, region: {}, notif: {}, points: { q: "" } },
});
const setup = (names, postcode, enabled) => ({
  persons: names.map((name) => ({ name, payday: 1 })),
  region: { state: "BE", postcode }, notifications: { enabled },
});
const answer = (v, saved) => { s._d.setup = v; s._initDraft("setup", saved); };
const now = () =>
  [JSON.stringify(s._dr.payday), s._dr.region.postcode, s._dr.notif.enabled, s.hasUnsaved()];
const out = {};
answer(setup(["A", "B"], "10115", true));
out.loaded = now();
s._dr.region.postcode = "20095"; s._dr.payday.A = "5"; s._dr.payday.B = "6";
// the persons section was saved without B, the notifications changed elsewhere
answer(setup(["A"], "10115", false));
out.refetched = now();
answer(setup(["A"], "10115", false), "payday");
out.otherSaved = now();
answer(setup(["A"], "20095", false), "region");
out.saved = now();
console.log(JSON.stringify(out));
"""
    got = _run_node(
        "class S {", *(_block(src, rf"^  {m} \{{.*?^  \}}$") for m in methods), "}", harness
    )
    assert got == {
        "loaded": ['{"A":"1","B":"1"}', "10115", True, False],
        "refetched": ['{"A":"5"}', "20095", False, True],
        "otherSaved": ['{"A":"1"}', "20095", False, True],
        "saved": ['{"A":"1"}', "20095", False, False],
    }
    # every section that shares the payload repaints after the persons were saved
    save = _block(src, r"^  async _save\(\) \{.*?^  \}$")
    assert '["payday", "region", "notifications", "goals"]' in save


def test_search_fields_are_not_replaced_while_typing() -> None:
    """A rewritten input loses its caret and breaks IME and dead-key input (#150)."""
    q = _src("fd-questions.js")
    # an Android keyboard composes the whole word: waiting for its end would not filter at all
    assert "if (q) q.oninput = () => this._rfTyped(q.value);" in q
    typed = _block(q, r"^  _rfTyped\(q\) \{.*?^  \}$")
    assert 'getElementById("rfres")' in typed and "_keepRender" not in typed
    assert "_rfResHtml(c)" in _block(q, r"^  _refundCardHtml\(\) \{.*?^  \}$")

    st = _src("fd-settings.js")
    branch = _block(st, r'^        \} else if \(d\.b === "points\.q"\) \{.*?^        \}$')
    assert "this._paintPointsList()" in branch and "_renderSec" not in branch
    assert "isComposing" not in st
    assert "setSelectionRange" not in st
    assert '<div id="pt-list">' in st

    ct = _src("fd-contracts.js")
    search = _block(ct, r"^  _search\(q\) \{.*?^  \}$")
    assert search.count("this._paintBqHits(s)") == 2 and "_paintKeep" not in search
    assert 'id === "f-bq" && this._sheet) return this._search(ev.target.value);' in ct
    # the contracts search repaints the page around it: that one waits for the word
    ended = _block(ct, r'^    sh\.addEventListener\("compositionend".*?^    \}\);$')
    assert '"f-q"' in ended and '"f-bq"' not in ended


def test_question_card_shows_the_saved_owner_rule() -> None:
    src = _src("fd-questions.js")
    reset = _block(src, r"^  _resetCard\(\) \{.*?\}$")
    assert "this._card.owner" in reset and "this._ownerTouched = false" in reset
    # an untouched card sends no owner, so a shown rule is never rewritten
    assert "if (this._ownerTouched) body.owner = this._owner;" in src


def test_booking_list_paging_starts_at_the_top() -> None:
    src = _src("fd-transactions.js")
    paint = _block(src, r"^  _paintList\(\) \{.*?^  \}$")
    assert "t.offset - PAGE_SIZE), true)" in paint and "t.offset + PAGE_SIZE, true)" in paint
    assert '"aria-busy"' in paint
    load = _block(src, r"^  async _load\(offset, paged\) \{.*?^  \}$")
    assert 'if (paged && this._status === "ok") this._toListTop();' in load
    top = _block(src, r"^  _toListTop\(\) \{.*?^  \}$")
    assert "prefers-reduced-motion" in top and "scrollIntoView" in top


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_amounts_follow_the_ui_language() -> None:
    shared = _src("fd-shared-styles.js")
    for path in sorted(FRONTEND.glob("*.js")):
        if path.name != "fd-shared-styles.js":
            assert "Intl.NumberFormat" not in path.read_text(encoding="utf-8"), path.name
    names = ("numLocale", "numFmt", "money", "eur")
    funcs = [
        _block(shared, rf"^export function {n}\(.*?^\}}$").removeprefix("export ") for n in names
    ]
    harness = """
globalThis.window = { _fd: { _hass: null } };
const at = (hass) => { window._fd._hass = hass; return eur(1234.5).replace(/\\s/g, " "); };
const nf = (number_format, language = "de") =>
  at({ language, locale: { language, number_format } });
console.log(JSON.stringify({
  de: at({ language: "de" }), en: at({ language: "en" }),
  same: nf("language", "en"), comma: nf("comma_decimal"), point: nf("decimal_comma", "en"),
  none: nf("none"), dec: money(1234.5, { dec: 0 }, { language: "de" }).replace(/\\s/g, " "),
  usd: money(2, { currency: "USD" }, { language: "en" }),
  empty: money(null, {}, { language: "en" }),
}));
"""
    consts = [
        _block(shared, r"^const _NUM_LOCALES = \{.*?^\};$"),
        _block(shared, r"^const _numFmts = .*?;$"),
    ]
    assert _run_node(*consts, *funcs, harness) == {
        "de": "1.234,50 €", "en": "€1,234.50", "same": "€1,234.50", "comma": "€1,234.50",
        "point": "1.234,50 €", "none": "€1234.50", "dec": "1.235 €", "usd": "$2.00",
        "empty": "€0.00",
    }


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_placeholders_are_filled_in_one_pass() -> None:
    """`$n` must not eat the start of `$name`, and a value is never read as a pattern."""
    shared = _src("fd-shared-styles.js")
    harness = """
console.log(JSON.stringify([
  fill("$n x $name", { n: 1, name: "Eva" }), fill("[$m]", { m: "A$&B" }),
  fill("$a", { a: "$name", name: "x" }), fill("a $ b", {}), fill("$x", { y: 1 }),
]));
"""
    assert _run_node(_block(shared, r"^function fill\(.*?^\}$"), harness) == [
        "1 x Eva", "[A$&B]", "$name", "a $ b", "$x",
    ]
    assert shared.count("return fill(") == 2  # t() and tSync()
    assert "  fill,\n" in shared


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_owner_chip_renders_once_per_change() -> None:
    """Run the real chip: six properties in a row and an equal hass are one render."""
    src = _src("fd-owner-chip.js")
    assert "SHARED_CSS" not in _block(src, r"^  _render\(\) \{.*?^  \}$")
    stub = """
const tick = () => new Promise((r) => setTimeout(r, 0));
let renders = 0, Chip = null;
globalThis.CSSStyleSheet = class { replaceSync(t) { this.text = t; } };
globalThis.HTMLElement = class {
  attachShadow() {
    this.shadowRoot = { set innerHTML(v) { renders++; }, querySelector: () => null };
  }
};
globalThis.window = { _fd: {
  SHARED_CSS: "x", tSync: (k) => k, escHtml: String, MEMBER_COLORS: ["a"],
  defineOnce: (n, c) => { Chip = c; },
} };
"""
    run = """
(async () => {
  const c = new Chip(), d = new Chip(), out = {};
  out.sheet = c.shadowRoot.adoptedStyleSheets[0] === d.shadowRoot.adoptedStyleSheets[0];
  const hass = () => ({ language: "de", user: { is_admin: true }, callApi: async () => ({}) });
  c.isConnected = true;
  c.connectedCallback();
  c.persons = [{ name: "Eva" }]; c.hass = hass(); c.ledgerId = "1"; c.owner = "Eva";
  c.source = "plan"; c.confidence = 90; c.merchant = "Shop";
  await tick(); out.first = renders;
  c.persons = [{ name: "Eva" }]; await tick(); renders = 0;
  c.hass = hass(); c.owner = "Eva"; c.confidence = 90; await tick(); out.same = renders;
  c.owner = "shared"; await tick(); out.changed = renders;
  renders = 0; c.source = "ai"; c._render(); await tick(); out.sync = renders;
  console.log(JSON.stringify(out));
})();
"""
    assert _run_node(stub, src, run) == {
        "sheet": True, "first": 1, "same": 0, "changed": 1, "sync": 1,
    }


def _leaves(node: dict | str, path: str = "") -> dict[str, str]:
    if isinstance(node, str):
        return {path: node}
    return {k: v for key, sub in node.items() for k, v in _leaves(sub, f"{path}.{key}").items()}


def test_backend_texts_have_the_same_keys_and_placeholders() -> None:
    """strings.json, translations/de.json and translations/en.json."""
    base = FRONTEND.parent
    strings = _leaves(json.loads((base / "strings.json").read_text(encoding="utf-8")))
    for lang in ("de", "en"):
        path = base / "translations" / f"{lang}.json"
        texts = _leaves(json.loads(path.read_text(encoding="utf-8")))
        assert texts.keys() == strings.keys(), lang
        for key, text in texts.items():
            wanted = set(re.findall(r"\{\w+\}", strings[key]))
            assert set(re.findall(r"\{\w+\}", text)) == wanted, (lang, key)
