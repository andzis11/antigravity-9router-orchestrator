#!/usr/bin/env python3
"""Configure ~/.config/9router-orchestrator/config.json safely (0600) and test 9Router."""

from __future__ import annotations

import argparse
import getpass
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ninerouter_mcp as mcp  # noqa: E402


def cmd_list_models(query: str, reasoning_only: bool, limit: int) -> int:
    res = mcp.tool_list_models({"query": query, "reasoning_only": reasoning_only, "limit": limit})
    print("Configured:", json.dumps(res["configured_models"]))
    print(f"Total catalog: {res['total_catalog_models']} | Matched: {res['matched_count']} (showing {res['showing']})")
    print("Owners:", ", ".join(f"{k}({v})" for k, v in res["owners_summary"].items()))
    for m in res["models"]:
        flags = []
        if m["reasoning"]:
            flags.append("reasoning")
        if m["tools"]:
            flags.append("tools")
        print(f"  - {m['id']}  [{', '.join(flags) or 'chat'}]")
    return 0


def cmd_test() -> int:
    status = mcp.tool_status({})
    print(json.dumps(status, indent=2))
    if not status["reachable"]:
        print("\n[ERR] 9Router is not reachable at", status["base_url"])
        return 1
    if not status["api_key_configured"]:
        print(
            "\n[WARN] API key not configured yet. Open 9Router dashboard (http://127.0.0.1:20128 -> API Keys), "
            "copy a key, and run setup_config.py again."
        )
        return 1
    mode = status["default_mode"]
    model = status["executor_model"] if mode == "agy-planner" else status["planner_model"]
    if not model:
        print("\n[WARN] Default 9Router model not set yet. Pass --executor <model-id> or run interactive setup.")
        return 1
    role = "executor" if mode == "agy-planner" else "planner"
    print(f"\n[INFO] Testing chat completion ({mode}, {role}={model}) ...")
    res = mcp.tool_chat({"prompt": "Reply with exactly: OK_9ROUTER", "max_tokens": 64})
    print(f"[OK] Model={res['model']} ({res['elapsed_seconds']}s) -> {res['response'][:200]}")
    return 0


def interactive_setup() -> int:
    cfg = mcp.load_config()
    print("=== 9Router Orchestrator Setup (v1.2.0) ===")
    print(f"Config file: {mcp.CONFIG_PATH} (permissions 0600)\n")

    base_url = input(f"9Router Base URL [{cfg['base_url']}]: ").strip() or cfg["base_url"]
    has_key = "configured" if cfg.get("api_key") else "NOT SET - required from 9Router dashboard API Keys"
    api_key = getpass.getpass(f"9Router API Key (hidden, {has_key}; Enter to keep): ").strip()

    cur_mode = cfg.get("default_mode") or "agy-planner"
    mode = input(f"Mode (agy-planner | 9router-planner) [{cur_mode}]: ").strip() or cur_mode
    if mode not in ("agy-planner", "9router-planner"):
        print("[WARN] Invalid mode, falling back to agy-planner")
        mode = "agy-planner"

    updates: dict[str, object] = {"base_url": base_url.rstrip("/"), "default_mode": mode}
    if api_key:
        updates["api_key"] = api_key

    if mode == "agy-planner":
        cur_exec = mcp.resolve_executor_model(cfg)
        cur_rev = mcp.resolve_reviewer_model(cfg)
        executor = input(f"9Router Executor Model ID [{cur_exec}]: ").strip() or cur_exec
        reviewer = input(f"9Router Cross-Reviewer Model ID [{cur_rev}]: ").strip() or cur_rev
        if executor:
            updates["executor_model"] = executor
        if reviewer:
            updates["reviewer_model"] = reviewer
    else:
        cur_plan = mcp.resolve_planner_model(cfg)
        planner = input(f"9Router Planner Model ID [{cur_plan}]: ").strip() or cur_plan
        reviewer = input(
            f"9Router Reviewer Model ID [{cfg.get('reviewer_model') or '(same as planner)'}]: "
        ).strip()
        if planner:
            updates["planner_model"] = planner
        if reviewer:
            updates["reviewer_model"] = reviewer

    mcp.save_config_fields(updates)
    print(f"\n[OK] Saved to {mcp.CONFIG_PATH} (chmod 600).")
    return cmd_test()


def main() -> int:
    parser = argparse.ArgumentParser(description="Configure and test 9Router Orchestrator for Antigravity.")
    parser.add_argument("--base-url", help="9Router OpenAI-compatible base URL (default http://127.0.0.1:20128/v1)")
    parser.add_argument(
        "--mode",
        choices=("agy-planner", "9router-planner"),
        help="agy-planner (Antigravity Neon plans, 9Router executes) or 9router-planner (9Router plans, Antigravity executes)",
    )
    parser.add_argument("--executor", help="Default 9Router Executor model ID (for agy-planner mode)")
    parser.add_argument("--planner", help="Default 9Router Planner model ID (for 9router-planner mode)")
    parser.add_argument("--reviewer", help="Optional 9Router Cross-Reviewer model ID")
    parser.add_argument("--allowed-models", help="Comma-separated allowlist of permitted 9Router model IDs (empty string clears)")
    parser.add_argument("--fallback-models", help="Comma-separated fallback model IDs for transient 429/5xx/timeout (empty clears)")
    parser.add_argument("--lock-models", action="store_true", help="Lock role defaults so agents cannot override with unapproved models")
    parser.add_argument("--unlock-models", action="store_true", help="Disable model override lock")
    parser.add_argument("--reasoning-effort", help="Optional reasoning_effort (low/medium/high)")
    parser.add_argument("--list-models", nargs="?", const="", help="List models from 9Router (optional substring filter)")
    parser.add_argument("--reasoning-only", action="store_true", help="Filter --list-models to reasoning models")
    parser.add_argument("--limit", type=int, default=40, help="Max models shown with --list-models")
    parser.add_argument("--test", action="store_true", help="Test connectivity and chat completion")
    args = parser.parse_args()

    if args.list_models is not None:
        return cmd_list_models(args.list_models, args.reasoning_only, args.limit)

    updates: dict[str, object] = {}
    if args.base_url:
        updates["base_url"] = args.base_url.rstrip("/")
    if args.mode:
        updates["default_mode"] = args.mode
    if args.executor:
        updates["executor_model"] = args.executor.strip()
    if args.planner:
        updates["planner_model"] = args.planner.strip()
    if args.reviewer:
        updates["reviewer_model"] = args.reviewer.strip()
    if args.allowed_models is not None:
        updates["allowed_models"] = mcp._normalize_model_list(args.allowed_models)
    if args.fallback_models is not None:
        updates["fallback_models"] = mcp._normalize_model_list(args.fallback_models)
    if args.lock_models:
        updates["lock_default_models"] = True
    if args.unlock_models:
        updates["lock_default_models"] = False
    if args.reasoning_effort is not None:
        updates["reasoning_effort"] = args.reasoning_effort.strip() or None

    if updates:
        mcp.save_config_fields(updates)
        print(f"[OK] Updated {mcp.CONFIG_PATH}")
        if args.test:
            return cmd_test()
        return 0

    if args.test:
        return cmd_test()

    return interactive_setup()


if __name__ == "__main__":
    raise SystemExit(main())
