"""Tests for familyfilter.media (probe, nal, frames, detect) and tests/make_test_media.py.

* Crafted-byte tests (no ffmpeg needed): NAL walking/locating, Dolby Vision EL (NAL 63) and RPU,
  slice types, the CRA->BLA patch with all-or-nothing validation, ffprobe JSON mapping, helpers.
* Synthetic media (tests/make_test_media.py, cached in %TEMP%/familyfilter_test_media or
  $FF_TEST_MEDIA_DIR): H.264 open GOP + SRT/ASS/font/chapters, HEVC open GOP (CRA) + 5.1 audio.
* The real 4K Dolby Vision profile 8 MP4 excerpt (tests/__init__.py: tests/media or
  $FAMILYFILTER_TEST_MP4; read-only; skipped when missing).

Run:  .venv/Scripts/python.exe -m unittest tests.test_media -v
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

from familyfilter import config, util  # noqa: E402
from familyfilter.media import detect, frames, nal  # noqa: E402
from familyfilter.media import probe as probe_mod  # noqa: E402
from familyfilter.media.probe import parse_ffprobe, probe  # noqa: E402

import make_test_media  # noqa: E402

import tests  # noqa: E402  (real media locations, the test language)
REAL_MP4 = tests.REAL_MP4                                   # tests/media/hdr_dv_excerpt.mp4 or FAMILYFILTER_TEST_MP4
MEDIA_DIR = Path(os.environ.get("FF_TEST_MEDIA_DIR", Path(tempfile.gettempdir()) / "familyfilter_test_media"))
HAVE_FFMPEG = bool(config.tools().get("ffmpeg") and config.tools().get("ffprobe"))


# ============================================================================ crafted-byte helpers

def hnal(typ: int, body: bytes = b"\xaf\x88\x10\x42", layer: int = 0, tid: int = 1) -> bytes:
    """An HEVC NAL unit (2-byte header + body)."""
    return bytes([(typ << 1) | (layer >> 5), ((layer & 0x1F) << 3) | tid]) + body


def el(inner_type: int, body: bytes = b"\xaf\x88\x10\x42") -> bytes:
    """A Dolby Vision enhancement-layer NAL wrapped in UNSPEC63."""
    return hnal(63, hnal(inner_type, body, layer=1))


def lp(*nals: bytes) -> bytes:
    """4-byte length-prefixed NAL units (MP4/MKV sample format)."""
    return b"".join(len(n).to_bytes(4, "big") + n for n in nals)


def avc(typ: int, body: bytes = b"\x88\x84\x21", ref_idc: int = 3) -> bytes:
    return bytes([(ref_idc << 5) | typ]) + body


class BitWriter:
    def __init__(self):
        self.bits: list[int] = []

    def u(self, n: int, v: int):
        self.bits += [(v >> (n - 1 - i)) & 1 for i in range(n)]

    def ue(self, v: int):
        x = v + 1
        self.u(x.bit_length() - 1, 0)
        self.u(x.bit_length(), x)

    def to_bytes(self) -> bytes:
        bits = self.bits + [1]                       # rbsp_stop_one_bit
        bits += [0] * (-len(bits) % 8)
        return bytes(int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8))


def add_epb(rbsp: bytes) -> bytes:
    out, zeros = bytearray(), 0
    for b in rbsp:
        if zeros >= 2 and b <= 3:
            out.append(3)
            zeros = 0
        out.append(b)
        zeros = zeros + 1 if b == 0 else 0
    return bytes(out)


def rpu_nal(profile: int = 1, full_range: int = 0, el_spatial: int = 0, disable_residual: int = 1,
            vdr_depth: int = 12, rpu_format: int = 18) -> bytes:
    w = BitWriter()
    w.u(6, 2)                     # rpu_type
    w.u(11, rpu_format)
    w.u(4, profile)               # vdr_rpu_profile
    w.u(4, 0)                     # vdr_rpu_level
    w.u(1, 1)                     # vdr_seq_info_present_flag
    w.u(1, 0)                     # chroma_resampling_explicit_filter_flag
    w.u(2, 0)                     # coef_data_type
    w.ue(23)                      # coef_log2_denom
    w.u(2, 1)                     # vdr_rpu_normalized_idc
    w.u(1, full_range)            # bl_video_full_range_flag
    w.ue(2)                       # bl_bit_depth_minus8
    w.ue(2)                       # el_bit_depth_minus8
    w.ue(vdr_depth - 8)           # vdr_bit_depth_minus8
    w.u(1, 0)                     # spatial_resampling_filter_flag
    w.u(3, 0)                     # reserved
    w.u(1, el_spatial)            # el_spatial_resampling_filter_flag
    w.u(1, disable_residual)      # disable_residual_flag
    w.u(16, 0)                    # some zero payload (forces emulation prevention bytes)
    w.u(8, 1)
    return hnal(62, add_epb(b"\x19" + w.to_bytes()))


def sha1(path) -> str:
    return hashlib.sha1(Path(path).read_bytes()).hexdigest()


def jpeg_size(path) -> tuple[int, int]:
    """(width, height) from a JPEG's SOF marker."""
    data = Path(path).read_bytes()
    i = 2
    while i < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xC0, 0xC1, 0xC2, 0xC3):
            h = int.from_bytes(data[i + 5:i + 7], "big")
            w = int.from_bytes(data[i + 7:i + 9], "big")
            return w, h
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        i += 2 + int.from_bytes(data[i + 2:i + 4], "big")
    raise ValueError("no SOF marker")


def gray_pixels(path, vf: str | None = None, ss: float | None = None, movie=None) -> bytes:
    """8-bit gray pixels of an image (or of the frame at `ss` of `movie`)."""
    ff = config.tools()["ffmpeg"]
    args = [ff, "-v", "error"]
    if movie is not None:
        args += ["-ss", f"{ss:.3f}", "-i", str(movie), "-map", "0:v:0", "-frames:v", "1"]
    else:
        args += ["-i", str(path)]
    args += ["-vf", (vf + "," if vf else "") + "format=gray", "-f", "rawvideo", "-"]
    return util.run(args, check=True).stdout


def spread(pixels: bytes, width: int, rows: range) -> tuple[int, int]:
    px = sorted(b for r in rows for b in pixels[r * width:(r + 1) * width])
    return px[len(px) // 20], px[len(px) * 19 // 20]


# ============================================================================ pure / crafted tests

class TestNalCrafted(unittest.TestCase):
    """NAL parsing on crafted bytes (covers the Dolby Vision profile 7 dual-layer path)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ff_nal_"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, *chunks: bytes) -> tuple[Path, list[int]]:
        """Write chunks to a file; returns (path, start offset of every chunk)."""
        p = self.tmp / "data.bin"
        offs, pos = [], 0
        for c in chunks:
            offs.append(pos)
            pos += len(c)
        p.write_bytes(b"".join(chunks))
        return p, offs

    def p7_cra_au(self) -> bytes:
        return lp(hnal(35, b"\x50"), hnal(32), hnal(33), hnal(34), hnal(39, b"\x01\x02\x03"),
                  hnal(21), hnal(21, b"\x2f\x00\x11\x22"), el(21), el(21, b"\x3f\x10"), rpu_nal())

    def test_walk_hevc_dv_el(self):
        au = self.p7_cra_au()
        units = nal.walk_nals(au, "hevc", base=1000)
        types = [(t, layer) for t, _o, layer, _s, _e in units]
        self.assertEqual(types, [(35, "BL"), (32, "BL"), (33, "BL"), (34, "BL"), (39, "BL"), (21, "BL"),
                                 (21, "BL"), (21, "EL"), (21, "EL"), (62, "BL")])
        for t, off, layer, s, _e in units:
            rel = off - 1000
            self.assertEqual(rel, s)
            self.assertEqual((au[rel] >> 1) & 0x3F, t)            # the reported byte is the (inner) header
            if layer == "EL":
                self.assertEqual((au[rel - 2] >> 1) & 0x3F, 63)    # inner header = outer + 2
        self.assertIsNone(nal.walk_nals(au[:-1], "hevc"))          # must consume exactly
        self.assertIsNone(nal.walk_nals(b"\x00\x00\x00\x02\x2a\x00", "hevc"))   # temporal id 0 invalid

    def test_nal_units_offset_search(self):
        au = self.p7_cra_au()
        mkv_hdr = b"\x81\x00\x00\x80"                       # Matroska block: track, timecode, flags
        long_hdr = b"\xa3\x8f" + bytes(range(1, 12))        # 13 bytes before the data
        p, offs = self.write(b"junk!!", mkv_hdr + au, au, long_hdr + au)
        mkv = nal.nal_units(p, offs[1], len(au), "hevc")
        self.assertEqual(mkv[0], (35, offs[1] + 4 + 4, "BL"))      # data at +4, header after the length
        mp4 = nal.nal_units(p, offs[2], len(au), "hevc")
        self.assertEqual(mp4[0], (35, offs[2] + 4, "BL"))
        self.assertEqual([t for t, _o, _l in mp4], [t for t, _o, _l in mkv])
        far = nal.nal_units(p, offs[3], len(au), "hevc")
        self.assertEqual(far[0][1], offs[3] + 13 + 4)
        self.assertEqual(sum(1 for _t, _o, layer in far if layer == "EL"), 2)

    def test_nal_units_aud_fallback(self):
        au = self.p7_cra_au()
        hdr = bytes(20)                                    # data 20 bytes after pos: beyond 0..16
        p, offs = self.write(hdr + au)
        units = nal.nal_units(p, offs[0], len(au), "hevc")
        self.assertEqual(units[0], (35, 20 + 4, "BL"))
        self.assertEqual(nal.nal_units(p, 0, 0, "hevc"), [])

    def test_unparsable_packet(self):
        p, _ = self.write(b"\x47\x40\x11\x10" + bytes(200))    # e.g. an MPEG-TS packet
        self.assertEqual(nal.nal_units(p, 0, 100, "hevc"), [])
        self.assertEqual(nal.slice_type(p, {"pos": 0, "size": 100}, "hevc"), "?")

    def test_hevc_slice_types(self):
        cases = {"IDR": lp(hnal(35, b"\x50"), hnal(19)), "IDR ": lp(hnal(20)), "CRA": lp(hnal(21)),
                 "BLA": lp(hnal(16)), "BLA ": lp(hnal(18)),
                 "P": lp(hnal(35, b"\x50"), hnal(1, b"\xd0\x00")),      # TRAIL_R, slice_type 1 (P)
                 "P ": lp(hnal(0, b"\xe0\x00")),                        # TRAIL_N, slice_type 0 (B)
                 "I": lp(hnal(1, b"\xd8\x00")),                         # slice_type 2 (I)
                 "?": lp(hnal(1, b"\x40\x00"))}                         # not the picture's first slice
        p, offs = self.write(*cases.values())
        for (want, au), off in zip(cases.items(), offs):
            self.assertEqual(nal.slice_type(p, {"pos": off, "size": len(au)}, "hevc"), want.strip(), want)

    def test_h264_types(self):
        sps, pps, aud = avc(7, b"\x64\x00\x28\xac"), avc(8, b"\xee\x3c\x80"), avc(9, b"\xf0", ref_idc=0)
        cases = {"IDR": lp(aud, sps, pps, avc(5, b"\x88\x84")),
                 "I": lp(aud, avc(6, b"\x05\x01\x02", 0), avc(1, b"\x88\x84")),   # SEI + slice_type 7
                 "I ": lp(avc(1, b"\xb0\x00")),                                  # slice_type 2
                 "P": lp(avc(1, b"\x98\x00")),                                   # slice_type 5
                 "P ": lp(avc(1, b"\x9c\x00", ref_idc=0))}                       # slice_type 6 (B)
        p, offs = self.write(*cases.values())
        for (want, au), off in zip(cases.items(), offs):
            self.assertEqual(nal.slice_type(p, {"pos": off, "size": len(au)}, "h264"), want.strip(), want)
        units = nal.nal_units(p, offs[0], len(cases["IDR"]), "h264")
        self.assertEqual([(t, layer) for t, _o, layer in units], [(9, "BL"), (7, "BL"), (8, "BL"), (5, "BL")])
        self.assertEqual(units[3][1], offs[0] + sum(4 + len(n) for n in (aud, sps, pps)) + 4)

    def test_unescape_and_rpu(self):
        self.assertEqual(nal._unescape(b"\x01\x00\x00\x03\x01\x00\x00\x03\x00\x00\x03"),
                         b"\x01\x00\x00\x01\x00\x00\x00\x00")
        p8 = nal.rpu_header(rpu_nal())
        self.assertEqual(p8["vdr_rpu_profile"], 1)
        self.assertEqual((p8["bl_bit_depth"], p8["el_bit_depth"], p8["vdr_bit_depth"]), (10, 10, 12))
        self.assertEqual(p8["coef_log2_denom"], 23)
        self.assertEqual(nal.dv_profile_from_rpu(p8), 8)
        p7 = nal.rpu_header(rpu_nal(el_spatial=1, disable_residual=0, vdr_depth=12))
        self.assertEqual(nal.dv_profile_from_rpu(p7), 7)
        p4 = nal.rpu_header(rpu_nal(el_spatial=1, disable_residual=0, vdr_depth=10))
        self.assertEqual(nal.dv_profile_from_rpu(p4), 4)
        p5 = nal.rpu_header(rpu_nal(profile=0, full_range=1))
        self.assertEqual(nal.dv_profile_from_rpu(p5), 5)
        self.assertIsNone(nal.rpu_header(hnal(21)))
        self.assertIsNone(nal.rpu_header(hnal(62, b"\x18\x00\x00")))     # wrong prefix

    # -- CRA -> BLA patch

    def patch_file(self, *keyframe_aus: bytes):
        """File = P-frame AU, then each keyframe AU (behind a 4-byte Matroska-style block header)."""
        p_au = lp(hnal(35, b"\x50"), hnal(1, b"\xd0\x00"), rpu_nal())
        chunks, packets, t = [p_au], [], 1.0
        for au in keyframe_aus:
            chunks.append(b"\x81\x00\x10\x80" + au)
            chunks.append(p_au)
        p, offs = self.write(*chunks)
        packets.append({"pts": 0.958, "dts": 0.9, "pos": offs[0], "size": len(p_au), "key": False})
        for k, au in enumerate(keyframe_aus):
            packets.append({"pts": t + k, "dts": t + k - 0.08, "pos": offs[1 + 2 * k], "size": len(au), "key": True})
            packets.append({"pts": t + k + 0.042, "dts": t + k - 0.04, "pos": offs[2 + 2 * k], "size": len(p_au),
                            "key": False})
        return p, packets

    def test_patch_dv_p7_cra(self):
        p, pk = self.patch_file(self.p7_cra_au())
        before = p.read_bytes()
        rep = nal.patch_cra_to_bla(p, [1.0004], "hevc", packet_list=pk)
        self.assertEqual(len(rep), 1)
        self.assertEqual((rep[0]["status"], rep[0]["before"], rep[0]["after"]), ("patched", "CRA", "BLA"))
        self.assertEqual((rep[0]["patched_bl"], rep[0]["patched_el"]), (2, 2))
        after = p.read_bytes()
        diff = [i for i in range(len(before)) if before[i] != after[i]]
        self.assertEqual(len(diff), 4)                       # exactly the 4 slice headers
        for i in diff:
            self.assertEqual((before[i] >> 1) & 0x3F, 21)
            self.assertEqual(after[i], (before[i] & 0x81) | (16 << 1))
            self.assertEqual((after[i] >> 1) & 0x3F, 16)
        units = nal.nal_units(p, pk[1]["pos"], pk[1]["size"], "hevc")
        self.assertEqual(sorted(t for t, _o, layer in units if layer == "EL"), [16, 16])
        self.assertIn(62, [t for t, _o, _l in units])        # RPU untouched
        self.assertEqual(nal.slice_type(p, pk[1], "hevc"), "BLA")
        rep2 = nal.patch_cra_to_bla(p, [1.0], "hevc", packet_list=pk)      # re-run: nothing to do
        self.assertEqual((rep2[0]["status"], rep2[0]["before"]), ("unchanged", "BLA"))
        self.assertEqual(p.read_bytes(), after)

    def test_patch_validates_everything_first(self):
        good = self.p7_cra_au()
        mixed = lp(hnal(35, b"\x50"), hnal(21), hnal(19))
        p, pk = self.patch_file(good, mixed)
        before = sha1(p)
        with self.assertRaises(nal.PatchError) as cm:
            nal.patch_cra_to_bla(p, [1.0, 2.0], "hevc", packet_list=pk)
        self.assertEqual(sha1(p), before)                    # the valid CRA was not patched either
        self.assertIn("mixed", str(cm.exception))
        self.assertEqual([r["status"] for r in cm.exception.reports], ["to_patch", "error"])
        with self.assertRaises(nal.PatchError):                # no keyframe at the target
            nal.patch_cra_to_bla(p, [1.5], "hevc", packet_list=pk)
        twin = [dict(x) for x in pk] + [dict(pk[1], pts=1.003)]
        with self.assertRaises(nal.PatchError):                # two keyframes within the tolerance
            nal.patch_cra_to_bla(p, [1.0], "hevc", packet_list=twin)
        broken = [dict(x) for x in pk]
        broken[1]["size"] -= 3
        with self.assertRaises(nal.PatchError):                # unparsable keyframe
            nal.patch_cra_to_bla(p, [1.0], "hevc", packet_list=broken)
        self.assertEqual(sha1(p), before)

    def test_patch_idr_and_non_hevc(self):
        p, pk = self.patch_file(lp(hnal(35, b"\x50"), hnal(19), el(19), rpu_nal()), self.p7_cra_au())
        before = sha1(p)
        rep = nal.patch_cra_to_bla(p, [1.0], "hevc", packet_list=pk)
        self.assertEqual((rep[0]["status"], rep[0]["before"]), ("unchanged", "IDR"))
        self.assertEqual(sha1(p), before)
        rep = nal.patch_cra_to_bla(p, [2.0, 1.0, 2.001], "hevc", packet_list=pk)   # dup target: patched once
        self.assertEqual([r["status"] for r in rep], ["patched", "unchanged", "patched"])
        self.assertEqual(nal.slice_type(p, pk[3], "hevc"), "BLA")
        rep = nal.patch_cra_to_bla(p, [1.0], "h264", packet_list=pk)
        self.assertEqual(rep[0]["status"], "skipped")


class TestHelpers(unittest.TestCase):
    def test_shot_starts(self):
        grid = [round(i * 0.876, 3) for i in range(10)]
        times = grid[:4] + [2.9, 3.776, 4.652, 5.528, 9.1, 9.976, 10.852, 11.728]
        flags = frames.compute_shot_starts(times)
        self.assertEqual(flags, [True, False, False, False, True, False, False, False, True, False, False, False])
        self.assertEqual(frames.compute_shot_starts([0.0, 1.5, 4.0, 4.7]), [True] * 4)   # no dominant interval
        self.assertEqual(frames.compute_shot_starts([5.0]), [True])
        self.assertEqual(frames.compute_shot_starts([]), [])
        jitter = [0.0, 1.001, 2.0, 3.002, 4.0, 4.5, 5.501]                              # ms rounding jitter
        self.assertEqual(frames.compute_shot_starts(jitter), [True, False, False, False, False, True, False])

    def test_parse_showinfo(self):
        log = ("[Parsed_showinfo_9 @ 0000] config in time_base: 1/16000, frame_rate: 24000/1001\n"
               "[Parsed_showinfo_9 @ 0000] n:   0 pts:  37360 pts_time:2.335   duration:    672\n"
               "[Parsed_showinfo_9 @ 0000] color_range:tv color_space:bt709\n"
               "[Parsed_showinfo_9 @ 0000] n:  12 pts:118152656 pts_time:7384.541 duration: 672\n"
               "[Parsed_showinfo_9 @ 0000] n:  13 pts: -10688 pts_time:-0.668 duration: 672\n"
               "[hevc @ 0000] some other line pts_time:99\n")
        self.assertEqual(frames.parse_showinfo(log), [(0, 2.335), (12, 7384.541), (13, -0.668)])
        self.assertEqual(frames.parse_showinfo("[Parsed_showinfo_1 @ 0] n:   3 pts: 77 pts_time:1.5 x"), [(3, 1.5)])

    def test_select_sheet_frames(self):
        kf = [{"t": t, "file": f"s0/{i}", "shot_start": s} for i, (t, s) in enumerate(
            [(0.0, True), (0.5, True), (1.2, True), (2.0, False), (6.0, False), (6.4, True), (7.9, True),
             (12.0, False), (12.5, False)])]
        sel = [e["t"] for e in frames.select_sheet_frames(kf, min_spacing=1.0, max_gap=4.0)]
        self.assertEqual(sel, [0.0, 1.2, 6.0, 7.9, 12.0])

    def test_filters(self):
        lab = frames.label_filter()
        self.assertIn("text='%{pts\\:hms}'", lab)
        self.assertIn("fontcolor=yellow:box=1:boxcolor=black@0.7", lab)
        if os.name == "nt":
            self.assertRegex(lab, r"fontfile='[A-Za-z]\\:/[^':]+/Fonts/arialbd\.ttf'")
        hdr = {"video": {"hdr": "pq", "sar": "1:1"}}
        sdr = {"video": {"hdr": None, "sar": "1:1"}}
        want = "tonemap=tonemap=hable" if config.ffmpeg_has_filter("zscale") else "colorspace=all=bt709"
        self.assertIn(want, frames.thumb_filter(hdr))
        self.assertNotIn("tonemap", frames.thumb_filter(sdr))
        self.assertTrue(frames.thumb_filter(sdr).startswith(
            "scale=384:216:force_original_aspect_ratio=decrease,pad=384:216:(ow-iw)/2:(oh-ih)/2"))
        self.assertTrue(frames.thumb_filter({"video": {"sar": "32:27"}}).startswith("scale=trunc(iw*sar/2)*2:ih"))
        self.assertEqual(frames._escape_option("C:/a'b"), "C\\:/a\\'b")

    def test_gaps_from_envelope(self):
        env, t = [], 0.0
        pattern = [(-20, 1.0), (-60, 0.12), (-20, 1.0), (-62, 0.20), (-22, 0.6), (-58, 0.4)]
        for level, dur in pattern:
            for _ in range(round(dur / 0.04)):
                env.append((round(t, 3), level))
                t += 0.04
        gaps = detect.gaps_from_envelope(env)
        self.assertEqual(gaps, [(2.12, 2.32), (2.92, 3.32)])        # the 120 ms pause is too short
        env2, t = [], 0.0                                             # music bed -30 dB, speech -12 dB
        for level, dur in [(-30, 0.4), (-12, 1.0), (-30, 0.12), (-12, 1.0), (-29, 0.24)]:
            for _ in range(round(dur / 0.04)):
                env2.append((round(t, 3), level))
                t += 0.04
        self.assertEqual(detect.gaps_from_envelope(env2), [(0.0, 0.4), (2.52, 2.76)])
        self.assertEqual(detect.gaps_from_envelope([(0.0, -99.0), (0.04, -99.0), (0.08, -99.0), (0.12, -99.0)]),
                         [(0.0, 0.16)])
        self.assertEqual(detect.gaps_from_envelope([]), [])

    def test_audio_choice(self):
        self.assertTrue(detect.has_center("5.1(side)", 6))
        self.assertTrue(detect.has_center("mono", 1))
        self.assertTrue(detect.has_center("7.1", 8))
        self.assertFalse(detect.has_center("stereo", 2))
        self.assertFalse(detect.has_center("quad", 4))
        self.assertFalse(detect.has_center("6.1(front)", 7))
        self.assertTrue(detect.has_center("FL+FR+FC+LFE", 4))
        self.assertFalse(detect.has_center("", 2))
        pr = {"audio": [{"index": 1, "channels": 2, "default": True, "language": "eng"},
                        {"index": 2, "channels": 8, "default": False, "language": "eng"},
                        {"index": 3, "channels": 8, "default": False, "language": "fre"},
                        {"index": 4, "channels": 6, "default": False, "language": "eng", "commentary": True}]}
        self.assertEqual(detect.default_audio(pr)["index"], 2)
        self.assertEqual(detect._find_audio(pr, 3)["index"], 3)        # absolute stream index
        self.assertEqual(detect._find_audio(pr, 0)["index"], 1)        # relative position fallback
        self.assertIsNone(detect.default_audio({"audio": []}))
        self.assertEqual(detect.default_audio({"audio": [{"index": 5, "channels": 2, "language": "spa"}]})["index"], 5)


class TestProbeMapping(unittest.TestCase):
    """parse_ffprobe() on crafted ffprobe JSON (cases the real files do not cover)."""

    RAW = {
        "format": {"filename": "x.mkv", "format_name": "matroska,webm", "start_time": "0.000000",
                   "size": "1234", "bit_rate": "1000", "tags": {"TITLE": "Sample Film"}},
        "streams": [
            {"index": 0, "codec_type": "video", "codec_name": "mjpeg", "width": 600, "height": 900,
             "disposition": {"attached_pic": 1}, "tags": {"filename": "cover.jpg", "mimetype": "image/jpeg"}},
            {"index": 1, "codec_type": "video", "codec_name": "hevc", "profile": "Main 10", "width": 3840,
             "height": 2160, "pix_fmt": "yuv420p10le", "color_transfer": "smpte2084", "color_primaries": "bt2020",
             "avg_frame_rate": "24000/1001", "r_frame_rate": "24000/1001", "sample_aspect_ratio": "1:1",
             "disposition": {"default": 1},
             "tags": {"DURATION": "02:03:04.250000000"},
             "side_data_list": [{"side_data_type": "DOVI configuration record", "dv_version_major": 1,
                                 "dv_profile": 7, "dv_level": 6, "rpu_present_flag": 1, "el_present_flag": 1,
                                 "bl_present_flag": 1, "dv_bl_signal_compatibility_id": 6}]},
            {"index": 2, "codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080,
             "color_transfer": "arib-std-b67", "avg_frame_rate": "0/0", "r_frame_rate": "25/1"},
            {"index": 3, "codec_type": "audio", "codec_name": "dts", "profile": "DTS-HD MA + DTS:X",
             "channels": 8, "channel_layout": "7.1", "sample_rate": "48000",
             "disposition": {"default": 1}, "tags": {"language": "eng", "title": "DTS-HD MA 7.1"}},
            {"index": 4, "codec_type": "audio", "codec_name": "ac3", "channels": 2, "channel_layout": "stereo",
             "disposition": {"comment": 0}, "tags": {"language": "eng", "title": "Director's Commentary"}},
            {"index": 5, "codec_type": "subtitle", "codec_name": "hdmv_pgs_subtitle",
             "disposition": {"forced": 1}, "tags": {"language": "eng", "NUMBER_OF_FRAMES-eng": "40"}},
            {"index": 6, "codec_type": "subtitle", "codec_name": "subrip",
             "tags": {"language": "eng", "title": "English SDH", "NUMBER_OF_FRAMES": "1500"}},
            {"index": 7, "codec_type": "subtitle", "codec_name": "subrip", "tags": {"title": "Forced"}},
            {"index": 8, "codec_type": "subtitle", "codec_name": "ass", "tags": {"language": "ara",
                                                                                "title": "Arabic (HI)"}},
            {"index": 9, "codec_type": "subtitle", "codec_name": "dvd_subtitle",
             "disposition": {"hearing_impaired": 1, "comment": 1}, "tags": {"language": "fre", "title": "Chinese"}},
            {"index": 10, "codec_type": "data", "codec_name": "bin_data"},
            {"index": 13, "codec_type": "subtitle", "codec_name": "mov_text",
             "tags": {"language": "chi", "title": "Chinese (Simplified)"}},
            {"index": 11, "codec_type": "attachment", "codec_name": "ttf",
             "tags": {"filename": "font.ttf", "mimetype": "application/x-truetype-font"}},
            {"index": 12, "codec_type": "video", "codec_name": "png", "disposition": {"attached_pic": 1},
             "width": 120, "height": 120},
        ],
        "chapters": [{"start_time": "600.0", "end_time": "1200.5", "tags": {"title": "Two"}},
                     {"start_time": "0.000000", "end_time": "600.0", "tags": {"title": "One"}}],
    }

    def test_mapping(self):
        info = parse_ffprobe(self.RAW, "x.mkv")
        self.assertEqual(info["title"], "Sample Film")
        self.assertAlmostEqual(info["duration"], 7384.25, places=2)        # from the DURATION tag
        v = info["video"]
        self.assertEqual((v["index"], v["v_index"], v["codec"]), (1, 1, "hevc"))
        self.assertEqual((v["fps"], v["hdr"], v["bit_depth"]), (23.976, "pq", 10))
        self.assertEqual(v["dv"]["profile"], 7)
        self.assertTrue(v["dv"]["el"])
        self.assertEqual(v["dv"]["bl_compat"], 6)
        self.assertEqual(v["dv"]["source"], "config")
        self.assertEqual([a["index"] for a in info["audio"]], [3, 4])
        self.assertEqual(info["audio"][0]["profile"], "DTS-HD MA + DTS:X")
        self.assertTrue(info["audio"][0]["default"])
        self.assertTrue(info["audio"][1]["commentary"])
        subs = {s["index"]: s for s in info["subtitles"]}
        self.assertEqual([s["index"] for s in info["subtitles"]], [5, 6, 7, 8, 9, 13])
        self.assertFalse(subs[13]["hearing_impaired"])
        self.assertFalse(subs[13]["forced"])
        self.assertIsNone(subs[13]["cues"])
        self.assertFalse(subs[5]["text"])
        self.assertTrue(subs[5]["image"])
        self.assertTrue(subs[5]["forced"])
        self.assertEqual((subs[5]["packets"], subs[5]["cues"]), (40, 20))   # PGS: show + clear
        self.assertTrue(subs[6]["text"])
        self.assertTrue(subs[6]["hearing_impaired"])
        self.assertEqual(subs[6]["cues"], 1500)
        self.assertTrue(subs[7]["forced"])
        self.assertEqual(subs[7]["language"], "und")
        self.assertTrue(subs[8]["hearing_impaired"])
        self.assertFalse(subs[8]["forced"])
        self.assertTrue(subs[9]["hearing_impaired"])
        self.assertFalse(subs[9]["text"])
        self.assertTrue(subs[9]["commentary"])
        self.assertFalse(subs[6]["commentary"])
        att = info["attachments"]
        self.assertEqual([(a["index"], a["attached_pic"]) for a in att], [(0, True), (11, False), (12, True)])
        self.assertEqual((att[0]["filename"], att[0]["mimetype"]), ("cover.jpg", "image/jpeg"))
        self.assertEqual((att[2]["filename"], att[2]["mimetype"]), ("cover.png", "image/png"))
        self.assertEqual(att[1]["mimetype"], "application/x-truetype-font")
        self.assertEqual(info["chapters"], [{"start": 0.0, "end": 600.0, "title": "One"},
                                            {"start": 600.0, "end": 1200.5, "title": "Two"}])

    def test_video_choice_and_hlg(self):
        raw = json.loads(json.dumps(self.RAW))
        raw["streams"] = [s for s in raw["streams"] if s["index"] != 1]
        v = parse_ffprobe(raw, "x.mkv")["video"]
        self.assertEqual((v["index"], v["v_index"], v["hdr"], v["fps"], v["dv"]), (2, 1, "hlg", 25.0, None))
        raw["streams"] = [s for s in raw["streams"] if s["codec_type"] != "video" or s["index"] == 0]
        self.assertIsNone(parse_ffprobe(raw, "x.mkv")["video"])

    def test_callable_module(self):
        self.assertIs(probe_mod.probe, probe)
        with self.assertRaises(FileNotFoundError):
            probe_mod(ROOT / "no_such_movie.mkv")                 # the module itself is callable


# ============================================================================ make_test_media

class TestMakeTestMediaSpec(unittest.TestCase):
    def test_specs(self):
        for kind in ("h264_srt_ass", "hevc_cra"):
            sp = make_test_media.spec(kind)
            self.assertEqual(sp["scene_starts"][0], 0.0)
            gaps = [b - a for a, b in zip(sp["scene_starts"], sp["scene_starts"][1:] + [sp["duration"]])]
            self.assertTrue(all(4.0 <= g <= 7.0 for g in gaps), gaps)
            self.assertTrue(all(a < b for a, b in sp["bursts"]))
            self.assertTrue(all(b - a >= 0.39 for a, b in sp["gaps"]))
            self.assertLess(sp["bursts"][-1][1], sp["duration"])
            self.assertEqual([c[:2] for c in sp["cues"]], [list(b) if isinstance(b, list) else b
                                                           for b in sp["bursts"]])
        self.assertAlmostEqual(make_test_media.spec("h264_srt_ass")["duration"], 60.0)
        self.assertAlmostEqual(make_test_media.spec("hevc_cra")["duration"], 40.0)
        self.assertEqual(len(make_test_media.spec("h264_srt_ass")["chapters"]), 3)
        with self.assertRaises(ValueError):
            make_test_media.spec("nope")


# ============================================================================ synthetic media

@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not found")
class SyntheticBase(unittest.TestCase):
    KIND = ""

    @classmethod
    def setUpClass(cls):
        cls.movie = make_test_media.make(cls.KIND, MEDIA_DIR)
        cls.spec = make_test_media.spec(cls.KIND)
        cls.info = probe(cls.movie)
        cls.codec = cls.info["video"]["codec"]
        cls.tmp = Path(tempfile.mkdtemp(prefix=f"ff_{cls.KIND}_"))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def assert_times_close(self, got, want, tol, msg=""):
        self.assertEqual(len(got), len(want), f"{msg}: {got} vs {want}")
        for g, w in zip(got, want):
            self.assertAlmostEqual(g, w, delta=tol, msg=f"{msg}: {got} vs {want}")


class TestSyntheticH264(SyntheticBase):
    KIND = "h264_srt_ass"

    def test_make_is_cached(self):
        m1 = self.movie.stat().st_mtime_ns
        t = time.time()
        self.assertEqual(make_test_media.make(self.KIND, MEDIA_DIR), self.movie)
        self.assertLess(time.time() - t, 1.0)
        self.assertEqual(self.movie.stat().st_mtime_ns, m1)

    def test_probe(self):
        info = self.info
        self.assertTrue(info["format"].startswith("matroska"))
        self.assertAlmostEqual(info["duration"], 60.0, delta=0.1)
        v = info["video"]
        self.assertEqual((v["codec"], v["width"], v["height"], v["fps"], v["hdr"], v["dv"]),
                         ("h264", 1280, 720, 24.0, None, None))
        self.assertEqual(len(info["audio"]), 1)
        a = info["audio"][0]
        self.assertEqual((a["codec"], a["channels"], a["layout"], a["language"], a["default"]),
                         ("aac", 2, "stereo", "eng", True))
        subs = info["subtitles"]
        self.assertEqual([(s["codec"], s["text"], s["image"]) for s in subs],
                         [("subrip", True, False), ("ass", True, False)])
        self.assertEqual([s["hearing_impaired"] for s in subs], [False, True])
        self.assertTrue(subs[0]["default"])
        self.assertEqual(len(info["attachments"]), 1)
        att = info["attachments"][0]
        self.assertEqual((att["filename"], att["mimetype"], att["attached_pic"]),
                         ("arial.ttf", "application/x-truetype-font", False))
        self.assertEqual([(c["start"], c["end"], c["title"]) for c in info["chapters"]],
                         [(0.0, 20.0, "Opening"), (20.0, 40.0, "Middle"), (40.0, 60.0, "Ending")])

    def test_keyframes(self):
        ks = nal.keyframes(self.movie, 0, self.spec["duration"], self.codec)
        idr = [round(k["pts"], 3) for k in ks if k["type"] == "IDR"]
        self.assertEqual(idr, self.spec["scene_starts"])                    # forced IDR at every cut
        self.assertEqual({k["type"] for k in ks}, {"IDR", "I"})              # open-GOP grid keyframes
        self.assertIsNone(ks[0]["dts"])                                     # first Matroska packet
        self.assertTrue(all(k["dts"] is not None and k["dts"] <= k["pts"] for k in ks[1:]))
        k = ks[3]
        units = nal.nal_units(self.movie, k["pos"], k["size"], self.codec)
        self.assertTrue(units)
        self.assertTrue(8 <= units[0][1] - k["pos"] <= 20)                  # block header + length
        pk = nal.packets(self.movie, 10.0, 12.0)
        self.assertTrue(all(10.0 <= p["pts"] <= 12.0 for p in pk))
        self.assertEqual(len(pk), 49)                                       # 10.000 .. 12.000 at 24 fps
        self.assertEqual({nal.slice_type(self.movie, p, self.codec) for p in pk if not p["key"]}, {"P"})

    def test_scene_changes(self):
        sc = detect.scene_changes(self.movie, self.info, 0, self.spec["duration"])
        strong = [t for t, s in sc if s >= 0.3]
        self.assert_times_close(strong, self.spec["scene_changes"], 0.001, "scene changes")
        window = detect.scene_changes(self.movie, self.info, 15.0, 22.0)
        self.assertEqual([round(t, 3) for t, _s in window], [16.5, 20.75])

    def test_speech_gaps(self):
        gaps = detect.speech_gaps(self.movie, self.info, 0, self.spec["duration"])
        inner = [g for g in gaps if g[0] > 0.1 and g[1] < self.spec["duration"] - 0.1]
        want = [g for g in self.spec["gaps"]]
        self.assertEqual(len(inner), len(want), f"{inner} vs {want}")
        for (a, b), (wa, wb) in zip(inner, want):
            self.assertAlmostEqual(a, wa, delta=0.09)
            self.assertAlmostEqual(b, wb, delta=0.09)
        env = detect.speech_envelope(self.movie, self.info, 10.0, 12.0)
        self.assertIn(len(env), (49, 50))
        self.assertAlmostEqual(env[0][0], 10.0, places=3)
        self.assertAlmostEqual(env[1][0] - env[0][0], 0.04, places=3)

    def test_extract_sheets_rows_zoom(self):
        job = self.tmp / "job"
        prog = util.Progress("test")
        idx = frames.extract_keyframes(self.movie, self.info, job, prog)
        ks = nal.keyframes(self.movie, 0, self.spec["duration"], self.codec)
        self.assertEqual([round(e["t"], 3) for e in idx], [round(k["pts"], 3) for k in ks])
        self.assertEqual([e["t"] for e in idx if e["shot_start"]], self.spec["scene_starts"])
        self.assertEqual(util.read_json(job / "kf" / "index.json"), idx)
        self.assertTrue(all((job / "kf" / e["file"]).is_file() for e in idx))
        self.assertEqual(jpeg_size(job / "kf" / idx[5]["file"]), (384, 216))
        self.assertEqual(prog.fraction, 1.0)
        self.assertTrue(list((job / "kf").glob("s*.log")))
        # each thumbnail is the frame at its time: compare with frames decoded directly
        rows = range(30, 216)                                                   # below the label

        def mad(a, b):
            n = sum(abs(a[i] - b[i]) for r in rows for i in range(r * 384, r * 384 + 384, 3))
            return n / (len(rows) * 128)

        for t_before, t_cut in ((9.25, 9.75), (16.25, 16.5), (53.25, 54.0)):
            thumb = gray_pixels(job / "kf" / next(e for e in idx if e["t"] == t_cut)["file"])
            same = gray_pixels(None, "scale=384:216", t_cut, self.movie)
            other = gray_pixels(None, "scale=384:216", t_before, self.movie)
            self.assertLess(mad(thumb, same), 8.0, t_cut)
            self.assertGreater(mad(thumb, other), 2 * mad(thumb, same) + 5.0, t_cut)
        # cached second run
        t = time.time()
        self.assertEqual(frames.extract_keyframes(self.movie, self.info, job, util.NullProgress()), idx)
        self.assertLess(time.time() - t, 1.0)

        sheets = frames.build_sheets(job, idx, util.NullProgress(), cols=4, rows=3, thumb_w=160)
        sel = frames.select_sheet_frames(idx, 1.0, 4.0)
        self.assertEqual(len(sheets), -(-len(sel) // 12))
        self.assertEqual([t for s in sheets for t in s["cells"]], [e["t"] for e in sel])
        self.assertEqual(util.read_json(job / "sheets" / "index.json"), sheets)
        for s in sheets:
            self.assertEqual(s["rel"], "sheets/" + s["file"])
            self.assertEqual((s["first_t"], s["last_t"]), (s["cells"][0], s["cells"][-1]))
            self.assertEqual(len(s["cell_files"]), len(s["cells"]))
        w, h = jpeg_size(job / "sheets" / sheets[0]["file"])
        self.assertEqual((w, h), (4 * 160 + 3 * 3 + 6, 3 * 90 + 2 * 3 + 6))
        last_rows = -(-len(sheets[-1]["cells"]) // 4)
        self.assertEqual(jpeg_size(job / "sheets" / sheets[-1]["file"])[1], last_rows * 90 + (last_rows - 1) * 3 + 6)
        again = frames.build_sheets(job, idx, util.NullProgress(), cols=4, rows=3, thumb_w=160)
        self.assertEqual(again, sheets)

        row = frames.dense_row(job, idx, 14.0, 26.0, job / "review" / "row.jpg", cols=5, thumb_w=100)
        n = sum(1 for e in idx if 14.0 <= e["t"] <= 26.0)
        self.assertEqual(jpeg_size(row), (5 * 100 + 4 * 3 + 6, -(-n // 5) * 56 + (-(-n // 5) - 1) * 3 + 6))
        lone = frames.dense_row(job, idx, 9.3, 9.6, job / "review" / "lone.jpg", cols=10, thumb_w=100)
        self.assertEqual(jpeg_size(lone), (2 * 100 + 3 + 6, 56 + 6))           # nearest before + after

        zoom = frames.zoom_frames(self.movie, self.info, [5.0, 5.25, 16.6, 33.5], job / "review" / "zoom.jpg",
                                  cols=3, width=321)
        self.assertEqual(jpeg_size(zoom), (3 * 320 + 2 * 3 + 6, 2 * 180 + 3 + 6))
        self.assertFalse((job / "review" / "zoom_parts").exists())

    def test_extract_cancel_and_resume(self):
        job = self.tmp / "job_cancel"
        prog = util.Progress("test")
        prog.cancel()
        with self.assertRaises(util.Cancelled):
            frames.extract_keyframes(self.movie, self.info, job, prog)
        self.assertFalse((job / "kf" / "index.json").exists())
        self.assertEqual(prog.state, "cancelled")
        idx = frames.extract_keyframes(self.movie, self.info, job, util.NullProgress())
        self.assertEqual(len(idx), len(nal.keyframes(self.movie, 0, self.spec["duration"], self.codec)))

    def test_extract_damaged_cache(self):
        job = self.tmp / "job_damaged"
        idx = frames.extract_keyframes(self.movie, self.info, job, util.NullProgress(), segments=4)
        self.assertEqual(len(list((job / "kf").glob("s*.done"))), 4)
        (job / "kf" / idx[7]["file"]).unlink()
        prog = util.Progress("test")
        again = frames.extract_keyframes(self.movie, self.info, job, prog, segments=4, progress_span=(0.2, 0.6))
        self.assertEqual(again, idx)
        self.assertTrue((job / "kf" / idx[7]["file"]).is_file())
        self.assertAlmostEqual(prog.fraction, 0.6)
        frames.build_sheets(job, idx, prog, progress_span=(0.6, 0.7))
        self.assertAlmostEqual(prog.fraction, 0.7)


class TestAwkwardPaths(SyntheticBase):
    """Spaces, brackets, apostrophes and Arabic letters in the movie path and the job folder
    (command lines, ffconcat lists and filter strings must all cope)."""
    KIND = "h264_srt_ass"

    def test_all_functions(self):
        d = self.tmp / "أفلام [2024] it's here"
        d.mkdir(parents=True)
        movie = d / "فيلم (Director's Cut) [1080p].mkv"
        shutil.copyfile(self.movie, movie)
        info = probe(movie)
        self.assertEqual(info["video"]["codec"], "h264")
        self.assertEqual(Path(info["path"]).name, movie.name)
        ks = nal.keyframes(movie, 0, 6, "h264")
        self.assertEqual([(round(k["pts"], 2), k["type"]) for k in ks][-2:], [(5.0, "I"), (5.25, "IDR")])
        job = d / "job 'x' [y] عربي"
        idx = frames.extract_keyframes(movie, info, job, util.NullProgress(), segments=2)
        self.assertEqual(len(idx), len(nal.keyframes(movie, 0, 61, "h264")))
        sheets = frames.build_sheets(job, idx, util.NullProgress())
        self.assertTrue((job / "sheets" / sheets[0]["file"]).is_file())
        row = frames.dense_row(job, idx, 0, 10, job / "review" / "صف 'a' [1].jpg")
        self.assertTrue(row.is_file())
        zoom = frames.zoom_frames(movie, info, [3.0, 7.5], job / "review" / "zoom 'z' [2].jpg")
        self.assertEqual(jpeg_size(zoom), (2 * 640 + 3 + 6, 360 + 6))
        self.assertEqual([round(t, 3) for t, s in detect.scene_changes(movie, info, 4, 6) if s >= 0.3], [5.25])
        self.assertTrue(detect.speech_gaps(movie, info, 0, 10))


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not found")
class TestSegmentWithoutKeyframes(unittest.TestCase):
    """A short clip with one keyframe at the start (one long GOP): the keyframe segments after it hold no
    keyframe at all, ffmpeg cannot open its JPEG encoder there and exits with an error - the review must
    still go on (found with a 52 s trailer)."""

    def test_empty_segments_are_not_failures(self):
        tmp = Path(tempfile.mkdtemp(prefix="ff_gop_"))
        self.addCleanup(shutil.rmtree, tmp, True)
        movie = tmp / "one keyframe.mp4"
        rc, _out, err = util.run_text([config.tools()["ffmpeg"], "-hide_banner", "-v", "error", "-f", "lavfi",
                                       "-i", "testsrc2=size=320x180:rate=24:duration=24", "-c:v", "libx264",
                                       "-g", "1000", "-keyint_min", "1000", "-sc_threshold", "0",
                                       "-pix_fmt", "yuv420p", str(movie)], timeout=120)
        self.assertEqual(rc, 0, err)
        info = probe(movie)
        idx = frames.extract_keyframes(movie, info, tmp / "job", util.NullProgress(), segments=4)
        self.assertEqual([round(e["t"], 2) for e in idx], [0.0])
        self.assertTrue(all((tmp / "job" / "kf" / f"s{i}.done").is_file() for i in range(4)))
        again = frames.extract_keyframes(movie, info, tmp / "job", util.NullProgress(), segments=4)   # cached
        self.assertEqual(again, idx)


class TestSyntheticHEVC(SyntheticBase):
    KIND = "hevc_cra"

    def test_probe_and_keyframes(self):
        v = self.info["video"]
        self.assertEqual((v["codec"], v["width"], v["height"], v["dv"]), ("hevc", 960, 540, None))
        a = self.info["audio"][0]
        self.assertEqual((a["channels"], a["layout"]), (6, "5.1"))
        self.assertEqual(self.info["subtitles"][0]["codec"], "subrip")
        ks = nal.keyframes(self.movie, 0, self.spec["duration"], self.codec)
        self.assertEqual(ks[0]["type"], "IDR")
        self.assertEqual({k["type"] for k in ks[1:]}, {"CRA"})
        pts = [round(k["pts"], 3) for k in ks]
        for t in self.spec["scene_starts"]:
            self.assertIn(t, pts)                                          # forced keyframes at the cuts

    def test_patch_real_stream(self):
        work = self.tmp / "patch.mkv"
        shutil.copyfile(self.movie, work)
        before = sha1(work)
        with self.assertRaises(nal.PatchError):
            nal.patch_cra_to_bla(work, [5.25, 13.0], self.codec)           # 13.0: no keyframe
        self.assertEqual(sha1(work), before)
        rep = nal.patch_cra_to_bla(work, [5.25, 12.0, 0.0], self.codec)
        self.assertEqual([r["status"] for r in rep], ["patched", "patched", "unchanged"])
        types = {round(k["pts"], 2): k["type"] for k in nal.keyframes(work, 0, 13, self.codec)}
        self.assertEqual((types[5.25], types[12.0], types[0.0], types[2.0]), ("BLA", "BLA", "IDR", "CRA"))
        rc, _o, err = util.run_text([config.tools()["ffmpeg"], "-v", "error", "-i", work, "-map", "0:v",
                                     "-f", "null", "-"])
        self.assertEqual((rc, err.strip()), (0, ""))

    def test_center_channel_is_used(self):
        gaps = detect.speech_gaps(self.movie, self.info, 0, self.spec["duration"])
        inner = [g for g in gaps if g[0] > 0.1 and g[1] < self.spec["duration"] - 0.1]
        self.assertEqual(len(inner), len(self.spec["gaps"]))
        stereo = json.loads(json.dumps(self.info))
        stereo["audio"][0]["layout"] = "stereo"                            # pretend: no FC -> FL/FR music
        wrong = detect.speech_gaps(self.movie, stereo, 0, self.spec["duration"])
        self.assertLess(len(wrong), len(self.spec["gaps"]) // 2)           # the pauses are not found

    def test_extract_keyframes_cra(self):
        idx = frames.extract_keyframes(self.movie, self.info, self.tmp / "job", util.NullProgress(), segments=3)
        ks = nal.keyframes(self.movie, 0, self.spec["duration"], self.codec)
        self.assertEqual([round(e["t"], 3) for e in idx], [round(k["pts"], 3) for k in ks])
        self.assertEqual(len(list((self.tmp / "job" / "kf").glob("s*.log"))), 3)
        self.assertEqual([e["t"] for e in idx if e["shot_start"]], self.spec["scene_starts"])


# ============================================================================ real 4K Dolby Vision MP4

@unittest.skipUnless(HAVE_FFMPEG and REAL_MP4.is_file(), "real test MP4 not available")
class TestRealMP4(unittest.TestCase):
    """The read-only 240 s 4K HEVC Dolby Vision profile 8 + HDR10 excerpt."""

    @classmethod
    def setUpClass(cls):
        cls.info = probe(REAL_MP4)
        cls.tmp = Path(tempfile.mkdtemp(prefix="ff_real_"))
        cls.job = cls.tmp / "job"
        t = time.time()
        cls.idx = frames.extract_keyframes(REAL_MP4, cls.info, cls.job, util.NullProgress())
        cls.extract_secs = time.time() - t
        cls.keys = nal.keyframes(REAL_MP4, 0, cls.info["duration"], "hevc")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_probe(self):
        info = self.info
        self.assertTrue(info["format"].startswith("mov,mp4"))
        self.assertAlmostEqual(info["duration"], 240.2, delta=0.1)
        v = info["video"]
        self.assertEqual((v["index"], v["v_index"], v["codec"], v["width"], v["height"]), (0, 0, "hevc", 3832, 1600))
        self.assertEqual((v["fps"], v["pix_fmt"], v["transfer"], v["hdr"]), (23.976, "yuv420p10le", "smpte2084", "pq"))
        self.assertEqual({k: v["dv"][k] for k in ("profile", "el", "bl_compat", "rpu")},
                         {"profile": 8, "el": False, "bl_compat": 1, "rpu": True})
        self.assertEqual(len(info["audio"]), 11)
        self.assertEqual({a["codec"] for a in info["audio"]}, {"eac3"})
        self.assertEqual(info["audio"][0]["layout"], "5.1(side)")
        self.assertTrue(info["audio"][0]["default"])
        self.assertEqual(len(info["subtitles"]), 42)
        self.assertTrue(all(s["text"] and s["codec"] == "mov_text" for s in info["subtitles"]))
        sdh = [s["index"] for s in info["subtitles"] if s["hearing_impaired"]]
        self.assertEqual(sdh, [13])
        self.assertIn("ara", {s["language"] for s in info["subtitles"]})
        self.assertEqual(info["attachments"], [{"index": 55, "codec": "mjpeg", "filename": "cover.jpg",
                                                "mimetype": "image/jpeg", "attached_pic": True,
                                                "width": 600, "height": 900}])
        all_idx = {v["index"]} | {a["index"] for a in info["audio"]} | {s["index"] for s in info["subtitles"]}
        self.assertNotIn(54, all_idx)                                         # bin_data stream ignored
        self.assertEqual(len(info["chapters"]), 2)
        self.assertEqual(probe_mod(REAL_MP4)["video"]["dv"]["profile"], 8)    # callable module form

    def test_packets_nal_units(self):
        ks = nal.keyframes(REAL_MP4, 0, 60, "hevc")
        self.assertEqual(round(ks[0]["pts"], 3), 2.335)                       # -0.668 is a discard pre-roll
        self.assertEqual({k["type"] for k in ks}, {"IDR"})
        k = ks[0]
        units = nal.nal_units(REAL_MP4, k["pos"], k["size"], "hevc")
        self.assertEqual(units[0], (35, k["pos"] + 4, "BL"))                 # MP4: data at pos
        types = [t for t, _o, _l in units]
        self.assertIn(19, types)
        self.assertIn(62, types)                                              # Dolby Vision RPU
        self.assertNotIn("EL", {layer for _t, _o, layer in units})            # profile 8: no EL
        pk = nal.packets(REAL_MP4, 30.0, 31.0)
        full = [p for p in nal.packets(REAL_MP4, 0, 241) if 30.0 <= p["pts"] <= 31.0]
        self.assertEqual(sorted(p["pos"] for p in pk), sorted(p["pos"] for p in full))
        self.assertIn(len(pk), (23, 24))
        self.assertTrue(all(30.0 <= p["pts"] <= 31.0 and p["dts"] is not None for p in pk))
        self.assertEqual({nal.slice_type(REAL_MP4, p, "hevc") for p in pk if not p["key"]}, {"P"})
        self.assertEqual(nal.first_key_pts(REAL_MP4), -0.668)
        found = nal.scan_dolby_vision(REAL_MP4)
        self.assertEqual((found["rpu"], found["el"], found["profile"]), (True, False, 8))

    def test_extract_keyframes(self):
        self.assertLess(self.extract_secs, 90.0)
        self.assertEqual([round(e["t"], 3) for e in self.idx], [round(k["pts"], 3) for k in self.keys])
        self.assertEqual(len(self.idx), 91)
        self.assertTrue(self.idx[0]["shot_start"])
        self.assertTrue(all((self.job / "kf" / e["file"]).is_file() for e in self.idx))
        self.assertEqual(jpeg_size(self.job / "kf" / self.idx[0]["file"]), (384, 216))
        self.assertEqual(len(list((self.job / "kf").glob("s*.log"))), 8)
        # HDR tonemapped thumbnails: deeper blacks and brighter highlights than PQ shown as SDR
        geo = "scale=384:216:force_original_aspect_ratio=decrease,pad=384:216:(ow-iw)/2:(oh-ih)/2"
        for e in (self.idx[8], self.idx[30], self.idx[60]):
            thumb = gray_pixels(self.job / "kf" / e["file"])
            raw = gray_pixels(None, geo, e["t"], REAL_MP4)
            rows = range(40, 180)                                            # picture area, below the label
            lo_t, hi_t = spread(thumb, 384, rows)
            lo_r, hi_r = spread(raw, 384, rows)
            self.assertGreater(hi_t - lo_t, hi_r - lo_r, f"thumbnail at {e['t']} looks washed out")
            self.assertGreater(hi_t, hi_r)
            bar = spread(thumb, 384, range(195, 212))                         # letterbox bar stays black
            self.assertLess(bar[1], 30)

    def test_sheets_row_zoom(self):
        sheets = frames.build_sheets(self.job, self.idx, util.NullProgress())
        self.assertEqual(len(sheets), 2)
        self.assertEqual(jpeg_size(self.job / "sheets" / "sheet_001.jpg"), (9 * 170 + 8 * 3 + 6, 7 * 95 + 6 * 3 + 6))
        self.assertEqual(len(sheets[0]["cells"]), 63)
        self.assertEqual(sheets[0]["first_t"], 2.335)
        row = frames.dense_row(self.job, self.idx, 40, 100, self.tmp / "row.jpg")
        n = sum(1 for e in self.idx if 40 <= e["t"] <= 100)
        rows = -(-n // 10)
        self.assertEqual(jpeg_size(row), (10 * 200 + 9 * 3 + 6, rows * 112 + (rows - 1) * 3 + 6))
        zoom = frames.zoom_frames(REAL_MP4, self.info, [10.0, 61.2, 150.7, 200.1], self.tmp / "zoom.jpg")
        self.assertEqual(jpeg_size(zoom), (3 * 640 + 2 * 3 + 6, 2 * 268 + 3 + 6))     # 3832x1600 -> 640x268

    def test_detect(self):
        sc = detect.scene_changes(REAL_MP4, self.info, 50, 56)
        strong = [round(t, 3) for t, s in sc if s >= 0.3]
        self.assertEqual(strong, [51.051, 52.594, 54.346])                   # the IDR shot starts
        env = detect.speech_envelope(REAL_MP4, self.info, 50, 60)
        self.assertIn(len(env), (249, 250))
        self.assertTrue(all(-99.0 <= d <= 0.0 for _t, d in env))
        self.assertGreater(max(d for _t, d in env) - min(d for _t, d in env), 20.0)
        gaps = detect.speech_gaps(REAL_MP4, self.info, 50, 60)
        self.assertTrue(gaps)
        self.assertTrue(all(50 <= a < b <= 60.04 and b - a >= 0.159 for a, b in gaps))


if __name__ == "__main__":
    unittest.main()
