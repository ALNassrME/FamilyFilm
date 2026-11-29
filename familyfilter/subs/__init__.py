"""Subtitles: SRT/ASS/PGS reading, extraction from the movie, retiming to the edited timeline.

Modules (see docs/DESIGN.md §6 and §8):
    srt.py        Cue model, SRT parse/write, the shared encoding detector, text helpers
    tracks.py     extraction of subtitle tracks and attachments, track choice, ASS events
    retime.py     retiming of SRT / ASS / PGS (.sup) and chapters to the cut timeline
    sidecar.py    external subtitle files next to the movie (discovery, normalisation onto the
                  source timeline, ranking with the embedded tracks)
    translate.py, family.py   (translation and family-safe cleanup)

Kept deliberately minimal: import the submodules directly.
"""
