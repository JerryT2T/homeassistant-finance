/**
 * fd-settings — household settings (admin only; renders nothing otherwise).
 *
 * Modes
 *   mode="page"            the body of the settings subpage: every section stacked, a section
 *                          nav (left column on desktop, scroll row on phones). `section` scrolls to it.
 *                          The shell draws the subpage header + back button.
 *   section="<id>" [embedded]   one section only (setup wizard embeds persons, accounts, goals,
 *                          points, ai). `embedded` hides the own Save bar; the wizard calls save().
 *   (neither)              legacy "Personen & Konten" card (persons + accounts) used by fd-overview.
 *
 * Sections: persons, accounts, payday, region, notifications, ai, points, goals, split, banks, advanced.
 *
 *   GET/PUT finance_dashboard/assignments
 *     {persons:[{name, display_name, ha_users:[id]}], ha_users:[...],
 *      accounts:[{key,name,institution,iban_last4,owner,account_type,earliest_booked}]}   PUT: {persons:[{name,display_name,ha_users}], accounts:[{key,owner}]}
 *   GET/PUT finance_dashboard/setup            payday, region, notifications
 *   GET/PUT finance_dashboard/setup/ai         provider, model, api key (write-only), monthly budget
 *   GET/PUT finance_dashboard/setup/ai/consents  per-purpose consent {consents:{p:{granted,mode,granted_at,used_at}}, purposes:{p:{mode,pros,risks}}}
 *                                              PUT {purpose, granted}; the setup shows only "categorize", Settings lists all
 *   GET/PUT finance_dashboard/setup/points     {entity_id}
 *   GET/POST finance_dashboard/setup/goals, DELETE setup/goals/{id}
 *   GET/PUT finance_dashboard/setup/split     {split_model, applies, persons, categories, category_overrides:{area:{person:pct}}, custom_ratios:{person:pct}}
 *
 * Properties: hass (required), data (optional pre-loaded /assignments payload),
 *   demo (boolean, set by the shell: the current demo state shown under Erweitert).
 * Events (bubbling, composed):
 *   fd-demo-toggle        "Demo starten / beenden": the shell's one toggle path
 *   fd-toast              {message, type}
 *   fd-assignments-saved  {payload}
 *   fd-settings-saved     {section}
 *   fd-navigate           {target:"setup"}  ("Einrichtung erneut starten")
 */

const DOMAIN = "finance_dashboard";
// Key of the "custom" split model's own shares among the per-area drafts (no life area has it).
const SPLIT_ALL = "*";
const ALL = ["persons", "accounts", "review", "payday", "region", "notifications", "ai", "history", "points", "goals", "split", "banks", "advanced"];
const POINTS_EVENT = "finance_dashboard_points_awarded";
const STATES = [
  ["DE-BW", "Baden-Württemberg"], ["DE-BY", "Bayern"], ["DE-BE", "Berlin"], ["DE-BB", "Brandenburg"],
  ["DE-HB", "Bremen"], ["DE-HH", "Hamburg"], ["DE-HE", "Hessen"], ["DE-MV", "Mecklenburg-Vorpommern"],
  ["DE-NI", "Niedersachsen"], ["DE-NW", "Nordrhein-Westfalen"], ["DE-RP", "Rheinland-Pfalz"], ["DE-SL", "Saarland"],
  ["DE-SN", "Sachsen"], ["DE-ST", "Sachsen-Anhalt"], ["DE-SH", "Schleswig-Holstein"], ["DE-TH", "Thüringen"],
];
const AI_LABELS = { ha: "Home Assistant", xai: "Grok (xAI)", anthropic: "Claude", openai: "ChatGPT" };

/** One line for a stored AI test outcome ({at, ok, category, error} or null). */
function aiTestText(t) {
  if (!t) return tr("settings.ai.test_none");
  const time = window._fd.fmtDate(t.at, true);
  if (t.ok) return tr("settings.ai.test_ok", { time, cat: window._fd.CAT_LABELS[t.category] || t.category });
  const why = tr("ai.err." + t.error);
  return tr("settings.ai.test_fail", { time, why: why === "ai.err." + t.error ? (t.error || "?") : why });
}
const GOAL_KINDS = ["target_by_date", "category_cap", "savings_rate", "reserve_topup"];
const NOTIF = ["large_debit", "double_charge", "missing_salary", "consent_expiring", "pot_shortfall", "price_increase", "projected_shortfall", "digest_enabled"];

const tr = (key, vars) => window._fd.tSync(key, vars);

// Person colours come from the one list (#154/#180), so a person has the same colour on every page.
const PERSON_COLORS = (window._fd && window._fd.MEMBER_COLORS) || ["var(--fd-person-a)", "var(--fd-person-b)"];

const CSS = `
:host { display: block; min-width: 0; }
.root { color: var(--fd-t1); font-size: var(--fd-fs-body); line-height: 1.4; min-width: 0; container: settings / inline-size; }
button { font: inherit; color: inherit; cursor: pointer; }
.card { box-sizing: border-box; margin: 0; padding: 14px; }
.card + .card { margin-top: 12px; }
h3 { margin: 0 0 2px; font-size: var(--fd-fs-title); font-weight: 500; }
h4 { margin: 18px 0 2px; font-size: var(--fd-fs-sub); font-weight: 500; }
.muted { color: var(--fd-t2); font-size: var(--fd-fs-cap); margin: 0 0 8px; overflow-wrap: anywhere; }
.row { display: flex; align-items: center; gap: 10px; min-height: var(--fd-touch); padding: 6px 0; flex-wrap: wrap; min-width: 0; }
.row + .row { border-top: 1px solid var(--fd-line); }
.row .who { flex: 1 1 140px; min-width: 0; display: flex; flex-direction: column; }
.row .who b { font-weight: 500; overflow-wrap: anywhere; }
.row .who span { color: var(--fd-t2); font-size: var(--fd-fs-cap); }
.row .who span.ok { color: var(--fd-ok); font-weight: 500; }
.row .who span.warn { color: var(--fd-over-tx); font-weight: 500; }
.chip { display: inline-flex; align-items: center; padding: 1px 9px; border-radius: var(--fd-r-pill); font-size: var(--fd-fs-cap); font-weight: 500; background: var(--fd-a50); color: var(--fd-a900); margin-left: 6px; }
.hit { flex: none; box-sizing: border-box; display: inline-flex; align-items: center; justify-content: center; width: 52px; min-width: 52px; min-height: var(--fd-touch); }
.sw { box-sizing: border-box; flex: none; position: relative; width: 52px; min-width: 52px; max-width: 52px; height: 32px; border-radius: 16px; border: 1px solid var(--fd-line); background: var(--fd-sunk); padding: 0; margin: 0; }
.sw::after { content: ""; position: absolute; top: 3px; left: 3px; width: 24px; height: 24px; border-radius: 50%; background: var(--fd-t3); transition: transform .15s, background .15s; }
.sw[aria-checked="true"] { background: var(--fd-a-fill); border-color: var(--fd-a-fill); }
.sw[aria-checked="true"]::after { transform: translateX(20px); background: var(--fd-on-accent); }
input[type=text], input[type=password], input[type=number] { box-sizing: border-box; flex: 1 1 160px; min-width: 0; width: 100%; min-height: var(--fd-touch); padding: 0 12px; border: 1px solid var(--fd-line); border-radius: 10px; background: var(--fd-page); color: var(--fd-t1); font: inherit; }
.f { display: flex; flex-direction: column; gap: 4px; margin: 8px 0; min-width: 0; }
.f > label, .lbl { color: var(--fd-t2); font-size: var(--fd-fs-cap); }
.chips { display: flex; flex-wrap: wrap; gap: 6px; margin: 8px 0 0; }
.chips .chip-btn { border-style: dashed; border-color: var(--fd-a300); color: var(--fd-a-tx); }
details { margin-top: 8px; }
summary { min-height: var(--fd-touch); display: flex; align-items: center; color: var(--fd-t2); cursor: pointer; }
.acc { padding: 8px 0; min-width: 0; }
.acc + .acc { border-top: 1px solid var(--fd-line); }
.acc .nm { overflow-wrap: anywhere; min-width: 0; }
.hhrow { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-top: 8px; padding-left: 4px; min-width: 0; }
.hhrow .who { min-width: 0; display: flex; flex-direction: column; overflow-wrap: anywhere; }
.hhrow .who span { color: var(--fd-t2); font-size: var(--fd-fs-cap); }
.cards { margin-top: 10px; padding-left: 4px; display: flex; flex-direction: column; gap: 8px; align-items: flex-start; min-width: 0; }
.cards .who { display: flex; flex-direction: column; overflow-wrap: anywhere; }
.cards .who span { color: var(--fd-t2); font-size: var(--fd-fs-cap); }
.cardrow { display: flex; gap: 8px; align-items: center; width: 100%; min-width: 0; }
.cardrow input { flex: 0 0 96px; width: 96px; min-width: 0; }
.cardrow select { flex: 1 1 0; min-width: 0; min-height: var(--fd-touch); padding: 0 8px; border: 1px solid var(--fd-line); border-radius: 10px; background: var(--fd-page); color: var(--fd-t1); font: inherit; }
.cardrow .cardx { flex: none; min-width: var(--fd-touch); }
.cardrow input:focus-visible, .cardrow select:focus-visible { outline: 2px solid var(--fd-a700); outline-offset: 2px; }
.pills { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; }
.pill .dflt { font-size: var(--fd-fs-cap); font-weight: 400; color: var(--fd-t2); }
.pill[aria-pressed="true"] .dflt { color: inherit; opacity: .85; }
.reask { margin: 8px 0; padding: 8px 12px; border-radius: 10px; border-left: 3px solid var(--fd-warn, var(--fd-a500)); background: var(--fd-sunk); font-size: var(--fd-fs-cap); display: flex; flex-direction: column; gap: 4px; }
.acc .nm b { font-weight: 500; }
.acc .nm span { display: block; color: var(--fd-t2); font-size: var(--fd-fs-cap); }
.seg { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; min-width: 0; }
.seg .chip-btn { flex: none; padding: 0 12px 0 6px; }
.seg .av { flex: none; width: 24px; height: 24px; border-radius: 50%; display: inline-flex; align-items: center; justify-content: center; background: color-mix(in srgb, var(--c, var(--fd-t3)) 75%, #000); color: var(--fd-on-person); font-size: var(--fd-fs-cap); font-weight: 600; }
.seg .lb { max-width: 16ch; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
/* The avatar already marks the owner; the fill marks the choice. */
.seg .chip-btn[aria-checked="true"]::before { content: none; }
.opts { display: flex; flex-wrap: wrap; gap: 6px; margin: 6px 0; }
.states { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 6px; margin: 8px 0; }
@container (min-width: 520px) { .states { grid-template-columns: repeat(3, minmax(0, 1fr)); } }
.states button { min-height: var(--fd-touch); padding: 4px 10px; border: 1px solid var(--fd-line); border-radius: 12px; background: transparent; text-align: left; overflow-wrap: anywhere; }
.states button[aria-checked="true"] { background: var(--fd-a50); border-color: var(--fd-a500); color: var(--fd-a900); box-shadow: inset 0 0 0 1px var(--fd-a500); }
.cons { padding: 6px 0 10px; border-top: 1px solid var(--fd-line); }
.cons ul.pc { margin: 2px 0 8px; padding-left: 18px; font-size: var(--fd-fs-cap); color: var(--fd-t2); }
.cons ul.pc li { margin: 2px 0; }
.bar { display: flex; flex-wrap: wrap; align-items: center; justify-content: flex-end; gap: 10px; margin-top: 16px; }
.bar .unsaved { color: var(--fd-t2); font-size: var(--fd-fs-cap); }
.err { margin-right: auto; color: var(--fd-danger-tx); font-size: var(--fd-fs-cap); min-width: 0; overflow-wrap: anywhere; }
.ok { color: var(--fd-ok); font-size: var(--fd-fs-cap); }
.note { padding: 12px; border-radius: 10px; background: var(--fd-sunk); color: var(--fd-t2); font-size: var(--fd-fs-cap); margin: 8px 0; overflow-wrap: anywhere; }
code { font-size: var(--fd-fs-cap); background: var(--fd-sunk); padding: 1px 5px; border-radius: 4px; overflow-wrap: anywhere; }
input[type=range] { width: 100%; min-height: var(--fd-touch); accent-color: var(--fd-a700); margin: 0; }
.rng { display: flex; align-items: center; gap: 12px; }
.rng output { flex: none; min-width: 3ch; text-align: right; font-weight: 500; }
.pick { max-height: 220px; overflow-y: auto; border: 1px solid var(--fd-line); border-radius: 10px; margin-top: 6px; }
.pick button { display: flex; flex-direction: column; align-items: flex-start; width: 100%; min-height: var(--fd-touch); padding: 4px 12px; border: 0; background: transparent; text-align: left; overflow-wrap: anywhere; }
.pick button + button { border-top: 1px solid var(--fd-line); }
.pick button span { color: var(--fd-t2); font-size: var(--fd-fs-cap); }
.goal { display: flex; align-items: center; gap: 10px; padding: 8px 0; min-width: 0; }
.goal + .goal { border-top: 1px solid var(--fd-line); }
.goal .who { flex: 1 1 auto; min-width: 0; display: flex; flex-direction: column; }
.goal .who b { font-weight: 500; overflow-wrap: anywhere; }
.goal .who span { color: var(--fd-t2); font-size: var(--fd-fs-cap); overflow-wrap: anywhere; }
.nav { display: flex; gap: 6px; overflow-x: auto; scroll-snap-type: x proximity; scroll-padding-inline: 0 16px; scrollbar-width: none; padding: 2px 16px 10px 0; margin: 0; list-style: none; min-width: 0; }
.nav::-webkit-scrollbar { display: none; }
.nav li { flex: none; scroll-snap-align: start; }
.nav button { min-height: var(--fd-touch); padding: 0 14px; border: 1px solid var(--fd-line); border-radius: var(--fd-r-pill); background: var(--fd-card); font-weight: 500; white-space: nowrap; }
.nav button[aria-current="true"] { background: var(--fd-a50); border-color: var(--fd-a500); color: var(--fd-a900); }
.page { display: block; min-width: 0; }
@container settings (min-width: 760px) {
  .page { display: grid; grid-template-columns: 210px minmax(0, 1fr); gap: 16px; align-items: start; }
  .nav { position: sticky; top: 8px; flex-direction: column; overflow: visible; padding: 0; }
  .nav button { width: 100%; text-align: left; border-radius: 12px; }
  .nav button:not([aria-current="true"]) { border-color: transparent; background: transparent; }
}
button:focus-visible, input:focus-visible, summary:focus-visible, a:focus-visible { outline: 2px solid var(--fd-a500); outline-offset: 2px; }
[hidden] { display: none !important; }
.flds { flex: 1 1 100%; display: grid; grid-template-columns: minmax(0, 1fr); gap: 0 10px; min-width: 0; }
.f > label { display: flex; flex-direction: column; gap: 4px; }
.f input[type=text], .f input[type=password], .f input[type=number], .flds input { flex: none; }
@container (min-width: 520px) { .flds { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
@container (min-width: 760px) {
  .acc { display: flex; align-items: center; justify-content: space-between; gap: 16px; }
  .acc .seg { margin-top: 0; justify-content: flex-end; }
}
`;

class FdSettings extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._hass = null;
    this._data = null;
    this._draft = null;
    this._error = "";
    this._saving = false;
    this._loadFailed = false;
    this._wired = false;
    this._d = {};      // server payloads: setup, ai, points, goals
    this._dr = { payday: {}, region: {}, notif: {}, ai: {}, points: { q: "" }, goal: null };
    this._msg = {};    // per section error text
    this._pending = {};  // key -> GET in flight, shared by every section that needs it
    this._stale = new Set(); // keys to read again although their payload is still shown
    this._base = {};   // save action -> draft snapshot as last loaded/saved (dirty state)
    this._demo = false; // the shell's demo state (Erweitert shows it)
  }

  get demo() { return this._demo; }
  set demo(v) {
    v = !!v;
    if (v === this._demo) return;
    this._demo = v;
    if (this._secBox("advanced")) this._renderSec("advanced");
  }

  get hass() { return this._hass; }
  set hass(h) {
    const first = !this._hass;
    this._hass = h;
    if (first && !this._needsAssign) this._render();
    else if (first && !this._data) this.load();
    else if (first) this._render();
  }

  static get observedAttributes() { return ["section", "embedded", "mode"]; }
  attributeChangedCallback(name) {
    if (!this._hass || (this._needsAssign && !this._draft)) return;
    if (name === "section" && this._isPage) this._scrollTo(this._section);
    else this._render();
  }
  get _needsAssign() { return this._sections.some((s) => s === "persons" || s === "accounts"); }
  get _section() { return this.getAttribute("section") || ""; }
  get _isPage() { return this.getAttribute("mode") === "page"; }
  get _embedded() { return this.hasAttribute("embedded"); }
  /** Section ids rendered in this mode. */
  get _sections() {
    if (this._isPage) return ALL;
    return this._section ? [this._section] : ["persons", "accounts"];
  }

  /** Save what this section holds; resolves true on success (used by the setup wizard). */
  async save() {
    switch (this._section) {
      case "ai": return this._saveAi();
      case "points": return this._savePoints();
      case "goals": return true;
      default: return this._save();
    }
  }

  get data() { return this._data; }
  set data(d) {
    this._data = d || null;
    this._draft = d ? this._makeDraft(d) : null;
    if (this._draft) this._base.assign = this._snap("assign");
    this._render();
  }

  get _isAdmin() {
    return !!(this._hass && this._hass.user && this._hass.user.is_admin);
  }

  async load() {
    if (!this._hass || !this._isAdmin) return this._render();
    await window._fd.t("settings.title");
    try {
      this.data = await this._hass.callApi("GET", `${DOMAIN}/assignments`);
      this._loadFailed = false;
    } catch (e) {
      console.warn("fd-settings: load failed:", e);
      this._loadFailed = true;
      this._render();
    }
  }

  /**
   * Re-read everything (the panel calls this after the setup wizard closes):
   * drops the cached section payloads and drafts, so a later save cannot send
   * a stale persons/accounts list back over what the wizard just changed.
   */
  async reload() {
    this._pending = {};
    this._stale = new Set();
    this._d = {};
    this._msg = {};
    this._dr = { payday: {}, region: {}, notif: {}, ai: {}, points: { q: "" }, goal: null, split: {} };
    this._base = {};
    return this.load();
  }

  /** Lazy per-section data (everything except persons/accounts). */
  async _ensure(sec) {
    const need = {
      payday: [["setup", "setup"]], region: [["setup", "setup"]], notifications: [["setup", "setup"]],
      goals: [["setup", "setup"], ["goals", "setup/goals"]],
      accounts: [["hhcat", "ownership/household-categories"]],
      review: [["review", "review"]],
      ai: [["ai", "setup/ai"], ["consents", "setup/ai/consents"]], points: [["points", "setup/points"]],
      split: [["split", "setup/split"]],
    }[sec] || [];
    let failed = false;
    for (const [key, path] of need) {
      if (!this._pending[key]) {
        if (this._d[key] !== undefined && !this._stale.has(key)) continue;
        this._pending[key] = this._fetch(key, path);
      }
      try {
        await this._pending[key];
      } catch (e) {
        console.warn(`fd-settings: ${path} failed:`, e);
        this._msg[sec] = tr("settings.load_error");
        failed = true;
      }
    }
    // a later fetch that came through retires the error an earlier one left
    if (!failed && this._msg[sec] === tr("settings.load_error")) this._msg[sec] = "";
    this._renderSec(sec);
  }

  /** One GET per payload; an answer that arrives after reload() dropped the payloads is ignored. */
  _fetch(key, path) {
    const d = this._d, pending = this._pending;
    return this._hass.callApi("GET", `${DOMAIN}/${path}`)
      .then((res) => {
        if (this._d !== d) return;
        this._stale.delete(key);
        d[key] = key === "goals" ? (res.goals || []) : res;
        this._initDraft(key);
      })
      .finally(() => { delete pending[key]; });
  }

  /**
   * Fill a payload's drafts and their baselines. Payday, region and notifications
   * share one payload: an unsaved edit in one of them outlives another one's
   * answer. `saved` is the draft that was just saved and takes the server's values.
   */
  _initDraft(key, saved = "") {
    const v = this._d[key];
    const edits = [];
    if (key === "setup") {
      for (const a of ["payday", "region", "notif"]) {
        if (a === saved || !this._base[a]) continue;
        const old = JSON.parse(this._base[a]);
        for (const [k, val] of Object.entries(this._dr[a])) if (val !== old[k]) edits.push([a, k, val]);
      }
      const paydays = {};
      for (const p of v.persons || []) {
        const day = p.payday && typeof p.payday === "object" ? p.payday.day : p.payday;
        paydays[p.name] = day ? String(day) : "";
      }
      this._dr.payday = paydays;
      this._dr.region = { state: (v.region || {}).state || "", postcode: (v.region || {}).postcode || "" };
      this._dr.notif = { ...(v.notifications || {}) };
    } else if (key === "ai") {
      this._dr.ai = {
        provider: v.provider || "ha", model: v.model || "", ha_agent: v.ha_agent || "",
        budget_cap: (v.budget || {}).cap ?? 100, api_key: "",
      };
    } else if (key === "hhcat") {
      this._dr.hhcat = new Set(v.categories || []);
    } else if (key === "points") {
      this._dr.points = { entity_id: v.entity_id || "", q: "" };
    } else if (key === "split") {
      this._dr.split = Object.fromEntries(Object.entries(v.category_overrides || {}).map(([cat, shares]) =>
        [cat, Object.fromEntries(Object.entries(shares || {}).map(([p, pct]) => [p, String(pct)]))]));
      if (v.split_model === "custom" && (v.persons || []).length > 1) {
        const stored = v.custom_ratios || {};
        // without a share for everybody the model splits equally: show that
        if (v.persons.every((p) => p in stored)) this._dr.split[SPLIT_ALL] = Object.fromEntries(v.persons.map((p) => [p, String(stored[p])]));
        else this._splitAdd(SPLIT_ALL);
      }
    }
    const actions = { setup: ["payday", "region", "notif"], ai: ["ai"], hhcat: ["hhcat"], points: ["points"], split: ["split"] }[key] || [];
    for (const a of actions) this._base[a] = this._snap(a);
    // A person can be gone by now; the other drafts have fixed fields.
    for (const [a, k, val] of edits) if (a !== "payday" || k in this._dr.payday) this._dr[a][k] = val;
  }

  /** True while a section differs from what was loaded or saved: leaving would drop that draft. */
  hasUnsaved() {
    return Object.keys(this._base || {}).some((a) => !(a === "assign" && this._saving) && this._snap(a) !== this._base[a]);
  }

  /** The draft one Save button sends, as a comparable string. */
  _snap(action) {
    switch (action) {
      case "assign": return JSON.stringify(this._draft);
      case "hhcat": return JSON.stringify([...(this._dr.hhcat || [])].sort());
      case "points": return JSON.stringify(this._dr.points.entity_id || "");
      default: return JSON.stringify(this._dr[action] || {});
    }
  }

  /**
   * Save stays disabled until its section differs from what was loaded or
   * last saved, and a small "Nicht gespeichert" hint shows while it does.
   * Undoing a change disables it again.
   */
  _syncDirty() {
    for (const b of this.shadowRoot.querySelectorAll("button[data-save]")) {
      const action = b.dataset.save;
      if (!(action in this._base) || (action === "assign" && this._saving)) continue;
      const dirty = this._snap(action) !== this._base[action];
      b.disabled = !dirty;
      const hint = b.parentElement && b.parentElement.querySelector(".unsaved");
      if (hint) hint.hidden = !dirty;
    }
  }

  _makeDraft(d) {
    return {
      persons: (d.persons || []).map((p) => ({
        name: p.name, ha_users: [...(p.ha_users || [])],
        display_name: p.display_name && p.display_name !== p.name ? p.display_name : "",
      })),
      owners: Object.fromEntries((d.accounts || []).map((a) => [a.key, a.owner || ""])),
      households: Object.fromEntries((d.accounts || []).map((a) => [a.key, !!a.household && !!a.owner && a.owner !== "shared"])),
      cards: Object.fromEntries((d.accounts || []).map((a) => [a.key, Object.entries(a.card_owners || {}).map(([suffix, person]) => ({ suffix, person }))])),
    };
  }

  _dn(p) { return (p.display_name || "").trim() || p.name; }
  _personOf(userId) { return this._draft.persons.find((p) => p.ha_users.includes(userId)); }

  _toggleUser(u) {
    const p = this._personOf(u.id);
    if (p) {
      p.ha_users = p.ha_users.filter((x) => x !== u.id);
      if (!p.ha_users.length) this._removePerson(p);
    } else {
      this._draft.persons.push({ name: u.name, ha_users: [u.id], display_name: "" });
    }
  }

  _removePerson(p) {
    this._draft.persons = this._draft.persons.filter((x) => x !== p);
    for (const k of Object.keys(this._draft.owners)) {
      if (this._draft.owners[k] === p.name) this._draft.owners[k] = "";
    }
    // a card row naming the removed person would fail the save (unknown_card_person)
    for (const k of Object.keys(this._draft.cards || {})) {
      this._draft.cards[k] = this._draft.cards[k].filter((c) => c.person !== p.name);
    }
  }

  _color(name) {
    const i = this._draft.persons.findIndex((p) => p.name === name);
    return PERSON_COLORS[(i < 0 ? 0 : i) % PERSON_COLORS.length];
  }

  /** Persons for owner pickers: draft first, else whatever the server sent. */
  _personList() {
    if (this._draft) return this._draft.persons.filter((p) => p.name.trim());
    return ((this._d.setup || {}).persons || []);
  }

  // ---- shell ------------------------------------------------------------
  _render() {
    const sh = this.shadowRoot;
    if (!this._isAdmin) { sh.innerHTML = ""; return; }
    const { escHtml } = window._fd;
    const head = `<style>${window._fd.SHARED_CSS}${CSS}</style>`;
    if (this._needsAssign && !this._draft) {
      sh.innerHTML = `${head}<div class="root"><div class="card">
        <h3>${escHtml(tr("settings.title"))}</h3>
        ${this._loadFailed ? `<p class="muted">${escHtml(tr("settings.load_error"))}</p>` : ""}</div></div>`;
      return;
    }
    const secs = this._sections;
    const legacy = !this._isPage && !this._section;
    const card = (s) => `<section class="${this._embedded ? "" : "card"}" id="sec-${s}" data-sec="${s}"></section>`;
    let body;
    if (this._isPage) {
      const nav = `<ul class="nav" role="list" aria-label="${escHtml(tr("settings.nav"))}">${ALL.map((s) =>
        `<li><button type="button" data-nav="${s}">${escHtml(tr("settings.sec." + s))}</button></li>`).join("")}</ul>`;
      body = `<div class="page">${nav}<div class="secs">${secs.map(card).join("")}</div></div>`;
    } else if (legacy) {
      body = `<div class="card"><h3>${escHtml(tr("settings.title"))}</h3><p class="muted">${escHtml(tr("settings.intro"))}</p>
        <div data-sec="persons"></div><div data-sec="accounts"></div></div>`;
    } else {
      body = secs.map(card).join("");
    }
    sh.innerHTML = `${head}<div class="root">${body}</div>`;
    if (!this._wired) { this._wired = true; this._wire(); }
    for (const s of secs) {
      this._renderSec(s);
      this._ensure(s);
    }
    if (this._isPage) this._markNav(this._section || "persons");
    if (this._isPage && this._section && this._section !== "persons") requestAnimationFrame(() => this._scrollTo(this._section));
  }

  _scrollTo(sec) {
    const el = this.shadowRoot.getElementById(`sec-${sec}`);
    if (!el) return;
    this._markNav(sec);
    el.scrollIntoView({ block: "start", behavior: "smooth" });
    el.querySelector("h3")?.focus?.();
  }

  _markNav(sec) {
    this.shadowRoot.querySelectorAll("[data-nav]").forEach((b) => {
      if (b.dataset.nav === sec) b.setAttribute("aria-current", "true"); else b.removeAttribute("aria-current");
    });
  }

  _secBox(sec) { return this.shadowRoot.querySelector(`[data-sec="${sec}"]`); }

  _renderSec(sec) {
    const box = this._secBox(sec);
    if (!box || (this._needsAssign && !this._draft)) return;
    const { escHtml } = window._fd;
    const legacy = !this._isPage && !this._section;
    const showTitle = this._isPage && !this._embedded;
    const title = showTitle ? `<h3 tabindex="-1">${escHtml(tr("settings.sec." + sec))}</h3>` : "";
    const fn = this[`_s_${sec}`];
    const inner = fn ? fn.call(this, legacy) : "";
    const err = this._msg[sec] ? `<p class="err" role="alert">${escHtml(this._msg[sec])}</p>` : "";
    box.innerHTML = `${title}${inner}${err}`;
    if (sec === "history") this._mountHistory(box);
    this._syncDirty();
  }

  _bar(action, label) {
    const { escHtml } = window._fd;
    if (this._embedded) return `<div class="bar" role="presentation"></div>`;
    return `<div class="bar"><span class="unsaved" role="status" hidden>${escHtml(tr("settings.unsaved"))}</span><button type="button" class="btn" data-save="${action}">${escHtml(label || tr("settings.save"))}</button></div>`;
  }

  _sw(id, on, label) {
    const { escHtml } = window._fd;
    return `<div class="row"><div class="who"><b>${escHtml(label)}</b></div><span class="hit"><button type="button" class="sw" role="switch" aria-checked="${on}" data-t="${id}" aria-label="${escHtml(label)}"></button></span></div>`;
  }

  // ---- sections ---------------------------------------------------------
  _s_persons(legacy) {
    const { escHtml } = window._fd;
    const d = this._data;
    const users = d.ha_users || [];
    const main = users.filter((u) => u.suggested || this._personOf(u.id));
    const more = users.filter((u) => !main.includes(u));
    const free = this._draft.persons.filter((p) => !p.ha_users.length);
    return `${legacy ? `<h4>1 · ${escHtml(tr("settings.step1"))}</h4>` : ""}
  <p class="muted">${escHtml(tr("settings.step1_hint"))}</p>
  <div>${main.map((u) => this._userRow(u)).join("")}</div>
  ${more.length ? `<details><summary>${escHtml(tr("settings.more_users", { n: more.length }))}</summary>${more.map((u) => this._userRow(u)).join("")}</details>` : ""}
  ${free.length ? `<h4>${escHtml(tr("settings.persons_free"))}</h4>${free.map((p) => this._freeRow(p)).join("")}` : ""}
  <div class="chips"><button type="button" class="chip-btn" id="addp">+ ${escHtml(tr("settings.add_person"))}</button></div>
  <p class="err" id="err-persons" role="alert">${escHtml(this._error)}</p>
  ${legacy ? "" : this._bar("assign")}`;
  }

  /** One field per person: the display name (shown everywhere). `name` stays the internal key. */
  _nick(p, attr) {
    const { escHtml } = window._fd;
    return `<div class="f"><label>${escHtml(tr("settings.nickname"))}<input type="text" ${attr} value="${escHtml(p.isNew ? p.name : (p.display_name || p.name))}" maxlength="40"></label></div>`;
  }

  _userRow(u) {
    const { escHtml } = window._fd;
    const p = this._personOf(u.id);
    const on = !!p;
    const rkey = `settings.reason.${u.reason || "active_user"}`;
    const reason = tr(rkey) === rkey ? "" : tr(rkey);
    return `<div class="row" data-user="${escHtml(u.id)}">
  <div class="who"><b>${escHtml(u.name)}${u.is_admin ? `<span class="chip">${escHtml(tr("settings.admin"))}</span>` : ""}</b>
    <span>${escHtml(u.suggested ? tr("settings.suggested") + " · " : "")}${escHtml(reason)}</span></div>
  <span class="hit"><button type="button" class="sw" role="switch" aria-checked="${on}" data-sw="${escHtml(u.id)}"
    aria-label="${escHtml(tr("settings.user_toggle") + ": " + u.name)}"></button></span>
  ${on ? `<div class="flds">${this._nick(p, `data-nick-user="${escHtml(u.id)}"`)}</div>` : ""}
</div>`;
  }

  _freeRow(p) {
    const { escHtml } = window._fd;
    const i = this._draft.persons.indexOf(p);
    return `<div class="row">
  <div class="flds">${this._nick(p, p.isNew ? `data-free="${i}"` : `data-nick-free="${i}"`)}</div>
  <button type="button" class="btn ghost sm" data-rm="${i}">${escHtml(tr("settings.person_remove"))}</button>
</div>`;
  }

  _s_accounts(legacy) {
    const { escHtml } = window._fd;
    const head = `${legacy ? `<h4>2 · ${escHtml(tr("settings.step2"))}</h4>` : ""}<p class="muted">${escHtml(tr("settings.step2_hint"))}</p>`;
    const accounts = this._data.accounts || [];
    if (!accounts.length) return `${head}<p class="muted">${escHtml(tr("settings.no_accounts"))}</p>
      <a class="btn" href="/config/integrations/integration/${DOMAIN}">${escHtml(tr("settings.connect_bank"))}</a>`;
    const persons = this._draft.persons;
    // Suggested users that are not persons yet are offered right here.
    const candidates = (this._data.ha_users || []).filter((u) => u.suggested && !this._personOf(u.id));
    const note = persons.length || candidates.length ? "" : `<p class="muted">${escHtml(tr("settings.no_persons"))}</p>`;
    const rows = accounts.map((a) => {
      const cur = this._draft.owners[a.key] || "";
      const opt = (val, label, color, full) =>
        `<button type="button" class="chip-btn" role="radio" aria-checked="${cur === val}" data-acc="${escHtml(a.key)}" data-owner="${escHtml(val)}" style="--c:${color}" aria-label="${escHtml(full || label)}"><span class="av" aria-hidden="true">${escHtml((label || "?").trim().charAt(0).toUpperCase())}</span><span class="lb">${escHtml(label)}</span></button>`;
      const opts = persons.map((p) => opt(p.name, this._dn(p), this._color(p.name), p.name))
        .concat(candidates.map((u, i) => opt(`user:${u.id}`, u.name, PERSON_COLORS[(persons.length + i) % PERSON_COLORS.length])))
        .concat([opt("shared", tr("settings.owner_shared"), "var(--fd-household)"), opt("", tr("settings.owner_none"), "var(--fd-t3)")]);
      const kind = a.account_type && tr(`settings.acc.type.${a.account_type}`) !== `settings.acc.type.${a.account_type}` ? tr(`settings.acc.type.${a.account_type}`) : "";
      const since = this._sinceText(a.earliest_booked);
      const meta = [a.institution || "", kind, since].filter(Boolean).join(" · ");
      const isPerson = cur && cur !== "shared";
      const hhOn = isPerson && !!this._draft.households[a.key];
      const hh = isPerson ? `<div class="hhrow"><div class="who"><b>${escHtml(tr("settings.owner_household_too"))}</b>${hhOn ? `<span>${escHtml(tr("settings.owner_household_hint"))}</span>` : ""}</div><span class="hit"><button type="button" class="sw" role="switch" aria-checked="${hhOn}" data-hh="${escHtml(a.key)}" aria-label="${escHtml(tr("settings.owner_household_too") + ": " + a.name)}"></button></span></div>` : "";
      return `<div class="acc"><div class="nm"><b>${escHtml(a.name)}</b><span>${escHtml(meta)}${a.iban_last4 ? ` · ••${escHtml(a.iban_last4)}` : ""}</span></div>
  <div class="seg" role="radiogroup" aria-label="${escHtml(a.name)}">${opts.join("")}</div>${hh}${cur === "shared" ? this._cardsHtml(a) : ""}</div>`;
    }).join("");
    return `${head}<p class="muted">${escHtml(tr("settings.owner_rule"))}</p>${note}${rows}${this._bar("assign")}${this._hhcatHtml()}`;
  }

  /** Card-suffix -> person mapping of a household-only account (read locally, never sent anywhere). */
  _cardsHtml(a) {
    const { escHtml } = window._fd;
    const rows = (this._draft.cards[a.key] || []).map((c, i) => {
      const opts = ['<option value=""></option>'].concat(this._draft.persons.filter((p) => p.name).map((p) =>
        `<option value="${escHtml(p.name)}"${p.name === c.person ? " selected" : ""}>${escHtml(this._dn(p))}</option>`)).join("");
      return `<div class="cardrow"><input type="text" inputmode="numeric" maxlength="4" pattern="[0-9]{4}" autocomplete="off" value="${escHtml(c.suffix)}" data-cs="${escHtml(a.key)}:${i}" aria-label="${escHtml(tr("settings.cards.suffix"))}" placeholder="1234">
<select data-cp="${escHtml(a.key)}:${i}" aria-label="${escHtml(tr("settings.cards.person"))}">${opts}</select>
<button type="button" class="btn ghost sm cardx" data-cx="${escHtml(a.key)}:${i}" aria-label="${escHtml(tr("settings.cards.remove"))}">×</button></div>`;
    }).join("");
    return `<div class="cards"><div class="who"><b>${escHtml(tr("settings.cards.title"))}</b><span>${escHtml(tr("settings.cards.hint"))}</span></div>${rows}
<button type="button" class="btn ghost sm" data-ca="${escHtml(a.key)}">${escHtml(tr("settings.cards.add"))}</button></div>`;
  }

  /** Editor for the categories that count as household on person + household accounts. */
  _hhcatHtml() {
    const { escHtml, catLabel } = window._fd;
    const v = this._d.hhcat;
    if (this._embedded || !v || !Object.values(this._draft.households).some(Boolean)) return "";
    const sel = this._dr.hhcat || new Set();
    const defaults = new Set(v.defaults || []);
    const chips = (v.available || []).map((c) => { const id = typeof c === "string" ? c : c.id; return `<button type="button" class="chip-btn pill" aria-pressed="${sel.has(id)}" data-hhc="${escHtml(id)}">${escHtml(catLabel(id))}${defaults.has(id) ? `<span class="dflt">${escHtml(tr("settings.hhcat.default"))}</span>` : ""}</button>`; }).join("");
    return `<h4 style="margin:18px 0 4px">${escHtml(tr("settings.hhcat.title"))}</h4><p class="muted">${escHtml(tr("settings.hhcat.hint"))}</p>
      <div class="pills" role="group" aria-label="${escHtml(tr("settings.hhcat.title"))}">${chips}</div>
      <div class="bar" style="gap:8px"><span class="unsaved" role="status" hidden>${escHtml(tr("settings.unsaved"))}</span><button type="button" class="btn ghost" data-hhreset="1">${escHtml(tr("settings.hhcat.reset"))}</button><button type="button" class="btn" data-save="hhcat">${escHtml(tr("settings.save"))}</button></div>`;
  }

  async _saveHhcat(reset) {
    const v = this._d.hhcat;
    try {
      const res = await this._hass.callApi("PUT", `${DOMAIN}/ownership/household-categories`, { categories: reset ? null : [...this._dr.hhcat] });
      this._d.hhcat = res; this._initDraft("hhcat");
      this._renderSec("accounts");
      this._toast(tr("settings.hhcat.saved"), "success");
      this._toast(tr("settings.recalculated"), "success");
    } catch (e) { this._d.hhcat = v; this._fail(this._errText(e), "accounts"); }
  }

  /** "Daten ab Oktober 2025" from a YYYY-MM-DD date; empty without one. */
  _sinceText(iso) {
    const m = /^(\d{4})-(\d{2})/.exec(iso || "");
    if (!m) return "";
    const lang = (this._hass && this._hass.language) || navigator.language || "en";
    const month = new Date(Date.UTC(Number(m[1]), Number(m[2]) - 1, 1)).toLocaleDateString(lang, { month: "long", year: "numeric", timeZone: "UTC" });
    return tr("settings.acc.since", { month });
  }

  _loading(sec) {
    const { escHtml } = window._fd;
    return `<p class="muted">${escHtml(this._msg[sec] || "…")}</p>`;
  }

  _s_payday() {
    const { escHtml } = window._fd;
    const s = this._d.setup;
    if (!s) return this._loading("payday");
    const persons = s.persons || [];
    const rows = persons.map((p) => `<div class="row"><div class="who"><b>${escHtml(this._dn(p))}</b></div>
      <input type="number" min="1" max="31" step="1" inputmode="numeric" style="flex:0 0 96px" data-b="payday.${escHtml(p.name)}" value="${escHtml(this._dr.payday[p.name] ?? "")}" aria-label="${escHtml(tr("settings.payday_day") + ": " + this._dn(p))}"></div>`).join("");
    return `<p class="muted">${escHtml(tr("settings.payday_hint"))}</p>${rows}${this._bar("payday")}`;
  }

  _s_region() {
    const { escHtml } = window._fd;
    if (!this._d.setup) return this._loading("region");
    const r = this._dr.region;
    const chips = STATES.map(([code, name]) => `<button type="button" role="radio" aria-checked="${r.state === code}" data-state="${code}">${escHtml(name)}</button>`).join("");
    return `<p class="muted">${escHtml(tr("settings.region_hint"))}</p>
      <div class="states" role="radiogroup" aria-label="${escHtml(tr("settings.sec.region"))}">${chips}</div>
      <div class="f"><label for="pc">${escHtml(tr("settings.postcode"))}</label>
      <input type="text" id="pc" inputmode="numeric" maxlength="5" autocomplete="postal-code" data-b="region.postcode" value="${escHtml(r.postcode)}"></div>
      ${this._bar("region")}`;
  }

  _s_notifications() {
    const { escHtml } = window._fd;
    if (!this._d.setup) return this._loading("notifications");
    const n = this._dr.notif;
    const rows = n.enabled === false ? "" : NOTIF.map((k) => this._sw(`notif.${k}`, n[k] !== false, tr(`settings.notif.${k}`))).join("");
    return `<p class="muted">${escHtml(tr("settings.notif_hint"))}</p>${this._sw("notif.enabled", n.enabled !== false, tr("settings.notif.enabled"))}${rows}${this._bar("notif")}`;
  }

  /** History import lives in its own component; keep one instance so its state survives re-renders. */
  _s_history() { return `<div data-history-host></div>`; }

  _mountHistory(box) {
    if (!this._histEl) {
      this._histEl = document.createElement("fd-history-import");
      this._histEl.hass = this._hass;
    }
    box.querySelector("[data-history-host]")?.appendChild(this._histEl);
  }

  _s_ai() {
    const { escHtml } = window._fd;
    const v = this._d.ai;
    if (!v) return this._loading("ai");
    const a = this._dr.ai;
    const provs = (v.providers || []).map((p) => (typeof p === "string" ? { id: p } : p));
    const list = provs.length ? provs : Object.keys(AI_LABELS).map((id) => ({ id, needs_key: id !== "ha" }));
    const cur = list.find((p) => p.id === a.provider) || {};
    const label = (id) => (id === "ha" ? tr("settings.ai.ha") : AI_LABELS[id] || id);
    const opts = list.map((p) => `<button type="button" class="chip-btn" role="radio" aria-checked="${a.provider === p.id}" data-c="ai.provider=${escHtml(p.id)}">${escHtml(label(p.id))}</button>`).join("");
    const b = v.budget || {};
    const hard = b.hard_cap || 1000;
    let prov;
    if (a.provider === "ha") {
      prov = `<p class="muted">${escHtml(tr("settings.ai.ha_hint"))}</p>
        <div class="f"><label for="ai-agent">${escHtml(tr("settings.ai.ha_agent"))}</label>
        <input type="text" id="ai-agent" data-b="ai.ha_agent" value="${escHtml(a.ha_agent)}" placeholder="ai_task.…" autocomplete="off" autocapitalize="off" spellcheck="false"></div>`;
    } else {
      prov = `<div class="f"><label for="ai-model">${escHtml(tr("settings.ai.model"))}</label>
        <input type="text" id="ai-model" data-b="ai.model" value="${escHtml(a.model)}" placeholder="${escHtml(cur.default_model || v.effective_model || "")}" autocomplete="off" autocapitalize="off" spellcheck="false"></div>
        <div class="f"><label for="ai-key">${escHtml(tr("settings.ai.key"))}</label>
        <input type="password" id="ai-key" data-b="ai.api_key" value="" placeholder="${escHtml(tr("settings.ai.key_ph"))}" autocomplete="new-password" spellcheck="false"></div>
        <div class="row" style="border:0;padding:0"><div class="who"><span class="${v.has_key ? "ok" : ""}" role="status">${escHtml(v.has_key ? tr("settings.ai.key_saved") : tr("settings.ai.key_none"))}</span>
          <span>${escHtml(tr("settings.ai.key_hint"))}</span></div>
          ${v.has_key ? `<button type="button" class="btn ghost sm" data-ai-rmkey>${escHtml(tr("settings.ai.key_remove"))}</button>` : ""}</div>`;
    }
    return `<div class="note">${escHtml(tr("settings.ai.privacy"))}</div>
      ${this._consentsHtml()}
      <div class="lbl" style="margin-top:8px" id="ai-prov">${escHtml(tr("settings.ai.provider"))}</div>
      <div class="opts" role="radiogroup" aria-labelledby="ai-prov">${opts}</div>
      ${prov}
      <div class="f"><label for="ai-bud">${escHtml(tr("settings.ai.budget"))}</label>
        <input type="number" id="ai-bud" min="0" max="${hard}" step="1" inputmode="numeric" style="max-width:160px" data-b="ai.budget_cap" value="${escHtml(a.budget_cap)}">
        <span class="muted">${escHtml(tr("settings.ai.budget_hint", { cap: hard }))}</span>
        <span class="muted" role="status">${escHtml(tr("settings.ai.usage", { calls: b.calls ?? 0, cap: b.cap ?? a.budget_cap, left: b.remaining ?? 0 }))}</span></div>
      <div class="row" style="border:0;padding:0"><div class="who"><span class="${v.last_test ? (v.last_test.ok ? "ok" : "warn") : ""}" role="status">${escHtml(aiTestText(v.last_test))}</span>
        <span>${escHtml(tr("settings.ai.test_hint"))}</span></div>
        <button type="button" class="btn ghost sm" data-ai-test ${this._aiTesting ? "disabled aria-busy=\"true\"" : ""}>${escHtml(tr(this._aiTesting ? "settings.ai.test_busy" : "settings.ai.test"))}</button></div>
      ${this._bar("ai")}`;
  }

  /** Per-purpose consent: switch, mode, pros/risks, consent date and last use. Setup shows "categorize" only. */
  _consentsHtml() {
    const { escHtml, fmtDate } = window._fd;
    const c = this._d.consents;
    if (!c) return "";
    const purposes = c.purposes || {};
    let ids = Object.keys(purposes);
    if (!ids.length) ids = Object.keys(c.consents || {});
    if (this._embedded) ids = ids.filter((id) => id === "categorize");
    const line = (key, purpose) => {
      const k = String(key).includes(".") ? String(key) : `ai.purpose.${purpose}.${key}`;
      return `<li>${escHtml(tr(k))}</li>`;
    };
    const blocks = ids.map((id) => {
      const info = purposes[id] || {};
      const st = (c.consents || {})[id] || {};
      const on = !!st.granted;
      const mode = st.mode || info.mode;
      const tk = `ai.purpose.${id}.title`;
      const title = tr(tk) === tk ? id : tr(tk);
      const re = !!st.reconsent;
      const meta = [on && st.granted_at ? tr("settings.ai.consent_on", { date: fmtDate(st.granted_at, true) }) : tr("settings.ai.consent_off"),
        st.used_at ? tr("settings.ai.used", { date: fmtDate(st.used_at, true) }) : tr("settings.ai.used_never")].join(" · ");
      const pros = (info.pros || []).slice(0, 3), risks = (info.risks || []).slice(0, 3);
      return `<div class="cons"><div class="row" style="border:0"><div class="who"><b>${escHtml(title)}${mode ? `<span class="chip">${escHtml(tr("ai.mode." + mode))}</span>` : ""}</b><span>${escHtml(meta)}</span></div>
          <span class="hit"><button type="button" class="sw" role="switch" aria-checked="${on}" data-consent="${escHtml(id)}" aria-label="${escHtml(title)}"></button></span></div>
        ${re ? `<div class="reask" role="status"><span>${escHtml(tr("settings.ai.reconsent"))}</span><button type="button" class="btn sm" data-reconsent="${escHtml(id)}">${escHtml(tr("settings.ai.reconsent_btn"))}</button></div>` : ""}
        ${pros.length ? `<div class="lbl">${escHtml(tr("settings.ai.pros"))}</div><ul class="pc">${pros.map((k) => line(k, id)).join("")}</ul>` : ""}
        ${risks.length ? `<div class="lbl">${escHtml(tr("settings.ai.risks"))}</div><ul class="pc">${risks.map((k) => line(k, id)).join("")}</ul>` : ""}</div>`;
    }).join("");
    return this._embedded ? blocks : `<div class="lbl" style="margin-top:8px">${escHtml(tr("settings.ai.consent_title"))}</div>${blocks}`;
  }

  async _toggleConsent(purpose, again) {
    const cur = ((this._d.consents || {}).consents || {})[purpose] || {};
    const granted = again ? true : !cur.granted;
    try {
      const res = await this._put("setup/ai/consents", { purpose, granted });
      this._d.consents = res && res.consents ? res : await this._hass.callApi("GET", `${DOMAIN}/setup/ai/consents`);
      this._msg.ai = "";
      this._renderSec("ai");
      this._toast(tr(granted ? "settings.consent_granted" : "settings.consent_revoked"), "success");
    } catch (e) { this._fail(`${tr("settings.ai.consent_err")}${this._errText(e).replace(tr("settings.error"), "")}`, "ai"); }
  }

  async _testAi() {
    if (this._aiTesting) return;
    this._aiTesting = true;
    this._renderSec("ai");
    try {
      const r = await this._hass.callApi("POST", `${DOMAIN}/setup/ai/test`, {});
      this._d.ai = r.ai;
      const t = r.test || {};
      this._toast(aiTestText(t), t.ok ? "success" : "error");
    } catch (e) { this._fail(this._errText(e), "ai"); }
    this._aiTesting = false;
    this._renderSec("ai");
  }

  /** The counters and number helpers the search finds; repainted on its own while typing. */
  _pointsListHtml() {
    const { escHtml } = window._fd;
    const p = this._dr.points;
    const states = (this._hass && this._hass.states) || {};
    const q = (p.q || "").trim().toLowerCase();
    const matches = Object.keys(states).filter((id) => /^(counter|input_number)\./.test(id))
      .filter((id) => !q || id.toLowerCase().includes(q) || String((states[id].attributes || {}).friendly_name || "").toLowerCase().includes(q))
      .sort().slice(0, 8);
    return matches.length
      ? `<div class="pick" role="group" aria-label="${escHtml(tr("settings.points.entity"))}">${matches.map((id) =>
          `<button type="button" data-pt="${escHtml(id)}" aria-pressed="${p.entity_id === id}"><b>${escHtml((states[id].attributes || {}).friendly_name || id)}</b><span>${escHtml(id)}</span></button>`).join("")}</div>`
      : `<p class="muted">${escHtml(tr("settings.points.none"))}</p>`;
  }

  /** The search changed: only the hits are replaced, so the field keeps its caret and any composition. */
  _paintPointsList() {
    const box = this.shadowRoot.getElementById("pt-list");
    if (box) box.innerHTML = this._pointsListHtml();
  }

  _s_points() {
    const { escHtml } = window._fd;
    const v = this._d.points;
    if (!v) return this._loading("points");
    const p = this._dr.points;
    const ev = v.event || POINTS_EVENT;
    const every = v.every || 7;
    const intro = tr("settings.points.intro", { event: "\u0001", every }).replace("\u0001", `<code>${escHtml(ev)}</code>`);
    const states = (this._hass && this._hass.states) || {};
    const sel = p.entity_id
      ? `<div class="row"><div class="who"><b>${escHtml(((states[p.entity_id] || {}).attributes || {}).friendly_name || p.entity_id)}</b><span>${escHtml(p.entity_id)}</span></div>
          <button type="button" class="btn ghost sm" data-pt-clear>${escHtml(tr("settings.points.clear"))}</button></div>` : "";
    return `<p class="muted" style="font-size:var(--fd-fs-cap)">${intro}</p>
      <div class="f"><label for="pt-q">${escHtml(tr("settings.points.entity"))}</label>
      <p class="muted" style="margin:0">${escHtml(tr("settings.points.entity_hint"))}</p>${sel}
      <input type="text" id="pt-q" data-b="points.q" value="${escHtml(p.q || "")}" placeholder="${escHtml(tr("settings.points.search"))}" autocomplete="off" autocapitalize="off" spellcheck="false" aria-label="${escHtml(tr("settings.points.search"))}">
      <div id="pt-list">${this._pointsListHtml()}</div></div>
      ${v.answered_total != null ? `<p class="muted">${escHtml(tr("settings.points.answered", { n: v.answered_total }))}</p>` : ""}
      ${this._bar("points")}`;
  }

  _goalSummary(g) {
    const eur = (x) => window._fd.money(x, { dec: 0 });
    const cats = window._fd.CAT_LABELS || {};
    return tr(`settings.goals.sum.${g.kind}`, {
      amount: eur(g.target_amount ?? g.cap_amount ?? g.monthly_amount), date: g.target_date || "",
      category: cats[g.category] || g.category || "", rate: g.rate_percent ?? "", reserve: g.reserve_id || "",
    });
  }

  _s_goals() {
    const { escHtml } = window._fd;
    const goals = this._d.goals;
    if (!goals) return this._loading("goals");
    const persons = (this._d.setup || {}).persons || [];
    const ownerName = (o) => (o === "shared" ? tr("settings.owner_shared") : this._dn(persons.find((p) => p.name === o) || { name: o }));
    const list = goals.length
      ? goals.map((g) => `<div class="goal"><div class="who"><b>${escHtml(g.name)}</b><span>${escHtml(tr("settings.goals.kind." + g.kind))} · ${escHtml(this._goalSummary(g))} · ${escHtml(ownerName(g.owner))}</span></div>
          <button type="button" class="btn ghost sm" data-goal-rm="${escHtml(g.id)}" aria-label="${escHtml(tr("settings.goals.remove") + ": " + g.name)}">${escHtml(tr("settings.goals.remove"))}</button></div>`).join("")
      : `<p class="muted">${escHtml(tr("settings.goals.empty"))}</p>`;
    const g = this._dr.goal || (this._dr.goal = { kind: "target_by_date", name: "", owner: "shared" });
    const kinds = GOAL_KINDS.map((k) => `<button type="button" class="chip-btn" role="radio" aria-checked="${g.kind === k}" data-c="goal.kind=${k}">${escHtml(tr("settings.goals.kind." + k))}</button>`).join("");
    const owners = [["shared", tr("settings.owner_shared")]].concat(persons.map((p) => [p.name, this._dn(p)]))
      .map(([v, l]) => `<button type="button" class="chip-btn" role="radio" aria-checked="${g.owner === v}" data-c="goal.owner=${escHtml(v)}">${escHtml(l)}</button>`).join("");
    const num = (k, extra = "") => `<div class="f"><label for="g-${k}">${escHtml(tr("settings.goals." + k))}</label>
      <input type="number" id="g-${k}" min="0" step="any" inputmode="decimal" data-b="goal.${k}" value="${escHtml(g[k] ?? "")}" ${extra}></div>`;
    const txt = (k, ph = "") => `<div class="f"><label for="g-${k}">${escHtml(tr("settings.goals." + k))}</label>
      <input type="text" id="g-${k}" data-b="goal.${k}" value="${escHtml(g[k] ?? "")}" placeholder="${escHtml(ph)}" autocomplete="off"></div>`;
    const cats = window._fd.CAT_LABELS || {};
    const catField = Object.keys(cats).length
      ? `<div class="lbl" id="g-cat-l">${escHtml(tr("settings.goals.category"))}</div><div class="opts" role="radiogroup" aria-labelledby="g-cat-l">${Object.entries(cats).map(([k, l]) =>
          `<button type="button" class="chip-btn" role="radio" aria-checked="${g.category === k}" data-c="goal.category=${escHtml(k)}">${escHtml(l)}</button>`).join("")}</div>`
      : txt("category", "groceries");
    const fields = {
      target_by_date: num("target_amount") + txt("target_date", "2027-06-30"),
      category_cap: catField + num("cap_amount"),
      savings_rate: num("rate_percent", 'max="100"'),
      reserve_topup: txt("reserve_id") + num("monthly_amount"),
    }[g.kind];
    return `<p class="muted">${escHtml(tr("settings.goals.intro"))}</p>${list}
      <h4>${escHtml(tr("settings.goals.add"))}</h4>
      <div class="opts" role="radiogroup" aria-label="${escHtml(tr("settings.goals.add"))}">${kinds}</div>
      ${txt("name")}
      <div class="lbl" id="g-own-l">${escHtml(tr("settings.goals.owner"))}</div><div class="opts" role="radiogroup" aria-labelledby="g-own-l">${owners}</div>
      ${fields}
      <div class="bar"><button type="button" class="btn" data-goal-add>${escHtml(tr("settings.goals.add"))}</button></div>`;
  }

  /** Per life area: a share per person that replaces the split model for that area. */
  _s_split() {
    const { escHtml, catLabel } = window._fd;
    const v = this._d.split;
    if (!v) return this._loading("split");
    const intro = `<p class="muted">${escHtml(tr("settings.split.intro"))}</p>`;
    if (!v.applies) return `${intro}<p class="muted">${escHtml(tr("settings.split.pooled"))}</p>`;
    const persons = v.persons || [];
    if (persons.length < 2) return `${intro}<p class="muted">${escHtml(tr("settings.split.need_two"))}</p>`;
    const dr = this._dr.split || (this._dr.split = {});
    const dn = (n) => { const p = this._personList().find((x) => x.name === n); return p ? this._dn(p) : n; };
    const row = (cat) => {
      const fields = persons.map((p) => `<div class="f"><label>${escHtml(dn(p))}
        <input type="number" min="0" max="100" step="any" inputmode="decimal" data-sp="${escHtml(cat)}|${escHtml(p)}" value="${escHtml(dr[cat][p] ?? "")}"></label></div>`).join("");
      return `<div class="row"><div class="who"><b>${escHtml(this._splitLabel(cat))}</b><span data-spsum="${escHtml(cat)}">${escHtml(this._splitSumText(cat))}</span></div>
        <div class="flds">${fields}</div>
        ${cat === SPLIT_ALL ? "" : `<button type="button" class="btn ghost sm" data-sprm="${escHtml(cat)}" aria-label="${escHtml(tr("settings.split.remove") + ": " + catLabel(cat))}">${escHtml(tr("settings.split.remove"))}</button>`}</div>`;
    };
    const rows = Object.keys(dr).filter((cat) => cat !== SPLIT_ALL).map(row).join("");
    const custom = dr[SPLIT_ALL] ? `<p class="muted">${escHtml(tr("settings.split.custom_hint"))}</p>${row(SPLIT_ALL)}` : "";
    const free = (v.categories || []).filter((c) => !(c in dr));
    const add = free.length ? `<h4>${escHtml(tr("settings.split.add"))}</h4><div class="opts">${free.map((c) =>
      `<button type="button" class="chip-btn" data-spadd="${escHtml(c)}">+ ${escHtml(catLabel(c))}</button>`).join("")}</div>` : "";
    return `${custom}${intro}${rows || `<p class="muted">${escHtml(tr("settings.split.empty"))}</p>`}${add}${this._bar("split")}`;
  }

  _splitLabel(cat) {
    return cat === SPLIT_ALL ? tr("settings.split.custom") : window._fd.catLabel(cat);
  }

  _splitShares(cat) {
    const persons = (this._d.split || {}).persons || [];
    const row = (this._dr.split || {})[cat] || {};
    return persons.map((p) => [p, Number(String(row[p] ?? "").replace(",", "."))]);
  }

  _splitSumText(cat) {
    const sum = this._splitShares(cat).reduce((a, [, x]) => a + (Number.isFinite(x) ? x : 0), 0);
    return tr("settings.split.sum", { sum: Math.round(sum * 100) / 100 });
  }

  /** New area: an equal share each (the remainder cent goes to the first person). */
  _splitAdd(cat) {
    const persons = (this._d.split || {}).persons || [];
    const each = Math.floor(10000 / persons.length) / 100;
    const first = Math.round((100 - each * (persons.length - 1)) * 100) / 100;
    this._dr.split[cat] = Object.fromEntries(persons.map((p, i) => [p, String(i ? each : first)]));
  }

  async _saveSplit() {
    const overrides = {};
    const body = { category_overrides: overrides };
    for (const cat of Object.keys(this._dr.split || {})) {
      const shares = this._splitShares(cat);
      if (shares.some(([, x]) => !Number.isFinite(x) || x < 0 || x > 100)
        || Math.abs(shares.reduce((a, [, x]) => a + x, 0) - 100) > 0.01) {
        return this._fail(tr("settings.split.sum_err", { category: this._splitLabel(cat) }), "split"), false;
      }
      if (cat === SPLIT_ALL) body.custom_ratios = Object.fromEntries(shares);
      else overrides[cat] = Object.fromEntries(shares);
    }
    try {
      this._d.split = await this._put("setup/split", body);
      this._initDraft("split");
      this._renderSec("split"); this._done("split", this._d.split);
      this._toast(tr("settings.recalculated"), "success");
      return true;
    } catch (e) { this._fail(this._errText(e), "split"); return false; }
  }

  _s_review() {
    const { escHtml, fmtDate } = window._fd;
    const at = this._d.review && this._d.review.reviewed_at;
    const stand = at ? tr("settings.review.checked", { date: fmtDate(at, true) }) : tr("settings.review.never");
    return `<p class="muted" style="font-size:var(--fd-fs-cap)">${escHtml(tr("settings.review.hint"))}</p>
      <div class="row" style="border:0"><div class="who"><b>${escHtml(stand)}</b></div>
        <button type="button" class="btn" data-adv="review">${escHtml(tr(at ? "settings.review.again" : "settings.review.start"))}</button></div>`;
  }

  _s_banks() {
    const { escHtml } = window._fd;
    return `<p class="muted" style="font-size:var(--fd-fs-cap)">${escHtml(tr("settings.banks.body"))}</p>
      <a class="btn ghost" href="/config/integrations/integration/${DOMAIN}">${escHtml(tr("settings.banks.open"))}</a>`;
  }

  _s_advanced() {
    const { escHtml } = window._fd;
    const on = this._demo;
    return `<div class="row" style="border:0"><div class="who"><b>${escHtml(tr("settings.adv.demo"))} · ${escHtml(tr(on ? "settings.adv.demo_on" : "settings.adv.demo_off"))}</b><span>${escHtml(tr("settings.adv.demo_hint"))}</span></div>
        <button type="button" class="btn ghost" data-adv="demo">${escHtml(tr(on ? "shell.demo.stop" : "home.demo"))}</button></div>
      <div class="row"><div class="who"><b>${escHtml(tr("settings.adv.setup"))}</b><span>${escHtml(tr("settings.adv.setup_hint"))}</span></div>
        <button type="button" class="btn ghost" data-adv="setup">${escHtml(tr("settings.adv.setup"))}</button></div>`;
  }

  // ---- events -----------------------------------------------------------
  _bindSet(path, value) {
    const dot = path.indexOf(".");
    const ns = path.slice(0, dot), k = path.slice(dot + 1);
    if (ns === "ai" && k === "provider") { this._dr.ai.provider = value; return; }
    this._dr[ns][k] = value;
  }

  _wire() {
    const sh = this.shadowRoot;
    sh.addEventListener("click", (ev) => {
      const t = ev.target.closest("button");
      if (!t) return;
      const d = t.dataset;
      if (d.nav) { this._scrollTo(d.nav); return; }
      if (d.sw) {
        const u = (this._data.ha_users || []).find((x) => x.id === d.sw);
        if (u) { this._toggleUser(u); this._renderSec("persons"); this._renderSec("accounts"); }
      } else if (t.id === "addp") {
        this._draft.persons.push({ name: "", ha_users: [], display_name: "", isNew: true });
        this._renderSec("persons");
        const inputs = sh.querySelectorAll("[data-free]");
        inputs[inputs.length - 1]?.focus();
      } else if (d.rm !== undefined) {
        this._removePerson(this._draft.persons[Number(d.rm)]);
        this._renderSec("persons"); this._renderSec("accounts");
      } else if (d.ca) {
        (this._draft.cards[d.ca] ||= []).push({ suffix: "", person: "" });
        this._renderSec("accounts");
        const ins = sh.querySelectorAll(`[data-cs^="${window.CSS.escape(d.ca)}:"]`);
        ins[ins.length - 1]?.focus();
      } else if (d.cx) {
        const j = d.cx.lastIndexOf(":");
        this._draft.cards[d.cx.slice(0, j)]?.splice(Number(d.cx.slice(j + 1)), 1);
        this._renderSec("accounts");
      } else if (d.hh) {
        this._draft.households[d.hh] = !this._draft.households[d.hh];
        this._renderSec("accounts");
      } else if (d.hhc) {
        const set = this._dr.hhcat || (this._dr.hhcat = new Set());
        if (!set.delete(d.hhc)) set.add(d.hhc);
        this._renderSec("accounts");
      } else if (d.hhreset) {
        this._saveHhcat(true);
      } else if (d.save === "hhcat") {
        this._saveHhcat(false);
      } else if (d.acc && d.owner.startsWith("user:")) {
        const u = (this._data.ha_users || []).find((x) => `user:${x.id}` === d.owner);
        if (!u) return;
        if (!this._personOf(u.id)) this._toggleUser(u);
        this._draft.owners[d.acc] = this._personOf(u.id).name;
        this._renderSec("persons"); this._renderSec("accounts");
      } else if (d.acc) {
        this._draft.owners[d.acc] = d.owner;
        if (!d.owner || d.owner === "shared") this._draft.households[d.acc] = false;
        this._renderSec("accounts");
      } else if (d.save) {
        this._saveSection(d.save);
      } else if (d.state) {
        const r = this._dr.region;
        r.state = r.state === d.state ? "" : d.state;
        this._renderSec("region");
      } else if (d.t) {
        const [ns, k] = [d.t.slice(0, d.t.indexOf(".")), d.t.slice(d.t.indexOf(".") + 1)];
        const o = this._dr[ns];
        o[k] = ns === "notif" ? o[k] === false : !o[k];
        this._renderSec(ns === "notif" ? "notifications" : ns);
      } else if (d.c) {
        const [path, ...rest] = d.c.split("=");
        this._bindSet(path, rest.join("="));
        this._renderSec(path.startsWith("ai.") ? "ai" : "goals");
      } else if (d.pt) {
        this._dr.points.entity_id = d.pt;
        this._renderSec("points");
      } else if (d.ptClear !== undefined) {
        this._dr.points.entity_id = "";
        this._renderSec("points");
      } else if (d.reconsent) {
        this._toggleConsent(d.reconsent, true);
      } else if (d.consent) {
        this._toggleConsent(d.consent);
      } else if (d.aiRmkey !== undefined) {
        this._removeKey();
      } else if (d.aiTest !== undefined) {
        this._testAi();
      } else if (d.spadd) {
        this._splitAdd(d.spadd);
        this._renderSec("split");
      } else if (d.sprm) {
        delete this._dr.split[d.sprm];
        this._renderSec("split");
      } else if (d.goalAdd !== undefined) {
        this._addGoal();
      } else if (d.goalRm) {
        this._removeGoal(d.goalRm);
      } else if (d.adv === "demo") {
        this._toggleDemo();
      } else if (d.adv === "review") {
        this.dispatchEvent(new CustomEvent("fd-navigate", { bubbles: true, composed: true, detail: { target: "review" } }));
      } else if (d.adv === "setup") {
        this.dispatchEvent(new CustomEvent("fd-navigate", { bubbles: true, composed: true, detail: { target: "setup" } }));
      }
    });
    sh.addEventListener("input", (ev) => {
      const el = ev.target;
      const d = el.dataset;
      if (d.b) {
        const v = el.type === "range" ? Number(el.value) : el.value;
        this._bindSet(d.b, v);
        if (el.type === "range") {
          const out = sh.querySelector(`[data-out="${d.b}"]`);
          if (out) out.textContent = String(v);
        } else if (d.b === "points.q") {
          this._paintPointsList();
        }
        return;
      }
      if (d.sp !== undefined) {
        const j = d.sp.indexOf("|");
        const cat = d.sp.slice(0, j);
        if (this._dr.split[cat]) this._dr.split[cat][d.sp.slice(j + 1)] = el.value;
        const sum = sh.querySelector(`[data-spsum="${window.CSS.escape(cat)}"]`);
        if (sum) sum.textContent = this._splitSumText(cat);
        return;
      }
      const cardAt = (v) => { const j = v.lastIndexOf(":"); return this._draft.cards[v.slice(0, j)]?.[Number(v.slice(j + 1))]; };
      if (d.cs !== undefined) { const c = cardAt(d.cs); if (c) { c.suffix = el.value.replace(/\D/g, "").slice(0, 4); if (el.value !== c.suffix) el.value = c.suffix; } return; }
      if (d.cp !== undefined) { const c = cardAt(d.cp); if (c) c.person = el.value; return; }
      let person = null;
      if (d.name) person = this._personOf(d.name);
      else if (d.free !== undefined) person = this._draft.persons[Number(d.free)];
      else if (d.nickUser) { person = this._personOf(d.nickUser); if (person) person.display_name = el.value; this._renderSec("accounts"); return; }
      else if (d.nickFree !== undefined) { person = this._draft.persons[Number(d.nickFree)]; if (person) person.display_name = el.value; this._renderSec("accounts"); return; }
      if (!person) return;
      const old = person.name;
      person.name = el.value;
      for (const k of Object.keys(this._draft.owners)) if (this._draft.owners[k] === old) this._draft.owners[k] = el.value;
      for (const rows of Object.values(this._draft.cards)) for (const c of rows) if (c.person === old) c.person = el.value;
      this._renderSec("accounts");
    });
    // Registered last, so the draft is already updated: re-check which Save
    // buttons have something to save after every click or keystroke.
    sh.addEventListener("click", () => this._syncDirty());
    sh.addEventListener("input", () => this._syncDirty());
  }

  _fail(msg, sec = "persons") {
    this._error = msg;
    this._msg[sec] = sec === "persons" ? "" : msg;
    const el = this.shadowRoot.getElementById("err-persons");
    if (sec === "persons" && el) el.textContent = msg;
    else if (sec !== "persons") this._renderSec(sec);
    this._toast(msg, "error");
  }

  _toast(message, type) {
    this.dispatchEvent(new CustomEvent("fd-toast", { bubbles: true, composed: true, detail: { message, type } }));
  }

  _errText(e) {
    const detail = (e && e.body && (e.body.detail || e.body.error)) || (e && e.message) || "";
    return detail ? `${tr("settings.error")}: ${detail}` : tr("settings.error");
  }

  _done(sec, payload) {
    this._msg[sec] = "";
    // The toast names what was saved ("Zahltag gespeichert"); a section without its own text says "Gespeichert".
    const key = `settings.saved_${sec}`;
    const named = tr(key);
    this._toast(named === key ? tr("settings.saved") : named, "success");
    this.dispatchEvent(new CustomEvent("fd-settings-saved", { bubbles: true, composed: true, detail: { section: sec, payload } }));
  }

  _saveSection(kind) {
    return { assign: () => this._save(), payday: () => this._savePayday(), region: () => this._saveRegion(),
      notif: () => this._saveNotif(), ai: () => this._saveAi(), points: () => this._savePoints(),
      split: () => this._saveSplit() }[kind]?.();
  }

  async _put(path, body) {
    return this._hass.callApi("PUT", `${DOMAIN}/${path}`, body);
  }

  async _savePayday() {
    const paydays = [];
    for (const [person, v] of Object.entries(this._dr.payday)) {
      if (v === "") continue;
      const day = Number(v);
      if (!Number.isInteger(day) || day < 1 || day > 31) return this._fail(`${person}: ${tr("settings.payday_err")}`, "payday"), false;
      paydays.push({ person, day });
    }
    if (!paydays.length) return true;
    try {
      this._d.setup = await this._put("setup", { paydays });
      this._initDraft("setup", "payday");
      this._renderSec("payday"); this._done("payday", this._d.setup);
      return true;
    } catch (e) { this._fail(this._errText(e), "payday"); return false; }
  }

  async _saveRegion() {
    const r = this._dr.region;
    if (r.postcode && !/^\d{5}$/.test(r.postcode)) return this._fail(tr("settings.postcode_err"), "region"), false;
    if (!r.state) return true;
    try {
      this._d.setup = await this._put("setup", { region: { state: r.state, ...(r.postcode ? { postcode: r.postcode } : {}) } });
      this._initDraft("setup", "region");
      this._renderSec("region"); this._done("region", this._d.setup);
      return true;
    } catch (e) { this._fail(this._errText(e), "region"); return false; }
  }

  async _saveNotif() {
    try {
      this._d.setup = await this._put("setup", { notifications: { ...this._dr.notif } });
      this._initDraft("setup", "notif");
      this._renderSec("notifications"); this._done("notifications", this._d.setup);
      return true;
    } catch (e) { this._fail(this._errText(e), "notifications"); return false; }
  }

  async _saveAi() {
    if (!this._d.ai) return true;
    const a = this._dr.ai;
    const cap = Number(a.budget_cap);
    const hard = (this._d.ai.budget || {}).hard_cap || 1000;
    if (!Number.isInteger(cap) || cap < 0 || cap > hard) return this._fail(tr("settings.ai.budget_err", { cap: hard }), "ai"), false;
    const body = { provider: a.provider, budget_cap: cap };
    if (a.provider === "ha") body.ha_agent = (a.ha_agent || "").trim();
    else body.model = (a.model || "").trim();
    if (a.api_key) body.api_key = a.api_key;
    try {
      this._d.ai = await this._put("setup/ai", body);
      this._initDraft("ai");
      this._renderSec("ai"); this._done("ai", this._d.ai);
      return true;
    } catch (e) { this._fail(this._errText(e), "ai"); return false; }
  }

  async _removeKey() {
    try {
      this._d.ai = await this._put("setup/ai", { api_key: "" });
      const keep = { ...this._dr.ai, api_key: "" };
      this._initDraft("ai");
      this._dr.ai = { ...keep };
      this._renderSec("ai");
      this._toast(tr("settings.ai.key_removed"), "success");
    } catch (e) { this._fail(this._errText(e), "ai"); }
  }

  async _savePoints() {
    if (!this._d.points) return true;
    const entity_id = this._dr.points.entity_id || "";
    if (entity_id === (this._d.points.entity_id || "")) return true;
    try {
      this._d.points = await this._put("setup/points", { entity_id });
      this._initDraft("points");
      this._renderSec("points"); this._done("points", this._d.points);
      return true;
    } catch (e) { this._fail(this._errText(e), "points"); return false; }
  }

  async _addGoal() {
    const g = this._dr.goal;
    const body = { kind: g.kind, name: (g.name || "").trim(), owner: g.owner || "shared" };
    const need = { target_by_date: ["target_amount", "target_date"], category_cap: ["category", "cap_amount"],
      savings_rate: ["rate_percent"], reserve_topup: ["reserve_id", "monthly_amount"] }[g.kind];
    if (!body.name || need.some((k) => g[k] === undefined || g[k] === "")) return this._fail(tr("settings.goals.err"), "goals");
    for (const k of need) body[k] = /amount|percent/.test(k) ? Number(g[k]) : String(g[k]).trim();
    try {
      await this._hass.callApi("POST", `${DOMAIN}/setup/goals`, body);
      this._d.goals = (await this._hass.callApi("GET", `${DOMAIN}/setup/goals`)).goals || [];
      this._dr.goal = null;
      this._msg.goals = "";
      this._renderSec("goals");
      this._toast(tr("settings.goals.added"), "success");
      this.dispatchEvent(new CustomEvent("fd-settings-saved", { bubbles: true, composed: true, detail: { section: "goals" } }));
    } catch (e) { this._fail(this._errText(e), "goals"); }
  }

  async _removeGoal(id) {
    try {
      await this._hass.callApi("DELETE", `${DOMAIN}/setup/goals/${encodeURIComponent(id)}`);
      this._d.goals = (this._d.goals || []).filter((g) => g.id !== id);
      this._renderSec("goals");
      this._toast(tr("settings.goals.removed"), "success");
      this.dispatchEvent(new CustomEvent("fd-settings-saved", { bubbles: true, composed: true, detail: { section: "goals" } }));
    } catch (e) { this._fail(this._errText(e), "goals"); }
  }

  /** The shell owns the toggle (one path: state, marker, toasts); it sets `demo` back. */
  _toggleDemo() {
    this.dispatchEvent(new CustomEvent("fd-demo-toggle", { bubbles: true, composed: true }));
  }

  async _save() {
    if (this._saving) return false;
    const names = this._draft.persons.map((p) => p.name.trim());
    if (names.some((n) => !n)) return this._fail(tr("settings.err_name")), false;
    if (new Set(names.map((n) => n.toLowerCase())).size !== names.length) return this._fail(tr("settings.err_dup")), false;
    let cardErr = false;
    const cardMap = (a) => {
      const out = {};
      if (this._draft.owners[a.key] !== "shared") return out;
      for (const c of this._draft.cards[a.key] || []) {
        if (!c.suffix && !c.person) continue;
        if (!/^\d{4}$/.test(c.suffix) || !c.person.trim()) { cardErr = true; continue; }
        out[c.suffix] = c.person.trim();
      }
      return out;
    };
    const body = {
      persons: this._draft.persons.map((p) => ({ name: p.name.trim(), display_name: (p.display_name || "").trim(), ha_users: p.ha_users })),
      accounts: (this._data.accounts || []).map((a) => ({
        key: a.key,
        owner: (this._draft.owners[a.key] || "").trim(),
        household: !!this._draft.households[a.key] && !!this._draft.owners[a.key] && this._draft.owners[a.key] !== "shared",
        card_owners: cardMap(a),
      })),
    };
    if (cardErr) return this._fail(tr("settings.cards.err"), "accounts"), false;
    this._saving = true;
    const btns = this.shadowRoot.querySelectorAll("[data-save=assign]");
    btns.forEach((b) => { b.disabled = true; b.textContent = tr("settings.saving"); });
    try {
      const resp = await this._hass.callApi("PUT", `${DOMAIN}/assignments`, body);
      this._error = "";
      this._saving = false;
      const ownersChanged = (this._data.accounts || []).some((a) => (a.owner || "") !== (this._draft.owners[a.key] || "") || !!a.household !== !!this._draft.households[a.key] || JSON.stringify(a.card_owners || {}) !== JSON.stringify(cardMap(a)));
      // Adding or removing a person re-derives too (their corrections stop counting).
      const names = (list) => JSON.stringify((list || []).map((p) => p.name).sort());
      const changed = ownersChanged || names(this._data.persons) !== names(body.persons);
      this.data = resp;
      this._toast(tr("settings.saved_assign"), "success");
      if (changed) this._toast(tr("settings.recalculated"), "success");
      this.dispatchEvent(new CustomEvent("fd-assignments-saved", { bubbles: true, composed: true, detail: { payload: resp } }));
      // Names changed: owner pickers elsewhere on the page show the nickname.
      this._stale.add("setup");
      if (this._isPage) for (const s of ["payday", "region", "notifications", "goals"]) this._ensure(s);
      return true;
    } catch (e) {
      this._saving = false;
      btns.forEach((b) => { b.disabled = false; b.textContent = tr("settings.save"); });
      this._syncDirty();
      this._fail(this._errText(e));
      return false;
    }
  }
}

window._fd.defineOnce("fd-settings", FdSettings);
