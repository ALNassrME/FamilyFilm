/* Family Film - the single-page interface. Talks to the local server (familyfilter/web/server.py).
   Every visible text comes from the catalogs /i18n/<code>.json (docs/I18N.md section 2): static texts
   through data-i18n / data-i18n-ph / data-i18n-title / data-i18n-aria, dynamic ones through t(key, vars).
   Explanations live in help popovers (data-help="<key>" -> t("help.<key>")). No external libraries;
   dynamic text always goes through textContent (never innerHTML). */
"use strict";
(() => {
  // ================================================================== DOM helpers
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
  const byId = (id) => document.getElementById(id);

  function el(tag, attrs, ...kids) {
    const e = document.createElement(tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        if (v === null || v === undefined || v === false) continue;
        if (k === "class") e.className = v;
        else if (k === "text") e.textContent = v;
        else if (k === "dataset") Object.assign(e.dataset, v);
        else if (k.startsWith("on") && typeof v === "function") e.addEventListener(k.slice(2), v);
        else if (v === true) e.setAttribute(k, "");
        else e.setAttribute(k, String(v));
      }
    }
    for (const kid of kids.flat(Infinity)) {
      if (kid === null || kid === undefined || kid === false || kid === "") continue;
      e.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
    }
    return e;
  }
  const ltr = (text, cls = "ltr") => el("bdi", { class: cls, dir: "ltr" }, text);
  const DEVELOPER = "ALNassrME";

  // ================================================================== icons (24x24, stroke)
  const SVG_NS = "http://www.w3.org/2000/svg";
  const ICONS = {
    film: "M4 4h16v16H4zM8 4v16M16 4v16M4 9h4M4 15h4M16 9h4M16 15h4",
    eye: "M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12zM12 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6z",
    report: "M9 3h6v4H9zM9 5H5v16h14V5h-4M8 12h8M8 16h5",
    subs: "M4 5h16v11H8l-4 4zM8 10h8M8 13h5",
    shield: "M12 3l8 3v6c0 5-3.5 8.5-8 10-4.5-1.5-8-5-8-10V6zM8.5 12l2.5 2.5 4.5-5",
    cut: "M6 9a3 3 0 1 0 0-6 3 3 0 0 0 0 6zm0 12a3 3 0 1 0 0-6 3 3 0 0 0 0 6zM8.1 7.9L20 20M8.1 16.1L20 4",
    folder: "M3 6h6l2 2h10v11H3z",
    gear: "M12 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6zM19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z",
    globe: "M12 22a10 10 0 1 0 0-20 10 10 0 0 0 0 20zM2 12h20M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z",
    chevron: "M6 9l6 6 6-6",
    upload: "M12 16V4M7 9l5-5 5 5M4 15v5h16v-5",
    check: "M5 12.5l4.5 4.5L19 7",
    x: "M6 6l12 12M18 6L6 18",
    winMin: "M5 12h14",
    winMax: "M8 5h8a3 3 0 0 1 3 3v8a3 3 0 0 1-3 3H8a3 3 0 0 1-3-3V8a3 3 0 0 1 3-3z",
    winRestore: "M6.5 9h8A1.5 1.5 0 0 1 16 10.5v8a1.5 1.5 0 0 1-1.5 1.5h-8A1.5 1.5 0 0 1 5 18.5v-8A1.5 1.5 0 0 1 6.5 9zM9 9V6.5A1.5 1.5 0 0 1 10.5 5h8A1.5 1.5 0 0 1 20 6.5v8a1.5 1.5 0 0 1-1.5 1.5H16",
    arrow: "M5 12h14M13 6l6 6-6 6",
    back: "M19 12H5M11 6l-6 6 6 6",
    printer: "M7 9V3h10v6M7 17H4v-7h16v7h-3M7 14h10v7H7z",
    clock: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18zM12 7v5l3 2",
    refresh: "M20 11a8 8 0 1 0-2.3 5.7M20 4v7h-7",
    download: "M12 4v11M7 10l5 5 5-5M5 20h14",
    play: "M8 5l11 7-11 7z",
    copy: "M9 9h11v11H9zM5 15H4V4h11v1",
    box: "M21 8l-9-5-9 5 9 5zM3 8v8l9 5 9-5V8M12 13v8",
    info: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18zM12 11v5M12 8h.01",
    checkCircle: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18zM8.5 12.5l2.5 2.5 4.5-5",
    heart: "M12 20s-7.5-4.6-7.5-10.2A4.3 4.3 0 0 1 12 7a4.3 4.3 0 0 1 7.5 2.8C19.5 15.4 12 20 12 20z",
    eyeOff: "M3 3l18 18M10.6 10.6a2 2 0 0 0 2.8 2.8M9.4 5.2A9.6 9.6 0 0 1 12 5c6.4 0 10 7 10 7a17 17 0 0 1-3.2 4.1M6.5 6.5C3.6 8.4 2 12 2 12s3.6 7 10 7c1.7 0 3.2-.4 4.5-1",
    flame: "M12 3c.8 3.4 5 5.3 5 10a5 5 0 0 1-10 0c0-2.6 1.4-4.2 2.6-5.2.2 1.6 1 2.7 2.4 3.2C12 8.7 11.4 5.6 12 3z",
    sparkle: "M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9zM19 16l.8 2.2L22 19l-2.2.8L19 22l-.8-2.2L16 19l2.2-.8z",
    shirt: "M8 3L3 6l2 4 2-1v12h10V9l2 1 2-4-5-3c-.5 1.7-2 3-4 3S8.5 4.7 8 3z",
    speech: "M4 5h16v11H9l-5 4zM12 8v3.5M12 14h.01",
    speechHeart: "M4 5h16v11H9l-5 4zM12 13.5s-3-1.7-3-3.9a1.5 1.5 0 0 1 3-.6 1.5 1.5 0 0 1 3 .6c0 2.2-3 3.9-3 3.9z",
    bolt: "M13 2L4 14h7l-1 8 9-12h-7z",
    drop: "M12 3s6 6.4 6 11a6 6 0 0 1-12 0c0-4.6 6-11 6-11z",
    glass: "M7 3h10l-1.2 7.2a3.9 3.9 0 0 1-7.6 0zM12 14v6M8 21h8",
  };
  const CAT_ICON = { kissing: "heart", nudity: "eyeOff", sexual: "flame", suggestive: "sparkle", immodesty: "shirt",
    language: "speech", sexual_dialogue: "speechHeart", violence: "bolt", gore: "drop", substance: "glass", fyi: "info" };
  const GROUP_ICON = { inappropriate: "eyeOff", language: "speech", violence: "bolt", fyi: "info", fp: "checkCircle" };
  function svgEl(tag, attrs) {
    const e = document.createElementNS(SVG_NS, tag);
    for (const [k, v] of Object.entries(attrs || {})) e.setAttribute(k, String(v));
    return e;
  }
  function icon(name, size = 18) {
    const svg = svgEl("svg", { viewBox: "0 0 24 24", width: size, height: size, "aria-hidden": "true", class: "icon" });
    svg.append(svgEl("path", { d: ICONS[name] || ICONS.info, fill: "none", stroke: "currentColor", "stroke-width": 2,
      "stroke-linecap": "round", "stroke-linejoin": "round" }));
    return svg;
  }
  function injectIcons(root = document) {
    for (const e of $$("[data-icon]", root)) {
      if (e.firstElementChild) continue;
      e.append(icon(e.dataset.icon, Number(e.dataset.size) || 18));
    }
  }

  // ================================================================== formatting
  const pad2 = (n) => String(n).padStart(2, "0");
  function hms(sec, mode = "round") {
    sec = Number(sec) || 0;
    let s = mode === "ceil" ? Math.ceil(sec - 1e-6) : mode === "floor" ? Math.floor(sec + 1e-6) : Math.round(sec);
    s = Math.max(0, s);
    return `${Math.floor(s / 3600)}:${pad2(Math.floor((s % 3600) / 60))}:${pad2(s % 60)}`;
  }
  function hmsMs(sec) {
    const ms = Math.max(0, Math.round((Number(sec) || 0) * 1000));
    return `${Math.floor(ms / 3600000)}:${pad2(Math.floor((ms % 3600000) / 60000))}:${pad2(Math.floor((ms % 60000) / 1000))}.${String(ms % 1000).padStart(3, "0")}`;
  }
  function fmtDur(sec) {
    const s = Math.max(0, Math.round(Number(sec) || 0));
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), x = s % 60;
    return h ? `${h}:${pad2(m)}:${pad2(x)}` : `${m}:${pad2(x)}`;
  }
  function fmtUsd(v) {
    const n = Number(v) || 0;
    return n >= 10 ? `$${n.toFixed(0)}` : `$${n.toFixed(2)}`;
  }
  function unionDuration(items) {
    const spans = items.map((i) => [Number(i.start) || 0, Math.max(Number(i.start) || 0, Number(i.end) || 0)])
      .sort((a, b) => a[0] - b[0]);
    let total = 0, cs = null, ce = null;
    for (const [s, e] of spans) {
      if (ce === null || s > ce) {
        if (ce !== null) total += ce - cs;
        cs = s; ce = e;
      } else ce = Math.max(ce, e);
    }
    if (ce !== null) total += ce - cs;
    return total;
  }
  const store = {
    get(k, d = null) { try { const v = localStorage.getItem(k); return v === null ? d : JSON.parse(v); } catch { return d; } },
    set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch { /* private mode */ } },
  };

  // ================================================================== translations (mirrors i18n.tr)
  const CODES = ["en", "ar", "zh", "es", "hi", "fr", "pt", "ru", "bn", "ur", "id", "de", "ja", "tr", "ko", "vi", "it",
    "fa", "pl", "nl", "th", "ms", "uk", "sv", "fil"];
  const RTL_LANGS = new Set(["ar", "ur", "fa"]);
  const PH = /\{([A-Za-z_][A-Za-z0-9_]*)\}/g;
  const I18N = { lang: "en", cat: {}, en: {}, langs: [], loaded: new Map() };
  const normLang = (code) => {
    const c = String(code || "").toLowerCase().replace("_", "-").split("-")[0];
    return CODES.includes(c) ? c : (c === "tl" ? "fil" : "");
  };
  const has = (key) => typeof I18N.cat[key] === "string" || typeof I18N.en[key] === "string";
  function raw(key) {
    const c = I18N.cat[key];
    if (typeof c === "string") return c;
    const e = I18N.en[key];
    return typeof e === "string" ? e : key;            // a missing key falls back to English, then to the key
  }
  function t(key, vars) {
    const s = raw(key);
    return vars ? s.replace(PH, (m, k) => (k in vars ? String(vars[k]) : m)) : s;
  }
  // a counted noun (four keys: _1, _2, _few for 3-10, _many for 0 and 11+), like i18n_lazy.counted
  function tn(prefix, n) {
    n = Number(n) || 0;
    const form = n === 1 ? "1" : n === 2 ? "2" : n >= 3 && n <= 10 ? "few" : "many";
    return t(`${prefix}_${form}`, { n });
  }
  // like t(), but placeholder values may be DOM nodes (times, paths, amounts kept left-to-right)
  function tnodes(key, vars) {
    const s = raw(key), out = [];
    let last = 0;
    for (const m of s.matchAll(PH)) {
      if (m.index > last) out.push(s.slice(last, m.index));
      const v = vars && m[1] in vars ? vars[m[1]] : m[0];
      out.push(v instanceof Node ? v : String(v));
      last = m.index + m[0].length;
    }
    if (last < s.length) out.push(s.slice(last));
    return out;
  }
  const isRtl = (code) => {
    const l = I18N.langs.find((x) => x.code === code);
    return l ? !!l.rtl : RTL_LANGS.has(code);
  };
  async function fetchJson(url) {
    try {
      const r = await fetch(url, { cache: "no-cache" });
      return r.ok ? await r.json() : null;
    } catch {
      return null;
    }
  }
  function catalogOf(code) {
    if (!I18N.loaded.has(code)) {
      I18N.loaded.set(code, fetchJson(`/i18n/${code}.json`).then((d) => {
        if (!d || typeof d !== "object" || Array.isArray(d)) { I18N.loaded.delete(code); return {}; }
        return d;
      }));
    }
    return I18N.loaded.get(code);
  }
  async function useLanguage(code) {
    code = normLang(code) || "en";
    const [en, cat] = await Promise.all([catalogOf("en"), code === "en" ? null : catalogOf(code)]);
    I18N.en = en || {};
    I18N.cat = cat || I18N.en;
    I18N.lang = code;
    const root = document.documentElement;
    root.lang = code;
    root.dir = isRtl(code) ? "rtl" : "ltr";
    applyStatic();
    document.title = t("app.name");
  }
  function applyStatic(root = document) {
    for (const e of $$("[data-i18n]", root)) e.textContent = t(e.dataset.i18n);
    for (const e of $$("[data-i18n-ph]", root)) e.placeholder = t(e.dataset.i18nPh);
    for (const e of $$("[data-i18n-title]", root)) {
      const s = t(e.dataset.i18nTitle);
      e.title = s;
      e.setAttribute("aria-label", s);
    }
    for (const e of $$("[data-i18n-aria]", root)) e.setAttribute("aria-label", t(e.dataset.i18nAria));
    for (const b of $$(".help-btn", root)) {
      b.title = t("ui.help_btn");
      b.setAttribute("aria-label", t("ui.help_btn"));
    }
  }

  // ================================================================== desktop program (FamilyFilm.exe)
  // Inside the program window (pywebview) pages of the program open in a second program window and
  // outside links in the default browser; in a normal browser tab nothing changes.
  const desktopApi = () => (window.pywebview && window.pywebview.api) || null;
  function desktopTitle() {                   // the window title follows the language (desktop.set_title)
    const a = desktopApi();
    if (!a || typeof a.set_title !== "function") return;   // not yet: the "pywebviewready" handler calls again
    try {
      const r = a.set_title(t("app.name"), I18N.lang);
      if (r && typeof r.catch === "function") r.catch(() => {});
    } catch { /* the window is closing */ }
  }
  window.addEventListener("pywebviewready", desktopTitle);

  // The program window has no Windows title bar (desktop.py, winframe.py): the page's title bar moves the
  // window (CSS app-region, html.custom-frame) and its minimize / maximize / close buttons call the program.
  let frameOn = false;
  const quiet = (r) => { if (r && typeof r.catch === "function") r.catch(() => {}); };
  async function initFrame() {
    const a = desktopApi();
    if (frameOn || !a || typeof a.app_info !== "function") return;
    let info = null;
    try { info = await a.app_info(); } catch { return; }
    if (frameOn || !info || info.frame !== "custom") return;
    frameOn = true;
    document.documentElement.classList.add("custom-frame");
    byId("winCtrls").hidden = false;
    byId("btnWinMin").addEventListener("click", () => quiet(a.win_minimize()));
    byId("btnWinMax").addEventListener("click", () => quiet(a.win_toggle_maximize()));
    byId("btnWinClose").addEventListener("click", () => quiet(a.win_close()));
    let timer = 0;
    window.addEventListener("resize", () => { clearTimeout(timer); timer = setTimeout(syncFrame, 120); }, { passive: true });
    syncFrame();
  }
  async function syncFrame() {               // the maximize button shows "restore" while the window is maximized
    const a = desktopApi();
    if (!frameOn || !a) return;
    let state = "";
    try { state = await a.win_state(); } catch { return; }
    const max = state === "maximized";
    const b = byId("btnWinMax");
    b.dataset.i18nTitle = max ? "ui.win_restore" : "ui.win_max";
    b.title = t(b.dataset.i18nTitle);
    b.setAttribute("aria-label", b.title);
    $(".ico", b).replaceChildren(icon(max ? "winRestore" : "winMax", 16));
    document.documentElement.classList.toggle("win-max", max);
  }
  window.addEventListener("pywebviewready", initFrame);
  function openOutside(url) {                 // an https page of the developer: the default browser
    if (!/^https:\/\//.test(url || "")) return;
    const a = desktopApi();
    if (a && a.open_external) { const r = a.open_external(url); if (r && r.catch) r.catch(() => {}); return; }
    window.open(url, "_blank", "noopener");
  }
  function openPage(url, title) {
    const a = desktopApi();
    if (a && a.open_window) { a.open_window(url, title || document.title); return; }
    window.open(url, "_blank", "noopener");
  }
  document.addEventListener("click", (e) => {
    const a = e.target && e.target.closest ? e.target.closest("a[target=_blank]") : null;
    const dapi = desktopApi();
    if (!a || !dapi || !dapi.open_window) return;
    e.preventDefault();
    const u = new URL(a.getAttribute("href") || "", location.href);
    if (u.origin === location.origin) dapi.open_window(u.pathname + u.search, a.title || document.title);
    else if (dapi.open_external) dapi.open_external(u.href);
  });

  // ================================================================== session token (web/server.py)
  // The program opens this page as "/?t=<token>" (a new random token every run). It is kept for this
  // tab only (sessionStorage, so a reload keeps it) and sent with every API request; images and pages
  // the browser loads by itself get it as "t". A tab opened any other way (another web site, a
  // bookmark, another Windows user) has no token: the server refuses its requests.
  const TOKEN_KEY = "ff.token";
  let TOKEN = "";
  function readToken() { try { return sessionStorage.getItem(TOKEN_KEY) || ""; } catch { return ""; } }
  function keepToken(tok) { TOKEN = tok; try { sessionStorage.setItem(TOKEN_KEY, tok); } catch { /* storage blocked: memory only */ } }
  const withToken = (url) => `${url}${url.includes("?") ? "&" : "?"}t=${encodeURIComponent(TOKEN)}`;
  let tokenRefused = false;
  function showTokenProblem(message) {
    tokenRefused = true;
    S.tokenMsg = message || "";
    renderTokenBanner();
    setLocked(true);
    byId("sec-movie").classList.add("disabled");
  }
  function renderTokenBanner() {
    if (!tokenRefused) return;
    const b = $("#tokenBanner");
    b.replaceChildren(el("b", { text: S.tokenMsg || t("ui.token_title") }), el("div", { text: t("ui.token_hint") }));
    b.hidden = false;
  }

  // ================================================================== API
  class ApiError extends Error {
    constructor(message, status = 0, detail = "", code = "") { super(message); this.status = status; this.detail = detail; this.code = code; }
  }
  async function api(method, url, body) {
    const opt = { method, headers: { "X-Requested-With": "FamilyFilter", "X-FF-Token": TOKEN }, cache: "no-store" };
    if (method !== "GET") {
      opt.headers["Content-Type"] = "application/json";
      opt.body = JSON.stringify(body || {});
    }
    let res;
    try {
      res = await fetch(url, opt);
    } catch {
      connectionLost(true);
      throw new ApiError(t("ui.no_connection"), 0);
    }
    connectionLost(false);
    let data = null;
    try { data = await res.json(); } catch { data = null; }
    if (!res.ok || (data && data.ok === false)) {
      const code = (data && data.code) || "";
      if (res.status === 403 && code === "token") showTokenProblem(data.error_ar);
      throw new ApiError((data && data.error_ar) || t("ui.error_status", { status: res.status }), res.status, (data && data.detail) || "", code);
    }
    return data || {};
  }

  // ================================================================== toasts, busy buttons
  function toast(message, kind = "", ms = 6500) {
    const box = el("div", { class: `toast ${kind}`, role: kind === "err" ? "alert" : "status" },
      el("span", { class: "toast-ic" }, icon(kind === "ok" ? "check" : kind === "err" ? "x" : "info", 16)),
      el("span", { class: "toast-msg" }, message),
      el("button", { type: "button", class: "toast-x", "aria-label": t("fmt.close"), title: t("fmt.close") }, icon("x", 14)));
    const close = () => { box.classList.add("out"); setTimeout(() => box.remove(), 180); };
    box.querySelector("button").addEventListener("click", close);
    $("#toasts").append(box);
    if (ms) setTimeout(close, kind === "err" ? Math.max(ms, 9000) : ms);
    return box;
  }
  let lostToast = null;
  function connectionLost(lost) {
    if (lost && !lostToast) lostToast = toast(t("ui.connection_lost"), "err", 0);
    else if (!lost && lostToast) { lostToast.remove(); lostToast = null; }
  }
  function busy(btn, on, label) {
    if (!btn) return;
    if (on) {
      if (!btn._kids) btn._kids = [...btn.childNodes];
      btn.disabled = true;
      btn.classList.add("is-busy");
      btn.replaceChildren(el("span", { class: "spin" }), el("span", { text: label || btn.textContent }));
    } else {
      btn.disabled = false;
      btn.classList.remove("is-busy");
      if (btn._kids) { btn.replaceChildren(...btn._kids); btn._kids = null; }
      if (btn.dataset.i18n) btn.textContent = t(btn.dataset.i18n);
      else applyStatic(btn);
    }
  }

  // ================================================================== state
  const S = {
    settings: null,          // /api/settings payload
    engineStatus: null,      // last /api/engine/check status
    movie: null,             // /api/probe overview
    report: null,            // /api/report payload
    selected: new Set(),     // ticked report item ids ...
    selKey: null,            // ... of the report with this report_key (ids are positional: a new review renumbers)
    jobs: { review: null, edit: null },
    timers: {},
    views: {},
    subs: { source: null, lastSource: null },
    step: 1,
    deps: null, depsError: "", depJobs: {},
    targets: null, targetsInit: false,
    ping: null, ready: false, pendingDrops: [], probing: null,
    lastResult: null, resultOk: false, tokenMsg: "",
  };
  const langName = (code) => (S.settings && S.settings.lang_names && S.settings.lang_names[code]) ||
    (code && code !== "und" ? code : t("ui.lang_undetermined"));

  // ================================================================== settings
  async function loadSettings() {
    try {
      S.settings = await api("GET", "/api/settings");
      if (S.settings.engine_status) S.engineStatus = S.settings.engine_status;
      renderSettings();
    } catch (e) {
      if (e.code !== "token") toast(e.message, "err");      // a refused token has its own banner
    }
  }

  const ENGINE_KEYS = { anthropic: "srv.engine_anthropic", claude_cli: "srv.engine_cli", mock: "srv.engine_mock" };
  const ENGINE_SHORT = { anthropic: "ui.engine_short_anthropic", claude_cli: "ui.engine_short_cli", mock: "ui.engine_short_mock" };
  const MODEL_KEYS = { opus: "srv.model_opus", sonnet: "srv.model_sonnet" };
  const MODEL_SHORT = { opus: "Opus 5.5", sonnet: "Sonnet 5.5" };
  const engineName = (k) => (ENGINE_KEYS[k] && has(ENGINE_KEYS[k]) ? t(ENGINE_KEYS[k]) : ((S.settings && S.settings.engines[k]) || k));
  const engineShort = (k) => (ENGINE_SHORT[k] ? t(ENGINE_SHORT[k]) : k);
  const modelName = (m) => (MODEL_KEYS[m.id] && has(MODEL_KEYS[m.id]) ? t(MODEL_KEYS[m.id]) : m.label_ar);
  function modelLabel(s) {
    const m = (S.settings.models || []).find((x) => x.id === s.model);
    if (m) return MODEL_SHORT[m.id] || modelName(m);
    return s.model_api || "";
  }
  const okLine = (text) => el("span", { class: "okm" }, icon("check", 15), el("span", { text }));
  const badLine = (text) => el("span", { class: "bad" }, icon("x", 15), el("span", { text }));
  const setVal = (input, value) => { if (!input.dataset.dirty) input.value = value; };   // never overwrite typing

  function renderSettings() {
    const p = S.settings;
    if (!p) return;
    const s = p.settings;
    $$("input[name=engine]").forEach((r) => {
      r.checked = r.value === s.engine;
      r.closest(".radio-card").classList.toggle("on", r.checked);
    });
    $("#mockRadio").hidden = s.engine !== "mock";
    $("#apiBlock").hidden = s.engine !== "anthropic";
    $("#cliBlock").hidden = s.engine !== "claude_cli";

    const saved = $("#savedKey");
    if (s.api_key_set) saved.replaceChildren(...tnodes("ui.key_saved", { key: ltr(s.api_key_masked) }));
    else saved.textContent = s.api_key_env ? t("ui.key_env") : t("ui.key_none");
    $("#btnClearKey").hidden = !s.api_key_set;
    $("#apiKey").placeholder = s.api_key_set ? t("ui.key_replace_ph") : "sk-ant-...";
    $("#sdkStatus").replaceChildren(p.sdk.anthropic
      ? okLine(p.sdk.version ? t("ui.sdk_ok", { version: p.sdk.version }) : t("ui.sdk_ok_nov"))
      : badLine(t("ui.sdk_missing")));

    setVal($("#cliPath"), s.cli_path || "");
    $("#cliPath").placeholder = p.tools.claude ? p.tools.claude : t("ui.cli_not_found_ph");

    const sel = $("#modelSel");
    sel.replaceChildren(...p.models.map((m) => el("option", { value: m.id, text: modelName(m) })));
    if (s.model === "custom") sel.append(el("option", { value: "custom", text: s.model_api }));
    sel.value = s.model;

    $("#parallel").value = String(Math.max(1, Math.min(8, Number(s.parallel_requests) || 3)));
    setVal($("#ffmpegDir"), s.ffmpeg_dir || "");
    $("#ffmpegDir").placeholder = p.tools.ffmpeg ? p.tools.ffmpeg.replace(/[\\/]ffmpeg(\.exe)?$/i, "") : t("ui.ffmpeg_dir_ph");
    const ff = $("#ffStatus");
    ff.replaceChildren(p.tools.ffmpeg ? okLine(`ffmpeg ${p.tools.ffmpeg_version || ""}`.trim()) : badLine(t("ui.ff_missing")));
    if (p.tools.ffmpeg) ff.append(ltr(p.tools.ffmpeg, "ltr small muted"));
    setVal($("#outputDirSetting"), s.output_dir || "");
    $("#reviewViolence").checked = !!s.review_violence;
    renderTargets();
    renderCredits();
    renderEngineStatus();
    renderDeps();
  }

  function renderCliStatus() {
    const p = S.settings;
    if (!p) return;
    const st = S.engineStatus && S.engineStatus.engine === "claude_cli" ? S.engineStatus : null;
    const kids = [];
    if (p.tools.claude) kids.push(okLine(t("ui.cli_found")), ltr(p.tools.claude, "ltr small muted"));
    else kids.push(badLine(t("ui.cli_missing")));
    if (st) kids.push(st.ok ? okLine(st.message_ar) : badLine(st.message_ar));
    $("#cliStatus").replaceChildren(...kids);
    // Claude Code is offered for installation when the subscription engine is chosen and it is missing
    const dc = S.deps && S.deps.claude_cli;
    const job = S.depJobs.claude_cli;
    const running = !!job && ["starting", "running", "elsewhere"].includes(job.state);
    const btn = $("#btnInstallCli");
    btn.hidden = !!p.tools.claude || !!(dc && dc.path);
    btn.disabled = running;
  }

  function renderEngineStatus() {
    const p = S.settings;
    if (!p) return;
    const s = p.settings;
    const st = S.engineStatus && S.engineStatus.engine === s.engine ? S.engineStatus : null;
    const pill = $("#enginePill");
    pill.classList.remove("ok", "bad");
    if (st) pill.classList.add(st.ok ? "ok" : "bad");
    $("#enginePillText").textContent = s.engine === "mock" ? engineShort(s.engine) : `${engineShort(s.engine)} · ${modelLabel(s)}`;
    const tip = st ? st.message_ar : t("ui.engine_pill_title");
    pill.title = tip;
    pill.setAttribute("aria-label", `${$("#enginePillText").textContent} - ${tip}`);
    $("#reviewEngine").textContent = s.engine === "mock" ? engineName(s.engine) : `${engineName(s.engine)} — ${modelLabel(s)}`;
    const badge = $("#reviewEngineStatus");
    badge.className = "status-badge " + (st ? (st.ok ? "ok" : "bad") : "wait");
    badge.replaceChildren(st ? icon(st.ok ? "check" : "x", 14) : "", el("span", { text: st ? st.message_ar : t("ui.engine_not_checked") }));
    $("#checkResult").replaceChildren(st ? (st.ok ? okLine(st.message_ar) : badLine(st.message_ar)) : "");
    renderCliStatus();
  }

  let checking = false;
  async function checkEngine(silent = false) {
    if (checking || tokenRefused) return;
    checking = true;
    $("#enginePill").classList.add("busy");
    const b1 = $("#btnCheckEngine"), b2 = $("#btnCheckEngine2");
    if (!silent) { busy(b1, true, t("ui.checking")); busy(b2, true, t("ui.checking")); }
    $("#reviewEngineStatus").className = "status-badge wait";
    $("#reviewEngineStatus").replaceChildren(el("span", { class: "spin" }), el("span", { text: t("ui.checking_connection") }));
    try {
      const r = await api("POST", "/api/engine/check", {});
      S.engineStatus = r.status;
      if (!silent) toast(r.status.message_ar, r.status.ok ? "ok" : "err");
    } catch (e) {
      S.engineStatus = { ok: false, message_ar: e.message, engine: S.settings && S.settings.settings.engine };
      if (!silent) toast(e.message, "err");
    } finally {
      checking = false;
      if (!silent) { busy(b1, false); busy(b2, false); }
      $("#enginePill").classList.remove("busy");
      renderEngineStatus();
      renderReview();
    }
  }

  async function saveSettings(partial, quiet = false) {
    try {
      S.settings = await api("POST", "/api/settings", partial);
      renderSettings();
      if (!quiet) toast(t("ui.settings_saved"), "ok", 3000);
      return true;
    } catch (e) {
      toast(e.message, "err");
      return false;
    }
  }

  async function onSaveSettingsClick() {
    const btn = $("#btnSaveSettings");
    const partial = {
      engine: ($("input[name=engine]:checked") || {}).value,
      parallel_requests: Number($("#parallel").value),
      cli_path: $("#cliPath").value.trim(),
      ffmpeg_dir: $("#ffmpegDir").value.trim(),
      output_dir: $("#outputDirSetting").value.trim(),
      review_violence: $("#reviewViolence").checked,
    };
    if ($("#modelSel").value !== "custom") partial.model = $("#modelSel").value;
    const key = $("#apiKey").value.trim();
    if (key) partial.api_key = key;
    busy(btn, true, t("ui.saving"));
    const dirty = [$("#cliPath"), $("#ffmpegDir"), $("#outputDirSetting")].filter((f) => f.dataset.dirty);
    for (const f of dirty) delete f.dataset.dirty;          // the saved (normalized) values are shown again
    const ok = await saveSettings(partial);
    busy(btn, false);
    if (ok) {
      $("#apiKey").value = "";
      $("#apiKey").type = "password";
      $("#btnShowKey").textContent = t("ui.show");
      $("#btnShowKey").setAttribute("aria-pressed", "false");
      checkEngine(true);
      loadDeps(false);
      if (S.movie) refreshMovie(true);
    } else {
      for (const f of dirty) f.dataset.dirty = "1";           // keep what the user typed
    }
  }

  async function login() {
    const btn = $("#btnLogin");
    busy(btn, true, t("ui.opening_window"));
    try {
      const r = await api("POST", "/api/engine/login", {});
      toast(r.message_ar, "ok", 12000);
      let n = 0;
      const poll = async () => {
        n += 1;
        try {
          const c = await api("POST", "/api/engine/check", { engine: "claude_cli" });
          S.engineStatus = c.status;
          renderEngineStatus();
          if (c.status.ok) { toast(t("ui.login_ok"), "ok"); renderReview(); loadDeps(false); return; }
        } catch { /* keep polling */ }
        if (n < 75) S.timers.login = setTimeout(poll, 4000);
      };
      clearTimeout(S.timers.login);
      S.timers.login = setTimeout(poll, 5000);
    } catch (e) {
      toast(e.message, "err");
    } finally {
      busy(btn, false);
    }
  }

  async function browse(mode, initial, btn) {
    busy(btn, true, t("ui.dialog_open"));
    try {
      const r = await api("POST", "/api/browse", { mode, initial: initial || "" });
      return r.path || "";
    } catch (e) {
      toast(e.message, "err");
      return "";
    } finally {
      busy(btn, false);
    }
  }
  const movieFolder = () => (S.movie ? S.movie.movie.folder : ($("#moviePath").value.trim().replace(/[\\/][^\\/]*$/, "")));

  // ------------------------------------------------------------------ subtitle translation targets
  async function loadTargets() {
    try {
      const r = await api("GET", "/api/languages");
      if (Array.isArray(r.targets) && r.targets.length) S.targets = r.targets;
      if (Array.isArray(r.languages) && r.languages.length) { I18N.langs = r.languages; renderLangMenu(); }
    } catch { /* the settings payload has the same list */ }
    renderTargets();
  }
  function targetList() {
    return (S.targets && S.targets.length ? S.targets : (S.settings && S.settings.languages)) || [];
  }
  function renderTargets() {
    const list = targetList();
    if (!list.length || !S.settings) return;
    const sel = $("#targetLang");
    const cur = sel.value;
    sel.replaceChildren(...list.map((l) => el("option", { value: l.code, text: l.name_ar || l.name_en || l.code })));
    if (!S.targetsInit) {                    // first render: the remembered translation choices
      S.targetsInit = true;
      const s = S.settings.settings;
      const tl = s.target_language || "ar";
      sel.value = list.some((l) => l.code === tl) ? tl : "ar";
      if (!list.some((l) => l.code === tl) && tl) $("#targetFree").value = tl;
      $("#optFamilySafe").checked = s.family_subs !== false;
    } else if (list.some((l) => l.code === cur)) sel.value = cur;
  }

  function renderCredits() {
    const p = S.settings || {};
    const dev = p.developer || DEVELOPER;
    const ver = p.version || (S.ping && S.ping.version) || "";
    const credit = t("app.developed_by", { developer: dev });
    const version = ver ? t("app.version", { version: ver }) : "";
    $("#footCredit").textContent = credit;
    $("#footVersion").textContent = version;
    $("#footSep").hidden = !version;
    $("#aboutCredit").textContent = credit;
    const support = p.support_url || "";
    for (const id of ["btnSupport", "footSupport", "footSupportSep", "aboutSupport"]) byId(id).hidden = !support;
    byId("aboutRepo").hidden = !p.repo_url;
    $("#aboutVersion").textContent = version;
    $("#aboutConfig").replaceChildren(...(p.config_dir ? tnodes("ui.config_folder_v", { path: ltr(p.config_dir, "ltr small") }) : []));
  }

  // ================================================================== steps (wizard)
  const STEPS = ["sec-movie", "sec-review", "sec-report", "sec-subs", "sec-create"];
  function goStep(n, opts = {}) {
    n = Math.max(1, Math.min(5, Number(n) || 1));
    if (n > 1 && (!S.movie || tokenRefused)) n = 1;
    const changed = S.step !== n;
    S.step = n;
    STEPS.forEach((id, i) => { byId(id).hidden = i + 1 !== n; });
    const sec = byId(STEPS[n - 1]);
    if (changed) {
      closeHelp(false);
      sec.classList.remove("enter");
      void sec.offsetWidth;                     // restart the entrance animation
      sec.classList.add("enter");
      const body = $(".panel-body", sec);
      if (body && opts.scroll !== false) body.scrollTop = 0;
    }
    if (opts.focus) { const h = $("h2", sec); if (h) h.focus({ preventScroll: true }); }
    renderStepper();
  }
  function stepDone() {
    const d = S.movie;
    return {
      1: !!d,
      2: !!(d && (d.review_state === "done" || S.report)),
      3: S.selected.size > 0,
      4: $("#optTranslate").checked || $("#optFamilyOnly").checked,
      5: S.resultOk === true,
    };
  }
  function renderStepper() {
    const done = stepDone();
    const locked = !S.movie || tokenRefused;
    for (const b of $$("#steps .step")) {
      const n = Number(b.dataset.step);
      b.classList.toggle("current", n === S.step);
      b.classList.toggle("done", !!done[n] && n !== S.step);
      b.disabled = n > 1 && locked;
      if (n === S.step) b.setAttribute("aria-current", "step"); else b.removeAttribute("aria-current");
    }
  }
  function setStepRing(kind, frac) {          // a small progress ring on the step of a running job
    const b = $(`#steps .step[data-step="${kind === "edit" ? 5 : 2}"]`);
    if (!b) return;
    b.classList.toggle("running", frac !== null && frac !== undefined);
    if (frac !== null && frac !== undefined) b.style.setProperty("--p", String(Math.max(0.03, frac)));
  }

  // ------------------------------------------------------------------ sections lock
  function setLocked(locked) {
    for (const id of ["sec-review", "sec-report", "sec-subs", "sec-create"]) {
      const sec = byId(id);
      sec.classList.toggle("disabled", locked);
      const note = sec.querySelector("[data-locked]");
      if (note) note.hidden = !locked;
    }
    if (locked && S.step > 1) goStep(1, { scroll: false }); else renderStepper();
  }

  // ================================================================== 1. movie
  function showMovieError(msg, detail) {
    const box = $("#movieError");
    if (!msg) { box.hidden = true; return; }
    box.replaceChildren(el("div", null, msg));
    if (detail) box.append(el("details", null, el("summary", { text: t("ui.tech_details") }), el("pre", { text: detail })));
    box.hidden = false;
  }

  // \\server\share\... or //server/...: opening it makes Windows contact that computer, so the page
  // never opens one by itself (start URL, last movie) - only after the user's own action
  function isNetworkPath(p) {
    const s = String(p || "").trim().replace(/^["']+|["']+$/g, "").replace(/\//g, "\\");
    return s.startsWith("\\\\") && !/^\\\\\?\\[A-Za-z]:\\/.test(s);
  }
  function loadSelection(job) {
    const v = store.get(`ff.sel.${job}`, null);
    if (v && typeof v === "object" && !Array.isArray(v) && Array.isArray(v.ids)) return { key: v.key || null, ids: v.ids };
    return { key: null, ids: [] };          // nothing saved, or the old format without the report's identity
  }

  function probe(silent = false, explicit = !silent) {
    const run = (async () => {
      const path = $("#moviePath").value.trim();
      if (!path) { showMovieError(t("ui.enter_path")); return; }
      const btn = $("#btnProbe");
      busy(btn, true, t("ui.checking"));
      $("#dropZone").classList.add("busy");
      try {
        const data = await api("POST", "/api/probe", { path, network_ok: !!explicit });
        showMovieError(null);
        const changed = !S.movie || S.movie.job !== data.job;
        S.movie = data;
        $("#moviePath").value = data.path;
        store.set("ff.lastMovie", data.path);
        rememberRecent(data.path);
        if (changed) {
          const sel = loadSelection(data.job);
          S.selected = new Set(sel.ids);
          S.selKey = sel.key;
          S.report = null;
          S.subs.source = null;
          stopJobView("review"); stopJobView("edit");
          $("#resultCard").hidden = true;
          S.lastResult = null;
          S.resultOk = false;
          $("#outDir").value = data.output_dir || "";
        }
        setLocked(false);
        renderMovie();
        if (data.report) await loadReport(); else renderReport();
        renderReview();
        renderSubs();
        renderCreate();
        await attachJobs();
      } catch (e) {
        showMovieError(e.message, e.detail);
        if (!silent) toast(e.message, "err");
        if (!S.movie) setLocked(true);
      } finally {
        busy(btn, false);
        $("#dropZone").classList.remove("busy");
      }
    })();
    S.probing = run;
    run.finally(() => { if (S.probing === run) S.probing = null; });
    return run;
  }

  async function refreshMovie(quiet = true) {
    if (!S.movie) return;
    try {
      const data = await api("POST", "/api/probe", { path: S.movie.path });
      S.movie = data;
      renderMovie();
      if (data.report) await loadReport(); else { S.report = null; renderReport(); }
      renderReview();
      renderSubs();
      renderCreate();
    } catch (e) {
      if (!quiet) toast(e.message, "err");
    }
  }

  function rememberRecent(path) {
    const low = String(path).toLowerCase();
    const list = (store.get("ff.recent", []) || []).filter((p) => typeof p === "string" && p && p.toLowerCase() !== low);
    list.unshift(path);
    store.set("ff.recent", list.slice(0, 6));
    renderRecent();
  }
  function renderRecent() {
    const box = $("#recentBox");
    const cur = S.movie ? String(S.movie.path).toLowerCase() : "";
    const list = (store.get("ff.recent", []) || []).filter((p) => typeof p === "string" && p && p.toLowerCase() !== cur).slice(0, 4);
    box.hidden = !list.length;
    if (!list.length) { box.replaceChildren(); return; }
    box.replaceChildren(el("span", { class: "recent-lbl" }, icon("clock", 15), el("span", { text: t("ui.recent") })),
      ...list.map((p) => el("button", { type: "button", class: "chip-btn", title: p,
        onclick: () => { $("#moviePath").value = p; probe(false, true); } }, icon("film", 14), el("bdi", null, p.split(/[\\/]/).pop() || p))));
  }

  const fact = (k, v) => el("div", { class: "fact" }, el("div", { class: "k", text: k }), el("div", { class: "v" }, v));
  const tag = (on, key, cls = "") => (on ? el("span", { class: `tag ${cls}`.trim(), text: t(key) }) : "");

  function renderMovie() {
    const d = S.movie;
    const m = d.movie;
    $("#dropZone").classList.add("compact");
    const chips = el("div", { class: "chips" },
      el("span", { class: "chip accent" }, icon("clock", 14), ltr(m.duration_h)),
      m.resolution && el("span", { class: "chip" }, ltr(m.resolution)),
      m.codec && el("span", { class: "chip" }, ltr(m.codec + (m.bit_depth ? ` ${m.bit_depth}-bit` : ""))),
      m.hdr && el("span", { class: "chip hdr" }, ltr(m.hdr)),
      m.dv && el("span", { class: "chip dv" }, el("bdi", null, m.dv)),
      el("span", { class: "chip" }, ltr(m.size_h)),
      m.container && el("span", { class: "chip" }, ltr(m.container.toUpperCase())));
    const textSubs = m.subtitles.filter((s) => s.text).length;
    const imgSubs = m.subtitles.filter((s) => s.image).length;
    const facts = el("div", { class: "facts" },
      fact(t("ui.fact_picture"), ltr(m.video || "—")),
      fact(t("ui.fact_audio"), tn("ui.n_track", m.audio.length)),
      fact(t("ui.fact_subs"), m.subtitles.length
        ? (imgSubs ? t("ui.subs_text_img", { n: textSubs, m: imgSubs }) : t("ui.subs_text", { n: textSubs })) : t("ui.none")),
      fact(t("ui.fact_external"), d.sidecars.length ? tn("ui.n_file", d.sidecars.length) : t("ui.none")),
      fact(t("ui.fact_chapters"), m.chapters ? String(m.chapters) : t("ui.none")));
    const audioList = el("ol", null, ...m.audio.map((a) => el("li", null,
      el("span", { text: langName(a.language) }), " ",
      ltr(`${(a.codec || "").toUpperCase()}${a.profile ? " " + a.profile : ""} ${a.layout || (a.channels ? a.channels + "ch" : "")}`.trim(), "ltr muted"),
      a.title ? el("span", { class: "muted" }, " — ", el("bdi", null, a.title)) : "", tag(a.default, "ui.tag_default"))));
    const subList = el("ol", null, ...m.subtitles.map((s) => el("li", null,
      el("span", { text: langName(s.language) }), " ", ltr(s.codec, "ltr muted"),
      tag(s.image, "ui.tag_images"), tag(s.hearing_impaired, "ui.tag_sdh"), tag(s.forced, "ui.tag_forced"), tag(s.default, "ui.tag_default"),
      s.title ? el("span", { class: "muted" }, " — ", el("bdi", null, s.title)) : "")));
    const sideList = el("ol", null, ...d.sidecars.map((s) => el("li", null, el("bdi", null, s.label_ar || s.name),
      s.error ? tag(true, "ui.unreadable", "bad") : "")));
    const tracks = el("div", { class: "tracks" },
      el("details", null, el("summary", { text: t("ui.audio_tracks", { n: m.audio.length }) }), audioList),
      el("details", null, el("summary", { text: t("ui.embedded_subs", { n: m.subtitles.length }) }),
        m.subtitles.length ? subList : el("div", { class: "muted small", text: t("ui.no_embedded_subs") })));
    if (d.sidecars.length) tracks.append(el("details", { open: true }, el("summary", { text: t("ui.sidecar_files", { n: d.sidecars.length }) }), sideList));
    // what can be done with this file is shown BEFORE the paid review
    const sup = d.edit_support || {};
    const warns = (d.warnings_ar || []).map((w) => el("div", { class: `note ${w === sup.message_ar && sup.cut === false ? "err" : "warn"}`, text: w }));
    $("#movieCard").replaceChildren(
      el("div", { class: "movie-head" }, el("span", { class: "movie-ic" }, icon("film", 26)),
        el("div", { class: "movie-names" }, el("div", { class: "movie-title" }, el("bdi", null, m.title || m.name)),
          el("div", { class: "movie-file" }, ltr(d.path)))),
      chips, facts, tracks, ...warns);
    $("#movieCard").hidden = false;
    renderRecent();
  }

  // ================================================================== jobs
  const STAGE_PREFIX = { review: "rev.stage_", edit: "srv.edit_stage_" };
  function ring() {
    const val = svgEl("circle", { cx: 50, cy: 50, r: 43, class: "val", pathLength: 100, "stroke-dasharray": "0 100" });
    const svg = svgEl("svg", { viewBox: "0 0 100 100", "aria-hidden": "true" });
    svg.append(svgEl("circle", { cx: 50, cy: 50, r: 43, class: "trk" }), val);
    const pct = el("b", { class: "ring-pct" });
    const wrap = el("div", { class: "ring", role: "progressbar", "aria-valuemin": "0", "aria-valuemax": "100" }, svg, pct);
    return {
      wrap,
      set(frac, state) {
        const p = Math.round(frac * 100);
        const indet = state === "running" && frac < 0.005;
        val.setAttribute("stroke-dasharray", indet ? "22 100" : `${(frac * 100).toFixed(2)} 100`);
        if (state === "done") pct.replaceChildren(icon("check", 30));
        else pct.textContent = indet ? "" : `${p}%`;
        wrap.className = `ring ${state}${indet ? " indet" : ""}`;
        wrap.setAttribute("aria-valuenow", String(p));
      },
    };
  }
  // what is kept after a cancel or a lost job: honest per kind (only the review resumes where it stopped)
  class ProgressView {
    constructor(box, kind = "review") {
      this.box = box;
      this.kind = kind;
      this.last = null;
      this.ring = ring();
      this.msg = el("div", { class: "progress-msg", "aria-live": "polite" });
      this.times = el("div", { class: "progress-times" });
      this.stages = el("ul", { class: "stages" });
      this.note = el("div");
      this.pre = el("pre");
      this.logSummary = el("summary");
      this.log = el("details", { class: "log" }, this.logSummary, this.pre);
      box.replaceChildren(el("div", { class: "progress-box" },
        el("div", { class: "pv-top" }, this.ring.wrap, el("div", { class: "pv-info" }, this.msg, this.times)),
        this.stages, this.note, this.log));
      box.hidden = false;
    }
    update(info) {
      this.last = info;
      const state = info.state || "running";
      const frac = Math.max(0, Math.min(1, Number(info.fraction) || 0));
      const stateText = { done: t("ui.job_done"), error: t("ui.job_error"), cancelled: t("ui.job_cancelled") }[state];
      this.msg.textContent = (state === "running" ? info.message_ar : stateText) || info.message_ar || "…";
      this.ring.set(state === "done" ? 1 : frac, state);
      const times = [t("ui.elapsed", { time: fmtDur(info.elapsed) })];
      if (state === "running" && frac > 0.03 && info.elapsed > 20) {
        times.push(t("ui.remaining", { time: fmtDur(info.elapsed * (1 - frac) / frac) }));
      }
      this.times.replaceChildren(...times.map((x) => el("span", { text: x })));
      const stages = Array.isArray(info.stages) ? info.stages : [];
      const cur = stages.findIndex((s) => s[0] === info.stage);
      const prefix = STAGE_PREFIX[this.kind];
      this.stages.replaceChildren(...stages.map((s, i) => {
        let cls = "";
        if (state === "done" || (cur >= 0 && i < cur)) cls = "done";
        else if (i === cur) cls = state === "running" ? "current" : state === "error" ? "failed" : "";
        const name = prefix && has(prefix + s[0]) ? t(prefix + s[0]) : s[1];
        return el("li", { class: cls }, el("span", { class: "ic" }, cls === "done" ? icon("check", 12) : cls === "failed" ? "!" : ""), el("span", { text: name }));
      }));
      this.stages.hidden = !stages.length;
      if (state === "error") {
        const n = el("div", { class: "note err" }, el("div", null, el("b", { text: info.error_ar || t("ui.error_generic") })));
        if (info.error_detail) n.append(el("details", null, el("summary", { text: t("ui.tech_details_support") }), el("pre", { text: info.error_detail })));
        this.note.replaceChildren(n);
      } else if (state === "cancelled") {
        this.note.replaceChildren(el("div", { class: "note warn", text: t(this.kind === "edit" ? "ui.cancel_note_edit" : "ui.cancel_note_review") }));
      } else this.note.replaceChildren();
      const logs = info.logs || [];
      const atBottom = this.pre.scrollTop + this.pre.clientHeight >= this.pre.scrollHeight - 8;
      this.pre.textContent = logs.join("\n");
      this.logSummary.textContent = t("ui.log", { n: logs.length });
      if (atBottom) this.pre.scrollTop = this.pre.scrollHeight;
      if (this.kind === "review" || this.kind === "edit") setStepRing(this.kind, state === "running" ? frac : null);
    }
    relabel() { if (this.last) this.update(this.last); }
  }

  function stopJobView(kind) {
    clearTimeout(S.timers[kind]);
    S.jobs[kind] = null;
    const box = kind === "review" ? $("#reviewProgress") : $("#editProgress");
    box.hidden = true;
    S.views[kind] = null;
    setStepRing(kind, null);
    setJobButtons(kind, false);
  }

  function setJobButtons(kind, running) {
    if (kind === "review") { $("#btnReviewCancel").hidden = !running; }
    else $("#btnCreateCancel").hidden = !running;
    renderReview();          // a review and a copy of the same movie never run together:
    renderCreate();          // each one's start button waits for the other
  }

  function followJob(kind, id, initialInfo) {
    clearTimeout(S.timers[kind]);
    S.jobs[kind] = id;
    const box = kind === "review" ? $("#reviewProgress") : $("#editProgress");
    S.views[kind] = new ProgressView(box, kind);
    let failures = 0;
    const tick = async (info) => {
      if (S.jobs[kind] !== id) return;
      if (!info) {
        try {
          info = await api("GET", `/api/job/${id}`);
          failures = 0;
        } catch (e) {
          if (e.code === "token") { S.jobs[kind] = null; return; }
          if (e.status === 404) {
            S.views[kind].update({ state: "error", fraction: 0, elapsed: 0, stages: [],
              error_ar: t(kind === "edit" ? "ui.lost_note_edit" : "ui.lost_note_review") });
            S.jobs[kind] = null;
            setJobButtons(kind, false);
            return;
          }
          failures += 1;
          S.timers[kind] = setTimeout(() => tick(), Math.min(10000, 1500 * failures));
          return;
        }
      }
      if (S.jobs[kind] !== id) return;
      S.views[kind].update(info);
      const running = info.state === "running";
      setJobButtons(kind, running);
      if (running) S.timers[kind] = setTimeout(() => tick(), 1000);
      else { S.jobs[kind] = null; setJobButtons(kind, false); onJobFinished(kind, info); }
    };
    tick(initialInfo);
  }

  async function attachJobs() {
    const j = S.movie.jobs || {};
    for (const kind of ["review", "edit"]) {
      if (j[kind]) { followJob(kind, j[kind]); continue; }
      const last = j[`last_${kind}`];
      if (!last || S.jobs[kind]) continue;
      try {
        const info = await api("GET", `/api/job/${last}`);
        if (info.state === "error" || info.state === "cancelled") {
          S.views[kind] = new ProgressView(kind === "review" ? $("#reviewProgress") : $("#editProgress"), kind);
          S.views[kind].update(info);
        } else if (kind === "edit" && info.state === "done" && info.result) {
          S.views[kind] = new ProgressView($("#editProgress"), kind);
          S.views[kind].update(info);
          renderResult(info.result);
        }
      } catch { /* the job is gone */ }
    }
  }

  async function onJobFinished(kind, info) {
    if (kind === "review") {
      if (info.state === "done") {
        toast(t("ui.review_done"), "ok");
        await refreshMovie(true);
        if (S.step === 2) goStep(3);
      } else if (info.state === "error") {
        toast(info.error_ar || t("ui.review_failed"), "err");
        refreshMovie(true);
      } else if (info.state === "cancelled") {
        toast(t("ui.review_cancelled"), "", 4000);
        refreshMovie(true);
      }
    } else {
      if (info.state === "done" && info.result) {
        renderResult(info.result, true);
        const r = info.result;
        if ((r.uncovered || []).length) toast(t("ui.copy_uncovered_toast"), "err");
        else if (r.verify_ok === false || (r.warnings_ar || []).length) toast(t("ui.copy_notes_toast"), "", 8000);
        else toast(t("ui.copy_done_toast"), "ok");
        refreshMovie(true);
      } else if (info.state === "error") toast(info.error_ar || t("ui.copy_failed"), "err");
      else if (info.state === "cancelled") toast(t("ui.copy_cancelled"), "", 4000);
    }
  }

  async function cancelJob(kind) {
    const id = S.jobs[kind];
    if (!id) return;
    const btn = kind === "review" ? $("#btnReviewCancel") : $("#btnCreateCancel");
    busy(btn, true, t("ui.cancelling"));
    try { await api("POST", `/api/job/${id}/cancel`, {}); } catch (e) { toast(e.message, "err"); }
    finally { busy(btn, false); }
  }

  // ================================================================== 2. review
  const COST_HELP = { anthropic: "help.cost_api", claude_cli: "help.cost_cli" };
  function renderReview() {
    if (!S.settings) return;
    const d = S.movie;
    const engine = S.settings.settings.engine;
    const costBox = $("#reviewCost");
    const helpCost = $("#helpCost");
    const running = !!S.jobs.review;
    if (d && d.estimate && !d.estimate.error) {
      const e = d.estimate;
      const basisKey = e.sheets_count && e.cues_count ? "ui.cost_basis_both" : e.sheets_count ? "ui.cost_basis_sheets"
        : e.cues_count ? "ui.cost_basis_lines" : "";
      let basis = basisKey ? t(basisKey, { sheets: tn("ui.n_sheet", e.sheets_count), lines: tn("srv.n_line", e.cues_count) }) : "";
      if (basis && !e.exact) basis = t("ui.cost_basis_estimate", { basis });
      helpCost.hidden = !COST_HELP[engine];
      if (COST_HELP[engine]) helpCost.dataset.help = COST_HELP[engine].slice(5);
      if (engine === "anthropic" && e.usd_value !== null && e.usd_value !== undefined) {
        costBox.replaceChildren(
          el("div", { class: "cost-main" }, el("span", { class: "lbl", text: t("ui.cost_label") }),
            el("span", { class: "amount" }, ltr(`≈ ${fmtUsd(e.usd_value)}`)),
            e.usd_low && e.usd_high ? el("span", { class: "muted small" }, tnodes("ui.cost_range", { low: ltr(fmtUsd(e.usd_low)), high: ltr(fmtUsd(e.usd_high)) })) : ""),
          el("div", { class: "muted small" }, t("ui.cost_api_basis", { model: modelLabel(S.settings.settings) }), basis ? ` · ${basis}` : ""));
      } else if (engine === "claude_cli") {
        costBox.replaceChildren(el("div", { class: "cost-main" }, el("span", { class: "lbl", text: t("ui.cost_cli") })),
          e.usd_equivalent || basis ? el("div", { class: "muted small" },
            e.usd_equivalent ? tnodes("ui.cost_cli_value", { usd: ltr(fmtUsd(e.usd_equivalent)) }) : "",
            e.usd_equivalent && basis ? " · " : "", basis) : "");
      } else if (engine === "mock") {
        costBox.replaceChildren(el("div", { class: "cost-main" }, el("span", { text: t("ui.cost_mock") })));
      } else costBox.replaceChildren(el("span", { text: e.summary_ar || "" }));
      $("#costWrap").hidden = false;
    } else $("#costWrap").hidden = true;
    const unrev = S.report && S.report.report && (S.report.report.unreviewed || []).length;
    $("#btnRetryRefused").hidden = !unrev || running;
    $("#helpRetry").hidden = $("#btnRetryRefused").hidden;

    const st = $("#reviewState");
    const btn = $("#btnReview");
    let label = t("ui.review_start");
    st.hidden = true;
    if (d) {
      // the saved answers are reused only with the same model: say so honestly
      const info = d.review_info || {};
      const same = info.same_model !== false;
      const usd = d.estimate && d.estimate.usd_value && engine === "anthropic" ? fmtUsd(d.estimate.usd_value) : "";
      const extra = [];
      if (!same && info.previous_model) extra.push(" ", tnodes("ui.review_prev_model", { model: ltr(info.previous_model) }));
      if (!same && usd) extra.push(" ", tnodes("ui.review_cost_new", { usd: ltr(usd) }));
      if (d.review_state === "done") {
        const created = d.report && d.report.created ? d.report.created.replace("T", " ").slice(0, 16) : "";
        st.replaceChildren(...(created ? tnodes("ui.reviewed_on", { date: ltr(created) }) : [t("ui.reviewed")]), " ",
          same ? t("ui.review_same_model") : t("ui.review_model_changed"), ...extra);
        st.className = same ? "note ok" : "note warn";
        st.hidden = false;
        label = t("ui.review_again");
      } else if (d.review_state === "partial") {
        st.replaceChildren(same ? t("ui.review_partial") : t("ui.review_partial_other"), ...extra);
        st.className = "note warn";
        st.hidden = false;
        label = same ? t("ui.review_resume") : t("ui.review_start");
      }
    }
    if (running) label = t("ui.review_running");
    if (!btn.classList.contains("is-busy")) btn.replaceChildren(icon(running ? "eye" : "play", 18), el("span", { text: label }));
    const editing = !!S.jobs.edit;
    btn.disabled = !d || running || editing || tokenRefused;
    btn.title = editing ? t("ui.wait_for_copy") : "";
  }

  async function startReview(retryRefused = false) {
    if (!S.movie) return;
    const sup = S.movie.edit_support || {};
    if (!retryRefused && S.movie.review_state === "new" && sup.cut === false &&
        !window.confirm(t("ui.confirm_report_only", { message: sup.message_ar || t("ui.cannot_cut_file") }))) return;
    const btn = retryRefused ? $("#btnRetryRefused") : $("#btnReview");
    busy(btn, true, t("ui.starting"));
    try {
      const r = await api("POST", "/api/review/start", { path: S.movie.path, retry_refused: !!retryRefused });
      busy(btn, false);
      followJob("review", r.job_id);
    } catch (e) {
      busy(btn, false);
      toast(e.message, "err");
      renderReview();
    }
  }

  // ================================================================== 3. report
  async function loadReport() {
    if (!S.movie) return;
    try {
      S.report = await api("GET", `/api/report?job=${encodeURIComponent(S.movie.job)}`);
    } catch (e) {
      S.report = null;
      if (e.status !== 404) toast(e.message, "err");
    }
    renderReport();
  }

  const itemsOf = () => (S.report ? S.report.report.items || [] : []);
  const thumbUrl = (rel) => withToken(`/api/file?job=${encodeURIComponent(S.movie.job)}&rel=${encodeURIComponent(rel)}`);
  // labels in the current language (the report payload carries them too, in the language of its request)
  const GROUP_KEYS = { inappropriate: "rep.group_inappropriate", language: "rep.group_language", violence: "rep.group_violence", fyi: "rep.group_fyi" };
  const CAT_KEYS = { kissing: "rep.cat_kissing", nudity: "rep.cat_nudity", sexual: "rep.cat_sexual", suggestive: "rep.cat_suggestive",
    immodesty: "rep.cat_immodesty", language: "rep.cat_language", sexual_dialogue: "rep.cat_sexual_dialogue",
    violence: "rep.cat_violence", gore: "rep.cat_gore", substance: "rep.cat_substance", fyi: "rep.cat_fyi" };
  const SEV_KEYS = { mild: "rep.sev_mild", moderate: "rep.sev_moderate", severe: "rep.sev_severe" };
  const SRC_KEYS = { visual: "rep.src_visual", subtitle: "rep.src_subtitle", both: "rep.src_both" };
  const keyed = (keys, id, fallback) => (keys[id] && has(keys[id]) ? t(keys[id]) : (fallback || id || ""));
  const groupLabel = (g) => keyed(GROUP_KEYS, g, S.report && S.report.groups[g]);
  const catLabel = (c) => keyed(CAT_KEYS, c, S.report && S.report.categories[c] && S.report.categories[c].label);
  const sevLabel = (s) => keyed(SEV_KEYS, s, S.report && S.report.severities[s]);
  const srcLabel = (s) => keyed(SRC_KEYS, s, S.report && S.report.sources[s]);

  function renderReport() {
    const ready = !!(S.movie && S.report);
    $("#reportEmpty").hidden = ready || !S.movie;
    $("#reportBody").hidden = !ready;
    $("#btnPrint").disabled = !ready;
    if (!ready) { renderCreate(); return; }
    const p = S.report;
    const rep = p.report;
    // report ids are positional (I01.. by time): after a new review the same id can name another
    // scene, so ticks are kept only for the report they were made in
    const key = p.report_key || "";
    if (S.selKey !== key) {
      if (S.selected.size) toast(t("ui.selection_reset"), "", 12000);
      S.selected.clear();
      S.selKey = key;
    }
    const ids = new Set(itemsOf().map((i) => i.id));
    for (const id of [...S.selected]) if (!ids.has(id)) S.selected.delete(id);

    $("#reportSummary").textContent = rep.summary_ar || "";
    $("#reportSummary").hidden = !rep.summary_ar;
    const costs = rep.costs || {};
    const created = (rep.created || "").replace("T", " ").slice(0, 16);
    const meta = [];
    if (created) meta.push(el("span", { class: "chip" }, icon("clock", 14), ...tnodes("ui.report_date", { date: ltr(created) })));
    if (Number(costs.usd_estimate) > 0) meta.push(el("span", { class: "chip" }, ...tnodes("ui.report_cost_api", { usd: ltr(fmtUsd(costs.usd_estimate)) })));
    else if (Number(costs.usd_equivalent) > 0) meta.push(el("span", { class: "chip" }, ...tnodes("ui.report_cost_cli", { usd: ltr(fmtUsd(costs.usd_equivalent)) })));
    $("#reportMeta").replaceChildren(...meta);
    $("#reportMeta").hidden = !meta.length;
    $("#reportStats").replaceChildren(...Object.keys(p.groups).map((g) => {
      const st = p.stats[g] || { count: 0, duration: 0 };
      return el("div", { class: `stat-card g-${g}` },
        el("span", { class: "si" }, icon(GROUP_ICON[g] || "info", 22)),
        el("div", { class: "k", text: groupLabel(g) }),
        el("div", { class: "v", text: String(st.count) }),
        el("div", { class: "d", text: g === "fyi" ? t("ui.fyi_only") : st.count ? t("ui.duration_v", { d: fmtDur(st.duration) }) : t("ui.nothing") }));
    }));

    const warn = $("#reportWarnings");
    warn.replaceChildren();
    const unrev = rep.unreviewed || [];
    const notes = rep.warnings_ar || [];
    if (unrev.length || notes.length) {
      const n = el("div", { class: "note warn" });
      if (unrev.length) {
        n.append(el("b", { text: t("ui.unreviewed_title", { n: unrev.length }) }),
          el("ul", null, ...unrev.map((u) => el("li", null, ...tnodes("ui.unreviewed_item", {
            from: ltr(hms(u.start, "floor")), to: ltr(hms(u.end, "ceil")), reason: u.reason_ar || t("ui.unreviewed_reason") })))));
      }
      if (notes.length) n.append(el("b", { text: t("ui.notes") }), el("ul", null, ...notes.map((w) => el("li", { dir: "auto", text: w }))));
      warn.append(n);
    }

    const groups = $("#reportGroups");
    const wasOpen = new Map($$("details.group", groups).map((x) => [x.dataset.g, x.open]));
    groups.replaceChildren();
    const items = itemsOf();
    for (const g of Object.keys(p.groups)) {
      const sel = items.filter((i) => i.group === g && !i.false_positive).sort((a, b) => a.start - b.start);
      const st = p.stats[g] || { count: 0, duration: 0 };
      const count = sel.length ? tn(g === "language" ? "rep.n_place" : "rep.n_scene", sel.length) : "";
      const meta2 = !sel.length ? t("ui.nothing") : g === "fyi" ? t("ui.group_fyi_meta", { count })
        : t("rep.group_count_duration", { count, duration: fmtDur(st.duration) });
      groups.append(groupBlock(g, groupLabel(g), sel, meta2, wasOpen.has(g) ? wasOpen.get(g) : true));
    }
    const fps = items.filter((i) => i.false_positive).sort((a, b) => a.start - b.start);
    if (fps.length) groups.append(groupBlock("fp", t("ui.fp_group"), fps, t("ui.fp_meta", { n: fps.length }), !!wasOpen.get("fp")));
    updateSelection();
  }

  function groupBlock(g, label, items, meta, open) {
    const all = el("input", { type: "checkbox", "aria-label": t("ui.select_all_of", { group: label }), title: t("ui.select_all") });
    all.dataset.group = g;
    const block = el("details", { class: `group g-${g}`, open: open && items.length > 0, dataset: { g } },
      el("summary", null, el("span", { class: "gi" }, icon(GROUP_ICON[g] || "info", 18)),
        el("span", { class: "gname", text: label }), el("span", { class: "gmeta", text: meta })));
    all.addEventListener("change", () => {
      for (const it of items) all.checked ? S.selected.add(it.id) : S.selected.delete(it.id);
      updateSelection();
    });
    if (!items.length) { block.append(el("div", { class: "empty", text: t("rep.group_empty") })); return block; }
    const head = el("tr", null, el("th", { class: "c", "data-label": t("ui.select_all") }, all), el("th", { text: "#" }),
      el("th", { text: t("rep.col_picture") }), el("th", { text: t("rep.col_from") }), el("th", { text: t("rep.col_to") }),
      el("th", { text: t("rep.col_duration") }), el("th", { text: t("rep.col_severity") }), el("th", { text: t("rep.col_description") }));
    const body = el("tbody", null, ...items.map(itemRow));
    block.append(el("div", { class: "tw" }, el("table", { class: "items" }, el("thead", null, head), body)));
    return block;
  }

  function itemRow(it) {
    const cb = el("input", { type: "checkbox", "aria-label": t("ui.remove_item", { id: it.id }) });
    cb.dataset.id = it.id;
    cb.checked = S.selected.has(it.id);
    cb.addEventListener("change", () => { cb.checked ? S.selected.add(it.id) : S.selected.delete(it.id); updateSelection(); });
    const thumbs = (it.thumbs || []).slice(0, 2);
    const thumbCell = thumbs.length
      ? el("div", { class: "thumbs" }, ...thumbs.map((rel) => el("button", { type: "button", title: t("ui.zoom"), onclick: () => openLightbox(it) },
        el("img", { src: thumbUrl(rel), alt: t("ui.shot_at", { time: hms(it.start, "floor") }), loading: "lazy" }))))
      : el("div", { class: "noimg", text: t("ui.no_picture") });
    const bits = [el("span", { class: "cat-tag" }, icon(CAT_ICON[it.category] || "info", 14), el("span", { text: catLabel(it.category) }))];
    if (srcLabel(it.source)) bits.push(el("span", { class: "src", text: srcLabel(it.source) }));
    if (it.verified) bits.push(el("span", { class: "badge-v" }, icon("check", 13), el("span", { text: t("ui.verified") })));
    else if (it.needs_closer_look) bits.push(el("span", { class: "badge-n", text: t("ui.needs_look") }));
    const desc = el("div", { class: "desc" }, el("div", { class: "cat" }, ...bits));
    if (it.title_ar) desc.append(el("div", { class: "title", dir: "auto", text: it.title_ar }));      // the report's own language
    if (it.description_ar) desc.append(el("div", { dir: "auto", text: it.description_ar }));
    for (const q of (it.quotes || []).slice(0, 3)) desc.append(el("div", { class: "q", dir: "auto", text: `“${q}”` }));
    if (it.false_positive && it.false_positive_reason_ar) desc.append(el("div", { class: "muted small", text: t("ui.fp_reason", { reason: it.false_positive_reason_ar }) }));
    const row = el("tr", { class: `g-${it.group}${it.false_positive ? " fp" : ""}` },
      el("td", { class: "c" }, cb), el("td", { class: "id", text: it.id }), el("td", { class: "thumb" }, thumbCell),
      el("td", { class: "t", title: hmsMs(it.start), "data-label": t("rep.col_from") }, ltr(hms(it.start, "floor"))),
      el("td", { class: "t", title: hmsMs(it.end), "data-label": t("rep.col_to") }, ltr(hms(it.end, "ceil"))),
      el("td", { class: "t", "data-label": t("rep.col_duration") }, ltr(fmtDur(it.end - it.start))),
      el("td", { class: "sv" }, el("span", { class: `sev ${it.severity}`, text: sevLabel(it.severity) })),
      el("td", { class: "ds" }, desc));
    row.dataset.id = it.id;
    return row;
  }

  function selectedItems() { return itemsOf().filter((i) => S.selected.has(i.id)); }

  function updateSelection() {
    $$("#reportGroups input[data-id]").forEach((cb) => {
      cb.checked = S.selected.has(cb.dataset.id);
      cb.closest("tr").classList.toggle("sel", cb.checked);
    });
    $$("#reportGroups input[data-group]").forEach((all) => {
      const boxes = $$("input[data-id]", all.closest("details"));
      const n = boxes.filter((b) => b.checked).length;
      all.checked = boxes.length > 0 && n === boxes.length;
      all.indeterminate = n > 0 && n < boxes.length;
    });
    const sel = selectedItems();
    $("#selCount").textContent = sel.length
      ? t("ui.sel_count", { scenes: tn("rep.n_scene", sel.length), d: fmtDur(unionDuration(sel)) })
      : t("ui.sel_nothing");
    $("#selCount").classList.toggle("on", sel.length > 0);
    if (S.movie) store.set(`ff.sel.${S.movie.job}`, { key: S.selKey, ids: [...S.selected] });
    renderCreate();
  }

  // "Inappropriate 2, Language and talk 1, Violence 1": what the ticks will cut, per group
  function groupBreakdown(items) {
    const groups = (S.report && S.report.groups) || {};
    const n = {};
    for (const it of items) n[it.group] = (n[it.group] || 0) + 1;
    return Object.keys(groups).filter((g) => n[g]).map((g) => t("ui.group_n", { group: groupLabel(g), n: n[g] }))
      .concat(Object.keys(n).filter((g) => !(g in groups)).map((g) => t("ui.group_n", { group: g, n: n[g] })))
      .join(t("fmt.list_sep"));
  }

  function selectGroups(groups) {
    let n = 0;
    for (const it of itemsOf()) {
      if (groups.includes(it.group) && !it.false_positive && !S.selected.has(it.id)) { S.selected.add(it.id); n += 1; }
    }
    updateSelection();
    const total = itemsOf().filter((i) => groups.includes(i.group) && !i.false_positive).length;
    toast(total ? t("ui.selected_n", { scenes: tn("rep.n_scene", total) }) : t("ui.no_scenes_in_cat"), total ? "ok" : "", 2500);
    return n;
  }

  function openLightbox(it) {
    $("#lbTitle").replaceChildren(...tnodes("ui.lb_title", { id: it.id, cat: catLabel(it.category),
      from: ltr(hms(it.start, "floor")), to: ltr(hms(it.end, "ceil")) }));
    $("#lbImgs").replaceChildren(...(it.thumbs || []).map((rel) => el("img", { src: thumbUrl(rel), alt: "" })));
    $("#lbText").textContent = [it.title_ar, it.description_ar].filter(Boolean).join(" — ");
    $("#lbText").dir = "auto";
    $("#lightbox").showModal();
  }

  // ================================================================== 4. subtitles
  const EXT = "__ext__";
  function currentSource() {
    const id = $("#srcTrack").value;
    return (S.movie && S.movie.subtitle_sources || []).find((s) => s.id === id) || null;
  }

  function renderSubs() {
    const d = S.movie;
    if (!d) return;
    const sel = $("#srcTrack");
    const sources = d.subtitle_sources || [];
    const opts = sources.map((s) => el("option", { value: s.id, text: s.label_ar || s.id }));
    if (!sources.length) opts.push(el("option", { value: "", disabled: true, text: t("ui.no_text_subs_option") }));
    opts.push(el("option", { value: EXT, text: t("ui.external_srt") }));
    sel.replaceChildren(...opts);
    const want = S.subs.source && sources.some((s) => s.id === S.subs.source) ? S.subs.source : (sources[0] ? sources[0].id : "");
    sel.value = want;
    S.subs.lastSource = sel.value;
    const note = $("#srcNote");
    if (d.image_only_subs) {
      note.textContent = t("ui.image_subs_note");
      note.hidden = false;
    } else if (!sources.length) {
      note.textContent = t("ui.no_text_subs_note");
      note.hidden = false;
    } else note.hidden = true;
    $("#keepExtWrap").hidden = !(d.sidecars || []).some((s) => s.srt);
    const tre = d.translate_estimate;
    const engine = S.settings ? S.settings.settings.engine : "anthropic";
    const cost = $("#trCost");
    if (tre && engine === "anthropic") cost.replaceChildren(...tnodes("ui.tr_cost", { usd: ltr(fmtUsd(tre.usd)), lines: tn("srv.n_line", tre.cues) }));
    else if (engine === "claude_cli") cost.textContent = t("ui.tr_cost_cli");
    else cost.textContent = "";
    syncSubsUi();
  }

  function syncSubsUi() {
    const on = $("#optTranslate").checked;
    $("#blkTranslate").classList.toggle("on", on);
    $("#blkFamily").classList.toggle("on", $("#optFamilyOnly").checked);
    for (const id of ["targetLang", "targetFree", "optFamilySafe"]) byId(id).disabled = !on;
    $("#translateOpts").classList.toggle("off", !on);
    renderCreate();
  }

  async function addExternalSub(path) {
    try {
      const r = await api("POST", "/api/subs/external", { movie: S.movie.path, path });
      const src = r.source;
      const list = S.movie.subtitle_sources || (S.movie.subtitle_sources = []);
      const i = list.findIndex((s) => s.id === src.id);
      if (i >= 0) list[i] = src; else list.push(src);
      S.subs.source = src.id;
      renderSubs();
      toast(t("ui.sub_added", { name: src.label_ar || String(path).split(/[\\/]/).pop() }), "ok", 4000);
      return true;
    } catch (e) {
      toast(e.message, "err");
      return false;
    }
  }

  async function onSourceChange() {
    const sel = $("#srcTrack");
    if (sel.value !== EXT) { S.subs.source = sel.value; S.subs.lastSource = sel.value; renderCreate(); return; }
    const path = await browse("srt", movieFolder());
    if (!path || !(await addExternalSub(path))) sel.value = S.subs.lastSource || "";
  }

  function subsChoice() {
    const src = currentSource();
    const free = $("#targetFree").value.trim();
    const code = $("#targetLang").value;
    const lang = targetList().find((l) => l.code === code);
    return {
      translate: $("#optTranslate").checked,
      family: $("#optFamilyOnly").checked,
      familySafe: $("#optFamilySafe").checked,
      source: src,
      target: free || code || "ar",
      targetName: free || (lang ? lang.name_ar : code),
      keepExt: $("#optKeepExt").checked,
    };
  }

  // ================================================================== 5. new copy
  let outNameTimer = null;
  function refreshOutName() {
    clearTimeout(outNameTimer);
    outNameTimer = setTimeout(async () => {
      if (!S.movie) return;
      try {
        const r = await api("POST", "/api/output-name", { path: S.movie.path, output_dir: $("#outDir").value.trim() });
        S.movie.default_output = r.output;
        S.movie.output_dir_exists = r.folder_exists;
        renderCreate();
      } catch (e) {
        $("#outName").textContent = e.message;
      }
    }, 350);
  }

  function renderCreate() {
    const d = S.movie;
    if (!d) { renderStepper(); return; }
    const sel = selectedItems();
    const sub = subsChoice();
    const li = (ic, k, v) => el("li", null, el("span", { class: "ic" }, icon(ic)), el("div", null, el("div", { class: "k", text: k }), el("div", { class: "v" }, v)));
    const srcName = sub.source ? sub.source.label_ar : t("ui.chosen_subs");
    let subText;
    if (sub.translate) subText = t(sub.familySafe ? "ui.sum_translate_family" : "ui.sum_translate", { src: srcName, lang: sub.targetName });
    else if (sub.family) subText = t("ui.sum_family", { src: srcName });
    else subText = t(sel.length ? "ui.sum_subs_keep_cut" : "ui.sum_subs_keep");
    const m = d.movie;
    const outName = (d.default_output || "").split(/[\\/]/).pop();
    const by = sel.length ? groupBreakdown(sel) : "";
    $("#createSummary").replaceChildren(
      li("cut", t("ui.sum_cut"), sel.length
        ? t(by ? "ui.sum_cut_v" : "ui.sum_cut_v_plain", { scenes: tn("rep.n_scene", sel.length), groups: by, d: fmtDur(unionDuration(sel)) })
        : t("ui.sum_cut_none")),
      li("subs", t("ui.sum_subs"), subText),
      li("film", t("ui.sum_quality"), el("span", null, ...tnodes("ui.sum_quality_v", { video: ltr(m.video || m.resolution || "—"), n: m.audio.length }))),
      li("folder", t("ui.sum_save"), el("span", null, ...tnodes("ui.sum_save_v", { name: ltr(outName || "—") }))));
    $("#outName").replaceChildren(...tnodes("ui.out_name", { name: ltr(d.default_output || "—") }));
    const nothing = !sel.length && !sub.translate && !sub.family;
    const needSource = (sub.translate || sub.family) && !sub.source;
    const running = !!S.jobs.edit;
    const reviewing = !!S.jobs.review;                 // one job per movie at a time
    const sup = d.edit_support || {};
    const blocked = (sel.length && sup.cut === false) || sup.copy === false;
    const btn = $("#btnCreate");
    btn.disabled = nothing || needSource || running || reviewing || blocked || tokenRefused;
    if (!btn.classList.contains("is-busy")) btn.replaceChildren(icon("shield", 19), el("span", { text: running ? t("ui.create_running") : t("ui.create_start") }));
    $("#createHint").textContent = running ? "" : reviewing ? t("ui.hint_reviewing")
      : blocked ? (sup.message_ar || t("ui.hint_blocked"))
      : nothing ? t("ui.hint_nothing")
      : needSource ? t("ui.hint_source") : "";
    renderStepper();
  }

  async function startEdit() {
    const d = S.movie;
    if (!d) return;
    const sub = subsChoice();
    const body = {
      path: d.path,
      item_ids: selectedItems().map((i) => i.id),
      report_key: S.report ? S.report.report_key : null,     // the server refuses ids of another report
      translate: {
        enabled: sub.translate,
        source_track: sub.source ? sub.source.id : null,
        source_path: sub.source && sub.source.user_picked ? sub.source.original_path : null,
        target_lang: sub.target,
        family_safe: sub.familySafe,
      },
      family_subs: sub.family && !sub.translate,
      keep_original_subs: sub.keepExt,
      output_dir: $("#outDir").value.trim(),
    };
    const btn = $("#btnCreate");
    busy(btn, true, t("ui.starting"));
    try {
      const r = await api("POST", "/api/edit/start", body);
      busy(btn, false);
      $("#resultCard").hidden = true;
      S.lastResult = null;
      S.resultOk = false;
      followJob("edit", r.job_id);
      const s = S.settings && S.settings.settings;
      if (sub.translate && s && (s.target_language !== sub.target || s.family_subs !== sub.familySafe)) {
        api("POST", "/api/settings", { target_language: sub.target, family_subs: sub.familySafe })
          .then((p) => { S.settings = p; }).catch(() => {});      // remembered for next time
      }
    } catch (e) {
      busy(btn, false);
      toast(e.message, "err");
      if (e.status === 409 && /report_key/.test(e.detail || "")) await refreshMovie(true);   // show the new report
      renderCreate();
    }
  }

  function renderResult(res, live = false) {
    S.lastResult = res;
    const card = $("#resultCard");
    const uncovered = res.uncovered_items || [];
    const good = res.verify_ok !== false && !(res.warnings_ar || []).length && !uncovered.length;
    const facts = el("div", { class: "facts" },
      fact(t("ui.res_size"), ltr(res.size_h)),
      fact(t("ui.res_new_duration"), ltr(res.duration_h)),
      fact(t("ui.res_orig_duration"), ltr(res.source_duration_h)),
      fact(t("ui.res_removed"), res.mode !== "cut" ? t("ui.nothing") : ltr(res.removed_h)),
      fact(t("ui.res_audio"), String(res.audio_tracks)),
      fact(t("ui.res_subs"), String(res.subtitle_tracks)));
    const kids = [
      el("div", { class: "res-head" }, el("span", { class: "res-ic" }, icon(uncovered.length ? "x" : good ? "shield" : "info", 26)),
        el("h3", { text: uncovered.length ? t("ui.res_uncovered_title") : good ? t("ui.res_good_title") : t("ui.res_warn_title") })),
      el("div", { class: "path", dir: "ltr" }, res.output),
      el("div", { class: "row" },
        el("button", { type: "button", class: "btn primary", onclick: () => openFolder(res.output) }, icon("folder", 17), el("span", { text: t("ui.open_folder") })),
        el("button", { type: "button", class: "btn", onclick: () => copyText(res.output) }, icon("copy", 17), el("span", { text: t("ui.copy_path") }))),
      facts,
    ];
    if (uncovered.length) {         // a ticked scene still in the copy is never shown as a success
      kids.splice(1, 0, el("div", { class: "note err" },
        el("b", { text: t("ui.res_uncovered_list") }),
        el("ul", null, ...uncovered.map((u) => el("li", null, ...tnodes(u.title_ar ? "ui.res_unc_item_t" : "ui.res_unc_item", {
          id: u.id, title: u.title_ar || "", from: ltr(u.start_h || hms(u.start, "floor")), to: ltr(u.end_h || hms(u.end, "ceil")) }))))));
    }
    if ((res.splices || []).length) {
      const box = el("div", { class: "res-block" }, el("div", { class: "lbl", text: t("ui.splices_title", { n: res.splices.length }) }));
      if (res.verify_summary_ar) box.append(el("div", { class: "small muted", text: res.verify_summary_ar }));
      box.append(el("div", { class: "splices" }, ...res.splices.map((s) => {
        let why = "";
        if (!s.ok) {
          const bits = [];
          if (s.leaked_frames) bits.push(t("ui.leaked_frames", { n: s.leaked_frames }));
          if (s.resume_ok === false) bits.push(t("ui.splice_resume"));
          if (s.end_ok === false) bits.push(t("ui.splice_end"));
          if (s.decode_errors) bits.push(t("ui.splice_decode"));
          why = t("ui.splice_why", { what: bits.join(t("fmt.list_sep")) || t("ui.splice_needs_check") });
        }
        return el("div", { class: "splice", title: s.label || "" },
          el("span", { class: s.ok ? "okm" : "bad" }, icon(s.ok ? "check" : "x", 14)),
          el("span", null, s.kind === "splice" || !s.kind_ar ? t("ui.splice_n", { n: s.n }) : s.kind_ar,
            s.time_h ? " — " : "", s.time_h ? ltr(s.time_h) : "", why ? ` ${why}` : ""));
      })));
      if (res.splice_sheet && res.job) {
        const url = withToken(`/api/file?job=${encodeURIComponent(res.job)}&rel=${encodeURIComponent(res.splice_sheet)}`);
        box.append(el("details", null, el("summary", { text: t("ui.splice_sheet") }),
          el("a", { href: url, target: "_blank", rel: "noopener" }, el("img", { src: url, alt: t("ui.splice_sheet_alt"), loading: "lazy", class: "splice-sheet" }))));
      }
      kids.push(box);
    }
    if ((res.removals || []).length) {
      const rows = res.removals.map((r) => el("li", null,
        ...tnodes(r.end_hms ? "ui.removal_item" : "ui.removal_item_end", { label: r.label || t("ui.removal_part"),
          from: ltr(r.start_hms || ""), to: ltr(r.end_hms || "") }),
        r.seconds ? ` (${fmtDur(r.seconds)})` : "",
        (r.v_kind_ar || r.r_kind_ar) ? el("span", { class: "muted small" }, " — ", t("ui.removal_kinds", { v: r.v_kind_ar || "—", r: r.r_kind_ar || "—" })) : ""));
      kids.push(el("details", null, el("summary", { text: t("ui.removals", { n: res.removals.length }) }), el("ol", { class: "small" }, ...rows)));
    }
    if ((res.checks || []).length) {
      kids.push(el("div", { class: "chips" }, ...res.checks.map((c) => el("span", { class: `chip ${c.ok ? "ok" : "bad"}` },
        icon(c.ok ? "check" : "x", 13), el("span", { text: c.label }), c.detail ? ltr(c.detail) : ""))));
    }
    if ((res.subtitle_actions_ar || []).length || (res.sidecar_files || []).length) {
      const box = el("div", { class: "res-block" }, el("div", { class: "lbl", text: t("ui.sum_subs") }));
      if ((res.subtitle_actions_ar || []).length) box.append(el("ul", { class: "small" }, ...res.subtitle_actions_ar.map((a) => el("li", { text: a }))));
      for (const f of res.sidecar_files || []) box.append(el("div", { class: "small" }, ...tnodes("ui.sidecar_srt", { file: ltr(f, "ltr mono") })));
      kids.push(box);
    }
    if ((res.changes || []).length) {
      const rows = res.changes.map((c) => el("tr", null,
        el("td", { class: "before", text: c.before || "" }),
        el("td", { class: "after", text: c.action === "drop" ? t("ui.line_dropped") : (c.after || "") })));
      kids.push(el("details", null, el("summary", { text: t("ui.changes", { n: res.changes_total || res.changes.length }) }),
        el("div", { class: "changes" }, el("table", null, el("thead", null, el("tr", null, el("th", { text: t("ui.before") }), el("th", { text: t("ui.after") }))), el("tbody", null, ...rows)))));
    }
    for (const w of res.warnings_ar || []) kids.push(el("div", { class: "note warn", text: w }));
    card.className = `result-card${uncovered.length ? " bad" : good ? "" : " warn"}`;
    card.replaceChildren(...kids);
    card.hidden = false;
    S.resultOk = !uncovered.length;
    renderStepper();
    if (live && good) confetti();
  }

  async function openFolder(path) {
    try { await api("POST", "/api/open-folder", { path }); } catch (e) { toast(e.message, "err"); }
  }
  async function copyText(text) {
    try { await navigator.clipboard.writeText(text); toast(t("ui.copied"), "ok", 2500); }
    catch { toast(t("ui.copy_failed_clip"), "err"); }
  }

  // a short celebration when the family copy is ready (pure canvas, respects reduced motion)
  function confetti() {
    try { if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) return; } catch { /* old engine */ }
    const c = el("canvas", { class: "confetti", "aria-hidden": "true" });
    document.body.append(c);
    const dpr = window.devicePixelRatio || 1, W = window.innerWidth, H = window.innerHeight;
    c.width = W * dpr; c.height = H * dpr;
    const g = c.getContext("2d");
    if (!g) { c.remove(); return; }
    g.scale(dpr, dpr);
    const colors = ["#0b7a72", "#0a9c94", "#2bb3a3", "#f6c344", "#ff7a59", "#7c5cff", "#ffffff", "#065f5a"];
    const parts = Array.from({ length: 160 }, (_, i) => {
      const side = i % 2 === 0;
      return { x: side ? -10 : W + 10, y: H * (0.5 + Math.random() * 0.3), vx: (side ? 1 : -1) * (4 + Math.random() * 8),
        vy: -(8 + Math.random() * 9), r: Math.random() * Math.PI, vr: (Math.random() - 0.5) * 0.35,
        w: 6 + Math.random() * 6, h: 9 + Math.random() * 7, c: colors[i % colors.length] };
    });
    const t0 = performance.now(), DUR = 2800;
    const frame = (now) => {
      const k = (now - t0) / DUR;
      g.clearRect(0, 0, W, H);
      g.globalAlpha = Math.max(0, Math.min(1, (1 - k) / 0.3));
      for (const p of parts) {
        p.vy += 0.3; p.vx *= 0.99; p.x += p.vx; p.y += p.vy; p.r += p.vr;
        g.save(); g.translate(p.x, p.y); g.rotate(p.r); g.fillStyle = p.c;
        g.fillRect(-p.w / 2, -p.h / 2, p.w, p.h * (0.35 + Math.abs(Math.cos(p.r * 2)) * 0.65));
        g.restore();
      }
      if (k < 1) requestAnimationFrame(frame); else c.remove();
    };
    requestAnimationFrame(frame);
  }

  // ================================================================== requirements (ffmpeg, Claude Code, WebView2)
  const DEP_LABEL = { ffmpeg: "ffmpeg", claude_cli: "Claude Code", webview2: "WebView2" };
  const depRunning = (j) => !!j && ["starting", "running", "elsewhere"].includes(j.state);
  async function loadDeps(auto = false) {
    if (!TOKEN || tokenRefused) return;
    try {
      S.deps = await api("GET", "/api/deps");
      S.depsError = "";
    } catch (e) {
      if (e.code === "token") return;
      S.depsError = e.message;
    }
    renderDepsAll();
    const ff = S.deps && S.deps.ffmpeg;
    // automatic by design: a missing ffmpeg is downloaded at once (docs/I18N.md section 4)
    if (auto && ff && !ff.ok && !S.depJobs.ffmpeg) installDep("ffmpeg");
  }
  async function installDep(name) {
    if (depRunning(S.depJobs[name])) return;
    clearTimeout(S.timers[`depHide_${name}`]);
    S.depJobs[name] = { state: "starting", fraction: 0 };
    renderDepsAll();
    try {
      const r = await api("POST", "/api/deps/install", { name });
      followDep(name, r.job_id);
    } catch (e) {
      if (e.message === t("deps.busy")) {          // already being installed (another window): wait for it
        S.depJobs[name] = { state: "elsewhere", fraction: 0, message_ar: e.message };
        pollElsewhere(name);
      } else S.depJobs[name] = { state: "error", error_ar: e.message };
      renderDepsAll();
    }
  }
  function pollElsewhere(name) {
    clearTimeout(S.timers[`dep_${name}`]);
    S.timers[`dep_${name}`] = setTimeout(async () => {
      await loadDeps(false);
      const d = S.deps && S.deps[name];
      if (d && d.ok) depFinished(name, { state: "done", fraction: 1, message_ar: "" });
      else if (S.depJobs[name] && S.depJobs[name].state === "elsewhere") pollElsewhere(name);
    }, 4000);
  }
  function followDep(name, id) {
    let failures = 0;
    const tick = async () => {
      let info;
      try {
        info = await api("GET", `/api/job/${id}`);
        failures = 0;
      } catch (e) {
        if (e.code === "token") return;
        if (e.status === 404) { S.depJobs[name] = { state: "error", error_ar: e.message }; renderDepsAll(); return; }
        failures += 1;
        S.timers[`dep_${name}`] = setTimeout(tick, Math.min(10000, 1500 * failures));
        return;
      }
      if (info.state === "error" && info.error_ar && info.error_ar === t("deps.busy")) {
        S.depJobs[name] = { state: "elsewhere", fraction: 0, message_ar: info.error_ar };   // another window installs it
        renderDepsAll();
        pollElsewhere(name);
        return;
      }
      S.depJobs[name] = info;
      renderDepsAll();
      if (info.state === "running") S.timers[`dep_${name}`] = setTimeout(tick, 700);
      else depFinished(name, info);
    };
    tick();
  }
  async function depFinished(name, info) {
    S.depJobs[name] = info;
    renderDepsAll();
    if (info.state !== "done") return;
    toast(info.message_ar || t("ui.dep_done"), "ok");
    S.timers[`depHide_${name}`] = setTimeout(() => {
      if (S.depJobs[name] === info) { delete S.depJobs[name]; renderDepsAll(); }
    }, 6000);
    await loadSettings();
    await loadDeps(false);
    if (name === "ffmpeg" && !S.movie && $("#moviePath").value.trim() && !$("#movieError").hidden &&
        !isNetworkPath($("#moviePath").value)) probe(true);        // the movie that could not be read before
    if (name === "claude_cli") checkEngine(true);
  }
  function renderDepsAll() { renderDeps(); renderDepBanner(); renderCliStatus(); }

  let depRing = null;
  function renderDepBanner() {
    const b = $("#depsBanner");
    const name = ["ffmpeg", "claude_cli"].find((n) => S.depJobs[n]);
    if (!name) { b.hidden = true; return; }
    const j = S.depJobs[name];
    const st = j.state === "starting" || j.state === "elsewhere" ? "running" : (j.state || "running");
    const frac = Math.max(0, Math.min(1, Number(j.fraction) || 0));
    if (!depRing) depRing = ring();
    depRing.set(st === "done" ? 1 : frac, st);
    const failed = st === "error" || st === "cancelled";
    const title = st === "done" ? (j.message_ar || t("ui.dep_done"))
      : failed ? t("ui.dep_failed_title", { name: DEP_LABEL[name] })
      : t(name === "ffmpeg" ? "ui.dep_ffmpeg_title" : "ui.dep_cli_title");
    const sub = failed ? (j.error_ar || j.message_ar || "") : st === "running"
      ? [j.message_ar, name === "ffmpeg" ? t("ui.dep_ffmpeg_sub") : ""].filter(Boolean).join(" · ") : "";
    const actions = el("div", { class: "dep-actions" });
    if (failed) {
      actions.append(el("button", { type: "button", class: "btn small primary", onclick: () => installDep(name) }, icon("refresh", 15), el("span", { text: t("ui.retry") })),
        el("button", { type: "button", class: "btn small", onclick: () => openSettings("setReqs") }, el("span", { text: t("ui.open_settings") })));
    }
    if (st === "done" || failed) {
      actions.append(el("button", { type: "button", class: "icon-x", title: t("fmt.close"), "aria-label": t("fmt.close"),
        onclick: () => { delete S.depJobs[name]; renderDepsAll(); } }, icon("x", 16)));
    }
    b.className = `dep-banner ${st}`;
    b.replaceChildren(depRing.wrap, el("div", { class: "dep-text" }, el("b", { text: title }), sub ? el("div", { class: "small", text: sub }) : ""), actions);
    b.hidden = false;
  }

  function renderDeps() {
    const box = $("#reqList");
    if (!S.deps) {
      box.replaceChildren(S.depsError ? el("div", { class: "note err", text: S.depsError })
        : el("div", { class: "muted small loading-line" }, el("span", { class: "spin" }), el("span", { text: t("ui.dep_checking") })));
      return;
    }
    const engine = S.settings ? S.settings.settings.engine : "";
    box.replaceChildren(...["ffmpeg", "claude_cli", "webview2"].map((name) => depRow(name, S.deps[name] || {}, engine)));
  }
  function depRow(name, d, engine) {
    const job = S.depJobs[name];
    const running = depRunning(job);
    const ok = !!d.ok;
    const optional = name === "claude_cli" && engine !== "claude_cli";
    const info = el("div", { class: "req-info" },
      el("div", { class: "req-name" }, el("span", { text: DEP_LABEL[name] }), d.version ? ltr(d.version, "ltr req-ver") : "",
        el("span", { class: `req-state ${ok ? "ok" : optional ? "opt" : "bad"}`, text: ok ? t("ui.dep_ok") : t("ui.dep_missing") })),
      d.path ? el("div", { class: "req-path" }, ltr(d.path, "ltr small muted")) : "");
    if (d.problem && !ok) info.append(el("div", { class: `small ${optional ? "muted" : "bad"}`, text: d.problem }));
    if (optional && !ok) info.append(el("div", { class: "small muted", text: t("ui.dep_optional") }));
    if (running) {
      const pct = job.fraction ? ` ${Math.round(job.fraction * 100)}%` : "";
      info.append(el("div", { class: "small req-run" }, el("span", { class: "spin" }), el("span", { text: (job.message_ar || t("ui.dep_working")) + pct })));
    }
    const act = el("div", { class: "req-act" });
    if (name === "ffmpeg") {
      act.append(el("button", { type: "button", class: `btn small${ok ? "" : " primary"}`, disabled: running, onclick: () => installDep("ffmpeg") },
        icon("download", 15), el("span", { text: t(ok ? "ui.dep_reinstall" : "ui.dep_install") })));
    }
    if (name === "claude_cli" && !d.path && engine === "claude_cli") {
      act.append(el("button", { type: "button", class: "btn small primary", disabled: running, onclick: () => installDep("claude_cli") },
        icon("download", 15), el("span", { text: t("ui.install_cli") })));
    }
    return el("div", { class: `req-row ${ok ? "ok" : optional ? "opt" : "bad"}` },
      el("span", { class: "req-ic" }, icon(ok ? "check" : optional ? "info" : "x", 16)), info, act);
  }

  // ================================================================== help popovers ("!" buttons)
  let helpFor = null;
  function fillHelp(key) {
    $("#helpBody").replaceChildren(...t(`help.${key}`).split("\n").filter((x) => x.trim()).map((x) => el("p", { text: x })));
  }
  function toggleHelp(btn) {
    if (helpFor === btn) { closeHelp(false); return; }
    closeHelp(false);
    closeLangMenu(false);
    const pop = $("#helpPop");
    fillHelp(btn.dataset.help);
    pop.dataset.key = btn.dataset.help;
    pop.hidden = false;
    pop.classList.remove("in");
    void pop.offsetWidth;
    pop.classList.add("in");
    helpFor = btn;
    btn.setAttribute("aria-expanded", "true");
    btn.setAttribute("aria-controls", "helpPop");
    placeHelp();
  }
  function placeHelp() {
    if (!helpFor) return;
    const pop = $("#helpPop");
    if (!helpFor.isConnected || helpFor.offsetParent === null) { closeHelp(false); return; }
    const r = helpFor.getBoundingClientRect();
    const vw = document.documentElement.clientWidth, vh = window.innerHeight;
    if (r.bottom < 0 || r.top > vh) { closeHelp(false); return; }
    const w = Math.min(340, vw - 24);
    pop.style.width = `${w}px`;
    const h = pop.offsetHeight;
    const rtl = document.documentElement.dir === "rtl";
    const mid = r.left + r.width / 2;
    let x = rtl ? r.right - w + 12 : r.left - 12;              // aligned with the start side of the button
    x = Math.max(12, Math.min(x, vw - w - 12));
    let y = r.bottom + 10;
    let above = false;
    if (y + h > vh - 12 && r.top - 10 - h >= 12) { y = r.top - 10 - h; above = true; }
    pop.style.left = `${Math.round(x)}px`;
    pop.style.top = `${Math.round(Math.max(12, y))}px`;
    const ax = rtl ? x + w - mid : mid - x;                    // the arrow, from the start edge of the popover
    pop.style.setProperty("--ax", `${Math.round(Math.max(14, Math.min(w - 14, ax)))}px`);
    pop.classList.toggle("above", above);
  }
  function closeHelp(focusBack = false) {
    if (!helpFor) return;
    const btn = helpFor;
    helpFor = null;
    btn.setAttribute("aria-expanded", "false");
    $("#helpPop").hidden = true;
    if (focusBack && btn.isConnected) btn.focus();
  }

  // ================================================================== language menu (globe)
  function renderLangMenu() {
    const list = I18N.langs.length ? I18N.langs : CODES.map((c) => ({ code: c, name: c, native: c, rtl: RTL_LANGS.has(c) }));
    const cur = list.find((l) => l.code === I18N.lang);
    $("#langCur").textContent = cur ? (cur.native || cur.name) : I18N.lang;
    $("#langCur").setAttribute("lang", I18N.lang);
    $("#langItems").replaceChildren(...list.map((l) => el("button", {
      type: "button", role: "menuitemradio", class: "lang-item", lang: l.code, title: l.name || l.code,
      "aria-checked": String(l.code === I18N.lang), dataset: { code: l.code },
    }, el("span", { class: "lang-check" }, l.code === I18N.lang ? icon("check", 14) : ""), el("span", { class: "lang-native", text: l.native || l.name || l.code }))));
  }
  function openLangMenu() {
    closeHelp(false);
    const m = $("#langMenu");
    m.hidden = false;
    $("#btnLang").setAttribute("aria-expanded", "true");
    const cur = $(".lang-item[aria-checked=true]", m) || $(".lang-item", m);
    if (cur) cur.focus();
  }
  function closeLangMenu(focusBack = false) {
    const m = $("#langMenu");
    if (m.hidden) return;
    m.hidden = true;
    $("#btnLang").setAttribute("aria-expanded", "false");
    if (focusBack) $("#btnLang").focus();
  }
  async function switchLanguage(code) {
    closeLangMenu(true);
    code = normLang(code);
    if (!code || code === I18N.lang) return;
    if (TOKEN && !tokenRefused && S.settings) {
      try {
        S.settings = await api("POST", "/api/settings", { ui_language: code });
      } catch (e) {
        toast(e.message, "err");
        return;
      }
    }
    store.set("ff.lang", code);
    await useLanguage(code);
    rerenderAll();
    desktopTitle();
    if (S.settings && !tokenRefused) {
      loadSettings();                       // labels made by the server (models, languages) in the new language
      loadTargets();
      loadDeps(false);
      if (S.movie) refreshMovie(true);      // warnings, track and subtitle labels
    }
  }
  function rerenderAll() {
    renderLangMenu();
    renderCredits();
    renderTokenBanner();
    renderRecent();
    if (S.settings) renderSettings();
    if (S.movie) { renderMovie(); renderReport(); renderReview(); renderSubs(); renderCreate(); }
    for (const v of Object.values(S.views)) if (v) v.relabel();
    if (S.lastResult && !$("#resultCard").hidden) renderResult(S.lastResult);
    renderDepsAll();
    renderStepper();
    if (helpFor) { fillHelp(helpFor.dataset.help); placeHelp(); }
  }

  // ================================================================== settings panel (gear)
  const drawerOpen = () => $("#settingsPanel").classList.contains("open");
  const INERT_WITH_SETTINGS = ["brand", "topActions", "steps", "main", "foot"];   // not the window buttons
  function openSettings(sectionId) {
    closeHelp(false);
    closeLangMenu(false);
    const d = $("#settingsPanel");
    if (!drawerOpen()) {
      S.lastFocus = document.activeElement;
      d.classList.add("open");
      d.setAttribute("aria-hidden", "false");
      $("#drawerBackdrop").classList.add("open");
      document.body.classList.add("no-scroll");
      for (const id of INERT_WITH_SETTINGS) byId(id).inert = true;
      loadDeps(false);
    }
    const target = sectionId ? byId(sectionId) : null;
    setTimeout(() => {
      if (target) target.scrollIntoView({ block: "start", behavior: "smooth" });
      const f = (target && $("button:not([disabled]), input, select", target)) || $("#h-settings");
      f.focus({ preventScroll: !!target });
    }, 80);
  }
  function closeSettings() {
    if (!drawerOpen()) return;
    closeHelp(false);
    const d = $("#settingsPanel");
    d.classList.remove("open");
    d.setAttribute("aria-hidden", "true");
    $("#drawerBackdrop").classList.remove("open");
    document.body.classList.remove("no-scroll");
    for (const id of INERT_WITH_SETTINGS) byId(id).inert = false;
    if (S.lastFocus && S.lastFocus.isConnected && S.lastFocus.focus) S.lastFocus.focus();
  }
  function trapFocus(e) {
    const items = $$("#settingsPanel button, #settingsPanel input, #settingsPanel select, #settingsPanel summary")
      .filter((x) => !x.disabled && x.offsetParent !== null);
    if (!items.length) return;
    const first = items[0], last = items[items.length - 1];
    if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
  }

  // ================================================================== drag & drop, window.ffDropFile
  // The program window (desktop.py) hands every dropped file's full path to window.ffDropFile(path);
  // the page only keeps the browser engine from opening the dropped file itself.
  // Python listens on document too: never stopPropagation here.
  const SUB_FILE = /\.(srt|ass|ssa|vtt|sub|idx|sup|txt)$/i;
  function initDrop() {
    let timer = null;
    const off = () => { clearTimeout(timer); document.body.classList.remove("dragging"); };
    const on = () => { document.body.classList.add("dragging"); clearTimeout(timer); timer = setTimeout(off, 200); };
    const hasFiles = (e) => !!(e.dataTransfer && Array.from(e.dataTransfer.types || []).includes("Files"));
    document.addEventListener("dragover", (e) => {
      if (!hasFiles(e)) return;
      e.preventDefault();
      e.dataTransfer.dropEffect = "copy";
      if (!tokenRefused) on();
    });
    document.addEventListener("drop", (e) => {
      if (!hasFiles(e)) return;
      e.preventDefault();
      off();                                              // the program window calls window.ffDropFile itself
    });
  }
  async function handleDrop(path) {
    if (tokenRefused || !S.settings) return;
    closeSettings();
    if (SUB_FILE.test(path)) {
      if (S.probing) { try { await S.probing; } catch { /* already shown */ } }
      if (!S.movie) { toast(t("ui.drop_sub_needs_movie"), "err"); return; }
      goStep(4);
      await addExternalSub(path);
      return;
    }
    $("#moviePath").value = path;
    goStep(1);
    await probe(false, true);                 // dropping the file is the user's own action
  }
  window.ffDropFile = (path) => {
    const p = String(path || "").trim();
    if (!p) return;
    if (!S.ready) { S.pendingDrops.push(p); return; }
    handleDrop(p);
  };

  // ================================================================== events
  function bind() {
    // "Check", Enter, "Choose a file" and a dropped file are the user's own action: a network path may be opened then
    $("#btnProbe").addEventListener("click", () => probe(false, true));
    $("#moviePath").addEventListener("keydown", (e) => { if (e.key === "Enter") probe(false, true); });
    $("#btnBrowse").addEventListener("click", async () => {
      const p = await browse("movie", $("#moviePath").value.trim() || movieFolder(), $("#btnBrowse"));
      if (p) { $("#moviePath").value = p; probe(false, true); }
    });
    $("#dropZone").addEventListener("click", (e) => {
      if (!e.target.closest("button") && !$("#btnBrowse").disabled && !tokenRefused) $("#btnBrowse").click();
    });
    $("#btnReview").addEventListener("click", () => startReview(false));
    $("#btnRetryRefused").addEventListener("click", () => startReview(true));
    $("#btnReviewCancel").addEventListener("click", () => cancelJob("review"));
    $("#btnCreate").addEventListener("click", startEdit);
    $("#btnCreateCancel").addEventListener("click", () => cancelJob("edit"));
    $("#btnPrint").addEventListener("click", () => {
      if (S.movie) openPage(withToken(`/api/report/html?job=${encodeURIComponent(S.movie.job)}`), t("ui.print_title", { app: t("app.name") }));
    });
    $("#btnSelInappropriate").addEventListener("click", () => selectGroups((S.report && S.report.options.inappropriate) || ["inappropriate", "language"]));
    $("#btnSelViolence").addEventListener("click", () => selectGroups((S.report && S.report.options.violence) || ["violence"]));
    $("#btnSelNone").addEventListener("click", () => { S.selected.clear(); updateSelection(); });
    $("#lbClose").addEventListener("click", () => $("#lightbox").close());
    $("#lightbox").addEventListener("click", (e) => { if (e.target === $("#lightbox")) $("#lightbox").close(); });

    $("#srcTrack").addEventListener("change", onSourceChange);
    $("#optTranslate").addEventListener("change", () => { if ($("#optTranslate").checked) $("#optFamilyOnly").checked = false; syncSubsUi(); });
    $("#optFamilyOnly").addEventListener("change", () => { if ($("#optFamilyOnly").checked) $("#optTranslate").checked = false; syncSubsUi(); });
    for (const id of ["targetLang", "optFamilySafe", "optKeepExt"]) byId(id).addEventListener("change", renderCreate);
    $("#targetFree").addEventListener("input", renderCreate);
    $("#outDir").addEventListener("input", refreshOutName);
    $("#btnOutDir").addEventListener("click", async () => {
      const p = await browse("folder", $("#outDir").value.trim() || movieFolder(), $("#btnOutDir"));
      if (p) { $("#outDir").value = p; refreshOutName(); }
    });

    $$("input[name=engine]").forEach((r) => r.addEventListener("change", async () => {
      $$("input[name=engine]").forEach((x) => x.closest(".radio-card").classList.toggle("on", x.checked));
      if (await saveSettings({ engine: r.value }, true)) { checkEngine(true); if (S.movie) refreshMovie(true); }
    }));
    $("#modelSel").addEventListener("change", async () => {
      if ($("#modelSel").value === "custom") return;
      if (await saveSettings({ model: $("#modelSel").value }, true)) { renderEngineStatus(); if (S.movie) refreshMovie(true); }
    });
    for (const f of [$("#cliPath"), $("#ffmpegDir"), $("#outputDirSetting")]) f.addEventListener("input", () => { f.dataset.dirty = "1"; });
    $("#btnSaveSettings").addEventListener("click", onSaveSettingsClick);
    $("#btnCheckEngine").addEventListener("click", () => checkEngine(false));
    $("#btnCheckEngine2").addEventListener("click", () => checkEngine(false));
    $("#btnCliRefresh").addEventListener("click", () => checkEngine(false));
    $("#btnLogin").addEventListener("click", login);
    $("#btnInstallCli").addEventListener("click", () => installDep("claude_cli"));
    $("#btnDepsRefresh").addEventListener("click", async () => {
      const b = $("#btnDepsRefresh");
      busy(b, true, t("ui.checking"));
      await loadDeps(false);
      busy(b, false);
    });
    $("#btnShowKey").addEventListener("click", () => {
      const k = $("#apiKey");
      const show = k.type === "password";
      k.type = show ? "text" : "password";
      $("#btnShowKey").textContent = show ? t("ui.hide") : t("ui.show");
      $("#btnShowKey").setAttribute("aria-pressed", String(show));
    });
    $("#btnClearKey").addEventListener("click", async () => {
      if (!window.confirm(t("ui.confirm_delete_key"))) return;
      if (await saveSettings({ api_key: "" })) checkEngine(true);
    });
    $("#btnCliBrowse").addEventListener("click", async () => {
      const p = await browse("exe", $("#cliPath").value.trim(), $("#btnCliBrowse"));
      if (p) { $("#cliPath").value = p; $("#cliPath").dataset.dirty = "1"; }
    });
    $("#btnFfBrowse").addEventListener("click", async () => {
      const p = await browse("folder", $("#ffmpegDir").value.trim(), $("#btnFfBrowse"));
      if (p) { $("#ffmpegDir").value = p; $("#ffmpegDir").dataset.dirty = "1"; }
    });
    $("#btnOutSetting").addEventListener("click", async () => {
      const p = await browse("folder", $("#outputDirSetting").value.trim(), $("#btnOutSetting"));
      if (p) { $("#outputDirSetting").value = p; $("#outputDirSetting").dataset.dirty = "1"; }
    });

    // header: engine pill, gear, language menu; steps
    $("#enginePill").addEventListener("click", () => openSettings("setEngine"));
    $("#btnSettings").addEventListener("click", () => (drawerOpen() ? closeSettings() : openSettings()));
    for (const id of ["btnSupport", "footSupport", "aboutSupport"]) {
      byId(id).addEventListener("click", () => openOutside(S.settings && S.settings.support_url));
    }
    byId("aboutRepo").addEventListener("click", () => openOutside(S.settings && S.settings.repo_url));
    $("#btnCloseSettings").addEventListener("click", closeSettings);
    $("#drawerBackdrop").addEventListener("click", closeSettings);
    $$("[data-goto]").forEach((b) => b.addEventListener("click", () => openSettings(b.dataset.goto)));
    $("#btnLang").addEventListener("click", () => ($("#langMenu").hidden ? openLangMenu() : closeLangMenu(true)));
    $("#langItems").addEventListener("click", (e) => {
      const b = e.target.closest(".lang-item");
      if (b) switchLanguage(b.dataset.code);
    });
    $("#langItems").addEventListener("keydown", (e) => {
      const items = $$(".lang-item", $("#langItems"));
      const i = items.indexOf(document.activeElement);
      const cols = 2;
      let j = -1;
      if (e.key === "ArrowDown") j = i + cols;
      else if (e.key === "ArrowUp") j = i - cols;
      else if (e.key === "ArrowRight") j = document.documentElement.dir === "rtl" ? i - 1 : i + 1;
      else if (e.key === "ArrowLeft") j = document.documentElement.dir === "rtl" ? i + 1 : i - 1;
      else if (e.key === "Home") j = 0;
      else if (e.key === "End") j = items.length - 1;
      else if (e.key === "Tab") { closeLangMenu(false); return; }
      else return;
      e.preventDefault();
      if (items.length) items[Math.max(0, Math.min(items.length - 1, j))].focus();
    });
    $$("#steps .step").forEach((b) => b.addEventListener("click", () => goStep(Number(b.dataset.step), { focus: true })));
    $$("[data-go]").forEach((b) => b.addEventListener("click", () => goStep(Number(b.dataset.go), { focus: true })));

    // help popovers: click or Enter opens, Esc / a click outside closes, one at a time
    document.addEventListener("click", (e) => {
      const hb = e.target && e.target.closest ? e.target.closest(".help-btn[data-help]") : null;
      if (!hb) return;
      e.preventDefault();                       // a help button inside a label never toggles its control
      toggleHelp(hb);
    });
    document.addEventListener("pointerdown", (e) => {
      const target = e.target instanceof Element ? e.target : null;
      if (helpFor && target && !target.closest("#helpPop") && !target.closest(".help-btn")) closeHelp(false);
      if (!$("#langMenu").hidden && target && !target.closest("#langBox")) closeLangMenu(false);
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        if (helpFor) { e.preventDefault(); closeHelp(true); return; }
        if (!$("#langMenu").hidden) { e.preventDefault(); closeLangMenu(true); return; }
        if (drawerOpen()) { e.preventDefault(); closeSettings(); return; }
      }
      if (e.key === "Tab" && drawerOpen()) trapFocus(e);
    });
    window.addEventListener("resize", placeHelp, { passive: true });
    document.addEventListener("scroll", placeHelp, { passive: true, capture: true });
    // the sticky report toolbar sits right under the header, whatever its height
    const top = byId("topbar");
    const bar = byId("titlebar");
    const setHead = () => {
      const root = document.documentElement.style;
      root.setProperty("--head-h", `${Math.round(top.getBoundingClientRect().height)}px`);
      root.setProperty("--tb-h", `${Math.round(bar.getBoundingClientRect().height)}px`);
    };
    if (window.ResizeObserver) { const ro = new ResizeObserver(setHead); ro.observe(top); ro.observe(bar); }
    setHead();
  }

  async function init() {
    // the start URL of the program: "/?t=<token>[&movie=<path>]" (web/server.page_url)
    const params = new URLSearchParams(location.search);
    const urlToken = params.get("t") || "";
    const urlMovie = params.get("movie") || "";
    if (urlToken) keepToken(urlToken); else TOKEN = readToken();
    if (params.has("t") || params.has("movie")) history.replaceState(null, "", location.pathname + location.hash);
    injectIcons();
    bind();
    initDrop();
    setLocked(true);
    goStep(1, { scroll: false });
    const reveal = () => document.documentElement.classList.remove("i18n-wait");
    const fallback = setTimeout(reveal, 3000);           // never stay invisible
    fetchJson("/api/ping").then((p) => { S.ping = p; renderCredits(); });
    const langs = await fetchJson("/i18n/languages.json");
    if (Array.isArray(langs) && langs.length) I18N.langs = langs;
    const guess = normLang(store.get("ff.lang", "")) || "en";
    await useLanguage(guess);                            // the catalogs first: every message below is translated
    let settingsErr = null;
    if (TOKEN) {
      try { S.settings = await api("GET", "/api/settings"); } catch (e) { settingsErr = e; }
    }
    const code = normLang(S.settings && S.settings.ui_language) || guess;
    if (code !== I18N.lang) await useLanguage(code);
    store.set("ff.lang", code);
    renderLangMenu();
    renderCredits();
    renderDeps();
    const last = store.get("ff.lastMovie", "");
    if (last && !Array.isArray(store.get("ff.recent", null))) store.set("ff.recent", [last]);
    renderRecent();
    clearTimeout(fallback);
    reveal();
    desktopTitle();
    initFrame();
    if (!TOKEN) { showTokenProblem(); return; }
    if (!S.settings) {                                   // token refused (the banner says what to do) or no server
      if (settingsErr && settingsErr.code !== "token") toast(settingsErr.message, "err");
      return;
    }
    if (S.settings.engine_status) S.engineStatus = S.settings.engine_status;
    renderSettings();
    loadTargets();
    loadDeps(true);                                      // not awaited: the first paint never waits for it
    S.ready = true;
    const networkNote = (p) => showMovieError(t("ui.network_movie", { path: p }));
    const drops = S.pendingDrops.splice(0);
    let first = null;
    if (drops.length) {                                  // files dropped while the page was starting
      for (const p of drops) handleDrop(p);
    } else if (urlMovie && urlToken) {                   // only the program's own start URL may name a movie
      $("#moviePath").value = urlMovie;
      if (isNetworkPath(urlMovie)) networkNote(urlMovie); else first = probe(false, false);
    } else if (last) {
      $("#moviePath").value = last;
      if (isNetworkPath(last)) networkNote(last); else first = probe(true);
    }
    // deep links: "#settings" opens the settings panel, "#sec-report" (any step id) shows that step
    const deep = decodeURIComponent(location.hash.slice(1));
    Promise.resolve(first).then(() => {
      if (STEPS.includes(deep)) goStep(STEPS.indexOf(deep) + 1, { scroll: false });
      else if (deep === "settings") openSettings();
      else if (deep.startsWith("help-")) {               // "#help-<key>": that explanation, opened
        const hb = $$(".help-btn[data-help]").find((b) => b.dataset.help === deep.slice(5));
        const sec = hb && hb.closest(".panel");
        if (sec) goStep(STEPS.indexOf(sec.id) + 1, { scroll: false });
        else if (hb && hb.closest("#settingsPanel")) openSettings();
        if (hb) setTimeout(() => { if (hb.offsetParent !== null) toggleHelp(hb); }, 400);
      }
    });
    checkEngine(true);
  }

  document.addEventListener("DOMContentLoaded", init);
})();
