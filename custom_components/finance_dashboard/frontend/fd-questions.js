/**
 * fd-questions — open questions as flash cards (admin only).
 *
 *   GET  finance_dashboard/questions
 *     {questions:[{id,merchant,count,total,dates:[iso],booking_ids,booking_refs,suggested:[cat],
 *        bookings:[{date,amount,account,account_key,counterparty,iban_last4,text}],
 *        history:{count,first,last,months}|null}],
 *      accounts:{<account_key>:{name,institution,iban_last4,holder,owner_kind,person,person_name,mine}},
 *      questions_open, questions_total, answered_total (the viewer's own),
 *      answered_household, week_answered, points, points_every}
 *     Contract cards (#117) come first and carry `type`:
 *       "contract" {series_id, merchant, interval, count, monthly, dates, reasons, suggested_kind}
 *       "price"    {series_id, merchant, interval, previous, last, change_pct, date}
 *   POST finance_dashboard/questions/answer
 *     {id, category, reach:"merchant"|"booking", owner?, bookings? (the card's booking_refs, with reach "booking")}
 *     {id, type:"contract", answer:"contract"|"subscription"|"regular"|"coincidence"}
 *     {id, type:"price", answer:"new_price"|"one_off"}
 *     -> {answered_total (the answerer's own), answered_household, week_answered, point_awarded}
 *   GET  finance_dashboard/assignments  -> persons[].name (optional owner chips)
 *   GET  finance_dashboard/questions/history
 *     {items:[{merchant,category,owner,source:"user"|"ai"}] newest first,
 *      total, by_user, by_ai, bookings}  ("Verlauf" tab, loaded on first open)
 *
 * One card per merchant, three suggested categories as big buttons, "other
 * category" opens the full picker. Reach defaults to the whole merchant.
 * Progress: the API awards one point per `points_every` (7) answers of the same
 * person, so the ring shows the viewer's own distance to their next point.
 * No undo: the API cannot take an answer back, so none is offered.
 *
 * Properties: hass.
 * Events (bubbling, composed):
 *   fd-questions-close     back to Start (the shell closes the view)
 *   fd-questions-all       desktop: open the full drag & drop categoriser
 */

const DOMAIN = "finance_dashboard";
const WEEK_CAP = 10;
const RF_SHOWN = 7; // refund pick list: rows shown at once, the rest via search
const RF_DEBOUNCE_MS = 150;
// Person colours come from the one list (#154/#180), so a person has the same colour on every page.
const PERSON_COLORS = window._fd.MEMBER_COLORS;

const tr = (key, vars) => window._fd.tSync(key, vars);

const CSS = `
:host { display: block; }
.root { color: var(--fd-t1); font-size: var(--fd-fs-sub); line-height: 1.4; min-width: 0; }
/* The page is as wide as the others (#183); one question at a time keeps a readable measure. */
.col { max-width: 560px; margin: 0 auto; padding: 0 0 24px; }
.bar { display: flex; align-items: center; gap: 8px; min-height: var(--fd-touch); }
.bar h2 { flex: 1; margin: 0; font-size: var(--fd-fs-title); font-weight: 500; }
.prog { margin: 4px 0 12px; padding: 10px 12px; }
.prog .row { display: flex; justify-content: space-between; gap: 8px; font-size: var(--fd-fs-cap); color: var(--fd-t2); }
.prog .row b { color: var(--fd-t1); font-weight: 500; white-space: nowrap; }
.meter { position: relative; height: 8px; margin-top: 8px; border-radius: var(--fd-r-pill); background: var(--fd-sunk); }
.pips { display: flex; gap: 4px; margin-top: 6px; }
.pips i { flex: 1; height: 4px; border-radius: var(--fd-r-pill); background: var(--fd-sunk); }
.pips i.on { background: var(--fd-a500); }
.stage { position: relative; touch-action: pan-y; }
.stage > .card { margin: 0; padding: 18px 16px 12px; transition: transform var(--fd-dur) var(--fd-ease), opacity var(--fd-dur) var(--fd-ease); user-select: none; }
.card.leave { opacity: 0; transform: translateX(-60px) rotate(-3deg); }
.card.enter { animation: enter var(--fd-dur-slow) var(--fd-ease); }
@keyframes enter { from { opacity: 0; transform: translateY(14px) scale(.98); } to { opacity: 1; transform: none; } }
.cnt { font-size: var(--fd-fs-cap); color: var(--fd-t2); }
.merchant { margin: 2px 0 4px; font-size: var(--fd-fs-figure); font-weight: 500; overflow-wrap: anywhere; }
.facts { color: var(--fd-t2); font-size: var(--fd-fs-body); }
.facts b { color: var(--fd-t1); font-weight: 500; }
.hist { margin-top: 4px; color: var(--fd-t2); font-size: var(--fd-fs-cap); }
.bk { margin: 10px 0 0; padding: 0; list-style: none; border-top: 1px solid var(--fd-line); }
.bk li { padding: 8px 0; border-bottom: 1px solid var(--fd-line); font-size: var(--fd-fs-body); }
.bk .l1 { display: flex; justify-content: space-between; gap: 8px; }
.bk .l1 b { font-weight: 500; font-variant-numeric: tabular-nums; white-space: nowrap; }
.bk .flow { color: var(--fd-t1); overflow-wrap: anywhere; }
.bk .l2 { color: var(--fd-t2); font-size: var(--fd-fs-cap); overflow-wrap: anywhere; margin-top: 2px; }
.acct { display: flex; align-items: baseline; gap: 6px; margin-top: 2px; font-size: var(--fd-fs-body); overflow-wrap: anywhere; }
.acct b { font-weight: 500; }
.acct .pd { flex: none; width: 10px; height: 10px; border-radius: 50%; }
.trs li { padding: 12px 0; }
.trs + .hist { margin-top: 10px; }
.trs .role { color: var(--fd-t2); }
.trs .l1 b { font-size: var(--fd-fs-title); }
.trs .an { font-size: var(--fd-fs-title); font-weight: 500; overflow-wrap: anywhere; }
.trs .acct { margin: 2px 0 6px; }
.cat small { display: block; margin-top: 2px; color: var(--fd-t2); font-size: var(--fd-fs-cap); }
.cat.two { padding: 10px 16px; }
.bk .l2.none { color: var(--fd-t2); font-style: italic; }
.prompt { margin: 16px 0 8px; font-weight: 500; }
.cats { display: grid; gap: 8px; }
.cat { display: flex; align-items: center; gap: 12px; width: 100%; min-height: 56px; padding: 0 16px; border: 1px solid var(--fd-line); border-radius: var(--fd-r-lg); background: var(--fd-sunk); text-align: left; font-size: var(--fd-fs-title); }
.cat:disabled { opacity: .6; cursor: default; }
.cat .ic { font-size: var(--fd-fs-figure); width: 28px; text-align: center; }
.cat .dot { width: 8px; height: 28px; border-radius: var(--fd-r-pill); flex: none; }
.cat kbd { margin-left: auto; display: none; min-width: 20px; padding: 1px 6px; border: 1px solid var(--fd-line); border-radius: var(--fd-r-sm); background: var(--fd-card); color: var(--fd-t2); font-size: var(--fd-fs-cap); line-height: 16px; text-align: center; opacity: 0; transition: opacity var(--fd-dur-fast) var(--fd-ease) var(--fd-delay-hint); }
@media (hover: hover) { .cat kbd { display: inline-block; } .cat:hover kbd, .cat:focus-visible kbd { opacity: 1; } }
.picker { display: grid; grid-template-columns: repeat(auto-fill, minmax(140px, 1fr)); gap: 8px; margin-top: 8px; }
.picker .cat { min-height: 48px; font-size: var(--fd-fs-sub); padding: 0 12px; }
.wide { width: 100%; margin-top: 8px; }
.sub { margin: 16px 0 6px; font-size: var(--fd-fs-cap); color: var(--fd-t2); }
.opts { display: flex; flex-wrap: wrap; gap: 6px; }
.bk .cat { width: 100%; height: auto; padding: 8px 10px; text-align: left; display: block; }
.bk .cat[aria-pressed="true"] { background: var(--fd-a-fill); border-color: var(--fd-a-fill); color: var(--fd-on-accent); --fd-hover: transparent; }
.bk .cat[aria-pressed="true"] :is(.flow, .l2) { color: inherit; }
.bk .cat[aria-pressed="true"] .flow::before { content: "✓ "; }
.rfq { width: 100%; box-sizing: border-box; min-height: var(--fd-touch); margin-top: 8px; padding: 0 12px; border: 1px solid var(--fd-line); border-radius: var(--fd-r-md); background: var(--fd-card); color: var(--fd-t1); font: inherit; font-size: var(--fd-fs-sub); }
.rfmore { margin: 8px 0 0; color: var(--fd-t2); font-size: var(--fd-fs-cap); }
.opts .pd { flex: none; width: 10px; height: 10px; box-sizing: border-box; border-radius: 50%; }
/* the dot keeps its edge on the accent fill */
.opts [aria-pressed="true"] .pd { box-shadow: 0 0 0 2px var(--fd-on-accent); }
.foot { display: flex; justify-content: space-between; align-items: center; margin-top: 10px; gap: 8px; color: var(--fd-t2); font-size: var(--fd-fs-cap); }
.msg { margin: 12px 0 0; padding: 10px 12px; border-radius: var(--fd-r-md); background: var(--fd-over-bg); font-size: var(--fd-fs-body); }
.center { text-align: center; padding: 36px 16px; }
.center h3 { margin: 12px 0 6px; font-size: var(--fd-fs-figure); font-weight: 500; }
.center p { margin: 0 auto 16px; max-width: 34ch; color: var(--fd-t2); }
.big { font-size: var(--fd-fs-glyph); line-height: 1; color: var(--fd-ok-tx); }
.desk { display: none; margin-top: 10px; text-align: center; }
@media (hover: hover) and (min-width: 900px) { .desk { display: block; } }
.celebrate { position: fixed; inset: 0; z-index: 70; display: flex; align-items: center; justify-content: center; background: var(--fd-scrim); padding: 16px; overflow: hidden; }
/* an overlay, not a card: a theme's ha-card-background may be see-through (#154) */
.celebrate .center { position: relative; width: min(380px, 100%); box-sizing: border-box; border-radius: var(--fd-r-xl); background: var(--fd-card); box-shadow: var(--fd-sh2); animation: pop var(--fd-dur-pop) var(--fd-ease-pop); }
.star { display: inline-block; font-size: var(--fd-fs-glyph); line-height: 1; color: var(--fd-gold); animation: spin var(--fd-dur-star) var(--fd-ease); filter: drop-shadow(0 4px 10px color-mix(in srgb, var(--fd-gold) 50%, transparent)); }
@keyframes pop { from { transform: scale(.6); opacity: 0; } to { transform: none; opacity: 1; } }
@keyframes spin { from { transform: rotate(-200deg) scale(.2); } to { transform: none; } }
.confetti { position: absolute; top: -16px; width: 9px; height: 14px; border-radius: var(--fd-r-xs); opacity: .9; animation: fall linear forwards; }
@keyframes fall { to { transform: translateY(110vh) rotate(540deg); } }
.tabs { margin: 0 0 10px; }
.hlist { padding: 4px 14px; }
.hrow { display: flex; align-items: center; gap: 8px; padding: 9px 0; border-bottom: 1px solid var(--fd-line); font-size: var(--fd-fs-body); }
.hrow:last-child { border-bottom: 0; }
.hrow .m { flex: 1; min-width: 0; overflow-wrap: anywhere; }
.hrow .m small { display: block; color: var(--fd-t2); font-size: var(--fd-fs-cap); }
.hrow .ch { flex: none; padding: 1px 10px; border-radius: var(--fd-r-pill); background: var(--fd-sunk); font-size: var(--fd-fs-cap); font-weight: 500; white-space: nowrap; }
.hrow .src { flex: none; min-width: 26px; padding: 1px 6px; border-radius: var(--fd-r-sm); font-size: var(--fd-fs-cap); text-align: center; color: var(--fd-t2); border: 1px solid var(--fd-line); }
.hrow .src.ai { color: var(--fd-a-tx); border-color: var(--fd-a300); }
.hsay { margin: 0 0 8px; color: var(--fd-t2); font-size: var(--fd-fs-cap); }
.hlist details summary { min-height: var(--fd-touch); display: flex; align-items: center; color: var(--fd-a-tx); font-weight: 500; cursor: pointer; }
.celebrate.still .star { animation: none; }
/* leaveLayer() re-inserts the closed layer, which would start its entry again */
.celebrate.leaving * { animation: none; }
/* SHARED_CSS stops the rest; without its fall the confetti has nothing to show */
@media (prefers-reduced-motion: reduce) { .confetti { display: none; } }
`;

// What identifies a control across _keepRender (window._fd.focusKey).
const FOCUS_ATTRS = ["data-act", "data-rfpick", "data-rf", "data-reach", "data-owner", "data-tab", "data-hfilter", "data-cat", "data-ans"];
const CONFETTI = ["gold", "person-a", "person-b", "a500", "person-d", "a300"];

class FdQuestions extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._q = [];
    this._rfOther = false;
    this._rfPick = new Set();
    this._meta = { answered_total: 0, week_answered: 0, points: 0, points_every: 7 };
    this._state = "loading"; // loading | ready | error | denied
    this._seq = 0; // newest load; older answers are dropped
    this._i = 0;
    this._reach = "merchant";
    this._owner = "";
    this._ownerTouched = false; // only an owner the user picked is sent
    this._more = false;
    this._details = true;
    this._busy = false;
    this._msg = "";
    this._persons = [];
    this._accounts = {}; // account_key -> what names it on a card
    this._session = 0;
    this._celebrate = null; // null | "point" | "week"
    this._celebrated = false; // it is on screen already
    this._fills = new Map(); // bar values already shown (playFills)
    this._tab = "open"; // open | history
    this._hist = null;  // history payload, loaded on first open of the tab
    this._hfilter = "all";
    this._onKey = (e) => this._key(e);
    this._onNav = (e) => {
      if (e.detail && e.detail.target === "back" && e.composedPath()[0] !== this) this._close();
    };
  }

  set hass(h) {
    const first = !this._hass;
    this._hass = h;
    if (first) this.load();
  }

  connectedCallback() {
    this.addEventListener("keydown", this._onKey);
    // The shared header's back arrow (and Esc) bubbles as fd-navigate {target:"back"};
    // keep the long-standing fd-questions-close event alongside it for the shell.
    this.addEventListener("fd-navigate", this._onNav);
  }
  disconnectedCallback() {
    this.removeEventListener("keydown", this._onKey);
    this.removeEventListener("fd-navigate", this._onNav);
    clearTimeout(this._skipTimer);
    clearTimeout(this._rfTimer);
  }

  get _isAdmin() { return !!(this._hass && this._hass.user && this._hass.user.is_admin); }

  /** Subpage contract: the panel calls reload() after the categorise dialog closes. */
  reload() { return window._fd.refreshing(this, () => this.load()); }

  async load() {
    if (!this._hass) return;
    const seq = ++this._seq;
    if (this._state !== "ready") { this._state = "loading"; this._render(); }
    if (!this._isAdmin) { this._state = "denied"; this._render(); return; }
    await window._fd.t("questions.title");
    let same = null;
    try {
      const d = await this._hass.callApi("GET", `${DOMAIN}/questions`);
      if (seq !== this._seq) return;
      // A reload keeps the card that is shown, with what was already picked on it.
      const shown = this._state === "ready" ? this._card : null;
      const all = d.questions || [];
      same = shown && all.find((q) => q.id === shown.id);
      this._q = same ? [same, ...all.filter((q) => q !== same)] : all;
      this._accounts = d.accounts || {};
      this._meta = {
        answered_total: d.answered_total || 0,
        week_answered: d.week_answered || 0,
        points: d.points || 0,
        points_every: d.points_every || 7,
      };
      this._i = 0;
      this._session = 0;
      this._state = "ready";
      if (!same) this._resetCard();
      else if (!this._ownerTouched) this._owner = same.owner || ""; // the rule may have changed meanwhile
      this._hass.callApi("GET", `${DOMAIN}/assignments`)
        .then((a) => { this._persons = (a.persons || []).map((p) => p.name); this._keepRender(); })
        .catch(() => {});
    } catch (e) {
      if (seq !== this._seq) return;
      console.warn("fd-questions: load failed:", e);
      this._state = "error";
    }
    if (same) this._keepRender(); else this._render();
  }

  /** Fresh card; a saved owner rule of the merchant is the active choice, but only a click is ever sent. */
  _resetCard() { this._reach = this._isBooking(this._card) ? "booking" : "merchant"; this._owner = (this._card && this._card.owner) || ""; this._ownerTouched = false; this._more = false; this._msg = ""; this._rfOther = false; this._rfPick = new Set(); this._rfQuery = ""; }

  /**
   * How a card names one of the household's own accounts: {title, owner, bank, color}.
   * The bank's holder name is never the title: "Anna Muster" next to a payee
   * reads like a second person. `bank` is what tells two accounts apart.
   */
  _acc(b) {
    const a = this._accounts[b.account_key];
    if (!a) return { title: b.account || tr("questions.acc_unnamed"), owner: "", bank: "", color: "" };
    const digits = a.iban_last4 ? `…${a.iban_last4}` : "";
    const at = [a.institution, digits].filter(Boolean).join(" ");
    const title = a.name || (at ? tr(a.institution ? "questions.acc_at" : "questions.acc_plain", { bank: at }) : tr("questions.acc_unnamed"));
    const both = a.owner_kind === "person_household";
    const owner = a.owner_kind === "household" ? tr("questions.acc_household")
      : !a.person ? tr("questions.acc_open")
        : a.mine ? tr(both ? "questions.acc_mine_hh" : "questions.acc_mine")
          : tr(both ? "questions.acc_person_hh" : "questions.acc_person", { name: a.person_name || a.person });
    const idx = this._persons.indexOf(a.person);
    const color = a.owner_kind === "household" ? "var(--fd-household)" : a.person && idx >= 0 ? PERSON_COLORS[idx % PERSON_COLORS.length] : "";
    return { title, owner, color, bank: a.name ? at : a.holder ? tr("questions.acc_holder", { name: a.holder }) : "" };
  }

  /** Dot + text; the dot only repeats what the text says. */
  _acctLine(color, parts) {
    const { escHtml } = window._fd;
    const [lead, ...rest] = parts.filter(Boolean);
    return lead ? `<div class="acct">${color ? `<span class="pd" style="background:${color}" aria-hidden="true"></span>` : ""}<span><b>${escHtml(lead)}</b>${rest.map((p) => ` · ${escHtml(p)}`).join("")}</span></div>` : "";
  }

  /** "Later" and its swipe hint; with one card left there is nothing to put it behind. */
  _footHtml() {
    if (this._q.length < 2) return "";
    return `<div class="foot"><span>${tr("questions.skip_hint")}</span><button class="btn text" data-act="skip">${tr("questions.skip")}</button></div>`;
  }

  /** Refund card (#119): "does this refund belong to <expense>?" with confirm / other / no. */
  _refundCardHtml() {
    const { eur, escHtml } = window._fd;
    const c = this._card;
    const day = (d) => escHtml(this._fmtDay(d));
    const line = (b) => this._rfLine(b);
    const acct = (b) => { const a = this._acc(b); return this._acctLine(a.color, [a.title, a.owner]); };
    const dis = this._busy ? "disabled" : "";
    let body;
    if (this._rfOther) {
      body = `<div class="prompt">${tr("questions.rf_pick")}</div>
  <input class="rfq" id="rfq" type="search" autocomplete="off" value="${escHtml(this._rfQuery || "")}" placeholder="${escHtml(tr("questions.rf_search"))}" aria-label="${escHtml(tr("questions.rf_search"))}">
  <div id="rfres">${this._rfResHtml(c)}</div>
  <div class="cats"><button class="cat tap" data-rf="send" ${dis || !this._rfPick.size ? "disabled" : ""}>${tr("questions.rf_send")}</button>
  <button class="cat tap" data-rf="back" ${dis}>${tr("questions.rf_back")}</button></div>`;
    } else {
      body = `<ul class="bk">${c.proposed.map((b) => `<li>${line(b)}${acct(b)}${b.refunded != null ? `<div class="l2">${escHtml(tr("questions.rf_paid", { sum: eur(b.refunded) }))}</div>` : ""}</li>`).join("")}</ul>
  <div class="prompt">${tr("questions.rf_prompt")}</div>
  <div class="cats"><button class="cat tap" data-rf="confirm" ${dis}>${tr("questions.rf_confirm")}</button>
  <button class="cat tap" data-rf="other" ${dis}>${tr("questions.rf_other")}</button>
  <button class="cat tap" data-rf="no" ${dis}>${tr("questions.rf_no")}</button></div>`;
    }
    return `<div class="card enter" id="card">
  <div class="cnt">${tr("questions.card_of", { n: this._i + 1, m: this._q.length })}</div>
  <h3 class="merchant">${escHtml(c.merchant)}</h3>
  <div class="facts"><b>${escHtml(eur(c.refund.amount))}</b> · ${day(c.refund.date)}</div>
  ${acct(c.refund)}
  ${c.refund.description ? `<div class="hist">${escHtml(c.refund.description)}</div>` : ""}
  ${body}
  ${this._msg ? `<div class="msg" role="alert">${escHtml(this._msg)}</div>` : ""}
  ${this._footHtml()}
</div>`;
  }

  _rfLine(b) {
    const { eur, escHtml } = window._fd;
    return `<div class="l1"><span class="flow">${escHtml(this._fmtDay(b.date))} · ${escHtml(b.party || b.description || "")}</span><b>${escHtml(eur(Math.abs(b.amount)))}</b></div>`;
  }

  /** The hits of the "other expense" search; repainted on their own while typing. */
  _rfResHtml(c) {
    const { escHtml } = window._fd;
    const { rows, more } = this._rfRows(c);
    const dis = this._busy ? "disabled" : "";
    const line = (b) => this._rfLine(b);
    return `${rows.length ? `<ul class="bk" role="group" aria-label="${tr("questions.rf_pick")}">${rows.map((b) => `<li><button class="cat tap" data-rfpick="${escHtml(b.id)}" aria-pressed="${this._rfPick.has(b.id)}" ${dis}>${line(b)}</button></li>`).join("")}</ul>` : `<p class="muted">${tr("questions.rf_none")}</p>`}${more ? `<p class="rfmore">${escHtml(tr("questions.rf_more", { n: more }))}</p>` : ""}`;
  }

  /** The search changed: only the hits are replaced, so the field keeps its caret and any composition. */
  _rfTyped(q) {
    this._rfQuery = q;
    clearTimeout(this._rfTimer);
    this._rfTimer = setTimeout(() => {
      const box = this.shadowRoot.getElementById("rfres");
      if (box && this._card && this._rfOther) box.innerHTML = this._rfResHtml(this._card);
    }, RF_DEBOUNCE_MS);
  }

  /** Pick list of the "other expense" step: picked rows stay on top, then the search hits, RF_SHOWN at most. */
  _rfRows(c) {
    const { eur } = window._fd;
    const all = [...c.proposed, ...c.others];
    const picked = all.filter((b) => this._rfPick.has(b.id));
    const words = (this._rfQuery || "").toLowerCase().split(/\s+/).filter(Boolean);
    const hay = (b) => [b.party, b.description, eur(Math.abs(b.amount)), String(Math.abs(b.amount)).replace(".", ","),
      this._fmtDay(b.date), b.date].join(" ").toLowerCase();
    const hits = all.filter((b) => !this._rfPick.has(b.id) && words.every((w) => hay(b).includes(w)));
    const room = Math.max(0, RF_SHOWN - picked.length);
    return { rows: [...picked, ...hits.slice(0, room)], more: Math.max(0, hits.length - room) };
  }

  get _card() { return this._q[this._i]; }

  /** A booking that names no merchant: no rule can be learned from it, the answer is for this one only. */
  _isBooking(c) { return !!c && c.kind === "booking"; }

  _cats(card) {
    const { CAT_LABELS } = window._fd;
    return (card.suggested || []).filter((c) => CAT_LABELS[c] && c !== "other").slice(0, 3);
  }

  _catBtn(c, key) {
    const { CAT_LABELS, CAT_ICONS, CAT_COLORS, escHtml } = window._fd;
    const ic = CAT_ICONS && CAT_ICONS[c];
    return `<button class="cat tap" data-cat="${escHtml(c)}" ${this._busy ? "disabled" : ""}>${ic ? `<span class="ic" aria-hidden="true">${ic}</span>` : `<span class="dot" style="background:${CAT_COLORS[c] || "var(--fd-t3)"}"></span>`}<span>${escHtml(CAT_LABELS[c] || c)}</span>${key ? `<kbd aria-hidden="true">${key}</kbd>` : ""}</button>`;
  }

  _fmtDates(dates) {
    const f = new Intl.DateTimeFormat((this._hass && this._hass.language) || navigator.language || "en", { day: "numeric", month: "short" });
    return (dates || []).slice(0, 3).map((d) => { const x = new Date(d); return isNaN(x) ? d : f.format(x); }).join(", ");
  }

  _fmtDay(d, withYear) {
    const x = new Date(d);
    if (isNaN(x)) return d;
    const opt = withYear ? { month: "short", year: "numeric" } : { day: "numeric", month: "short" };
    return new Intl.DateTimeFormat((this._hass && this._hass.language) || navigator.language || "en", opt).format(x);
  }

  /** History line + the card's bookings: own account → counterparty, amount, remittance text. */
  _detailsHtml(c) {
    const { eur, escHtml } = window._fd;
    const h = c.history;
    let hist = "";
    if (h && h.count > c.count) hist = tr("questions.history", { n: h.count, first: this._fmtDay(h.first, true), m: h.months });
    else if (h && h.count === 1) hist = tr("questions.history_one");
    const rows = c.bookings || [];
    if (!rows.length) return hist ? `<div class="hist">${escHtml(hist)}</div>` : "";
    const list = this._details ? `<ul class="bk">${rows.map((b) => {
      const to = b.counterparty || c.merchant;
      const a = b.account || b.account_key ? this._acc(b) : null;
      const flow = `${a ? `${escHtml(a.title)} → ` : ""}${escHtml(to)}${b.iban_last4 ? ` (…${escHtml(b.iban_last4)})` : ""}`;
      return `<li><div class="l1"><span class="flow">${flow}</span><b>${escHtml(eur(b.amount))}</b></div>
        ${a ? this._acctLine(a.color, [a.owner, a.bank]) : ""}
        <div class="l2${b.text ? "" : " none"}">${escHtml(this._fmtDay(b.date))} · ${escHtml(b.text || tr("questions.no_text"))}</div></li>`;
    }).join("")}</ul>` : "";
    return `${hist ? `<div class="hist">${escHtml(hist)}</div>` : ""}${list}
  <button class="lnk" data-act="details" aria-expanded="${this._details}">${tr(this._details ? "questions.details_hide" : "questions.details")}</button>`;
  }

  _progressHtml() {
    const m = this._meta;
    const every = m.points_every || 7;
    const into = m.answered_total % every;
    const left = every - into;
    const week = Math.min(m.week_answered, WEEK_CAP);
    return `<div class="card prog" aria-live="polite">
  <div class="row"><span>${left === 1 ? tr("questions.progress_point_one") : tr("questions.progress_point", { n: left })}</span><b>★ ${tr("questions.points", { n: m.points })}</b></div>
  <div class="meter" role="progressbar" aria-valuemin="0" aria-valuemax="${every}" aria-valuenow="${into}">${window._fd.fillBar("point", into / every)}</div>
  <div class="row" style="margin-top:8px"><span>${tr("questions.progress_week", { n: week, m: WEEK_CAP })}</span></div>
  <div class="pips" aria-hidden="true">${Array.from({ length: WEEK_CAP }, (_, k) => `<i class="${k < week ? "on" : ""}"></i>`).join("")}</div>
</div>`;
  }

  /** Answer buttons of a contract card (#117 B, G): [value, label key, icon]. */
  _contractOptions(c) {
    if (c.type === "price") return [["new_price", "questions.price_new", "↗"], ["one_off", "questions.price_once", "①"]];
    return [["contract", "questions.c_contract", "📄"], ["subscription", "questions.c_subscription", "🔁"],
      ["regular", "questions.c_regular", "🛒"], ["irregular", "questions.c_irregular", "〰"],
      ["coincidence", "questions.c_coincidence", "🎲"]];
  }

  _contractCardHtml(c) {
    const { eur, escHtml } = window._fd;
    const iv = tr(`questions.iv_${c.interval}`);
    let facts, prompt;
    if (c.type === "price") {
      const pct = c.change_pct != null ? ` (${c.change_pct > 0 ? "+" : ""}${String(c.change_pct).replace(".", ",")} %)` : "";
      facts = `${escHtml(tr("questions.price_step", { previous: eur(Math.abs(c.previous)), last: eur(Math.abs(c.last)) }))}${escHtml(pct)} · ${escHtml(this._fmtDates([c.date]))}`;
      prompt = tr("questions.price_prompt");
    } else {
      facts = `<b>${escHtml(tr("questions.c_payments", { n: c.count }))}</b> · ${escHtml(iv)} · ${escHtml(tr("questions.c_monthly", { sum: eur(c.monthly) }))}${c.dates && c.dates.length ? ` · ${tr("questions.dates", { dates: escHtml(this._fmtDates(c.dates)) })}` : ""}`;
      prompt = tr("questions.c_prompt");
    }
    const btns = this._contractOptions(c).map(([v, key, ic], n) =>
      `<button class="cat tap" data-ans="${v}" ${this._busy ? "disabled" : ""}><span class="ic" aria-hidden="true">${ic}</span><span>${escHtml(tr(key))}</span><kbd aria-hidden="true">${n + 1}</kbd></button>`).join("");
    return `<div class="card enter" id="card">
  <div class="cnt">${tr("questions.card_of", { n: this._i + 1, m: this._q.length })} · ${escHtml(tr(c.type === "price" ? "questions.price_kind" : "questions.c_kind"))}</div>
  <h3 class="merchant">${escHtml(c.merchant)}</h3>
  <div class="facts">${facts}</div>
  <div class="prompt">${escHtml(prompt)}</div>
  <div class="cats">${btns}</div>
  ${this._msg ? `<div class="msg" role="alert">${escHtml(this._msg)}</div>` : ""}
  ${this._footHtml()}
</div>`;
  }

  /** Days from the debit to the credit as a sentence, "" on the same day or without a date. */
  _trGap(c) {
    const days = Math.round((Date.parse(c.in.date) - Date.parse(c.out.date)) / 864e5);
    if (!days) return "";
    const n = Math.abs(days);
    return tr(`questions.tr_${days > 0 ? "later" : "earlier"}${n === 1 ? "_one" : ""}`, { n });
  }

  /** Transfer card (#174): same amount on two accounts, nothing else says they belong together. */
  _transferCardHtml() {
    const { eur, escHtml } = window._fd;
    const c = this._card;
    const dis = this._busy ? "disabled" : "";
    const from = this._acc(c.out), to = this._acc(c.in);
    const side = (b, a, role) => {
      const party = b.party ? tr(`questions.tr_${b.party_role || "party"}`, { name: b.party }) : "";
      return `<li><div class="l1"><span class="role">${escHtml([tr(role), b.date && this._fmtDay(b.date)].filter(Boolean).join(" · "))}</span><b>${b.amount > 0 ? "+" : ""}${escHtml(eur(b.amount))}</b></div>
    <div class="an">${escHtml(a.title)}</div>${this._acctLine(a.color, [a.owner, a.bank])}
    ${party ? `<div class="l2">${escHtml(party)}</div>` : ""}<div class="l2${b.description ? "" : " none"}">${escHtml(b.description || tr("questions.no_text"))}</div></li>`;
    };
    const prompt = from.title === to.title ? tr("questions.tr_prompt_same") : tr("questions.tr_prompt", { from: from.title, to: to.title });
    const gap = this._trGap(c);
    const answer = (choice, key) => `<button class="cat two tap" data-rf="${choice}" ${dis}><span>${escHtml(tr(key))}<small>${escHtml(tr(`${key}_sub`))}</small></span></button>`;
    return `<div class="card enter" id="card">
  <div class="cnt">${tr("questions.card_of", { n: this._i + 1, m: this._q.length })}</div>
  <h3 class="merchant">${tr("questions.tr_title")}</h3>
  <ul class="bk trs">${side(c.out, from, "questions.tr_from")}${side(c.in, to, "questions.tr_to")}</ul>
  ${gap ? `<div class="hist">${escHtml(gap)}</div>` : ""}
  <div class="prompt" id="trq">${escHtml(prompt)}</div>
  <div class="cats" role="group" aria-labelledby="trq">${answer("confirm", "questions.tr_confirm")}
  ${answer("no", "questions.tr_no")}</div>
  ${this._msg ? `<div class="msg" role="alert">${escHtml(this._msg)}</div>` : ""}
  ${this._footHtml()}
</div>`;
  }

  _cardHtml() {
    const { eur, escHtml, CAT_LABELS } = window._fd;
    const c = this._card;
    if (c.kind === "refund") return this._refundCardHtml();
    if (c.kind === "transfer") return this._transferCardHtml();
    if (c.type === "contract" || c.type === "price") return this._contractCardHtml(c);
    const cats = this._cats(c);
    const people = this._persons;
    const owners = [...people, "shared"]; // anything else shows as "like the account"
    // a merchant card always stands for expenses (its total is the amount spent)
    const rest = Object.keys(CAT_LABELS).filter((k) => k !== "other" && k !== "transfers" && !k.startsWith("income"));
    return `<div class="card enter" id="card">
  <div class="cnt">${tr("questions.card_of", { n: this._i + 1, m: this._q.length })}</div>
  <h3 class="merchant">${escHtml(c.merchant)}</h3>
  <div class="facts"><b>${c.count === 1 ? tr("questions.booking_one") : tr("questions.bookings", { n: c.count })}</b> · ${tr("questions.total", { sum: eur(c.total) })}${c.dates && c.dates.length ? ` · ${tr("questions.dates", { dates: escHtml(this._fmtDates(c.dates)) })}` : ""}</div>
  ${this._detailsHtml(c)}
  <div class="prompt">${tr("questions.prompt")}</div>
  <div class="cats">${cats.map((k, n) => this._catBtn(k, String(n + 1))).join("")}</div>
  <button class="cat tap own" data-own="1" ${this._busy ? "disabled" : ""}>${tr("questions.own_account")}</button>
  <button class="btn ghost wide" data-act="more" aria-expanded="${this._more}">${this._more ? tr("questions.other_hide") : tr("questions.other")}</button>
  ${this._more ? `<div class="picker">${rest.map((k) => this._catBtn(k)).join("")}</div>` : ""}
  ${this._isBooking(c) ? "" : `<div class="sub">${tr("questions.reach")}</div>
  <div class="opts" role="group" aria-label="${tr("questions.reach")}">
    <button class="chip-btn" data-reach="merchant" aria-pressed="${this._reach === "merchant"}">${tr("questions.reach_merchant", { merchant: escHtml(c.merchant) })}</button>
    <button class="chip-btn" data-reach="booking" aria-pressed="${this._reach === "booking"}">${c.count > 1 ? tr("questions.reach_booking_n", { n: c.count }) : tr("questions.reach_booking")}</button>
  </div>`}
  ${people.length ? `<div class="sub">${tr("questions.owner")}</div>
  <div class="opts" role="group" aria-label="${tr("questions.owner")}">
    <button class="chip-btn" data-owner="" aria-pressed="${!owners.includes(this._owner)}">${tr("questions.owner_none")}</button>
    ${people.map((p, n) => `<button class="chip-btn" data-owner="${escHtml(p)}" aria-pressed="${this._owner === p}"><span class="pd" style="background:${PERSON_COLORS[n % PERSON_COLORS.length]}"></span>${escHtml(p)}</button>`).join("")}
    <button class="chip-btn" data-owner="shared" aria-pressed="${this._owner === "shared"}"><span class="pd" style="background:var(--fd-household)"></span>${tr("questions.owner_shared")}</button>
  </div>` : ""}
  ${this._msg ? `<div class="msg" role="alert">${escHtml(this._msg)}</div>` : ""}
  ${this._footHtml()}
</div>`;
  }

  _doneHtml() {
    return `<div class="card center"><div class="big" aria-hidden="true">✓</div><h3>${tr("questions.done_title")}</h3><p>${tr("questions.done_body")}</p>
<button class="btn" data-act="close">${tr("questions.back")}</button></div>`;
  }

  _celebrateHtml() {
    const week = this._celebrate === "week";
    const pieces = Array.from({ length: 36 }, (_, k) =>
      `<span class="confetti" style="left:${(k * 37) % 100}%;background:var(--fd-${CONFETTI[k % CONFETTI.length]});animation-duration:calc(var(--fd-dur-confetti) * ${(1 + (k % 5) * 0.18).toFixed(2)});animation-delay:calc(var(--fd-dur-fast) * ${k % 7})"></span>`).join("");
    const more = this._i < this._q.length && !week;
    return `<div class="scrim celebrate${this._celebrated ? " still" : ""}" role="dialog" aria-modal="true" aria-label="${tr(week ? "questions.done_week" : "questions.point_title")}">${pieces}
<div class="center"><span class="star" aria-hidden="true">${week ? "🎉" : "★"}</span>
<h3>${tr(week ? "questions.done_week" : "questions.point_title")}</h3>
<p>${week ? tr("questions.done_week_body", { n: this._session }) : tr("questions.point_body")}</p>
<button class="btn" data-act="${more ? "continue" : "close"}" id="celebrateBtn">${more ? tr("questions.continue") : tr("questions.back")}</button></div></div>`;
  }

  _tabsHtml() {
    const b = (id, key) => `<button data-tab="${id}" aria-pressed="${this._tab === id}">${tr(key)}</button>`;
    return `<div class="seg tabs" role="group">${b("open", "questions.tab_open")}${b("history", "questions.tab_history")}</div>`;
  }

  async _openHistory() {
    this._tab = "history";
    this._render();
    try {
      this._hist = await this._hass.callApi("GET", `${DOMAIN}/questions/history`);
    } catch (e) {
      console.warn("fd-questions: history failed:", e);
      this._hist = { error: true };
    }
    if (this._tab === "history") this._render();
  }

  /** "Verlauf": every learned merchant, newest first, filterable by who assigned it. */
  _historyHtml() {
    const { escHtml, CAT_LABELS } = window._fd;
    const h = this._hist;
    if (!h) return window._fd.skeleton(tr("home.loading"), "sl");
    if (h.error) return `<div class="card center"><p>${tr("questions.load_error")}</p><button class="btn" data-act="history">${tr("questions.retry")}</button></div>`;
    if (!h.total && !h.bookings) return `<div class="card center"><p>${tr("questions.hist_empty")}</p></div>`;
    const f = this._hfilter;
    const items = (h.items || []).filter((i) => f === "all" || i.source === f);
    const fb = (id, key) => `<button class="chip-btn" data-hfilter="${id}" aria-pressed="${f === id}">${tr(key)}</button>`;
    const row = (i) => `<div class="hrow"><span class="src ${i.source}">${tr(i.source === "ai" ? "questions.hist_src_ai" : "questions.hist_src_user")}</span>
  <span class="m">${escHtml(i.merchant)}${i.owner ? `<small>${escHtml(i.owner === "shared" ? tr("questions.owner_shared") : i.owner)}</small>` : ""}</span>
  <span class="ch">${escHtml(CAT_LABELS[i.category] || i.category || "")}</span></div>`;
    const head = items.slice(0, 40).map(row).join("");
    const rest = items.length > 40 ? `<details><summary>${tr("questions.hist_more", { n: items.length - 40 })}</summary>${items.slice(40).map(row).join("")}</details>` : "";
    return `<p class="hsay">${escHtml(tr("questions.hist_say", { n: h.total, user: h.by_user, ai: h.by_ai, b: h.bookings }))}</p>
<div class="opts tabs" role="group" aria-label="${tr("questions.tab_history")}">${fb("all", "questions.hist_all")}${fb("user", "questions.hist_user")}${fb("ai", "questions.hist_ai")}</div>
<div class="card hlist">${head || `<p class="hsay">${tr("questions.hist_empty")}</p>`}${rest}</div>`;
  }

  _render() {
    let body;
    if (this._state === "loading") body = window._fd.skeleton(tr("home.loading"), "sml");
    else if (this._state === "denied") body = `<div class="card center"><p>${tr("questions.denied")}</p><button class="btn" data-act="close">${tr("questions.back")}</button></div>`;
    else if (this._state === "error") body = `<div class="card center"><p>${tr("questions.load_error")}</p><button class="btn" data-act="retry">${tr("questions.retry")}</button></div>`;
    else if (this._tab === "history") body = this._historyHtml();
    else if (!this._card) body = this._doneHtml();
    else body = this._progressHtml() + `<div class="stage">${this._cardHtml()}</div>`;
    if (this._state === "ready") body = this._tabsHtml() + body;
    const desk = this._state === "ready" && this._tab === "open" ? `<div class="desk"><button class="btn ghost" data-act="all">${tr("questions.all")}</button></div>` : "";
    this.shadowRoot.innerHTML = `<style>${window._fd.SHARED_CSS}${CSS}</style>
<div class="root">
  <fd-subpage-header title="${window._fd.escHtml(tr("questions.title"))}"></fd-subpage-header>
  <div class="col">${body}${desk}</div>
</div>${this._celebrate ? this._celebrateHtml() : ""}`;
    this._wire();
    window._fd.playFills(this.shadowRoot, this._fills);
    this._celebrated = !!this._celebrate; // the party starts once, a repaint does not restart it
    if (this._celebrate) this.shadowRoot.getElementById("celebrateBtn")?.focus();
  }

  _wire() {
    const sh = this.shadowRoot;
    if (this._wired) { this._wireCard(); return; }
    this._wired = true;
    sh.addEventListener("click", (e) => {
      const t = e.target.closest("button");
      if (!t || t.disabled) return;
      if (t.dataset.own) { if (!this._isBooking(this._card)) this._reach = "merchant"; return this._answer("transfers"); }
      if (t.dataset.cat) return this._answer(t.dataset.cat);
      if (t.dataset.rfpick) {
        if (this._rfPick.has(t.dataset.rfpick)) this._rfPick.delete(t.dataset.rfpick); else this._rfPick.add(t.dataset.rfpick);
        return this._keepRender();
      }
      if (t.dataset.rf) {
        switch (t.dataset.rf) {
          case "confirm": return this._answer(null, { choice: "confirm" });
          case "no": return this._answer(null, { choice: "no" });
          case "other": this._rfOther = true; return this._keepRender();
          case "back": this._rfOther = false; return this._keepRender();
          case "send": return this._answer(null, { choice: "other", expenses: [...this._rfPick] });
        }
        return undefined;
      }
      if (t.dataset.ans) return this._answer(t.dataset.ans);
      if (t.dataset.reach) { this._reach = t.dataset.reach; return this._keepRender(); }
      if (t.dataset.owner !== undefined) { this._owner = t.dataset.owner; this._ownerTouched = true; return this._keepRender(); }
      if (t.dataset.tab) {
        if (t.dataset.tab === "history") return this._openHistory();
        this._tab = "open";
        return this._keepRender();
      }
      if (t.dataset.hfilter) { this._hfilter = t.dataset.hfilter; return this._render(); }
      switch (t.dataset.act) {
        case "more": this._more = !this._more; return this._keepRender();
        case "details": this._details = !this._details; return this._keepRender();
        case "skip": return this._skip();
        case "close": return this._close();
        case "retry": return this.load();
        case "history": return this._openHistory();
        case "all": return this.dispatchEvent(new CustomEvent("fd-questions-all", { bubbles: true, composed: true }));
        case "continue": return this._endCelebration();
      }
    });
    this._wireCard();
  }

  _wireCard() {
    const card = this.shadowRoot.getElementById("card");
    if (!card) return;
    const q = this.shadowRoot.getElementById("rfq");
    if (q) q.oninput = () => this._rfTyped(q.value);
    let x0 = null, dx = 0;
    card.onpointerdown = (e) => { if (e.target.closest("button, input")) return; x0 = e.clientX; dx = 0; };
    card.onpointermove = (e) => {
      if (x0 === null) return;
      dx = e.clientX - x0;
      if (Math.abs(dx) > 8) { card.style.transition = "none"; card.style.transform = `translateX(${dx}px) rotate(${dx / 40}deg)`; }
    };
    const end = () => {
      if (x0 === null) return;
      x0 = null;
      card.style.transition = "";
      if (Math.abs(dx) > 90 && this._q.length > 1) this._skip();
      else card.style.transform = "";
    };
    card.onpointerup = end;
    card.onpointercancel = end;
  }

  /** Re-render without replaying the entrance animation. */
  _keepRender() {
    const sh = this.shadowRoot;
    const keep = window._fd.focusKey(sh, FOCUS_ATTRS);
    this._render();
    sh.getElementById("card")?.classList.remove("enter");
    if (keep && !sh.activeElement) window._fd.restoreFocus(sh, keep);
  }

  _key(e) {
    if (this._celebrate) {
      const box = this.shadowRoot.querySelector(".celebrate");
      if (e.key === "Escape") {
        // Esc closes the overlay the way its button does; it must not reach the
        // panel and leave the questions page.
        e.preventDefault();
        e.stopPropagation();
        const btn = this.shadowRoot.getElementById("celebrateBtn");
        if (btn && btn.dataset.act === "continue") this._endCelebration();
        else this._close();
        return;
      }
      window._fd.trapTab(e, box);
      return;
    }
    if (this._state !== "ready" || this._tab !== "open" || !this._card || this._celebrate || this._busy) return;
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    const n = parseInt(e.key, 10);
    const c = this._card;
    if (c.kind === "refund" || c.kind === "transfer") return; // these answer by their own buttons
    const cats = c.type === "contract" || c.type === "price" ? this._contractOptions(c).map((o) => o[0]) : this._cats(c);
    if (n >= 1 && n <= cats.length) { e.preventDefault(); this._answer(cats[n - 1]); }
  }

  _endCelebration() {
    const layer = this.shadowRoot.querySelector(".celebrate:not(.leaving)");
    this._celebrate = null;
    this._render();
    window._fd.leaveLayer(layer, this.shadowRoot);
  }

  _close() {
    this._celebrate = null;
    this.dispatchEvent(new CustomEvent("fd-questions-close", { bubbles: true, composed: true }));
  }

  _skip() {
    const card = this.shadowRoot.getElementById("card");
    const go = () => {
      const [c] = this._q.splice(this._i, 1);
      this._q.push(c);
      this._resetCard();
      this._render();
    };
    if (card) { card.classList.add("leave"); this._skipTimer = setTimeout(go, 220); } else go();
  }

  _errText(e) {
    const code = e && ((e.body && e.body.error) || e.error);
    const map = { unavailable: "questions.err_unavailable", admin_required: "questions.err_admin", storage_read_only: "questions.err_read_only" };
    return tr(map[code] || "questions.err");
  }

  /** Take an answered card out, by id: a reload may have replaced the list meanwhile. */
  _drop(c) {
    const at = this._q.findIndex((q) => q.id === c.id);
    if (at >= 0) this._q.splice(at, 1);
    if (this._i >= this._q.length) this._i = 0;
  }

  async _answer(category, refundAnswer) {
    const c = this._card;
    if (!c || this._busy) return;
    this._busy = true;
    this._msg = "";
    this._keepRender();
    let body;
    if (refundAnswer) body = { id: c.id, ...refundAnswer };
    else if (c.type === "contract" || c.type === "price") body = { id: c.id, type: c.type, answer: category };
    else {
      body = { id: c.id, category, reach: this._reach };
      // Only a picked owner is sent: an untouched card keeps an earlier owner
      // correction (booking and merchant reach alike); a click on "like the
      // account" sends "" and clears it.
      if (this._ownerTouched) body.owner = this._owner;
      // "only these bookings": exactly the ones the card counts
      if (this._reach === "booking") body.bookings = c.booking_refs;
    }
    try {
      const r = await this._hass.callApi("POST", `${DOMAIN}/questions/answer`, body);
      this._meta.answered_total = r.answered_total ?? this._meta.answered_total + 1;
      this._meta.week_answered = r.week_answered ?? this._meta.week_answered + 1;
      if (r.point_awarded) this._meta.points += 1;
      this._session += 1;
      this._drop(c);
      this._resetCard();
      this._busy = false;
      if (r.point_awarded) this._celebrate = "point";
      if (!this._q.length) this._celebrate = "week";
      this._render();
    } catch (e) {
      this._busy = false;
      const code = e && ((e.body && e.body.error) || e.error);
      if (code === "unknown_question") {
        // Already settled elsewhere: drop the card silently, no dead end.
        this._drop(c);
        this._resetCard();
      } else {
        this._msg = this._errText(e);
      }
      this._keepRender();
    }
  }
}

window._fd.defineOnce("fd-questions", FdQuestions);
