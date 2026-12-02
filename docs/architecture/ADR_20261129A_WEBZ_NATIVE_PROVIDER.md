# ADR 20261129A — Webz.io as an explicitly governed Internet provider

**Status:** Implemented in source; offline contract tests pass. Live provider verification is pending operator authorization and a configured token.

## Context

Niblit's D: Core Internet Manager already owns query planning, provider discovery,
safe acquisition, document and passage persistence, evidence assessment, citation
validation, retrieval indexing and research lifecycle. A separate market-news
memory pipeline would duplicate storage and weaken provenance.

Webz.io is a paid News API. Its documented pagination cursor is relative to the
provider API origin, bearer authentication is sent in an HTTP header, and each
page consumes a credit. It must not be silently called during ordinary research.

## Decisions

1. **One native owner:** Webz is an adapter under `modules/internet`, not a
   second market-intelligence or memory ingestion subsystem.
2. **Explicit selection:** `webz.io` is absent from the default provider
   registry. A research request must include it in `provider_ids`.
3. **Hard per-research budget:** explicit selection requires
   `budget.webz_credits` from 1 through 20. Each attempted API page consumes
   one local budget unit; attempts are counted before transport so a lost
   response cannot cause an unbounded retry/spend.
4. **Credential boundary:** `WEBZ_API_TOKEN` is read from the process
   environment and sent only as a Bearer header to the official HTTPS origin.
   It is never placed in the URL or returned in capability/status data.
5. **Cursor boundary:** absolute, scheme-relative, cross-origin, non-HTTPS or
   non-News-endpoint cursors are rejected before another authenticated request.
   Redirects are not followed; proxy environment variables are not trusted.
6. **Evidence preservation:** the provider's article body is passed into the
   existing Internet acquisition/extraction and passage pipeline. Provider
   article identity, timestamps, trust and syndication metadata are retained in
   the source record. The stored document hash describes the ingested body.
7. **Memory promotion remains governed:** research produces source-backed
   claims and citations. The existing `POST /memory/ingest/research/{id}`
   workflow remains the explicit promotion boundary; Webz articles are not
   automatically asserted as durable facts.
8. **No trade authority:** provider sentiment, tickers, trust and syndication
   metadata are evidence attributes only. They do not authorize strategies,
   orders, position sizing or broker actions.

## Implementation surface

- `modules/internet/webz.py`: configuration, provider adapter, cursor
  validation, request accounting, response bounds and normalized SearchHits.
- `modules/internet/plan.py`: opt-in registry construction.
- `modules/internet/api.py`: provider selection and credit-budget validation.
- `modules/internet/orchestrator.py`: request-scoped provider resolution,
  article-body acquisition and provenance persistence.
- `tests/test_internet_webz.py`: cursor, token placement, credit accounting,
  default exclusion and native-store integration tests.

## Verification

Offline tests use fake transport and a temporary SQLite store. No live Webz API
call was made and no provider credits were spent. The combined R20, R21 and
Webz-focused test run passed **35 tests** on 2026-11-29.

## Known limitations and next decisions

- Live authentication, provider schema drift and real article coverage remain
  unverified until an operator authorizes a small-budget request.
- Provider trust and syndication metadata are preserved but are not yet used by
  Market Reasoning to discount copied stories or calculate independent-source
  support. That requires a separately tested evidence aggregation policy.
- The current provider caps each page response at 5 MB and the article body at
  100,000 characters. Truncation is marked in provider metadata.
- The provider is intentionally not auto-selected by agent planning. A future
  capability policy should require the requesting agent to declare the provider
  and credit budget in its execution plan, with audit events and user-visible
  spend estimates.

## References

- Webz.io official News API authentication and endpoint documentation.
- Webz.io official pagination documentation.
- RFC 9110 — HTTP Semantics.
- RFC 6750 — The OAuth 2.0 Authorization Framework: Bearer Token Usage.
- OWASP Server-Side Request Forgery Prevention Cheat Sheet.
- Existing Niblit R20 Internet and Memory architecture ADR.
