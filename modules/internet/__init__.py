"""Internet Manager: authoritative external-information acquisition and research.

Public surface is the orchestrator plus the API router. Acquisition, planning
and storage are separate modules so each has one owner and can be tested alone.
"""

from modules.internet.acquire import AcquisitionError, ExtractedDocument, extract, fetch_resource
from modules.internet.orchestrator import CONTRACT, ResearchOrchestrator
from modules.internet.plan import QueryPlan, plan_queries
from modules.internet.store import InternetStore, canonical_url

__all__ = ["AcquisitionError", "CONTRACT", "ExtractedDocument", "InternetStore", "QueryPlan",
           "ResearchOrchestrator", "canonical_url", "extract", "fetch_resource", "plan_queries"]
