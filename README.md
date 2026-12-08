# 9Router Orchestrator for Google Antigravity

A local plugin for Google Antigravity (App 2.0, IDE, and `agy` CLI) that connects Antigravity to any model served by a local [9Router](https://github.com/decolua/9router) gateway over a zero-dependency Python stdio MCP server.

Google Antigravity does not accept custom OpenAI-compatible base URLs in its App or IDE model picker, and its built-in Orchestrator settings only list native Antigravity models. This plugin uses Antigravity's documented plugin, MCP, and skill system instead of patching binaries or touching Google OAuth sessions.

![Architecture overview of 9Router Orchestrator for Google Antigravity](assets/01-architecture.png)

## Why this method works

Antigravity's official customization surfaces expose three mechanisms that work across App 2.0, IDE, and `agy`:

1. Local stdio MCP servers declared in `~/.gemini/config/plugins/<name>/mcp_config.json`.
2. On-demand skills declared in `skills/<name>/SKILL.md`, triggered via `/9router-orchestrator` or natural phrasing in chat.
3. Local configuration stored outside any repository (`~/.config/9router-orchestrator/config.json` with `0600` file permissions).

Because the plugin runs strictly inside those documented interfaces, Antigravity updates do not break it and your Google sign-in stays untouched.

## Orchestration modes

The plugin supports two directions, controlled by `default_mode` in `~/.config/9router-orchestrator/config.json`.

### Mode A: `agy-planner` (default)

Google Antigravity (for example, Gemini 4 Neon) acts as the Planner and Final Verifier. Local 9Router models act as the Executor and optional Cross-Reviewer:

1. Antigravity reads minimal workspace context and drafts a concrete execution plan with verification commands and replan triggers.
2. Antigravity delegates execution to `ninerouter_execute` (a workspace-jailed OpenAI tool-calling loop running on your fast 9Router Executor, such as `ih/mv/deepseek-v4-1-flash-1017`). For read-only patch drafting where Antigravity applies every edit itself, use `ninerouter_delegate`.
3. If a test fails twice, an assumption breaks, or the Executor runs out of turns, it returns `STATUS: NEEDS_PLANNER` or `MAX_TURNS` with its full tool trace. Antigravity inspects the diff and error, adjusts the plan, and resumes the same `session_id`.
4. When `reviewer_model` differs from `executor_model` (for example, `ih/zai/glm-5.4` reviewing work done by `ih/mv/deepseek-v4-1-flash-1017`), Antigravity calls `ninerouter_review` for an independent diff review (`VERDICT: DONE | CONTINUE | REPLAN`), then checks `git diff` and test output before replying.

### Mode B: `9router-planner` (reverse)

Use this mode when running Antigravity on a lightweight model such as Gemini 4 Hydrogen:

1. Antigravity gathers basic workspace context and calls `ninerouter_plan` on a reasoning model in 9Router.
2. Antigravity carries out file edits, builds, and tests with its native tools.
3. On friction or before completion, Antigravity sends diffs and test output to `ninerouter_review` on the same `session_id`.

## Prerequisites

- Google Antigravity App, IDE, or `agy` CLI installed.
- Python 3.10 or newer (standard library only; no `pip install` needed).
- A running local 9Router instance (default `http://127.0.0.1:20128/v1`) and a 9Router API key created in the 9Router dashboard under **API Keys**.

## Installation and setup

### Linux and macOS

```bash
git clone https://github.com/andzis11/antigravity-9router-orchestrator.git
cd antigravity-9router-orchestrator
./install.sh
```

`install.sh` copies the plugin to `~/.gemini/config/plugins/9router-orchestrator/` and generates `mcp_config.json` with your machine's resolved `python3` and script paths.

### Windows (PowerShell)

```powershell
git clone https://github.com/andzis11/antigravity-9router-orchestrator.git
cd antigravity-9router-orchestrator
.\install.ps1
```

### Configure your 9Router API key and models

Run the setup script in your terminal. API key input is hidden via `getpass` and written only to `~/.config/9router-orchestrator/config.json` with `0600` permissions (never stored inside the repository or printed to stdout):

```bash
# Browse reasoning models exposed by your local 9Router
python3 ~/.gemini/config/plugins/9router-orchestrator/scripts/setup_config.py \
  --list-models deepseek --reasoning-only --limit 10

# Interactive setup (Base URL, API key, mode, default model, and live test)
python3 ~/.gemini/config/plugins/9router-orchestrator/scripts/setup_config.py
```

Restart Antigravity App or IDE, or open a new `agy` session, so the `ninerouter` MCP server loads. Verify discovery with `agy plugin list`.

![Sanitized terminal installation and interactive setup](assets/02-terminal-setup.png)

### Example: fast Executor plus Cross-Reviewer with model lock

To pair Gemini 4 Neon (Antigravity Planner) with a fast 9Router Executor and a second 9Router model as Cross-Reviewer while locking out random catalog overrides and enabling controlled fallback:

```bash
python3 ~/.gemini/config/plugins/9router-orchestrator/scripts/setup_config.py \
  --mode agy-planner \
  --executor ih/mv/deepseek-v4-1-flash-1017 \
  --reviewer ih/zai/glm-5.4 \
  --allowed-models "ih/mv/deepseek-v4-1-flash-1017,ih/zai/glm-5.4" \
  --fallback-models "ih/zai/glm-5.4,ih/mv/deepseek-v4-1-flash-1017" \
  --lock-models \
  --test
```

With `--lock-models` and `--allowed-models` active, if an agent tries to pass an unapproved model ID (for example after inspecting a truncated slice of `ninerouter_list_models`), `ninerouter_mcp.py` enforces your configured role model and logs the blocked override. If the primary model hits a transient `429`, `5xx`, or timeout error, `ninerouter_mcp.py` falls back only within `--fallback-models`. You can also point `--executor` at a 9Router **Combo** created in the 9Router dashboard (`http://127.0.0.1:20128`).

## Usage in Antigravity

Open a chat in Antigravity App, Antigravity IDE, or `agy` CLI with Gemini 4 Neon selected, then invoke the skill directly in the prompt box (not in a plain shell):

```text
/9router-orchestrator add strict email and password validation to src/auth.py and run pytest
```

For a one-off model override without changing your saved defaults:

```text
/9router-orchestrator use ih/alitp/qwen4-max to audit src/billing.py and fix edge cases
```

![Example 4-phase workflow inside Google Antigravity](assets/03-antigravity-workflow.png)

### Switching models without restarting

`ninerouter_mcp.py` reloads `~/.config/9router-orchestrator/config.json` on every tool call. You can switch models from inside chat (`ninerouter_set_default_model`) or from the CLI (`setup_config.py`) with zero restart and without touching your stored API key.

![Switching Executor and Cross-Reviewer models via chat or CLI](assets/04-model-switching.png)

## MCP tools reference

| Tool | Purpose |
| --- | --- |
| `ninerouter_status` | Checks 9Router reachability, active mode, model defaults, and whether an API key is configured (never prints the key). |
| `ninerouter_list_models` | Queries `GET /v1/models` with `query`, `owned_by`, `reasoning_only`, and `limit` filters. |
| `ninerouter_set_default_model` | Saves `default_mode`, `executor_model`, `planner_model`, `reviewer_model`, `base_url`, or `reasoning_effort` to local config. |
| `ninerouter_execute` | Runs the 9Router Executor in a workspace-jailed OpenAI tool-calling loop (`list_files`, `search_text`, `read_file`, plus optional `edit_file`, `write_file`, and `run_command`). |
| `ninerouter_delegate` | Sends Planner instructions and disk-attached `file_paths` to a read-only 9Router Worker that returns structured patches for Antigravity to review and apply. |
| `ninerouter_plan` | Mode B planning call returning a structured plan and stateful `session_id`. |
| `ninerouter_review` | Sends progress, diffs, and test output on an existing `session_id` to get `VERDICT: DONE`, `CONTINUE`, or `REPLAN`. |
| `ninerouter_chat` | Direct one-shot or multi-turn prompt to any 9Router model. |

## Security and credential isolation

The plugin separates credentials, execution boundaries, and code:

- Credentials live only in `~/.config/9router-orchestrator/config.json` (`0600`) or environment variables (`NINEROUTER_API_KEY`). `.gitignore` excludes `config.json`, `mcp_config.json`, `.env*`, and key files.
- `ninerouter_execute` requires an explicit project directory in `workspace_root` and rejects `/`, `$HOME`, system directories, `~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.9router`, `~/.config`, and `~/.gemini/config`.
- Every file read, search, edit, and write resolves symlinks and blocks paths escaping `workspace_root` or matching sensitive file patterns (`.env*`, `*.pem`, `*.key`, SSH keys, Antigravity/9Router config files).
- Write tools (`edit_file`, `write_file`) and shell execution (`run_command`) default to disabled (`allow_write=false`, `allow_shell=false`) and must be enabled explicitly per call by the Planner.
- `run_command` enforces a command timeout cap (120s), output truncation (16 KB), and a denylist blocking `sudo`, `su`, recursive root deletes, disk formatters, and piped `curl | sh` downloads.
- Model lock (`allowed_models`, `lock_default_models`, `fallback_models`) prevents agents from silently switching to unrelated 9Router providers during long runs, and a `ThreadPoolExecutor` stdio dispatcher keeps concurrent Antigravity chats responsive while `ninerouter_execute` runs.

See [docs/architecture.md](docs/architecture.md) for protocol details, session storage, and optional always-on or per-project rule setup.

## Troubleshooting

- **`HTTP 401 Missing API key`**: Create an API key in the 9Router dashboard (`http://127.0.0.1:20128` under **API Keys**) and run `setup_config.py` again.
- **`reachable: false`**: Confirm 9Router is running (`9router -p 20128`) and matches `base_url` in `~/.config/9router-orchestrator/config.json`.
- **MCP tools do not appear after install**: Restart Antigravity App or IDE (or open a new `agy` terminal session) and verify `~/.gemini/config/plugins/9router-orchestrator/mcp_config.json` points to an existing `python3` binary.
- **Truncated answers on reasoning models**: Reasoning models count internal thinking tokens toward `max_tokens`. Leave `max_tokens` unset in normal orchestration calls (the default behavior).

## Uninstall

```bash
./uninstall.sh          # Removes plugin files; keeps ~/.config/9router-orchestrator/
./uninstall.sh --purge  # Removes plugin files, local config, and cached sessions
```

## Author

Created by [andzis](https://github.com/andzis11).

## License

MIT. See [LICENSE](LICENSE).
