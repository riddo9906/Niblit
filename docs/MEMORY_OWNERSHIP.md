# Memory ownership — one authority, many indexes

Status: 2026-12-17. Applies to `niblit-core` (`repositories/Niblit`) and
`niblit-cloud` (`repositories/niblit-cloud-server`).

Core owns memory. Everything on the Cloud side is a **derivative index**: it can
be dropped and rebuilt from Core, and it never becomes a second authority. This
document is the reconciliation map for the stores that previously overlapped.

## 1. Authority table

| Store | Location | Written by | Read by | Authority | Rebuildable |
| --- | --- | --- | --- | --- | --- |
| Memory desk ledger | `runtime/memory-framework/ledger.sqlite3` (memory desk on 8772) | Core only through `modules.memory_api.MemoryStoreAPI` | memory desk `/api/memory/*`, retrieval, Qdrant projection | **canonical memory store** | no — source of truth |
| `MemoryStoreAPI` | `modules/memory_api.py` | Core callers and completed chat turns | memory desk routes, governance | **one memory API contract**: write, read, search, cascade delete with provenance | n/a |
| Legacy compatibility stores | `niblit_memory.json`, `niblit_fused.sqlite`, `niblit_data.sqlite` | legacy compatibility writers only | migration/read compatibility | **compatibility snapshots / migration sources**, not canonical memory | yes — legacy input |
| UI chat transcript | `modules/llm_chat_memory.py` (`llm_chat_history.sqlite`) | completed chat turns | context selection | **UI transcript only**, `store_meta.role = ui_transcript_only` | no — transcript record |
| `memory_intel` versioned records | `modules/memory_intel/store.py` (SQLite, append-only `(memory_id, version)`) | Core governance/ingestion | Core review, evidence queries | **domain evidence record store**, not the canonical general memory store | no — evidence records |
| `memory_weighting.MemoryStore` | `modules/memory_weighting.py` (process-local) | Core weighting/maintenance pass | Core re-ranking, `sync_eligible()` | **ranking cache, not authority** | yes — recomputed |
| `RetrievalService` | `modules/retrieval_service.py` | — (read-only) | chat, RAG, MCP memory search | **read path**; facts are tier 1, passages tier 2 | n/a |
| `RAGPipeline` | `modules/rag_pipeline.py` | — (read-only) | brain LLM context | **read path** over VectorStore + MemoryGraph + trainer pairs | n/a |
| Cloud `VectorStore` | Cloud `app/cognitive_gateway/vector_store.py` (in-process, 384-d, max 10k) | Cloud `MemoryRuntime.remember()` only | Cloud `MemoryRuntime.recall()` | **derivative** | yes |
| Cloud `PGVectorStore` | Cloud `app/cognitive_gateway/pgvector_store.py` (pgvector, 384-d, HNSW `vector_cosine_ops`, IVFFlat fallback) | Cloud `MemoryRuntime.remember()` only | Cloud `MemoryRuntime.recall()` | **durable derivative** | yes |
| Cloud `MemoryRuntime` | Cloud `app/cognitive_gateway/memory_runtime.py` | — (facade) | chat, decision orchestrator, market cognition | **facade**: pgvector → in-memory → explicit empty | n/a |

## 2. Invariants

1. **Write direction is one-way.** Canonical memory is written only through
   `modules.memory_api.MemoryStoreAPI` into the memory desk ledger. Cloud writes
   vectors, never facts. Nothing writes `niblit_memory.json`, `niblit_fused.sqlite`
   or `niblit_data.sqlite` as an authority; they are compatibility snapshots.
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

* `niblit_memory.json`, `niblit_fused.sqlite` and `niblit_data.sqlite` are
  legacy compatibility migration snapshots written by Core's older writer paths.
  They are not mirrored byte-for-byte in Cloud; Cloud indexes only what Core
  hands it.
* The 17 December 2026 migration backed up every store, left all legacy rows in
  place and queued 6,774 missing rows into the canonical ledger outbox.
  `llm_chat_history.sqlite` rows remain UI transcript only and are retained on
  memory delete.
* `memory_weighting.MemoryStore` holds working state in-process; it is
  reconstructed on restart and is not a persistence layer.
* `pgvector_store.py` and `vector_store.py` share the same 384-d contract and
  `upsert`/`search`/`health`/`close` surface so `MemoryRuntime` can switch
  backends without the callers changing.
