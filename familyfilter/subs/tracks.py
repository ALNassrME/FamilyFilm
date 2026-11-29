"""Subtitle tracks of a movie: extraction (one ffmpeg pass), attachments, ASS events.

Contract (docs/DESIGN.md §6)::

    list_text_tracks(probe) -> list[dict]
    extract_tracks(movie, probe, out_dir, progress) -> dict[index -> Path]
    extract_attachments(movie, probe, out_dir) -> list[dict]
    read_ass_events(path) / write_ass_with_events(src, dst, events)

File naming: ``sNN`` where NN is the subtitle-relative index (ffmpeg ``0:s:NN``), e.g. ``s03.srt``.

* text tracks (subrip, mov_text, webvtt, text) → ``sNN.srt`` (subrip is stream-copied, so legacy
  encodings survive byte-exact and are decoded by ``srt.read_srt``; the others go through ``-c:s srt``)
* ass / ssa → ``sNN.ass`` (stream copy, styles kept) **and** ``sNN.srt`` (plain text for reading,
  converted here from the ``.ass`` copy)
* hdmv_pgs_subtitle → ``sNN.sup`` (stream copy)
* dvd_subtitle / dvb_subtitle and unknown codecs → skipped with a note

The returned mapping is ``{stream index: file to read}`` (``.srt`` for text, ``.sup`` for PGS); it is
an :class:`ExtractedTracks` dict whose ``files`` attribute lists every file per track
(``{"srt": Path, "ass": Path}`` for ASS) and whose ``skipped`` attribute lists the skipped tracks.

Timestamps stay on the **source timeline** (``-copyts``); cues that end before 0 (MP4 edit lists give
the first subtitle sample a negative time) are dropped and partial ones clamped to 0, because the
muxers would otherwise shift a whole track to start at 0 (``avoid_negative_ts``).
"""
from __future__ import annotations

import contextlib
import math
import os
import queue
import re
import subprocess
import threading
from pathlib import Path

from .. import config, util
from ..i18n import tr
from .srt import Cue, atomic_write_bytes, decode_text, read_text, write_srt

__all__ = ["TEXT_CODECS", "ASS_CODECS", "PGS_CODECS", "BITMAP_CODECS", "ExtractedTracks",
           "list_text_tracks", "extract_tracks", "load_extracted", "extract_attachments",
           "read_ass_events", "write_ass_with_events", "ass_to_srt", "parse_ass_time", "format_ass_time",
           "folder_lock"]

TEXT_CODECS = {"subrip", "srt", "ass", "ssa", "webvtt", "mov_text", "text"}
ASS_CODECS = {"ass", "ssa"}
PGS_CODECS = {"hdmv_pgs_subtitle"}
BITMAP_CODECS = {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle"}

# Drop subtitle packets that end before the start of the movie, clamp the ones that straddle it.
# (Bitstream filter chain; '\,' escapes the commas inside the expressions.)
_CLAMP_BSF = (r"noise=drop=lt(pts\,0)*lte(pts+duration\,0),"
              r"setts=pts=max(PTS\,0):dts=max(DTS\,0):duration=max(PTS+DURATION\,0)-max(PTS\,0)")

_CACHE_NAME = "tracks.json"
_CACHE_VERSION = 1

# ----------------------------------------------------------------------------- folder locks

_LOCKS: dict[tuple[str, str], threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


@contextlib.contextmanager
def folder_lock(kind: str, folder, progress=None):
    """Serialise the writers of one kind of file in one folder within this process (a review and an
    edit of the same movie share ``<job>/subs``: the second caller waits, then finds the first one's
    result in the cache instead of rewriting files the first one is reading). The wait honours
    ``progress`` cancellation (util.Cancelled)."""
    try:
        key = (kind, os.path.normcase(str(Path(folder).resolve())))
    except OSError:
        key = (kind, os.path.normcase(os.path.abspath(str(folder))))
    with _LOCKS_GUARD:
        lock = _LOCKS.setdefault(key, threading.Lock())
    waited = False
    while not lock.acquire(timeout=0.25):
        if progress is not None:
            progress.check_cancel()
            if not waited:
                progress.log(f"subtitles: waiting for another job writing {kind} in {folder}")
        waited = True
    try:
        yield
    finally:
        lock.release()


# ----------------------------------------------------------------------------- probe helpers

def _subtitle_streams(probe: dict) -> list[dict]:
    """Subtitle stream dicts of the probe, sorted by stream index, with ``sub_index`` added."""
    subs = []
    for st in probe.get("subtitles") or []:
        try:
            d = dict(st)
            d["index"] = int(d["index"])
        except (KeyError, TypeError, ValueError):
            continue
        d["codec"] = str(d.get("codec") or "").lower()
        subs.append(d)
    subs.sort(key=lambda d: d["index"])
    for k, d in enumerate(subs):
        d["sub_index"] = k
    return subs


def _is_text(st: dict) -> bool:
    codec = st.get("codec") or ""
    if codec in BITMAP_CODECS:
        return False
    return codec in TEXT_CODECS


def list_text_tracks(probe: dict) -> list[dict]:
    """Text subtitle tracks of the movie (copies of the probe's subtitle dicts, stream order,
    with ``sub_index`` = position among all subtitle streams)."""
    return [st for st in _subtitle_streams(probe) if _is_text(st)]


# ----------------------------------------------------------------------------- result type

class ExtractedTracks(dict):
    """``{stream index: Path}`` — the file to read for each extracted track (``.srt`` for text
    tracks, ``.sup`` for PGS). Extra attributes:

    * ``files``:   ``{index: {"srt": Path, "ass": Path, "sup": Path}}`` (only the kinds present)
    * ``skipped``: ``[{"index", "sub_index", "codec", "reason", "note_ar"}]``
    """

    def __init__(self, mapping=None, *, files=None, skipped=None):
        super().__init__(mapping or {})
        self.files: dict[int, dict[str, Path]] = dict(files or {})
        self.skipped: list[dict] = list(skipped or [])

    def to_json(self, base: Path | None = None) -> dict:
        """JSON-friendly form (paths relative to ``base`` when given)."""
        def rel(p: Path) -> str:
            if base is not None:
                try:
                    return Path(p).relative_to(base).as_posix()
                except ValueError:
                    pass
            return str(p)
        return {"tracks": {str(i): {k: rel(p) for k, p in kinds.items()} for i, kinds in self.files.items()},
                "skipped": self.skipped}


def _from_files(files: dict[int, dict[str, Path]], skipped: list[dict]) -> ExtractedTracks:
    mapping = {}
    for idx, kinds in sorted(files.items()):
        main = kinds.get("srt") or kinds.get("sup") or kinds.get("ass")
        if main is not None:
            mapping[idx] = main
    return ExtractedTracks(mapping, files=files, skipped=skipped)


# ----------------------------------------------------------------------------- extraction

def _movie_signature(movie: Path, subs: list[dict]) -> dict:
    st = movie.stat()
    return {"version": _CACHE_VERSION, "movie": str(movie).lower(), "size": st.st_size,
            "mtime": int(st.st_mtime), "streams": [[s["index"], s["codec"]] for s in subs]}


def load_extracted(out_dir) -> ExtractedTracks | None:
    """Re-open the result of a previous :func:`extract_tracks` from ``out_dir/tracks.json``
    (no check against the movie; returns None when missing or when a file is gone)."""
    out_dir = Path(out_dir).resolve()
    data = util.read_json(out_dir / _CACHE_NAME)
    if not isinstance(data, dict) or data.get("version") != _CACHE_VERSION:
        return None
    files: dict[int, dict[str, Path]] = {}
    for idx, kinds in (data.get("tracks") or {}).items():
        files[int(idx)] = {k: out_dir / rel for k, rel in kinds.items()}
    if not all(p.is_file() for kinds in files.values() for p in kinds.values()):
        return None
    return _from_files(files, data.get("skipped") or [])


def _plan_outputs(subs: list[dict]) -> tuple[list[dict], list[dict]]:
    """→ (jobs, skipped). A job: {"index","sub_index","codec","outputs":[(kind, name, codec_args)]}"""
    jobs, skipped = [], []
    for st in subs:
        idx, nn, codec = st["index"], st["sub_index"], st["codec"]
        stem = f"s{nn:02d}"
        if codec in ("subrip", "srt"):
            outs = [("srt", stem + ".srt", ["-c", "copy", "-f", "srt"])]
        elif codec in ASS_CODECS:
            outs = [("ass", stem + ".ass", ["-c", "copy", "-f", "ass"])]
        elif codec in TEXT_CODECS:
            outs = [("srt", stem + ".srt", ["-c:s", "srt", "-f", "srt"])]
        elif codec in PGS_CODECS:
            outs = [("sup", stem + ".sup", ["-c", "copy", "-f", "sup"])]
        else:
            bitmap = codec in BITMAP_CODECS
            skipped.append({
                "index": idx, "sub_index": nn, "codec": codec,
                "reason": "bitmap subtitle format not supported" if bitmap else "unsupported subtitle codec",
                "note_ar": (tr("subs.sub_ignored_bitmap", n=nn + 1, codec=codec)
                            if bitmap else tr("subs.sub_ignored_codec", n=nn + 1, codec=codec or tr("subs.unknown_codec"))),
            })
            continue
        jobs.append({"index": idx, "sub_index": nn, "codec": codec, "outputs": outs})
    return jobs, skipped


def _output_args(job: dict) -> list[str]:
    args = []
    for _kind, name, codec_args in job["outputs"]:
        args += ["-map", f"0:{job['index']}", *codec_args, "-bsf:s", _CLAMP_BSF,
                 "-avoid_negative_ts", "disabled", name]
    return args


def _run_pass(movie: Path, jobs: list[dict], out_dir: Path, progress, duration: float | None,
              frac_range, log_name: str) -> tuple[int, str]:
    """One ffmpeg run writing every output of ``jobs``; reports progress, honours cancellation."""
    ff, _fp = config.require_ffmpeg()
    cmd = [ff, "-hide_banner", "-nostdin", "-nostats", "-v", "error", "-y", "-max_error_rate", "1",
           "-copyts", "-progress", "pipe:1", "-i", str(movie)]
    for job in jobs:
        cmd += _output_args(job)
    log_path = out_dir / log_name
    with open(log_path, "wb") as errf:
        proc = util.popen(cmd, cwd=out_dir, stdout=subprocess.PIPE, stderr=errf)
        lines: queue.Queue = queue.Queue()

        def reader():
            try:
                for raw in proc.stdout:
                    lines.put(raw)
            finally:
                lines.put(None)

        thread = threading.Thread(target=reader, daemon=True)
        thread.start()
        last_pct = -1
        try:
            while True:
                progress.check_cancel()          # raises util.Cancelled (process killed below)
                try:
                    raw = lines.get(timeout=0.5)
                except queue.Empty:
                    continue
                if raw is None:
                    break
                line = raw.decode("utf-8", "replace").strip()
                if line.startswith(("out_time_us=", "out_time_ms=")) and duration:
                    try:
                        t = int(line.split("=", 1)[1]) / 1e6
                    except ValueError:
                        continue
                    frac = max(0.0, min(1.0, t / duration))
                    pct = int(frac * 100)
                    if pct != last_pct:
                        last_pct = pct
                        msg = tr("subs.extracting_pct", pct=pct)
                        if frac_range:
                            a, b = frac_range
                            progress.set(fraction=a + (b - a) * frac, message_ar=msg)
                        else:
                            progress.set(message_ar=msg)
            rc = proc.wait()
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            thread.join(timeout=5)
            proc.stdout.close()
    return rc, log_path.read_text(encoding="utf-8", errors="replace")


def _failed_jobs(stderr: str, jobs: list[dict]) -> set[int]:
    """Stream indexes of the jobs that ffmpeg names in its error output."""
    by_index = {j["index"] for j in jobs}
    out_files, k = {}, 0
    for job in jobs:
        for _ in job["outputs"]:
            out_files[k] = job["index"]
            k += 1
    bad = {int(m) for m in re.findall(r"\b[vasdt]?ist#0:(\d+)", stderr)} & by_index
    bad |= {int(m) for m in re.findall(r"'0:(\d+)' for option 'map'", stderr)} & by_index
    for m in re.findall(r"\b(?:out#|[vasdt]?ost#)(\d+)", stderr):
        if int(m) in out_files:
            bad.add(out_files[int(m)])
    return bad


def _outputs_ok(job: dict, out_dir: Path) -> bool:
    return all((out_dir / name).is_file() for _k, name, _a in job["outputs"])


_MAX_CMDLINE = 30000                     # Windows limit is 32767 characters


def _batches(jobs: list[dict], base_len: int) -> list[list[dict]]:
    """Split the jobs so that no ffmpeg command line gets too long (normally one batch)."""
    batches, cur, size = [], [], base_len + 200
    for job in jobs:
        n = sum(len(a) + 3 for a in _output_args(job))
        if cur and size + n > _MAX_CMDLINE:
            batches.append(cur)
            cur, size = [], base_len + 200
        cur.append(job)
        size += n
    if cur:
        batches.append(cur)
    return batches


def _extract_batch(movie: Path, jobs: list[dict], out_dir: Path, progress, duration, frac_range,
                   log_stem: str) -> list[dict]:
    """Run one pass for ``jobs``; on failure re-run without the outputs ffmpeg names (up to 4
    times), else fall back to one run per track. Returns the jobs whose files were written."""
    remaining, log_name = list(jobs), f"{log_stem}.log"
    for attempt in range(1, 6):
        rc, err = _run_pass(movie, remaining, out_dir, progress, duration, frac_range, log_name)
        if rc == 0:
            return [j for j in remaining if _outputs_ok(j, out_dir)]
        progress.log(f"subtitles: ffmpeg failed ({rc}): {err.strip()[-500:]}")
        bad = _failed_jobs(err, remaining)
        if bad and attempt < 5:         # ffmpeg named the culprit(s): run again without them
            remaining = [j for j in remaining if j["index"] not in bad]
            if not remaining:
                return []
            progress.log(f"subtitles: retrying without stream(s) {sorted(bad)}")
            log_name = f"{log_stem}_retry{attempt}.log"
            continue
        break
    progress.log("subtitles: extracting track by track")            # last resort
    done = []
    for j in remaining:
        rc1, err1 = _run_pass(movie, [j], out_dir, progress, duration, frac_range, f"extract_{j['index']}.log")
        if rc1 == 0 and _outputs_ok(j, out_dir):
            done.append(j)
        else:
            progress.log(f"subtitle stream #{j['index']}: extraction failed: {err1.strip()[-300:]}")
    return done


def extract_tracks(movie, probe: dict, out_dir, progress=None, *, force: bool = False,
                   fraction_range: tuple[float, float] | None = None) -> ExtractedTracks:
    """Extract every subtitle track of ``movie`` into ``out_dir`` with ONE ffmpeg pass (split only
    when the command line would exceed the Windows limit, i.e. well over 100 tracks).

    Returns ``{stream index: Path}`` (``.srt`` for text tracks — ASS tracks also keep their
    ``.ass`` copy, see ``.files`` — and ``.sup`` for PGS). Skipped tracks (DVD/DVB bitmaps,
    unknown codecs, failures) are logged and listed in ``.skipped``.

    The result is cached in ``out_dir/tracks.json``: when the movie (path, size, mtime) and its
    subtitle streams did not change and all files exist, nothing is re-extracted (``force=True``
    re-extracts). ``progress`` gets Arabic status messages; its ``fraction`` is only moved when
    ``fraction_range=(a, b)`` is given. Raises ``util.Cancelled`` when the job is cancelled.

    Two jobs extracting into the same ``out_dir`` at the same time (a review and an edit of one
    movie) are serialised: the second one waits and then gets the first one's cached result.
    """
    progress = progress or util.NullProgress()
    movie = Path(movie).resolve()
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    with folder_lock("tracks", out_dir, progress):
        return _extract_tracks(movie, probe, out_dir, progress, force=force, fraction_range=fraction_range)


def _extract_tracks(movie: Path, probe: dict, out_dir: Path, progress, *, force: bool,
                    fraction_range) -> ExtractedTracks:
    subs = _subtitle_streams(probe)
    signature = _movie_signature(movie, subs)

    cached = util.read_json(out_dir / _CACHE_NAME)
    if not force and isinstance(cached, dict) and cached.get("signature") == signature:
        res = load_extracted(out_dir)
        if res is not None and not any(s.get("reason") == "extraction failed" for s in res.skipped):
            progress.log(f"subtitles: {len(res)} extracted track(s) reused from cache")
            return res

    jobs, skipped = _plan_outputs(subs)
    for s in skipped:
        progress.log(f"subtitle stream #{s['index']} ({s['codec']}): skipped, {s['reason']}")
    duration = probe.get("duration")
    try:
        duration = float(duration) if duration else None
    except (TypeError, ValueError):
        duration = None

    (out_dir / _CACHE_NAME).unlink(missing_ok=True)   # an interrupted run must not look complete
    for j in jobs:                      # never mistake a file of an earlier run for a fresh one
        for _kind, name, _a in j["outputs"]:
            for stale in {out_dir / name, (out_dir / name).with_suffix(".srt")}:
                try:
                    stale.unlink(missing_ok=True)
                except OSError:             # locked: ffmpeg will report that output
                    pass
    done: list[dict] = []
    if jobs:
        progress.set(message_ar=tr("subs.extracting"))
        batches = _batches(jobs, len(str(movie)) + len(str(config.require_ffmpeg()[0])))
        progress.log(f"subtitles: extracting {len(jobs)} track(s) in {len(batches)} ffmpeg pass(es)")
        for n, batch in enumerate(batches):
            done += _extract_batch(movie, batch, out_dir, progress, duration, fraction_range,
                                   "extract" if n == 0 else f"extract_b{n + 1}")
        for j in jobs:
            if j not in done:
                skipped.append({"index": j["index"], "sub_index": j["sub_index"], "codec": j["codec"],
                                "reason": "extraction failed",
                                "note_ar": tr("subs.extract_failed", n=j['sub_index'] + 1)})

    files: dict[int, dict[str, Path]] = {}
    for j in done:
        kinds = {kind: out_dir / name for kind, name, _a in j["outputs"]}
        if "ass" in kinds:              # plain-text copy for reading (review / translation)
            srt_path = kinds["ass"].with_suffix(".srt")
            try:
                ass_to_srt(kinds["ass"], srt_path)
                kinds["srt"] = srt_path
            except (OSError, ValueError) as exc:
                progress.log(f"subtitle stream #{j['index']}: ASS -> SRT conversion failed: {exc}")
        files[j["index"]] = kinds
    skipped.sort(key=lambda s: s["index"])
    res = _from_files(files, skipped)
    util.write_json(out_dir / _CACHE_NAME, {"version": _CACHE_VERSION, "signature": signature,
                                            **res.to_json(out_dir)})
    n_text = sum(1 for k in files.values() if "srt" in k)
    n_pgs = sum(1 for k in files.values() if "sup" in k)
    progress.log(f"subtitles: {n_text} text and {n_pgs} PGS track(s) extracted, {len(skipped)} skipped")
    return res


# ----------------------------------------------------------------------------- attachments

_EXT_BY_CODEC = {"mjpeg": ".jpg", "jpeg": ".jpg", "png": ".png", "bmp": ".bmp", "gif": ".gif",
                 "webp": ".webp", "tiff": ".tif", "ttf": ".ttf", "otf": ".otf"}
_MIME_BY_EXT = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".bmp": "image/bmp",
                ".gif": "image/gif", ".webp": "image/webp", ".tif": "image/tiff", ".tiff": "image/tiff",
                ".ttf": "application/x-truetype-font", ".ttc": "application/x-truetype-font",
                ".otf": "application/vnd.ms-opentype", ".woff": "font/woff", ".woff2": "font/woff2"}
_WIN_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


def _base_name(name: str) -> str:
    return re.split(r"[\\/]", str(name or ""))[-1].strip()


def _safe_filename(name: str) -> str:
    """A file name that is safe on Windows (no directories, reserved names or bad characters)."""
    name = re.sub(r'[<>:"|?*\x00-\x1f]', "_", _base_name(name)).strip(" .")
    if not name:
        return ""
    if name.split(".")[0].lower() in _WIN_RESERVED:
        name = "_" + name
    if len(name) > 150:
        stem, ext = os.path.splitext(name)
        ext = ext if len(ext) <= 10 else ""
        name = stem[:150 - len(ext)] + ext
    return name


def _unique(name: str, used: set[str]) -> str:
    stem, ext = os.path.splitext(name)
    cand, n = name, 2
    while cand.lower() in used:
        cand = f"{stem}_{n}{ext}"
        n += 1
    used.add(cand.lower())
    return cand


def extract_attachments(movie, probe: dict, out_dir, progress=None) -> list[dict]:
    """Save the movie's attachments (fonts, other files) and cover art into ``out_dir``.

    Attachments use ``-dump_attachment``; cover art (attached_pic video streams) uses
    ``-map 0:<i> -c copy -frames:v 1``. Returns, in stream order, one dict per saved file:
    ``{"index", "path": Path, "filename", "mimetype", "attached_pic": bool, "codec", "size"}`` where
    ``filename``/``mimetype`` are the original tags (base name only; guessed when missing) to
    re-attach with. Files that could not be saved are logged and left out.
    """
    progress = progress or util.NullProgress()
    movie = Path(movie).resolve()
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    atts = []
    for a in probe.get("attachments") or []:
        try:
            atts.append(dict(a, index=int(a["index"])))
        except (KeyError, TypeError, ValueError):
            continue
    atts.sort(key=lambda a: a["index"])
    if not atts:
        return []
    used: set[str] = set()
    records, dumps, pics = [], [], []
    for a in atts:
        idx, pic = a["index"], bool(a.get("attached_pic"))
        codec = str(a.get("codec") or "").lower()
        ext = _EXT_BY_CODEC.get(codec, ".jpg" if pic else ".bin")
        original = _base_name(a.get("filename") or "")
        local = _safe_filename(original)
        if not local:
            local = f"cover{ext}" if pic else f"attachment_{idx}{ext}"
        elif pic and not os.path.splitext(local)[1]:
            local += ext
        local = _unique(local, used)
        mimetype = (a.get("mimetype") or _MIME_BY_EXT.get(os.path.splitext(local)[1].lower())
                    or "application/octet-stream")
        records.append({"index": idx, "path": out_dir / local, "filename": original or local,
                        "mimetype": mimetype, "attached_pic": pic, "codec": codec})
        if pic:
            pics += ["-map", f"0:{idx}", "-c", "copy", "-frames:v", "1", "-f", "image2", "-update", "1", local]
        else:
            dumps += [f"-dump_attachment:{idx}", local]
    ff, _fp = config.require_ffmpeg()
    for r in records:                    # a leftover file must not pass for a fresh one
        try:
            r["path"].unlink(missing_ok=True)
        except OSError:
            pass
    chunk = 40 * 2                       # keep the Windows command line short
    dump_chunks = [dumps[k:k + chunk] for k in range(0, len(dumps), chunk)] or [[]]
    for n, part in enumerate(dump_chunks):
        outputs = pics if n == 0 else []
        if not part and not outputs:
            continue
        cmd = [ff, "-hide_banner", "-nostdin", "-v", "error", "-y", *part, "-i", str(movie), *outputs]
        rc, _out, err = util.run_text(cmd, cwd=out_dir, timeout=900)
        # without an output file ffmpeg dumps the attachments, then exits 1 ("At least one output
        # file must be specified"): success is judged by the files below
        if rc != 0 and "At least one output file must be specified" not in err:
            progress.log(f"attachments: ffmpeg exit {rc}: {err.strip()[-300:]}")
    saved = []
    for r in records:
        p = r["path"]
        if p.is_file() and p.stat().st_size > 0:
            r["size"] = p.stat().st_size
            saved.append(r)
        else:
            progress.log(f"attachment stream #{r['index']} ({r['filename']}): not saved")
    return saved


# ----------------------------------------------------------------------------- ASS / SSA

_EVENT_KINDS = {k.lower(): k for k in ("Dialogue", "Comment", "Picture", "Sound", "Movie", "Command")}
ASS_FORMAT = ["Layer", "Start", "End", "Style", "Name", "MarginL", "MarginR", "MarginV", "Effect", "Text"]
SSA_FORMAT = ["Marked", "Start", "End", "Style", "Name", "MarginL", "MarginR", "MarginV", "Effect", "Text"]
_FIELD_DEFAULTS = {"layer": "0", "marked": "Marked=0", "style": "Default", "name": "", "actor": "",
                   "marginl": "0", "marginr": "0", "marginv": "0", "effect": ""}
_ASS_TIME_RE = re.compile(r"^\s*(\d+):(\d{1,2}):(\d{1,2})(?:[.,:](\d+))?\s*$")


def parse_ass_time(s: str) -> float:
    """'H:MM:SS.cc' → seconds (any number of fraction digits). Raises ValueError."""
    m = _ASS_TIME_RE.match(str(s))
    if not m:
        raise ValueError(f"bad ASS time: {s!r}")
    h, mi, se, fr = m.groups()
    return int(h) * 3600 + int(mi) * 60 + int(se) + (int(fr) / 10 ** len(fr) if fr else 0.0)


def format_ass_time(t: float) -> str:
    """Seconds → ASS time 'H:MM:SS.cc' (centiseconds, rounded; negative clamped to 0)."""
    cs = int(math.floor(max(0.0, float(t)) * 100 + 0.5 + 1e-9))
    return f"{cs // 360000}:{cs % 360000 // 6000:02d}:{cs % 6000 // 100:02d}.{cs % 100:02d}"


def _split_lines(text: str) -> list[str]:
    return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")


def _is_ssa(lines: list[str]) -> bool:
    for line in lines:
        s = line.strip().lower().replace(" ", "")
        if s.startswith("scripttype:"):
            return "v4.00+" not in s and "v4.00" in s
    return False


def _event_key(line: str) -> str | None:
    key, sep, _rest = line.strip().partition(":")
    return _EVENT_KINDS.get(key.strip().lower()) if sep else None


def _parse_format(line: str) -> list[str]:
    return [f.strip() for f in line.strip().partition(":")[2].split(",")]


def read_ass_events(path) -> list[dict]:
    """Events of an ASS/SSA file's ``[Events]`` section, in file order::

        {"kind": "Dialogue"|"Comment"|..., "start": float, "end": float, "text": str,
         "fields": [raw field strings in the section's Format order]}

    Fields are split by the section's ``Format:`` line (ASS or SSA default when missing); the Text
    field keeps its commas. Lines with unreadable times are skipped."""
    lines = _split_lines(read_text(path))
    names = SSA_FORMAT if _is_ssa(lines) else ASS_FORMAT
    section, events = "", []
    for line in lines:
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            section = s[1:-1].strip().lower()
            continue
        if section != "events" or not s:
            continue
        if s.lower().startswith("format:"):
            names = _parse_format(s)
            continue
        kind = _event_key(s)
        if not kind:
            continue
        rest = s.partition(":")[2].lstrip(" ")
        fields = rest.split(",", len(names) - 1)
        if len(fields) < len(names):
            fields += [""] * (len(names) - len(fields))
        pos = {n.lower(): k for k, n in enumerate(names)}
        try:
            start = parse_ass_time(fields[pos["start"]])
            end = parse_ass_time(fields[pos["end"]])
        except (KeyError, ValueError):
            continue
        text = fields[pos["text"]] if "text" in pos else ""
        events.append({"kind": kind, "start": start, "end": end, "text": text, "fields": fields})
    return events


def _event_line(ev: dict, names: list[str]) -> str:
    pos = {n.lower(): k for k, n in enumerate(names)}
    fields = [str(f) for f in (ev.get("fields") or [])]
    if len(fields) != len(names):
        fields = [_FIELD_DEFAULTS.get(n.lower(), "") for n in names]
    if "start" in pos:
        fields[pos["start"]] = format_ass_time(ev["start"])
    if "end" in pos:
        fields[pos["end"]] = format_ass_time(ev["end"])
    if "text" in pos and "text" in ev:
        fields[pos["text"]] = str(ev["text"]).replace("\r\n", "\\N").replace("\r", "\\N").replace("\n", "\\N")
    return f"{ev.get('kind') or 'Dialogue'}: " + ",".join(fields)


def write_ass_with_events(src, dst, events) -> int:
    """Write ``dst`` = ``src`` with its events replaced by ``events``.

    Everything except the event lines (script info, styles, the Events ``Format:`` line, comments,
    ``[Fonts]`` / ``[Graphics]`` sections ...) is kept verbatim; the new event lines take the place
    of the old ones. ``start``/``end`` are written in ASS time format and ``text`` (if present)
    replaces the Text field; other fields come from the event's ``fields`` (defaults when absent).
    Output is UTF-8 (BOM and line-end style of ``src`` kept); replaced atomically. Returns the
    number of events written."""
    raw = Path(src).read_bytes()
    text = decode_text(raw)
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = _split_lines(text)
    if lines and lines[-1] == "":
        lines.pop()
    names = SSA_FORMAT if _is_ssa(lines) else ASS_FORMAT
    header = end = first_event = fmt_line = None
    for n, line in enumerate(lines):
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            if header is not None and end is None:
                end = n
            if s[1:-1].strip().lower() == "events" and header is None:
                header = n
            continue
        if header is not None and end is None:
            if s.lower().startswith("format:") and fmt_line is None:
                fmt_line = n
                names = _parse_format(s)
            elif first_event is None and _event_key(s):
                first_event = n
    new_lines = [_event_line(ev, names) for ev in events]
    if header is None:
        out = list(lines)
        if out and out[-1].strip():
            out.append("")
        out += ["[Events]", "Format: " + ", ".join(names), *new_lines]
    else:
        end = len(lines) if end is None else end
        if first_event is not None:
            at = first_event
        elif fmt_line is not None:
            at = fmt_line + 1
        else:
            new_lines.insert(0, "Format: " + ", ".join(names))
            at = header + 1
        before = [ln for ln in lines[header + 1:at] if not _event_key(ln)]
        after = [ln for ln in lines[at:end] if not _event_key(ln)]
        out = lines[:header + 1] + before + new_lines + after + lines[end:]
    data = (nl.join(out) + nl).encode("utf-8")
    if raw.startswith(b"\xef\xbb\xbf"):
        data = b"\xef\xbb\xbf" + data
    atomic_write_bytes(dst, data)
    return len(events)


_DRAWING_RE = re.compile(r"\{[^{}]*\\p[1-9]")     # [^{}]: linear on a line of "{" (no block holds "{")
_OVERRIDE_RE = re.compile(r"\{([^{}]*)\}")


def _ass_text_to_plain(text: str) -> str:
    """ASS event text → SRT text: \\N line breaks, italics kept as <i>, other overrides removed."""
    if _DRAWING_RE.search(text):
        return ""                        # vector drawing, not text
    out, italic, pos = [], False, 0
    for m in _OVERRIDE_RE.finditer(text):
        out.append(text[pos:m.start()])
        for tag in m.group(1).split("\\")[1:]:
            tag = tag.strip()
            want = None
            if tag == "i1":
                want = True
            elif tag in ("i0", "i") or tag.startswith("r"):
                want = False
            if want is not None and want != italic:
                out.append("<i>" if want else "</i>")
                italic = want
        pos = m.end()
    out.append(text[pos:])
    if italic:
        out.append("</i>")
    s = "".join(out).replace("\\N", "\n").replace("\\n", " ").replace("\\h", " ")
    s = s.replace("<i></i>", "")
    merged, carry = [], ""
    for ln in (ln.strip() for ln in s.split("\n")):
        if ln == "<i>":                  # a tag alone on a line belongs to its neighbour
            carry += ln
        elif ln == "</i>":
            if merged:
                merged[-1] += ln
        elif ln:
            merged.append(carry + ln)
            carry = ""
    return "\n".join(merged)


def ass_to_srt(ass_path, srt_path) -> int:
    """Plain SRT copy of an ASS/SSA file for reading: Dialogue events only (no comments, no vector
    drawings), sorted by start, exact duplicates (layered signs) removed. Returns the cue count."""
    cues, seen = [], set()
    for ev in read_ass_events(ass_path):
        if ev["kind"] != "Dialogue":
            continue
        text = _ass_text_to_plain(ev["text"])
        if not text:
            continue
        key = (round(ev["start"], 3), round(ev["end"], 3), text)
        if key in seen:
            continue
        seen.add(key)
        cues.append(Cue(ev["start"], ev["end"], text))
    cues.sort(key=lambda c: (c.start, c.end))
    return write_srt(srt_path, cues)
