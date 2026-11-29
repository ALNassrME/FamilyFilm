"""Tests for the web part: familyfilter/app.py (job orchestration) and familyfilter/web/server.py
(HTTP server + JSON API), plus the static UI files.

Run from the program root:  .venv/Scripts/python.exe -m unittest tests.test_web -v

Isolation (DESIGN §10): ffmpeg is resolved with the real environment first, then APPDATA and
LOCALAPPDATA point at a temporary folder (settings with ``ffmpeg_dir``) for the whole module; every
output goes to a temporary folder, never next to a test movie. The real 4K excerpt (DESIGN §12, or
FAMILYFILTER_TEST_MP4) is only read; its tests are skipped when it is missing. Synthetic media come
from tests/make_test_media.py (cached in %TEMP%/familyfilter_test_media or FF_TEST_MEDIA_DIR).
"""
from __future__ import annotations

import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from html import unescape as html_unescape
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from familyfilter import APP_NAME, app, config, util  # noqa: E402
from familyfilter.i18n import tr  # noqa: E402
from familyfilter.ai import engine as engine_mod  # noqa: E402
from familyfilter.ai import schemas  # noqa: E402
from familyfilter.review import report as rpt  # noqa: E402
from familyfilter.subs import srt  # noqa: E402
from familyfilter.web import server  # noqa: E402

import tests  # noqa: E402  (real media locations, the test language)
REAL_MP4 = tests.REAL_MP4                                   # tests/media/hdr_dv_excerpt.mp4 or FAMILYFILTER_TEST_MP4
MEDIA_DIR = Path(os.environ.get("FF_TEST_MEDIA_DIR") or Path(tempfile.gettempdir()) / "familyfilter_test_media")
STATIC = ROOT / "familyfilter" / "web" / "static"
FAKE_CLI = ROOT / "tests" / "fixtures" / "fake_claude.cmd"      # runs fake_claude.py with the venv Python
ARABIC_RE = re.compile(r"[\u0600-\u06FF]")

TOOLS: dict = {}
HAVE_FF = False
_SAVED_ENV: dict = {}
_HOME: Path | None = None
SRV = None
PORT = 0


def setUpModule():
    global TOOLS, HAVE_FF, _HOME, SRV, PORT
    TOOLS = config.tools()                       # resolved with the real environment (DESIGN §10)
    HAVE_FF = bool(TOOLS.get("ffmpeg") and TOOLS.get("ffprobe"))
    _HOME = Path(tempfile.mkdtemp(prefix="ffweb_home_"))
    for key in ("APPDATA", "LOCALAPPDATA", "ANTHROPIC_API_KEY"):
        _SAVED_ENV[key] = os.environ.get(key)
    os.environ.pop("ANTHROPIC_API_KEY", None)
    os.environ["APPDATA"] = str(_HOME / "AppData")
    os.environ["LOCALAPPDATA"] = str(_HOME / "Local")
    cfg = config.load()
    if HAVE_FF:
        cfg["ffmpeg_dir"] = str(Path(TOOLS["ffmpeg"]).parent)
    cfg["engine"] = "mock"
    cfg["cli_path"] = ""
    config.save(cfg)
    TOOLS = config.tools(refresh=True)
    SRV, _thread, _base = server.start_in_thread(0)
    PORT = SRV.server_address[1]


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


# ============================================================================ helpers

def request(method: str, path: str, body=None, headers=None, *, csrf: bool = True, raw: bool = False,
            token: bool = True, port: int | None = None):
    """One HTTP request to the test server -> (status, json dict | bytes[, headers]). The server's
    per-run API token is sent unless ``token=False``."""
    conn = http.client.HTTPConnection("127.0.0.1", port or PORT, timeout=300)
    h = {"X-Requested-With": "FamilyFilter"} if csrf else {}
    if token:
        h[server.TOKEN_HEADER] = SRV.token
    data = None
    if body is not None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        h["Content-Type"] = "application/json"
    h.update(headers or {})
    conn.putrequest(method, path, skip_host="Host" in h, skip_accept_encoding=True)
    for k, v in h.items():
        if v is not None:
            conn.putheader(k, v)
    if data is not None:
        conn.putheader("Content-Length", str(len(data)))
    conn.endheaders(data)
    resp = conn.getresponse()
    payload = resp.read()
    hdrs = resp.headers
    conn.close()
    if raw:
        return resp.status, payload, hdrs
    ctype = hdrs.get("Content-Type", "")
    return resp.status, (json.loads(payload.decode("utf-8")) if ctype.startswith("application/json") else payload)


def get(path, **kw):
    return request("GET", path, **kw)


def post(path, body=None, **kw):
    return request("POST", path, body if body is not None else {}, **kw)


def q(value) -> str:
    return urllib.parse.quote(str(value), safe="")


def wait_job(job_id: str, timeout: float = 300.0) -> dict:
    end = time.time() + timeout
    info = {}
    while time.time() < end:
        status, info = get(f"/api/job/{job_id}")
        if status != 200:
            raise AssertionError(f"job {job_id}: HTTP {status} {info}")
        if info["state"] != "running":
            return info
        time.sleep(0.25)
    raise AssertionError(f"job {job_id} still running after {timeout}s: {info.get('stage')} {info.get('message_ar')}")


def wait_local_job(job_id: str, timeout: float = 30.0) -> dict:
    end = time.time() + timeout
    while time.time() < end:
        info = app.job_info(job_id)
        if info and info["state"] != "running":
            return info
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} did not finish")


def has_arabic(text) -> bool:
    return bool(ARABIC_RE.search(str(text or "")))


def ffprobe_json(path, *args) -> dict:
    rc, out, err = util.run_text([TOOLS["ffprobe"], "-v", "error", *args, "-of", "json", str(path)], timeout=120)
    if rc != 0:
        raise AssertionError(err)
    return json.loads(out)


def synthetic(kind: str = "h264_srt_ass") -> Path:
    if not HAVE_FF:
        raise unittest.SkipTest("ffmpeg/ffprobe not found")
    from tests import make_test_media
    return make_test_media.make(kind, MEDIA_DIR)


def fake_movie(folder: Path, name: str = "Film [2000] 'x' فلم.mkv", size: int = 2048) -> Path:
    """A small file standing in for a movie (endpoints that do not read the media)."""
    folder.mkdir(parents=True, exist_ok=True)
    p = folder / name
    p.write_bytes(os.urandom(size))
    return p


def tiny_jpeg() -> bytes:
    """A real 16x16 JPEG made by ffmpeg (falls back to a JPEG header when ffmpeg is missing)."""
    if HAVE_FF:
        tmp = Path(tempfile.mkdtemp(prefix="ffweb_jpg_"))
        out = tmp / "x.jpg"
        util.run([TOOLS["ffmpeg"], "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=red:s=16x16", "-frames:v", "1",
                  str(out)], timeout=60)
        data = out.read_bytes() if out.is_file() else b""
        shutil.rmtree(tmp, ignore_errors=True)
        if data:
            return data
    return b"\xff\xd8\xff\xe0" + b"\x00" * 64 + b"\xff\xd9"


def sample_items(thumb: str | None = None) -> list[dict]:
    items = [
        {"category": "kissing", "severity": "moderate", "start": 10.0, "end": 16.0, "title_ar": "قبلة",
         "description_ar": "قبلة بين رجل وامرأة.", "source": "visual", "verified": True},
        {"category": "language", "severity": "mild", "start": 30.0, "end": 31.5, "title_ar": "لفظ",
         "description_ar": "شتيمة.", "quotes": ["Damn, that was close!"], "source": "subtitle"},
        {"category": "violence", "severity": "severe", "start": 40.0, "end": 44.0, "title_ar": "قتال",
         "description_ar": "عراك بالأيدي.", "source": "both", "verified": True},
        {"category": "kissing", "severity": "mild", "start": 50.0, "end": 51.0, "title_ar": "عناق",
         "description_ar": "عناق بين رجلين.", "false_positive": True,
         "false_positive_reason_ar": "عناق عائلي وليس قبلة."},
    ]
    if thumb:
        for it in items:
            it["thumbs"] = [thumb]
    return rpt.assign_ids(items)


def write_report(movie: Path, items: list[dict], probe: dict | None = None) -> Path:
    jd = config.job_dir(movie)
    movie_block = rpt.movie_info(probe) if probe else {"path": str(movie), "duration": 60.0, "video": "H264"}
    rep = rpt.new_report(movie_block, items, engine="mock", model="mock")
    return rpt.save_report(jd, rep)


class EchoEngine(engine_mod.MockEngine):
    """Mock engine that "translates" every line it is asked for (TRANSLATE_BATCH) and keeps every
    family-check line (FAMILY_BATCH); other schemas get their minimal answer."""

    def __init__(self):
        super().__init__({"engine": "mock"}, responses=self._answer)

    @staticmethod
    def _answer(tag, system, prompt, images, schema):
        name = schemas.name_of(schema)
        ns = [int(m.group(1)) for m in re.finditer(r"(?m)^(\d+)\|", prompt)]
        if name == "TRANSLATE_BATCH":
            return {"lines": [{"n": n, "text": f"سطر مترجم {n}"} for n in ns]}
        if name == "FAMILY_BATCH":
            return {"lines": [{"n": n, "action": "keep", "text": ""} for n in ns]}
        return schemas.minimal_object(schema)


# ============================================================================ static files + security

class TestStaticAndSecurity(unittest.TestCase):
    def test_index_is_translated_and_offline(self):
        # English by default; every text comes from the catalogs (data-i18n keys), the page switches
        # <html lang dir> itself (rtl for ar / ur / fa) - tests/test_ui.py checks the keys in detail
        status, body, hdrs = get("/", raw=True)
        self.assertEqual(status, 200)
        self.assertTrue(hdrs["Content-Type"].startswith("text/html"))
        html = body.decode("utf-8")
        self.assertIn('lang="en"', html)
        self.assertIn('dir="ltr"', html)
        self.assertIn("Content-Security-Policy", hdrs)
        for section in ("ui.step_movie", "ui.step_review", "ui.step_report", "ui.step_subs", "ui.step_create",
                        "ui.settings"):
            self.assertIn(f'data-i18n="{section}"', html)
        for key in ("ui.sel_inappropriate", "ui.sel_violence", "ui.sel_none", "ui.print", "ui.family_safe",
                    "ui.family_only", "ui.login", "ui.check_connection", "srv.engine_anthropic", "srv.engine_cli"):
            self.assertIn(f'data-i18n="{key}"', html)
        ar = json.loads((STATIC / "i18n" / "ar.json").read_text(encoding="utf-8"))
        for key, text in (("ui.sel_inappropriate", "حدد كل غير اللائق"), ("ui.print", "فتح التقرير للطباعة"),
                          ("ui.family_only", "تنقية الترجمة الحالية فقط"), ("srv.engine_anthropic", "Claude API (مفتاح)"),
                          ("srv.engine_cli", "اشتراك Claude عبر Claude Code")):
            self.assertEqual(ar.get(key), text, key)
        for name in ("index.html", "app.js", "style.css"):     # no CDN / external resource
            text = (STATIC / name).read_text(encoding="utf-8")
            self.assertNotRegex(text, r"""(src|href)\s*=\s*["']https?://""", name)
            self.assertNotRegex(text, r"url\(\s*['\"]?https?://", name)
            self.assertNotRegex(text, r"@import", name)
            self.assertNotRegex(text, r"fetch\(\s*['\"`]https?://", name)

    def test_static_files_and_types(self):
        for path, ctype in (("/app.js", "text/javascript"), ("/style.css", "text/css"),
                            ("/index.html", "text/html")):
            status, body, hdrs = get(path, raw=True)
            self.assertEqual(status, 200, path)
            self.assertTrue(hdrs["Content-Type"].startswith(ctype), (path, hdrs["Content-Type"]))
            self.assertGreater(len(body), 100)
        css = (STATIC / "style.css").read_text(encoding="utf-8")
        self.assertIn('"Segoe UI", "Segoe UI Historic", "Nirmala UI", "Leelawadee UI"', css)   # every script
        self.assertIn("prefers-color-scheme: dark", css)

    def test_static_traversal_is_refused(self):
        for path in ("/../familyfilter/app.py", "/static/../server.py", "/%2e%2e/%2e%2e/requirements.txt",
                     "/..%5c..%5crequirements.txt", "/server.py", "/static/x/../../server.py", "/web/server.py",
                     "/C:/Windows/win.ini"):
            status, _body = get(path)
            self.assertEqual(status, 404, path)

    def test_post_needs_csrf_header_and_json(self):
        status, body = post("/api/settings", {"parallel_requests": 2}, csrf=False)
        self.assertEqual(status, 403)
        self.assertTrue(has_arabic(body["error_ar"]))
        status, _ = request("POST", "/api/settings", b"parallel_requests=2",
                            headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 403)
        status, _ = request("POST", "/api/settings", b"{}", headers={"Content-Type": "text/plain"})
        self.assertEqual(status, 403)

    def test_foreign_host_origin_and_cross_site_are_refused(self):
        self.assertEqual(get("/api/settings", headers={"Host": "evil.example:80"})[0], 403)
        self.assertEqual(get("/", headers={"Host": f"attacker.test:{PORT}"})[0], 403)
        self.assertEqual(post("/api/settings", {}, headers={"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(get("/api/settings", headers={"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(get("/api/settings", headers={"Sec-Fetch-Site": "same-site"})[0], 403)
        # our own origin and host forms are fine
        self.assertEqual(get("/api/settings", headers={"Host": f"localhost:{PORT}",
                                                       "Sec-Fetch-Site": "same-origin"})[0], 200)
        self.assertEqual(post("/api/engine/check", {}, headers={"Origin": f"http://127.0.0.1:{PORT}"})[0], 200)

    def test_other_methods_and_unknown_api(self):
        self.assertEqual(request("OPTIONS", "/api/settings")[0], 405)
        self.assertEqual(request("PUT", "/api/settings", {})[0], 405)
        status, body = get("/api/nothing-here")
        self.assertEqual(status, 404)
        self.assertTrue(has_arabic(body["error_ar"]))
        status, body = post("/api/settings", b"{not json")
        self.assertEqual(status, 400)
        self.assertTrue(has_arabic(body["error_ar"]))

    def test_ping_identifies_the_app(self):
        status, body = get("/api/ping")
        self.assertEqual(status, 200)
        self.assertEqual((body["app"], body["version"]), (APP_NAME, server.__version__))

    def test_busy_port_moves_to_the_next_one(self):
        srv = server.make_server(PORT, tries=5)       # PORT is taken by the test server
        try:
            self.assertNotEqual(srv.server_address[1], PORT)
            self.assertEqual(srv.server_address[0], "127.0.0.1")
        finally:
            srv.server_close()


# ============================================================================ settings

class TestSettings(unittest.TestCase):
    def tearDown(self):
        cfg = config.load()
        cfg.update(engine="mock", api_key="", cli_path="", output_dir="", parallel_requests=3,
                   model_api="claude-opus-5-5", model_cli="opus")
        config.save(cfg)

    def test_get_settings_never_returns_the_key(self):
        status, body = get("/api/settings")
        self.assertEqual(status, 200)
        s = body["settings"]
        self.assertEqual(s["api_key"], "")
        self.assertFalse(s["api_key_set"])
        self.assertIn("ffmpeg", body["tools"])
        if HAVE_FF:
            self.assertTrue(body["tools"]["ffmpeg"])
            self.assertTrue(body["tools"]["ffmpeg_version"])
        self.assertEqual([m["id"] for m in body["models"]][:2], ["opus", "sonnet"])
        self.assertEqual(body["languages"][0]["code"], "ar")
        self.assertGreaterEqual(len(body["languages"]), 18)
        self.assertIn("eng", body["lang_names"])

    def test_support_and_project_links(self):
        # the "Support the developer" heart and the project page: only plain https links reach the page
        with mock.patch.object(server, "SUPPORT_URL", "https://ko-fi.com/example"), \
                mock.patch.object(server, "REPO_URL", "javascript:alert(1)"):
            status, body = get("/api/settings")
        self.assertEqual(status, 200)
        self.assertEqual((body["support_url"], body["repo_url"]), ("https://ko-fi.com/example", ""))
        for bad in ("http://example.com", "https://example.com/a b", "https://x.y/\"><script>", "ftp://x", 42, None):
            self.assertEqual(server.public_link(bad), "", bad)
        self.assertEqual(server.public_link(" https://github.com/sponsors/example "), "https://github.com/sponsors/example")

    def test_api_key_is_stored_but_masked(self):
        key = "sk-ant-api03-TESTKEY-abcdefghijklmnop-WXYZ"
        status, body = post("/api/settings", {"api_key": key})
        self.assertEqual(status, 200, body)
        self.assertEqual(config.load()["api_key"], key)
        text = json.dumps(body, ensure_ascii=False)
        self.assertNotIn(key, text)
        self.assertNotIn("TESTKEY", text)
        self.assertTrue(body["settings"]["api_key_set"])
        masked = body["settings"]["api_key_masked"]
        self.assertTrue(masked.startswith("sk-ant-") and masked.endswith("WXYZ"), masked)
        self.assertNotIn(key, json.dumps(get("/api/settings")[1], ensure_ascii=False))
        # the masked value sent back does not overwrite the key
        status, body = post("/api/settings", {"api_key": masked, "parallel_requests": 4})
        self.assertEqual(status, 200)
        self.assertEqual(config.load()["api_key"], key)
        self.assertEqual(config.load()["parallel_requests"], 4)
        # "" clears it
        status, body = post("/api/settings", {"api_key": ""})
        self.assertEqual(config.load()["api_key"], "")
        self.assertFalse(body["settings"]["api_key_set"])

    def test_validation_errors_are_arabic(self):
        cases = [{"engine": "gpt"}, {"parallel_requests": 0}, {"parallel_requests": 99}, {"parallel_requests": "x"},
                 {"model": "gpt-5"}, {"output_dir": str(_HOME / "does-not-exist")},
                 {"ffmpeg_dir": str(_HOME)}, {"cli_path": str(_HOME / "nope.exe")}, {"api_key": "has space"},
                 {"effort": "extreme"}]
        before = config.load()
        for body in cases:
            status, res = post("/api/settings", body)
            self.assertEqual(status, 400, body)
            self.assertTrue(has_arabic(res["error_ar"]), body)
        after = config.load()
        self.assertEqual({k: before[k] for k in before if k != "api_key"}, {k: after[k] for k in after if k != "api_key"})

    def test_partial_updates(self):
        out = Path(tempfile.mkdtemp(prefix="ffweb_out_", dir=_HOME))
        status, body = post("/api/settings", {"model": "sonnet", "output_dir": f'"{out}"', "review_violence": False,
                                              "engine": "claude_cli", "unknown_key": 1})
        self.assertEqual(status, 200, body)
        cfg = config.load()
        self.assertEqual((cfg["model_api"], cfg["model_cli"]), ("claude-sonnet-5-5", "sonnet"))
        self.assertEqual(Path(cfg["output_dir"]), out)
        self.assertFalse(cfg["review_violence"])
        self.assertEqual(cfg["engine"], "claude_cli")
        self.assertEqual(body["settings"]["model"], "sonnet")
        if HAVE_FF:     # the folder of ffmpeg.exe, or ffmpeg.exe itself
            status, body = post("/api/settings", {"ffmpeg_dir": str(TOOLS["ffmpeg"])})
            self.assertEqual(status, 200)
            self.assertEqual(Path(config.load()["ffmpeg_dir"]), Path(TOOLS["ffmpeg"]).parent)

    def test_engine_check_and_login_console(self):
        status, body = post("/api/engine/check", {"engine": "mock"})
        self.assertEqual(status, 200)
        self.assertTrue(body["status"]["ok"])
        self.assertEqual(body["status"]["message_ar"], engine_mod.AR["mock"])
        # API engine without a key: a clear Arabic answer, no network
        status, body = post("/api/engine/check", {"engine": "anthropic"})
        self.assertEqual(status, 200)
        self.assertFalse(body["status"]["ok"])
        self.assertTrue(has_arabic(body["status"]["message_ar"]))
        # the subscription engine through the fake CLI
        status, _ = post("/api/settings", {"cli_path": str(FAKE_CLI), "engine": "claude_cli"})
        self.assertEqual(status, 200)
        old = os.environ.get("FAKE_CLAUDE_LOGGED_IN")
        try:
            os.environ["FAKE_CLAUDE_LOGGED_IN"] = "0"
            status, body = post("/api/engine/check", {})
            self.assertFalse(body["status"]["ok"])
            self.assertEqual(body["status"]["message_ar"], engine_mod.AR["cli_login"])
            os.environ["FAKE_CLAUDE_LOGGED_IN"] = "1"
            status, body = post("/api/engine/check", {})
            self.assertTrue(body["status"]["ok"], body)
            self.assertEqual(get("/api/settings")[1]["engine_status"]["ok"], True)
        finally:
            if old is None:
                os.environ.pop("FAKE_CLAUDE_LOGGED_IN", None)
            else:
                os.environ["FAKE_CLAUDE_LOGGED_IN"] = old
        launched = []
        with mock.patch.object(server, "_popen_console", lambda cmd: launched.append(cmd)):   # no real console
            status, body = post("/api/engine/login", {})
        self.assertEqual(status, 200, body)
        self.assertTrue(has_arabic(body["message_ar"]))
        self.assertEqual(len(launched), 1)
        cmd = launched[0]
        # the CLI itself is started (in a new console), never through "cmd /c start ..."
        # (this test used to assert cmd[:3] == ["cmd", "/c", "start"], i.e. the defect itself)
        self.assertEqual(cmd, f'"{FAKE_CLI}" auth login' if os.name == "nt" else [str(FAKE_CLI), "auth", "login"])

    def test_login_without_cli_is_an_arabic_error(self):
        cfg = config.load()
        cfg["cli_path"] = ""
        config.save(cfg)
        real = config.find_claude
        config.find_claude = lambda: None
        try:
            config.tools(refresh=True)
            status, body = post("/api/engine/login", {})
        finally:
            config.find_claude = real
            config.tools(refresh=True)
        self.assertEqual(status, 400)
        self.assertEqual(body["error_ar"], engine_mod.AR["cli_missing"])

    def test_browse_rejects_unknown_modes(self):
        status, body = post("/api/browse", {"mode": "anything"})
        self.assertEqual(status, 400)
        self.assertTrue(has_arabic(body["error_ar"]))
        for mode, (title, types) in server._DIALOG_TEXT.items():
            self.assertTrue(has_arabic(tr(title)))
            if mode == "movie":
                exts = " ".join(t[1] for t in types)
                for ext in ("mkv", "mp4", "m2ts", "ts", "avi", "mov"):
                    self.assertIn(f"*.{ext}", exts)
            if mode == "srt":
                self.assertIn("*.srt", types[0][1])

    def test_open_folder_needs_an_existing_path(self):
        status, body = post("/api/open-folder", {"path": str(_HOME / "missing" / "x.mkv")})
        self.assertEqual(status, 404)
        self.assertTrue(has_arabic(body["error_ar"]))
        status, body = post("/api/open-folder", {"path": "relative/x.mkv"})
        self.assertEqual(status, 404)


# ============================================================================ helpers of app.py

class TestAppHelpers(unittest.TestCase):
    def test_clean_path(self):
        self.assertEqual(app.clean_path('  "C:\\Movies\\A b.mkv"  '), "C:\\Movies\\A b.mkv")
        self.assertEqual(app.clean_path("'C:/x/y.mkv'"), "C:/x/y.mkv")
        self.assertEqual(app.clean_path("file:///C:/My%20Movies/a.mkv"), "C:/My Movies/a.mkv")
        self.assertEqual(app.clean_path(None), "")

    def test_movie_path_errors(self):
        with self.assertRaises(app.AppError) as cm:
            app.movie_path("")
        self.assertTrue(has_arabic(cm.exception.message_ar))
        with self.assertRaises(app.AppError) as cm:
            app.movie_path(str(_HOME / "none.mkv"))
        self.assertEqual(cm.exception.status, 404)
        with self.assertRaises(app.AppError):
            app.movie_path(str(_HOME))                      # a folder
        with self.assertRaises(app.AppError):
            app.movie_path("relative.mkv")

    def test_output_names_never_overwrite(self):
        folder = Path(tempfile.mkdtemp(prefix="ffweb_names_", dir=_HOME))
        movie = fake_movie(folder, "Family Trip (2000) [4K].mkv")
        out = app.next_output_path(movie, folder)
        self.assertEqual(out.name, "Family Trip (2000) [4K].Family.mkv")
        out.write_bytes(b"x")
        self.assertEqual(app.next_output_path(movie, folder).name, "Family Trip (2000) [4K].Family.2.mkv")
        r = app.next_output_path(movie, folder, reserve=True)
        self.assertEqual(r.name, "Family Trip (2000) [4K].Family.2.mkv")
        self.assertEqual(app.next_output_path(movie, folder).name, "Family Trip (2000) [4K].Family.3.mkv")
        app._release_output(r)
        self.assertEqual(app.next_output_path(movie, folder).name, "Family Trip (2000) [4K].Family.2.mkv")
        side = app.sidecar_srt_path(out, "ar")
        self.assertEqual(side.name, "Family Trip (2000) [4K].Family.ar.srt")
        side.write_text("x", encoding="utf-8")
        self.assertEqual(app.sidecar_srt_path(out, "ar").name, "Family Trip (2000) [4K].Family.ar.2.srt")

    def test_mask_key(self):
        self.assertEqual(app.mask_key(""), "")
        self.assertEqual(app.mask_key("short"), "••••")
        m = app.mask_key("sk-ant-api03-0123456789abcdefWXYZ")
        self.assertEqual(m, "sk-ant-…WXYZ")

    def test_languages_and_targets(self):
        langs = app.languages()
        self.assertEqual(langs[0]["code"], "ar")
        self.assertTrue(has_arabic(langs[0]["name_ar"]))
        self.assertGreaterEqual(len(langs), 18)
        ar = app.resolve_language("")
        self.assertEqual((ar["code2"], ar["code3"], ar["rtl"]), ("ar", "ara", True))
        fr = app.resolve_language("الفرنسية")
        self.assertEqual((fr["code2"], fr["code3"], fr["rtl"]), ("fr", "fre", False))
        self.assertEqual(app.resolve_language("French")["code2"], "fr")
        ku = app.resolve_language("Kurdish")
        self.assertTrue(ku["rtl"])
        free = app.resolve_language("Klingon")
        self.assertEqual(free["code3"], "und")
        self.assertEqual(free["prompt"], "Klingon")
        with self.assertRaises(app.AppError):
            app.resolve_language("x" * 100)

    def test_job_files_are_confined_to_the_job_folder(self):
        movie = fake_movie(Path(tempfile.mkdtemp(prefix="ffweb_conf_", dir=_HOME)))
        jd = config.job_dir(movie)
        (jd / "kf" / "s0").mkdir(parents=True, exist_ok=True)
        (jd / "kf" / "s0" / "kf_00001.jpg").write_bytes(b"jpg")
        fid = jd.name
        self.assertEqual(app.safe_job_file(fid, "kf/s0/kf_00001.jpg"), (jd / "kf" / "s0" / "kf_00001.jpg").resolve())
        self.assertEqual(app.safe_job_file(fid, "kf\\s0\\kf_00001.jpg").name, "kf_00001.jpg")
        bad = ["../settings.json", "kf/../../x", "..\\..\\x", "/etc/passwd", "C:/Windows/win.ini",
               "kf/s0/kf_00001.jpg:stream", "con", "kf/NUL.jpg", "kf/s0/kf_00001.jpg\x00.png", "", ".", "kf/./..",
               "kf/s0/ ", "~/x", "//server/share/x"]
        for rel in bad:
            with self.assertRaises(app.AppError, msg=rel):
                app.safe_job_file(fid, rel)
        for job in ("../" + fid, fid.upper() + "0", "zzzzzzzzzzzz", "", fid[:-1]):
            with self.assertRaises(app.AppError, msg=job):
                app.safe_job_file(job, "kf/s0/kf_00001.jpg")

    def test_review_state(self):
        jd = Path(tempfile.mkdtemp(prefix="ffweb_state_", dir=_HOME))
        self.assertEqual(app._review_state(jd, False), "new")
        (jd / "subs").mkdir()
        (jd / "subs" / "sidecars.json").write_text("[]", encoding="utf-8")       # written by /api/probe itself
        self.assertEqual(app._review_state(jd, False), "new")
        (jd / "review").mkdir()
        (jd / "review" / "subs.json").write_text("{}", encoding="utf-8")         # a cancelled review
        self.assertEqual(app._review_state(jd, False), "partial")
        self.assertEqual(app._review_state(jd, True), "done")

    def test_span_progress_maps_fraction_stage_and_cancel(self):
        parent = util.Progress("edit", [("prepare", "أ"), ("cut", "ب"), ("patch", "ج"), ("finish", "د")])
        parent.set(stage="cut", fraction=0.0)
        span = app.SpanProgress(parent, 0.5, 0.9, stage_map=app.CUTTER_STAGE_MAP)
        span.set(stage="mux", fraction=0.5, message_ar="رسالة")
        self.assertAlmostEqual(parent.fraction, 0.7)
        self.assertEqual(parent.stage, "cut")
        self.assertEqual(parent.message_ar, "رسالة")
        span.set(stage="patch", fraction=1.0)
        self.assertEqual(parent.stage, "patch")
        self.assertAlmostEqual(parent.fraction, 0.9)
        span.set(stage="plan")                        # maps to "cut": never back
        self.assertEqual(parent.stage, "patch")
        span.set(stage="unknown-stage", fraction=0.0)
        self.assertEqual(parent.stage, "patch")
        span.log("line from the child")
        self.assertTrue(any("line from the child" in x for x in parent.to_dict()["logs"]))
        span.done({"x": 1})
        self.assertEqual(parent.state, "running")
        parent.cancel()
        self.assertTrue(span.cancelled)
        with self.assertRaises(util.Cancelled):
            span.check_cancel()
        self.assertEqual(parent.state, "cancelled")

    def test_error_messages_are_arabic(self):
        for exc in (FileNotFoundError(2, "x", "C:/a.mkv"), PermissionError(13, "denied", "C:/b"),
                    OSError(28, "No space left on device"), util.FFError("boom", "tail"), ValueError("x"),
                    ModuleNotFoundError("No module named 'x'", name="familyfilter.edit.cutter")):
            self.assertTrue(has_arabic(app.error_message_ar(exc)), exc)
        self.assertEqual(app.error_message_ar(app.AppError("رسالة خاصة")), "رسالة خاصة")
        self.assertEqual(app.error_message_ar(engine_mod.EngineError("خطأ المحرك")), "خطأ المحرك")

    def test_json_safe(self):
        data = app.json_safe({"p": Path("C:/x"), "s": {1}, "t": (1, 2), "f": float("nan"), "c": srt.Cue(1.0, 2.0, "a"),
                              "b": b"xyz", 3: "k"})
        json.dumps(data)
        self.assertEqual(data["p"], str(Path("C:/x")))
        self.assertIsNone(data["f"])
        self.assertEqual(data["c"], [1.0, 2.0, "a"])
        self.assertEqual(data["3"], "k")


# ============================================================================ job registry

class TestJobs(unittest.TestCase):
    def test_progress_and_cancel_of_a_dummy_job(self):
        started = threading.Event()

        def slow(progress):
            progress.set(stage="one", fraction=0.25, message_ar="جارٍ العمل…")
            progress.log("working")
            started.set()
            while True:
                progress.check_cancel()
                time.sleep(0.02)

        jid = app.run_job("dummy", slow, stages=[("one", "الأولى"), ("two", "الثانية")])
        self.assertTrue(started.wait(10))
        status, info = get(f"/api/job/{jid}")
        self.assertEqual(status, 200)
        self.assertEqual((info["state"], info["stage"], info["kind"], info["id"]), ("running", "one", "dummy", jid))
        self.assertEqual(info["stages"], [["one", "الأولى"], ["two", "الثانية"]])
        self.assertEqual(info["fraction"], 0.25)
        self.assertIn("working", "\n".join(info["logs"]))
        self.assertIn(jid, [j["id"] for j in get("/api/jobs")[1]["jobs"]])
        status, body = post(f"/api/job/{jid}/cancel")
        self.assertEqual(status, 200)
        info = wait_job(jid, 10)
        self.assertEqual(info["state"], "cancelled")
        self.assertTrue(has_arabic(info["message_ar"]))

    def test_done_and_failed_jobs(self):
        jid = app.run_job("dummy", lambda p: {"path": Path("C:/a/b.mkv"), "n": 3})
        info = wait_job(jid, 10)
        self.assertEqual(info["state"], "done")
        self.assertEqual(info["result"], {"path": str(Path("C:/a/b.mkv")), "n": 3})
        self.assertEqual(info["fraction"], 1.0)

        def boom(progress):
            raise app.AppError("رسالة الخطأ للمستخدم", 500, "technical detail")

        info = wait_job(app.run_job("dummy", boom), 10)
        self.assertEqual(info["state"], "error")
        self.assertEqual(info["error_ar"], "رسالة الخطأ للمستخدم")
        self.assertIn("technical detail", "\n".join(info["logs"]))

        def crash(progress):
            raise ValueError("unexpected")

        info = wait_job(app.run_job("dummy", crash), 10)
        self.assertEqual(info["state"], "error")
        self.assertTrue(has_arabic(info["error_ar"]))
        self.assertIn("ValueError", info["error_detail"])

    def test_unknown_jobs(self):
        self.assertEqual(get("/api/job/review-0123456789")[0], 404)
        self.assertEqual(get("/api/job/not-a-valid-id")[0], 404)
        self.assertEqual(post("/api/job/edit-0123456789/cancel")[0], 404)
        self.assertFalse(app.cancel_job("nope"))

    def test_active_job_lookup(self):
        gate = threading.Event()
        jid = app.run_job("dummy", lambda p: gate.wait(10), folder="0123456789ab")
        try:
            self.assertEqual(app.active_job("dummy", "0123456789ab"), jid)
            self.assertIsNone(app.active_job("dummy", "ba9876543210"))
        finally:
            gate.set()
        wait_job(jid, 10)
        self.assertIsNone(app.active_job("dummy", "0123456789ab"))
        self.assertEqual(app.latest_job("dummy", "0123456789ab"), jid)


# ============================================================================ report endpoints

class TestReportEndpoints(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = Path(tempfile.mkdtemp(prefix="ffweb_report_", dir=_HOME))
        cls.movie = fake_movie(cls.folder)
        cls.jd = config.job_dir(cls.movie)
        cls.thumb_rel = "kf/s0/kf_00001.jpg"
        (cls.jd / "kf" / "s0").mkdir(parents=True, exist_ok=True)
        cls.jpeg = tiny_jpeg()
        (cls.jd / cls.thumb_rel).write_bytes(cls.jpeg)
        (cls.jd / "secret.exe").write_bytes(b"MZ")
        cls.items = sample_items(cls.thumb_rel)
        write_report(cls.movie, cls.items)

    def test_report_by_path_and_job(self):
        status, body = get(f"/api/report?path={q(self.movie)}")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["job"], self.jd.name)
        rep = body["report"]
        self.assertEqual([i["id"] for i in rep["items"]], ["I01", "I02", "I03", "I04"])
        self.assertEqual(rep["items"][0]["thumbs"], [self.thumb_rel])
        self.assertEqual(body["groups"], rpt.GROUPS)
        self.assertEqual(body["categories"]["kissing"], {"group": "inappropriate", "label": "قبلة"})
        self.assertEqual(body["severities"]["severe"], "شديد")
        self.assertEqual(set(body["options"]["inappropriate"]), {"inappropriate", "language"})
        self.assertEqual(body["options"]["violence"], ["violence"])
        self.assertEqual(body["stats"]["violence"]["count"], 1)
        status, body2 = get(f"/api/report?job={self.jd.name}")
        self.assertEqual(status, 200)
        self.assertEqual(body2["report"]["items"], rep["items"])

    def test_missing_report(self):
        other = fake_movie(self.folder, "other.mkv")
        status, body = get(f"/api/report?path={q(other)}")
        self.assertEqual(status, 404)
        self.assertTrue(has_arabic(body["error_ar"]))
        self.assertEqual(get("/api/report")[0], 400)
        self.assertEqual(get("/api/report?job=..%2F..%2Fx")[0], 400)

    def test_printable_report_uses_the_file_api(self):
        status, body, hdrs = get(f"/api/report/html?job={self.jd.name}", raw=True)
        self.assertEqual(status, 200)
        self.assertTrue(hdrs["Content-Type"].startswith("text/html"))
        html = body.decode("utf-8")
        self.assertIn('dir="rtl"', html)
        # the thumbnails carry the run's token; the address used to have none
        src = f"/api/file?job={self.jd.name}&amp;t={SRV.token}&amp;rel={self.thumb_rel}"
        self.assertIn(src, html)
        status, img, _h = get(html_unescape(src), raw=True, token=False)     # exactly as the browser loads it
        self.assertEqual((status, img), (200, self.jpeg))
        self.assertIn("تقرير مراجعة الفلم", html)
        status, _b, _h = get(f"/api/report/html?path={q(self.movie)}", raw=True)
        self.assertEqual(status, 200)

    def test_file_api_serves_thumbnails(self):
        status, body, hdrs = get(f"/api/file?job={self.jd.name}&rel={q(self.thumb_rel)}", raw=True)
        self.assertEqual(status, 200)
        self.assertEqual(hdrs["Content-Type"], "image/jpeg")
        self.assertEqual(body, self.jpeg)
        status, body, hdrs = get(f"/api/file?job={self.jd.name}&rel=report.json", raw=True)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["items"][0]["id"], "I01")

    def test_file_api_path_traversal(self):
        settings = config.config_path()
        self.assertTrue(settings.is_file())
        job = self.jd.name
        attempts = ["../../../AppData/FamilyFilter/settings.json", "..%2F..%2Fsettings.json", "kf/../../" + job,
                    "..\\..\\settings.json", "%2e%2e/%2e%2e/x", "/etc/passwd", "C:/Windows/win.ini",
                    q(str(settings)), "kf/s0/kf_00001.jpg%3A%24DATA", "con", "kf/s0/..%5C..%5C..%5Cx",
                    "%00", "kf/s0/kf_00001.jpg%00.png", q("\\\\127.0.0.1\\c$\\Windows\\win.ini")]
        for rel in attempts:
            status, body = get(f"/api/file?job={job}&rel={rel}")
            self.assertIn(status, (400, 403, 404), rel)
            self.assertIsInstance(body, dict, rel)
        for bad_job in ("..", "..%2F..", "0", "ZZZZZZZZZZZZ", q("../" + job), ""):
            status, _ = get(f"/api/file?job={bad_job}&rel={q(self.thumb_rel)}")
            self.assertIn(status, (400, 404), bad_job)
        status, body = get(f"/api/file?job={job}&rel=secret.exe")
        self.assertEqual(status, 403)

    def test_edit_options_from_the_report(self):
        out = Path(tempfile.mkdtemp(prefix="ffweb_opts_", dir=_HOME))
        opts = app.normalize_edit_options({"path": str(self.movie), "item_ids": ["I03", "I01", "I99"],
                                           "output_dir": str(out)})
        self.assertEqual(opts["item_ids"], ["I01", "I03"])
        self.assertEqual(opts["missing_ids"], ["I99"])
        self.assertFalse(opts["translate"])
        self.assertEqual(opts["output_dir"], out)
        opts = app.normalize_edit_options({"path": str(self.movie), "groups": ["inappropriate", "language"],
                                           "output_dir": str(out)})
        self.assertEqual(opts["item_ids"], ["I01", "I02"])         # the false positive is not taken
        opts = app.normalize_edit_options({"path": str(self.movie), "item_ids": ["I04"], "output_dir": str(out)})
        self.assertEqual(opts["item_ids"], ["I04"])                 # ... unless ticked by hand
        opts = app.normalize_edit_options({"path": str(self.movie), "translate": {
            "enabled": True, "target_lang": "الفرنسية", "family_safe": False}, "output_dir": str(out)})
        self.assertTrue(opts["translate"])
        self.assertEqual(opts["target"]["code2"], "fr")
        self.assertFalse(opts["family_safe"])
        stages = [k for k, _l in app._edit_stages(opts)]
        self.assertEqual(stages, ["prepare", "subs", "translate", "cut", "finish"])

    def test_edit_option_errors(self):
        out = Path(tempfile.mkdtemp(prefix="ffweb_opts_", dir=_HOME))
        bad = [({"path": str(self.movie), "output_dir": str(out)}, 400),                       # nothing to do
               ({"path": str(self.movie), "item_ids": ["I77"], "output_dir": str(out)}, 409),  # unknown ids
               ({"path": str(self.movie), "item_ids": ["I01"], "output_dir": str(out / "nope")}, 400),
               ({"path": str(self.folder / "none.mkv"), "item_ids": ["I01"]}, 404),
               ({"path": str(self.movie), "family_subs": True, "translate": {"source_path": str(out / "x.srt")},
                 "output_dir": str(out)}, 404)]
        for body, code in bad:
            status, res = post("/api/edit/start", body)
            self.assertEqual(status, code, (body, res))
            self.assertTrue(has_arabic(res["error_ar"]), body)
        no_report = fake_movie(self.folder, "no report.mkv")
        status, res = post("/api/edit/start", {"path": str(no_report), "item_ids": ["I01"], "output_dir": str(out)})
        self.assertEqual(status, 400)
        self.assertTrue(has_arabic(res["error_ar"]))

    def test_one_edit_and_one_review_per_movie(self):
        out = Path(tempfile.mkdtemp(prefix="ffweb_busy_", dir=_HOME))
        gate = threading.Event()
        fid = self.jd.name
        edit_id = app.run_job("edit", lambda p: gate.wait(20), folder=fid)
        review_id = app.run_job("review", lambda p: gate.wait(20), folder=fid, movie=self.movie)
        try:
            status, body = post("/api/edit/start", {"path": str(self.movie), "item_ids": ["I01"],
                                                    "output_dir": str(out)})
            self.assertEqual(status, 409)
            self.assertTrue(has_arabic(body["error_ar"]))
            status, body = post("/api/review/start", {"path": str(self.movie)})
            self.assertEqual((status, body["job_id"]), (200, review_id))     # the running review
        finally:
            gate.set()
        wait_job(edit_id, 10)
        wait_job(review_id, 10)

    def test_output_name_endpoint(self):
        out = Path(tempfile.mkdtemp(prefix="ffweb_name_", dir=_HOME))
        status, body = post("/api/output-name", {"path": str(self.movie), "output_dir": str(out)})
        self.assertEqual(status, 200)
        self.assertEqual(Path(body["output"]), out / (self.movie.stem + ".Family.mkv"))
        self.assertTrue(body["folder_exists"])

    def test_probe_of_a_file_that_is_not_media(self):
        if not HAVE_FF:
            self.skipTest("ffmpeg/ffprobe not found")
        status, body = post("/api/probe", {"path": str(self.movie)})
        self.assertEqual(status, 400)
        self.assertTrue(has_arabic(body["error_ar"]))
        status, body = post("/api/probe", {"path": str(self.folder / "missing.mkv")})
        self.assertEqual(status, 404)
        status, body = post("/api/probe", {"path": ""})
        self.assertEqual(status, 400)

    def test_user_picked_subtitle_file(self):
        sub = self.folder / "subs from elsewhere" / "ترجمة عربية.srt"
        sub.parent.mkdir(parents=True, exist_ok=True)
        text = "1\r\n00:00:01,000 --> 00:00:03,000\r\nمرحبا بكم في الفلم\r\n\r\n" \
               "2\r\n00:00:04,000 --> 00:00:06,000\r\nهذه ترجمة عربية للاختبار فقط\r\n\r\n" * 3
        sub.write_bytes(text.encode("cp1256"))
        status, body = post("/api/subs/external", {"movie": str(self.movie), "path": str(sub)})
        self.assertEqual(status, 200, body)
        src = body["source"]
        self.assertEqual(src["id"], "x50")
        self.assertEqual(src["language"], "ara")
        self.assertTrue(src["user_picked"])
        self.assertIn("العربية", src["label_ar"])
        self.assertIn("مرحبا بكم", Path(src["path"]).read_text(encoding="utf-8"))     # now UTF-8
        status, body2 = post("/api/subs/external", {"movie": str(self.movie), "path": str(sub)})
        self.assertEqual(body2["source"]["id"], "x50")                                   # same file -> same id
        status, body = post("/api/subs/external", {"movie": str(self.movie), "path": str(self.movie)})
        self.assertEqual(status, 400)
        self.assertTrue(has_arabic(body["error_ar"]))


# ============================================================================ review / edit start checks

class TestStartChecks(unittest.TestCase):
    def test_review_needs_a_configured_engine(self):
        movie = fake_movie(Path(tempfile.mkdtemp(prefix="ffweb_rv_", dir=_HOME)))
        cfg = config.load()
        cfg["engine"] = "anthropic"
        cfg["api_key"] = ""
        config.save(cfg)
        try:
            status, body = post("/api/review/start", {"path": str(movie)})
        finally:
            cfg["engine"] = "mock"
            config.save(cfg)
        self.assertEqual(status, 400)
        self.assertEqual(body["error_ar"], engine_mod.AR["no_key"])
        self.assertEqual(app.engine_preflight({"engine": "anthropic", "api_key": ""}), engine_mod.AR["no_key"])
        self.assertIsNone(app.engine_preflight({"engine": "mock"}))
        self.assertIsNone(app.engine_preflight({"engine": "claude_cli", "cli_path": str(FAKE_CLI)}))


# ============================================================================ real 4K Dolby Vision excerpt

class TestRealMovie(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not HAVE_FF:
            raise unittest.SkipTest("ffmpeg/ffprobe not found")
        if not REAL_MP4.is_file():
            raise unittest.SkipTest(f"test file not available: {REAL_MP4}")
        cls.listing = sorted(p.name for p in REAL_MP4.parent.iterdir())

    def tearDown(self):
        self.assertEqual(sorted(p.name for p in REAL_MP4.parent.iterdir()), self.listing,
                         "nothing may be written next to the real test movie")

    def test_probe_endpoint(self):
        t0 = time.time()
        status, d = post("/api/probe", {"path": f'"{REAL_MP4}"'})
        self.assertEqual(status, 200, d)
        self.assertLess(time.time() - t0, 60)
        self.assertRegex(d["job"], r"^[0-9a-f]{12}$")
        v = d["probe"]["video"]
        self.assertEqual((v["codec"], v["width"], v["height"], v["hdr"]), ("hevc", 3832, 1600, "pq"))
        self.assertEqual(v["dv"]["profile"], 8)
        self.assertEqual(len(d["probe"]["audio"]), 11)
        self.assertEqual(len(d["probe"]["subtitles"]), 42)
        m = d["movie"]
        self.assertEqual((m["hdr"], m["dv"], m["resolution"]), ("HDR10", "Dolby Vision P8", "3832×1600"))
        self.assertEqual(len(m["audio"]), 11)
        srcs = d["subtitle_sources"]
        self.assertGreaterEqual(len(srcs), 40)
        self.assertEqual(srcs[0]["language"], "eng")
        self.assertFalse(srcs[0]["hearing_impaired"])
        self.assertTrue(all(s["label_ar"] and s["id"].startswith(("s", "x")) for s in srcs))
        self.assertFalse(any(s["label_ar"].startswith("غير معروفة") for s in srcs if s["kind"] == "embedded"))
        self.assertFalse(d["image_only_subs"])
        self.assertTrue(d["default_output"].endswith(f"{REAL_MP4.stem}.Family.mkv"))
        self.assertEqual(Path(d["default_output"]).parent, REAL_MP4.parent)
        self.assertIsNone(d["jobs"]["review"])
        if d.get("estimate") is not None:
            self.assertIn("usd_value", d["estimate"])
        # probe cache: a second call is answered from probe.json / memory
        t0 = time.time()
        status, d2 = post("/api/probe", {"path": str(REAL_MP4)})
        self.assertEqual(d2["probe"], d["probe"])
        self.assertTrue((config.job_dir(REAL_MP4) / "probe.json").is_file())

    def test_subtitles_only_job_keeps_hdr_dv_and_all_tracks(self):
        out = Path(tempfile.mkdtemp(prefix="ffweb_real_", dir=_HOME))
        status, body = post("/api/edit/start", {"path": str(REAL_MP4), "item_ids": [], "family_subs": True,
                                                "translate": {"enabled": False, "source_track": "s12"},
                                                "output_dir": str(out)})
        self.assertEqual(status, 200, body)
        info = wait_job(body["job_id"], 600)
        self.assertEqual(info["state"], "done", (info["error_ar"], info["error_detail"][-2000:]))
        res = info["result"]
        self.assertIn(res["mode"], ("copy", "remux"))
        outp = Path(res["output"])
        self.assertEqual(outp, out / f"{REAL_MP4.stem}.Family.mkv")
        self.assertTrue(outp.is_file())
        from familyfilter.media import probe as mprobe
        p = mprobe.probe(outp)
        self.assertEqual((p["video"]["codec"], p["video"]["hdr"], p["video"]["width"]), ("hevc", "pq", 3832))
        self.assertIsNotNone(p["video"]["dv"])
        self.assertEqual(len(p["audio"]), 11)
        self.assertEqual(len(p["subtitles"]), 43)
        first = p["subtitles"][0]
        self.assertTrue(first["default"])
        self.assertEqual(first["language"], "eng")
        self.assertEqual(sum(1 for s in p["subtitles"] if s["default"]), 1)
        self.assertTrue(res["sidecar_files"])
        side = Path(res["sidecar_files"][0])
        self.assertEqual(side.parent, out)
        self.assertTrue(side.name.startswith(f"{REAL_MP4.stem}.Family.") and side.name.endswith(".srt"))
        self.assertGreater(res["changes_total"], 0)
        self.assertTrue(all(c["ok"] for c in res["checks"]), res["checks"])


# ============================================================================ synthetic media: full flows

class TestSyntheticFlows(unittest.TestCase):
    """MockEngine review over HTTP, then a cut + family-clean edit, a translation-only copy and the
    plain remux fallback on the synthetic H.264 MKV (SRT + ASS + font + chapters)."""

    @classmethod
    def setUpClass(cls):
        cls.movie = synthetic("h264_srt_ass")
        cls.spec = json.loads((cls.movie.with_suffix(".json")).read_text(encoding="utf-8"))

    def test_1_review_then_cut_with_family_subtitles(self):
        status, d = post("/api/probe", {"path": str(self.movie)})
        self.assertEqual(status, 200, d)
        ids = [s["id"] for s in d["subtitle_sources"]]
        self.assertEqual(ids[0], "s2")                        # English, not SDH
        self.assertIn("s3", ids)
        status, body = post("/api/review/start", {"path": str(self.movie)})
        self.assertEqual(status, 200, body)
        jid = body["job_id"]
        info = wait_job(jid, 300)
        self.assertEqual(info["state"], "done", (info["error_ar"], info["error_detail"][-2000:]))
        self.assertTrue(info["stages"])
        status, rep = get(f"/api/report?path={q(self.movie)}")
        self.assertEqual(status, 200)
        status, d = post("/api/probe", {"path": str(self.movie)})
        self.assertEqual(d["review_state"], "done")
        self.assertTrue(d["sources_extracted"])
        self.assertEqual(d["jobs"]["last_review"], jid)

        # a report with one scene to remove: scene 3 (9.75 s - 16.5 s)
        probe = app.probe_movie(self.movie)
        write_report(self.movie, sample_items(), probe)
        out = Path(tempfile.mkdtemp(prefix="ffweb_cut_", dir=_HOME))
        status, body = post("/api/edit/start", {"path": str(self.movie), "item_ids": ["I01"], "family_subs": True,
                                                "translate": {"enabled": False, "source_track": "s2"},
                                                "keep_original_subs": True, "output_dir": str(out)})
        self.assertEqual(status, 200, body)
        info = wait_job(body["job_id"], 600)
        self.assertEqual(info["state"], "done", (info["error_ar"], info["error_detail"][-2000:]))
        self.assertEqual([k for k, _l in info["stages"]], ["prepare", "plan", "subs", "family", "cut", "patch",
                                                           "finish"])
        res = info["result"]
        self.assertEqual(res["mode"], "cut")
        outp = Path(res["output"])
        self.assertEqual(outp.parent, out)
        self.assertTrue(outp.is_file())
        self.assertTrue(5.0 <= res["removed_s"] <= 8.5, res["removed_s"])
        self.assertTrue(res["splices"])
        self.assertEqual(res["items"][0]["id"], "I01")
        self.assertTrue(res["removals"])
        self.assertGreater(res["changes_total"], 0)               # "Damn" / "Hell" were cleaned
        p = ffprobe_json(outp, "-show_entries", "stream=index,codec_type:stream_disposition=default:stream_tags=title")
        subs = [s for s in p["streams"] if s["codec_type"] == "subtitle"]
        self.assertEqual(subs[0]["disposition"]["default"], 1)
        self.assertIn("Family", subs[0]["tags"]["title"])
        self.assertEqual(sum(s["disposition"]["default"] for s in subs), 1)
        n_side = sum(1 for sc in d["sidecars"] if sc.get("srt"))
        self.assertEqual(len(subs), 3 + n_side)                   # new + SRT + ASS (+ files next to the movie)
        self.assertTrue(all(c["ok"] for c in res["checks"]), res["checks"])
        side = [Path(f) for f in res["sidecar_files"]]
        self.assertEqual(len(side), 1)
        self.assertEqual(side[0].parent, out)
        cues = srt.read_srt(side[0])
        self.assertTrue(cues)
        joined = " ".join(c.text for c in cues).lower()
        self.assertNotIn("damn", joined)
        # the lines spoken inside the removed scene are gone from the retimed copy, and the copy is
        # on the new (shorter) timeline
        inside = [c for c in self.spec["cues"] if 9.75 <= c[0] and c[1] <= 16.5]
        self.assertTrue(inside)
        self.assertLessEqual(len(cues), len(self.spec["cues"]) - len(inside))
        self.assertLess(cues[-1].end, self.spec["duration"] - 5.0)
        status, d = post("/api/probe", {"path": str(self.movie)})
        self.assertEqual(d["jobs"]["last_edit"], body["job_id"])

    def test_2_translation_only_copy(self):
        out = Path(tempfile.mkdtemp(prefix="ffweb_tr_", dir=_HOME))
        jid = app.start_edit({"path": str(self.movie), "item_ids": [], "output_dir": str(out),
                              "translate": {"enabled": True, "source_track": "s2", "target_lang": "ar",
                                            "family_safe": True}}, engine=EchoEngine())
        info = wait_local_job(jid, 300)
        self.assertEqual(info["state"], "done", (info["error_ar"], info["error_detail"][-2000:]))
        res = info["result"]
        self.assertIn(res["mode"], ("copy", "remux"))
        self.assertEqual(res["new_subs"][0]["language"], "ara")
        self.assertTrue(res["new_subs"][0]["default"])
        self.assertEqual(res["new_subs"][0]["title"], "العربية الفصحى")
        outp = Path(res["output"])
        self.assertTrue(outp.is_file())
        p = ffprobe_json(outp, "-show_entries", "stream=codec_type:stream_disposition=default:stream_tags=language")
        subs = [s for s in p["streams"] if s["codec_type"] == "subtitle"]
        self.assertEqual(subs[0]["tags"]["language"], "ara")
        self.assertEqual(subs[0]["disposition"]["default"], 1)
        self.assertEqual(sum(s["disposition"]["default"] for s in subs), 1)
        side = Path(res["sidecar_files"][0])
        self.assertTrue(side.name.endswith(".ar.srt"), side.name)
        text = side.read_text(encoding="utf-8")
        self.assertIn("سطر مترجم", text)
        self.assertIn(util.RLE, text)
        self.assertEqual(len(srt.read_srt(side)), len(self.spec["cues"]))
        self.assertTrue(all(c["ok"] for c in res["checks"]), res["checks"])

    def test_3_remux_fallback_keeps_everything(self):
        out = Path(tempfile.mkdtemp(prefix="ffweb_remux_", dir=_HOME))
        new = out / "new.srt"
        srt.write_srt(new, [(1.0, 2.5, "سطر أول"), (3.0, 4.0, "سطر ثانٍ")], rtl=True)
        probe = app.probe_movie(self.movie)
        target = app.next_output_path(self.movie, out)
        res = app.remux_copy(self.movie, probe, target, util.NullProgress(),
                             new_subs=[{"path": str(new), "language": "ara", "title": "العربية الفصحى",
                                        "default": True}], title="اختبار")
        self.assertEqual(res["mode"], "remux")
        self.assertTrue(target.is_file())
        self.assertFalse(target.with_name(target.stem + ".partial.mkv").exists())
        p = ffprobe_json(target, "-show_entries", "stream=codec_type,codec_name:stream_disposition=default"
                         ":stream_tags=language,title,filename:format_tags=title:chapter=start_time")
        kinds = [s["codec_type"] for s in p["streams"]]
        self.assertEqual(kinds[:2], ["video", "audio"])
        subs = [s for s in p["streams"] if s["codec_type"] == "subtitle"]
        self.assertEqual([s["tags"].get("language") for s in subs], ["ara", "eng", "eng"])
        self.assertEqual([s["disposition"]["default"] for s in subs], [1, 0, 0])
        self.assertEqual(subs[2]["codec_name"], "ass")
        atts = [s for s in p["streams"] if s["codec_type"] == "attachment"]
        self.assertEqual([a["tags"]["filename"] for a in atts], ["arial.ttf"])
        self.assertEqual(len(p["chapters"]), 3)
        self.assertEqual(p["format"]["tags"]["title"], "اختبار")
        files = app._write_sidecar_copies(target, [{"path": str(new), "lang2": "ar"}], res["shift"])
        cues = srt.read_srt(files[0])
        self.assertAlmostEqual(cues[0].start, 1.0 + res["shift"], places=3)
        with self.assertRaises(app.AppError):              # never overwrite
            app.remux_copy(self.movie, probe, target, util.NullProgress())

    def test_4_cancel_a_running_copy(self):
        out = Path(tempfile.mkdtemp(prefix="ffweb_cancel_", dir=_HOME))
        probe = app.probe_movie(self.movie)
        target = app.next_output_path(self.movie, out)
        jid = app.run_job("dummy", lambda p: (p.cancel(), app.remux_copy(self.movie, probe, target, p)))
        info = wait_local_job(jid, 120)
        self.assertEqual(info["state"], "cancelled")
        self.assertFalse(target.exists())
        self.assertFalse(target.with_name(target.stem + ".partial.mkv").exists())


# ============================================================================ regression tests of the review fixes

def _tmp(prefix: str) -> Path:
    return Path(tempfile.mkdtemp(prefix=prefix, dir=_HOME))


class TestApiToken(unittest.TestCase):
    """The per-run API token: other local users and programs, and other web sites, cannot use the API."""

    def test_every_api_call_needs_the_token(self):
        cases = [("GET", "/api/settings", None), ("GET", "/api/jobs", None), ("GET", "/api/languages", None),
                 ("GET", "/api/job/review-0123456789", None), ("GET", "/api/report?job=0123456789ab", None),
                 ("GET", "/api/report/html?job=0123456789ab", None),
                 ("GET", "/api/file?job=0123456789ab&rel=kf/x.jpg", None), ("HEAD", "/api/settings", None),
                 ("POST", "/api/settings", {"parallel_requests": 2}), ("POST", "/api/engine/check", {}),
                 ("POST", "/api/engine/login", {}), ("POST", "/api/browse", {"mode": "movie"}),
                 ("POST", "/api/probe", {"path": str(_HOME)}), ("POST", "/api/review/start", {"path": str(_HOME)}),
                 ("POST", "/api/edit/start", {"path": str(_HOME)}), ("POST", "/api/open-folder", {"path": str(_HOME)})]
        for method, path, body in cases:
            for headers in ({}, {server.TOKEN_HEADER: "x" + SRV.token}, {server.TOKEN_HEADER: ""}):
                answer = request(method, path, body, headers=headers, token=False, raw=method == "HEAD")
                status, res = answer[0], answer[1]
                self.assertEqual(status, 403, (method, path, headers))
                if method != "HEAD":
                    self.assertEqual(res.get("code"), "token", path)
                    self.assertTrue(has_arabic(res["error_ar"]), path)
        self.assertEqual(get("/api/settings")[0], 200)
        self.assertTrue(SRV.token and SRV.token == server.TOKEN and len(SRV.token) >= 32)

    def test_ping_is_public_and_says_whether_the_token_is_right(self):
        status, body = get("/api/ping", token=False)
        self.assertEqual((status, body["app"], body["auth"]), (200, APP_NAME, False))
        self.assertNotIn("pid", body)
        status, body = get("/api/ping")
        self.assertEqual((status, body["auth"], body["pid"]), (200, True, os.getpid()))

    def test_query_token_is_for_images_and_pages_only(self):
        self.assertEqual(get(f"/api/settings?t={q(SRV.token)}", token=False)[0], 200)
        status, body = request("POST", f"/api/settings?t={q(SRV.token)}", {"parallel_requests": 2}, token=False)
        self.assertEqual((status, body.get("code")), (403, "token"))

    def test_the_page_itself_needs_no_token(self):
        for path in ("/", "/index.html", "/app.js", "/style.css", "/report_print.js"):
            self.assertEqual(get(path, raw=True, token=False)[0], 200, path)

    def test_another_local_program_cannot_run_a_program_through_the_api(self):
        """A local client sending the two CSRF headers used to set cli_path to a planted
        program and then run it through «فحص الاتصال»."""
        folder = _tmp("ffweb_planted_")
        marker = folder / "ran.txt"
        planted = folder / "planted.py"
        planted.write_text(f"open({str(marker)!r}, 'w').write('ran')\n", encoding="utf-8")
        before = config.load()
        for path, body in (("/api/settings", {"cli_path": str(planted), "engine": "claude_cli"}),
                           ("/api/engine/check", {"engine": "claude_cli"}), ("/api/engine/login", {})):
            self.assertEqual(post(path, body, token=False)[0], 403, path)
        after = config.load()
        self.assertEqual((after["cli_path"], after["engine"]), (before["cli_path"], before["engine"]))
        self.assertFalse(marker.exists())

    def test_another_users_instance_refuses_our_token(self):
        other, _t, _b = server.start_in_thread(0, token="another-users-token")
        try:
            port = other.server_address[1]
            self.assertEqual(request("GET", "/api/settings", port=port)[0], 403)            # our token
            self.assertEqual(request("GET", "/api/settings", port=port,
                                     headers={server.TOKEN_HEADER: "another-users-token"}, token=False)[0], 200)
            status, body = request("GET", "/api/ping", port=port)
            self.assertEqual((status, body["auth"]), (200, False))
            self.assertNotIn("another-users-token", json.dumps(body))
        finally:
            other.shutdown()
            other.server_close()

    def test_instance_file_is_removed_only_by_its_own_run(self):
        path = server._instance_path()
        try:
            server._write_instance()
            data = server._read_instance()
            self.assertEqual(data, {"app": APP_NAME, "pid": os.getpid(), "version": server.__version__})
            self.assertNotIn(SRV.token, path.read_text(encoding="utf-8"))     # the run's secret is not on disk
            util.write_json(path, dict(data, pid=os.getpid() + 1))
            server._clear_instance()                                        # another run's file: kept
            self.assertTrue(path.exists())
            server._write_instance()
            server._clear_instance()
            self.assertFalse(path.exists())
            self.assertIsNone(server._read_instance())
        finally:
            path.unlink(missing_ok=True)

    def test_start_url_carries_the_token(self):
        url = server.page_url("http://127.0.0.1:8765/", "tok-1", r"\\nas\Movies\A b&c.mkv")
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        self.assertEqual((qs["t"], qs["movie"]), (["tok-1"], [r"\\nas\Movies\A b&c.mkv"]))
        self.assertEqual(server.page_url("http://127.0.0.1:8765/", "tok-1"), "http://127.0.0.1:8765/?t=tok-1")

    def test_page_script_sends_the_token_and_acts_on_a_movie_only_with_it(self):
        js = (STATIC / "app.js").read_text(encoding="utf-8")
        self.assertIn('"X-FF-Token": TOKEN', js)
        self.assertIn("sessionStorage", js)
        self.assertNotIn("localStorage.setItem(TOKEN_KEY", js)          # never kept beyond this tab
        self.assertIn("if (urlMovie && urlToken)", js)                    # ?movie= only with the start URL
        self.assertIn("network_ok", js)
        self.assertIn("thumbUrl = (rel) => withToken(", js)
        self.assertIn("withToken(`/api/report/html", js)
        self.assertIn('id="tokenBanner"', (STATIC / "index.html").read_text(encoding="utf-8"))


class TestNetworkPaths(unittest.TestCase):
    """The program never opens a path on another computer by itself."""

    def test_is_network_path(self):
        for p in (r"\\server\share\m.mkv", "//server/share/m.mkv", r"\\?\UNC\server\share\m.mkv", r"\\.\pipe\x",
                  r'"\\nas\Movies\a.mkv"', r"\/server\share"):
            self.assertTrue(app.is_network_path(p), p)
        for p in (r"C:\Movies\a.mkv", r"\\?\C:\Movies\a.mkv", "D:/x.mkv", "", "relative.mkv", None):
            self.assertFalse(app.is_network_path(p), p)

    def test_probe_opens_a_network_path_only_after_the_users_click(self):
        unc = r"\\ff-test-host.invalid\share\movie.mkv"
        calls = []

        def fake_movie_path(text):
            calls.append(text)
            raise app.AppError("الملف غير موجود.", 404)

        with mock.patch.object(app, "movie_path", fake_movie_path):
            status, body = post("/api/probe", {"path": unc})
            self.assertEqual(status, 409)
            self.assertTrue(has_arabic(body["error_ar"]))
            self.assertEqual(calls, [])                         # Windows was never asked to open it
            status, _body = post("/api/probe", {"path": unc, "network_ok": True})
        self.assertEqual(status, 404)
        self.assertEqual(calls, [unc])


class TestSidecarsAreCurrent(unittest.TestCase):
    """Subtitle files next to the movie: a replaced file is read again, and the copies get the movie's
    start time."""

    def test_a_replaced_sidecar_is_normalised_again(self):
        folder = _tmp("ffweb_side_")
        movie = fake_movie(folder, "My Movie (2001).mp4")
        side = folder / "My Movie (2001).srt"
        srt.write_srt(side, [srt.Cue(1.0 + 3 * i, 2.5 + 3 * i, f"OLD line {i}") for i in range(8)])
        jd = config.job_dir(movie)
        first = app.prepared_sidecars(movie, jd, offset=0.0)
        self.assertEqual(srt.read_srt(first[0]["srt"])[0].text, "OLD line 0")
        # a corrected (time-shifted) file saved over it: often exactly the same size
        old_size, old_mtime = side.stat().st_size, side.stat().st_mtime_ns
        srt.write_srt(side, [srt.Cue(2.0 + 3 * i, 3.5 + 3 * i, f"NEW line {i}") for i in range(8)])
        os.utime(side, ns=(old_mtime + 5_000_000_000, old_mtime + 5_000_000_000))
        self.assertEqual(side.stat().st_size, old_size)
        second = app.prepared_sidecars(movie, jd, offset=0.0)
        cues = srt.read_srt(second[0]["srt"])
        self.assertEqual((cues[0].start, cues[0].text), (2.0, "NEW line 0"))
        # every user of the list sees the new file: the translation sources too
        srcs, _done = app.subtitle_sources(movie, {"subtitles": [], "start_time": 0.0}, jd)
        ext = [s for s in srcs if s["kind"] == "external"]
        self.assertEqual(srt.read_srt(ext[0]["path"])[0].text, "NEW line 0")
        # a file that disappeared is dropped
        side.unlink()
        self.assertEqual([s for s in app.prepared_sidecars(movie, jd, offset=0.0) if s.get("srt")], [])

    def test_the_movies_start_time_goes_to_the_sidecar_module(self):
        movie = fake_movie(_tmp("ffweb_offset_"), "m.mkv")
        jd = config.job_dir(movie)
        calls = []

        def prepare_sidecars(movie_path, out_dir, offset=0.0):         # the real function's signature
            calls.append(offset)
            return []

        with mock.patch("familyfilter.subs.sidecar.prepare_sidecars", prepare_sidecars), \
                mock.patch.object(app, "probe_movie", return_value={"start_time": 1.4}):
            app.prepared_sidecars(movie, jd)                            # from the (cached) probe
            app.prepared_sidecars(movie, jd, offset=600.0)
            app.subtitle_sources(movie, {"subtitles": [], "start_time": 10.5}, jd)
        self.assertEqual(calls, [1.4, 600.0, 10.5])

    def test_a_user_picked_subtitle_is_shifted_like_the_sidecars(self):
        folder = _tmp("ffweb_pick_")
        movie = fake_movie(folder, "m.mkv")
        sub = folder / "elsewhere" / "picked.srt"
        sub.parent.mkdir()
        srt.write_srt(sub, [srt.Cue(1.0, 2.0, "Hello there."), srt.Cue(3.0, 4.0, "How are you?")])
        seen = []

        def normalize(info, out_dir, n, offset=0.0):                    # the real function's signature
            seen.append(offset)
            dst = Path(out_dir) / f"ext_{n:02d}.srt"
            dst.write_text(Path(info["path"]).read_text(encoding="utf-8"), encoding="utf-8")
            return {**info, "srt": str(dst), "ass": None, "title": "English", "kind": "external",
                    "id": f"x{n:02d}", "index": None, "offset": offset}

        with mock.patch("familyfilter.subs.sidecar.normalize", normalize), \
                mock.patch.object(app, "probe_movie", return_value={"start_time": 1.4}):
            src = app.add_external_subtitle(movie, sub)
        self.assertEqual((seen, src["offset"], src["id"]), ([1.4], 1.4, "x50"))
        self.assertEqual(src["src_size"], sub.stat().st_size)


class TestReportVersion(unittest.TestCase):
    """Ticks made in one version of the report never cut scenes of another one."""

    def test_a_selection_of_an_older_report_is_refused(self):
        folder = _tmp("ffweb_ids_")
        movie = fake_movie(folder, "Ids.mkv")
        out = _tmp("ffweb_ids_out_")

        def items(spans):
            return rpt.assign_ids([{"category": c, "severity": "moderate", "start": s, "end": e, "title_ar": c}
                                   for s, e, c in spans])

        write_report(movie, items([(10.0, 12.0, "violence"), (40.0, 44.0, "kissing"), (50.0, 52.0, "violence")]))
        status, body = get(f"/api/report?path={q(movie)}")
        key1 = body["report_key"]
        self.assertEqual(body["report"]["items"][1]["category"], "kissing")         # the user ticks I02
        write_report(movie, items([(10.0, 12.0, "violence"), (20.0, 23.0, "language"), (40.0, 44.0, "kissing"),
                                   (50.0, 52.0, "violence")]))                     # retry: I02 is now another scene
        key2 = get(f"/api/report?path={q(movie)}")[1]["report_key"]
        self.assertNotEqual(key1, key2)
        status, body = post("/api/edit/start", {"path": str(movie), "item_ids": ["I02"], "report_key": key1,
                                                "output_dir": str(out)})
        self.assertEqual(status, 409, body)
        self.assertTrue(has_arabic(body["error_ar"]))
        opts = app.normalize_edit_options({"path": str(movie), "item_ids": ["I02"], "report_key": key2,
                                           "output_dir": str(out)})
        self.assertEqual([(i["id"], i["category"]) for i in opts["items"]], [("I02", "language")])
        # the same scenes again (a new review with the same result): the ticks stay valid
        write_report(movie, items([(10.0, 12.0, "violence"), (20.0, 23.0, "language"), (40.0, 44.0, "kissing"),
                                   (50.0, 52.0, "violence")]))
        self.assertEqual(get(f"/api/report?path={q(movie)}")[1]["report_key"], key2)

    def test_page_keeps_ticks_per_report_version(self):
        js = (STATIC / "app.js").read_text(encoding="utf-8")
        self.assertIn("store.set(`ff.sel.${S.movie.job}`, { key: S.selKey, ids: [...S.selected] })", js)
        self.assertIn("if (S.selKey !== key)", js)
        self.assertIn("report_key: S.report ? S.report.report_key : null", js)
        self.assertIn("groupBreakdown(sel)", js)


class TestOneJobPerMovie(unittest.TestCase):
    """A review and a copy of the same movie never run together."""

    def test_review_and_copy_exclude_each_other(self):
        folder = _tmp("ffweb_excl_")
        movie = fake_movie(folder, "Busy.mkv")
        write_report(movie, sample_items())
        fid = config.job_dir(movie).name
        out = _tmp("ffweb_excl_out_")
        gate = threading.Event()
        review_id = app.run_job("review", lambda p: gate.wait(20), folder=fid, movie=movie)
        try:
            status, body = post("/api/edit/start", {"path": str(movie), "item_ids": ["I01"], "output_dir": str(out)})
            self.assertEqual(status, 409, body)
            self.assertIn("مراجعة", body["error_ar"])
        finally:
            gate.set()
        wait_job(review_id, 10)
        gate.clear()
        edit_id = app.run_job("edit", lambda p: gate.wait(20), folder=fid, movie=movie)
        try:
            status, body = post("/api/review/start", {"path": str(movie)})
            self.assertEqual(status, 409, body)
            self.assertIn("نسخة", body["error_ar"])
        finally:
            gate.set()
        wait_job(edit_id, 10)


class TestEditSupport(unittest.TestCase):
    """What the cutter can do with a file is known before the paid review."""

    @staticmethod
    def probe_of(movie, fmt):
        return {"path": str(movie), "size": 2048, "duration": 60.0, "start_time": 1.4, "format": fmt, "title": "",
                "video": {"index": 0, "codec": "h264", "width": 1920, "height": 1080, "fps": 25.0},
                "audio": [], "subtitles": [], "attachments": [], "chapters": []}

    def test_builtin_rule_by_container(self):
        for fmt, cut, copy in (("matroska,webm", True, True), ("mov,mp4,m4a,3gp,3g2,mj2", True, True),
                               ("mpegts", False, True), ("avi", False, False)):
            s = app._builtin_support({"format": fmt})
            self.assertEqual((s["cut"], s["copy"]), (cut, copy), fmt)
            self.assertEqual(bool(s["message_ar"]), not (cut and copy), fmt)

    def test_the_cutters_own_check_wins(self):
        from familyfilter.edit import cutter
        answers = [({"cut": False, "copy": True, "message_ar": "رسالة القاطع"}, False, "رسالة القاطع"),
                   ((False, "سبب"), False, "سبب"), (None, True, ""), (True, True, ""), ("لا يمكن", False, "لا يمكن")]
        for answer, cut, msg in answers:
            with mock.patch.object(cutter, "source_support", create=True, new=lambda probe, a=answer: a):
                s = app.edit_support({"format": "matroska,webm"})
            self.assertEqual((s["cut"], s["message_ar"]), (cut, msg), answer)

        # the shape edit/cutter.source_support() returns
        s = app._support_from({"ok": False, "needs_remux": True, "format": "avi", "reason_ar": "لا يمكن قصّه"})
        self.assertEqual((s["cut"], s["copy"], s["message_ar"]), (False, False, "لا يمكن قصّه"))
        s = app._support_from({"ok": True, "needs_remux": True, "format": "mpegts", "reason_ar": "يُنسخ أولًا"})
        self.assertEqual((s["cut"], s["copy"], s["message_ar"], s["needs_remux"]), (True, True, "يُنسخ أولًا", True))

        def boom(probe):
            raise RuntimeError("bug")

        with mock.patch.object(cutter, "source_support", create=True, new=boom), \
                self.assertLogs("familyfilter.app", "WARNING"):
            self.assertFalse(app.edit_support({"format": "mpegts"})["cut"])       # falls back to the rule

    def test_movie_card_warns_and_the_copy_refuses_before_any_cost(self):
        folder = _tmp("ffweb_ts_")
        movie = fake_movie(folder, "Clip.m2ts")
        write_report(movie, sample_items())
        out = _tmp("ffweb_ts_out_")
        with mock.patch.object(app, "probe_movie", return_value=self.probe_of(movie, "mpegts")), \
                mock.patch.object(app, "edit_support", wraps=app._builtin_support):
            ov = app.movie_overview(str(movie))
            self.assertFalse(ov["edit_support"]["cut"])
            self.assertIn(tr(app._AR_TS), ov["warnings_ar"])
            with self.assertRaises(app.AppError) as cm:
                app.normalize_edit_options({"path": str(movie), "item_ids": ["I01"], "output_dir": str(out)})
            self.assertEqual((cm.exception.status, cm.exception.message_ar), (400, tr(app._AR_TS)))
            opts = app.normalize_edit_options({"path": str(movie), "family_subs": True, "output_dir": str(out)})
            self.assertTrue(opts["family_subs"])                           # a subtitles-only copy is fine
        with mock.patch.object(app, "probe_movie", return_value=self.probe_of(movie, "avi")), \
                mock.patch.object(app, "edit_support", wraps=app._builtin_support):
            with self.assertRaises(app.AppError) as cm:
                app.normalize_edit_options({"path": str(movie), "family_subs": True, "output_dir": str(out)})
            self.assertEqual(cm.exception.message_ar, tr(app._AR_AVI))

    def test_real_mpegts_file(self):
        try:
            ts = synthetic("m2ts_h264")
        except (KeyError, ValueError, AttributeError) as exc:          # the kind is added by the cutting part
            self.skipTest(f"no synthetic MPEG-TS: {exc!r}")
        ov = app.movie_overview(str(ts))
        sup = ov["edit_support"]
        self.assertTrue({"cut", "copy", "message_ar"} <= set(sup), sup)
        if not sup["cut"] or not sup["copy"]:          # whatever the cutter can do, the card says it first
            self.assertIn(sup["message_ar"], ov["warnings_ar"])
            self.assertTrue(has_arabic(sup["message_ar"]))


class TestCoverage(unittest.TestCase):
    """A ticked scene that is still in the copy is never a verified success."""

    probe = {"start_time": 0.0, "duration": 60.0, "video": {"fps": 25.0}}
    items = [{"id": "I01", "start": 20.0, "end": 24.0, "title_ar": "قبلة"}]

    def test_the_cutters_measure_is_used(self):
        res = {"coverage": [{"id": "I01", "start": 20.0, "end": 24.0, "removed_s": 3.9, "kept_s": 0.1,
                             "covered": False}], "uncovered": ["I01"]}
        cov, unc = app._item_coverage(res, self.items, self.probe)
        self.assertEqual((cov, unc), (res["coverage"], ["I01"]))
        res = {"coverage": [{"id": "I01", "covered": False}]}                  # "uncovered" missing
        self.assertEqual(app._item_coverage(res, self.items, self.probe)[1], ["I01"])

    def test_fallback_from_the_removals_that_were_cut(self):
        def unc(removals, items=None):
            return app._item_coverage({"removals": removals}, items or self.items, self.probe)[1]

        self.assertEqual(unc([]), ["I01"])                                   # dropped (H.264 AVI case)
        self.assertEqual(unc([{"V": 19.6, "R": 24.4}]), [])
        self.assertEqual(unc([{"V": 20.3, "R": 24.0}]), [])                  # V up to 0.5 s late (DESIGN §7.1)
        self.assertEqual(unc([{"V": 20.8, "R": 24.4}]), ["I01"])
        self.assertEqual(unc([{"V": 19.0, "R": 23.5}]), ["I01"])             # the end of the scene stays
        self.assertEqual(unc([{"V": 19.0, "R": None}]), [])                  # to the end of the movie
        self.assertEqual(unc([{"V": 19.0, "R": 21.0}, {"V": 22.0, "R": 25.0}]), ["I01"])
        self.assertEqual(unc([{"V": 19.0, "R": 22.0}, {"V": 22.0, "R": 25.0}]), [])
        self.assertEqual(unc([], [{"id": "I09", "start": 61.0, "end": 62.0}]), [])     # after the last frame
        self.assertEqual(unc([], [{"id": "I02", "start": 50.1, "end": 50.3}]), ["I02"])  # short, not removed
        cov, _u = app._item_coverage({"removals": [{"V": 19.0, "R": 23.0}]}, self.items, self.probe)
        self.assertEqual((cov[0]["removed_s"], cov[0]["kept_s"], cov[0]["covered"]), (3.0, 1.0, False))


class TestEditWorkerChecks(unittest.TestCase):
    """The copy job's own checks with the cut planner, the cutter and the translator replaced by fakes:
    coverage, what is translated, lines left untranslated and the
    cancel of a finished copy."""

    @classmethod
    def setUpClass(cls):
        cls.src = synthetic("h264_srt_ass")
        cls.spec = json.loads(cls.src.with_suffix(".json").read_text(encoding="utf-8"))

    def setUp(self):
        self.folder = _tmp("ffweb_worker_")
        self.movie = self.folder / "Worker Film.mkv"
        shutil.copy2(self.src, self.movie)
        self.out = self.folder / "out"
        self.out.mkdir()
        write_report(self.movie, sample_items(), app.probe_movie(self.movie))
        self.removals = [{"V": 10.45, "R": 16.6, "label": "I01", "item_ids": ["I01"], "v_kind": "scene_cut",
                          "r_kind": "keyframe", "notes": []}]
        self.calls = {}

    def fake_make_cut(self, result_extra=None, cancel=False):
        def make_cut(movie, probe, items, out_path, progress, *, removals=None, new_subs=None, external_subs=None,
                     title=None, **_kw):
            self.calls["make_cut"] = {"items": [i["id"] for i in items], "removals": removals}
            shutil.copy2(movie, out_path)                       # a valid MKV stands in for the cut copy
            side = Path(out_path).with_suffix(".ar.srt")
            side.write_text("1\n00:00:01,000 --> 00:00:02,000\nx\n", encoding="utf-8")
            if cancel:
                progress.cancel()
            res = {"out_path": str(out_path), "removed_seconds": 0.0, "warnings": [], "sidecar_files": [str(side)],
                   "removals": [{"V": r["V"], "R": r["R"], "label": r.get("label"), "item_ids": r.get("item_ids")}
                                for r in removals or []]}
            res.update(result_extra or {})
            return res
        return make_cut

    def run_edit(self, body, make_cut, translate=None):
        from familyfilter.edit import cutplan, cutter
        from familyfilter.subs import translate as trmod
        patches = [mock.patch.object(cutplan, "build_removals", lambda *a, **k: [dict(r) for r in self.removals]),
                   mock.patch.object(cutter, "make_cut", make_cut)]
        if translate is not None:
            patches.append(mock.patch.object(trmod, "translate_srt", translate))
        for p in patches:
            p.start()
        try:
            jid = app.start_edit({"path": str(self.movie), "output_dir": str(self.out), **body}, engine=EchoEngine())
            return wait_local_job(jid, 300)
        finally:
            for p in patches:
                p.stop()

    def test_a_removal_the_cutter_dropped_is_reported(self):
        info = self.run_edit({"item_ids": ["I01"]}, self.fake_make_cut({"removals": []}))
        self.assertEqual(info["state"], "done", info.get("error_detail"))
        res = info["result"]
        self.assertEqual(res["uncovered"], ["I01"])
        self.assertFalse(res["verify_ok"])
        self.assertIn("I01", res["warnings_ar"][0])
        self.assertEqual([i["id"] for i in res["uncovered_items"]], ["I01"])
        row = [c for c in res["checks"] if c["label"] == "حذف المشاهد المحددة"]
        self.assertEqual((row[0]["ok"], row[0]["detail"]), (False, "0 / 1"))

    def test_the_cutters_coverage_is_trusted(self):
        cov = [{"id": "I01", "start": 10.0, "end": 16.0, "removed_s": 6.0, "kept_s": 0.0, "covered": True}]
        info = self.run_edit({"item_ids": ["I01"]}, self.fake_make_cut({"coverage": cov, "uncovered": [],
                                                                        "removals": []}))
        res = info["result"]
        self.assertEqual((res["uncovered"], res["coverage"]), ([], cov))
        self.assertTrue(all(c["ok"] for c in res["checks"]), res["checks"])
        self.assertTrue(res["verify_ok"], res)
        info = self.run_edit({"item_ids": ["I01"]}, self.fake_make_cut({
            "coverage": [dict(cov[0], kept_s=1.2, covered=False)], "uncovered": ["I01"],
            "warnings": ["لم يُحذف المشهد I01 «قبلة» كاملًا."]}))
        res = info["result"]
        self.assertFalse(res["verify_ok"])
        self.assertIn("لم يُحذف المشهد I01 «قبلة» كاملًا.", res["warnings_ar"])

    def test_translation_skips_only_the_removed_lines_and_reports_missing_ones(self):
        cues = [srt.Cue(*c) for c in self.spec["cues"]]
        seen = {}

        def translate(src_cues, target, engine, progress, job_dir, *, family_safe=True, cut_items=None, **_kw):
            seen.update(cues=list(src_cues), cut_items=cut_items)
            out = [srt.Cue(c.start, c.end, f"سطر {k}") for k, c in enumerate(src_cues)]
            return out[:3] + out[5:]                                      # two lines come back untranslated

        info = self.run_edit({"item_ids": ["I01"], "translate": {"enabled": True, "source_track": "s2",
                                                                 "target_lang": "ar"}},
                             self.fake_make_cut(), translate=translate)
        self.assertEqual(info["state"], "done", info.get("error_detail"))
        expected = [c for c in cues if not (c.start >= 10.45 - 0.05 and c.end <= 16.6 + 0.05)]
        self.assertEqual([(c.start, c.end) for c in seen["cues"]], [(c.start, c.end) for c in expected])
        self.assertIn((9.89, 10.96), [(c.start, c.end) for c in seen["cues"]])   # inside the item, before V
        self.assertIsNone(seen["cut_items"])
        res = info["result"]
        self.assertEqual(res["untranslated"]["count"], 2)
        self.assertEqual(res["untranslated"]["first"], expected[3].start)
        self.assertTrue(any("لم تُترجَم" in w for w in res["warnings_ar"]), res["warnings_ar"])
        self.assertTrue(any("لم يُترجَم منها" in a for a in res["subtitle_actions_ar"]), res["subtitle_actions_ar"])

    def test_the_translators_own_bookkeeping_is_used(self):
        from familyfilter.subs import translate as trmod
        cues = [srt.Cue(float(k), k + 0.8, f"line {k}") for k in range(1, 9)]
        out = [c for k, c in enumerate(cues, 1) if k not in (2, 4, 6)]
        cls = getattr(trmod, "TranslatedCues", None)
        if cls is None:
            self.skipTest("translate_srt returns a plain list here")
        res = cls(out, refused=[2], missing=[4], dropped=[6],
                  untranslated=[{"n": 2, "start": 2.0, "end": 2.8, "text": "line 2", "reason": "refused"},
                                {"n": 4, "start": 4.0, "end": 4.8, "text": "line 4", "reason": "missing"}])
        info = app._untranslated_info(cues, res)
        self.assertEqual((info["count"], info["refused"], info["first"]), (2, 1, 2.0))   # the drop on purpose is no error
        self.assertIn("امتنع Claude", app._untranslated_warning(info))
        self.assertIsNone(app._untranslated_info(cues, cls(out, dropped=[2, 4, 6])))
        self.assertEqual(app._untranslated_info(cues, out)["count"], 3)               # a plain list: matched by times

    def test_untranslated_counts_only_lines_with_text(self):
        src = [srt.Cue(1.0, 2.0, "A"), srt.Cue(3.0, 4.0, r"{\an8}"), srt.Cue(5.0, 6.0, "B"), srt.Cue(5.0, 6.0, "C")]
        out = [srt.Cue(1.0, 2.0, "أ"), srt.Cue(5.0, 6.0, "ب")]
        self.assertEqual(app._untranslated(src, out), [srt.Cue(5.0, 6.0, "C")])
        kept = app._cues_kept_by_cut([srt.Cue(99.96, 100.62, "a"), srt.Cue(101.0, 105.0, "b"),
                                      srt.Cue(110.6, 111.8, "c"), srt.Cue(119.98, 120.03, "d"),
                                      srt.Cue(200.0, 201.0, "e")],
                                     [{"V": 100.45, "R": 110.5}, {"V": 112.0, "R": 120.0}, {"V": 150.0, "R": None}])
        self.assertEqual([c.text for c in kept], ["a", "c"])              # "c": in the short gap between removals

    def test_a_cancelled_copy_leaves_no_file_behind(self):
        info = self.run_edit({"item_ids": ["I01"]}, self.fake_make_cut(cancel=True))
        self.assertEqual(info["state"], "cancelled")
        self.assertEqual(sorted(p.name for p in self.out.iterdir()), [])


class TestLoginConsole(unittest.TestCase):
    """The login console starts claude without cmd.exe parsing its path."""

    def test_command_shapes(self):
        exe = r"C:\Users\Ali&Sara\AppData\Local\claude\claude.exe"
        self.assertEqual(server.login_console_command([exe]), [exe, "auth", "login"])
        self.assertEqual(server.login_console_command([sys.executable, r"C:\x&y\fake.py"]),
                         [sys.executable, r"C:\x&y\fake.py", "auth", "login"])
        if os.name == "nt":
            cmd = server.login_console_command([r"C:\Users\Ali&Sara\AppData\Roaming\npm\claude.cmd"])
            self.assertEqual(cmd, '"C:\\Users\\Ali&Sara\\AppData\\Roaming\\npm\\claude.cmd" auth login')

    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_a_cmd_cli_in_a_folder_with_an_ampersand_really_runs(self):
        folder = _tmp("ffweb_amp_") / "Ali&Sara" / "bin"
        folder.mkdir(parents=True)
        marker = folder.parent / "args.txt"
        cli = folder / "claude.cmd"
        cli.write_bytes(f'@echo off\r\necho %*> "{marker}"\r\n'.encode("ascii"))
        cp = subprocess.run(server.login_console_command([str(cli)]), capture_output=True, timeout=60,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertEqual(cp.returncode, 0, cp.stderr)
        self.assertEqual(marker.read_text(encoding="ascii").strip(), "auth login")


class TestHonestTexts(unittest.TestCase):
    """Honest texts: cost, re-review and cancel, and what the program cannot edit."""

    def test_rereview_is_free_only_with_the_same_model(self):
        jd = _tmp("ffweb_rr_")
        rep = {"model": "claude-opus-5-5"}
        self.assertTrue(app._review_info(jd, rep, {"engine": "claude_cli", "model_cli": "opus"})["same_model"])
        self.assertTrue(app._review_info(jd, rep, {"engine": "anthropic", "model_api": "claude-opus-5-5"})["same_model"])
        info = app._review_info(jd, rep, {"engine": "anthropic", "model_api": "claude-sonnet-5-5"})
        self.assertEqual((info["same_model"], info["previous_model"]), (False, "claude-opus-5-5"))
        (jd / "review").mkdir()
        util.write_json(jd / "review" / "costs.json", {"runs": [{"model": "claude-sonnet-5-5"}]})
        self.assertFalse(app._review_info(jd, None, {"engine": "anthropic", "model_api": "claude-opus-5-5"})["same_model"])

    def test_texts(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")          # English, then Arabic
        js = (STATIC / "app.js").read_text(encoding="utf-8")
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        self.assertNotIn("بضعة دولارات تكفي لعدة أفلام", readme)
        self.assertNotIn("MKV أو MP4 أو M2TS أو TS أو AVI أو MOV", readme)
        self.assertNotIn("حتى لو كان الأصل MP4 أو M2TS", readme)
        self.assertNotIn("(MKV أو MP4 أو M2TS …)", html)
        self.assertNotIn("يمكنك إعادة المراجعة (تُستخدم النتائج المحفوظة فلا تُدفع مرتين)", js)
        self.assertNotIn("عند التشغيل مرة أخرى تُستأنف من حيث توقفت.\" }", js)
        # the page's texts live in the catalog (i18n_src/ui.json -> i18n/ar.json), app.js names the key
        ar = json.loads((STATIC / "i18n" / "ar.json").read_text(encoding="utf-8"))
        self.assertIn("أما إنشاء الملف فيبدأ من جديد", ar["ui.cancel_note_edit"])
        self.assertIn('"ui.cancel_note_edit"', js)
        for text in ar.values():
            self.assertNotIn("يمكنك إعادة المراجعة (تُستخدم النتائج المحفوظة فلا تُدفع مرتين)", text)
        self.assertIn("same_model", js)


if __name__ == "__main__":
    unittest.main()
