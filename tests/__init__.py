"""Test package. The program speaks 25 languages (English by default); most assertions of the older
test modules are the Arabic messages, so the whole suite runs in Arabic unless the environment variable
``FF_TEST_LANG`` names another language (e.g. ``FF_TEST_LANG=en``).

A test that needs another language sets it in ``setUp`` and restores ``TEST_LANG`` afterwards
(``i18n.set_language(tests.TEST_LANG)``, not ``None``, which would follow the settings file instead).

Real media (never part of the repository; docs/DESIGN.md §12): most tests make their own small
synthetic media (tests/make_test_media.py). A few long tests also use real files, found in ``tests/media``
(ignored by git) or wherever the environment variables point; each of those tests is skipped when its file
is missing:

* ``FAMILYFILTER_TEST_MP4`` - ``tests/media/hdr_dv_excerpt.mp4``: a 4 minute 4K HEVC Dolby Vision /
  HDR10 excerpt with many audio and mov_text subtitle tracks (HDR, Dolby Vision and many-track paths).
* ``FF_LONG_MOVIE`` - ``tests/media/long_movie.mp4``: a full-length movie (H.264 1080p, HE-AAC, no
  embedded subtitles) with its English sidecar subtitle ``long_movie.srt`` next to it. The tests that use
  it carry the hand-marked times of the few scenes they need (labels such as M1, V3, S6); the developer's
  notes on that movie (docs/notes/, ignored by git) are not published.
"""
import os
from pathlib import Path

from familyfilter import i18n

TEST_LANG = i18n.normalize(os.environ.get("FF_TEST_LANG") or "ar")
i18n.set_language(TEST_LANG)

MEDIA_DIR = Path(os.environ.get("FF_REAL_MEDIA_DIR") or Path(__file__).resolve().parent / "media")
REAL_MP4 = Path(os.environ.get("FAMILYFILTER_TEST_MP4") or MEDIA_DIR / "hdr_dv_excerpt.mp4")
LONG_MOVIE = Path(os.environ.get("FF_LONG_MOVIE") or MEDIA_DIR / "long_movie.mp4")
LONG_MOVIE_SRT = LONG_MOVIE.with_suffix(".srt")
