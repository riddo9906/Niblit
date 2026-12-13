# LLM Engineering and Training Standard

**Status:** normative engineering reference  
**Scope:** Niblit native model, local GGUF inference, and delegated training runs  
**Owner:** Niblit platform engineering  
**Last evidence pass:** 2026-12-06

This document separates three things that are often conflated:

1. **Training or adapting** a model (data, tokenizer, PyTorch/Hugging Face stack).
2. **Quantizing and serving** a trained model (GGUF, llama.cpp, Ollama, ONNX).
3. **Delegating** inference to a hosted provider through a governed contract.

A method is only adopted when its stage, artifact and verification surface are
named. Every statement below is labelled **documented** (an upstream source says
it), **configured** (Niblit's files declare it) or **observed** (measured on this
host). A configured value is not proof that a runtime uses it.

> The native 6.86M-parameter model in `modules/native_llm/` is a deterministic
> parameter, adaptation and memory-contract scaffold. It is **not** a capable
> chat model and does not establish native tool-calling capability. Local chat
> capability comes from a served GGUF model, not from this scaffold.

## 1. Official references

| Area | Official source | What it governs |
|---|---|---|
| Determinism and seeds | [PyTorch reproducibility](https://docs.pytorch.org/docs/stable/notes/randomness.html) | Seeding, deterministic algorithms, data-loader workers, documented non-determinism |
| Checkpoints | [PyTorch save/load tutorial](https://docs.pytorch.org/tutorials/beginner/saving_loading_models.html) | `state_dict`, optimizer state, resume boundaries, device mapping |
| Tokenizer algorithms | [Hugging Face tokenizers quicktour](https://huggingface.co/docs/tokenizers/quicktour), [tokenizer summary](https://huggingface.co/docs/transformers/tokenizer_summary) | BPE, Unigram, WordPiece, special tokens, fast tokenizers |
| SentencePiece | [SentencePiece options](https://github.com/google/sentencepiece/blob/master/doc/options.md) | `model_type`, vocabulary size, byte fallback, normalization, user-defined symbols |
| Dataset processing | [Hugging Face datasets](https://huggingface.co/docs/datasets/use_dataset) | `map`, `filter`, splits, streaming, fingerprinting |
| LoRA / QLoRA | [PEFT LoRA](https://huggingface.co/docs/peft/developer_guides/lora), [PEFT quantization](https://huggingface.co/docs/peft/developer_guides/quantization) | Rank, alpha, target modules, 4-bit loading, adapter merge |
| SFT | [TRL SFTTrainer](https://huggingface.co/docs/trl/sft_trainer) | Chat templates, packing, completion-only loss, PEFT integration |
| Preference alignment | [TRL DPOTrainer](https://huggingface.co/docs/trl/dpo_trainer), [TRL GRPOTrainer](https://huggingface.co/docs/trl/grpo_trainer) | Preference pairs, reference model, beta, group sampling, reward functions |
| Safe tensor files | [safetensors](https://huggingface.co/docs/safetensors/index) | Header validation, no arbitrary pickle execution, shard layout |
| GGUF format | [ggml GGUF specification](https://github.com/ggml-org/ggml/blob/master/docs/gguf.md) | Magic, version, metadata KV, tensor descriptors, alignment |
| llama.cpp build | [llama.cpp build guide](https://github.com/ggml-org/llama.cpp/blob/master/docs/build.md) | CPU, Vulkan, CUDA, Metal backends and runtime flags |
| GGUF quantization | [llama.cpp quantize](https://github.com/ggml-org/llama.cpp/blob/master/tools/quantize/README.md) | `Q4_K_M`, `Q8_0`, importance matrices, output verification |
| ONNX quantization | [ONNX Runtime quantization](https://onnxruntime.ai/docs/performance/model-optimizations/quantization.html) | Dynamic/static QDQ, calibration, execution providers |
| Tool calling | [OpenAI function calling](https://platform.openai.com/docs/guides/function-calling) | Tool schema shape, JSON arguments, model-selected calls |
| Evaluation | [lm-evaluation-harness interface](https://github.com/EleutherAI/lm-evaluation-harness/blob/main/docs/interface.md) | Task versions, few-shot settings, limits, result JSON |
| Ollama on Windows | [Ollama Windows](https://github.com/ollama/ollama/blob/main/docs/windows.md) | `OLLAMA_MODELS`, service model, local API |
| AWQ | [llm-awq](https://github.com/mit-han-lab/llm-awq) | Activation-aware weight quantization |
| GPTQ | [GPTQ](https://github.com/IST-DASLab/gptq) | Layer-wise post-training quantization |

Method papers (not vendor documentation) remain the reference for DPO, GRPO,
LoRA and QLoRA: `arXiv:2305.18290`, `arXiv:2402.03300`, `arXiv:2106.09685` and
`arXiv:2305.14314`. Cite the paper for the method and the library documentation
for the implementation actually used.

## 2. Delivery model

### 2.1 Train / adapt

Use a dedicated Python environment for the training stack. `requirements.txt`
pins the runtime surface (`transformers>=4.40.0`, `safetensors>=0.4.3`,
`sentencepiece>=0.2.0`, `numpy>=1.24.0`, `jsonschema==4.26.0`), but it does not
install `torch`, `datasets`, `peft`, `trl` or `lm_eval`. Treat those as an
optional training extra, pin them in a lockfile for the chosen Python version,
and verify wheel availability before a run.

### 2.2 Quantize / serve

A trained checkpoint is not a serving artifact. Produce a GGUF (or ONNX) file,
record its size, header, tensor count, quantization recipe and SHA-256, then
serve it through llama.cpp or Ollama. The server never reads a PyTorch
checkpoint directly.

### 2.3 Delegate

When a hosted model is used, the provider call is an inference capability, not
a second agent. Niblit keeps tool execution, approvals and memory authority in
Core. The provider receives a bounded prompt and returns text.

## 3. Data curation and deduplication

1. **Collect with provenance.** Record source, retrieval time, licence or
   consent basis, content hash and a stable document id. A dataset without
   provenance is not eligible for SFT.
2. **Normalize before hashing.** Unicode NFKC, line-ending normalization,
   whitespace collapse and removal of boilerplate. Hash the normalized text with
   SHA-256 for exact deduplication.
3. **Near-duplicate removal.** Use MinHash/LSH or token Jaccard over shingles;
   keep the earliest or highest-quality copy and record which copies were
   collapsed. Do not rely on filename equality.
4. **Split before training.** Assign train/validation/test by document, not by
   row. Deduplicate across splits, then verify no test document appears in
   train. Evaluation data is never mixed into SFT.
5. **Scrub secrets and personal data.** Reject paths and patterns that match
   credentials, tokens, `.env` files or broker state. A dataset builder must not
   read the live memory authority or a secret store.
6. **Balance and cap.** Cap synthetic examples per category, keep real traces
   distinct from fixtures, and label every record `synthetic: true|false` plus a
   `provenance` string. Unlabeled synthetic data is a correctness bug.
7. **Validate tool calls.** Every emitted tool call must satisfy the tool's
   parameter schema before export. A dataset that teaches an invalid call is
   worse than no example.

## 4. Tokenizer training

- **BPE** is the default for code and mixed text when a fast tokenizer is
  required. **Unigram/SentencePiece** is appropriate when a compact vocabulary
  and subword regularization matter.
- Choose vocabulary size from corpus size and language mix, not from a default.
  Record the training corpus digest, normalization rule, byte fallback setting
  and special tokens.
- Special tokens must match the chat template: BOS/EOS, pad, system, user,
  assistant and tool roles. A mismatch is a training/serving bug even when the
  model trains.
- Byte fallback keeps unknown characters representable. If it is disabled,
  verify the corpus cannot produce `<unk>`.
- Training a tokenizer is deterministic only when the corpus order, seed and
  library version are pinned. Persist `tokenizer.json`,
  `tokenizer_config.json`, `special_tokens_map.json` and a SHA-256 manifest.
- Changing the vocabulary changes the embedding matrix. Continue pretraining
  only after resizing embeddings and recording which rows were initialized.
- Niblit's optional `TokenizerTrainer` is a SentencePiece path. Its default
  output now resolves under `NIBLIT_NATIVE_DIR` (default
  `D:\NiblitAIOS\native-model`), never `./niblit_tokenizer`.

## 5. Pretraining and continued pretraining

- Objective: causal language modelling with next-token cross-entropy. Pack
  sequences to the configured context length and mask padding consistently.
- Log tokens seen, loss, gradient norm and learning rate per step. A loss spike
  is investigated before a checkpoint is promoted.
- Clip the global gradient norm (Niblit's native profile uses `5.0`). Keep
  `strict_finite_check` on: a non-finite loss or gradient aborts the step.
- Use mixed precision only with a documented dtype and loss-scaling policy.
  Keep an fp32 master copy when the optimizer requires it.
- Checkpoint model, optimizer, scheduler, scaler, step, RNG state and data
  position. A checkpoint without resume state is an export, not a checkpoint.
- Continued pretraining uses a lower learning rate, replay of general data and
  an evaluation gate. Do not overwrite the base checkpoint; write a new one.
- For Niblit's native NumPy model, "pretraining" means deterministic parameter
  construction plus bounded adaptation diagnostics. It is not evidence of
  language capability.

## 6. Supervised fine-tuning (SFT)

- Use the model's own chat template. Do not hand-build a different role format.
- Compute loss on assistant tokens (and tool-call JSON where intended), not on
  system instructions or user text. If completion-only masking is unavailable,
  document the alternative and its effect.
- Keep tool schemas in the prompt only when the model was trained to use them.
  A model that has never seen a schema should not be asked to call tools.
- Prefer a small, validated, deduplicated set over a large noisy one. Record the
  exact dataset digest and split.
- For LoRA, record base model revision, rank, alpha, dropout, target modules,
  learning rate, batch size, gradient accumulation, epochs and seed.
- Evaluate before and after on held-out tasks: answer quality, JSON validity,
  tool selection, argument validity and abstention. Keep the previous adapter.

## 7. Preference and RL alignment

- **DPO** needs chosen/rejected pairs for the same prompt. It uses a reference
  model and a `beta` that controls deviation. Length and verbosity bias must be
  measured, not assumed away.
- **GRPO** samples a group of completions per prompt and uses a reward function.
  Rewards must be deterministic and inspectable. Keep a KL or reference anchor
  so the policy cannot drift without bound.
- Preference tuning follows SFT. It does not repair a model that cannot follow
  the chat template or emit valid JSON.
- Reward hacking is a real failure mode. Evaluate on a held-out rubric and a
  safety/abstention set, not only on the training reward.

## 8. LoRA and QLoRA

- LoRA freezes base weights and trains low-rank adapters. Start with a small
  rank, target attention projections, and scale alpha with rank.
- QLoRA loads the base in 4-bit (NF4 with double quantization where supported),
  computes in a higher-precision dtype, and trains LoRA adapters. It reduces
  memory, not the need for evaluation.
- Keep adapters separate from base weights. Record the adapter digest, base
  model digest and merge command. A merged model is a new artifact.
- Niblit's `LLMArchitectEngine` paths now resolve under `native_directory()`;
  explicit `NIBLIT_FINETUNE_OUTPUT_DIR` and dataset environment variables still
  win.

## 9. Evaluation

- Pin the harness version and task revisions. Record few-shot count, limit,
  seed, prompt template and model revision.
- Run a smoke subset first, then the full task. A benchmark number without the
  task version and settings is not reproducible.
- Evaluate tool behaviour separately: tool-selection accuracy, JSON parse rate,
  schema-valid argument rate, unknown-tool rate and abstention when evidence is
  missing.
- Keep a regression gate: a candidate must not lose more than the agreed margin
  on held-out quality, validity or safety. Store results as JSON with the model
  and dataset digests.
- `lm_eval` is optional and not installed in the observed environment. Its
  absence is reported, not worked around with an unverified substitute.

## 10. Quantization and artifact integrity

- **GGUF `Q4_K_M`** is the balanced default for local serving. Use `Q8_0` for
  small models where quality matters more than size. Record the exact recipe.
- Use an importance matrix when the quantizer supports it, and compare a small
  evaluation set before and after quantization.
- **AWQ/GPTQ** are alternative post-training quantization paths. They require
  calibration data and a compatible runtime; do not mix their artifacts with
  llama.cpp GGUF loading.
- A GGUF artifact is accepted only when magic, version, tensor count, metadata
  count, file size and SHA-256 match the pinned record. A size match alone is
  not integrity.
- Niblit's pin covers `D:/models/Qwen3-8B-Q4_K_M.gguf`: 5,027,783,488 bytes,
  GGUF v3, 399 tensors, 28 metadata fields, SHA-256
  `d98cdcbd03e17ce47681435b5150e34c1417f50b5c0019dd560e4882c5745785`
  (**configured**). The header and size were re-read on 2026-12-06
  (**observed**); the full hash was not recomputed in that pass.
- Never serve a file after a hash mismatch. Quarantine it by moving it aside and
  re-acquire it; never delete the only copy during diagnosis.

## 11. Reproducible layout and workflows

Use one artifact root, outside the repository:

```text
D:\NiblitAIOS\native-model\
  datasets\{raw,curated,sft,dpo,eval}\
  tokenizer\
  checkpoints\
  adapters\
  gguf\
  eval\
  logs\
  tmp\
```

`NIBLIT_NATIVE_DIR` overrides the root. Existing explicit overrides
(`NIBLIT_DATA_DIR`, `NIBLIT_SFT_DATASET_PATH`, `NIBLIT_DPO_DATASET_PATH`,
`NIBLIT_FINETUNE_OUTPUT_DIR`, `NIBLIT_TOKENIZER_DIR`) remain authoritative for
their own paths.

**Seeding.** Set Python, NumPy and framework seeds; record them. Set
`PYTHONHASHSEED` before interpreter start when hash order matters. Deterministic
algorithms can be slower and are not guaranteed for every kernel; document the
exception rather than claiming bitwise reproducibility.

**Checkpointing.** Write atomically to a temporary sibling and rename. Keep the
last good checkpoint plus the best evaluation checkpoint. Verify a reload before
deleting an older copy.

**Testing.** Use `pytest` contract tests for parameter shapes, bias separation,
finite/norm invariants, routing caps, step ceilings, rollback and path
confinement. Tests must not download models, start servers, call a broker or
write to the live memory authority. Put `--basetemp` under
`D:\NiblitAIOS\tmp`.

## 12. Hardware-aware local runtime

**Target:** AMD RX 580 4GB, Windows, llama.cpp Vulkan or CPU; Ollama models under
`D:\models\ollama`.

- Build llama.cpp with the Vulkan backend and verify the device is visible before
  selecting GPU layers. Fall back to CPU when Vulkan initialization fails.
- A 4GB card cannot hold an 8B `Q4_K_M` model plus context. Use a 1.7B, 3B or
  4B model, or partial layer offload with a reduced context. Measure; do not
  assume.
- Budget KV cache and context explicitly. A larger context can consume more
  memory than the weight file.
- Set `OLLAMA_MODELS=D:\models\ollama` before starting the Ollama service. Do not
  pull models during a diagnostic run.
- Record tokens/second, peak memory, context size, backend and model digest for
  any performance claim. Niblit has not published a measured RX 580 benchmark in
  this document.

## 13. Niblit evidence map

| Item | Evidence | State |
|---|---|---|
| Native parameter layout | 63 specs, 6,855,168 params; 6,833,152 weights + 22,016 calibration | **observed** |
| Bias separation | 17,408 projection bias; 2,304 norm bias; 2,304 norm scale; 39 calibration blocks | **observed** |
| Routing offsets | 4 domains x 8,192 = 32,768; cap 0.25; peaks 0.1875/0/0.125/0.0625 | **observed** |
| Total incl. routing | 6,887,936 | **observed** |
| Adaptation ceiling | `MAX_STEPS_PER_CALL=16`; clip 5.0; `pipeline_adaptation.enabled=false`; default 4 | **configured** |
| Adaptation execution | Weight-only updates, finite checks, snapshot rollback; not exposed as a tool/route | **observed** |
| Memory bridge | `niblit.native-memory-bridge/1`, 384-d, e5 prefixes, unit norm, Core authority | **configured** |
| Memory embedder | Deterministic BLAKE2b hash stand-in, labelled fallback; not e5 weights | **observed** |
| GGUF pin | One artifact pinned; header/size match | **configured + observed** |
| Training extras | `datasets`, `peft`, `trl`, `lm_eval`, `llama_cpp` absent in the observed interpreter | **observed** |
| Native capability | 6.86M diagnostic scaffold, not a chat model | **observed** |

## 14. Change gates

A change to this area is complete only when:

1. The parameter/bias/routing accounting is unchanged or explicitly versioned.
2. Finite and unit-norm invariants still pass.
3. Adaptation remains disabled by default, bounded and rollback-safe.
4. Tool arguments are validated by schema, not only by key presence.
5. Skill text is labelled untrusted and grants no permission.
6. Training artifacts resolve under `D:\NiblitAIOS`.
7. Focused `pytest` contracts pass and no server, model download or live trade
   was started.
