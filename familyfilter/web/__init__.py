"""Local web UI of Family Film (docs/DESIGN.md §9): ``server.py`` (HTTP server + JSON API) and the
single-page interface in ``static/`` (index.html, app.js, style.css; no external resources).

The program window (``familyfilter/desktop.py``: FamilyFilm.exe or ``python -m familyfilter``) starts the
server with ``server.make_server`` and shows the page; there is no browser mode.
"""
