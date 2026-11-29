"""Verification of an edited copy, splice by splice (docs/DESIGN.md §7.3) -- a port of
the prototype verifier (DESIGN.md introduction) plus a decode test and a picture of every splice.

For every splice (output time ``S + shift``):

* **resume_ok**: the first output picture is the planned resume keyframe and the next pictures
  are the source pictures that follow it (same packet-size sequence, 4 packets);
* **end_ok**: the last output pictures before the splice are source pictures from before the
  cut point V (no picture of the removed range);
* **leaked_frames**: output pictures before the splice whose packet comes from the removed range;
* **hold_s**: how long the last picture before the splice stays on screen beyond one frame
  (frames that could not be kept, see ``cutter.resolve`` ``lost``);
* **picture_ok**: the DECODED pictures: the output is decoded from S-2.5 across the splice (the
  decoder state at the splice is built from the pictures before it, as in playback) and the first
  second of pictures after S must be exactly the source pictures after R (decoded fresh from R:
  same checksums, same relative times, picture times never going back).  This catches splices
  whose packets are right but whose decoding is not (H.264 non-IDR resume points: stale or
  corrupted pictures, freezes);
* **decode_errors**: ``ffmpeg -v error -ss S-2.5 -t 5 -i OUT -map 0:v:0 -map 0:a:0 -f null -``
  (lines about "PPS changed" are noise of Dolby Vision streams and ignored).  When the window
  reports something, the source is decoded the same way (the part before the cut from the same
  keyframe, the part after it from R); messages the source prints too -- e.g. H.264 "mmco"
  warnings of a decode that starts at an open-GOP keyframe -- are not caused by the cut and are
  moved to ``decode_notes`` -- but only when the pictures after the splice are proven identical
  (``picture_ok``); otherwise they stay errors;
* **audio_gap_s** / **audio_overlap_s**: the largest hole / overlap between consecutive packets of
  the first audio track around the splice (informational).

The expected duration is computed from the end of the source's VIDEO (``video_end``), like the
measured one: audio or subtitles that outlast the picture do not count.
"""
from __future__ import annotations

import collections
import concurrent.futures
import json
import os
import re
import shutil
from pathlib import Path

from .. import config, util
from .. import i18n
from ..i18n import tr
from ..media import frames
from . import cutter

__all__ = ["verify", "splice_sheet", "video_end", "IGNORED_DECODE_MESSAGES"]

IGNORED_DECODE_MESSAGES = ("PPS changed", "Last message repeated")
# Audio decoders whose first frame after a splice may not decode cleanly: HE-AAC SBR / PS state,
# AC-3/E-AC-3/DTS/TrueHD frame dependencies.  A lossless cut cannot rebuild that state, so at most
# MAX_AUDIO_RESYNC such lines at a splice (one frame, tens of ms) are reported as ``audio_notes``
# (a short click may be heard) instead of failing the splice -- the pictures are still checked.
AUDIO_DECODERS = frozenset({"aac", "aac_latm", "aac_fixed", "ac3", "ac3_fixed", "eac3", "mp2", "mp2float", "mp3",
                            "mp3float", "dca", "truehd", "mlp", "opus", "vorbis", "flac", "alac"})
MAX_AUDIO_RESYNC = 3
_DECODER_TAG = re.compile(r"^\s*\[(\w+) @ [0-9a-fA-Fx]+\]")


def split_audio_resync(errors: list[str]) -> tuple[list[str], list[str]]:
    """(remaining errors, audio resync notes): a few audio-decoder messages at a splice are the
    decoder resynchronising after the cut, not a broken file; many of them stay errors."""
    audio = [k for k, e in enumerate(errors)
             if (m := _DECODER_TAG.match(e)) and m.group(1).lower() in AUDIO_DECODERS]
    if not audio or len(audio) > MAX_AUDIO_RESYNC:
        return list(errors), []
    keep = [e for k, e in enumerate(errors) if k not in audio]
    return keep, [errors[k] for k in audio]
BEFORE_WINDOW = 0.40      # s   output pictures inspected before a splice (reference)
AFTER_WINDOW = 0.25       # s   output pictures inspected after a splice (reference)
SOURCE_WINDOW = 0.60      # s   source pictures before / after V used as size references (reference)
COMPARE = 4               #     packets compared at a resume point / at the end of a part (reference)
DECODE_SPAN = 5.0         # s   decode test window around each splice (DESIGN §7.3)


def _pk(path, a: float, b: float, stream) -> list[tuple[float, int, bool]]:
    """(pts, size, key) of the packets of ``stream`` with pts in [a, b], sorted by pts."""
    pk = cutter.read_packets(path, a - 2.0, b + 0.5, stream)
    return sorted((p["pts"], p["size"], p["key"]) for p in pk
                  if p["pts"] is not None and a - 1e-6 <= p["pts"] <= b + 1e-6)


def _audio_gaps(path, a: float, b: float) -> tuple[float, float]:
    """(largest gap, largest overlap) between consecutive packets of the first audio track."""
    try:
        pk = cutter.read_packets(path, a - 1.0, b + 0.5, "a:0")
    except util.FFError:
        return 0.0, 0.0
    items = sorted((p["pts"], p["pts"] + (p["dur"] or 0.0)) for p in pk
                   if p["pts"] is not None and a <= p["pts"] <= b)
    gap = over = 0.0
    for (s0, e0), (s1, _e1) in zip(items, items[1:]):
        gap = max(gap, s1 - e0)
        over = max(over, e0 - s1)
    return round(gap, 3), round(over, 3)


def _num(value) -> float | None:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if v == v and abs(v) != float("inf") else None


def video_end(path) -> float | None:
    """End of the main video stream (last pts + duration) on the file's own timeline, read from
    its last seconds only.  The scan starts 15 s before the earlier of the container end and the
    video stream's own end (stream duration / Matroska DURATION tag), so a long audio or subtitle
    tail after the picture is handled; it reaches further back when nothing is found there.
    Falls back to the container end when no video packet can be read."""
    try:
        rc, out, _err = util.run_text([config.require_ffmpeg()[1], "-v", "error", "-select_streams", "V:0",
                                       "-show_entries", "format=duration,start_time:stream=duration,start_time:"
                                       "stream_tags=DURATION", "-of", "json", str(path)], timeout=120)
        data = json.loads(out) if rc == 0 and out.strip() else {}
    except (ValueError, util.FFError):
        data = {}
    fmt = data.get("format") or {}
    st = (data.get("streams") or [{}])[0]
    t0 = _num(fmt.get("start_time")) or 0.0
    total = _num(fmt.get("duration"))
    if total is None:
        return None
    ends = [t0 + total]
    sdur = _num(st.get("duration"))
    if sdur is not None:
        ends.append((_num(st.get("start_time")) or t0) + sdur)
    tag = {str(k).upper(): v for k, v in (st.get("tags") or {}).items()}.get("DURATION")
    if tag:
        try:
            ends.append(t0 + util.parse_time(str(tag).strip()))
        except ValueError:
            pass
    hint = min(ends)
    for back in (15.0, 60.0, 300.0):
        try:
            pk = cutter.read_packets(path, max(0.0, hint - back), t0 + total + 60.0, "V:0")
        except util.FFError:
            break
        found = [p["pts"] + (p["dur"] or 0.0) for p in pk if p["pts"] is not None]
        if found:
            return round(max(found), 3)
    return round(t0 + total, 3)


def _decode_window(path, start: float, span: float, has_audio: bool, *, vmap: str = "0:v:0",
                   amap: str = "0:a:0") -> list[str]:
    """Error lines of ``ffmpeg -v error -ss start -t span -i path -map V [-map A] -f null -``."""
    ff = config.require_ffmpeg()[0]
    args = [ff, "-hide_banner", "-nostdin", "-v", "error", "-ss", f"{max(0.0, start):.3f}",
            "-t", f"{max(0.05, span):.3f}", "-i", str(path), "-map", vmap]
    if has_audio:
        args += ["-map", amap]
    args += ["-f", "null", "-"]
    rc, _out, err = util.run_text(args, timeout=900)
    lines = [ln.strip() for ln in err.splitlines() if ln.strip()]
    lines = [ln for ln in lines if not any(x in ln for x in IGNORED_DECODE_MESSAGES)]
    if rc != 0 and not lines:
        lines = [f"ffmpeg exit code {rc}"]
    return lines


def _norm_msg(line: str) -> str:
    """'[h264 @ 000001f16e7adb00] mmco: ...' -> '[h264] mmco: ...' (object addresses removed)."""
    return re.sub(r"\s*@\s*(?:0x)?[0-9a-fA-F]+\]", "]", line).strip()


def _subtract(found: list[str], baseline: list[str]) -> tuple[list[str], list[str]]:
    """(lines of ``found`` not explained by ``baseline``, explained lines) -- multiset by message."""
    pool = collections.Counter(_norm_msg(b) for b in baseline)
    real, known = [], []
    for ln in found:
        key = _norm_msg(ln)
        if pool[key] > 0:
            pool[key] -= 1
            known.append(ln)
        else:
            real.append(ln)
    return real, known


def _src_stream(probe) -> str:
    return str(((probe or {}).get("video") or {}).get("index", 0))


def _check_end(out_path, movie, src, out_t: float, V: float, frame: float) -> dict:
    """Pictures of the output just before ``out_t`` (output time of V) against the source."""
    o_before = _pk(out_path, out_t - BEFORE_WINDOW, out_t - 0.002, "V:0")
    if not o_before:                                   # long hold: look further back
        o_before = _pk(out_path, out_t - 1.5, out_t - 0.002, "V:0")
    src_kept = _pk(movie, V - SOURCE_WINDOW, V - cutter.EPS_V, src)
    src_removed = _pk(movie, V - cutter.EPS_V, V + SOURCE_WINDOW, src)
    kept_sizes = {x[1] for x in src_kept}
    removed_sizes = {x[1] for x in src_removed} - kept_sizes
    tail = o_before[-COMPARE:]
    end_ok = bool(tail) and all(x[1] in kept_sizes for x in tail)
    leak = [round(x[0], 3) for x in o_before if x[1] in removed_sizes]
    hold = round(max(0.0, out_t - (o_before[-1][0] + frame)), 3) if o_before else None
    return {"end_ok": end_ok, "leaked_frames": leak, "hold_s": hold}


def _picture_check(out_path, movie, src: str, S: float, R: float, t0: float) -> tuple[bool | None, str]:
    """Decoded pictures after a splice: the output decoded from S - 2.5 s across S against the
    source decoded fresh from R (``cutter.compare_pictures``).  (None, reason) when the pictures
    cannot be decoded at all."""
    span = cutter.SPLICE_TEST_SPAN
    try:
        got = cutter.decoded_pictures(out_path, "0:v:0", ss=max(0.0, S - DECODE_SPAN / 2),
                                      t=min(S, DECODE_SPAN / 2) + span + 0.3)
        ref = cutter.decoded_pictures(movie, f"0:{src}", ss=R - t0 - 0.0005, t=span + 0.3)
    except util.FFError as exc:
        return None, f"not decodable: {exc}"[:300]
    return cutter.compare_pictures(got, ref, S, R, span)


def verify(movie, out_path, plan, resolved, *, probe=None, shift=None, decode: bool = True,
           progress=None, source_end: float | None = None) -> dict:
    """Check every splice of ``out_path`` against the source ``movie``.

    ``plan`` = ``cutter.build_plan`` segments, ``resolved`` = ``cutter.resolve`` removals.
    ``shift`` (global timestamp shift of the output) is detected when not given; ``source_end``
    (end of the source's video) is measured with ``video_end`` when not given.  Returns::

        {"ok", "exact", "decode_ok", "shift", "splices": [{"n", "label", "out_time", "kind"
          ("start"|"splice"|"end"), "source_resume", "source_cut", "resume_ok", "end_ok",
          "leaked_frames", "hold_s", "picture_ok", "picture_detail", "decode_errors",
          "decode_notes", "audio_notes", "audio_gap_s", "audio_overlap_s"}], "decode_errors": int,
         "duration" (end of the video), "expected_duration", "duration_ok", "summary_ar"}

    ``resume_ok``/``end_ok``/``picture_ok`` are None where they do not apply (no part before a
    removal at the start, nothing after a removal reaching the end, ``decode=False``).

    ``exact`` = every splice resumes on the planned keyframe, ends on source pictures, shows no
    removed picture and decodes to the source pictures; ``ok`` = ``exact`` and no decode error
    and the duration matches.  Raises util.Cancelled when ``progress`` is cancelled.
    """
    from ..media import probe as media_probe

    progress = progress or util.NullProgress()
    probe = probe or media_probe.probe(movie)
    v = probe.get("video") or {}
    fps = float(v.get("fps") or 0) or 24.0
    frame = 1.0 / fps
    src = _src_stream(probe)
    if shift is None:
        shift = cutter.detect_shift(out_path, movie, plan, probe)
    has_audio = bool(probe.get("audio"))
    start_time = float(probe.get("start_time") or 0.0)
    if source_end is None:
        try:
            source_end = video_end(movie)
        except (util.FFError, OSError, ValueError):
            source_end = None
    if source_end is None:
        source_end = start_time + float(probe.get("duration") or 0.0)

    checks: list[dict] = []
    for k, seg in enumerate(plan):
        if not seg.get("splice"):
            continue
        progress.check_cancel()
        S = seg["S"] + shift
        rem = resolved[seg["after"]] if seg.get("after") is not None else {}
        o_after = _pk(out_path, S - 0.001, S + AFTER_WINDOW, "V:0")
        src_after = _pk(movie, seg["inp"] - 0.001, seg["inp"] + AFTER_WINDOW, src)
        resume_ok = (bool(o_after) and o_after[0][2]
                     and [x[1] for x in o_after[:COMPARE]] == [x[1] for x in src_after[:COMPARE]])
        item = {"n": len(checks) + 1, "label": rem.get("label") or "", "out_time": round(S, 3),
                "kind": "start" if k == 0 else "splice", "source_resume": round(seg["inp"], 3),
                "source_cut": None if k == 0 else round(rem.get("V", 0.0), 3),
                "resume_ok": bool(resume_ok), "end_ok": None, "leaked_frames": [], "hold_s": None,
                "picture_ok": None, "picture_detail": "", "seg": k, "prev": k - 1 if k > 0 else None,
                "S_exact": S}
        if k > 0:
            item.update(_check_end(out_path, movie, src, S, float(rem["V"]), frame))
        checks.append(item)
    last = plan[-1]
    if last.get("vis_end") is not None:                 # removal reaching the end of the movie
        progress.check_cancel()
        rem = resolved[last["before"]]
        E = last["S"] + (last["vis_end"] - (last["inp"] or 0.0)) + shift
        item = {"n": len(checks) + 1, "label": rem.get("label") or "", "out_time": round(E, 3), "kind": "end",
                "source_resume": None, "source_cut": round(last["vis_end"], 3), "resume_ok": None,
                "picture_ok": None, "picture_detail": "", "seg": None, "prev": len(plan) - 1}
        item.update(_check_end(out_path, movie, src, E, float(last["vis_end"]), frame))
        trailing = _pk(out_path, E - 0.001, E + 5.0, "V:0")
        if trailing:                                    # pictures after the planned end
            item["end_ok"] = False
            item["leaked_frames"] = sorted(set(item["leaked_frames"]) | {round(x[0], 3) for x in trailing})
        item["hold_s"] = 0.0 if item["hold_s"] is not None else None
        checks.append(item)

    t0 = start_time
    amap = f"0:{(probe.get('audio') or [{}])[0].get('index', 0)}"
    for item in checks:
        progress.check_cancel()
        t = item["out_time"]
        item["decode_errors"], item["decode_notes"], item["audio_notes"] = [], [], []
        seg = plan[item["seg"]] if item.get("seg") is not None else None
        if decode and seg is not None and seg.get("inp") is not None:
            item["picture_ok"], item["picture_detail"] = _picture_check(out_path, movie, src, item["S_exact"],
                                                                        float(seg["inp"]), t0)
        if decode:
            progress.check_cancel()
            found = _decode_window(out_path, t - DECODE_SPAN / 2, DECODE_SPAN, has_audio)
            if found:
                # Messages the SOURCE also prints when decoded the same way (decoding that starts at
                # an open-GOP keyframe, H.264 "mmco" warnings ...) are not caused by the cut -- as
                # long as the pictures after the splice are the source pictures (a broken H.264
                # splice prints the same "mmco" lines as a fresh decode from R).
                base = []
                prev = item.get("prev")
                if prev is not None:
                    p = plan[prev]
                    a_src = (t - DECODE_SPAN / 2) - shift - p["S"] + (p["inp"] or 0.0)
                    end_src = item["source_cut"] if item["source_cut"] is not None else a_src + DECODE_SPAN
                    base += _decode_window(movie, a_src - t0, end_src - a_src, has_audio,
                                           vmap=f"0:{src}", amap=amap)
                if seg is not None and seg.get("inp") is not None:
                    base += _decode_window(movie, seg["inp"] - t0, DECODE_SPAN / 2, has_audio,
                                           vmap=f"0:{src}", amap=amap)
                errors, notes = _subtract(found, base)
                if item.get("picture_ok") is False:
                    errors, notes = found, []
                else:
                    errors, item["audio_notes"] = split_audio_resync(errors)
                item["decode_errors"], item["decode_notes"] = errors, notes
        item["audio_gap_s"], item["audio_overlap_s"] = _audio_gaps(out_path, t - 1.0, t + 1.0) \
            if has_audio else (0.0, 0.0)

    expected = round(cutter.plan_duration(plan, source_end) + shift, 3)
    duration = video_end(out_path)
    duration_ok = duration is not None and abs(duration - expected) <= 0.25

    for c in checks:
        c.pop("seg", None)
        c.pop("prev", None)
        c.pop("S_exact", None)
    exact = all((c["resume_ok"] is not False) and (c["end_ok"] is not False) and not c["leaked_frames"]
                and c.get("picture_ok") is not False for c in checks)
    n_err = sum(len(c["decode_errors"]) for c in checks)
    res = {"ok": bool(exact and n_err == 0 and duration_ok), "exact": bool(exact), "decode_ok": n_err == 0,
           "shift": shift, "splices": checks, "decode_errors": n_err, "duration": duration,
           "expected_duration": expected, "duration_ok": bool(duration_ok)}
    res["summary_ar"] = _summary_ar(res)
    for c in checks:
        progress.log(f"verify splice {c['n']} at {c['out_time']:.3f} ({c['kind']}): resume "
                     f"{c['resume_ok']} end {c['end_ok']} leaked {c['leaked_frames'] or 'none'} "
                     f"hold {c['hold_s']} pictures {c['picture_ok']} ({c['picture_detail']}) "
                     f"decode errors {len(c['decode_errors'])} "
                     f"audio gap {c['audio_gap_s']} overlap {c['audio_overlap_s']}")
    progress.log("verify: " + ("ALL SPLICES EXACT" if exact else "PROBLEM FOUND")
                 + f", decode errors {n_err}, duration {duration} (expected {expected})")
    return res


def _summary_ar(res: dict) -> str:
    n = len(res["splices"])
    if n == 0:
        base = tr("edit.verify_none")
    elif res["exact"] and res["decode_ok"]:
        base = tr("edit.verify_all_ok", n=n)
    else:
        bad = [c["n"] for c in res["splices"]
               if c["resume_ok"] is False or c["end_ok"] is False or c["leaked_frames"] or c["decode_errors"]
               or c.get("picture_ok") is False]
        base = tr("edit.verify_some_bad", n=n, points=i18n.list_join(bad))
    clicks = [c["n"] for c in res["splices"] if c.get("audio_notes")]
    if clicks:
        base += " " + tr("edit.verify_clicks", points=i18n.list_join(clicks))
    if not res["duration_ok"]:
        base += " " + tr("edit.verify_duration_off")
    return base


# ----------------------------------------------------------------------------- splice picture

def _escape_text(value: str) -> str:
    """drawtext ``text`` value: option-level escaping then filtergraph quoting."""
    v = str(value).replace("\\", "\\\\").replace("'", "\\'").replace(":", "\\:").replace("%", "\\%")
    return "'" + v.replace("'", "'\\''") + "'"


def _font_opt() -> str:
    font = frames.font_file()
    if not font:
        return ""
    v = font.replace("\\", "\\\\").replace("'", "\\'").replace(":", "\\:")
    return "fontfile='" + v.replace("'", "'\\''") + "':"


def splice_sheet(out_path, probe, plan, shift, out_jpg, *, cols: int = 12, thumb_w: int = 240,
                 progress=None) -> Path:
    """One row of ``cols`` (12) consecutive output pictures around every splice (half before,
    half after; a red frame marks the pictures after the splice), each labelled with its output
    time, rows stacked into ``out_jpg``.  HDR is tonemapped like the review thumbnails.
    Raises util.Cancelled when ``progress`` is cancelled (rows not yet started are skipped)."""
    progress = progress or util.NullProgress()
    ff = config.require_ffmpeg()[0]
    v = (probe or {}).get("video") or {}
    fps = float(v.get("fps") or 0) or 24.0
    frame = 1.0 / fps
    half = cols // 2
    rows = []
    for k, seg in enumerate(plan):
        if seg.get("splice"):
            S = seg["S"] + shift
            a = S - (0 if k == 0 else half) * frame - frame / 2
            rows.append((S, a, a + cols * frame, f"{len(rows) + 1}   {util.hms_ms(S)}   <- {util.hms_ms(seg['inp'])}"))
    last = plan[-1]
    if last.get("vis_end") is not None:
        E = last["S"] + (last["vis_end"] - (last["inp"] or 0.0)) + shift
        a = E - cols * frame - frame / 2
        rows.append((E + 3600.0, a, E + frame / 2, f"{len(rows) + 1}   {util.hms_ms(E)}   end"))
    if not rows:
        raise ValueError("no splice to show")
    out_jpg = Path(out_jpg)
    out_jpg.parent.mkdir(parents=True, exist_ok=True)
    work = out_jpg.with_name(out_jpg.stem + "_rows")
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    tone = frames.tonemap_chain(probe) or "format=yuv420p"
    font = _font_opt()
    fs = max(12, thumb_w // 12)

    def row(n: int) -> Path | None:
        if progress.cancelled:
            return None
        mark, a, b, text = rows[n]
        part = work / f"row_{n:03d}.jpg"
        vf = (f"trim=start={a:.6f}:end={b:.6f},scale={thumb_w}:-2,{tone},"
              f"drawtext={font}text='%{{pts\\:hms}}':x=3:y=3:fontsize={fs}:fontcolor=yellow:box=1:"
              f"boxcolor=black@0.7,"
              f"drawbox=x=0:y=0:w=iw:h=ih:color=red@1:t=4:enable='gte(t\\,{mark - frame / 2:.6f})',"
              f"tile={cols}x1:padding=3:margin=3:color=white,"
              f"pad=w='ceil(iw/2)*2':h='ceil((ih+{fs + 10})/2)*2':x=0:y=0:color=white,"
              f"drawtext={font}text={_escape_text(text)}:x=6:y=h-{fs + 6}:fontsize={fs}:fontcolor=black")
        args = [ff, "-hide_banner", "-nostdin", "-v", "error", "-y", "-ss", f"{max(0.0, a - 3.0):.3f}",
                "-copyts", "-i", str(out_path), "-map", "0:v:0", "-an", "-sn", "-dn", "-vf", vf,
                "-frames:v", "1", "-q:v", "4", str(part)]
        rc, _o, err = util.run_text(args, timeout=900)
        return part if rc == 0 and part.is_file() else None

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(rows))) as ex:
            parts = [p for p in ex.map(row, range(len(rows))) if p is not None]
        progress.check_cancel()
        if not parts:
            raise util.FFError("no splice row could be rendered")
        lst = work / "rows.ffconcat"
        lst.write_text("ffconcat version 1.0\n" + "".join(f"file {util.ffconcat_quote(p)}\n" for p in parts),
                       encoding="utf-8")
        tmp = out_jpg.with_name(out_jpg.stem + ".part.jpg")
        rc, _o, err = util.run_text([ff, "-hide_banner", "-nostdin", "-v", "error", "-y", "-f", "concat",
                                     "-safe", "0", "-i", str(lst), "-vf", f"tile=1x{len(parts)}",
                                     "-frames:v", "1", "-q:v", "4", str(tmp)], timeout=600)
        if rc != 0 or not tmp.is_file():
            raise util.FFError("splice sheet tiling failed", err[-2000:])
        os.replace(tmp, out_jpg)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return out_jpg
