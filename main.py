#!/usr/bin/env python3
"""
MAIN — Niblit AIOS
With Advanced Live Instrumentation
Logic Fully Intact

ENHANCEMENT (additive only): Non-blocking background notifications.
All background agents and periodic loops push their output into
core.notification_queue.notif_queue.  The shell loop calls
print_notifications() immediately AFTER input() returns so background
feedback is only shown after the user presses Enter — never overwriting
an in-progress command.  The NotificationQueueHandler installed at
startup silently captures background-thread log records so they no
longer print to the terminal mid-typing.
"""

import argparse
import datetime
import difflib
import json
import logging
import os
import signal
import sys
import threading
import time
import traceback

# Offline release checks must exit before environment loading or Core imports.
if __name__ == "__main__" and "--phase6-preflight" in sys.argv:
    from modules.phase6_preflight import main as _phase6_preflight
    raise SystemExit(_phase6_preflight())

if __name__ == "__main__" and "--release-preflight" in sys.argv:
    sys.argv.remove("--release-preflight")
    from modules.release_preflight import main as _release_preflight_main
    raise SystemExit(_release_preflight_main())

# Offline fixture only: never constructs a real broker connector.
if __name__ == "__main__" and "--trading-selftest" in sys.argv:
    from modules.trading_session_selftest import main as _trading_selftest
    raise SystemExit(_trading_selftest())

# Explicit read-only broker acceptance; never constructs or activates sessions.
if __name__ == "__main__" and "--trading-readonly-check" in sys.argv:
    sys.argv.remove("--trading-readonly-check")
    from modules.trading_session_probe import main as _trading_probe
    raise SystemExit(_trading_probe(sys.argv[1:]))

# Standalone memory administration/probes must not boot Core, start workers or
# load personal stores. These entrypoints also work in the frozen executable.
if __name__ == "__main__" and "--memory-lab" in sys.argv:
    sys.argv.remove("--memory-lab")
    from modules.memory_laboratory.__main__ import main as _memory_lab_main
    raise SystemExit(_memory_lab_main())
if __name__ == "__main__" and "--memory-lab-operator" in sys.argv:
    sys.argv.remove("--memory-lab-operator")
    from modules.memory_laboratory.operator import main as _memory_operator_main
    raise SystemExit(_memory_operator_main())

from modules.runtime_bootstrap import bootstrap_runtime_environment

# ── Path bootstrap before importing local modules ─────────────────────────
BASE_DIR = str(bootstrap_runtime_environment(__file__))

# ── Environment loading (CRITICAL — before niblit_core and other subsystems) ─
from modules.resilient_boot import (
    BootStatus,
    load_environment,
    print_boot_status_report,
    probe_event_bus_health,
    scan_optional_dependencies,
)

_BOOT_STATUS = BootStatus()
load_environment(BASE_DIR, _BOOT_STATUS)
if os.environ.get('NIBLIT_INSTALLATION_MANIFEST'):
    from niblit_core.config.paths import apply_environment
    _desktop_environment = apply_environment()
    _desktop_data = _desktop_environment['resources'].get('runtime_data', {})
    if _desktop_data.get('kind') == 'directory' and _desktop_data.get('status') == 'available':
        os.chdir(_desktop_data['value'])
# Read-only projection policy is explicit; canonical SQLite learning remains governed.
if os.environ.get('NIBLIT_QDRANT_READ_ONLY')=='1':
    from qdrant_client import QdrantClient
    def _deny_desktop_projection_mutation(*args,**kwargs):
        raise PermissionError('Desktop projection is read-only; canonical evidence is preserved')
    for _operation in ('upsert','delete','delete_vectors','update_vectors','set_payload','overwrite_payload',
        'delete_payload','clear_payload','batch_update_points','create_collection','recreate_collection',
        'delete_collection','update_collection','create_payload_index','delete_payload_index',
        'upload_records','upload_points','upload_collection','update_collection_aliases'):
        if hasattr(QdrantClient,_operation):setattr(QdrantClient,_operation,_deny_desktop_projection_mutation)


# Preserve existing worker commands when sys.executable is this frozen app.
# This is not a general Python/script runner: only pinned application workers.
if __name__=='__main__' and getattr(sys,'frozen',False):
    if len(sys.argv) in (4,6) and sys.argv[1]=='-B' and sys.argv[3]=='--collect':
        expected=os.path.join(BASE_DIR,'modules','trading_observation.py')
        if os.path.normcase(os.path.abspath(sys.argv[2]))!=os.path.normcase(os.path.abspath(expected)):
            raise SystemExit('Unrecognized observation worker')
        if len(sys.argv)==6 and (sys.argv[4]!='--review' or sys.argv[5] not in ('all','mt5','freqtrade')):
            raise SystemExit('Invalid observation scope')
        from modules.permission_manager import PermissionManager
        if not PermissionManager().check('command.observe_trading'):
            raise SystemExit('Observation permission denied')
        from modules.trading_observation import collect
        print(json.dumps(collect(len(sys.argv)==6,sys.argv[5] if len(sys.argv)==6 else 'all'),allow_nan=False))
        raise SystemExit(0)
    if len(sys.argv)==5 and sys.argv[1]=='-B' and sys.argv[3]=='--worker':
        expected=os.path.join(BASE_DIR,'modules','trading_execution_rehearsal.py')
        if os.path.normcase(os.path.abspath(sys.argv[2]))!=os.path.normcase(os.path.abspath(expected)):
            raise SystemExit('Unrecognized application worker')
        import re
        if not re.fullmatch(r'execution-rehearsal-[0-9a-f]{32}',sys.argv[4]):
            raise SystemExit('Invalid rehearsal identity')
        from modules.permission_manager import PermissionManager
        if not PermissionManager().check('command.run_execution_rehearsal'):
            raise SystemExit('Rehearsal permission denied')
        from modules.trading_execution_rehearsal import worker
        print(json.dumps(worker(sys.argv[4]),default=str))
        raise SystemExit(0)
    if len(sys.argv)==5 and sys.argv[1:3]==['-I','-B']:
        from pathlib import Path
        from modules.paper_trading import _replay_manifest
        deployment=_replay_manifest()
        if Path(sys.argv[3]).resolve()!=Path(deployment['worker']).resolve():
            raise SystemExit('Unrecognized paper worker')
        if not Path(sys.argv[4]).resolve().is_relative_to(Path(deployment['run_root']).resolve()):
            raise SystemExit('Paper request outside owned run root')
        from modules.permission_manager import PermissionManager
        if not PermissionManager().check('command.run_paper_replay'):
            raise SystemExit('Paper permission denied')
        sys.dont_write_bytecode=True
        import runpy
        sys.argv=[deployment['worker'],sys.argv[4]]
        runpy.run_path(deployment['worker'],run_name='__main__')
        raise SystemExit(0)
    if any(arg in ('-B','-I','--collect','--worker') for arg in sys.argv[1:]):
        raise SystemExit('Unsupported frozen worker command')

# These imports are intentionally placed after environment loading to support the
# lazy-loading pattern in niblit_core/__init__.py. pylint: disable=import-outside-toplevel
# wrong-import-position, and no-name-in-module are required because:
#   - Lazy loading via __getattr__ in niblit_core/__init__.py is not statically detectable
#   - niblit_io and structured_logging imports depend on boot state being initialized
from niblit_core import NiblitCore  # pylint: disable=import-outside-toplevel,wrong-import-position,no-name-in-module
from niblit_io import NiblitIO  # pylint: disable=import-outside-toplevel,wrong-import-position
from modules.structured_logging import configure_runtime_logging, log_exception  # pylint: disable=import-outside-toplevel,wrong-import-position

# ── Centralised logging configuration ──────────────────────────────────────
# Set up the root logger ONCE here, before any module imports.  Individual
# modules should only call ``logging.getLogger(name)`` — never
# ``logging.basicConfig()`` — so that all log output flows through this
# single StreamHandler.  The notification queue handler installed at boot
# adds its own filter to this handler to suppress background-thread output.
logging.basicConfig(
    level=logging.WARNING,
    format="[%(asctime)s][%(name)s][%(levelname)s] %(message)s",
)
RUNTIME_LOG_FILE = os.getenv("NIBLIT_RUNTIME_LOG_FILE") or os.path.join(BASE_DIR, "runtime.jsonl")
RUNTIME_LOGGER = configure_runtime_logging(log_file=RUNTIME_LOG_FILE, level=logging.INFO, name="NiblitRuntime")

# Optional dependency scan + event bus probe (non-fatal; after logging is configured).
scan_optional_dependencies(_BOOT_STATUS)
probe_event_bus_health(_BOOT_STATUS)

DEFAULT_INIT_WAIT_MAX_SECONDS = 600.0  # 10 min default; override via NIBLIT_INIT_WAIT_MAX_SECONDS
TOOL_NO_OUTPUT_MESSAGE = "[Tool returned no output]"

# ── Non-blocking background notification queue (additive) ──────────────────
# Import the shared notification queue so we can surface background output
# ONLY after the user presses Enter (never during typing).
try:
    from core.notification_queue import install_queue_log_handler, notif_queue
    _NOTIF_QUEUE_AVAILABLE = True
except ImportError:
    notif_queue = None  # type: ignore[assignment]
    install_queue_log_handler = None  # type: ignore[assignment]
    _NOTIF_QUEUE_AVAILABLE = False

# ─────────────────────────────
# SIGNAL HANDLING
# Ensures core.shutdown() is called when Termux closes the session
# (SIGHUP), when the OS requests termination (SIGTERM), or when the
# user presses Ctrl+C from outside the shell loop (SIGINT).
# ─────────────────────────────
_active_core = None  # set by run_shell so signal handlers can reach it


_core_service_lock = None


def _claim_core_service(port):
    """Hold an OS lock across startup, before opening the operator API."""
    import socket
    import tempfile
    from pathlib import Path
    global _core_service_lock
    lock_path = Path(tempfile.gettempdir()) / f'niblit-core-service-{port}.lock'
    lock = lock_path.open('a+b')
    try:
        lock.seek(0)
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        with socket.socket() as probe:
            probe.settimeout(.5)
            if probe.connect_ex(('127.0.0.1', port)) == 0:
                raise OSError('Core port already occupied')
    except OSError:
        lock.close()
        return False
    _core_service_lock = lock
    return True


def _shutdown_on_signal(sig, _frame):
    """Signal handler: flush autonomous-growth data then exit cleanly."""
    try:
        sig_name = signal.strsignal(sig) or str(sig)
    except (ValueError, AttributeError):
        sig_name = str(sig)
    print(f"\n{timestamp()} [SIGNAL] {sig_name} received — saving state and exiting...",
          flush=True)
    if _active_core is not None:
        try:
            _active_core.shutdown()
        except (AttributeError, RuntimeError, OSError):
            pass
    sys.exit(0)

# ─────────────────────────────
# GLOBAL DEBUG FLAG
# ─────────────────────────────
DEBUG_MODE = True

# ─────────────────────────────
# COMMAND LIST (for suggestions only)
# ─────────────────────────────
LEGACY_COMMANDS = [
    "help",
    "status",
    "memory",
    "search",
    "summary",
    "learn about",
    "self-heal",
    "self-teach",
    "self-research",
    "debug on",
    "debug off",
    "threads",
    # New commands added by background-management enhancement
    "notifications",
    "reload_params",
    "run_selfheal",
    "refresh-topics",
    "dev-agent status",
    "dev-agent runtime",
    "dev-agent providers",
    "dev-agent architecture",
    "dev-agent analyze",
    "dev-agent approve",
    "retrieval status",
    "retrieval inspect",
    "retrieval contradictions",
    "retrieval mastery",
    "retrieval sources",
    "retrieval gaps",
    "retrieval reflections",
    "retrieval curriculum",
    "retrieval lineage",
    "retrieval confidence",
    "retrieval causality",
    "hypothesis status",
    "hypothesis list",
    "hypothesis show",
]

def timestamp():
    return datetime.datetime.now().strftime("[%Y-%m-%d %H:%M:%S]")

def _command_vocabulary(core=None):
    names = set(LEGACY_COMMANDS)
    names.update({
        "exit",
        "quit",
        "debug on",
        "debug off",
        "session summary",
        "notifications history",
        "sidecar status",
        "unified status",
    })
    registry = getattr(core, "command_registry", None) if core is not None else None
    if registry is not None and hasattr(registry, "command_names"):
        try:
            names.update(
                registry.command_names(
                    context={"surface": "cli"},
                    surface="cli",
                    include_aliases=True,
                    include_unavailable=True,
                )
            )
        except BaseException:
            pass
    return sorted(name for name in names if name)


def suggest_command(user_input, core=None):
    matches = difflib.get_close_matches(user_input, _command_vocabulary(core), n=3, cutoff=0.5)
    # Never suggest a command that is identical to what the user already typed —
    # difflib returns exact matches too, which creates spurious "Did you mean X?"
    # messages right after X was successfully executed.
    return [m for m in matches if m != user_input]

# ─────────────────────────────
# CLI ARGUMENT PARSER (Ollama-inspired)
# ─────────────────────────────
def _is_low_resource_mode(args=None) -> bool:
    """Return True when the runtime should skip expensive startup work."""
    if args is not None and getattr(args, "low_resource", False):
        return True
    return os.getenv("NIBLIT_LOW_RESOURCE_MODE", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def parse_args(argv=None):
    """Parse Niblit AIOS command-line arguments.

    Inspired by the clean CLI design of Ollama, this parser lets users:
    - run a one-shot command without entering the interactive shell
    - suppress verbose startup output in scripts
    - override the debug flag at launch time
    - query the current version

    Args:
        argv: Argument list (defaults to ``sys.argv[1:]``).

    Returns:
        :class:`argparse.Namespace` with attributes:
        ``one_shot``, ``quiet``, ``debug``, ``version``.
    """
    try:
        from config import settings as _settings  # type: ignore[import]
        _version = getattr(_settings, "VERSION", None) or "AIOS"
    except Exception:  # pylint: disable=broad-exception-caught
        _version = "AIOS"

    p = argparse.ArgumentParser(
        prog="niblit",
        description="Niblit AIOS — Neural Integrated Baseline for Learning, Intelligence, and Tasking",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  niblit                          Start the interactive shell\n"
            "  niblit -c 'status'              Run one command and exit\n"
            "  niblit -c 'learn about python'  Learn a topic, then exit\n"
            "  niblit --list-tools             List registered function-calling tools\n"
            "  niblit --tool-call my_tool --tool-arguments '{\"x\":1}'\n"
            "                                  Run a registered tool and exit\n"
            "  niblit --quiet                  Start shell without startup banners\n"
            "  niblit --version                Show version information\n"
        ),
    )
    p.add_argument(
        "-c", "--one-shot",
        metavar="CMD",
        default=None,
        help="Run a single command and exit (non-interactive mode)",
    )
    p.add_argument(
        "-q", "--quiet",
        action="store_true",
        default=False,
        help="Suppress startup banners and background notifications",
    )
    p.add_argument(
        "--debug",
        action="store_true",
        default=False,
        help="Enable debug output from startup",
    )
    p.add_argument(
        "--version",
        action="version",
        version=f"Niblit AIOS {_version}",
    )
    p.add_argument(
        "--list-tools",
        action="store_true",
        default=False,
        help="List registered tool-use / function-calling tools and exit",
    )
    p.add_argument(
        "--tool-call",
        metavar="TOOL",
        default=None,
        help="Execute a registered tool by name and exit",
    )
    p.add_argument(
        "--tool-arguments",
        metavar="JSON",
        default="{}",
        help="JSON object arguments for --tool-call (default: '{}')",
    )
    p.add_argument("--serve", action="store_true",
                   help="Run the local Core API independently of the desktop and CLI input")
    p.add_argument(
        "--headless",
        action="store_true",
        default=False,
        help="Disable desktop UI auto-launch and run CLI only",
    )
    p.add_argument(
        "--low-resource",
        action="store_true",
        default=False,
        help="Reduce startup work and background activity to save CPU and RAM",
    )
    p.add_argument(
        "--cli",
        action="store_true",
        default=False,
        help="Force interactive CLI shell (skip graphical UI)",
    )
    p.add_argument(
        "--legacy-desktop",
        action="store_true",
        default=False,
        help="Use legacy Tk desktop shell instead of niblit-ui",
    )
    return p.parse_args(argv)


def _parse_tool_arguments(raw: str) -> dict:
    """Parse ``--tool-arguments`` into a JSON-object dict."""
    text = (raw or "").strip()
    if not text:
        return {}
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid --tool-arguments JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("--tool-arguments must decode to a JSON object")
    return payload


def _run_tool_cli_mode(args, io=None) -> int:
    """Handle ``--list-tools`` / ``--tool-call`` mode. Return process exit code."""
    if not (getattr(args, "list_tools", False) or getattr(args, "tool_call", None)):
        return -1

    from niblit_tools.tool_registry import get_registry  # pylint: disable=import-outside-toplevel,import-error
    registry = get_registry()
    if io is not None and hasattr(io, "out") and hasattr(io, "error"):
        out = io.out
        err = io.error
    else:
        out = print

        def err(msg):
            print(msg, file=sys.stderr)

    if getattr(args, "list_tools", False):
        defs = registry.list_tools()
        if not defs:
            out("No tools registered.")
        else:
            lines = ["🔧 Registered tools:"]
            for d in defs:
                name = d.get("name", "<unnamed>")
                desc = (d.get("description") or "").strip() or "No description"
                lines.append(f"  - {name}: {desc}")
            out("\n".join(lines))
        if not getattr(args, "tool_call", None):
            return 0

    try:
        tool_args = _parse_tool_arguments(getattr(args, "tool_arguments", "{}"))
        result = registry.run(args.tool_call, tool_args)
        out(TOOL_NO_OUTPUT_MESSAGE if result is None else str(result))
        return 0
    except BaseException as exc:
        err(f"[TOOL-CALL ERROR] {exc}")
        return 2


def _should_launch_primary_ui(args, *, ui_supported=None) -> bool:
    """Return True when the primary graphical UI (niblit-ui) should auto-launch.

  Pass ``--headless`` / ``--cli`` or set ``NIBLIT_HEADLESS=1`` to use CLI only.
    """
    if getattr(args, "one_shot", None) is not None:
        return False
    if getattr(args, "list_tools", False) or getattr(args, "tool_call", None):
        return False
    if getattr(args, "headless", False) or getattr(args, "cli", False):
        return False
    if os.getenv("NIBLIT_HEADLESS", "").strip().lower() in ("1", "true", "yes"):
        return False
    if ui_supported is not None:
        return bool(ui_supported)
    try:
        from modules.niblit_ui_launcher import ui_launch_supported

        return bool(ui_launch_supported())
    except BaseException as exc:
        logging.getLogger(__name__).debug(
            "ui_launch_supported probe failed: %s", exc,
        )
        return True


def _should_launch_legacy_desktop(args) -> bool:
    """Return True when the legacy Tk ``desktop_runtime_shell`` should be used."""
    if getattr(args, "legacy_desktop", False):
        return True
    return os.getenv("NIBLIT_LEGACY_DESKTOP", "").strip().lower() in ("1", "true", "yes")


def _should_launch_desktop(args, *, ui_supported=None) -> bool:
    """Backward-compatible alias — prefer :func:`_should_launch_primary_ui`."""
    return _should_launch_primary_ui(args, ui_supported=ui_supported)


def _log_managed_ui_diagnostics(io) -> None:
    """Log repository discovery for the managed UI without handing startup to it."""
    try:
        from modules.multi_repo_orchestrator import get_multi_repo_orchestrator

        managed = get_multi_repo_orchestrator()
        manifest = managed.get_repo_manifest("niblit-ui") if managed is not None else None
        if manifest is None:
            io.out(f"{timestamp()} 🖥️ Managed UI diagnostics unavailable — using direct launcher")
            return
        if manifest.present:
            io.out(
                f"{timestamp()} 🖥️ Managed UI repo detected at {manifest.root} — "
                "using direct launcher with runtime dependency checks"
            )
        else:
            io.out(
                f"{timestamp()} 🖥️ Managed UI repo not available ({manifest.error or 'not found'}) — "
                "using direct launcher"
            )
    except Exception as exc:
        io.error(f"{timestamp()} [MANAGED UI DIAGNOSTICS ERROR] {exc} — using direct launcher")


def _emit_lifecycle_event(stage: str, status: str, *, detail: str = "", payload: dict | None = None) -> None:
    try:
        from modules.event_bus import NiblitEvent, get_event_bus

        data = {
            "stage": stage,
            "status": status,
            "detail": detail,
            "source_repository": "niblit",
            "correlation_id": f"main-bootstrap:{stage}",
            "timestamp": time.time(),
        }
        if payload:
            data.update(payload)
        get_event_bus().publish(
            NiblitEvent(type=f"bootstrap.stage.{status}", source="main", payload=data)
        )
    except Exception:
        return


def _start_runtime_dependencies() -> dict:
    """Start service processes early without claiming deferred Core is ready."""
    from modules.multi_repo_orchestrator import get_multi_repo_orchestrator

    orchestrator = get_multi_repo_orchestrator()
    if orchestrator.get_repo_manifest("niblit-cloud-server") is None:
        orchestrator.boot()
    names = [] if (getattr(sys, "frozen", False) and os.getenv("NIBLIT_MANAGE_PACKAGED_CLOUD") == "1") else ["niblit-cloud-server"]
    if getattr(sys, "frozen", False):
        names.append("niblit-lean-algos")
    return orchestrator.start_managed_repositories(names)


def _run_staged_runtime_bootstrap(core, io, *, clock=None) -> dict:
    """Execute staged runtime bootstrap with lifecycle events per stage."""
    clock = clock or time
    report: dict[str, dict] = {}
    runtime_manager = getattr(core, "runtime_manager", None)
    orchestrator = None
    try:
        from modules.multi_repo_orchestrator import get_multi_repo_orchestrator

        orchestrator = get_multi_repo_orchestrator()
    except Exception:
        orchestrator = None

    managed_repo_status: dict = {}

    def _boot_repo_manager() -> bool:
        if orchestrator is None:
            return False
        if orchestrator.get_repo_manifest("niblit-cloud-server") is not None:
            return True
        return bool(orchestrator.boot())

    def _start_managed_repos() -> bool:
        nonlocal managed_repo_status
        if orchestrator is None:
            return False
        # Start background service repositories during boot.
        # niblit-ui is intentionally excluded here: it must only be started
        # in the desktop launch path (main()) after CLI args have been
        # evaluated (e.g. --headless skips the UI entirely).
        managed_repositories = [] if (getattr(sys, "frozen", False) and os.getenv("NIBLIT_MANAGE_PACKAGED_CLOUD") == "1") else ["niblit-cloud-server"]
        # The release bundle owns the Lean one-folder runtime; development
        # startup keeps its established Cloud-only behavior.
        if getattr(sys, "frozen", False):
            managed_repositories.append("niblit-lean-algos")
        managed_repo_status = orchestrator.start_managed_repositories(managed_repositories)
        # A spawned packaged service is not ready yet. Wait only for selected
        # starting services; never restart a failed/attached service to pass boot.
        if getattr(sys, "frozen", False):
            deadline = clock.monotonic() + 30.0
            while any(item.get("state") == "starting" for item in managed_repo_status.values()):
                if clock.monotonic() >= deadline:
                    break
                clock.sleep(0.25)
                current = orchestrator.monitor_managed_repositories()
                managed_repo_status = {name: current.get(name, managed_repo_status[name])
                                       for name in managed_repo_status}
        if runtime_manager is not None:
            for repo_name, status in managed_repo_status.items():
                runtime_manager.update_managed_repository_status(repo_name, dict(status or {}))
        return bool(managed_repo_status) and all(
            item.get("state") == "running" for item in managed_repo_status.values()
        )

    stages = [
        ("config", lambda: True),
        ("RuntimeManager", lambda: runtime_manager is not None),
        ("FoundationArchitecture", lambda: runtime_manager is not None and runtime_manager.get_foundation_architecture() is not None),
        ("event_bus", lambda: runtime_manager is not None and getattr(runtime_manager, "event_bus", None) is not None),
        ("persistence_memory_knowledge_understanding", lambda: runtime_manager is not None and runtime_manager.get_runtime_services().get("service_count", 0) > 0),
        ("LocalBrain_ModelManager_ALE", lambda: getattr(core, "local_brain", None) is not None or getattr(core, "brain", None) is not None),
        ("RepositoryManager", _boot_repo_manager),
        ("managed_repos", _start_managed_repos),
        ("health_verification", lambda: runtime_manager is not None and runtime_manager.get_runtime_health().get("status") in {"healthy", "warning"}),
    ]

    for stage, checker in stages:
        _emit_lifecycle_event(stage, "start")
        try:
            ok = bool(checker())
            if ok:
                entry = {"status": "success"}
                if stage == "managed_repos":
                    entry["repositories"] = managed_repo_status
                report[stage] = entry
                _emit_lifecycle_event(stage, "success")
            else:
                report[stage] = {"status": "degraded", "detail": "stage validation returned false"}
                _emit_lifecycle_event(stage, "degraded", detail="stage validation returned false")
                _BOOT_STATUS.mark_degraded(f"{stage} degraded")
        except Exception as exc:
            report[stage] = {"status": "failure", "detail": str(exc)}
            _emit_lifecycle_event(stage, "failure", detail=str(exc))
            _BOOT_STATUS.mark_degraded(f"{stage} failed: {exc}")
    ready = all(entry["status"] == "success" for entry in report.values())
    _emit_lifecycle_event("runtime_ready", "success" if ready else "degraded", payload={"stage_report": report})
    io.out(f"{timestamp()} 🔗 Runtime staged bootstrap complete ({len(report)} stages)")
    return report

# ─────────────────────────────
# DEBUG PRINT
# ─────────────────────────────
def debug(io, msg):
    if DEBUG_MODE:
        io.out(f"[DEBUG] {msg}")

# ─────────────────────────────
# LIVE LOG WRAPPER
# ─────────────────────────────
def log_command(io, name, handler):
    try:
        debug(io, f"COMMAND RECEIVED → {name}")
        result = handler()

        if result:
            debug(io, f"COMMAND RESULT ← {name}")
            return result

        debug(io, f"COMMAND EMPTY RESPONSE ← {name}")
        return "[No output]"

    except BaseException as exc:
        io.error(f"{timestamp()} [COMMAND ERROR] {name} → {exc}")
        traceback.print_exc()
        return "[Command failed]"

# ─────────────────────────────
# THREAD MONITOR
# ─────────────────────────────
def list_threads():
    return "\n".join(
        f"{t.name} | alive={t.is_alive()}"
        for t in threading.enumerate()
    )


# ─────────────────────────────────────────────────────────────────────────────
# NON-BLOCKING NOTIFICATION DISPLAY (additive enhancement)
# Called AFTER input() returns so background output never overwrites typing.
# ─────────────────────────────────────────────────────────────────────────────

def print_notifications(core=None, io=None):
    """Print any pending background notifications to the console.

    This is called once per command loop iteration, AFTER ``input()`` returns
    (i.e. after the user presses Enter).  Background threads never print
    directly — they push to the notification queue — so the user's typing is
    NEVER overwritten or interrupted.

    Sources checked (in order):
    1. The global ``notif_queue`` singleton (core/notification_queue.py)
    2. ``core._notifications`` deque (niblit_core.py internal queue)
    """
    import contextlib

    msgs = []

    # Source 1 — global notif_queue (modules and background_jobs push here)
    if _NOTIF_QUEUE_AVAILABLE and notif_queue is not None:
        msgs.extend(notif_queue.pop_all())

    # Source 2 — core._notifications deque (niblit_core internal notifications)
    if core is not None:
        core_notifs = getattr(core, "_notifications", None)
        if core_notifs is not None:
            with getattr(core, "_lock", contextlib.nullcontext()):
                items = list(core_notifs)
                core_notifs.clear()
            msgs.extend(items)

    if msgs:
        output_fn = io.out if io is not None else print
        output_fn("\n--- Background Notifications ---")
        for m in msgs:
            output_fn(f"  > {m}")
        output_fn("--- End Notifications ---\n")

# ─────────────────────────────
# BOOT
# ─────────────────────────────
def boot():
    global _BOOT_STATUS
    RUNTIME_LOGGER.info("boot start", event="startup", component="main", state="initializing")
    io = NiblitIO()
    io.out(f"{timestamp()} ═══════════════════════════════════════════")
    io.out(f"{timestamp()} ✨  TRUE AUTONOMOUS NIBLIT AIOS BOOT")
    io.out(f"{timestamp()} ═══════════════════════════════════════════")

    if not _is_low_resource_mode():
        # Print service status table so the user immediately knows which keys are set.
        try:
            from config import Config as _Config
            _Config.validate()
        except Exception as exc:  # pylint: disable=broad-exception-caught
            _BOOT_STATUS.mark_degraded(f"config validation skipped: {exc}")

    core = None
    try:
        core = NiblitCore()
    except Exception as exc:
        _BOOT_STATUS.core_init_error = str(exc)
        _BOOT_STATUS.mark_degraded("primary core init failed — retrying low-resource mode")
        log_exception(RUNTIME_LOGGER, "boot-core", exc, component="main", state="degraded-retry")
        os.environ["NIBLIT_LOW_RESOURCE_MODE"] = "1"
        try:
            core = NiblitCore()
            _BOOT_STATUS.warnings.append("Core started in low-resource degraded mode")
        except Exception as retry_exc:
            log_exception(RUNTIME_LOGGER, "boot-core-retry", retry_exc, component="main", state="failed")
            io.out(
                f"{timestamp()} ❌ Core kernel failed to initialise — "
                f"cannot continue ({retry_exc})"
            )
            raise

    io.out(f"{timestamp()} 🔷 Phase 0 (fast-start) complete — CORE READY")
    try:
        _start_runtime_dependencies()
    except Exception as exc:
        _BOOT_STATUS.mark_degraded(f"service startup failed: {exc}")
        io.out(f"{timestamp()} ⚠️ Service startup degraded: {exc}")

    # ── Sidecar socket server — start immediately after Phase 0 ─────────────
    # This lets niblit_ctl.py connect and queue commands RIGHT NOW, even while
    # the model is still loading in another terminal session (Session 1 of the
    # two-session Termux setup).  The sidecar blocks each incoming command
    # until mark_ready() is called below (after Phase-1 init finishes).
    _sidecar = None
    try:
        from modules.niblit_sidecar import get_sidecar as _get_sidecar
        from modules.niblit_sidecar import start_sidecar as _start_sidecar

        _sidecar = _start_sidecar(core_getter=lambda: core)
        if getattr(_sidecar, "transport", "") == "disabled":
            _BOOT_STATUS.sidecar_status = "disabled"
            io.out(
                f"{timestamp()} ⚪ Sidecar socket: disabled "
                f"({getattr(_sidecar, '_bind_error', 'unavailable')})"
            )
        else:
            _BOOT_STATUS.sidecar_status = "active"
            transport = getattr(_sidecar, "transport", "unix")
            endpoint = getattr(_sidecar, "endpoint", _sidecar.socket_path)
            io.out(
                f"{timestamp()} 🔌 Sidecar ready ({transport}://{endpoint}) — "
                "connect from another terminal:\n"
                f"          python tools/niblit_ctl.py"
            )
    except Exception as _sc_exc:
        _sidecar = None
        _BOOT_STATUS.sidecar_status = "degraded"
        _BOOT_STATUS.mark_degraded(f"sidecar unavailable: {_sc_exc}")
        io.out(f"{timestamp()} ⚪ Sidecar socket: not available ({_sc_exc})")

    # ── Non-blocking background logging (additive enhancement) ──────────────
    # Install the NotificationQueueHandler so background-thread log records are
    # captured in the notification queue instead of being written to the
    # terminal while the user is typing.  The main thread's log records
    # continue to propagate normally (the handler only captures non-main
    # threads).
    if _NOTIF_QUEUE_AVAILABLE and install_queue_log_handler is not None:
        try:
            install_queue_log_handler(level=logging.INFO)
            io.out(f"{timestamp()} ✅ Background log capture active — notifications shown after Enter")
        except Exception as exc:
            _BOOT_STATUS.mark_degraded(f"notification log handler skipped: {exc}")

    if _BOOT_STATUS.runtime_mode == "degraded":
        io.out(f"{timestamp()} ⚡ Boot continuing in degraded runtime mode")

    debug(io, "Active Threads After Boot:")
    debug(io, list_threads())
    RUNTIME_LOGGER.info("Phase 0 complete", event="startup", component="main", state="initializing")

    return core, io

# ─────────────────────────────────────────────────────────────────────────────
# HELPER: show notifications via direct command (additive)
# ─────────────────────────────────────────────────────────────────────────────

def _cmd_show_notifications(core=None, _io=None):
    """Drain the notification queue and return its contents as a string."""
    msgs = []

    # Source 1 — global notif_queue
    if _NOTIF_QUEUE_AVAILABLE and notif_queue is not None:
        msgs.extend(notif_queue.pop_all())

    # Source 2 — core._notifications deque
    if core is not None:
        core_notifs = getattr(core, "_notifications", None)
        if core_notifs is not None:
            items = list(core_notifs)
            core_notifs.clear()
            msgs.extend(items)

    # Source 3 — core._cmd_notifications (existing niblit_core method)
    if core is not None and hasattr(core, "_cmd_notifications"):
        core_notifications_output = core._cmd_notifications()
        if core_notifications_output and core_notifications_output != "No pending notifications":
            msgs.append(core_notifications_output)

    if not msgs:
        return "No pending notifications."

    # Deduplicate repeated identical messages (e.g. repeated serpapi warnings)
    # preserving chronological first-occurrence order.
    _seen_dedup: dict[str, int] = {}
    for m in msgs:
        _seen_dedup[m] = _seen_dedup.get(m, 0) + 1
    deduped: list[str] = []
    _already_added: set[str] = set()
    for m in msgs:
        if m not in _already_added:
            count = _seen_dedup[m]
            deduped.append(f"{m} (×{count})" if count > 1 else m)
            _already_added.add(m)

    return "Background notifications:\n" + "\n".join(f"  > {m}" for m in deduped)


# ─────────────────────────────────────────────────────────────────────────────
# LONG-RESPONSE PAGING (long response chunking)
# Responses longer than RESPONSE_PAGE_SIZE characters are automatically split
# into pages so the user can scroll through them at their own pace.
# ─────────────────────────────────────────────────────────────────────────────

RESPONSE_PAGE_SIZE = 2000  # characters per page


def _paged_out(io, response: str) -> None:
    """Print *response* to the terminal, paginating if it exceeds RESPONSE_PAGE_SIZE.

    Each page is followed by a '[-- more: X/Y --]' indicator.  If the terminal
    is not interactive (e.g. piped output) the full response is printed at once.
    """
    if not response or len(response) <= RESPONSE_PAGE_SIZE:
        io.out(response)
        return

    # Split on newlines to avoid cutting mid-word
    lines = response.splitlines(keepends=True)
    pages: list = []
    current: list = []
    current_len = 0

    for line in lines:
        if current_len + len(line) > RESPONSE_PAGE_SIZE and current:
            pages.append("".join(current))
            current = [line]
            current_len = len(line)
        else:
            current.append(line)
            current_len += len(line)
    if current:
        pages.append("".join(current))

    total = len(pages)
    for idx, page in enumerate(pages, 1):
        io.out(page.rstrip())
        if idx < total:
            try:
                cont = input(f"\n[-- more: {idx}/{total} — press Enter to continue, 'q' to stop --] ")
                if cont.strip().lower() == "q":
                    io.out(f"[Stopped at page {idx}/{total}]")
                    break
            except (EOFError, KeyboardInterrupt):
                break


# ─────────────────────────────────────────────────────────────────────────────
# NOTIFICATION HISTORY (Enhancement 3 — replay/exportable notification history)
# A fixed-size ring buffer persists up to NOTIF_HISTORY_LIMIT past notifications
# so that 'notifications history' can replay them at any time.
# ─────────────────────────────────────────────────────────────────────────────

NOTIF_HISTORY_LIMIT = 200
_notif_history: "list[str]" = []  # global ring buffer


def _record_notifications(msgs: "list[str]") -> None:
    """Append *msgs* to the notification history ring buffer."""
    _notif_history.extend(msgs)
    # Trim to limit (keep most recent)
    if len(_notif_history) > NOTIF_HISTORY_LIMIT:
        del _notif_history[: len(_notif_history) - NOTIF_HISTORY_LIMIT]


NOTIF_DISPLAY_LIMIT = 50  # how many recent notifications to show in 'notifications history'


def _cmd_notifications_history() -> str:
    """Return a human-readable replay of the notification history."""
    if not _notif_history:
        return "Notification history is empty."
    lines = ["📋 Notification history (most recent last):"]
    for idx, m in enumerate(_notif_history[-NOTIF_DISPLAY_LIMIT:], 1):
        lines.append(f"  {idx:3}. {m}")
    if len(_notif_history) > NOTIF_DISPLAY_LIMIT:
        lines.append(
            f"  … and {len(_notif_history) - NOTIF_DISPLAY_LIMIT} earlier entries "
            f"(total {len(_notif_history)})"
        )
    return "\n".join(lines)


# ─────────────────────────────────────────────────────────────────────────────
# SESSION SUMMARY (session summary/export)
# ─────────────────────────────────────────────────────────────────────────────

_session_history: "list[tuple[str, str]]" = []  # [(user_input, niblit_response)]
# SESSION_START is set when run_shell() opens so the timestamp reflects when the
# interactive session actually began rather than when the module was imported.
SESSION_START: str = ""


def _record_exchange(user_input: str, response: str) -> None:
    """Record one user↔Niblit exchange for the session summary."""
    _session_history.append((user_input, response))


def _cmd_session_summary(export_path: str = "") -> str:
    """Return a summary of this session's commands and responses."""
    if not _session_history:
        return "No session history yet."
    lines = [f"📝 Session summary (started {SESSION_START}):"]
    lines.append(f"   {len(_session_history)} exchange(s) recorded\n")
    for idx, (inp, resp) in enumerate(_session_history, 1):
        lines.append(f"  [{idx}] You: {inp[:120]}")
        resp_preview = (resp[:200] + "…") if len(resp) > 200 else resp
        lines.append(f"       Niblit: {resp_preview}")
        lines.append("")
    summary = "\n".join(lines)
    if export_path:
        try:
            with open(export_path, "w", encoding="utf-8") as fh:
                fh.write(summary)
            summary += f"\n✅ Exported to: {export_path}"
        except OSError as exc:
            summary += f"\n❌ Export failed: {exc}"
    return summary


def _drain_init_messages(init_queue, io) -> int:
    """Drain pending init progress messages and print them to the CLI."""
    if init_queue is None:
        return 0

    printed = 0
    while True:
        try:
            message = init_queue.get_nowait()
        except Exception:
            break
        if not isinstance(message, str):
            break
        io.out(f"{timestamp()} {message}")
        printed += 1
    return printed


def _cmd_unified_status(core):
    """The same feedback-loop report for CLI and desktop operators."""
    from modules.unified_status import format_unified_status
    return format_unified_status(core)


def _sync_cli_capability_registry(core, io):
    """Register CLI-only capabilities in the canonical capability registry."""
    registry = getattr(core, "command_registry", None)
    if registry is None:
        return
    registry.register(
        "notifications",
        lambda _text="": _cmd_show_notifications(core, io),
        "Drain background notifications captured by the CLI shell",
        "runtime",
        priority=98,
        source_authority="main.py",
        execution_authority="main.run_shell",
        visibility_surfaces={"cli", "help", "discoverability"},
    )
    registry.register(
        "notifications history",
        lambda _text="": _cmd_notifications_history(),
        "Replay recent notification history from the CLI shell",
        "runtime",
        priority=97,
        source_authority="main.py",
        execution_authority="main.run_shell",
        visibility_surfaces={"cli", "help", "discoverability"},
    )
    registry.register(
        "sidecar status",
        lambda _text="": (
            __import__("modules.niblit_sidecar", fromlist=["get_sidecar"]).get_sidecar().status_line()
            if __import__("modules.niblit_sidecar", fromlist=["get_sidecar"]).get_sidecar() is not None
            else "Sidecar not running."
        ),
        "Show sidecar socket readiness for secondary CLI clients",
        "runtime",
        priority=96,
        source_authority="main.py",
        execution_authority="main.run_shell",
        visibility_surfaces={"cli", "help", "discoverability"},
    )
    registry.register(
        "session summary",
        lambda text="": _cmd_session_summary(text),
        "Summarize or export this interactive CLI session",
        "runtime",
        priority=96,
        source_authority="main.py",
        execution_authority="main.run_shell",
        visibility_surfaces={"cli", "help", "discoverability"},
    )
    registry.register(
        "debug on",
        None,
        "Enable verbose CLI debug output for the current session",
        "runtime",
        priority=95,
        source_authority="main.py",
        execution_authority="main.run_shell",
        visibility_surfaces={"cli", "help", "discoverability"},
    )
    registry.register(
        "debug off",
        None,
        "Disable verbose CLI debug output for the current session",
        "runtime",
        priority=95,
        source_authority="main.py",
        execution_authority="main.run_shell",
        visibility_surfaces={"cli", "help", "discoverability"},
    )
    registry.register(
        "exit",
        None,
        "Exit the interactive CLI shell",
        "runtime",
        priority=95,
        aliases=("quit",),
        source_authority="main.py",
        execution_authority="main.run_shell",
        visibility_surfaces={"cli", "help", "discoverability"},
    )


# ─────────────────────────────
# COMMAND SHELL
# ─────────────────────────────
def run_shell(core, io):
    global DEBUG_MODE, _active_core, SESSION_START
    _active_core = core  # expose to signal handlers
    SESSION_START = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    _sync_cli_capability_registry(core, io)

    io.out(f"{timestamp()} READY\n")

    DIRECT_COMMANDS = {
        # ── Sidecar status (additive) ──────────────────────────────────────
        "sidecar status": lambda: (
            __import__("modules.niblit_sidecar", fromlist=["get_sidecar"])
            .get_sidecar()
            .status_line()
            if __import__("modules.niblit_sidecar", fromlist=["get_sidecar"])
            .get_sidecar() is not None
            else "Sidecar not running."
        ),

        # ── Background management (additive) ──────────────────────────────
        "notifications": lambda: _cmd_show_notifications(core, io),
        "notifications history": lambda: _cmd_notifications_history(),

        # ── Session management (Enhancement 5) ────────────────────────────
        "session summary": lambda: _cmd_session_summary(),

        # ── Param reload / self-heal ───────────────────────────────────────
        "reload_params": lambda: (
            core._cmd_reload_params()
            if hasattr(core, "_cmd_reload_params")
            else "[reload_params not available]"
        ),

        "run_selfheal": lambda: (
            core._cmd_run_selfheal()
            if hasattr(core, "_cmd_run_selfheal")
            else "[run_selfheal not available]"
        ),

        # ── Unified loop status (additive) ────────────────────────────────
        "unified status": lambda: _cmd_unified_status(core),
    }

    while True:
        try:
            user_input = input("Niblit > ").strip()

            if not user_input:
                continue

            cmd = user_input.lower()

            # EXIT
            if cmd in ["exit", "quit"]:
                io.out("Shutdown.")
                try:
                    core.shutdown()
                except BaseException:
                    pass
                break

            # DEBUG TOGGLE
            if cmd == "debug on":
                DEBUG_MODE = True
                io.out("Debug mode enabled.")
                continue

            if cmd == "debug off":
                DEBUG_MODE = False
                io.out("Debug mode disabled.")
                continue

            # SESSION EXPORT (accepts optional path argument)
            if cmd.startswith("session summary"):
                rest = user_input[len("session summary"):].strip()
                output = _cmd_session_summary(rest)
                _paged_out(io, output)
                continue

            # DIRECT COMMANDS (check multi-word commands first)
            _matched_direct = None
            for _key in sorted(DIRECT_COMMANDS.keys(), key=len, reverse=True):
                if cmd == _key or cmd.startswith(_key + " "):
                    _matched_direct = _key
                    break
            if _matched_direct is not None:
                output = log_command(io, _matched_direct, DIRECT_COMMANDS[_matched_direct])
                _record_exchange(user_input, output)
                _paged_out(io, output)
                continue

            # ROUTED COMMANDS
            if cmd.startswith(("search ", "summary ", "self-research ", "learn about ")):
                debug(io, f"ROUTER PROCESS → {cmd}")

                if core.router:
                    resp = core.router.process(user_input)
                else:
                    resp = core.handle(user_input)

                debug(io, "ROUTER RESULT RETURNED")
                _record_exchange(user_input, resp)
                _paged_out(io, resp)
                continue

            # FINAL TRACE
            debug(io, "Passing to core.handle()")
            response = core.handle(user_input)
            _record_exchange(user_input, response)
            _paged_out(io, response)

            # Suggestion engine.
            # Only run when the input is NOT already a known command — suggesting
            # close matches after a command that executed successfully is confusing.
            if cmd not in _command_vocabulary(core):
                sug = suggest_command(cmd, core)
                if sug:
                    io.out(f"Did you mean: {sug[0]} ?")

        except KeyboardInterrupt:
            # Ctrl+C pressed while waiting for input — save state before exit
            io.out(f"\n{timestamp()} [INTERRUPTED] Saving autonomous growth data...")
            try:
                core.shutdown()
            except BaseException:
                pass
            break

        except EOFError:
            # stdin closed (e.g. Termux session dropped) — save state before exit
            io.out(f"\n{timestamp()} [EOF] Input stream closed. Saving state and exiting...")
            try:
                core.shutdown()
            except BaseException:
                pass
            break

        except BaseException as exc:
            io.error(f"{timestamp()} [RUNTIME ERROR] {exc}")
            log_exception(RUNTIME_LOGGER, "shell", exc, component="main", state="runtime-error")
            traceback.print_exc()

# ─────────────────────────────
# MAIN
# ─────────────────────────────
def main(argv=None):
    """Niblit AIOS entry point.

    This function is registered as the ``niblit`` console-script by
    ``pyproject.toml`` so users can invoke the AIOS from any directory
    with simply::

        niblit
        niblit -c 'status'
        niblit --list-tools

    Args:
        argv: Argument list override (defaults to ``sys.argv[1:]``).
    """
    global DEBUG_MODE

    # ── Parse CLI arguments (Ollama-inspired) ─────────────────────────────────
    try:
        _args = parse_args(argv)
    except SystemExit:
        return 0

    if _args.serve:
        _args.headless = True
        if not _claim_core_service(int(os.getenv("NIBLIT_API_PORT", "5000"))):
            print("A Core service already owns this local port.", file=sys.stderr)
            raise SystemExit(1)

    # Apply CLI flags before boot
    if getattr(_args, "debug", False):
        DEBUG_MODE = True
    if getattr(_args, "quiet", False):
        NiblitIO._quiet = True

    if _is_low_resource_mode(_args):
        os.environ["NIBLIT_LOW_RESOURCE_MODE"] = "1"
        os.environ["NIBLIT_SKIP_INIT_WAIT"] = "1"
        if not getattr(_args, "headless", False) and not getattr(_args, "cli", False):
            _args.headless = True
        if not getattr(_args, "quiet", False):
            _args.quiet = True

    # Tool registry CLI mode (LangChain-style function calling)
    _tool_mode_exit = _run_tool_cli_mode(_args)
    if _tool_mode_exit >= 0:
        raise SystemExit(_tool_mode_exit)

    # Register OS-level signal handlers so that SIGTERM (system kill) and
    # SIGHUP (Termux session close) also trigger a clean shutdown instead
    # of an abrupt process death that loses autonomous-growth data.
    service_stop_requested = False

    def request_service_stop(_signal, _frame):
        # Never join threads or acquire shutdown locks in a signal handler.
        nonlocal service_stop_requested
        service_stop_requested = True

    signals_to_try = [getattr(signal, "SIGTERM", None), getattr(signal, "SIGBREAK", None)]
    sighup_signal = getattr(signal, "SIGHUP", None)
    if sighup_signal is not None:
        signals_to_try.append(sighup_signal)
    for sig in signals_to_try:
        if sig is None:
            continue
        try:
            signal.signal(sig, request_service_stop if _args.serve else _shutdown_on_signal)
        except (OSError, ValueError):
            # SIGHUP is unavailable on Windows; SIGTERM may be restricted on
            # some platforms — ignore gracefully.
            pass

    try:
        core, io = boot()
    except Exception as exc:
        log_exception(RUNTIME_LOGGER, "boot", exc, component="main", state="failed")
        print_boot_status_report(None, _BOOT_STATUS)
        raise

    # ── Block until Phase-1 deferred init is complete ─────────────────────────
    # With phased init, NiblitCore.__init__ returns in < 2s (Phase 0), but
    # all heavy modules (VectorStore, HFBrain, ALE, CivilizationController,
    # trading systems, 60+ optional services) load in a background thread
    # (Phase 1).  We wait here — blocking the CLI prompt — until Phase 1
    # finishes so that the "READY" prompt only appears when Niblit is truly
    # fully booted.
    #
    # The init thread pushes sub-phase progress messages into
    # core._init_progress_queue.  We poll that queue every 2 s and print
    # each message as it arrives, giving real-time feedback on Termux/proot
    # where module loading can take several minutes.
    #
    # Ctrl+C at any time skips the wait and opens the CLI immediately.
    # NIBLIT_SKIP_INIT_WAIT=1 bypasses the wait entirely (background init
    # continues; some features degrade gracefully until it finishes).
    _skip_wait = os.getenv("NIBLIT_SKIP_INIT_WAIT", "0").strip() in ("1", "true", "yes")
    if not _skip_wait and hasattr(core, "wait_for_ready"):
        _max_wait_s = DEFAULT_INIT_WAIT_MAX_SECONDS
        _timeout_disabled = False
        _init_wait_cfg_warning = ""
        _max_wait_raw = os.getenv("NIBLIT_INIT_WAIT_MAX_SECONDS", "").strip()
        if _max_wait_raw:
            try:
                _max_wait_s = float(_max_wait_raw)
            except ValueError:
                _max_wait_s = DEFAULT_INIT_WAIT_MAX_SECONDS
                _init_wait_cfg_warning = (
                    f"⚠️ Invalid NIBLIT_INIT_WAIT_MAX_SECONDS='{_max_wait_raw}' "
                    f"— using default {int(DEFAULT_INIT_WAIT_MAX_SECONDS)}s"
                )
        if _max_wait_s <= 0:
            _timeout_disabled = True
            _init_wait_cfg_warning = (
                "ℹ️ NIBLIT_INIT_WAIT_MAX_SECONDS<=0 — init wait timeout disabled "
                "(waits until ready, failed, or Ctrl+C)"
            )
        _wait_started_at = time.monotonic()
        io.out(
            f"{timestamp()} ⏳ Niblit initialising — please wait until fully booted\n"
            f"          (Ctrl+C to skip to CLI now, or set NIBLIT_SKIP_INIT_WAIT=1)"
        )
        if _init_wait_cfg_warning:
            io.out(f"{timestamp()} {_init_wait_cfg_warning}")
        _init_pq = getattr(core, "_init_progress_queue", None)
        _heartbeat_ticks = 0
        try:
            while True:
                # Block up to 2 s then wake up to drain progress messages.
                wait_for_initialization = getattr(core, "wait_for_initialization", core.wait_for_ready)
                wait_for_initialization(timeout=2.0)
                _phase = getattr(core, "_deferred_init_phase", "complete")
                # Normalise to str — non-string values (e.g. MagicMock in tests,
                # or an unexpected attribute type) are treated as "complete" so the
                # loop never spins indefinitely against the 600 s safety valve.
                if not isinstance(_phase, str):
                    _phase = "complete"

                # Drain and print any progress messages pushed by the init thread.
                _printed = _drain_init_messages(_init_pq, io)

                if _phase in ("complete", "failed", "disabled_by_configuration"):
                    break

                # Safety valve: avoid waiting forever if deferred init gets stuck.
                if not _timeout_disabled and (time.monotonic() - _wait_started_at) >= _max_wait_s:
                    io.out(
                        f"{timestamp()} ⚠️ Init wait timeout reached ({int(_max_wait_s)}s) — "
                        "opening CLI while remaining modules continue in background"
                    )
                    break

                # Show a periodic heartbeat if nothing arrived this tick so
                # the user can see we are still alive on slow hardware.
                if _printed == 0:
                    _heartbeat_ticks += 1
                    if _heartbeat_ticks % 10 == 0:  # every ~20 s — reassure Termux users
                        _cur = getattr(core, "_current_init_phase", "loading…")
                        io.out(f"{timestamp()} ⏳ Still loading… ({_cur})")

        except KeyboardInterrupt:
            io.out(
                f"\n{timestamp()} ⚡ Init wait skipped — CLI opening now "
                "(some modules may still be loading in the background)"
            )

        # Drain any messages that arrived just before/after we broke out.
        _drain_init_messages(_init_pq, io)

        _phase = getattr(core, "_deferred_init_phase", "complete")
        if not isinstance(_phase, str):
            _phase = "complete"
        if _phase == "disabled_by_configuration":
            io.out("Optional bootstrap disabled by deployment; required Core/API/inference readiness is checked separately.")
        if _phase == "complete":
            _sr = getattr(core, "startup_report", None)
            try:
                _rc = sum(
                    1 for r in _sr.results.values() if r.get("status") == "ready"
                ) if (_sr and hasattr(_sr, "results")) else None
                _tc = len(_sr.results) if (_sr and hasattr(_sr, "results")) else None
                if _rc is not None:
                    label = "✅ Niblit fully initialised" if _rc == _tc else "⚠️ Niblit initialised with unavailable components"
                    io.out(f"{timestamp()} {label} — {_rc}/{_tc} components ready")
                    if _rc != _tc:
                        unavailable = sorted(str(name) + " (" + str(result.get("status", "unknown")) + ")"
                                             for name, result in _sr.results.items()
                                             if result.get("status") != "ready")
                        io.out("Unavailable components: " + ", ".join(unavailable))
                else:
                    io.out(f"{timestamp()} ✅ Niblit fully initialised — all modules ready")
            except Exception:
                io.out(f"{timestamp()} ✅ Niblit fully initialised — all modules ready")

            # Unblock sidecar clients that connected while the model was loading
            try:
                from modules.niblit_sidecar import get_sidecar as _get_sidecar
                _sc = _get_sidecar()
                if _sc is not None:
                    _sc.mark_ready()
                    io.out(f"{timestamp()} 🔌 Sidecar: READY — niblit_ctl.py can now run commands")
            except Exception:
                pass

            # Show the unified-loop verification result (written by
            # _verify_unified_loop into the init-progress queue).
            _uls = getattr(core, "_unified_loop_status", None)
            if _uls:
                if _uls.get("verified"):
                    io.out(
                        f"{timestamp()} 🔗 Unified feedback loop CONFIRMED — "
                        f"all {_uls['ready']}/{_uls['total']} layers wired and active"
                    )
                else:
                    _warns = ", ".join(_uls.get("warnings", []))
                    io.out(
                        f"{timestamp()} ⚡ Feedback loop PARTIALLY unified — "
                        f"{_uls['ready']}/{_uls['total']} layers active "
                        f"(degraded: {_warns})"
                    )
        else:
            io.out(
                f"{timestamp()} ⚠️  Background init did not complete cleanly "
                f"(phase={_phase}) — some features may be unavailable"
            )
            # Still mark sidecar ready so queued commands are not lost
            try:
                from modules.niblit_sidecar import get_sidecar as _get_sidecar
                _sc = _get_sidecar()
                if _sc is not None:
                    _sc.mark_ready()
            except Exception:
                pass

    # Verify deferred components after the readiness wait, not during Phase 0.
    try:
        staged_report = _run_staged_runtime_bootstrap(core, io)
        core._staged_bootstrap_report = staged_report
        if hasattr(core, "_emit_capability_event"):
            ready = all(item["status"] == "success" for item in staged_report.values())
            core._emit_capability_event(
                "runtime.ready" if ready else "runtime.degraded",
                {"bootstrap_stages": staged_report},
            )
    except Exception as exc:
        _BOOT_STATUS.mark_degraded(f"staged bootstrap failed: {exc}")
        io.out(f"{timestamp()} ⚠️ Final readiness checks failed: {exc}")
    RUNTIME_LOGGER.info("boot complete", event="startup", component="main", state=_BOOT_STATUS.runtime_mode)

    # A packaged mobile-enabled Niblit installation brings up the desktop Core
    # API and the private Android gateway when the main niblit.exe launches,
    # including ordinary desktop mode (not just the explicit --serve route).
    if (_args.serve or os.getenv("NIBLIT_MOBILE_GATEWAY_AUTOSTART", "0") == "1"
            or (os.getenv("NIBLIT_API_AUTOSTART", "0") == "1" and _args.headless)):
        from modules.niblit_ui_launcher import _start_api_server_thread
        handles = _start_api_server_thread(core, int(os.getenv("NIBLIT_API_PORT", "5000")), io.out)
        if handles is not None:
            core._headless_api_server, core._headless_api_thread = handles
        else:
            _BOOT_STATUS.mark_degraded("headless Core API could not start")

    # Structured boot status summary (always shown before CLI / one-shot / desktop).
    print_boot_status_report(io, _BOOT_STATUS)

    if _args.serve:
        try:
            if handles is None:
                raise SystemExit(1)
            api_server, api_thread = handles
            while core.running and api_thread.is_alive() and not service_stop_requested:
                api_thread.join(timeout=1)
            if core.running and not api_server.started:
                raise SystemExit(1)
        except KeyboardInterrupt:
            pass
        finally:
            if core.running:
                RUNTIME_LOGGER.info("Service shutdown requested", event="shutdown", component="main")
                core.shutdown()
        return 0

    # ── One-shot mode: run a single command then exit ─────────────────────────
    one_shot = getattr(_args, "one_shot", None)
    if one_shot is not None:
        cmd = one_shot.strip()
        try:
            cmd_lower = cmd.lower()
            if cmd_lower in ("help",):
                response = core.help_text()
            elif core.router:
                response = core.router.process(cmd)
            else:
                response = core.handle(cmd)
            io.out(response)
        except Exception as exc:
            io.error(f"[ONE-SHOT ERROR] {exc}")
            traceback.print_exc()
        finally:
            try:
                core.shutdown()
            except Exception:
                pass
        sys.exit(0)

    # ── Primary UI: managed via orchestrator, legacy Tk desktop, or niblit-ui ─
    io.out(f"{timestamp()} [INSTRUMENT] Checking _should_launch_desktop()", flush=True)
    sys.stdout.flush()
    _should_launch = _should_launch_desktop(_args)
    io.out(f"{timestamp()} [INSTRUMENT] _should_launch_desktop() returned: {_should_launch}", flush=True)
    sys.stdout.flush()
    if _should_launch:
        if _should_launch_legacy_desktop(_args):
            try:
                io.out(f"{timestamp()} [INSTRUMENT] Calling launch_desktop_shell()", flush=True)
                sys.stdout.flush()
                from modules.desktop_runtime_shell import launch_desktop_shell

                launched = launch_desktop_shell(core=core, io=io)
                if launched:
                    io.out(f"{timestamp()} ✅ Niblit Runtime Fully Operational")
                    try:
                        core.shutdown()
                    except Exception:
                        pass
                    return 0
            except Exception as _ui_exc:
                io.error(
                    f"{timestamp()} [LEGACY DESKTOP UI ERROR] {_ui_exc} — "
                    "trying managed UI or CLI"
                )
        else:
            _log_managed_ui_diagnostics(io)
            io.out(f"{timestamp()} [INSTRUMENT] Calling launch_primary_ui()", flush=True)
            sys.stdout.flush()
            try:
                from modules.niblit_ui_launcher import launch_primary_ui

                ui_result = launch_primary_ui(
                    core,
                    io=io,
                    on_status=lambda msg: io.out(f"{timestamp()} {msg}"),
                )
                if ui_result.success:
                    # Capability-aware wording: only claim "fully operational" when
                    # the trading runtime is actually ready.
                    _trading_ready = (
                        ui_result.mode in ("active", "live")
                        and ui_result.readiness.get("trading") == "ready"
                        and all(
                            item.get("status") == "success"
                            for item in getattr(core, "_staged_bootstrap_report", {}).values()
                        )
                    )
                    if _trading_ready:
                        io.out(f"{timestamp()} ✅ Niblit Runtime Fully Operational")
                    else:
                        io.out(
                            f"{timestamp()} ✅ Niblit Runtime Operational "
                            f"(API ready; see boot status for degraded services)"
                        )
                    _BOOT_STATUS.sidecar_status = getattr(_BOOT_STATUS, "sidecar_status", "active")
                    try:
                        io.out(f"{timestamp()} [INSTRUMENT] About to call ui_result.wait()", flush=True)
                        sys.stdout.flush()
                        from modules.runtime_lifecycle import enable_fault_diagnostics, event
                        enable_fault_diagnostics()
                        event("core_ui_lifecycle_entered")
                        exit_code = ui_result.wait()
                        io.out(f"{timestamp()} [INSTRUMENT] ui_result.wait() returned: {exit_code}", flush=True)
                        sys.stdout.flush()
                    finally:
                        from modules.runtime_lifecycle import event
                        event("core_shutdown_after_ui",reason="ui_wait_finally")
                        ui_result.terminate()
                        try:
                            core.shutdown()
                        except Exception:
                            pass
                    return exit_code
                else:
                    from modules.niblit_ui_launcher import finish_failed_packaged_ui
                    if finish_failed_packaged_ui(ui_result, core):
                        io.error(f"{timestamp()} [NIBLIT-UI] Desktop closed or unavailable; owned cleanup requested. See startup diagnostics.")
                        return 1
                    io.error(
                        f"{timestamp()} [NIBLIT-UI] {ui_result.message or 'launch failed'} "
                        "— falling back to CLI (backend API may still be running)"
                    )
            except Exception as _ui_exc:
                io.error(f"{timestamp()} [NIBLIT-UI ERROR] {_ui_exc} — falling back to CLI")

    # ── Interactive shell (CLI fallback) ─────────────────────────────────────
    io.out(f"{timestamp()} [INSTRUMENT] About to call run_shell()", flush=True)
    sys.stdout.flush()
    try:
        run_shell(core, io)
    except Exception as e:
        print(f"{timestamp()} [FATAL] {e}", file=sys.stderr)
        traceback.print_exc()
    finally:
        # Last-resort shutdown: if run_shell exited without calling
        # core.shutdown() (e.g. an unhandled exception escaped), ensure
        # background threads and the autonomous engine are stopped so the
        # process can exit cleanly and all DB writes are flushed.
        if _active_core is not None and getattr(_active_core, "running", False):
            try:
                _active_core.shutdown()
            except Exception:
                pass
        # Clean up the sidecar socket so it doesn't leave a stale file
        try:
            from modules.niblit_sidecar import stop_sidecar as _stop_sidecar
            _stop_sidecar()
        except Exception:
            pass

    return 0


def _stop_owned_runtime_dependencies():
    """Release only this frozen launcher's supervisor-owned services."""
    if not getattr(sys, "frozen", False):
        return
    try:
        from modules.multi_repo_orchestrator import get_multi_repo_orchestrator
        get_multi_repo_orchestrator().stop_managed_repositories()
    except Exception:
        logging.getLogger(__name__).exception("Owned runtime dependency cleanup failed")


if __name__ == "__main__":
    try:
        main()
    finally:
        # Includes one-shot and failed-boot exits, not just the shell path.
        shutdown_started = time.monotonic()
        try:
            from modules.niblit_sidecar import stop_sidecar
            stop_sidecar()
        finally:
            _stop_owned_runtime_dependencies()
        RUNTIME_LOGGER.info("Main cleanup finished", event="shutdown", component="main",
                            elapsed_seconds=round(time.monotonic() - shutdown_started, 3),
                            state="cleanup_complete")

