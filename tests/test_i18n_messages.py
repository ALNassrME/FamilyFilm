"""Translations of the Python side (docs/I18N.md §2/§4): messages through tr(), the report and the
AI prompts in the review language, and the server's catalogs / language / requirements endpoints.

These tests speak English (the default language); every test restores ``tests.TEST_LANG`` afterwards.
Run: .venv\\Scripts\\python.exe -m unittest tests.test_i18n_messages
"""
from __future__ import annotations

import http.client
import json
import os
import shutil
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import tests
import familyfilter
from familyfilter import app, config, i18n, util
from familyfilter.ai import engine as engine_mod
from familyfilter.ai import prompts
from familyfilter.edit import cutter, verify
from familyfilter.i18n import tr
from familyfilter.review import pipeline, report
from familyfilter.subs import sidecar
from familyfilter.web import server


class EnglishCase(unittest.TestCase):
    def setUp(self):
        i18n.set_language("en")

    def tearDown(self):
        i18n.set_language(tests.TEST_LANG)


class MessageTests(EnglishCase):
    def test_app_error_messages_follow_the_language(self):
        self.assertEqual(app.error_message_ar(util.Cancelled()), "The operation was cancelled.")
        msg = app.error_message_ar(PermissionError(13, "denied", r"C:\Movies\a.mkv"))
        self.assertIn(r"C:\Movies\a.mkv", msg)
        self.assertTrue(msg.startswith("No permission to access the file or folder"))
        with self.assertRaises(app.AppError) as cm:
            app.movie_path("")
        self.assertEqual(cm.exception.message_ar, tr("srv.movie_path_empty"))
        self.assertIn("Browse", cm.exception.message_ar)
        i18n.set_language("ar")
        self.assertEqual(app.error_message_ar(util.Cancelled()), "تم إلغاء العملية.")
        self.assertEqual(app.error_message_ar(PermissionError(13, "denied", "x.mkv")),
                         "لا توجد صلاحية للوصول إلى الملف أو المجلد: x.mkv أغلق أي برنامج يستخدمه أو اختر مجلدًا آخر.")

    def test_counted_nouns_and_composed_warnings(self):
        self.assertEqual([app._count_ar(n, "line") for n in (1, 2, 5, 40)], ["1 line", "2 lines", "5 lines", "40 lines"])
        info = {"count": 3, "refused": 1, "missing": 2, "first_h": "0:01:02"}
        self.assertEqual(app._untranslated_warning(info),
                         "3 lines of the subtitles were not translated (the first at 0:01:02), so these places appear "
                         "without a translation in the new copy. Claude declined to translate 1 line of them, and 2 lines "
                         "were missing from its answers. Create the copy again to retry (the translated lines are kept "
                         "and not requested again).")
        i18n.set_language("ar")
        self.assertEqual([app._count_ar(n, "line") for n in (1, 2, 5, 40)], ["سطر واحد", "سطران", "5 أسطر", "40 سطرًا"])
        self.assertEqual(app._untranslated_warning(info),             # the original Arabic sentence, unchanged
                         "لم تُترجَم 3 أسطر من الترجمة (أولها عند 0:01:02)، فتظهر هذه المواضع في النسخة الجديدة دون "
                         "ترجمة. امتنع Claude عن ترجمة سطر واحد منها، ولم يرد سطران في إجاباته. أعد إنشاء النسخة لإعادة "
                         "المحاولة (الأسطر المترجمة محفوظة ولا تُطلب مرة أخرى).")

    def test_stage_tables_translate_when_read(self):
        self.assertEqual(list(pipeline.STAGES)[0], ("probe", "Checking the movie file"))
        self.assertEqual(pipeline.STAGE_LABELS_AR["report"], "Writing the report")
        self.assertEqual(pipeline.AR["done"], "The review is complete.")
        self.assertEqual(cutter.KIND_AR["pause"], "at a pause in the speech")
        self.assertEqual(app.EDIT_STAGE_LABELS["cut"], "Creating the new copy")
        i18n.set_language("ar")
        self.assertEqual(list(pipeline.STAGES)[0], ("probe", "فحص ملف الفلم"))
        self.assertEqual(cutter.KIND_AR["pause"], "في توقف بين الكلام")

    def test_engine_errors_and_fatal_check_in_every_language(self):
        self.assertTrue(engine_mod.AR["no_key"].startswith("No Claude API key"))
        self.assertEqual(engine_mod.RefusalError().message_ar, tr("ai.refusal"))
        arabic = engine_mod.AR.text("spend_limit", "ar")                # raised before a language switch
        self.assertTrue(pipeline._is_fatal(arabic))
        self.assertTrue(pipeline._is_fatal(engine_mod.AR["rate_limit"]))
        self.assertFalse(pipeline._is_fatal(engine_mod.AR["connection"]))

    def test_cutter_and_verify_texts(self):
        res = {"splices": [], "exact": True, "decode_ok": True, "duration_ok": True}
        self.assertEqual(verify._summary_ar(res), "There are no cut points in this copy.")
        res = {"splices": [{"n": 1, "resume_ok": False, "end_ok": True, "leaked_frames": 0, "decode_errors": 0},
                           {"n": 2, "resume_ok": True, "end_ok": True, "leaked_frames": 0, "decode_errors": 0,
                            "audio_notes": ["click"]}],
               "exact": False, "decode_ok": True, "duration_ok": False}
        text = verify._summary_ar(res)
        self.assertIn("Cut points checked (2); these need checking: 1.", text)
        self.assertIn("at cut point 2 (", text)
        self.assertTrue(text.endswith("The duration of the output file differs from the expected one."))
        self.assertEqual(cutter._uncovered_warning([{"id": "I01", "label": "Kiss", "kept_s": 1.25}], ["I01"]),
                         "These segments were not removed completely from the new copy: “Kiss” (1.2 s of it left). "
                         "Check them before watching.")

    def test_subtitle_labels_and_language_names(self):
        src = {"language": "fre", "kind": "external", "name": "a.srt", "cues": 10, "hearing_impaired": True}
        self.assertEqual(sidecar.label_ar(src), "French (SDH) — external file: a.srt — 10 lines")
        self.assertEqual(app.lang_names()["slo"], "Slovak")
        fr = next(e for e in app.languages() if e["code"] == "fr")
        self.assertEqual((fr["name_ar"], fr["name_en"]), ("French", "French"))
        i18n.set_language("ar")
        self.assertEqual(sidecar.label_ar(src), "الفرنسية (لضعاف السمع) — ملف خارجي: a.srt — 10 سطرًا")
        self.assertEqual(app.lang_names()["slo"], "السلوفاكية")


class ReportTests(EnglishCase):
    def setUp(self):
        super().setUp()
        self.tmp = Path(tempfile.mkdtemp(prefix="ff_i18n_rep_"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        super().tearDown()

    def make(self, language):
        item = {"id": "I01", "category": "kissing", "severity": "mild", "start": 10.0, "end": 14.0,
                "title_ar": "A kiss", "description_ar": "The hero kisses the heroine.", "source": "visual"}
        return report.new_report({"path": r"C:\Movies\Test.mkv", "duration": 5400.0, "video": "HEVC 1920×1080"},
                                 [item], engine="mock", language=language)

    def test_report_in_english(self):
        rep = self.make("en")
        self.assertEqual(rep["language"], "en")
        self.assertTrue(rep["summary_ar"].startswith("Review result — Inappropriate: 1 scene (duration"))
        h = report.render_html(rep, self.tmp).read_text(encoding="utf-8")
        self.assertIn('<html lang="en" dir="ltr">', h)
        for text in ("<title>Family Film report — Test.mkv</title>", "<h1>Movie review report</h1>",
                     "<th>Picture</th>", "<th>Severity</th>", "Movie duration: <b>", "Kissing", "Mild",
                     "<h2>Inappropriate <span", "Nothing was found in this category."):
            self.assertIn(text, h)
        self.assertNotRegex(h, "[\u0600-\u06FF]")                     # not one Arabic label

    def test_report_in_arabic_and_lang_override(self):
        rep = self.make("ar")
        self.assertEqual(rep["language"], "ar")
        self.assertTrue(rep["summary_ar"].startswith("نتيجة المراجعة — غير لائق: مشهد واحد"))
        h = report.render_html(rep, self.tmp).read_text(encoding="utf-8")
        self.assertIn('<html lang="ar" dir="rtl">', h)
        self.assertIn("<h1>تقرير مراجعة الفلم</h1>", h)
        # an English report shown in Arabic: Arabic labels, the summary rebuilt in Arabic
        h = report.render_html(self.make("en"), self.tmp, lang="ar").read_text(encoding="utf-8")
        self.assertIn('<html lang="ar" dir="rtl">', h)
        self.assertIn("نتيجة المراجعة — غير لائق: مشهد واحد", h)
        self.assertIn("<th>الصورة</th>", h)
        self.assertEqual(report.category_label("kissing", "ar"), "قبلة")
        self.assertEqual(report.category_label("unknown", "en"), "For your information")


class PromptLanguageTests(EnglishCase):
    def test_arabic_prompts_are_the_original_ones(self):
        self.assertEqual(prompts.system_prompt("ar"), prompts.SYSTEM_PROMPT)
        system, prompt = prompts.subtitle_scan_prompt([], lang="ar")
        self.assertEqual(system, prompts.SYSTEM_PROMPT)
        self.assertIn("note_ar: a short neutral Arabic note such as", prompt)

    def test_prompts_carry_the_language(self):
        system = prompts.system_prompt("en")
        self.assertIn("are written in English", system)
        self.assertNotIn("Modern Standard Arabic: name the kind", system)
        self.assertIn("are written in French", prompts.system_prompt("fr"))
        system, prompt = prompts.subtitle_scan_prompt([], lang="fr")
        self.assertIn("are written in French", system)
        self.assertIn("note_ar: a short neutral note in French", prompt)
        _system, prompt = prompts.sheet_scan_prompt([], lang="de")
        self.assertIn("what_ar: one short neutral sentence in German", prompt)
        # the default is the interface language
        self.assertEqual(prompts.subtitle_scan_prompt([])[0], prompts.system_prompt("en"))
        found = {"findings": [{"start": "00:00:01.000", "end": "00:00:02.000", "category": "language",
                               "severity": "mild", "quote": "Damn", "note_ar": ""}]}
        self.assertEqual(prompts.interpret_subtitle_scan(found, lang="en")[0]["title_ar"], "Bad language")
        self.assertEqual(prompts.interpret_subtitle_scan(found, lang="ar")[0]["title_ar"], "ألفاظ")

    def test_review_captures_the_language(self):
        tmp = Path(tempfile.mkdtemp(prefix="ff_i18n_rev_"))
        try:
            eng = engine_mod.MockEngine(fixtures_dir=tmp)
            rv = pipeline._Review(tmp / "movie.mkv", util.Progress("review"), {}, eng, tmp,
                                  fresh=False, retry_refused=False)
            self.assertEqual(rv.lang, "en")
            self.assertEqual(rv._system_digest, pipeline._digest(prompts.system_prompt("en")))
            i18n.set_language("ar")
            rv = pipeline._Review(tmp / "movie.mkv", util.Progress("review"), {}, eng, tmp,
                                  fresh=False, retry_refused=False)
            self.assertEqual(rv._system_digest, pipeline._digest(prompts.SYSTEM_PROMPT))   # older caches stay valid
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


# ----------------------------------------------------------------------------- server

_SAVED_ENV: dict = {}
_HOME: Path | None = None
SRV = None


def setUpModule():
    global _HOME, SRV
    _HOME = Path(tempfile.mkdtemp(prefix="ff_i18n_home_"))
    for key in ("APPDATA", "LOCALAPPDATA"):
        _SAVED_ENV[key] = os.environ.get(key)
    os.environ["APPDATA"] = str(_HOME / "AppData")
    os.environ["LOCALAPPDATA"] = str(_HOME / "Local")
    cfg = config.load()
    cfg["engine"] = "mock"
    config.save(cfg)
    SRV, _thread, _base = server.start_in_thread(0)


def tearDownModule():
    if SRV is not None:
        SRV.shutdown()
        SRV.server_close()
    for key, value in _SAVED_ENV.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    config.tools(refresh=True)
    if _HOME is not None:
        shutil.rmtree(_HOME, ignore_errors=True)


def request(method, path, body=None, *, token=True):
    conn = http.client.HTTPConnection("127.0.0.1", SRV.server_address[1], timeout=60)
    headers = {"X-Requested-With": server.CSRF_VALUE}
    if token:
        headers[server.TOKEN_HEADER] = SRV.token
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    conn.request(method, path, body=data, headers=headers)
    resp = conn.getresponse()
    payload = resp.read()
    conn.close()
    ctype = resp.headers.get("Content-Type", "")
    return resp.status, (json.loads(payload) if ctype.startswith("application/json") else payload), resp.headers


class ServerTests(EnglishCase):
    def test_catalogs_are_public_and_revalidated(self):
        status, body, hdrs = request("GET", "/i18n/en.json", token=False)
        self.assertEqual(status, 200)
        self.assertEqual(hdrs["Cache-Control"], "no-cache")
        self.assertEqual(body["app.name"], "Family Film")
        self.assertEqual(body["srv.cancelled"], "The operation was cancelled.")
        status, body, _h = request("GET", "/i18n/ar.json", token=False)
        self.assertEqual((status, body["app.name"]), (200, "فلم عائلي"))
        for code in i18n.codes():                              # every language answers (maybe {} for now)
            status, body, _h = request("GET", f"/i18n/{code}.json", token=False)
            self.assertEqual(status, 200, code)
            self.assertIsInstance(body, dict)
        status, body, _h = request("GET", "/i18n/languages.json", token=False)
        self.assertEqual((status, len(body)), (200, 25))
        self.assertEqual(request("GET", "/i18n/xx.json", token=False)[0], 404)
        self.assertEqual(request("GET", "/i18n/../app.py", token=False)[0], 404)

    def test_languages_endpoint(self):
        status, body, _h = request("GET", "/api/languages")
        self.assertEqual(status, 200)
        self.assertEqual(len(body["languages"]), 25)
        self.assertEqual(body["languages"][0], {"code": "en", "name": "English", "native": "English", "rtl": False})
        self.assertEqual((body["current"], body["default"]), ("en", "en"))
        self.assertTrue(any(t["code"] == "fr" for t in body["targets"]))          # translation targets
        self.assertEqual(request("GET", "/api/languages", token=False)[0], 403)

    def test_ui_language_setting(self):
        status, body, _h = request("GET", "/api/settings")
        self.assertEqual(status, 200)
        self.assertIn("ui_language", body["settings"])
        status, body, _h = request("POST", "/api/settings", {"ui_language": "fr-FR"})
        self.assertEqual((status, body["settings"]["ui_language"]), (200, "fr"))
        self.assertEqual(config.get("ui_language"), "fr")
        status, body, _h = request("POST", "/api/settings", {"ui_language": "klingon"})
        self.assertEqual((status, body["error_ar"]), (400, "Unknown interface language."))
        self.assertEqual(config.get("ui_language"), "fr")
        request("POST", "/api/settings", {"ui_language": "en"})

    def test_deps_endpoints_with_a_fake_module(self):
        calls = []

        def install(name, progress):
            calls.append(name)
            progress.set(fraction=1.0, message_ar="installed")
            return {"ok": True, "name": name, "path": "C:/tools/ffmpeg.exe"}

        fake = types.ModuleType("familyfilter.deps")
        fake.status = lambda: {"ffmpeg": {"ok": False, "path": None, "version": "", "source": "none",
                                          "problem": "missing"},
                               "claude_cli": {"ok": True, "path": "C:/c/claude.exe", "version": "2.1",
                                              "logged_in": True},
                               "webview2": {"ok": True, "version": "131.0"}}
        fake.install = install
        with mock.patch.dict(sys.modules, {"familyfilter.deps": fake}), \
                mock.patch.object(familyfilter, "deps", fake, create=True):
            status, body, _h = request("GET", "/api/deps")
            self.assertEqual(status, 200)
            self.assertTrue(body["ok"])
            self.assertEqual(body["ffmpeg"]["problem"], "missing")
            self.assertTrue(body["webview2"]["ok"])
            status, body, _h = request("POST", "/api/deps/install", {"name": "nope"})
            self.assertEqual((status, body["error_ar"]), (400, "Unknown requirement."))
            status, body, _h = request("POST", "/api/deps/install", {"name": "ffmpeg"})
            self.assertEqual(status, 200)
            self.assertTrue(body["ok"])
            job = body["job_id"]
            deadline = time.time() + 20
            while time.time() < deadline:
                status, info, _h = request("GET", f"/api/job/{job}")
                if info.get("state") != "running":
                    break
                time.sleep(0.05)
            self.assertEqual((info["state"], info["kind"]), ("done", "deps"))
            self.assertEqual(info["result"]["name"], "ffmpeg")
            self.assertEqual(calls, ["ffmpeg"])

    def test_deps_missing_answers_503(self):
        saved = familyfilter.__dict__.pop("deps", None)
        try:
            with mock.patch.dict(sys.modules, {"familyfilter.deps": None}):
                status, body, _h = request("GET", "/api/deps")
                self.assertEqual((status, body["error_ar"]), (503, tr("srv.deps_unavailable")))
                status, body, _h = request("POST", "/api/deps/install", {"name": "ffmpeg"})
                self.assertEqual(status, 503)
        finally:
            if saved is not None:
                familyfilter.deps = saved


if __name__ == "__main__":
    unittest.main()
