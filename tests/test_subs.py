"""Tests for familyfilter.subs: srt.py, tracks.py, retime.py (docs/DESIGN.md §6).

Run from the program root:  .venv/Scripts/python.exe -m unittest tests.test_subs -v

The real-file tests (DESIGN §12, read-only, outputs go to temp folders) use the 4K Dolby Vision MP4
excerpt with 42 mov_text tracks (or FAMILYFILTER_TEST_MP4) and the reference long movie's sidecar SRT; they are
skipped when the files are not present. Synthetic media (MKV with SRT / legacy-encoded SRT / ASS /
PGS / font / cover) is created here with ffmpeg lavfi.

Isolation (DESIGN §10): ffmpeg is resolved with the real environment first, then APPDATA and
LOCALAPPDATA point at a temporary folder (with ``ffmpeg_dir`` in its settings) for the whole module.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import struct
import tempfile
import time
import unittest
from pathlib import Path

from familyfilter import config, util
from familyfilter.subs import retime, srt, tracks
from familyfilter.subs.srt import Cue

import tests  # noqa: E402  (real media locations, the test language)
REAL_MP4 = tests.REAL_MP4                                   # tests/media/hdr_dv_excerpt.mp4 or FAMILYFILTER_TEST_MP4
LONG_MOVIE = tests.LONG_MOVIE                                  # the reference long movie and its sidecar SRT
LONG_MOVIE_SRT = tests.LONG_MOVIE_SRT
LONG_MOVIE_DIR = LONG_MOVIE.parent
RLE = util.RLE
ARABIC_RE = re.compile(r"[\u0600-\u06FF]")

TOOLS: dict = {}
HAVE_FF = False
_SAVED_ENV: dict = {}
_HOME: Path | None = None


def setUpModule():
    global TOOLS, HAVE_FF, _HOME
    TOOLS = config.tools()                       # resolved with the real environment (DESIGN \u00A710)
    HAVE_FF = bool(TOOLS.get("ffmpeg") and TOOLS.get("ffprobe"))
    _HOME = Path(tempfile.mkdtemp(prefix="subs_home_"))
    for key in ("APPDATA", "LOCALAPPDATA"):
        _SAVED_ENV[key] = os.environ.get(key)
        os.environ[key] = str(_HOME / key)
    if HAVE_FF:                                  # isolated settings that still find the same ffmpeg
        cfg = config.load()
        cfg["ffmpeg_dir"] = str(Path(TOOLS["ffmpeg"]).parent)
        config.save(cfg)
        TOOLS = config.tools()


def tearDownModule():
    for key, value in _SAVED_ENV.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    config.tools(refresh=True)
    if _HOME is not None:
        shutil.rmtree(_HOME, ignore_errors=True)


def require_ffmpeg(*paths: Path) -> None:
    """Skip the calling test class when ffmpeg or a real test file is missing."""
    if not HAVE_FF:
        raise unittest.SkipTest("ffmpeg/ffprobe not found")
    for p in paths:
        if not Path(p).is_file():
            raise unittest.SkipTest(f"test file not available: {p}")


# ============================================================================ helpers

def mini_probe(path) -> dict:
    """The parts of media.probe() (DESIGN §3.1) this module uses, straight from ffprobe."""
    rc, out, err = util.run_text([TOOLS["ffprobe"], "-v", "error", "-show_format", "-show_streams",
                                  "-show_chapters", "-of", "json", str(path)])
    assert rc == 0, err
    d = json.loads(out)
    p = {"path": str(path), "duration": float(d["format"].get("duration") or 0), "subtitles": [],
         "attachments": [], "chapters": [{"start": float(c["start_time"]), "end": float(c["end_time"]),
                                          "title": c.get("tags", {}).get("title", "")}
                                         for c in d.get("chapters", [])]}
    for s in d["streams"]:
        disp, tags = s.get("disposition", {}), s.get("tags", {})
        title = tags.get("title") or ""
        if s["codec_type"] == "subtitle":
            p["subtitles"].append({
                "index": s["index"], "codec": s.get("codec_name"),
                "text": s.get("codec_name") in tracks.TEXT_CODECS,
                "language": tags.get("language"), "title": title or None,
                "forced": bool(disp.get("forced")),
                "hearing_impaired": bool(disp.get("hearing_impaired")) or "SDH" in title,
                "default": bool(disp.get("default")), "cues": None})
        elif s["codec_type"] == "attachment" or disp.get("attached_pic"):
            p["attachments"].append({"index": s["index"], "codec": s.get("codec_name"),
                                     "filename": tags.get("filename"), "mimetype": tags.get("mimetype"),
                                     "attached_pic": bool(disp.get("attached_pic"))})
    return p


def make_plan(removals, end=None) -> list[dict]:
    """Cut plan like edit/cutter.build_plan (port of the reference build_plan).

    removals: [(V, R)] in source order; V=0 → removal from the start (first segment starts at R);
    R=None → removal to the end (the last segment ends at V). Early outpoint = V - 0.02,
    resume keyframe pts-dts = 0.042.
    """
    segs, prev_inp, prev_delta = [], None, None
    for k, (v, r) in enumerate(removals):
        if k == 0 and v <= 0:
            prev_inp, prev_delta = r, 0.042
            continue
        segs.append(dict(inp=prev_inp, outp=round(v - 0.02, 6), vis_end=v, in_delta=prev_delta,
                         in_type="IDR" if prev_inp is not None else None))
        if r is None:
            break
        prev_inp, prev_delta = r, 0.042
    else:
        segs.append(dict(inp=prev_inp, outp=end, vis_end=end, in_delta=prev_delta,
                         in_type="CRA" if prev_inp is not None else None))
    total = 0.0
    for i, s in enumerate(segs):
        s["S"] = round(total, 6)
        if s["outp"] is not None:
            nxt = segs[i + 1] if i + 1 < len(segs) else None
            gap = (nxt["in_delta"] + 0.002) if nxt is not None and nxt["in_delta"] is not None else 0.0
            s["D"] = round(s["outp"] - (s["inp"] or 0.0) + gap, 6)
            total += s["D"]
    return segs


# ---- PGS segments (crafted bytes) -------------------------------------------------------

def pg(pts: int, dts: int, typ: int, payload: bytes = b"") -> bytes:
    return b"PG" + struct.pack(">II", pts, dts) + bytes([typ]) + struct.pack(">H", len(payload)) + payload


def pcs_payload(comp: int, state: int, nobj: int) -> bytes:
    p = struct.pack(">HHBHBBBB", 1920, 1080, 0x10, comp, state, 0, 0, nobj)
    for k in range(nobj):
        p += struct.pack(">HBBHH", k, 0, 0, 100, 900)          # object id, window id, flags, x, y
    return p


WDS = bytes([1]) + struct.pack(">BHHHH", 0, 100, 900, 200, 50)
PDS = bytes([0, 0]) + bytes([1, 235, 128, 128, 255])
_RLE_DATA = struct.pack(">HH", 8, 1) + bytes([1] * 8) + bytes([0, 0])
ODS = struct.pack(">HBB", 0, 0, 0xC0) + len(_RLE_DATA).to_bytes(3, "big") + _RLE_DATA


def display_set(t: float, comp: int, state: int, nobj: int) -> bytes:
    """PCS + WDS (+ PDS + ODS for a picture) + END. DTS precede PTS; the ODS has its own PTS
    offset; the END has dts 0 (as many real files) — offsets must survive retiming."""
    p = int(round(t * 90000))
    out = pg(p, p - 900, 0x16, pcs_payload(comp, state, nobj)) + pg(p, p - 900, 0x17, WDS)
    if nobj:
        out += pg(p - 450, p - 1800, 0x14, PDS) + pg(p - 450, p - 1350, 0x15, ODS)
    return out + pg(p, 0, 0x80)


def sup_times(path) -> list[tuple[float, int]]:
    """[(set time s, objects)] of a .sup file."""
    return [(round(retime._ds_info(ds)[0], 4), retime._ds_info(ds)[1]) for ds in retime.read_sup(path)]


SAMPLE_ASS = """[Script Info]
; Script generated by hand
Title: test, with comma
ScriptType: v4.00+
PlayResX: 384
PlayResY: 288

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1
Style: Sign,Arial,16,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,8,10,10,10,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:01.00,0:00:02.50,Default,,0,0,0,,Hello, {\\i1}styled{\\i0} world
Dialogue: 0,0:00:03.00,0:00:04.20,Default,Bob,0,0,0,,Line one\\NLine two
Comment: 0,0:00:05.00,0:00:06.00,Default,,0,0,0,,a comment, not shown
Dialogue: 1,0:00:06.00,0:00:06.04,Sign,,0,0,0,,{\\pos(10,10)}one frame sign
Dialogue: 0,0:00:07.00,0:00:08.00,Sign,,0,0,0,,{\\p1}m 0 0 l 100 0 100 100 0 100{\\p0}

[Fonts]
fontname: test.ttf
M8V0;
"""


# ============================================================================ srt.py

class TestSrtParse(unittest.TestCase):
    def test_basic_bom_crlf(self):
        text = "\ufeff1\r\n00:00:01,000 --> 00:00:02,500\r\nHello\r\nworld\r\n\r\n2\r\n00:01:02,003 --> 01:00:00,000\r\nBye\r\n"
        cues = srt.parse_srt_text(text)
        self.assertEqual(cues, [Cue(1.0, 2.5, "Hello\nworld"), Cue(62.003, 3600.0, "Bye")])

    def test_missing_blank_lines_and_dot_millis(self):
        text = "1\n00:00:01.000 --> 00:00:02.000\nOne\n2\n00:00:03.5 --> 00:00:04.25\nTwo\nlines\n3\n00:00:05,000 --> 00:00:06,000\nThree"
        cues = srt.parse_srt_text(text)
        self.assertEqual([c.text for c in cues], ["One", "Two\nlines", "Three"])
        self.assertAlmostEqual(cues[1].start, 3.5)
        self.assertAlmostEqual(cues[1].end, 4.25)

    def test_numbers_optional_and_numeric_text(self):
        unnumbered = "00:00:01,000 --> 00:00:02,000\n42\n\n00:00:03,000 --> 00:00:04,000\nnext\n"
        self.assertEqual([c.text for c in srt.parse_srt_text(unnumbered)], ["42", "next"])
        numbered = "1\n00:00:01,000 --> 00:00:02,000\nRoom\n101\n\n2\n00:00:03,000 --> 00:00:04,000\n7\n3\n00:00:05,000 --> 00:00:06,000\nx\n"
        self.assertEqual([c.text for c in srt.parse_srt_text(numbered)], ["Room\n101", "7", "x"])

    def test_tolerant_variants(self):
        text = ("garbage header\n\n1\n00:00:01,000-->00:00:02,000 X1:10 X2:20\n  padded  \n\n\n"
                "2\n0:00:03,5 --> 0:00:04,0\n\n3\n00:05,000 --> 00:06,000\nno hours\n\n"
                "4\n00:00:07 --> 00:00:08\nno millis\r5\r00:00:09,000 --> 00:00:10,000\rold mac\r")
        cues = srt.parse_srt_text(text)
        self.assertEqual([c.text for c in cues], ["padded", "no hours", "no millis", "old mac"])  # empty cue 2 skipped
        self.assertEqual((cues[1].start, cues[1].end), (5.0, 6.0))
        self.assertEqual((cues[2].start, cues[2].end), (7.0, 8.0))

    def test_blank_line_inside_text_and_bidi(self):
        text = "1\n00:00:01,000 --> 00:00:02,000\n- Hi\n\n- Hello\n\n2\n00:00:03,000 --> 00:00:04,000\n\u202bمرحبا\u202c\n"
        cues = srt.parse_srt_text(text)
        self.assertEqual(cues[0].text, "- Hi\n- Hello")
        self.assertEqual(cues[1].text, "\u202bمرحبا\u202c")      # bidi marks are kept

    def test_bom_in_the_middle_and_bidi_numbers(self):
        """CD1 + CD2 joined byte-wise leave a BOM before CD2's '1'; RTL editors write
        '\\u200f2' number lines. Neither may become a text line of the previous cue."""
        cd1 = "".join(f"{i}\r\n00:00:{i:02d},000 --> 00:00:{i:02d},900\r\nPart one line {i}\r\n\r\n" for i in range(1, 6))
        cd2 = "".join(f"{i}\r\n00:01:{i:02d},000 --> 00:01:{i:02d},900\r\nPart two line {i}\r\n\r\n" for i in range(1, 6))
        raw = b"\xef\xbb\xbf" + cd1.encode("utf-8") + b"\xef\xbb\xbf" + cd2.encode("utf-8")
        cues = srt.parse_srt_text(srt.decode_text(raw))
        self.assertEqual(len(cues), 10)
        self.assertEqual([c.text for c in cues[3:6]], ["Part one line 4", "Part one line 5", "Part two line 1"])
        self.assertFalse(any("﻿" in c.text for c in cues))
        rlm = "".join(f"‏{i}\n00:00:{i:02d},000 --> 00:00:{i:02d},900\nسطر {i}\n\n" for i in range(1, 5))
        self.assertEqual([c.text for c in srt.parse_srt_text(rlm)], ["سطر 1", "سطر 2", "سطر 3", "سطر 4"])
        rle = "".join(f"‫{i}‬\n00:00:{i:02d},000 --> 00:00:{i:02d},900\n‫سطر {i}\n\n" for i in range(1, 4))
        self.assertEqual([c.text for c in srt.parse_srt_text(rle)], ["‫سطر 1", "‫سطر 2", "‫سطر 3"])

    def test_webvtt(self):
        text = ("WEBVTT\n\nNOTE a comment\n\nintro\n00:01.000 --> 00:02.000 align:start\n<i>one</i>\n\n"
                "id 2\n00:00:03.000 --> 00:00:04.000\ntwo\n\nNOTE between\n\n00:00:05.000 --> 00:00:06.000\nthree\n")
        cues = srt.parse_srt_text(text)
        self.assertEqual([c.text for c in cues], ["<i>one</i>", "two", "three"])

    def test_empty_and_no_cues(self):
        self.assertEqual(srt.parse_srt_text(""), [])
        self.assertEqual(srt.parse_srt_text("just text\n"), [])


class TestSrtWriteRead(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="subs_srt_"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_round_trip(self):
        cues = [Cue(0.0, 1.2345, "<i>Hi</i>"), Cue(3599.9996, 3725.5, "Two\nlines"), (4000, 4001, "tuple ok")]
        p = self.tmp / "dir with space [x]" / "out'1.srt"
        self.assertEqual(srt.write_srt(p, cues), 3)
        text = p.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("1\n00:00:00,000 --> 00:00:01,234\n<i>Hi</i>\n\n2\n01:00:00,000 --> 01:02:05,500\n"))
        back = srt.read_srt(p)
        self.assertEqual([c.text for c in back], ["<i>Hi</i>", "Two\nlines", "tuple ok"])
        self.assertAlmostEqual(back[1].end, 3725.5)
        self.assertFalse(list(p.parent.glob("*.tmp")))

    def test_rtl_and_cleanup(self):
        p = self.tmp / "ar.srt"
        n = srt.write_srt(p, [Cue(1, 2, "سطر أول\n\nسطر ثان  "), Cue(3, 4, "   \n\u202b"), Cue(5, 6, "\u202bقديم")], rtl=True)
        self.assertEqual(n, 2)                                 # blank cue skipped
        back = srt.read_srt(p)
        self.assertEqual(back[0].text, f"{RLE}سطر أول\n{RLE}سطر ثان")
        self.assertEqual(back[1].text, f"{RLE}قديم")            # no double RLE
        self.assertEqual(back[1].start, 5.0)

    def test_replace_waits_for_a_reader(self):
        """A file another job is reading (open without delete sharing on Windows) is replaced as soon
        as the reader closes it, instead of failing; no temporary file is left behind."""
        import threading
        p = self.tmp / "busy.srt"
        srt.write_srt(p, [Cue(1, 2, "old")])
        f = open(p, "rb")
        threading.Timer(0.3, f.close).start()
        try:
            srt.write_srt(p, [Cue(1, 2, "new")])
        finally:
            f.close()
        self.assertEqual(srt.read_srt(p)[0].text, "new")
        self.assertEqual(list(self.tmp.glob("*.tmp")), [])

    def test_format_time(self):
        self.assertEqual(srt.format_srt_time(-3), "00:00:00,000")
        self.assertEqual(srt.format_srt_time(0.0005), "00:00:00,000")
        self.assertEqual(srt.format_srt_time(1.9996), "00:00:02,000")
        self.assertEqual(srt.format_srt_time(360000), "100:00:00,000")


class TestDecode(unittest.TestCase):
    def test_encodings(self):
        ar = "1\n00:00:01,000 --> 00:00:02,000\nمرحبا بالعالم، كيف الحال؟\n"
        self.assertEqual(srt.decode_text(ar.encode("cp1256")), ar)
        ru = "1\n00:00:01,000 --> 00:00:02,000\nПривет, как дела? Это проверка.\n"
        self.assertEqual(srt.decode_text(ru.encode("cp1251")), ru)
        fr = "1\n00:00:01,000 --> 00:00:02,000\nÇa va très bien, à bientôt.\n"
        self.assertEqual(srt.decode_text(fr.encode("cp1252")), fr)
        self.assertEqual(srt.decode_text(ar.encode("utf-16")), ar)
        self.assertEqual(srt.decode_text(ar.encode("utf-16-le")), ar)
        self.assertEqual(srt.decode_text(b"\xef\xbb\xbf" + ar.encode("utf-8")), ar)
        self.assertEqual(srt.parse_srt_text(srt.decode_text(ar.encode("cp1256")))[0].text, "مرحبا بالعالم، كيف الحال؟")

    @staticmethod
    def _body(lines, n=40) -> str:
        return "".join(f"{i}\n00:00:{i:02d},000 --> 00:00:{i:02d},900\n{lines[i % len(lines)]}\n\n" for i in range(1, n))

    def test_mostly_utf8_with_foreign_bytes(self):
        """One non-UTF-8 byte (an appended '© 2021' credit in cp1252, a character cut by a
        truncated download) must not turn a UTF-8 Arabic file into mojibake."""
        lines = ["مرحبا بك يا صديقي، كيف حالك اليوم؟", "لقد انتظرتك طويلا في المدينة", "هل تعرف الطريق إلى القصر؟"]
        body = self._body(lines, 41)
        raw = body.encode("utf-8") + "41\n00:00:50,000 --> 00:00:52,000\nSubtitles © 2021 MySubs\n".encode("cp1252")
        text, enc = srt.decode_bytes(raw)
        self.assertEqual(enc, "utf-8+cp1252")
        cues = srt.parse_srt_text(text)
        self.assertEqual([c.text for c in cues[:3]], [lines[1], lines[2], lines[0]])
        self.assertEqual(cues[-1].text, "Subtitles © 2021 MySubs")
        self.assertNotIn("�", text)
        truncated = body.encode("utf-8").rstrip(b"\n")[:-1]            # the last character cut in half
        text, enc = srt.decode_bytes(truncated)
        self.assertEqual(enc, "utf-8")
        self.assertEqual(srt.parse_srt_text(text)[0].text, lines[1])
        self.assertTrue(srt.parse_srt_text(text)[-1].text.startswith(lines[40 % 3][:-1]))
        bom_legacy = b"\xef\xbb\xbf" + body.encode("cp1256")             # a BOM added to a cp1256 file
        self.assertEqual(srt.parse_srt_text(srt.decode_text(bom_legacy))[0].text, lines[1])
        # a legacy Latin file with a single accent stays legacy (not "mostly UTF-8")
        self.assertEqual(srt.decode_bytes(self._body(["One café, please."], 3).encode("cp1252")),
                         (self._body(["One café, please."], 3), "cp1252"))

    def test_legacy_code_pages(self):
        """Embedded SubRip tracks with legacy bytes (read by read_srt) are detected like
        sidecar files: Greek, Hebrew, Turkish no longer come out as Cyrillic / cp1252 garbage."""
        samples = {"cp1253": "Καλημέρα, τι κάνεις σήμερα φίλε μου; Πού είναι το σπίτι σου;",
                   "cp1255": "שלום, מה שלומך היום חבר שלי? איפה הבית שלך?",
                   "cp1254": "Güzel bir gün, değil mi? Şimdi gidiyoruz, İstanbul'a. Işık yok.",
                   "cp1256": "مرحبا بك يا صديقي، كيف حالك اليوم؟",
                   "cp1251": "Привет, как дела сегодня, мой друг?",
                   "cp1252": "Ça va très bien, à bientôt."}
        for enc, line in samples.items():
            with self.subTest(enc=enc):
                raw = self._body([line], 30).encode(enc)
                self.assertEqual(srt.decode_bytes(raw)[1], enc)
                self.assertEqual(srt.parse_srt_text(srt.decode_text(raw))[0].text, line)
                p = Path(tempfile.mkdtemp(prefix="subs_dec_")) / "s00.srt"
                try:
                    p.write_bytes(raw)
                    self.assertEqual(srt.read_srt(p)[5].text, line)
                finally:
                    shutil.rmtree(p.parent, ignore_errors=True)
        from familyfilter.subs import sidecar
        raw = self._body([samples["cp1253"]], 30).encode("cp1253")
        self.assertEqual(sidecar.decode_bytes(raw), srt.decode_bytes(raw))     # one detector for both


class TestTextHelpers(unittest.TestCase):
    def test_strip_tags(self):
        self.assertEqual(srt.strip_tags('{\\an8}<i>Hello</i> <font color="#fff">there</font>'), "Hello there")
        self.assertEqual(srt.strip_tags("<b> one </b>\n\n<i></i>\ntwo\\Nthree\\hfour"), "one\ntwo\nthree four")
        self.assertEqual(srt.strip_tags("I <3 you, a < b > c"), "I <3 you, a < b > c")

    def test_wrap_balanced(self):
        text = "This is a fairly long subtitle line that should be wrapped nicely"
        out = srt.wrap_lines(text)
        lines = out.split("\n")
        self.assertEqual(len(lines), 2)
        self.assertTrue(all(len(x) <= 42 for x in lines))
        self.assertLessEqual(abs(len(lines[0]) - len(lines[1])), 8)
        self.assertEqual(" ".join(lines), text)
        self.assertEqual(srt.wrap_lines("Short\nline"), "Short line")       # re-flowed when it fits

    def test_wrap_prefers_punctuation_and_keeps_dialogue(self):
        out = srt.wrap_lines("I told you before, we must leave this city tonight")
        self.assertEqual(out, "I told you before,\nwe must leave this city tonight")
        dialogue = "- Where are you going at this hour of the night?\n- Out."
        out = srt.wrap_lines(dialogue)
        self.assertTrue(out.endswith("\n- Out."))
        self.assertTrue(all(len(x) <= 42 for x in out.split("\n")))

    def test_wrap_tags_rtl_long(self):
        out = srt.wrap_lines("<i>" + "word " * 7 + "</i>", max_chars=20)
        self.assertTrue(all(len(srt.strip_tags(x)) <= 20 for x in out.split("\n")))
        ar = util.rle_lines("هذا سطر عربي طويل نوعا ما\nيجب أن يلتف بشكل جيد ومتوازن")
        out = srt.wrap_lines(ar)
        self.assertTrue(all(line.startswith(RLE) and line.count(RLE) == 1 for line in out.split("\n")))
        long = " ".join(["alpha"] * 30)
        lines = srt.wrap_lines(long, 42).split("\n")
        self.assertGreater(len(lines), 2)
        self.assertTrue(all(len(x) <= 42 for x in lines))
        self.assertEqual(srt.wrap_lines("   \n "), "")

    def test_cps(self):
        self.assertAlmostEqual(srt.cps(Cue(0, 2, "<i>abcd</i>\nefgh")), 4.0)
        self.assertAlmostEqual(srt.cps(Cue(0, 0.1, "abcde")), 10.0)          # 0.5 s floor
        self.assertAlmostEqual(srt.cps((0, 1, f"{RLE}ab cd")), 5.0)            # bidi marks do not count


# ============================================================================ tracks.py (no ffmpeg)

class TestAss(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="subs_ass_"))
        self.src = self.tmp / "in.ass"
        self.src.write_text(SAMPLE_ASS, encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_times(self):
        self.assertAlmostEqual(tracks.parse_ass_time("1:02:03.45"), 3723.45)
        self.assertEqual(tracks.parse_ass_time("0:00:01.5"), 1.5)
        self.assertEqual(tracks.format_ass_time(3723.45), "1:02:03.45")
        self.assertEqual(tracks.format_ass_time(1.005), "0:00:01.01")
        self.assertEqual(tracks.format_ass_time(-1), "0:00:00.00")
        self.assertEqual(tracks.format_ass_time(36000), "10:00:00.00")
        with self.assertRaises(ValueError):
            tracks.parse_ass_time("bad")

    def test_read_events(self):
        ev = tracks.read_ass_events(self.src)
        self.assertEqual([e["kind"] for e in ev], ["Dialogue", "Dialogue", "Comment", "Dialogue", "Dialogue"])
        self.assertEqual(ev[0]["text"], "Hello, {\\i1}styled{\\i0} world")
        self.assertEqual((ev[0]["start"], ev[0]["end"]), (1.0, 2.5))
        self.assertEqual(ev[1]["fields"][4], "Bob")
        self.assertEqual(len(ev[1]["fields"]), 10)

    def test_round_trip_keeps_header(self):
        dst = self.tmp / "out.ass"
        ev = tracks.read_ass_events(self.src)
        moved = [dict(e, start=e["start"] + 10, end=e["end"] + 10) for e in ev if e["kind"] == "Dialogue"]
        moved[1]["text"] = "changed\nline"
        self.assertEqual(tracks.write_ass_with_events(self.src, dst, moved), 4)
        out = dst.read_text(encoding="utf-8")
        head = SAMPLE_ASS.split("[Events]")[0]
        self.assertTrue(out.startswith(head))
        self.assertIn("Dialogue: 0,0:00:11.00,0:00:12.50,Default,,0,0,0,,Hello, {\\i1}styled{\\i0} world\n", out)
        self.assertIn("Dialogue: 0,0:00:13.00,0:00:14.20,Default,Bob,0,0,0,,changed\\Nline\n", out)
        self.assertNotIn("Comment:", out)
        self.assertTrue(out.rstrip("\n").endswith("[Fonts]\nfontname: test.ttf\nM8V0;"))
        back = tracks.read_ass_events(dst)
        self.assertEqual([round(e["start"], 2) for e in back], [11.0, 13.0, 16.0, 17.0])
        # identity round trip is byte-exact
        same = self.tmp / "same.ass"
        tracks.write_ass_with_events(self.src, same, tracks.read_ass_events(self.src))
        self.assertEqual(same.read_text(encoding="utf-8"), SAMPLE_ASS)

    def test_crlf_bom_no_events_and_ssa(self):
        src = self.tmp / "crlf.ass"
        body = "[Script Info]\r\nScriptType: v4.00\r\n\r\n[Events]\r\nFormat: Marked, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\r\n"
        src.write_bytes(b"\xef\xbb\xbf" + body.encode("utf-8"))
        dst = self.tmp / "crlf_out.ass"
        tracks.write_ass_with_events(src, dst, [{"start": 1, "end": 2, "text": "new"}])
        raw = dst.read_bytes()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
        self.assertIn(b"\r\nDialogue: Marked=0,0:00:01.00,0:00:02.00,Default,,0,0,0,,new\r\n", raw)
        ev = tracks.read_ass_events(dst)
        self.assertEqual((ev[0]["start"], ev[0]["text"]), (1.0, "new"))
        # file without an [Events] section gets one
        bare = self.tmp / "bare.ass"
        bare.write_text("[Script Info]\nScriptType: v4.00+\n", encoding="utf-8")
        tracks.write_ass_with_events(bare, dst, [{"start": 0, "end": 1, "text": "x"}])
        self.assertEqual(tracks.read_ass_events(dst)[0]["text"], "x")

    def test_ass_to_srt(self):
        out = self.tmp / "plain.srt"
        dup = SAMPLE_ASS.replace("Dialogue: 0,0:00:03.00", "Dialogue: 1,0:00:03.00,0:00:04.20,Default,Bob,0,0,0,,Line one\\NLine two\nDialogue: 0,0:00:03.00")
        src = self.tmp / "dup.ass"
        src.write_text(dup, encoding="utf-8")
        self.assertEqual(tracks.ass_to_srt(src, out), 3)       # comment, drawing, duplicate layer dropped
        cues = srt.read_srt(out)
        self.assertEqual([c.text for c in cues], ["Hello, <i>styled</i> world", "Line one\nLine two", "one frame sign"])


class TestTrackPlan(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="subs_plan_"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_plan_outputs_and_skips(self):
        probe = {"subtitles": [
            {"index": 9, "codec": "dvd_subtitle"}, {"index": 3, "codec": "subrip"},
            {"index": 4, "codec": "ass"}, {"index": 5, "codec": "hdmv_pgs_subtitle"},
            {"index": 6, "codec": "mov_text"}, {"index": 7, "codec": "dvb_subtitle"},
            {"index": 8, "codec": "eia_608"}, {"index": 10, "codec": "webvtt"}]}
        subs = tracks._subtitle_streams(probe)
        self.assertEqual([s["sub_index"] for s in subs], list(range(8)))
        jobs, skipped = tracks._plan_outputs(subs)
        names = {j["index"]: [o[1] for o in j["outputs"]] for j in jobs}
        self.assertEqual(names, {3: ["s00.srt"], 4: ["s01.ass"], 5: ["s02.sup"], 6: ["s03.srt"], 10: ["s07.srt"]})
        self.assertEqual([s["index"] for s in skipped], [7, 8, 9])
        self.assertTrue(all(s["note_ar"] and ARABIC_RE.search(s["note_ar"]) for s in skipped))
        self.assertEqual([t["index"] for t in tracks.list_text_tracks(probe)], [3, 4, 6, 10])
        args = tracks._output_args(jobs[0])
        self.assertEqual(args[:4], ["-map", "0:3", "-c", "copy"])     # subrip is stream-copied
        self.assertIn("-avoid_negative_ts", args)

    def test_failed_job_detection(self):
        jobs = [{"index": 3, "outputs": [("srt", "s00.srt", [])]},
                {"index": 4, "outputs": [("ass", "s01.ass", [])]},
                {"index": 6, "outputs": [("srt", "s03.srt", [])]}]
        err = ("[sist#0:4/ass @ 0x1] [dec:ass @ 0x2] Error decoding\n[out#2/srt @ 0x3] Error writing\n"
               "[in#0/matroska,webm @ 0x5] something\n")
        self.assertEqual(tracks._failed_jobs(err, jobs), {4, 6})
        self.assertEqual(tracks._failed_jobs("[sost#0:0/srt @ 0x1] Error", jobs), {3})
        self.assertEqual(tracks._failed_jobs("disk full", jobs), set())

    def test_folder_lock_serialises_and_can_be_cancelled(self):
        """Two jobs writing into one <job>/subs folder run one after the
        other; a job waiting for the lock still honours its cancel button."""
        import threading
        order = []

        def worker(name):
            with tracks.folder_lock("tracks", self.tmp):
                order.append(name + "+")
                time.sleep(0.15)
                order.append(name + "-")

        threads = [threading.Thread(target=worker, args=(n,)) for n in ("a", "b")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual([x[1] for x in order], ["+", "-", "+", "-"])          # never interleaved
        p = util.NullProgress()
        with tracks.folder_lock("tracks", self.tmp):
            p.cancel()
            with self.assertRaises(util.Cancelled):
                with tracks.folder_lock("tracks", self.tmp / "." , p):
                    pass
        with tracks.folder_lock("sidecars", self.tmp):                       # another kind: no wait
            with tracks.folder_lock("tracks", self.tmp):
                pass

    def test_safe_filenames(self):
        self.assertEqual(tracks._safe_filename(r"C:\Users\x\fonts\Arial Bold.ttf"), "Arial Bold.ttf")
        self.assertEqual(tracks._safe_filename("../../evil:name?.ttf"), "evil_name_.ttf")
        self.assertEqual(tracks._safe_filename("con.ttf"), "_con.ttf")
        self.assertEqual(tracks._safe_filename("..."), "")
        long = tracks._safe_filename("x" * 300 + ".ttf")
        self.assertEqual((len(long), long[-4:]), (150, ".ttf"))
        used = set()
        self.assertEqual([tracks._unique("a.ttf", used) for _ in range(3)], ["a.ttf", "a_2.ttf", "a_3.ttf"])


# ============================================================================ retime.py

class TestSegmentHelpers(unittest.TestCase):
    def test_locate_mapped(self):
        segs = make_plan([(10.0, 20.0), (30.0, 40.0)])
        self.assertEqual([s["S"] for s in segs], [0.0, 10.024, 20.048])
        self.assertEqual(retime.locate(segs, 0.0), 0)
        self.assertEqual(retime.locate(segs, 9.999), 0)
        self.assertIsNone(retime.locate(segs, 10.0))
        self.assertIsNone(retime.locate(segs, 19.99))
        self.assertEqual(retime.locate(segs, 20.0), 1)
        self.assertEqual(retime.locate(segs, 1e6), 2)
        self.assertAlmostEqual(retime.mapped(segs, 1, 25.0), 15.024)
        self.assertAlmostEqual(retime.seg_end_mapped(segs, 0), 10.0)         # visual end first
        self.assertEqual(retime.seg_end_mapped(segs, 2), 1e12)
        tight = make_plan([(10.0, 20.0)])
        tight[1]["S"] = 9.995                                                # next segment overlaps the visual end
        self.assertAlmostEqual(retime.seg_end_mapped(tight, 0), 9.985)

    def test_removal_at_start_and_end(self):
        segs = make_plan([(0.0, 5.0), (30.0, None)])
        self.assertEqual(len(segs), 1)
        self.assertEqual((segs[0]["inp"], segs[0]["vis_end"], segs[0]["S"]), (5.0, 30.0, 0.0))
        self.assertIsNone(retime.locate(segs, 4.9))
        self.assertIsNone(retime.locate(segs, 30.0))
        self.assertAlmostEqual(retime.mapped(segs, 0, 6.0), 1.0)
        self.assertAlmostEqual(retime.seg_end_mapped(segs, 0), 25.0)
        with self.assertRaises(ValueError):
            retime.retime_cues([], [])


class TestRetimeCues(unittest.TestCase):
    segs = make_plan([(10.0, 20.0), (30.0, 40.0)])     # S = 0, 10.024, 20.048

    def run_one(self, t0, t1, segs=None):
        out, stats = retime.retime_cues(segs or self.segs, [Cue(t0, t1, "x")])
        return (round(out[0].start, 3), round(out[0].end, 3)) if out else None, stats

    def test_rules(self):
        self.assertEqual(self.run_one(2.0, 4.0)[0], (2.0, 4.0))                   # kept part
        self.assertEqual(self.run_one(22.0, 24.0)[0], (12.024, 14.024))           # shifted
        self.assertEqual(self.run_one(45.0, 47.0)[0], (25.048, 27.048))
        self.assertIsNone(self.run_one(12.0, 15.0)[0])                            # removed
        r, st = self.run_one(19.0, 23.0)                                          # tail 3 s >= 2.4 s
        self.assertEqual((r, st["head_cut"]), ((10.024, 13.024), 1))
        r, st = self.run_one(19.5, 20.8)                                          # tail 0.8 s < 1 s
        self.assertEqual((r, st["dropped_removed"]), (None, 1))
        r, st = self.run_one(18.0, 22.5)                                          # tail 2.5 s < 60 % of 4.5 s
        self.assertEqual((r, st["dropped_removed"]), (None, 1))
        r, st = self.run_one(8.5, 10.5)                                           # 25 % cut off → clipped
        self.assertEqual((r, st["clipped"]), ((8.5, 10.0), 1))
        r, st = self.run_one(9.0, 11.0)                                           # 50 % cut off → dropped
        self.assertEqual((r, st["dropped_clipped"]), (None, 1))
        # a short cue the cut does not touch keeps its source duration; this line used to
        # expect the reference's "drop every cue < 0.30 s" (the defect); DESIGN §6: "after clipping"
        r, st = self.run_one(5.0, 5.25)
        self.assertEqual((r, st["dropped_short"]), ((5.0, 5.25), 0))
        r, st = self.run_one(9.75, 10.05)                                         # clipped to 0.25 s → dropped
        self.assertEqual((r, st["dropped_short"], st["dropped_clipped"]), (None, 1, 0))
        r, st = self.run_one(28.0, 30.5)                                          # 20 % cut off, 2nd cut
        self.assertEqual(r, (18.024, 20.024))
        self.assertIsNone(self.run_one(5.0, 4.0)[0])                              # end before start

    def test_removal_at_start_and_end(self):
        segs = make_plan([(0.0, 5.0), (30.0, None)])
        self.assertEqual(self.run_one(6.0, 8.0, segs)[0], (1.0, 3.0))
        self.assertEqual(self.run_one(3.0, 9.0, segs)[0], (0.0, 4.0))             # head cut at the start
        self.assertIsNone(self.run_one(1.0, 2.0, segs)[0])
        self.assertIsNone(self.run_one(31.0, 33.0, segs)[0])                      # removed end
        self.assertEqual(self.run_one(28.0, 30.4, segs)[0], (23.0, 25.0))         # clipped at the end

    def test_overlaps_merge_and_stats(self):
        cues = [Cue(1.0, 3.0, "a"), Cue(2.0, 4.0, "b"), Cue(5.0, 6.0, "c"), Cue(5.1, 6.5, "d"),
                Cue(7.0, 8.0, "same"), Cue(7.0, 8.0, "same"), Cue(12.0, 13.0, "gone")]
        out, st = retime.retime_cues(self.segs, cues)
        self.assertEqual([(round(c.start, 6), round(c.end, 6), c.text) for c in out],
                         [(1.0, 1.958, "a"), (2.0, 4.0, "b"), (5.0, 6.5, "c\nd"), (7.0, 8.0, "same")])
        self.assertEqual((st["overlaps_fixed"], st["merged"], st["dropped"], st["kept"]), (1, 2, 1, 4))
        self.assertEqual(st["kept"] + st["dropped"] + st["merged"], st["total"])
        # 1 ms apart is not an overlap (float noise must not trigger a fix); touching is
        out, st = retime.retime_cues(self.segs, [Cue(6.854, 8.202, "a"), Cue(8.203, 9.0, "b")])
        self.assertEqual(([round(c.end, 3) for c in out], st["overlaps_fixed"]), ([8.202, 9.0], 0))
        out, st = retime.retime_cues(self.segs, [Cue(1.0, 2.0, "a"), Cue(2.0, 3.0, "b")])
        self.assertEqual((round(out[0].end, 3), st["overlaps_fixed"]), (1.958, 1))

    def test_plan_without_removals_keeps_every_cue(self):
        """A subtitles-only copy (no removal) reproduces every cue, short ones included
        (corrupted mov_text durations of 0.125 s, rapid dialogue), also for an M2TS-like plan that
        starts at the container start time."""
        cues = [Cue(1.544, 1.669, "short one"), Cue(3.0, 3.2, "No!"), Cue(4.296, 5.171, "normal"),
                Cue(6.0, 6.0, "no duration")]
        for segs, shift in ((make_plan([]), 0.0),
                            ([{"inp": None, "outp": None, "vis_end": None, "S": 0.0, "splice": False}], 0.0),
                            ([{"inp": 1.4, "outp": None, "vis_end": None, "S": 0.0, "splice": False}], -1.4)):
            with self.subTest(inp=segs[0].get("inp")):
                out, st = retime.retime_cues(segs, cues)
                self.assertEqual([(round(c.start, 3), round(c.end, 3), c.text) for c in out],
                                 [(round(1.544 + shift, 3), round(1.669 + shift, 3), "short one"),
                                  (round(3.0 + shift, 3), round(3.2 + shift, 3), "No!"),
                                  (round(4.296 + shift, 3), round(5.171 + shift, 3), "normal")])
                self.assertEqual((st["kept"], st["dropped_short"]), (3, 1))   # only the broken 0 s cue

    def test_text_fixes(self):
        cues = [Cue(1, 3, "She is new here. Her guard is a eunuch."), Cue(4, 6, "drop me"), Cue(7, 9, "ok")]
        out, _ = retime.retime_cues(self.segs, cues, [(r"(She is new here\.) Her guard is a eunuch\.", r"\1")])
        self.assertEqual(out[0].text, "She is new here.")
        out, st = retime.retime_cues(self.segs, cues, lambda text, cue: None if text == "drop me" else text.upper())
        self.assertEqual([c.text for c in out], ["SHE IS NEW HERE. HER GUARD IS A EUNUCH.", "OK"])
        self.assertEqual(st["dropped_text"], 1)


class TestRetimeFiles(unittest.TestCase):
    segs = make_plan([(10.0, 20.0), (30.0, 40.0)])

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="subs_retime_"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_retime_srt_file_arabic(self):
        src, dst = self.tmp / "ar src.srt", self.tmp / "out" / "ar.srt"
        srt.write_srt(src, [Cue(2, 4, "مرحبا\nبكم"), Cue(12, 14, "محذوف"), Cue(41, 43, "بعد القطع")], rtl=True)
        st = retime.retime_srt(self.segs, src, dst)
        self.assertEqual((st["total"], st["kept"], st["dropped"]), (3, 2, 1))
        back = srt.read_srt(dst)
        self.assertEqual(back[0].text, f"{RLE}مرحبا\n{RLE}بكم")
        self.assertAlmostEqual(back[1].start, 21.048)
        self.assertTrue(dst.read_bytes().startswith(b"1\n00:00:02,000 --> 00:00:04,000\n"))

    def test_retime_ass_file(self):
        src, dst = self.tmp / "in.ass", self.tmp / "out.ass"
        text = SAMPLE_ASS.replace("0:00:07.00,0:00:08.00", "0:00:09.00,0:00:10.20")   # drawing event, clipped 17 %
        text = text.replace("0:00:03.00,0:00:04.20", "0:00:19.00,0:00:23.00")         # head cut, kept
        text = text.replace("0:00:05.00,0:00:06.00", "0:00:12.00,0:00:13.00")         # comment, removed
        src.write_text(text, encoding="utf-8")
        st = retime.retime_ass(self.segs, src, dst)
        ev = tracks.read_ass_events(dst)
        self.assertEqual([round(e["start"], 2) for e in ev], [1.0, 10.02, 6.0, 9.0])
        self.assertEqual([round(e["end"], 2) for e in ev], [2.5, 13.02, 6.04, 10.0])  # one-frame sign kept
        self.assertEqual((st["total"], st["kept"], st["dropped"], st["head_cut"], st["clipped"]), (5, 4, 1, 1, 1))
        self.assertTrue(dst.read_text(encoding="utf-8").startswith(SAMPLE_ASS.split("[Events]")[0]))

    def _sample_sup(self, path):
        data = b"".join([
            display_set(2.0, 0, 0x80, 1), display_set(4.0, 1, 0x00, 0),       # A: kept as is
            display_set(7.0, 2, 0x80, 1), display_set(10.1, 3, 0x00, 0),      # B: clear 0.1 s after V → moved to V
            display_set(15.0, 4, 0x80, 1), display_set(16.0, 5, 0x00, 0),     # C: inside the removed range
            display_set(22.0, 6, 0x00, 1), display_set(23.0, 7, 0x00, 0),     # D: normal set after a dropped epoch
            display_set(28.0, 8, 0x80, 1), display_set(31.0, 9, 0x00, 0),     # E: straddles the 2nd cut
            display_set(41.0, 10, 0x80, 1), display_set(42.5, 11, 0x00, 0),   # F: after the 2nd cut
            display_set(43.0, 12, 0x00, 0),                                   # G: redundant clear
        ])
        path.write_bytes(data)

    def test_retime_sup(self):
        src, dst = self.tmp / "in.sup", self.tmp / "out.sup"
        self._sample_sup(src)
        sets = retime.read_sup(src)
        self.assertEqual(len(sets), 13)
        retime.write_sup(self.tmp / "copy.sup", sets)
        self.assertEqual((self.tmp / "copy.sup").read_bytes(), src.read_bytes())   # parse/write identity
        st = retime.retime_sup(self.segs, src, dst)
        self.assertEqual(st, {"total": 13, "straddle": 1, "kept": 7, "retimed_clear": 1, "dropped": 4,
                              "normal_after_drop": 1})
        self.assertEqual(sup_times(dst), [(2.0, 1), (4.0, 0), (7.0, 1), (10.0, 0), (12.024, 1), (13.024, 0),
                                          (21.048, 1), (22.548, 0)])
        # PTS/DTS offsets inside a set survive; dts 0 stays 0
        out_sets = retime.read_sup(dst)
        d = out_sets[4]                                                   # D's picture at 12.024
        base = int(round(12.024 * 90000))
        self.assertEqual([s[0] for s in d], [base, base, base - 450, base - 450, base])
        self.assertEqual([s[1] for s in d], [base - 900, base - 900, base - 1800, base - 1350, 0])
        self.assertEqual([s[3] for s in d], [s[3] for s in sets[6]])      # payloads untouched

    def test_sup_removal_at_start_and_end(self):
        src, dst = self.tmp / "se.sup", self.tmp / "se_out.sup"
        src.write_bytes(display_set(1.0, 0, 0x80, 1) + display_set(2.0, 1, 0x00, 0)
                        + display_set(6.0, 2, 0x80, 1) + display_set(8.0, 3, 0x00, 0)
                        + display_set(29.0, 4, 0x80, 1) + display_set(30.05, 5, 0x00, 0)
                        + display_set(31.0, 6, 0x80, 1) + display_set(32.0, 7, 0x00, 0))
        st = retime.retime_sup(make_plan([(0.0, 5.0), (30.0, None)]), src, dst)
        self.assertEqual(sup_times(dst), [(1.0, 1), (3.0, 0), (24.0, 1), (25.0, 0)])
        self.assertEqual((st["kept"], st["retimed_clear"], st["dropped"]), (3, 1, 4))

    def test_sup_bad_magic(self):
        bad = self.tmp / "bad.sup"
        bad.write_bytes(display_set(1.0, 0, 0x80, 1) + b"XX" + b"\0" * 20)
        with self.assertRaises(ValueError):
            retime.read_sup(bad)

    def test_chapters(self):
        chapters = [{"start": 0.0, "end": 12.0, "title": "Chapter 1"},
                    {"start": 12.0, "end": 22.0, "title": "Chapter 2"},       # in removed range → 10.024
                    {"start": 22.0, "end": 41.0, "title": "Chapter 3"},       # 12.024: < 5 s after → dropped
                    {"start": 41.0, "end": 60.0, "title": "Chapter 4"}]       # 21.048
        out = retime.retime_chapters(self.segs, chapters, 40.0)
        self.assertEqual(out, [{"start": 0.0, "end": 10.024, "title": "Chapter 01"},
                               {"start": 10.024, "end": 21.048, "title": "Chapter 02"},
                               {"start": 21.048, "end": 40.0, "title": "Chapter 03"}])
        named = [{"start_time": "0.0", "title": "Opening"}, {"start_time": "25.0", "title": "The Arena"},
                 {"start_time": "33.0", "title": ""}]
        out = retime.retime_chapters(self.segs, named, 40.0)
        self.assertEqual([(c["start"], c["title"]) for c in out],
                         [(0.0, "Opening"), (15.024, "The Arena"), (20.048, "Chapter 03")])
        # removal at the start and to the end
        out = retime.retime_chapters(make_plan([(0.0, 5.0), (30.0, None)]),
                                     [{"start": 0.0, "title": "Chapter 01"}, {"start": 12.0, "title": "Chapter 02"},
                                      {"start": 31.0, "title": "Chapter 03"}], 25.0)
        self.assertEqual([(c["start"], c["end"]) for c in out], [(0.0, 7.0), (7.0, 25.0)])
        meta = retime.chapters_ffmetadata(out, title="My = film; #1")
        self.assertIn("title=My \\= film\\; \\#1\n", meta)
        self.assertIn("[CHAPTER]\nTIMEBASE=1/1000\nSTART=7000\nEND=25000\ntitle=Chapter 02\n", meta)


# ============================================================================ ffmpeg-based

class TestExtractSynthetic(unittest.TestCase):
    """MKV with SRT (UTF-8), SRT (windows-1256 bytes), ASS, PGS, a font and a cover image."""

    @classmethod
    def setUpClass(cls):
        require_ffmpeg()
        cls.tmp = Path(tempfile.mkdtemp(prefix="subs_mkv_"))
        src = cls.tmp / "src"
        src.mkdir()
        cls.srt_text = "1\n00:00:01,000 --> 00:00:02,000\nHello <i>world</i>\n\n2\n00:00:03,500 --> 00:00:05,000\nمرحبا\nsecond line\n\n"
        (src / "en.srt").write_text(cls.srt_text, encoding="utf-8")
        (src / "ar.srt").write_bytes("1\n00:00:01,000 --> 00:00:02,000\nمرحبا بالعالم\n\n".encode("cp1256"))
        (src / "in.ass").write_text(SAMPLE_ASS, encoding="utf-8")
        cls.sup = b"".join([display_set(1.0, 0, 0x80, 1), display_set(2.5, 1, 0x00, 0),
                            display_set(4.0, 2, 0x80, 1), display_set(5.5, 3, 0x00, 0)])
        (src / "in.sup").write_bytes(cls.sup)
        cls.font = b"\x00\x01\x00\x00FAKEFONT" * 10
        (src / "font.ttf").write_bytes(cls.font)
        ff = TOOLS["ffmpeg"]
        util.run([ff, "-v", "error", "-y", "-f", "lavfi", "-i", "color=red:s=64x96", "-frames:v", "1",
                  src / "cover.jpg"], check=True)
        cls.movie = cls.tmp / "movie [x] 'q' فلم.mkv"
        util.run([ff, "-hide_banner", "-v", "error", "-y", "-copyts",
                  "-f", "lavfi", "-i", "testsrc=size=160x90:rate=24:duration=6",
                  "-f", "lavfi", "-i", "sine=frequency=440:duration=6",
                  "-i", src / "en.srt", "-i", src / "ar.srt", "-i", src / "in.ass", "-i", src / "in.sup",
                  "-map", "0:v", "-map", "1:a", "-map", "2:s", "-map", "3:s", "-map", "4:s", "-map", "5:s",
                  "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-c:s", "copy",
                  "-metadata:s:s:0", "language=eng", "-metadata:s:s:1", "language=ara",
                  "-metadata:s:s:2", "language=eng", "-metadata:s:s:2", "title=Signs & Songs",
                  "-metadata:s:s:3", "language=eng",
                  "-attach", src / "font.ttf", "-metadata:s:t:0", "mimetype=application/x-truetype-font",
                  "-attach", src / "cover.jpg", "-metadata:s:t:1", "mimetype=image/jpeg",
                  "-metadata:s:t:1", "filename=cover.jpg", cls.movie], check=True)
        cls.probe = mini_probe(cls.movie)
        cls.out = cls.tmp / "job فلم" / "subs"
        cls.progress = util.NullProgress()
        cls.res = tracks.extract_tracks(cls.movie, cls.probe, cls.out, cls.progress)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_layout(self):
        self.assertEqual([s["codec"] for s in self.probe["subtitles"]], ["subrip", "subrip", "ass", "hdmv_pgs_subtitle"])
        self.assertEqual({k: v.name for k, v in self.res.items()},
                         {2: "s00.srt", 3: "s01.srt", 4: "s02.srt", 5: "s03.sup"})
        self.assertEqual(self.res.files[4], {"ass": self.out / "s02.ass", "srt": self.out / "s02.srt"})
        self.assertEqual(self.res.skipped, [])
        self.assertIsInstance(self.res, dict)

    def test_text_tracks(self):
        self.assertEqual(srt.read_srt(self.res[2]), srt.parse_srt_text(self.srt_text))
        self.assertEqual(srt.read_srt(self.res[3])[0].text, "مرحبا بالعالم")     # legacy bytes survived
        # styles/header byte-exact; ffmpeg moves non-Dialogue event lines (the Comment) after the dialogues
        got = (self.out / "s02.ass").read_text(encoding="utf-8").replace("\r\n", "\n")
        head = SAMPLE_ASS.split("Dialogue:")[0]
        self.assertTrue(got.startswith(head))
        self.assertTrue(got.endswith("[Fonts]\nfontname: test.ttf\nM8V0;\n"))
        key = lambda e: (e["kind"], e["start"], e["end"], e["text"], tuple(e["fields"]))  # noqa: E731
        self.assertEqual(sorted(map(key, tracks.read_ass_events(self.out / "s02.ass"))),
                         sorted(map(key, tracks.read_ass_events(self.tmp / "src" / "in.ass"))))
        self.assertEqual([c.text for c in srt.read_srt(self.res[4])],
                         ["Hello, <i>styled</i> world", "Line one\nLine two", "one frame sign"])

    def test_pgs_round_trip(self):
        got, want = retime.read_sup(self.res[5]), retime.read_sup(self.tmp / "src" / "in.sup")
        self.assertEqual([[(s[0], s[2], s[3]) for s in ds] for ds in got],
                         [[(ds[0][0], s[2], s[3]) for s in ds] for ds in want])    # MKV keeps one pts per set

    def test_cache_and_load(self):
        before = {p.name: p.stat().st_mtime_ns for p in self.out.iterdir()}
        again = tracks.extract_tracks(self.movie, self.probe, self.out, self.progress)
        self.assertEqual(dict(again), dict(self.res))
        self.assertEqual({p.name: p.stat().st_mtime_ns for p in self.out.iterdir()}, before)
        loaded = tracks.load_extracted(self.out)
        self.assertEqual(dict(loaded), dict(self.res))
        self.assertEqual(loaded.files, self.res.files)

    def test_cancel(self):
        out = self.tmp / "cancelled"
        tracks.extract_tracks(self.movie, self.probe, out, util.NullProgress())
        prog = util.Progress()
        prog.cancel()
        with self.assertRaises(util.Cancelled):
            tracks.extract_tracks(self.movie, self.probe, out, prog, force=True)
        self.assertEqual(prog.state, "cancelled")
        self.assertFalse((out / "tracks.json").exists())      # the interrupted run is not a cache hit
        self.assertIsNone(tracks.load_extracted(out))

    def _bad_probe(self):
        probe = json.loads(json.dumps(self.probe))
        probe["subtitles"].append({"index": 99, "codec": "subrip", "language": "eng"})
        return probe

    def test_failure_retry_without_bad_track(self):
        out = self.tmp / "retry"
        out.mkdir()
        (out / "s01.srt").mkdir()                       # output 1 cannot be written
        res = tracks.extract_tracks(self.movie, self._bad_probe(), out, util.NullProgress())
        self.assertEqual(sorted(res), [2, 4, 5])
        self.assertEqual([(s["index"], s["reason"]) for s in res.skipped],
                         [(3, "extraction failed"), (99, "extraction failed")])
        # pass 1 names out#1 (s01.srt), retry 1 names map 0:99, retry 2 succeeds — no per-track runs
        self.assertTrue((out / "extract_retry2.log").is_file())
        self.assertFalse(list(out.glob("extract_[0-9]*.log")))
        self.assertEqual(srt.read_srt(res[2]), srt.parse_srt_text(self.srt_text))
        # a result with failures is not reused from the cache
        (out / "s01.srt").rmdir()
        res = tracks.extract_tracks(self.movie, self.probe, out, util.NullProgress())
        self.assertEqual((sorted(res), res.skipped), ([2, 3, 4, 5], []))

    def test_long_command_line_is_split(self):
        from unittest import mock
        jobs, _ = tracks._plan_outputs(tracks._subtitle_streams(self.probe))
        self.assertEqual(len(tracks._batches(jobs, 100)), 1)
        size = lambda b: 300 + sum(len(a) + 3 for j in b for a in tracks._output_args(j))  # noqa: E731
        limit = size(jobs[:2])
        with mock.patch.object(tracks, "_MAX_CMDLINE", limit):
            batches = tracks._batches(jobs, 100)
            self.assertGreater(len(batches), 1)
            self.assertEqual([j for b in batches for j in b], jobs)
            self.assertTrue(all(size(b) <= limit for b in batches))
            res = tracks.extract_tracks(self.movie, self.probe, self.tmp / "batches", util.NullProgress())
        self.assertEqual(dict(res), {k: self.tmp / "batches" / v.name for k, v in self.res.items()})
        self.assertTrue((self.tmp / "batches" / "extract_b2.log").is_file())

    def test_failure_track_by_track(self):
        from unittest import mock
        out = self.tmp / "one_by_one"
        with mock.patch.object(tracks, "_failed_jobs", return_value=set()):
            res = tracks.extract_tracks(self.movie, self._bad_probe(), out, util.NullProgress())
        self.assertEqual(sorted(res), [2, 3, 4, 5])
        self.assertEqual([s["index"] for s in res.skipped], [99])
        self.assertTrue((out / "extract_99.log").is_file())
        self.assertEqual(retime.read_sup(res[5])[0][0][0], 90000)

    def test_attachments(self):
        atts = tracks.extract_attachments(self.movie, self.probe, self.tmp / "job فلم" / "att")
        self.assertEqual([(a["filename"], a["mimetype"], a["attached_pic"]) for a in atts],
                         [("font.ttf", "application/x-truetype-font", False), ("cover.jpg", "image/jpeg", True)])
        self.assertEqual(atts[0]["path"].read_bytes(), self.font)
        self.assertEqual(atts[1]["path"].read_bytes(), (self.tmp / "src" / "cover.jpg").read_bytes())
        self.assertEqual(tracks.extract_attachments(self.movie, {"attachments": []}, self.tmp / "none"), [])

    def test_retimed_files_are_muxable(self):
        segs = make_plan([(2.0, 3.0)])
        work = self.tmp / "mux"
        retime.retime_srt(segs, self.res[2], work / "a.srt")
        retime.retime_ass(segs, self.out / "s02.ass", work / "a.ass")
        retime.retime_sup(segs, self.res[5], work / "a.sup")
        out = work / "check.mkv"
        util.run([TOOLS["ffmpeg"], "-hide_banner", "-v", "error", "-y", "-copyts", "-i", work / "a.srt",
                  "-i", work / "a.ass", "-i", work / "a.sup", "-map", "0", "-map", "1", "-map", "2",
                  "-c", "copy", out], check=True)
        rc, txt, err = util.run_text([TOOLS["ffprobe"], "-v", "error", "-show_entries",
                                      "packet=stream_index,pts_time", "-of", "json", out])
        pk = json.loads(txt)["packets"]
        # the picture shown 1.0-2.5 straddles the cut at V=2 (dropped with its clear); 4.0-5.5 → R=3 → S=2.024
        sup_pts = sorted(round(float(p["pts_time"]), 3) for p in pk if p["stream_index"] == 2)
        self.assertEqual(sup_pts, [3.024, 4.524])
        srt_pts = sorted(round(float(p["pts_time"]), 3) for p in pk if p["stream_index"] == 0)
        self.assertEqual(srt_pts, [1.0, 2.524])
        ass_pts = sorted(round(float(p["pts_time"]), 2) for p in pk if p["stream_index"] == 1)
        self.assertEqual(ass_pts, [1.0, 2.02, 5.02, 6.02])     # dialogue only: clipped, shifted
        # everything cut away → empty files, still muxable when the input format is given
        gone = make_plan([(0.0, 50.0), (60.0, None)])
        self.assertEqual(retime.retime_srt(gone, self.res[2], work / "e.srt")["kept"], 0)
        self.assertEqual(retime.retime_sup(gone, self.res[5], work / "e.sup")["kept"], 0)
        self.assertEqual(retime.retime_ass(gone, self.out / "s02.ass", work / "e.ass")["kept"], 0)
        self.assertEqual((work / "e.srt").read_bytes(), b"")
        util.run([TOOLS["ffmpeg"], "-hide_banner", "-v", "error", "-y", "-copyts", "-f", "srt", "-i", work / "e.srt",
                  "-f", "ass", "-i", work / "e.ass", "-f", "sup", "-i", work / "e.sup", "-map", "0", "-map", "1",
                  "-map", "2", "-c", "copy", work / "empty.mkv"], check=True)


class TestExtractRealMP4(unittest.TestCase):
    """4K DV MP4 excerpt: 42 mov_text tracks (eng, eng SDH, ara, ...) and an MJPEG cover."""

    @classmethod
    def setUpClass(cls):
        require_ffmpeg(REAL_MP4)
        cls.tmp = Path(tempfile.mkdtemp(prefix="subs_real_"))
        cls.probe = mini_probe(REAL_MP4)
        t = time.time()
        cls.res = tracks.extract_tracks(REAL_MP4, cls.probe, cls.tmp / "subs", util.NullProgress())
        cls.elapsed = time.time() - t

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_all_tracks(self):
        idx = [s["index"] for s in self.probe["subtitles"]]
        self.assertEqual(len(idx), 42)
        self.assertEqual(sorted(self.res), idx)
        self.assertEqual(self.res[12].name, "s00.srt")
        self.assertEqual(self.res[53].name, "s41.srt")
        self.assertTrue(all(p.suffix == ".srt" and p.is_file() for p in self.res.values()))
        self.assertLess(self.elapsed, 60)

    def test_arabic_utf8(self):
        cues = srt.read_srt(self.res[23])
        self.assertGreater(len(cues), 50)
        text = "\n".join(c.text for c in cues)
        self.assertGreater(len(ARABIC_RE.findall(text)), 500)
        self.assertNotIn("\ufffd", text)
        self.assertIn("كان يومنا حافلاً جداً", text)
        (self.tmp / "subs" / "s11.srt").read_bytes().decode("utf-8")            # strict UTF-8 on disk

    def test_source_timeline_kept(self):
        # MP4 edit lists give the first sample a negative time: the track must not be shifted to 0
        cues = srt.read_srt(self.res[13])
        self.assertAlmostEqual(cues[0].start, 0.001, places=3)
        self.assertEqual(cues[0].text, "CARL: We don't normally allow\nunauthorized personnel")
        self.assertTrue(all(c.start >= 0 for c in cues))

    def test_cover(self):
        atts = tracks.extract_attachments(REAL_MP4, self.probe, self.tmp / "att")
        self.assertEqual(len(atts), 1)
        self.assertEqual((atts[0]["filename"], atts[0]["mimetype"]), ("cover.jpg", "image/jpeg"))
        self.assertTrue(atts[0]["path"].read_bytes().startswith(b"\xff\xd8\xff"))

    def test_no_cut_copy_keeps_short_cues(self):
        """The excerpt's Arabic and French tracks store most texts for 0.125-0.17 s; a
        subtitles-only copy (plan without removals) must keep every cue of every track."""
        segs = make_plan([])
        for idx in (23, 17, 12):                                 # s11 Arabic, s05 French, s00 English
            with self.subTest(index=idx):
                src = srt.read_srt(self.res[idx])
                short = [c for c in src if c.end - c.start < 0.3]
                st = retime.retime_srt(segs, self.res[idx], self.tmp / f"nocut_{idx}.srt")
                out = srt.read_srt(self.tmp / f"nocut_{idx}.srt")
                self.assertEqual((st["total"], st["dropped"], st["merged"]), (len(src), 0, 0))
                self.assertEqual(len(out), len(src))
                self.assertEqual([(c.start, c.text) for c in out], [(c.start, c.text) for c in src])
                for c in short:                                  # the short ones keep their duration
                    self.assertIn((c.start, c.end, c.text), [(o.start, o.end, o.text) for o in out])
                # only overlaps already in the source are trimmed (end 42 ms before the next start)
                for o, c, nxt in zip(out, src, src[1:] + [None]):
                    self.assertTrue(o.end == c.end or (nxt is not None and o.end < c.end and o.end < nxt.start))
        self.assertGreater(len([c for c in srt.read_srt(self.res[23]) if c.end - c.start < 0.3]), 30)

    def test_retime_real_track(self):
        segs = make_plan([(30.0, 45.0), (100.0, 130.0)])
        src = self.res[13]
        st = retime.retime_srt(segs, src, self.tmp / "sdh_cut.srt")
        out = srt.read_srt(self.tmp / "sdh_cut.srt")
        self.assertEqual(st["kept"], len(out))
        self.assertEqual(st["kept"] + st["dropped"] + st["merged"], st["total"])
        self.assertTrue(all(b.start >= a.end for a, b in zip(out, out[1:])))      # no overlaps
        self.assertTrue(all(c.end - c.start >= 0.3 for c in out))
        src_cues = srt.read_srt(src)
        last = src_cues[-1]                           # this track runs ~2 s past the video; not clipped
        self.assertAlmostEqual(out[-1].end, last.end - 130.0 + segs[-1]["S"], places=3)
        removed = {c.text for c in src_cues if 30.0 <= c.start and c.end <= 45.0 or 100.0 <= c.start and c.end <= 130.0}
        kept = {c.text for c in src_cues if c.end <= 30.0 or 45.0 <= c.start and c.end <= 100.0 or c.start >= 130.0}
        self.assertTrue(removed)
        self.assertFalse((removed - kept) & {c.text for c in out})      # nothing from the removed parts


class TestLongMovieSidecar(unittest.TestCase):
    """DESIGN §12: the whole reference long movie with its English sidecar SRT (read-only)."""

    REMOVALS = [(871.537, 876.626), (3429.134, 3432.721), (8933.925, 9068.059)]   # hand-marked M1, V3, S6 (tests/__init__.py)

    def setUp(self):
        if not LONG_MOVIE_SRT.is_file():
            self.skipTest(f"test file not available: {LONG_MOVIE_SRT}")
        self.tmp = Path(tempfile.mkdtemp(prefix="subs_long_"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_retime_known_scenes(self):
        cues = srt.read_srt(LONG_MOVIE_SRT)                      # ASCII, CRLF
        self.assertEqual(len(cues), 1326)
        segs = make_plan(self.REMOVALS)
        dst = self.tmp / "family.srt"
        st = retime.retime_srt(segs, LONG_MOVIE_SRT, dst)
        out = srt.read_srt(dst)
        self.assertEqual((st["total"], st["kept"]), (1326, len(out)))
        self.assertEqual(st["kept"] + st["dropped"] + st["merged"], st["total"])
        texts = {c.text for c in out}
        self.assertNotIn("Kiss?", texts)                                        # M1
        self.assertFalse([c for c in out if "eunuch" in c.text])                # V3: starts 0.42 s before V → 90 % cut
        s6 = {c.text for c in cues if 8933.925 <= c.start < 9068.059}
        rest = {c.text for c in cues if not 8933.925 <= c.start < 9068.059}
        self.assertGreater(len(s6), 15)
        self.assertFalse((s6 - rest) & texts)                                   # lines said only inside S6 are gone
        lord = [c for c in out if c.text == "My lord."]                         # 1.66 s cue, 0.44 s after V
        self.assertEqual(len(lord), 1)
        self.assertAlmostEqual(lord[0].end, 871.537, places=3)                  # clipped at the cut
        k = next(n for n, c in enumerate(out) if c.text.startswith("Five hundred sestertii"))
        self.assertEqual(out[k - 1].text, "And that one, laborer, soldier?")    # neighbours of the cut
        src_k = next(c for c in cues if c.text.startswith("Five hundred sestertii"))
        shift = sum(r - v for v, r in self.REMOVALS[:2]) - 2 * 0.024             # M1 + V3 (plan slack)
        self.assertAlmostEqual(out[k].start, src_k.start - shift, places=3)
        removed = sum(r - v for v, r in self.REMOVALS)
        self.assertAlmostEqual(cues[-1].end - out[-1].end, removed, delta=0.1)  # plan slack: 3 × 0.024 s
        self.assertTrue(all(b.start > a.end for a, b in zip(out, out[1:])))

    def test_movie_without_embedded_subtitles(self):
        require_ffmpeg(LONG_MOVIE)
        before = sorted(LONG_MOVIE_DIR.iterdir())         # the user's own family copies may be there too
        probe = mini_probe(LONG_MOVIE)
        self.assertEqual(probe["subtitles"], [])
        res = tracks.extract_tracks(LONG_MOVIE, probe, self.tmp / "subs", util.NullProgress())
        self.assertEqual((dict(res), res.skipped), ({}, []))
        self.assertEqual(sorted(LONG_MOVIE_DIR.iterdir()), before)                       # nothing written there
        self.assertIn(LONG_MOVIE, before)
        self.assertIn(LONG_MOVIE_SRT, before)


class TestWithSharedTestMedia(unittest.TestCase):
    """Uses the synthetic movie of tests/make_test_media.py."""

    def test_h264_srt_ass(self):
        require_ffmpeg()
        from tests import make_test_media
        tmp = Path(tempfile.mkdtemp(prefix="subs_shared_"))
        try:
            path = make_test_media.make("h264_srt_ass", tmp)
            self.assertTrue(path.is_file(), path)
            probe = mini_probe(path)
            res = tracks.extract_tracks(path, probe, tmp / "subs", util.NullProgress())
            kinds = {k for v in res.files.values() for k in v}
            self.assertIn("srt", kinds)
            self.assertIn("ass", kinds)
            atts = tracks.extract_attachments(path, probe, tmp / "att")
            self.assertTrue(all(a["path"].is_file() for a in atts))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
