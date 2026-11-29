# Contributing to Family Film

[English](#english) · [العربية](#arabic)

<a name="english"></a>

Thank you for helping! Family Film is made by one person, so small, focused changes are the easiest to review.
Fixes to translations are especially welcome.

## Build and run from source

Windows 10 or 11 (64-bit) and Python 3.12 or newer, 64-bit (developed and tested only with CPython 3.15):

```powershell
git clone https://github.com/ALNassrME/FamilyFilm.git
cd FamilyFilm
py -3 -m venv .venv
.venv\Scripts\python -m pip install -r requirements-build.txt
.venv\Scripts\pythonw -m familyfilter              # run from source (or .\run.bat)
.\build_exe.bat                                    # builds dist\FamilyFilm.exe (one file)
```

## Run the tests

```powershell
.venv\Scripts\python -m unittest discover -s tests -t .   # all tests
.venv\Scripts\python -m unittest tests.test_web           # one module
```

- Tests that need ffmpeg are skipped when the program cannot find it: start the program once (it downloads
  ffmpeg) or install ffmpeg 7 or newer.
- A few long tests use real movies, which are never part of the repository: put them in `tests\media` or point
  `FAMILYFILTER_TEST_MP4` / `FF_LONG_MOVIE` at them (see `tests/__init__.py`). Without them those tests are
  skipped, which is fine for a pull request.

## Add or improve a language

The interface speaks 25 languages. Read [docs/I18N.md](docs/I18N.md) first: it explains the keys, the
`{placeholders}` (keep them exactly as in English) and right-to-left languages.

- **English and Arabic** come from the fragments `familyfilter/i18n_src/*.json`. After a change, run
  `.venv\Scripts\python tools\i18n_build.py` to rebuild `en.json` and `ar.json`.
- **The other 23 languages** are edited directly in `familyfilter/web/static/i18n/<code>.json`.
- Always finish with `.venv\Scripts\python tools\i18n_build.py --check`: it must pass, or the exe build
  refuses to start.
- For a new language, please open an issue first: it also needs code changes (`LANGUAGES` in
  `familyfilter/i18n.py`) and tests.

## Pull requests

- Keep each pull request small and about one thing (one fix, or one language), and say what it changes and
  why.
- Run the tests of the modules you touched, and `tools\i18n_build.py --check` after any text change.
- Never commit movies, subtitles, logs, API keys or files that contain your personal paths.
- Security problems do not belong in issues or pull requests: see [SECURITY.md](.github/SECURITY.md).

---

<a name="arabic"></a>

<div dir="rtl">

## العربية

شكرًا لرغبتك في المساعدة! يطوّر «فلم عائلي» شخص واحد، لذلك تسهل مراجعة التعديلات الصغيرة المركّزة، ونرحّب
خاصةً بتصحيح الترجمات.

- **البناء والتشغيل من المصدر:** الأوامر في القسم الإنجليزي أعلاه (ويندوز 10 أو 11 بنظام 64 بت، وPython 3.12
  أو أحدث بنظام 64 بت؛ وقد طُوّر البرنامج واختُبر على CPython 3.15 فقط).
- **الاختبارات:** شغّلها بالأمر &lrm;`.venv\Scripts\python -m unittest discover -s tests -t .`&lrm;. تُتخطّى الاختبارات
  التي تحتاج ffmpeg إذا لم يجده البرنامج، وكذلك الاختبارات الطويلة التي تحتاج أفلامًا حقيقية غير موجودة في
  المستودع، ولا مشكلة في ذلك عند تقديم طلب دمج.
- **اللغات:** اقرأ [docs/I18N.md](docs/I18N.md) أولًا. نصوص العربية والإنجليزية في
  `familyfilter/i18n_src/*.json` ثم شغّل `tools\i18n_build.py`، أما اللغات الثلاث والعشرون الأخرى ففي
  `familyfilter/web/static/i18n/<code>.json` مباشرة. اترك كل `{placeholder}` كما هو، واختم دائمًا بالأمر
  `tools\i18n_build.py --check`، ويجب أن ينجح وإلا توقّف بناء البرنامج. لإضافة لغة جديدة افتح بلاغًا أولًا.
- **طلبات الدمج:** اجعل كل طلب صغيرًا ومقتصرًا على أمر واحد، ولا ترفع أفلامًا أو ترجمات أفلام أو سجلات أو
  مفاتيح API أو ملفات فيها مساراتك الشخصية.
- **المشكلات الأمنية** لا تُكتب في البلاغات العامة ولا في طلبات الدمج: راجع [SECURITY.md](.github/SECURITY.md).

</div>
