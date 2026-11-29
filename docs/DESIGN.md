# Family Film (فلم عائلي) — design specification

> Developer documentation: how the program works inside (modules, job folder, review, lossless cutting, subtitles).
> The user guide is [README.md](../README.md); [I18N.md](I18N.md) covers the languages, the window and the interface.

A Windows desktop program in Python. Its interface is a local web page shown in the program's own window
(Microsoft Edge WebView2 through pywebview) and speaks 25 languages. The program:

1. lets the user pick a movie file,
2. reviews the whole movie with Claude (vision + subtitles) and produces a report of unsuitable
   scenes with exact start → end times, written in the interface language,
3. offers actions:
   1. remove **all inappropriate (non-violent) scenes** (kissing, nudity, sexual content, innuendo, crude language lines),
   2. remove **all violence**,
   3. translate the main subtitle into **any language** the user picks (default: Modern Standard Arabic),
   4. make the subtitles **family-safe** (rewrite / drop crude or sexual wording),
   5. let the user **tick individual report items** to remove.

The output is a **new MKV file next to the source** (source never modified), cut **losslessly**
(stream copy: 4K / HDR10 / Dolby Vision / lossless audio all preserved), with every audio and
subtitle track kept and re-timed, chapters re-timed, plus the new subtitle track as the default.

Each technique in this document was proven by hand with small prototype scripts before it was
implemented (a prototype cutter and verifier, `nalprobe`, `cutprobe`, `rms`, `make_shot_sheets`,
`make_rows`); the module docstrings that mention "the prototypes" mean these. They use local paths and
are not published.

---

## 0. Ground rules for every module

* **Python 3.12 or newer, 64-bit, and its standard library**, plus the two libraries of `requirements.txt`:
  `pywebview` (the program window) and the optional `anthropic` SDK (imported lazily, only by
  `ai/engine.py` `AnthropicEngine`). The program must start and run with the CLI engine even if
  `anthropic` is not installed. Developed and tested only with CPython 3.15, on Windows 11.
* **Windows first.** All paths via `pathlib`. Never `shell=True`. Run tools with
  `util.run(...)` / `util.popen(...)` (list args, UTF‑8, `CREATE_NO_WINDOW`). Paths may contain
  brackets, spaces, Arabic, apostrophes.
* ffmpeg / ffprobe / claude.exe locations come from `config.tools()` — never hard-code.
* All user-visible text comes from the translation catalogs (25 languages, `familyfilter/i18n.py`,
  docs/I18N.md §2); the texts Claude writes for the report use the interface language. Field names
  ending in `_ar` (`message_ar`, `title_ar` …) are historical: their text is in the current language.
  Code, logs, identifiers: English.
* Times are seconds (`float`) internally; shown as `H:MM:SS` (`util.hms()`), or `H:MM:SS.mmm`
  in technical places (`util.hms_ms()`).
* Never modify or delete the source movie. Outputs go next to the source (default) or a folder
  the user picked. Work files go to the job folder (below).
* Long work runs in a background thread and reports progress through `util.Progress`
  (`stage`, `fraction`, `message_ar`, log lines). It must be cancellable (`progress.cancelled`).
* Every stage caches its result in the job folder and is **resumable** (re-running skips finished
  stages whose inputs did not change).

### Job folder

`config.jobs_dir() / <job_id>/` where `job_id = sha1(abs_path + size + mtime)[:12]`.

```
job/
  probe.json              media.probe() result
  kf/s0..sN/kf_00001.jpg  keyframe thumbnails (384x216, burned pts label)
  kf/s0..sN.log           ffmpeg showinfo logs
  kf/index.json           [{"t": 12.345, "file": "s0/kf_00010.jpg", "shot_start": true}, ...]
  sheets/sheet_001.jpg    contact sheets  + sheets/index.json
  subs/                   extracted subtitle tracks (sNN.srt / sNN.sup / sNN.ass) + main.srt
                          + external subtitles normalised to UTF-8: ext_NN.srt (+ ext_NN.ass) + sidecars.json (§11)
  ai/                     raw AI requests/responses (json) per call, for debugging & resume
  review/                 candidates.json, refine/<id>/ (dense rows, zoom frames), refined.json
  report.json             final report (schema §4)
  report.html             printable report (in the report's language)
  edit/<run_id>/          cut plan, ffconcat files, retimed subs, mux log, verify.json, splices.jpg
```

---

## 1. Package layout

```
run.bat                     running from source: creates .venv, installs requirements.txt, opens the window (§9)
requirements.txt            anthropic, pywebview (requirements-build.txt adds pyinstaller for the exe)
FamilyFilm.pyw              entry script of FamilyFilm.exe (tools/build_exe.py, build_exe.bat)
README.md                   user guide (English, then Arabic)
familyfilter/
  __init__.py               version, internal name (APP_NAME), developer, project links
  __main__.py               python -m familyfilter [movie] -> desktop.main (§9)
  desktop.py                the program window: pywebview + WebView2, single instance, dialogs, drag & drop (I18N.md §5)
  winframe.py               the program's own title bar on Windows (I18N.md §5)
  app.py                    jobs behind the UI: review, edit (options 1-5), installs; helpers for the server (§9)
  deps.py                   requirements ffmpeg, Claude Code, WebView2: status and install (I18N.md §4)
  i18n.py                   translations: tr(), the 25 languages, catalogs (I18N.md §2)
  i18n_lazy.py              text tables translated when they are read (Texts, Pairs)
  winsec.py                 Windows security: DPAPI, folder permissions, signatures, system program paths
  util.py, config.py        foundation: helpers, progress, settings, tool discovery (§2)
  media/probe.py            ffprobe -> probe dict (§3.1)
  media/nal.py              NAL parsing / keyframe types / CRA->BLA patch (§3.2)
  media/frames.py           keyframe thumbnails, contact sheets, dense rows, zoom frames (§3.3)
  media/detect.py           scene changes, speech envelope and gaps (§3.4)
  review/report.py          report model, report.json / report.html (§4)
  ai/engine.py              Claude engines: API, Claude Code CLI, mock (§5.1)
  ai/schemas.py             JSON schemas + validator (§5.2)
  ai/prompts.py             prompts (§5.3)
  review/pipeline.py        the review stages (§5.4)
  subs/srt.py, tracks.py, retime.py   SRT files, track extraction, retiming (§6)
  edit/cutplan.py           cut points (§7.1)
  edit/cutter.py            lossless cut + mux (§7.2)
  edit/verify.py            splice verification (§7.3)
  subs/translate.py         subtitle translation (§8.1)
  subs/family.py            family-safe subtitles (§8.2)
  subs/sidecar.py           external subtitle files next to the movie (§11)
  web/server.py             local HTTP server + JSON API of the window (§9)
  web/static/               index.html, app.js, style.css, report_print.js, logo.png, icon.ico, i18n/<code>.json
  i18n_src/*.json           English and Arabic source texts of the catalogs (I18N.md §2)
tools/                      build_exe.py + FamilyFilm.spec (the exe), i18n_build.py, make_icon.py, make_notices.py
tests/                      unittest modules tests/test_<area>.py, synthetic media, fixtures (§10)
```

The interfaces below are the modules' contracts (their docstrings say "Contract: docs/DESIGN.md §N"):
the main names and signatures. Most functions take further optional keyword arguments with defaults.

---

## 2. Foundation: `familyfilter/util.py`, `familyfilter/config.py`

Key API:

```python
# util.py
hms(t) -> "H:MM:SS";  hms_ms(t) -> "H:MM:SS.mmm";  parse_time("1:02:03.5"|"62.5") -> float
run(args, *, timeout=None, input_bytes=None, cwd=None, check=False) -> subprocess.CompletedProcess  (bytes out/err)
run_text(args, **kw) -> (returncode, stdout_str, stderr_str)       # utf-8, errors="replace"
popen(args, **kw) -> subprocess.Popen                              # CREATE_NO_WINDOW on Windows
class Progress: stage, fraction, message_ar, log(msg), set(stage=None, fraction=None, message_ar=None),
                cancelled (bool), check_cancel() raises Cancelled, to_dict()
class Cancelled(Exception)
class FFError(RuntimeError)      # tool failure with stderr tail
write_json(path, obj) / read_json(path, default=None)   # atomic, utf-8, ensure_ascii=False
sha1_file_id(path) -> job id
rle_lines(text) -> text with U+202B at the start of every line (RTL subtitle convention)
RTL_LANGS = {"ar","fa","ur","he","ps","ku","sd","ug","yi","dv"}

# config.py
load() -> dict ; save(cfg: dict) ; get(key, default=None) ; set(key, value)
   keys: engine ("anthropic"|"claude_cli"|"mock"), api_key, model_api ("claude-opus-5-5"),
         model_cli ("opus"), effort ("high"), cli_path, ffmpeg_dir, jobs_dir, output_dir,
         parallel_requests (3), target_language ("ar"), family_subs (true), review_violence (true),
         ui_language ("en": the interface language, also the language of the report text)
   api_key is stored DPAPI-encrypted for this Windows user ("api_key_dpapi"; a plain key of an
   older version is encrypted on the first load); load() returns it decrypted
tools() -> {"ffmpeg": Path, "ffprobe": Path, "claude": Path|None}   # discovery + cache
   ffmpeg_dir / cli_path (the user's choice) are used as they are; a tool found by itself in a folder
   another Windows account can change (PATH, next to the program) is skipped (winsec.is_protected;
   untrusted_tool("ffmpeg") names it for the UI); C:\ffmpeg is never searched
jobs_dir() -> Path ; job_dir(movie_path) -> Path (created)
ffmpeg_has_filter(name) -> bool
```

---

## 3. Media layer

### 3.1 `media/probe.py`

```python
probe(path) -> dict
```
Run `ffprobe -v error -show_format -show_streams -show_chapters -of json`. Return:

```json
{"path": "...", "size": 123, "duration": 7384.25, "format": "matroska,webm", "title": "...",
 "video": {"index": 0, "codec": "hevc", "width": 3840, "height": 2160, "fps": 23.976,
           "pix_fmt": "yuv420p10le", "transfer": "smpte2084", "hdr": "pq"|"hlg"|null,
           "dv": {"profile": 7, "el": true, "bl_compat": 6}|null},
 "audio": [{"index": 1, "codec": "dts", "profile": "DTS-HD MA + DTS:X", "channels": 8,
            "layout": "7.1", "language": "eng", "title": "...", "default": true}],
 "subtitles": [{"index": 17, "codec": "hdmv_pgs_subtitle", "text": false, "language": "eng",
                "title": "...", "forced": false, "hearing_impaired": false, "default": false,
                "cues": null}],
 "attachments": [{"index": 40, "codec": "mjpeg", "filename": "cover.jpg", "mimetype": "image/jpeg",
                  "attached_pic": true}],
 "chapters": [{"start": 0.0, "end": 433.3, "title": "Chapter 01"}]}
```
* `text` subtitle codecs: `subrip, srt, ass, ssa, webvtt, mov_text, text`. Image: `hdmv_pgs_subtitle, dvd_subtitle, dvb_subtitle`.
* HDR: `color_transfer` `smpte2084` → `"pq"`, `arib-std-b67` → `"hlg"`. DV from stream `side_data_list`
  entry "DOVI configuration record" (`dv_profile`, `el_present_flag`, `dv_bl_signal_compatibility_id`).
* `hearing_impaired` from disposition or title containing "SDH"/"HI"; `forced` from disposition/title.
* Attachments: streams with `codec_type == "attachment"` and video streams with
  `disposition.attached_pic == 1` (cover art). The real video is the first non-attached-pic video stream.

### 3.2 `media/nal.py`

```python
packets(path, a, b, stream="v:0") -> list[dict]      # pts, dts, pos, size, key (only packets with numeric pts&dts)
nal_units(path, pos, size, codec) -> list[tuple]     # (nal_type, abs_offset_of_header_byte, layer) layer in {"BL","EL"}
slice_type(path, pkt, codec) -> "IDR"|"CRA"|"BLA"|"I"|"P"|"?"   # for keyframes: IDR/CRA/BLA (HEVC), IDR/I (H.264)
keyframes(path, a, b, codec) -> list[dict]           # [{"pts","dts","type"}] keyframes in [a,b]
patch_cra_to_bla(path_out, pts_targets, codec) -> list[dict]   # HEVC only; per target report
```
* Locating the NAL data inside a container packet: the container `pos` may point at a Matroska
  block header. Try offsets `0..16` and accept the first offset where walking 4-byte big-endian
  length-prefixed NALs consumes **exactly** `size` bytes (fallback: search AUD `00 00 00 03 46 01`).
* HEVC header: `type = (b0 >> 1) & 0x3F`. Dolby Vision dual-layer single track: enhancement-layer NALs
  are wrapped in NAL type **63**; the inner NAL header starts 2 bytes after the outer one
  (`inner_type = (data[j+6] >> 1) & 0x3F`). Report them with layer `"EL"` and the offset of the
  **inner** header byte. NAL 62 = DV RPU (leave alone).
* H.264: `type = b0 & 0x1F`; 5 = IDR, 1 = non-IDR slice.
* CRA→BLA_W_LP patch (HEVC only): rewrite every slice NAL of type 21 (BL and EL) in the target
  access unit: `b = (b & 0x81) | (16 << 1)`. Validate first (every target must be exactly one keyframe
  whose BL slice types are all 21 or all 19/20), then write. Never patch if validation fails.

### 3.3 `media/frames.py`

```python
extract_keyframes(movie, probe, job_dir, progress, segments=8) -> list[dict]   # writes kf/index.json
build_sheets(job_dir, kf_index, progress, cols=9, rows=7, thumb_w=170, min_spacing=1.0, max_gap=4.0) -> list[dict]
    # writes sheets/sheet_NNN.jpg and sheets/index.json: [{"file","first_t","last_t","cells":[t,...]}]
dense_row(job_dir, kf_index, a, b, out_path, cols=10, thumb_w=200) -> Path       # all keyframes in [a,b]
zoom_frames(movie, probe, times, out_path, cols=3, width=640) -> Path            # exact frames, labeled
```
* Keyframe extraction: N parallel ffmpeg processes on time segments
  `-hide_banner -v info -nostats -skip_frame nokey -ss A -to B -copyts -i MOVIE -map 0:v:<n> -an -sn -dn
   -vf "<thumb filter>,showinfo" -fps_mode passthrough -q:v 5 seg/kf_%05d.jpg`, parse
  `n:` and `pts_time:` from showinfo in stderr; image file of frame n is `kf_{n+1:05d}.jpg`;
  dedupe overlapping segment edges by `round(t, 2)`.
* Thumbnail filter: `scale=384:216` (keep 16:9 box; use `scale=384:216:force_original_aspect_ratio=decrease,pad=384:216:(ow-iw)/2:(oh-ih)/2`),
  then **only for HDR** the tonemap chain (`familyfilter/media/frames.py`), then drawtext with
  `fontfile='C\:/Windows/Fonts/arialbd.ttf'` and `text='%{pts\:hms}'` (yellow on black box).
  If `zscale` is missing (`config.ffmpeg_has_filter("zscale")` false) use
  `colorspace=all=bt709:iall=bt2020:fast=1` as a degraded fallback.
* `shot_start`: compute the dominant keyframe interval (mode of rounded diffs); a keyframe is a
  shot start when its distance from the previous keyframe differs from the mode by > 12 ms.
* Sheets: select = shot starts with ≥ `min_spacing` s since the last pick, plus any keyframe when
  ≥ `max_gap` s passed since the last pick. Tile with the concat demuxer +
  `tile=CxR:padding=3:margin=3:color=white`, `-frames:v 1 -q:v 3`.
* Zoom frames: `-ss T -copyts -i MOVIE -map 0:v:<n> -frames:v 1 -vf "scale=W:-2,<tm if HDR>,drawtext..."`,
  run ≤ 6 in parallel, then tile. Width must give an even height (use `-2`).

### 3.4 `media/detect.py`

```python
scene_changes(movie, probe, a, b, threshold=0.12) -> list[(t, score)]
speech_envelope(movie, probe, a, b, step_ms=40, audio_index=None) -> list[(t, dbfs)]
speech_gaps(movie, probe, a, b) -> list[(start, end)]        # derived from the envelope
```
* `scene_changes`: **input** options `-ss (a-2) -t (b-a+2.2) -copyts -i MOVIE` (an *output* `-t`
  with `-copyts` stops immediately — proven bug), `-map 0:v:<n> -an -sn -vf
  "scale=480:-2,select='gte(scene\,0)',metadata=print:key=lavfi.scene_score:file=-" -f null -`; parse
  stdout `pts_time:` / `lavfi.scene_score=`.
* `speech_envelope`: default audio = first audio stream with the most channels among default/eng.
  Mono source: centre channel `pan=mono|c0=FC` when the layout has FC, else `pan=mono|c0=0.5*c0+0.5*c1`;
  `aresample=16000`, `-f s16le -`; RMS per window → dBFS. `speech_gaps`: windows below
  `max(noise_floor + 8 dB, -45 dB)` lasting ≥ 160 ms, where noise_floor = 15th percentile.

---

## 4. Report model — `review/report.py`

```python
CATEGORIES = {   # id -> (group, label); the labels are catalog keys, translated when read (i18n_lazy.Texts)
  "kissing": ("inappropriate", "rep.cat_kissing"), "nudity": ("inappropriate", "rep.cat_nudity"),
  "sexual": ("inappropriate", "rep.cat_sexual"), "suggestive": ("inappropriate", "rep.cat_suggestive"),
  "immodesty": ("inappropriate", "rep.cat_immodesty"),
  "language": ("language", "rep.cat_language"), "sexual_dialogue": ("language", "rep.cat_sexual_dialogue"),
  "violence": ("violence", "rep.cat_violence"), "gore": ("violence", "rep.cat_gore"),
  "substance": ("fyi", "rep.cat_substance"), "fyi": ("fyi", "rep.cat_fyi"),
}
GROUPS = {"inappropriate": "rep.group_inappropriate", "language": "rep.group_language",
          "violence": "rep.group_violence", "fyi": "rep.group_fyi"}   # also translated when read
```
`report.json`:
```json
{"version": 1, "movie": {"path","duration","video": "...summary...","title","audio_tracks","subtitle_tracks"},
 "engine": "anthropic|claude_cli|mock", "model": "...", "created": "ISO time", "language": "ar",
 "items": [{"id": "I01", "category": "kissing", "group": "inappropriate", "severity": "mild|moderate|severe",
            "start": 4853.682, "end": 4898.102, "title_ar": "...", "description_ar": "...",
            "quotes": ["English line ..."], "thumbs": ["kf/s3/kf_00123.jpg"],
            "confidence": 0.9, "source": "visual|subtitle|both", "verified": true, "false_positive": false}],
 "summary_ar": "...", "costs": {"input_tokens":0,"output_tokens":0,"usd_estimate":0.0},
 "unreviewed": [{"start","end","reason_ar","kind"}], "warnings_ar": ["..."]}
```
```python
merge_items(items) -> items        # same group & overlapping/≤2 s apart → one item (union, joined text)
save_report(job_dir, report) ; load_report(job_dir)
render_html(report, job_dir) -> Path   # in the report's language (RTL for ar/ur/fa), tables per group: thumb, start, end, duration, description; print-friendly
select_items(report, groups=None, ids=None) -> list[item]   # option 1: groups={"inappropriate","language"}; option 2: {"violence"}; option 5: ids
```

---

## 5. AI layer

### 5.1 `ai/engine.py`

```python
class EngineError(Exception)          # message_ar attribute for UI
class RefusalError(EngineError)
class NotConfigured(EngineError)

class Engine:
    name: str
    usage: dict  # {"input_tokens","output_tokens","usd"} accumulated (best effort)
    def check(self) -> tuple[bool, str]                     # (ok, status message)
    def run(self, *, system: str, prompt: str, images: list[Path] = (), schema: dict,
            effort: str = "high", max_tokens: int = 32000, tag: str = "") -> dict
        # returns the JSON object validated against `schema` (validate with ai/schemas.validate)
        # retries transient failures (3x, backoff), raises RefusalError / EngineError

def make_engine(cfg=None, ai_log_dir=None) -> Engine      # from config: "anthropic" | "claude_cli" | "mock"
```

**`AnthropicEngine`** (import `anthropic` lazily; key from config `api_key` or env `ANTHROPIC_API_KEY`):
* `client.beta.messages.stream(model=cfg model_api (default "claude-opus-5-5"), max_tokens=...,
   system=system, messages=[{"role":"user","content":[*image blocks, {"type":"text","text":prompt}]}],
   thinking={"type":"adaptive"}, output_config={"effort": effort, "format": {"type":"json_schema","schema": schema}},
   betas=["server-side-fallback-2026-07-01"], fallbacks="default")` → `stream.get_final_message()`.
  Images: base64 JPEG blocks `{"type":"image","source":{"type":"base64","media_type":"image/jpeg","data":...}}`.
* Check `stop_reason == "refusal"` **before** reading content → `RefusalError`. `max_tokens` stop → retry once with 2× max_tokens.
* Parse the first `text` block as JSON. Accumulate `usage` (input, output, cache) and estimate USD
  (Opus 5.5: $4/$20 per MTok; Sonnet 5.5: $2/$10).
* Errors: catch most-specific first (`AuthenticationError` → NotConfigured with a message for the user,
  `RateLimitError` → wait `retry-after` and retry, `APIStatusError` ≥500 → retry, `APIConnectionError` → retry, `BadRequestError` → EngineError).
* `check()`: tiny request (`max_tokens` 16, effort low) or `client.models.retrieve(model)`.

**`ClaudeCliEngine`** (Claude Code CLI with the user's Claude subscription; proven flags, CLI 2.1.330):
```
<claude.exe> -p --output-format json --json-schema <schema-json>
   --tools Read --no-session-persistence --safe-mode --strict-mcp-config
   --permission-prompts none --model <model_cli e.g. opus|sonnet> --effort <effort> --restricted
   --system-prompt <system> --add-dir <images_dir>
```
* Security: Read is the only tool and only inside the request folder. There is no
  `--allowedTools Read` (a bare allow rule approves Read of **every** path, so a prompt-injected
  subtitle could make the model read `settings.json` or any other file of the user); `--restricted`
  confines the file tools to the working directories (cwd + `--add-dir`) and ignores the user's own
  Claude Code settings; anything that would prompt is denied (`--permission-prompts none`). A CLI
  that answers "unknown option '--restricted'" (older versions) is run again without it, once per CLI.
* cwd = a fresh folder `ai/cli_<n>/` into which the request images are **copied** with short names
  (`img_01.jpg` ...). The prompt (sent on **stdin**, UTF‑8 — never as an argument; Windows command
  lines are limited) lists the image file names and tells Claude to open each one with the Read tool
  before answering.
* stdout is one JSON object: `{"type":"result","subtype":"success","is_error":bool,"result":str,
  "structured_output": {...}?, "total_cost_usd": float, "usage": {...}, "terminal_reason": str}`.
  Use `structured_output` when present, else parse the first `{...}` JSON object found in `result`.
  `is_error` with result containing "Not logged in" → `NotConfigured` (the message asks the user to
  sign in from Settings). Timeout per request 20 min.
* `check()`: run `<claude.exe> auth status` → JSON `{"loggedIn": bool, "authMethod": ...}`.
* Signing in (Settings → `POST /api/engine/login`) is started by `web/server.py`
  (`login_console_command`): `<claude> auth login` in a console window of its own, from an argument
  list (no `cmd /c start`).

**`MockEngine`** (`engine: "mock"`): canned answers given by the caller (`responses`), then — only when
it has a fixtures folder (`fixtures_dir`, else the setting `mock_dir`) — `<folder>/<tag>.json`, else a
minimal valid object generated from the schema. Used by the tests; the settings page shows it only
when the settings file already selects it (a demo mode).

Concurrency: callers use `concurrent.futures.ThreadPoolExecutor(max_workers=cfg parallel_requests)`
for the API engine and at most 2 for the CLI engine.

### 5.2 `ai/schemas.py`
JSON schemas (all objects `additionalProperties: false`, all fields `required`) + a small validator
`validate(obj, schema)` (types, required, enums, arrays) — stdlib only.

* `SUBTITLE_SCAN` → `{"findings":[{"start":"H:MM:SS.mmm","end":"H:MM:SS.mmm","category":enum,
   "severity":enum,"quote":str,"note_ar":str}]}`
* `SHEET_SCAN` → `{"findings":[{"first_label":"H:MM:SS.mmm","last_label":"H:MM:SS.mmm","category":enum,
   "severity":enum,"what_ar":str,"confidence":number,"needs_closer_look":bool}],
   "sheet_notes_ar": str}`
* `REFINE` → `{"is_unsuitable":bool,"category":enum,"severity":enum,"start_label":str,"end_label":str,
   "title_ar":str,"description_ar":str,"false_positive_reason_ar":str}`
* `TRANSLATE_BATCH` → `{"lines":[{"n":int,"text":str}]}` ; `GLOSSARY` → `{"terms":[{"source":str,"target":str}]}`
* `FAMILY_BATCH` → `{"lines":[{"n":int,"action":"keep|rewrite|drop","text":str}]}`

### 5.3 `ai/prompts.py`
System + user prompt builders. The reviewer persona: careful film content rater for a Gulf Arab
family. Unsuitable (non-violent): kissing (any), nudity / partial nudity of women, sexual activity
or implied sex, sexual innuendo, revealing clothing focus, sexual / crude / profane dialogue
(subtitle), implied sexual assault. Violence/gore are reported in their own group. FYI (not
removed by option 1): bare-chested men, female singing, alcohol, idol worship. Rules: use the
**burned-in timestamp labels** only (copy them exactly), do not guess times; a hug between men or
family members is not a kiss — say "needs_closer_look" when unsure; write the descriptions in the
report language (the interface language), neutrally and briefly; never output explicit wording.

### 5.4 `review/pipeline.py`
```python
run_review(movie_path, progress, cfg=None, engine=None) -> report dict   # all stages, resumable
estimate_cost(probe, kf_count, sheets_count, cues_count, cfg) -> dict      # tokens & USD (API) for the UI
```
Stages (each cached in the job folder):
1. `probe` → `probe.json`
2. `subs` → extract text subtitle tracks (subs/tracks.py) **and** the external subtitle files next to
   the movie (`subs/sidecar.prepare_sidecars(movie, job/"subs")`, §11); choose the **review subtitle**
   (`choose_review_source`) with `sidecar.rank_sources(probe, extracted, sidecars, "review")[0]` (English SDH > English > any;
   embedded and external together). Record the choice (id, label) in the report summary.
   No text subtitle at all (or PGS-only) → skip the subtitle pass and warn in the report.
3. `keyframes` → frames.extract_keyframes
4. `sheets` → frames.build_sheets
5. `subtitle_scan` → chunks of ~350 cues (`H:MM:SS.mmm text` lines) → SUBTITLE_SCAN
6. `sheet_scan` → batches of 3 sheets per request (+ the subtitle lines of that time range as context)
   → SHEET_SCAN. Parallel per `parallel_requests`.
7. `candidates` → map labels → seconds, merge overlapping candidates per group (≤ 3 s gap)
8. `refine` → for every non-violence candidate (and violence candidates when `cfg["review_violence"]`):
   dense_row over [start-4, end+4] (split into ≤ 60 s windows) + zoom_frames at ≤ 6 points →
   REFINE; drop false positives; set precise start/end (labels → seconds)
9. `report` → merge_items, ids I01.., thumbs (nearest keyframes), save report.json + report.html

Failure policy: a sheet whose request is refused or fails 3× is recorded as **unreviewed**
(listed in the report's summary so the user knows), never silently skipped.

---

## 6. Subtitles — `subs/srt.py`, `subs/tracks.py`, `subs/retime.py`

```python
# srt.py
Cue = (start: float, end: float, text: str)   # NamedTuple
read_srt(path) -> list[Cue] ; write_srt(path, cues, rtl=False) ; parse_srt_text(str) -> list[Cue]
strip_tags(text) ; wrap_lines(text, max_chars=42) ; cps(cue)
# tracks.py
list_text_tracks(probe) / extract_tracks(movie, probe, out_dir, progress) -> dict[index -> Path]
    # text → .srt (ass/ssa kept as .ass too), pgs → .sup ; one ffmpeg pass with many -map outputs
extract_attachments(movie, probe, out_dir) -> list[dict]     # -dump_attachment, cover via -map 0:<i> -c copy
read_ass_events(path) / write_ass_with_events(src, dst, events)
# which text track is used for the review / translation: sidecar.rank_sources (§11), embedded and external together
# retime.py   (segments as produced by edit/cutter.build_plan — see §7)
retime_srt(segs, src, dst, text_fixes=None) -> stats ; retime_ass(segs, src, dst) -> stats
retime_sup(segs, src, dst) -> stats ; retime_chapters(segs, chapters, total) -> list
locate(segs, t) ; mapped(segs, i, t) ; seg_end_mapped(segs, i)
```
* Retiming rules (proven): a cue that starts inside a removed range is kept only if its kept tail
  is ≥ max(1.0 s, 60 % of its duration); a cue that starts in a kept part is clipped at the end of
  that part; a clipped cue whose removed share is > 35 % is **dropped** (its text likely contains
  removed speech); cues shorter than 0.30 s after clipping are dropped; overlaps fixed.
* PGS (`.sup`): parse PG segments, group display sets by END (0x80); drop display sets that
  straddle a cut (shown when their segment is cut away), drop sets inside removed ranges, keep
  epoch handling, retime by shifting PTS/DTS (90 kHz).
* Chapters: map each chapter start; starts inside removed ranges move to the next kept segment
  start; drop chapters within 5 s of the previous one.

---

## 7. Lossless editing — `edit/cutplan.py`, `edit/cutter.py`, `edit/verify.py`

### 7.1 `cutplan.py`
```python
build_removals(movie, probe, items, progress, pad_before=0.0, pad_after=0.0) -> list[dict]
   # [{"label","item_ids","V": float, "R": float|None, "v_kind","r_kind","notes"}]
```
Inputs are report items (start/end = scene boundaries from the AI). Merge items closer than 2 s.
For each interval [s, e]:
* **V (first removed frame)**: look for a scene change (detect.scene_changes) in [s−1.5, s] (a shot
  change at most 0.6 frame after s still counts: labels are rounded to the ms); prefer the one
  closest to s. Else a speech pause around/before s, else the frame shown at s. **V is never after
  the item start** (a later V kept the first word of a flagged line).
  `V = 0` allowed (removal from the start).
* **R (first kept frame — must be a keyframe)**: candidates = keyframes in [e, e+4] (nal.keyframes);
  prefer an IDR keyframe that coincides with a scene change; else the first keyframe ≥ e whose
  time is inside a speech gap (or ≥ 0.2 s before the next speech onset); else first keyframe ≥ e.
  **H.264: only IDR keyframes** of the window are used when there is one (a non-IDR open-GOP resume
  point carries decoder state across the cut). `R = None` when the removal reaches the end (≥ duration − 1).
* Never V > s + 0.6 frame or R < e: build_removals raises (not an assert). A removal that carries
  report items is never dropped silently; make_cut reports per-item **coverage** (`coverage` /
  `uncovered`, a warning for the user, verification not ok when an item stays in the copy).
* Sources the concat demuxer cannot cut exactly (MPEG-TS/M2TS, AVI with Xvid/DivX) are first copied
  losslessly to a temporary MKV (`cutter.source_support` / `remux_source`); H.264/HEVC in AVI is
  refused before any work. A few audio-decoder messages right at a splice (HE-AAC SBR resync) are
  reported as a possible short click (`audio_notes`), not as a broken splice.
* Each removal records `v_kind` / `r_kind` (`scene_cut`, `pause`, `keyframe`) for the UI.

### 7.2 `cutter.py`
```python
resolve(movie, probe, removals) -> list[dict]     # adds outp, re_pts, re_delta, re_type, extra_pos (drop list)
build_plan(resolved, duration) -> list[seg]       # seg: inp, outp, vis_end, in_delta, in_type, S, D
make_cut(movie, probe, report_items, out_path, progress, *, removals=None, subtitle_jobs=None,
         new_subs=None, external_subs=None, title=None) -> dict
         # end-to-end: plan → ffconcat → retime subs → mux → patch → verify
```
Subtitle inputs of `make_cut` (all in the **SOURCE timeline**; make_cut retimes every one of them):
* `new_subs`: ordered list of `{path (.srt), language (ISO 639-2, e.g. "ara"), title, default: bool}` —
  subtitles produced by the program (translation, family-cleaned copy). They are muxed **first**;
  the entry with `default=True` gets the default disposition and every other subtitle track loses it.
* `external_subs`: the normalised sidecar dicts of §11 (`srt`, optional `ass`, `language`, `title`,
  `forced`, `hearing_impaired`) that the user keeps — retimed (ASS kept as ASS when `ass` is set) and
  muxed after `new_subs`, before the embedded tracks.
* Embedded tracks follow in their original order (text → SRT/ASS, PGS → SUP, as above).
* make_cut also writes a **retimed** SRT copy of every `new_subs` entry next to the output movie:
  `<out_stem>.<lang2>.srt` (`lang2` = ISO 639-1, e.g. `ar`; add `.2`, `.3` … when taken), RTL lines with
  `util.rle_lines`, and lists them in `result["sidecar_files"]`. Callers must **never** write a
  source-timeline subtitle next to the output (it would be out of sync after the cuts).
* Default output name (chosen by the caller, app.py): `<source_stem>.Family.mkv` in the output folder
  (`.Family.2.mkv`, … when taken). It never overwrites anything.
Rules (each one proven by hand before it was implemented):
* **Early outpoint**: `m = min(dts of packets with pts ≥ V−0.0005)`, `outp = m − 0.0005`.
* **Late video concat**: the video input uses its own ffconcat with `outpoint = V + 0.25`; the audio
  input uses the early outpoint. Both use the same `duration` per segment
  `D = outp − inp + (next_in_delta + 0.002)` so timelines stay locked.
  (Reason: audio is laced in blocks stored before the last video frames; the concat demuxer ends a
  file when *any* stream reaches the outpoint, so a single concat drops the last video frames.)
* **Drop list**: video packets with `m ≤ dts < V+0.25` (the removed part) and, when R is a CRA /
  non-IDR keyframe, its leading pictures (`pts < R` and `dts > dts_R`). Group consecutive positions
  (no other video packet in between) into ranges and drop them with chained bitstream filters
  `noise=drop=between(pos\,A\,B)+...` (≤ 12 ranges per filter, chain with `,`).
* Mux: `ffmpeg -copyts -f concat -safe 0 -i video.ffconcat -copyts -f concat -safe 0 -i audio.ffconcat
  [-i newsub.srt] [-i retimed subs...] -i chapters.ffmeta -map 0:v:0 -map 1:a:<k>... -map <subs>...
  -map_metadata <meta> -map_chapters <meta> -c copy -bsf:v <drop chain> <metadata & dispositions>
  -attach <files> -max_muxing_queue_size 100000 OUT.mkv` (MKV output always).
  Copy each track's language/title/default/forced/hearing_impaired; the new subtitle track goes
  first with `default`. ffconcat paths: escape `'` as `'\''`.
* After mux: `nal.patch_cra_to_bla` at every segment start whose `in_type` is CRA (HEVC only), using
  the global shift `first_key_pts(out) − first_key_pts(src)`.
* Disk-space check before muxing (kept fraction × source size + 2 GB).
* Removal at the start (first segment begins at R) and at the end (last segment ends at V, R=None)
  must work. Multiple video streams: keep only the main one. Data streams are dropped.
* Concat file `inpoint` for the first segment is omitted; the last segment has no `outpoint`.

### 7.3 `verify.py`
```python
verify(movie, out_path, plan, resolved) -> dict   # per splice: resume_ok, end_ok, leaked_frames, hold_s ; decode_errors
splice_sheet(out_path, probe, plan, shift, out_jpg) -> Path    # 12 frames/row around every splice
```
Compares the video packets around every splice with the source packets (as the prototype verifier
did), plus a decode test (`ffmpeg -v error -ss S-2.5 -t 5 -i OUT -map 0:v:0 -map 0:a:0 -f null -`)
around each splice (ignore "PPS changed" lines).

---

## 8. Translation & family-safe subtitles

### 8.1 `subs/translate.py`
```python
translate_srt(src_cues, target_lang, engine, progress, job_dir, *, family_safe=True,
              cut_items=None) -> list[Cue]
```
* Batches of 100–120 cues, `n|text` lines (multi-line cues joined with ` / `), JSON schema
  TRANSLATE_BATCH; previous batch's last 5 source+target lines are given as context.
* First build a **glossary** of names/places from the whole subtitle (GLOSSARY) and pass it to every
  batch for consistent spelling.
* Professional subtitle rules in the prompt: natural target language (for Arabic: فصحى), ≤ 2 lines,
  ≤ 42 chars per line where possible, keep `<i>` tags, keep dialogue dashes, numbers localized
  sensibly, no explanations. `family_safe=True`: never render profanity or sexual wording; soften
  (e.g. "سارق العرش" instead of a word sharing the root of rape).
* Cues entirely inside removed items (`cut_items`) are not translated (saves cost).
* Output lines for RTL languages get `util.rle_lines()`. Resumable per batch (ai/translate_NNN.json).

### 8.2 `subs/family.py`
```python
family_clean(cues, lang, engine, progress, job_dir) -> (cues, changes)   # changes: [{"n","before","after","action"}]
```
Pre-filter with a keyword/regex list per language (English + Arabic profanity / sexual words) to
find suspect cues; send only suspect cues (+1 neighbour each side for context) to the AI with
FAMILY_BATCH; apply keep/rewrite/drop. Without an engine (offline) fall back to masking words with
`…`. Changes are listed in the UI.

---

## 9. Program window and UI — `desktop.py`, `web/server.py`, `web/static/*`, `app.py`, `__main__.py`, `run.bat`

* `FamilyFilm.exe` and `python -m familyfilter [movie]` both run `desktop.main`: the program's own window
  (Microsoft Edge WebView2 through pywebview; docs/I18N.md §5). There is no browser mode: when the window
  cannot open (pywebview or WebView2 missing) the program says so in a message box and stops. `--desktop`
  is still accepted (older shortcuts pass it) and changes nothing.
* The window starts the local server (`web/server.py`, `ThreadingHTTPServer` via `server.make_server`) in a
  background thread on `127.0.0.1:8766` (`desktop.DESKTOP_PORT`; the next free port when it is busy) and
  opens the page with the run's API token. Static files come from `web/static`. File and folder dialogs
  are native dialogs of the window (`POST /api/browse`, `server.DIALOG_PROVIDER`). The JSON API and its
  protections (host and origin checks, the per-run token) are listed in the module docstring of
  `web/server.py`.
* Background jobs (`app.py`): one thread each; `util.Progress` objects in a registry; the page polls
  `/api/job/<id>` every second.
* UI (one page, no external resources, works offline; left-to-right or right-to-left with the language;
  docs/I18N.md §6), in five steps:
  1. **Movie**: drop zone or file dialog → movie card (duration, resolution, HDR/DV, audio and subtitle
     tracks, subtitle files found next to the movie).
  2. **Review**: engine status, cost estimate (API), start → stage list, progress and log; resumable.
  3. **Report**: one table per group (inappropriate / language / violence / for information):
     checkbox, thumbnail, start, end, duration, description, severity. Quick buttons select all
     inappropriate scenes (option 1 = inappropriate + language) or all violence (option 2), or clear the
     selection; manual ticks = option 5. The printable report opens in a second program window.
  4. **Subtitles**: the source = `sidecar.rank_sources(probe, extracted, sidecars, "main")` (embedded text
     tracks and external files found next to the movie, best first, labels `label_ar`) or a subtitle file
     the user picks (`sidecar.normalize(info, job/"subs", n)` with `info = {"path", "name", "format",
     "language": guess}`); target language (default Modern Standard Arabic) → option 3; a family-friendly
     translation, or only cleaning the current subtitles (option 4).
  5. **New copy**: summary (scenes, removed time, subtitles) → start → progress → result card (path,
     size, new duration, verification per splice, open the folder).

  The settings (engine; API key, stored encrypted for this Windows user; model; Claude Code path and
  sign-in; ffmpeg; output folder; parallel requests) and the requirements card (docs/I18N.md §4) open
  from the gear button of the title bar; the language menu is next to it.
* `run.bat` (running from source): `chcp 65001`; creates `.venv` on the first run (`py -3 -m venv`),
  requires Python ≥ 3.12, installs `requirements.txt` when `anthropic` or `pywebview` is missing, then
  starts `.venv\Scripts\pythonw.exe -m familyfilter --desktop`. Without pywebview it prints a note and
  stops (there is no browser fallback).
* `README.md` (English, then Arabic): install, first run, getting an API key / signing in with the
  subscription, costs, what each option does, limits (image-only subtitles need an external SRT for
  translation, output is MKV).

---

## 10. Testing

* `tests/make_test_media.py` creates small synthetic media in a temp folder (H.264 + AAC + SRT + chapters,
  scene changes every few seconds, HEVC sample too) — used by unit tests.
* Real-data fixtures (not in repo, READ-ONLY): see §12.
* Each area has its own `tests/test_<area>.py` (`unittest`). From the program root, one module:
  `.venv\Scripts\python -m unittest tests.test_<area> -v`; all: `.venv\Scripts\python -m unittest discover -s tests -t .`
* The suite runs in Arabic (`tests.TEST_LANG`; the environment variable `FF_TEST_LANG` names another
  language). A test that needs another language restores `tests.TEST_LANG` afterwards (docs/I18N.md §2).
* **Test isolation (mandatory):** tests must never touch the user's real settings or job folders.
  Before importing anything that reads settings, point `APPDATA` and `LOCALAPPDATA` at a temporary
  folder (`os.environ[...] = tmp` in `setUpModule`, restored in `tearDownModule`) — `config` reads
  them at call time — and call `config.tools(refresh=True)` afterwards only if needed (ffmpeg is found
  through WinGet under the real LOCALAPPDATA, so resolve `config.tools()` BEFORE switching, or set
  `ffmpeg_dir` in the temporary settings). Every output file (cut movies, SRT copies) goes to a temp
  or scratch folder — **never next to a real test movie**.

---

## 11. External ("sidecar") subtitles — `subs/sidecar.py` (tested by tests/test_sidecar.py)

Many releases have no embedded text subtitles but a file next to the movie (`Movie.srt`,
`Movie.en.srt`, `Movie.ara.forced.srt`, `Subs/2_English.srt`, …), often not UTF-8 (Arabic files are
frequently Windows-1256). They must be used exactly like embedded text tracks: for the review, as a
translation source, for family cleaning, and kept (retimed) in the new copy.

```python
find_sidecars(movie_path) -> list[dict]
    # {path, name, format: srt|ass|ssa|vtt, exact, language (ISO 639-2/B or "und"), language_from,
    #  hearing_impaired, forced, default, encoding, cues} — exact name first, then English
prepare_sidecars(movie_path, out_dir) -> list[dict]     # find + normalize all → out_dir/ext_NN.srt (+.ass), sidecars.json
normalize(info, out_dir, n) -> dict                     # adds srt, ass|None, title, kind="external", id="xNN", label_ar
text_sources(probe, extracted, sidecars) -> list[dict]  # uniform: {id ("s<index>"|"xNN"), kind, index, path (.srt),
                                                        #  ass, language, title, forced, hearing_impaired, cues, label_ar}
rank_sources(probe, extracted, sidecars, purpose="review"|"main") -> list[dict]   # best first
norm_lang(code) -> "eng"/"ara"/…/"und" ; lang_info(code) -> {code3, code2, name_en, name_ar} ; is_english(code)
decode_bytes(raw) -> (text, encoding) ; guess_language(text) ; looks_sdh(cue_texts) ; label_ar(src)
```
* A sidecar belongs to the movie when its name starts with the movie's stem (+ separator) or when the
  movie is the only video in its folder; files that match a longer video stem in the same folder
  (e.g. our own output `<stem>.Family.mkv` + `<stem>.Family.ar.srt`) are NOT the movie's sidecars.
* `extracted` (from tracks.extract_tracks) may map an index to a Path/str or to a dict with `srt`/`ass`;
  `text_sources` accepts both.
* Consumers: review pipeline (§5.4 stage 2), web/app (§9: movie card shows the sidecars; source
  dropdown; `keep_original_subs` → pass the normalised sidecars as `external_subs` to make_cut),
  translate/family (cues come from the source's `path`, always UTF-8).

---

## 12. Real test files (READ-ONLY — never write next to them)

Most tests make their own small synthetic media (§10). A few integration tests also use two real files
that are never part of the repository: a short 4K HEVC Dolby Vision / HDR10 excerpt with many audio and
subtitle tracks (`FAMILYFILTER_TEST_MP4`, default `tests/media/hdr_dv_excerpt.mp4`) and a full-length
H.264 movie with an English sidecar SRT (`FF_LONG_MOVIE`, default `tests/media/long_movie.mp4`);
`tests/media` is ignored by git. `tests/__init__.py` finds them, and every test that needs one is skipped
when it is missing (`skipUnless(path.is_file())`). Such a test only reads the file, writes every output
into a temporary folder and stays within a few minutes.
