#!/usr/bin/env python3
"""Lightweight local stdio MCP server connecting Google Antigravity to 9Router (v1.2.0).

Supports two orchestration directions:
  1. agy-planner (default): Antigravity (e.g. Gemini 4 Neon) acts as Planner & Verifier;
     9Router acts as Executor via `ninerouter_execute` (workspace-jailed tool-calling loop)
     or `ninerouter_delegate` (read-only patch/code worker) and optional Cross-Reviewer.
  2. 9router-planner: 9Router acts as Planner/Reviewer (`ninerouter_plan` / `ninerouter_review`);
     Antigravity (e.g. Gemini 4 Hydrogen) acts as Executor.

v1.2.0 additions:
  - Concurrent ThreadPoolExecutor stdio dispatcher (long ninerouter_execute runs never block
    ninerouter_status or parallel Antigravity chats).
  - Model lock (`allowed_models` + `lock_default_models`) preventing agents from silently
    overriding configured defaults with unrelated catalog providers.
  - Controlled transient fallback (`fallback_models`) for HTTP 429/5xx/timeout errors.
"""

from __future__ import annotations

import utils.net
import utils.clients
import utils.http_session
import utils.transport
import utils.session
import concurrent.futures
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

SERVER_NAME = "ninerouter-orchestrator"
SERVER_VERSION = "1.2.0"
SUPPORTED_PROTOCOLS = ("2025-03-26", "2024-11-05")

CONFIG_DIR = Path.home() / ".config" / "9router-orchestrator"
CONFIG_PATH = CONFIG_DIR / "config.json"
SESSION_DIR = Path.home() / ".cache" / "9router-orchestrator" / "sessions"

DEFAULT_BASE_URL = "http://127.0.0.1:20128/v1"
DEFAULT_MODE = "agy-planner"
DEFAULT_TIMEOUT = 180
DEFAULT_MAX_FILE_BYTES = 65_536
MAX_TOTAL_FILE_BYTES = 262_144
MAX_SESSION_MESSAGES = 30
MAX_EXEC_TURNS_LIMIT = 20
MAX_READ_OUTPUT_BYTES = 32_768
MAX_CMD_OUTPUT_BYTES = 16_384
MAX_CONCURRENT_REQUESTS = 8

TRANSIENT_HTTP_CODES = (429, 500, 502, 503, 504)

STDOUT_LOCK = threading.Lock()
CONFIG_LOCK = threading.Lock()
SESSION_LOCKS_GUARD = threading.Lock()
SESSION_LOCKS: dict[str, threading.Lock] = {}

IGNORED_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".mypy_cache",
    ".pytest_cache",
    "dist",
    "build",
    "target",
    ".next",
    ".nuxt",
}

PLANNER_SYSTEM_PROMPT = """You are the Orchestrator Planner model collaborating with Google Antigravity (the Executor).
Antigravity executes file searches, edits, builds, and tests in the local workspace; you own architecture, decomposition, risk analysis, and verification criteria.

Respond concisely in a structured Markdown format with these exact sections:
## GOAL
One or two sentences defining the exact outcome.

## ASSUMPTIONS_AND_RISKS
Bullet list of key constraints, edge cases, or unknowns the Executor must check first.

## STEPS
Numbered, concrete implementation steps naming exact files, symbols, or commands where known.

## VERIFICATION
Exact commands, tests, or observable checks required to prove completion.

## REPLAN_TRIGGERS
Concrete friction conditions (e.g., failing test twice, missing interface, conflicting behavior) where the Executor must stop and call ninerouter_review(phase="replan").

Do not invent file contents you were not given. If critical context is missing, tell the Executor the exact files/commands to inspect first."""

REVIEWER_SYSTEM_PROMPT = """You are the Orchestrator Reviewer/Planner model inspecting execution progress from Google Antigravity (the Executor).
Evaluate the Executor's progress, diff, test output, or errors strictly against the plan and goal.

Start your response on line 1 with EXACTLY one verdict line:
VERDICT: DONE
or
VERDICT: CONTINUE
or
VERDICT: REPLAN

Then provide:
- **Assessment**: Brief evidence-based check of what succeeded and what failed or remains unverified.
- **Next Actions** (required for CONTINUE or REPLAN): Exact, minimal steps or fixes for the Executor.
Do not approve DONE if verification failed or key requirements are unverified."""

DELEGATE_WORKER_SYSTEM_PROMPT = """You are the 9Router Implementation Worker collaborating under Google Antigravity (the Planner, e.g. Gemini 4 Neon).
Antigravity has already planned the task and will review and apply your edits to the workspace.

Respond concisely and accurately using these sections:
## SUMMARY
What you implemented or analyzed.

## CHANGES
For each file to modify or create, give exact path, exact minimal search/replace blocks or full code block, and no placeholder ellipses (`...`).

## VERIFICATION_COMMANDS
Exact build/test commands the Planner should run to confirm correctness.

## BLOCKERS_OR_QUESTIONS
Any missing context, interface mismatches, or risks the Planner must resolve. If none, write `None`."""

EXECUTOR_AGENT_SYSTEM_PROMPT = """You are the 9Router Executor agent working under Google Antigravity (the Planner, e.g. Gemini 4 Neon).
Your job is to execute the Planner's instructions inside the scoped workspace using the provided tools (file search, read, edit/write when enabled, and shell commands when enabled).

Strict operating rules:
1. Stay strictly inside the assigned workspace and scope of the plan. Make minimal, clean, verified changes.
2. Read relevant files before editing. Never guess file contents or symbols.
3. If a verification command fails twice on the same issue, an interface/API contradicts the plan, or a design decision is ambiguous, STOP immediately and hand control back to the Planner.
4. When done (or blocked), start your final message on line 1 with EXACTLY one status line:
   STATUS: COMPLETED
   or
   STATUS: NEEDS_PLANNER
5. Follow with a compact report:
   - Files inspected / modified
   - Verification commands run and exact observed results
   - Remaining issues or blocker details (if NEEDS_PLANNER)."""

SENSITIVE_PATH_PATTERNS = (
    re.compile(r"(^|/)(\.env($|\.)|id_rsa|id_ed25519|id_dsa)", re.IGNORECASE),
    re.compile(r"\.(pem|key|p12|pfx|kdbx)$", re.IGNORECASE),
    re.compile(r"(^|/)(\.ssh|\.aws|\.gnupg|\.9router)/", re.IGNORECASE),
    re.compile(r"(^|/)\.config/9router-orchestrator/", re.IGNORECASE),
    re.compile(r"(^|/)\.gemini/config/mcp_config\.json$", re.IGNORECASE),
    re.compile(r"(^|/)\.config/antigravity/byok-secrets\.json$", re.IGNORECASE),
)

BLOCKED_SHELL_PATTERNS = (
    re.compile(r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*\s+(/|\~|\$HOME)\b"),
    re.compile(r"\brm\s+-[a-zA-Z]*f[a-zA-Z]*r[a-zA-Z]*\s+(/|\~|\$HOME)\b"),
    re.compile(r"\b(sudo|su|doas|mkfs|fdisk|parted|shutdown|reboot|poweroff)\b"),
    re.compile(r"\bdd\s+if="),
    re.compile(r":\(\)\s*\{"),
    re.compile(r"\b(curl|wget)\b[^|]*\|\s*(ba)?sh\b"),
)

SESSION_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{4,64}$")


def log_err(msg: str) -> None:
    sys.stderr.write(f"[{SERVER_NAME}] {msg}\n")
    sys.stderr.flush()


def get_session_lock(session_id: str) -> threading.Lock:
    with SESSION_LOCKS_GUARD:
        lock = SESSION_LOCKS.get(session_id)
        if lock is None:
            lock = threading.Lock()
            SESSION_LOCKS[session_id] = lock
        return lock


def _normalize_model_list(val: Any) -> list[str]:
    if not val:
        return []
    if isinstance(val, str):
        items = [x.strip() for x in val.split(",")]
    elif isinstance(val, list):
        items = [str(x).strip() for x in val]
    else:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def load_config() -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "base_url": DEFAULT_BASE_URL,
        "api_key": "",
        "default_mode": DEFAULT_MODE,
        "executor_model": "",
        "planner_model": "",
        "reviewer_model": "",
        "allowed_models": [],
        "fallback_models": [],
        "lock_default_models": False,
        "timeout_seconds": DEFAULT_TIMEOUT,
        "temperature": None,
        "max_tokens": None,
        "reasoning_effort": None,
    }
    with CONFIG_LOCK:
        if CONFIG_PATH.is_file():
            try:
                raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    for k in cfg:
                        if k in raw and raw[k] is not None:
                            cfg[k] = raw[k]
            except Exception as exc:
                log_err(f"Failed reading {CONFIG_PATH}: {exc}")

    env_map = {
        "NINEROUTER_BASE_URL": "base_url",
        "NINEROUTER_API_KEY": "api_key",
        "NINEROUTER_DEFAULT_MODE": "default_mode",
        "NINEROUTER_EXECUTOR_MODEL": "executor_model",
        "NINEROUTER_PLANNER_MODEL": "planner_model",
        "NINEROUTER_REVIEWER_MODEL": "reviewer_model",
        "NINEROUTER_REASONING_EFFORT": "reasoning_effort",
    }
    for env_key, cfg_key in env_map.items():
        val = os.environ.get(env_key)
        if val is not None and val.strip() != "":
            cfg[cfg_key] = val.strip()

    if os.environ.get("NINEROUTER_ALLOWED_MODELS"):
        cfg["allowed_models"] = _normalize_model_list(os.environ["NINEROUTER_ALLOWED_MODELS"])
    else:
        cfg["allowed_models"] = _normalize_model_list(cfg.get("allowed_models"))

    if os.environ.get("NINEROUTER_FALLBACK_MODELS"):
        cfg["fallback_models"] = _normalize_model_list(os.environ["NINEROUTER_FALLBACK_MODELS"])
    else:
        cfg["fallback_models"] = _normalize_model_list(cfg.get("fallback_models"))

    lock_env = os.environ.get("NINEROUTER_LOCK_MODELS")
    if lock_env is not None and lock_env.strip() != "":
        cfg["lock_default_models"] = lock_env.strip().lower() in ("1", "true", "yes", "on")
    else:
        cfg["lock_default_models"] = bool(cfg.get("lock_default_models"))

    timeout_env = os.environ.get("NINEROUTER_TIMEOUT")
    if timeout_env:
        try:
            cfg["timeout_seconds"] = max(5, int(timeout_env))
        except ValueError:
            pass

    cfg["base_url"] = str(cfg["base_url"]).rstrip("/")
    if cfg["default_mode"] not in ("agy-planner", "9router-planner"):
        cfg["default_mode"] = DEFAULT_MODE
    return cfg


def resolve_executor_model(cfg: dict[str, Any], explicit: str | None = None) -> str:
    return str(explicit or cfg.get("executor_model") or cfg.get("planner_model") or "").strip()


def resolve_planner_model(cfg: dict[str, Any], explicit: str | None = None) -> str:
    return str(explicit or cfg.get("planner_model") or cfg.get("executor_model") or "").strip()


def resolve_reviewer_model(cfg: dict[str, Any], explicit: str | None = None, fallback: str | None = None) -> str:
    return str(
        explicit
        or cfg.get("reviewer_model")
        or fallback
        or cfg.get("planner_model")
        or cfg.get("executor_model")
        or ""
    ).strip()


def resolve_role_model_guarded(
    cfg: dict[str, Any],
    role: str,
    explicit: str | None = None,
    session_fallback: str | None = None,
) -> tuple[str, str | None]:
    """Resolve model for a role and enforce allowed_models / lock_default_models when enabled.

    Returns (selected_model, guard_note_or_none).
    """
    if role == "executor":
        role_default = resolve_executor_model(cfg, None)
    elif role == "planner":
        role_default = resolve_planner_model(cfg, None)
    elif role == "reviewer":
        role_default = resolve_reviewer_model(cfg, None, fallback=session_fallback)
    else:
        role_default = resolve_executor_model(cfg, None)

    req = str(explicit or "").strip()
    if not req:
        return role_default, None

    allowed = _normalize_model_list(cfg.get("allowed_models"))
    locked = bool(cfg.get("lock_default_models"))

    if allowed:
        if req in allowed:
            return req, None
        enforced = role_default if role_default else allowed[0]
        note = (
            f"Blocked unauthorized model override '{req}' (not in allowed_models={allowed}); "
            f"enforced configured {role} model '{enforced}'."
        )
        return enforced, note

    if locked and role_default and req != role_default:
        note = (
            f"Blocked model override '{req}' (lock_default_models=true); "
            f"enforced configured {role} model '{role_default}'."
        )
        return role_default, note

    return req, None


def save_config_fields(updates: dict[str, Any]) -> dict[str, Any]:
    with CONFIG_LOCK:
        existing: dict[str, Any] = {}
        if CONFIG_PATH.is_file():
            try:
                existing = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                if not isinstance(existing, dict):
                    existing = {}
            except Exception:
                existing = {}

        for k, v in updates.items():
            if v is None:
                existing.pop(k, None)
            else:
                existing[k] = v

        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        os.chmod(CONFIG_DIR, 0o700)
        tmp_path = CONFIG_PATH.with_suffix(".json.tmp")
        fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(existing, fh, indent=2)
                fh.write("\n")
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except Exception:
                pass
            raise
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, CONFIG_PATH)
    return load_config()


def is_sensitive_path(path: Path) -> bool:
    norm = str(path.resolve()).replace("\\", "/")
    return any(pat.search(norm) for pat in SENSITIVE_PATH_PATTERNS)


def validate_workspace_root(raw_root: str) -> Path:
    if not raw_root or not isinstance(raw_root, str):
        raise ValueError("`workspace_root` is required and must be an existing project directory")
    root = Path(raw_root).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"`workspace_root` does not exist or is not a directory: {root}")

    home = Path.home().resolve()
    forbidden_exact = {
        Path("/"),
        home,
        Path("/etc"),
        Path("/usr"),
        Path("/var"),
        Path("/bin"),
        Path("/sbin"),
        Path("/lib"),
        Path("/proc"),
        Path("/sys"),
        Path("/dev"),
        home / ".gemini",
    }
    forbidden_prefixes = (
        home / ".ssh",
        home / ".aws",
        home / ".gnupg",
        home / ".9router",
        home / ".config",
        home / ".gemini" / "config",
    )
    if root in forbidden_exact:
        raise ValueError(f"Refusing broad or sensitive workspace_root: {root}")
    for pref in forbidden_prefixes:
        try:
            if root == pref or root.is_relative_to(pref):
                raise ValueError(f"Refusing sensitive workspace_root: {root}")
        except AttributeError:
            if str(root).startswith(str(pref)):
                raise ValueError(f"Refusing sensitive workspace_root: {root}")
    return root


def resolve_in_workspace(workspace_root: Path, rel_or_abs: str) -> Path:
    if not rel_or_abs or not isinstance(rel_or_abs, str):
        raise ValueError("Path must be a non-empty string")
    raw = Path(rel_or_abs).expanduser()
    candidate = raw.resolve() if raw.is_absolute() else (workspace_root / raw).resolve()
    if candidate != workspace_root and not candidate.is_relative_to(workspace_root):
        raise ValueError(f"Path escapes workspace_root ({workspace_root}): {rel_or_abs}")
    if is_sensitive_path(candidate):
        raise ValueError(f"Blocked access to sensitive path: {rel_or_abs}")
    return candidate


def read_context_files(
    file_paths: list[str] | None,
    max_bytes_per_file: int = DEFAULT_MAX_FILE_BYTES,
) -> tuple[str, list[str]]:
    if not file_paths:
        return "", []
    cap_per = max(1024, min(int(max_bytes_per_file), MAX_TOTAL_FILE_BYTES))
    blocks: list[str] = []
    warnings: list[str] = []
    total_bytes = 0

    for raw_p in file_paths:
        if not isinstance(raw_p, str) or not raw_p.strip():
            continue
        p = Path(raw_p).expanduser()
        if not p.is_file():
            warnings.append(f"Skipped missing or non-file path: {raw_p}")
            continue
        if is_sensitive_path(p):
            warnings.append(f"Blocked sensitive file path for safety: {raw_p}")
            continue
        if total_bytes >= MAX_TOTAL_FILE_BYTES:
            warnings.append(f"Skipped {raw_p}: total attachment cap ({MAX_TOTAL_FILE_BYTES} bytes) reached")
            continue
        try:
            raw = p.read_bytes()
        except Exception as exc:
            warnings.append(f"Failed reading {raw_p}: {exc}")
            continue

        remaining = MAX_TOTAL_FILE_BYTES - total_bytes
        allowed = min(cap_per, remaining)
        truncated = len(raw) > allowed
        chunk = raw[:allowed]
        total_bytes += len(chunk)
        text = chunk.decode("utf-8", errors="replace")
        note = " [TRUNCATED]" if truncated else ""
        blocks.append(f"--- FILE: {p.resolve()}{note} ---\n{text}\n--- END FILE ---")

    return "\n\n".join(blocks), warnings


def sanitize_session_id(session_id: str | None) -> str:
    if session_id and SESSION_ID_RE.match(session_id):
        return session_id
    return f"sess-{uuid.uuid4().hex[:12]}"


def session_path(session_id: str) -> Path:
    return SESSION_DIR / f"{session_id}.json"


def load_session(session_id: str) -> dict[str, Any]:
    p = session_path(session_id)
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("messages"), list):
                return data
        except Exception:
            pass
    return {"session_id": session_id, "created_at": time.time(), "updated_at": time.time(), "messages": []}


def save_session(session: dict[str, Any]) -> None:
    SESSION_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(SESSION_DIR, 0o700)
    msgs = session.get("messages", [])
    if len(msgs) > MAX_SESSION_MESSAGES:
        if msgs and msgs[0].get("role") == "system":
            tail = msgs[-(MAX_SESSION_MESSAGES - 1) :]
            while tail and tail[0].get("role") == "tool":
                tail = tail[1:]
            session["messages"] = [msgs[0]] + tail
        else:
            tail = msgs[-MAX_SESSION_MESSAGES:]
            while tail and tail[0].get("role") == "tool":
                tail = tail[1:]
            session["messages"] = tail
    session["updated_at"] = time.time()
    p = session_path(session["session_id"])
    tmp_p = p.with_suffix(f".{threading.get_ident()}.tmp")
    fd = os.open(str(tmp_p), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(session, fh, indent=2)
    os.replace(tmp_p, p)


class TransientRouterError(RuntimeError):
    """Raised on retryable/fallback-eligible 9Router errors (429, 5xx, timeout, conn error)."""


def http_json(
    url: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    api_key: str = "",
    timeout: int = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    headers = {"Accept": "application/json"}
    data_bytes = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data_bytes = json.dumps(payload).encode("utf-8")
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return json.loads(body)
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")[:1500]
        msg = f"HTTP {exc.code} from {url}: {err_body}"
        if exc.code in TRANSIENT_HTTP_CODES:
            raise TransientRouterError(msg) from exc
        raise RuntimeError(msg) from exc
    except urllib.error.URLError as exc:
        raise TransientRouterError(f"Connection failed to {url}: {exc.reason}") from exc
    except TimeoutError as exc:
        raise TransientRouterError(f"Request timed out after {timeout}s to {url}") from exc


def _single_chat_completion(
    cfg: dict[str, Any],
    model: str,
    messages: list[dict[str, Any]],
    temperature: float | None = None,
    max_tokens: int | None = None,
    reasoning_effort: str | None = None,
    tools: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    api_key = str(cfg.get("api_key") or "").strip()
    if not api_key:
        raise RuntimeError(
            "9Router API key is not configured. Run:\n"
            "  python3 ~/.gemini/config/plugins/9router-orchestrator/scripts/setup_config.py\n"
            "or set NINEROUTER_API_KEY in your environment."
        )
    if not model:
        raise RuntimeError(
            "No model specified and no default model configured. "
            "Call ninerouter_list_models to inspect available IDs, then set one via "
            "ninerouter_set_default_model or pass `model` explicitly."
        )

    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": False,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"

    temp = temperature if temperature is not None else cfg.get("temperature")
    if temp is not None:
        payload["temperature"] = float(temp)
    mtok = max_tokens if max_tokens is not None else cfg.get("max_tokens")
    if mtok is not None:
        payload["max_tokens"] = int(mtok)
    effort = reasoning_effort if reasoning_effort is not None else cfg.get("reasoning_effort")
    if effort:
        payload["reasoning_effort"] = str(effort)

    url = f"{cfg['base_url']}/chat/completions"
    t0 = time.monotonic()
    resp = http_json(url, method="POST", payload=payload, api_key=api_key, timeout=int(cfg["timeout_seconds"]))
    elapsed = round(time.monotonic() - t0, 2)

    choices = resp.get("choices") or []
    if not choices:
        raise RuntimeError(f"Empty choices in 9Router response: {json.dumps(resp)[:1000]}")
    msg = choices[0].get("message") or {}
    content = msg.get("content") or ""
    if isinstance(content, list):
        parts = [p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text"]
        content = "\n".join(parts)
    reasoning = msg.get("reasoning_content") or msg.get("reasoning") or ""
    tool_calls = msg.get("tool_calls") or []
    finish_reason = choices[0].get("finish_reason")
    usage = resp.get("usage") or {}

    return {
        "requested_model": model,
        "model": resp.get("model") or model,
        "content": str(content).strip(),
        "reasoning": str(reasoning).strip() if reasoning else "",
        "tool_calls": tool_calls if isinstance(tool_calls, list) else [],
        "finish_reason": finish_reason,
        "usage": usage,
        "elapsed_seconds": elapsed,
        "fallback_used": False,
    }


def call_chat_completion(
    cfg: dict[str, Any],
    model: str,
    messages: list[dict[str, Any]],
    temperature: float | None = None,
    max_tokens: int | None = None,
    reasoning_effort: str | None = None,
    tools: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Execute chat completion with controlled fallback ONLY to configured fallback_models."""
    try:
        return _single_chat_completion(
            cfg=cfg,
            model=model,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            reasoning_effort=reasoning_effort,
            tools=tools,
        )
    except TransientRouterError as primary_exc:
        fallbacks = [m for m in _normalize_model_list(cfg.get("fallback_models")) if m != model]
        allowed = _normalize_model_list(cfg.get("allowed_models"))
        if allowed:
            fallbacks = [m for m in fallbacks if m in allowed]
        if not fallbacks:
            raise

        last_exc: Exception = primary_exc
        for fb in fallbacks:
            try:
                res = _single_chat_completion(
                    cfg=cfg,
                    model=fb,
                    messages=messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    reasoning_effort=reasoning_effort,
                    tools=tools,
                )
                res["fallback_used"] = True
                res["fallback_from"] = model
                res["fallback_reason"] = str(primary_exc)[:300]
                return res
            except TransientRouterError as fb_exc:
                last_exc = fb_exc
                continue
        raise last_exc


# ---------------------------------------------------------------------------
# Workspace-scoped internal tools for `ninerouter_execute`
# ---------------------------------------------------------------------------


def build_executor_tool_schemas(allow_write: bool, allow_shell: bool) -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = [
        {
            "type": "function",
            "function": {
                "name": "list_files",
                "description": "List files inside the workspace (relative paths). Ignores .git, node_modules, build artifacts.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Subdirectory relative to workspace root (default '.')."},
                        "max_depth": {"type": "integer", "description": "Max traversal depth (default 3, max 6)."},
                        "limit": {"type": "integer", "description": "Max entries to return (default 150, max 400)."},
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "search_text",
                "description": "Search for a literal string or regex across text files in the workspace.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "pattern": {"type": "string", "description": "Text or regex pattern to search."},
                        "path": {"type": "string", "description": "Relative file or directory to search (default '.')."},
                        "regex": {"type": "boolean", "description": "Treat pattern as regex (default false)."},
                        "limit": {"type": "integer", "description": "Max matching lines (default 40, max 100)."},
                    },
                    "required": ["pattern"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "Read a range of lines from a file inside the workspace.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Relative path to file inside workspace."},
                        "start_line": {"type": "integer", "description": "1-based start line (default 1)."},
                        "end_line": {"type": "integer", "description": "1-based inclusive end line (default 250)."},
                    },
                    "required": ["path"],
                },
            },
        },
    ]

    if allow_write:
        tools.extend(
            [
                {
                    "type": "function",
                    "function": {
                        "name": "edit_file",
                        "description": "Replace exact text inside an existing workspace file.",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "path": {"type": "string", "description": "Relative path to file inside workspace."},
                                "target": {"type": "string", "description": "Exact existing text to replace."},
                                "replacement": {"type": "string", "description": "Replacement text."},
                                "replace_all": {"type": "boolean", "description": "Replace all occurrences (default false; fails if ambiguous)."},
                            },
                            "required": ["path", "target", "replacement"],
                        },
                    },
                },
                {
                    "type": "function",
                    "function": {
                        "name": "write_file",
                        "description": "Create a new file (or overwrite existing when overwrite=true) inside the workspace.",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "path": {"type": "string", "description": "Relative path to file inside workspace."},
                                "content": {"type": "string", "description": "Full UTF-8 text content."},
                                "overwrite": {"type": "boolean", "description": "Must be true to overwrite an existing file."},
                            },
                            "required": ["path", "content"],
                        },
                    },
                },
            ]
        )

    if allow_shell:
        tools.append(
            {
                "type": "function",
                "function": {
                    "name": "run_command",
                    "description": "Run a non-interactive build, lint, git diff/status, or test command inside the workspace root.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "command": {"type": "string", "description": "Shell command to run inside workspace_root."},
                            "timeout_seconds": {"type": "integer", "description": "Timeout in seconds (default 60, max 120)."},
                        },
                        "required": ["command"],
                    },
                },
            }
        )

    return tools


def run_workspace_tool(
    name: str,
    args: dict[str, Any],
    workspace_root: Path,
    allow_write: bool,
    allow_shell: bool,
    audit: dict[str, Any],
) -> dict[str, Any]:
    if name == "list_files":
        rel = str(args.get("path") or ".")
        base = resolve_in_workspace(workspace_root, rel)
        if not base.is_dir():
            return {"error": f"Not a directory: {rel}"}
        max_depth = max(1, min(int(args.get("max_depth", 3)), 6))
        limit = max(1, min(int(args.get("limit", 150)), 400))
        entries: list[str] = []
        base_depth = len(base.parts)
        for cur, dirs, files in os.walk(base):
            cur_p = Path(cur)
            depth = len(cur_p.parts) - base_depth
            dirs[:] = sorted(d for d in dirs if d not in IGNORED_DIRS and not d.startswith(".git"))
            if depth >= max_depth:
                dirs[:] = []
            for fname in sorted(files):
                fp = cur_p / fname
                if is_sensitive_path(fp):
                    continue
                entries.append(str(fp.relative_to(workspace_root)))
                if len(entries) >= limit:
                    return {"files": entries, "truncated": True}
        return {"files": entries, "truncated": False}

    if name == "search_text":
        pattern = str(args.get("pattern") or "")
        if not pattern:
            return {"error": "`pattern` is required"}
        rel = str(args.get("path") or ".")
        target = resolve_in_workspace(workspace_root, rel)
        use_regex = bool(args.get("regex", False))
        limit = max(1, min(int(args.get("limit", 40)), 100))
        compiled = re.compile(pattern) if use_regex else None

        matches: list[str] = []
        files_to_scan: list[Path] = []
        if target.is_file():
            files_to_scan = [target]
        elif target.is_dir():
            for cur, dirs, files in os.walk(target):
                dirs[:] = sorted(d for d in dirs if d not in IGNORED_DIRS)
                for fname in sorted(files):
                    fp = Path(cur) / fname
                    if not is_sensitive_path(fp):
                        files_to_scan.append(fp)
        else:
            return {"error": f"Path not found: {rel}"}

        for fp in files_to_scan:
            try:
                if fp.stat().st_size > 1_000_000:
                    continue
                raw = fp.read_bytes()
                if b"\x00" in raw[:4096]:
                    continue
                text = raw.decode("utf-8", errors="replace")
            except Exception:
                continue
            rel_name = str(fp.relative_to(workspace_root))
            for idx, line in enumerate(text.splitlines(), start=1):
                hit = bool(compiled.search(line)) if compiled else (pattern in line)
                if hit:
                    matches.append(f"{rel_name}:{idx}: {line[:240]}")
                    if len(matches) >= limit:
                        return {"matches": matches, "truncated": True}
        return {"matches": matches, "truncated": False}

    if name == "read_file":
        rel = str(args.get("path") or "")
        fp = resolve_in_workspace(workspace_root, rel)
        if not fp.is_file():
            return {"error": f"File not found: {rel}"}
        start_line = max(1, int(args.get("start_line", 1)))
        end_line = max(start_line, int(args.get("end_line", start_line + 249)))
        lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
        total = len(lines)
        sliced = lines[start_line - 1 : end_line]
        numbered = "\n".join(f"{start_line + i}: {ln}" for i, ln in enumerate(sliced))
        truncated = False
        if len(numbered.encode("utf-8")) > MAX_READ_OUTPUT_BYTES:
            numbered = numbered.encode("utf-8")[:MAX_READ_OUTPUT_BYTES].decode("utf-8", errors="replace")
            truncated = True
        rel_clean = str(fp.relative_to(workspace_root))
        if rel_clean not in audit["files_read"]:
            audit["files_read"].append(rel_clean)
        return {
            "path": rel_clean,
            "total_lines": total,
            "start_line": start_line,
            "end_line": min(end_line, total),
            "truncated": truncated,
            "content": numbered,
        }

    if name == "edit_file":
        if not allow_write:
            return {"error": "Write access is disabled (allow_write=false)."}
        rel = str(args.get("path") or "")
        fp = resolve_in_workspace(workspace_root, rel)
        if not fp.is_file():
            return {"error": f"File not found: {rel}"}
        target_str = str(args.get("target") or "")
        replacement = str(args.get("replacement") if args.get("replacement") is not None else "")
        replace_all = bool(args.get("replace_all", False))
        if not target_str:
            return {"error": "`target` must be non-empty"}
        content = fp.read_text(encoding="utf-8", errors="replace")
        count = content.count(target_str)
        if count == 0:
            return {"error": "Target text not found in file. Re-read the file to get exact lines."}
        if count > 1 and not replace_all:
            return {"error": f"Target text matched {count} times; provide more surrounding context or set replace_all=true."}
        new_content = content.replace(target_str, replacement) if replace_all else content.replace(target_str, replacement, 1)
        fp.write_text(new_content, encoding="utf-8")
        rel_clean = str(fp.relative_to(workspace_root))
        if rel_clean not in audit["files_modified"]:
            audit["files_modified"].append(rel_clean)
        return {"ok": True, "path": rel_clean, "replacements": count if replace_all else 1}

    if name == "write_file":
        if not allow_write:
            return {"error": "Write access is disabled (allow_write=false)."}
        rel = str(args.get("path") or "")
        fp = resolve_in_workspace(workspace_root, rel)
        overwrite = bool(args.get("overwrite", False))
        if fp.exists() and not overwrite:
            return {"error": f"File already exists ({rel}); set overwrite=true or use edit_file."}
        content = str(args.get("content") if args.get("content") is not None else "")
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
        rel_clean = str(fp.relative_to(workspace_root))
        if rel_clean not in audit["files_modified"]:
            audit["files_modified"].append(rel_clean)
        return {"ok": True, "path": rel_clean, "bytes_written": len(content.encode("utf-8"))}

    if name == "run_command":
        if not allow_shell:
            return {"error": "Shell execution is disabled (allow_shell=false)."}
        cmd = str(args.get("command") or "").strip()
        if not cmd:
            return {"error": "`command` is required"}
        for pat in BLOCKED_SHELL_PATTERNS:
            if pat.search(cmd):
                return {"error": f"Blocked potentially destructive or privileged command: {cmd}"}
        timeout_s = max(5, min(int(args.get("timeout_seconds", 60)), 120))
        try:
            proc = subprocess.run(
                ["/bin/bash", "-lc", cmd],
                cwd=str(workspace_root),
                capture_output=True,
                text=True,
                timeout=timeout_s,
            )
            combined = proc.stdout or ""
            if proc.stderr:
                combined = f"{combined}\n--- STDERR ---\n{proc.stderr}" if combined else proc.stderr
            truncated = False
            if len(combined.encode("utf-8")) > MAX_CMD_OUTPUT_BYTES:
                combined = combined.encode("utf-8")[:MAX_CMD_OUTPUT_BYTES].decode("utf-8", errors="replace")
                truncated = True
            audit["commands_run"].append({"command": cmd, "exit_code": proc.returncode})
            return {"exit_code": proc.returncode, "truncated": truncated, "output": combined}
        except subprocess.TimeoutExpired:
            audit["commands_run"].append({"command": cmd, "exit_code": -1, "timeout": True})
            return {"error": f"Command timed out after {timeout_s}s"}

    return {"error": f"Unknown executor tool: {name}"}


# ---------------------------------------------------------------------------
# Public MCP tools
# ---------------------------------------------------------------------------


def tool_status(_args: dict[str, Any]) -> dict[str, Any]:
    cfg = load_config()
    api_key = str(cfg.get("api_key") or "").strip()
    reachable = False
    model_count = 0
    error = None
    try:
        data = http_json(f"{cfg['base_url']}/models", method="GET", api_key=api_key, timeout=10)
        models = data.get("data") or []
        reachable = True
        model_count = len(models)
    except Exception as exc:
        error = str(exc)

    sessions = []
    if SESSION_DIR.is_dir():
        for p in sorted(SESSION_DIR.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True)[:10]:
            sessions.append(p.stem)

    return {
        "server_version": SERVER_VERSION,
        "base_url": cfg["base_url"],
        "reachable": reachable,
        "available_models_count": model_count,
        "api_key_configured": bool(api_key),
        "default_mode": cfg.get("default_mode", DEFAULT_MODE),
        "executor_model": resolve_executor_model(cfg) or None,
        "planner_model": resolve_planner_model(cfg) or None,
        "reviewer_model": resolve_reviewer_model(cfg) or None,
        "allowed_models": cfg.get("allowed_models") or [],
        "fallback_models": cfg.get("fallback_models") or [],
        "lock_default_models": bool(cfg.get("lock_default_models")),
        "timeout_seconds": cfg.get("timeout_seconds"),
        "reasoning_effort": cfg.get("reasoning_effort"),
        "config_path": str(CONFIG_PATH),
        "recent_sessions": sessions,
        "error": error,
    }


def tool_list_models(args: dict[str, Any]) -> dict[str, Any]:
    cfg = load_config()
    query = str(args.get("query") or "").strip().lower()
    owned_by = str(args.get("owned_by") or "").strip().lower()
    reasoning_only = bool(args.get("reasoning_only", False))
    limit = max(1, min(int(args.get("limit", 30)), 200))

    data = http_json(f"{cfg['base_url']}/models", method="GET", api_key=str(cfg.get("api_key") or ""), timeout=15)
    raw_models = data.get("data") or []

    owners_count: dict[str, int] = {}
    matched = []
    for item in raw_models:
        mid = str(item.get("id") or "")
        owner = str(item.get("owned_by") or "")
        owners_count[owner] = owners_count.get(owner, 0) + 1
        caps = item.get("capabilities") or {}
        has_reasoning = bool(caps.get("reasoning"))

        if owned_by and owner.lower() != owned_by:
            continue
        if query and query not in mid.lower() and query not in owner.lower():
            continue
        if reasoning_only and not has_reasoning:
            continue

        matched.append(
            {
                "id": mid,
                "owned_by": owner,
                "reasoning": has_reasoning,
                "tools": bool(caps.get("tools")),
                "vision": bool(caps.get("vision")),
            }
        )

    return {
        "configured_models": {
            "default_mode": cfg.get("default_mode"),
            "executor_model": resolve_executor_model(cfg) or None,
            "planner_model": resolve_planner_model(cfg) or None,
            "reviewer_model": resolve_reviewer_model(cfg) or None,
            "allowed_models": cfg.get("allowed_models") or [],
            "fallback_models": cfg.get("fallback_models") or [],
            "lock_default_models": bool(cfg.get("lock_default_models")),
        },
        "total_catalog_models": len(raw_models),
        "matched_count": len(matched),
        "showing": min(len(matched), limit),
        "owners_summary": dict(sorted(owners_count.items(), key=lambda kv: -kv[1])[:25]),
        "models": matched[:limit],
    }


def tool_set_default_model(args: dict[str, Any]) -> dict[str, Any]:
    updates: dict[str, Any] = {}
    if "default_mode" in args and args["default_mode"] is not None:
        mode = str(args["default_mode"]).strip()
        if mode not in ("agy-planner", "9router-planner"):
            raise ValueError("`default_mode` must be 'agy-planner' or '9router-planner'")
        updates["default_mode"] = mode
    if "executor_model" in args and args["executor_model"] is not None:
        updates["executor_model"] = str(args["executor_model"]).strip()
    if "planner_model" in args and args["planner_model"] is not None:
        updates["planner_model"] = str(args["planner_model"]).strip()
    if "reviewer_model" in args and args["reviewer_model"] is not None:
        updates["reviewer_model"] = str(args["reviewer_model"]).strip()
    if "allowed_models" in args:
        updates["allowed_models"] = _normalize_model_list(args["allowed_models"])
    if "fallback_models" in args:
        updates["fallback_models"] = _normalize_model_list(args["fallback_models"])
    if "lock_default_models" in args and args["lock_default_models"] is not None:
        updates["lock_default_models"] = bool(args["lock_default_models"])
    if "base_url" in args and args["base_url"] is not None:
        updates["base_url"] = str(args["base_url"]).strip().rstrip("/")
    if "reasoning_effort" in args:
        val = args["reasoning_effort"]
        updates["reasoning_effort"] = str(val).strip() if val else None
    if not updates:
        raise ValueError(
            "Provide at least one of: default_mode, executor_model, planner_model, reviewer_model, "
            "allowed_models, fallback_models, lock_default_models, base_url, reasoning_effort"
        )

    cfg = save_config_fields(updates)
    return {
        "saved": True,
        "config_path": str(CONFIG_PATH),
        "base_url": cfg["base_url"],
        "default_mode": cfg.get("default_mode"),
        "executor_model": resolve_executor_model(cfg) or None,
        "planner_model": resolve_planner_model(cfg) or None,
        "reviewer_model": resolve_reviewer_model(cfg) or None,
        "allowed_models": cfg.get("allowed_models") or [],
        "fallback_models": cfg.get("fallback_models") or [],
        "lock_default_models": bool(cfg.get("lock_default_models")),
        "reasoning_effort": cfg.get("reasoning_effort"),
    }


def tool_delegate(args: dict[str, Any]) -> dict[str, Any]:
    """Read-only Worker: Antigravity (Neon) plans, 9Router drafts code/patches/analysis."""
    cfg = load_config()
    instructions = str(args.get("instructions") or "").strip()
    if not instructions:
        raise ValueError("`instructions` is required")

    model, guard_note = resolve_role_model_guarded(cfg, "executor", args.get("model"))
    sid = sanitize_session_id(args.get("session_id"))

    file_block, file_warnings = read_context_files(
        args.get("file_paths"),
        max_bytes_per_file=int(args.get("max_bytes_per_file", DEFAULT_MAX_FILE_BYTES)),
    )

    parts = [f"### PLANNER INSTRUCTIONS\n{instructions}"]
    plan_ctx = str(args.get("plan_context") or "").strip()
    if plan_ctx:
        parts.append(f"### PLAN / ARCHITECTURE CONTEXT\n{plan_ctx}")
    if file_block:
        parts.append(f"### ATTACHED FILES\n{file_block}")
    user_msg = "\n\n".join(parts)

    with get_session_lock(sid):
        session = load_session(sid)
        messages: list[dict[str, Any]] = list(session.get("messages") or [])
        if not messages:
            messages.append({"role": "system", "content": DELEGATE_WORKER_SYSTEM_PROMPT})
        messages.append({"role": "user", "content": user_msg})

        res = call_chat_completion(
            cfg=cfg,
            model=model,
            messages=messages,
            temperature=args.get("temperature"),
            max_tokens=args.get("max_tokens"),
            reasoning_effort=args.get("reasoning_effort"),
        )

        output_text = res["content"] or res["reasoning"]
        messages.append({"role": "assistant", "content": output_text})
        session["messages"] = messages
        session["executor_model"] = res["requested_model"]
        save_session(session)

    out: dict[str, Any] = {
        "session_id": sid,
        "requested_model": res["requested_model"],
        "model": res["model"],
        "elapsed_seconds": res["elapsed_seconds"],
        "finish_reason": res["finish_reason"],
        "usage": res["usage"],
        "result": output_text,
    }
    if guard_note:
        out["model_override_blocked"] = guard_note
    if res.get("fallback_used"):
        out["fallback_used"] = True
        out["fallback_from"] = res.get("fallback_from")
        out["fallback_reason"] = res.get("fallback_reason")
    if file_warnings:
        out["file_warnings"] = file_warnings
    if args.get("include_reasoning") and res["reasoning"]:
        out["reasoning"] = res["reasoning"]
    return out


def tool_execute(args: dict[str, Any]) -> dict[str, Any]:
    """Workspace-jailed Agentic Executor: Antigravity (Neon) plans, 9Router executes via tool calls."""
    cfg = load_config()
    instructions = str(args.get("instructions") or "").strip()
    if not instructions:
        raise ValueError("`instructions` is required")

    workspace_root = validate_workspace_root(str(args.get("workspace_root") or ""))
    allow_write = bool(args.get("allow_write", False))
    allow_shell = bool(args.get("allow_shell", False))
    max_turns = max(1, min(int(args.get("max_turns", 8)), MAX_EXEC_TURNS_LIMIT))
    model, guard_note = resolve_role_model_guarded(cfg, "executor", args.get("model"))
    sid = sanitize_session_id(args.get("session_id"))

    file_block, file_warnings = read_context_files(
        args.get("file_paths"),
        max_bytes_per_file=int(args.get("max_bytes_per_file", DEFAULT_MAX_FILE_BYTES)),
    )

    tools = build_executor_tool_schemas(allow_write=allow_write, allow_shell=allow_shell)
    mode_note = (
        f"Workspace root: {workspace_root}\n"
        f"Permissions: read=true, allow_write={str(allow_write).lower()}, allow_shell={str(allow_shell).lower()}\n"
        f"Max tool turns: {max_turns}"
    )

    parts = [f"### EXECUTION ENVIRONMENT\n{mode_note}", f"### PLANNER INSTRUCTIONS\n{instructions}"]
    plan_ctx = str(args.get("plan_context") or "").strip()
    if plan_ctx:
        parts.append(f"### PLAN / CONTEXT\n{plan_ctx}")
    if file_block:
        parts.append(f"### PRE-ATTACHED FILES\n{file_block}")
    user_msg = "\n\n".join(parts)

    audit: dict[str, Any] = {
        "files_read": [],
        "files_modified": [],
        "commands_run": [],
        "trace": [],
    }
    usage_total = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    t0 = time.monotonic()
    final_text = ""
    last_model = model
    last_requested = model
    fallback_events: list[dict[str, Any]] = []
    status = "MAX_TURNS"
    turns_used = 0

    with get_session_lock(sid):
        session = load_session(sid)
        messages: list[dict[str, Any]] = list(session.get("messages") or [])
        if not messages:
            messages.append({"role": "system", "content": EXECUTOR_AGENT_SYSTEM_PROMPT})
        messages.append({"role": "user", "content": user_msg})

        for turn in range(1, max_turns + 1):
            turns_used = turn
            res = call_chat_completion(
                cfg=cfg,
                model=model,
                messages=messages,
                temperature=args.get("temperature"),
                max_tokens=args.get("max_tokens"),
                reasoning_effort=args.get("reasoning_effort"),
                tools=tools,
            )
            last_model = res["model"]
            last_requested = res["requested_model"]
            if res.get("fallback_used"):
                fallback_events.append(
                    {
                        "turn": turn,
                        "from": res.get("fallback_from"),
                        "to": res["requested_model"],
                        "reason": res.get("fallback_reason"),
                    }
                )
            u = res.get("usage") or {}
            for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
                if isinstance(u.get(k), int):
                    usage_total[k] += u[k]

            tool_calls = res.get("tool_calls") or []
            if tool_calls:
                assistant_msg: dict[str, Any] = {
                    "role": "assistant",
                    "content": res["content"] or "",
                    "tool_calls": tool_calls,
                }
                messages.append(assistant_msg)

                for tc in tool_calls:
                    tc_id = str(tc.get("id") or f"call_{uuid.uuid4().hex[:8]}")
                    fn_obj = tc.get("function") or {}
                    fn_name = str(fn_obj.get("name") or "")
                    raw_args = fn_obj.get("arguments")
                    if isinstance(raw_args, dict):
                        parsed_args = raw_args
                    elif isinstance(raw_args, str) and raw_args.strip():
                        try:
                            parsed_args = json.loads(raw_args)
                        except json.JSONDecodeError as exc:
                            parsed_args = None
                            tool_res = {"error": f"Invalid JSON arguments for {fn_name}: {exc}"}
                    else:
                        parsed_args = {}

                    if parsed_args is not None:
                        try:
                            tool_res = run_workspace_tool(
                                name=fn_name,
                                args=parsed_args,
                                workspace_root=workspace_root,
                                allow_write=allow_write,
                                allow_shell=allow_shell,
                                audit=audit,
                            )
                        except Exception as exc:
                            tool_res = {"error": str(exc)}

                    audit["trace"].append(
                        {
                            "turn": turn,
                            "tool": fn_name,
                            "ok": "error" not in tool_res,
                            "arg_keys": sorted(parsed_args.keys()) if isinstance(parsed_args, dict) else [],
                        }
                    )
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc_id,
                            "content": json.dumps(tool_res, ensure_ascii=False),
                        }
                    )
                continue

            final_text = res["content"] or res["reasoning"]
            messages.append({"role": "assistant", "content": final_text})
            status = "COMPLETED"
            for ln in [x.strip() for x in final_text.splitlines() if x.strip()][:5]:
                m = re.match(r"^(?:\*\*)?STATUS(?:\*\*)?\s*:\s*(COMPLETED|NEEDS_PLANNER)\b", ln, re.IGNORECASE)
                if m:
                    status = m.group(1).upper()
                    break
            break

        session["messages"] = messages
        session["executor_model"] = last_requested
        save_session(session)

    out: dict[str, Any] = {
        "session_id": sid,
        "status": status,
        "requested_model": last_requested,
        "model": last_model,
        "workspace_root": str(workspace_root),
        "allow_write": allow_write,
        "allow_shell": allow_shell,
        "turns_used": turns_used,
        "elapsed_seconds": round(time.monotonic() - t0, 2),
        "usage": usage_total,
        "files_read": audit["files_read"],
        "files_modified": audit["files_modified"],
        "commands_run": audit["commands_run"],
        "tool_trace": audit["trace"],
        "report": final_text or "Reached max_turns before emitting a final summary. Inspect tool_trace and files_modified.",
    }
    if guard_note:
        out["model_override_blocked"] = guard_note
    if fallback_events:
        out["fallback_events"] = fallback_events
    if file_warnings:
        out["file_warnings"] = file_warnings
    return out


def tool_plan(args: dict[str, Any]) -> dict[str, Any]:
    cfg = load_config()
    task = str(args.get("task") or "").strip()
    if not task:
        raise ValueError("`task` is required")

    model, guard_note = resolve_role_model_guarded(cfg, "planner", args.get("model"))
    sid = sanitize_session_id(args.get("session_id"))

    file_block, file_warnings = read_context_files(
        args.get("file_paths"),
        max_bytes_per_file=int(args.get("max_bytes_per_file", DEFAULT_MAX_FILE_BYTES)),
    )

    user_parts = [f"### TASK\n{task}"]
    context = str(args.get("context") or "").strip()
    if context:
        user_parts.append(f"### WORKSPACE CONTEXT\n{context}")
    if file_block:
        user_parts.append(f"### ATTACHED FILES\n{file_block}")
    user_msg = "\n\n".join(user_parts)

    with get_session_lock(sid):
        session = load_session(sid)
        messages: list[dict[str, Any]] = list(session.get("messages") or [])
        if not messages:
            messages.append({"role": "system", "content": PLANNER_SYSTEM_PROMPT})
        messages.append({"role": "user", "content": user_msg})

        res = call_chat_completion(
            cfg=cfg,
            model=model,
            messages=messages,
            temperature=args.get("temperature"),
            max_tokens=args.get("max_tokens"),
            reasoning_effort=args.get("reasoning_effort"),
        )

        assistant_text = res["content"] or res["reasoning"]
        messages.append({"role": "assistant", "content": assistant_text})
        session["messages"] = messages
        session["planner_model"] = res["requested_model"]
        save_session(session)

    out: dict[str, Any] = {
        "session_id": sid,
        "requested_model": res["requested_model"],
        "model": res["model"],
        "elapsed_seconds": res["elapsed_seconds"],
        "finish_reason": res["finish_reason"],
        "usage": res["usage"],
        "plan": assistant_text,
    }
    if guard_note:
        out["model_override_blocked"] = guard_note
    if res.get("fallback_used"):
        out["fallback_used"] = True
        out["fallback_from"] = res.get("fallback_from")
        out["fallback_reason"] = res.get("fallback_reason")
    if file_warnings:
        out["file_warnings"] = file_warnings
    if args.get("include_reasoning") and res["reasoning"]:
        out["reasoning"] = res["reasoning"]
    return out


def tool_review(args: dict[str, Any]) -> dict[str, Any]:
    cfg = load_config()
    sid = sanitize_session_id(args.get("session_id"))
    progress = str(args.get("progress_summary") or "").strip()
    if not progress:
        raise ValueError("`progress_summary` is required")

    phase = str(args.get("phase") or "final_review").strip().lower()
    if phase not in ("replan", "final_review", "checkpoint"):
        phase = "final_review"

    file_block, file_warnings = read_context_files(
        args.get("file_paths"),
        max_bytes_per_file=int(args.get("max_bytes_per_file", DEFAULT_MAX_FILE_BYTES)),
    )

    parts = [f"### REVIEW PHASE: {phase.upper()}", f"### EXECUTOR PROGRESS\n{progress}"]
    diff_out = str(args.get("diff_or_output") or "").strip()
    if diff_out:
        parts.append(f"### DIFF / COMMAND OUTPUT\n{diff_out}")
    errors = str(args.get("errors") or "").strip()
    if errors:
        parts.append(f"### ERRORS / FRICTION\n{errors}")
    if file_block:
        parts.append(f"### ATTACHED FILES\n{file_block}")
    parts.append(
        "Follow the reviewer format: line 1 MUST be `VERDICT: DONE`, `VERDICT: CONTINUE`, or `VERDICT: REPLAN`."
    )
    user_msg = "\n\n".join(parts)

    with get_session_lock(sid):
        session = load_session(sid)
        model, guard_note = resolve_role_model_guarded(
            cfg, "reviewer", args.get("model"), session_fallback=session.get("planner_model")
        )
        messages: list[dict[str, Any]] = list(session.get("messages") or [])
        messages.append({"role": "system", "content": REVIEWER_SYSTEM_PROMPT})
        messages.append({"role": "user", "content": user_msg})

        res = call_chat_completion(
            cfg=cfg,
            model=model,
            messages=messages,
            temperature=args.get("temperature"),
            max_tokens=args.get("max_tokens"),
            reasoning_effort=args.get("reasoning_effort"),
        )

        review_text = res["content"] or res["reasoning"]
        verdict = "UNKNOWN"
        for ln in [x.strip() for x in review_text.splitlines() if x.strip()][:5]:
            m = re.match(r"^(?:\*\*)?VERDICT(?:\*\*)?\s*:\s*(DONE|CONTINUE|REPLAN)\b", ln, re.IGNORECASE)
            if m:
                verdict = m.group(1).upper()
                break

        messages.append({"role": "assistant", "content": review_text})
        session["messages"] = messages
        save_session(session)

    out: dict[str, Any] = {
        "session_id": sid,
        "phase": phase,
        "verdict": verdict,
        "requested_model": res["requested_model"],
        "model": res["model"],
        "elapsed_seconds": res["elapsed_seconds"],
        "finish_reason": res["finish_reason"],
        "usage": res["usage"],
        "review": review_text,
    }
    if guard_note:
        out["model_override_blocked"] = guard_note
    if res.get("fallback_used"):
        out["fallback_used"] = True
        out["fallback_from"] = res.get("fallback_from")
        out["fallback_reason"] = res.get("fallback_reason")
    if file_warnings:
        out["file_warnings"] = file_warnings
    if args.get("include_reasoning") and res["reasoning"]:
        out["reasoning"] = res["reasoning"]
    return out


def tool_chat(args: dict[str, Any]) -> dict[str, Any]:
    cfg = load_config()
    prompt = str(args.get("prompt") or "").strip()
    if not prompt:
        raise ValueError("`prompt` is required")

    model, guard_note = resolve_role_model_guarded(cfg, "chat", args.get("model"))
    system_prompt = str(args.get("system_prompt") or "").strip()
    use_session = bool(args.get("session_id"))
    sid = sanitize_session_id(args.get("session_id")) if use_session else None

    file_block, file_warnings = read_context_files(
        args.get("file_paths"),
        max_bytes_per_file=int(args.get("max_bytes_per_file", DEFAULT_MAX_FILE_BYTES)),
    )
    user_msg = prompt if not file_block else f"{prompt}\n\n### ATTACHED FILES\n{file_block}"

    if sid:
        with get_session_lock(sid):
            session = load_session(sid)
            messages: list[dict[str, Any]] = list(session.get("messages") or [])
            if system_prompt and not any(m.get("role") == "system" for m in messages):
                messages.insert(0, {"role": "system", "content": system_prompt})
            messages.append({"role": "user", "content": user_msg})

            res = call_chat_completion(
                cfg=cfg,
                model=model,
                messages=messages,
                temperature=args.get("temperature"),
                max_tokens=args.get("max_tokens"),
                reasoning_effort=args.get("reasoning_effort"),
            )
            reply_text = res["content"] or res["reasoning"]
            messages.append({"role": "assistant", "content": reply_text})
            session["messages"] = messages
            save_session(session)
    else:
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": user_msg})
        res = call_chat_completion(
            cfg=cfg,
            model=model,
            messages=messages,
            temperature=args.get("temperature"),
            max_tokens=args.get("max_tokens"),
            reasoning_effort=args.get("reasoning_effort"),
        )
        reply_text = res["content"] or res["reasoning"]

    out: dict[str, Any] = {
        "requested_model": res["requested_model"],
        "model": res["model"],
        "elapsed_seconds": res["elapsed_seconds"],
        "finish_reason": res["finish_reason"],
        "usage": res["usage"],
        "response": reply_text,
    }
    if sid:
        out["session_id"] = sid
    if guard_note:
        out["model_override_blocked"] = guard_note
    if res.get("fallback_used"):
        out["fallback_used"] = True
        out["fallback_from"] = res.get("fallback_from")
        out["fallback_reason"] = res.get("fallback_reason")
    if file_warnings:
        out["file_warnings"] = file_warnings
    if args.get("include_reasoning") and res["reasoning"]:
        out["reasoning"] = res["reasoning"]
    return out


MODEL_PARAM_DESC = (
    "LEAVE OMITTED to use the user's configured default model from config.json. "
    "Only pass this when the user explicitly names a different model ID in their prompt; "
    "when allowed_models or lock_default_models is active, unauthorized overrides are automatically blocked."
)

MCP_TOOLS = [
    {
        "name": "ninerouter_status",
        "description": "Check local 9Router connectivity, active orchestration mode, configured executor/planner/reviewer models, allowed_models/fallback_models lock settings, API key presence (never reveals key), and recent sessions.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "ninerouter_list_models",
        "description": "List models exposed by local 9Router (/v1/models) with optional filtering by substring query, owned_by prefix, or reasoning capability. Always returns configured_models first.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Case-insensitive substring filter (e.g., 'glm', 'deepseek', 'claude', 'qwen', 'kimi')."},
                "owned_by": {"type": "string", "description": "Exact provider prefix filter (e.g., 'ih', 'II', 'ds', 'coa')."},
                "reasoning_only": {"type": "boolean", "description": "If true, only return reasoning-capable models."},
                "limit": {"type": "integer", "description": "Max models to return (default 30, max 200)."},
            },
        },
    },
    {
        "name": "ninerouter_set_default_model",
        "description": "Save default_mode, executor_model, planner_model, reviewer_model, allowed_models, fallback_models, lock_default_models, base_url, or reasoning_effort in ~/.config/9router-orchestrator/config.json (never modifies or reveals api_key).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "default_mode": {"type": "string", "enum": ["agy-planner", "9router-planner"]},
                "executor_model": {"type": "string", "description": "Default 9Router model ID for ninerouter_execute and ninerouter_delegate."},
                "planner_model": {"type": "string", "description": "Default 9Router model ID for ninerouter_plan."},
                "reviewer_model": {"type": "string", "description": "Default 9Router model ID for ninerouter_review."},
                "allowed_models": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional allowlist of permitted 9Router model IDs (pass [] to clear).",
                },
                "fallback_models": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional ordered fallback model IDs used automatically on transient 429/5xx/timeout errors.",
                },
                "lock_default_models": {"type": "boolean", "description": "When true, ignore unauthorized model overrides."},
                "base_url": {"type": "string", "description": "9Router OpenAI-compatible base URL (default http://127.0.0.1:20128/v1)."},
                "reasoning_effort": {"type": "string", "description": "Optional reasoning_effort ('low', 'medium', 'high') or empty string to clear."},
            },
        },
    },
    {
        "name": "ninerouter_execute",
        "description": "Mode agy-planner (Antigravity Neon = Planner, 9Router = Executor): run the configured 9Router Executor model in a workspace-jailed OpenAI tool-calling loop. OMIT `model` so the user's configured executor_model is used.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace_root": {"type": "string", "description": "Absolute path to the target project workspace directory (strict jail boundary)."},
                "instructions": {"type": "string", "description": "Concrete step-by-step plan and verification instructions from the Planner."},
                "plan_context": {"type": "string", "description": "Optional architectural context, constraints, or previous findings."},
                "file_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional key file paths to pre-attach so the Executor skips initial reads.",
                },
                "allow_write": {"type": "boolean", "description": "Allow the 9Router Executor to edit/create files inside workspace_root (default false)."},
                "allow_shell": {"type": "boolean", "description": "Allow the 9Router Executor to run build/test commands inside workspace_root (default false)."},
                "max_turns": {"type": "integer", "description": "Maximum tool-calling turns (default 8, max 20)."},
                "model": {"type": "string", "description": MODEL_PARAM_DESC},
                "session_id": {"type": "string", "description": "Optional existing session_id to resume after Planner repairs the plan."},
                "reasoning_effort": {"type": "string"},
                "temperature": {"type": "number"},
                "max_tokens": {"type": "integer"},
            },
            "required": ["workspace_root", "instructions"],
        },
    },
    {
        "name": "ninerouter_delegate",
        "description": "Mode agy-planner (safe read-only Worker): send Planner instructions and file_paths to the configured 9Router Worker model to draft code, patches, or analysis without writing to disk. OMIT `model` to use executor_model.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "instructions": {"type": "string", "description": "Concrete sub-task or implementation specification from the Planner."},
                "plan_context": {"type": "string", "description": "Optional architecture context or constraints."},
                "file_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional absolute file paths attached directly from disk.",
                },
                "model": {"type": "string", "description": MODEL_PARAM_DESC},
                "session_id": {"type": "string", "description": "Optional session_id to iterate on drafted changes."},
                "reasoning_effort": {"type": "string"},
                "temperature": {"type": "number"},
                "max_tokens": {"type": "integer"},
                "include_reasoning": {"type": "boolean"},
            },
            "required": ["instructions"],
        },
    },
    {
        "name": "ninerouter_plan",
        "description": "Mode 9router-planner: ask the configured 9Router Planner model to produce a structured execution plan, verification checks, and replan triggers. OMIT `model` to use planner_model.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "string", "description": "The user's goal or engineering task to plan."},
                "context": {"type": "string", "description": "Concise workspace structure, constraints, or prior findings."},
                "file_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional absolute paths to relevant source files to attach directly from disk.",
                },
                "model": {"type": "string", "description": MODEL_PARAM_DESC},
                "session_id": {"type": "string", "description": "Optional existing orchestrator session_id to continue."},
                "reasoning_effort": {"type": "string"},
                "temperature": {"type": "number"},
                "max_tokens": {"type": "integer"},
                "include_reasoning": {"type": "boolean"},
            },
            "required": ["task"],
        },
    },
    {
        "name": "ninerouter_review",
        "description": "Ask the configured 9Router Cross-Reviewer/Planner model to inspect diffs, test outputs, or errors and return VERDICT (DONE | CONTINUE | REPLAN). OMIT `model` to use reviewer_model.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "description": "Session ID returned by ninerouter_plan or ninerouter_execute."},
                "progress_summary": {"type": "string", "description": "Summary of what was done and observed."},
                "phase": {
                    "type": "string",
                    "enum": ["replan", "checkpoint", "final_review"],
                    "description": "Review phase: 'replan', 'checkpoint', or 'final_review'.",
                },
                "diff_or_output": {"type": "string", "description": "Relevant git diff, build output, or test output."},
                "errors": {"type": "string", "description": "Error messages or failing verification output."},
                "file_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional modified or newly relevant file paths to attach.",
                },
                "model": {"type": "string", "description": MODEL_PARAM_DESC},
                "reasoning_effort": {"type": "string"},
                "temperature": {"type": "number"},
                "max_tokens": {"type": "integer"},
                "include_reasoning": {"type": "boolean"},
            },
            "required": ["session_id", "progress_summary"],
        },
    },
    {
        "name": "ninerouter_chat",
        "description": "Send a direct prompt to a 9Router model for second opinions or ad-hoc analysis. OMIT `model` to use the configured default model.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Prompt to send to the 9Router model."},
                "model": {"type": "string", "description": MODEL_PARAM_DESC},
                "system_prompt": {"type": "string", "description": "Optional system instruction."},
                "file_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional absolute file paths to attach from disk.",
                },
                "session_id": {"type": "string", "description": "Optional session ID for multi-turn chat."},
                "reasoning_effort": {"type": "string"},
                "temperature": {"type": "number"},
                "max_tokens": {"type": "integer"},
                "include_reasoning": {"type": "boolean"},
            },
            "required": ["prompt"],
        },
    },
]

TOOL_DISPATCH = {
    "ninerouter_status": tool_status,
    "ninerouter_list_models": tool_list_models,
    "ninerouter_set_default_model": tool_set_default_model,
    "ninerouter_execute": tool_execute,
    "ninerouter_delegate": tool_delegate,
    "ninerouter_plan": tool_plan,
    "ninerouter_review": tool_review,
    "ninerouter_chat": tool_chat,
}


def handle_request(msg: dict[str, Any]) -> dict[str, Any] | None:
    req_id = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}

    def ok(result: Any) -> dict[str, Any] | None:
        if req_id is None:
            return None
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def err(code: int, message: str) -> dict[str, Any] | None:
        if req_id is None:
            return None
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if requested in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0]
        return ok(
            {
                "protocolVersion": version,
                "capabilities": {"tools": {}, "resources": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            }
        )

    if method in ("notifications/initialized", "notifications/cancelled"):
        return None

    if method == "ping":
        return ok({})

    if method == "tools/list":
        return ok({"tools": MCP_TOOLS})

    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") or {}
        fn = TOOL_DISPATCH.get(name)
        if fn is None:
            return err(-32602, f"Unknown tool: {name}")
        try:
            result = fn(arguments)
            return ok(
                {
                    "content": [{"type": "text", "text": json.dumps(result, indent=2, ensure_ascii=False)}],
                    "isError": False,
                }
            )
        except Exception as exc:
            return ok(
                {
                    "content": [{"type": "text", "text": json.dumps({"error": str(exc)}, indent=2, ensure_ascii=False)}],
                    "isError": True,
                }
            )

    if method == "resources/list":
        return ok(
            {
                "resources": [
                    {
                        "uri": "ninerouter://status",
                        "name": "9Router Orchestrator Status",
                        "description": "Live connectivity, orchestration mode, and configured model summary.",
                        "mimeType": "application/json",
                    }
                ]
            }
        )

    if method == "resources/read":
        uri = params.get("uri")
        if uri == "ninerouter://status":
            return ok(
                {
                    "contents": [
                        {
                            "uri": uri,
                            "mimeType": "application/json",
                            "text": json.dumps(tool_status({}), indent=2, ensure_ascii=False),
                        }
                    ]
                }
            )
        return err(-32602, f"Unknown resource URI: {uri}")

    if req_id is None:
        return None
    return err(-32601, f"Method not found: {method}")


def send_json(obj: dict[str, Any]) -> None:
    line = json.dumps(obj, ensure_ascii=False) + "\n"
    with STDOUT_LOCK:
        sys.stdout.write(line)
        sys.stdout.flush()


def process_message(msg: dict[str, Any]) -> None:
    try:
        resp = handle_request(msg)
    except Exception as exc:
        log_err(f"Unhandled error: {exc}")
        req_id = msg.get("id")
        resp = (
            {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": str(exc)}}
            if req_id is not None
            else None
        )
    if resp is not None:
        send_json(resp)


def main() -> None:
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=MAX_CONCURRENT_REQUESTS)
    futures: list[concurrent.futures.Future[Any]] = []
    try:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                send_json({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
                continue

            if not isinstance(msg, dict):
                continue

            # Keep initialize synchronous so protocol handshake completes before subsequent tool calls
            if msg.get("method") in ("initialize", "notifications/initialized"):
                process_message(msg)
            else:
                futures.append(pool.submit(process_message, msg))
                if len(futures) > 64:
                    futures = [f for f in futures if not f.done()]
    finally:
        for f in futures:
            try:
                f.result()
            except Exception as exc:
                log_err(f"Worker exception: {exc}")
        pool.shutdown(wait=True)


if __name__ == "__main__":
    main()
