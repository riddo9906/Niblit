# ADR 20261128E — R20 Internet Manager and Memory Intelligence

**Status:** Accepted and implemented (R20).
**Baseline:** Core `9057d05` + R19 working tree; Lean `cc56727`; Cloud `5a3f203`; Desktop `473b382`.

## 1. Context

R18 established a four-pillar runtime (Core orchestration, Lean deterministic
analysis, Cloud llama.cpp inference, Desktop/Tauri UI). R19 added control-plane,
market, risk, policy and evaluation-job surfaces on Core. R20 adds two
subsystems: external-information acquisition (Internet Manager) and persistent
knowledge (Memory Intelligence).

Both touch untrusted input (the open web) and durable state (knowledge), so the
decisions below are mostly about where authority sits and what is refused.

## 2. Decisions

### D1 — Core owns both subsystems; no new service or database server

`/internet/*` and `/memory/*` are routers mounted on the existing `server.app`
next to the R19 control and market routers. Both reuse `control_api.guard`, so
there is one authentication/authorisation policy. Lean is called over its
existing HTTP evaluation API; Cloud is probed at its existing base URL. No new
port, process, model runtime or scheduler was introduced.

Persistence uses two SQLite files under `NIBLIT_DATA_DIR`
(`internet.sqlite3`, `memory_intel.sqlite3`), matching the R19 convention
(WAL, foreign keys, explicit transactions). Two files, not one, because
research evidence and knowledge have different retention and deletion
obligations.

**Rejected:** a single new document store; a Qdrant collection for memory
vectors. No embedding contract was verified against the installed Cloud build,
and inventing one would produce vectors whose model identity we cannot state.

### D2 — Acquisition extends the audited R18 guard; it does not re-implement it

`modules/internet/acquire.py` imports `_url_allowed` and `_PublicRedirects`
from `modules/governed_research.py` (already audited in R18) and adds what
research needs: raw bytes, MIME allow-listing, `Content-Length` and streamed
size limits, an RFC 9111 subset cache (`max-age`, `no-store`, `Expires`),
robots.txt (RFC 9309 via `urllib.robotparser`), and extraction into passages.

Redirect targets are revalidated with the same guard. DNS is resolved at
validation time; this does not by itself defeat DNS rebinding, which is listed
as a residual risk (§6).

### D3 — Search providers declare availability; none is faked

`ProviderRegistry` contains:

* `seed_urls` — operator-supplied URLs, first query only;
* `wikipedia` — MediaWiki Action API `list=search` (documented, credential-free,
  rate-limited), with local deterministic reordering by query-token overlap;
* configured JSON endpoints (`NIBLIT_SEARCH_ENDPOINTS`);
* `internet_manager` — the existing Serpex/SerpAPI-backed class, reused.

A provider whose credentials are missing reports `missing_configuration` and is
not called. Result-less runs return `partial` with `discovery` named as the
incomplete stage; no result is invented.

### D4 — Evidence, claims and citations are separate records

A claim is created only from a sentence in a stored passage that mentions a
researched subject and at least two domain terms. Evidence links the claim to
the exact passage, quote and quote hash. Citation validation re-reads the
passage from SQLite and checks quote containment, quote hash and source status;
a failure yields `unresolved` and `verification_status = unverified`.

Synthesis is `extractive.evidence_only` unless a model produced it. No model
call is issued in R20 because no chat contract was verified for the configured
Cloud build; claiming a model summary would misattribute authorship.

### D5 — Retrieval metrics need labels

`/evaluation/retrieval` on Lean computes precision@k, recall@k, MRR, nDCG@k,
hit rate and duplicate rate from caller-supplied relevance labels
(`niblit.lean.retrieval-evaluation/1`). The research pipeline has no relevance
labels for open-web results, so it reports *coverage* (facet coverage, passages
indexed, duplicate rate, distinct domains) and states that P@k/recall/MRR/nDCG
are not computed. This is deliberate: an unlabelled P@5 would be an invented
number.

### D6 — Memory is append-only, versioned and evidence-bound

`(memory_id, version)` rows are immutable; `current` is a pointer. Identity is
the *fact slot* (type, entity, predicate, conditions), not the value, so a
changed value becomes version 2 with `supersedes = 1` while version 1 keeps its
content, evidence and lifecycle `superseded`. A different measurement condition
produces a separate record related by `contradicts`.

Quantities are stored with a canonical unit from a closed table; unknown units
are rejected (`unknown_unit`). `recorded_at` (when we learned it) is separate
from `valid_from`/`valid_until` (when it is true).

Subject mention resolution is deterministic (`distinctive_token/1`): the
subject's words minus the shared head "steel" must occur in the claim, and a
claim naming a different grade (316 vs 304) does not resolve to a 304 subject.
Equally specific candidates resolve to `ambiguous` and nothing is stored.

### D7 — Knowledge graph: relational, not RDF

Typed relations (`supersedes`, `contradicts`) live in a relational table. No
requirement for formal ontology, inference or cross-vocabulary interoperability
has been established, so OWL 2 / RDF 1.1 and a graph database are not adopted;
they remain a future option if a reasoning requirement appears.

### D8 — Deletion is a manifest, not a promise

Purging a memory removes all versions, evidence links and the FTS row, and
returns what was removed and what was not touched (research evidence is a
separate retained record; no vectors exist; no replicas exist). Retrieval
defaults to `active` only and lists superseded versions under `excluded`
rather than presenting them as current.

## 3. Contracts

| Contract | File | Validated by |
|---|---|---|
| `niblit.internet-research/1` | `contracts/niblit.internet-research-1.schema.json` | JSON Schema 2020-12 in `tests/test_internet_r20.py` |
| `niblit.memory-record/1` | `contracts/niblit.memory-record-1.schema.json` | JSON Schema 2020-12 in `tests/test_memory_intel_r20.py` |
| `niblit.lean-evaluation/1` (retrieval) | `niblit_lean_algos/evaluation/retrieval.py` | Lean tests + live POST |
| errors | `application/problem+json` (RFC 9457 shape) | route code |

## 4. Data model

Internet: `research`, `research_queries`, `sources`, `documents`, `passages`,
`passage_fts` (FTS5), `claims`, `evidence`, `citations`, `research_events`,
`http_cache`.

Memory: `entities`, `records`, `current`, `memory_evidence`, `relations`,
`events`, `record_fts` (FTS5).

Documents store both the retrieved-bytes hash (on `sources`) and the extracted
text hash (on `documents`); extraction is lossy and neither replaces the other.

## 5. Standards and documentation consulted

JSON Schema 2020-12; OpenAPI (FastAPI generation); RFC 9110 (methods, status,
redirects); RFC 9111 §4.2 (freshness subset); RFC 9309 (robots); RFC 9457
(problem details); OWASP SSRF Prevention Cheat Sheet; W3C PROV-O as the
conceptual provenance model (sources/activities/agents mapped in
`provenance` blocks); MediaWiki Action API `list=search`; lxml HTML parsing;
pypdf extraction; SQLite FTS5 (BM25); OpenTelemetry context propagation
(existing R18/R19 setup, unchanged).

No certification or compliance is claimed for any standard.

## 6. Residual risks and limitations

1. **DNS rebinding**: validation and connection use separate resolutions; a
   pinning HTTP transport is required to close this fully.
2. **Semantic retrieval is not implemented**: no verified embedding contract;
   `/internet/search` reports `lexical_only` and memory reports
   `semantic_search.available = false`.
3. **Model-assisted synthesis/extraction not exercised**: Cloud was not running
   during R20 verification.
4. **Claim extraction is conservative**: subject anchoring and facet mapping
   reject many true statements; a live run produced 24 claims from 107 passages,
   and only a subset ingests into memory.
5. **Contradiction across real sources was not produced live**: versioning,
   conditions and contradiction handling are verified by tests and by live
   lifecycle operations, not by two real documents disagreeing.
6. **Prompt injection**: fetched text is stored and quoted verbatim and never
   interpreted as instructions; the extractive synthesis path executes no tool
   or model action. A model-assisted path would need output validation before
   promotion to memory, which is not implemented.
7. **No cross-user isolation model** beyond the existing single-operator Core
   guard; multi-tenant isolation is out of scope for this installation.

## 7. Verification evidence (2026-11-28)

* Core tests: 19 passed (`tests/test_internet_r20.py`, `tests/test_memory_intel_r20.py`).
* Lean tests: 5 passed (`tests/test_retrieval_metrics.py`).
* Live research `research-fedfed3c66cc4e83`: 4 sources (Wikipedia), 107 passages,
  3 claims, 3/3 citations resolved, `completed`.
* Memory: 2 records created from research, each with research provenance and one
  evidence quote; archive → excluded from active retrieval → restore.
* Restart: research, claims, citations, memory records and evidence survived a
  Core restart with the same hashes.
* Desktop: `/intel` renders live provider status and real memory records from
  Core (`niblit-ui/artifacts/r20-intel-memory.png`); build and `tsc --noEmit` pass.
