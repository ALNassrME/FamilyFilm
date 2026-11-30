<div align="center">

<img src="familyfilter/web/static/logo.png" width="128" alt="Family Film logo">

# Family Film · فلم&nbsp;عائلي

**Watch movies together, worry-free.**<br>
A Windows program that reviews a movie with Claude AI, shows a clear report of the scenes that may not
suit your family, and makes a new copy without them — with no loss of quality.

**Needs your own paid Claude access:** an Anthropic API key (pay per use; reviewing a long movie is estimated
at about 3 to 6 US dollars — see [What it costs](#what-it-costs)) or a Claude Pro / Max plan.

[![Download](https://img.shields.io/github/v/release/ALNassrME/FamilyFilm?label=Download&color=0a9c94)](https://github.com/ALNassrME/FamilyFilm/releases/latest)
![Windows 10 / 11](https://img.shields.io/badge/Windows-10%20%7C%2011%20(64--bit)-0b7a72)
![25 languages](https://img.shields.io/badge/languages-25-065f5a)
[![License: MIT](https://img.shields.io/badge/license-MIT-2bb3a3)](LICENSE)
[![Support on Ko-fi](https://img.shields.io/badge/Ko--fi-support%20the%20developer-ff5e5b?logo=kofi&logoColor=white)](https://ko-fi.com/alnassrme)

**[English](#english)** · **[العربية](#arabic)**

<img src="docs/images/en-report.png" width="900" alt="The report of Family Film: scenes with pictures, times, severity and a description">

</div>

---

<a name="english"></a>

## English

- [What it does](#what-it-does)
- [Download and start](#download-and-start)
- [How to use it — five steps](#how-to-use-it--five-steps)
- [The AI engine: Claude](#the-ai-engine-claude)
- [What it costs](#what-it-costs)
- [Privacy and safety](#privacy-and-safety)
- [Requirements](#requirements)
- [Good to know](#good-to-know)
- [Questions](#questions)
- [Troubleshooting](#troubleshooting)
- [Build from source](#build-from-source)
- [Support the developer](#support)
- [License and credits](#license-and-credits)

### What it does

1. **Reviews the whole movie with Claude** (Anthropic's AI): Claude looks at pictures of the scenes and reads
   the subtitles.
2. **Writes a report** of what may not suit the family — inappropriate scenes, bad language, violence, and
   notes "for your information" — each with a picture, the start and end time (to about the second), the
   severity and a short description. The report is written in the language of the program.
3. **Makes a new copy of the movie** without the scenes you choose. The picture and sound are copied as they
   are (**lossless**: 4K, HDR10, Dolby Vision and every audio track stay as they were). The original file is
   **never changed**.
4. **Subtitles (optional):** translates the main subtitle into another language (Modern Standard Arabic by
   default), or only cleans the existing subtitle of bad words — the new subtitle becomes the first track of
   the copy and is also saved as an SRT file.

The five options:

| # | Option | Where |
|---|---|---|
| 1 | Remove every **inappropriate** scene (kissing, nudity, sexual content and innuendo, immodest clothing) and **bad language** | Report → *Select all inappropriate* |
| 2 | Remove every **violent** scene (violence and gore) | Report → *Select all violence* |
| 3 | **Translate** the main subtitle into any language, family-friendly | Subtitles → *Translate into another language* |
| 4 | **Family-friendly subtitles**: clean the current subtitle without translating | Subtitles → *Clean the current subtitles only* |
| 5 | Remove **particular scenes**: tick exactly the scenes you want removed (can be combined with 1 and 2) | Report → the tick boxes |

- **One file:** `FamilyFilm.exe` — no installation, no Python, no browser.
- **25 interface languages** (English by default; Arabic, Urdu and Persian right-to-left).
- Its own window with its own title bar. The window never scrolls as a whole: the title bar, the steps and
  Back / Next stay in place, and only the content of a long step scrolls inside its panel.
- Small round **“!”** buttons next to the main words explain everything when you need it.

### Download and start

1. Download **`FamilyFilm.exe`** from the
   [latest release](https://github.com/ALNassrME/FamilyFilm/releases/latest) (or directly:
   [FamilyFilm.exe](https://github.com/ALNassrME/FamilyFilm/releases/latest/download/FamilyFilm.exe)).
   *Optional:* to check the file, run `Get-FileHash .\FamilyFilm.exe -Algorithm SHA256` in PowerShell in its
   folder and compare the result with the SHA-256 in the release notes.
2. Double-click it. The program is not signed with a code-signing certificate, so Windows SmartScreen may
   say *“Windows protected your PC”*: choose **More info → Run anyway**.
3. On the first start the program downloads **ffmpeg** (the tool that cuts the movie) by itself — once —
   and checks it against its published SHA-256 checksum. If **Microsoft Edge WebView2** is missing
   (Windows 11 already has it), the program asks once and installs it with Microsoft's own installer.
4. Choose your language from the **globe menu** at the top.

<img src="docs/images/en-languages.png" width="760" alt="The language menu with 25 languages">

**New versions:** the program does not check for updates by itself. To be told when a new version comes out,
click **Watch → Custom → Releases → Apply** at the top of the
[project page on GitHub](https://github.com/ALNassrME/FamilyFilm) (needs a GitHub account), or now and then
open **Project page** on the *Family Film* card at the bottom of **Settings**.

### How to use it — five steps

**1 · Movie** — drop a movie on the window or choose the file (MKV, MP4 and MOV work directly). The movie
card shows the length, the picture, the audio and the subtitle tracks, and any subtitle files next to the
movie.

<img src="docs/images/en-movie.png" width="760" alt="Step 1: the movie card">

**2 · Review** — check the engine and the estimated cost, then start. You see the stages, a progress ring
and the log. You can cancel at any time; the review continues later from where it stopped, without paying
twice for what is already done.

**3 · Report** — one table per group: *Inappropriate*, *Language and talk*, *Violence* and *For your
information*. Every scene has pictures, the start and end time, the duration, the severity and a description.
Tick what you want removed, or use *Select all inappropriate* / *Select all violence*. *Open for printing*
gives a page you can print or save as PDF.

**4 · Subtitles (optional)** — choose the subtitle source, then translate it (and make it family-friendly),
or only clean it.

**5 · New copy** — check the summary and the save folder, then press *Create the copy*. The copy is saved
as `Movie name.Family.mkv` next to the movie (or in the folder you choose); an existing file is never
overwritten. Afterwards every cut point is checked, frame by frame, and the result is shown.

<img src="docs/images/en-result.png" width="760" alt="Step 5: the family copy is ready, with the check of every cut point">

> The screenshots show the trailer of the open movie *Sintel* with an example report made for these
> pictures (in demo mode, without Claude). See [License and credits](#license-and-credits).

### The AI engine: Claude

Choose the engine in **Settings** (the gear):

<img src="docs/images/en-settings.png" width="520" alt="Settings: the AI engine">

**Option 1 — Claude API key** (pay per use)

1. Create an account at <https://platform.claude.com> and add credit under **Billing**.
2. Under **API Keys** create a key (it starts with `sk-ant-`).
3. In the program: **Settings → Claude API (key)** → paste the key → **Save settings** → **Check connection**.

The key is stored encrypted for your Windows account (Windows DPAPI), is shown only masked, and is sent only
to Anthropic.

**Option 2 — Claude subscription through Claude Code** (your Pro or Max plan)

1. In **Settings** choose **Claude subscription via Claude Code**. Claude Code is found automatically (also
   the copy inside the Claude desktop app); if it is missing, press **Install Claude Code** right there (it is
   also offered under **Settings → Requirements**) — it uses Anthropic's official installer.
2. Press **Sign in** and finish the sign-in in your browser — the status changes to *signed in* by itself.

**Model:** *Claude Opus 5.5* (default, the most accurate) or *Claude Sonnet 5.5* (faster, about half the
cost).

### What it costs

- **Claude API:** before every review the program shows an **estimate**. As a rough guide, reviewing a
  long movie (2–3 hours) with Opus 5.5 is estimated at **about 3 to 6 US dollars** (about half with Sonnet
  5.5), and translating the subtitles of a long movie at about 1.5 to 3 dollars with Opus 5.5 (about half with
  Sonnet 5.5). These are estimates from the program's formulas; the amount you actually pay is on your
  Anthropic bill.
- **Claude subscription:** no extra charge — the work counts against your plan's usage limits. If you reach
  the limit, the review stops with a clear message and you can continue later.
- Finished parts are saved: a review that is stopped resumes later without paying twice — as long as the
  model and the program's language stay the same (the language is part of every request to Claude).

### Privacy and safety

- **What is sent to Claude:** small pictures of the scenes (contact sheets of thumbnails and a few close-up
  frames), the subtitle text with its times, and the movie's title. With the Claude subscription (Claude Code)
  each request also names the local path of its picture files (for example
  `C:\Users\<you>\AppData\Local\FamilyFilm\jobs\…\img_01.jpg`, which includes your Windows user name).
  **The movie file and its sound are never sent.** Speech pauses and shot changes are measured on your
  computer.
- **Everything else stays on your computer.** No telemetry, no update check. The program's window talks only
  to a local server on `127.0.0.1` that needs a new secret key every run, so other programs, web pages and
  other Windows users cannot use it.
- **Downloads are checked:** ffmpeg by its published SHA-256 checksum; WebView2 with Microsoft's official
  installer, which runs only when it carries Microsoft's signature; Claude Code with Anthropic's official install
  script (`claude.ai/install.ps1`), after which the program checks that the new `claude.exe` carries Anthropic's
  signature (a Claude Code you installed or chose yourself is used as it is).
- **Where things are saved:** settings in `%APPDATA%\FamilyFilm`, work files (thumbnails, reports, logs) in
  `%LOCALAPPDATA%\FamilyFilm\jobs`, downloaded tools in `%LOCALAPPDATA%\FamilyFilm\tools`. You can delete
  them whenever you like.
- **Found a security problem?** Please report it privately, as [SECURITY.md](.github/SECURITY.md) describes,
  not in a public issue.

### Requirements

| Requirement | Notes |
|---|---|
| Windows 10 or 11, 64-bit | — |
| Microsoft Edge WebView2 Runtime | Part of Windows 11; installed on request when missing. |
| ffmpeg 7 or newer | Downloaded by the program itself on the first start. |
| Claude account | A **Claude API key**, or a **Claude Pro / Max subscription** with Claude Code. |
| Internet | For the review and the translation, and for the first download of ffmpeg. |
| Free disk space | About the part of the movie you keep, plus 2 GB (TS / M2TS / AVI files need room for one more temporary copy). |

### Good to know

- **Version 1.0.0 is the first public release.** Cutting, subtitles and the whole interface are covered by
  600+ automated tests; the AI review is tested with a simulated AI and was tried by the developer on
  full-length movies with Claude. AI can be wrong — **check the report** before you make the copy (the
  pictures and descriptions help).
- **The result is always an MKV file.** It plays in VLC, MPC, Plex, Kodi and on most modern TVs.
- **Cut points move slightly:** to a shot change or a pause in the speech before a scene and to a keyframe
  after it, so a little before or after a scene may be removed too. After making the copy the program checks
  that every chosen scene is really gone — if not, the result card turns red and names the scene.
- **Picture subtitles** (PGS on Blu-ray, VobSub) cannot be read as text, so they cannot be translated,
  cleaned or used for the review of the dialogue: put an **SRT** file with the same name next to the movie.
  The PGS subtitles themselves stay in the copy, re-timed; VobSub (DVD) picture subtitles cannot be re-timed
  and are left out of a copy from which scenes are removed (the program shows a note).
- **TS / M2TS / AVI** files are first copied losslessly into a temporary MKV; H.264 or HEVC inside AVI is
  refused (convert it to MKV first, without re-encoding, e.g. with MKVToolNix).
- A review belongs to that exact file: a moved, converted or changed file is reviewed again.

### Questions

- **Does it remove music?** No. It looks for inappropriate scenes, bad language and violence; the music
  stays.
- **Does it work on a phone or a Mac?** No, only on Windows 10 / 11 (64-bit). The copy it makes plays almost
  anywhere.
- **Is it always right?** No. AI can miss a scene or mark one that is fine, so look at the report and its
  pictures before you watch with children.
- **Does it work in my country?** Wherever Claude is available: see Anthropic's
  [supported countries and regions](https://www.anthropic.com/legal/supported-regions).
- **Can I share the new copy?** Family Film is meant for watching movies you are allowed to watch, at home with
  your family. It does not remove copy protection (DRM) and does not download movies. Keep the copies for your
  family, and follow the law where you live.
- **Is it made by Anthropic?** No. Family Film is an independent open-source project. It uses Claude, but it is
  not affiliated with or endorsed by Anthropic.

### Troubleshooting

| Problem | What to do |
|---|---|
| ffmpeg could not be downloaded | Check the internet connection, then press *Try again* (or *Settings → Requirements → Download and set up*). Or install ffmpeg 7+ yourself (`winget install Gyan.FFmpeg`) and choose its folder in Settings. |
| The window does not open | A message says why. Install *Microsoft Edge WebView2 Runtime* from Microsoft's website, then start the program again. From source, start it with `.\run.bat`: it installs missing libraries by itself (there is no browser mode). |
| “The Claude API key is invalid or has expired” | Copy the key again from platform.claude.com and make sure there is credit. |
| “You are not signed in to Claude Code” | *Settings* → **Sign in**. |
| “The usage limit of the Claude subscription has been reached” | Wait until your plan's limit renews, then continue the review. |
| Something else | The log is `%APPDATA%\FamilyFilm\familyfilter.log`; each job also has a detailed log inside the program. To report a bug, use the [bug-report form](https://github.com/ALNassrME/FamilyFilm/issues/new/choose); the log contains your user name and movie paths, so remove them before you paste it. |

### Build from source

```powershell
git clone https://github.com/ALNassrME/FamilyFilm.git
cd FamilyFilm
py -3 -m venv .venv
.venv\Scripts\python -m pip install -r requirements-build.txt
.venv\Scripts\pythonw -m familyfilter                    # run from source, in its own window (or .\run.bat)
.\build_exe.bat                                          # builds dist\FamilyFilm.exe (one file)
.venv\Scripts\python -m unittest discover -s tests -t .  # the tests
```

- Python 3.12 or newer, 64-bit (developed and tested only with CPython 3.15). Libraries: `anthropic`,
  `pywebview`; `pyinstaller` for the build.
- There is no browser mode: `python -m familyfilter` always opens the program's own window (the old `--desktop`
  option is still accepted and changes nothing). Without pywebview it says so in a message box and stops
  (`run.bat` installs the libraries by itself); without WebView2 it offers to install it.
- Interface texts live in `familyfilter/i18n_src/*.json` (English and Arabic) and
  `familyfilter/web/static/i18n/<code>.json` (the other 23 languages); run `tools\i18n_build.py` after a change.
- The design is described in [docs/DESIGN.md](docs/DESIGN.md) (engine) and [docs/I18N.md](docs/I18N.md)
  (interface, languages, window).
- A few long tests use real movies, which are never part of the repository: put them in `tests/media` or point
  `FAMILYFILTER_TEST_MP4` / `FF_LONG_MOVIE` at them (see `tests/__init__.py`); without them those tests are
  skipped.
- Contributions are welcome: please read [CONTRIBUTING.md](CONTRIBUTING.md) first.

<a name="support"></a>

### Support the developer

Family Film itself is free; Claude usage is paid to Anthropic (API key) or comes from your Pro / Max plan.
If it helps your family, a **⭐ star** at the top of this page helps other families find it, and you can buy
the developer a coffee:

<a href="https://ko-fi.com/alnassrme"><img src="https://ko-fi.com/img/githubbutton_sm.svg" alt="Support ALNassrME on Ko-fi"></a>

The **♡** button in the program's title bar and **Support the developer** at the bottom of the window open the
same page.

### License and credits

- **Family Film** is developed by **ALNassrME** and released under the [MIT License](LICENSE).
- `FamilyFilm.exe` also contains third-party software (Python, pywebview, the Anthropic SDK and the libraries
  they use), each under its own license: see [THIRD-PARTY-NOTICES.txt](THIRD-PARTY-NOTICES.txt).
- The screenshots show the trailer of **Sintel** — © copyright Blender Foundation | [durian.blender.org](https://durian.blender.org),
  licensed under [Creative Commons Attribution 3.0](https://creativecommons.org/licenses/by/3.0/)
  (re-encoded for the screenshots). The report in them is an example made for the pictures.
- The program uses [Claude](https://www.anthropic.com/claude) by Anthropic, [pywebview](https://pywebview.flowrl.com),
  [Microsoft Edge WebView2](https://developer.microsoft.com/microsoft-edge/webview2/) and
  [FFmpeg](https://ffmpeg.org) (downloaded separately on first start; not part of this repository), and is built
  with [PyInstaller](https://pyinstaller.org).

---

<a name="arabic"></a>

<div dir="rtl">

## العربية

**يحتاج البرنامج إلى حساب Claude مدفوع خاص بك:** مفتاح Claude API من Anthropic (الدفع حسب الاستخدام، وتُقدَّر
مراجعة الفلم الطويل بنحو 3 إلى 6 دولارات — راجع [التكلفة](#التكلفة))، أو اشتراك Claude Pro / Max.

<img src="docs/images/ar-report.png" width="900" alt="تقرير فلم عائلي: المشاهد مع صورها وأوقاتها وشدتها ووصفها">

- [ماذا يفعل البرنامج](#ماذا-يفعل-البرنامج)
- [التنزيل والتشغيل](#التنزيل-والتشغيل)
- [طريقة الاستخدام — خمس خطوات](#طريقة-الاستخدام--خمس-خطوات)
- [محرك الذكاء الاصطناعي: Claude](#محرك-الذكاء-الاصطناعي-claude)
- [التكلفة](#التكلفة)
- [الخصوصية والأمان](#الخصوصية-والأمان)
- [المتطلبات](#المتطلبات)
- [معلومات مهمة](#معلومات-مهمة)
- [أسئلة شائعة](#أسئلة-شائعة)
- [حل المشكلات](#حل-المشكلات)
- [البناء من المصدر](#البناء-من-المصدر)
- [ادعم المطوّر](#ادعم-المطوّر)
- [الترخيص والشكر](#الترخيص-والشكر)

### ماذا يفعل البرنامج

1. **يراجع الفلم كاملًا بمساعدة Claude** (الذكاء الاصطناعي من Anthropic): يشاهد صور المشاهد ويقرأ الترجمة.
2. **يكتب تقريرًا** بما قد لا يناسب العائلة — المشاهد غير اللائقة، والألفاظ، والعنف، وملاحظات «للعلم» — لكل مشهد
   صورة ووقت البداية والنهاية (بدقة الثانية تقريبًا) والشدة ووصف قصير. ويُكتب التقرير بلغة البرنامج.
3. **ينشئ نسخة جديدة من الفلم** بدون المشاهد التي تختارها. تُنسخ الصورة والصوت كما هما (**بلا أي فقد في الجودة**:
   تبقى 4K وHDR10 وDolby Vision وكل مسارات الصوت كما كانت). والملف الأصلي **لا يُعدَّل أبدًا**.
4. **الترجمة (اختيارية):** يترجم الفلم إلى لغة أخرى انطلاقًا من ترجمته الرئيسية (العربية الفصحى افتراضيًا)، أو يكتفي
   بتنقية الترجمة الحالية من الألفاظ غير اللائقة — وتصبح الترجمة الجديدة أول مسار ترجمة في النسخة، ويُحفظ منها أيضًا
   ملف SRT.

الخيارات الخمسة:

| # | الخيار | أين تجده |
|---|---|---|
| 1 | حذف كل **المشاهد غير اللائقة** (القبلات والعري والمحتوى الجنسي والإيحاءات واللباس غير المحتشم) و**الألفاظ** | التقرير ← «حدد كل غير اللائق» |
| 2 | حذف كل **مشاهد العنف** (العنف والدماء) | التقرير ← «حدد كل العنف» |
| 3 | **ترجمة الفلم** إلى أي لغة، ترجمةً مناسبة للعائلة | الترجمة ← «ترجمة الفلم إلى لغة أخرى» |
| 4 | **تنقية الترجمة الحالية** من الألفاظ غير اللائقة دون ترجمتها | الترجمة ← «تنقية الترجمة الحالية فقط» |
| 5 | حذف **مشاهد بعينها**: ضع علامة الصح على كل مشهد تريد حذفه (ويمكن جمع ذلك مع 1 و2) | التقرير ← علامات الصح بجانب المشاهد |

- **ملف واحد:** `FamilyFilm.exe` — بلا تثبيت، وبلا Python، وبلا متصفح.
- **25 لغة للواجهة** (الإنجليزية افتراضيًا؛ وتُعرض العربية والأردية والفارسية من اليمين إلى اليسار).
- نافذة خاصة بشريط عنوان من تصميم البرنامج، ولا تحتاج النافذة إلى تمرير: يبقى شريط العنوان والخطوات وزرّا «السابق»
  و«التالي» في مكانها، ووحده محتوى الخطوة الطويلة يُمرَّر داخل لوحتها.
- أزرار **«!»** صغيرة بجانب الكلمات الرئيسية تشرح كل شيء عند الحاجة.

### التنزيل والتشغيل

1. نزّل **`FamilyFilm.exe`** من [آخر إصدار](https://github.com/ALNassrME/FamilyFilm/releases/latest)، أو مباشرة من
   [هذا الرابط](https://github.com/ALNassrME/FamilyFilm/releases/latest/download/FamilyFilm.exe).
   وللتحقق من سلامة الملف (خطوة اختيارية) افتح PowerShell في مجلده وشغّل الأمر
   &lrm;`Get-FileHash .\FamilyFilm.exe -Algorithm SHA256`&lrm;، ثم قارن الناتج ببصمة SHA-256 المذكورة في ملاحظات
   الإصدار.
2. انقر عليه مرتين. البرنامج غير موقّع بشهادة توقيع رقمي، فقد يظهر تنبيه *«Windows protected your PC»* من
   SmartScreen: اختر **More info** ثم **Run anyway** (وإذا كانت لغة ويندوز عربية فستظهر هذه العبارات بالعربية).
3. عند أول تشغيل ينزّل البرنامج أداة **ffmpeg** (أداة قص الفلم) بنفسه — مرة واحدة — ويتحقق منها ببصمة SHA-256
   المنشورة. وإذا لم يكن **Microsoft Edge WebView2** موجودًا (وهو موجود في ويندوز 11 أصلًا) يسألك البرنامج مرة واحدة
   ثم يثبّته بمثبّت مايكروسوفت الرسمي.
4. اختر لغتك من **قائمة الكرة الأرضية** في أعلى النافذة.

**الإصدارات الجديدة:** لا يبحث البرنامج عن تحديثات بنفسه. ولكي يُعلمك GitHub بكل إصدار جديد اضغط **Watch** ثم
**Custom** ثم **Releases** ثم **Apply** في أعلى [صفحة المشروع على GitHub](https://github.com/ALNassrME/FamilyFilm)
(يلزمك حساب في GitHub)، أو افتح من حين لآخر «صفحة المشروع» من بطاقة «فلم عائلي» في أسفل «الإعدادات».

### طريقة الاستخدام — خمس خطوات

**1 · الفلم** — أفلت الفلم على النافذة أو اختر الملف (تعمل ملفات MKV وMP4 وMOV مباشرة). تعرض بطاقة الفلم المدة
والصورة ومسارات الصوت والترجمة، وملفات الترجمة الموجودة بجانب الفلم.

<img src="docs/images/ar-movie.png" width="760" alt="الخطوة 1: بطاقة الفلم">

**2 · المراجعة** — تأكد من المحرك والتكلفة التقديرية ثم ابدأ. تظهر لك المراحل وحلقة التقدم والسجل. ويمكنك الإلغاء
في أي وقت؛ وتُستأنف المراجعة لاحقًا من حيث توقفت دون أن تدفع مرة أخرى مقابل ما أُنجز.

**3 · التقرير** — جدول لكل مجموعة: «غير لائق» و«ألفاظ وكلام» و«عنف» و«للعلم». لكل مشهد صور ووقت البداية والنهاية
والمدة والشدة ووصف. ضع علامة الصح على ما تريد حذفه، أو استعمل «حدد كل غير اللائق» أو «حدد كل العنف». وزر «فتح
التقرير للطباعة» يفتح صفحة يمكنك طباعتها أو حفظها بصيغة PDF.

**4 · الترجمة (اختيارية)** — اختر مصدر الترجمة، ثم ترجمها (ويمكنك جعلها مناسبة للعائلة)، أو اكتفِ بتنقيتها.

**5 · النسخة الجديدة** — راجع الملخص ومجلد الحفظ، ثم اضغط «ابدأ». تُحفظ النسخة باسم الفلم مضافًا إليه
&lrm;`.Family.mkv`&lrm; (مثل &lrm;`Sintel trailer (2010).Family.mkv`&lrm;) بجانب الفلم أو في المجلد الذي تختاره، ولا
يُكتب فوق أي ملف موجود. وبعد ذلك يُتحقق من كل مقطع محذوف إطارًا إطارًا وتظهر النتيجة.

<img src="docs/images/ar-result.png" width="760" alt="الخطوة 5: تم إنشاء النسخة الجديدة، مع التحقق من كل مقطع محذوف">

> لقطات الشاشة تعرض المقطع الدعائي لفلم *Sintel* المنشور بترخيص مفتوح، مع تقرير توضيحي أُعدّ لهذه اللقطات (في الوضع
> التجريبي، بدون Claude). راجع [الترخيص والشكر](#الترخيص-والشكر).

### محرك الذكاء الاصطناعي: Claude

اختر المحرك من **الإعدادات** (رمز الترس):

**الطريقة 1 — مفتاح Claude API** (الدفع حسب الاستخدام)

1. أنشئ حسابًا في موقع &lrm;<https://platform.claude.com>&lrm; وأضف رصيدًا من **Billing**.
2. من **API Keys** أنشئ مفتاحًا (يبدأ بـ `sk-ant-`&lrm;).
3. في البرنامج: **الإعدادات ← Claude API (مفتاح)** ← الصق المفتاح ← **حفظ الإعدادات** ← **فحص الاتصال**.

يُحفظ المفتاح مشفّرًا بحيث لا يفكّ تشفيره إلا حسابك في ويندوز (Windows DPAPI)، ولا يظهر كاملًا أبدًا (تظهر بدايته
ونهايته فقط)، ولا يُرسل إلا إلى Anthropic.

**الطريقة 2 — اشتراك Claude عبر Claude Code** (اشتراك Pro أو Max)

1. اختر من **الإعدادات** «اشتراك Claude عبر Claude Code». يكتشف البرنامج Claude Code تلقائيًا (بما في ذلك النسخة
   المضمّنة في تطبيق Claude لسطح المكتب)، وإن لم يوجد فاضغط «تثبيت Claude Code» في المكان نفسه (ويظهر أيضًا في
   «الإعدادات ← المتطلبات») — بالمثبّت الرسمي من Anthropic.
2. اضغط «تسجيل الدخول» وأكمل تسجيل الدخول في المتصفح — تتغيّر الحالة تلقائيًا إلى «تم تسجيل الدخول إلى Claude Code».

**النموذج:** *Claude Opus 5.5* (الافتراضي والأدق) أو *Claude Sonnet 5.5* (أسرع، وتكلفته نحو النصف).

### التكلفة

- **مفتاح Claude API:** يعرض البرنامج قبل كل مراجعة **تقديرًا** للتكلفة. وعلى سبيل التقريب: تُقدَّر مراجعة فلم طويل
  (من ساعتين إلى ثلاث ساعات) بنموذج Opus 5.5 بنحو **3 إلى 6 دولارات** (ونحو النصف مع Sonnet 5.5)، وترجمة فلم طويل
  بنحو 1.5 إلى 3 دولارات مع Opus 5.5 (ونحو النصف مع Sonnet 5.5). هذه تقديرات من معادلات البرنامج؛ والمبلغ الفعلي
  تجده في فاتورة Anthropic.
- **اشتراك Claude:** بلا رسوم إضافية — يُحسب العمل من حدود استخدام اشتراكك. وإذا بلغت الحد تتوقف المراجعة برسالة
  واضحة، ويمكنك استئنافها لاحقًا.
- ما يُنجز يُحفظ: المراجعة التي تتوقف تُستأنف لاحقًا دون أن تدفع مرتين، ما دمت تستعمل النموذج نفسه ولغة البرنامج
  نفسها (فلغة البرنامج جزء من كل طلب إلى Claude).

### الخصوصية والأمان

- **ما يُرسل إلى Claude:** صور صغيرة من المشاهد (لوحات صور مصغّرة وبعض الإطارات المقرّبة)، ونص الترجمة مع أوقاته،
  واسم الفلم؛ ومع اشتراك Claude (عبر Claude Code) يذكر كل طلب أيضًا المسار المحلي لملفات صوره (مثل
  &lrm;`C:\Users\<user>\AppData\Local\FamilyFilm\jobs\…\img_01.jpg`&lrm;، وفيه اسم مستخدم ويندوز مكان &lrm;`<user>`&lrm;). **ملف الفلم وصوته
  لا يُرسلان أبدًا.** وتُقاس فترات الصمت وتغيّر اللقطات على جهازك.
- **كل ما عدا ذلك يبقى على جهازك.** لا يُرسل البرنامج أي بيانات عن الاستخدام، ولا يبحث عن تحديثات. ونافذة البرنامج
  تتصل فقط بخادم محلي على &lrm;`127.0.0.1`&lrm; يحتاج مفتاحًا سريًا جديدًا في كل تشغيل، فلا تستطيع البرامج الأخرى ولا
  صفحات الإنترنت ولا مستخدمو ويندوز الآخرون استعماله.
- **التنزيلات يُتحقق منها:** ffmpeg ببصمة SHA-256 المنشورة؛ وWebView2 بمثبّت مايكروسوفت الرسمي، ولا يُشغَّل إلا إذا
  كان موقّعًا من مايكروسوفت؛ وClaude Code بسكربت التثبيت الرسمي من Anthropic (&lrm;`claude.ai/install.ps1`&lrm;)، ثم
  يتحقق البرنامج من أن ملف `claude.exe` الجديد موقّع من Anthropic (أما Claude Code الذي ثبّتّه أو اخترته بنفسك
  فيُستعمل كما هو).
- **أماكن الحفظ:** الإعدادات في &lrm;`%APPDATA%\FamilyFilm`&lrm;، وملفات العمل (الصور المصغّرة والتقارير والسجلات) في
  &lrm;`%LOCALAPPDATA%\FamilyFilm\jobs`&lrm;، والأدوات المنزّلة في &lrm;`%LOCALAPPDATA%\FamilyFilm\tools`&lrm;. ويمكنك حذفها
  متى شئت.
- **هل وجدت مشكلة أمنية؟** أبلغ عنها بشكل خاص كما يوضّح [SECURITY.md](.github/SECURITY.md#arabic)، ولا تنشرها في
  بلاغ عام.

### المتطلبات

| المطلوب | ملاحظات |
|---|---|
| ويندوز 10 أو 11، 64 بت | — |
| Microsoft Edge WebView2 Runtime | موجود في ويندوز 11؛ ويُثبَّت عند الطلب إن لم يوجد. |
| ffmpeg 7 أو أحدث | ينزّله البرنامج بنفسه عند أول تشغيل. |
| حساب Claude | **مفتاح Claude API**، أو **اشتراك Claude Pro / Max** مع Claude Code. |
| الإنترنت | للمراجعة والترجمة، ولتنزيل ffmpeg أول مرة. |
| مساحة فارغة | تقريبًا حجم الجزء الذي يبقى من الفلم + 2 جيجابايت (ملفات TS / M2TS / AVI تحتاج مساحة لنسخة مؤقتة إضافية). |

### معلومات مهمة

- **الإصدار 1.0.0 هو أول إصدار منشور.** القص والترجمة والواجهة كلها يغطيها أكثر من 600 اختبار تلقائي؛ ومراجعة الذكاء
  الاصطناعي مختبرة بذكاء اصطناعي محاكى، وجرّبها المطوّر على أفلام كاملة مع Claude. وقد يخطئ الذكاء الاصطناعي — **راجع
  التقرير** قبل إنشاء النسخة (الصور والأوصاف تساعدك).
- **النتيجة دائمًا ملف MKV.** يعمل في VLC وMPC وPlex وKodi وعلى أغلب أجهزة التلفاز الحديثة.
- **تتحرك نقاط القص قليلًا:** إلى تغيّر اللقطة أو توقف الكلام قبل المشهد، وإلى إطار مفتاحي بعده، فقد يُحذف جزء بسيط
  قبل المشهد أو بعده. وبعد إنشاء النسخة يتحقق البرنامج من أن كل مشهد اخترته حُذف فعلًا — وإن لم يُحذف تصبح بطاقة
  النتيجة حمراء مع اسم المشهد.
- **الترجمات بصيغة صور** (PGS في أقراص Blu-ray، وVobSub) لا يمكن قراءتها نصيًا، فلا تُترجم ولا تُنقّى ولا تُستعمل
  لمراجعة الحوار: ضع ملف **SRT** باسم الفلم نفسه بجانبه. وتبقى ترجمات PGS نفسها في النسخة بعد ضبط توقيتها، أما ترجمات
  VobSub فلا يمكن ضبط توقيتها، فتُستبعد من النسخة التي تُحذف منها مشاهد (ويظهر تنبيه بذلك).
- **ملفات TS / M2TS / AVI** تُنسخ أولًا بلا فقد إلى ملف MKV مؤقت؛ أما ملفات AVI التي تحتوي على فيديو H.264 أو HEVC
  فلا يقبلها البرنامج (حوّلها أولًا إلى MKV دون إعادة ترميز، مثلًا ببرنامج MKVToolNix).
- المراجعة مرتبطة بالملف نفسه: إذا نُقل الملف أو حُوِّل أو تغيّر فيُراجَع من جديد.

### أسئلة شائعة

- **هل يحذف الموسيقى؟** لا. يبحث عن المشاهد غير اللائقة والألفاظ والعنف، وتبقى الموسيقى كما هي.
- **هل يعمل على الجوال أو على Mac؟** لا، يعمل على ويندوز 10 / 11 (64 بت) فقط. أما النسخة التي ينشئها فتعمل في أغلب
  المشغلات والأجهزة.
- **هل هو دقيق دائمًا؟** لا. قد يفوت الذكاء الاصطناعي مشهدًا أو يذكر مشهدًا لا بأس به، فراجع التقرير وصوره قبل
  المشاهدة مع الأطفال.
- **هل يعمل في بلدي؟** يعمل حيث يتوفر Claude: راجع [قائمة الدول والمناطق المدعومة](https://www.anthropic.com/legal/supported-regions)
  لدى Anthropic.
- **هل أشارك النسخة الجديدة مع غيري؟** البرنامج مخصّص لمشاهدة أفلام يحق لك مشاهدتها، في بيتك ومع أسرتك. لا يزيل
  حماية النسخ (DRM) ولا ينزّل الأفلام. فاحتفظ بالنسخ لأسرتك، والتزم بالقانون في بلدك.
- **هل البرنامج من Anthropic؟** لا. «فلم عائلي» مشروع مستقل مفتوح المصدر يستعمل Claude، لكنه غير تابع لـ Anthropic
  ولا معتمد منها.

### حل المشكلات

| المشكلة | الحل |
|---|---|
| لم يُنزَّل ffmpeg | تحقّق من اتصال الإنترنت، ثم اضغط «إعادة المحاولة» (أو «الإعدادات ← المتطلبات ← تنزيل وإعداد»). أو ثبّت ffmpeg 7 أو أحدث بنفسك (&lrm;`winget install Gyan.FFmpeg`&lrm;) واختر مجلده من الإعدادات. |
| النافذة لا تفتح | تظهر رسالة توضّح السبب. ثبّت Microsoft Edge WebView2 Runtime من موقع مايكروسوفت، ثم شغّل البرنامج مرة أخرى. وعند التشغيل من المصدر شغّله بالملف &lrm;`run.bat`&lrm;، فهو يثبّت المكتبات الناقصة بنفسه (ولا يعمل البرنامج في المتصفح). |
| «مفتاح Claude API غير صالح أو منتهي الصلاحية» | انسخ المفتاح من جديد من platform.claude.com وتأكد من وجود رصيد. |
| «لم يتم تسجيل الدخول إلى Claude Code» | «الإعدادات» ← **تسجيل الدخول**. |
| «تم بلوغ حدّ الاستخدام في اشتراك Claude» | انتظر حتى يتجدد حدّ اشتراكك، ثم أعد المحاولة؛ تُستأنف المراجعة من حيث توقفت. |
| مشكلة أخرى | السجل في &lrm;`%APPDATA%\FamilyFilm\familyfilter.log`&lrm;، ولكل عملية سجل تفصيلي داخل البرنامج. وللإبلاغ عن خطأ في البرنامج استعمل [نموذج الإبلاغ عن الأخطاء](https://github.com/ALNassrME/FamilyFilm/issues/new/choose)؛ وفي السجل اسم المستخدم ومسارات الأفلام، فاحذفها قبل لصقه. |

### البناء من المصدر

خطوات البناء من الكود وتشغيل الاختبارات (للمطوّرين) موجودة في القسم الإنجليزي:
[Build from source](#build-from-source). ويحتاج البرنامج إلى Python 3.12 أو أحدث بنظام 64 بت، وقد طُوّر واختُبر
على CPython 3.15 فقط. ولا يعمل البرنامج في المتصفح، بل يفتح دائمًا في نافذته الخاصة.

المساهمات مرحَّب بها: اقرأ [CONTRIBUTING.md](CONTRIBUTING.md#arabic) أولًا.

<a name="support-ar"></a>

### ادعم المطوّر

البرنامج نفسه مجاني، أما استخدام Claude فتدفع ثمنه لشركة Anthropic إن كنت تستعمل مفتاح API، أو يُحسب من
اشتراكك Pro / Max. وإذا أفاد البرنامج عائلتك، فإن **نجمة ⭐** أعلى هذه الصفحة تساعد عائلات أخرى على الوصول إليه،
ويمكنك أيضًا دعم المطوّر بقهوة:

<p align="right"><a href="https://ko-fi.com/alnassrme"><img src="https://ko-fi.com/img/githubbutton_sm.svg" alt="ادعم ALNassrME على Ko-fi"></a></p>

وزر **♡** في شريط عنوان البرنامج و«ادعم المطوّر» أسفل النافذة يفتحان الصفحة نفسها.

### الترخيص والشكر

- **فلم عائلي** من تطوير **ALNassrME**، ومنشور بترخيص [MIT](LICENSE).
- يضم &lrm;`FamilyFilm.exe`&lrm; أيضًا برامج من جهات أخرى (Python وpywebview ومكتبة Anthropic والمكتبات التي تعتمد عليها)، ولكلٍّ
  منها ترخيصه الخاص: راجع [THIRD-PARTY-NOTICES.txt](THIRD-PARTY-NOTICES.txt).
- لقطات الشاشة تعرض المقطع الدعائي لفلم **Sintel** — © copyright Blender Foundation | [durian.blender.org](https://durian.blender.org)،
  بترخيص [Creative Commons Attribution 3.0](https://creativecommons.org/licenses/by/3.0/) (أُعيد ترميزه لهذه اللقطات)،
  أما التقرير الظاهر فيها فهو مثال توضيحي أُعدّ لهذه اللقطات.
- يستعمل البرنامج [Claude](https://www.anthropic.com/claude) من Anthropic و[pywebview](https://pywebview.flowrl.com)
  و[Microsoft Edge WebView2](https://developer.microsoft.com/microsoft-edge/webview2/) و[FFmpeg](https://ffmpeg.org)
  (يُنزَّل منفصلًا عند أول تشغيل، وليس جزءًا من هذا المستودع)، ويُبنى بـ [PyInstaller](https://pyinstaller.org).

</div>
