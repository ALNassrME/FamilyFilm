"""Tables of interface texts that are translated when they are READ, not when the module is imported.

``Texts({"no_key": "ai.no_key", ...})`` behaves like a read-only dict whose values are the texts of
those catalog keys in the current language (``i18n.tr``); a value may also be a tuple whose last item
is the key (``("inappropriate", "rep.cat_kissing")`` -> ``("inappropriate", "Kissing")``).
``Pairs([("probe", "rev.stage_probe"), ...])`` is the same for an ordered list of (name, key) pairs
(stage checklists): iterating it gives (name, text) tuples.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence

from .i18n import tr


def _text(value, lang=None):
    if isinstance(value, tuple):
        return value[:-1] + (tr(value[-1], lang),)
    return tr(value, lang)


class Texts(Mapping):
    """{name: catalog key} read as {name: text in the current language}."""

    __slots__ = ("_keys",)

    def __init__(self, keys: dict):
        self._keys = dict(keys)

    def __getitem__(self, name):
        return _text(self._keys[name])

    def __iter__(self):
        return iter(self._keys)

    def __len__(self):
        return len(self._keys)

    def __repr__(self):
        return f"Texts({self._keys!r})"

    def key(self, name) -> str:
        """The catalog key of ``name`` (the last item of a tuple value)."""
        v = self._keys[name]
        return v[-1] if isinstance(v, tuple) else v

    def text(self, name, lang=None, /, **kw) -> str:
        """The text of ``name`` in ``lang`` (default: the current language), placeholders filled."""
        return tr(self.key(name), lang, **kw)

    def to_dict(self, lang=None) -> dict:
        """A plain dict (JSON) of the texts in ``lang``."""
        return {k: _text(v, lang) for k, v in self._keys.items()}


class Pairs(Sequence):
    """[(name, catalog key)] read as [(name, text in the current language)]."""

    __slots__ = ("_pairs",)

    def __init__(self, pairs):
        self._pairs = [tuple(p) for p in pairs]

    def __getitem__(self, i):
        if isinstance(i, slice):
            return [self[j] for j in range(*i.indices(len(self._pairs)))]
        name, key = self._pairs[i]
        return (name, tr(key))

    def __len__(self):
        return len(self._pairs)

    def __repr__(self):
        return f"Pairs({self._pairs!r})"

    def key_map(self) -> dict:
        """{name: catalog key} (not ``keys``: dict(pairs) must see a sequence of pairs, not a mapping)."""
        return dict(self._pairs)

    def texts(self) -> Texts:
        """The same pairs as a :class:`Texts` table (name -> text)."""
        return Texts(self.key_map())


def counted(prefix: str, n, lang=None) -> str:
    """A counted noun: ``counted("rep.n_scene", 3)`` -> tr("rep.n_scene_few", n=3).

    Every counted noun has four keys (the Arabic forms): ``<prefix>_1`` (one), ``_2`` (two),
    ``_few`` (3-10) and ``_many`` (0, 11+); the other languages simply use the plural for the last three.
    """
    n = int(n)
    form = "1" if n == 1 else "2" if n == 2 else "few" if 3 <= n <= 10 else "many"
    return tr(f"{prefix}_{form}", lang, n=n)


__all__ = ["Texts", "Pairs", "counted"]
