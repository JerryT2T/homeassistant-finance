/**
 * fd-budget-plan — the household plan, set against what the bank shows.
 *
 * The plan (what the household budgeted: positions with an explicit owner,
 * income per person) exists independently of any bank link. The actual is live
 * bank data. They are never merged: plan amounts are expenses-positive, bank
 * amounts are expenses-negative and are flipped once (see toPlanSign, the
 * mirror of budget_plan.actual_amount_to_plan_sign).
 *
 * Every view combines dimensions - plan x actual x owner x fixed/variable -
 * says what it means and where action is needed. Status is carried by colour
 * and words (passt / knapp / drüber), never red.
 *
 * Mobile: a simple card summary (verdict, fixed/variable, owners, categories,
 * the shared fixed costs). Desktop (container >= 760px): the detail tables
 * (income, cost ledger per owner, transfers, benchmark), marked purple.
 *
 * Admins edit the plan in place on desktop: a ledger row opens a sheet for that
 * position, "+ Position" adds one per owner, an income row edits that person's
 * income. Writes go to POST/DELETE budget_plan/position and POST
 * budget_plan/income only (plan data, never a bank call); a stored position is
 * sent as a partial edit by id, so fields the sheet does not show (debit
 * account) keep their value. Non-admins see no controls.
 *
 * Loads its own plan data from the plan endpoints. The actual comes from
 * window._fd._actual (published by fd-household-section) or the `data`
 * property; without it only the plan side is shown.
 *
 * Properties:
 *   hass  {object} — Home Assistant connection
 *   month {number} — optional month override
 *   year  {number} — optional year override
 *   data  {object} — optional actual data (fd-data-provider shape)
 */

const OWNER_SHARED = "__shared__";
// Person colours come from the shared palette (identity only, #180).
const PERSON_COLORS = (window._fd && window._fd.MEMBER_COLORS) || ["var(--fd-person-a)", "var(--fd-person-b)"];
const SKIP_CATS = { has: (k) => k === "transfers" || String(k).startsWith("income") };

/** Plan gate (GET plan_wizard/gate), shared and cached for 60 s; null when unknown or not allowed. */
function planGate(hass) {
  const fd = window._fd;
  if (!fd._planGate || Date.now() - fd._planGate.at > 60000) {
    fd._planGate = { at: Date.now(), p: hass.callApi("GET", "finance_dashboard/plan_wizard/gate").catch(() => null) };
  }
  return fd._planGate.p;
}

/** New texts: locale key if present, else inline de/en default (never a raw key). */
function T(key, de, en, vars = {}) {
  const f = window._fd;
  const s = f.tSync(key, vars);
  if (s !== key) return s;
  const raw = ((f._hass && f._hass.language) || navigator.language || "en").toLowerCase();
  let text = raw.startsWith("de") ? de : en;
  for (const [k, v] of Object.entries(vars)) text = text.replace(new RegExp(`\\$${k}`, "g"), String(v));
  return text;
}

/** Bank sign (expense negative) -> plan sign (expense positive). */
const toPlanSign = (bank) => -(bank || 0);

/** A number from an <input type="number">, or null when it is empty or not a number. */
const num = (v) => {
  if (v === null || v === undefined || String(v).trim() === "") return null;
  const n = Number(String(v).replace(",", "."));
  return Number.isFinite(n) ? n : null;
};

/** passt / knapp / drüber from actual vs plan (both expense-positive). */
function status(plan, actual) {
  if (!(plan > 0)) return actual > 0 ? "over" : "ok";
  const r = actual / plan;
  return r <= 1.02 ? "ok" : r <= 1.1 ? "near" : "over";
}

/** Edit controls and the sheet (admins only; the sheet sits beside the page). */
const EDIT_CSS = `
.h .sub .btn { margin-left: 8px; }
tr.ed { cursor: pointer; }
@media (hover: hover) { tr.ed:hover td { background: var(--fd-sunk); } }
.rowbtn { padding: 0; border: 0; background: none; color: inherit; font: inherit; text-align: left; cursor: pointer; }
.rowbtn:focus-visible, .sheet button:focus-visible, .sheet input:focus-visible, .sheet select:focus-visible { outline: 2px solid var(--fd-a500); outline-offset: 2px; }
.scrim { position: fixed; inset: 0; z-index: 50; display: flex; align-items: flex-end; justify-content: center; background: var(--fd-scrim); }
.sheet { box-sizing: border-box; width: min(480px, 100%); max-height: 90dvh; overflow: auto; padding: 16px; border-radius: 18px 18px 0 0; background: var(--fd-card); color: var(--fd-t1); box-shadow: var(--fd-sh2); font-size: var(--fd-fs-body); }
.sheet:focus { outline: none; }
.sheet h3 { margin: 0 0 4px; font-size: var(--fd-fs-title); font-weight: 500; }
.sheet label, .sheet .lbl { display: block; margin: 12px 0 4px; font-size: var(--fd-fs-cap); color: var(--fd-t2); }
.sheet input[type=text], .sheet input[type=number], .sheet input[type=month], .sheet select { box-sizing: border-box; width: 100%; min-height: var(--fd-touch); padding: 0 12px; border: 1px solid var(--fd-line); border-radius: 10px; background: var(--fd-page); color: var(--fd-t1); font: inherit; }
.sheet input[aria-invalid=true] { border-color: var(--fd-danger); }
.sheet .two { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
.sheet .two label { margin-top: 12px; }
.sheet .opts { display: flex; flex-wrap: wrap; gap: 6px; }
.sheet .hint { margin-top: 4px; font-size: var(--fd-fs-cap); color: var(--fd-t2); }
.sheet label.chk { display: flex; align-items: center; gap: 10px; min-height: var(--fd-touch); margin: 8px 0 0; font-size: var(--fd-fs-body); color: var(--fd-t1); cursor: pointer; }
.sheet label.chk input { width: 20px; height: 20px; margin: 0; accent-color: var(--fd-a700); }
.sheet .err { margin-top: 10px; color: var(--fd-danger-tx); font-size: var(--fd-fs-cap); }
.sheet .err:empty { display: none; }
.sheet .acts { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: 8px; margin-top: 16px; }
.sheet .acts .grow { margin-right: auto; }
.sheet .cfm { display: grid; gap: 4px; margin: 12px 0 0; padding: 12px; border-radius: 12px; background: var(--fd-sunk); }
.sheet .cfm .acts { margin-top: 4px; }
@media (min-width: 520px) { .scrim { align-items: center; } .sheet { border-radius: 18px; } }
`;

class FdBudgetPlan extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._hass = null;
    this._plan = null;
    this._transfer = null;
    this._error = null;
    this._loading = false;
    this._loaded = false;
    this._data = null;
    this._onActual = () => this._render();
    this._edit = null; // open sheet: {type: "position"|"income", ...}
  }

  get _isAdmin() { return !!(this._hass && this._hass.user && this._hass.user.is_admin); }

  set hass(v) {
    const first = this._hass === null;
    this._hass = v;
    if (first) this._load();
  }

  get hass() {
    return this._hass;
  }

  set month(v) { this._month = v; this._load(); }
  set year(v) { this._year = v; this._load(); }
  set data(v) { this._data = v; this._render(); }

  connectedCallback() {
    window.addEventListener("fd-actual-data", this._onActual);
    if (!this._ctaBound) {
      this._ctaBound = true;
      // Empty-plan CTA: ask the panel to open the plan wizard (fd-open-plan-wizard).
      this.shadowRoot.addEventListener("click", (ev) => {
        if (ev.target.closest('[data-act="planwizard"]')) {
          this.dispatchEvent(new CustomEvent("fd-open-plan-wizard", { bubbles: true, composed: true }));
          return;
        }
        this._onEditClick(ev);
      });
      this.shadowRoot.addEventListener("keydown", (ev) => {
        if (ev.key === "Escape" && this._edit) {
          ev.preventDefault();
          ev.stopPropagation();
          this._closeEdit();
        } else if (this._edit) window._fd.trapTab(ev, this.shadowRoot.querySelector("#sheet .sheet"));
      });
      this.shadowRoot.addEventListener("input", (ev) => {
        // live total of a buffer position (units x unit price)
        if (this._edit && ev.target.closest("[data-buf]")) this._paintBufferTotal();
      });
    }
    this._render();
  }

  disconnectedCallback() {
    window.removeEventListener("fd-actual-data", this._onActual);
    this._edit = null;
    const host = this.shadowRoot.getElementById("sheet");
    if (host) host.innerHTML = "";
  }

  /** Button while the plan gate is open (or unknown); otherwise the expected date. */
  _planCta() {
    const g = this._gate;
    if (g && !g.ready) {
      const when = g.ready_from ? window._fd.fmtDate(g.ready_from) : "";
      return `<span class="muted" role="status">${when ? T("home.plan.gate", "Haushaltsplan ab ca. $date möglich", "Household plan possible from about $date", { date: when }) : T("home.plan.gate_nodata", "Haushaltsplan möglich, sobald $required volle Monate Buchungen da sind", "Household plan possible once $required full months of bookings are in", { required: g.required || 3 })}</span>`;
    }
    return `<button type="button" data-act="planwizard" style="min-height:var(--fd-touch);padding:0 16px;border:0;border-radius:var(--fd-r-pill);background:var(--fd-a-fill);color:var(--fd-on-accent);font:inherit;font-weight:500;cursor:pointer">${T("hh.plan.cta", "Haushaltsplan erstellen", "Create household plan")}</button>`;
  }

  /**
   * Reload all plan data. Safe to call repeatedly: a call while a load is in
   * flight reads once more after it, and resolves with it.
   */
  _load() {
    if (!this._hass) return Promise.resolve();
    if (this._loading) { this._again = true; return this._run; }
    return (this._run = this._read());
  }

  async _read() {
    this._loading = true;
    // A plan that is already shown stays until the new one is there.
    if (this._error || !this._loaded) {
      this._error = null;
      this._render();
    }

    const qs = [];
    if (this._month) qs.push(`month=${this._month}`);
    if (this._year) qs.push(`year=${this._year}`);
    const suffix = qs.length ? `?${qs.join("&")}` : "";

    try {
      // Fetched in parallel — none depends on another.
      const [plan, transfer] = await Promise.all([
        this._hass.callApi("GET", `finance_dashboard/budget_plan${suffix}`),
        this._hass
          .callApi("GET", `finance_dashboard/transfer_plan${suffix}`)
          .catch(() => null),
      ]);
      this._plan = plan;
      this._transfer = transfer;
      this._loaded = true;
    } catch (err) {
      this._error = (err && err.message) || T("hh.plan.load_error", "Haushaltsplan konnte nicht geladen werden", "Could not load the household plan");
    } finally {
      this._loading = false;
      this._render();
    }
    if (this._again) {
      this._again = false;
      return this._load();
    }
    if (this._plan && this._plan.is_empty) {
      planGate(this._hass).then((g) => { this._gate = g; this._render(); });
    }
  }

  /** Public: re-fetch after an import or an edit. */
  refresh() {
    return window._fd.refreshing(this, () => this._load());
  }

  /** Subpage contract: the panel calls reload() after a wizard or dialog closes. */
  reload() {
    return this.refresh();
  }

  /** Category key shared by plan (free text) and bank (keys). */
  _catKey(raw) {
    const { CAT_COLORS, CAT_LABELS } = window._fd;
    const s = String(raw || "").trim().toLowerCase();
    if (!s) return "other";
    if (CAT_COLORS[s]) return s;
    for (const [k, label] of Object.entries(CAT_LABELS)) {
      if (label.toLowerCase() === s) return k;
    }
    return s;
  }

  /** Plan x actual numbers, one object the views draw from. */
  _model(plan) {
    const actual = this._data || (window._fd && window._fd._actual) || null;
    const sum = actual && actual.summary;
    const hasActual = !!(sum && (sum.totalExpenses || 0) > 0);
    const pos = (plan.positions || []).filter((p) => p.is_active);
    const isVar = (p) => p.kind === "buffer";

    const m = {
      hasActual,
      planTotal: plan.costs ? plan.costs.grand_total : pos.reduce((a, p) => a + p.effective_amount, 0),
      planFixed: pos.filter((p) => !isVar(p)).reduce((a, p) => a + p.effective_amount, 0),
      planVar: pos.filter(isVar).reduce((a, p) => a + p.effective_amount, 0),
      actTotal: hasActual ? sum.totalExpenses : 0,
      actFixed: hasActual ? sum.fixedCosts || 0 : 0,
      actVar: hasActual ? sum.variableCosts || 0 : 0,
      owners: [],
      cats: [],
    };

    // Owner rows: ours first, then each person in plan order.
    const hh = actual && actual.household;
    const persons = plan.persons || [];
    const ind = (plan.costs && plan.costs.individual) || {};
    m.owners.push({
      key: OWNER_SHARED, color: "var(--fd-household)",
      plan: plan.costs ? plan.costs.shared : 0,
      act: hh ? hh.total_shared_costs || 0 : null,
    });
    persons.forEach((p, i) => {
      const mem = hh && (hh.members || []).find((x) => x.person === p);
      m.owners.push({
        key: p, color: PERSON_COLORS[i % PERSON_COLORS.length],
        plan: ind[p] || 0, act: mem ? mem.individual_costs || 0 : null,
      });
    });

    // Categories: plan (fixed/variable) against the bank's category totals.
    const cats = new Map();
    const row = (k) => {
      if (!cats.has(k)) cats.set(k, { key: k, planFix: 0, planVar: 0, act: 0 });
      return cats.get(k);
    };
    for (const p of pos) {
      const r = row(this._catKey(p.category));
      if (isVar(p)) r.planVar += p.effective_amount; else r.planFix += p.effective_amount;
    }
    if (hasActual) {
      for (const [k, v] of Object.entries(sum.categories || {})) {
        if (SKIP_CATS.has(k)) continue;
        const a = Math.max(0, toPlanSign(v));
        if (a > 0) row(k).act += a;
      }
    }
    m.cats = [...cats.values()]
      .map((c) => ({ ...c, plan: c.planFix + c.planVar }))
      .filter((c) => c.plan > 0 || c.act > 0)
      .sort((a, b) => Math.max(b.plan, b.act) - Math.max(a.plan, a.act));
    return m;
  }

  _render() {
    const { SHARED_CSS, escHtml } = window._fd || {};
    if (!SHARED_CSS) return;

    const LOCAL_CSS = `
:host { display: block; margin-bottom: 14px; min-width: 0; }
.root, .cols > * { min-width: 0; }
.root { overflow-wrap: anywhere; }
.root { container: bp / inline-size; color: var(--fd-t1); font-size: var(--fd-fs-body); line-height: 1.4; }
.h { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 4px 8px; margin: 0 0 8px; font-size: var(--fd-fs-sub); font-weight: 500; }
.h .sub { font-size: var(--fd-fs-cap); font-weight: 400; color: var(--fd-t2); }
.muted { color: var(--fd-t2); }
.st-ok { --c: var(--fd-ok); --cbg: var(--fd-ok-bg); --cfg: color-mix(in srgb, var(--fd-ok) 72%, var(--fd-t1)); }
.st-near { --c: var(--fd-near); --cbg: var(--fd-near-bg); --cfg: color-mix(in srgb, var(--fd-near) 72%, var(--fd-t1)); }
.st-over { --c: var(--fd-over); --cbg: var(--fd-over-bg); --cfg: color-mix(in srgb, var(--fd-over) 72%, var(--fd-t1)); }
.chip { display: inline-flex; align-items: center; gap: 4px; padding: 1px 9px; border-radius: var(--fd-r-pill); font-size: var(--fd-fs-cap); font-weight: 500; white-space: nowrap; background: var(--cbg); color: var(--cfg); }
.tag { display: inline-block; margin-left: 6px; padding: 0 7px; border: 1px dashed var(--fd-t3); border-radius: var(--fd-r-pill); font-size: var(--fd-fs-cap); color: var(--fd-t2); white-space: nowrap; }
.tag.fix { border-style: solid; border-color: var(--fd-line); background: var(--fd-sunk); }
.dtag { display: inline-flex; align-items: center; gap: 4px; padding: 1px 8px; border-radius: var(--fd-r-pill); font-size: var(--fd-fs-cap); font-weight: 500; background: var(--fd-desktop-bg); color: var(--fd-desktop-tx); white-space: nowrap; }
.dtag::before { content: "\\25C6"; font-size: var(--fd-fs-cap); }
.hero { display: flex; align-items: flex-end; justify-content: space-between; gap: 10px; }
.big { font-size: var(--fd-fs-hero); font-weight: 500; line-height: 1.05; color: var(--cfg, var(--fd-t1)); }
.cap { margin-top: 4px; font-size: var(--fd-fs-cap); color: var(--fd-t2); }
.meter { position: relative; height: 12px; margin: 14px 0 4px; border-radius: 6px; background: var(--fd-sunk); }
.meter > i { position: absolute; left: 0; top: 0; bottom: 0; border-radius: 6px; background: var(--c); }
.meter > b { position: absolute; top: -5px; width: 3px; height: 22px; margin-left: -1.5px; border-radius: 2px; background: var(--fd-t1); box-shadow: 0 0 0 2px var(--fd-card); }
.scale { display: flex; justify-content: space-between; font-size: var(--fd-fs-cap); color: var(--fd-t2); }
.tiles { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-top: 12px; }
.tile { padding: 8px 10px; border-radius: 10px; background: var(--fd-sunk); }
.tile span.l { display: flex; justify-content: space-between; align-items: center; gap: 6px; font-size: var(--fd-fs-cap); color: var(--fd-t2); }
.tile b { display: block; margin-top: 2px; font-size: var(--fd-fs-title); font-weight: 500; }
.tile small { color: var(--fd-t2); font-size: var(--fd-fs-cap); }
.orow { display: grid; grid-template-columns: 6px 1fr auto; align-items: center; column-gap: 10px; padding: 9px 0; }
.orow + .orow { border-top: 1px solid var(--fd-line); }
.orow > i { align-self: stretch; border-radius: 3px; background: var(--oc); }
.orow > span { display: flex; flex-direction: column; min-width: 0; }
.orow > span b { font-weight: 500; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.orow > div { display: flex; align-items: center; gap: 8px; }
.orow em { font-style: normal; font-size: var(--fd-fs-title); font-weight: 500; white-space: nowrap; }
.cat { padding: 8px 0; }
.cat + .cat { border-top: 1px solid var(--fd-line); }
.cat .top { display: flex; justify-content: space-between; align-items: baseline; gap: 8px; }
.cat .top b { font-weight: 500; }
.cat .nums { white-space: nowrap; font-size: var(--fd-fs-cap); color: var(--fd-t2); }
.cat .nums strong { color: var(--cfg, var(--fd-t1)); font-weight: 500; }
.cmp { position: relative; height: 8px; margin-top: 6px; border-radius: 4px; background: var(--fd-sunk); }
.cmp > i { position: absolute; left: 0; top: 0; bottom: 0; border-radius: 4px; background: var(--c, var(--fd-a500)); }
.cmp > b { position: absolute; top: -3px; width: 2px; height: 14px; margin-left: -1px; background: var(--fd-t1); }
.cat.extra { display: none; }
.ins { display: grid; grid-template-columns: 8px 1fr auto; gap: 4px 10px; align-items: start; padding: 8px 0; }
.ins + .ins { border-top: 1px solid var(--fd-line); }
.ins > i { width: 8px; height: 8px; margin-top: 5px; border-radius: 50%; background: var(--c); }
.ins .need { font-size: var(--fd-fs-cap); color: var(--cfg); white-space: nowrap; }
.prow { display: flex; justify-content: space-between; gap: 8px; padding: 7px 0; }
.pos + .prow { border-top: 1px solid var(--fd-line); }
.prow span:first-child { min-width: 0; overflow: hidden; text-overflow: ellipsis; }
.prow span:last-child { white-space: nowrap; }
.dnote { display: flex; align-items: center; gap: 8px; padding: 10px 12px; border: 1px dashed var(--fd-desktop); border-radius: var(--fd-r-card); background: var(--fd-desktop-bg); color: var(--fd-desktop-tx); font-size: var(--fd-fs-cap); margin-bottom: 12px; }
.dsk { display: none; }
.dcard { border: 1px dashed var(--fd-desktop); background: var(--fd-card); }
.dcard > .h { color: var(--fd-t1); }
table { width: 100%; border-collapse: collapse; font-size: var(--fd-fs-body); }
th, td { padding: 7px 10px; text-align: right; white-space: nowrap; }
th:first-child, td:first-child { text-align: left; white-space: normal; }
thead th { font-size: var(--fd-fs-cap); text-transform: uppercase; letter-spacing: .04em; color: var(--fd-t2); font-weight: 500; border-bottom: 1px solid var(--fd-line); }
tbody tr + tr td { border-top: 1px solid var(--fd-line); }
.sub td { font-weight: 500; background: var(--fd-sunk); }
.scroll { overflow-x: auto; }
.badge { display: inline-flex; align-items: center; gap: 5px; font-size: var(--fd-fs-cap); padding: 1px 10px; border-radius: var(--fd-r-pill); font-weight: 500; }
.badge.ok { background: var(--fd-ok-bg); color: var(--fd-ok-tx); }
.badge.warn { background: var(--fd-near-bg); color: var(--fd-near-tx); }
.pockets { display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 10px; }
.pocket { padding: 10px 12px; border-radius: 10px; background: var(--fd-sunk); }
.pocket .who { display: flex; align-items: center; gap: 6px; font-size: var(--fd-fs-cap); color: var(--fd-t2); }
.pocket .dot { width: 8px; height: 8px; border-radius: 50%; }
.pocket .amt { margin-top: 2px; font-size: 20px; font-weight: 500; }
.pocket .brk { margin-top: 4px; font-size: var(--fd-fs-cap); color: var(--fd-t2); line-height: 1.5; }
.empty { padding: 4px 0; color: var(--fd-t2); line-height: 1.6; }
.empty code { display: block; margin-top: 10px; padding: 10px 12px; border-radius: 8px; background: var(--fd-sunk); font-size: var(--fd-fs-cap); white-space: pre-wrap; word-break: break-word; color: var(--fd-t1); }
@container bp (min-width: 640px) {
  .tiles { grid-template-columns: repeat(2, 1fr); }
  .cat.extra { display: block; }
}
@container bp (min-width: 760px) {
  .dsk { display: block; }
  .mob { display: none; }
  .big { font-size: 40px; }
  .cols { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: 12px; align-items: start; }
  .cols > .card { margin-bottom: 0; }
  .cols { margin-bottom: 12px; }
}
`;

    const title = T("hh.plan.title", "Haushaltsplan", "Household plan");
    const head = this.hasAttribute("embedded") ? "" : `<fd-subpage-header title="${escHtml(title)}"></fd-subpage-header>`;
    // The edit sheet lives beside the page, so a repaint of the page (new actuals,
    // a reload after saving) never throws away what is being typed.
    const wrap = (inner) => {
      if (!this.shadowRoot.getElementById("main")) {
        this.shadowRoot.innerHTML = `<style>${SHARED_CSS}${LOCAL_CSS}${EDIT_CSS}</style><div id="main"></div><div id="sheet"></div>`;
      }
      this.shadowRoot.getElementById("main").innerHTML = `<div class="root">${head}${inner}</div>`;
    };

    if (this._error) {
      wrap(`<div class="card"><div class="empty">${escHtml(this._error)}</div></div>`);
      return;
    }
    if (!this._loaded) {
      wrap(`<div class="card"><div class="empty">${T("hh.plan.loading", "Wird geladen …", "Loading …")}</div></div>`);
      return;
    }

    const plan = this._plan || {};
    if (plan.is_empty) {
      wrap(`<div class="card">
  <div class="empty">
    ${T("hh.plan.empty", "Noch kein Haushaltsplan vorhanden. Er entsteht aus deinen Buchungen: Einkommen, Fixkosten, Töpfe und Sparziele.", "No household plan yet. It is built from your bookings: income, fixed costs, pots and savings goals.")}
    <div style="margin-top:12px">${this._planCta()}</div>
  </div></div>`);
      return;
    }

    const m = this._model(plan);
    wrap(`
<div class="cols">${this._renderVerdict(m, escHtml)}</div>
<div class="cols">${this._renderOwners(m, escHtml)}
${this._renderCategories(m, escHtml)}</div>
${this._renderSharedList(plan, escHtml)}
<div class="mob dnote"><span class="dtag">${T("hh.desktop", "Nur am Desktop", "Desktop only")}</span>
  ${T("hh.mobile_note", "Einkommen, Positionen je Person und Umbuchungen findest du am Desktop.", "Income, positions per person and transfers are on desktop.")}</div>
<div class="dsk">
${this._renderPockets(plan, escHtml)}
${this._renderIncome(plan, escHtml)}
${this._renderLedger(plan, escHtml)}
${this._renderTransfer(escHtml)}
</div>`);
  }

  /** Hero: plan vs actual overall, fixed/variable, and what it means. */
  _renderVerdict(m, escHtml) {
    const { eur, CAT_LABELS } = window._fd;
    const ownerName = (o) => (o.key === OWNER_SHARED ? T("hh.ours.title", "Gemeinsam", "Ours") : o.key);
    const title = T("hh.verdict.title", "Plan gegen Ist", "Plan vs actual");
    const stLabel = (s) => (s === "ok" ? T("hh.status.ok", "passt", "fine")
      : s === "near" ? T("hh.status.near", "knapp", "tight") : T("hh.status.over", "drüber", "over"));

    if (!m.hasActual) {
      return `<div class="card"><div class="h">${title}<span class="sub">${T("hh.plan.month", "Haushaltsplan", "Household plan")}</span></div>
<div class="hero"><div><div class="big">${eur(m.planTotal)}</div>
<div class="cap">${T("hh.verdict.plan_only", "geplante Ausgaben im Monat – Ist-Daten folgen mit dem Bankabruf.", "planned spending per month – actuals follow with the bank fetch.")}</div></div></div>
<div class="tiles">
 <div class="tile"><span class="l">${T("hh.fixed", "Fix", "Fixed")}</span><b>${eur(m.planFixed)}</b></div>
 <div class="tile"><span class="l">${T("hh.variable", "Variabel", "Variable")}</span><b>${eur(m.planVar)}</b></div>
</div></div>`;
    }

    const st = status(m.planTotal, m.actTotal);
    const diff = m.actTotal - m.planTotal;
    const max = Math.max(m.planTotal, m.actTotal, 1) * 1.08;
    const verdict = diff > 0.5
      ? T("hh.verdict.over", "$d mehr als geplant", "$d more than planned", { d: eur(diff) })
      : T("hh.verdict.under", "$d unter Plan", "$d under plan", { d: eur(-diff) });

    const tile = (label, plan, act) => {
      const s = status(plan, act);
      return `<div class="tile st-${s}"><span class="l">${label}<span class="chip">${stLabel(s)}</span></span>
<b>${eur(act)}</b><small>${T("hh.plan.word", "Plan", "Plan")} ${eur(plan)}</small></div>`;
    };

    // Rule-based reading: what it means and where to act.
    const ins = [];
    ins.push(st === "ok"
      ? { s: "ok", t: T("hh.ins.total_ok", "Insgesamt im Plan.", "Overall on plan."), act: false }
      : { s: st, t: T("hh.ins.total_over", "Insgesamt $d über dem Plan – die Quelle steht unten.", "Overall $d over plan – the source is below.", { d: eur(Math.max(diff, 0)) }), act: true });
    const fixDiff = m.actFixed - m.planFixed;
    if (m.planFixed > 0 && Math.abs(fixDiff) / m.planFixed > 0.05) {
      ins.push({ s: fixDiff > 0 ? "over" : "near", act: true,
        t: T("hh.ins.fixed_off", "Fixkosten weichen um $d vom Plan ab – Plan oder Vertrag prüfen.", "Fixed costs differ from plan by $d – check the plan or the contract.", { d: eur(Math.abs(fixDiff)) }) });
    } else {
      ins.push({ s: "ok", act: false, t: T("hh.ins.fixed_ok", "Fixkosten laufen wie geplant.", "Fixed costs run as planned.") });
    }
    const varDiff = m.actVar - m.planVar;
    const worst = m.cats.filter((c) => c.act > c.plan && c.planFix === 0).sort((a, b) => (b.act - b.plan) - (a.act - a.plan))[0];
    if (varDiff > 0.5 && status(m.planVar, m.actVar) !== "ok") {
      ins.push({ s: status(m.planVar, m.actVar), act: true,
        t: worst
          ? T("hh.ins.var_over_cat", "Variable Kosten $d über Plan, am meisten bei $c.", "Variable costs $d over plan, most in $c.", { d: eur(varDiff), c: CAT_LABELS[worst.key] || worst.key })
          : T("hh.ins.var_over", "Variable Kosten liegen $d über Plan.", "Variable costs are $d over plan.", { d: eur(varDiff) }) });
    } else {
      ins.push({ s: "ok", act: false, t: T("hh.ins.var_ok", "Variable Kosten im Rahmen.", "Variable costs within range.") });
    }
    const wo = m.owners.filter((o) => o.act != null).map((o) => ({ o, d: o.act - o.plan }))
      .filter((x) => status(x.o.plan, x.o.act) === "over").sort((a, b) => b.d - a.d)[0];
    if (wo) {
      ins.push({ s: "over", act: true, t: T("hh.ins.owner_over", "$n liegt $d über dem eigenen Plan.", "$n is $d over their own plan.", { n: ownerName(wo.o), d: eur(wo.d) }) });
    }
    const insHtml = ins.map((i) => `<div class="ins st-${i.s}"><i></i><span>${escHtml(i.t)}</span>
<span class="need">${i.act ? T("hh.ins.act", "hier ansehen", "take a look") : T("hh.ins.none", "kein Handlungsbedarf", "no action needed")}</span></div>`).join("");

    return `<div class="card st-${st}">
<div class="h">${title}<span class="sub">${T("hh.plan.month", "Haushaltsplan", "Household plan")}</span></div>
<div class="hero"><div><div class="big">${eur(m.actTotal)}</div>
<div class="cap">${T("hh.verdict.of", "ausgegeben, geplant $p", "spent, planned $p", { p: eur(m.planTotal) })} · ${escHtml(verdict)}</div></div>
<span class="chip">${stLabel(st)}</span></div>
<div class="meter" role="img" aria-label="${title}"><i style="width:${Math.min(100, m.actTotal / max * 100)}%"></i><b style="left:${m.planTotal / max * 100}%"></b></div>
<div class="scale"><span>${T("hh.actual.word", "Ist", "Actual")}</span><span>${T("hh.plan.word", "Plan", "Plan")} ${eur(m.planTotal)}</span></div>
<div class="tiles">${tile(T("hh.fixed", "Fix", "Fixed"), m.planFixed, m.actFixed)}${tile(T("hh.variable", "Variabel", "Variable"), m.planVar, m.actVar)}</div>
</div>
<div class="card"><div class="h">${T("hh.means", "Was das heißt", "What it means")}</div>${insHtml}</div>`;
  }

  /** Ours / each person: plan against actual. */
  _renderOwners(m, escHtml) {
    const { eur } = window._fd;
    const rows = m.owners.map((o) => {
      const has = o.act != null && m.hasActual;
      const s = has ? status(o.plan, o.act) : "ok";
      const name = o.key === OWNER_SHARED ? T("hh.ours.title", "Gemeinsam", "Ours") : o.key;
      const lab = s === "ok" ? T("hh.status.ok", "passt", "fine") : s === "near" ? T("hh.status.near", "knapp", "tight") : T("hh.status.over", "drüber", "over");
      return `<div class="orow st-${s}" style="--oc:${o.color}"><i></i>
<span><b>${escHtml(name)}</b><small class="muted">${T("hh.plan.word", "Plan", "Plan")} ${eur(o.plan)}${has ? "" : ""}</small></span>
<div>${has ? `<em>${eur(o.act)}</em><span class="chip">${lab}</span>` : `<em>${eur(o.plan)}</em>`}</div></div>`;
    }).join("");
    return `<div class="card"><div class="h">${T("hh.owners.title", "Wer trägt was", "Who carries what")}
<span class="sub">${T("hh.owners.sub", "Fixkosten gemeinsam, eigene je Person", "Shared fixed costs, own costs per person")}</span></div>${rows}</div>`;
  }

  /** Categories: plan marker against the actual bar; fixed/variable tag. */
  _renderCategories(m, escHtml) {
    const { eur, CAT_LABELS } = window._fd;
    if (!m.cats.length) return "";
    const items = m.cats.map((c, i) => {
      const s = m.hasActual ? status(c.plan, c.act) : "ok";
      const kind = c.planFix > 0 && c.planVar > 0 ? "" : c.planVar > 0
        ? `<span class="tag">${T("hh.variable", "Variabel", "Variable")}</span>`
        : `<span class="tag fix">${T("hh.fixed", "Fix", "Fixed")}</span>`;
      const max = Math.max(c.plan, c.act, 1) * 1.08;
      const nums = m.hasActual
        ? `<strong>${eur(c.act)}</strong> / ${eur(c.plan)}`
        : `${eur(c.plan)}`;
      return `<div class="cat st-${s}${i >= 5 ? " extra" : ""}">
<div class="top"><b>${escHtml(CAT_LABELS[c.key] || c.key)}${kind}</b><span class="nums">${nums}</span></div>
<div class="cmp"><i style="width:${Math.min(100, (m.hasActual ? c.act : c.plan) / max * 100)}%"></i><b style="left:${c.plan / max * 100}%"></b></div></div>`;
    }).join("");
    return `<div class="card"><div class="h">${T("hh.cats.title", "Nach Kategorie", "By category")}
<span class="sub">${m.hasActual ? T("hh.cats.sub", "Ist / Plan, Strich = Plan", "Actual / plan, line = plan") : T("hh.plan.word", "Plan", "Plan")}</span></div>${items}</div>`;
  }

  /** Shared fixed costs: visible to everybody, also on the phone. */
  _renderSharedList(plan, escHtml) {
    const { eur } = window._fd;
    const items = (plan.positions || []).filter((p) => p.owner === OWNER_SHARED && p.is_active);
    if (!items.length) return "";
    const rows = items.map((p) => `<div class="prow"><span>${escHtml(p.name)}<span class="tag${p.kind === "buffer" ? "" : " fix"}">${p.kind === "buffer" ? T("hh.variable", "Variabel", "Variable") : T("hh.fixed", "Fix", "Fixed")}</span></span><span>${eur(p.effective_amount)}</span></div>`).join("");
    return `<div class="card mob"><div class="h">${T("hh.shared.title", "Gemeinsame Fixkosten", "Shared fixed costs")}
<span class="sub">${eur(plan.costs ? plan.costs.shared : 0)}</span></div>${rows}</div>`;
  }

  _renderPockets(plan, escHtml) {
    const { eur } = window._fd;
    const split = plan.split || {};
    const members = split.members || [];
    if (!members.length) return "";
    // The steps from income to pocket money, per split model. Pooled: the shared
    // costs left the pool before the rest was shared out. Otherwise: own income
    // minus the own part of them, then maybe an equal share of what remains.
    const minus = (key, de, en, v) => `<br>− ${T(key, de, en)} ${eur(v)}`;
    const steps = (mm) => {
      const own = minus("hh.pocket.own", "eigene Fixkosten", "own fixed costs", mm.individual_costs);
      if (split.model === "pooled_equal") return `${T("hh.pocket.share", "Anteil am Rest", "Share of remainder")} ${eur(mm.remainder_share)}${own}`;
      const evened = mm.spielgeld - (mm.net_income - mm.shared_costs_share - mm.individual_costs);
      return `${T("hh.pocket.net", "Nettoeinkommen", "Net income")} ${eur(mm.net_income)}${minus("hh.pocket.shared", "Anteil an gemeinsamen Kosten", "share of shared costs", mm.shared_costs_share)}${own}${split.remainder_mode === "equal_split" && Math.abs(evened) > 0.015
        ? `<br>${evened < 0 ? "−" : "+"} ${T("hh.pocket.evened", "Ausgleich: Rest gleich verteilt", "evened out: remainder shared equally")} ${eur(Math.abs(evened))}` : ""}`;
    };
    const cards = members.map((mm, i) => `
<div class="pocket"><div class="who"><span class="dot" style="background:${PERSON_COLORS[i % PERSON_COLORS.length]}"></span>${escHtml(mm.person)}</div>
<div class="amt">${eur(mm.spielgeld)}</div>
<div class="brk">${steps(mm)}</div></div>`).join("");
    return `<div class="card dcard"><div class="h"><span>${T("hh.pocket.title", "Taschengeld laut Plan", "Pocket money by plan")} <span class="dtag">${T("hh.desktop", "Nur am Desktop", "Desktop only")}</span></span>
<span class="sub">${eur(split.spielgeld_total)} · ${T("hh.pocket.model", "Modell", "Model")} ${escHtml(split.model || "")}</span></div><div class="pockets">${cards}</div></div>`;
  }

  _renderIncome(plan, escHtml) {
    const { eur } = window._fd;
    const pct = (v) => `${(v || 0).toFixed(1)} %`;
    const admin = this._isAdmin;
    const rows = (plan.income || []).map((e) => `
<tr${admin ? ` class="ed" data-inc="${escHtml(e.person)}"` : ""}><td>${admin ? `<button type="button" class="rowbtn" data-inc="${escHtml(e.person)}" aria-label="${escHtml(T("hh.income.edit", "Einkommen von $n bearbeiten", "Edit income of $n", { n: e.person }))}">${escHtml(e.person)}</button>` : escHtml(e.person)}</td><td>${eur(e.deposit)}</td><td>${eur(e.insurance_mandatory)}</td><td>${eur(e.tax_adjustment)}</td><td><strong>${eur(e.net)}</strong></td><td class="muted">${pct(e.share)}</td></tr>`).join("");
    return `<div class="card dcard"><div class="h"><span>${T("hh.income.title", "Einkommen", "Income")} <span class="dtag">${T("hh.desktop", "Nur am Desktop", "Desktop only")}</span></span>
<span class="sub">${eur(plan.income_net_total)} ${T("hh.income.net_total", "netto gesamt", "net in total")}</span></div>
<div class="scroll"><table><thead><tr><th>${T("hh.income.person", "Person", "Person")}</th><th>${T("hh.income.deposit", "Eingang", "Deposit")}</th><th>${T("hh.income.insurance", "Privat-KV", "Private insurance")}</th><th>${T("hh.income.tax", "Steuerausgleich", "Tax adjustment")}</th><th>${T("hh.income.net", "Netto", "Net")}</th><th>${T("hh.income.share", "Anteil", "Share")}</th></tr></thead><tbody>${rows}</tbody></table></div></div>`;
  }

  _renderLedger(plan, escHtml) {
    const { eur } = window._fd;
    const positions = plan.positions || [];
    const admin = this._isAdmin;
    if (!positions.length && !admin) return "";
    const costs = plan.costs || {};
    const groups = new Map();
    if (admin) {
      // every owner gets a card, so "+ Position" is there before the first one
      groups.set(OWNER_SHARED, []);
      for (const person of plan.persons || []) groups.set(person, []);
    }
    for (const p of positions) {
      if (!groups.has(p.owner)) groups.set(p.owner, []);
      groups.get(p.owner).push(p);
    }
    const personIdx = (o) => (plan.persons || []).indexOf(o);
    const label = (o) => (o === OWNER_SHARED ? T("hh.ours.title", "Gemeinsam", "Ours") : o);
    const total = (o) => (o === OWNER_SHARED ? costs.shared : (costs.individual || {})[o]);
    const colorOf = (o) => (o === OWNER_SHARED ? "var(--fd-household)" : PERSON_COLORS[Math.max(0, personIdx(o)) % PERSON_COLORS.length]);

    return [...groups.entries()]
      .sort((a, b) => (a[0] === OWNER_SHARED ? -1 : b[0] === OWNER_SHARED ? 1 : 0))
      .map(([owner, items]) => {
        const rows = items.map((p) => {
          const tags = [`<span class="tag${p.kind === "buffer" ? "" : " fix"}">${p.kind === "buffer" ? T("hh.variable", "Variabel", "Variable") : T("hh.fixed", "Fix", "Fixed")}</span>`];
          if (p.kind === "buffer") {
            tags.push(`<span class="tag">${T("hh.buffer", "Puffer", "Buffer")} ${p.buffer_units || "?"} × ${eur(p.buffer_unit_price)}</span>`);
          }
          if (p.valid_until) tags.push(`<span class="tag">${T("hh.until", "bis", "until")} ${escHtml(p.valid_until)}</span>`);
          if (!p.is_active) tags.push(`<span class="tag">${T("hh.inactive", "inaktiv", "inactive")}</span>`);
          if (p.suspended) tags.push(`<span class="tag">${T("hh.suspended", "pausiert", "paused")}</span>`);
          const name = admin
            ? `<button type="button" class="rowbtn" data-pos="${escHtml(p.id)}" aria-label="${escHtml(T("hh.edit.open", "$n bearbeiten", "Edit $n", { n: p.name }))}">${escHtml(p.name)}</button>`
            : escHtml(p.name);
          const cat = this._catKey(p.category);
          return `<tr${admin ? ` class="ed" data-pos="${escHtml(p.id)}"` : ""}><td>${name}${tags.join("")}</td><td class="muted">${escHtml(window._fd.CAT_LABELS[cat] || p.category || "")}</td><td>${eur(p.effective_amount)}</td></tr>`;
        }).join("") || `<tr><td class="muted" colspan="3">${T("hh.edit.empty_owner", "Noch keine Positionen.", "No positions yet.")}</td></tr>`;
        const add = admin
          ? `<button type="button" class="btn ghost sm" data-add="${escHtml(owner)}">${T("hh.edit.add", "+ Position", "+ Position")}</button>`
          : "";
        return `<div class="card dcard"><div class="h"><span><span class="dot" style="display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:6px;background:${colorOf(owner)}"></span>${T("hh.ledger.title", "Kosten", "Costs")} — ${escHtml(label(owner))} <span class="dtag">${T("hh.desktop", "Nur am Desktop", "Desktop only")}</span></span>
<span class="sub">${eur(total(owner) || 0)}${add}</span></div>
<div class="scroll"><table><thead><tr><th>${T("hh.ledger.position", "Position", "Position")}</th><th>${T("hh.ledger.category", "Kategorie", "Category")}</th><th>${T("hh.ledger.amount", "Betrag", "Amount")}</th></tr></thead><tbody>${rows}</tbody></table></div></div>`;
      }).join("");
  }

  // ---- editing (admins, desktop) ---------------------------------------------

  /** Expense areas a position can belong to (income and transfers are no plan cost). */
  _catChoices(current) {
    const { CAT_LABELS } = window._fd;
    const keys = Object.keys(CAT_LABELS).filter((k) => !k.startsWith("income") && k !== "transfers");
    if (current && !keys.includes(current)) keys.push(current);
    return keys;
  }

  _ownerLabel(o) {
    return o === OWNER_SHARED ? T("hh.ours.title", "Gemeinsam", "Ours") : o;
  }

  _onEditClick(ev) {
    if (!this._isAdmin) return;
    const t = ev.target;
    if (this._edit && this.shadowRoot.getElementById("sheet").contains(t)) {
      const a = t.closest("[data-act]");
      const act = a && a.dataset.act;
      if (act === "scrim" && t === a) this._closeEdit();
      else if (act === "cancel") this._closeEdit();
      else if (act === "save") this._saveEdit();
      else if (act === "delete") this._askDelete(true);
      else if (act === "delete-no") this._askDelete(false);
      else if (act === "delete-yes") this._deletePosition();
      else if (act === "kind") this._setKind(a.dataset.kind);
      return;
    }
    const add = t.closest("[data-add]");
    if (add) return this._openPosition(null, add.dataset.add, add);
    const pos = t.closest("[data-pos]");
    if (pos) return this._openPosition(pos.dataset.pos, null, pos);
    const inc = t.closest("[data-inc]");
    if (inc) return this._openIncome(inc.dataset.inc, inc);
  }

  _openPosition(id, owner, opener) {
    const plan = this._plan || {};
    const p = id ? (plan.positions || []).find((x) => x.id === id) : null;
    if (id && !p) return;
    this._edit = {
      type: "position", id: p ? p.id : null, back: this._backSel(opener), error: "", saving: false, confirm: false,
      d: p ? {
        name: p.name || "", owner: p.owner, kind: p.kind === "buffer" ? "buffer" : "fixed",
        amount: p.amount ?? "", buffer_units: p.buffer_units ?? "", buffer_unit_price: p.buffer_unit_price ?? "",
        category: this._catKey(p.category), valid_from: p.valid_from || "", valid_until: p.valid_until || "",
        suspended: !!p.suspended, note: p.note || "",
      } : {
        name: "", owner: owner || OWNER_SHARED, kind: "fixed", amount: "", buffer_units: "", buffer_unit_price: "",
        category: "other", valid_from: "", valid_until: "", suspended: false, note: "",
      },
    };
    this._paintEdit();
    this.shadowRoot.getElementById("e-name")?.focus();
  }

  _openIncome(person, opener) {
    const e = ((this._plan || {}).income || []).find((x) => x.person === person);
    if (!e) return;
    this._edit = {
      type: "income", person, back: this._backSel(opener), error: "", saving: false,
      d: { deposit: e.deposit ?? 0, insurance: Math.abs(e.insurance_mandatory || 0), tax: e.tax_adjustment ?? 0 },
    };
    this._paintEdit();
    this.shadowRoot.getElementById("e-deposit")?.focus();
  }

  /** Selector of the control that opened the sheet, to return the focus there. */
  _backSel(el) {
    if (!el) return null;
    const k = ["pos", "add", "inc"].find((x) => el.dataset && el.dataset[x] !== undefined);
    return k ? { k, v: el.dataset[k] } : null;
  }

  _closeEdit() {
    const back = this._edit && this._edit.back;
    this._edit = null;
    const host = this.shadowRoot.getElementById("sheet");
    if (host) host.innerHTML = "";
    if (back) this._focusBack(back);
  }

  _focusBack(back) {
    const el = [...this.shadowRoot.querySelectorAll(`button[data-${back.k}]`)].find((b) => b.dataset[back.k] === back.v);
    el?.focus();
  }

  /** Copy what is typed into the state before a repaint. */
  _readForm() {
    const s = this._edit;
    if (!s) return;
    const root = this.shadowRoot;
    s.bad = s.bad || new Set();
    root.querySelectorAll("#sheet [data-f]").forEach((el) => {
      const f = el.dataset.f;
      s.d[f] = el.type === "checkbox" ? el.checked : el.value;
      // A number field the browser cannot parse ("1.200,50") reports value "":
      // remember it, so a save refuses instead of storing 0. The mark stays
      // across a repaint (which empties the field) until a valid value is typed.
      if (el.type === "number") {
        if (el.validity && el.validity.badInput) s.bad.add(f);
        else if (el.value !== "") s.bad.delete(f);
      }
    });
  }

  /** aria-invalid for a number field the browser rejected. */
  _inv(s, f) {
    return s.bad && s.bad.has(f) ? ' aria-invalid="true"' : "";
  }

  _setKind(kind) {
    if (!this._edit || this._edit.type !== "position") return;
    this._readForm();
    this._edit.d.kind = kind === "buffer" ? "buffer" : "fixed";
    this._paintEdit();
    this.shadowRoot.querySelector(`#sheet [data-kind="${this._edit.d.kind}"]`)?.focus();
  }

  _askDelete(on) {
    if (!this._edit) return;
    this._readForm();
    this._edit.confirm = on;
    this._paintEdit();
    this.shadowRoot.querySelector(on ? '#sheet [data-act="delete-no"]' : '#sheet [data-act="delete"]')?.focus();
  }

  _paintBufferTotal() {
    const el = this.shadowRoot.getElementById("e-buftotal");
    if (!el) return;
    const u = num(this.shadowRoot.getElementById("e-units")?.value) || 0;
    const pr = num(this.shadowRoot.getElementById("e-price")?.value) || 0;
    el.textContent = T("hh.edit.buffer_total", "ergibt $v im Monat", "makes $v per month", { v: window._fd.eur(Math.round(u * pr * 100) / 100) });
  }

  _paintEdit() {
    const s = this._edit;
    const host = this.shadowRoot.getElementById("sheet");
    if (!host) return;
    if (!s) { host.innerHTML = ""; return; }
    const e = window._fd.escHtml;
    const inner = s.type === "income" ? this._incomeForm(s, e) : this._positionForm(s, e);
    let scrim = host.querySelector(":scope > .scrim");
    if (!scrim) {
      host.innerHTML = `<div class="scrim" data-act="scrim"><div class="sheet" role="dialog" aria-modal="true" aria-labelledby="e-h" tabindex="-1"></div></div>`;
      scrim = host.firstElementChild;
    }
    const sheet = scrim.firstElementChild;
    const top = sheet.scrollTop;
    sheet.innerHTML = inner;
    sheet.scrollTop = top;
    this._paintBufferTotal();
  }

  _positionForm(s, e) {
    const d = s.d;
    const plan = this._plan || {};
    const owners = [OWNER_SHARED, ...(plan.persons || [])];
    if (d.owner && !owners.includes(d.owner)) owners.push(d.owner);
    const opt = (v, label, cur) => `<option value="${e(v)}"${v === cur ? " selected" : ""}>${e(label)}</option>`;
    const val = (v) => e(v === null || v === undefined ? "" : String(v));
    const kindBtn = (k, label) => `<button type="button" class="chip-btn" data-act="kind" data-kind="${k}" aria-pressed="${d.kind === k}">${e(label)}</button>`;
    const amount = d.kind === "buffer"
      ? `<div class="two"><div><label for="e-units">${T("hh.edit.units", "Menge", "Units")}</label><input id="e-units" type="number" step="0.01" inputmode="decimal" data-f="buffer_units" data-buf value="${val(d.buffer_units)}"${this._inv(s, "buffer_units")}></div>
<div><label for="e-price">${T("hh.edit.unit_price", "Preis pro Einheit", "Price per unit")}</label><input id="e-price" type="number" step="0.01" inputmode="decimal" data-f="buffer_unit_price" data-buf value="${val(d.buffer_unit_price)}"${this._inv(s, "buffer_unit_price")}></div></div>
<div class="hint" id="e-buftotal" aria-live="polite"></div>`
      : `<label for="e-amount">${T("hh.edit.amount", "Betrag pro Monat", "Amount per month")}</label><input id="e-amount" type="number" step="0.01" inputmode="decimal" data-f="amount" value="${val(d.amount)}" aria-describedby="e-amount-hint"${this._inv(s, "amount")}>
<div class="hint" id="e-amount-hint">${T("hh.edit.amount_hint", "Ausgabe positiv, Erstattung oder Gutschrift negativ.", "Expense positive, refund or credit negative.")}</div>`;
    const title = s.id ? T("hh.edit.title", "Position bearbeiten", "Edit position") : T("hh.edit.add_title", "Neue Position", "New position");
    const confirm = s.confirm
      ? `<div class="cfm" role="alertdialog" aria-labelledby="cfm-h" aria-describedby="cfm-d"><b id="cfm-h">${e(T("hh.edit.delete_confirm", "„$n“ aus dem Plan löschen?", "Delete “$n” from the plan?", { n: d.name }))}</b>
<span class="muted" id="cfm-d">${T("hh.edit.delete_hint", "Die Position verschwindet aus Plan und Vergleich. Buchungen bleiben unberührt.", "The position leaves the plan and the comparison. Bookings stay untouched.")}</span>
<div class="acts"><button type="button" class="btn ghost" data-act="delete-no">${T("hh.edit.cancel", "Abbrechen", "Cancel")}</button><button type="button" class="btn danger" data-act="delete-yes"${s.saving ? " disabled" : ""}>${T("hh.edit.delete_yes", "Endgültig löschen", "Delete for good")}</button></div></div>`
      : "";
    return `<h3 id="e-h">${title}</h3>
<label for="e-name">${T("hh.edit.name", "Name", "Name")}</label><input id="e-name" type="text" maxlength="80" data-f="name" value="${val(d.name)}" required>
<label for="e-owner">${T("hh.edit.owner", "Wer trägt sie", "Who carries it")}</label><select id="e-owner" data-f="owner">${owners.map((o) => opt(o, this._ownerLabel(o), d.owner)).join("")}</select>
<div class="lbl" id="e-kind">${T("hh.edit.kind", "Art", "Type")}</div>
<div class="opts" role="group" aria-labelledby="e-kind">${kindBtn("fixed", T("hh.fixed", "Fix", "Fixed"))}${kindBtn("buffer", T("hh.edit.kind_buffer", "Puffer (Menge × Preis)", "Buffer (units × price)"))}</div>
${amount}
<label for="e-cat">${T("hh.edit.category", "Lebensbereich", "Life area")}</label><select id="e-cat" data-f="category">${this._catChoices(d.category).map((k) => opt(k, window._fd.CAT_LABELS[k] || k, d.category)).join("")}</select>
<div class="two"><div><label for="e-from">${T("hh.edit.valid_from", "Gültig ab", "Valid from")}</label><input id="e-from" type="month" data-f="valid_from" value="${val(d.valid_from)}"></div>
<div><label for="e-until">${T("hh.edit.valid_until", "Gültig bis", "Valid until")}</label><input id="e-until" type="month" data-f="valid_until" value="${val(d.valid_until)}"></div></div>
<label class="chk"><input type="checkbox" data-f="suspended"${d.suspended ? " checked" : ""}>${T("hh.edit.suspended", "Pausiert: im Rückblick wird keine Buchung erwartet", "Paused: the review expects no booking")}</label>
<label for="e-note">${T("hh.edit.note", "Notiz", "Note")}</label><input id="e-note" type="text" maxlength="200" data-f="note" value="${val(d.note)}">
<div class="err" role="alert">${e(s.error)}</div>
${confirm}
<div class="acts">${s.id && !s.confirm ? `<button type="button" class="btn danger grow" data-act="delete"${s.saving ? " disabled" : ""}>${T("hh.edit.delete", "Löschen", "Delete")}</button>` : ""}
<button type="button" class="btn ghost" data-act="cancel">${T("hh.edit.cancel", "Abbrechen", "Cancel")}</button>
<button type="button" class="btn" data-act="save"${s.saving ? " disabled" : ""}>${s.saving ? T("hh.edit.saving", "Speichert …", "Saving …") : T("hh.edit.save", "Speichern", "Save")}</button></div>`;
  }

  _incomeForm(s, e) {
    const d = s.d;
    const val = (v) => e(v === null || v === undefined ? "" : String(v));
    const field = (id, f, label, hint, v) => `<label for="${id}">${label}</label><input id="${id}" type="number" step="0.01" inputmode="decimal" data-f="${f}" value="${val(v)}" aria-describedby="${id}-hint"${this._inv(s, f)}>
<div class="hint" id="${id}-hint">${hint}</div>`;
    return `<h3 id="e-h">${e(T("hh.income.edit_title", "Einkommen von $n", "Income of $n", { n: s.person }))}</h3>
${field("e-deposit", "deposit", T("hh.income.deposit", "Eingang", "Deposit"), T("hh.income.deposit_hint", "Was monatlich netto aufs Konto kommt.", "What lands on the account each month, net."), d.deposit)}
${field("e-ins", "insurance", T("hh.income.insurance", "Privat-KV", "Private insurance"), T("hh.income.insurance_hint", "Pflichtbeitrag zur privaten Krankenversicherung, wird abgezogen.", "Mandatory private health insurance, deducted."), d.insurance)}
${field("e-tax", "tax", T("hh.income.tax", "Steuerausgleich", "Tax adjustment"), T("hh.income.tax_hint", "Ausgleich der Steuerklassen, plus oder minus.", "Tax-class settlement, plus or minus."), d.tax)}
<div class="err" role="alert">${e(s.error)}</div>
<div class="acts"><button type="button" class="btn ghost" data-act="cancel">${T("hh.edit.cancel", "Abbrechen", "Cancel")}</button>
<button type="button" class="btn" data-act="save"${s.saving ? " disabled" : ""}>${s.saving ? T("hh.edit.saving", "Speichert …", "Saving …") : T("hh.edit.save", "Speichern", "Save")}</button></div>`;
  }

  /** Body for POST budget_plan/position, or an error text. Plan sign: expense positive. */
  _positionBody(s) {
    const d = s.d;
    const name = String(d.name || "").trim();
    if (!name) return { error: T("hh.edit.need_name", "Bitte einen Namen eingeben.", "Please enter a name.") };
    if (d.valid_from && d.valid_until && d.valid_from > d.valid_until) {
      return { error: T("hh.edit.bad_range", "„Gültig ab“ liegt nach „Gültig bis“.", "“Valid from” lies after “valid until”.") };
    }
    const body = {
      name, owner: d.owner, kind: d.kind, category: d.category,
      valid_from: d.valid_from || null, valid_until: d.valid_until || null,
      suspended: !!d.suspended, note: String(d.note || "").trim(),
    };
    if (s.id) body.id = s.id;
    if (d.kind === "buffer") {
      body.buffer_units = num(d.buffer_units);
      body.buffer_unit_price = num(d.buffer_unit_price);
      if (body.buffer_units === null || body.buffer_unit_price === null) {
        return { error: T("hh.edit.need_buffer", "Bitte Menge und Preis pro Einheit angeben.", "Please enter units and the price per unit.") };
      }
    } else {
      body.amount = num(d.amount);
      if (body.amount === null) {
        return { error: T("hh.edit.need_amount", "Bitte einen Betrag eingeben.", "Please enter an amount.") };
      }
    }
    return { body };
  }

  async _saveEdit() {
    const s = this._edit;
    if (!s || s.saving) return;
    this._readForm();
    // Only the fields of the current form count (a kind switch hides the others).
    const shown = s.type === "income" ? ["deposit", "insurance", "tax"]
      : s.d.kind === "buffer" ? ["buffer_units", "buffer_unit_price"] : ["amount"];
    if (shown.some((f) => s.bad.has(f))) {
      s.error = T("hh.edit.bad_number", "Bitte eine gültige Zahl eingeben.", "Please enter a valid number.");
      this._paintEdit();
      return;
    }
    let path;
    let body;
    if (s.type === "income") {
      path = "budget_plan/income";
      body = {
        person: s.person,
        deposit: num(s.d.deposit) ?? 0,
        insurance_mandatory: -Math.abs(num(s.d.insurance) ?? 0), // stored as a deduction
        tax_adjustment: num(s.d.tax) ?? 0,
      };
    } else {
      const r = this._positionBody(s);
      if (r.error) {
        s.error = r.error;
        this._paintEdit();
        return;
      }
      path = "budget_plan/position";
      body = r.body;
    }
    s.saving = true;
    s.error = "";
    this._paintEdit();
    try {
      const res = await this._hass.callApi("POST", `finance_dashboard/${path}`, body);
      const id = res && res.position ? res.position.id : null;
      await this._afterWrite(s.type === "income"
        ? T("hh.income.saved", "Einkommen gespeichert", "Income saved")
        : T("hh.edit.saved", "Position gespeichert", "Position saved"),
      s.type === "income" ? { k: "inc", v: s.person } : id ? { k: "pos", v: id } : s.back);
    } catch (err) {
      if (this._edit !== s) return;
      s.saving = false;
      s.error = this._errText(err);
      this._paintEdit();
    }
  }

  async _deletePosition() {
    const s = this._edit;
    if (!s || s.type !== "position" || !s.id || s.saving) return;
    s.saving = true;
    s.error = "";
    this._paintEdit();
    try {
      await this._hass.callApi("DELETE", `finance_dashboard/budget_plan/position?id=${encodeURIComponent(s.id)}`);
      await this._afterWrite(T("hh.edit.deleted", "Position gelöscht", "Position deleted"), { k: "add", v: s.d.owner });
    } catch (err) {
      if (this._edit !== s) return;
      s.saving = false;
      s.error = this._errText(err);
      this._paintEdit();
    }
  }

  _errText(err) {
    const code = err && err.body && err.body.error;
    if (code === "position_exists") return T("hh.edit.exists", "Für diese Person gibt es schon eine Position mit diesem Namen.", "This owner already has a position with that name.");
    if (code === "storage_read_only") return T("hh.edit.read_only", "Nicht gespeichert: Der gespeicherte Haushaltsplan konnte nicht gelesen werden und ist vor dem Überschreiben geschützt.", "Not saved: the stored budget plan could not be read and is protected from being overwritten.");
    const detail = code || (err && err.message) || "";
    const base = T("hh.edit.error", "Speichern fehlgeschlagen", "Saving failed");
    return detail ? `${base}: ${detail}` : base;
  }

  /** Close, re-read the plan, tell the panel (actuals depend on plan positions), toast. */
  async _afterWrite(message, back) {
    this._edit = null;
    const host = this.shadowRoot.getElementById("sheet");
    if (host) host.innerHTML = "";
    this.dispatchEvent(new CustomEvent("fd-toast", { bubbles: true, composed: true, detail: { message, type: "success" } }));
    this.dispatchEvent(new CustomEvent("fd-plan-changed", { bubbles: true, composed: true }));
    await this._load();
    if (back) this._focusBack(back);
  }

  _renderTransfer(escHtml) {
    const { eur } = window._fd;
    const tp = this._transfer;
    if (!tp || !tp.accounts || !tp.accounts.length) return "";
    const accounts = tp.accounts;
    const head = accounts
      .map((a) => `<th>${escHtml(a.label)}${a.role === "pass_through" ? `<span class="tag">${T("hh.transfer.pass", "Durchlauf", "Pass-through")}</span>` : ""}</th>`)
      .join("");
    const rows = (tp.rows || []).map((r) => {
      const cells = accounts.map((a) => {
        const v = r.amounts[a.id];
        if (v === undefined) return `<td class="muted">–</td>`;
        return `<td${v === 0 ? ' class="muted"' : ""}>${eur(v)}</td>`;
      }).join("");
      return `<tr class="${r.kind === "subtotal" ? "sub" : ""}"><td>${escHtml(T(`hh.transfer.row.${r.key}`, r.label, r.label))}</td>${cells}</tr>`;
    }).join("");

    const unplaced = tp.unplaced || [];
    const imbalances = Object.values(tp.imbalances || {});
    let badge;
    if (tp.balanced) {
      badge = `<span class="badge ok">${T("hh.transfer.balanced", "Durchlaufkonto geht auf 0 auf", "Pass-through account nets to 0")}</span>`;
    } else if (unplaced.length) {
      badge = `<span class="badge warn">${T("hh.transfer.unplaced", "Nicht zuordenbar", "Cannot be placed")}: ${unplaced.map((u) => eur(u.amount)).join(", ")}</span>`;
    } else {
      badge = `<span class="badge warn">${T("hh.transfer.off", "Plan geht nicht auf", "Plan does not balance")}: ${imbalances.map((v) => eur(v)).join(", ")}</span>`;
    }
    const unplacedNote = unplaced.length
      ? `<div class="empty">${unplaced.map((u) => {
        const text = u.detail || u.reason;
        return escHtml(T(`hh.transfer.reason.${u.reason}`, text, text, { person: u.person || "", position: u.position || "" }));
      }).join("<br>")}</div>` : "";
    // delta > 0: holds more than the split leaves them, so it goes on to the others.
    // Only in a plan that adds up: otherwise the deltas carry the missing amounts.
    const settle = Object.entries((tp.balanced && tp.settlements) || {})
      .filter(([, s]) => Math.abs(s.settlement_delta) > 0.5)
      .map(([person, s]) => {
        const amount = eur(Math.abs(s.settlement_delta));
        return `${escHtml(person)}: ${s.settlement_delta > 0
          ? T("hh.transfer.gives", "gibt noch $amount ab", "still passes on $amount", { amount })
          : T("hh.transfer.gets", "bekommt noch $amount", "still receives $amount", { amount })}`;
      })
      .join(" · ");

    return `<div class="card dcard"><div class="h"><span>${T("hh.transfer.title", "Monatliche Umbuchungen", "Monthly transfers")} <span class="dtag">${T("hh.desktop", "Nur am Desktop", "Desktop only")}</span></span>${badge}</div>
<div class="scroll"><table><thead><tr><th>${T("hh.transfer.step", "Schritt", "Step")}</th>${head}</tr></thead><tbody>${rows}</tbody></table></div>
${unplacedNote}${settle ? `<div class="empty">${settle}</div>` : ""}</div>`;
  }
}

window._fd.defineOnce("fd-budget-plan", FdBudgetPlan);
