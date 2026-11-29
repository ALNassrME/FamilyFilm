"""Lossless editing (docs/DESIGN.md §7): cut points (cutplan.py), the cutter (cutter.py) and the
verification of the result (verify.py).

    from familyfilter.edit import cutplan, cutter, verify
    removals = cutplan.build_removals(movie, probe, items, progress)
    result = cutter.make_cut(movie, probe, items, out_path, progress, removals=removals, new_subs=[...])
"""
from . import cutplan, cutter, verify  # noqa: F401  (re-exported submodules)

__all__ = ["cutplan", "cutter", "verify"]
