---
name: 9router-orchestrator
description: >-
  Orchestrate tasks pairing Google Antigravity (default: Gemini 4 Neon as Planner & Verifier) with a local 9Router model as Executor/Worker (via ninerouter_execute or ninerouter_delegate), or reverse mode (9Router as Planner, Antigravity as Executor). Activate when the user invokes /9router-orchestrator or asks to use 9Router as Executor, Worker, or Orchestrator.
---

# 9Router Orchestrator Workflow

Pairs **Google Antigravity** and **local 9Router (`http://127.0.0.1:20128/v1`)** in a Planner <-> Executor loop via the `ninerouter` MCP server.

## Phase 0: Preflight Check & Model Discipline

1. Call `ninerouter_status`.
2. If `reachable` is `false`, tell the user to start 9Router (`9router -p 20128`) and stop.
3. If `api_key_configured` is `false`, tell the user to run this command in their terminal to paste their 9Router dashboard API key (never ask them to paste API keys in chat):
   `python3 ~/.gemini/config/plugins/9router-orchestrator/scripts/setup_config.py`
4. **Strict Model Discipline (mandatory):**
   - **OMIT the `model` argument** on `ninerouter_execute`, `ninerouter_delegate`, `ninerouter_plan`, `ninerouter_review`, and `ninerouter_chat` whenever the user did not explicitly request a different model ID in their prompt. Omitting `model` guarantees the user's configured `executor_model`, `planner_model`, and `reviewer_model` are used.
   - **DO NOT** call `ninerouter_list_models` to hunt for alternative models or substitute random catalog providers (such as `II/*`) when `ninerouter_status` already shows configured defaults.
   - Transient failures (`429`/`5xx`/timeout) are handled automatically inside `ninerouter_mcp.py` via the user's `fallback_models` list. If all configured models fail, report the exact error to the user rather than substituting an unapproved provider.
5. Determine orchestration direction:
   - Use **Mode A (`agy-planner`, default)** unless the user explicitly asks for 9Router to be the Planner or `default_mode` is `"9router-planner"`.

---

## Mode A: Antigravity (Gemini 4 Neon) = Planner, 9Router = Executor (Default)

Use this mode when running Antigravity on **Gemini 4 Neon** (or Gemini 4 Carbon / Claude Opus 5.5) so Neon handles high-level planning and final verification while the configured 9Router Executor carries out multi-step exploration, edits, and tests.

### 1. Plan (Read-Only, Owned by Antigravity Neon)

1. Inspect minimal workspace context (workspace root path, key layout, target files, test command). Do NOT start bulk implementation yourself.
2. Formulate a concise, concrete execution plan:
   - Exact goal and non-goals
   - Step-by-step file targets and expected behavior
   - Exact verification commands (tests, build, lint)
   - Replan triggers (when the 9Router Executor must stop and hand control back)
3. For pure questions that need no workspace changes, either answer directly or call `ninerouter_chat` (omitting `model`) for a second opinion and stop.

### 2. Delegate Execution to 9Router

Choose the right MCP tool for the task (always omit `model` unless the user explicitly overrode it):

- **Primary (`ninerouter_execute`)** for real multi-step workspace execution (saves Neon turns):
  - Pass `workspace_root` (exact project directory), `instructions` (your plan), `plan_context`, optional `file_paths` for key starting files, `allow_write=true` (when edits are needed), `allow_shell=true` (when builds/tests should be run by the Executor), and `max_turns` (default `8`, up to `20`).
  - Keep `allow_write=false, allow_shell=false` for read-only codebase exploration/auditing.
- **Read-Only Patch Worker (`ninerouter_delegate`)** when you want the 9Router model to draft code/patches/analysis without touching disk, so Neon reviews and applies edits with native Antigravity tools.

Record the returned `session_id`.

### 3. Handle Friction & Replan (Neon Repairs Plan)

Inspect the returned `status`, `files_modified`, `commands_run`, `tool_trace`, and `report`:
- If `status` is `NEEDS_PLANNER` or `MAX_TURNS`, or if verification failed:
  1. Inspect the relevant diff/error directly using Antigravity's native read/command tools.
  2. Repair the plan and resume the 9Router Executor by calling `ninerouter_execute` with the **same `session_id`** and targeted corrective instructions (cap at 2 replan cycles; if still stuck, escalate clearly to the user).

### 4. Final Verification & Cross-Review (Owned by Antigravity Neon)

Never trust an Executor's self-report blindly:
1. Check `files_modified` (e.g., `git status` / `git diff` or reading modified sections) to verify edits are minimal, clean, and match the plan.
2. Confirm verification/test commands passed (run them directly with Antigravity if `allow_shell` was `false` or results look incomplete).
3. If `reviewer_model` is configured to a different model than `executor_model` (cross-reviewer setup) and the task modified multiple files or critical logic, call `ninerouter_review(session_id=..., phase="final_review", progress_summary=..., diff_or_output=...)` (omitting `model` so `reviewer_model` is used automatically) for an independent second-opinion check before concluding.
4. Summarize exact changes, modified files, cross-review verdict (if run), and observed test results to the user.

---

## Mode B: 9Router = Planner & Reviewer, Antigravity = Executor (Optional)

Activate when `default_mode` is `"9router-planner"` (e.g., running Antigravity on `Gemini 4 Hydrogen` as a fast Executor):

1. **Plan:** Do minimal read-only recon, then call `ninerouter_plan(task=..., context=..., file_paths=...)` (omitting `model`). Keep `session_id`.
2. **Execute:** Apply edits, builds, and tests using Antigravity's native tools.
3. **Replan on Friction:** If a test fails twice or assumptions break, call `ninerouter_review(session_id=..., phase="replan", errors=..., diff_or_output=...)`.
4. **Final Review:** Before finishing, call `ninerouter_review(session_id=..., phase="final_review", progress_summary=..., diff_or_output=...)` and verify `verdict == "DONE"` (max 2 review rounds).

## Model Management & Safety

- Browse models only when asked: `ninerouter_list_models(query=..., reasoning_only=true)`.
- Change defaults permanently: `ninerouter_set_default_model(default_mode=..., executor_model=..., reviewer_model=..., allowed_models=..., fallback_models=..., lock_default_models=...)`.
- Never attach or transmit `.env`, credentials, private keys, or `~/.config/9router-orchestrator/config.json` to 9Router.
