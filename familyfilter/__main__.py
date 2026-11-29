"""``python -m familyfilter [movie]``: start the program in its own window (familyfilter/desktop.py),
as FamilyFilm.exe does (docs/DESIGN.md §9). There is no browser mode.

An optional movie path opens the window with that movie already selected (e.g. a file dropped on
run.bat); when the program already runs, its window comes to the front instead. ``--desktop`` is
still accepted (older shortcuts pass it) and changes nothing. When the window cannot open (pywebview
or WebView2 missing), the program says so in a message box and stops.
"""
from __future__ import annotations

import argparse
import sys


def main(argv=None) -> int:
    """Parse the command line and run the program window until it is closed."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass
    from .i18n import tr
    parser = argparse.ArgumentParser(prog="python -m familyfilter",
                                     description=f"{tr('app.name')} - {tr('app.tagline')}")
    parser.add_argument("movie", nargs="?", default=None, help="movie to open in the window (optional)")
    parser.add_argument("--desktop", action="store_true",
                        help="accepted for older shortcuts: the program always opens in its own window")
    args = parser.parse_args(argv)
    import os
    from .winsec import harden_process
    if args.movie:
        args.movie = os.path.abspath(args.movie)       # before leaving the current folder
    harden_process(chdir=True)                         # no program or DLL is taken from the start folder
    from . import desktop
    return desktop.main([args.movie] if args.movie else [])


if __name__ == "__main__":
    sys.exit(main())
