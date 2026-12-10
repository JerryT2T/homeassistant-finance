/**
 * Finance Status Chip — Lovelace Component
 *
 * Reusable status indicator for the Finance Dashboard.
 * Shows clear visual states: idle, loading, success, error.
 *
 * Usage in Lovelace:
 *   type: custom:finance-status-chip
 *
 * Usage in panels / other components:
 *   <finance-status-chip></finance-status-chip>
 *   element.hass = hass;
 *   element.setState("loading");
 *   element.setState("success");
 *   element.setState("error", "API nicht erreichbar");
 *   element.setState("idle");
 */

const STATES = {
  idle: { icon: "dot", label: null, cls: "idle" },
  loading: { icon: "spinner", label: "chip.loading", cls: "loading" },
  success: { icon: "check", label: "chip.success", cls: "success" },
  error: { icon: "alert", label: "chip.error", cls: "error" },
};

// Used until the locale file is loaded (the chip renders before the first fetch).
const FB = {
  de: {
    "chip.loading": "Aktualisiert …",
    "chip.success": "Aktualisiert",
    "chip.error": "Fehler",
    "chip.retry_hint": "Klicken zum Wiederholen",
    "chip.as_of": "Stand $time",
    "chip.no_data": "Noch kein Import",
    "chip.ready": "Bereit",
    "chip.warn_open": "Integration öffnen",
    "chip.editor_hint": "Zeigt den Datenstand des Finance Dashboard und weist auf Probleme mit der Bankverbindung hin.",
  },
  en: {
    "chip.loading": "Updating …",
    "chip.success": "Updated",
    "chip.error": "Error",
    "chip.retry_hint": "Click to retry",
    "chip.as_of": "As of $time",
    "chip.no_data": "No import yet",
    "chip.ready": "Ready",
    "chip.warn_open": "Open integration",
    "chip.editor_hint": "Shows how current the Finance Dashboard data is and points out bank connection problems.",
  },
};

function _lang() {
  return ((window._fd && window._fd._hass && window._fd._hass.language) || navigator.language || "en").toLowerCase();
}

function tr(key, vars = {}) {
  let s = window._fd && window._fd.tSync ? window._fd.tSync(key, vars) : key;
  if (s !== key) return s;
  s = FB[_lang().startsWith("de") ? "de" : "en"][key] || key;
  for (const [k, v] of Object.entries(vars)) s = s.replace(new RegExp(`\\$${k}`, "g"), () => String(v));
  return s;
}

class FinanceStatusChip extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._hass = null;
    this._state = "idle";
    this._lastUpdate = null;
    this._errorMsg = null;
    this._successTimer = null;
    this._rendered = false;
    this._warning = null;
    this._lastBankCheck = 0;
    this._checking = false;
    this._noData = false;      // freshness read: nothing imported yet
    this._freshKnown = false;  // freshness could be read at least once
  }

  set hass(hass) {
    this._hass = hass;
    if (!this._rendered) this._render();
    // Data stand + consent / budget warnings: cache reads, throttled (hass fires constantly).
    if (Date.now() - this._lastBankCheck > 10 * 60 * 1000) this._checkBanks();
  }

  async _checkBanks() {
    if (!this._hass || this._checking) return;
    this._checking = true;
    this._lastBankCheck = Date.now();
    try {
      if (window._fd) {
        window._fd._hass = this._hass;
        await window._fd.t("card.title"); // load the user's locale
      }
      // Both are cache reads; neither calls the bank.
      const [fresh, status] = await Promise.all([
        this._hass.callApi("GET", "finance_dashboard/freshness").catch(() => null),
        this._hass.callApi("GET", "finance_dashboard/bank_status").catch(() => null),
      ]);
      this._applyFreshness(fresh);
      const banks = (status && status.banks) || [];
      const now = Date.now();
      const key = banks.some((b) => b.consent_state === "expired") ? "card.warn_expired"
        : banks.some((b) => b.consent_state === "expiring") ? "card.warn_expiring"
        : banks.some((b) => b.blocked_until && new Date(b.blocked_until).getTime() > now) ? "card.warn_blocked"
        : banks.some((b) => b.last_error) ? "card.warn_error"
        : null;
      this._warning = key ? tr(key) : null;
    } catch (_) {
      this._warning = null; // not configured / no access: stay quiet
    } finally {
      this._checking = false;
      this._update();
    }
  }

  /** Data stand from GET freshness: as_of once something was imported, else "no import yet". */
  _applyFreshness(fresh) {
    if (!fresh) return; // unreadable: keep what we have ("ready" as the last fallback)
    this._freshKnown = true;
    const at = fresh.last_import && fresh.as_of ? new Date(fresh.as_of) : null;
    if (at && !isNaN(at.getTime())) {
      if (!this._lastUpdate || at > this._lastUpdate) this._lastUpdate = at;
      this._noData = false;
    } else {
      this._noData = !fresh.last_import;
    }
  }

  setConfig(config) {
    this._config = config || {};
  }

  connectedCallback() {
    if (!this._rendered) this._render();
  }

  disconnectedCallback() {
    if (this._successTimer) {
      clearTimeout(this._successTimer);
      this._successTimer = null;
    }
  }

  /**
   * Set the chip state. Called by parent components.
   * @param {"idle"|"loading"|"success"|"error"} state
   * @param {string} [errorMsg] - Optional error detail for error state
   */
  setState(state, errorMsg) {
    if (this._successTimer) {
      clearTimeout(this._successTimer);
      this._successTimer = null;
    }

    this._state = state;
    this._errorMsg = state === "error" ? (errorMsg || tr("chip.error")) : null;

    if (state === "success") {
      this._lastUpdate = new Date();
      this._successTimer = setTimeout(() => {
        this._state = "idle";
        this._update();
      }, 2400);
    }

    if (state === "idle" && !this._lastUpdate) {
      this._lastUpdate = new Date();
    }

    this._update();
  }

  /** Update timestamp without changing state */
  setTimestamp(date) {
    this._lastUpdate = date || new Date();
    this._update();
  }

  _render() {
    this._rendered = true;
    this.shadowRoot.innerHTML = `
<style>
:host {
  display: inline-flex;
  ${window._fd.SCALE_TOKENS}${window._fd.MOTION_TOKENS}  --chip-bg: var(--card-background-color, #12121a);
  --chip-bd: var(--divider-color, rgba(127,127,127,0.2));
  --chip-tx: var(--primary-text-color, #e0e0e0);
  --chip-tx2: var(--secondary-text-color, #9898a8);
  --chip-ac: var(--accent-color, #4ecca3);
  /* A standalone Lovelace card: the panel's --fd-* tokens do not exist here. */
  --chip-dg: var(--error-color, #db4437);
  --chip-wn: var(--warning-color, #ffa000);
  /* As 12px text the raw hues are 1.9:1 (warning, light theme) and 3.8:1 (error,
     dark theme); mixed towards the text colour they reach >= 5:1 in both. */
  --chip-ac-tx: color-mix(in srgb, var(--chip-ac) 50%, var(--chip-tx));
  --chip-wn-tx: color-mix(in srgb, var(--chip-wn) 50%, var(--chip-tx));
  --chip-dg-tx: color-mix(in srgb, var(--chip-dg) 70%, var(--chip-tx));
}

.chip {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  padding: 6px 14px;
  border-radius: var(--fd-r-pill);
  background: var(--chip-bg);
  border: 1px solid var(--chip-bd);
  font-family: var(--ha-font-family-body, var(--paper-font-body1_-_font-family, Roboto, system-ui, sans-serif));
  font-size: var(--fd-fs-cap);
  color: var(--chip-tx2);
  cursor: default;
  user-select: none;
  transition: border-color var(--fd-dur) var(--fd-ease), background-color var(--fd-dur) var(--fd-ease);
  min-width: 120px;
  height: 32px;
  box-sizing: border-box;
}

.chip.warn {
  cursor: pointer;
  border-color: color-mix(in srgb, var(--chip-wn) 50%, transparent);
  background: color-mix(in srgb, var(--chip-wn) 8%, transparent);
}
.chip.warn .label { color: var(--chip-wn-tx); }
.chip.warn .alert svg { color: var(--chip-wn-tx); }

/* Clickable in error state */
.chip.error {
  cursor: pointer;
  border-color: color-mix(in srgb, var(--chip-dg) 30%, transparent);
  background: color-mix(in srgb, var(--chip-dg) 6%, transparent);
}
/* hover and pressed feedback of the clickable states (#153) */
@media (hover: hover) {
  .chip.warn:hover { background: color-mix(in srgb, var(--chip-wn) 14%, transparent); }
  .chip.error:hover { background: color-mix(in srgb, var(--chip-dg) 12%, transparent); }
}
.chip.warn:active { background: color-mix(in srgb, var(--chip-wn) 20%, transparent); }
.chip.error:active { background: color-mix(in srgb, var(--chip-dg) 18%, transparent); }

/* The clickable states keep the 32px pill; an invisible 44px hit area around it gives
   the project's touch target (--fd-touch) without moving the dashboard layout. */
.chip[role="button"] { position: relative; }
.chip[role="button"]::before {
  content: "";
  position: absolute;
  left: 0;
  right: 0;
  top: 50%;
  height: 44px;
  transform: translateY(-50%);
}

.chip[role="button"]:focus-visible {
  outline: 2px solid var(--fd-a700, var(--chip-ac));
  outline-offset: 2px;
}

.chip.loading {
  border-color: color-mix(in srgb, var(--chip-ac) 20%, transparent);
}

.chip.success {
  border-color: color-mix(in srgb, var(--chip-ac) 40%, transparent);
}

/* Icons */
.icon {
  width: 14px;
  height: 14px;
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: center;
}

/* Idle dot */
.dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--chip-ac);
  opacity: 0.7;
}

/* Spinner — CSS-only ring */
@keyframes chip-spin {
  to { transform: rotate(360deg); }
}
.spinner {
  width: 14px;
  height: 14px;
  border: 2px solid color-mix(in srgb, var(--chip-ac) 20%, transparent);
  border-top-color: var(--chip-ac);
  border-radius: 50%;
  animation: chip-spin var(--fd-dur-spin) linear infinite;
}
/* No endless spin for reduced motion (#152): a static dot says "busy" instead. */
@media (prefers-reduced-motion: reduce) {
  .spinner { width: 6px; height: 6px; border: 0; background: var(--chip-ac); opacity: .7; animation: none; }
  .chip { transition: none; }
}

/* Checkmark */
.check svg {
  width: 14px;
  height: 14px;
  color: var(--chip-ac-tx);
}

/* Error icon */
.alert svg {
  width: 14px;
  height: 14px;
  color: var(--chip-dg-tx);
}

/* Text */
.label {
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.chip.idle .label { color: var(--chip-tx2); }
.chip.loading .label { color: var(--chip-ac-tx); }
.chip.success .label { color: var(--chip-ac-tx); }
.chip.error .label { color: var(--chip-dg-tx); }

/* Tooltip on error */
.chip[title] { position: relative; }
</style>

<div class="chip idle" id="chip">
  <div class="icon" id="icon"></div>
  <span class="label" id="label"></span>
</div>`;

    const chipEl = this.shadowRoot.getElementById("chip");
    chipEl.addEventListener("click", () => this._onClick());
    chipEl.addEventListener("keydown", (ev) => {
      if (chipEl.getAttribute("role") !== "button") return;
      if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); this._onClick(); }
    });
    this._update();
  }

  _update() {
    if (!this._rendered) return;
    const chip = this.shadowRoot.getElementById("chip");
    const icon = this.shadowRoot.getElementById("icon");
    const label = this.shadowRoot.getElementById("label");
    if (!chip) return;

    const s = STATES[this._state] || STATES.idle;

    // A bank warning shows in the idle state only (loading/error win).
    const warn = this._state === "idle" && this._warning;
    chip.className = `chip ${warn ? "warn" : s.cls}`;

    // Update icon
    icon.innerHTML = this._renderIcon(warn ? "alert" : s.icon);

    // Update label
    const text = warn ? this._warning : this._getLabelText(s);
    label.textContent = text;

    // Tooltip for error / warning
    if (warn) {
      chip.title = tr("chip.warn_open");
    } else if (this._state === "error" && this._errorMsg) {
      chip.title = `${this._errorMsg} — ${tr("chip.retry_hint")}`;
    } else {
      chip.removeAttribute("title");
    }

    // The clickable states (warning opens the integration, error retries) are keyboard-operable.
    const action = warn ? tr("chip.warn_open") : this._state === "error" ? tr("chip.retry_hint") : "";
    if (action) {
      chip.setAttribute("role", "button");
      chip.setAttribute("tabindex", "0");
      chip.setAttribute("aria-label", `${text} — ${action}`);
    } else {
      if (chip === this.shadowRoot.activeElement) chip.blur();
      chip.removeAttribute("role");
      chip.removeAttribute("tabindex");
      chip.removeAttribute("aria-label");
    }
  }

  _renderIcon(type) {
    switch (type) {
      case "dot":
        return '<div class="dot"></div>';
      case "spinner":
        return '<div class="spinner"></div>';
      case "check":
        return '<div class="check"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"><path d="M20 6 9 17l-5-5"/></svg></div>';
      case "alert":
        return '<div class="alert"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg></div>';
      default:
        return "";
    }
  }

  _getLabelText(s) {
    if (this._state === "error") {
      return this._errorMsg || tr("chip.error");
    }
    if (s.label) return tr(s.label);
    // idle — show the data stand
    if (this._lastUpdate) return tr("chip.as_of", { time: this._fmtStamp(this._lastUpdate) });
    if (this._freshKnown && this._noData) return tr("chip.no_data");
    return tr("chip.ready");
  }

  /** Time only for today, otherwise date and time: "Stand 06:30" must not hide that it is from last week. */
  _fmtStamp(d) {
    const lang = (this._hass && this._hass.language) || navigator.language || "en";
    const today = new Date();
    const sameDay = d.getFullYear() === today.getFullYear() && d.getMonth() === today.getMonth() && d.getDate() === today.getDate();
    return sameDay
      ? d.toLocaleTimeString(lang, { hour: "2-digit", minute: "2-digit" })
      : d.toLocaleString(lang, { dateStyle: "short", timeStyle: "short" });
  }

  _onClick() {
    if (this._state === "idle" && this._warning) {
      window._fd.navigate(window._fd.INTEGRATION_PATH);
    } else if (this._state === "error") {
      this.dispatchEvent(new CustomEvent("retry", { bubbles: true, composed: true }));
    }
  }

  // --- Lovelace card interface ---
  static getConfigElement() {
    return document.createElement("finance-status-chip-editor");
  }

  static getStubConfig() {
    return {};
  }

  getCardSize() {
    return 1;
  }

  // Sections view: width in columns (multiple of 3 of the 12-col grid), height in rows.
  getGridOptions() {
    return { columns: 6, min_columns: 3, rows: 1, min_rows: 1, max_rows: 1 };
  }
}

// Minimal editor for Lovelace card picker
class FinanceStatusChipEditor extends HTMLElement {
  setConfig(config) {
    this._config = Object.assign({}, config);
    if (!this.innerHTML) {
      this.innerHTML = `<div style="padding:16px;color:var(--secondary-text-color);">
        ${window._fd.escHtml(tr("chip.editor_hint"))}
      </div>`;
    }
  }

  _dispatch() {
    this.dispatchEvent(new CustomEvent("config-changed", {
      detail: { config: this._config }, bubbles: true, composed: true,
    }));
  }
}

window._fd.defineOnce("finance-status-chip", FinanceStatusChip);
window._fd.defineOnce("finance-status-chip-editor", FinanceStatusChipEditor);

window._fd.registerCard({
  type: "finance-status-chip",
  name: "Finance Status Chip",
  description: "Shows how current the Finance data is and bank connection warnings.",
  preview: true,
});
