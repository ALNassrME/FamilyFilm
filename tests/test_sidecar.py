"""Tests for familyfilter/subs/sidecar.py (external subtitle files next to a movie).

Isolation (DESIGN §10): ffmpeg is resolved with the real environment first, then APPDATA and
LOCALAPPDATA point at a temporary folder (with ``ffmpeg_dir`` in its settings) for the whole module.
Every file is written into temporary folders; the folder of the real reference movie is only read.
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from familyfilter import config
from familyfilter.subs import sidecar, srt, tracks

import tests  # noqa: E402  (real media locations, the test language)
LONG_MOVIE = tests.LONG_MOVIE                                  # the reference long movie (tests/__init__.py)

TOOLS: dict = {}
_SAVED_ENV: dict = {}
_HOME: Path | None = None


def setUpModule():
    global TOOLS, _HOME
    TOOLS = config.tools()                       # resolved with the real environment (DESIGN §10)
    _HOME = Path(tempfile.mkdtemp(prefix="sidecar_home_"))
    for key in ("APPDATA", "LOCALAPPDATA"):
        _SAVED_ENV[key] = os.environ.get(key)
        os.environ[key] = str(_HOME / key)
    if TOOLS.get("ffmpeg"):                      # isolated settings that still find the same ffmpeg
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

EN = ["What do you want from me?", "I know the way to the city.", "We have to go now, it is late.",
      "This is not your fight.", "Do you know what he said?", "Be quiet and listen to me.",
      "The emperor is dead.", "You are my friend and I trust you."]
AR = ["مرحبا يا صديقي", "كيف حالك اليوم؟", "يجب أن نذهب الآن", "هذه ليست معركتك", "الإمبراطور مات",
      "أنت صديقي وأنا أثق بك", "لا تخف، سنعود إلى البيت"]
FR = ["Bonjour, je suis très content de vous voir.", "Où est le café ?", "Nous devons partir maintenant, il est tard.",
      "Ce n'est pas ton combat.", "Vous savez ce qu'il a dit ?", "Tais-toi et écoute-moi.", "Il est à la maison."]
SDH = ["[DOOR SLAMS]", "MAN: Who's there?", "(thunder rumbling)", "I know the way to the city.",
       "<i>♪ Now we are free ♪</i>", "We have to go now, it is late.", "[SIGHS]"]


def srt_text(lines: list[str], newline: str = "\n") -> str:
    blocks = []
    for i, t in enumerate(lines, 1):
        s = 2 + i * 3
        blocks.append(f"{i}{newline}00:{s // 60:02d}:{s % 60:02d},000 --> 00:{(s + 2) // 60:02d}:{(s + 2) % 60:02d},500"
                      f"{newline}{t}{newline}")
    return newline.join(blocks)


ASS = """[Script Info]
ScriptType: v4.00+
PlayResX: 1280
PlayResY: 720

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H64000000,0,0,0,0,100,100,0,0,1,2,1,2,20,20,30,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
""" + "".join(f"Dialogue: 0,0:00:{2 + 3 * i:02d}.00,0:00:{4 + 3 * i:02d}.50,Default,,0,0,0,,{t}\n"
              for i, t in enumerate(EN))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ff_sidecar_"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def movie(self, name="My Movie (2000) [1080p].mp4", folder=None) -> Path:
        d = folder or self.tmp
        d.mkdir(parents=True, exist_ok=True)
        p = d / name
        p.write_bytes(b"\x00" * 16)
        return p


class LanguageTests(unittest.TestCase):
    def test_norm_lang(self):
        self.assertEqual(sidecar.norm_lang("en"), "eng")
        self.assertEqual(sidecar.norm_lang("English"), "eng")
        self.assertEqual(sidecar.norm_lang("fra"), "fre")
        self.assertEqual(sidecar.norm_lang("ar-SA"), "ara")
        self.assertEqual(sidecar.norm_lang("pt_BR"), "por")
        self.assertEqual(sidecar.norm_lang("عربي"), "ara")
        self.assertEqual(sidecar.norm_lang("hi"), "und")      # hearing impaired, not Hindi
        self.assertEqual(sidecar.norm_lang("hin"), "hin")
        self.assertEqual(sidecar.norm_lang(None), "und")
        self.assertEqual(sidecar.norm_lang("xx"), "und")
        self.assertEqual(sidecar.lang_info("ar")["name_ar"], "العربية")
        self.assertEqual(sidecar.lang_info("eng")["code2"], "en")

    def test_guess_language(self):
        self.assertEqual(sidecar.guess_language(srt_text(EN)), "eng")
        self.assertEqual(sidecar.guess_language(srt_text(AR)), "ara")
        self.assertEqual(sidecar.guess_language(srt_text(FR)), "fre")
        self.assertEqual(sidecar.guess_language(srt_text(["Привет, как дела? Это не твоя битва, друг мой."])), "rus")
        self.assertEqual(sidecar.guess_language("1\n00:00:01,000 --> 00:00:02,000\nOK\n"), "und")

    def test_decode_bytes(self):
        self.assertEqual(sidecar.decode_bytes(srt_text(AR).encode("cp1256"))[1], "cp1256")
        self.assertEqual(sidecar.decode_bytes(srt_text(FR).encode("cp1252"))[1], "cp1252")
        text, enc = sidecar.decode_bytes(srt_text(AR).encode("utf-8-sig"))
        self.assertEqual(enc, "utf-8-sig")
        self.assertFalse(text.startswith("\ufeff"))
        self.assertEqual(sidecar.decode_bytes(srt_text(EN).encode("utf-16"))[0].count("-->"), len(EN))
        self.assertEqual(sidecar.decode_bytes(srt_text(EN).encode("utf-16-le"))[1], "utf-16-le")
        tr = "Bu senin savaşın değil. Işığı kapat, çok geç oldu. Şimdi gitmeliyiz, ağabey."
        self.assertEqual(sidecar.decode_bytes(srt_text([tr] * 4).encode("cp1254"))[1], "cp1254")
        ru = "Привет, как дела? Это не твоя битва, друг мой."
        self.assertEqual(sidecar.decode_bytes(srt_text([ru] * 3).encode("cp1251"))[1], "cp1251")

    def test_sdh(self):
        self.assertTrue(sidecar.looks_sdh(sidecar.srt_cue_texts(srt_text(SDH))))
        self.assertFalse(sidecar.looks_sdh(sidecar.srt_cue_texts(srt_text(EN))))


class DiscoveryTests(Base):
    def test_name_matching_and_tags(self):
        m = self.movie()
        stem = m.stem
        (self.tmp / f"{stem}.srt").write_text(srt_text(EN), encoding="utf-8")
        (self.tmp / f"{stem}.ara.forced.srt").write_bytes(srt_text(AR).encode("cp1256"))
        (self.tmp / f"{stem}.en.sdh.srt").write_text(srt_text(SDH), encoding="utf-8")
        (self.tmp / f"{stem}_fr.ass").write_bytes(ASS.replace("Default,,0,0,0,,", "Default,,0,0,0,,").encode("utf-8"))
        (self.tmp / "Other Movie.srt").write_text(srt_text(EN), encoding="utf-8")     # not ours (2 videos)
        self.movie("Other Movie.mkv")
        # our own output next to the source must not be picked up as a sidecar of the source
        self.movie(f"{stem}.Family.mkv")
        (self.tmp / f"{stem}.Family.ar.srt").write_text(srt_text(AR), encoding="utf-8")
        found = sidecar.find_sidecars(m)
        names = [f["name"] for f in found]
        self.assertEqual(names[0], f"{stem}.srt")
        self.assertNotIn("Other Movie.srt", names)
        self.assertNotIn(f"{stem}.Family.ar.srt", names)
        by = {f["name"]: f for f in found}
        self.assertEqual(len(found), 4)
        self.assertTrue(by[f"{stem}.srt"]["exact"])
        self.assertEqual(by[f"{stem}.srt"]["language"], "eng")
        self.assertEqual(by[f"{stem}.srt"]["language_from"], "content")
        self.assertEqual(by[f"{stem}.srt"]["cues"], len(EN))
        ar = by[f"{stem}.ara.forced.srt"]
        self.assertEqual((ar["language"], ar["language_from"], ar["forced"], ar["encoding"]), ("ara", "name", True, "cp1256"))
        self.assertTrue(by[f"{stem}.en.sdh.srt"]["hearing_impaired"])
        fr = by[f"{stem}_fr.ass"]
        self.assertEqual((fr["format"], fr["language"], fr["cues"]), ("ass", "fre", len(EN)))

    def test_single_video_folder_takes_all_and_subs_dir(self):
        m = self.movie("Film.mkv", self.tmp / "Film (1999)")
        subs = m.parent / "Subs"
        subs.mkdir()
        (subs / "2_English.srt").write_text(srt_text(EN), encoding="utf-8")
        (subs / "3_Arabic.srt").write_text(srt_text(AR), encoding="utf-8")
        (m.parent / "english.srt").write_text(srt_text(EN), encoding="utf-8")
        found = sidecar.find_sidecars(m)
        langs = sorted((f["name"], f["language"]) for f in found)
        self.assertEqual(langs, [("2_English.srt", "eng"), ("3_Arabic.srt", "ara"), ("english.srt", "eng")])

    def test_missing_folder(self):
        self.assertEqual(sidecar.find_sidecars(self.tmp / "nope" / "x.mkv"), [])


class NormalizeTests(Base):
    def test_normalize_srt_cp1256(self):
        m = self.movie()
        (self.tmp / f"{m.stem}.srt").write_bytes(srt_text(AR, "\r\n").encode("cp1256"))
        out = self.tmp / "job" / "subs"
        res = sidecar.prepare_sidecars(m, out)
        self.assertEqual(len(res), 1)
        r = res[0]
        self.assertEqual(r["id"], "x00")
        self.assertEqual(r["kind"], "external")
        txt = Path(r["srt"]).read_text(encoding="utf-8")
        self.assertIn("مرحبا يا صديقي", txt)
        self.assertNotIn("\r", txt)
        self.assertEqual(r["language"], "ara")
        self.assertEqual(r["title"], "Arabic")
        self.assertIn("العربية", r["label_ar"])
        self.assertTrue((out / "sidecars.json").is_file())

    @unittest.skipUnless(config.tools()["ffmpeg"], "ffmpeg missing")
    def test_normalize_ass_converts(self):
        m = self.movie()
        (self.tmp / f"{m.stem}.en.ass").write_text(ASS, encoding="utf-8")
        r = sidecar.prepare_sidecars(m, self.tmp / "job")[0]
        self.assertTrue(r["ass"].endswith("ext_00.ass"))
        srt = Path(r["srt"]).read_text(encoding="utf-8")
        self.assertEqual(srt.count("-->"), len(EN))
        self.assertIn("What do you want from me?", srt)

    def test_broken_file_reported(self):
        m = self.movie()
        (self.tmp / f"{m.stem}.vtt").write_text("not a subtitle at all", encoding="utf-8")
        r = sidecar.prepare_sidecars(m, self.tmp / "job")[0]
        if r.get("srt"):        # ffmpeg may convert garbage into an empty SRT
            self.assertEqual(r["cues"], 0)
        else:
            self.assertIn("error", r)


class RankTests(unittest.TestCase):
    PROBE = {"subtitles": [
        {"index": 3, "codec": "subrip", "text": True, "language": "eng", "title": "", "forced": False,
         "hearing_impaired": False, "default": True, "cues": 800},
        {"index": 4, "codec": "subrip", "text": True, "language": "eng", "title": "SDH", "forced": False,
         "hearing_impaired": True, "default": False, "cues": 900},
        {"index": 5, "codec": "subrip", "text": True, "language": "fre", "title": "", "forced": False,
         "hearing_impaired": False, "default": False, "cues": 1500},
        {"index": 6, "codec": "subrip", "text": True, "language": "eng", "title": "Forced", "forced": True,
         "hearing_impaired": False, "default": False, "cues": 30},
        {"index": 7, "codec": "hdmv_pgs_subtitle", "text": False, "language": "eng", "title": "", "forced": False,
         "hearing_impaired": False, "default": False, "cues": 0},
    ]}
    EXTRACTED = {3: Path("a.srt"), 4: {"srt": "b.srt"}, 5: "c.srt", 6: "d.srt", 7: "e.sup"}
    SIDECARS = [{"id": "x00", "srt": "x.srt", "name": "Movie.srt", "path": "Movie.srt", "language": "eng",
                 "cues": 1326, "hearing_impaired": False, "forced": False}]

    def test_review_prefers_english_sdh(self):
        r = sidecar.rank_sources(self.PROBE, self.EXTRACTED, self.SIDECARS, "review")
        self.assertEqual([s["id"] for s in r], ["s4", "x00", "s3", "s5", "s6"])
        self.assertEqual(r[0]["path"], "b.srt")

    def test_main_prefers_regular_english(self):
        r = sidecar.rank_sources(self.PROBE, self.EXTRACTED, self.SIDECARS, "main")
        self.assertEqual([s["id"] for s in r], ["x00", "s3", "s4", "s5", "s6"])
        self.assertEqual(r[0]["kind"], "external")
        self.assertIn("ملف خارجي", r[0]["label_ar"])

    def test_external_only(self):
        r = sidecar.rank_sources({"subtitles": []}, {}, self.SIDECARS, "review")
        self.assertEqual([s["id"] for s in r], ["x00"])
        self.assertEqual(sidecar.rank_sources({"subtitles": []}, {}, [], "review"), [])


def write_srt_file(path: Path, n: int, line: str, step: int = 4) -> Path:
    """An SRT of n cues 'line i' every ``step`` seconds (0.9 s long)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    blocks = []
    for i in range(1, n + 1):
        t = i * step
        blocks.append(f"{i}\n{t // 3600:02d}:{t % 3600 // 60:02d}:{t % 60:02d},000 --> "
                      f"{t // 3600:02d}:{t % 3600 // 60:02d}:{t % 60:02d},900\n{line} {i}\n")
    path.write_text("\n".join(blocks), encoding="utf-8")
    return path


EN_LINE = "We will meet at the old bridge after dinner, and you can bring the map with you"
AR_LINE = "سنلتقي عند الجسر القديم بعد العشاء، ويمكنك أن تحضر الخريطة معك"


class ConservativeDiscoveryTests(Base):
    """A one-video folder such as Downloads must not lend another movie's subtitles."""

    def test_downloads_folder_takes_only_the_movies_own_subtitle(self):
        dl = self.tmp / "Downloads"
        m = self.movie("Sample.Film.2000.1080p.mp4", dl)
        write_srt_file(dl / "Sample.Film.2000.1080p.srt", 1300, EN_LINE)
        write_srt_file(dl / "Titanic.1997.720p.BluRay.srt", 1900, "I will never let go, Jack, I promise you that")
        write_srt_file(dl / "No Time To Die.srt", 1500, "You have the right to remain silent, you know that")
        found = sidecar.find_sidecars(m)
        self.assertEqual([(f["name"], f["match"], f["loose"]) for f in found],
                         [("Sample.Film.2000.1080p.srt", "exact", False)])
        sc = sidecar.prepare_sidecars(m, self.tmp / "job")
        for purpose in ("review", "main"):
            self.assertEqual([s["name"] for s in sidecar.rank_sources({"subtitles": []}, {}, sc, purpose)],
                             ["Sample.Film.2000.1080p.srt"])
        # the real subtitle is Arabic only: still the only one (an English leftover never wins)
        (dl / "Sample.Film.2000.1080p.srt").unlink()
        write_srt_file(dl / "Sample.Film.2000.1080p.ar.srt", 1300, AR_LINE)
        found = sidecar.find_sidecars(m)
        self.assertEqual([(f["name"], f["language"]) for f in found], [("Sample.Film.2000.1080p.ar.srt", "ara")])

    def test_leftover_never_beats_an_embedded_track(self):
        dl = self.tmp / "dl2"
        m = self.movie("Sample.Film.2000.2160p.mkv", dl)
        write_srt_file(dl / "Titanic.1997.720p.BluRay.srt", 1900, "I will never let go, Jack, I promise you that")
        sc = sidecar.prepare_sidecars(m, self.tmp / "job")
        self.assertEqual(sc, [])
        s03 = write_srt_file(self.tmp / "job" / "s03.srt", 1300, EN_LINE)
        probe = {"subtitles": [{"index": 3, "text": True, "language": "eng", "title": "English", "cues": 1300}]}
        ranked = sidecar.rank_sources(probe, {3: str(s03)}, sc, "review")
        self.assertEqual([s["id"] for s in ranked], ["s3"])

    def test_title_match_in_a_downloads_folder(self):
        dl = self.tmp / "Downloads"
        m = self.movie("No.Country.for.Old.Men.2007.1080p.BluRay.x264.mkv", dl)
        write_srt_file(dl / "No.Country.for.Old.Men.2007.srt", 40, "I don't know what you're talking about, but we have to go now.")
        write_srt_file(dl / "Titanic.1997.srt", 40, "I will never let go, Jack, I promise you that")
        write_srt_file(dl / "English.srt", 40, "Where is the money? You know it is not here.")   # no evidence
        found = sidecar.find_sidecars(m)
        self.assertEqual([(f["name"], f["match"], f["loose"], f["language"], f["language_from"]) for f in found],
                         [("No.Country.for.Old.Men.2007.srt", "title", True, "eng", "content")])
        # another year of the same title is another movie (a remake)
        self.assertFalse(sidecar._same_title(sidecar._title_info("The.Thing.1982", frozenset({"thing"})),
                                             sidecar._title_info("The.Thing.2011.1080p")))

    def test_movies_own_folder_and_release_subs_folder(self):
        own = self.tmp / "The Movie (2011)"
        m = self.movie("The.Movie.UNRATED.2011.720p.WEBRip.x265-GROUP.mp4", own)
        write_srt_file(own / "Arabic.srt", 30, AR_LINE)
        write_srt_file(own / "Subs" / "2_English.srt", 30, EN_LINE)
        found = sidecar.find_sidecars(m)
        self.assertEqual(sorted((f["name"], f["match"], f["language"]) for f in found),
                         [("2_English.srt", "folder", "eng"), ("Arabic.srt", "folder", "ara")])
        # a file named like the movie exists: it is the only one used ("name-matched first and only")
        write_srt_file(own / "The.Movie.UNRATED.2011.720p.WEBRip.x265-GROUP.srt", 30, EN_LINE)
        self.assertEqual([f["name"] for f in sidecar.find_sidecars(m)],
                         ["The.Movie.UNRATED.2011.720p.WEBRip.x265-GROUP.srt"])
        # a release 'Subs' folder in a generic folder: tag-only names count, other movies' files do not
        dl = self.tmp / "Downloads"
        m2 = self.movie("Movie.Name.2019.1080p.WEBRip.x264-RARBG.mp4", dl)
        write_srt_file(dl / "Subs" / "2_English.srt", 30, EN_LINE)
        write_srt_file(dl / "Subs" / "3_Arabic.srt", 30, AR_LINE)
        write_srt_file(dl / "Subs" / "Titanic.1997.srt", 30, EN_LINE)
        write_srt_file(dl / "English.srt", 30, EN_LINE)
        self.assertEqual(sorted((f["name"], f["language"]) for f in sidecar.find_sidecars(m2)),
                         [("2_English.srt", "eng"), ("3_Arabic.srt", "ara")])

    def test_rank_puts_name_matched_before_loose(self):
        probe = {"subtitles": [{"index": 3, "codec": "subrip", "text": True, "language": "eng", "title": "",
                                "forced": False, "hearing_impaired": False, "cues": 800}]}
        side = [{"id": "x00", "srt": "a.srt", "name": "Movie.srt", "path": "Movie.srt", "language": "eng",
                 "cues": 400, "match": "exact", "loose": False},
                {"id": "x01", "srt": "b.srt", "name": "English.srt", "path": "English.srt", "language": "eng",
                 "cues": 1900, "match": "folder", "loose": True}]
        for purpose in ("review", "main"):
            ranked = sidecar.rank_sources(probe, {3: "s.srt"}, side, purpose)
            self.assertEqual([s["id"] for s in ranked], ["s3", "x00", "x01"], purpose)
            self.assertEqual([s["loose"] for s in ranked], [False, False, True])
        # the 30 % "small" rule is not driven by a loose file: the exact 400-cue file is not "small"
        ranked = sidecar.rank_sources({"subtitles": []}, {}, side, "main")
        self.assertEqual([s["id"] for s in ranked], ["x00", "x01"])


class OwnOutputTests(Base):
    """The program's own retimed copies are never sidecars of the source."""

    def test_own_copies_skipped_without_the_copy_video(self):
        m = self.movie("Sample.Film.2000.mkv")
        write_srt_file(self.tmp / "Sample.Film.2000.srt", 50, EN_LINE)
        for name in ("Sample.Film.2000.Family.ar.srt", "Sample.Film.2000.Family.2.ar.srt", "Sample.Film.2000.Family.en.srt",
                     "Sample.Film.2000.Family.ar.2.srt", "Sample.Film.2000.family.und.srt"):
            write_srt_file(self.tmp / name, 45, AR_LINE)
        self.assertEqual([f["name"] for f in sidecar.find_sidecars(m)], ["Sample.Film.2000.srt"])
        copy = self.movie("Sample.Film.2000.Family.mkv")                  # with the copy video too
        self.assertEqual([f["name"] for f in sidecar.find_sidecars(m)], ["Sample.Film.2000.srt"])
        # the copy itself picked as the movie: its own subtitle copies are its sidecars
        names = sorted(f["name"] for f in sidecar.find_sidecars(copy))
        self.assertIn("Sample.Film.2000.Family.ar.srt", names)
        self.assertIn("Sample.Film.2000.Family.en.srt", names)


class LanguageTagTests(Base):
    """Title words are not language codes; the content corrects a contradicting name."""

    def test_parse_tags_right_to_left(self):
        def lang(rest, whole=False):
            return sidecar._parse_tags(rest, whole)["language"]
        self.assertEqual(lang("en.sdh"), "eng")
        self.assertTrue(sidecar._parse_tags("en.sdh")["hearing_impaired"])
        self.assertTrue(sidecar._parse_tags("ara.forced")["forced"])
        self.assertEqual(lang("en-US"), "eng")
        self.assertEqual(lang("pt-BR"), "por")
        self.assertEqual(lang("es-419"), "spa")
        self.assertEqual(lang("English [Forced]"), "eng")
        self.assertEqual(lang("2_English", True), "eng")
        self.assertEqual(lang("en", True), "eng")
        for title in ("No.Country.for.Old.Men.2007", "It.2017", "The.Da.Vinci.Code.2006.ar", "Shang-Chi",
                      "El Camino A Breaking Bad Movie", "Come.What.May"):
            self.assertIsNone(lang(title, True), title)
        self.assertEqual(lang("In.Bruges.English", True), "eng")
        self.assertEqual(lang("Ben-Hur.1959.Arabic", True), "ara")

    def test_found_files_get_the_right_language(self):
        en = ["I don't know what you're talking about, but we have to go now.", "Where is the money? You know it is not here.",
              "He said that the man was in the house with the dog.", "What do you want me to do about it?"]
        ar = ["لا أعرف ما الذي تتحدث عنه، لكن علينا الذهاب الآن.", "أين المال؟ أنت تعلم أنه ليس هنا.",
              "قال إن الرجل كان في المنزل مع الكلب."]
        cases = [("No.Country.for.Old.Men.2007.1080p.BluRay.x264.mkv", "No.Country.for.Old.Men.2007.srt", en, "eng"),
                 ("In.Bruges.2008.720p.mkv", "In.Bruges.English.srt", en, "eng"),
                 ("The.Da.Vinci.Code.2006.1080p.mp4", "The.Da.Vinci.Code.2006.ar.srt", ar, "ara"),
                 ("Ben-Hur.1959.1080p.mkv", "Ben-Hur.1959.Arabic.srt", ar, "ara"),
                 ("It.2017.1080p.WEB-DL.mkv", "It.2017.srt", en, "eng"),
                 ("Movie.mkv", "Movie.ara.srt", en, "eng"),           # name says Arabic, the text is English
                 ("Movie.mkv", "Movie.fr.srt", en, "fre")]            # same script: the name wins
        for k, (video, sub, lines, want) in enumerate(cases):
            with self.subTest(sub=sub):
                folder = self.tmp / f"dl{k}"
                m = self.movie(video, folder)
                (folder / sub).write_text(srt_text(lines * 5), encoding="utf-8")
                found = sidecar.find_sidecars(m)
                self.assertEqual([f["language"] for f in found], [want])


class DecodeAndAssTests(Base):
    def test_mostly_utf8_sidecar(self):
        """An appended cp1252 credit line keeps the Arabic UTF-8 text readable."""
        m = self.movie()
        body = srt_text(AR * 6).encode("utf-8") + "\n99\n00:09:00,000 --> 00:09:02,000\nSubtitles © 2021\n".encode("cp1252")
        (self.tmp / f"{m.stem}.ar.srt").write_bytes(body)
        r = sidecar.prepare_sidecars(m, self.tmp / "job")[0]
        self.assertEqual((r["encoding"], r["language"]), ("utf-8+cp1252", "ara"))
        cues = srt.read_srt(r["srt"])
        self.assertEqual(cues[0].text, AR[0])
        self.assertEqual(cues[-1].text, "Subtitles © 2021")

    def test_ass_reading_copy_without_ffmpeg(self):
        """Vector drawings and duplicate layered signs never reach the reading copy, and
        there are no style-derived <font> tags; ASS no longer needs ffmpeg."""
        m = self.movie()
        ass = ASS + ("Dialogue: 0,0:00:30.00,0:00:32.00,Default,,0,0,0,,{\\an8}EXIT, NORTH\n"
                     "Dialogue: 1,0:00:30.00,0:00:32.00,Default,,0,0,0,,{\\an8}EXIT, NORTH\n"
                     "Dialogue: 0,0:00:33.00,0:00:35.00,Default,,0,0,0,,{\\p1}m 0 0 l 100 0 100 100 0 100{\\p0}\n"
                     "Dialogue: 0,0:00:36.00,0:00:38.00,Default,,0,0,0,,Hello there, {\\i1}friend{\\i0}.\n")
        (self.tmp / f"{m.stem}.en.ass").write_text(ass, encoding="utf-8")
        with mock.patch.object(config, "tools", return_value={"ffmpeg": None, "ffprobe": None, "claude": None}):
            r = sidecar.prepare_sidecars(m, self.tmp / "job")[0]
        self.assertNotIn("error", r)
        texts = [c.text for c in srt.read_srt(r["srt"])]
        self.assertEqual(texts.count("EXIT, NORTH"), 1)
        self.assertIn("Hello there, <i>friend</i>.", texts)
        self.assertFalse(any("m 0 0 l" in t or "<font" in t or "{" in t for t in texts), texts)
        self.assertEqual(r["cues"], len(EN) + 2)
        self.assertEqual(len(tracks.read_ass_events(r["ass"])), len(EN) + 4)     # the styled copy keeps all


class OffsetTests(Base):
    """The ext_NN copies are on the movie's container timeline (+ probe start_time)."""

    def test_srt_and_ass_are_shifted(self):
        m = self.movie()
        (self.tmp / f"{m.stem}.srt").write_text(srt_text(EN), encoding="utf-8")
        (self.tmp / f"{m.stem}.ar.ass").write_text(ASS.replace("Default,,0,0,0,,", "Default,,0,0,0,,"), encoding="utf-8")
        out = self.tmp / "job"
        res = sidecar.prepare_sidecars(m, out, offset=1.4)
        by = {Path(r["path"]).suffix: r for r in res}
        self.assertTrue(all(r["offset"] == 1.4 for r in res))
        src = srt.parse_srt_text(srt_text(EN))
        got = srt.read_srt(by[".srt"]["srt"])
        self.assertEqual([round(c.start, 3) for c in got], [round(c.start + 1.4, 3) for c in src])
        self.assertEqual([c.text for c in got], [c.text for c in src])
        ev = tracks.read_ass_events(by[".ass"]["ass"])
        self.assertEqual([round(e["start"], 2) for e in ev], [round(2 + 3 * i + 1.4, 2) for i in range(len(EN))])
        self.assertEqual([round(c.start, 2) for c in srt.read_srt(by[".ass"]["srt"])],
                         [round(2 + 3 * i + 1.4, 2) for i in range(len(EN))])
        # the same offset again: nothing is rewritten; another offset: redone
        stamp = Path(by[".srt"]["srt"]).stat().st_mtime_ns
        time.sleep(0.02)
        self.assertEqual(sidecar.prepare_sidecars(m, out, offset=1.4), res)
        self.assertEqual(Path(by[".srt"]["srt"]).stat().st_mtime_ns, stamp)
        res600 = sidecar.prepare_sidecars(m, out, offset=600.0)
        got = srt.read_srt([r for r in res600 if r["path"].endswith(".srt")][0]["srt"])
        self.assertAlmostEqual(got[0].start, src[0].start + 600.0, places=3)
        self.assertEqual([r["id"] for r in res600], [r["id"] for r in res])          # same ids
        res0 = sidecar.prepare_sidecars(m, out, start_time=0.0001)                    # alias; < 0.5 ms = none
        self.assertEqual(res0[0]["offset"], 0.0)
        self.assertAlmostEqual(srt.read_srt(res0[0]["srt"])[0].start, src[0].start, places=3)

    def test_normalize_offset_and_negative(self):
        m = self.movie()
        sub = self.tmp / f"{m.stem}.srt"
        sub.write_text("1\n00:00:00,500 --> 00:00:01,500\nfirst\n\n2\n00:00:03,000 --> 00:00:04,000\nsecond\n", encoding="utf-8")
        info = sidecar.find_sidecars(m)[0]
        r = sidecar.normalize(info, self.tmp / "job", 50, offset=2.0)
        self.assertEqual((r["id"], r["offset"], r["cues"]), ("x50", 2.0, 2))
        self.assertEqual([(c.start, c.end) for c in srt.read_srt(r["srt"])], [(2.5, 3.5), (5.0, 6.0)])
        r = sidecar.normalize(info, self.tmp / "job", 51, -1.0)
        self.assertEqual([(c.start, c.end, c.text) for c in srt.read_srt(r["srt"])],
                         [(0.0, 0.5, "first"), (2.0, 3.0, "second")])

    @unittest.skipUnless(config.tools()["ffmpeg"], "ffmpeg missing")
    def test_vtt_is_shifted(self):
        m = self.movie()
        (self.tmp / f"{m.stem}.en.vtt").write_text(
            "WEBVTT\n\n00:01.000 --> 00:02.000\nHello there.\n\n00:00:03.000 --> 00:00:04.500\nGeneral Kenobi.\n",
            encoding="utf-8")
        r = sidecar.prepare_sidecars(m, self.tmp / "job", offset=10.0)[0]
        self.assertNotIn("error", r)
        self.assertEqual([(c.start, c.end, c.text) for c in srt.read_srt(r["srt"])],
                         [(11.0, 12.0, "Hello there."), (13.0, 14.5, "General Kenobi.")])


class StalenessTests(Base):
    """A replaced, removed or added sidecar file is noticed by prepare_sidecars."""

    def test_changed_vanished_and_new_files(self):
        m = self.movie()
        sub = self.tmp / f"{m.stem}.srt"
        sub.write_text("1\n00:00:01,000 --> 00:00:02,000\nOLD out-of-sync line\n", encoding="utf-8")
        out = self.tmp / "job"
        first = sidecar.prepare_sidecars(m, out)
        r = first[0]
        st = sub.stat()
        self.assertEqual((r["src_size"], r["src_mtime"]), (st.st_size, st.st_mtime))
        self.assertTrue(r["src_sha1"] and r["norm"] == sidecar.NORM_VERSION)
        self.assertTrue(sidecar.is_current(r))
        self.assertFalse(sidecar.is_current(r, offset=1.0))
        # replaced by a corrected file of the SAME size and the same modification time (zip extraction)
        sub.write_text("1\n00:00:31,000 --> 00:00:32,000\nNEW out-of-sync line\n", encoding="utf-8")
        os.utime(sub, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertEqual(sub.stat().st_size, st.st_size)
        self.assertFalse(sidecar.is_current(r))
        second = sidecar.prepare_sidecars(m, out)
        self.assertEqual(second[0]["id"], "x00")
        self.assertEqual([(c.start, c.text) for c in srt.read_srt(second[0]["srt"])], [(31.0, "NEW out-of-sync line")])
        saved = json.loads((out / "sidecars.json").read_text(encoding="utf-8"))
        self.assertEqual(saved[0]["src_sha1"], second[0]["src_sha1"])
        # a new file keeps the ids of the others; a vanished one is dropped
        (self.tmp / f"{m.stem}.ar.srt").write_text(srt_text(AR), encoding="utf-8")
        (self.tmp / f"{m.stem}.en.srt").write_text(srt_text(EN), encoding="utf-8")
        third = sidecar.prepare_sidecars(m, out)
        ids = {r["name"]: r["id"] for r in third}
        self.assertEqual(ids[f"{m.stem}.srt"], "x00")
        self.assertEqual(sorted(ids.values()), ["x00", "x01", "x02"])
        sub.unlink()
        fourth = sidecar.prepare_sidecars(m, out)
        self.assertEqual({r["name"]: r["id"] for r in fourth},
                         {k: v for k, v in ids.items() if k != f"{m.stem}.srt"})
        self.assertEqual(len(json.loads((out / "sidecars.json").read_text(encoding="utf-8"))), 2)

    def test_old_records_are_redone(self):
        m = self.movie()
        (self.tmp / f"{m.stem}.srt").write_text(srt_text(EN), encoding="utf-8")
        out = self.tmp / "job"
        out.mkdir()
        stale = out / "ext_03.srt"
        stale.write_text("1\n00:00:01,000 --> 00:00:02,000\nstale copy\n", encoding="utf-8")
        (out / "sidecars.json").write_text(json.dumps([{     # written by an older version: no signature
            "path": str(self.tmp / f"{m.stem}.srt"), "name": f"{m.stem}.srt", "id": "x03", "srt": str(stale),
            "ass": None, "kind": "external", "language": "eng", "cues": 1}]), encoding="utf-8")
        r = sidecar.prepare_sidecars(m, out)[0]
        self.assertEqual(r["id"], "x03")                                   # the id is kept
        self.assertEqual(len(srt.read_srt(r["srt"])), len(EN))            # but the copy is redone

    def test_concurrent_calls(self):
        m = self.movie()
        (self.tmp / f"{m.stem}.srt").write_text(srt_text(EN), encoding="utf-8")
        (self.tmp / f"{m.stem}.ar.srt").write_bytes(srt_text(AR).encode("cp1256"))
        out = self.tmp / "job"
        results, errors = [], []

        def run():
            try:
                results.append(sidecar.prepare_sidecars(m, out, offset=1.0))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=run) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertTrue(all(r == results[0] for r in results))
        for r in results[0]:
            self.assertEqual(len(srt.read_srt(r["srt"])), r["cues"])


@unittest.skipUnless(LONG_MOVIE.is_file(), "reference long movie not present")
class RealFileTests(unittest.TestCase):
    def test_long_movie_sidecar(self):
        found = sidecar.find_sidecars(LONG_MOVIE)
        self.assertEqual(len(found), 1)
        f = found[0]
        self.assertTrue(f["exact"])
        self.assertEqual((f["language"], f["cues"], f["format"]), ("eng", 1326, "srt"))
        tmp = Path(tempfile.mkdtemp(prefix="ff_sidecar_real_"))
        try:
            r = sidecar.prepare_sidecars(LONG_MOVIE, tmp)[0]
            self.assertEqual(Path(r["srt"]).read_text(encoding="utf-8").count("-->"), 1326)
            src = sidecar.rank_sources({"subtitles": []}, {}, [r], "review")[0]
            self.assertEqual(src["title"], "English")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
