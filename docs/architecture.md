# Architecture and internals

Technical reference for `ninerouter_mcp.py`, session state, workspace isolation, and optional automation rules.

## Repository layout

```text
antigravity-9router-orchestrator/
├── plugin.json                        # Antigravity plugin manifest
├── mcp_config.example.json            # Template (install scripts generate user-local mcp_config.json)
├── install.sh                         # Linux/macOS installer
├── install.ps1                        # Windows PowerShell installer
├── uninstall.sh                       # Clean remover (--purge removes config and cache)
├── scripts/
│   ├── ninerouter_mcp.py              # Zero-dependency Python 3 stdio MCP server
│   └── setup_config.py                # Local 0600 config helper and live tester
├── skills/
│   └── 9router-orchestrator/
│       └── SKILL.md                   # Orchestrator workflow instructions for Antigravity
├── docs/
│   └── architecture.md                # This file
└── assets/                            # Sanitized example screenshots
```

## MCP transport and framing

`ninerouter_mcp.py` speaks newline-delimited JSON-RPC 2.0 over `stdin` and `stdout`, negotiating MCP protocol versions `2025-03-26` and `2024-11-05`:

- Handshake: `initialize` followed by `notifications/initialized` (processed synchronously so protocol negotiation finishes first).
- Concurrency: subsequent JSON-RPC requests dispatch onto a `ThreadPoolExecutor` (`MAX_CONCURRENT_REQUESTS = 8`) with synchronized `stdout` writes and per-session file locks, so a multi-minute `ninerouter_execute` call never blocks `ninerouter_status` or parallel conversations.
- Discovery: `tools/list` returns all 8 `ninerouter_*` tools; `resources/list` and `resources/read` expose `ninerouter://status`.
- Diagnostics: Internal error messages go to `stderr` only so `stdout` always contains valid JSON-RPC frames.

## Configuration precedence

Configuration loads on every tool invocation in this order (higher priority overrides lower):

1. Environment variables: `NINEROUTER_BASE_URL`, `NINEROUTER_API_KEY`, `NINEROUTER_DEFAULT_MODE`, `NINEROUTER_EXECUTOR_MODEL`, `NINEROUTER_PLANNER_MODEL`, `NINEROUTER_REVIEWER_MODEL`, `NINEROUTER_ALLOWED_MODELS`, `NINEROUTER_FALLBACK_MODELS`, `NINEROUTER_LOCK_MODELS`, `NINEROUTER_REASONING_EFFORT`, `NINEROUTER_TIMEOUT`.
2. User config file: `~/.config/9router-orchestrator/config.json` (directory `0700`, file `0600`, written atomically via temp file + `os.replace`).
3. Built-in defaults: `base_url=http://127.0.0.1:20128/v1`, `default_mode=agy-planner`, `timeout_seconds=180`.

Model guard and transient fallback rules:

- When `allowed_models` is non-empty (or `lock_default_models` is `true`), `resolve_role_model_guarded` rejects unapproved `model` overrides passed by an agent, enforces the configured role default, and includes a `model_override_blocked` note in the tool response.
- When a request fails with HTTP `429`, `500`, `502`, `503`, `504`, a timeout, or a connection error, `call_chat_completion` retries sequentially within `fallback_models` (filtered by `allowed_models` when set).

Model fallback order when optional slots are unset:

- `executor_model` falls back to `planner_model`.
- `planner_model` falls back to `executor_model`.
- `reviewer_model` falls back to session planner, then `planner_model`, then `executor_model`.

## Stateful session storage

Each orchestrator loop creates or resumes a `session_id` (validated against `^[a-zA-Z0-9_-]{4,64}$`) persisted under `~/.cache/9router-orchestrator/sessions/<session_id>.json` (`0700` dir, `0600` file).

- History is capped to the initial system message plus the most recent 29 messages (`MAX_SESSION_MESSAGES = 30`).
- Truncation strips any leading orphaned `role: "tool"` messages so OpenAI-compatible upstreams never reject a resumed conversation with a missing `tool_call_id` error.

## Workspace jail inside `ninerouter_execute`

When Antigravity calls `ninerouter_execute`, the MCP server runs a bounded OpenAI tool-calling loop (`max_turns` default `8`, hard cap `20`) against local 9Router. Every tool call executes locally under these controls:

1. `validate_workspace_root` rejects non-directories, filesystem roots, system paths (`/etc`, `/usr`, `/var`, `/bin`, `/sbin`, `/lib`, `/proc`, `/sys`, `/dev`), `$HOME`, `~/.gemini`, and any path under `~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.9router`, `~/.config`, or `~/.gemini/config`.
2. `resolve_in_workspace` resolves symlinks via `Path.resolve()` and checks `candidate.is_relative_to(workspace_root)` before any read, search, edit, or write.
3. `is_sensitive_path` blocks `.env*`, private key extensions (`.pem`, `.key`, `.p12`, `.pfx`, `.kdbx`), SSH private keys, and local Antigravity/9Router secret files even inside an allowed project directory.
4. `run_command` runs inside `cwd=workspace_root` with a max timeout of 120s, combined output capped at 16 KB, and regex blocks for privilege escalation (`sudo`, `su`, `doas`), disk tools (`mkfs`, `fdisk`, `dd if=`), fork bombs, destructive home/root deletes, and `curl|sh` / `wget|sh` pipes.

## Optional: always-on or per-project activation

By default, the plugin activates on demand when you type `/9router-orchestrator` or ask Antigravity to use 9Router.

To make a single repository always use the 9Router Executor for multi-step coding tasks without changing global behavior, add a project-scoped rule at `<repo>/.agents/rules/9router-orchestrator.md`:

```markdown
# 9Router Orchestrator Rule

For multi-file coding, refactoring, or debugging tasks in this repository, follow the `9router-orchestrator` skill:
plan first with Antigravity, delegate workspace execution to `ninerouter_execute`, run cross-review via `ninerouter_review` on critical changes, and verify `git diff` plus tests before concluding.
```

To enable or disable the plugin globally at any time:

```bash
agy plugin disable 9router-orchestrator
agy plugin enable 9router-orchestrator
```
