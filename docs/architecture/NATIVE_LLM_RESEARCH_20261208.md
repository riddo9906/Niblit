# Native LLM Research Report — 2026-12-08

Scope: the local inference/embedding/retrieval stack Niblit Core governs on this
workstation (AMD RX 580 8 GB, Windows, Vulkan). Every claim below is either
quoted from the source, or marked **Conclusion** (our reading) or **Open
question** (not established by any source we read, so it must be tested).

All sources accessed 2026-12-08. Nothing was downloaded.

## 1. Installed artifacts (measured, not assumed)

| Artifact | Measurement | Command |
| --- | --- | --- |
| `llama-server.exe` | `version: 9205 (dd7cad719)`, built with MSVC 19.44.35228.0 for x64 | `llama-server --version` |
| Binary path | `D:/NiblitAIOS/toolchains/llama.cpp/build/bin/Release/llama-server.exe` | filesystem |
| Sidecar DLLs | `ggml-vulkan.dll`, `ggml-cpu.dll`, `llama.dll`, `mtmd.dll` | filesystem |
| Vulkan device | enumerated by the binary (RX 580) | `llama-server --list-devices` |
| ONNX Runtime | 1.32.0 (`CPUExecutionProvider`) | `python -c "import onnxruntime"` |
| tokenizers | 0.23.3 | `python -c "import tokenizers"` |
| numpy | 2.5.4 | `python -c "import numpy"` |
| Embedding model | `D:/models/onnx/e5-small/{model.onnx,tokenizer.json,config.json,tokenizer_config.json}` | filesystem |
| e5-small graph | inputs `input_ids`, `attention_mask`, `token_type_ids` (int64, `[batch, seq]`); output `last_hidden_state` `[batch, seq, 384]` | `onnxruntime.InferenceSession` introspection |
| e5-small config | `hidden_size: 384`, `max_position_embeddings: 512`, BERT, 12 layers / 12 heads | `config.json` |
| e5-small tokenizer | `XLMRobertaTokenizer`, `model_max_length: 512` | `tokenizer_config.json` |
| GGUF models | `/d/models`: qwen2.5-0.5b (smallest), qwen2.5-coder-3b/14b, qwen3-1.7b/4b/8b, llama3.2-1b, gemma-3-4b | filesystem |

**Conclusion.** The runtime is CPU-fallback- and Vulkan-capable, and the local
embedding path is fully self-contained (graph + tokenizer are on disk). No
download is needed to make `POST /api/v1/inference/chat` or embeddings local.

## 2. llama.cpp server HTTP surface

Source: `ggml-org/llama.cpp`, `tools/server/README.md`
(<https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md>),
accessed 2026-12-08.

Documented:

- `GET /health` — public, no API key; `200 {"status":"ok"}` only once the model
  is loaded, `503 {"error":{"code":503,"message":"Loading model",...}}` while
  loading. `/v1/health` also works.
- `POST /v1/chat/completions` — OpenAI-compatible chat, synchronous and
  streaming (`"stream": true`). "While no strong claims of compatibility with
  OpenAI API spec is being made, in our experience it suffices to support many
  apps." Multimodal `image_url` parts are accepted when the model supports them.
- `POST /completion` — native completion with the full llama.cpp option set;
  explicitly *not* OpenAI-compatible.
- `GET /props` — server global properties; read-only unless started with
  `--props`.
- `POST /v1/embeddings` — server-side embeddings when the server was started
  with `--embeddings`.

**Conclusion.** A governed chat client should talk to `/v1/chat/completions`
and probe `/health` for readiness, exactly as `llama_server_manager` already
does. `503 while loading` is the documented signal, so a gateway must not treat
a not-yet-ready server as "model missing".

**Open question (must test, not assume).** Version 9205 predates some newer
helpers; whether `GET /v1/models` is present in *this* build, and what
`/props` exposes as `build_info`, is unverified. The gateway therefore treats
model identity as best-effort: `/v1/models` → first `data[].id`, else
unavailable, and only *contradicts* the active profile when a value is
actually returned.

## 3. GGUF format

Source: `ggml-org/ggml`, `docs/gguf.md`
(<https://github.com/ggml-org/ggml/blob/master/docs/gguf.md>), accessed
2026-12-08.

Documented: files are magic + version + metadata KV + tensor info + tensor
data, aligned by `general.alignment`; fields are written sequentially;
metadata keys are hierarchical `lower_snake_case` separated by `.`; models are
little-endian by default. Types include `LoRA` adapters and `vocab`-only files;
shards are named `<NNNNN>-of-<NNNNN>`.

**Conclusion.** `modules/gguf_validator.inspect_gguf_file` (magic, version,
bounded metadata/tensor counts) matches the spec's framing and is the correct
pre-flight gate. Sharded and LoRA artifacts must not be registered as a single
loadable chat model; `mmproj` is an excluded artifact, consistent with the
catalogue's `excluded_artifacts`.

**Open question.** No source states a maximum tensor count that a hostile file
could exploit; our 500,000 / 50,000 caps are our own policy, not spec.

## 4. Qdrant retrieval

Source: Qdrant, "Similarity Search" (<https://qdrant.tech/documentation/search/search>),
accessed 2026-12-08.

Documented: a unified `Query API` (`POST /collections/{name}/points/query`)
became available in v1.10 and is the documented interface for search; the
legacy `points/search` endpoint is still what many clients use. Collections
declare vector `size` and `distance` at creation.

**Conclusion.** `native_memory_service` uses `points/search` against a live
v1.x server, which works but is the legacy surface. Dimension conflicts must be
caught at collection creation (already implemented) because Qdrant will reject
mismatched vectors at upsert time, not at query time. Per-domain, per-profile
collection names keep a re-embed migration from mixing vector spaces.

**Open question.** The exact v1.x point-count/scroll payload for filtering by
`content_hash` before upsert is not pinned by a doc version here; the service
uses the stable `scroll` endpoint with a `must` match filter and treats an
error as "no duplicate", so a missing scroll never blocks an upsert.

## 5. Embeddings and preprocessing (e5)

Sources: `intfloat/multilingual-e5-small` model card
(<https://huggingface.co/intfloat/multilingual-e5-small>); HF `tokenizers`
API (<https://huggingface.co/docs/tokenizers/api/tokenizer>); ONNX Runtime
Python API (<https://onnxruntime.ai/docs/api/python/api_summary.html>),
accessed 2026-12-08.

Documented: e5 models are trained with `query: ` / `passage: ` prefixes and
expect them at inference time; `tokenizers` exposes `encode_batch` plus
`enable_truncation(max_length=…)`; ONNX Runtime sessions are created once and
reused, and `InferenceSession.run` takes a name→array feed dict.

**Conclusion.** `config/native_llm_architecture.json`'s `memory_contract`
(384 dims, `intfloat/multilingual-e5-small`, `niblit.e5-prefix/1`) already
matches the on-disk graph, so the local provider is a drop-in: prefix by
`input_type`, truncate at 512, mean-pool `last_hidden_state` under the attention
mask, L2-normalize (Qdrant uses Cosine).

**Measured (2026-12-08).** The pooling choice is now backed by a comparison
against a sentence-transformers reference rather than an assumption; see §5.1.
The two paths agree to float32 precision and produce identical rankings on the
measurement set.

### 5.1 Measured: ONNX mean pooling vs a sentence-transformers reference

Reproduce with `python scripts/native_llm_embedding_parity.py` (offline:
`HF_HUB_OFFLINE=1`, `local_files_only=True`). Both paths use the same weights —
the ONNX export in `D:/models/onnx/e5-small` and the cached
`intfloat/multilingual-e5-small` checkpoint — the same e5 prefixes, mean pooling
under the attention mask, L2 normalization, and `max_seq_length` 512.

Setup: 30 Niblit domain documents (runtime, governance, memory, packaging) and
10 queries written as paraphrases, each with one hand-labelled relevant
document. Vectors are compared pairwise; retrieval is compared by ranking the
30 documents per query.

| Measurement | Result |
| --- | --- |
| dimensions | 384 (both) |
| cosine, local vs reference (documents) | min 0.99999991, mean 0.99999999, max 1.00000008 |
| cosine, local vs reference (queries) | min 0.99999994, mean 0.99999998, max 1.00000002 |
| max absolute component difference | 1.29e-07 |
| Recall@1 | 0.60 local / 0.60 reference |
| Recall@3 | 0.90 local / 0.90 reference |
| nDCG@5 | 0.8062 local / 0.8062 reference |
| identical top-1 | 10 / 10 queries |
| Spearman over the similarity matrices | 1.0 |

**Conclusion.** The hand-written mean-pooling pipeline reproduces the library
reference to float32 rounding — the largest per-component disagreement is
1.3e-07, the expected ONNX-vs-`torch` arithmetic difference — and the retrieval
outcome is identical: same top-1 for every query, same recall and nDCG, rank
correlation 1.0. The earlier "compatible, not identical" caveat is resolved in
favour of the implementation, so no vector migration is needed for this reason.

**What this does not show.** Recall@1 of 0.60 is a property of this small,
deliberately adversarial paraphrase set and of e5-small itself, not of our
pooling: both paths score exactly the same. These numbers are a parity check,
not a retrieval-quality benchmark, and must not be quoted as one. The four
misses are semantic near-neighbours — for example "what must travel with the
llama-server executable" ranks the "one model per process" document first. A
quality claim needs a larger labelled corpus.

#### 5.1.1 Long inputs and the 512-token truncation boundary

The short-text parity check above never approaches the model's window, so the
"truncation behaves like the reference" claim is measured separately. Two long
documents (a 10,200-character repeat and a 12,320-character Qdrant note) exceed
the window and are truncated to 512 tokens on both paths; two boundary
sentences are cut exactly at it.

Long inputs (`max_seq_length` 512):

| Case | chars | tokens before truncation (reference) | tokens after (local / reference) | cosine |
| --- | --- | --- | --- | --- |
| long-repeat | 10,200 | 2,604 | 512 / 512 | 0.999999989889 |
| long-qdrant | 12,320 | 3,304 | 512 / 512 | 1.000000042562 |
| boundary-a | 5,740 | 1,663 | 512 / 512 | 0.999999977343 |
| boundary-b | 5,745 | 1,663 | 512 / 512 | 0.999999977343 |

Cut-point boundary cases, built so the character at the cut is multi-byte
(`漢`) or whitespace:

| Case | chars | tokens built | tokens before truncation | tokens after (local / reference) | cosine |
| --- | --- | --- | --- | --- | --- |
| boundary-511-multibyte | 2,330 | 511 | 511 | 511 / 511 | 0.999999988292 |
| boundary-513-multibyte | 2,340 | 513 | 513 | 512 / 512 | 1.000000027718 |
| boundary-511-whitespace | 2,330 | 511 | 511 | 511 / 511 | 0.999999991769 |
| boundary-513-whitespace | 2,340 | 513 | 513 | 512 / 512 | 0.999999987145 |

The lowest cosine across every case above is 0.999999987145; the overall minimum
over the whole run is 0.999999911381 (still short-text documents). The
post-truncation token counts agree on every case — 511 stays 511, 513 becomes
512 — so the cut lands in the same place, including when the cut character is
multi-byte or whitespace. `scripts/native_llm_embedding_parity.py` now enforces
this: it exits non-zero if any cosine falls below `--min-cosine` (default
0.9999), if top-1 retrieval diverges for any query, or if the truncation token
counts differ between the two paths.

**What this does not show.** These boundary sentences are synthetic and unpadded
in meaning: they establish that the two tokenizer/truncation paths agree, not
that retrieval over long documents is good. The `漢` case also confirms byte-
versus-character cut behaviour only for a single multi-byte character at the
boundary, not for arbitrary Unicode sequences spanning the cut.

## 6. Windows / Vulkan / RX 580 assessment

Documented: llama.cpp ships Vulkan and CPU backends; `--list-devices` enumerates
devices per backend (this build enumerates the RX 580).

**Conclusion.** Vulkan is the only GPU path on Windows for this card in this
build; ROCm is not a Windows story here. An 8 GB card fits 0.5B–4B Q4 models
with room for KV cache; 14B at Q4 does not fit and must be refused by admission
control unless the operator explicitly chooses CPU fallback.

**Open question (must test).** Actual tokens/s and VRAM headroom for each
candidate at a given `ctx_size`. Our estimates are formula-based
(`estimate_model_memory_mb`), not measured. A benchmark run is required before
quoting performance, and we do not quote one here.

## 7. "Must test, not assume" list

1. `GET /v1/models` and `build_info` presence in build 9205.
2. Streaming chunk shape and `[DONE]` terminator from this build.
3. Behaviour of `/v1/chat/completions` when `model` does not match the loaded
   file (we pass the registry `model_id`; the server may ignore it).
4. Measured VRAM/tokens-per-second for each catalogue model.
5. e5-small ONNX vectors vs a sentence-transformers reference on the same text —
   **measured 2026-12-08, §5.1**: rankings identical (10/10 top-1, Spearman 1.0),
   recall unchanged, max component delta 1.3e-07.
6. Qdrant scroll filter response shape for the deployed server version.
7. Whether `--embeddings` is needed for `/v1/embeddings` in this build (we do
   not depend on it; embeddings are local ONNX).
