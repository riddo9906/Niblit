"""Stage 1 keyless knowledge acquisition for the Autonomous Learning Engine.

One adapter per approved provider, one record contract with full provenance,
and one pipeline that stores into Niblit's own memory (pinned E5 embedding,
SQLite ledger, Qdrant, sparse keyword index) and retrieves by meaning and words.
"""
from .contracts import APPROVED_PROVIDERS, CONTRACT, PROVENANCE_FIELDS, KnowledgeRecord, build_record
from .pipeline import ingest_topic, research_topic, retrieve_passages
from .registry import acquire, approved_providers
from .retrieval import KnowledgeRetriever
from .sparse import SparseKeywordIndex
from .store import KnowledgeStore

__all__ = [
    "APPROVED_PROVIDERS", "CONTRACT", "PROVENANCE_FIELDS", "KnowledgeRecord",
    "KnowledgeRetriever", "KnowledgeStore", "SparseKeywordIndex", "acquire",
    "approved_providers", "build_record", "ingest_topic", "research_topic",
    "retrieve_passages",
]
