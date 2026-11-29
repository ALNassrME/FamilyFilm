"""Static checks of the page (docs/I18N.md section 2 and 6): every catalog key the page uses exists, every
"!" help button has its text, no Arabic (or other) sentence is written into index.html / app.js, the ids
app.js uses exist in index.html, the desktop hooks are there and the CSS works in both directions."""
from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "familyfilter" / "web" / "static"
CATALOGS = STATIC / "i18n"
UI_SRC = ROOT / "familyfilter" / "i18n_src" / "ui.json"

HTML = (STATIC / "index.html").read_text(encoding="utf-8")
JS = (STATIC / "app.js").read_text(encoding="utf-8")
CSS = (STATIC / "style.css").read_text(encoding="utf-8")
EN = json.loads((CATALOGS / "en.json").read_text(encoding="utf-8"))
AR = json.loads((CATALOGS / "ar.json").read_text(encoding="utf-8"))
UI = json.loads(UI_SRC.read_text(encoding="utf-8"))
# the code of app.js without its comments (they may name what the code must never do)
JS_CODE = re.sub(r"\s//\s[^\n]*", "\n", re.sub(r"/\*.*?\*/", " ", JS, flags=re.S))

ARABIC = re.compile(r"[؀-ۿݐ-ݿࢠ-ࣿﭐ-﷿ﹰ-﻿]")
KEY = r"(?:ui|help|app|fmt|rep|rev|srv|edit|media|subs|desk|deps|ai)\.[a-z0-9_]+"
PH = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
FORMS = ("_1", "_2", "_few", "_many")


def _attr_values(attr: str) -> list[str]:
    return re.findall(rf'\b{re.escape(attr)}="([^"]*)"', HTML)


def _literals() -> set[str]:
    """Every string literal of the code of app.js that looks like a catalog key (maps of keys included)."""
    return set(re.findall(rf'"({KEY})"', JS_CODE))


def _counted_prefixes() -> set[str]:
    """Counted nouns (tn("rep.n_scene", n) -> rep.n_scene_1 / _2 / _few / _many): literals that are no key
    themselves but have the four forms."""
    return {k for k in _literals() if k not in EN and any(k + f in EN for f in FORMS)}


def _key_prefixes() -> set[str]:
    """Literals ending in "_" are prefixes of keys built at run time (rev.stage_<id>, srv.edit_stage_<id>)."""
    return {k for k in _literals() if k.endswith("_")}


def _js_literal_keys() -> set[str]:
    return _literals() - _counted_prefixes() - _key_prefixes()


def _help_keys() -> set[str]:
    keys = set(_attr_values("data-help"))
    keys |= {k[len("help."):] for k in _js_literal_keys() if k.startswith("help.")}
    return keys


class TestPageKeys(unittest.TestCase):
    def test_static_attribute_keys_exist(self):
        for attr in ("data-i18n", "data-i18n-ph", "data-i18n-title", "data-i18n-aria"):
            values = _attr_values(attr)
            self.assertTrue(values or attr == "data-i18n-ph", attr)
            for key in values:
                self.assertTrue(key in EN, f"{attr}={key!r} is not in en.json")

    def test_script_keys_exist(self):
        keys = _js_literal_keys()
        self.assertGreater(len(keys), 150)
        for key in sorted(keys):
            self.assertTrue(key in EN, f"app.js uses {key!r}, missing in en.json")
        self.assertTrue({"rep.n_scene", "rep.n_place", "srv.n_line", "ui.n_track"} <= _counted_prefixes())
        for prefix in sorted(_counted_prefixes()):
            for form in FORMS:
                self.assertTrue(prefix + form in EN, f"counted noun {prefix!r} lacks {form}")

    def test_every_t_call_has_a_literal_or_known_key(self):
        """t("...") / tnodes("...") calls with a literal key: the key exists (calls with an expression
        use the key maps checked above, or a fallback text)."""
        calls = re.findall(r'\b(?:t|tnodes)\(\s*"([^"]+)"', JS_CODE)
        self.assertGreater(len(calls), 150)
        for key in calls:
            self.assertRegex(key, rf"^{KEY}$")
            self.assertTrue(key in EN, key)
        for prefix in re.findall(r'\btn\(\s*"([^"]+)"', JS_CODE):
            self.assertTrue(all(prefix + f in EN for f in FORMS), prefix)
        for prefix in _key_prefixes():                       # run-time keys: the stage labels exist
            self.assertTrue(any(k.startswith(prefix) for k in EN), prefix)
        for stage in ("probe", "subs", "keyframes", "sheets", "subtitle_scan", "sheet_scan", "candidates", "refine", "report"):
            self.assertTrue(f"rev.stage_{stage}" in EN, stage)
        for stage in ("prepare", "plan", "subs", "translate", "family", "cut", "patch", "finish"):
            self.assertTrue(f"srv.edit_stage_{stage}" in EN, stage)

    def test_help_buttons_have_texts(self):
        keys = _help_keys()
        self.assertGreaterEqual(len(keys), 20)
        for key in sorted(keys):
            self.assertTrue(f"help.{key}" in EN, f"data-help={key!r} has no help.{key} (en)")
            self.assertTrue(f"help.{key}" in AR, f"data-help={key!r} has no help.{key} (ar)")
        for name in ("movie", "review", "report", "subs", "create", "settings", "requirements"):
            self.assertIn(name, keys)

    def test_ui_fragment_is_complete_and_used(self):
        used = _js_literal_keys() | set(_attr_values("data-i18n")) | set(_attr_values("data-i18n-ph")) \
            | set(_attr_values("data-i18n-title")) | set(_attr_values("data-i18n-aria")) \
            | {f"help.{k}" for k in _help_keys()} \
            | {p + f for p in _counted_prefixes() for f in FORMS}
        for key, val in UI.items():
            self.assertRegex(key, r"^(ui|help)\.[a-z0-9_]+$")
            self.assertTrue(str(val.get("en") or "").strip(), f"{key}: no English")
            self.assertTrue(str(val.get("ar") or "").strip(), f"{key}: no Arabic")
            self.assertEqual(set(PH.findall(val["en"])), set(PH.findall(val["ar"])), f"{key}: placeholders differ")
            self.assertIsNone(ARABIC.search(val["en"]), f"{key}: Arabic letters in the English text")
            self.assertTrue(key in used, f"{key} is in ui.json but the page never uses it")
            self.assertEqual(EN.get(key), val["en"], f"{key}: run tools/i18n_build.py")
        for key in used:
            if key.startswith(("ui.", "help.")):
                self.assertTrue(key in UI, f"{key} belongs in i18n_src/ui.json")

    def test_build_check_refuses_stale_catalogs(self):
        """tools/i18n_build.py --check (the gate of the exe build) passes for the shipped catalogs and fails,
        without writing, when en.json is not what the fragments build."""
        import contextlib
        import importlib.util
        import io
        import tempfile
        from unittest import mock
        spec = importlib.util.spec_from_file_location("i18n_build", ROOT / "tools" / "i18n_build.py")
        tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tool)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(tool.main(["--check"]), 0, "run tools/i18n_build.py")
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            (out / "ar.json").write_bytes((CATALOGS / "ar.json").read_bytes())
            stale = json.dumps(dict(EN, **{"fmt.close": "Close!"}), ensure_ascii=False).encode("utf-8")
            (out / "en.json").write_bytes(stale)
            log = io.StringIO()
            with mock.patch.object(tool, "OUT", out), contextlib.redirect_stdout(log):
                self.assertEqual(tool.main(["--check"]), 1)
            self.assertIn("en.json differs from the fragments in 1 key(s) (fmt.close)", log.getvalue())
            self.assertNotIn("ar.json differs", log.getvalue())
            self.assertEqual((out / "en.json").read_bytes(), stale)


class TestNoHardCodedText(unittest.TestCase):
    def test_no_arabic_letters_in_page_files(self):
        for name, text in (("index.html", HTML), ("app.js", JS), ("style.css", CSS)):
            m = ARABIC.search(text)
            self.assertIsNone(m, f"{name}: Arabic text at {text[max(0, m.start() - 40):m.end() + 40]!r}" if m else name)

    def test_visible_html_text_comes_from_the_catalog(self):
        body = HTML.split("<body>", 1)[1]
        body = re.sub(r"<!--.*?-->", " ", body, flags=re.S)
        body = re.sub(r"<(script|style|svg)\b.*?</\1>", " ", body, flags=re.S)
        texts = [x.strip() for x in re.split(r"<[^>]+>", body) if x.strip()]
        for text in texts:
            self.assertNotRegex(text, r"[A-Za-z]{2,}", f"hard-coded text in index.html: {text!r}")

    def test_dynamic_text_is_never_html(self):
        for bad in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
            self.assertFalse(bad in JS_CODE, f"app.js uses {bad}")


class TestPageStructure(unittest.TestCase):
    def test_ids_used_by_the_script_exist(self):
        ids = set(re.findall(r'\bid="([^"]+)"', HTML))
        used = set(re.findall(r'\$\$?\(\s*"#([A-Za-z][\w-]*)', JS))
        used |= set(re.findall(r'\b(?:getElementById|byId)\(\s*"([\w-]+)"\)', JS))
        used |= set(re.findall(r'openSettings\(\s*"([\w-]+)"\)', JS))
        used |= set(_attr_values("data-goto"))
        self.assertGreater(len(used), 80)
        for i in sorted(used):
            self.assertTrue(i in ids, f"app.js uses #{i}, not in index.html")
        self.assertEqual(len(ids), len(re.findall(r'\bid="', HTML)), "duplicate ids in index.html")

    def test_five_steps_settings_panel_and_header(self):
        for step in ("ui.step_movie", "ui.step_review", "ui.step_report", "ui.step_subs", "ui.step_create"):
            self.assertIn(f'data-i18n="{step}"', HTML)
        for sec in ("sec-movie", "sec-review", "sec-report", "sec-subs", "sec-create"):
            self.assertIn(f'id="{sec}"', HTML)
        self.assertIn('src="/logo.png"', HTML)
        self.assertIn('data-i18n="app.name"', HTML)
        self.assertIn('data-i18n="app.tagline"', HTML)
        self.assertIn('id="settingsPanel"', HTML)
        self.assertIn('id="reqList"', HTML)
        self.assertIn('id="langMenu"', HTML)

    def test_own_title_bar_and_no_page_scroll(self):
        # the window buttons live in the page's title bar (shown only inside the program window)
        self.assertRegex(HTML, r'<div class="titlebar" id="titlebar">')
        self.assertRegex(HTML, r'<div class="win-ctrls" id="winCtrls" hidden>')
        for key in ("ui.win_min", "ui.win_max", "fmt.close"):
            self.assertIn(f'data-i18n-title="{key}"', HTML)
        for needle in ("a.win_minimize()", "a.win_toggle_maximize()", "a.win_close()", "a.win_state()",
                       'classList.add("custom-frame")', '"ui.win_restore"', "INERT_WITH_SETTINGS"):
            self.assertTrue(needle in JS_CODE, f"app.js lacks {needle!r}")
        self.assertIn("html.custom-frame .titlebar { app-region: drag; -webkit-app-region: drag; }", CSS)
        self.assertIn("app-region: no-drag", CSS)
        # the page never scrolls: every step has a head, a body that scrolls and a foot that stays
        self.assertEqual(HTML.count('<section class="panel"'), 5)
        self.assertEqual(HTML.count('<div class="panel-body">'), 5)
        body_rule = re.search(r"\nbody \{(.*?)\}", CSS, re.S).group(1)
        self.assertIn("overflow: hidden", body_rule)
        self.assertIn("height: 100vh", body_rule)
        self.assertRegex(CSS, r"\.panel-body \{[^}]*overflow-y: auto")
        self.assertNotIn("window.scrollTo", JS_CODE)

    def test_support_the_developer(self):
        # the heart (title bar), the footer link and the About card: hidden until the program has a support link
        self.assertRegex(HTML, r'<button type="button" class="top-btn icon-only support-btn" id="btnSupport" '
                               r'data-i18n-title="ui.support" hidden>')
        for i in ("footSupport", "aboutSupport", "aboutRepo"):
            self.assertRegex(HTML, rf'id="{i}" hidden>')
        for needle in ("p.support_url", "p.repo_url", "openOutside(S.settings && S.settings.support_url)",
                       "a.open_external(url)", '/^https:\\/\\//.test(url || "")'):
            self.assertTrue(needle in JS_CODE, f"app.js lacks {needle!r}")

    def test_language_switch_and_desktop_hooks(self):
        for needle in ('{ ui_language: code }', "/i18n/${code}.json", 'catalogOf("en")', "root.dir = isRtl(code)",
                       'set_title(t("app.name"), I18N.lang)', '"pywebviewready"', "window.ffDropFile = ",
                       "/api/deps/install", 'installDep("ffmpeg")', '"app.developed_by"', 'DEVELOPER = "ALNassrME"',
                       '"app.version"'):
            self.assertTrue(needle in JS_CODE, f"app.js lacks {needle!r}")
        self.assertFalse("stopPropagation" in JS_CODE, "Python listens to drops on document too")
        self.assertRegex(JS_CODE, r'SUB_FILE = /\\\.\(srt\|ass\|ssa\|vtt\|sub\|idx\|sup\|txt\)\$/i')

    def test_css_uses_logical_directions_and_covers_every_script(self):
        css = re.sub(r"/\*.*?\*/", " ", CSS, flags=re.S)
        for bad in (r"margin-(left|right)\s*:", r"padding-(left|right)\s*:", r"text-align\s*:\s*(left|right)",
                    r"(?<![-\w])(left|right)\s*:", r"float\s*:", r"border-(left|right)\s*:"):
            self.assertNotRegex(css, bad)
        self.assertIn('"Segoe UI", "Segoe UI Historic", "Nirmala UI", "Leelawadee UI", "Yu Gothic UI", '
                      '"Malgun Gothic", "Microsoft YaHei UI", Tahoma, sans-serif', CSS)
        self.assertIn("prefers-color-scheme: dark", CSS)
        for color in ("#0b7a72", "#0a9c94", "#065f5a", "#2bb3a3"):
            self.assertIn(color, CSS)
        self.assertNotRegex(CSS, r"url\(\s*['\"]?https?://")

    def test_catalog_languages_cover_the_menu(self):
        langs = json.loads((CATALOGS / "languages.json").read_text(encoding="utf-8"))
        self.assertEqual(len(langs), 25)
        codes = re.search(r"const CODES = \[(.*?)\];", JS, re.S).group(1)
        self.assertEqual(re.findall(r'"([a-z]+)"', codes), [x["code"] for x in langs])
        self.assertEqual({x["code"] for x in langs if x["rtl"]}, {"ar", "ur", "fa"})


if __name__ == "__main__":
    unittest.main()
