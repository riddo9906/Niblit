"""Text analysis shared by indexing and retrieval.

Two decisions are made here and nowhere else:

**Tokenisation.** Unicode-aware word extraction with case folding, so
``Stop-Loss``, ``stop loss`` and ``STOP_LOSS`` produce the same terms.

**Stemming.** A light S-stemmer (plural/possessive removal only), not a full
Porter stemmer.  Reasons: it is reversible enough to keep the index readable
when a search is explained, it never merges semantically distinct words (Porter
merges ``university``/``universe``), and it is the documented behaviour of the
SMART retrieval system's ``S`` stemmer.  Failing to conflate ``strategies`` and
``strategy`` costs recall; over-stemming costs precision and produces
explanations that cannot be defended.

Reference: Salton, *The SMART Retrieval System* (1971); Harman, "How effective
is suffixing?" (SIGIR 1991).
"""

from __future__ import annotations

import re
import unicodedata

#: Words carrying no retrieval signal.  Kept small on purpose: an aggressive
#: stop list removes exactly the terms that make phrase queries work.
STOPWORDS: frozenset[str] = frozenset(
    """
    a an and are as at be been being but by can could did do does for from had has have
    he her here him his how i if in into is it its itself just me more most my no nor not
    of off on once only or other our out over own same she should so some such than that
    the their them then there these they this those through to too under until up very was
    we were what when where which while who whom why will with would you your
    """.split()
)

#: Hyphens and underscores separate words: ``stop-loss`` must retrieve the same
#: passages as ``stop loss``.  Apostrophes stay so possessives can be stemmed.
_WORD = re.compile(r"[0-9a-z][0-9a-z']*", re.UNICODE)
_MULTI_SPACE = re.compile(r"\s+")


def normalise(text: str) -> str:
    """Fold Unicode, unify whitespace and lowercase for analysis."""
    decomposed = unicodedata.normalize("NFKC", text)
    return _MULTI_SPACE.sub(" ", decomposed).strip()


def raw_terms(text: str) -> list[str]:
    """All word tokens in order, before stop-word removal."""
    return _WORD.findall(normalise(text).casefold())


def stem(term: str) -> str:
    """Apply the S-stemmer to one already-lowercased term."""
    if len(term) <= 3 or not term.isalpha():
        return term
    if term.endswith("'s") or term.endswith("\u2019s"):
        return term[:-2]
    if term.endswith("ies") and len(term) > 4:
        return term[:-3] + "y"
    if term.endswith(("sses", "shes", "ches", "xes", "zes")):
        return term[:-2]
    if term.endswith("s") and not term.endswith(("ss", "us", "is")):
        return term[:-1]
    return term


def analyse(text: str, *, keep_stopwords: bool = False) -> list[str]:
    """Index terms for a passage: normalised, optionally stop-filtered, stemmed."""
    terms = raw_terms(text)
    if not keep_stopwords:
        terms = [term for term in terms if term not in STOPWORDS]
    return [stem(term) for term in terms]


def query_terms(text: str) -> list[str]:
    """Terms for a query.

    Stop words are dropped for scoring, but an all-stop-word query still has to
    run, so the raw words are used when filtering would leave nothing.
    """
    terms = analyse(text)
    return terms or [stem(term) for term in raw_terms(text)]


def is_stopword(term: str) -> bool:
    return term in STOPWORDS


__all__ = ["STOPWORDS", "analyse", "is_stopword", "normalise", "query_terms", "raw_terms", "stem"]
