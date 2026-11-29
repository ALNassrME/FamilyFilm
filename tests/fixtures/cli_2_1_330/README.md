# Real Claude Code 2.1.330 results (`claude -p --output-format json`)

Printed by the real `claude.exe` 2.1.330 driven by `ClaudeCliEngine` (dummy API key, isolated config
folder, `ANTHROPIC_BASE_URL` pointing at a loopback test server or a closed loopback port, telemetry
off). Used by `tests/test_ai.py` (`_cli_kind`) and replayed by `fake_claude.py` (`FAKE_CLAUDE_MODE=replay`).

| file | how it was produced | what the engine must make of it |
|---|---|---|
| `connection_refused.json` | closed loopback port (ECONNREFUSED): `api_error` "connection_failed", result "API Error: Connection refused — a firewall or proxy may be blocking it (ECONNREFUSED)" | `connection` (retried, then `AR["connection"]`) - never a refusal |
| `refusal_safeguards.json` | test server answering `stop_reason: "refusal"`: result "... Opus 5.5's safeguards flagged this message ..." | `refusal` |
| `api_key_rate_limit_429.json` | test server answering 429 `rate_limit_error` to an API key: `api_error_status` 429, result "API Error: Request rejected (429) · This request would exceed your rate limit." | `rate_limit` (retried, then `AR["rate_limit"]`, which stops the review) |
| `status_400.json` | test server answering 400 `invalid_request_error` | `transient` (unchanged behaviour) |
| `structured_ok.json` | test server answering a normal structured answer | `ok` |

Subscription results (usage limits, usage credits) cannot be produced without a signed-in account; the
tests build them from these shapes with the wording and the typed `api_error` kinds found in the
2.1.330 binary: `You've hit your ${label} · resets ...` with the labels "5-hour limit", "weekly limit",
"Opus limit", "Sonnet limit", "Fable limit", "usage credit limit"; `api_error` kinds such as
"usage_limit_reached", "model_requires_usage_credits", "claude_code_version_too_old",
"api_key_auth_disabled"; `api_error_code` = the API's `error.details.error_code` (e.g.
"enforced_spend_limit_reached").
