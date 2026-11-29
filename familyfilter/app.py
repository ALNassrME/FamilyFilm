"""Job orchestration behind the web UI (docs/DESIGN.md §9).

* A registry of background jobs: job id -> :class:`util.Progress` (one daemon thread per job,
  polled by the UI every second, cancellable).
* :func:`start_review` runs ``review.pipeline.run_review`` for a movie.
* :func:`start_edit` runs the edit: report items chosen by the user -> ``edit.cutplan.build_removals``
  -> new subtitles (option 3 translation with ``subs.translate.translate_srt``, option 4 family
  cleaning with ``subs.family.family_clean``) -> ``edit.cutter.make_cut`` with the new subtitle
  first and default.  A job without scenes to remove ("subtitles only") still produces a lossless
  MKV copy with the new subtitle as default, plus the standalone SRT.
* Helpers for the server: cached probing, the movie overview shown after «فحص», subtitle sources,
  user-picked external subtitle files, output naming, cost estimates, Arabic error messages.

The modules of the other parts (review pipeline, cutter, translation ...) are imported inside the
functions that use them.
"""
from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path

from . import config, util
from . import i18n
from .i18n import tr
from .i18n_lazy import Texts, counted

# ----------------------------------------------------------------------------- constants

EDIT_STAGE_LABELS = Texts({
    "prepare": "srv.edit_stage_prepare",
    "plan": "srv.edit_stage_plan",
    "subs": "srv.edit_stage_subs",
    "translate": "srv.edit_stage_translate",
    "family": "srv.edit_stage_family",
    "cut": "srv.edit_stage_cut",
    "patch": "srv.edit_stage_patch",
    "finish": "srv.edit_stage_finish",
})
# stages reported by edit.cutter.make_cut -> stages of the edit job's checklist
CUTTER_STAGE_MAP = {"plan": "cut", "subs": "cut", "mux": "cut", "patch": "patch", "verify": "finish"}

# (ISO 639-1, ISO 639-2/B, Arabic name, English name) -- the target-language dropdown of the UI
LANGUAGES = [
    ("ar", "ara", "العربية الفصحى", "Modern Standard Arabic"),
    ("en", "eng", "الإنجليزية", "English"),
    ("fr", "fre", "الفرنسية", "French"),
    ("es", "spa", "الإسبانية", "Spanish"),
    ("de", "ger", "الألمانية", "German"),
    ("it", "ita", "الإيطالية", "Italian"),
    ("pt", "por", "البرتغالية", "Portuguese"),
    ("tr", "tur", "التركية", "Turkish"),
    ("fa", "per", "الفارسية", "Persian"),
    ("ur", "urd", "الأردية", "Urdu"),
    ("hi", "hin", "الهندية", "Hindi"),
    ("bn", "ben", "البنغالية", "Bengali"),
    ("id", "ind", "الإندونيسية", "Indonesian"),
    ("ms", "may", "الملايوية", "Malay"),
    ("tl", "tgl", "الفلبينية (التاغالوغية)", "Filipino (Tagalog)"),
    ("ru", "rus", "الروسية", "Russian"),
    ("zh", "chi", "الصينية", "Chinese (Simplified)"),
    ("ja", "jpn", "اليابانية", "Japanese"),
    ("ko", "kor", "الكورية", "Korean"),
    ("nl", "dut", "الهولندية", "Dutch"),
    ("sw", "swa", "السواحيلية", "Swahili"),
]
# extra names for free-text targets that are not in the dropdown (mostly right-to-left languages)
_EXTRA_LANGS = {
    "kurdish": ("ku", "kur", "الكردية", "Kurdish"), "الكردية": ("ku", "kur", "الكردية", "Kurdish"),
    "كردي": ("ku", "kur", "الكردية", "Kurdish"),
    "pashto": ("ps", "pus", "البشتوية", "Pashto"), "البشتوية": ("ps", "pus", "البشتوية", "Pashto"),
    "hebrew": ("he", "heb", "العبرية", "Hebrew"), "العبرية": ("he", "heb", "العبرية", "Hebrew"),
    "uyghur": ("ug", "uig", "الأويغورية", "Uyghur"), "sindhi": ("sd", "snd", "السندية", "Sindhi"),
    "dhivehi": ("dv", "div", "الديفيهية", "Dhivehi"), "yiddish": ("yi", "yid", "اليديشية", "Yiddish"),
    "somali": ("so", "som", "الصومالية", "Somali"), "الصومالية": ("so", "som", "الصومالية", "Somali"),
    "amharic": ("am", "amh", "الأمهرية", "Amharic"), "الأمهرية": ("am", "amh", "الأمهرية", "Amharic"),
    "tamil": ("ta", "tam", "التاميلية", "Tamil"), "malayalam": ("ml", "mal", "المالايالامية", "Malayalam"),
    "nepali": ("ne", "nep", "النيبالية", "Nepali"), "albanian": ("sq", "alb", "الألبانية", "Albanian"),
    "bosnian": ("bs", "bos", "البوسنية", "Bosnian"), "azerbaijani": ("az", "aze", "الأذرية", "Azerbaijani"),
    "uzbek": ("uz", "uzb", "الأوزبكية", "Uzbek"), "kazakh": ("kk", "kaz", "الكازاخية", "Kazakh"),
}

SUB_EXTS = (".srt", ".ass", ".ssa", ".vtt")
MAX_FINISHED_JOBS = 60
OUTPUT_TAG = "Family"

_JOB_ID_RE = re.compile(r"^[0-9a-f]{12}$")


# ----------------------------------------------------------------------------- errors

class AppError(Exception):
    """A user-facing failure: ``message_ar`` is shown in the UI, ``status`` is the HTTP status."""

    def __init__(self, message_ar: str, status: int = 400, detail: str = ""):
        super().__init__(detail or message_ar)
        self.message_ar = message_ar
        self.status = status
        self.detail = detail


def error_message_ar(exc: BaseException) -> str:
    """Arabic explanation of an exception raised inside a job or a request."""
    msg = getattr(exc, "message_ar", None)
    if isinstance(msg, str) and msg.strip():
        return msg
    if isinstance(exc, util.Cancelled):
        return tr("srv.cancelled")
    if isinstance(exc, FileNotFoundError):
        name = exc.filename or str(exc)
        return tr("srv.file_not_found", name=name)
    if isinstance(exc, PermissionError):
        name = exc.filename or ""
        return tr("srv.no_permission_name", name=name) if name else tr("srv.no_permission")
    if isinstance(exc, OSError) and getattr(exc, "errno", None) == errno.ENOSPC:
        return tr("srv.disk_full")
    if isinstance(exc, util.FFError):
        return tr("srv.ffmpeg_failed")
    if isinstance(exc, ModuleNotFoundError):
        return tr("srv.module_missing", name=str(exc.name or ""))
    if isinstance(exc, subprocess.TimeoutExpired):
        return tr("srv.tool_timeout")
    if isinstance(exc, MemoryError):
        return tr("srv.out_of_memory")
    return tr("srv.unexpected_error", name=type(exc).__name__)


# ----------------------------------------------------------------------------- JSON helper

def json_safe(obj, _depth: int = 0):
    """A copy of ``obj`` that ``json.dumps`` accepts (Paths, sets, tuples, NamedTuples, bytes ...)."""
    if _depth > 40:
        return None
    if obj is None or isinstance(obj, (bool, int, str)):
        return obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, dict):
        return {str(k): json_safe(v, _depth + 1) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [json_safe(v, _depth + 1) for v in obj]
    if isinstance(obj, bytes):
        return f"<{len(obj)} bytes>"
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        try:
            return json_safe(obj.to_dict(), _depth + 1)
        except Exception:  # noqa: BLE001
            pass
    return str(obj)


# ----------------------------------------------------------------------------- paths

def clean_path(text) -> str:
    """A path typed or pasted by the user: surrounding quotes/spaces removed, ``file:///`` URLs and
    environment variables expanded."""
    s = str(text or "").strip().strip("\u200e\u200f\u202a\u202b\u202c").strip()
    while len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        s = s[1:-1].strip()
    if s.lower().startswith("file:///"):
        from urllib.parse import unquote
        s = unquote(s[8:])
    s = os.path.expandvars(os.path.expanduser(s))
    return s


_LOCAL_LONG_PATH = re.compile(r"^\\\\\?\\[A-Za-z]:\\")


def is_network_path(text) -> bool:
    """True for a path on another computer or a device path: ``\\\\server\\share\\...``,
    ``//server/share``, ``\\\\?\\UNC\\...``, ``\\\\.\\...`` (a local ``\\\\?\\C:\\...`` is not).
    Opening one makes Windows contact that computer, so the UI asks for an explicit «فحص» first."""
    s = clean_path(text).replace("/", "\\")
    return s.startswith("\\\\") and not _LOCAL_LONG_PATH.match(s)


def movie_path(text) -> Path:
    """The movie file named by ``text`` (absolute). Raises AppError (Arabic) when unusable."""
    s = clean_path(text)
    if not s:
        raise AppError(tr("srv.movie_path_empty"))
    p = Path(s)
    if not p.is_absolute():
        raise AppError(tr("srv.movie_path_full"))
    if p.is_dir():
        raise AppError(tr("srv.movie_path_is_folder"))
    if not p.is_file():
        raise AppError(tr("srv.file_not_found", name=p), 404)
    try:
        return p.resolve()
    except OSError:
        return p


def folder_id(movie) -> str:
    """Job folder id of a movie (sha1 of path + size + mtime)."""
    return util.sha1_file_id(movie)


def job_dir_for_id(job_id: str) -> Path:
    """The job folder of a job id from the UI (strictly 12 hex characters)."""
    jid = str(job_id or "").strip().lower()
    if not _JOB_ID_RE.fullmatch(jid):
        raise AppError(tr("srv.bad_job_id"), 400)
    d = config.jobs_dir() / jid
    if not d.is_dir():
        raise AppError(tr("srv.no_job_data"), 404)
    return d


def safe_job_file(job_id: str, rel: str) -> Path:
    """Resolve ``rel`` inside the job folder; refuses anything that could leave it (``..``, absolute
    or drive paths, alternate data streams, device names ...). Raises AppError 400/404."""
    base = job_dir_for_id(job_id).resolve()
    r = str(rel or "").replace("\\", "/").strip()
    if not r or "\x00" in r or ":" in r or r.startswith("/") or r.startswith("~"):
        raise AppError(tr("srv.bad_file_path"), 400)
    parts = [p for p in r.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." or p.strip(" .") != p.strip() or p.strip(" .") == "" for p in parts):
        raise AppError(tr("srv.bad_file_path"), 400)
    if any(re.fullmatch(r"(?i)(con|prn|aux|nul|com\d|lpt\d)(\..*)?", p) for p in parts):
        raise AppError(tr("srv.bad_file_path"), 400)
    target = base.joinpath(*parts)
    try:
        resolved = target.resolve()
    except OSError:
        raise AppError(tr("srv.file_missing"), 404) from None
    if resolved != base and base not in resolved.parents:
        raise AppError(tr("srv.bad_file_path"), 400)
    if not resolved.is_file():
        raise AppError(tr("srv.file_missing"), 404)
    return resolved


# ----------------------------------------------------------------------------- probing (cached)

_probe_cache: dict[tuple, dict] = {}
_probe_lock = threading.Lock()


def _probe_valid(data, movie: Path) -> bool:
    if not isinstance(data, dict) or not all(k in data for k in ("duration", "video", "audio", "subtitles")):
        return False
    try:
        return os.path.normcase(str(Path(data.get("path") or "").resolve())) == os.path.normcase(str(movie))
    except OSError:
        return False


def probe_movie(path, *, refresh: bool = False) -> dict:
    """``media.probe.probe(path)``, cached in memory and in the job folder (``probe.json``; the job
    id already changes when the file's size or time changes). Raises FileNotFoundError/FFError."""
    movie = Path(path).resolve()
    st = movie.stat()
    key = (os.path.normcase(str(movie)), st.st_size, int(st.st_mtime))
    with _probe_lock:
        if not refresh and key in _probe_cache:
            return json.loads(json.dumps(_probe_cache[key]))
    jd = config.job_dir(movie)
    data = None if refresh else util.read_json(jd / "probe.json")
    if not _probe_valid(data, movie):
        from .media import probe as mprobe
        data = mprobe.probe(movie)
        util.write_json(jd / "probe.json", json_safe(data))
    with _probe_lock:
        _probe_cache[key] = json.loads(json.dumps(json_safe(data)))
        if len(_probe_cache) > 64:
            _probe_cache.pop(next(iter(_probe_cache)))
        return json.loads(json.dumps(_probe_cache[key]))


def _ff_error_ar(exc: BaseException) -> AppError:
    tail = str(getattr(exc, "stderr_tail", "") or exc)
    if "not found" in str(exc).lower() and "ffmpeg" in str(exc).lower():
        return AppError(tr("srv.ffmpeg_not_found"), 500, tail)
    return AppError(tr("srv.cannot_read_file"), 400, tail)


# ----------------------------------------------------------------------------- languages

def _lang_name(name_ar, name_en, lang=None) -> str:
    """A language's name in the interface language: the Arabic name in Arabic, the English name otherwise."""
    ar = (i18n.normalize(lang) if lang else i18n.language()) == "ar"
    return (name_ar or name_en) if ar else (name_en or name_ar)


def _lang_entry(code2, code3, name_ar, name_en) -> dict:
    """``name_ar`` (historical field name): the name in the interface language; ``name_en``: English."""
    return {"code": code2, "code2": code2, "code3": code3, "name_ar": _lang_name(name_ar, name_en),
            "name_en": name_en, "rtl": code2 in util.RTL_LANGS}


_EXTRA_LANG_NAMES = {
    "bul": "البلغارية", "est": "الإستونية", "hrv": "الكرواتية", "scr": "الكرواتية", "ice": "الآيسلندية",
    "isl": "الآيسلندية", "lit": "الليتوانية", "lav": "اللاتفية", "slo": "السلوفاكية", "slk": "السلوفاكية",
    "slv": "السلوفينية", "srp": "الصربية", "scc": "الصربية", "cat": "الكتالونية", "baq": "الباسكية",
    "eus": "الباسكية", "glg": "الجاليكية", "fil": "الفلبينية", "tgl": "الفلبينية", "tam": "التاميلية",
    "tel": "التيلوغوية", "kur": "الكردية", "swa": "السواحيلية", "mac": "المقدونية", "mkd": "المقدونية",
    "bos": "البوسنية", "alb": "الألبانية", "sqi": "الألبانية", "geo": "الجورجية", "kat": "الجورجية",
    "arm": "الأرمنية", "hye": "الأرمنية", "aze": "الأذرية", "kaz": "الكازاخية", "uzb": "الأوزبكية",
    "mal": "المالايالامية", "kan": "الكانادية", "mar": "الماراثية", "pan": "البنجابية", "guj": "الغوجاراتية",
    "nep": "النيبالية", "sin": "السنهالية", "khm": "الخميرية", "lao": "اللاوية", "mon": "المنغولية",
    "pus": "البشتوية", "som": "الصومالية", "amh": "الأمهرية", "hau": "الهوسا", "yor": "اليوروبا",
    "nob": "النرويجية", "nno": "النرويجية", "spa-419": "الإسبانية", "mul": "متعددة اللغات", "zxx": "بلا لغة",
    "qaa": "غير محددة", "und": "غير معروفة",
}
_EXTRA_LANG_NAMES_EN = {
    "bul": "Bulgarian", "est": "Estonian", "hrv": "Croatian", "scr": "Croatian", "ice": "Icelandic",
    "isl": "Icelandic", "lit": "Lithuanian", "lav": "Latvian", "slo": "Slovak", "slk": "Slovak",
    "slv": "Slovenian", "srp": "Serbian", "scc": "Serbian", "cat": "Catalan", "baq": "Basque",
    "eus": "Basque", "glg": "Galician", "fil": "Filipino", "tgl": "Filipino", "tam": "Tamil",
    "tel": "Telugu", "kur": "Kurdish", "swa": "Swahili", "mac": "Macedonian", "mkd": "Macedonian",
    "bos": "Bosnian", "alb": "Albanian", "sqi": "Albanian", "geo": "Georgian", "kat": "Georgian",
    "arm": "Armenian", "hye": "Armenian", "aze": "Azerbaijani", "kaz": "Kazakh", "uzb": "Uzbek",
    "mal": "Malayalam", "kan": "Kannada", "mar": "Marathi", "pan": "Punjabi", "guj": "Gujarati",
    "nep": "Nepali", "sin": "Sinhala", "khm": "Khmer", "lao": "Lao", "mon": "Mongolian",
    "pus": "Pashto", "som": "Somali", "amh": "Amharic", "hau": "Hausa", "yor": "Yoruba",
    "nob": "Norwegian", "nno": "Norwegian", "spa-419": "Spanish", "mul": "Multiple languages",
    "zxx": "No language", "qaa": "Unspecified", "und": "Unknown",
}


def lang_names(lang=None) -> dict:
    """ISO 639-2 code -> language name in the interface language (Arabic names in Arabic, English
    names otherwise), for the track lists in the UI."""
    from .subs import sidecar
    ar = (i18n.normalize(lang) if lang else i18n.language()) == "ar"
    names = {c3: (a if ar else en) for c3, (_c2, en, a) in sidecar.LANGS.items()}
    for _c2, c3, a, en in LANGUAGES:
        names.setdefault(c3, a if ar else en)
    if ar:
        names["ara"] = "العربية"
    for k, v in _EXTRA_LANG_NAMES.items():
        names.setdefault(k, v if ar else _EXTRA_LANG_NAMES_EN.get(k, k))
    return names


def languages() -> list[dict]:
    """The target languages of the UI dropdown (about 20, Arabic names; Modern Standard Arabic first).
    Taken from ``subs.translate.language_choices`` when available (same codes as the translator)."""
    try:
        from .subs import translate as trm
        choices = trm.language_choices()
        out = []
        for c in choices[:20]:
            info = trm.language_info(c["code"])
            out.append(_lang_entry(c["code"], info.get("code3") or "und", c["name_ar"], c["name_en"]))
        if not any(e["code"] == "tl" for e in out) and any(c["code"] == "tl" for c in choices):
            info = trm.language_info("tl")
            out.append(_lang_entry("tl", info.get("code3") or "fil", info["name_ar"], info["name_en"]))
        if out:
            return out
    except Exception:  # noqa: BLE001 - fall back to the built-in list
        pass
    return [_lang_entry(*row) for row in LANGUAGES]


def resolve_language(value) -> dict:
    """Target language from a dropdown code or free text (Arabic or English name, ISO code).

    Returns {"code2", "code3", "name_ar", "name_en", "rtl", "prompt", "custom"}; ``prompt`` is what
    goes to ``translate_srt`` (the value as chosen: the translator resolves codes, names and free
    text itself with ``language_info``; the other keys describe the new subtitle track).
    """
    raw = str(value or "").strip()
    if not raw:
        raw = "ar"
    if len(raw) > 60:
        raise AppError(tr("srv.lang_name_too_long"))
    try:
        from .subs import translate as trm
        info = trm.language_info(raw)
        code2 = info.get("code") or ""
        e = _lang_entry(code2, info.get("code3") or "und", info.get("name_ar") or raw, info.get("name_en") or raw)
        e.update(rtl=bool(info.get("rtl")), prompt=raw, custom=not info.get("standard", True))
        if e["custom"]:
            e["name_ar"] = raw                       # free text ("Egyptian Arabic") is shown as typed
        return e
    except ImportError:
        pass
    low = raw.casefold()
    from .subs import sidecar
    for row in LANGUAGES:
        code2, code3, name_ar, name_en = row
        names = {code2, code3, name_ar.casefold(), name_en.casefold(), name_en.split(" (")[0].casefold()}
        if row[0] == "ar":
            names |= {"arabic", "العربية", "عربي", "الفصحى", "fusha", "msa"}
        if low in names or low.removeprefix("ال") in {n.removeprefix("ال") for n in names}:
            e = _lang_entry(*row)
            known = sidecar.norm_lang(code2) != "und"
            e.update(prompt=code2 if known else name_en, custom=False)
            return e
    if low in _EXTRA_LANGS:
        e = _lang_entry(*_EXTRA_LANGS[low])
        e.update(prompt=e["name_en"], custom=True)
        return e
    c3 = sidecar.norm_lang(raw)
    if c3 != "und":
        li = sidecar.lang_info(c3)
        e = _lang_entry(li["code2"], c3, li["name_ar"], li["name_en"])
        e.update(prompt=li["code2"] or li["name_en"], custom=True)
        return e
    return {"code": "", "code2": "", "code3": "und", "name_ar": raw, "name_en": raw, "rtl": False,
            "prompt": raw, "custom": True}


# ----------------------------------------------------------------------------- subtitles

def _subs_dir(jd: Path) -> Path:
    d = jd / "subs"
    d.mkdir(parents=True, exist_ok=True)
    return d


_folder_locks: dict[str, threading.RLock] = {}
_folder_locks_guard = threading.Lock()


def _folder_lock(jd: Path) -> threading.RLock:
    """One lock per job folder around the app's own writes of ``<job>/subs`` (two «فحص» at once, a
    user-picked subtitle while the copy's job normalises the same one)."""
    key = os.path.normcase(str(Path(jd).resolve()))
    with _folder_locks_guard:
        lk = _folder_locks.get(key)
        if lk is None:
            lk = _folder_locks[key] = threading.RLock()
        return lk


def movie_offset(probe: dict | None) -> float:
    """The container start time of a movie (``probe["start_time"]``: ~1.4 s for many MP4/M2TS files,
    600 s for some Blu-ray clips). External subtitle files count from 0 (playback time); everything
    else of the program (keyframes, report items, cuts, extracted tracks) uses container time, so
    sidecar cues are shifted by this offset when they are normalised."""
    try:
        v = float((probe or {}).get("start_time") or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return v if math.isfinite(v) else 0.0


def _movie_offset_of(movie: Path) -> float:
    try:
        return movie_offset(probe_movie(movie))
    except Exception:  # noqa: BLE001 - not a readable movie: no shift
        return 0.0


def _src_signature(path) -> tuple:
    try:
        st = Path(path).stat()
    except OSError:
        return (None, None)
    return (st.st_size, st.st_mtime_ns)


def prepared_sidecars(movie: Path, jd: Path, *, refresh: bool = False, offset: float | None = None) -> list[dict]:
    """The movie's external subtitle files, normalised into ``<job>/subs`` (``sidecar.prepare_sidecars``),
    on the movie's timeline (``offset`` = container start time; default from the cached probe).

    Always asks ``sidecar.prepare_sidecars``, which re-normalises a file that changed, appeared or
    vanished since the last time, so a subtitle the user replaced next to the movie is the one
    translated, cleaned and muxed."""
    from .subs import sidecar
    movie = Path(movie)
    subs = _subs_dir(jd)
    if offset is None:
        offset = _movie_offset_of(movie)
    with _folder_lock(jd):
        if refresh:
            try:
                (subs / "sidecars.json").unlink()
            except OSError:
                pass
        return sidecar.prepare_sidecars(movie, subs, offset=float(offset))


def _user_externals(jd: Path) -> list[dict]:
    data = util.read_json(_subs_dir(jd) / "user_externals.json", [])
    return [d for d in data if isinstance(d, dict) and d.get("path") and Path(d["path"]).is_file()] \
        if isinstance(data, list) else []


def subtitle_sources(movie: Path, probe: dict, jd: Path, sidecars=None) -> tuple[list[dict], bool]:
    """Translation sources for the UI dropdown, best first (``sidecar.rank_sources(..., "main")``).

    When the tracks were extracted already (review stage ``subs``) the real files are used; before
    that the embedded text tracks are listed by the file names they will get (cue counts from the
    probe). Subtitle files the user picked by hand are appended. Returns (sources, extracted)."""
    from .subs import sidecar, tracks
    if sidecars is None:
        sidecars = prepared_sidecars(movie, jd, offset=movie_offset(probe))
    extracted = tracks.load_extracted(_subs_dir(jd))
    if extracted is not None:
        mapping = getattr(extracted, "files", None) or extracted
        srcs = sidecar.rank_sources(probe, mapping, sidecars, "main")
        done = True
    else:
        prov = {t["index"]: str(jd / "subs" / f"s{t['sub_index']:02d}.srt") for t in tracks.list_text_tracks(probe)}
        srcs = sidecar.rank_sources(probe, prov, sidecars, "main")
        done = False
    by_index = {s.get("index"): s for s in probe.get("subtitles") or []}
    names = None
    for s in srcs:                       # languages the sidecar table does not know ("slo", "bul" ...)
        st = by_index.get(s.get("index")) if s.get("kind") == "embedded" else None
        code = str((st or {}).get("language") or "").lower()
        if st and s.get("language") == "und" and code and code != "und":
            names = names or lang_names()
            if code in names:
                s["language"] = code
                s["label_ar"] = sidecar.label_ar(s, name=names[code])
    ids = {s["id"] for s in srcs}
    for u in _user_externals(jd):
        if u.get("id") not in ids:
            srcs.append(u)
    return json_safe(srcs), done


def add_external_subtitle(movie, sub_path) -> dict:
    """Normalise a subtitle file picked by the user (any folder) into the movie's job folder
    (``sidecar.normalize`` as ``ext_NN`` with NN >= 50, shifted to the movie's timeline like the
    sidecars) and remember it. Returns its source dict. Every call reads the file
    again, so the copy job always uses its current content."""
    movie = movie_path(movie)
    jd = config.job_dir(movie)
    with _folder_lock(jd):
        return _add_external_subtitle(movie, jd, sub_path)


def _add_external_subtitle(movie: Path, jd: Path, sub_path) -> dict:
    from .subs import sidecar
    p = Path(clean_path(sub_path))
    if not p.is_file():
        raise AppError(tr("srv.sub_file_not_found", path=p), 404)
    if p.suffix.lower() not in SUB_EXTS:
        raise AppError(tr("srv.sub_format_unsupported"))
    if p.stat().st_size > 30 * 1024 * 1024:
        raise AppError(tr("srv.sub_file_too_big"))
    subs = _subs_dir(jd)
    size, mtime = _src_signature(p)
    raw = p.read_bytes()
    text, enc = sidecar.decode_bytes(raw)
    fmt = p.suffix.lower().lstrip(".")
    if fmt in ("srt", "vtt"):
        cue_texts = sidecar.srt_cue_texts(text)
    else:
        cue_texts = [line.split(",", 9)[-1] for line in text.splitlines() if line.startswith("Dialogue:")]
    if not cue_texts:
        raise AppError(tr("srv.sub_file_empty"))
    lang = sidecar.guess_language("\n".join(cue_texts))
    info = {"path": str(p), "name": p.name, "format": fmt, "exact": False, "language": lang,
            "language_from": "content" if lang != "und" else "", "hearing_impaired": sidecar.looks_sdh(cue_texts),
            "forced": False, "default": False, "encoding": enc, "cues": len(cue_texts)}
    known = util.read_json(subs / "user_externals.json", [])
    known = known if isinstance(known, list) else []
    key = os.path.normcase(str(p.resolve()))
    n = next((k.get("n") for k in known if os.path.normcase(str(k.get("original_path") or "")) == key), None)
    if not isinstance(n, int):
        used = {k.get("n") for k in known}
        n = next((i for i in range(50, 100) if i not in used), 50 + len(known) % 50)
    offset = _movie_offset_of(movie)
    try:
        res = sidecar.normalize(info, subs, n, offset=offset)
    except (OSError, util.FFError) as exc:
        raise AppError(tr("srv.sub_file_unreadable"), 400, str(exc)) from exc
    src = {"id": res["id"], "kind": "external", "index": None, "path": res["srt"], "ass": res.get("ass"),
           "name": p.name, "original_path": str(p.resolve()), "language": sidecar.norm_lang(lang),
           "title": res.get("title") or "", "forced": False, "hearing_impaired": bool(info["hearing_impaired"]),
           "cues": res.get("cues") or len(cue_texts), "user_picked": True, "n": n,
           "offset": res.get("offset", offset), "src_size": size, "src_mtime": mtime}
    src["label_ar"] = sidecar.label_ar(src)
    known = [k for k in known if k.get("n") != n and os.path.normcase(str(k.get("original_path") or "")) != key]
    known.append(src)
    util.write_json(subs / "user_externals.json", json_safe(known))
    return json_safe(src)


# ----------------------------------------------------------------------------- output naming

_reserved_outputs: set[str] = set()
_reserve_lock = threading.Lock()


def default_output_dir(movie: Path, output_dir=None) -> Path:
    """The folder of the new copy: the job option, else the settings, else next to the movie."""
    for cand in (output_dir, config.get("output_dir")):
        s = clean_path(cand) if cand else ""
        if s:
            return Path(s)
    return Path(movie).parent


def next_output_path(movie, out_dir=None, *, reserve: bool = False) -> Path:
    """``<stem>.Family.mkv`` in ``out_dir`` (default: next to the movie), ``.Family.2.mkv`` ... when
    taken. Never returns an existing file (or a name reserved by a running job)."""
    movie = Path(movie)
    out_dir = Path(out_dir) if out_dir else movie.parent
    stem = movie.stem
    with _reserve_lock:
        n = 1
        while True:
            name = f"{stem}.{OUTPUT_TAG}.mkv" if n == 1 else f"{stem}.{OUTPUT_TAG}.{n}.mkv"
            cand = out_dir / name
            key = os.path.normcase(str(cand))
            if not cand.exists() and key not in _reserved_outputs and \
                    os.path.normcase(str(cand)) != os.path.normcase(str(movie)):
                if reserve:
                    _reserved_outputs.add(key)
                return cand
            n += 1


def _release_output(path) -> None:
    with _reserve_lock:
        _reserved_outputs.discard(os.path.normcase(str(path)))


def sidecar_srt_path(out_movie: Path, lang2: str) -> Path:
    """``<out_stem>.<lang2>.srt`` next to the output (``.2``, ``.3`` ... when taken)."""
    out_movie = Path(out_movie)
    tag = (lang2 or "und").lower()
    cand = out_movie.with_name(f"{out_movie.stem}.{tag}.srt")
    n = 2
    while cand.exists():
        cand = out_movie.with_name(f"{out_movie.stem}.{tag}.{n}.srt")
        n += 1
    return cand


def _check_writable(folder: Path) -> None:
    if not folder.is_dir():
        raise AppError(tr("srv.save_folder_missing", folder=folder))
    probe_file = folder / f".ff_write_test_{uuid.uuid4().hex[:8]}"
    try:
        with open(probe_file, "wb") as f:
            f.write(b"0")
    except OSError as exc:
        raise AppError(tr("srv.save_folder_not_writable", folder=folder), 400, str(exc)) from exc
    finally:
        try:
            probe_file.unlink()
        except OSError:
            pass


# ----------------------------------------------------------------------------- job registry

class Job:
    """One background job: its Progress, thread and the movie it belongs to."""

    def __init__(self, job_id: str, kind: str, progress: util.Progress, movie: Path | None, folder: str | None,
                 options: dict | None = None):
        self.id = job_id
        self.kind = kind
        self.progress = progress
        self.movie = movie
        self.folder = folder
        self.options = options or {}
        self.thread: threading.Thread | None = None
        self.created = time.time()

    @property
    def running(self) -> bool:
        return self.progress.state == "running"


_jobs: dict[str, Job] = {}
_jobs_lock = threading.Lock()


def _new_task_id(kind: str) -> str:
    return f"{re.sub(r'[^a-z]', '', kind.lower()) or 'job'}-{uuid.uuid4().hex[:10]}"


def run_job(kind: str, target, *, stages=None, movie=None, folder=None, args=(), kwargs=None,
            options=None) -> str:
    """Start ``target(progress, *args, **kwargs)`` in a daemon thread and register its Progress.

    The return value of ``target`` becomes ``progress.result`` (state "done"); util.Cancelled ends
    the job as "cancelled"; any other exception as "error" with an Arabic message (see
    :func:`error_message_ar`) and the traceback in ``error_detail``. Returns the job id.
    """
    progress = util.Progress(kind, stages)
    job = Job(_new_task_id(kind), kind, progress, Path(movie) if movie else None, folder, options)

    def runner():
        try:
            result = target(progress, *args, **(kwargs or {}))
            if progress.cancelled:
                _mark_cancelled(progress)
            elif progress.state == "running":
                progress.done(json_safe(result))
        except util.Cancelled:
            progress.log("job cancelled")
            _mark_cancelled(progress)
        except BaseException as exc:  # noqa: BLE001 - every failure must reach the UI
            if progress.cancelled:
                progress.log(f"job cancelled ({type(exc).__name__}: {exc})")
                _mark_cancelled(progress)
            else:
                detail = getattr(exc, "detail", "")
                if detail:                          # logged before the state changes: the UI stops polling then
                    progress.log(f"detail: {str(detail)[-1500:]}")
                progress.log(f"ERROR: {type(exc).__name__}: {str(exc)[-500:]}")
                progress.fail(error_message_ar(exc), exc)
        finally:
            with _jobs_lock:
                _prune_jobs()

    t = threading.Thread(target=runner, name=f"ff-{job.id}", daemon=True)
    job.thread = t
    with _jobs_lock:
        _jobs[job.id] = job
    t.start()
    return job.id


def _mark_cancelled(progress: util.Progress) -> None:
    progress.cancel()
    try:
        progress.check_cancel()            # sets state = "cancelled" and the finish time
    except util.Cancelled:
        pass
    progress.set(message_ar=tr("srv.cancelled"))


def _prune_jobs() -> None:
    finished = [j for j in _jobs.values() if not j.running]
    if len(finished) > MAX_FINISHED_JOBS:
        finished.sort(key=lambda j: j.created)
        for j in finished[:len(finished) - MAX_FINISHED_JOBS]:
            _jobs.pop(j.id, None)


def get_job(job_id: str) -> Job | None:
    with _jobs_lock:
        return _jobs.get(str(job_id or ""))


def job_info(job_id: str) -> dict | None:
    """Progress dict of a job for the UI (+ id, kind, movie, job folder id); None if unknown."""
    job = get_job(job_id)
    if job is None:
        return None
    d = job.progress.to_dict()
    d.update({"id": job.id, "kind": job.kind, "movie": str(job.movie) if job.movie else None, "job": job.folder})
    return json_safe(d)


def cancel_job(job_id: str) -> bool:
    """Ask a job to stop (it stops at its next cancellation check). False if the id is unknown."""
    job = get_job(job_id)
    if job is None:
        return False
    if job.running:
        job.progress.cancel()
        job.progress.log("cancel requested by the user")
        job.progress.set(message_ar=tr("srv.cancelling"))
    return True


def active_job(kind: str, folder: str | None) -> str | None:
    """Id of a running job of ``kind`` for the movie with job folder id ``folder``."""
    with _jobs_lock:
        for j in sorted(_jobs.values(), key=lambda j: -j.created):
            if j.kind == kind and j.folder == folder and j.running:
                return j.id
    return None


def latest_job(kind: str, folder: str | None) -> str | None:
    """Id of the newest job (running or finished) of ``kind`` for a movie."""
    with _jobs_lock:
        for j in sorted(_jobs.values(), key=lambda j: -j.created):
            if j.kind == kind and j.folder == folder:
                return j.id
    return None


def list_jobs() -> list[dict]:
    with _jobs_lock:
        jobs = sorted(_jobs.values(), key=lambda j: -j.created)
    return [{"id": j.id, "kind": j.kind, "state": j.progress.state, "movie": str(j.movie) if j.movie else None,
             "job": j.folder, "created": j.created} for j in jobs]


class SpanProgress(util.Progress):
    """Progress handed to a sub-task: its 0..1 fraction is mapped onto ``[lo, hi]`` of the parent
    job, messages and log lines go to the parent, cancellation is the parent's. The sub-task's stage
    names are translated with ``stage_map`` (unknown ones are ignored, so the parent's checklist
    never jumps back)."""

    def __init__(self, parent: util.Progress, lo: float, hi: float, stage_map: dict | None = None):
        super().__init__(parent.kind, parent.stages)
        self.parent = parent
        self.lo, self.hi = float(lo), float(hi)
        self.stage_map = dict(stage_map or {})

    def set(self, stage=None, fraction=None, message_ar=None):
        super().set(stage=stage, fraction=fraction, message_ar=message_ar)
        mapped = None
        if fraction is not None:
            try:
                f = max(0.0, min(1.0, float(fraction)))
            except (TypeError, ValueError):
                f = 0.0
            mapped = self.lo + (self.hi - self.lo) * f
        parent_stage = self.stage_map.get(stage) if stage else None
        keys = [k for k, _l in (self.parent.stages or [])]
        if parent_stage not in keys:
            parent_stage = None
        elif keys.index(parent_stage) < (keys.index(self.parent.stage) if self.parent.stage in keys else -1):
            parent_stage = None                       # never move the checklist backwards
        self.parent.set(stage=parent_stage, fraction=mapped, message_ar=message_ar)

    def log(self, msg: str):
        self.parent.log(msg)

    def cancel(self):
        self.parent.cancel()

    @property
    def cancelled(self) -> bool:
        return self.parent.cancelled

    def check_cancel(self):
        self.parent.check_cancel()

    def done(self, result=None):      # a sub-task cannot finish the parent job
        self.result = result

    def fail(self, error_ar: str, exc=None):
        self.parent.log(f"sub-task error: {error_ar}")

    def to_dict(self) -> dict:
        return self.parent.to_dict()


# ----------------------------------------------------------------------------- engine helpers

def engine_preflight(cfg: dict | None = None) -> str | None:
    """A quick offline check before a job that needs Claude: an Arabic message when the selected
    engine obviously cannot work (no API key, SDK missing, CLI not found), else None."""
    from .ai import engine as eng
    cfg = config.load() if cfg is None else {**config.DEFAULTS, **cfg}
    kind = str(cfg.get("engine") or "anthropic")
    if kind == "anthropic":
        if not (str(cfg.get("api_key") or "").strip() or os.environ.get("ANTHROPIC_API_KEY", "").strip()):
            return eng.AR["no_key"]
        import importlib.util
        if importlib.util.find_spec("anthropic") is None:
            return eng.AR["sdk_missing"]
    elif kind == "claude_cli":
        if not eng.ClaudeCliEngine(cfg).cli_command():
            return eng.AR["cli_missing"]
    elif kind not in eng.ENGINES:
        return eng.AR["unknown_engine"].format(name=kind)
    return None


def make_engine(cfg: dict | None, jd: Path):
    from .ai import engine as eng
    return eng.make_engine(cfg, ai_log_dir=jd / "ai")


# ----------------------------------------------------------------------------- cost estimates

def _counts_for_estimate(jd: Path, sources: list[dict]) -> dict:
    """Keyframe / sheet / cue counts known from earlier stages (None = unknown: the pipeline then
    estimates them from the duration)."""
    kf = util.read_json(jd / "kf" / "index.json")
    sheets = util.read_json(jd / "sheets" / "index.json")
    cues = 0
    for s in sources or []:
        cues = max(cues, int(s.get("cues") or 0))
    return {"kf_count": len(kf) if isinstance(kf, list) and kf else None,
            "sheets_count": len(sheets) if isinstance(sheets, list) and sheets else None,
            "cues_count": cues or None,
            "exact": isinstance(kf, list) and isinstance(sheets, list) and bool(kf) and bool(sheets)}


def review_estimate(probe: dict, jd: Path, sources: list[dict], cfg: dict | None = None) -> dict | None:
    """``review.pipeline.estimate_cost`` with the counts known so far (real ones after the keyframe /
    sheet stages ran). ``usd_value`` is the API price (0 for the subscription engine) and
    ``usd_equivalent`` the API value of the same work. None when the pipeline is missing."""
    try:
        from .review import pipeline
    except ImportError:
        return None
    cfg = config.load() if cfg is None else cfg
    counts = _counts_for_estimate(jd, sources)
    try:
        est = pipeline.estimate_cost(probe, counts["kf_count"], counts["sheets_count"], counts["cues_count"], cfg)
    except Exception as exc:  # noqa: BLE001 - an estimate must never break the page
        return {"error": f"{type(exc).__name__}: {exc}", **counts}
    est = dict(est or {}) if isinstance(est, dict) else {"value": est}
    usd = None
    for k in ("usd_estimate", "usd", "total_usd", "usd_total"):
        if isinstance(est.get(k), (int, float)):
            usd = float(est[k])
            break
    assumptions = est.get("assumptions") if isinstance(est.get("assumptions"), dict) else {}
    counts.update(kf_count=counts["kf_count"] or assumptions.get("keyframes"),
                  sheets_count=counts["sheets_count"] or assumptions.get("sheets"),
                  cues_count=counts["cues_count"] or assumptions.get("cues"))
    return json_safe({**est, "usd_value": usd, **counts})


def translate_estimate(cues: int, cfg: dict | None = None) -> dict:
    """Rough cost of translating ``cues`` subtitle lines with the API engine (glossary + batches of
    ~110 lines with context and adaptive thinking)."""
    from .ai import engine as eng
    cfg = config.load() if cfg is None else cfg
    cues = max(0, int(cues or 0))
    batches = max(1, math.ceil(cues / 110)) if cues else 0
    tokens_in = cues * 28 + batches * 3500 + (cues * 12 if cues else 0)
    tokens_out = cues * 40 + batches * 1500 + (800 if cues else 0)
    model = str(cfg.get("model_api") or "claude-opus-5-5")
    return {"cues": cues, "batches": batches, "input_tokens": tokens_in, "output_tokens": tokens_out,
            "usd": round(eng.estimate_usd(model, tokens_in, tokens_out), 2), "model": model}


# ----------------------------------------------------------------------------- movie overview

def _review_state(jd: Path, has_report: bool) -> str:
    if has_report:
        return "done"
    markers = [jd / "kf" / "index.json", jd / "kf" / "meta.json", jd / "sheets" / "index.json",
               jd / "subs" / "tracks.json"]
    if any(p.exists() for p in markers):
        return "partial"
    for name in ("review", "ai", "sheets"):          # stage caches of review.pipeline
        folder = jd / name
        if folder.is_dir() and any(folder.glob("*.json")):
            return "partial"
    return "new"


def movie_summary(probe: dict) -> dict:
    """Display facts of a probe for the movie card (technical strings stay left-to-right)."""
    from .review import report as rpt
    v = probe.get("video") or {}
    dv = v.get("dv") or None
    hdr = {"pq": "HDR10", "hlg": "HLG"}.get(v.get("hdr") or "", "")
    dv_label = ""
    if isinstance(dv, dict) and dv.get("profile") is not None:
        dv_label = f"Dolby Vision P{dv['profile']}" + ((" " + tr("srv.dv_two_layers")) if dv.get("el") else "")
    return {
        "name": Path(probe.get("path") or "").name,
        "folder": str(Path(probe.get("path") or "").parent),
        "title": probe.get("title") or "",
        "size": probe.get("size") or 0,
        "size_h": util.human_size(probe.get("size") or 0),
        "duration": probe.get("duration") or 0.0,
        "duration_h": util.hms(probe.get("duration") or 0.0),
        "video": rpt.movie_info(probe).get("video", ""),
        "resolution": f"{v.get('width')}×{v.get('height')}" if v.get("width") else "",
        "codec": str(v.get("codec") or "").upper(),
        "hdr": hdr,
        "dv": dv_label,
        "bit_depth": v.get("bit_depth"),
        "fps": v.get("fps"),
        "container": (probe.get("format") or "").split(",")[0],
        "audio": [{"index": a.get("index"), "language": a.get("language"), "codec": a.get("codec"),
                   "profile": a.get("profile"), "channels": a.get("channels"), "layout": a.get("layout"),
                   "title": a.get("title"), "default": a.get("default")} for a in probe.get("audio") or []],
        "subtitles": [{"index": s.get("index"), "language": s.get("language"), "codec": s.get("codec"),
                       "text": s.get("text"), "image": s.get("image"), "title": s.get("title"),
                       "forced": s.get("forced"), "hearing_impaired": s.get("hearing_impaired"),
                       "default": s.get("default"), "cues": s.get("cues")} for s in probe.get("subtitles") or []],
        "chapters": len(probe.get("chapters") or []),
        "attachments": len(probe.get("attachments") or []),
    }


_AR_AVI = "srv.avi_no_copy"            # catalog keys, translated when used
_AR_TS = "srv.ts_no_cut"
_AR_UNSUPPORTED = "srv.cut_unsupported"


def _builtin_support(probe: dict) -> dict:
    """What the cutter of this version can do with a container (verified: AVI cannot even be copied,
    MPEG-TS/M2TS cannot be cut but a subtitles-only copy works; MKV/MP4/MOV work with any codec)."""
    names = {n.strip() for n in str(probe.get("format") or "").lower().split(",")}
    if "avi" in names:
        return {"cut": False, "copy": False, "message_ar": tr(_AR_AVI), "source": "builtin"}
    if "mpegts" in names:
        return {"cut": False, "copy": True, "message_ar": tr(_AR_TS), "source": "builtin"}
    return {"cut": True, "copy": True, "message_ar": "", "source": "builtin"}


def _support_from(res) -> dict:
    """Uniform {"cut", "copy", "message_ar"} from the cutter's source_support() answer (a dict, a
    (ok, message) pair, a bool, an Arabic message or None)."""
    if res is None:
        return {"cut": True, "copy": True, "message_ar": "", "source": "cutter"}
    if isinstance(res, bool):
        return {"cut": res, "copy": True, "message_ar": "" if res else tr(_AR_UNSUPPORTED), "source": "cutter"}
    if isinstance(res, str):
        return {"cut": not res.strip(), "copy": True, "message_ar": res.strip(), "source": "cutter"}
    if isinstance(res, (tuple, list)):
        ok = bool(res[0]) if res else True
        msg = str(res[1] or "") if len(res) > 1 else ""
        return {"cut": ok, "copy": True, "message_ar": msg or ("" if ok else tr(_AR_UNSUPPORTED)), "source": "cutter"}
    if isinstance(res, dict):
        def first(keys, default):
            for k in keys:
                if k in res and res[k] is not None:
                    return res[k]
            return default
        cut = bool(first(("cut", "cuts", "can_cut", "ok", "supported"), True))
        copy = first(("copy", "can_copy"), None)
        # a source that cannot be cut and would need a remux first cannot be copied either
        copy = bool(copy) if copy is not None else (cut or not res.get("needs_remux"))
        msg = first(("message_ar", "reason_ar", "warning_ar", "error_ar", "note_ar"), "")
        if not msg and isinstance(res.get("warnings_ar"), list):
            msg = " ".join(str(w) for w in res["warnings_ar"] if w)
        msg = str(msg or "")
        if not msg and not cut:
            msg = tr(_AR_UNSUPPORTED)
        return {**{k: v for k, v in res.items() if k not in ("cut", "copy", "message_ar")},
                "cut": cut, "copy": copy, "message_ar": msg, "source": "cutter"}
    return {"cut": True, "copy": True, "message_ar": "", "source": "cutter"}


def edit_support(probe: dict) -> dict:
    """Can a copy of this movie be made, and can scenes be cut from it? ``{"cut", "copy", "message_ar"}``.
    Asks the cutter's early check (``edit.cutter.source_support(probe)``); the built-in container
    rule answers when that check fails. Shown on the movie card BEFORE the paid review and enforced
    by :func:`normalize_edit_options` before any translation."""
    from .edit import cutter
    try:
        return json_safe(_support_from(cutter.source_support(probe)))
    except Exception as exc:  # noqa: BLE001 - the check must never break the movie card
        import logging
        logging.getLogger("familyfilter.app").warning("cutter.source_support failed: %r", exc)
    return _builtin_support(probe)


def report_key(report: dict | None) -> str:
    """Identity of a report's scene list: the ids are positional (I01.. by time), so a new review
    can give an id to another scene. The UI keeps its ticks only for the same key and sends it with
    the copy job, which refuses a stale selection."""
    if not isinstance(report, dict):
        return ""
    basis = []
    for i in report.get("items") or []:
        if not isinstance(i, dict):
            continue
        try:
            s, e = round(float(i.get("start") or 0.0), 3), round(float(i.get("end") or 0.0), 3)
        except (TypeError, ValueError):
            s, e = 0.0, 0.0
        basis.append([str(i.get("id")), str(i.get("group") or ""), str(i.get("category") or ""), s, e,
                      bool(i.get("false_positive"))])
    return hashlib.sha1(json.dumps(basis, ensure_ascii=True).encode("ascii")).hexdigest()[:16]


def _norm_model(model) -> str:
    try:
        from .ai import engine as eng
        aliases = eng.MODEL_ALIASES
    except Exception:  # noqa: BLE001
        aliases = {}
    m = str(model or "").strip().lower()
    return aliases.get(m, m)


def _review_info(jd: Path, report: dict | None, cfg: dict) -> dict:
    """Whether a new review reuses the saved answers: the review cache is keyed by the model (and
    effort), so after a model change «إعادة المراجعة» is a new, fully paid review."""
    kind = str(cfg.get("engine") or "")
    if kind == "claude_cli":
        current = cfg.get("model_cli") or "opus"
    elif kind == "anthropic":
        current = cfg.get("model_api") or "claude-opus-5-5"
    else:
        current = kind
    previous = (report or {}).get("model") if report else None
    if not previous:                                       # an unfinished review: its last request
        runs = (util.read_json(jd / "review" / "costs.json", {}) or {}).get("runs") if (jd / "review").is_dir() else None
        if isinstance(runs, list) and runs and isinstance(runs[-1], dict):
            previous = runs[-1].get("model")
    same = True if kind == "mock" or not previous else _norm_model(previous) == _norm_model(current)
    return {"previous_model": previous or "", "current_model": str(current or ""), "same_model": same}


def movie_overview(path, cfg: dict | None = None, *, allow_network: bool = True) -> dict:
    """Everything the UI shows after «فحص»: probe, job id, movie card facts, cached report,
    sidecar files, translation sources, review state, running jobs, default output path, estimates,
    what can be done with the file (``edit_support``). ``allow_network=False`` refuses a path on
    another computer before Windows contacts it (the page asks for an explicit «فحص» first).
    Raises AppError with an Arabic message."""
    if not allow_network and is_network_path(path):
        raise AppError(tr("srv.network_movie_confirm"), 409)
    movie = movie_path(path)
    cfg = config.load() if cfg is None else cfg
    try:
        probe = probe_movie(movie)
    except FileNotFoundError:
        raise AppError(tr("srv.file_not_found", name=movie), 404) from None
    except util.FFError as exc:
        raise _ff_error_ar(exc) from exc
    if not probe.get("video"):
        raise AppError(tr("srv.no_video_stream"))
    jd = config.job_dir(movie)
    fid = jd.name
    from .review import report as rpt
    report = rpt.load_report(jd)
    warnings = []
    support = edit_support(probe)
    if support.get("message_ar"):
        warnings.append(support["message_ar"])
    try:
        sidecars = prepared_sidecars(movie, jd, offset=movie_offset(probe))
    except Exception as exc:  # noqa: BLE001
        sidecars = []
        warnings.append(tr("srv.external_subs_unreadable"))
        util.NullProgress().log(f"sidecars: {exc!r}")
    try:
        sources, extracted = subtitle_sources(movie, probe, jd, sidecars)
    except Exception as exc:  # noqa: BLE001
        sources, extracted = [], False
        warnings.append(tr("srv.subs_list_failed", name=type(exc).__name__))
    text_tracks = [s for s in probe.get("subtitles") or [] if s.get("text")]
    image_tracks = [s for s in probe.get("subtitles") or [] if s.get("image")]
    image_only = bool(image_tracks) and not text_tracks and not any(sc.get("srt") for sc in sidecars)
    out_dir = default_output_dir(movie)
    try:
        default_out = str(next_output_path(movie, out_dir))
    except OSError:
        default_out = ""
    review_sources = []
    try:
        from .subs import sidecar
        review_sources = sidecar.rank_sources(probe, {s["index"]: s["path"] for s in sources
                                                      if s.get("kind") == "embedded"}, sidecars, "review")
    except Exception:  # noqa: BLE001
        pass
    est = review_estimate(probe, jd, review_sources[:1] or sources[:1], cfg)
    best_cues = int((sources[0].get("cues") if sources else 0) or 0)
    return json_safe({
        "ok": True,
        "path": str(movie),
        "job": fid,
        "probe": probe,
        "movie": movie_summary(probe),
        "report": report,
        "review_state": _review_state(jd, report is not None),
        "sidecars": sidecars,
        "subtitle_sources": sources,
        "sources_extracted": extracted,
        "image_only_subs": image_only,
        "no_text_subs": not sources,
        "jobs": {"review": active_job("review", fid), "edit": active_job("edit", fid),
                 "last_review": latest_job("review", fid), "last_edit": latest_job("edit", fid)},
        "output_dir": str(out_dir),
        "default_output": default_out,
        "estimate": est,
        "translate_estimate": translate_estimate(best_cues, cfg) if best_cues else None,
        "engine": cfg.get("engine"),
        "edit_support": support,
        "report_key": report_key(report) if report else "",
        "review_info": _review_info(jd, report, cfg),
        "network": is_network_path(str(movie)),
        "warnings_ar": warnings,
    })


def report_for(path=None, job=None) -> tuple[str, Path, dict]:
    """(job id, job folder, report) for a movie path or a job id. Raises AppError 404."""
    from .review import report as rpt
    if job:
        jd = job_dir_for_id(job)
    elif path:
        jd = config.job_dir(movie_path(path))
    else:
        raise AppError(tr("srv.choose_movie"), 400)
    rep = rpt.load_report(jd)
    if rep is None:
        raise AppError(tr("srv.no_report_yet"), 404)
    return jd.name, jd, rep


def report_payload(path=None, job=None) -> dict:
    """The report plus the labels the UI needs (groups, categories, severities, stats)."""
    from .review import report as rpt
    fid, jd, rep = report_for(path, job)
    return json_safe({
        "ok": True, "job": fid, "report": rep, "report_key": report_key(rep), "stats": rpt.group_stats(rep),
        "groups": rpt.GROUPS.to_dict(), "severities": rpt.SEVERITIES.to_dict(), "sources": rpt.SOURCES.to_dict(),
        "categories": {k: {"group": g, "label": lbl} for k, (g, lbl) in rpt.CATEGORIES.items()},
        "options": {"inappropriate": sorted(rpt.OPTION_INAPPROPRIATE), "violence": sorted(rpt.OPTION_VIOLENCE)},
        "html_ready": (jd / rpt.HTML_FILE).is_file(),
    })


_render_lock = threading.Lock()


REPORT_TOKEN_SLOT = "__FF_RUN_TOKEN__"     # stands for the run's token in report_web.html


def report_web_html(job: str, *, token: str | None = None) -> Path:
    """Render the printable report with thumbnails served by ``/api/file`` and return its path.
    With ``token`` every thumbnail address carries ``t=`` :data:`REPORT_TOKEN_SLOT` - a placeholder:
    the file lies in the work folder (another account may be able to read it), so the run's token is
    put in only by :func:`report_web_page`, in memory."""
    from .review import report as rpt
    fid, jd, rep = report_for(job=job)
    out = jd / "report_web.html"
    prefix = f"/api/file?job={fid}" + (f"&t={REPORT_TOKEN_SLOT}" if token else "") + "&rel="
    with _render_lock:                                # one temp file per job folder
        path = rpt.render_html(rep, jd, out_path=out, src_prefix=prefix, lang=i18n.language())
        _add_print_toolbar(Path(path))
        return path


def report_web_page(job: str, *, token: str | None = None) -> bytes:
    """The printable report page as sent to the browser: :func:`report_web_html` with the run's
    token in the thumbnail addresses (never written to disk)."""
    from urllib.parse import quote
    data = Path(report_web_html(job, token=token)).read_bytes()
    if token:
        data = data.replace(REPORT_TOKEN_SLOT.encode("ascii"), quote(str(token), safe="").encode("ascii"))
    return data


_PRINT_TOOLBAR = ('<div class="ff-toolbar" style="position:sticky;top:0;z-index:5;display:flex;gap:8px;'
                  'justify-content:flex-start;padding:10px 16px;background:#0b7a72">'
                  '<button id="ffPrint" type="button" style="font:inherit;font-weight:700;padding:7px 18px;'
                  'border:0;border-radius:8px;background:#fff;color:#0b7a72;cursor:pointer">{label}</button>'
                  '</div><style>@media print{.ff-toolbar{display:none!important}}</style>'
                  '<script src="/report_print.js"></script>')


def _html_escape(text: str) -> str:
    import html
    return html.escape(text, quote=True)


def _add_print_toolbar(path: Path) -> None:
    """Put a "Print the report" bar (srv.print_report) on the report page the program shows (served under the page CSP:
    the button's script is the static file /report_print.js). The standalone report.html is unchanged."""
    try:
        html = path.read_text(encoding="utf-8")
        if "ff-toolbar" in html or "<body>" not in html:
            return
        path.write_text(html.replace("<body>", "<body>" + _PRINT_TOOLBAR.replace("{label}", _html_escape(tr("srv.print_report"))), 1), encoding="utf-8")
    except OSError as exc:
        import logging
        logging.getLogger("familyfilter.app").warning("print toolbar not added to %s: %r", path, exc)


# ----------------------------------------------------------------------------- review job

def start_review(path, cfg: dict | None = None, engine=None, *, retry_refused: bool = False,
                 fresh: bool = False) -> str:
    """Start (or resume) the review of a movie in the background; returns the job id. A review
    already running for the same movie is returned instead of starting a second one.
    ``retry_refused`` asks the parts Claude refused (or that failed) again; ``fresh`` asks every AI
    question again (both are passed to ``pipeline.run_review``)."""
    movie = movie_path(path)
    fid = folder_id(movie)
    running = active_job("review", fid)
    if running:
        return running
    _refuse_if_busy("review", fid)
    from .review import pipeline
    if engine is None:
        msg = engine_preflight(cfg)
        if msg:
            raise AppError(msg, 400)
    if not config.tools().get("ffmpeg"):
        raise AppError(tr("srv.ffmpeg_not_found"), 400)
    stages = list(pipeline.STAGES)
    extra = {}
    if retry_refused:
        extra["retry_refused"] = True
    if fresh:
        extra["fresh"] = True
    with _start_lock:                       # the check and the registration are one step
        running = active_job("review", fid)
        if running:
            return running
        _refuse_if_busy("review", fid)
        return run_job("review", _review_worker, stages=stages, movie=movie, folder=fid,
                       args=(movie, fid, cfg, engine, extra))


# A review and a copy of the same movie never run together: both read and write the
# movie's subtitle files in <job>/subs (track extraction, normalised sidecars), and a review must not
# read a subtitle the copy job is rewriting (or the reverse).
_start_lock = threading.RLock()
_BUSY_AR = Texts({
    "edit": "srv.busy_edit",
    "review": "srv.busy_review",
})


def _refuse_if_busy(kind: str, fid: str) -> None:
    """AppError 409 when the OTHER kind of job (review <-> edit) runs for the same movie."""
    other = "edit" if kind == "review" else "review"
    if active_job(other, fid):
        raise AppError(_BUSY_AR[other], 409)


def _review_worker(progress: util.Progress, movie: Path, fid: str, cfg, engine, extra: dict) -> dict:
    from .review import pipeline
    from .review import report as rpt
    progress.set(stage="probe", fraction=0.0, message_ar=tr("srv.review_starting"))
    progress.log(f"review of {movie}" + (f" ({', '.join(extra)})" if extra else ""))
    try:
        rep = pipeline.run_review(str(movie), progress, cfg=cfg, engine=engine, **extra)
    except util.Cancelled:
        raise
    except Exception as exc:  # noqa: BLE001 - the pipeline knows the best Arabic message
        msg = getattr(exc, "message_ar", None)
        if not msg:
            try:
                msg = pipeline.error_message_ar(exc)
            except Exception:  # noqa: BLE001
                msg = None
        if msg:
            raise AppError(msg, 500, f"{type(exc).__name__}: {exc}") from exc
        raise
    progress.check_cancel()
    if not isinstance(rep, dict):
        rep = rpt.load_report(config.job_dir(movie)) or {}
    items = rep.get("items") or []
    return {"job": fid, "summary_ar": rep.get("summary_ar", ""), "items": len(items),
            "stats": rpt.group_stats(rep) if items else {}, "costs": rep.get("costs") or {}}


# ----------------------------------------------------------------------------- edit job

def _as_bool(v, default=False) -> bool:
    if v is None:
        return default
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on")
    return bool(v)


def _as_float(v, default=0.0, lo=0.0, hi=30.0) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, f)) if math.isfinite(f) else default


def normalize_edit_options(options: dict) -> dict:
    """Validate the body of ``/api/edit/start`` and resolve the items to remove.

    Accepted keys: ``path``; ``item_ids`` (ticked report items = option 5; the quick buttons of
    options 1/2 tick their groups); ``groups`` (optional: "inappropriate", "language", "violence");
    ``translate`` {enabled, source_track, source_path, target_lang, family_safe}; ``family_subs``
    (option 4); ``keep_original_subs``; ``output_dir``; ``pad_before``/``pad_after``.
    Raises AppError (Arabic) for anything unusable.
    """
    from .review import report as rpt
    if not isinstance(options, dict):
        raise AppError(tr("srv.bad_request"))
    movie = movie_path(options.get("path"))
    fid = folder_id(movie)
    jd = config.job_dir(movie)

    ids = options.get("item_ids") or []
    if isinstance(ids, str):
        ids = [ids]
    ids = [str(i) for i in ids if str(i).strip()]
    groups = options.get("groups") or []
    if isinstance(groups, str):
        groups = [groups]
    groups = [g for g in groups if g in rpt.GROUPS]
    items: list[dict] = []
    missing: list[str] = []
    if ids or groups:
        report = rpt.load_report(jd)
        if report is None:
            raise AppError(tr("srv.no_report_for_cut"), 400)
        want_key = str(options.get("report_key") or "").strip()
        if want_key and want_key != report_key(report):
            # the ids were ticked in another version of the report: they may name other scenes now
            raise AppError(tr("srv.report_changed"), 409, "report_key mismatch")
        items = rpt.select_items(report, groups=set(groups) if groups else None, ids=ids if ids else None)
        have = {str(i.get("id")) for i in report.get("items") or []}
        missing = [i for i in ids if i not in have]
        if ids and not items:
            raise AppError(tr("srv.selected_scenes_missing"), 409)

    tro = options.get("translate") or {}
    if not isinstance(tro, dict):
        tro = {"enabled": _as_bool(tro)}
    translate = _as_bool(tro.get("enabled"))
    family_subs = _as_bool(options.get("family_subs"))
    target = resolve_language(tro.get("target_lang") or tro.get("target") or config.get("target_language") or "ar") \
        if translate else None
    source_id = str(tro.get("source_track") or options.get("source_track") or "").strip() or None
    source_path = clean_path(tro.get("source_path") or options.get("source_path") or "") or None
    if source_id in ("external", "ext"):
        source_id = None
    if (translate or family_subs) and source_path and not Path(source_path).is_file():
        raise AppError(tr("srv.sub_file_not_found", path=source_path), 404)

    if not items and not translate and not family_subs:
        raise AppError(tr("srv.nothing_to_do"), 400)
    # what this file allows: refused here, before any translation is paid for
    support = None
    try:
        support = edit_support(probe_movie(movie))
    except Exception:  # noqa: BLE001 - an unreadable file fails later with its own message
        support = None
    if support is not None:
        if items and not support.get("cut"):
            raise AppError(support.get("message_ar") or tr(_AR_UNSUPPORTED), 400, "cuts not supported for this source")
        if not support.get("copy"):
            raise AppError(support.get("message_ar") or tr(_AR_UNSUPPORTED), 400, "copies not supported for this source")
    out_dir = default_output_dir(movie, options.get("output_dir"))
    if not out_dir.is_absolute():
        raise AppError(tr("srv.save_folder_full_path"))
    _check_writable(out_dir)
    if not config.tools().get("ffmpeg"):
        raise AppError(tr("srv.ffmpeg_not_found"), 400)
    return {
        "movie": movie, "folder": fid, "job_dir": jd,
        "items": items, "item_ids": [i["id"] for i in items], "missing_ids": missing, "groups": groups,
        "translate": translate, "target": target, "family_safe": _as_bool(tro.get("family_safe"), True),
        "family_subs": family_subs, "source_id": source_id, "source_path": source_path,
        "keep_original_subs": _as_bool(options.get("keep_original_subs"), True),
        "output_dir": out_dir,
        "pad_before": _as_float(options.get("pad_before")), "pad_after": _as_float(options.get("pad_after")),
    }


def _edit_stages(opts: dict) -> list[tuple[str, str]]:
    keys = ["prepare"]
    if opts["items"]:
        keys.append("plan")
    if opts["translate"] or opts["family_subs"]:
        keys.append("subs")
    if opts["translate"]:
        keys.append("translate")
    if opts["family_subs"]:
        keys.append("family")
    keys.append("cut")
    if opts["items"]:
        keys.append("patch")
    keys.append("finish")
    return [(k, EDIT_STAGE_LABELS[k]) for k in keys]


def start_edit(options: dict, cfg: dict | None = None, engine=None) -> str:
    """Validate the options and start the edit job (see :func:`normalize_edit_options`); returns
    the job id. Only one edit per movie runs at a time."""
    opts = normalize_edit_options(options)
    if active_job("edit", opts["folder"]):
        raise AppError(tr("srv.edit_busy"), 409)
    _refuse_if_busy("edit", opts["folder"])
    if opts["translate"] and engine is None:
        msg = engine_preflight(cfg)
        if msg:
            raise AppError(msg, 400)
    public = {k: (str(v) if isinstance(v, Path) else v) for k, v in opts.items() if k not in ("items",)}
    with _start_lock:                       # the checks and the registration are one step
        if active_job("edit", opts["folder"]):
            raise AppError(tr("srv.edit_busy"), 409)
        _refuse_if_busy("edit", opts["folder"])
        return run_job("edit", _edit_worker, stages=_edit_stages(opts), movie=opts["movie"], folder=opts["folder"],
                       args=(opts, cfg, engine), options=json_safe(public))


def _source_language(src: dict) -> dict:
    from .subs import sidecar
    li = sidecar.lang_info(src.get("language") or "und")
    return {"code2": li["code2"], "code3": li["code3"], "name_ar": li["name_ar"], "name_en": li["name_en"],
            "rtl": li["code2"] in util.RTL_LANGS}


def _pick_source(opts: dict, movie: Path, probe: dict, jd: Path, progress) -> dict:
    """The subtitle source chosen in the UI (embedded track id, sidecar id, or a user file), with
    the embedded tracks extracted when needed. Raises AppError when there is nothing usable."""
    from .subs import tracks
    if opts["source_path"] and (not opts["source_id"] or not str(opts["source_id"]).startswith("s")):
        return add_external_subtitle(movie, opts["source_path"])
    want = opts["source_id"]
    if want is None or str(want).startswith("s"):
        if tracks.list_text_tracks(probe):
            progress.set(message_ar=tr("srv.extracting_subs"))
            tracks.extract_tracks(movie, probe, _subs_dir(jd), progress)
    sources, _done = subtitle_sources(movie, probe, jd)
    usable = [s for s in sources if s.get("path") and Path(s["path"]).is_file()]
    if want:
        for s in usable:
            if s.get("id") == want:
                return s
        raise AppError(tr("srv.chosen_sub_missing"), 409)
    if not usable:
        raise AppError(tr("srv.no_text_subs"), 400)
    return usable[0]


def _family_clean(cues, lang_code: str, engine, progress, jd: Path, warnings: list[str]):
    """subs.family.family_clean with an offline fallback when the engine is not configured."""
    from .ai.engine import NotConfigured
    from .subs import family
    try:
        res = family.family_clean(cues, lang_code, engine, progress, jd)
    except NotConfigured as exc:
        progress.log(f"family_clean: engine not configured ({exc.detail or exc.message_ar}); offline fallback")
        warnings.append(tr("srv.family_offline", reason=exc.message_ar))
        res = family.family_clean(cues, lang_code, None, progress, jd)
    if isinstance(res, tuple) and len(res) == 2:
        return list(res[0]), list(res[1] or [])
    return list(res), []


def _write_new_srt(path: Path, cues, rtl: bool) -> int:
    from .subs import srt
    return srt.write_srt(path, cues, rtl=rtl)


def _count_ar(n: int, noun: str) -> str:
    """Counted noun ("line", "change") in the interface language: Arabic 1 -> 'سطر واحد', 2 -> 'سطران',
    5 -> '5 أسطر', 40 -> '40 سطرًا'; English 1 -> '1 line', 5 -> '5 lines'."""
    return counted(f"srv.n_{noun}", n)


def _track_title(lang: dict, family: bool) -> str:
    if lang.get("code2") == "ar":
        return "العربية الفصحى" if not family else "العربية (مُنقّاة للعائلة)"
    name = lang.get("name_en") or lang.get("name_ar") or "Subtitle"
    return f"{name} (Family)" if family else name


INSIDE_CUT_TOLERANCE = 0.05     # s; a cue reaching 50 ms past a cut edge is still dropped by the retimer


def _removal_ranges(removals) -> list[tuple[float, float]]:
    """(V, R) of the planned removals, unmerged (R None = to the end of the movie)."""
    out = []
    for r in removals or []:
        if not isinstance(r, dict):
            continue
        try:
            a = float(r.get("V"))
            b = math.inf if r.get("R") is None else float(r.get("R"))
        except (TypeError, ValueError):
            continue
        if b > a:
            out.append((a, b))
    return sorted(out)


def _cues_kept_by_cut(cues, removals) -> list:
    """The cues worth translating: every cue except those lying entirely inside one planned removal
    [V, R) (± 50 ms). Those are the only cues the retimer is sure to drop (a cue starting inside a
    removal keeps less than 1 s; one ending inside it keeps less than 0.3 s); every other cue may
    stay in the copy and must not be missing from the translated track."""
    ranges = _removal_ranges(removals)
    if not ranges:
        return list(cues)
    tol = INSIDE_CUT_TOLERANCE
    return [c for c in cues if not any(c[0] >= a - tol and c[1] <= b + tol for a, b in ranges)]


def _untranslated(source_cues, translated) -> list:
    """Source cues with text that have no translated cue (translate_srt keeps the source times)."""
    from collections import Counter
    from .subs import family
    have = Counter((round(float(c[0]), 3), round(float(c[1]), 3)) for c in translated)
    lost = []
    for c in source_cues:
        if not family.prompt_line(c[2])[1]:
            continue                                     # nothing to translate (tags, music marks only)
        k = (round(float(c[0]), 3), round(float(c[1]), 3))
        if have[k] > 0:
            have[k] -= 1
        else:
            lost.append(c)
    return lost


def _untranslated_info(source_cues, result) -> dict | None:
    """The lines a translation left out, for the warning of the result card: the
    translator's own bookkeeping when it returns it (``TranslatedCues``: ``untranslated`` /
    ``omitted`` / ``refused``; lines it dropped on purpose in family-safe mode are not counted), else
    the source cues with text that have no translated cue. None when nothing is missing."""
    omitted = getattr(result, "omitted", None)
    detail = getattr(result, "untranslated", None)
    refused = _count_of(getattr(result, "refused", None))
    missing = _count_of(getattr(result, "missing", None)) if hasattr(result, "missing") else None
    if omitted is not None or detail is not None:
        rows = [d for d in detail or [] if isinstance(d, dict)]
        count = _count_of(omitted) if omitted is not None else len(rows)
        starts = sorted(float(d["start"]) for d in rows if isinstance(d.get("start"), (int, float)))
        if not starts:                                   # numbers only: n is 1-based in the cues given
            starts = sorted(float(source_cues[k - 1][0]) for k in omitted or []
                            if isinstance(k, int) and 0 < k <= len(source_cues))
    else:
        lost = _untranslated(source_cues, result or [])
        count, starts = len(lost), sorted(float(c[0]) for c in lost)
    if not count:
        return None
    first = starts[0] if starts else None
    return {"count": count, "first": round(first, 3) if first is not None else None,
            "first_h": util.hms(first) if first is not None else "", "times": [round(t, 3) for t in starts[:50]],
            "refused": refused, "missing": missing}


def _count_of(value) -> int:
    try:
        return len(value) if value is not None and not isinstance(value, (str, bytes)) else 0
    except TypeError:
        return 0


def _untranslated_warning(info: dict) -> str:
    n = int(info.get("count") or 0)
    refused = int(info.get("refused") or 0)
    missing = info.get("missing")
    if missing is None:                                  # a translator that does not say why
        why = tr("srv.untranslated_refused_n", n=_count_ar(refused, "line")) if refused else \
            tr("srv.untranslated_maybe")
    elif refused and missing:
        why = tr("srv.untranslated_both", refused=_count_ar(refused, "line"), missing=_count_ar(missing, "line"))
    elif refused:
        why = tr("srv.untranslated_refused")
    else:
        why = tr("srv.untranslated_missing")
    first = tr("srv.untranslated_at", n=_count_ar(n, "line"), at=info["first_h"]) if info.get("first_h") \
        else tr("srv.untranslated", n=_count_ar(n, "line"))
    return " ".join((first, why, tr("srv.untranslated_retry")))


def _discard_outputs(out_path: Path, cut_res, progress) -> None:
    """Remove the copy (and its SRT files) this job has just written."""
    files = [Path(out_path)]
    if isinstance(cut_res, dict):
        files += [Path(p) for p in cut_res.get("sidecar_files") or []]
    for f in files:
        try:
            if f.is_file():
                f.unlink()
                progress.log(f"removed {f} (cancelled)")
        except OSError as exc:
            progress.log(f"could not remove {f}: {exc}")


def _item_coverage(cut_res, items, probe) -> tuple[list[dict], list[str]]:
    """Every ticked scene must really be removed: per ticked item, how much of it is still in the
    copy. The cutter measures it on the removals it really cut (``cut_res["coverage"]`` /
    ``["uncovered"]``); with a cutter that does not report it, it is computed here from
    ``cut_res["removals"]``: an item counts as removed when a
    removal overlaps it, nothing of it is kept after the start of the removal, and at most 0.5 s + one
    frame is kept before it (the cut-point rule of that cutter, DESIGN §7.1). Returns (coverage,
    uncovered ids); an item that was not removed is never reported as a verified success."""
    with_id = [i for i in items or [] if isinstance(i, dict) and i.get("id")]
    if not with_id:
        return [], []
    if isinstance(cut_res, dict) and isinstance(cut_res.get("coverage"), list):
        coverage = [c for c in cut_res["coverage"] if isinstance(c, dict)]
        unc = cut_res.get("uncovered")
        if not isinstance(unc, list):
            unc = [c.get("id") for c in coverage if c.get("covered") is False]
        return coverage, [str(u) for u in unc if u]
    ranges = _removal_ranges((cut_res or {}).get("removals") if isinstance(cut_res, dict) else None)
    t0 = float(probe.get("start_time") or 0.0)
    end = t0 + float(probe.get("duration") or 0.0)
    fps = float(((probe.get("video") or {}).get("fps")) or 0.0) or 25.0
    lead = 0.5 + 1.0 / fps + 0.002
    coverage, uncovered = [], []
    for it in with_id:
        try:
            s, e = float(it.get("start")), float(it.get("end"))
        except (TypeError, ValueError):
            continue
        s, e = max(s, t0), min(e, end) if end > t0 else e
        dur = max(0.0, e - s)
        removed, kept_parts, cur = 0.0, [], s
        for a, b in ranges:                         # the parts of [s, e] that are not removed
            if b <= cur or a >= e:
                continue
            if a > cur:
                kept_parts.append((cur, min(a, e)))
            removed += min(b, e) - max(a, cur)
            cur = max(cur, min(b, e))
            if cur >= e:
                break
        if cur < e:
            kept_parts.append((cur, e))
        kept = max(0.0, dur - removed)
        # allowed: one kept part at the item's start, up to `lead` long; nothing after the cut point
        covered = dur <= 0.002 or (removed > 0.0 and all(
            pe - ps <= 0.002 or (ps <= s + 0.002 and pe <= s + lead) for ps, pe in kept_parts))
        coverage.append({"id": str(it["id"]), "start": round(s, 3), "end": round(e, 3), "removed_s": round(removed, 3),
                         "kept_s": round(kept, 3), "covered": covered, "measured": "app"})
        if not covered:
            uncovered.append(str(it["id"]))
    return coverage, uncovered


def _uncovered_warning(items, uncovered: list[str]) -> str:
    by_id = {str(i.get("id")): i for i in items or [] if isinstance(i, dict)}
    names = []
    for uid in uncovered:
        it = by_id.get(uid) or {}
        title = str(it.get("title_ar") or "").strip()
        at = util.hms(float(it.get("start") or 0.0)) if it else ""
        names.append(" ".join([f"{uid}"] + ([tr("srv.uncovered_title", title=title)] if title else [])
                              + ([tr("srv.uncovered_at", at=at)] if at else [])))
    return tr("srv.uncovered_scenes", names=i18n.list_join(names))


def _edit_worker(progress: util.Progress, opts: dict, cfg, engine) -> dict:
    movie: Path = opts["movie"]
    jd: Path = opts["job_dir"]
    items: list[dict] = opts["items"]
    run_id = time.strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:4]
    run_dir = jd / "edit" / f"ui_{run_id}"
    run_dir.mkdir(parents=True, exist_ok=True)
    warnings: list[str] = []
    if opts["missing_ids"]:
        warnings.append(tr("srv.not_in_report", ids=', '.join(opts['missing_ids'])))
    util.write_json(run_dir / "options.json", json_safe({k: v for k, v in opts.items()}))

    progress.set(stage="prepare", fraction=0.01, message_ar=tr("srv.preparing"))
    progress.log(f"edit of {movie}: {len(items)} item(s), translate={opts['translate']}, "
                 f"family_subs={opts['family_subs']}")
    probe = probe_movie(movie)
    progress.check_cancel()

    has_subs_work = opts["translate"] or opts["family_subs"]
    # progress budget
    lo_plan, hi_plan = 0.02, (0.12 if items else 0.02)
    lo_subs = hi_plan
    hi_subs = lo_subs + (0.40 if opts["translate"] else 0.12 if opts["family_subs"] else 0.0)
    lo_cut = hi_subs

    # 1. exact cut points
    removals = None
    if items:
        from .edit import cutplan
        progress.set(stage="plan", fraction=lo_plan, message_ar=tr("srv.finding_cut_points"))
        removals = cutplan.build_removals(str(movie), probe, items, SpanProgress(progress, lo_plan, hi_plan),
                                          pad_before=opts["pad_before"], pad_after=opts["pad_after"])
        util.write_json(run_dir / "removals.json", json_safe(removals))
        progress.log(f"{len(removals or [])} removal(s) planned")
        progress.check_cancel()

    # 2. new subtitles (source timeline): option 3 translation, option 4 family cleaning
    new_subs: list[dict] = []
    changes: list[dict] = []
    sub_actions: list[str] = []
    src = None
    untranslated = None
    if has_subs_work:
        progress.set(stage="subs", fraction=lo_subs, message_ar=tr("srv.preparing_subs"))
        src = _pick_source(opts, movie, probe, jd, SpanProgress(progress, lo_subs, lo_subs + 0.03))
        from .subs import srt
        cues = srt.read_srt(src["path"])
        if not cues:
            raise AppError(tr("srv.chosen_sub_empty"), 400)
        progress.log(f"subtitle source {src.get('id')}: {src.get('label_ar')} ({len(cues)} cues)")
        eng = engine or make_engine(cfg, jd)
        src_lang = _source_language(src)
        span_lo = lo_subs + 0.03
        both = opts["translate"] and opts["family_subs"]
        if opts["translate"]:
            from .subs import translate as trmod
            target = opts["target"]
            tr_hi = span_lo + (hi_subs - span_lo) * (0.75 if opts["family_subs"] else 1.0)
            progress.set(stage="translate", fraction=span_lo,
                         message_ar=tr("srv.translating_to", language=target['name_ar']))
            # only the lines the cut removes are skipped: the removals actually planned (V..R), not the
            # report items (V may lie after an item's start) and never merged across a kept gap
            to_translate = _cues_kept_by_cut(cues, removals)
            if len(to_translate) < len(cues):
                progress.log(f"translate: {len(cues) - len(to_translate)} cue(s) inside the removed parts are "
                             "not translated")
            result = trmod.translate_srt(to_translate, target["prompt"], eng, SpanProgress(progress, span_lo, tr_hi),
                                         jd, family_safe=opts["family_safe"], cut_items=None)
            tcues = list(result or [])
            if not tcues:
                raise AppError(tr("srv.translation_empty"), 500)
            untranslated = _untranslated_info(to_translate, result)
            if untranslated:
                warnings.append(_untranslated_warning(untranslated))
                progress.log(f"translate: {untranslated['count']} line(s) have no translation "
                             f"(first at {untranslated['first_h']})")
            progress.check_cancel()
            if opts["family_subs"]:            # option 4 on the translated track too
                progress.set(stage="family", fraction=tr_hi, message_ar=tr("srv.cleaning_new_subs"))
                tcues, ch = _family_clean(tcues, target["code2"] or target["code3"], eng,
                                          SpanProgress(progress, tr_hi, tr_hi + (hi_subs - tr_hi) / 2), jd, warnings)
                changes += [{**c, "track": "translated"} for c in ch]
                span_lo = tr_hi + (hi_subs - tr_hi) / 2
            path = run_dir / f"translated_{target['code2'] or 'xx'}.srt"
            n = _write_new_srt(path, tcues, target["rtl"])
            new_subs.append({"path": str(path), "language": target["code3"] or "und",
                             "title": _track_title(target, False), "default": True, "cues": n,
                             "lang2": target["code2"] or "und", "kind": "translated"})
            missing = (untranslated or {}).get("count") or 0
            dropped = _count_of(getattr(result, "dropped", None))
            action = tr("srv.action_translate_family" if opts["family_safe"] else "srv.action_translate",
                        source=src.get("label_ar") or tr("srv.the_subtitles"), language=target["name_ar"],
                        lines=_count_ar(n, "line"))
            if missing:
                action += " " + tr("srv.action_untranslated", n=_count_ar(missing, "line"))
            if dropped:
                action += tr("srv.action_dropped", n=_count_ar(dropped, "line"))
            sub_actions.append(action)
        if opts["family_subs"]:                # option 4 on the original (main) track
            progress.set(stage="family", fraction=span_lo, message_ar=tr("srv.cleaning_subs"))
            fcues, ch = _family_clean(cues, src_lang["code2"] or src_lang["code3"], eng,
                                      SpanProgress(progress, span_lo, max(span_lo, hi_subs)), jd, warnings)
            changes += [{**c, "track": "original"} for c in ch]
            path = run_dir / f"family_{src_lang['code2'] or 'und'}.srt"
            n = _write_new_srt(path, fcues, src_lang["rtl"])
            new_subs.append({"path": str(path), "language": src_lang["code3"] or "und",
                             "title": _track_title(src_lang, True), "default": not opts["translate"], "cues": n,
                             "lang2": src_lang["code2"] or "und", "kind": "family"})
            source = src.get("label_ar") or tr("srv.the_subtitles")
            sub_actions.append(tr("srv.action_family", source=source, changes=_count_ar(len(ch), "change")) if ch
                               else tr("srv.action_family_none", source=source))
        if both:
            progress.log("translation and family cleaning: both new tracks are muxed, the translation is default")
        progress.check_cancel()

    # 3. external subtitle files the user keeps (normalised again when a file next to the movie changed)
    external: list[dict] = []
    if opts["keep_original_subs"]:
        try:
            external = [sc for sc in prepared_sidecars(movie, jd, offset=movie_offset(probe))
                        if sc.get("srt") and Path(sc["srt"]).is_file()]
        except Exception as exc:  # noqa: BLE001
            warnings.append(tr("srv.external_subs_not_added"))
            progress.log(f"sidecars: {exc!r}")

    # 4. cut / copy (the cutter and remux_copy write a partial file and remove it on failure)
    out_path = next_output_path(movie, opts["output_dir"], reserve=True)
    title = _output_title(probe, movie)
    progress.set(stage="cut", fraction=lo_cut, message_ar=tr("srv.creating_copy"))
    progress.log(f"output: {out_path}")
    mux_new = [{k: ns[k] for k in ("path", "language", "title", "default")} for ns in new_subs]
    cut_res: dict = {}
    mode = "cut" if items else "copy"
    span = SpanProgress(progress, lo_cut, 0.97, stage_map=CUTTER_STAGE_MAP)
    try:
        if items:
            from .edit import cutter
            cut_res = cutter.make_cut(str(movie), probe, items, str(out_path), span,
                                      removals=removals, new_subs=mux_new or None,
                                      external_subs=external or None, title=title) or {}
        else:
            cut_res = _copy_without_cuts(movie, probe, out_path, span, mux_new, external, title) or {}
            mode = cut_res.get("mode", "copy")
    finally:
        _release_output(out_path)
    if isinstance(cut_res, dict) and cut_res.get("out_path") and Path(cut_res["out_path"]).is_file():
        out_path = Path(cut_res["out_path"])
    if progress.cancelled:
        # cancelled while the copy was being finished: a "cancelled" job never leaves its output behind
        _discard_outputs(out_path, cut_res, progress)
        progress.check_cancel()
    if not out_path.is_file():
        raise AppError(tr("srv.output_not_created"), 500, json.dumps(json_safe(cut_res))[:2000])

    # was every ticked scene really removed? (measured on the removals actually cut)
    coverage, uncovered = _item_coverage(cut_res, items, probe)
    if uncovered:
        progress.log("NOT REMOVED: " + ", ".join(uncovered))

    # 5. standalone SRT copies next to the output (make_cut writes retimed ones itself)
    progress.set(stage="finish", fraction=0.975, message_ar=tr("srv.verifying_copy"))
    sidecar_files = [str(p) for p in (cut_res.get("sidecar_files") or [])] if isinstance(cut_res, dict) else []
    if new_subs and not sidecar_files:
        if not items:
            shift = float(cut_res.get("shift") or 0.0) if isinstance(cut_res, dict) else 0.0
            sidecar_files = _write_sidecar_copies(out_path, new_subs, shift)
        else:
            warnings.append(tr("srv.srt_not_saved"))

    result = _edit_result(movie, probe, out_path, cut_res, items, new_subs, sidecar_files, changes,
                          sub_actions, warnings, mode, src,
                          expected_subs=_expected_subtitle_tracks(probe, new_subs, external, mode),
                          coverage=coverage, uncovered=uncovered)
    result["untranslated"] = json_safe(untranslated)
    util.write_json(run_dir / "result.json", result)
    if uncovered:
        progress.set(fraction=1.0, message_ar=tr("srv.copy_done_partial"))
    else:
        progress.set(fraction=1.0, message_ar=tr("srv.copy_done"))
    return result


def _output_title(probe: dict, movie: Path) -> str:
    """Container title of the new copy: the clean movie title + «نسخة العائلة»."""
    base = ""
    try:
        from .review import pipeline
        base = pipeline.movie_title(probe, movie)
    except Exception:  # noqa: BLE001
        base = ""
    base = base or (probe.get("title") or "").strip() or movie.stem
    return tr("srv.output_title", base=base)


def _cleanup_partial(path: Path, progress) -> None:
    """Remove a partial output file this job created."""
    try:
        if path.is_file():
            path.unlink()
            progress.log(f"removed the incomplete output {path}")
    except OSError as exc:
        progress.log(f"could not remove the incomplete output {path}: {exc}")


def _write_sidecar_copies(out_path: Path, new_subs: list[dict], shift: float = 0.0) -> list[str]:
    """``<out_stem>.<lang2>.srt`` copies of the new subtitles (no cuts: the source timeline is the
    output timeline, moved by the container shift of the copy)."""
    from .subs import srt
    files = []
    for ns in new_subs:
        cues = srt.read_srt(ns["path"])
        if abs(shift) > 0.0005:
            cues = [srt.Cue(max(0.0, c.start + shift), max(0.0, c.end + shift), c.text) for c in cues]
        dst = sidecar_srt_path(out_path, ns.get("lang2") or "und")
        srt.write_srt(dst, cues, rtl=(ns.get("lang2") or "") in util.RTL_LANGS)
        files.append(str(dst))
    return files


def _find_splices(obj, depth: int = 0):
    """The per-splice verification list somewhere inside the cutter's result."""
    if depth > 4:
        return None
    if isinstance(obj, list) and obj and all(isinstance(x, dict) for x in obj) and \
            any(k in obj[0] for k in ("resume_ok", "end_ok", "leaked_frames")):
        return obj
    if isinstance(obj, dict):
        for key in ("splices", "verify", "verification", "checks"):
            if key in obj:
                found = _find_splices(obj[key], depth + 1)
                if found is not None:
                    return found
        for v in obj.values():
            if isinstance(v, (dict, list)):
                found = _find_splices(v, depth + 1)
                if found is not None:
                    return found
    return None


_SPLICE_KIND_AR = Texts({"start": "srv.splice_start", "splice": "srv.splice_cut", "end": "srv.splice_end"})


def _splice_rows(cut_res) -> list[dict]:
    """Per-splice verification rows for the result card (from the cutter's verification)."""
    rows = []
    for n, s in enumerate(_find_splices(cut_res) or [], 1):
        leaked = s.get("leaked_frames")
        leaked_n = len(leaked) if isinstance(leaked, (list, tuple)) else int(leaked or 0) if \
            isinstance(leaked, (int, float)) else 0
        decode = s.get("decode_errors")
        decode_n = len(decode) if isinstance(decode, (list, tuple)) else int(decode or 0) if \
            isinstance(decode, (int, float)) else 0
        ok = s.get("resume_ok") is not False and s.get("end_ok") is not False and not leaked_n and \
            not decode_n and s.get("ok", True) is not False
        t = None
        for k in ("out_time", "time", "t", "S", "at"):
            if isinstance(s.get(k), (int, float)):
                t = float(s[k])
                break
        rows.append({"n": s.get("n", n), "ok": ok, "time": t, "time_h": util.hms(t) if t is not None else "",
                     "kind": s.get("kind") or "", "kind_ar": _SPLICE_KIND_AR.get(s.get("kind") or "", ""),
                     "label": str(s.get("label") or s.get("title") or ""), "resume_ok": s.get("resume_ok"),
                     "end_ok": s.get("end_ok"), "leaked_frames": leaked_n, "decode_errors": decode_n,
                     "hold_s": s.get("hold_s")})
    return rows


def _removal_rows(cut_res) -> list[dict]:
    rows = []
    for r in (cut_res.get("removals") if isinstance(cut_res, dict) else None) or []:
        if isinstance(r, dict):
            rows.append({k: r.get(k) for k in ("n", "label", "item_ids", "V", "R", "start_hms", "end_hms",
                                               "seconds", "v_kind_ar", "r_kind_ar", "out_at", "notes")})
    return rows


def _job_rel(path, jd: Path) -> str | None:
    """``path`` relative to the job folder (for /api/file), or None when it lies elsewhere."""
    if not path:
        return None
    try:
        return Path(path).resolve().relative_to(jd.resolve()).as_posix()
    except (ValueError, OSError):
        return None


def _video_duration(path) -> float | None:
    """Duration of the main video stream (MKV: its DURATION tag; the container duration also
    counts subtitle cues that end after the picture)."""
    ffprobe = config.tools().get("ffprobe")
    if not ffprobe:
        return None
    try:
        rc, out, _err = util.run_text([ffprobe, "-v", "error", "-select_streams", "V:0", "-show_entries",
                                       "stream=duration:stream_tags=DURATION", "-of", "json", str(path)], timeout=120)
        st = ((json.loads(out) if rc == 0 and out.strip() else {}).get("streams") or [{}])[0]
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    d = st.get("duration")
    if d not in (None, "N/A"):
        try:
            return float(d)
        except ValueError:
            pass
    tag = {str(k).upper(): v for k, v in (st.get("tags") or {}).items()}.get("DURATION")
    try:
        return util.parse_time(str(tag).strip()) if tag else None
    except ValueError:
        return None


def _expected_subtitle_tracks(probe: dict, new_subs: list, external: list, mode: str) -> int:
    """Subtitle tracks the new copy should have: new ones + kept external files + embedded tracks
    (the cutter cannot retime DVD/DVB bitmaps and drops them)."""
    embedded = [s for s in probe.get("subtitles") or []
                if mode == "remux" or s.get("codec") not in ("dvd_subtitle", "dvb_subtitle")]
    return len(new_subs) + len(external) + len(embedded)


def _edit_result(movie, probe, out_path: Path, cut_res, items, new_subs, sidecar_files, changes, sub_actions,
                 warnings, mode, src, expected_subs: int | None = None, coverage=None, uncovered=None) -> dict:
    from .review import report as rpt
    try:
        out_probe = probe_movie(out_path, refresh=True)
    except Exception as exc:  # noqa: BLE001 - the file exists; a probe failure is only a warning
        out_probe = {}
        warnings.append(tr("srv.output_check_failed", name=type(exc).__name__))
    new_dur = float(out_probe.get("duration") or 0.0)
    src_dur = float(probe.get("duration") or 0.0)
    splices = _splice_rows(cut_res)
    verification = cut_res.get("verification") if isinstance(cut_res, dict) else None
    uncovered = [str(u) for u in uncovered or []]
    if uncovered:                       # first, whatever the cutter says about it
        warnings.insert(0, _uncovered_warning(items, uncovered))
    if isinstance(cut_res, dict):
        for w in list(cut_res.get("warnings") or []) + list(cut_res.get("warnings_ar") or []):
            if w and str(w) not in warnings:
                warnings.append(str(w))
    checks = []
    if items and coverage is not None:
        n_items = len(coverage) or len(items)
        checks.append({"label": tr("srv.check_scenes_removed"), "ok": not uncovered,
                       "detail": f"{n_items - len(uncovered)} / {n_items}"})
    if out_probe:
        n_a, src_a = len(out_probe.get("audio") or []), len(probe.get("audio") or [])
        checks.append({"label": tr("srv.check_audio"), "ok": n_a == src_a, "detail": f"{n_a} / {src_a}"})
        if expected_subs is not None:
            n_s = len(out_probe.get("subtitles") or [])
            checks.append({"label": tr("srv.check_subs"), "ok": n_s == expected_subs, "detail": f"{n_s} / {expected_subs}"})
    if isinstance(verification, dict) and verification.get("duration_ok") is not None:
        d, e = verification.get("duration"), verification.get("expected_duration")
        checks.append({"label": tr("srv.check_duration"), "ok": bool(verification.get("duration_ok")),
                       "detail": f"{util.hms_ms(d)} / {util.hms_ms(e)}" if isinstance(d, (int, float))
                       and isinstance(e, (int, float)) else ""})
    elif not items and out_probe:
        shift = float(cut_res.get("shift") or 0.0) if isinstance(cut_res, dict) else 0.0
        v_out, v_src = _video_duration(out_path), _video_duration(movie)
        if v_out is not None and v_src is not None:
            exp = v_src + max(0.0, shift)
            checks.append({"label": tr("srv.check_duration"), "ok": abs(v_out - exp) <= 0.5,
                           "detail": f"{util.hms_ms(v_out)} / {util.hms_ms(exp)}"})
    verify_ok = all(s["ok"] for s in splices) and all(c["ok"] for c in checks) and not uncovered
    size = out_path.stat().st_size if out_path.is_file() else 0
    removed = None
    if isinstance(cut_res, dict) and isinstance(cut_res.get("removed_seconds"), (int, float)):
        removed = float(cut_res["removed_seconds"])
    if removed is None:
        removed = max(0.0, src_dur - new_dur) if items else 0.0
        if not items and src_dur:
            new_dur = src_dur
    elif src_dur:
        # the container duration also counts subtitle cues that end after the picture: show the
        # length of the film itself
        new_dur = max(0.0, src_dur - removed)
    jd = config.job_dir(movie)
    sheet = cut_res.get("splice_sheet") if isinstance(cut_res, dict) else None
    vsum = verification.get("summary_ar") if isinstance(verification, dict) else ""
    if vsum and splices:
        warnings = [w for w in warnings if w != vsum]    # shown with the splice list instead
    return json_safe({
        "ok": True, "mode": mode,
        "output": str(out_path), "folder": str(out_path.parent), "name": out_path.name,
        "size": size, "size_h": util.human_size(size),
        "duration": new_dur, "duration_h": util.hms(new_dur),
        "source_duration": src_dur, "source_duration_h": util.hms(src_dur),
        "removed_s": round(removed, 3), "removed_h": rpt.fmt_duration(removed),
        "items": [{"id": i["id"], "start": i["start"], "end": i["end"], "title_ar": i.get("title_ar", ""),
                   "category": i.get("category")} for i in items],
        "coverage": coverage or [],
        "uncovered": uncovered,
        "uncovered_items": [{"id": i["id"], "start": i["start"], "end": i["end"], "start_h": util.hms(i["start"]),
                             "end_h": util.hms(i["end"]), "title_ar": i.get("title_ar", ""),
                             "category": i.get("category")} for i in items if str(i.get("id")) in uncovered],
        "removals": _removal_rows(cut_res),
        "splices": splices, "checks": checks, "verify_ok": verify_ok,
        "verify_summary_ar": vsum or "",
        "verify_exact": bool(verification.get("exact")) if isinstance(verification, dict) else None,
        "splice_sheet": _job_rel(sheet, jd), "job": jd.name,
        "new_subs": [{k: v for k, v in ns.items()} for ns in new_subs],
        "sidecar_files": sidecar_files,
        "subtitle_actions_ar": sub_actions,
        "source": {k: src.get(k) for k in ("id", "label_ar", "language")} if src else None,
        "changes": changes[:600], "changes_total": len(changes),
        "audio_tracks": len(out_probe.get("audio") or []), "subtitle_tracks": len(out_probe.get("subtitles") or []),
        "warnings_ar": warnings,
        "cut": {k: v for k, v in cut_res.items() if k not in ("removals", "verification", "subtitles", "coverage")}
        if isinstance(cut_res, dict) else None,
    })


# ----------------------------------------------------------------------------- copy without cuts

def _copy_without_cuts(movie: Path, probe: dict, out_path: Path, progress, new_subs, external, title) -> dict:
    """Subtitles-only job: a lossless full-length MKV with the new subtitle first and default.
    Uses ``edit.cutter.make_cut`` with no removals, else (when the cutter refuses an empty plan)
    :func:`remux_copy`."""
    from .edit import cutter
    try:
        res = cutter.make_cut(str(movie), probe, [], str(out_path), progress, removals=[],
                              new_subs=new_subs or None, external_subs=external or None, title=title)
        if out_path.is_file():
            res = dict(res or {})
            res.setdefault("mode", "copy")
            return res
        progress.log("make_cut without removals produced no file; using the plain copy")
    except util.Cancelled:
        raise
    except Exception as exc:  # noqa: BLE001 - fall back to the plain copy below
        if out_path.exists():          # the cutter finished the file and failed afterwards: keep it
            raise
        progress.log(f"make_cut without removals failed ({type(exc).__name__}: {exc}); using the plain copy")
    progress.check_cancel()
    return remux_copy(movie, probe, out_path, progress, new_subs=new_subs, external_subs=external, title=title)


def _disposition(flags: list[str]) -> str:
    return "+".join(flags) if flags else "0"


def remux_copy(movie, probe: dict, out_path, progress=None, *, new_subs=None, external_subs=None,
               title: str | None = None) -> dict:
    """Lossless full-length copy of ``movie`` into MKV (stream copy, no cuts).

    Track order: the main video, every audio track, ``new_subs`` (first, the one with
    ``default=True`` gets the default flag and every other subtitle loses it), ``external_subs``
    (normalised sidecars), then the embedded subtitle tracks (text tracks from the extracted,
    source-timeline files, PGS from ``.sup``, DVD/DVB bitmaps mapped directly). Chapters, global
    metadata and attachments (fonts, cover art) are kept. Every input keeps its timestamps
    (``-copyts``); the container's global shift (MP4 edit lists) is measured afterwards and
    returned as ``shift`` so standalone SRT copies can follow it.
    """
    progress = progress or util.NullProgress()
    movie, out_path = Path(movie), Path(out_path)
    if out_path.exists():
        raise AppError(tr("srv.output_exists", path=out_path), 409)
    ff = config.require_ffmpeg()[0]
    jd = config.job_dir(movie)
    try:
        free = shutil.disk_usage(out_path.parent).free
    except OSError:
        free = None
    need = int(probe.get("size") or 0) + 512 * 1024 * 1024
    if free is not None and free < need:
        raise AppError(tr("srv.not_enough_space", folder=out_path.parent, need=util.human_size(need), free=util.human_size(free)), 400)
    from .subs import tracks
    progress.set(fraction=0.0, message_ar=tr("srv.preparing_sub_tracks"))
    extracted = tracks.extract_tracks(movie, probe, _subs_dir(jd), progress)
    files = getattr(extracted, "files", None) or {}
    progress.check_cancel()
    attachments = tracks.extract_attachments(movie, probe, jd / "attachments", progress)
    progress.check_cancel()

    v = probe.get("video") or {}
    cmd = [str(ff), "-hide_banner", "-nostdin", "-y", "-v", "error", "-nostats", "-progress", "pipe:1",
           "-copyts", "-i", str(movie)]
    maps = ["-map", f"0:v:{int(v.get('v_index') or 0)}"]
    for a in probe.get("audio") or []:
        maps += ["-map", f"0:{a['index']}"]
    meta: list[str] = []
    n_in = 1
    s_out = 0
    new_subs = list(new_subs or [])
    new_default = any(ns.get("default") for ns in new_subs)

    def sub_input(path, fmt) -> int:
        nonlocal n_in
        cmd.extend(["-f", fmt, "-i", str(path)])
        n_in += 1
        return n_in - 1

    def sub_meta(language, title_, flags):
        nonlocal s_out
        meta.extend([f"-metadata:s:s:{s_out}", f"language={language or 'und'}",
                     f"-metadata:s:s:{s_out}", f"title={title_ or ''}",
                     f"-disposition:s:{s_out}", _disposition(flags)])
        s_out += 1

    for ns in new_subs:
        i = sub_input(ns["path"], "srt")
        maps += ["-map", f"{i}:0"]
        sub_meta(ns.get("language"), ns.get("title"), ["default"] if ns.get("default") else [])
    for ex in external_subs or []:
        if ex.get("ass") and Path(ex["ass"]).is_file():
            i = sub_input(ex["ass"], "ass")
        else:
            i = sub_input(ex["srt"], "srt")
        maps += ["-map", f"{i}:0"]
        flags = (["forced"] if ex.get("forced") else []) + (["hearing_impaired"] if ex.get("hearing_impaired") else [])
        sub_meta(ex.get("language"), ex.get("title"), flags)
    for s in probe.get("subtitles") or []:
        kinds = files.get(s["index"]) or files.get(str(s["index"]))
        if kinds:
            if kinds.get("ass"):
                i = sub_input(kinds["ass"], "ass")
            elif kinds.get("srt"):
                i = sub_input(kinds["srt"], "srt")
            elif kinds.get("sup"):
                i = sub_input(kinds["sup"], "sup")
            else:
                continue
            maps += ["-map", f"{i}:0"]
        elif s.get("codec") in ("dvd_subtitle", "dvb_subtitle"):
            maps += ["-map", f"0:{s['index']}"]
        else:
            progress.log(f"subtitle stream #{s['index']} ({s.get('codec')}) not copied")
            continue
        flags = []
        if s.get("default") and not new_default:
            flags.append("default")
        if s.get("forced"):
            flags.append("forced")
        if s.get("hearing_impaired"):
            flags.append("hearing_impaired")
        sub_meta(s.get("language"), s.get("title"), flags)

    att_args: list[str] = []
    for t, a in enumerate(attachments):
        att_args += ["-attach", str(a["path"]), f"-metadata:s:t:{t}", f"mimetype={a['mimetype']}",
                     f"-metadata:s:t:{t}", f"filename={a['filename']}"]
    work = jd / "edit" / f"remux_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:4]}"
    work.mkdir(parents=True, exist_ok=True)
    log_path = work / "mux.log"
    stream_opts = maps + ["-c", "copy", "-dn"]

    # preflight: two seconds of output give the container's global timestamp shift (MP4 edit
    # lists); the chapters are then shifted by the same amount so they stay on their scenes
    chapters = list(probe.get("chapters") or [])
    chapter_args = ["-map_chapters", "0"]
    shift_pre = 0.0
    if chapters:
        pre = work / "preflight.mkv"
        rc_pre, _o, err_pre = util.run_text(list(cmd) + stream_opts + ["-t", "2", "-f", "matroska", str(pre)],
                                            timeout=600)
        if rc_pre == 0 and pre.is_file():
            try:
                from .media import nal
                a, b = nal.first_key_pts(str(pre)), nal.first_key_pts(str(movie))
                shift_pre = round(a - b, 3) if a is not None and b is not None else 0.0
            except Exception as exc:  # noqa: BLE001
                progress.log(f"preflight shift detection failed: {exc!r}")
        else:
            progress.log(f"preflight mux failed ({rc_pre}): {err_pre[-300:]}")
        pre.unlink(missing_ok=True)
        if abs(shift_pre) > 0.0005:
            from .subs import retime
            moved = []
            for c in chapters:
                s = c["start"] + shift_pre if c["start"] > 0.001 else 0.0
                e = (c.get("end") if c.get("end") is not None else c["start"]) + shift_pre
                moved.append({"start": round(max(0.0, s), 6), "end": round(max(s, e), 6), "title": c.get("title") or ""})
            meta_file = work / "chapters.ffmeta"
            meta_file.write_text(retime.chapters_ffmetadata(moved), encoding="utf-8")
            cmd += ["-f", "ffmetadata", "-i", str(meta_file)]
            chapter_args = ["-map_chapters", str(n_in)]
            n_in += 1
            progress.log(f"remux: chapters moved by the container shift {shift_pre:+.3f} s")

    cmd += stream_opts
    cmd += ["-map_metadata", "0", *chapter_args]
    cmd += meta
    cmd += ["-disposition:v:0", "default"]
    if title:
        cmd += ["-metadata", f"title={title}"]
    partial = out_path.with_name(out_path.stem + ".partial.mkv")
    cmd += att_args
    cmd += ["-f", "matroska", "-max_muxing_queue_size", "100000", str(partial)]
    if len(subprocess.list2cmdline(cmd)) > 31000:
        raise AppError(tr("srv.too_many_sub_tracks"), 400)
    progress.check_cancel()

    progress.set(fraction=0.05, message_ar=tr("srv.copying_with_subs"))
    progress.log("remux: " + subprocess.list2cmdline(cmd)[:3000])
    try:
        rc = _run_ffmpeg_progress(cmd, float(probe.get("duration") or 0.0), progress, log_path, (0.05, 0.97))
    except BaseException:
        _cleanup_partial(partial, progress)
        raise
    err = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
    if rc != 0 or not partial.is_file() or partial.stat().st_size == 0:
        _cleanup_partial(partial, progress)
        raise util.FFError(f"ffmpeg remux failed ({rc})", err[-3000:])
    if out_path.exists():
        _cleanup_partial(partial, progress)
        raise AppError(tr("srv.output_exists", path=out_path), 409)
    for _ in range(20):
        try:
            os.rename(partial, out_path)
            break
        except PermissionError:
            time.sleep(0.25)
    else:
        raise AppError(tr("srv.rename_failed"), 500, f"rename {partial} -> {out_path}")

    shift = 0.0
    try:
        from .media import nal
        a, b = nal.first_key_pts(str(out_path)), nal.first_key_pts(str(movie))
        if a is not None and b is not None:
            shift = round(a - b, 3)
    except Exception as exc:  # noqa: BLE001
        progress.log(f"shift detection failed: {exc!r}")
    if chapters and abs(shift - shift_pre) > 0.0015:
        progress.log(f"warning: output shift {shift:+.3f} s differs from the preflight {shift_pre:+.3f} s")
    progress.log(f"remux done: {out_path} (timeline shift {shift:+.3f} s)")
    return {"mode": "remux", "out_path": str(out_path), "shift": shift, "removed": 0.0,
            "subtitle_tracks": s_out, "attachments": len(attachments), "chapters": len(chapters),
            "log": str(log_path), "run_dir": str(work)}


def _run_ffmpeg_progress(cmd, duration: float, progress, log_path: Path, span=(0.0, 1.0)) -> int:
    """Run ffmpeg with ``-progress pipe:1``: maps ``out_time`` onto ``span`` of the progress,
    stderr goes to ``log_path``; kills ffmpeg on cancel (raises util.Cancelled)."""
    lo, hi = span
    with open(log_path, "wb") as errf:
        proc = util.popen(cmd, stdout=subprocess.PIPE, stderr=errf)
        lines: queue.Queue = queue.Queue()

        def reader():
            try:
                for raw in proc.stdout:
                    lines.put(raw)
            finally:
                lines.put(None)

        th = threading.Thread(target=reader, daemon=True)
        th.start()
        last = -1
        try:
            while True:
                if progress.cancelled:
                    proc.kill()
                    progress.check_cancel()
                try:
                    raw = lines.get(timeout=0.5)
                except queue.Empty:
                    continue
                if raw is None:
                    break
                line = raw.decode("utf-8", "replace").strip()
                if line.startswith("out_time_us=") and duration > 0:
                    try:
                        t = int(line.split("=", 1)[1]) / 1e6
                    except ValueError:
                        continue
                    frac = max(0.0, min(1.0, t / duration))
                    pct = int(frac * 100)
                    if pct != last:
                        last = pct
                        progress.set(fraction=lo + (hi - lo) * frac,
                                     message_ar=tr("srv.copying_with_subs_pct", pct=pct))
            return proc.wait()
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            th.join(timeout=5)
            try:
                proc.stdout.close()
            except OSError:
                pass


# ----------------------------------------------------------------------------- settings helpers

def mask_key(key: str) -> str:
    """'sk-ant-api03-…' -> 'sk-ant-…abcd' (never the whole key)."""
    k = str(key or "").strip()
    if not k:
        return ""
    if len(k) < 16:
        return "••••"
    return f"{k[:7]}…{k[-4:]}"


_ff_version_cache: dict[str, str] = {}


def ffmpeg_version(ff) -> str:
    """'9.0.1' from ``ffmpeg -version`` (cached per path; '' when it cannot run)."""
    if not ff:
        return ""
    key = str(ff)
    if key not in _ff_version_cache:
        try:
            _rc, out, _err = util.run_text([ff, "-hide_banner", "-version"], timeout=20)
            m = re.search(r"version\s+(\S+)", out)
            _ff_version_cache[key] = m.group(1) if m else ""
        except (OSError, subprocess.TimeoutExpired):
            _ff_version_cache[key] = ""
    return _ff_version_cache[key]


__all__ = [
    "AppError", "error_message_ar", "json_safe", "clean_path", "movie_path", "folder_id", "job_dir_for_id",
    "safe_job_file", "probe_movie", "languages", "resolve_language", "prepared_sidecars", "subtitle_sources",
    "add_external_subtitle", "default_output_dir", "next_output_path", "sidecar_srt_path", "Job", "run_job",
    "get_job", "job_info", "cancel_job", "active_job", "latest_job", "list_jobs", "SpanProgress",
    "engine_preflight", "review_estimate", "translate_estimate", "movie_summary", "movie_overview",
    "report_for", "report_payload", "report_web_html", "report_web_page", "start_review",
    "normalize_edit_options", "start_edit",
    "remux_copy", "mask_key", "ffmpeg_version", "EDIT_STAGE_LABELS", "LANGUAGES",
    "is_network_path", "movie_offset", "edit_support", "report_key",
]
