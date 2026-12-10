/**
 * Finance Dashboard — Sidebar Panel Shell
 *
 * One screen, no tab bar (docs/dev/ui-concept-gap.md § 1.1): the shell hosts
 * fd-home (horizon segment on top, Person ⇄ Haushalt pill at the bottom) and a
 * subpage router. Everything else opens as a full-screen subpage via the
 * bubbling `fd-navigate {target}` event:
 *
 *   freshness     Datenstand (fd-freshness): bank connections, import log,
 *                 "Neu importieren", "Aktualisieren", validity check
 *   settings      Einstellungen (<fd-settings mode="page" section=…>)
 *   transactions  Transaktionen (fd-transactions, desktop entry from Datenstand)
 *   questions     Fragen (fd-questions, star in the Start top bar)
 *   contracts     Verträge (fd-contracts)
 *   benchmark     Vergleich (fd-benchmark), reachable only from Haushalt -> Jahr
 *   review        Abgleich (fd-review), from Einstellungen -> Abgleich
 *   plan          Haushaltsplan (fd-budget-plan)
 *   setup         the guided setup wizard (fd-setup, its own full-screen layer)
 *   back          closes the open subpage (fd-subpage-header's back button)
 *
 * Subpages the shell frames itself (freshness, settings) get
 * <fd-subpage-header title=…>; transactions, questions, contracts, benchmark
 * and the budget plan draw that header inside their own component. Browser back closes a
 * subpage (history entry with #sub=<target>).
 *
 * Bank calls: opening the panel never fetches from the bank. The only live
 * fetch is the Datenstand button "Neu importieren", which this shell turns
 * into POST finance_dashboard/refresh with {"trigger":"user_import"} (the
 * backend refuses a bare POST and derives the PSU headers from this very
 * request, so the call is attended). "Aktualisieren" is POST /reprocess:
 * stored raw data only, never a bank call.
 *
 * Data: every component reads the cache-only HTTP API itself; the shell reads
 * no sensor attributes. Toasts from any component land in the shell's toast host.
 *
 * See docs/ARCHITECTURE-FRONTEND.md for the full architecture.
 */

// One kit, two shells: load the shared components before defining the shell.
// Same ?v= query as this module, so the kit instance is shared and cache-busted.
await import(new URL("finance-dashboard-kit.js" + new URL(import.meta.url).search, import.meta.url).href);

const DOMAIN = "finance_dashboard";
// The module URL carries ?v=<VERSION> (panel.py), so the footer needs no API call.
const VERSION = new URL(import.meta.url).searchParams.get("v") || "";
// HACS routes a repository page by its GitHub repository id (JerryT2T/homeassistant-finance).
const HACS_REPO_PATH = "/hacs/repository/1190753760";

/** Subpage targets: element tag, title key, and whether the shell draws the header. */
const SUBPAGES = {
  freshness: { tag: "fd-freshness", title: "sub.freshness", header: true },
  settings: { tag: "fd-settings", title: "sub.settings", header: true },
  transactions: { tag: "fd-transactions", title: "sub.transactions", header: false },
  questions: { tag: "fd-questions", title: "sub.questions", header: false },
  contracts: { tag: "fd-contracts", title: "sub.contracts", header: false },
  benchmark: { tag: "fd-benchmark", title: "sub.benchmark", header: false },
  review: { tag: "fd-review", title: "sub.review", header: false },
  plan: { tag: "fd-budget-plan", title: "sub.plan", header: false },
};

// Following a running import: cache-only status reads, never a bank call.
const IMPORT_POLL_MS = 3000;
const IMPORT_POLL_FIRST_MS = 1000;   // the first few: most imports take seconds
const IMPORT_POLL_MAX_MS = 20 * 60000;
const IMPORT_POLL_FAILS = 10;        // status unreachable this often in a row: give up

/** Subpages that read sample data themselves (?demo=1) while the demo is on. */
const DEMO_AWARE = new Set(["freshness", "benchmark", "review"]);

// What identifies a layer's opener once a reload re-rendered its container
// (window._fd.keyOf): Start's data-act, Settings' data-adv, the subpages' data-act.
const OPENER_ATTRS = ["data-act+data-section", "data-act+data-target", "data-act", "data-adv"];

class FinanceDashboardPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._hass = null;
    this._rendered = false;
    this._sub = null;       // open subpage target or null
    this._subEl = null;     // its body element
    this._subPath = "";     // the path it was opened on
    this._leaveConfirmed = false; // one-shot: _back() asked already
    this._importing = false;
    this._importRun = 0;    // bumped on disconnect: ends the status polling
    this._reprocessing = false;
    this._demo = false;
    this._demoServer = false; // true: the system-wide demo (entry option), else a view-only demo
    this._toastTimer = null;
    this._onPop = () => this._syncFromLocation();
    // The top-level kit import delays customElements.define, so HA can create
    // the element and assign hass/narrow/route/panel before this class exists.
    // Those land as own properties that shadow the setters - the panel would
    // stay blank forever. Re-assign them through the class.
    for (const prop of ["hass", "narrow", "route", "panel"]) {
      if (Object.prototype.hasOwnProperty.call(this, prop)) {
        const value = this[prop];
        delete this[prop];
        this[prop] = value;
      }
    }
  }

  connectedCallback() {
    window.addEventListener("popstate", this._onPop);
    if (this._rendered) this._loadDemoState(); // re-attached: picks up a running import
  }

  disconnectedCallback() {
    window.removeEventListener("popstate", this._onPop);
    this._importRun++;
    this._importing = false;
    if (this._rendered) this._syncBusy();
  }

  set hass(hass) {
    this._hass = hass;
    // Expose hass for i18n language detection
    if (window._fd) window._fd._hass = hass;
    if (!this._rendered) {
      if (!this._rendering) {
        this._rendering = true;
        // Load the user's locale first so the very first render is translated.
        window._fd.t("panel.loading").finally(() => {
          this._render();
          this._rendered = true;
          this._dismissSetupNotification(this._hass);
          this.hass = this._hass;
          this._syncFromLocation();
          this._loadDemoState();
        });
      }
      return;
    }
    this._syncMenu();
    const home = this.shadowRoot.querySelector("fd-home");
    if (home) home.hass = hass;
    if (this._subEl && "hass" in this._subEl) this._subEl.hass = hass;
  }

  set narrow(value) {
    this._narrow = !!value;
    this._syncMenu();
  }

  get narrow() {
    return this._narrow;
  }

  /** HA hides its sidebar on narrow screens; the menu button sits in fd-home's top bar (slot "menu"). */
  _syncMenu() {
    const menu = this.shadowRoot && this.shadowRoot.getElementById("menu");
    if (!menu) return;
    menu.hass = this._hass;
    menu.narrow = this._narrow;
    menu.hidden = !this._narrow;
  }

  _dismissSetupNotification(hass) {
    if (!hass) return;
    hass.callService("persistent_notification", "dismiss", {
      notification_id: "fd_setup_complete",
    }).catch(() => {
      // Notification may not exist - silently ignore
    });
  }

  _render() {
    const { tSync, SHARED_CSS } = window._fd;
    this.shadowRoot.innerHTML = `
<style>
${SHARED_CSS}
:host {
  display: block;
  background: var(--fd-page);
  color: var(--fd-t1);
  min-height: 100vh;
}
.fd { box-sizing: border-box; max-width: 1200px; min-width: 0; margin: 0 auto; padding: 16px 24px 24px; }
@media (max-width: 519px) { .fd { padding: 4px 8px 16px; } }
/* Subpages have no bottom pill: the toast sits at the bottom edge there (#154). */
:host([sub]) { --fd-nav-h: 0px; }
#menu { display: block; color: var(--fd-t1); }
#viewSub { min-width: 0; }
/* A subpage fades up on a user's open (#152) instead of a hard cut. */
#viewSub.enter { animation: fd-sub-in var(--fd-dur) var(--fd-ease); }
@keyframes fd-sub-in { from { opacity: 0; transform: translateY(12px); } }
/* ... and fades out over Start, which is there at once (_closeSub): a picture, nothing to click. */
#viewSub.leave { position: fixed; bottom: 0; z-index: 40; overflow: hidden; background: var(--fd-page); pointer-events: none; animation: fd-out var(--fd-dur-fast) var(--fd-ease) forwards; }
/* Full-screen layers fade; the categorise dialog is a scrim with a box like every other dialog. */
fd-setup, fd-plan-wizard { animation: fd-fade var(--fd-dur) var(--fd-ease); }
:is(fd-setup, fd-plan-wizard).leaving { animation: fd-out var(--fd-dur-fast) var(--fd-ease) forwards; }
.scrim { position: fixed; inset: 0; z-index: 60; display: flex; align-items: center; justify-content: center; padding: 12px; background: var(--fd-scrim); }
.scrim > .dlg { width: min(720px, 100%); max-height: 90dvh; overflow: auto; border-radius: var(--fd-r-lg); background: var(--fd-card); }
.dlg > .btn { display: flex; margin: 8px 8px 0 auto; }
/* Reserve the body's height so the loading -> content swap does not shift the page. */
.subbody { min-width: 0; min-height: 60vh; }
/* Store link: a quiet footer for desktop pointers only - a phone never sees it. */
.foot { display: none; margin-top: 48px; text-align: right; font-size: var(--fd-fs-cap); color: var(--fd-t2); }
.foot a { color: var(--fd-t2); font-weight: 400; text-decoration: none; }
@media (hover: hover) and (pointer: fine) and (min-width: 900px) { .foot { display: block; } }
/* Toast host: one for the whole panel, above the bottom pill. */
.toast { position: fixed; left: 50%; bottom: calc(max(12px, env(safe-area-inset-bottom)) + var(--fd-nav-h) + 16px); z-index: 70;
  box-sizing: border-box; max-width: min(480px, calc(100vw - 24px)); padding: 10px 16px;
  border: 1px solid var(--fd-line); border-left: 4px solid var(--fd-a500); border-radius: var(--fd-r-md);
  background: var(--fd-card); color: var(--fd-t1); box-shadow: var(--fd-sh2); font-size: var(--fd-fs-body);
  overflow-wrap: anywhere; opacity: 0; visibility: hidden; transform: translate(-50%, 8px);
  transition: opacity var(--fd-dur) var(--fd-ease), transform var(--fd-dur) var(--fd-ease), visibility var(--fd-dur); }
.toast.show { opacity: 1; visibility: visible; transform: translate(-50%, 0); }
.toast.success { border-left-color: var(--fd-ok); }
.toast.warn { border-left-color: var(--fd-attn); }
.toast.error { border-left-color: var(--fd-danger); }
/* Demo marker: stays visible on every view while sample data is shown. */
.demo { display: flex; align-items: center; flex-wrap: wrap; gap: 8px 12px; margin: 0 0 12px; padding: 8px 12px;
  border: 1px solid var(--fd-a100); border-left: 4px solid var(--fd-attn); border-radius: var(--fd-r-md);
  background: var(--fd-a50); color: var(--fd-t1); font-size: var(--fd-fs-cap); }
.demo b { font-weight: 600; }
.demo span { flex: 1 1 200px; min-width: 0; color: var(--fd-t2); }
</style>
<div class="fd">
  <div class="demo" id="demoBar" role="status" hidden><b>${tSync("shell.demo.badge")}</b><span>${tSync("shell.demo.body")}</span><button type="button" class="btn ghost sm" id="demoStop">${tSync("shell.demo.stop")}</button></div>
  <div id="viewHome"><fd-home><ha-menu-button id="menu" slot="menu" hidden></ha-menu-button></fd-home></div>
  <div id="viewSub" role="region" hidden></div>
  <div class="foot">Finance ${VERSION ? `v${VERSION} · ` : ""}<a class="lnk" id="storeLink" href="${HACS_REPO_PATH}" data-tip="${tSync("panel.footer.store_title")}">${tSync("panel.footer.store")}</a></div>
</div>
<div class="toast" id="toast" role="status" aria-live="polite"></div>`;

    const sh = this.shadowRoot;
    this._syncMenu();
    sh.getElementById("storeLink").addEventListener("click", (e) => window._fd.navigate(HACS_REPO_PATH, e));
    sh.getElementById("demoStop").addEventListener("click", () => this._toggleDemo());

    sh.addEventListener("fd-navigate", (e) => {
      const d = e.detail || {};
      if (d.target === "back" || d.target === "settings-closed") this._back();
      else if (d.target === "setup") this._openSetup();
      else if (d.target === "plan-wizard") this._openPlanWizard();
      else if (SUBPAGES[d.target]) {
        if (d.target !== this._sub && !this._leaveSettingsOk()) return;
        this._openSub(d.target, d, true);
      }
    });
    // Legacy close events of components that predate fd-subpage-header.
    sh.addEventListener("fd-questions-close", () => this._back());
    sh.addEventListener("fd-freshness-back", () => this._back());
    sh.addEventListener("fd-categorize-requested", () => this._openSub("questions", {}, true));
    sh.addEventListener("fd-questions-all", () => this._openCategorize());
    sh.addEventListener("fd-open-setup", () => this._openSetup());
    sh.addEventListener("fd-open-plan-wizard", () => this._openPlanWizard());

    // Datenstand actions (admin): the shell performs both calls.
    sh.addEventListener("fd-refresh-requested", () => this._import());
    sh.addEventListener("fd-reprocess-requested", () => this._reprocess());

    sh.addEventListener("fd-toast", (e) => {
      const d = e.detail || {};
      this._toast(d.message || "", d.type || "info");
    });
    for (const ev of ["fd-assignments-saved", "fd-settings-saved", "fd-pots-changed"]) {
      sh.addEventListener(ev, () => {
        // Persons may have been added or renamed: owner chips read them again.
        if (ev !== "fd-pots-changed") window._fd.invalidatePersons?.();
        sh.querySelector("fd-home")?.reload?.();
      });
    }
    // A plan position was edited in fd-budget-plan: which position a booking matches
    // (and so whose it is) may have moved, so the actuals are read again (cache read).
    sh.addEventListener("fd-plan-changed", () => {
      if (this._sub === "plan" && this._subEl) this._feedPlanActuals(this._subEl);
    });
    sh.addEventListener("fd-demo-toggle", () => this._toggleDemo());
    sh.getElementById("viewSub").addEventListener("animationend", (e) => {
      if (e.animationName === "fd-out") this._endLeave();
    });
    sh.getElementById("viewSub").addEventListener("keydown", (e) => {
      if (e.key !== "Escape" || e.defaultPrevented) return;
      if (e.ctrlKey || e.metaKey || e.altKey || e.shiftKey) return;
      // Esc in a field clears or leaves the field (search, nickname, API key):
      // it must not close the page and drop what was typed.
      if (window._fd.isTextTarget(e)) return;
      e.preventDefault();
      this._back();
    });
  }

  // ---- subpage router ---------------------------------------------------

  /** Open a subpage (target from SUBPAGES). push=false when restoring from the URL. */
  _openSub(target, detail, push) {
    const cfg = SUBPAGES[target];
    if (!cfg || !this._hass) return;
    const sh = this.shadowRoot;
    const { tSync } = window._fd;
    const host = sh.getElementById("viewSub");
    this._endLeave(); // the last subpage may still be fading out
    // Leaving Start: remember where it was scrolled, _closeSub() returns there (#152).
    if (!this._sub) this._homeScroll = window.scrollY || 0;
    const fresh = this._sub !== target || !this._subEl;
    if (fresh) {
      host.innerHTML = "";
      if (cfg.header) {
        const hd = document.createElement("fd-subpage-header");
        hd.setAttribute("title", tSync(cfg.title));
        host.append(hd);
      }
      const el = document.createElement(cfg.tag);
      if (target === "settings") {
        el.setAttribute("mode", "page");
        if (detail && detail.section) el.setAttribute("section", detail.section);
      }
      // A link that opens the contracts pre-filtered (Start's year card: its owner).
      if (target === "contracts" && detail && detail.filter) el.initialSpec = detail.filter;
      el.classList.add("subbody");
      if (DEMO_AWARE.has(target) || target === "settings") el.demo = this._demo;
      el.hass = this._hass;
      host.append(el);
      this._subEl = el;
      this._syncBusy(); // Datenstand opened during an import shows it running
      if (target === "plan") this._feedPlanActuals(el);
    } else if (target === "settings" && detail && detail.section) {
      this._subEl.setAttribute("section", detail.section);
    } else {
      if (target === "contracts" && detail && detail.filter) this._subEl.initialSpec = detail.filter;
      this._reloadSub();
    }
    this._sub = target;
    this._subPath = location.pathname;
    sh.getElementById("viewHome").hidden = true;
    host.hidden = false;
    this.toggleAttribute("sub", true);
    // The page that is already open has its entry: a second one would make back do nothing.
    if (push && fresh) {
      try { history.pushState({ fdSub: target }, "", `${location.pathname}${location.search}#sub=${target}`); }
      catch (_) { /* sandboxed iframe: the in-page back button still works */ }
    }
    window.scrollTo?.({ top: 0 });
    if (push && fresh) {
      host.classList.remove("enter");
      void host.offsetWidth; // restart the animation when one subpage replaces another
      host.classList.add("enter");
      host.addEventListener("animationend", () => host.classList.remove("enter"), { once: true });
    }
    // Land on the page title, not the back button: focusing the button on
    // load showed its ring and the "Zurück (Esc)" tooltip (#183).
    requestAnimationFrame(() => this._focusTitle());
  }

  /** Focus the visible page's title: the open subpage's, else the start page's. */
  _focusTitle() {
    const sub = this._sub ? this.shadowRoot.getElementById("viewSub") : null;
    if (sub) {
      const hd = sub.querySelector("fd-subpage-header")
        || this._subEl?.shadowRoot?.querySelector("fd-subpage-header");
      if (hd?.focusTitle) { hd.focusTitle(); return; }
    }
    const owner = sub ? this._subEl : this.shadowRoot.querySelector("fd-home");
    const h = owner?.shadowRoot?.querySelector("h1, h2");
    if (h) {
      if (!h.hasAttribute("tabindex")) h.setAttribute("tabindex", "-1");
      h.focus?.({ preventScroll: true });
    }
  }

  /** The control that is opening a layer: the node, its root and a key for its replacement. */
  _opener() {
    const el = window._fd.deepActive();
    if (!el || el === document.body) return null;
    const root = el.getRootNode ? el.getRootNode() : null;
    return { el, root, key: window._fd.keyOf(el, OPENER_ATTRS) };
  }

  /**
   * Give focus back to the control that opened a layer; the page title when it
   * is gone. Closing a layer starts reloads that re-render the opener's
   * container, so this runs again once `settled` (those reloads) resolves and
   * then finds the opener's replacement by its key. A user who moved focus in
   * the meantime keeps it.
   */
  _returnFocus(opener, settled) {
    const placed = this._focusOpener(opener);
    if (!settled) return;
    Promise.resolve(settled).catch(() => {}).then(() => {
      const now = window._fd.deepActive();
      const lost = !now || now === document.body || !now.isConnected;
      if (!lost && now !== placed) return; // the user moved on
      if (opener && now === opener.el) return;
      this._focusOpener(opener);
    });
  }

  /** Focus the opener (or its re-rendered replacement), else the page title; returns what got focus. */
  _focusOpener(opener) {
    const ok = (el) => el && el.isConnected && typeof el.focus === "function" && !el.disabled;
    let el = opener ? opener.el : null;
    if (!ok(el) && opener && opener.key && opener.root && opener.root.querySelector) {
      try { el = opener.root.querySelector(opener.key); } catch (_) { el = null; }
    }
    if (ok(el)) {
      el.focus({ preventScroll: true });
      if (window._fd.deepActive() === el) return el;
    }
    this._focusTitle();
    return window._fd.deepActive();
  }

  /** Re-read the open subpage (after a wizard, a dialog or the same target again); resolves once it has painted. */
  _reloadSub() {
    const el = this._subEl;
    if (!el) return Promise.resolve();
    const done = [el.reload?.()];
    if (this._sub === "plan") done.push(this._feedPlanActuals(el));
    return Promise.allSettled(done);
  }

  _closeSub() {
    const sh = this.shadowRoot;
    if (!this._sub) return;
    this._sub = null;
    this._subEl = null;
    const host = sh.getElementById("viewSub");
    host.classList.remove("enter");
    // Measured while it still stands in the page: it fades from where it was (#152).
    const box = window._fd.calm() ? null : host.getBoundingClientRect();
    this.toggleAttribute("sub", false);
    sh.getElementById("viewHome").hidden = false;
    if (box) {
      host.inert = true;
      host.setAttribute("aria-hidden", "true");
      host.style.cssText = `top:${box.top}px;left:${box.left}px;width:${box.width}px`;
      host.classList.add("leave");
      this._leaveTimer = setTimeout(() => this._endLeave(), 400); // a hidden tab never ends an animation
    } else {
      this._clearSub();
    }
    sh.querySelector("fd-home")?.reload?.();
    // Back to where Start was scrolled: at once, and again once it has painted (#152).
    const y = this._homeScroll || 0;
    this._homeScroll = 0;
    window.scrollTo?.({ top: y });
    if (y) requestAnimationFrame(() => requestAnimationFrame(() => { if (!this._sub) window.scrollTo?.({ top: y }); }));
  }

  /** The closed subpage has faded out, or is needed again before that. */
  _endLeave() {
    const host = this.shadowRoot.getElementById("viewSub");
    if (!host.classList.contains("leave")) return;
    clearTimeout(this._leaveTimer);
    host.classList.remove("leave");
    host.removeAttribute("style");
    host.removeAttribute("aria-hidden");
    host.inert = false;
    this._clearSub();
  }

  _clearSub() {
    const host = this.shadowRoot.getElementById("viewSub");
    host.innerHTML = "";
    host.hidden = true;
  }

  /**
   * fd-budget-plan compares the plan with what was booked. Its actuals used to
   * come from the retired sensor tree (window._fd._actual); now they come from
   * GET /household_summary (cache read), mapped onto the shape it reads:
   * {summary:{totalExpenses, fixedCosts, variableCosts, categories{cat: bank sign}},
   *  household:{total_shared_costs, members[{person, individual_costs}]}}.
   */
  async _feedPlanActuals(el) {
    let s = null;
    try { s = await this._hass.callApi("GET", `${DOMAIN}/household_summary?cycle=current`); } catch (_) { return; }
    if (!s || this._subEl !== el) return;
    const categories = {};
    for (const o of s.owners || []) {
      for (const c of o.categories || []) categories[c.category] = (categories[c.category] || 0) - (c.amount || 0);
    }
    const owners = s.owners || [];
    const shared = owners.find((o) => o.kind === "shared");
    el.data = {
      summary: {
        totalExpenses: s.expenses || 0,
        fixedCosts: s.fixed || 0,
        variableCosts: s.variable || 0,
        categories,
      },
      household: {
        total_shared_costs: shared ? shared.expenses || 0 : 0,
        members: owners.filter((o) => o.kind === "person").map((o) => ({ person: o.owner, individual_costs: o.expenses || 0 })),
      },
    };
  }

  /** In-page back: pop our own history entry when we pushed one, else just close. */
  _back() {
    // One gesture can reach here twice (Esc on the panel and on the subpage
    // header, fd-questions re-emitting close); a second history.back() would
    // leave the panel.
    if (this._backPending) return;
    this._backPending = true;
    setTimeout(() => { this._backPending = false; }, 300);
    if (!this._leaveSettingsOk()) return;
    if (history.state && history.state.fdSub) {
      this._leaveConfirmed = true; // the popstate this causes must not ask again
      history.back();
    } else {
      this._closeSub();
      if (location.hash.startsWith("#sub=")) {
        try { history.replaceState(null, "", `${location.pathname}${location.search}`); } catch (_) { /* ignore */ }
      }
    }
  }

  /** Settings keeps edits in a draft until Save: ask before throwing it away. False = the user stays. */
  _leaveSettingsOk() {
    return !(this._sub === "settings" && this._subEl?.hasUnsaved?.())
      || window.confirm(window._fd.tSync("settings.leave_unsaved"));
  }

  /** Browser back/forward and a reload with #sub=… */
  _syncFromLocation() {
    if (!this._rendered) return;
    const confirmed = this._leaveConfirmed;
    this._leaveConfirmed = false;
    const m = /^#sub=([a-z]+)/.exec(location.hash || "");
    const target = m && SUBPAGES[m[1]] ? m[1] : null;
    // Browser or Android back: the entry is gone already, so staying puts it back.
    // On another path HA is leaving the panel; its history is not ours to change.
    if (this._sub === "settings" && target !== "settings" && !confirmed
      && location.pathname === this._subPath && !this._leaveSettingsOk()) {
      try { history.pushState({ fdSub: "settings" }, "", `${location.pathname}${location.search}#sub=settings`); } catch (_) { /* ignore */ }
      return;
    }
    // Settings is open already (an HA dialog over the panel popped its own entry):
    // opening it again would reload it and drop the draft.
    if (target === "settings" && this._sub === "settings" && this._subEl) return;
    if (target) this._openSub(target, {}, false);
    else this._closeSub();
  }

  // ---- layers -----------------------------------------------------------

  _openSetup() {
    const sh = this.shadowRoot;
    if (sh.querySelector("fd-setup:not(.leaving)") || !this._hass) return;
    if (!this._leaveSettingsOk()) return; // closing the wizard reloads Settings
    const wiz = document.createElement("fd-setup");
    wiz.hass = this._hass;
    const opener = this._opener();
    wiz.addEventListener("fd-setup-close", () => {
      if (wiz.classList.contains("leaving")) return;
      window._fd.leaveLayer(wiz);
      window._fd.invalidatePersons?.(); // the wizard can add or rename persons
      const home = sh.querySelector("fd-home");
      if (home) home._wizard = undefined;
      // Focus goes back now and again once the reloads have re-rendered the opener.
      this._returnFocus(opener, Promise.allSettled([home?.reload?.(), this._reloadSub()]));
    });
    sh.append(wiz);
    wiz.shadowRoot?.querySelector("h2, button")?.focus();
  }

  /** "Haushaltsplan erstellen": full-screen overlay like the setup; Start reloads afterwards. */
  _openPlanWizard() {
    const sh = this.shadowRoot;
    if (sh.querySelector("fd-plan-wizard:not(.leaving)") || !this._hass) return;
    const wiz = document.createElement("fd-plan-wizard");
    wiz.hass = this._hass;
    const opener = this._opener();
    wiz.addEventListener("fd-plan-wizard-close", () => {
      if (wiz.classList.contains("leaving")) return;
      window._fd.leaveLayer(wiz);
      const home = sh.querySelector("fd-home");
      this._returnFocus(opener, Promise.allSettled([home?.reload?.(), this._reloadSub()]));
    });
    sh.append(wiz);
    wiz.shadowRoot?.querySelector("h2, button")?.focus();
  }

  /** Desktop link inside the questions view: the existing categorise card in a dialog. */
  _openCategorize() {
    const sh = this.shadowRoot;
    if (sh.getElementById("catDialog") || !this._hass) return;
    const { tSync } = window._fd;
    const wrap = document.createElement("div");
    wrap.id = "catDialog";
    wrap.setAttribute("role", "dialog");
    wrap.setAttribute("aria-modal", "true");
    wrap.setAttribute("aria-label", tSync("home.categorize.title"));
    wrap.className = "scrim";
    const box = document.createElement("div");
    box.className = "dlg";
    const close = document.createElement("button");
    close.textContent = tSync("home.alert.close");
    close.type = "button";
    close.className = "btn text";
    const card = document.createElement("fd-categorize");
    card.setConfig?.({});
    card.hass = this._hass;
    const opener = this._opener();
    const done = () => { window._fd.leaveLayer(wrap); this._returnFocus(opener, this._reloadSub()); };
    close.addEventListener("click", done);
    wrap.addEventListener("click", (e) => { if (e.target === wrap) done(); });
    wrap.addEventListener("keydown", (e) => {
      if (e.key === "Escape") { e.preventDefault(); done(); return; }
      window._fd.trapTab(e, wrap); // the card's own controls count: the walk enters its shadow root
    });
    box.append(close, card);
    wrap.append(box);
    sh.append(wrap);
    close.focus();
  }

  // ---- toasts -----------------------------------------------------------

  _toast(message, type) {
    const el = this.shadowRoot.getElementById("toast");
    if (!el || !message) return;
    el.textContent = message;
    el.className = `toast ${type || "info"} show`;
    el.setAttribute("aria-live", type === "error" || type === "warn" ? "assertive" : "polite");
    clearTimeout(this._toastTimer);
    this._toastTimer = setTimeout(() => el.classList.remove("show"), type === "error" ? 6000 : 4000);
  }

  // ---- Datenstand actions -----------------------------------------------

  _syncBusy() {
    const fr = this.shadowRoot.querySelector("fd-freshness");
    if (fr) {
      fr.importing = this._importing;
      fr.reprocessing = this._reprocessing;
    }
  }

  _afterDataChange() {
    const sh = this.shadowRoot;
    sh.querySelector("fd-home")?.reload?.();
    sh.querySelector("fd-freshness")?.reload?.();
    this._loadDemoState();
  }

  /**
   * "Neu importieren": the one attended live bank fetch. The explicit trigger
   * body is required by the backend; the request itself carries the PSU
   * context, so the bank's unattended 4/day cap does not apply. The POST only
   * starts the import (or joins a running one); it is never retried.
   */
  async _import() {
    if (this._importing || this._reprocessing || !this._hass) return;
    const { tSync } = window._fd;
    if (this._demo) { this._toast(tSync("shell.toast.demo"), "info"); return; }
    this._importing = true;
    this._syncBusy();
    let failed = null;
    try {
      const resp = await this._hass.callApi("POST", `${DOMAIN}/refresh`, { trigger: "user_import" });
      if (!resp || resp.ok === false) failed = (resp && resp.reason) || "error";
    } catch (e) {
      const denied = e && (e.status_code === 403 || (e.body && e.body.error === "admin_required"));
      failed = denied ? "admin_required" : "error";
    }
    if (failed) {
      this._importing = false;
      this._syncBusy();
      this._toastImport({ reason: failed });
      this._afterDataChange();
      return;
    }
    if (this.isConnected) await this._followImport(true);
  }

  /** Keep the busy state until the running import is done, then report (`toast`) and reload. */
  async _followImport(toast) {
    const run = ++this._importRun;
    this._importing = true;
    this._syncBusy();
    const detail = await this._awaitImport(run);
    if (run !== this._importRun) return; // left the panel: _loadDemoState resumes on return
    this._importing = false;
    this._syncBusy();
    if (toast) this._toastImport(detail);
    if (detail.reason !== "running") this._afterDataChange();
  }

  /** Poll GET /refresh_status (cache only) until no import runs; resolves to a _toastImport detail. */
  async _awaitImport(run) {
    const end = Date.now() + IMPORT_POLL_MAX_MS;
    let fails = 0;
    for (let n = 0; run === this._importRun && Date.now() < end; n++) {
      await new Promise((done) => setTimeout(done, n < 5 ? IMPORT_POLL_FIRST_MS : IMPORT_POLL_MS));
      if (run !== this._importRun) break;
      let r;
      try { r = await this._hass.callApi("GET", `${DOMAIN}/refresh_status`); } catch (_) {
        if (++fails >= IMPORT_POLL_FAILS) return { reason: "error" };
        continue;
      }
      // no `import`: no manager answered (the entry is reloading), not "finished"
      if (!r || !r.import) {
        if (++fails >= IMPORT_POLL_FAILS) return { reason: "error" };
        continue;
      }
      fails = 0;
      const imp = r.import;
      // no outcome: the import ended with a Home Assistant restart; only its own
      // stats are shown, never those of an earlier run
      if (!r.is_refreshing && !imp.running) {
        return { status: imp.fresh ? r : undefined, reason: imp.outcome || "error" };
      }
    }
    return { reason: "running" };
  }

  /** " a · b" for the first import errors: {code, ...params}; a plain string is from an older version. */
  _importErrors(errors) {
    const { tSync } = window._fd;
    const texts = errors.map((e) => {
      if (!e || typeof e !== "object") return String(e || "");
      const key = `shell.err.${e.code}`;
      const s = tSync(key, e);
      return s === key ? String(e.code) : s;
    }).filter(Boolean).slice(0, 2);
    return texts.length ? ` ${texts.join(" · ")}` : "";
  }

  _toastImport(d) {
    const { tSync } = window._fd;
    const s = (d.status && d.status.stats) || {};
    const errors = Array.isArray(s.errors) ? s.errors : [];
    const reason = d.reason || s.outcome || "error";
    if (reason === "ok") {
      this._toast(tSync("shell.toast.import_ok", {
        accounts: s.accounts || 0,
        tx: s.transactions || 0,
        new: s.new || 0,
        duration: `${((s.duration_ms || 0) / 1000).toFixed(1)} s`,
      }), "success");
    } else if (reason === "partial") {
      this._toast(tSync("shell.toast.import_partial", { accounts: s.accounts || 0, tx: s.transactions || 0 }) + this._importErrors(errors), "warn");
    } else if (reason === "debounced") {
      this._toast(tSync("shell.toast.import_debounced"), "info");
    } else if (reason === "running") {
      this._toast(tSync("shell.toast.import_running"), "info");
    } else if (reason === "interrupted") {
      this._toast(tSync("shell.toast.import_interrupted"), "warn");
    } else if (reason === "rate_limited") {
      // another bank's expired consent must not hide behind the limit
      const rest = errors.filter((e) => e && typeof e === "object" && !["rate_limited", "budget_exhausted"].includes(e.code));
      this._toast(tSync("shell.toast.import_rate_limited") + this._importErrors(rest), "warn");
    } else if (reason === "admin_required") {
      this._toast(tSync("shell.toast.admin"), "warn");
    } else if (reason === "demo" || reason === "demo_mode") {
      // the backend ran its demo branch: no bank call, no failure
      this._toast(tSync("shell.toast.demo"), "info"); // _afterDataChange re-reads the state
    } else {
      this._toast(tSync("shell.toast.import_error") + this._importErrors(errors), "error");
    }
  }

  /** "Aktualisieren": POST /reprocess — re-derive from stored raw data, never a bank call. */
  async _reprocess() {
    if (this._importing || this._reprocessing || !this._hass) return;
    const { tSync } = window._fd;
    if (this._demo) { this._toast(tSync("shell.toast.reprocess_demo"), "info"); return; }
    this._reprocessing = true;
    this._syncBusy();
    try {
      const r = await this._hass.callApi("POST", `${DOMAIN}/reprocess`);
      const st = (r && r.stats) || {};
      if (r && r.ok && st.outcome === "rebuilt") {
        this._toast(tSync("shell.toast.reprocess_ok", { tx: st.transactions ?? 0, snapshots: st.snapshots ?? 0, version: st.version ?? "" }), "success");
      } else if (r && r.ok) {
        this._toast(tSync("shell.toast.reprocess_empty"), "info");
      } else if (r && r.reason === "demo_mode") {
        this._toast(tSync("shell.toast.reprocess_demo"), "info"); // _afterDataChange re-reads the state
      } else if (st.outcome === "unavailable") {
        this._toast(tSync("shell.toast.reprocess_unavailable"), "warn");
      } else {
        this._toast(tSync("shell.toast.reprocess_error"), "error");
      }
    } catch (e) {
      const denied = e && (e.status_code === 403 || (e.body && e.body.error === "admin_required"));
      this._toast(tSync(denied ? "shell.toast.admin" : "shell.toast.reprocess_error"), denied ? "warn" : "error");
    } finally {
      this._reprocessing = false;
      this._syncBusy();
    }
    this._afterDataChange();
  }

  /**
   * The persisted demo state: one cache-only GET (refresh_status carries
   * demo_mode, never a bank call). A view-only demo (no manager, or a member)
   * is not on the server and stays as it is. The same answer shows an import
   * that is already running (panel reopened, daily fetch): follow it.
   */
  async _loadDemoState() {
    if (!this._hass) return;
    let r = null;
    try { r = await this._hass.callApi("GET", `${DOMAIN}/refresh_status`); } catch (_) { return; }
    if (!r || typeof r.demo_mode !== "boolean") return;
    const userImport = !!(r.import && r.import.running);
    if ((userImport || r.is_refreshing) && !this._importing && this.isConnected) {
      this._followImport(userImport && !!this._hass.user?.is_admin);
    }
    if (r.demo_mode) this._setDemo(true, true);
    else if (this._demoServer) this._setDemo(false, false);
  }

  /** One place that hands the demo state to the marker, Start and the open subpage. */
  _setDemo(on, server) {
    const changed = on !== this._demo;
    this._demo = on;
    this._demoServer = on && server;
    const sh = this.shadowRoot;
    const bar = sh.getElementById("demoBar");
    if (bar) {
      bar.hidden = !on;
      // ending a system-wide demo needs an admin; a view-only demo anyone can end
      const stop = sh.getElementById("demoStop");
      if (stop) stop.hidden = this._demoServer && !(this._hass && this._hass.user && this._hass.user.is_admin);
    }
    const home = sh.querySelector("fd-home");
    if (home) home.demo = on;
    const sub = this._subEl;
    if (sub && (DEMO_AWARE.has(this._sub) || this._sub === "settings")) {
      sub.demo = on;
      if (changed && DEMO_AWARE.has(this._sub)) sub.reload?.();
    } else if (changed) {
      sub?.reload?.(); // any other open subpage re-reads under the new mode
    }
  }

  /** Demo mode on/off: the marker, Start's first-run cards and settings › Erweitert. */
  async _toggleDemo() {
    if (!this._hass || this._demoBusy) return;
    const { tSync } = window._fd;
    if (this._demo && !this._demoServer) {
      this._setDemo(false, false);
      this._toast(tSync("toast.demo_stopped"), "info");
      return;
    }
    this._demoBusy = true;
    try {
      // send the state the button promises, never a blind flip: the cached
      // state can be stale when someone else switched the demo meanwhile
      const r = await this._hass.callApi("POST", `${DOMAIN}/demo/toggle`, { enabled: !this._demo });
      this._setDemo(!!(r && r.demo_mode), true);
      this._toast(tSync(this._demo ? "toast.demo_started" : "toast.demo_stopped"), "info");
    } catch (e) {
      const code = e && e.status_code;
      if (!this._demo && (code === 503 || code === 403)) {
        // No manager yet, or a member: the system-wide switch is not available,
        // but Start can still show the demo (GET /home?demo=1) in this view.
        this._setDemo(true, false);
        this._toast(tSync("toast.demo_started_local"), "info");
      } else {
        this._toast(tSync("shell.toast.demo_failed"), "error");
      }
    } finally {
      this._demoBusy = false;
    }
  }
}

window._fd.defineOnce("finance-dashboard-panel", FinanceDashboardPanel);
