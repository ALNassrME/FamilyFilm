"""Cut points for the report items (docs/DESIGN.md §7.1).

``build_removals`` turns report items (start/end = scene boundaries chosen by the AI review) into
removals ``{"label", "item_ids", "V", "R", "v_kind", "r_kind", "notes"}`` on the source timeline:

* ``V`` = first removed frame, **never after the item start** (+ 0.6 frame for ms-rounded
  labels): a shot change just before the item start (``detect.scene_changes`` in [s - 1.5, s],
  the one closest to s); otherwise the keyframe at s or the frame shown at s, moved back into the
  last speech pause before s when somebody is talking at s (``detect.speech_gaps`` in
  [s - 2, s]).  ``V = 0`` (start of the movie) when the item starts within the first second.
* ``R`` = first kept frame, always a keyframe (``nal.keyframes`` in [e, e + 4]): an IDR that
  starts a new shot; else a shot-change keyframe inside a speech pause; else the first keyframe
  inside a speech pause; else a shot-change keyframe; else the first keyframe >= e.  H.264 has no
  BLA mechanism, so for H.264 these rules are applied to the IDR keyframes of the window first
  (non-IDR resume points are only taken when the window has no IDR; the cutter then proves them
  with a decode test).  ``R = None`` when the removal reaches the end of the movie
  (e >= duration - 1).
* never ``V > s + 0.6 frame`` and never ``R < e`` or ``R <= V`` (checked, ``cutter.EditError``):
  the removed content always covers the item.

Items closer than 2 s are merged first; removals whose kept piece between them would be shorter
than 1 s are merged afterwards.  ``v_kind``/``r_kind``: ``scene_cut``, ``pause``, ``keyframe``,
``frame``, ``start``, ``end`` (Arabic texts in ``cutter.KIND_AR``).
"""
from __future__ import annotations

from .. import util
from .. import i18n
from ..i18n import tr
from ..media import detect, nal

__all__ = ["build_removals", "merge_intervals", "MERGE_GAP"]

MERGE_GAP = 2.0           # s   items closer than this are removed together
V_BEFORE, V_AFTER = 1.5, 0.5   # s   shot changes are read in [s - 1.5, s + 0.5]; only those <= s count
V_TOL_FRAMES = 0.6        # frames  V may lie this far after s (labels are rounded to the ms)
GAP_BEFORE = 2.0          # s   speech-pause window [s - 2, s + 0.5]
R_WINDOW = 4.0            # s   resume keyframes searched in [e, e + 4]
START_SNAP = 1.0          # s   an item starting this close to the start removes the whole start
END_SNAP = 1.0            # s   an item ending this close to the end removes the whole end
MIN_KEEP = 1.0            # s   kept pieces shorter than this between two removals are removed too
QUIET_TAIL = 0.04         # s   a resume point must lie at least this far before speech resumes
PAUSE_MARGIN = 0.12       # s   a cut moved into a pause stays this far before speech resumes


def _label(it: dict) -> str:
    return str(it.get("title_ar") or it.get("label") or it.get("id") or "").strip()


def merge_intervals(items, duration: float, start_time: float = 0.0, pad_before: float = 0.0,
                    pad_after: float = 0.0, gap: float = MERGE_GAP, min_len: float = 0.0) -> list[dict]:
    """Report items -> sorted, padded, clamped intervals ``{"s", "e", "ids", "labels"}``; items
    closer than ``gap`` seconds (or overlapping) are merged."""
    end = start_time + float(duration or 0.0)
    ivs = []
    for it in items or []:
        try:
            s = float(it["start"]) - float(pad_before or 0.0)
            e = float(it["end"]) + float(pad_after or 0.0)
        except (KeyError, TypeError, ValueError):
            continue
        s = max(start_time, s)
        e = min(end, e) if end > start_time else e
        if e < s:
            continue
        e = max(e, s + min_len)
        ivs.append({"s": s, "e": e, "ids": [str(it["id"])] if it.get("id") else [],
                    "labels": [_label(it)] if _label(it) else []})
    ivs.sort(key=lambda x: (x["s"], x["e"]))
    out: list[dict] = []
    for iv in ivs:
        if out and iv["s"] - out[-1]["e"] < gap:
            cur = out[-1]
            cur["e"] = max(cur["e"], iv["e"])
            cur["ids"] += [i for i in iv["ids"] if i not in cur["ids"]]
            cur["labels"] += [x for x in iv["labels"] if x not in cur["labels"]]
        else:
            out.append(iv)
    return out


class _Ctx:
    def __init__(self, movie, probe):
        v = probe.get("video") or {}
        self.movie, self.probe = movie, probe
        self.codec = str(v.get("codec") or "")
        self.vstream = str(v.get("index", 0))
        self.fps = float(v.get("fps") or 0) or 24.0
        self.frame = 1.0 / self.fps
        self.t0 = float(probe.get("start_time") or 0.0)
        self.duration = float(probe.get("duration") or v.get("duration") or 0.0)
        self.end = self.t0 + self.duration
        self._scenes: list[tuple[float, float, list]] = []
        self.progress = None

    def log(self, msg):
        if self.progress is not None:
            self.progress.log(msg)

    def scenes(self, a: float, b: float) -> list[tuple[float, float]]:
        """Shot changes in [a, b] (cached by window; failures -> none)."""
        a, b = max(self.t0, a), min(self.end, b)
        if b <= a:
            return []
        for wa, wb, res in self._scenes:
            if wa <= a and b <= wb:
                return [x for x in res if a <= x[0] <= b]
        try:
            res = detect.scene_changes(self.movie, self.probe, a, b)
        except (util.FFError, OSError) as exc:
            self.log(f"cutplan: scene detection failed in [{a:.2f}, {b:.2f}]: {exc}")
            res = []
        self._scenes.append((a, b, res))
        return res

    def gaps(self, a: float, b: float) -> list[tuple[float, float]]:
        a, b = max(self.t0, a), min(self.end, b)
        if b <= a:
            return []
        try:
            return detect.speech_gaps(self.movie, self.probe, a, b)
        except (util.FFError, OSError, ValueError) as exc:
            self.log(f"cutplan: speech detection failed in [{a:.2f}, {b:.2f}]: {exc}")
            return []

    def keyframes(self, a: float, b: float) -> list[dict]:
        return [k for k in nal.keyframes(self.movie, a, min(self.end, b), self.codec, self.vstream)
                if k["pts"] >= a]

    def frame_at(self, s: float) -> float:
        """pts of the frame on screen at time ``s`` (the last displayed frame with pts <= s); ``s``
        itself when the packets cannot be read."""
        try:
            pk = nal.packets(self.movie, max(self.t0, s - 1.0), s + 0.05, self.vstream, need_dts=False,
                             margin=0.5)
        except (util.FFError, OSError, ValueError) as exc:
            self.log(f"cutplan: packets near {s:.3f} not readable: {exc}")
            return s
        shown = [p["pts"] for p in pk if not p["discard"] and p["pts"] <= s + 0.0005]
        return max(shown) if shown else s


def _frame_at(ctx, s: float) -> float:
    fn = getattr(ctx, "frame_at", None)          # test doubles may not have it
    return fn(s) if fn is not None else s


def _choose_v(ctx: _Ctx, s: float) -> tuple[float, str, list[str]]:
    """First removed frame for an interval starting at ``s``.  Never later than ``s`` (+ 0.6 frame
    for labels rounded to the millisecond): everything from the item start on is removed."""
    if s - ctx.t0 < START_SNAP:
        notes = [tr("edit.cut_from_start")] if s - ctx.t0 > ctx.frame else []
        return ctx.t0, "start", notes
    tol = V_TOL_FRAMES * ctx.frame
    # shot changes AFTER the item start would keep its beginning: only those up to s count
    sc = [x for x in ctx.scenes(s - V_BEFORE, s + V_AFTER) if x[0] <= s + tol]
    if sc:
        t = min(sc, key=lambda x: (abs(x[0] - s), -x[1]))[0]
        return t, "scene_cut", []
    kf = [k["pts"] for k in ctx.keyframes(s - tol, s + tol)]
    at = kf[0] if kf else _frame_at(ctx, s)
    kind = "keyframe" if kf else "frame"
    gaps = ctx.gaps(s - GAP_BEFORE, s + V_AFTER)
    if any(g0 <= at <= g1 or g0 <= s <= g1 for g0, g1 in gaps):
        return at, "pause", []
    before = [g for g in gaps if g[1] <= s + 1e-6]
    if before:
        g0, g1 = before[-1]
        v = max(g0 + (g1 - g0) / 2.0, g1 - PAUSE_MARGIN)
        return v, "pause", [tr("edit.cut_before_pause", sec=format(s - v, '.1f'))]
    # somebody talks at s and there is no pause just before it: cut at s itself (a pause after s
    # would keep the start of the flagged line)
    return at, kind, []


def _choose_r(ctx: _Ctx, e: float) -> tuple[float | None, str, list[str]]:
    """First kept frame (a keyframe) for an interval ending at ``e``; None = to the end."""
    if e >= ctx.end - END_SNAP:
        notes = [tr("edit.cut_to_end")] if e < ctx.end - ctx.frame else []
        return None, "end", notes
    keys = ctx.keyframes(e - 0.0005, e + R_WINDOW)
    if not keys:
        for span in (30.0, 120.0):
            keys = ctx.keyframes(e - 0.0005, e + span)
            if keys:
                return keys[0]["pts"], "keyframe", [
                    tr("edit.cut_after_no_key", sec=format(keys[0]['pts'] - e, '.1f'))]
        return None, "end", [tr("edit.cut_after_to_end")]
    # H.264 has no BLA mechanism: a splice onto a non-IDR keyframe (open GOP, recovery point)
    # carries the decoder's frame_num/POC state across the cut.  Prefer the IDRs of the window.
    if nal._codec(getattr(ctx, "codec", "") or "") == "h264":
        idr = [k for k in keys if k.get("type") == "IDR"]
        if idr:
            keys = idr
    sc = ctx.scenes(e - 0.1, keys[-1]["pts"] + 0.1)
    gaps = ctx.gaps(e - 0.5, keys[-1]["pts"] + 0.5)
    tol = 0.6 * ctx.frame

    def at_scene(k):
        return any(abs(t - k["pts"]) <= tol for t, _s in sc)

    def quiet(k):
        return any(g0 - 0.02 <= k["pts"] <= g1 - QUIET_TAIL for g0, g1 in gaps)

    for pick, kind in ((lambda k: k["type"] == "IDR" and at_scene(k), "scene_cut"),
                       (lambda k: at_scene(k) and quiet(k), "scene_cut"),
                       (quiet, "pause"),
                       (at_scene, "scene_cut")):
        hit = next((k for k in keys if pick(k)), None)
        if hit is not None:
            return hit["pts"], kind, []
    return keys[0]["pts"], "keyframe", []


def _merge_removals(a: dict, b: dict) -> dict:
    m = dict(a)
    if a["R"] is None or b["R"] is None:
        m["R"], m["r_kind"] = None, "end"
    elif b["R"] >= a["R"]:
        m["R"], m["r_kind"] = b["R"], b["r_kind"]
    m["item_ids"] = a["item_ids"] + [i for i in b["item_ids"] if i not in a["item_ids"]]
    m["label"] = i18n.list_join(dict.fromkeys(x for x in (a["label"], b["label"]) if x))
    m["item_end"] = max(a["item_end"], b["item_end"])
    m["notes"] = a["notes"] + [n for n in b["notes"] if n not in a["notes"]]
    note = tr("edit.merged_next")
    if note not in m["notes"]:
        m["notes"].append(note)
    return m


def build_removals(movie, probe, items, progress, pad_before=0.0, pad_after=0.0, *,
                   progress_span=(0.0, 1.0)) -> list[dict]:
    """Removals for the report ``items`` (dicts with ``start``/``end`` seconds, optional ``id``
    and ``title_ar``), sorted by time::

        [{"label", "item_ids", "V", "R" (None = to the end), "v_kind", "r_kind", "notes" (Arabic),
          "item_start", "item_end"}]

    ``pad_before``/``pad_after`` widen every item first.  Progress messages go to ``progress``
    (fraction moved across ``progress_span``); raises util.Cancelled when cancelled.
    """
    progress = progress or util.NullProgress()
    if not (probe or {}).get("video"):
        raise ValueError("no video stream")
    ctx = _Ctx(movie, probe)
    ctx.progress = progress
    ivs = merge_intervals(items, ctx.duration, ctx.t0, pad_before, pad_after, min_len=ctx.frame)
    lo, hi = progress_span
    out: list[dict] = []
    for n, iv in enumerate(ivs):
        progress.check_cancel()
        progress.set(fraction=lo + (hi - lo) * n / max(1, len(ivs)),
                     message_ar=tr("edit.planning_cuts", done=n + 1, total=len(ivs)))
        s, e = iv["s"], iv["e"]
        if e - s < 6.0 and s - ctx.t0 >= START_SNAP and e < ctx.end - END_SNAP:
            ctx.scenes(s - V_BEFORE, e + R_WINDOW + 0.1)          # one decode for both ends
        V, v_kind, v_notes = _choose_v(ctx, s)
        R, r_kind, r_notes = _choose_r(ctx, e)
        if V > s + V_TOL_FRAMES * ctx.frame + 1e-6 or (R is not None and (R < e - 0.001 or R <= V)):
            # an internal guarantee (the whole item is removed), checked for real -- not an assert
            from .cutter import EditError
            raise EditError(tr("edit.cut_cannot_cover"),
                            f"cut points do not cover the item [{s:.3f}, {e:.3f}]: V={V} R={R}")
        rem = {"label": i18n.list_join(iv["labels"]) or i18n.list_join(iv["ids"]), "item_ids": list(iv["ids"]),
               "V": round(V, 6), "R": None if R is None else round(R, 6), "v_kind": v_kind, "r_kind": r_kind,
               "notes": v_notes + r_notes, "item_start": round(s, 3), "item_end": round(e, 3)}
        if len(iv["ids"]) > 1:
            rem["notes"].append(tr("edit.merged_n", n=len(iv['ids'])))
        progress.log(f"cutplan {n + 1}: [{s:.3f}, {e:.3f}] -> V={V:.3f} ({v_kind}) "
                     f"R={'end' if R is None else f'{R:.3f}'} ({r_kind})")
        if out and (out[-1]["R"] is None or rem["V"] < out[-1]["R"] + MIN_KEEP):
            out[-1] = _merge_removals(out[-1], rem)
        else:
            out.append(rem)
        if out[-1]["R"] is None:
            break                                    # everything after is removed anyway
    progress.set(fraction=hi)
    return out
