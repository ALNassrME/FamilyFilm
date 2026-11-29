"""External ("sidecar") subtitle files that sit next to a movie.

Many releases ship their subtitles as separate files instead of embedded tracks
(``Movie.srt``, ``Movie.en.srt``, ``Movie.ara.forced.srt``, ``Subs/2_English.srt`` ...).
This module finds them, converts them to clean UTF-8 SRT inside the job folder (Arabic files
are often Windows-1256, others UTF-16 or Windows-1252), guesses their language and ranks them
together with the embedded text tracks.

Contract: docs/DESIGN.md §11. Standard library only; ffmpeg is
used only to convert WebVTT (ASS/SSA reading copies are made in Python by ``tracks.ass_to_srt``).

Timeline: players show sidecar cues relative to the start of playback; everything else in the
program (keyframes, report items, cut plans, embedded tracks extracted with ``-copyts``) uses the
container time. ``normalize`` / ``prepare_sidecars`` therefore shift every cue by ``offset`` = the
movie's ``probe["start_time"]`` (seconds; e.g. 1.4 s or 600 s for M2TS) when they write the
``ext_NN`` copies, so those copies are on the SOURCE (container) timeline like every other track.
"""
from __future__ import annotations

import hashlib
import os
import re
import unicodedata
from pathlib import Path

from .. import config, util
from ..i18n import tr
from ..util import run
from . import srt as srtmod
from . import tracks

VIDEO_EXTS = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".m2ts", ".mts", ".ts", ".wmv", ".webm",
              ".mpg", ".mpeg", ".vob", ".flv"}
SUB_EXTS = {".srt", ".ass", ".ssa", ".vtt"}
SUB_DIRS = {"subs", "sub", "subtitles", "subtitle", "srt"}
OUTPUT_TAG = "Family"         # = app.OUTPUT_TAG: the program's copies are <stem>.Family[.N].mkv
SIDECARS_JSON = "sidecars.json"
NORM_VERSION = 2              # bump when the ext_NN copies are written differently (old ones are redone)
OFFSET_EPS = 0.0005           # |offset| below this (half a millisecond) is no shift at all
LOOSE_MATCHES = frozenset({"title", "folder"})   # found by evidence, not by the movie's file name

# ----------------------------------------------------------------------------- languages

# ISO 639-2/B code (what Matroska and ffmpeg metadata use) -> (ISO 639-1, English name, Arabic name)
LANGS = {
    "ara": ("ar", "Arabic", "العربية"),
    "eng": ("en", "English", "الإنجليزية"),
    "fre": ("fr", "French", "الفرنسية"),
    "spa": ("es", "Spanish", "الإسبانية"),
    "ger": ("de", "German", "الألمانية"),
    "ita": ("it", "Italian", "الإيطالية"),
    "por": ("pt", "Portuguese", "البرتغالية"),
    "dut": ("nl", "Dutch", "الهولندية"),
    "tur": ("tr", "Turkish", "التركية"),
    "ind": ("id", "Indonesian", "الإندونيسية"),
    "may": ("ms", "Malay", "الملايوية"),
    "per": ("fa", "Persian", "الفارسية"),
    "urd": ("ur", "Urdu", "الأردية"),
    "heb": ("he", "Hebrew", "العبرية"),
    "rus": ("ru", "Russian", "الروسية"),
    "ukr": ("uk", "Ukrainian", "الأوكرانية"),
    "gre": ("el", "Greek", "اليونانية"),
    "pol": ("pl", "Polish", "البولندية"),
    "cze": ("cs", "Czech", "التشيكية"),
    "hun": ("hu", "Hungarian", "المجرية"),
    "rum": ("ro", "Romanian", "الرومانية"),
    "swe": ("sv", "Swedish", "السويدية"),
    "nor": ("no", "Norwegian", "النرويجية"),
    "dan": ("da", "Danish", "الدنماركية"),
    "fin": ("fi", "Finnish", "الفنلندية"),
    "tha": ("th", "Thai", "التايلاندية"),
    "vie": ("vi", "Vietnamese", "الفيتنامية"),
    "chi": ("zh", "Chinese", "الصينية"),
    "jpn": ("ja", "Japanese", "اليابانية"),
    "kor": ("ko", "Korean", "الكورية"),
    "hin": ("hi", "Hindi", "الهندية"),
    "ben": ("bn", "Bengali", "البنغالية"),
    "und": ("", "Unknown", "غير معروفة"),
}

_ALIASES = {
    # ISO 639-2/T and other 3-letter variants
    "fra": "fre", "deu": "ger", "nld": "dut", "zho": "chi", "ces": "cze", "ron": "rum", "fas": "per",
    "msa": "may", "ell": "gre", "iw": "heb", "in": "ind", "jp": "jpn", "cn": "chi", "gr": "gre",
    # English names
    "arabic": "ara", "english": "eng", "french": "fre", "spanish": "spa", "german": "ger",
    "italian": "ita", "portuguese": "por", "brazilian": "por", "dutch": "dut", "turkish": "tur",
    "indonesian": "ind", "malay": "may", "persian": "per", "farsi": "per", "urdu": "urd",
    "hebrew": "heb", "russian": "rus", "ukrainian": "ukr", "greek": "gre", "polish": "pol",
    "czech": "cze", "hungarian": "hun", "romanian": "rum", "swedish": "swe", "norwegian": "nor",
    "danish": "dan", "finnish": "fin", "thai": "tha", "vietnamese": "vie", "chinese": "chi",
    "japanese": "jpn", "korean": "kor", "hindi": "hin", "bengali": "ben",
    # native names
    "عربي": "ara", "العربية": "ara", "عربى": "ara", "عربية": "ara", "انجليزي": "eng", "إنجليزي": "eng",
    "الإنجليزية": "eng", "الانجليزية": "eng", "إنجليزية": "eng", "انجليزية": "eng", "français": "fre", "francais": "fre",
    "español": "spa", "espanol": "spa", "deutsch": "ger", "italiano": "ita", "português": "por",
    "portugues": "por", "nederlands": "dut", "türkçe": "tur", "turkce": "tur", "русский": "rus",
    "فارسی": "per", "עברית": "heb", "中文": "chi", "日本語": "jpn", "한국어": "kor",
}
for _code3, (_code2, _en, _ar) in LANGS.items():
    if _code2:
        _ALIASES.setdefault(_code2, _code3)
    _ALIASES.setdefault(_code3, _code3)
# "hi" in subtitle file names means "hearing impaired" (Plex/Jellyfin convention), not Hindi.
_ALIASES.pop("hi", None)

_SDH_TOKENS = {"sdh", "hi", "cc", "hoh", "hearing", "impaired"}
_FORCED_TOKENS = {"forced", "foreign"}


def norm_lang(code) -> str:
    """Any language code or name ('en', 'eng', 'English', 'ara', 'fra', 'عربي') -> ISO 639-2/B or 'und'."""
    if not code:
        return "und"
    c = str(code).strip().lower().replace("_", "-")
    if c in _ALIASES:
        return _ALIASES[c]
    base = c.split("-")[0]                     # 'en-us', 'pt-br', 'ar-sa'
    return _ALIASES.get(base, "und")


def lang_name(code, lang=None) -> str:
    """Name of a subtitle language in the interface language (Arabic in Arabic, else English)."""
    from .. import i18n
    li = lang_info(code)
    ar = (i18n.normalize(lang) if lang else i18n.language()) == "ar"
    return li["name_ar"] if ar else li["name_en"]


def lang_info(code) -> dict:
    """-> {"code3", "code2", "name_en", "name_ar"} for display and metadata."""
    c3 = norm_lang(code)
    c2, en, ar = LANGS.get(c3, LANGS["und"])
    return {"code3": c3, "code2": c2, "name_en": en, "name_ar": ar}


def is_english(code) -> bool:
    return norm_lang(code) == "eng"


# ----------------------------------------------------------------------------- decoding

def decode_bytes(raw: bytes) -> tuple[str, str]:
    """Decode subtitle bytes of unknown encoding -> (text, encoding).

    The one detector of the program (``srt.decode_bytes``; ``srt.read_srt`` uses it too): BOMs,
    BOM-less UTF-16, strict UTF-8, mostly-UTF-8 files with a few foreign lines (decoded line by
    line), then legacy Windows code pages chosen by letter statistics (cp1256 Arabic, cp1251
    Cyrillic, cp1255 Hebrew, cp1253 Greek, cp874 Thai) or cp1252 / cp1254 for Latin text.
    """
    return srtmod.decode_bytes(raw)


# ----------------------------------------------------------------------------- content analysis

# linear patterns only (see srt._TS): a hostile file may hold one huge line of digits, "<" or "{"
_ARROW = re.compile(r"(?<!\d)(\d{1,3}:\d{1,2}:\d{1,2}[,.]\d{1,3})\s*-->\s*(\d{1,3}:\d{1,2}:\d{1,2}[,.]\d{1,3})")
_TAG = re.compile(r"<[^<>]+>|\{[^{}]*\}")
MAX_FILE_BYTES = 30 * 1024 * 1024     # = app.add_subtitle: a larger "subtitle" file is not read
_SOUND_CUE = re.compile(r"^\s*[\[(][^\])]{2,}[\])]\s*$|^\s*[\[(][A-Z][^\])]*[\])]|♪|^[A-Z][A-Z .'\-]{1,24}:\s")

_STOPWORDS = {
    "eng": "the you and to of is it that in what me my we he this for be have not are was your on with do just know",
    "fre": "le la les et vous est je de un une que pas il elle ce nous pour qui dans des mais sur tu",
    "spa": "el la los las y que de no es en un una por con lo se te mi para pero está esto",
    "ger": "der die das und ich du nicht ist es sie ein eine zu wir mit den was auf ja",
    "ita": "il di che non è un una per sono mi ti lo ho con si cosa questo",
    "por": "o os as que de não é um uma para com eu você se no na do da",
    "dut": "de het een en ik je niet is dat van wat zijn we hij",
    "tur": "bir ve bu ne de da ben sen için mi değil çok var",
    "ind": "yang dan tidak itu aku kau ini di apa saya kamu",
    "pol": "nie się to jest że na co jak mnie tak ale",
}
_STOPSETS = {k: set(v.split()) for k, v in _STOPWORDS.items()}


def srt_cue_texts(text: str) -> list[str]:
    """Rough cue texts of an SRT document (only for statistics; real parsing is subs/srt.py)."""
    out, cur = [], None
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if "-->" in line and _ARROW.search(line):
            if cur is not None:
                out.append("\n".join(cur).strip())
            cur = []
        elif cur is not None:
            if line.strip().isdigit() and not cur:
                continue
            cur.append(line)
    if cur is not None:
        out.append("\n".join(cur).strip())
    return [_drop_last_number(t) for t in out]


def _drop_last_number(t: str) -> str:
    r"""``re.sub(r"\n\s*\d+\s*$", "", t)`` (the next cue's number at the end), in linear time."""
    j = len(t)
    while j and t[j - 1].isspace():
        j -= 1
    k = j
    while k and t[k - 1].isdecimal():
        k -= 1
    if k == j:
        return t
    w = k
    while w and t[w - 1].isspace():
        w -= 1
    nl = t.find("\n", w, k)
    return t if nl < 0 else t[:nl]


def guess_language(text: str) -> str:
    """Guess the ISO 639-2/B language of subtitle text from its script and stop words ('und' if unsure)."""
    body = _TAG.sub("", _ARROW.sub("", text))
    counts = {"arab": 0, "hebr": 0, "cyr": 0, "greek": 0, "thai": 0, "cjk": 0, "kana": 0, "hangul": 0,
              "deva": 0, "latin": 0}
    persian = urdu = arabic_only = 0
    for ch in body:
        o = ord(ch)
        if 0x0600 <= o <= 0x06FF or 0x0750 <= o <= 0x077F or 0xFB50 <= o <= 0xFDFF or 0xFE70 <= o <= 0xFEFF:
            if ch.isalpha():
                counts["arab"] += 1
                if ch in "پچژگکی":
                    persian += 1
                elif ch in "ٹڈڑںےھ":
                    urdu += 1
                elif ch in "يكةى":
                    arabic_only += 1
        elif 0x0590 <= o <= 0x05FF:
            counts["hebr"] += 1
        elif 0x0400 <= o <= 0x04FF:
            counts["cyr"] += 1
        elif 0x0370 <= o <= 0x03FF:
            counts["greek"] += 1
        elif 0x0E00 <= o <= 0x0E7F:
            counts["thai"] += 1
        elif 0x3040 <= o <= 0x30FF:
            counts["kana"] += 1
        elif 0x4E00 <= o <= 0x9FFF:
            counts["cjk"] += 1
        elif 0xAC00 <= o <= 0xD7AF:
            counts["hangul"] += 1
        elif 0x0900 <= o <= 0x097F:
            counts["deva"] += 1
        elif ch.isalpha() and o < 0x0250:
            counts["latin"] += 1
    total = sum(counts.values())
    if total < 20:
        return "und"
    script = max(counts, key=counts.get)
    if counts[script] < 0.5 * total:
        return "und"
    if script == "arab":
        if urdu > max(10, arabic_only):
            return "urd"
        if persian > max(10, arabic_only):
            return "per"
        return "ara"
    if script == "kana" or (script == "cjk" and counts["kana"] > 0.05 * total):
        return "jpn"
    simple = {"hebr": "heb", "cyr": "rus", "greek": "gre", "thai": "tha", "cjk": "chi", "hangul": "kor",
              "deva": "hin"}
    if script in simple:
        return simple[script]
    words = re.findall(r"[^\W\d_]+", body.lower())
    if not words:
        return "und"
    scores = {lang: sum(1 for w in words if w in stops) for lang, stops in _STOPSETS.items()}
    best = max(scores, key=scores.get)
    ranked = sorted(scores.values(), reverse=True)
    if ranked[0] < 0.08 * len(words) or (len(ranked) > 1 and ranked[0] < 1.3 * ranked[1]):
        return "und"
    return best


def looks_sdh(cue_texts: list[str]) -> bool:
    """True when >= 5 % of the cues carry sound descriptions ([DOOR SLAMS], ♪, 'MAN:' labels)."""
    if not cue_texts:
        return False
    hits = sum(1 for t in cue_texts if any(_SOUND_CUE.search(line) for line in _TAG.sub("", t).split("\n")))
    return hits >= max(3, 0.05 * len(cue_texts))


# ----------------------------------------------------------------------------- discovery

_SCRIPTS = {"ara": "arab", "per": "arab", "urd": "arab", "heb": "hebr", "rus": "cyrl", "ukr": "cyrl",
            "gre": "grek", "tha": "thai", "chi": "hani", "jpn": "jpan", "kor": "hang", "hin": "deva",
            "ben": "beng"}


def _script(code3: str) -> str:
    return _SCRIPTS.get(code3, "latn")


def script_of(code) -> str:
    """Writing system of a language code or name: 'arab', 'hebr', 'cyrl', 'grek', 'thai', 'hani',
    'jpan', 'hang', 'deva', 'beng' or 'latn' (also for unknown languages)."""
    return _script(norm_lang(code))


def _rest_after_stem(name: str, stem: str) -> str | None:
    """'Movie.en.forced' vs 'Movie' -> 'en.forced'; 'Movie' -> ''; unrelated -> None (case-insensitive)."""
    n, s = name.lower(), stem.lower()
    if n == s:
        return ""
    if n.startswith(s) and n[len(s)] in "._- [(":
        return name[len(s):].lstrip("._- ")
    return None


_PIECE_SPLIT = re.compile(r"[.\s_\[\](){}]+")
_REGION_TOKEN = re.compile(r"[a-z]{2,3}-(?:[a-z]{2}|[a-z]{4}|\d{3})")      # en-us, pt-br, zh-hans, es-419
_TRACK_NO = re.compile(r"\d{1,2}")                                           # '2_English.srt'


def _tokens(text: str) -> list[str]:
    """File-name words, lower case; language-region tags ('en-US', 'pt-BR') stay one word."""
    out = []
    for piece in _PIECE_SPLIT.split(str(text).lower()):
        if not piece:
            continue
        if _REGION_TOKEN.fullmatch(piece) and piece.split("-")[0] in _ALIASES:
            out.append(piece)
        else:
            out += [t for t in piece.split("-") if t]
    return out


def _token_lang(t: str) -> str | None:
    if t in _ALIASES:
        return _ALIASES[t]
    if "-" in t:
        return _ALIASES.get(t.split("-")[0])
    return None


def _is_tag(t: str) -> bool:
    return (t in _SDH_TOKENS or t in _FORCED_TOKENS or t == "default" or bool(_TRACK_NO.fullmatch(t))
            or _token_lang(t) is not None)


def _tag_only(name: str) -> bool:
    """The name is made of tags only: 'English', '2_English', 'ara.forced', 'en' (release 'Subs' folders)."""
    toks = _tokens(name)
    return bool(toks) and all(_is_tag(t) for t in toks)


def _parse_tags(rest: str, whole_name: bool = False) -> dict:
    """Language / SDH / forced / default tags at the END of a file-name part ('en.sdh', 'ara.forced',
    '2_English', 'pt-BR'), read right to left up to the first word that is not a tag - so title
    words ('No.Country...', 'It', 'The.Da.Vinci...', 'El Camino') are never taken for language codes.

    ``whole_name``: ``rest`` is a whole file name that does not start with the movie's name; short
    codes ('en', 'ara', 'chi', 'may') then count only when every word of it is a tag ('en.srt',
    '2_eng.srt'), only full language names ('English', 'Arabic') otherwise."""
    tokens = _tokens(rest)
    all_tags = all(_is_tag(t) for t in tokens)
    lang, sdh, forced, default = None, False, False, False
    for t in reversed(tokens):
        if t in _SDH_TOKENS:
            sdh = True
        elif t in _FORCED_TOKENS:
            forced = True
        elif t == "default":
            default = True
        elif _TRACK_NO.fullmatch(t):
            continue
        else:
            code = _token_lang(t)
            if code is None or (whole_name and not all_tags and (len(t) <= 3 or "-" in t)):
                break
            if lang is None:
                lang = code
    return {"language": lang, "hearing_impaired": sdh, "forced": forced, "default": default}


_YEAR = re.compile(r"(?:19|20)\d\d")
_RELEASE_WORD = re.compile(
    r"\d{3,4}[pi]|[248]k|uhd|hdr\d*|dv|dovi|bluray|bdrip|brrip|bdremux|remux|web|webrip|webdl|hdtv|dvdrip|dvdscr"
    r"|hdrip|hdcam|x26[45]|h26[45]|hevc|avc|xvid|divx|\d{1,2}bit|aac\d*|ac3|eac3|dts|ddp?\d*|atmos|truehd|yify"
    r"|yts|rarbg|amzn|nf|dsnp|hmax|atvp|proper|repack|internal|limited|multi|dual|subbed|dubbed")
_TITLE_STOP = {"the", "a", "an", "of", "and", "or", "in", "on", "at", "to", "for", "with", "by", "from",
               "de", "la", "le", "el", "les", "los", "las", "der", "die", "das", "il", "lo",
               "sub", "subs", "subtitle", "subtitles", "srt", "ترجمة", "مترجم", "extended", "unrated",
               "uncut", "remastered", "theatrical", "directors", "imax", "edition"}


def _title_info(name: str, movie_words: frozenset | None = None) -> tuple[frozenset, str | None]:
    """(title words, year) of a file or folder name: the words before the year or the first release
    tag (1080p, BluRay, x264 ...), without small words, edition words and numbers. For a subtitle
    or folder name (``movie_words`` given) language / SDH / forced tags are not title words either,
    unless the movie's own title has them ('It', 'No Country for Old Men')."""
    s = unicodedata.normalize("NFKD", str(name))
    s = "".join(ch for ch in s if not unicodedata.combining(ch)).lower()
    s = re.sub("['’`]", "", s)
    words, year = [], None
    for t in re.split(r"[\W_]+", s):
        if not t:
            continue
        if _YEAR.fullmatch(t):
            year = t
            break
        if _RELEASE_WORD.fullmatch(t):
            break
        if t.isdigit() or len(t) < 2 or t in _TITLE_STOP:
            continue
        if movie_words is not None and _is_tag(t) and t not in movie_words:
            continue
        words.append(t)
    return frozenset(words), year


def _same_title(a: tuple, b: tuple) -> bool:
    """Two (title words, year): the same non-empty words, and the same year when both have one."""
    return bool(a[0]) and a[0] == b[0] and (a[1] is None or b[1] is None or a[1] == b[1])


def _named_like(folder: tuple, movie: tuple) -> bool:
    """A folder name that names the movie: 'The Movie (2011)' for 'The.Movie.UNRATED.2011.720p...'."""
    fw, mw = folder[0], movie[0]
    return (bool(fw) and bool(mw) and (fw <= mw or mw <= fw)
            and (folder[1] is None or movie[1] is None or folder[1] == movie[1]))


def _own_output(stem: str) -> re.Pattern:
    """The program's own subtitle copies of this movie: <stem>.Family[.N].<lang>[.k] (cutter /
    app.sidecar_srt_path). They are on the CUT timeline and never a sidecar of the source, even when
    the copy's video has been moved or deleted."""
    return re.compile(re.escape(stem) + r"\." + re.escape(OUTPUT_TAG) + r"(?:\.\d+)?\.[a-z]{2,3}(?:\.\d+)?", re.I)


def _ass_texts(text: str) -> list[str]:
    return [re.sub(r"\\[Nn]", "\n", _TAG.sub("", line.split(",", 9)[-1]))
            for line in text.splitlines() if line.startswith("Dialogue:")]


def _describe(path: Path, rest: str, match: str, whole_name: bool = False) -> dict:
    tags = _parse_tags(rest, whole_name)
    info = {"path": str(path), "name": path.name, "format": path.suffix.lower().lstrip("."),
            "exact": match == "exact", "match": match, "loose": match in LOOSE_MATCHES,
            "language": tags["language"] or "und", "language_from": "name" if tags["language"] else "",
            "hearing_impaired": tags["hearing_impaired"], "forced": tags["forced"], "default": tags["default"],
            "encoding": "", "cues": 0, "src_size": None, "src_mtime": None, "src_sha1": None}
    try:
        st = path.stat()
        if st.st_size > MAX_FILE_BYTES:
            info.update(src_size=st.st_size, src_mtime=st.st_mtime)
            return info                            # not a subtitle file (normalize() refuses it too)
        raw = path.read_bytes()
    except OSError:
        return info
    info.update(src_size=len(raw), src_mtime=st.st_mtime, src_sha1=hashlib.sha1(raw).hexdigest())
    text, enc = decode_bytes(raw)
    info["encoding"] = enc
    cues = srt_cue_texts(text) if info["format"] in ("srt", "vtt") else _ass_texts(text)
    info["cues"] = len(cues)
    # the content decides when the name gave no language, or when it is confidently in another
    # script than the name says ('Shang-Chi.srt' in English is not Chinese); same script: the name
    # wins (a French file name on a file with a few English lines stays French)
    guess = guess_language("\n".join(cues) if cues else text)
    if guess != "und" and (info["language"] == "und" or _script(guess) != _script(info["language"])):
        info["language"], info["language_from"] = guess, "content"
    if not info["hearing_impaired"] and looks_sdh(cues):
        info["hearing_impaired"] = True
    return info


def _same(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return str(a).lower() == str(b).lower()


def _list(folder: Path) -> list[Path]:
    try:
        return list(folder.iterdir())
    except OSError:
        return []


def find_sidecars(movie_path) -> list[dict]:
    """External subtitle files belonging to ``movie_path`` (conservative: a subtitle of another movie
    must never be taken for this one's).

    1. **By name** (``match`` "exact" / "name"): the file name starts with the movie's file stem
       followed by a separator ('Movie.srt', 'Movie.en.srt', 'Movie_ara_forced.ass'), next to the
       movie or in a 'Subs'/'Subtitles' sub-folder; any file in 'Subs/<stem>/'. When at least one
       such file exists, ONLY these are returned.
    2. Otherwise, and only when the movie is the only video in its folder, files with evidence that
       they belong to it (``match`` "title" / "folder", ``loose`` True):
       * "title": the file names the same movie ('No.Country.for.Old.Men.2007.srt' for
         'No.Country.for.Old.Men.2007.1080p.BluRay.x264.mkv': same title words, same year);
       * "folder": the folder is the movie's own folder (its name names the movie, e.g.
         'The Movie (2011)') - every subtitle in it and in its 'Subs' folder; or a release 'Subs'
         folder file whose name is only tags ('Subs/2_English.srt').
       Other files (a Downloads folder with 'Another.Movie.1997.720p.srt' next to 'The.Movie.mkv') are
       never returned.
    The program's own copies ('<stem>.Family[.N].<lang>[.k].srt') and subtitles of a longer video
    stem in the same folder are skipped.

    Returns dicts {path, name, format (srt|ass|ssa|vtt), exact, match, loose, language (ISO 639-2/B
    or 'und'), language_from ('name'|'content'|''), hearing_impaired, forced, default, encoding, cues,
    src_size, src_mtime, src_sha1} sorted: exact match first, then by name before by evidence, then
    English, then by name.
    """
    movie = Path(movie_path)
    folder, stem = movie.parent, movie.stem
    entries = _list(folder)
    if not entries:
        return []
    videos = [p for p in entries if p.suffix.lower() in VIDEO_EXTS and p.is_file()]
    single = len(videos) == 1 and _same(videos[0], movie)
    longer = [v.stem for v in videos if not _same(v, movie) and _rest_after_stem(v.stem, stem)]
    own = _own_output(stem)
    movie_title = _title_info(stem)
    own_folder = single and _named_like(_title_info(folder.name, movie_title[0]), movie_title)

    named: list[tuple] = []                # (path, rest, match, whole_name)
    loose: list[tuple] = []
    seen: set[str] = set()

    def consider(p: Path, in_subs: bool = False, stem_dir: bool = False):
        if p.suffix.lower() not in SUB_EXTS or not p.is_file():
            return
        key = os.path.normcase(str(p))
        if key in seen or own.fullmatch(p.stem):
            return
        rest = _rest_after_stem(p.stem, stem)
        if rest is not None:
            if any(_rest_after_stem(p.stem, other) is not None for other in longer):
                return                     # belongs to '<stem>.Something.mkv' in the same folder
            seen.add(key)
            named.append((p, rest, "exact" if rest == "" else "name", False))
        elif stem_dir:
            seen.add(key)
            named.append((p, p.stem, "name", True))
        elif single:
            if _same_title(_title_info(p.stem, movie_title[0]), movie_title):
                level = "title"
            elif own_folder or (in_subs and _tag_only(p.stem)):
                level = "folder"
            else:
                return                     # e.g. another movie's subtitle left in Downloads
            seen.add(key)
            loose.append((p, p.stem, level, True))

    for p in entries:
        consider(p)
    for d in entries:
        if d.name.lower() in SUB_DIRS and d.is_dir():
            for p in _list(d):
                consider(p, in_subs=True)
                if _rest_after_stem(p.name, stem) == "" and p.is_dir():
                    for q in _list(p):
                        consider(q, in_subs=True, stem_dir=True)
    chosen = named or loose
    rank = {"exact": 0, "name": 1, "title": 2, "folder": 3}
    found = [_describe(p, rest, match, whole) for p, rest, match, whole in chosen]
    found.sort(key=lambda s: (not s["exact"], rank.get(s["match"], 4), not is_english(s["language"]),
                              s["name"].lower()))
    return found


# ----------------------------------------------------------------------------- normalisation

def _title(info: dict) -> str:
    li = lang_info(info.get("language"))
    t = li["name_en"] if li["code3"] != "und" else "Subtitle"
    if info.get("hearing_impaired"):
        t += " SDH"
    if info.get("forced"):
        t += " Forced"
    return t


def label_ar(src: dict, name: str | None = None) -> str:
    """One-line label of a subtitle source for the UI, in the interface language (the function and
    field names are historical). ``name``: the language name to show instead of the table's."""
    bits = [name or lang_name(src.get("language"))]
    if src.get("hearing_impaired"):
        bits.append(tr("subs.tag_sdh"))
    if src.get("forced"):
        bits.append(tr("subs.tag_forced"))
    where = tr("subs.where_external", name=src.get('name') or Path(src.get('path', '')).name) \
        if src.get("kind") == "external" else tr("subs.where_embedded", index=src.get('index'))
    n = src.get("cues") or 0
    return " ".join(bits) + f" — {where}" + (" — " + tr("subs.label_lines", n=n) if n else "")


def _offset(offset) -> float:
    """The cue shift in seconds (the movie's container start_time); 0.0 when below half a millisecond."""
    try:
        off = float(offset or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return round(off, 6) if abs(off) >= OFFSET_EPS else 0.0


def _shift_cues(cues, off: float) -> list:
    """Cues moved by ``off`` seconds; cues that would end at or before 0 are dropped, a cue that
    would start before 0 starts at 0."""
    if not off:
        return list(cues)
    return [srtmod.Cue(max(0.0, c[0] + off), c[1] + off, c[2]) for c in cues if c[1] + off > 0]


def normalize(info: dict, out_dir, n: int, offset: float = 0.0, *, start_time=None) -> dict:
    """Write a clean UTF-8 copy of one sidecar into ``out_dir`` on the movie's SOURCE timeline:
    ``ext_NN.srt`` always and ``ext_NN.ass`` (``.ssa``) for ASS/SSA sources (styles kept).

    * every cue / event is shifted by ``offset`` seconds (the movie's ``probe["start_time"]``;
      ``start_time=`` is accepted as an alias) - players show sidecar cues from the start of
      playback, the program works on the container time;
    * SRT is parsed and written again (standard numbering, no stray byte-order marks or blank
      lines); ASS/SSA: the reading copy is ``tracks.ass_to_srt`` (no vector drawings, no duplicate
      layered signs, no style-derived ``<font>`` tags, italics kept); WebVTT is converted with ffmpeg;
    * files are replaced atomically (a job reading the old copy never sees half a file).

    Returns a copy of ``info`` plus {"srt": path, "ass": path|None, "title": str, "kind": "external",
    "id": "xNN", "n": n, "index": None, "label_ar": str, "cues": cues in ext_NN.srt, "offset": float,
    "src_size", "src_mtime", "src_sha1" (the original file as it was read), "norm": NORM_VERSION}.
    Raises OSError / util.FFError on unreadable files.
    """
    if start_time is not None:
        offset = start_time
    off = _offset(offset)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    src = Path(info["path"])
    st = src.stat()
    if st.st_size > MAX_FILE_BYTES:
        raise ValueError(f"subtitle file too large: {st.st_size} bytes (at most {MAX_FILE_BYTES})")
    raw = src.read_bytes()
    text, enc = decode_bytes(raw)
    text = text.replace("\r\n", "\n").replace("\r", "\n").lstrip("﻿")
    res = dict(info)
    res.pop("error", None)
    res.update({"encoding": enc, "kind": "external", "id": f"x{n:02d}", "n": n, "index": None,
                "title": info.get("title") or _title(info), "ass": None, "offset": off,
                "src_size": len(raw), "src_mtime": st.st_mtime, "src_sha1": hashlib.sha1(raw).hexdigest(),
                "norm": NORM_VERSION})
    srt_path = out_dir / f"ext_{n:02d}.srt"
    fmt = (info.get("format") or src.suffix.lstrip(".")).lower()
    if fmt == "srt":
        count = srtmod.write_srt(srt_path, _shift_cues(srtmod.parse_srt_text(text), off))
    elif fmt in ("ass", "ssa"):
        clean = out_dir / f"ext_{n:02d}.{fmt}"
        srtmod.atomic_write_text(clean, text)
        if off:
            events = tracks.read_ass_events(clean)
            tracks.write_ass_with_events(clean, clean, [
                dict(ev, start=max(0.0, ev["start"] + off), end=ev["end"] + off)
                for ev in events if ev["end"] + off > 0])
        res["ass"] = str(clean)
        count = tracks.ass_to_srt(clean, srt_path)
    else:                                      # WebVTT (any other format ffmpeg reads)
        clean = out_dir / f"ext_{n:02d}.{fmt}"
        srtmod.atomic_write_text(clean, text)
        ff = config.tools()["ffmpeg"]
        if not ff:
            raise OSError("ffmpeg not found (needed to convert WebVTT subtitles)")
        conv = out_dir / f"ext_{n:02d}.{os.getpid()}.conv.srt"
        try:
            run([ff, "-hide_banner", "-v", "error", "-y", "-i", clean, "-map", "0:s:0", "-c:s", "srt", conv],
                timeout=120, check=True)
            cues = srtmod.read_srt(conv)
        finally:
            try:
                conv.unlink(missing_ok=True)
            except OSError:
                pass
        count = srtmod.write_srt(srt_path, _shift_cues(cues, off))
    res["srt"] = str(srt_path)
    res["cues"] = count
    res["label_ar"] = label_ar(res)
    return res


def _signature(rec: dict) -> tuple:
    return rec.get("src_size"), rec.get("src_mtime"), rec.get("src_sha1")


def is_current(rec: dict, offset: float = 0.0, *, start_time=None) -> bool:
    """True when the normalised copy described by ``rec`` (a dict returned by :func:`normalize` /
    :func:`prepare_sidecars`) is still valid: its original file (``rec["path"]``) has the same size,
    modification time and SHA-1, it was made with the same ``offset`` and normalisation version, and
    its ``srt`` (and ``ass``) files exist. Use it for subtitle files the user picked by hand."""
    if start_time is not None:
        offset = start_time
    if not isinstance(rec, dict) or rec.get("error") or rec.get("norm") != NORM_VERSION:
        return False
    prev_off = rec.get("offset")
    if not isinstance(prev_off, (int, float)) or abs(float(prev_off) - _offset(offset)) > 1e-6:
        return False
    if not rec.get("srt") or not Path(rec["srt"]).is_file() or (rec.get("ass") and not Path(rec["ass"]).is_file()):
        return False
    try:
        p = Path(rec["path"])
        st = p.stat()
        if st.st_size != rec.get("src_size") or st.st_mtime != rec.get("src_mtime"):
            return False
        return hashlib.sha1(p.read_bytes()).hexdigest() == rec.get("src_sha1")
    except (OSError, KeyError, TypeError):
        return False


_NORMALISED_KEYS = ("srt", "ass", "kind", "id", "n", "index", "encoding", "offset", "norm", "cues",
                    "src_size", "src_mtime", "src_sha1")


def _reuse(prev, info: dict, off: float, out_dir: Path, n: int) -> dict | None:
    """The previous record of the same file, refreshed with the new description, when its copy is
    still valid (same original bytes, offset, version, number and folder); else None."""
    if not isinstance(prev, dict) or prev.get("error") or prev.get("norm") != NORM_VERSION or prev.get("n") != n:
        return None
    if info.get("src_sha1") is None or _signature(prev) != _signature(info):
        return None
    prev_off = prev.get("offset")
    if not isinstance(prev_off, (int, float)) or abs(float(prev_off) - off) > 1e-6:
        return None
    srt_p, ass_p = prev.get("srt"), prev.get("ass")
    if not srt_p or not Path(srt_p).is_file() or (ass_p and not Path(ass_p).is_file()):
        return None
    if _pkey(Path(srt_p).parent) != _pkey(out_dir):
        return None
    rec = dict(info)
    rec.update({k: prev[k] for k in _NORMALISED_KEYS if k in prev})
    rec["title"] = info.get("title") or _title(info)
    rec["label_ar"] = label_ar(rec)
    return rec


def _pkey(path) -> str:
    """Comparable form of a file path (case, slashes and relative paths do not matter)."""
    return os.path.normcase(os.path.abspath(str(path)))


def _record_number(rec) -> int | None:
    if not isinstance(rec, dict):
        return None
    n = rec.get("n")
    if isinstance(n, int) and n >= 0:
        return n
    m = re.fullmatch(r"x(\d+)", str(rec.get("id") or ""))
    return int(m.group(1)) if m else None


def _numbers(found: list[dict], old: dict) -> list[int]:
    """ext_NN numbers: a file keeps the number it had (its id 'xNN' stays valid across calls); new
    files get the lowest free number in 0..49 (50..99 are the files the user picks by hand in the
    app), not one a vanished file used in the previous list (a running job may still read it)."""
    taken: set[int] = set()
    out: list[int | None] = []
    for info in found:
        n = _record_number(old.get(_pkey(info["path"])))
        if n is not None and n not in taken:
            taken.add(n)
            out.append(n)
        else:
            out.append(None)
    current = {_pkey(i["path"]) for i in found}
    reserved = taken | ({_record_number(r) for k, r in old.items() if k not in current} - {None})
    pool = [k for k in list(range(0, 50)) + list(range(100, 1000)) if k not in reserved]
    for k, n in enumerate(out):
        if n is None:
            out[k] = pool.pop(0)
    return out


def prepare_sidecars(movie_path, out_dir, offset: float = 0.0, *, start_time=None) -> list[dict]:
    """find_sidecars + normalize each into ``out_dir`` (e.g. <job>/subs) on the SOURCE timeline
    (cues shifted by ``offset`` = the movie's ``probe["start_time"]``; ``start_time=`` is an alias).
    Also writes ``out_dir/sidecars.json``.

    Cheap to call again: a file whose original bytes (size, mtime, SHA-1), offset and normalisation
    version did not change keeps its ``ext_NN`` copy (nothing is rewritten); a changed file is
    normalised again; records of files that are gone are dropped. A file keeps its id ('xNN') while it
    exists. Files that fail to read or convert are returned with "error" set instead of "srt" (and are
    tried again next time). Concurrent calls for the same ``out_dir`` are serialised."""
    if start_time is not None:
        offset = start_time
    off = _offset(offset)
    out_dir = Path(out_dir)
    with tracks.folder_lock("sidecars", out_dir):
        found = find_sidecars(movie_path)
        old_list = util.read_json(out_dir / SIDECARS_JSON, None)
        old: dict[str, dict] = {}
        if isinstance(old_list, list):
            for rec in old_list:
                if isinstance(rec, dict) and rec.get("path"):
                    old.setdefault(_pkey(rec["path"]), rec)
        result = []
        for info, n in zip(found, _numbers(found, old)):
            prev = old.get(_pkey(info["path"]))
            try:
                rec = _reuse(prev, info, off, out_dir, n) or normalize(info, out_dir, n, off)
            except Exception as exc:  # noqa: BLE001 - report and continue with the other files
                rec = dict(info, kind="external", id=f"x{n:02d}", n=n, index=None, srt=None, ass=None,
                           offset=off, error=f"{type(exc).__name__}: {exc}"[:500])
                rec["label_ar"] = label_ar(rec)
            result.append(rec)
        if result != old_list:
            util.write_json(out_dir / SIDECARS_JSON, result)
        return result


# ----------------------------------------------------------------------------- ranking

def _srt_of(entry):
    """Path of the readable .srt in an extract_tracks() mapping value (Path | str | dict | list)."""
    if entry is None:
        return None
    if isinstance(entry, dict):
        entry = entry.get("srt") or entry.get("path")
    if isinstance(entry, (list, tuple)):
        entry = next((e for e in entry if str(e).lower().endswith(".srt")), None)
    if entry and str(entry).lower().endswith(".srt"):
        return str(entry)
    return None


def text_sources(probe: dict, extracted: dict | None, sidecars: list[dict] | None) -> list[dict]:
    """All readable subtitle sources as uniform dicts:
    {id ('s<index>' or 'xNN'), kind ('embedded'|'external'), index, path (.srt), ass, language,
     title, forced, hearing_impaired, cues, label_ar, loose}; external ones also carry name,
    original_path, match ('exact'|'name'|'title'|'folder'|None) and offset. ``loose`` is True for an
    external file found by evidence rather than by the movie's file name (see find_sidecars)."""
    extracted = extracted or {}
    out = []
    for s in probe.get("subtitles") or []:
        if not s.get("text"):
            continue
        idx = s.get("index")
        path = _srt_of(extracted.get(idx, extracted.get(str(idx))))
        if not path:
            continue
        entry = extracted.get(idx, extracted.get(str(idx)))
        ass = entry.get("ass") if isinstance(entry, dict) else None
        cues = s.get("cues") if isinstance(s.get("cues"), int) else 0
        if not cues:
            try:
                cues = len(srt_cue_texts(Path(path).read_text(encoding="utf-8", errors="replace")))
            except OSError:
                cues = 0
        src = {"id": f"s{idx}", "kind": "embedded", "index": idx, "path": path, "ass": ass,
               "language": norm_lang(s.get("language")), "title": s.get("title") or "",
               "forced": bool(s.get("forced")), "hearing_impaired": bool(s.get("hearing_impaired")),
               "cues": cues, "loose": False}
        src["label_ar"] = label_ar(src)
        out.append(src)
    for sc in sidecars or []:
        if not sc.get("srt"):
            continue
        src = {"id": sc.get("id"), "kind": "external", "index": None, "path": sc["srt"], "ass": sc.get("ass"),
               "name": sc.get("name"), "original_path": sc.get("path"), "language": norm_lang(sc.get("language")),
               "title": sc.get("title") or _title(sc), "forced": bool(sc.get("forced")),
               "hearing_impaired": bool(sc.get("hearing_impaired")), "cues": sc.get("cues") or 0,
               "match": sc.get("match"), "loose": bool(sc.get("loose")) or sc.get("match") in LOOSE_MATCHES,
               "offset": sc.get("offset")}
        src["label_ar"] = label_ar(src)
        out.append(src)
    return out


def rank_sources(probe: dict, extracted: dict | None, sidecars: list[dict] | None,
                 purpose: str = "review") -> list[dict]:
    """text_sources() sorted best first for a purpose.

    review: English SDH > English > any; not forced; most cues; embedded before external on ties.
    main (the track to translate / clean): English > any; not forced; not SDH; most cues.
    Embedded tracks and external files matched by the movie's name always come before external files
    found only by evidence (``loose``: a title match or the movie's own folder). Within each of those
    two groups, forced tracks and tracks with < 30 % of the group's largest cue count sort last.
    """
    srcs = text_sources(probe, extracted, sidecars)
    if not srcs:
        return []
    most = {}
    for grp in (False, True):
        counts = [s["cues"] for s in srcs if bool(s.get("loose")) == grp]
        most[grp] = (max(counts) if counts else 0) or 1

    def key(s):
        loose = bool(s.get("loose"))
        small = s["forced"] or s["cues"] < 0.3 * most[loose]
        eng = is_english(s["language"])
        if purpose == "review":
            return (loose, small, not eng, not s["hearing_impaired"], -s["cues"], s["kind"] != "embedded")
        return (loose, small, not eng, s["hearing_impaired"], -s["cues"], s["kind"] != "embedded")

    return sorted(srcs, key=key)
