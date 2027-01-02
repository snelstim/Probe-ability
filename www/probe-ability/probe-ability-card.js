/**
 * Probe-ability Card v0.13.5
 *
 * Custom Lovelace card for the Probe-ability integration.
 * Shows cook status, predictions, and lets you start/stop cooks.
 *
 * Features:
 *  - Individual mode: up to 4 independent probes (e.g. 4 steaks), each in its
 *    own tile — stacked, side by side or in a 2-column grid (probe_layout),
 *    optionally folding to a one-line summary (collapsible).  Probes are
 *    numbered by their slot in the integration (probe 4 is probe_index 3
 *    even when probes 2 and 3 are unused; the probe_sensors attribute says
 *    which slots exist) and called "Probe N" unless named in the
 *    integration's Reconfigure dialog (e.g. "Green") — names arrive in the
 *    probe_names sensor attribute.
 *  - Combined mode: multiple probes on one cook (e.g. brisket)
 *  - Circular SVG timer with two display modes:
 *      ⏱ Countdown — ring drains as time passes
 *      🌡 Temp-up  — ring fills as temperature rises toward target
 *  - Graph view (view: graph, or the toggle on the card): the cook's
 *    temperature history with a dashed forecast to the target, an uncertainty
 *    band, the target and pull temperatures and the ETA.
 *
 * Installation (via HACS — recommended):
 *   Add as a Lovelace resource:
 *     URL: /probe_ability/probe-ability-card.js
 *     Type: JavaScript Module
 *
 * Card config:
 *   type: custom:probe-ability-card
 *   entity: sensor.probe_ability_time_remaining
 *   entry_id: <your_entry_id>                               (optional: taken from
 *                   the entity's own instance; only to override it)
 *   probe_layout: vertical | horizontal | grid              (optional)
 *   collapsible: true | false                               (optional)
 *   hide_when_no_data: true | false                         (optional: when idle
 *                   and no probe is reporting, show a slim line instead of the
 *                   "No probe sensors available" warning)
 *   graph_include_ambient: true | false                     (optional: fit the
 *                   graph's temperature axis to the ambient line too)
 *   view: ring | graph                                      (optional: countdown
 *                   ring, or temperature history with a forecast)
 *   probe_sensors: [sensor.a, sensor.d]                     (optional: show only
 *                   these probes, named by their sensor entity id)
 */

const CARD_VERSION = "0.13.5";

// ─── Localisation ────────────────────────────────────────────────────────────
//
// Every string lives in the integration's translations/<lang>.json, next to
// the config flow and entity names: the card's under selector.card, the
// preset display names under selector.preset_category / preset_cut /
// preset_doneness (hassfest only accepts known top-level sections; a
// selector's options map is free-form).  The card fetches them over the
// websocket (frontend/get_translations) — Home Assistant fills keys missing
// from a language with English, so the card needs no fallback table.
//
// See docs/TRANSLATIONS.md for the full guide.

// Current UI language — set from hass.language at the start of every render.
// Module-level (not per-instance) is fine: hass.language is a single global
// user preference, so all cards on the page share it.
let _lang = "en";
let _locale = "en";

function _setLang(hass) {
  _locale = hass?.language || "en";
  _lang = _locale;
}

// Fetched strings per language: { "card.options.start_cook": "Start Cook", … }
const _strings = {};
const _stringsPending = {};
const _STRINGS_PREFIX = "component.probe_ability.selector.";

// Load the strings for hass.language once; concurrent callers share the fetch.
// A failed fetch caches an empty table so the card still renders (showing
// keys) instead of retrying on every update.
function _loadStrings(hass) {
  const lang = hass?.language || "en";
  if (_strings[lang]) return Promise.resolve(_strings[lang]);
  if (!_stringsPending[lang]) {
    _stringsPending[lang] = hass
      .callWS({
        type: "frontend/get_translations",
        language: lang,
        category: "selector",
        integration: "probe_ability",
      })
      .then((r) => r?.resources || {})
      .catch((err) => {
        console.warn("Probe-ability: could not load translations", err);
        return {};
      })
      .then((resources) => {
        const table = {};
        for (const [k, v] of Object.entries(resources)) {
          if (k.startsWith(_STRINGS_PREFIX)) table[k.slice(_STRINGS_PREFIX.length)] = v;
        }
        _strings[lang] = table;
        delete _stringsPending[lang];
        return table;
      });
  }
  return _stringsPending[lang];
}

// Translate `key`, interpolating {placeholder} tokens from `vars`.
// Falls back to the raw key, so a missing entry is never fatal.
function t(key, vars) {
  const s = _strings[_lang]?.[`card.options.${key}`] ?? key;
  return vars ? s.replace(/\{(\w+)\}/g, (_, k) => (vars[k] != null ? vars[k] : `{${k}}`)) : s;
}

// Localised display label for a preset object; `level` is "category", "cut"
// or "doneness".  The English `label` in cook_presets.json stays canonical —
// it feeds the backend cook_name and ml_predictor's lookup table (see
// _makeCookName), so it MUST NOT change per language; translations only
// change what is shown.
function _displayLabel(obj, level) {
  if (!obj) return "";
  return _strings[_lang]?.[`preset_${level}.options.${obj.id}`] || _esc(obj.label);
}

// Text the user typed (cut names, timer descriptions) for use in markup.
function _esc(text) {
  return String(text ?? "").replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
}

// ─── Preset data (loaded async from cook_presets.json) ───────────────────────
//
// _presets is:  null  = still loading
//               false = failed to load (card falls back to manual temp entry)
//               object = loaded successfully
//
// To add or edit presets edit  www/probe-ability/cook_presets.json  only.
// Python (ml_predictor.py) reads the same file, so no Python changes needed.

let _presets = null;
let _presetsWaiters = [];

function _loadPresets() {
  if (_presets !== null) return Promise.resolve(_presets);
  return new Promise((resolve) => {
    _presetsWaiters.push(resolve);
    if (_presetsWaiters.length === 1) {
      fetch("/probe_ability/cook_presets.json")
        .then((r) => r.json())
        .then((d) => {
          _builtInPresets = d;
          _mergeCuts();
          _presetsWaiters.forEach((fn) => fn(d));
          _presetsWaiters = [];
        })
        .catch(() => {
          _presets = false;
          _presetsWaiters.forEach((fn) => fn(false));
          _presetsWaiters = [];
        });
    }
  });
}

// ─── The user's own cuts and hidden cuts ─────────────────────────────────────
//
// Kept by the integration (cuts.py) so every browser shows the same list.  One
// subscription per page delivers { hidden: ["beef/flank"], custom: [cut …],
// levels: { "beef/sirloin": [doneness …] } } (levels: changed built-in cuts),
// and _presets becomes the built-in presets with those applied: custom cuts
// carry custom: true, hidden ones hidden: true (they stay in the data so a slot
// or a running cook that already uses one keeps its name).

let _builtInPresets = null;
let _userCuts = { hidden: [], custom: [] };
let _cutsConnection = null;          // the connection subscribed on
const _cards = new Set();            // cards on the page, refreshed on a change
const _cutListeners = new Set();     // open "Meat cuts" dialogs

function _mergeCuts() {
  if (!_builtInPresets) return;
  const hidden = new Set(_userCuts.hidden || []);
  _presets = {
    ..._builtInPresets,
    categories: _builtInPresets.categories.map((cat) => ({
      ...cat,
      cuts: [
        ...cat.cuts.map((c) => {
          const levels = _userCuts.levels?.[`${cat.id}/${c.id}`];
          return levels ? { ...c, doneness: levels, changed: true } : c;
        }),
        ...(_userCuts.custom || []).filter((c) => c.category === cat.id).map((c) => ({ ...c, custom: true })),
      ].map((c) => ({ ...c, hidden: hidden.has(`${cat.id}/${c.id}`) })),
    })),
  };
}

function _subscribeCuts(hass) {
  const conn = hass?.connection;
  if (!conn?.subscribeMessage || conn === _cutsConnection) return;
  _cutsConnection = conn;
  conn.subscribeMessage((msg) => {
    _userCuts = msg;
    _mergeCuts();
    _cards.forEach((card) => card._refreshIdle());
    _cutListeners.forEach((fn) => fn());
  }, { type: "probe_ability/cuts/subscribe" }).catch((err) => {
    // Integration not loaded (yet), or older than this card: built-in cuts only.
    _cutsConnection = null;
    console.warn("Probe-ability: could not load your meat cuts", err);
  });
}

// Generate the cook_name string that is sent to the start_cook service and
// stored on the Python predictor.  Must match the formula in ml_predictor.py:
//   f"{cat['label']} {cut['label']} {don['label']}"
// INVARIANT: this uses the canonical English `.label` (NOT _displayLabel) so the
// cook_name is language-independent and keeps matching ml_predictor's lookup
// table.  Never swap these to localised labels.
function _makeCookName(category, cut, doneness) {
  // Degrades gracefully so a typed temperature keeps the meat identity:
  //   category+cut+doneness → "Beef Burger Medium"  (full preset)
  //   category+cut          → "Beef Burger"         (typed temperature: the model
  //                           uses the cut and the doneness nearest the target)
  //   category only         → "Beef"
  //   nothing               → "Custom"
  // ml_predictor.resolve_meat() understands all four forms.
  if (!_presets || !category) return "Custom";
  const catObj = _presets.categories.find((c) => c.id === category);
  if (!catObj) return "Custom";
  const cutObj = cut ? catObj.cuts.find((c) => c.id === cut) : null;
  const donObj = cutObj && doneness ? cutObj.doneness.find((d) => d.id === doneness) : null;
  if (cutObj && donObj) return `${catObj.label} ${cutObj.label} ${donObj.label}`;
  if (cutObj) return `${catObj.label} ${cutObj.label}`;
  return catObj.label;
}

// Render the 3-step hierarchical preset selector for one idle slot.
//   idSuffix  — unique string used as suffix for all element IDs and data-slot
//   slotState — { category, cut, doneness, temp }
//
// Step 1: row of icon-pill buttons (one per category)
// Step 2: cut <select> — appears after a category is chosen
// Step 3: doneness <select> — appears after a cut is chosen (skipped for
//         single-doneness cuts, which are auto-selected)
function _presetSelector(idSuffix, slotState, unit = "C") {
  const selStyle = `width:100%;box-sizing:border-box;padding:10px 12px;
    border:1px solid var(--divider-color);border-radius:8px;font-size:0.95em;
    background:var(--card-background-color);color:var(--primary-text-color);cursor:pointer;`;

  if (!_presets) {
    return `<div style="font-size:0.85em;color:var(--secondary-text-color);padding:8px 0;">
      ${t("loading_presets")}</div>`;
  }

  const { category, cut, doneness } = slotState;

  // Step 1 — category pill buttons
  // A category with every cut hidden is hidden too, unless it is in use here.
  const catBtns = _presets.categories
    .filter((c) => c.id === category || c.cuts.some((x) => !x.hidden))
    .map((c) => {
      const sel = c.id === category;
      return `<button
        data-action="cat" data-slot="${idSuffix}" data-val="${c.id}"
        style="padding:6px 10px;border-radius:20px;font-size:0.82em;cursor:pointer;
               border:1px solid ${sel ? "var(--primary-color)" : "var(--divider-color)"};
               background:${sel ? "var(--primary-color)" : "var(--card-background-color)"};
               color:${sel ? "var(--text-primary-color)" : "var(--primary-text-color)"};
               font-weight:${sel ? "600" : "400"};">
        ${c.icon} ${_displayLabel(c, "category")}
      </button>`;
    })
    .join("");
  let html = `<div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:10px;">${catBtns}
    <button data-pa-action="cuts" title="${t("cuts_edit")}" aria-label="${t("cuts_edit")}"
      style="padding:4px 8px;border-radius:20px;cursor:pointer;border:1px dashed var(--divider-color);
             background:none;color:var(--secondary-text-color);">
      <ha-icon icon="mdi:pencil" style="--mdc-icon-size:16px;"></ha-icon>
    </button></div>`;

  if (!category) return html;

  // Step 2 — cut dropdown
  const catObj = _presets.categories.find((c) => c.id === category);
  if (!catObj) return html;

  const cutOpts = catObj.cuts
    .filter((c) => !c.hidden || c.id === cut)
    .map((c) => `<option value="${c.id}"${c.id === cut ? " selected" : ""}>${_displayLabel(c, "cut")}</option>`)
    .join("");
  html += `<div style="margin-bottom:8px;">
    <select id="cp-cut-${idSuffix}" style="${selStyle}">
      <option value="">${t("select_cut")}</option>
      ${cutOpts}
    </select>
  </div>`;

  if (!cut) return html;

  // Step 3 — doneness dropdown (omitted for single-doneness cuts)
  const cutObj = catObj.cuts.find((c) => c.id === cut);
  if (!cutObj || cutObj.doneness.length <= 1) return html;

  const donOpts = cutObj.doneness
    .map(
      (d) =>
        `<option value="${d.id}"${d.id === doneness ? " selected" : ""}>${_displayLabel(d, "doneness")} (${_toDisp(d.temp, unit)}${_unitLabel(unit)})</option>`
    )
    .join("");
  html += `<div style="margin-bottom:8px;">
    <select id="cp-don-${idSuffix}" style="${selStyle}">
      <option value="">${t("select_doneness")}</option>
      ${donOpts}
    </select>
  </div>`;

  return html;
}

// SVG ring constants (r=50, cx=cy=60)
const CIRC = 314.16; // 2π × 50

// Most probes one integration instance can have (internal_sensor … internal_sensor_4).
const MAX_PROBES = 4;

// Graph view: how often a render may re-fetch the history (the integration
// records a reading about every 30 s), and a per-page counter that keeps the
// SVG clip-path ids of several cards apart.
const GRAPH_REFRESH_MS = 25000;
let _graphSeq = 0;

// Elements the views attach listeners to.  _morph keeps them across renders
// only when their identity is unchanged (see _sameIdentity).
const _INTERACTIVE = "button, select, input, [data-toggle-probe], #cp-ring-container";
// Attributes the wiring code adds to elements (not part of the markup); the
// morph leaves them alone so a kept element stays wired exactly once.
const _WIRING_ATTRS = new Set(["data-wired", "data-shown", "data-next", "data-confirm-label"]);
// Same id and the same data-* attributes (other than the wiring ones): the
// listeners of `a` mean the same thing for `b`.  Buttons that do different
// things at the same spot (a probe tile's Start, then its Stop) must differ in
// a data-* attribute (data-action), or the old button — and its Start
// listener — would be kept and Stop would never work.
function _sameIdentity(a, b) {
  if (a.id !== b.id) return false;
  const data = (el) => Array.from(el.attributes)
    .filter(({ name }) => name.startsWith("data-") && !_WIRING_ATTRS.has(name))
    .map(({ name, value }) => `${name}=${value}`).sort().join("&");
  return data(a) === data(b);
}

// Card-config key of the target-temp helper for probe index i.
const _targetKey = (i) => (i === 0 ? "target_temp_entity" : `target_temp_entity_${i + 1}`);

// Data-collection phase: readings needed before the first prediction, the
// assumed reading interval, and the data span the predictor waits for.  The
// span is only the fallback for a backend without collect_progress (before
// 0.12.5 the wait was a fixed 10 minutes; now it depends on the cook).
const NEEDED_READINGS = 10;
const READING_INTERVAL_S = 30;
const REQUIRED_SPAN_S = 600;

// Collecting status for one probe: {pct, text} for a single progress bar.
// progress / waitingRise come from the backend (collect_progress /
// collect_waiting_rise); without them, estimate from the reading count.
function collectStatus(count, progress, waitingRise) {
  if (count < NEEDED_READINGS) {
    const pct = progress != null ? progress : (count / NEEDED_READINGS) * 100;
    return { pct, text: t("readings", { count, needed: NEEDED_READINGS }) };
  }
  if (progress != null) {
    return { pct: progress, text: waitingRise ? t("waiting_for_rise") : t("building_span") };
  }
  const elapsedS = count * READING_INTERVAL_S;
  const spanRemainS = Math.max(0, REQUIRED_SPAN_S - elapsedS);
  const readyAt = spanRemainS > 0 ? etaFromMinutes(spanRemainS / 60) : "";
  return {
    pct: Math.min((elapsedS / REQUIRED_SPAN_S) * 100, 100),
    text: readyAt ? `${t("building_span")} ${t("ready_at", { time: readyAt })}` : t("building_span"),
  };
}

// A sensor that stays unusable this long has lost its signal.  Bluetooth
// probes drop out for a few seconds in normal use; same grace as the
// integration (_BLUETOOTH_GRACE_SECONDS).
const SIGNAL_GRACE_MS = 60000;

// Brand logo — inline SVG so it works without any extra file reference.
// A unique clipPath id avoids collisions when multiple cards are on the same page.
const LOGO_SVG = `<svg width="32" height="32" viewBox="0 0 200 200" xmlns="http://www.w3.org/2000/svg" style="flex-shrink:0;">
  <circle cx="100" cy="100" r="95" fill="none" stroke="#e8622a" stroke-width="10"/>
  <clipPath id="pa-logo-clip">
    <circle cx="100" cy="100" r="88"/>
  </clipPath>
  <g clip-path="url(#pa-logo-clip)">
    <path d="M5 65 C30 50 50 30 75 40 C100 50 115 80 140 75 C165 70 180 55 195 60" fill="none" stroke="#e8622a" stroke-width="10" stroke-linecap="round"/>
    <path d="M5 100 C25 90 45 75 70 88 C95 101 115 125 140 115 C160 107 178 90 195 98" fill="none" stroke="#f0a882" stroke-width="10" stroke-linecap="round"/>
    <path d="M5 138 C28 132 50 120 72 128 C94 136 115 155 140 148 C162 141 178 128 195 133" fill="none" stroke="#f0a882" stroke-width="10" stroke-linecap="round"/>
  </g>
</svg>`;

// ─── Temperature unit helpers ─────────────────────────────────────────────────

function _cToF(c) { return Math.round(c * 9 / 5 + 32); }
function _fToC(f) { return (f - 32) * 5 / 9; }
function _toDisp(c, unit) { return unit === "F" ? _cToF(c) : c; }
function _fromDisp(v, unit) { return unit === "F" ? _fToC(v) : v; }
function _unitLabel(unit) { return unit === "F" ? "°F" : "°C"; }

// Graph smoothing.  Probe readings are noisy and quantised, so the history line
// is lightly averaged (a 5-point triangular kernel; the newest reading is kept
// exactly so the line ends on the true current value) and drawn as a monotone
// cubic spline (Fritsch–Carlson), which cannot overshoot the data.
function _smoothSeries(ys) {
  if (ys.length < 8) return ys.slice();
  const k = [1, 2, 3, 2, 1];
  return ys.map((y, i) => {
    if (i === ys.length - 1) return y;
    let sum = 0, wsum = 0;
    for (let d = -2; d <= 2; d++) {
      const j = i + d;
      if (j < 0 || j >= ys.length) continue;
      sum += ys[j] * k[d + 2];
      wsum += k[d + 2];
    }
    return sum / wsum;
  });
}

function _smoothPath(pts) {
  const n = pts.length;
  const p = (x, y) => `${x.toFixed(1)} ${y.toFixed(1)}`;
  if (n < 3) return pts.map(([x, y], i) => `${i ? "L" : "M"}${p(x, y)}`).join(" ");
  const dx = [], m = [];
  for (let i = 0; i < n - 1; i++) {
    dx[i] = pts[i + 1][0] - pts[i][0];
    m[i] = dx[i] === 0 ? 0 : (pts[i + 1][1] - pts[i][1]) / dx[i];
  }
  const tan = [m[0]];
  for (let i = 1; i < n - 1; i++) tan[i] = m[i - 1] * m[i] <= 0 ? 0 : (m[i - 1] + m[i]) / 2;
  tan[n - 1] = m[n - 2];
  for (let i = 0; i < n - 1; i++) {
    if (m[i] === 0) { tan[i] = 0; tan[i + 1] = 0; continue; }
    const a = tan[i] / m[i], b = tan[i + 1] / m[i], s2 = a * a + b * b;
    if (s2 > 9) {
      const c = 3 / Math.sqrt(s2);
      tan[i] = c * a * m[i];
      tan[i + 1] = c * b * m[i];
    }
  }
  let d = `M${p(pts[0][0], pts[0][1])}`;
  for (let i = 0; i < n - 1; i++) {
    const h = dx[i] / 3;
    d += `C${p(pts[i][0] + h, pts[i][1] + tan[i] * h)} ${p(pts[i + 1][0] - h, pts[i + 1][1] - tan[i + 1] * h)} ${p(pts[i + 1][0], pts[i + 1][1])}`;
  }
  return d;
}

// ─── Helpers ──────────────────────────────────────────────────────────────────

function formatTime(minutes) {
  if (minutes == null || isNaN(minutes)) return "—";
  if (minutes >= 60) {
    const h = Math.floor(minutes / 60);
    const m = Math.round(minutes % 60);
    return `${h}${t("hours_short")} ${m}${t("minutes_short")}`;
  }
  return `${Math.round(minutes)}${t("minutes_short")}`;
}

function etaFromMinutes(minutes) {
  if (!minutes || isNaN(minutes) || minutes <= 0) return "";
  const d = new Date(Date.now() + minutes * 60 * 1000);
  return d.toLocaleTimeString(_locale, { hour: "2-digit", minute: "2-digit" });
}

// Time left on a timer: hours and minutes, seconds for the last minute.
function _timerLeft(dueTs) {
  const s = Math.max(0, Math.round(dueTs - Date.now() / 1000));
  return s < 60 ? `${s}${t("seconds_short")}` : formatTime(Math.ceil(s / 60));
}

function _clock(ts) {
  return new Date(ts * 1000).toLocaleTimeString(_locale, { hour: "2-digit", minute: "2-digit" });
}

function tempInput(id, value, unit = "C") {
  const min = unit === "F" ? 86 : 30;
  const max = unit === "F" ? 392 : 200;
  return `<input id="${id}" type="number" value="${value}" min="${min}" max="${max}" step="${unit === "F" ? 1 : 0.5}"
    style="width:100%;box-sizing:border-box;padding:10px 12px;border:1px solid var(--divider-color);
           border-radius:8px;font-size:1em;background:var(--card-background-color);
           color:var(--primary-text-color);" />`;
}

function modeToggle(current) {
  const btns = ["combined", "individual"].map((m) => {
    const active = current === m;
    return `<button data-mode="${m}"
      style="flex:1;padding:8px;border:1px solid var(--divider-color);border-radius:8px;
             background:${active ? "var(--primary-color)" : "var(--card-background-color)"};
             color:${active ? "var(--text-primary-color)" : "var(--primary-text-color)"};
             font-size:0.85em;cursor:pointer;font-weight:${active ? "600" : "400"};">
      ${m === "combined" ? t("combined") : t("individual_toggle")}
    </button>`;
  });
  return `<div id="cp-mode-toggle" style="display:flex;gap:8px;margin-bottom:16px;">${btns.join("")}</div>`;
}

// ─── Dialogs ──────────────────────────────────────────────────────────────────
//
// The timer and cuts forms are native <dialog>s on document.body, outside the
// card: a running cook redraws the card with every reading, which would fight
// with a form inside it.

const _DIALOG_CSS = `
  /* Not --divider-color: some themes make it all but invisible on a card */
  .pa-dialog { --pa-border:color-mix(in srgb, var(--primary-text-color, #212121) 40%, transparent); width:min(440px, calc(100vw - 24px)); max-height:calc(100dvh - 24px); box-sizing:border-box;
    padding:0; border:none; border-radius:16px; overflow:hidden auto; font-size:16px; line-height:1.4;
    font-family:var(--ha-font-family-body, var(--paper-font-body1_-_font-family, Roboto, system-ui, sans-serif));
    background:var(--card-background-color, #fff); color:var(--primary-text-color, #212121); }
  .pa-dialog::backdrop { background:rgba(0,0,0,0.5); }
  .pa-dialog form { padding:20px; display:flex; flex-direction:column; gap:14px; }
  .pa-dialog h2 { margin:0; font-size:1.2em; font-weight:500; overflow-wrap:anywhere; }
  .pa-dialog label.pa-field { display:block; font-size:0.85em; color:var(--secondary-text-color); }
  .pa-dialog label.pa-field > input, .pa-dialog label.pa-field > select { display:block; margin-top:4px; }
  .pa-dialog input:not([type=checkbox]), .pa-dialog select { width:100%; box-sizing:border-box; padding:10px 12px;
    border:1px solid var(--pa-border); border-radius:8px; font:inherit; font-size:16px;
    background:var(--card-background-color); color:var(--primary-text-color); }
  .pa-dialog input[type=checkbox] { width:20px; height:20px; margin:0; flex-shrink:0; accent-color:var(--primary-color); }
  .pa-dialog button { font:inherit; font-size:0.9em; cursor:pointer; padding:10px 16px; border-radius:8px;
    border:1px solid var(--pa-border); background:none; color:var(--primary-text-color); }
  .pa-dialog button.pa-primary { border-color:var(--primary-color); background:var(--primary-color);
    color:var(--text-primary-color); font-weight:500; }
  .pa-dialog button.pa-icon { padding:8px; border:none; color:var(--secondary-text-color); line-height:0; }
  .pa-dialog button:disabled { opacity:0.5; }
  .pa-dialog .pa-row { display:flex; gap:10px; align-items:center; }
  .pa-dialog .pa-row > .pa-field { flex:1; min-width:0; }
  .pa-dialog .pa-hint { font-size:0.8em; color:var(--secondary-text-color); }
  .pa-dialog .pa-error { font-size:0.85em; color:var(--error-color); }
  .pa-dialog .pa-error:empty { display:none; }
  .pa-dialog .pa-end { display:flex; justify-content:flex-end; gap:8px; }
  .pa-dialog .pa-pills { display:flex; flex-wrap:wrap; gap:6px; }
  .pa-dialog .pa-pills button { padding:6px 10px; border-radius:20px; font-size:0.82em; }
  .pa-dialog .pa-level { display:flex; align-items:center; gap:10px; padding:4px 0; }
  .pa-dialog .pa-level label { flex:1; min-width:0; display:flex; align-items:center; gap:10px; min-height:40px; cursor:pointer; }
  .pa-dialog .pa-level input[type=number] { width:110px; flex-shrink:0; }
  .pa-dialog .pa-level:not(:has(input:checked)) input[type=number] { opacity:0.45; }
`;

// Theme variables the dialog needs, copied from the card: a theme set on one
// dashboard view does not reach document.body.
const _THEME_VARS = [
  "--card-background-color", "--primary-text-color", "--secondary-text-color", "--divider-color",
  "--primary-color", "--text-primary-color", "--error-color",
];

function _openDialog(card) {
  const dialog = document.createElement("dialog");
  dialog.className = "pa-dialog";
  const theme = getComputedStyle(card);
  for (const name of _THEME_VARS) {
    const value = theme.getPropertyValue(name).trim();
    if (value) dialog.style.setProperty(name, value);
  }
  dialog.style.colorScheme = card._hass.themes?.darkMode ? "dark" : "light";
  dialog.innerHTML = `<style>${_DIALOG_CSS}</style><form novalidate></form>`;
  dialog.addEventListener("close", () => dialog.remove());
  // Home Assistant has single-key shortcuts on window.
  dialog.addEventListener("keydown", (e) => e.stopPropagation());
  document.body.appendChild(dialog);
  dialog.showModal();
  return dialog;
}

const _errorText = (err) => t("failed", { error: err?.message || err?.code || String(err) });

// ── Add timer ──

// What the "Then also" choices offer.  Anything else can be done with the
// probe_ability.add_timer action, which takes any list of actions.
const _TIMER_ACTIONS = {
  set: ["climate", "number", "input_number"],
  on:  ["switch", "input_boolean", "light", "fan", "climate", "siren"],
  off: ["switch", "input_boolean", "light", "fan", "climate", "siren"],
  run: ["script", "scene", "automation", "button", "input_button"],
};

// Unit of the value an entity is set to: climate uses the system's unit.
function _valueUnit(hass, state) {
  if (state.entity_id?.startsWith("climate.")) return hass.config?.unit_system?.temperature || "°C";
  const unit = state.attributes.unit_of_measurement;
  return unit ? (unit.startsWith("°") || unit === "%" ? unit : ` ${unit}`) : "";
}

// Lowest, highest and step value an entity accepts.
function _valueRange(state) {
  const a = state?.attributes || {};
  const num = (...vals) => vals.map(Number).find((v) => !isNaN(v));
  return {
    min: num(a.min_temp ?? NaN, a.min ?? NaN),
    max: num(a.max_temp ?? NaN, a.max ?? NaN),
    step: num(a.target_temp_step ?? NaN, a.step ?? NaN),
  };
}

function _timerActionConfig(kind, entityId, value) {
  const domain = entityId.split(".")[0];
  const target = { entity_id: entityId };
  if (kind === "set") {
    return domain === "climate"
      ? { action: "climate.set_temperature", target, data: { temperature: value } }
      : { action: `${domain}.set_value`, target, data: { value } };
  }
  if (kind === "run") {
    const verb = { automation: "trigger", button: "press", input_button: "press" }[domain] || "turn_on";
    return { action: `${domain}.${verb}`, target };
  }
  return { action: `homeassistant.turn_${kind}`, target };
}

// What a timer can wait for besides a time; keys as in the integration.
// Texts for the list, the alert and the form.
const _TIMER_EVENTS = {
  temperature: {
    row: (v) => t("timer_on_temperature", v), due: (v) => t("timer_due_temperature", v),
    option: () => t("timer_when_temperature"), hint: () => t("timer_hint_temperature"),
  },
  stall: {
    row: () => t("timer_on_stall"), due: (v) => t("timer_due_stall", v),
    option: () => t("timer_when_stall"),
    hint: (unit) => t("timer_hint_stall", { temp: `${_toDisp(55, unit)}${_unitLabel(unit)}` }),
  },
  pull: {
    row: () => t("timer_on_pull"), due: (v) => t("timer_due_pull", v),
    option: () => t("timer_when_pull"), hint: () => t("timer_hint_pull"),
  },
  done: {
    row: () => t("timer_on_done"), due: (v) => t("timer_due_done", v),
    option: () => t("timer_when_done"), hint: () => t("timer_hint_done"),
  },
  unreachable: {
    row: () => t("timer_on_unreachable"), due: (v) => t("timer_due_unreachable", v),
    option: () => t("timer_when_unreachable"), hint: () => t("timer_hint_unreachable"),
  },
};

function openTimerDialog(card) {
  const hass = card._hass;
  const attrs = hass.states[card._config.entity]?.attributes || {};
  const count = attrs.probe_count || 1;
  const slots = card._slotSensors(count, card._entityProbeIndex(attrs)).map(({ idx }) => idx);
  const mode = attrs.active ? attrs.probe_mode : card._probeMode;
  const perProbe = mode === "individual" && slots.length > 1;
  const unit = card._tempUnit || "C";

  const dialog = _openDialog(card);
  const form = dialog.querySelector("form");
  form.innerHTML = `
    <h2>${t("timer_new")}</h2>
    <label class="pa-field">${t("timer_what")}
      <input name="description" maxlength="120" autocomplete="off" placeholder="${t("timer_what_hint")}">
    </label>
    <label class="pa-field">${t("timer_when")}
      <select name="when">
        <option value="after">${t("timer_when_after")}</option>
        <option value="before">${t("timer_when_before")}</option>
        ${Object.entries(_TIMER_EVENTS).map(([id, e]) => `<option value="${id}">${e.option()}</option>`).join("")}
      </select></label>
    <label class="pa-field" data-temp>${t("timer_temperature", { unit: _unitLabel(unit) })}
      <input name="temperature" type="number" inputmode="decimal" step="any"></label>
    <div>
      <div class="pa-row" data-time>
        <label class="pa-field"><span><span data-direction>${t("timer_after")}</span> (${t("timer_hours")})</span>
          <input name="hours" type="number" inputmode="numeric" min="0" max="99" step="1" value="1"></label>
        <label class="pa-field">${t("timer_minutes")}
          <input name="minutes" type="number" inputmode="numeric" min="0" max="59" step="1" value="0"></label>
      </div>
      <div class="pa-hint" data-when style="margin-top:4px;"></div>
      <div data-far role="status" style="margin-top:6px;font-size:0.85em;color:var(--warning-color,#ffa600);"></div>
    </div>
    ${perProbe ? `<label class="pa-field">${t("timer_for")}
      <select name="probe">
        <option value="">${t("timer_whole_cook")}</option>
        ${slots.map((i) => `<option value="${i}">${card._probeName(i)}</option>`).join("")}
      </select></label>` : ""}
    <label class="pa-field">${t("timer_then")}
      <select name="then">
        <option value="">${t("timer_then_none")}</option>
        <option value="set">${t("timer_then_set")}</option>
        <option value="on">${t("timer_then_on")}</option>
        <option value="off">${t("timer_then_off")}</option>
        <option value="run">${t("timer_then_run")}</option>
      </select></label>
    <div data-target></div>
    <div data-value></div>
    <div class="pa-error" role="alert"></div>
    <div class="pa-end">
      <button type="button" data-close>${t("cancel")}</button>
      <button type="submit" class="pa-primary">${t("timer_add")}</button>
    </div>`;
  const field = (name) => form.elements.namedItem(name);
  const error = form.querySelector(".pa-error");
  const entityState = () => hass.states[field("entity")?.value];

  // Same rule as the integration (CookTimers._cooking).
  const beforeEnd = () => field("when").value === "before";
  const event = () => _TIMER_EVENTS[field("when").value];
  const isTemp = () => field("when").value === "temperature";
  // Further from the end than this, the prediction is too rough to rely on.
  const showFar = () => {
    const minutes = Number(field("hours").value) * 60 + Number(field("minutes").value);
    form.querySelector("[data-far]").textContent = beforeEnd() && minutes > 30 ? `⚠️ ${t("timer_far_warning")}` : "";
  };
  const showWhen = () => {
    showFar();
    form.querySelector("[data-time]").style.display = event() ? "none" : "";
    form.querySelector("[data-temp]").style.display = isTemp() ? "" : "none";
    if (event()) {
      form.querySelector("[data-when]").textContent = event().hint(unit);
      return;
    }
    form.querySelector("[data-direction]").textContent = t(beforeEnd() ? "timer_before" : "timer_after");
    if (beforeEnd()) {
      form.querySelector("[data-when]").textContent = t("timer_from_end");
      return;
    }
    const live = card._hass.states[card._config.entity]?.attributes || {};
    const probe = field("probe")?.value;
    const running = probe && live.probe_mode === "individual"
      ? live.probe_active?.[Number(probe)]
      : (live.probe_active || []).some(Boolean);
    form.querySelector("[data-when]").textContent = running ? t("timer_from_now") : t("timer_from_start");
  };
  const showValue = () => {
    const state = field("then").value === "set" ? entityState() : null;
    const box = form.querySelector("[data-value]");
    if (!state) { box.innerHTML = ""; return; }
    const { step } = _valueRange(state);
    const current = state.entity_id.startsWith("climate.") ? state.attributes.temperature : parseFloat(state.state);
    const unit = _valueUnit(hass, state).trim();
    box.innerHTML = `<label class="pa-field">${t("timer_value")}${unit ? ` (${_esc(unit)})` : ""}
      <input name="value" type="number" inputmode="decimal" step="${step || "any"}"
             value="${current == null || isNaN(current) ? "" : current}"></label>`;
  };
  const showTarget = () => {
    const domains = _TIMER_ACTIONS[field("then").value];
    const box = form.querySelector("[data-target]");
    if (!domains) {
      box.innerHTML = "";
    } else {
      const name = (s) => s.attributes.friendly_name || s.entity_id;
      const options = Object.values(hass.states)
        .filter((s) => domains.includes(s.entity_id.split(".")[0]))
        .sort((a, b) => name(a).localeCompare(name(b), _locale));
      box.innerHTML = options.length
        ? `<label class="pa-field">${t("timer_entity")}
            <select name="entity"><option value="">${t("timer_select_entity")}</option>
            ${options.map((s) => `<option value="${s.entity_id}">${_esc(name(s))}</option>`).join("")}
            </select></label>`
        : `<div class="pa-hint">${t("timer_no_entities")}</div>`;
    }
    showValue();
  };
  showWhen();
  let ownTime = false;   // the user typed a time: keep it when switching
  form.addEventListener("change", (e) => {
    if (e.target.name === "then") showTarget();
    if (e.target.name === "entity") showValue();
    if (e.target.name === "probe") showWhen();
    if (e.target.name === "hours" || e.target.name === "minutes") ownTime = true;
    if (e.target.name === "when") {
      if (!ownTime) {
        field("hours").value = beforeEnd() ? 0 : 1;
        field("minutes").value = beforeEnd() ? 30 : 0;
      }
      showWhen();
    }
  });
  form.addEventListener("input", showFar);
  form.querySelector("[data-close]").addEventListener("click", () => dialog.close());

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const fail = (message, name) => { error.textContent = message; field(name)?.focus(); };
    const hours = Number(field("hours").value), minutes = Number(field("minutes").value);
    const seconds = Math.round((hours * 60 + minutes) * 60);
    const data = { description: field("description").value.trim() };
    if (isTemp()) {
      const temp = parseFloat(field("temperature").value);
      const min = _toDisp(-30, unit), max = _toDisp(300, unit);
      if (isNaN(temp) || temp < min || temp > max) return fail(t("timer_err_temperature", { min, max }), "temperature");
      data.temperature = _fromDisp(temp, unit);
    } else if (event()) {
      data.event = field("when").value;
    } else {
      if (!(hours >= 0 && minutes >= 0 && seconds > 0)) return fail(t("timer_err_duration"), "hours");
      data.duration = { seconds };
      if (beforeEnd()) data.before_end = true;
    }
    if (field("probe")?.value) data.probe_index = Number(field("probe").value);
    const kind = field("then").value;
    if (kind) {
      const state = entityState();
      if (!state) return fail(t("timer_err_entity"), "entity");
      let value;
      if (kind === "set") {
        value = parseFloat(field("value").value);
        const { min = -Infinity, max = Infinity } = _valueRange(state);
        if (isNaN(value) || value < min || value > max) {
          return fail(t("timer_err_value", { min, max }), "value");
        }
      }
      data.actions = [_timerActionConfig(kind, state.entity_id, value)];
    }
    const entryId = card._entryId();
    if (entryId) data.entry_id = entryId;
    const submit = form.querySelector("[type=submit]");
    submit.disabled = true;
    try {
      await card._hass.callService("probe_ability", "add_timer", data);
      dialog.close();
    } catch (err) {
      error.textContent = _errorText(err);
      submit.disabled = false;
    }
  });
}

// ── Meat cuts ──

function openCutsDialog(card) {
  if (!_presets) return;
  const unit = card._tempUnit || "C";
  let category = _presets.categories[0].id;
  let editing = null;   // null = the list, {} = a new cut, else the cut being edited

  const dialog = _openDialog(card);
  const form = dialog.querySelector("form");
  const cat = () => _presets.categories.find((c) => c.id === category);
  const send = (msg) => card._hass.callWS(msg);
  const showError = (err) => {
    const known = ["name", "exists", "temp", "not_found", "too_many"].includes(err?.code);
    form.querySelector(".pa-error").textContent = known
      ? t(`cut_err_${err.code}`, { min: _toDisp(30, unit), max: _toDisp(200, unit) })
      : _errorText(err);
  };

  const list = () => {
    form.innerHTML = `
      <h2>${t("cuts_title")}</h2>
      <div class="pa-hint">${t("cuts_hint")}</div>
      <div class="pa-pills">${_presets.categories.map((c) => `
        <button type="button" data-cat="${c.id}" aria-pressed="${c.id === category}"
          class="${c.id === category ? "pa-primary" : ""}">${c.icon} ${_displayLabel(c, "category")}</button>`).join("")}
      </div>
      <div>${cat().cuts.map((c) => {
        const name = _displayLabel(c, "cut");
        return `
        <div class="pa-row" style="min-height:40px;">
          <label class="pa-row" style="flex:1;min-width:0;cursor:pointer;overflow-wrap:anywhere;">
            <input type="checkbox" data-show="${c.id}"${c.hidden ? "" : " checked"}><span>${name}${c.changed ? ` <span class="pa-hint">${t("cut_changed")}</span>` : ""}</span></label>
          <button type="button" class="pa-icon" data-edit="${c.id}" title="${t("cut_edit", { name })}"
            aria-label="${t("cut_edit", { name })}"><ha-icon icon="mdi:pencil"></ha-icon></button>
          ${c.custom ? `
          <button type="button" class="pa-icon" data-delete="${c.id}" title="${t("cut_delete", { name })}"
            aria-label="${t("cut_delete", { name })}"><ha-icon icon="mdi:delete-outline"></ha-icon></button>` : ""}
        </div>`;
      }).join("")}</div>
      <div class="pa-error" role="alert"></div>
      <div class="pa-end" style="justify-content:space-between;">
        <button type="button" data-new>＋ ${t("cut_new")}</button>
        <button type="button" class="pa-primary" data-close>${t("close")}</button>
      </div>`;
  };

  const edit = () => {
    const temps = Object.fromEntries((editing.doneness || []).map((d) => [d.id, d.temp]));
    // Bread is only ever "baked", meat never is.
    const levels = new Map();
    const typical = {};
    for (const c of _builtInPresets.categories) {
      if ((c.id === "bread") !== (category === "bread")) continue;
      for (const cut of c.cuts) for (const d of cut.doneness) {
        levels.set(d.id, d);
        if (!typical[d.id] || (c.id === category && !typical[d.id].own)) {
          typical[d.id] = { temp: d.temp, own: c.id === category };
        }
      }
    }
    const builtIn = _builtInPresets.categories.find((c) => c.id === category).cuts;
    // Of a built-in cut only the levels can change; one left out shows its own
    // standard temperature.
    const standard = editing.id && !editing.custom ? builtIn.find((c) => c.id === editing.id) : null;
    standard?.doneness.forEach((d) => { typical[d.id] = { temp: d.temp, own: true }; });
    form.innerHTML = `
      <h2>${editing.id ? t("cut_edit", { name: standard ? _displayLabel(standard, "cut") : _esc(editing.label) }) : t("cut_new")} · ${cat().icon} ${_displayLabel(cat(), "category")}</h2>
      ${standard ? "" : `<label class="pa-field">${t("cut_name")}
        <input name="label" maxlength="40" autocomplete="off" placeholder="${t("cut_name_hint")}" value="${_esc(editing.label)}"></label>
      <div>
        <label class="pa-field">${t("cut_like")}
          <select name="like"><option value="">${t("cut_like_none")}</option>
          ${builtIn.map((c) => `<option value="${c.id}"${c.id === editing.like ? " selected" : ""}>${_displayLabel(c, "cut")}</option>`).join("")}
          </select></label>
        <div class="pa-hint" style="margin-top:4px;">${t("cut_like_hint")}</div>
      </div>`}
      <div>
        <div class="pa-hint" style="margin-bottom:8px;">${t("cut_temps", { unit: _unitLabel(unit) })}</div>
        ${[...levels.values()].map((d) => `
        <div class="pa-level">
          <label><input type="checkbox" data-level="${d.id}"${temps[d.id] != null ? " checked" : ""}>${_displayLabel(d, "doneness")}</label>
          <input type="number" inputmode="decimal" step="any" data-doneness="${d.id}" aria-label="${_displayLabel(d, "doneness")} (${_unitLabel(unit)})"
            value="${_toDisp(temps[d.id] ?? typical[d.id].temp, unit)}">
        </div>`).join("")}
      </div>
      <div class="pa-error" role="alert"></div>
      <div class="pa-end">
        ${editing.changed ? `<button type="button" data-reset style="margin-right:auto;">${t("cut_reset")}</button>` : ""}
        <button type="button" data-back>${t("cancel")}</button>
        <button type="submit" class="pa-primary">${t("save")}</button>
      </div>`;
    if (standard) return;
    form.elements.namedItem("label").focus();

    // "Cooks like" suggests that cut's levels, until the user picks their own.
    const levelBox = (id) => form.querySelector(`[data-level="${id}"]`);
    let suggest = !editing.id;
    form.elements.namedItem("like").addEventListener("change", (e) => {
      if (!suggest) return;
      const like = builtIn.find((c) => c.id === e.target.value);
      for (const id of levels.keys()) {
        const d = like?.doneness.find((x) => x.id === id);
        levelBox(id).checked = !!d;
        form.querySelector(`[data-doneness="${id}"]`).value = _toDisp(d?.temp ?? typical[id].temp, unit);
      }
    });
    form.querySelectorAll("[data-level], [data-doneness]").forEach((el) => {
      el.addEventListener("input", () => { suggest = false; });
    });
  };

  // Changing a temperature ticks its level.
  form.addEventListener("input", (e) => {
    const id = e.target.dataset.doneness;
    if (id) form.querySelector(`[data-level="${id}"]`).checked = true;
  });

  form.addEventListener("click", async (e) => {
    const btn = e.target.closest("button");
    if (!btn) return;
    const d = btn.dataset;
    const own = (id) => cat().cuts.find((c) => c.id === id);
    if ("close" in d) dialog.close();
    else if ("back" in d) { editing = null; list(); }
    else if ("reset" in d) {
      try {
        await send({ type: "probe_ability/cuts/levels", category, cut: editing.id });
        editing = null;
        list();
      } catch (err) { showError(err); }
    }
    else if ("new" in d) { editing = {}; edit(); }
    else if (d.cat) { category = d.cat; list(); }
    else if (d.edit) { editing = own(d.edit) || {}; edit(); }
    else if (d.delete) {
      if (!confirm(t("cut_delete_confirm", { name: own(d.delete)?.label }))) return;
      try { await send({ type: "probe_ability/cuts/delete", cut: d.delete }); } catch (err) { showError(err); }
    }
  });
  form.addEventListener("change", async (e) => {
    const cut = e.target.dataset.show;
    if (!cut) return;
    try {
      await send({ type: "probe_ability/cuts/hide", category, cut, hidden: !e.target.checked });
    } catch (err) {
      e.target.checked = !e.target.checked;
      showError(err);
    }
  });
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!editing) return;
    const doneness = [...form.querySelectorAll("[data-doneness]")]
      .filter((el) => form.querySelector(`[data-level="${el.dataset.doneness}"]`).checked)
      .map((el) => ({ id: el.dataset.doneness, temp: _fromDisp(parseFloat(el.value), unit) }));
    try {
      await send(editing.id && !editing.custom ? {
        type: "probe_ability/cuts/levels", category, cut: editing.id, doneness,
      } : {
        type: "probe_ability/cuts/save",
        cut: {
          ...(editing.id ? { id: editing.id } : {}),
          category,
          label: form.elements.namedItem("label").value,
          like: form.elements.namedItem("like").value || null,
          doneness,
        },
      });
      editing = null;
      list();
    } catch (err) { showError(err); }
  });

  // The list follows every change, also one made elsewhere; a form being
  // filled in is left alone.
  const refresh = () => {
    if (editing) return;
    const focused = document.activeElement?.dataset?.show;
    list();
    if (focused) form.querySelector(`[data-show="${focused}"]`)?.focus();
  };
  _cutListeners.add(refresh);
  dialog.addEventListener("close", () => _cutListeners.delete(refresh));
  list();
}

// ─── Main card ────────────────────────────────────────────────────────────────

class CookPredictorCard extends HTMLElement {
  setConfig(config) {
    if (!config.entity) {
      throw new Error(t("err_define_entity"));
    }
    this._config = config;
    this._hass = null;
    // Optional: the probes this card shows, named by their sensor entity id
    // (null = whatever probe sits at that position).  Without it every probe
    // of the instance is shown, from the integration's own sensor list (the
    // probe_sensors attribute) — see _slotSensors.
    this._probeSensors = (config.probe_sensors || []).map((id) => (typeof id === "string" && id ? id : null));
    this._ambientSensor = config.ambient_sensor || null;
    this._hideNoData = config.hide_when_no_data === true;
    this._graphAmbient = config.graph_include_ambient === true;
    // Per-probe target-temp helpers (index 0 = probe 1 / combined mode):
    // target_temp_entity, target_temp_entity_2 … target_temp_entity_4.
    this._targetTempEntities = Array.from({ length: MAX_PROBES }, (_, i) => config[_targetKey(i)] || null);
    // Individual-mode tile arrangement (see _tilesContainer) and whether tiles
    // fold to a summary row (see _probeTile).  Unknown values — including the
    // pre-release "collapsible" — fall back to the defaults: vertical, folding.
    this._probeLayout = ["vertical", "horizontal", "grid"].includes(config.probe_layout)
      ? config.probe_layout
      : "vertical";
    this._collapsible = config.collapsible !== false;
    // Per-probe history cache for the graph view (see _fetchGraph).
    this._graphData = {};
    this._views = null;   // ring / graph per tile, read from storage on first use (see _viewFor)
    this._helperSeen = {};   // linked target helper states already applied (see _followLinkedHelpers)
    // Per-slot form state: { category, cut, doneness, temp }
    // Key: "combined" or a probe index.
    // Backed by localStorage so selections survive page navigation.
    try {
      this._idleState = JSON.parse(localStorage.getItem("probe_ability_idle_state") || "{}");
      for (const key of Object.keys(this._idleState)) {
        const s = this._idleState[key];
        // Drop invalid entries or old format (had presetIndex instead of category/cut/doneness)
        if (!s || typeof s.temp !== "number" || isNaN(s.temp) || "presetIndex" in s) {
          delete this._idleState[key];
        }
      }
    } catch (e) {
      this._idleState = {};
    }
    // Migrate old active-preset store (used to hold a numeric index; now holds a string)
    try {
      const ap = JSON.parse(localStorage.getItem("probe_ability_active_presets") || "{}");
      let changed = false;
      for (const k of Object.keys(ap)) {
        if (typeof ap[k] === "number") { delete ap[k]; changed = true; }
      }
      if (changed) localStorage.setItem("probe_ability_active_presets", JSON.stringify(ap));
    } catch (e) {}
    // Tracks whether a stop confirmation prompt is open.
    // While true, hass() skips full re-renders so the prompt stays visible.
    this._confirmPending = false;

    // Start loading presets immediately so data is ready before first render
    _loadPresets().then(() => { if (this._hass) this._render(); });
  }

  set hass(hass) {
    const prev = this._hass;
    this._hass = hass;
    _subscribeCuts(hass);

    // Never rebuild the card while the user is interacting with a form control
    // (category/cut/doneness dropdown or the temp input) — a re-render would
    // close an open dropdown or drop focus, and on a phone the keyboard goes
    // with it and the page jumps. This applies even when another probe is
    // running, because the active-individual view still shows idle setup
    // forms for the not-yet-started probes.
    if (this._formControlFocused()) return;

    const entity = this._config?.entity;
    const ns = hass.states[entity];
    const na = ns?.attributes || {};
    const isIdle = !na.active;

    // hass arrives for every state change anywhere in Home Assistant.  Only
    // rebuild when something this card shows has changed: its own entity (a
    // new state object — HA keeps the old one while state and attributes are
    // unchanged), a linked target helper, or a probe / ambient sensor going
    // (un)available.  Rebuilding for anything else would tear down the setup
    // forms of the idle probes under the user's fingers.
    if (prev) {
      const ps = prev.states[entity];
      const pa = ps?.attributes || {};
      const helpersOrSensorsChanged =
        this._targetHelpersChanged(prev, hass) || this._probeAvailabilityChanged(prev, hass) ||
        prev.language !== hass.language ||
        this._signalState(na, hass).key !== (this._signalKey || "") ||
        JSON.stringify(pa.timers) !== JSON.stringify(na.timers);
      if (isIdle) {
        // During idle the form is driven entirely by local state, not HA
        // state; of the entity only active and the slot count matter.
        if (!pa.active && !na.active && pa.probe_count === na.probe_count &&
            !helpersOrSensorsChanged) {
          return;
        }
      } else if (ps === ns && !helpersOrSensorsChanged) {
        return;
      }
    }

    // Skip full re-render while a stop confirmation prompt is open.
    // The prompt is an inline DOM replacement — a re-render would wipe it.
    if (!isIdle && this._confirmPending) return;

    // Order matters: first keep what is in the form, then let a changed target
    // helper override it — the other way round the old field value wins.
    this._saveIdleFormState();
    this._followLinkedHelpers();
    this._render();
  }

  // True while a <select> or <input> of this card has focus.  Home Assistant
  // nests the dashboard in shadow roots, so document.activeElement is the
  // outermost host, never the control itself — follow the chain down.
  _formControlFocused() {
    let el = document.activeElement;
    while (el && el.shadowRoot && el.shadowRoot.activeElement) el = el.shadowRoot.activeElement;
    return !!el && this.contains(el) && (el.tagName === "SELECT" || el.tagName === "INPUT");
  }

  _saveIdleFormState() {
    // Only the manual temp input needs capturing — category/cut/doneness are
    // persisted immediately in the event handlers.
    const unit = this._tempUnit || "C";
    const saveTemp = (key, targetId) => {
      const el = this.querySelector(`#${targetId}`);
      if (!el) return;
      const dispVal = parseFloat(el.value);
      if (isNaN(dispVal)) return;
      const temp = _fromDisp(dispVal, unit);
      this._idleState[key] = { ...(this._idleState[key] || {}), temp };
    };
    saveTemp("combined", "cp-target-combined");
    for (let i = 0; i < MAX_PROBES; i++) {
      saveTemp(i, `cp-target-${i}`);           // individual idle slot
      saveTemp(i, `cp-target-idle-${i}`);      // idle slot inside active-individual view
      saveTemp(`sp-${i}`, `cp-target-sp-${i}`); // single-probe view
    }
    this._persistIdleState();
  }

  // Returns { category, cut, doneness, temp } for a slot. A linked target
  // helper seeds the default temp for a fresh slot (_defaultTemp) and external
  // changes to it are pushed into stored state via _followLinkedHelpers — but
  // it does NOT override here, so a chosen preset/manual temp always shows.
  _slotState(key) {
    return this._idleState[key] || { category: null, cut: null, doneness: null, temp: this._defaultTemp(key) };
  }

  // Reflect a linked target helper (moved from a dashboard or an automation)
  // into the stored idle temps, so the card follows the input_number without
  // shadowing a preset or typed value chosen since the helper last moved.
  //
  // The first time a helper is seen (a new card: page opened, dashboard
  // switched) it wins over a stored temp, which may be stale: every choice made
  // in the card is written to the helper.  A stored temp outside the helper's
  // range could not be written, so that one is kept.
  _followLinkedHelpers() {
    const hass = this._hass;
    const unit = hass.states[this._config.entity]?.attributes?.temp_unit
      || this._tempUnit || localStorage.getItem("probe_ability_temp_unit") || "C";
    const seen = {};
    let changed = false;
    for (const key of Object.keys(this._idleState)) {
      const entity = this._targetEntityFor(key);
      const s = entity && hass.states[entity];
      const v = s ? parseFloat(s.state) : NaN;
      if (isNaN(v)) continue;
      seen[entity] = s.state;
      const before = this._helperSeen[entity];
      if (before === s.state) continue;
      const temp = this._idleState[key].temp;
      if (before === undefined) {
        const disp = _toDisp(temp, unit);
        const { min, max } = s.attributes || {};
        if (disp < parseFloat(min) || disp > parseFloat(max)) continue;
        if (disp === v) continue;
      }
      this._idleState[key] = { ...this._idleState[key], temp: _fromDisp(v, unit) };
      changed = true;
    }
    // Also remember helpers no slot has a stored temp for yet.
    for (const entity of this._targetTempEntities || []) {
      const s = entity && hass.states[entity];
      if (s && !isNaN(parseFloat(s.state))) seen[entity] = s.state;
    }
    Object.assign(this._helperSeen, seen);
    if (changed) this._persistIdleState();
  }

  // Map a slot key to its probe index (0-based).
  //   "combined" → 0 (probe 1's helper), number i → i,
  //   "sp-2"/"idle-1"/… → trailing digit.
  _probeIndexForKey(key) {
    if (key === "combined") return 0;
    if (typeof key === "number") return key;
    const m = /(\d+)\s*$/.exec(String(key));
    return m ? parseInt(m[1], 10) : 0;
  }

  // The linked input_number for a slot, or null. Probe 1 / combined use
  // target_temp_entity; probes 2 and 3 use target_temp_entity_2 / _3.
  _targetEntityFor(key) {
    const idx = this._probeIndexForKey(key);
    return (this._targetTempEntities && this._targetTempEntities[idx]) || null;
  }

  // Default idle target temperature (internal °C) for a slot. When that slot's
  // target helper (an input_number shared with e.g. a history-graph target
  // line) is linked, its value is the source of truth; otherwise 74 °C.
  _linkedTargetTemp(key) {
    const entity = this._targetEntityFor(key);
    if (!entity || !this._hass) return null;
    const s = this._hass.states[entity];
    const v = s && parseFloat(s.state);
    if (!s || v == null || isNaN(v)) return null;
    return _fromDisp(v, this._tempUnit || "C");
  }

  _defaultTemp(key) {
    const linked = this._linkedTargetTemp(key);
    return linked != null ? linked : 74;
  }

  // True if any configured target helper's state differs between two hass
  // objects — used to force an idle re-render when the input_number changes.
  _targetHelpersChanged(prev, next) {
    for (const entity of this._targetTempEntities || []) {
      if (!entity) continue;
      if (prev.states[entity]?.state !== next.states[entity]?.state) return true;
    }
    return false;
  }

  // Write the chosen target back to that slot's linked helper so the card and
  // any history-graph target line stay in sync. Only input_number is settable.
  // Clamp an internal-°C temp to the linked helper's min/max (which are
  // expressed in the card's display unit). No-op when no helper is linked or
  // its state/attributes are unavailable.
  _clampToLinkedRange(key, tempC) {
    const entity = this._targetEntityFor(key);
    if (!entity || !this._hass) return tempC;
    const cur = this._hass.states[entity];
    if (!cur) return tempC;
    const unit = this._tempUnit || "C";
    const min = parseFloat(cur.attributes?.min);
    const max = parseFloat(cur.attributes?.max);
    let disp = _toDisp(tempC, unit);
    if (!isNaN(min) && disp < min) disp = min;
    if (!isNaN(max) && disp > max) disp = max;
    return _fromDisp(disp, unit);
  }

  _syncTargetTemp(key, tempC) {
    const entity = this._targetEntityFor(key);
    if (!entity || !this._hass) return;
    if (entity.split(".")[0] !== "input_number") return;
    const disp = _toDisp(tempC, this._tempUnit || "C");
    const cur = this._hass.states[entity];
    // Avoid a write→state-change→write feedback loop.
    if (cur && parseFloat(cur.state) === disp) return;
    // Respect the helper's configured min/max — writing outside it just throws
    // an "Invalid value" error. Silently skip rather than spam the user.
    const min = cur && parseFloat(cur.attributes?.min);
    const max = cur && parseFloat(cur.attributes?.max);
    if (min != null && !isNaN(min) && disp < min) return;
    if (max != null && !isNaN(max) && disp > max) return;
    this._hass.callService("input_number", "set_value", {
      entity_id: entity,
      value: disp,
    });
  }

  _persistIdleState() {
    try {
      localStorage.setItem("probe_ability_idle_state", JSON.stringify(this._idleState));
    } catch (e) { /* ignore quota errors */ }
  }

  // Persist the cook name that was active when a cook was started.
  // Key: "combined" or a probe index.
  _saveActivePreset(key, cookName) {
    try {
      const store = JSON.parse(localStorage.getItem("probe_ability_active_presets") || "{}");
      if (cookName && cookName !== "Custom") {
        store[String(key)] = cookName;
      } else {
        delete store[String(key)];
      }
      localStorage.setItem("probe_ability_active_presets", JSON.stringify(store));
    } catch (e) {}
  }

  // Returns the cook name for a running cook slot, or null for custom temp.
  _getActivePresetName(key) {
    try {
      const store = JSON.parse(localStorage.getItem("probe_ability_active_presets") || "{}");
      const name = store[String(key)];
      return typeof name === "string" ? name : null;
    } catch (e) { return null; }
  }

  // Cache probe_count when attrs are available so we can show all probe slots
  // in the idle state even when the entity is unavailable (empty attributes).
  // null until a count has been seen.
  get _cachedProbeCount() {
    const n = parseInt(localStorage.getItem("probe_ability_probe_count") || "", 10);
    return isNaN(n) ? null : n;
  }

  _cacheProbeCount(count) {
    try { localStorage.setItem("probe_ability_probe_count", String(count)); } catch (e) {}
  }

  // True if a sensor entity exists and reports a non-zero number.
  _sensorOk(id, hass = this._hass) {
    const s = hass && hass.states[id];
    return !!s && s.state !== "unavailable" && s.state !== "unknown"
           && !isNaN(parseFloat(s.state)) && parseFloat(s.state) !== 0;
  }

  // True if the ambient sensor is available (or not configured in card config).
  _ambientOk() {
    return !this._ambientSensor || this._sensorOk(this._ambientSensor);
  }

  // Which running probes have stopped delivering readings: { lost, ambient,
  // waitMs, key }.  lost is a Set of probe indices whose sensor (or the
  // ambient sensor, without which nothing is recorded) has been unusable for
  // SIGNAL_GRACE_MS; waitMs is how long until the next one still inside the
  // grace period runs out (null when none is).
  _signalState(attrs, hass = this._hass) {
    const lost = new Set();
    let ambient = false, waitMs = null;
    const active = attrs?.active ? attrs.probe_active || [] : [];
    // True once sensor `id` has been unusable for the grace period.
    const gone = (id, zeroIsBad) => {
      if (!id) return false;
      const s = hass?.states[id];
      const v = s ? parseFloat(s.state) : NaN;
      if (!isNaN(v) && !(zeroIsBad && v === 0)) return false;
      const left = s ? SIGNAL_GRACE_MS - (Date.now() - Date.parse(s.last_changed)) : 0;
      if (left > 0) {
        waitMs = waitMs == null ? left : Math.min(waitMs, left);
        return false;
      }
      return true;
    };
    if (active.some(Boolean)) {
      ambient = gone(attrs.ambient_sensor, false);
      active.forEach((on, i) => {
        // A disconnected probe may report a steady 0 instead of unavailable.
        if (on && (gone(attrs.probe_sensors?.[i], true) || ambient)) lost.add(i);
      });
    }
    return { lost, ambient, waitMs, key: lost.size ? `${[...lost].join(",")}|${ambient}` : "" };
  }

  // Home Assistant need not send anything when a grace period runs out, so
  // look again then.
  _scheduleSignalCheck(waitMs) {
    clearTimeout(this._signalTimer);
    if (waitMs == null) return;
    this._signalTimer = setTimeout(() => {
      if (!this.isConnected || this._confirmPending || this._formControlFocused()) return;
      this._saveIdleFormState();
      this._render();
    }, waitMs + 500);
  }

  // Warning boxes for the lost probes in `indices`; one box for the ambient
  // sensor when that is what stopped the readings.
  _signalBanners(attrs, signal, indices) {
    const hit = indices.filter((i) => signal.lost.has(i));
    if (!hit.length) return "";
    const box = (title, ts) => {
      const last = ts
        ? `${t("last_reading", { time: new Date(ts * 1000).toLocaleTimeString(_locale, { hour: "2-digit", minute: "2-digit" }) })} · `
        : "";
      return `
        <div class="cp-no-signal" role="alert"
             style="display:flex;align-items:center;gap:10px;padding:8px 10px;margin:8px 0;
                    background:rgba(var(--rgb-error-color,244,67,54),0.12);
                    border:2px solid var(--error-color);border-radius:10px;">
          <ha-icon icon="mdi:thermometer-off" style="color:var(--error-color);--mdc-icon-size:26px;flex-shrink:0;"></ha-icon>
          <div>
            <div style="font-size:0.85em;font-weight:700;color:var(--error-color);">${title}</div>
            <div style="font-size:0.76em;color:var(--secondary-text-color);margin-top:1px;">${last}${t("no_signal_detail")}</div>
          </div>
        </div>`;
    };
    const lastTs = (i) => attrs.probe_last_reading_ts?.[i] || null;
    if (signal.ambient) {
      const known = hit.map(lastTs).filter(Boolean);
      return box(t("no_signal_ambient"), known.length ? Math.max(...known) : null);
    }
    return hit.map((i) => box(t("no_signal_probe", { name: this._probeName(i) }), lastTs(i))).join("");
  }

  // ── Timers ────────────────────────────────────────────────────────────

  // The instance's timers this card shows: those of the whole cook and of the
  // probes on it.
  _timers(attrs) {
    if (!Array.isArray(attrs.timers)) return [];
    const count = attrs.probe_count || this._cachedProbeCount || 1;
    const shown = new Set(this._slotSensors(count, this._entityProbeIndex(attrs)).map(({ idx }) => idx));
    return attrs.timers.filter((x) => x.probe == null || shown.has(x.probe));
  }

  // One line saying what a timer's action does, "" without one.
  _timerAction(action) {
    if (!action) return "";
    const state = action.entity_id && this._hass.states[action.entity_id];
    if (!state) return t("timer_action_other");
    const name = _esc(state.attributes.friendly_name || action.entity_id);
    const service = action.action || "";
    if (/\.(set_temperature|set_value)$/.test(service) && action.value != null) {
      return t("timer_action_set", { name, value: _esc(`${action.value}${_valueUnit(this._hass, state)}`) });
    }
    if (/^(script|scene)\.|^automation\.trigger$|\.press$/.test(service)) return t("timer_action_run", { name });
    if (service.endsWith(".turn_on")) return t("timer_action_on", { name });
    if (service.endsWith(".turn_off")) return t("timer_action_off", { name });
    return t("timer_action_other");
  }

  _timerTemp(x) {
    const unit = this._tempUnit || "C";
    return `${Math.round(_toDisp(Number(x.temp_c), unit) * 10) / 10}${_unitLabel(unit)}`;
  }

  // Why and when a finished timer went off.
  _timerDue(x) {
    const vars = { time: _clock(x.due_ts), temp: this._timerTemp(x) };
    return (_TIMER_EVENTS[x.event]?.due || ((v) => t("timer_due", v)))(vars);
  }

  // Finished timers, at the top of the card until dismissed.
  _timerAlerts(attrs) {
    return this._timers(attrs).filter((x) => x.finished).map((x) => {
      const probe = x.probe != null ? ` · ${this._probeName(x.probe)}` : "";
      return `
        <div role="alert" style="display:flex;align-items:center;gap:10px;padding:10px 12px;margin:0 0 12px;
                    background:rgba(var(--rgb-primary-color,3,169,244),0.12);
                    border:2px solid var(--primary-color);border-radius:10px;">
          <ha-icon icon="mdi:bell-ring" style="color:var(--primary-color);--mdc-icon-size:26px;flex-shrink:0;"></ha-icon>
          <div style="flex:1;min-width:0;overflow-wrap:anywhere;">
            <div style="font-size:1em;font-weight:700;">${_esc(x.description)}</div>
            <div style="font-size:0.78em;color:var(--secondary-text-color);margin-top:1px;">${this._timerDue(x)}${probe}</div>
            ${x.action_failed ? `<div style="font-size:0.78em;color:var(--error-color);margin-top:1px;">${t("timer_action_failed")}</div>` : ""}
          </div>
          <button data-pa-action="timer-remove" data-timer-id="${_esc(x.id)}"
            style="padding:8px 12px;background:var(--primary-color);color:var(--text-primary-color);border:none;
                   border-radius:8px;font-size:0.85em;font-weight:500;cursor:pointer;flex-shrink:0;">${t("dismiss")}</button>
        </div>`;
    }).join("");
  }

  // Running and planned timers plus the "Add timer" button, at the bottom.
  _timersSection(attrs) {
    if (!Array.isArray(attrs.timers)) return "";   // integration older than the card
    const rows = this._timers(attrs).filter((x) => !x.finished)
      .sort((a, b) => (a.due_ts ?? Infinity) - (b.due_ts ?? Infinity) || a.delay_s - b.delay_s)
      .map((x) => {
        const detail = [
          x.probe != null ? this._probeName(x.probe) : "",
          x.due_ts && x.before_end ? t("timer_planned_end", { time: formatTime(x.delay_s / 60) }) : "",
          x.due_ts ? t("timer_at", { time: _clock(x.due_ts) }) : "",
          this._timerAction(x.action),
        ].filter(Boolean).join(" · ");
        const event = _TIMER_EVENTS[x.event];
        const time = event ? event.row({ temp: this._timerTemp(x) })
          : x.due_ts
          ? `<span data-timer-due="${x.due_ts}">${_timerLeft(x.due_ts)}</span>`
          : t(x.before_end ? "timer_planned_end" : "timer_planned", { time: formatTime(x.delay_s / 60) });
        return `
          <div style="display:flex;align-items:center;gap:8px;padding:6px 0;">
            <div style="flex:1;min-width:0;overflow-wrap:anywhere;">
              <div style="font-size:0.9em;">${_esc(x.description)}</div>
              ${detail ? `<div style="font-size:0.75em;color:var(--secondary-text-color);">${detail}</div>` : ""}
            </div>
            <div style="font-size:${x.due_ts ? "0.95em;font-weight:600" : "0.78em;color:var(--secondary-text-color)"};
                        text-align:right;font-variant-numeric:tabular-nums;">${time}</div>
            <button data-pa-action="timer-remove" data-timer-id="${_esc(x.id)}"
              title="${t("timer_remove")}" aria-label="${t("timer_remove")}"
              style="padding:6px;background:none;border:none;cursor:pointer;color:var(--secondary-text-color);flex-shrink:0;">
              <ha-icon icon="mdi:close" style="--mdc-icon-size:18px;"></ha-icon>
            </button>
          </div>`;
      }).join("");
    return `
      <div style="margin-top:14px;padding-top:10px;border-top:1px solid var(--divider-color);">
        <div style="display:flex;align-items:center;justify-content:space-between;">
          <span style="font-size:0.85em;font-weight:600;color:var(--secondary-text-color);">${t("timers")}</span>
          <button data-pa-action="timer-add"
            style="display:flex;align-items:center;gap:4px;padding:6px 4px;background:none;border:none;
                   color:var(--primary-color);font-size:0.85em;font-weight:500;cursor:pointer;">
            <ha-icon icon="mdi:timer-plus-outline" style="--mdc-icon-size:18px;"></ha-icon>${t("timer_add")}
          </button>
        </div>
        ${rows}
      </div>`;
  }

  // The probe slots this card shows, each with the sensor whose state decides
  // whether the slot is available: [{ idx, id }] in slot order, idx being the
  // integration probe index (0-based, = probe number - 1) and id an entity
  // id or null when there is nothing to check.
  //
  // Without probe_sensors in the card config every slot 0..totalCount-1 is
  // shown, checked against the integration's own sensor list (the
  // probe_sensors attribute) when it is known.  With it, the card shows only
  // the probes whose configured sensor is named in the list — matched by
  // entity id whatever the order, so a config saved with the gaps squeezed
  // out ([probe_1, probe_4]) or one listing every physical probe of a
  // four-probe thermometer resolves right, and an entry that is not a sensor
  // of this instance is ignored (it must not claim a slot by position: with
  // probe 4's sensor in the integration's second field, "probe_2" at
  // position 1 would otherwise take slot 1 from it).  That is also how one
  // card per probe works: a card whose entity is the probe-2 sensor with
  // probe_sensors: [that probe] shows just probe 2.  Entries are taken by
  // position, offset by entityProbeIndex, only while the integration's list
  // is unknown (attributes missing, nothing cached); a null entry always is.
  // Slots the integration reports as empty are never shown: with probes 1
  // and 4 configured, probe_count is 4 and slots 1 and 2 have no sensor.
  _slotSensors(totalCount, entityProbeIndex = 0) {
    const configured = Array.isArray(this._configuredSensors) ? this._configuredSensors : null;
    const list = this._probeSensors || [];
    const exists = (idx) => idx >= 0 && idx < totalCount && (!configured || !!configured[idx]);
    if (!list.length) {
      return Array.from({ length: totalCount }, (_, idx) => ({ idx, id: (configured && configured[idx]) || null }))
        .filter(({ idx }) => exists(idx));
    }
    const slots = [];
    const claimed = new Set();
    const claim = (idx, id) => {
      if (!exists(idx) || claimed.has(idx)) return;
      claimed.add(idx);
      slots.push({ idx, id });
    };
    // Entries naming one of the instance's sensors take that probe's slot.
    if (configured) {
      for (const id of list) {
        if (id && configured.indexOf(id) >= 0) claim(configured.indexOf(id), id);
      }
    }
    // Positional entries: null ones, and every entry while the instance's
    // sensor list is unknown.
    list.forEach((id, j) => {
      if (id && configured) return;
      const idx = j + entityProbeIndex;
      claim(idx, id || (configured && configured[idx]) || null);
    });
    return slots.sort((a, b) => a.idx - b.idx);
  }

  // Returns the indices (0-based) of the shown probes whose sensors are
  // currently available and reporting a numeric value.  A slot with nothing
  // to check is assumed available (backend validation catches real problems).
  _availableProbeIndices(totalCount, entityProbeIndex = 0) {
    return this._slotSensors(totalCount, entityProbeIndex)
      .filter(({ id }) => !id || this._sensorOk(id))
      .map(({ idx }) => idx);
  }

  // True if a probe (or the ambient) sensor changed between available and
  // not between two hass objects, or the integration's sensor list changed —
  // the idle view must then be rebuilt so tiles appear and disappear live.
  _probeAvailabilityChanged(prev, next) {
    const na = next.states[this._config.entity]?.attributes || {};
    if (Array.isArray(na.probe_sensors) && Array.isArray(this._configuredSensors) &&
        JSON.stringify(na.probe_sensors) !== JSON.stringify(this._configuredSensors)) {
      return true;
    }
    if (this._ambientSensor &&
        this._sensorOk(this._ambientSensor, prev) !== this._sensorOk(this._ambientSensor, next)) {
      return true;
    }
    const total = na.probe_count || this._cachedProbeCount || this._probeSensors.length || 1;
    for (const { id } of this._slotSensors(total, this._entityProbeIndex(na))) {
      if (id && this._sensorOk(id, prev) !== this._sensorOk(id, next)) return true;
    }
    return false;
  }

  // Integration probe index (0-based) this card's entity represents.
  // Prefer the live probe_index attribute; fall back to parsing the
  // entity_id suffix ("..._time_remaining_probe_2" → 1) so the card still
  // targets the correct probe while the entity is briefly unavailable
  // (HA startup, integration reload) and its attributes are stripped.
  _entityProbeIndex(attrs) {
    if (attrs && attrs.probe_index != null) return attrs.probe_index;
    const m = /_probe_(\d+)$/.exec(this._config.entity || "");
    if (m) {
      const n = parseInt(m[1], 10);
      if (n >= 1) return n - 1;
    }
    return 0;
  }

  // Display name for probe i (0-based): the name configured in the
  // integration, else the localised "Probe N".  Escaped: every caller puts it
  // into markup.
  _probeName(i) {
    const n = this._probeNames && this._probeNames[i];
    return typeof n === "string" && n.trim() ? _esc(n.trim()) : t("probe_n", { n: i + 1 });
  }

  // Persistent display mode for the SVG timer (countdown vs temp-up)
  get _timerMode() {
    return localStorage.getItem("probe_ability_timer_mode") || "countdown";
  }

  // Persistent probe usage mode selection (for idle state UI)
  get _probeMode() {
    return localStorage.getItem("probe_ability_probe_mode") || "combined";
  }

  _setProbeMode(mode) {
    localStorage.setItem("probe_ability_probe_mode", mode);
    this._render();
  }

  // Every view hands its markup to _setHtml through this setter.
  set _html(html) {
    this._setHtml(html);
    // Graphs measure themselves once the markup is in the page (see _fitGraphs).
    if (html.includes("data-gkey")) this._scheduleFit(0);
  }

  // Update the card's DOM in place to match the new markup.
  //
  // Every view renders one <ha-card>…</ha-card>.  Replacing the DOM
  // wholesale (this.innerHTML = …) is what made the page jump on Safari and
  // the iPad: WebKit lays the page out in the middle of the update, while
  // the new <ha-card> (a Lit element) or the new <ha-icon>s inside it have
  // not rendered yet, and moves the scroll position to fit that shorter page
  // — on every reading once a cook runs.  Morphing the existing tree keeps
  // already-rendered nodes, so nothing is ever missing during a layout, and
  // as a bonus the ring and the icons no longer flicker.  The first render,
  // or anything unexpected, still falls back to a plain replacement.
  _setHtml(html) {
    const tpl = document.createElement("template");
    tpl.innerHTML = html;
    const next = tpl.content.firstElementChild;
    const cur = this.firstElementChild;
    if (!next || next.tagName !== "HA-CARD" || !cur || cur.tagName !== "HA-CARD" ||
        this.childElementCount !== 1) {
      this.innerHTML = html;
      return;
    }
    this._morph(cur, next);
  }

  // Make element `o` (live) equal to `m` (parsed, detached): sync attributes,
  // then children by position — text nodes get new data, elements of the same
  // tag are morphed recursively, anything else is replaced.  Removing a node
  // is what moves the scroll on WebKit, so even the interactive elements are
  // kept as long as their identity (id and data-* attributes, which is what
  // their listeners key on) is unchanged.  Every wiring site guards itself
  // with data-wired and reads changing values from data-* at event time;
  // those bookkeeping attributes survive the sync.
  _morph(o, m) {
    for (const { name } of Array.from(o.attributes)) {
      if (_WIRING_ATTRS.has(name)) continue;
      if (!m.hasAttribute(name)) o.removeAttribute(name);
    }
    for (const { name, value } of Array.from(m.attributes)) {
      if (o.getAttribute(name) !== value) o.setAttribute(name, value);
    }
    if (o.tagName === "STYLE") {
      if (o.textContent !== m.textContent) o.textContent = m.textContent;
      return;
    }
    const a = Array.from(o.childNodes);
    const b = Array.from(m.childNodes);
    for (let i = 0; i < Math.max(a.length, b.length); i++) {
      const oc = a[i];
      const mc = b[i];
      if (!mc) { oc.remove(); continue; }
      if (!oc) { o.appendChild(mc); continue; }
      if (oc.nodeType === Node.TEXT_NODE && mc.nodeType === Node.TEXT_NODE) {
        if (oc.data !== mc.data) oc.data = mc.data;
        continue;
      }
      const same = oc.nodeType === Node.ELEMENT_NODE && mc.nodeType === Node.ELEMENT_NODE &&
        oc.tagName === mc.tagName && (!mc.matches(_INTERACTIVE) || _sameIdentity(oc, mc));
      if (!same) { oc.replaceWith(mc); continue; }
      this._morph(oc, mc);
    }
    // A kept control shows the value the markup asks for (the user's own
    // edits are already in the markup: the handlers store them first).
    if ((o.tagName === "INPUT" || o.tagName === "SELECT") && o.value !== m.value) o.value = m.value;
  }

  _render() {
    if (!this._hass) return;
    _setLang(this._hass);
    // First render in a language: wait for its strings (one fetch, cached).
    if (!_strings[_lang]) {
      if (!this._stringsWait) {
        this._stringsWait = _loadStrings(this._hass).then(() => {
          this._stringsWait = null;
          this._render();
        });
      }
      return;
    }
    // A full rebuild discards any open stop-confirmation prompt.
    this._confirmPending = false;
    // Card-size hint; only the individual-mode views set it (see getCardSize).
    this._lastTileCount = null;

    const entity = this._config.entity;
    const state = this._hass.states[entity];

    if (!state) {
      this._html = `
        <ha-card header="Probe-ability">
          <div style="padding:16px;color:var(--error-color);">
            ${t("entity_not_found", { entity: _esc(entity) })}
          </div>
        </ha-card>`;
      return;
    }

    const attrs = state.attributes;
    const probeMode = attrs.probe_mode || this._probeMode;
    const phase = attrs.phase || "idle";
    const isActive = attrs.active || false;
    if (attrs.temp_unit) {
      this._tempUnit = attrs.temp_unit;
      try { localStorage.setItem("probe_ability_temp_unit", attrs.temp_unit); } catch (e) {}
    } else {
      this._tempUnit = this._tempUnit
        || localStorage.getItem("probe_ability_temp_unit")
        || "C";
    }

    // Keep probe_count in sync while we have live attributes
    if (attrs.probe_count) this._cacheProbeCount(attrs.probe_count);

    // Probe display names configured in the integration ("Green" …); cached
    // per entity so the idle view keeps them while attributes are missing.
    const namesKey = `probe_ability_probe_names:${entity}`;
    if (Array.isArray(attrs.probe_names)) {
      this._probeNames = attrs.probe_names;
      try { localStorage.setItem(namesKey, JSON.stringify(attrs.probe_names)); } catch (e) {}
    } else if (!this._probeNames) {
      try { this._probeNames = JSON.parse(localStorage.getItem(namesKey) || "[]"); }
      catch (e) { this._probeNames = []; }
    }

    // The integration's sensor per probe slot (null = empty slot), cached the
    // same way; drives which slots are shown and their availability check.
    const sensorsKey = `probe_ability_probe_sensors:${entity}`;
    if (Array.isArray(attrs.probe_sensors)) {
      this._configuredSensors = attrs.probe_sensors;
      try { localStorage.setItem(sensorsKey, JSON.stringify(attrs.probe_sensors)); } catch (e) {}
    } else if (!this._configuredSensors) {
      try { this._configuredSensors = JSON.parse(localStorage.getItem(sensorsKey) || "null"); }
      catch (e) { this._configuredSensors = null; }
    }

    this._signal = this._signalState(attrs);
    this._signalKey = this._signal.key;
    this._scheduleSignalCheck(this._signal.waitMs);

    if (!isActive) {
      this._renderIdle(attrs);
    } else if (probeMode === "individual") {
      // Individual mode always uses the per-probe view — each probe manages
      // its own collecting / active / done state independently.
      this._renderActiveIndividual(state, attrs);
    } else if (phase === "collecting") {
      this._renderCollecting(attrs);
    } else if (phase === "done") {
      this._renderDone(attrs);
    } else {
      this._renderActive(state, attrs);
    }
  }

  // ── Idle ──────────────────────────────────────────────────────────────

  _renderIdle(attrs) {
    this._graphData = {};   // the next cook starts a new history
    const probeMode = this._probeMode;
    // The integration's probe_count (probe slots in use) is authoritative — a
    // card config listing more sensors than the instance has must not add
    // slots it cannot start.  While the attributes are missing (HA starting
    // up, integration reloading) fall back to the cached count, then to the
    // card's own sensor list.
    const probeCount = attrs.probe_count || this._cachedProbeCount || this._probeSensors.length || 1;
    // probe_index tells us which integration probe this card's entity
    // represents; a card-config probe_sensors entry the integration does not
    // know is taken relative to it (see _slotSensors).
    const entityProbeIndex = this._entityProbeIndex(attrs);
    const available = this._availableProbeIndices(probeCount, entityProbeIndex);

    // No sensors at all, or ambient unavailable → inform the user, no start button
    if (!this._ambientOk() || available.length === 0) {
      this._renderNoSensors(attrs);
      return;
    }

    // Only one probe available → single-probe form, no mode toggle
    if (available.length === 1) {
      this._renderIdleSingleProbe(available[0], attrs);
      return;
    }

    // Two or more probes available → full UI with mode toggle
    let probeContent = "";
    if (probeMode === "individual") {
      probeContent = this._idleIndividualSlots(available);
    } else {
      probeContent = this._idleCombinedForm();
    }

    this._html = `
      <ha-card>
        <div style="padding:20px;">
          <div style="display:flex;align-items:center;gap:10px;margin-bottom:20px;">
            ${LOGO_SVG}
            <span style="font-size:1.3em;font-weight:500;">Probe-ability</span>
          </div>

          ${modeToggle(probeMode)}
          ${probeContent}
          ${this._timersSection(attrs)}
        </div>
      </ha-card>`;

    // Mode toggle buttons (kept across renders — wire once)
    this.querySelectorAll("#cp-mode-toggle button").forEach((btn) => {
      if (btn.dataset.wired) return;
      btn.dataset.wired = "1";
      btn.addEventListener("click", () => this._setProbeMode(btn.dataset.mode));
    });

    // Wire up preset dropdowns and start buttons
    if (probeMode === "individual") {
      for (const i of available) {
        this._wireIdleProbeSlot(i);
      }
      this._wireTileToggles(available.length);
    } else {
      this._wireIdleCombined();
    }
  }

  // No cook can be started, but cuts can be edited and timers planned: that is
  // often done before the thermometer is switched on.
  _renderNoSensors(attrs) {
    this._html = `
      <ha-card>
        <div style="padding:20px;">
          <div style="display:flex;align-items:center;gap:10px;margin-bottom:${this._hideNoData ? 8 : 20}px;">
            ${LOGO_SVG}
            <span style="font-size:1.3em;font-weight:500;">Probe-ability</span>
          </div>
          ${this._hideNoData ? `
          <div style="text-align:center;padding:4px 0 8px;font-size:0.85em;color:var(--secondary-text-color);">
            ${t("no_probe_sensors_short")}
          </div>` : `
          <div style="text-align:center;padding:20px 0;color:var(--warning-color);">
            <ha-icon icon="mdi:alert-outline" style="--mdc-icon-size:40px;"></ha-icon>
            <div style="font-size:1em;font-weight:500;margin-top:10px;">${t("no_probe_sensors")}</div>
            <div style="font-size:0.85em;color:var(--secondary-text-color);margin-top:6px;">
              ${t("no_probe_sensors_hint")}
            </div>
          </div>`}
          <div style="text-align:center;">
            <button data-pa-action="cuts"
              style="display:inline-flex;align-items:center;gap:6px;padding:6px 12px;border-radius:20px;cursor:pointer;
                     border:1px dashed var(--divider-color);background:none;color:var(--secondary-text-color);font-size:0.85em;">
              <ha-icon icon="mdi:pencil" style="--mdc-icon-size:16px;"></ha-icon>${t("cuts_edit")}
            </button>
          </div>
          ${this._hideNoData ? "" : this._timersSection(attrs)}
        </div>
      </ha-card>`;
  }

  _renderIdleSingleProbe(probeIndex, attrs) {
    const slotKey = `sp-${probeIndex}`;
    const state = this._slotState(slotKey);
    const unit = this._tempUnit || "C";
    this._html = `
      <ha-card>
        <div style="padding:20px;">
          <div style="display:flex;align-items:center;gap:10px;margin-bottom:20px;">
            ${LOGO_SVG}
            <span style="font-size:1.3em;font-weight:500;">Probe-ability</span>
          </div>
          <div>
            <div id="cp-form-${slotKey}">
              ${_presetSelector(slotKey, state, unit)}
              <div style="margin-top:4px;">
                <label style="display:block;font-size:0.85em;color:var(--secondary-text-color);margin-bottom:4px;">${t("target_temp_label", { unit: _unitLabel(unit) })}</label>
                ${tempInput(`cp-target-${slotKey}`, _toDisp(state.temp, unit), unit)}
              </div>
            </div>
            <button id="cp-start-single"
              style="width:100%;padding:12px;margin-top:16px;background:var(--primary-color);
                     color:var(--text-primary-color);border:none;border-radius:8px;
                     font-size:1em;font-weight:500;cursor:pointer;">
              ${t("start_cook")}
            </button>
          </div>
          ${this._timersSection(attrs)}
        </div>
      </ha-card>`;

    this._wireIdleSlot(slotKey, slotKey, { startId: "cp-start-single", isIndividual: true, probeIndex });
  }

  _idleCombinedForm() {
    const state = this._slotState("combined");
    const unit = this._tempUnit || "C";
    return `
      <div>
        <div id="cp-form-combined">
          ${_presetSelector("combined", state, unit)}
          <div style="margin-top:4px;">
            <label style="display:block;font-size:0.85em;color:var(--secondary-text-color);margin-bottom:4px;">${t("target_temp_label", { unit: _unitLabel(unit) })}</label>
            ${tempInput("cp-target-combined", _toDisp(state.temp, unit), unit)}
          </div>
        </div>
        <button id="cp-start-combined"
          style="width:100%;padding:12px;margin-top:16px;background:var(--primary-color);
                 color:var(--text-primary-color);border:none;border-radius:8px;
                 font-size:1em;font-weight:500;cursor:pointer;">
          ${t("start_cook")}
        </button>
      </div>`;
  }

  _idleIndividualSlots(available) {
    const unit = this._tempUnit || "C";
    const shown = available.length;
    let html = "";
    let open = 0;
    for (const i of available) {
      const state = this._slotState(i);
      const expanded = this._isExpanded(i, shown);
      if (expanded) open++;
      const detail = `
          <div id="cp-form-${i}" style="margin-top:6px;">
            ${_presetSelector(i, state, unit)}
            <div style="margin-top:4px;">
              <label style="display:block;font-size:0.8em;color:var(--secondary-text-color);margin-bottom:4px;">${t("target_label", { unit: _unitLabel(unit) })}</label>
              ${tempInput(`cp-target-${i}`, _toDisp(state.temp, unit), unit)}
            </div>
          </div>
          <button id="cp-start-${i}"
            style="width:100%;padding:10px;margin-top:10px;background:var(--primary-color);
                   color:var(--text-primary-color);border:none;border-radius:8px;
                   font-size:0.9em;font-weight:500;cursor:pointer;">
            ${t("start_probe", { name: this._probeName(i) })}
          </button>`;
      html += this._probeTile(i, {
        expanded,
        titleColor: "var(--primary-color)",
        subtitle: this._idleCookName(i),
        summary: this._idleSummary(state),
        detail,
      });
    }
    this._lastTileCount = shown;
    this._lastOpenCount = open;
    return this._tilesContainer(html, shown);
  }

  // ── Probe tiles ───────────────────────────────────────────────────────
  //
  // Both individual-mode views (idle, and active with mixed probe states)
  // render one tile per probe.  With probe_layout "collapsible" (default)
  // the tile header doubles as a summary row that toggles the detail, so a
  // 4-probe card is a few short rows plus whatever the user opened.  With
  // "grid" every tile is open and tiles flow into 2 columns on wide cards.

  // Preset chosen for an idle slot, or "" for a custom temperature.
  _idleCookName(i) {
    const s = this._slotState(i);
    const name = _makeCookName(s.category, s.cut, s.doneness);
    return name === "Custom" ? "" : name;
  }

  _idleSummary(slotState) {
    const unit = this._tempUnit || "C";
    return {
      primary: `${_toDisp(slotState.temp, unit)}${_unitLabel(unit)}`,
      secondary: t("not_started"),
    };
  }

  // Collapsed-row figures for one probe: a bold primary value, a small
  // secondary line and a thin progress bar, so the key facts (and any alert)
  // stay visible without opening the tile.  pd is a probeData entry from
  // _renderActiveIndividual; phaseColor its phase colour.
  _probeSummary(i, pd, shouldPull, phaseColor) {
    if (!pd.active) return this._idleSummary(this._slotState(i));
    const unit = this._tempUnit || "C";
    const fmt = (v) => `${_toDisp(v, unit)}${_unitLabel(unit)}`;
    const cur = pd.currentTemp != null ? fmt(pd.currentTemp) : "—";

    if (pd.lost) {
      const ts = pd.lastReadingTs;
      return {
        primary: t("no_signal"),
        primaryColor: "var(--error-color)",
        secondary: ts
          ? t("last_reading", { time: new Date(ts * 1000).toLocaleTimeString(_locale, { hour: "2-digit", minute: "2-digit" }) })
          : cur,
        secondaryColor: "var(--error-color)",
      };
    }
    if (pd.phase === "collecting") {
      // Same status as the open tile.
      const st = collectStatus(pd.readingsCount || 0, pd.collectProgress, pd.collectWaitingRise);
      return {
        primary: cur,
        secondary: st.text,
        progress: { pct: st.pct, color: "var(--warning-color)" },
      };
    }
    if (pd.phase === "done") {
      return {
        primary: t("target_reached"),
        primaryColor: "var(--success-color)",
        secondary: pd.currentTemp != null ? cur : "",
        progress: { pct: 100, color: "var(--success-color)" },
      };
    }

    // Prediction phases: temperature progress (current → target), coloured
    // like the open tile's bar.
    const tgt = pd.targetTemp != null ? fmt(pd.targetTemp) : "—";
    const primary = pd.timeRemaining ? formatTime(pd.timeRemaining) : "—";
    const progress = (pd.currentTemp != null && pd.targetTemp > 0)
      ? { pct: Math.min((pd.currentTemp / pd.targetTemp) * 100, 100),
          color: shouldPull ? "var(--warning-color)" : phaseColor }
      : null;
    if (shouldPull) {
      return {
        primary,
        primaryColor: "var(--warning-color)",
        secondary: t("remove_from_heat_now"),
        secondaryColor: "var(--warning-color)",
        progress,
      };
    }
    if (pd.phase === "unreachable") {
      return { primary, secondary: t("unreachable_short"), secondaryColor: "var(--error-color)", progress };
    }
    if (pd.phase === "stall") {
      return { primary, secondary: `${cur} → ${tgt} ${t("stalled")}`, secondaryColor: "var(--error-color)", progress };
    }
    return { primary, secondary: `${cur} → ${tgt}`, progress };
  }

  // ── Graph view ────────────────────────────────────────────────────────
  //
  // `view: graph` swaps the ring for a chart of the cook's temperature history
  // with a forecast to the target.  The series (too long for sensor attributes)
  // comes from the integration's probe_ability/history websocket command,
  // fetched from a render at most every GRAPH_REFRESH_MS and drawn as plain
  // inline SVG.  The toggle button overrides the configured view for this card
  // entity — only for as long as the configured value stays what it was, so
  // changing `view` in the editor always wins.

  // The choice is per card and per probe tile — `key` is "combined" or the
  // probe slot — so toggling one tile leaves the others alone.  It is stored per
  // card *configuration* (entity + the probes it shows), because cards have no
  // identity of their own; each live card keeps its own copy (_views), so two
  // cards with the same entity do not follow each other until the page reloads.
  // A configuration seen for the first time takes over the choice of a related
  // one (see _relatedViews), so adding a probe to a card keeps its graph.
  get _viewPrefix() { return `probe_ability_view:${this._config.entity}|`; }
  get _viewKey() { return this._viewPrefix + (this._config.probe_sensors || []).join(","); }
  get _viewBase() { return this._config?.view === "graph" ? "graph" : "ring"; }

  _storedViews() {
    try {
      const o = JSON.parse(localStorage.getItem(this._viewKey) || "null");
      if (o && o.base === this._viewBase && o.views && typeof o.views === "object") return o.views;
      if (!o) {
        // Saved even when empty: from now on this card only follows its own button.
        const views = this._relatedViews();
        localStorage.setItem(this._viewKey, JSON.stringify({ base: this._viewBase, views }));
        return views;
      }
    } catch (e) {}
    return {};
  }

  // The saved choice of the configuration this card most likely had before its
  // probes were changed: same entity and `view`, and one probe list contains the
  // other (no list = every probe).  Cards for different probes stay separate.
  _relatedViews() {
    const probes = (key) => key.slice(this._viewPrefix.length).split(",").filter(Boolean);
    const mine = probes(this._viewKey);
    let best = {}, bestShared = -1;
    for (let n = 0; n < localStorage.length; n++) {
      const key = localStorage.key(n);
      if (!key.startsWith(this._viewPrefix)) continue;
      const theirs = probes(key);
      const shared = mine.filter((id) => theirs.includes(id)).length;
      if (mine.length && theirs.length && shared < Math.min(mine.length, theirs.length)) continue;
      let o = null;
      try { o = JSON.parse(localStorage.getItem(key)); } catch (e) {}
      if (o?.base !== this._viewBase || !o.views || !Object.keys(o.views).length) continue;
      if (shared > bestShared) { best = o.views; bestShared = shared; }
    }
    return { ...best };
  }

  _viewFor(key) {
    const v = (this._views || (this._views = this._storedViews()))[key];
    return v === "ring" || v === "graph" ? v : this._viewBase;
  }

  _setView(key, view) {
    this._views = { ...(this._views || this._storedViews()), [key]: view };
    // Merge into what is stored now rather than overwriting it: another card
    // with the same configuration may have saved its own tiles meanwhile.
    try {
      localStorage.setItem(this._viewKey, JSON.stringify({
        base: this._viewBase, views: { ...this._storedViews(), [key]: view },
      }));
    } catch (e) {}
    this._render();
  }

  // The ring/graph switch for `key` (see _viewFor).  `float` pins it to the
  // top-right corner of a position:relative wrapper, above the ring (which is
  // positioned too and would otherwise take the button's clicks); the
  // graph carries it in its own header row instead.
  _viewToggle(id, float, key) {
    const next = this._viewFor(key) === "graph" ? "ring" : "graph";
    const label = next === "graph" ? t("switch_to_graph") : t("switch_to_ring");
    return `<button id="${id}" class="pa-view-toggle" data-view-key="${key}" title="${label}" aria-label="${label}"
        style="${float ? "position:absolute;top:0;right:0;z-index:1;" : ""}background:none;border:none;padding:2px;margin:0;
               cursor:pointer;color:var(--secondary-text-color);line-height:0;flex-shrink:0;">
        <ha-icon icon="${next === "graph" ? "mdi:chart-line" : "mdi:timer-outline"}" style="--mdc-icon-size:20px;"></ha-icon>
      </button>`;
  }

  // Wire the toggles once (data-wired); what they switch to is read from
  // data-next at click time, so a kept button never goes stale.
  _wireViewToggles() {
    for (const b of this.querySelectorAll(".pa-view-toggle")) {
      b.dataset.next = this._viewFor(b.dataset.viewKey) === "graph" ? "ring" : "graph";
      if (b.dataset.wired) continue;
      b.dataset.wired = "1";
      b.addEventListener("click", (e) => {
        e.stopPropagation();
        this._setView(b.dataset.viewKey, b.dataset.next);
      });
    }
  }

  // Last history payload for probe i (null until the first answer).  Starts a
  // fetch when the cached one is older than GRAPH_REFRESH_MS; the answer
  // re-renders the card, which finds the cache fresh and does not fetch again.
  // `combined` (combined mode) lets the backend pick the probe that sets the
  // shared countdown — the slowest — and says which one it was (data.probe).
  _fetchGraph(i, combined) {
    const cache = this._graphData || (this._graphData = {});
    const key = combined ? "combined" : i;
    const g = cache[key] || (cache[key] = { data: null, at: 0, busy: false });
    if (g.busy || Date.now() - g.at < GRAPH_REFRESH_MS || !this._hass?.callWS) return g.data;
    g.busy = true;
    g.at = Date.now();   // a failed request backs off for the same interval
    const msg = { type: "probe_ability/history", entity_id: this._config.entity, probe: i };
    if (combined) msg.combined = true;
    this._hass.callWS(msg)
      .then((data) => { g.data = data; g.failed = false; })
      .catch(() => { g.failed = !g.data; })   // keep showing the last good series
      .finally(() => {
        g.busy = false;
        // Never rebuild under a form control or an open stop prompt.
        if (this._viewFor(key) === "graph" && !this._confirmPending && !this._formControlFocused()) this._render();
      });
    return g.data;
  }

  // The graphs are drawn at the width they really have.  After a render, measure
  // each one; when the width differs from the one it was drawn for, remember it
  // and render again.  A ResizeObserver on the card repeats this when the card
  // is resized.  Guarded against oscillation (a scrollbar appearing as the
  // height changes can shift the width back and forth): at most 4 refits per 2 s.
  _fitGraphs() {
    this._fitTimer = null;
    const root = this.firstElementChild;
    if (!root) return;
    const graphs = root.querySelectorAll("svg[data-gkey]");
    if (graphs.length && typeof ResizeObserver !== "undefined" && this._roEl !== root) {
      this._ro?.disconnect();
      this._ro = new ResizeObserver(() => this._scheduleFit(150));
      this._ro.observe(root);
      this._roEl = root;
    }
    const widths = this._graphW || (this._graphW = {});
    let changed = false;
    for (const svg of graphs) {
      const w = Math.round(svg.getBoundingClientRect().width);
      if (w >= 120 && Math.abs(w - (widths[svg.dataset.gkey] || 0)) > 3) {
        widths[svg.dataset.gkey] = w;
        changed = true;
      }
    }
    if (!changed) return;
    const now = Date.now();
    this._fitStamps = (this._fitStamps || []).filter((ts) => now - ts < 2000);
    if (this._fitStamps.length >= 4) return;
    this._fitStamps.push(now);
    if (!this._confirmPending && !this._formControlFocused()) this._render();
  }

  _scheduleFit(ms) {
    if (this._fitTimer) clearTimeout(this._fitTimer);
    this._fitTimer = setTimeout(() => this._fitGraphs(), ms);
  }

  connectedCallback() {
    _cards.add(this);
    if (!this._clicksWired) {
      this._clicksWired = true;
      this.addEventListener("click", (e) => this._onAction(e));
    }
    clearInterval(this._timerTick);
    this._timerTick = setInterval(() => {
      this.querySelectorAll("[data-timer-due]").forEach((el) => {
        const left = _timerLeft(parseFloat(el.dataset.timerDue));
        if (el.textContent !== left) el.textContent = left;
      });
    }, 1000);
  }

  // Buttons marked data-pa-action, wherever they are and however often the
  // markup around them is rebuilt.
  _onAction(e) {
    const btn = e.target.closest?.("[data-pa-action]");
    if (!btn || !this.contains(btn)) return;
    if (btn.dataset.paAction === "cuts") openCutsDialog(this);
    if (btn.dataset.paAction === "timer-add") openTimerDialog(this);
    if (btn.dataset.paAction === "timer-remove") {
      btn.disabled = true;
      const entryId = this._entryId();
      // Home Assistant shows a toast when a service call fails.
      Promise.resolve(this._hass.callService("probe_ability", "remove_timer", {
        timer_id: btn.dataset.timerId,
        ...(entryId ? { entry_id: entryId } : {}),
      })).catch(() => {}).finally(() => { btn.disabled = false; });
    }
  }

  // The list of cuts changed: redraw the setup forms, unless in use.
  _refreshIdle() {
    if (!this._hass || this._confirmPending || this._formControlFocused()) return;
    this._saveIdleFormState();
    this._render();
  }

  disconnectedCallback() {
    _cards.delete(this);
    clearInterval(this._timerTick);
    clearTimeout(this._signalTimer);
    this._ro?.disconnect();
    this._ro = this._roEl = null;
    if (this._fitTimer) clearTimeout(this._fitTimer);
    this._fitTimer = null;
  }

  // Graph for probe i.  o = { toggleId, color, pullC, timeRemaining, compact, showEta,
  //                           combined, caption }
  // pullC is °C, or a function of the probe slot the data turned out to be for
  // (combined mode: the backend chooses the probe).  caption names that probe.
  _graphBlock(i, o) {
    const g = this._fetchGraph(i, o.combined);
    const unit = this._tempUnit || "C";
    const ul = _unitLabel(unit);
    const compact = !!o.compact;
    // Drawn at the width the chart really has (measured after a render, see
    // _fitGraphs), so 1 unit = 1 CSS px and text / strokes keep their size on a
    // wide tile instead of being scaled up with the picture.
    const gkey = o.combined ? "combined" : i;
    const W = this._graphW?.[gkey] || (compact ? 230 : 320);
    const H = Math.max(110, Math.min(190, Math.round(W * 0.5)));
    const toggle = this._viewToggle(o.toggleId, false, gkey);
    const rd = g && Array.isArray(g.readings) ? g.readings : [];
    const row = (inner) => `<div style="display:flex;align-items:center;justify-content:space-between;gap:8px;min-height:24px;">${inner}${toggle}</div>`;

    if (rd.length < 2) {
      return `${row("<span></span>")}
        <div style="aspect-ratio:${W}/${H};display:flex;align-items:center;justify-content:center;
                    font-size:0.8em;color:var(--secondary-text-color);">${this._graphData?.[gkey]?.failed ? t("graph_unavailable") : t("graph_loading")}</div>`;
    }

    const pullC = typeof o.pullC === "function" ? o.pullC(g.probe ?? i) : o.pullC;
    const f = (c) => (unit === "F" ? c * 9 / 5 + 32 : c);
    const num = (n) => n.toFixed(1);
    const line = (pts) => pts.map(([x, y], k) => `${k ? "L" : "M"}${num(x)} ${num(y)}`).join(" ");
    const clock = (ts) => new Date(ts * 1000).toLocaleTimeString(_locale, { hour: "2-digit", minute: "2-digit" });

    // Without a signal the forecast and ETA are old news: history only.
    const fc = o.lost ? null : g.forecast || null;
    const t0 = g.start_ts ?? rd[0][0];
    const tNow = rd[rd.length - 1][0];
    const tEnd = Math.max(fc ? fc.band[fc.band.length - 1][0] : 0, tNow + Math.max(300, (tNow - t0) * 0.08));
    const span = Math.max(tEnd - t0, 1);
    const L = 30, R = 24, T = 10, B = 20;   // R leaves room to centre the ETA label under its marker
    const pw = W - L - R, ph = H - T - B;
    const X = (ts) => L + ((ts - t0) / span) * pw;

    // Target in force over time (it can change mid-cook): [[elapsed_s, °C], …].
    const tgt = g.target_history && g.target_history.length ? g.target_history : [[0, g.target_temp]];
    const vals = rd.map((r) => f(r[1])).concat(tgt.map((h) => f(h[1])));
    if (pullC != null) vals.push(f(pullC));
    // Optionally fit the axis to the ambient line as well (otherwise ambient
    // is drawn only where it falls inside the probe / target range).
    if (this._graphAmbient) for (const r of rd) vals.push(f(r[2]));
    let lo = Math.min(...vals), hi = Math.max(...vals);
    const step = [1, 2, 5, 10, 20, 25, 50, 100].find((s) => s >= Math.max(hi - lo, 10) / 4) || 100;
    lo = Math.floor(lo / step) * step;
    hi = Math.ceil(hi / step) * step;
    // Nobody grilling cares about 0–20 °C: once the cook is above that (the
    // newest reading, the target and the pull temperature all are), start the
    // axis there and give the room to the top.  Colder readings, from before,
    // leave through the bottom edge (the lines are clipped to the plot).
    const floorLo = f(20);
    const keyVals = tgt.map((h) => f(h[1])).concat(pullC != null ? [f(pullC)] : [], [f(rd[rd.length - 1][1])]);
    if (lo < floorLo && Math.min(...keyVals) >= floorLo) lo = floorLo;   // not a multiple of step: gridlines start above it
    if (hi - lo < step) hi = lo + step;
    const Y = (v) => T + (1 - (v - lo) / (hi - lo)) * ph;

    const label = "font-size:10px;fill:var(--secondary-text-color);";
    let grid = "";
    for (let v = Math.ceil(lo / step - 1e-9) * step; v <= hi + 1e-9; v += step) {
      grid += `<line x1="${L}" y1="${num(Y(v))}" x2="${W - R}" y2="${num(Y(v))}" stroke="var(--divider-color)" stroke-width="1" stroke-opacity="0.6"/>
        <text x="${L - 4}" y="${num(Y(v))}" text-anchor="end" dominant-baseline="middle" style="${label}">${Math.round(v)}</text>`;
    }

    // Target: a step line, flat out to the right edge.
    let tp = "";
    tgt.forEach((h, k) => {
      const x = X(t0 + h[0]), y = Y(f(h[1]));
      tp += k ? `H${num(x)} V${num(y)} ` : `M${num(x)} ${num(y)} `;
    });
    tp += `H${num(L + pw)}`;
    const yTgt = Y(f(g.target_temp));
    // Target / pull labels sit where the current target starts (the left edge
    // unless it changed mid-cook), clear of the ETA marker at the right.
    const lblX = X(t0 + tgt[tgt.length - 1][0]) + 3;

    const showAmb = this._graphAmbient || rd.some((r) => f(r[2]) <= hi);
    const tempSm = _smoothSeries(rd.map((r) => f(r[1])));
    const ambSm = _smoothSeries(rd.map((r) => f(r[2])));
    const cid = `pa-clip-${this._gid || (this._gid = ++_graphSeq)}-${o.toggleId}`;
    const pullY = pullC != null && pullC < g.target_temp ? Y(f(pullC)) : null;

    let forecast = "";
    let etaX = null, etaText = "";
    if (fc) {
      const up = fc.band.map((b) => [X(b[0]), Y(f(b[2]))]);
      const dn = fc.band.map((b) => [X(b[0]), Y(f(b[1]))]).reverse();
      const ex = X(fc.eta_ts);
      // The earliest / latest forecast: the band's edges, each drawn up to the
      // moment it reaches the target.
      const exEarly = X(fc.early_ts), exLate = X(fc.late_ts);
      const earlyEdge = fc.band.filter((b) => b[0] < fc.early_ts).map((b) => [X(b[0]), Y(f(b[2]))]);
      earlyEdge.push([exEarly, yTgt]);
      const edge = (d) => `<path d="${d}" fill="none" stroke="${o.color}" stroke-opacity="0.6" stroke-width="1" stroke-dasharray="1 3" stroke-linecap="round"/>`;
      // The finish window itself: a bar on the target line from the earliest to the latest time.
      const window_ = `<line x1="${num(exEarly)}" y1="${num(yTgt)}" x2="${num(exLate)}" y2="${num(yTgt)}"
            stroke="${o.color}" stroke-opacity="0.5" stroke-width="4" stroke-linecap="round"/>`;
      forecast = `
        <path d="${line(up)} ${line(dn).replace(/^M/, "L")} Z" fill="${o.color}" fill-opacity="0.2" stroke="none"/>
        ${edge(line(earlyEdge))}${edge(line(dn))}
        ${window_}
        <path d="${line(fc.curve.map((p) => [X(p[0]), Y(f(p[1]))]))}" fill="none" stroke="${o.color}"
              stroke-width="1.5" stroke-dasharray="4 3" stroke-linecap="round"/>
        <circle cx="${num(ex)}" cy="${num(yTgt)}" r="3" fill="var(--card-background-color, #fff)" stroke="${o.color}" stroke-width="1.5"/>`;
      etaX = ex;
      etaText = clock(fc.eta_ts);
    }

    const cur = rd[rd.length - 1][1];
    const nowX = X(tNow), nowY = Y(f(cur));
    const curText = `${f(cur).toFixed(1)}°`;

    // Time labels under the axis, each centred on its marker; one is dropped
    // when it would run into a neighbour (≈5.6 px per character at 10 px).
    const half = (txt) => txt.length * 2.8 + 3;
    const axis = [{ x: X(t0), txt: clock(t0), anchor: "start", bold: false }];
    if (etaX != null) axis.push({ x: etaX, txt: etaText, anchor: "middle", bold: true });
    const nowTxt = clock(tNow);
    if (axis.every((a) => Math.abs(a.x - nowX) > half(a.txt) + half(nowTxt) + (a.anchor === "start" ? half(a.txt) : 0))) {
      axis.push({ x: nowX, txt: nowTxt, anchor: "middle", bold: false });
    }
    const xLabels = axis.map((a) => {
      const hw = half(a.txt);
      const x = a.anchor === "start" ? a.x : Math.max(L + hw, Math.min(W - hw, a.x));
      return `<text x="${num(x)}" y="${H - 5}" text-anchor="${a.anchor}" style="${label}${a.bold ? "font-weight:600;" : ""}">${a.txt}</text>`;
    }).join("");
    const eta = fc ? clock(fc.eta_ts) : "";
    const aria = fc
      ? t("graph_aria_eta", { temp: `${Math.round(f(cur))}${ul}`, target: `${Math.round(f(g.target_temp))}${ul}`, eta })
      : t("graph_aria", { temp: `${Math.round(f(cur))}${ul}`, target: `${Math.round(f(g.target_temp))}${ul}` });

    // The ambient line is faint and unnamed otherwise: label it beside "now" when it is in view.
    const ambNow = f(rd[rd.length - 1][2]);
    const ambLabel = showAmb && ambNow >= lo && ambNow <= hi
      ? `<text x="${num(nowX - 6)}" y="${num(Y(ambNow) - 3)}" text-anchor="end" style="${label}opacity:0.8;">${t("graph_ambient")}</text>`
      : "";
    // Dotted guides from the newest reading to both axes, and its value.
    const guide = `<path d="M${L} ${num(nowY)} H${num(nowX)} V${T + ph}" fill="none" stroke="var(--secondary-text-color)"
          stroke-opacity="0.7" stroke-width="1" stroke-dasharray="1 3" stroke-linecap="round"/>`;
    // Above-left of the dot (the line arrives from below-left, the forecast leaves
    // to the upper right); below-right instead when the dot is too close to the axis.
    const leftRoom = nowX - 7 - curText.length * 6.2 >= L;
    const curLabel = `<text x="${num(leftRoom ? nowX - 7 : nowX + 7)}" y="${num(leftRoom ? Math.max(nowY - 7, T + 8) : Math.min(nowY + 15, T + ph - 3))}"
          text-anchor="${leftRoom ? "end" : "start"}" style="font-size:11px;font-weight:700;fill:${o.color};">${curText}</text>`;

    const doneAt = o.showEta === false ? "" : (eta || etaFromMinutes(o.timeRemaining));
    const range = fc
      ? `<div style="text-align:center;font-size:0.72em;color:var(--secondary-text-color);margin-top:2px;">${t("graph_range", { min: clock(fc.early_ts), max: clock(fc.late_ts) })}</div>`
      : "";
    // Header row, left of the view toggle: which probe a combined-mode graph follows.
    const caption = o.caption && g.probe != null
      ? `<span style="min-width:0;overflow:hidden;white-space:nowrap;text-overflow:ellipsis;font-size:0.72em;color:var(--secondary-text-color);">${t("graph_slowest", { name: this._probeName(g.probe) })}</span>`
      : "<span></span>";
    const summary = o.lost
      ? `<div style="text-align:center;margin-top:4px;font-size:0.85em;color:var(--error-color);">${t("no_signal")}</div>`
      : o.timeRemaining
      ? `<div style="text-align:center;margin-top:4px;font-size:${compact ? "0.85em" : "0.95em"};">
           <strong style="font-size:1.15em;">${formatTime(o.timeRemaining)}</strong>
           <span style="color:var(--secondary-text-color);">${t("remaining")}${doneAt ? ` · ${t("done_at", { eta: doneAt })}` : ""}</span>
         </div>`
      : `<div style="text-align:center;margin-top:4px;font-size:0.85em;color:var(--secondary-text-color);">${t("estimating")}</div>`;

    return `
      ${row(caption)}
      <svg viewBox="0 0 ${W} ${H}" data-gkey="${gkey}" role="img" aria-label="${aria}" style="display:block;width:100%;height:auto;">
        <defs><clipPath id="${cid}"><rect x="${L}" y="${T}" width="${pw}" height="${ph}"/></clipPath></defs>
        ${grid}
        ${showAmb ? `<path d="${_smoothPath(rd.map((r, k) => [X(r[0]), Y(ambSm[k])]))}" fill="none"
                           stroke="var(--secondary-text-color)" stroke-opacity="0.4" stroke-width="1" clip-path="url(#${cid})"/>` : ""}
        ${guide}
        <path d="${tp}" fill="none" stroke="var(--success-color)" stroke-width="1" stroke-dasharray="4 3"/>
        <text x="${num(lblX)}" y="${num(yTgt - 3)}" text-anchor="start" style="${label}fill:var(--success-color);">${t("graph_target")} ${Math.round(f(g.target_temp))}°</text>
        ${pullY != null ? `
          <line x1="${L}" y1="${num(pullY)}" x2="${W - R}" y2="${num(pullY)}" stroke="var(--warning-color)" stroke-width="1" stroke-dasharray="1 3" stroke-linecap="round"/>
          <text x="${num(lblX)}" y="${num(pullY + 11)}" text-anchor="start" style="${label}fill:var(--warning-color);">${t("graph_pull")} ${Math.round(f(pullC))}°</text>` : ""}
        ${forecast}
        <path d="${_smoothPath(rd.map((r, k) => [X(r[0]), Y(tempSm[k])]))}" fill="none" stroke="${o.color}"
              stroke-width="1.5" stroke-linejoin="round" stroke-linecap="round" clip-path="url(#${cid})"/>
        <circle cx="${num(nowX)}" cy="${num(nowY)}" r="3" fill="${o.color}"/>
        ${curLabel}
        ${ambLabel}
        ${xLabels}
      </svg>
      ${summary}${range}`;
  }

  // One probe tile.
  //   opts.expanded   — render the detail block?
  //   opts.titleColor — colour of "Probe N" (and its icon)
  //   opts.icon       — mdi icon after the name, "" for none
  //   opts.subtitle   — preset name shown after the name while collapsed
  //   opts.rightHtml  — header right side while open (target, confidence…)
  //   opts.summary    — { primary, secondary, primaryColor?, secondaryColor?, progress? } while
  //                     collapsed; progress = { pct, color } draws a thin bar under the row
  //   opts.alert      — warning-coloured border (pull-from-heat)
  //   opts.detail     — HTML of the detail block (content + action button)
  _probeTile(i, opts) {
    const collapsible = this._collapsible;
    const expanded = !!opts.expanded;
    const icon = opts.icon
      ? `<ha-icon icon="${opts.icon}" style="--mdc-icon-size:16px;vertical-align:middle;margin-left:4px;"></ha-icon>`
      : "";
    const subtitle = !expanded && opts.subtitle
      ? `<span style="font-weight:400;color:var(--secondary-text-color);"> · ${_esc(opts.subtitle)}</span>`
      : "";
    const sm = opts.summary || {};
    const right = expanded
      ? (opts.rightHtml || "")
      : `<div style="text-align:right;line-height:1.3;">
              <div style="font-size:0.95em;font-weight:600;color:${sm.primaryColor || "var(--primary-text-color)"};">${sm.primary ?? ""}</div>
              ${sm.secondary
                ? `<div style="font-size:0.72em;color:${sm.secondaryColor || "var(--secondary-text-color)"};">${sm.secondary}</div>`
                : ""}
            </div>`;
    const chevron = collapsible
      ? `<ha-icon icon="mdi:chevron-${expanded ? "up" : "down"}"
             style="--mdc-icon-size:20px;color:var(--secondary-text-color);flex-shrink:0;margin:-2px -4px 0 0;"></ha-icon>`
      : "";
    const toggle = collapsible
      ? ` data-toggle-probe="${i}" role="button" tabindex="0" title="${expanded ? t("collapse") : t("expand")}"`
      : "";
    // Open tile: the short title keeps its width and the right block (which
    // may hold a long preset name) wraps — or, in a narrow tile of a
    // multi-column layout, drops onto its own line under the title (the
    // header is allowed to wrap).  Collapsed row: single line — the right
    // block keeps its width and the title (name · preset) is ellipsised.
    const titleStyle = expanded
      ? "flex-shrink:0;white-space:nowrap;"
      : "min-width:0;overflow:hidden;white-space:nowrap;text-overflow:ellipsis;line-height:1.5;";
    const rightStyle = expanded ? "min-width:0;margin-left:auto;" : "flex-shrink:0;";
    // Collapsed headers get no inline flex-wrap so the container-query rule in
    // _tilesContainer (wrap inside narrow tiles) can apply.
    const headerWrap = expanded ? "flex-wrap:wrap;" : "";
    const bar = !expanded && sm.progress
      ? `<div style="background:var(--divider-color);border-radius:3px;height:4px;overflow:hidden;margin-top:8px;">
              <div style="background:${sm.progress.color};height:100%;width:${sm.progress.pct.toFixed(1)}%;
                          border-radius:3px;transition:width 1s ease;"></div>
            </div>`
      : "";
    return `
        <div class="pa-tile" style="border:1px solid ${opts.alert ? "var(--warning-color)" : "var(--divider-color)"};border-radius:10px;
                    padding:12px;container-type:inline-size;${this._probeLayout === "vertical" ? "margin-bottom:10px;" : ""}">
          <div${toggle} class="pa-head ${expanded ? "pa-open" : "pa-collapsed"}"
               style="display:flex;${headerWrap}justify-content:space-between;align-items:flex-start;gap:8px;
                      margin-bottom:${expanded ? 4 : 0}px;${collapsible ? "cursor:pointer;user-select:none;" : ""}">
            <div class="pa-title" style="${titleStyle}font-size:0.9em;font-weight:600;color:${opts.titleColor};">
              ${this._probeName(i)}${icon}${subtitle}
            </div>
            <div class="pa-right" style="display:flex;align-items:flex-start;gap:6px;${rightStyle}">
              ${right}${chevron}
            </div>
          </div>
          ${bar}
          ${expanded ? opts.detail : ""}
        </div>`;
  }

  // Wraps the `count` probe tiles according to probe_layout:
  //   vertical   — a plain stack (tiles carry their own bottom margin);
  //   grid       — 2 columns: each track is at least half the width (never
  //                more than 2 columns, however wide the card) and at least
  //                150 px (a very narrow card falls back to one column);
  //   horizontal — all tiles in one row when each can be ≥150 px wide,
  //                otherwise as many per row as fit.  Two probes sit side by
  //                side on any card from ~350 px; four need ~660 px.
  //
  // A collapsed row normally keeps to one line (name · preset | figures), but a
  // narrow tile in a multi-column layout has no room for both, so inside tiles
  // under ~210 px of content width the figures drop to a second line.  The
  // tile is a container-query container; browsers without container queries
  // just keep the single squeezed line.
  _tilesContainer(html, count) {
    const css = `<style>
      @container (max-width: 210px) {
        .pa-head.pa-collapsed { flex-wrap: wrap; }
        .pa-head.pa-collapsed > .pa-title { flex-basis: 100%; }
        .pa-head.pa-collapsed > .pa-right { margin-left: auto; }
      }
    </style>`;
    if (this._probeLayout === "vertical") return css + html;
    const n = Math.max(1, count || 1);
    const share = this._probeLayout === "grid"
      ? "calc(50% - 5px)"
      : `calc((100% - ${(n - 1) * 10}px) / ${n})`;
    return `${css}<div style="display:grid;
                        grid-template-columns:repeat(auto-fit,minmax(max(150px,${share}),1fr));
                        gap:10px;align-items:start;margin-bottom:10px;">${html}</div>`;
  }

  // Per-card map probeIndex → expanded, keyed by the card's entity so several
  // instances on one page don't share state.  Untouched tiles default to open
  // when at most two probes are shown (the card looks as it always did) and to
  // collapsed once a third probe would make it scroll.
  _expandedMap() {
    try {
      const all = JSON.parse(localStorage.getItem("probe_ability_expanded") || "{}");
      return all[this._config.entity] || {};
    } catch (e) { return {}; }
  }

  _isExpanded(i, shownCount) {
    if (!this._collapsible) return true;
    const v = this._expandedMap()[i];
    return typeof v === "boolean" ? v : shownCount <= 2;
  }

  _toggleExpanded(i, shownCount) {
    const next = !this._isExpanded(i, shownCount);
    try {
      const all = JSON.parse(localStorage.getItem("probe_ability_expanded") || "{}");
      all[this._config.entity] = { ...(all[this._config.entity] || {}), [i]: next };
      localStorage.setItem("probe_ability_expanded", JSON.stringify(all));
    } catch (e) { /* ignore quota errors */ }
    this._render();
  }

  // Tile headers survive re-renders (see _morph), so wire each one once and
  // read the tile count at click time rather than capturing it.
  _wireTileToggles(shownCount) {
    this.querySelectorAll("[data-toggle-probe]").forEach((el) => {
      el.dataset.shown = String(shownCount);
      if (el.dataset.wired) return;
      el.dataset.wired = "1";
      const toggle = () => this._toggleExpanded(
        parseInt(el.dataset.toggleProbe, 10), parseInt(el.dataset.shown, 10),
      );
      el.addEventListener("click", toggle);
      el.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          toggle();
        }
      });
    });
  }

  // Rebuild only the preset selector + temp label inside one form wrapper div,
  // then re-wire its event handlers.  Much cheaper than a full card re-render
  // and avoids scroll jumps / losing focus on sibling elements.
  _refreshForm(idSuffix, stateKey, opts) {
    const container = this.querySelector(`#cp-form-${idSuffix}`);
    if (!container) { this._render(); return; }
    const state = this._slotState(stateKey);
    const unit = this._tempUnit || "C";
    container.innerHTML = `
      ${_presetSelector(idSuffix, state, unit)}
      <div style="margin-top:4px;">
        <label style="display:block;font-size:0.85em;color:var(--secondary-text-color);margin-bottom:4px;">
          ${t("target_temp_label", { unit: _unitLabel(unit) })}
        </label>
        ${tempInput(`cp-target-${idSuffix}`, _toDisp(state.temp, unit), unit)}
      </div>`;
    this._wireIdleSlot(stateKey, idSuffix, opts);
  }

  _wireIdleCombined() {
    this._wireIdleSlot("combined", "combined", { startId: "cp-start-combined" });
  }

  _wireIdleProbeSlot(i) {
    this._wireIdleSlot(i, i, { startId: `cp-start-${i}`, isIndividual: true, probeIndex: i });
  }

  // Shared event-wiring for any idle slot (combined, individual, single-probe).
  //   stateKey  — key in this._idleState  (e.g. "combined", 0, "sp-0")
  //   idSuffix  — suffix used in element IDs and data-slot attrs
  //   opts.startId     — id of the start button
  //   opts.isIndividual — if true, calls start_cook with probe_mode:"individual"
  //   opts.probeIndex  — probe index for individual mode
  _wireIdleSlot(stateKey, idSuffix, opts = {}) {
    const getS = () => this._slotState(stateKey);
    const upd = (patch) => {
      this._idleState[stateKey] = { ...getS(), ...patch };
      this._persistIdleState();
    };

    // Every control below may survive a re-render (see _morph), so each is
    // wired once; _refreshForm creates fresh ones, which get wired here too.
    const once = (el) => { if (!el || el.dataset.wired) return false; el.dataset.wired = "1"; return true; };

    // Category pill buttons — use targeted form refresh to avoid scroll jumps
    this.querySelectorAll(`button[data-action="cat"][data-slot="${idSuffix}"]`).forEach((btn) => {
      if (!once(btn)) return;
      btn.addEventListener("click", () => {
        upd({ category: btn.dataset.val, cut: null, doneness: null, temp: this._defaultTemp(stateKey) });
        this._refreshForm(idSuffix, stateKey, opts);
      });
    });

    // Cut dropdown — targeted refresh to show/hide doneness select
    const cutEl = this.querySelector(`#cp-cut-${idSuffix}`);
    if (once(cutEl)) {
      cutEl.addEventListener("change", () => {
        if (!_presets) return;
        const s = getS();
        const catObj = _presets.categories.find((c) => c.id === s.category);
        const cutObj = catObj?.cuts.find((c) => c.id === cutEl.value);
        if (cutObj && cutObj.doneness.length === 1) {
          // Single-doneness cut — auto-select it immediately
          const t = cutObj.doneness[0].temp;
          upd({ cut: cutEl.value, doneness: cutObj.doneness[0].id, temp: t });
          this._syncTargetTemp(stateKey, t);
        } else {
          upd({ cut: cutEl.value, doneness: null });
        }
        this._refreshForm(idSuffix, stateKey, opts);
      });
    }

    // Doneness dropdown
    const targetEl = this.querySelector(`#cp-target-${idSuffix}`);
    const donEl = this.querySelector(`#cp-don-${idSuffix}`);
    const unit = this._tempUnit || "C";
    if (once(donEl)) {
      donEl.addEventListener("change", () => {
        if (!_presets) return;
        const s = getS();
        const catObj = _presets.categories.find((c) => c.id === s.category);
        const cutObj = catObj?.cuts.find((c) => c.id === s.cut);
        const donObj = cutObj?.doneness.find((d) => d.id === donEl.value);
        const temp = donObj?.temp ?? s.temp;  // always °C
        upd({ doneness: donEl.value, temp });
        if (targetEl) targetEl.value = _toDisp(temp, unit);
        this._syncTargetTemp(stateKey, temp);
      });
    }

    // Manual temp input — store in °C internally.
    // Update local state on every keystroke, but only write the linked helper
    // on `change` (blur/Enter) so partial values ("5" while typing "55") aren't
    // pushed — they'd fail an input_number min/max and spam error toasts.
    if (once(targetEl)) {
      targetEl.addEventListener("input", (e) => {
        const dispVal = parseFloat(e.target.value);
        if (!isNaN(dispVal)) upd({ temp: _fromDisp(dispVal, unit) });
      });
      targetEl.addEventListener("change", (e) => {
        const dispVal = parseFloat(e.target.value);
        if (!isNaN(dispVal)) {
          // Clamp to the linked helper's range so the card and the
          // input_number can't diverge, and reflect the clamp in the field.
          const temp = this._clampToLinkedRange(stateKey, _fromDisp(dispVal, unit));
          upd({ temp });
          e.target.value = _toDisp(temp, unit);
          this._syncTargetTemp(stateKey, temp);
        }
      });
    }

    // Start button.  _refreshForm re-runs this wiring after every category /
    // cut change while the button itself survives, so guard against stacking
    // a second click handler (which would send duplicate start_cook calls).
    const startBtn = opts.startId ? this.querySelector(`#${opts.startId}`) : null;
    if (startBtn && !startBtn.dataset.wired) {
      startBtn.dataset.wired = "1";
      startBtn.addEventListener("click", () => {
        const s = getS();
        const cookName = _makeCookName(s.category, s.cut, s.doneness);
        // Save/read the active-cook label under the probe index when one is
        // given (single-probe & individual), so the active view — which reads
        // by probe index — finds it.  Combined has no probeIndex → "combined".
        const presetKey = opts.probeIndex != null ? opts.probeIndex : stateKey;
        this._saveActivePreset(presetKey, cookName);
        this._syncTargetTemp(stateKey, s.temp);
        if (opts.isIndividual) {
          this._callStart({
            target_temp: s.temp,
            probe_mode: "individual",
            probe_index: opts.probeIndex,
            cook_name: cookName,
          });
        } else {
          this._callStart({ target_temp: s.temp, probe_mode: "combined", cook_name: cookName });
        }
      });
    }
  }

  // ── Collecting ────────────────────────────────────────────────────────

  _renderCollecting(attrs) {
    const count = attrs.readings_count || 0;
    const st = collectStatus(count, attrs.collect_progress ?? null, attrs.collect_waiting_rise || false);
    const pct = Math.min(st.pct, 100);
    const msg = st.text;
    const probeMode = attrs.probe_mode || "combined";
    const probeActive = attrs.probe_active || [true];

    this._html = `
      <ha-card>
        <div style="padding:20px;">
          <div style="display:flex;align-items:center;gap:10px;margin-bottom:16px;">
            ${LOGO_SVG}
            <span style="font-size:1.3em;font-weight:500;">Probe-ability</span>
            <span style="margin-left:auto;font-size:0.8em;color:var(--secondary-text-color);
                         text-transform:capitalize;background:var(--divider-color);
                         padding:2px 8px;border-radius:10px;">${t(`mode_${probeMode}`)}</span>
          </div>

          ${this._timerAlerts(attrs)}
          <div style="text-align:center;padding:16px 0;">
            <ha-icon icon="mdi:timer-sand" style="color:var(--secondary-text-color);--mdc-icon-size:40px;"></ha-icon>
            <div style="font-size:1em;color:var(--secondary-text-color);margin:10px 0 4px;">
              ${t("warming_up_target")} <strong>${attrs.target_temp != null ? `${_toDisp(attrs.target_temp, this._tempUnit || "C")}${_unitLabel(this._tempUnit || "C")}` : "—"}</strong>
            </div>
            <div style="font-size:0.85em;color:var(--secondary-text-color);margin-bottom:8px;">${msg}</div>
            <div style="background:var(--divider-color);border-radius:4px;height:6px;overflow:hidden;">
              <div style="background:var(--warning-color);height:100%;width:${pct}%;border-radius:4px;transition:width 0.5s;"></div>
            </div>
          </div>

          ${this._signalBanners(attrs, this._signal, probeActive.map((on, i) => (on ? i : -1)))}

          ${this._renderTempsRow(attrs)}
          ${this._timersSection(attrs)}

          <button id="cp-stop"
            style="width:100%;padding:10px;background:none;color:var(--error-color);
                   border:1px solid var(--error-color);border-radius:8px;
                   font-size:0.9em;cursor:pointer;margin-top:16px;">
            ${t("cancel_cook")}
          </button>
        </div>
      </ha-card>`;

    this._addStopConfirm(this.querySelector("#cp-stop"), () => this._callStop(), t("yes_cancel"));
  }

  // ── Active ────────────────────────────────────────────────────────────

  _renderActive(state, attrs) {
    const probeMode = attrs.probe_mode || "combined";

    if (probeMode === "individual") {
      this._renderActiveIndividual(state, attrs);
    } else {
      this._renderActiveCombined(state, attrs);
    }
  }

  _renderActiveCombined(state, attrs) {
    const _tr = parseFloat(state.state);
    // Guard: sensor returns "unknown" when the predictor has no estimate yet
    // (rate ≈ 0, no cached value).  Treat that as null so we show "—" rather
    // than clamping to 0 and displaying a full ring with "0m remaining".
    // Which active probes still count (a finished one is done with), and
    // whether every one of them has gone quiet — then no estimate is current.
    const signal = this._signal;
    const running = (attrs.probe_active || [true])
      .map((on, i) => (on && !(i > 0 && attrs[`probe_${i + 1}_phase`] === "done") ? i : -1))
      .filter((i) => i >= 0);
    const allLost = running.length > 0 && running.every((i) => signal.lost.has(i));
    const timeRemaining = allLost || isNaN(_tr) || _tr < 0 ? null : _tr;
    // The cook is done when its last probe is, so the temperature ring shows the
    // coolest probe that still counts.  A probe without signal keeps its last
    // reading and would hold the ring down; it is skipped unless all are lost.
    const coolest = running
      .filter((i) => allLost || !signal.lost.has(i))
      .map((i) => ({ i, temp: attrs[i === 0 ? "current_temp" : `current_temp_${i + 1}`] }))
      .filter((p) => p.temp != null)
      .reduce((min, p) => (min && min.temp <= p.temp ? min : p), null);
    const phase = attrs.phase || "heating";
    const confidence = attrs.confidence || "low";
    const phaseColor = { heating: "var(--warning-color)", stall: "var(--error-color)", finishing: "var(--success-color)", unreachable: "var(--error-color)" }[phase] || "var(--primary-color)";
    const phaseIcon = { heating: "mdi:fire", stall: "mdi:pause-circle-outline", finishing: "mdi:flag-checkered", unreachable: "mdi:fire-alert" }[phase] || "mdi:fire";
    const confDots = { low: "●○○", medium: "●●○", high: "●●●" }[confidence] || "";
    const modelBadge = attrs.prediction_model === "ml"
      ? `<span style="font-size:0.7em;background:rgba(76,175,80,0.15);color:#4caf50;border-radius:3px;padding:1px 4px;margin-left:5px;vertical-align:middle;">ML</span>`
      : attrs.prediction_model === "physics"
      ? `<span style="font-size:0.7em;color:var(--secondary-text-color);opacity:0.5;margin-left:5px;vertical-align:middle;">PHY</span>`
      : "";

    // ETA: now + time remaining (the estimated_completion sensor carries the same value)
    const etaDisplay = timeRemaining != null ? etaFromMinutes(timeRemaining) : "";

    // SVG ring values
    const timerMode = this._timerMode;
    let progress = 0;
    let centerPrimary = "—";
    let centerSecondary = "";
    let ringProbe = "";   // whose temperature the ring shows, with several probes

    const _unit = this._tempUnit || "C";
    if (timerMode === "tempup") {
      const cur = coolest ? coolest.temp : null;
      if (coolest && (attrs.probe_active || []).filter(Boolean).length > 1) {
        ringProbe = this._probeName(coolest.i);
      }
      const tgt = attrs.target_temp;
      progress = (cur != null && tgt > 0) ? Math.min(cur / tgt, 1) : 0;
      centerPrimary = cur != null ? `${_toDisp(cur, _unit)}${_unitLabel(_unit)}` : "—";
      centerSecondary = tgt ? t("of_temp", { temp: `${_toDisp(tgt, _unit)}${_unitLabel(_unit)}` }) : "";
    } else {
      // countdown: ring fills as time elapses
      if (timeRemaining != null) {
        const elapsed = (attrs.readings_count || 0) * 0.5; // each reading ≈ 30 s
        const total = timeRemaining + elapsed;
        progress = total > 0 ? Math.max(0, Math.min(elapsed / total, 1)) : 0;
        centerPrimary = formatTime(timeRemaining);
        centerSecondary = t("remaining");
      } else {
        // No estimate available yet (rate too low / no cached value)
        progress = 0;
        centerPrimary = "—";
        centerSecondary = t("estimating");
      }
    }
    if (allLost) {
      progress = 0;
      centerSecondary = t("no_signal");
    }

    // Pull-from-heat: alert when the COLDEST probe ≥ pull point AND close to
    // done (≤ 10 min remaining on the combined/slowest-probe timer).
    //
    // In combined mode attrs.current_temp is always probe 1 (the primary),
    // but the time remaining is driven by the slowest probe.  Using only
    // probe 1's temp causes false alerts when probe 1 is almost done but
    // the other probes are still 10°C away.  We take the minimum across all
    // active probes so the warning only fires when every probe is near done.
    const pullTemp = attrs.pull_temp ?? null;
    const probeTemps = Array.from({ length: MAX_PROBES }, (_, i) =>
      attrs[i === 0 ? "current_temp" : `current_temp_${i + 1}`]
    ).filter(v => v != null);
    const minProbeTemp = probeTemps.length ? Math.min(...probeTemps) : null;
    const shouldPull = !allLost && pullTemp != null && minProbeTemp != null
      && minProbeTemp >= pullTemp && phase !== "done"
      && (timeRemaining == null || timeRemaining <= 10);

    // Ring colour shifts to warning orange when it's time to pull
    const ringColor = allLost ? "var(--error-color)"
      : shouldPull ? "var(--warning-color)" : phaseColor;

    const offset = (CIRC * (1 - progress)).toFixed(2);
    const timerIcon = timerMode === "countdown" ? "⏱" : "🌡";
    const nextMode = timerMode === "countdown" ? "tempup" : "countdown";
    const nextLabel = timerMode === "countdown" ? t("switch_to_temp") : t("switch_to_countdown");
    const combinedPresetName = this._getActivePresetName("combined");

    // Ring (the default) or the history graph.
    const ringHtml = `
          <div id="cp-ring-container"
            title="${nextLabel}"
            style="position:relative;display:flex;flex-direction:column;align-items:center;
                   padding:4px 0 8px;cursor:pointer;user-select:none;">
            <svg viewBox="0 0 120 120" width="160" height="160">
              <!-- Background ring -->
              <circle cx="60" cy="60" r="50" fill="none"
                stroke="var(--divider-color)" stroke-width="10"
                transform="rotate(-90 60 60)" />
              <!-- Progress ring -->
              <circle cx="60" cy="60" r="50" fill="none"
                stroke="${ringColor}" stroke-width="10" stroke-linecap="round"
                stroke-dasharray="${CIRC}" stroke-dashoffset="${offset}"
                transform="rotate(-90 60 60)"
                style="transition:stroke-dashoffset 1s ease;" />
              <!-- Center text -->
              <text x="60" y="52" text-anchor="middle" dominant-baseline="middle"
                style="font-size:20px;font-weight:700;fill:var(--primary-text-color);">
                ${centerPrimary}
              </text>
              <text x="60" y="70" text-anchor="middle"
                style="font-size:10px;fill:var(--secondary-text-color);">
                ${centerSecondary}
              </text>
              <!-- Tap hint -->
              <text x="60" y="86" text-anchor="middle"
                style="font-size:8px;fill:var(--secondary-text-color);opacity:0.5;">
                ${timerMode === "countdown" ? t("tap_for_temp") : t("tap_for_time")}
              </text>
            </svg>
            ${ringProbe ? `<div style="font-size:0.95em;font-weight:500;margin-top:2px;max-width:100%;overflow:hidden;white-space:nowrap;text-overflow:ellipsis;">${ringProbe}</div>` : ""}
            ${etaDisplay ? `<div style="font-size:0.95em;color:var(--secondary-text-color);margin-top:2px;">${t("done_at", { eta: etaDisplay })}</div>` : ""}
          </div>`;
    // Combined mode's countdown is the slowest probe's, so the graph follows that probe.
    const visual = this._viewFor("combined") === "graph"
      ? this._graphBlock(this._entityProbeIndex(attrs), {
          toggleId: "cp-view-toggle", color: ringColor, timeRemaining, combined: true, lost: allLost,
          pullC: (idx) => (idx > 0 ? attrs[`probe_${idx + 1}_pull_temp`] ?? null : pullTemp),
          caption: (attrs.probe_active || []).filter(Boolean).length > 1,
        })
      : `<div style="position:relative;">${this._viewToggle("cp-view-toggle", true, "combined")}${ringHtml}</div>`;

    this._html = `
      <ha-card>
        <div style="padding:20px;">

          <!-- Header: icon+title on left, target+confidence on right (mirrors individual tiles) -->
          <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:12px;">
            <div style="display:flex;align-items:center;gap:10px;">
              <ha-icon icon="${allLost ? "mdi:thermometer-off" : shouldPull ? "mdi:fire-off" : phaseIcon}"
                style="color:${ringColor};--mdc-icon-size:26px;"></ha-icon>
              <div>
                <div style="font-size:1.1em;font-weight:500;">Probe-ability</div>
                ${shouldPull
                  ? `<div style="font-size:0.78em;color:var(--warning-color);font-weight:600;">
                       ${t("remove_from_heat")}
                     </div>`
                  : combinedPresetName
                    ? `<div style="font-size:0.78em;color:var(--secondary-text-color);">
                         ${_esc(combinedPresetName)}
                       </div>`
                    : ""}
              </div>
            </div>
            <div style="text-align:right;font-size:0.8em;color:var(--secondary-text-color);line-height:1.6;">
              <div>${attrs.target_temp != null ? `${_toDisp(attrs.target_temp, _unit)}${_unitLabel(_unit)}` : "?"}</div>
              ${!allLost && !shouldPull && confDots
                ? `<div style="letter-spacing:2px;">${confDots}${modelBadge}</div>`
                : ""}
            </div>
          </div>

          ${this._timerAlerts(attrs)}
          ${this._signalBanners(attrs, signal, running)}

          <!-- Ring (tap to toggle mode) or history graph -->
          ${visual}

          <!-- Remove from heat banner -->
          ${shouldPull ? `
            <div style="display:flex;align-items:center;gap:12px;padding:12px 16px;margin-top:4px;
                        background:rgba(255,152,0,0.15);
                        border:2px solid var(--warning-color);border-radius:10px;">
              <ha-icon icon="mdi:fire-off"
                style="color:var(--warning-color);--mdc-icon-size:36px;flex-shrink:0;"></ha-icon>
              <div>
                <div style="font-size:1em;font-weight:700;color:var(--warning-color);">
                  ${t("remove_from_heat_now")}
                </div>
                <div style="font-size:0.8em;color:var(--secondary-text-color);margin-top:3px;">
                  ${t("carryover_full", { temp: `${_toDisp(attrs.target_temp, _unit)}${_unitLabel(_unit)}` })}
                  ${t("pull_temp", { temp: `${_toDisp(pullTemp, _unit)}${_unitLabel(_unit)}` })}
                </div>
              </div>
            </div>` : ""}

          <!-- Temperatures row -->
          ${this._renderTempsRow(attrs)}

          <!-- Stall banner — only shown when not already displaying pull warning -->
          ${phase === "stall" && !shouldPull && !allLost ? `
            <div style="display:flex;align-items:center;gap:10px;padding:10px 14px;margin-top:12px;
                        background:rgba(var(--rgb-error-color,244,67,54),0.12);
                        border:1px solid var(--error-color);border-radius:10px;">
              <ha-icon icon="mdi:pause-circle" style="color:var(--error-color);--mdc-icon-size:28px;flex-shrink:0;"></ha-icon>
              <div>
                <div style="font-size:0.9em;font-weight:600;color:var(--error-color);">${t("stall_detected")}</div>
                <div style="font-size:0.78em;color:var(--secondary-text-color);margin-top:2px;">
                  ${t("stall_detail")}
                </div>
              </div>
            </div>` : ""}

          <!-- Unreachable banner — ambient has fallen below the target -->
          ${phase === "unreachable" && !allLost ? `
            <div style="display:flex;align-items:center;gap:10px;padding:10px 14px;margin-top:12px;
                        background:rgba(var(--rgb-error-color,244,67,54),0.12);
                        border:1px solid var(--error-color);border-radius:10px;">
              <ha-icon icon="mdi:fire-alert" style="color:var(--error-color);--mdc-icon-size:28px;flex-shrink:0;"></ha-icon>
              <div>
                <div style="font-size:0.9em;font-weight:600;color:var(--error-color);">${t("unreachable_detected")}</div>
                <div style="font-size:0.78em;color:var(--secondary-text-color);margin-top:2px;">
                  ${t("unreachable_detail")}
                </div>
              </div>
            </div>` : ""}

          <!-- Rate -->
          ${attrs.rate_c_per_minute != null && !allLost
            ? `<div style="text-align:center;font-size:0.82em;color:var(--secondary-text-color);margin-top:8px;">
                ${t("rate", { rate: _unit === "F" ? (attrs.rate_c_per_minute * 9/5).toFixed(2) : attrs.rate_c_per_minute.toFixed(2), unit: _unitLabel(_unit) })}
                ${phase === "stall" ? `<span style="color:var(--error-color);"> ${t("stalled")}</span>` : ""}
               </div>`
            : ""}

          ${this._timersSection(attrs)}

          <button id="cp-stop"
            style="width:100%;padding:10px;background:none;color:var(--error-color);
                   border:1px solid var(--error-color);border-radius:8px;
                   font-size:0.9em;cursor:pointer;margin-top:16px;">
            ${t("stop_cook")}
          </button>
        </div>
      </ha-card>`;

    const ring = this.querySelector("#cp-ring-container");
    if (ring) {
      ring.dataset.next = nextMode;   // re-set every render; read when clicked
      if (!ring.dataset.wired) {
        ring.dataset.wired = "1";
        ring.addEventListener("click", () => {
          localStorage.setItem("probe_ability_timer_mode", ring.dataset.next);
          this._render();
        });
      }
    }
    this._wireViewToggles();
    this._addStopConfirm(this.querySelector("#cp-stop"), () => this._callStop(), t("yes_cancel"));
  }

  _renderActiveIndividual(state, attrs) {
    const probeCount = attrs.probe_count || this._cachedProbeCount || 1;
    const probeActiveList = attrs.probe_active || Array(probeCount).fill(false);
    const entityProbeIndex = this._entityProbeIndex(attrs);

    // Which probe indices have a working sensor right now (non-zero reading).
    // Used to suppress idle setup slots for probes that aren't plugged in.
    const availableSet = new Set(this._availableProbeIndices(probeCount, entityProbeIndex));

    // Gather per-probe data — probes 2–4 use dedicated attrs written by sensor.py
    const probeData = [];
    for (let i = 0; i < probeCount; i++) {
      const n = i + 1;
      if (i === 0) {
        probeData.push({
          active: probeActiveList[0],
          currentTemp: attrs.current_temp,
          targetTemp: attrs.target_temp,
          phase: attrs.phase || "collecting",
          confidence: attrs.confidence || "low",
          predictionModel: attrs.prediction_model || "",
          timeRemaining: parseFloat(state.state) || null,
          readingsCount: attrs.readings_count || 0,
          collectProgress: attrs.collect_progress ?? null,
          collectWaitingRise: attrs.collect_waiting_rise || false,
          pullTemp: attrs.pull_temp ?? null,
          ratePerMinute: attrs.rate_c_per_minute ?? null,
        });
      } else {
        probeData.push({
          active: attrs[`probe_${n}_active`] || false,
          currentTemp: attrs[`current_temp_${n}`],
          targetTemp: attrs[`target_temp_${n}`],
          phase: attrs[`probe_${n}_phase`] || "collecting",
          confidence: attrs[`probe_${n}_confidence`] || "low",
          predictionModel: attrs[`probe_${n}_prediction_model`] || "",
          timeRemaining: attrs[`probe_${n}_time_remaining`] || null,
          readingsCount: attrs[`probe_${n}_readings_count`] || 0,
          collectProgress: attrs[`probe_${n}_collect_progress`] ?? null,
          collectWaitingRise: attrs[`probe_${n}_collect_waiting_rise`] || false,
          pullTemp: attrs[`probe_${n}_pull_temp`] ?? null,
          ratePerMinute: attrs[`probe_${n}_rate_c_per_minute`] ?? null,
        });
      }
    }

    // A probe without a signal has no current estimate: drop the countdown,
    // ETA and rate, which would otherwise keep sliding along with the clock.
    probeData.forEach((pd, i) => {
      pd.lost = pd.active && pd.phase !== "done" && this._signal.lost.has(i);
      pd.lastReadingTs = attrs.probe_last_reading_ts?.[i] || null;
      if (pd.lost) {
        pd.timeRemaining = null;
        pd.ratePerMinute = null;
      }
    });

    const ambientTemp = this._signal.ambient ? null : attrs.ambient_temp;

    // Tiles that will render: active probes plus idle ones with a live sensor.
    const shown = probeData.filter((pd, i) => pd.active || availableSet.has(i)).length;
    let open = 0;

    let probeSlots = "";
    for (let i = 0; i < probeCount; i++) {
      const pd = probeData[i];

      // Skip inactive slots whose sensor reads 0 / unavailable
      if (!pd.active && !availableSet.has(i)) continue;

      const phaseColor = pd.lost ? "var(--error-color)" : {
        heating: "var(--warning-color)",
        stall: "var(--error-color)",
        finishing: "var(--success-color)",
        done: "var(--success-color)",
        unreachable: "var(--error-color)",
      }[pd.phase] || "var(--primary-color)";
      const phaseIcon = pd.lost ? "mdi:thermometer-off" : {
        heating: "mdi:fire",
        stall: "mdi:pause-circle-outline",
        finishing: "mdi:flag-checkered",
        done: "mdi:check-circle",
        unreachable: "mdi:fire-alert",
      }[pd.phase] || "mdi:thermometer";

      // Pull-from-heat alert — only meaningful once a prediction is running.
      const shouldPull = pd.active && !pd.lost
        && pd.phase !== "collecting" && pd.phase !== "done"
        && pd.pullTemp != null
        && pd.currentTemp != null
        && pd.currentTemp >= pd.pullTemp
        && (pd.timeRemaining == null || pd.timeRemaining <= 10);
      const expanded = this._isExpanded(i, shown);
      if (expanded) open++;

      let contentBlock = "";
      let actionBlock = "";

      if (!pd.active) {
        // ── Inactive: show setup form ──────────────────────────────────
        const idleState = this._slotState(i);
        contentBlock = `
          <div style="padding:8px 0 0;">
            <div id="cp-form-idle-${i}">
              ${_presetSelector(`idle-${i}`, idleState, this._tempUnit || "C")}
              <div style="margin-top:4px;">
                <label style="display:block;font-size:0.8em;color:var(--secondary-text-color);margin-bottom:4px;">${t("target_label", { unit: _unitLabel(this._tempUnit || "C") })}</label>
                ${tempInput(`cp-target-idle-${i}`, _toDisp(idleState.temp, this._tempUnit || "C"), this._tempUnit || "C")}
              </div>
            </div>
          </div>`;
        actionBlock = `
          <button class="cp-start-idle-probe" data-index="${i}" data-action="start"
            style="width:100%;padding:8px;margin-top:8px;background:var(--primary-color);
                   color:var(--text-primary-color);border:none;border-radius:6px;
                   font-size:0.85em;font-weight:500;cursor:pointer;">
            ${t("start_probe", { name: this._probeName(i) })}
          </button>`;

      } else if (pd.phase === "collecting") {
        // ── Collecting: one bar towards the first prediction ───────────
        const st = collectStatus(pd.readingsCount, pd.collectProgress, pd.collectWaitingRise);

        contentBlock = `
          <div style="padding:10px 0 4px;">
            <div style="display:flex;align-items:center;gap:8px;margin-bottom:8px;">
              <ha-icon icon="mdi:timer-sand" style="color:var(--warning-color);--mdc-icon-size:22px;flex-shrink:0;"></ha-icon>
              <span style="font-size:0.85em;color:var(--secondary-text-color);">
                ${t("warming_up_target")} <strong>${pd.targetTemp != null ? `${_toDisp(pd.targetTemp, this._tempUnit || "C")}${_unitLabel(this._tempUnit || "C")}` : "—"}</strong>
              </span>
            </div>

            <div style="font-size:0.78em;color:var(--secondary-text-color);margin-bottom:4px;">
              ${st.text}
            </div>
            <div style="background:var(--divider-color);border-radius:4px;height:6px;overflow:hidden;">
              <div style="background:var(--warning-color);height:100%;width:${st.pct}%;
                          border-radius:4px;transition:width 0.5s;"></div>
            </div>

            <div style="display:flex;flex-wrap:wrap;justify-content:space-between;gap:0 8px;margin-top:8px;
                        font-size:0.8em;color:var(--secondary-text-color);">
              ${pd.currentTemp != null
                ? `<span style="white-space:nowrap;">${t("internal")}: <strong>${_toDisp(pd.currentTemp, this._tempUnit || "C")}${_unitLabel(this._tempUnit || "C")}</strong></span>`
                : "<span></span>"}
              ${ambientTemp != null
                ? `<span style="white-space:nowrap;">${t("ambient")}: <strong>${_toDisp(ambientTemp, this._tempUnit || "C")}${_unitLabel(this._tempUnit || "C")}</strong></span>`
                : ""}
            </div>
          </div>`;
        actionBlock = `
          <button class="cp-stop-probe" data-index="${i}" data-action="stop"
            style="width:100%;padding:8px;background:none;color:var(--error-color);
                   border:1px solid var(--error-color);border-radius:6px;
                   font-size:0.8em;cursor:pointer;margin-top:6px;">
            ${t("cancel_probe", { name: this._probeName(i) })}
          </button>`;

      } else if (pd.phase === "done") {
        // ── Done ──────────────────────────────────────────────────────
        contentBlock = `
          <div style="text-align:center;padding:12px 0 4px;">
            <ha-icon icon="mdi:check-circle"
              style="color:var(--success-color);--mdc-icon-size:40px;"></ha-icon>
            <div style="font-size:0.9em;font-weight:600;color:var(--success-color);margin-top:4px;">
              ${t("target_reached")}
            </div>
            ${pd.currentTemp != null
              ? `<div style="font-size:0.8em;color:var(--secondary-text-color);">${_toDisp(pd.currentTemp, this._tempUnit || "C")}${_unitLabel(this._tempUnit || "C")}</div>`
              : ""}
          </div>`;
        actionBlock = `
          <button class="cp-stop-probe" data-index="${i}" data-action="stop"
            style="width:100%;padding:8px;background:var(--primary-color);
                   color:var(--text-primary-color);border:none;border-radius:6px;
                   font-size:0.8em;font-weight:500;cursor:pointer;margin-top:4px;">
            ${t("new_cook_probe", { name: this._probeName(i) })}
          </button>`;

      } else {
        // ── Active: ring + info rows ───────────────────────────────────
        // Countdown ring — always shows time remaining in individual mode
        let progress = 0;
        let centerPrimary = "—";
        let centerSecondary = pd.lost ? t("no_signal") : t("estimating");
        if (pd.timeRemaining) {
          const elapsed = pd.readingsCount * 0.5;
          const total = pd.timeRemaining + elapsed;
          progress = total > 0 ? Math.min(elapsed / total, 1) : 0;
          centerPrimary = formatTime(pd.timeRemaining);
          centerSecondary = t("remaining");
        }

        const offset = (CIRC * (1 - progress)).toFixed(2);
        const ringColor = shouldPull ? "var(--warning-color)" : phaseColor;

        // Temp progress bar (current → target)
        const tempPct = (pd.currentTemp != null && pd.targetTemp > 0)
          ? Math.min((pd.currentTemp / pd.targetTemp) * 100, 100).toFixed(1)
          : null;

        const eta = etaFromMinutes(pd.timeRemaining);

        const ringHtml = `
          <svg viewBox="0 0 120 120" width="100" height="100"
               style="display:block;margin:6px auto 0;">
            <circle cx="60" cy="60" r="50" fill="none"
              stroke="var(--divider-color)" stroke-width="10"
              transform="rotate(-90 60 60)" />
            <circle cx="60" cy="60" r="50" fill="none"
              stroke="${ringColor}" stroke-width="10" stroke-linecap="round"
              stroke-dasharray="${CIRC}" stroke-dashoffset="${offset}"
              transform="rotate(-90 60 60)"
              style="transition:stroke-dashoffset 1s ease;" />
            <text x="60" y="52" text-anchor="middle" dominant-baseline="middle"
              style="font-size:18px;font-weight:700;fill:var(--primary-text-color);">
              ${centerPrimary}
            </text>
            <text x="60" y="70" text-anchor="middle"
              style="font-size:9px;fill:var(--secondary-text-color);">
              ${centerSecondary}
            </text>
          </svg>`;
        const graphView = this._viewFor(i) === "graph";
        const visual = graphView
          ? this._graphBlock(i, {
              toggleId: `cp-view-toggle-${i}`, color: ringColor, pullC: pd.pullTemp,
              timeRemaining: pd.timeRemaining, compact: true, showEta: false, lost: pd.lost,
            })
          : `<div style="position:relative;">${this._viewToggle(`cp-view-toggle-${i}`, true, i)}${ringHtml}</div>`;

        contentBlock = `
          ${visual}

          ${tempPct != null && !graphView ? `
            <div style="margin-top:10px;">
              <div style="display:flex;justify-content:space-between;
                          font-size:0.8em;color:var(--secondary-text-color);margin-bottom:3px;">
                <span><strong style="color:var(--primary-text-color);">${_toDisp(pd.currentTemp, this._tempUnit || "C")}${_unitLabel(this._tempUnit || "C")}</strong></span>
                <span>${_toDisp(pd.targetTemp, this._tempUnit || "C")}${_unitLabel(this._tempUnit || "C")}</span>
              </div>
              <div style="background:var(--divider-color);border-radius:4px;height:5px;overflow:hidden;">
                <div style="background:${ringColor};height:100%;width:${tempPct}%;
                            border-radius:4px;transition:width 1s ease;"></div>
              </div>
            </div>` : ""}

          <div style="display:flex;flex-wrap:wrap;justify-content:space-between;gap:0 8px;margin-top:8px;
                      font-size:0.78em;color:var(--secondary-text-color);">
            <span style="white-space:nowrap;">${pd.ratePerMinute != null
              ? t("rate", { rate: (this._tempUnit === "F" ? pd.ratePerMinute * 9/5 : pd.ratePerMinute).toFixed(2), unit: _unitLabel(this._tempUnit || "C") })
              : ""}</span>
            <span style="white-space:nowrap;">${eta ? t("eta", { eta }) : ""}</span>
          </div>
          ${ambientTemp != null ? `
            <div style="font-size:0.78em;color:var(--secondary-text-color);margin-top:2px;">
              ${t("ambient")}: ${_toDisp(ambientTemp, this._tempUnit || "C")}${_unitLabel(this._tempUnit || "C")}
            </div>` : ""}

          ${shouldPull ? `
            <div style="display:flex;align-items:center;gap:8px;padding:8px 10px;margin-top:8px;
                        background:rgba(255,152,0,0.15);
                        border:2px solid var(--warning-color);border-radius:10px;">
              <ha-icon icon="mdi:fire-off"
                style="color:var(--warning-color);--mdc-icon-size:22px;flex-shrink:0;"></ha-icon>
              <div>
                <div style="font-size:0.85em;font-weight:700;color:var(--warning-color);">
                  ${t("remove_from_heat_now")}
                </div>
                <div style="font-size:0.73em;color:var(--secondary-text-color);margin-top:1px;">
                  ${t("carryover_short", { temp: `${_toDisp(pd.targetTemp, this._tempUnit || "C")}${_unitLabel(this._tempUnit || "C")}` })} ${t("pull_temp_short", { temp: `${_toDisp(pd.pullTemp, this._tempUnit || "C")}${_unitLabel(this._tempUnit || "C")}` })}
                </div>
              </div>
            </div>` : ""}
          ${pd.phase === "stall" && !shouldPull && !pd.lost ? `
            <div style="display:flex;align-items:center;gap:6px;padding:5px 8px;margin-top:6px;
                        background:rgba(var(--rgb-error-color,244,67,54),0.1);
                        border:1px solid var(--error-color);border-radius:8px;font-size:0.76em;">
              <ha-icon icon="mdi:pause-circle"
                style="color:var(--error-color);--mdc-icon-size:16px;flex-shrink:0;"></ha-icon>
              <span style="color:var(--error-color);">${t("stall_short")}</span>
            </div>` : ""}
          ${pd.phase === "unreachable" && !pd.lost ? `
            <div style="display:flex;align-items:center;gap:6px;padding:5px 8px;margin-top:6px;
                        background:rgba(var(--rgb-error-color,244,67,54),0.1);
                        border:1px solid var(--error-color);border-radius:8px;font-size:0.76em;">
              <ha-icon icon="mdi:fire-alert"
                style="color:var(--error-color);--mdc-icon-size:16px;flex-shrink:0;"></ha-icon>
              <span style="color:var(--error-color);">${t("unreachable_short")}</span>
            </div>` : ""}`;

        actionBlock = `
          <button class="cp-stop-probe" data-index="${i}" data-action="stop"
            style="width:100%;padding:8px;background:none;color:var(--error-color);
                   border:1px solid var(--error-color);border-radius:6px;
                   font-size:0.8em;cursor:pointer;margin-top:8px;">
            ${t("stop_probe", { name: this._probeName(i) })}
          </button>`;
      }

      const confDots = { low: "●○○", medium: "●●○", high: "●●●" }[pd.confidence] || "";
      const indivModelBadge = pd.predictionModel === "ml"
        ? `<span style="font-size:0.7em;background:rgba(76,175,80,0.15);color:#4caf50;border-radius:3px;padding:1px 4px;margin-left:5px;vertical-align:middle;">ML</span>`
        : pd.predictionModel === "physics"
        ? `<span style="font-size:0.7em;color:var(--secondary-text-color);opacity:0.5;margin-left:5px;vertical-align:middle;">PHY</span>`
        : "";
      const showPhaseDetail = pd.active && !pd.lost && pd.phase !== "collecting" && pd.phase !== "done";
      const probePresetName = pd.active ? this._getActivePresetName(i) : null;

      // Header right side while the tile is open — unchanged from the
      // always-open layout: preset name, target, confidence, model badge.
      const rightHtml = `
            <div style="font-size:0.75em;color:var(--secondary-text-color);text-align:right;line-height:1.6;">
              ${pd.active
                ? `${probePresetName
                     ? `<div style="font-weight:500;color:var(--primary-text-color);">${_esc(probePresetName)}</div>`
                     : ""}
                   <div>${pd.targetTemp != null ? `${_toDisp(pd.targetTemp, this._tempUnit || "C")}${_unitLabel(this._tempUnit || "C")}` : "?"}${showPhaseDetail && confDots
                     ? `<span style="margin-left:6px;letter-spacing:2px;">${confDots}</span>${indivModelBadge}`
                     : ""}</div>`
                : `<div>${t("not_started")}</div>`}
            </div>`;

      // Collapsed rows show an icon for every running state; open tiles keep
      // the icon only for the prediction phases, as before.
      const collapsedIcon = !pd.active ? ""
        : pd.lost ? phaseIcon
        : shouldPull ? "mdi:fire-off"
        : pd.phase === "collecting" ? "mdi:timer-sand"
        : phaseIcon;

      probeSlots += this._probeTile(i, {
        expanded,
        titleColor: shouldPull && !expanded ? "var(--warning-color)"
          : pd.active ? phaseColor : "var(--secondary-text-color)",
        icon: expanded ? (showPhaseDetail || pd.lost ? phaseIcon : "") : collapsedIcon,
        subtitle: pd.active ? (probePresetName || "") : this._idleCookName(i),
        rightHtml,
        summary: this._probeSummary(i, pd, shouldPull, phaseColor),
        alert: shouldPull && !expanded,   // open tiles already show the banner
        detail: (pd.lost ? this._signalBanners(attrs, this._signal, [i]) : "") + contentBlock + actionBlock,
      });
    }
    this._lastTileCount = shown;
    this._lastOpenCount = open;

    this._html = `
      <ha-card>
        <div style="padding:20px;">
          <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:16px;">
            <div style="display:flex;align-items:center;gap:10px;">
              ${LOGO_SVG}
              <span style="font-size:1.2em;font-weight:500;">Probe-ability</span>
            </div>
            <span style="font-size:0.75em;color:var(--secondary-text-color);
                         background:var(--divider-color);padding:2px 8px;
                         border-radius:10px;">${t("individual_badge")}</span>
          </div>
          ${this._timerAlerts(attrs)}
          ${this._tilesContainer(probeSlots, shown)}
          ${this._timersSection(attrs)}
        </div>
      </ha-card>`;

    this._wireViewToggles();

    // Stop / cancel buttons — each gets its own confirmation prompt
    this.querySelectorAll(".cp-stop-probe").forEach((btn) => {
      const idx = parseInt(btn.dataset.index, 10);
      const pd = probeData[idx];
      const label = pd.phase === "collecting" ? t("yes_cancel")
                  : pd.phase === "done"       ? t("yes_new_cook")
                  :                             t("yes_stop");
      this._addStopConfirm(btn, () => this._callStop(idx), label);
    });

    // Start buttons for idle probe slots inside the active-individual view
    this.querySelectorAll(".cp-start-idle-probe").forEach((btn) => {
      const i = parseInt(btn.dataset.index, 10);
      this._wireIdleSlot(i, `idle-${i}`, {
        startId: null,   // start button wired separately via class selector below
        isIndividual: true,
        probeIndex: i,
      });
      if (btn.dataset.wired) return;
      btn.dataset.wired = "1";
      btn.addEventListener("click", () => {
        const s = this._slotState(i);
        const cookName = _makeCookName(s.category, s.cut, s.doneness);
        this._saveActivePreset(i, cookName);
        this._syncTargetTemp(i, s.temp);
        this._callStart({ target_temp: s.temp, probe_mode: "individual", probe_index: i, cook_name: cookName });
      });
    });

    this._wireTileToggles(shown);
  }

  // ── Done ──────────────────────────────────────────────────────────────

  _renderDone(attrs) {
    this._html = `
      <ha-card>
        <div style="padding:20px;">
          ${this._timerAlerts(attrs)}
          <div style="text-align:center;padding:24px 0;">
            <ha-icon icon="mdi:check-circle"
              style="color:var(--success-color);--mdc-icon-size:64px;margin-bottom:12px;"></ha-icon>
            <div style="font-size:1.4em;font-weight:600;margin-bottom:4px;">${t("cook_complete")}</div>
            ${attrs.message && attrs.message.startsWith("Rested")
              ? `<div style="font-size:1em;color:${attrs.message.includes("below target") ? "var(--warning-color)" : "var(--success-color)"};">${_esc(attrs.message)}</div>`
              : `<div style="font-size:1em;color:var(--success-color);">${t("target_temp_reached")}</div>`}
          </div>
          ${this._renderTempsRow(attrs)}
          ${this._timersSection(attrs)}
          <button id="cp-stop"
            style="width:100%;padding:12px;background:var(--primary-color);
                   color:var(--text-primary-color);border:none;border-radius:8px;
                   font-size:1em;font-weight:500;cursor:pointer;margin-top:16px;">
            ${t("new_cook")}
          </button>
        </div>
      </ha-card>`;

    this._addStopConfirm(this.querySelector("#cp-stop"), () => this._callStop(), t("yes_cancel"));
  }

  // ── Temperature display ───────────────────────────────────────────────

  _renderTempsRow(attrs) {
    const temps = [];

    if (attrs.current_temp != null) {
      temps.push({ label: attrs.probe_count > 1 ? this._probeName(0) : t("internal"), value: attrs.current_temp });
    }
    for (let n = 2; n <= MAX_PROBES; n++) {
      if (attrs[`current_temp_${n}`] != null) {
        temps.push({ label: this._probeName(n - 1), value: attrs[`current_temp_${n}`] });
      }
    }
    if (attrs.ambient_temp != null) {
      temps.push({ label: t("ambient"), value: attrs.ambient_temp });
    }

    if (temps.length === 0) return "";

    const _unit = this._tempUnit || "C";
    const cells = temps.map(
      (t) => `
        <div style="text-align:center;">
          <div style="font-size:0.75em;color:var(--secondary-text-color);">${t.label}</div>
          <div style="font-size:1.3em;font-weight:600;">${_toDisp(t.value, _unit)}${_unitLabel(_unit)}</div>
        </div>`
    ).join("");

    return `<div style="display:flex;flex-wrap:wrap;justify-content:center;gap:8px 24px;padding:10px 0;">${cells}</div>`;
  }

  // ── Stop confirmation ─────────────────────────────────────────────────

  // Replaces `btn` with an inline "Are you sure?" prompt.
  // Confirming calls stopFn(); denying restores the original button.
  // If HA pushes a state update while the prompt is open it will be wiped
  // by the re-render — the user simply clicks Stop again.
  _addStopConfirm(btn, stopFn, confirmLabel) {
    // The label follows the phase (cancel while collecting, stop later), so
    // it is stored on the button each render and read when clicked.
    btn.dataset.confirmLabel = confirmLabel == null ? t("yes_stop") : confirmLabel;
    if (btn.dataset.wired) return;
    btn.dataset.wired = "1";
    btn.addEventListener("click", () => {
      const label = btn.dataset.confirmLabel;
      this._confirmPending = true;   // block hass() re-renders while prompt is open
      const wrapper = document.createElement("div");
      wrapper.style.cssText = "margin-top:4px;";
      wrapper.innerHTML = `
        <div style="font-size:0.82em;color:var(--error-color);text-align:center;margin-bottom:6px;font-weight:500;">
          ${t("are_you_sure")}
        </div>
        <div style="display:flex;gap:6px;">
          <button class="cp-confirm-yes"
            style="flex:1;padding:8px;background:var(--error-color);color:white;
                   border:none;border-radius:6px;font-size:0.82em;cursor:pointer;font-weight:500;">
            ${label}
          </button>
          <button class="cp-confirm-no"
            style="flex:1;padding:8px;background:none;color:var(--primary-text-color);
                   border:1px solid var(--divider-color);border-radius:6px;
                   font-size:0.82em;cursor:pointer;">
            ${t("keep_cooking")}
          </button>
        </div>`;
      btn.replaceWith(wrapper);
      wrapper.querySelector(".cp-confirm-yes").addEventListener("click", () => {
        this._confirmPending = false;
        stopFn();
      });
      wrapper.querySelector(".cp-confirm-no").addEventListener("click", () => {
        this._confirmPending = false;
        wrapper.replaceWith(btn);
      });
    });
  }

  // ── Service helpers ───────────────────────────────────────────────────

  // The instance this card controls: the one its entity belongs to (the
  // sensor says so), else the optional entry_id from the card config.  Without
  // either the services fall back to the first instance.
  _entryId() {
    return this._hass?.states[this._config.entity]?.attributes?.entry_id
      || this._config.entry_id || null;
  }

  _callStart(serviceData) {
    const entryId = this._entryId();
    this._hass.callService("probe_ability", "start_cook", {
      ...serviceData,
      ...(entryId ? { entry_id: entryId } : {}),
    });
  }

  _callStop(probeIndex) {
    const entryId = this._entryId();
    const data = entryId ? { entry_id: entryId } : {};
    if (probeIndex != null) data.probe_index = probeIndex;
    this._hass.callService("probe_ability", "stop_cook", data);
  }

  getCardSize() {
    // Masonry hint (≈50 px rows): header + one row per tile row plus the
    // detail of each row holding open tiles.  5, as before, for the non-tile views.
    if (this._lastTileCount == null) return 5;
    const perRow = this._probeLayout === "horizontal" ? this._lastTileCount
      : this._probeLayout === "grid" ? 2 : 1;
    const rows = Math.ceil(this._lastTileCount / Math.max(1, perRow));
    const openRows = Math.ceil((this._lastOpenCount || 0) / Math.max(1, perRow));
    return 2 + rows + 4 * openRows;
  }

  static getConfigElement() {
    return document.createElement("probe-ability-card-editor");
  }

  static getStubConfig(hass) {
    const entity = hass
      ? Object.keys(hass.states).find((e) => /^sensor\.probe_ability_time_remaining/.test(e)) || ""
      : "";
    return { entity };
  }
}

// ─── Visual editor (ha-form based) ─────────────────────────────────────────────

// `tkey` maps each field to an I18N key; the label is resolved at render time
// via computeLabel so the editor follows the user's language.
//
// Fields are grouped into collapsible `expandable` sections (General + one per
// probe). Expandable groups are purely visual — the form data stays flat, so
// _toFormData / _fromFormData are unaffected. Section titles are resolved here
// because ha-form reads a section's `title` directly (not via computeLabel).
function _buildEditorSchema(configuredProbes) {
  // The card's probe_sensors only ever means "show these probes of the
  // instance" — a sensor the instance doesn't use is ignored — so offer just the
  // instance's own probes once they are known; before that, any temperature sensor.
  const probePicker = configuredProbes && configuredProbes.length
    ? { entity: { domain: "sensor", include_entities: configuredProbes } }
    : { entity: { domain: "sensor", device_class: "temperature" } };
  return [
    {
      type: "expandable", title: t("ed_sec_general"),
      icon: "mdi:cog", expanded: true,
      schema: [
        { name: "entity",         tkey: "ed_entity",  selector: { entity: { integration: "probe_ability", domain: "sensor" } } },
        { name: "ambient_sensor", tkey: "ed_ambient", selector: { entity: { domain: "sensor", device_class: "temperature" } } },
        { name: "entry_id",       tkey: "ed_entry",   selector: { text: {} } },
        { name: "probe_layout",   tkey: "ed_layout",  selector: { select: {
            mode: "dropdown",
            options: [
              { value: "vertical",   label: t("layout_vertical") },
              { value: "horizontal", label: t("layout_horizontal") },
              { value: "grid",       label: t("layout_grid") },
            ],
        } } },
        { name: "collapsible",    tkey: "ed_collapsible", selector: { boolean: {} } },
        { name: "hide_when_no_data",      tkey: "ed_hide_no_data",     selector: { boolean: {} } },
        { name: "graph_include_ambient",  tkey: "ed_graph_ambient",    selector: { boolean: {} } },
        { name: "view",           tkey: "ed_view",    selector: { select: {
            mode: "dropdown",
            options: [
              { value: "ring",  label: t("view_ring") },
              { value: "graph", label: t("view_graph") },
            ],
        } } },
      ],
    },
    // One section per probe: its target-temp helper and its sensor.
    ...Array.from({ length: MAX_PROBES }, (_, i) => ({
      type: "expandable", title: t("probe_n", { n: i + 1 }),
      icon: "mdi:thermometer", expanded: false,
      schema: [
        { name: _targetKey(i), tkey: i === 0 ? "ed_target_entity" : "ed_target_entity_n", tvars: { n: i + 1 },
          selector: { entity: { domain: "input_number" } } },
        { name: `probe_sensor_${i}`, tkey: "ed_probe_n", tvars: { n: i + 1 },
          selector: probePicker },
      ],
    })),
  ];
}

class CookPredictorCardEditor extends HTMLElement {
  setConfig(config) {
    this._config = { ...config };
    this._updateForm();
  }

  set hass(hass) {
    this._hass = hass;
    this._updateForm();
  }

  // The ambient sensor the integration instance of the card's entity uses.
  _ambientSuggestion() {
    return this._hass?.states[this._config?.entity]?.attributes?.ambient_sensor || "";
  }

  // Flatten probe_sensors array → individual schema keys
  _toFormData(cfg) {
    const ps = cfg.probe_sensors || [];
    const data = {
      entity:         cfg.entity         || "",
      // Never set -> suggest the instance's own ambient sensor; "" = on purpose none.
      ambient_sensor: cfg.ambient_sensor === undefined ? this._ambientSuggestion() : (cfg.ambient_sensor || ""),
      entry_id:       cfg.entry_id       || "",
      probe_layout:   cfg.probe_layout   || "",
      collapsible:    cfg.collapsible !== false,
      hide_when_no_data:     cfg.hide_when_no_data === true,
      graph_include_ambient: cfg.graph_include_ambient === true,
      view:           cfg.view === "graph" ? "graph" : "ring",
    };
    for (let i = 0; i < MAX_PROBES; i++) {
      data[_targetKey(i)] = cfg[_targetKey(i)] || "";
      data[`probe_sensor_${i}`] = ps[i] || "";
    }
    return data;
  }

  // Rebuild card config from flat form data
  _fromFormData(data) {
    // Start from existing config to preserve `type` and any other fields
    const cfg = { ...this._config };
    const setOrDelete = (key, value) => {
      if (value) cfg[key] = value;
      else delete cfg[key];
    };
    setOrDelete("entity", data.entity);
    // A cleared picker is kept as "" so the suggestion does not come straight back.
    if (data.ambient_sensor) cfg.ambient_sensor = data.ambient_sensor;
    else if (this._ambientSuggestion()) cfg.ambient_sensor = "";
    else delete cfg.ambient_sensor;
    setOrDelete("entry_id", data.entry_id);
    setOrDelete("probe_layout", data.probe_layout);
    // Collapsible is on by default: only persist an explicit "off".
    if (data.collapsible === false) cfg.collapsible = false;
    else delete cfg.collapsible;
    // Off by default: only persist an explicit "on".
    for (const key of ["hide_when_no_data", "graph_include_ambient"]) {
      if (data[key] === true) cfg[key] = true;
      else delete cfg[key];
    }
    // The ring is the default: only persist an explicit "graph".
    if (data.view === "graph") cfg.view = "graph";
    else delete cfg.view;
    delete cfg.eta_entity;   // retired option — tidy it out of edited configs
    // probe_sensors is positional — entry i belongs to probe i+1 — so an
    // unused slot stays null rather than shifting probe 4 down to "probe 2".
    const probes = [];
    for (let i = 0; i < MAX_PROBES; i++) {
      setOrDelete(_targetKey(i), data[_targetKey(i)]);
      probes.push(data[`probe_sensor_${i}`] || null);
    }
    while (probes.length && probes[probes.length - 1] === null) probes.pop();
    setOrDelete("probe_sensors", probes.length ? probes : null);
    return cfg;
  }

  _updateForm() {
    if (!this._hass || !this._config) return;
    _setLang(this._hass);
    if (!_strings[_lang]) {
      if (!this._stringsWait) {
        this._stringsWait = _loadStrings(this._hass).then(() => {
          this._stringsWait = null;
          this._updateForm();
        });
      }
      return;
    }

    // Create ha-form once; update its properties on subsequent calls
    let form = this.querySelector("ha-form");
    if (!form) {
      form = document.createElement("ha-form");
      form.computeLabel = (schema) => (schema.tkey ? t(schema.tkey, schema.tvars) : schema.label || schema.name);
      form.addEventListener("value-changed", (e) => {
        this._config = this._fromFormData(e.detail.value);
        this.dispatchEvent(new CustomEvent("config-changed", {
          detail: { config: { ...this._config } },
          bubbles: true,
          composed: true,
        }));
      });
      this.appendChild(form);
    }

    form.hass   = this._hass;
    const probes = this._hass.states[this._config.entity]?.attributes?.probe_sensors;
    form.schema = _buildEditorSchema(Array.isArray(probes) ? probes.filter(Boolean) : null);
    form.data   = this._toFormData(this._config);
  }
}

customElements.define("probe-ability-card", CookPredictorCard);
customElements.define("probe-ability-card-editor", CookPredictorCardEditor);

window.customCards = window.customCards || [];
window.customCards.push({
  type: "probe-ability-card",
  name: "Probe-ability",
  description: "Predictive meat thermometer card with multi-probe support, preset dropdown, circular timer and a history-with-forecast graph.",
  preview: true,
  version: CARD_VERSION,
});

console.info(`%c PROBE-ABILITY CARD %c v${CARD_VERSION} `, "color:#fff;background:#e8622a;font-weight:bold;", "color:#e8622a;background:#fff;font-weight:bold;");
