"""The review pipeline (docs/DESIGN.md §5.4): from a movie file to the Arabic report.

    run_review(movie_path, progress, cfg=None, engine=None) -> report dict
    estimate_cost(probe, kf_count, sheets_count, cues_count, cfg) -> dict

Stages (``STAGES``: keys for ``util.Progress.stage``, Arabic labels for the UI checklist)::

    1 probe          media.probe()                                              -> probe.json
    2 subs           text tracks (subs/tracks) + sidecar files (subs/sidecar); choice of the
                     review subtitle (English SDH > English > any)                -> subs/, review/subs.json
    3 keyframes      frames.extract_keyframes                                     -> kf/
    4 sheets         frames.build_sheets (9x7 cells of 170 px)                    -> sheets/
    5 subtitle_scan  about 350 cues per request -> SUBTITLE_SCAN                  -> review/subtitle_scan*
    6 sheet_scan     3 sheets per request + the dialogue of that span -> SHEET_SCAN
                                                                                  -> review/sheet_scan*
    7 candidates     labels -> seconds, clamp to the movie, merge per group (<= 3 s gap)
                                                                                  -> review/candidates.json
    8 refine         dense keyframe rows over [start-4, end+4] (<= 60 s per image) + up to 6 exact
                     zoom frames + the dialogue of the window -> REFINE          -> review/refine/, refined.json
    9 report         merge_items, ids I01.., thumbnails, costs, summary, unreviewed parts
                                                                                  -> report.json, report.html

Resuming: every stage writes its result with a key made of its inputs (movie, upstream results,
model, effort, prompts ...) and is skipped when the key is unchanged.  Inside the AI stages every
request is stored on its own (``review/<stage>/*.json``), so a crash or a cancel loses at most the
requests that were running; a second run of a finished review makes no AI call at all.

Failure policy (DESIGN §5.4): a request that fails is tried 3 times.  A refused request (or one that
failed 3 times) never disappears silently: a refused batch of sheets / chunk of cues is first split
into single sheets / smaller chunks, and what still cannot be reviewed is listed in
``report["unreviewed"]`` (and in the summary).  Refusals are kept as final answers (``retry_refused``
asks again); failed requests are tried again by the next run.  ``NotConfigured``, a used-up
subscription / rate limit, and three requests in a row that failed 3 times stop the review (the
next run resumes).  A candidate whose close look fails stays in the report, unverified.
"""
from __future__ import annotations

import concurrent.futures as cf
import hashlib
import json
import math
import os
import re
import threading
import time
from bisect import bisect_left, bisect_right
from pathlib import Path

from .. import config, util
from .. import i18n
from ..i18n import tr
from ..i18n_lazy import Pairs, Texts, counted
from ..ai import engine as engine_mod
from ..ai import prompts, schemas
from ..media import frames, nal
from ..media import probe as probe_mod
from ..subs import sidecar, srt, tracks
from . import report as report_mod

__all__ = ["STAGES", "STAGE_LABELS_AR", "ReviewError", "run_review", "estimate_cost", "error_message_ar",
           "movie_title", "chunk_cues", "label_seconds", "repair_time", "clamp_item", "fix_subtitle_times",
           "choose_review_source", "refine_rows", "zoom_points", "pick_thumbs", "job_dir_for"]

# PIPELINE_VERSION is part of every stage key AND of every stored AI answer: bumping it asks every
# question of every movie again.  A change of the code that turns stored answers into items must bump
# a post-processing version instead (part of the STAGE keys only): the stage is then re-computed from
# the stored answers without asking the AI again.  A change of a prompt changes the request keys of the
# affected requests by itself (only those are asked again).
PIPELINE_VERSION = 1
# Post-processing of the subtitle_scan, sheet_scan and candidates stages.
# 1: items are clamped to the movie's own timeline [start_time, start_time + duration]; candidates keep
#    the cue ranges of their dialogue ("speech") and the categories of their merged parts.
POST_VERSION = 1
# Post-processing of the refine answers (part of the refine STAGE key only).
# 2: a confirmed subtitle-sourced item always covers the whole quoted line(s).
# 3: the refine window keeps the keyframes it was extended to (no rounding past them), the source
#    timeline (start_time), the dialogue cue ranges of the candidate, items without a usable close look
#    start at the previous contact-sheet thumbnail when their first one is in the middle of a take.
REFINE_POST_VERSION = 3

STAGES = Pairs([
    ("probe", "rev.stage_probe"),
    ("subs", "rev.stage_subs"),
    ("keyframes", "rev.stage_keyframes"),
    ("sheets", "rev.stage_sheets"),
    ("subtitle_scan", "rev.stage_subtitle_scan"),
    ("sheet_scan", "rev.stage_sheet_scan"),
    ("candidates", "rev.stage_candidates"),
    ("refine", "rev.stage_refine"),
    ("report", "rev.stage_report"),
])
STAGE_LABELS_AR = STAGES.texts()          # stage key -> label (current language)

# Defaults.  Optional cfg keys (not shown in the settings page) override some of them:
# review_chunk_cues, review_sheets_per_request, review_sheet_cols, review_sheet_rows,
# review_sheet_thumb_w (tests use small sheets); review_violence comes from config.DEFAULTS.
CHUNK_CUES = 350            # cues per subtitle request
CHUNK_OVERLAP = 5           # cues of the previous chunk repeated as context (an exchange may span chunks)
SHEETS_PER_REQUEST = 3
SHEET_COLS, SHEET_ROWS, SHEET_THUMB_W = 9, 7, 170
SHEET_MIN_SPACING, SHEET_MAX_GAP = 1.0, 4.0
CONTEXT_LINES = 250         # dialogue lines given with one sheet request
CANDIDATE_GAP = 3.0         # merge candidates of a group that are <= 3 s apart
REFINE_PAD = 4.0            # refine window = [start - 4, end + 4] ...
REFINE_MAX_EXTEND = 12.0    # ... extended to the keyframe before / after the moment (at most 12 s)
REFINE_WINDOW = 60.0        # seconds per dense-row image
REFINE_ROW_FRAMES = 60      # keyframes per dense-row image (6 rows of 10)
REFINE_COLS, REFINE_THUMB_W = 10, 200
REFINE_MAX_IMAGES = 19      # dense rows per request (+ the zoom sheet = at most 20 image blocks, below the
                            # API's stricter "many-image" limit); longer candidates are refined in parts
REFINE_CONTEXT_LINES = 150
ZOOM_MAX, ZOOM_COLS, ZOOM_WIDTH = 6, 3, 640
ZOOM_GAP_MIN = 2.0          # a visual moment whose previous keyframe is further back gets zoom frames there
MAX_ATTEMPTS = 3            # tries per request before it counts as failed
MAX_CONSECUTIVE_FAILURES = 3
SPLIT_MIN_CUES = 24         # a refused chunk with more cues than this is split into 3 parts

USAGE_KEYS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens",
              "usd", "usd_equivalent", "requests")

AR = Texts({
    "no_video": "rev.no_video",
    "no_keyframes": "rev.no_keyframes",
    "no_sheets": "rev.no_sheets",
    "no_subs": "rev.no_subs",
    "pgs_only": "rev.pgs_only",
    "partial_subs": "rev.partial_subs",
    "sidecar_error": "rev.sidecar_error",
    "subs_extract_failed": "rev.subs_extract_failed",
    "visual_refused": "rev.visual_refused",
    "visual_failed": "rev.visual_failed",
    "subtitle_refused": "rev.subtitle_refused",
    "subtitle_failed": "rev.subtitle_failed",
    "unverified": "rev.unverified",
    "violence_unrefined": "rev.violence_unrefined",
    "subs_used": "rev.subs_used",
    "subs_none": "rev.subs_none",
    "done": "rev.done",
    "cancelled": "rev.cancelled",
    "movie_missing": "rev.movie_missing",
    "ffmpeg": "rev.ffmpeg",
    "disk": "rev.disk",
    "unexpected": "rev.unexpected",
    "scan_subs": "rev.scan_subs",
    "scan_sheets": "rev.scan_sheets",
    "refining": "rev.refining",
})

# errors after which the whole review stops (the next run resumes): waiting a minute cannot fix them
_FATAL_KEYS = ("cli_limit", "rate_limit", "spend_limit", "cli_credits")


def _is_fatal(message: str) -> bool:
    """True for an engine message in _FATAL_KEYS, in whatever language it was written."""
    return any(message == engine_mod.AR.text(k, code) for k in _FATAL_KEYS for code in i18n.codes())


class ReviewError(Exception):
    """The review cannot continue. ``message_ar`` is shown in the UI; ``detail`` is technical."""

    def __init__(self, message_ar: str, detail: str = ""):
        super().__init__(detail or message_ar)
        self.message_ar = message_ar
        self.detail = detail


def error_message_ar(exc: BaseException) -> str:
    """Arabic message for an exception raised by run_review (for the web UI)."""
    if isinstance(exc, util.Cancelled):
        return AR["cancelled"]
    msg = getattr(exc, "message_ar", None)
    if msg:
        return str(msg)
    if isinstance(exc, FileNotFoundError):
        return AR["movie_missing"]
    if isinstance(exc, util.FFError):
        return AR["ffmpeg"]
    if isinstance(exc, OSError):
        return AR["disk"]
    return AR["unexpected"]


# ============================================================================ small helpers

def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _digest(obj) -> str:
    data = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha1(data.encode("utf-8")).hexdigest()[:20]


def _file_digest(path) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()[:20]


def _norm_model(model) -> str:
    m = str(model or "").strip().lower()
    return engine_mod.MODEL_ALIASES.get(m, m)


_QUOTE_TAGS = re.compile(r"<[^<>]+>|\{[^{}]*\}")         # linear on a line of "<" / "{"
_QUOTE_PUNCT = re.compile("[\\s/\\-–—.,!?;:\"'«»…،؟‎‏‪-‮]+")


def _norm_quote(text) -> str:
    """Comparable form of a cue text or a quote: no tags, no line breaks / dashes / punctuation, lower case."""
    t = _QUOTE_TAGS.sub("", str(text or ""))
    return _QUOTE_PUNCT.sub(" ", t).strip().lower()


# never starts inside a run of spaces (linear); the last branch: "\N" right after another match
_QUOTE_JOINS = re.compile(r"(?<!\s)(?:\s+/\s+|\s*\n\s*|\s*\\N\s*)|\\N\s*")


def _quote_parts(text) -> list[str]:
    """Normalised cue texts of a quote that joins several cues ('Girl? / Boy?', as the subtitle prompt
    asks); [] for a quote of one cue."""
    pieces = [_norm_quote(p) for p in _QUOTE_JOINS.split(_QUOTE_TAGS.sub("", str(text or "")))]
    pieces = [p for p in pieces if p]
    return pieces if len(pieces) > 1 else []


def _cues_digest(cues) -> str:
    """Digest of the cues the review uses (times on the source timeline and texts)."""
    return _digest([[round(float(c[0]), 6), round(float(c[1]), 6), str(c[2])] for c in cues or ()])


def _float(value, default: float = 0.0) -> float:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return default
    return f if math.isfinite(f) else default


def _cfg_int(cfg: dict, key: str, default: int, lo: int = 1, hi: int = 10_000) -> int:
    try:
        v = int(cfg.get(key) or default)
    except (TypeError, ValueError):
        v = default
    return max(lo, min(hi, v))


def job_dir_for(movie_path, cfg: dict | None = None) -> Path:
    """The job folder of a movie: ``cfg["jobs_dir"]/<job id>`` when the given cfg names a jobs
    folder, else ``config.job_dir(movie)`` (created)."""
    custom = str((cfg or {}).get("jobs_dir") or "").strip()
    if custom:
        d = Path(custom) / util.sha1_file_id(movie_path)
        d.mkdir(parents=True, exist_ok=True)
        return d
    return config.job_dir(movie_path)


# ============================================================================ titles

_YEAR_TOKEN = re.compile(r"^\(?((?:19|20)[0-9]{2})\)?$")
# technical release tags (never ordinary English words, which may be part of a title)
_RELEASE_TAGS = {
    "2160p", "1080p", "1080i", "720p", "576p", "480p", "4k", "uhd", "fhd", "sdr", "hdr", "hdr10", "hdr10+",
    "dv", "dovi", "bluray", "blu-ray", "bdrip", "brrip", "bdremux", "remux", "web-dl", "webdl", "webrip",
    "hdtv", "dvdrip", "x264", "x265", "h264", "h265", "hevc", "avc", "av1", "10bit", "8bit", "aac", "ac3", "eac3",
    "dts", "truehd", "atmos", "ddp5", "dd5", "yify", "yts", "rarbg", "repack", "1080", "720", "2160", "264", "265",
}
_EDITION_WORDS = {"extended", "unrated", "uncut", "remastered", "theatrical", "directors", "director's", "cut",
                  "edition"}


def _clean_title(text: str) -> str:
    s = re.sub(r"[._]+", " ", str(text or "").strip())
    s = re.sub(r"[\[{][^\]}]*[\]}]?", " ", s)            # [group] {tags}
    tokens = s.split()
    cut = next((i for i, w in enumerate(tokens) if w.lower().strip("()") in _RELEASE_TAGS), len(tokens))
    tokens = tokens[:cut]
    year, at = None, None
    max_year = time.localtime().tm_year + 1
    for i, w in enumerate(tokens):                       # the last plausible year after the first word:
        m = _YEAR_TOKEN.match(w)                         # 'Blade Runner 2049 (2017)', '1917 (2019)'
        if i and m and int(m.group(1)) <= max_year:
            year, at = m.group(1), i
    if at is not None:
        tokens = tokens[:at]
    while tokens and tokens[-1].lower().strip("()-") in _EDITION_WORDS | {""}:
        tokens.pop()
    title = re.sub(r"\s+", " ", " ".join(tokens)).strip(" -([{")[:80].strip()
    if title and year:
        return f"{title} ({year})"
    return title


def movie_title(probe: dict | None, movie_path=None) -> str:
    """A readable movie title for the prompts: the container title tag or the file name without
    release tags, e.g. 'The.Movie.UNRATED.2011.720p.WEBRip.x265-GROUP' -> 'The Movie (2011)'."""
    probe = probe or {}
    raw = str(probe.get("title") or "")
    path = movie_path or probe.get("path") or ""
    stem = Path(str(path)).stem if path else ""
    for cand in (raw, stem):
        t = _clean_title(cand)
        if t:
            return t
    return ""


# ============================================================================ labels and items

def label_seconds(text) -> float | None:
    """A time label as written by the model -> seconds (None when it holds no usable time).

    Accepts 'HH:MM:SS.mmm', 'H:MM:SS.mmm', 'H:MM:SS', 'MM:SS(.mmm)', plain seconds, commas,
    surrounding text and Arabic-Indic digits (prompts.parse_label)."""
    t = prompts.parse_label(text)
    if t is None or not math.isfinite(t) or t < 0:
        return None
    return float(t)


def _label_digits(t: float) -> str:
    ms = int(round(float(t) * 1000))
    return f"{ms // 3600000:02d}{ms // 60000 % 60:02d}{ms // 1000 % 60:02d}{ms % 1000:03d}"


def repair_time(t: float | None, known, max_dist: int = 2) -> float | None:
    """Repair a misread label: the time in ``known`` whose 'HHMMSSmmm' digits differ from those of
    ``t`` in at most ``max_dist`` places (the closest one; None when there is none or it is ambiguous)."""
    if t is None:
        return None
    d0 = _label_digits(t)
    best, best_d, tie = None, max_dist + 1, False
    for k in sorted(set(float(x) for x in known or ())):
        dk = _label_digits(k)
        if len(dk) != len(d0):
            continue
        dist = sum(1 for a, b in zip(d0, dk) if a != b)
        if dist < best_d:
            best, best_d, tie = k, dist, False
        elif dist == best_d and best is not None and abs(k - best) > 1e-6:
            tie = True
    if best is None or tie:
        return None
    return best


def _repair_labels(finding: dict, keys, known, lo: float, hi: float, fmt) -> dict:
    """Copy of a finding whose labels outside [lo, hi] are replaced by a close known label."""
    f = dict(finding)
    for k in keys:
        t = label_seconds(f.get(k))
        if t is not None and lo <= t <= hi:
            continue
        fixed = repair_time(t, known) if t is not None else None
        if fixed is not None:
            f[k] = fmt(fixed)
    return f


def clamp_item(item: dict, duration: float, start: float = 0.0) -> dict | None:
    """Copy of an item with start/end clamped to the movie's own timeline [start, start + duration]
    (``start`` = the container start_time: every time of the review - keyframe labels, cues, items, cuts -
    is a source timestamp); None when it lies entirely before the first or after the last frame (or
    has no usable time)."""
    it = dict(item)
    s, e = _float(it.get("start"), -1.0), _float(it.get("end"), -1.0)
    if s < 0 and e < 0:
        return None
    if e < s:
        s, e = e, s
    t0 = _float(start)
    lo = max(0.0, t0)
    if lo > 0 and e < lo - 0.05:
        return None
    s = max(lo, s)
    end = t0 + duration if duration and duration > 0 else None
    if end is not None:
        if s >= end - 0.05:
            return None
        e = min(e, end)
    if e - s < 0.1:
        e = s + 1.0
        if end is not None:
            e = min(e, end)
    it["start"], it["end"] = round(s, 3), round(e, 3)
    return it


def fix_subtitle_times(item: dict, cues) -> dict:
    """Make a subtitle finding cover whole cues: a start inside a cue moves to the cue start, an
    end that equals a cue start (the model copied the wrong time) or lies inside a cue moves to
    that cue's end."""
    it = dict(item)
    s, e = float(it["start"]), float(it["end"])
    cl = [(float(c[0]), float(c[1])) for c in cues or () if not isinstance(c, str)]
    if not cl:
        return it
    ends = [b for _a, b in cl]
    if not any(abs(b - e) <= 0.05 for b in ends):
        for a, b in cl:
            if abs(a - e) <= 0.05 and b > e:            # end copied from the start of the last cue
                e = b
                break
    for a, b in cl:                                      # (50 ms tolerance: back-to-back cues touch)
        if a + 0.05 < s < b - 0.05:                      # start in the middle of a cue
            s = a
        if a + 0.05 < e < b - 0.05:                      # end in the middle of a cue
            e = b
    it["start"], it["end"] = round(min(s, e), 3), round(max(s, e), 3)
    return it


def chunk_cues(cues, size: int = CHUNK_CUES, overlap: int = CHUNK_OVERLAP) -> list[dict]:
    """Split cues into balanced chunks of about ``size`` cues.

    Returns ``[{"n", "a", "b", "cues"}]``: the chunk owns ``cues[a:b]``; ``"cues"`` also starts with
    up to ``overlap`` cues of the previous chunk as context."""
    cues = list(cues or [])
    n = len(cues)
    if not n:
        return []
    size = max(1, int(size))
    parts = max(1, math.ceil(n / size))
    per = math.ceil(n / parts)
    out = []
    for i in range(parts):
        a, b = i * per, min(n, (i + 1) * per)
        if a >= n:
            break
        a0 = max(0, a - overlap) if i else 0
        out.append({"n": len(out) + 1, "a": a, "b": b, "cues": cues[a0:b]})
    return out


def _split_chunk(chunk: dict, all_cues, parts: int = 3) -> list[dict]:
    a, b = chunk["a"], chunk["b"]
    n = b - a
    per = max(1, math.ceil(n / parts))
    out = []
    for j in range(parts):
        x, y = a + j * per, min(b, a + (j + 1) * per)
        if x >= y:
            break
        x0 = max(0, x - CHUNK_OVERLAP) if x > 0 else 0
        out.append({"n": chunk["n"], "part": len(out) + 1, "a": x, "b": y, "cues": list(all_cues[x0:y])})
    return out


def choose_review_source(probe: dict, extracted, sidecars) -> tuple[dict | None, list[str], list[dict]]:
    """The subtitle used by the review (DESIGN §5.4 stage 2): ``sidecar.rank_sources(..., "review")``
    first non-empty source (English SDH > English > any; embedded and external together).

    Returns ``(source | None, warnings_ar, ranked sources)``.  No text subtitle at all (or image
    subtitles only) -> None and a warning (in the current language; review_source_notes gives the keys)."""
    ranked = [s for s in sidecar.rank_sources(probe or {}, extracted or {}, sidecars or [], "review")
              if int(s.get("cues") or 0) > 0]
    warnings = [AR.text(name, None, **kw) for name, kw in review_source_notes(probe, sidecars, ranked)]
    if not ranked:
        return None, warnings, []
    return _source_brief(ranked[0]), warnings, ranked


def review_source_notes(probe: dict, sidecars, ranked) -> list[tuple[str, dict]]:
    """The notes of :func:`choose_review_source` as ``(name in AR, placeholders)``: the subtitle stage keeps
    them in its cache, so the report says them in its own language (a review made again in another
    language reuses the cached subtitles)."""
    notes = [("sidecar_error", {"name": sc.get("name") or Path(str(sc.get("path", ""))).name})
             for sc in sidecars or [] if sc.get("error")]
    if not ranked:
        image_subs = any(not s.get("text") for s in (probe or {}).get("subtitles") or [])
        notes.insert(0, ("pgs_only" if image_subs else "no_subs", {}))
    elif ranked[0].get("forced"):
        notes.append(("partial_subs", {}))
    return notes


def _source_brief(src: dict) -> dict:
    keys = ("id", "kind", "index", "path", "language", "title", "label_ar", "cues", "hearing_impaired", "forced",
            "name")
    return {k: (str(src[k]) if k == "path" and src.get(k) is not None else src.get(k)) for k in keys if k in src}


# ============================================================================ refine geometry

def refine_rows(kf_index, a: float, b: float, window: float = REFINE_WINDOW,
                max_frames: int = REFINE_ROW_FRAMES) -> list[dict]:
    """Dense-row images for the window [a, b]: ``[{"a", "b", "times"}]`` where ``times`` are exactly
    the keyframes ``frames.dense_row(job, kf_index, a, b)`` tiles.

    The window is split into equal parts of at most ``window`` seconds and every part into images
    of at most ``max_frames`` keyframes.  Parts without a keyframe are skipped; a window without any
    keyframe gives one image with the nearest keyframe before and after it (as dense_row does)."""
    kf = sorted((float(e["t"]) for e in kf_index or ()))
    if not kf:
        return []
    inside = [t for t in kf if a <= t <= b]
    if not inside:
        before = [t for t in kf if t < a]
        after = [t for t in kf if t > b]
        times = ([before[-1]] if before else []) + ([after[0]] if after else [])
        return [{"a": a, "b": b, "times": times}] if times else []
    n = max(1, math.ceil((b - a) / max(1.0, window) - 1e-9))
    step = (b - a) / n
    rows = []
    for i in range(n):
        lo, hi = a + i * step, a + (i + 1) * step
        last = i == n - 1
        part = [t for t in inside if lo <= t and (t <= hi if last else t < hi)]
        if not part:
            continue
        per = math.ceil(len(part) / math.ceil(len(part) / max(1, max_frames)))     # balanced images
        for k in range(0, len(part), per):
            chunk = part[k:k + per]
            rows.append({"a": chunk[0], "b": chunk[-1], "times": chunk})
    return rows


def zoom_points(start: float, end: float, n_max: int = ZOOM_MAX) -> list[float]:
    """Up to ``n_max`` evenly spread times inside [start, end] (about one per second, at least 2
    for a moment longer than a second) for the zoom frames."""
    s, e = float(start), float(end)
    if e < s:
        s, e = e, s
    d = e - s
    if d <= 0.05:
        return [round(s, 3)]
    n = int(min(n_max, max(1 if d < 1.0 else 2, math.ceil(d))))
    return [round(s + (i + 0.5) * d / n, 3) for i in range(n)]


def pick_thumbs(item: dict, kf_times: list[float], kf_files: list[str], n: int = 2) -> list[str]:
    """Report thumbnails of an item: up to ``n`` keyframe images inside [start, end], the ones
    nearest to 1/3 and 2/3 of the moment (for n=2), else the keyframe nearest to its middle.
    Paths are relative to the job folder (``kf/s3/kf_00123.jpg``)."""
    if not kf_times:
        return []
    s, e = float(item["start"]), float(item["end"])
    i0, i1 = bisect_left(kf_times, s - 1e-6), bisect_right(kf_times, e + 1e-6)
    idx = list(range(i0, i1))
    if not idx:
        mid = (s + e) / 2
        j = bisect_left(kf_times, mid)
        cands = [k for k in (j - 1, j) if 0 <= k < len(kf_times)]
        idx = [min(cands, key=lambda k: abs(kf_times[k] - mid))] if cands else []
    elif len(idx) > n:
        picks = []
        for q in range(n):
            target = s + (e - s) * (q + 1) / (n + 1)
            picks.append(min((k for k in idx if k not in picks), key=lambda k: abs(kf_times[k] - target)))
        idx = sorted(picks)
    return ["kf/" + str(kf_files[k]).replace("\\", "/") for k in idx[:n]]


# ============================================================================ progress plan

class _Plan:
    """Maps the stages onto the progress bar by expected duration.  Each stage gets the share of
    the remaining bar that its weight has among the remaining stages, so the weights of later
    stages can be refined while the review runs and the bar never moves back."""

    def __init__(self, progress):
        self.progress = progress
        self.order = [k for k, _l in STAGES]
        self.weights = {k: 1.0 for k in self.order}
        self.pos = 0.0
        self.lo = self.hi = 0.0

    def set(self, stage: str, weight: float) -> None:
        self.weights[stage] = max(0.02, float(weight))

    def begin(self, stage: str) -> tuple[float, float]:
        i = self.order.index(stage)
        rest = sum(self.weights[k] for k in self.order[i:])
        self.lo = self.pos
        self.hi = self.lo + (1.0 - self.lo) * (self.weights[stage] / rest if rest > 0 else 1.0)
        self.hi = min(1.0, self.hi)
        return self.lo, self.hi

    def at(self, frac: float) -> None:
        f = self.lo + (self.hi - self.lo) * min(1.0, max(0.0, float(frac)))
        self.progress.set(fraction=max(self.progress.fraction, f))

    def end(self) -> None:
        self.pos = self.hi
        self.progress.set(fraction=max(self.progress.fraction, self.hi))


# ============================================================================ the review run

class _Review:
    """One run of the review pipeline over one movie (see the module docstring)."""

    def __init__(self, movie: Path, progress, cfg: dict, engine, job: Path, *, fresh: bool,
                 retry_refused: bool):
        self.movie = movie
        self.progress = progress
        self.cfg = cfg
        self.engine = engine
        self.job = job
        self.rdir = job / "review"
        self.fresh = bool(fresh)
        self.retry_refused = bool(retry_refused)
        # the language of the report texts (titles / descriptions written by Claude, summary, warnings):
        # the interface language when the review starts
        self.lang = i18n.language()
        effort = str(cfg.get("effort") or "high")
        self.effort = effort if effort in engine_mod.EFFORTS else "high"
        self.engine_id = {"model": _norm_model(getattr(engine, "model", "") or getattr(engine, "name", "")),
                          "effort": self.effort}
        self.workers = self._workers()
        self.plan = _Plan(progress)
        self.refine_violence = bool(cfg.get("review_violence", True))
        self.chunk_size = _cfg_int(cfg, "review_chunk_cues", CHUNK_CUES, 5)
        self.per_request = _cfg_int(cfg, "review_sheets_per_request", SHEETS_PER_REQUEST, 1, 10)
        self.sheet_cols = _cfg_int(cfg, "review_sheet_cols", SHEET_COLS, 1, 20)
        self.sheet_rows = _cfg_int(cfg, "review_sheet_rows", SHEET_ROWS, 1, 20)
        self.sheet_thumb_w = _cfg_int(cfg, "review_sheet_thumb_w", SHEET_THUMB_W, 64, 640)
        self._lock = threading.Lock()
        self._media = threading.Semaphore(1)      # one candidate's ffmpeg work at a time (4K decoders are big)
        self._failures = 0
        self._usage_mark = self._usage_now()
        self._system_digest = _digest(prompts.system_prompt(self.lang))
        # results of the stages
        self.probe: dict = {}
        self.duration = 0.0
        self.t0 = 0.0             # container start_time: the source timeline runs over [t0, t0 + duration]
        self.title = ""
        self.subs: dict = {}
        self.source: dict | None = None
        self.cues: list = []
        self.cues_digest = ""
        self.cue_shift = 0.0      # seconds added to the review subtitle's times (sidecar -> source timeline)
        self.kf_index: list[dict] = []
        self.kf_times: list[float] = []
        self.kf_files: list[str] = []
        self._kf_shot: list[bool] = []
        self.kf_digest = ""
        self.sheets: list[dict] = []
        self.cell_times: list[float] = []
        self.sub_scan: dict = {}
        self.sheet_scan: dict = {}
        self.candidates: dict = {}
        self.refined: dict = {}
        self._refine_cache: dict = {}

    # ------------------------------------------------------------------ plumbing
    def _workers(self) -> int:
        mp = getattr(self.engine, "max_parallel", None)
        try:
            mp = int(mp)
        except (TypeError, ValueError):
            mp = 0
        if mp > 0:
            return mp
        n = _cfg_int(self.cfg, "parallel_requests", 3, 1, 32)
        return min(2, n) if getattr(self.engine, "name", "") == "claude_cli" else n

    def log(self, msg: str) -> None:
        self.progress.log(msg)

    def _load(self, path: Path, key: str) -> dict | None:
        """A stage result written by this pipeline version with the same key (None otherwise)."""
        data = util.read_json(path)
        if isinstance(data, dict) and data.get("version") == PIPELINE_VERSION and data.get("key") == key:
            return data
        return None

    def _stage(self, key: str, fn):
        self.progress.check_cancel()
        lo, _hi = self.plan.begin(key)
        self.progress.set(stage=key, fraction=max(self.progress.fraction, lo),
                          message_ar=STAGE_LABELS_AR[key] + "…")
        t0 = time.monotonic()
        result = fn()
        self.plan.end()
        self.log(f"stage {key}: done in {time.monotonic() - t0:.1f} s")
        self._flush_costs()
        return result

    def run(self) -> dict:
        if not self.progress.stages:
            self.progress.stages = [list(s) for s in STAGES]
        self.rdir.mkdir(parents=True, exist_ok=True)
        self.log(f"review: {self.movie} -> job {self.job}; engine {getattr(self.engine, 'name', '?')} "
                 f"model {self.engine_id['model']} effort {self.effort}, {self.workers} parallel request(s)")
        try:
            self._stage("probe", self.stage_probe)
            self._initial_weights()
            self._stage("subs", self.stage_subs)
            self._stage("keyframes", self.stage_keyframes)
            self._stage("sheets", self.stage_sheets)
            self._stage("subtitle_scan", self.stage_subtitle_scan)
            self._stage("sheet_scan", self.stage_sheet_scan)
            self._stage("candidates", self.stage_candidates)
            self._stage("refine", self.stage_refine)
            rep = self._stage("report", self.stage_report)
        finally:
            self._flush_costs()
        self.progress.set(stage="report", fraction=1.0, message_ar=AR["done"])
        return rep

    # ------------------------------------------------------------------ costs
    def _usage_now(self) -> dict:
        u = getattr(self.engine, "usage", None)
        if not isinstance(u, dict):
            return {k: 0 for k in USAGE_KEYS}
        return {k: u.get(k, 0) or 0 for k in USAGE_KEYS}

    def _flush_costs(self) -> None:
        """Add the engine usage since the last flush to review/costs.json (kept across runs)."""
        with self._lock:
            now = self._usage_now()
            delta = {k: now[k] - self._usage_mark.get(k, 0) for k in USAGE_KEYS}
            self._usage_mark = now
        if not any(delta.values()):
            return
        path = self.rdir / "costs.json"
        data = util.read_json(path, {}) or {}
        total = dict(data.get("total") or {})
        for k in USAGE_KEYS:
            v = total.get(k, 0) + delta[k]
            total[k] = round(v, 6) if k in ("usd", "usd_equivalent") else int(v)
        runs = list(data.get("runs") or [])[-200:]
        runs.append({"time": _now(), "engine": getattr(self.engine, "name", ""), "model": self.engine_id["model"],
                     **{k: (round(delta[k], 6) if k in ("usd", "usd_equivalent") else int(delta[k]))
                        for k in USAGE_KEYS}})
        util.write_json(path, {"total": total, "runs": runs})

    def _costs_total(self) -> dict:
        total = (util.read_json(self.rdir / "costs.json", {}) or {}).get("total") or {}
        out = {"input_tokens": int(total.get("input_tokens", 0)), "output_tokens": int(total.get("output_tokens", 0)),
               "cache_read_input_tokens": int(total.get("cache_read_input_tokens", 0)),
               "cache_creation_input_tokens": int(total.get("cache_creation_input_tokens", 0)),
               "usd_estimate": round(_float(total.get("usd")), 4), "requests": int(total.get("requests", 0))}
        if _float(total.get("usd_equivalent")) > 0:
            out["usd_equivalent"] = round(_float(total.get("usd_equivalent")), 4)
        return out

    # ------------------------------------------------------------------ AI requests
    def _failed_definitively(self, err) -> None:
        with self._lock:
            self._failures += 1
            many = self._failures >= MAX_CONSECUTIVE_FAILURES
        if many:
            self.log(f"{MAX_CONSECUTIVE_FAILURES} requests in a row failed: stopping the review")
            raise err

    def _ask(self, *, tag: str, key: str, store: Path, schema: dict, request, cache: dict | None = None) -> dict:
        """One AI request with the pipeline's cache and failure policy.

        ``request``: ``(system, prompt, images)`` or a callable returning ``(system, prompt, images,
        extra)`` (called only when no stored answer can be used; ``extra`` is kept in the record).
        Returns the record ``{"status": "ok"|"refused"|"failed", "result", "message_ar", ...}``.
        """
        if not self.fresh:
            rec = cache.get(key) if cache is not None else None
            if rec is None:
                rec = util.read_json(store)
            if isinstance(rec, dict) and rec.get("version") == PIPELINE_VERSION and rec.get("key") == key:
                if rec.get("status") == "ok":
                    return rec
                if rec.get("status") == "refused" and not self.retry_refused:
                    if not engine_mod.is_network_error_text(rec.get("detail")):
                        return rec
                    # older versions stored network failures of the CLI ("Connection refused") as refusals
                    self.log(f"{tag}: the stored refusal was a network failure - asking again")
        self.progress.check_cancel()
        extra = {}
        if callable(request):
            system, prompt, images, extra = request()
        else:
            system, prompt, images = request
        base = {"version": PIPELINE_VERSION, "key": key, "tag": tag, "created": _now(),
                "schema": schemas.name_of(schema) or "custom", **(extra or {})}
        last = None
        rec = None
        for attempt in range(1, MAX_ATTEMPTS + 1):
            self.progress.check_cancel()
            try:
                result = self.engine.run(system=system, prompt=prompt, images=list(images or ()), schema=schema,
                                         effort=self.effort, tag=tag, use_cache=not self.fresh,
                                         progress=self.progress)
            except engine_mod.RefusalError as e:
                self.log(f"{tag}: refused ({e.detail or e.message_ar})")
                rec = dict(base, status="refused", attempts=attempt, message_ar=e.message_ar,
                           detail=str(e.detail)[:1000], category=getattr(e, "category", None))
                break
            except engine_mod.NotConfigured:
                raise
            except engine_mod.EngineError as e:
                if _is_fatal(e.message_ar):
                    raise
                last = e
                self.log(f"{tag}: attempt {attempt}/{MAX_ATTEMPTS} failed: {(e.detail or e.message_ar)[:300]}")
                continue
            rec = dict(base, status="ok", attempts=attempt, result=result)
            with self._lock:
                self._failures = 0
            break
        if rec is None:
            rec = dict(base, status="failed", attempts=MAX_ATTEMPTS,
                       message_ar=getattr(last, "message_ar", "") or engine_mod.AR["unexpected"],
                       detail=str(getattr(last, "detail", "") or last)[:1000])
        util.write_json(store, rec)
        if rec["status"] == "failed":
            self._failed_definitively(last)
        return rec

    def _parallel(self, jobs: list, fn, message_key: str) -> list:
        """Run ``fn(job)`` for every job on ``self.workers`` threads; results in job order.
        The first exception (NotConfigured, fatal error, Cancelled ...) stops the stage."""
        n = len(jobs)
        results = [None] * n
        if not n:
            return results
        self.plan.at(0.0)
        self.progress.set(message_ar=AR[message_key].format(done=0, total=n))
        ex = cf.ThreadPoolExecutor(max_workers=max(1, min(self.workers, n)), thread_name_prefix="review")
        try:
            futs = {ex.submit(fn, job): i for i, job in enumerate(jobs)}
            pending = set(futs)
            done = 0
            while pending:
                finished, pending = cf.wait(pending, timeout=0.25, return_when=cf.FIRST_COMPLETED)
                for f in finished:
                    results[futs[f]] = f.result()
                    done += 1
                    self.plan.at(done / n)
                    self.progress.set(message_ar=AR[message_key].format(done=done, total=n))
                if self.progress.cancelled:
                    self.progress.check_cancel()
        except BaseException:
            # running requests finish in the background and store their answers (used by the next run)
            ex.shutdown(wait=False, cancel_futures=True)
            raise
        ex.shutdown(wait=True)
        return results

    def _unreviewed(self, kind: str, start: float, end: float, rec: dict) -> dict:
        refused = rec.get("status") == "refused"
        reason = rec.get("message_ar") or ""
        if kind == "visual":
            text = AR["visual_refused"] if refused else AR["visual_failed"].format(reason=reason)
        else:
            text = AR["subtitle_refused"] if refused else AR["subtitle_failed"].format(reason=reason)
        return {"start": round(max(0.0, start), 3), "end": round(max(start, end), 3), "reason_ar": text,
                "kind": kind, "cause": "refused" if refused else "failed", "tag": rec.get("tag", ""),
                "detail": str(rec.get("detail") or "")[:300]}

    # ------------------------------------------------------------------ weights
    def _initial_weights(self) -> None:
        """Expected seconds per stage (only the proportions matter)."""
        dur = max(1.0, self.duration)
        size_gb = _float(self.probe.get("size")) / 1e9
        hevc = ((self.probe.get("video") or {}).get("codec") == "hevc")
        cues = _probe_cues(self.probe)
        w = max(1, self.workers)
        cells = dur / 3.0
        sheets = max(1, math.ceil(cells / (self.sheet_cols * self.sheet_rows)))
        p = self.plan
        p.set("probe", 0.3)
        p.set("subs", 1.0 + (size_gb * 3.0 if self.probe.get("subtitles") else 0.0))
        p.set("keyframes", 3.0 + size_gb * 4.0 + dur * (0.01 if hevc else 0.04))
        p.set("sheets", 1.0 + sheets * 0.3)
        p.set("subtitle_scan", math.ceil(cues / self.chunk_size) * 40.0 / w if cues else 0.1)
        p.set("sheet_scan", math.ceil(sheets / self.per_request) * 60.0 / w)
        p.set("candidates", 0.1)
        p.set("refine", max(1.0, dur / 300.0) * 45.0 / w)
        p.set("report", 0.3)

    # ------------------------------------------------------------------ 1 probe
    def stage_probe(self) -> None:
        path = self.job / "probe.json"
        st = self.movie.stat()
        data = util.read_json(path)
        same = False
        if isinstance(data, dict) and data.get("path"):
            try:
                same = (str(Path(data["path"]).resolve()).lower() == str(self.movie).lower()
                        and int(data.get("size") or -1) == st.st_size)
            except (OSError, ValueError, TypeError):
                same = False
        if same:
            self.log("probe: cached")
        else:
            data = probe_mod.probe(self.movie)
            util.write_json(path, data)
        if not data.get("video"):
            raise ReviewError(AR["no_video"], "no video stream")
        self._use_probe(data)
        self.log(f"probe: {self.duration:.1f} s from {self.t0:.3f} s, video {data['video'].get('codec')} "
                 f"{data['video'].get('width')}x{data['video'].get('height')}, title '{self.title}'")

    def _use_probe(self, data: dict) -> None:
        self.probe = data
        self.duration = _float(data.get("duration")) or _float((data.get("video") or {}).get("duration"))
        # exactly as the other parts read it (cutplan, cutter, sidecar offset of app.py): one timeline
        self.t0 = _float(data.get("start_time") or 0.0)
        self.title = movie_title(data, self.movie)

    @property
    def movie_start(self) -> float:
        """First time of the source timeline (never negative)."""
        return max(0.0, self.t0)

    @property
    def movie_end(self) -> float:
        """Last time of the source timeline (0 when the duration is unknown)."""
        return self.t0 + self.duration if self.duration > 0 else 0.0

    # ------------------------------------------------------------------ 2 subs
    def stage_subs(self) -> None:
        out = self.rdir / "subs.json"
        subs_dir = self.job / "subs"
        st = self.movie.stat()
        key = _digest({"v": PIPELINE_VERSION, "movie": [str(self.movie).lower(), st.st_size, int(st.st_mtime)],
                       "streams": [[s.get("index"), s.get("codec"), s.get("language"), s.get("title"),
                                    bool(s.get("forced")), bool(s.get("hearing_impaired"))]
                                   for s in self.probe.get("subtitles") or []],
                       "sidecars": _sidecar_signature(self.movie)})
        data = self._load(out, key)
        src = (data or {}).get("review_source")
        if data is not None and (src is None or Path(str(src.get("path") or "")).is_file()):
            self.log("subs: cached")
        else:
            lo, hi = self.plan.lo, self.plan.hi
            files, skipped, extra_warnings, extra_notes = {}, [], [], []
            if self.probe.get("subtitles"):
                try:
                    ex = tracks.extract_tracks(self.movie, self.probe, subs_dir, self.progress,
                                               fraction_range=(lo, lo + (hi - lo) * 0.9))
                except util.FFError as e:                 # keep going with the pictures (and sidecars)
                    self.log(f"subs: extraction of the embedded subtitles failed: {e}")
                    extra_warnings.append(AR["subs_extract_failed"])
                    extra_notes.append(("subs_extract_failed", {}))
                else:
                    files = dict(getattr(ex, "files", None) or ex)
                    skipped = list(getattr(ex, "skipped", []) or [])
            self.progress.check_cancel()
            try:
                sidecars = self._prepare_sidecars(subs_dir)
            except OSError as e:
                self.log(f"subs: external subtitle files could not be read: {e}")
                sidecars = []
            source, warnings, ranked = choose_review_source(self.probe, files, sidecars)
            if source and source.get("kind") == "external":
                sc = next((s for s in sidecars if s.get("id") == source.get("id")), None) or {}
                if sc.get("offset") is not None:      # the normalised copy is on the source timeline already
                    source["offset"] = _float(sc.get("offset"))
            warnings = extra_warnings + warnings
            notes = extra_notes + review_source_notes(self.probe, sidecars, ranked)
            data = {"version": PIPELINE_VERSION, "key": key, "created": _now(), "review_source": source,
                    "sources": [_source_brief(s) for s in ranked],
                    "sidecars": [{"id": s.get("id"), "name": s.get("name"), "language": s.get("language"),
                                  "cues": s.get("cues"), "error": s.get("error")} for s in sidecars],
                    "skipped": skipped, "warnings_ar": warnings, "warning_keys": [[n, kw] for n, kw in notes]}
            util.write_json(out, data)
        self.subs = data
        self.source = data.get("review_source")
        self._load_review_cues()
        if self.source:
            self.log(f"subs: review subtitle {self.source.get('id')} ({len(self.cues)} cues"
                     + (f", moved by {self.cue_shift:+.3f} s onto the source timeline" if self.cue_shift else "")
                     + f"): {self.source.get('path')}")
        else:
            self.log("subs: no text subtitle - the dialogue pass is skipped")
        self.plan.set("subtitle_scan", math.ceil(len(self.cues) / self.chunk_size) * 40.0 / max(1, self.workers)
                      if self.cues else 0.1)

    def _prepare_sidecars(self, subs_dir: Path) -> list[dict]:
        """sidecar.prepare_sidecars with the movie's start_time as ``offset``: the normalised
        ext_NN.srt then share the source timeline of the keyframes, embedded tracks and cuts."""
        return sidecar.prepare_sidecars(self.movie, subs_dir, offset=self.t0)

    def _sidecar_offset(self, src: dict) -> float | None:
        """The offset already applied to the normalised copy of an external review subtitle (None: the
        copy is on the player timeline, i.e. starts at 0). Read from the current sidecars.json - the
        record written together with the file - else from the choice recorded by the subs stage."""
        path = os.path.normcase(str(src.get("path") or ""))
        records = util.read_json(self.job / "subs" / "sidecars.json")
        for rec in records if isinstance(records, list) else []:
            if isinstance(rec, dict) and rec.get("srt") and os.path.normcase(str(rec["srt"])) == path:
                return None if rec.get("offset") is None else _float(rec.get("offset"))
        return None if src.get("offset") is None else _float(src.get("offset"))

    def _load_review_cues(self) -> None:
        """self.cues = the review subtitle on the source timeline. Embedded tracks are extracted with
        -copyts (source timestamps); a sidecar file is timed like a player shows the movie (from 0), so it
        is moved by start_time unless its normalised copy already was (the sidecar's ``offset``)."""
        self.cues, self.cues_digest, self.cue_shift = [], "", 0.0
        if not self.source:
            return
        cues = _read_cues(self.source["path"])
        shift = 0.0
        if self.source.get("kind") == "external":
            applied = self._sidecar_offset(self.source)
            shift = self.t0 - (applied or 0.0)
            if abs(shift) < 5e-4:
                shift = 0.0
        if shift:
            cues = [srt.Cue(round(c.start + shift, 6), round(c.end + shift, 6), c.text) for c in cues]
        self.cues, self.cue_shift = cues, shift
        self.cues_digest = _cues_digest(cues)

    # ------------------------------------------------------------------ 3 keyframes
    def stage_keyframes(self) -> None:
        kf = frames.extract_keyframes(self.movie, self.probe, self.job, self.progress,
                                      progress_span=(self.plan.lo, self.plan.hi))
        if not kf:
            raise ReviewError(AR["no_keyframes"], "no keyframe thumbnails")
        self.kf_index = sorted(kf, key=lambda e: e["t"])
        self.kf_times = [float(e["t"]) for e in self.kf_index]
        self.kf_files = [str(e["file"]) for e in self.kf_index]
        self.kf_digest = _digest([[round(t, 6), f] for t, f in zip(self.kf_times, self.kf_files)])
        self._kf_shot = [bool(e.get("shot_start")) for e in self.kf_index]
        if self.duration <= 0:
            self.duration = max(1.0, self.kf_times[-1] + 1.0 - self.t0)

    # ------------------------------------------------------------------ 4 sheets
    def stage_sheets(self) -> None:
        sheets = frames.build_sheets(self.job, self.kf_index, self.progress, cols=self.sheet_cols,
                                     rows=self.sheet_rows, thumb_w=self.sheet_thumb_w,
                                     min_spacing=SHEET_MIN_SPACING, max_gap=SHEET_MAX_GAP,
                                     progress_span=(self.plan.lo, self.plan.hi))
        if not sheets:
            raise ReviewError(AR["no_sheets"], "no contact sheets")
        self.sheets = sheets
        self.cell_times = sorted({float(t) for s in sheets for t in s.get("cells") or []})
        batches = math.ceil(len(sheets) / self.per_request)
        self.plan.set("sheet_scan", batches * 60.0 / max(1, self.workers))
        self.log(f"sheets: {len(sheets)} sheet(s), {len(self.cell_times)} cells, {batches} request(s)")

    # ------------------------------------------------------------------ 5 subtitle scan
    def _request_key(self, schema_name: str, system: str, prompt: str, images=()) -> str:
        return _digest({"engine": self.engine_id, "schema": schema_name, "system": _digest(system),
                        "prompt": _digest(prompt), "images": [_file_digest(p) for p in images]})

    def _span_key(self) -> list:
        """The movie's timeline [start_time, duration]: items are clamped to it (part of the stage keys)."""
        return [round(self.t0, 6), round(self.duration, 3)]

    def _scan_chunk_request(self, chunk: dict, parts: int) -> dict:
        part = chunk.get("part")
        tag = f"subtitle_scan_{chunk['n']:03d}" + (f"_part{part}" if part else "")
        system, prompt = prompts.subtitle_scan_prompt(chunk["cues"], title=self.title, lang=self.lang,
                                                      part=None if part else chunk["n"],
                                                      parts=None if part else parts)
        key = self._request_key("SUBTITLE_SCAN", system, prompt)
        store = self.rdir / "subtitle_scan" / (tag.replace("subtitle_scan_", "chunk_") + ".json")
        return self._ask(tag=tag, key=key, store=store, schema=schemas.SUBTITLE_SCAN,
                         request=(system, prompt, []))

    def _scan_chunk(self, job) -> list:
        chunk, parts = job
        rec = self._scan_chunk_request(chunk, parts)
        if rec["status"] == "refused" and chunk["b"] - chunk["a"] > SPLIT_MIN_CUES:
            self.log(f"{rec['tag']}: refused, trying it in 3 smaller parts")
            return [(sub, self._scan_chunk_request(sub, parts)) for sub in _split_chunk(chunk, self.cues)]
        return [(chunk, rec)]

    def _subtitle_items(self, result: dict, cues) -> list[dict]:
        own = [c for c in cues if not isinstance(c, str)]
        if not own:
            return []
        known = sorted({float(c[0]) for c in own} | {float(c[1]) for c in own})
        lo, hi = own[0][0] - 2.0, max(c[1] for c in own) + 2.0
        findings = [_repair_labels(f, ("start", "end"), known, lo, hi, util.hms_ms)
                    for f in (result or {}).get("findings") or []]
        items = prompts.interpret_subtitle_scan({"findings": findings}, cues=own, lang=self.lang)
        if len(items) < len(findings):
            self.log(f"subtitle scan: {len(findings) - len(items)} finding(s) without a usable time were ignored")
        return [fix_subtitle_times(i, own) for i in items]

    def stage_subtitle_scan(self) -> None:
        out = self.rdir / "subtitle_scan.json"
        if not self.cues:
            self.sub_scan = {"version": PIPELINE_VERSION, "key": "none", "skipped": True, "chunks": [],
                             "items": [], "unreviewed": [], "hash": _digest([])}
            util.write_json(out, self.sub_scan)
            return
        chunks = chunk_cues(self.cues, self.chunk_size, CHUNK_OVERLAP)
        key = _digest({"v": PIPELINE_VERSION, "post": POST_VERSION, "engine": self.engine_id, "title": self.title,
                       "cues": self.cues_digest, "chunks": [[c["a"], c["b"]] for c in chunks],
                       "system": self._system_digest, "span": self._span_key()})
        data = None if self.fresh else self._load(out, key)
        if data is not None and self._stage_complete(data.get("chunks")):
            self.log(f"subtitle_scan: cached ({len(data.get('items') or [])} finding(s))")
            self.sub_scan = data
            return
        self.log(f"subtitle_scan: {len(self.cues)} cues in {len(chunks)} request(s)")
        results = self._parallel([(c, len(chunks)) for c in chunks], self._scan_chunk, "scan_subs")
        items, unreviewed, summary = [], [], []
        for outcomes in results:
            for part, rec in outcomes:
                own = self.cues[part["a"]:part["b"]]
                summary.append({"tag": rec.get("tag"), "status": rec["status"], "first": part["a"], "last": part["b"] - 1,
                                "start": round(own[0][0], 3), "end": round(own[-1][1], 3)})
                if rec["status"] == "ok":
                    items += self._subtitle_items(rec.get("result"), part["cues"])
                else:
                    unreviewed.append(self._unreviewed("subtitle", own[0][0], max(c[1] for c in own), rec))
        items = [i for i in (clamp_item(x, self.duration, self.t0) for x in items) if i is not None]
        self.sub_scan = {"version": PIPELINE_VERSION, "key": key, "created": _now(), "source": self.source.get("id"),
                         "chunks": summary, "items": items, "unreviewed": unreviewed,
                         "hash": _digest([items, unreviewed])}
        util.write_json(out, self.sub_scan)
        self.log(f"subtitle_scan: {len(items)} finding(s), {len(unreviewed)} part(s) not reviewed")

    def _stage_complete(self, entries) -> bool:
        """A cached AI stage is reused unless it has failed requests (or refused ones with retry_refused)."""
        for e in entries or []:
            st = e.get("status")
            if st == "failed" or (st == "refused" and self.retry_refused):
                return False
        return True

    # ------------------------------------------------------------------ 6 sheet scan
    def _sheet_end(self, k: int) -> float:
        """End of the time span sheet k (0-based) stands for: the next sheet's first cell (the last
        sheet: the end of the movie, start_time + duration)."""
        if k + 1 < len(self.sheets):
            return float(self.sheets[k + 1]["first_t"])
        return max(float(self.sheets[k]["last_t"]), self.movie_end)

    def _sheet_image(self, entry: dict) -> Path:
        rel = entry.get("rel") or ("sheets/" + str(entry["file"]))
        return self.job / rel

    def _scan_sheets_request(self, ks: list[int], tag: str) -> dict:
        entries = [self.sheets[k] for k in ks]
        a, b = float(entries[0]["first_t"]), self._sheet_end(ks[-1])
        lines = prompts.cue_lines(self.cues, a, b, limit=CONTEXT_LINES) if self.cues else None
        system, prompt = prompts.sheet_scan_prompt(entries, subtitle_lines=lines, title=self.title,
                                                   cols=self.sheet_cols, lang=self.lang)
        images = [self._sheet_image(e) for e in entries]
        key = self._request_key("SHEET_SCAN", system, prompt, images)
        store = self.rdir / "sheet_scan" / (tag.replace("sheet_scan_", "") + ".json")
        return self._ask(tag=tag, key=key, store=store, schema=schemas.SHEET_SCAN, request=(system, prompt, images))

    def _scan_batch(self, job) -> list:
        n, ks = job
        rec = self._scan_sheets_request(ks, f"sheet_scan_{n:03d}")
        if rec["status"] == "refused" and len(ks) > 1:
            self.log(f"{rec['tag']}: refused, trying its sheets one by one")
            return [([k], self._scan_sheets_request([k], f"sheet_scan_single_{k + 1:03d}")) for k in ks]
        return [(ks, rec)]

    def _sheet_items(self, result: dict, ks: list[int]) -> list[dict]:
        entries = [self.sheets[k] for k in ks]
        cells = sorted({float(t) for e in entries for t in e.get("cells") or []})
        lo, hi = float(entries[0]["first_t"]) - 1.0, float(entries[-1]["last_t"]) + 1.0
        findings = [_repair_labels(f, ("first_label", "last_label"), cells, lo, hi, prompts.label)
                    for f in (result or {}).get("findings") or []]
        items = prompts.interpret_sheet_scan({"findings": findings}, cell_times=self.cell_times, lang=self.lang)
        if len(items) < len(findings):
            self.log(f"sheet scan: {len(findings) - len(items)} finding(s) without a usable label were ignored")
        return items

    def stage_sheet_scan(self) -> None:
        out = self.rdir / "sheet_scan.json"
        batches = [(i // self.per_request + 1, list(range(i, min(len(self.sheets), i + self.per_request))))
                   for i in range(0, len(self.sheets), self.per_request)]
        key = _digest({"v": PIPELINE_VERSION, "post": POST_VERSION, "engine": self.engine_id, "title": self.title,
                       "cues": self.cues_digest, "per": self.per_request, "cols": self.sheet_cols,
                       "system": self._system_digest, "span": self._span_key(),
                       "sheets": [[s["file"], s.get("cells"), _file_digest(self._sheet_image(s))] for s in self.sheets]})
        data = None if self.fresh else self._load(out, key)
        if data is not None and self._stage_complete(data.get("requests")):
            self.log(f"sheet_scan: cached ({len(data.get('items') or [])} finding(s))")
            self.sheet_scan = data
            return
        self.log(f"sheet_scan: {len(self.sheets)} sheet(s) in {len(batches)} request(s), {self.workers} in parallel")
        results = self._parallel(batches, self._scan_batch, "scan_sheets")
        items, unreviewed, summary = [], [], []
        for outcomes in results:
            for ks, rec in outcomes:
                a, b = float(self.sheets[ks[0]]["first_t"]), self._sheet_end(ks[-1])
                summary.append({"tag": rec.get("tag"), "status": rec["status"], "sheets": [k + 1 for k in ks],
                                "start": round(a, 3), "end": round(b, 3),
                                "notes_ar": ((rec.get("result") or {}).get("sheet_notes_ar") or "")})
                if rec["status"] == "ok":
                    items += self._sheet_items(rec.get("result"), ks)
                else:
                    unreviewed.append(self._unreviewed("visual", a, b, rec))
        items = [i for i in (clamp_item(x, self.duration, self.t0) for x in items) if i is not None]
        self.sheet_scan = {"version": PIPELINE_VERSION, "key": key, "created": _now(), "requests": summary,
                           "items": items, "unreviewed": unreviewed, "hash": _digest([items, unreviewed])}
        util.write_json(out, self.sheet_scan)
        self.log(f"sheet_scan: {len(items)} finding(s), {len(unreviewed)} part(s) not reviewed")

    # ------------------------------------------------------------------ 7 candidates
    def stage_candidates(self) -> None:
        out = self.rdir / "candidates.json"
        key = _digest({"v": PIPELINE_VERSION, "post": POST_VERSION, "sub": self.sub_scan.get("hash"),
                       "sheet": self.sheet_scan.get("hash"), "duration": round(self.duration, 3),
                       "span": self._span_key(), "gap": CANDIDATE_GAP})
        data = None if self.fresh else self._load(out, key)
        if data is None:
            raw = list(self.sub_scan.get("items") or []) + list(self.sheet_scan.get("items") or [])
            clamped = [i for i in (clamp_item(x, self.duration, self.t0) for x in raw) if i is not None]
            merged = report_mod.merge_items(clamped, gap=CANDIDATE_GAP)
            spoken = [i for i in clamped if i.get("source") == "subtitle"]
            for k, c in enumerate(merged, 1):
                c["cid"] = f"C{k:03d}"
                c["id"] = ""
                # the whole cues of its dialogue findings (whole cues: fix_subtitle_times): a confirmed
                # candidate always covers them (never sent to the AI, so no request key changes)
                speech = sorted({(float(i["start"]), float(i["end"])) for i in spoken
                                 if report_mod.group_of(i.get("category")) == c["group"]
                                 and i["start"] <= c["end"] + 1e-6 and i["end"] >= c["start"] - 1e-6})
                if speech:
                    c["speech"] = [[a, b] for a, b in speech]
            data = {"version": PIPELINE_VERSION, "key": key, "created": _now(), "candidates": merged,
                    "counts": {"subtitle": len(self.sub_scan.get("items") or []),
                               "visual": len(self.sheet_scan.get("items") or []),
                               "dropped": len(raw) - len(clamped), "candidates": len(merged)},
                    "hash": _digest(merged)}
            util.write_json(out, data)
        else:
            self.log("candidates: cached")
        self.candidates = data
        todo = [c for c in data["candidates"] if c["group"] != "violence" or self.refine_violence]
        self.plan.set("refine", max(0.1, len(todo) * 45.0 / max(1, self.workers)))
        by_group = {}
        for c in data["candidates"]:
            by_group[c["group"]] = by_group.get(c["group"], 0) + 1
        self.log(f"candidates: {len(data['candidates'])} {by_group}")

    # ------------------------------------------------------------------ 8 refine
    def _refine_parts(self, cand: dict) -> list[dict]:
        """A candidate, or consecutive parts of it when its window needs more than REFINE_MAX_IMAGES
        dense-row images (very long moments such as a battle)."""
        s, e = float(cand["start"]), float(cand["end"])
        a, b = self._refine_window(s, e)
        n_rows = len(refine_rows(self.kf_index, a, b))
        if n_rows <= REFINE_MAX_IMAGES:
            return [dict(cand)]
        n = math.ceil(n_rows / (REFINE_MAX_IMAGES * 0.75))
        step = (e - s) / n
        parts = []
        for j in range(n):
            p = dict(cand)
            p["start"], p["end"] = round(s + j * step, 3), round(s + (j + 1) * step, 3)
            p["cid"] = f"{cand['cid']}_p{j + 1}"
            parts.append(p)
        return parts

    def _refine_window(self, s: float, e: float) -> tuple[float, float]:
        """[a, b] = [s - 4, e + 4] within the movie, extended (at most 12 s) to the keyframe before / after
        the moment so that a clean frame on either side is always shown.

        s and e are rounded to the millisecond (items are), so the keyframe the moment starts / ends on
        can lie up to 0.5 ms on the other side of them: it never counts as the keyframe before / after.
        The bounds are rounded outwards, so the keyframes the window was extended to stay inside it
        (refine_rows / frames.dense_row keep a <= t <= b)."""
        kf = self.kf_times
        t0 = getattr(self, "t0", 0.0)
        a = max(0.0, t0, s - REFINE_PAD)
        b = e + REFINE_PAD
        if self.duration > 0:
            b = min(t0 + self.duration, b)
        i = bisect_left(kf, s - 5e-4) - 1                     # keyframe before the moment
        if 0 <= i < len(kf) and kf[i] < a and s - kf[i] <= REFINE_MAX_EXTEND:
            a = kf[i]
        j = bisect_right(kf, e + 5e-4)                        # keyframe after the moment
        if j < len(kf) and kf[j] > b and kf[j] - e <= REFINE_MAX_EXTEND:
            b = kf[j]
        lo = math.floor(a * 1000 + 1e-6) / 1000
        hi = math.ceil(max(a, b) * 1000 - 1e-6) / 1000
        return lo, max(lo, hi)

    def _prompt_candidate(self, cand: dict) -> dict:
        keys = ("category", "severity", "start", "end", "source", "description_ar", "title_ar", "quotes")
        c = {k: cand.get(k) for k in keys}
        c["quotes"] = list(cand.get("quotes") or [])[:6]
        cats = [x for x in (cand.get("categories") or []) if x in report_mod.CATEGORIES]
        if len(set(cats) | {c["category"]}) > 1:              # merged parts of several categories
            c["categories"] = cats
        return c

    def _gap_points(self, cand: dict, a: float) -> list[float]:
        """Zoom times between the last keyframe before a visual moment and its start, when they are more
        than 2 s apart: the first-pass start is the first thumbnail that showed the moment, which may have
        begun anywhere after the previous thumbnail - those frames would otherwise never be shown."""
        if cand.get("source") not in ("visual", "both"):
            return []
        s = float(cand["start"])
        i = bisect_left(self.kf_times, s - 5e-4) - 1
        if i < 0:
            return []
        prev = self.kf_times[i]
        gap = s - prev
        if gap <= ZOOM_GAP_MIN or gap > REFINE_MAX_EXTEND or prev < a - 1e-6:
            return []
        n = 1 if gap <= 3 * ZOOM_GAP_MIN else 2
        return [round(prev + gap * (k + 1) / (n + 1), 3) for k in range(n)]

    def _refine_plan(self, cand: dict) -> dict:
        s, e = float(cand["start"]), float(cand["end"])
        a, b = self._refine_window(s, e)
        rows = refine_rows(self.kf_index, a, b)
        gap = self._gap_points(cand, a)
        zoom = gap + [t for t in zoom_points(s, e, ZOOM_MAX - len(gap)) if t not in gap]
        zoom = [t for t in zoom if self.duration <= 0 or t < self.movie_end - 0.05]
        lines = prompts.cue_lines(self.cues, a, b, limit=REFINE_CONTEXT_LINES) if self.cues else []
        key = _digest({"v": PIPELINE_VERSION, "engine": self.engine_id, "title": self.title,
                       "cand": self._prompt_candidate(cand), "window": [a, b],
                       "rows": [r["times"] for r in rows], "zoom": zoom, "lines": lines, "system": self._system_digest,
                       "kf": self.kf_digest})
        return {"window": [a, b], "rows": rows, "zoom": zoom, "lines": lines, "key": key}

    def _exact_frames(self, times: list[float]) -> tuple[list[float], bool]:
        """The exact frame times zoom_frames will show for ``times`` (first frame with pts >= t - 0.5 ms),
        read from the packet list; (times, False) when they cannot be read."""
        if not times:
            return [], True
        stream = str((self.probe.get("video") or {}).get("index", "V:0"))
        out = []
        groups, cur = [], [times[0]]
        for t in times[1:]:
            if t - cur[0] > 30.0:
                groups.append(cur)
                cur = [t]
            else:
                cur.append(t)
        groups.append(cur)
        try:
            for g in groups:
                pk = nal.packets(self.movie, g[0] - 0.01, g[-1] + 0.6, stream, need_dts=False, margin=1.0)
                pts = sorted(p["pts"] for p in pk if not p.get("discard"))
                for t in g:
                    j = bisect_left(pts, t - 0.0005)
                    if j >= len(pts):
                        raise ValueError(f"no frame at {t}")
                    out.append(round(pts[j], 6))
        except (util.FFError, ValueError, OSError) as exc:
            self.log(f"refine: exact zoom frame times unavailable ({exc}); labels are approximate")
            return list(times), False
        return out, True

    def _refine_build(self, cand: dict, plan: dict, folder: Path):
        with self._media:
            self.progress.check_cancel()
            folder.mkdir(parents=True, exist_ok=True)
            for old in folder.glob("*.jpg"):
                old.unlink(missing_ok=True)
            images, rows_spec = [], []
            for k, row in enumerate(plan["rows"], 1):
                img = frames.dense_row(self.job, self.kf_index, row["a"], row["b"], folder / f"row_{k:02d}.jpg",
                                       cols=REFINE_COLS, thumb_w=REFINE_THUMB_W)
                images.append(img)
                rows_spec.append({"times": row["times"], "cols": max(1, min(REFINE_COLS, len(row["times"])))})
            zoom_spec, zoom_times = None, []
            if plan["zoom"]:
                zt, exact = self._exact_frames(plan["zoom"])
                try:
                    img = frames.zoom_frames(self.movie, self.probe, zt, folder / "zoom.jpg", cols=ZOOM_COLS,
                                             width=ZOOM_WIDTH)
                    images.append(img)
                    zoom_times = zt
                    zoom_spec = {"times": zt, "cols": max(1, min(ZOOM_COLS, len(zt))), "exact": exact}
                except (util.FFError, ValueError, OSError) as exc:
                    self.log(f"refine {cand['cid']}: zoom frames failed ({exc}); dense rows only")
        if not images:
            raise ReviewError(AR["no_keyframes"], f"refine {cand['cid']}: nothing to show")
        a, b = plan["window"]
        system, prompt = prompts.refine_prompt(self._prompt_candidate(cand), rows=rows_spec, zoom=zoom_spec,
                                               subtitle_lines=plan["lines"], title=self.title, lang=self.lang)
        cue_times = [float(x) for c in self.cues if c[1] >= a and c[0] <= b for x in (c[0], c[1])]
        known = sorted({round(t, 6) for r in rows_spec for t in r["times"]} | {round(t, 6) for t in zoom_times}
                       | {round(t, 6) for t in cue_times})
        extra = {"cid": cand["cid"], "window": [a, b], "rows": rows_spec, "zoom": zoom_spec, "known_times": known,
                 "images": [p.relative_to(self.job).as_posix() for p in images]}
        return system, prompt, images, extra

    def _speech_span(self, cand: dict) -> tuple[float, float] | None:
        """Time span of the dialogue of a subtitle-sourced candidate (the cues it was found in), or None.

        The cue ranges of its dialogue findings (``speech``, kept by the candidates stage) are used when
        present. Otherwise the quotes are matched to the cues within 2 s of the candidate: a cue counts
        when its text equals a quote, or one part of a quote that joins several cues ('Girl? / Boy?' - no
        length limit for an equal text), or when one contains the other (quotes written by the model may
        be shortened; 8 characters at least)."""
        if cand.get("source") not in ("subtitle", "both"):
            return None
        lo, hi = float(cand["start"]) - 2.0, float(cand["end"]) + 2.0
        spans = []
        for pair in cand.get("speech") or []:
            try:
                a, b = float(pair[0]), float(pair[1])
            except (TypeError, ValueError, IndexError):
                continue
            if b > a and b >= lo and a <= hi:
                spans.append((a, b))
        if not spans and self.cues:
            quotes, parts = [], set()
            for x in cand.get("quotes") or []:
                q = _norm_quote(x)
                if q:
                    quotes.append(q)
                parts.update(_quote_parts(x))
            for c in self.cues if quotes else ():
                if c[1] < lo or c[0] > hi:
                    continue
                text = _norm_quote(c[2])
                if text and (text in parts or any(text == q or (min(len(q), len(text)) >= 8
                                                                  and (q in text or text in q)) for q in quotes)):
                    spans.append((float(c[0]), float(c[1])))
        if not spans:
            return None
        return min(s for s, _ in spans), max(e for _, e in spans)

    def _kf_index_at(self, t: float, tol: float = 1.5e-3) -> int | None:
        """Index of the keyframe at t (within ``tol``; items are rounded to the millisecond), or None."""
        i = bisect_left(self.kf_times, t - tol)
        if i < len(self.kf_times) and abs(self.kf_times[i] - t) <= tol:
            return i
        return None

    def _first_pass_start(self, it: dict) -> dict:
        """An item that keeps its first-pass times (its close look was refused, failed or skipped): the
        sheet scan gives the first thumbnail that SHOWS a visual moment, which may have begun anywhere
        after the previous thumbnail. Unless that thumbnail starts a shot, the start moves back to the
        previous contact-sheet thumbnail (at most REFINE_MAX_EXTEND s): with no close look, cutting a
        little more is the safe side. The end needs nothing (it is the next thumbnail already)."""
        if it.get("source") not in ("visual", "both") or not self.kf_times:
            return it
        s = float(it["start"])
        if any(abs(_float(p[0], -1.0) - s) <= 1.5e-3 for p in it.get("speech") or [] if p):
            return it                                          # starts with its dialogue (exact cue times)
        k = self._kf_index_at(s)
        if k is not None and k < len(self._kf_shot) and self._kf_shot[k]:
            return it                                          # the moment starts with the shot
        cells = self.cell_times or self.kf_times
        i = bisect_left(cells, s - 1.5e-3) - 1
        prev = cells[i] if i >= 0 else self.movie_start
        new = max(prev, s - REFINE_MAX_EXTEND, self.movie_start)
        if new >= s - 1e-3:
            return it
        self.log(f"refine {it.get('cid', '')}: no close look - start {util.hms_ms(s)} moved back to the previous "
                 f"thumbnail {util.hms_ms(new)} (the moment may have begun before the first one that shows it)")
        out = dict(it)
        out["start"] = round(new, 3)
        return out

    def _refine_item(self, cand: dict, plan: dict, rec: dict) -> dict:
        a, b = plan["window"]
        if rec.get("status") != "ok":
            it = report_mod.normalize_item(self._first_pass_start(cand))
            it.update(verified=False, needs_closer_look=True, refine_status=rec.get("status", "failed"))
            return it
        known = rec.get("known_times") or []
        result = _repair_labels(rec.get("result") or {}, ("start_label", "end_label"), known, a - 2.0, b + 2.0,
                                prompts.label)
        it = prompts.interpret_refine(cand, result, known_times=known, lang=self.lang)
        if not it["false_positive"]:
            first_pass = False
            if it["end"] < a - 1.0 or it["start"] > b + 1.0:
                self.log(f"refine {cand['cid']}: answer outside the window ({it['start']}-{it['end']}), "
                         "keeping the first-pass times")
                it["start"], it["end"] = cand["start"], cand["end"]
                first_pass = True
            elif known:                                       # never beyond the labels that were shown
                lo, hi = min(min(known), a), max(max(known), b)
                it["start"] = round(max(float(it["start"]), lo), 3)
                it["end"] = round(min(float(it["end"]), hi), 3)
                if it["end"] <= it["start"]:
                    it["start"], it["end"] = cand["start"], cand["end"]
                    first_pass = True
            if first_pass:                                    # no usable times from the close look
                it["start"] = self._first_pass_start(cand)["start"]
            span = self._speech_span(cand)
            if span is not None and (it["start"] > span[0] + 0.001 or it["end"] < span[1] - 0.001):
                # a confirmed line of dialogue must go completely: never keep part of a flagged cue
                self.log(f"refine {cand['cid']}: range {util.hms_ms(it['start'])}-{util.hms_ms(it['end'])} "
                         f"extended to cover the quoted line(s) {util.hms_ms(span[0])}-{util.hms_ms(span[1])}")
                it["start"] = round(min(float(it["start"]), span[0]), 3)
                it["end"] = round(max(float(it["end"]), span[1]), 3)
            c = clamp_item(it, self.duration, self.t0)
            if c is not None:
                it = c
            it["categories"] = [it["category"]]               # the close look decided the category
        it["refine_status"] = "ok"
        return report_mod.normalize_item(it)

    def _refine_one(self, cand: dict) -> dict:
        m = re.fullmatch(r"C0*(\d+)(?:_p(\d+))?", str(cand.get("cid") or ""))
        tag = (f"refine_{int(m.group(1)):03d}" + (f"_p{m.group(2)}" if m.group(2) else "")) if m else "refine"
        try:
            plan = self._refine_plan(cand)
            folder = self.rdir / "refine" / cand["cid"]
            rec = self._ask(tag=tag, key=plan["key"], store=folder / "result.json", schema=schemas.REFINE,
                            request=lambda: self._refine_build(cand, plan, folder), cache=self._refine_cache)
        except (util.FFError, ValueError, ReviewError) as exc:   # media problem: keep the candidate unverified
            self.log(f"refine {cand['cid']}: could not prepare the images ({exc})")
            return {"cid": cand["cid"], "item": self._refine_item(cand, {"window": [cand["start"], cand["end"]]},
                                                                   {"status": "failed"}), "status": "failed"}
        return {"cid": cand["cid"], "item": self._refine_item(cand, plan, rec), "status": rec["status"],
                "tag": rec.get("tag")}

    def stage_refine(self) -> None:
        out = self.rdir / "refined.json"
        cands = list(self.candidates.get("candidates") or [])
        key = _digest({"v": PIPELINE_VERSION, "post": REFINE_POST_VERSION, "engine": self.engine_id,
                       "title": self.title, "cands": self.candidates.get("hash"), "violence": self.refine_violence,
                       "kf": self.kf_digest, "cues": self.cues_digest, "system": self._system_digest})
        data = None if self.fresh else self._load(out, key)
        if data is not None and self._stage_complete(data.get("requests")):
            self.log(f"refine: cached ({len(data.get('items') or [])} item(s))")
            self.refined = data
            return
        self._refine_cache = {} if self.fresh else _load_records(self.rdir / "refine")
        jobs = []
        for c in cands:
            if c["group"] == "violence" and not self.refine_violence:
                continue
            jobs += self._refine_parts(c)
        self.log(f"refine: {len(jobs)} request(s) for {len(cands)} candidate(s)")
        results = self._parallel(jobs, self._refine_one, "refining")
        by_cid = {}
        for r in results:
            by_cid.setdefault(r["cid"].split("_p")[0], []).append(r)
        items, summary = [], []
        for c in cands:
            rs = by_cid.get(c["cid"])
            if not rs:                                        # violence without close look
                it = report_mod.normalize_item(self._first_pass_start(c))
                it["refine_status"] = "skipped"
                items.append(it)
                continue
            for r in rs:
                items.append(r["item"])
                summary.append({"cid": r["cid"], "tag": r.get("tag"), "status": r["status"]})
        stats = {"refined": sum(1 for s in summary if s["status"] == "ok"),
                 "false_positives": sum(1 for i in items if i.get("false_positive")),
                 "unverified": sum(1 for s in summary if s["status"] != "ok"),
                 "skipped": sum(1 for i in items if i.get("refine_status") == "skipped")}
        self.refined = {"version": PIPELINE_VERSION, "key": key, "created": _now(), "items": items,
                        "requests": summary, "stats": stats, "hash": _digest(items)}
        util.write_json(out, self.refined)
        self.log(f"refine: {stats}")

    # ------------------------------------------------------------------ 9 report
    def stage_report(self) -> dict:
        items = list(self.refined.get("items") or [])
        unreviewed = sorted(list(self.sub_scan.get("unreviewed") or []) + list(self.sheet_scan.get("unreviewed") or []),
                            key=lambda u: (u["start"], u["end"]))
        keys = self.subs.get("warning_keys")
        if isinstance(keys, list) and all(isinstance(k, list) and len(k) == 2 and k[0] in AR for k in keys):
            warnings = [AR.text(name, self.lang, **(kw or {})) for name, kw in keys]   # in the report's language
        else:                                                                          # a cache of an older version
            warnings = list(self.subs.get("warnings_ar") or [])
        stats = dict(self.refined.get("stats") or {})
        if stats.get("unverified"):
            warnings.append(AR.text("unverified", self.lang, n=stats["unverified"]))
        if stats.get("skipped"):
            warnings.append(AR.text("violence_unrefined", self.lang))
        costs = self._costs_total()
        engine_name = getattr(self.engine, "name", "")
        model = getattr(self.engine, "model", "")
        key = _digest({"v": PIPELINE_VERSION, "refined": self.refined.get("hash"), "unreviewed": unreviewed,
                       "warnings": warnings, "costs": costs, "engine": engine_name, "model": model,
                       "source": self.source, "kf": self.kf_digest, "movie": report_mod.movie_info(self.probe),
                       **({"lang": self.lang} if self.lang != "ar" else {})})
        if not self.fresh:
            old = report_mod.load_report(self.job)
            if old is not None and old.get("review_key") == key and (self.job / report_mod.HTML_FILE).is_file():
                self.log("report: cached")
                return old
        merged = report_mod.merge_items(items, lang=self.lang)
        for it in merged:
            it["thumbs"] = pick_thumbs(it, self.kf_times, self.kf_files)
            it["cids"] = sorted({str(x.get("cid", "")).split("_p")[0] for x in items
                                 if x.get("cid") and x["group"] == it["group"]
                                 and bool(x.get("false_positive")) == bool(it.get("false_positive"))
                                 and x["start"] <= it["end"] and x["end"] >= it["start"]})
            it.pop("cid", None)
            it.pop("speech", None)                            # internal: cue ranges of the candidate
        merged = report_mod.assign_ids(merged)
        rep = report_mod.new_report(report_mod.movie_info(self.probe), merged, engine=engine_name, model=model,
                                    costs=costs, unreviewed=unreviewed, warnings_ar=warnings, language=self.lang)
        note = AR.text("subs_used", self.lang, label=self.source.get("label_ar") or self.source.get("id")) \
            if self.source else AR.text("subs_none", self.lang)
        rep["summary_ar"] = (rep["summary_ar"] + " " + note).strip()
        rep["review_subtitle"] = dict(self.source) if self.source else None
        rep["review_stats"] = {"keyframes": len(self.kf_index), "sheets": len(self.sheets), "cues": len(self.cues),
                               "subtitle_requests": len(self.sub_scan.get("chunks") or []),
                               "sheet_requests": len(self.sheet_scan.get("requests") or []),
                               "candidates": len(self.candidates.get("candidates") or []), **stats}
        rep["review_key"] = key
        rep["pipeline_version"] = PIPELINE_VERSION
        rep["job_id"] = self.job.name
        report_mod.save_report(self.job, rep)
        self.log(f"report: {len(merged)} item(s), {len(unreviewed)} unreviewed part(s) -> {self.job / 'report.json'}")
        return rep


# ============================================================================ module helpers

def _probe_cues(probe: dict) -> int:
    """Cue count of the fullest text subtitle track of a probe (0 when unknown / none)."""
    best = 0
    for s in (probe or {}).get("subtitles") or []:
        if s.get("text") and isinstance(s.get("cues"), int):
            best = max(best, int(s["cues"]))
    return best


def _read_cues(path) -> list:
    """Cues of the review subtitle: non-empty text, sorted, zero-length cues given 0.5 s."""
    out = []
    for c in srt.read_srt(path):
        text = srt.strip_tags(c.text).strip()
        if not text:
            continue
        s, e = float(c.start), float(c.end)
        if e <= s:
            e = s + 0.5
        out.append(srt.Cue(s, e, c.text))
    out.sort(key=lambda c: (c.start, c.end))
    return out


def _sidecar_signature(movie: Path) -> list:
    """Names, sizes and times of the subtitle files that sidecar.find_sidecars could pick up."""
    sig = []
    folder = movie.parent
    try:
        entries = list(folder.iterdir())
    except OSError:
        return sig

    def add(p: Path):
        try:
            st = p.stat()
        except OSError:
            return
        sig.append([p.relative_to(folder).as_posix().lower(), st.st_size, int(st.st_mtime)])

    for p in entries:
        if p.is_file() and p.suffix.lower() in sidecar.SUB_EXTS:
            add(p)
        elif p.is_file() and p.suffix.lower() in sidecar.VIDEO_EXTS:
            sig.append([p.name.lower(), "video"])
        elif p.is_dir() and p.name.lower() in sidecar.SUB_DIRS:
            try:
                inner = list(p.iterdir())
            except OSError:
                continue
            for q in inner:
                if q.is_file() and q.suffix.lower() in sidecar.SUB_EXTS:
                    add(q)
                elif q.is_dir():
                    try:
                        for r in q.iterdir():
                            if r.is_file() and r.suffix.lower() in sidecar.SUB_EXTS:
                                add(r)
                    except OSError:
                        pass
    return sorted(sig, key=lambda x: str(x[0]))


def _load_records(folder: Path) -> dict:
    """{key: record} of the stored refine answers (any candidate folder), for reuse after the
    candidates were renumbered."""
    out = {}
    if not folder.is_dir():
        return out
    for p in sorted(folder.glob("*/result.json")):
        rec = util.read_json(p)
        if isinstance(rec, dict) and rec.get("version") == PIPELINE_VERSION and rec.get("key"):
            old = out.get(rec["key"])
            if old is None or (old.get("status") != "ok" and rec.get("status") == "ok"):
                out[rec["key"]] = rec
    return out


# ============================================================================ public API

def run_review(movie_path, progress, cfg=None, engine=None, *, job_dir=None, fresh: bool = False,
               retry_refused: bool = False) -> dict:
    """Review a movie and return the report dict (also saved as report.json + report.html).

    ``progress``: util.Progress (its ``stages`` are set to STAGES when empty; ``stage``,
    ``fraction`` and ``message_ar`` follow the review; cancellable between requests).
    ``cfg``: settings (default: config.load(), merged over config.DEFAULTS).
    ``engine``: an ai.engine.Engine (default: make_engine(cfg, ai_log_dir=<job>/ai)).
    Optional: ``job_dir`` (default: the movie's job folder), ``fresh=True`` asks every AI question
    again (media caches are kept), ``retry_refused=True`` asks refused requests again.

    Every stage is cached in the job folder and skipped when its inputs did not change, so a run
    after a crash or a cancel resumes, and a second run of a finished review makes no AI call.
    Raises util.Cancelled, engine.NotConfigured / EngineError (fatal engine problems), ReviewError,
    FileNotFoundError or util.FFError; ``error_message_ar(exc)`` gives the Arabic message.
    """
    progress = progress if progress is not None else util.NullProgress()
    movie = Path(movie_path).resolve()
    if not movie.is_file():
        raise FileNotFoundError(str(movie))
    base = config.load() if cfg is None else dict(cfg)
    cfg = {**config.DEFAULTS, **base}
    job = Path(job_dir) if job_dir else job_dir_for(movie, base)
    job.mkdir(parents=True, exist_ok=True)
    if engine is None:
        engine = engine_mod.make_engine(cfg, ai_log_dir=job / "ai")
    return _Review(movie, progress, cfg, engine, job, fresh=fresh, retry_refused=retry_refused).run()


def _high_res_model(model: str) -> bool:
    """Claude 4.7 and later models read images at up to 2576 px / 4784 visual tokens (vision docs)."""
    m = re.search(r"claude-[a-z]+-(\d+)(?:-(\d{1,2}))?(?!\d)", _norm_model(model))
    if not m:
        return True                                       # unknown / future names: assume the current tier
    major, minor = int(m.group(1)), int(m.group(2) or 0)
    return (major, minor) >= (4, 7)


def _visual_tokens(width: int, height: int, model: str) -> int:
    """Visual tokens of one image: ceil(w/28) x ceil(h/28) after the downscale of the model's tier
    (high resolution: long edge <= 2576 px and <= 4784 tokens; standard: 1568 px and 1568 tokens)."""
    max_edge, max_tok = (2576, 4784) if _high_res_model(model) else (1568, 1568)
    w, h = max(1, int(width)), max(1, int(height))
    s = min(1.0, max_edge / max(w, h))
    while s > 0.01 and math.ceil(w * s / 28) * math.ceil(h * s / 28) > max_tok:
        s *= 0.99
    return math.ceil(w * s / 28) * math.ceil(h * s / 28)


def _tile_size(cols: int, rows: int, cell_w: int, cell_h: int) -> tuple[int, int]:
    """Pixel size of a frames._tile image (padding 3, margin 3)."""
    return 2 * 3 + cols * cell_w + (cols - 1) * 3, 2 * 3 + rows * cell_h + (rows - 1) * 3


def _count_requests_ar(n: int) -> str:
    return counted("rev.n_request", n)


def estimate_cost(probe, kf_count, sheets_count, cues_count, cfg) -> dict:
    """Estimate the AI work of a review (tokens, requests and, for the Claude API, US dollars).

    Inputs: the probe; the number of keyframes, contact sheets and review-subtitle cues when known
    (``None``/0 = estimate them from the duration); ``cfg`` (engine, model_api/model_cli,
    parallel_requests, review_violence).

    Assumptions (calibrated on a 4K excerpt and a 3-hour reference movie with the sheet geometry of
    frames.build_sheets):
    * keyframes: one per 2.6 s when unknown (measured 2.6 s and 3.5 s); sheet cells: one per 3 s
      (measured 3.0 s and 3.6 s: shot starts at least 1 s apart plus a frame every 4 s); 63 cells
      (9x7) per sheet, 3 sheets per request; every cell label is listed in the prompt (about 5 tokens
      each) and the dialogue of the span is added as context (every cue once).
    * images (Claude vision docs): ``ceil(w/28) * ceil(h/28)`` visual tokens after the model's
      downscale - Claude 4.7 and later (all current models) keep up to 2576 px on the long edge and
      4784 tokens, older models 1568 px / 1568 tokens. A 1560x689 px sheet is 1,400 tokens.
    * subtitles: the fullest text track of the probe when the cue count is unknown; 350 cues per
      request, about 22 tokens per cue line ('H:MM:SS.mmm --> H:MM:SS.mmm  text'); image-only
      subtitles give no subtitle requests.
    * system prompt: ``estimate_text_tokens(SYSTEM_PROMPT)`` on every request (no prompt caching
      assumed, so the estimate is on the safe side).
    * candidates for the close look: one per 3 minutes (one per 5 minutes without violence); each
      request carries a 20 s window of keyframes as dense rows (rows of 10 thumbnails of 200 px), a
      3x2 zoom sheet of 640 px frames and about 12 dialogue lines.
    * output (adaptive thinking + JSON): about 2,500 tokens per scan request and 2,000 per close look.
    * prices: ``engine.price_for(model)``; the range is -40 % / +60 % of the estimate.
    For the Claude Code engine (subscription) ``usd_estimate`` is 0 and ``usd_equivalent`` shows the
    API value of the same work.
    """
    cfg = {**config.DEFAULTS, **dict(cfg or {})}
    probe = probe or {}
    kind = str(cfg.get("engine") or "anthropic")
    model = str(cfg.get("model_cli") if kind == "claude_cli" else cfg.get("model_api")) or "claude-opus-5-5"
    dur = _float(probe.get("duration")) or _float((probe.get("video") or {}).get("duration"))
    dur = max(0.0, dur)
    kf = int(kf_count) if kf_count else max(1, round(dur / 2.6))
    cells_per_sheet = SHEET_COLS * SHEET_ROWS
    cells = min(kf, dur / 3.0) if dur else kf
    sheets = int(sheets_count) if sheets_count else max(1, math.ceil(cells / cells_per_sheet))
    cells = min(cells, sheets * cells_per_sheet)
    cues = int(cues_count) if cues_count else _probe_cues(probe)
    sys_tok = engine_mod.estimate_text_tokens(prompts.SYSTEM_PROMPT)
    cue_tok = 22

    # subtitle scan
    sub_req = math.ceil(cues / CHUNK_CUES) if cues else 0
    sub_in = sub_req * (sys_tok + 700) + int(cues * cue_tok * 1.02)
    sub_out = sub_req * 2500
    # sheet scan
    sheet_req = math.ceil(sheets / SHEETS_PER_REQUEST)
    img_tok = _visual_tokens(*_tile_size(SHEET_COLS, SHEET_ROWS, SHEET_THUMB_W, SHEET_THUMB_W * 9 // 16), model)
    sheet_in = sheet_req * (sys_tok + 600) + sheets * img_tok + int(cells * 5) + cues * cue_tok
    sheet_out = sheet_req * 2500
    # refine
    per_min = 3.0 if cfg.get("review_violence", True) else 5.0
    refine_req = max(1, math.ceil(dur / 60.0 / per_min)) if dur else 1
    spacing = dur / kf if kf and dur else 2.6
    frames_in_window = max(2, math.ceil(20.0 / max(0.3, spacing)))
    rows = math.ceil(frames_in_window / REFINE_COLS)
    cols = min(REFINE_COLS, frames_in_window)
    refine_img = (_visual_tokens(*_tile_size(cols, rows, REFINE_THUMB_W, REFINE_THUMB_W * 9 // 16), model)
                  + _visual_tokens(*_tile_size(ZOOM_COLS, 2, ZOOM_WIDTH, ZOOM_WIDTH * 9 // 16), model))
    refine_in = refine_req * (sys_tok + 900 + frames_in_window * 5 + 12 * cue_tok + refine_img)
    refine_out = refine_req * 2000

    tin = sub_in + sheet_in + refine_in
    tout = sub_out + sheet_out + refine_out
    usd = engine_mod.estimate_usd(model, tin, tout)
    requests = {"subtitle_scan": sub_req, "sheet_scan": sheet_req, "refine": refine_req,
                "total": sub_req + sheet_req + refine_req}
    billed = kind != "claude_cli"
    out = {"engine": kind, "model": model, "billed": billed, "requests": requests,
           "input_tokens": int(tin), "output_tokens": int(tout),
           "usd_estimate": round(usd, 2) if billed else 0.0,
           "usd_low": round(usd * 0.6, 2) if billed else 0.0,
           "usd_high": round(usd * 1.6, 2) if billed else 0.0,
           "usd_equivalent": round(usd, 2),
           "assumptions": {"duration": round(dur, 1), "keyframes": kf, "sheets": sheets, "cells": int(cells),
                           "cues": cues, "candidates": refine_req, "sheet_image_tokens": img_tok,
                           "system_prompt_tokens": sys_tok, "parallel_requests": _cfg_int(cfg, "parallel_requests", 3)}}
    n = _count_requests_ar(requests["total"])
    if billed:
        out["summary_ar"] = (tr("rev.cost_api", usd=format(usd, '.2f'), low=format(usd * 0.6, '.2f'), high=format(usd * 1.6, '.2f'), requests=n))
    else:
        out["summary_ar"] = (tr("rev.cost_subscription", requests=n, usd=format(usd, '.2f')))
    if not cues:
        out["summary_ar"] += (" " + tr("rev.cost_no_subs"))
    return out
