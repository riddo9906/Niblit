# Niblit retrieval — search engine, browser and knowledge store

**Status:** implemented and verified on 2026-11-30
**Code:** `modules/web_retrieval/` · **Tests:** `tests/test_web_retrieval.py` (19 passing)

This document describes the retrieval subsystem Niblit actually runs: how a
resource is fetched, how text becomes an index, which published ranking methods
are used, and what the subsystem can and cannot do. It is written from executed
evidence; where a number appears it was produced by a command in this
repository.

---

## 1. What was built, and what it is not

| Capability | Implementation | Verified how |
|---|---|---|
| Browser (fetch + extract) | `browser.py`: policy-enforcing HTTP/`file://` client, robots.txt, size and content-type limits, HTML → title/description/headings/passages/links | fetch-policy tests; real local ingestion of 50 repository documents |
| Ingestion | `index.py`: fetch → extract → passage → postings → links → entities | idempotence test; `ingest` CLI over `docs/architecture/*.md` |
| Structured storage | `store.py`: SQLite (WAL) documents, chunks, postings, links, entities, crawl runs | persistence test across reopen |
| Linking | typed `links` table + `entities`/`document_entities` co-occurrence layer | PageRank test; entity extraction test |
| Search | `retrieve.py`: BM25, positional proximity, PageRank, spreading-activation expansion, RRF, MMR | ranking, signal-breakdown and ablation tests |
| Interfaces | `python -m modules.web_retrieval …`, `GET /api/web-retrieval/search`, `POST /api/web-retrieval/documents` | CLI run; router mounted in `server.py` |
| Integration | `retrieval_service.py`: one fused query/ingest path called by chat, `RAGPipeline`, and the agent tools `knowledge_search` / `knowledge_ingest` | 32 integration tests; end-to-end run over the 50-document index (§5.1, §6) |

It is **not** a rendering browser. It does not execute JavaScript; a page whose
content is produced client-side yields only its server-rendered text. It is
**not** a vector database: relevance comes from lexical statistics and the link
graph, with no embedding model, so it works with zero model downloads and every
score is explainable. Semantic recall is the price of that choice, and §5 says
so explicitly.

---

## 2. Pipeline

```
URL / file
   │  Browser.fetch          robots.txt (RFC 9309), RFC 3986 canonicalisation,
   │                          per-host delay, max_bytes, content-type allowlist
   ▼
FetchedPage (bytes + provenance + sha256)
   │  extract                HTMLParser: title, meta description, headings,
   │                          passages, resolved links; script/style discarded
   ▼
ExtractedDocument
   │  chunk                  ~110-word passages, 20-word overlap, heading label
   ▼
passages ──► terms.analyse ──► postings (term, chunk, tf, positions)
   │
   ├──► links (hyperlink edges, resolved to document ids when known)
   └──► entities (capitalised phrases and acronyms, with counts)
   ▼
SQLite: documents, chunks, postings, links, entities, crawl_runs
```

Every stage refuses rather than guesses: an unsupported scheme, a disallowed
path, an oversized body, a non-text content type or an empty document raises a
typed error with a stable `code` (`robots_disallowed`, `too_large`,
`unsupported_content_type`, `ingestion_failed`). A repeated ingestion of
unchanged text is a no-op keyed on the normalised text digest.

---

## 3. Ranking methods

Each method is a published algorithm and can be switched off, so a result can be
attributed to a mechanism rather than to one opaque score.

| Signal | Algorithm | Reference | Where |
|---|---|---|---|
| Lexical relevance | BM25 with `k1=1.2`, `b=0.75` over the positional inverted index | Robertson & Zaragoza, *The Probabilistic Relevance Framework* (2009) | `SearchEngine.bm25` |
| Word order | proximity bonus when adjacent query terms are adjacent in the passage | classic positional retrieval model | `SearchEngine.proximity` |
| Document authority | PageRank, `d=0.85`, power iteration to 1e-10, blended as `score·(1+0.3·rank)` | Page, Brin, Motwani & Winograd, 1998 | `SearchEngine.pagerank` |
| Recall | spreading activation from the top documents to their strongest non-query terms, geometric decay 0.6, second pass at weight 0.5 | Collins & Loftus, 1975 (semantic memory); Crestani, 1997 (IR) | `SearchEngine.expand` |
| Fusion | Reciprocal Rank Fusion, `k=60`, merging base and expanded rankings | Cormack, Clarke & Büttcher, SIGIR 2009 | `SearchEngine.search` |
| Diversity | Maximal Marginal Relevance, `λ=0.7` over the candidate pool | Carbonell & Goldstein, SIGIR 1998 | `SearchEngine._apply_mmr` |

Why this composition rather than a single score: BM25 alone cannot use
document structure; PageRank alone ignores the query; expansion alone drifts
off-topic. Fusing rank positions (RRF) is the standard way to combine signals
whose scores are not on a common scale, and MMR is the standard remedy for five
near-identical passages from one page.

Term analysis is a light S-stemmer (plural/possessive), not Porter: it never
merges semantically distinct words, and a search can be explained in the words
the user typed. Hyphens split, so `stop-loss` and `stop loss` retrieve the same
passages.

---

## 4. Workflows (all real, all runnable)

```bash
# 1. Index local documents (same pipeline as the web, via file:// URLs)
python -m modules.web_retrieval ingest docs/architecture/*.md

# 2. Search, with the full signal breakdown
python -m modules.web_retrieval search "rotary positional embeddings" --top-k 5

# 3. Ablate a signal to see what it contributed
python -m modules.web_retrieval search "stop loss policy" --no-expand --no-mmr --no-graph

# 4. Crawl a site within a budget (robots.txt respected, per-host delay applied)
python -m modules.web_retrieval crawl https://example.org/ --max-pages 10 --max-depth 1

# 5. Inspect the index, graph size and recent runs
python -m modules.web_retrieval stats

# 6. Through the Core HTTP surface
curl "http://127.0.0.1:8801/api/web-retrieval/search?q=evidence+digest&top_k=5"
curl -X POST http://127.0.0.1:8801/api/web-retrieval/documents \
     -H 'content-type: application/json' \
     -d '{"text": "...", "url": "urn:note:1", "title": "Note"}'
```

`search` exits non-zero when nothing matches, so it is scriptable.

### Why the HTTP surface does not fetch URLs

`POST /api/web-retrieval/documents` indexes text the caller already holds and
never performs a network fetch on the caller's behalf. Server-side fetching of
caller-supplied URLs is a request-forgery primitive (OWASP SSRF). Network
acquisition stays in the operator-run CLI, where a person chose the seed and the
policy. This is a deliberate boundary, not an omission.

---

## 5. Memory, cognition and retrieval models

The subsystem deliberately implements documented, *different* memory and
retrieval mechanisms rather than one blended "AI memory" claim. Each maps to a
distinct structure and a distinct operation:

| Memory model | In Niblit | Operation |
|---|---|---|
| **Semantic memory** — meaning-bearing knowledge independent of when it was learned | the inverted index (`postings`) and the entity layer (`entities`, `document_entities`) | BM25 retrieval, entity linking between documents |
| **Episodic memory** — a specific event with time and provenance | `documents` (`url`, `fetched_at`, `content_sha256`) and `crawl_runs` (`started_at`, `seed`, `policy`, counts) | provenance lookup; every passage traces to a fetch |
| **Associative / spreading activation** — activation flows from a concept to related concepts | term–document bipartite graph walked in `SearchEngine.expand` | query expansion, with decay so distant associations contribute less |
| **Structural importance** — importance derived from the link topology | `links` + PageRank | authority prior in ranking |
| **Working memory** — the transient state of the current task | per-request query state: analysed terms, expansion terms, candidate pool, MMR selection | returned in every search response |

What this is **not**: there is no claim of consciousness, understanding or
reasoning here. These are retrieval mechanisms with published definitions,
chosen because they are inspectable and testable. "Understanding" in this
subsystem means *the query terms, the passage terms and the link structure agree
on which passage is relevant* — a measurable property, evaluated in
`tests/test_web_retrieval.py` by relevance, ablation and idempotence tests, not
asserted.

Relationship to the rest of Niblit: `niblit_memory` remains the system of record
for long-term facts and `modules.vector_store` remains the dense-semantic
retriever. This subsystem is the lexical + graph retriever that needs no model
downloads. It does not replace either; §5.1 describes the fused service through
which they are composed.

---

## 5.1 One retrieval path: the fused service

Niblit had four retrieval stacks and each was reachable from a different caller,
so chat, agents and the CLI could disagree about what the system knew:

| Stack | Answers | Cost on this machine |
|---|---|---|
| `modules.web_retrieval` | lexical passages: BM25, proximity, PageRank, expansion, RRF, MMR | ~0.1–0.2 s |
| `modules.graph_rag` | authoritative Tier-1 facts and Tier-2 statistics | ~0 s (in-memory) |
| `modules.vector_store` | dense/embedding similarity (Qdrant → FAISS → memory) | embedding-model load |
| `modules.knowledge_comprehension` | multi-hop spreading activation over the memory graph (SECA) | 12.6 s to build, 7.2 s per query |

`modules/retrieval_service.py` is now the single query and ingestion surface. It
consults the configured sources, fuses their rankings and reports which source
produced each hit.

**Fusion.** Reciprocal Rank Fusion (Cormack, Clarke & Büttcher, 2009):
`Σ 1 / (k + rank)`, `k = 60`. RRF uses only ranks, so incomparable score scales
(BM25 totals are unbounded, cosine is `[-1, 1]`, SECA scores are activation
counts) cannot let one source dominate. Authoritative facts are not rank-fused:
an exact `subject predicate object` match always precedes text similarity,
preserving the documented `graph_rag` priority rule (Tier 1 > Tier 2 > Tier 3).

**Source selection.** `NIBLIT_RETRIEVAL_SOURCES` is a comma-separated subset of
`passages`, `facts`, `vectors`, `graph`. The default is `passages,facts` because
both are local and fast enough for a per-turn chat path. The other two are
opt-in for measured reasons, not caution:

* `vectors` constructs a `VectorStore`, which loads (and on first use downloads)
a sentence-transformer model — seconds of latency and network traffic that must
not happen inside a request.
* `graph` builds the SECA memory graph: 12.6 s to construct and 7.2 s per query
on this tree.

**Where it is wired.**

| Surface | Before | Now |
|---|---|---|
| `niblit_brain.think()` | `RAGPipeline` block + 3-tier Graph-RAG block, querying the same stores twice | one `RetrievalService.search(sources=("passages","facts"))`; uses `priority_prompt` when a fact matched |
| `modules.chat_completions.py` | Graph-RAG tiers only | same tiers, plus a passage block; `CompletionResult.retrieval_stats` reports provenance |
| `modules/rag_pipeline.py` | vector store + SECA | `get_rag_pipeline()` wires the service; federated path also returns `priority_prompt`; `add_document` writes to the shared index |
| Agent tools | none | `knowledge_search(query, max_results)` and `knowledge_ingest(text, url, title)` in the tool registry |

The brain's SECA block is deliberately still present: it feeds
`RewardEngine.record_feedback` for credit assignment, which is a separate
function from building context.

**Ingestion.** `RetrievalService.ingest(text, url=..., title=...)` writes every
configured writable target and reports each one as `ok` or the reason it was
skipped, so a partial write is visible rather than half-indexed and silent. The
first ingestion into a missing index creates it; a *search* against a missing
index reports `passage index not built at …` instead of inventing an empty one.

**Authority without a model load.** `GraphRAGPipeline.query()` searches Tier 3,
which constructs a `VectorStore` and loads an embedding model. Fact lookup needs
no vectors, so `GraphRAGPipeline.fact_lookup(question)` was added: a public
Tier-1/Tier-2 entity lookup with the same return shape and an empty
`tier3_docs`. The fused service uses it when available. This is what took the
first federated query from **18.9 s to 0.22 s**.

**Degradation contract.** Every source is failure-isolated. An unavailable or
broken backend is recorded in `degraded` with its reason and contributes
nothing; it is not retried, so a dead source does not tax every later query. A
chat turn loses recall, never the answer.

**Retrieval contracts that callers may rely on.** `top_k` bounds the fused text
hits; authoritative facts are never truncated, because a matched fact is an
answer rather than a ranking candidate (`render` still applies `max_chars`).
Backends are resolved lazily and exactly once under a lock, so concurrent first
requests cannot double-construct the fact store or the passage index.

**Regression gate.** `make test-retrieval` re-runs the contract:

```bash
python -m pytest tests/test_retrieval_service.py test_rag_pipeline.py \
  test_chat_completions.py test_graph_rag.py test_graph_rag_bridge.py \
  test_tool_registry.py test_builtin_tools.py tests/test_web_retrieval.py -q
```

Last verified run on this tree: **329 passed, exit 0** for those eight suites
together with `tests/test_native_llm_probe.py`,
`tests/test_native_llm_serving.py` and `test_niblit_brain.py`.

---

## 6. Measured behaviour

From `tests/test_web_retrieval.py` and the CLI runs on this machine:

* 19/19 tests pass, covering: RFC 3986 canonicalisation, robots refusal,
  content-type and size refusal, HTML extraction (script content excluded,
  links resolved), passage chunking, S-stemmer behaviour, BM25 ordering, signal
  breakdown, re-ingestion idempotence, PageRank ordering, expansion ablation,
  persistence across reopen, crawl budget and same-origin limits, and local file
  ingestion.
* Ingesting the repository's own `docs/architecture/*.md` produced a live index
  used for the queries in §4 (figures in §7 of the run log for this session).
* `tests/test_retrieval_service.py`: **32/32 pass**, covering source selection,
facts-before-passages ordering, Tier-1-over-Tier-2, provenance counts, RRF
duplicate merging, score-scale independence, degraded-source isolation, query
validation, rendering caps, ingest-then-search, per-target skip reasons, status,
`RAGPipeline` federation, chat prompt injection, and both agent tools.
* End-to-end on the 50-document / 1,857-passage index: `search` 0.217 s for
eight passages plus facts; `RAGPipeline.query` 0.133 s; a warm
`ChatCompletions.complete` 0.086 s with retrieval attached. The first federated
call before `fact_lookup` existed measured 18.882 s, all of it embedding-model
load from Tier 3.

Limits that must not be papered over:

1. **Lexical only.** A query that shares no term with the passage it wants will
   miss unless expansion reaches it through a retrieved neighbour.
2. **Entity extraction is a heuristic.** Capitalised phrases and acronyms are a
   linking device, not a named-entity recogniser; there is no NER evaluation.
3. **PageRank is over the local corpus.** A document with no inbound links gets
   only the teleport floor; authority is not imported from the web at large.
4. **No JavaScript, no authentication, no cookies.** Paywalled or
   client-rendered pages cannot be indexed.

---

## 7. References

* Salton & McGill, *Introduction to Modern Information Retrieval* (1983) — inverted files
* Robertson & Zaragoza, *The Probabilistic Relevance Framework: BM25 and Beyond* (2009)
* Page, Brin, Motwani & Winograd, *The PageRank Citation Ranking* (1998)
* Cormack, Clarke & Büttcher, *Reciprocal Rank Fusion* (SIGIR 2009)
* Carbonell & Goldstein, *The Use of MMR for Diversity-Based Reranking* (SIGIR 1998)
* Collins & Loftus, *A Spreading-Activation Theory of Semantic Processing* (1975)
* Crestani, *Application of Spreading Activation Techniques in Information Retrieval* (1997)
* Harman, *How Effective is Suffixing?* (SIGIR 1991)
* RFC 9309 — Robots Exclusion Protocol; RFC 3986 — URI generic syntax; RFC 9110 — HTTP semantics
* WHATWG HTML Standard — element categories and parsing
* OWASP — Server-Side Request Forgery prevention cheat sheet
