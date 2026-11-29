"""Tests for familyfilter.edit: cutplan.py, cutter.py, verify.py (docs/DESIGN.md §7).

Run from the program root:  .venv/Scripts/python.exe -m unittest tests.test_edit -v

* Pure logic (no media): plan / ffconcat / drop lists / DTS fixes / merging / cut-point choice /
  CRA->BLA targets on crafted Dolby Vision profile 7 bytes (BL + EL in NAL 63 + RPU).
* Synthetic media (tests/make_test_media.py, cached in %TEMP%/familyfilter_test_media or
  $FF_TEST_MEDIA_DIR): H.264 open GOP MKV with SRT + ASS + font + chapters (removals at the start,
  at a scene cut, mid-shot and at the end; new + external subtitles); HEVC open GOP (CRA resume
  points -> BLA); a small MKV with a crafted PGS track.
* The real 4K Dolby Vision profile 8 MP4 excerpt (DESIGN §12, read-only; tests/__init__.py finds it,
  skipped when missing): 11 E-AC3 tracks, 42 mov_text tracks, cover art.

Outputs go to a fresh folder under $FF_EDIT_OUT (default: the system temp folder) and are deleted
afterwards ($FF_EDIT_KEEP=1 keeps them).
Isolation (DESIGN §10): ffmpeg is resolved first, then APPDATA/LOCALAPPDATA point at a temp folder.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from familyfilter import config, util
from familyfilter.edit import cutplan, cutter, verify
from familyfilter.media import nal
from familyfilter.subs import retime, srt

ROOT = Path(__file__).resolve().parent.parent
import tests  # noqa: E402  (real media locations, the test language)
REAL_MP4 = tests.REAL_MP4                                   # tests/media/hdr_dv_excerpt.mp4 or FAMILYFILTER_TEST_MP4
MEDIA_DIR = Path(os.environ.get("FF_TEST_MEDIA_DIR", Path(tempfile.gettempdir()) / "familyfilter_test_media"))
OUT_BASE = Path(os.environ.get("FF_EDIT_OUT") or tempfile.gettempdir())
KEEP = os.environ.get("FF_EDIT_KEEP") == "1"

TOOLS: dict = {}
HAVE_FF = False
_SAVED_ENV: dict = {}
_HOME: Path | None = None


def setUpModule():
    global TOOLS, HAVE_FF, _HOME
    TOOLS = config.tools()                       # resolved with the real environment (DESIGN §10)
    HAVE_FF = bool(TOOLS.get("ffmpeg") and TOOLS.get("ffprobe"))
    _HOME = Path(tempfile.mkdtemp(prefix="edit_home_"))
    for key in ("APPDATA", "LOCALAPPDATA"):
        _SAVED_ENV[key] = os.environ.get(key)
        os.environ[key] = str(_HOME / key)
    if HAVE_FF:
        cfg = config.load()
        cfg["ffmpeg_dir"] = str(Path(TOOLS["ffmpeg"]).parent)
        config.save(cfg)
        TOOLS = config.tools(refresh=True)


def tearDownModule():
    for key, value in _SAVED_ENV.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    config.tools(refresh=True)
    if _HOME is not None:
        shutil.rmtree(_HOME, ignore_errors=True)


def require_ffmpeg(*paths) -> None:
    if not HAVE_FF:
        raise unittest.SkipTest("ffmpeg/ffprobe not found")
    for p in paths:
        if not Path(p).is_file():
            raise unittest.SkipTest(f"test file not available: {p}")


def work_dir(prefix: str) -> Path:
    OUT_BASE.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=prefix, dir=OUT_BASE))


def ffprobe_json(path, *args) -> dict:
    rc, out, err = util.run_text([TOOLS["ffprobe"], "-v", "error", *args, "-of", "json", str(path)], timeout=300)
    if rc != 0:
        raise AssertionError(f"ffprobe failed: {err}")
    return json.loads(out)


def full_decode_errors(path) -> list[str]:
    """Every error line of a continuous decode of the whole file (video + first audio)."""
    rc, _o, err = util.run_text([TOOLS["ffmpeg"], "-hide_banner", "-nostdin", "-v", "error", "-i", str(path),
                                 "-map", "0:v:0", "-map", "0:a:0?", "-f", "null", "-"], timeout=900)
    lines = [ln for ln in err.splitlines() if ln.strip() and "PPS changed" not in ln
             and "Last message repeated" not in ln]
    return lines + ([f"exit {rc}"] if rc != 0 and not lines else [])


def extract_sub(path, rel_index: int, dst: Path, fmt: str = "srt") -> Path:
    util.run([TOOLS["ffmpeg"], "-hide_banner", "-v", "error", "-y", "-i", str(path), "-map", f"0:s:{rel_index}",
              "-c", "copy", "-f", fmt, str(dst)], check=True, timeout=300)
    return dst


def seg_of(segs, t):
    i = retime.locate(segs, t)
    return None if i is None else retime.mapped(segs, i, t)


# ============================================================================ pure logic

def resolved_removal(V, R, *, outp=None, late=None, re_delta=0.083, re_type="IDR", seek_x=0.0, start=False,
                     drop=(), audio=(), dts_fix=()):
    return {"V": V, "R": R, "outp": outp if outp is not None else (None if start else round(V - 0.0835, 4)),
            "late": late if late is not None else (None if start else V + 0.25), "re_pts": R,
            "re_delta": None if R is None else re_delta, "re_type": None if R is None else re_type,
            "seek_x": seek_x, "start": start, "drop_ranges": [list(r) for r in drop],
            "extra_pos": [p for r in drop for p in r], "audio_drop_ranges": [list(r) for r in audio],
            "audio_drop_pos": [p for r in audio for p in r], "dts_fix": [list(x) for x in dts_fix],
            "label": "", "item_ids": []}


class TestPlan(unittest.TestCase):
    def test_two_removals_like_the_reference(self):
        res = [resolved_removal(10.0, 15.0, outp=9.9165, re_delta=0.125),
               resolved_removal(30.0, 34.0, outp=29.8745, re_delta=0.083)]
        segs = cutter.build_plan(res, 60.0)
        self.assertEqual(len(segs), 3)
        self.assertIsNone(segs[0]["inp"])
        self.assertFalse(segs[0]["splice"])
        self.assertEqual([s["inp"] for s in segs[1:]], [15.0, 34.0])
        self.assertEqual(segs[0]["D"], round(9.9165 + 0.125 + 0.002, 6))        # outp - inp + next_in_delta + 2 ms
        self.assertEqual(segs[1]["S"], segs[0]["D"])
        self.assertEqual(segs[1]["D"], round(29.8745 - 15.0 + 0.083 + 0.002, 6))
        self.assertIsNone(segs[2]["D"])
        self.assertEqual([s["vis_end"] for s in segs], [10.0, 30.0, None])
        self.assertEqual((segs[1]["after"], segs[1]["before"]), (0, 1))
        total = cutter.plan_duration(segs, 60.0)
        self.assertAlmostEqual(total, segs[2]["S"] + 60.0 - 34.0, places=6)
        # retime helpers agree with the plan (source t -> t - inp + S)
        self.assertAlmostEqual(seg_of(segs, 40.0), 40.0 - 34.0 + segs[2]["S"], places=6)
        self.assertIsNone(retime.locate(segs, 12.0))

    def test_start_and_end_removals(self):
        res = [resolved_removal(0.0, 5.25, start=True, re_delta=0.083),
               resolved_removal(50.0, None)]
        segs = cutter.build_plan(res, 60.0)
        self.assertEqual(len(segs), 1)
        s = segs[0]
        self.assertTrue(s["splice"])
        self.assertEqual((s["inp"], s["S"], s["vis_end"]), (5.25, 0.0, 50.0))
        self.assertEqual(s["D"], round(s["outp"] - 5.25, 6))                    # no next segment: no gap
        self.assertAlmostEqual(cutter.plan_duration(segs, 60.0), 50.0 - 5.25, places=6)
        with self.assertRaises(cutter.EditError):
            cutter.build_plan([resolved_removal(0.0, None, start=True)], 60.0)

    def test_seek_offset_compensation(self):
        # concat seeks to R + x; R is shown at (file start time - x): the written durations carry x
        res = [resolved_removal(0.0, 5.0, start=True, seek_x=0.042),
               resolved_removal(20.0, 25.0, outp=19.9, re_delta=0.167, seek_x=0.042),
               resolved_removal(40.0, 44.0, outp=39.9, re_delta=0.167, seek_x=0.0)]
        segs = cutter.build_plan(res, 60.0)
        self.assertEqual(segs[0]["S"], -0.042)                                   # plan starts at -x0
        self.assertEqual([s["seek"] for s in segs], [5.042, 25.042, 44.0])
        concat_start = 0.0
        for s in segs:                                                           # T_k = S_k + x_k
            self.assertAlmostEqual(concat_start, s["S"] + s["x"], places=6)
            if s["Dc"] is not None:
                self.assertAlmostEqual(s["Dc"], s["D"], delta=0.0421)
                concat_start += s["Dc"]

    def test_write_ffconcat(self):
        tmp = work_dir("ffconcat_")
        try:
            movie = tmp / "movie [x] 'q' فلم.mkv"
            res = [resolved_removal(10.0, 15.0, outp=9.9165, late=10.4, seek_x=0.042),
                   resolved_removal(30.0, None, outp=29.9, late=30.25)]
            segs = cutter.build_plan(res, 60.0)
            v = cutter.write_ffconcat(segs, movie, tmp / "v.ffconcat", late=True).read_text(encoding="utf-8")
            a = cutter.write_ffconcat(segs, movie, tmp / "a.ffconcat").read_text(encoding="utf-8")
            self.assertTrue(v.startswith("ffconcat version 1.0\n"))
            quoted = util.ffconcat_quote(movie)
            self.assertIn("'\\''q'\\''", quoted)
            self.assertEqual(v.count("file " + quoted), 2)
            first, second = v.split("file ")[1], v.split("file ")[2]
            self.assertNotIn("inpoint", first)                                   # first segment: no inpoint
            self.assertIn("outpoint 10.400000", first)                           # LATE video outpoint
            self.assertIn("outpoint 9.916500", a.split("file ")[1])              # EARLY audio outpoint
            self.assertIn("inpoint 15.042000", second)                           # R + x
            self.assertIn("outpoint 30.250000", second)
            self.assertEqual(re.findall(r"duration (\S+)", v), re.findall(r"duration (\S+)", a))
            self.assertIn(f"duration {segs[0]['Dc']:.6f}", v)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_drop_ranges_and_filter(self):
        self.assertEqual(cutter.drop_ranges([10, 20, 30, 60], [10, 20, 30, 40, 50, 60]), [(10, 30), (60, 60)])
        self.assertEqual(cutter.drop_ranges([], [1, 2]), [])
        rngs = [(k * 100, k * 100 + 50) for k in range(14)]
        res = [resolved_removal(10.0, 15.0, drop=rngs[:7]), resolved_removal(30.0, 35.0, drop=rngs[7:])]
        expr, n = cutter.drop_filter(res)
        parts = expr.split(",noise=")
        self.assertEqual(len(parts), 2)                                          # 14 ranges -> 12 + 2
        self.assertEqual(expr.count("between(pos\\,"), 14)
        self.assertTrue(expr.startswith("noise=drop=between(pos\\,0\\,50)+"))
        self.assertEqual(n, 28)
        self.assertEqual(cutter.drop_filter(res, "audio"), ("", 0))
        aexpr, an = cutter.drop_filter([resolved_removal(10.0, 15.0, audio=[(5, 9)])], "audio")
        self.assertEqual((aexpr, an), ("noise=drop=between(pos\\,5\\,9)", 2))

    def test_dts_filter(self):
        res = [resolved_removal(10.0, 15.0, outp=9.9165, re_delta=0.083, dts_fix=[(1000, 14.917), (2000, 14.958)])]
        segs = cutter.build_plan(res, 60.0)
        expr, n = cutter.dts_filter(res, segs)
        self.assertEqual(n, 2)
        self.assertTrue(expr.startswith("setts=pts=PTS:dts=if(eq(POS\\,1000)\\,floor("))
        out_t = 14.917 - 15.0 + segs[1]["S"]
        self.assertIn(f"floor({out_t:.6f}/TB+0.5)", expr)
        self.assertTrue(expr.endswith("DTS))"))
        self.assertEqual(cutter.dts_filter([resolved_removal(10.0, 15.0)], segs), ("", 0))

    def test_normalize_and_merge_removals(self):
        # (adjusted so that every requested item is really removed: this test used to assert that a
        # removal carrying a report item but removing nothing is silently ignored -- that was the defect)
        class Info:
            end, frame = 100.0, 1 / 24
        rems = cutter._normalize_removals([
            {"V": 30.0, "R": 40.0, "item_ids": ["I03"], "label": "c"},
            {"V": 10.0, "R": 20.0, "item_ids": ["I01"], "label": "a"},
            {"V": 20.2, "R": 25.0, "item_ids": ["I02"], "label": "b"},      # < 0.5 s kept between -> merged
            {"V": 50.0, "R": 50.01, "item_ids": ["I04"]},                     # nothing removed, but an item
            {"V": 60.0, "R": 60.01},                                          # nothing removed, no item -> ignored
            {"V": 90.0, "R": 99.99, "item_ids": ["I05"]}], Info())            # R at the end -> R None
        self.assertEqual([(r["V"], r["R"]) for r in rems],
                         [(10.0, 25.0), (30.0, 40.0), (50.0, 50.0 + 1 / 24), (90.0, None)])
        self.assertEqual(rems[0]["item_ids"], ["I01", "I02"])
        self.assertTrue(any("دُمج" in n for n in rems[0]["notes"]))
        self.assertTrue(rems[2]["notes"])                                      # I04 kept: R -> next keyframe
        self.assertEqual(rems[3]["r_kind"], "end")
        with self.assertRaises(cutter.EditError):
            cutter._normalize_removals([{"R": 3.0}], Info())

    def test_misc_helpers(self):
        self.assertEqual(cutter._lang3("ar"), "ara")
        self.assertEqual(cutter._lang3("ENG"), "eng")
        self.assertEqual(cutter._lang3(""), "und")
        self.assertEqual(cutter._lang2("ara"), "ar")
        self.assertEqual(cutter._lang2("tam"), "tam")
        self.assertTrue(cutter._is_rtl("ara") and cutter._is_rtl("per") and not cutter._is_rtl("eng"))
        ch = cutter._shift_chapters([{"start": 0.0, "end": 10.0, "title": "a"}, {"start": 10.0, "end": 20.0,
                                                                                 "title": "b"}], 0.5)
        self.assertEqual([(c["start"], c["end"]) for c in ch], [(0.0, 10.5), (10.5, 20.5)])
        self.assertEqual(cutter._disposition({"default": True, "hearing_impaired": True}), "default+hearing_impaired")
        self.assertEqual(cutter._disposition({}), "0")
        err = cutter.EditError("رسالة", "detail")
        self.assertEqual((err.message_ar, err.detail), ("رسالة", "detail"))
        for k in ("scene_cut", "pause", "keyframe", "frame", "start", "end"):
            self.assertTrue(cutter.KIND_AR[k])
        tmp = work_dir("sidecar_")
        try:
            out = tmp / "Movie.Family.mkv"
            (tmp / "Movie.Family.ar.srt").write_text("x", encoding="utf-8")
            used: set = set()
            self.assertEqual(cutter._unique_sidecar(out, "ar", used).name, "Movie.Family.ar.2.srt")
            self.assertEqual(cutter._unique_sidecar(out, "ar", used).name, "Movie.Family.ar.3.srt")
            self.assertEqual(cutter._unique_sidecar(out, "en", used).name, "Movie.Family.en.srt")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_coverage_of_final_removals(self):
        # every report item is measured against the removals actually cut, [V, R) / [V, end)
        res = [resolved_removal(0.0, 5.0, start=True), resolved_removal(10.0, 15.0), resolved_removal(50.0, None)]
        items = [{"id": "I01", "start": 1.0, "end": 4.0, "title_ar": "أ"},          # inside the start removal
                 {"id": "I02", "start": 10.0, "end": 14.9},                          # inside
                 {"id": "I03", "start": 9.5, "end": 12.0, "title_ar": "ج"},          # 0.5 s before V kept
                 {"id": "I04", "start": 14.98, "end": 15.02},                        # 0.02 s after R: tolerated
                 {"id": "I05", "start": 55.0, "end": 70.0},                          # removal to the end
                 {"start": 20.0, "end": 21.0},                                       # no id: not reported
                 {"id": "I06", "start": 30.0, "end": 31.0}]                          # not cut at all
        cov, uncovered = cutter.coverage(items, res)
        self.assertEqual([c["id"] for c in cov], ["I01", "I02", "I03", "I04", "I05", "I06"])
        self.assertEqual(uncovered, ["I03", "I06"])
        by = {c["id"]: c for c in cov}
        self.assertEqual((by["I03"]["kept_s"], by["I03"]["removed_s"], by["I03"]["label"]), (0.5, 2.0, "ج"))
        self.assertEqual(by["I04"]["kept_s"], 0.02)
        self.assertTrue(by["I04"]["covered"] and by["I05"]["covered"] and by["I01"]["covered"])
        self.assertEqual(by["I06"]["kept_s"], 1.0)
        self.assertEqual(set(cov[0]), {"id", "label", "start", "end", "removed_s", "kept_s", "covered"})
        self.assertEqual(cutter.coverage([], res), ([], []))
        warn = cutter._uncovered_warning(cov, uncovered)
        self.assertIn("«ج»", warn)
        self.assertIn("«I06»", warn)

    def test_repair_removals(self):
        class Info:
            start_time, end, frame = 0.0, 100.0, 1 / 24
        reps = cutter._repair_removals([{"id": "I01", "start": 20.0, "end": 21.0, "title_ar": "أ"},
                                        {"id": "I02", "start": 99.5, "end": 100.0}], ["I01", "I02"], Info())
        self.assertEqual([r["item_ids"] for r in reps], [["I01"], ["I02"]])
        self.assertLess(reps[0]["V"], 20.0)                    # resolve snaps V to the frame shown at 20.0
        self.assertGreater(reps[0]["V"], 20.0 - 1 / 24)
        self.assertEqual(reps[0]["R"], 21.0)                   # -> the first keyframe at/after the end
        self.assertIsNone(reps[1]["R"])

    def test_ffmpeg_version(self):
        p = cutter._parse_ffmpeg_version
        self.assertEqual(p("ffmpeg version 9.0.1-essentials_build-www.gyan.dev Copyright (c) 2000-2026")[0], 9)
        self.assertEqual(p("ffmpeg version n7.1 Copyright")[0], 7)
        self.assertEqual(p("ffmpeg version 6.1.1-full_build-www.gyan.dev")[0], 6)
        self.assertEqual(p("ffmpeg version 4.4.2-0ubuntu0.22.04.1")[0], 4)
        self.assertEqual(p("ffmpeg version 2024-12-08-git-e29d2d3cad-essentials_build")[0], 7)
        self.assertEqual(p("ffmpeg version 2023-11-02-git-abc-full_build")[0], 6)
        self.assertIsNone(p("ffmpeg version N-118000-g1234567")[0])
        cutter._FF_VERSIONS.clear()
        try:
            with mock.patch.object(cutter.util, "run_text",
                                   return_value=(0, "ffmpeg version 6.1.1-full_build Copyright\n", "")):
                chk = cutter.check_ffmpeg("C:/old/ffmpeg.exe")
            self.assertFalse(chk["ok"])
            self.assertEqual(chk["major"], 6)
            self.assertIn("FFmpeg 7", chk["message_ar"])
            with mock.patch.object(cutter, "check_ffmpeg", return_value=chk):
                with self.assertRaises(cutter.EditError) as cm:
                    cutter.make_cut(__file__, {"video": {"index": 0}}, [], work_dir("ff6_") / "x.mkv",
                                    util.NullProgress())
            self.assertIn("FFmpeg 7", cm.exception.message_ar)
        finally:
            cutter._FF_VERSIONS.clear()
        if HAVE_FF:
            self.assertTrue(cutter.check_ffmpeg()["ok"])                   # the ffmpeg of this machine

    def test_source_support(self):
        def pr(fmt, codec="h264", bf=2, video=True):
            return {"format": fmt, "video": {"index": 0, "codec": codec, "has_b_frames": bf} if video else None}
        for fmt in ("matroska,webm", "mov,mp4,m4a,3gp,3g2,mj2"):
            self.assertEqual(cutter.source_support(pr(fmt)), {"ok": True, "needs_remux": False, "format": fmt,
                                                              "reason_ar": ""})
        s = cutter.source_support(pr("mpegts"))
        self.assertTrue(s["ok"] and s["needs_remux"] and "MKV" in s["reason_ar"])
        s = cutter.source_support(pr("avi", "mpeg4", 1))                    # Xvid with B-frames: remux
        self.assertTrue(s["ok"] and s["needs_remux"])
        # H.264/HEVC in AVI is refused up front: without B-frames the MKV copy still moved every picture
        # by two frames on the synthetic "avi_h264_nobf" (the copy's picture check failed after the review)
        s = cutter.source_support(pr("avi", "h264", 0))
        self.assertFalse(s["ok"])
        self.assertIn("MKVToolNix", s["reason_ar"])
        s = cutter.source_support(pr("avi", "h264", 2))                     # no presentation times at all
        self.assertFalse(s["ok"])
        self.assertIn("MKVToolNix", s["reason_ar"])
        self.assertFalse(cutter.source_support(pr("matroska,webm", video=False))["ok"])

    def test_remap_subtitle_jobs(self):
        index_map = {0: 0, 1: 1, 4: 2}
        self.assertEqual(cutter._remap_subtitle_jobs([{"index": 4, "keep": False}, {"index": 9}], index_map),
                         [{"index": 2, "keep": False}])
        self.assertEqual(cutter._remap_subtitle_jobs({4: "a.srt", "x": 1}, index_map), {2: "a.srt"})
        self.assertIsNone(cutter._remap_subtitle_jobs(None, index_map))

    def test_compare_pictures(self):
        ref = [(34.0 + k / 24, f"C{k}") for k in range(30)]
        S = 10.0
        good = [(9.9, "A"), (9.95, "B")] + [(S + k / 24 + 0.0004, f"C{k}") for k in range(30)]
        self.assertTrue(cutter.compare_pictures(good, ref, S, 34.0)[0])
        stale = list(good)
        stale[4] = (stale[4][0], "B")                                         # an old picture shown again
        ok, why = cutter.compare_pictures(stale, ref, S, 34.0)
        self.assertFalse(ok)
        self.assertIn("differs", why)
        late = [(9.9, "A")] + [(S + 0.5 + k / 24, f"C{k}") for k in range(30)]  # R shown 0.5 s late
        self.assertFalse(cutter.compare_pictures(late, ref, S, 34.0)[0])
        back = good[:6] + [(9.95, "B")] + good[6:]                            # picture times go back
        self.assertFalse(cutter.compare_pictures(back, ref, S, 34.0)[0])
        self.assertFalse(cutter.compare_pictures(good[:8], ref, S, 34.0)[0])   # too few pictures

    def test_remux_location_and_cleanup(self):
        tmp = work_dir("remuxloc_")
        try:
            probe = {"size": 10 * 1024 ** 3, "format": "avi"}
            job, out = tmp / "job", tmp / "out" / "Movie.Family.mkv"
            out.parent.mkdir(parents=True)
            got = []

            def fake_remux(movie, pr, d, progress, progress_span=None):
                got.append(Path(d))
                return {"dir": d}
            free = {"job": 1 * 1024 ** 3, "out": 40 * 1024 ** 3}
            with mock.patch.object(cutter, "remux_source", fake_remux), \
                    mock.patch.object(cutter, "_free_bytes",
                                      lambda p: free["job"] if "job" in str(p) else free["out"]), \
                    mock.patch.object(cutter, "_same_drive", lambda a, b: "out" in str(a)):
                cutter._remux_for_cut(tmp / "m.avi", probe, job, out, "r1", util.NullProgress(), (0, 1), None)
                self.assertEqual(got[-1].parent, out.parent)                 # job drive too small -> output drive
                free["job"] = 20 * 1024 ** 3
                cutter._remux_for_cut(tmp / "m.avi", probe, job, out, "r2", util.NullProgress(), (0, 1), None)
                self.assertEqual(got[-1], job / "remux" / "r2")
                free.update(job=1, out=12 * 1024 ** 3)                       # remux + output do not fit
                with self.assertRaises(cutter.EditError) as cm:
                    cutter._remux_for_cut(tmp / "m.avi", probe, job, out, "r3", util.NullProgress(), (0, 1), None)
                self.assertIn("المساحة", cm.exception.message_ar)
            run = tmp / "run"
            for name in ("subs/e002.sup", "attach/f.ttf", "video.ffconcat", "audio.bsf", "plan.json", "mux.log"):
                (run / name).parent.mkdir(parents=True, exist_ok=True)
                (run / name).write_text("x", encoding="utf-8")
            cutter._cleanup_run_dir(run, success=False)
            self.assertEqual(sorted(p.name for p in run.iterdir()), ["audio.bsf", "mux.log", "plan.json",
                                                                     "video.ffconcat"])
            cutter._cleanup_run_dir(run, success=True)
            self.assertEqual(sorted(p.name for p in run.iterdir()), ["mux.log", "plan.json"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_decode_message_baseline(self):
        found = ["[h264 @ 000001f16e7adb00] mmco: unref short failure", "[hevc @ 0x1234] Could not find ref"]
        base = ["[h264 @ 00000222aaaa0000] mmco: unref short failure"]
        real, known = verify._subtract(found, base)
        self.assertEqual(real, ["[hevc @ 0x1234] Could not find ref"])
        self.assertEqual(len(known), 1)
        self.assertEqual(verify._norm_msg(found[0]), "[h264] mmco: unref short failure")


# ---- crafted HEVC access units (Dolby Vision profile 7: EL wrapped in NAL 63, RPU in NAL 62) ---------

def nal_unit(header: bytes, payload: bytes = b"\x80") -> bytes:
    data = header + payload
    return len(data).to_bytes(4, "big") + data


def access_unit(kind: str) -> bytes:
    aud = nal_unit(bytes([35 << 1, 1]), b"\x50")
    if kind == "CRA":
        bl = nal_unit(bytes([21 << 1, 1]), b"\xaf\x00\x11")
        el = nal_unit(bytes([63 << 1, 1, (21 << 1) | 0, 0x09]), b"\xaf\x00\x22")       # EL CRA in UNSPEC63
    else:
        bl = nal_unit(bytes([19 << 1, 1]), b"\xaf\x00\x33")
        el = nal_unit(bytes([63 << 1, 1, (19 << 1) | 0, 0x09]), b"\xaf\x00\x44")
    rpu = nal_unit(bytes([62 << 1, 1]), b"\x19\x08\x09")
    return aud + bl + el + rpu


class TestPatchDolbyVisionP7(unittest.TestCase):
    """CRA -> BLA at the splice targets (S + shift), base layer AND enhancement layer (reference patch())."""

    def test_patch_bl_and_el(self):
        tmp = work_dir("patch_")
        try:
            pad = b"\x00" * 32
            cra, idr = access_unit("CRA"), access_unit("IDR")
            data = pad + cra + pad + idr + pad
            path = tmp / "out.mkv"
            path.write_bytes(data)
            p_cra, p_idr = len(pad), len(pad) * 2 + len(cra)
            pk = [{"pts": 12.334, "dts": 12.25, "pos": p_cra, "size": len(cra), "key": True},
                  {"pts": 20.000, "dts": 19.9, "pos": p_idr, "size": len(idr), "key": True}]
            segs = [{"splice": False, "S": 0.0, "in_type": None},
                    {"splice": True, "S": 11.666, "in_type": "CRA"},
                    {"splice": True, "S": 19.332, "in_type": "IDR"}]
            reps = cutter.patch_splices(path, segs, 0.668, "hevc", packet_list=pk)
            self.assertEqual(len(reps), 1)                                       # only CRA resume points
            self.assertEqual(reps[0]["status"], "patched")
            self.assertEqual((reps[0]["patched_bl"], reps[0]["patched_el"]), (1, 1))
            out = path.read_bytes()
            units = nal.walk_nals(out[p_cra:p_cra + len(cra)], "hevc")
            self.assertEqual([(t, layer) for t, _o, layer, _s, _e in units],
                             [(35, "BL"), (16, "BL"), (16, "EL"), (62, "BL")])    # BLA_W_LP in BL and EL
            self.assertEqual(out[p_idr:p_idr + len(idr)], idr)                   # IDR untouched
            self.assertEqual(len(out), len(data))
            # re-running is safe (already BLA -> unchanged)
            reps2 = cutter.patch_splices(path, segs, 0.668, "hevc", packet_list=pk)
            self.assertEqual(reps2[0]["status"], "unchanged")
            self.assertEqual(cutter.patch_splices(path, segs, 0.668, "h264", packet_list=pk), [])
            # a wrong shift finds no keyframe: nothing is written
            with self.assertRaises(nal.PatchError):
                cutter.patch_splices(path, [segs[0], dict(segs[1], S=5.0)], 0.0, "hevc", packet_list=pk)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


# ---- cut-point choice with a fake media context ------------------------------------------

class FakeCtx:
    def __init__(self, keys=(), scenes=(), gaps=(), end=100.0, fps=24.0):
        self._keys = sorted(keys, key=lambda k: k["pts"])
        self._scenes, self._gaps = list(scenes), list(gaps)
        self.t0, self.end, self.duration = 0.0, end, end
        self.fps, self.frame = fps, 1 / fps

    def keyframes(self, a, b):
        return [k for k in self._keys if a <= k["pts"] <= b]

    def scenes(self, a, b):
        return [s for s in self._scenes if a <= s[0] <= b]

    def gaps(self, a, b):
        return [g for g in self._gaps if g[1] >= a and g[0] <= b]


def key(t, typ="IDR"):
    return {"pts": t, "dts": t - 0.083, "type": typ, "pos": int(t * 1000), "size": 1}


class TestCutPlanChoice(unittest.TestCase):
    def test_v_scene_change_closest_to_start(self):
        ctx = FakeCtx(scenes=[(48.9, 0.3), (49.6, 0.2), (50.6, 0.5)])
        self.assertEqual(cutplan._choose_v(ctx, 50.0)[:2], (49.6, "scene_cut"))
        # (adjusted so that V never lies after the item start: a shot change 0.45 s AFTER it used to be taken as V,
        # keeping the first 0.45 s of the item -- now V stays at the item start)
        self.assertEqual(cutplan._choose_v(FakeCtx(scenes=[(50.45, 0.2)]), 50.0)[:2], (50.0, "frame"))
        # within 0.6 frame after s (labels rounded to the ms) a shot change still counts
        self.assertEqual(cutplan._choose_v(FakeCtx(scenes=[(50.02, 0.4)]), 50.0)[:2], (50.02, "scene_cut"))

    def test_v_never_after_item_start(self):
        # a bad word at [100.0, 100.3] inside continuous speech, a pause right after it
        # and a keyframe in that pause: V used to move INTO the pause (100.42), keeping the word
        ctx = FakeCtx(keys=[key(100.54, "I")], gaps=[(100.30, 101.0)], end=200.0)
        v, kind, _n = cutplan._choose_v(ctx, 100.0)
        self.assertLessEqual(v, 100.0)
        self.assertEqual(kind, "frame")
        r = cutplan._choose_r(ctx, 100.5)[0]
        self.assertGreater(r, v)
        # pause starting 0.45 s after s: still cut at s
        self.assertLessEqual(cutplan._choose_v(FakeCtx(gaps=[(100.45, 101.0)]), 100.0)[0], 100.0)
        # a pause before s is still preferred (cut in the pause, before the line)
        v, kind, notes = cutplan._choose_v(FakeCtx(gaps=[(99.0, 99.6), (100.45, 101.0)]), 100.0)
        self.assertTrue(99.0 <= v <= 99.6 and kind == "pause" and notes)

    def test_v_is_the_frame_shown_at_start(self):
        class FrameCtx(FakeCtx):
            def frame_at(self, s):                       # 24 fps grid
                return int(s * 24 + 1e-9) / 24
        v, kind, _n = cutplan._choose_v(FrameCtx(), 50.03)
        self.assertEqual(kind, "frame")
        self.assertAlmostEqual(v, 50.0, places=6)          # the frame on screen at 50.03, never after it

    def test_r_prefers_idr_for_h264(self):
        # H.264 non-IDR keyframes are not clean resume points; IDRs of the window first
        keys = [key(60.2, "I"), key(61.0, "I"), key(63.0, "IDR")]
        ctx = FakeCtx(keys=keys, gaps=[(60.1, 60.6)])
        self.assertEqual(cutplan._choose_r(ctx, 60.0)[:2], (60.2, "pause"))      # codec unknown: unchanged
        ctx.codec = "h264"
        self.assertEqual(cutplan._choose_r(ctx, 60.0)[:2], (63.0, "keyframe"))
        ctx = FakeCtx(keys=keys[:2], gaps=[(60.1, 60.6)])
        ctx.codec = "h264"                                                        # no IDR in the window
        self.assertEqual(cutplan._choose_r(ctx, 60.0)[:2], (60.2, "pause"))
        ctx = FakeCtx(keys=keys, gaps=[(60.1, 60.6)])
        ctx.codec = "hevc"                                                        # HEVC: CRA -> BLA patch
        self.assertEqual(cutplan._choose_r(ctx, 60.0)[:2], (60.2, "pause"))

    def test_build_removals_checks_coverage(self):
        # the old 'assert' disappeared under python -O; the check now raises EditError
        probe = {"video": {"index": 0, "codec": "hevc", "fps": 24.0}, "duration": 100.0, "start_time": 0.0}
        fake = FakeCtx(keys=[key(t) for t in (12.0, 16.0, 40.0)])
        with mock.patch.object(cutplan._Ctx, "keyframes", lambda self, a, b: fake.keyframes(a, b)), \
                mock.patch.object(cutplan._Ctx, "scenes", lambda self, a, b: []), \
                mock.patch.object(cutplan._Ctx, "gaps", lambda self, a, b: []), \
                mock.patch.object(cutplan._Ctx, "frame_at", lambda self, s: s), \
                mock.patch.object(cutplan, "_choose_v", lambda ctx, s: (s + 0.3, "scene_cut", [])):
            with self.assertRaises(cutter.EditError):
                cutplan.build_removals("movie.mkv", probe, [{"id": "I01", "start": 10.0, "end": 12.0}],
                                       util.NullProgress())

    def test_v_pause_and_frame(self):
        speaking = FakeCtx(gaps=[(47.0, 47.6), (49.0, 49.5), (50.8, 51.0)])      # speech at 50.0
        v, kind, notes = cutplan._choose_v(speaking, 50.0)
        self.assertEqual(kind, "pause")
        self.assertTrue(49.0 <= v <= 49.5 and v <= 50.5)                          # moved into the pause before s
        self.assertTrue(notes)
        quiet = FakeCtx(gaps=[(49.8, 50.4)])
        self.assertEqual(cutplan._choose_v(quiet, 50.0)[:2], (50.0, "pause"))
        nothing = FakeCtx(keys=[key(50.01)])
        self.assertEqual(cutplan._choose_v(nothing, 50.0)[:2], (50.01, "keyframe"))
        self.assertEqual(cutplan._choose_v(FakeCtx(), 50.0)[:2], (50.0, "frame"))
        self.assertEqual(cutplan._choose_v(FakeCtx(), 0.6)[:2], (0.0, "start"))

    def test_r_priorities(self):
        e = 60.0
        keys = [key(60.5, "CRA"), key(61.0, "I"), key(62.0, "IDR"), key(63.5, "IDR")]
        # 1. IDR at a scene change wins even when later
        ctx = FakeCtx(keys=keys, scenes=[(60.5, 0.4), (62.0, 0.3)], gaps=[(60.9, 61.3)])
        self.assertEqual(cutplan._choose_r(ctx, e)[:2], (62.0, "scene_cut"))
        # 2. scene-change keyframe (CRA) inside a pause
        ctx = FakeCtx(keys=keys, scenes=[(60.5, 0.4)], gaps=[(60.4, 60.7)])
        self.assertEqual(cutplan._choose_r(ctx, e)[:2], (60.5, "scene_cut"))
        # 3. first keyframe in a pause
        ctx = FakeCtx(keys=keys, scenes=[], gaps=[(60.9, 61.3)])
        self.assertEqual(cutplan._choose_r(ctx, e)[:2], (61.0, "pause"))
        # 4. scene-change keyframe while people talk
        ctx = FakeCtx(keys=keys, scenes=[(61.0, 0.4)], gaps=[])
        self.assertEqual(cutplan._choose_r(ctx, e)[:2], (61.0, "scene_cut"))
        # 5. first keyframe >= e
        ctx = FakeCtx(keys=keys)
        self.assertEqual(cutplan._choose_r(ctx, e)[:2], (60.5, "keyframe"))
        # never before e; to the end near the end
        self.assertGreaterEqual(cutplan._choose_r(FakeCtx(keys=[key(59.9), key(60.0)]), e)[0], e)
        self.assertEqual(cutplan._choose_r(FakeCtx(keys=keys, end=60.5), e)[:2], (None, "end"))
        far = FakeCtx(keys=[key(75.0)])
        r, kind, notes = cutplan._choose_r(far, e)
        self.assertEqual((r, kind), (75.0, "keyframe"))
        self.assertTrue(notes)

    def test_build_removals_merging(self):
        probe = {"video": {"index": 0, "codec": "hevc", "fps": 24.0}, "duration": 100.0, "start_time": 0.0}
        fake = FakeCtx(keys=[key(t) for t in (12.0, 13.0, 16.0, 34.0, 40.0)], scenes=[(10.0, 0.5)])
        items = [{"id": "I02", "start": 13.5, "end": 15.5, "title_ar": "ب"},
                 {"id": "I01", "start": 10.1, "end": 12.4, "title_ar": "أ"},      # < 2 s apart -> one interval
                 {"id": "I03", "start": 30.0, "end": 30.5, "title_ar": "ج"},      # resumes at 34.0 ...
                 {"id": "I04", "start": 32.6, "end": 39.0, "title_ar": "د"},      # ... after this V: merged
                 {"id": "I05", "start": 95.0, "end": 99.5, "title_ar": "هـ"}]
        with mock.patch.object(cutplan._Ctx, "keyframes", lambda self, a, b: fake.keyframes(a, b)), \
                mock.patch.object(cutplan._Ctx, "scenes", lambda self, a, b: fake.scenes(a, b)), \
                mock.patch.object(cutplan._Ctx, "gaps", lambda self, a, b: fake.gaps(a, b)):
            rems = cutplan.build_removals("movie.mkv", probe, items, util.NullProgress())
        self.assertEqual([r["item_ids"] for r in rems], [["I01", "I02"], ["I03", "I04"], ["I05"]])
        self.assertEqual((rems[0]["V"], rems[0]["v_kind"], rems[0]["R"]), (10.0, "scene_cut", 16.0))
        self.assertEqual(rems[1]["R"], 40.0)
        self.assertEqual((rems[2]["R"], rems[2]["r_kind"]), (None, "end"))
        self.assertEqual(rems[0]["label"], "أ، ب")
        for r in rems:
            self.assertLessEqual(r["V"], r["item_start"] + 0.5)
            self.assertTrue(r["R"] is None or r["R"] >= r["item_end"])

    def test_merge_intervals(self):
        ivs = cutplan.merge_intervals([{"id": "a", "start": 5, "end": 8}, {"id": "b", "start": 9.9, "end": 12},
                                       {"id": "c", "start": 20, "end": 25}, {"id": "d", "start": 50, "end": 49}],
                                      30.0, pad_before=1.0, pad_after=1.0)
        self.assertEqual([(iv["s"], iv["e"], iv["ids"]) for iv in ivs],
                         [(4.0, 13.0, ["a", "b"]), (19.0, 26.0, ["c"])])


# ============================================================================ synthetic media

def make_media(kind: str) -> Path:
    require_ffmpeg()
    import tests.make_test_media as mtm
    return mtm.make(kind, MEDIA_DIR)


class TestAudioResync(unittest.TestCase):
    """A few audio-decoder messages right at a splice (HE-AAC SBR state after a lossless cut, seen
    at the 18th splice of the reference long movie) are reported as a possible short click, not as a
    broken splice; video-decoder messages and floods of audio errors stay errors."""

    def test_split(self):
        aac = "[aac @ 000001aa4f37d600] env_facs_q 255 is invalid"
        h264 = "[h264 @ 000002bb11112222] error while decoding MB 10 20"
        self.assertEqual(verify.split_audio_resync([aac]), ([], [aac]))
        self.assertEqual(verify.split_audio_resync([h264, aac]), ([h264], [aac]))
        self.assertEqual(verify.split_audio_resync([h264]), ([h264], []))
        flood = [aac] * (verify.MAX_AUDIO_RESYNC + 1)
        self.assertEqual(verify.split_audio_resync(flood), (flood, []))
        self.assertEqual(verify.split_audio_resync([]), ([], []))

    def test_summary_mentions_the_click(self):
        res = {"splices": [{"n": 1, "resume_ok": True, "end_ok": True, "leaked_frames": [], "decode_errors": [],
                            "picture_ok": True, "audio_notes": ["[aac @ 0] env_facs_q 255 is invalid"]}],
               "exact": True, "decode_ok": True, "duration_ok": True}
        text = verify._summary_ar(res)
        self.assertIn("كلها دقيقة", text)
        self.assertIn("طقطقة", text)


class TestRemuxSources(unittest.TestCase):
    """Sources the concat demuxer cannot cut directly are copied losslessly into a
    temporary MKV first (M2TS starting at 11.4 s, MPEG-TS starting at 601 s, Xvid AVI with packed
    B-frames) and cut exactly; H.264 in AVI is refused before any work (source_support)."""

    def cut(self, kind: str):
        from familyfilter.media import probe as mprobe
        src = make_media(kind)
        pr = mprobe.probe(src)
        t0 = float(pr.get("start_time") or 0.0)
        import tests.make_test_media as mtm
        scenes = mtm.spec("h264_srt_ass")["scene_starts"]
        items = [{"id": "I01", "start": t0 + scenes[2], "end": t0 + scenes[3], "title_ar": "مشهد"},
                 {"id": "I02", "start": t0 + 33.4, "end": t0 + 35.2, "title_ar": "كلام"}]
        tmp = work_dir(f"remux_{kind}_")
        try:
            res = cutter.make_cut(src, pr, items, tmp / "out.Family.mkv", util.NullProgress(), job_dir=tmp / "job")
            return pr, items, res
        finally:
            if not KEEP:
                shutil.rmtree(tmp, ignore_errors=True)

    def check(self, kind: str):
        pr, items, res = self.cut(kind)
        v = res["verification"]
        self.assertTrue(v["ok"], v)
        self.assertEqual(res["uncovered"], [])
        self.assertEqual([c["covered"] for c in res["coverage"]], [True, True])
        self.assertEqual(len(v["splices"]), 2)
        for s in v["splices"]:
            self.assertTrue(s["resume_ok"] and s["end_ok"] and not s["leaked_frames"] and not s["decode_errors"], s)
        removed = sum(r["R"] - r["V"] for r in res["removals"])
        self.assertGreaterEqual(removed, sum(i["end"] - i["start"] for i in items) - 0.05)
        return pr, res

    def test_m2ts_with_start_offset(self):
        pr, _res = self.check("m2ts_h264")
        self.assertGreater(float(pr["start_time"]), 1.0)

    def test_ts_starting_at_600s(self):
        pr, _res = self.check("ts_h264_600")
        self.assertGreater(float(pr["start_time"]), 600.0)

    def test_xvid_avi_with_packed_b_frames(self):
        self.check("avi_xvid_bf")

    def test_h264_avi_refused_up_front(self):
        from familyfilter.media import probe as mprobe
        for kind in ("avi_h264", "avi_h264_nobf"):
            s = cutter.source_support(mprobe.probe(make_media(kind)))
            self.assertFalse(s["ok"], kind)
            self.assertIn("MKVToolNix", s["reason_ar"])


class TestSyntheticH264(unittest.TestCase):
    """H.264 open GOP MKV with SRT + ASS + font + chapters: removals at the start, at a scene cut,
    mid-shot and at the end; a new Arabic subtitle (default) and an external SRT."""

    @classmethod
    def setUpClass(cls):
        cls.movie = make_media("h264_srt_ass")
        import tests.make_test_media as mtm
        from familyfilter.media import probe as mprobe
        cls.spec = mtm.spec("h264_srt_ass")
        cls.probe = mprobe.probe(cls.movie)
        cls.tmp = work_dir("edit_h264_")
        cls.items = [{"id": "I01", "start": 0.0, "end": 2.0, "title_ar": "بداية"},
                     {"id": "I02", "start": 9.8, "end": 16.4, "title_ar": "مشهد"},
                     {"id": "I03", "start": 30.0, "end": 31.1, "title_ar": "وسط"},
                     {"id": "I04", "start": 57.0, "end": 60.0, "title_ar": "نهاية"}]
        new = cls.tmp / "new_ar.srt"
        srt.write_srt(new, [(c[0], c[1], f"سطر {n}") for n, c in enumerate(cls.spec["cues"], 1)])
        ext = cls.tmp / "ext_00.srt"
        srt.write_srt(ext, [(c[0], c[1], f"ext {n}") for n, c in enumerate(cls.spec["cues"], 1)])
        cls.new_cues = srt.read_srt(new)
        cls.out = cls.tmp / "out dir [x]" / "h264 'cut' نسخة.mkv"
        cls.progress = util.NullProgress()
        cls.res = cutter.make_cut(
            cls.movie, cls.probe, cls.items, cls.out, cls.progress, job_dir=cls.tmp / "job",
            new_subs=[{"path": str(new), "language": "ara", "title": "العربية", "default": True}],
            external_subs=[{"srt": str(ext), "ass": None, "language": "fre", "title": "Français",
                            "forced": False, "hearing_impaired": False, "name": "movie.fr.srt"}])
        from familyfilter.media import probe as mprobe2
        cls.out_probe = mprobe2.probe(cls.out)
        cls.plan = json.loads((Path(cls.res["run_dir"]) / "plan.json").read_text(encoding="utf-8"))

    @classmethod
    def tearDownClass(cls):
        if not KEEP:
            shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_removals_and_kinds(self):
        rem = self.res["removals"]
        self.assertEqual(len(rem), 4)
        self.assertEqual((rem[0]["V"], rem[0]["v_kind"]), (0.0, "start"))
        self.assertEqual((rem[1]["V"], rem[1]["v_kind"], rem[1]["R"]), (9.75, "scene_cut", 16.5))
        self.assertEqual(rem[3]["r_kind"], "end")
        self.assertIsNone(rem[3]["R"])
        for r in rem:
            self.assertTrue(r["v_kind_ar"] and r["r_kind_ar"])
        for it, r in zip(self.items, rem):
            self.assertLessEqual(r["V"], it["start"] + 0.5)
            self.assertTrue(r["R"] is None or r["R"] >= it["end"])

    def test_verification(self):
        v = self.res["verification"]
        self.assertTrue(v["ok"], v)
        self.assertTrue(v["exact"] and v["decode_ok"] and v["duration_ok"])
        kinds = [s["kind"] for s in v["splices"]]
        self.assertEqual(kinds, ["start", "splice", "splice", "end"])
        for s in v["splices"]:
            self.assertFalse(s["leaked_frames"], s)
            self.assertNotEqual(s["resume_ok"], False, s)
            self.assertNotEqual(s["end_ok"], False, s)
            self.assertFalse(s["decode_errors"], s)
        self.assertEqual(full_decode_errors(self.out), [])                         # whole file decodes cleanly
        self.assertEqual(self.res["warnings"], [])
        self.assertTrue(Path(self.res["splice_sheet"]).is_file())

    def test_stream_copy_and_tracks(self):
        op = self.out_probe
        self.assertEqual(op["video"]["codec"], "h264")
        self.assertEqual(len(op["audio"]), 1)
        self.assertTrue(op["audio"][0]["default"])
        subs = op["subtitles"]
        self.assertEqual([(s["codec"], s["language"]) for s in subs],
                         [("subrip", "ara"), ("subrip", "fre"), ("subrip", "eng"), ("ass", "eng")])
        self.assertEqual([s["default"] for s in subs], [True, False, False, False])      # new track is default
        self.assertEqual(subs[0]["title"], "العربية")
        self.assertTrue(subs[3]["hearing_impaired"])
        fonts = [a for a in op["attachments"] if not a["attached_pic"]]
        self.assertEqual([(a["filename"], a["mimetype"]) for a in fonts], [("arial.ttf", "application/x-truetype-font")])
        self.assertEqual(op["title"], "Family Film synthetic H.264 - Family Edit")
        # untouched packets: the resume keyframe of splice 2 is byte-identical in size (stream copy,
        # no h264_mp4toannexb from the concat demuxer)
        src_key = [p for p in nal.packets(self.movie, 16.4, 16.6) if p["key"]][0]
        S = self.plan["segments"][1]["S"] + self.res["shift"]
        out_key = [p for p in nal.packets(self.out, S - 0.01, S + 0.01, "0") if p["key"]][0]
        self.assertEqual(out_key["size"], src_key["size"])

    def test_subtitles_retimed(self):
        segs, shift = self.plan["segments"], self.res["shift"]
        got = srt.read_srt(extract_sub(self.out, 0, self.tmp / "o_new.srt"))
        want = []
        for c in self.new_cues:
            r, _why = retime.map_interval(segs, c.start, c.end)
            if r is not None and r[1] - r[0] >= retime.MIN_CUE:
                want.append(c.text)
        self.assertEqual([c.text.replace(util.RLE, "") for c in got], want)
        self.assertLess(len(got), len(self.new_cues))
        for c in got:                                                             # RTL marks on every line
            self.assertTrue(all(line.startswith(util.RLE) for line in c.text.split("\n")))
        # a cue kept whole keeps its length and moves by the plan's offset + global shift
        src = {c.text: c for c in self.new_cues}
        for c in got:
            s = src[c.text.replace(util.RLE, "")]
            m = seg_of(segs, s.start)
            if m is not None and abs((s.end - s.start) - (c.end - c.start)) < 0.002:
                self.assertAlmostEqual(c.start, m + shift, delta=0.002)
        eng = srt.read_srt(extract_sub(self.out, 2, self.tmp / "o_eng.srt"))
        self.assertEqual(len(eng), len(got))
        ass = (extract_sub(self.out, 3, self.tmp / "o.ass", "ass")).read_text(encoding="utf-8")
        events = [ln for ln in ass.splitlines() if ln.startswith("Dialogue:")]
        self.assertEqual(len(events), len(eng))
        self.assertIn("[V4+ Styles]", ass)
        ext = srt.read_srt(extract_sub(self.out, 1, self.tmp / "o_ext.srt"))
        self.assertEqual(len(ext), len(got))

    def test_sidecar_copy_next_to_output(self):
        side = [Path(p) for p in self.res["sidecar_files"]]
        self.assertEqual([p.name for p in side], ["h264 'cut' نسخة.ar.srt"])
        self.assertEqual(side[0].parent, self.out.parent)
        cues = srt.read_srt(side[0])
        embedded = srt.read_srt(self.tmp / "o_new.srt") if (self.tmp / "o_new.srt").is_file() else \
            srt.read_srt(extract_sub(self.out, 0, self.tmp / "o_new2.srt"))
        self.assertEqual(len(cues), len(embedded))
        for a, b in zip(cues, embedded):                                          # same timeline as the movie
            self.assertAlmostEqual(a.start, b.start, delta=0.002)
            self.assertTrue(a.text.startswith(util.RLE))

    def test_chapters_retimed(self):
        chs = self.out_probe["chapters"]
        segs, shift = self.plan["segments"], self.res["shift"]
        self.assertEqual([c["title"] for c in chs], ["Opening", "Middle", "Ending"])
        self.assertAlmostEqual(chs[0]["start"], 0.0, delta=0.002)               # moved to the first kept frame
        self.assertAlmostEqual(chs[1]["start"], seg_of(segs, 20.0) + shift, delta=0.002)
        self.assertAlmostEqual(chs[2]["start"], seg_of(segs, 40.0) + shift, delta=0.002)

    def test_duration(self):
        rem = self.res["removals"]
        kept = (rem[1]["V"] - rem[0]["R"]) + (rem[2]["V"] - rem[1]["R"]) + (rem[3]["V"] - rem[2]["R"])
        self.assertAlmostEqual(self.res["duration"] - self.res["shift"], kept, delta=0.25)
        self.assertAlmostEqual(self.res["removed_seconds"], self.probe["duration"] - kept, delta=0.25)

    def test_never_overwrites(self):
        with self.assertRaises(cutter.EditError):
            cutter.make_cut(self.movie, self.probe, [], self.out, util.NullProgress(), job_dir=self.tmp / "job")
        with self.assertRaises(cutter.EditError):
            cutter.make_cut(self.movie, self.probe, [], self.movie, util.NullProgress(), job_dir=self.tmp / "job")


class TestSyntheticOptions(unittest.TestCase):
    """No removal (subtitle-only job), subtitle_jobs overrides, cancel and disk-space check."""

    @classmethod
    def setUpClass(cls):
        cls.movie = make_media("h264_srt_ass")
        from familyfilter.media import probe as mprobe
        cls.probe = mprobe.probe(cls.movie)
        cls.tmp = work_dir("edit_opts_")

    @classmethod
    def tearDownClass(cls):
        if not KEEP:
            shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_no_removal_and_track_override(self):
        out = self.tmp / "remux.mkv"
        res = cutter.make_cut(self.movie, self.probe, [], out, util.NullProgress(), job_dir=self.tmp / "job",
                              subtitle_jobs=[{"index": 3, "keep": False},
                                             {"index": 2, "title": "English (Family)"}])
        self.assertEqual(res["removals"], [])
        self.assertAlmostEqual(res["duration"], self.probe["duration"], delta=0.1)
        from familyfilter.media import probe as mprobe
        op = mprobe.probe(out)
        self.assertEqual([(s["codec"], s["title"]) for s in op["subtitles"]], [("subrip", "English (Family)")])
        self.assertIsNone(res["splice_sheet"])
        self.assertEqual(full_decode_errors(out), [])

    def test_cancel_leaves_nothing(self):
        out = self.tmp / "cancelled.mkv"
        prog = util.NullProgress()
        prog.cancel()
        with self.assertRaises(util.Cancelled):
            cutter.make_cut(self.movie, self.probe, [{"start": 10.0, "end": 12.0}], out, prog,
                            job_dir=self.tmp / "job")
        self.assertFalse(out.exists())
        self.assertFalse(out.with_name(out.stem + ".partial.mkv").exists())

    def test_disk_space_check(self):
        out = self.tmp / "nospace.mkv"
        import types
        fake = types.SimpleNamespace(total=10, used=9, free=1)
        with mock.patch.object(cutter.shutil, "disk_usage", return_value=fake):
            with self.assertRaises(cutter.EditError) as cm:
                cutter.make_cut(self.movie, self.probe, [], out, util.NullProgress(), job_dir=self.tmp / "job",
                                removals=[{"V": 10.0, "R": 16.5}])
        self.assertIn("المساحة", cm.exception.message_ar)
        self.assertFalse(out.exists())


class TestSyntheticHevcCra(unittest.TestCase):
    """HEVC open GOP: resume points are CRA keyframes with leading (RASL) pictures -> dropped, and
    the CRA rewritten to BLA after muxing; the output decodes without errors."""

    @classmethod
    def setUpClass(cls):
        cls.movie = make_media("hevc_cra")
        from familyfilter.media import probe as mprobe
        cls.probe = mprobe.probe(cls.movie)
        cls.tmp = work_dir("edit_hevc_")
        cls.out = cls.tmp / "hevc_cut.mkv"
        removals = [{"V": 5.25, "R": 12.0, "label": "a", "item_ids": ["I01"], "v_kind": "scene_cut",
                     "r_kind": "scene_cut"},
                    {"V": 25.0, "R": 28.25, "label": "b", "item_ids": ["I02"], "v_kind": "frame",
                     "r_kind": "keyframe"}]
        cls.res = cutter.make_cut(cls.movie, cls.probe, [], cls.out, util.NullProgress(), job_dir=cls.tmp / "job",
                                  removals=removals)
        cls.plan = json.loads((Path(cls.res["run_dir"]) / "plan.json").read_text(encoding="utf-8"))

    @classmethod
    def tearDownClass(cls):
        if not KEEP:
            shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_cra_patched_to_bla(self):
        resolved = self.plan["resolved"]
        self.assertEqual([r["re_type"] for r in resolved], ["CRA", "CRA"])
        self.assertTrue(any(r["leading"] > 0 for r in resolved))                # RASL pictures dropped
        self.assertEqual([p["status"] for p in self.res["patch"]], ["patched", "patched"])
        for seg in self.plan["segments"][1:]:
            t = seg["S"] + self.res["shift"]
            keys = [p for p in nal.packets(self.out, t - 0.01, t + 0.01, "0") if p["key"]]
            self.assertEqual(len(keys), 1)
            self.assertEqual(nal.slice_type(self.out, keys[0], "hevc"), "BLA")

    def test_clean_decode_and_exact_splices(self):
        v = self.res["verification"]
        self.assertTrue(v["ok"], v)
        for s in v["splices"]:
            self.assertTrue(s["resume_ok"] and s["end_ok"] and not s["leaked_frames"], s)
        self.assertEqual(full_decode_errors(self.out), [])

    def test_retimed_srt(self):
        out = srt.read_srt(extract_sub(self.out, 0, self.tmp / "o.srt"))
        import tests.make_test_media as mtm
        cues = mtm.spec("hevc_cra")["cues"]
        self.assertLess(len(out), len(cues))
        self.assertGreater(len(out), len(cues) // 2)


# ---- PGS ------------------------------------------------------------------------------------

def pg(pts: int, dts: int, typ: int, payload: bytes = b"") -> bytes:
    return b"PG" + struct.pack(">II", pts, dts) + bytes([typ]) + struct.pack(">H", len(payload)) + payload


def display_set(t: float, comp: int, state: int, nobj: int) -> bytes:
    p = int(round(t * 90000))
    pcs = struct.pack(">HHBHBBBB", 320, 180, 0x10, comp, state, 0, 0, nobj)
    for k in range(nobj):
        pcs += struct.pack(">HBBHH", k, 0, 0, 10, 150)
    wds = bytes([1]) + struct.pack(">BHHHH", 0, 10, 150, 64, 16)
    out = pg(p, p, 0x16, pcs) + pg(p, p, 0x17, wds)
    if nobj:
        rle = struct.pack(">HH", 8, 1) + bytes([1] * 8) + bytes([0, 0])
        out += pg(p, p, 0x14, bytes([0, 0, 1, 235, 128, 128, 255]))
        out += pg(p, p, 0x15, struct.pack(">HBB", 0, 0, 0xC0) + len(rle).to_bytes(3, "big") + rle)
    return out + pg(p, p, 0x80)


class TestSyntheticPgs(unittest.TestCase):
    """A PGS track (crafted display sets) is retimed as SUP and stays a PGS track."""

    def test_pgs_track(self):
        require_ffmpeg()
        tmp = work_dir("edit_pgs_")
        try:
            sup = tmp / "in.sup"
            sup.write_bytes(b"".join([display_set(1.0, 0, 0x80, 1), display_set(2.0, 1, 0x00, 0),
                                      display_set(4.0, 2, 0x80, 1), display_set(5.0, 3, 0x00, 0),
                                      display_set(8.0, 4, 0x80, 1), display_set(9.0, 5, 0x00, 0)]))
            movie = tmp / "pgs فلم [x] 'q'.mkv"                                  # ffconcat quoting of the source
            util.run([TOOLS["ffmpeg"], "-hide_banner", "-v", "error", "-y", "-copyts",
                      "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24:duration=12",
                      "-f", "lavfi", "-i", "sine=frequency=300:duration=12", "-f", "sup", "-i", sup,
                      "-map", "0:v", "-map", "1:a", "-map", "2:s", "-c:v", "libx264", "-preset", "ultrafast",
                      "-g", "24", "-sc_threshold", "0", "-bf", "0", "-c:a", "aac", "-c:s", "copy",
                      "-metadata:s:s:0", "language=eng", movie], check=True, timeout=300)
            from familyfilter.media import probe as mprobe
            probe = mprobe.probe(movie)
            out = tmp / "pgs_cut.mkv"
            res = cutter.make_cut(movie, probe, [], out, util.NullProgress(), job_dir=tmp / "job",
                                  removals=[{"V": 3.0, "R": 6.0}])
            self.assertTrue(res["verification"]["ok"], res["verification"])
            op = mprobe.probe(out)
            self.assertEqual([s["codec"] for s in op["subtitles"]], ["hdmv_pgs_subtitle"])
            got = extract_sub(out, 0, tmp / "o.sup", "sup")
            sets = retime.read_sup(got)
            times = [round(retime._ds_info(ds)[0] - res["shift"], 2) for ds in sets]
            self.assertEqual(times, [1.0, 2.0, 5.0, 6.0])                         # 4.0/5.0 cut, 8.0/9.0 - 3 s
        finally:
            if not KEEP:
                shutil.rmtree(tmp, ignore_errors=True)


# ============================================================================ real 4K Dolby Vision MP4

class TestRealDolbyVisionMp4(unittest.TestCase):
    """4K HEVC Dolby Vision profile 8 + HDR10, 11 E-AC3, 42 mov_text, cover: one removal at a scene
    cut, one mid-shot in a speech pause, one reaching the end."""

    @classmethod
    def setUpClass(cls):
        require_ffmpeg(REAL_MP4)
        from familyfilter.media import probe as mprobe
        cls.probe = mprobe.probe(REAL_MP4)
        cls.tmp = work_dir("edit_real_")
        cls.items = [{"id": "I01", "start": 100.7, "end": 104.3, "title_ar": "مشهد"},
                     {"id": "I02", "start": 147.2, "end": 148.2, "title_ar": "لفظ"},
                     {"id": "I03", "start": 236.6, "end": 240.2, "title_ar": "نهاية"}]
        new = cls.tmp / "new_ar.srt"
        srt.write_srt(new, [(1.0, 3.0, "مرحبا"), (101.0, 103.0, "محذوف"), (120.0, 122.0, "باقٍ")])
        cls.out = cls.tmp / "Real DV.Family.mkv"
        cls.res = cutter.make_cut(REAL_MP4, cls.probe, cls.items, cls.out, util.NullProgress(),
                                  job_dir=cls.tmp / "job",
                                  new_subs=[{"path": str(new), "language": "ara", "title": "العربية", "default": True}])
        cls.out_probe = mprobe.probe(cls.out)
        cls.plan = json.loads((Path(cls.res["run_dir"]) / "plan.json").read_text(encoding="utf-8"))

    @classmethod
    def tearDownClass(cls):
        if not KEEP and hasattr(cls, "tmp"):
            shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_cut_points(self):
        rem = self.res["removals"]
        self.assertEqual([(r["v_kind"], r["r_kind"]) for r in rem],
                         [("scene_cut", "scene_cut"), ("pause", "keyframe"), ("scene_cut", "end")])
        self.assertEqual(rem[0]["V"], 100.642)
        self.assertEqual(rem[0]["R"], 104.521)
        self.assertEqual(rem[1]["R"], 148.648)
        self.assertIsNone(rem[2]["R"])

    def test_splices_exact_and_decode_clean(self):
        v = self.res["verification"]
        self.assertTrue(v["ok"], v)
        self.assertTrue(v["exact"] and v["decode_ok"])
        self.assertEqual(len(v["splices"]), 3)
        for s in v["splices"]:
            self.assertFalse(s["leaked_frames"], s)
            self.assertFalse(s["decode_errors"], s)
            self.assertNotEqual(s["resume_ok"], False, s)
            self.assertTrue(s["end_ok"], s)
            self.assertLess(s["hold_s"] or 0.0, 0.1)
            self.assertLess(s["audio_gap_s"], 0.1)
            self.assertLess(s["audio_overlap_s"], 0.032)                         # < one E-AC3 frame
        self.assertTrue(Path(self.res["splice_sheet"]).is_file())

    def test_dolby_vision_and_hdr_kept(self):
        src_v, out_v = self.probe["video"], self.out_probe["video"]
        self.assertEqual((out_v["codec"], out_v["width"], out_v["height"]), ("hevc", 3832, 1600))
        self.assertEqual((out_v["hdr"], out_v["pix_fmt"]), ("pq", "yuv420p10le"))
        self.assertIsNotNone(out_v["dv"])
        self.assertEqual(out_v["dv"]["profile"], src_v["dv"]["profile"])
        self.assertTrue(out_v["dv"]["rpu"])
        sd = ffprobe_json(self.out, "-select_streams", "v:0", "-show_entries", "stream_side_data_list")
        has_record = any("dovi" in str(x.get("side_data_type", "")).lower()
                         for st in sd.get("streams", []) for x in st.get("side_data_list") or [])
        if src_v["dv"]["source"] == "config":                                   # record in the source -> kept
            self.assertTrue(has_record)
        else:                                                                    # excerpt: in-band RPU only
            self.assertEqual(out_v["dv"]["source"], "rpu")

    def test_audio_tracks(self):
        self.assertEqual(len(self.out_probe["audio"]), 11)
        self.assertEqual([a["language"] for a in self.out_probe["audio"]], [a["language"] for a in self.probe["audio"]])
        self.assertEqual([a["codec"] for a in self.out_probe["audio"]], ["eac3"] * 11)
        self.assertEqual([a["default"] for a in self.out_probe["audio"]], [a["default"] for a in self.probe["audio"]])

    def test_subtitles_present_and_retimed(self):
        subs = self.out_probe["subtitles"]
        self.assertEqual(len(subs), 43)                                         # new track + all 42
        self.assertEqual((subs[0]["language"], subs[0]["default"]), ("ara", True))
        self.assertFalse(any(s["default"] for s in subs[1:]))
        self.assertEqual([s["language"] for s in subs[1:]], [s["language"] for s in self.probe["subtitles"]])
        self.assertEqual({s["codec"] for s in subs}, {"subrip"})
        segs, shift = self.plan["segments"], self.res["shift"]
        src_dir = self.tmp / "job" / "subs"
        cut_ranges = [(r["V"], r["R"] if r["R"] is not None else 1e9) for r in self.res["removals"]]
        for rel in (1, 2):                                                       # English, English SDH
            src = srt.read_srt(src_dir / f"s{rel - 1:02d}.srt")
            got = srt.read_srt(extract_sub(self.out, rel, self.tmp / f"o{rel}.srt"))
            self.assertLess(len(got), len(src))
            self.assertGreater(len(got), 0.75 * len(src))
            out_texts = [c.text for c in got]
            count = {}
            for c in src:
                count[c.text] = count.get(c.text, 0) + 1
            moved = 0
            for c in src:
                if count[c.text] != 1:
                    continue                                                     # repeated texts ([GASPS] ...)
                inside_cut = any(a <= c.start and c.end <= b for a, b in cut_ranges)
                near_cut = any(a - 4.0 < c.end and c.start < b + 4.0 for a, b in cut_ranges)
                if inside_cut:                                                   # removed with its scene
                    self.assertNotIn(c.text, out_texts)
                elif not near_cut:                                               # kept whole, moved exactly
                    self.assertIn(c.text, out_texts)
                    o = got[out_texts.index(c.text)]
                    self.assertAlmostEqual(o.start, seg_of(segs, c.start) + shift, delta=0.002)
                    # (an end may move earlier: retime fixes cues that overlap the next one)
                    self.assertLessEqual(o.end, seg_of(segs, c.start) + (c.end - c.start) + shift + 0.002)
                    moved += c.start > 104.521
            self.assertGreater(moved, 5)
        new = srt.read_srt(extract_sub(self.out, 0, self.tmp / "o_ar.srt"))
        self.assertEqual([c.text.replace(util.RLE, "") for c in new], ["مرحبا", "باقٍ"])
        side = srt.read_srt(Path(self.res["sidecar_files"][0]))
        self.assertEqual(len(side), len(new))
        for x, y in zip(side, new):                                              # same timeline (ms rounding)
            self.assertAlmostEqual(x.start, y.start, delta=0.002)

    def test_chapters_cover_and_duration(self):
        segs, shift = self.plan["segments"], self.res["shift"]
        chs = self.out_probe["chapters"]
        self.assertEqual(len(chs), 2)
        self.assertAlmostEqual(chs[0]["start"], 0.0, delta=0.002)
        self.assertAlmostEqual(chs[1]["start"], seg_of(segs, 180.0) + shift, delta=0.002)
        covers = [a for a in self.out_probe["attachments"] if a["attached_pic"]]
        self.assertEqual(len(covers), 1)
        self.assertEqual((covers[0]["filename"], covers[0]["mimetype"]), ("cover.jpg", "image/jpeg"))
        rem = self.res["removals"]
        removed = (rem[0]["R"] - rem[0]["V"]) + (rem[1]["R"] - rem[1]["V"])     # + everything from V3 on
        self.assertAlmostEqual(self.res["duration"] - shift, rem[2]["V"] - removed, delta=0.25)
        self.assertAlmostEqual(self.res["removed_seconds"], self.probe["duration"] - (rem[2]["V"] - removed),
                               delta=0.25)
        streams = ffprobe_json(self.out, "-show_entries", "stream=codec_type")["streams"]
        self.assertFalse([s for s in streams if s.get("codec_type") == "data"])   # data streams dropped


LONG_MOVIE = tests.LONG_MOVIE                                  # the reference full-length movie (tests/__init__.py)


class TestRealLongMovie(unittest.TestCase):
    """The whole movie (a full-length H.264 + HE-AAC MP4, coarse interleaving, sidecar SRT): three hand-marked
    scenes (M1, V3, S6; see tests/__init__.py) are removed; the sidecar lines inside them disappear."""

    @classmethod
    def setUpClass(cls):
        require_ffmpeg(LONG_MOVIE)
        from familyfilter.media import probe as mprobe
        from familyfilter.subs import sidecar
        cls.probe = mprobe.probe(LONG_MOVIE)
        cls.tmp = work_dir("edit_long_movie_")
        cls.side = [s for s in sidecar.prepare_sidecars(LONG_MOVIE, cls.tmp / "job" / "subs") if s.get("srt")]
        t = util.parse_time
        cls.items = [{"id": "M1", "start": t("0:14:31.537"), "end": t("0:14:36.626"), "title_ar": "قبلة"},
                     {"id": "V3", "start": t("0:57:09.134"), "end": t("0:57:12.721"), "title_ar": "لفظ"},
                     {"id": "S6", "start": t("2:28:53.925"), "end": t("2:31:08.059"), "title_ar": "مشهد"}]
        cls.out = cls.tmp / "long_movie.Family.mkv"
        cls.res = cutter.make_cut(LONG_MOVIE, cls.probe, cls.items, cls.out, util.NullProgress(),
                                  job_dir=cls.tmp / "job", external_subs=cls.side)
        cls.plan = json.loads((Path(cls.res["run_dir"]) / "plan.json").read_text(encoding="utf-8"))

    @classmethod
    def tearDownClass(cls):
        if not KEEP and hasattr(cls, "tmp"):
            shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_splices(self):
        v = self.res["verification"]
        self.assertTrue(v["ok"], v)
        for s in v["splices"]:
            self.assertTrue(s["resume_ok"] and s["end_ok"] and not s["leaked_frames"], s)
            self.assertFalse(s["decode_errors"], s)
            self.assertLess(s["audio_gap_s"], 0.1, s)                            # coarse interleaving handled
            self.assertLess(s["audio_overlap_s"], 0.064, s)                      # < one HE-AAC frame
        for it, r in zip(self.items, self.res["removals"]):
            self.assertLessEqual(r["V"], it["start"] + 0.5)
            self.assertGreaterEqual(r["R"], it["end"])
        self.assertFalse(self.res["warnings"])

    def test_sidecar_lines_inside_cuts_disappear(self):
        self.assertEqual(len(self.side), 1)
        src = srt.read_srt(self.side[0]["srt"])
        got = srt.read_srt(extract_sub(self.out, 0, self.tmp / "o.srt"))
        cuts = [(r["V"], r["R"]) for r in self.res["removals"]]
        inside = [c for c in src if any(a <= c.start and c.end <= b for a, b in cuts)]
        self.assertGreater(len(inside), 10)
        texts = [c.text for c in got]
        for c in inside:
            if sum(1 for x in src if x.text == c.text) == 1:
                self.assertNotIn(c.text, texts)
        self.assertLess(len(got), len(src) - len(inside) + 1)
        segs, shift = self.plan["segments"], self.res["shift"]
        unique = [c for c in src if sum(1 for x in src if x.text == c.text) == 1]
        late = [c for c in unique if c.start > 9100.0][:5]                        # after the last cut
        self.assertEqual(len(late), 5)
        for c in late:
            o = got[texts.index(c.text)]
            self.assertAlmostEqual(o.start, seg_of(segs, c.start) + shift, delta=0.002)

    def test_duration(self):
        removed = sum(r["R"] - r["V"] for r in self.res["removals"])
        self.assertAlmostEqual(self.res["duration"] - self.res["shift"], self.probe["video"]["duration"] - removed,
                               delta=0.25)


if __name__ == "__main__":
    unittest.main()
