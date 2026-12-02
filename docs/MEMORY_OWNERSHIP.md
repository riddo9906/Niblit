# Memory ownership — one authority, many indexes

Status: 2026-12-01. Applies to `niblit-core` (`repositories/Niblit`) and
`niblit-cloud` (`repositories/niblit-cloud-server`).

Core owns memory. Everything on the Cloud side is a **derivative index**: it can
be dropped and rebuilt from Core, and it never becomes a second authority. This
document is the reconciliation map for the stores that previously overlapped.

## 1. Authority table

| Store | Location | Written by | Read by | Authority | Rebuildable |
| --- | --- | --- | --- | --- | --- |
| `niblit_memory` package (`NiblitMemory` singleton) | `niblit_memory/__init__.py`; JSON state at `NIBLIT_MEMORY_PATH` (default: writable launch CWD → `niblit_memory.json`) | Core only (`NiblitCore`, `NiblitBrain`, ingestion, ALE) | Core memory API, retrieval, RAG | **canonical facts** (`knowledge://core/<key-digest>`) | no — source of truth |
| `memory_intel` versioned records | `modules/memory_intel/store.py` (SQLite, append-only `(memory_id, version)`) | Core governance/ingestion | Core review, evidence queries | **canonical, versioned record store** | no — source of truth |
| `memory_weighting.MemoryStore` | `modules/memory_weighting.py` (process-local) | Core weighting/maintenance pass | Core re-ranking, `sync_eligible()` | **ranking cache, not authority** | yes — recomputed |
| `RetrievalService` | `modules/retrieval_service.py` | — (read-only) | chat, RAG, MCP memory search | **read path**; facts are tier 1, passages tier 2 | n/a |
| `RAGPipeline` | `modules/rag_pipeline.py` | — (read-only) | brain LLM context | **read path** over VectorStore + MemoryGraph + trainer pairs | n/a |
| Cloud `VectorStore` | Cloud `app/cognitive_gateway/vector_store.py` (in-process, 384-d, max 10k) | Cloud `MemoryRuntime.remember()` only | Cloud `MemoryRuntime.recall()` | **derivative** | yes |
| Cloud `PGVectorStore` | Cloud `app/cognitive_gateway/pgvector_store.py` (pgvector, 384-d, HNSW `vector_cosine_ops`, IVFFlat fallback) | Cloud `MemoryRuntime.remember()` only | Cloud `MemoryRuntime.recall()` | **durable derivative** | yes |
| Cloud `MemoryRuntime` | Cloud `app/cognitive_gateway/memory_runtime.py` | — (facade) | chat, decision orchestrator, market cognition | **facade**: pgvector → in-memory → explicit empty | n/a |

## 2. Invariants

1. **Write direction is one-way.** Only `NiblitMemory` / `memory_intel` write
   authoritative memory. Cloud writes vectors, never facts; nothing in Cloud or
   the MCP surface writes `niblit_memory.json`.
2. **Derivative rows carry provenance.** Every Cloud record stores
   `authority: "niblit-core"`, `derived: true`, the source `doc_id`
   (`mem-<sha256[..24]>`), `text_sha256`, and the embedding identity. A hit
   without matching provenance/embedding identity is not comparable to Core
   memory and must be re-indexed, not merged.
3. **Deleting a derivative loses no knowledge.** Dropping the pgvector table or
   restarting the in-process store only forces a rebuild from Core.
4. **Core retrieval ranks evidence explicitly.** `RetrievalService` weights
   tier-1 facts at 1.0 and tier-2 statistics at 0.8; RAG output is context, not
   a memory write.
5. **One embedding contract.** Both Cloud backends are 384-d
   (`intfloat/multilingual-e5-small`) with `query:` / `passage:` prefixes. A
   fallback embedding is recorded as a fallback and is never presented as a
   semantic match.

## 3. Known boundaries (not defects)

* `niblit_memory.json` is a single large JSON snapshot written by Core's
  KnowledgeDB. It is intentionally not mirrored byte-for-byte in Cloud; Cloud
  indexes only what Core hands it.
* `memory_weighting.MemoryStore` holds working state in-process; it is
  reconstructed on restart and is not a persistence layer.
* `pgvector_store.py` and `vector_store.py` share the same 384-d contract and
  `upsert`/`search`/`health`/`close` surface so `MemoryRuntime` can switch
  backends without the callers changing.
