"""Tests of familyfilter/deps.py (requirements: ffmpeg, Claude Code, WebView2).

Never the internet, never a real installer: the "download sources" are a local http.server serving a
small fake ffmpeg zip (bin/ffmpeg.exe + bin/ffprobe.exe stubs) and its checksum files. Settings and the
managed tools folder live in a temporary APPDATA / LOCALAPPDATA.
"""
from __future__ import annotations

import hashlib
import io
import os
import shutil
import sys
import tempfile
import threading
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from familyfilter import config, deps, util  # noqa: E402
from familyfilter.i18n import tr  # noqa: E402

_SAVED: dict = {}
_HOME: Path | None = None
SRV: ThreadingHTTPServer | None = None
BASE = ""

FFMPEG_BYTES = b"MZ fake ffmpeg " + os.urandom(150_000)
FFPROBE_BYTES = b"MZ fake ffprobe " + os.urandom(40_000)


def _zip(members: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        for name, data in members.items():
            z.writestr(name, data)
    return buf.getvalue()


GOOD_ZIP = _zip({"ffmpeg-8.0-essentials_build/bin/ffmpeg.exe": FFMPEG_BYTES,
                 "ffmpeg-8.0-essentials_build/bin/ffprobe.exe": FFPROBE_BYTES,
                 "ffmpeg-8.0-essentials_build/bin/ffplay.exe": b"MZ not wanted",
                 "ffmpeg-8.0-essentials_build/LICENSE": b"GPL",
                 "ffmpeg-8.0-essentials_build/doc/ffmpeg.exe": b"MZ a decoy outside bin"})
GOOD_SHA = hashlib.sha256(GOOD_ZIP).hexdigest()
NO_PROBE_ZIP = _zip({"x/bin/ffmpeg.exe": FFMPEG_BYTES})


class Handler(BaseHTTPRequestHandler):
    files: dict[str, bytes] = {}
    drop_once: set[str] = set()
    requests: list[tuple[str, str]] = []

    def do_GET(self):  # noqa: N802 - http.server API
        Handler.requests.append((self.path, self.headers.get("Range") or ""))
        data = Handler.files.get(self.path)
        if data is None:
            self.send_error(404)
            return
        rng = self.headers.get("Range") or ""
        start = int(rng.split("=", 1)[1].split("-", 1)[0]) if rng.startswith("bytes=") else 0
        body = data[start:]
        self.send_response(206 if start else 200)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("ETag", '"fake-1"')
        self.end_headers()
        if self.path in Handler.drop_once:                 # a dropped connection half way
            Handler.drop_once.discard(self.path)
            self.wfile.write(body[: len(body) // 2])
            self.wfile.flush()
            self.close_connection = True
            return
        self.wfile.write(body)

    def log_message(self, *_a):
        pass


def setUpModule():
    global _HOME, SRV, BASE
    _HOME = Path(tempfile.mkdtemp(prefix="ff_deps_"))
    for key in ("APPDATA", "LOCALAPPDATA"):
        _SAVED[key] = os.environ.get(key)
        os.environ[key] = str(_HOME / key)
    SRV = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    SRV.daemon_threads = True
    threading.Thread(target=SRV.serve_forever, daemon=True).start()
    BASE = f"http://127.0.0.1:{SRV.server_address[1]}"


def tearDownModule():
    SRV.shutdown()
    SRV.server_close()
    for key, value in _SAVED.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    config.tools(refresh=True)
    shutil.rmtree(_HOME, ignore_errors=True)


def source(name: str, zip_path: str, sha_path: str) -> dict:
    return {"name": name, "url": BASE + zip_path, "sha256_url": BASE + sha_path}


FAKE_CHECK = {"ok": True, "major": 8, "version": "8.0-test", "message_ar": ""}


class FfmpegInstallTests(unittest.TestCase):
    def setUp(self):
        Handler.files = {
            "/gyan/ffmpeg-release-essentials.zip": GOOD_ZIP,
            "/gyan/ffmpeg-release-essentials.zip.sha256": GOOD_SHA.encode(),
            "/btbn/ffmpeg-master-latest-win64-gpl.zip": GOOD_ZIP,
            "/btbn/checksums.sha256": (f"{'0' * 64}  ffmpeg-master-latest-linux64-gpl.tar.xz\n"
                                       f"{GOOD_SHA}  ffmpeg-master-latest-win64-gpl.zip\n").encode(),
            "/bad/ffmpeg-release-essentials.zip": GOOD_ZIP,
            "/bad/ffmpeg-release-essentials.zip.sha256": ("f" * 64).encode(),
            "/noprobe/ffmpeg-release-essentials.zip": NO_PROBE_ZIP,
            "/noprobe/ffmpeg-release-essentials.zip.sha256": hashlib.sha256(NO_PROBE_ZIP).hexdigest().encode(),
        }
        Handler.drop_once = set()
        Handler.requests = []
        self.target = config.tools_dir() / "ffmpeg"
        shutil.rmtree(self.target, ignore_errors=True)
        config.set("ffmpeg_dir", "")
        patches = [mock.patch.object(deps, "CHUNK", 16 * 1024), mock.patch.object(deps, "_sleep"),
                   mock.patch.object(deps, "_ffmpeg_check", return_value=dict(FAKE_CHECK))]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def gyan(self):
        return source("gyan-test", "/gyan/ffmpeg-release-essentials.zip", "/gyan/ffmpeg-release-essentials.zip.sha256")

    def btbn(self):
        return source("btbn-test", "/btbn/ffmpeg-master-latest-win64-gpl.zip", "/btbn/checksums.sha256")

    def assert_no_temp_files(self):
        self.assertEqual(list(config.tools_dir().glob(".download-*")), [])

    def test_success_installs_only_the_two_programs(self):
        progress = util.Progress("deps")
        with mock.patch.object(deps, "FFMPEG_SOURCES", [self.gyan()]):
            res = deps.install("ffmpeg", progress)
        self.assertEqual((res["ok"], res["name"], res["from"], res["version"]), (True, "ffmpeg", "gyan-test", "8.0-test"))
        self.assertEqual(sorted(p.name for p in self.target.iterdir()), ["ffmpeg.exe", "ffprobe.exe"])
        self.assertEqual((self.target / "ffmpeg.exe").read_bytes(), FFMPEG_BYTES)      # bin/, not doc/
        self.assertEqual((self.target / "ffprobe.exe").read_bytes(), FFPROBE_BYTES)
        self.assertEqual(Path(config.get("ffmpeg_dir")), self.target)
        self.assertEqual(config.tools()["ffmpeg"], self.target / "ffmpeg.exe")
        self.assertEqual(res["status"]["source"], "managed")
        self.assertEqual(progress.fraction, 1.0)
        self.assertEqual(progress.message_ar, tr("deps.ffmpeg_ready", version="8.0-test"))
        self.assert_no_temp_files()

    def test_bad_checksum_installs_nothing(self):
        progress = util.Progress("deps")
        bad = source("bad-test", "/bad/ffmpeg-release-essentials.zip", "/bad/ffmpeg-release-essentials.zip.sha256")
        with self.assertRaises(deps.DepsError) as cm:
            deps.install_ffmpeg(progress, [bad])
        self.assertEqual(cm.exception.message_ar, tr("deps.ffmpeg_failed"))
        self.assertIn(tr("deps.checksum_mismatch"), cm.exception.detail)
        self.assertFalse((self.target / "ffmpeg.exe").exists())
        self.assertEqual(config.get("ffmpeg_dir"), "")
        self.assert_no_temp_files()

    def test_fallback_source(self):
        progress = util.Progress("deps")
        gone = source("gone-test", "/gone/ffmpeg-release-essentials.zip", "/gone/ffmpeg-release-essentials.zip.sha256")
        res = deps.install_ffmpeg(progress, [gone, self.btbn()])
        self.assertEqual(res["from"], "btbn-test")
        self.assertEqual((self.target / "ffprobe.exe").read_bytes(), FFPROBE_BYTES)
        self.assertTrue(any("gone-test" in line for line in progress.to_dict()["logs"]))
        self.assert_no_temp_files()
        # an archive without ffprobe.exe is refused (then the next source is used)
        shutil.rmtree(self.target)
        noprobe = source("noprobe-test", "/noprobe/ffmpeg-release-essentials.zip",
                         "/noprobe/ffmpeg-release-essentials.zip.sha256")
        with self.assertRaises(deps.DepsError) as cm:
            deps.install_ffmpeg(util.Progress("deps"), [noprobe])
        self.assertIn(tr("deps.archive_incomplete"), cm.exception.detail)
        self.assertFalse(self.target.exists() and any(self.target.iterdir()))

    def test_cancel_during_the_download(self):
        class CancelOnFirstBytes(util.Progress):
            def set(self, stage=None, fraction=None, message_ar=None):
                super().set(stage, fraction, message_ar)
                if fraction and fraction > 0:
                    self.cancel()

        progress = CancelOnFirstBytes("deps")
        with mock.patch.object(deps, "FFMPEG_SOURCES", [self.gyan(), self.btbn()]):
            with self.assertRaises(util.Cancelled):
                deps.install("ffmpeg", progress)
        self.assertEqual(progress.state, "cancelled")
        self.assertFalse((self.target / "ffmpeg.exe").exists())
        self.assertFalse(any("btbn" in p for p, _r in Handler.requests))     # no fallback after a cancel
        self.assert_no_temp_files()
        # the lock is released: a new install works
        with mock.patch.object(deps, "FFMPEG_SOURCES", [self.gyan()]):
            self.assertTrue(deps.install("ffmpeg", util.Progress("deps"))["ok"])

    def test_dropped_connection_is_resumed(self):
        Handler.drop_once = {"/gyan/ffmpeg-release-essentials.zip"}
        res = deps.install_ffmpeg(util.Progress("deps"), [self.gyan()])
        self.assertTrue(res["ok"])
        zips = [r for p, r in Handler.requests if p.endswith(".zip")]
        self.assertEqual(len(zips), 2)
        self.assertEqual(zips[0], "")
        self.assertRegex(zips[1], r"^bytes=\d+-$")
        self.assertEqual((self.target / "ffmpeg.exe").read_bytes(), FFMPEG_BYTES)

    def test_busy_and_unknown(self):
        deps._claim("ffmpeg")
        try:
            with self.assertRaises(deps.DepsError) as cm:
                deps.install_ffmpeg(util.Progress("deps"), [self.gyan()])
            self.assertEqual(cm.exception.message_ar, tr("deps.busy"))
        finally:
            deps._release("ffmpeg")
        with self.assertRaises(deps.DepsError) as cm:
            deps.install("nope", util.Progress("deps"))
        self.assertEqual(cm.exception.message_ar, tr("deps.unknown", name="nope"))


class ChecksumTests(unittest.TestCase):
    def test_formats(self):
        h1, h2 = "a" * 64, "B" * 64
        self.assertEqual(deps.parse_sha256(h1 + "\n", "x.zip"), h1)                      # gyan.dev: hash only
        self.assertEqual(deps.parse_sha256(f"{h1} *other-name.zip", "x.zip"), h1)       # one entry: its hash
        self.assertEqual(deps.parse_sha256(f"{h1}  a.zip\n{h2}  x.zip\n", "x.zip"), h2.lower())
        with self.assertRaises(deps.DepsError) as cm:
            deps.parse_sha256(f"{h1}  a.zip\n{h2}  b.zip\n", "x.zip")
        self.assertEqual(cm.exception.message_ar, tr("deps.checksum_unavailable"))
        with self.assertRaises(deps.DepsError):
            deps.parse_sha256("<html>not found</html>", "x.zip")


FAKE_CLI = r'''
import json, sys
if "--version" in sys.argv:
    print("2.1.9 (Claude Code)")
elif sys.argv[1:3] == ["auth", "status"]:
    print(json.dumps({"loggedIn": LOGGED, "authMethod": "claude.ai"}))
'''


class StatusTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="ff_deps_status_"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        deps._cli_versions.clear()

    def fake_cli(self, logged: bool) -> Path:
        p = self.dir / ("claude_%s.py" % logged)
        p.write_text(FAKE_CLI.replace("LOGGED", repr(logged)), encoding="utf-8")
        return p

    def test_shapes_when_everything_is_missing(self):
        with mock.patch.object(config, "find_ffmpeg", return_value=(None, None)), \
                mock.patch.object(config, "find_claude", return_value=None), \
                mock.patch.object(deps, "_registry_pv", side_effect=OSError("no key")):
            st = deps.status()
            self.assertFalse(deps.webview2_installed())
        self.assertEqual(set(st), {"ffmpeg", "claude_cli", "webview2"})
        self.assertLessEqual({"ok", "path", "version", "source", "problem"}, set(st["ffmpeg"]))
        self.assertEqual((st["ffmpeg"]["ok"], st["ffmpeg"]["source"], st["ffmpeg"]["problem"]),
                         (False, "none", tr("deps.ffmpeg_missing")))
        self.assertLessEqual({"ok", "path", "version", "logged_in"}, set(st["claude_cli"]))
        self.assertEqual((st["claude_cli"]["ok"], st["claude_cli"]["logged_in"]), (False, None))
        self.assertEqual(st["claude_cli"]["problem"], tr("deps.claude_missing"))
        self.assertEqual((st["webview2"]["ok"], st["webview2"]["version"]), (False, ""))

    def test_found_tools(self):
        ffdir = self.dir / "ff"
        ffdir.mkdir()
        for n in ("ffmpeg.exe", "ffprobe.exe"):
            (ffdir / n).write_bytes(b"MZ")
        config.set("ffmpeg_dir", str(ffdir))
        self.addCleanup(config.set, "ffmpeg_dir", "")
        pvs = dict(zip(deps.WEBVIEW2_KEYS, ("0.0.0.0", "131.0.2903.70", "120.0.1.1")))   # (hive, path) -> pv
        for logged in (True, False):
            cli = self.fake_cli(logged)
            with mock.patch.object(config, "find_ffmpeg", return_value=(ffdir / "ffmpeg.exe", ffdir / "ffprobe.exe")), \
                    mock.patch.object(config, "find_claude", return_value=cli), \
                    mock.patch.object(deps, "_cli_cmd", side_effect=lambda p: [sys.executable, str(p)]), \
                    mock.patch.object(deps, "_ffmpeg_check", return_value=dict(FAKE_CHECK)), \
                    mock.patch.object(deps, "_registry_pv", side_effect=lambda hive, path: pvs[(hive, path)]):
                st = deps.status()
            self.assertEqual((st["ffmpeg"]["ok"], st["ffmpeg"]["source"], st["ffmpeg"]["version"]),
                             (True, "config", "8.0-test"))
            self.assertEqual((st["claude_cli"]["ok"], st["claude_cli"]["version"], st["claude_cli"]["logged_in"]),
                             (True, "2.1.9", logged))
            self.assertEqual(st["claude_cli"]["problem"], "" if logged else tr("deps.claude_login"))
            if os.name == "nt":
                self.assertEqual(st["webview2"], {"ok": True, "version": "131.0.2903.70", "problem": ""})

    def test_old_ffmpeg_is_a_problem(self):
        ffdir = self.dir / "old"
        ffdir.mkdir()
        old = {"ok": False, "major": 6, "version": "6.1", "message_ar": tr("edit.ffmpeg_old", min=7, version="6.1")}
        with mock.patch.object(config, "find_ffmpeg", return_value=(ffdir / "ffmpeg.exe", ffdir / "ffprobe.exe")), \
                mock.patch.object(deps, "_ffmpeg_check", return_value=old):
            st = deps.ffmpeg_status()
        self.assertEqual((st["ok"], st["version"], st["problem"]), (False, "6.1", old["message_ar"]))


class ClaudeInstallTests(unittest.TestCase):
    def test_official_installer_then_cli_path_saved(self):
        d = Path(tempfile.mkdtemp(prefix="ff_deps_cli_"))
        self.addCleanup(shutil.rmtree, d, True)
        exe = d / "claude.exe"
        exe.write_bytes(b"MZ")
        cmd = [sys.executable, "-c", "print('Claude Code installed')"]
        progress = util.Progress("deps")
        with mock.patch.object(deps, "CLAUDE_INSTALL_CMD", cmd), \
                mock.patch.object(config, "find_claude", return_value=exe), \
                mock.patch.object(deps, "_signed", return_value=True), \
                mock.patch.object(deps, "claude_status", return_value={"ok": True, "version": "2.1.9"}):
            res = deps.install("claude_cli", progress)
        self.assertEqual((res["ok"], res["path"], res["version"]), (True, str(exe), "2.1.9"))
        self.assertEqual(config.get("cli_path"), str(exe))
        self.assertIn("Claude Code installed", "\n".join(progress.to_dict()["logs"]))
        config.set("cli_path", "")

    def test_installer_without_result(self):
        cmd = [sys.executable, "-c", "import sys; print('network error'); sys.exit(1)"]
        with mock.patch.object(deps, "CLAUDE_INSTALL_CMD", cmd), \
                mock.patch.object(config, "find_claude", return_value=None), \
                mock.patch.object(Path, "home", return_value=Path(tempfile.gettempdir()) / "ff-no-home"):
            with self.assertRaises(deps.DepsError) as cm:
                deps.install_claude_cli(util.Progress("deps"))
        self.assertEqual(cm.exception.message_ar, tr("deps.claude_install_failed"))
        self.assertIn("network error", cm.exception.detail)


class WebView2InstallTests(unittest.TestCase):
    def test_bootstrapper_runs_silently(self):
        Handler.files = {"/wv2/setup.exe": b"MZ fake bootstrapper"}
        ran = []

        def run_hidden(cmd, progress, timeout, lines=None):
            ran.append(cmd)
            self.assertEqual(Path(cmd[0]).read_bytes(), b"MZ fake bootstrapper")
            return 0

        # (a real bootstrapper carries Microsoft's signature; tests/test_security.py checks the refusal)
        with mock.patch.object(deps, "WEBVIEW2_BOOTSTRAPPER_URL", BASE + "/wv2/setup.exe"), \
                mock.patch.object(deps, "_run_hidden", side_effect=run_hidden), \
                mock.patch.object(deps, "_signed", return_value=True), \
                mock.patch.object(deps, "webview2_installed", return_value=True):
            self.assertTrue(deps.install_webview2())
        self.assertEqual(ran[0][1:], ["/silent", "/install"])
        self.assertFalse(Path(ran[0][0]).exists())                    # temporary folder removed
        with mock.patch.object(deps, "WEBVIEW2_BOOTSTRAPPER_URL", BASE + "/wv2/missing.exe"), \
                mock.patch.object(deps, "_run_hidden") as rh, self.assertLogs("familyfilter.deps", "WARNING"):
            self.assertFalse(deps.install_webview2())
            rh.assert_not_called()


if __name__ == "__main__":
    unittest.main()
