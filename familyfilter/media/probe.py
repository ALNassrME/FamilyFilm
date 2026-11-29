"""Movie inspection with ffprobe (docs/DESIGN.md §3.1).

``probe(path)`` runs ``ffprobe -v error -show_format -show_streams -show_chapters -of json`` and
returns a compact dict (see `parse_ffprobe` for every key).  Notes:

* The main video is the first video stream that is not cover art (``disposition.attached_pic``);
  cover art and attachment streams (fonts ...) go to ``attachments``; data streams are ignored.
* HDR comes from ``color_transfer`` (smpte2084 -> "pq", arib-std-b67 -> "hlg").  Dolby Vision
  comes from the stream side data "DOVI configuration record"; when a container lost that record
  (e.g. an MP4 remuxed by ffmpeg), the first HEVC packets are scanned for in-band RPU (NAL 62) /
  enhancement-layer (NAL 63) units and the profile is guessed from the RPU header.
* List order of ``audio`` / ``subtitles`` is the ffmpeg relative order (``0:a:k`` / ``0:s:k``);
  ``video["v_index"]`` is the main video's relative index (``0:v:n``).
"""
from __future__ import annotations

import json
import math
import re
import sys
import types
from pathlib import Path

from .. import config, util
from . import nal

TEXT_SUB_CODECS = frozenset({"subrip", "srt", "ass", "ssa", "webvtt", "mov_text", "text"})
IMAGE_SUB_CODECS = frozenset({"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle"})
STILL_IMAGE_CODECS = frozenset({"mjpeg", "png", "bmp", "gif", "webp", "tiff", "jpegls"})
COVER_MIMETYPES = {"mjpeg": ("image/jpeg", "jpg"), "png": ("image/png", "png"), "bmp": ("image/bmp", "bmp"),
                   "gif": ("image/gif", "gif"), "webp": ("image/webp", "webp")}

_SDH_RE = re.compile(r"\bSDH\b|hearing[\s_-]*impaired|closed[\s_-]*captions?|\bHOH\b", re.I)
_SDH_CASE_RE = re.compile(r"\b(?:HI|CC)\b")                       # case-sensitive abbreviations
_FORCED_RE = re.compile(r"\bforc(?:ed|é|és|ee|ees)\b|\bforzad[oa]s?\b|\bforzat[io]\b|\berzwungen\b|"
                        r"\bforçad[oa]s?\b|\bforeign\b|\bإجباري", re.I)
_COMMENT_RE = re.compile(r"comment", re.I)


# ----------------------------------------------------------------------------- small helpers

def _f(value, default=None):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return v if math.isfinite(v) else default          # NaN / inf -> default


def _i(value, default=None):
    try:
        return int(value)
    except (TypeError, ValueError):
        v = _f(value)
        return int(v) if v is not None else default


def _tags(s: dict) -> dict:
    """Stream/format tags with lower-case keys."""
    return {str(k).lower(): v for k, v in (s.get("tags") or {}).items()}


def _tag(s: dict, *names, default=""):
    t = _tags(s)
    for n in names:
        v = t.get(n.lower())
        if v not in (None, ""):
            return str(v)
    return default


def _disp(s: dict, name: str) -> bool:
    return bool((s.get("disposition") or {}).get(name))


def _rate(text) -> float | None:
    """'24000/1001' -> 23.976 (None for 0/0 or garbage)."""
    if not text:
        return None
    try:
        if "/" in str(text):
            n, d = str(text).split("/", 1)
            n, d = float(n), float(d)
            return n / d if d else None
        return float(text)
    except ValueError:
        return None


def _mkv_duration(text) -> float | None:
    """Matroska stream tag DURATION '02:03:04.250000000' -> seconds."""
    if not text:
        return None
    try:
        return util.parse_time(str(text).strip())
    except ValueError:
        return None


def _language(s: dict) -> str:
    return _tag(s, "language", default="und").lower()


# ----------------------------------------------------------------------------- stream mapping

def _dv_from_side_data(s: dict) -> dict | None:
    for sd in s.get("side_data_list") or []:
        if "dovi" in str(sd.get("side_data_type", "")).lower():
            return {"profile": _i(sd.get("dv_profile")), "level": _i(sd.get("dv_level")),
                    "el": bool(_i(sd.get("el_present_flag"), 0)),
                    "bl_compat": _i(sd.get("dv_bl_signal_compatibility_id")),
                    "rpu": bool(_i(sd.get("rpu_present_flag"), 0)),
                    "bl": bool(_i(sd.get("bl_present_flag"), 1)),
                    "source": "config"}
    return None


def _hdr_kind(transfer: str | None) -> str | None:
    t = (transfer or "").lower()
    if t == "smpte2084":
        return "pq"
    if t in ("arib-std-b67", "hlg"):
        return "hlg"
    return None


def _bit_depth(s: dict) -> int | None:
    raw = _i(s.get("bits_per_raw_sample"))
    if raw:
        return raw
    m = re.search(r"p(\d+)(?:le|be)$", s.get("pix_fmt") or "")
    if m:
        return int(m.group(1))
    return 8 if s.get("pix_fmt") else None


def _video(s: dict, v_index: int) -> dict:
    fps = _rate(s.get("avg_frame_rate"))
    if not fps or not (1.0 <= fps <= 400.0):
        fps = _rate(s.get("r_frame_rate"))
    transfer = s.get("color_transfer") or None
    return {"index": _i(s.get("index")), "v_index": v_index, "codec": s.get("codec_name") or "",
            "profile": s.get("profile") or "", "width": _i(s.get("width"), 0), "height": _i(s.get("height"), 0),
            "fps": round(fps, 3) if fps else None, "sar": s.get("sample_aspect_ratio") or "1:1",
            "pix_fmt": s.get("pix_fmt") or "",
            "bit_depth": _bit_depth(s), "transfer": transfer, "primaries": s.get("color_primaries") or None,
            "matrix": s.get("color_space") or None, "range": s.get("color_range") or None,
            "hdr": _hdr_kind(transfer), "dv": _dv_from_side_data(s),
            "start_time": _f(s.get("start_time"), 0.0), "duration": _f(s.get("duration")),
            "frames": _i(s.get("nb_frames")), "language": _language(s), "title": _tag(s, "title"),
            "has_b_frames": _i(s.get("has_b_frames")), "codec_tag": s.get("codec_tag_string") or ""}


def _audio(s: dict) -> dict:
    title = _tag(s, "title")
    return {"index": _i(s.get("index")), "codec": s.get("codec_name") or "", "profile": s.get("profile") or "",
            "channels": _i(s.get("channels"), 0), "layout": s.get("channel_layout") or "",
            "sample_rate": _i(s.get("sample_rate")), "language": _language(s), "title": title,
            "default": _disp(s, "default"), "forced": _disp(s, "forced"),
            "commentary": _disp(s, "comment") or bool(_COMMENT_RE.search(title))}


def _sub_count(s: dict) -> int | None:
    """Number of subtitle packets from nb_frames (MP4) or the mkvmerge statistics tags."""
    n = _i(s.get("nb_frames"))
    if n is None:
        t = _tags(s)
        for k, v in t.items():
            if k == "number_of_frames" or k.startswith("number_of_frames-"):
                n = _i(v)
                break
    return n


def _subtitle(s: dict) -> dict:
    codec = s.get("codec_name") or ""
    title = _tag(s, "title")
    packets = _sub_count(s)
    cues = packets
    if packets is not None and codec in ("hdmv_pgs_subtitle", "mov_text"):
        cues = packets // 2        # PGS: show + clear display sets; mov_text: cue + empty gap samples
    return {"index": _i(s.get("index")), "codec": codec, "text": codec in TEXT_SUB_CODECS,
            "image": codec in IMAGE_SUB_CODECS, "language": _language(s), "title": title,
            "forced": _disp(s, "forced") or bool(_FORCED_RE.search(title)),
            "hearing_impaired": (_disp(s, "hearing_impaired") or _disp(s, "captions")
                                 or bool(_SDH_RE.search(title)) or bool(_SDH_CASE_RE.search(title))),
            "default": _disp(s, "default"), "commentary": _disp(s, "comment") or bool(_COMMENT_RE.search(title)),
            "cues": cues, "packets": packets}


def _attachment(s: dict, attached_pic: bool) -> dict:
    codec = s.get("codec_name") or ""
    filename = _tag(s, "filename")
    mimetype = _tag(s, "mimetype")
    if attached_pic:
        mime, ext = COVER_MIMETYPES.get(codec, ("image/jpeg", "jpg"))
        filename = filename or f"cover.{ext}"
        mimetype = mimetype or mime
    att = {"index": _i(s.get("index")), "codec": codec, "filename": filename, "mimetype": mimetype,
           "attached_pic": attached_pic}
    if attached_pic:
        att.update(width=_i(s.get("width")), height=_i(s.get("height")))
    return att


def _pick_main_video(videos: list[dict]) -> dict | None:
    real = [s for s in videos if not _disp(s, "attached_pic")]
    moving = [s for s in real if (s.get("codec_name") or "") not in STILL_IMAGE_CODECS]
    return (moving or real or [None])[0]


def parse_ffprobe(raw: dict, path) -> dict:
    """Map ffprobe's JSON (`-show_format -show_streams -show_chapters`) to the probe() dict."""
    fmt = raw.get("format") or {}
    streams = sorted(raw.get("streams") or [], key=lambda s: _i(s.get("index"), 0))
    videos = [s for s in streams if s.get("codec_type") == "video"]
    main = _pick_main_video(videos)
    video = _video(main, videos.index(main)) if main is not None else None

    audio = [_audio(s) for s in streams if s.get("codec_type") == "audio"]
    subtitles = [_subtitle(s) for s in streams if s.get("codec_type") == "subtitle"]
    attachments = []
    for s in streams:
        if s.get("codec_type") == "attachment":
            attachments.append(_attachment(s, False))
        elif s.get("codec_type") == "video" and _disp(s, "attached_pic"):
            attachments.append(_attachment(s, True))

    chapters = []
    for c in raw.get("chapters") or []:
        start, end = _f(c.get("start_time")), _f(c.get("end_time"))
        if start is None:
            continue
        chapters.append({"start": start, "end": end if end is not None else start, "title": _tag(c, "title")})
    chapters.sort(key=lambda c: c["start"])

    duration = _f(fmt.get("duration"))
    if not duration:
        cands = [_f(s.get("duration")) for s in streams] + [_mkv_duration(_tag(s, "duration")) for s in streams]
        cands = [d for d in cands if d]
        duration = max(cands) if cands else 0.0
    p = Path(path)
    size = _i(fmt.get("size"))
    if size is None:
        try:
            size = p.stat().st_size
        except OSError:
            size = 0
    try:
        abspath = str(p.resolve())
    except OSError:
        abspath = str(p)
    return {"path": abspath, "size": size, "duration": duration, "start_time": _f(fmt.get("start_time"), 0.0),
            "format": fmt.get("format_name") or "", "title": _tag(fmt, "title"),
            "bit_rate": _i(fmt.get("bit_rate")), "video": video, "audio": audio, "subtitles": subtitles,
            "attachments": attachments, "chapters": chapters}


def _bl_compat_guess(profile: int | None, hdr: str | None, transfer: str | None) -> int | None:
    if profile == 8:
        return {"pq": 1, "hlg": 4}.get(hdr, 2 if (transfer or "") in ("bt709", "bt1361e", "smpte170m") else None)
    return {7: 6, 5: 0, 4: 2}.get(profile)


def _dv_from_bitstream(path, video: dict) -> dict | None:
    """In-band Dolby Vision detection for HEVC streams without a DOVI configuration record."""
    found = nal.scan_dolby_vision(path, stream=str(video["index"]))
    if not found or not (found["rpu"] or found["el"]):
        return None
    profile = found["profile"]
    if profile is None:
        profile = 7 if found["el"] else 8
    return {"profile": profile, "level": None, "el": bool(found["el"]),
            "bl_compat": _bl_compat_guess(profile, video.get("hdr"), video.get("transfer")),
            "rpu": bool(found["rpu"]), "bl": True, "source": "rpu"}


# ----------------------------------------------------------------------------- public API

def probe(path) -> dict:
    """Inspect a movie with ffprobe.  Returns::

        {"path", "size", "duration", "start_time", "format", "title", "bit_rate",
         "video": {"index", "v_index", "codec", "profile", "width", "height", "fps", "pix_fmt",
                   "bit_depth", "transfer", "primaries", "matrix", "range", "hdr": "pq"|"hlg"|None,
                   "dv": {"profile", "level", "el", "bl_compat", "rpu", "bl", "source"}|None,
                   "start_time", "duration", "frames", "language", "title",
                   "has_b_frames" (reorder depth, None = unknown), "codec_tag"} | None,
         "audio": [{"index", "codec", "profile", "channels", "layout", "sample_rate", "language",
                    "title", "default", "forced", "commentary"}],
         "subtitles": [{"index", "codec", "text", "image", "language", "title", "forced",
                        "hearing_impaired", "default", "commentary", "cues", "packets"}],
         "attachments": [{"index", "codec", "filename", "mimetype", "attached_pic"}],
         "chapters": [{"start", "end", "title"}]}

    Raises FileNotFoundError for a missing file and util.FFError when ffprobe fails.
    """
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(str(p))
    ffprobe = config.require_ffmpeg()[1]
    rc, out, err = util.run_text([ffprobe, "-v", "error", "-show_format", "-show_streams", "-show_chapters",
                                  "-of", "json", str(p)], timeout=600)
    if rc != 0 or not out.strip():
        raise util.FFError("ffprobe failed", err[-3000:])
    try:
        raw = json.loads(out)
    except json.JSONDecodeError as exc:
        raise util.FFError("ffprobe returned invalid JSON", str(exc)) from exc
    info = parse_ffprobe(raw, p)
    v = info["video"]
    if v is not None and v["dv"] is None and v["codec"] == "hevc":
        try:
            v["dv"] = _dv_from_bitstream(p, v)
        except (OSError, util.FFError, ValueError):
            v["dv"] = None
    if v is not None and v["dv"] and v["hdr"] is None and v["dv"].get("bl_compat") == 0:
        v["hdr"] = "pq"                              # profile 5: IPT-PQ base layer, still PQ-coded
    return info


class _CallableModule(types.ModuleType):
    """Lets ``from familyfilter.media import probe; probe(path)`` work as well as ``probe.probe(path)``."""

    def __call__(self, path):
        return probe(path)


sys.modules[__name__].__class__ = _CallableModule
