"""modules/core_tool_runtime.py - Phase 5C governed tool runtime for Core.

Composition module: builds THE configured LlmToolLoop for the canonical Core
inference boundary (server.py /v1/inference/chat) and wires the EXISTING
governed capabilities onto it:

    runtime_status           NiblitToolExecutor (loop default)
    web_search / web_fetch   register_research_tools (Phase 5A/5B)
    trading_runtime_status   register_trading (read-only, real getter)
    run_research             bounded ResearchOrchestrator trigger (Phase 5C)

No new search / persistence / inference surface is created here:
- promoted knowledge persists via the TieredKnowledgeSystem singleton bound
  to ``core.db`` (the same authority AutonomousLearningEngine uses),
- lifecycle events publish via the process EventBus,
- trading stays strictly read-only via the real
  ``core.trading_runtime_manager`` (None -> truthful "unavailable").

The model never gains execution authority: every call is schema-validated by
LlmToolLoop and dispatched only to the read-only capabilities above.
"""

from __future__ import annotations

import json
import logging
import threading
import contextvars
import hashlib
import secrets
import time
from pathlib import Path
from contextlib import contextmanager
from typing import Any, Callable, Dict, Mapping, Optional

from modules.event_bus import get_event_bus
from modules.llm_tool_loop import LlmToolLoop
from modules.command_surface_audit import (
    READ_ONLY as AUDIT_READ_ONLY,
    SIDE_LOW as AUDIT_SIDE_LOW,
    SIDE_NONE as AUDIT_SIDE_NONE,
    VARIANT_SPELLINGS,
    build_original_surface as build_original_surface_audit,
    canonical_id as audit_canonical_id,
)
from modules.research_orchestrator import (
    DEFAULT_MAX_FETCHES,
    DEFAULT_MAX_ROUNDS,
    DEFAULT_MAX_SEARCHES,
    ResearchOrchestrator,
    register_research_tools,
)
from modules.tiered_knowledge_system import get_tiered_knowledge_system
from modules.trading_read_tools import register as register_trading
from modules.browser.tools import register_browser_tools

log = logging.getLogger("Niblit.CoreToolRuntime")

RUN_RESEARCH_FUNCTION_SCHEMA = {
    "type": "function",
    "function": {
        "name": "run_research",
        "description": (
            "Run one bounded LLM-supervised research cycle on a topic: "
            "governed web search + fetch, evidence audit, deterministic "
            "promotion gate, and (on approval) tiered-knowledge persistence "
            "with a recall proof. Read-only for the runtime; persists only "
            "promoted knowledge through the canonical store."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "topic": {"type": "string"},
                "max_searches": {"type": "integer"},
                "max_fetches": {"type": "integer"},
                "max_rounds": {"type": "integer"},
            },
            "required": ["topic"],
            "additionalProperties": False,
        },
    },
}

# Hard structural caps - the model can lower budgets, never raise them.
HARD_CAP_SEARCHES = 4
HARD_CAP_FETCHES = 6
HARD_CAP_ROUNDS = 3

RUN_LEARNING_SCHEMA = {'type':'function','function':{
    'name':'run_learning','description':'Bounded existing phased learning: scalar workspace declarations or explicitly approved public-source excerpts. No automatic truth promotion or training.',
    'parameters':{'type':'object','additionalProperties':False,'properties':{
        'objective':{'type':'string','minLength':3,'maxLength':500},
        'subject':{'type':'string','minLength':3,'maxLength':120},
        'profile':{'type':'string','enum':['public_sources']},
        'permitted_actions':{'type':'array','items':{'type':'string','enum':['recall','read_workspace','fetch_public','store_observations']},'maxItems':3},
        'sources':{'type':'array','minItems':1,'maxItems':4,'items':{'type':'object','additionalProperties':False,'properties':{
            'kind':{'type':'string','enum':['workspace_json','public_web','public_search']},'path':{'type':'string','maxLength':300},
            'url':{'type':'string','maxLength':1500},
            'fields':{'type':'array','minItems':1,'maxItems':8,'items':{'type':'string','maxLength':61}}},'required':['kind']}},
        'max_seconds':{'type':'integer','minimum':1,'maximum':30},
        'max_research_calls':{'type':'integer','minimum':0,'maximum':4},
        'max_accepted_records':{'type':'integer','minimum':1,'maximum':8}},
        'required':['objective','subject','permitted_actions','sources','max_seconds','max_research_calls','max_accepted_records']}}}


_LEARNING_JOB = contextvars.ContextVar('niblit_learning_job', default=None)

# The authenticated principal and workspace for one Core dispatch. Context-
# local so a request cannot inherit another request's identity.
COMMAND_SCOPE: contextvars.ContextVar[Dict[str, Any]] = contextvars.ContextVar(
    "niblit_command_scope", default={})


@contextmanager
def command_scope(*, workspace_id: str = "", actor_id: str = "",
                  request_id: str = "",
                  principal_context: Mapping[str, Any] | None = None,
                  approval_id: str | None = None):
    """Bind Core-authenticated identity and execution metadata for one dispatch.

    Nested scopes preserve the verified principal and approval reference unless
    a trusted caller explicitly replaces them. actor_id remains an audit label;
    the PDP must resolve authority only from principal_context.
    """
    current = dict(COMMAND_SCOPE.get() or {})
    current.update({
        "workspace_id": str(workspace_id or current.get("workspace_id") or "").strip(),
        "actor_id": str(actor_id or current.get("actor_id") or "").strip(),
        "request_id": str(request_id or current.get("request_id") or "").strip(),
    })
    if principal_context is not None:
        current["principal_context"] = dict(principal_context)
        current["actor_id"] = str(principal_context.get("principal_id") or "").strip()
    if approval_id is not None:
        current["approval_id"] = str(approval_id or "").strip()
    token = COMMAND_SCOPE.set(current)
    try:
        yield
    finally:
        COMMAND_SCOPE.reset(token)


def current_command_scope() -> Dict[str, Any]:
    """The active Core dispatch context, or an empty mapping outside dispatch."""
    return dict(COMMAND_SCOPE.get() or {})


_LEARNING_JOBS = {}
_LEARNING_JOBS_LOCK = threading.RLock()


class LearningRequestJob:
    """Request lifecycle for the existing single-flight learner; not a worker."""
    def __init__(self, job_id, owner, gateway, scope):
        import os, psutil
        self.job_id, self.owner, self.gateway, self.scope = job_id, owner, gateway, scope
        self.cancelled=threading.Event(); self.done=threading.Event(); self.gate=threading.RLock()
        self.state='running';self.phase='admitted';self.started=time.time();self.reason=None
        self.cancel_requested_at=None;self.finished_at=None
        self.executor_pid=os.getpid();self.process_started=psutil.Process().create_time()
        self.calls=[];self.result=None
        self.record()

    def public(self):
        return {'job_id':self.job_id,'status':self.state,'phase':self.phase,'started_at':self.started,
                'accepted_records':len((self.result or {}).get('accepted',[])),
                'cancel_requested_at':self.cancel_requested_at,'finished_at':self.finished_at,
                'executor_pid':self.executor_pid,'process_started':self.process_started,
                'reason':self.reason,'tool_calls':list(self.calls),'terminal':self.done.is_set(),
                'commit_policy':'Valid observations committed before cancellation are retained; no new stage or commit after cancellation acknowledgment.'}

    def record(self):
        with self.gateway.db() as db:
            self.gateway.audit(db,'research.job',self.job_id,**self.scope,
                owner=self.owner,job={**self.public(),'terminal':self.state not in {'running','cancellation_requested'}})

    def request_cancel(self, reason):
        # A commit already holding this gate completes before cancellation is
        # received. In-flight I/O may drain, but cannot admit another stage.
        with self.gate:
            if not self.done.is_set() and not self.cancelled.is_set():
                self.cancel_requested_at=time.time()
                self.cancelled.set();self.state='cancellation_requested';self.reason=reason
                self.record()
        return self.public()

    def stage(self, name):
        if (name.startswith('tool:') or name=='commit_validated_observation') and not _permission_manager().check('command.run_learning'):
            self.request_cancel('learning_permission_revoked')
            return False
        self.phase=name
        if name.startswith('tool:'):self.calls.append({'tool':name[5:],'started_at':time.time()})
        self.record()
        return True

    def finish(self, result=None, error=None):
        with self.gate:
            self.result=result
            status=(result or {}).get('status','failed')
            self.state='cancelled' if self.cancelled.is_set() else status
            self.phase='released';self.reason=self.reason or error
            self.finished_at=time.time()
            # Persist terminal state before callers can acknowledge completion.
            try:self.record()
            finally:self.done.set()


def _learning_scope():
    import os
    return {'namespace':os.getenv('NIBLIT_MEMORY_LAB_NAMESPACE','desktop'),
            'principal':os.getenv('NIBLIT_MEMORY_LAB_PRINCIPAL','desktop_operator')}


def _learning_owner(session, scope):
    if not isinstance(session,str) or not 32<=len(session)<=128:
        raise PermissionError('research session required')
    return hashlib.sha256(json.dumps([scope,session],sort_keys=True).encode()).hexdigest()


def begin_learning_job(job_id, session):
    from modules.memory_laboratory.context import runtime_gateway
    import re
    if not re.fullmatch(r'[A-Za-z0-9-]{16,80}',job_id or ''):raise ValueError('invalid job identity')
    gateway=runtime_gateway();scope=_learning_scope();owner=_learning_owner(session,scope)
    if gateway is None:raise ValueError('canonical memory unavailable')
    if not _permission_manager().check('command.run_learning'):raise PermissionError('learning permission denied')
    gateway.require('read',**scope);gateway.require('ingest',**scope)
    with _LEARNING_JOBS_LOCK:
        with gateway.db() as db:
            old=db.execute("SELECT 1 FROM audit WHERE action='research.job' AND record_id=? LIMIT 1",(job_id,)).fetchone()
        if job_id in _LEARNING_JOBS or old:raise ValueError('research job identity already used')
        # Retain only bounded terminal state in RAM; durable receipts use audit.
        for key in list(_LEARNING_JOBS):
            if len(_LEARNING_JOBS)<32:break
            if _LEARNING_JOBS[key].done.is_set():_LEARNING_JOBS.pop(key)
        if len(_LEARNING_JOBS)>=32:raise ValueError('research job capacity reached')
        job=LearningRequestJob(job_id,owner,gateway,scope);_LEARNING_JOBS[job_id]=job
    return job


def learning_job_status(job_id, session, *, cancel=False):
    from modules.memory_laboratory.context import runtime_gateway
    scope=_learning_scope();owner=_learning_owner(session,scope)
    with _LEARNING_JOBS_LOCK:job=_LEARNING_JOBS.get(job_id)
    if job:
        if not secrets.compare_digest(owner,job.owner):raise PermissionError('research session denied')
        if not cancel:job.gateway.require('read',**scope)
        if cancel:
            # An owner may stop its admitted work even after start permission
            # is revoked. This grants no new execution or memory access.
            job.request_cancel('operator_stop')
        return job,job.public()
    gateway=runtime_gateway()
    if gateway is None:raise ValueError('canonical memory unavailable')
    gateway.require('read',**scope)
    with gateway.db() as db:
        row=db.execute("""SELECT metadata FROM audit WHERE action='research.job' AND record_id=?
            AND json_extract(metadata,'$.namespace')=? AND json_extract(metadata,'$.principal')=?
            ORDER BY seq DESC LIMIT 1""",(job_id,scope['namespace'],scope['principal'])).fetchone()
    if not row:raise LookupError('research job unavailable')
    stored=json.loads(row['metadata'])
    if not secrets.compare_digest(owner,stored['owner']):raise PermissionError('research session denied')
    receipt=stored['job']
    if not receipt.get('terminal'):
        import psutil
        try:
            alive=abs(psutil.Process(receipt['executor_pid']).create_time()-receipt['process_started'])<.01
        except psutil.NoSuchProcess:alive=False
        except (psutil.Error,KeyError):alive=True
        receipt={**receipt,'status':'owner_unavailable' if alive else 'interrupted',
                 'phase':'owner_not_local' if alive else 'process_restarted','terminal':not alive}
    return None,receipt


@contextmanager
def learning_job_context(job):
    token=_LEARNING_JOB.set(job)
    try:yield
    finally:_LEARNING_JOB.reset(token)


def run_learning_capability(loop, core_getter, **request):
    import os
    from modules.memory_laboratory.context import runtime_gateway
    from modules.phased_research_engine import get_phased_research_engine
    gateway = runtime_gateway()
    if gateway is None:
        return {'error':'canonical_memory_unavailable; no learning executed'}
    scope = {'namespace':os.getenv('NIBLIT_MEMORY_LAB_NAMESPACE','desktop'),
             'principal':os.getenv('NIBLIT_MEMORY_LAB_PRINCIPAL','desktop_operator')}
    core = core_getter()
    engine = get_phased_research_engine(knowledge_db=getattr(core,'db',None))
    if not _RESEARCH_LOCK.acquire(blocking=False):
        return {'error':'existing_research_run_in_progress'}
    try:
        return engine.research_governed(request,loop=loop,gateway=gateway,scope=scope,control=_LEARNING_JOB.get())
    except PermissionError as exc:
        from modules.llm_tool_loop import ToolAuthorizationError
        raise ToolAuthorizationError('Learning memory permission denied') from exc
    except ValueError as exc:
        from modules.llm_tool_loop import ToolCallError
        raise ToolCallError('Invalid bounded learning request') from exc
    finally:
        _RESEARCH_LOCK.release()


def recall_learning_capability(subject):
    import os
    from modules.memory_laboratory.context import runtime_gateway
    gateway=runtime_gateway()
    if gateway is None:return {'error':'canonical_memory_unavailable'}
    return gateway.learning_facts(subject,namespace=os.getenv('NIBLIT_MEMORY_LAB_NAMESPACE','desktop'),
        principal=os.getenv('NIBLIT_MEMORY_LAB_PRINCIPAL','desktop_operator'))

_RESEARCH_LOCK = threading.Lock()
_loop_singleton: Optional[LlmToolLoop] = None
_loop_lock = threading.RLock()
_singleton_core_getter: Optional[Callable] = None


def _get_singleton_core() -> Any:
    """Resolve Core through the provider most recently supplied by the host."""
    getter = _singleton_core_getter
    if not callable(getter):
        return None
    try:
        return getter()
    except Exception:
        log.debug("Core provider failed", exc_info=True)
        return None


def _clamped_budget(value: Any, default: int, cap: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(1, min(parsed, cap))


def run_research_capability(loop: LlmToolLoop, core_getter: Callable,
                            arguments: Dict[str, Any]) -> Dict[str, Any]:
    """Governed run_research trigger (single-flight, hard-capped)."""
    topic = str(arguments.get("topic") or "").strip()
    if not topic:
        return {"error": "missing_topic"}

    if not _RESEARCH_LOCK.acquire(blocking=False):
        return {"error": "research_run_in_progress",
                "detail": "one bounded research run at a time"}
    try:
        core = core_getter() if callable(core_getter) else None
        store = get_tiered_knowledge_system(
            knowledge_db=getattr(core, "db", None))
        orchestrator = ResearchOrchestrator(
            loop=loop,
            knowledge_store=store,
            event_bus=get_event_bus(),
            max_searches=_clamped_budget(arguments.get("max_searches"),
                                         DEFAULT_MAX_SEARCHES,
                                         HARD_CAP_SEARCHES),
            max_fetches=_clamped_budget(arguments.get("max_fetches"),
                                        DEFAULT_MAX_FETCHES,
                                        HARD_CAP_FETCHES),
            max_rounds=_clamped_budget(arguments.get("max_rounds"),
                                       DEFAULT_MAX_ROUNDS,
                                       HARD_CAP_ROUNDS),
            results_per_query=2,
        )
        result = orchestrator.run(topic)
        artifact = result.artifact()
        # Compact tool result (token-bounded); the full artifact stays in the
        # events/logs and in the store itself, never fabricated here.
        return {
            "topic": topic,
            "promotion": artifact["promotion"],
            "stored": artifact["stored"],
            "recall": artifact["recall"],
            "usage": artifact["usage"],
            "errors": artifact["errors"],
            "claims": artifact["candidate"]["learned_claims"][:5],
            "event_types": [e["type"] for e in artifact["events"]],
        }
    except Exception as exc:  # structured failure, never raise into the loop
        log.warning("[CoreToolRuntime] run_research failed: %s", exc)
        return {"error": f"research_failed: {exc}"}
    finally:
        _RESEARCH_LOCK.release()


# ---------------------------------------------------------------------------
# Phase 5D: governed workspace capabilities (list/search/read/write/edit)
# and the bounded test runner.
# ---------------------------------------------------------------------------

WORKSPACE_FUNCTION_SCHEMAS: Dict[str, Dict[str, Any]] = {
    "workspace_list": {
        "type": "function",
        "function": {
            "name": "workspace_list",
            "description": (
                "List one directory level of the authorized Niblit workspace "
                "with real file metadata (size, modified time, type). "
                "Read-only."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string",
                             "description": "directory path relative to the "
                                            "workspace root (e.g. modules)"},
                    "max_entries": {"type": "integer"},
                },
                "required": [],
                "additionalProperties": False,
            },
        },
    },
    "workspace_search": {
        "type": "function",
        "function": {
            "name": "workspace_search",
            "description": (
                "Search real workspace file names AND file contents for a "
                "query (bounded grep with line numbers). Read-only."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "path": {"type": "string",
                             "description": "optional subdirectory to scope "
                                            "the search"},
                    "max_results": {"type": "integer"},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
    "workspace_read": {
        "type": "function",
        "function": {
            "name": "workspace_read",
            "description": (
                "Read the REAL content of a workspace text/code file "
                "(e.g. .py/.md/.json) through the same renderer authority "
                "the UI file tab uses. Never a summary. Read-only."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "max_chars": {"type": "integer"},
                },
                "required": ["path"],
                "additionalProperties": False,
            },
        },
    },
    "workspace_read_pdf": {
        "type": "function",
        "function": {
            "name": "workspace_read_pdf",
            "description": (
                "Extract bounded text with page numbers from a PDF inside "
                "the authorized workspace. Read-only; image-only PDFs "
                "require OCR and are reported as such."
            ),
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
                "additionalProperties": False,
            },
        },
    },
    "workspace_inspect_python": {
        "type": "function",
        "function": {
            "name": "workspace_inspect_python",
            "description": (
                "Parse an authorized Python file without executing it. Returns "
                "its module docstring, imports, classes, functions, methods, "
                "and source line ranges. Read-only."
            ),
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
                "additionalProperties": False,
            },
        },
    },
    "workspace_write": {
        "type": "function",
        "function": {
            "name": "workspace_write",
            "description": (
                "Create or overwrite a workspace text/code file. Automatic "
                "backup of any replaced file is kept. Bounded to the "
                "authorized workspace; forbidden for secrets."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
                "additionalProperties": False,
            },
        },
    },
    "workspace_write_spreadsheet": {
        "type": "function",
        "function": {
            "name": "workspace_write_spreadsheet",
            "description": (
                "Create and read-back verify an Excel (.xlsx) or CSV (.csv) "
                "template or schedule inside the selected designated workspace. "
                "Never overwrite an existing file; choose a new relative filename. "
                "Returns a SHA-256 and audit receipt. Mutation requires one-time approval."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative filename in the workspace, e.g. weekly_training_schedule.xlsx"},
                    "headers": {"type": "array", "items": {"type": "string"}},
                    "rows": {"type": "array", "items": {"type": "array", "items": {"type": "string"}}},
                    "sheet_name": {"type": "string", "default": "Sheet1"},
                },
                "required": ["path", "headers", "rows"],
                "additionalProperties": False,
            },
        },
    },
    "workspace_write_pdf": {
        "type": "function",
        "function": {
            "name": "workspace_write_pdf",
            "description": (
                "Create a .pdf document inside the designated workspace with "
                "optional title, body content, and structured sections."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative PDF path inside the workspace, e.g. reports/summary.pdf",
                    },
                    "title": {"type": "string"},
                    "content": {"type": "string"},
                    "sections": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "heading": {"type": "string"},
                                "body": {"type": "string"},
                            },
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["path"],
                "additionalProperties": False,
            },
        },
    },
    "workspace_edit": {
        "type": "function",
        "function": {
            "name": "workspace_edit",
            "description": (
                "Patch a workspace file by replacing an exact snippet that "
                "must occur exactly once (old_text -> new_text). Automatic "
                "backup kept. Preferred over full-file writes."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "old_text": {"type": "string"},
                    "new_text": {"type": "string"},
                },
                "required": ["path", "old_text", "new_text"],
                "additionalProperties": False,
            },
        },
    },
    "run_tests": {
        "type": "function",
        "function": {
            "name": "run_tests",
            "description": (
                "Run pytest on ONE test file inside the workspace with a "
                "fixed, bounded command (no arbitrary commands). Returns "
                "pass/fail plus a truncated output tail."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "test_path": {"type": "string"},
                    "timeout": {"type": "integer"},
                },
                "required": ["test_path"],
                "additionalProperties": False,
            },
        },
    },
    "workspace_read_json": {
        "type": "function",
        "function": {
            "name": "workspace_read_json",
            "description": "Read and parse a JSON file inside the authorized workspace. Read-only.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}, "max_chars": {"type": "integer"}},
                "required": ["path"], "additionalProperties": False,
            },
        },
    },
    "workspace_read_html": {
        "type": "function",
        "function": {
            "name": "workspace_read_html",
            "description": "Extract bounded text, title and links from an HTML file inside the workspace. Read-only.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}, "max_chars": {"type": "integer"}},
                "required": ["path"], "additionalProperties": False,
            },
        },
    },
    "workspace_read_table": {
        "type": "function",
        "function": {
            "name": "workspace_read_table",
            "description": "Read bounded rows from a CSV or XLSX table inside the workspace. Read-only.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}, "max_rows": {"type": "integer"},
                               "max_chars": {"type": "integer"}},
                "required": ["path"], "additionalProperties": False,
            },
        },
    },
    "workspace_map": {
        "type": "function",
        "function": {
            "name": "workspace_map",
            "description": (
                "On-demand bounded map of the configured workspace folders: "
                "paths, titles, headings and links. No writes and no stored index. Read-only."
            ),
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"}, "max_files": {"type": "integer"}},
                "required": [], "additionalProperties": False,
            },
        },
    },
    "memory_map": {
        "type": "function",
        "function": {
            "name": "memory_map",
            "description": (
                "Search saved task summaries and workspace notes in the canonical "
                "memory ledger. Read-only; returns citations and record ids."
            ),
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"},
                               "limit": {"type": "integer"}},
                "required": ["query"], "additionalProperties": False,
            },
        },
    },
    "memory_remember_approved": {
        "type": "function",
        "function": {
            "name": "memory_remember_approved",
            "description": (
                "Request or apply an approval-gated write of one task summary or "
                "workspace note to the canonical memory ledger. Omit approval_id "
                "to request a one-time Core operator approval bound to the exact "
                "arguments; retry the same call with approval_id after approval."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "subject": {"type": "string", "minLength": 1, "maxLength": 200},
                    "content": {"type": "string", "minLength": 1, "maxLength": 16000},
                    "kind": {"type": "string", "enum": ["task_summary", "workspace_note"]},
                    "sources": {"type": "array", "items": {"type": "string"}},
                    "approval_id": {"type": "string", "maxLength": 256},
                },
                "required": ["subject", "content"], "additionalProperties": False,
            },
        },
    },
    "market_desk_read": {
        "type": "function",
        "function": {
            "name": "market_desk_read",
            "description": (
                "Read the governed Market Desk overview snapshot. Read-only; never "
                "places, sizes, approves or changes an order."
            ),
            "parameters": {
                "type": "object", "properties": {},
                "required": [], "additionalProperties": False,
            },
        },
    },
    "memory_remember": {
        "type": "function",
        "function": {
            "name": "memory_remember",
            "description": (
                "Save a model-written task summary or workspace note to the canonical "
                "memory ledger with provenance. Deletable through the same memory API."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "subject": {"type": "string"},
                    "content": {"type": "string"},
                    "kind": {"type": "string", "enum": ["task_summary", "workspace_note"]},
                    "sources": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["subject", "content"], "additionalProperties": False,
            },
        },
    },
}


def register_workspace_tools(loop: LlmToolLoop) -> None:
    """Register the governed workspace capabilities on the loop."""
    from modules import workspace_tools as wt

    loop.register_capability(
        "workspace_list",
        lambda **arguments: wt.list_workspace(
            sub_path=str(arguments.get("path", "") or ""),
            max_entries=arguments.get("max_entries"),
            event_bus=get_event_bus(),
        ),
        WORKSPACE_FUNCTION_SCHEMAS["workspace_list"],
    )
    loop.register_capability(
        "workspace_search",
        lambda **arguments: wt.search_workspace(
            query=str(arguments.get("query", "")),
            sub_path=str(arguments.get("path", "") or ""),
            max_results=arguments.get("max_results"),
            event_bus=get_event_bus(),
        ),
        WORKSPACE_FUNCTION_SCHEMAS["workspace_search"],
    )
    loop.register_capability(
        "workspace_read",
        lambda **arguments: wt.read_workspace(
            rel_path=str(arguments.get("path", "")),
            max_chars=arguments.get("max_chars"),
            event_bus=get_event_bus(),
        ),
        WORKSPACE_FUNCTION_SCHEMAS["workspace_read"],
    )
    loop.register_capability(
        "workspace_read_pdf",
        lambda **arguments: wt.read_workspace_pdf(
            rel_path=str(arguments.get("path", "")),
            event_bus=get_event_bus(),
        ),
        WORKSPACE_FUNCTION_SCHEMAS["workspace_read_pdf"],
    )
    loop.register_capability(
        "workspace_inspect_python",
        lambda **arguments: wt.inspect_python_workspace(
            rel_path=str(arguments.get("path", "")),
            event_bus=get_event_bus(),
        ),
        WORKSPACE_FUNCTION_SCHEMAS["workspace_inspect_python"],
    )
    loop.register_capability(
        "workspace_write",
        lambda **arguments: wt.write_workspace(
            rel_path=str(arguments.get("path", "")),
            content=str(arguments.get("content", "")),
            event_bus=get_event_bus(),
        ),
        WORKSPACE_FUNCTION_SCHEMAS["workspace_write"],
    )
    loop.register_capability(
        "workspace_write_spreadsheet",
        lambda **arguments: wt.write_workspace_spreadsheet(
            rel_path=str(arguments.get("path", "")),
            headers=list(arguments.get("headers") or []),
            rows=list(arguments.get("rows") or []),
            sheet_name=str(arguments.get("sheet_name") or "Sheet1"),
            event_bus=get_event_bus(),
        ),
        WORKSPACE_FUNCTION_SCHEMAS["workspace_write_spreadsheet"],
        metadata={
            "provider": "niblit_core",
            "scope": "workspace_filesystem",
            "category": "workspace artifact creation",
            "keywords": [
                "spreadsheet", "excel", "xlsx", "csv", "workbook",
                "schedule", "training plan", "study plan", "weekly planner",
                "template", "worksheet", "create file",
            ],
        },
    )
    loop.register_capability(
        "workspace_write_pdf",
        lambda **arguments: wt.write_workspace_pdf(
            rel_path=str(arguments.get("path", "")),
            title=str(arguments.get("title") or ""),
            content=str(arguments.get("content") or ""),
            sections=list(arguments.get("sections") or []),
            event_bus=get_event_bus(),
        ),
        WORKSPACE_FUNCTION_SCHEMAS["workspace_write_pdf"],
    )
    loop.register_capability(
        "workspace_edit",
        lambda **arguments: wt.edit_workspace(
            rel_path=str(arguments.get("path", "")),
            old_text=str(arguments.get("old_text", "")),
            new_text=str(arguments.get("new_text", "")),
            event_bus=get_event_bus(),
        ),
        WORKSPACE_FUNCTION_SCHEMAS["workspace_edit"],
    )
    loop.register_capability(
        "run_tests",
        lambda **arguments: wt.run_tests(
            test_path=str(arguments.get("test_path", "")),
            timeout=arguments.get("timeout"),
            event_bus=get_event_bus(),
        ),
        WORKSPACE_FUNCTION_SCHEMAS["run_tests"],
    )
    loop.register_capability(
        "workspace_read_json",
        lambda **arguments: wt.read_workspace_json(
            rel_path=str(arguments.get("path", "")),
            max_chars=arguments.get("max_chars"),
            event_bus=get_event_bus(),
        ),
        WORKSPACE_FUNCTION_SCHEMAS["workspace_read_json"],
    )
    loop.register_capability(
        "workspace_read_html",
        lambda **arguments: wt.read_workspace_html(
            rel_path=str(arguments.get("path", "")),
            max_chars=arguments.get("max_chars"),
            event_bus=get_event_bus(),
        ),
        WORKSPACE_FUNCTION_SCHEMAS["workspace_read_html"],
    )
    loop.register_capability(
        "workspace_read_table",
        lambda **arguments: wt.read_workspace_table(
            rel_path=str(arguments.get("path", "")),
            max_rows=arguments.get("max_rows"),
            max_chars=arguments.get("max_chars"),
            event_bus=get_event_bus(),
        ),
        WORKSPACE_FUNCTION_SCHEMAS["workspace_read_table"],
    )
    from modules.workspace_map import build_workspace_map
    loop.register_capability(
        "workspace_map",
        lambda **arguments: build_workspace_map(
            query=str(arguments.get("query", "") or ""),
            max_files=arguments.get("max_files") or 600,
        ),
        WORKSPACE_FUNCTION_SCHEMAS["workspace_map"],
    )

    def _remember(**arguments):
        import uuid
        from modules.core_tool_runtime import current_command_scope
        from modules.native_evidence_learning import NativeMemoryBridge
        scope = current_command_scope()
        request_id = str(scope.get("request_id") or uuid.uuid4().hex)[:100]
        kind = str(arguments.get("kind") or "task_summary")
        return NativeMemoryBridge().write_note(
            request_id=request_id + "-summary",
            source="memory_remember",
            model="local",
            kind=kind,
            subject=str(arguments.get("subject", ""))[:200],
            content=str(arguments.get("content", "")),
            sources=list(arguments.get("sources") or []),
        )

    loop.register_capability(
        "memory_remember", _remember,
        WORKSPACE_FUNCTION_SCHEMAS["memory_remember"],
    )
    loop.register_capability(
        "memory_map",
        lambda **arguments: __import__(
            "modules.native_evidence_learning", fromlist=["NativeMemoryBridge"]
        ).NativeMemoryBridge().memory_map(
            query=str(arguments.get("query", "")),
            limit=arguments.get("limit") or 5,
        ),
        WORKSPACE_FUNCTION_SCHEMAS["memory_map"],
    )

# ---------------------------------------------------------------------------
# Phase 5F: restored ORIGINAL Niblit knowledge commands (source-traced).
# ---------------------------------------------------------------------------
# Original surface (niblit_core.py COMMANDS list + command_registry.register):
#     "memory"          -> db.recent_interactions(50)      (register @2668)
#     "recall <query>"  -> db.recall(query, limit=8)       (_cmd_recall @3340)
#     "acquired data"   -> db.get_acquired_data(cat, 20)   (_cmd_acquired_data @3373)
#     "knowledge stats" -> db.get_knowledge_summary()      (_cmd_knowledge_stats @3415)
# All four are READ-ONLY against the real KnowledgeDB bound at ``core.db``.
# They are registered on the SAME governed LlmToolLoop — no second executor.

KNOWLEDGE_FUNCTION_SCHEMAS: Dict[str, Dict[str, Any]] = {
    "recall": {
        "type": "function",
        "function": {
            "name": "recall",
            "description": (
                "Recall acquired data from KnowledgeDB matching a query. "
                "Read-only."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "limit": {"type": "integer",
                              "description": "max entries (default 8)"},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
    "acquired_data": {
        "type": "function",
        "function": {
            "name": "acquired_data",
            "description": (
                "Show acquired data stored in KnowledgeDB, optionally "
                "filtered by category (research|ideas|code|reflection). "
                "Read-only."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "category": {"type": "string"},
                    "limit": {"type": "integer",
                              "description": "max entries (default 20)"},
                },
                "required": [],
                "additionalProperties": False,
            },
        },
    },
    "knowledge_stats": {
        "type": "function",
        "function": {
            "name": "knowledge_stats",
            "description": (
                "KnowledgeDB statistics: fact counts, top tags, ALE step "
                "breakdown"
            ),
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
                "additionalProperties": False,
            },
        },
    },
    "memory": {
        "type": "function",
        "function": {
            "name": "memory",
            "description": "Show recent interaction memory entries",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer",
                              "description": "max entries (default 50)"},
                },
                "required": [],
                "additionalProperties": False,
            },
        },
    },
}


def _safe_db(core_getter: Callable) -> Any:
    """Return the real KnowledgeDB (``core.db``) or None — never a substitute."""
    try:
        core = core_getter() if callable(core_getter) else None
    except Exception:
        return None
    return getattr(core, "db", None)


def knowledge_recall_capability(db: Any, arguments: Dict[str, Any]) -> Dict[str, Any]:
    """Restored original ``recall`` — db.recall(query, limit=8)."""
    if db is None:
        return {"error": "knowledge_db_unavailable"}
    query = str(arguments.get("query") or "").strip()
    if not query:
        return {"error": "missing_query"}
    try:
        raw_limit = arguments.get("limit")
        limit = max(1, min(int(raw_limit), 25)) if raw_limit else 8
        results = db.recall(query, limit=limit)
    except Exception as exc:
        return {"error": f"recall_failed: {exc}"}
    entries = []
    for r in list(results or [])[:limit]:
        if isinstance(r, dict):
            entries.append({
                "key": str(r.get("key", r.get("topic", r.get("time", ""))))[:120],
                "value": str(r.get("value", r.get("input", r.get("text", ""))))[:300],
                "tags": [str(t) for t in (r.get("tags") or [])[:3]],
            })
        else:
            entries.append({"value": str(r)[:300]})
    return {"query": query, "count": len(entries), "entries": entries}


def knowledge_acquired_data_capability(db: Any, arguments: Dict[str, Any]) -> Dict[str, Any]:
    """Restored original ``acquired data`` — db.get_acquired_data(cat, 20)."""
    if db is None:
        return {"error": "knowledge_db_unavailable"}
    category = str(arguments.get("category") or "").strip() or None
    try:
        raw_limit = arguments.get("limit")
        limit = max(1, min(int(raw_limit), 50)) if raw_limit else 20
        data = db.get_acquired_data(category=category, limit=limit)
    except Exception as exc:
        return {"error": f"acquired_data_failed: {exc}"}
    entries = []
    for fact in list(data or [])[:limit]:
        if isinstance(fact, dict):
            entries.append({
                "key": str(fact.get("key", ""))[:80],
                "value": str(fact.get("value", ""))[:300],
                "tags": [str(t) for t in (fact.get("tags") or [])[:3]],
            })
        else:
            entries.append({"value": str(fact)[:300]})
    return {"category": category, "count": len(entries), "entries": entries}


def knowledge_stats_capability(db: Any, _arguments: Dict[str, Any]) -> Dict[str, Any]:
    """Restored original ``knowledge stats`` — db.get_knowledge_summary()."""
    if db is None:
        return {"error": "knowledge_db_unavailable"}
    try:
        summary = db.get_knowledge_summary()
    except Exception as exc:
        return {"error": f"knowledge_stats_failed: {exc}"}
    return {"summary": str(summary)[:4000]}


def memory_recent_capability(db: Any, arguments: Dict[str, Any]) -> Dict[str, Any]:
    """Restored original ``memory`` — db.recent_interactions(50)."""
    if db is None:
        return {"error": "knowledge_db_unavailable"}
    try:
        raw_limit = arguments.get("limit")
        limit = max(1, min(int(raw_limit), 100)) if raw_limit else 50
        entries = db.recent_interactions(limit)
    except Exception as exc:
        return {"error": f"memory_failed: {exc}"}
    items = [str(e)[:300] for e in list(entries or [])[:limit]]
    return {"count": len(items), "entries": items}


def register_knowledge_tools(loop: LlmToolLoop, core_getter: Callable) -> None:
    """Register the restored original knowledge commands on the governed loop."""
    def db_getter() -> Any:
        return _safe_db(core_getter)

    loop.register_capability(
        "recall",
        lambda **arguments: knowledge_recall_capability(db_getter(), arguments),
        KNOWLEDGE_FUNCTION_SCHEMAS["recall"],
    )
    loop.register_capability(
        "acquired_data",
        lambda **arguments: knowledge_acquired_data_capability(db_getter(), arguments),
        KNOWLEDGE_FUNCTION_SCHEMAS["acquired_data"],
    )
    loop.register_capability(
        "knowledge_stats",
        lambda **arguments: knowledge_stats_capability(db_getter(), arguments),
        KNOWLEDGE_FUNCTION_SCHEMAS["knowledge_stats"],
    )
    loop.register_capability(
        "memory",
        lambda **arguments: memory_recent_capability(db_getter(), arguments),
        KNOWLEDGE_FUNCTION_SCHEMAS["memory"],
    )


# ---------------------------------------------------------------------------
# Phase 5G: promoted ORIGINAL read-only commands (evidence-traced, §11)
# ---------------------------------------------------------------------------
# Each entry binds a governed tool name to the ORIGINAL handler that
# niblit_core.py registered. NOTHING is re-implemented: the capability calls the
# SAME handler object Core's own dispatcher calls (core.command_registry) and
# bounds its output. Evidence for every entry lives in
# modules/command_surface_audit.READ_ONLY_EVIDENCE (handler body read during
# Phase 5G-B). Promotion also requires the AST handler scan to find no mutation
# token (enforced by the Phase 5G tests).
#
# requires_attr: core attribute the handler needs (None = always available).
# side_effect_level: AUDIT_SIDE_NONE = pure read; AUDIT_SIDE_LOW = read plus the
# documented, bounded unified-runtime telemetry state write.

MAX_ORIGINAL_OUTPUT_CHARS = 4000

ORIGINAL_READONLY_PROMOTIONS: Dict[str, Dict[str, Any]] = {
    "status": {
        "canonical_id": "status", "category": "Runtime", "args": [],
        "risk_class": AUDIT_READ_ONLY, "side_effect_level": AUDIT_SIDE_NONE,
        "requires_attr": None,
        "evidence": "NiblitCore._cmd_status reads memory/loop/epoch telemetry only",
    },
    "health": {
        "canonical_id": "health", "category": "Runtime", "args": [],
        "risk_class": AUDIT_READ_ONLY, "side_effect_level": AUDIT_SIDE_NONE,
        "requires_attr": None,
        "evidence": "NiblitCore._cmd_health -> health_check() reads component state",
    },
    "metrics": {
        "canonical_id": "metrics", "category": "Runtime", "args": [],
        "risk_class": AUDIT_READ_ONLY, "side_effect_level": AUDIT_SIDE_NONE,
        "requires_attr": None,
        "evidence": "NiblitCore._cmd_metrics reads PerformanceMetrics counters",
    },
    "time": {
        "canonical_id": "time", "category": "Runtime", "args": [],
        "risk_class": AUDIT_READ_ONLY, "side_effect_level": AUDIT_SIDE_NONE,
        "requires_attr": None,
        "evidence": "NiblitCore._cmd_time returns datetime.now()",
    },
    "coherence": {
        "canonical_id": "coherence", "category": "Runtime", "args": [],
        "risk_class": AUDIT_READ_ONLY, "side_effect_level": AUDIT_SIDE_NONE,
        "requires_attr": "_tcl",
        "evidence": "NiblitCore._cmd_coherence reads TCL status()",
    },
    "help": {
        "canonical_id": "help", "category": "Discoverability", "args": [],
        "risk_class": AUDIT_READ_ONLY, "side_effect_level": AUDIT_SIDE_NONE,
        "requires_attr": None,
        "evidence": "NiblitCore._cmd_help returns help_text() from the live registry",
    },
    "dump": {
        "canonical_id": "dump", "category": "Runtime", "args": [],
        "risk_class": AUDIT_READ_ONLY, "side_effect_level": AUDIT_SIDE_NONE,
        "requires_attr": None,
        "evidence": "registry lambda reads _dump_loop_count/_get_memory_count",
    },
    "runtime capabilities": {
        "canonical_id": "runtime_capabilities", "category": "Runtime", "args": [],
        "risk_class": AUDIT_READ_ONLY, "side_effect_level": AUDIT_SIDE_NONE,
        "requires_attr": "command_registry",
        "evidence": "NiblitCore._cmd_runtime_capabilities -> registry.detailed_report()",
    },
    "sa-structure": {
        "canonical_id": "sa_structure", "category": "Structural", "args": [],
        "risk_class": AUDIT_READ_ONLY, "side_effect_level": AUDIT_SIDE_NONE,
        "requires_attr": None,
        "evidence": "structural_awareness.component_report() inventory",
    },
    "sa-threads": {
        "canonical_id": "sa_threads", "category": "Structural", "args": [],
        "risk_class": AUDIT_READ_ONLY, "side_effect_level": AUDIT_SIDE_NONE,
        "requires_attr": None,
        "evidence": "threading.enumerate() snapshot",
    },
    "sa-loops": {
        "canonical_id": "sa_loops", "category": "Structural", "args": [],
        "risk_class": AUDIT_READ_ONLY, "side_effect_level": AUDIT_SIDE_NONE,
        "requires_attr": None,
        "evidence": "structural_awareness.loop_report()",
    },
    "sa-modules": {
        "canonical_id": "sa_modules", "category": "Structural", "args": [],
        "risk_class": AUDIT_READ_ONLY, "side_effect_level": AUDIT_SIDE_NONE,
        "requires_attr": None,
        "evidence": "structural_awareness.module_report()",
    },
    "sa-dashboard": {
        "canonical_id": "sa_dashboard", "category": "Structural", "args": [],
        "risk_class": AUDIT_READ_ONLY, "side_effect_level": AUDIT_SIDE_NONE,
        "requires_attr": None,
        "evidence": "structural_awareness.runtime_dashboard()",
    },
    "sa-resources": {
        "canonical_id": "sa_resources", "category": "Structural", "args": [],
        "risk_class": AUDIT_READ_ONLY, "side_effect_level": AUDIT_SIDE_NONE,
        "requires_attr": None,
        "evidence": "structural_awareness.resource_report()",
    },
    "build summary": {
        "canonical_id": "build_summary", "category": "Build", "args": [],
        "risk_class": AUDIT_READ_ONLY, "side_effect_level": AUDIT_SIDE_NONE,
        "requires_attr": "build_scanner",
        "evidence": "build_scanner.summarize() (read-only directory scan)",
    },
    "build path": {
        "canonical_id": "build_path", "category": "Build", "args": [],
        "risk_class": AUDIT_READ_ONLY, "side_effect_level": AUDIT_SIDE_NONE,
        "requires_attr": None,
        "evidence": "prints the configured build path and sync readiness",
    },
    "scan build": {
        "canonical_id": "scan_build", "category": "Build", "args": ["text"],
        "risk_class": AUDIT_READ_ONLY, "side_effect_level": AUDIT_SIDE_NONE,
        "requires_attr": "build_scanner",
        "evidence": "build_scanner.scan(subdir) directory listing",
    },
    "read build file": {
        "canonical_id": "read_build_file", "category": "Build", "args": ["text"],
        "risk_class": AUDIT_READ_ONLY, "side_effect_level": AUDIT_SIDE_NONE,
        "requires_attr": "build_scanner",
        "evidence": "build_scanner.read_file() bounded preview (read-only)",
    },
    "github status": {
        "canonical_id": "github_status", "category": "GitHub", "args": [],
        "risk_class": AUDIT_READ_ONLY, "side_effect_level": AUDIT_SIDE_NONE,
        "requires_attr": "github_sync",
        "evidence": "github_sync.status() read-only",
    },
    "github log": {
        "canonical_id": "github_log", "category": "GitHub", "args": ["text"],
        "risk_class": AUDIT_READ_ONLY, "side_effect_level": AUDIT_SIDE_NONE,
        "requires_attr": "github_sync",
        "evidence": "github_sync.log(n) read-only",
    },
    "ale processes": {
        "canonical_id": "ale_processes", "category": "Autonomous", "args": [],
        "risk_class": AUDIT_READ_ONLY, "side_effect_level": AUDIT_SIDE_NONE,
        "requires_attr": "autonomous_engine",
        "evidence": "reads ALE get_learning_stats(), returns text",
    },
    "autonomous-learn status": {
        "canonical_id": "ale_status", "category": "Autonomous", "args": [],
        "risk_class": AUDIT_READ_ONLY, "side_effect_level": AUDIT_SIDE_NONE,
        "requires_attr": "autonomous_engine",
        "evidence": "reads ALE get_learning_stats()",
    },
    "autonomous-learn code-status": {
        "canonical_id": "ale_code_status", "category": "Autonomous", "args": [],
        "risk_class": AUDIT_READ_ONLY, "side_effect_level": AUDIT_SIDE_NONE,
        "requires_attr": "autonomous_engine",
        "evidence": "reads ALE code-literacy stats",
    },
    # ── unified-runtime read-outs: read + bounded telemetry state write ─────
    # Evidence: NiblitUnifiedRuntime.dispatch_command() renders the cognition
    # read-out and persists its own telemetry state file (single bounded JSON
    # write; no knowledge/workspace/system/trading authority is touched).
    "runtime status": {
        "canonical_id": "unified_runtime_status", "category": "Runtime",
        "args": [], "risk_class": AUDIT_READ_ONLY,
        "side_effect_level": AUDIT_SIDE_LOW,
        "side_effect_detail": ("NiblitUnifiedRuntime.dispatch_command persists its "
                               "telemetry state file (bounded)"),
        "requires_attr": None,
        "evidence": "unified runtime state/provider/deployment read-out",
    },
    "retrieval status": {
        "canonical_id": "retrieval_status", "category": "Research", "args": [],
        "risk_class": AUDIT_READ_ONLY, "side_effect_level": AUDIT_SIDE_LOW,
        "side_effect_detail": ("NiblitUnifiedRuntime.dispatch_command persists its "
                               "telemetry state file (bounded)"),
        "requires_attr": None,
        "evidence": "AdaptiveRetrievalCognition.render_command telemetry read-out",
    },
    "retrieval inspect": {
        "canonical_id": "retrieval_inspect", "category": "Research",
        "args": ["text"], "risk_class": AUDIT_READ_ONLY,
        "side_effect_level": AUDIT_SIDE_LOW,
        "side_effect_detail": ("NiblitUnifiedRuntime.dispatch_command persists its "
                               "telemetry state file (bounded)"),
        "requires_attr": None,
        "evidence": "retrieval mastery/gaps/lineage inspection read-out",
    },
    "hypothesis status": {
        "canonical_id": "hypothesis_status", "category": "Research", "args": [],
        "risk_class": AUDIT_READ_ONLY, "side_effect_level": AUDIT_SIDE_LOW,
        "side_effect_detail": ("NiblitUnifiedRuntime.dispatch_command persists its "
                               "telemetry state file (bounded)"),
        "requires_attr": None,
        "evidence": "HypothesisEngine.render_command beliefs/support read-out",
    },
    "hypothesis list": {
        "canonical_id": "hypothesis_list", "category": "Research", "args": [],
        "risk_class": AUDIT_READ_ONLY, "side_effect_level": AUDIT_SIDE_LOW,
        "side_effect_detail": ("NiblitUnifiedRuntime.dispatch_command persists its "
                               "telemetry state file (bounded)"),
        "requires_attr": None,
        "evidence": "HypothesisEngine.render_command lifecycle list",
    },
    "hypothesis show": {
        "canonical_id": "hypothesis_show", "category": "Research", "args": ["text"],
        "risk_class": AUDIT_READ_ONLY, "side_effect_level": AUDIT_SIDE_LOW,
        "side_effect_detail": ("NiblitUnifiedRuntime.dispatch_command persists its "
                               "telemetry state file (bounded)"),
        "requires_attr": None,
        "evidence": "HypothesisEngine.render_command single-hypothesis view",
    },
    # Phase 5F knowledge commands are declared here too so the audit can map
    # their canonical identities (registered by register_knowledge_tools).
    "recall": {
        "canonical_id": "recall", "category": "Knowledge", "args": [],
        "risk_class": AUDIT_READ_ONLY, "side_effect_level": AUDIT_SIDE_NONE,
        "requires_attr": "db",
        "evidence": "niblit_core._cmd_recall -> db.recall(query, limit)",
    },
    "acquired data": {
        "canonical_id": "acquired_data", "category": "Knowledge", "args": [],
        "risk_class": AUDIT_READ_ONLY, "side_effect_level": AUDIT_SIDE_NONE,
        "requires_attr": "db",
        "evidence": "niblit_core._cmd_acquired_data -> db.get_acquired_data()",
    },
    "knowledge stats": {
        "canonical_id": "knowledge_stats", "category": "Knowledge", "args": [],
        "risk_class": AUDIT_READ_ONLY, "side_effect_level": AUDIT_SIDE_NONE,
        "requires_attr": "db",
        "evidence": "niblit_core._cmd_knowledge_stats -> db.get_knowledge_summary()",
    },
    "memory": {
        "canonical_id": "memory", "category": "Knowledge", "args": [],
        "risk_class": AUDIT_READ_ONLY, "side_effect_level": AUDIT_SIDE_NONE,
        "requires_attr": "db",
        "evidence": "registry lambda -> db.recent_interactions(50)",
    },
}


# Each spec carries the ORIGINAL registry name it binds to; identity recovery
# and the availability predicate both read it from here.
for _original, _spec in ORIGINAL_READONLY_PROMOTIONS.items():
    _spec.setdefault("original_name", _original)


def _original_availability(spec: Dict[str, Any]) -> Callable[[Any], bool]:
    """Availability predicate for one promoted original command.

    A promoted command is only EXECUTABLE when BOTH hold: the runtime
    dependency it reads exists AND the canonical registry the live core built
    actually holds a callable handler under the original name. Anything else is
    reported as UNAVAILABLE with a truthful reason (no silent success).
    """
    attr = spec.get("requires_attr")
    original = str(spec.get("original_name") or "")

    def available(core: Any) -> bool:
        commands = getattr(getattr(core, "command_registry", None), "commands", None)
        if not isinstance(commands, dict):
            return False
        if not callable(commands.get(original, None) and
                        getattr(commands[original], "handler", None)):
            return False
        return not attr or getattr(core, attr, None) is not None

    return available


def original_availability_reason(spec: Dict[str, Any]) -> str:
    """Truthful reason used when a promoted command's dependency is missing."""
    original = str(spec.get("original_name") or "")
    attr = spec.get("requires_attr")
    base = (f"the canonical registry has no callable handler for the original "
            f"command {original!r}")
    return (f"{base}; core.{attr} is not initialized in this runtime" if attr
            else base)


def _original_function_schema(canonical: str, description: str,
                              args: Optional[List[str]]) -> Dict[str, Any]:
    properties = {name: {"type": "string"} for name in (args or [])}
    return {
        "type": "function",
        "function": {
            "name": canonical,
            "description": description,
            "parameters": {"type": "object", "properties": properties,
                           "required": [], "additionalProperties": False},
        },
    }


def original_command_capability(core_getter: Callable, original_name: str,
                                spec: Dict[str, Any]) -> Callable:
    """Bridge one promoted ORIGINAL command onto the governed capability shape.

    The bridge dispatches the SAME handler object Core's own registry holds, so
    there is no second implementation. It never turns failure into success: a
    missing handler or missing runtime dependency is reported truthfully.
    """
    canonical = str(spec.get("canonical_id"))

    def capability(**arguments: Any) -> Dict[str, Any]:
        core = core_getter() if callable(core_getter) else None
        commands = getattr(getattr(core, "command_registry", None), "commands", None)
        meta = commands.get(original_name) if isinstance(commands, dict) else None
        handler = getattr(meta, "handler", None)
        if not callable(handler):
            return {"error": "original_handler_unavailable",
                    "command": original_name, "canonical_id": canonical}
        if not _original_availability(spec)(core):
            return {"error": "dependency_unavailable", "command": original_name,
                    "detail": original_availability_reason(spec)}
        text = str(arguments.get("text") or "").strip()
        try:
            output = handler(text)
        except Exception as exc:
            return {"error": f"original_command_failed: {exc}",
                    "command": original_name, "canonical_id": canonical}
        rendered = output if isinstance(output, str) else json.dumps(output,
                                                                    default=str)
        return {
            "command": original_name,
            "canonical_id": canonical,
            "read_only": True,
            "side_effect_level": spec.get("side_effect_level", AUDIT_SIDE_NONE),
            "handler": getattr(handler, "__qualname__", None),
            "output": rendered[:MAX_ORIGINAL_OUTPUT_CHARS],
            "truncated": len(rendered) > MAX_ORIGINAL_OUTPUT_CHARS,
            "chars": len(rendered),
        }

    return capability


def register_original_readonly_tools(loop: LlmToolLoop,
                                     core_getter: Callable) -> List[str]:
    """Phase 5G-F: expose the evidence-traced ORIGINAL read-only commands.

    Commands already governed by an earlier phase (Phase 5F knowledge commands)
    are left untouched - the loop keeps ONE capability per canonical identity.
    """
    core = core_getter() if callable(core_getter) else None
    commands = getattr(getattr(core, "command_registry", None), "commands", None)
    commands = commands if isinstance(commands, dict) else {}
    existing = set(loop.allowed_tool_names())
    registered: List[str] = []
    for original, spec in ORIGINAL_READONLY_PROMOTIONS.items():
        canonical = str(spec.get("canonical_id"))
        if canonical in existing:
            continue
        description = str(getattr(commands.get(original), "description", "") or "").strip()
        if not description:
            description = (f"Original Niblit command {original!r} (the canonical "
                           "registry carries no description in this runtime)")
        loop.register_capability(
            canonical,
            original_command_capability(core_getter, original, spec),
            _original_function_schema(canonical, description, spec.get("args")),
        )
        registered.append(canonical)
    return registered


#: Loop tool name -> canonical Desktop Commander gateway tool.
DESKTOP_COMMANDER_TOOLS: Dict[str, str] = {
    "desktop_get_overview": "desktop.get_overview",
    "desktop_list_files": "desktop.list_files",
    "desktop_read_file": "desktop.read_file",
    "desktop_file_metadata": "desktop.file_metadata",
    "desktop_search_files": "desktop.search_files",
    "desktop_inspect_repository": "desktop.inspect_repository",
    "desktop_list_processes": "desktop.list_processes",
    "desktop_list_windows": "desktop.list_windows",
    "desktop_inspect_window": "desktop.inspect_window",
    "desktop_verify_output": "desktop.verify_output",
    "desktop_write_file": "desktop.write_file",
    "desktop_edit_file": "desktop.edit_file",
    "desktop_create_directory": "desktop.create_directory",
    "desktop_run_command": "desktop.run_command",
}


def register_desktop_commander(loop: LlmToolLoop) -> list[str]:
    """Register the R22 Desktop Commander capabilities on Core's governed loop.

    The schemas come from the gateway's own catalogue, so the model, the Command
    workspace and the UI all see exactly the contract that is enforced. Write and
    process tools keep `requires_authorization` in their metadata, which means
    the existing approval machinery gates them; the gateway additionally refuses
    an unapproved call at execution time.
    """
    from modules import desktop_commander as dc

    registered: list[str] = []
    for name, canonical in DESKTOP_COMMANDER_TOOLS.items():
        specification = dc.TOOLS.get(canonical)
        if specification is None:
            continue
        def _invoke(_canonical: str = canonical,
                    _operation: str = specification["operation"],
                    **arguments: Any) -> Dict[str, Any]:
            approved = _operation in ("write", "process")
            # Record the authenticated command-scope principal, never a
            # generic "agent" label.
            scope = current_command_scope()
            actor = str((scope or {}).get("actor_id") or "").strip()
            if not actor:
                principal = (scope or {}).get("principal_context") or {}
                actor = str(principal.get("principal_id") or "operator").strip()
            outcome = dc.execute(_canonical, arguments, approved=approved,
                                 actor=actor)
            if outcome.get("status") == "ok":
                return {"status": "ok", "tool": _canonical, **outcome["result"]}
            return {key: value for key, value in outcome.items() if key != "result"}

        loop.register_capability(
            name, _invoke,
            {"type": "function", "function": {
                "name": name, "description": specification["description"],
                "parameters": specification["parameters"]}},
        )
        registered.append(name)
    return registered


def register_mcp_desktop_tools(loop: LlmToolLoop) -> list[str]:
    """Register the narrow MCP desktop surface on the same governed loop.

    ``modules.mcp_desktop_tools`` confines every path to the configured MCP
    jail (``NIBLIT_MCP_DESKTOP_ROOTS``) and requires a one-time operator
    ``approval_id`` for mutations. Read-only tools remain automatic.
    """
    from modules import mcp_desktop_tools as mdt

    # Canonical capability ids are namespaced: the MCP tool names
    # (desktop_list_dir, ...) are transport labels, while the loop names must
    # not collide with the broader R22 Desktop Commander capabilities.
    handlers = {
        "mcp_desktop_list_dir": (mdt.desktop_list_dir, "desktop_list_dir"),
        "mcp_desktop_read_file": (mdt.desktop_read_file, "desktop_read_file"),
        "mcp_desktop_search_content": (mdt.desktop_search_content, "desktop_search_content"),
        "mcp_desktop_read_multiple_files": (mdt.desktop_read_multiple_files,
                                            "desktop_read_multiple_files"),
        "mcp_desktop_file_metadata": (mdt.desktop_file_metadata, "desktop_file_metadata"),
        "mcp_desktop_write_file": (mdt.desktop_write_file, "desktop_write_file"),
        "mcp_desktop_edit_file": (mdt.desktop_edit_file, "desktop_edit_file"),
        "mcp_desktop_create_directory": (mdt.desktop_create_directory, "desktop_create_directory"),
        "mcp_desktop_delete_file": (mdt.desktop_delete_file, "desktop_delete_file"),
        "mcp_desktop_restore_backup": (mdt.desktop_restore_backup, "desktop_restore_backup"),
        "mcp_desktop_apply_changes": (mdt.desktop_apply_changes, "desktop_apply_changes"),
        "mcp_desktop_move_file": (mdt.desktop_move_file, "desktop_move_file"),
        "mcp_desktop_copy_file": (mdt.desktop_copy_file, "desktop_copy_file"),
        "mcp_desktop_run_bounded_command": (mdt.desktop_run_bounded_command,
                                            "desktop_run_bounded_command"),
    }
    registered: list[str] = []
    for name, (handler, tool_name) in handlers.items():
        spec = mdt.TOOL_SCHEMAS[tool_name]
        loop.register_capability(
            name, handler,
            {"type": "function", "function": {
                "name": name, "description": spec["description"],
                "parameters": spec["parameters"]}},
        )
        registered.append(name)
    return registered


def register_mcp_live_desktop_tools(loop: LlmToolLoop) -> list[str]:
    """Register the read-only live desktop view tools on the governed loop.

    These capabilities are bounded reads through the existing ndc_live_proxy
    endpoints. They never create a lease, call /control, inject input or
    terminate a session. The MCP gateway serves them at the edge as well; this
    registration keeps Core's one governed loop complete after a restart.
    """
    from modules import mcp_live_desktop_tools as mldt

    handlers = {
        "mcp_live_desktop_state": (mldt.live_desktop_state_from_arguments,
                                   "niblit_live_desktop_state"),
        "mcp_live_desktop_frame": (mldt.live_desktop_frame_from_arguments,
                                   "niblit_live_desktop_frame"),
        "mcp_live_desktop_overlay": (mldt.live_desktop_overlay_from_arguments,
                                     "niblit_live_desktop_overlay"),
    }
    registered: list[str] = []
    for name, (handler, tool_name) in handlers.items():
        spec = mldt.TOOL_SCHEMAS[tool_name]

        def _invoke(_handler=handler, **arguments: Any) -> Dict[str, Any]:
            return _handler(arguments)

        loop.register_capability(
            name, _invoke,
            {"type": "function", "function": {
                "name": name, "description": spec["description"],
                "parameters": spec["parameters"]}},
        )
        registered.append(name)
    return registered


def register_bountyforge_tools(loop: LlmToolLoop) -> list[str]:
    """Register the governed BountyForge surface on the same loop.

    ``modules.bountyforge_tools`` invokes the real ``bfg`` CLI with a fixed,
    server-defined argv inside the canonical BountyForge tree. ``doctor`` and
    the ledger summary are read-only; workspace cleanup, packaging and
    submission require a one-time operator ``approval_id`` and can never set
    ``approvedForPush``.
    """
    from modules import bountyforge_tools as bft

    handlers = {
        "mcp_bountyforge_doctor": (bft.bountyforge_doctor, "bountyforge_doctor"),
        "mcp_bountyforge_ledger_status": (bft.bountyforge_ledger_status,
                                          "bountyforge_ledger_status"),
        "mcp_bountyforge_workspace_clean": (bft.bountyforge_workspace_clean,
                                            "bountyforge_workspace_clean"),
        "mcp_bountyforge_package": (bft.bountyforge_package, "bountyforge_package"),
        "mcp_bountyforge_submit": (bft.bountyforge_submit, "bountyforge_submit"),
    }
    registered: list[str] = []
    for name, (handler, tool_name) in handlers.items():
        spec = bft.TOOL_SCHEMAS[tool_name]
        loop.register_capability(
            name, handler,
            {"type": "function", "function": {
                "name": name, "description": spec["description"],
                "parameters": spec["parameters"]}},
        )
        registered.append(name)
    return registered


def build_governed_tool_loop(core_getter: Callable) -> LlmToolLoop:
    """Compose the governed loop: existing loop + existing capabilities."""
    from modules.niblit_tool_executor import NiblitToolExecutor

    loop = LlmToolLoop(executor=NiblitToolExecutor(core_getter=core_getter))
    register_research_tools(loop)
    from modules.environment_navigator import NAME, SCHEMA, navigate_and_describe_environment
    loop.register_capability(NAME, navigate_and_describe_environment, SCHEMA)
    register_trading(
        loop,
        lambda: getattr(
            core_getter() if callable(core_getter) else None,
            "trading_runtime_manager", None),
    )
    loop.register_capability(
        "run_research",
        lambda **arguments: run_research_capability(loop, core_getter,
                                                    arguments),
        RUN_RESEARCH_FUNCTION_SCHEMA,
    )
    # Phase 5D: governed workspace surface (list/search/read/write/edit)
    # and the bounded test runner — same file authority as the UI.
    register_workspace_tools(loop)
    from modules import shared_workspace_edit as _shared_edit_module
    loop.register_capability(
        "shared_edit",
        lambda **arguments: _shared_edit_module.shared_edit(
            path=str(arguments.get("path", "")),
            old_text=str(arguments.get("old_text", "")),
            new_text=str(arguments.get("new_text", "")),
            approval_id=str(arguments.get("approval_id", "") or ""),
            workspace_id=str(arguments.get("workspace_id", "") or ""),
        ),
        _shared_edit_module.SHARED_EDIT_SCHEMA,
    )
    from modules import memory_write as _memory_write_module
    loop.register_capability(
        "memory_remember_approved",
        lambda **arguments: _memory_write_module.memory_remember(
            subject=str(arguments.get("subject", "")),
            content=str(arguments.get("content", "")),
            kind=str(arguments.get("kind", "task_summary") or "task_summary"),
            sources=list(arguments.get("sources") or []),
            approval_id=str(arguments.get("approval_id", "") or ""),
        ),
        _memory_write_module.MEMORY_REMEMBER_SCHEMA,
    )
    from modules.market_api import overview_snapshot as _market_overview_snapshot
    loop.register_capability(
        "market_desk_read",
        lambda **arguments: _market_overview_snapshot(),
        WORKSPACE_FUNCTION_SCHEMAS["market_desk_read"],
    )
    # Read-only MCS market cognition, MCS risk analysis and research state.
    # These call existing local read routes only; no order or mutation path.
    try:
        from modules.read_surfaces import register_read_surfaces
        registered_read_surfaces = register_read_surfaces(loop)
        if registered_read_surfaces:
            log.info("Registered %d read-only surface capabilities",
                     len(registered_read_surfaces))
    except Exception as exc:
        log.warning("Read-only surface registration failed: %s", type(exc).__name__)
    # Browser workspace: read the active tab and request approved page actions
    # on the SAME loop (one executor, one policy, one audit trail).
    register_browser_tools(loop)
    # R22: Desktop Commander. Read broadly, write only inside the verified
    # workspace root. Registered on the SAME loop: one registry, one policy,
    # one audit trail for Chat, Command and the domain workspaces.
    register_desktop_commander(loop)
    # MCP-facing desktop surface: same loop, stricter jail, one-time approvals.
    try:
        registered_mcp_desktop = register_mcp_desktop_tools(loop)
        if registered_mcp_desktop:
            log.info("Registered %d MCP desktop capabilities", len(registered_mcp_desktop))
    except Exception as exc:
        log.warning("MCP desktop capability registration failed: %s", type(exc).__name__)
    try:
        registered_live_desktop = register_mcp_live_desktop_tools(loop)
        if registered_live_desktop:
            log.info("Registered %d live desktop read capabilities",
                     len(registered_live_desktop))
    except Exception as exc:
        log.warning("Live desktop capability registration failed: %s", type(exc).__name__)
    # BountyForge: the real `bfg` CLI as governed capabilities (doctor first).
    try:
        registered_bountyforge = register_bountyforge_tools(loop)
        if registered_bountyforge:
            log.info("Registered %d BountyForge capabilities",
                     len(registered_bountyforge))
    except Exception as exc:
        log.warning("BountyForge capability registration failed: %s", type(exc).__name__)
    # Phase 5F: restored original knowledge commands (niblit_core.py).
    register_knowledge_tools(loop, core_getter)
    # R25: publish the EXISTING multi-venue desk (MT5 DEMO, Binance Testnet,
    # Freqtrade dry-run) as governed capabilities on this SAME loop. R24 exposed
    # the venue gateway only through its own router, so a GGUF model could not
    # discover or invoke it; registering here means the registry snapshot, the
    # schema validator, the permission check and the audit trail are the same
    # ones every other capability uses. Registered before the registry publish
    # below so the capabilities are recorded as first-class tools.
    try:
        from modules.venue_capabilities import register_venue_tools
        registered_venues = register_venue_tools(loop)
        if registered_venues:
            log.info("Registered %d governed venue capabilities", len(registered_venues))
    except Exception as exc:
        log.warning("Optional venue capability registration failed: %s", type(exc).__name__)
    # Core-mediated text inference reuses RuntimeRouterV2 -> LocalBrain -> CloudRuntime.
    # It is a single inference-only operation; it cannot invoke tools or mutate state.
    try:
        from modules.governed_gguf_inference import register_gguf_inference
        register_gguf_inference(loop)
    except Exception as exc:
        log.warning("Governed GGUF inference registration failed: %s", type(exc).__name__)
    try:
        from modules.guff_council import register_guff_capabilities
        register_guff_capabilities(loop)
    except Exception as exc:
        log.warning("GUFF capability registration failed: %s", type(exc).__name__)
    # Native LLM: one capped expert hop per turn on this SAME loop. Registered
    # before the registry snapshot so it is a first-class discoverable tool; the
    # loop withdraws it from the offered surface once the hop is spent.
    try:
        from modules.expert_tools import register_expert_tools
        registered_experts = register_expert_tools(loop)
        if registered_experts:
            log.info("Registered %d expert consultation capability",
                     len(registered_experts))
    except Exception as exc:
        log.warning("Expert consultation registration failed: %s", type(exc).__name__)
    from modules.paper_trading import get_paper_trading_controller
    if __import__('os').getenv('NIBLIT_PAPER_REPLAY_MANIFEST'):
        from modules.trading_read_tools import read_trading_readiness
        if __import__('os').getenv('NIBLIT_OBSERVATION_PROFILE'):
            from modules.trading_execution_rehearsal import run_rehearsal,recall_rehearsal,recall_environment_preparation
            for rehearsal_name,rehearsal_fn in (('run_execution_rehearsal',run_rehearsal),('recall_execution_rehearsal',recall_rehearsal),('recall_environment_preparation',recall_environment_preparation)):
                loop.register_capability(rehearsal_name,rehearsal_fn,{'type':'function','function':{
                    'name':rehearsal_name,'description':'Existing Core/adapters with intercepted delivery in private fixture ledgers; never external execution.',
                    'parameters':{'type':'object','properties':{},'additionalProperties':False}}})
            from modules.trading_observation import observe_trading, recall_observations
            for observer_name,observer_fn in (('observe_trading',observe_trading),('recall_trading_observations',recall_observations)):
                loop.register_capability(observer_name,observer_fn,{'type':'function','function':{
                    'name':observer_name,'description':'Bounded approved read-only observation or scoped historical observation retrieval. No order delivery.',
                    'parameters':{'type':'object','properties':({'review':{'type':'boolean'},'platform':{'type':'string','enum':['all','mt5','freqtrade']}}
                        if observer_name=='observe_trading' else {'review':{'type':'boolean'}}),'additionalProperties':False}}})
        loop.register_capability('read_trading_readiness',read_trading_readiness,{'type':'function','function':{
            'name':'read_trading_readiness','description':'Read scoped timestamped trading reconciliation evidence; never contacts or activates brokers.',
            'parameters':{'type':'object','properties':{'platform':{'type':'string','enum':['all','mt5','freqtrade']}},'additionalProperties':False}}})
    paper_args = {'run_id':{'type':'string','pattern':'^paper-[a-z0-9-]{8,48}$'}}
    for name, function, properties in (
        ('run_paper_replay', lambda run_id,dataset='governed_paper_v1':
            get_paper_trading_controller().evaluate_replay(run_id,dataset),
            {**paper_args,'dataset':{'type':'string','enum':['governed_paper_v1']}}),
        ('read_paper_episode', lambda run_id: get_paper_trading_controller().replay_episode(run_id),paper_args),
        ('cancel_paper_replay', lambda run_id: get_paper_trading_controller().replay_episode(run_id,cancel=True),paper_args)):
        if __import__('os').getenv('NIBLIT_PAPER_REPLAY_MANIFEST'):
            loop.register_capability(name,function,{'type':'function','function':{'name':name,
                'description':'Scoped isolated synthetic paper replay; no broker execution. Read terminal receipts for actual outcomes.',
                'parameters':{'type':'object','properties':properties,'required':['run_id'],'additionalProperties':False}}})
    loop.register_capability('run_learning',
        lambda **request: run_learning_capability(loop,core_getter,**request), RUN_LEARNING_SCHEMA)
    loop.register_capability('recall_learning',recall_learning_capability,{'type':'function','function':{
        'name':'recall_learning','description':'Read scoped canonical source observations for an exact learned subject.',
        'parameters':{'type':'object','properties':{'subject':{'type':'string','minLength':3,'maxLength':120}},
                      'required':['subject'],'additionalProperties':False}}})
    # B13: Lean quantitative analysis as one governed capability. The existing
    # client and contract do the work; this only publishes them with a schema,
    # a workspace boundary and an audit record on the SAME loop.
    try:
        from modules.lean_analysis_capability import register as register_lean_analysis

        register_lean_analysis(loop)
    except Exception as exc:
        log.warning("Lean analysis capability registration failed: %s", type(exc).__name__)
    # Phase 5G-F: evidence-traced ORIGINAL read-only commands. Registered on the
    # SAME loop through the SAME register_capability path - no second executor.
    register_original_readonly_tools(loop, core_getter)
    # Phase 5H: connect configured local MCP capabilities (Desktop Commander)
    # to this same schema/permission/dispatch loop. An unavailable optional MCP
    # server must not prevent Core's native governed tools from working.
    try:
        from modules.mcp_agent_bridge import register_mcp_tools
        registered_mcp = register_mcp_tools(loop)
        if registered_mcp:
            log.info("Registered %d governed MCP tools", len(registered_mcp))
    except Exception as exc:
        log.warning("Optional MCP tool registration failed: %s", type(exc).__name__)
    # Docker Desktop is exposed as a native governed capability set. Read-only
    # inspection is automatic; all container/Compose mutations require approval.
    try:
        from modules.docker_tool_runtime import register_docker_tools
        registered_docker = register_docker_tools(loop)
        if registered_docker:
            log.info("Registered %d governed Docker tools", len(registered_docker))
    except Exception as exc:
        log.warning("Optional Docker tool registration failed: %s", type(exc).__name__)
    # On-demand SKILL.md packs give the GGUF model Codex-like task procedures
    # without importing or executing arbitrary skill scripts.
    try:
        from modules.agent_skill_registry import register_skill_tools
        registered_skills = register_skill_tools(loop)
        if registered_skills:
            log.info("Registered %d on-demand skill tools", len(registered_skills))
    except Exception as exc:
        log.warning("Optional skill registry registration failed: %s", type(exc).__name__)
    # Agent collaboration room: one Core-owned shared transcript on this SAME
    # loop (scope, Layer 8 policy, schema and audit shared with every tool).
    try:
        from modules.agent_collab_room import register_collab_tools
        registered_collab = register_collab_tools(loop)
        if registered_collab:
            log.info("Registered %d agent collaboration capabilities",
                     len(registered_collab))
    except Exception as exc:
        log.warning("Agent collaboration capability registration failed: %s",
                    type(exc).__name__)
    # R23: unified capability registry. MCP servers declared in
    # config/mcp_servers/ publish their approved tools onto this SAME loop, so
    # Chat, Command and every workspace share one registry and one execution
    # path. An unreachable optional server must not break native capabilities.
    try:
        from modules.capability_registry import get_capability_registry
        registry = get_capability_registry()
        registry.publish_all(loop)
        registry.record_loop_tools(loop)
        registry.sync_skills()
    except Exception as exc:
        log.warning("Capability registry initialisation failed: %s", type(exc).__name__)
    # Unit loops remain opt-in here (tests enable the hook explicitly); the
    # production singleton activates it in get_governed_tool_loop.
    return loop


def get_governed_tool_loop(core_getter: Optional[Callable] = None) -> LlmToolLoop:
    """Process-level configured loop (Core server runtime)."""
    global _loop_singleton, _singleton_core_getter
    with _loop_lock:
        if callable(core_getter):
            _singleton_core_getter = core_getter
        if _loop_singleton is None:
            _loop_singleton = build_governed_tool_loop(_get_singleton_core)
            # Production singleton: activate the Core PDP at both LLM chat
            # dispatch and direct invoke. Unit loops stay opt-in.
            _loop_singleton._layer8_policy_enforced = True
        return _loop_singleton


def get_existing_governed_tool_loop() -> Optional[LlmToolLoop]:
    """Return the initialized process loop without constructing dependencies."""
    with _loop_lock:
        return _loop_singleton


def reset_governed_tool_loop() -> None:
    """Test hook: drop the process-level singleton."""
    global _loop_singleton, _singleton_core_getter
    with _loop_lock:
        _loop_singleton = None
        _singleton_core_getter = None


# ---------------------------------------------------------------------------
# Phase 5E: governed command surface (Command tab -> real capabilities).
# ---------------------------------------------------------------------------
#
# The Command tab invokes THE SAME governed capabilities the LLM uses:
#     UI -> POST /api/commands/execute
#        -> execute_governed_command (this module)
#        -> validation chain (known? schema? available? permission?)
#        -> LlmToolLoop.invoke  (identical _validate_call + _tool_map as the
#           LLM tool loop - there is NO second command executor)
#        -> registered capability / NiblitToolExecutor
#        -> real result -> EventBus -> UI
#
# Metadata reuses the field shape already established by
# trading_read_tools.TRADING_STATUS_CAPABILITY (category / risk_class /
# side_effect_level) - no duplicate metadata system is introduced.

COMMAND_PERMISSION_ACTIONS: Dict[str, str] = {
    'run_paper_replay':'command.run_paper_replay',
    'cancel_paper_replay':'command.run_paper_replay',
    'run_learning': 'command.run_learning',
    "memory_remember": "command.memory_remember",
    "workspace_write": "command.workspace_write",
    "workspace_write_spreadsheet": "command.workspace_write",
    "workspace_write_pdf": "command.workspace_write",
    "workspace_edit": "command.workspace_edit",
    "shared_edit": "command.shared_edit",
    "memory_remember_approved": "command.memory_remember_approved",
    "market_desk_read": "command.market_desk_read",
    "run_tests": "command.run_tests",
    "desktop_write_file": "command.desktop_write",
    "desktop_edit_file": "command.desktop_write",
    "desktop_create_directory": "command.desktop_write",
    "desktop_run_command": "command.desktop_execute",
    # MCP-confined desktop surface (namespaced; the R22 names above are unchanged).
    "mcp_desktop_write_file": "command.desktop_write",
    "mcp_desktop_edit_file": "command.desktop_write",
    "mcp_desktop_create_directory": "command.desktop_write",
    "mcp_desktop_delete_file": "command.desktop_write",
    "mcp_desktop_restore_backup": "command.desktop_write",
    "mcp_desktop_apply_changes": "command.desktop_write",
    "mcp_desktop_move_file": "command.desktop_write",
    "mcp_desktop_copy_file": "command.desktop_write",
    "mcp_desktop_run_bounded_command": "command.desktop_execute",
    # BountyForge workflow mutations: separate grants per operation, never a
    # single blanket "bountyforge" authority.
    "mcp_bountyforge_workspace_clean": "command.bountyforge_workspace",
    "mcp_bountyforge_package": "command.bountyforge_package",
    "mcp_bountyforge_submit": "command.bountyforge_submit",
    # R25: proposing a venue trade intent is a state mutation and needs the
    # operator grant. Execution itself has no capability at all.
    "mt5_propose_trade_intent": "command.venue_propose_intent",
    "run_execution_rehearsal": "command.run_execution_rehearsal",
    "observe_trading": "command.observe_trading",
    # Agent collaboration room: governed commands share the one loop.
    "collab_list_rooms": "command.collab_list_rooms",
    "collab_read_messages": "command.collab_read_messages",
    "collab_wait_messages": "command.collab_wait_messages",
    "collab_post_message": "command.collab_post_message",
    "collab_join_room": "command.collab_join_room",
    "collab_leave_room": "command.collab_leave_room",
}

# Availability: callable(core) -> bool. A False result means a required
# runtime dependency is currently missing (state UNAVAILABLE); the command
# stays listed but is never dispatched while unavailable.
GOVERNED_COMMAND_METADATA: Dict[str, Dict[str, Any]] = {
    # R25 venue capabilities. Reads are safe by construction (the venue desk
    # cannot submit from a read path). The one mutating capability only creates
    # an AWAITING_APPROVAL proposal; no capability on this loop can approve or
    # execute an order, so model authority ends at "propose".
    'venue_overview': {'category': 'Trading Venues', 'risk_class': 'none',
        'side_effect_level': 'read_only', 'requires_authorization': False,
        'availability': lambda core: True},
    'mt5_demo_account_status': {'category': 'MT5', 'risk_class': 'none',
        'side_effect_level': 'read_only', 'requires_authorization': False,
        'availability': lambda core: True},
    'niblit_gguf_inference': {'category': 'Inference', 'risk_class': 'none',
        'side_effect_level': 'read_only', 'requires_authorization': False,
        'availability': lambda core: core is not None},
    'guff_code_review': {'category': 'Engineering', 'risk_class': 'none',
        'side_effect_level': 'read_only', 'requires_authorization': False,
        'availability': lambda core: True},
    'guff_council_run': {'category': 'Engineering', 'risk_class': 'none',
        'side_effect_level': 'read_only', 'requires_authorization': False,
        'availability': lambda core: True},
    'mt5_terminal_status': {'category': 'MT5', 'risk_class': 'none',
        'side_effect_level': 'read_only', 'requires_authorization': False,
        'availability': lambda core: True},
    'mt5_symbol_metadata': {'category': 'MT5', 'risk_class': 'none',
        'side_effect_level': 'read_only', 'requires_authorization': False,
        'availability': lambda core: True},
    'mt5_market_snapshot': {'category': 'MT5', 'risk_class': 'none',
        'side_effect_level': 'read_only', 'requires_authorization': False,
        'availability': lambda core: True},
    'mt5_open_positions': {'category': 'MT5', 'risk_class': 'none',
        'side_effect_level': 'read_only', 'requires_authorization': False,
        'availability': lambda core: True},
    'mt5_trade_history': {'category': 'MT5', 'risk_class': 'none',
        'side_effect_level': 'read_only', 'requires_authorization': False,
        'availability': lambda core: True},
    'binance_testnet_market_snapshot': {'category': 'Binance', 'risk_class': 'none',
        'side_effect_level': 'read_only', 'requires_authorization': False,
        'availability': lambda core: True},
    'freqtrade_runtime_status': {'category': 'Freqtrade', 'risk_class': 'none',
        'side_effect_level': 'read_only', 'requires_authorization': False,
        'availability': lambda core: True},
    'venue_trade_intents': {'category': 'Trading Governance', 'risk_class': 'low',
        'side_effect_level': 'read_only', 'requires_authorization': False,
        'availability': lambda core: True},
    'mt5_propose_trade_intent': {'category': 'MT5', 'risk_class': 'medium',
        'side_effect_level': 'mutation', 'requires_authorization': True,
        'availability': lambda core: True},
    'run_execution_rehearsal':{'category':'Trading','risk_class':'low','side_effect_level':'mutation',
        'requires_authorization':True,'availability':lambda core: bool(__import__('os').getenv('NIBLIT_OBSERVATION_PROFILE'))},
    'recall_environment_preparation':{'category':'Trading','risk_class':'none','side_effect_level':'read_only', 'requires_authorization':False,'availability':lambda core: bool(__import__('os').getenv('NIBLIT_OBSERVATION_PROFILE'))},
    'recall_execution_rehearsal':{'category':'Trading','risk_class':'none','side_effect_level':'read_only',
        'requires_authorization':False,'availability':lambda core: bool(__import__('os').getenv('NIBLIT_OBSERVATION_PROFILE'))},
    'observe_trading':{'category':'Trading','risk_class':'low','side_effect_level':'mutation',
        'requires_authorization':True,'availability':lambda core: bool(__import__('os').getenv('NIBLIT_OBSERVATION_PROFILE'))},
    'recall_trading_observations':{'category':'Trading','risk_class':'none','side_effect_level':'read_only',
        'requires_authorization':False,'availability':lambda core: bool(__import__('os').getenv('NIBLIT_OBSERVATION_PROFILE'))},
    'read_trading_readiness':{'category':'Trading','risk_class':'none','side_effect_level':'read_only',
        'requires_authorization':False,'availability':lambda core: bool(getattr(core,'db',None))},
    'run_paper_replay':{'category':'Trading','risk_class':'medium','side_effect_level':'mutation',
        'requires_authorization':True,'availability':lambda core: bool(__import__('os').getenv('NIBLIT_PAPER_REPLAY_MANIFEST'))},
    'cancel_paper_replay':{'category':'Trading','risk_class':'low','side_effect_level':'mutation',
        'requires_authorization':True,'availability':lambda core: bool(__import__('os').getenv('NIBLIT_PAPER_REPLAY_MANIFEST'))},
    'read_paper_episode':{'category':'Trading','risk_class':'none','side_effect_level':'read_only',
        'requires_authorization':False,'availability':lambda core: bool(getattr(core,'db',None))},
    'recall_learning': {'category':'Knowledge','risk_class':'none','side_effect_level':'read_only',
        'requires_authorization':False,'availability':lambda core: bool(getattr(core,'db',None))},
    'run_learning': {'category':'Research','risk_class':'medium','side_effect_level':'mutation',
        'requires_authorization':True,'availability':lambda core: bool(getattr(core,'db',None))},
    'memory_map': {'category':'Memory','risk_class':'none','side_effect_level':'read_only',
        'requires_authorization':False,'availability':lambda core: True},
    'memory_remember': {'category':'Memory','risk_class':'low','side_effect_level':'low',
        'requires_authorization':False,'availability':lambda core: True},
    "desktop_get_overview": {
        "category": "Desktop Commander", "risk_class": "none",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: True,
    },
    "desktop_list_files": {
        "category": "Desktop Commander", "risk_class": "low",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: True,
    },
    "desktop_read_file": {
        "category": "Desktop Commander", "risk_class": "low",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: True,
    },
    "desktop_file_metadata": {
        "category": "Desktop Commander", "risk_class": "none",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: True,
    },
    "desktop_search_files": {
        "category": "Desktop Commander", "risk_class": "low",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: True,
    },
    "desktop_inspect_repository": {
        "category": "Desktop Commander", "risk_class": "low",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: True,
    },
    "desktop_list_processes": {
        "category": "Desktop Commander", "risk_class": "none",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: True,
    },
    "desktop_list_windows": {
        "category": "Desktop Commander", "risk_class": "none",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: True,
    },
    "desktop_inspect_window": {
        "category": "Desktop Commander", "risk_class": "low",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: True,
    },

    "desktop_verify_output": {
        "category": "Desktop Commander", "risk_class": "none",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: True,
    },
    "desktop_write_file": {
        "category": "Desktop Commander", "risk_class": "medium",
        "side_effect_level": "mutation", "requires_authorization": True,
        "availability": lambda core: True,
    },
    "desktop_edit_file": {
        "category": "Desktop Commander", "risk_class": "medium",
        "side_effect_level": "mutation", "requires_authorization": True,
        "availability": lambda core: True,
    },
    "desktop_create_directory": {
        "category": "Desktop Commander", "risk_class": "low",
        "side_effect_level": "mutation", "requires_authorization": True,
        "availability": lambda core: True,
    },
    "desktop_run_command": {
        "category": "Desktop Commander", "risk_class": "high",
        "side_effect_level": "mutation", "requires_authorization": True,
        "availability": lambda core: True,
    },
    # MCP-confined desktop surface. Reads are automatic and inside the jail;
    # mutations need both the governed permission grant and a one-time
    # operator approval_id consumed by modules.mcp_desktop_tools.
    "mcp_desktop_list_dir": {
        "category": "MCP Desktop", "risk_class": "low",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: True,
    },
    "mcp_desktop_read_file": {
        "category": "MCP Desktop", "risk_class": "low",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: True,
    },
    "mcp_desktop_write_file": {
        "category": "MCP Desktop", "risk_class": "medium",
        "side_effect_level": "mutation", "requires_authorization": True,
        "availability": lambda core: True,
    },
    "mcp_desktop_edit_file": {
        "category": "MCP Desktop", "risk_class": "medium",
        "side_effect_level": "mutation", "requires_authorization": True,
        "availability": lambda core: True,
    },
    "mcp_desktop_create_directory": {
        "category": "MCP Desktop", "risk_class": "medium",
        "side_effect_level": "mutation", "requires_authorization": True,
        "availability": lambda core: True,
    },
    "mcp_desktop_delete_file": {
        "category": "MCP Desktop", "risk_class": "medium",
        "side_effect_level": "mutation", "requires_authorization": True,
        "availability": lambda core: True,
    },
    "mcp_desktop_search_content": {
        "category": "MCP Desktop", "risk_class": "low",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: True,
    },
    "mcp_desktop_read_multiple_files": {
        "category": "MCP Desktop", "risk_class": "low",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: True,
    },
    "mcp_desktop_file_metadata": {
        "category": "MCP Desktop", "risk_class": "low",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: True,
    },
    "mcp_desktop_restore_backup": {
        "category": "MCP Desktop", "risk_class": "medium",
        "side_effect_level": "mutation", "requires_authorization": True,
        "availability": lambda core: True,
    },
    "mcp_desktop_apply_changes": {
        "category": "MCP Desktop", "risk_class": "medium",
        "side_effect_level": "mutation", "requires_authorization": True,
        "availability": lambda core: True,
    },
    "mcp_desktop_move_file": {
        "category": "MCP Desktop", "risk_class": "medium",
        "side_effect_level": "mutation", "requires_authorization": True,
        "availability": lambda core: True,
    },
    "mcp_desktop_copy_file": {
        "category": "MCP Desktop", "risk_class": "medium",
        "side_effect_level": "mutation", "requires_authorization": True,
        "availability": lambda core: True,
    },
    "mcp_desktop_run_bounded_command": {
        "category": "MCP Desktop", "risk_class": "high",
        "side_effect_level": "mutation", "requires_authorization": True,
        "availability": lambda core: True,
    },
    "mcp_live_desktop_state": {
        "category": "Desktop Commander Live View", "risk_class": "none",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: True,
    },
    "mcp_live_desktop_overlay": {
        "category": "Desktop Commander Live View", "risk_class": "none",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: True,
    },
    "mcp_live_desktop_frame": {
        "category": "Desktop Commander Live View", "risk_class": "low",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: True,
    },
    # BountyForge. `doctor` and the ledger summary are diagnostics only. The
    # workflow tools mutate the BountyForge tree and therefore need both the
    # governed permission grant and a one-time operator approval_id.
    "mcp_bountyforge_doctor": {
        "category": "BountyForge", "risk_class": "none",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: True,
    },
    "mcp_bountyforge_ledger_status": {
        "category": "BountyForge", "risk_class": "none",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: True,
    },
    "mcp_bountyforge_workspace_clean": {
        "category": "BountyForge", "risk_class": "medium",
        "side_effect_level": "mutation", "requires_authorization": True,
        "availability": lambda core: True,
    },
    "mcp_bountyforge_package": {
        "category": "BountyForge", "risk_class": "medium",
        "side_effect_level": "mutation", "requires_authorization": True,
        "availability": lambda core: True,
    },
    "mcp_bountyforge_submit": {
        "category": "BountyForge", "risk_class": "high",
        "side_effect_level": "mutation", "requires_authorization": True,
        "availability": lambda core: True,
    },
    "navigate_and_describe_environment": {
        "category": "Environment", "risk_class": "low",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: True,
    },
    "runtime_status": {
        "category": "Runtime", "risk_class": "none",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: True,
    },
    "web_search": {
        "category": "Research", "risk_class": "low",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: True,
    },
    "web_fetch": {
        "category": "Research", "risk_class": "low",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: True,
    },
    "run_research": {
        "category": "Research", "risk_class": "medium",
        # Persists ONLY promoted knowledge through the canonical store;
        # search/fetch budgets are hard-capped in code (UI can lower, never
        # raise them).
        "side_effect_level": "mutation", "requires_authorization": False,
        "availability": lambda core: True,
    },
    "trading_runtime_status": {
        "category": "Trading", "risk_class": "none",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: bool(
            getattr(core, "trading_runtime_manager", None)),
    },
    "workspace_list": {
        "category": "Workspace", "risk_class": "none",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: True,
    },
    "workspace_search": {
        "category": "Workspace", "risk_class": "none",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: True,
    },
    "workspace_read": {
        "category": "Workspace", "risk_class": "none",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: True,
    },
    "workspace_read_pdf": {
        "category": "Workspace", "risk_class": "none",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: True,
    },
    "workspace_inspect_python": {
        "category": "Workspace", "risk_class": "none",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: True,
    },
    "workspace_write": {
        "category": "Workspace", "risk_class": "medium",
        "side_effect_level": "mutation", "requires_authorization": True,
        "availability": lambda core: True,
    },
    "workspace_write_spreadsheet": {
        "category": "Workspace", "risk_class": "medium",
        "side_effect_level": "mutation", "requires_authorization": True,
        "availability": lambda core: True,
    },
    "workspace_write_pdf": {
        "category": "Workspace", "risk_class": "medium",
        "side_effect_level": "mutation", "requires_authorization": True,
        "availability": lambda core: True,
    },
    "workspace_edit": {
        "category": "Workspace", "risk_class": "medium",
        "side_effect_level": "mutation", "requires_authorization": True,
        "availability": lambda core: True,
    },
    "shared_edit": {
        "category": "Shared Workspace", "risk_class": "medium",
        "side_effect_level": "mutation", "requires_authorization": True,
        "availability": lambda core: True,
    },
    "memory_remember_approved": {
        "category": "Memory", "risk_class": "medium",
        "side_effect_level": "mutation", "requires_authorization": True,
        "availability": lambda core: True,
    },
    "market_desk_read": {
        "category": "Market", "risk_class": "none",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: True,
    },
    "mcs_market_cognition_read": {
        "category": "Market Cognition", "risk_class": "none",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: True,
    },
    "mcs_risk_analysis_read": {
        "category": "Market Risk", "risk_class": "none",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: True,
    },
    "research_state_read": {
        "category": "Research", "risk_class": "none",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: True,
    },
    "run_tests": {
        "category": "Workspace", "risk_class": "high",
        # Fixed bounded pytest command, but it does execute workspace code;
        # from the Command surface this requires an explicit operator grant.
        "side_effect_level": "execution", "requires_authorization": True,
        "availability": lambda core: True,
    },
    # ── Phase 5F: restored ORIGINAL Niblit knowledge commands ─────────────
    # Sources: niblit_core.py _cmd_recall/_cmd_acquired_data/
    # _cmd_knowledge_stats + register("memory", ...) — all read-only
    # against the real KnowledgeDB bound at core.db.
    "recall": {
        "category": "Knowledge", "risk_class": "none",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: bool(getattr(core, "db", None)),
    },
    "acquired_data": {
        "category": "Knowledge", "risk_class": "none",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: bool(getattr(core, "db", None)),
    },
    "knowledge_stats": {
        "category": "Knowledge", "risk_class": "none",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: bool(getattr(core, "db", None)),
    },
    "memory": {
        "category": "Knowledge", "risk_class": "none",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: bool(getattr(core, "db", None)),
    },
    # Agent collaboration room. One Core-owned shared room on the same loop.
    # Scope (niblit.collab) and Layer 8 policy gate posting; no operator
    # approval is required for a room message, and every post is audited.
    "collab_list_rooms": {
        "category": "Agent Collaboration", "risk_class": "none",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: True,
    },
    "collab_read_messages": {
        "category": "Agent Collaboration", "risk_class": "none",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: True,
    },
    "collab_wait_messages": {
        "category": "Agent Collaboration", "risk_class": "none",
        "side_effect_level": "read_only", "requires_authorization": False,
        "availability": lambda core: True,
    },
    "collab_post_message": {
        "category": "Agent Collaboration", "risk_class": "low",
        "side_effect_level": "mutation", "requires_authorization": False,
        "availability": lambda core: True,
    },
    "collab_join_room": {
        "category": "Agent Collaboration", "risk_class": "low",
        "side_effect_level": "mutation", "requires_authorization": False,
        "availability": lambda core: True,
    },
    "collab_leave_room": {
        "category": "Agent Collaboration", "risk_class": "low",
        "side_effect_level": "mutation", "requires_authorization": False,
        "availability": lambda core: True,
    },
}

# ---------------------------------------------------------------------------
# Phase 5G: availability reasons (truthful UNAVAILABLE reporting, §10/§19)
# ---------------------------------------------------------------------------
# Only used to EXPLAIN an unavailable state; the availability predicate above
# still decides whether a command may dispatch at all.
AVAILABILITY_REASONS: Dict[str, str] = {
    "trading_runtime_status": "TradingRuntimeManager is not initialized in this runtime",
    "recall": "core.db (KnowledgeDB) is not initialized in this runtime",
    "acquired_data": "core.db (KnowledgeDB) is not initialized in this runtime",
    "knowledge_stats": "core.db (KnowledgeDB) is not initialized in this runtime",
    "memory": "core.db (KnowledgeDB) is not initialized in this runtime",
}

# ---------------------------------------------------------------------------
# Phase 5G: extend the governed metadata (NOT a second metadata structure).
# ---------------------------------------------------------------------------
# The promoted ORIGINAL commands get their entry derived from
# ORIGINAL_READONLY_PROMOTIONS. Existing Phase 5E/5F entries are never
# overwritten (setdefault): earlier phases stay authoritative for their own
# commands, and no part of the 244-command inventory becomes hardcoded here.
for _original, _spec in ORIGINAL_READONLY_PROMOTIONS.items():
    _canonical = str(_spec["canonical_id"])
    _risk = str(_spec["risk_class"])
    _side = str(_spec["side_effect_level"])
    _derived = {
        # 5E/5F field vocabulary (preserved for the existing UI/tests)
        "category": _spec.get("category", "Original"),
        "risk_class": "none" if _risk == AUDIT_READ_ONLY else "low",
        "side_effect_level": ("read_only" if _side == AUDIT_SIDE_NONE else "low"),
        "requires_authorization": bool(_spec.get("requires_authorization", False)),
        "availability": _original_availability(_spec),
        # Phase 5G audit metadata
        "original_source": "niblit_core.py",
        "original_name": _original,
        "source_symbol": "niblit_core.py:NiblitCore._register_commands",
        "handler_symbol": _spec.get("evidence", ""),
        "phase5g_risk_class": _risk,
        "phase5g_side_effect_level": _side,
        "llm_safe": True,
        "governed_status": "GOVERNED_EXECUTABLE",
        "unavailable_reason": original_availability_reason(_spec),
        "side_effect_detail": _spec.get("side_effect_detail", ""),
        "aliases": [_original],
    }
    # Merge, never clobber: a Phase 5E/5F entry stays authoritative for the
    # fields it already declares, while every promoted command still carries the
    # full Phase 5G governance record.
    _existing = GOVERNED_COMMAND_METADATA.setdefault(_canonical, {})
    for _key, _value in _derived.items():
        _existing.setdefault(_key, _value)

# ---------------------------------------------------------------------------
# Phase 5F: original-command identity recovery.
#
# Source-derived mapping (niblit_core.py command_registry registrations and
# the ORIGINAL SURFACE comment block) — nothing here is invented:
#   "recall"          -> recall           (niblit_core._cmd_recall)
#   "acquired data"   -> acquired_data    (niblit_core._cmd_acquired_data)
#   "knowledge stats" -> knowledge_stats  (niblit_core._cmd_knowledge_stats)
#   "memory"          -> memory           (niblit_core register("memory", ...))
# The original verbal names are preserved as aliases; the governed
# snake_case tool names stay canonical because the LLM tool loop requires
# identifier-safe tool names.
ORIGINAL_COMMAND_ALIASES: Dict[str, Dict[str, Any]] = {
    "recall": {"original_name": "recall", "aliases": []},
    "acquired_data": {"original_name": "acquired data", "aliases": ["acquired data"]},
    "knowledge_stats": {"original_name": "knowledge stats", "aliases": ["knowledge stats"]},
    "memory": {"original_name": "memory", "aliases": []},
}

# Phase 5G: every promoted ORIGINAL command also keeps its original verbal name
# as a resolvable alias (e.g. "sa-dashboard" -> "sa_dashboard",
# "runtime capabilities" -> "runtime_capabilities"). setdefault keeps the
# Phase 5F knowledge entries above authoritative for their own commands.
for _original, _spec in ORIGINAL_READONLY_PROMOTIONS.items():
    _entry = ORIGINAL_COMMAND_ALIASES.setdefault(
        str(_spec["canonical_id"]), {"original_name": _original, "aliases": []})
    _entry.setdefault("original_name", _original)
    if _original != _entry.get("original_name") and _original not in _entry["aliases"]:
        _entry["aliases"] = [*_entry.get("aliases", []), _original]

# Reverse index: original verbal name -> canonical governed tool name.
_ORIGINAL_TO_CANONICAL: Dict[str, str] = {
    alias: canonical
    for canonical, _meta in ORIGINAL_COMMAND_ALIASES.items()
    for alias in [_meta.get("original_name", canonical),
                  *_meta.get("aliases", [])]
}


def resolve_command_alias(name: str) -> str:
    """Map an original Niblit command name to its canonical governed name.

    Identity recovery only — the returned name is then dispatched through
    the normal governed validation chain (schema -> availability ->
    permission -> LlmToolLoop.invoke). Unknown names pass through unchanged
    and are rejected downstream as unknown_command, as before.
    """
    from modules.command_surface_audit import VARIANT_SPELLINGS
    name = VARIANT_SPELLINGS.get(name, name)
    return _ORIGINAL_TO_CANONICAL.get(name, name)


def _emit_command_event(event_type: str, payload: Dict[str, Any]) -> None:
    """Publish one command.* event; event failures never abort execution."""
    from modules.event_bus import NiblitEvent

    try:
        get_event_bus().publish(NiblitEvent(
            type=event_type, source="core_tool_runtime", payload=payload))
    except Exception as exc:  # pragma: no cover - observability only
        log.warning("[CoreToolRuntime] command event failed (%s): %s",
                    event_type, exc)


def _permission_manager():
    """Existing PermissionManager authority (file-backed check/ask store)."""
    from modules.permission_manager import PermissionManager

    return PermissionManager()


def _command_state(name: str, meta: Dict[str, Any], core: Any) -> str:
    """Truthful runtime state: EXECUTABLE | REQUIRES_AUTHORIZATION |
    UNAVAILABLE. Everything listed here is REGISTERED by construction (the
    registry is derived from the governed loop's own schema registry)."""
    try:
        if not meta["availability"](core):
            return "UNAVAILABLE"
    except Exception:
        return "UNAVAILABLE"
    if meta["requires_authorization"]:
        action = COMMAND_PERMISSION_ACTIONS.get(name, f"command.{name}")
        try:
            granted = bool(_permission_manager().check(action))
        except Exception:
            granted = False
        if not granted:
            return "REQUIRES_AUTHORIZATION"
    return "EXECUTABLE"


def list_governed_commands(core_getter: Optional[Callable] = None) -> Dict[str, Any]:
    """Registry for the Command tab, derived from the governed loop itself.

    A command is never labelled EXECUTABLE merely because a schema exists:
    availability (runtime dependency) and permission (authorization store)
    are evaluated per call against the live core.
    """
    core = core_getter() if callable(core_getter) else None
    loop = get_governed_tool_loop(core_getter or (lambda: None))
    commands = []
    for name in loop.allowed_tool_names():
        schema = loop._schemas.get(name)
        if schema is None and name == "runtime_status":
            from modules.llm_tool_loop import make_runtime_status_tool
            schema = make_runtime_status_tool()
        function = (schema or {}).get("function", {})
        meta = GOVERNED_COMMAND_METADATA.get(name, {
            "category": "Uncategorized", "risk_class": "unknown",
            "side_effect_level": "unknown", "requires_authorization": False,
            "availability": lambda _core: False,
        })
        state = _command_state(name, meta, core)
        identity = ORIGINAL_COMMAND_ALIASES.get(name, {})
        commands.append({
            "name": name,
            "original_name": identity.get("original_name", name),
            "aliases": identity.get("aliases", []),
            "description": function.get("description", ""),
            "category": meta["category"],
            "input_schema": function.get("parameters", {}),
            "state": state,
            "risk_class": meta["risk_class"],
            "side_effect_level": meta["side_effect_level"],
            "requires_authorization": bool(meta["requires_authorization"]),
            "authorization_action": COMMAND_PERMISSION_ACTIONS.get(name),
            # execution_enabled is true ONLY for commands that will actually
            # dispatch right now (the §17 critical success condition).
            "execution_enabled": state == "EXECUTABLE",
            # ── Phase 5G governance detail (additive; §4 says the existing
            # fields and their meanings stay exactly as they were) ──────────
            "governed_status": meta.get("governed_status", "GOVERNED_EXECUTABLE"),
            "audit_risk_class": meta.get("phase5g_risk_class", ""),
            "audit_side_effect_level": meta.get("phase5g_side_effect_level", ""),
            "side_effect_detail": meta.get("side_effect_detail", ""),
            "original_source": meta.get("original_source", ""),
            "source_symbol": meta.get("source_symbol", ""),
            "evidence": meta.get("handler_symbol", ""),
            "unavailable_reason": (
                meta.get("unavailable_reason", "")
                or AVAILABILITY_REASONS.get(name, "")
            ) if state == "UNAVAILABLE" else "",
        })
    return {
        "source": "core_tool_runtime.governed_registry",
        "capability_path": ("UI -> /api/commands/execute -> "
                            "core_tool_runtime -> LlmToolLoop.invoke -> "
                            "registered capability / NiblitToolExecutor"),
        "original_command_count": len(ORIGINAL_READONLY_PROMOTIONS),
        "research_budgets": {
            "max_searches": HARD_CAP_SEARCHES,
            "max_fetches": HARD_CAP_FETCHES,
            "max_rounds": HARD_CAP_ROUNDS,
            "ui_can_raise": False,
        },
        "commands": commands,
        "count": len(commands),
    }


# ---------------------------------------------------------------------------
# Phase 5G: original-surface reconciliation (read-only audit, live inputs).
# ---------------------------------------------------------------------------
def promoted_audit_map() -> Dict[str, Dict[str, Any]]:
    """The Phase 5G promotion table in the shape the audit layer consumes.

    The audit NEVER decides promotion and this module NEVER classifies: the
    table is the single promotion authority and the audit reads it.
    """
    return {
        original: {
            "canonical_id": spec["canonical_id"],
            "risk_class": spec["risk_class"],
            "side_effect_level": spec["side_effect_level"],
            "requires_authorization": bool(spec.get("requires_authorization", False)),
            "evidence": spec.get("evidence", ""),
            "side_effect_detail": spec.get("side_effect_detail", ""),
            "schema": _original_function_schema(
                spec["canonical_id"], "", spec.get("args")),
        }
        for original, spec in ORIGINAL_READONLY_PROMOTIONS.items()
    }


def list_original_command_surface(core_getter: Optional[Callable] = None,
                                  project_root: Optional[str] = None) -> Dict[str, Any]:
    """Reconcile the ORIGINAL command surface with the governed one.

    Composes the read-only audit layer (modules/command_surface_audit.py) with
    the LIVE governed registry. Nothing is registered, dispatched or cached
    here: the audit reads the core registry the core already built, and this
    function only supplies the promotion table and the current governed states.
    """
    core = core_getter() if callable(core_getter) else None
    registry = list_governed_commands(core_getter or (lambda: None))
    states = {c["name"]: c["state"] for c in registry["commands"]}
    reasons = {c["name"]: c.get("unavailable_reason", "")
               for c in registry["commands"] if c.get("unavailable_reason")}
    alias_map: Dict[str, str] = {}
    for canonical, identity in ORIGINAL_COMMAND_ALIASES.items():
        for alias in (identity.get("original_name", canonical),
                      *identity.get("aliases", [])):
            alias_map[alias] = canonical
    # verified spelling variants: the audit keeps ONE canonical identity
    for variant, canonical_name in VARIANT_SPELLINGS.items():
        alias_map.setdefault(
            variant,
            alias_map.get(canonical_name, audit_canonical_id(canonical_name)),
        )
    return build_original_surface_audit(
        core,
        promoted=promoted_audit_map(),
        governed_states=states,
        governed_unavailable_reasons=reasons,
        governed_commands=registry["commands"],
        alias_map=alias_map,
        project_root=project_root,
    )




def layer8_workspace_for_tool(tool_name: str, requested_workspace: str = "") -> str:
    """Resolve a tool's Core-owned resource workspace, never from its arguments."""
    name = str(tool_name or "").strip()
    if name.startswith("mcp_bountyforge_"):
        return "bountyforge"
    if name in {
        "mt5_propose_trade_intent", "observe_trading",
        "run_paper_replay", "run_execution_rehearsal",
    }:
        return "market"
    if name == "run_learning":
        return "learning"
    if name == "run_tests":
        return "code"
    return str(requested_workspace or "command").strip()


#: Desktop mutation capabilities whose handler itself enforces the exact
#: jail, secret refusal, Core digest-bound approval and admission audit.
# Browser mutation tools enforce the Core one-time approval in their handler,
# exactly like the MCP desktop tools below.
BROWSER_HANDLER_APPROVAL_TOOLS = frozenset({
    "browser_navigate", "browser_click", "browser_type", "browser_scroll",
    "browser_open_tab", "browser_switch_tab", "browser_key", "browser_click_at",
})

HANDLER_APPROVAL_DESKTOP_TOOLS = frozenset({
    "mcp_desktop_write_file", "mcp_desktop_edit_file",
    "mcp_desktop_create_directory", "mcp_desktop_delete_file",
    "mcp_desktop_restore_backup", "mcp_desktop_apply_changes",
    "mcp_desktop_move_file", "mcp_desktop_copy_file",
})

#: Shared-workspace edit tool whose handler mints and consumes a one-time Core
#: operator approval bound to the exact path and old/new text. The handler owns
#: the allowlist, exact-match guard, approval and admission audit, so the
#: governed loop reaches it to surface approval_required.
HANDLER_APPROVAL_SHARED_TOOLS = frozenset({"shared_edit", "memory_remember_approved"})


def evaluate_layer8_tool(
    tool_name: str, arguments: Mapping[str, Any], *,
    audit_sink: Callable | None = None,
    approval_consumer_override: Callable | None = None,
):
    """Evaluate a registered side-effecting capability at Core's L6 boundary.

    Read-only/low-risk capabilities retain their existing scope checks. Every
    capability classified as a mutation or execution must map to an explicit
    Layer 8 action; unclassified mutations use the generic human-approval rule.
    """
    from modules.policy_decision_point import PolicyDecisionPoint

    name = str(tool_name or "").strip()
    if name in HANDLER_APPROVAL_DESKTOP_TOOLS:
        # The handler in modules.mcp_desktop_tools owns the jail check, secret
        # refusal, one-time Core approval consumption and admission audit.
        return None
    if name in HANDLER_APPROVAL_SHARED_TOOLS:
        # The shared-workspace edit handler owns the path allowlist, exact-match
        # guard, one-time Core approval consumption and admission audit.
        return None
    if name in BROWSER_HANDLER_APPROVAL_TOOLS:
        # Browser mutation tools consume the existing Core one-time approval
        # inside the handler before Core records a pending renderer action.
        return None
    args = dict(arguments or {})
    meta = GOVERNED_COMMAND_METADATA.get(name, {})
    side_effect = str(
        meta.get("side_effect_level")
        or meta.get("phase5g_side_effect_level")
        or "unknown"
    ).lower()
    requires_authorization = bool(meta.get("requires_authorization"))

    policy_path = Path(__file__).resolve().parent.parent / "contracts" / "governance" / "layer8-policy.v1.json"
    classification = json.loads(policy_path.read_text(encoding="utf-8")).get(
        "tool_classification", {}
    )
    read_only_overrides = set(classification.get("read_only_overrides") or [])
    if name in read_only_overrides:
        return None
    explicit_actions = {
        "workspace_write": "fs.write",
        "workspace_write_spreadsheet": "fs.write",
        "workspace_edit": "fs.write",
        "desktop_create_directory": "fs.write",
        "desktop_edit_file": "fs.write",
        "workspace_delete": "fs.delete",
        "desktop_delete_file": "fs.delete",
        "desktop_write_file": "desktop_write_file",
        "mcp_desktop_write_file": "desktop_write_file",
        "mcp_desktop_run_bounded_command": "desktop_run_bounded_command",
        "desktop_run_bounded_command": "desktop_run_bounded_command",
        "desktop_run_command": "shell.execute",
        "trading.live.dispatch": "trading.live.dispatch",
        "trading.paper.dispatch": "trading.paper.dispatch",
    }
    action_overrides = classification.get("action_overrides") or {}
    action_name = action_overrides.get(name) or explicit_actions.get(name)
    approval_tool_name = name
    if name == "mcp_desktop_write_file":
        approval_tool_name = "desktop_write_file"
    elif name == "mcp_desktop_run_bounded_command":
        approval_tool_name = "desktop_run_bounded_command"

    if action_name is None:
        if not requires_authorization and side_effect in {"read_only", "none", "low"}:
            return None
        if side_effect == "unknown" and not requires_authorization:
            action_name = str(classification.get("default_effect") or "tool.unclassified")
        else:
            action_name = "tool.mutate"

    scope = current_command_scope()
    principal_context = scope.get("principal_context")
    principal_context = dict(principal_context) if isinstance(principal_context, Mapping) else {}
    principal_id = str(principal_context.get("principal_id") or "").strip()
    workspace_id = layer8_workspace_for_tool(
        name, str(scope.get("workspace_id") or "").strip()
    )
    request_id = str(scope.get("request_id") or "").strip()

    resolved: dict[str, Any] = {}
    try:
        from modules.workspace_selection import (
            load_workspace_settings, resolve_workspace_selection,
        )
        settings = load_workspace_settings()
        selection = resolve_workspace_selection(
            settings, explicit_workspace_id=workspace_id or None,
        )
        root = str(Path(selection["root_path"]).resolve())
        role = str(principal_context.get("role") or "").strip()
        scopes = principal_context.get("scopes") or []
        workspaces = principal_context.get("workspaces") or []
        if workspaces and workspace_id and workspace_id not in workspaces:
            raise ValueError("workspace_not_permitted")
        allowed_commands = sorted(
            set(settings["allowed_command_profiles_by_role"].get(role, []))
            & set(settings["allowed_command_profiles_by_workspace"].get(
                selection["workspace_id"], []))
        )
        resolved = {
            **principal_context,
            "principal_id": principal_id,
            "active": bool(principal_id and principal_context.get("auth_method")),
            "registered_workspace_roots": [root],
            "approved_workspace_roots": (
                [root] if "niblit.engineering" in scopes else []
            ),
            "server_allowed_command_ids": allowed_commands,
            "execution_enabled": (
                role in {"niblit.operator", "niblit.engineering_operator"}
                and "niblit.engineering" in scopes
            ),
        }
    except Exception:
        resolved = {}

    root_path = ""
    roots = resolved.get("registered_workspace_roots") or []
    if roots:
        root_path = str(roots[0])
    raw_path = (
        args.get("target_path") or args.get("path")
        or args.get("file_path") or args.get("directory")
    )
    if raw_path:
        candidate = Path(str(raw_path)).expanduser()
        if not candidate.is_absolute() and root_path:
            candidate = Path(root_path) / candidate
        resource_path = str(candidate)
    else:
        resource_path = root_path

    def principal_resolver(requested_id: str) -> Mapping[str, Any]:
        if requested_id and requested_id == principal_id and resolved:
            return resolved
        return {}

    def approval_consumer(**kwargs: Any) -> Mapping[str, Any]:
        from modules.approval_authority import consume_approval
        return consume_approval(**kwargs)

    try:
        from modules import telemetry
        trace_id = telemetry.current_trace_id() or request_id
    except Exception:
        trace_id = request_id
    context = {
        "trace_id": trace_id,
        "approval_id": str(scope.get("approval_id") or ""),
        "approval_tool_name": approval_tool_name,
    }
    for key in (
        "requested_bytes", "requested_entries", "timeout_seconds",
        "output_chars", "argv_count",
    ):
        if key in args:
            context[key] = args[key]

    pdp = PolicyDecisionPoint(
        principal_resolver=principal_resolver,
        approval_consumer=approval_consumer_override or approval_consumer,
        audit_sink=audit_sink,
    )
    return pdp.evaluate(
        subject=principal_id,
        action={"tool_name": action_name, "arguments": args},
        resource={"path": resource_path},
        context=context,
    )


def execute_governed_command(core_getter: Optional[Callable] = None,
                             name: str = "",
                             arguments: Optional[Dict[str, Any]] = None,
                             request_id: str = "",
                             workspace_id: str = "",
                             actor_id: str = "",
                             principal_context: Mapping[str, Any] | None = None,
                             approval_id: str | None = None) -> Dict[str, Any]:
    """Validation chain -> governed dispatch -> real result -> EventBus.

    Never turns failure into success and never silently substitutes another
    command: unknown / malformed / unauthorized / unavailable are all
    returned as distinct truthful statuses.
    """
    core = core_getter() if callable(core_getter) else None
    loop = get_governed_tool_loop(core_getter or (lambda: None))
    requested_name = str(name or "").strip()
    # Phase 5F: original Niblit command names are accepted as aliases and
    # dispatched to the canonical governed capability. The result reports
    # the requested name truthfully (with alias_of) — execution itself is
    # unchanged: same validation chain, same LlmToolLoop.invoke.
    command_name = resolve_command_alias(requested_name)
    base = {"command": requested_name, "request_id": request_id or ""}
    if command_name != requested_name:
        base["alias_of"] = command_name

    # 1) known command?
    if command_name not in loop.allowed_tool_names():
        _emit_command_event("command.execution.rejected", {
            **base, "reason": "unknown_command",
            "registered": loop.allowed_tool_names(),
        })
        return {**base, "status": "rejected", "result": None,
                "error": f"unknown_command: {command_name!r}"}

    # 2) schema + argument validation (§6 order: schema BEFORE permission)
    pre_error = loop.prevalidate(command_name, arguments or {})
    if pre_error is not None:
        _emit_command_event("command.execution.rejected", {
            **base, "reason": "schema_validation", "error": pre_error,
        })
        return {**base, "status": "rejected", "result": None,
                "error": pre_error}

    meta = GOVERNED_COMMAND_METADATA.get(command_name, {})
    # 3) runtime dependency available?
    try:
        available = bool(meta.get("availability", lambda _c: False)(core))
    except Exception:
        available = False
    if not available:
        _emit_command_event("command.execution.rejected", {
            **base, "reason": "unavailable",
            "detail": "required runtime dependency is not available",
        })
        return {**base, "status": "unavailable", "result": None,
                "error": "capability dependency not available"}

    # 4) permission / authorization?
    action = COMMAND_PERMISSION_ACTIONS.get(command_name)
    scope_principal = (principal_context if isinstance(principal_context, Mapping)
                       else current_command_scope().get("principal_context"))
    scope_principal_id = str((scope_principal or {}).get("principal_id") or actor_id or "").strip()
    handler_approved_buffy = (command_name in HANDLER_APPROVAL_DESKTOP_TOOLS
                              and scope_principal_id == "buffy.agent")
    handler_approved = (handler_approved_buffy
                        or command_name in HANDLER_APPROVAL_SHARED_TOOLS)
    if meta.get("requires_authorization") and not handler_approved:
        try:
            granted = bool(_permission_manager().check(action))
        except Exception:
            granted = False
        if not granted:
            _emit_command_event("command.authorization.requested", {
                **base, "action": action,
                "reason": "mutation capability requires explicit grant",
            })
            return {**base, "status": "authorization_required",
                    "result": None,
                    "error": (f"authorization required for {action!r}; "
                              "grant it in the operator permission store"),
                    "authorization_action": action}

    # 4) governed dispatch (same path as the LLM: schema validation +
    #    _tool_map dispatch inside LlmToolLoop.invoke).
    _emit_command_event("command.execution.started", {
        **base, "workspace_id": workspace_id, "actor_id": actor_id})
    # The capability receives the caller's identity from this context, never
    # from model-supplied arguments.
    with command_scope(
        workspace_id=workspace_id, actor_id=actor_id,
        request_id=str(base.get("request_id") or ""),
        principal_context=principal_context, approval_id=approval_id,
    ):
        outcome = loop.invoke(command_name, arguments or {})
    status = outcome.get("status", "error")
    _emit_command_event("command.execution.completed", {
        **base, "status": status,
        "duration_ms": outcome.get("duration_ms"),
        **({"error": outcome.get("error")} if outcome.get("error") else {}),
    })
    if status == "rejected":
        _emit_command_event("command.execution.rejected", {
            **base, "reason": "schema_validation",
            "error": outcome.get("error"),
        })
    # JSON-safe result: capability results may embed live objects (e.g. a
    # market-data provider). The LLM loop already tolerates these via
    # json.dumps(default=str); the command boundary must too, so the endpoint
    # never 500s on serialization.
    result = outcome.get("result")
    if result is not None:
        try:
            json.dumps(result)
        except TypeError:
            result = json.loads(json.dumps(result, default=str))
    return {
        **base,
        "status": status,
        "result": result,
        "error": outcome.get("error"),
        "duration_ms": outcome.get("duration_ms"),
        "governance": {
            "schema_validated": True,
            "permission_action": action,
            "workspace_id": workspace_id,
            "actor_id": actor_id,
            "executor": "core_tool_runtime.LlmToolLoop.invoke",
            "dispatch_path": "identical to the LLM tool loop",
        },
    }
