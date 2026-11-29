"""Report model (docs/DESIGN.md §4).

* ``CATEGORIES`` / ``GROUPS``: the fixed category ids (also the enum of every AI schema) and groups.
* items: normalisation, ``merge_items`` (same group, overlapping or <= 2 s apart), ``assign_ids``,
  ``select_items`` (edit options 1, 2 and 5).
* persistence: ``save_report`` / ``load_report`` (``report.json`` in the job folder).
* ``render_html``: a self-contained, printable page ``report.html`` next to it, in the report's
  language (``report["language"]``, right-to-left for Arabic, Urdu and Persian).

report.json (version 1)::

    {"version": 1, "movie": {"path", "duration", "video", "title", "audio_tracks", "subtitle_tracks"},
     "engine", "model", "created",
     "items": [item, ...], "summary_ar", "costs": {"input_tokens", "output_tokens", "usd_estimate"},
     "unreviewed": [{"start", "end", "reason_ar", "kind"}],      # extension: parts the AI could not review
     "warnings_ar": ["..."]}                                      # extension: e.g. "no text subtitles"

item::

    {"id": "I01", "category": "kissing", "group": "inappropriate", "severity": "mild|moderate|severe",
     "start": 4853.682, "end": 4898.102, "title_ar", "description_ar", "quotes": ["English line"],
     "thumbs": ["kf/s3/kf_00123.jpg"], "confidence": 0.9, "source": "visual|subtitle|both",
     "verified": true, "false_positive": false}

Items may carry extra keys (e.g. ``false_positive_reason_ar``, ``needs_closer_look``); they are kept.
"""
from __future__ import annotations

import html
import math
import os
import time
import urllib.parse
from pathlib import Path

from .. import __version__, i18n
from ..i18n import tr
from ..i18n_lazy import Texts, counted
from ..util import hms, hms_ms, read_json, write_json

# id -> (group, label)   -- contract, DESIGN §4; the label is translated when read (catalog keys rep.cat_*)
_CATEGORIES = {
    "kissing": ("inappropriate", "rep.cat_kissing"),
    "nudity": ("inappropriate", "rep.cat_nudity"),
    "sexual": ("inappropriate", "rep.cat_sexual"),
    "suggestive": ("inappropriate", "rep.cat_suggestive"),
    "immodesty": ("inappropriate", "rep.cat_immodesty"),
    "language": ("language", "rep.cat_language"),
    "sexual_dialogue": ("language", "rep.cat_sexual_dialogue"),
    "violence": ("violence", "rep.cat_violence"),
    "gore": ("violence", "rep.cat_gore"),
    "substance": ("fyi", "rep.cat_substance"),
    "fyi": ("fyi", "rep.cat_fyi"),
}
CATEGORIES = Texts(_CATEGORIES)
GROUPS = Texts({"inappropriate": "rep.group_inappropriate", "language": "rep.group_language",
                "violence": "rep.group_violence", "fyi": "rep.group_fyi"})

SEVERITIES = Texts({"mild": "rep.sev_mild", "moderate": "rep.sev_moderate", "severe": "rep.sev_severe"})
SEVERITY_RANK = {"mild": 1, "moderate": 2, "severe": 3}
SOURCES = Texts({"visual": "rep.src_visual", "subtitle": "rep.src_subtitle", "both": "rep.src_both"})

# groups removed by the edit options of the UI (option 5 = individual ids)
OPTION_INAPPROPRIATE = frozenset({"inappropriate", "language"})   # option 1
OPTION_VIOLENCE = frozenset({"violence"})                          # option 2

REPORT_FILE = "report.json"
HTML_FILE = "report.html"
REPORT_VERSION = 1
MERGE_GAP = 2.0

ENGINE_LABELS = Texts({"anthropic": "rep.engine_anthropic", "claude_cli": "rep.engine_cli", "mock": "rep.engine_mock"})


# ----------------------------------------------------------------------------- items

def group_of(category: str) -> str:
    """Group id of a category id ("fyi" for unknown categories)."""
    return _CATEGORIES.get(category, ("fyi", ""))[0]


def category_label(category: str, lang=None) -> str:
    """Label of a category id in ``lang`` (default: the current language); unknown ids -> "fyi"."""
    return CATEGORIES.text(category if category in _CATEGORIES else "fyi", lang)


def _float(value, default: float = 0.0) -> float:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return default
    return f if math.isfinite(f) else default


def normalize_item(item: dict) -> dict:
    """Return a cleaned copy of a report item with every standard key present and valid.

    The group is always derived from the category; an unknown category falls back to the first
    category of a valid ``group`` (if given) or to "fyi". Extra keys are preserved.
    """
    it = dict(item or {})
    cat = it.get("category")
    if cat not in CATEGORIES:
        grp = it.get("group")
        cat = next((c for c, (g, _l) in CATEGORIES.items() if g == grp), "fyi")
    it["category"] = cat
    it["group"] = group_of(cat)
    if it.get("severity") not in SEVERITIES:
        it["severity"] = "moderate"
    start = max(0.0, _float(it.get("start"), 0.0))
    end = max(0.0, _float(it.get("end"), start))
    if end < start:
        start, end = end, start
    it["start"], it["end"] = round(start, 3), round(end, 3)
    it["id"] = str(it.get("id") or "")
    it["title_ar"] = str(it.get("title_ar") or "").strip()
    it["description_ar"] = str(it.get("description_ar") or "").strip()
    quotes = it.get("quotes") or []
    if isinstance(quotes, str):
        quotes = [quotes]
    it["quotes"] = [str(q).strip() for q in quotes if str(q).strip()]
    thumbs = it.get("thumbs") or []
    if isinstance(thumbs, str):
        thumbs = [thumbs]
    it["thumbs"] = [str(t).replace("\\", "/") for t in thumbs if str(t).strip()]
    it["confidence"] = round(min(1.0, max(0.0, _float(it.get("confidence"), 0.5))), 3)
    if it.get("source") not in SOURCES:
        it["source"] = "visual"
    it["verified"] = bool(it.get("verified", False))
    it["false_positive"] = bool(it.get("false_positive", False))
    return it


def _join_unique(values, sep: str) -> str:
    seen, out = set(), []
    for v in values:
        v = (v or "").strip()
        if v and v not in seen:
            seen.add(v)
            out.append(v)
    return sep.join(out)


def _extend_unique(target: list, values) -> None:
    for v in values:
        if v not in target:
            target.append(v)


def _merge_source(a: str, b: str) -> str:
    return a if a == b else "both"


def _categories_of(it: dict) -> list[str]:
    """The categories an item stands for: its ``categories`` (parts merged earlier) and its own category."""
    raw = it.get("categories")
    cats = [c for c in raw if c in CATEGORIES] if isinstance(raw, (list, tuple)) else []
    if it["category"] not in cats:
        cats.append(it["category"])
    return list(dict.fromkeys(cats))


def merge_items(items, gap: float = MERGE_GAP, lang=None) -> list[dict]:
    """Merge items of the same group that overlap or are at most ``gap`` seconds apart.

    The merged item covers the union of the time ranges; it keeps the most severe severity (its
    category is the category of the most severe part, the first one on ties), ``categories`` lists the
    categories of all its parts (time order), it joins the distinct Arabic titles/descriptions, unions
    quotes and thumbnails (order kept), takes the highest confidence, ``source`` becomes "both" when
    visual and subtitle findings meet, and it is ``verified`` when any part was verified. False
    positives are only merged with false positives. Input items are not modified. The result is
    sorted by start time.
    """
    norm = sorted((normalize_item(i) for i in items), key=lambda x: (x["start"], x["end"]))
    out: list[dict] = []
    open_items: dict[tuple, dict] = {}
    for it in norm:
        key = (it["group"], it["false_positive"])
        cur = open_items.get(key)
        if cur is not None and it["start"] <= cur["end"] + gap:
            cur["end"] = max(cur["end"], it["end"])
            if SEVERITY_RANK[it["severity"]] > SEVERITY_RANK[cur["severity"]]:
                cur["severity"], cur["category"] = it["severity"], it["category"]
            cur["_titles"].append(it["title_ar"])
            cur["_descs"].append(it["description_ar"])
            _extend_unique(cur["categories"], _categories_of(it))
            _extend_unique(cur["quotes"], it["quotes"])
            _extend_unique(cur["thumbs"], it["thumbs"])
            cur["confidence"] = max(cur["confidence"], it["confidence"])
            cur["source"] = _merge_source(cur["source"], it["source"])
            cur["verified"] = cur["verified"] or it["verified"]
            if not cur["id"] and it["id"]:
                cur["id"] = it["id"]
            for k, v in it.items():          # keep extra keys of later parts when missing
                cur.setdefault(k, v)
        else:
            cur = dict(it)
            cur["quotes"], cur["thumbs"] = list(it["quotes"]), list(it["thumbs"])
            cur["categories"] = _categories_of(it)
            cur["_titles"], cur["_descs"] = [it["title_ar"]], [it["description_ar"]]
            out.append(cur)
            open_items[key] = cur
    for cur in out:
        cur["title_ar"] = _join_unique(cur.pop("_titles"), tr("fmt.list_sep", lang))
        cur["description_ar"] = _join_unique(cur.pop("_descs"), tr("rep.desc_sep", lang))
    out.sort(key=lambda x: (x["start"], x["end"]))
    return out


def assign_ids(items, prefix: str = "I") -> list[dict]:
    """Copies of the items sorted by start time with ids I01, I02, ... (wider when > 99 items)."""
    norm = sorted((normalize_item(i) for i in items), key=lambda x: (x["start"], x["end"]))
    width = max(2, len(str(len(norm))))
    for n, it in enumerate(norm, 1):
        it["id"] = f"{prefix}{n:0{width}d}"
    return norm


def _items_of(report_or_items) -> list:
    if isinstance(report_or_items, dict):
        return list(report_or_items.get("items") or [])
    return list(report_or_items or [])


def select_items(report, groups=None, ids=None) -> list[dict]:
    """Items to remove for an edit option (normalised copies, sorted by start).

    * option 1 (all inappropriate):  ``groups={"inappropriate", "language"}``
    * option 2 (all violence):       ``groups={"violence"}``
    * option 5 (ticked items):       ``ids=["I03", "I07"]``

    ``groups`` and ``ids`` may be combined (union). Items flagged ``false_positive`` are never
    selected by group, only when their id is given explicitly. With neither ``groups`` nor ``ids``
    every item that is not a false positive is returned. ``report`` may be a report dict or a list
    of items; ``groups``/``ids`` may be a single string.
    """
    if isinstance(groups, str):
        groups = {groups}
    if isinstance(ids, str):
        ids = {ids}
    gset = set(groups) if groups is not None else None
    iset = {str(i) for i in ids} if ids is not None else None
    out = []
    for raw in _items_of(report):
        it = normalize_item(raw)
        if gset is None and iset is None:
            ok = not it["false_positive"]
        else:
            ok = (iset is not None and it["id"] in iset) or \
                 (gset is not None and it["group"] in gset and not it["false_positive"])
        if ok:
            out.append(it)
    out.sort(key=lambda x: (x["start"], x["end"]))
    return out


def union_duration(items) -> float:
    """Total seconds covered by the items (overlaps counted once)."""
    spans = sorted((_float(i.get("start")), _float(i.get("end"))) for i in items)
    total, cs, ce = 0.0, None, None
    for s, e in spans:
        e = max(s, e)
        if ce is None or s > ce:
            if ce is not None:
                total += ce - cs
            cs, ce = s, e
        else:
            ce = max(ce, e)
    if ce is not None:
        total += ce - cs
    return total


def group_stats(report_or_items) -> dict:
    """{group: {"count": n, "duration": seconds}} for every group (false positives excluded)."""
    items = [normalize_item(i) for i in _items_of(report_or_items)]
    stats = {}
    for g in GROUPS:
        sel = [i for i in items if i["group"] == g and not i["false_positive"]]
        stats[g] = {"count": len(sel), "duration": round(union_duration(sel), 3)}
    return stats


# ----------------------------------------------------------------------------- Arabic text helpers

def fmt_duration(seconds: float) -> str:
    """Seconds -> 'M:SS' (or 'H:MM:SS' from one hour)."""
    s = max(0, int(round(_float(seconds))))
    h, m, s = s // 3600, s % 3600 // 60, s % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


_GROUP_NOUN = {"inappropriate": "scene", "language": "place", "violence": "scene", "fyi": "note"}


def count_ar(n: int, noun: str, lang=None) -> str:
    """Counted noun ("scene", "place", "note", "part") in ``lang``: Arabic count_ar(3, "scene") -> '3 مشاهد',
    count_ar(2, "scene") -> 'مشهدان'; English '3 scenes'."""
    return counted(f"rep.n_{noun}", n, lang)


def build_summary_ar(report: dict, lang=None) -> str:
    """A short summary of the findings in ``lang`` (counts and durations per group, unreviewed parts)."""
    stats = group_stats(report)
    parts = []
    for g in GROUPS:
        st = stats[g]
        if st["count"]:
            kw = dict(group=GROUPS.text(g, lang), count=count_ar(st["count"], _GROUP_NOUN[g], lang))
            parts.append(tr("rep.summary_group", lang, **kw) if g == "fyi" else
                         tr("rep.summary_group_duration", lang, duration=fmt_duration(st["duration"]), **kw))
    if parts:
        text = tr("rep.summary", lang, groups=i18n.list_join(parts, lang))
    else:
        text = tr("rep.summary_none", lang)
    unrev = report.get("unreviewed") or []
    if unrev:
        text += " " + tr("rep.summary_unreviewed", lang, n=count_ar(len(unrev), "part", lang))
    return text


def movie_info(probe: dict) -> dict:
    """The report's "movie" block from a media.probe() result: path, duration, title, a technical
    (left-to-right) ``video`` summary such as "HEVC 3840×2160 · 23.976 fps · HDR10 · Dolby Vision P7 (EL)",
    and the numbers of audio and subtitle tracks.

    ``start_time`` (only when not 0, e.g. MPEG-TS / M2TS): the container start time. Item times are source
    timestamps (what the keyframe labels and the cutter use), so a player, which counts from the first
    frame, shows a moment at ``t - start_time``."""
    probe = probe or {}
    v = probe.get("video") or {}
    parts = []
    if v:
        codec = str(v.get("codec") or "").upper()
        if v.get("width") and v.get("height"):
            parts.append(f"{codec} {v['width']}×{v['height']}".strip())
        elif codec:
            parts.append(codec)
        fps = _float(v.get("fps"), 0.0)
        if fps > 0:
            parts.append(f"{fps:.3f}".rstrip("0").rstrip(".") + " fps")
        if v.get("hdr") == "pq":
            parts.append("HDR10")
        elif v.get("hdr") == "hlg":
            parts.append("HLG")
        dv = v.get("dv")
        if isinstance(dv, dict) and dv.get("profile") is not None:
            parts.append(f"Dolby Vision P{dv['profile']}" + (" (EL)" if dv.get("el") else ""))
    info = {"path": str(probe.get("path") or ""), "duration": _float(probe.get("duration"), 0.0),
            "video": " · ".join(parts), "title": str(probe.get("title") or ""),
            "audio_tracks": len(probe.get("audio") or []), "subtitle_tracks": len(probe.get("subtitles") or [])}
    t0 = _float(probe.get("start_time"), 0.0)
    if abs(t0) >= 0.0005:
        info["start_time"] = round(t0, 6)
    return info


def player_time(t, report_or_movie=None) -> float:
    """A source timestamp of the report as a player shows it (counted from the first frame):
    ``t - movie.start_time`` (never below 0)."""
    movie = report_or_movie or {}
    if isinstance(movie.get("movie"), dict):
        movie = movie["movie"]
    return max(0.0, _float(t) - _float(movie.get("start_time"), 0.0))


def new_report(movie: dict, items, *, engine: str = "", model: str = "", costs: dict | None = None,
               summary_ar: str | None = None, unreviewed=None, warnings_ar=None, language=None) -> dict:
    """Assemble a report dict (version 1). ``movie`` is a movie block (see ``movie_info``) or a probe.

    ``language``: the language of its texts (default: the current language), saved as ``report["language"]``.
    When ``summary_ar`` is None it is generated with ``build_summary_ar`` in that language.
    """
    language = i18n.normalize(language) if language else i18n.language()
    if movie and "video" in movie and not isinstance(movie.get("video"), str):
        movie = movie_info(movie)
    costs = dict(costs or {})
    rep = {
        "version": REPORT_VERSION,
        "movie": dict(movie or {}),
        "engine": engine,
        "model": model,
        "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "items": [normalize_item(i) for i in items],
        "summary_ar": "",
        "costs": {"input_tokens": int(costs.get("input_tokens", 0) or 0),
                  "output_tokens": int(costs.get("output_tokens", 0) or 0),
                  "usd_estimate": round(_float(costs.get("usd_estimate", costs.get("usd", 0.0))), 4),
                  **{k: v for k, v in costs.items() if k not in ("input_tokens", "output_tokens",
                                                                 "usd_estimate", "usd")}},
        "unreviewed": list(unreviewed or []),
        "warnings_ar": list(warnings_ar or []),
        "language": language,
    }
    rep["summary_ar"] = summary_ar if summary_ar is not None else build_summary_ar(rep, language)
    return rep


def _report_path(job_dir) -> Path:
    p = Path(job_dir)
    return p if p.suffix.lower() == ".json" else p / REPORT_FILE


def save_report(job_dir, report: dict, *, html: bool = True) -> Path:
    """Write ``report.json`` (atomic, UTF-8) into the job folder and, by default, re-render
    ``report.html`` next to it. Items are normalised. Returns the JSON path."""
    rep = dict(report)
    rep.setdefault("version", REPORT_VERSION)
    rep.setdefault("created", time.strftime("%Y-%m-%dT%H:%M:%S"))
    rep["items"] = [normalize_item(i) for i in rep.get("items") or []]
    path = _report_path(job_dir)
    write_json(path, rep)
    if html:
        try:
            render_html(rep, path.parent)
        except Exception:  # noqa: BLE001 - the JSON is what matters; the page can be re-rendered
            import logging
            logging.getLogger("familyfilter.report").exception("render_html failed")
    return path


def load_report(job_dir) -> dict | None:
    """Read ``report.json`` of a job folder (or a report path); None when missing or invalid.

    Missing optional keys get defaults and items are normalised.
    """
    rep = read_json(_report_path(job_dir), None)
    if not isinstance(rep, dict) or not isinstance(rep.get("items", []), list):
        return None
    rep.setdefault("version", REPORT_VERSION)
    rep.setdefault("movie", {})
    rep.setdefault("engine", "")
    rep.setdefault("model", "")
    rep.setdefault("created", "")
    rep["items"] = [normalize_item(i) for i in rep.get("items") or [] if isinstance(i, dict)]
    rep.setdefault("summary_ar", "")
    rep.setdefault("costs", {"input_tokens": 0, "output_tokens": 0, "usd_estimate": 0.0})
    rep.setdefault("unreviewed", [])
    rep.setdefault("warnings_ar", [])
    return rep


# ----------------------------------------------------------------------------- HTML

_CSS = """
:root{--ink:#1c2330;--muted:#5c6677;--line:#d8dde6;--soft:#f4f6f9;--accent:#0f5e8c;
--g-inappropriate:#b42318;--g-language:#b54708;--g-violence:#6c2f8f;--g-fyi:#1d5fa8}
*{box-sizing:border-box}
html{background:#fff}
body{margin:0;background:#fff;color:var(--ink);font:15px/1.6 "Segoe UI",Tahoma,Arial,sans-serif}
.page{max-width:1120px;margin:0 auto;padding:28px 16px 40px}
header{border-bottom:3px solid var(--accent);padding-bottom:14px;margin-bottom:18px}
.brand{color:var(--accent);font-weight:700;font-size:14px;letter-spacing:.3px}
h1{margin:2px 0 6px;font-size:26px}
.movie{font-size:17px;font-weight:600;margin-bottom:6px;overflow-wrap:anywhere}
.meta{display:flex;flex-wrap:wrap;gap:4px 18px;color:var(--muted);font-size:13.5px;margin:0}
.meta span b{color:var(--ink);font-weight:600}
.note{color:var(--muted);font-size:12.5px;margin-top:8px}
h2{font-size:19px;margin:26px 0 8px;display:flex;align-items:baseline;gap:10px;flex-wrap:wrap}
h2 .count{font-size:13.5px;color:var(--muted);font-weight:400}
.summary p{margin:4px 0 10px}
table{width:100%;border-collapse:collapse}
.tw{overflow-x:auto;-webkit-overflow-scrolling:touch}
th,td{text-align:right;vertical-align:top;padding:7px 8px;border-bottom:1px solid var(--line)}
th{background:var(--soft);font-size:13px;color:var(--muted);font-weight:600;white-space:nowrap}
.stats td,.stats th{padding:5px 10px}
.stats{max-width:560px}
.group{border-top:4px solid var(--gc,var(--accent));margin-top:24px}
.group h2{color:var(--gc,var(--ink))}
.g-inappropriate{--gc:var(--g-inappropriate)}.g-language{--gc:var(--g-language)}
.g-violence{--gc:var(--g-violence)}.g-fyi{--gc:var(--g-fyi)}
td.id{font-weight:700;white-space:nowrap;color:var(--muted)}
td.t{white-space:nowrap;font-variant-numeric:tabular-nums}
td.thumb{width:168px}
td.thumb img{display:block;width:160px;height:auto;border-radius:4px;border:1px solid var(--line);margin-bottom:4px}
.noimg{width:160px;height:90px;border:1px dashed var(--line);border-radius:4px;color:var(--muted);
display:flex;align-items:center;justify-content:center;font-size:12px}
.sev{display:inline-block;border:1px solid;border-radius:999px;padding:0 9px;font-size:12.5px;white-space:nowrap}
.sev.mild{color:#7a5a00;background:#fff8db;border-color:#e0c04d}
.sev.moderate{color:#9a4a00;background:#fff0e0;border-color:#e59a4f}
.sev.severe{color:#a3150b;background:#fde8e6;border-color:#e0786e}
.cat{font-size:12.5px;color:var(--muted);margin-bottom:2px}
.cat .lbl{color:var(--gc,var(--ink));font-weight:700}
.title{font-weight:700}
.desc{margin-top:2px}
.q{direction:ltr;text-align:right;unicode-bidi:isolate;color:#3b4454;font-size:13.5px;font-style:italic;
border-right:3px solid var(--line);padding:1px 8px;margin-top:5px;overflow-wrap:anywhere}
.empty{color:var(--muted);margin:6px 0 0}
.warn{border:1px solid #e3b341;background:#fffaeb;border-radius:6px;padding:8px 14px;margin:14px 0}
.warn h3{margin:0 0 4px;font-size:15px}
.warn ul{margin:0;padding-inline-start:20px}
.fp td{color:var(--muted)}
footer{margin-top:34px;padding-top:10px;border-top:1px solid var(--line);color:var(--muted);font-size:12px;
overflow-wrap:anywhere}
@page{size:A4;margin:12mm}
@media print{
 body{font-size:10.5pt}
 .page{max-width:none;padding:0}
 header{border-bottom-width:2px}
 thead{display:table-header-group}
 tr{break-inside:avoid;page-break-inside:avoid}
 h2{break-after:avoid;page-break-after:avoid}
 td.thumb img{width:130px}
 td.thumb{width:138px}
 .noimg{width:130px;height:73px}
 .group{break-inside:auto}
 .tw{overflow:visible}
}
@media (max-width:700px){
 body{font-size:14px}
 h1{font-size:22px}
 td.thumb img,.noimg{width:96px}
 .noimg{height:54px}
 td.thumb{width:104px}
 th,td{padding:6px 4px}
 .items{min-width:560px}
}
"""


def _e(text) -> str:
    return html.escape(str(text if text is not None else ""), quote=True)


def _int_or(value) -> str:
    try:
        return str(int(value))
    except (TypeError, ValueError):
        return _e(value)


def _src(rel: str, prefix: str) -> str:
    rel = str(rel).replace("\\", "/").lstrip("/")
    return prefix + urllib.parse.quote(rel, safe="/")


def _time_cell(t: float, up: bool) -> str:
    t = max(0.0, t)
    sec = math.ceil(t - 1e-6) if up else math.floor(t + 1e-6)
    return f'<td class="t" title="{_e(hms_ms(t))}"><bdi dir="ltr">{_e(hms(sec))}</bdi></td>'


def _t(key: str, lang, **html_values) -> str:
    """Escaped catalog text with placeholders filled by already-escaped HTML."""
    return i18n.fmt(_e(tr(key, lang)), **html_values)


def _ltr(text) -> str:
    return f'<bdi dir="ltr">{_e(text)}</bdi>'


def _item_row(it: dict, prefix: str, t0: float = 0.0, lang=None) -> str:
    thumbs = it["thumbs"][:2]
    if thumbs:
        imgs = "".join(f'<img src="{_e(_src(t, prefix))}" '
                       f'alt="{_e(tr("rep.thumb_alt", lang, time=hms(max(0.0, it["start"] - t0))))}" '
                       f'loading="lazy">' for t in thumbs)
    else:
        imgs = f'<div class="noimg">{_e(tr("rep.no_image", lang))}</div>'
    bits = [f'<span class="lbl">{_e(category_label(it["category"], lang))}</span>',
            _e(SOURCES.text(it["source"], lang)) if it["source"] in SOURCES else ""]
    if it.get("verified"):
        bits.append(_e(tr("rep.verified", lang)))
    if it.get("needs_closer_look") and not it.get("verified"):
        bits.append(_e(tr("rep.needs_check", lang)))
    desc = [f'<div class="cat">{" · ".join(b for b in bits if b)}</div>']
    if it["title_ar"]:
        desc.append(f'<div class="title" dir="auto">{_e(it["title_ar"])}</div>')
    if it["description_ar"]:
        desc.append(f'<div class="desc" dir="auto">{_e(it["description_ar"])}</div>')
    for q in it["quotes"][:4]:
        desc.append(f'<div class="q" dir="ltr">“{_e(q)}”</div>')
    dur = max(0.0, it["end"] - it["start"])
    return ("<tr>"
            f'<td class="id">{_e(it["id"])}</td>'
            f'<td class="thumb">{imgs}</td>'
            f'{_time_cell(it["start"] - t0, False)}{_time_cell(it["end"] - t0, True)}'
            f'<td class="t"><bdi dir="ltr">{_e(fmt_duration(dur))}</bdi></td>'
            f'<td><span class="sev {_e(it["severity"])}">{_e(SEVERITIES.text(it["severity"], lang))}</span></td>'
            f'<td>{"".join(desc)}</td>'
            "</tr>")


def _head_row(lang, *cols) -> str:
    return "<thead><tr>" + "".join(f"<th>{_e(tr(c, lang)) if c != '#' else '#'}</th>" for c in cols) + "</tr></thead>"


def render_html(report: dict, job_dir, *, out_path=None, src_prefix: str = "", lang=None) -> Path:
    """Render the printable report and return its path (default ``<job_dir>/report.html``).

    Every label is in ``lang``, else in the report's language (``report["language"]``), else in the
    current language; the page is right-to-left for Arabic, Urdu and Persian. One table per group
    (#, picture, from, to, duration, severity, description), a summary, warnings and the list of
    unreviewed parts. Thumbnails are referenced by their path relative to the job folder (``src_prefix``
    is prepended, e.g. a server URL such as "/api/file?job=ID&rel="). The page has no external
    resources. Times are shown as a player shows them (``player_time``: minus the movie's
    ``start_time``, which is not 0 for MPEG-TS / M2TS files).
    """
    job_dir = Path(job_dir)
    out = Path(out_path) if out_path else job_dir / HTML_FILE
    rep = dict(report or {})
    rep_lang = i18n.normalize(rep.get("language") or "ar")     # older reports have no language: Arabic
    L = i18n.normalize(lang or rep_lang)
    items = [normalize_item(i) for i in rep.get("items") or []]
    real = [i for i in items if not i["false_positive"]]
    fps = [i for i in items if i["false_positive"]]
    movie = rep.get("movie") or {}
    t0 = _float(movie.get("start_time"), 0.0)
    path = str(movie.get("path") or "")
    name = movie.get("title") or (os.path.basename(path) if path else "")
    created = str(rep.get("created") or "").replace("T", " ")[:16]
    stats = group_stats(real)

    def meta_item(key, value_html):
        return f"<span>{_e(tr(key, L))}: <b>{value_html}</b></span>"

    meta = []
    if movie.get("duration"):
        meta.append(meta_item("rep.meta_duration", _ltr(hms(movie["duration"]))))
    if movie.get("video"):
        meta.append(meta_item("rep.meta_video", _ltr(movie["video"])))
    if movie.get("audio_tracks"):
        meta.append(meta_item("rep.meta_audio", _int_or(movie["audio_tracks"])))
    if movie.get("subtitle_tracks"):
        meta.append(meta_item("rep.meta_subs", _int_or(movie["subtitle_tracks"])))
    eng = rep.get("engine") or ""
    if eng:
        model = rep.get("model") or ""
        label = ENGINE_LABELS.text(eng, L) if eng in ENGINE_LABELS else eng
        meta.append(meta_item("rep.meta_review", _e(label) + (f' (<bdi dir="ltr">{_e(model)}</bdi>)' if model else "")))
    usd = _float((rep.get("costs") or {}).get("usd_estimate"), 0.0)
    if usd > 0:
        meta.append(meta_item("rep.meta_cost", f'<bdi dir="ltr">${usd:.2f}</bdi>'))
    if created:
        meta.append(meta_item("rep.meta_date", _ltr(created)))

    app_name = tr("app.name", L)
    parts = [
        "<!doctype html>",
        f'<html lang="{_e(L)}" dir="{"rtl" if i18n.is_rtl(L) else "ltr"}">',
        "<head>",
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        f"<title>{_e(tr('rep.page_title', L, app=app_name))}{' — ' + _e(name) if name else ''}</title>",
        f"<style>{_CSS}</style>",
        "</head>",
        "<body>",
        '<div class="page">',
        "<header>",
        f'<div class="brand">{_e(app_name)}</div>',
        f"<h1>{_e(tr('rep.heading', L))}</h1>",
        f'<div class="movie"><bdi dir="auto">{_e(name)}</bdi></div>' if name else "",
        f'<p class="meta">{"".join(meta)}</p>' if meta else "",
        f'<div class="note">{_e(tr("rep.disclaimer", L))}</div>',
        "</header>",
    ]

    # summary: the saved one when it is in this language, else rebuilt in it
    summary = rep.get("summary_ar") if rep_lang == L else ""
    if not summary:
        summary = build_summary_ar({**rep, "items": items}, L)
        if "review_subtitle" in rep:
            src = rep.get("review_subtitle") or {}
            summary += " " + (tr("rev.subs_used", L, label=src.get("label_ar") or src.get("id") or "") if src
                              else tr("rev.subs_none", L))
    rows = []
    for g in GROUPS:
        st = stats[g]
        rows.append(f'<tr class="g-{g}"><td><b>{_e(GROUPS.text(g, L))}</b></td><td>{st["count"]}</td>'
                    f'<td><bdi dir="ltr">{_e(fmt_duration(st["duration"]))}</bdi></td></tr>')
    parts += ['<section class="summary">', f"<h2>{_e(tr('rep.summary_title', L))}</h2>",
              f'<p dir="auto">{_e(summary)}</p>',
              '<div class="tw"><table class="stats">'
              + _head_row(L, "rep.col_category", "rep.col_count", "rep.col_total_duration") + "<tbody>",
              *rows, "</tbody></table></div>", "</section>"]

    # warnings and unreviewed parts
    warnings = [w for w in (rep.get("warnings_ar") or []) if str(w).strip()]
    unrev = [u for u in (rep.get("unreviewed") or []) if isinstance(u, dict)]
    if warnings or unrev:
        parts.append('<section class="warn">')
        if unrev:
            parts.append(f"<h3>{_e(tr('rep.unreviewed_title', L, n=len(unrev)))}</h3><ul>")
            for u in unrev:
                a, b = max(0.0, _float(u.get("start")) - t0), max(0.0, _float(u.get("end")) - t0)
                reason = u.get("reason_ar") or tr("rep.unreviewed_reason", L)
                parts.append("<li>" + _t("rep.unreviewed_range", L, start=_ltr(hms(math.floor(a))),
                                         end=_ltr(hms(math.ceil(b))), reason=_e(reason)) + "</li>")
            parts.append("</ul>")
        if warnings:
            parts.append(f"<h3>{_e(tr('rep.notes_title', L))}</h3><ul>")
            parts += [f'<li dir="auto">{_e(w)}</li>' for w in warnings]
            parts.append("</ul>")
        parts.append("</section>")

    # one table per group
    head = _head_row(L, "#", "rep.col_picture", "rep.col_from", "rep.col_to", "rep.col_duration",
                     "rep.col_severity", "rep.col_description")
    for g in GROUPS:
        sel = [i for i in real if i["group"] == g]
        sel.sort(key=lambda x: (x["start"], x["end"]))
        st = stats[g]
        count = tr("rep.group_count_duration", L, count=count_ar(st["count"], _GROUP_NOUN[g], L),
                   duration=fmt_duration(st["duration"])) if sel else tr("rep.nothing", L)
        parts.append(f'<section class="group g-{g}"><h2>{_e(GROUPS.text(g, L))} '
                     f'<span class="count">{_e(count)}</span></h2>')
        if sel:
            parts += ['<div class="tw"><table class="items">', head, "<tbody>",
                      *(_item_row(i, src_prefix, t0, L) for i in sel), "</tbody></table></div>"]
        else:
            parts.append(f'<p class="empty">{_e(tr("rep.group_empty", L))}</p>')
        parts.append("</section>")

    if fps:
        parts += [f'<section class="group fp"><h2>{_e(tr("rep.fp_title", L))} '
                  f'<span class="count">{len(fps)}</span></h2>',
                  '<div class="tw"><table>'
                  + _head_row(L, "#", "rep.col_from", "rep.col_to", "rep.col_category", "rep.col_reason") + "<tbody>"]
        for it in sorted(fps, key=lambda x: x["start"]):
            reason = it.get("false_positive_reason_ar") or it["description_ar"]
            parts.append(f'<tr><td class="id">{_e(it["id"])}</td>{_time_cell(it["start"] - t0, False)}'
                         f'{_time_cell(it["end"] - t0, True)}<td>{_e(category_label(it["category"], L))}</td>'
                         f'<td dir="auto">{_e(reason)}</td></tr>')
        parts.append("</tbody></table></div></section>")

    parts += [f"<footer>{_e(app_name)} {_e(__version__)}"
              + (f' — <bdi dir="ltr">{_e(path)}</bdi>' if path else "") + "</footer>",
              "</div>", "</body>", "</html>"]

    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".tmp")
    tmp.write_text("\n".join(p for p in parts if p), encoding="utf-8")
    os.replace(tmp, out)
    return out
