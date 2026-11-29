"""Media layer (docs/DESIGN.md §3): probing, NAL parsing, keyframe thumbnails / contact sheets,
scene-change and speech detection.

Submodules: ``probe`` (``probe.probe(path)``; the module itself is also callable),
``nal``, ``frames``, ``detect``.
"""
from . import nal, probe, frames, detect  # noqa: F401  (re-exported submodules)

__all__ = ["nal", "probe", "frames", "detect"]
