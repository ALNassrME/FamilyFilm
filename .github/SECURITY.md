# Security policy

[English](#english) · [العربية](#arabic)

<a name="english"></a>

## Supported versions

Only the [latest release](https://github.com/ALNassrME/FamilyFilm/releases/latest) receives security fixes.
Please check that the problem still happens with it before you report it.

## Reporting a vulnerability

**Please do not report a security problem in a public issue, discussion or pull request.** Report it
privately through GitHub:

1. Open the **Security** tab of this repository.
2. Click **Report a vulnerability** ([direct link](https://github.com/ALNassrME/FamilyFilm/security/advisories/new)),
   describe the problem and send the form.

Only you and the maintainer can see the report, and you can discuss it there. Please include the version
(*Settings* → the *Family Film* card at the bottom), your Windows version, the steps to reproduce and what an
attacker could gain. Family Film is maintained by one person: you will get an answer as soon as possible,
and a fix comes as a new release.

If there is no **Report a vulnerability** button (private reporting is not switched on yet), open a
[new issue](https://github.com/ALNassrME/FamilyFilm/issues/new/choose) that only says you have a security report
for the maintainer, without any details, and the maintainer will tell you a private way to send it.

**Never send your Claude API key**, and remove your Windows user name and movie paths from logs and
screenshots before you share them.

## What Family Film stores, and where

Everything stays on your computer, in your Windows profile:

| What | Where | Notes |
|---|---|---|
| Settings | `%APPDATA%\FamilyFilm\settings.json` | Engine, models, folders, languages. |
| Claude API key | `settings.json`, field `api_key_dpapi` | Encrypted with Windows DPAPI (`CryptProtectData`) for your Windows account: only that account on this computer can decrypt it. The window shows it only masked, and it is sent only to Anthropic. A key in the environment variable `ANTHROPIC_API_KEY` is read, not saved. If DPAPI fails, the key is kept unencrypted and the log says so. |
| Program log | `%APPDATA%\FamilyFilm\familyfilter.log` (rotating, 3 files of up to 2 MB) | Never contains the API key, but contains folder and movie paths, which include your Windows user name. |
| Running instance | `%APPDATA%\FamilyFilm\instance.json` | Process id and version of the open program, so that a second start finds its window; removed when it closes. |
| Window data | `%APPDATA%\FamilyFilm\webview` | The WebView2 profile of the program window. |
| Work files of each movie | `%LOCALAPPDATA%\FamilyFilm\jobs` (or the folder in the setting `jobs_dir` of `settings.json`) | Thumbnails, reports, review files and job logs. |
| Downloaded tools | `%LOCALAPPDATA%\FamilyFilm\tools\ffmpeg` | `ffmpeg.exe` and `ffprobe.exe`. |

## How the program protects itself

- **Local server.** The window talks to a server that listens on `127.0.0.1` only. Every API request (except
  a plain ping) needs a random key made new at each start. The server also checks `Host` (against DNS
  rebinding), `Origin` and `Sec-Fetch-Site`, and every POST must be JSON with the header `X-Requested-With`,
  so web pages and other Windows users cannot use it.
- **Downloads.** ffmpeg is checked against the SHA-256 its provider publishes. The WebView2 installer comes
  only from Microsoft hosts and runs only with a valid Microsoft signature. Claude Code is installed with
  Anthropic's official script; after installing it, the program checks that the new `claude.exe` carries a
  valid Anthropic signature (a Claude Code you installed or chose yourself is used as it is). Downloads never
  follow a redirect from https to http.
- **Programs it starts.** Windows programs are started by their full path, never from the current folder,
  and an ffmpeg or Claude Code that the program finds by itself is used only when no other Windows account
  can change it.

## Scope

In scope: problems in Family Film's own code, for example

- reading or leaking the Claude API key (storage, the settings page, logs, network traffic);
- using the local server without the per-run key, from a web page or from another Windows account, or
  reading files outside a job folder through it;
- the download and installation of ffmpeg, the WebView2 Runtime and Claude Code (checksums, signatures,
  redirects, unpacking archives);
- the program starting another program than intended, or writing outside its own folders and the folders
  you chose;
- sending Anthropic more than the README describes.

Out of scope:

- vulnerabilities in ffmpeg, WebView2, Claude Code, Python or the Python packages themselves: please report
  them to their makers (how Family Film uses them is in scope);
- attacks that need administrator rights, or malware that already runs under your Windows account (such a
  program can decrypt DPAPI data like any other program of that account);
- the AI missing a scene or flagging the wrong one, and SmartScreen warnings for the unsigned exe: these are
  not security problems, so please open a normal issue.

---

<a name="arabic"></a>

<div dir="rtl">

## العربية

**الإصدار المدعوم:** آخر إصدار منشور فقط هو الذي يتلقى إصلاحات الأمان.

**الإبلاغ عن ثغرة:** لا تكتب المشكلة الأمنية في بلاغ عام أو نقاش أو طلب دمج، بل أبلغ عنها بشكل خاص: افتح
تبويب **Security** في هذا المستودع، ثم اضغط **Report a vulnerability** واكتب وصف المشكلة وخطوات تكرارها.
لا يرى البلاغ إلا أنت والمطوّر. اذكر رقم الإصدار (الإعدادات ← بطاقة «فلم عائلي» في الأسفل) وإصدار ويندوز.
وإن لم يظهر زر **Report a vulnerability** (لأن الإبلاغ الخاص لم يُفعَّل بعد)، فافتح
[بلاغًا جديدًا](https://github.com/ALNassrME/FamilyFilm/issues/new/choose) واكتب فيه فقط أن لديك بلاغًا أمنيًا للمطوّر،
دون أي تفاصيل، وسيخبرك المطوّر بطريقة خاصة لإرساله.

**لا ترسل مفتاح Claude API أبدًا**، واحذف اسم مستخدم ويندوز ومسارات الأفلام من السجل ولقطات الشاشة قبل
مشاركتها.

**ما يحفظه البرنامج:** الإعدادات في &lrm;`%APPDATA%\FamilyFilm\settings.json`&lrm;، ومفتاح API فيها مشفَّر بتقنية DPAPI
في ويندوز فلا يفك تشفيره إلا حسابك على هذا الحاسوب. السجل في &lrm;`%APPDATA%\FamilyFilm\familyfilter.log`&lrm; ولا يحتوي
المفتاح، لكنه يحتوي مسارات المجلدات والأفلام. ملفات العمل في &lrm;`%LOCALAPPDATA%\FamilyFilm\jobs`&lrm;، وffmpeg في
&lrm;`%LOCALAPPDATA%\FamilyFilm\tools`&lrm;.

**النطاق:** يشمل كود فلم عائلي نفسه: حماية المفتاح، والخادم المحلي ومفتاحه الذي يتجدد في كل تشغيل، وتنزيل
ffmpeg وWebView2 وClaude Code والتحقق منها. أما ثغرات تلك البرامج نفسها فتُبلَّغ إلى الجهات التي تطوّرها.

</div>
