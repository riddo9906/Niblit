"""modules/guff_council.py — Unified GUFF Collaborative Intelligence & Code Review.

Reconciles GUFF specialist roles (Planner, Analyst, Developer, Reasoner, Vision,
Code Reviewer, Council) directly onto existing Niblit subsystems without
creating duplicate orchestrators or parallel tool layers.
"""

from __future__ import annotations

import ast
import logging
import os
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

log = logging.getLogger("Niblit.GuffCouncil")

GUFF_ROLES: tuple[str, ...] = (
    "planner",
    "analyst",
    "developer",
    "reasoner",
    "vision",
    "reviewer",
    "council",
)


@dataclass
class SpecialistContribution:
    role: str
    model_id: str
    summary: str
    artifacts: Dict[str, Any] = field(default_factory=dict)
    confidence: float = 0.8
    latency_ms: float = 0.0
    passed: bool = True
    provider: str = ""
    local: bool = True
    correlation_id: str = ""
    ts: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "role": self.role,
            "model_id": self.model_id,
            "provider": self.provider,
            "local": self.local,
            "correlation_id": self.correlation_id,
            "summary": self.summary,
            "artifacts": dict(self.artifacts),
            "confidence": round(self.confidence, 3),
            "latency_ms": round(self.latency_ms, 2),
            "passed": self.passed,
            "ts": self.ts,
        }


@dataclass
class GuffChallenge:
    challenger: str
    target_role: str
    severity: str  # "blocker" | "warning" | "info"
    claim: str
    evidence: str = ""
    resolved: bool = False
    resolution: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "challenger": self.challenger,
            "target_role": self.target_role,
            "severity": self.severity,
            "claim": self.claim,
            "evidence": self.evidence,
            "resolved": self.resolved,
            "resolution": self.resolution,
        }


@dataclass
class CodeReviewFinding:
    severity: str  # "error" | "warning" | "info"
    source: str    # "quality" | "change_analyzer" | "architecture" | "reasoner" | "tests"
    file_path: str
    rule: str
    message: str
    line: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "severity": self.severity,
            "source": self.source,
            "file_path": self.file_path,
            "rule": self.rule,
            "message": self.message,
            "line": self.line,
        }


@dataclass
class CodeReviewReport:
    target: str
    approved: bool
    risk_level: str  # "low" | "medium" | "high" | "critical"
    score: int
    findings: List[CodeReviewFinding] = field(default_factory=list)
    challenges: List[GuffChallenge] = field(default_factory=list)
    verification: Dict[str, Any] = field(default_factory=dict)
    summary: str = ""
    evidence: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "target": self.target,
            "approved": self.approved,
            "risk_level": self.risk_level,
            "score": self.score,
            "findings": [f.to_dict() for f in self.findings],
            "challenges": [c.to_dict() for c in self.challenges],
            "verification": dict(self.verification),
            "summary": self.summary,
            "evidence": dict(self.evidence),
        }


@dataclass
class GuffSessionState:
    session_id: str
    goal: str
    repo_roots: List[str] = field(default_factory=list)
    plan: List[Dict[str, Any]] = field(default_factory=list)
    evidence: List[Dict[str, Any]] = field(default_factory=list)
    visual_evidence: List[Dict[str, Any]] = field(default_factory=list)
    contributions: List[SpecialistContribution] = field(default_factory=list)
    challenges: List[GuffChallenge] = field(default_factory=list)
    review_report: Optional[CodeReviewReport] = None
    verdict: str = "pending"   # "approved" | "changes_requested" | "blocked" | "pending"
    consensus: bool = False
    dissent: List[str] = field(default_factory=list)
    routing: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    inference_policy: str = "local_only"
    status: str = "initialized"
    created_ts: float = field(default_factory=time.time)
    updated_ts: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "session_id": self.session_id,
            "goal": self.goal,
            "repo_roots": list(self.repo_roots),
            "plan": list(self.plan),
            "evidence": list(self.evidence),
            "visual_evidence": list(self.visual_evidence),
            "contributions": [c.to_dict() for c in self.contributions],
            "challenges": [c.to_dict() for c in self.challenges],
            "review_report": self.review_report.to_dict() if self.review_report else None,
            "verdict": self.verdict,
            "consensus": self.consensus,
            "dissent": list(self.dissent),
            "routing": {k: dict(v) for k, v in self.routing.items()},
            "inference_policy": self.inference_policy,
            "status": self.status,
            "created_ts": self.created_ts,
            "updated_ts": self.updated_ts,
        }

    def to_ref(self) -> Dict[str, Any]:
        """Ledger-safe reference: verdict facts and counts, never the payload.

        The task ledger must not hold a second copy of the session: larger
        artifacts (contributions, evidence, review findings) stay with the
        session that produced them.
        """
        report = self.review_report
        return {
            "session_id": self.session_id,
            "goal": self.goal,
            "status": self.status,
            "verdict": self.verdict,
            "consensus": self.consensus,
            "dissent": list(self.dissent),
            "inference_policy": self.inference_policy,
            "routing": {k: dict(v) for k, v in self.routing.items()},
            "review_approved": None if report is None else bool(report.approved),
            "evidence_counts": {
                "evidence": len(self.evidence),
                "visual_evidence": len(self.visual_evidence),
                "contributions": len(self.contributions),
                "challenges": len(self.challenges),
                "findings": len(report.findings) if report else 0,
            },
        }


class GuffCodeReviewer:
    """Native GUFF Code Review uniting static quality, regression analysis,
    structural complexity, test verification, and adversarial Reasoner checks.
    """

    def __init__(self) -> None:
        self._quality = None
        self._analyzer = None
        try:
            from modules.code_quality_checker import get_code_quality_checker
            self._quality = get_code_quality_checker()
        except Exception:
            pass
        try:
            from modules.copilot_change_analyzer import CopilotChangeAnalyzer
            self._analyzer = CopilotChangeAnalyzer()
        except Exception:
            pass

    @staticmethod
    def _lang_for_path(path: str) -> Optional[str]:
        low = path.lower()
        if low.endswith(".py"):
            return "python"
        if low.endswith((".js", ".jsx", ".ts", ".tsx")):
            return "javascript"
        if low.endswith((".sh", ".bash")):
            return "bash"
        return None

    def _collect_git_diff(self, repo_root: str) -> str:
        try:
            proc = subprocess.run(
                ["git", "-C", repo_root, "diff", "--unified=2"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8,
                check=False,
            )
            return proc.stdout[:12000] if proc.returncode == 0 else ""
        except Exception:
            return ""

    def review(
        self,
        *,
        target: str = ".",
        files: Optional[List[str]] = None,
        code_snippets: Optional[Dict[str, str]] = None,
        diff_text: str = "",
        change_metadata: Optional[Dict[str, Any]] = None,
        verification_result: Optional[Dict[str, Any]] = None,
        github_evidence: Optional[Dict[str, Any]] = None,
    ) -> CodeReviewReport:
        findings: List[CodeReviewFinding] = []
        challenges: List[GuffChallenge] = []
        score = 100
        touched: List[str] = list(files or [])

        # 1. Inspect provided snippets or on-disk files
        sources: Dict[str, str] = dict(code_snippets or {})
        for fpath in touched:
            if fpath not in sources and os.path.isfile(fpath):
                try:
                    sources[fpath] = Path(fpath).read_text(encoding="utf-8", errors="ignore")
                except Exception:
                    pass

        for fpath, content in sources.items():
            lang = self._lang_for_path(fpath)
            if lang and self._quality is not None:
                res = self._quality.check(lang, content)
                for issue in res.issues:
                    findings.append(CodeReviewFinding(
                        severity=issue.severity,
                        source="quality",
                        file_path=fpath,
                        rule=issue.rule,
                        message=issue.message,
                        line=issue.line,
                    ))
                    score -= 20 if issue.severity == "error" else (5 if issue.severity == "warning" else 1)

            if lang == "python":
                try:
                    tree = ast.parse(content)
                    for node in ast.walk(tree):
                        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            end_ln = getattr(node, "end_lineno", node.lineno)
                            if end_ln - node.lineno > 80:
                                findings.append(CodeReviewFinding(
                                    severity="warning",
                                    source="architecture",
                                    file_path=fpath,
                                    rule="long-function",
                                    message=f"Function '{node.name}' spans {end_ln - node.lineno} lines (>80).",
                                    line=node.lineno,
                                ))
                                score -= 5
                except SyntaxError as exc:
                    findings.append(CodeReviewFinding(
                        severity="error",
                        source="architecture",
                        file_path=fpath,
                        rule="syntax-error",
                        message=str(exc),
                        line=exc.lineno or 0,
                    ))
                    score -= 20

        # 2. Regression / architectural safety check via CopilotChangeAnalyzer
        if self._analyzer is not None:
            meta = dict(change_metadata or {})
            meta.setdefault("touched_files", touched or list(sources.keys()))
            assessment = self._analyzer.classify_change(meta)
            for risk in assessment.risks:
                sev = "error" if assessment.blocked else "warning"
                findings.append(CodeReviewFinding(
                    severity=sev,
                    source="change_analyzer",
                    file_path=",".join(meta.get("touched_files", [])) or target,
                    rule=assessment.change_type.lower(),
                    message=risk,
                ))
                score -= 20 if sev == "error" else 8

        # 3. Diff inspection (if target is a git repo and no diff provided)
        effective_diff = diff_text
        if not effective_diff and os.path.isdir(target):
            effective_diff = self._collect_git_diff(target)

        # 3b. External engineering evidence (CI result, PR diff). A failed CI
        # run is a blocker; absent CI is a warning, never a silent pass.
        evidence: Dict[str, Any] = dict(github_evidence or {})
        if evidence:
            ci_status = str(evidence.get("ci_status") or "").strip().lower()
            if ci_status == "failure":
                challenges.append(GuffChallenge(
                    challenger="ci",
                    target_role="developer",
                    severity="blocker",
                    claim="CI reported failure for this change.",
                    evidence=str(evidence.get("ci_url") or evidence.get("pr") or "ci_status=failure"),
                ))
                score -= 25
            elif ci_status in ("", "unknown", "none"):
                challenges.append(GuffChallenge(
                    challenger="reviewer",
                    target_role="developer",
                    severity="warning",
                    claim="No CI result is attached to this change; review rests on local evidence only.",
                    evidence="ci_status missing",
                ))
            if not effective_diff and evidence.get("diff"):
                effective_diff = str(evidence.get("diff"))

        # 4. Adversarial Reasoner challenges
        verification = dict(verification_result or {})
        if not verification:
            challenges.append(GuffChallenge(
                challenger="reasoner",
                target_role="developer",
                severity="warning",
                claim="No test or runtime verification evidence attached to this change.",
                evidence="verification_result is empty",
            ))
            score -= 5
        elif verification.get("passed") is False:
            challenges.append(GuffChallenge(
                challenger="reasoner",
                target_role="developer",
                severity="blocker",
                claim="Verification suite reported failures.",
                evidence=str(verification.get("summary") or verification.get("error") or "failed"),
            ))
            score -= 25

        if verification and (
            verification.get("self_reported") is True
            or str(verification.get("source") or "").strip().lower() in {"developer", "author", "self"}
        ):
            # The author cannot be the only witness to their own change.
            challenges.append(GuffChallenge(
                challenger="reviewer",
                target_role="developer",
                severity="warning",
                claim="Verification evidence is self-reported by the author and is not independent.",
                evidence=str(verification.get("summary") or verification.get("source") or "self_reported"),
            ))
            score -= 5

        if effective_diff and "except:" in effective_diff:
            challenges.append(GuffChallenge(
                challenger="reasoner",
                target_role="developer",
                severity="warning",
                claim="Diff introduces a bare except clause that can mask failures.",
                evidence="Found 'except:' in diff",
            ))

        score = max(0, min(100, score))
        has_error = any(f.severity == "error" for f in findings)
        has_blocker = any(c.severity == "blocker" and not c.resolved for c in challenges)
        approved = not has_error and not has_blocker

        if has_blocker or has_error:
            risk_level = "high" if score < 60 else "medium"
        elif any(f.severity == "warning" for f in findings) or challenges:
            risk_level = "medium" if score < 85 else "low"
        else:
            risk_level = "low"

        summary = (
            f"GUFF Code Review {'APPROVED' if approved else 'CHANGES REQUESTED'} "
            f"(score={score}/100, risk={risk_level}, findings={len(findings)}, "
            f"challenges={len(challenges)})"
        )
        return CodeReviewReport(
            target=target,
            approved=approved,
            risk_level=risk_level,
            score=score,
            findings=findings,
            challenges=challenges,
            verification=verification,
            summary=summary,
            evidence=evidence,
        )


class GovernedInferenceCaller:
    """GUFF's live caller, backed by Core's governed inference gateway.

    There is deliberately no Cloud path here: every answer comes from the local
    llama-server through ``/api/v1/inference/chat``'s gateway, which writes one
    audit row and returns a correlation id. A ``local_only`` session therefore
    cannot silently reach a remote provider - there is nothing to reach.

    The selected model is passed as ``expected_model_id`` so the gateway refuses
    to answer with a different model than the one the contribution discloses.
    """

    def __init__(self, *, local_only: bool = True) -> None:
        self.local_only = local_only
        self.correlation_ids: Dict[str, str] = {}
        self.failures: Dict[str, Dict[str, str]] = {}

    def __call__(
        self,
        role: str,
        model_id: str,
        messages: List[Dict[str, str]],
        max_tokens: int = 512,
    ) -> str:
        try:
            from modules.native_inference_gateway import (
                InferenceError,
                get_native_inference_gateway,
            )
        except Exception as exc:  # pragma: no cover - import guard
            log.debug("[GuffCouncil] inference gateway unavailable: %s", exc)
            return ""
        try:
            result = get_native_inference_gateway().chat(
                messages,
                max_tokens=max_tokens,
                expected_model_id=model_id,
            )
        except InferenceError as exc:
            # Record the refusal so the council can disclose the skipped role
            # instead of silently contributing nothing.
            self.failures[role] = {
                "code": exc.code,
                "correlation_id": str(exc.correlation_id or ""),
            }
            log.debug(
                "[GuffCouncil] governed inference refused role=%s model=%s code=%s cid=%s",
                role, model_id, exc.code, exc.correlation_id,
            )
            return ""
        except Exception as exc:  # pragma: no cover - defensive
            log.debug("[GuffCouncil] governed inference failed role=%s: %s", role, exc)
            return ""
        self.correlation_ids[role] = str(result.get("correlation_id") or "")
        return str(result.get("text") or "").strip()


class CouncilCoordinator:
    """Convenes GUFF specialists over a shared GuffSessionState."""

    def __init__(
        self,
        event_bus: Optional[Any] = None,
        *,
        max_sessions: int = 32,
    ) -> None:
        self._lock = threading.Lock()
        # Bounded: a lookup cache for interactive runs, not a durable store.
        # Durable runs skip it entirely (``retain_session=False``).
        self._sessions: Dict[str, GuffSessionState] = {}
        self._max_sessions = max(1, int(max_sessions))
        self._event_bus = event_bus
        self._reviewer = GuffCodeReviewer()

    def _select_model(self, role: str, *, local_only: bool = True) -> str:
        role_caps = {
            "vision": "vision",
            "developer": "code_generation",
            "planner": "tool_planning",
            "reasoner": "chat",
            "analyst": "chat",
        }
        req_cap = role_caps.get(role.lower(), "chat")
        try:
            from modules.native_llm_api import get_native_registry
            models = get_native_registry().list_models()
            verified = [
                m for m in models
                if m.get("validation_status") == "verified"
                and (not local_only or str(m.get("source_provenance", "")).startswith("local"))
                and req_cap in (m.get("capabilities") or [])
            ]
            active_match = next((m for m in verified if m.get("active")), None)
            if active_match:
                return str(active_match["model_id"])
            if verified:
                return str(verified[0]["model_id"])
        except Exception:
            pass
        try:
            from modules.model_orchestrator import get_model_orchestrator
            selected = get_model_orchestrator().select_for_guff_role(role).model_id
            if local_only and any(r in str(selected).lower() for r in ("openai", "anthropic", "remote", "deepseek-v3")):
                return "qwen2.5-coder-3b"
            return selected
        except Exception:
            return "qwen2.5-coder-3b"

    def _route(self, role: str, *, local_only: bool = True) -> Dict[str, Any]:
        """Resolve role → model plus the provider that would actually run."""
        model_id = self._select_model(role, local_only=local_only)
        provider = "unresolved_local"
        provenance = ""
        active_model_id = ""
        try:
            from modules.native_llm_api import get_native_registry
            models = get_native_registry().list_models()
            record = next((m for m in models if m.get("model_id") == model_id), None)
            active = next((m for m in models if m.get("active")), None)
            active_model_id = str((active or {}).get("model_id") or "")
            if record:
                provenance = str(record.get("source_provenance") or "")
                provider = (
                    "local_llama_cpp" if provenance.startswith("local")
                    else f"remote:{provenance or 'unknown'}"
                )
        except Exception:
            pass
        runnable = bool(active_model_id) and model_id == active_model_id
        return {
            "model_id": model_id,
            "provider": provider,
            "provenance": provenance,
            "local_only": local_only,
            "active_model_id": active_model_id,
            "runnable": runnable,
            "reason": "" if runnable else "model_not_active",
        }

    def _record_metric(
        self,
        role: str,
        passed: bool,
        *,
        defects_caught: int = 0,
        latency_ms: float = 0.0,
        overridden: bool = False,
    ) -> None:
        try:
            from modules.evaluation_engine import get_evaluation_engine
            get_evaluation_engine().record_specialist_outcome(
                role,
                passed,
                defects_caught=defects_caught,
                latency_ms=latency_ms,
                overridden=overridden,
            )
        except Exception:
            pass

    def _publish(self, event_name: str, payload: Dict[str, Any]) -> None:
        if self._event_bus is None:
            return
        try:
            from core.event_bus import Event, EventType
            self._event_bus.publish(Event(
                type=EventType.TASK_COMPLETED,
                payload={"guff_event": event_name, **payload},
                source="guff_council",
            ))
        except Exception:
            pass

    def get_session(self, session_id: str) -> Optional[GuffSessionState]:
        with self._lock:
            return self._sessions.get(session_id)

    @staticmethod
    def _default_live_llm_caller(
        role: str,
        model_id: str,
        messages: List[Dict[str, str]],
        max_tokens: int = 512,
    ) -> str:
        """Backwards-compatible entry point; the governed caller is the path."""
        return GovernedInferenceCaller()(role, model_id, messages, max_tokens)

    def run_council(
        self,
        goal: str,
        *,
        repo_roots: Optional[List[str]] = None,
        target: str = ".",
        files: Optional[List[str]] = None,
        code_snippets: Optional[Dict[str, str]] = None,
        diff_text: str = "",
        visual_inputs: Optional[List[Any]] = None,
        context_refs: Optional[List[Dict[str, Any]]] = None,
        use_memory_context: bool = False,
        memory_store: Optional[Any] = None,
        verification_result: Optional[Dict[str, Any]] = None,
        developer_fn: Optional[Callable[[GuffSessionState], Dict[str, Any]]] = None,
        llm_caller: Optional[Callable[[str, str, List[Dict[str, str]], int], str]] = None,
        use_live_llm: bool = False,
        retain_session: bool = True,
        inference_policy: str = "local_only",
    ) -> GuffSessionState:
        """Execute a bounded GUFF Council cycle with shared state and verification.

        ``retain_session=False`` runs the cycle without keeping the session in
        memory; the durable task ledger records ``session.to_ref()`` instead.
        Retained sessions are evicted oldest-first past ``max_sessions``.
        """
        policy = (inference_policy or "local_only").strip().lower()
        if policy not in ("local_only", "allow_remote"):
            raise ValueError(f"invalid_inference_policy:{inference_policy}")
        local_only = policy == "local_only"
        session = GuffSessionState(
            session_id=str(uuid.uuid4()),
            goal=goal,
            repo_roots=list(repo_roots or [target]),
            status="running",
            inference_policy=policy,
        )
        if retain_session:
            with self._lock:
                self._sessions[session.session_id] = session
                while len(self._sessions) > self._max_sessions:
                    self._sessions.pop(next(iter(self._sessions)))

        caller = llm_caller or (GovernedInferenceCaller(local_only=local_only) if use_live_llm else None)

        # 1. Planner — scope work across repositories
        t0 = time.monotonic()
        plan_steps = [
            {"step": 1, "role": "analyst", "action": "inspect_context_and_repos", "roots": session.repo_roots},
            {"step": 2, "role": "developer", "action": "implement_or_prepare_changes"},
            {"step": 3, "role": "reasoner", "action": "challenge_assumptions_and_invariants"},
            {"step": 4, "role": "reviewer", "action": "run_native_code_review"},
            {"step": 5, "role": "council", "action": "reconcile_and_emit_verdict"},
        ]
        session.plan = plan_steps
        dt = (time.monotonic() - t0) * 1000.0
        session.contributions.append(SpecialistContribution(
            role="planner",
            model_id=self._select_model("planner", local_only=local_only),
            summary=f"Scoped {len(plan_steps)} steps across {len(session.repo_roots)} repo root(s).",
            artifacts={"steps": plan_steps},
            latency_ms=dt,
        ))
        self._record_metric("planner", True, latency_ms=dt)

        # 2. Vision (optional) — inspect screenshots / NDC frames via MultimodalIntelligence + Vision LLM
        if visual_inputs:
            tv = time.monotonic()
            vision_model = self._select_model("vision", local_only=local_only)
            vision_notes: List[str] = []
            try:
                import base64
                from modules.multimodal_intelligence import MultimodalIntelligence
                mm = MultimodalIntelligence()
                for item in visual_inputs:
                    res = mm.process(item, modality="image", context=goal)
                    entry = res.to_dict()
                    if caller is not None:
                        b64_payload = ""
                        fmt = str((res.metadata or {}).get("format") or "png")
                        if fmt == "unknown":
                            fmt = "png"
                        if isinstance(item, (bytes, bytearray)):
                            b64_payload = base64.b64encode(bytes(item)).decode("ascii")
                        elif isinstance(item, dict) and item.get("base64"):
                            b64_payload = str(item["base64"]).split(",")[-1]
                        elif isinstance(item, dict) and item.get("path") and os.path.isfile(str(item["path"])):
                            with open(str(item["path"]), "rb") as fh:
                                b64_payload = base64.b64encode(fh.read()).decode("ascii")
                        elif isinstance(item, str) and os.path.isfile(item.strip()):
                            with open(item.strip(), "rb") as fh:
                                b64_payload = base64.b64encode(fh.read()).decode("ascii")
                        user_content: Any
                        if b64_payload:
                            user_content = [
                                {"type": "text", "text": f"Goal: {goal}\nMetadata: {res.content}\nInspect this visual input concisely."},
                                {"type": "image_url", "image_url": {"url": f"data:image/{fmt};base64,{b64_payload}"}},
                            ]
                        else:
                            user_content = f"Goal: {goal}\nVisual metadata: {res.content}\nSummarize visual implications."
                        v_note = caller(
                            "vision",
                            vision_model,
                            [
                                {"role": "system", "content": "You are GUFF Vision. Describe UI, layout, errors, or visual state concisely."},
                                {"role": "user", "content": user_content},
                            ],
                            384,
                        ) or ""
                        if v_note:
                            entry["vision_note"] = v_note
                            vision_notes.append(v_note)
                    session.visual_evidence.append(entry)
            except Exception as exc:
                session.visual_evidence.append({"error": str(exc)})
            dtv = (time.monotonic() - tv) * 1000.0
            session.contributions.append(SpecialistContribution(
                role="vision",
                model_id=vision_model,
                summary=vision_notes[0][:240] if vision_notes else f"Processed {len(session.visual_evidence)} visual input(s).",
                artifacts={"visual_count": len(session.visual_evidence), **({"vision_notes": vision_notes} if vision_notes else {})},
                latency_ms=dtv,
            ))
            self._record_metric("vision", True, latency_ms=dtv)

        # 3. Analyst — gather repo/KB evidence (+ optional typed Qdrant/KB provenance + LLM synthesis)
        ta = time.monotonic()
        existing_files = [f for f in (files or []) if os.path.exists(f)]
        assembled_ctx: Optional[Dict[str, Any]] = None
        if use_memory_context and context_refs is None:
            try:
                from modules import guff_context
                assembled_ctx = guff_context.assemble(goal, store=memory_store, top_k=5)
                context_refs = guff_context.refs(assembled_ctx)
            except Exception as exc:
                assembled_ctx = {"items": [], "unavailable": type(exc).__name__}

        analyst_model = self._select_model("analyst", local_only=local_only)
        analyst_note = ""
        if caller is not None:
            ctx_lines = ""
            if assembled_ctx and assembled_ctx.get("items"):
                ctx_lines = "\nMemory Context:\n" + "\n".join(
                    f"- [{item['kind']} | {item['provenance']}] {str(item['text'])[:240]}"
                    for item in assembled_ctx["items"][:5]
                )
            analyst_note = caller(
                "analyst",
                analyst_model,
                [
                    {"role": "system", "content": "You are GUFF Analyst. Summarize verified repo evidence and gaps concisely."},
                    {"role": "user", "content": f"Goal: {goal}\nRoots: {session.repo_roots}\nFiles: {existing_files[:20]}{ctx_lines}"},
                ],
                512,
            ) or ""
        session.evidence.append({
            "type": "repo_scope",
            "target": target,
            "existing_files": existing_files,
            "visual_evidence_count": len(session.visual_evidence),
            **({"analyst_note": analyst_note} if analyst_note else {}),
        })
        if assembled_ctx and assembled_ctx.get("unavailable"):
            session.evidence.append({
                "type": "context_status",
                "unavailable": assembled_ctx["unavailable"],
            })
        if context_refs:
            # Provenance references only: the council records where context
            # came from, it does not copy memory or write to it.
            session.evidence.append({
                "type": "context_refs",
                "items": [dict(item) for item in list(context_refs)[:20]],
            })
        dta = (time.monotonic() - ta) * 1000.0
        session.contributions.append(SpecialistContribution(
            role="analyst",
            model_id=analyst_model,
            summary=analyst_note[:240] if analyst_note else f"Verified {len(existing_files)} file(s) and {len(session.repo_roots)} repo root(s).",
            artifacts={"existing_files": existing_files, **({"analyst_note": analyst_note} if analyst_note else {})},
            latency_ms=dta,
        ))
        self._record_metric("analyst", True, latency_ms=dta)

        # 4. Developer — execute hook or record provided change payload
        td = time.monotonic()
        dev_artifacts: Dict[str, Any] = {"files": list(files or []), "snippets": list((code_snippets or {}).keys())}
        dev_ok = True
        if developer_fn is not None:
            try:
                dev_out = developer_fn(session) or {}
                dev_artifacts.update(dev_out)
                if isinstance(dev_out.get("code_snippets"), dict):
                    code_snippets = {**(code_snippets or {}), **dev_out["code_snippets"]}
                if isinstance(dev_out.get("verification_result"), dict) and not verification_result:
                    verification_result = dev_out["verification_result"]
            except Exception as exc:
                dev_ok = False
                dev_artifacts["error"] = str(exc)
        dtd = (time.monotonic() - td) * 1000.0
        session.contributions.append(SpecialistContribution(
            role="developer",
            model_id=self._select_model("developer", local_only=local_only),
            summary="Prepared implementation payload." if dev_ok else f"Developer failed: {dev_artifacts.get('error')}",
            artifacts=dev_artifacts,
            passed=dev_ok,
            latency_ms=dtd,
        ))
        self._record_metric("developer", dev_ok, latency_ms=dtd)

        # 5. Native Code Review + Reasoner Challenge
        tr = time.monotonic()
        report = self._reviewer.review(
            target=target,
            files=files,
            code_snippets=code_snippets,
            diff_text=diff_text,
            verification_result=verification_result,
        )
        reasoner_model = self._select_model("reasoner", local_only=local_only)
        if caller is not None:
            critique = caller(
                "reasoner",
                reasoner_model,
                [
                    {"role": "system", "content": "You are GUFF Reasoner. Challenge flaws, missing edge cases, or unverified assumptions. Prefix blocking issues with 'BLOCKER:'."},
                    {"role": "user", "content": f"Goal: {goal}\nReview: {report.summary}\nDiff excerpt:\n{diff_text[:1500]}"},
                ],
                512,
            ) or ""
            if critique:
                is_blocker = critique.strip().upper().startswith("BLOCKER:")
                report.challenges.append(GuffChallenge(
                    challenger="reasoner",
                    target_role="developer",
                    severity="blocker" if is_blocker else "warning",
                    claim=critique.strip()[:400],
                    evidence="reasoner_llm_critique",
                ))
            # The reasoner answer is a specialist answer: it needs its own
            # contribution so its correlation id and audit row are traceable.
            session.contributions.append(SpecialistContribution(
                role="reasoner",
                model_id=reasoner_model,
                summary=critique[:240] if critique else "Reasoner returned no critique.",
                artifacts={"has_critique": bool(critique),
                           "blocking": bool(critique) and critique.strip().upper().startswith("BLOCKER:")},
                passed=not (critique and critique.strip().upper().startswith("BLOCKER:")),
            ))
        session.review_report = report
        session.challenges.extend(report.challenges)
        dtr = (time.monotonic() - tr) * 1000.0
        defects = len([f for f in report.findings if f.severity in ("error", "warning")]) + len(report.challenges)
        session.contributions.append(SpecialistContribution(
            role="reviewer",
            model_id=self._select_model("reviewer", local_only=local_only),
            summary=report.summary,
            artifacts=report.to_dict(),
            passed=report.approved and not any(c.severity == "blocker" for c in report.challenges),
            latency_ms=dtr,
        ))
        self._record_metric("reviewer", report.approved, defects_caught=defects, latency_ms=dtr)
        self._record_metric("reasoner", report.approved, defects_caught=len(report.challenges), latency_ms=dtr)

        # 6. Council Reconciliation (preserve unresolved dissent)
        blockers = [c for c in session.challenges if c.severity == "blocker" and not c.resolved]
        session.dissent = [f"[{c.challenger}] {c.claim}" for c in blockers]
        if not dev_ok or blockers:
            session.verdict = "blocked"
            session.consensus = False
        elif not report.approved:
            session.verdict = "changes_requested"
            session.consensus = False
        else:
            session.verdict = "approved"
            session.consensus = True
        session.status = "completed"
        session.updated_ts = time.time()

        council_model = self._select_model("council", local_only=local_only)
        council_note = ""
        if caller is not None:
            council_note = caller(
                "council",
                council_model,
                [
                    {"role": "system", "content": "You are GUFF Council. Synthesize specialist findings concisely while preserving unresolved dissent."},
                    {"role": "user", "content": f"Goal: {goal}\nVerdict: {session.verdict}\nDissent: {session.dissent}"},
                ],
                384,
            ) or ""

        session.contributions.append(SpecialistContribution(
            role="council",
            model_id=council_model,
            summary=council_note[:240] if council_note else f"Council verdict={session.verdict} (consensus={session.consensus}, dissent={len(session.dissent)}).",
            artifacts={"verdict": session.verdict, "consensus": session.consensus, **({"synthesis": council_note} if council_note else {})},
            passed=session.consensus,
        ))
        self._record_metric("council", session.consensus)
        # Disclose what actually ran for every role and every contribution.
        session.routing = {role: self._route(role, local_only=local_only) for role in GUFF_ROLES}
        correlation_ids: Dict[str, str] = dict(getattr(caller, "correlation_ids", {}) or {})
        failures: Dict[str, Dict[str, str]] = dict(getattr(caller, "failures", {}) or {})
        recorded_roles = {contribution.role for contribution in session.contributions}
        for role, failure in failures.items():
            if role in recorded_roles:
                continue
            # A refused specialist is disclosed, not dropped: the row is the
            # gateway's failed audit entry, keyed by this correlation id.
            route = session.routing.get(role) or {}
            code = str(failure.get("code") or "inference_refused")
            session.contributions.append(SpecialistContribution(
                role=role,
                model_id=str(route.get("model_id") or ""),
                summary=(f"Skipped: {code} - the selected model is not the active model "
                         "for this role, so its answer was refused rather than substituted."),
                artifacts={"skipped": True, "code": code,
                           "selected_model_id": route.get("model_id"),
                           "active_model_id": route.get("active_model_id"),
                           "correlation_id": str(failure.get("correlation_id") or "")},
                passed=False,
                correlation_id=str(failure.get("correlation_id") or ""),
            ))
        for contribution in session.contributions:
            route = session.routing.get(contribution.role)
            if route:
                contribution.provider = str(route.get("provider") or "")
                contribution.local = contribution.provider.startswith("local")
            if correlation_ids.get(contribution.role):
                contribution.correlation_id = correlation_ids[contribution.role]
        self._publish("guff.council.completed", {
            "session_id": session.session_id,
            "verdict": session.verdict,
            "consensus": session.consensus,
        })
        return session

    def run_as_task(
        self,
        goal: str,
        *,
        engine: Optional[Any] = None,
        invoke: Optional[Callable[[str, Dict[str, Any], Dict[str, Any]], Dict[str, Any]]] = None,
        auto_authorize: bool = False,
        target: str = ".",
        repo_roots: Optional[List[str]] = None,
        files: Optional[List[str]] = None,
        use_live_llm: bool = False,
        use_memory_context: bool = False,
    ) -> Dict[str, Any]:
        """Run a Council cycle as a durable task on the existing TaskEngine.

        The task ledger, its governed step execution, pause/cancel/recovery and
        approval semantics all belong to ``modules.agent_task_engine``. This
        method only supplies the plan (one ``guff_council_run`` step) and the
        Council verdict event, so there is no second store or executor.

        ``auto_authorize`` is an explicit opt-in. Without it the task stays on
        the ledger in PLANNED and no capability is invoked: an operator must
        authorize it through the same TaskEngine gate every other task uses.
        """
        from modules.agent_task_engine import get_task_engine

        engine = engine or get_task_engine()
        task = engine.create(
            "guff.council",
            [{
                "capability": "guff_council_run",
                "arguments": {
                    "goal": goal,
                    "target": target,
                    "repo_roots": list(repo_roots or [target]),
                    "files": list(files or []),
                    "use_live_llm": bool(use_live_llm),
                    "use_memory_context": bool(use_memory_context),
                },
            }],
            objective=goal,
        )
        if not auto_authorize:
            return {"task": task, "session": None, "awaiting_authorization": True}

        engine.authorize(task["id"])
        completed = engine.run(task["id"], invoke or _default_task_invoke)

        session: Optional[Dict[str, Any]] = None
        for step in completed.get("steps") or []:
            if step.get("capability") == "guff_council_run" and isinstance(step.get("result"), dict):
                session = step["result"]

        record = getattr(engine, "record_event", None)
        if callable(record):
            record(completed["id"], "guff.council.completed", {
                "session_id": (session or {}).get("session_id"),
                "verdict": (session or {}).get("verdict"),
                "dissent": list((session or {}).get("dissent") or []),
                "task_state": completed.get("state"),
            })
            completed = engine.get(completed["id"])
        return {"task": completed, "session": session}


def _default_task_invoke(
    capability: str,
    arguments: Dict[str, Any],
    context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Task step dispatcher: the one governed command executor Core already uses."""
    import uuid as _uuid

    from modules.core_tool_runtime import execute_governed_command

    def _core() -> Any:
        try:
            import server

            return server.get_core()
        except Exception:
            return None

    return execute_governed_command(
        _core,
        name=capability,
        arguments=dict(arguments or {}),
        request_id=_uuid.uuid4().hex,
        workspace_id=str((context or {}).get("workspace_id") or "command"),
        actor_id="task.operator",
    )


_coordinator: Optional[CouncilCoordinator] = None
_coord_lock = threading.Lock()


def get_council_coordinator(event_bus: Optional[Any] = None) -> CouncilCoordinator:
    global _coordinator
    with _coord_lock:
        if _coordinator is None:
            _coordinator = CouncilCoordinator(event_bus=event_bus)
        return _coordinator


def register_guff_capabilities(loop: Any) -> List[str]:
    """Register read-only GUFF Code Review and Council capabilities on Core's governed loop."""

    def _run_review(
        target: str = ".",
        files: Optional[List[str]] = None,
        diff_text: str = "",
    ) -> Dict[str, Any]:
        return GuffCodeReviewer().review(
            target=target,
            files=files,
            diff_text=diff_text,
        ).to_dict()

    def _run_council(
        goal: str,
        target: str = ".",
        repo_roots: Optional[List[str]] = None,
        files: Optional[List[str]] = None,
        use_live_llm: bool = False,
        use_memory_context: bool = False,
    ) -> Dict[str, Any]:
        session = get_council_coordinator().run_council(
            goal=goal,
            target=target,
            repo_roots=repo_roots,
            files=files,
            use_live_llm=use_live_llm,
            use_memory_context=use_memory_context,
            retain_session=False,
        )
        return session.to_ref()

    loop.register_capability("guff_code_review", _run_review, {
        "type": "function",
        "function": {
            "name": "guff_code_review",
            "description": "Run native GUFF Code Review over a target repo, files, or diff text. Read-only.",
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {"type": "string", "default": "."},
                    "files": {"type": "array", "items": {"type": "string"}},
                    "diff_text": {"type": "string", "default": ""},
                },
                "additionalProperties": False,
            },
        },
    })
    loop.register_capability("guff_council_run", _run_council, {
        "type": "function",
        "function": {
            "name": "guff_council_run",
            "description": "Convene the GUFF Council across specialist roles over a shared session state. Read-only.",
            "parameters": {
                "type": "object",
                "properties": {
                    "goal": {"type": "string", "minLength": 1},
                    "target": {"type": "string", "default": "."},
                    "repo_roots": {"type": "array", "items": {"type": "string"}},
                    "files": {"type": "array", "items": {"type": "string"}},
                    "use_live_llm": {"type": "boolean", "default": False},
                    "use_memory_context": {"type": "boolean", "default": False},
                },
                "required": ["goal"],
                "additionalProperties": False,
            },
        },
    })
    return ["guff_code_review", "guff_council_run"]
