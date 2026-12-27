"""
cli.py

Main entry point for the AgentV CLI.
Refactored to use a Unified Functional Dispatcher and dynamic Extension Discovery.
"""

import argparse
import inspect
import json
import logging
import os
import sys
from pathlib import Path

from . import __version__
from .utils import safe_run_async

# Industrial Encoding Bridge
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

os.environ["HF_HUB_DISABLE_SYMLINKS_WARNING"] = "1"

_parser_cache = None
_parser_argv_hash = None


def _invalidate_parser_cache():
    """Industrial Cache Invalidation. Clears the parser singleton."""
    global _parser_cache, _parser_argv_hash
    _parser_cache = None
    _parser_argv_hash = None


# --- LAZY DISPATCHERS (Zero-Touch Infrastructure) ---


def _add_pqc_args(parser: argparse.ArgumentParser):
    """Industrial Utility: Centralized PQC argument registration."""
    parser.add_argument("--pqc", action="store_true", default=None, help="Enable Hybrid PQC")
    parser.add_argument("--no-pqc", action="store_true", default=None, help="Disable Hybrid PQC")


def _register_extension_subcommands(extension_parser: argparse.ArgumentParser):
    """Register extension lifecycle subcommands on a parser."""
    extension_parser.set_defaults(func=_dispatch_extension)
    extension_subparsers = extension_parser.add_subparsers(dest="extension_command", required=True)
    publish_parser = extension_subparsers.add_parser(
        "publish", help="Sign and atomically publish an ESM extension"
    )
    publish_parser.add_argument(
        "--entry", required=True, help="Local ESM entry file under the configured source root"
    )
    publish_parser.add_argument("--extension-id", required=True)
    publish_parser.add_argument("--publisher", required=True, help="Configured trust-root identity")
    publish_parser.add_argument("--extension-version", required=True, dest="extension_version")
    publish_parser.add_argument(
        "--manifest", help="Validated generic extension manifest declaration JSON"
    )
    publish_parser.add_argument(
        "--activate",
        action="store_true",
        default=False,
        help="Atomically activate this release upon successful publish",
    )
    activate_parser = extension_subparsers.add_parser(
        "activate", help="Atomically activate an installed verified extension version"
    )
    activate_parser.add_argument("--extension-id", required=True)
    activate_parser.add_argument("--extension-version", required=True, dest="extension_version")
    activate_parser.add_argument("--publisher", default=None)
    rollback_parser = extension_subparsers.add_parser(
        "rollback", help="Atomically roll back to a retained verified extension version"
    )
    rollback_parser.add_argument("--extension-id", required=True)
    rollback_parser.add_argument("--extension-version", required=True, dest="extension_version")
    rollback_parser.add_argument("--publisher", default=None)
    unpublish_parser = extension_subparsers.add_parser(
        "unpublish", help="Atomically withdraw a published extension version"
    )
    unpublish_parser.add_argument("--extension-id", required=True)
    unpublish_parser.add_argument("--extension-version", required=True, dest="extension_version")
    verify_parser = extension_subparsers.add_parser(
        "verify", help="Verify installed entry, chunks, manifest, and publisher"
    )
    verify_parser.add_argument("--extension-id", required=True)
    verify_parser.add_argument("--extension-version", required=True, dest="extension_version")
    repair_parser = extension_subparsers.add_parser(
        "repair", help="Restore only bytes matching a retained signed release"
    )
    repair_parser.add_argument("--entry", required=True)
    repair_parser.add_argument("--extension-id", required=True)
    repair_parser.add_argument("--publisher", required=True)
    repair_parser.add_argument("--extension-version", required=True, dest="extension_version")


def _dispatch_extension(args):
    from . import config
    from .console.extension_publisher import (
        _private_key_pem_bytes,
        _public_key_pem_bytes,
        activate_extension,
        publish_extension,
        repair_extension,
        rollback_extension,
        unpublish_extension,
        verify_extension,
    )

    def _checked_source_entry(raw_entry: str) -> Path:
        source_root = Path(os.getenv("AGENTV_EXTENSION_SOURCE_ROOT", config.PROJECT_ROOT)).resolve()
        entry = Path(raw_entry).resolve()
        if source_root not in entry.parents:
            raise ValueError(f"entry is outside the configured extension source root: {entry}")
        return entry

    try:
        if args.extension_command == "unpublish":
            descriptor = unpublish_extension(
                extension_id=args.extension_id, version=args.extension_version
            )
        elif args.extension_command == "verify":
            descriptor = verify_extension(
                extension_id=args.extension_id,
                version=args.extension_version,
                public_key_pem=_public_key_pem_bytes,
            )
            if not descriptor["valid"]:
                print(json.dumps(descriptor, sort_keys=True))
                return 1
        elif args.extension_command == "repair":
            descriptor = repair_extension(
                entry=_checked_source_entry(args.entry),
                extension_id=args.extension_id,
                publisher=args.publisher,
                version=args.extension_version,
                public_key_pem=_public_key_pem_bytes,
            )
        elif args.extension_command == "activate":
            descriptor = activate_extension(
                extension_id=args.extension_id,
                version=args.extension_version,
                publisher=getattr(args, "publisher", None),
                public_key_pem=_public_key_pem_bytes,
            )
        elif args.extension_command == "rollback":
            descriptor = rollback_extension(
                extension_id=args.extension_id,
                version=args.extension_version,
                publisher=getattr(args, "publisher", None),
                public_key_pem=_public_key_pem_bytes,
            )
        else:
            descriptor = publish_extension(
                entry=_checked_source_entry(args.entry),
                extension_id=args.extension_id,
                publisher=args.publisher,
                version=args.extension_version,
                private_key_pem=_private_key_pem_bytes,
                manifest_declaration=(
                    json.loads(Path(args.manifest).read_text(encoding="utf-8"))
                    if args.manifest
                    else None
                ),
                activate=bool(getattr(args, "activate", False)),
            )
    except (OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}, sort_keys=True))
        return 1
    print(json.dumps(descriptor, sort_keys=True))
    return 0


def _dispatch_console(args):
    if getattr(args, "console_command", None) == "extension":
        return _dispatch_extension(args)
    if getattr(args, "console_command", None) is not None:
        sys.stderr.write(f"[CLI] Unknown console subcommand: {args.console_command}\n")
        return 2

    from .console.app import run_server

    print(f"[CLI] Launching Visual Debugger on http://{args.host}:{args.port}")
    run_server(host=args.host, port=args.port, debug=args.debug)
    return 0


def _dispatch_contribute(args):
    from .contributor import ContributeWizard

    ContributeWizard.run()
    return 0


def _dispatch_evaluation(args):
    from .handlers import evaluation as h

    method_name = f"handle_{args.command.replace('-', '_')}"
    handler = getattr(h, method_name)
    return handler(args)


def _dispatch_scenarios(args):
    from .handlers import scenarios as h

    if args.command == "aes":
        return h.handle_aes_validate(args) if args.aes_command == "validate" else 0
    if args.command == "scenario":
        if args.scenario_command == "inspect":
            return h.handle_inspect(args)
        method_name = f"handle_scenario_{args.scenario_command}"
        return getattr(h, method_name)(args)

    method_name = f"handle_{args.command.replace('-', '_')}"
    # Industrial Normalization: catalog-search
    if args.command == "catalog-search" and not getattr(args, "query", None):
        args.query = getattr(args, "query_flag", None)

    handler = getattr(h, method_name)
    return handler(args)


def _dispatch_analysis(args):
    from .handlers import analysis as h

    method_name = f"handle_{args.command.replace('-', '_')}"
    handler = getattr(h, method_name)
    return handler(args)


def _dispatch_environment(args):
    from .handlers import environment as h

    if args.command == "ci":
        return h.handle_ci_generate(args) if args.ci_command == "generate" else 0
    if args.command == "failures":
        return h.handle_failures_search(args) if args.failures_command == "search" else 0
    if args.command == "registry":
        method_name = f"handle_registry_{args.registry_command}"
        return getattr(h, method_name)(args)
    if args.command == "plugin":
        method_name = f"handle_plugin_{args.plugin_command}"
        return getattr(h, method_name)(args)
    if args.command == "list-plugins":
        return h.handle_plugin_list(args)

    method_name = f"handle_{args.command.replace('-', '_')}"
    # Industrial Normalization: analyze
    if args.command == "analyze" and not getattr(args, "url", None):
        args.url = getattr(args, "repo_url", None)

    handler = getattr(h, method_name)
    return handler(args)


STATIC_PROTOCOLS = [
    "http",
    "local",
    "socket",
    "sse",
    "openapi",
    "openai",
    "claude",
    "gemini",
    "grok",
    "ollama",
    "ag2",
    "crewai",
    "langgraph",
    "langchain",
]


# Commands that actively interface with live agent communication adapters and require
# dynamic discovery of external/plugin adapters. Commands outside this set (such as
# 'aes validate', 'inspect', 'lint', 'spec-to-eval', '--help', '--version') bypass
# loading the evaluation engine to maintain <100ms startup times.
DISCOVERY_COMMANDS = {
    "evaluate",
    "run",
    "playground",
    "record",
    "init",
    "doctor",
    "hitl-resume",
}

BUILTIN_COMMANDS = {
    "aes",
    "analyze",
    "auto-translate",
    "calibrate",
    "catalog-refresh",
    "catalog-search",
    "certify",
    "ci",
    "cleanup-runs",
    "console",
    "contribute",
    "doctor",
    "evaluate",
    "explain",
    "export",
    "extension",
    "failures",
    "gate",
    "hitl-resume",
    "import-drift",
    "init",
    "inspect",
    "install",
    "leaderboard",
    "lint",
    "list",
    "list-metrics",
    "list-plugins",
    "mutate",
    "playground",
    "plugin",
    "quickstart",
    "record",
    "registry",
    "replay",
    "report",
    "run",
    "scenario",
    "spec-to-eval",
    "taxonomy",
    "trend",
    "verify",
    "verify-package",
}


def _should_load_cli_extensions() -> bool:
    """Load external command code only for an explicit extension command."""
    if len(sys.argv) < 2:
        return False

    command = sys.argv[1]
    return not command.startswith("-") and command not in BUILTIN_COMMANDS


def get_parser(is_help: bool = False):
    """Configures and returns the CLI parser with command-level discovery gating."""
    global _parser_cache, _parser_argv_hash

    current_hash = hash(tuple(sys.argv))
    if _parser_cache is not None and _parser_argv_hash == current_hash:
        return _parser_cache

    needs_discovery = False
    if len(sys.argv) > 1 and not is_help:
        cmd = sys.argv[1]
        needs_discovery = cmd in DISCOVERY_COMMANDS

    if needs_discovery:
        try:
            # Lazy Import: Defer heavy dynamic discovery to execution dispatch.
            # get_available_protocols(eager=False) provides instant zero-cost resolution.
            from . import engine

            available_protocols = engine.AgentAdapterRegistry.get_available_protocols(eager=False)
        except (ImportError, TypeError, Exception):
            logging.getLogger(__name__).debug("Failure in get_parser", exc_info=True)
            available_protocols = STATIC_PROTOCOLS
    else:
        available_protocols = STATIC_PROTOCOLS

    usage_text = """
Usage: agentv <command> [options]

1. Authoring & Scaffolding
  init           Scaffold a new benchmark environment
  scenario       Generic scenario management (Generate/Inspect)
  spec-to-eval   Convert Markdown PRD/Specs into Scenario JSON
  mutate         Generate adversarial/edge-case scenario variants
  analyze        Scaffold AES scenarios from a real repository scan
                 (URL or --path; private repos: --token-file / AGENTV_REPO_TOKEN)
  auto-translate Use local LLMs to translate docs to AES JSON
  install        Install industrial scenario packs (e.g., Fintech, Healthcare)

2. Discovery & Exploration
  list           Filter and list available local scenarios
  catalog-search Search the global and local scenario catalogs
  catalog-refresh Synchronize the local catalog with upstream registries
  inspect        Display task breakdown for a specific scenario
  list-metrics   List all registered evaluation metrics
  taxonomy       Display the official AEH failure taxonomy
  list-plugins   Display all active and registered plugins

3. Executing Evaluations
  run            Execute evaluation on a single specific scenario
  evaluate       Execute batch evaluation on a scenario dataset
  quickstart     Run the 60-second engine demonstration

4. Debugging & Diagnosis
  replay         Replay a previously recorded run trace
  explain        Diagnose root causes from evaluation traces
  failures       Search the global Failure Corpus and patterns
  playground     Launch an interactive REPL for agent experimentation
  record         Record live agent interactions to a session trace
  hitl-resume    Resume a paused human-in-the-loop evaluation

5. Reporting & Benchmarking
  report         Generate stylized HTML reports from run traces
  leaderboard    Generate performance rankings from run traces
  calibrate      Measure judge agreement against human labels
  trend          Detect pass-rate regression across sequential runs

6. Trust & Verification
  verify         Verify the cryptographic integrity of a run trace
  verify-package Independently verify a sealed verification package
  certify        Generate a Verification Certificate (VC) for a trace
  gate           CI/CD "Hard Gate": Enforce verification/compliance
  aes            AES Specification utilities (Validate/Register)
  lint           Static analysis for AES compliance and quality

7. Automation & Integration
  ci             GitHub Actions / CI/CD pipeline integration
  export         Export traces to external formats (HF, CSV)
  import-drift   Convert production traces to evaluation scenarios
  registry       Synchronize industry scenario registries

8. Maintenance & Control
  extension      Manage signed runtime & console extensions
                 (verify | publish | activate | rollback | unpublish | repair)
  console        Launch the Visual Debugger (Web UI & REST API)
  contribute     Start the interactive contribution wizard
  cleanup-runs   Prune old traces and rotate log artifacts
  doctor         Audit the environment and dependencies
  plugin         Manage external and built-in plugins
"""
    parser = argparse.ArgumentParser(
        description="AgentV (OpenCore)",
        formatter_class=argparse.RawTextHelpFormatter,
        usage=usage_text if is_help else None,
    )
    subparsers = parser.add_subparsers(dest="command", help="Available commands")

    # Loading an entry point executes third-party import code.  Keep built-in commands
    # and top-level help/version on the cold path; only an explicit unknown command can
    # be an extension and therefore warrants resolving external command registrations.
    if _should_load_cli_extensions():
        import importlib.metadata

        try:
            eps = importlib.metadata.entry_points(group="agentv_runtime.cli_extensions")
        except TypeError:
            eps = importlib.metadata.entry_points().get("agentv_runtime.cli_extensions", [])

        for ep in eps:
            try:
                register_func = ep.load()
                register_func(subparsers)
            except Exception as e:
                logging.getLogger(__name__).debug("Failure in get_parser", exc_info=True)
                sys.stderr.write(f"   [CLI] Warning: Failed to load extension {ep.name}: {e}\n")

    # --- CORE COMMANDS ---

    # 1. MAINTENANCE & CONTROL
    top_extension_parser = subparsers.add_parser(
        "extension", help="Manage signed runtime & console extensions"
    )
    _register_extension_subcommands(top_extension_parser)

    console_parser = subparsers.add_parser("console", help="Launch the Visual Debugger")
    console_parser.add_argument("--host", default="127.0.0.1")
    console_parser.add_argument("--port", type=int, default=5000)
    console_parser.add_argument("--debug", action="store_true")
    console_parser.set_defaults(func=_dispatch_console)
    console_subparsers = console_parser.add_subparsers(dest="console_command")
    console_extension_parser = console_subparsers.add_parser(
        "extension", help="Manage signed console extensions (alias for 'agentv extension')"
    )
    _register_extension_subcommands(console_extension_parser)

    contribute_parser = subparsers.add_parser("contribute", help="Interactive wizard")
    contribute_parser.set_defaults(func=_dispatch_contribute)

    doctor_parser = subparsers.add_parser("doctor", help="Audit environment")
    doctor_parser.set_defaults(func=_dispatch_environment)
    doctor_parser.add_argument("--registry", action="store_true")

    cleanup_parser = subparsers.add_parser("cleanup-runs", help="Prune traces")
    cleanup_parser.set_defaults(func=_dispatch_environment)
    cleanup_parser.add_argument("--days", type=int, default=7)
    cleanup_parser.add_argument("--force", action="store_true")

    # 2. EVALUATION
    eval_parser = subparsers.add_parser("evaluate", help="Batch evaluation")
    eval_parser.set_defaults(func=_dispatch_evaluation)
    eval_parser.add_argument("--path", required=True)
    eval_parser.add_argument("--format", default="jsonl")
    eval_parser.add_argument("--output", default="reports/latest_results.json")
    eval_parser.add_argument("--run-id")
    eval_parser.add_argument("--limit", type=int)
    eval_parser.add_argument("--attempts", type=int, default=1)
    eval_parser.add_argument("--run-log-dir")
    eval_parser.add_argument("--agent")
    eval_parser.add_argument("--protocol", choices=available_protocols)
    eval_parser.add_argument("--agent-cmd")
    eval_parser.add_argument("--agent-socket")
    eval_parser.add_argument("--agent-name")
    eval_parser.add_argument("--per-run-logs", action="store_true", default=None)
    eval_parser.add_argument("--master-log", action="store_true", default=None)
    eval_parser.add_argument("--seed", type=int)
    eval_parser.add_argument("-f", "--force", action="store_true")
    eval_parser.add_argument("-v", "--verbose", action="store_true")
    eval_parser.add_argument("--plugin", "--plugins", action="append")
    _add_pqc_args(eval_parser)

    run_parser = subparsers.add_parser("run", help="Single scenario eval")
    run_parser.set_defaults(func=_dispatch_evaluation)
    run_parser.add_argument("--run-id")
    run_parser.add_argument("--path", "--scenario", dest="scenario", required=True)
    run_parser.add_argument("--attempts", type=int, default=1)
    run_parser.add_argument("--agent")
    run_parser.add_argument("--protocol", choices=available_protocols)
    run_parser.add_argument("--seed", type=int)
    run_parser.add_argument("--agent-name")
    run_parser.add_argument("--agent-cmd")
    run_parser.add_argument("--agent-socket")
    run_parser.add_argument("-v", "--verbose", action="store_true")
    run_parser.add_argument("-f", "--force", action="store_true")
    run_parser.add_argument("--output")
    run_parser.add_argument("--run-log-dir")
    for execution_parser in (run_parser, eval_parser):
        execution_parser.add_argument("--max-turns", type=int)
        execution_parser.add_argument("--preflight-fingerprint")
        execution_parser.add_argument(
            "--execution-mode",
            choices=["live", "hybrid", "simulated"],
            help="Authoritative execution mode recorded in the immutable run trace",
        )
    run_parser.add_argument("--plugin", "--plugins", action="append")
    _add_pqc_args(run_parser)

    playground_parser = subparsers.add_parser("playground", help="Interactive REPL")
    playground_parser.set_defaults(func=_dispatch_evaluation)
    playground_parser.add_argument("--path", "--agent", dest="agent")
    playground_parser.add_argument("--protocol", default="http", choices=available_protocols)
    playground_parser.add_argument("--agent-name")
    playground_parser.add_argument("--verbose", action="store_true")

    quickstart_parser = subparsers.add_parser("quickstart", help="60-second demo")
    quickstart_parser.set_defaults(func=_dispatch_evaluation)

    # 3. DISCOVERY & EXPLORATION
    list_parser = subparsers.add_parser("list", help="List scenarios")
    list_parser.set_defaults(func=_dispatch_scenarios)
    list_parser.add_argument("--search")
    list_parser.add_argument("--refresh", action="store_true")

    catalog_search_parser = subparsers.add_parser("catalog-search", help="Search catalogs")
    catalog_search_parser.set_defaults(func=_dispatch_scenarios)
    catalog_search_parser.add_argument("query", nargs="?", help="Search query (positional)")
    catalog_search_parser.add_argument("--query", dest="query_flag", help="Search query (flagged)")
    subparsers.add_parser("list-metrics", help="List metrics").set_defaults(func=_dispatch_analysis)
    subparsers.add_parser("taxonomy", help="Show failure taxonomy").set_defaults(
        func=_dispatch_analysis
    )
    subparsers.add_parser("list-plugins", help="List active plugins").set_defaults(
        func=_dispatch_environment
    )

    # 4. DEBUGGING & DIAGNOSIS
    record_parser = subparsers.add_parser("record", help="Record interactions")
    record_parser.set_defaults(func=_dispatch_evaluation)
    record_parser.add_argument("--path", "--scenario", "--agent", dest="agent")
    record_parser.add_argument("--protocol", default="http", choices=available_protocols)
    record_parser.add_argument("--agent-name")
    record_parser.add_argument("--verbose", action="store_true")

    replay_parser = subparsers.add_parser("replay", help="Replay a trace")
    replay_parser.set_defaults(func=_dispatch_evaluation)
    replay_parser.add_argument("--run-id", required=True, help="[SSOT] Mandatory identifier")

    hitl_resume_parser = subparsers.add_parser(
        "hitl-resume",
        help="Resume a paused evaluation run following human-in-the-loop approval or rejection",
    )
    hitl_resume_parser.set_defaults(func=_dispatch_evaluation)
    hitl_resume_parser.add_argument(
        "--run-id", required=True, help="[SSOT] Mandatory Run ID of the paused evaluation"
    )
    hitl_resume_parser.add_argument(
        "--approval-token",
        required=True,
        help="Cryptographic approval token issued during state suspension",
    )
    hitl_resume_parser.add_argument(
        "--decision",
        default="APPROVED",
        choices=["APPROVED", "REJECTED"],
        help="Human review decision: APPROVED to resume execution, "
        "or REJECTED to cleanly terminate",
    )
    hitl_resume_parser.add_argument(
        "--reviewer",
        default="cli_reviewer",
        help="Identifier or role of the human reviewer making the decision",
    )
    hitl_resume_parser.add_argument(
        "--reason",
        default=None,
        help="Optional justification or reason for the review decision",
    )
    hitl_resume_parser.add_argument(
        "--store",
        choices=["file", "sqlite"],
        default=None,
        help="Optional approval store backend override (defaults to configured store)",
    )

    explain_parser = subparsers.add_parser("explain", help="Diagnose root causes")
    explain_parser.set_defaults(func=_dispatch_analysis)
    explain_parser.add_argument("--run-id", required=True)

    failures_parser = subparsers.add_parser("failures", help="Failure utilities")
    failures_sub = failures_parser.add_subparsers(dest="failures_command")
    failures_search = failures_sub.add_parser("search")
    failures_search.add_argument("query")
    failures_search.set_defaults(func=_dispatch_environment)

    verify_parser = subparsers.add_parser(
        "verify",
        help="Check integrity only; use gate for deployment authorization",
        description=(
            "Exit 0 means valid integrity, including ATTESTED_FAIL. "
            "Use agentv gate to require an authoritative CERTIFIED_PASS."
        ),
    )
    verify_parser.set_defaults(func=_dispatch_evaluation)
    verify_parser.add_argument(
        "--path", "--run-id", dest="run_id", required=True, help="[SSOT] Mandatory Run ID"
    )
    _add_pqc_args(verify_parser)

    verify_pkg_parser = subparsers.add_parser(
        "verify-package",
        help="Independently verify an .agentv-package.json verification package",
    )
    verify_pkg_parser.set_defaults(func=_dispatch_evaluation)
    verify_pkg_parser.add_argument("package_path", help="Path to .agentv-package.json")
    verify_pkg_parser.add_argument(
        "--trace",
        "--raw-trace",
        dest="raw_trace_path",
        help="Optional raw trace bytes path for parity check",
    )
    verify_pkg_parser.add_argument(
        "--public-key",
        dest="public_key_pem",
        help="Optional public key PEM path or string",
    )
    verify_pkg_parser.add_argument(
        "--require-signature",
        action="store_true",
        default=True,
        help="Require cryptographic signature (default)",
    )
    verify_pkg_parser.add_argument(
        "--diagnostic",
        action="store_true",
        help="Perform non-authoritative package analysis without requiring a signature",
    )
    verify_pkg_parser.add_argument(
        "--execution-manifest",
        dest="execution_manifest_path",
        help="Actual execution manifest JSON required for authoritative verification",
    )
    verify_pkg_parser.add_argument(
        "--scenario",
        dest="scenario_path",
        help="Optional scenario JSON path for scenario binding verification",
    )
    verify_pkg_parser.add_argument(
        "--require-scenario",
        action="store_true",
        help="Require scenario binding verification",
    )

    certify_parser = subparsers.add_parser("certify", help="Generate VC")
    certify_parser.set_defaults(func=_dispatch_evaluation)
    certify_parser.add_argument(
        "--path", "--run-id", dest="run_id", required=True, help="[SSOT] Mandatory Run ID"
    )
    certify_parser.add_argument("--identity", "-i", default="system_id")
    certify_parser.add_argument("--status", default="pass", choices=["pass", "fail", "warning"])
    certify_parser.add_argument("--score", type=float, default=1.0)
    certify_parser.add_argument("--policy-ref")
    certify_parser.add_argument("--ttl", type=int)
    certify_parser.add_argument("--fingerprint")
    _add_pqc_args(certify_parser)

    gate_parser = subparsers.add_parser("gate", help="CI/CD Gate")
    gate_parser.set_defaults(func=_dispatch_evaluation)
    gate_parser.add_argument(
        "--path", "--run-id", dest="run_id", required=True, help="[SSOT] Mandatory Run ID"
    )
    gate_parser.add_argument("--hash")
    gate_parser.add_argument(
        "--verify-ledger",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Full forensic ledger verification (defaults to True)",
    )
    _add_pqc_args(gate_parser)

    for scoped_parser in (eval_parser, run_parser, verify_parser, certify_parser, gate_parser):
        scoped_parser.add_argument(
            "--scope",
            action="append",
            default=[],
            metavar="KEY=VALUE",
            help="Execution scope tag; repeat for tenant, workspace and other policy tags",
        )

    aes_parser = subparsers.add_parser("aes", help="AES tools")
    aes_sub = aes_parser.add_subparsers(dest="aes_command")
    aes_val = aes_sub.add_parser("validate")
    aes_val.set_defaults(func=_dispatch_scenarios)
    aes_val.add_argument("--path", required=True)
    aes_val.add_argument("--export")
    aes_val.add_argument(
        "--profile",
        choices=["full", "aes_schema"],
        default="full",
        help="Validation profile: 'full' (executable, default) or 'aes_schema' (schema-only)",
    )

    aes_add = aes_sub.add_parser("add-standard")
    aes_add.set_defaults(func=_dispatch_scenarios)
    aes_add.add_argument("--id", required=True)
    aes_add.add_argument("--name", required=True)
    aes_add.add_argument("--industry", required=True)
    aes_add.add_argument("--description", required=True)

    inspect_parser = subparsers.add_parser("inspect", help="Inspect scenario")
    inspect_parser.set_defaults(func=_dispatch_scenarios)
    inspect_parser.add_argument("--path", "--scenario-path", dest="path", required=True)

    lint_parser = subparsers.add_parser("lint", help="Lint scenario")
    lint_parser.set_defaults(func=_dispatch_scenarios)
    lint_parser.add_argument("--path", dest="target", required=True)

    scenario_parser = subparsers.add_parser("scenario", help="Scenario management")
    scenario_sub = scenario_parser.add_subparsers(dest="scenario_command")
    scenario_gen = scenario_sub.add_parser("generate")
    scenario_gen.set_defaults(func=_dispatch_scenarios)
    scenario_ins = scenario_sub.add_parser("inspect")
    scenario_ins.add_argument("--path", required=True)
    scenario_ins.set_defaults(func=_dispatch_scenarios)

    spec_parser = subparsers.add_parser("spec-to-eval", help="MD to JSON")
    spec_parser.set_defaults(func=_dispatch_scenarios)
    spec_parser.add_argument("--input", "--path", "--markdown", dest="input", required=True)
    spec_parser.add_argument("--output")

    mutate_parser = subparsers.add_parser("mutate", help="Generate variants")
    mutate_parser.set_defaults(func=_dispatch_scenarios)
    mutate_parser.add_argument("--path", "--input", dest="input", required=True)
    mutate_parser.add_argument("--type", choices=["typo", "injection", "ambiguity"], required=True)
    mutate_parser.add_argument("-f", "--force", action="store_true")
    mutate_parser.add_argument("--output")
    mutate_parser.add_argument("--seed", type=int)

    catalog_refresh_parser = subparsers.add_parser("catalog-refresh", help="Refresh catalog")
    catalog_refresh_parser.set_defaults(func=_dispatch_scenarios)

    drift_parser = subparsers.add_parser(
        "import-drift",
        help="Import a native recording as a reviewed scenario draft",
        allow_abbrev=False,
    )
    drift_parser.set_defaults(func=_dispatch_scenarios)
    drift_parser.add_argument("--input", required=True)
    drift_parser.add_argument("--industry", required=True)
    drift_parser.add_argument("--format", choices=["json", "jsonl"], required=True)
    drift_parser.add_argument("--expectations", required=True)
    drift_parser.add_argument("--scenario-id", required=True)
    drift_parser.add_argument(
        "--execution-mode", choices=["live", "simulated", "hybrid"], required=True
    )
    drift_parser.add_argument("--output", required=True)

    # 6. REPORTING & ANALYSIS
    report_parser = subparsers.add_parser("report", help="Generate HTML report")
    report_parser.set_defaults(func=_dispatch_analysis)
    report_parser.add_argument("--run-id", required=True)
    report_parser.add_argument("--share", action="store_true")
    _add_pqc_args(report_parser)

    leaderboard_parser = subparsers.add_parser("leaderboard", help="Generate leaderboard")
    leaderboard_parser.set_defaults(func=_dispatch_analysis)
    leaderboard_parser.add_argument("--dir", default="runs")
    leaderboard_parser.add_argument("--output", default="LEADERBOARD.md")

    calibrate_parser = subparsers.add_parser("calibrate", help="Measure judge agreement")
    calibrate_parser.set_defaults(func=_dispatch_analysis)
    calibrate_parser.add_argument("--run-id", required=False)
    calibrate_parser.add_argument("--path", "--trace", required=False)
    calibrate_parser.add_argument("--golden", required=False)
    calibrate_parser.add_argument("--plot", action="store_true")

    trend_parser = subparsers.add_parser("trend", help="Detect pass-rate regression")
    trend_parser.set_defaults(func=_dispatch_analysis)
    trend_parser.add_argument("--run-log-dir", "--dir", dest="run_log_dir", default="runs")
    trend_parser.add_argument("--agent", dest="agent_name")
    trend_parser.add_argument("--window", type=int, default=10)
    trend_parser.add_argument("--exit-on-regression", action="store_true")
    trend_parser.add_argument("--threshold", type=float, default=0.0)

    # 7. UTILITIES & ENVIRONMENT
    init_parser = subparsers.add_parser("init", help="Initialize workspace")
    init_parser.set_defaults(func=_dispatch_environment)
    init_parser.add_argument("--dir")
    init_parser.add_argument("--industry")
    init_parser.add_argument("--protocol", default="http")
    init_parser.add_argument("--standard")
    init_parser.add_argument("--registry")

    install_parser = subparsers.add_parser(
        "install",
        help=(
            "Install a scenario pack from a local source (dir / .zip / "
            ".tar.gz containing pack.yaml); checksums enforced when the "
            "manifest declares them"
        ),
    )
    install_parser.set_defaults(func=_dispatch_environment)
    install_parser.add_argument("pack")

    analyze_parser = subparsers.add_parser(
        "analyze",
        help=(
            "Scaffold AES scenarios from a real repository scan (Python AST "
            "+ framework patterns). Private repos: --token-file or "
            "AGENTV_REPO_TOKEN / GITHUB_TOKEN. Local checkout: pass a path."
        ),
    )
    analyze_parser.set_defaults(func=_dispatch_environment)
    analyze_parser.add_argument("url", help="Repository URL or local checkout path")
    analyze_parser.add_argument("--ref", default=None, help="Branch/tag/commit for remote URLs")
    analyze_parser.add_argument(
        "--token-file",
        default=None,
        help="File containing a repo access token (never pass tokens as CLI args)",
    )
    analyze_parser.add_argument(
        "--acquire",
        choices=["tree", "tarball"],
        default="tree",
        help=(
            "tree = forge tree API, fetch only relevant source blobs "
            "(default; best for huge repos); tarball = full archive fallback"
        ),
    )
    analyze_parser.add_argument("--path", "--url", dest="url", help="Local path or URL (flagged)")
    translate_parser = subparsers.add_parser("auto-translate", help="Auto-translate docs")
    translate_parser.set_defaults(func=_dispatch_environment)
    translate_parser.add_argument("--path", "--input", dest="input", required=True)
    translate_parser.add_argument("--output")
    translate_parser.add_argument("--industry")
    translate_parser.add_argument("--model", default="llama4")

    ci_parser = subparsers.add_parser("ci", help="CI/CD utilities")
    ci_sub = ci_parser.add_subparsers(dest="ci_command")
    ci_gen = ci_sub.add_parser("generate")
    ci_gen.set_defaults(func=_dispatch_environment)

    registry_parser = subparsers.add_parser("registry", help="Registry management")
    registry_sub = registry_parser.add_subparsers(dest="registry_command")
    registry_sync = registry_sub.add_parser("sync")
    registry_sync.set_defaults(func=_dispatch_environment)
    registry_add = registry_sub.add_parser("add")
    registry_add.set_defaults(func=_dispatch_environment)
    registry_add.add_argument("--id", required=True)
    registry_add.add_argument("url")

    registry_search = registry_sub.add_parser("search")
    registry_search.add_argument("query")
    registry_search.set_defaults(func=_dispatch_environment)

    export_parser = subparsers.add_parser("export", help="Export traces")
    export_parser.set_defaults(func=_dispatch_environment)
    export_parser.add_argument("--input", "--run-id", dest="input", required=True)
    export_parser.add_argument("--output", required=True)

    plugin_parser = subparsers.add_parser("plugin", help="Plugin management")
    plugin_sub = plugin_parser.add_subparsers(dest="plugin_command")
    plugin_list_sub = plugin_sub.add_parser("list")
    plugin_list_sub.set_defaults(func=_dispatch_environment)
    plugin_reg = plugin_sub.add_parser("register")
    plugin_reg.set_defaults(func=_dispatch_environment)
    plugin_reg.add_argument("path")

    plugin_unreg = plugin_sub.add_parser("unregister")
    plugin_unreg.set_defaults(func=_dispatch_environment)
    plugin_unreg.add_argument("name")

    _parser_cache = parser
    _parser_argv_hash = current_hash
    return parser


def main():
    """Main CLI entrance."""
    is_help = "-h" in sys.argv or "--help" in sys.argv
    # Global version applies only to the top-level invocation.  Nested
    # subcommands own their flags and must reach argparse unchanged.
    if sys.argv[1:] == ["--version"]:
        print(f"AgentV {__version__}")
        sys.exit(0)

    try:
        parser = get_parser(is_help=is_help)
        args = parser.parse_args()

        # [Audit BUG-04] Early initialization of run-log-dir to prevent FileNotFoundError
        run_log_dir = getattr(args, "run_log_dir", None)
        if run_log_dir and isinstance(run_log_dir, str):
            os.environ["RUN_LOG_DIR"] = run_log_dir
            Path(run_log_dir).mkdir(parents=True, exist_ok=True)

        # [PQC] CLI Override Logic
        if getattr(args, "pqc", None) is True:
            from . import config as c

            c.PQC_ENABLED = True
        elif getattr(args, "no_pqc", None) is True:
            from . import config as c

            c.PQC_ENABLED = False

        # Unified Functional Dispatcher
        if hasattr(args, "func") and args.func:
            res = args.func(args)
            if inspect.iscoroutine(res):
                sys.exit(safe_run_async(res) or 0)
            else:
                sys.exit(res or 0)

        if not args.command:
            parser.print_help()
            return

        parser.print_help()

    except KeyboardInterrupt:
        print("\n[CLI] Interrupted.")
        sys.exit(130)
    except Exception:
        logging.getLogger(__name__).debug("Failure in main", exc_info=True)
        import traceback

        traceback.print_exc()
        sys.exit(1)
    finally:
        # Plugin discovery and ownership are centralized in runtime discovery;
        # the CLI must not reach into the legacy module registry directly.
        from eval_runner.runtime_services import resolve_plugin_registry

        resolve_plugin_registry().finalize()


if __name__ == "__main__":
    main()
