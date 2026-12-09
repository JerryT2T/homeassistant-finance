/**
 * Finance — Drag & Drop categoriser (admin only, #159).
 *
 * Lists every booking still in "Sonstiges", grouped by merchant, and lets an
 * admin drop a merchant on a category (or pick one from the list on touch and
 * keyboard). The answer goes through the same endpoint as the questions flow
 * and is stored as a merchant rule: it re-categorises the merchant's bookings
 * now and in future.
 *
 *   GET  finance_dashboard/transactions?category=other&limit=500&offset=N
 *        {transactions:[{merchant, creditor, debtor, description, amount, date,
 *          transfer_chain_id?, counted}], total}
 *   POST finance_dashboard/questions/answer {id: merchant, category, reach: "merchant"}
 *        -> {answered_total, week_answered, point_awarded} | {error}
 *
 * All bank text is escaped (escHtml); every string goes through tr().
 *
 * Usage (admin dashboards only):  type: custom:fd-categorize
 * PRIVACY: renders individual bookings, admin only; non-admins get a notice.
 */

const DOMAIN = "finance_dashboard";
const LIMIT = 500; // the API's page maximum
const MAX_PAGES = 20; // pages read in one load while a page holds nothing sortable (chain legs, uncounted)

// Fallback texts until locales/*.json carry the cz.* keys.
const FB = {
  de: {
    "cz.title": "Buchungen kategorisieren",
    "cz.say": "Ziehe einen Händler auf eine Kategorie oder wähle sie aus der Liste. Das gilt als Regel für alle Buchungen dieses Händlers, auch künftige.",
    "cz.loading": "Lade Buchungen…",
    "cz.error": "Buchungen konnten nicht geladen werden.",
    "cz.retry": "Erneut versuchen",
    "cz.reload": "Neu laden",
    "cz.admin": "Nur Administratoren können Buchungen kategorisieren.",
    "cz.none": "Alle Buchungen sind kategorisiert.",
    "cz.more": "Es gibt noch $n weitere Buchungen in „Sonstiges“. Lade neu, wenn du diese zugeordnet hast.",
    "cz.bookings": "$n Buchungen",
    "cz.booking_one": "1 Buchung",
    "cz.unknown": "Unbekannt",
    "cz.pick": "Kategorie wählen",
    "cz.pick_for": "Kategorie für $merchant",
    "cz.assign": "Zuordnen",
    "cz.assign_for": "$merchant zuordnen",
    "cz.drop": "Hierher ziehen",
    "cz.no_key": "Für diese Buchung lässt sich keine Händlerregel anlegen. Ordne sie unter „Fragen“ zu.",
    "cz.saving": "Speichere $merchant…",
    "cz.saved": "$merchant → $category gespeichert",
    "cz.failed": "$merchant konnte nicht gespeichert werden: $reason",
    "cz.rules": "In dieser Sitzung gespeicherte Regeln",
    "cz.rules_none": "Noch keine.",
  },
  en: {
    "cz.title": "Categorise bookings",
    "cz.say": "Drag a merchant onto a category or pick one from the list. It is saved as a rule for every booking of this merchant, future ones included.",
    "cz.loading": "Loading bookings…",
    "cz.error": "Bookings could not be loaded.",
    "cz.retry": "Try again",
    "cz.reload": "Reload",
    "cz.admin": "Only administrators can categorise bookings.",
    "cz.none": "Every booking is categorised.",
    "cz.more": "$n more bookings are in “Other”. Reload once you have sorted these.",
    "cz.bookings": "$n bookings",
    "cz.booking_one": "1 booking",
    "cz.unknown": "Unknown",
    "cz.pick": "Choose category",
    "cz.pick_for": "Category for $merchant",
    "cz.assign": "Assign",
    "cz.assign_for": "Assign $merchant",
    "cz.drop": "Drop here",
    "cz.no_key": "No merchant rule can be made for this booking. Sort it under “Questions”.",
    "cz.saving": "Saving $merchant…",
    "cz.saved": "$merchant → $category saved",
    "cz.failed": "$merchant could not be saved: $reason",
    "cz.rules": "Rules saved in this session",
    "cz.rules_none": "None yet.",
  },
};

function tr(key, vars = {}) {
  let s = window._fd.tSync(key, vars);
  if (s !== key) return s;
  const raw = ((window._fd._hass && window._fd._hass.language) || navigator.language || "en").toLowerCase();
  s = FB[raw.startsWith("de") ? "de" : "en"][key] || key;
  for (const [k, v] of Object.entries(vars)) s = s.replace(new RegExp(`\\$${k}`, "g"), String(v));
  return s;
}

const CSS = `
.fdc { padding: 16px; font-size: 13px; color: var(--primary-text-color); }
.fdc-info { color: var(--secondary-text-color); font-size: 12px; margin: 0 0 14px; padding: 10px; background: var(--primary-background-color); border-radius: 8px; }
.fdc-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
@media (max-width: 519px) { .fdc-grid { grid-template-columns: 1fr; } }
.fdc-txns { max-height: 480px; overflow-y: auto; }
.fdc-cats { display: flex; flex-direction: column; gap: 6px; }
.fdc-txn { padding: 10px 12px; background: var(--primary-background-color); border: 1px solid var(--divider-color); border-radius: 8px; margin-bottom: 6px; }
.fdc-txn[draggable="true"] { cursor: grab; }
.fdc-txn[draggable="true"]:active { cursor: grabbing; }
.fdc-txn.busy { opacity: .55; }
.fdc-txn .top { display: flex; justify-content: space-between; gap: 8px; }
.fdc-txn .name { font-weight: 500; overflow-wrap: anywhere; }
.fdc-txn .amt { font-weight: 600; white-space: nowrap; font-variant-numeric: tabular-nums; }
.fdc-txn .meta { font-size: 12px; color: var(--secondary-text-color); margin: 2px 0 6px; overflow-wrap: anywhere; }
.fdc-txn .pick { display: flex; gap: 8px; align-items: center; }
.fdc-txn .pick .fdc-btn { margin-top: 0; flex: none; }
.fdc-btn:disabled { opacity: .5; cursor: default; }
.fdc-txn select { flex: 1 1 auto; width: 100%; min-width: 0; min-height: 40px; padding: 0 8px; border: 1px solid var(--divider-color); border-radius: 8px; background: var(--card-background-color); color: var(--primary-text-color); font: inherit; }
.fdc-cat { padding: 10px 12px; border: 2px dashed var(--divider-color); border-radius: 10px; min-height: 44px; box-sizing: border-box; transition: border-color .2s, background .2s; }
.fdc-cat.over { border-color: var(--primary-color); background: color-mix(in srgb, var(--primary-color) 8%, transparent); }
.fdc-cat .cat-label { font-weight: 600; font-size: 12px; display: flex; align-items: center; gap: 6px; }
.fdc-cat .cat-dot { width: 8px; height: 8px; border-radius: 2px; flex: none; }
.fdc-cat .cat-count { font-size: 12px; color: var(--secondary-text-color); }
.fdc-status { min-height: 18px; margin: 10px 0 0; font-size: 12px; }
.fdc-status.err { color: var(--error-color, #db4437); }
.fdc-learned { margin-top: 12px; padding: 12px; background: var(--primary-background-color); border-radius: 8px; }
.fdc-learned h4 { margin: 0 0 6px; font-size: 12px; }
.fdc-rule { font-size: 12px; color: var(--secondary-text-color); padding: 2px 0; }
.fdc-none { color: var(--secondary-text-color); font-size: 12px; text-align: center; padding: 20px; }
.fdc-btn { min-height: 40px; margin-top: 8px; padding: 0 16px; border: 0; border-radius: 999px; background: color-mix(in srgb, var(--primary-color) 62%, #000); color: var(--text-primary-color, #fff); font: inherit; cursor: pointer; }
`;

class FdCategorize extends HTMLElement {
  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    if (first) { this._render(); this._load(); }
  }

  setConfig(config) { this._config = config || {}; }

  _e(s) { return window._fd.escHtml(s == null ? "" : String(s)); }

  _render() {
    this.innerHTML = `<ha-card header="${this._e(tr("cz.title"))}"><style>${CSS}</style>
<div class="fdc" id="fdc">
  <p class="fdc-info">${this._e(tr("cz.say"))}</p>
  <div id="body"><div class="fdc-none" role="status">${this._e(tr("cz.loading"))}</div></div>
  <p class="fdc-status" id="status" role="status" aria-live="polite"></p>
  <div class="fdc-learned" id="learned"></div>
</div></ha-card>`;
    this._rules = this._rules || [];
    this._renderRules();
    if (!this._wired) { this._wired = true; this._wire(); }
  }

  async _load() {
    if (!this._hass) return;
    const body = this.querySelector("#body");
    try {
      await window._fd.t("cz.title");
      // A page can hold only bookings this card cannot sort (chain legs, uncounted movements):
      // read on until there is something to show or nothing is left.
      let offset = 0, total = 0, groups = [];
      for (let page = 0; page < MAX_PAGES; page += 1) {
        const data = await this._hass.callApi("GET", `${DOMAIN}/transactions?category=other&limit=${LIMIT}&offset=${offset}`);
        if (!data || data.privacy === "aggregate_only") {
          body.innerHTML = `<div class="fdc-none">${this._e(tr("cz.admin"))}</div>`;
          return;
        }
        const txns = data.transactions || [];
        total = Number(data.total || 0);
        offset += txns.length;
        groups = this._group(txns);
        if (groups.length || !txns.length || offset >= total) break;
      }
      this._groups = groups;
      this._rest = Math.max(0, total - offset);
      this._renderBody();
    } catch (err) {
      console.warn("fd-categorize: load failed", err);
      body.innerHTML = `<div class="fdc-none" role="alert">${this._e(tr("cz.error"))}<br><button type="button" class="fdc-btn" data-act="retry">${this._e(tr("cz.retry"))}</button></div>`;
    }
  }

  /** One entry per merchant key (what a rule is learned under); movements between own accounts left out. */
  _group(txns) {
    const by = new Map();
    for (const t of txns) {
      if (t.transfer_chain_id || t.counted === false) continue;
      const name = t.creditor || t.debtor || t.description || "";
      const key = t.merchant || `nokey:${name}`;
      const g = by.get(key) || { key, merchant: t.merchant || "", name, count: 0, total: 0, last: "" };
      g.count += 1;
      g.total += Number(t.amount) || 0;
      if (!g.last || String(t.date) > g.last) g.last = String(t.date || "");
      by.set(key, g);
    }
    return [...by.values()].sort((a, b) => Math.abs(b.total) - Math.abs(a.total));
  }

  _cats() {
    return Object.keys(window._fd.CAT_LABELS || {}).filter((c) => c !== "other" && c !== "transfers");
  }

  _renderBody() {
    const body = this.querySelector("#body");
    const groups = this._groups || [];
    const reload = `<button type="button" class="fdc-btn" data-act="retry">${this._e(tr("cz.reload"))}</button>`;
    const more = this._rest ? `<div class="fdc-none" tabindex="-1">${this._e(tr("cz.more", { n: this._rest }))}<br>${reload}</div>` : "";
    if (!groups.length) {
      // "all done" only when nothing is left beyond this page either
      body.innerHTML = more || `<div class="fdc-none" tabindex="-1">${this._e(tr("cz.none"))}</div>`;
      return;
    }
    const prevScroll = body.querySelector(".fdc-txns")?.scrollTop || 0;
    const eur = (v) => new Intl.NumberFormat("de-DE", { style: "currency", currency: "EUR" }).format(v);
    const cats = this._cats();
    const opts = `<option value="">${this._e(tr("cz.pick"))}</option>${cats.map((c) => `<option value="${this._e(c)}">${this._e(window._fd.catLabel(c))}</option>`).join("")}`;
    const items = groups.map((g, i) => {
      const name = g.name || tr("cz.unknown");
      const count = g.count === 1 ? tr("cz.booking_one") : tr("cz.bookings", { n: g.count });
      const ok = !!g.merchant;
      return `<div class="fdc-txn${g.busy ? " busy" : ""}" data-i="${i}" draggable="${ok && !g.busy}">
  <div class="top"><span class="name">${this._e(name)}</span><span class="amt">${this._e(eur(g.total))}</span></div>
  <div class="meta">${this._e(count)}${g.last ? ` · ${this._e(g.last)}` : ""}</div>
  ${ok ? `<div class="pick"><select data-pick="${i}" aria-label="${this._e(tr("cz.pick_for", { merchant: name }))}"${g.busy ? " disabled" : ""}>${opts}</select>
  <button type="button" class="fdc-btn" data-act="assign" data-i="${i}" aria-label="${this._e(tr("cz.assign_for", { merchant: name }))}" disabled>${this._e(tr("cz.assign"))}</button></div>`
    : `<div class="meta">${this._e(tr("cz.no_key"))}</div>`}
</div>`;
    }).join("");
    const colors = window._fd.CAT_COLORS || {};
    const targets = cats.map((c) => `<div class="fdc-cat" data-cat="${this._e(c)}">
  <div class="cat-label"><span class="cat-dot" style="background:${this._e(colors[c] || "var(--divider-color)")}"></span>${this._e(window._fd.catLabel(c))}</div>
  <div class="cat-count">${this._e(tr("cz.drop"))}</div></div>`).join("");
    body.innerHTML = `<div class="fdc-grid"><div class="fdc-txns">${items}${more}</div>
<div class="fdc-cats" aria-hidden="true">${targets}</div></div>`;
    const list = body.querySelector(".fdc-txns");
    if (list) list.scrollTop = prevScroll; // a re-render must not jump the list back to the top
  }

  _wire() {
    this.addEventListener("click", (ev) => {
      if (ev.target.closest('[data-act="retry"]')) { this._render(); this._load(); return; }
      const btn = ev.target.closest('[data-act="assign"]');
      if (btn) this._commit(Number(btn.dataset.i));
    });
    // A choice saves a rule for every future booking of that merchant, so the
    // select alone only stages it when the keyboard drives it: ArrowDown on a
    // closed select fires "change" per keypress (Chromium on Windows, Firefox).
    // Enter or the "Zuordnen" button confirms. A pick made with the pointer in
    // the opened list is deliberate and saves at once, as before.
    this.addEventListener("pointerdown", (ev) => {
      this._ptrPick = ev.target.closest ? ev.target.closest("select[data-pick]") : null;
    });
    this.addEventListener("keydown", (ev) => {
      const sel = ev.target.closest && ev.target.closest("select[data-pick]");
      if (!sel) return;
      this._ptrPick = null;
      if (ev.key === "Enter") {
        ev.preventDefault();
        const i = Number(sel.dataset.pick);
        setTimeout(() => this._commit(i), 0); // an open list applies its choice first
      }
    });
    this.addEventListener("change", (ev) => {
      const sel = ev.target.closest("select[data-pick]");
      if (!sel) return;
      if (sel.value && this._ptrPick === sel) { this._ptrPick = null; this._assign(Number(sel.dataset.pick), sel.value); return; }
      const btn = this.querySelector(`[data-act="assign"][data-i="${sel.dataset.pick}"]`);
      if (btn) btn.disabled = !sel.value;
    });
    this.addEventListener("dragstart", (ev) => {
      const card = ev.target.closest && ev.target.closest(".fdc-txn[data-i]");
      if (card) ev.dataTransfer.setData("text/plain", card.dataset.i);
    });
    this.addEventListener("dragover", (ev) => {
      const cat = ev.target.closest && ev.target.closest(".fdc-cat");
      if (cat) { ev.preventDefault(); cat.classList.add("over"); }
    });
    this.addEventListener("dragleave", (ev) => {
      const cat = ev.target.closest && ev.target.closest(".fdc-cat");
      if (cat && !cat.contains(ev.relatedTarget)) cat.classList.remove("over");
    });
    this.addEventListener("drop", (ev) => {
      const cat = ev.target.closest && ev.target.closest(".fdc-cat");
      if (!cat) return;
      ev.preventDefault();
      cat.classList.remove("over");
      const i = Number(ev.dataTransfer.getData("text/plain"));
      if (Number.isInteger(i)) this._assign(i, cat.dataset.cat);
    });
  }

  _status(text, error = false) {
    const el = this.querySelector("#status");
    if (!el) return;
    el.textContent = text;
    el.classList.toggle("err", error);
    el.setAttribute("role", error ? "alert" : "status");
  }

  _reason(err) {
    const code = err && err.body && err.body.error;
    const map = { unavailable: "questions.err_unavailable", admin_required: "questions.err_admin" };
    const key = map[code] || "questions.err";
    const text = tr(key);
    return text !== key ? text : String(code || (err && err.message) || "");
  }

  /** Save the category staged in row i's select (button or Enter). */
  _commit(i) {
    const sel = this.querySelector(`select[data-pick="${i}"]`);
    if (sel && sel.value) this._assign(i, sel.value);
  }

  /** Store the answer as a merchant rule (same endpoint as the questions flow). */
  async _assign(i, category) {
    const g = (this._groups || [])[i];
    if (!g || g.busy || !g.merchant || !category) return;
    const name = g.name || tr("cz.unknown");
    const label = window._fd.catLabel(category);
    g.busy = true;
    this._renderBody();
    this._status(tr("cz.saving", { merchant: name }));
    try {
      await this._hass.callApi("POST", `${DOMAIN}/questions/answer`, { id: g.merchant, category, reach: "merchant" });
      this._groups = this._groups.filter((x) => x !== g);
      this._rules.unshift({ name, label });
      this._status(tr("cz.saved", { merchant: name, category: label }));
      this.dispatchEvent(new CustomEvent("fd-categorized", { bubbles: true, composed: true, detail: { category } }));
    } catch (err) {
      g.busy = false;
      this._status(tr("cz.failed", { merchant: name, reason: this._reason(err) }), true);
    }
    this._renderBody();
    this._renderRules();
    this._focusAfter(i);
  }

  /** Keep the keyboard where the user was: the row now at index i (the next one), else the last, else the notice. */
  _focusAfter(i) {
    const sels = [...this.querySelectorAll("select[data-pick]")];
    const sel = sels.find((el) => Number(el.dataset.pick) >= i) || sels[sels.length - 1];
    const target = sel || this.querySelector('#body [data-act="retry"]') || this.querySelector("#body .fdc-none");
    if (!target) return;
    target.focus({ preventScroll: true });
    (target.closest(".fdc-txn") || target).scrollIntoView({ block: "nearest" });
  }

  _renderRules() {
    const el = this.querySelector("#learned");
    if (!el) return;
    const rules = this._rules || [];
    el.innerHTML = `<h4>${this._e(tr("cz.rules"))}</h4>${rules.length
      ? rules.map((r) => `<div class="fdc-rule">${this._e(r.name)} → ${this._e(r.label)}</div>`).join("")
      : `<div class="fdc-rule">${this._e(tr("cz.rules_none"))}</div>`}`;
  }

  static getStubConfig() { return {}; }
  getCardSize() { return 6; }

  // Sections view: width in columns (multiple of 3 of the 12-col grid), height in rows.
  getGridOptions() {
    return { columns: 12, min_columns: 6, rows: 6, min_rows: 4, max_rows: 12 };
  }
}

window._fd.defineOnce("fd-categorize", FdCategorize);
window._fd.registerCard({
  type: "fd-categorize",
  name: "Finance — Categorize",
  description: "Drag & drop transaction categorization (admin only).",
});
