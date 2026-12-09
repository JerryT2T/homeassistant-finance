"""Static guards for frontend dead ends, error states and escaping.

The frontend has no JS test runner; like test_design_system these read the
component sources and keep the fixed paths from drifting back.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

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
    assert "offset=${offset}" in src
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
