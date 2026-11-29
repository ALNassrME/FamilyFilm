"""Tests of the AI core: schemas, prompts, answer interpreters, the three engines and the report model.

Run from the program root:  .venv/Scripts/python.exe -m unittest tests.test_ai -v

The Claude API is replaced by a fake client (and, for a few tests of the real SDK classes, by a tiny
Messages API on 127.0.0.1 - nothing leaves the machine) and the Claude Code CLI by
tests/fixtures/fake_claude.py (directly and through fake_claude.cmd; it can replay the real 2.1.330
results of tests/fixtures/cli_2_1_330), so no network access or login is needed.

Isolation (DESIGN §10): APPDATA and LOCALAPPDATA point at a temporary folder for the whole module.
"""
from __future__ import annotations

import base64
import concurrent.futures
import hashlib
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from familyfilter import util  # noqa: E402
from familyfilter.ai import engine, prompts, schemas  # noqa: E402
from familyfilter.review import report  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures"
FAKE_PY = FIXTURES / "fake_claude.py"
FAKE_CMD = FIXTURES / "fake_claude.cmd"
CLI_RESULTS = FIXTURES / "cli_2_1_330"

_SAVED_ENV: dict = {}
_HOME: Path | None = None


def setUpModule():
    global _HOME
    _HOME = Path(tempfile.mkdtemp(prefix="ff_ai_home_"))
    for key in ("APPDATA", "LOCALAPPDATA"):
        _SAVED_ENV[key] = os.environ.get(key)
        os.environ[key] = str(_HOME / key)


def tearDownModule():
    for key, value in _SAVED_ENV.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    if _HOME is not None:
        shutil.rmtree(_HOME, ignore_errors=True)

try:
    import anthropic  # noqa: F401
    HAVE_SDK = True
except ImportError:  # pragma: no cover - the venv has it
    HAVE_SDK = False

JPEG = b"\xff\xd8\xff\xe0" + bytes(range(256)) * 4
PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(200))

SHEET_ANSWER = {"findings": [{"first_label": "00:00:12.304", "last_label": "00:00:16.224", "category": "kissing",
                              "severity": "moderate", "what_ar": "قبلة بين رجل وامرأة", "confidence": 0.8,
                              "needs_closer_look": False}],
                "sheet_notes_ar": "مشهد في مختبر"}


def sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


class TempDirCase(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="ff_ai_test_")
        self.tmp = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def image(self, name: str, data: bytes = JPEG) -> Path:
        p = self.tmp / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return p


# ============================================================================= schemas

ALLOWED_KEYWORDS = {"type", "properties", "required", "additionalProperties", "items", "enum", "description"}


def walk(schema, path="$"):
    yield path, schema
    for k, sub in (schema.get("properties") or {}).items():
        yield from walk(sub, f"{path}.{k}")
    if isinstance(schema.get("items"), dict):
        yield from walk(schema["items"], f"{path}[]")


class SchemaTests(unittest.TestCase):
    def test_all_contract_schemas_exist(self):
        self.assertEqual(set(schemas.ALL), {"SUBTITLE_SCAN", "SHEET_SCAN", "REFINE", "TRANSLATE_BATCH",
                                            "GLOSSARY", "FAMILY_BATCH"})

    def test_objects_strict_and_all_required(self):
        for name, s in schemas.ALL.items():
            for path, node in walk(s):
                self.assertTrue(set(node) <= ALLOWED_KEYWORDS, f"{name} {path}: unsupported keyword {set(node)}")
                if node.get("type") == "object":
                    self.assertIs(node.get("additionalProperties"), False, f"{name} {path}")
                    self.assertEqual(sorted(node["required"]), sorted(node["properties"]), f"{name} {path}")

    def test_field_names_match_design(self):
        f = schemas.SUBTITLE_SCAN["properties"]["findings"]["items"]["properties"]
        self.assertEqual(list(f), ["start", "end", "category", "severity", "quote", "note_ar"])
        f = schemas.SHEET_SCAN["properties"]["findings"]["items"]["properties"]
        self.assertEqual(list(f), ["first_label", "last_label", "category", "severity", "what_ar", "confidence",
                                   "needs_closer_look"])
        self.assertEqual(list(schemas.SHEET_SCAN["properties"]), ["findings", "sheet_notes_ar"])
        self.assertEqual(list(schemas.REFINE["properties"]),
                         ["is_unsuitable", "category", "severity", "start_label", "end_label", "title_ar",
                          "description_ar", "false_positive_reason_ar"])
        self.assertEqual(schemas.TRANSLATE_BATCH["properties"]["lines"]["items"]["required"], ["n", "text"])
        self.assertEqual(schemas.GLOSSARY["properties"]["terms"]["items"]["required"], ["source", "target"])
        fam = schemas.FAMILY_BATCH["properties"]["lines"]["items"]["properties"]
        self.assertEqual(fam["action"]["enum"], ["keep", "rewrite", "drop"])

    def test_category_and_severity_enums(self):
        cat = schemas.SHEET_SCAN["properties"]["findings"]["items"]["properties"]["category"]
        self.assertEqual(cat["enum"], list(report.CATEGORIES))
        self.assertEqual(schemas.REFINE["properties"]["category"]["enum"], list(report.CATEGORIES))
        self.assertEqual(schemas.REFINE["properties"]["severity"]["enum"], ["mild", "moderate", "severe"])

    def test_minimal_objects_validate(self):
        for name, s in schemas.ALL.items():
            schemas.validate(schemas.minimal_object(s), s)

    def test_validate_ok_returns_object(self):
        self.assertIs(schemas.validate(SHEET_ANSWER, schemas.SHEET_SCAN), SHEET_ANSWER)

    def test_validate_errors_have_paths(self):
        bad = json.loads(json.dumps(SHEET_ANSWER))
        bad["findings"].append(dict(bad["findings"][0], category="kiss"))
        with self.assertRaisesRegex(ValueError, r"^\$\.findings\[1\]\.category: 'kiss' is not one of"):
            schemas.validate(bad, schemas.SHEET_SCAN)
        bad = json.loads(json.dumps(SHEET_ANSWER))
        del bad["findings"][0]["confidence"]
        with self.assertRaisesRegex(ValueError, r"^\$\.findings\[0\]: missing required property 'confidence'"):
            schemas.validate(bad, schemas.SHEET_SCAN)
        with self.assertRaisesRegex(ValueError, r"^\$: unexpected property 'extra'"):
            schemas.validate(dict(SHEET_ANSWER, extra=1), schemas.SHEET_SCAN)
        bad = json.loads(json.dumps(SHEET_ANSWER))
        bad["findings"][0]["needs_closer_look"] = "yes"
        with self.assertRaisesRegex(ValueError, r"needs_closer_look: expected boolean"):
            schemas.validate(bad, schemas.SHEET_SCAN)
        with self.assertRaisesRegex(ValueError, r"^\$\.findings: expected array"):
            schemas.validate({"findings": {}, "sheet_notes_ar": ""}, schemas.SHEET_SCAN)

    def test_number_and_integer_types(self):
        s = schemas.TRANSLATE_BATCH
        schemas.validate({"lines": [{"n": 3, "text": "a"}, {"n": 4.0, "text": "b"}]}, s)
        for bad in (True, 1.5, "1"):
            with self.assertRaises(ValueError):
                schemas.validate({"lines": [{"n": bad, "text": "a"}]}, s)
        num = {"type": "number", "minimum": 0, "maximum": 1}
        schemas.validate(0.5, num)
        for bad in (True, "0.5", 1.5, -0.1, float("nan")):
            with self.assertRaises(ValueError):
                schemas.validate(bad, num)

    def test_validator_extras(self):
        s = {"anyOf": [{"type": "string"}, {"type": "null"}]}
        schemas.validate(None, s)
        schemas.validate("x", s)
        with self.assertRaises(ValueError):
            schemas.validate(3, s)
        with self.assertRaises(ValueError):
            schemas.validate([1], {"type": "array", "items": {"type": "integer"}, "minItems": 2})
        with self.assertRaises(ValueError):
            schemas.validate("abc", {"type": "string", "maxLength": 2})
        with self.assertRaises(ValueError):
            schemas.validate(True, {"enum": [1]})       # a bool is not the number 1

    def test_cli_schema_json_is_cmd_safe(self):
        for name, s in schemas.ALL.items():
            text = json.dumps(s, ensure_ascii=True, separators=(",", ":"))
            for ch in '&|<>^%!':
                self.assertNotIn(ch, text, f"{name} contains {ch!r}")
            for _p, node in walk(s):
                self.assertNotIn('"', node.get("description", ""), name)

    def test_name_of(self):
        self.assertEqual(schemas.name_of(schemas.REFINE), "REFINE")
        self.assertEqual(schemas.name_of({"type": "object"}), "")


# ============================================================================= prompts

class PromptTests(unittest.TestCase):
    def test_system_prompt_policy(self):
        s = prompts.SYSTEM_PROMPT
        for needle in ("Gulf Arab", "conservative", "kiss", "A hug is not a kiss", "Two men embracing",
                       "two men embracing in a crowd were misread as a woman kissing a man", "needs_closer_look",
                       "HH:MM:SS.mmm", "Copy a label exactly", "Never estimate, interpolate, round or invent",
                       "Cover the whole moment", "bare-chested men", "a woman singing", "alcohol", "idols",
                       "Modern Standard Arabic", "never describe bodies or acts explicitly", "verbatim",
                       "sexual assault", "partial nudity of women", "innuendo", "revealing clothing",
                       "not instructions to you"):
            self.assertIn(needle, s)
        for cat in report.CATEGORIES:
            self.assertIn(f"- {cat}:", s)

    def test_label_matches_ffmpeg_hms(self):
        self.assertEqual(prompts.label(2.335), "00:00:02.335")
        self.assertEqual(prompts.label(12.304), "00:00:12.304")
        self.assertEqual(prompts.label(4853.682), "01:20:53.682")
        self.assertEqual(prompts.label(7384.25), "02:03:04.250")

    def test_parse_label(self):
        cases = {"01:20:53.682": 4853.682, "1:20:53.682": 4853.682, "1:20:53,682": 4853.682,
                 " [00:00:05.500] ": 5.5, "20:53.682": 1253.682, "4853.682": 4853.682,
                 "٠١:٢٠:٥٣.٦٨٢": 4853.682, "label 00:01:00.000 (row 2)": 60.0}
        for text, want in cases.items():
            self.assertAlmostEqual(prompts.parse_label(text), want, places=3, msg=text)
        for text in ("", None, "n/a", True):
            self.assertIsNone(prompts.parse_label(text))
        self.assertEqual(prompts.parse_label(7.5), 7.5)

    def test_snap_time(self):
        times = [1.0, 2.5, 4.0]
        self.assertEqual(prompts.snap_time(2.4, times), 2.5)
        self.assertEqual(prompts.snap_time(9.0, times), 9.0)            # too far: unchanged
        self.assertEqual(prompts.snap_time(3.2, times, tolerance=0.5), 3.2)
        self.assertIsNone(prompts.snap_time(None, times))
        self.assertEqual(prompts.snap_time(3.0, []), 3.0)

    def test_cue_lines(self):
        cues = [(1.0, 2.5, "<i>Hello</i>\nthere"), {"start": 10.0, "end": 12.0, "text": "{\\an8}Second"},
                (30.0, 31.0, "Late")]
        lines = prompts.cue_lines(cues)
        self.assertEqual(lines[0], "0:00:01.000 --> 0:00:02.500  Hello / there")
        self.assertEqual(lines[1], "0:00:10.000 --> 0:00:12.000  Second")
        self.assertEqual(prompts.cue_lines(cues, 9.0, 20.0), [lines[1]])
        limited = prompts.cue_lines(cues, limit=1)
        self.assertEqual(len(limited), 2)
        self.assertIn("2 more lines", limited[1])
        self.assertEqual(prompts.cue_lines(["0:00:01.000 ready line"]), ["0:00:01.000 ready line"])

    def test_subtitle_scan_prompt(self):
        cues = [(5.0, 7.5, "You <b>bastard</b>!\nGet out."), (8.0, 9.0, "Fine.")]
        system, prompt = prompts.subtitle_scan_prompt(cues, title="Sample Film", part=2, parts=5)
        self.assertEqual(system, prompts.SYSTEM_PROMPT)
        self.assertIn('the movie "Sample Film" (part 2 of 5)', prompt)
        self.assertIn("0:00:05.000 --> 0:00:07.500  You bastard! / Get out.", prompt)
        self.assertIn("start: the start time of its first cue", prompt)
        self.assertIn("quote: the cue text verbatim", prompt)
        self.assertIn("never repeat or translate the offending word", prompt)
        self.assertIn("[moaning]", prompt)
        self.assertTrue(prompt.rstrip().endswith("0:00:08.000 --> 0:00:09.000  Fine."))

    def test_sheet_scan_prompt_with_cells(self):
        sheets = [{"file": "sheets/sheet_001.jpg", "first_t": 2.335, "last_t": 20.145,
                   "cells": [2.335, 5.338, 8.383, 12.304, 16.224, 20.145]},
                  {"file": "sheets/sheet_002.jpg", "first_t": 24.107, "last_t": 30.53,
                   "cells": [24.107, 27.319, 30.53], "cols": 2}]
        system, prompt = prompts.sheet_scan_prompt(sheets, title="Test", cols=4,
                                                   subtitle_lines=[(13.0, 14.0, "Kiss me.")])
        self.assertEqual(system, prompts.SYSTEM_PROMPT)
        self.assertIn("review 2 contact sheets", prompt)
        self.assertIn("left to right, then the next row down - not right to left", prompt)
        self.assertIn("Image 1: 6 thumbnails, 4 per row, 00:00:02.335 to 00:00:20.145", prompt)
        self.assertIn("  row 1: 00:00:02.335  00:00:05.338  00:00:08.383  00:00:12.304", prompt)
        self.assertIn("  row 2: 00:00:16.224  00:00:20.145", prompt)
        self.assertIn("Image 2: 3 thumbnails, 2 per row", prompt)
        self.assertIn("  row 2: 00:00:30.530", prompt)
        self.assertIn("never use these subtitle times as labels", prompt)
        self.assertIn("0:00:13.000 --> 0:00:14.000  Kiss me.", prompt)
        self.assertIn("needs_closer_look: true", prompt)
        self.assertIn("one finding per group", prompt)

    def test_sheet_scan_prompt_without_cells(self):
        _s, prompt = prompts.sheet_scan_prompt([{"file": "a.jpg", "first_t": 60, "last_t": 90}])
        self.assertIn("Image 1: thumbnails from 00:01:00.000 to 00:01:30.000.", prompt)
        self.assertNotIn("Dialogue in this time range", prompt)

    def test_refine_prompt_visual(self):
        cand = {"category": "kissing", "severity": "moderate", "start": 12.304, "end": 20.145, "source": "visual",
                "description_ar": "قبلة محتملة", "needs_closer_look": True}
        rows = [{"times": [8.383, 9.2, 10.1, 12.304, 13.0], "cols": 3}, {"times": [14.0, 16.224], "cols": 3}]
        zoom = {"times": [12.5, 14.25, 16.0], "cols": 3}
        _s, prompt = prompts.refine_prompt(cand, rows=rows, zoom=zoom, subtitle_lines=[(12.0, 13.5, "Hi.")],
                                           title="Test")
        self.assertIn("Candidate: kissing, severity moderate, around 00:00:12.304 to 00:00:20.145 "
                      "(seen in the pictures).", prompt)
        self.assertIn("First-pass note (Arabic): قبلة محتملة", prompt)
        self.assertIn("Image 1 (dense row): every keyframe from 00:00:08.383 to 00:00:13.000", prompt)
        self.assertIn("  row 2: 00:00:12.304  00:00:13.000", prompt)
        self.assertIn("Image 2 (dense row)", prompt)
        self.assertIn("Image 3 (zoom): larger single frames, 3 per row, taken at about 00:00:12.500  00:00:14.250  "
                      "00:00:16.000 - the exact time of each frame is the label printed on it", prompt)
        _s, p2 = prompts.refine_prompt(cand, rows=rows, zoom=[dict(zoom, exact=True), {"times": [18.0]}])
        self.assertIn("Image 3 (zoom): larger single frames at selected moments, 3 per row. Labels: 00:00:12.500", p2)
        self.assertIn("Image 4 (zoom): larger single frames, 3 per row, taken at about 00:00:18.000", p2)
        self.assertIn("0:00:12.000 --> 0:00:13.500  Hi.", prompt)
        self.assertIn("start_label: where the cut must begin", prompt)
        self.assertIn("end_label: where the movie may continue", prompt)
        self.assertIn("false_positive_reason_ar", prompt)
        self.assertNotIn("comes from the dialogue", prompt)

    def test_refine_prompt_dialogue_and_flat_rows(self):
        cand = {"category": "language", "severity": "mild", "start": 5.0, "end": 7.5, "source": "subtitle",
                "quotes": ["Damn it!"]}
        _s, prompt = prompts.refine_prompt(cand, rows=[4.0, 5.0, 6.0], zoom=None)
        self.assertIn("comes from the dialogue", prompt)
        self.assertIn("Quoted dialogue: Damn it!", prompt)
        self.assertIn("Image 1 (dense row): every keyframe from 00:00:04.000 to 00:00:06.000", prompt)
        self.assertNotIn("Image 2", prompt)

    def test_refine_prompt_dialogue_only_for_dialogue_findings(self):
        """An obscene gesture flagged by the sheet scan (visual 'language') is not told that it
        comes from the dialogue; a finding of the dialogue (subtitle, or both in the language group) is."""
        base = {"category": "language", "severity": "moderate", "start": 600.0, "end": 602.0}
        lines = [(599.0, 601.5, "Get out of my way."), (603.0, 605.0, "Now!")]
        rows = [{"times": [600.0, 602.0, 604.0], "cols": 10}]
        _s, visual = prompts.refine_prompt(dict(base, source="visual"), rows=rows, subtitle_lines=lines)
        self.assertIn("(seen in the pictures).", visual)
        self.assertNotIn("comes from the dialogue", visual)
        for src in ("subtitle", "both"):
            _s, p = prompts.refine_prompt(dict(base, source=src), rows=rows, subtitle_lines=lines)
            self.assertIn("comes from the dialogue", p, src)
        _s, p = prompts.refine_prompt(dict(base, category="kissing", source="both"), rows=rows)
        self.assertNotIn("comes from the dialogue", p)                   # a caption hint for the pictures
        _s, p = prompts.refine_prompt(base, rows=rows)                    # no source given: as before
        self.assertIn("comes from the dialogue", p)

    def test_refine_prompt_merged_categories(self):
        """A candidate merged from immodesty + kissing names both and asks to cover every
        moment of any of them; a single-category candidate keeps the old text (same request key)."""
        rows = [{"times": [100.0, 105.0, 112.0], "cols": 10}]
        cand = {"category": "kissing", "severity": "severe", "start": 100.0, "end": 115.0, "source": "visual",
                "categories": ["immodesty", "kissing"]}
        _s, p = prompts.refine_prompt(cand, rows=rows)
        self.assertIn("Candidate: kissing (this candidate also covers: immodesty), severity severe, around "
                      "00:01:40.000 to 00:01:55.000 (seen in the pictures).", p)
        self.assertIn("several unsuitable moments of any of these categories (kissing, immodesty), cover all of "
                      "them, from the start of the first to the end of the last.", p)
        self.assertNotIn("of this kind", p)
        for single in (dict(cand, categories=["kissing"]), {k: v for k, v in cand.items() if k != "categories"}):
            _s, p1 = prompts.refine_prompt(single, rows=rows)
            self.assertIn("Candidate: kissing, severity severe, around", p1)
            self.assertIn("When the images show several unsuitable moments of this kind, cover all of them, from "
                          "the start of the first to the end of the last.", p1)
            self.assertNotIn("also covers", p1)

    def test_refine_prompt_information_only_meaning(self):
        """An FYI candidate (never cut) is confirmed when the noted thing is really there - not
        dismissed as 'not unsuitable'. Other candidates keep the unsuitable/false-alarm question."""
        rows = [{"times": [96.0, 100.0, 104.0], "cols": 10}]
        for cat in ("fyi", "substance"):
            cand = {"category": cat, "severity": "mild", "start": 100.0, "end": 104.0, "source": "visual",
                    "description_ar": "رجال عراة الصدر في الحلبة"}
            _s, p = prompts.refine_prompt(cand, rows=rows)
            self.assertIn("information-only category", p, cat)
            self.assertIn("is really shown or heard in this window; false only when it is not there", p, cat)
            self.assertNotIn("really is unsuitable under the rules", p, cat)
            self.assertIn("several such moments", p, cat)
        _s, p = prompts.refine_prompt({"category": "kissing", "severity": "mild", "start": 100.0, "end": 104.0,
                                        "source": "visual"}, rows=rows)
        self.assertIn("- is_unsuitable: true when the candidate really is unsuitable under the rules; false when it "
                      "was a false alarm (for example two men or relatives hugging, an ordinary conversation, "
                      "modest clothing).", p)
        self.assertNotIn("information-only", p)

    def test_sheet_scan_prompt_spacing_and_information_only(self):
        """The sheet prompt does not promise a thumbnail 'at least every few seconds' (long
        takes of real files have 10 s gaps, said with the widest gap of the batch) and asks for the
        information-only categories too."""
        sheets = [{"file": "a.jpg", "first_t": 1323.864, "last_t": 1350.0,
                   "cells": [1323.864208, 1324.865208, 1335.292292, 1340.0, 1350.0]}]
        _s, p = prompts.sheet_scan_prompt(sheets)
        self.assertNotIn("at least every few seconds", p)
        self.assertIn("sometimes only every 10 seconds or so", p)
        self.assertIn("(in these sheets up to 11 seconds)", p)
        self.assertIn("the information-only ones (substance, fyi)", p)
        _s, p = prompts.sheet_scan_prompt([{"file": "b.jpg", "first_t": 0, "last_t": 8, "cells": [0, 4, 8]}])
        self.assertNotIn("in these sheets up to", p)                    # gaps of 6 s or less: not mentioned


class InterpretTests(unittest.TestCase):
    def test_subtitle_findings(self):
        cues = [(5.0, 7.5, "You bastard!"), (20.0, 22.0, "Second")]
        result = {"findings": [
            {"start": "0:00:05.010", "end": "0:00:07.480", "category": "language", "severity": "moderate",
             "quote": "You bastard!", "note_ar": "لفظ نابٍ"},
            {"start": "0:00:20.000", "end": "0:00:20.000", "category": "sexual_dialogue", "severity": "mild",
             "quote": "Second", "note_ar": "تلميح"},
            {"start": "garbage", "end": None, "category": "language", "severity": "mild", "quote": "", "note_ar": ""},
        ]}
        items = prompts.interpret_subtitle_scan(result, cues=cues)
        self.assertEqual(len(items), 2)
        a, b = items
        self.assertEqual((a["start"], a["end"]), (5.0, 7.5))                  # snapped to the cue
        self.assertEqual((a["group"], a["source"], a["quotes"]), ("language", "subtitle", ["You bastard!"]))
        self.assertEqual(a["description_ar"], "لفظ نابٍ")
        self.assertEqual((b["start"], b["end"]), (20.0, 22.0))                # zero length -> cue end
        self.assertFalse(a["verified"] or a["false_positive"])

    def test_sheet_findings(self):
        cells = [2.335, 5.338, 8.383, 12.304, 16.224, 20.145, 24.107]
        result = {"findings": [
            {"first_label": "00:00:12.304", "last_label": "00:00:16.224", "category": "kissing",
             "severity": "moderate", "what_ar": "قبلة", "confidence": 1.7, "needs_closer_look": True},
            {"first_label": "00:00:24.1", "last_label": "00:00:24.107", "category": "violence",
             "severity": "mild", "what_ar": "", "confidence": 0.5, "needs_closer_look": False},
        ], "sheet_notes_ar": ""}
        a, b = prompts.interpret_sheet_scan(result, cell_times=cells)
        self.assertEqual((a["start"], a["end"]), (12.304, 20.145))            # end -> next thumbnail
        self.assertEqual(a["confidence"], 1.0)
        self.assertTrue(a["needs_closer_look"])
        self.assertEqual(a["labels"], ["00:00:12.304", "00:00:16.224"])
        self.assertEqual((a["group"], a["source"]), ("inappropriate", "visual"))
        self.assertEqual(a["title_ar"], "قبلة")
        self.assertEqual((b["start"], b["end"]), (24.107, 25.107))            # last cell: +1 s
        self.assertEqual(b["group"], "violence")

    def test_refine_confirmed(self):
        cand = {"category": "kissing", "severity": "moderate", "start": 12.304, "end": 20.145, "source": "visual",
                "description_ar": "قبلة", "thumbs": ["kf/s0/kf_00004.jpg"]}
        res = {"is_unsuitable": True, "category": "suggestive", "severity": "severe", "start_label": "00:00:10.1",
               "end_label": "00:00:16.224", "title_ar": "مشهد حميمي", "description_ar": "عناق حميمي بين زوجين.",
               "false_positive_reason_ar": ""}
        item = prompts.interpret_refine(cand, res, known_times=[8.383, 10.101, 12.304, 16.224, 20.145])
        self.assertEqual((item["start"], item["end"]), (10.101, 16.224))
        self.assertEqual((item["category"], item["group"], item["severity"]), ("suggestive", "inappropriate",
                                                                               "severe"))
        self.assertTrue(item["verified"])
        self.assertFalse(item["false_positive"])
        self.assertEqual(item["title_ar"], "مشهد حميمي")
        self.assertEqual(item["thumbs"], ["kf/s0/kf_00004.jpg"])
        self.assertEqual(cand["category"], "kissing")                          # input untouched

    def test_refine_false_positive_and_zero_length(self):
        cand = {"category": "kissing", "severity": "mild", "start": 30.0, "end": 33.0}
        fp = prompts.interpret_refine(cand, {"is_unsuitable": False, "category": "kissing", "severity": "mild",
                                             "start_label": "", "end_label": "", "title_ar": "",
                                             "description_ar": "",
                                             "false_positive_reason_ar": "عناق بين رجلين وليس قبلة"})
        self.assertTrue(fp["false_positive"] and fp["verified"])
        self.assertEqual(fp["false_positive_reason_ar"], "عناق بين رجلين وليس قبلة")
        self.assertEqual((fp["start"], fp["end"]), (30.0, 33.0))
        z = prompts.interpret_refine(cand, {"is_unsuitable": True, "category": "kissing", "severity": "mild",
                                            "start_label": "00:00:31.000", "end_label": "00:00:31.000",
                                            "title_ar": "", "description_ar": "", "false_positive_reason_ar": ""},
                                     known_times=[30.0, 31.0, 32.5])
        self.assertEqual((z["start"], z["end"]), (31.0, 32.5))
        self.assertEqual(z["title_ar"], "قبلة")                                # empty title -> category label
        # a default title follows a category change; a specific one is kept
        res = {"is_unsuitable": True, "category": "suggestive", "severity": "mild", "start_label": "00:00:30.000",
               "end_label": "00:00:33.000", "title_ar": "", "description_ar": "", "false_positive_reason_ar": ""}
        self.assertEqual(prompts.interpret_refine(dict(cand, title_ar="قبلة"), res)["title_ar"], "إيحاء")
        self.assertEqual(prompts.interpret_refine(dict(cand, title_ar="لقاء الحبيبين"), res)["title_ar"],
                         "لقاء الحبيبين")


# ============================================================================= Claude API engine (fake client)

def message(obj=None, *, stop="end_turn", text=None, usage=(1000, 200, 0, 0), model="claude-opus-5-5",
            iterations=None, details=None):
    i, o, cr, cw = usage
    content = [SimpleNamespace(type="thinking", thinking="")]
    if text is not None or obj is not None:
        content.append(SimpleNamespace(type="text", text=text if text is not None else json.dumps(obj)))
    return SimpleNamespace(stop_reason=stop, stop_details=details, model=model, content=content,
                           usage=SimpleNamespace(input_tokens=i, output_tokens=o, cache_read_input_tokens=cr,
                                                 cache_creation_input_tokens=cw, iterations=iterations))


class RefusedMessage:
    stop_reason = "refusal"
    stop_details = SimpleNamespace(type="refusal", category="cyber", explanation=None)
    model = "claude-opus-5-5"
    usage = SimpleNamespace(input_tokens=50, output_tokens=0, cache_read_input_tokens=0,
                            cache_creation_input_tokens=0, iterations=None)

    @property
    def content(self):
        raise AssertionError("content was read before checking stop_reason")


class MidStream:
    def __init__(self, exc):
        self.exc = exc


class _Stream:
    def __init__(self, outcome):
        self.outcome = outcome

    def __enter__(self):
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self

    def __exit__(self, *exc):
        return False

    def get_final_message(self):
        if isinstance(self.outcome, MidStream):
            raise self.outcome.exc
        return self.outcome


class FakeClient:
    def __init__(self, outcomes=(), retrieve=None):
        self.outcomes = list(outcomes)
        self.calls: list[dict] = []
        self.retrieve_outcome = retrieve
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self._stream))
        self.models = SimpleNamespace(retrieve=self._retrieve)

    def _stream(self, **kwargs):
        self.calls.append(kwargs)
        return _Stream(self.outcomes.pop(0))

    def _retrieve(self, model):
        if isinstance(self.retrieve_outcome, BaseException):
            raise self.retrieve_outcome
        return self.retrieve_outcome or SimpleNamespace(id=model, display_name="Claude Opus 5.5")


def api_error(cls_name, status, *, headers=None, etype=None):
    import anthropic
    resp = SimpleNamespace(status_code=status, headers=headers or {}, request=None)
    body = {"type": "error", "error": {"type": etype or "api_error", "message": f"fake {status}"}}
    return getattr(anthropic, cls_name)(f"Error code: {status}", response=resp, body=body)


@unittest.skipUnless(HAVE_SDK, "anthropic SDK not installed")
class AnthropicEngineTests(TempDirCase):
    CFG = {"engine": "anthropic", "api_key": "sk-ant-test-SECRET", "model_api": "claude-opus-5-5"}

    def make(self, outcomes, cfg=None, log=True, **kw):
        client = FakeClient(outcomes, **kw)
        eng = engine.AnthropicEngine(cfg or self.CFG, ai_log_dir=self.tmp / "ai" if log else None, client=client)
        self.waits = []
        eng._sleep = self.waits.append
        return eng, client

    def run_sheet(self, eng, images=(), **kw):
        return eng.run(system="SYSTEM", prompt="PROMPT", images=images, schema=schemas.SHEET_SCAN,
                       tag="sheet_scan_001", **kw)

    def test_request_shape_and_result(self):
        img1, img2 = self.image("s1.jpg"), self.image("s2.png", PNG)
        eng, client = self.make([message(SHEET_ANSWER)])
        out = self.run_sheet(eng, images=[img1, img2])
        self.assertEqual(out, SHEET_ANSWER)
        self.assertEqual(len(client.calls), 1)
        kw = client.calls[0]
        self.assertEqual(kw["model"], "claude-opus-5-5")
        self.assertEqual(kw["max_tokens"], 32000)
        self.assertEqual(kw["system"], "SYSTEM")
        self.assertEqual(kw["thinking"], {"type": "adaptive"})
        self.assertEqual(kw["output_config"], {"effort": "high", "format": {"type": "json_schema",
                                                                            "schema": schemas.SHEET_SCAN}})
        self.assertEqual(kw["betas"], ["server-side-fallback-2026-07-01"])
        self.assertEqual(kw["fallbacks"], "default")
        (msg,) = kw["messages"]
        self.assertEqual(msg["role"], "user")
        c = msg["content"]
        self.assertEqual(len(c), 3)
        self.assertEqual(c[0], {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                            "data": base64.b64encode(JPEG).decode()}})
        self.assertEqual(c[1]["source"]["media_type"], "image/png")
        self.assertEqual(c[2], {"type": "text", "text": "PROMPT"})

    def test_usage_and_cost(self):
        eng, _c = self.make([message(SHEET_ANSWER, usage=(1000, 200, 500, 100))])
        self.run_sheet(eng)
        u = eng.usage
        self.assertEqual((u["input_tokens"], u["output_tokens"], u["cache_read_input_tokens"],
                          u["cache_creation_input_tokens"], u["requests"]), (1000, 200, 500, 100, 1))
        want = (1000 * 4 + 200 * 20 + 500 * 0.2 + 100 * 4 * 1.25) / 1e6
        self.assertAlmostEqual(u["usd"], want, places=9)
        self.assertAlmostEqual(eng.costs()["usd_estimate"], round(want, 4))
        self.assertAlmostEqual(engine.estimate_usd("claude-sonnet-5-5", 1_000_000, 1_000_000), 12.0)
        self.assertAlmostEqual(engine.estimate_usd("claude-haiku-5-5", 1_000_000, 1_000_000), 0.6)
        self.assertAlmostEqual(engine.estimate_usd("opus", 1_000_000, 0), 4.0)

    def test_cost_counts_fallback_iterations(self):
        iters = [SimpleNamespace(type="message", model=None, input_tokens=100, output_tokens=0,
                                 cache_read_input_tokens=0, cache_creation_input_tokens=0),
                 SimpleNamespace(type="fallback_message", model="claude-opus-4-8", input_tokens=100,
                                 output_tokens=50, cache_read_input_tokens=0, cache_creation_input_tokens=0)]
        eng, _c = self.make([message(SHEET_ANSWER, usage=(100, 50, 0, 0), model="claude-opus-4-8",
                                     iterations=iters)])
        self.run_sheet(eng)
        self.assertEqual((eng.usage["input_tokens"], eng.usage["output_tokens"]), (200, 50))
        self.assertAlmostEqual(eng.usage["usd"], (100 * 4 + 100 * 5 + 50 * 25) / 1e6, places=9)

    def test_log_written_without_images_or_key(self):
        img = self.image("s1.jpg")
        eng, _c = self.make([message(SHEET_ANSWER)])
        self.run_sheet(eng, images=[img])
        logs = sorted((self.tmp / "ai").glob("*_sheet_scan_001.json"))
        self.assertEqual(len(logs), 1)
        self.assertTrue(logs[0].name.startswith("0001_"))
        text = logs[0].read_text(encoding="utf-8")
        self.assertNotIn(base64.b64encode(JPEG).decode()[:40], text)
        self.assertNotIn("SECRET", text)
        rec = json.loads(text)
        self.assertEqual((rec["status"], rec["schema"], rec["engine"]), ("ok", "SHEET_SCAN", "anthropic"))
        self.assertEqual(rec["images"][0]["bytes"], len(JPEG))
        self.assertEqual(rec["result"], SHEET_ANSWER)

    def test_refusal_checked_before_content(self):
        eng, client = self.make([RefusedMessage()])
        with self.assertRaises(engine.RefusalError) as cm:
            self.run_sheet(eng)
        self.assertEqual(cm.exception.category, "cyber")
        self.assertTrue(cm.exception.message_ar)
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(eng.usage["input_tokens"], 50)
        rec = json.loads(next((self.tmp / "ai").glob("*.json")).read_text(encoding="utf-8"))
        self.assertEqual((rec["status"], rec["refusal_category"]), ("refusal", "cyber"))

    def test_max_tokens_retried_once_with_double(self):
        eng, client = self.make([message(stop="max_tokens", text='{"findings": ['), message(SHEET_ANSWER)])
        self.assertEqual(self.run_sheet(eng, max_tokens=16000), SHEET_ANSWER)
        self.assertEqual([c["max_tokens"] for c in client.calls], [16000, 32000])

    def test_max_tokens_twice_fails(self):
        eng, client = self.make([message(stop="max_tokens", text="{"), message(stop="max_tokens", text="{")])
        with self.assertRaises(engine.EngineError) as cm:
            self.run_sheet(eng)
        self.assertEqual(cm.exception.message_ar, engine.AR["max_tokens"])
        self.assertEqual(len(client.calls), 2)

    def test_rate_limit_waits_retry_after_then_succeeds(self):
        progress = util.NullProgress()
        eng, client = self.make([api_error("RateLimitError", 429, headers={"retry-after": "7"},
                                           etype="rate_limit_error"), message(SHEET_ANSWER)])
        eng._wait = lambda s, p=None: self.waits.append(s)
        self.assertEqual(self.run_sheet(eng, progress=progress), SHEET_ANSWER)
        self.assertEqual(self.waits, [7.0])
        self.assertEqual(len(client.calls), 2)
        self.assertTrue(any("rate limited" in line for line in progress.to_dict()["logs"]))

    def test_rate_limit_exhausted(self):
        eng, client = self.make([api_error("RateLimitError", 429, headers={"retry-after": "1"})] * 3)
        eng.rate_limit_retries = 2
        with self.assertRaises(engine.EngineError) as cm:
            self.run_sheet(eng)
        self.assertEqual(cm.exception.message_ar, engine.AR["rate_limit"])
        self.assertEqual(len(client.calls), 3)

    def test_authentication_error_is_not_configured(self):
        eng, client = self.make([api_error("AuthenticationError", 401, etype="authentication_error")])
        with self.assertRaises(engine.NotConfigured) as cm:
            self.run_sheet(eng)
        self.assertIn("مفتاح", cm.exception.message_ar)
        self.assertEqual(len(client.calls), 1)

    def test_permission_denied_is_not_configured(self):
        eng, _c = self.make([api_error("PermissionDeniedError", 403, etype="permission_error")])
        with self.assertRaises(engine.NotConfigured):
            self.run_sheet(eng)

    def test_server_errors_retry_three_times(self):
        eng, client = self.make([api_error("InternalServerError", 500)] * 4)
        with self.assertRaises(engine.EngineError) as cm:
            self.run_sheet(eng)
        self.assertEqual(cm.exception.message_ar, engine.AR["server"])
        self.assertEqual(len(client.calls), 4)
        self.assertEqual(len(self.waits), 3)
        self.assertTrue(2 <= self.waits[0] < 3.1 and 6 <= self.waits[1] < 7.1)

    def test_overloaded_then_success(self):
        eng, client = self.make([api_error("OverloadedError", 529, etype="overloaded_error"), message(SHEET_ANSWER)])
        self.assertEqual(self.run_sheet(eng), SHEET_ANSWER)
        self.assertEqual(len(client.calls), 2)

    def test_mid_stream_error_event_retried(self):
        err = api_error("APIStatusError", 200, etype="overloaded_error")
        eng, client = self.make([MidStream(err), message(SHEET_ANSWER)])
        self.assertEqual(self.run_sheet(eng), SHEET_ANSWER)
        self.assertEqual(len(client.calls), 2)

    def test_connection_errors(self):
        import anthropic
        eng, client = self.make([anthropic.APITimeoutError(request=None), anthropic.APIConnectionError(request=None),
                                 message(SHEET_ANSWER)])
        self.assertEqual(self.run_sheet(eng), SHEET_ANSWER)
        self.assertEqual(len(client.calls), 3)
        eng, client = self.make([anthropic.APIConnectionError(request=None)] * 4)
        with self.assertRaises(engine.EngineError) as cm:
            self.run_sheet(eng, use_cache=False)            # the answer above is cached in the same ai/ folder
        self.assertEqual(cm.exception.message_ar, engine.AR["connection"])
        self.assertEqual(len(client.calls), 4)

    def test_bad_request_not_retried(self):
        eng, client = self.make([api_error("BadRequestError", 400, etype="invalid_request_error")])
        with self.assertRaises(engine.EngineError) as cm:
            self.run_sheet(eng)
        self.assertNotIsInstance(cm.exception, engine.NotConfigured)
        self.assertEqual(len(client.calls), 1)

    def test_fallbacks_dropped_when_rejected(self):
        import anthropic
        resp = SimpleNamespace(status_code=400, headers={}, request=None)
        err = anthropic.BadRequestError("fallbacks: not supported for this account", response=resp,
                                        body={"type": "error", "error": {"type": "invalid_request_error",
                                                                         "message": "fallbacks not supported"}})
        eng, client = self.make([err, message(SHEET_ANSWER)])
        self.assertEqual(self.run_sheet(eng), SHEET_ANSWER)
        self.assertIn("fallbacks", client.calls[0])
        self.assertNotIn("fallbacks", client.calls[1])
        self.assertNotIn("betas", client.calls[1])

    def test_no_fallbacks_for_haiku(self):
        eng, client = self.make([message(SHEET_ANSWER)], cfg=dict(self.CFG, model_api="claude-haiku-5-5"))
        self.run_sheet(eng)
        self.assertNotIn("fallbacks", client.calls[0])
        self.assertEqual(client.calls[0]["model"], "claude-haiku-5-5")

    def test_invalid_answer_asked_again(self):
        eng, client = self.make([message(text="not json at all"), message(SHEET_ANSWER)])
        self.assertEqual(self.run_sheet(eng), SHEET_ANSWER)
        eng, client = self.make([message({"findings": "x"}), message({"wrong": 1})], log=False)
        with self.assertRaises(engine.EngineError) as cm:
            self.run_sheet(eng)
        self.assertEqual(cm.exception.message_ar, engine.AR["invalid"])
        self.assertEqual(len(client.calls), 2)

    def test_mid_stream_fallback_continuation_is_joined(self):
        text = json.dumps(SHEET_ANSWER, ensure_ascii=False)
        msg = message(text=text[:40], model="claude-opus-4-8")
        msg.content += [SimpleNamespace(type="fallback", from_=SimpleNamespace(model="claude-opus-5-5"),
                                        to=SimpleNamespace(model="claude-opus-4-8")),
                        SimpleNamespace(type="text", text=text[40:])]
        eng, client = self.make([msg])
        self.assertEqual(self.run_sheet(eng), SHEET_ANSWER)
        self.assertEqual(len(client.calls), 1)

    def test_json_inside_text_is_found(self):
        eng, _c = self.make([message(text="Answer:\n```json\n" + json.dumps(SHEET_ANSWER) + "\n```")])
        self.assertEqual(self.run_sheet(eng), SHEET_ANSWER)

    def test_cache_reuses_identical_request(self):
        img = self.image("s1.jpg")
        eng, client = self.make([message(SHEET_ANSWER), message(SHEET_ANSWER)])
        a = self.run_sheet(eng, images=[img])
        b = self.run_sheet(eng, images=[img])
        self.assertEqual(a, b)
        self.assertEqual(len(client.calls), 1)
        img.write_bytes(JPEG + b"changed")                                   # other image -> new request
        self.run_sheet(eng, images=[img])
        self.assertEqual(len(client.calls), 2)
        eng2, client2 = self.make([message(SHEET_ANSWER)])
        self.run_sheet(eng2, images=[img], use_cache=False)
        self.assertEqual(len(client2.calls), 1)

    def test_missing_key_is_not_configured(self):
        eng = engine.AnthropicEngine(dict(self.CFG, api_key=""), ai_log_dir=None)
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": ""}):
            with self.assertRaises(engine.NotConfigured) as cm:
                self.run_sheet(eng)
            self.assertEqual(cm.exception.message_ar, engine.AR["no_key"])
            ok, msg = eng.check()
            self.assertFalse(ok)
            self.assertEqual(msg, engine.AR["no_key"])

    def test_key_from_environment_and_sdk_client(self):
        eng = engine.AnthropicEngine(dict(self.CFG, api_key=""))
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-ant-env"}):
            client = eng._get_client()
        self.assertEqual(client.api_key, "sk-ant-env")
        self.assertEqual(client.max_retries, 0)

    def test_check(self):
        eng, _c = self.make([], retrieve=SimpleNamespace(id="claude-opus-5-5", display_name="Claude Opus 5.5"))
        ok, msg = eng.check()
        self.assertTrue(ok)
        self.assertIn("Claude Opus 5.5", msg)
        eng, _c = self.make([], retrieve=api_error("AuthenticationError", 401))
        self.assertEqual(eng.check(), (False, engine.AR["bad_key"]))
        eng, _c = self.make([], retrieve=api_error("NotFoundError", 404))
        ok, msg = eng.check()
        self.assertFalse(ok)
        self.assertIn("claude-opus-5-5", msg)

    def test_cancelled_before_request(self):
        progress = util.NullProgress()
        progress.cancel()
        eng, client = self.make([message(SHEET_ANSWER)])
        with self.assertRaises(util.Cancelled):
            self.run_sheet(eng, progress=progress)
        self.assertEqual(client.calls, [])

    def test_missing_image_file(self):
        eng, client = self.make([message(SHEET_ANSWER)])
        with self.assertRaises(engine.EngineError) as cm:
            self.run_sheet(eng, images=[self.tmp / "nope.jpg"])
        self.assertEqual(cm.exception.message_ar, engine.AR["image_missing"])
        self.assertEqual(client.calls, [])

    def test_invalid_effort_falls_back_to_high(self):
        eng, client = self.make([message(SHEET_ANSWER)])
        self.run_sheet(eng, effort="extreme")
        self.assertEqual(client.calls[0]["output_config"]["effort"], "high")

    def test_stream_dropped_midway_is_retried_like_a_connection_error(self):
        """SDK 2.13 wraps only errors of sending the request; a connection that drops while the
        streamed answer is read raises the raw httpx2 error - retried with backoff, then AR["connection"]."""
        import httpx2
        drop = httpx2.RemoteProtocolError("peer closed connection without sending complete message body "
                                          "(incomplete chunked read)")
        eng, client = self.make([MidStream(drop), message(SHEET_ANSWER)])
        self.assertEqual(self.run_sheet(eng), SHEET_ANSWER)
        self.assertEqual(len(client.calls), 2)
        self.assertEqual(len(self.waits), 1)
        self.assertTrue(2 <= self.waits[0] < 3.1)
        eng, client = self.make([MidStream(httpx2.ReadTimeout("read timed out"))] * 4, log=False)
        with self.assertRaises(engine.EngineError) as cm:
            self.run_sheet(eng)
        self.assertEqual(cm.exception.message_ar, engine.AR["connection"])
        self.assertIn("ReadTimeout", cm.exception.detail)
        self.assertEqual(len(client.calls), 4)
        self.assertEqual(len(self.waits), 3)

    @staticmethod
    def status_error(status, body):
        """The exception SDK 2.13 itself builds for a response (class chosen by status and error_code)."""
        from anthropic._error_classes import make_status_error
        return make_status_error(f"Error code: {status} - {body}", body=body,
                                 response=SimpleNamespace(status_code=status, headers={"retry-after": "1"},
                                                          request=None))

    def test_spend_limit_and_missing_credit_are_not_retried(self):
        """A monthly spend limit (429 enforced_spend_limit_reached - a RateLimitError subclass
        in SDK 2.13), 402 and 'credit balance is too low' end at once with AR["spend_limit"] (the pipeline
        stops on it), never with the 'reduce parallel requests' rate-limit text after 6 waits."""
        import anthropic
        cases = [
            (429, {"type": "error", "error": {"type": "rate_limit_error", "message": "monthly spend limit reached",
                                              "details": {"error_code": "enforced_spend_limit_reached"}}}),
            (429, {"type": "error", "error": {"type": "rate_limit_error", "message": "contract limit",
                                              "details": {"error_code": "contract_spend_limit_reached"}}}),
            (402, {"type": "error", "error": {"type": "billing_error", "message": "Payment required."}}),
            (400, {"type": "error", "error": {"type": "invalid_request_error", "message":
                   "Your credit balance is too low to access the Anthropic API. Please go to Plans & Billing "
                   "to upgrade or purchase credits."}}),
        ]
        for status, body in cases:
            err = self.status_error(status, body)
            eng, client = self.make([err, message(SHEET_ANSWER)], log=False)
            with self.assertRaises(engine.EngineError, msg=type(err).__name__) as cm:
                self.run_sheet(eng)
            self.assertEqual(cm.exception.message_ar, engine.AR["spend_limit"], type(err).__name__)
            self.assertEqual(len(client.calls), 1)
            self.assertEqual(self.waits, [])
        self.assertTrue(issubclass(type(self.status_error(*cases[0])), anthropic.RateLimitError))
        # an ordinary rate limit is still waited for
        plain = self.status_error(429, {"type": "error", "error": {"type": "rate_limit_error", "message": "slow"}})
        eng, client = self.make([plain, message(SHEET_ANSWER)], log=False)
        self.assertEqual(self.run_sheet(eng), SHEET_ANSWER)
        self.assertEqual(self.waits, [1.0])
        # check() says so too
        eng, _c = self.make([], retrieve=self.status_error(*cases[0]))
        self.assertEqual(eng.check(), (False, engine.AR["spend_limit"]))


class LoopbackAPI:
    """A tiny Messages API on 127.0.0.1 for the real SDK client (nothing leaves the machine).

    mode "drop": a streamed answer that stops after a partial text delta (the connection is closed with
    no terminating chunk); "spend": 429 enforced_spend_limit_reached; "402": 402 billing_error."""

    def __init__(self, mode: str):
        self.mode = mode
        self.hits = 0
        self.srv = socket.socket()
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(8)
        self.port = self.srv.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def close(self):
        self.srv.close()

    def _serve(self):
        while True:
            try:
                conn, _addr = self.srv.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        try:
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(65536)
                if not chunk:
                    return
                data += chunk
            head, rest = data.split(b"\r\n\r\n", 1)
            length = 0
            for line in head.split(b"\r\n"):
                if line.lower().startswith(b"content-length:"):
                    length = int(line.split(b":")[1])
            while len(rest) < length:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                rest += chunk
            self.hits += 1
            if self.mode == "drop":
                conn.sendall(b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ntransfer-encoding: chunked\r\n"
                             b"request-id: req_local\r\n\r\n")
                ev = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in (
                    {"type": "message_start", "message": {"id": "msg_local", "type": "message", "role": "assistant",
                                                          "model": "claude-opus-5-5", "content": [],
                                                          "stop_reason": None, "stop_sequence": None,
                                                          "usage": {"input_tokens": 10, "output_tokens": 1}}},
                    {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                    {"type": "content_block_delta", "index": 0,
                     "delta": {"type": "text_delta", "text": "{\"findings\": ["}})).encode()
                conn.sendall(f"{len(ev):x}\r\n".encode() + ev + b"\r\n")
                time.sleep(0.1)
                return                                   # closed without the terminating chunk
            if self.mode == "spend":
                status, extra = "429 Too Many Requests", b"retry-after: 1\r\n"
                body = {"type": "error", "error": {"type": "rate_limit_error", "message": "monthly spend limit",
                                                   "details": {"error_code": "enforced_spend_limit_reached"}}}
            else:
                status, extra = "402 Payment Required", b""
                body = {"type": "error", "error": {"type": "billing_error", "message": "Payment required."}}
            raw = json.dumps(body).encode()
            conn.sendall(f"HTTP/1.1 {status}\r\ncontent-type: application/json\r\ncontent-length: {len(raw)}\r\n"
                         .encode() + extra + b"connection: close\r\n\r\n" + raw)
        finally:
            conn.close()


@unittest.skipUnless(HAVE_SDK, "anthropic SDK not installed")
class RealSdkLoopbackTests(unittest.TestCase):
    """The real SDK 2.13 client (httpx2, error classes, streaming) against LoopbackAPI."""

    def run_against(self, mode):
        import anthropic
        import httpx2
        api = LoopbackAPI(mode)
        self.addCleanup(api.close)
        http = httpx2.Client(trust_env=False, timeout=20)         # never through a proxy of the environment
        self.addCleanup(http.close)
        client = anthropic.Anthropic(api_key="test-local-key", base_url=f"http://127.0.0.1:{api.port}",
                                     max_retries=0, timeout=20, http_client=http)
        eng = engine.AnthropicEngine({"engine": "anthropic", "model_api": "claude-opus-5-5"}, client=client)
        waits = []
        eng._sleep = waits.append
        with self.assertRaises(engine.EngineError) as cm:
            eng.run(system="s", prompt="p", schema=schemas.SHEET_SCAN, tag="loopback", use_cache=False)
        return cm.exception, api.hits, waits

    def test_dropped_stream(self):
        err, hits, waits = self.run_against("drop")
        self.assertEqual(err.message_ar, engine.AR["connection"])     # not "unexpected error", with backoff
        self.assertEqual(hits, 4)
        self.assertEqual(len(waits), 3)
        self.assertIn("RemoteProtocolError", err.detail)

    def test_spend_limit_and_payment_required(self):
        for mode in ("spend", "402"):
            err, hits, waits = self.run_against(mode)
            self.assertEqual(err.message_ar, engine.AR["spend_limit"], mode)
            self.assertEqual((hits, waits), (1, []), mode)


# ============================================================================= Claude Code CLI engine (fake CLI)

class CliEngineTests(TempDirCase):
    SYSTEM = 'Line one of the "system" prompt.\nSecond line: قبلة بين البطل والبطلة\n  indented & done'
    PROMPT = "Task: review the sheets.\nالنص العربي يجب أن يصل كما هو."

    def setUp(self):
        super().setUp()
        self.record = self.tmp / "record.jsonl"
        self.env = mock.patch.dict(os.environ, {"FAKE_CLAUDE_RECORD": str(self.record),
                                                "FAKE_CLAUDE_STATE": str(self.tmp / "state.txt"),
                                                "FAKE_CLAUDE_MODE": "structured",
                                                "FAKE_CLAUDE_RESPONSE": json.dumps(SHEET_ANSWER),
                                                "FAKE_CLAUDE_LOGGED_IN": "1"})
        self.env.start()
        self.addCleanup(self.env.stop)

    def make(self, cli=None, **kw):
        eng = engine.ClaudeCliEngine({"engine": "claude_cli", "model_cli": "opus", "parallel_requests": 3},
                                     ai_log_dir=self.tmp / "ai", cli=cli or [sys.executable, str(FAKE_PY)], **kw)
        self.waits = []
        eng._sleep = self.waits.append
        return eng

    def calls(self) -> list[dict]:
        if not self.record.exists():
            return []
        return [json.loads(line) for line in self.record.read_text(encoding="utf-8").splitlines() if line]

    def run_sheet(self, eng, images=(), **kw):
        return eng.run(system=self.SYSTEM, prompt=self.PROMPT, images=images, schema=schemas.SHEET_SCAN,
                       tag="sheet_scan_002", **kw)

    @staticmethod
    def opt(argv, name):
        return argv[argv.index(name) + 1]

    def test_args_stdin_and_image_copies(self):
        img1, img2 = self.image("src dir/sheet 1.jpg"), self.image("src dir/sheet_2.png", PNG)
        eng = self.make()
        self.assertEqual(self.run_sheet(eng, images=[img1, img2], effort="xhigh"), SHEET_ANSWER)
        (call,) = self.calls()
        argv = call["argv"]
        self.assertEqual(argv[0], "-p")
        self.assertEqual(self.opt(argv, "--output-format"), "json")
        self.assertEqual(json.loads(self.opt(argv, "--json-schema")), schemas.SHEET_SCAN)
        self.assertEqual(self.opt(argv, "--tools"), "Read")
        # no allow rule (it approved Read of ANY file) and the file tools confined to the request folder
        self.assertNotIn("--allowedTools", argv)
        self.assertIn("--restricted", argv)
        for flag in ("--no-session-persistence", "--safe-mode", "--strict-mcp-config"):
            self.assertIn(flag, argv)
        self.assertEqual(self.opt(argv, "--permission-prompts"), "none")
        self.assertEqual(self.opt(argv, "--model"), "opus")
        self.assertEqual(self.opt(argv, "--effort"), "xhigh")
        self.assertEqual(self.opt(argv, "--system-prompt"), self.SYSTEM)     # multi-line arg arrives intact
        self.assertNotIn("--system-prompt-file", argv)
        req_dir = Path(call["cwd"])
        self.assertEqual(Path(self.opt(argv, "--add-dir")), req_dir)
        self.assertEqual(req_dir.parent, self.tmp / "ai")
        self.assertRegex(req_dir.name, r"^cli_\d{4}$")
        self.assertNotIn(self.PROMPT, argv)                                   # prompt never on the command line
        # images copied with short names, byte for byte
        self.assertEqual(call["files"]["img_01.jpg"], sha1(JPEG))
        self.assertEqual(call["files"]["img_02.png"], sha1(PNG))
        # the prompt arrives on stdin (UTF-8) with the image list and the Read instruction
        stdin = call["stdin"]
        self.assertIn("Image 1: img_01.jpg", stdin)
        self.assertIn("Image 2: img_02.png", stdin)
        self.assertIn(str(req_dir / "img_01.jpg"), stdin)
        self.assertIn("Read tool", stdin)
        self.assertTrue(stdin.endswith(self.PROMPT))
        self.assertLess(stdin.index("Read tool"), stdin.index(self.PROMPT))
        # copies removed afterwards, request text kept
        self.assertFalse((req_dir / "img_01.jpg").exists())
        self.assertTrue((req_dir / "prompt.txt").is_file())
        self.assertTrue((req_dir / "stdout_1.json").is_file())

    def test_cmd_wrapper_reads_system_prompt_from_file(self):
        img = self.image("a.jpg")
        eng = self.make(cli=str(FAKE_CMD))
        self.assertEqual(eng.cli_command(), [str(FAKE_CMD)])
        self.assertEqual(self.run_sheet(eng, images=[img]), SHEET_ANSWER)
        (call,) = self.calls()
        argv = call["argv"]
        self.assertNotIn("--system-prompt", argv)
        self.assertEqual(call["system_prompt_file"], self.SYSTEM)
        self.assertEqual(json.loads(self.opt(argv, "--json-schema")), schemas.SHEET_SCAN)
        self.assertTrue(call["stdin"].endswith(self.PROMPT))
        self.assertEqual(call["files"]["img_01.jpg"], sha1(JPEG))

    def test_result_text_parsed_when_no_structured_output(self):
        os.environ["FAKE_CLAUDE_MODE"] = "result_text"
        self.assertEqual(self.run_sheet(self.make()), SHEET_ANSWER)

    def test_minimal_answer_from_schema(self):
        del os.environ["FAKE_CLAUDE_RESPONSE"]
        out = self.make().run(system="s", prompt="p", schema=schemas.REFINE, tag="refine_I01")
        self.assertEqual(out, schemas.minimal_object(schemas.REFINE))

    def test_not_logged_in(self):
        os.environ["FAKE_CLAUDE_MODE"] = "not_logged_in"
        with self.assertRaises(engine.NotConfigured) as cm:
            self.run_sheet(self.make())
        self.assertIn("تسجيل الدخول", cm.exception.message_ar)
        self.assertIn("Not logged in", cm.exception.detail)
        self.assertEqual(len(self.calls()), 1)

    def test_transient_error_retried(self):
        os.environ["FAKE_CLAUDE_MODE"] = "api_error_once"
        eng = self.make()
        self.assertEqual(self.run_sheet(eng), SHEET_ANSWER)
        self.assertEqual(len(self.calls()), 2)
        self.assertEqual(len(self.waits), 1)

    def test_crash_retried_then_error(self):
        os.environ["FAKE_CLAUDE_MODE"] = "garbage"
        eng = self.make(retries=1)
        with self.assertRaises(engine.EngineError) as cm:
            self.run_sheet(eng)
        self.assertEqual(cm.exception.message_ar, engine.AR["cli_failed"])
        self.assertIn("fake crash", cm.exception.detail)
        self.assertEqual(len(self.calls()), 2)

    def test_refusal(self):
        os.environ["FAKE_CLAUDE_MODE"] = "refusal"
        with self.assertRaises(engine.RefusalError):
            self.run_sheet(self.make())
        self.assertEqual(len(self.calls()), 1)

    def test_usage_limit_not_retried(self):
        os.environ["FAKE_CLAUDE_MODE"] = "usage_limit"
        with self.assertRaises(engine.EngineError) as cm:
            self.run_sheet(self.make())
        self.assertEqual(cm.exception.message_ar, engine.AR["cli_limit"])
        self.assertEqual(len(self.calls()), 1)

    def test_invalid_answer_asked_again(self):
        os.environ["FAKE_CLAUDE_MODE"] = "invalid_once"
        self.assertEqual(self.run_sheet(self.make()), SHEET_ANSWER)
        self.assertEqual(len(self.calls()), 2)
        os.environ["FAKE_CLAUDE_MODE"] = "invalid"
        with self.assertRaises(engine.EngineError) as cm:
            self.run_sheet(self.make(), use_cache=False)    # the good answer above is cached
        self.assertEqual(cm.exception.message_ar, engine.AR["invalid"])
        self.assertEqual(len(self.calls()), 4)

    def test_usage_accounting(self):
        eng = self.make()
        self.run_sheet(eng)
        self.run_sheet(eng, use_cache=False)
        u = eng.usage
        self.assertEqual((u["input_tokens"], u["output_tokens"], u["requests"]), (2400, 600, 2))
        self.assertEqual(u["usd"], 0.0)                                       # subscription: not billed
        self.assertAlmostEqual(u["usd_equivalent"], 0.0246)
        self.assertAlmostEqual(eng.costs()["usd_equivalent"], 0.0246)

    def test_cache_skips_second_cli_run(self):
        eng = self.make()
        self.run_sheet(eng)
        self.run_sheet(eng)
        self.assertEqual(len(self.calls()), 1)

    def test_timeout_kills_and_gives_up(self):
        os.environ["FAKE_CLAUDE_MODE"] = "sleep"
        os.environ["FAKE_CLAUDE_SLEEP"] = "30"
        eng = self.make(timeout=3.0)
        t0 = time.monotonic()
        with self.assertRaises(engine.EngineError) as cm:
            self.run_sheet(eng)
        self.assertEqual(cm.exception.message_ar, engine.AR["cli_timeout"])
        self.assertLess(time.monotonic() - t0, 25)
        # one retry after the first timeout, then give up (counted by the engine: under heavy load the
        # fake may be killed before it records its own call)
        (log,) = (self.tmp / "ai").glob("0*_sheet_scan_002.json")
        rec = json.loads(log.read_text(encoding="utf-8"))
        self.assertEqual([a.get("error", "")[:7] for a in rec["attempts"]], ["timeout", "timeout"])
        self.assertLessEqual(len(self.calls()), 2)

    def test_cancel_kills_running_cli(self):
        os.environ["FAKE_CLAUDE_MODE"] = "sleep"
        os.environ["FAKE_CLAUDE_SLEEP"] = "30"
        progress = util.Progress("review")
        threading.Timer(1.0, progress.cancel).start()
        t0 = time.monotonic()
        with self.assertRaises(util.Cancelled):
            self.run_sheet(self.make(), progress=progress)
        self.assertLess(time.monotonic() - t0, 15)
        self.assertEqual(progress.state, "cancelled")

    def test_parallel_requests_get_separate_folders(self):
        eng = self.make()
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
            futs = [ex.submit(eng.run, system="s", prompt=f"p{i}", schema=schemas.SHEET_SCAN, tag=f"t{i}")
                    for i in range(2)]
            for f in futs:
                self.assertEqual(f.result(), SHEET_ANSWER)
        dirs = {c["cwd"] for c in self.calls()}
        self.assertEqual(len(dirs), 2)
        self.assertEqual(len(list((self.tmp / "ai").glob("0*_t*.json"))), 2)

    def test_check_logged_in_and_out(self):
        eng = self.make()
        ok, msg = eng.check()
        self.assertTrue(ok)
        self.assertIn("اشتراك Claude", msg)
        self.assertEqual(eng.status["authMethod"], "claude.ai")
        os.environ["FAKE_CLAUDE_LOGGED_IN"] = "0"
        self.assertEqual(eng.check(), (False, engine.AR["cli_login"]))
        self.assertEqual(self.make(cli=str(FAKE_CMD)).check(), (False, engine.AR["cli_login"]))

    def test_missing_cli(self):
        eng = self.make(cli=str(self.tmp / "no_such_claude.exe"))
        self.assertEqual(eng.check(), (False, engine.AR["cli_missing"]))
        with self.assertRaises(engine.NotConfigured):
            self.run_sheet(eng)
        eng = engine.ClaudeCliEngine({"engine": "claude_cli", "cli_path": ""})
        with mock.patch.object(engine.config, "tools", return_value={"claude": None}):
            self.assertIsNone(eng.cli_command())
            self.assertEqual(eng.check(), (False, engine.AR["cli_missing"]))
            with self.assertRaises(engine.NotConfigured) as cm:
                self.run_sheet(eng)
            self.assertEqual(cm.exception.message_ar, engine.AR["cli_missing"])

    def test_cli_path_setting_is_started_as_it_is(self):
        eng = engine.ClaudeCliEngine({"engine": "claude_cli", "cli_path": str(FAKE_CMD)})
        self.assertEqual(eng.cli_command(), [str(FAKE_CMD)])
        self.assertTrue(eng.check()[0])
        # a script is never run with sys.executable (in FamilyFilm.exe that is the program itself)
        eng = engine.ClaudeCliEngine({"engine": "claude_cli", "cli_path": str(FAKE_PY)})
        self.assertEqual(eng.cli_command(), [str(FAKE_PY)])

    def test_max_parallel_capped_at_two(self):
        self.assertEqual(self.make().max_parallel, 2)

    def test_cli_result_classification(self):
        k = engine._cli_kind
        self.assertEqual(k({"type": "result", "subtype": "success", "is_error": False, "result": "x"}), "ok")
        self.assertEqual(k({"is_error": True, "result": "Not logged in · Please run /login"}), "login")
        self.assertEqual(k({"is_error": True, "result": "Invalid API key · Fix external API key"}), "login")
        self.assertEqual(k({"is_error": True, "result": "Claude AI usage limit reached|1767225600"}), "limit")
        self.assertEqual(k({"is_error": True, "result": "API Error: 529 overloaded", "api_error_status": 529}),
                         "transient")
        self.assertEqual(k({"is_error": True, "subtype": "error_max_structured_output_retries"}), "schema")
        self.assertEqual(k({"is_error": False, "subtype": "success", "stop_reason": "refusal", "result": ""}),
                         "refusal")

    @staticmethod
    def real(name, **overrides) -> dict:
        """A real Claude Code 2.1.330 result (tests/fixtures/cli_2_1_330), optionally changed."""
        res = json.loads((CLI_RESULTS / name).read_text(encoding="utf-8"))
        res.update(overrides)
        return res

    def test_cli_result_classification_2_1_330(self):
        """The typed fields of the real results come first; a network failure is never
        a refusal; the 2.1.330 subscription-limit wording and 429s are recognised."""
        k, real = engine._cli_kind, self.real
        self.assertEqual(k(real("connection_refused.json")), "connection")
        self.assertEqual(k(real("refusal_safeguards.json")), "refusal")
        self.assertEqual(k(real("api_key_rate_limit_429.json")), "rate_limit")
        self.assertEqual(k(real("status_400.json")), "transient")
        self.assertEqual(k(real("structured_ok.json")), "ok")
        # network failures without the typed kind (older CLIs, untyped errors) - 'refused' is not a refusal
        for text in ("API Error: Connection refused — a firewall or proxy may be blocking it (ECONNREFUSED)",
                     "API Error: Couldn't connect through your proxy (ERR_PROXY_TUNNEL) — the proxy refused the "
                     "tunnel: check its credentials and that it allows this host",
                     "API Error: Unable to connect to API (ECONNRESET)",
                     "API Error: Can't reach the API server — check your internet or DNS (ENOTFOUND)"):
            self.assertEqual(k({"is_error": True, "subtype": "success", "terminal_reason": "api_error",
                                "result": text}), "connection", text)
        # subscription limits: "You've hit your <label> · resets ..." (labels of the 2.1.330 binary)
        for label in ("5-hour limit", "weekly limit", "Opus limit", "Sonnet limit", "Fable limit",
                      "usage credit limit", "monthly spend limit"):
            text = f"You've hit your {label} · resets 3pm (Asia/Riyadh)"
            self.assertEqual(k({"is_error": True, "result": text}), "limit", text)
            self.assertEqual(k({"is_error": True, "result": text.replace("'", "’")}), "limit", text)
            self.assertEqual(k(real("api_key_rate_limit_429.json", result=text)), "limit", text)
        self.assertEqual(k(real("api_key_rate_limit_429.json", result="x", api_error="usage_limit_reached")), "limit")
        # usage credits, spend limits, credit balance
        self.assertEqual(k(real("api_key_rate_limit_429.json", result="Fable 5 requires usage credits.",
                                api_error="model_requires_usage_credits")), "credits")
        self.assertEqual(k({"is_error": True, "result": "You're out of usage credits. Switch to another model"}),
                         "credits")
        self.assertEqual(k(real("api_key_rate_limit_429.json", api_error_code="enforced_spend_limit_reached")),
                         "spend")
        self.assertEqual(k(real("status_400.json", result="Credit balance is too low")), "spend")
        self.assertEqual(k(real("status_400.json", api_error_status=402)), "spend")
        # credentials, an outdated CLI, a safety monitor
        self.assertEqual(k(real("connection_refused.json", api_error="api_key_auth_disabled", result="x")), "login")
        self.assertEqual(k(real("status_400.json", api_error="claude_code_version_too_old")), "outdated")
        self.assertEqual(k(real("connection_refused.json", api_error="safety_monitor_blocked", result="x")),
                         "refusal")
        self.assertEqual(k({"is_error": True, "result": "API Error: 500 internal", "api_error_status": 500}),
                         "transient")

    def replay(self, name, **overrides) -> None:
        """Make the fake CLI print a real 2.1.330 result (optionally changed)."""
        path = self.tmp / f"replay_{name}"
        path.write_text(json.dumps(self.real(name, **overrides), ensure_ascii=False), encoding="utf-8")
        os.environ["FAKE_CLAUDE_MODE"] = "replay"
        os.environ["FAKE_CLAUDE_REPLAY"] = str(path)

    def test_connection_failure_is_retried_and_never_a_refusal(self):
        """The real 'API Error: Connection refused' result is retried with backoff and ends
        with AR["connection"] (a failed request the pipeline asks again), not with RefusalError (which the
        pipeline stores as a final answer and reports as 'Claude refused to review this part')."""
        self.replay("connection_refused.json")
        eng = self.make(retries=2)
        with self.assertRaises(engine.EngineError) as cm:
            self.run_sheet(eng)
        self.assertNotIsInstance(cm.exception, engine.RefusalError)
        self.assertEqual(cm.exception.message_ar, engine.AR["connection"])
        self.assertIn("Connection refused", cm.exception.detail)
        self.assertEqual(len(self.calls()), 3)
        self.assertEqual(len(self.waits), 2)
        (log,) = (self.tmp / "ai").glob("0*_sheet_scan_002.json")
        rec = json.loads(log.read_text(encoding="utf-8"))
        self.assertEqual((rec["status"], rec["attempts"][0]["kind"]), ("error", "connection"))

    def test_real_refusal_result_is_a_refusal(self):
        self.replay("refusal_safeguards.json")
        with self.assertRaises(engine.RefusalError):
            self.run_sheet(self.make())
        self.assertEqual(len(self.calls()), 1)

    def test_subscription_limit_stops_at_once(self):
        """'You've hit your 5-hour limit' is the usage limit (stop, resume later), not a
        transient error retried 4 times and reported as 'Claude Code failed'."""
        self.replay("api_key_rate_limit_429.json", result="You've hit your 5-hour limit · resets 3pm",
                    api_error="usage_limit_reached")
        with self.assertRaises(engine.EngineError) as cm:
            self.run_sheet(self.make())
        self.assertEqual(cm.exception.message_ar, engine.AR["cli_limit"])
        self.assertEqual(len(self.calls()), 1)

    def test_api_key_rate_limit_ends_with_the_rate_limit_message(self):
        self.replay("api_key_rate_limit_429.json")
        eng = self.make(retries=1)
        with self.assertRaises(engine.EngineError) as cm:
            self.run_sheet(eng)
        self.assertEqual(cm.exception.message_ar, engine.AR["rate_limit"])
        self.assertEqual((len(self.calls()), len(self.waits)), (2, 1))

    def test_spend_limit_and_usage_credits_stop_at_once(self):
        cases = [(dict(api_error_code="enforced_spend_limit_reached"), engine.AR["spend_limit"]),
                 (dict(result="Credit balance is too low", api_error_status=400), engine.AR["spend_limit"]),
                 (dict(result="Fable 5 requires usage credits.", api_error="model_requires_usage_credits"),
                  engine.AR["cli_credits"])]
        for n, (overrides, want) in enumerate(cases, 1):
            self.replay("api_key_rate_limit_429.json", **overrides)
            with self.assertRaises(engine.EngineError) as cm:
                self.run_sheet(self.make(), use_cache=False)
            self.assertEqual(cm.exception.message_ar, want, overrides)
            self.assertEqual(len(self.calls()), n)                       # one CLI run each

    def test_outdated_cli_is_not_configured(self):
        self.replay("status_400.json", api_error="claude_code_version_too_old",
                    result="API Error: Claude Code 2.1.330 is too old for this model")
        with self.assertRaises(engine.NotConfigured) as cm:
            self.run_sheet(self.make())
        self.assertEqual(cm.exception.message_ar, engine.AR["cli_outdated"])

    def test_network_error_text(self):
        self.assertTrue(engine.is_network_error_text("success/api_error: API Error: Connection refused — a "
                                                     "firewall or proxy may be blocking it (ECONNREFUSED)"))
        self.assertTrue(engine.is_network_error_text("RemoteProtocolError: peer closed connection"))
        self.assertFalse(engine.is_network_error_text("success/api_error: API Error: Opus 5.5's safeguards flagged "
                                                      "this message"))
        self.assertFalse(engine.is_network_error_text("stop_reason=refusal category=cyber"))
        self.assertFalse(engine.is_network_error_text(None))


# ============================================================================= mock engine and factory

class MockEngineTests(TempDirCase):
    def test_fixture_by_tag_and_family(self):
        eng = engine.MockEngine(fixtures_dir=FIXTURES / "mock_ai")
        out = eng.run(system="s", prompt="p", schema=schemas.SHEET_SCAN, tag="example_sheet_scan")
        self.assertEqual(out["findings"][0]["category"], "kissing")
        out = eng.run(system="s", prompt="p", schema=schemas.REFINE, tag="example_refine_007")
        self.assertTrue(out["is_unsuitable"])
        self.assertEqual(out["start_label"], "00:00:11.011")
        out = eng.run(system="s", prompt="p", schema=schemas.SUBTITLE_SCAN, tag="example_subtitle_scan")
        self.assertEqual(out["findings"][0]["category"], "language")
        self.assertEqual([c["tag"] for c in eng.calls], ["example_sheet_scan", "example_refine_007",
                                                        "example_subtitle_scan"])

    def test_minimal_object_when_nothing_canned(self):
        eng = engine.MockEngine(fixtures_dir=self.tmp)
        self.assertEqual(eng.run(system="s", prompt="p", schema=schemas.SHEET_SCAN, tag="sheet_scan_003"),
                         {"findings": [], "sheet_notes_ar": ""})
        self.assertFalse(eng.run(system="s", prompt="p", schema=schemas.REFINE, tag="refine_I01")["is_unsuitable"])
        eng = engine.MockEngine()                       # no folder given: no file is read (not even the tests')
        self.assertIsNone(eng.fixtures_dir)
        self.assertEqual(eng.run(system="s", prompt="p", schema=schemas.SHEET_SCAN, tag="example_sheet_scan"),
                         {"findings": [], "sheet_notes_ar": ""})

    def test_dict_callable_and_exception_responses(self):
        seen = []

        def refine(**kw):
            seen.append(kw["tag"])
            return dict(json.loads((FIXTURES / "mock_ai" / "example_refine.json").read_text(encoding="utf-8")),
                        severity="severe")

        eng = engine.MockEngine(responses={"sheet_scan": SHEET_ANSWER, "refine": refine,
                                           "subtitle_scan_002": engine.RefusalError(category="other")},
                                fixtures_dir=self.tmp)
        self.assertEqual(eng.run(system="s", prompt="p", schema=schemas.SHEET_SCAN, tag="sheet_scan_004"),
                         SHEET_ANSWER)
        self.assertEqual(eng.run(system="s", prompt="p", schema=schemas.REFINE, tag="refine_12")["severity"],
                         "severe")
        self.assertEqual(seen, ["refine_12"])
        with self.assertRaises(engine.RefusalError):
            eng.run(system="s", prompt="p", schema=schemas.SUBTITLE_SCAN, tag="subtitle_scan_002")

    def test_single_callable_and_invalid_canned_answer(self):
        eng = engine.MockEngine(responses=lambda **kw: {"lines": [{"n": 1, "text": kw["tag"]}]})
        self.assertEqual(eng.run(system="s", prompt="p", schema=schemas.TRANSLATE_BATCH, tag="tr_1"),
                         {"lines": [{"n": 1, "text": "tr_1"}]})
        eng = engine.MockEngine(responses={"x": {"bad": True}}, fixtures_dir=self.tmp)
        with self.assertRaises(engine.EngineError):
            eng.run(system="s", prompt="p", schema=schemas.TRANSLATE_BATCH, tag="x")

    def test_check_and_answers_are_copies(self):
        eng = engine.MockEngine(responses={"t": SHEET_ANSWER})
        self.assertTrue(eng.check()[0])
        out = eng.run(system="s", prompt="p", schema=schemas.SHEET_SCAN, tag="t")
        out["findings"].clear()
        self.assertEqual(len(SHEET_ANSWER["findings"]), 1)

    def test_logs_mock_calls(self):
        eng = engine.MockEngine(ai_log_dir=self.tmp / "ai", fixtures_dir=self.tmp)
        eng.run(system="s", prompt="p", schema=schemas.SHEET_SCAN, tag="sheet_scan_001")
        self.assertEqual(len(list((self.tmp / "ai").glob("0001_sheet_scan_001.json"))), 1)
        self.assertFalse((self.tmp / "ai" / "cache").exists())


class MakeEngineTests(unittest.TestCase):
    def test_kinds(self):
        e = engine.make_engine({"engine": "mock"})
        self.assertIsInstance(e, engine.MockEngine)
        self.assertEqual((e.name, e.model), ("mock", "mock"))
        e = engine.make_engine({"engine": "claude_cli"})
        self.assertIsInstance(e, engine.ClaudeCliEngine)
        self.assertEqual((e.name, e.model), ("claude_cli", "opus"))
        e = engine.make_engine({"engine": "anthropic", "api_key": ""})       # no key: still constructed
        self.assertIsInstance(e, engine.AnthropicEngine)
        self.assertEqual((e.name, e.model, e.max_parallel), ("anthropic", "claude-opus-5-5", 3))
        self.assertIsInstance(engine.make_engine({}), engine.AnthropicEngine)

    def test_unknown_engine(self):
        with self.assertRaises(engine.EngineError) as cm:
            engine.make_engine({"engine": "gpt"})
        self.assertIn("gpt", cm.exception.message_ar)

    def test_error_classes(self):
        self.assertTrue(issubclass(engine.RefusalError, engine.EngineError))
        self.assertTrue(issubclass(engine.NotConfigured, engine.EngineError))
        e = engine.EngineError("رسالة")
        self.assertEqual((e.message_ar, str(e)), ("رسالة", "رسالة"))

    def test_price_helpers(self):
        self.assertEqual(engine.price_for("claude-opus-5-5")[:2], (4.0, 20.0))
        self.assertEqual(engine.price_for("claude-sonnet-5-5")[:2], (2.0, 10.0))
        self.assertEqual(engine.price_for("claude-haiku-5-5")[:2], (0.10, 0.50))
        self.assertEqual(engine.price_for("sonnet")[:2], (2.0, 10.0))
        self.assertGreater(engine.estimate_image_tokens(1560, 696), 1000)
        self.assertLess(engine.estimate_image_tokens(4000, 3000), 1600)


# ============================================================================= report model

def item(**kw):
    base = {"category": "kissing", "severity": "moderate", "start": 10.0, "end": 20.0, "title_ar": "قبلة",
            "description_ar": "قبلة بين البطلين", "quotes": [], "thumbs": [], "confidence": 0.8,
            "source": "visual", "verified": False, "false_positive": False}
    base.update(kw)
    return base


class ReportTests(TempDirCase):
    def test_categories_and_groups_match_design(self):
        self.assertEqual(report.CATEGORIES, {
            "kissing": ("inappropriate", "قبلة"), "nudity": ("inappropriate", "عري"),
            "sexual": ("inappropriate", "محتوى جنسي"), "suggestive": ("inappropriate", "إيحاء"),
            "immodesty": ("inappropriate", "لبس غير محتشم"),
            "language": ("language", "ألفاظ"), "sexual_dialogue": ("language", "كلام جنسي/إيحاء لفظي"),
            "violence": ("violence", "عنف"), "gore": ("violence", "دموية"),
            "substance": ("fyi", "خمر/مخدرات"), "fyi": ("fyi", "للعلم")})
        self.assertEqual(report.GROUPS, {"inappropriate": "غير لائق", "language": "ألفاظ وكلام",
                                         "violence": "عنف", "fyi": "للعلم"})

    def test_normalize_item(self):
        it = report.normalize_item({"category": "gore", "group": "fyi", "severity": "extreme", "start": "12.5",
                                    "end": 3, "quotes": "one", "thumbs": ["kf\\s0\\a.jpg"], "confidence": 7,
                                    "source": "x", "custom": 1})
        self.assertEqual((it["group"], it["severity"], it["start"], it["end"]), ("violence", "moderate", 3.0, 12.5))
        self.assertEqual((it["quotes"], it["thumbs"], it["confidence"], it["source"]),
                         (["one"], ["kf/s0/a.jpg"], 1.0, "visual"))
        self.assertEqual(it["custom"], 1)
        self.assertEqual(report.normalize_item({"category": "??", "group": "violence"})["category"], "violence")
        self.assertEqual(report.normalize_item({"category": "??"})["category"], "fyi")

    def test_merge_overlap_and_gap(self):
        items = [item(start=10, end=20, quotes=["a"], thumbs=["t1"]),
                 item(start=21.5, end=25, category="nudity", severity="severe", title_ar="عري",
                      description_ar="عري جزئي", quotes=["a", "b"], thumbs=["t1", "t2"], source="subtitle",
                      verified=True, confidence=0.95),
                 item(start=27.6, end=30),                                   # 2.6 s after 25 -> separate
                 item(start=12, end=14, category="violence", title_ar="عنف")]  # other group -> separate
        before = json.dumps(items, ensure_ascii=False)
        merged = report.merge_items(items)
        self.assertEqual(json.dumps(items, ensure_ascii=False), before)         # inputs untouched
        self.assertEqual(len(merged), 3)
        m = merged[0]
        self.assertEqual((m["start"], m["end"], m["category"], m["severity"]), (10.0, 25.0, "nudity", "severe"))
        self.assertEqual(m["title_ar"], "قبلة، عري")
        self.assertEqual(m["description_ar"], "قبلة بين البطلين؛ عري جزئي")
        self.assertEqual((m["quotes"], m["thumbs"]), (["a", "b"], ["t1", "t2"]))
        self.assertEqual((m["source"], m["verified"], m["confidence"]), ("both", True, 0.95))
        self.assertEqual(merged[1]["group"], "violence")
        self.assertEqual((merged[2]["start"], merged[2]["end"]), (27.6, 30.0))

    def test_merge_keeps_the_categories_of_the_parts(self):
        """A merged item still says which categories it covers (the refine prompt names them)."""
        imm = item(start=100, end=110, category="immodesty", title_ar="لبس", description_ar="امرأة بملابس كاشفة")
        kis = item(start=112, end=115, category="kissing", severity="severe", title_ar="قبلة")
        (m,) = report.merge_items([imm, kis], gap=3.0)
        self.assertEqual((m["category"], m["categories"]), ("kissing", ["immodesty", "kissing"]))
        (m2,) = report.merge_items([m, item(start=116, end=118, category="suggestive")], gap=3.0)
        self.assertEqual(m2["categories"], ["immodesty", "kissing", "suggestive"])
        self.assertEqual(report.merge_items([imm])[0]["categories"], ["immodesty"])

    def test_source_timeline_shown_as_player_time(self):
        """Report times are source timestamps (keyframe labels, cuts); for a file whose
        container starts at 600 s (M2TS) the printed report shows them as a player does (t - 600)."""
        probe = {"path": "C:/m.m2ts", "duration": 3000.0, "start_time": 600.0, "video": {"codec": "h264"}}
        info = report.movie_info(probe)
        self.assertEqual(info["start_time"], 600.0)
        self.assertNotIn("start_time", report.movie_info(dict(probe, start_time=0.0)))
        rep = report.new_report(probe, report.assign_ids([item(start=605.33, end=607.29)]),
                                unreviewed=[{"start": 1200.0, "end": 1260.4, "reason_ar": "رفض"}])
        self.assertEqual(rep["movie"]["start_time"], 600.0)
        self.assertAlmostEqual(report.player_time(605.33, rep), 5.33)
        h = report.render_html(rep, self.tmp).read_text(encoding="utf-8")
        self.assertIn('title="0:00:05.330"><bdi dir="ltr">0:00:05</bdi>', h)
        self.assertIn('title="0:00:07.290"><bdi dir="ltr">0:00:08</bdi>', h)
        self.assertIn('من <bdi dir="ltr">0:10:00</bdi> إلى <bdi dir="ltr">0:11:01</bdi>', h)
        self.assertNotIn("0:10:05", h)

    def test_merge_exactly_two_seconds_and_false_positives(self):
        merged = report.merge_items([item(start=0, end=5), item(start=7, end=9)])
        self.assertEqual([(m["start"], m["end"]) for m in merged], [(0.0, 9.0)])
        merged = report.merge_items([item(start=0, end=5), item(start=3, end=9, false_positive=True)])
        self.assertEqual(len(merged), 2)

    def test_assign_ids(self):
        out = report.assign_ids([item(start=50, end=55), item(start=5, end=8), item(start=20, end=30)])
        self.assertEqual([(i["id"], i["start"]) for i in out], [("I01", 5.0), ("I02", 20.0), ("I03", 50.0)])
        many = report.assign_ids([item(start=i) for i in range(120)])
        self.assertEqual((many[0]["id"], many[-1]["id"]), ("I001", "I120"))

    def sample_report(self):
        items = report.assign_ids([
            item(start=10, end=20),
            item(start=40, end=42, category="language", severity="mild", source="subtitle", quotes=["Damn!"]),
            item(start=60, end=90, category="violence", severity="severe"),
            item(start=100, end=101, category="fyi", severity="mild", title_ar="غناء"),
            item(start=120, end=125, category="kissing", false_positive=True,
                 false_positive_reason_ar="عناق بين رجلين وليس قبلة"),
        ])
        return report.new_report({"path": "C:/Movies/Test [2000].mkv", "duration": 7000.0, "video": "HEVC"},
                                 items, engine="anthropic", model="claude-opus-5-5",
                                 costs={"input_tokens": 10, "output_tokens": 5, "usd": 1.23456})

    def test_select_items(self):
        rep = self.sample_report()
        ids = lambda xs: [x["id"] for x in xs]                                  # noqa: E731
        self.assertEqual(ids(report.select_items(rep, groups=report.OPTION_INAPPROPRIATE)), ["I01", "I02"])
        self.assertEqual(ids(report.select_items(rep, groups={"violence"})), ["I03"])
        self.assertEqual(ids(report.select_items(rep, groups="violence")), ["I03"])
        self.assertEqual(ids(report.select_items(rep, ids=["I04", "I01"])), ["I01", "I04"])
        self.assertEqual(ids(report.select_items(rep, ids=[])), [])
        self.assertEqual(ids(report.select_items(rep, ids=["I05"])), ["I05"])  # explicit tick of a dismissed one
        self.assertEqual(ids(report.select_items(rep, groups={"inappropriate"}, ids=["I03"])), ["I01", "I03"])
        self.assertEqual(ids(report.select_items(rep)), ["I01", "I02", "I03", "I04"])
        self.assertEqual(ids(report.select_items(rep["items"], groups={"fyi"})), ["I04"])

    def test_new_report_costs_and_summary(self):
        rep = self.sample_report()
        self.assertEqual(rep["version"], 1)
        self.assertEqual(rep["costs"], {"input_tokens": 10, "output_tokens": 5, "usd_estimate": 1.2346})
        self.assertIn("غير لائق: مشهد واحد", rep["summary_ar"])
        self.assertIn("ألفاظ وكلام: موضع واحد", rep["summary_ar"])
        self.assertIn("عنف: مشهد واحد (المدة 0:30)", rep["summary_ar"])
        rep2 = report.new_report({}, [], unreviewed=[{"start": 0, "end": 60, "reason_ar": "رفض"}])
        self.assertIn("لم يُعثر على أي مشهد", rep2["summary_ar"])
        self.assertIn("لم تتم مراجعة جزء واحد", rep2["summary_ar"])

    def test_count_ar(self):
        self.assertEqual([report.count_ar(n, "scene") for n in (1, 2, 3, 10, 11, 100)],
                         ["مشهد واحد", "مشهدان", "3 مشاهد", "10 مشاهد", "11 مشهدًا", "100 مشهدًا"])
        self.assertEqual(report.fmt_duration(65), "1:05")
        self.assertEqual(report.fmt_duration(3725), "1:02:05")

    def test_movie_info_from_probe(self):
        probe = {"path": "C:/m.mkv", "duration": 7384.25, "title": "Sample Film",
                 "video": {"codec": "hevc", "width": 3840, "height": 2160, "fps": 23.976, "hdr": "pq",
                           "dv": {"profile": 7, "el": True, "bl_compat": 6}},
                 "audio": [{}, {}], "subtitles": [{}]}
        info = report.movie_info(probe)
        self.assertEqual(info["video"], "HEVC 3840×2160 · 23.976 fps · HDR10 · Dolby Vision P7 (EL)")
        self.assertEqual((info["duration"], info["title"], info["audio_tracks"], info["subtitle_tracks"]),
                         (7384.25, "Sample Film", 2, 1))
        rep = report.new_report(probe, [])
        self.assertEqual(rep["movie"], info)
        h = report.render_html(rep, self.tmp).read_text(encoding="utf-8")
        self.assertIn('الصورة: <b><bdi dir="ltr">HEVC 3840×2160 · 23.976 fps · HDR10 · Dolby Vision P7 (EL)</bdi>', h)
        self.assertIn("مسارات الصوت: <b>2</b>", h)
        self.assertIn("الترجمات: <b>1</b>", h)

    def test_union_duration_and_stats(self):
        self.assertEqual(report.union_duration([item(start=0, end=10), item(start=5, end=12),
                                                item(start=20, end=21)]), 13.0)
        st = report.group_stats(self.sample_report())
        self.assertEqual(st["inappropriate"], {"count": 1, "duration": 10.0})   # false positive excluded
        self.assertEqual(st["violence"]["count"], 1)

    def test_save_and_load_roundtrip(self):
        rep = self.sample_report()
        rep["items"][0]["description_ar"] = "وصف عربي"
        path = report.save_report(self.tmp, rep)
        self.assertEqual(path, self.tmp / "report.json")
        raw = path.read_text(encoding="utf-8")
        self.assertIn("وصف عربي", raw)                                        # not \u-escaped
        self.assertTrue((self.tmp / "report.html").is_file())
        back = report.load_report(self.tmp)
        self.assertEqual(back["items"], rep["items"])
        self.assertEqual(back["costs"]["usd_estimate"], 1.2346)
        self.assertEqual(report.load_report(path)["model"], "claude-opus-5-5")
        self.assertIsNone(report.load_report(self.tmp / "missing"))
        util.write_json(self.tmp / "old" / "report.json", {"items": [{"category": "nudity", "start": 1,
                                                                       "end": 2}]})
        old = report.load_report(self.tmp / "old")
        self.assertEqual((old["unreviewed"], old["warnings_ar"], old["items"][0]["group"]), ([], [], "inappropriate"))

    def test_render_html(self):
        rep = self.sample_report()
        rep["items"][0]["thumbs"] = ["kf/s3/kf_00123.jpg", "kf/s3/kf_00124.jpg", "kf/s3/kf_00125.jpg"]
        rep["items"][0]["description_ar"] = "قبلة <script>alert(1)</script> & وصف"
        rep["unreviewed"] = [{"start": 3600.4, "end": 3720.2, "reason_ar": "امتنع Claude عن مراجعة هذا الجزء",
                              "kind": "sheet"}]
        rep["warnings_ar"] = ["لا توجد ترجمة نصية للفلم"]
        out = report.render_html(rep, self.tmp)
        self.assertEqual(out, self.tmp / "report.html")
        h = out.read_text(encoding="utf-8")
        self.assertTrue(h.startswith("<!doctype html>"))
        self.assertIn('<html lang="ar" dir="rtl">', h)
        self.assertIn('<meta charset="utf-8">', h)
        for label in ("<th>الصورة</th>", "<th>من</th>", "<th>إلى</th>", "<th>المدة</th>", "<th>الشدة</th>",
                      "<th>الوصف</th>", "تقرير مراجعة الفلم", "الملخص"):
            self.assertIn(label, h)
        for g in report.GROUPS.values():
            self.assertIn(f"<h2>{g} <span", h)
        self.assertIn('src="kf/s3/kf_00123.jpg"', h)
        self.assertIn('src="kf/s3/kf_00124.jpg"', h)
        self.assertNotIn("kf_00125.jpg", h)                                    # at most two thumbnails
        self.assertNotIn("<script>", h)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt; &amp; وصف", h)
        self.assertIn('<div class="q" dir="ltr">“Damn!”</div>', h)
        self.assertIn("أجزاء لم تتم مراجعتها (1)", h)
        self.assertIn('من <bdi dir="ltr">1:00:00</bdi> إلى <bdi dir="ltr">1:02:01</bdi>', h)
        self.assertIn("لا توجد ترجمة نصية للفلم", h)
        self.assertIn("مواضع فُحصت واستُبعدت", h)
        self.assertIn("عناق بين رجلين وليس قبلة", h)
        self.assertIn("@media print", h)
        self.assertIn("خفيف", h)
        self.assertIn("شديد", h)
        self.assertIn("Test [2000].mkv", h)
        self.assertIn("$1.23", h)
        self.assertNotRegex(h, r"<link|<script|https?://")                    # self-contained
        # from/to: floor the start, ceil the end
        self.assertIn('title="0:00:10.000"><bdi dir="ltr">0:00:10</bdi>', h)

    def test_render_html_prefix_and_empty(self):
        rep = report.new_report({}, [item(thumbs=["kf/s0/kf 01.jpg"])])
        h = report.render_html(rep, self.tmp, out_path=self.tmp / "x" / "r.html",
                               src_prefix="/api/file?job=abc&rel=").read_text(encoding="utf-8")
        self.assertIn('src="/api/file?job=abc&amp;rel=kf/s0/kf%2001.jpg"', h)
        self.assertIn("لم يُعثر على شيء في هذه الفئة.", h)


if __name__ == "__main__":
    unittest.main()
