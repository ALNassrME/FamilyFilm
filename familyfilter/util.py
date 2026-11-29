"""Shared helpers: time formatting, subprocess wrappers (Windows-safe), progress tracking, JSON IO.

Contract (docs/DESIGN.md §2): keep these names and signatures stable.
"""
from __future__ import annotations

import collections
import hashlib
import json
import os
import re
import subprocess
import threading
import time
import traceback
from pathlib import Path

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
RLE = "‫"  # RIGHT-TO-LEFT EMBEDDING, the usual prefix of RTL subtitle lines
RTL_LANGS = {"ar", "fa", "ur", "he", "ps", "ku", "sd", "ug", "yi", "dv"}


# ----------------------------------------------------------------------------- time

def hms(t: float) -> str:
    """Seconds -> 'H:MM:SS' (rounded to the nearest second)."""
    t = max(0, int(round(float(t))))
    return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}"


def hms_ms(t: float) -> str:
    """Seconds -> 'H:MM:SS.mmm'."""
    ms = max(0, int(round(float(t) * 1000)))
    return f"{ms // 3600000}:{ms % 3600000 // 60000:02d}:{ms % 60000 // 1000:02d}.{ms % 1000:03d}"


_TIME_RE = re.compile(r"^\s*(?:(\d+):)?(?:(\d+):)?(\d+(?:[.,]\d+)?)\s*$")


def parse_time(value) -> float:
    """'1:02:03.5', '02:03', '62.5', 62.5 -> seconds. Raises ValueError on garbage."""
    if isinstance(value, (int, float)):
        return float(value)
    m = _TIME_RE.match(str(value))
    if not m:
        raise ValueError(f"not a time: {value!r}")
    a, b, c = m.groups()
    sec = float(c.replace(",", "."))
    if a is not None and b is not None:
        return int(a) * 3600 + int(b) * 60 + sec
    if a is not None:
        return int(a) * 60 + sec
    return sec


# ----------------------------------------------------------------------------- processes

class FFError(RuntimeError):
    """A tool (ffmpeg, ffprobe, claude ...) failed. `.stderr_tail` holds the end of its stderr."""

    def __init__(self, message: str, stderr_tail: str = ""):
        super().__init__(message + (f"\n{stderr_tail}" if stderr_tail else ""))
        self.stderr_tail = stderr_tail


def _popen_kwargs(cwd=None, env=None) -> dict:
    kw = {"cwd": str(cwd) if cwd else None, "env": env}
    if os.name == "nt":
        kw["creationflags"] = CREATE_NO_WINDOW
    return kw


def run(args, *, timeout=None, input_bytes: bytes | None = None, cwd=None, check: bool = False,
        env=None) -> subprocess.CompletedProcess:
    """Run a command (list of args, never a shell string). stdout/stderr are bytes."""
    args = [str(a) for a in args]
    cp = subprocess.run(args, input=input_bytes, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        timeout=timeout, **_popen_kwargs(cwd, env))
    if check and cp.returncode != 0:
        tail = cp.stderr.decode("utf-8", "replace")[-3000:]
        raise FFError(f"command failed ({cp.returncode}): {Path(args[0]).name}", tail)
    return cp


def run_text(args, **kw) -> tuple[int, str, str]:
    """Like run() but decodes stdout/stderr as UTF-8 (errors replaced)."""
    cp = run(args, **kw)
    return cp.returncode, cp.stdout.decode("utf-8", "replace"), cp.stderr.decode("utf-8", "replace")


def popen(args, *, cwd=None, env=None, stdin=None, stdout=subprocess.PIPE, stderr=subprocess.PIPE
          ) -> subprocess.Popen:
    """Start a background process without a console window."""
    return subprocess.Popen([str(a) for a in args], stdin=stdin, stdout=stdout, stderr=stderr,
                            **_popen_kwargs(cwd, env))


# ----------------------------------------------------------------------------- progress

class Cancelled(Exception):
    """Raised by Progress.check_cancel() when the user cancelled the job."""


class Progress:
    """Thread-safe progress of one background job, polled by the web UI.

    stage:      short English key of the current stage ("keyframes", "sheet_scan", ...)
    stages:     optional ordered list of (key, Arabic label) for the UI checklist
    fraction:   0..1 progress of the whole job
    message_ar: current Arabic status line
    """

    def __init__(self, kind: str = "", stages: list[tuple[str, str]] | None = None):
        self.kind = kind
        self.stages = list(stages or [])
        self.stage = ""
        self.fraction = 0.0
        self.message_ar = ""
        self.state = "running"          # running | done | error | cancelled
        self.error_ar = ""
        self.error_detail = ""
        self.result = None
        self.started = time.time()
        self.finished = None
        self._logs = collections.deque(maxlen=800)
        self._cancel = threading.Event()
        self._lock = threading.Lock()

    # -- updates
    def set(self, stage: str | None = None, fraction: float | None = None, message_ar: str | None = None):
        with self._lock:
            if stage is not None:
                self.stage = stage
            if fraction is not None:
                self.fraction = max(0.0, min(1.0, float(fraction)))
            if message_ar is not None:
                self.message_ar = message_ar

    def log(self, msg: str):
        with self._lock:
            self._logs.append(f"{time.strftime('%H:%M:%S')} {msg}")

    def done(self, result=None):
        with self._lock:
            self.state, self.result, self.fraction, self.finished = "done", result, 1.0, time.time()

    def fail(self, error_ar: str, exc: BaseException | None = None):
        with self._lock:
            self.state, self.error_ar, self.finished = "error", error_ar, time.time()
            if exc is not None:
                self.error_detail = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))[-6000:]
        self.log(f"ERROR: {error_ar}")

    # -- cancellation
    def cancel(self):
        self._cancel.set()

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def check_cancel(self):
        if self._cancel.is_set():
            with self._lock:
                self.state, self.finished = "cancelled", time.time()
            raise Cancelled()

    def to_dict(self) -> dict:
        with self._lock:
            return {"kind": self.kind, "stage": self.stage, "stages": self.stages,
                    "fraction": round(self.fraction, 4), "message_ar": self.message_ar,
                    "state": self.state, "error_ar": self.error_ar, "error_detail": self.error_detail,
                    "logs": list(self._logs)[-200:], "started": self.started, "finished": self.finished,
                    "elapsed": round((self.finished or time.time()) - self.started, 1),
                    "result": self.result}


class NullProgress(Progress):
    """Progress sink for scripts/tests."""

    def __init__(self, echo: bool = False):
        super().__init__("null")
        self.echo = echo

    def log(self, msg: str):
        super().log(msg)
        if self.echo:
            print(msg, flush=True)


# ----------------------------------------------------------------------------- files

def write_json(path, obj) -> None:
    """Atomic UTF-8 JSON write (pretty, non-ASCII kept)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def read_json(path, default=None):
    path = Path(path)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def sha1_file_id(path) -> str:
    """Stable job id for a movie: sha1 of absolute path + size + mtime (12 hex chars)."""
    p = Path(path).resolve()
    st = p.stat()
    key = f"{str(p).lower()}|{st.st_size}|{int(st.st_mtime)}"
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]


def rle_lines(text: str) -> str:
    """Prefix every line with U+202B so RTL subtitles render punctuation correctly everywhere."""
    return "\n".join(RLE + line.lstrip(RLE) for line in text.split("\n"))


def human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TB"


def ffconcat_quote(path) -> str:
    """Quote a path for an ffconcat 'file' line."""
    return "'" + str(path).replace("\\", "/").replace("'", "'\\''") + "'"
