"""Security regression tests: one class per confirmed finding of a security review.

A1 ffmpeg found in a folder other accounts can change (C:\\ffmpeg, PATH, next to the program)
A2 the run's token written into report_web.html in the work folder; a shared work folder
A3 a stale instance.json made a second start send the token to whatever listened on its port
   (that second start belonged to the old browser mode, which is gone: no test left)
A4 the WebView2 bootstrapper / installed claude.exe ran without a signature check; redirects
A5 the API key stored in plain text
A6 bare program names (powershell.exe, explorer, taskkill, cmd) found in the current / program folder
B1 the Claude Code engine let the model Read any file (bare "--allowedTools Read")
B2 quadratic regexes on subtitle text; no size limits
B3 the PGS parser held one Python list per segment of the whole file

Isolation (DESIGN §10): APPDATA / LOCALAPPDATA point at a temporary folder for the whole module.
Nothing here uses the internet; permissions of temporary folders are set with icacls.
"""
from __future__ import annotations

import base64
import email.message
import http.client
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import tracemalloc
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from familyfilter import app, config, deps, util, winsec  # noqa: E402
from familyfilter.ai import engine, prompts, schemas  # noqa: E402
from familyfilter.i18n import tr  # noqa: E402
from familyfilter.review import pipeline  # noqa: E402
from familyfilter.review import report as rpt  # noqa: E402
from familyfilter.subs import family, retime, sidecar, srt, tracks, translate  # noqa: E402
from familyfilter.web import server  # noqa: E402

FAKE_CLI = ROOT / "tests" / "fixtures" / "fake_claude.py"
WIN = os.name == "nt"
_HOME: Path | None = None
_SAVED: dict = {}


def setUpModule():
    global _HOME
    _HOME = Path(tempfile.mkdtemp(prefix="ffsec_home_"))
    for key in ("APPDATA", "LOCALAPPDATA", "ANTHROPIC_API_KEY"):
        _SAVED[key] = os.environ.get(key)
    os.environ.pop("ANTHROPIC_API_KEY", None)
    os.environ["APPDATA"] = str(_HOME / "AppData")
    os.environ["LOCALAPPDATA"] = str(_HOME / "Local")
    config.save(dict(config.DEFAULTS, engine="mock"))


def tearDownModule():
    for key, value in _SAVED.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    config.tools(refresh=True)
    if _HOME is not None:
        shutil.rmtree(_HOME, ignore_errors=True)


def _tmp(prefix: str) -> Path:
    return Path(tempfile.mkdtemp(prefix=prefix, dir=_HOME))


def _icacls(*args) -> None:
    subprocess.run([winsec.system_program("icacls.exe"), *map(str, args)], check=True, capture_output=True)


def private_dir(prefix: str) -> Path:
    """A folder only this user, SYSTEM and Administrators may use (whatever the temp folder allows)."""
    d = _tmp(prefix)
    if WIN:
        _icacls(d, "/inheritance:r", "/grant:r", f"*{winsec.current_user_sid()}:(OI)(CI)F",
                "/grant:r", "*S-1-5-18:(OI)(CI)F", "/grant:r", "*S-1-5-32-544:(OI)(CI)F")
    return d


def share_with_everyone(d: Path) -> None:
    """What C:\\<new folder> inherits: Modify for every account (here: Everyone)."""
    if WIN:
        _icacls(d, "/grant", "*S-1-1-0:(OI)(CI)M")
    else:
        os.chmod(d, 0o777)


def fake_ffmpeg(d: Path) -> tuple[Path, Path]:
    for n in ("ffmpeg.exe", "ffprobe.exe"):
        (d / n).write_bytes(b"MZ planted")
    return d / "ffmpeg.exe", d / "ffprobe.exe"


class _Server:
    """A real API server of this program in a thread, with its own token."""

    def __init__(self, token: str):
        self.srv, _t, _b = server.start_in_thread(0, token=token)
        self.port, self.token = self.srv.server_address[1], token

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        h = {"X-Requested-With": "FamilyFilter", server.TOKEN_HEADER: self.token, **(headers or {})}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            h["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=h)
        resp = conn.getresponse()
        payload = resp.read()
        conn.close()
        if resp.headers.get("Content-Type", "").startswith("application/json"):
            return resp.status, json.loads(payload.decode("utf-8"))
        return resp.status, payload

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


# ============================================================================ A1

@unittest.skipUnless(WIN, "Windows permissions")
class FfmpegDiscoveryTests(unittest.TestCase):
    def setUp(self):
        config.set("ffmpeg_dir", "")
        self.empty = _tmp("ffsec_empty_")
        self.env = mock.patch.dict(os.environ, {"ProgramFiles": str(self.empty)})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(config.tools, True)

    def test_c_ffmpeg_is_not_a_place_to_look(self):
        """PoC 2: any account may create C:\\ffmpeg\\bin and put ffmpeg.exe there."""
        real_is_file = Path.is_file

        def is_file(p):
            return True if str(p).lower().startswith("c:\\ffmpeg\\") else real_is_file(p)

        with mock.patch.object(Path, "is_file", is_file), mock.patch.object(config.shutil, "which", return_value=None), \
                mock.patch.object(config, "app_dir", return_value=self.empty):
            self.assertEqual(config.find_ffmpeg(), (None, None))

    def test_folder_others_can_change_is_never_run(self):
        shared = private_dir("ffsec_shared_")
        ff, _fp = fake_ffmpeg(shared)
        share_with_everyone(shared)
        self.assertFalse(winsec.is_protected(shared))
        ran = []

        def run_text(args, **kw):
            ran.append([str(a) for a in args])
            return 0, "", ""

        with mock.patch.object(config.shutil, "which", return_value=str(ff)), \
                mock.patch.object(config, "app_dir", return_value=self.empty), \
                mock.patch.object(util, "run_text", side_effect=run_text):
            self.assertEqual(config.find_ffmpeg(), (None, None))
            self.assertEqual(config.untrusted_tool("ffmpeg"), shared)
            config.tools(refresh=True)
            server.settings_payload()                           # the page load used to run the planted exe
            st = deps.ffmpeg_status()
        self.assertFalse(any(str(shared).lower() in a[0].lower() for a in ran), ran)
        self.assertEqual((st["ok"], st["untrusted"]), (False, str(shared)))
        self.assertEqual(st["problem"], tr("deps.ffmpeg_untrusted", path=str(shared)))

    def test_private_folder_and_explicit_choice_are_used(self):
        mine = private_dir("ffsec_mine_")
        ff, fp = fake_ffmpeg(mine)
        self.assertTrue(winsec.is_protected(mine) and winsec.is_protected(ff))
        with mock.patch.object(config.shutil, "which", return_value=str(ff)), \
                mock.patch.object(config, "app_dir", return_value=self.empty):
            self.assertEqual(config.find_ffmpeg(), (ff, fp))
        shared = private_dir("ffsec_chosen_")
        ff2, fp2 = fake_ffmpeg(shared)
        share_with_everyone(shared)
        config.set("ffmpeg_dir", str(shared))                   # the user's own choice in the settings
        self.assertEqual(config.find_ffmpeg(), (ff2, fp2))

    def test_shared_claude_on_path_is_skipped(self):
        shared = private_dir("ffsec_cli_")
        exe = shared / "claude.exe"
        exe.write_bytes(b"MZ planted")
        share_with_everyone(shared)
        config.set("cli_path", "")
        with mock.patch.object(config.shutil, "which", return_value=str(exe)), \
                mock.patch.object(Path, "home", return_value=self.empty), \
                mock.patch.dict(os.environ, {"LOCALAPPDATA": str(self.empty), "APPDATA": str(self.empty)}):
            self.assertIsNone(config.find_claude())

    def test_program_files_is_protected(self):
        self.assertTrue(winsec.is_protected(_SAVED_PF))


_SAVED_PF = os.environ.get("ProgramFiles", r"C:\Program Files")


# ============================================================================ A2

class ReportTokenTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.api = _Server("tok-report-" + "x" * 40)
        folder = _tmp("ffsec_movie_")
        cls.movie = folder / "Film.mkv"
        cls.movie.write_bytes(os.urandom(2048))
        cls.jd = config.job_dir(cls.movie)
        (cls.jd / "kf" / "s0").mkdir(parents=True, exist_ok=True)
        (cls.jd / "kf" / "s0" / "kf_00001.jpg").write_bytes(b"\xff\xd8\xff\xd9")
        item = {"category": "kissing", "severity": "moderate", "start": 10.0, "end": 16.0, "title_ar": "قبلة",
                "description_ar": "وصف.", "source": "visual", "verified": True, "thumbs": ["kf/s0/kf_00001.jpg"]}
        rpt.save_report(cls.jd, rpt.new_report({"path": str(cls.movie), "duration": 60.0, "video": "H264"}, [item],
                                               engine="mock", model="mock"))

    @classmethod
    def tearDownClass(cls):
        cls.api.close()

    def test_report_file_never_holds_the_token(self):
        """PoC 3: another account read report_web.html in a shared work folder and took over the API."""
        status, body = self.api.request("GET", f"/api/report/html?job={self.jd.name}")
        self.assertEqual(status, 200)
        self.assertIn(f"t={self.api.token}".encode(), body)            # the page still loads its thumbnails
        on_disk = (self.jd / "report_web.html").read_text(encoding="utf-8")
        self.assertNotIn(self.api.token, on_disk)
        self.assertIn(app.REPORT_TOKEN_SLOT, on_disk)
        for f in self.jd.rglob("*"):
            if f.is_file():
                self.assertNotIn(self.api.token.encode(), f.read_bytes(), f)

    @unittest.skipUnless(WIN, "Windows permissions")
    def test_work_folder_other_accounts_can_change_is_refused(self):
        shared = private_dir("ffsec_work_")
        share_with_everyone(shared)
        status, body = self.api.request("POST", "/api/settings", {"jobs_dir": str(shared)})
        self.assertEqual((status, body["error_ar"]), (400, tr("srv.folder_shared", path=shared)))
        self.assertEqual(config.get("jobs_dir"), "")
        mine = private_dir("ffsec_work_mine_")
        status, body = self.api.request("POST", "/api/settings", {"jobs_dir": str(mine)})
        self.assertEqual(status, 200, body)
        self.assertEqual(config.get("jobs_dir"), str(mine))
        config.set("jobs_dir", "")


# ============================================================================ A4

class DownloadTests(unittest.TestCase):
    def test_unsigned_webview2_bootstrapper_is_not_run(self):
        """PoC 4: an 'MZ' file not signed by anyone was run with /silent /install."""
        calls = []

        def download(url, dest, progress=None, **kw):
            calls.append(kw)
            Path(dest).write_bytes(b"MZ not signed by anyone")
            return 23

        with mock.patch.object(deps, "download", side_effect=download), \
                mock.patch.object(deps, "_run_hidden") as run, mock.patch.object(deps, "webview2_installed",
                                                                                 return_value=False), \
                self.assertLogs("familyfilter.deps", "WARNING"):
            self.assertFalse(deps.install_webview2())
        run.assert_not_called()
        self.assertEqual(calls[0].get("hosts"), deps.WEBVIEW2_HOSTS)

    @unittest.skipUnless(WIN, "Authenticode")
    def test_signer_is_the_publisher_of_a_valid_signature(self):
        fake = _tmp("ffsec_sig_") / "setup.exe"
        fake.write_bytes(b"MZ not signed by anyone")
        self.assertIsNone(winsec.signer(fake, online=False))
        name = winsec.signer(sys.executable, online=False)        # python.org builds are signed
        if name is None:
            self.skipTest("this Python is not Authenticode-signed")
        self.assertEqual(name, "Python Software Foundation")
        self.assertFalse(winsec.signed_by(sys.executable, deps.WEBVIEW2_PUBLISHERS, online=False))

    def test_redirects_stay_on_https_and_allowed_hosts(self):
        h = deps._Redirects(True, deps.WEBVIEW2_HOSTS)
        req = urllib.request.Request(deps.WEBVIEW2_BOOTSTRAPPER_URL)
        hdrs = email.message.Message()
        for bad in ("http://go.microsoft.com/x.exe", "https://evil.example/x.exe",
                    "https://microsoft.com.evil.example/x.exe", "https://notmicrosoft.com/x.exe"):
            with self.assertRaises(urllib.error.HTTPError, msg=bad) as cm:
                h.redirect_request(req, io.BytesIO(b""), 302, "Found", hdrs, bad)
            cm.exception.close()
        good = "https://msedge.sf.dl.delivery.mp.microsoft.com/filestreamingservice/files/x/Setup.exe"
        self.assertEqual(h.redirect_request(req, io.BytesIO(b""), 302, "Found", hdrs, good).full_url, good)
        with self.assertRaises(urllib.error.HTTPError) as cm:            # ffmpeg sources: never https -> http
            deps._Redirects(True).redirect_request(req, io.BytesIO(b""), 302, "Found", hdrs, "http://x.test/a.zip")
        cm.exception.close()

    def test_unsigned_claude_exe_after_the_installer_is_refused(self):
        exe = _tmp("ffsec_cli_") / "claude.exe"
        exe.write_bytes(b"MZ")
        config.set("cli_path", "")
        with mock.patch.object(deps, "CLAUDE_INSTALL_CMD", [sys.executable, "-c", "print('installed')"]), \
                mock.patch.object(config, "find_claude", return_value=exe), \
                self.assertLogs("familyfilter.deps", "WARNING"):
            with self.assertRaises(deps.DepsError) as cm:
                deps.install_claude_cli(util.Progress("deps"))
        self.assertEqual(cm.exception.message_ar, tr("deps.not_signed", publisher="Anthropic, PBC"))
        self.assertEqual(config.get("cli_path"), "")


# ============================================================================ A5

@unittest.skipUnless(WIN, "DPAPI")
class SecretTests(unittest.TestCase):
    KEY = "sk-ant-api03-SECRET-" + "k" * 30

    def tearDown(self):
        config.set("api_key", "")

    def test_api_key_is_encrypted_at_rest(self):
        config.set("api_key", self.KEY)
        raw = config.config_path().read_text(encoding="utf-8")
        self.assertNotIn(self.KEY, raw)
        data = json.loads(raw)
        self.assertEqual(data["api_key"], "")
        self.assertNotIn(self.KEY.encode(), base64.b64decode(data[config.SECRET_FIELD]))
        self.assertEqual(config.load()["api_key"], self.KEY)
        self.assertEqual(config.api_key(), self.KEY)

    def test_plain_key_of_an_older_version_is_migrated(self):
        util.write_json(config.config_path(), dict(config.DEFAULTS, api_key=self.KEY))
        self.assertEqual(config.load()["api_key"], self.KEY)
        raw = config.config_path().read_text(encoding="utf-8")
        self.assertNotIn(self.KEY, raw)
        self.assertIn(config.SECRET_FIELD, raw)
        self.assertEqual(config.load()["api_key"], self.KEY)

    def test_a_blob_of_another_user_gives_no_key(self):
        util.write_json(config.config_path(), dict(config.DEFAULTS, **{config.SECRET_FIELD: base64.b64encode(
            b"not a DPAPI blob").decode()}))
        with self.assertLogs("familyfilter.config", "WARNING"):
            self.assertEqual(config.load()["api_key"], "")


# ============================================================================ A6

class ProgramPathTests(unittest.TestCase):
    def test_programs_are_started_by_their_full_path(self):
        for name in ("powershell.exe", "explorer.exe", "taskkill.exe", "cmd.exe"):
            p = winsec.system_program(name)
            if WIN:
                self.assertTrue(os.path.isabs(p) and os.path.isfile(p), p)
        self.assertEqual(deps.CLAUDE_INSTALL_CMD[0], winsec.system_program("powershell.exe"))
        target = _tmp("ffsec_reveal_") / "a.txt"
        target.write_text("x")
        with mock.patch.object(server, "_select_in_explorer", return_value=False), \
                mock.patch.object(server.util, "popen") as popen, mock.patch.object(server.os, "name", "nt"):
            server.reveal(str(target))
        self.assertEqual(popen.call_args[0][0][0], winsec.system_program("explorer.exe"))
        with mock.patch.object(engine.os, "name", "nt"), mock.patch.object(engine.util, "run") as run:
            engine.ClaudeCliEngine({})._kill(mock.Mock(pid=4242))
        self.assertEqual(run.call_args[0][0][0], winsec.system_program("taskkill.exe"))

    @unittest.skipUnless(WIN, "CreateProcess search order")
    def test_planted_powershell_in_the_current_folder_does_not_run(self):
        """PoC 5: hostname.exe copied as powershell.exe into the working folder ran instead."""
        d = _tmp("ffsec_cwd_")
        shutil.copyfile(winsec.system_program("hostname.exe"), d / "powershell.exe")
        old = os.getcwd()
        os.chdir(d)
        try:
            rc, out, _err = util.run_text([deps.CLAUDE_INSTALL_CMD[0], "-NoProfile", "-NonInteractive", "-Command",
                                           "Write-Output REAL-POWERSHELL"], timeout=120)
        finally:
            os.chdir(old)
        self.assertIn("REAL-POWERSHELL", out)

    def test_start_up_never_searches_the_current_folder(self):
        old = os.getcwd()
        try:
            winsec.harden_process(chdir=True)
            self.assertEqual(os.environ.get("NoDefaultCurrentDirectoryInExePath"), "1")
            self.assertEqual(Path(os.getcwd()), config.config_dir())
        finally:
            os.chdir(old)
        d = _tmp("ffsec_which_")
        fake_ffmpeg(d)
        os.chdir(d)
        try:
            hit = shutil.which("ffmpeg")
        finally:
            os.chdir(old)
        self.assertFalse(hit and Path(hit).parent == d, hit)


# ============================================================================ B1

class CliSandboxTests(unittest.TestCase):
    def test_model_may_read_only_its_request_folder(self):
        eng = engine.ClaudeCliEngine({"model_cli": "opus"}, cli=[sys.executable, str(FAKE_CLI)])
        req = _tmp("ffsec_req_")
        args = eng._build_args([sys.executable, str(FAKE_CLI)], schemas.SHEET_SCAN, "S", "low", req)
        self.assertNotIn("--allowedTools", args)                 # "Read" there approved every path
        self.assertNotIn("--allowed-tools", args)
        self.assertIn("--restricted", args)
        self.assertEqual(args[args.index("--tools") + 1], "Read")
        self.assertEqual(args[args.index("--permission-prompts") + 1], "none")
        self.assertEqual(Path(args[args.index("--add-dir") + 1]), req)

    def test_older_cli_without_restricted_still_works(self):
        d = _tmp("ffsec_oldcli_")
        wrapper = d / "old_claude.py"
        wrapper.write_text(
            "import runpy, sys\n"
            "if '--restricted' in sys.argv:\n"
            "    sys.stderr.write(\"error: unknown option '--restricted'\\n\")\n"
            "    sys.exit(1)\n"
            f"sys.argv = [{str(FAKE_CLI)!r}] + sys.argv[1:]\n"
            f"runpy.run_path({str(FAKE_CLI)!r}, run_name='__main__')\n", encoding="utf-8")
        record = d / "calls.jsonl"
        cmd = [sys.executable, str(wrapper)]
        eng = engine.ClaudeCliEngine({"model_cli": "opus"}, ai_log_dir=d / "ai", cli=cmd, retries=0)
        eng._sleep = lambda _s: None
        try:
            with mock.patch.dict(os.environ, {"FAKE_CLAUDE_RECORD": str(record)}):
                res = eng.run(system="S", prompt="P", images=(), schema=schemas.SHEET_SCAN, tag="old_cli")
            self.assertIsInstance(res, dict)
            self.assertIn(tuple(cmd), engine._NO_RESTRICTED)
            (call,) = [json.loads(x) for x in record.read_text(encoding="utf-8").splitlines() if x]
            self.assertNotIn("--restricted", call["argv"])
            self.assertNotIn("--allowedTools", call["argv"])
        finally:
            engine._NO_RESTRICTED.discard(tuple(cmd))


# ============================================================================ B2

class RegexTimeTests(unittest.TestCase):
    N = 200_000                     # the old patterns took minutes on this; linear ones milliseconds

    def fast(self, fn, *args, limit=2.0):
        t0 = time.perf_counter()
        fn(*args)
        dt = time.perf_counter() - t0
        self.assertLess(dt, limit, getattr(fn, "__name__", fn))

    def test_hostile_subtitle_lines_are_processed_in_linear_time(self):
        n = self.N
        digits, lt, br = "1" * n, "<" * n, "{" * n
        self.fast(srt.parse_srt_text, "00:00:01,000 --> 00:00:02,000\nx\n\n" + digits + " --> x\n")
        self.fast(sidecar.srt_cue_texts, "1\n00:00:01,000 --> 00:00:02,000\n" + digits + "\n")
        self.fast(sidecar.srt_cue_texts, "00:00:01,000 --> 00:00:02,000\n" + "\n" * n + "12")
        self.fast(sidecar.guess_language, lt + "x")
        self.fast(sidecar.guess_language, br + "x")
        self.fast(sidecar.guess_language, digits + "\x00")
        self.fast(tracks._ass_text_to_plain, br + "x")
        self.fast(tracks._ass_text_to_plain, "{\\p" * (n // 3))
        self.fast(pipeline._QUOTE_TAGS.sub, "", lt + "x")
        self.fast(pipeline._QUOTE_JOINS.split, "\t" * n + "\x00")
        self.fast(family._SPLIT_RE.split, "\t" * n + "\x00")
        self.fast(family._DASH_RE.match, " " * n + "\x00")
        self.fast(family._tidy_line, "\t" * n + "\x00")
        self.fast(family._word_before, "a" * n + " ", n + 1, True)
        self.fast(translate._LONE_DASH.match, "\t" * n + "x")
        self.fast(translate._DASH_LINE.match, "\t" * n + "\x00")
        self.fast(translate._INNER_DASH.sub, "\n", " " * n + "x")
        self.fast(prompts._COLON_TIME.search, digits + "x")

    def test_cues_are_bounded(self):
        cues = srt.parse_srt_text("00:00:01,000 --> 00:00:02,000\n" + "a" * 50_000 + "\n"
                                  + "\n".join(["b" * 1000] * 100) + "\n")
        self.assertEqual(len(cues), 1)
        lines = cues[0].text.split("\n")
        self.assertEqual(len(lines[0]), srt.MAX_LINE_CHARS)
        self.assertLessEqual(len(cues[0].text), srt.MAX_CUE_CHARS)
        normal = srt.parse_srt_text("1\n00:00:01,000 --> 00:00:02,500\n<i>Hello</i>\nthere\n\n2\n"
                                    "00:00:03,000 --> 00:00:04,000\nBye\n")
        self.assertEqual([(c.start, c.end, c.text) for c in normal],
                         [(1.0, 2.5, "<i>Hello</i>\nthere"), (3.0, 4.0, "Bye")])

    def test_huge_sidecar_files_are_not_read(self):
        d = _tmp("ffsec_side_")
        (d / "Movie.mkv").write_bytes(b"")
        big = d / "Movie.en.srt"
        with open(big, "wb") as f:
            f.truncate(sidecar.MAX_FILE_BYTES + 1)                # sparse: no real 30 MB write
        with mock.patch.object(Path, "read_bytes", side_effect=AssertionError("read")):
            info = sidecar._describe(big, "en", "exact")
        self.assertEqual(info["cues"], 0)
        with self.assertRaises(ValueError):
            sidecar.normalize(info, d / "out", 1)


# ============================================================================ B3

class PgsTests(unittest.TestCase):
    PLAN = [{"inp": None, "outp": None, "vis_end": None, "in_delta": None, "in_type": None, "S": 0.0}]

    @staticmethod
    def segment(pts: int, typ: int, payload: bytes = b"") -> bytes:
        return (b"PG" + pts.to_bytes(4, "big") + (0).to_bytes(4, "big") + bytes([typ])
                + len(payload).to_bytes(2, "big") + payload)

    def test_a_set_of_endless_empty_segments_is_refused(self):
        d = _tmp("ffsec_sup_")
        src, dst = d / "s.sup", d / "out.sup"
        src.write_bytes(b"".join(self.segment(i, 0x16) for i in range(retime.MAX_SET_SEGMENTS + 5)))
        with self.assertRaises(ValueError):
            retime.retime_sup(self.PLAN, src, dst)
        self.assertFalse(dst.exists())
        self.assertEqual(list(d.iterdir()), [src])                 # no temporary file left

    def test_memory_stays_one_display_set(self):
        d = _tmp("ffsec_sup_")
        src, dst = d / "s.sup", d / "out.sup"
        n = 100_000
        src.write_bytes(b"".join(self.segment(9000 * i, 0x80) for i in range(n)))   # 1.3 MB of END sets
        tracemalloc.start()
        try:
            stats = retime.retime_sup(self.PLAN, src, dst)
            _cur, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual(stats["total"], n)
        self.assertLess(peak, 3_000_000)                         # the whole-file parser needed ~15 MB here


if __name__ == "__main__":
    unittest.main()
