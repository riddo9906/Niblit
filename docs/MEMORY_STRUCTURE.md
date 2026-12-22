# Niblit memory structure

Updated 17 December 2026.

## Storage responsibilities

| Layer | Implementation | Responsibility |
| --- | --- | --- |
| Canonical memory store | Memory desk ledger on 8772 (`runtime/memory-framework/ledger.sqlite3`) | The one memory store: records, provenance, lexical index, durable outbox, Qdrant projections and audit |
| One memory API | `modules.memory_api.MemoryStoreAPI` and memory desk routes `/api/memory/*` | Write, read, search and cascade delete with provenance (`source`, `request_id`, `model`, timestamps) |
| Chat transcript | `modules.llm_chat_memory.LLMChatMemory` (`llm_chat_history.sqlite`) | UI transcript only; `store_meta.role = ui_transcript_only`, never treated as memory by the API |
| Legacy compatibility stores | `niblit_memory.json`, `niblit_fused.sqlite`, `niblit_data.sqlite` | Migration snapshots/read compatibility; cascade delete removes matching legacy copies and reports counts |
| Context selection | `modules.memory_context.select_recent_messages` | Pure rules for selecting recent conversation context; no database or inference access |
| Unified cognitive memory | `niblit_memory.unified_memory_engine.UnifiedMemoryEngine` | Category-specific in-process recall, importance, anchor protection, and forwarding to knowledge/governed memory |
| Semantic retrieval | Ledger gateway with Qdrant projections | Vector retrieval and governed records; optional backend availability is separate from transcript persistence |
| Graph memory | Existing cognitive memory and graph-scoring modules | Structured concept relationships and retrieval-backed reasoning |

## Write ownership and cascade delete

All new memory writes go through `MemoryStoreAPI.write`, which writes one
idempotent ledger record keyed by `request_id` with provenance (`source`,
`request_id`, `model`, `created_at`, `observed_at`, `updated_at`). Completed chat
turns call the same API through the memory desk `/api/local-tutor/chat-turn`
route. Reads and searches use the same ledger and return provenance.

`MemoryStoreAPI.delete` deletes by record id or request id. It revokes the
ledger record/lexical entries, removes outbox and source-head rows for that
source, removes the Qdrant projection, and cascades matching copies out of the
legacy JSON, fused SQLite and data SQLite stores. It returns per-store removed
counts, projection status and remaining orphan counts. `llm_chat_history.sqlite`
rows are retained because that file is the UI transcript, marked
`ui_transcript_only`.

The original KnowledgeDB JSON, fused SQLite and data SQLite files remain as
compatibility migration snapshots. The migration on 17 December 2026 backed up
every store, left all legacy rows in place and queued 6,774 missing rows into
the canonical ledger outbox. Lifecycle log events and fact relationship indexes
remain historical legacy data, not memory records. Core still has legacy writer
paths for compatibility until the restart window switches all readers/writers
to the memory API.

## Conversation continuity

The transcript database is UI-only. It is marked in `store_meta` with
`role=ui_transcript_only` and `is_memory_store=false`.

Completed turns use `add_exchange(user, assistant)`: both messages commit in a
single SQLite transaction, or neither does. Dashboard file-question responses,
chat completions, and the HF integrations use this method. Individual `add`
writes remain supported. Connections close after use, and session IDs use UUIDs.

History remains stored when Niblit restarts or inference is paused. Loading
context selects at most 40 messages and 24,000 content characters by default.
The selection preserves a chronological suffix and whole messages, and drops
an assistant reply whose question fell outside the window. If the newest
message is too large to fit, older context is not substituted for it. Selection
does not delete stored history. Explicit `max_chars=None` disables the text
budget; nonpositive limits return no messages.

Character budgets are not model token budgets. The full prompt, source
evidence, and requested output still require provider-specific token accounting.
Automatic summarization and per-conversation isolation are separate future
changes; current default history intentionally spans application sessions.

## Reasoning fallback

An empty parsed inference response does not count as successful reasoning.
The existing ranked graph-memory fallback remains available when the provider
returns no conclusion. This does not fabricate a successful model response.

## Verification

Tests use disposable SQLite/JSON files and disable external model downloads.
Coverage includes restart continuity, concurrent turn ordering, transaction
rollback, bounded context, prefix collisions, anchor promotion, shared JSON
ownership, invalid serialization, semantic forwarding, and graph fallback.
The existing memory, cognitive architecture, HF, chat-completions, and dashboard
file-question regressions were also exercised. Machine-readable results live
under `diagnostics/memory-*.xml` and are excluded from source control.

These changes update source code. The previously built desktop executable
must be rebuilt to include them. No full interactive inference session or
memory migration is claimed by the unit and integration checks.
