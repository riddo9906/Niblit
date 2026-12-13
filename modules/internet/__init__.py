"""Internet Manager: authoritative external-information acquisition and research.

Public surface is the orchestrator plus the API router. Acquisition, planning
and storage are separate modules so each has one owner and can be tested alone.
"""

from modules.internet.acquire import AcquisitionError, ExtractedDocument, extract, fetch_resource
from modules.internet.orchestrator import CONTRACT, ResearchOrchestrator
from modules.internet.plan import QueryPlan, plan_queries
from modules.internet.store import InternetStore, canonical_url

__all__ = ["AcquisitionError", "CONTRACT", "ExtractedDocument", "InternetStore", "QueryPlan",
           "ResearchOrchestrator", "canonical_url", "extract", "fetch_resource", "plan_queries", "_cloud_base_url"]


def _cloud_base_url(base_url: str | None = None) -> str:
    """Resolve the cloud base URL with consistent fallback across all consumers.

    Priority:
    1. Explicit ``base_url`` argument
    2. ``NIBLIT_CLOUD_URL`` environment variable
    3. ``NIBLIT_CLOUD_SERVER_PRIMARY_PORT`` defaulting to ``8791``

    This single source of truth replaces duplicated inline defaults in
    :class:`CloudClient` (:mod:`~modules.internet.orchestrator`), :class:`EmbeddingClient`
    (:mod:`~modules.internet.embeddings`), and :class:`NiblitCloudBrain`
    (:mod:`~niblit_brain.py`).
    """
    import os

    if base_url:
        return base_url.rstrip("/")
    return (os.environ.get("NIBLIT_CLOUD_URL")
            or f"http://127.0.0.1:{os.environ.get('NIBLIT_CLOUD_SERVER_PRIMARY_PORT', '8791')}"
            ).rstrip("/")