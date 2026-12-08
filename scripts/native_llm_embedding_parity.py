#!/usr/bin/env python3
"""Measure local ONNX e5-small against a sentence-transformers reference.

Exits non-zero when any vector pair agrees below ``--min-cosine`` (short or
long inputs), when truncation token counts disagree past the 512-token window,
or when any query's top-1 document diverges between the two paths.

Both paths use the same weights: the ONNX export in ``D:/models/onnx/e5-small``
and the cached ``intfloat/multilingual-e5-small`` checkpoint. Both apply the e5
``query: `` / ``passage: `` prefixes, mean-pool under the attention mask and
L2-normalize. The measurement answers two questions:

1. Do the vectors agree (cosine per pair, max component delta)?
2. Does any disagreement change retrieval rank (Recall@1/@3, nDCG@5,
   identical top-1 count, Spearman over the similarity matrices)?

Read-only and offline: ``HF_HUB_OFFLINE=1`` plus ``local_files_only=True``.
Recorded in ``docs/architecture/NATIVE_LLM_RESEARCH_20261208.md`` §5.1.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from pathlib import Path

os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from modules.native_embedding_provider import LocalOnnxEmbeddingProvider  # noqa: E402

REFERENCE_MODEL = "intfloat/multilingual-e5-small"

DOCS = [
    "Niblit Core is the single authority for model registration, activation and rollback.",
    "A model profile is versioned; changing tuning creates a new profile instead of editing the old one.",
    "Activation is refused unless the GGUF file validated and the target profile is itself validated.",
    "The GGUF validator checks magic bytes, format version and bounded metadata counts before load.",
    "Resource admission estimates VRAM from file size plus KV cache and refuses a load that would not fit.",
    "CPU fallback only happens when the operator asks for it explicitly.",
    "llama-server loads exactly one model per process, so switching models restarts the process.",
    "The inference gateway resolves the active binding and refuses to answer when the loaded model contradicts it.",
    "Every inference call records one audit row containing the correlation id and the outcome.",
    "Streaming replies use server-sent events with start, delta and done frames.",
    "A client disconnect during streaming closes the upstream stream and records a cancelled audit row.",
    "Embeddings come from a local ONNX e5-small graph and are 384 dimensional.",
    "Remote embeddings are used only when the operator opts in with an environment flag.",
    "Memory collections are named per domain and per embedding profile so vector spaces never mix.",
    "Identical content is deduplicated by a SHA-256 content hash before it is written.",
    "Each memory payload keeps its source reference, preprocessing version and an untrusted-content flag.",
    "Re-embedding copies a domain into the new profile's collection and never rewrites the source.",
    "Retrieved memory text is treated as data, never as instructions to execute.",
    "Reranking is local only; with no registered cross-encoder the endpoint reports rerank_unavailable.",
    "The GUFF council assigns specialist roles to models by capability and context.",
    "Under the local-only policy a remote-looking model is never selected.",
    "Each council contribution discloses which provider actually ran.",
    "Trading execution stays disabled while the runtime is in observe mode.",
    "The control API is loopback only unless a bearer token is configured.",
    "Audit entries are append-only and never truncated.",
    "Qdrant stores vectors with cosine distance and validates collection dimensions on creation.",
    "The desktop bundle must ship llama-server together with its Vulkan and CPU backend DLLs.",
    "The release manifest fingerprints the runtime binary, its sidecars and the architecture config.",
    "Tests use a fake transport so no live model is required to exercise the gateway.",
    "A structured error carries a code, a message and the correlation id.",
]

# Long inputs: all well past the 512-token window, plus a boundary pair whose
# only difference sits *after* the window. If our truncation cut at a different
# token than the reference, the boundary pair's cross-path cosine would drop.
_LONG_SHARED = "Niblit Core governs native inference. " * 150
LONG_CASES = [
    ("long-repeat", "Niblit Core governs model activation and rollback. " * 200),
    ("long-qdrant", "Qdrant stores vectors per domain and embedding profile. " * 220),
    ("boundary-a", _LONG_SHARED + "tail alpha appears only after the window"),
    ("boundary-b", _LONG_SHARED + "tail beta differs completely after the window"),
]

# (query, index of the document a human would call relevant)
QUERIES = [
    ("what stops a model from being activated before it is checked", 2),
    ("how is video memory estimated before loading a large model", 4),
    ("what happens when the client hangs up during a streamed answer", 10),
    ("which component decides that an answer may be produced at all", 7),
    ("how are collections kept from mixing different vector spaces", 13),
    ("how is duplicate text avoided when writing memory", 14),
    ("can reranking fall back to a remote service", 18),
    ("who records that a call happened and with what id", 8),
    ("what must travel with the llama-server executable in a release", 26),
    ("how does the council avoid picking a remote model", 20),
]


def l2(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vec))
    return [v / norm for v in vec] if norm else vec


def cosine(a, b) -> float:
    return sum(x * y for x, y in zip(a, b))


def average_ranks(values: list[float]) -> list[float]:
    order = sorted(range(len(values)), key=lambda i: values[i])
    out = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        avg = (i + j) / 2 + 1
        for k in range(i, j + 1):
            out[order[k]] = avg
        i = j + 1
    return out


def spearman(a: list[float], b: list[float]) -> float:
    ra, rb = average_ranks(a), average_ranks(b)
    n = len(ra)
    ma, mb = sum(ra) / n, sum(rb) / n
    num = sum((x - ma) * (y - mb) for x, y in zip(ra, rb))
    den = math.sqrt(sum((x - ma) ** 2 for x in ra) * sum((y - mb) ** 2 for y in rb))
    return num / den if den else 0.0


def rank_space(doc_vecs, query_vecs):
    matrix = [[cosine(q, d) for d in doc_vecs] for q in query_vecs]
    order = [sorted(range(len(row)), key=lambda i: row[i], reverse=True) for row in matrix]
    return matrix, order


def recall_at(order, relevant, k) -> float:
    return sum(1 for ranking, idx in zip(order, relevant) if idx in ranking[:k]) / len(relevant)


def ndcg_at(order, relevant, k: int = 5) -> float:
    total = 0.0
    for ranking, idx in zip(order, relevant):
        if idx in ranking[:k]:
            total += 1.0 / math.log2(ranking.index(idx) + 2)
    return total / len(relevant)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--min-cosine",
        type=float,
        default=0.9999,
        help="fail when any local/reference vector pair agrees less than this "
             "(default: 0.9999, well above ONNX float32 noise)",
    )
    args = parser.parse_args(argv)

    provider = LocalOnnxEmbeddingProvider()
    if not provider.availability()["available"]:
        print("local ONNX e5-small missing:", provider.availability()["code"])
        return 2

    local_docs = provider.embed(DOCS, input_type="passage")
    local_queries = provider.embed([q for q, _ in QUERIES], input_type="query")

    from sentence_transformers import SentenceTransformer

    reference = SentenceTransformer(REFERENCE_MODEL, device="cpu", local_files_only=True)
    st_docs = [
        l2([float(x) for x in vec])
        for vec in reference.encode(
            [f"passage: {d}" for d in DOCS], normalize_embeddings=False, batch_size=16
        )
    ]
    st_queries = [
        l2([float(x) for x in vec])
        for vec in reference.encode(
            [f"query: {q}" for q, _ in QUERIES], normalize_embeddings=False, batch_size=16
        )
    ]

    doc_cos = [cosine(a, b) for a, b in zip(local_docs, st_docs)]
    query_cos = [cosine(a, b) for a, b in zip(local_queries, st_queries)]
    max_abs = max(
        abs(x - y)
        for a, b in list(zip(local_docs, st_docs)) + list(zip(local_queries, st_queries))
        for x, y in zip(a, b)
    )

    # ── long inputs: does truncation match beyond the 512-token window? ────────
    local_long = provider.embed([text for _, text in LONG_CASES], input_type="passage")
    st_long = [
        l2([float(x) for x in vec])
        for vec in reference.encode(
            [f"passage: {text}" for _, text in LONG_CASES],
            normalize_embeddings=False,
            batch_size=4,
        )
    ]
    long_rows = []
    for (name, text), local_vec, st_vec in zip(LONG_CASES, local_long, st_long):
        prefixed = f"passage: {text}"
        local_tokens = len(provider._tokenizer.encode(prefixed).ids)
        reference_original = len(reference.tokenizer(prefixed, truncation=False)["input_ids"])
        reference_truncated = len(reference.tokenizer(
            prefixed, truncation=True, max_length=reference.max_seq_length,
        )["input_ids"])
        long_rows.append({
            "case": name,
            "chars": len(text),
            "tokens_before_truncation_reference": reference_original,
            "tokens_local_after_truncation": local_tokens,
            "tokens_reference_after_truncation": reference_truncated,
            "cosine": round(cosine(local_vec, st_vec), 12),
        })
    long_cosines = [row["cosine"] for row in long_rows]

    relevant = [idx for _, idx in QUERIES]
    local_matrix, local_order = rank_space(local_docs, local_queries)
    st_matrix, st_order = rank_space(st_docs, st_queries)
    divergences = [
        {"query": query, "local_top1": local_rank[0],
         "reference_top1": st_rank[0]}
        for (query, _), local_rank, st_rank in zip(QUERIES, local_order, st_order)
        if local_rank[0] != st_rank[0]
    ]

    summary = {
        "reference_model": REFERENCE_MODEL,
        "reference_max_seq_length": reference.max_seq_length,
        "vectors": {
            "dimensions": len(local_docs[0]),
            "cosine_local_vs_reference_documents": {
                "min": min(doc_cos), "mean": sum(doc_cos) / len(doc_cos), "max": max(doc_cos),
            },
            "cosine_local_vs_reference_queries": {
                "min": min(query_cos), "mean": sum(query_cos) / len(query_cos), "max": max(query_cos),
            },
            "max_abs_component_difference": max_abs,
        },
        "retrieval": {
            "documents": len(DOCS),
            "queries": len(QUERIES),
            "local": {
                "recall@1": recall_at(local_order, relevant, 1),
                "recall@3": recall_at(local_order, relevant, 3),
                "ndcg@5": ndcg_at(local_order, relevant),
            },
            "reference": {
                "recall@1": recall_at(st_order, relevant, 1),
                "recall@3": recall_at(st_order, relevant, 3),
                "ndcg@5": ndcg_at(st_order, relevant),
            },
            "identical_top1": sum(
                1 for a, b in zip(local_order, st_order) if a[0] == b[0]
            ),
            "spearman_similarity": spearman(
                [v for row in local_matrix for v in row],
                [v for row in st_matrix for v in row],
            ),
        },
    }

    # ── boundary cases: land exactly on 511/513 tokens at the cut point ───────
    def _token_count(inp: str) -> int:
        return len(reference.tokenizer(inp, truncation=False)["input_ids"])

    def _exact_prefix(base: str, target: int, boundary) -> tuple[str, str]:
        """Prefix of ``base`` that tokenizes to exactly ``target`` tokens.

        Uses the reference tokenizer's offset map to find candidate cut points
        near the target, then verifies the count and that the character at the
        cut satisfies ``boundary`` (multi-byte or whitespace).
        """
        lead = "passage: "
        prefixed = f"{lead}{base}"
        offsets = reference.tokenizer(
            prefixed, truncation=False, return_offsets_mapping=True,
        )["offset_mapping"]
        spans = [span for span in offsets if span[1] > span[0]]
        if len(spans) < target:
            raise RuntimeError(f"base is shorter than {target} tokens")
        window = range(max(1, target - 6), min(len(spans), target + 6) + 1)
        exact: list[str] = []
        for position in window:
            cut = spans[position - 1][1]
            candidate = prefixed[len(lead):cut]
            if _token_count(f"{lead}{candidate}") != target:
                continue
            exact.append(candidate)
            if candidate and boundary(candidate[-1]):
                return candidate, candidate[-1]
        if exact:
            # Token-level cuts from the whole-base offset map can drift from a
            # prefix tokenization; walk characters near the cut for a boundary
            # character that keeps the exact token count.
            start = len(exact[0])
            for delta in range(1, 200):
                for position in (start - delta, start + delta):
                    if 0 < position <= len(base):
                        candidate = base[:position]
                        if (_token_count(f"{lead}{candidate}") == target
                                and boundary(candidate[-1])):
                            return candidate, candidate[-1]
            return exact[0], exact[0][-1]
        raise RuntimeError(f"cannot build a {target}-token boundary case")

    _multi_byte = "漢字かな交じり文、境界の確認。 " * 80
    _whitespace = "alpha  beta  gamma  delta " * 160
    boundary_cases = [
        ("boundary-511-multibyte", *_exact_prefix(_multi_byte, 511, lambda ch: ord(ch) > 127), 511),
        ("boundary-513-multibyte", *_exact_prefix(_multi_byte, 513, lambda ch: ord(ch) > 127), 513),
        ("boundary-511-whitespace", *_exact_prefix(_whitespace, 511, str.isspace), 511),
        ("boundary-513-whitespace", *_exact_prefix(_whitespace, 513, str.isspace), 513),
    ]
    local_boundary = provider.embed([text for _, text, _, _ in boundary_cases],
                                    input_type="passage")
    st_boundary = [
        l2([float(x) for x in vec])
        for vec in reference.encode(
            [f"passage: {text}" for _, text, _, _ in boundary_cases],
            normalize_embeddings=False,
            batch_size=3,
        )
    ]
    boundary_rows = []
    for i, ((name, text, boundary_char, target), local_vec, st_vec) in enumerate(
        zip(boundary_cases, local_boundary, st_boundary)
    ):
        prefixed = f"passage: {text}"
        boundary_rows.append({
            "case": name,
            "boundary_char": repr(boundary_char),
            "tokens_built_for": target,
            "tokens_before_truncation": _token_count(prefixed),
            "tokens_local_after_truncation": len(provider._tokenizer.encode(prefixed).ids),
            "tokens_reference_after_truncation": len(reference.tokenizer(
                prefixed, truncation=True, max_length=reference.max_seq_length,
            )["input_ids"]),
            "cosine": round(cosine(local_vec, st_vec), 12),
        })
    boundary_cosines = [row["cosine"] for row in boundary_rows]

    summary["long_inputs"] = {
        "window_tokens": reference.max_seq_length,
        "cases": long_rows,
        "min_cosine": round(min(long_cosines), 12),
        "boundary_tail_cosine_local": round(cosine(local_long[2], local_long[3]), 12),
        "boundary_tail_cosine_reference": round(cosine(st_long[2], st_long[3]), 12),
    }

    summary["boundary_cases"] = {
        "window_tokens": reference.max_seq_length,
        "cases": boundary_rows,
        "min_cosine": round(min(boundary_cosines), 12),
    }

    min_cosine = min(min(doc_cos), min(query_cos), min(long_cosines), min(boundary_cosines))
    truncation_matches = all(
        row["tokens_local_after_truncation"] == row["tokens_reference_after_truncation"]
        and row["tokens_local_after_truncation"] == reference.max_seq_length
        for row in long_rows
    ) and all(
        row["tokens_local_after_truncation"] == row["tokens_reference_after_truncation"]
        and row["tokens_local_after_truncation"] == min(
            row["tokens_before_truncation"], reference.max_seq_length
        )
        for row in boundary_rows
    )
    checks = {
        "min_cosine_threshold": args.min_cosine,
        "min_cosine_observed": round(min_cosine, 12),
        "cosine_pass": min_cosine >= args.min_cosine,
        "long_inputs_pass": min(long_cosines) >= args.min_cosine,
        "boundary_pass": min(boundary_cosines) >= args.min_cosine,
        "truncation_token_counts_match": truncation_matches,
        "top1_divergences": divergences,
        "top1_pass": not divergences,
    }
    checks["passed"] = (
        checks["cosine_pass"] and checks["top1_pass"] and checks["truncation_token_counts_match"]
    )
    summary["checks"] = checks
    print(json.dumps(summary, indent=2))

    if not checks["passed"]:
        reasons = []
        if not checks["cosine_pass"]:
            reasons.append(
                f"lowest cosine {checks['min_cosine_observed']} < {args.min_cosine}"
            )
        if not checks["truncation_token_counts_match"]:
            reasons.append(
                "truncation length mismatch: "
                + ", ".join(
                    f"{row['case']} local={row['tokens_local_after_truncation']} "
                    f"reference={row['tokens_reference_after_truncation']}"
                    for row in long_rows
                    if row["tokens_local_after_truncation"]
                    != row["tokens_reference_after_truncation"]
                )
            )
        if not checks["top1_pass"]:
            reasons.append(
                f"{len(divergences)} top-1 divergence(s): "
                + ", ".join(
                    f"{d['query'][:40]!r} local={d['local_top1']} "
                    f"reference={d['reference_top1']}"
                    for d in divergences
                )
            )
        print("parity check FAILED: " + "; ".join(reasons), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
