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
    for name in ("isTextTarget", "deepActive", "focusables", "trapTab", "focusKey", "restoreFocus"):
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
        *(_block(src, rf"^  {m}\(.*?\) \{{.*?\}}$") for m in ("_stepData", "_openGroups")),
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
  { id: "cat", groups: [other()] },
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
        "all": ["other", None, "cat"],
        "owner": ["Anna", "owner"],
        "moved": [["__shared__", "Anna"], "owner"],
        "ai": [True, False, "housing", False, "review.ai_done_one:1"],
    }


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


def test_cycle_detail_follows_a_home_reload() -> None:
    src = _src("fd-home.js")
    place = _block(src, r"^  _placeCycleDetail\(\) \{.*?^  \}$")
    assert "this._cdGen !== this._gen" in place and "this._cd.reload?.()" in place
    # pot and owner changes made on Start go through reload(), not a bare _load()
    assert 'addEventListener("fd-owner-changed", () => this.reload())' in src
    for method in ("_savePot", "_deletePot", "_doCarry", "_doAdjust"):
        body = _block(src, rf"^  async {method}\(.*?^  \}}$")
        assert "this.reload()" in body and "this._load()" not in body, method
