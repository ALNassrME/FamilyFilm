"""AI engines (docs/DESIGN.md §5.1).

* ``AnthropicEngine`` - the Claude API through the ``anthropic`` SDK (imported lazily, so the program
  runs without it when the CLI engine is used).
* ``ClaudeCliEngine`` - the user's Claude subscription through the Claude Code CLI (``claude -p``).
* ``MockEngine``      - canned answers for tests and the demo mode.

``make_engine(cfg, ai_log_dir)`` builds the engine chosen in the settings. ``Engine.run`` returns the
JSON answer validated against the given schema; it retries transient failures and raises
``RefusalError``, ``NotConfigured`` or ``EngineError`` - each with an Arabic ``message_ar`` for the UI
and an English ``detail``.

With an ``ai_log_dir`` (the job's ``ai/`` folder) every call is logged as ``NNNN_<tag>.json`` (request
text, image names and sizes, attempts, usage and answer - never image bytes or the API key), and each
validated answer is cached in ``ai/cache/`` keyed by the full request (engine, model, effort, texts,
schema, image contents), so an interrupted review resumes without paying twice.

Engines are safe to share between the threads of a ``ThreadPoolExecutor`` (``max_parallel`` workers).
"""
from __future__ import annotations

import base64
import copy
import hashlib
import importlib
import json
import logging
import math
import os
import random
import re
import shutil
import subprocess
import tempfile
import threading
import time
from email.utils import parsedate_to_datetime
from pathlib import Path

from .. import config, util, winsec
from ..i18n_lazy import Texts
from . import schemas

log = logging.getLogger("familyfilter.ai")
log.addHandler(logging.NullHandler())   # the app configures handlers; no stderr noise otherwise

EFFORTS = ("low", "medium", "high", "xhigh", "max")
FALLBACK_BETA = "server-side-fallback-2026-07-01"
# models that accept server-side refusal fallbacks (fallbacks="default")
FALLBACK_MODELS = ("claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5", "claude-fable-5-2",
                   "claude-fable-5-1", "claude-mythos-5-2", "claude-mythos-5-1")
MAX_OUTPUT_TOKENS = 128000
CLI_TIMEOUT = 20 * 60            # seconds per Claude Code request
CLI_SYSTEM_ARG_MAX = 24000       # longer system prompts go through --system-prompt-file

# USD per million tokens: (input, output, cache read); 5-minute cache writes cost 1.25 x input.
PRICES = {
    "claude-opus-5-5": (4.00, 20.00, 0.20),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
    "claude-fable-5-2": (8.00, 40.00, 0.20),
    "claude-mythos-5-2": (8.00, 40.00, 0.20),
    "claude-fable-5-1": (10.00, 50.00, 1.00),
    "claude-mythos-5-1": (10.00, 50.00, 1.00),
    "claude-fable-5": (10.00, 50.00, 1.00),
    "claude-opus-5": (5.00, 25.00, 0.50),
    "claude-opus-4-8": (5.00, 25.00, 0.50),
    "claude-opus-4-7": (5.00, 25.00, 0.50),
    "claude-opus-4-6": (5.00, 25.00, 0.50),
    "claude-sonnet-5": (2.00, 10.00, 0.20),
    "claude-sonnet-4-6": (3.00, 15.00, 0.30),
    "claude-haiku-4-5": (1.00, 5.00, 0.10),
}
MODEL_ALIASES = {"opus": "claude-opus-5-5", "sonnet": "claude-sonnet-5-5", "haiku": "claude-haiku-5-5"}

AR = Texts({
    "no_key": "ai.no_key",
    "bad_key": "ai.bad_key",
    "no_permission": "ai.no_permission",
    "sdk_missing": "ai.sdk_missing",
    "model_not_found": "ai.model_not_found",
    "rate_limit": "ai.rate_limit",
    "spend_limit": "ai.spend_limit",
    "server": "ai.server",
    "connection": "ai.connection",
    "bad_request": "ai.bad_request",
    "api_error": "ai.api_error",
    "refusal": "ai.refusal",
    "max_tokens": "ai.max_tokens",
    "invalid": "ai.invalid",
    "image_missing": "ai.image_missing",
    "unexpected": "ai.unexpected",
    "check_ok_api": "ai.check_ok_api",
    "check_busy_api": "ai.check_busy_api",
    "cli_missing": "ai.cli_missing",
    "cli_login": "ai.cli_login",
    "cli_ok": "ai.cli_ok",
    "cli_limit": "ai.cli_limit",
    "cli_credits": "ai.cli_credits",
    "cli_outdated": "ai.cli_outdated",
    "cli_timeout": "ai.cli_timeout",
    "cli_failed": "ai.cli_failed",
    "cli_status": "ai.cli_status",
    "mock": "ai.mock",
    "unknown_engine": "ai.unknown_engine",
})
AUTH_METHODS_AR = Texts({"claude.ai": "ai.method_subscription", "oauth_token": "ai.method_subscription", "oauth": "ai.method_subscription",
                   "console": "ai.method_console", "api_key": "ai.method_api_key", "apiKey": "ai.method_api_key"})


# ----------------------------------------------------------------------------- errors

class EngineError(Exception):
    """An AI request failed. ``message_ar`` is shown in the UI; ``detail`` is technical (English)."""

    def __init__(self, message_ar: str, detail: str = ""):
        super().__init__(detail or message_ar)
        self.message_ar = message_ar
        self.detail = detail


class RefusalError(EngineError):
    """Claude declined the request (stop_reason "refusal"); ``category`` from stop_details if known."""

    def __init__(self, message_ar: str | None = None, detail: str = "", *, category: str | None = None):
        super().__init__(message_ar or AR["refusal"], detail)
        self.category = category


class NotConfigured(EngineError):
    """The engine cannot work yet: missing/invalid API key, SDK or CLI missing, CLI not logged in."""


# ----------------------------------------------------------------------------- pricing helpers

def price_for(model: str) -> tuple[float, float, float]:
    """(input, output, cache-read) USD per million tokens for a model id or CLI alias."""
    m = MODEL_ALIASES.get((model or "").strip().lower(), (model or "").strip().lower())
    if m in PRICES:
        return PRICES[m]
    for key in sorted(PRICES, key=len, reverse=True):
        if m.startswith(key):
            return PRICES[key]
    if "haiku" in m:
        return PRICES["claude-haiku-5-5"]
    if "sonnet" in m:
        return PRICES["claude-sonnet-5-5"]
    return PRICES["claude-opus-5-5"]


def estimate_usd(model: str, input_tokens: int = 0, output_tokens: int = 0, cache_read_tokens: int = 0,
                 cache_write_tokens: int = 0) -> float:
    """USD estimate of a request from its token counts."""
    p_in, p_out, p_read = price_for(model)
    return (input_tokens * p_in + output_tokens * p_out + cache_read_tokens * p_read
            + cache_write_tokens * p_in * 1.25) / 1e6


def estimate_image_tokens(width: int, height: int) -> int:
    """Approximate input tokens of one image (downscaled to <= 1568 px and ~1.15 MP first)."""
    w, h = max(1, int(width)), max(1, int(height))
    scale = min(1.0, 1568 / max(w, h), math.sqrt(1_150_000 / (w * h)))
    return int(math.ceil(w * scale * h * scale / 750))


def estimate_text_tokens(text: str) -> int:
    """Rough token count of a text (about 3.5 characters per token; Arabic counts more)."""
    return int(math.ceil(len(text or "") / 3.5))


def _supports_fallbacks(model: str) -> bool:
    m = (model or "").lower()
    return any(m == k or m.startswith(k + "-") for k in FALLBACK_MODELS)


# ----------------------------------------------------------------------------- small helpers

def _get(obj, name, default=None):
    """Attribute or dict item (SDK objects and plain dicts alike)."""
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _check_cancel(progress) -> None:
    if progress is not None:
        progress.check_cancel()


def _safe_name(tag: str) -> str:
    return (re.sub(r"[^A-Za-z0-9_.-]+", "_", tag or "").strip("._") or "request")[:60]


def _file_sha1(path: Path) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _media_type(data: bytes, path) -> str:
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return {".png": "image/png", ".gif": "image/gif", ".webp": "image/webp"}.get(Path(path).suffix.lower(),
                                                                                  "image/jpeg")


def image_block(path) -> dict:
    """Messages API image content block (base64) for a local image file."""
    data = Path(path).read_bytes()
    return {"type": "image", "source": {"type": "base64", "media_type": _media_type(data, path),
                                        "data": base64.standard_b64encode(data).decode("ascii")}}


def parse_json_answer(text: str):
    """Parse an answer that should be a JSON object: the whole text, a fenced code block, or the
    first ``{...}`` object inside the text. Raises ValueError."""
    s = (text or "").strip()
    if not s:
        raise ValueError("empty answer")
    try:
        value = json.loads(s)
    except json.JSONDecodeError:
        pass
    else:
        if isinstance(value, dict):
            return value
        raise ValueError("the answer is JSON but not an object")
    dec = json.JSONDecoder()
    for m in re.finditer(r"\{", s):
        try:
            value, _end = dec.raw_decode(s, m.start())
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    raise ValueError("no JSON object found in the answer")


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


# Wording of network failures (the API SDK, httpx and the Claude Code CLI 2.1.330: "API Error: Connection
# refused - a firewall or proxy may be blocking it (ECONNREFUSED)", "Couldn't connect through your proxy
# ... the proxy refused the tunnel", "Unable to connect to API (...)", "Can't reach the API server ...").
_NETWORK_MARKERS = ("connection refused", "econnrefused", "econnreset", "etimedout", "enotfound", "eai_again",
                    "enetunreach", "ehostunreach", "unable to connect to api", "can't reach the api server",
                    "no internet route", "couldn't connect through your proxy", "proxy refused the tunnel",
                    "connection error", "socket hang up", "network is unreachable", "connection reset",
                    "connection was closed", "peer closed connection", "remoteprotocolerror", "readtimeout",
                    "connecttimeout", "connecterror")


def is_network_error_text(text) -> bool:
    """True when an error text describes a network failure (no connection, refused / reset connection,
    proxy or DNS problem) - never a content refusal."""
    low = str(text or "").lower().replace("’", "'")
    return any(m in low for m in _NETWORK_MARKERS)


# ----------------------------------------------------------------------------- base engine

class Engine:
    """Common behaviour: input checks, response cache, per-call log, usage accounting.

    Subclasses implement ``check()`` and ``_request()``.
    """

    name = "base"
    cacheable = True

    def __init__(self, cfg: dict | None = None, ai_log_dir=None):
        if cfg is None:
            self.cfg = config.load()
        else:
            self.cfg = {**config.DEFAULTS, **dict(cfg)}
        self.ai_log_dir = Path(ai_log_dir) if ai_log_dir else None
        self.model = ""
        self.usage = {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0,
                      "cache_creation_input_tokens": 0, "usd": 0.0, "usd_equivalent": 0.0, "requests": 0}
        self._lock = threading.Lock()
        self._seq: int | None = None
        self._sleep = time.sleep          # replaced in tests

    # -- public API
    @property
    def max_parallel(self) -> int:
        """Requests the pipeline may run at the same time with this engine."""
        return max(1, _int(self.cfg.get("parallel_requests")) or 3)

    def check(self) -> tuple[bool, str]:
        """(ok, Arabic status message) - never raises."""
        raise NotImplementedError

    def run(self, *, system: str, prompt: str, images=(), schema: dict, effort: str = "high",
            max_tokens: int = 32000, tag: str = "", use_cache: bool = True, progress=None) -> dict:
        """Send one request and return its JSON answer, validated against ``schema``.

        ``images``: local image files (JPEG/PNG), attached in order ("Image 1", ...).
        ``tag``: short name for logs / mock fixtures (e.g. "sheet_scan_003").
        ``use_cache``: return the cached answer of an identical earlier request (needs ai_log_dir).
        ``progress``: optional util.Progress - retry notes go to its log and waits stop on cancel.
        Raises RefusalError, NotConfigured, EngineError (and util.Cancelled).
        """
        if not isinstance(schema, dict):
            raise TypeError("schema must be a dict")
        imgs = [Path(p) for p in (images or ())]
        missing = [str(p) for p in imgs if not p.is_file()]
        if missing:
            raise EngineError(AR["image_missing"], f"missing image file(s): {missing}")
        effort = effort if effort in EFFORTS else "high"
        system, prompt = str(system or ""), str(prompt or "")

        key = None
        if use_cache and self.cacheable and self.ai_log_dir:
            key = self._cache_key(system, prompt, imgs, schema, effort)
            hit = self._cache_get(key, schema)
            if hit is not None:
                self._note(progress, f"AI {tag or 'request'}: cached answer reused")
                return hit

        record = {"tag": tag, "engine": self.name, "model": self.model, "effort": effort,
                  "max_tokens": int(max_tokens), "schema": schemas.name_of(schema) or "custom",
                  "started": _now_iso(), "system": system, "prompt": prompt,
                  "images": [{"name": p.name, "path": str(p), "bytes": p.stat().st_size} for p in imgs],
                  "attempts": []}
        t0 = time.monotonic()
        try:
            result = self._request(system=system, prompt=prompt, images=imgs, schema=schema, effort=effort,
                                   max_tokens=int(max_tokens), tag=tag, progress=progress, record=record)
            schemas.validate(result, schema)
        except util.Cancelled:
            record["status"] = "cancelled"
            self._write_log(record, t0)
            raise
        except EngineError as e:
            record["status"] = ("refusal" if isinstance(e, RefusalError) else
                                "not_configured" if isinstance(e, NotConfigured) else "error")
            record["error"] = f"{type(e).__name__}: {e.detail or e.message_ar}"
            if isinstance(e, RefusalError):
                record["refusal_category"] = e.category
            self._write_log(record, t0)
            raise
        except Exception as e:  # noqa: BLE001 - surface every failure as an EngineError for the pipeline
            record["status"] = "error"
            record["error"] = f"{type(e).__name__}: {e}"
            self._write_log(record, t0)
            raise EngineError(AR["unexpected"], f"{type(e).__name__}: {e}") from e
        with self._lock:
            self.usage["requests"] += 1
        record["status"] = "ok"
        record["result"] = result
        self._write_log(record, t0)
        if key:
            self._cache_put(key, result, tag)
        return result

    def costs(self) -> dict:
        """Usage in the report's "costs" format (+ cache tokens, request count)."""
        with self._lock:
            u = dict(self.usage)
        out = {"input_tokens": u["input_tokens"], "output_tokens": u["output_tokens"],
               "cache_read_input_tokens": u["cache_read_input_tokens"],
               "cache_creation_input_tokens": u["cache_creation_input_tokens"],
               "usd_estimate": round(u["usd"], 4), "requests": u["requests"]}
        if u.get("usd_equivalent"):
            out["usd_equivalent"] = round(u["usd_equivalent"], 4)
        return out

    # -- for subclasses
    def _request(self, *, system, prompt, images, schema, effort, max_tokens, tag, progress, record) -> dict:
        raise NotImplementedError

    def _add_usage(self, input_tokens=0, output_tokens=0, cache_read=0, cache_write=0, *, usd=0.0,
                   usd_equivalent=0.0) -> None:
        with self._lock:
            self.usage["input_tokens"] += int(input_tokens)
            self.usage["output_tokens"] += int(output_tokens)
            self.usage["cache_read_input_tokens"] += int(cache_read)
            self.usage["cache_creation_input_tokens"] += int(cache_write)
            self.usage["usd"] += float(usd)
            self.usage["usd_equivalent"] += float(usd_equivalent)

    def _note(self, progress, msg: str) -> None:
        log.info(msg)
        if progress is not None:
            progress.log(msg)

    def _wait(self, seconds: float, progress=None) -> None:
        """Sleep (in short slices when a progress can cancel the job)."""
        seconds = max(0.0, float(seconds))
        if progress is None:
            if seconds:
                self._sleep(seconds)
            return
        end = time.monotonic() + seconds
        while True:
            _check_cancel(progress)
            left = end - time.monotonic()
            if left <= 0:
                return
            self._sleep(min(0.5, left))

    @staticmethod
    def _backoff(n: int) -> float:
        """Wait before transient retry n (1, 2, 3 ...): about 2 s, 6 s, 18 s (max 60 s)."""
        return min(60.0, 2.0 * 3 ** (max(1, n) - 1)) + random.uniform(0, 1)

    # -- cache
    def _cache_key(self, system, prompt, images, schema, effort) -> str:
        h = hashlib.sha1()
        meta = {"engine": self.name, "model": self.model, "effort": effort, "system": system,
                "prompt": prompt, "schema": schema}
        h.update(json.dumps(meta, sort_keys=True, ensure_ascii=False).encode("utf-8"))
        for p in images:
            h.update(b"\0image\0" + _file_sha1(p).encode("ascii"))
        return h.hexdigest()

    def _cache_get(self, key: str, schema: dict):
        data = util.read_json(self.ai_log_dir / "cache" / f"{key}.json", None)
        if not isinstance(data, dict) or "result" not in data:
            return None
        if not schemas.is_valid(data["result"], schema):
            return None
        return copy.deepcopy(data["result"])

    def _cache_put(self, key: str, result, tag: str) -> None:
        try:
            util.write_json(self.ai_log_dir / "cache" / f"{key}.json",
                            {"tag": tag, "engine": self.name, "model": self.model, "created": _now_iso(),
                             "result": result})
        except OSError as e:
            log.warning("could not write the AI cache: %s", e)

    # -- per-call log
    def _next_seq(self) -> int:
        with self._lock:
            if self._seq is None:
                nums = []
                if self.ai_log_dir and self.ai_log_dir.is_dir():
                    for p in self.ai_log_dir.glob("*.json"):
                        m = re.match(r"(\d+)_", p.name)
                        if m:
                            nums.append(int(m.group(1)))
                self._seq = max(nums, default=0)
            self._seq += 1
            return self._seq

    def _write_log(self, record: dict, t0: float) -> None:
        record["elapsed_s"] = round(time.monotonic() - t0, 2)
        if not self.ai_log_dir:
            return
        try:
            name = _safe_name(record.get("tag", ""))
            while True:     # another engine may log into the same folder: never overwrite
                path = self.ai_log_dir / f"{self._next_seq():04d}_{name}.json"
                if not path.exists():
                    break
            util.write_json(path, record)
        except (OSError, TypeError, ValueError) as e:
            log.warning("could not write the AI log: %s", e)


# ----------------------------------------------------------------------------- Claude API

class _NeverRaised(Exception):
    pass


class _NoSDK:
    """Stand-in for the anthropic module when it is not installed (an injected client is used)."""
    AuthenticationError = PermissionDeniedError = RateLimitError = BadRequestError = NotFoundError = \
        APIStatusError = APIConnectionError = APIError = _NeverRaised


def _api_detail(exc) -> str:
    status = _get(exc, "status_code")
    etype = _get(exc, "type")
    msg = _get(exc, "message") or str(exc)
    rid = _get(exc, "request_id")
    head = f"{type(exc).__name__}" + (f" {status}" if status else "") + (f" {etype}" if etype else "")
    return f"{head}: {msg}"[:1500] + (f" (request id {rid})" if rid else "")


def _retry_after(exc, default: float = 20.0, cap: float = 120.0) -> float:
    """Seconds to wait from the retry-after(-ms) header of a rate-limit error."""
    headers = _get(_get(exc, "response"), "headers") or {}

    def header(name):
        try:
            return headers.get(name) or headers.get(name.title())
        except (AttributeError, TypeError):
            return None

    value = header("retry-after-ms")
    if value:
        try:
            return min(cap, max(0.0, float(value) / 1000.0))
        except ValueError:
            pass
    value = header("retry-after")
    if value:
        try:
            return min(cap, max(0.0, float(value)))
        except ValueError:
            try:
                return min(cap, max(0.0, parsedate_to_datetime(value).timestamp() - time.time()))
            except (TypeError, ValueError, OverflowError):
                pass
    return default


def _transient_status(exc) -> bool:
    status = _int(_get(exc, "status_code"))
    etype = str(_get(exc, "type") or "")
    return status in (408, 409) or status >= 500 or etype in ("overloaded_error", "api_error", "timeout_error")


# error.details.error_code of a used-up spend limit or missing credit. SDK 2.13 maps the 429 ones to
# EnforcedSpendLimitReachedError / ContractSpendLimitReachedError - subclasses of RateLimitError - and the
# 402 ones to subclasses of PaymentRequiredError. Waiting does not help: the account must be changed.
SPEND_LIMIT_CODES = frozenset({"enforced_spend_limit_reached", "contract_spend_limit_reached",
                               "linked_organization_spend_limit_reached", "linked_organization_billing_unavailable"})
_BILLING_MARKERS = ("credit balance is too low", "spend limit", "reached your specified api usage limits")


def billing_error(exc) -> bool:
    """True for an API error that only a change of the account fixes: a spend limit reached (429 with a
    spend-limit error_code), 402 Payment Required, or the 400 'Your credit balance is too low'."""
    if _get(exc, "error_code") in SPEND_LIMIT_CODES or _int(_get(exc, "status_code")) == 402:
        return True
    text = f"{_get(exc, 'message') or ''} {_get(exc, 'api_message') or ''}".lower()
    return any(m in text for m in _BILLING_MARKERS)


_TRANSPORT_ERRORS: tuple | None = None


def _transport_errors() -> tuple:
    """The HTTP library's transport errors (httpx2 for SDK 2.x, httpx for older SDKs). The SDK wraps only
    the errors of sending a request into APIConnectionError; a connection that drops or times out while
    the streamed answer is read raises the raw httpx(2) error (RemoteProtocolError, ReadError, ReadTimeout)."""
    global _TRANSPORT_ERRORS
    if _TRANSPORT_ERRORS is None:
        found = []
        for name in ("httpx2", "httpx"):
            try:
                mod = importlib.import_module(name)
            except ImportError:
                continue
            cls = getattr(mod, "TransportError", None)
            if isinstance(cls, type) and issubclass(cls, Exception):
                found.append(cls)
        _TRANSPORT_ERRORS = tuple(found)
    return _TRANSPORT_ERRORS


class AnthropicEngine(Engine):
    """Claude API engine (``anthropic`` SDK, streaming, structured JSON output, refusal fallbacks)."""

    name = "anthropic"

    def __init__(self, cfg: dict | None = None, ai_log_dir=None, *, client=None, retries: int = 3,
                 rate_limit_retries: int = 6, timeout: float = 900.0):
        super().__init__(cfg, ai_log_dir)
        self.model = str(self.cfg.get("model_api") or "claude-opus-5-5")
        self.retries = int(retries)
        self.rate_limit_retries = int(rate_limit_retries)
        self.timeout = float(timeout)
        self.use_fallbacks = _supports_fallbacks(self.model)
        self._client = client

    def api_key(self) -> str:
        """The API key from the settings, else the ANTHROPIC_API_KEY environment variable."""
        return str(self.cfg.get("api_key") or os.environ.get("ANTHROPIC_API_KEY") or "").strip()

    def _sdk(self):
        try:
            import anthropic
        except ImportError as e:
            if self._client is not None:
                return _NoSDK
            raise NotConfigured(AR["sdk_missing"], f"anthropic SDK not importable: {e}") from e
        return anthropic

    def _get_client(self):
        with self._lock:
            if self._client is None:
                sdk = self._sdk()
                key = self.api_key()
                if not key:
                    raise NotConfigured(AR["no_key"], "no API key (settings api_key or ANTHROPIC_API_KEY)")
                # retries are handled here (rate limits, 5xx, connection) - not inside the SDK
                self._client = sdk.Anthropic(api_key=key, max_retries=0, timeout=self.timeout)
            return self._client

    def check(self) -> tuple[bool, str]:
        try:
            sdk = self._sdk()
            client = self._get_client()
        except NotConfigured as e:
            return False, e.message_ar
        try:
            info = client.models.retrieve(self.model)
        except sdk.AuthenticationError:
            return False, AR["bad_key"]
        except sdk.PermissionDeniedError:
            return False, AR["no_permission"]
        except sdk.NotFoundError:
            return False, AR["model_not_found"].format(model=self.model)
        except sdk.RateLimitError as e:
            if billing_error(e):
                return False, AR["spend_limit"]
            return True, AR["check_busy_api"]
        except sdk.APIStatusError as e:
            if billing_error(e):
                return False, AR["spend_limit"]
            return False, f"{AR['api_error']} ({_get(e, 'status_code')})"
        except sdk.APIConnectionError:
            return False, AR["connection"]
        except Exception as e:  # noqa: BLE001 - check() never raises
            log.warning("API check failed: %r", e)
            return False, AR["unexpected"]
        return True, AR["check_ok_api"].format(model=_get(info, "display_name") or self.model)

    def _call(self, client, kwargs):
        with client.beta.messages.stream(**kwargs) as stream:
            return stream.get_final_message()

    def _account(self, msg) -> dict:
        """Add a response's usage (all fallback attempts in usage.iterations) and its USD estimate."""
        u = _get(msg, "usage")
        served = _get(msg, "model") or self.model
        iters = list(_get(u, "iterations") or [])
        parts = [(_get(it, "model") or self.model, it) for it in iters] if iters else [(served, u)]
        tot = [0, 0, 0, 0]
        usd = 0.0
        for model, x in parts:
            t = (_int(_get(x, "input_tokens")), _int(_get(x, "output_tokens")),
                 _int(_get(x, "cache_read_input_tokens")), _int(_get(x, "cache_creation_input_tokens")))
            tot = [a + b for a, b in zip(tot, t)]
            usd += estimate_usd(model, *t)
        self._add_usage(*tot, usd=usd)
        return {"input_tokens": tot[0], "output_tokens": tot[1], "cache_read_input_tokens": tot[2],
                "cache_creation_input_tokens": tot[3], "usd": round(usd, 6)}

    @staticmethod
    def _parse_answer(msg, schema: dict) -> tuple[dict, str]:
        """The validated JSON answer and its text: the first text block, or - after a mid-stream
        refusal fallback (partial text, fallback block, continuation) - all text blocks joined."""
        texts = [str(_get(b, "text") or "") for b in (_get(msg, "content") or []) if _get(b, "type") == "text"]
        if not texts:
            raise ValueError("the answer has no text block")
        candidates = [texts[0]] + (["".join(texts), texts[-1]] if len(texts) > 1 else [])
        error = None
        for text in candidates:
            try:
                data = parse_json_answer(text)
                schemas.validate(data, schema)
                return data, text
            except ValueError as e:
                error = error or e
        raise error

    def _request(self, *, system, prompt, images, schema, effort, max_tokens, tag, progress, record) -> dict:
        sdk = self._sdk()
        client = self._get_client()
        content = [image_block(p) for p in images]
        content.append({"type": "text", "text": prompt})
        messages = [{"role": "user", "content": content}]
        tokens = max(1, min(int(max_tokens), MAX_OUTPUT_TOKENS))
        grown = False
        transient = limited = invalid = 0
        name = tag or "request"
        transport = _transport_errors()
        while True:
            _check_cancel(progress)
            kwargs = {"model": self.model, "max_tokens": tokens, "system": system, "messages": messages,
                      "thinking": {"type": "adaptive"},
                      "output_config": {"effort": effort, "format": {"type": "json_schema", "schema": schema}}}
            if self.use_fallbacks:
                kwargs["betas"] = [FALLBACK_BETA]
                kwargs["fallbacks"] = "default"
            attempt = {"n": len(record["attempts"]) + 1, "max_tokens": tokens, "fallbacks": self.use_fallbacks}
            record["attempts"].append(attempt)
            wait = None
            try:
                msg = self._call(client, kwargs)
            except sdk.AuthenticationError as e:
                raise NotConfigured(AR["bad_key"], _api_detail(e)) from e
            except sdk.PermissionDeniedError as e:
                raise NotConfigured(AR["no_permission"], _api_detail(e)) from e
            except sdk.RateLimitError as e:
                attempt["error"] = _api_detail(e)
                if billing_error(e):                # a spend limit (SDK 2.13: a RateLimitError subclass)
                    raise EngineError(AR["spend_limit"], _api_detail(e)) from e
                limited += 1
                if limited > self.rate_limit_retries:
                    raise EngineError(AR["rate_limit"], _api_detail(e)) from e
                wait = _retry_after(e)
                self._note(progress, f"AI {name}: rate limited, retrying in {wait:.0f} s")
            except sdk.BadRequestError as e:
                detail = attempt["error"] = _api_detail(e)
                if self.use_fallbacks and "fallback" in detail.lower():
                    self.use_fallbacks = False       # this account/model does not take server-side fallbacks
                    self._note(progress, f"AI {name}: fallbacks not accepted, retrying without them")
                    continue
                if billing_error(e):                # "Your credit balance is too low ..."
                    raise EngineError(AR["spend_limit"], detail) from e
                raise EngineError(AR["bad_request"], detail) from e
            except sdk.NotFoundError as e:
                raise EngineError(AR["model_not_found"].format(model=self.model), _api_detail(e)) from e
            except sdk.APIStatusError as e:
                detail = attempt["error"] = _api_detail(e)
                if billing_error(e):                # 402 Payment Required (and its spend-limit subclasses)
                    raise EngineError(AR["spend_limit"], detail) from e
                if str(_get(e, "type") or "") == "rate_limit_error":
                    limited += 1
                    if limited > self.rate_limit_retries:
                        raise EngineError(AR["rate_limit"], detail) from e
                    wait = _retry_after(e)
                elif _transient_status(e):
                    transient += 1
                    if transient > self.retries:
                        raise EngineError(AR["server"], detail) from e
                    wait = self._backoff(transient)
                else:
                    raise EngineError(AR["api_error"], detail) from e
                self._note(progress, f"AI {name}: server error ({detail[:80]}), retrying in {wait:.0f} s")
            except sdk.APIConnectionError as e:     # includes APITimeoutError
                attempt["error"] = _api_detail(e)
                transient += 1
                if transient > self.retries:
                    raise EngineError(AR["connection"], _api_detail(e)) from e
                wait = self._backoff(transient)
                self._note(progress, f"AI {name}: connection problem, retrying in {wait:.0f} s")
            except transport as e:                  # the connection dropped while the answer was streamed
                detail = attempt["error"] = f"{type(e).__name__}: {e}"[:1500]
                transient += 1
                if transient > self.retries:
                    raise EngineError(AR["connection"], detail) from e
                wait = self._backoff(transient)
                self._note(progress, f"AI {name}: connection lost while receiving the answer ({type(e).__name__}), "
                                     f"retrying in {wait:.0f} s")
            except sdk.APIError as e:               # e.g. an unparsable response
                attempt["error"] = _api_detail(e)
                transient += 1
                if transient > self.retries:
                    raise EngineError(AR["api_error"], _api_detail(e)) from e
                wait = self._backoff(transient)
            if wait is not None:
                attempt["wait_s"] = round(wait, 2)
                self._wait(wait, progress)
                continue

            attempt["usage"] = self._account(msg)
            stop = _get(msg, "stop_reason")
            attempt["stop_reason"] = stop
            attempt["model"] = _get(msg, "model")
            if stop == "refusal":                   # checked before the content is read
                category = _get(_get(msg, "stop_details"), "category")
                raise RefusalError(AR["refusal"], f"stop_reason=refusal category={category}", category=category)
            if stop == "max_tokens":
                if not grown and tokens < MAX_OUTPUT_TOKENS:
                    grown = True
                    tokens = min(tokens * 2, MAX_OUTPUT_TOKENS)
                    self._note(progress, f"AI {name}: answer cut at max_tokens, retrying with {tokens}")
                    continue
                raise EngineError(AR["max_tokens"], f"stop_reason=max_tokens with max_tokens={tokens}")
            try:
                data, text = self._parse_answer(msg, schema)
            except ValueError as e:
                attempt["error"] = f"invalid answer: {e}"
                invalid += 1
                if invalid <= 1:
                    self._note(progress, f"AI {name}: invalid answer ({e}), asking again")
                    continue
                raise EngineError(AR["invalid"], str(e)) from e
            record["response"] = {"stop_reason": stop, "model": attempt["model"], "text": text}
            return data


# ----------------------------------------------------------------------------- Claude Code CLI

class _CliTimeout(Exception):
    pass


_DIR_LOCK = threading.Lock()
RESTRICTED_FLAG = "--restricted"     # Claude Code: file tools only inside the working directories
_NO_RESTRICTED: set[tuple] = set()   # CLI commands that rejected RESTRICTED_FLAG (older versions)


def _rejects_restricted(text: str) -> bool:
    """Claude Code's answer to an option it does not know: "error: unknown option '--restricted'"."""
    low = text.lower()
    return "unknown option" in low and RESTRICTED_FLAG in low

_LOGIN_MARKERS = ("not logged in", "/login", "invalid api key", "oauth token", "authentication_error",
                  "please log in", "login required", "logged out")
# A refusal is recognised by stop_reason "refusal" first. Text fallbacks: the 2.1.330 wording ("Opus 5.5's
# safeguards flagged this message") and the older one ("... appears to violate our Usage Policy"). Never a
# bare "refused": the CLI writes "Connection refused" / "the proxy refused the tunnel" for network failures.
_REFUSAL_MARKERS = ("usage policy", "violate our", "safeguards flagged")
# Subscription limits. 2.1.330 builds "You've hit your <label> · resets <time>" from the labels "5-hour
# limit", "weekly limit", "Opus limit", "Sonnet limit", "Fable limit", "usage credit limit" (and "You've
# hit your monthly spend limit"); older versions wrote "Claude AI usage limit reached|<epoch>".
_LIMIT_MARKERS = ("usage limit", "hit your limit", "limit reached", "limit will reset", "out of extra usage",
                  "weekly limit", "session limit", "you've hit your", "you've reached your", "5-hour limit",
                  "opus limit", "sonnet limit", "haiku limit", "fable limit", "mythos limit", "usage credit limit",
                  "monthly spend limit")
# Usage credits (extra usage) needed or used up: "Fable 5 requires usage credits", "You're out of usage
# credits", "Your org is out of usage · add funds to continue".
_CREDIT_MARKERS = ("requires usage credits", "out of usage credits", "include usage credits", "out of usage ·",
                   "out of usage -", "add funds to continue")
# Typed kinds of the "api_error" field of a CLI 2.1.330 result (its result schema documents them; unknown
# values are ignored, as the CLI asks).
_CLI_REFUSAL_ERRORS = frozenset({"safety_monitor_blocked", "dlp_request_denied"})
_CLI_LOGIN_ERRORS = frozenset({"provider_credentials", "gateway_signin_required", "gateway_session_expired",
                               "api_key_auth_disabled", "org_disabled_credential", "invalid_credential_header",
                               "stored_login_refused", "oauth_refresh_store_refused", "named_profile_unusable"})
_CLI_CREDIT_ERRORS = frozenset({"model_requires_usage_credits", "long_context_credits_required",
                                "consent_unanswered", "no_allowed_fallback", "model_substitution_disabled"})
_CLI_CONNECTION_ERRORS = frozenset({"connection_failed", "stream_idle_timeout", "computer_slept", "no_response",
                                    "network_edge_blocked", "tls_untrusted_ca", "tls_cert_signature_failure"})


def _parse_cli_json(stdout: str):
    """The single result object printed by ``claude -p --output-format json`` (None if absent)."""
    s = (stdout or "").strip()
    if not s:
        return None
    try:
        value = json.loads(s)
        if isinstance(value, dict):
            return value
    except json.JSONDecodeError:
        pass
    for line in reversed(s.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict) and ("type" in value or "result" in value):
                return value
    try:
        value = parse_json_answer(s)
    except ValueError:
        return None
    return value if ("type" in value or "result" in value or "loggedIn" in value) else None


def _cli_kind(res: dict, stderr: str = "") -> str:
    """Classify a CLI result.

    ok | refusal | login | outdated | limit | credits | spend | rate_limit | schema | connection | transient

    The structured fields of the result come first (CLI 2.1.330: ``stop_reason``, ``api_error`` - a typed
    kind such as "connection_failed" or "usage_limit_reached" -, ``api_error_status``, ``api_error_type``,
    ``api_error_code`` = the API's error.details.error_code); the wording of ``result`` is the fallback
    for untyped errors and older CLIs. "connection" and "rate_limit" are retried like "transient" but end
    with their own message; limit / credits / spend are not retried (the review stops and resumes later).
    """
    subtype = str(res.get("subtype") or "")
    is_error = bool(res.get("is_error")) or (subtype not in ("", "success"))
    if not is_error:
        if res.get("stop_reason") == "refusal" and res.get("structured_output") is None:
            return "refusal"
        return "ok"
    api_error = str(res.get("api_error") or "")
    status = _int(res.get("api_error_status"))
    code = str(res.get("api_error_code") or "")
    etype = str(res.get("api_error_type") or "")
    # -- typed fields
    if res.get("stop_reason") == "refusal" or api_error in _CLI_REFUSAL_ERRORS:
        return "refusal"
    if api_error in _CLI_LOGIN_ERRORS or status == 401 or etype == "authentication_error":
        return "login"
    if "claude_code_version_too_old" in (api_error, code):
        return "outdated"
    if api_error == "usage_limit_reached":
        return "limit"
    if api_error in _CLI_CREDIT_ERRORS:
        return "credits"
    if code in SPEND_LIMIT_CODES or status == 402:
        return "spend"
    if api_error in _CLI_CONNECTION_ERRORS:
        return "connection"
    # -- wording (untyped errors, older CLI versions)
    text = " ".join(str(res.get(k) or "") for k in ("result", "subtype", "terminal_reason", "error"))
    low = (text + " " + (stderr or "")).lower().replace("’", "'")
    if any(m in low for m in _REFUSAL_MARKERS):
        return "refusal"
    if any(m in low for m in _LOGIN_MARKERS):
        return "login"
    if any(m in low for m in _CREDIT_MARKERS):
        return "credits"
    if any(m in low for m in _LIMIT_MARKERS):
        return "limit"
    if any(m in low for m in _BILLING_MARKERS):           # API key: "Credit balance is too low"
        return "spend"
    if status == 429 or etype == "rate_limit_error":      # API key or a server throttle
        return "rate_limit"
    if "structured_output" in subtype or ("structured" in low and "output" in low):
        return "schema"
    if is_network_error_text(text):
        return "connection"
    return "transient"


class ClaudeCliEngine(Engine):
    """Claude Code CLI engine: the user's Claude subscription (``claude -p`` with JSON output).

    Each request runs in a fresh folder ``<ai_log_dir>/cli_NNNN/`` into which the images are copied
    as img_01.jpg, img_02.jpg ...; the prompt goes on stdin (UTF-8) and asks Claude to open every
    image with the Read tool first. The copies are deleted afterwards (prompt and output are kept).
    """

    name = "claude_cli"

    def __init__(self, cfg: dict | None = None, ai_log_dir=None, *, cli=None, timeout: float = CLI_TIMEOUT,
                 retries: int = 3, work_dir=None):
        super().__init__(cfg, ai_log_dir)
        self.model = str(self.cfg.get("model_cli") or "opus")
        self.cli = cli                    # path, or a command list such as [python, fake_claude.py]
        self.timeout = float(timeout)
        self.retries = int(retries)
        self.work_dir = Path(work_dir) if work_dir else None
        self.status: dict | None = None   # last "auth status" answer

    @property
    def max_parallel(self) -> int:
        return max(1, min(2, _int(self.cfg.get("parallel_requests")) or 2))

    def cli_command(self) -> list[str] | None:
        """The command that starts the CLI: explicit ``cli`` (a path, or a command list such as
        ``[python, script.py]``) > settings ``cli_path`` > discovery. A path is started as it is (in
        FamilyFilm.exe there is no Python interpreter to run a script with). None when not found."""
        c = self.cli
        if c is None:
            custom = str(self.cfg.get("cli_path") or "").strip()
            c = custom if custom and Path(custom).is_file() else config.tools().get("claude")
        if not c:
            return None
        if isinstance(c, (list, tuple)):
            return [str(x) for x in c] or None
        return [str(Path(c))]

    def check(self) -> tuple[bool, str]:
        cmd = self.cli_command()
        if not cmd:
            return False, AR["cli_missing"]
        try:
            _rc, out, err = util.run_text([*cmd, "auth", "status"], timeout=60)
        except subprocess.TimeoutExpired:
            return False, AR["cli_status"]
        except OSError as e:
            log.warning("cannot start the Claude CLI: %s", e)
            return False, AR["cli_missing"]
        info = _parse_cli_json(out)
        if isinstance(info, dict) and "loggedIn" in info:
            self.status = info
            if info.get("loggedIn"):
                method = str(info.get("authMethod") or "")
                return True, AR["cli_ok"].format(method=AUTH_METHODS_AR.get(method, method or "Claude"))
            return False, AR["cli_login"]
        if "not logged in" in (out + " " + err).lower():
            return False, AR["cli_login"]
        log.warning("unexpected 'auth status' output: %r %r", out[-300:], err[-300:])
        return False, AR["cli_status"]

    # -- request plumbing
    def _new_request_dir(self) -> tuple[Path, bool]:
        root = self.work_dir or self.ai_log_dir
        temporary = root is None
        if temporary:
            root = Path(tempfile.gettempdir()) / "FamilyFilm" / "cli"
        root.mkdir(parents=True, exist_ok=True)
        with _DIR_LOCK:
            nums = [int(m.group(1)) for p in root.glob("cli_*") if (m := re.fullmatch(r"cli_(\d+)", p.name))]
            n = max(nums, default=0) + 1
            while True:
                d = root / f"cli_{n:04d}"
                try:
                    d.mkdir()
                    return d, temporary
                except FileExistsError:
                    n += 1

    @staticmethod
    def _copy_images(images, req_dir: Path) -> list[str]:
        names = []
        for i, src in enumerate(images, 1):
            ext = src.suffix.lower()
            ext = ".jpg" if ext in ("", ".jpeg") or ext not in (".jpg", ".png", ".gif", ".webp") else ext
            name = f"img_{i:02d}{ext}"
            shutil.copyfile(src, req_dir / name)
            names.append(name)
        return names

    @staticmethod
    def _stdin_prompt(prompt: str, names: list[str], req_dir: Path) -> str:
        if not names:
            return prompt
        head = ["This request comes with the image files listed below; they are in the current folder. Before "
                "you answer, open EVERY one of them with the Read tool and look at it carefully - they are part "
                "of the task."]
        for i, n in enumerate(names, 1):
            head.append(f"- Image {i}: {n}   (full path: {req_dir / n})")
        head.append("Use only the Read tool, and only for these files. Then answer as the task below asks.")
        return "\n".join(head) + "\n\n" + prompt

    def _build_args(self, cmd: list[str], schema: dict, system: str, effort: str, req_dir: Path) -> list[str]:
        # Read is the only tool, and only inside the request folder (cwd + --add-dir): no allow rule
        # ("--allowedTools Read" would approve every path, e.g. a prompt-injected subtitle asking for
        # settings.json), "--restricted" confines the file tools to the working directories and ignores
        # the user's own permission settings; anything else is denied without a prompt
        args = [*cmd, "-p", "--output-format", "json",
                "--json-schema", json.dumps(schema, ensure_ascii=True, separators=(",", ":")),
                "--tools", "Read",
                "--no-session-persistence", "--safe-mode", "--strict-mcp-config",
                "--permission-prompts", "none",
                "--model", self.model, "--effort", effort]
        if tuple(cmd) not in _NO_RESTRICTED:
            args.append(RESTRICTED_FLAG)
        batch = cmd[0].lower().endswith((".cmd", ".bat"))
        if batch or len(system) > CLI_SYSTEM_ARG_MAX:
            # cmd.exe would cut a multi-line argument (npm claude.cmd shim); long texts hit the
            # Windows command-line limit - both read the system prompt from a file instead
            sys_file = req_dir / "system.txt"
            sys_file.write_text(system, encoding="utf-8")
            args += ["--system-prompt-file", str(sys_file)]
        else:
            args += ["--system-prompt", system]
        args += ["--add-dir", str(req_dir)]
        return args

    def _kill(self, proc) -> None:
        if os.name == "nt":
            try:
                util.run([winsec.system_program("taskkill.exe"), "/PID", str(proc.pid), "/T", "/F"], timeout=15)
            except (OSError, subprocess.TimeoutExpired):
                pass
        try:
            proc.kill()
        except OSError:
            pass

    def _exec(self, args, data: bytes, cwd: Path, progress) -> tuple[int, str, str]:
        """Run the CLI with ``data`` on stdin; returns (rc, stdout, stderr). Raises _CliTimeout or
        util.Cancelled (after killing the process tree)."""
        proc = util.popen(args, cwd=cwd, stdin=subprocess.PIPE)
        out_buf, err_buf = [], []

        def pump(stream, sink):
            try:
                sink.append(stream.read())
            except (OSError, ValueError):
                pass

        def feed():
            try:
                proc.stdin.write(data)
                proc.stdin.close()
            except (OSError, ValueError):
                pass

        threads = [threading.Thread(target=pump, args=(proc.stdout, out_buf), daemon=True),
                   threading.Thread(target=pump, args=(proc.stderr, err_buf), daemon=True),
                   threading.Thread(target=feed, daemon=True)]
        for t in threads:
            t.start()
        deadline = time.monotonic() + self.timeout
        try:
            while True:
                try:
                    proc.wait(timeout=0.25)
                    break
                except subprocess.TimeoutExpired:
                    if progress is not None and progress.cancelled:
                        self._kill(proc)
                        progress.check_cancel()
                    if time.monotonic() > deadline:
                        self._kill(proc)
                        raise _CliTimeout()
        finally:
            for t in threads:
                t.join(timeout=10)
            # close only streams whose thread is done (closing a stream another thread still reads
            # can block, e.g. when a leftover grandchild keeps the pipe open)
            for t, stream in zip(threads, (proc.stdout, proc.stderr, proc.stdin)):
                if stream is not None and not t.is_alive():
                    try:
                        stream.close()
                    except OSError:
                        pass
        out = b"".join(out_buf).decode("utf-8", "replace")
        err = b"".join(err_buf).decode("utf-8", "replace")
        return proc.returncode, out, err

    def _account_cli(self, res: dict) -> dict:
        u = res.get("usage") if isinstance(res.get("usage"), dict) else {}
        t = (_int(u.get("input_tokens")), _int(u.get("output_tokens")), _int(u.get("cache_read_input_tokens")),
             _int(u.get("cache_creation_input_tokens")))
        try:
            cost = float(res.get("total_cost_usd") or 0.0)
        except (TypeError, ValueError):
            cost = 0.0
        # the subscription is not billed per request: usd stays 0, the API-equivalent value is kept apart
        self._add_usage(*t, usd=0.0, usd_equivalent=cost)
        return {"input_tokens": t[0], "output_tokens": t[1], "cache_read_input_tokens": t[2],
                "cache_creation_input_tokens": t[3], "usd_equivalent": cost}

    def _request(self, *, system, prompt, images, schema, effort, max_tokens, tag, progress, record) -> dict:
        cmd = self.cli_command()
        if not cmd:
            raise NotConfigured(AR["cli_missing"], "Claude Code CLI not found")
        req_dir, temporary = self._new_request_dir()
        names: list[str] = []
        try:
            names = self._copy_images(images, req_dir)
            stdin_text = self._stdin_prompt(prompt, names, req_dir)
            args = self._build_args(cmd, schema, system, effort, req_dir)
            (req_dir / "prompt.txt").write_text(stdin_text, encoding="utf-8")
            util.write_json(req_dir / "request.json", {"tag": tag, "args": args, "images": {
                n: str(src) for n, src in zip(names, images)}})
            record["cli"] = {"dir": str(req_dir), "command": cmd, "images": names}
            return self._attempts(args, stdin_text, req_dir, schema, tag, progress, record)
        finally:
            for n in names:
                try:
                    (req_dir / n).unlink()
                except OSError:
                    pass
            if temporary:
                shutil.rmtree(req_dir, ignore_errors=True)

    def _attempts(self, args, stdin_text, req_dir, schema, tag, progress, record) -> dict:
        transient = timeouts = invalid = 0
        name = tag or "request"
        data_in = stdin_text.encode("utf-8")
        while True:
            _check_cancel(progress)
            attempt = {"n": len(record["attempts"]) + 1}
            record["attempts"].append(attempt)
            try:
                rc, out, err = self._exec(args, data_in, req_dir, progress)
            except _CliTimeout:
                attempt["error"] = f"timeout after {self.timeout:.0f} s"
                timeouts += 1
                if timeouts > 1:
                    raise EngineError(AR["cli_timeout"], attempt["error"])
                self._note(progress, f"AI {name}: Claude Code timed out, trying once more")
                continue
            except OSError as e:
                raise NotConfigured(AR["cli_missing"], f"cannot start {args[0]}: {e}") from e
            n = attempt["n"]
            try:
                (req_dir / f"stdout_{n}.json").write_text(out, encoding="utf-8")
                if err.strip():
                    (req_dir / f"stderr_{n}.txt").write_text(err, encoding="utf-8")
            except OSError:
                pass
            attempt["rc"] = rc
            res = _parse_cli_json(out)
            if res is None and rc != 0 and RESTRICTED_FLAG in args and _rejects_restricted(out + err):
                # an older Claude Code without --restricted: Read stays limited by the missing allow rule
                cmd = args[:args.index("-p")]
                _NO_RESTRICTED.add(tuple(cmd))
                args = [a for a in args if a != RESTRICTED_FLAG]
                attempt["error"] = "this Claude Code has no --restricted option"
                log.warning("Claude Code %s does not know %s; running without it", cmd[-1], RESTRICTED_FLAG)
                continue
            if res is None:
                detail = f"rc={rc}; stdout={out[-400:]!r}; stderr={err[-800:]!r}"
                attempt["error"] = detail
                if any(m in (out + err).lower() for m in ("not logged in", "/login")):
                    raise NotConfigured(AR["cli_login"], detail)
                transient += 1
                if transient > self.retries:
                    raise EngineError(AR["cli_failed"], detail)
                wait = self._backoff(transient)
                self._note(progress, f"AI {name}: Claude Code failed (rc={rc}), retrying in {wait:.0f} s")
                self._wait(wait, progress)
                continue
            attempt["usage"] = self._account_cli(res)
            attempt["terminal_reason"] = res.get("terminal_reason")
            kind = _cli_kind(res, err)
            text = str(res.get("result") or "")
            detail = f"{res.get('subtype')}/{res.get('terminal_reason')}: {text[:600]}"
            if kind == "ok":
                data = res.get("structured_output")
                try:
                    if data is None:
                        data = parse_json_answer(text)
                    schemas.validate(data, schema)
                except ValueError as e:
                    attempt["error"] = f"invalid answer: {e}"
                    invalid += 1
                    if invalid <= 1:
                        self._note(progress, f"AI {name}: invalid answer ({e}), asking again")
                        continue
                    raise EngineError(AR["invalid"], str(e)) from e
                record["response"] = {"subtype": res.get("subtype"), "terminal_reason": res.get("terminal_reason"),
                                      "text": text[:20000], "num_turns": res.get("num_turns"),
                                      "structured": res.get("structured_output") is not None}
                return data
            attempt["error"] = detail
            attempt["kind"] = kind
            if kind == "login":
                raise NotConfigured(AR["cli_login"], detail)
            if kind == "outdated":
                raise NotConfigured(AR["cli_outdated"], detail)
            if kind == "refusal":
                raise RefusalError(AR["refusal"], detail, category=res.get("refusal_category"))
            if kind in ("limit", "credits", "spend"):         # waiting a minute does not help: stop, resume later
                raise EngineError({"limit": AR["cli_limit"], "credits": AR["cli_credits"],
                                   "spend": AR["spend_limit"]}[kind], detail)
            if kind == "schema":
                invalid += 1
                if invalid <= 1:
                    continue
                raise EngineError(AR["invalid"], detail)
            transient += 1                                    # transient / connection / rate_limit
            if transient > self.retries:
                raise EngineError({"connection": AR["connection"], "rate_limit": AR["rate_limit"]}.get(
                    kind, AR["cli_failed"]), detail)
            wait = self._backoff(transient)
            what = {"connection": "connection problem", "rate_limit": "rate limited"}.get(kind, "Claude Code error")
            self._note(progress, f"AI {name}: {what} ({detail[:80]}), retrying in {wait:.0f} s")
            self._wait(wait, progress)


# ----------------------------------------------------------------------------- mock

class MockEngine(Engine):
    """Canned answers: ``responses`` (dict tag -> answer / callable / exception, or one callable),
    then - only with a fixtures folder (``fixtures_dir``, else the setting ``mock_dir``) -
    ``<fixtures>/<tag>.json``, then ``<fixtures>/<family>.json`` (the tag without its trailing
    ``_NNN``), else the minimal valid object of the schema. Every call is recorded in ``calls``.

    A callable gets keyword arguments tag, system, prompt, images, schema and returns the answer
    (or raises / returns an exception instance to simulate a failure).
    """

    name = "mock"
    cacheable = False

    def __init__(self, cfg: dict | None = None, ai_log_dir=None, *, responses=None, fixtures_dir=None):
        super().__init__(cfg if cfg is not None else {"engine": "mock"}, ai_log_dir)
        self.model = "mock"
        self.responses = responses if responses is not None else {}
        folder = fixtures_dir or self.cfg.get("mock_dir")
        self.fixtures_dir = Path(folder) if folder else None
        self.calls: list[dict] = []

    def check(self) -> tuple[bool, str]:
        return True, AR["mock"]

    @staticmethod
    def family(tag: str) -> str:
        return re.sub(r"[_-]?\d+$", "", tag or "")

    def _canned(self, tag: str, **kw):
        r = None
        if callable(self.responses):
            r = self.responses(tag=tag, **kw)
        elif isinstance(self.responses, dict):
            for key in (tag, self.family(tag)):
                if key and key in self.responses:
                    r = self.responses[key]
                    break
            if callable(r):
                r = r(tag=tag, **kw)
        if r is None and self.fixtures_dir is not None:
            for key in (tag, self.family(tag)):
                if key:
                    p = self.fixtures_dir / f"{_safe_name(key)}.json"
                    if p.is_file():
                        r = util.read_json(p, None)
                        if r is not None:
                            break
        if isinstance(r, BaseException):
            raise r
        return r

    def _request(self, *, system, prompt, images, schema, effort, max_tokens, tag, progress, record) -> dict:
        _check_cancel(progress)
        call = {"tag": tag, "system": system, "prompt": prompt, "images": [str(p) for p in images],
                "schema": schema, "effort": effort, "max_tokens": max_tokens}
        with self._lock:
            self.calls.append(call)
        answer = self._canned(tag, system=system, prompt=prompt, images=list(images), schema=schema)
        if answer is None:
            answer = schemas.minimal_object(schema)
        answer = copy.deepcopy(answer)
        try:
            schemas.validate(answer, schema)
        except ValueError as e:
            raise EngineError(AR["invalid"], f"mock answer for {tag!r} does not match the schema: {e}") from e
        record["response"] = {"mock": True}
        return answer


# ----------------------------------------------------------------------------- factory

ENGINES = {"anthropic": AnthropicEngine, "claude_cli": ClaudeCliEngine, "mock": MockEngine}


def make_engine(cfg: dict | None = None, ai_log_dir=None) -> Engine:
    """The engine selected by ``cfg["engine"]`` ("anthropic" | "claude_cli" | "mock"); ``cfg``
    defaults to the saved settings. Never raises NotConfigured - that surfaces in check()/run()."""
    cfg = config.load() if cfg is None else {**config.DEFAULTS, **dict(cfg)}
    kind = str(cfg.get("engine") or "anthropic").strip().lower()
    cls = ENGINES.get(kind)
    if cls is None:
        raise EngineError(AR["unknown_engine"].format(name=kind), f"unknown engine {kind!r}")
    return cls(cfg, ai_log_dir)
