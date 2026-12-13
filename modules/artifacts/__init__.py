"""Desktop artifact generation, storage and download.

A generated artifact is a real file on this desktop, registered with an id,
size, checksum and expiry. Callers receive metadata plus a same-origin download
path; no artifact bytes, bearer token or credential is ever placed in a URL,
the browser state or a log line.
"""

from .store import ArtifactStore, ArtifactError, get_store
from .pdf_writer import render_pdf
from .cv import normalize_cv, cv_blocks

__all__ = [
    "ArtifactStore",
    "ArtifactError",
    "get_store",
    "render_pdf",
    "normalize_cv",
    "cv_blocks",
]
