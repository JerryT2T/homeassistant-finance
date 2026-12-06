/**
 * Shared styles, formatters, and utilities for Finance Dashboard components.
 *
 * All dashboard components read from window._fd to ensure visual
 * consistency and avoid duplicating CSS / helper functions.
 * The export keywords also remain for future ES-module migration.
 */

/** EUR currency formatter (German locale). */
export function eur(v) {
  return new Intl.NumberFormat("de-DE", {
    style: "currency",
    currency: "EUR",
  }).format(v || 0);
}

/** Percentage formatter. */
export function pct(v) {
  return `${Math.round(v || 0)}%`;
}

/** Escape HTML to prevent XSS from user-provided names. */
export function esc(s) {
  if (!s) return "";
  const d = document.createElement("div");
  d.textContent = s;
  return d.innerHTML;
}

/**
 * Escape HTML without DOM round-trip (hot-path safe).
 * Replaces &, <, >, ", ' with named entities.
 */
export function escHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

/** Category color mapping (life areas, issue #112). Unknown slugs: use CAT_FALLBACK_COLOR. */
export const CAT_FALLBACK_COLOR = "#6b7280";
export const CAT_COLORS = {
  housing_cold: "#3b82f6",
  housing_warm: "#f97316",
  groceries: "#84cc16",
  mobility: "#06b6d4",
  health: "#14b8a6",
  leisure: "#f59e0b",
  media: "#ec4899",
  finance: "#8b5cf6",
  income_work: "#4ecca3",
  income_state: "#22c55e",
  income_capital: "#10b981",
  income_refund: "#34d399",
  income_private: "#6ee7b7",
  other: "#6b7280",
  transfers: "#9ca3af",
  cash: "#a3a380",
  bank_fees: "#b08968",
  p2p: "#7f9cf5",
};

/** Built-in de/en labels, used until locales/*.json (keys cat.<slug>) are loaded. */
const CAT_LABEL_FB = {
  de: {
    housing_cold: "Wohnen kalt", housing_warm: "Wohnen warm", groceries: "Lebensmittel & Haushalt",
    mobility: "Mobilität", health: "Gesundheit & Absicherung", leisure: "Freizeit",
    media: "Medien & Kommunikation", finance: "Finanzen & Verpflichtungen",
    cash: "Bargeld", bank_fees: "Bankgebühren", p2p: "An Privatpersonen",
    income_work: "Lohn & Gehalt", income_state: "Staatliche Leistungen", income_capital: "Kapitalerträge",
    income_refund: "Erstattungen", income_private: "Von Privatpersonen", other: "Sonstiges", transfers: "Umbuchung",
  },
  en: {
    housing_cold: "Housing (cold)", housing_warm: "Housing (warm)", groceries: "Groceries & household",
    mobility: "Mobility", health: "Health & protection", leisure: "Leisure",
    media: "Media & communication", finance: "Finance & obligations",
    cash: "Cash", bank_fees: "Bank fees", p2p: "To private persons",
    income_work: "Salary & wages", income_state: "State benefits", income_capital: "Capital income",
    income_refund: "Refunds", income_private: "From private persons", other: "Other", transfers: "Transfer",
  },
};

/** Legacy slugs a stale cache may still deliver: readable, never offered as a choice. */
const CAT_LEGACY_LABELS = {
  de: {
    housing: "Wohnen", food: "Lebensmittel", transport: "Mobilität", insurance: "Versicherung",
    subscriptions: "Abos", loans: "Kredite", utilities: "Nebenkosten", income: "Einkommen",
    shopping: "Shopping", cleaning: "Reinigung", telecom: "Telekommunikation", gastro: "Gastronomie",
  },
  en: {
    housing: "Housing", food: "Food", transport: "Transport", insurance: "Insurance",
    subscriptions: "Subscriptions", loans: "Loans", utilities: "Utilities", income: "Income",
    shopping: "Shopping", cleaning: "Cleaning", telecom: "Telecom", gastro: "Dining",
  },
};

function _catLang() {
  const raw = ((window._fd && window._fd._hass && window._fd._hass.language) || navigator.language || "en").toLowerCase();
  return raw.startsWith("de") ? "de" : "en";
}

/**
 * Category label for any slug: locale key cat.<slug>, then built-in text, then the
 * legacy fallback, then the raw slug. Never throws.
 */
export function catLabel(slug) {
  if (!slug) return "";
  const lang = _catLang();
  const key = `cat.${slug}`;
  const loc = typeof tSync === "function" ? tSync(key) : key;
  if (loc && loc !== key) return loc;
  return CAT_LABEL_FB[lang][slug] || CAT_LEGACY_LABELS[lang][slug] || String(slug);
}

/**
 * Category label mapping. Own enumerable keys are the current areas only (pickers
 * iterate them); lookups of legacy slugs still resolve through the Proxy.
 */
const _CAT_LABEL_BASE = {};
for (const k of Object.keys(CAT_COLORS)) {
  Object.defineProperty(_CAT_LABEL_BASE, k, { enumerable: true, get: () => catLabel(k) });
}
export const CAT_LABELS = new Proxy(_CAT_LABEL_BASE, {
  get(target, prop) {
    if (typeof prop === "string" && !(prop in target) && prop in CAT_LEGACY_LABELS.en) return catLabel(prop);
    return Reflect.get(target, prop);
  },
});

/** True for every income area (income_work, ... and a stale legacy "income"). */
export function isIncomeCat(slug) {
  return typeof slug === "string" && slug.startsWith("income");
}

/** Category icons (emoji, decorative). */
export const CAT_ICONS = {
  housing_cold: "🏠", housing_warm: "🔥", groceries: "🛒", mobility: "🚗", health: "💊",
  leisure: "🎭", media: "📱", finance: "🏦", cash: "💵", bank_fees: "🧾", p2p: "🤝",
  income_work: "💶", income_state: "🏛️", income_capital: "📈", income_refund: "↩️", income_private: "🎁",
  other: "❓", transfers: "↔️",
};

/** Person colours (#180): identity only (dots, avatars, owner bars), in this order everywhere.
 *  Never a status hue, never the desktop purple, never the household neutral. */
export const MEMBER_COLORS = [
  "var(--fd-person-a)", "var(--fd-person-b)", "var(--fd-person-c)", "var(--fd-person-d)",
];

/** German month names (abbreviated). */
export const MONTH_NAMES = [
  "Jan", "Feb", "Mär", "Apr", "Mai", "Jun",
  "Jul", "Aug", "Sep", "Okt", "Nov", "Dez",
];

/**
 * CSS custom properties and base styles shared across all dashboard components.
 * Components include this via: `<style>${window._fd.SHARED_CSS}${LOCAL_CSS}</style>` in their shadow root.
 */
/**
 * Colour roles (parity P8, concept 'Feste Rollen'). One colour, one job; the base is
 * always the Home Assistant theme (--primary-color etc.), never a hard-coded palette.
 *
 *   role                    token                      used for
 *   ----------------------  -------------------------  --------------------------------------------
 *   accent                  --fd-a500 / --fd-a700      primary actions (.btn), selected tab, bar fill
 *   good                    --fd-ok / --fd-ok-bg       on-plan verdict, credits, 'Aktuell' chip
 *   near                    --fd-near / --fd-near-bg   tight verdict ('knapp'), stale data
 *   over / urgent           --fd-over / --fd-over-bg   ONLY over budget and urgent (orange, never decoration)
 *   desktop-only            --fd-desktop(-bg)          ONLY the 'Nur am Desktop' chip (.dtag), never a button
 *   household               --fd-household(-bg)        neutral blue-grey: household chip, bar fill, toggle
 *   person A / B            --fd-person-a / -b         person toggle and account dots
 *
 * Type floor (parity P11): no text below 12px; captions use --fd-t2.
 */
export const SHARED_CSS = `
.lc { display: inline-flex; align-items: center; gap: 4px; max-width: 100%; padding: 0 8px; border: 1px solid transparent; border-radius: var(--fd-r-pill); font-size: 12px; font-weight: 500; line-height: 18px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.lc-own { background: var(--fd-a50); color: var(--fd-a900); }
.lc-inherited { background: var(--fd-sunk); color: var(--fd-t2); }
.lc-inherited .lc-pre { opacity: .75; font-weight: 400; }
.lc-inherited .lc-pre::after { content: ":"; }
.lc-auto { background: transparent; color: var(--fd-t2); border-color: var(--fd-line); }
.lcs { display: flex; flex-wrap: wrap; gap: 4px; min-width: 0; }
:host {
  /* Legacy names now alias the design tokens (--fd-*), so every component
     that still uses them follows the new design. Status never red. */
  --bg: var(--fd-page);
  --sf: var(--fd-card);
  --sf2: var(--fd-sunk);
  --bd: var(--fd-line);
  --tx: var(--fd-t1);
  --tx2: var(--fd-t2);
  --ac: var(--fd-a700);
  --dg: var(--fd-over);
  --wn: var(--fd-near);
  --bl: #3b82f6;
  --pp: #8b5cf6;
  --r: 14px;
  --r-sm: 4px;
  --r-md: 8px;
  --sh-sm: 0 4px 12px rgba(0,0,0,0.3);
  --sh-md: 0 8px 24px rgba(0,0,0,0.4);
  --sh-lg: 0 20px 60px rgba(0,0,0,0.5);
  --fs-sm: 11px;
  --fs-md: 13px;
  --fs-lg: 18px;
  --fs-xl: 24px;
  --lh-tight: 1;
  --lh-normal: 1.2;
  --sp-xs: 6px;
  --sp-sm: 8px;
  --sp-md: 12px;
  --sp-lg: 18px;
  --sp-xl: 24px;
  /* Design system (round 5). Surfaces, text and accent map onto the HA theme
     variables so light/dark themes keep working; statuses, persons and the
     desktop marker are fixed hues with theme-mixed backgrounds.

     Colour roles (#180) - one meaning per hue, nothing else may borrow it:
       role            token(s)                       used for                          never for
       accent          --fd-a500/700/…, --primary     primary buttons, links, selection, status, warnings
                                                      progress, focus ring, the person's
                                                      own cycle bar
       on-accent       --fd-on-accent                 text on an accent fill            -
       ok / near       --fd-ok, --fd-near (+ -bg)     in budget / tight (status only)   decoration
       over            --fd-over (+ -bg)              over budget, urgent deadline      buttons, identity, progress
       attention       --fd-attn                      something waits for the user      progress, identity
                                                      (open questions, stale data)
       danger          --fd-danger                    destructive buttons (delete)      status
       reward          --fd-gold                      the finished-questions star       progress bars
       household       --fd-household (+ -bg)         the household view: neutral       status, buttons
                                                      blue-grey for its toggle, bars
                                                      and shared segments
       person          --fd-person-a…d (MEMBER_COLORS) identity dots, avatars, owner bars status, buttons
       desktop-only    --fd-desktop (+ -bg)           the "Nur am Desktop" chip and the a button or any fill
                                                      dashed outline of desktop cards   that asks for a click */
  --fd-page: var(--primary-background-color, #f4f6f8);
  --fd-card: var(--card-background-color, #ffffff);
  --fd-sunk: color-mix(in srgb, var(--fd-t1) 6%, var(--fd-card));
  --fd-line: var(--divider-color, #e6e9ed);
  --fd-t1: var(--primary-text-color, #1b1f24);
  --fd-t2: var(--secondary-text-color, #5b6470);
  --fd-t3: color-mix(in srgb, var(--fd-t2) 70%, var(--fd-card));
  --fd-a500: var(--primary-color, #03a9f4);
  --fd-a700: color-mix(in srgb, var(--fd-a500) 78%, var(--fd-t1));
  --fd-a900: color-mix(in srgb, var(--fd-a500) 55%, var(--fd-t1));
  --fd-a300: color-mix(in srgb, var(--fd-a500) 60%, var(--fd-card));
  --fd-a100: color-mix(in srgb, var(--fd-a500) 28%, var(--fd-card));
  --fd-a50: color-mix(in srgb, var(--fd-a500) 12%, var(--fd-card));
  --fd-ok: #2e7d32;
  --fd-near: #689f38;
  --fd-over: #e65100;
  --fd-ok-bg: color-mix(in srgb, var(--fd-ok) 16%, var(--fd-card));
  --fd-near-bg: color-mix(in srgb, var(--fd-near) 16%, var(--fd-card));
  --fd-over-bg: color-mix(in srgb, var(--fd-over) 16%, var(--fd-card));
  --fd-attn: #ffa000;
  --fd-danger: var(--error-color, #db4437);
  --fd-gold: #f9a825;
  --fd-person-a: #00897b;
  --fd-person-b: #c2185b;
  --fd-person-c: #6d4c41;
  --fd-person-d: #827717;
  --fd-household: #6f8894;
  --fd-household-bg: color-mix(in srgb, var(--fd-household) 18%, var(--fd-card));
  --fd-desktop: #7e57c2;
  --fd-desktop-bg: color-mix(in srgb, var(--fd-desktop) 14%, var(--fd-card));
  --fd-r-card: 14px;
  --fd-r-pill: 999px;
  --fd-sh1: 0 1px 2px rgba(16,24,40,.06), 0 1px 3px rgba(16,24,40,.08);
  --fd-sh2: 0 8px 24px rgba(16,24,40,.16);
  --fd-touch: 44px;
  /* Text on an accent fill follows the theme (a light --primary-color gets dark text). */
  --fd-on-accent: var(--text-primary-color, #fff);
  /* Type scale (#181): caption is the floor, nothing smaller. */
  --fd-fs-cap: 12px;
  --fd-fs-body: 13px;
  --fd-fs-sub: 14px;
  --fd-fs-title: 16px;
  --fd-fs-hero: 30px;
  /* Radius scale (#154). */
  --fd-r-sm: 8px;
  --fd-r-md: 10px;
  --fd-r-lg: 14px;
  /* Motion (#152): one set of durations and one easing. */
  --fd-dur-fast: .12s;
  --fd-dur: .2s;
  --fd-dur-slow: .3s;
  --fd-ease: cubic-bezier(.2, 0, 0, 1);
  display: block;
  /* The Home Assistant font, so the panel matches the rest of HA (#154). */
  font-family: var(--ha-font-family-body, var(--paper-font-body1_-_font-family, Roboto, system-ui, sans-serif));
  color: var(--tx);
}
.pos { color: var(--fd-ok); }
.neg { color: var(--fd-over); }
.neu { color: var(--tx2); }
.card {
  background: var(--sf);
  border: 1px solid var(--bd);
  border-radius: var(--r);
}
.card-h {
  padding: 14px 18px;
  border-bottom: 1px solid var(--bd);
  font-size: 14px;
  font-weight: 600;
  display: flex;
  justify-content: space-between;
  align-items: center;
}
/* Global keyboard-focus indicator — applies to every interactive element
   inside the dashboard panel. Removes the dotted browser default in favour
   of a clear, theme-tinted ring. */
button:focus-visible,
a:focus-visible,
[tabindex]:focus-visible,
input:focus-visible,
select:focus-visible,
textarea:focus-visible,
[role="button"]:focus-visible {
  outline: 2px solid var(--ac);
  outline-offset: 2px;
  /* no border-radius here: the outline follows the element's own shape, so pills,
     chips and switches keep their form while focused (#153) */
}
/* Buttons (#153): the one definition; a component only adds what differs. */
.btn {
  box-sizing: border-box; display: inline-flex; align-items: center; justify-content: center; gap: 6px;
  min-height: var(--fd-touch); padding: 0 16px; border: 1px solid transparent; border-radius: var(--fd-r-pill);
  background: var(--fd-a700); color: var(--fd-on-accent); font: inherit; font-weight: 500;
  text-decoration: none; cursor: pointer;
  transition: background-color var(--fd-dur-fast) var(--fd-ease), border-color var(--fd-dur-fast) var(--fd-ease), transform var(--fd-dur-fast) var(--fd-ease);
}
.btn.ghost { background: transparent; color: var(--fd-a700); border-color: var(--fd-a100); }
.btn.text { background: transparent; color: var(--fd-t2); padding: 0 12px; }
.btn.danger { background: transparent; color: var(--fd-danger); border-color: color-mix(in srgb, var(--fd-danger) 30%, var(--fd-card)); }
.btn.sm { min-height: 36px; padding: 0 12px; font-size: var(--fd-fs-cap); }
.btn:disabled { opacity: .5; cursor: default; }
@media (hover: hover) {
  .btn:not(:disabled):hover { background: color-mix(in srgb, var(--fd-a700) 86%, var(--fd-t1)); }
  .btn.ghost:not(:disabled):hover, .btn.text:not(:disabled):hover, .btn.danger:not(:disabled):hover {
    background: color-mix(in srgb, currentColor 8%, transparent);
  }
}
.btn:not(:disabled):active { transform: scale(.98); }
@media (prefers-reduced-motion: reduce) {
  .btn { transition: none; }
  .btn:not(:disabled):active { transform: none; }
}
/* Suppress the legacy :focus ring when :focus-visible is supported to avoid
   a doubled outline on mouse clicks. */
button:focus:not(:focus-visible),
a:focus:not(:focus-visible),
[tabindex]:focus:not(:focus-visible) {
  outline: none;
}
/* Scrollbars: styled once, from tokens. */
* { scrollbar-width: thin; scrollbar-color: var(--fd-a100) transparent; }
/* App-styled tooltip (never the native title attribute). data-tip = label
   tier (short delay), data-tip-info = info tier (longer delay). Shown on
   hover and keyboard focus; touch users get the same text as aria-label. */
[data-tip], [data-tip-info] { position: relative; }
[data-tip]::after, [data-tip-info]::after {
  content: attr(data-tip) attr(data-tip-info);
  position: absolute; left: 50%; top: calc(100% + 6px); transform: translateX(-50%);
  z-index: 30; width: max-content; max-width: 240px; padding: 5px 9px;
  border-radius: 8px; font-size: 12px; font-weight: 400; line-height: 1.3;
  white-space: normal; text-align: left; pointer-events: none;
  background: var(--fd-card); color: var(--fd-t1);
  border: 1px solid var(--fd-line); border-left: 3px solid var(--fd-a500);
  box-shadow: var(--fd-sh2); opacity: 0; visibility: hidden;
  transition: opacity .12s;
}
/* A hidden tooltip still counts as scrollable overflow: near a right edge it
   made the whole page scroll sideways on phones. Collapse it while hidden. */
[data-tip]:not(:hover):not(:focus-visible)::after,
[data-tip-info]:not(:hover):not(:focus-visible)::after { transform: scale(0); }
@media (hover: hover) {
  [data-tip]:hover::after { opacity: 1; visibility: visible; transition-delay: .5s; }
  [data-tip-info]:hover::after { opacity: 1; visibility: visible; transition-delay: 1.5s; }
}
[data-tip]:focus-visible::after, [data-tip-info]:focus-visible::after {
  opacity: 1; visibility: visible; transition-delay: .5s;
}
@media (prefers-reduced-motion: reduce) {
  *,
  *::before,
  *::after {
    animation-duration: 0.01ms !important;
    animation-iteration-count: 1 !important;
    transition-duration: 0.01ms !important;
    scroll-behavior: auto !important;
  }
}
`;

/**
 * i18n helper — lazy-loads locale JSON and resolves keys with placeholder substitution.
 *
 * Usage:
 *   await window._fd.t("header.refresh.button")
 *   await window._fd.t("header.refresh.toast_success", { accounts: 3, tx: 50, new: 2, duration: "1.2s" })
 *
 * Language resolution order:
 *   1. hass.language (if hass is provided via window._fd._hass)
 *   2. navigator.language
 *   3. Fallback: "en"
 *
 * Supported languages: "de", "en". Unknown languages fall back to "en".
 */
const _i18nCache = {};

async function _loadLocale(lang) {
  if (_i18nCache[lang]) return _i18nCache[lang];
  const STATIC_BASE = "/finance_dashboard_static";
  // The static path is served with long cache headers: without the module's
  // ?v=<VERSION> a browser kept the previous locale and showed raw keys.
  const query = new URL(import.meta.url).search;
  try {
    const resp = await fetch(`${STATIC_BASE}/locales/${lang}.json${query}`);
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    _i18nCache[lang] = await resp.json();
  } catch (_) {
    _i18nCache[lang] = null;
  }
  return _i18nCache[lang];
}

function _resolveLang() {
  const hassLang = window._fd && window._fd._hass && window._fd._hass.language;
  const raw = hassLang || navigator.language || "en";
  const base = raw.toLowerCase().split("-")[0];
  return ["de", "en"].includes(base) ? base : "en";
}

/**
 * Translate a key with optional variable substitution.
 * Variables replace $key occurrences in the string.
 * Synchronously returns the key as fallback if locale is not yet loaded.
 */
async function t(key, vars = {}) {
  const lang = _resolveLang();
  let strings = await _loadLocale(lang);
  if (!strings || !strings[key]) {
    if (lang !== "en") strings = await _loadLocale("en");
  }
  let text = (strings && strings[key]) ? strings[key] : key;
  for (const [k, v] of Object.entries(vars)) {
    text = text.replace(new RegExp(`\\$${k}`, "g"), String(v));
  }
  return text;
}

/**
 * Synchronous translation — returns cached value or key as fallback.
 * Pre-warm the cache by calling t() once during component init.
 */
function tSync(key, vars = {}) {
  const lang = _resolveLang();
  const strings = _i18nCache[lang] || _i18nCache["en"] || {};
  let text = strings[key] || key;
  for (const [k, v] of Object.entries(vars)) {
    text = text.replace(new RegExp(`\\$${k}`, "g"), String(v));
  }
  return text;
}

/**
 * Labels (#113). Catalogue = [{id, name, kind}]; starter/auto labels have name=null and
 * are translated via `label.<id>`, custom labels show their own name.
 */
function labelName(id, catalogue) {
  const l = (catalogue || []).find((x) => x.id === id);
  if (l && l.name) return l.name;
  const key = `label.${id}`;
  const s = tSync(key);
  return s !== key ? s : String(id);
}

/**
 * One chip. variant: "own" (filled), "inherited" (muted, "Vertrag" prefix) or "auto" (outline).
 * Styles live in SHARED_CSS (.lc).
 */
function labelChip(id, catalogue, variant = "own") {
  const name = labelName(id, catalogue);
  const pre = variant === "inherited" ? `<span class="lc-pre">${escHtml(tSync("lb.contract_prefix") === "lb.contract_prefix" ? "Contract" : tSync("lb.contract_prefix"))}</span>` : "";
  return `<span class="lc lc-${variant}">${pre}${escHtml(name)}</span>`;
}

/** Chips for several ids; "" when none. */
function labelChips(ids, catalogue, variant = "own") {
  return (ids || []).map((id) => labelChip(id, catalogue, variant)).join("");
}

let _labelCache = null;
/** Catalogue, fetched once (lazy); force=true refetches. Resolves to [] on failure. */
async function getLabels(hass, force = false) {
  if (_labelCache && !force) return _labelCache;
  try {
    const r = await hass.callApi("GET", "finance_dashboard/labels");
    _labelCache = (r && r.labels) || [];
  } catch (_) {
    return _labelCache || [];
  }
  return _labelCache;
}
/** Replace the cached catalogue (after create/rename/delete). */
function setLabels(list) { _labelCache = list; }

/** Define a custom element unless something already did (reload / double load). */
function defineOnce(name, ctor) {
  if (!customElements.get(name)) customElements.define(name, ctor);
}

/** Add a Lovelace card to the picker exactly once. */
function registerCard(def) {
  window.customCards = window.customCards || [];
  if (!window.customCards.some((c) => c.type === def.type)) {
    window.customCards.push({ preview: true, ...def });
  }
}

/** Integration page: banks are linked / renewed there (config subentries). */
const INTEGRATION_PATH = "/config/integrations/integration/finance_dashboard";

/**
 * SPA navigation to a HA page (no full reload). Plain clicks are intercepted;
 * ctrl/meta/middle clicks keep the anchor's native behaviour (new tab).
 */
function navigate(path, ev) {
  if (ev && (ev.ctrlKey || ev.metaKey || ev.shiftKey || ev.button === 1)) return;
  if (ev) ev.preventDefault();
  history.pushState(null, "", path);
  window.dispatchEvent(new CustomEvent("location-changed", { bubbles: true, composed: true }));
}

/** Locale-aware date(+time) for an ISO string; "" when missing/invalid. */
function fmtDate(iso, withTime = false) {
  if (!iso) return "";
  const d = new Date(iso);
  if (isNaN(d.getTime())) return "";
  const lang = (window._fd && window._fd._hass && window._fd._hass.language)
    || navigator.language || "en";
  return withTime
    ? d.toLocaleString(lang, { dateStyle: "short", timeStyle: "short" })
    : d.toLocaleDateString(lang);
}

/**
 * Attach shared constants to window._fd so classic-script components
 * (loaded via add_extra_js_url without type="module") can access them.
 * fd-shared-styles.js is always loaded first by finance-dashboard-kit.js.
 */
window._fd = {
  escHtml,
  esc,
  eur,
  pct,
  CAT_COLORS,
  CAT_LABELS,
  CAT_ICONS,
  CAT_FALLBACK_COLOR,
  catLabel,
  isIncomeCat,
  MEMBER_COLORS,
  MONTH_NAMES,
  SHARED_CSS,
  t,
  tSync,
  defineOnce,
  registerCard,
  navigate,
  fmtDate,
  labelName,
  labelChip,
  labelChips,
  getLabels,
  setLabels,
  INTEGRATION_PATH,
  _hass: null,  // Set by panel shell: window._fd._hass = hass
};

/**
 * Pre-warm locale cache as soon as the script loads so that tSync() calls
 * during first component render already have strings available.
 * Uses navigator.language as initial guess; panel shell updates _hass later.
 */
(function _warmupLocales() {
  const raw = (navigator.language || "en").toLowerCase().split("-")[0];
  const lang = ["de", "en"].includes(raw) ? raw : "en";
  // Fire-and-forget: populate _i18nCache before first render tick
  _loadLocale(lang);
  if (lang !== "en") _loadLocale("en");
})();
