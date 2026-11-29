"""Lossless cutting of a movie (docs/DESIGN.md §7.2) -- a generic port of the prototype cutter
(proven on a full-length 4K Dolby Vision profile 7 movie; DESIGN.md introduction).

``make_cut`` runs the whole edit::

    removals (cutplan.build_removals) -> resolve() -> build_plan() -> retime every subtitle track
    and the chapters -> two ffconcat files (LATE video / EARLY audio) -> preflight mux (measures
    the global timestamp shift) -> mux (stream copy; removed video packets dropped by file
    position) -> CRA->BLA patch -> rename -> verify.verify() + verify.splice_sheet()

Proven rules kept from the reference:

* **early outpoint** ``m = min(dts of the video packets with pts >= V - 0.5 ms)``,
  ``outp = m - 0.5 ms`` (V = first removed frame);
* **late video concat**: the video input has its own ffconcat whose outpoint lies after V
  (``V + 0.25`` s, later when the file's interleaving needs it).  The concat demuxer ends a file
  as soon as *any* stream reaches the outpoint and audio is stored ahead of the last video
  frames, so a single concat would lose the last pictures before V.  The audio input uses the
  early outpoint.  Both files use the same per-segment ``duration``
  ``D = outp - inp + next_in_delta + 2 ms`` which keeps both inputs locked and the DTS monotonic
  across every splice;
* **drop list**: the video packets of the removed part (``m <= dts < late``) and the leading
  pictures of the resume keyframe (``pts < R`` and ``dts > dts_R``) are dropped by file position
  with chained noise bitstream filters ``noise=drop=between(pos\\,A\\,B)+...`` (at most 12 ranges
  per filter);
* **CRA -> BLA**: after muxing, every HEVC segment that resumes on a CRA is rewritten to BLA_W_LP
  (base layer and Dolby Vision enhancement layer) at ``S + shift`` where ``shift`` is the global
  timestamp shift of the output (first keyframe of the output - its planned time).

Generalisations found necessary on real files:

* every resume point is test-seeked through a one-file ffconcat: when the demuxer would land on an
  earlier keyframe (MP4/HEVC), ``inpoint = R + x`` is used and ``x`` is compensated in the written
  durations; packets whose DTS the demuxer cannot know after the seek (Matroska) get their true
  DTS back with a ``setts`` filter; audio delivered before R by the seek is dropped by position;
* the audio input gets a later outpoint of its own when coarse interleaving would end it before
  all audio up to the cut was read (extra audio dropped by position);
* ``-auto_convert 0`` keeps H.264 untouched; bitstream filter chains are passed as files;
* H.264 has no BLA mechanism: a resume point that is not an IDR (open GOP / recovery point) is
  proven by a decode test before the mux (``_splice_test``) and moved to a later keyframe when the
  pictures after the splice would differ from the source;
* AVI and MPEG-TS/M2TS sources are first copied losslessly into a temporary MKV
  (``source_support`` / ``remux_source``) -- their timestamps and seeks do not allow exact cuts;
* every report item is checked against the removals actually cut (``coverage``): an item that
  would stay in the copy is cut again, and reported (``result["uncovered"]``) if that fails.

Times are seconds on the SOURCE timeline unless they are called "output" times.
"""
from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path

from .. import config, util
from .. import i18n
from ..i18n import tr
from ..i18n_lazy import Texts
from ..media import nal
from ..subs import retime, srt as srtmod, tracks

__all__ = ["EditError", "KIND_AR", "LATE", "read_packets", "resolve", "build_plan",
           "plan_duration", "write_ffconcat", "drop_ranges", "drop_filter", "dts_filter", "detect_shift",
           "patch_splices", "make_cut", "source_support", "remux_source", "check_ffmpeg", "coverage",
           "decoded_pictures", "MIN_FFMPEG_MAJOR", "COVER_TOL"]

LATE = 0.25                 # s   minimum distance of the LATE video outpoint after V (reference)
EPS_V = 0.0005              # s   "pts >= V - 0.5 ms" / "outp = m - 0.5 ms" (reference)
DTS_GAP = 0.002             # s   added to next_in_delta in the segment duration (reference)
MAX_RANGES = 12             #     between() terms per noise filter (reference)
MIN_KEEP = 0.5              # s   kept pieces shorter than this between two removals are removed too
MAX_R_ADVANCE = 8           #     resume keyframes tried when R is too close to V for the LATE outpoint
DISK_MARGIN = 2 * 1024 ** 3  # bytes of free space required on top of the estimated output size
WORK_MARGIN = 256 * 1024 ** 2  # bytes of free space kept on the job folder's drive
PREFLIGHT_SECONDS = 2.0     # s   of output written by the preflight mux (timestamp shift, early errors)
MIN_FFMPEG_MAJOR = 7        #     '-/bsf:v file' (option values read from files) exists since FFmpeg 7.0
COVER_TOL = 0.04            # s   an item counts as removed when at most this much of it is kept
LATE_EDGE = 0.0001          # s   packets this close above the LATE outpoint may still be delivered
SPLICE_TEST_SPAN = 1.0      # s   pictures compared after a tested H.264 splice (and in verify)
SPLICE_TEST_TAIL = 0.5      # s   the splice test starts decoding at a keyframe at least this before V
SPLICE_TEST_TRIES = 6       #     H.264 resume keyframes tried when the decode test fails
SPLICE_TEST_MAX_EXTRA = 20.0  # s   ... but never more than this after the first candidate
SPLICE_IDR_LOOKAHEAD = 6.0  # s   after a failed test, an IDR within this distance is taken directly

KIND_AR = Texts({"scene_cut": "edit.kind_scene_cut", "pause": "edit.kind_pause", "keyframe": "edit.kind_keyframe",
                 "frame": "edit.kind_frame", "start": "edit.kind_start", "end": "edit.kind_end",
                 "manual": "edit.kind_manual"})

_SUB_FMT = {"srt": "srt", "ass": "ass", "sup": "sup"}
_LANG3_RE = re.compile(r"^[a-z]{3}$")


class EditError(RuntimeError):
    """The edit failed. ``message_ar`` is shown to the user, ``detail`` goes to the log."""

    def __init__(self, message_ar: str, detail: str = ""):
        super().__init__(message_ar + (f"\n{detail}" if detail else ""))
        self.message_ar = message_ar
        self.detail = detail


# ----------------------------------------------------------------------------- small helpers

def _num(value):
    if value is None:
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if v == v and abs(v) != float("inf") else None


def _ffmpeg() -> Path:
    return config.require_ffmpeg()[0]


def _ffprobe() -> Path:
    return config.require_ffmpeg()[1]


def _span(span, frac: float) -> float:
    lo, hi = span
    return lo + (hi - lo) * max(0.0, min(1.0, frac))


# ----------------------------------------------------------------------------- ffmpeg version

_FF_VERSIONS: dict[str, dict] = {}


def _parse_ffmpeg_version(text: str) -> tuple[int | None, str]:
    """First line of ``ffmpeg -version`` -> (major version, version string).

    ``"ffmpeg version 9.0.1-essentials_build-www.gyan.dev"`` -> ``(9, "9.0.1-essentials_build-...")``;
    ``n7.1`` -> 7; dated git builds (``2024-12-08-git-...``) -> 7 from April 2024 on (FFmpeg 7.0),
    else 6; undated git builds (``N-118000-g...``) -> ``(None, ...)`` (unknown, assumed recent)."""
    line = next((ln for ln in (text or "").splitlines() if ln.strip()), "")
    m = re.search(r"version\s+(\S+)", line)
    ver = m.group(1) if m else line.strip()[:60]
    m2 = re.match(r"[nN]?(\d+)\.(\d+)", ver)
    if m2:
        return int(m2.group(1)), ver
    m3 = re.match(r"(\d{4})-(\d{2})-(\d{2})", ver)
    if m3:
        return (7 if (int(m3.group(1)), int(m3.group(2))) >= (2024, 4) else 6), ver
    return None, ver


def check_ffmpeg(ffmpeg=None) -> dict:
    """Is the ffmpeg in use new enough for lossless editing?  The mux passes its bitstream filter
    chains as files (``-/bsf:v file``), which needs FFmpeg >= 7 (an older one fails with
    "Unrecognized option" only after the paid review).  Cheap (cached per ffmpeg path); meant to be
    called by the app before a review/edit starts::

        {"ok": bool, "major": int | None, "version": str, "message_ar": str}

    Unknown versions (git master builds) are accepted."""
    try:
        ff = Path(ffmpeg) if ffmpeg else _ffmpeg()
    except (util.FFError, OSError) as exc:
        return {"ok": False, "major": None, "version": "", "detail": str(exc),
                "message_ar": tr("edit.ffmpeg_missing")}
    key = str(ff)
    if key not in _FF_VERSIONS:
        try:
            rc, out, err = util.run_text([key, "-hide_banner", "-version"], timeout=60)
        except (OSError, subprocess.SubprocessError) as exc:
            rc, out, err = 1, "", str(exc)
        major, ver = _parse_ffmpeg_version(out or err)
        if rc != 0 and not ver:
            return {"ok": False, "major": None, "version": "", "detail": err[-500:],
                    "message_ar": tr("edit.ffmpeg_broken")}
        ok = major is None or major >= MIN_FFMPEG_MAJOR
        _FF_VERSIONS[key] = {
            "ok": ok, "major": major, "version": ver,
            "message_ar": "" if ok else (tr("edit.ffmpeg_old", min=MIN_FFMPEG_MAJOR, version=ver))}
    return dict(_FF_VERSIONS[key])


# ----------------------------------------------------------------------------- source formats

_DIRECT_FORMATS = frozenset({"matroska", "webm", "mov", "mp4"})       # concat seeks + NAL access proven
# subtitle codecs Matroska takes by stream copy (others are dropped by the remux, with a note)
_MKV_SUB_COPY = frozenset({"subrip", "srt", "ass", "ssa", "webvtt", "hdmv_pgs_subtitle", "dvd_subtitle",
                           "dvb_subtitle"})
_PCM_TO_MKV = {"pcm_bluray": "pcm_s24le", "pcm_dvd": "pcm_s24le"}      # lossless PCM -> PCM


def source_support(probe) -> dict:
    """Can this source be cut, and does it first need a lossless copy into MKV?  Pure (no I/O):
    the app can call it at probe time, before the paid review::

        {"ok": bool, "needs_remux": bool, "format": str, "reason_ar": str}

    Matroska/WebM and MP4/MOV are cut directly.  AVI (no pts for B-frame / H.264 video, 1/fps
    timestamps) and MPEG-TS/M2TS (the concat demuxer cannot seek onto a keyframe; no NAL access)
    -- and any other container -- are first copied into a temporary MKV with every video/audio/
    subtitle stream (``remux_source``: stream copy, +genpts, the timeline kept with -copyts).
    That copy needs about the movie's size of free space (job folder, else the output drive)."""
    probe = probe or {}
    fmt = str(probe.get("format") or "").lower()
    names = {x.strip() for x in fmt.split(",") if x.strip()}
    v = probe.get("video") or {}
    if v.get("index") is None:
        return {"ok": False, "needs_remux": False, "format": fmt,
                "reason_ar": tr("edit.no_video_track")}
    if names & _DIRECT_FORMATS:
        return {"ok": True, "needs_remux": False, "format": fmt, "reason_ar": ""}
    if "avi" in names and nal._codec(v.get("codec")) in ("h264", "hevc"):
        # AVI stores no presentation times. With B-frames ffmpeg cannot rebuild them (+genpts gives
        # duplicate/wrong pts); without B-frames the frame-index timestamps (skipped / empty frames)
        # still move pictures in the MKV copy (seen: every picture 2 frames later, which the copy's
        # picture check rejects only after the review).  So H.264/HEVC in AVI is refused up front.
        return {"ok": False, "needs_remux": True, "format": fmt,
                "reason_ar": (tr("edit.avi_no_pts"))}
    kind = "AVI" if "avi" in names else "MPEG-TS/M2TS" if "mpegts" in names else (fmt.split(",")[0] or "?")
    return {"ok": True, "needs_remux": True, "format": fmt,
            "reason_ar": (tr("edit.remux_first", format=kind))}


def _remux_streams(probe: dict) -> tuple[list[int], list[str], list[str]]:
    """Streams of a remux in output order (absolute source indexes), extra codec arguments and
    Arabic notes about streams Matroska cannot take by stream copy."""
    v = probe["video"]
    order, extra, notes = [int(v["index"])], [], []
    if nal._codec(v.get("codec")) == "mpeg4" or str(v.get("codec")) == "mpeg4":
        extra += ["-bsf:v", "mpeg4_unpack_bframes"]        # DivX "packed B-frames" (lossless repack)
    audio = sorted(probe.get("audio") or [], key=lambda a: int(a.get("index", 0)))
    for k, a in enumerate(audio):
        order.append(int(a["index"]))
        pcm = _PCM_TO_MKV.get(str(a.get("codec") or ""))
        if pcm:
            extra += [f"-c:a:{k}", pcm]                   # Blu-ray/DVD LPCM -> plain PCM, bit-exact
    for k, s in enumerate(sorted(probe.get("subtitles") or [], key=lambda x: int(x.get("index", 0)))):
        if str(s.get("codec") or "") in _MKV_SUB_COPY:
            order.append(int(s["index"]))
        else:
            notes.append(tr("edit.sub_not_mkv", n=k + 1, codec=s.get('codec')))
    return order, extra, notes


def _pts_problems(path, count: int = 600, at: float | None = None) -> str:
    """'' when the first ``count`` video packets (and ``count`` more from ``at``) all have their own
    presentation time, else a description (missing / repeated pts: a broken timeline)."""
    problems = []
    for start in ([None] + ([at] if at else [])):
        iv = f"%+#{count}" if start is None else f"{start:.3f}%+#{count}"
        rc, out, err = util.run_text([str(_ffprobe()), "-v", "error", "-select_streams", "V:0", "-read_intervals", iv,
                                      "-show_entries", "packet=pts_time,flags", "-of", "csv=p=0", str(path)],
                                     timeout=600)
        if rc != 0:
            problems.append(f"ffprobe failed: {err.strip()[-200:]}")
            continue
        vals, missing = [], 0
        for line in out.splitlines():
            f = line.strip().split(",")
            if not f or not f[0]:
                continue
            if "D" in (f[1] if len(f) > 1 else ""):
                continue                                  # discarded pre-roll
            if f[0] == "N/A":
                missing += 1
            else:
                vals.append(round(float(f[0]), 4))
        dup = len(vals) - len(set(vals))
        if missing or dup:
            problems.append(f"{missing} packet(s) without pts, {dup} repeated pts (from {start or 0})")
    return "; ".join(problems)


def remux_source(movie, probe, out_dir, progress=None, *, progress_span=(0.0, 1.0)) -> dict:
    """Lossless copy of a source the cutter cannot cut directly (``source_support``: AVI,
    MPEG-TS/M2TS, ...) into ``out_dir/source.mkv``: the main video, every audio track and every
    subtitle track Matroska takes by stream copy (PGS included), chapters and metadata.
    ``-fflags +genpts -copyts`` keeps the source timeline, so report times, sidecar subtitles and
    keyframe times stay valid; DivX packed B-frames are unpacked and Blu-ray/DVD LPCM becomes plain
    PCM (both lossless).  The copy's video timestamps are checked (every picture its own pts).

    Returns ``{"path", "probe", "index_map" {source stream index: copy stream index}, "notes"
    [Arabic], "dir"}``.  Raises EditError (Arabic) when the copy fails or its timeline is broken,
    util.Cancelled when cancelled (the partial copy is removed)."""
    from ..media import probe as media_probe

    progress = progress or util.NullProgress()
    movie = Path(movie)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    dst = out_dir / "source.mkv"
    partial = out_dir / "source.partial.mkv"
    for p in (dst, partial):
        p.unlink(missing_ok=True)
    order, extra, notes = _remux_streams(probe)
    cmd = [str(_ffmpeg()), "-hide_banner", "-nostdin", "-y", "-v", "warning", "-progress", "pipe:1", "-nostats",
           "-fflags", "+genpts", "-copyts", "-i", str(movie)]
    for idx in order:
        cmd += ["-map", f"0:{idx}"]
    cmd += ["-map_metadata", "0", "-map_chapters", "0", "-c", "copy", *extra,
            "-max_muxing_queue_size", "100000", partial.name]
    progress.log(f"remux: {movie.name} ({probe.get('format')}) -> {dst} ({len(order)} streams)")
    try:
        rc = _run_ffmpeg(cmd, cwd=out_dir, log_path=out_dir / "remux.log", progress=progress,
                         total=float(probe.get("duration") or 0.0) or None, span=progress_span,
                         message_ar=tr("edit.remuxing"))
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    if rc != 0 or not partial.is_file() or partial.stat().st_size == 0:
        partial.unlink(missing_ok=True)
        raise EditError(tr("edit.remux_failed"), _log_tail(out_dir / "remux.log"))
    os.replace(partial, dst)
    try:
        rprobe = media_probe.probe(dst)
    except (util.FFError, OSError) as exc:
        raise EditError(tr("edit.remux_probe_failed"), str(exc)) from exc
    if not rprobe.get("video") or len(rprobe.get("audio") or []) != len(probe.get("audio") or []):
        raise EditError(tr("edit.remux_incomplete"), json.dumps({"video": rprobe.get("video"),
                        "audio": len(rprobe.get("audio") or [])})[:1000])
    bad = _pts_problems(dst, at=float(rprobe.get("start_time") or 0.0) + float(rprobe.get("duration") or 0.0) / 2)
    if bad:
        raise EditError(tr("edit.no_pts"), bad)
    # same timeline: the first pictures decode to the same pictures at the same times (Matroska
    # stores milliseconds, so a source time t is t +- 0.5 ms in the copy)
    try:
        a = decoded_pictures(movie, f"0:{int(probe['video']['index'])}", t=1.0)[:8]
        b = decoded_pictures(dst, "0:v:0", t=1.0)[:8]
    except util.FFError as exc:
        raise EditError(tr("edit.remux_probe_failed"), str(exc)) from exc
    if not a or [c for _t, c in a] != [c for _t, c in b[:len(a)]] or \
            any(abs(x[0] - y[0]) > 0.0015 for x, y in zip(a, b)):
        raise EditError(tr("edit.remux_timing_changed"), f"first pictures {a[:3]} vs {b[:3]}")
    index_map = {src: k for k, src in enumerate(order)}
    progress.log(f"remux: done, {util.human_size(dst.stat().st_size)}; streams {index_map}")
    return {"path": dst, "probe": rprobe, "index_map": index_map, "notes": notes, "dir": out_dir}


def read_packets(path, a, b, stream=None, *, timeout: float = 900) -> list[dict]:
    """Packets ffprobe reads from ``a`` to ``b`` (``-read_intervals a%b``: seek to the keyframe
    before ``a`` -- ``a=None`` reads from the file start without seeking -- and stop at the first
    packet with pts >= ``b``), in **demuxer order**, i.e. the order in which the concat demuxer
    sees them.  ``stream`` is an optional ffprobe stream specifier (all streams by default).

    Each item: ``{"stream", "pts", "dts", "dur", "pos", "size", "key", "discard"}`` (seconds,
    None when unknown).  Packets are NOT filtered by time.
    """
    start = "" if a is None else f"{max(0.0, float(a)):.6f}"        # None: from the file start, no seek
    args = [_ffprobe(), "-v", "error", "-read_intervals", f"{start}%{float(b):.6f}"]
    if stream is not None:
        args += ["-select_streams", str(stream)]
    args += ["-show_entries", "packet=stream_index,pts_time,dts_time,duration_time,pos,size,flags",
             "-of", "json", str(path)]
    rc, out, err = util.run_text(args, timeout=timeout)
    if rc != 0:
        raise util.FFError("ffprobe failed reading packets", err[-3000:])
    try:
        raw = json.loads(out or "{}").get("packets", [])
    except json.JSONDecodeError as exc:
        raise util.FFError("ffprobe returned invalid JSON", str(exc)) from exc
    res = []
    for p in raw:
        flags = p.get("flags") or ""
        pos, size = _num(p.get("pos")), _num(p.get("size"))
        res.append({"stream": int(p.get("stream_index", -1)), "pts": _num(p.get("pts_time")),
                    "dts": _num(p.get("dts_time")), "dur": _num(p.get("duration_time")),
                    "pos": int(pos) if pos is not None else None, "size": int(size) if size is not None else 0,
                    "key": "K" in flags, "discard": "D" in flags})
    return res


class _Info:
    """What resolve()/make_cut() need to know about the source video."""

    def __init__(self, movie, probe: dict):
        v = probe.get("video") or {}
        if v.get("index") is None:
            raise EditError(tr("edit.no_video"), "no video stream")
        self.movie = Path(movie)
        self.vidx = int(v["index"])
        self.vstream = str(self.vidx)
        self.codec = str(v.get("codec") or "").lower()
        self.fps = float(v.get("fps") or 0) or 24.0
        self.frame = 1.0 / self.fps
        self.start_time = float(probe.get("start_time") or 0.0)
        self.duration = float(probe.get("duration") or v.get("duration") or 0.0)
        self.end = self.start_time + self.duration
        self.audio = [int(a["index"]) for a in probe.get("audio") or [] if a.get("index") is not None]
        self._first_pts = None

    @property
    def first_pts(self) -> float:
        """pts of the first displayed video frame (MP4 edit-list pre-roll packets are skipped)."""
        if self._first_pts is None:
            pk = read_packets(self.movie, None, self.start_time + 3.0, self.vstream)
            shown = [p["pts"] for p in pk if p["pts"] is not None and not p["discard"]]
            self._first_pts = min(shown) if shown else self.start_time
        return self._first_pts


# ----------------------------------------------------------------------------- resolve

def _merge_two(a: dict, b: dict) -> dict:
    """One removal covering ``a`` and the following ``b``."""
    m = dict(a)
    if a.get("R") is None or b.get("R") is None:
        m["R"] = None
        m["r_kind"] = "end" if b.get("R") is None else a.get("r_kind")
    else:
        m["R"] = max(float(a["R"]), float(b["R"]))
        m["r_kind"] = b.get("r_kind") if float(b["R"]) >= float(a["R"]) else a.get("r_kind")
    ids = list(a.get("item_ids") or [])
    ids += [i for i in b.get("item_ids") or [] if i not in ids]
    m["item_ids"] = ids
    labels = [x for x in (a.get("label"), b.get("label")) if x]
    m["label"] = i18n.list_join(dict.fromkeys(labels))
    m["notes"] = list(a.get("notes") or []) + [n for n in b.get("notes") or [] if n not in (a.get("notes") or [])]
    note = tr("edit.merged_adjacent")
    if note not in m["notes"]:
        m["notes"].append(note)
    return m


def _normalize_removals(removals, info: _Info) -> list[dict]:
    """Validate, sort and merge overlapping / nearly touching removals.

    A removal that removes nothing (``R <= V``) is ignored -- unless it carries report items: it
    is then kept with ``R`` just after ``V`` (resolve moves it to the next keyframe), so a
    requested item is never dropped silently."""
    rems = []
    for r in removals or []:
        try:
            V = float(r["V"])
        except (KeyError, TypeError, ValueError):
            raise EditError(tr("edit.bad_removal"), f"bad removal {r!r}") from None
        R = r.get("R")
        R = None if R is None else float(R)
        notes = list(r.get("notes") or [])
        if R is not None and R >= info.end - info.frame / 2:
            R = None
        if R is not None and R <= V + info.frame / 2:
            if not r.get("item_ids"):
                continue                                 # nothing removed
            R = V + info.frame                           # -> the next keyframe after V (resolve)
            notes.append(tr("edit.extended_to_key"))
        if V >= info.end - info.frame / 2:
            continue                                     # starts after the last frame
        d = dict(r, V=V, R=R)
        d.setdefault("item_ids", [])
        d.setdefault("label", "")
        d.setdefault("v_kind", "manual")
        d.setdefault("r_kind", "end" if R is None else "manual")
        d["notes"] = notes
        rems.append(d)
    rems.sort(key=lambda d: d["V"])
    out: list[dict] = []
    for d in rems:
        if out and (out[-1]["R"] is None or d["V"] < out[-1]["R"] + MIN_KEEP):
            out[-1] = _merge_two(out[-1], d)
        else:
            out.append(d)
    return out


def _find_resume(movie, info: _Info, R: float):
    """Keyframe packet at ``R`` (or the first keyframe after it) -> (key, packets around it, moved)."""
    rpk = nal.packets(movie, R - 1.0, R + 1.0, info.vstream, need_dts=False)
    keys = [p for p in rpk if p["key"] and not p["discard"] and abs(p["pts"] - R) < 0.002]
    if keys:
        return keys[0], rpk, False
    nxt = _next_keyframe(movie, info, R - 0.002)
    if nxt is None:
        return None, [], True
    rpk = nal.packets(movie, nxt - 1.0, nxt + 1.0, info.vstream, need_dts=False)
    keys = [p for p in rpk if p["key"] and not p["discard"] and abs(p["pts"] - nxt) < 0.002]
    return (keys[0] if keys else None), rpk, True


def _concat_head(movie, info: _Info, inpoint: float, count: int = 1) -> list[dict]:
    """The first ``count`` video packets the concat demuxer delivers for a one-file ffconcat with
    ``inpoint`` -- exactly what a segment of the real ffconcat delivers after its seek:
    ``[{"pos", "pts", "dts"}]`` on the SOURCE timeline (dts None when the demuxer cannot tell)."""
    import tempfile
    with tempfile.TemporaryDirectory(prefix="ffcut_") as tmp:
        lst = Path(tmp) / "seek.ffconcat"
        lst.write_text(f"ffconcat version 1.0\nfile {util.ffconcat_quote(Path(movie))}\n"
                       f"inpoint {inpoint:.6f}\n", encoding="utf-8")
        args = [_ffprobe(), "-v", "error", "-f", "concat", "-safe", "0", "-auto_convert", "0",
                "-select_streams", info.vstream, "-read_intervals", f"%+#{int(count)}",
                "-show_entries", "packet=pts_time,dts_time,pos", "-of", "json", str(lst)]
        rc, out, err = util.run_text(args, timeout=300)
    if rc != 0:
        raise util.FFError("ffprobe failed reading the concat input", err[-2000:])
    res = []
    for p in json.loads(out or "{}").get("packets", []):
        pos, pts, dts = _num(p.get("pos")), _num(p.get("pts_time")), _num(p.get("dts_time"))
        res.append({"pos": int(pos) if pos is not None else None,
                    "pts": None if pts is None else pts + inpoint, "dts": None if dts is None else dts + inpoint})
    return res


HEAD_PACKETS = 32          # packets read after a test seek (landing check + DTS comparison)


def _seek_offset(movie, info: _Info, rk: dict) -> tuple[float, list[dict]]:
    """Smallest ``x >= 0`` such that the concat demuxer, seeking to ``inpoint = R + x``, starts
    exactly at the resume keyframe, and the first packets it then delivers.  (The MP4 demuxer
    steps back to the previous keyframe for an HEVC keyframe unless the target lies about one
    frame after it; Matroska needs x = 0.)"""
    head = _concat_head(movie, info, rk["pts"], HEAD_PACKETS)
    if head and head[0]["pos"] == rk["pos"]:
        return 0.0, head
    nxt = _next_keyframe(movie, info, rk["pts"] + 0.001)
    limit = (nxt - rk["pts"] - info.frame / 2) if nxt is not None else 2.0
    for x in (info.frame + 0.001, 2 * info.frame + 0.001, 0.25, 0.5, 1.0, 2.0):
        if x >= limit:
            break
        head = _concat_head(movie, info, rk["pts"] + x, HEAD_PACKETS)
        if head and head[0]["pos"] == rk["pos"]:
            return round(x, 6), head
    raise EditError(tr("edit.seek_failed"),
                    f"concat seek never lands on the keyframe at {rk['pts']:.3f} (pos {rk['pos']})")


def _dts_fixes(head: list[dict], rpk: list[dict]) -> list[list]:
    """Packets after the seek to R whose DTS the demuxer cannot know (Matroska stores none: the
    first frames after a seek have no DTS, and the concat layer then fills in wrong values that
    break the DTS order at the splice).  ``head`` = what the concat demuxer delivers after the
    seek (``_seek_offset``), ``rpk`` = a continuous read around R.  Returns ``[[pos, true source
    dts], ...]``; ``make_cut`` rewrites them with a ``setts`` bitstream filter."""
    truth = {p["pos"]: p["dts"] for p in rpk if p["pos"] is not None and p["dts"] is not None}
    fix = []
    for p in head:
        want = truth.get(p["pos"])
        if want is not None and (p["dts"] is None or abs(p["dts"] - want) > 0.0005):
            fix.append([p["pos"], round(want, 6)])
    return fix


def _audio_pre_resume(movie, info: _Info, rk: dict, lo: float | None) -> tuple[list[int], list[int]]:
    """Audio packets the concat demuxer may deliver after seeking to R although they belong
    before it (MP4: audio restarts at the keyframe's DTS): pts in ``[lo, dts_R - 2 ms)`` where
    ``lo`` is the early outpoint of the part before (None for a removal at the start).  Nothing
    else needs them (the part before stops at ``lo``), so they are dropped by file position.
    Returns ``(positions to drop, all audio positions in the window)``."""
    if not info.audio:
        return [], []
    dts_r = rk["dts"] if rk["dts"] is not None else rk["pts"]
    pk = read_packets(movie, rk["pts"] - 2.5, rk["pts"] + 0.5)
    audio = [p for p in pk if p["stream"] in info.audio and p["pos"] is not None and p["pts"] is not None]
    low = max(lo if lo is not None else -1e9, dts_r - 1.0)
    keep = {p["pos"] for p in audio if p["pts"] >= dts_r - DTS_GAP or (lo is not None and p["pts"] < lo - 0.0001)}
    drop = {p["pos"] for p in audio if low - 0.0001 <= p["pts"] < dts_r - DTS_GAP} - keep   # laced frames
    return sorted(drop), [p["pos"] for p in audio]


def _next_keyframe(movie, info: _Info, after: float) -> float | None:
    """pts of the first keyframe with pts >= ``after`` (searching up to 2 minutes ahead)."""
    for span in (30.0, 120.0):
        ks = [k for k in nal.keyframes(movie, after, min(info.end, after + span), info.codec, info.vstream)
              if k["pts"] >= after]
        if ks:
            return ks[0]["pts"]
        if after + span >= info.end:
            break
    return None


def _v_side(movie, info: _Info, V_req: float, rk: dict | None) -> dict | None:
    """Early outpoint, LATE outpoint and drop list at the cut point V (see the module docstring).

    Returns None when no frame lies at/after V, or ``{"conflict": True}`` when the resume
    keyframe ``rk`` is too close to V for a LATE outpoint (the caller then takes a later R).
    """
    bound = bound_a = None
    if rk is not None:
        dts_r = rk["dts"] if rk["dts"] is not None else rk["pts"]
        bound, bound_a = dts_r - EPS_V, dts_r - DTS_GAP
    audio_set = set(info.audio)
    hi = V_req + 3.0
    for _attempt in range(4):
        pk = read_packets(movie, V_req - 4.0, hi)
        video = [p for p in pk if p["stream"] == info.vidx and p["pos"] is not None]
        vpk = [p for p in video if p["pts"] is not None and p["dts"] is not None]
        after = [p for p in vpk if p["pts"] >= V_req - EPS_V]
        if not after:
            return None
        V = min(p["pts"] for p in after)
        m = min(p["dts"] for p in after)
        outp = round(m - EPS_V, 4)
        # LATE outpoint: every video packet decoded before m must reach the demuxer before any
        # packet (any stream) with dts >= late ends the file.
        last_need = max((k for k, p in enumerate(pk) if p["stream"] == info.vidx and p["dts"] is not None
                         and p["dts"] < m - 0.0001), default=None)
        t1 = max((p["dts"] for p in pk[:last_need + 1] if p["dts"] is not None), default=m) \
            if last_need is not None else m
        late = max(V + LATE, t1 + 0.001)
        if bound is not None and late > bound:
            if t1 + 0.001 > bound:
                return {"conflict": True}
            late = bound
        late = round(late, 6)
        # Audio outpoint: normally the early one (reference).  When the file stores audio after
        # video of the same time (coarse MP4 interleaving) the early outpoint would end the file
        # before all audio up to outp is read: then the audio input gets a later outpoint and the
        # extra audio it delivers (pts in [outp, late_a): removed audio nobody needs) is dropped
        # by position -- never a position shared with a needed packet (Matroska lacing).
        last_need_a = max((k for k, p in enumerate(pk) if p["stream"] in audio_set and p["dts"] is not None
                           and p["dts"] < outp), default=None)
        late_a = outp
        if last_need_a is not None:
            late_a = max(outp, max(p["dts"] for p in pk[:last_need_a + 1] if p["dts"] is not None) + 0.001)
        if bound_a is not None:
            late_a = max(outp, min(late_a, bound_a))
        late_a = round(late_a, 6)
        if max(late, late_a) > hi - 1.5:    # make sure the window holds everything up to the outpoints
            hi = max(late, late_a) + 2.5
            continue
        # The concat demuxer delivers a packet while its EXACT dts is below the outpoint: a packet
        # whose 6-decimal dts equals the (6-decimal) LATE outpoint may lie a hair below it and is
        # then delivered -- it is removed content (R's dts is >= late + 0.5 ms), so drop it too.
        drop = [p for p in vpk if m - 0.0001 <= p["dts"] < late + LATE_EDGE]
        lost = sorted(round(p["pts"], 3) for p in drop if p["pts"] < V - EPS_V)
        apk = [p for p in pk if p["stream"] in audio_set and p["dts"] is not None and p["pos"] is not None]
        need_a = {p["pos"] for p in apk if p["dts"] < outp or (bound_a is not None and p["dts"] >= bound_a)}
        a_extra = sorted({p["pos"] for p in apk if outp <= p["dts"] < late_a + LATE_EDGE} - need_a)
        # what the audio input will deliver: it stops at the first packet with dts >= its outpoint
        stop = next((k for k, p in enumerate(pk) if p["dts"] is not None and p["dts"] >= late_a), len(pk))
        short = 0.0
        for a in info.audio:
            want = [p for p in pk if p["stream"] == a and p["dts"] is not None and p["dts"] < outp]
            if not want:
                continue
            got = [p for p in pk[:stop] if p["stream"] == a and p["dts"] is not None and p["dts"] < outp]
            w_end = max(p["pts"] + (p["dur"] or 0.0) for p in want)
            g_end = max(p["pts"] + (p["dur"] or 0.0) for p in got) if got else min(p["pts"] for p in want)
            short = max(short, w_end - g_end)
        return {"conflict": False, "V": V, "m": m, "outp": outp, "late": late, "late_a": late_a,
                "drop_pos": sorted(p["pos"] for p in drop), "lost": lost,
                "all_pos": sorted({p["pos"] for p in video}), "audio_short": round(short, 3),
                "a_extra": a_extra, "a_all": sorted({p["pos"] for p in apk})}
    raise EditError(tr("edit.packets_failed"), f"packet window did not converge at V={V_req:.3f}")


def _resolve_one(movie, info: _Info, rem: dict, *, test_splices: bool = True, progress=None) -> dict:
    """Exact cut data of one removal (see ``resolve``); ``{}`` when nothing can be removed (no
    frame at/after V).  H.264 resume points that are not IDR are proven by a decode test
    (``_splice_test``) and moved to a later keyframe when the pictures after the splice would not
    be the source pictures."""
    log = progress.log if progress is not None else (lambda _m: None)
    notes = list(rem.get("notes") or [])
    V_req = float(rem["V"])
    R = rem.get("R")
    start = V_req <= info.first_pts + EPS_V
    rk, rpk, r_moved = None, [], False
    if R is not None:
        rk, rpk, r_moved = _find_resume(movie, info, float(R))
        if rk is None:
            notes.append(tr("edit.no_key_after_end"))
        elif r_moved:
            notes.append(tr("edit.resume_moved_key", time=util.hms_ms(rk['pts'])))
    conflicts = 0
    failed: list[dict] = []                 # candidates whose splice decode test failed
    while True:
        if progress is not None:
            progress.check_cancel()
        vs = None
        if not start:
            vs = _v_side(movie, info, V_req, rk)
            if vs is None:
                return {}                                 # nothing to remove (after the last frame)
            if vs["conflict"]:
                conflicts += 1
                if conflicts > MAX_R_ADVANCE:
                    raise EditError(tr("edit.no_resume_point"),
                                    f"LATE outpoint conflict at V={V_req:.3f}")
                nxt = _next_keyframe(movie, info, rk["pts"] + 0.001)
                r_moved = True
                if nxt is None:
                    rk, rpk = None, []
                    notes.append(tr("edit.resume_too_close_end"))
                    continue
                rk, rpk, _m = _find_resume(movie, info, nxt)
                notes.append(tr("edit.resume_too_close_next", time=util.hms_ms(nxt)))
                continue
        cand = _assemble(movie, info, rem, list(notes), start, vs, rk, rpk, r_moved)
        if failed and cand.get("R") is not None:
            cand["notes"].append(tr("edit.resume_moved", new=util.hms_ms(cand['R']), old=util.hms_ms(failed[0]['R'])))
        if not (test_splices and _needs_splice_test(info, cand)):
            return cand
        verdict = _splice_test(movie, info, cand, progress=progress)
        cand["splice_test"] = verdict
        log(f"splice test at R={cand['R']:.3f} ({cand['re_type']}) after V={cand['V']:.3f}: "
            f"{'ok' if verdict['ok'] else 'not proven' if verdict['ok'] is None else 'FAILED'} ({verdict['detail']})")
        if verdict["ok"] is not False:
            return cand
        if failed:
            cand["notes"].pop()                       # (the move note above; this one failed too)
        failed.append(cand)
        nxt = _next_resume_candidate(movie, info, cand["R"])
        if (len(failed) >= SPLICE_TEST_TRIES or nxt is None
                or nxt - failed[0]["R"] > SPLICE_TEST_MAX_EXTRA):
            break
        rk, rpk, _m = _find_resume(movie, info, nxt)
        r_moved = True
        if rk is None:
            break
    # no clean resume point nearby: keep the first candidate (least film removed) and say so
    best = failed[0]
    best["notes"].append(tr("edit.glitch_possible", time=util.hms_ms(best['R'])))
    best["splice_warning"] = True
    return best


def _assemble(movie, info: _Info, rem: dict, notes: list, start: bool, vs: dict | None, rk: dict | None,
              rpk: list, r_moved: bool) -> dict:
    """The resolved removal for cut side ``vs`` (None at the start) and resume keyframe ``rk``."""
    res = {k: v for k, v in rem.items() if k not in ("splice_test", "splice_warning")}
    V_req = float(rem["V"])
    res["V_req"], res["R_req"] = V_req, rem.get("R")
    res.update(start=start, end=rk is None, notes=notes)
    drop, all_pos, a_drop, a_all = [], [], [], []
    if start:
        res.update(V=info.first_pts, m=None, outp=None, late=None, late_a=None, lost=[], audio_short=0.0)
        res["v_kind"] = "start"
    else:
        res.update(V=vs["V"], m=vs["m"], outp=vs["outp"], late=vs["late"], late_a=vs["late_a"],
                   lost=vs["lost"], audio_short=vs["audio_short"])
        drop += vs["drop_pos"]
        all_pos += vs["all_pos"]
        a_drop += vs["a_extra"]
        a_all += vs["a_all"]
        if vs["lost"]:
            res["notes"].append(tr("edit.frames_lost", n=len(vs['lost']), sec=format(len(vs['lost']) / info.fps, '.2f')))
        if vs["audio_short"] > 0.1:
            res["notes"].append(tr("edit.audio_short", sec=format(vs['audio_short'], '.2f')))
    if rk is None:
        res.update(R=None, re_pts=None, re_dts=None, re_delta=None, re_type=None, re_pos=None, re_size=None,
                   leading=0, seek_x=0.0, r_kind="end")
    else:
        rdts = rk["dts"]
        lead = [p for p in rpk if p["pts"] is not None and p["pos"] is not None
                and p["pts"] < rk["pts"] - EPS_V
                and ((p["dts"] is not None and rdts is not None and p["dts"] > rdts + 0.0001)
                     or (rdts is None and p["pos"] > rk["pos"]))]
        drop += [p["pos"] for p in lead]
        all_pos += [p["pos"] for p in rpk if p["pos"] is not None]
        pre_drop, pre_all = _audio_pre_resume(movie, info, rk, None if start else res["outp"])
        a_drop += pre_drop
        a_all += pre_all
        x, head = _seek_offset(movie, info, rk)
        res.update(R=rk["pts"], re_pts=rk["pts"], re_dts=rdts,
                   re_delta=round(rk["pts"] - rdts, 3) if rdts is not None else 0.0,
                   re_type=nal.slice_type(movie, rk, info.codec), re_pos=rk["pos"], re_size=rk["size"],
                   leading=len(lead), seek_x=x, dts_fix=_dts_fixes(head, rpk))
        if r_moved:
            res["r_kind"] = "keyframe"
    res["extra_pos"] = sorted(set(drop))
    res["drop_ranges"] = [list(r) for r in drop_ranges(res["extra_pos"], all_pos)]
    res["audio_drop_pos"] = sorted(set(a_drop))
    res["audio_drop_ranges"] = [list(r) for r in drop_ranges(res["audio_drop_pos"], a_all)]
    return res


# ----------------------------------------------------------------------------- H.264 splice test

_SHOWINFO_RE = re.compile(r"\bn:\s*\d+\s.*?\bpts_time:\s*(-?[0-9.]+(?:e[-+]?\d+)?).*?\bchecksum:\s*([0-9A-Fa-f]+)")


def decoded_pictures(path, vmap: str, *, ss: float | None = None, t: float | None = None,
                     timeout: float = 900) -> list[tuple[float, str]]:
    """``(pts, checksum)`` of every picture the decoder outputs, in output order (showinfo,
    ``-fps_mode passthrough``, ``-copyts``: pts on the file's own timeline).  ``ss`` is an input
    seek relative to the file's start time (frames before it are discarded), ``t`` an input
    duration.  Raises util.FFError when ffmpeg fails without decoding anything."""
    args = [str(_ffmpeg()), "-hide_banner", "-nostdin", "-v", "info"]
    if ss is not None:
        args += ["-ss", f"{max(0.0, ss):.6f}"]
    if t is not None:
        args += ["-t", f"{max(0.05, t):.6f}"]
    args += ["-copyts", "-i", str(path), "-map", vmap, "-an", "-sn", "-dn", "-vf", "showinfo",
             "-fps_mode", "passthrough", "-f", "null", "-"]
    rc, _out, err = util.run_text(args, timeout=timeout)
    pics = []
    for line in err.splitlines():
        if "showinfo" not in line:
            continue
        m = _SHOWINFO_RE.search(line)
        if m:
            pics.append((float(m.group(1)), m.group(2).upper()))
    if rc != 0 and not pics:
        raise util.FFError("decoding failed", err[-2000:])
    return pics


def compare_pictures(got: list, ref: list, S: float, R: float, span: float = SPLICE_TEST_SPAN) -> tuple[bool, str]:
    """Pictures of an output after a splice (``got``: output order, output timeline; the splice at
    ``S``) against the source pictures after the resume keyframe (``ref``: source timeline, R at
    ``R``).  True when the first ``span`` seconds are the same pictures at the same times and the
    output's picture times never go back around the splice."""
    ref_after = [(t, c) for t, c in ref if R - 0.001 <= t < R + span - 0.0005]
    if not ref_after:
        return False, "no source picture after the resume point"
    win = [t for t, _c in got if S - 1.0 <= t <= S + span]
    back = [round(b, 3) for a, b in zip(win, win[1:]) if b <= a + 1e-6]
    after = [(t, c) for t, c in got if t >= S - 0.001][:len(ref_after)]
    if len(after) < len(ref_after):
        return False, f"only {len(after)} of {len(ref_after)} pictures after the splice"
    for k, ((ta, ca), (tr_, cr)) in enumerate(zip(after, ref_after)):
        if ca != cr:
            return False, f"picture {k + 1} after the splice differs (output {ta:.3f} {ca} vs source {tr_:.3f} {cr})"
        if abs((ta - S) - (tr_ - R)) > 0.0025:
            return False, f"picture {k + 1} after the splice at {ta - S:+.3f}s instead of {tr_ - R:+.3f}s"
    if back:
        return False, f"picture times go back around the splice at {back[:3]}"
    return True, f"{len(ref_after)} pictures identical"


def _needs_splice_test(info: _Info, res: dict) -> bool:
    """H.264 splices onto a keyframe that is not an IDR (recovery point / open GOP): the decoder
    keeps its frame_num/POC state across the cut and may show wrong or old pictures."""
    return (nal._codec(info.codec) == "h264" and not res.get("start") and res.get("R") is not None
            and res.get("re_type") != "IDR")


def _next_resume_candidate(movie, info: _Info, after: float) -> float | None:
    """Next resume keyframe to try after ``after``: an IDR within SPLICE_IDR_LOOKAHEAD seconds is
    taken directly (always clean), else simply the next keyframe."""
    try:
        ks = [k for k in nal.keyframes(movie, after + 0.001, min(info.end, after + SPLICE_IDR_LOOKAHEAD),
                                       info.codec, info.vstream) if k["pts"] > after + 0.001]
    except util.FFError:
        ks = []
    if ks:
        idr = [k for k in ks if k["type"] == "IDR"]
        return (idr[0] if idr else ks[0])["pts"]
    return _next_keyframe(movie, info, after + 0.002)


def _last_keyframe_before(movie, info: _Info, t: float) -> float | None:
    for span in (30.0, 120.0):
        try:
            ks = [k for k in nal.keyframes(movie, max(info.start_time, t - span), t, info.codec, info.vstream)
                  if k["pts"] <= t]
        except util.FFError:
            ks = []
        if ks:
            return ks[-1]["pts"]
    return None


def _splice_test(movie, info: _Info, res: dict, *, progress=None) -> dict:
    """Mux ``[K .. V)`` + ``[R .. R + 1.5 s]`` exactly like the real output (same ffconcat seeks,
    drop list and DTS fixes, video only) into a small MKV, decode it continuously and compare the
    pictures after the splice with the source decoded fresh from R (``compare_pictures``).
    K = the last keyframe at least SPLICE_TEST_TAIL before V (the decoder state at the splice is
    built from the pictures before it, as in the real output).

    Returns ``{"ok": True|False|None (test could not run), "detail": str}``."""
    V, R = float(res["V"]), float(res["R"])
    try:
        K = _last_keyframe_before(movie, info, V - SPLICE_TEST_TAIL)
        rems = []
        if K is not None and K > info.first_pts + EPS_V:
            tail = _resolve_one(movie, info, {"V": info.first_pts, "R": K}, test_splices=False)
            if tail and tail.get("R") is not None:
                rems.append(tail)
        rems.append(res)
        segs = build_plan(rems, info.duration, start_time=info.start_time)
        seg_r = segs[-1]
        limit = seg_r["S"] - segs[0]["S"] + SPLICE_TEST_SPAN + 0.5
        with tempfile.TemporaryDirectory(prefix="ffsplice_") as tmp:
            work = Path(tmp)
            write_ffconcat(segs, movie, work / "t.ffconcat", late=True)
            vexpr, _n = drop_filter(rems)
            fexpr, _n = dts_filter(rems, segs)
            expr = ",".join(x for x in (vexpr, fexpr) if x)
            cmd = [str(_ffmpeg()), "-hide_banner", "-nostdin", "-y", "-v", "error", "-copyts",
                   "-f", "concat", "-safe", "0", "-auto_convert", "0", "-i", "t.ffconcat",
                   "-map", f"0:{info.vidx}", "-c", "copy"]
            if expr:
                (work / "t.bsf").write_text(expr, encoding="utf-8")
                cmd += ["-/bsf:v", "t.bsf"]
            cmd += ["-t", f"{limit:.3f}", "-max_muxing_queue_size", "100000", "t.mkv"]
            rc, _o, err = util.run_text(cmd, cwd=work, timeout=1800)
            if rc != 0 or not (work / "t.mkv").is_file():
                return {"ok": None, "detail": f"test mux failed: {err.strip()[-300:]}"}
            if progress is not None:
                progress.check_cancel()
            shift = detect_shift(work / "t.mkv", movie, segs, {"video": {"index": info.vidx}})
            got = decoded_pictures(work / "t.mkv", "0:v:0")
        S = seg_r["S"] + shift
        ref = decoded_pictures(movie, f"0:{info.vidx}", ss=R - info.start_time - 0.0005,
                               t=SPLICE_TEST_SPAN + 0.4)
        ok, detail = compare_pictures(got, ref, S, R)
        return {"ok": ok, "detail": detail}
    except (util.FFError, OSError, ValueError, EditError) as exc:
        return {"ok": None, "detail": f"test failed to run: {exc}"[:400]}


def resolve(movie, probe, removals, progress=None, *, progress_span=None, test_splices: bool = True,
            skipped: list | None = None) -> list[dict]:
    """Turn removals (``V`` = first removed frame, ``R`` = resume keyframe or None) into exact cut
    data, as the reference ``resolve``.  Adds to every removal:

    ``V`` (snapped to the first removed frame), ``outp`` (early outpoint), ``m``, ``late`` (video
    outpoint), ``re_pts``/``re_dts``/``re_delta``/``re_type``/``re_pos``/``re_size`` (resume
    keyframe; ``re_type`` IDR/CRA/BLA/I/?), ``extra_pos`` (file positions of the video packets to
    drop), ``drop_ranges``, ``lost`` (frames before V that cannot be shown), ``leading`` (number of
    dropped leading pictures), ``audio_short``, ``start``/``end`` flags and Arabic ``notes``.

    Removals are sorted; overlapping ones (or ones leaving less than 0.5 s between them) are
    merged.  ``R`` that is not a keyframe moves to the next keyframe; ``R`` too close to V for
    the LATE outpoint moves to a later keyframe.  A removal at the very start (V at the first
    frame) gets ``start=True``; one reaching the end (``R=None``) gets ``end=True``.
    H.264 resume points that are not IDR are proven by a decode test (``test_splices``) and moved
    to a later keyframe when needed (``splice_test``, ``splice_warning`` when nothing clean was found).
    ``progress_span=(lo, hi)`` moves the progress bar while resolving.  Removals that cannot cut
    anything (no frame at/after V) are logged and appended to ``skipped`` when a list is given.
    """
    progress = progress or util.NullProgress()
    info = _Info(movie, probe)
    rems = _normalize_removals(removals, info)
    out: list[dict] = []
    k = 0
    while k < len(rems):
        progress.check_cancel()
        msg = tr("edit.resolving", done=k + 1, total=len(rems))
        if progress_span:
            progress.set(fraction=_span(progress_span, k / max(1, len(rems))), message_ar=msg)
        else:
            progress.set(message_ar=msg)
        r = _resolve_one(movie, info, rems[k], test_splices=test_splices, progress=progress)
        if not r:
            progress.log(f"cut skipped: no frame at/after V={rems[k]['V']:.3f} "
                         f"(items {rems[k].get('item_ids') or '-'})")
            if skipped is not None:
                skipped.append(rems[k])
            k += 1
            continue
        if out and (out[-1]["R"] is None or r["V"] < out[-1]["R"] + MIN_KEEP):
            # the previous resume point moved past this removal: merge and resolve again
            merged = _merge_two(dict(out[-1], V=out[-1]["V_req"], R=out[-1]["R"]), rems[k])
            out.pop()
            rems[k] = merged
            continue
        out.append(r)
        progress.log(f"cut {len(out)}: V={r['V']:.3f} R={r['R'] if r['R'] is None else round(r['R'], 3)} "
                     f"({r.get('re_type')}) outp={r['outp']} late={r['late']} drop={len(r['extra_pos'])} "
                     f"lost={len(r['lost'])} lead={r['leading']}")
        if r["R"] is None:
            break
        k += 1
    return out


# ----------------------------------------------------------------------------- plan

def build_plan(resolved, duration, *, start_time: float = 0.0) -> list[dict]:
    """Kept segments of the output, as the reference ``build_plan``::

        {"inp", "outp", "vis_end", "late", "in_delta", "in_type", "S", "D", "splice", "after", "before"}

    ``inp`` = source time where the segment starts (resume keyframe R; None = start of the file),
    ``outp`` = early outpoint, ``vis_end`` = V (first removed frame after the segment; None when
    the segment runs to the end), ``late`` = video outpoint, ``in_delta``/``in_type`` of the resume
    keyframe, ``S`` = output start, ``D`` = output duration (None for an open last segment),
    ``splice`` = the segment starts at a resume keyframe, ``after``/``before`` = index in
    ``resolved`` of the removal before / after the segment.

    Seek compensation: a resume keyframe whose concat seek needs ``inpoint = R + x``
    (``resolved[...]["seek_x"]``) gets ``seek = R + x``; the concat demuxer then shows R at its
    file start time minus ``x``, so the ffconcat ``duration`` written is ``Dc = D + x_next - x``
    (and a plan that starts at a resume keyframe starts at ``S = -x``).  ``S``/``D`` stay the
    true timeline: a source time t of segment i is shown at ``t - inp + S`` (retime.mapped).
    """
    start_time = float(start_time or 0.0)
    segs: list[dict] = []
    cur = {"inp": start_time if start_time else None, "in_delta": None, "in_type": None, "splice": False,
           "after": None, "x": 0.0}
    for j, r in enumerate(resolved):
        nxt_cur = None if r.get("R") is None else {
            "inp": r["re_pts"], "in_delta": r["re_delta"], "in_type": r["re_type"], "splice": True,
            "after": j, "x": float(r.get("seek_x") or 0.0)}
        if r.get("start"):
            if nxt_cur is None:
                raise EditError(tr("edit.cannot_remove_all"), "a removal covers the whole movie")
            cur = nxt_cur
            continue
        segs.append({"inp": cur["inp"], "outp": r["outp"], "vis_end": r["V"], "late": r.get("late"),
                     "late_a": r.get("late_a"), "in_delta": cur["in_delta"], "in_type": cur["in_type"],
                     "splice": cur["splice"], "after": cur["after"], "before": j, "x": cur["x"]})
        cur = nxt_cur
        if cur is None:
            break
    if cur is not None:
        segs.append({"inp": cur["inp"], "outp": None, "vis_end": None, "late": None, "late_a": None,
                     "in_delta": cur["in_delta"], "in_type": cur["in_type"], "splice": cur["splice"],
                     "after": cur["after"], "before": None, "x": cur["x"]})
    if not segs:
        raise EditError(tr("edit.cannot_remove_all"), "nothing is kept")
    S = -segs[0]["x"] if segs[0]["splice"] else 0.0
    for i, s in enumerate(segs):
        s["S"] = round(S, 6)
        s["seek"] = round(s["inp"] + s["x"], 6) if s["splice"] else None
        nxt = segs[i + 1] if i + 1 < len(segs) else None
        if s["outp"] is not None:
            gap = (nxt["in_delta"] + DTS_GAP) if nxt is not None and nxt["in_delta"] is not None else 0.0
            s["D"] = round(s["outp"] - (s["inp"] or 0.0) + gap, 6)
            s["Dc"] = round(s["D"] + (nxt["x"] if nxt is not None else 0.0) - s["x"], 6)
            S += s["D"]
        else:
            s["D"] = s["Dc"] = None
    total = plan_duration(segs, start_time + float(duration or 0.0))
    for s in segs:
        if s["D"] is None:
            s["D_open"] = round(total - s["S"], 6)
    return segs


def plan_duration(segs: list[dict], source_end: float) -> float:
    """Output duration of the plan: start of the last segment + its visible length."""
    last = segs[-1]
    end = last["vis_end"] if last["vis_end"] is not None else source_end
    return round(last["S"] + (end - (last["inp"] or 0.0)), 6)


def _item_label(it: dict) -> str:
    return str(it.get("title_ar") or it.get("label") or it.get("id") or "").strip()


def coverage(items, resolved, *, tol: float = COVER_TOL) -> tuple[list[dict], list[str]]:
    """How much of every report item (with an ``id``) the removals actually cut cover (every
    requested item must really be removed).

    Removed source time = ``[V, R)`` of every resolved removal (``V`` = first removed frame, ``R`` =
    first kept frame; a removal at the start covers everything before R, one without R everything
    from V on).  Returns ``(coverage, uncovered ids)`` with one entry per item::

        {"id", "label", "start", "end", "removed_s", "kept_s", "covered": kept_s <= tol}

    (``tol`` = 0.04 s: at most about one frame kept at the edges)."""
    spans = []
    for r in resolved or []:
        a = float("-inf") if r.get("start") else float(r["V"])
        b = float("inf") if r.get("R") is None else float(r["R"])
        if b > a:
            spans.append((a, b))
    spans.sort()
    merged: list[list[float]] = []
    for a, b in spans:
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    cov, uncovered = [], []
    for it in items or []:
        if not isinstance(it, dict) or not it.get("id"):
            continue
        try:
            s, e = float(it["start"]), float(it["end"])
        except (KeyError, TypeError, ValueError):
            continue
        e = max(e, s)
        removed = sum(max(0.0, min(e, b) - max(s, a)) for a, b in merged)
        kept = max(0.0, (e - s) - removed)
        ok = kept <= tol + 1e-9
        cov.append({"id": str(it["id"]), "label": _item_label(it), "start": round(s, 3), "end": round(e, 3),
                    "removed_s": round(removed, 3), "kept_s": round(kept, 3), "covered": ok})
        if not ok:
            uncovered.append(str(it["id"]))
    return cov, uncovered


def _repair_removals(items, uncovered: list[str], info: _Info) -> list[dict]:
    """Extra removals around items that the planned cuts do not cover: from the frame shown at the
    item start to the first keyframe at/after its end (resolve snaps both)."""
    out = []
    for it in items or []:
        if str(it.get("id")) not in uncovered:
            continue
        s, e = float(it["start"]), float(it["end"])
        V = max(info.start_time, s - info.frame + 0.001)      # resolve snaps V to the frame shown at s
        R = None if e >= info.end - info.frame / 2 else e
        out.append({"V": V, "R": R, "item_ids": [str(it["id"])], "label": _item_label(it),
                    "v_kind": "frame", "r_kind": "keyframe" if R is not None else "end",
                    "notes": [tr("edit.cut_redone")]})
    return out


def write_ffconcat(segs: list[dict], movie, path, *, late: bool = False) -> Path:
    """ffconcat file of the plan.  ``late=True`` writes the video file (outpoint ``late``),
    otherwise the audio file (early outpoint, or ``late_a`` when the interleaving needs it).  The first segment's inpoint is omitted when it
    starts at the beginning of the file; the last segment has no outpoint when it runs to the end."""
    lines = ["ffconcat version 1.0"]
    for s in segs:
        lines.append("file " + util.ffconcat_quote(Path(movie)))
        if s.get("splice") and s["inp"] is not None:
            seek = s.get("seek") if s.get("seek") is not None else s["inp"]
            lines.append(f"inpoint {seek:.6f}")
        if s["outp"] is not None:
            if late:
                op = s.get("late") if s.get("late") is not None else s["vis_end"] + LATE
            else:
                op = s.get("late_a") if s.get("late_a") is not None else s["outp"]
            lines.append(f"outpoint {op:.6f}")
            lines.append(f"duration {(s.get('Dc') if s.get('Dc') is not None else s['D']):.6f}")
    path = Path(path)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def drop_ranges(drop_pos, all_pos) -> list[tuple[int, int]]:
    """Group file positions to drop into ranges: consecutive positions belong to one range only
    when no other (kept) video packet lies between them (``all_pos`` = every video packet
    position near the cut)."""
    drop = set(int(p) for p in drop_pos)
    ranges, run = [], None
    for pos in sorted(drop | set(int(p) for p in all_pos)):
        if pos in drop:
            run = [pos, pos] if run is None else [run[0], pos]
        elif run is not None:
            ranges.append((run[0], run[1]))
            run = None
    if run is not None:
        ranges.append((run[0], run[1]))
    return ranges


def drop_filter(resolved, kind: str = "video", extra_ranges=()) -> tuple[str, int]:
    """``-bsf:v`` (``kind="video"``) or ``-bsf:a`` (``kind="audio"``) value dropping every planned
    packet: chained ``noise=drop=between(pos\\,A\\,B)+...`` filters (12 ranges each), plus
    ``extra_ranges``.  Returns ``(expr or "", number of planned packets)``."""
    key_r, key_p = ("drop_ranges", "extra_pos") if kind == "video" else ("audio_drop_ranges", "audio_drop_pos")
    rngs = sorted({tuple(r) for rem in resolved for r in rem.get(key_r) or []}
                  | {tuple(r) for r in extra_ranges or []})
    c = "\\,"
    parts = []
    for k in range(0, len(rngs), MAX_RANGES):
        terms = "+".join(f"between(pos{c}{a}{c}{b})" for a, b in rngs[k:k + MAX_RANGES])
        parts.append("noise=drop=" + terms)
    return ",".join(parts), sum(len(rem.get(key_p) or []) for rem in resolved)


def dts_filter(resolved, segs: list[dict]) -> tuple[str, int]:
    """Chained ``setts`` filters giving the packets listed in ``dts_fix`` (see ``_dts_fixes``) their
    true DTS on the output timeline (``dts - inp + S`` of the segment they start; the expression
    converts seconds with the filter's own time base ``TB``).  ``("", 0)`` when nothing to fix."""
    items = []
    for s in segs:
        if not s.get("splice") or s.get("after") is None:
            continue
        for pos, dts in resolved[s["after"]].get("dts_fix") or []:
            items.append((int(pos), round(dts - s["inp"] + s["S"], 6)))
    c = "\\,"
    parts = []
    for k in range(0, len(items), MAX_RANGES):
        expr = "DTS"
        for pos, t in reversed(items[k:k + MAX_RANGES]):
            expr = f"if(eq(POS{c}{pos}){c}floor({t:.6f}/TB+0.5){c}{expr})"
        parts.append("setts=pts=PTS:dts=" + expr)      # pts=PTS: without it setts copies DTS into PTS
    return ",".join(parts), len(items)


# ----------------------------------------------------------------------------- shift / patch

def _first_keys(path, stream, count: int = 60) -> list[dict]:
    args = [_ffprobe(), "-v", "error", "-select_streams", str(stream), "-read_intervals", f"%+#{int(count)}",
            "-show_entries", "packet=pts_time,size,flags", "-of", "json", str(path)]
    rc, out, err = util.run_text(args, timeout=300)
    if rc != 0:
        raise util.FFError("ffprobe failed reading packets", err[-3000:])
    res = []
    for p in json.loads(out or "{}").get("packets", []):
        t = _num(p.get("pts_time"))
        if t is not None and "K" in (p.get("flags") or ""):
            res.append({"pts": t, "size": int(_num(p.get("size")) or 0)})
    res.sort(key=lambda k: k["pts"])
    return res


def detect_shift(out_path, movie, segs: list[dict], probe: dict) -> float:
    """Global timestamp shift of the output: first keyframe pts of the output minus the planned
    output time of that keyframe (reference ``detect_shift``).  When the plan starts at the
    beginning of the source, the planned time is the source's first keyframe (MP4 edit-list
    pre-roll included, as the muxer keeps it); when it starts at a resume keyframe R, it is 0."""
    out_keys = _first_keys(out_path, "V:0")
    if not out_keys:
        raise EditError(tr("edit.output_no_keyframes"), "no keyframe in the output")
    first = out_keys[0]
    seg0 = segs[0]
    vstream = str((probe.get("video") or {}).get("index", 0))
    if seg0.get("splice"):
        planned = seg0["S"]
    else:
        src = _first_keys(movie, vstream)
        if not src:
            return round(first["pts"], 3)
        same = [k for k in src if k["size"] == first["size"]]
        ref = same[0] if same else src[0]
        planned = ref["pts"] - (seg0["inp"] or 0.0) + seg0["S"]
    return round(first["pts"] - planned, 3)


def patch_splices(out_path, segs: list[dict], shift: float, codec: str, *, packet_list=None) -> list[dict]:
    """CRA -> BLA_W_LP at every segment that resumes on an HEVC CRA (output time ``S + shift``),
    base layer and Dolby Vision EL (media/nal.patch_cra_to_bla validates every target first and
    writes nothing on any problem).  Returns its reports; [] when nothing needs patching."""
    if nal._codec(codec) != "hevc":
        return []
    targets = [round(s["S"] + shift, 6) for s in segs if s.get("splice") and s.get("in_type") == "CRA"]
    if not targets:
        return []
    return nal.patch_cra_to_bla(out_path, targets, "hevc", packet_list=packet_list)


# ----------------------------------------------------------------------------- subtitles

def _lang3(code) -> str:
    c = str(code or "").strip().lower()
    if not c:
        return "und"
    try:
        from ..subs import sidecar
        n = sidecar.norm_lang(c)
        if n != "und":
            return n
    except Exception:  # noqa: BLE001 - optional helper
        pass
    return c if _LANG3_RE.match(c) else "und"


def _lang2(code) -> str:
    """ISO 639-1 code for file names ('ara' -> 'ar'); the 3-letter code when there is none."""
    c3 = _lang3(code)
    try:
        from ..subs import sidecar
        c2 = sidecar.lang_info(c3)["code2"]
    except Exception:  # noqa: BLE001
        c2 = ""
    if c2:
        return c2
    raw = str(code or "").strip().lower()
    return raw if re.fullmatch(r"[a-z]{2,3}", raw) else (c3 if c3 != "und" else "und")


def _is_rtl(code) -> bool:
    return _lang2(code) in util.RTL_LANGS


def _norm_jobs(subtitle_jobs) -> tuple[dict, dict]:
    """subtitle_jobs -> ({index: override dict}, {index: {"srt"/"ass"/"sup": Path}})."""
    overrides, files = {}, {}
    if subtitle_jobs is None:
        return overrides, files
    if isinstance(subtitle_jobs, dict):
        src = getattr(subtitle_jobs, "files", None) or subtitle_jobs
        for k, v in src.items():
            try:
                idx = int(k)
            except (TypeError, ValueError):
                continue
            if isinstance(v, dict):
                files[idx] = {kk: Path(vv) for kk, vv in v.items() if kk in ("srt", "ass", "sup") and vv}
            elif v:
                p = Path(v)
                files[idx] = {p.suffix.lower().lstrip("."): p}
        return overrides, files
    for job in subtitle_jobs:
        try:
            idx = int(job["index"])
        except (KeyError, TypeError, ValueError):
            continue
        overrides[idx] = dict(job)
        kinds = {kk: Path(job[kk]) for kk in ("srt", "ass", "sup") if job.get(kk)}
        if job.get("path"):
            p = Path(job["path"])
            kinds.setdefault(p.suffix.lower().lstrip("."), p)
        if kinds:
            files[idx] = kinds
    return overrides, files


def _retime_text(segs, src: Path, dst: Path, *, rtl: bool = False, text_fixes=None) -> tuple[dict, list]:
    cues = srtmod.read_srt(src)
    out, stats = retime.retime_cues(segs, cues, text_fixes)
    srtmod.write_srt(dst, out, rtl=rtl)
    return stats, out


def _prepare_subtitles(movie, probe, segs, run_dir: Path, subs_src_dir: Path, progress, *, new_subs,
                       external_subs, subtitle_jobs, warnings: list,
                       fraction_range=None) -> tuple[list[dict], list[dict]]:
    """Retime every subtitle that goes into the output.  Returns (mux entries, new-sub cue lists)."""
    sub_dir = run_dir / "subs"
    sub_dir.mkdir(parents=True, exist_ok=True)
    entries: list[dict] = []
    new_cues: list[dict] = []
    default_taken = False
    for n, ns in enumerate(new_subs or []):
        src = Path(ns["path"])
        if not src.is_file():
            warnings.append(tr("edit.new_sub_missing", name=src.name))
            continue
        lang = _lang3(ns.get("language"))
        rtl = _is_rtl(lang)
        dst = sub_dir / f"n{n:02d}.srt"
        stats, cues = _retime_text(segs, src, dst, rtl=rtl)
        is_default = bool(ns.get("default")) and not default_taken
        default_taken = default_taken or is_default
        entries.append({"kind": "new", "fmt": "srt", "file": dst, "language": lang, "title": ns.get("title") or "",
                        "default": is_default, "forced": bool(ns.get("forced")),
                        "hearing_impaired": bool(ns.get("hearing_impaired")), "stats": stats,
                        "source": str(src)})
        new_cues.append({"language": lang, "rtl": rtl, "cues": cues})
        progress.log(f"subtitles: new #{n} ({lang}) {stats['total']} -> {stats['kept']} cues")
    for n, ex in enumerate(external_subs or []):
        srt_p, ass_p = ex.get("srt"), ex.get("ass")
        if not srt_p and not ass_p:
            continue
        lang = _lang3(ex.get("language"))
        common = {"kind": "external", "language": lang, "title": ex.get("title") or "",
                  "default": False, "forced": bool(ex.get("forced")),
                  "hearing_impaired": bool(ex.get("hearing_impaired")), "source": str(ex.get("path") or srt_p)}
        try:
            if ass_p and Path(ass_p).is_file():
                dst = sub_dir / f"x{n:02d}.ass"
                stats = retime.retime_ass(segs, Path(ass_p), dst)
                entries.append(dict(common, fmt="ass", file=dst, stats=stats))
            elif srt_p and Path(srt_p).is_file():
                dst = sub_dir / f"x{n:02d}.srt"
                stats, _c = _retime_text(segs, Path(srt_p), dst)
                entries.append(dict(common, fmt="srt", file=dst, stats=stats))
            else:
                warnings.append(tr("edit.ext_sub_missing", name=ex.get('name') or srt_p))
                continue
        except (OSError, ValueError) as exc:
            warnings.append(tr("edit.ext_sub_retime_failed", name=ex.get('name') or ''))
            progress.log(f"subtitles: external #{n} failed: {exc}")
            continue
        progress.log(f"subtitles: external #{n} ({lang}) {stats['total']} -> {stats['kept']}")

    subs = sorted(probe.get("subtitles") or [], key=lambda s: int(s.get("index", 0)))
    overrides, given = _norm_jobs(subtitle_jobs)
    kept_subs = [s for s in subs if overrides.get(int(s["index"]), {}).get("keep", True)]
    files: dict[int, dict] = {}
    need = [s for s in kept_subs if int(s["index"]) not in given]
    if need:
        extracted = tracks.extract_tracks(movie, probe, subs_src_dir, progress, fraction_range=fraction_range)
        files.update({int(i): dict(k) for i, k in extracted.files.items()})
        for sk in extracted.skipped:
            if any(int(s["index"]) == int(sk["index"]) for s in kept_subs):
                warnings.append(sk.get("note_ar") or tr("edit.sub_ignored", index=sk['index']))
    files.update(given)
    # the retimed copies (PGS tracks can be tens of MB each) go to the job folder's drive
    need = 0
    for st in kept_subs:
        for p in (files.get(int(st["index"])) or {}).values():
            try:
                need += Path(p).stat().st_size
            except OSError:
                pass
    _check_work_space(sub_dir, need, tr("edit.what_retime"))
    for st in kept_subs:
        idx = int(st["index"])
        ov = overrides.get(idx, {})
        kinds = files.get(idx)
        if not kinds:
            continue
        lang = _lang3(ov.get("language") or st.get("language"))
        common = {"kind": "embedded", "index": idx, "codec": st.get("codec"), "language": lang,
                  "title": ov.get("title", st.get("title") or ""),
                  "default": bool(ov.get("default", st.get("default"))) and not default_taken,
                  "forced": bool(ov.get("forced", st.get("forced"))),
                  "hearing_impaired": bool(ov.get("hearing_impaired", st.get("hearing_impaired"))),
                  "commentary": bool(st.get("commentary")), "source": str(next(iter(kinds.values())))}
        try:
            if kinds.get("ass") and Path(kinds["ass"]).is_file():
                dst = sub_dir / f"e{idx:03d}.ass"
                stats = retime.retime_ass(segs, kinds["ass"], dst)
                fmt = "ass"
            elif kinds.get("sup") and Path(kinds["sup"]).is_file():
                dst = sub_dir / f"e{idx:03d}.sup"
                stats = retime.retime_sup(segs, kinds["sup"], dst)
                fmt = "sup"
            elif kinds.get("srt") and Path(kinds["srt"]).is_file():
                dst = sub_dir / f"e{idx:03d}.srt"
                stats, _c = _retime_text(segs, kinds["srt"], dst, text_fixes=ov.get("text_fixes"))
                fmt = "srt"
            else:
                continue
        except (OSError, ValueError) as exc:
            warnings.append(tr("edit.embedded_sub_retime_failed", n=idx))
            progress.log(f"subtitles: stream #{idx} failed: {exc}")
            continue
        entries.append(dict(common, fmt=fmt, file=dst, stats=stats))
    if default_taken:
        for e in entries:
            if e["kind"] != "new":
                e["default"] = False
    return entries, new_cues


# ----------------------------------------------------------------------------- mux

def _disposition(flags: dict) -> str:
    names = [n for n, on in (("default", flags.get("default")), ("forced", flags.get("forced")),
                             ("hearing_impaired", flags.get("hearing_impaired")),
                             ("comment", flags.get("commentary"))) if on]
    return "+".join(names) if names else "0"


def _mux_args(info: _Info, probe: dict, subs: list[dict], attachments: list[dict], drop_expr: str,
              *, run_dir: Path, out_name: str, progress_pipe: bool, limit: float | None = None,
              audio_drop_expr: str = "") -> list[str]:
    """The mux command (run with ``cwd=run_dir``; files inside it are passed relative so that the
    Windows command line stays short).  Global title + chapters come from ``chapters.ffmeta``;
    automatic copying of stream tags is disabled (stale statistics tags) and every stream gets
    its language / title / dispositions explicitly."""
    def rel(p) -> str:
        p = Path(p)
        try:
            return p.relative_to(run_dir).as_posix()
        except ValueError:
            return str(p)

    cmd = [str(_ffmpeg()), "-hide_banner", "-nostdin", "-y", "-v", "warning"]
    if progress_pipe:
        cmd += ["-progress", "pipe:1", "-nostats"]
    # auto_convert 0: the concat demuxer would otherwise insert h264_mp4toannexb (H.264 packets
    # rewritten with in-band SPS/PPS -- no longer a stream copy)
    cmd += ["-copyts",
            "-f", "concat", "-safe", "0", "-auto_convert", "0", "-i", "video.ffconcat",
            "-f", "concat", "-safe", "0", "-auto_convert", "0", "-i", "audio.ffconcat"]
    n = 2
    for s in subs:
        cmd += ["-f", _SUB_FMT[s["fmt"]], "-i", rel(s["file"])]
        s["input"] = n
        n += 1
    cmd += ["-f", "ffmetadata", "-i", "chapters.ffmeta"]
    meta_in = n
    cmd += ["-map", f"0:{info.vidx}"]
    audio = sorted(probe.get("audio") or [], key=lambda a: int(a.get("index", 0)))
    for a in audio:
        cmd += ["-map", f"1:{int(a['index'])}"]
    for s in subs:
        cmd += ["-map", f"{s['input']}:0"]
    cmd += ["-map_metadata", str(meta_in), "-map_metadata:s", "-1", "-map_chapters", str(meta_in),
            "-c", "copy"]
    # bitstream filter chains are read from files ("-/bsf:v file", FFmpeg >= 7): they grow with
    # the number of splices and must never hit the Windows command-line limit
    if drop_expr:
        (run_dir / "video.bsf").write_text(drop_expr, encoding="utf-8")
        cmd += ["-/bsf:v", "video.bsf"]
    if audio_drop_expr and probe.get("audio"):
        (run_dir / "audio.bsf").write_text(audio_drop_expr, encoding="utf-8")
        cmd += ["-/bsf:a", "audio.bsf"]
    v = probe.get("video") or {}
    cmd += ["-metadata:s:v:0", f"language={_lang3(v.get('language'))}", "-disposition:v:0", "default"]
    if v.get("title"):
        cmd += ["-metadata:s:v:0", f"title={v['title']}"]
    any_default = any(a.get("default") for a in audio)
    for k, a in enumerate(audio):
        cmd += [f"-metadata:s:a:{k}", f"language={_lang3(a.get('language'))}"]
        if a.get("title"):
            cmd += [f"-metadata:s:a:{k}", f"title={a['title']}"]
        flags = dict(a, default=a.get("default") or (not any_default and k == 0))
        cmd += [f"-disposition:a:{k}", _disposition(flags)]
    for k, s in enumerate(subs):
        cmd += [f"-metadata:s:s:{k}", f"language={s['language']}"]
        if s.get("title"):
            cmd += [f"-metadata:s:s:{k}", f"title={s['title']}"]
        cmd += [f"-disposition:s:{k}", _disposition(s)]
    for k, att in enumerate(attachments):
        cmd += ["-attach", rel(att["path"]), f"-metadata:s:t:{k}", f"mimetype={att['mimetype']}",
                f"-metadata:s:t:{k}", f"filename={att['filename']}"]
    cmd += ["-max_muxing_queue_size", "100000"]
    if limit is not None:
        cmd += ["-t", f"{limit:.3f}"]
    cmd += [out_name]
    return cmd


def _run_ffmpeg(cmd, *, cwd: Path, log_path: Path, progress, total: float | None, span, message_ar: str) -> int:
    """Run ffmpeg (``-progress pipe:1``), move the progress bar over ``span``, honour cancel."""
    with open(log_path, "ab") as errf:
        errf.write(("\n$ " + " ".join(cmd) + "\n").encode("utf-8", "replace"))
        errf.flush()
        proc = util.popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=errf)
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
                if total and line.startswith("out_time_us="):
                    try:
                        t = int(line.split("=", 1)[1]) / 1e6
                    except ValueError:
                        continue
                    frac = max(0.0, min(1.0, t / total))
                    pct = int(frac * 100)
                    if pct != last:
                        last = pct
                        progress.set(fraction=_span(span, frac), message_ar=tr("edit.progress_pct", message=message_ar, pct=pct))
            rc = proc.wait()
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            th.join(timeout=5)
            if proc.stdout:
                proc.stdout.close()
    return rc


def _log_tail(path: Path, n: int = 3000) -> str:
    try:
        return path.read_bytes()[-n:].decode("utf-8", "replace")
    except OSError:
        return ""


def _unique_sidecar(out_path: Path, lang2: str, used: set) -> Path:
    stem = out_path.stem
    k = 1
    while True:
        name = f"{stem}.{lang2}.srt" if k == 1 else f"{stem}.{lang2}.{k}.srt"
        p = out_path.with_name(name)
        if not p.exists() and name.lower() not in used:
            used.add(name.lower())
            return p
        k += 1


def _write_sidecars(out_path: Path, new_cues: list[dict], shift: float, written: list | None = None) -> list[str]:
    """Retimed copies of the new subtitles next to the output: <out_stem>.<lang2>.srt.  Every file
    is appended to ``written`` as soon as it exists (so a failure/cancel can remove them again)."""
    res = written if written is not None else []
    used: set = set()
    for nc in new_cues:
        p = _unique_sidecar(out_path, _lang2(nc["language"]), used)
        cues = [srtmod.Cue(max(0.0, c.start + shift), max(0.0, c.end + shift), c.text) for c in nc["cues"]]
        res.append(str(p))
        srtmod.write_srt(p, cues, rtl=nc["rtl"])
    return res


def _free_bytes(path) -> int | None:
    p = Path(path)
    while not p.exists() and p.parent != p:
        p = p.parent
    try:
        return shutil.disk_usage(p).free
    except OSError:
        return None


def _same_drive(a, b) -> bool:
    try:
        return Path(a).resolve().drive.lower() == Path(b).resolve().drive.lower() and Path(a).resolve().drive != ""
    except OSError:
        return False


def _remap_subtitle_jobs(subtitle_jobs, index_map: dict):
    """subtitle_jobs keyed by SOURCE stream indexes -> the same jobs for the remuxed copy."""
    if not subtitle_jobs or not index_map:
        return subtitle_jobs
    if isinstance(subtitle_jobs, dict):
        src = getattr(subtitle_jobs, "files", None) or subtitle_jobs
        out = {}
        for k, v in src.items():
            try:
                idx = int(k)
            except (TypeError, ValueError):
                continue
            if idx in index_map:
                out[index_map[idx]] = v
        return out
    res = []
    for job in subtitle_jobs:
        try:
            idx = int(job["index"])
        except (KeyError, TypeError, ValueError):
            continue
        if idx in index_map:
            res.append(dict(job, index=index_map[idx]))
    return res


def _cleanup_run_dir(run_dir: Path, *, success: bool) -> None:
    """Remove the per-run work copies (retimed subtitles, attachments: can be large; and on success
    the ffconcat/bsf/ffmetadata files).  plan.json, the logs, verify.json, result.json and
    splices.jpg stay.  The shared extraction cache (job/subs) is never touched."""
    for name in ("subs", "attach"):
        shutil.rmtree(run_dir / name, ignore_errors=True)
    if success:
        for name in ("video.ffconcat", "audio.ffconcat", "video.bsf", "audio.bsf", "chapters.ffmeta",
                     "preflight.mkv"):
            try:
                (run_dir / name).unlink(missing_ok=True)
            except OSError:
                pass


def _remove_outputs(paths, progress) -> None:
    for p in paths:
        try:
            Path(p).unlink(missing_ok=True)
            progress.log(f"removed {p}")
        except OSError as exc:
            progress.log(f"could not remove {p}: {exc}")


def _shift_chapters(chapters: list[dict], shift: float) -> list[dict]:
    out = []
    for c in chapters:
        s = c["start"] + shift if c["start"] > 0.001 else 0.0
        e = c["end"] + shift if c.get("end") is not None else None
        out.append(dict(c, start=round(max(0.0, s), 6), end=None if e is None else round(max(s, e), 6)))
    return out


def _default_title(probe: dict, movie: Path, title) -> str:
    if title:
        return str(title)
    base = (probe.get("title") or "").strip() or movie.stem
    return f"{base} - Family Edit"


def _run_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]


def _summary_removal(n: int, r: dict, segs: list[dict], shift: float) -> dict:
    """UI summary of removal number ``n`` (1-based); ``out_at`` = where the cut is in the output."""
    out_at = 0.0
    for s in segs:
        if s.get("before") == n - 1:
            out_at = s["S"] + (s["vis_end"] - (s["inp"] or 0.0))
            break
    out_at = round(out_at + shift, 3)
    end = r["R"]
    return {"n": n, "label": r.get("label") or "", "item_ids": list(r.get("item_ids") or []),
            "V": round(r["V"], 3), "R": None if end is None else round(end, 3),
            "start_hms": util.hms_ms(r["V"]), "end_hms": util.hms_ms(end) if end is not None else "",
            "seconds": None if end is None else round(end - r["V"], 3),
            "v_kind": r.get("v_kind"), "r_kind": r.get("r_kind"),
            "v_kind_ar": KIND_AR.get(r.get("v_kind") or "", ""), "r_kind_ar": KIND_AR.get(r.get("r_kind") or "", ""),
            "re_type": r.get("re_type"), "lost_frames": len(r.get("lost") or []),
            "leading_dropped": r.get("leading", 0), "out_at": out_at, "notes": list(r.get("notes") or [])}


def make_cut(movie, probe, report_items, out_path, progress, *, removals=None, subtitle_jobs=None,
             new_subs=None, external_subs=None, title=None, job_dir=None, run_id=None,
             pad_before: float = 0.0, pad_after: float = 0.0, verify_output: bool = True,
             splice_image: bool = True, progress_span=(0.0, 1.0), remux_dir=None,
             keep_remux: bool = False) -> dict:
    """Create the edited copy of ``movie`` at ``out_path`` (always MKV, never overwrites).

    ``report_items``: report items to remove (used when ``removals`` is None: the cut points are
    chosen by ``cutplan.build_removals``).  ``removals``: ready cut points
    ``[{"V", "R"|None, "label", "item_ids", "v_kind", "r_kind", "notes"}]``.  Every report item
    with an ``id`` is checked against the removals actually cut (``coverage``): an
    item that would stay in the copy is cut again around it; if even that fails it is listed in
    ``result["uncovered"]`` with an Arabic warning naming it (and the verification is not ok).

    Subtitles (all in the SOURCE timeline, all retimed here):

    * ``new_subs``: ``[{"path" (.srt), "language" (ISO 639-2), "title", "default"}]`` muxed first;
      the entry with ``default=True`` becomes the only default subtitle track.  A retimed copy of
      each is written next to the output as ``<out_stem>.<lang2>.srt`` (RTL lines for RTL
      languages) -> ``result["sidecar_files"]``.
    * ``external_subs``: normalised sidecar dicts (``srt``, optional ``ass``, ``language``,
      ``title``, ``forced``, ``hearing_impaired``), muxed after ``new_subs``.
    * embedded tracks follow in their original order (text -> SRT, ASS -> ASS, mov_text -> SRT,
      PGS -> SUP).  ``subtitle_jobs`` (optional): a mapping ``{stream index: file or {"srt","ass","sup"}}``
      of already extracted tracks, or a list of per-track overrides ``{"index", "keep", "language",
      "title", "default", "forced", "hearing_impaired", "text_fixes", "path"}`` (``keep=False``
      drops a track).  Bitmap DVD/DVB tracks cannot be retimed and are dropped with a warning.

    Sources: FFmpeg >= 7 is required (``check_ffmpeg``).  AVI / MPEG-TS / M2TS (``source_support``)
    are first copied losslessly into a temporary MKV (``remux_source``) in
    ``<job_dir>/remux/<run_id>/`` -- or, when that drive is too small, in a temporary folder next
    to the output (``remux_dir`` overrides) -- which is deleted afterwards (``keep_remux``); the
    cut points are then chosen on that copy (its timeline is the source's).

    Work files go to ``<job_dir>/edit/<run_id>/`` (``job_dir`` defaults to ``config.job_dir(movie)``);
    the large per-run copies (retimed subtitles, attachments) are removed at the end.
    Reports progress through ``progress`` (stages ``plan``, ``subs``, ``mux``, ``patch`` and
    ``verify``, fraction within ``progress_span``); raises ``util.Cancelled`` on cancel -- also
    during the verification, the finished copy and its sidecar SRT files are then removed again --
    and ``EditError`` (``message_ar``) on failure.

    Returns (for the UI)::

        {"out_path", "size", "size_h", "duration" (end of the video), "expected_duration",
         "source_duration", "source_end" (end of the source video), "removed_seconds",
         "removals": [{"n", "label", "item_ids", "V", "R", "start_hms", "end_hms", "seconds",
                       "v_kind", "r_kind", "v_kind_ar", "r_kind_ar", "re_type", "lost_frames",
                       "leading_dropped", "out_at", "notes"}],
         "coverage": [{"id", "label", "start", "end", "removed_s", "kept_s", "covered"}],
         "uncovered": [item ids],
         "verification": verify.verify() dict | None, "warnings": [Arabic str],
         "sidecar_files": [path], "subtitles": [{"kind", "format", "language", "title", "default",
         "cues_before", "cues_after", "index"}], "chapters", "attachments", "audio_tracks", "title",
         "shift", "patch", "splice_sheet", "splice_sheet_rel" (relative to the job folder),
         "remux": {"format", "notes", "path"} | None, "run_dir", "run_rel", "log", "elapsed"}
    """
    t_start = time.time()
    from ..media import probe as media_probe

    progress = progress or util.NullProgress()
    movie = Path(movie).resolve()
    if probe is None:
        probe = media_probe.probe(movie)
    out_path = Path(out_path)
    if out_path.suffix.lower() != ".mkv":
        out_path = out_path.with_suffix(".mkv")
    out_path = out_path.resolve()
    if out_path == movie:
        raise EditError(tr("edit.no_overwrite_source"), "output path equals the source")
    if out_path.exists():
        raise EditError(tr("edit.output_name_taken"), f"exists: {out_path}")
    ff = check_ffmpeg()
    if not ff["ok"]:
        raise EditError(ff["message_ar"], f"ffmpeg {ff.get('version')} {ff.get('detail') or ''}".strip())
    support = source_support(probe)
    if not support["ok"]:
        raise EditError(support["reason_ar"], f"unsupported source ({support['format']})")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    job_dir = Path(job_dir) if job_dir else config.job_dir(movie)
    run_id = run_id or _run_id()
    run_dir = job_dir / "edit" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    full_title = _default_title(probe, movie, title)
    span = tuple(progress_span)
    remux = None
    try:
        if support["needs_remux"]:
            mid = _span(span, 0.3)
            progress.set(stage="plan", fraction=span[0],
                         message_ar=tr("edit.remuxing"))
            remux = _remux_for_cut(movie, probe, job_dir, out_path, run_id, progress, (span[0], mid), remux_dir)
            subtitle_jobs = _remap_subtitle_jobs(subtitle_jobs, remux["index_map"])
            if report_items and removals is not None:
                # cut points planned on the original container (no pts / no NAL access there) are
                # chosen again on the copy, whose timeline is the same
                progress.log("remux: the cut points are chosen again on the MKV copy")
                removals = None
            cut_movie, cut_probe, subs_src = Path(remux["path"]), remux["probe"], Path(remux["dir"]) / "subs"
            span = (mid, span[1])
        else:
            cut_movie, cut_probe, subs_src = movie, probe, job_dir / "subs"
        result = _cut(cut_movie, cut_probe, report_items, out_path, progress, removals=removals,
                      subtitle_jobs=subtitle_jobs, new_subs=new_subs, external_subs=external_subs,
                      full_title=full_title, job_dir=job_dir, run_dir=run_dir, subs_src_dir=subs_src,
                      pad_before=pad_before, pad_after=pad_after, verify_output=verify_output,
                      splice_image=splice_image, span=span)
    finally:
        if remux is not None and not keep_remux:
            shutil.rmtree(remux["dir"], ignore_errors=True)
            progress.log(f"remux: temporary copy {remux['dir']} removed")
    result["remux"] = None if remux is None else {
        "format": probe.get("format"), "notes": list(remux["notes"]),
        "path": str(remux["path"]) if keep_remux else None}
    if remux is not None:
        result["warnings"] = [w for w in dict.fromkeys(list(remux["notes"]) + result["warnings"]) if w]
    result["elapsed"] = round(time.time() - t_start, 1)
    util.write_json(run_dir / "result.json", result)
    progress.log(f"done: {out_path} ({util.human_size(result['size'])}) in {result['elapsed']}s")
    return result


def _remux_for_cut(movie, probe, job_dir: Path, out_path: Path, run_id: str, progress, span, remux_dir) -> dict:
    """``remux_source`` into the job folder, or next to the output when the job folder's drive is
    too small (the copy needs about the movie's size; the output drive must keep room for the cut)."""
    size = int(probe.get("size") or 0) or Path(movie).stat().st_size
    need = int(size * 1.02) + WORK_MARGIN
    out_need = size + DISK_MARGIN                     # the cut copy itself, at worst nothing removed
    cands = [Path(remux_dir)] if remux_dir else [job_dir / "remux" / run_id,
                                                 out_path.parent / f".familyfilter_remux_{run_id}"]
    for d in cands:
        free = _free_bytes(d)
        want = need + (out_need if _same_drive(d, out_path.parent) else 0)
        if free is None or free >= want:
            return remux_source(movie, probe, d, progress, progress_span=span)
        progress.log(f"remux: not enough space in {d} (free {free}, need {want})")
    raise EditError(tr("edit.no_space_remux", need=util.human_size(need)), f"need={need} out_need={out_need}")


def _source_video_end(movie, info: _Info) -> float:
    """End of the source's video (last pts + duration); the container end when unknown.  Audio or
    subtitles that outlast the picture must not count (verify measures the output's video end)."""
    from . import verify as verifymod
    try:
        ve = verifymod.video_end(movie)
    except (util.FFError, OSError, ValueError):
        ve = None
    if ve is None or not (info.start_time < ve <= info.end + 1.0):
        return info.end
    return ve


def _uncovered_warning(cov: list[dict], uncovered: list[str]) -> str:
    rows = [c for c in cov if c["id"] in uncovered]
    names = i18n.list_join(tr("edit.uncovered_item", name=c['label'] or c['id'], sec=format(c['kept_s'], '.1f'))
                           for c in rows)
    return tr("edit.uncovered", names=names)


def _check_work_space(path: Path, need: int, what_ar: str) -> None:
    """The job folder's drive must hold ``need`` bytes more (plus WORK_MARGIN) for the work copies."""
    free = _free_bytes(path)
    want = int(need) + WORK_MARGIN
    if free is not None and free < want:
        raise EditError(tr("edit.no_work_space", what=what_ar, need=util.human_size(want), free=util.human_size(free)),
                        f"free={free} need={want} at {path}")


def _cut(movie, probe, report_items, out_path: Path, progress, *, removals, subtitle_jobs, new_subs,
         external_subs, full_title, job_dir: Path, run_dir: Path, subs_src_dir: Path, pad_before, pad_after,
         verify_output, splice_image, span) -> dict:
    """The edit itself (see make_cut) on a source the cutter can cut directly."""
    from . import cutplan, verify as verifymod

    log_path = run_dir / "mux.log"
    warnings: list[str] = []
    info = _Info(movie, probe)

    def stage(key, frac, msg):
        progress.set(stage=key, fraction=_span(span, frac), message_ar=msg)

    success = False
    try:
        # -- 1. cut points
        stage("plan", 0.0, tr("edit.planning"))
        if removals is None:
            removals = cutplan.build_removals(movie, probe, report_items or [], progress, pad_before, pad_after,
                                              progress_span=(_span(span, 0.0), _span(span, 0.10)))
        progress.check_cancel()
        stage("plan", 0.10, tr("edit.resolving_plain"))
        skipped: list[dict] = []
        resolved = resolve(movie, probe, removals, progress, progress_span=(_span(span, 0.10), _span(span, 0.15)),
                           skipped=skipped)
        # every requested item must really be removed: cut again around any item that is not
        cov, uncovered = coverage(report_items, resolved)
        if uncovered:
            progress.log(f"coverage: {uncovered} not fully removed by the planned cuts -> cutting again around them")
            removals = list(removals or []) + _repair_removals(report_items, uncovered, info)
            skipped = []
            resolved = resolve(movie, probe, removals, progress, skipped=skipped)
            cov, uncovered = coverage(report_items, resolved)
        for c in cov:
            progress.log(f"coverage {c['id']}: [{c['start']:.3f}, {c['end']:.3f}] removed {c['removed_s']:.3f}s "
                         f"kept {c['kept_s']:.3f}s -> {'ok' if c['covered'] else 'NOT COVERED'}")
        if uncovered:
            warnings.append(_uncovered_warning(cov, uncovered))
        for r in resolved:
            if r.get("splice_warning"):
                warnings.append(tr("edit.glitch_at", time=util.hms(r['R'])))
        src_end = _source_video_end(movie, info)
        segs = build_plan(resolved, src_end - info.start_time, start_time=info.start_time)
        total = plan_duration(segs, src_end)
        removed = round((src_end - info.start_time) - (total - segs[0]["S"]), 3)  # S0 = -x at a seek
        util.write_json(run_dir / "plan.json", {"removals": removals, "resolved": resolved, "segments": segs,
                                                "total": total, "source_duration": info.duration,
                                                "source_end": src_end, "coverage": cov})
        progress.log(f"plan: {len(resolved)} removal(s), {len(segs)} segment(s), output {total:.3f}s "
                     f"(removed {removed:.3f}s)")
        for r in resolved:
            if (r.get("audio_short") or 0.0) > 0.1:
                warnings.append(tr("edit.audio_short_at", time=util.hms(r['V']), sec=format(r['audio_short'], '.2f')))

        # -- 2. disk space on the output drive (a stale partial file of a crashed run is removed first)
        partial = out_path.with_name(out_path.stem + ".partial.mkv")
        try:
            partial.unlink(missing_ok=True)
        except OSError as exc:
            raise EditError(tr("edit.partial_delete_failed", name=partial.name), str(exc)) from exc
        free = _free_bytes(out_path.parent)
        src_len = max(src_end - info.start_time, 1e-6)
        need = int(min(1.0, (total - segs[0]["S"]) / src_len) * float(probe.get("size") or 0)) + DISK_MARGIN
        if free is not None and free < need:
            raise EditError(tr("edit.no_space", need=util.human_size(need), free=util.human_size(free)), f"free={free} need={need}")

        # -- 3. subtitles, chapters, attachments
        progress.check_cancel()
        stage("subs", 0.15, tr("edit.retiming"))
        subs, new_cues = _prepare_subtitles(movie, probe, segs, run_dir, subs_src_dir, progress,
                                            new_subs=new_subs, external_subs=external_subs,
                                            subtitle_jobs=subtitle_jobs, warnings=warnings,
                                            fraction_range=(_span(span, 0.15), _span(span, 0.24)))
        chapters = retime.retime_chapters(segs, probe.get("chapters") or [], total)
        attachments = []
        if probe.get("attachments"):
            _check_work_space(run_dir, len(probe["attachments"]) * 16 * 1024 ** 2, tr("edit.what_attachments"))
            attachments = tracks.extract_attachments(movie, probe, run_dir / "attach", progress)
            if len(attachments) < len(probe["attachments"]):
                warnings.append(tr("edit.attachments_failed"))
        write_ffconcat(segs, movie, run_dir / "video.ffconcat", late=True)
        write_ffconcat(segs, movie, run_dir / "audio.ffconcat", late=False)
        expr, n_drop = drop_filter(resolved)
        fix_expr, n_fix = dts_filter(resolved, segs)
        if fix_expr:
            expr = ",".join(x for x in (expr, fix_expr) if x)
            progress.log(f"mux: {n_fix} packet DTS value(s) restored after the seeks")
        # Audio pre-roll that an MP4 edit list discards is KEPT: the Matroska muxer turns the stream's
        # initial padding into CodecDelay and players skip exactly those samples again.
        a_expr, n_adrop = drop_filter(resolved, "audio")
        progress.log(f"mux: {n_drop} video packet(s) dropped by position, filter: {expr or '-'}")
        progress.log(f"mux: {n_adrop} audio packet(s) before resume points dropped, filter: {a_expr or '-'}")

        # -- 4. preflight: same command, a few seconds of output -> global shift, early errors
        progress.check_cancel()
        stage("mux", 0.25, tr("edit.preparing_mux"))
        (run_dir / "chapters.ffmeta").write_text(retime.chapters_ffmetadata(chapters, full_title), encoding="utf-8")
        pre_name = "preflight.mkv"
        cmd = _mux_args(info, probe, subs, attachments, expr, run_dir=run_dir, out_name=pre_name,
                        progress_pipe=False, limit=PREFLIGHT_SECONDS, audio_drop_expr=a_expr)
        rc, _o, err = util.run_text(cmd, cwd=run_dir, timeout=1800)
        with open(log_path, "ab") as f:
            f.write(("$ " + " ".join(cmd) + "\n" + err + "\n").encode("utf-8", "replace"))
        if rc != 0 or not (run_dir / pre_name).is_file():
            raise EditError(tr("edit.mux_test_failed"), err[-3000:])
        shift = detect_shift(run_dir / pre_name, movie, segs, probe)
        (run_dir / pre_name).unlink(missing_ok=True)
        progress.log(f"preflight: global timestamp shift {shift:+.3f}s")
        if abs(shift) > 0.0005:
            chapters = _shift_chapters(chapters, shift)
            (run_dir / "chapters.ffmeta").write_text(retime.chapters_ffmetadata(chapters, full_title),
                                                     encoding="utf-8")

        # -- 5. mux
        cmd = _mux_args(info, probe, subs, attachments, expr, run_dir=run_dir, out_name=str(partial),
                        progress_pipe=True, audio_drop_expr=a_expr)
        (run_dir / "mux_cmd.json").write_text(json.dumps(cmd, ensure_ascii=False, indent=1), encoding="utf-8")
        try:
            rc = _run_ffmpeg(cmd, cwd=run_dir, log_path=log_path, progress=progress, total=total + shift,
                             span=(_span(span, 0.27), _span(span, 0.88)), message_ar=tr("edit.muxing"))
        except BaseException:
            partial.unlink(missing_ok=True)
            raise
        if rc != 0 or not partial.is_file() or partial.stat().st_size == 0:
            partial.unlink(missing_ok=True)
            raise EditError(tr("edit.mux_failed"), _log_tail(log_path))

        # -- 6. CRA -> BLA
        stage("patch", 0.88, tr("edit.patching"))
        try:
            progress.check_cancel()
            out_shift = detect_shift(partial, movie, segs, probe)
            if abs(out_shift - shift) > 0.0015:
                progress.log(f"warning: output shift {out_shift:+.3f}s differs from the preflight {shift:+.3f}s")
                warnings.append(tr("edit.shift_mismatch"))
                shift = out_shift
            patch = []
            try:
                patch = patch_splices(partial, segs, shift, info.codec)
            except nal.PatchError as exc:
                patch = exc.reports
                warnings.append(tr("edit.cra_patch_failed"))
                progress.log(f"patch refused: {exc}")
            for rep in patch:
                progress.log(f"patch at {rep['target']:.3f}: {rep['status']} ({rep['before']} -> {rep['after']}, "
                             f"BL {rep['patched_bl']} EL {rep['patched_el']})")
            progress.check_cancel()
        except BaseException:
            partial.unlink(missing_ok=True)
            raise
        for _ in range(20):
            try:
                os.rename(partial, out_path)
                break
            except PermissionError:
                time.sleep(0.25)
        else:
            partial.unlink(missing_ok=True)
            raise EditError(tr("edit.rename_failed"), f"rename {partial} -> {out_path}")

        # -- 7. verification + splice image.  The copy exists from here on: a cancel (or any failure)
        # removes it and its sidecar files again -- never "cancelled" with a finished copy left behind.
        written: list[str] = []
        try:
            stage("verify", 0.92, tr("edit.verifying"))
            verification = None
            sheet = None
            if verify_output:
                try:
                    verification = verifymod.verify(movie, out_path, segs, resolved, probe=probe, shift=shift,
                                                    progress=progress, source_end=src_end)
                except (util.FFError, OSError, ValueError, EditError) as exc:
                    progress.log(f"verify failed: {exc}")
                    warnings.append(tr("edit.verify_failed"))
                if verification is not None:
                    verification["coverage_ok"] = not uncovered
                    if uncovered:
                        verification["ok"] = False
                        verification["summary_ar"] = (verification.get("summary_ar") or "") + \
                            (" " + tr("edit.some_not_removed"))
                    util.write_json(run_dir / "verify.json", verification)
                    if not verification.get("ok"):
                        warnings.append(verification.get("summary_ar") or "")
                if splice_image and any(s.get("splice") or s.get("vis_end") is not None for s in segs):
                    try:
                        sheet = verifymod.splice_sheet(out_path, probe, segs, shift, run_dir / "splices.jpg",
                                                       progress=progress)
                    except (util.FFError, OSError, ValueError) as exc:
                        progress.log(f"splice sheet failed: {exc}")
            progress.check_cancel()
            _write_sidecars(out_path, new_cues, shift, written)
            progress.check_cancel()
        except BaseException:
            _remove_outputs([out_path, *written], progress)
            raise

        out_dur = (verification or {}).get("duration")
        if out_dur is None:
            try:
                out_dur = verifymod.video_end(out_path)
            except (util.FFError, OSError, ValueError):
                out_dur = None
        result = {
            "out_path": str(out_path), "size": out_path.stat().st_size,
            "size_h": util.human_size(out_path.stat().st_size),
            "duration": out_dur, "expected_duration": round(total + shift, 3),
            "source_duration": info.duration, "source_end": round(src_end, 3), "removed_seconds": removed,
            "removals": [_summary_removal(n, r, segs, shift) for n, r in enumerate(resolved, 1)],
            "coverage": cov, "uncovered": list(uncovered),
            "verification": verification, "warnings": [w for w in dict.fromkeys(warnings) if w],
            "sidecar_files": list(written),
            "subtitles": [{"kind": s["kind"], "format": s["fmt"], "language": s["language"], "title": s["title"],
                           "default": s["default"], "cues_before": s["stats"].get("total"),
                           "cues_after": s["stats"].get("kept"), "index": s.get("index")} for s in subs],
            "chapters": len(chapters), "attachments": len(attachments), "audio_tracks": len(probe.get("audio") or []),
            "title": full_title, "shift": shift, "patch": patch, "splice_sheet": str(sheet) if sheet else None,
            "splice_sheet_rel": Path(sheet).relative_to(job_dir).as_posix() if sheet else None,
            "run_dir": str(run_dir), "run_rel": run_dir.relative_to(job_dir).as_posix(), "log": str(log_path),
        }
        progress.set(stage="verify", fraction=_span(span, 1.0), message_ar=tr("edit.done"))
        success = True
        return result
    finally:
        _cleanup_run_dir(run_dir, success=success)
