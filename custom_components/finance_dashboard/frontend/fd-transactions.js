/**
 * fd-transactions — the transaction list (a subpage; read-only below 1024 px).
 *
 * Extracted from fd-overview's transactions section (search, account filter, rows,
 * paging). Spec: docs/dev/ui-concept-gap.md § 1.6 / G19, parity P10 (H1 redesign): day-grouped
 * like the home ledger, searchable on every width. Below 1024 px the list is read-only; the booking
 * dialog (labels, refunds, contract) and thus categorising stays desktop.
 *
 *   <fd-transactions>   property: hass (required); attribute `embedded` = no own header
 *
 * Data (cache reads, never a bank call):
 *   GET finance_dashboard/transactions?q&account&status&category&limit&offset   admin only
 *       (the quick filters: "Vorgemerkt" = status=pending, "Ohne Kategorie" = category=other;
 *       the range line under the list then counts the filtered bookings)
 *       (non-admins get {privacy:"aggregate_only"} -> one quiet line, no rows)
 *   GET finance_dashboard/balances                              only the account names for the filter
 *   GET /api/finance_dashboard/export.csv?q&account&status&category             admin only; "Exportieren" downloads the
 *       current filter as CSV (built in memory server-side, no file is kept). Desktop only.
 * IBANs appear masked only (last 4 digits), as the API delivers them.
 *
 * Overflow: text column `min-width:0`, remittance wraps anywhere (max 2 lines), meta line
 * ellipsizes, amount never shrinks. Fine at 375 px as well as on desktop.
 *
 * Events (bubbling, composed): fd-navigate {target:"back"} via the shared subpage header.
 */

const DOMAIN = "finance_dashboard";
const PAGE_SIZE = 25;
const DEBOUNCE_MS = 300;
const DESKTOP = "(min-width: 1024px)";

/*FB-START*/
const FB = {
  de: {
    "tx.ct.ended": "beendet",
    "tx.ct.title": "Vertrag zuordnen",
    "tx.ct.none": "Kein Vertrag",
    "tx.ct.assign": "Übernehmen",
    "tx.ct.done": "Dem Vertrag zugeordnet",
    "tx.ct.removed": "Zuordnung entfernt",
    "tx.ct.detected": "Die Erkennung ordnet diese Buchung dem Vertrag zu. Wähle einen anderen Vertrag oder teile die Zahlungsreihe im Vertrag.",
    "tx.title": "Transaktionen",
    "tx.search": "Suche in Verwendungszweck, Gegenpartei, Konto",
    "tx.search_label": "Transaktionen durchsuchen",
    "tx.all_accounts": "Alle Konten",
    "tx.account_label": "Konto filtern",
    "tx.empty": "Keine Transaktionen gefunden.",
    "tx.range": "$first–$last von $count",
    "tx.prev": "Zurück",
    "tx.next": "Weiter",
    "tx.pending": "vorgemerkt",
    "tx.movement": "Umbuchung, zählt nicht",
    "tx.admin_only": "Einzelne Transaktionen sind nur für Administratoren sichtbar.",
    "tx.error": "Transaktionen konnten nicht geladen werden.",
    "tx.retry": "Erneut versuchen",
    "tx.loading": "Wird geladen …",
    "tx.f.label": "Schnellfilter",
    "tx.f.pending": "Vorgemerkt",
    "tx.f.uncat": "Ohne Kategorie",
    "tx.export": "Exportieren",
    "tx.export_hint": "Gefilterte Buchungen als CSV herunterladen",
    "tx.exporting": "Exportiert …",
    "tx.export_failed": "Export fehlgeschlagen.",
  },
  en: {
    "tx.ct.ended": "ended",
    "tx.ct.title": "Assign to contract",
    "tx.ct.none": "No contract",
    "tx.ct.assign": "Apply",
    "tx.ct.done": "Assigned to the contract",
    "tx.ct.removed": "Assignment removed",
    "tx.ct.detected": "Detection links this booking to the contract. Pick another contract or split the series in the contract.",
    "tx.title": "Transactions",
    "tx.search": "Search purpose, counterparty, account",
    "tx.search_label": "Search transactions",
    "tx.all_accounts": "All accounts",
    "tx.account_label": "Filter by account",
    "tx.empty": "No transactions found.",
    "tx.range": "$first–$last of $count",
    "tx.prev": "Previous",
    "tx.next": "Next",
    "tx.pending": "pending",
    "tx.movement": "Transfer, not counted",
    "tx.admin_only": "Individual transactions are visible to administrators only.",
    "tx.error": "Could not load transactions.",
    "tx.retry": "Try again",
    "tx.loading": "Loading …",
    "tx.f.label": "Quick filters",
    "tx.f.pending": "Pending",
    "tx.f.uncat": "Uncategorised",
    "tx.export": "Export",
    "tx.export_hint": "Download the filtered bookings as CSV",
    "tx.exporting": "Exporting …",
    "tx.export_failed": "Export failed.",
  },
};
/*FB-END*/

function tr(key, vars = {}) {
  let s = window._fd.tSync(key, vars);
  if (s !== key) return s;
  const raw = ((window._fd._hass && window._fd._hass.language) || navigator.language || "en").toLowerCase();
  s = (FB[raw.startsWith("de") ? "de" : "en"][key]) || key;
  for (const [k, v] of Object.entries(vars)) s = s.replace(new RegExp(`\\$${k}`, "g"), String(v));
  return s;
}

const CSS = `
:host { display: block; min-width: 0; }
.root { container: tx / inline-size; color: var(--fd-t1); font-size: var(--fd-fs-body); line-height: 1.4; min-width: 0; }
button, input, select { font: inherit; color: inherit; }
button { cursor: pointer; }
button:focus-visible, input:focus-visible, select:focus-visible { outline: 2px solid var(--fd-a500); outline-offset: 2px; }
.muted { color: var(--fd-t2); font-size: var(--fd-fs-cap); }
.empty { padding: 24px 12px; text-align: center; color: var(--fd-t2); }
.empty .btn { margin-top: 10px; }
.filters { display: flex; flex-wrap: wrap; gap: 8px; margin: 0 0 8px; }
.filters input, .filters select { box-sizing: border-box; min-height: var(--fd-touch); padding: 0 12px; border: 1px solid var(--fd-line); border-radius: 10px; background: var(--fd-page); color: var(--fd-t1); max-width: 100%; }
.filters input { flex: 2 1 220px; min-width: 0; }
.filters select { flex: 1 1 200px; min-width: 0; text-overflow: ellipsis; }
.filters .btn { flex: 0 0 auto; }
.exerr { flex: 1 0 100%; margin: 0; }
.qf { display: flex; flex-wrap: wrap; gap: 6px; margin: 0 0 8px; }
.qf .chip-btn { font-size: var(--fd-fs-cap); }
.exerr:empty { display: none; }
@media (max-width: 1023px) { #export, .exerr { display: none; } }
/* Paging scrolls here: clear of the sticky page header. */
#list { scroll-margin-top: calc(var(--fd-touch) + 16px); }
#list:focus { outline: none; }
#list[aria-busy="true"] :is(.day, .row, .pager) { opacity: .5; }
.row { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 2px 12px; padding: 8px 0; }
.row + .row { border-top: 1px solid var(--fd-line); }
.row .l { min-width: 0; }
.row .p { font-weight: 500; overflow-wrap: anywhere; }
.row .oc { margin-top: 4px; }
/* The account's default owner: kept out of sight until the row is hovered or focused. */
@media (hover: hover) {
  .row .oc.dflt { visibility: hidden; }
  .row:hover .oc.dflt, .row:focus-within .oc.dflt { visibility: visible; }
}
.row .d { color: var(--fd-t2); font-size: var(--fd-fs-cap); overflow-wrap: anywhere; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
.row .m { grid-column: 1 / -1; min-width: 0; color: var(--fd-t2); font-size: var(--fd-fs-cap); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.row .a { grid-column: 2; grid-row: 1; flex: none; text-align: right; white-space: nowrap; font-weight: 500; font-variant-numeric: tabular-nums; }
.row .a.in { color: var(--fd-ok); }
.chip { display: inline-flex; padding: 0 8px; border-radius: var(--fd-r-pill); font-size: var(--fd-fs-cap); font-weight: 500; background: var(--fd-sunk); color: var(--fd-t2); white-space: nowrap; }
@container tx (min-width: 760px) {
  .row { grid-template-columns: minmax(0, 1fr) minmax(0, 200px) auto; align-items: start; gap: 12px; }
  .row.noac { grid-template-columns: minmax(0, 1fr) auto; }
  .row .m { display: contents; }
  .row .l { grid-column: 1; grid-row: 1; }
  .row .m .ac { grid-column: 2; grid-row: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .row .a { grid-column: 3; grid-row: 1; }
  .row.noac .a { grid-column: 2; }
  .row .lb { grid-column: 1 / -1; grid-row: 2; }
}
.day { margin: 14px 0 2px; font-size: var(--fd-fs-cap); letter-spacing: .06em; text-transform: uppercase; color: var(--fd-t2); }
.day:first-child { margin-top: 0; }
.day + .row { border-top: 0; }
.row.pend .p { font-style: italic; }
.row.pend .a { color: var(--fd-t2); }
.chip.pend { background: transparent; border: 1px dashed var(--fd-t3); }
.pager { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px; padding-top: 8px; border-top: 1px solid var(--fd-line); }
.pager .btns { display: flex; gap: 6px; }
.row[data-i] { cursor: pointer; border-radius: 8px; }
.row[data-i]:hover { background: var(--fd-sunk); }
.row[data-i]:focus-visible { outline: 2px solid var(--fd-a500); outline-offset: -2px; }
.row .cat { color: var(--fd-t2); font-size: var(--fd-fs-cap); overflow-wrap: anywhere; }
.row .cat i { font-style: normal; opacity: .8; }
.row .lb { grid-column: 1 / -1; min-width: 0; }
.row .lb:empty { display: none; }
.scrim { position: fixed; inset: 0; z-index: 50; display: flex; align-items: flex-end; justify-content: center; background: var(--fd-scrim); }
.dlg { box-sizing: border-box; width: min(480px, 100%); max-height: 90dvh; overflow: auto; padding: 16px; border-radius: 18px 18px 0 0; background: var(--fd-card); box-shadow: var(--fd-sh2); }
@media (min-width: 520px) { .scrim { align-items: center; } .dlg { border-radius: 18px; } }
.dlg h3 { margin: 0 0 2px; font-size: var(--fd-fs-sub); font-weight: 500; overflow-wrap: anywhere; }
.dlg .sec { margin: 12px 0 4px; font-size: var(--fd-fs-cap); color: var(--fd-t2); }
.pick { display: flex; flex-wrap: wrap; gap: 6px; }
.pick .chip-btn { font-size: var(--fd-fs-cap); }
.pick input { position: absolute; opacity: 0; inset: 0; margin: 0; cursor: pointer; }
.pick label:has(input:focus-visible) { outline: 2px solid var(--fd-a500); outline-offset: 2px; }
.newrow { display: flex; gap: 8px; margin-top: 8px; }
.newrow select { flex: 1 1 auto; min-width: 0; min-height: var(--fd-touch); padding: 0 8px; border: 1px solid var(--fd-line); border-radius: 10px; background: var(--fd-page); color: var(--fd-t1); font: inherit; }
.newrow input { flex: 1 1 auto; min-width: 0; box-sizing: border-box; min-height: var(--fd-touch); padding: 0 12px; border: 1px solid var(--fd-line); border-radius: 10px; background: var(--fd-page); color: var(--fd-t1); }
.acts { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: 8px; margin-top: 16px; }
.err { margin-top: 8px; color: var(--fd-danger-tx); font-size: var(--fd-fs-cap); }
.sr { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); }
`;

class FdTransactions extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._hass = null;
    this._accounts = [];
    this._labels = [];
    this._dlg = null;
    this._tx = { items: [], total: 0, offset: 0 };
    this._status = "idle"; // idle | loading | ok | admin | error
    this._q = "";
    this._quick = ""; // "" | "pending" | "uncat"
    this._account = "";
    this._exporting = false;
    this._timer = null;
    this._seq = 0;
    this._built = false;
    this._mq = typeof matchMedia === "function" ? matchMedia(DESKTOP) : null;
    this._onMq = () => { if (this._status === "ok") this._paintList(); };
  }

  set hass(h) {
    const first = !this._hass;
    this._hass = h;
    if (first) this.reload();
  }
  get hass() { return this._hass; }

  get _isAdmin() { return !!(this._hass && this._hass.user && this._hass.user.is_admin); }
  get _desktop() { return !this._mq || this._mq.matches; }

  connectedCallback() { if (this._mq) this._mq.addEventListener("change", this._onMq); }
  disconnectedCallback() {
    clearTimeout(this._timer);
    if (this._mq) this._mq.removeEventListener("change", this._onMq);
  }

  /** Re-read accounts and the first page. */
  async reload() {
    if (!this._hass) return;
    await window._fd.t("tx.title");
    if (!this._built) { this._built = true; this._render(); }
    if (!this._isAdmin) { this._status = "admin"; this._render(); return; }
    try {
      const balances = await this._hass.callApi("GET", `${DOMAIN}/balances`);
      this._accounts = Object.entries(balances || {})
        .filter(([, a]) => a && typeof a === "object" && !a.error && a.account_key)
        .map(([id, a]) => ({ id, ...a }));
    } catch (_) {
      this._accounts = [];
    }
    this._paintAccounts();
    await this._load(0);
  }

  /** Account filter options; the select is built before the accounts arrive. */
  _accountOptions() {
    const { escHtml: e } = window._fd;
    return `<option value="">${e(tr("tx.all_accounts"))}</option>`
      + this._accounts.map((a) => `<option value="${e(a.account_key)}"${a.account_key === this._account ? " selected" : ""}>${e(a.account_name || a.id)} (${e(a.iban_masked || "****")})</option>`).join("");
  }

  /** Refill only the account select, so the search field keeps focus and its typed text. */
  _paintAccounts() {
    const sel = this.shadowRoot && this.shadowRoot.getElementById("acct");
    if (!sel) return;
    if (this._account && !this._accounts.some((a) => a.account_key === this._account)) this._account = "";
    sel.innerHTML = this._accountOptions();
    sel.value = this._account;
  }

  /** The current filter as query parameters (list and export read the same filter). */
  _filterParams(params) {
    if (this._q) params.set("q", this._q);
    if (this._account) params.set("account", this._account);
    if (this._quick === "pending") params.set("status", "pending");
    if (this._quick === "uncat") params.set("category", "other");
  }

  /** `paged`: the pager asked, so the new page starts at its top. */
  async _load(offset, paged) {
    const seq = ++this._seq;
    this._status = "loading";
    this._paintList();
    const params = new URLSearchParams({ limit: String(PAGE_SIZE), offset: String(offset) });
    this._filterParams(params);
    // Catalogue is fetched once (cached in the shared helper); chips need the custom names.
    const labelsP = window._fd.getLabels(this._hass).then((l) => { this._labels = l; });
    try {
      const r = await this._hass.callApi("GET", `${DOMAIN}/transactions?${params}`);
      await labelsP;
      if (seq !== this._seq) return;
      if (r && r.privacy === "aggregate_only") {
        this._status = "admin";
        this._render();
        return;
      }
      this._tx = { items: (r && r.transactions) || [], total: (r && r.total) || 0, offset: (r && r.offset) || 0 };
      this._status = "ok";
    } catch (_) {
      if (seq !== this._seq) return;
      this._status = "error";
    }
    this._paintList();
    if (paged && this._status === "ok") this._toListTop();
  }

  /** Newest booking of the page first: scroll there and let Tab go on from the list. */
  _toListTop() {
    const list = this.shadowRoot.getElementById("list");
    if (!list) return;
    const calm = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    list.scrollIntoView({ block: "start", behavior: calm ? "auto" : "smooth" });
    const at = this.shadowRoot.activeElement;
    if (!at || list.contains(at)) list.focus({ preventScroll: true });
  }

  _render() {
    if (!this._built) return;
    const { SHARED_CSS, escHtml: e } = window._fd;
    const head = this.hasAttribute("embedded") ? "" : `<fd-subpage-header title="${e(tr("tx.title"))}"></fd-subpage-header>`;
    let inner;
    if (this._status === "admin") {
      inner = `<div class="card"><div class="empty">${e(tr("tx.admin_only"))}</div></div>`;
    } else {
      inner = `<div class="card">
  <div class="filters">
    <label class="sr" for="q">${e(tr("tx.search_label"))}</label>
    <input id="q" type="search" placeholder="${e(tr("tx.search"))}" autocomplete="off" value="${e(this._q)}">
    <label class="sr" for="acct">${e(tr("tx.account_label"))}</label>
    <select id="acct">${this._accountOptions()}</select>
    <button class="btn ghost" id="export" type="button" title="${e(tr("tx.export_hint"))}">${e(tr("tx.export"))}</button>
    <p class="err exerr" id="exerr" role="status"></p>
  </div>
  <div class="qf" role="group" aria-label="${e(tr("tx.f.label"))}">${["pending", "uncat"].map((k) =>
    `<button type="button" class="chip-btn" data-quick="${k}" aria-pressed="${this._quick === k}">${e(tr("tx.f." + k))}</button>`).join("")}</div>
  <div id="list" role="group" aria-label="${e(tr("tx.title"))}" tabindex="-1"></div>
</div>`;
    }
    this.shadowRoot.innerHTML = `<style>${SHARED_CSS}${CSS}</style><div class="root">${head}${inner}</div>`;
    const q = this.shadowRoot.getElementById("q");
    if (q) {
      q.addEventListener("input", () => {
        clearTimeout(this._timer);
        this._timer = setTimeout(() => { this._q = q.value.trim(); this._load(0); }, DEBOUNCE_MS);
      });
      this.shadowRoot.getElementById("acct").addEventListener("change", (ev) => {
        this._account = ev.target.value;
        this._load(0);
      });
      this.shadowRoot.getElementById("export").addEventListener("click", () => this._export());
      this.shadowRoot.querySelectorAll("[data-quick]").forEach((b) => b.addEventListener("click", () => {
        this._quick = this._quick === b.dataset.quick ? "" : b.dataset.quick;
        this.shadowRoot.querySelectorAll("[data-quick]").forEach((x) => x.setAttribute("aria-pressed", String(x.dataset.quick === this._quick)));
        this._load(0);
      }));
    }
    this._paintList();
  }

  /** Download the current filter as CSV (admin; the server builds it in memory). */
  async _export() {
    const btn = this.shadowRoot.getElementById("export");
    const err = this.shadowRoot.getElementById("exerr");
    if (this._exporting || !btn || !this._isAdmin) return;
    this._exporting = true;
    btn.disabled = true;
    btn.textContent = tr("tx.exporting");
    if (err) err.textContent = "";
    const params = new URLSearchParams();
    this._filterParams(params);
    try {
      const res = await this._hass.fetchWithAuth(`/api/${DOMAIN}/export.csv?${params}`);
      if (!res.ok) throw new Error(String(res.status));
      const blob = await res.blob();
      const m = /filename="([\w.-]+)"/.exec(res.headers.get("Content-Disposition") || "");
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = m ? m[1] : "finance_export.csv";
      a.rel = "noopener";
      this.shadowRoot.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (_) {
      if (err) err.textContent = tr("tx.export_failed");
    } finally {
      this._exporting = false;
      btn.disabled = false;
      btn.textContent = tr("tx.export");
    }
  }

  /**
   * Owner chip for one row (#182). A booking whose owner only comes from its account
   * repeats the same chip on nearly every row, so it is left out; an admin on desktop
   * still gets it on row hover / keyboard focus to correct it.
   */
  _ownerChip(x, idx) {
    if (!x.ledger_id || x.counted === false || x.owner === undefined) return "";
    const dflt = x.owner_source === "account";
    if (dflt && !(this._isAdmin && this._desktop)) return "";
    return `<div class="oc${dflt ? " dflt" : ""}"><fd-owner-chip data-i="${idx}"></fd-owner-chip></div>`;
  }

  /** Repaint only the list so the search field keeps focus while typing. */
  _paintList() {
    const list = this.shadowRoot && this.shadowRoot.getElementById("list");
    if (!list) return;
    const { escHtml: e, fmtDate } = window._fd;
    const t = this._tx;
    list.setAttribute("aria-busy", String(this._status === "loading")); // old rows stay, dimmed
    if (this._status === "loading" && !t.items.length) { list.innerHTML = `<div class="empty">${e(tr("tx.loading"))}</div>`; return; }
    if (this._status === "error") {
      list.innerHTML = `<div class="empty">${e(tr("tx.error"))}<br><button class="btn ghost" id="retry">${e(tr("tx.retry"))}</button></div>`;
      list.querySelector("#retry").addEventListener("click", () => this._load(t.offset));
      return;
    }
    if (!t.items.length) { list.innerHTML = `<div class="empty">${e(tr("tx.empty"))}</div>`; return; }
    const fmtAmt = (x) => {
      const n = parseFloat(x.amount);
      try { return new Intl.NumberFormat(undefined, { style: "currency", currency: x.currency || "EUR" }).format(n); }
      catch (_) { return `${x.amount} ${x.currency || ""}`; }
    };
    const { catLabel, labelChips } = window._fd;
    const multi = new Set(t.items.map((x) => x.account_name || "")).size > 1; // account column only when it differs
    const today = new Date();
    const yest = new Date(today); yest.setDate(today.getDate() - 1);
    const same = (iso, d) => String(iso).slice(0, 10) === `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
    const dayName = (iso) => (same(iso, today) ? tr("home.ledger.today") : same(iso, yest) ? tr("home.ledger.yesterday") : fmtDate(iso));
    let lastDay = null;
    const rows = t.items.map((x, idx) => {
      const n = parseFloat(x.amount);
      const party = x.creditor || x.debtor || "";
      const pend = x.status && x.status !== "booked" ? ` <span class="chip pend">${e(tr("tx.pending"))}</span>` : "";
      const cat = x.category ? `<div class="cat">${e(catLabel(x.category))}${x.category_source === "contract" ? ` <i>· ${e(tr("tx.from_contract"))}</i>` : ""}</div>` : "";
      const rs = (x.refund_state ? `<span class="chip">${e(tr(`rf.state.${x.refund_state.state}`))}</span>` : "")
        + (x.counted === false ? `<span class="chip">${e(tr("tx.movement"))}</span>` : "");
      const chips = labelChips(x.labels_inherited, this._labels, "inherited") + labelChips(x.labels_own, this._labels, "own") + labelChips(x.labels_auto, this._labels, "auto") + rs;
      const open = this._isAdmin && this._desktop && x.ledger_id
        ? ` data-i="${idx}" role="button" tabindex="0" aria-label="${e(tr("tx.open_booking") + ": " + (party || x.description || ""))}"` : "";
      const dh = x.date !== lastDay ? `<div class="day">${e(dayName(x.date))}</div>` : "";
      lastDay = x.date;
      return `${dh}<div class="row${multi ? "" : " noac"}${x.status && x.status !== "booked" ? " pend" : ""}"${open}>
  <div class="l"><div class="p">${e(party)}${pend}</div><div class="d">${e(x.description)}</div>${cat}${this._ownerChip(x, idx)}</div>
  <div class="a ${n > 0 ? "in" : ""}">${e(fmtAmt(x))}</div>
  <div class="lb"><div class="lcs">${chips}</div></div>
  ${multi ? `<div class="m"><span class="ac">${e(x.account_name || "")}</span></div>` : ""}
</div>`;
    });
    const from = t.offset + 1;
    const to = t.offset + t.items.length;
    list.innerHTML = `${rows.join("")}
<div class="pager">
  <span class="muted">${e(tr("tx.range", { first: from, last: to, count: t.total }))}</span>
  <span class="btns">
    <button class="btn ghost" id="prev" ${t.offset <= 0 ? "disabled" : ""}>${e(tr("tx.prev"))}</button>
    <button class="btn ghost" id="next" ${to >= t.total ? "disabled" : ""}>${e(tr("tx.next"))}</button>
  </span>
</div>`;
    list.querySelector("#prev").addEventListener("click", () => this._load(Math.max(0, t.offset - PAGE_SIZE), true));
    list.querySelector("#next").addEventListener("click", () => this._load(t.offset + PAGE_SIZE, true));
    // Owner chip: tap-to-correct (E1). Payload fields: owner, owner_source, owner_confidence.
    list.querySelectorAll("fd-owner-chip").forEach((c) => {
      const x = t.items[Number(c.dataset.i)];
      c.hass = this._hass;
      c.ledgerId = x.ledger_id; c.owner = x.owner || ""; c.source = x.owner_source || "";
      c.confidence = x.owner_confidence; c.merchant = x.creditor || x.debtor || "";
      c.addEventListener("fd-owner-changed", () => this._load(t.offset));
    });
    list.querySelectorAll(".row[data-i]").forEach((r) => {
      const open = () => this._openDialog(Number(r.dataset.i), r);
      // A click inside the owner chip (its popover, options, close, switch) is
      // the correction itself, not a request to open the booking.
      r.addEventListener("click", (ev) => {
        if (ev.composedPath().some((n) => n.localName === "fd-owner-chip")) return;
        open();
      });
      r.addEventListener("keydown", (ev) => { if (ev.target.localName === "fd-owner-chip") return; if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); open(); } });
    });
  }

  // ---- booking dialog (#113) -------------------------------------------------
  async _openDialog(i, opener) {
    const x = this._tx.items[i];
    if (!x || !x.ledger_id) return;
    this._dlg = { x, opener, sel: new Set(x.labels_own || []), error: "", saving: false, newName: "", rf: null, rfSel: new Set(), rfError: "" };
    this._paintDialog();
    this._focusDialog();
    this._loadRefund(this._dlg);
    if (!this._labels.length) {
      this._labels = await window._fd.getLabels(this._hass);
      if (this._dlg && this._dlg.x === x) { this._paintDialog(); this._focusDialog(); }
    }
    if (!this._contracts) {
      await this._loadContracts();
      if (this._dlg && this._dlg.x === x && this._contracts) {
        const had = this.shadowRoot.activeElement;
        this._paintDialog();
        this._focusDialog(had && had.id ? `#${had.id}` : undefined);
      }
    }
  }

  // Refund allocation (#119): an incoming booking picks the expenses it paid back.
  async _loadRefund(d) {
    if (parseFloat(d.x.amount) <= 0 && !d.x.refund_state) return;
    try {
      const r = await this._hass.callApi("GET", `${DOMAIN}/refunds/${encodeURIComponent(d.x.ledger_id)}`);
      if (this._dlg !== d) return;
      d.rf = r;
      const chosen = r.kind === "refund" ? (r.allocated || []).map((a) => a.id) : [];
      // Merge, do not overwrite: ticks made while the GET was in flight stay.
      for (const id of (chosen.length ? chosen : (r.proposal && r.proposal.expenses) || [])) d.rfSel.add(id);
      this._paintDialog();
    } catch (_) { /* the labels part of the dialog stays usable */ }
  }

  _refundHtml(d) {
    const r = d.rf;
    if (!r) return "";
    const { escHtml: e, fmtDate } = window._fd;
    const money = (n) => { try { return new Intl.NumberFormat(undefined, { style: "currency", currency: d.x.currency || "EUR" }).format(n); } catch (_) { return String(n); } };
    const line = (c) => `${fmtDate(c.date)} · ${c.party || c.description} · ${money(Math.abs(c.amount))}`;
    if (r.kind === "expense") {
      if (!(r.refunded || []).length) return "";
      return `<div class="sec">${e(tr("rf.refunded_by"))}</div><ul class="muted">${r.refunded.map((c) => `<li>${e(fmtDate(c.date))} · ${e(c.party || "")} · ${e(money(c.refunded))}</li>`).join("")}</ul>`;
    }
    const status = r.source === "manual" ? tr("rf.source_manual") : r.source === "auto" ? tr("rf.source_auto") : r.proposal ? tr("rf.proposal") : "";
    const pick = (r.candidates || []).length
      ? r.candidates.map((c) => `<label class="chip-btn"><input type="checkbox" data-rf="${e(c.id)}"${d.rfSel.has(c.id) ? " checked" : ""}>${e(line(c))}</label>`).join("")
      : `<span class="muted">${e(tr("rf.none"))}</span>`;
    return `<div class="sec" id="rfh">${e(tr("rf.title"))}</div>
  <div class="muted">${e(tr("rf.hint"))}${status ? " " + e(status) : ""}</div>
  <div class="pick" role="group" aria-labelledby="rfh">${pick}</div>
  <div class="err" role="alert">${e(d.rfError)}</div>
  <div class="acts"><button type="button" class="btn ghost" data-act="rf-reset"${r.source === "manual" ? "" : " disabled"}>${e(tr("rf.reset"))}</button>
    <button type="button" class="btn" data-act="rf-save"${d.saving ? " disabled" : ""}>${e(tr("rf.save"))}</button></div>`;
  }

  async _saveRefund(reset) {
    const d = this._dlg;
    if (!d || d.saving) return;
    d.saving = true;
    d.rfError = "";
    this._paintDialog();
    const url = `${DOMAIN}/refunds/${encodeURIComponent(d.x.ledger_id)}`;
    try {
      const r = reset ? await this._hass.callApi("DELETE", url) : await this._hass.callApi("PUT", url, { expenses: [...d.rfSel] });
      d.rf = r;
      const got = (r.allocated || []).map((a) => a.id);
      d.rfSel = new Set(got.length ? got : (r.proposal && r.proposal.expenses) || []);
      d.saving = false;
      if (this._dlg === d) this._paintDialog();
      this._load(this._tx.offset);
    } catch (err) {
      d.saving = false;
      if (this._dlg !== d) return;
      d.rfError = tr(err && err.body && err.body.error === "demo_mode" ? "tx.demo_not_saved" : "rf.err");
      this._paintDialog();
    }
  }

  _focusDialog(sel) {
    const el = this.shadowRoot.querySelector(sel || "#dlg .pick input, #dlg button");
    if (el) el.focus();
  }

  _closeDialog() {
    const d = this._dlg;
    this._dlg = null;
    const host = this.shadowRoot.getElementById("dlg");
    if (host) host.innerHTML = "";
    if (d && d.opener && d.opener.isConnected) d.opener.focus();
  }

  _paintDialog() {
    const d = this._dlg;
    let host = this.shadowRoot.getElementById("dlg");
    if (!host) {
      host = document.createElement("div");
      host.id = "dlg";
      this.shadowRoot.appendChild(host);
      host.addEventListener("click", (ev) => this._onDlgClick(ev));
      host.addEventListener("keydown", (ev) => this._onDlgKey(ev));
      host.addEventListener("input", (ev) => { if (ev.target.id === "newlb" && this._dlg) this._dlg.newName = ev.target.value; });
      host.addEventListener("change", (ev) => {
        if (ev.target.id === "ctsel" && this._dlg) { this._dlg.ct = ev.target.value; return; }
        const id = ev.target.dataset && ev.target.dataset.lb;
        if (id && this._dlg) { if (ev.target.checked) this._dlg.sel.add(id); else this._dlg.sel.delete(id); }
        const rf = ev.target.dataset && ev.target.dataset.rf;
        if (rf && this._dlg) { if (ev.target.checked) this._dlg.rfSel.add(rf); else this._dlg.rfSel.delete(rf); }
      });
    }
    if (!d) { host.innerHTML = ""; return; }
    const { escHtml: e, catLabel, labelChips, labelName, fmtDate } = window._fd;
    const x = d.x;
    const inh = x.labels_inherited || [];
    const auto = x.labels_auto || [];
    const party = x.creditor || x.debtor || x.description || "";
    let catLine = "";
    if (x.category) {
      catLine = x.category_source === "contract" && x.contract_name
        ? `${e(catLabel(x.category))} · ${e(tr("tx.from_contract_named", { name: x.contract_name }))}`
        : `${e(catLabel(x.category_source === "own" ? (x.own_category || x.category) : x.category))}${x.category_source === "own" ? ` · ${e(tr("tx.own_category"))}` : ""}`;
    }
    const inhSet = new Set(inh);
    const pickable = (this._labels || []).filter((l) => l.kind !== "auto" && !inhSet.has(l.id));
    host.innerHTML = `<div class="scrim" data-act="scrim"><div class="dlg" role="dialog" aria-modal="true" aria-labelledby="dlgt">
  <h3 id="dlgt">${e(tr("tx.booking"))}: ${e(party)}</h3>
  <div class="muted">${e(fmtDate(x.date))}${x.account_name ? " · " + e(x.account_name) : ""}</div>
  ${catLine ? `<div class="sec">${e(tr("tx.category"))}</div><div>${catLine}</div>` : ""}
  ${this._dlgContractHtml(d)}
  ${inh.length ? `<div class="sec">${e(tr("lb.from_contract"))}</div><div class="lcs">${labelChips(inh, this._labels, "inherited")}</div>` : ""}
  ${auto.length ? `<div class="sec">${e(tr("lb.auto"))}</div><div class="lcs">${labelChips(auto, this._labels, "auto")}</div>` : ""}
  <div class="sec" id="ownh">${e(tr("lb.own"))}</div>
  <div class="pick" role="group" aria-labelledby="ownh">${pickable.length ? pickable.map((l) => `<label class="chip-btn"><input type="checkbox" data-lb="${e(l.id)}"${d.sel.has(l.id) ? " checked" : ""}>${e(labelName(l.id, this._labels))}</label>`).join("") : `<span class="muted">${e(tr("lb.none"))}</span>`}</div>
  ${this._refundHtml(d)}
  <div class="sec"><label for="newlb">${e(tr("lb.new"))}</label></div>
  <div class="newrow"><input id="newlb" type="text" maxlength="40" autocomplete="off" placeholder="${e(tr("lb.new_ph"))}" value="${e(d.newName)}">
    <button type="button" class="btn ghost" data-act="add">${e(tr("lb.add"))}</button></div>
  <div class="err" role="alert">${e(d.error)}</div>
  <div class="acts"><button type="button" class="btn ghost" data-act="cancel">${e(tr("tx.cancel"))}</button>
    <button type="button" class="btn" data-act="save" ${d.saving ? "disabled" : ""}>${e(tr(d.saving ? "tx.saving" : "tx.save"))}</button></div>
</div></div>`;
  }

  // ---- "Vertrag zuordnen" (#117 F): self-contained, acts right away ---------
  _dlgContractHtml(d) {
    const e = window._fd.escHtml;
    const list = this._contracts;
    if (!list) return "";
    const cur = d.x.contract_id || "";
    const opts = list.map((c) => `<option value="${e(c.id)}"${c.id === (d.ct ?? cur) ? " selected" : ""}>${e(c.display_name || c.creditor)}${c.status === "ended" ? ` · ${e(tr("tx.ct.ended"))}` : ""}</option>`).join("");
    return `<div class="sec"><label for="ctsel">${e(tr("tx.ct.title"))}</label></div>
  <div class="newrow"><select id="ctsel"><option value=""${(d.ct ?? cur) ? "" : " selected"}>${e(tr("tx.ct.none"))}</option>${opts}</select>
    <button type="button" class="btn ghost" data-act="ct-assign" ${d.ctBusy ? "disabled" : ""}>${e(tr("tx.ct.assign"))}</button></div>
  ${d.ctMsg ? `<div class="muted" role="status">${e(d.ctMsg)}</div>` : ""}`;
  }

  async _loadContracts() {
    if (this._contracts || !this._isAdmin) return;
    try {
      const r = await this._hass.callApi("GET", `${DOMAIN}/contracts`);
      // ended contracts stay assignable: an old booking may belong to one
      this._contracts = ((r && r.contracts) || []).filter((c) => !c.candidate);
    } catch (_) {
      this._contracts = null;
    }
  }

  async _assignContract() {
    const d = this._dlg;
    if (!d || d.ctBusy) return;
    const want = d.ct ?? (d.x.contract_id || "");
    if (want === (d.x.contract_id || "")) return;
    d.ctBusy = true;
    d.ctMsg = "";
    this._paintDialog();
    try {
      const body = want ? { action: "assign", booking: d.x.ledger_id, series_id: want } : { action: "unassign", booking: d.x.ledger_id };
      const r = await this._hass.callApi("POST", `${DOMAIN}/contract_overrides`, body);
      const all = (r && r.contracts) || [];
      this._contracts = all.filter((c) => !c.candidate);
      const hit = all.find((c) => (c.ledger_ids || []).includes(d.x.ledger_id));
      d.x.contract_id = hit ? hit.id : null;
      d.x.contract_name = hit ? hit.display_name || hit.creditor : null;
      if (hit) { d.x.category = hit.category; d.x.category_source = "contract"; }
      d.ct = undefined;
      d.ctMsg = tr(want ? "tx.ct.done" : "tx.ct.removed");
      this._paintList();
    } catch (err) {
      const code = err && err.body && err.body.error;
      d.ctMsg = tr(code === "unknown_assignment" ? "tx.ct.detected" : "tx.save_failed");
    }
    d.ctBusy = false;
    if (this._dlg !== d) return;
    this._paintDialog();
    this._focusDialog("#ctsel");
  }

  _onDlgKey(ev) {
    if (!this._dlg) return;
    if (ev.key === "Escape") { ev.stopPropagation(); this._closeDialog(); return; }
    if (ev.key === "Enter" && ev.target.id === "newlb") { ev.preventDefault(); this._createLabel(); return; }
    window._fd.trapTab(ev, this.shadowRoot.getElementById("dlg"));
  }

  _onDlgClick(ev) {
    const t = ev.target.closest("[data-act]");
    if (!t || !this._dlg) return;
    switch (t.dataset.act) {
      case "scrim": if (ev.target === t) this._closeDialog(); break;
      case "cancel": this._closeDialog(); break;
      case "add": this._createLabel(); break;
      case "save": this._saveLabels(); break;
      case "rf-save": this._saveRefund(false); break;
      case "rf-reset": this._saveRefund(true); break;
      case "ct-assign": this._assignContract(); break;
      default: break;
    }
  }

  async _createLabel() {
    const d = this._dlg;
    const name = ((d && d.newName) || "").trim();
    if (!d || !name || d.creating) return;
    d.creating = true;
    try {
      const r = await this._hass.callApi("POST", `${DOMAIN}/labels`, { name });
      this._labels = (r && r.labels) || this._labels;
      window._fd.setLabels(this._labels);
      if (r && r.id) d.sel.add(r.id);
      d.newName = "";
      d.error = "";
    } catch (err) {
      const code = err && err.body && err.body.error;
      d.error = code && tr(`lb.err.${code}`) !== `lb.err.${code}` ? tr(`lb.err.${code}`) : tr("lb.err.generic");
    }
    d.creating = false;
    if (this._dlg !== d) return; // closed or replaced meanwhile
    this._paintDialog();
    this._focusDialog("#newlb");
  }

  async _saveLabels() {
    const d = this._dlg;
    if (!d || d.saving) return;
    d.saving = true;
    d.error = "";
    this._paintDialog();
    try {
      const r = await this._hass.callApi("PUT", `${DOMAIN}/transactions/${encodeURIComponent(d.x.ledger_id)}/labels`, { labels: [...d.sel] });
      d.x.labels_own = (r && r.labels_own) || [...d.sel];
      if (this._dlg === d) this._closeDialog();
      this._paintList();
    } catch (err) {
      d.saving = false;
      if (this._dlg !== d) return;
      d.error = tr(err && err.body && err.body.error === "demo_mode" ? "tx.demo_not_saved" : "tx.save_failed");
      this._paintDialog();
      this._focusDialog('[data-act="save"]'); // repaint dropped focus; keep the trap working
    }
  }
}

window._fd.defineOnce("fd-transactions", FdTransactions);
