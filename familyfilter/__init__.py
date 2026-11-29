"""Family Film (فلم عائلي): review a movie with Claude, then cut unsuitable scenes losslessly
and translate / clean its subtitles. Developed by ALNassrME."""

import os as _os

# never start a program from the current folder by its bare name (shutil.which, CreateProcess and
# cmd.exe honour it, child processes inherit it): see winsec.harden_process
_os.environ.setdefault("NoDefaultCurrentDirectoryInExePath", "1")

__version__ = "1.0.0"
APP_NAME = "FamilyFilm"            # internal id: settings / jobs folders, mutex, file names
DEVELOPER = "ALNassrME"
# "Support the developer" (the heart in the title bar, the footer and the About card) opens SUPPORT_URL;
# the About card links the project page REPO_URL. An empty link hides its button (https:// links only).
SUPPORT_URL = "https://ko-fi.com/alnassrme"
REPO_URL = "https://github.com/ALNassrME/FamilyFilm"
