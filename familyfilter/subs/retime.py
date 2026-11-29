"""Retiming of subtitles (SRT, ASS, PGS .sup) and chapters to the edited (cut) timeline.

Contract (docs/DESIGN.md §6)::

    retime_srt(segs, src, dst, text_fixes=None) -> stats ; retime_ass(segs, src, dst) -> stats
    retime_sup(segs, src, dst) -> stats ; retime_chapters(segs, chapters, total) -> list
    locate(segs, t) ; mapped(segs, i, t) ; seg_end_mapped(segs, i)

``segs`` is the cut plan of ``edit/cutter.build_plan`` (same as the reference ``build_plan``): a list
of kept segments in source order, each a dict with

* ``inp``      source time where the segment starts (the resume keyframe R); None = start of file
* ``outp``     early outpoint used by the concat demuxer (not needed here)
* ``vis_end``  first removed frame V after the segment (exclusive end of the kept picture);
               None for a last segment that runs to the end of the movie
* ``in_delta``, ``in_type``  resume keyframe pts-dts and type (not needed here)
* ``S``        start of the segment on the output timeline;  ``D`` its output duration

A source time t inside segment i is shown at ``t - inp_i + S_i`` in the output. The removed ranges
are ``[vis_end_i, inp_{i+1})`` (and ``[0, inp_0)`` when the first segment does not start at 0).

Cue rules (proven on a 3-hour reference movie, DESIGN §6):

* a cue that starts inside a removed range is kept only when its kept tail is at least
  max(1.0 s, 60 % of its duration); it then starts at the next segment start;
* a cue that starts in a kept part is clipped at the end of that part
  (``seg_end_mapped``: the visual end, and 10 ms before the next segment on the output);
* a clipped cue whose removed share (the part cut off by the clipping) exceeds 35 % is dropped
  (its text most likely contains removed speech);
* cues shorter than 0.30 s *after clipping* are dropped (SRT and ASS alike: only cues the cut
  shortened - a cue the cut does not touch keeps its source duration, so a plan without removals
  reproduces every track exactly);
* SRT overlaps are fixed (end 42 ms before the next cue; cues starting < 0.342 s apart are merged).

PGS display sets follow the reference ``process_sup`` exactly (see :func:`retime_sup`).
"""
from __future__ import annotations

import os
import re
import struct
from pathlib import Path
from typing import Callable, Iterable

from .srt import Cue, read_srt, write_srt
from .tracks import read_ass_events, write_ass_with_events

__all__ = ["locate", "mapped", "seg_end_mapped", "map_interval", "retime_cues", "retime_srt",
           "retime_ass", "read_sup", "write_sup", "retime_sup", "retime_chapters",
           "chapters_ffmetadata", "KEEP_TAIL_MIN", "KEEP_TAIL_FRACTION", "CLIP_DROP_SHARE",
           "MIN_CUE", "OVERLAP_GAP", "CHAPTER_MIN_GAP"]

KEEP_TAIL_MIN = 1.0        # s   minimum kept tail of a cue that starts in a removed range
KEEP_TAIL_FRACTION = 0.60  #     ... and minimum kept share of its duration
CLIP_DROP_SHARE = 0.35     #     a clipped cue losing more than this share is dropped
MIN_CUE = 0.30             # s   shortest cue kept
OVERLAP_GAP = 0.042        # s   gap left before the next cue when an overlap is fixed
END_GUARD = 0.010          # s   a clipped cue ends this long before the next segment starts
CHAPTER_MIN_GAP = 5.0      # s   chapters closer than this to the previous one are dropped
PGS_STRADDLE_SLACK = 0.15  # s   a picture still shown this long after its segment ends straddles the cut

PG_PDS, PG_ODS, PG_PCS, PG_WDS, PG_END = 0x14, 0x15, 0x16, 0x17, 0x80
PG_EPOCH_START = 0x80


# ----------------------------------------------------------------------------- segment helpers

def _check(segs) -> None:
    if not segs:
        raise ValueError("empty cut plan (no kept segment)")


def locate(segs: list[dict], t: float) -> int | None:
    """Index of the kept segment containing source time ``t`` (``inp <= t < vis_end``), or None
    when ``t`` lies in a removed range."""
    for i, s in enumerate(segs):
        a = s.get("inp") or 0.0
        b = s["vis_end"] if s.get("vis_end") is not None else 1e12
        if a <= t < b:
            return i
    return None


def mapped(segs: list[dict], i: int, t: float) -> float:
    """Output time of source time ``t`` taken from segment ``i``."""
    s = segs[i]
    return t - (s.get("inp") or 0.0) + s["S"]


def seg_end_mapped(segs: list[dict], i: int) -> float:
    """Latest output time a cue of segment ``i`` may be shown: its visual end, but at least
    10 ms before the next segment starts on the output (1e12 for an open last segment)."""
    s = segs[i]
    if s.get("vis_end") is None:
        return 1e12
    m = mapped(segs, i, s["vis_end"])
    if i + 1 < len(segs):
        m = min(m, segs[i + 1]["S"] - END_GUARD)
    return m


def map_interval(segs: list[dict], t0: float, t1: float):
    """Apply the cue rules to a source interval.

    Returns ``((m0, m1, head_cut, clipped), None)`` with the output interval, or
    ``(None, reason)`` with reason ``"removed"`` (starts in a removed range, tail too short) or
    ``"clipped"`` (more than 35 % cut off at the end). The 0.30 s minimum is left to the caller.
    """
    dur = t1 - t0
    i = locate(segs, t0)
    head_cut = False
    if i is None:
        nxt = next((k for k, s in enumerate(segs) if s.get("inp") is not None and t0 < s["inp"] < t1), None)
        if nxt is None:
            return None, "removed"
        i, a, head_cut = nxt, segs[nxt]["inp"], True
    else:
        a = t0
    m0 = mapped(segs, i, a)
    full = mapped(segs, i, t1)
    if dur <= 0:
        return (m0, full, False, False), None
    cap = seg_end_mapped(segs, i)
    m1 = min(full, cap)
    clipped = full > cap
    if head_cut:
        if m1 - m0 < max(KEEP_TAIL_MIN, KEEP_TAIL_FRACTION * dur):
            return None, "removed"
    elif clipped and (full - m1) / dur > CLIP_DROP_SHARE:
        return None, "clipped"
    return (m0, m1, head_cut, clipped), None


# ----------------------------------------------------------------------------- SRT

def _new_stats() -> dict:
    return {"total": 0, "kept": 0, "dropped": 0, "dropped_removed": 0, "dropped_clipped": 0,
            "dropped_short": 0, "dropped_text": 0, "head_cut": 0, "clipped": 0, "merged": 0,
            "overlaps_fixed": 0}


def _finish_stats(stats: dict, kept: int) -> dict:
    stats["kept"] = kept
    stats["dropped"] = sum(v for k, v in stats.items() if k.startswith("dropped_"))
    return stats


def _make_fixer(text_fixes) -> Callable[[str, Cue], str | None] | None:
    if text_fixes is None:
        return None
    if callable(text_fixes):
        return text_fixes
    rules = [(re.compile(p) if isinstance(p, str) else p, rep) for p, rep in text_fixes]

    def apply(text: str, _cue: Cue) -> str:
        for rx, rep in rules:
            text = rx.sub(rep, text)
        return text
    return apply


def _ms(t: float) -> int:
    return int(round(t * 1000))


def _fix_overlaps(cues: list[Cue], stats: dict) -> list[Cue]:
    """Sorted cues → no overlaps: a cue ending less than 1 ms before the next one starts (compared
    in whole milliseconds, as written to the SRT) ends 42 ms before it; when that would leave it
    shorter than 0.30 s (both start almost together) the two cues are merged."""
    res: list[Cue] = []
    for c in cues:
        if res and _ms(res[-1].end) >= _ms(c.start):
            p = res[-1]
            if c.start - p.start < MIN_CUE + OVERLAP_GAP:
                text = p.text if c.text == p.text else f"{p.text}\n{c.text}"
                res[-1] = Cue(p.start, max(p.end, c.end), text)
                stats["merged"] += 1
                continue
            res[-1] = Cue(p.start, c.start - OVERLAP_GAP, p.text)
            stats["overlaps_fixed"] += 1
        res.append(c)
    return res


def retime_cues(segs: list[dict], cues: Iterable, text_fixes=None) -> tuple[list[Cue], dict]:
    """Retime cues (``Cue`` or ``(start, end, text)`` on the source timeline) → (new cues sorted by
    start, stats). ``text_fixes``: optional callable ``f(text, cue) -> str | None`` (None or blank
    drops the cue) or a sequence of ``(regex, replacement)`` pairs applied with ``re.sub`` in order;
    applied to the source text before retiming (like the reference ``TEXT_FIXES``)."""
    _check(segs)
    stats = _new_stats()
    fix = _make_fixer(text_fixes)
    out: list[Cue] = []
    for cue in cues:
        stats["total"] += 1
        t0, t1, text = float(cue[0]), float(cue[1]), str(cue[2])
        if fix is not None:
            text = fix(text, Cue(t0, t1, text))
            if text is None or not str(text).strip():
                stats["dropped_text"] += 1
                continue
        r, why = map_interval(segs, t0, t1)
        if r is None:
            stats["dropped_" + why] += 1
            continue
        m0, m1, head_cut, clipped = r
        # the 0.30 s minimum applies to cues the cut shortened (DESIGN §6 "after clipping"); a cue
        # without a positive duration is broken and dropped wherever it is
        if m1 - m0 <= 0 or ((head_cut or clipped) and m1 - m0 < MIN_CUE):
            stats["dropped_short"] += 1
            continue
        stats["head_cut"] += int(head_cut)
        stats["clipped"] += int(clipped)
        out.append(Cue(m0, m1, str(text)))
    out.sort(key=lambda c: (c.start, c.end))
    out = _fix_overlaps(out, stats)
    return out, _finish_stats(stats, len(out))


def retime_srt(segs: list[dict], src, dst, text_fixes=None) -> dict:
    """Retime the SRT file ``src`` (source timeline) into ``dst`` (output timeline, UTF-8).
    Returns stats: total, kept, dropped (+ dropped_removed / _clipped / _short / _text),
    head_cut, clipped, merged, overlaps_fixed."""
    out, stats = retime_cues(segs, read_srt(src), text_fixes)
    write_srt(dst, out)
    return stats


# ----------------------------------------------------------------------------- ASS

def retime_ass(segs: list[dict], src, dst) -> dict:
    """Retime an ASS/SSA file: same rules as SRT per event (Dialogue and Comment), header, styles,
    fonts and event order kept; overlapping events are left alone (ASS layers them on purpose)
    and short events are only dropped when the cut shortened them (frame-by-frame typesetting
    survives). Returns stats like :func:`retime_srt`."""
    _check(segs)
    stats = _new_stats()
    kept = []
    for ev in read_ass_events(src):
        stats["total"] += 1
        r, why = map_interval(segs, ev["start"], ev["end"])
        if r is None:
            stats["dropped_" + why] += 1
            continue
        m0, m1, head_cut, clipped = r
        if (head_cut or clipped) and m1 - m0 < MIN_CUE:
            stats["dropped_short"] += 1
            continue
        stats["head_cut"] += int(head_cut)
        stats["clipped"] += int(clipped)
        kept.append(dict(ev, start=m0, end=m1))
    write_ass_with_events(src, dst, kept)
    return _finish_stats(stats, len(kept))


# ----------------------------------------------------------------------------- PGS (.sup)

MAX_SUP_BYTES = 1 << 30          # a PGS track of a whole film is far smaller: refuse a larger file
MAX_SET_SEGMENTS = 256           # a display set has a handful of segments (PCS, WDS, PDS, ODS..., END)


def iter_sup(path):
    """Display sets of a .sup file, read as a stream: lists of segments ``[pts, dts, type, payload]``
    (90 kHz clock), a set ending with its END (0x80) segment. Only the current set is in memory.
    Raises ValueError on a bad magic, a file over MAX_SUP_BYTES or a set of more than
    MAX_SET_SEGMENTS segments (a hostile file of empty segments used to need 12x its size in RAM)."""
    path = Path(path)
    size = path.stat().st_size
    if size > MAX_SUP_BYTES:
        raise ValueError(f"PGS file too large: {size} bytes in {path}")
    cur, pos = [], 0
    with open(path, "rb") as f:
        while True:
            head = f.read(13)
            if len(head) < 13:
                break
            if head[:2] != b"PG":
                raise ValueError(f"bad PGS magic at byte {pos} in {path}")
            pts, dts = struct.unpack(">II", head[2:10])
            typ, n = head[10], struct.unpack(">H", head[11:13])[0]
            cur.append([pts, dts, typ, f.read(n)])
            pos += 13 + n
            if typ == PG_END:
                yield cur
                cur = []
            elif len(cur) > MAX_SET_SEGMENTS:
                raise ValueError(f"PGS display set with more than {MAX_SET_SEGMENTS} segments at byte {pos} in {path}")
    if cur:
        yield cur


def read_sup(path) -> list[list[list]]:
    """All display sets of a .sup file (see :func:`iter_sup`)."""
    return list(iter_sup(path))


def _write_set(f, ds) -> None:
    for pts, dts, typ, payload in ds:
        f.write(b"PG" + struct.pack(">II", pts, dts) + bytes([typ]) + struct.pack(">H", len(payload)) + payload)


def write_sup(path, sets) -> None:
    """Write display sets (as returned by :func:`read_sup`) to a .sup file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as f:
        for ds in sets:
            _write_set(f, ds)


def _ds_info(ds: list) -> tuple[float, int, int]:
    """(time of the set in s — its PCS pts, number of composition objects, composition state)."""
    pcs = next((s for s in ds if s[2] == PG_PCS), None)
    t = (pcs or ds[0])[0] / 90000.0
    payload = pcs[3] if pcs else b""
    nobj = payload[10] if len(payload) > 10 else 0
    state = payload[7] if len(payload) > 7 else 0
    return t, nobj, state


def _retime_ds(ds: list, m: float) -> list:
    """Move a display set so that its first segment is at output time ``m`` (PTS/DTS offsets kept)."""
    base = ds[0][0]
    new_base = int(round(m * 90000))
    res = []
    for pts, dts, typ, payload in ds:
        npts = max(0, new_base + (pts - base))
        ndts = 0 if dts == 0 else max(0, npts - (pts - dts))
        res.append([npts & 0xFFFFFFFF, ndts & 0xFFFFFFFF, typ, payload])
    return res


def retime_sup(segs: list[dict], src, dst) -> dict:
    """Retime a PGS .sup file — the reference ``process_sup``:

    * display sets are grouped by their END segment; the PCS gives the time, the number of
      composition objects (0 = a clear) and the composition state (0x80 = epoch start);
    * a picture set whose segment is cut away while it is still on screen (the next set comes
      more than 0.15 s after the segment's visual end) is dropped — its text may hold cut words —
      and so is its clear (nothing is showing any more);
    * sets inside removed ranges are dropped, except a clear of a picture still showing, which is
      moved to the end of that picture's segment;
    * redundant clears (nothing showing) are dropped;
    * kept sets are shifted to the output time (PTS and DTS, 90 kHz, offsets inside a set kept).

    Epoch handling: an epoch start dropped in a removed range marks later normal (non-epoch)
    picture sets as possibly undecodable (counted in ``normal_after_drop``; a new epoch start
    clears it). Returns stats: total, straddle, kept, retimed_clear, dropped, normal_after_drop.
    """
    _check(segs)
    stats = {"total": 0, "straddle": 0, "kept": 0, "retimed_clear": 0, "dropped": 0, "normal_after_drop": 0}
    state_box = {"showing": False, "last_i": None, "epoch_ok": True}

    def handle(out, ds, info, next_t):
        """One display set, knowing the time of the next one (None for the last set)."""
        t, nobj, state = info
        stats["total"] += 1
        if nobj > 0 and next_t is not None:
            i = locate(segs, t)
            if (i is not None and segs[i].get("vis_end") is not None
                    and next_t > segs[i]["vis_end"] + PGS_STRADDLE_SLACK):
                stats["straddle"] += 1
                return
        st = state_box
        i = locate(segs, t)
        if i is None:
            if nobj == 0 and st["showing"] and st["last_i"] is not None:
                _write_set(out, _retime_ds(ds, seg_end_mapped(segs, st["last_i"])))
                st["showing"] = False
                stats["retimed_clear"] += 1
            else:
                stats["dropped"] += 1
                if state == PG_EPOCH_START:
                    st["epoch_ok"] = False
            return
        if state == PG_EPOCH_START:
            st["epoch_ok"] = True
        elif nobj > 0 and not st["epoch_ok"]:
            stats["normal_after_drop"] += 1
        if nobj == 0 and not st["showing"]:
            stats["dropped"] += 1
            return
        _write_set(out, _retime_ds(ds, mapped(segs, i, t)))
        st["showing"], st["last_i"] = nobj > 0, i
        stats["kept"] += 1

    # streamed with one set of look-ahead (the straddle rule needs the next set's time): memory stays
    # one display set however large the track is; written through a temporary file
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".part")
    try:
        with open(tmp, "wb") as out:
            prev = None
            for ds in iter_sup(src):
                info = _ds_info(ds)
                if prev is not None:
                    handle(out, prev[0], prev[1], info[0])
                prev = (ds, info)
            if prev is not None:
                handle(out, prev[0], prev[1], None)
        os.replace(tmp, dst)
    finally:
        if tmp.exists():
            tmp.unlink()
    return stats


# ----------------------------------------------------------------------------- chapters

_GENERIC_TITLE_RE = re.compile(
    r"^\s*(?:(?:chapter|chap\.?|ch\.?|kapitel|chapitre|cap[ií]tulo|capitolo|hoofdstuk|глава|فصل|الفصل)\s*)?\d+\s*$"
    r"|^\s*\d{1,2}:\d{2}:\d{2}(?:[.,]\d+)?\s*$", re.I)


def retime_chapters(segs: list[dict], chapters: list[dict], total: float | None) -> list[dict]:
    """Map chapters (``{"start", "end", "title"}`` dicts of the probe; ``start_time`` also accepted)
    to the output timeline → ``[{"start", "end", "title"}]``.

    A chapter starting inside a removed range moves to the start of the next kept segment (and is
    dropped when nothing follows); a chapter within 5 s of the previous kept one is dropped; ends
    are the next start (``total`` for the last). Generic titles ("Chapter 8", "08", "00:12:00.000")
    are renumbered "Chapter 01", "Chapter 02" ...; real names are kept."""
    _check(segs)
    items = []
    for c in chapters or []:
        try:
            t = float(c.get("start", c.get("start_time")))
        except (TypeError, ValueError):
            continue
        items.append((t, str(c.get("title") or "").strip()))
    items.sort(key=lambda x: x[0])
    generic = all(not title or _GENERIC_TITLE_RE.match(title) for _t, title in items)
    starts: list[tuple[float, str]] = []
    for t, title in items:
        i = locate(segs, t)
        if i is None:
            nxt = next((s for s in segs if s.get("inp") is not None and s["inp"] > t), None)
            m = nxt["S"] if nxt else None
        else:
            m = mapped(segs, i, t)
        if m is None or (total is not None and m >= total):
            continue
        if starts and m - starts[-1][0] <= CHAPTER_MIN_GAP:
            continue
        starts.append((m, title))
    out = []
    for n, (s, title) in enumerate(starts):
        e = starts[n + 1][0] if n + 1 < len(starts) else total
        if generic or not title:
            title = f"Chapter {n + 1:02d}"
        out.append({"start": round(s, 6), "end": round(e, 6) if e is not None else None, "title": title})
    return out


def _ffmeta_escape(value) -> str:
    return re.sub(r"([=;#\\\n])", r"\\\1", str(value))


def chapters_ffmetadata(chapters: list[dict], title: str | None = None) -> str:
    """FFMETADATA1 text (for ``-map_chapters``) of retimed chapters, times in milliseconds."""
    lines = [";FFMETADATA1"]
    if title:
        lines.append("title=" + _ffmeta_escape(title))
    for c in chapters:
        start = int(round(float(c["start"]) * 1000))
        end = int(round(float(c["end"]) * 1000)) if c.get("end") is not None else start
        lines += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={start}", f"END={max(start, end)}",
                  "title=" + _ffmeta_escape(c.get("title") or "")]
    return "\n".join(lines) + "\n"
