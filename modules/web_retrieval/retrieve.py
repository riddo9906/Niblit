"""Retrieval: ranked passage search with explainable, composable signals.

Four published methods are implemented and each can be switched off, so a
result can be attributed to a specific mechanism instead of a single opaque
score:

**BM25** (Robertson & Zaragoza, 2009, *The Probabilistic Relevance Framework*)
    Term saturation (``k1``) and length normalisation (``b``) over the
    positional inverted index.  ``df`` and chunk length come from the store, so
    the score is reproducible from the database alone.

**Positional proximity**
    Postings carry token positions, so a passage where the query terms appear
    adjacent outranks one where they are scattered.  This is the classic
    positional/proximity extension of the binary retrieval model.

**PageRank authority** (Page et al., 1998)
    Power iteration over the document link graph with damping ``d=0.85``,
    blended multiplicatively: ``score * (1 + alpha * normalised_rank)``.  A
    well-linked document gets a bounded boost, never a dominating one.

**Spreading activation query expansion** (Collins & Loftus, 1975, spreading
    activation in semantic memory; Crestani, 1997, for IR application)
    Seed documents are the top of the base ranking; activation flows from them
    to their terms with geometric decay by rank.  The strongest non-query terms
    join a second query pass at reduced weight.

**Reciprocal Rank Fusion** (Cormack, Clarke & Büttcher, 2009, SIGIR)
    Merges the base and expanded rankings without needing their scores to share
    a scale: ``Σ 1 / (k + rank)`` with ``k = 60``.

**Maximal Marginal Relevance** (Carbonell & Goldstein, 1998, SIGIR)
    Diversifies the final page: ``λ · relevance − (1 − λ) · max similarity``.
    Without it, five near-identical passages from one document fill the list.

Each of these is a documented, individually-testable algorithm; the value of
the module is that it composes them explicitly and reports which one produced
each hit.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from typing import Any, Sequence

from .store import Store
from .terms import analyse, query_terms, stem

#: Standard BM25 parameters (Robertson & Zaragoza report these as robust).
DEFAULT_K1 = 1.2
DEFAULT_B = 0.75

#: PageRank damping factor from the original paper.
DEFAULT_DAMPING = 0.85

#: Rank-fusion constant from Cormack et al. (2009).
RRF_K = 60


@dataclass
class Hit:
    """One retrieved passage with the signals that produced it."""

    chunk_id: int
    document_id: int
    url: str
    title: str
    heading: str
    text: str
    score: float
    signals: dict[str, float] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "chunk_id": self.chunk_id,
            "document_id": self.document_id,
            "url": self.url,
            "title": self.title,
            "heading": self.heading,
            "text": self.text,
            "score": round(self.score, 6),
            "signals": {key: round(value, 6) for key, value in self.signals.items()},
        }


def _cosine(left: dict[str, int], right: dict[str, int]) -> float:
    if not left or not right:
        return 0.0
    shared = set(left) & set(right)
    numerator = sum(left[term] * right[term] for term in shared)
    if not numerator:
        return 0.0
    left_norm = math.sqrt(sum(value * value for value in left.values()))
    right_norm = math.sqrt(sum(value * value for value in right.values()))
    return numerator / (left_norm * right_norm) if left_norm and right_norm else 0.0


class SearchEngine:
    """Query the index.  Stateless apart from the PageRank cache."""

    def __init__(
        self,
        store: Store,
        *,
        k1: float = DEFAULT_K1,
        b: float = DEFAULT_B,
        damping: float = DEFAULT_DAMPING,
        authority_weight: float = 0.3,
        proximity_weight: float = 0.25,
        expansion_terms: int = 3,
        expansion_decay: float = 0.6,
        expansion_weight: float = 0.5,
        mmr_lambda: float = 0.7,
    ) -> None:
        if k1 <= 0 or not 0.0 <= b <= 1.0:
            raise ValueError("k1 must be positive and b must be in [0, 1]")
        if not 0.0 <= damping < 1.0:
            raise ValueError("damping must be in [0, 1)")
        self.store = store
        self.k1 = k1
        self.b = b
        self.damping = damping
        self.authority_weight = authority_weight
        self.proximity_weight = proximity_weight
        self.expansion_terms = expansion_terms
        self.expansion_decay = expansion_decay
        self.expansion_weight = expansion_weight
        self.mmr_lambda = mmr_lambda
        self._pagerank: tuple[tuple[int, int], dict[int, float]] | None = None

    # -- primitives --------------------------------------------------------
    def bm25(self, terms: Sequence[str]) -> tuple[dict[int, float], dict[int, Any], dict[str, int]]:
        """Return ``(scores, chunk_rows, document_frequencies)`` for ``terms``."""
        statistics = self.store.corpus_statistics()
        chunks = max(1, statistics["chunks"])
        average_length = statistics["average_chunk_length"] or 1.0
        df = self.store.document_frequency(list(dict.fromkeys(terms)))
        postings = self.store.postings(list(dict.fromkeys(terms)))
        scores: dict[int, float] = {}
        rows: dict[int, Any] = {}
        for term, entries in postings.items():
            frequency = df.get(term, 0)
            if not frequency:
                continue
            idf = math.log(1.0 + (chunks - frequency + 0.5) / (frequency + 0.5))
            for entry in entries:
                chunk_id = int(entry["chunk_id"])
                tf = int(entry["tf"])
                length = int(entry["length"]) or 1
                denominator = tf + self.k1 * (1.0 - self.b + self.b * length / average_length)
                scores[chunk_id] = scores.get(chunk_id, 0.0) + idf * (tf * (self.k1 + 1.0)) / denominator
                rows.setdefault(chunk_id, entry)
        return scores, rows, df

    def proximity(self, terms: Sequence[str], rows: dict[int, Any]) -> dict[int, float]:
        """Fraction of adjacent query-term pairs that occur adjacent in a passage."""
        if len(terms) < 2 or not rows:
            return {}
        postings = self.store.postings(list(dict.fromkeys(terms)))
        positions: dict[int, dict[str, list[int]]] = {}
        for term, entries in postings.items():
            for entry in entries:
                chunk_id = int(entry["chunk_id"])
                if chunk_id not in rows:
                    continue
                positions.setdefault(chunk_id, {})[term] = json.loads(entry["positions"] or "[]")
        scores: dict[int, float] = {}
        ordered_pairs = list(zip(terms, terms[1:]))
        if not ordered_pairs:
            return {}
        for chunk_id, by_term in positions.items():
            matched = 0
            for left, right in ordered_pairs:
                left_positions = by_term.get(left, [])
                right_positions = set(by_term.get(right, []))
                if any(position + 1 in right_positions for position in left_positions):
                    matched += 1
            if matched:
                scores[chunk_id] = matched / len(ordered_pairs)
        return scores

    def pagerank(self, *, iterations: int = 40, tolerance: float = 1e-10) -> dict[int, float]:
        """PageRank over the resolved document graph, normalised to ``[0, 1]``."""
        ids = self.store.document_ids()
        edges = self.store.link_edges()
        signature = (len(ids), len(edges))
        if self._pagerank and self._pagerank[0] == signature:
            return self._pagerank[1]
        nodes = len(ids)
        if not nodes:
            return {}
        adjacency: dict[int, list[int]] = {document_id: [] for document_id in ids}
        for source, target in edges:
            if source in adjacency and target in adjacency and target != source:
                adjacency[source].append(target)
        rank = {document_id: 1.0 / nodes for document_id in ids}
        for _ in range(iterations):
            updated = {document_id: (1.0 - self.damping) / nodes for document_id in ids}
            dangling = 0.0
            for source, targets in adjacency.items():
                if not targets:
                    dangling += rank[source]
                    continue
                share = self.damping * rank[source] / len(targets)
                for target in targets:
                    updated[target] += share
            if dangling:
                bonus = self.damping * dangling / nodes
                for document_id in updated:
                    updated[document_id] += bonus
            delta = sum(abs(updated[key] - rank[key]) for key in rank)
            rank = updated
            if delta < tolerance:
                break
        peak = max(rank.values()) or 1.0
        normalised = {document_id: value / peak for document_id, value in rank.items()}
        self._pagerank = (signature, normalised)
        return normalised

    def expand(self, terms: Sequence[str], seeds: Sequence[int]) -> list[tuple[str, float]]:
        """Terms activated by the seed documents, strongest first."""
        if not seeds or self.expansion_terms <= 0:
            return []
        tables = self.store.document_terms(list(seeds))
        activation: dict[str, float] = {}
        for rank, document_id in enumerate(seeds):
            table = tables.get(document_id) or {}
            total = sum(table.values()) or 1
            decay = self.expansion_decay**rank
            for term, count in table.items():
                activation[term] = activation.get(term, 0.0) + decay * count / total
        ignored = set(terms) | {stem(term) for term in terms}
        ranked = sorted(
            ((term, value) for term, value in activation.items() if term not in ignored and len(term) > 2),
            key=lambda item: item[1],
            reverse=True,
        )
        if not ranked:
            return []
        cutoff = ranked[0][1] * 0.2
        return [(term, value) for term, value in ranked[: self.expansion_terms] if value >= cutoff]

    # -- the entry point ---------------------------------------------------
    def search(
        self,
        query: str,
        *,
        top_k: int = 8,
        expand: bool = True,
        diversify: bool = True,
        use_graph: bool = True,
    ) -> dict[str, Any]:
        """Run a query and return ranked passages with their signal breakdown."""
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query must be a non-empty string")
        if not 1 <= top_k <= 100:
            raise ValueError("top_k must be in [1, 100]")
        terms = query_terms(query)
        base, rows, df = self.bm25(terms)
        proximity = self.proximity(terms, rows)
        authority = self.pagerank() if use_graph else {}
        for chunk_id, score in base.items():
            bonus = 1.0 + self.proximity_weight * proximity.get(chunk_id, 0.0)
            document_id = int(rows[chunk_id]["document_id"])
            bonus *= 1.0 + self.authority_weight * authority.get(document_id, 0.0)
            base[chunk_id] = score * bonus
        base_ranking = sorted(base, key=lambda chunk_id: base[chunk_id], reverse=True)

        expanded: list[tuple[str, float]] = []
        fused: dict[int, float] = {chunk_id: 1.0 / (RRF_K + rank + 1) for rank, chunk_id in enumerate(base_ranking)}
        second_ranking: list[int] = []
        if expand and base_ranking:
            seed_documents: list[int] = []
            for chunk_id in base_ranking:
                document_id = int(rows[chunk_id]["document_id"])
                if document_id not in seed_documents:
                    seed_documents.append(document_id)
                if len(seed_documents) >= 10:
                    break
            expanded = self.expand(terms, seed_documents)
            if expanded:
                extra_scores, extra_rows, _ = self.bm25([term for term, _ in expanded])
                for chunk_id, score in extra_scores.items():
                    rows.setdefault(chunk_id, extra_rows[chunk_id])
                    base[chunk_id] = base.get(chunk_id, 0.0) + self.expansion_weight * score
                second_ranking = sorted(base, key=lambda chunk_id: base[chunk_id], reverse=True)
                for rank, chunk_id in enumerate(second_ranking):
                    fused[chunk_id] = fused.get(chunk_id, 0.0) + 1.0 / (RRF_K + rank + 1)

        candidates = sorted(fused, key=lambda chunk_id: fused[chunk_id], reverse=True)
        chosen = self._apply_mmr(candidates, rows, fused, top_k) if diversify else candidates[:top_k]

        hits: list[Hit] = []
        for chunk_id in chosen:
            row = rows[chunk_id]
            hits.append(
                Hit(
                    chunk_id=chunk_id,
                    document_id=int(row["document_id"]),
                    url=row["url"] if "url" in row.keys() else "",
                    title=row["title"] if "title" in row.keys() else "",
                    heading=row["heading"],
                    text=row["text"],
                    score=fused.get(chunk_id, base.get(chunk_id, 0.0)),
                    signals={
                        "bm25": base.get(chunk_id, 0.0),
                        "proximity": proximity.get(chunk_id, 0.0),
                        "authority": authority.get(int(row["document_id"]), 0.0),
                        "rrf": fused.get(chunk_id, 0.0),
                    },
                )
            )
        self._attach_document_metadata(hits)
        return {
            "query": query,
            "terms": terms,
            "expanded_terms": [term for term, _ in expanded],
            "method": {
                "bm25": {"k1": self.k1, "b": self.b},
                "proximity_weight": self.proximity_weight,
                "authority_weight": self.authority_weight if use_graph else 0.0,
                "fusion": "rrf" if second_ranking else "none",
                "rrf_k": RRF_K,
                "expansion": "spreading_activation" if expanded else "none",
                "diversification": f"mmr(lambda={self.mmr_lambda})" if diversify else "none",
            },
            "hits": [hit.as_dict() for hit in hits],
            "index": self.store.corpus_statistics(),
            "document_frequencies": df,
        }

    def _apply_mmr(
        self,
        candidates: Sequence[int],
        rows: dict[int, Any],
        scores: dict[int, float],
        top_k: int,
    ) -> list[int]:
        """Maximal Marginal Relevance over the candidate pool."""
        pool = list(candidates[: max(top_k * 4, top_k)])
        if not pool:
            return []
        vectors = {
            chunk_id: self._term_vector(f"{rows[chunk_id]['heading']} {rows[chunk_id]['text']}") for chunk_id in pool
        }
        peak = max(scores.get(chunk_id, 0.0) for chunk_id in pool) or 1.0
        selected: list[int] = [pool[0]]
        remaining = [chunk_id for chunk_id in pool[1:]]
        while remaining and len(selected) < top_k:
            best_id, best_value = None, -math.inf
            for chunk_id in remaining:
                similarity = max(_cosine(vectors[chunk_id], vectors[other]) for other in selected)
                value = self.mmr_lambda * (scores.get(chunk_id, 0.0) / peak) - (1.0 - self.mmr_lambda) * similarity
                if value > best_value:
                    best_id, best_value = chunk_id, value
            if best_id is None:
                break
            selected.append(best_id)
            remaining.remove(best_id)
        return selected

    @staticmethod
    def _term_vector(text: str) -> dict[str, int]:
        vector: dict[str, int] = {}
        for term in analyse(text):
            vector[term] = vector.get(term, 0) + 1
        return vector

    def _attach_document_metadata(self, hits: list[Hit]) -> None:
        """Fill URL/title from the store for postings rows that lack a join."""
        for hit in hits:
            if hit.url:
                continue
            row = self.store.chunk(hit.chunk_id)
            if row is not None:
                hit.url = row["url"]
                hit.title = row["title"]


def open_engine(path: str) -> SearchEngine:
    """Convenience constructor for the CLI and HTTP surface."""
    return SearchEngine(Store(path))


__all__ = ["Hit", "SearchEngine", "DEFAULT_B", "DEFAULT_DAMPING", "DEFAULT_K1", "RRF_K", "open_engine"]
