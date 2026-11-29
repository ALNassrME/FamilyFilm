"""Shot changes and speech pauses around a cut point (docs/DESIGN.md §3.4).

Proven with the prototypes cutprobe (scene scores) and rms (centre-channel loudness), DESIGN.md introduction.
All times are source timestamps in seconds (the same timeline as the keyframe labels).
"""
from __future__ import annotations

import array
import math
import re
import sys

from .. import config, util

SAMPLE_RATE = 16000
SILENCE_DB = -99.0

_PTS_RE = re.compile(r"pts_time:\s*(-?[0-9.]+(?:e[-+]?\d+)?)")
_SCORE_RE = re.compile(r"lavfi\.scene_score=\s*(-?[0-9.]+(?:e[-+]?\d+)?)")

# ffmpeg standard channel layouts that have a front-centre (FC) channel
_FC_LAYOUTS = {"mono", "3.0", "4.0", "3.1", "4.1", "5.0", "5.0(side)", "5.1", "5.1(side)", "6.0", "3.1.2",
               "hexagonal", "6.1", "6.1(back)", "7.0", "7.0(front)", "7.1", "7.1(wide)", "7.1(wide-side)",
               "7.1(top)", "5.1.2", "5.1.2(back)", "octagonal", "5.1.4", "7.1.2", "7.1.4", "7.2.3", "9.1.4",
               "9.1.6", "hexadecagonal", "22.2"}


def _ffmpeg():
    return config.require_ffmpeg()[0]


def _t0(probe) -> float:
    """Container start time: ffmpeg's input -ss/-to are relative to it."""
    try:
        return float(probe.get("start_time") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _video_map(probe) -> str:
    v = probe.get("video") or {}
    if v.get("index") is None:
        raise util.FFError("no video stream")
    return f"0:{v['index']}"


def scene_changes(movie, probe, a, b, threshold=0.12) -> list[tuple[float, float]]:
    """Shot changes in [a, b]: ``[(t, score), ...]`` with score >= threshold, t = first frame of the new shot.

    Decodes from ``a - 2`` (so the frame at ``a`` has a predecessor) using **input** -ss/-t with
    -copyts -- an output -t combined with -copyts stops at once (proven bug).
    """
    a, b = float(a), float(b)
    t0 = _t0(probe)
    ss = max(t0, a - 2.0)
    dur = b - ss + 0.2
    if dur <= 0:
        return []
    args = [_ffmpeg(), "-hide_banner", "-nostdin", "-v", "error", "-nostats",
            "-ss", f"{ss - t0:.6f}", "-t", f"{dur:.6f}", "-copyts", "-i", str(movie),
            "-map", _video_map(probe), "-an", "-sn", "-dn",
            "-vf", "scale=480:-2,select='gte(scene\\,0)',metadata=print:key=lavfi.scene_score:file=-",
            "-f", "null", "-"]
    rc, out, err = util.run_text(args, timeout=1800)
    if rc != 0 and not out:
        raise util.FFError("scene detection failed", err[-3000:])
    res, cur = [], None
    for line in out.splitlines():
        m = _PTS_RE.search(line)
        if m:
            cur = float(m.group(1))
            continue
        m = _SCORE_RE.search(line)
        if m and cur is not None:
            score = float(m.group(1))
            if a <= cur <= b and score >= threshold:
                res.append((round(cur, 6), round(score, 4)))
            cur = None
    return res


# ----------------------------------------------------------------------------- audio

def default_audio(probe) -> dict | None:
    """The track to listen to: first audio stream with the most channels among default/English
    tracks (any track when there is neither); commentary tracks only as a last resort."""
    audio = list(probe.get("audio") or [])
    if not audio:
        return None
    pool = [s for s in audio if (s.get("default") or s.get("language") == "eng") and not s.get("commentary")]
    if not pool:
        pool = [s for s in audio if not s.get("commentary")] or audio
    best = pool[0]
    for s in pool[1:]:
        if (s.get("channels") or 0) > (best.get("channels") or 0):
            best = s
    return best


def _find_audio(probe, audio_index) -> dict | None:
    """`audio_index` is the absolute stream index (as probe()["audio"][k]["index"]); a value that is
    no audio stream's index but a valid position in probe()["audio"] is taken as relative index."""
    audio = list(probe.get("audio") or [])
    if audio_index is None:
        return default_audio(probe)
    for s in audio:
        if s.get("index") == audio_index:
            return s
    if isinstance(audio_index, int) and 0 <= audio_index < len(audio):
        return audio[audio_index]
    raise ValueError(f"no audio stream {audio_index}")


def has_center(layout: str, channels: int) -> bool:
    """True when the channel layout has a front-centre channel (FC)."""
    lay = (layout or "").strip().lower()
    if lay:
        if lay in _FC_LAYOUTS:
            return True
        return "fc" in re.split(r"[^a-z0-9]+", lay)       # custom layouts such as "FL+FR+FC+LFE"
    return channels == 1 or channels >= 6                  # ffmpeg's default layouts (mono, 5.1, 7.1 ...)


def _pan(stream: dict, center: bool) -> str:
    ch = int(stream.get("channels") or 0)
    if center:
        return "pan=mono|c0=FC"
    if ch >= 2:
        return "pan=mono|c0=0.5*c0+0.5*c1"
    return "pan=mono|c0=c0"


def _rms_db(samples, step_ms: int, a: float) -> list[tuple[float, float]]:
    w = max(1, SAMPLE_RATE * int(step_ms) // 1000)
    res = []
    for i in range(0, len(samples) - w + 1, w):
        seg = samples[i:i + w]
        r = math.sqrt(math.sumprod(seg, seg) / w) / 32768.0
        db = 20.0 * math.log10(r) if r > 0 else SILENCE_DB
        res.append((round(a + i / SAMPLE_RATE, 4), round(max(db, SILENCE_DB), 2)))
    return res


def speech_envelope(movie, probe, a, b, step_ms=40, audio_index=None) -> list[tuple[float, float]]:
    """Loudness of the dialogue channel in [a, b]: ``[(t, dbfs), ...]`` every `step_ms` (t = window start).

    Track: `audio_index` (absolute stream index) or default_audio() -- the first stream with the
    most channels among default/English tracks.  The centre channel (``pan=mono|c0=FC``) when the
    layout has one, else the mean of the first two channels; resampled to 16 kHz s16le (late-starting
    audio is padded with silence so times stay aligned); RMS per window in dBFS (-99 = digital silence).
    """
    a, b = float(a), float(b)
    t0 = _t0(probe)
    a = max(a, t0)
    if b - a <= 0:
        return []
    stream = _find_audio(probe, audio_index)
    if stream is None:
        return []
    center = has_center(stream.get("layout", ""), int(stream.get("channels") or 0))
    pans = [_pan(stream, True), _pan(stream, False)] if center else [_pan(stream, False)]
    raw, err = None, ""
    for pan in pans:      # a wrong layout guess makes the FC pan fail: fall back to the first two channels
        af = f"{pan},aresample={SAMPLE_RATE}:async=1:first_pts=0"
        args = [_ffmpeg(), "-hide_banner", "-nostdin", "-v", "error", "-ss", f"{a - t0:.6f}", "-t", f"{b - a:.6f}",
                "-i", str(movie), "-map", f"0:{stream['index']}", "-vn", "-sn", "-dn", "-af", af,
                "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "s16le", "-"]
        cp = util.run(args, timeout=1800)
        if cp.returncode == 0:
            raw = cp.stdout
            break
        err = cp.stderr.decode("utf-8", "replace")[-3000:]
    if raw is None:
        raise util.FFError("audio decoding failed", err)
    samples = array.array("h")
    samples.frombytes(raw[:len(raw) // 2 * 2])
    if sys.byteorder == "big":
        samples.byteswap()
    return _rms_db(samples, step_ms, a)


def gaps_from_envelope(env, step_ms=40, min_gap=0.16, margin_db=8.0, floor_db=-45.0, percentile=15.0
                       ) -> list[tuple[float, float]]:
    """Pauses in a loudness envelope: windows below ``max(noise_floor + margin_db, floor_db)``
    lasting >= `min_gap` seconds, noise_floor = the `percentile` of the envelope values."""
    if not env:
        return []
    step = int(step_ms) / 1000.0
    vals = sorted(d for _t, d in env)
    k = min(len(vals) - 1, max(0, int(round(percentile / 100.0 * (len(vals) - 1)))))
    thr = max(vals[k] + margin_db, floor_db)
    gaps, cur = [], None
    for t, d in env:
        if d < thr:
            cur = [t, t + step] if cur is None else [cur[0], t + step]
        else:
            if cur and cur[1] - cur[0] >= min_gap - 1e-6:
                gaps.append((round(cur[0], 3), round(cur[1], 3)))
            cur = None
    if cur and cur[1] - cur[0] >= min_gap - 1e-6:
        gaps.append((round(cur[0], 3), round(cur[1], 3)))
    return gaps


def speech_gaps(movie, probe, a, b, *, step_ms=40, audio_index=None, min_gap=0.16) -> list[tuple[float, float]]:
    """Speech pauses in [a, b] ``[(start, end), ...]`` derived from speech_envelope():
    windows below ``max(noise_floor + 8 dB, -45 dB)`` for >= 160 ms (noise_floor = 15th percentile)."""
    env = speech_envelope(movie, probe, a, b, step_ms=step_ms, audio_index=audio_index)
    return gaps_from_envelope(env, step_ms=step_ms, min_gap=min_gap)
