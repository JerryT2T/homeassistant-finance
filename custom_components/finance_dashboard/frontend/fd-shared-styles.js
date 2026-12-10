/**
 * Shared styles, formatters, and utilities for Finance Dashboard components.
 *
 * All dashboard components read from window._fd to ensure visual
 * consistency and avoid duplicating CSS / helper functions.
 * The export keywords also remain for future ES-module migration.
 */

// hass.locale.number_format -> a locale that writes numbers that way ("system" = the browser's).
const _NUM_LOCALES = {
  comma_decimal: "en-US", decimal_comma: "de-DE", space_comma: "fr-FR", quote_decimal: "de-CH", none: "en-US", system: undefined,
};
const _numFmts = new Map();

/** Locale of every number and amount: the number format of the HA profile, else the UI language. */
export function numLocale(hass) {
  const h = hass || (window._fd && window._fd._hass) || {};
  const { number_format: fmt, language } = h.locale || {};
  if (fmt in _NUM_LOCALES) return _NUM_LOCALES[fmt];
  return language || h.language || navigator.language || "en";
}

/** The one Intl.NumberFormat per locale and options; hass defaults to the panel's. */
export function numFmt(opts = {}, hass) {
  const loc = numLocale(hass);
  const h = hass || (window._fd && window._fd._hass) || {};
  const o = (h.locale || {}).number_format === "none" ? { useGrouping: false, ...opts } : opts;
  const key = `${loc}|${JSON.stringify(o)}`;
  let f = _numFmts.get(key);
  if (!f) _numFmts.set(key, (f = new Intl.NumberFormat(loc, o)));
  return f;
}

/** The one currency formatter. dec = fixed decimals (default: the currency's own). */
export function money(v, { dec, currency = "EUR" } = {}, hass) {
  const opts = { style: "currency", currency };
  if (dec != null) opts.minimumFractionDigits = opts.maximumFractionDigits = dec;
  return numFmt(opts, hass).format(Number(v) || 0);
}

/** EUR amount with cents. */
export function eur(v) {
  return money(v);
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

/** Category color mapping (life areas, issue #112). */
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
 *   accent                  --fd-a500 / --fd-a700      selected tab, bar fill, focus ring, lines
 *   accent text             --fd-a-tx                  links, ghost buttons: accent as text
 *   accent fill             --fd-a-fill                primary actions (.btn), selected chips, segments and switches: the
 *                                                      fill behind --fd-on-accent text
 *   good                    --fd-ok / --fd-ok-bg       on-plan verdict, credits, 'Aktuell' chip
 *   near                    --fd-near / --fd-near-bg   tight verdict ('knapp'), stale data
 *   status text             --fd-ok-tx/-near-tx/-over-tx, --fd-danger-tx: the same roles as text
 *   over / urgent           --fd-over / --fd-over-bg   ONLY over budget and urgent (orange, never decoration)
 *   desktop-only            --fd-desktop(-bg)          ONLY the 'Nur am Desktop' chip (.dtag), never a button
 *   household               --fd-household(-bg)        neutral blue-grey: household chip, bar fill, toggle
 *   person A / B            --fd-person-a / -b         person toggle and account dots
 *
 * Type floor (parity P11): no text below 12px; captions use --fd-t2.
 */
/**
 * Type and radius scale (#181, #154): the only place a text size or a corner radius is a
 * number. SHARED_CSS carries it for the panel; a Lovelace card, which has no SHARED_CSS,
 * puts it on its own element (window._fd.SCALE_TOKENS). tests/test_design_system.py guards both.
 */
export const SCALE_TOKENS = `
  /* Type: caption is the floor, nothing smaller. figure = amounts and icon glyphs,
     hero / display = the one big number of a page (phone / wide), glyph = emoji art. */
  --fd-fs-cap: 12px;
  --fd-fs-body: 13px;
  --fd-fs-sub: 14px;
  --fd-fs-title: 16px;
  --fd-fs-figure: 20px;
  --fd-fs-hero: 30px;
  --fd-fs-display: 40px;
  --fd-fs-glyph: 64px;
  /* Radius: xs = legend swatches and key caps, sm = rows, md = fields and tiles,
     lg = cards and notes, xl = sheets and dialogs, pill = chips, switches, bars. */
  --fd-r-xs: 3px;
  --fd-r-sm: 8px;
  --fd-r-md: 10px;
  --fd-r-lg: 14px;
  --fd-r-xl: 18px;
  --fd-r-pill: 999px;
`;

/**
 * Motion (#152): the only place a duration, a delay or an easing is a number. Like
 * SCALE_TOKENS it travels with SHARED_CSS, and a Lovelace card that moves puts it on its
 * own element. fast = feedback and leaving, dur = something arrives, slow = a bar fills;
 * the rest has one job each. tests/test_design_system.py fails on a literal.
 */
export const MOTION_TOKENS = `
  --fd-dur-fast: .12s;
  --fd-dur: .2s;
  --fd-dur-slow: .3s;
  --fd-dur-spin: .8s;
  --fd-dur-shimmer: 1.4s;
  --fd-dur-pop: .5s;
  --fd-dur-star: 1.1s;
  --fd-dur-confetti: 2.2s;
  --fd-delay-busy: .2s;
  --fd-delay-hint: .4s;
  --fd-delay-tip: .5s;
  --fd-delay-info: 1.5s;
  --fd-ease: cubic-bezier(.2, 0, 0, 1);
  --fd-ease-pop: cubic-bezier(.2, 1.4, .4, 1);
`;

export const SHARED_CSS = `
.lc { display: inline-flex; align-items: center; gap: 4px; max-width: 100%; padding: 0 8px; border: 1px solid transparent; border-radius: var(--fd-r-pill); font-size: var(--fd-fs-cap); font-weight: 500; line-height: 18px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.lc-own { background: var(--fd-a50); color: var(--fd-a900); }
.lc-inherited { background: var(--fd-sunk); color: var(--fd-t2); }
.lc-inherited .lc-pre { font-weight: 400; }
.lc-inherited .lc-pre::after { content: ":"; }
.lc-auto { background: transparent; color: var(--fd-t2); border-color: var(--fd-line); }
.lcs { display: flex; flex-wrap: wrap; gap: 4px; min-width: 0; }
:host {
  /* Design system (round 5). Surfaces, text and accent map onto the HA theme
     variables so light/dark themes keep working; statuses, persons and the
     desktop marker are fixed hues with theme-mixed backgrounds.

     Colour roles (#180) - one meaning per hue, nothing else may borrow it:
       role            token(s)                       used for                          never for
       accent          --fd-a500/700/…, --primary     selection, progress, the          status, warnings
                                                      focus ring, the person's own
                                                      cycle bar (--fd-a700 = accent
                                                      as line or ring, never text)
       accent text     --fd-a-tx                      links, ghost buttons, accent      fills, bars
                                                      labels (>= 4.5:1 on the card,
                                                      --fd-a50 and --fd-sunk)
       accent fill     --fd-a-fill (+ -hi on hover)   the fill behind --fd-on-accent    accent as text
                                                      text: primary buttons, selected
                                                      chips, badges
       on-accent       --fd-on-accent                 text on an accent fill            -
       ok / near       --fd-ok, --fd-near (+ -bg)     in budget / tight (status only)   decoration
       over            --fd-over (+ -bg)              over budget, urgent deadline      buttons, identity, progress
       status text     --fd-ok-tx/-near-tx/-over-tx   the same statuses as body text    bars, borders, fills
                       --fd-danger-tx                 error messages, destructive label
       attention       --fd-attn (+ -bg, -tx)         something waits for the user      progress, identity
                                                      (open questions, stale data)
       danger          --fd-danger                    destructive buttons (delete)      status
       reward          --fd-gold                      the finished-questions star       progress bars
       household       --fd-household (+ -bg)         the household view: neutral       status, buttons
                                                      blue-grey for its toggle, bars
                                                      and shared segments
       person          --fd-person-a…d (MEMBER_COLORS) identity dots, avatars, owner bars status, buttons
       identity fill   --fd-household-fill,           the fill behind white text in the -
                       --fd-person-a…d-fill           household / person colour
       desktop-only    --fd-desktop (+ -bg)           the "Nur am Desktop" chip and the a button or any fill
                       --fd-desktop-tx (its text)     dashed outline of desktop cards   that asks for a click */
  --fd-page: var(--primary-background-color, #f4f6f8);
  --fd-card: var(--card-background-color, #ffffff);
  --fd-sunk: color-mix(in srgb, var(--fd-t1) 6%, var(--fd-card));
  --fd-line: var(--divider-color, #e6e9ed);
  --fd-t1: var(--primary-text-color, #1b1f24);
  /* Caption text: HA's secondary colour alone is only 4.3:1 on --fd-sunk and --fd-a50 in the
     light theme; mixed towards the text colour it holds >= 4.5:1 on every surface and tint. */
  --fd-t2: color-mix(in srgb, var(--secondary-text-color, #5b6470) 75%, var(--fd-t1));
  /* Decoration only (chevrons, dots, dashes), never text. */
  --fd-t3: color-mix(in srgb, var(--fd-t2) 70%, var(--fd-card));
  --fd-a500: var(--primary-color, #03a9f4);
  --fd-a700: color-mix(in srgb, var(--fd-a500) 78%, var(--fd-t1));
  --fd-a900: color-mix(in srgb, var(--fd-a500) 52%, var(--fd-t1));
  --fd-a300: color-mix(in srgb, var(--fd-a500) 60%, var(--fd-card));
  --fd-a100: color-mix(in srgb, var(--fd-a500) 28%, var(--fd-card));
  --fd-a50: color-mix(in srgb, var(--fd-a500) 12%, var(--fd-card));
  /* Accent as text: --fd-a700 is a line colour; as 12-14px text it measured 3.8:1 on the
     card in HA's default light theme (#03a9f4). Mixed further towards the text colour it
     holds >= 4.5:1 on the card, --fd-a50 and --fd-sunk in light and dark themes. */
  --fd-a-tx: color-mix(in srgb, var(--fd-a500) 56%, var(--fd-t1));
  /* Accent fill: the background behind --fd-on-accent text. --fd-a700 mixes towards the
     text colour, which lightens it on dark themes (white on it measured 2.3:1); the fill
     mixes away from the on-accent text instead, so it stays >= 6:1 with white on light
     and dark themes alike (HA #03a9f4: 6.1:1, hover 7.5:1). --fd-a-away is black, or -
     where the browser can invert a colour - the opposite of --fd-on-accent, so a theme
     with a light --primary-color and dark --text-primary-color gets a lighter fill. */
  --fd-a-away: #000;
  --fd-a-fill: color-mix(in srgb, var(--fd-a500) 62%, var(--fd-a-away));
  --fd-a-fill-hi: color-mix(in srgb, var(--fd-a500) 53%, var(--fd-a-away));
  /* Status hues (#154): HA's theme colour where HA has one, mixed towards the text
     colour so the hue darkens on light themes and lightens on dark ones. These are for
     bars, borders and fills; as 12-13px text they fall under 4.5:1 on their -bg tint in
     the light theme, so text uses the -tx tokens (>= 4.5:1 on the card and on the tint,
     light and dark). */
  --fd-ok: color-mix(in srgb, var(--success-color, #43a047) 75%, var(--fd-t1));
  --fd-near: color-mix(in srgb, #7cb342 75%, var(--fd-t1));
  --fd-over: color-mix(in srgb, #ef6c00 80%, var(--fd-t1));
  --fd-ok-bg: color-mix(in srgb, var(--fd-ok) 16%, var(--fd-card));
  --fd-near-bg: color-mix(in srgb, var(--fd-near) 16%, var(--fd-card));
  --fd-over-bg: color-mix(in srgb, var(--fd-over) 16%, var(--fd-card));
  --fd-ok-tx: color-mix(in srgb, var(--success-color, #43a047) 55%, var(--fd-t1));
  /* near stops at 55% hue: 60% is only 4.2:1 on --fd-near-bg in the light theme */
  --fd-near-tx: color-mix(in srgb, #7cb342 55%, var(--fd-t1));
  --fd-over-tx: color-mix(in srgb, #ef6c00 55%, var(--fd-t1));
  --fd-attn: var(--warning-color, #ffa000);
  --fd-attn-bg: color-mix(in srgb, var(--fd-attn) 18%, var(--fd-card));
  --fd-attn-tx: color-mix(in srgb, var(--fd-attn) 48%, var(--fd-t1));
  --fd-danger: var(--error-color, #db4437);
  --fd-danger-tx: color-mix(in srgb, var(--fd-danger) 70%, var(--fd-t1));
  --fd-gold: #f9a825;
  /* Identity hues (#180) are mixed a fifth towards the text colour, like the status
     hues, so dots and owner bars keep >= 3:1 against the card on dark themes too
     (person B/C were 2.9 / 2.2:1 on #1c1c1c). The -fill variants sit behind white
     text: the raw hue mixed towards black, >= 5.4:1 with white in every theme. */
  --fd-person-a: color-mix(in srgb, #00897b 80%, var(--fd-t1));
  --fd-person-b: color-mix(in srgb, #c2185b 80%, var(--fd-t1));
  --fd-person-c: color-mix(in srgb, #6d4c41 80%, var(--fd-t1));
  --fd-person-d: color-mix(in srgb, #827717 80%, var(--fd-t1));
  --fd-household: color-mix(in srgb, #6f8894 80%, var(--fd-t1));
  --fd-person-a-fill: color-mix(in srgb, #00897b 80%, #000);
  --fd-person-b-fill: color-mix(in srgb, #c2185b 80%, #000);
  --fd-person-c-fill: color-mix(in srgb, #6d4c41 80%, #000);
  --fd-person-d-fill: color-mix(in srgb, #827717 80%, #000);
  --fd-household-fill: color-mix(in srgb, #6f8894 80%, #000);
  --fd-household-bg: color-mix(in srgb, var(--fd-household) 18%, var(--fd-card));
  --fd-desktop: #7e57c2;
  --fd-desktop-bg: color-mix(in srgb, var(--fd-desktop) 14%, var(--fd-card));
  /* The chip's text: the raw purple is 2.9:1 on its tint in the dark theme. */
  --fd-desktop-tx: color-mix(in srgb, var(--fd-desktop) 70%, var(--fd-t1));
  /* One card (#154): the panel's .card follows a theme's ha-card settings when it sets them. */
  --fd-card-bg: var(--ha-card-background, var(--fd-card));
  --fd-card-r: var(--ha-card-border-radius, var(--fd-r-lg));
  --fd-card-sh: var(--ha-card-box-shadow, var(--fd-sh1));
  --fd-card-bw: var(--ha-card-border-width, 1px);
  --fd-card-bc: var(--ha-card-border-color, var(--fd-line));
  /* Bottom navigation pill on Start (#154): its height drives the toast offset and the
     page's bottom padding. The panel sets it to 0 on subpages (no pill there). */
  --fd-nav-h: 56px;
  /* Breakpoints (#154) - custom properties cannot drive a query, so this is the list
     every @container / @media in the fd-* components uses, nothing in between:
       < 520px   phone: one column, bottom sheets       (max-width: 519px / min-width: 520px)
       640px     the Start hero and budget tiles go two-up
       760px     two columns: side column, centred dialogs, desktop cards
       900px     Start "Jahr" grid
       1024px    viewport: desktop-only analysis (purple marker) */
  --fd-sh1: 0 1px 2px rgba(16,24,40,.06), 0 1px 3px rgba(16,24,40,.08);
  --fd-sh2: 0 8px 24px rgba(16,24,40,.16);
  --fd-touch: 44px;
  /* Text on an accent fill follows the theme (a light --primary-color gets dark text);
     it goes on --fd-a-fill, never on --fd-a500/--fd-a700. */
  --fd-on-accent: var(--text-primary-color, #fff);
  /* Text on a status fill (#154): the status hues are mixed towards the text colour,
     so they are dark on light themes and light on dark ones - the card colour is the
     readable opposite in both. Person and household text goes on the -fill variants,
     which are dark in every theme: white. */
  --fd-on-status: var(--fd-card);
  --fd-on-person: #fff;
  /* Modal backdrop behind sheets and dialogs (#154). */
  --fd-scrim: rgba(0, 0, 0, .4);
${SCALE_TOKENS}${MOTION_TOKENS}  /* State of a control (#153): the tint on hover and while pressed, and how far a press dips.
     currentColor resolves where the token is used, so the tint is the control's own text colour. */
  --fd-hover: color-mix(in srgb, currentColor 8%, transparent);
  --fd-press: color-mix(in srgb, currentColor 14%, transparent);
  --fd-dip: .98;
  display: block;
  /* The Home Assistant font, so the panel matches the rest of HA (#154). */
  font-family: var(--ha-font-family-body, var(--paper-font-body1_-_font-family, Roboto, system-ui, sans-serif));
  color: var(--fd-t1);
}
/* The accent fill mixes away from the on-accent text where the browser can invert a
   colour (relative colour syntax); elsewhere --fd-a-away stays black. */
@supports (color: rgb(from red calc(255 - r) calc(255 - g) calc(255 - b))) {
  :host { --fd-a-away: rgb(from var(--fd-on-accent) calc(255 - r) calc(255 - g) calc(255 - b)); }
}
.pos { color: var(--fd-ok-tx); }
.neg { color: var(--fd-over-tx); }
.neu { color: var(--fd-t2); }
/* The browser shrinks <small> below the caption floor (#181). */
small { font-size: var(--fd-fs-cap); }
/* The hidden attribute wins over every class that sets a display (.btn, .ib, .chip-btn, ...). */
[hidden] { display: none !important; }
/* The one card (#154). A component only overrides spacing and may add one accent (a left
   border or a tint); border, radius, background and shadow come from here. */
.card {
  min-width: 0; margin: 0 0 12px; padding: 12px 14px;
  border: var(--fd-card-bw) solid var(--fd-card-bc); border-radius: var(--fd-card-r);
  background: var(--fd-card-bg); box-shadow: var(--fd-card-sh);
}
/* A card only the desktop shows: the dashed outline of the colour-role table. */
.card.dcard { border: 1px dashed var(--fd-desktop); box-shadow: none; }
.card-h {
  padding: 14px 18px;
  border-bottom: 1px solid var(--fd-line);
  font-size: var(--fd-fs-sub);
  font-weight: 600;
  display: flex;
  justify-content: space-between;
  align-items: center;
}
/* Global keyboard-focus indicator — applies to every interactive element
   inside the dashboard panel. Removes the dotted browser default in favour
   of a clear, theme-tinted ring. */
button:focus-visible,
summary:focus-visible,
a:focus-visible,
[tabindex]:focus-visible,
input:focus-visible,
select:focus-visible,
textarea:focus-visible,
[role="button"]:focus-visible {
  outline: 2px solid var(--fd-a700);
  outline-offset: 2px;
  /* no border-radius here: the outline follows the element's own shape, so pills,
     chips and switches keep their form while focused (#153) */
}
/* ---- Controls (#153): buttons, chips, segments, switches, links. Each is defined here and
   nowhere else (tests/test_design_system.py); a component adds layout or a modifier. ----
   44px is the default target of every control: :where() has no weight, so a component's own
   size still wins. A control that has to look smaller takes .hit. */
:where(button, select, summary, textarea, input:not([type="checkbox"], [type="radio"], [type="file"], [type="hidden"])) {
  box-sizing: border-box; min-height: var(--fd-touch);
}
:where(button) { font: inherit; color: inherit; cursor: pointer; }
:where(button, select, summary, label, a[href], [role="button"], .tap) { touch-action: manipulation; -webkit-tap-highlight-color: transparent; }
/* A smaller look with a 44px target. It is ::before (a tooltip is ::after), so the element
   itself must not clip. */
.hit, .lnk.inline { position: relative; }
.hit::before, .lnk.inline::before {
  content: ""; position: absolute; left: 50%; top: 50%; transform: translate(-50%, -50%);
  width: max(100%, var(--fd-touch)); height: max(100%, var(--fd-touch));
}
/* Feedback for everything that can be clicked: a tint of the control's own text colour over
   whatever background it has, stronger while pressed, and a small dip. .tap marks a whole row,
   card or banner that acts as one button: it tints, but a wide surface does not shrink. The
   !important keeps a component's background shorthand from wiping the tint. */
:where(button, summary, a[href], [role="button"], .chip-btn, .tap) {
  transition: background-color var(--fd-dur-fast) var(--fd-ease), border-color var(--fd-dur-fast) var(--fd-ease),
    color var(--fd-dur-fast) var(--fd-ease), scale var(--fd-dur-fast) var(--fd-ease);
}
.tap, summary, [role="button"] { --fd-dip: 1; }
@media (hover: hover) {
  :is(button, summary, a[href], [role="button"], .chip-btn, .tap):not(:disabled, [aria-disabled="true"]):hover {
    background-image: linear-gradient(var(--fd-hover), var(--fd-hover)) !important;
  }
  :is(select, textarea, input):not(:disabled, :focus):hover { border-color: var(--fd-a300); }
}
:is(button, summary, a[href], [role="button"], .chip-btn, .tap):not(:disabled, [aria-disabled="true"]):active:not(:has(:is(button, a, label, select, fd-owner-chip):active)) {
  background-image: linear-gradient(var(--fd-press), var(--fd-press)) !important;
  scale: var(--fd-dip);
}
/* Buttons: a component only adds what differs. */
.btn {
  box-sizing: border-box; display: inline-flex; align-items: center; justify-content: center; gap: 6px;
  min-height: var(--fd-touch); padding: 0 16px; border: 1px solid transparent; border-radius: var(--fd-r-pill);
  background: var(--fd-a-fill); color: var(--fd-on-accent); font: inherit; font-weight: 500;
  text-decoration: none; cursor: pointer;
}
.btn.ghost { background: transparent; color: var(--fd-a-tx); border-color: var(--fd-a100); }
.btn.text { background: transparent; color: var(--fd-t2); padding: 0 12px; }
.btn.danger { background: transparent; color: var(--fd-danger-tx); border-color: color-mix(in srgb, var(--fd-danger) 30%, var(--fd-card)); }
.btn.sm { min-height: 36px; padding: 0 12px; font-size: var(--fd-fs-cap); }
/* A small button keeps the 44px target where the pointer is a finger. */
@media (pointer: coarse) { .btn.sm { min-height: var(--fd-touch); } }
.btn:disabled { opacity: .5; cursor: default; }
/* Icon button: a bare glyph on a round 44px target (back, close, settings, info, add). */
.ib {
  flex: none; box-sizing: border-box; display: inline-flex; align-items: center; justify-content: center;
  min-width: var(--fd-touch); min-height: var(--fd-touch); padding: 0; border: 0; border-radius: var(--fd-r-pill);
  background: transparent; cursor: pointer;
}
/* Text link as a control. .inline sits in running text: the line keeps its height, the finger its target. */
.lnk {
  display: inline-flex; align-items: center; min-height: var(--fd-touch); padding: 0 4px;
  border: 0; border-radius: var(--fd-r-sm); background: transparent; color: var(--fd-a-tx); font: inherit; font-weight: 500;
  text-align: left; text-decoration: underline; text-underline-offset: 2px; cursor: pointer;
}
.lnk.inline { min-height: 0; padding: 0; }
/* Choice chips: the one definition for pick-one / pick-many buttons (and a <label>
   wrapping a checkbox). A 44px target, one font weight so a selection never reflows the
   row, and selected = filled + check, never a faint tint alone. */
.chip-btn {
  box-sizing: border-box; position: relative; display: inline-flex; align-items: center; justify-content: center; gap: 6px;
  min-width: var(--fd-touch); max-width: 100%; min-height: var(--fd-touch); padding: 0 14px;
  border: 1px solid var(--fd-line); border-radius: var(--fd-r-pill);
  background: transparent; color: var(--fd-t1); font: inherit; font-size: var(--fd-fs-body); font-weight: 500; text-align: left;
  cursor: pointer;
}
.chip-btn:is([aria-pressed="true"], [aria-checked="true"], [aria-current="true"], [aria-current="step"], :has(> input:checked)) {
  background: var(--fd-a-fill); border-color: var(--fd-a-fill); color: var(--fd-on-accent);
}
.chip-btn:is([aria-pressed="true"], [aria-checked="true"], :has(> input:checked))::before { content: "✓"; flex: none; }
/* A chip that adds something (a person, a pot) instead of selecting it. */
.chip-btn.add { border-style: dashed; border-color: var(--fd-a300); color: var(--fd-a-tx); }
.chip-btn:disabled { opacity: .5; cursor: default; }
.chip-btn > input { position: absolute; inset: 0; margin: 0; opacity: 0; cursor: pointer; }
.chip-btn:has(> input:focus-visible) { outline: 2px solid var(--fd-a700); outline-offset: 2px; }
/* Segmented control: 2-4 short options of which exactly one is on (views, periods, tabs).
   The selected segment is filled; weight never changes, so nothing moves. State comes from
   the role: aria-selected on tabs, aria-checked on radios, aria-pressed on plain buttons. */
.seg {
  box-sizing: border-box; display: flex; gap: 2px; min-width: 0; max-width: 100%; padding: 3px;
  border: 1px solid var(--fd-line); border-radius: var(--fd-r-pill); background: var(--fd-sunk);
}
.seg > button {
  flex: 1 1 0; box-sizing: border-box; min-width: 0; min-height: var(--fd-touch); padding: 4px 12px;
  border: 0; border-radius: var(--fd-r-pill); background: transparent; color: var(--fd-t1);
  font: inherit; font-weight: 500; line-height: 1.2; text-align: center; cursor: pointer;
}
.seg > button:is([aria-selected="true"], [aria-checked="true"], [aria-pressed="true"]) { background: var(--fd-a-fill); color: var(--fd-on-accent); }
.seg > button:disabled { opacity: .5; cursor: default; }
/* Switch (role="switch"): a 52x32 track centred in a 44px target. */
.sw {
  flex: none; box-sizing: border-box; position: relative; width: 52px; min-width: 52px; height: var(--fd-touch); min-height: var(--fd-touch);
  margin: 0; padding: 0; border: 0; border-radius: var(--fd-r-pill); background: transparent; cursor: pointer;
  --fd-hover: transparent; --fd-press: transparent;
}
.sw::before {
  content: ""; box-sizing: border-box; position: absolute; left: 0; right: 0; top: calc(50% - 16px); height: 32px;
  border: 1px solid var(--fd-line); border-radius: var(--fd-r-pill); background: var(--fd-sunk);
  transition: background-color var(--fd-dur-fast) var(--fd-ease), border-color var(--fd-dur-fast) var(--fd-ease);
}
.sw::after {
  content: ""; position: absolute; left: 4px; top: calc(50% - 12px); width: 24px; height: 24px; border-radius: 50%;
  background: var(--fd-t3); transition: transform var(--fd-dur-fast) var(--fd-ease), background-color var(--fd-dur-fast) var(--fd-ease);
}
.sw[aria-checked="true"]::before { background: var(--fd-a-fill); border-color: var(--fd-a-fill); }
.sw[aria-checked="true"]::after { transform: translateX(20px); background: var(--fd-on-accent); }
.sw:disabled { opacity: .5; cursor: default; }
.sw:focus-visible { outline: none; }
.sw:focus-visible::before { outline: 2px solid var(--fd-a700); outline-offset: 2px; }
@media (hover: hover) { .sw:not(:disabled):hover::before { border-color: var(--fd-a500); } }
.sw:not(:disabled):active::before { border-color: var(--fd-a700); }
/* On an accent fill the state deepens the fill: a tint of the text would fade it. */
.btn:not(.ghost, .text, .danger), .chip-btn:is([aria-pressed="true"], [aria-checked="true"], [aria-current="true"], [aria-current="step"], :has(> input:checked)),
.seg > button:is([aria-selected="true"], [aria-checked="true"], [aria-pressed="true"]) {
  --fd-hover: transparent; --fd-press: color-mix(in srgb, var(--fd-a-away) 18%, transparent);
}
@media (hover: hover) {
  .btn:not(.ghost, .text, .danger):not(:disabled):hover { background: var(--fd-a-fill-hi); }
  .chip-btn:is([aria-pressed="true"], [aria-checked="true"], [aria-current="true"], [aria-current="step"], :has(> input:checked)):not(:disabled):hover { background: var(--fd-a-fill-hi); }
  .seg > button:is([aria-selected="true"], [aria-checked="true"], [aria-pressed="true"]):not(:disabled):hover { background: var(--fd-a-fill-hi); }
}
/* A page that re-reads what it shows (see refreshing()): the content stays, dimmed when it takes a moment. */
:host([aria-busy="true"]) .root { opacity: .6; transition: opacity var(--fd-dur-fast) var(--fd-ease) var(--fd-delay-busy); }
/* ---- Motion (#152) ----
   Layers: a scrim fades in and the box on it rises, once per node - a component that repaints
   an open layer keeps the node, or marks the new one .still. leaveLayer() takes a closed layer
   out of the way (.leaving) and removes it when it has faded. */
@keyframes fd-fade { from { opacity: 0; } }
@keyframes fd-rise { from { opacity: 0; transform: translateY(16px); } }
@keyframes fd-out { to { opacity: 0; } }
@keyframes fd-sink { to { transform: translateY(16px); } }
.scrim { animation: fd-fade var(--fd-dur) var(--fd-ease); }
.scrim > :is(.sheet, .dlg), .pop { animation: fd-rise var(--fd-dur) var(--fd-ease); }
.still, .still > * { animation: none !important; }
.leaving { pointer-events: none; animation: fd-out var(--fd-dur-fast) var(--fd-ease) forwards; }
.leaving > :is(.sheet, .dlg) { animation: fd-sink var(--fd-dur-fast) var(--fd-ease) forwards; }
/* Bar fills (markup from fillBar(), grown by playFills()): the layer clips to the track's
   rounded ends, so the bar inside scales without distorting them, and a marker on the track
   may still overhang it. */
.fill { position: absolute; inset: 0; overflow: hidden; border-radius: var(--fd-r-pill); }
.fill > i { display: block; width: 100%; height: 100%; background: var(--fd-a500); transform: scaleX(var(--v, 0)); transform-origin: 0 50%; }
/* Loading (markup from skeleton()): blocks of the size of what is coming, so the page does not
   jump when it arrives. The text is for screen readers only. */
.skels { display: grid; gap: 12px; }
.skels > span { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
.skel {
  display: block; height: 76px; border-radius: var(--fd-card-r);
  background: linear-gradient(90deg, var(--fd-sunk) 30%, var(--fd-line) 50%, var(--fd-sunk) 70%) 100% 0 / 300% 100%;
  animation: fd-shimmer var(--fd-dur-shimmer) linear infinite;
}
.skel.s { height: 44px; }
.skel.l { height: 168px; }
@keyframes fd-shimmer { to { background-position: 0 0; } }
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
   tier (short delay), data-tip-info = info tier (longer delay). Only on devices
   that hover (#154): shown on hover and keyboard focus there; touch users get the
   same text as aria-label and never a hidden box that could widen the page.
   --fd-tip-dx is set by clampTips() so the box stays inside the viewport. */
[data-tip], [data-tip-info] { position: relative; }
@media (hover: none) {
  [data-tip]::after, [data-tip-info]::after { content: none; display: none; }
}
[data-tip]::after, [data-tip-info]::after {
  content: attr(data-tip) attr(data-tip-info);
  position: absolute; left: 50%; top: calc(100% + 6px); transform: translateX(calc(-50% + var(--fd-tip-dx, 0px)));
  z-index: 30; width: max-content; max-width: 240px; padding: 5px 9px;
  border-radius: var(--fd-r-sm); font-size: var(--fd-fs-cap); font-weight: 400; line-height: 1.3;
  white-space: normal; text-align: left; pointer-events: none;
  background: var(--fd-card); color: var(--fd-t1);
  border: 1px solid var(--fd-line); border-left: 3px solid var(--fd-a500);
  box-shadow: var(--fd-sh2); opacity: 0; visibility: hidden;
  transition: opacity var(--fd-dur-fast) var(--fd-ease);
}
/* A hidden tooltip still counts as scrollable overflow: near a right edge it
   made the whole page scroll sideways on phones. Collapse it while hidden. */
[data-tip]:not(:hover):not(:focus-visible)::after,
[data-tip-info]:not(:hover):not(:focus-visible)::after { transform: scale(0); }
@media (hover: hover) {
  [data-tip]:hover::after { opacity: 1; visibility: visible; transition-delay: var(--fd-delay-tip); }
  [data-tip-info]:hover::after { opacity: 1; visibility: visible; transition-delay: var(--fd-delay-info); }
  [data-tip]:focus-visible::after, [data-tip-info]:focus-visible::after {
    opacity: 1; visibility: visible; transition-delay: var(--fd-delay-tip);
  }
}
@media (prefers-reduced-motion: reduce) {
  :host { --fd-dip: 1; }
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
 * Replace the $name placeholders of text in one pass: longest name first, so $n never
 * eats the start of $name, and a value is inserted literally (no $&, no second pass).
 */
function fill(text, vars) {
  const names = Object.keys(vars || {}).sort((a, b) => b.length - a.length);
  if (!names.length) return text;
  return text.replace(new RegExp(`\\$(${names.join("|")})`, "g"), (_, k) => String(vars[k]));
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
  return fill((strings && strings[key]) || key, vars);
}

/**
 * Synchronous translation — the cached value, else the English one, else the key.
 * Pre-warm the cache by calling t() once during component init.
 */
function tSync(key, vars = {}) {
  const own = _i18nCache[_resolveLang()] || {};
  return fill(own[key] || (_i18nCache.en || {})[key] || key, vars);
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

/** Language for dates: the given hass, else the panel's, else the browser's. */
function lang(hass) {
  const h = hass || (window._fd && window._fd._hass);
  return (h && h.language) || navigator.language || "de";
}

/** A person's shown name. */
function displayName(p) { return (p.display_name || "").trim() || p.name; }

/** Text of `key`, plus the server's own reason when the error carries one. */
function errDetail(e, key) {
  const detail = (e && e.body && (e.body.detail || e.body.error)) || (e && e.message) || "";
  return detail ? `${tSync(key)}: ${detail}` : tSync(key);
}

/** Ask the panel shell for a toast. */
function toast(el, message, type) {
  el.dispatchEvent(new CustomEvent("fd-toast", { bubbles: true, composed: true, detail: { message, type } }));
}

/** toast() for a full-screen layer: the panel's toast lies under it, so the layer echoes it. */
function layerToast(el, message, type) {
  toast(el, message, type);
  let box = el.shadowRoot.getElementById("wtoast");
  if (!box) {
    box = document.createElement("div");
    box.id = "wtoast";
    box.setAttribute("role", "status");
    box.style.cssText = "position:fixed;left:50%;bottom:24px;transform:translateX(-50%);z-index:5;"
      + "max-width:min(360px,calc(100vw - 32px));padding:10px 16px;border-radius:var(--fd-r-md);"
      + "background:var(--fd-t1);color:var(--fd-card);font-size:var(--fd-fs-sub);box-shadow:var(--fd-sh2);";
    el.shadowRoot.appendChild(box);
  }
  box.textContent = message;
  box.hidden = false;
  clearTimeout(el._wtoastT);
  el._wtoastT = setTimeout(() => { box.hidden = true; }, 3200);
}

let _planGate = null;
/** Plan gate (GET plan_wizard/gate), shared and cached for 60 s; null when unknown or not allowed. */
function planGate(hass) {
  if (!_planGate || Date.now() - _planGate.at > 60000) {
    _planGate = { at: Date.now(), p: hass.callApi("GET", "finance_dashboard/plan_wizard/gate").catch(() => null) };
  }
  return _planGate.p;
}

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
 * Keep a CSS tooltip (data-tip / data-tip-info ::after) inside the viewport (#154):
 * on hover or focus, measure the box and shift it with --fd-tip-dx. One listener
 * pair on the document reaches every shadow root through composedPath().
 */
function clampTip(el) {
  const cs = getComputedStyle(el, "::after");
  if (!cs || cs.content === "none") return;
  const px = (v) => parseFloat(v) || 0;
  const w = px(cs.width) + px(cs.paddingLeft) + px(cs.paddingRight) + px(cs.borderLeftWidth) + px(cs.borderRightWidth);
  if (!w) return;
  const r = el.getBoundingClientRect();
  const vw = document.documentElement.clientWidth || window.innerWidth;
  const left = r.left + r.width / 2 - w / 2;
  const m = 8;
  const dx = left < m ? m - left : left + w > vw - m ? vw - m - (left + w) : 0;
  el.style.setProperty("--fd-tip-dx", `${Math.round(dx)}px`);
}
function _tipTarget(ev) {
  for (const n of ev.composedPath ? ev.composedPath() : []) {
    if (n instanceof Element && (n.hasAttribute("data-tip") || n.hasAttribute("data-tip-info"))) return n;
  }
  return null;
}
if (!window.__fdTipClamp && typeof document !== "undefined") {
  window.__fdTipClamp = true;
  // iOS WebKit applies :active only where a touch listener exists: the pressed state (#153).
  document.addEventListener("touchstart", () => {}, { passive: true });
  for (const type of ["pointerover", "focusin"]) {
    document.addEventListener(type, (ev) => { const el = _tipTarget(ev); if (el) clampTip(el); }, true);
  }
}

// ---- keyboard and focus helpers (one implementation for every dialog) ----

/** True when a key event comes from a text entry: Esc there belongs to the field. */
function isTextTarget(ev) {
  const el = ev && (ev.composedPath ? ev.composedPath()[0] : ev.target);
  if (!el || el.nodeType !== 1) return false;
  return /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName) || !!el.isContentEditable;
}

/** The focused element, followed through open shadow roots. */
function deepActive(root) {
  let a = (root || document).activeElement;
  while (a && a.shadowRoot && a.shadowRoot.activeElement) a = a.shadowRoot.activeElement;
  return a || null;
}

/** True when node sits inside container, also across shadow boundaries. */
function deepContains(container, node) {
  for (let n = node; n; n = n.parentNode || n.host) {
    if (n === container) return true;
  }
  return false;
}

const _FOCUSABLE = 'button, input, select, textarea, a[href], [tabindex]:not([tabindex="-1"])';

/** Visible, enabled tab stops of container in DOM order, including open shadow roots. */
function focusables(container) {
  const out = [];
  const visit = (node) => {
    for (const el of node.children || []) {
      if (el.hidden || el.inert || el.getAttribute("aria-hidden") === "true") continue;
      if (el.matches(_FOCUSABLE) && !el.disabled && el.getAttribute("tabindex") !== "-1"
        && !(el.tagName === "INPUT" && el.type === "hidden") && el.getClientRects().length) out.push(el);
      if (el.shadowRoot) visit(el.shadowRoot);
      visit(el);
    }
  };
  if (container) visit(container);
  return out;
}

/** Focus rests on the container or an untabbable element ahead of the first tabbable one. */
function _beforeFirst(act, first, tabbables) {
  if (!act || tabbables.includes(act) || !act.getRootNode || act.getRootNode() !== first.getRootNode()) return false;
  return !!(first.compareDocumentPosition(act) & Node.DOCUMENT_POSITION_PRECEDING);
}

/**
 * Keep Tab inside an aria-modal container: wrap last -> first and
 * (Shift) first -> last, and pull focus back in when it sits outside.
 * Returns true when it moved focus itself.
 */
function trapTab(ev, container) {
  if (!ev || ev.key !== "Tab" || !container || ev.ctrlKey || ev.metaKey || ev.altKey) return false;
  const f = focusables(container);
  if (!f.length) { ev.preventDefault(); return true; }
  const act = deepActive(container.getRootNode ? container.getRootNode() : document);
  const first = f[0], last = f[f.length - 1];
  let to = null;
  if (!deepContains(container, act)) to = ev.shiftKey ? last : first;
  else if (ev.shiftKey && (act === first || _beforeFirst(act, first, f))) to = last;
  else if (!ev.shiftKey && act === last) to = first;
  if (!to) return false;
  ev.preventDefault();
  to.focus();
  return true;
}

/**
 * Selector of the control that has focus in root, so a full re-render can
 * hand it back. attrs lists the identifying attributes; "a+b" means both
 * together (an index alone is not unique, e.g. data-pot-acc+data-key).
 */
function focusKey(root, attrs) {
  return keyOf(root && root.activeElement, attrs);
}

/** Selector that finds el's replacement after a re-render ("" when attrs cannot tell it). */
function keyOf(el, attrs) {
  if (!el || el.nodeType !== 1) return "";
  const q = (v) => (window.CSS && CSS.escape ? CSS.escape(v) : String(v).replace(/["\\]/g, "\\$&"));
  if (el.id) return `#${q(el.id)}`;
  for (const spec of attrs || []) {
    const names = spec.split("+");
    if (names.every((n) => el.hasAttribute(n))) return names.map((n) => `[${n}="${q(el.getAttribute(n))}"]`).join("");
  }
  return "";
}

/**
 * Run a page's reload() while its content stays on screen: the host carries
 * aria-busy (dimmed by SHARED_CSS) until the last running reload has ended.
 */
async function refreshing(el, load) {
  el._refreshes = (el._refreshes || 0) + 1;
  el.setAttribute("aria-busy", "true");
  try { return await load(); }
  finally { if (!--el._refreshes) el.removeAttribute("aria-busy"); }
}

// ---- motion (#152) ----

/** True when the user asked for less motion. */
function calm() {
  return !!window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}

/**
 * Remove a layer that has just been closed. It stays for one short fade, but only as a
 * picture: inert, hidden from assistive tech, no longer clickable and without the ids and
 * data attributes a component looks its nodes up by. `slot` is the container the component
 * refills: the picture moves behind it (into it, when it is a shadow root), so neither a
 * repaint nor a layer opened meanwhile touches it.
 */
function leaveLayer(el, slot) {
  if (!el || el.classList.contains("leaving")) return;
  if (calm()) { el.remove(); return; }
  const tops = [el, ...el.children].map((n) => [n, n.scrollTop]);
  el.inert = true;
  el.setAttribute("aria-hidden", "true");
  el.classList.remove("still");
  for (const n of [el, ...el.querySelectorAll("*")]) {
    for (const a of [...n.attributes]) if (a.name === "id" || a.name.startsWith("data-")) n.removeAttribute(a.name);
  }
  el.classList.add("leaving");
  if (slot) {
    if (slot.host) slot.append(el); else slot.after(el);
    for (const [n, y] of tops) if (y) n.scrollTop = y;
  }
  el.addEventListener("animationend", (ev) => { if (ev.target === el) el.remove(); });
  setTimeout(() => el.remove(), 400); // a hidden tab never ends an animation
}

/**
 * The fill of a bar whose track is positioned: `ratio` 0..1, `key` names the bar within its
 * component, `color` any CSS colour. playFills() animates it after the paint.
 */
function fillBar(key, ratio, color) {
  const v = Math.max(0, Math.min(1, Number(ratio) || 0));
  return `<span class="fill" data-fill="${escHtml(key)}" style="--v:${v.toFixed(4)}"><i${color ? ` style="background:${color}"` : ""}></i></span>`;
}

/**
 * Grow the bars under root to their new value: from the value they had before this paint, or
 * from zero the first time. A bar whose value did not change does not move. `seen` is the
 * component's own Map, kept across its repaints.
 */
function playFills(root, seen) {
  const still = calm();
  let css = null;
  for (const el of root.querySelectorAll("[data-fill]")) {
    const to = Number(el.style.getPropertyValue("--v")) || 0;
    const from = seen.get(el.dataset.fill) || 0;
    seen.set(el.dataset.fill, to);
    if (still || from === to || !el.firstElementChild?.animate) continue;
    css = css || getComputedStyle(el);
    el.firstElementChild.animate([{ transform: `scaleX(${from})` }, { transform: `scaleX(${to})` }], {
      duration: (parseFloat(css.getPropertyValue("--fd-dur-slow")) || 0) * 1000,
      easing: css.getPropertyValue("--fd-ease").trim() || "ease",
    });
  }
}

/** Placeholder while a page loads: one block per letter of shape (s row, m card, l tall card). */
function skeleton(text, shape) {
  const blocks = [...shape].map((c) => `<i class="skel ${c}"></i>`).join("");
  return `<div class="skels" role="status"><span>${escHtml(text)}</span>${blocks}</div>`;
}

/** Focus the control behind key again; a gone or disabled one falls back to fallbackSel. */
function restoreFocus(root, key, fallbackSel) {
  if (!root || !key) return false;
  let el = null;
  try { el = root.querySelector(key); } catch (_) { el = null; }
  if (!el || el.disabled) el = fallbackSel ? root.querySelector(fallbackSel) : null;
  if (!el) return false;
  el.focus({ preventScroll: true });
  return true;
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
  money,
  numFmt,
  pct,
  CAT_COLORS,
  CAT_LABELS,
  CAT_ICONS,
  catLabel,
  isIncomeCat,
  MEMBER_COLORS,
  SHARED_CSS,
  SCALE_TOKENS,
  MOTION_TOKENS,
  t,
  tSync,
  fill,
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
  isTextTarget,
  deepActive,
  trapTab,
  focusKey,
  keyOf,
  restoreFocus,
  refreshing,
  calm,
  leaveLayer,
  fillBar,
  playFills,
  skeleton,
  lang,
  displayName,
  errDetail,
  toast,
  layerToast,
  planGate,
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
