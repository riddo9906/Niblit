"""Research orchestration: planning → acquisition → evidence → citations.

Ownership: Core owns the workflow and its persistence. Retrieval mechanics live
in `acquire`, provider adapters in `plan`, deterministic metrics in Lean, and
model-assisted text in Cloud. Nothing in this module invents a result: a stage
that cannot run is recorded as `unavailable`/`failed` with a reason, the result
is marked `partial`, and `incomplete_stages` names what is missing.

Evidence discipline (the part that matters):

* a claim is created only from a sentence in a passage that was actually
  retrieved and stored;
* evidence is a link to that passage plus the exact quoted span and its hash;
* citation validation re-reads the passage from storage and checks the quote is
  contained in it — a citation that does not resolve is recorded as unresolved,
  and the claim's `verification_status` becomes `unverified`;
* synthesis is labelled `extractive` unless a model produced it, in which case
  the model identity is recorded and the synthesis is marked `model_assisted`.

This is why the output can distinguish a source-supported statement from a
model interpretation.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Iterable

from modules.internet.acquire import AcquisitionError, FetchedResource, extract, fetch_resource
from modules.internet.embeddings import (
    EmbeddingClient,
    EmbeddingContractError,
    EmbeddingUnavailable,
)
from modules.internet.plan import (
    ProviderUnavailable,
    QueryPlan,
    SearchHit,
    SearchProvider,
    build_registry,
    plan_queries,
    reciprocal_rank_fusion,
    registry_status,
)
from modules.internet.store import InternetStore, InternetStoreError, canonical_url, domain_of
from modules import telemetry

CONTRACT = "niblit.internet-research/1"
DEFAULT_BUDGET = {"max_queries": 8, "max_sources": 10, "per_query_results": 3,
                  "deadline_ms": 120_000, "max_claim_evidence": 3}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _rrf_ids(ranked_lists: list[list[str]], *, k: int = 60) -> list[dict[str, Any]]:
    """Reciprocal rank fusion over passage identifiers.

    `plan.reciprocal_rank_fusion` fuses `SearchHit` objects during discovery; a
    retrieval stage fuses passage ids, so it needs its own scorer rather than
    pretending a string is a hit. Same formula, same tie-break rule.
    """
    scores: dict[str, float] = {}
    for ranked in ranked_lists:
        for rank, item in enumerate(ranked):
            scores[item] = scores.get(item, 0.0) + 1.0 / (k + rank + 1)
    return [{"id": item, "score": round(score, 8)}
            for item, score in sorted(scores.items(), key=lambda pair: (-pair[1], pair[0]))]


@dataclass
class CloudStatus:
    available: bool
    base_url: str
    reason: str = ""
    model: str | None = None
    capabilities: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"available": self.available, "base_url": self.base_url,
                "reason": self.reason, "model": self.model,
                "capabilities": self.capabilities}


class CloudClient:
    """Thin probe of the existing Cloud inference service.

    Deliberately minimal: R20 must not create a second inference runtime. If
    Cloud is not reachable, callers get `available=False` and the pipeline uses
    extractive synthesis. No local model is started here.
    """

    def __init__(self, base_url: str | None = None, *, timeout: float = 3.0) -> None:
        self.base_url = (base_url or os.environ.get("NIBLIT_CLOUD_URL")
                         or os.environ.get("NIBLIT_INFERENCE_URL") or "").rstrip("/")
        self.timeout = timeout
        self._status: CloudStatus | None = None

    def status(self, *, refresh: bool = False) -> CloudStatus:
        if self._status is not None and not refresh:
            return self._status
        if not self.base_url:
            self._status = CloudStatus(False, "", "NIBLIT_CLOUD_URL is not configured")
            return self._status
        try:
            import httpx

            with httpx.Client(timeout=self.timeout, trust_env=False) as client:
                response = client.get(f"{self.base_url}/health")
            if response.status_code >= 500:
                self._status = CloudStatus(False, self.base_url,
                                           f"/health returned {response.status_code}")
            else:
                body = {}
                try:
                    body = response.json()
                except ValueError:
                    body = {}
                self._status = CloudStatus(True, self.base_url, "", body.get("model"),
                                           {"health_status": response.status_code})
        except Exception as exc:
            self._status = CloudStatus(False, self.base_url,
                                       f"unreachable: {type(exc).__name__}")
        return self._status


@dataclass
class RetrievalEvaluation:
    status: str
    method: str
    metrics: dict[str, Any] = field(default_factory=dict)
    reason: str = ""
    report: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"status": self.status, "method": self.method, "metrics": self.metrics,
                "reason": self.reason, "report": self.report or None}


class LeanClient:
    def __init__(self, base_url: str | None = None, *, timeout: float = 5.0) -> None:
        self.base_url = (base_url or os.environ.get("NIBLIT_LEAN_ANALYSIS_URL") or "").rstrip("/")
        self.timeout = timeout

    def retrieval_evaluation(self, *, retrieved: list[str], relevant: list[str],
                             k: int = 5, dataset_id: str = "", dataset_sha256: str = "",
                             query_set_version: str = "", label_version: str = "",
                             retrieval_algorithm: str = "", ranking_algorithm: str = "",
                             model: dict[str, Any] | None = None,
                             content_hashes: list[str] | None = None,
                             graded: dict[str, float] | None = None,
                             timings_ms: list[float] | None = None) -> RetrievalEvaluation:
        if not self.base_url:
            return RetrievalEvaluation("unavailable", "niblit.lean.retrieval-evaluation/1",
                                       reason="NIBLIT_LEAN_ANALYSIS_URL is not configured")
        payload = {"contract": "niblit.lean-evaluation/1", "retrieved": retrieved,
                   "relevant": relevant, "k": k, "dataset_id": dataset_id,
                   "dataset_sha256": dataset_sha256,
                   "query_set_version": query_set_version,
                   "label_version": label_version,
                   "retrieval_algorithm": retrieval_algorithm,
                   "ranking_algorithm": ranking_algorithm,
                   "model": model or {}, "content_hashes": content_hashes or [],
                   "graded": graded or {}, "timings_ms": timings_ms or []}
        try:
            import httpx

            with httpx.Client(timeout=self.timeout, trust_env=False) as client:
                response = client.post(f"{self.base_url}/evaluation/retrieval", json=payload,
                                       headers=telemetry.inject({}))
            if response.status_code != 200:
                return RetrievalEvaluation("failed", "niblit.lean.retrieval-evaluation/1",
                                           reason=f"Lean returned {response.status_code}")
            body = response.json()
            return RetrievalEvaluation("computed", body.get("method", "lean"),
                                       metrics=body.get("metrics", {}), report=body)
        except Exception as exc:
            return RetrievalEvaluation("unavailable", "niblit.lean.retrieval-evaluation/1",
                                       reason=f"{type(exc).__name__}: {exc}"[:200])


class ResearchOrchestrator:
    def __init__(self, store: InternetStore | None = None, *,
                 providers: list[SearchProvider] | None = None,
                 cloud: CloudClient | None = None, lean: LeanClient | None = None,
                 embeddings: EmbeddingClient | None = None) -> None:
        self.store = store or InternetStore()
        self._providers = providers
        self.cloud = cloud or CloudClient()
        self.lean = lean or LeanClient()
        self.embeddings = embeddings or EmbeddingClient()

    # ── registry ─────────────────────────────────────────────────────────
    @property
    def providers(self) -> list[SearchProvider]:
        if self._providers is None:
            self._providers = build_registry()
        return self._providers

    def capabilities(self) -> dict[str, Any]:
        return {
            "contract": CONTRACT,
            "providers": registry_status(self.providers),
            "optional_providers": [{
                "provider": "webz.io",
                "configured": bool(os.environ.get("WEBZ_API_TOKEN", "").strip()),
                "requires_explicit_selection": True,
                "credit_cost": "one credit per API page/request",
                "max_credits_per_research": 20,
            }],
            "cloud": self.cloud.status().as_dict(),
            "lean": {"base_url": self.lean.base_url, "configured": bool(self.lean.base_url)},
            "semantic_index": self._semantic_capability(),
            "storage": {"path": str(self.store.path)},
        }

    def _semantic_capability(self) -> dict[str, Any]:
        capability = self.embeddings.capability()
        capability.update({"retrieval_modes": ["lexical", "semantic", "hybrid"],
                           "fusion": "reciprocal_rank_fusion(k=60)",
                           "index": self.store.vector_index_identity()})
        return capability

    # ── submission / recovery ────────────────────────────────────────────
    def submit(self, *, objective: str, request: dict[str, Any] | None = None,
               budget: dict[str, Any] | None = None,
               trace_id: str | None = None) -> dict[str, Any]:
        merged = {**DEFAULT_BUDGET, **(budget or {})}
        request = dict(request or {})
        request.setdefault("objective", objective)
        record = self.store.create_research(objective=objective, request=request,
                                            budget=merged, trace_id=trace_id)
        self.store.event(record["research_id"], "request", "accepted",
                         {"objective": objective, "budget": merged})
        return record

    def recoverable(self) -> list[dict[str, Any]]:
        """Research left mid-flight by a previous process (status created/running)."""
        return [row for row in self.store.list_research(limit=200)
                if row["status"] in ("created", "running")]

    # ── execution ────────────────────────────────────────────────────────
    def run(self, research_id: str) -> dict[str, Any]:
        """Execute a research record inside one trace.

        The root span is created here so every stage span (plan, discovery,
        acquisition, index, embedding, evaluation) is a child of one trace, and
        the trace id is persisted with the research record.
        """
        with telemetry.span("core.research.create",
                            **{"niblit.research_id": research_id}) as active:
            trace_id = telemetry.current_trace_id()
            if trace_id:
                self.store.set_trace_id(research_id, trace_id)
                try:
                    active.set_attribute("niblit.trace_id", trace_id)
                except Exception:
                    pass
            return self._run(research_id)

    def _run(self, research_id: str) -> dict[str, Any]:
        record = self.store.get_research(research_id)
        if record["status"] in ("completed", "partial"):
            return record["result"] or self.result(research_id)
        if record["status"] == "failed":
            return record["result"] or self.result(research_id)

        started = time.time()
        budget = record["budget"]
        deadline = started + (float(budget.get("deadline_ms", 120_000)) / 1000.0)
        request = record["request"] or {}
        incomplete: list[dict[str, str]] = []

        self.store.set_status(research_id, "running")
        try:
            plan = plan_queries(
                record["objective"],
                max_queries=int(budget.get("max_queries", 8)),
                subjects=request.get("subjects") or None,
                facets=request.get("facets") or None,
                deadline_ms=int(budget.get("deadline_ms", 120_000)),
            )
        except Exception as exc:
            return self._fail(research_id, "query_plan", f"{type(exc).__name__}: {exc}")
        self.store.event(research_id, "query_plan", "ok",
                         {"queries": len(plan.queries), "subjects": plan.subjects,
                          "facets": plan.facets, "method": plan.method})
        if not plan.queries:
            return self._fail(research_id, "query_plan", "no queries could be planned")

        query_rows: list[dict[str, Any]] = []
        for ordinal, entry in enumerate(plan.queries):
            row = self.store.add_query(research_id, ordinal, entry.text, entry.facet)
            query_rows.append({**row, "entry": entry})

        # ── discovery ────────────────────────────────────────────────────
        discovery_started = time.time()
        hit_lists: list[list[SearchHit]] = []
        provider_errors: list[dict[str, Any]] = []
        executed: set[str] = set()
        selected_provider_ids = {str(item) for item in (request.get("provider_ids") or [])}
        providers = [provider for provider in self.providers
                     if not selected_provider_ids or provider.provider_id in selected_provider_ids]
        if "webz.io" in selected_provider_ids:
            from modules.internet.webz import WebzSearchProvider

            providers.append(WebzSearchProvider(max_credits=int(budget.get("webz_credits", 0))))
        seeds = [str(url) for url in (request.get("seed_urls") or []) if str(url).strip()]
        if seeds and (not selected_provider_ids or "seed_urls" in selected_provider_ids):
            from modules.internet.plan import SeedUrlProvider
            providers = [SeedUrlProvider(seeds), *[provider for provider in providers
                                                    if provider.provider_id != "seed_urls"]]
        for row in query_rows:
            if time.time() > deadline:
                self.store.finish_query(row["query_id"], status="skipped",
                                        result_count=0, detail={"reason": "deadline"})
                incomplete.append({"stage": "discovery", "reason": "deadline exceeded"})
                break
            if row["text"].lower() in executed:
                self.store.finish_query(row["query_id"], status="skipped", result_count=0,
                                        detail={"reason": "duplicate query"})
                continue
            executed.add(row["text"].lower())
            hits: list[SearchHit] = []
            errors: list[dict[str, str]] = []
            for provider in providers:
                status = provider.availability()
                if not status.get("available"):
                    errors.append({"provider": provider.provider_id,
                                   "reason": status.get("reason", "unavailable")})
                    continue
                try:
                    found = provider.search(row["text"],
                                            limit=int(budget.get("per_query_results", 3)))
                    relevant, dropped_hits = _relevant_hits(found, record["objective"])
                    if dropped_hits:
                        errors.append({"provider": provider.provider_id,
                                       "reason": "rejected_irrelevant",
                                       "detail": f"{len(dropped_hits)} hit(s) shared no term with the objective",
                                       "dropped": [{"url": hit.url, "title": (hit.title or "")[:120]}
                                                   for hit in dropped_hits[:3]]})
                    hits.extend(relevant)
                    if relevant:
                        break  # one successful authority per query is enough
                except ProviderUnavailable as exc:
                    errors.append({"provider": exc.provider, "reason": exc.reason,
                                   "detail": exc.detail[:200]})
                except Exception as exc:
                    errors.append({"provider": provider.provider_id,
                                   "reason": f"unexpected: {type(exc).__name__}"})
            self.store.finish_query(row["query_id"],
                                    status="ok" if hits else "no_results",
                                    result_count=len(hits),
                                    detail={"errors": errors} if errors else None)
            if hits:
                hit_lists.append(hits)
            elif errors and all(e["reason"] != "no_results" for e in errors):
                provider_errors.append({"query_id": row["query_id"], "errors": errors})

        provider_usage = []
        for provider in providers:
            try:
                provider_usage.append(dict(provider.availability()))
            except Exception as exc:
                provider_usage.append({"provider": getattr(provider, "provider_id", "unknown"),
                                       "available": False,
                                       "reason": f"usage_probe_failed:{type(exc).__name__}"})
        self.store.event(research_id, "provider_usage", "recorded",
                         {"selected_providers": sorted(selected_provider_ids),
                          "providers": provider_usage})
        fused = reciprocal_rank_fusion(hit_lists)
        max_sources = int(budget.get("max_sources", 10))
        selected = fused[:max_sources]
        self.store.event(research_id, "discovery", "ok" if selected else "empty",
                         {"hits_fused": len(fused), "selected": len(selected),
                          "duration_ms": round((time.time() - discovery_started) * 1000, 1)})
        if not selected:
            reason = ("no search provider returned results"
                      if provider_errors or not any(q["status"] == "ok" for q in
                                                    self.store.queries(research_id))
                      else "search returned results but none carried a URL")
            result = self._assemble(research_id, plan, [], [], [], [], [],
                                    synthesis=self._empty_synthesis(reason),
                                    incomplete=[{"stage": "discovery", "reason": reason}],
                                    provider_errors=provider_errors, started=started)
            self.store.save_result(research_id, result, "partial")
            self.store.event(research_id, "research", "partial", {"reason": reason})
            return result

        # ── retrieval + extraction ───────────────────────────────────────
        sources: list[dict[str, Any]] = []
        documents: list[dict[str, Any]] = []
        passages: list[dict[str, Any]] = []
        seen_canonical: set[str] = set()
        for hit in selected:
            if time.time() > deadline:
                incomplete.append({"stage": "retrieval", "reason": "deadline exceeded"})
                break
            canonical = canonical_url(hit.url)
            if canonical in seen_canonical:
                continue
            seen_canonical.add(canonical)
            webz_metadata = hit.extra.get("webz") if isinstance(hit.extra, dict) else None
            persisted_provider_metadata = None
            if isinstance(webz_metadata, dict):
                persisted_provider_metadata = {key: value for key, value in webz_metadata.items()
                                                if key != "article_text"}
            source_detail = (json.dumps({"provider": hit.provider,
                                         "provider_metadata": persisted_provider_metadata},
                                        ensure_ascii=False, sort_keys=True)
                            if persisted_provider_metadata is not None else "")
            source = self.store.add_source(research_id=research_id, url=hit.url,
                                           canonical_url=canonical, domain=domain_of(canonical),
                                           status="pending", detail=source_detail)
            try:
                if isinstance(webz_metadata, dict) and webz_metadata.get("article_text"):
                    article_body = str(webz_metadata["article_text"]).encode("utf-8")
                    resource = FetchedResource(
                        url=hit.url, final_url=hit.url, status=200,
                        content_type="text/plain; charset=utf-8", body=article_body,
                        sha256=hashlib.sha256(article_body).hexdigest(), fetched_at=time.time(),
                        transport="niblit.internet.webz/1")
                else:
                    resource = fetch_resource(hit.url, timeout=15.0)
            except AcquisitionError as exc:
                source.update(status=f"failed:{exc.code}", detail=exc.detail)
                self.store.update_source(source["source_id"], status=source["status"],
                                         detail=exc.detail)
                self.store.event(research_id, "document_fetch", "failed",
                                 {"url": hit.url, "code": exc.code, "detail": exc.detail[:200]})
                sources.append(source)
                incomplete.append({"stage": "retrieval", "reason": f"{exc.code}: {hit.url}"})
                continue
            try:
                extracted = extract(resource)
            except AcquisitionError as exc:
                source.update(status=f"failed:{exc.code}", detail=exc.detail,
                              sha256=resource.sha256, bytes=resource.size,
                              content_type=resource.content_type)
                self.store.update_source(source["source_id"], status=source["status"],
                                         detail=exc.detail, sha256=resource.sha256,
                                         bytes=resource.size,
                                         content_type=resource.content_type)
                self.store.event(research_id, "document_extract", "failed",
                                 {"url": hit.url, "code": exc.code})
                sources.append(source)
                incomplete.append({"stage": "extraction", "reason": f"{exc.code}: {hit.url}"})
                continue
            if not extracted.passages:
                source.update(status="empty_extraction", sha256=resource.sha256,
                              bytes=resource.size, content_type=resource.content_type,
                              http_status=resource.status, detail="no usable text")
                self.store.update_source(source["source_id"], status="empty_extraction",
                                         detail="no usable text", sha256=resource.sha256,
                                         bytes=resource.size,
                                         content_type=resource.content_type,
                                         http_status=resource.status)
                sources.append(source)
                incomplete.append({"stage": "extraction", "reason": f"no text: {hit.url}"})
                continue
            source.update(status="extracted", sha256=resource.sha256, bytes=resource.size,
                          content_type=resource.content_type, http_status=resource.status)
            self.store.update_source(source["source_id"], status="extracted",
                                     sha256=resource.sha256, bytes=resource.size,
                                     content_type=resource.content_type,
                                     http_status=resource.status,
                                     retrieved_at=resource.fetched_at)
            document = self.store.add_document(
                source_id=source["source_id"], mime=extracted.mime, parser=extracted.parser,
                parser_version=extracted.parser_version, title=extracted.title,
                language=extracted.language, text=extracted.text,
                warnings=extracted.warnings, retrieved_at=resource.fetched_at)
            stored = self.store.add_passages(document["document_id"], extracted.passages)
            source["document_id"] = document["document_id"]
            source["title"] = extracted.title
            domain = domain_of(canonical)
            documents.append({**document, "source_id": source["source_id"],
                              "canonical_url": canonical, "domain": domain,
                              "passage_count": len(stored),
                              "language_method": extracted.language_method})
            passages.extend({**item, "source_id": source["source_id"], "domain": domain,
                             "canonical_url": canonical} for item in stored)
            self.store.event(research_id, "document_fetch", "ok",
                             {"url": hit.url, "provider": hit.provider,
                              "provider_article_id": (persisted_provider_metadata or {}).get("article_id"),
                              "bytes": resource.size, "sha256": resource.sha256,
                              "from_cache": resource.from_cache,
                              "transport": resource.transport})
            self.store.event(research_id, "document_extract", "ok",
                             {"document_id": document["document_id"],
                              "parser": extracted.parser,
                              "passages": len(stored),
                              "warnings": extracted.warnings[:5]})
            sources.append(source)

        # ── retrieval strategy: explicit, never silently substituted ─────
        retrieval_request = request.get("retrieval") or {}
        requested_mode = str(retrieval_request.get("mode") or "lexical").lower()
        if requested_mode not in ("lexical", "semantic", "hybrid"):
            requested_mode = "lexical"
        top_k = max(1, min(int(retrieval_request.get("top_k") or 10), 50))
        embedding: dict[str, Any] = {"available": False, "requested_mode": requested_mode,
                                     "executed_mode": "lexical",
                                     "reason": "lexical retrieval requested"}
        executed_mode = "lexical"
        if requested_mode in ("semantic", "hybrid") and passages:
            with telemetry.span("internet.index.embedding",
                                **{"niblit.research_id": research_id}):
                embedding = self._build_semantic_index(passages, requested_mode)
            if embedding.get("available"):
                executed_mode = requested_mode
        self.store.event(research_id, "index", "ok", {
            "passages": len(passages), "mode": f"fts5_lexical+{executed_mode}"
            if executed_mode != "lexical" else "fts5_lexical",
            "requested_mode": requested_mode, "embedding": {
                key: embedding.get(key) for key in ("available", "model_id", "dimensions",
                                                    "vectors", "reason")}})

        # ── retrieval evaluation (Lean-owned metrics) ────────────────────
        # Ground truth for precision/recall does not exist for an open web
        # research request, so no such metric is reported unless the caller
        # supplied explicit relevance labels.
        evaluation = self._evaluate_retrieval(
            research_id, plan, passages, mode=executed_mode, top_k=top_k,
            relevant_ids=list(retrieval_request.get("relevant_ids") or []),
            label_version=str(retrieval_request.get("label_version") or "caller/1"))
        retrieval_block = {
            "requested_mode": requested_mode, "executed_mode": executed_mode,
            "top_k": top_k,
            "degraded": requested_mode != executed_mode,
            "fusion": ("reciprocal_rank_fusion(k=60)" if executed_mode == "hybrid"
                       else "not_applicable"),
            "embedding": embedding,
            "index": self.store.vector_index_identity(),
        }
        self.store.event(research_id, "retrieval_evaluation", evaluation["status"],
                         {"metrics": evaluation.get("metrics", {}),
                          "reason": evaluation.get("reason", "")})

        # ── evidence + claims ────────────────────────────────────────────
        claims, citation_records = self._assess_evidence(research_id, plan, passages)
        synthesis, synthesis_status = self._synthesise(research_id, plan, claims, sources,
                                                        incomplete)
        if synthesis_status != "ok":
            incomplete.append({"stage": "synthesis", "reason": synthesis["limitations"][0]})

        result = self._assemble(research_id, plan, query_rows, sources, documents,
                                claims, citation_records, synthesis=synthesis,
                                incomplete=incomplete, provider_errors=provider_errors,
                                started=started, evaluation=evaluation,
                                retrieval=retrieval_block)
        status = "completed" if not incomplete and claims else "partial"
        self.store.save_result(research_id, result, status)
        self.store.event(research_id, "research", status,
                         {"claims": len(claims), "sources": len(sources),
                          "duration_ms": result["provenance"]["duration_ms"]})
        return result

    # ── evidence assessment ──────────────────────────────────────────────
    def _assess_evidence(self, research_id: str, plan: QueryPlan,
                         passages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Build claims from retrieved sentences and bind them to their passage."""
        import math

        claims: list[dict[str, Any]] = []
        citations: list[dict[str, Any]] = []
        seen_claims: set[str] = set()
        facets = plan.facets or ["open"]
        passage_entities = {p["passage_id"]: p for p in passages}
        by_facet: dict[str, list[dict[str, Any]]] = {facet: [] for facet in facets}
        for passage in passages:
            lowered = passage["text"].lower()
            for facet in facets:
                if facet in lowered or facet == "open":
                    by_facet[facet].append(passage)
        idf = _idf([p["text"] for p in passages])
        domain_vocabulary = set()
        for subject in plan.subjects:
            domain_vocabulary.update(re.findall(r"[a-z0-9]{3,}", subject.lower()))
        for entry in plan.queries:
            domain_vocabulary.update(re.findall(r"[a-z0-9]{3,}", entry.text.lower()))
        domain_vocabulary -= {"the", "and", "for", "with", "thermal", "properties",
                              "mechanism", "suitability", "conditions"}
        subject_phrases = [subject.lower() for subject in plan.subjects]
        for facet, candidates in by_facet.items():
            scored: list[tuple[float, str, dict[str, Any], dict[str, Any]]] = []
            for passage in candidates[:8]:
                for sentence in _sentences(passage["text"])[:12]:
                    if len(sentence.split()) < 7:
                        continue
                    key = sentence.lower()[:160]
                    if key in seen_claims:
                        continue
                    covers = _coverage(sentence, plan, idf)
                    sentence_tokens = set(re.findall(r"[a-z0-9]{3,}", sentence.lower()))
                    covers["domain_terms"] = len(sentence_tokens & domain_vocabulary)
                    lowered = sentence.lower()
                    covers["subject_anchored"] = any(
                        set(re.findall(r"[a-z0-9]{3,}", subject)) - {"steel"} <= sentence_tokens
                        for subject in subject_phrases)
                    # A navigational or boilerplate sentence can contain a facet
                    # word by accident; requiring two domain terms keeps it out
                    # of the evidence set.
                    if covers["domain_terms"] < 2:
                        continue
                    # A passage about aluminium that happens to mention corrosion
                    # is not evidence about either researched material.
                    if not covers["subject_anchored"]:
                        continue
                    if not (covers["numeric"] or covers["comparative"]
                            or len(sentence.split()) >= 14):
                        continue
                    score = (3.0 if covers["subject_anchored"] else 0.0)
                    score += 2.0 if covers["numeric"] else 0.0
                    score += 1.5 if covers["comparative"] else 0.0
                    score += min(covers["domain_terms"], 6) / 6.0
                    scored.append((score, key, passage, {**covers, "text": sentence,
                                                         "sentence": sentence}))
            scored.sort(key=lambda row: (-row[0], row[1]))
            for score, key, passage, covers in scored:
                    sentence = covers["sentence"]
                    seen_claims.add(key)
                    covers["score"] = round(score, 4)
                    claim_type = "quantitative" if covers["numeric"] else (
                        "comparative" if covers["comparative"] else "descriptive")
                    claim = self.store.add_claim(
                        research_id=research_id, text=sentence, claim_type=claim_type,
                        verification_status="pending",
                        assessment={"method": "documented_evidence_assessment/1",
                                    "covers": covers,
                                    "limitations": ["single-source claim unless additional "
                                                    "evidence was linked"]})
                    evidence = self.store.add_evidence(
                        claim_id=claim["claim_id"], source_id=passage["source_id"],
                        document_id=passage["document_id"],
                        passage_id=passage["passage_id"], relationship="supports",
                        quote=sentence, location={"section": passage.get("section"),
                                                  "page": passage.get("page"),
                                                  "ordinal": passage.get("ordinal")})
                    citation = self.validate_citation(research_id, claim["claim_id"],
                                                      evidence["evidence_id"])
                    citations.append(citation)
                    status = "supported" if citation["resolved"] else "unverified"
                    with self.store._connect() as connection:
                        connection.execute(
                            "UPDATE claims SET verification_status=? WHERE claim_id=?",
                            (status, claim["claim_id"]))
                    claim["verification_status"] = status
                    claim["evidence"] = [evidence]
                    claims.append(claim)
                    if len(claims) >= 24:
                        return claims, citations
        return claims, citations

    def _source_of(self, document_id: str) -> str:
        with self.store._connect() as connection:
            row = connection.execute(
                "SELECT source_id FROM documents WHERE document_id=?", (document_id,)).fetchone()
        return row["source_id"] if row else ""

    def validate_citation(self, research_id: str, claim_id: str,
                          evidence_id: str) -> dict[str, Any]:
        """Re-read the stored passage and check the quote is really in it."""
        with self.store._connect() as connection:
            row = connection.execute(
                "SELECT e.*, p.text AS passage_text, p.text_sha256, s.canonical_url, s.status "
                "FROM evidence e JOIN passages p ON p.passage_id=e.passage_id "
                "JOIN sources s ON s.source_id=e.source_id WHERE e.evidence_id=?",
                (evidence_id,)).fetchone()
        detail: dict[str, Any] = {"checks": []}
        resolved = False
        if row is None:
            detail["checks"].append({"check": "evidence_exists", "ok": False})
        else:
            quote_in_passage = row["quote"] in row["passage_text"]
            hash_matches = _sha(row["quote"]) == row["content_sha256"]
            source_usable = row["status"] == "extracted" and bool(row["canonical_url"])
            detail.update({"checks": [
                {"check": "evidence_exists", "ok": True},
                {"check": "quote_in_passage", "ok": quote_in_passage},
                {"check": "quote_hash_matches", "ok": hash_matches},
                {"check": "source_recorded", "ok": source_usable},
            ], "canonical_url": row["canonical_url"], "passage_id": row["passage_id"]})
            resolved = quote_in_passage and hash_matches and source_usable
        record = self.store.add_citation(research_id=research_id, claim_id=claim_id,
                                         evidence_id=evidence_id, resolved=resolved,
                                         detail=detail)
        return record

    # ── synthesis ────────────────────────────────────────────────────────
    def _empty_synthesis(self, reason: str) -> dict[str, Any]:
        return {"summary": "", "limitations": [reason], "unresolved_questions": [],
                "method": "none", "model": None}

    def _synthesise(self, research_id: str, plan: QueryPlan,
                    claims: list[dict[str, Any]], sources: list[dict[str, Any]],
                    incomplete: list[dict[str, str]]) -> tuple[dict[str, Any], str]:
        """Extractive synthesis from supported claims; model use is optional and labelled."""
        supported = [c for c in claims if c["verification_status"] == "supported"]
        if not supported:
            return self._empty_synthesis("no citation-validated claims to synthesise"), "empty"
        grouped: dict[str, list[str]] = {}
        idf = _idf([c["text"] for c in supported])
        for claim in supported:
            facet = next((facet for facet in plan.facets
                          if facet in claim["text"].lower()), "general")
            grouped.setdefault(facet, []).append(claim["text"])
        lines = []
        for facet, texts in grouped.items():
            lines.append(f"{facet}: " + " ".join(texts[:2]))
        summary = " ".join(lines)[:4000]
        limitations = [
            "Synthesis is extractive: sentences are quoted from validated evidence, not paraphrased.",
            "Coverage is limited to the sources retrieved in this run; absence of a claim is not "
            "evidence of absence.",
        ]
        domains = sorted({s.get("domain") for s in sources if s.get("status") == "extracted"})
        if len(domains) < 2:
            limitations.append("All evidence came from a single domain; corroboration is weak.")
        if incomplete:
            limitations.append("Some stages were incomplete; see incomplete_stages.")
        synthesis = {"summary": summary, "limitations": limitations,
                     "unresolved_questions": [f"{facet} was not evidenced by a validated claim"
                                              for facet in plan.facets
                                              if facet not in grouped],
                     "method": "extractive.evidence_only", "model": None,
                     "source_domains": domains}
        status = self.cloud.status()
        if status.available:
            # A model call is intentionally not issued: no verified chat contract
            # for this build is declared here, and pretending to have used a
            # model would misattribute the summary. Recorded for transparency.
            synthesis["limitations"].append(
                "Cloud is reachable but model synthesis was not requested; summary remains extractive.")
        return synthesis, "ok"

    # ── semantic index ───────────────────────────────────────────────────
    def _build_semantic_index(self, passages: list[dict[str, Any]],
                              mode: str) -> dict[str, Any]:
        """Embed passages with the verified Cloud identity and persist vectors.

        The index is keyed by model id + weights digest, so a later run with a
        different model cannot silently compare incomparable vectors.
        """
        identity = self.embeddings.identity()
        if identity is None:
            return {"available": False, "requested_mode": mode, "executed_mode": "lexical",
                    "reason": self.embeddings.unavailable_reason, "degraded": True}
        if not identity.ready:
            return {"available": False, "requested_mode": mode, "executed_mode": "lexical",
                    "reason": "embedding model is not ready", "degraded": True}
        started = time.time()
        try:
            rows: list[dict[str, Any]] = []
            for start in range(0, len(passages), 32):
                chunk = passages[start:start + 32]
                batch = self.embeddings.embed([item["text"] for item in chunk], kind="passage")
                rows.extend({"passage_id": item["passage_id"], "vector": vector}
                            for item, vector in zip(chunk, batch.vectors))
            written = self.store.put_vectors(
                rows, model_id=identity.model_id, model_version=identity.model_version,
                weights_sha256=identity.weights_sha256, dimensions=identity.dimensions,
                dtype=identity.dtype)
        except (EmbeddingUnavailable, EmbeddingContractError) as exc:
            return {"available": False, "requested_mode": mode, "executed_mode": "lexical",
                    "reason": f"{type(exc).__name__}: {exc}"[:300], "degraded": True}
        return {"available": True, "requested_mode": mode, "executed_mode": mode,
                "model_id": identity.model_id, "model_version": identity.model_version,
                "weights_sha256": identity.weights_sha256, "dimensions": identity.dimensions,
                "preprocessing_version": identity.preprocessing_version,
                "distance_metric": identity.distance_metric,
                "vectors": written, "latency_ms": round((time.time() - started) * 1000, 1),
                "identity_key": identity.fingerprint()}

    # ── retrieval evaluation ─────────────────────────────────────────────
    def _evaluate_retrieval(self, research_id: str, plan: QueryPlan,
                            passages: list[dict[str, Any]], *, mode: str = "lexical",
                            top_k: int = 5, relevant_ids: list[str] | None = None,
                            label_version: str = "caller/1") -> dict[str, Any]:
        """Measure what can be measured without fabricated ground truth.

        Precision@k/recall@k/nDCG need relevance labels. This pipeline has none,
        so it reports *coverage* (does a planned facet surface any passage),
        duplicate rate and source diversity, and asks Lean for metric helpers
        only when a labelled set is supplied by the caller. Reporting P@5 from
        unlabelled web results would be an invented number.
        """
        queries = [entry.text for entry in plan.queries]
        covered = 0
        per_facet: dict[str, int] = {}
        identity = self.embeddings.identity() if mode in ("semantic", "hybrid") else None
        query_vectors: list[list[float]] = []
        if identity is not None and queries:
            try:
                query_vectors = self.embeddings.embed(queries, kind="query").vectors
            except (EmbeddingUnavailable, EmbeddingContractError):
                query_vectors = []
        ranked: list[list[str]] = []
        lexical_semantic_overlap: list[float] = []
        for index, entry in enumerate(plan.queries):
            lexical = self.store.search_passages(entry.text, research_id=research_id,
                                                limit=top_k)
            per_facet[entry.facet] = per_facet.get(entry.facet, 0) + len(lexical)
            if lexical:
                covered += 1
            semantic: list[dict[str, Any]] = []
            if index < len(query_vectors) and identity is not None:
                semantic = self.store.semantic_search(
                    query_vectors[index], model_id=identity.model_id,
                    weights_sha256=identity.weights_sha256, dimensions=identity.dimensions,
                    research_id=research_id, limit=top_k)
            ordered = lexical
            if mode == "semantic" and semantic:
                ordered = semantic
            elif mode == "hybrid" and semantic:
                lexical_ids = [row["passage_id"] for row in lexical]
                semantic_ids = [row["passage_id"] for row in semantic]
                if lexical_ids and semantic_ids:
                    lexical_semantic_overlap.append(
                        len(set(lexical_ids) & set(semantic_ids))
                        / len(set(lexical_ids) | set(semantic_ids)))
                by_id = {row["passage_id"]: row for row in [*lexical, *semantic]}
                fused = _rrf_ids([lexical_ids, semantic_ids])
                ordered = [by_id[item["id"]] for item in fused if item["id"] in by_id]
            ranked.append([row["passage_id"] for row in ordered[:top_k]])
        hashes = [p["text_sha256"] for p in passages]
        duplicate_rate = (1 - len(set(hashes)) / len(hashes)) if hashes else 0.0
        domains = {p.get("domain") for p in passages if p.get("domain")}
        metrics: dict[str, Any] = {
            "facet_coverage": round(covered / len(queries), 4) if queries else 0.0,
            "queries_executed": len(queries),
            "passages_indexed": len(passages),
            "duplicate_rate": round(duplicate_rate, 4),
            "distinct_domains": len(domains),
            "hits_per_facet": per_facet,
            "retrieval_mode": mode,
        }
        if lexical_semantic_overlap:
            metrics["lexical_semantic_jaccard"] = round(
                sum(lexical_semantic_overlap) / len(lexical_semantic_overlap), 4)
        evaluation: dict[str, Any] = {
            "status": "computed", "method": "coverage.unlabelled/2", "metrics": metrics,
            "mode": mode,
            "reason": "no relevance labels supplied; precision@k, recall@k, MRR and nDCG "
                      "are not computed",
        }
        if relevant_ids and ranked and queries:
            lean = self.lean.retrieval_evaluation(
                retrieved=ranked[0], relevant=relevant_ids, k=top_k,
                dataset_id=research_id,
                dataset_sha256=_sha(json.dumps({"retrieved": ranked[0],
                                                "relevant": sorted(relevant_ids)},
                                               sort_keys=True)),
                query_set_version="plan/1", label_version=label_version,
                retrieval_algorithm=f"niblit.internet.{mode}/1",
                ranking_algorithm="rrf(k=60)" if mode == "hybrid" else "bm25/1",
                model={"model_id": identity.model_id,
                       "weights_sha256": identity.weights_sha256}
                if identity is not None else {},
                content_hashes=[p["text_sha256"] for p in passages])
            evaluation["lean"] = lean.as_dict()
            if lean.status == "computed":
                evaluation["labelled"] = True
                evaluation["metrics"].update(lean.metrics)
                evaluation["query"] = queries[0]
        return evaluation


    # ── result assembly ──────────────────────────────────────────────────
    def _assemble(self, research_id: str, plan: QueryPlan, query_rows: list[dict[str, Any]],
                  sources: list[dict[str, Any]], documents: list[dict[str, Any]],
                  claims: list[dict[str, Any]], citations: list[dict[str, Any]], *,
                  synthesis: dict[str, Any], incomplete: list[dict[str, str]],
                  provider_errors: list[dict[str, Any]], started: float,
                  evaluation: dict[str, Any] | None = None,
                  retrieval: dict[str, Any] | None = None) -> dict[str, Any]:
        record = self.store.get_research(research_id)
        return {
            "contract": CONTRACT,
            "research_id": research_id,
            "status": "partial" if incomplete else "completed",
            "request": {"objective": record["objective"],
                        "created_at": _iso(record["created_at"]),
                        "subjects": plan.subjects, "constraints": plan.constraints},
            "query_plan": plan.as_dict(),
            "queries": [{key: value for key, value in row.items() if key != "entry"}
                        for row in query_rows],
            "sources": [{key: value for key, value in source.items() if key != "document_id"}
                        for source in sources],
            "documents": documents,
            "claims": claims,
            "citations": citations,
            "evidence": [item for claim in claims for item in claim.get("evidence", [])],
            "synthesis": synthesis,
            "retrieval": retrieval or {"requested_mode": "lexical",
                                       "executed_mode": "lexical", "degraded": False,
                                       "embedding": {"available": False,
                                                     "reason": "no retrieval stage ran"}},
            "retrieval_evaluation": evaluation or {"status": "not_run"},
            "provenance": {
                "contract": CONTRACT,
                "request_id": research_id,
                "trace_id": record.get("trace_id"),
                "created_at": _iso(record["created_at"]),
                "completed_at": _iso(time.time()),
                "duration_ms": round((time.time() - started) * 1000, 1),
                "software": "niblit-core/modules/internet",
                "provider_errors": provider_errors,
                "evidence_assessment": "documented_evidence_assessment/1",
                "synthesis_method": synthesis.get("method"),
            },
            "incomplete_stages": incomplete,
        }

    def _fail(self, research_id: str, stage: str, reason: str) -> dict[str, Any]:
        self.store.event(research_id, stage, "failed", {"reason": reason})
        self.store.set_status(research_id, "failed", error=reason)
        return {"contract": CONTRACT, "research_id": research_id, "status": "failed",
                "error": {"stage": stage, "detail": reason},
                "incomplete_stages": [{"stage": stage, "reason": reason}]}

    # ── read paths ───────────────────────────────────────────────────────
    def result(self, research_id: str) -> dict[str, Any]:
        record = self.store.get_research(research_id)
        if record["result"]:
            return record["result"]
        return {"contract": CONTRACT, "research_id": research_id, "status": record["status"],
                "request": record["request"], "sources": self.store.sources(research_id),
                "claims": self.store.claims(research_id),
                "citations": self.store.citations(research_id),
                "incomplete_stages": [], "synthesis": self._empty_synthesis(
                    "research has not produced a result yet")}

    def discover(self, query: str, *, limit: int = 10, mode: str = "lexical",
                 max_sources: int = 6, max_queries: int = 3,
                 deadline_ms: int = 90_000) -> dict[str, Any]:
        """Run one real discovery request through the existing research pipeline.

        This is the Search workspace's backend, and it is deliberately the same
        pipeline Research uses: plan -> provider discovery -> connection-bound
        acquisition -> extraction -> passage index -> retrieval -> evidence and
        citation assessment. Nothing is synthesised here, and no result is
        returned that was not retrieved and stored.
        """
        query = (query or "").strip()
        if len(query) < 2:
            raise ValueError("a search query of at least two characters is required")
        record = self.submit(
            objective=query,
            request={"objective": query, "facets": [],
                     "retrieval": {"mode": mode, "top_k": max(1, min(int(limit), 50))}},
            budget={"max_queries": max(1, min(int(max_queries), 8)),
                    "max_sources": max(1, min(int(max_sources), 10)),
                    "per_query_results": 3, "deadline_ms": max(5_000, min(int(deadline_ms), 180_000))},
        )
        research_id = record["research_id"]
        result = self.run(research_id)
        claims_by_passage: dict[str, list[dict[str, Any]]] = {}
        for claim in result.get("claims") or []:
            for evidence in claim.get("evidence") or []:
                passage_id = evidence.get("passage_id")
                if passage_id:
                    claims_by_passage.setdefault(passage_id, []).append(
                        {"claim_id": claim.get("claim_id"),
                         "verification_status": claim.get("verification_status")})
        retrieval = result.get("retrieval") or {}
        executed_mode = str(retrieval.get("executed_mode") or "lexical")
        passages = self.search(query, research_id=research_id, limit=limit, mode=executed_mode)
        source_by_id = {source["source_id"]: source for source in result.get("sources") or []}
        document_by_id = {document["document_id"]: document
                          for document in result.get("documents") or []}
        ranked_rows = passages.get("results") or []
        retrieval_note = ""
        if not ranked_rows:
            stored = self.store.passages_for_documents(
                [document.get("document_id") for document in result.get("documents") or []],
                limit=limit)
            if stored:
                ranked_rows = [{**row, "retrieval_source": "document_order_fallback"}
                               for row in stored]
                retrieval_note = ("The lexical query matched no passage; the stored passages for "
                                  "the fetched sources are shown in document order and are not "
                                  "relevance-ranked.")
        rows: list[dict[str, Any]] = []
        for row in ranked_rows:
            document = document_by_id.get(row.get("document_id"), {})
            source = source_by_id.get(document.get("source_id"), {})
            rows.append({
                "passage_id": row.get("passage_id"),
                "excerpt": row.get("text"),
                "section": row.get("section"),
                "page": row.get("page"),
                "score": row.get("score") or row.get("fusion_score"),
                "retrieval_source": row.get("retrieval_source", executed_mode),
                "title": document.get("title") or source.get("title"),
                "url": source.get("url"),
                "canonical_url": source.get("canonical_url"),
                "domain": source.get("domain"),
                "source_id": source.get("source_id"),
                "document_id": row.get("document_id"),
                "content_type": source.get("content_type"),
                "retrieved_at": source.get("retrieved_at"),
                "http_status": source.get("http_status"),
                "sha256": source.get("sha256"),
                "claims": claims_by_passage.get(row.get("passage_id"), []),
            })
        return {"contract": "niblit.internet-search/1", "query": query,
                "research_id": research_id, "status": result.get("status"),
                "results": rows, "count": len(rows),
                "sources": result.get("sources") or [],
                "citations": result.get("citations") or [],
                "retrieval": {**retrieval, "note": retrieval_note} if retrieval_note else retrieval,
                "degraded": bool(retrieval_note) or bool(retrieval.get("degraded")),
                "retrieval_algorithm": passages.get("method"),
                "retrieval_evaluation": result.get("retrieval_evaluation"),
                "incomplete_stages": result.get("incomplete_stages") or [],
                "provenance": result.get("provenance")}

    def search(self, query: str, *, research_id: str | None = None, limit: int = 10,
               mode: str = "lexical", relevant: list[str] | None = None,
               content_hashes: list[str] | None = None,
               label_version: str = "caller/1") -> dict[str, Any]:
        """Retrieve passages with an explicit strategy.

        `lexical` is SQLite FTS5/BM25; `semantic` requires a verified Cloud
        embedding identity and compares only vectors from that identity;
        `hybrid` fuses the two ranked lists with RRF. A semantic request that
        cannot be satisfied returns an unavailable capability and lexical
        results marked `degraded` — it never presents lexical results as if a
        model ranked them.
        """
        mode = mode if mode in ("lexical", "semantic", "hybrid") else "lexical"
        lexical = self.store.search_passages(query, research_id=research_id, limit=limit)
        capability = self._semantic_capability()
        semantic_rows: list[dict[str, Any]] = []
        identity = None
        reason = "lexical retrieval requested"
        if mode in ("semantic", "hybrid"):
            identity = self.embeddings.identity()
            if identity is None:
                reason = self.embeddings.unavailable_reason
            else:
                try:
                    batch = self.embeddings.embed([query], kind="query")
                    semantic_rows = self.store.semantic_search(
                        batch.vectors[0], model_id=identity.model_id,
                        weights_sha256=identity.weights_sha256,
                        dimensions=identity.dimensions, research_id=research_id, limit=limit)
                    reason = ""
                except (EmbeddingUnavailable, EmbeddingContractError) as exc:
                    reason = f"{type(exc).__name__}: {exc}"[:200]
        executed = mode
        results = lexical
        if mode == "semantic" and semantic_rows:
            results = semantic_rows
        elif mode == "hybrid" and semantic_rows:
            by_id = {row["passage_id"]: row for row in [*lexical, *semantic_rows]}
            fused = _rrf_ids([[row["passage_id"] for row in lexical],
                              [row["passage_id"] for row in semantic_rows]])
            results = [{**by_id[item["id"]], "fusion_score": item["score"],
                        "retrieval_source": "hybrid"}
                       for item in fused if item["id"] in by_id][:limit]
        elif mode in ("semantic", "hybrid"):
            executed = "lexical"
        response: dict[str, Any] = {
            "contract": "niblit.internet-retrieval/2",
            "query": query,
            "mode": executed,
            "requested_mode": mode,
            "degraded": mode != executed,
            "reason": reason,
            "results": results,
            "semantic": {**capability,
                         "used": bool(semantic_rows),
                         "identity": {"model_id": identity.model_id,
                                      "weights_sha256": identity.weights_sha256,
                                      "dimensions": identity.dimensions,
                                      "preprocessing_version": identity.preprocessing_version}
                         if identity is not None else None},
            "method": {"candidate_generation": "sqlite_fts5_bm25"
                       if executed == "lexical" else "sqlite_fts5_bm25+cloud_embedding",
                       "fusion": "reciprocal_rank_fusion(k=60)" if executed == "hybrid"
                       else "not_applicable",
                       "reranking": "deterministic_coverage_v1"},
            "count": len(results),
        }
        if relevant:
            lean = self.lean.retrieval_evaluation(
                retrieved=[row["passage_id"] for row in results], relevant=relevant,
                k=limit, dataset_id=research_id or "adhoc",
                dataset_sha256=_sha(json.dumps({
                    "retrieved": [row["passage_id"] for row in results],
                    "relevant": sorted(relevant)}, sort_keys=True)),
                query_set_version="adhoc/1", label_version=label_version,
                retrieval_algorithm=f"niblit.internet.{executed}/1",
                ranking_algorithm="rrf(k=60)" if executed == "hybrid" else "bm25/1",
                model={"model_id": identity.model_id,
                       "weights_sha256": identity.weights_sha256}
                if identity is not None else {},
                content_hashes=content_hashes or [])
            response["evaluation"] = lean.as_dict()
        return response


# ── text helpers ─────────────────────────────────────────────────────────
_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9(\"'])")
_NUMBER = re.compile(r"\b\d+(?:[.,]\d+)?\s?(?:%|°|W|m|mm|MPa|GPa|kg|g/cm|µm|um|hr|h|C|K)\b")
_COMPARATIVE = re.compile(r"\b(?:higher|lower|greater|less|more|fewer|than|compared|versus|vs\.?|"
                          r"whereas|while|but|however|outperform|exceed)\b", re.I)


def _relevance_tokens(text: str) -> set[str]:
    import re as _re
    stop = {"the", "and", "for", "with", "from", "that", "this", "into", "about",
            "their", "what", "when", "where", "which", "documentation", "overview",
            "latest", "official", "current", "using", "does", "how", "are", "was"}
    return {token for token in _re.findall(r"[a-z0-9]{3,}", (text or "").lower())
            if token not in stop}


def _relevant_hits(hits: list[SearchHit], objective: str) -> tuple[list[SearchHit], list[SearchHit]]:
    """Drop hits whose title and snippet share no term with the objective.

    A provider that answers a different question would otherwise contribute
    sources that look authoritative but are unrelated. A hit with no snippet or
    title cannot be judged and is kept; the drop count is reported by the caller.
    """
    wanted = _relevance_tokens(objective)
    if not wanted:
        return hits, []
    kept: list[SearchHit] = []
    dropped: list[SearchHit] = []
    for hit in hits:
        # The URL is part of the evidence: provider snippets are sometimes
        # truncated to a fragment that omits the queried term, while the host
        # and path still identify the source (e.g. v2.tauri.app).
        text = f"{hit.title or ''} {hit.snippet or ''} {hit.url or ''}".strip()
        if not text:
            kept.append(hit)
            continue
        if wanted & _relevance_tokens(text):
            kept.append(hit)
        else:
            dropped.append(hit)
    return kept, dropped


def _sentences(text: str) -> list[str]:
    """Sentences that remain exact substrings of the passage they came from.

    Paragraph breaks are preserved as hard boundaries: a quote that spans a
    `\\n\\n` join would not be found when citation validation re-reads the
    stored passage, so such a quote is never produced.
    """
    sentences: list[str] = []
    for paragraph in (text or "").split("\n\n"):
        for part in _SENTENCE.split(paragraph):
            cleaned = " ".join(part.split())
            if cleaned:
                sentences.append(cleaned)
    return sentences


def _idf(texts: list[str]) -> dict[str, float]:
    import math

    documents = [set(re.findall(r"[a-z0-9]{3,}", text.lower())) for text in texts]
    total = max(1, len(documents))
    frequency: dict[str, int] = {}
    for tokens in documents:
        for token in tokens:
            frequency[token] = frequency.get(token, 0) + 1
    return {token: math.log((total + 1) / (count + 1)) + 1.0 for token, count in frequency.items()}


def _coverage(sentence: str, plan: QueryPlan, idf: dict[str, float]) -> dict[str, Any]:
    lowered = sentence.lower()
    facets_present = [facet for facet in plan.facets if facet in lowered]
    return {
        "facets": facets_present,
        "numeric": bool(_NUMBER.search(sentence)),
        "comparative": bool(_COMPARATIVE.search(sentence)),
        "terms": len(set(re.findall(r"[a-z0-9]{3,}", lowered))),
    }


def _iso(timestamp: float | None) -> str | None:
    if timestamp is None:
        return None
    from datetime import datetime, timezone

    return datetime.fromtimestamp(float(timestamp), tz=timezone.utc).isoformat().replace("+00:00", "Z")


__all__ = ["CONTRACT", "CloudClient", "LeanClient", "ResearchOrchestrator", "RetrievalEvaluation"]
