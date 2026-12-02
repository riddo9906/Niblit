# ADR 2026-11-28F — R21 four-pillar runtime integration and the Browser Workspace

- **Status:** accepted, implemented, partially runtime-verified (see *Verification*)
- **Date:** 2026-11-28
- **Supersedes:** nothing. **Amends:** the R20 internet/memory design and the
  Desktop third-tab placeholder.
- **Directive:** GOV-01 Unified Evolution Directive (register, rule 1–7). Every
  change below extends an existing layer; no parallel service, port, database or
  second acquisition stack was introduced.

## Context

R20 delivered governed research, memory intelligence and a desktop shell whose
third status-bar tab was a *Trading Status* link. Four gaps blocked the
"one operating environment" goal:

1. Acquisition used `urllib`, which resolves the host again inside the
   connection: a DNS-rebinding host could pass the policy check and then connect
   to a private address.
2. Embeddings had no identity contract, so a vector produced by one model could
   be compared with another model's vector, and a caller could silently receive
   lexical results labelled "semantic".
3. Cross-pillar behaviour (Core → Cloud embeddings, Core → Lean evaluation) had
   no way to be observed as one trace on a machine without a collector.
4. The desktop had no browser: the third tab was a navigation shortcut, which is
   tab theatre under GOV-01 rule 4.

## Decisions

### 1. Connection-bound acquisition (`modules/internet/transport.py`)

Resolve once, validate **every** A/AAAA answer against the public-address policy,
then open a socket to a validated literal IP while keeping the hostname for
`Host`/SNI and certificate verification. Redirects and retries re-run the whole
prepare step, so a hop cannot downgrade to a private destination. Each hop
records `connected_address` and any `security_events`, and the existing
`governed_research._url_allowed` host policy is retained rather than duplicated.

Rejected: a second SSRF layer beside `urllib` (two policies drift), and a proxy
(operational dependency with no verification story here).

### 2. Embedding identity contract (`modules/internet/embeddings.py`, `contracts/niblit.embedding-1.schema.json`)

A vector is only usable together with `model_id`, `model_version`,
`weights_sha256`, `dimensions`, normalisation, preprocessing version, distance
metric, runtime and readiness. Core validates the Cloud response and refuses a
batch whose identity or shape disagrees with the advertised model. Retrieval
records `requested_mode`, `executed_mode` and `degraded`; a semantic request that
cannot embed runs lexical **and says so**, it never silently substitutes.

Vectors are keyed by `(passage_id, model_id, weights_sha256)`, so a model change
adds a new index instead of comparing incomparable vectors.

### 3. Labelled-only retrieval metrics (`Lean: evaluation/retrieval.py`)

Coverage, duplicate rate and source diversity are computed without ground truth.
Precision@k, recall@k, MRR, nDCG, ranking stability, latency, evidence and
contradiction quality are computed **only** when the caller supplies relevance
labels, and the response records dataset id, dataset digest, label version and
algorithm versions. Unlabelled runs report `coverage.unlabelled/2` and state why
the labelled metrics are absent.

### 4. Trace capture without a collector (`telemetry.py`, `observability_api.py`)

An OTLP-compatible JSONL span exporter writes one file per pillar; Core exposes
`/telemetry/status`, `/telemetry/traces` and `/telemetry/traces/{id}` and joins
spans from every configured pillar file. Trace ids are normalised from the
`0x…` form OTel JSON uses, so a Core record and its exported spans match.
A pillar appears in a trace only if it actually emitted spans.

### 5. Browser Workspace replaces the third status-bar tab

`TRADING STATUS` → `BROWSER WORKSPACE`, with trading untouched at `/trading`
under Operations and a separate *Browser panel* entry that opens
`/browser?panel=1`. The existing context-panel toggle is preserved.

Rendering is a real WebView2 child view per tab, created and positioned by Rust
(`src-tauri/src/lib.rs`) under a React placeholder whose bounds are measured and
pushed on resize. Tabs, address bar, back/forward/reload/stop, zoom, popups →
Niblit tab, and page inspection are host capabilities, not iframes. A sandboxed
iframe is used **only** when the UI runs outside the packaged desktop, and the
banner says so.

**Inspection is host-initiated.** The first implementation had the page POST its
own DOM snapshot to a custom scheme; on an `https` page that request is blocked
as mixed content, so inspection silently never arrived. It was replaced by
`CoreWebView2.ExecuteScript` through `with_webview`: the host asks, the page
returns a bounded JSON string, and the host attaches the tab id and request id
itself. This is strictly better than the page-push bridge — remote content can
no longer send anything to the host, and no Tauri capability is granted to
`browser-*` webviews (the `default` capability is scoped to the `main` webview).

Orphan views from a whole-page reload are closed by `browser_close_all`, called
on mount and on `pagehide`.

### 6. Memory contradictions and user-selected evidence

Same identity + different value + disjoint sources and different research ⇒ a new
record plus a `contradicts` relation and an explicit contradiction row; the same
source ⇒ version/supersede. A browser selection becomes memory only after a
reviewed proposal (`user_supplied`, quote digest verified at admission), never
as a validated claim.

## Consequences

- Acquisition failures are explicit: a refused destination produces a source row
  with `failed:blocked_destination` and the policy reason, not a silent drop.
- Semantic retrieval adds a Cloud round-trip during indexing; Cloud absence is
  reported through `capabilities.cloud` and `degraded`/`executed_mode`.
- Browser inspection depends on Windows WebView2 COM; the non-Windows build
  returns a clear error instead of pretending to inspect.
- Pages that refuse framing are irrelevant to the packaged renderer, and the
  development-preview banner states the iframe limitation.

## Verification (2026-11-28)

| Area | Evidence |
| --- | --- |
| Core unit/contract tests | 50 passed (`test_internet_r21.py`, `test_browser_r21.py`, `test_internet_r20.py`, `test_memory_intel_r20.py`) |
| Lean tests | 11 passed (`test_retrieval_metrics.py`, `test_retrieval_r21.py`) |
| Cloud embedding identity | `GET /v1/embeddings/model` and a real embed: 384 dims, weights SHA-256 `9987b1c1…`, 15.4 s first load |
| Hybrid research (Core→Cloud) | `research-cb363e93c1fe410b` — status `completed`, 57 passages, 2 claims, 2/2 citations resolved; trace `8ab030688f21ed352b3adb58d23eed0c` has 15 spans over `core` and `cloud`, including `cloud.embedding.generate` (Lean is absent because no relevance labels were supplied) |
| Security refusals | `r21-evidence/demo-security.log`: metadata IP, loopback, RFC1918 and `file:` each `failed:blocked_destination` with the policy reason |
| Packaged desktop | `niblit-ui.exe` (debug build) driven over CDP: real child WebView2 rendering `Steel - Wikipedia`, address-bar navigation to `Stainless_steel`, host-initiated inspection (201), Canvas-free screenshot of the child page |
| Desktop panel | Research probe (50 passages, trace), memory proposal → review → admission (`memory-283d5ecb86f843bf` v1 `user_supplied`) |
| Build | `npm run build` and `cargo build` clean (no warnings after cleanup) |

## Known limits

- Cloud has no chat/GGUF weights on this machine (`/health` 503): synthesis stays
  `extractive.evidence_only` and "Ask Niblit" reports the real unavailability.
- The desktop was verified from a debug build; no installer was produced.
- Browser page inspection is Windows-only by design.
- A whole-page reload can leave the child views visible for the moment before
  the next mount runs `browser_close_all`.
