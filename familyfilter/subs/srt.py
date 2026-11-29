"""SRT subtitles: the Cue model, tolerant parsing, writing, and small text helpers.

Contract (docs/DESIGN.md §6)::

    Cue = (start: float, end: float, text: str)          # NamedTuple, seconds
    read_srt(path) -> list[Cue] ; parse_srt_text(str) -> list[Cue]
    write_srt(path, cues, rtl=False)
    strip_tags(text) ; wrap_lines(text, max_chars=42) ; cps(cue)

Parsing is tolerant: UTF-8 BOM (also in the middle of a file: CD1 + CD2 joined byte-wise), CRLF / CR
line ends, missing blank lines between cues, comma or dot before the milliseconds (any number of
fraction digits), missing hours, optional cue numbers (also behind bidi marks), WebVTT-style cue
identifiers. Files that are not UTF-8 are decoded with the shared encoding detector
:func:`decode_bytes` (also used for external subtitle files by ``subs/sidecar.py``).
"""
from __future__ import annotations

import os
import re
import threading
import time
from pathlib import Path
from typing import Iterable, NamedTuple

from .. import util

__all__ = ["Cue", "parse_srt_text", "read_srt", "write_srt", "format_srt_time", "strip_tags",
           "wrap_lines", "cps", "decode_text", "decode_bytes", "read_text", "atomic_write_bytes",
           "atomic_write_text", "BIDI_MARKS"]


class Cue(NamedTuple):
    """One subtitle cue. Times in seconds; text lines separated by '\\n'."""
    start: float
    end: float
    text: str


# Bidi control characters (they take no room on screen): LRM, RLM, LRE, RLE, PDF, LRO, RLO,
# LRI, RLI, FSI, PDI, and the BOM / zero-width no-break space.
BIDI_MARKS = "\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\ufeff"
_BIDI_TABLE = str.maketrans("", "", BIDI_MARKS)

# ----------------------------------------------------------------------------- decoding

# Legacy Windows code pages of non-Latin scripts -> the most frequent letters of the language(s)
# written with them (the decoding whose letters are mostly these wins).
_LEGACY_LETTERS = {
    "cp1256": "اليمنوهرتبعدكسقفحةأ",      # Arabic (the most common legacy encoding for our users)
    "cp1251": "оеаинтсрвлкмдпуяыьгз",      # Cyrillic
    "cp1255": "יהולאמבנרתשכעדחקפצגז",      # Hebrew
    "cp1253": "αοετινσρκπμυληδγχζθω",      # Greek
    "cp874": "านรอกเมงยวดลทสตคบปหข",       # Thai
}
_TURKISH_BYTES = (0xF0, 0xFD, 0xFE, 0xD0, 0xDD, 0xDE)   # ğ ı ş Ğ İ Ş in cp1254 (ð ý þ Ð Ý Þ in cp1252)
_HIGH_RUN_RE = re.compile(rb"[\x80-\xff]{3,}")


def _legacy_codec(raw: bytes) -> str:
    """Windows code page of subtitle bytes that are not UTF-8 (letter statistics).

    Runs of >= 3 non-ASCII bytes carry at least half of them -> whole words of a non-Latin script:
    the code page among cp1256 / cp1251 / cp1255 / cp1253 / cp874 whose letters are most often the
    frequent letters of its language. Otherwise Latin text: cp1254 when Turkish-only letters are
    common, else cp1252."""
    high = sum(1 for b in raw if b >= 0x80)
    if not high:
        return "cp1252"
    in_runs = sum(len(r) for r in _HIGH_RUN_RE.findall(raw))
    if in_runs >= 0.5 * high:
        best, best_score = "cp1256", -1.0
        for enc, top in _LEGACY_LETTERS.items():
            try:
                text = raw.decode(enc)
            except UnicodeDecodeError:
                continue
            letters = [ch for ch in text if ord(ch) >= 0x80 and ch.isalpha()]
            if not letters:
                continue
            score = sum(1 for ch in letters if ch.lower() in top) / len(letters)
            if score > best_score:
                best, best_score = enc, score
        return best
    turkish = sum(raw.count(b) for b in _TURKISH_BYTES)
    if turkish >= max(3, 0.1 * high):
        return "cp1254"
    return "cp1252"


def _utf8_line(line: bytes) -> str | None:
    """A line that is UTF-8 (strict, or with at most a few broken characters among many valid
    multi-byte ones, e.g. a character cut in half by a truncated download), else None."""
    try:
        return line.decode("utf-8")
    except UnicodeDecodeError:
        pass
    text = line.decode("utf-8", "replace")
    bad = text.count("�") - line.count(b"\xef\xbf\xbd")
    multi = sum(1 for ch in text if ord(ch) >= 0x80) - text.count("�")
    return text if multi >= 3 * max(1, bad) else None


def _decode_mixed_utf8(raw: bytes) -> tuple[str, str]:
    """UTF-8 bytes in which some lines are not UTF-8 (an appended credit line in another code page,
    a truncated last character): the UTF-8 lines stay UTF-8, the other lines are decoded with the
    legacy code page guessed from their bytes only. -> (text, encoding label: "utf-8" or
    "utf-8+<legacy codec>")."""
    lines = raw.split(b"\n")
    decoded = [_utf8_line(line) for line in lines]
    failed = [line for line, t in zip(lines, decoded) if t is None]
    enc = _legacy_codec(b"\n".join(failed)) if failed else ""
    text = "\n".join(t if t is not None else line.decode(enc, "replace") for line, t in zip(lines, decoded))
    if text.endswith("�"):            # a multi-byte character cut off at the end of the file
        text = text.rstrip("�")
    return text, ("utf-8+" + enc) if enc else "utf-8"


def decode_bytes(data: bytes) -> tuple[str, str]:
    """Decode subtitle bytes of unknown encoding -> ``(text, encoding)``.

    Order: BOMs (UTF-8 / UTF-16), BOM-less UTF-16, strict UTF-8, then

    * mostly UTF-8 (at least 20 valid multi-byte characters and at most one broken sequence per 20
      of them): decoded line by line, failing lines with the legacy code page of their own bytes
      (encoding ``"utf-8+cp1252"`` ...) - one foreign byte no longer turns a UTF-8 Arabic file into
      mojibake;
    * otherwise a legacy Windows code page chosen by letter statistics (cp1256 Arabic, cp1251
      Cyrillic, cp1255 Hebrew, cp1253 Greek, cp874 Thai) or cp1252 / cp1254 for Latin text.

    The returned text never starts with a BOM. Never raises."""
    raw = bytes(data or b"")
    if raw.startswith(b"\xef\xbb\xbf"):
        body = raw[3:]
        try:
            return body.decode("utf-8"), "utf-8-sig"
        except UnicodeDecodeError:
            text, enc = _decode_mixed_utf8(body)          # the BOM says UTF-8: keep every UTF-8 line
            return text, enc.replace("utf-8", "utf-8-sig", 1)
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", "replace").lstrip("﻿"), "utf-16"
    head = raw[:65536]
    half = len(head) // 2
    if half >= 2 and b"\x00" in head:       # BOM-less UTF-16 (it is also "valid" UTF-8: check first)
        even_nul, odd_nul = head[0::2].count(0), head[1::2].count(0)
        if odd_nul > 0.2 * half and even_nul < 0.05 * half:
            return raw.decode("utf-16-le", "replace").lstrip("﻿"), "utf-16-le"
        if even_nul > 0.2 * half and odd_nul < 0.05 * half:
            return raw.decode("utf-16-be", "replace").lstrip("﻿"), "utf-16-be"
    try:
        return raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        pass
    mixed = raw.decode("utf-8", "replace")
    bad = mixed.count("�") - raw.count(b"\xef\xbf\xbd")
    multi = sum(1 for ch in mixed if ord(ch) >= 0x80) - mixed.count("�")
    if multi >= 20 and bad * 20 <= multi:
        return _decode_mixed_utf8(raw)
    enc = _legacy_codec(raw)
    return raw.decode(enc, "replace"), enc


def decode_text(data: bytes) -> str:
    """Decode subtitle file bytes (any common encoding) -> text; see :func:`decode_bytes`."""
    return decode_bytes(data)[0]


def read_text(path) -> str:
    """Read a text subtitle file with :func:`decode_text` (never raises on bad bytes)."""
    return decode_text(Path(path).read_bytes())


# ----------------------------------------------------------------------------- atomic writes

def _replace(tmp: Path, dst: Path, tries: int = 25) -> None:
    """os.replace with retries: on Windows a reader that has ``dst`` open makes the replace fail
    with a sharing violation for a moment (another job reading the same subtitle)."""
    for k in range(tries):
        try:
            os.replace(tmp, dst)
            return
        except PermissionError:
            if k == tries - 1:
                raise
            time.sleep(min(0.4, 0.02 * (k + 1)))


def atomic_write_bytes(path, data: bytes) -> Path:
    """Write ``data`` to ``path`` through a temporary file in the same folder (unique name per
    process and thread) and an atomic replace, so a concurrent reader never sees a half-written
    file. Creates the folder. Returns the path."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}_{threading.get_ident()}.tmp")
    try:
        tmp.write_bytes(data)
        _replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return path


def atomic_write_text(path, text: str) -> Path:
    """:func:`atomic_write_bytes` of ``text`` as UTF-8 (line ends written as given)."""
    return atomic_write_bytes(path, str(text).encode("utf-8"))


# ----------------------------------------------------------------------------- parsing

# Every pattern on subtitle text must stay linear (a hostile file is one huge line of digits, "<" or
# "{"): bounded repeats, no run of digits / spaces that may start anywhere inside itself.
_TS = r"(?<!\d)(?:(\d{1,3}):)?(\d{1,2}):(\d{1,2})(?:[,.](\d{1,9}))?"
_TIMING_RE = re.compile(_TS + r"\s*-->\s*" + _TS)
MAX_LINE_CHARS = 2000        # a real subtitle line has < 200 characters: longer lines are cut
MAX_CUE_CHARS = 8000         # ... and a real cue a few lines: further lines of one cue are dropped
_NUM_RE = re.compile(r"[0-9]+")


def _secs(h, m, s, frac) -> float:
    t = int(h or 0) * 3600 + int(m) * 60 + int(s)
    if frac:
        t += int(frac) / (10 ** len(frac))
    return float(t)


def _blank(line: str) -> bool:
    return not line.translate(_BIDI_TABLE).strip()


def _is_number(line: str) -> bool:
    """A cue-number line; bidi marks around the digits do not count (some RTL editors write
    '\\u200f12')."""
    return bool(_NUM_RE.fullmatch(line.translate(_BIDI_TABLE).strip()))


def parse_srt_text(text: str) -> list[Cue]:
    """Parse SRT (or simple WebVTT) text into cues, in file order.

    A cue starts at every line containing ``start --> end``; its text runs to the next timing line.
    Inside that text, blank lines are dropped (sloppy files) and a trailing cue number (the next
    cue's index, when the file numbers its cues) is removed. Cues with empty text are skipped.
    For WebVTT input (first line ``WEBVTT``) only the first paragraph after the timing line is text.
    Byte-order marks are removed everywhere (two files joined byte-wise leave one in the middle).
    """
    if not text:
        return []
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\ufeff", "")
    lines = text.split("\n")
    timing = []
    for n, line in enumerate(lines):
        if "-->" in line:
            m = _TIMING_RE.search(line)
            if m:
                g = m.groups()
                timing.append((n, _secs(*g[0:4]), _secs(*g[4:8])))
    if not timing:
        return []
    vtt = lines[0].strip().startswith("WEBVTT")

    # Does the file number its cues? (majority vote: the line before a timing line is a number)
    votes, prev = 0, -1
    for n, _t0, _t1 in timing:
        k = n - 1
        while k > prev and _blank(lines[k]):
            k -= 1
        if k > prev and _is_number(lines[k]):
            votes += 1
        prev = n
    numbered = votes * 2 > len(timing)

    cues = []
    for j, (n, t0, t1) in enumerate(timing):
        stop = timing[j + 1][0] if j + 1 < len(timing) else len(lines)
        body = lines[n + 1:stop]
        if vtt:
            first = []
            for line in body:
                if _blank(line):
                    if first:
                        break
                    continue
                first.append(line)
            body = first
        elif numbered and j + 1 < len(timing):
            k = len(body) - 1
            while k >= 0 and _blank(body[k]):
                k -= 1
            if k >= 0 and _is_number(body[k]):
                body = body[:k]
        kept = _bounded(line.strip() for line in body if not _blank(line))
        if kept:
            cues.append(Cue(t0, t1, "\n".join(kept)))
    return cues


def _bounded(lines) -> list[str]:
    """The text lines of one cue, each cut to MAX_LINE_CHARS, at most MAX_CUE_CHARS in all: every
    later step (family filter, translation, AI prompts) works per cue and stays fast and small."""
    out, total = [], 0
    for line in lines:
        line = line[:MAX_LINE_CHARS]
        if total + len(line) > MAX_CUE_CHARS:
            break
        out.append(line)
        total += len(line) + 1
    return out


def read_srt(path) -> list[Cue]:
    """Read an SRT file (any common encoding) → list of cues in file order."""
    return parse_srt_text(read_text(path))


# ----------------------------------------------------------------------------- writing

def format_srt_time(t: float) -> str:
    """Seconds → 'HH:MM:SS,mmm' (negative times are clamped to 0)."""
    ms = int(round(max(0.0, float(t)) * 1000))
    return f"{ms // 3600000:02d}:{ms % 3600000 // 60000:02d}:{ms % 60000 // 1000:02d},{ms % 1000:03d}"


def _clean_lines(text: str) -> list[str]:
    text = str(text).replace("\r\n", "\n").replace("\r", "\n")
    return [line.strip() for line in text.split("\n") if not _blank(line)]


def write_srt(path, cues: Iterable, rtl: bool = False) -> int:
    """Write cues (``Cue`` or any ``(start, end, text)``) as UTF-8 SRT, numbered from 1, in the
    given order. Blank lines inside a text are removed (they would end the cue) and cues without
    text are skipped. ``rtl=True`` prefixes every line with U+202B (``util.rle_lines``).
    The file is replaced atomically. Returns the number of cues written."""
    blocks = []
    for cue in cues:
        lines = _clean_lines(cue[2])
        if not lines:
            continue
        body = "\n".join(lines)
        if rtl:
            body = util.rle_lines(body)
        blocks.append(f"{len(blocks) + 1}\n{format_srt_time(cue[0])} --> {format_srt_time(cue[1])}\n{body}\n\n")
    atomic_write_text(path, "".join(blocks))
    return len(blocks)


# ----------------------------------------------------------------------------- text helpers

_HTML_TAG_RE = re.compile(r"</?[A-Za-z][^<>]*>")
_ASS_BLOCK_RE = re.compile(r"\{\\[^{}]*\}")


def strip_tags(text: str) -> str:
    """Plain text of a cue: removes HTML-like tags (``<i>``, ``<font ...>``) and ASS override
    blocks (``{\\an8}``), turns ASS ``\\N`` into a line break and ``\\h`` into a space, trims every
    line and drops empty lines. Bidi marks are kept (they are part of the text)."""
    t = _ASS_BLOCK_RE.sub("", str(text))
    t = _HTML_TAG_RE.sub("", t)
    t = t.replace("\\N", "\n").replace("\\h", " ").replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.strip() for line in t.split("\n")]
    return "\n".join(line for line in lines if line)


def _visible_len(s: str) -> int:
    return len(strip_tags(s).replace("\n", "").translate(_BIDI_TABLE))


_PUNCT_END = tuple(".,!?;:…،؛؟")
_DASH_RE = re.compile(r"^[-‐‑–—]")
_PUNCT_BONUS = 8          # a break after punctuation may cost this many characters of balance


def _wrap_paragraph(s: str, max_chars: int) -> list[str]:
    s = re.sub(r"\s+", " ", s).strip()
    if _visible_len(s) <= max_chars:
        return [s]
    words = s.split(" ")
    best, best_score = None, None
    for k in range(1, len(words)):
        a, b = " ".join(words[:k]), " ".join(words[k:])
        la, lb = _visible_len(a), _visible_len(b)
        if la > max_chars or lb > max_chars:
            continue
        # balanced lines; a break after punctuation is worth a few characters of imbalance;
        # on ties prefer the shorter top line (pyramid shape)
        score = (max(la, lb) - (_PUNCT_BONUS if strip_tags(a).endswith(_PUNCT_END) else 0)
                 + (0.5 if la > lb else 0))
        if best_score is None or score < best_score:
            best, best_score = [a, b], score
    if best:
        return best
    out, cur = [], ""
    for w in words:                       # longer than two lines: greedy fill
        cand = f"{cur} {w}" if cur else w
        if not cur or _visible_len(cand) <= max_chars:
            cur = cand
        else:
            out.append(cur)
            cur = w
    if cur:
        out.append(cur)
    return out


def wrap_lines(text: str, max_chars: int = 42) -> str:
    """Re-wrap a cue text for display: at most ``max_chars`` visible characters per line where
    possible, preferring two balanced lines. Dialogue cues (a later line starts with a dash) keep
    one line per speaker (each wrapped on its own). RTL texts (with U+202B) keep the RLE prefix on
    every output line. Tags do not count towards the length."""
    raw = str(text).replace("\r\n", "\n").replace("\r", "\n")
    rtl = util.RLE in raw
    if rtl:
        raw = raw.replace(util.RLE, "").replace("\u202c", "")
    lines = [line.strip() for line in raw.split("\n") if not _blank(line)]
    if not lines:
        return ""
    if len(lines) > 1 and any(_DASH_RE.match(line) for line in lines[1:]):
        out = []
        for line in lines:
            out += _wrap_paragraph(line, max_chars)
    else:
        out = _wrap_paragraph(" ".join(lines), max_chars)
    res = "\n".join(out)
    return util.rle_lines(res) if rtl else res


def cps(cue) -> float:
    """Reading speed in characters per second: visible characters (no tags, line breaks or bidi
    marks; spaces count) divided by the duration, with a 0.5 s floor (as in the reference QA)."""
    start, end, text = cue[0], cue[1], cue[2]
    n = len(strip_tags(text).replace("\n", "").translate(_BIDI_TABLE))
    return n / max(0.5, float(end) - float(start))
