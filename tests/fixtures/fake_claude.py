"""Fake Claude Code CLI for tests: emulates ``claude -p --output-format json ...``, ``claude auth status``
and ``claude auth login`` (output shapes copied from the real CLI 2.1.330).

Run as ``python fake_claude.py ...`` or through ``fake_claude.cmd``. Behaviour comes from environment
variables:

FAKE_CLAUDE_RECORD     JSON-lines file; every invocation appends {"argv", "cwd", "stdin", "files",
                       "system_prompt_file"} (files = {name: sha1} of the working folder)
FAKE_CLAUDE_MODE       structured (default) | result_text | not_logged_in | api_error_once | api_error |
                       garbage | refusal | usage_limit | sleep | invalid | invalid_once | replay
FAKE_CLAUDE_RESPONSE   the answer object as JSON text, or @path of a JSON file
                       (default: a minimal object built from --json-schema)
FAKE_CLAUDE_REPLAY     mode "replay": a JSON file printed as it is (e.g. a real CLI result from
                       tests/fixtures/cli_2_1_330), exit code 1 when its is_error is true
FAKE_CLAUDE_STATE      counter file used by the *_once modes
FAKE_CLAUDE_LOGGED_IN  "1" (default) or "0" for ``auth status``
FAKE_CLAUDE_SLEEP      seconds to sleep in mode "sleep" (default 30)
"""
import hashlib
import json
import os
import sys
import time

VALUE_OPTIONS = {"--output-format", "--json-schema", "--tools", "--allowedTools", "--allowed-tools",
                 "--permission-prompts", "--model", "--effort", "--system-prompt", "--system-prompt-file",
                 "--add-dir", "--input-format"}


def minimal(schema):
    if not isinstance(schema, dict):
        return None
    if "enum" in schema:
        return schema["enum"][0]
    t = schema.get("type")
    if t == "object":
        props = schema.get("properties") or {}
        return {k: minimal(props.get(k, {})) for k in schema.get("required") or props}
    if t == "array":
        return []
    return {"string": "", "integer": 0, "number": 0.0, "boolean": False}.get(t)


def parse_args(argv):
    opts, flags, rest = {}, [], []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in VALUE_OPTIONS and i + 1 < len(argv):
            opts[a] = argv[i + 1]
            i += 2
            continue
        if a.startswith("-"):
            flags.append(a)
        else:
            rest.append(a)
        i += 1
    return opts, flags, rest


def emit(obj, rc=0):
    sys.stdout.buffer.write(json.dumps(obj, ensure_ascii=False).encode("utf-8"))
    sys.stdout.buffer.flush()
    sys.exit(rc)


def bump_state():
    path = os.environ.get("FAKE_CLAUDE_STATE")
    if not path:
        return 0
    n = 0
    try:
        with open(path, encoding="utf-8") as f:
            n = int(f.read().strip() or 0)
    except (OSError, ValueError):
        pass
    with open(path, "w", encoding="utf-8") as f:
        f.write(str(n + 1))
    return n


def result(**kw):
    base = {"type": "result", "subtype": "success", "is_error": False, "duration_ms": 1234, "duration_api_ms": 1100,
            "num_turns": 3, "result": "", "stop_reason": "end_turn", "session_id": "fake-session",
            "total_cost_usd": 0.0123, "usage": {"input_tokens": 1200, "output_tokens": 300,
                                                "cache_read_input_tokens": 50, "cache_creation_input_tokens": 10},
            "modelUsage": {}, "permission_denials": [], "terminal_reason": "completed", "api_error_status": None}
    base.update(kw)
    return base


def error_result(text, status=None, terminal="api_error"):
    return result(is_error=True, result=text, total_cost_usd=0, stop_reason="stop_sequence", num_turns=1,
                  usage={"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0,
                         "cache_creation_input_tokens": 0},
                  terminal_reason=terminal, api_error_status=status)


def main():
    argv = sys.argv[1:]
    if argv[:2] == ["auth", "status"]:
        logged = os.environ.get("FAKE_CLAUDE_LOGGED_IN", "1") == "1"
        info = {"loggedIn": logged, "authMethod": "claude.ai" if logged else "none", "apiProvider": "firstParty"}
        sys.stdout.write(json.dumps(info, indent=2) + "\n")
        sys.exit(0 if logged else 1)
    if argv[:2] == ["auth", "login"]:
        sys.stdout.write("fake login\n")
        sys.exit(0)

    stdin = sys.stdin.buffer.read().decode("utf-8", "replace")
    opts, flags, rest = parse_args(argv)
    files = {}
    for name in sorted(os.listdir(".")):
        if os.path.isfile(name):
            with open(name, "rb") as f:
                files[name] = hashlib.sha1(f.read()).hexdigest()
    sp_file = opts.get("--system-prompt-file")
    sp_text = None
    if sp_file:
        with open(sp_file, encoding="utf-8") as f:
            sp_text = f.read()
    rec_path = os.environ.get("FAKE_CLAUDE_RECORD")
    if rec_path:
        with open(rec_path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"argv": argv, "cwd": os.getcwd(), "stdin": stdin, "files": files,
                                "system_prompt_file": sp_text}, ensure_ascii=False) + "\n")

    if "-p" not in flags or opts.get("--output-format") != "json":
        sys.stderr.write("fake_claude: expected -p --output-format json\n")
        sys.exit(2)

    mode = os.environ.get("FAKE_CLAUDE_MODE", "structured")
    raw = os.environ.get("FAKE_CLAUDE_RESPONSE")
    if raw and raw.startswith("@"):
        with open(raw[1:], encoding="utf-8") as f:
            raw = f.read()
    schema = json.loads(opts.get("--json-schema") or "{}")
    answer = json.loads(raw) if raw else minimal(schema)

    if mode == "replay":
        with open(os.environ["FAKE_CLAUDE_REPLAY"], encoding="utf-8") as f:
            replayed = json.load(f)
        emit(replayed, 1 if replayed.get("is_error") else 0)
    if mode == "not_logged_in":
        emit(error_result("Not logged in · Please run /login"), 1)
    if mode == "refusal":
        emit(error_result("API Error: Claude Code is unable to respond to this request, which appears to violate "
                          "our Usage Policy (https://www.anthropic.com/legal/aup)."), 1)
    if mode == "usage_limit":
        emit(error_result("You've hit your limit · resets 5pm (Asia/Riyadh)", terminal="usage_limit"), 1)
    if mode == "api_error" or (mode == "api_error_once" and bump_state() == 0):
        emit(error_result("API Error: 529 {\"type\":\"error\",\"error\":{\"type\":\"overloaded_error\"}}", 529), 1)
    if mode == "garbage":
        sys.stdout.write("this is not json\n")
        sys.stderr.write("fake crash\n")
        sys.exit(3)
    if mode == "sleep":
        time.sleep(float(os.environ.get("FAKE_CLAUDE_SLEEP", "30")))
    if mode == "invalid" or (mode == "invalid_once" and bump_state() == 0):
        emit(result(result="{}", structured_output={"unexpected": True}))
    if mode == "result_text":
        text = "Here is my answer.\n```json\n" + json.dumps(answer, ensure_ascii=False) + "\n```\nDone."
        emit(result(result=text))
    emit(result(result="The structured answer has been provided.", structured_output=answer))


if __name__ == "__main__":
    main()
