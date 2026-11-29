"""Tests for familyfilter.subs.translate and familyfilter.subs.family (docs/DESIGN.md §8).

Run from the program root:  .venv/Scripts/python.exe -m unittest tests.test_translate -v

No network: a deterministic FakeEngine (translation = "<prefix><n>: <source text>", callables for
special behaviour) and the real ai.engine.MockEngine stand in for Claude. The real-file tests extract the
English, English SDH and Arabic tracks of the 4K Dolby Vision MP4 excerpt (DESIGN §12, read-only; or
FAMILYFILTER_TEST_MP4) and read the reference long movie's sidecar SRT; they are skipped when the files are missing.

Isolation (DESIGN §10): ffmpeg is resolved with the real environment first, then APPDATA and LOCALAPPDATA
point at a temporary folder (with ``ffmpeg_dir`` in its settings) for the whole module.
"""
from __future__ import annotations

import os
import re
import shutil
import tempfile
import threading
import unittest
from pathlib import Path

from familyfilter import config, util
from familyfilter.ai import schemas
from familyfilter.ai.engine import MockEngine, NotConfigured, RefusalError
from familyfilter.subs import family, srt, translate
from familyfilter.subs.srt import Cue

import tests  # noqa: E402  (real media locations, the test language)
REAL_MP4 = tests.REAL_MP4                                   # tests/media/hdr_dv_excerpt.mp4 or FAMILYFILTER_TEST_MP4
LONG_MOVIE_SRT = tests.LONG_MOVIE_SRT                          # the reference long movie's English sidecar SRT
RLE = util.RLE
ROOT_RAPE = re.compile(r"غتصا?ب")

TOOLS: dict = {}
HAVE_FF = False
_SAVED_ENV: dict = {}
_HOME: Path | None = None


def setUpModule():
    global TOOLS, HAVE_FF, _HOME
    TOOLS = config.tools()                       # resolved with the real environment (DESIGN §10)
    HAVE_FF = bool(TOOLS.get("ffmpeg") and TOOLS.get("ffprobe"))
    _HOME = Path(tempfile.mkdtemp(prefix="translate_home_"))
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


# ============================================================================ fakes and helpers

_BATCH_LINE = re.compile(r"^(\d+)\|(.*)$", re.M)
_MARKED_LINE = re.compile(r"^\* (\d+)\|(.*)$", re.M)


def batch_lines(prompt: str) -> list[tuple[int, str]]:
    """The "n|text" lines of a TRANSLATE_BATCH (or fix) prompt."""
    return [(int(m.group(1)), m.group(2)) for m in _BATCH_LINE.finditer(prompt)]


def marked_lines(prompt: str) -> list[tuple[int, str]]:
    return [(int(m.group(1)), m.group(2)) for m in _MARKED_LINE.finditer(prompt)]


class FakeEngine:
    """Deterministic stand-in for ai.engine.Engine.

    * GLOSSARY -> ``glossary`` terms;
    * TRANSLATE_BATCH -> ``translate(n, text, tag)`` per line (None = leave the line out), default
      ``f"{prefix}{n}: {text}"``; ``refuse(tag, lines)`` True -> RefusalError;
    * FAMILY_BATCH -> ``family(prompt, tag)`` -> list of {"n","action","text"} (default: keep every marked line).
    """

    name = "fake"
    model = "fake-model"

    def __init__(self, *, prefix="ت", glossary=(), translate=None, family=None, refuse=None, max_parallel=1):
        self.prefix = prefix
        self.glossary = list(glossary)
        self.translate = translate
        self.family = family
        self.refuse = refuse
        self.max_parallel = max_parallel
        self.cfg = {"effort": "medium"}
        self.calls: list[dict] = []
        self._lock = threading.Lock()

    def run(self, *, system, prompt, schema, images=(), effort="high", max_tokens=32000, tag="", use_cache=True,
            progress=None):
        if progress is not None:
            progress.check_cancel()
        with self._lock:
            self.calls.append({"tag": tag, "system": system, "prompt": prompt, "schema": schema, "effort": effort})
        if schema is schemas.GLOSSARY:
            return {"terms": [dict(t) for t in self.glossary]}
        if schema is schemas.TRANSLATE_BATCH:
            lines = batch_lines(prompt)
            if self.refuse and self.refuse(tag, lines):
                raise RefusalError(detail="fake refusal")
            out = []
            for n, text in lines:
                t = self.translate(n, text, tag) if self.translate else f"{self.prefix}{n}: {text}"
                if t is not None:
                    out.append({"n": n, "text": t})
            return {"lines": out}
        if schema is schemas.FAMILY_BATCH:
            if self.family:
                return {"lines": self.family(prompt, tag)}
            return {"lines": [{"n": n, "action": "keep", "text": t} for n, t in marked_lines(prompt)]}
        raise AssertionError(f"unexpected schema for {tag}")

    def tags(self, kind: str = "") -> list[str]:
        return [c["tag"] for c in self.calls if kind in c["tag"]]

    def batch_calls(self) -> list[dict]:
        return [c for c in self.calls if c["schema"] is schemas.TRANSLATE_BATCH]


def make_cues(n: int, *, step: float = 3.0, dur: float = 2.0, text=None) -> list[Cue]:
    return [Cue(i * step, i * step + dur, text(i) if text else f"Line number {i + 1}.") for i in range(n)]


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="translate_test_"))
        self.progress = util.NullProgress()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def logs(self) -> str:
        return "\n".join(self.progress.to_dict()["logs"])


# ============================================================================ languages

class LanguageTests(unittest.TestCase):
    def test_codes_and_names(self):
        ar = translate.language_info("ar")
        self.assertEqual((ar["code"], ar["code3"], ar["key"], ar["rtl"], ar["standard"]), ("ar", "ara", "ar", True, True))
        self.assertIn("Modern Standard Arabic", ar["prompt_name"])
        self.assertEqual(ar["name_ar"], "العربية الفصحى")
        for value, code in [("en", "en"), ("eng", "en"), ("English", "en"), ("fr", "fr"), ("fra", "fr"),
                            ("French", "fr"), ("الفرنسية", "fr"), ("Français", "fr"), ("ara", "ar"),
                            ("العربية", "ar"), ("الفصحى", "ar"), ("Deutsch", "de"), ("tr", "tr"), ("ur", "ur")]:
            with self.subTest(value=value):
                self.assertEqual(translate.language_info(value)["code"], code)
        self.assertEqual(translate.language_info("")["code"], "ar")          # default: Arabic (fusha)
        self.assertEqual(translate.language_info(None)["code"], "ar")
        for code in ("fa", "he", "ur", "ps"):
            self.assertTrue(translate.language_info(code)["rtl"], code)
        for code in ("en", "fr", "zh", "tr"):
            self.assertFalse(translate.language_info(code)["rtl"], code)

    def test_regions_and_free_text(self):
        pt = translate.language_info("pt-BR")
        self.assertEqual((pt["code"], pt["key"], pt["prompt_name"]), ("pt", "pt-br", "Portuguese (pt-BR)"))
        sa = translate.language_info("ar-SA")
        self.assertEqual((sa["key"], sa["standard"]), ("ar", True))            # Arabic regions stay MSA
        eg = translate.language_info("Egyptian Arabic")
        self.assertEqual((eg["code"], eg["rtl"], eg["prompt_name"], eg["standard"]), ("ar", True, "Egyptian Arabic", False))
        self.assertEqual(eg["key"], "egyptian-arabic")
        gulf = translate.language_info("اللهجة الخليجية")
        self.assertTrue(gulf["rtl"])
        self.assertTrue(re.fullmatch(r"[a-z0-9-]+", gulf["key"]))
        kl = translate.language_info("Klingon")
        self.assertEqual((kl["code"], kl["code3"], kl["rtl"], kl["key"]), ("", "und", False, "klingon"))

    def test_choices(self):
        ch = translate.language_choices()
        self.assertEqual(ch[0]["code"], "ar")
        codes = [c["code"] for c in ch]
        self.assertEqual(len(codes), len(set(codes)))
        self.assertTrue({"en", "fr", "es", "de", "tr", "fa", "ur", "zh"} <= set(codes))
        self.assertGreaterEqual(len(ch), 20)
        self.assertTrue(all(c["name_ar"] and c["name_en"] for c in ch))


# ============================================================================ batching and cut items

class BatchingTests(unittest.TestCase):
    def test_sizes(self):
        for n in (1, 50, 120, 121, 230, 250, 1326):
            with self.subTest(n=n):
                cues = make_cues(n)
                batches = translate.plan_batches(cues)
                self.assertEqual([p for b in batches for p in b], list(range(n)))
                for b in batches[:-1]:
                    self.assertTrue(100 <= len(b) <= 120, len(b))
                self.assertLessEqual(len(batches[-1]), 120)
                self.assertEqual(len(batches), -(-n // 120))         # as few requests as possible
        self.assertEqual([len(b) for b in translate.plan_batches(make_cues(230))], [110, 120])
        self.assertEqual([len(b) for b in translate.plan_batches(make_cues(10), (3, 4))], [3, 3, 4])

    def test_breaks_at_longest_pause(self):
        cues = make_cues(260)
        cues = [Cue(c.start + (30.0 if i >= 108 else 0.0), c.end + (30.0 if i >= 108 else 0.0), c.text)
                for i, c in enumerate(cues)]
        batches = translate.plan_batches(cues)
        self.assertEqual(len(batches[0]), 108)            # the 30 s pause before cue 109 ends batch 1

    def test_cut_ranges(self):
        r = translate.cut_ranges([{"start": 10.0, "end": 20.0}, {"start": 21.5, "end": 30.0},
                                  {"V": 100.0, "R": None}, (50.0, 60.0), {"start": 5, "end": 5}])
        self.assertEqual(r, [(10.0, 30.0), (50.0, 60.0), (100.0, float("inf"))])
        self.assertTrue(translate.inside_cut(Cue(20.2, 21.4, "x"), r))      # in the gap < 2 s: removed too
        self.assertTrue(translate.inside_cut(Cue(29.99, 30.04, "x"), r))     # 50 ms tolerance
        self.assertFalse(translate.inside_cut(Cue(29.0, 31.0, "x"), r))      # straddles the end
        self.assertTrue(translate.inside_cut(Cue(5000.0, 5001.0, "x"), r))   # removal to the end
        self.assertEqual(translate.cut_ranges(None), [])


# ============================================================================ translate_srt

class TranslateTests(Tmp):
    def run_tr(self, cues, engine, target="ar", **kw):
        return translate.translate_srt(cues, target, engine, self.progress, self.tmp, **kw)

    def test_glossary_batches_context(self):
        cues = make_cues(250, text=lambda i: f"Victor speaks line {i + 1}." if i == 130 else f"Line {i + 1}.")
        eng = FakeEngine(glossary=[{"source": "Victor", "target": "فيكتور"},
                                   {"source": "Rome", "target": "روما"}])
        out = self.run_tr(cues, eng, parallel=1)
        self.assertEqual(len(out), 250)
        # 1. glossary first, over the whole text
        self.assertEqual(eng.calls[0]["schema"], schemas.GLOSSARY)
        self.assertEqual(eng.calls[0]["tag"], "translate_ar_glossary")
        self.assertIn("Line 1.", eng.calls[0]["prompt"])
        self.assertIn("Line 250.", eng.calls[0]["prompt"])
        # 2. batches of 100-120 n|text lines
        batches = eng.batch_calls()
        self.assertEqual([c["tag"] for c in batches], ["translate_ar_001", "translate_ar_002", "translate_ar_003"])
        sizes = [len(batch_lines(c["prompt"])) for c in batches]
        self.assertEqual(sum(sizes), 250)
        self.assertTrue(all(100 <= s <= 120 for s in sizes[:-1]), sizes)
        self.assertEqual(batch_lines(batches[0]["prompt"])[0], (1, "Line 1."))
        # 3. glossary terms only where they occur
        self.assertNotIn("Victor = فيكتور", batches[0]["prompt"])
        self.assertIn("Victor = فيكتور", batches[1]["prompt"])
        self.assertNotIn("Rome", batches[1]["prompt"])
        # 4. context: the previous batch's last 5 source + target lines
        first2 = batch_lines(batches[1]["prompt"])[0][0]
        ctx = batches[1]["prompt"].split("Context")[1].split("Lines to translate")[0]
        for n in range(first2 - 5, first2):
            self.assertIn(f"({n}) Line {n}.", ctx)
            self.assertIn(f"=> ت{n}: Line {n}.", ctx)
        self.assertNotIn("Context", batches[0]["prompt"])
        # 5. effort from the engine settings, output on the source timeline, RTL marks
        self.assertTrue(all(c["effort"] == "medium" for c in eng.calls))
        self.assertEqual((out[0].start, out[0].end), (cues[0].start, cues[0].end))
        self.assertEqual(out[0].text, RLE + "ت1: Line 1.")

    def test_multiline_rtl_and_formatting(self):
        cues = [Cue(1.0, 4.0, "We don't normally allow\nunauthorized personnel"),
                Cue(5.0, 7.0, "- Sample?\n- Yeah. Yeah."),
                Cue(8.0, 10.0, "<i>They tell me your son...</i>"),
                Cue(11.0, 13.0, "{\\an8}Hello there"),
                Cue(14.0, 16.0, "<font color=\"#ffff00\">Yellow</font> words")]
        answers = {1: "لا نسمح عادةً / بدخول غير المصرح لهم إلى المختبر، لذا...",
                   2: "- العينة? - نعم, نعم",
                   3: "<i>يقولون لي إن ابنك...</i>",
                   4: "مرحبًا",
                   5: "كلمات صفراء"}
        eng = FakeEngine(translate=lambda n, text, tag: answers[n])
        out = self.run_tr(cues, eng)
        prompt = eng.batch_calls()[0]["prompt"]
        self.assertIn("1|We don't normally allow / unauthorized personnel", prompt)
        self.assertIn("2|- Sample? / - Yeah. Yeah.", prompt)
        self.assertIn("4|Hello there", prompt)                     # position tag kept aside
        self.assertIn("5|Yellow words", prompt)                    # <font> removed
        lines0 = out[0].text.split("\n")
        self.assertEqual(len(lines0), 2)
        self.assertTrue(all(x.startswith(RLE) for x in lines0))
        self.assertTrue(all(len(x) - 1 <= 42 for x in lines0))     # re-wrapped to <= 42 characters
        self.assertEqual(out[1].text, RLE + "- العينة؟\n" + RLE + "- نعم، نعم")   # dialogue split, Arabic punctuation
        self.assertEqual(out[2].text, RLE + "<i>يقولون لي إن ابنك...</i>")
        self.assertEqual(out[3].text, "{\\an8}" + RLE + "مرحبًا")
        fr = FakeEngine(prefix="FR")
        out_fr = translate.translate_srt(cues[:1], "fr", fr, self.progress, None)
        self.assertNotIn(RLE, out_fr[0].text)
        self.assertNotIn("، ", out_fr[0].text)

    def test_family_rules_in_prompt(self):
        cues = [Cue(1.0, 2.0, "Usurper!")]
        on = FakeEngine(translate=lambda n, t, tag: "سارق العرش!")
        self.run_tr(cues, on, family_safe=True)
        system = on.batch_calls()[0]["system"]
        for needle in ("Family-safe translation", "سارق العرش", "غ ص ب", "«مغتصب»", "Never render profanity"):
            self.assertIn(needle, system)
        self.assertIn("family-safe", on.calls[0]["prompt"])          # glossary prompt too
        off = FakeEngine(translate=lambda n, t, tag: "مغتصب العرش!")
        out = translate.translate_srt(cues, "ar", off, self.progress, self.tmp / "off", family_safe=False)
        self.assertNotIn("Family-safe", off.batch_calls()[0]["system"])
        self.assertIn("مغتصب", out[0].text)                         # no safety net without family_safe
        fr = FakeEngine(prefix="FR ")
        translate.translate_srt(cues, "fr", fr, self.progress, None, family_safe=True)
        sys_fr = fr.batch_calls()[0]["system"]
        self.assertIn("Never render profanity", sys_fr)
        self.assertNotIn("سارق العرش", sys_fr)
        self.assertIn("into French", sys_fr)

    def test_family_safety_net(self):
        cues = [Cue(1.0, 2.0, "Usurper!"), Cue(3.0, 4.0, "Damn it, you fool!"), Cue(5.0, 6.0, "Hello.")]

        def tr(n, text, tag):
            if tag.endswith("_fix"):
                return {1: "سارق العرش!", 2: "تبًّا لك أيها الأحمق!"}.get(n)      # 2 stays unsuitable
            return {1: "مغتصب!", 2: "اللعنة، أيها الأحمق!", 3: "مرحبًا."}[n]

        eng = FakeEngine(translate=tr)
        out = self.run_tr(cues, eng)
        self.assertIn("translate_ar_001_fix", eng.tags())
        fix = [c for c in eng.calls if c["tag"].endswith("_fix")][0]["prompt"]
        self.assertIn("not allowed: مغتصب", fix)
        self.assertNotIn("3|", fix)
        texts = [c.text for c in out]
        self.assertEqual(texts[0], RLE + "سارق العرش!")
        self.assertFalse(any(ROOT_RAPE.search(t) for t in texts))
        self.assertFalse(any(m["tier"] == family.MASK for t in texts for m in family.scan_text(t)), texts)
        self.assertIn("أيها الأحمق", texts[1])                        # masked offline, rest kept
        self.assertEqual(texts[2], RLE + "مرحبًا.")
        qa = util.read_json(self.tmp / "ai" / "translate_ar_qa.json")
        self.assertEqual((qa["fixed_family"], qa["masked_family"]), ([1], [2]))

    def test_unsuitable_glossary_term_dropped(self):
        cues = [Cue(1.0, 2.0, "Hail the Usurper, Adrian!")]
        eng = FakeEngine(glossary=[{"source": "Usurper", "target": "المغتصب"},
                                   {"source": "Adrian", "target": "أدريان"}],
                         translate=lambda n, t, tag: "المجد لأدريان!")
        self.run_tr(cues, eng)
        prompt = eng.batch_calls()[0]["prompt"]
        self.assertIn("Adrian = أدريان", prompt)
        self.assertNotIn("المغتصب", prompt)

    def test_cut_items_skipped(self):
        cues = make_cues(30)                                   # cue i: [3i, 3i+2]
        items = [{"id": "I01", "start": 9.0, "end": 17.0},     # cues 4..6 (n) inside
                 {"id": "I02", "start": 60.0, "end": 64.5}]    # cue 21 [60,62] inside; cue 22 [63,65] straddles
        eng = FakeEngine()
        out = self.run_tr(cues, eng, cut_items=items)
        sent = [n for c in eng.batch_calls() for n, _t in batch_lines(c["prompt"])]
        self.assertEqual(sorted(set(range(1, 31)) - set(sent)), [4, 5, 6, 21])
        self.assertIn("Line number 4.", eng.calls[0]["prompt"])     # the glossary still sees everything
        self.assertEqual(len(out), 26)
        self.assertNotIn(cues[3].start, [c.start for c in out])
        self.assertIn(cues[21].start, [c.start for c in out])       # partly kept cue is translated
        self.assertIn("4 skipped inside removed scenes", self.logs())
        everything_cut = FakeEngine()
        self.assertEqual(translate.translate_srt(cues, "ar", everything_cut, self.progress, None,
                                                 cut_items=[(0.0, 1000.0)]), [])
        self.assertEqual(everything_cut.calls, [])

    def test_resume_from_cache(self):
        cues = make_cues(230)
        eng1 = FakeEngine(glossary=[{"source": "Line", "target": "سطر"}])
        out1 = self.run_tr(cues, eng1)
        files = sorted(p.name for p in (self.tmp / "ai").glob("translate_ar_*.json"))
        self.assertEqual(files, ["translate_ar_001.json", "translate_ar_002.json", "translate_ar_glossary.json",
                                 "translate_ar_qa.json"])
        data = util.read_json(self.tmp / "ai" / "translate_ar_001.json")
        self.assertEqual(data["lines"]["1"]["text"], "ت1: Line number 1.")
        eng2 = FakeEngine()
        out2 = self.run_tr(cues, eng2)
        self.assertEqual(eng2.calls, [])                            # glossary and batches reused
        self.assertEqual(out1, out2)
        (self.tmp / "ai" / "translate_ar_002.json").unlink()        # interrupted run: batch 2 missing
        eng3 = FakeEngine(prefix="T")
        out3 = self.run_tr(cues, eng3)
        self.assertEqual([c["tag"] for c in eng3.calls], ["translate_ar_002"])   # glossary cached
        sent = [n for n, _t in batch_lines(eng3.calls[0]["prompt"])]
        self.assertEqual(sent[0], len(data["lines"]) + 1)
        self.assertEqual(sent[-1], 230)
        self.assertEqual(out3[0], out1[0])
        self.assertTrue(out3[-1].text.endswith("T230: Line number 230."))
        changed = [Cue(c.start, c.end, c.text.replace("Line number 7.", "Changed line.")) for c in cues]
        eng4 = FakeEngine()
        self.run_tr(changed, eng4)                                  # one source line changed
        self.assertEqual([n for c in eng4.batch_calls() for n, _t in batch_lines(c["prompt"])], [7])
        eng5 = FakeEngine()
        self.run_tr(cues, eng5, family_safe=False)                  # other settings: not reused
        self.assertEqual(sum(len(batch_lines(c["prompt"])) for c in eng5.batch_calls()), 230)

    def test_missing_lines_retried_then_omitted(self):
        cues = make_cues(12)

        def tr(n, text, tag):
            if n in (3, 4) and not tag.endswith("_retry"):
                return None                                        # missing in the first answer
            if n == 9:
                return None                                        # never answered
            return f"ت{n}"

        eng = FakeEngine(translate=tr)
        out = self.run_tr(cues, eng)
        retry = [c for c in eng.calls if c["tag"].endswith("_retry")]
        self.assertEqual(len(retry), 2)                            # runs [3,4] and [9]
        self.assertEqual([n for n, _t in batch_lines(retry[0]["prompt"])], [3, 4])
        self.assertIn("(2) Line number 2.", retry[0]["prompt"])     # context of the retried lines
        self.assertIn("=> ت2", retry[0]["prompt"])
        self.assertEqual(len(out), 11)
        self.assertNotIn(cues[8].start, [c.start for c in out])
        self.assertIn("no translation for cue(s) 9", self.logs())
        self.assertEqual(util.read_json(self.tmp / "ai" / "translate_ar_qa.json")["omitted"], [9])
        self.assertEqual(util.read_json(self.tmp / "ai" / "translate_ar_001.json")["missing"], [9])

    def test_untranslated_cues_are_reported(self):
        """Refused and missing cues are exposed on the result (still a list)
        and in the QA file, so the app can warn «تعذّرت ترجمة N سطرًا»; a cue missing twice among
        others is asked once more on its own."""
        cues = make_cues(8)

        def tr(n, text, tag):
            if n == 3:
                return None                                        # never answered
            if n == 6 and not tag.endswith("_one"):
                return None                                        # answered only when asked alone
            if n == 7 and not tag.endswith("_retry"):
                return None                                        # answered on the retry
            return f"ت{n}"

        eng = FakeEngine(translate=tr, refuse=lambda tag, lines: any(n == 5 for n, _t in lines))
        out = self.run_tr(cues, eng)
        self.assertIsInstance(out, list)
        self.assertIsInstance(out, translate.TranslatedCues)
        self.assertEqual(len(out), 6)
        self.assertEqual((out.omitted, out.refused, out.missing, out.dropped), ([3, 5], [5], [3], []))
        self.assertEqual([(u["n"], u["start"], u["end"], u["text"], u["reason"]) for u in out.untranslated],
                         [(3, 6.0, 8.0, "Line number 3.", "missing"), (5, 12.0, 14.0, "Line number 5.", "refused")])
        self.assertEqual(out.stats["omitted"], 2)
        self.assertEqual(out.stats["translated"], 6)
        self.assertIn(cues[5].start, [c.start for c in out])        # cue 6 recovered by the single request
        self.assertTrue(any(t.endswith("_one") for t in eng.tags()))
        qa = util.read_json(self.tmp / "ai" / "translate_ar_qa.json")
        self.assertEqual((qa["omitted"], qa["refused"], qa["missing"]), ([3, 5], [5], [3]))
        self.assertEqual([u["n"] for u in qa["untranslated"]], [3, 5])
        self.assertEqual(out, [c for c in out])                     # compares like a plain list
        self.assertIn("1 refused, 1 missing", self.logs())

    def test_family_dropped_line_is_not_reported_as_untranslated(self):
        cues = [Cue(1.0, 2.0, "Shit!"), Cue(3.0, 4.0, "Hello.")]

        def tr(n, text, tag):
            return {1: "تبًّا!", 2: "مرحبًا."}[n]                      # the fix answer stays unsuitable too

        out = self.run_tr(cues, FakeEngine(translate=tr))
        self.assertEqual([c.text for c in out], [RLE + "مرحبًا."])
        self.assertEqual((out.omitted, out.dropped), ([], [1]))
        self.assertEqual(util.read_json(self.tmp / "ai" / "translate_ar_qa.json")["dropped_family"], [1])

    def test_removals_with_merge_gap_zero(self):
        """The cut plan's removals are passed with merge_gap=0, so a
        line in a short kept gap between two removals is translated (the cut keeps it)."""
        cues = [Cue(100.2, 101.0, "inside the first"), Cue(110.6, 111.8, "in the kept gap"),
                Cue(113.0, 114.0, "inside the second"), Cue(130.0, 131.0, "after")]
        removals = [{"V": 100.0, "R": 110.5, "item_start": 100.0, "item_end": 110.0},
                    {"V": 112.0, "R": 120.0, "item_start": 112.0, "item_end": 119.0}]
        eng = FakeEngine()
        out = self.run_tr(cues, eng, cut_items=removals, merge_gap=0.0)
        self.assertEqual([c.start for c in out], [110.6, 130.0])
        self.assertEqual(out.skipped_cut, 2)
        merged = translate.translate_srt(cues, "ar", FakeEngine(), self.progress, None, cut_items=removals)
        self.assertEqual([c.start for c in merged], [130.0])         # default: merged like report items

    def test_renumbered_answer_mapped_by_order(self):
        cues = make_cues(5)
        calls = []

        def answer(tag, **kw):
            calls.append(tag)
            if kw["schema"] is schemas.GLOSSARY:
                return {"terms": []}
            lines = batch_lines(kw["prompt"])
            return {"lines": [{"n": k + 100, "text": f"ت{n}"} for k, (n, _t) in enumerate(lines)]}

        out = self.run_tr(cues, MockEngine(responses=answer))
        self.assertEqual([c.text for c in out], [RLE + f"ت{n}" for n in range(1, 6)])
        self.assertIn("mapped by order", self.logs())

    def test_refusal_splits_batch(self):
        cues = make_cues(40, text=lambda i: "POISON line." if i == 17 else f"Line {i + 1}.")
        eng = FakeEngine(refuse=lambda tag, lines: any("POISON" in t for _n, t in lines))
        out = self.run_tr(cues, eng)
        self.assertEqual(len(out), 39)
        self.assertNotIn(cues[17].start, [c.start for c in out])
        self.assertTrue(any(re.fullmatch(r"translate_ar_001[ab]+", t) for t in eng.tags()))
        self.assertIn("refused", self.logs())
        refused_sizes = [len(batch_lines(c["prompt"])) for c in eng.batch_calls()
                         if "POISON" in c["prompt"].split("Lines to translate")[1]]
        self.assertEqual(min(refused_sizes), 1)                    # split down to the one bad line
        self.assertLessEqual(len(eng.batch_calls()), 1 + translate.SPLIT_BUDGET)
        # a batch that is refused everywhere stops splitting when the budget is used up
        everything = FakeEngine(refuse=lambda tag, lines: True)
        self.assertEqual(translate.translate_srt(make_cues(120), "ar", everything, self.progress, None), [])
        self.assertLessEqual(len(everything.batch_calls()), 1 + translate.SPLIT_BUDGET + 4)

    def test_parallel_chains(self):
        cues = make_cues(460)
        eng = FakeEngine(max_parallel=3)
        out = self.run_tr(cues, eng)
        self.assertEqual(len(out), 460)
        self.assertEqual(len(eng.batch_calls()), 4)                # chains [1, 2], [3], [4]
        self.assertIn("up to 3 in parallel", self.logs())
        by_tag = {c["tag"]: c["prompt"] for c in eng.batch_calls()}
        self.assertIn("=> ت", by_tag["translate_ar_002"])         # same chain as batch 1: target context
        for tag in ("translate_ar_003", "translate_ar_004"):
            self.assertIn("Context", by_tag[tag])                  # chain start: at least the source lines
        self.assertEqual([c.text for c in out], [RLE + f"ت{i + 1}: Line number {i + 1}." for i in range(460)])

    def test_qa_warnings_logged(self):
        cues = [Cue(1.0, 1.5, "Hi."), Cue(2.0, 6.0, "- One\n- Two\n- Three")]
        long_word = "س" * 50
        eng = FakeEngine(translate=lambda n, t, tag: {1: "مرحبًا يا صديقي العزيز، كيف حالك اليوم؟ أتمنى أن تكون بخير",
                                                        2: f"- واحد / - اثنان / - {long_word}"}[n])
        self.run_tr(cues, eng)
        logs = self.logs()
        self.assertRegex(logs, r"translate QA: cue 1: [\d.]+ characters/second")
        self.assertIn("translate QA: cue 2: 3 lines", logs)
        self.assertIn("translate QA: cue 2: line of 52 characters", logs)
        qa = util.read_json(self.tmp / "ai" / "translate_ar_qa.json")
        self.assertEqual({w["kind"] for w in qa["warnings"]}, {"cps", "lines", "length"})

    def test_cancel_and_no_engine(self):
        p = util.NullProgress()
        p.cancel()
        with self.assertRaises(util.Cancelled):
            translate.translate_srt(make_cues(5), "ar", FakeEngine(), p, self.tmp)
        with self.assertRaises(NotConfigured) as ctx:
            translate.translate_srt(make_cues(5), "ar", None, self.progress, self.tmp)
        self.assertRegex(ctx.exception.message_ar, r"[\u0600-\u06FF]")

    def test_mock_engine(self):
        cues = make_cues(8)
        seen = []

        def answer(tag, system, prompt, images, schema):
            seen.append(tag)
            if schema is schemas.GLOSSARY:
                return {"terms": [{"source": "Line", "target": "سطر"}]}
            return {"lines": [{"n": n, "text": f"سطر رقم {n}"} for n, _t in batch_lines(prompt)]}

        eng = MockEngine(responses=answer, ai_log_dir=self.tmp / "ai")
        out = self.run_tr(cues, eng)
        self.assertEqual(seen, ["translate_ar_glossary", "translate_ar_001"])
        self.assertEqual(out[7].text, RLE + "سطر رقم 8")
        self.assertTrue(any(p.name.endswith("_translate_ar_001.json") for p in (self.tmp / "ai").iterdir()))
        # without canned answers the mock returns empty lists: nothing is translated, nothing crashes
        empty = translate.translate_srt(cues, "fr", MockEngine(), self.progress, self.tmp / "empty")
        self.assertEqual(empty, [])


# ============================================================================ family prefilter / masking

class PrefilterTests(unittest.TestCase):
    def tiers(self, text):
        return [(m["term"], m["tier"]) for m in family.scan_text(text)]

    def test_english_word_boundaries(self):
        clean = ["What a class act.", "Pass the glass, please.", "We must assess the mass.", "Scunthorpe",
                 "The shell is on the hill.", "Hello, Hellen.", "A cocktail in the cockpit.", "The peacock.",
                 "Charles Dickens", "My therapist eats grapes.", "Essex and Sussex", "the assassin's bass",
                 "a sextant", "scrap metal", "Shiitake", "the button", "assume", "Cassandra", "titanic",
                 "analysis", "he passed the classes"]
        for text in clean:
            with self.subTest(text=text):
                self.assertEqual(self.tiers(text), [])
        hits = {"Fuck me!": "Fuck me", "He is fucking infected!": "fucking", "Oh, shit!": "shit",
                "Bullshit.": "Bullshit", "You son of a bitch!": "son of a bitch", "Kiss my ass.": "ass",
                "What the hell?": "the hell", "You are a whore master, Victor.": "whore", "a eunuch": "eunuch",
                "f*ck off": "f*ck", "motherfucker": "motherfucker", "Goddammit!": "Goddammit",
                "fuckin' hell": "fuckin'", "They raped her": "raped", "Sexy.": "Sexy"}
        for text, term in hits.items():
            with self.subTest(text=text):
                got = [m for m in family.scan_text(text) if m["tier"] == family.MASK]
                self.assertEqual([m["term"] for m in got][:1], [term])

    def test_context_sensitive_terms(self):
        self.assertEqual(self.tiers("This is the hell we live in."), [("hell", "review")])
        self.assertEqual(family.mask_text("This is the hell we live in."), "This is the hell we live in.")
        self.assertEqual(self.tiers("What the hell?"), [("the hell", "mask")])
        self.assertEqual(family.mask_text("Get the hell out of here!"), "Get out of here!")
        self.assertEqual(family.mask_text("What in the hell were you thinking?"), "What were you thinking?")
        self.assertEqual(family.mask_text("Who the fuck are you?"), "Who are you?")
        self.assertEqual(family.mask_text("What the fuck is that?"), "What is that?")
        self.assertEqual(family.mask_text("Shut the fuck up!"), "Shut up!")
        self.assertEqual(family.mask_text("Go to hell!"), "")
        # «اللعنة» is a curse word only as an exclamation
        self.assertEqual(self.tiers("\u202b- اللعنة!\u202c"), [("اللعنة", "mask")])
        self.assertEqual(self.tiers("اللعنة يا رجل"), [("اللعنة", "mask")])
        self.assertEqual(self.tiers("علينا رفع اللعنة عن القرية"), [("اللعنة", "review")])
        self.assertEqual(self.tiers("السفينة الملعونة"), [("الملعونة", "review")])
        self.assertEqual(family.mask_text("علينا رفع اللعنة عن القرية"), "علينا رفع اللعنة عن القرية")

    def test_word_lists_follow_the_language(self):
        swedish = "Jag är bara slut efter trapporna, klockan sex."
        self.assertEqual(family.scan_text(swedish, "swe"), [])                  # slut = finished, sex = six
        self.assertEqual([m["term"] for m in family.scan_text(swedish)], ["slut", "sex"])   # unknown language
        self.assertEqual(family.scan_text("Er ist dick und kiss mich", "ger"), [])
        danish = [(m["term"], m["tier"]) for m in family.scan_text("Han er fucking inficeret! Shit!", "dan")]
        self.assertEqual(danish, [("fucking", "mask"), ("Shit", "mask")])     # English loanwords
        self.assertEqual(family.scan_text("این جنس خوب است", "per"), [])        # Persian: no Arabic list
        self.assertEqual(len(family.scan_text("این جنس خوب است")), 1)
        self.assertEqual([m["term"] for m in family.scan_text("لقد قال fucking تباً", "ara")], ["fucking", "تباً"])
        self.assertEqual(family.scan_text("تباً", "eng"), [])
        self.assertEqual(family.mask_text("Jag är slut.", lang="swe"), "Jag är slut.")

    def test_review_tier_and_names(self):
        self.assertEqual(self.tiers("Then kiss me."), [("kiss", "review")])
        self.assertEqual(self.tiers("The traffic downtown was hell today."), [("hell", "review")])
        self.assertEqual(self.tiers("He kept two mistresses in town."), [("mistresses", "review")])
        self.assertEqual(self.tiers("It bit her in the breast?"), [("breast", "review")])
        self.assertEqual(self.tiers("Tell Dick to come."), [("Dick", "review")])          # probably a name
        self.assertEqual(self.tiers("Dick! Get over here."), [("Dick", "mask")])
        self.assertEqual(self.tiers("Don't be a dick."), [("dick", "mask")])

    def test_arabic_with_and_without_diacritics(self):
        for text in ("تباً!", "تبًّا!", "تبـاً!", "تبا!", "فتباً لك", "تبًا لكم"):
            with self.subTest(text=text):
                got = family.scan_text(text)
                self.assertEqual([m["tier"] for m in got], [family.MASK])
        for text in ("مغتصب!", "مُغتصِب العرش", "اغتصبها", "يغتصبون", "والاغتصاب", "اغتصابها", "مغتصبة",
                     "اللعنة!", "اللعنة عليك",
                     "عليك اللعنة", "يا ابن الكلب", "أيتها العاهرة", "عاهرتك", "ابن العاهرة", "سحقاً",
                     "هذا الشيء اللعين", "لعينة", "مارس الجنس", "يضاجعها", "عشيقته", "زانية", "خصيّ",
                     "ثدييها", "مؤخرتك", "عارية"):
            with self.subTest(text=text):
                tiers = [m["tier"] for m in family.scan_text(text)]
                self.assertIn(family.MASK, tiers, text)
        for text in ("قبلة", "الجنسية", "لعنة الفراعنة", "الجحيم", "قضيب حديدي", "مؤخرة السفينة", "أيها الوغد",
                     "الغاصب", "ملعونة"):
            with self.subTest(text=text):
                tiers = [m["tier"] for m in family.scan_text(text)]
                self.assertEqual(tiers, [family.REVIEW], text)
        for text in ("قبله بيوم", "الزناد", "عكس ذلك", "نيك فيوري", "كسرة خبز", "تبادل", "الخصم", "يا إلهي",
                     "مضجع", "عرين الأسد", "قواعد", "الأخت", "غصبًا عنك"):
            with self.subTest(text=text):
                self.assertEqual(family.scan_text(text), [], text)
        m = family.scan_text("\u202bهل لي أن... تبًّا!\u202c")[0]
        self.assertEqual(m["term"], "تبًّا")                       # original span incl. harakat

    def test_arabic_proclitics_do_not_make_innocent_words_unsuitable(self):
        """«فزنا» (we won), «وزنًا/وزني/وزنت» (weight), «كتبًا» (books), «للعين» (to the eye)
        are not «زنا» / «تبًّا» / «اللعين» with a one-letter proclitic."""
        for text in ("فزنا", "لقد فزنا!", "فزنا بالمباراة", "وزنًا", "لقد خسرت وزنًا كثيرًا", "وزني", "زاد وزني",
                     "وزنت نفسي اليوم", "كتبًا", "كتبا", "وكتبا", "قرأت كتبًا كثيرة", "كتبا رسالة معًا", "للعين",
                     "هذا غير مرئي للعين المجردة"):
            with self.subTest(text=text):
                self.assertEqual(family.scan_text(text, "ara"), [], text)
                self.assertEqual(family.mask_text(text, lang="ar"), text)
        for text in ("يزنون", "التجار يزنون الذهب", "تزني"):                     # also "weigh": context decides
            with self.subTest(text=text):
                self.assertEqual([m["tier"] for m in family.scan_text(text, "ara")], [family.REVIEW])
                self.assertEqual(family.mask_text(text, lang="ar"), text)
        for text in ("الزنا", "بالزنا", "والزنى", "زنى", "للزنا", "يزني", "زنت", "زنيت", "ابن الزنا", "الزانية", "زناة",
                     "تبًا لك", "فتبًا لكم", "تبًّا!", "اللعين", "واللعين", "باللعين", "لعينة", "هذا الشيء اللعين"):
            with self.subTest(text=text):
                self.assertIn(family.MASK, [m["tier"] for m in family.scan_text(text, "ara")], text)
        out, changes = family.family_clean([Cue(1.0, 2.0, "لقد فزنا!"), Cue(3.0, 4.0, "قرأت كتبًا كثيرة"),
                                            Cue(5.0, 6.0, "تبًّا لك!")], "ar", None, util.NullProgress(), None)
        self.assertEqual([c.text for c in out], ["لقد فزنا!", "قرأت كتبًا كثيرة"])
        self.assertEqual([c["n"] for c in changes], [3])

    def test_to_hell_with_the_article(self):
        """«إلى الجحيم» (the usual form, with the article) is mask tier like «للجحيم»."""
        for text in ("إلى الجحيم!", "إلى الجحيم مع روما", "للجحيم", "اذهب إلى الجحيم", "فلنذهب إلى الجحيم"):
            with self.subTest(text=text):
                self.assertIn(family.MASK, [m["tier"] for m in family.scan_text(text, "ara")])
        self.assertEqual(family.mask_text("إلى الجحيم!", lang="ar"), "")
        self.assertEqual(family.mask_text("إلى الجحيم مع روما", lang="ar"), "مع روما")
        self.assertEqual([m["tier"] for m in family.scan_text("الجحيم", "ara")], [family.REVIEW])   # alone: context
        self.assertEqual([m["tier"] for m in family.scan_text("نار الجحيم", "ara")], [family.REVIEW])

    def test_mask_text(self):
        cases = {
            "He is fucking infected!": "He is infected!",
            "Oh, shit!": "Oh!",
            "Shit!": "",
            "Shit. I can't get it.": "I can't get it.",
            "What the hell is that?": "What is that?",
            "Hell no!": "No!",
            "Fuck me!": "",
            "than that bitch of a neighbour": "than that … of a neighbour",
            "laughed like a whore...": "laughed like a …",
            "out of this shit hole": "out of this hole",
            "That's damn good.": "That's good.",
            "Damn you!": "",
            "Damn, that's good.": "That's good.",
            "-Oh, no!\n-Oh, shit!": "-Oh, no!\n-Oh!",
            "- Fuck me!\n- [MIST HISSES]": "[MIST HISSES]",
            "<i>Shit!</i>": "",
            "You son of a bitch!": "You …!",
            "Then kiss me.": "Then kiss me.",                       # review tier: unchanged offline
            "\u202bهل لي أن... تباً!\u202c": "\u202bهل لي أن…!\u202c",
            "\u202b-تراجع\n- تباً، لا أستطيع السحب\u202c": "\u202b-تراجع\n- لا أستطيع السحب\u202c",
            "\u202b-لا!\n- تباً!\u202c": "\u202bلا!",
            "هذا الشيء اللعين": "هذا الشيء",
            "أيها اللعين!": "أيها …!",
            "اللعنة، لقد فاتني القطار": "لقد فاتني القطار",
            "سارق العرش!": "سارق العرش!",
        }
        for text, want in cases.items():
            with self.subTest(text=text):
                self.assertEqual(family.mask_text(text), want)

    def test_prompt_line_roundtrip(self):
        prefix, line = family.prompt_line("{\\an8}\u202b<i>first line</i>\n\u202bsecond  line\u202c")
        self.assertEqual((prefix, line), ("{\\an8}", "<i>first line</i> / second line"))
        self.assertEqual(family.text_from_prompt("a / b\nc"), "a\nb\nc")
        self.assertEqual(family.text_from_prompt("24/7 and/or </i>"), "24/7 and/or </i>")


# ============================================================================ family_clean

class FamilyCleanTests(Tmp):
    def cues(self):
        return [Cue(1.0, 2.0, "Hello there."),                       # 1
                Cue(3.0, 4.0, "He is fucking infected!"),           # 2  mask
                Cue(5.0, 6.0, "Stay back."),                        # 3
                Cue(7.0, 8.0, "Shit!"),                             # 4  mask
                Cue(9.0, 10.0, "Fine."),                            # 5
                Cue(11.0, 12.0, "Then kiss me."),                   # 6  review
                Cue(13.0, 14.0, "Good night."),                     # 7
                Cue(15.0, 16.0, "Tell Dick I said hi."),            # 8  review (name)
                Cue(17.0, 18.0, "Bye.")]                            # 9

    def test_offline_masking(self):
        cues = self.cues()
        out, changes = family.family_clean(cues, "en", None, self.progress, self.tmp)
        self.assertEqual([c.text for c in out], ["Hello there.", "He is infected!", "Stay back.", "Fine.",
                                                 "Then kiss me.", "Good night.", "Tell Dick I said hi.", "Bye."])
        self.assertEqual([(c["n"], c["action"], c["source"]) for c in changes],
                         [(2, "mask", "offline"), (4, "drop", "offline")])
        self.assertEqual(changes[0]["before"], "He is fucking infected!")
        self.assertEqual(changes[0]["after"], "He is infected!")
        self.assertEqual(changes[1]["after"], "")
        self.assertEqual((changes[1]["start"], changes[1]["end"]), (7.0, 8.0))
        self.assertIs(out[0], cues[0])
        self.assertFalse((self.tmp / "ai").exists())                 # nothing cached offline

    def test_ai_only_suspects_with_neighbours(self):
        def fam(prompt, tag):
            res = []
            for n, text in marked_lines(prompt):
                if n == 2:
                    res.append({"n": n, "action": "rewrite", "text": "He is infected!"})
                elif n == 4:
                    res.append({"n": n, "action": "drop", "text": ""})
                elif n == 6:
                    res.append({"n": n, "action": "rewrite", "text": "Then hug me."})
                else:
                    res.append({"n": n, "action": "keep", "text": text})
            return res

        eng = FakeEngine(family=fam)
        out, changes = family.family_clean(self.cues(), "en", eng, self.progress, self.tmp)
        self.assertEqual(len(eng.calls), 1)
        call = eng.calls[0]
        self.assertEqual(call["tag"], "family_en_001")
        self.assertIs(call["schema"], schemas.FAMILY_BATCH)
        self.assertEqual([n for n, _t in marked_lines(call["prompt"])], [2, 4, 6, 8])
        sent = [int(m.group(1)) for m in re.finditer(r"^[* ] (\d+)\|", call["prompt"], re.M)]
        self.assertEqual(sent, list(range(1, 10)))                  # suspects + one neighbour each side
        self.assertIn("2: fucking", call["prompt"])                 # flagged-word hints
        self.assertIn("سارق العرش", call["system"])
        self.assertIn("English", call["system"])
        self.assertEqual([c.text for c in out], ["Hello there.", "He is infected!", "Stay back.", "Fine.",
                                                 "Then hug me.", "Good night.", "Tell Dick I said hi.", "Bye."])
        self.assertEqual([(c["n"], c["action"], c["source"]) for c in changes],
                         [(2, "rewrite", "ai"), (4, "drop", "ai"), (6, "rewrite", "ai")])
        # resume: the decisions are cached per request
        self.assertTrue((self.tmp / "ai" / "family_en_001.json").is_file())
        eng2 = FakeEngine()
        out2, changes2 = family.family_clean(self.cues(), "en", eng2, self.progress, self.tmp)
        self.assertEqual(eng2.calls, [])
        self.assertEqual((out2, changes2), (out, changes))

    def test_neighbour_gaps_and_batches(self):
        cues = make_cues(60, text=lambda i: "Oh, shit!" if i in (5, 40) else f"Line {i + 1}.")
        eng = FakeEngine()
        family.family_clean(cues, "en", eng, self.progress, self.tmp, batch_suspects=1)
        self.assertEqual(eng.tags(), ["family_en_001", "family_en_002"])
        p1 = eng.calls[0]["prompt"]
        self.assertEqual([int(m.group(1)) for m in re.finditer(r"^[* ] (\d+)\|", p1, re.M)], [5, 6, 7])

    def test_arabic_rewrite_keeps_rtl_and_safety_net(self):
        cues = [Cue(1.0, 2.0, "\u202bهل لي أن... تباً!\u202c"), Cue(3.0, 4.0, "\u202bمرحبًا\u202c"), Cue(5.0, 6.0, "\u202bيا ابن الكلب!\u202c"),
                Cue(7.0, 8.0, "\u202bمُغتصِب العرش!\u202c")]

        def fam(prompt, tag):
            answers = {1: ("rewrite", "هل لي أن... يا للهول!"), 3: ("rewrite", "تبًّا لك أيها الحقير!"),
                       4: ("rewrite", "سارق العرش!")}
            return [{"n": n, "action": answers[n][0], "text": answers[n][1]} for n, _t in marked_lines(prompt)]

        eng = FakeEngine(family=fam)
        out, changes = family.family_clean(cues, "ar", eng, self.progress, self.tmp)
        self.assertEqual(eng.tags(), ["family_ar_001"])
        self.assertEqual(out[0].text, RLE + "هل لي أن... يا للهول!")
        self.assertEqual(out[1].text, "\u202bمرحبًا\u202c")
        self.assertNotIn("تب", out[2].text)                          # the rewrite still cursed: masked
        self.assertIn("أيها الحقير", out[2].text)
        self.assertEqual(out[3].text, RLE + "سارق العرش!")
        self.assertEqual([c["action"] for c in changes], ["rewrite", "rewrite", "rewrite"])

    def test_refusal_and_missing_answers_fall_back_to_masking(self):
        def refuse(prompt, tag):
            raise RefusalError(detail="fake refusal")

        eng = FakeEngine(family=refuse)
        out, changes = family.family_clean(self.cues(), "en", eng, self.progress, self.tmp)
        self.assertIn("He is infected!", [c.text for c in out])
        self.assertEqual([c["source"] for c in changes], ["offline", "offline"])
        self.assertIn("refused", self.logs())
        silent = FakeEngine(family=lambda prompt, tag: [])         # answers nothing
        out2, changes2 = family.family_clean(self.cues(), "en", silent, self.progress, self.tmp / "s")
        self.assertEqual([c["action"] for c in changes2], ["mask", "drop"])
        self.assertIn("they are masked offline", self.logs())

    def test_language_without_word_list_is_fully_reviewed(self):
        cues = make_cues(150, text=lambda i: "Merde, il est infecté !" if i == 3 else f"Ligne {i + 1}, c'est la vie.")

        def fam(prompt, tag):
            return [{"n": 4, "action": "rewrite", "text": "Zut, il est infecté !"}] if "4|" in prompt else []

        eng = FakeEngine(family=fam)
        out, changes = family.family_clean(cues, "fr", eng, self.progress, self.tmp)
        self.assertEqual(eng.tags(), ["family_fr_001", "family_fr_002"])
        self.assertEqual(sum(len(marked_lines(c["prompt"])) for c in eng.calls), 150)
        self.assertIn("ONLY for the lines", eng.calls[0]["prompt"])
        self.assertIn("French", eng.calls[0]["system"])
        self.assertEqual([(c["n"], c["action"]) for c in changes], [(4, "rewrite")])
        self.assertEqual(out[3].text, "Zut, il est infecté !")
        self.assertIn("no word list for fre", self.logs())

    def test_language_tag_in_another_script_is_corrected(self):
        """A track or file tagged with a language whose script contradicts the text (Arabic text tagged
        Danish, English text tagged Arabic) is cleaned with the word list of the text's language."""
        arabic = [Cue(1.0, 2.0, "تبًا لك أيها اللعين، لقد تأخرنا كثيرًا"), Cue(3.0, 4.0, "يا ابن العاهرة، أين كنت؟"),
                  Cue(5.0, 6.0, "علينا أن نذهب الآن إلى المدينة قبل الغروب")]
        out, changes = family.family_clean(arabic, "da", None, self.progress, None)
        self.assertEqual(len(changes), 2)
        self.assertIn("language ara", self.logs())
        english = [Cue(1.0, 2.0, "Damn it, get the hell out of here and you know it!"),
                   Cue(3.0, 4.0, "You stupid ass, this is what we do in the city."), Cue(5.0, 6.0, "The rape scene.")]
        out, changes = family.family_clean(english, "ara", None, self.progress, None)
        self.assertEqual(len(changes), 3)
        out, changes = family.family_clean(english, "nor", None, self.progress, None)   # same script: as given
        self.assertEqual(len(changes), 0)

    def test_language_guess_and_cancel(self):
        cues = [Cue(1.0, 2.0, "He is fucking infected and you know it, my friend, so stay back from the door.")] * 3
        out, changes = family.family_clean(cues, None, None, self.progress, None)
        self.assertEqual(len(changes), 3)
        self.assertIn("language eng", self.logs())
        p = util.NullProgress()
        p.cancel()
        with self.assertRaises(util.Cancelled):
            family.family_clean(self.cues(), "en", FakeEngine(), p, self.tmp)


# ============================================================================ through the CLI engine

FAKE_CLI = Path(__file__).resolve().parent / "fixtures" / "fake_claude.py"


@unittest.skipUnless(FAKE_CLI.is_file(), "fake Claude CLI fixture missing")
class CliTransportTests(Tmp):
    """The real ClaudeCliEngine with the fake CLI: prompts with Arabic, quotes and tags travel intact."""

    def setUp(self):
        super().setUp()
        self.env = {k: os.environ.get(k) for k in ("FAKE_CLAUDE_RECORD", "FAKE_CLAUDE_RESPONSE", "FAKE_CLAUDE_MODE")}
        os.environ["FAKE_CLAUDE_RECORD"] = str(self.tmp / "record.jsonl")
        os.environ.pop("FAKE_CLAUDE_MODE", None)

    def tearDown(self):
        for k, v in self.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        super().tearDown()

    def engine(self, answer):
        import json
        import sys
        from familyfilter.ai.engine import ClaudeCliEngine
        (self.tmp / "answer.json").write_text(json.dumps(answer, ensure_ascii=False), encoding="utf-8")
        os.environ["FAKE_CLAUDE_RESPONSE"] = "@" + str(self.tmp / "answer.json")
        return ClaudeCliEngine({"engine": "claude_cli", "model_cli": "opus", "effort": "high", "parallel_requests": 2},
                               ai_log_dir=self.tmp / "ai", cli=[sys.executable, str(FAKE_CLI)])

    def records(self) -> list[dict]:
        import json
        return [json.loads(x) for x in (self.tmp / "record.jsonl").read_text(encoding="utf-8").splitlines()]

    def test_translate_via_cli(self):
        cues = [Cue(1.0, 2.0, "Usurper!"), Cue(3.0, 5.0, "<i>Hello</i>\nyou \"two\"")]
        eng = self.engine({"lines": [{"n": 1, "text": "سارق العرش!"}, {"n": 2, "text": "<i>مرحبًا</i> / بكما «أنتما»"}]})
        out = translate.translate_srt(cues, "ar", eng, self.progress, self.tmp)
        self.assertEqual([c.text for c in out], [RLE + "سارق العرش!", RLE + "<i>مرحبًا</i> بكما «أنتما»"])
        recs = self.records()
        batch = [r for r in recs if "1|Usurper!" in r["stdin"]]
        self.assertEqual(len(batch), 1)
        argv = batch[0]["argv"]
        system = argv[argv.index("--system-prompt") + 1]
        self.assertIn("«سارق العرش!»", system)
        self.assertIn("<i>...</i>", system)
        self.assertIn('2|<i>Hello</i> / you "two"', batch[0]["stdin"])
        self.assertIn("glossary", self.logs())             # the canned answer does not fit GLOSSARY: skipped
        self.assertGreater(eng.costs()["requests"], 0)

    def test_family_clean_via_cli(self):
        cues = [Cue(1.0, 2.0, "Hello."), Cue(3.0, 4.0, "He is fucking infected!"), Cue(5.0, 6.0, "Bye.")]
        eng = self.engine({"lines": [{"n": 2, "action": "rewrite", "text": "He is infected!"}]})
        out, changes = family.family_clean(cues, "en", eng, self.progress, self.tmp)
        self.assertEqual([c.text for c in out], ["Hello.", "He is infected!", "Bye."])
        self.assertEqual([(c["n"], c["action"], c["source"]) for c in changes], [(2, "rewrite", "ai")])
        rec = self.records()[0]
        self.assertIn("* 2|He is fucking infected!", rec["stdin"])
        self.assertIn("«سارق العرش»", rec["argv"][rec["argv"].index("--system-prompt") + 1])


# ============================================================================ real files (read-only)

@unittest.skipUnless(REAL_MP4.is_file(), f"real test file not available: {REAL_MP4}")
class RealTracksTests(unittest.TestCase):
    """English, English SDH and Arabic mov_text tracks of the 4K DV MP4 excerpt."""

    @classmethod
    def setUpClass(cls):
        if not HAVE_FF:
            raise unittest.SkipTest("ffmpeg/ffprobe not found")
        from familyfilter.media import probe as media_probe
        from familyfilter.subs import tracks
        cls.tmp = Path(tempfile.mkdtemp(prefix="translate_real_"))
        cls.probe = media_probe.probe(REAL_MP4)
        cls.extracted = tracks.extract_tracks(REAL_MP4, cls.probe, cls.tmp / "subs", util.NullProgress())
        subs = {s["index"]: s for s in cls.probe["subtitles"]}

        def first(lang, sdh=False):
            for idx in sorted(cls.extracted):
                s = subs[idx]
                if s["language"] == lang and bool(s["hearing_impaired"]) == sdh and srt.read_srt(cls.extracted[idx]):
                    return srt.read_srt(cls.extracted[idx])
            raise unittest.SkipTest(f"no {lang} track")

        cls.eng = first("eng")
        cls.sdh = first("eng", True)
        cls.ara = first("ara")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_english_prefilter_hits(self):
        for cues in (self.eng, self.sdh):
            found = family.find_suspects(cues, "eng")
            strong = {cues[i].text for i, ms in found.items() if any(m["tier"] == family.MASK for m in ms)}
            self.assertGreaterEqual(len(strong), 4)
            joined = " | ".join(strong)
            for word in ("Fuck me", "fucking infected", "Shit. I can't get it", "Oh, shit"):
                self.assertIn(word, joined)
            review = {m["term"].lower() for ms in found.values() for m in ms if m["tier"] == family.REVIEW}
            self.assertIn("freakin'", review)

    def test_all_tracks_only_true_hits(self):
        """Every one of the 42 tracks with its own language: only real English loanwords outside en/ar."""
        subs = {s["index"]: s for s in self.probe["subtitles"]}
        strong_by_lang: dict[str, set] = {}
        for idx, path in self.extracted.items():
            lang = subs[idx]["language"]
            for ms in family.find_suspects(srt.read_srt(path), lang).values():
                for m in ms:
                    if m["tier"] == family.MASK:
                        strong_by_lang.setdefault(lang, set()).add(m["term"].lower())
        others = {lang: terms for lang, terms in strong_by_lang.items() if lang not in ("eng", "ara")}
        self.assertNotIn("swe", others)                                 # "slut" = finished in Swedish
        self.assertEqual(others.get("dan"), {"fuck", "fucking", "shit"})
        self.assertTrue(set().union(*others.values()) <= {"fuck", "fucking", "shit"}, others)

    def test_arabic_prefilter_hits(self):
        found = family.find_suspects(self.ara, "ara")
        self.assertGreaterEqual(len(found), 3)
        self.assertTrue(all(any(m["tier"] == family.MASK and "تب" in m["term"] for m in ms) for ms in found.values()))
        self.assertFalse(any("إلهي" in m["term"] for ms in found.values() for m in ms))   # «يا إلهي» is fine

    def test_offline_cleaning_of_real_tracks(self):
        for cues, lang in ((self.eng, "en"), (self.sdh, "en"), (self.ara, "ar")):
            with self.subTest(lang=lang, n=len(cues)):
                out, changes = family.family_clean(cues, lang, None, util.NullProgress(), None)
                self.assertGreaterEqual(len(changes), 3)
                self.assertEqual(len(out), len(cues) - sum(1 for c in changes if c["action"] == "drop"))
                left = [m for c in out for m in family.scan_text(c.text) if m["tier"] == family.MASK]
                self.assertEqual(left, [])
        out, _changes = family.family_clean(self.eng, "en", None, util.NullProgress(), None)
        self.assertIn("He is infected!", [c.text for c in out])
        out_ar, _c = family.family_clean(self.ara, "ar", None, util.NullProgress(), None)
        self.assertTrue(all(c.text.startswith(RLE) for c in out_ar))     # RTL marks survive

    def test_translate_real_english_track(self):
        tmp = self.tmp / "job"
        eng = FakeEngine(translate=lambda n, text, tag: f"سطر {n}" + (" / ثانٍ" if " / " in text else ""))
        out = translate.translate_srt(self.eng, "ar", eng, util.NullProgress(), tmp,
                                      cut_items=[{"start": 22.0, "end": 31.0}])
        sent = {n for c in eng.batch_calls() for n, _t in batch_lines(c["prompt"])}
        inside = {i + 1 for i, c in enumerate(self.eng) if c.start >= 22.0 - 0.05 and c.end <= 31.0 + 0.05}
        self.assertTrue(inside)
        self.assertFalse(sent & inside)
        self.assertEqual(len(out), len(self.eng) - len(inside))
        self.assertTrue(all(line.startswith(RLE) for c in out for line in c.text.split("\n")))
        srt.write_srt(tmp / "ar.srt", out, rtl=True)
        back = srt.read_srt(tmp / "ar.srt")
        self.assertEqual([c.text for c in back], [c.text for c in out])   # idempotent RTL marks


@unittest.skipUnless(LONG_MOVIE_SRT.is_file(), f"reference sidecar SRT not available: {LONG_MOVIE_SRT}")
class LongMovieSubtitleTests(unittest.TestCase):
    def test_prefilter_and_offline_cleaning(self):
        cues = srt.read_srt(LONG_MOVIE_SRT)
        self.assertGreater(len(cues), 1000)
        found = family.find_suspects(cues, "en")
        terms = {m["term"].lower() for ms in found.values() for m in ms}
        for word in ("whore", "bitch", "eunuch", "shit", "kiss", "mistresses", "breast", "pleasured"):
            self.assertIn(word, terms)
        self.assertLess(len(found), 60)                                  # a prefilter, not everything
        out, changes = family.family_clean(cues, "en", None, util.NullProgress(), None)
        text = "\n".join(c.text for c in out)
        for word in ("whore", "bitch", "eunuch", "shit"):
            self.assertNotIn(word, text.lower())
        self.assertIn("Kiss?", text)                                      # review tier untouched offline
        self.assertTrue(all(c["action"] in ("mask", "drop") for c in changes))


if __name__ == "__main__":
    unittest.main()
