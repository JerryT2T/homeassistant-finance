/**
 * Finance — Budget Config Lovelace Card
 *
 * Two dropdowns for the household split model and the remainder mode. Both
 * drive the integration's own select entities, so the option list and the
 * current value come from the entity (the source of truth), never from
 * labels hard-coded here, and the card keeps working when the sensor
 * platform is down. Budgets themselves live in the panel (Einstellungen).
 *
 * Usage:
 *   type: custom:fd-budget-config
 *   split_entity: select.finance_dashboard_split_model        # optional
 *   remainder_entity: select.finance_dashboard_remainder_mode # optional
 *
 * Without an entity in the config the card finds the integration's own select
 * in the entity registry (platform + translation key), so a renamed entity
 * keeps working; the generated id is only the last fallback.
 */

const ROWS = [
  { key: "split_entity", translationKey: "split_model",
    fallback: "select.finance_dashboard_split_model", label: "bc.split" },
  { key: "remainder_entity", translationKey: "remainder_mode",
    fallback: "select.finance_dashboard_remainder_mode", label: "bc.remainder" },
];

function registryEntity(hass, translationKey) {
  const entries = Object.values((hass && hass.entities) || {});
  const hit = entries.find((e) => e && e.platform === "finance_dashboard"
    && e.translation_key === translationKey && String(e.entity_id || "").startsWith("select."));
  return hit ? hit.entity_id : null;
}

class FdBudgetConfig extends HTMLElement {
  setConfig(config) {
    this._config = config || {};
    this._sig = null;
    if (this._hass) this._render();
  }

  set hass(hass) {
    this._hass = hass;
    if (!this._i18n) {
      // Load the user's locale once; labels are looked up at render time.
      this._i18n = true;
      window._fd.t("bc.title").then(() => { this._sig = null; this._render(); });
    }
    this._render();
  }

  _entityIds() {
    const c = this._config || {};
    return ROWS.map((r) => c[r.key] || registryEntity(this._hass, r.translationKey) || r.fallback);
  }

  _render() {
    if (!this._hass) return;
    const { escHtml, tSync } = window._fd;
    const ids = this._entityIds();
    const states = ids.map((id) => this._hass.states[id]);
    // Re-render only when the entities actually changed — hass is set on
    // every state change in the whole instance.
    const sig = JSON.stringify(states.map((s) => s && [s.state, s.attributes.options]));
    if (sig === this._sig) return;
    this._sig = sig;

    const rows = ROWS.map((r, i) => {
      const st = states[i];
      if (!st) {
        return `<div class="bcc-row"><span class="bcc-label">${escHtml(tSync(r.label))}</span>
          <span class="bcc-missing">${escHtml(tSync("bc.missing", { entity: ids[i] }))}</span></div>`;
      }
      // The options are stable slugs; the visible text is the entity's own
      // state translation (entity.select.<key>.state.<slug>).
      const text = (o) => (typeof this._hass.formatEntityState === "function" ? this._hass.formatEntityState(st, o) : o);
      const opts = (st.attributes.options || []).map((o) =>
        `<option value="${escHtml(o)}"${o === st.state ? " selected" : ""}>${escHtml(text(o))}</option>`).join("");
      return `<div class="bcc-row"><label class="bcc-label" for="s${i}">${escHtml(tSync(r.label))}</label>
        <select class="bcc-select" id="s${i}" data-entity="${escHtml(ids[i])}">${opts}</select></div>`;
    }).join("");

    // A state change re-renders the card: give the focused select its focus back.
    const act = window._fd.deepActive ? window._fd.deepActive() : null;
    const focusId = act && this.contains(act) && act.id ? act.id : "";
    this.innerHTML = `
<ha-card header="${escHtml(tSync("bc.title"))}">
<style>
  fd-budget-config {${window._fd.SCALE_TOKENS}}
  .bcc { padding: 0 16px 12px; font-size: var(--fd-fs-sub); }
  .bcc-row { display: flex; justify-content: space-between; align-items: center; gap: 12px;
    padding: 10px 0; border-bottom: 1px solid var(--divider-color); }
  .bcc-row:last-child { border-bottom: none; }
  .bcc-label { color: var(--secondary-text-color); font-size: var(--fd-fs-body); flex: 0 0 auto; }
  .bcc-select { min-width: 0; max-width: 60%; background: var(--card-background-color);
    color: var(--primary-text-color); border: 1px solid var(--divider-color);
    border-radius: var(--fd-r-sm); min-height: 44px; padding: 6px 10px; font-size: var(--fd-fs-body); }
  @media (hover: hover) { .bcc-select:hover { border-color: var(--primary-color); } }
  .bcc-missing { color: color-mix(in srgb, var(--warning-color, #ffa000) 50%, var(--primary-text-color)); font-size: var(--fd-fs-cap); overflow-wrap: anywhere; }
</style>
<div class="bcc">${rows}</div>
</ha-card>`;

    this.querySelectorAll("select[data-entity]").forEach((sel) => {
      // ArrowDown on a closed select fires "change" per keypress (Chromium on
      // Windows, Firefox): with the keyboard the value is applied on Enter or
      // when focus leaves, not on every arrow. A pointer pick applies at once.
      let ptr = false;
      let sent = sel.value;
      const commit = () => {
        if (!sel.value || sel.value === sent) return;
        sent = sel.value;
        // HA shows its own error toast; put the dropdown back on the value in effect.
        Promise.resolve(this._hass.callService("select", "select_option", {
          entity_id: sel.dataset.entity,
          option: sel.value,
        })).catch(() => { this._sig = null; this._render(); });
      };
      sel.addEventListener("pointerdown", () => { ptr = true; });
      sel.addEventListener("keydown", (ev) => {
        ptr = false;
        if (ev.key === "Enter") { ev.preventDefault(); setTimeout(commit, 0); }
      });
      sel.addEventListener("change", () => { if (ptr) { ptr = false; commit(); } });
      sel.addEventListener("blur", commit);
    });
    if (focusId) this.querySelector(`#${focusId}`)?.focus();
  }

  static getConfigElement() { return document.createElement("div"); }
  static getStubConfig() { return {}; }
  getCardSize() { return 2; }

  // Sections view: width in columns (multiple of 3 of the 12-col grid), height in rows.
  getGridOptions() {
    return { columns: 6, min_columns: 6, rows: 2, min_rows: 2, max_rows: 4 };
  }
}

window._fd.defineOnce("fd-budget-config", FdBudgetConfig);

window._fd.registerCard({
  type: "fd-budget-config",
  name: "Finance — Budget Config",
  description: "Split model and remainder mode of the household budget.",
});
