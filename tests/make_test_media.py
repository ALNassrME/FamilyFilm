"""Synthetic test media for the Family Film unit tests (docs/DESIGN.md §10).

    make(kind, out_dir) -> Path        # builds <out_dir>/<kind>.mkv once, then returns the cached file
    spec(kind) -> dict                 # ground truth: scene starts, speech bursts, cues, chapters ...

Kinds:

* ``"h264_srt_ass"`` -- 60 s 1280x720 24 fps H.264 and AAC stereo in MKV.  x264 open GOP: an IDR
  forced at every scene start, non-IDR "I" keyframes (recovery point) on a 1 s grid between them,
  B-frames.  A hard scene change every 4-7 s (each scene a different lavfi pattern with a big
  "SCENE n" caption, never on the 1 s grid); audio = 230 Hz tone bursts imitating speech separated
  by pauses; an SRT ("English", default) and an ASS ("English [SDH]") track whose cues match the
  bursts; a TTF font attachment (arial.ttf, application/x-truetype-font); 3 chapters.
* ``"hevc_cra"`` -- 40 s 960x540 24 fps libx265 with open GOP (keyint 48, keyframes forced at the
  scene starts): the first keyframe is IDR, every other keyframe (scene cut or regular) is CRA --
  x265 codes forced keyframes as CRA in open-GOP mode.  AAC 5.1 whose centre channel carries the
  speech bursts while FL/FR carry continuous "music"; one SRT track.

Containers the cutter cannot cut directly (they are remuxed to MKV first), all made from the
``h264_srt_ass`` pictures and sound (same scenes, bursts and cues -> same ``spec``):

* ``"avi_xvid_bf"`` -- ``.avi``: MPEG-4 ASP (Xvid tag) with B-frames (no pts for most packets),
  keyframes at the scene starts and every 2 s, MP3 audio.
* ``"avi_h264"`` -- ``.avi``: the H.264 stream (open GOP, B-frames: no pts at all) + MP3 audio
  (the cutter refuses it early: AVI cannot give its pictures their presentation times).
* ``"avi_h264_nobf"`` -- ``.avi``: the pictures re-encoded as H.264 WITHOUT B-frames (pts = dts),
  IDR keyframes at the scene starts and every 2 s, MP3 audio.
* ``"m2ts_h264"`` -- ``.m2ts`` (Blu-ray MPEG-TS, 192-byte packets): the H.264 stream + AC-3 audio
  + a PGS subtitle track (crafted display sets at the first cues) with a 10 s timestamp offset
  (``probe["start_time"]`` ~ 11.4 s; spec times are content times: add the video stream's
  ``start_time``).
* ``"ts_h264_600"`` -- ``.ts`` (plain MPEG-TS, 188-byte packets): the H.264 stream + AAC with a
  600 s timestamp offset, like real Blu-ray / broadcast streams whose clock does not start at 0
  (``start_time`` ~ 601.4 s, far beyond the 60 s duration).
* ``"mp4_h264_24"`` -- ``.mp4`` (cut directly): the same H.264 + AAC with a video timescale of 24,
  i.e. frame times k/24 that are not whole milliseconds (6-decimal rounding cases).

The scene changes are detected exactly by ffmpeg's scene score (patterns are calm within a scene).

CLI: ``python tests/make_test_media.py [kind ...] [--out DIR]`` (default kinds: all).
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import shutil
import struct
import sys
import tempfile
import time
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from familyfilter import config, util  # noqa: E402

VERSION = 4               # part of spec(): cached media of another version are built again
FPS = 24
AUDIO_RATE = 24000

_SPECS = {
    "h264_srt_ass": {"size": (1280, 720), "durations": [5.25, 4.5, 6.75, 4.25, 6.5, 5.75, 4.5, 6.25, 5.5, 4.75, 6.0],
                     "seed": 7, "chapters": [(0.0, 20.0, "Opening"), (20.0, 40.0, "Middle"), (40.0, 60.0, "Ending")]},
    "hevc_cra": {"size": (960, 540), "durations": [5.25, 6.75, 4.5, 5.75, 6.25, 4.75, 6.75],
                 "seed": 11, "chapters": []},
}

# derived kinds: (base kind, container, file extension) -- see the module docstring
_DERIVED = {"avi_xvid_bf": ("h264_srt_ass", "avi", ".avi"),
            "avi_h264": ("h264_srt_ass", "avi", ".avi"),
            "avi_h264_nobf": ("h264_srt_ass", "avi", ".avi"),
            "m2ts_h264": ("h264_srt_ass", "mpegts", ".m2ts"),
            "ts_h264_600": ("h264_srt_ass", "mpegts", ".ts"),
            "mp4_h264_24": ("h264_srt_ass", "mov", ".mp4")}
TS_OFFSET = 10.0          # s   -output_ts_offset of the M2TS kind
TS_OFFSET_600 = 600.0     # s   -output_ts_offset of the "ts_h264_600" kind

_LINES = ["Good morning, everyone.", "We have to leave before sunset.", "Damn, that was close!",
          "Did you hear that noise?", "Keep your voice down.", "Hell, no. I'm not going back there.",
          "The road north is closed.", "Where did you put the map?", "Stay here and wait for me.",
          "I think we're being followed.", "Let's go, quickly!", "That's the last train tonight."]


def _font_path() -> Path:
    windir = os.environ.get("WINDIR") or os.environ.get("SystemRoot") or r"C:\Windows"
    return Path(windir) / "Fonts" / "arial.ttf"


def _scene_sources(w: int, h: int) -> list[str]:
    """Visually very different lavfi patterns, cheap to render and calm inside a scene (patterns
    that change wildly from frame to frame would mask the cuts in ffmpeg's scene score)."""
    s = f"s={w}x{h}:r={FPS}"
    return [f"testsrc2={s}",
            f"smptehdbars={s}",
            f"zoneplate={s}:kx2=256:ky2=256:kt=4",
            f"gradients={s}:speed=0.03:c0=0x203080:c1=0xe0a020",
            f"mandelbrot={s}:maxiter=64:end_scale=0.5",
            f"color=c=0x183018:{s},drawbox=x='{w // 8}+{w // 3}*abs(sin(t))':y={h // 3}:w={w // 4}:h={h // 3}"
            f":color=yellow@1:t=fill",
            f"colorspectrum={s}:type=all",
            f"rgbtestsrc={s}",
            f"colorchart=rate={FPS}:preset=reference:patch_size=64x64,scale={w}:{h}",
            f"life={s}:mold=10:ratio=0.1:death_color=#C83232:life_color=#00ff00",
            f"testsrc={s}"]


def _bursts(total: float, seed: int) -> list[tuple[float, float]]:
    """Deterministic speech-like bursts (1.0-2.8 s) separated by pauses (0.4-1.2 s)."""
    rnd = random.Random(seed)
    res, t = [], 0.6
    while True:
        dur = round(rnd.uniform(1.0, 2.8), 2)
        if t + dur > total - 0.6:
            break
        res.append((round(t, 2), round(t + dur, 2)))
        t = t + dur + round(rnd.uniform(0.4, 1.2), 2)
    return res


def spec(kind: str) -> dict:
    """Ground truth of a kind: size, fps, duration, scene_starts, bursts, gaps, cues, chapters
    (derived container kinds: the ground truth of their base kind + ``container``/``base``)."""
    if kind in _DERIVED:
        base, container, ext = _DERIVED[kind]
        sp = spec(base)
        sp.update(kind=kind, base=base, container=container, ext=ext,
                  chapters=[] if container != "matroska" else sp["chapters"])
        return sp
    if kind not in _SPECS:
        raise ValueError(f"unknown kind {kind!r}; known: {', '.join(list(_SPECS) + list(_DERIVED))}")
    s = _SPECS[kind]
    starts, t = [], 0.0
    for d in s["durations"]:
        starts.append(round(t, 3))
        t += d
    total = round(t, 3)
    bursts = _bursts(total, s["seed"])
    gaps = [(a[1], b[0]) for a, b in zip(bursts, bursts[1:])]
    cues = [(a, b, f"{_LINES[i % len(_LINES)]}") for i, (a, b) in enumerate(bursts)]
    return {"kind": kind, "version": VERSION, "size": list(s["size"]), "fps": FPS, "duration": total,
            "scene_starts": starts, "scene_changes": starts[1:], "bursts": bursts, "gaps": gaps, "cues": cues,
            "chapters": [list(c) for c in s["chapters"]]}


# ----------------------------------------------------------------------------- building blocks

def _video_graph(sp: dict) -> str:
    w, h = sp["size"]
    srcs = _scene_sources(w, h)
    font = str(_font_path()).replace("\\", "/").replace(":", "\\:")
    parts, labels = [], []
    for k, d in enumerate(_SPECS[sp["kind"]]["durations"]):
        frames = int(round(d * FPS))
        caption = (f"drawtext=fontfile='{font}':text='SCENE {k + 1}':x=(w-tw)/2:y=h-th-{h // 12}:"
                   f"fontsize={h // 9}:fontcolor=white:box=1:boxcolor=black@0.6")
        parts.append(f"{srcs[k % len(srcs)]},trim=end_frame={frames},setpts=PTS-STARTPTS,"
                     f"format=yuv420p,setsar=1,{caption}[v{k}]")
        labels.append(f"[v{k}]")
    n = len(labels)
    return ";".join(parts) + ";" + "".join(labels) + f"concat=n={n}:v=1:a=0,format=yuv420p[v]"


def _write_wav(path: Path, sp: dict, channels: int) -> None:
    """Speech-like tone bursts (+ faint noise); for 6 channels the bursts are on FC only and FL/FR
    carry a continuous quieter chord ("music")."""
    rnd = random.Random(1234)
    n = int(round(sp["duration"] * AUDIO_RATE))
    env = bytearray(n)
    for a, b in sp["bursts"]:
        for i in range(int(a * AUDIO_RATE), min(n, int(b * AUDIO_RATE))):
            env[i] = 1
    two_pi = 2 * math.pi
    frames = bytearray()
    pack = struct.Struct("<" + "h" * channels).pack
    for i in range(n):
        t = i / AUDIO_RATE
        noise = (rnd.random() - 0.5) * 0.003
        speech = 0.0
        if env[i]:
            speech = 0.45 * math.sin(two_pi * 230 * t) * (0.75 + 0.25 * math.sin(two_pi * 5 * t))
        if channels == 1:
            vals = (speech + noise,)
        elif channels == 2:
            vals = (speech + noise, speech + noise * 0.9)
        else:                         # 5.1: FL FR FC LFE BL BR
            music = 0.12 * (math.sin(two_pi * 440 * t) + math.sin(two_pi * 660 * t))
            vals = (music + noise, music - noise, speech + noise, 0.0, noise * 0.5, -noise * 0.5)
        frames += pack(*(max(-32767, min(32767, int(v * 32767))) for v in vals))
    with wave.open(str(path), "wb") as wv:
        wv.setnchannels(channels)
        wv.setsampwidth(2)
        wv.setframerate(AUDIO_RATE)
        wv.writeframes(bytes(frames))


def _srt_time(t: float) -> str:
    ms = int(round(t * 1000))
    return f"{ms // 3600000:02d}:{ms % 3600000 // 60000:02d}:{ms % 60000 // 1000:02d},{ms % 1000:03d}"


def _ass_time(t: float) -> str:
    cs = int(round(t * 100))
    return f"{cs // 360000}:{cs % 360000 // 6000:02d}:{cs % 6000 // 100:02d}.{cs % 100:02d}"


def _write_srt(path: Path, cues) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        for n, (a, b, text) in enumerate(cues, 1):
            f.write(f"{n}\n{_srt_time(a)} --> {_srt_time(b)}\n{text}\n\n")


def _write_ass(path: Path, cues, w: int, h: int) -> None:
    head = ["[Script Info]", "; synthetic test subtitles", "ScriptType: v4.00+", f"PlayResX: {w}", f"PlayResY: {h}",
            "WrapStyle: 0", "ScaledBorderAndShadow: yes", "",
            "[V4+ Styles]",
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, "
            "Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, "
            "MarginL, MarginR, MarginV, Encoding",
            "Style: Default,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H64000000,0,0,0,0,100,100,0,0,1,2,1,2,"
            "20,20,30,1", "",
            "[Events]",
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"]
    lines = []
    for n, (a, b, text) in enumerate(cues):
        body = text if n % 4 else "{\\i1}" + text + "{\\i0}"
        if n % 5 == 2:
            body = "[NOISE] " + body
        lines.append(f"Dialogue: 0,{_ass_time(a)},{_ass_time(b)},Default,,0,0,0,,{body}")
    path.write_text("\n".join(head + lines) + "\n", encoding="utf-8", newline="\n")


def _write_chapters(path: Path, title: str, chapters) -> None:
    lines = [";FFMETADATA1", f"title={title}"]
    for a, b, name in chapters:
        lines += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={int(round(a * 1000))}", f"END={int(round(b * 1000))}",
                  f"title={name}"]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


def _force_list(sp: dict) -> str:
    """-force_key_frames list: a keyframe (IDR via -forced-idr) at every scene change."""
    return ",".join(f"{t:.3f}" for t in sp["scene_changes"])


def _run(args) -> None:
    rc, _out, err = util.run_text(args, timeout=1800)
    if rc != 0:
        raise util.FFError("test media encoding failed", err[-3000:])


# ----------------------------------------------------------------------------- kinds

def _build_h264(sp: dict, work: Path, out: Path) -> None:
    ff = config.require_ffmpeg()[0]
    w, h = sp["size"]
    wav, srt, ass, meta = work / "audio.wav", work / "subs.srt", work / "subs.ass", work / "chapters.txt"
    font = work / "arial.ttf"
    _write_wav(wav, sp, 2)
    _write_srt(srt, sp["cues"])
    _write_ass(ass, sp["cues"], w, h)
    _write_chapters(meta, "Family Film synthetic H.264", sp["chapters"])
    shutil.copyfile(_font_path(), font)
    _run([ff, "-hide_banner", "-nostdin", "-v", "error", "-y",
          "-filter_complex", _video_graph(sp),
          "-i", wav, "-i", srt, "-i", ass, "-i", meta,
          "-map", "[v]", "-map", "0:a", "-map", "1:s", "-map", "2:s",
          "-map_metadata", "3", "-map_chapters", "3",
          "-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-g", str(FPS), "-keyint_min", "1",
          "-sc_threshold", "0", "-bf", "2", "-x264-params", "open-gop=1", "-forced-idr", "1",
          "-force_key_frames", _force_list(sp), "-pix_fmt", "yuv420p",
          "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2",
          "-c:s", "copy",
          "-metadata:s:v:0", "language=eng",
          "-metadata:s:a:0", "language=eng", "-metadata:s:a:0", "title=English Stereo", "-disposition:a:0", "default",
          "-metadata:s:s:0", "language=eng", "-metadata:s:s:0", "title=English", "-disposition:s:0", "default",
          "-metadata:s:s:1", "language=eng", "-metadata:s:s:1", "title=English [SDH]", "-disposition:s:1", "0",
          "-attach", font, "-metadata:s:t:0", "mimetype=application/x-truetype-font",
          "-metadata:s:t:0", "filename=arial.ttf",
          out])


def _build_hevc(sp: dict, work: Path, out: Path) -> None:
    ff = config.require_ffmpeg()[0]
    wav, srt = work / "audio.wav", work / "subs.srt"
    _write_wav(wav, sp, 6)
    _write_srt(srt, sp["cues"])
    _run([ff, "-hide_banner", "-nostdin", "-v", "error", "-y",
          "-filter_complex", _video_graph(sp),
          "-i", wav, "-i", srt,
          "-map", "[v]", "-map", "0:a", "-map", "1:s",
          "-c:v", "libx265", "-preset", "superfast", "-forced-idr", "1", "-force_key_frames", _force_list(sp),
          "-x265-params", "keyint=48:min-keyint=1:open-gop=1:scenecut=0:log-level=error", "-pix_fmt", "yuv420p",
          "-c:a", "aac", "-b:a", "256k", "-ar", "48000", "-ch_layout", "5.1",
          "-c:s", "copy",
          "-metadata", "title=Family Film synthetic HEVC open GOP",
          "-metadata:s:v:0", "language=eng",
          "-metadata:s:a:0", "language=eng", "-metadata:s:a:0", "title=English 5.1", "-disposition:a:0", "default",
          "-metadata:s:s:0", "language=eng", "-metadata:s:s:0", "title=English", "-disposition:s:0", "default",
          out])


_BUILDERS = {"h264_srt_ass": _build_h264, "hevc_cra": _build_hevc}


# ---- PGS (crafted display sets: one small bitmap object per cue) for the MPEG-TS kind

def _pg(pts: int, typ: int, payload: bytes = b"") -> bytes:
    return b"PG" + struct.pack(">II", pts, pts) + bytes([typ]) + struct.pack(">H", len(payload)) + payload


def _display_set(t: float, comp: int, show: bool, w: int, h: int) -> bytes:
    p = int(round(t * 90000))
    pcs = struct.pack(">HHBHBBBB", w, h, 0x10, comp, 0x80 if show else 0x00, 0, 0, 1 if show else 0)
    if show:
        pcs += struct.pack(">HBBHH", 0, 0, 0, 10, h - 40)
    wds = bytes([1]) + struct.pack(">BHHHH", 0, 10, h - 40, 64, 16)
    out = _pg(p, 0x16, pcs) + _pg(p, 0x17, wds)
    if show:
        rle = (bytes([1] * 64) + bytes([0, 0])) * 16          # 16 lines of 64 pixels of colour 1
        out += _pg(p, 0x14, bytes([0, 0, 1, 235, 128, 128, 255]))
        out += _pg(p, 0x15, struct.pack(">HBB", 0, 0, 0xC0) + (len(rle) + 4).to_bytes(3, "big")
                   + struct.pack(">HH", 64, 16) + rle)
    return out + _pg(p, 0x80)


def _write_sup(path: Path, cues, w: int, h: int) -> None:
    data = b""
    for n, (a, b, _text) in enumerate(cues):
        data += _display_set(a, 2 * n, True, w, h) + _display_set(b, 2 * n + 1, False, w, h)
    path.write_bytes(data)


def _key_times(sp: dict, every: float) -> str:
    """Scene starts plus a regular grid (``every`` s) as a -force_key_frames list."""
    times = set(sp["scene_changes"])
    t = every
    while t < sp["duration"]:
        if all(abs(t - x) > 0.5 for x in times):
            times.add(round(t, 3))
        t += every
    return ",".join(f"{x:.3f}" for x in sorted(times))


def _build_derived(kind: str, sp: dict, base: Path, work: Path, out: Path) -> None:
    ff = config.require_ffmpeg()[0]
    common = [ff, "-hide_banner", "-nostdin", "-v", "error", "-y"]
    if kind == "avi_xvid_bf":
        _run(common + ["-i", base, "-map", "0:v", "-map", "0:a",
                       "-c:v", "mpeg4", "-vtag", "XVID", "-qscale:v", "4", "-bf", "2", "-flags", "+cgop", "-sc_threshold", "1000000000",
                       "-g", "300", "-force_key_frames", _key_times(sp, 2.0),
                       "-c:a", "libmp3lame", "-b:a", "128k", "-ar", "48000", out])
    elif kind == "avi_h264":
        _run(common + ["-i", base, "-map", "0:v", "-map", "0:a", "-c:v", "copy", "-bsf:v", "h264_mp4toannexb",
                       "-c:a", "libmp3lame", "-b:a", "128k", "-ar", "48000", out])
    elif kind == "avi_h264_nobf":
        _run(common + ["-i", base, "-map", "0:v", "-map", "0:a",
                       "-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-bf", "0", "-g", "48",
                       "-keyint_min", "1", "-sc_threshold", "0", "-forced-idr", "1",
                       "-force_key_frames", _key_times(sp, 2.0), "-pix_fmt", "yuv420p",
                       "-c:a", "libmp3lame", "-b:a", "128k", "-ar", "48000", out])
    elif kind == "ts_h264_600":
        _run(common + ["-copyts", "-i", base, "-map", "0:v", "-map", "0:a", "-c", "copy",
                       "-metadata:s:a:0", "language=eng", "-output_ts_offset", f"{TS_OFFSET_600:.3f}",
                       "-f", "mpegts", out])
    elif kind == "m2ts_h264":
        w, h = sp["size"]
        sup = work / "subs.sup"
        _write_sup(sup, sp["cues"][:12], w, h)
        # -copyts keeps the PGS times relative to the picture; M2TS mode muxes PGS as Blu-ray PGS
        _run(common + ["-copyts", "-i", base, "-f", "sup", "-i", sup, "-map", "0:v", "-map", "0:a", "-map", "1:s",
                       "-c:v", "copy", "-c:a", "ac3", "-b:a", "192k", "-c:s", "copy",
                       "-metadata:s:a:0", "language=eng", "-metadata:s:s:0", "language=eng",
                       "-output_ts_offset", f"{TS_OFFSET:.3f}", "-f", "mpegts", "-mpegts_m2ts_mode", "1", out])
    elif kind == "mp4_h264_24":
        _run(common + ["-i", base, "-map", "0:v", "-map", "0:a", "-c", "copy", "-video_track_timescale", "24",
                       "-movflags", "+faststart", out])
    else:
        raise ValueError(kind)


def make(kind: str, out_dir) -> Path:
    """Create (once) and return ``<out_dir>/<kind>.mkv`` (``.avi`` / ``.m2ts`` for the derived
    container kinds); ``<kind>.json`` next to it holds spec(kind)."""
    sp = spec(kind)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    ext = sp.get("ext") or ".mkv"
    out, side = out_dir / f"{kind}{ext}", out_dir / f"{kind}.json"
    want = json.loads(json.dumps(sp))

    def ready() -> bool:
        return out.is_file() and out.stat().st_size > 0 and util.read_json(side) == want

    if ready():
        return out
    base = make(sp["base"], out_dir) if kind in _DERIVED else None
    work = Path(tempfile.mkdtemp(prefix=f"ffmedia_{kind}_", dir=out_dir))
    try:
        tmp = work / f"{kind}{ext}"
        if base is not None:
            _build_derived(kind, sp, base, work, tmp)
        else:
            _BUILDERS[kind](sp, work, tmp)
        try:
            os.replace(tmp, out)
        except PermissionError:          # another test run built it first and has it open (Windows)
            for _ in range(50):
                if ready():
                    return out
                time.sleep(0.2)
            raise
        util.write_json(side, sp)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Create synthetic Family Film test media.")
    ap.add_argument("kinds", nargs="*", default=list(_SPECS) + list(_DERIVED),
                    help=f"kinds to build ({', '.join(list(_SPECS) + list(_DERIVED))})")
    ap.add_argument("--out", default=str(Path(tempfile.gettempdir()) / "familyfilter_test_media"),
                    help="output folder (cache)")
    args = ap.parse_args(argv)
    for kind in args.kinds:
        print(make(kind, args.out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
