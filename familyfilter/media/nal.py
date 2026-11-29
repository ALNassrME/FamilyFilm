"""NAL-level access to the video stream inside MKV/MP4 files (docs/DESIGN.md §3.2).

Proven with the prototypes nalprobe and the prototype cutter (access_units / patch), DESIGN.md introduction:

* ffprobe gives every video packet's ``pos``/``size``.  In MP4 ``pos`` points at the sample data,
  in Matroska at the block header (usually 4 bytes before the data).  The NAL data is located by
  trying offsets 0..16 and accepting the first one where walking 4-byte big-endian length-prefixed
  NAL units consumes **exactly** ``size`` bytes (fallback: search the HEVC/H.264 access unit
  delimiter).
* HEVC: ``type = (b0 >> 1) & 0x3F``; IDR 19/20, CRA 21, BLA 16-18.  Dolby Vision dual-layer single
  track: enhancement-layer NALs are wrapped in NAL type 63, the inner NAL header starts 2 bytes
  after the outer one; they are reported with layer ``"EL"`` and the offset of the **inner**
  header byte.  NAL 62 is the Dolby Vision RPU (reported, never modified).
* H.264: ``type = b0 & 0x1F``; 5 = IDR, 1 = non-IDR slice.
* ``patch_cra_to_bla`` rewrites every slice NAL of type 21 (BL and EL) of the target access units
  to BLA_W_LP: ``b = (b & 0x81) | (16 << 1)`` -- after validating *all* targets first.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from .. import config, util

# HEVC NAL unit types
HEVC_BLA = frozenset({16, 17, 18})      # BLA_W_LP, BLA_W_RADL, BLA_N_LP
HEVC_IDR = frozenset({19, 20})          # IDR_W_RADL, IDR_N_LP
HEVC_CRA = 21
HEVC_BLA_W_LP = 16
HEVC_RPU = 62                           # Dolby Vision RPU (UNSPEC62)
HEVC_EL = 63                            # Dolby Vision enhancement layer wrapper (UNSPEC63)
# H.264 NAL unit types
AVC_NON_IDR = 1
AVC_IDR = 5

# access unit delimiters as they appear with a 4-byte length prefix (fallback locator)
AUD_HEVC = bytes([0, 0, 0, 3, 0x46, 0x01])
AUD_AVC = bytes([0, 0, 0, 2, 0x09])

MAX_HEADER_OFFSET = 16                  # container bytes that may precede the NAL data at `pos`


class PatchError(RuntimeError):
    """patch_cra_to_bla() validation failed; nothing was written.  `.reports` lists every target."""

    def __init__(self, message: str, reports: list[dict]):
        super().__init__(message)
        self.reports = reports


# ----------------------------------------------------------------------------- helpers

def _codec(codec) -> str:
    c = (codec or "").lower()
    if c in ("hevc", "h265", "h.265", "hvc1", "hev1", "dvh1", "dvhe"):
        return "hevc"
    if c in ("h264", "avc", "avc1", "h.264"):
        return "h264"
    return c


def _ffprobe() -> Path:
    return config.require_ffmpeg()[1]


def _num(value):
    """ffprobe JSON number/string -> float, or None for missing / 'N/A'."""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _unescape(data: bytes) -> bytes:
    """Remove H.264/HEVC emulation prevention bytes (00 00 03 -> 00 00)."""
    return data.replace(b"\x00\x00\x03", b"\x00\x00")


class _Bits:
    """Minimal MSB-first bit reader with Exp-Golomb support (raises IndexError at the end)."""

    def __init__(self, data: bytes):
        self.data = data
        self.pos = 0

    def u(self, n: int) -> int:
        v = 0
        for _ in range(n):
            byte = self.data[self.pos >> 3]
            v = (v << 1) | ((byte >> (7 - (self.pos & 7))) & 1)
            self.pos += 1
        return v

    def ue(self) -> int:
        zeros = 0
        while self.u(1) == 0:
            zeros += 1
            if zeros > 31:
                raise ValueError("invalid Exp-Golomb code")
        return (1 << zeros) - 1 + self.u(zeros)


# ----------------------------------------------------------------------------- NAL walking

def walk_nals(data: bytes, codec: str, base: int = 0, strict: bool = True):
    """Walk 4-byte length-prefixed NAL units in `data`.

    Returns a list of ``(nal_type, abs_header_offset, layer, payload_start, payload_end)`` where
    ``abs_header_offset = base + index`` of the NAL header byte (of the *inner* header for a Dolby
    Vision EL NAL wrapped in type 63) and ``payload_start/end`` index the NAL bytes in `data`
    (starting at that header).  With ``strict`` the walk must consume exactly ``len(data)`` bytes
    and every header must be plausible, else None is returned; without it the units parsed before
    the first inconsistency are returned.
    """
    codec = _codec(codec)
    hevc = codec == "hevc"
    min_len = 2 if hevc else 1
    out, j, n = [], 0, len(data)
    while j + 4 <= n:
        size = int.from_bytes(data[j:j + 4], "big")
        h = j + 4
        if size < min_len or h + size > n:
            return None if strict else out
        b0 = data[h]
        if b0 & 0x80:                                   # forbidden_zero_bit
            return None if strict else out
        if hevc:
            if (data[h + 1] & 0x07) == 0:               # nuh_temporal_id_plus1 must be >= 1
                return None if strict else out
            typ = (b0 >> 1) & 0x3F
            if typ == HEVC_EL and size > 4:             # Dolby Vision EL NAL wrapped in UNSPEC63
                out.append(((data[h + 2] >> 1) & 0x3F, base + h + 2, "EL", h + 2, h + size))
            else:
                out.append((typ, base + h, "BL", h, h + size))
        else:
            typ = b0 & 0x1F
            if typ == 0:
                return None if strict else out
            out.append((typ, base + h, "BL", h, h + size))
        j = h + size
    if j != n:
        return None if strict else out
    return out


def _read_packet_nals(f, pos: int, size: int, codec: str, strict: bool = False):
    """Locate and walk the NAL units of one container packet (open binary file `f`).

    Returns ``(units, data, data_offset)`` -- `units` as from walk_nals() relative to `data`
    (the packet's NAL bytes) and `data_offset` the absolute file offset of ``data[0]`` -- or None.
    """
    if pos is None or size is None or size <= 0:
        return None
    f.seek(pos)
    buf = f.read(size + MAX_HEADER_OFFSET)
    for off in range(0, MAX_HEADER_OFFSET + 1):
        data = buf[off:off + size]
        if len(data) != size:
            break
        units = walk_nals(data, codec, base=pos + off, strict=True)
        if units:
            return units, data, pos + off
    if strict:
        return None
    # fallback (as nalprobe): find the access unit delimiter near `pos` and walk from there
    f.seek(pos)
    head = f.read(48)
    aud = AUD_HEVC if _codec(codec) == "hevc" else AUD_AVC
    k = head.find(aud)
    if k < 0:
        return None
    f.seek(pos + k)
    data = f.read(size)
    units = walk_nals(data, codec, base=pos + k, strict=False)
    return (units, data, pos + k) if units else None


def nal_units(path, pos, size, codec) -> list[tuple]:
    """NAL units of the container packet at file offset `pos` with payload `size`.

    Returns ``[(nal_type, abs_offset_of_header_byte, layer), ...]`` with layer "BL" or "EL"
    (Dolby Vision enhancement layer wrapped in NAL 63: inner type, offset of the inner header).
    An empty list means the packet could not be parsed (e.g. MPEG-TS input, header stripping).
    """
    with open(path, "rb") as f:
        res = _read_packet_nals(f, int(pos), int(size), codec)
    if not res:
        return []
    return [(t, off, layer) for t, off, layer, _s, _e in res[0]]


# ----------------------------------------------------------------------------- slice types

def _hevc_slice_kind(nal: bytes, nal_type: int) -> str:
    """'I' / 'P' (P or B) from the slice_type of a non-IRAP HEVC slice; '?' if unparsable."""
    try:
        br = _Bits(_unescape(nal[2:48]))
        first_slice = br.u(1)
        if 16 <= nal_type <= 23:
            br.u(1)                                   # no_output_of_prior_pics_flag
        br.ue()                                       # slice_pic_parameter_set_id
        if not first_slice:
            return "?"                                # address needs the SPS; not the AU's first slice
        # num_extra_slice_header_bits (PPS) is assumed 0, as for virtually all encoders
        st = br.ue()
    except (IndexError, ValueError):
        return "?"
    return {0: "P", 1: "P", 2: "I"}.get(st, "?")


def _avc_slice_kind(nal: bytes) -> str:
    """'I' / 'P' (P, B, SP) from the slice header of an H.264 slice NAL; '?' if unparsable."""
    try:
        br = _Bits(_unescape(nal[1:48]))
        br.ue()                                       # first_mb_in_slice
        st = br.ue()
    except (IndexError, ValueError):
        return "?"
    if st > 9:
        return "?"
    return "I" if st % 5 in (2, 4) else "P"


def _classify(units, data: bytes, codec: str) -> str:
    codec = _codec(codec)
    for typ, _off, layer, s, e in units:
        if layer != "BL":
            continue
        if codec == "hevc":
            if typ >= 32:
                continue
            if typ in HEVC_IDR:
                return "IDR"
            if typ == HEVC_CRA:
                return "CRA"
            if typ in HEVC_BLA:
                return "BLA"
            if typ <= 9:
                return _hevc_slice_kind(data[s:e], typ)
            return "?"
        if codec == "h264":
            if typ == AVC_IDR:
                return "IDR"
            if typ in (AVC_NON_IDR, 2):
                return _avc_slice_kind(data[s:e])
            continue
        return "?"
    return "?"


def _slice_type_f(f, pkt: dict, codec: str) -> str:
    res = _read_packet_nals(f, pkt.get("pos"), pkt.get("size"), codec)
    if not res:
        return "?"
    units, data, _off = res
    return _classify(units, data, codec)


def slice_type(path, pkt, codec) -> str:
    """Picture type of the packet `pkt` (a dict from packets() with ``pos`` and ``size``).

    HEVC: "IDR" (19/20), "CRA" (21), "BLA" (16-18), else "I" or "P" from the first slice header
    ("P" covers P and B pictures).  H.264: "IDR" (5), else "I" or "P".  "?" when unknown.
    """
    with open(path, "rb") as f:
        return _slice_type_f(f, pkt, codec)


# ----------------------------------------------------------------------------- packets

def _read_raw_packets(path, start: float, end: float, stream, *, genpts: bool = False) -> list[dict]:
    args = [_ffprobe(), "-v", "error"] + (["-fflags", "+genpts"] if genpts else []) + [
        "-read_intervals", f"{start:.6f}%{end:.6f}", "-select_streams", str(stream),
        "-show_entries", "packet=pts_time,dts_time,pos,size,flags", "-of", "json", str(path)]
    rc, out, err = util.run_text(args, timeout=900)
    if rc != 0:
        raise util.FFError("ffprobe failed reading packets", err[-3000:])
    try:
        return json.loads(out or "{}").get("packets", [])
    except json.JSONDecodeError as exc:
        raise util.FFError("ffprobe returned invalid JSON", str(exc)) from exc


def packets(path, a, b, stream="V:0", *, need_dts: bool = True, margin: float = 1.0) -> list[dict]:
    """Video (or other) packets of `stream` whose pts lies in [a, b], in file (decode) order.

    Each item: ``{"pts", "dts", "pos", "size", "key", "discard"}`` (seconds / bytes / bools).
    Only packets with numeric pts and dts are returned (``need_dts=False`` also keeps packets
    without a dts, e.g. the first packets of a Matroska file, with ``dts=None``).
    `stream` is an ffprobe stream specifier; the default ``"V:0"`` is the first video stream that
    is not cover art (same as ``"v:0"`` for normal files); ``str(probe["video"]["index"])`` works too.

    ffprobe seeks to the keyframe before ``a - margin`` and stops at the first packet with
    ``pts >= b + margin``; the margins make the result complete despite B-frame reordering.
    Containers that store no presentation time (AVI with B-frames: ``pts`` N/A for most packets,
    keyframes included) are read again with ``-fflags +genpts`` -- the timestamps a lossless MKV
    copy gets (cutter.remux_source) -- instead of silently returning no keyframe.
    """
    a, b = float(a), float(b)
    raw = _read_raw_packets(path, max(0.0, a - margin), b + margin, stream)
    if any(p.get("pts_time") in (None, "N/A") and p.get("dts_time") not in (None, "N/A") for p in raw):
        raw = _read_raw_packets(path, max(0.0, a - margin), b + margin, stream, genpts=True)
    res = []
    for p in raw:
        pts, dts = _num(p.get("pts_time")), _num(p.get("dts_time"))
        if pts is None or (need_dts and dts is None):
            continue
        if not (a - 1e-6 <= pts <= b + 1e-6):
            continue
        pos, size = _num(p.get("pos")), _num(p.get("size"))
        flags = p.get("flags") or ""
        res.append({"pts": pts, "dts": dts, "pos": int(pos) if pos is not None else None,
                    "size": int(size) if size is not None else 0,
                    "key": "K" in flags, "discard": "D" in flags})
    return res


def keyframes(path, a, b, codec, stream="V:0") -> list[dict]:
    """Keyframes with pts in [a, b], sorted by pts: ``[{"pts", "dts", "type", "pos", "size"}]``.

    ``type`` is IDR/CRA/BLA (HEVC) or IDR/I (H.264), "?" when the packet cannot be parsed.
    Keyframes the container marks as *discard* (MP4 edit-list pre-roll) are never shown and are
    skipped.  ``dts`` may be None for the very first packets of a Matroska file.
    """
    pk = packets(path, a, b, stream, need_dts=False)
    res = []
    with open(path, "rb") as f:
        for p in pk:
            if not p["key"] or p["discard"]:
                continue
            res.append({"pts": p["pts"], "dts": p["dts"], "type": _slice_type_f(f, p, codec),
                        "pos": p["pos"], "size": p["size"]})
    res.sort(key=lambda k: k["pts"])
    return res


def first_key_pts(path, stream="V:0", count: int = 60) -> float | None:
    """Smallest pts among the keyframes within the first `count` packets (as the prototype cutter)."""
    args = [_ffprobe(), "-v", "error", "-select_streams", str(stream), "-read_intervals", f"%+#{int(count)}",
            "-show_entries", "packet=pts_time,flags", "-of", "json", str(path)]
    rc, out, err = util.run_text(args, timeout=300)
    if rc != 0:
        raise util.FFError("ffprobe failed reading packets", err[-3000:])
    keys = [_num(p.get("pts_time")) for p in json.loads(out or "{}").get("packets", [])
            if "K" in (p.get("flags") or "")]
    keys = [k for k in keys if k is not None]
    return min(keys) if keys else None


# ----------------------------------------------------------------------------- CRA -> BLA patch

def _au_report(target, key, units):
    """Validate one target access unit -> (report dict, list of (offset, layer) to patch, error)."""
    rep = {"target": float(target), "pts": key["pts"] if key else None, "pos": key["pos"] if key else None,
           "before": None, "after": None, "patched_bl": 0, "patched_el": 0, "status": "error"}
    if units is None:
        return rep, [], f"target {target:.3f}: keyframe packet at pos {key['pos']} cannot be parsed"
    bl = sorted({t for t, _o, layer in units if layer == "BL" and t < 32})
    if not bl:
        return rep, [], f"target {target:.3f}: no base-layer slice in the keyframe"
    s = set(bl)
    if s == {HEVC_CRA}:
        fix = [(off, layer) for t, off, layer in units if t == HEVC_CRA]
        rep.update(before="CRA", after="BLA", status="to_patch",          # "patched" once written
                   patched_bl=sum(1 for _o, layer in fix if layer == "BL"),
                   patched_el=sum(1 for _o, layer in fix if layer == "EL"))
        return rep, fix, None
    if s <= HEVC_IDR:
        rep.update(before="IDR", after="IDR", status="unchanged")
        return rep, [], None
    if s <= HEVC_BLA:
        rep.update(before="BLA", after="BLA", status="unchanged")       # already patched (re-run)
        return rep, [], None
    return rep, [], f"target {target:.3f}: keyframe has mixed/unexpected slice types {bl}"


def patch_cra_to_bla(path_out, pts_targets, codec, *, stream="V:0", tolerance: float = 0.006,
                     packet_list: list[dict] | None = None) -> list[dict]:
    """Turn the CRA keyframes at `pts_targets` (output timeline) into BLA_W_LP, in place.

    Every target must be exactly one keyframe (|pts - target| < tolerance) whose base-layer slices
    are all CRA (21) -- patched, BL and Dolby Vision EL -- or all IDR (19/20) / already BLA
    (no change).  All targets are validated before the first byte is written; on any problem
    PatchError is raised and the file is untouched.  HEVC only (other codecs: nothing to do).

    Returns one report per target: ``{"target", "pts", "pos", "before", "after", "patched_bl",
    "patched_el", "status": "patched"|"unchanged"|"skipped"}``.  On failure the PatchError's
    ``.reports`` hold "to_patch" (valid, not written) or "error" per target.
    ``packet_list`` (optional) replaces the ffprobe packet scan (used by tests).
    """
    codec = _codec(codec)
    targets = [float(t) for t in pts_targets]
    if codec != "hevc":
        return [{"target": t, "pts": None, "pos": None, "before": None, "after": None, "patched_bl": 0,
                 "patched_el": 0, "status": "skipped"} for t in targets]
    reports, plan, errors = [], {}, []
    with open(path_out, "rb") as f:
        for t in targets:
            pk = packet_list if packet_list is not None else packets(
                path_out, t - 0.25, t + 0.25, stream, need_dts=False)
            keys = [p for p in pk if p.get("key") and abs(p["pts"] - t) < tolerance]
            if len(keys) != 1:
                reports.append({"target": t, "pts": None, "pos": None, "before": None, "after": None,
                                "patched_bl": 0, "patched_el": 0, "status": "error"})
                errors.append(f"target {t:.3f}: expected one keyframe, found "
                              f"{[round(p['pts'], 3) for p in keys] or 'none'}")
                continue
            key = keys[0]
            res = _read_packet_nals(f, key["pos"], key["size"], codec, strict=True)
            units = [(ty, off, layer) for ty, off, layer, _s, _e in res[0]] if res else None
            rep, fix, err = _au_report(t, key, units)
            reports.append(rep)
            if err:
                errors.append(err)
                continue
            for off, _layer in fix:                 # verify the bytes once more before any write
                f.seek(off)
                if ((f.read(1)[0] >> 1) & 0x3F) != HEVC_CRA:
                    errors.append(f"target {t:.3f}: byte at {off} is not a CRA NAL header")
            plan[key["pos"]] = fix                  # several targets on one keyframe: patch once
    if errors:
        raise PatchError("CRA->BLA patch refused (nothing written): " + "; ".join(errors), reports)
    if any(plan.values()):
        with open(path_out, "r+b") as f:
            for fix in plan.values():
                for off, _layer in fix:
                    f.seek(off)
                    b = f.read(1)[0]
                    f.seek(off)
                    f.write(bytes([(b & 0x81) | (HEVC_BLA_W_LP << 1)]))
            f.flush()
            os.fsync(f.fileno())
    for rep in reports:
        if rep["status"] == "to_patch":
            rep["status"] = "patched"
    return reports


# ----------------------------------------------------------------------------- Dolby Vision RPU

def rpu_header(nal: bytes) -> dict | None:
    """Parse the header of a Dolby Vision RPU NAL (HEVC type 62; `nal` starts at its 2-byte header).

    Returns the fields FFmpeg's dovi_rpudec reads (rpu_type, rpu_format, vdr_rpu_profile, ...,
    el_spatial_resampling_filter_flag, disable_residual_flag) or None if it is not an RPU.
    """
    if len(nal) < 4 or ((nal[0] >> 1) & 0x3F) != HEVC_RPU:
        return None
    data = _unescape(bytes(nal[2:]))
    if not data or data[0] != 0x19:               # rpu_nal_prefix
        return None
    br = _Bits(data[1:])
    try:
        h = {"rpu_type": br.u(6), "rpu_format": br.u(11)}
        if h["rpu_type"] != 2:
            return h
        h["vdr_rpu_profile"] = br.u(4)
        h["vdr_rpu_level"] = br.u(4)
        h["vdr_seq_info_present"] = br.u(1)
        if not h["vdr_seq_info_present"]:
            return h
        h["chroma_resampling_explicit_filter_flag"] = br.u(1)
        h["coef_data_type"] = br.u(2)
        h["coef_log2_denom"] = br.ue() if h["coef_data_type"] == 0 else 32
        h["vdr_rpu_normalized_idc"] = br.u(2)
        h["bl_video_full_range_flag"] = br.u(1)
        if (h["rpu_format"] & 0x700) == 0:
            h["bl_bit_depth"] = br.ue() + 8
            el = br.ue()
            h["el_bit_depth"] = (el & 0xFF) + 8
            h["vdr_bit_depth"] = br.ue() + 8
            h["spatial_resampling_filter_flag"] = br.u(1)
            br.u(3)                               # reserved / dm compression
            h["el_spatial_resampling_filter_flag"] = br.u(1)
            h["disable_residual_flag"] = br.u(1)
    except (IndexError, ValueError):
        return None
    return h


def dv_profile_from_rpu(h: dict | None) -> int | None:
    """Dolby Vision profile guessed from an RPU header (same rules as FFmpeg's guess_profile)."""
    if not h or h.get("rpu_type") != 2:
        return None
    prof = h.get("vdr_rpu_profile")
    if prof == 0:
        return 5 if h.get("bl_video_full_range_flag") else None
    if prof == 1:
        if "disable_residual_flag" not in h:
            return None
        if h.get("el_spatial_resampling_filter_flag") and not h.get("disable_residual_flag"):
            return 7 if h.get("vdr_bit_depth") == 12 else 4
        return 8
    return None


def scan_dolby_vision(path, stream="V:0", count: int = 3) -> dict | None:
    """Look for in-band Dolby Vision in the first `count` packets of an HEVC stream.

    For files whose container lost the DOVI configuration record (e.g. a remuxed MP4).
    Returns ``{"rpu": bool, "el": bool, "profile": int|None, "rpu_header": dict|None}`` or None
    when the packets cannot be read.
    """
    args = [_ffprobe(), "-v", "error", "-select_streams", str(stream), "-read_intervals", f"%+#{int(count)}",
            "-show_entries", "packet=pos,size", "-of", "json", str(path)]
    rc, out, _err = util.run_text(args, timeout=120)
    if rc != 0:
        return None
    pk = json.loads(out or "{}").get("packets", [])
    found = {"rpu": False, "el": False, "profile": None, "rpu_header": None}
    parsed = False
    with open(path, "rb") as f:
        for p in pk:
            pos, size = _num(p.get("pos")), _num(p.get("size"))
            if pos is None or size is None:
                continue
            res = _read_packet_nals(f, int(pos), int(size), "hevc")
            if not res:
                continue
            parsed = True
            units, data, _off = res
            for typ, _o, layer, s, e in units:
                if layer == "EL":
                    found["el"] = True
                elif typ == HEVC_RPU:
                    found["rpu"] = True
                    if found["rpu_header"] is None:
                        h = rpu_header(data[s:e])
                        if h and h.get("rpu_type") == 2:
                            found["rpu_header"] = h
                            found["profile"] = dv_profile_from_rpu(h)
    return found if parsed else None
