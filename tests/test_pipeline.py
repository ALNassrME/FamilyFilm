"""Tests for familyfilter.review.pipeline (docs/DESIGN.md §5.4).

Run from the program root:  .venv/Scripts/python.exe -m unittest tests.test_pipeline -v

* helpers without ffmpeg: labels -> seconds, label repair, clamping, cue chunks, subtitle time fixes,
  refine geometry (dense rows, zoom points), thumbnails, the progress plan, titles, the choice of
  the review subtitle, estimate_cost.
* the synthetic movie of tests/make_test_media.py ("h264_srt_ass", copied into a folder whose name
  has spaces, brackets, an apostrophe and Arabic) reviewed with MockEngine answers computed from the
  prompts: findings in the subtitle and the visual pass, a false positive dropped by refine, a
  refused batch recorded as unreviewed (and split into single sheets), failures (3 attempts, stop
  after 3 in a row), NotConfigured / usage limit, cancellation and resume, resumability (a second run
  makes no AI call), fresh / retry_refused, parallel request limits, review_violence=False, external
  (sidecar) subtitles, a movie without subtitles, and the demo mode with the canned answers in
  tests/fixtures/pipeline.
* the real 4K Dolby Vision MP4 excerpt (DESIGN §12, read-only; skipped when missing).

Isolation (DESIGN §10): ffmpeg is resolved with the real environment first, then APPDATA and
LOCALAPPDATA point at a temporary folder for the whole module; every job folder is temporary.
"""
from __future__ import annotations

import collections
import fnmatch
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

from familyfilter import config, i18n, util  # noqa: E402
from familyfilter.ai import engine as engine_mod  # noqa: E402
from familyfilter.ai import prompts  # noqa: E402
from familyfilter.review import pipeline  # noqa: E402
from familyfilter.review import report as report_mod  # noqa: E402
from familyfilter.subs.srt import Cue  # noqa: E402

import make_test_media  # noqa: E402

import tests  # noqa: E402  (real media locations, the test language)
REAL_MP4 = tests.REAL_MP4                                   # tests/media/hdr_dv_excerpt.mp4 or FAMILYFILTER_TEST_MP4
MEDIA_DIR = Path(os.environ.get("FF_TEST_MEDIA_DIR", Path(tempfile.gettempdir()) / "familyfilter_test_media"))
FIXTURES = ROOT / "tests" / "fixtures" / "pipeline"
KIND = "h264_srt_ass"
SPEC = make_test_media.spec(KIND)
SCENES = list(SPEC["scene_starts"]) + [SPEC["duration"]]

TOOLS: dict = {}
HAVE_FF = False
_SAVED_ENV: dict = {}
_HOME: Path | None = None
WORK: Path | None = None


def setUpModule():
    global TOOLS, HAVE_FF, _HOME, WORK
    TOOLS = config.tools()                       # resolved with the real environment (DESIGN §10)
    HAVE_FF = bool(TOOLS.get("ffmpeg") and TOOLS.get("ffprobe"))
    _HOME = Path(tempfile.mkdtemp(prefix="pipeline_home_"))
    WORK = _HOME / "work"
    WORK.mkdir()
    for key in ("APPDATA", "LOCALAPPDATA"):
        _SAVED_ENV[key] = os.environ.get(key)
        os.environ[key] = str(_HOME / key)
    if HAVE_FF:                                  # isolated settings that still find the same ffmpeg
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


def need_ffmpeg():
    if not HAVE_FF:
        raise unittest.SkipTest("ffmpeg/ffprobe not found")


# ============================================================================ mock answers

ROW_RE = re.compile(r"^\s+row \d+: (.*)$")
DIALOGUE_RE = re.compile(r"^\s*(\d+:\d\d:\d\d\.\d\d\d) --> (\d+:\d\d:\d\d\.\d\d\d)\s+(.*)$")


def listed_labels(text: str) -> list[float]:
    """Times of the 'row N: label label ...' lines of a sheet or refine prompt."""
    out = []
    for line in text.splitlines():
        m = ROW_RE.match(line)
        if m:
            out += [prompts.parse_label(x) for x in m.group(1).split()]
    return out


def scene_of(t: float) -> int:
    k = 0
    for i, s in enumerate(SCENES[:-1]):
        if s <= t + 1e-6:
            k = i
    return k


class Responder:
    """MockEngine answers for the synthetic movie, computed from the prompts like a careful model.

    * subtitle scan: every cue with "Damn" or "Hell" -> language;
    * sheet scan: scene 2 -> kissing, scene 5 -> violence, scene 7 -> suggestive (dismissed later),
      plus a bogus finding far after the end of the movie (must be dropped);
    * refine: suggestive -> false positive; kissing / violence -> the scene's first frame to the next
      scene's first frame; dialogue -> its own times.
    ``refuse`` / ``fail`` are tag patterns answered with RefusalError / EngineError; ``cancel`` =
    (tag, progress) cancels the job while answering that tag; ``delay`` slows every answer.
    """

    def __init__(self, *, refuse=(), fail=(), fatal=None, not_configured=False, cancel=None, delay=0.0,
                 misread=False):
        self.refuse, self.fail, self.fatal = list(refuse), list(fail), fatal
        self.not_configured, self.cancel, self.delay, self.misread = not_configured, cancel, delay, misread
        self.calls = collections.Counter()
        self.prompts: dict[str, tuple[str, list]] = {}
        self.lock = threading.Lock()
        self.active = self.max_active = 0

    def __call__(self, tag, system, prompt, images, schema):
        with self.lock:
            self.calls[tag] += 1
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.prompts[tag] = (prompt, [str(p) for p in images])
        try:
            if self.delay:
                time.sleep(self.delay)
            if self.cancel and tag == self.cancel[0]:
                self.cancel[1].cancel()
            if self.not_configured:
                return engine_mod.NotConfigured("المحرك غير مهيأ (اختبار).", "test: not configured")
            if self.fatal and fnmatch.fnmatch(tag, self.fatal):
                return engine_mod.EngineError(engine_mod.AR["cli_limit"], "test: usage limit")
            if any(fnmatch.fnmatch(tag, p) for p in self.refuse):
                return engine_mod.RefusalError(detail="test refusal")
            if any(fnmatch.fnmatch(tag, p) for p in self.fail):
                return engine_mod.EngineError("فشل تجريبي في الطلب.", "test failure")
            if tag.startswith("subtitle_scan"):
                return self.subtitles(prompt)
            if tag.startswith("sheet_scan"):
                return self.sheets(prompt)
            if tag.startswith("refine"):
                return self.refine(prompt)
            return None
        finally:
            with self.lock:
                self.active -= 1

    def total(self, prefix: str = "") -> int:
        return sum(n for t, n in self.calls.items() if t.startswith(prefix))

    @staticmethod
    def subtitles(prompt: str) -> dict:
        f = []
        for line in prompt.splitlines():
            m = DIALOGUE_RE.match(line)
            if m and re.search(r"\b(Damn|Hell)\b", m.group(3)):
                f.append({"start": m.group(1), "end": m.group(2), "category": "language", "severity": "mild",
                          "quote": m.group(3), "note_ar": "لفظ نابٍ خفيف"})
        return {"findings": f}

    def sheets(self, prompt: str) -> dict:
        cells = listed_labels(prompt)
        f = []
        for scene, cat, sev in ((1, "kissing", "moderate"), (4, "violence", "moderate"), (6, "suggestive", "mild")):
            c = [t for t in cells if SCENES[scene] <= t < SCENES[scene + 1]]
            if not c:
                continue
            first = prompts.label(c[0])
            if self.misread and cat == "kissing":
                first = "01" + first[2:]                      # hour digit misread: 01:00:05.250
            f.append({"first_label": first, "last_label": prompts.label(c[-1]), "category": cat, "severity": sev,
                      "what_ar": {"kissing": "قبلة", "violence": "شجار", "suggestive": "عناق"}[cat],
                      "confidence": 0.8, "needs_closer_look": cat == "suggestive"})
        if cells:                                             # far after the end, no label close to it
            f.append({"first_label": "05:43:21.987", "last_label": "05:43:22.987", "category": "nudity",
                      "severity": "severe", "what_ar": "خارج الفلم", "confidence": 0.3, "needs_closer_look": True})
        return {"findings": f, "sheet_notes_ar": "مشاهد اختبارية"}

    @staticmethod
    def refine(prompt: str) -> dict:
        cat = re.search(r"Candidate: (\w+)", prompt).group(1)
        m = re.search(r"around (\S+) to (\S+)", prompt)
        s, e = prompts.parse_label(m.group(1)), prompts.parse_label(m.group(2))
        if cat == "suggestive":
            return {"is_unsuitable": False, "category": cat, "severity": "mild", "start_label": prompts.label(s),
                    "end_label": prompts.label(e), "title_ar": "عناق", "description_ar": "",
                    "false_positive_reason_ar": "عناق بين قريبين وليس قبلة"}
        if cat in ("kissing", "violence"):
            k = scene_of(s)
            a, b = SCENES[k], SCENES[k + 1]
            title = {"kissing": "قبلة", "violence": "شجار"}[cat]
            return {"is_unsuitable": True, "category": cat, "severity": "moderate", "start_label": prompts.label(a),
                    "end_label": prompts.label(b), "title_ar": title, "description_ar": f"{title} في المشهد {k + 1}",
                    "false_positive_reason_ar": ""}
        return {"is_unsuitable": True, "category": cat, "severity": "mild", "start_label": util.hms_ms(s),
                "end_label": util.hms_ms(e), "title_ar": "لفظ نابٍ", "description_ar": "كلمة نابية في الحوار",
                "false_positive_reason_ar": ""}


class RecordingProgress(util.Progress):
    """Progress that remembers every (stage, fraction) it was set to."""

    def __init__(self):
        super().__init__("review")
        self.trace = []

    def set(self, stage=None, fraction=None, message_ar=None):
        super().set(stage, fraction, message_ar)
        self.trace.append((self.stage, self.fraction))


def mock(responder, **cfg) -> engine_mod.MockEngine:
    return engine_mod.MockEngine({"engine": "mock", **cfg}, responses=responder)


# ============================================================================ helpers (no ffmpeg)

class HelperTests(unittest.TestCase):

    def test_label_seconds(self):
        self.assertAlmostEqual(pipeline.label_seconds("01:20:53.682"), 4853.682)
        self.assertAlmostEqual(pipeline.label_seconds("1:20:53.682"), 4853.682)
        self.assertAlmostEqual(pipeline.label_seconds("1:20:53"), 4853.0)            # H:MM:SS
        self.assertAlmostEqual(pipeline.label_seconds("20:53"), 1253.0)              # MM:SS
        self.assertAlmostEqual(pipeline.label_seconds("20:53.5"), 1253.5)
        self.assertAlmostEqual(pipeline.label_seconds("1:20:53,682"), 4853.682)
        self.assertAlmostEqual(pipeline.label_seconds("[00:00:12.304]"), 12.304)
        self.assertAlmostEqual(pipeline.label_seconds("٠١:٢٠:٥٣٫٦٨٢"), 4853.682)
        self.assertAlmostEqual(pipeline.label_seconds("4853.682"), 4853.682)
        self.assertIsNone(pipeline.label_seconds("no time"))
        self.assertIsNone(pipeline.label_seconds(None))
        self.assertIsNone(pipeline.label_seconds(""))

    def test_repair_time(self):
        known = [5.25, 9.25, 13.75, 4853.682]
        self.assertEqual(pipeline.repair_time(prompts.parse_label("01:00:05.250"), known), 5.25)   # hour misread
        self.assertEqual(pipeline.repair_time(prompts.parse_label("02:20:53.682"), known), 4853.682)
        self.assertIsNone(pipeline.repair_time(prompts.parse_label("00:30:00.000"), known))       # nothing close
        self.assertIsNone(pipeline.repair_time(None, known))
        self.assertIsNone(pipeline.repair_time(1.0, [0.0, 2.0]))                                   # ambiguous

    def test_clamp_item(self):
        self.assertIsNone(pipeline.clamp_item({"start": 7200, "end": 7201}, 60.0))
        self.assertEqual(pipeline.clamp_item({"start": 50, "end": 75}, 60.0)["end"], 60.0)
        c = pipeline.clamp_item({"start": -3, "end": 2}, 60.0)
        self.assertEqual((c["start"], c["end"]), (0.0, 2.0))
        c = pipeline.clamp_item({"start": 10, "end": 10}, 60.0)
        self.assertEqual((c["start"], c["end"]), (10.0, 11.0))
        c = pipeline.clamp_item({"start": 12, "end": 8}, 60.0)
        self.assertEqual((c["start"], c["end"]), (8.0, 12.0))
        self.assertIsNone(pipeline.clamp_item({"start": None, "end": None}, 60.0))

    def test_clamp_item_on_the_source_timeline(self):
        """A TS / M2TS file runs over [start_time, start_time + duration]: a visual finding in
        its last part is kept (it was dropped when clamped to [0, duration])."""
        c = pipeline.clamp_item({"start": 150.0, "end": 170.0}, 60.0, 101.379)
        self.assertEqual((c["start"], c["end"]), (150.0, 161.379))
        c = pipeline.clamp_item({"start": 99.0, "end": 103.0}, 60.0, 101.379)
        self.assertEqual((c["start"], c["end"]), (101.379, 103.0))
        self.assertIsNone(pipeline.clamp_item({"start": 5.33, "end": 7.29}, 60.0, 101.379))     # before the movie
        self.assertIsNone(pipeline.clamp_item({"start": 161.36, "end": 165.0}, 60.0, 101.379))  # after its end
        self.assertEqual(pipeline.clamp_item({"start": 50, "end": 75}, 60.0)["end"], 60.0)      # default start 0

    def test_refine_window_keeps_the_keyframes_it_was_extended_to(self):
        """With the keyframes of the real reference movie, the window is extended to the keyframe before / after the
        moment, and that keyframe must be in the dense rows - neither the 1 ms rounding of the window nor
        the 1 ms rounding of the item (157.032 for the keyframe 157.031875) may lose it."""
        kf_times = [147.438958, 157.031875, 168.751917, 178.845333, 181.93175, 184.851333, 195.5]

        class R:
            pass
        r = R()
        r.kf_times, r.duration, r.t0 = kf_times, 7200.0, 0.0
        kf_index = [{"t": t, "file": f"s0/kf_{i:05d}.jpg"} for i, t in enumerate(kf_times, 1)]
        win = pipeline._Review._refine_window
        for s, e, before, after in ((178.845, 181.932, 168.751917, None),     # rounded up past 168.751917
                                    (157.032, 168.752, 147.438958, 178.845333),  # s, e rounded from keyframes
                                    (168.752, 178.845, 157.031875, 181.93175)):
            a, b = win(r, s, e)
            shown = [t for row in pipeline.refine_rows(kf_index, a, b) for t in row["times"]]
            self.assertIn(before, shown, (s, e, a, b))
            if after is not None:
                self.assertIn(after, shown, (s, e, a, b))
            self.assertLessEqual(a, before)
        # windows whose content does not change keep their bounds (and so their request keys)
        self.assertEqual(win(r, 186.0, 190.0), (182.0, 195.5))
        self.assertEqual(win(r, 196.123, 197.456), (192.123, 201.456))

    def test_speech_span_of_multi_cue_quotes(self):
        """The quote 'Girl? / Boy?' (two short cues, the joined form the subtitle prompt asks for) is
        found; the cue ranges kept on the candidate (speech) are used first."""
        class R:
            pass
        r = R()
        r.cues = [Cue(4340.0, 4342.0, "Sit down."), Cue(4347.462, 4348.624, "<i>Girl?</i>"),
                  Cue(4349.672, 4350.787, "<i>Boy?</i>"), Cue(4351.5, 4353.0, "Where are you from?")]
        span = pipeline._Review._speech_span
        cand = {"source": "subtitle", "start": 4347.462, "end": 4350.787}
        for quotes in (["Girl? / Boy?"], ["<i>Girl?</i> / <i>Boy?</i>"], ["Girl?", "Boy?"], ["Girl?\nBoy?"]):
            self.assertEqual(span(r, dict(cand, quotes=quotes)), (4347.462, 4350.787), quotes)
        self.assertEqual(span(r, dict(cand, quotes=["unrelated text"], speech=[[4347.462, 4348.624],
                                                                              [4349.672, 4350.787]])),
                         (4347.462, 4350.787))
        self.assertIsNone(span(r, dict(cand, source="visual", quotes=["Girl? / Boy?"])))

    def test_prompt_candidate_lists_merged_categories(self):
        """The categories of the merged parts reach the prompt only when there are several
        (single-category candidates keep their request keys)."""
        rv = pipeline._Review.__new__(pipeline._Review)
        base = {"category": "kissing", "severity": "severe", "start": 100.0, "end": 115.0, "source": "visual",
                "description_ar": "", "title_ar": "", "quotes": [], "speech": [[1, 2]], "cid": "C001"}
        self.assertNotIn("categories", rv._prompt_candidate(dict(base, categories=["kissing"])))
        self.assertNotIn("categories", rv._prompt_candidate(base))
        self.assertNotIn("speech", rv._prompt_candidate(base))
        self.assertEqual(rv._prompt_candidate(dict(base, categories=["immodesty", "kissing"]))["categories"],
                         ["immodesty", "kissing"])

    def test_fatal_errors(self):
        for key in ("cli_limit", "rate_limit", "spend_limit", "cli_credits"):
            self.assertTrue(pipeline._is_fatal(engine_mod.AR[key]), key)
        self.assertFalse(pipeline._is_fatal(engine_mod.AR["connection"]))   # failed parts, asked again later

    def test_fix_subtitle_times(self):
        cues = [Cue(11.665, 12.622, "Can I just get you to--"), Cue(12.623, 13.536, "- F me!"),
                Cue(14.189, 15.234, "Sample, please."), Cue(16.409, 18.063, "Yeah.")]
        # back-to-back cues: a start right after the previous cue stays (regression)
        it = pipeline.fix_subtitle_times({"start": 12.623, "end": 13.536}, cues)
        self.assertEqual((it["start"], it["end"]), (12.623, 13.536))
        # end copied from the start of the last cue -> that cue's end
        it = pipeline.fix_subtitle_times({"start": 12.623, "end": 14.189}, cues)
        self.assertEqual((it["start"], it["end"]), (12.623, 15.234))
        # start and end in the middle of cues -> whole cues
        it = pipeline.fix_subtitle_times({"start": 13.0, "end": 17.0}, cues)
        self.assertEqual((it["start"], it["end"]), (12.623, 18.063))

    def test_chunk_cues(self):
        cues = [Cue(i * 2.0, i * 2.0 + 1.5, f"line {i}") for i in range(1000)]
        chunks = pipeline.chunk_cues(cues, 350, 5)
        self.assertEqual(len(chunks), 3)
        self.assertEqual([c["b"] - c["a"] for c in chunks], [334, 334, 332])
        owned = [i for c in chunks for i in range(c["a"], c["b"])]
        self.assertEqual(owned, list(range(1000)))                       # every cue owned exactly once
        self.assertEqual(len(chunks[1]["cues"]), 334 + 5)                # + 5 cues of context
        self.assertEqual(chunks[1]["cues"][0], cues[chunks[1]["a"] - 5])
        self.assertEqual(len(pipeline.chunk_cues(cues[:120], 350)), 1)
        self.assertEqual(pipeline.chunk_cues([], 350), [])
        self.assertEqual(len(pipeline.chunk_cues(cues[:351], 350)), 2)

    def test_refine_rows(self):
        kf = [{"t": round(i * 0.5, 3), "file": f"s0/kf_{i + 1:05d}.jpg"} for i in range(401)]   # 0..200 s
        rows = pipeline.refine_rows(kf, 10.0, 140.0)
        times = [t for r in rows for t in r["times"]]
        self.assertEqual(times, [e["t"] for e in kf if 10.0 <= e["t"] <= 140.0])           # all, once, in order
        for r in rows:
            self.assertLessEqual(len(r["times"]), pipeline.REFINE_ROW_FRAMES)
            self.assertLessEqual(r["times"][-1] - r["times"][0], pipeline.REFINE_WINDOW)
            self.assertEqual((r["a"], r["b"]), (r["times"][0], r["times"][-1]))
        self.assertEqual(len(rows), 6)                                   # 3 parts of ~87 frames, 2 images each
        self.assertTrue(all(40 <= len(r["times"]) <= 45 for r in rows), [len(r["times"]) for r in rows])
        short = pipeline.refine_rows(kf, 20.1, 20.4)                                          # no keyframe inside
        self.assertEqual(short, [{"a": 20.1, "b": 20.4, "times": [20.0, 20.5]}])
        sparse = [{"t": 0.0, "file": "a"}, {"t": 10.0, "file": "b"}, {"t": 70.0, "file": "c"}]
        rows = pipeline.refine_rows(sparse, 5.0, 75.0)                                        # 2 windows of 35 s
        self.assertEqual([r["times"] for r in rows], [[10.0], [70.0]])
        self.assertEqual(pipeline.refine_rows([], 0, 10), [])

    def test_zoom_points(self):
        self.assertEqual(pipeline.zoom_points(10.0, 10.0), [10.0])
        self.assertEqual(len(pipeline.zoom_points(10.0, 10.5)), 1)
        self.assertEqual(len(pipeline.zoom_points(10.0, 11.5)), 2)
        pts = pipeline.zoom_points(0.0, 30.0)
        self.assertEqual(len(pts), pipeline.ZOOM_MAX)
        self.assertTrue(all(0.0 < t < 30.0 for t in pts))
        self.assertEqual(pts, sorted(pts))

    def test_pick_thumbs(self):
        times = [0.0, 2.0, 4.0, 6.0, 8.0, 10.0]
        files = [f"s0/kf_{i:05d}.jpg" for i in range(1, 7)]
        self.assertEqual(pipeline.pick_thumbs({"start": 1.0, "end": 9.0}, times, files),     # near 3.7 s and 6.3 s
                         ["kf/s0/kf_00003.jpg", "kf/s0/kf_00004.jpg"])
        self.assertEqual(pipeline.pick_thumbs({"start": 0.0, "end": 15.0}, times, files),    # near 5 s and 10 s
                         ["kf/s0/kf_00003.jpg", "kf/s0/kf_00006.jpg"])
        self.assertEqual(pipeline.pick_thumbs({"start": 4.0, "end": 4.5}, times, files), ["kf/s0/kf_00003.jpg"])
        self.assertEqual(pipeline.pick_thumbs({"start": 6.6, "end": 7.0}, times, files),     # none inside: nearest
                         ["kf/s0/kf_00004.jpg"])
        self.assertEqual(pipeline.pick_thumbs({"start": 1, "end": 2}, [], []), [])

    def test_plan_is_monotonic(self):
        prog = RecordingProgress()
        plan = pipeline._Plan(prog)
        for k, _l in pipeline.STAGES:
            plan.set(k, 10.0)
        seen = []
        for k, _l in pipeline.STAGES:
            lo, hi = plan.begin(k)
            self.assertLessEqual(lo, hi)
            if k == "sheets":                       # later estimates change: never move back
                plan.set("sheet_scan", 500.0)
                plan.set("refine", 0.5)
            plan.at(0.5)
            plan.end()
            seen.append(prog.fraction)
        self.assertEqual(seen, sorted(seen))
        self.assertAlmostEqual(prog.fraction, 1.0)

    def test_movie_title(self):
        self.assertEqual(pipeline.movie_title({"title": "Some.Movie.2026.2160p.iT.WEB-DL.DV.HDR10+.MULTi[GROUP]"}),
                         "Some Movie (2026)")
        self.assertEqual(pipeline.movie_title({}, "The.Movie.UNRATED.2011.720p.WEBRip.x265-GROUP.mp4"), "The Movie (2011)")
        self.assertEqual(pipeline.movie_title({"title": "Sample Film (2000)"}), "Sample Film (2000)")
        self.assertEqual(pipeline.movie_title({}, "1917.2019.2160p.UHD.BluRay.x265.mkv"), "1917 (2019)")
        self.assertEqual(pipeline.movie_title({}, "Blade.Runner.2049.2017.2160p.mkv"), "Blade Runner 2049 (2017)")
        self.assertEqual(pipeline.movie_title({}, "2001.A.Space.Odyssey.1968.1080p.mkv"), "2001 A Space Odyssey (1968)")
        self.assertEqual(pipeline.movie_title({"title": "The Web of Lies"}), "The Web of Lies")
        self.assertEqual(pipeline.movie_title({"title": "Family Film synthetic H.264"}), "Family Film synthetic H")
        self.assertEqual(pipeline.movie_title({"title": ""}, "فلم عائلي.mkv"), "فلم عائلي")
        self.assertEqual(pipeline.movie_title({}, None), "")

    def test_choose_review_source(self):
        tmp = Path(tempfile.mkdtemp(dir=WORK))
        eng = tmp / "s00.srt"
        sdh = tmp / "s01.srt"
        body = "".join(f"{i}\n00:00:{i:02d},000 --> 00:00:{i:02d},900\nLine {i}\n\n" for i in range(1, 30))
        eng.write_text(body, encoding="utf-8")
        sdh.write_text(body, encoding="utf-8")
        probe = {"subtitles": [
            {"index": 2, "codec": "subrip", "text": True, "language": "eng", "title": "", "forced": False,
             "hearing_impaired": False, "cues": 29},
            {"index": 3, "codec": "subrip", "text": True, "language": "eng", "title": "SDH", "forced": False,
             "hearing_impaired": True, "cues": 29},
            {"index": 4, "codec": "hdmv_pgs_subtitle", "text": False, "language": "ara", "cues": None}]}
        src, warnings, ranked = pipeline.choose_review_source(probe, {2: {"srt": eng}, 3: {"srt": sdh}, 4: {"sup": tmp / "x.sup"}}, [])
        self.assertEqual(src["id"], "s3")                                # English SDH first
        self.assertEqual(warnings, [])
        self.assertEqual([s["id"] for s in ranked], ["s3", "s2"])
        src, warnings, _r = pipeline.choose_review_source(probe, {4: {"sup": tmp / "x.sup"}}, [])
        self.assertIsNone(src)
        self.assertEqual(warnings, [pipeline.AR["pgs_only"]])           # image subtitles only
        src, warnings, _r = pipeline.choose_review_source({"subtitles": []}, {}, [{"name": "bad.srt", "error": "x"}])
        self.assertIsNone(src)
        self.assertEqual(warnings[0], pipeline.AR["no_subs"])
        self.assertIn("bad.srt", warnings[1])

    def test_workers(self):
        class Fake:
            name = "claude_cli"
        rv = pipeline._Review.__new__(pipeline._Review)
        rv.engine, rv.cfg = Fake(), {"parallel_requests": 5}
        self.assertEqual(rv._workers(), 2)                               # CLI engine: at most 2
        Fake.name = "anthropic"
        self.assertEqual(rv._workers(), 5)
        self.assertEqual(engine_mod.ClaudeCliEngine({"parallel_requests": 5}).max_parallel, 2)
        self.assertEqual(engine_mod.AnthropicEngine({"parallel_requests": 4}).max_parallel, 4)

    def test_error_message_ar(self):
        self.assertEqual(pipeline.error_message_ar(util.Cancelled()), pipeline.AR["cancelled"])
        self.assertEqual(pipeline.error_message_ar(engine_mod.NotConfigured("لا مفتاح")), "لا مفتاح")
        self.assertEqual(pipeline.error_message_ar(FileNotFoundError("x")), pipeline.AR["movie_missing"])
        self.assertEqual(pipeline.error_message_ar(util.FFError("x")), pipeline.AR["ffmpeg"])
        self.assertEqual(pipeline.error_message_ar(RuntimeError("x")), pipeline.AR["unexpected"])

    def test_stage_labels(self):
        self.assertEqual([k for k, _l in pipeline.STAGES],
                         ["probe", "subs", "keyframes", "sheets", "subtitle_scan", "sheet_scan", "candidates",
                          "refine", "report"])
        for _k, label in pipeline.STAGES:
            self.assertRegex(label, r"[\u0600-\u06FF]")


# ============================================================================ one review object (no ffmpeg)

def write_srt_file(path: Path, cues) -> None:
    def ts(t):
        ms = int(round(t * 1000))
        return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"
    path.write_text("".join(f"{n}\n{ts(a)} --> {ts(b)}\n{text}\n\n" for n, (a, b, text) in enumerate(cues, 1)),
                    encoding="utf-8")


class ReviewObjectTests(unittest.TestCase):
    """Stages and helpers of one _Review on hand-made inputs (a dummy movie file, a given probe)."""

    def review(self, probe=None, engine=None, name="Film.mkv") -> pipeline._Review:
        folder = Path(tempfile.mkdtemp(dir=WORK))
        movie = folder / name
        movie.write_bytes(b"\0" * 64)
        job = folder / "job"
        rv = pipeline._Review(movie, util.NullProgress(), {**config.DEFAULTS, "engine": "mock"},
                              engine or mock(Responder()), job, fresh=False, retry_refused=False)
        rv.rdir.mkdir(parents=True, exist_ok=True)
        rv._use_probe(probe or {"duration": 60.0, "start_time": 0.0, "video": {"codec": "h264"}, "subtitles": []})
        return rv

    # ---------------------------------------------------------------- sidecar timeline
    SIDE_CUES = [(1.0, 2.5, "Hello there."), (5.33, 7.29, "Damn, that was close!")]

    def sidecar_review(self) -> pipeline._Review:
        rv = self.review({"duration": 60.0, "start_time": 100.0, "video": {"codec": "h264"}, "subtitles": []})
        write_srt_file(rv.movie.with_suffix(".srt"), self.SIDE_CUES)
        return rv

    def assert_source_timeline(self, rv):
        rv.stage_subs()
        self.assertEqual(rv.source["kind"], "external")
        self.assertEqual([(round(c.start, 3), round(c.end, 3)) for c in rv.cues],
                         [(101.0, 102.5), (105.33, 107.29)])           # spoken at start_time + cue time
        self.assertEqual(rv.cues[1].text, "Damn, that was close!")

    def test_sidecar_cues_join_the_source_timeline(self):
        """A sidecar SRT is timed from 0 (as a player shows it) while keyframes, embedded tracks and cuts
        use source timestamps (start_time 100 here): its cues are moved by start_time exactly once, by
        sidecar.prepare_sidecars (its normalised copy records the offset it applied)."""
        self.assert_source_timeline(self.sidecar_review())               # the installed sidecar module

        def prepare_shifted(movie_path, out_dir, offset=0.0):             # shifted copies carry "offset"
            src = Path(movie_path).with_suffix(".srt")
            out = Path(out_dir)
            out.mkdir(parents=True, exist_ok=True)
            write_srt_file(out / "ext_00.srt", [(a + offset, b + offset, t) for a, b, t in self.SIDE_CUES])
            rec = {"path": str(src), "name": src.name, "format": "srt", "language": "eng", "kind": "external",
                   "id": "x00", "index": None, "srt": str(out / "ext_00.srt"), "ass": None, "title": "English",
                   "forced": False, "hearing_impaired": False, "cues": 2, "offset": offset}
            util.write_json(out / "sidecars.json", [rec])
            return [rec]

        with patch.object(pipeline.sidecar, "prepare_sidecars", prepare_shifted):
            rv = self.sidecar_review()
            self.assert_source_timeline(rv)
            self.assertEqual(rv.cue_shift, 0.0)                           # not moved a second time
            rv2 = pipeline._Review(rv.movie, util.NullProgress(), rv.cfg, rv.engine, rv.job, fresh=False,
                                   retry_refused=False)
            rv2._use_probe(rv.probe)
            self.assert_source_timeline(rv2)                              # the cached subs stage: same cues

    def test_embedded_tracks_are_not_moved(self):
        rv = self.review({"duration": 60.0, "start_time": 100.0, "video": {"codec": "h264"}, "subtitles": []})
        path = rv.job / "subs" / "s02.srt"
        path.parent.mkdir(parents=True, exist_ok=True)
        write_srt_file(path, [(101.0, 102.5, "Hello.")])                   # extracted with -copyts
        rv.source = {"id": "s2", "kind": "embedded", "path": str(path)}
        rv._load_review_cues()
        self.assertEqual((rv.cues[0].start, rv.cue_shift), (101.0, 0.0))

    # ---------------------------------------------------------------- first-pass starts
    def geometry_review(self) -> pipeline._Review:
        rv = self.review({"duration": 200.0, "start_time": 0.0, "video": {"codec": "h264"}, "subtitles": []})
        kf = [(100.0, True), (110.43, False), (120.86, False), (125.0, True), (126.0, False), (127.0, False)]
        rv.kf_index = [{"t": t, "file": f"s0/kf_{i:05d}.jpg", "shot_start": s} for i, (t, s) in enumerate(kf, 1)]
        rv.kf_times = [t for t, _s in kf]
        rv._kf_shot = [s for _t, s in kf]
        rv.cell_times = [100.0, 110.43, 120.86, 125.0]
        return rv

    def test_unverified_mid_take_moment_starts_at_the_previous_thumbnail(self):
        """Without a usable close look, a visual moment whose first thumbnail is in the middle
        of a take may have begun anywhere after the previous thumbnail: it starts there (safe side)."""
        rv = self.geometry_review()
        cand = {"cid": "C001", "category": "kissing", "group": "inappropriate", "severity": "moderate",
                "start": 120.86, "end": 125.0, "source": "visual"}
        for status in ("refused", "failed"):
            it = rv._refine_item(cand, {"window": [116.0, 129.0]}, {"status": status})
            self.assertEqual((it["start"], it["end"], it["verified"]), (110.43, 125.0, False), status)
        self.assertEqual(rv._first_pass_start(dict(cand, start=125.0))["start"], 125.0)      # a shot start
        self.assertEqual(rv._first_pass_start(dict(cand, source="subtitle"))["start"], 120.86)  # exact cue times
        self.assertEqual(rv._first_pass_start(dict(cand, source="both", speech=[[120.86, 122.0]]))["start"],
                         120.86)
        # a finding between thumbnails (unsnapped label) also starts at the previous thumbnail
        self.assertEqual(rv._first_pass_start(dict(cand, start=115.0))["start"], 110.43)
        # a confirmed answer is not widened
        rec = {"status": "ok", "known_times": [110.43, 120.86, 125.0],
               "result": {"is_unsuitable": True, "category": "kissing", "severity": "moderate",
                          "start_label": prompts.label(120.86), "end_label": prompts.label(125.0),
                          "title_ar": "قبلة", "description_ar": "", "false_positive_reason_ar": ""}}
        it = rv._refine_item(cand, {"window": [110.43, 129.0]}, rec)
        self.assertEqual((it["start"], it["end"], it["verified"]), (120.86, 125.0, True))

    def test_close_look_samples_the_gap_before_a_visual_moment(self):
        """Zoom frames are added between the previous keyframe and the first thumbnail that
        showed the moment (10.43 s apart here), so the close look can find where it really began."""
        rv = self.geometry_review()
        plan = rv._refine_plan({"category": "kissing", "severity": "moderate", "start": 120.86, "end": 125.0,
                                "source": "visual", "quotes": []})
        a, b = plan["window"]
        self.assertLessEqual(a, 110.43)
        before = [t for t in plan["zoom"] if t < 120.86]
        self.assertEqual(len(before), 2)
        self.assertTrue(all(110.43 < t < 120.86 for t in before), before)
        self.assertLessEqual(len(plan["zoom"]), pipeline.ZOOM_MAX)
        self.assertEqual(plan["zoom"], sorted(plan["zoom"]))
        sub = rv._refine_plan({"category": "language", "severity": "mild", "start": 120.86, "end": 125.0,
                               "source": "subtitle", "quotes": []})
        self.assertFalse([t for t in sub["zoom"] if t < 120.86])         # dialogue: exact cue times already
        near = rv._refine_plan({"category": "kissing", "severity": "mild", "start": 126.0, "end": 127.0,
                                "source": "visual", "quotes": []})
        self.assertFalse([t for t in near["zoom"] if t < 126.0])          # previous keyframe 1 s before

    # ---------------------------------------------------------------- failure policy
    def test_stored_network_refusal_is_asked_again(self):
        """Answers stored by older versions as 'refused' although the CLI only reported a
        network failure ('API Error: Connection refused ...') are asked again by a normal resume."""
        resp = Responder()
        rv = self.review(engine=mock(resp))
        store = rv.rdir / "sheet_scan" / "001.json"
        system, prompt = "SYSTEM", "PROMPT"
        key = rv._request_key("SHEET_SCAN", system, prompt)
        for detail, asked in (("success/api_error: API Error: Opus 5.5's safeguards flagged this message", 0),
                              ("success/api_error: API Error: Connection refused — a firewall or proxy may "
                               "be blocking it (ECONNREFUSED)", 1)):
            util.write_json(store, {"version": pipeline.PIPELINE_VERSION, "key": key, "tag": "sheet_scan_001",
                                    "status": "refused", "detail": detail, "message_ar": engine_mod.AR["refusal"]})
            before = resp.total()
            rec = rv._ask(tag="sheet_scan_001", key=key, store=store, schema=pipeline.schemas.SHEET_SCAN,
                          request=(system, prompt, []))
            self.assertEqual(resp.total() - before, asked, detail)
            self.assertEqual(rec["status"], "refused" if not asked else "ok")

    def test_spend_limit_stops_the_review_at_once(self):
        """A used-up spend limit / usage credits is not tried 3 times per request."""
        for key in ("spend_limit", "cli_credits"):
            resp = Responder()
            eng = mock(lambda **kw: (resp(**kw), engine_mod.EngineError(engine_mod.AR[key], "test"))[1])
            rv = self.review(engine=eng)
            with self.assertRaises(engine_mod.EngineError) as cm:
                rv._ask(tag="sheet_scan_001", key="k", store=rv.rdir / "x.json", schema=pipeline.schemas.SHEET_SCAN,
                        request=("s", "p", []))
            self.assertEqual(cm.exception.message_ar, engine_mod.AR[key])
            self.assertEqual(resp.total(), 1)


# ============================================================================ estimate_cost

class EstimateCostTests(unittest.TestCase):

    @staticmethod
    def probe(duration=7200.0, cues=1500, text=True):
        return {"duration": duration, "size": 60e9, "video": {"codec": "hevc", "width": 3840, "height": 2160},
                "subtitles": [{"index": 3, "codec": "subrip" if text else "hdmv_pgs_subtitle", "text": text,
                               "cues": cues if text else None}]}

    def test_api_estimate(self):
        est = pipeline.estimate_cost(self.probe(), 2800, 40, 1500, {"engine": "anthropic"})
        self.assertTrue(est["billed"])
        self.assertEqual(est["model"], "claude-opus-5-5")
        self.assertEqual(est["requests"]["subtitle_scan"], 5)            # ceil(1500 / 350)
        self.assertEqual(est["requests"]["sheet_scan"], 14)              # ceil(40 / 3)
        self.assertEqual(est["requests"]["total"], sum(v for k, v in est["requests"].items() if k != "total"))
        self.assertGreater(est["input_tokens"], 40 * 1400)               # at least the sheet images
        self.assertGreater(est["output_tokens"], 0)
        self.assertTrue(0.5 < est["usd_estimate"] < 40.0, est)
        self.assertLess(est["usd_low"], est["usd_estimate"])
        self.assertGreater(est["usd_high"], est["usd_estimate"])
        self.assertEqual(est["usd_equivalent"], est["usd_estimate"])
        self.assertIn("$", est["summary_ar"])
        self.assertIn("keyframes", est["assumptions"])
        # the estimate follows the price of the model
        cheaper = pipeline.estimate_cost(self.probe(), 2800, 40, 1500, {"engine": "anthropic",
                                                                         "model_api": "claude-sonnet-5-5"})
        self.assertAlmostEqual(cheaper["usd_estimate"], est["usd_estimate"] / 2, delta=0.02)

    def test_visual_tokens_follow_the_vision_docs(self):
        hi, std = "claude-opus-5-5", "claude-sonnet-4-6"                 # the docs' resolution table
        for (w, h), tokens in {(200, 200): 64, (1000, 1000): 1296, (1092, 1092): 1521, (1920, 1080): 2691,
                               (2000, 1500): 3888, (3840, 2160): 4784}.items():
            self.assertEqual(pipeline._visual_tokens(w, h, hi), tokens, (w, h))
        self.assertEqual(pipeline._visual_tokens(1000, 1000, std), 1296)
        self.assertTrue(1500 < pipeline._visual_tokens(1920, 1080, std) <= 1568)
        self.assertTrue(1500 < pipeline._visual_tokens(3840, 2160, std) <= 1568)
        self.assertEqual(pipeline._visual_tokens(1560, 689, hi), 1400)        # one 9x7 contact sheet
        self.assertTrue(pipeline._high_res_model("opus"))                      # alias of claude-opus-5-5
        self.assertTrue(pipeline._high_res_model("claude-opus-4-7"))
        self.assertTrue(pipeline._high_res_model("claude-fable-5-2"))
        self.assertFalse(pipeline._high_res_model("claude-haiku-4-5-20251001"))
        self.assertFalse(pipeline._high_res_model("claude-sonnet-4-6"))

    def test_unknown_counts_and_scaling(self):
        one = pipeline.estimate_cost(self.probe(3600, 800), None, None, None, {"engine": "anthropic"})
        two = pipeline.estimate_cost(self.probe(7200, 1600), None, None, None, {"engine": "anthropic"})
        self.assertGreater(one["assumptions"]["keyframes"], 0)
        self.assertGreater(one["assumptions"]["sheets"], 0)
        self.assertEqual(one["assumptions"]["cues"], 800)                # taken from the probe
        ratio = two["usd_estimate"] / one["usd_estimate"]
        self.assertTrue(1.6 < ratio < 2.4, ratio)

    def test_cli_and_no_subtitles(self):
        est = pipeline.estimate_cost(self.probe(text=False), None, None, None, {"engine": "claude_cli"})
        self.assertFalse(est["billed"])
        self.assertEqual(est["usd_estimate"], 0.0)
        self.assertGreater(est["usd_equivalent"], 0.0)
        self.assertEqual(est["requests"]["subtitle_scan"], 0)
        self.assertIn("اشتراك", est["summary_ar"])
        empty = pipeline.estimate_cost({}, None, None, None, None)      # nothing known: still a dict
        self.assertGreaterEqual(empty["requests"]["total"], 1)


# ============================================================================ synthetic movie

class SyntheticReviewTests(unittest.TestCase):
    """Full reviews of the synthetic movie (60 s H.264, SRT + ASS [SDH] tracks, 11 scenes).

    Sheets of 3x2 cells and 2 sheets per request give 3 sheets: request 1 = sheets 1-2
    (0.0 - 41.5 s), request 2 = sheet 3 (41.5 s - end)."""

    CFG = {"engine": "mock", "review_sheet_cols": 3, "review_sheet_rows": 2, "review_sheets_per_request": 2}

    @classmethod
    def setUpClass(cls):
        need_ffmpeg()
        src = make_test_media.make(KIND, MEDIA_DIR)
        folder = WORK / "فلم [test] it's"
        folder.mkdir(parents=True, exist_ok=True)
        cls.movie = folder / "Test Movie (2001) [x].mkv"
        shutil.copyfile(src, cls.movie)
        cls.template = WORK / "template_job"
        cls.base_report = pipeline.run_review(cls.movie, util.NullProgress(), cls.CFG,
                                              engine=mock(Responder(refuse=["sheet_scan_002"])),
                                              job_dir=cls.template)
        cls.n = 0

    def job(self, media: bool = True) -> Path:
        """A fresh job folder; with ``media`` the probe, subtitles, keyframes and sheets of the
        template job are copied in (those stages are then cached)."""
        type(self).n += 1
        d = WORK / f"job_{self.n:02d}"
        shutil.rmtree(d, ignore_errors=True)
        d.mkdir(parents=True)
        if media:
            shutil.copyfile(self.template / "probe.json", d / "probe.json")
            for sub in ("subs", "kf", "sheets"):
                shutil.copytree(self.template / sub, d / sub)
        return d

    def run_review(self, responder, job, progress=None, **kw):
        cfg = dict(self.CFG, **kw.pop("cfg", {}))
        eng = mock(responder, **cfg)
        rep = pipeline.run_review(self.movie, progress or util.NullProgress(), cfg, engine=eng, job_dir=job, **kw)
        return rep, eng

    # ---------------------------------------------------------------- the full run
    def test_full_run_report(self):
        job = self.job(media=False)
        resp = Responder(refuse=["sheet_scan_002"])
        prog = RecordingProgress()
        rep, eng = self.run_review(resp, job, prog)

        # calls: one subtitle chunk, two sheet requests (the refused one is final), one close look per candidate
        self.assertEqual(resp.calls["subtitle_scan_001"], 1)
        self.assertEqual(resp.calls["sheet_scan_001"], 1)
        self.assertEqual(resp.calls["sheet_scan_002"], 1)
        self.assertEqual(resp.total("refine_"), 7)
        self.assertEqual(len(eng.calls), resp.total())

        # report.json / report.html
        self.assertTrue((job / "report.json").is_file())
        self.assertTrue((job / "report.html").is_file())
        saved = report_mod.load_report(job)
        self.assertEqual(saved["items"], rep["items"])
        items = rep["items"]
        self.assertEqual([i["id"] for i in items], [f"I{k:02d}" for k in range(1, 8)])
        self.assertEqual([i["category"] for i in items],
                         ["kissing", "language", "language", "violence", "suggestive", "language", "language"])

        kiss = items[0]                                                  # visual -> refined to the scene
        self.assertEqual((kiss["start"], kiss["end"]), (5.25, 9.75))
        self.assertEqual(kiss["source"], "visual")
        self.assertTrue(kiss["verified"])
        self.assertFalse(kiss["false_positive"])
        self.assertEqual(kiss["title_ar"], "قبلة")
        self.assertEqual(kiss["cids"], ["C001"])

        lang = [i for i in items if i["category"] == "language"]         # dialogue -> whole cues
        self.assertEqual([(i["start"], i["end"]) for i in lang],
                         [(5.33, 7.29), (11.71, 12.84), (34.72, 36.05), (42.21, 43.32)])
        self.assertTrue(all(i["source"] == "subtitle" and i["verified"] for i in lang))
        self.assertIn("Damn, that was close!", lang[0]["quotes"][0])

        viol = items[3]
        self.assertEqual((viol["group"], viol["start"], viol["end"]), ("violence", 20.75, 27.25))

        fp = items[4]                                                    # false positive dropped by refine
        self.assertTrue(fp["false_positive"])
        self.assertEqual(fp["false_positive_reason_ar"], "عناق بين قريبين وليس قبلة")
        selected = report_mod.select_items(rep, groups=report_mod.OPTION_INAPPROPRIATE)
        self.assertNotIn(fp["id"], [i["id"] for i in selected])
        self.assertEqual(len(selected), 5)
        self.assertEqual(report_mod.group_stats(rep)["inappropriate"]["count"], 1)

        # nothing outside the movie survives (the bogus 5:43:21 finding)
        self.assertTrue(all(i["end"] <= rep["movie"]["duration"] for i in items))
        self.assertNotIn("nudity", [i["category"] for i in items])

        # thumbnails: keyframe files of the job
        for it in items:
            self.assertTrue(it["thumbs"])
            for t in it["thumbs"]:
                self.assertRegex(t, r"^kf/s\d+/kf_\d{5}\.jpg$")
                self.assertTrue((job / t).is_file(), t)

        # the refused batch is recorded as unreviewed, never silently skipped
        sheets = json.loads((job / "sheets" / "index.json").read_text(encoding="utf-8"))
        self.assertEqual(len(sheets), 3)
        self.assertEqual(len(rep["unreviewed"]), 1)
        u = rep["unreviewed"][0]
        self.assertEqual((u["kind"], u["cause"], u["tag"]), ("visual", "refused", "sheet_scan_002"))
        self.assertEqual(u["start"], sheets[2]["first_t"])
        self.assertAlmostEqual(u["end"], rep["movie"]["duration"], places=2)
        self.assertTrue(u["reason_ar"])
        self.assertIn("لم تتم مراجعة", rep["summary_ar"])

        # the review subtitle (English SDH) is recorded in the summary
        self.assertEqual(rep["review_subtitle"]["id"], "s3")
        self.assertTrue(rep["review_subtitle"]["hearing_impaired"])
        self.assertIn(rep["review_subtitle"]["label_ar"], rep["summary_ar"])
        self.assertEqual(rep["warnings_ar"], [])

        # costs, engine, stats
        self.assertEqual(rep["engine"], "mock")
        self.assertEqual(rep["costs"]["requests"], resp.total() - 1)      # the refusal is not a success
        self.assertEqual(rep["review_stats"]["sheets"], 3)
        self.assertEqual(rep["review_stats"]["candidates"], 7)
        self.assertEqual(rep["review_stats"]["false_positives"], 1)

        # report.html
        html = (job / "report.html").read_text(encoding="utf-8")
        self.assertIn('dir="rtl"', html)
        self.assertIn("أجزاء لم تتم مراجعتها", html)
        self.assertIn("مواضع فُحصت واستُبعدت", html)
        self.assertIn("عناق بين قريبين وليس قبلة", html)
        self.assertIn(items[0]["thumbs"][0], html)

        # stage files
        for rel in ("probe.json", "review/subs.json", "kf/index.json", "sheets/index.json",
                    "review/subtitle_scan.json", "review/sheet_scan.json", "review/candidates.json",
                    "review/refined.json", "review/refine/C001/row_01.jpg", "review/refine/C001/zoom.jpg",
                    "review/refine/C001/result.json", "review/costs.json"):
            self.assertTrue((job / rel).is_file(), rel)

        # progress: the stage checklist, the stage order, a bar that never moves back and ends full
        self.assertEqual([s[0] for s in prog.stages], [k for k, _l in pipeline.STAGES])
        order = []
        for st, _f in prog.trace:
            if st and (not order or order[-1] != st):
                order.append(st)
        self.assertEqual(order, [k for k, _l in pipeline.STAGES])
        fr = [f for _s, f in prog.trace]
        self.assertTrue(all(b >= a - 1e-9 for a, b in zip(fr, fr[1:])), fr)
        self.assertEqual(prog.fraction, 1.0)

        # resumability: a second run makes no AI call and returns the same report
        resp2 = Responder(refuse=["sheet_scan_002"])
        rep2, eng2 = self.run_review(resp2, job)
        self.assertEqual(eng2.calls, [])
        self.assertEqual(rep2["created"], rep["created"])
        self.assertEqual(rep2["items"], rep["items"])
        self.assertEqual(rep2["unreviewed"], rep["unreviewed"])

    def test_prompts_carry_the_dialogue_and_images(self):
        job = self.job()
        resp = Responder()
        rep, _eng = self.run_review(resp, job)
        prompt2, images2 = resp.prompts["sheet_scan_002"]
        self.assertEqual([Path(p).name for p in images2], ["sheet_003.jpg"])
        self.assertIn("Dialogue in this time range", prompt2)
        self.assertIn("Hell, no.", prompt2)                              # 42.21 s, inside sheet 3
        self.assertNotIn("Good morning", prompt2.split("Dialogue in this time range")[1].split("Report every")[0])
        prompt1, images1 = resp.prompts["sheet_scan_001"]
        self.assertEqual([Path(p).name for p in images1], ["sheet_001.jpg", "sheet_002.jpg"])
        self.assertIn('of the movie "Family Film synthetic H"', prompt1)
        # refine of the kissing candidate: dense row(s) + the zoom sheet, exact zoom labels
        rp, rimg = resp.prompts["refine_001"]
        self.assertEqual([Path(p).name for p in rimg], ["row_01.jpg", "zoom.jpg"])
        self.assertIn("(zoom): larger single frames at selected moments", rp)
        rec = json.loads((job / "review" / "refine" / "C001" / "result.json").read_text(encoding="utf-8"))
        self.assertTrue(rec["zoom"]["exact"])
        for t in rec["zoom"]["times"]:                                   # 24 fps frame grid (ms timestamps)
            self.assertAlmostEqual(t * 24, round(t * 24), delta=0.03)
        kf_times = [e["t"] for e in json.loads((job / "kf" / "index.json").read_text(encoding="utf-8"))]
        a, b = rec["window"]
        self.assertEqual(rec["rows"][0]["times"], [t for t in kf_times if a <= t <= b])
        self.assertLessEqual(a, 5.25 - 4 + 1e-6)
        self.assertGreaterEqual(b, 13.75 + 4 - 1e-6)
        # the refine of a dialogue candidate gets its subtitle lines
        lp, _ = resp.prompts["refine_002"]
        self.assertIn("Dialogue in this window", lp)
        self.assertIn("Damn, that was close!", lp)
        self.assertEqual(len(rep["unreviewed"]), 0)

    def test_confirmed_dialogue_always_covers_the_whole_cue(self):
        """A close look that confirms a line of dialogue but answers a range inside (or beside) the cue
        must not leave part of the line in the movie: the item is widened to the quoted cue(s)."""

        class NarrowRefine(Responder):
            @staticmethod
            def refine(prompt):
                ans = Responder.refine(prompt)
                if ans["category"] == "language":
                    s = prompts.parse_label(ans["start_label"])
                    ans["start_label"], ans["end_label"] = util.hms_ms(s + 0.45), util.hms_ms(s + 0.6)
                return ans

        job = self.job()
        rep, _eng = self.run_review(NarrowRefine(refuse=["sheet_scan_002"]), job)
        lang = [i for i in rep["items"] if i["category"] == "language" and not i["false_positive"]]
        cues = [(5.33, 7.29), (11.71, 12.84), (34.72, 36.05), (42.21, 43.32)]   # the "Damn"/"Hell" cues
        self.assertEqual(len(lang), len(cues))
        for it, (a, b) in zip(lang, cues):
            self.assertLessEqual(it["start"], a + 1e-6, it)
            self.assertGreaterEqual(it["end"], b - 1e-6, it)

    def test_misread_label_is_repaired(self):
        job = self.job()
        rep, _eng = self.run_review(Responder(misread=True), job)
        kiss = [i for i in rep["items"] if i["category"] == "kissing"]
        self.assertEqual(len(kiss), 1)
        self.assertEqual((kiss[0]["start"], kiss[0]["end"]), (5.25, 9.75))

    def test_refused_batch_is_split_into_single_sheets(self):
        job = self.job()
        resp = Responder(refuse=["sheet_scan_001", "sheet_scan_single_002"])
        rep, _eng = self.run_review(resp, job)
        self.assertEqual(resp.calls["sheet_scan_001"], 1)
        self.assertEqual(resp.calls["sheet_scan_single_001"], 1)
        self.assertEqual(resp.calls["sheet_scan_single_002"], 1)
        self.assertEqual(resp.calls["sheet_scan_002"], 1)
        sheets = json.loads((job / "sheets" / "index.json").read_text(encoding="utf-8"))
        self.assertEqual(len(rep["unreviewed"]), 1)                      # only sheet 2 stays unreviewed
        u = rep["unreviewed"][0]
        self.assertEqual((u["start"], u["end"]), (sheets[1]["first_t"], sheets[2]["first_t"]))
        self.assertEqual(u["tag"], "sheet_scan_single_002")
        cats = [i["category"] for i in rep["items"]]
        self.assertIn("kissing", cats)                                   # found on sheet 1
        self.assertNotIn("violence", cats)                               # sheet 2 was not reviewed

    def test_failures_are_retried_and_recorded(self):
        job = self.job()
        resp = Responder(fail=["sheet_scan_002"])
        rep, _eng = self.run_review(resp, job)
        self.assertEqual(resp.calls["sheet_scan_002"], pipeline.MAX_ATTEMPTS)
        self.assertEqual(len(rep["unreviewed"]), 1)
        u = rep["unreviewed"][0]
        self.assertEqual((u["kind"], u["cause"]), ("visual", "failed"))
        self.assertIn("فشل تجريبي", u["reason_ar"])
        # the next run asks the failed request again (and only it); the part is then reviewed
        resp2 = Responder()
        rep2, eng2 = self.run_review(resp2, job)
        self.assertEqual(dict(resp2.calls), {"sheet_scan_002": 1})
        self.assertEqual(rep2["unreviewed"], [])
        self.assertEqual([i["id"] for i in rep2["items"]], [i["id"] for i in rep["items"]])

    def test_three_failed_requests_in_a_row_stop_the_review(self):
        job = self.job()
        resp = Responder(fail=["sheet_scan_*"])
        with self.assertRaises(engine_mod.EngineError) as cm:
            self.run_review(resp, job, cfg={"review_sheets_per_request": 1, "parallel_requests": 1})
        self.assertEqual(resp.total("sheet_scan"), 3 * pipeline.MAX_ATTEMPTS)
        self.assertIn("فشل تجريبي", pipeline.error_message_ar(cm.exception))
        self.assertFalse((job / "report.json").exists())

    def test_not_configured_and_usage_limit_stop_the_review(self):
        job = self.job()
        resp = Responder(not_configured=True)
        with self.assertRaises(engine_mod.NotConfigured):
            self.run_review(resp, job)
        self.assertEqual(resp.total(), 1)
        resp = Responder(fatal="sheet_scan_*")
        with self.assertRaises(engine_mod.EngineError) as cm:
            self.run_review(resp, job, cfg={"parallel_requests": 1})
        self.assertEqual(cm.exception.message_ar, engine_mod.AR["cli_limit"])
        self.assertEqual(resp.total("sheet_scan"), 1)
        self.assertFalse((job / "report.json").exists())

    def test_cancel_and_resume(self):
        job = self.job()
        prog = util.Progress("review")
        prog.cancel()                                                   # cancelled before anything
        with self.assertRaises(util.Cancelled):
            self.run_review(Responder(), job, prog)
        prog = util.Progress("review")
        resp = Responder(cancel=("sheet_scan_001", prog))
        with self.assertRaises(util.Cancelled):
            self.run_review(resp, job, prog, cfg={"parallel_requests": 1})
        self.assertEqual(prog.state, "cancelled")
        self.assertEqual(dict(resp.calls), {"subtitle_scan_001": 1, "sheet_scan_001": 1})
        self.assertFalse((job / "report.json").exists())
        # resume: the finished requests are not asked again
        resp2 = Responder()
        rep, _eng = self.run_review(resp2, job)
        self.assertEqual(resp2.total("subtitle_scan"), 0)
        self.assertEqual(resp2.calls["sheet_scan_001"], 0)
        self.assertEqual(resp2.calls["sheet_scan_002"], 1)
        self.assertEqual(resp2.total("refine_"), 7)
        self.assertTrue((job / "report.json").is_file())

    def test_cancel_during_refine_keeps_finished_answers(self):
        job = self.job()
        prog = util.Progress("review")
        resp = Responder(cancel=("refine_003", prog))
        with self.assertRaises(util.Cancelled):
            self.run_review(resp, job, prog, cfg={"parallel_requests": 1})
        self.assertEqual(resp.total("refine_"), 3)
        resp2 = Responder()
        rep, _eng = self.run_review(resp2, job)
        self.assertEqual(resp2.total("refine_"), 4)                     # 7 candidates - 3 already answered
        self.assertEqual(resp2.total("sheet_scan") + resp2.total("subtitle_scan"), 0)
        self.assertEqual(len(rep["items"]), 7)

    def test_fresh_and_retry_refused(self):
        job = self.job()
        resp = Responder(refuse=["sheet_scan_002"])
        self.run_review(resp, job)
        n = resp.total()
        # retry_refused asks only the refused request again
        resp2 = Responder()
        rep2, _eng = self.run_review(resp2, job, retry_refused=True)
        self.assertEqual(dict(resp2.calls), {"sheet_scan_002": 1})
        self.assertEqual(rep2["unreviewed"], [])
        # fresh asks everything again
        resp3 = Responder()
        self.run_review(resp3, job, fresh=True)
        self.assertEqual(resp3.total(), n)

    def test_parallel_requests_limits(self):
        cfg = {"review_sheets_per_request": 1, "parallel_requests": 3}
        job = self.job()
        resp = Responder(delay=0.4)
        self.run_review(resp, job, cfg=cfg)
        self.assertEqual(resp.max_active, 3)                             # API engine: parallel_requests

        class CliLikeMock(engine_mod.MockEngine):                        # the CLI engine's limit (at most 2)
            name = "claude_cli"
            max_parallel = engine_mod.ClaudeCliEngine.max_parallel

        job = self.job()
        resp = Responder(delay=0.4)
        cfg_all = dict(self.CFG, **cfg)
        eng = CliLikeMock(dict(cfg_all), responses=resp)
        self.assertEqual(eng.max_parallel, 2)
        pipeline.run_review(self.movie, util.NullProgress(), cfg_all, engine=eng, job_dir=job)
        self.assertEqual(resp.max_active, 2)

    def test_violence_without_close_look(self):
        job = self.job()
        resp = Responder()
        rep, _eng = self.run_review(resp, job, cfg={"review_violence": False})
        self.assertEqual(resp.total("refine_"), 6)                       # the violence candidate is skipped
        viol = [i for i in rep["items"] if i["group"] == "violence"]
        self.assertEqual(len(viol), 1)
        self.assertFalse(viol[0]["verified"])
        self.assertEqual(viol[0]["refine_status"], "skipped")
        self.assertIn(pipeline.AR["violence_unrefined"], rep["warnings_ar"])

    def test_refine_failure_keeps_the_candidate_unverified(self):
        job = self.job()
        resp = Responder(refuse=["refine_001"])
        rep, _eng = self.run_review(resp, job)
        kiss = [i for i in rep["items"] if i["category"] == "kissing"][0]
        self.assertFalse(kiss["verified"])
        self.assertTrue(kiss["needs_closer_look"])
        self.assertEqual((kiss["start"], kiss["end"]), (5.25, 13.75))   # first-pass times kept
        self.assertTrue(any("تعذّر التحقق" in w for w in rep["warnings_ar"]))

    def test_cli_network_failures_are_failed_parts_not_refusals(self):
        """With the network down the real Claude Code 2.1.330 prints 'API Error: Connection
        refused ...'. Those requests are failures (asked again by a normal resume) and three of them in a
        row stop the review with the connection message - never refusals that finish the review in
        seconds with every part 'refused by Claude' and that a resume never asks again."""
        job = self.job()
        fake = [sys.executable, str(ROOT / "tests" / "fixtures" / "fake_claude.py")]
        cfg = dict(self.CFG, parallel_requests=1)
        down = {"FAKE_CLAUDE_MODE": "replay", "FAKE_CLAUDE_LOGGED_IN": "1", "FAKE_CLAUDE_REPLAY":
                str(ROOT / "tests" / "fixtures" / "cli_2_1_330" / "connection_refused.json")}
        with patch.dict(os.environ, down):
            eng = engine_mod.ClaudeCliEngine({"engine": "claude_cli", **cfg}, ai_log_dir=job / "ai", cli=fake,
                                             retries=0)
            eng._sleep = lambda s: None
            with self.assertRaises(engine_mod.EngineError) as cm:
                pipeline.run_review(self.movie, util.NullProgress(), cfg, engine=eng, job_dir=job)
        self.assertNotIsInstance(cm.exception, engine_mod.RefusalError)
        self.assertEqual(pipeline.error_message_ar(cm.exception), engine_mod.AR["connection"])
        stored = [json.loads(p.read_text(encoding="utf-8")) for p in sorted((job / "review").rglob("*.json"))
                  if p.parent.name in ("subtitle_scan", "sheet_scan")]
        self.assertEqual(len(stored), 3)
        self.assertEqual({r["status"] for r in stored}, {"failed"})
        self.assertTrue(all(r["message_ar"] == engine_mod.AR["connection"] for r in stored))
        # the network is back: a normal resume asks those requests again and finishes the review
        with patch.dict(os.environ, {"FAKE_CLAUDE_MODE": "structured", "FAKE_CLAUDE_LOGGED_IN": "1"}):
            eng = engine_mod.ClaudeCliEngine({"engine": "claude_cli", **cfg}, ai_log_dir=job / "ai", cli=fake)
            rep = pipeline.run_review(self.movie, util.NullProgress(), cfg, engine=eng, job_dir=job)
        self.assertEqual(rep["unreviewed"], [])
        self.assertEqual(rep["costs"]["requests"], 3)                    # the three requests, answered now

    def test_information_only_candidate_keeps_its_meaning(self):
        """An FYI candidate (never cut) is refined with its own question - 'is the noted thing
        really there?' - so a model that follows the prompt confirms it instead of dismissing it as 'not
        unsuitable' (which emptied the FYI table)."""

        class FyiResponder(Responder):
            def sheets(self, prompt):
                ans = Responder.sheets(self, prompt)
                cells = [t for t in listed_labels(prompt) if SCENES[8] <= t < SCENES[9]]
                if cells:
                    ans["findings"].append({"first_label": prompts.label(cells[0]),
                                            "last_label": prompts.label(cells[-1]), "category": "fyi",
                                            "severity": "mild", "what_ar": "رجال عراة الصدر", "confidence": 0.9,
                                            "needs_closer_look": False})
                return ans

            @staticmethod
            def refine(prompt):
                if "Candidate: fyi" not in prompt:
                    return Responder.refine(prompt)
                m = re.search(r"around (\S+) to (\S+)", prompt)
                faithful = "information-only category" in prompt      # the question it is asked
                return {"is_unsuitable": faithful, "category": "fyi", "severity": "mild",
                        "start_label": m.group(1), "end_label": m.group(2), "title_ar": "رجال عراة الصدر",
                        "description_ar": "", "false_positive_reason_ar": "" if faithful else "ليس مشهدًا غير لائق"}

        job = self.job()
        resp = FyiResponder()
        rep, _eng = self.run_review(resp, job)
        fyi = [i for i in rep["items"] if i["group"] == "fyi"]
        self.assertEqual(len(fyi), 1)
        self.assertFalse(fyi[0]["false_positive"])
        self.assertTrue(fyi[0]["verified"])
        self.assertEqual(report_mod.group_stats(rep)["fyi"]["count"], 1)
        prompt = next(p for t, (p, _i) in resp.prompts.items() if t.startswith("refine") and "Candidate: fyi" in p)
        self.assertIn("is really shown or heard", prompt)

    def test_demo_mode_with_canned_fixtures(self):
        """engine "mock" built by run_review itself, answers from tests/fixtures/pipeline (9x7 sheets)."""
        job = self.job(media=False)
        cfg = {"engine": "mock", "mock_dir": str(FIXTURES)}
        rep = pipeline.run_review(self.movie, util.NullProgress(), cfg, job_dir=job)
        got = [(i["category"], i["start"], i["end"], i["verified"], i["false_positive"]) for i in rep["items"]]
        self.assertEqual(got, [("kissing", 5.25, 9.75, True, False), ("language", 5.33, 7.29, True, False),
                               ("violence", 24.75, 27.25, True, True), ("language", 42.21, 43.32, True, False)])
        self.assertEqual(rep["engine"], "mock")
        logs = sorted(p.name for p in (job / "ai").glob("*.json"))      # the engine logs every call
        self.assertEqual(len(logs), 6)
        self.assertTrue(any(n.endswith("_sheet_scan_001.json") for n in logs))


# ============================================================================ subtitle sources

class SubtitleSourceTests(unittest.TestCase):
    """Small lavfi movies: external (sidecar) subtitles only, and no subtitles at all."""

    @classmethod
    def setUpClass(cls):
        need_ffmpeg()

    @staticmethod
    def tiny_movie(folder: Path, name: str) -> Path:
        folder.mkdir(parents=True, exist_ok=True)
        out = folder / name
        rc, _o, err = util.run_text([TOOLS["ffmpeg"], "-hide_banner", "-v", "error", "-y",
                                     "-f", "lavfi", "-i", "testsrc2=s=320x180:r=24:d=12",
                                     "-f", "lavfi", "-i", "sine=f=330:d=12",
                                     "-c:v", "libx264", "-preset", "ultrafast", "-g", "24", "-pix_fmt", "yuv420p",
                                     "-c:a", "aac", "-shortest", str(out)], timeout=300)
        assert rc == 0, err
        return out

    def test_sidecar_subtitle_is_reviewed(self):
        movie = self.tiny_movie(WORK / "sidecar case", "My Film.mkv")
        (movie.parent / "My Film.en.srt").write_text(
            "1\n00:00:01,000 --> 00:00:03,000\nHello there.\n\n"
            "2\n00:00:04,000 --> 00:00:06,500\nDamn, it is cold.\n\n"
            "3\n00:00:07,000 --> 00:00:09,000\nLet's go home.\n\n", encoding="utf-8")
        resp = Responder()
        job = WORK / "job_sidecar"
        rep = pipeline.run_review(movie, util.NullProgress(), {"engine": "mock"}, engine=mock(resp), job_dir=job)
        src = rep["review_subtitle"]
        self.assertEqual((src["kind"], src["id"], src["language"]), ("external", "x00", "eng"))
        self.assertIn("My Film.en.srt", src["label_ar"])
        self.assertEqual(resp.calls["subtitle_scan_001"], 1)
        self.assertIn("Damn, it is cold.", resp.prompts["subtitle_scan_001"][0])
        lang = [i for i in rep["items"] if i["category"] == "language"]
        self.assertEqual([(i["start"], i["end"]) for i in lang], [(4.0, 6.5)])
        self.assertTrue((job / "subs" / "ext_00.srt").is_file())
        # a new sidecar file changes the input of the subs stage: it is prepared again
        (movie.parent / "My Film.ar.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nمرحبا\n\n", encoding="utf-8")
        rep2 = pipeline.run_review(movie, util.NullProgress(), {"engine": "mock"}, engine=mock(Responder()),
                                   job_dir=job)
        subs = json.loads((job / "review" / "subs.json").read_text(encoding="utf-8"))
        self.assertEqual(len(subs["sidecars"]), 2)
        self.assertEqual(rep2["review_subtitle"]["id"], "x00")          # English still preferred

    def test_movie_without_subtitles(self):
        movie = self.tiny_movie(WORK / "no subs", "Silent.mkv")
        resp = Responder()
        rep = pipeline.run_review(movie, util.NullProgress(), {"engine": "mock"}, engine=mock(resp),
                                  job_dir=WORK / "job_nosubs")
        self.assertEqual(resp.total("subtitle_scan"), 0)
        self.assertEqual(resp.total("sheet_scan"), 1)
        self.assertIsNone(rep["review_subtitle"])
        self.assertEqual(rep["warnings_ar"], [pipeline.AR["no_subs"]])
        self.assertIn(pipeline.AR["subs_none"], rep["summary_ar"])
        html = (WORK / "job_nosubs" / "report.html").read_text(encoding="utf-8")
        self.assertIn("ملاحظات", html)
        # reviewed again in another language: the subtitle stage comes from the cache, its note does not
        subs = json.loads((WORK / "job_nosubs" / "review" / "subs.json").read_text(encoding="utf-8"))
        self.assertEqual(subs["warning_keys"], [["no_subs", {}]])
        i18n.set_language("en")
        try:
            rep_en = pipeline.run_review(movie, util.NullProgress(), {"engine": "mock"}, engine=mock(Responder()),
                                         job_dir=WORK / "job_nosubs", fresh=True)
        finally:
            i18n.set_language(tests.TEST_LANG)
        self.assertEqual(rep_en["warnings_ar"], [pipeline.AR.text("no_subs", "en")])
        self.assertTrue(rep_en["warnings_ar"][0].startswith("This movie has no text subtitles"))

    def test_missing_movie(self):
        with self.assertRaises(FileNotFoundError):
            pipeline.run_review(WORK / "nope.mkv", util.NullProgress(), {"engine": "mock"},
                                engine=mock(Responder()), job_dir=WORK / "job_missing")


# ============================================================================ MPEG-TS: the source timeline

class TimelineResponder(Responder):
    """Answers for the MPEG-TS copy of the synthetic movie: the 'Damn'/'Hell' lines, a kiss on the third
    and fourth thumbnails of the first request, violence on the last two thumbnails of the movie; every
    close look confirms the candidate's own times."""

    def sheets(self, prompt):
        cells = listed_labels(prompt)
        if len(cells) >= 4 and not getattr(self, "_kiss_done", False):     # the first request (answered first)
            self._kiss_done = True
            pick, cat = cells[2:4], "kissing"
        else:
            pick, cat = cells[-2:], "violence"
        return {"findings": [{"first_label": prompts.label(pick[0]), "last_label": prompts.label(pick[-1]),
                              "category": cat, "severity": "moderate", "what_ar": "مشهد", "confidence": 0.8,
                              "needs_closer_look": False}], "sheet_notes_ar": ""}

    @staticmethod
    def refine(prompt):
        cat = re.search(r"Candidate: (\w+)", prompt).group(1)
        m = re.search(r"around (\S+) to (\S+)", prompt)
        return {"is_unsuitable": True, "category": cat, "severity": "moderate", "start_label": m.group(1),
                "end_label": m.group(2), "title_ar": "مشهد", "description_ar": "", "false_positive_reason_ar": ""}


class TransportStreamTimelineTests(unittest.TestCase):
    """An MPEG-TS whose container starts at about 101 s - later than the clip is long, as TV
    and Blu-ray captures can - with an English SRT next to it timed from 0, as players show it. Keyframe
    labels, items, the cutter and embedded tracks use source timestamps, so the sidecar cues must be
    moved by start_time and nothing may be clamped to [0, duration]."""

    CFG = {"engine": "mock", "review_sheet_cols": 3, "review_sheet_rows": 2, "review_sheets_per_request": 2,
           "parallel_requests": 1}                    # sheet_scan_001 is answered first (the kiss)

    @classmethod
    def setUpClass(cls):
        need_ffmpeg()
        src = make_test_media.make(KIND, MEDIA_DIR)
        folder = WORK / "ts case [x]"
        folder.mkdir(parents=True, exist_ok=True)
        cls.movie = folder / "Clip Name (2021).ts"
        rc, _o, err = util.run_text([TOOLS["ffmpeg"], "-hide_banner", "-v", "error", "-y", "-i", str(src),
                                     "-map", "0:v", "-map", "0:a", "-c", "copy", "-output_ts_offset", "100",
                                     "-f", "mpegts", str(cls.movie)], timeout=300)
        assert rc == 0, err
        write_srt_file(folder / "Clip Name (2021).srt", SPEC["cues"])
        cls.job = WORK / "job_ts"
        cls.resp = TimelineResponder()
        cls.rep = pipeline.run_review(cls.movie, util.NullProgress(), cls.CFG, engine=mock(cls.resp),
                                      job_dir=cls.job)
        cls.probe = json.loads((cls.job / "probe.json").read_text(encoding="utf-8"))
        cls.t0 = float(cls.probe["start_time"])
        cls.end = cls.t0 + float(cls.probe["duration"])

    def test_dialogue_items_are_where_the_lines_are_spoken(self):
        self.assertGreater(self.t0, 60.0)                                # sanity: starts after its duration
        self.assertEqual(self.rep["review_subtitle"]["kind"], "external")
        lang = [i for i in self.rep["items"] if i["category"] == "language"]
        want = [(a + self.t0, b + self.t0) for a, b in [(5.33, 7.29), (11.71, 12.84), (34.72, 36.05), (42.21, 43.32)]]
        self.assertEqual(len(lang), len(want))
        for it, (a, b) in zip(lang, want):
            self.assertAlmostEqual(it["start"], a, delta=0.002)
            self.assertAlmostEqual(it["end"], b, delta=0.002)
        # the dialogue context of a sheet request is on the same timeline as its thumbnails
        prompt = self.resp.prompts["sheet_scan_001"][0]
        times = [prompts.parse_label(m.group(1)) for m in map(DIALOGUE_RE.match, prompt.splitlines()) if m]
        self.assertTrue(times)
        self.assertTrue(all(t >= self.t0 - 0.001 for t in times), times[:3])

    def test_visual_findings_are_kept_on_the_source_timeline(self):
        sheet_scan = json.loads((self.job / "review" / "sheet_scan.json").read_text(encoding="utf-8"))
        self.assertEqual(sorted(i["category"] for i in sheet_scan["items"]), ["kissing", "violence"])
        for cat in ("kissing", "violence"):
            (it,) = [i for i in self.rep["items"] if i["category"] == cat]
            self.assertTrue(self.t0 - 0.001 <= it["start"] < it["end"] <= self.end + 0.001, it)
            self.assertTrue(it["verified"])
        for rec_path in (self.job / "review" / "refine").glob("*/result.json"):
            rec = json.loads(rec_path.read_text(encoding="utf-8"))
            a, b = rec["window"]
            self.assertTrue(self.t0 - 0.001 <= a < b <= self.end + 0.001, rec["window"])
            for t in (rec.get("zoom") or {}).get("times") or []:
                self.assertTrue(self.t0 <= t < self.end, t)
        sheets = json.loads((self.job / "sheets" / "index.json").read_text(encoding="utf-8"))
        self.assertEqual(self.rep["unreviewed"], [])
        self.assertGreaterEqual(self.end, float(sheets[-1]["last_t"]))

    def test_report_shows_player_times(self):
        self.assertAlmostEqual(self.rep["movie"]["start_time"], self.t0, places=6)
        html = (self.job / "report.html").read_text(encoding="utf-8")
        self.assertIn('title="0:00:05.330"><bdi dir="ltr">0:00:05</bdi>', html)   # 'Damn, that was close!'


# ============================================================================ the real 4K Dolby Vision excerpt

class RealResponder(Responder):
    """Answers for the real excerpt: profanity in the English SDH track, a gory moment at 2:50,
    and two men standing close at 0:08 that the first pass calls a kiss (dismissed by refine)."""

    @staticmethod
    def subtitles(prompt):
        f = []
        for line in prompt.splitlines():
            m = DIALOGUE_RE.match(line)
            if m and re.search(r"fuck|shit", m.group(3), re.I):
                f.append({"start": m.group(1), "end": m.group(2), "category": "language",
                          "severity": "severe" if re.search("fuck", m.group(3), re.I) else "moderate",
                          "quote": m.group(3), "note_ar": "لفظ نابٍ"})
        return {"findings": f}

    def sheets(self, prompt):
        return {"findings": [
            {"first_label": "00:00:08.383", "last_label": "00:00:12.304", "category": "kissing", "severity": "mild",
             "what_ar": "رجلان متقاربان", "confidence": 0.4, "needs_closer_look": True},
            {"first_label": "00:02:50.170", "last_label": "00:02:53.339", "category": "gore", "severity": "severe",
             "what_ar": "رجل مصاب بجروح دامية", "confidence": 0.9, "needs_closer_look": False}],
            "sheet_notes_ar": "مختبر ثم هجوم"}

    @staticmethod
    def refine(prompt):
        cat = re.search(r"Candidate: (\w+)", prompt).group(1)
        m = re.search(r"around (\S+) to (\S+)", prompt)
        s, e = prompts.parse_label(m.group(1)), prompts.parse_label(m.group(2))
        if cat == "kissing":
            return {"is_unsuitable": False, "category": cat, "severity": "mild", "start_label": prompts.label(s),
                    "end_label": prompts.label(e), "title_ar": "لا شيء", "description_ar": "",
                    "false_positive_reason_ar": "رجلان يتحدثان في المختبر وليس قبلة"}
        if cat == "gore":
            return {"is_unsuitable": True, "category": cat, "severity": "severe", "start_label": "00:02:50.170",
                    "end_label": "00:02:56.926", "title_ar": "مشهد دموي", "description_ar": "رجل مصاب بجروح دامية",
                    "false_positive_reason_ar": ""}
        return {"is_unsuitable": True, "category": cat, "severity": "severe", "start_label": util.hms_ms(s),
                "end_label": util.hms_ms(e), "title_ar": "لفظ نابٍ", "description_ar": "شتيمة في الحوار",
                "false_positive_reason_ar": ""}


@unittest.skipUnless(REAL_MP4.is_file(), f"real test file not available: {REAL_MP4}")
class RealMovieTests(unittest.TestCase):
    """The 240 s 4K HEVC Dolby Vision P8 + HDR10 MP4 (42 mov_text tracks, cover art)."""

    @classmethod
    def setUpClass(cls):
        need_ffmpeg()
        cls.job = WORK / "job_real"
        cls.resp = RealResponder()
        cls.t0 = time.monotonic()
        cls.rep = pipeline.run_review(REAL_MP4, util.NullProgress(), {"engine": "mock"}, engine=mock(cls.resp),
                                      job_dir=cls.job)
        cls.elapsed = time.monotonic() - cls.t0

    def test_report(self):
        rep = self.rep
        self.assertLess(self.elapsed, 180)
        self.assertEqual(rep["movie"]["duration"], 240.201)
        self.assertIn("Dolby Vision P8", rep["movie"]["video"])
        self.assertEqual(rep["review_subtitle"]["id"], "s13")           # English SDH of 42 tracks
        self.assertEqual(rep["review_stats"]["sheets"], 2)
        self.assertEqual(self.resp.calls["sheet_scan_001"], 1)          # 2 sheets in one request
        title = pipeline.movie_title(json.loads((self.job / "probe.json").read_text(encoding="utf-8")), REAL_MP4)
        self.assertIn(f'of the movie "{title}"', self.resp.prompts["sheet_scan_001"][0])
        items = {(i["category"], i["start"]): i for i in rep["items"]}
        gore = items[("gore", 170.17)]
        self.assertEqual(gore["end"], 176.926)
        self.assertTrue(gore["verified"])
        self.assertEqual(gore["group"], "violence")
        lang = [i for i in rep["items"] if i["category"] == "language"]
        self.assertEqual([(i["start"], i["end"]) for i in lang],
                         [(12.623, 13.536), (113.985, 115.463), (127.781, 129.477), (157.115, 158.768)])
        self.assertIn("He is fucking infected!", lang[1]["quotes"])
        fp = [i for i in rep["items"] if i["false_positive"]]
        self.assertEqual([(i["category"], i["start"]) for i in fp], [("kissing", 8.383)])
        for it in rep["items"]:
            for t in it["thumbs"]:
                self.assertTrue((self.job / t).is_file(), t)
        self.assertTrue((self.job / "report.html").is_file())
        self.assertEqual(rep["unreviewed"], [])
        self.assertEqual(rep["warnings_ar"], [])

    def test_refine_material(self):
        cands = json.loads((self.job / "review" / "candidates.json").read_text(encoding="utf-8"))["candidates"]
        gore = [c for c in cands if c["category"] == "gore"][0]
        rec = json.loads((self.job / "review" / "refine" / gore["cid"] / "result.json").read_text(encoding="utf-8"))
        self.assertTrue(rec["zoom"]["exact"])                           # labels read from the packets
        self.assertEqual(len(rec["zoom"]["times"]), 5)
        for t in rec["zoom"]["times"]:
            self.assertTrue(170.17 <= t <= 174.4, t)
        for rel in rec["images"]:
            self.assertTrue((self.job / rel).is_file(), rel)
        self.assertEqual(rec["rows"][0]["times"], [167.917, 168.835, 170.17, 173.339, 176.926])
        prompt = self.resp.prompts[rec["tag"]][0]
        self.assertIn("Labels: 00:02:50.587", prompt)                     # exact zoom labels are listed

    def test_second_run_is_cached(self):
        resp = RealResponder()
        rep = pipeline.run_review(REAL_MP4, util.NullProgress(), {"engine": "mock"}, engine=mock(resp),
                                  job_dir=self.job)
        self.assertEqual(resp.total(), 0)
        self.assertEqual(rep["created"], self.rep["created"])

    def test_estimate_cost_for_this_movie(self):
        probe = json.loads((self.job / "probe.json").read_text(encoding="utf-8"))
        kf = json.loads((self.job / "kf" / "index.json").read_text(encoding="utf-8"))
        est = pipeline.estimate_cost(probe, len(kf), 2, 97, {"engine": "anthropic"})
        self.assertEqual(est["requests"]["sheet_scan"], 1)
        self.assertEqual(est["requests"]["subtitle_scan"], 1)
        self.assertTrue(0.01 < est["usd_estimate"] < 2.0, est)
        guess = pipeline.estimate_cost(probe, None, None, None, {"engine": "anthropic"})
        self.assertEqual(guess["assumptions"]["cues"], 98)               # fullest text track of the probe
        self.assertEqual(guess["requests"]["sheet_scan"], 1)


# ============================================================================ the reference long movie (DESIGN §12)

LONG_MOVIE = tests.LONG_MOVIE                                  # tests/media/long_movie.mp4 or FF_LONG_MOVIE
# hand-marked scenes (tests/__init__.py), timed on another release of the movie: this file may be offset by a fraction of a second
GROUND_TRUTH = {"V2": ("0:51:57.364", "0:52:11.045"), "V3": ("0:57:09.134", "0:57:12.721"),
                "V4": ("1:05:29.342", "1:05:32.554"), "V6": ("1:15:16.600", "1:15:21.142"),
                "V7": ("1:23:04.354", "1:23:07.858"), "V10": ("2:01:52.222", "2:02:19.916"),
                "S2": ("1:25:49.478", "1:26:01.907")}


class LongMovieResponder(Responder):
    """Answers for the whole movie: the verbal lines of the manual family edit and the street kiss (S2)."""

    WORDS = re.compile(r"\b(whore|bitch|eunuch|mistresses)\b", re.I)

    def subtitles(self, prompt):
        f = []
        for line in prompt.splitlines():
            m = DIALOGUE_RE.match(line)
            if m and self.WORDS.search(m.group(3)):
                f.append({"start": m.group(1), "end": m.group(2), "category": "sexual_dialogue",
                          "severity": "moderate", "quote": m.group(3), "note_ar": "تلميح جنسي في الحوار"})
        return {"findings": f}

    def sheets(self, prompt):
        cells = listed_labels(prompt)
        a, b = (prompts.parse_label(x) for x in GROUND_TRUTH["S2"])
        kiss = [t for t in cells if a + 5 <= t <= b]
        if not kiss:
            return {"findings": [], "sheet_notes_ar": "لا شيء"}
        return {"findings": [{"first_label": prompts.label(kiss[0]), "last_label": prompts.label(kiss[-1]),
                              "category": "kissing", "severity": "moderate", "what_ar": "قبلة في الشارع",
                              "confidence": 0.8, "needs_closer_look": False}], "sheet_notes_ar": "شارع"}

    @staticmethod
    def refine(prompt):
        cat = re.search(r"Candidate: (\w+)", prompt).group(1)
        m = re.search(r"around (\S+) to (\S+)", prompt)
        s, e = prompts.parse_label(m.group(1)), prompts.parse_label(m.group(2))
        return {"is_unsuitable": True, "category": cat, "severity": "moderate", "start_label": util.hms_ms(s),
                "end_label": util.hms_ms(e), "title_ar": "قبلة" if cat == "kissing" else "كلام غير لائق",
                "description_ar": "", "false_positive_reason_ar": ""}


@unittest.skipUnless(LONG_MOVIE.is_file(), f"real test file not available: {LONG_MOVIE}")
class LongMovieScaleTests(unittest.TestCase):
    """The whole full-length movie (H.264 1080p, no embedded subtitles, an English sidecar SRT of 1326 cues).

    The keyframes / sheets are kept in the test-media cache folder after the first run (about 90 s of
    keyframe extraction); later runs copy them into a fresh job folder."""

    @classmethod
    def setUpClass(cls):
        need_ffmpeg()
        st = LONG_MOVIE.stat()
        cache = MEDIA_DIR / f"long_movie_media_{st.st_size}_{int(st.st_mtime)}"
        cls.job = WORK / "job_long_movie"
        cached = all((cache / p).is_file() for p in ("probe.json", "kf/index.json", "sheets/index.json"))
        if cached:
            cls.job.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(cache / "probe.json", cls.job / "probe.json")
            for sub in ("kf", "sheets"):
                shutil.copytree(cache / sub, cls.job / sub)
        cls.resp = LongMovieResponder()
        cls.rep = pipeline.run_review(LONG_MOVIE, util.NullProgress(), {"engine": "mock"}, engine=mock(cls.resp),
                                      job_dir=cls.job)
        if not cached:
            tmp = MEDIA_DIR / (cache.name + ".part")
            shutil.rmtree(tmp, ignore_errors=True)
            tmp.mkdir(parents=True)
            shutil.copyfile(cls.job / "probe.json", tmp / "probe.json")
            for sub in ("kf", "sheets"):
                shutil.copytree(cls.job / sub, tmp / sub)
            try:
                os.replace(tmp, cache)
            except OSError:
                shutil.rmtree(tmp, ignore_errors=True)

    def overlaps(self, item, key, slack=2.0):
        a, b = (prompts.parse_label(x) for x in GROUND_TRUTH[key])
        return item["start"] <= b + slack and item["end"] >= a - slack

    def test_full_length_review(self):
        rep = self.rep
        src = rep["review_subtitle"]
        self.assertEqual((src["kind"], src["cues"]), ("external", 1326))
        st = rep["review_stats"]
        self.assertEqual(st["subtitle_requests"], 4)                     # ceil(1326 / 350)
        self.assertTrue(30 <= st["sheets"] <= 70, st)
        self.assertEqual(st["sheet_requests"], -(-st["sheets"] // 3))
        self.assertEqual(self.resp.total("subtitle_scan"), 4)
        verbal = [i for i in rep["items"] if i["category"] == "sexual_dialogue"]
        for key in ("V2", "V3", "V4", "V6", "V7", "V10"):
            self.assertTrue(any(self.overlaps(i, key) for i in verbal), key)
        for it in verbal:                                                # each line lies in a known cut
            self.assertTrue(any(self.overlaps(it, k) for k in GROUND_TRUTH if k.startswith("V")), it)
        kiss = [i for i in rep["items"] if i["category"] == "kissing"]
        self.assertEqual(len(kiss), 1)
        self.assertTrue(self.overlaps(kiss[0], "S2", slack=0.0))
        self.assertTrue(kiss[0]["verified"])
        for it in rep["items"]:
            for t in it["thumbs"]:
                self.assertTrue((self.job / t).is_file(), t)
        self.assertTrue((self.job / "report.html").is_file())
        self.assertEqual(rep["unreviewed"], [])

    def test_second_run_is_cached(self):
        resp = LongMovieResponder()
        rep = pipeline.run_review(LONG_MOVIE, util.NullProgress(), {"engine": "mock"}, engine=mock(resp),
                                  job_dir=self.job)
        self.assertEqual(resp.total(), 0)
        self.assertEqual(rep["created"], self.rep["created"])


if __name__ == "__main__":
    unittest.main()
