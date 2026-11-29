"""Keyframe thumbnails, contact sheets, dense rows and exact zoom frames (docs/DESIGN.md §3.3).

Proven by hand with the prototypes (DESIGN.md introduction): the thumbnail filter and HDR tonemap chain,
make_shot_sheets (per-shot selection, tiling) and make_rows (dense rows).

Job folder layout written here::

    kf/s0..sN/kf_00001.jpg   384x216 keyframe thumbnails with the burned-in pts label (H:MM:SS.mmm)
    kf/s0..sN.log            ffmpeg showinfo logs (one per parallel segment)
    kf/index.json            [{"t": 12.345, "file": "s0/kf_00010.jpg", "shot_start": true}, ...]
    sheets/sheet_001.jpg     contact sheets
    sheets/index.json        [{"file": "sheet_001.jpg", "first_t", "last_t", "cells": [t, ...], ...}]

All times are source timestamps (``-copyts``), i.e. exactly what the burned-in labels show.
"""
from __future__ import annotations

import concurrent.futures
import math
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from .. import config, util
from ..i18n import tr

THUMB_W, THUMB_H = 384, 216
# HDR -> SDR chain proven on a 4K Dolby Vision / HDR10 movie
TONEMAP = ("zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=tonemap=hable:desat=0,"
           "zscale=t=bt709:m=bt709:r=tv,format=yuv420p")
TONEMAP_FALLBACK = "colorspace=all=bt709:iall=bt2020:fast=1,format=yuv420p"   # no zscale: degraded
KEY_SELECT = "select='eq(key\\,1)'"      # only key frames reach the (costly) thumbnail chain
KF_VERSION = 1            # bump when the keyframe output changes (invalidates cached extractions)
SHEETS_VERSION = 1

_SHOWINFO_RE = re.compile(r"Parsed_showinfo.*?\bn:\s*(\d+)\s+pts:\s*(-?\d+)\s+pts_time:\s*(-?[0-9.]+(?:e[-+]?\d+)?)")
_SHOWINFO_TB_RE = re.compile(r"Parsed_showinfo.*?config in time_base:\s*(\d+)/(\d+)")
_PTS_TIME_RE = re.compile(rb"pts_time:\s*(-?[0-9.]+)")


# ----------------------------------------------------------------------------- filter building

def font_file(bold: bool = True) -> str | None:
    """A TrueType font for the burned-in labels (Arial Bold on Windows), forward slashes."""
    windir = os.environ.get("WINDIR") or os.environ.get("SystemRoot") or r"C:\Windows"
    names = ("arialbd.ttf", "arial.ttf") if bold else ("arial.ttf", "arialbd.ttf")
    for name in names + ("segoeuib.ttf", "segoeui.ttf", "tahomabd.ttf", "tahoma.ttf"):
        p = Path(windir) / "Fonts" / name
        if p.is_file():
            return str(p).replace("\\", "/")
    for p in ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
              "/Library/Fonts/Arial Bold.ttf", "/System/Library/Fonts/Supplemental/Arial Bold.ttf"):
        if Path(p).is_file():
            return p
    return None


def _escape_option(value: str) -> str:
    """Escape a filter option value (option level: backslash, quote and colon)."""
    return str(value).replace("\\", "\\\\").replace("'", "\\'").replace(":", "\\:")


def _quote_graph(value: str) -> str:
    """Quote an (option-escaped) value for the filtergraph level."""
    return "'" + str(value).replace("'", "'\\''") + "'"


def label_filter(fontsize: int = 20, x: int = 3, y: int = 3) -> str:
    """drawtext burning the frame's pts as HH:MM:SS.mmm, yellow on a black box (vf_kf.txt)."""
    opts = []
    font = font_file()
    if font:
        opts.append("fontfile=" + _quote_graph(_escape_option(font)))
    opts += ["text=" + _quote_graph("%{pts\\:hms}"), f"x={x}", f"y={y}", f"fontsize={int(fontsize)}",
             "fontcolor=yellow", "box=1", "boxcolor=black@0.7"]
    return "drawtext=" + ":".join(opts)


def is_hdr(probe) -> bool:
    v = (probe or {}).get("video") or {}
    return bool(v.get("hdr")) or ((v.get("dv") or {}).get("bl_compat") == 0)


def tonemap_chain(probe) -> str:
    """The HDR->SDR chain for HDR (PQ/HLG/Dolby Vision) video, '' for SDR."""
    if not is_hdr(probe):
        return ""
    return TONEMAP if config.ffmpeg_has_filter("zscale") else TONEMAP_FALLBACK


def _square_pixels(probe) -> str:
    """Pre-scale to square pixels for anamorphic sources (SAR != 1), '' otherwise."""
    sar = str(((probe or {}).get("video") or {}).get("sar") or "1:1")
    if sar in ("1:1", "0:1", "", "N/A"):
        return ""
    return "scale=trunc(iw*sar/2)*2:ih,setsar=1"


def thumb_filter(probe, width: int = THUMB_W, height: int = THUMB_H, fontsize: int = 20) -> str:
    """Thumbnail filter: fit into a 16:9 box (pad), tonemap only for HDR, burned-in pts label."""
    parts = [_square_pixels(probe),
             f"scale={width}:{height}:force_original_aspect_ratio=decrease",
             f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2",
             tonemap_chain(probe) or "format=yuv420p",
             label_filter(fontsize)]
    return ",".join(p for p in parts if p)


def _video_map(probe) -> str:
    v = (probe or {}).get("video") or {}
    if v.get("index") is None:
        raise util.FFError("no video stream")
    return f"0:{v['index']}"


def _t0(probe) -> float:
    try:
        return float((probe or {}).get("start_time") or 0.0)
    except (TypeError, ValueError):
        return 0.0


# ----------------------------------------------------------------------------- keyframe index

def parse_showinfo(text: str) -> list[tuple[int, float]]:
    """[(n, t), ...] from an ffmpeg showinfo log; t from the integer pts and the filter time base."""
    tb = None
    res = []
    for line in text.splitlines():
        if "Parsed_showinfo" not in line:
            continue
        m = _SHOWINFO_TB_RE.search(line)
        if m:
            num, den = int(m.group(1)), int(m.group(2))
            tb = (num, den) if num and den else None
            continue
        m = _SHOWINFO_RE.search(line)
        if m:
            n, pts = int(m.group(1)), int(m.group(2))
            t = pts * tb[0] / tb[1] if tb else float(m.group(3))
            res.append((n, round(t, 6)))
    return res


def compute_shot_starts(times: list[float], tol: float = 0.012) -> list[bool]:
    """A keyframe starts a shot when its distance to the previous keyframe differs from the dominant
    keyframe interval (mode of the diffs rounded to ms, +-2 ms bins) by more than `tol` seconds.
    The first keyframe is always a shot start; without a dominant interval (no value seen >= 3
    times) every keyframe is one."""
    if not times:
        return []
    diffs = [round(b - a, 3) for a, b in zip(times, times[1:])]
    mode = None
    if diffs:
        best = (0, 0.0)
        for v in sorted(set(diffs)):
            c = sum(1 for d in diffs if abs(d - v) <= 0.002)
            if c > best[0]:
                best = (c, v)
        if best[0] >= 3:
            near = sorted(d for d in diffs if abs(d - best[1]) <= 0.002)
            mode = near[len(near) // 2]
    res = [True]
    for d in diffs:
        res.append(mode is None or abs(d - mode) > tol)
    return res


def skip_nonkey_ok(probe) -> bool:
    """Whether the decoder may skip non-key frames (``-skip_frame nokey``) with exact timestamps.

    Proven for HEVC (incl. Dolby Vision, open-GOP CRA).  Not for H.264: skipped reference frames
    create frame_num gaps and the decoder then drops keyframes and stamps the rest with packet
    DTS -- so other codecs are fully decoded and the key frames picked by ``select``.
    """
    return ((probe or {}).get("video") or {}).get("codec") == "hevc"


def _segment_args(ff, movie, probe, vf, a_rel, b_rel, out_pattern, threads) -> list:
    args = [ff, "-hide_banner", "-nostdin", "-v", "info", "-nostats", "-threads", str(threads)]
    if skip_nonkey_ok(probe):
        args += ["-skip_frame", "nokey"]
    args += ["-ss", f"{a_rel:.6f}"]
    if b_rel is not None:
        args += ["-to", f"{b_rel:.6f}"]
    args += ["-copyts", "-i", str(movie), "-map", _video_map(probe), "-an", "-sn", "-dn",
             "-vf", vf, "-fps_mode", "passthrough", "-q:v", "5", str(out_pattern)]
    return args


def _empty_segment(log_path: Path) -> bool:
    """A segment without a single keyframe (a short video, a long GOP): select= passes no frame, so ffmpeg
    cannot even open the JPEG encoder and exits with an error. That segment simply has no keyframes."""
    try:
        text = log_path.read_bytes().decode("utf-8", "replace")
    except OSError:
        return False
    return "No filtered frames for output stream" in text and not parse_showinfo(text)


def _tail(path: Path, n: int = 3000) -> str:
    try:
        return path.read_bytes()[-n:].decode("utf-8", "replace")
    except OSError:
        return ""


def extract_keyframes(movie, probe, job_dir, progress, segments=8, *,
                      progress_span=(0.0, 1.0)) -> list[dict]:
    """Extract a labelled 384x216 thumbnail of every keyframe; writes and returns kf/index.json.

    N parallel ffmpeg processes on equal time segments::

        [-skip_frame nokey] -ss A -to B -copyts -i MOVIE -map 0:<v> -an -sn -dn
        -vf "select='eq(key\\,1)',<thumb filter>,showinfo" -fps_mode passthrough -q:v 5 s<i>/kf_%05d.jpg

    (``-skip_frame nokey`` only where it keeps exact timestamps -- HEVC, see skip_nonkey_ok()).
    Frame ``n`` of showinfo is image ``kf_{n+1:05d}.jpg``; overlapping segment edges are deduped
    by ``round(t, 2)``.  Finished segments are kept on cancel / failure and skipped on re-run;
    a complete cached result is returned immediately.  Cancellable via ``progress``, whose
    fraction moves across ``progress_span`` (the share of the whole job this stage represents).
    Each entry: ``{"t": seconds, "file": "s<i>/kf_NNNNN.jpg" (relative to kf/), "shot_start": bool}``.
    """
    ff = config.require_ffmpeg()[0]
    movie, job_dir = Path(movie), Path(job_dir)
    kf_dir = job_dir / "kf"
    kf_dir.mkdir(parents=True, exist_ok=True)
    if not (probe or {}).get("video"):
        raise util.FFError("no video stream")
    progress = progress or util.NullProgress()
    lo, hi = progress_span
    t0 = _t0(probe)
    duration = float(probe.get("duration") or 0.0)
    segments = max(1, int(segments))
    if duration <= 0:
        segments = 1
    else:
        segments = max(1, min(segments, int(duration // 4) or 1))     # no segments shorter than 4 s
    vf = KEY_SELECT + "," + thumb_filter(probe) + ",showinfo"
    meta = {"version": KF_VERSION, "size": probe.get("size"), "duration": round(duration, 3),
            "segments": segments, "vf": vf}

    index_path, meta_path = kf_dir / "index.json", kf_dir / "meta.json"
    old = util.read_json(meta_path) or {}
    same = {k: old.get(k) for k in meta} == meta
    if same and old.get("complete"):
        cached = util.read_json(index_path)
        if isinstance(cached, list) and all((kf_dir / e["file"]).is_file() for e in cached):
            progress.set(fraction=hi)
            progress.log(f"keyframes: cached ({len(cached)})")
            return cached
        same = False                                    # damaged cache (files deleted ...)
    if not same:                                        # different settings: start from scratch
        for p in kf_dir.iterdir():
            if p.is_dir() and re.fullmatch(r"s\d+", p.name):
                shutil.rmtree(p, ignore_errors=True)
            elif re.fullmatch(r"s\d+\.(log|done)|index\.json", p.name):
                p.unlink(missing_ok=True)
    util.write_json(meta_path, dict(meta, complete=False))

    edges = [t0 + duration * i / segments for i in range(segments + 1)] if duration > 0 else [t0, None]
    threads = max(1, min(4, (os.cpu_count() or 4) // segments))
    procs: dict[int, tuple[subprocess.Popen, object]] = {}
    seen_pts: dict[int, float] = {}
    log_pos: dict[int, int] = {}
    todo = [i for i in range(segments)
            if not ((kf_dir / f"s{i}.done").is_file() and (kf_dir / f"s{i}.log").is_file())]
    progress.log(f"keyframes: {segments} segments, {len(todo)} to run, filter: {vf}")
    t_start = time.time()
    try:
        for i in todo:
            seg_dir = kf_dir / f"s{i}"
            shutil.rmtree(seg_dir, ignore_errors=True)
            seg_dir.mkdir(parents=True, exist_ok=True)
            a = edges[i]
            b = edges[i + 1] if (i + 1 < segments and edges[i + 1] is not None) else None
            args = _segment_args(ff, movie, probe, vf, a - t0, None if b is None else b - t0,
                                 seg_dir / "kf_%05d.jpg", threads)
            log = open(kf_dir / f"s{i}.log", "wb")
            procs[i] = (util.popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log), log)
            log_pos[i] = 0
        while True:
            running = [i for i, (p, _l) in procs.items() if p.poll() is None]
            done_frac = 0.0
            for i in range(segments):
                if i not in procs:
                    done_frac += 1.0
                    continue
                if procs[i][0].poll() is not None:
                    done_frac += 1.0
                    continue
                try:
                    with open(kf_dir / f"s{i}.log", "rb") as fh:
                        fh.seek(log_pos[i])
                        chunk = fh.read()
                    cut = chunk.rfind(b"\n") + 1
                    log_pos[i] += cut
                    for m in _PTS_TIME_RE.finditer(chunk[:cut]):
                        seen_pts[i] = float(m.group(1))
                except OSError:
                    pass
                if i in seen_pts and edges[i + 1] is not None:
                    span = max(1e-6, edges[i + 1] - edges[i])
                    done_frac += min(1.0, max(0.0, (seen_pts[i] - edges[i]) / span))
            progress.set(fraction=lo + (hi - lo) * done_frac / segments,
                         message_ar=tr("media.extracting_keyframes", pct=int(100 * done_frac / segments)))
            if not running:
                break
            if progress.cancelled:
                progress.check_cancel()
            time.sleep(0.3)
    except BaseException:
        for p, _l in procs.values():
            if p.poll() is None:
                p.kill()
        for p, _l in procs.values():
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
        raise
    finally:
        for i, (p, log) in procs.items():
            log.close()
            if p.returncode == 0 or (p.returncode is not None and _empty_segment(kf_dir / f"s{i}.log")):
                (kf_dir / f"s{i}.done").write_text("ok", encoding="utf-8")   # finished segments survive a cancel

    failed = [i for i, (p, _l) in procs.items() if p.returncode != 0 and not _empty_segment(kf_dir / f"s{i}.log")]
    if failed:
        i = failed[0]
        raise util.FFError(f"keyframe extraction failed in segment {i}", _tail(kf_dir / f"s{i}.log"))

    frames, seen = [], set()
    for i in range(segments):
        text = (kf_dir / f"s{i}.log").read_bytes().decode("utf-8", "replace")
        for n, t in parse_showinfo(text):
            rel = f"s{i}/kf_{n + 1:05d}.jpg"
            key = round(t, 2)
            if key in seen or not (kf_dir / rel).is_file():
                continue
            seen.add(key)
            frames.append((t, rel))
    frames.sort()
    starts = compute_shot_starts([t for t, _r in frames])
    index = [{"t": t, "file": rel, "shot_start": s} for (t, rel), s in zip(frames, starts)]
    util.write_json(index_path, index)
    util.write_json(meta_path, dict(meta, complete=True, count=len(index)))
    progress.set(fraction=hi)
    progress.log(f"keyframes: {len(index)} in {time.time() - t_start:.1f}s, "
                 f"{sum(1 for e in index if e['shot_start'])} shot starts")
    return index


# ----------------------------------------------------------------------------- tiling

def _thumb_h(thumb_w: int) -> int:
    return int(thumb_w) * 9 // 16


def _tile(images: list[Path], out_path: Path, cols: int, rows: int, scale: str | None) -> Path:
    """Tile images (in order) into one JPEG with the concat demuxer + tile filter."""
    ff = config.require_ffmpeg()[0]
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    lst = out_path.with_name(out_path.name + ".ffconcat")
    lst.write_text("ffconcat version 1.0\n" + "".join(f"file {util.ffconcat_quote(p)}\n" for p in images),
                   encoding="utf-8")
    vf = f"tile={cols}x{rows}:padding=3:margin=3:color=white"
    if scale:
        vf = scale + "," + vf
    tmp = out_path.with_name(out_path.stem + ".part.jpg")
    try:
        rc, _out, err = util.run_text([ff, "-hide_banner", "-nostdin", "-v", "error", "-y", "-f", "concat",
                                       "-safe", "0", "-i", str(lst), "-vf", vf, "-frames:v", "1", "-q:v", "3",
                                       str(tmp)], timeout=600)
        if rc != 0 or not tmp.is_file():
            raise util.FFError(f"tiling failed: {out_path.name}", err[-3000:])
        os.replace(tmp, out_path)
    finally:
        lst.unlink(missing_ok=True)
        tmp.unlink(missing_ok=True)
    return out_path


def select_sheet_frames(kf_index: list[dict], min_spacing: float = 1.0, max_gap: float = 4.0) -> list[dict]:
    """Shot starts at least `min_spacing` s after the last pick, plus any keyframe once `max_gap` s
    passed since the last pick (make_shot_sheets)."""
    sel, last = [], -1e18
    for e in sorted(kf_index, key=lambda x: x["t"]):
        t = e["t"]
        if (e.get("shot_start") and t - last >= min_spacing) or t - last >= max_gap:
            sel.append(e)
            last = t
    return sel


def build_sheets(job_dir, kf_index, progress, cols=9, rows=7, thumb_w=170, min_spacing=1.0, max_gap=4.0,
                 *, progress_span=(0.0, 1.0)) -> list[dict]:
    """Contact sheets of the selected keyframes, `cols` x `rows` cells of `thumb_w` px.

    Writes ``sheets/sheet_NNN.jpg`` and ``sheets/index.json``; returns its entries::

        {"file": "sheet_001.jpg", "rel": "sheets/sheet_001.jpg", "first_t", "last_t",
         "cells": [t, ...], "cell_files": ["s0/kf_00001.jpg", ...]}

    (``file`` is relative to sheets/, ``rel`` to the job folder, ``cell_files`` to kf/).
    Cached: an identical previous run is returned without work.  The last sheet only has the
    rows it needs.  Cancellable; the fraction moves across ``progress_span``.
    """
    job_dir = Path(job_dir)
    kf_dir, out_dir = job_dir / "kf", job_dir / "sheets"
    out_dir.mkdir(parents=True, exist_ok=True)
    progress = progress or util.NullProgress()
    lo, hi = progress_span
    sel = select_sheet_frames(kf_index or [], min_spacing, max_gap)
    per = int(cols) * int(rows)
    chunks = [sel[i:i + per] for i in range(0, len(sel), per)]
    tw, th = int(thumb_w), _thumb_h(thumb_w)
    meta = {"version": SHEETS_VERSION, "cols": int(cols), "rows": int(rows), "thumb_w": tw,
            "min_spacing": float(min_spacing), "max_gap": float(max_gap),
            "frames": [[round(e["t"], 6), e["file"]] for e in sel]}
    index_path, meta_path = out_dir / "index.json", out_dir / "meta.json"
    if util.read_json(meta_path) == meta:
        cached = util.read_json(index_path)
        if isinstance(cached, list) and all((out_dir / e["file"]).is_file() for e in cached):
            progress.set(fraction=hi)
            return cached
    for p in out_dir.glob("sheet_*.jpg"):
        p.unlink(missing_ok=True)
    meta_path.unlink(missing_ok=True)

    entries: list[dict | None] = [None] * len(chunks)

    def work(k: int) -> dict:
        chunk = chunks[k]
        name = f"sheet_{k + 1:03d}.jpg"
        r = rows if len(chunk) == per else math.ceil(len(chunk) / cols)
        _tile([kf_dir / e["file"] for e in chunk], out_dir / name, cols, r, f"scale={tw}:{th}:flags=area")
        return {"file": name, "rel": f"sheets/{name}", "first_t": chunk[0]["t"], "last_t": chunk[-1]["t"],
                "cells": [e["t"] for e in chunk], "cell_files": [e["file"] for e in chunk]}

    done = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        futs = {ex.submit(work, k): k for k in range(len(chunks))}
        try:
            for fut in concurrent.futures.as_completed(futs):
                entries[futs[fut]] = fut.result()
                done += 1
                progress.set(fraction=lo + (hi - lo) * done / max(1, len(chunks)),
                             message_ar=tr("media.building_sheets", done=done, total=len(chunks)))
                if progress.cancelled:
                    for f in futs:
                        f.cancel()
                    progress.check_cancel()
        except BaseException:
            for f in futs:
                f.cancel()
            raise
    result = [e for e in entries if e is not None]
    util.write_json(index_path, result)
    util.write_json(meta_path, meta)
    progress.log(f"sheets: {len(result)} from {len(sel)} of {len(kf_index or [])} keyframes")
    return result


def dense_row(job_dir, kf_index, a, b, out_path, cols=10, thumb_w=200) -> Path:
    """One image with every keyframe in [a, b] (rows of `cols` thumbnails of `thumb_w` px).

    When the window holds no keyframe, the nearest keyframe before and after it are shown.
    """
    kf_dir = Path(job_dir) / "kf"
    frames = sorted(kf_index or [], key=lambda e: e["t"])
    sel = [e for e in frames if a <= e["t"] <= b]
    if not sel:
        before = [e for e in frames if e["t"] < a]
        after = [e for e in frames if e["t"] > b]
        sel = ([before[-1]] if before else []) + ([after[0]] if after else [])
    if not sel:
        raise ValueError("no keyframes to show")
    c = max(1, min(int(cols), len(sel)))
    r = math.ceil(len(sel) / c)
    tw = int(thumb_w)
    return _tile([kf_dir / e["file"] for e in sel], Path(out_path), c, r,
                 f"scale={tw}:{_thumb_h(tw)}:flags=area")


def zoom_frames(movie, probe, times, out_path, cols=3, width=640) -> Path:
    """Exact frames at `times` (first frame with pts >= t - 0.5 ms, so a frame time taken from a
    label or the keyframe index is hit even after rounding), `width` px wide (even height via
    ``scale=W:-2``), labelled, decoded by up to 6 parallel ffmpeg processes and tiled `cols` wide
    into `out_path`.  Times past the end are skipped; FFError when no frame could be decoded."""
    ff = config.require_ffmpeg()[0]
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    times = [float(t) for t in times]
    if not times:
        raise ValueError("no times")
    width = max(64, int(width) // 2 * 2)
    t0 = _t0(probe)
    vf = ",".join(p for p in (_square_pixels(probe), f"scale={width}:-2", tonemap_chain(probe) or "format=yuv420p",
                              label_filter(max(14, round(width / 19.2)), x=4, y=4)) if p)
    work = out_path.with_name(out_path.stem + "_parts")
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)

    def grab(k: int) -> Path | None:
        part = work / f"z_{k:02d}.jpg"
        ss = max(0.0, times[k] - t0 - 0.0005)
        rc, _o, _e = util.run_text([ff, "-hide_banner", "-nostdin", "-v", "error", "-y", "-ss", f"{ss:.6f}",
                                    "-copyts", "-i", str(movie), "-map", _video_map(probe), "-an", "-sn", "-dn",
                                    "-frames:v", "1", "-vf", vf, "-q:v", "3", str(part)], timeout=600)
        return part if rc == 0 and part.is_file() else None

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(times))) as ex:
            parts = [p for p in ex.map(grab, range(len(times))) if p is not None]
        if not parts:
            raise util.FFError("no frame could be decoded for the zoom sheet")
        c = max(1, min(int(cols), len(parts)))
        _tile(parts, out_path, c, math.ceil(len(parts) / c), None)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return out_path
