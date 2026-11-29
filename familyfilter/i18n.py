"""Translations: the program speaks 25 languages (English is the default and the fallback).

Catalogs: ``familyfilter/web/static/i18n/<code>.json`` - one flat ``{key: text}`` dict per language,
shared by the page (app.js loads ``/i18n/<code>.json``) and the Python code (:func:`tr`).
English and Arabic are generated from the source fragments ``familyfilter/i18n_src/*.json``
(``{key: {"en": ..., "ar": ...}}``) by ``tools/i18n_build.py``; the other 23 languages are
translations of ``en.json``. A key missing in a language falls back to English, then to the key.

Placeholders: ``{name}`` (str.format style, no format specs), filled from keyword arguments; a
missing argument leaves the placeholder visible instead of raising. Keys: ``<area>.<name>`` - see
docs/I18N.md for the areas and rules.

The current language is the ``ui_language`` setting (``set_language`` overrides it for the whole
process: tests, or the moment the user switches the language before the setting is saved).
"""
from __future__ import annotations

import json
import string
import threading
from pathlib import Path

# code, English name, native name, right-to-left
LANGUAGES: list[tuple[str, str, str, bool]] = [
    ("en", "English", "English", False),
    ("ar", "Arabic", "العربية", True),
    ("zh", "Chinese (Simplified)", "简体中文", False),
    ("es", "Spanish", "Español", False),
    ("hi", "Hindi", "हिन्दी", False),
    ("fr", "French", "Français", False),
    ("pt", "Portuguese", "Português", False),
    ("ru", "Russian", "Русский", False),
    ("bn", "Bengali", "বাংলা", False),
    ("ur", "Urdu", "اردو", True),
    ("id", "Indonesian", "Bahasa Indonesia", False),
    ("de", "German", "Deutsch", False),
    ("ja", "Japanese", "日本語", False),
    ("tr", "Turkish", "Türkçe", False),
    ("ko", "Korean", "한국어", False),
    ("vi", "Vietnamese", "Tiếng Việt", False),
    ("it", "Italian", "Italiano", False),
    ("fa", "Persian", "فارسی", True),
    ("pl", "Polish", "Polski", False),
    ("nl", "Dutch", "Nederlands", False),
    ("th", "Thai", "ไทย", False),
    ("ms", "Malay", "Bahasa Melayu", False),
    ("uk", "Ukrainian", "Українська", False),
    ("sv", "Swedish", "Svenska", False),
    ("fil", "Filipino", "Filipino", False),
]
DEFAULT = "en"
_CODES = [c for c, *_ in LANGUAGES]
_ALIASES = {"tl": "fil", "zh-cn": "zh", "zh-hans": "zh", "zh-sg": "zh", "pt-br": "pt", "pt-pt": "pt", "in": "id",
            "iw": "he", "nb": "no", "eng": "en", "ara": "ar", "chi": "zh", "zho": "zh", "spa": "es", "hin": "hi",
            "fre": "fr", "fra": "fr", "por": "pt", "rus": "ru", "ben": "bn", "urd": "ur", "ind": "id", "ger": "de",
            "deu": "de", "jpn": "ja", "tur": "tr", "kor": "ko", "vie": "vi", "ita": "it", "per": "fa", "fas": "fa",
            "pol": "pl", "dut": "nl", "nld": "nl", "tha": "th", "may": "ms", "msa": "ms", "ukr": "uk", "swe": "sv",
            "tgl": "fil"}

_lock = threading.Lock()
_cache: dict[str, tuple[float, dict]] = {}
_override: str | None = None


def catalog_dir() -> Path:
    """Folder of the runtime catalogs (also served to the page as /i18n/<code>.json)."""
    return Path(__file__).resolve().parent / "web" / "static" / "i18n"


def codes() -> list[str]:
    return list(_CODES)


def normalize(code) -> str:
    """Any language tag ('ar-SA', 'zh-CN', 'pt_BR', 'tl', 'ara') -> one of the 25 codes; else 'en'."""
    c = str(code or "").strip().lower().replace("_", "-")
    if c in _CODES:
        return c
    if c in _ALIASES and _ALIASES[c] in _CODES:
        return _ALIASES[c]
    base = c.split("-")[0]
    if base in _CODES:
        return base
    return _ALIASES.get(base, DEFAULT) if _ALIASES.get(base, DEFAULT) in _CODES else DEFAULT


def is_rtl(code=None) -> bool:
    c = normalize(code) if code else language()
    return next((r for k, _e, _n, r in LANGUAGES if k == c), False)


def english_name(code=None) -> str:
    c = normalize(code) if code else language()
    return next(e for k, e, _n, _r in LANGUAGES if k == c)


def native_name(code=None) -> str:
    c = normalize(code) if code else language()
    return next(n for k, _e, n, _r in LANGUAGES if k == c)


def language_list() -> list[dict]:
    """The 25 languages for the UI: [{code, name (English), native, rtl}]."""
    return [{"code": k, "name": e, "native": n, "rtl": r} for k, e, n, r in LANGUAGES]


def set_language(code) -> str:
    """Override the language for this process (None = follow the ui_language setting again)."""
    global _override
    _override = normalize(code) if code else None
    return language()


_setting_cache: tuple = (None, DEFAULT)      # (settings path + mtime, language)


def language() -> str:
    """The current language: the override, else the ui_language setting, else English.
    The setting is re-read only when settings.json changes (one stat per call)."""
    global _setting_cache
    if _override:
        return _override
    try:
        from . import config
        p = config.config_path()
        try:
            stamp = (str(p), p.stat().st_mtime_ns)
        except OSError:
            stamp = (str(p), None)
        if _setting_cache[0] == stamp:
            return _setting_cache[1]
        code = normalize(config.get("ui_language") or DEFAULT)
        _setting_cache = (stamp, code)
        return code
    except Exception:  # noqa: BLE001 - settings unreadable: still speak English
        return DEFAULT


def catalog(code) -> dict:
    """The flat {key: text} catalog of a language (cached; re-read when the file changes)."""
    c = normalize(code)
    path = catalog_dir() / f"{c}.json"
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return {}
    with _lock:
        hit = _cache.get(c)
        if hit and hit[0] == mtime:
            return hit[1]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    with _lock:
        _cache[c] = (mtime, data)
    return data


class _Keep(dict):
    def __missing__(self, key):
        return "{" + key + "}"


_FMT = string.Formatter()


def fmt(text: str, **kw) -> str:
    """Fill {name} placeholders; unknown names stay as they are, never an exception."""
    if not kw or "{" not in text:
        return text
    try:
        return _FMT.vformat(text, (), _Keep(kw))
    except (ValueError, IndexError, AttributeError):
        return text


def tr(key: str, lang=None, /, **kw) -> str:
    """Text of ``key`` in ``lang`` (default: the current language), placeholders filled from ``kw``.
    Falls back to English, then to the key itself."""
    c = normalize(lang) if lang else language()
    text = catalog(c).get(key)
    if text is None and c != DEFAULT:
        text = catalog(DEFAULT).get(key)
    if text is None:
        text = key
    return fmt(str(text), **kw)


def list_join(items, lang=None) -> str:
    """Join list items with the language's separator ('، ' for Arabic-script languages, ', ' else)."""
    sep = tr("fmt.list_sep", lang)
    if sep == "fmt.list_sep":
        sep = "، " if is_rtl(lang) else ", "
    return sep.join(str(i) for i in items)


__all__ = ["LANGUAGES", "DEFAULT", "catalog_dir", "codes", "normalize", "is_rtl", "english_name", "native_name",
           "language_list", "set_language", "language", "catalog", "fmt", "tr", "list_join"]
