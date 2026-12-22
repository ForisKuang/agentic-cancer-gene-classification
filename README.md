# Agentic Cancer Gene Classification

M0 annotation engine for candidate cancer genes and gene fusions. The pipeline accepts either singleton gene symbols or fusions, resolves HGNC symbols, retrieves PubMed literature, and asks an LLM to produce structured cancer-gene annotations with verified PMID citations.

> **Calling ACGC from a script?** See the [API user guide](docs/api.md) for
> getting an API key, querying genes, and reading the results.

## Setup

Requires Python 3.12 or newer.

```bash
python3.12 -m venv .venv
. .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
```

Optional services:

- `ONCOKB_API_TOKEN`: enables OncoKB membership lookups.
- `NCBI_API_KEY`: raises NCBI E-utilities rate limits.

Citation precision knobs:

- `MAX_PAPERS_FOR_SYNTHESIS`: selected PubMed records passed to synthesis.
- `MAX_CITATIONS_PER_ANNOTATION`: verified PMIDs retained in final output.

Default model stack:

- Full synthesis first calls `SYNTHESIS_FAST_MODEL`
  (`claude-haiku-4-5-20251001` by default) and escalates to
  `SYNTHESIS_MODEL` (`claude-opus-4-7` by default) when quality gates fail.
- Core synthesis uses the same fast-first path, capped by
  `CORE_SYNTHESIS_MAX_TOKENS`, `CORE_SYNTHESIS_ABSTRACT_CHARS`, and
  `CORE_SYNTHESIS_MAX_PAPERS`.
- Paper selection uses `SELECTION_MODEL` (`claude-haiku-4-5-20251001` by
  default) when the retrieved corpus is small enough for the selection pass.
- Tier 2 agentic PubMed query planning uses `RETRIEVAL_MODEL`
  (`claude-haiku-4-5-20251001` by default), decoupled from `SYNTHESIS_MODEL` —
  deciding what to search for doesn't need a frontier-tier model, and this loop
  can run several tool turns per gene. Its system prompt is also marked for
  prompt caching, since it's static and reused across every Tier 2 gene and turn.

Latency knobs:

- `ANNOTATION_GENE_CONCURRENCY`: number of genes annotated concurrently.
- `LLM_CONCURRENCY`: maximum concurrent LLM calls across retrieval, selection,
  and synthesis.
- `SYNTHESIS_MODEL_ESCALATION`: when true, use `SYNTHESIS_FAST_MODEL` first and
  call `SYNTHESIS_MODEL` only when the fast pass is missing core fields,
  under-cited, low-support, or sourced from Tier 2 retrieval.
- `CORE_SYNTHESIS_MAX_TOKENS`, `CORE_SYNTHESIS_ABSTRACT_CHARS`, and
  `CORE_SYNTHESIS_MAX_PAPERS`: keep core-mode synthesis compact so the first
  response focuses on cancer association, rationale, summary, and citations.
- `CORE_SYNTHESIS_ESCALATION_MIN_SUPPORT_SCORE` and
  `CORE_SYNTHESIS_ESCALATION_TIER2`: let core mode avoid deep-model escalation
  for complete fast-pass answers while full mode keeps stricter escalation.
- `PUBMED_STAGED_RETRIEVAL`: when true, Tier 1 PubMed retrieval stops after
  enough abstracts are found for synthesis instead of running every query family.
- `SELECTION_LLM_THRESHOLD`: only use the selection LLM when the retrieved
  corpus is at or below this size; larger corpora use deterministic ranking.

Not a config knob, but relevant to latency: all NCBI E-utilities calls share one
pooled `httpx.AsyncClient` (`_get_ncbi_client()` in `src/pipeline/literature.py`)
instead of opening a fresh client per call, so keep-alive connections amortize
the TCP+TLS handshake instead of paying it on every request. Request pacing to
NCBI is enforced by a token-bucket rate limiter (`_get_ncbi_rate_limiter()`,
3 requests/second without `NCBI_API_KEY`, 10/second with one, matching NCBI's
documented E-utilities limits) rather than a flat per-call sleep — bursts up to
the limit go through immediately instead of every call paying a fixed tax.
Similarly, when Claude's Tier 2 agentic retrieval emits several `search_pubmed`
calls in one turn, they're dispatched concurrently rather than awaited one at a
time.

## Authentication and access

`ALLOWED_EMAIL_DOMAINS` restricts access by domain, and `ALLOWED_EMAILS`, when
set, further restricts access to listed emails in those domains. To admit
individual external collaborators regardless of either restriction, set
`ADDITIONAL_ALLOWED_EMAILS` to a comma-separated list such as
`collaborator@example.com`. It is empty by default; matching is case-insensitive.
These external users must sign in with Google (or dev login for local testing).
Existing API keys do not record the creating provider; key creation requires an
authenticated session, and key use rechecks the owner against the current lists.
A previously issued key remains usable if its owner is later added to the
override, regardless of which provider created that key.

Admins can also manage external access without a redeploy: the **External
access** section of `/admin/users` (API: `/v1/admin/external-access`, admin
browser sessions only; API keys get 403) adds an address with a required reason
and an optional expiry date (at most 5 years ahead), and revokes it.
Every grant and revocation records the acting admin and is kept as history.
Grants need `USER_STORE_BACKEND=mysql` (table `external_access_grants`) and
follow the same rules as `ADDITIONAL_ALLOWED_EMAILS`: Google (or dev) sign-in
only, SAML/Keycloak refused. Addresses already admitted by
`ALLOWED_EMAIL_DOMAINS` / `ALLOWED_EMAILS` are rejected, since they need no
grant. The effective list is `ADDITIONAL_ALLOWED_EMAILS` plus active grants;
the environment variable remains supported as a bootstrap/fallback (it can't be
edited from the UI). A revocation or expiry also ends the address's existing
sessions and API keys: immediately in the server process that made the change,
and within 30 seconds in any other (each process caches the active grants for
up to 30 seconds). Only Google, dev and API-key requests whose access depends on
a grant read them (never domain users or SAML/Keycloak sign-ins). One read runs
at a time per server process, in the background, over its own short-lived MySQL
connection (never one from the shared pool; with MySQL TLS on, via `DB_URL`'s
`sslMode` or `MYSQL_SSL_CA`, it is TLS-only, like the pool's). Requests wait for it at most
`EXTERNAL_GRANTS_REFRESH_TIMEOUT_SECONDS` (default 2); the read itself is
cancelled after `EXTERNAL_GRANTS_READ_TIMEOUT_SECONDS` (default 10, also its
MySQL `MAX_EXECUTION_TIME`), and app shutdown cancels it. No new read starts
until 5 seconds after a failure or timeout. Until a read succeeds, grants are not
honored (fail closed, with a warning logged) while `ADDITIONAL_ALLOWED_EMAILS`
and normal domain users are unaffected.

## Third-Party API Keys (used by ACGC)

These are keys for outside services that ACGC itself calls. To get a key for
calling ACGC from your own scripts, see
[ACGC API Keys (for scripts)](#acgc-api-keys-for-scripts) or the
[API user guide](docs/api.md).

Copy `.env.example` to `.env` and add only the keys you need for the mode you are
running.

- `ANTHROPIC_SDK_PROVIDER`: optional SDK transport. Use `anthropic` for the
  direct Anthropic API or `bedrock` for AWS Bedrock. Defaults to `anthropic`.
- `ANTHROPIC_API_KEY`: required when `ANTHROPIC_SDK_PROVIDER=anthropic`,
  including benchmark judge scoring. Create a Claude Console account, then
  generate a key from API Keys:
  https://platform.claude.com/settings/keys.
- `BEDROCK_AWS_DEFAULT_REGION`, `BEDROCK_AWS_ACCESS_KEY_ID`,
  `BEDROCK_AWS_SECRET_ACCESS_KEY`, `BEDROCK_AWS_SESSION_TOKEN`: used when
  `ANTHROPIC_SDK_PROVIDER=bedrock`. These mirror the LibreChat Bedrock env
  names. If explicit keys are omitted, the AWS credential chain/profile is used.
- `AWS_PROFILE` or `BEDROCK_AWS_PROFILE`: optional AWS profile for Bedrock.
- `BEDROCK_SYNTHESIS_MODEL`, `BEDROCK_SELECTION_MODEL`, and
  `BEDROCK_RETRIEVAL_MODEL`: optional Bedrock model IDs for ACGC's synthesis,
  selection, and Tier 2 retrieval-planning calls. Use these when the normal
  `SYNTHESIS_MODEL` / `SELECTION_MODEL` / `RETRIEVAL_MODEL` values are direct
  Anthropic model names.
- `BEDROCK_SYNTHESIS_FAST_MODEL`: optional Bedrock model ID for the lightweight
  synthesis pass when `SYNTHESIS_MODEL_ESCALATION=true`.
- `ONCOKB_API_TOKEN`: optional, but recommended for OncoKB membership lookups.
  OncoKB requires an account and data-access approval/license. After approval,
  the token is available in account settings:
  https://www.oncokb.org/account/settings. OncoKB API documentation:
  https://api.oncokb.org/oncokb-website/api.
- `NCBI_API_KEY`: optional. PubMed E-utilities work without it, but NCBI raises
  the limit from 3 requests/second to 10 requests/second when a key is supplied.
  Sign in to NCBI, open account settings, and create a key under API Key
  Management:
  https://support.nlm.nih.gov/kbArticle/?pn=KA-05317.

Do not commit `.env` or paste real keys into tracked files.

### Optional feature flags

| Setting | Default | Description |
| --- | --- | --- |
| `OPENEVIDENCE_ENABLED` | `false` | Shows an on-demand, non-blocking OpenEvidence guideline/trial evidence card per gene (`GET /v1/genes/{gene}/openevidence`); never part of core annotation or synthesis. |
| `PMID_DISTILLATION_ENABLED` | `false` | Distills retrieved abstracts in the background into the permanent MySQL `pmid_evidence` cache for reuse by later synthesis runs. |
| `FEEDBACK_ISSUE_CREATION_ENABLED` | `true` | Drafts and files curator feedback as GitHub issues; when `false`, feedback is still stored but no issue is drafted or created. |

Turning on OpenEvidence also needs these (see `.env.example`):

| Setting | Default | Description |
| --- | --- | --- |
| `OPENEVIDENCE_API_KEY` | _(empty)_ | Required for live calls; org-provisioned access (see https://github.com/oncokb/oe-api-exp). Cached results are served without it. |
| `OPENEVIDENCE_BASE_URL` | `https://api.openevidence.com` | API base URL. |
| `OPENEVIDENCE_MODEL` | `osler` | OpenEvidence model name; also part of the cache key. |
| `OPENEVIDENCE_TIMEOUT_SECONDS` | `60` | Per-read (inactivity) timeout on the upstream call. A timeout is not retried: the lookup answers `status: "failed"`, and the card shows a short failed note. It also floors the sidecar's overall lookup budget (see `OPENEVIDENCE_SIDECAR_LOOKUP_TIMEOUT_SECONDS`). |
| `OPENEVIDENCE_CACHE_TTL_SECONDS` | `604800` | Redis TTL for cached analyses (one week). |
| `OPENEVIDENCE_SIDECAR_CONCURRENCY` | `3` | Max concurrent live OpenEvidence calls across all sidecar requests. |
| `OPENEVIDENCE_SIDECAR_PENDING_WAIT_SECONDS` | `2` | On a cache miss the lookup runs in the background; the request waits this long before answering `status: "pending"` with `Retry-After` and the card polls. Pending is HTTP 202 for clients that send `X-OpenEvidence-Poll: 1` (the current UI) and HTTP 503 for clients that don't (old cached UIs, which then retry instead of hiding the card for good). |
| `OPENEVIDENCE_SIDECAR_RETRY_AFTER_SECONDS` | `10` | Poll hint (`retry_after_seconds` / `Retry-After`) sent with a pending answer. |
| `OPENEVIDENCE_SIDECAR_INFLIGHT_TTL_SECONDS` | `600` | TTL of the Redis in-flight lease (heartbeat-renewed) that dedupes a lookup across workers/pods; bounds how long a pod that died mid-call can block a key. Dedupe is exact per worker and best-effort across pods: duplicates are possible during a Redis outage (logged as a warning) or after a lost lease. |
| `OPENEVIDENCE_SIDECAR_FAILED_TTL_SECONDS` | `300` | How long a failed lookup answers `status: "failed"` instead of re-calling the paid API. Failures are never cached. |
| `OPENEVIDENCE_SIDECAR_LOOKUP_TIMEOUT_SECONDS` | `900` | Overall budget for one background lookup, excluding queue time. It is never applied below `OPENEVIDENCE_TIMEOUT_SECONDS` × 1.25 (that setting is only a per-read inactivity timeout), and if both settings would make it ≤ 0 it falls back to 900s with a warning. Invariant: queue time behind `OPENEVIDENCE_SIDECAR_CONCURRENCY` + this budget must stay under the UI's polling deadline (1200s, `OPENEVIDENCE_POLL.totalCapMs` in `app.js`); otherwise the card shows its timeout note while the lookup still finishes and fills the cache. |
| `OPENEVIDENCE_WARMUP_CONCURRENCY` | `5` | Concurrency for the offline `benchmarks/warm_openevidence_cache.py` warmup. |

## ACGC API Keys (for scripts)

> For a step-by-step guide aimed at script writers, see the
> [API user guide](docs/api.md). This section covers the same feature in more
> operational detail.

When `AUTH_ENABLED=true`, scripts can call the `/v1/*` API with a personal
ACGC API key instead of a browser session. (The [Third-Party API Keys](#third-party-api-keys-used-by-acgc) section is about
*third-party* keys ACGC itself uses; this one is about keys for calling ACGC.)

- Keys look like `acgc_<43 random characters>` and are sent as
  `Authorization: Bearer acgc_...`. Every endpoint protected by sign-in accepts
  them and acts as the key's owner.
- Key management (create, list, revoke) is **browser-session only**: each user
  manages their own keys, and a request authenticated with an API key gets
  `403` on every `/v1/api-keys` endpoint, so a leaked key can't mint, list, or
  revoke keys.
- The plaintext key is shown **once**, in the create response. ACGC stores only
  its SHA-256 hash (and looks keys up by that hash); keys are identified in
  listings and logs by their non-secret `id` and `name`. A lost key cannot be
  recovered — revoke it and create a new one.
- A key stops working when it is revoked, when it expires (optional
  `expires_in_days`, max `API_KEY_MAX_EXPIRES_IN_DAYS`), or when its owner
  no longer passes the email access rules above.
- Each key is limited to `API_KEY_RATE_LIMIT_PER_MINUTE` requests per minute
  (default 60, shared across workers via Redis; per-process in-memory fallback
  if Redis is unreachable). Over the limit you get `429` with `Retry-After`.
- Admins (signed in via browser session) can list everyone's keys with
  `GET /v1/api-keys?all=true` and revoke any key.

**Get a key from the API keys page:** sign in, then click **API keys** under
your name in the sidebar (or go to `/api-keys`, e.g.
`https://acgc.oncokb.org/api-keys`). There you can create a key (name +
expiry, default 90 days, capped at `API_KEY_MAX_EXPIRES_IN_DAYS`), copy it
from the one-time dialog, see your keys' status and last use, and revoke them.
Admins see every user's keys with their owners. The page also shows a ready
`curl` example for `/v1/genes/query`.

Fallback without the page — create a key from the browser devtools console on
the ACGC page (uses your session cookie):

```js
await (await fetch("/v1/api-keys", {
  method: "POST",
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify({ name: "nightly triage script", expires_in_days: 90 }),
})).json()   // -> { id, name, key: "acgc_...", ... }  copy `key` now
```

or with curl, passing your session cookie (`agcg_session`, from devtools →
Application → Cookies):

```bash
curl -s -X POST https://acgc.oncokb.org/v1/api-keys \
  -H "Cookie: agcg_session=$ACGC_SESSION" \
  -H "Content-Type: application/json" \
  -d '{"name": "nightly triage script", "expires_in_days": 90}'
```

Then use it from scripts (keep it in an env var or secret store, never in git):

```bash
export ACGC_API_KEY=acgc_...

curl -s -X POST https://acgc.oncokb.org/v1/annotate \
  -H "Authorization: Bearer $ACGC_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"fusions": ["EML4::ALK"]}'
```

That annotates the genes and leaves `fusion_evidence` empty by default. Add
`"include_fusion_evidence": true` to retrieve exact-pair evidence inline
before saving and returning the run. Alternatively, start a fusion-evidence job, passing
the annotation run's `run_id` so ACGC best-effort attaches the evidence to
that run, then poll its `status_url`.

```bash
curl -s -X POST https://acgc.oncokb.org/v1/fusion-evidence/jobs \
  -H "Authorization: Bearer $ACGC_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"fusions": [{"fusion": "EML4::ALK", "tumor_type": "LUAD"}], "run_id": "<run_id>"}'
```

See the [API user guide](docs/api.md) for the full annotate and
fusion-evidence workflow, batch jobs, and known limitations.

List (secrets are never returned) and revoke keys on the API keys page, or
with your session (not the key itself):

```bash
curl -s https://acgc.oncokb.org/v1/api-keys -H "Cookie: agcg_session=$ACGC_SESSION"
curl -s -X DELETE https://acgc.oncokb.org/v1/api-keys/<key-id> \
  -H "Cookie: agcg_session=$ACGC_SESSION"
```

API-key requests are attributed to the owner in Datadog (`usr.id` = owner
email); spans and application log lines also carry `acgc.auth_method`
(`api_key` / `session`) and `acgc.api_key_id`.

## Run With Anthropic SDK

For the direct Anthropic API, set `ANTHROPIC_API_KEY` in `.env`:

```bash
ANTHROPIC_SDK_PROVIDER=anthropic
ANTHROPIC_API_KEY=sk-ant-...
```

For AWS Bedrock, use the same `BEDROCK_AWS_*` env family as the LibreChat
deployment. This talks to Bedrock through the AWS credential chain (no static
API key) — locally, that means a SAML-federated session via `saml2aws login`
(or your org's equivalent), which writes temporary credentials to
`~/.aws/credentials` under a named profile. Point `AWS_PROFILE` /
`BEDROCK_AWS_PROFILE` at that same profile name:

```bash
ANTHROPIC_SDK_PROVIDER=bedrock
BEDROCK_AWS_DEFAULT_REGION=us-east-1
AWS_PROFILE=490004633549-SA
BEDROCK_SYNTHESIS_MODEL=us.anthropic.claude-sonnet-4-5-20250929-v1:0
BEDROCK_SYNTHESIS_FAST_MODEL=us.anthropic.claude-haiku-4-5-20251001-v1:0
BEDROCK_SELECTION_MODEL=us.anthropic.claude-haiku-4-5-20251001-v1:0
```

Model IDs use the `us.` cross-region inference profile prefix — the bare
`anthropic.<model>-v1:0` form is rejected by Bedrock for these models with
"on-demand throughput isn't supported".

Then run the CLI:

```bash
python -m src.cli \
  --fusions "ALK" \
  --output results.json \
  --output-csv results.csv
```

To prioritize the latency-sensitive fields (`cancer_associated`, rationale,
gene summary, citations, and evidence support), run in core mode:

```bash
python -m src.cli \
  --fusions "TP53::BRAF" \
  --mode core \
  --output results.json
```

To test multiple genes or fusions in one run, pass each input after `--fusions`:

```bash
python -m src.cli \
  --fusions "ALK" "TP53::BRAF" "ETV6::NTRK3" "BCR::ABL1" \
  --output results.json \
  --output-csv results.csv
```

For larger batches, put one gene or fusion per line in a text file:

```text
ALK
TP53::BRAF
ETV6::NTRK3
BCR::ABL1
```

Then run:

```bash
python -m src.cli \
  --input inputs.txt \
  --output results.json \
  --output-csv results.csv
```

Or run the API. To annotate one gene and return the same JSON payload used by a
result card:

```bash
uvicorn src.main:app --host 0.0.0.0 --port 8000
curl -X POST http://127.0.0.1:8000/v1/annotate/gene \
  -H "Content-Type: application/json" \
  -d '{"gene":"ALK","tumor_type":"LUAD"}'
```

The response is one `GeneAnnotation` object with fields such as `gene`,
`fusions`, `in_oncokb`, `cancer_associated`,
`cancer_association_rationale`, `cancer_type_prevalence`, `gene_class`,
`signaling_pathways`, `gene_summary`, `citations`, `supporting_quotes`,
`retrieval_count`, `retrieved_pmids`, `evidence_support_score`, and cache
metadata, plus the saved run's `run_id` and a `view_url` that opens it in the
UI. For a slim, rationale-only response, see [Gene query API](#gene-query-api).

For batch runs or mixed genes and fusions, use `/v1/annotate`:

```bash
uvicorn src.main:app --host 0.0.0.0 --port 8000
curl -X POST http://127.0.0.1:8000/v1/annotate \
  -H "Content-Type: application/json" \
  -d '{"fusions":["ALK",{"fusion":"EML4::ALK","tumor_type":"LUAD"}],"mode":"core"}'
```

To save compute for known curated genes, set `skip_literature_for_oncokb` to
`true`. Genes confirmed present in OncoKB return a deterministic OncoKB-based
annotation without PubMed retrieval or LLM synthesis; genes absent from OncoKB
continue through the normal literature retrieval path.

```bash
curl -X POST http://127.0.0.1:8000/v1/annotate \
  -H "Content-Type: application/json" \
  -d '{"fusions":["BRAF","TP53"],"skip_literature_for_oncokb":true}'
```

For progressive delivery, create an annotation job and poll its status. The
status response includes completed gene annotations as they finish:

```bash
curl -X POST http://127.0.0.1:8000/v1/annotate/jobs \
  -H "Content-Type: application/json" \
  -d '{"fusions":["TP53::BRAF","ETV6::NTRK3"],"mode":"core"}'

curl http://127.0.0.1:8000/v1/annotate/jobs/{job_id}
```

Annotation results contain `fusion_evidence: []` by default. Set
`include_fusion_evidence: true` on `/v1/annotate` or `/v1/annotate/jobs` to
retrieve exact fusion-pair evidence before saving and returning the run.
Alternatively, run a second job with the completed annotation job's `run_id`
and poll it; see the
[API user guide](docs/api.md#post-v1fusion-evidencejobs) and the
[batch workflow](docs/api.md#batch-workflow).

`/v1/annotate`, `/v1/annotate/jobs`, and `/v1/fusion-evidence/jobs` accept at
most `ANNOTATE_MAX_INPUTS` entries (default 50), before deduplication or
filtering. Larger requests return `422` with a string `detail`, such as
`{"detail": "At most 50 inputs may be annotated per request"}`.
Annotation results include `warnings` (default `[]`) naming genes with
conflicting tumor types, the type used, and the ignored types. Repeated
identical inputs keep the first non-empty tumor type; annotation still uses
one tumor type per gene.

Core results can be enriched lazily after the first response returns. The UI
exposes this through **Enrich results**; API callers can submit returned
annotations to the enrichment job endpoint:

```bash
curl -X POST http://127.0.0.1:8000/v1/annotate/enrichment/jobs \
  -H "Content-Type: application/json" \
  -d '{"annotations":[{"gene":"TP53","fusions":["TP53::BRAF"],"cancer_associated":true,"citations":["12345"]}]}'

curl http://127.0.0.1:8000/v1/annotate/enrichment/jobs/{job_id}
```

Enrichment runs full retrieval/synthesis off the core request path and streams
expanded annotations with fields such as supporting quotes, pathway/class
context, prevalence context, and fuller summaries.

Enriched/full annotations also include deterministic review metadata:

- `evidence_cards`: one card per verified citation with PMID, title, journal,
  evidence type, selected reason, and a supporting excerpt when available.
- `quality_flags`: review-priority badges for no verified citations, low
  evidence score, Tier 2 retrieval, deep-model escalation, and mixed/contextual
  evidence language.
- `clinical_actionability`: omitted unless ACGC finds high-confidence,
  literature-derived therapeutic precedent from verified cited PMIDs. This is
  not a treatment recommendation. When present, it is stored with the initial
  annotation result and includes score components so the UI can lazily expand
  the derivation without another API/model call.
- Cache provenance stays on each annotation through `cache_status` and
  `cache_reason`; the UI renders these as badges such as freshly computed,
  cached final, cached after PubMed check, or force refreshed.

These fields are computed from existing retrieval/synthesis metadata. They do
not add extra calls to the core annotation request.

Clinical actionability confidence is deterministic and citation-bound. A result
is surfaced only when the score is at least 0.85. The score starts from verified
cited abstracts only and applies this rubric:

- +0.35 for direct human clinical evidence.
- +0.25 for drug/domain/actionability language tied to the queried gene.
- +0.15 when the supporting abstract matches the query tumor type.
- +0.15 for two or more independent supporting PMIDs.
- +0.05 for a high-impact journal signal.
- +0.20 when OncoKB membership corroborates the gene context.
- -0.25 for preclinical-only support.
- -0.15 for case-report-only support.
- -0.30 for conflicting or negative-response language.

If a candidate lacks verified cited PMID support, is review-only, is
preclinical-only below the threshold, or depends on indirect pathway inference,
the field stays absent.

Each surfaced actionability result stores `score_components` with the component
code, label, score delta, PMIDs, and detail text such as matched therapies or
matched domain terms. This makes the confidence calculation auditable in JSON,
CSV, and the UI.

This path uses the Anthropic SDK for selection, synthesis, benchmark judging, and
Tier 2 agentic retrieval. In Bedrock mode, direct Anthropic model names must be
replaced with Bedrock model IDs via `BEDROCK_SYNTHESIS_MODEL`,
`BEDROCK_SYNTHESIS_FAST_MODEL`, `BEDROCK_SELECTION_MODEL`, and
`BEDROCK_RETRIEVAL_MODEL`, or by setting `SYNTHESIS_MODEL`,
`SYNTHESIS_FAST_MODEL`, `SELECTION_MODEL`, and `RETRIEVAL_MODEL` to Bedrock IDs
directly.

## Gene query API

> Script writers: the [API user guide](docs/api.md) walks through these
> endpoints with examples, a field reference, error handling and a Python
> client.

Slim endpoints for scripts that only need a gene's classification and
rationale. Each response links to the full report (evidence cards, abstracts,
quotes, clinical actionability) in the ACGC UI via `view_url`; opening it
requires an ACGC login. Cached annotations are reused when fresh, so repeat
queries are cheap; `force_refresh: true` recomputes and triggers new LLM runs.

Authenticate with an API key (`Authorization: Bearer $ACGC_API_KEY`; keys come
from the API-keys feature) or an existing ACGC session cookie.

| Endpoint | Purpose |
| --- | --- |
| `POST /v1/genes/query` | Classify up to `GENE_QUERY_MAX_GENES` genes (default 50); saves one run |
| `GET /v1/genes/{symbol}?tumor_type=&force_refresh=` | Same response for a single gene |
| `POST /v1/genes/query/jobs` | Start the same query in the background for long batches |
| `GET /v1/genes/query/jobs/{job_id}` | Poll a background query |

`genes` accepts symbols or `{"gene": ..., "tumor_type": ...}` objects.
Duplicate symbols (case-insensitive) are collapsed. A symbol may contain only
letters, digits, `-` and `.`, and must start and end with a letter or digit
(e.g. `ALK`, `HLA-A`, `C1orf112`, `ENSG00000141510.17`); anything else, including
fusions and dangling separators like `ALK::`, returns 422 (use `/v1/annotate`
for fusions). Lists longer than the cap also return 422.

Each result's `tumor_type` is the tumor type the classification actually ran
with, or `null` if none. When several inputs resolve to the same gene (an alias
and its symbol, or an Ensembl ID and its symbol) with different tumor types,
the pipeline picks one and the response reports that one.

A symbol with a successful HGNC lookup returning no match, or one that Ensembl
confirms doesn't exist, comes back in the batch `POST` with
`error: "Gene symbol could not be resolved."`; `GET /v1/genes/{symbol}` returns
404 (`"Gene symbol not found."`) instead. If the
lookup itself fails (e.g. an HGNC non-2xx response, timeout, or connection
error, or an Ensembl timeout or 5xx), the batch `POST` reports
`error: "Gene symbol lookup is temporarily unavailable; please retry."` and the
`GET` returns 503 with that message, so a temporary outage is never reported
as "not found". The run is saved in every case.

A response is only returned once its run is saved, so `view_url` always
resolves; if the run can't be saved, the request returns 500 (or the job
fails) with a generic message.

```bash
export ACGC=https://acgc.oncokb.org
curl -X POST "$ACGC/v1/genes/query" \
  -H "Authorization: Bearer $ACGC_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"genes": ["ALK", {"gene": "TP53", "tumor_type": "LUAD"}]}'

curl "$ACGC/v1/genes/BRAF?tumor_type=Melanoma" \
  -H "Authorization: Bearer $ACGC_API_KEY"
```

Example response:

```json
{
  "run_id": "0b8f3c2e-5d1a-4c3e-9f57-2a6c1d9e4b10",
  "view_url": "https://acgc.oncokb.org/?run=0b8f3c2e-5d1a-4c3e-9f57-2a6c1d9e4b10",
  "results": [
    {
      "gene": "ALK",
      "tumor_type": null,
      "cancer_associated": true,
      "gene_class": "Receptor tyrosine kinase",
      "in_oncokb": true,
      "rationale": "ALK rearrangements are established oncogenic drivers ...",
      "gene_summary": "ALK encodes a receptor tyrosine kinase ...",
      "citation_pmids": ["17625570", "20979469"],
      "evidence_support_score": 0.92,
      "quality_flags": [],
      "cache_status": "reused",
      "cached_at": "2026-10-01T14:03:11+00:00",
      "error": null
    }
  ]
}
```

For long batches, start a job and poll it. `run_id`, `view_url`, and the full
`results` are set once `status` is `complete`. On failure, `error` holds a
generic message and the details stay in the server logs.

```bash
curl -X POST "$ACGC/v1/genes/query/jobs" \
  -H "Authorization: Bearer $ACGC_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"genes": ["ALK", "TP53", "BRAF"]}'
# {"job_id": "...", "status_url": "/v1/genes/query/jobs/..."}

curl "$ACGC/v1/genes/query/jobs/$JOB_ID" -H "Authorization: Bearer $ACGC_API_KEY"
# {"job_id": "...", "status": "complete", "genes_completed": 3, "genes_total": 3,
#  "run_id": "...", "view_url": "https://acgc.oncokb.org/?run=...", "results": [...], "error": null}
```

`view_url` is built from `PUBLIC_APP_BASE_URL`, or from the request's base URL
when that is unset.

## Latency Comparison

The comparison runner executes the same input set twice:

- baseline-like settings: sequential genes, broad Tier 1 retrieval, selection
  LLM enabled
- optimized settings: configured concurrency, staged Tier 1 retrieval, and
  selection skipping for large corpora

```bash
python -m benchmarks.compare_latency \
  --fusions "TP53::BRAF" "ETV6::NTRK3" \
  --mode core \
  --output latency_report.json
```

The report includes run-level timings, per-gene retrieval/selection/synthesis
timings, and total milliseconds plus percent savings.

## Synthesis Paper Count A/B

Use the synthesis-paper-count runner to compare whether passing more selected
abstracts into synthesis improves rationale support or high-confidence
clinical-actionability findings:

```bash
python -m benchmarks.compare_synthesis_paper_counts \
  --fusions "HAPSTR1::ABAT" "EML4::ALK" \
  --paper-counts 4 8 \
  --mode full \
  --output synthesis_ab_report.json
```

The report includes per-arm timings, average evidence-support score, verified
citation counts, insufficient-evidence counts, high-confidence
clinical-actionability counts, deep-model escalation counts, and per-gene
deltas between the smallest and largest paper-count arms.

Initial smoke benchmark on `EML4::ALK` and `HAPSTR1::ABAT` supported keeping
full-mode synthesis context at 8 selected papers. Moving from 4 to 8 synthesis
papers improved average evidence-support score from 0.65 to 0.75 and average
verified citation count from 3.5 to 3.75, with no change in high-confidence
clinical-actionability count — most genes in that sample didn't have many
strong candidates beyond ~4, so raising the synthesis-context size alone had
a modest effect on citation count. `MAX_CITATIONS_PER_ANNOTATION` now defaults
to 8, matching `MAX_PAPERS_FOR_SYNTHESIS`, so a gene that genuinely does have
more than 4 strong supporting papers isn't artificially capped below what was
retrieved and considered.

## Output Files

- `--output results.json`: full structured pipeline result, including run
  metadata and one `GeneAnnotation` object per annotated gene.
- `--output-csv results.csv`: curator-facing spreadsheet export with one row per
  gene. This file is intended for direct Google Sheets import.

The CSV keeps the core annotation fields from the JSON and adds
`publication_links`, a semicolon-separated list of PubMed URLs derived from the
verified PMID citations. Multi-value fields such as `fusions`, `citations`, and
`publication_links` are semicolon-separated so they stay in one spreadsheet cell.
Unknown optional values are left blank.

`evidence_support_score` is an explainable 0.0-1.0 grounding score calculated by
ACGC after PMID verification. It estimates how strongly the generated annotation
is supported by retrieved literature and verified citations; it is not a
calibrated probability of biological truth or clinical actionability.

PubMed retrieval excludes records marked as `Retracted Publication` or
`Retraction of Publication`, and citation verification ignores any retracted
records that reach synthesis through cached or test fixtures.

Fusion-level evidence is outside the annotation critical path by default:
`/v1/annotate` and `/v1/annotate/jobs` return `fusion_evidence: []` unless
`include_fusion_evidence: true` requests inline retrieval. Inline evidence is
saved with the run, and its duration is recorded in
`timings_ms.fusion_evidence` and included in `timings_ms.total`. Annotation
jobs expose `phase: "fusion_evidence"` during this step. The UI starts
`/v1/fusion-evidence/jobs` after gene
annotations are available, polls it in the background, and displays results in
a separate Fusion evidence tab; pass the annotation run's `run_id` to
best-effort attach the evidence to the run. Each exact fusion/tumor lookup is
cached in Redis under `fusion_evidence:*` using
`FUSION_EVIDENCE_CACHE_TTL_SECONDS`, with bounded per-job fan-out controlled by
`FUSION_EVIDENCE_CONCURRENCY`. See the
[API user guide](docs/api.md#post-v1fusion-evidencejobs) for request and
response shapes.

When a gene is marked `insufficient_evidence`, the JSON result still includes
`retrieved_pmids` and any grounded `gene_summary` produced from the retrieved
abstracts. The UI surfaces those fields in the No result tab so researchers can
open the candidate papers and make their own judgment.

To import into Google Sheets, create or open a sheet, use **File > Import**,
upload `results.csv`, and choose whether to insert it as a new sheet or append it
to an existing sheet. Treat this CSV as a review artifact; it does not write back
to the project source-of-truth sheet.

## Run Locally Without Anthropic API Credits

Use `--local [BACKEND]` to route LLM calls through a locally authenticated agent CLI.

Supported backends:

- `codex`
- `claude-code`
- `antigravity`

Bare `--local` defaults to `claude-code`.

Examples:

```bash
python -m src.cli \
  --fusions "ALK" \
  --skip-literature-for-oncokb \
  --output results.json

python -m src.cli \
  --fusions "ALK" \
  --local codex \
  --output results.json \
  --output-csv results.csv

python -m src.cli \
  --fusions "ALK" \
  --local claude-code \
  --output results.json \
  --output-csv results.csv

python -m src.cli \
  --fusions "ALK" \
  --local antigravity \
  --output results.json \
  --output-csv results.csv
```

For local mode, make sure the selected tool is installed and logged in on the host:

```bash
codex --version
claude --version
```

Antigravity defaults to:

```bash
antigravity -p {prompt}
```

Override that command shape if needed:

```bash
ANTIGRAVITY_LOCAL_COMMAND='your-command {prompt}' \
  python -m src.cli --fusions "ALK" --local antigravity
```

## Docker

Default API image:

```bash
docker compose up --build annotation-service
curl http://127.0.0.1:8000/health
```

CI publishes a fresh image to GitHub Container Registry on every merge to
`main` — no manual build/handoff needed. IT (or any deploy tooling) pulls it
directly:

```bash
docker pull ghcr.io/oncokb/agentic-cancer-gene-classification:latest
```

For a reproducible, pinned deploy, use the commit-SHA tag instead of
`:latest` — find it at
[the package's tag list](https://github.com/oncokb/agentic-cancer-gene-classification/pkgs/container/agentic-cancer-gene-classification):

```bash
docker pull ghcr.io/oncokb/agentic-cancer-gene-classification:main-<short-sha>
```

The default Docker service uses the Anthropic SDK path. Provide
`ANTHROPIC_API_KEY` in a local `.env` for direct Anthropic Compose-based
annotation calls, or set `ANTHROPIC_SDK_PROVIDER=bedrock` plus AWS Bedrock env
vars for Bedrock calls. For Kubernetes or Argo CD deployments, keep `.env` out
of git and provide runtime configuration through Kubernetes Secrets, External
Secrets, or the cluster's approved secret-management path.

The Docker image includes Datadog Python tracing, starts the API with
`ddtrace-run`, and includes Datadog correlation fields in stdout logs. In Argo
CD/Kubernetes, follow the existing cBioPortal/OncoKB Datadog convention by
enabling the Datadog admission controller on the pod and setting service
tags/env vars at deploy time:

```yaml
metadata:
  labels:
    tags.datadoghq.com/env: <cluster-env>
    tags.datadoghq.com/service: agentic-cancer-gene-classification
    tags.datadoghq.com/version: <image-tag-or-git-sha>
    admission.datadoghq.com/enabled: "true"
```

```yaml
env:
  - name: DD_ENV
    value: <cluster-env>
  - name: DD_SERVICE
    value: agentic-cancer-gene-classification
  - name: DD_VERSION
    value: <image-tag-or-git-sha>
  - name: DD_LOGS_INJECTION
    value: "true"
  - name: DD_TRACE_ENABLED
    value: "true"
  - name: DD_APM_ENABLED
    value: "true"
```

Local Docker Compose sets `DD_TRACE_ENABLED=false` so development containers do
not attempt to send traces to a missing local Datadog Agent. Override that env
var if you are testing with a local Agent.

The app also emits optional DogStatsD product metrics for dashboarding. Enable
them only when the pod/container can reach a Datadog Agent:

```bash
DATADOG_METRICS_ENABLED=true
DATADOG_METRICS_NAMESPACE=acgc
```

Leave `DATADOG_STATSD_HOST`/`DATADOG_STATSD_PORT` unset unless you need to pin
a fixed UDP target — by default the client falls through to DogStatsd's own
`DD_DOGSTATSD_URL`/`DD_AGENT_HOST`/`DD_DOGSTATSD_PORT` env var detection,
which is what resolves to the Datadog Agent's Unix domain socket in this
cluster (the same env vars the Datadog admission controller already injects
for APM tracing).

Metrics emitted:

- `acgc.users.active`: unique hashed users seen per DogStatsD flush interval.
  The app reads the identity from `DATADOG_USER_ID_HEADER`, default `x-user-id`.
- `acgc.users.anonymous_requests`: annotation requests without a user header.
- `acgc.inputs.submitted`: number of submitted genes/fusions.
- `acgc.genes.queried`: number of unique normalized genes derived from the
  submitted inputs. This is the primary "genes queried" metric.
- `acgc.genes.annotated`: completed gene annotations, tagged with
  `cache_status` (`reused`/`refreshed`/`bypassed`) and `is_fusion` — the
  primary cache hit-rate / fresh-query-rate signal.
- `acgc.genes.errors`: gene annotations that ended with an error field.
- `acgc.pipeline.runs`: annotation pipeline runs.
- `acgc.pipeline.duration_ms`, `acgc.gene.annotation.duration_ms`, and
  `acgc.gene.total_duration_ms`: duration distributions. The last is tagged
  with `cache_status`/`is_fusion` and covers the whole per-gene path
  (including the cache lookup), so cache-hit vs. fresh-compute latency can
  be compared directly.
- `acgc.redis_cache.lookups`: Redis cache-aside lookups (HGNC/OncoKB/PubMed),
  tagged with `cache_name` (the key prefix, e.g. `hgnc`/`oncokb`/`pubmed`) and
  `result` (`hit`/`miss`/`error`) — the Redis-layer hit rate, distinct from
  the MySQL-backed gene annotation reuse above.
- `acgc.feedback.submitted`: curator feedback submissions, tagged with
  `category`.
- `acgc.feedback.llm_draft_failed`: feedback issue drafts that fell back to
  the non-LLM template because the LLM call failed.
- `acgc.feedback.github_issue_created` /
  `acgc.feedback.github_issue_creation_failed` /
  `acgc.feedback.github_issue_creation_skipped`: outcomes of filing the
  drafted issue via the GitHub API.
- `acgc.llm.requests`: every Anthropic/Bedrock Messages API call, tagged with
  `model` (the resolved model ID actually billed) and `model_purpose`
  (`synthesis`/`synthesis_fast`/`selection`/`retrieval`/`retrieval_agentic`) —
  the two axes Anthropic/Bedrock bill on, so LLM spend can be broken down by
  model and by feature. Local-backend calls (`--local`) aren't SDK calls and
  don't emit this.
- `acgc.llm.tokens.input` / `acgc.llm.tokens.output`: per-call token counts
  from the API response's `usage` block, same tags as `llm.requests`.
- `acgc.llm.tokens.cache_creation` / `acgc.llm.tokens.cache_read`: prompt
  cache token usage — Anthropic bills cache reads far cheaper than a fresh
  input token, so a low cache-read share relative to cache-creation points at
  wasted spend on repeated system prompts that aren't hitting cache.
- `acgc.openevidence.*`: the OpenEvidence sidecar — endpoint outcomes and
  response time, paid upstream calls/latency/retries (by `model`, `status`,
  `source`), cache peeks, and the async lookup lifecycle (started, deduped,
  completed, semaphore wait, time to ready). See
  [docs/datadog/README.md](docs/datadog/README.md) for the full list and an
  importable "OpenEvidence sidecar" dashboard widget group.

Metric tags are intentionally low-cardinality: `mode`, `local_backend`,
`tumor_type_present`, `cache_status`, `is_fusion`, `cache_name`, `result`,
`category`, `model`, and `model_purpose`. Raw user IDs, gene symbols, and
full cache keys are never metric tags.

Quick verification:

```bash
curl -X POST http://127.0.0.1:8000/v1/annotate \
  -H "Content-Type: application/json" \
  -H "x-user-id: curator@example.com" \
  -d '{"fusions":["TP53::BRAF","ETV6::NTRK3"],"mode":"core"}'
```

Then check Metrics Explorer for `acgc.genes.queried`, `acgc.users.active`, and
`acgc.pipeline.runs`; check APM for spans named `acgc.pipeline.normalize` and
`acgc.gene.annotate`.

Suggested dashboard widgets:

- Active users: `sum:acgc.users.active{*}.rollup(sum)`
- Genes queried: `sum:acgc.genes.queried{*}.as_count()`
- Inputs submitted: `sum:acgc.inputs.submitted{*}.as_count()`
- Pipeline runs: `sum:acgc.pipeline.runs{*}.as_count()`
- Gene errors: `sum:acgc.genes.errors{*}.as_count()`
- Pipeline latency p95: `p95:acgc.pipeline.duration_ms{*}`
- Gene latency p95: `p95:acgc.gene.annotation.duration_ms{*}`

Dockerized local Codex:

```bash
docker compose --profile local up --build annotation-service-local
curl -X POST http://127.0.0.1:8001/v1/annotate \
  -H "Content-Type: application/json" \
  -d '{"fusions":["ALK","TP53::BRAF"],"local_backend":"codex"}'
```

The local Docker profile builds the image with:

```bash
docker build --build-arg INSTALL_LOCAL_AGENTS=true .
```

It installs Linux-native `@openai/codex` and `@anthropic-ai/claude-code`, then mounts host local-agent config:

```text
${HOME}/.codex      -> /home/appuser/.codex
${HOME}/.claude     -> /home/appuser/.claude
${HOME}/.claude.json -> /home/appuser/.claude.json
```

Dockerized Codex has been validated end-to-end with host `~/.codex` mounted. Dockerized Claude Code may require logging in inside the container; mounting host Claude config did not reliably carry the login session into Linux during testing.

## MySQL Run Store And Gene Cache

When MySQL is configured, each successful annotation request is saved in the
`runs` table by `run_id`. Curators can share a run ID and peers can retrieve the
same result without recomputing it:

```bash
curl http://127.0.0.1:8000/v1/annotate/<run_id>
```

The same store also keeps the latest reusable annotation per canonical gene and
tumor-type context in `gene_annotations`. This is separate from run sharing:
`runs` preserves exact request/response history, while `gene_annotations`
reduces future LLM/PubMed work for genes that are still fresh enough. Tumor type
is part of the reusable cache key, so `BRAF` with `melanoma` and `BRAF` with
`LUAD` are cached independently; requests without tumor type use a general
empty tumor-type bucket.

Default freshness policy:

- Any non-error final gene annotation is reused for 180 days before the PubMed
  freshness probe runs. This is the aggressive latency path for repeated genes.
- OncoKB-positive cached genes are reused for 90 days before a lightweight PubMed
  freshness check.
- High evidence support (`evidence_support_score >= 0.8`) is reused for 60 days.
- Medium evidence support (`>= 0.5`) is reused for 30 days.
- Low support or insufficient-evidence annotations are reused for 14 days.
- Stale cache entries trigger a cheap PubMed PMID-only search for papers newer
  than `last_pubmed_checked_at`. If no new PMIDs are found, the cache is reused
  and `last_pubmed_checked_at` is updated. If new PMIDs are found, the gene is
  rerun through retrieval and synthesis.
- Requests can set `force_refresh: true` to bypass gene cache reuse.

Warm the Tier 1 PubMed literature cache ahead of benchmark or batch runs:

```bash
python -m benchmarks.warm_literature_cache \
  --fusions "TP53::BRAF" "ETV6::NTRK3" \
  --output benchmarks/results/literature_warmup.json
```

The warmer only runs Tier 1 PubMed retrieval, so it populates Redis-backed
`esearch`/`efetch` cache entries without invoking Tier 2 agentic retrieval.

### MySQL TLS (RDS)

MySQL connections are plaintext by default, which is what local
`docker compose` and CI's `mysql:8` expect. The preferred way to require
verified TLS is the connection string itself: add `sslMode=VERIFY_IDENTITY` to
`DB_URL`, so the single JDBC URL a DBA hands out is all ACGC needs:

```bash
DB_URL=jdbc:mysql://acgc.abc123.us-east-1.rds.amazonaws.com:3306/acgc?sslMode=VERIFY_IDENTITY
```

TLS then uses the Amazon RDS global bundle the image ships at
`/app/certs/rds-global-bundle.pem`. To trust a different bundle, also set
`MYSQL_SSL_CA` to its path; `MYSQL_SSL_CA` on its own (no `sslMode`) still
enables TLS exactly as before, and is the only way to enable TLS when using
`MYSQL_HOST`/`MYSQL_PORT` instead of `DB_URL`.

How `DB_URL`'s query string is read (names and values are case-insensitive):

| In `DB_URL` | `MYSQL_SSL_CA` unset | `MYSQL_SSL_CA` set |
| --- | --- | --- |
| `sslMode=VERIFY_IDENTITY` | TLS, full verify, baked RDS bundle | TLS, full verify, `MYSQL_SSL_CA` bundle |
| `sslMode=VERIFY_CA` or `sslMode=REQUIRED` | same as `VERIFY_IDENTITY` (deliberately upgraded) | same |
| `useSSL=true`, `requireSSL=true` or `verifyServerCertificate=true` (legacy) | same as `VERIFY_IDENTITY` | same |
| no TLS parameter | plaintext (unchanged) | TLS (unchanged) |
| `sslMode=DISABLED`, `sslMode=PREFERRED`, `useSSL=false` | plaintext | TLS stays on (warning logged) |
| any other `sslMode` value | startup fails | startup fails |
| TLS parameters that disagree (e.g. `sslMode=VERIFY_IDENTITY&useSSL=false`, `sslMode=DISABLED&verifyServerCertificate=true`) | startup fails | startup fails |
| `allowPublicKeyRetrieval` (`true` or `false`) | startup fails unless the URL also turns TLS on | accepted (no effect over TLS) |
| `user`, `password`, or `user[:password]@` in the URL | startup fails (use `DB_USERNAME`/`DB_PASSWORD` or `MYSQL_USER`/`MYSQL_PASSWORD`) | same |
| `;` in the query, a `#` fragment, several hosts, a bad port | startup fails | same |
| a host that isn't a DNS name, IPv4 address or bracketed IPv6 address; a database path other than letters, digits, `_`, `$`, `-`; whitespace, control or non-ASCII characters; a percent-encoded or malformed parameter name | startup fails | same |

- `REQUIRED` and `VERIFY_CA` are upgraded to full certificate and hostname
  verification: ACGC has no encrypt-without-verify mode (and rejects
  `verifyServerCertificate=false`).
- `PREFERRED` does **not** encrypt; ACGC never uses opportunistic TLS.
- A URL can't turn off TLS that `MYSQL_SSL_CA` turned on.
- `allowPublicKeyRetrieval` affects authentication, so it is never ignored:
  over TLS it is harmless (PyMySQL sends the password inside the verified TLS
  channel and never fetches the server's RSA key); without TLS the key would
  be fetched unauthenticated, so it is refused.
- Any other query parameter fails startup with a fixed error (the unrecognised
  name is not repeated, since it could be part of a secret), so nothing
  security-relevant (`ssl*`, `trust*`, `clientCertificate*`, `tls*`, ...) is
  silently dropped. Exception: these harmless Connector/J parameters are
  ignored with a warning, if their value has the expected shape (a boolean
  for `useUnicode`/`autoReconnect`, an integer for `connectTimeout`, a simple
  token for `characterEncoding`/`serverTimezone`): `characterEncoding`,
  `useUnicode`, `serverTimezone`, `connectTimeout`, `autoReconnect`.
- `DB_URL` errors and logs never include the URL, a parameter value or
  credentials, and name only parameters ACGC recognises (those listed above);
  names must be ASCII letters/digits and are never percent-decoded. Names and
  values match case-insensitively over ASCII only; decoded values with
  non-ASCII or control characters fail startup.
- A bracketed IPv6 host (`jdbc:mysql://[::1]:3306`) is unbracketed.
- If TLS is requested but the CA bundle can't be loaded (e.g. the baked bundle
  is missing outside the image), startup fails naming the path.

With TLS on, every MySQL connection (the run store pool, the expression-context
pool when enabled, the external-grants read connection, and
`python -m src.scripts.migrate_users_to_mysql`) connects with certificate and
hostname verification
(`CERT_REQUIRED`, `check_hostname`), and startup fails if the bundle is missing
or unreadable. A connection never falls back to plaintext: if the server's
handshake does not offer TLS, the connection is refused before any
authentication data is sent. This applies to every connection the pool opens,
including reconnects. Startup also confirms the session cipher server-side.

- Connect via the RDS instance endpoint hostname (`DB_URL` or `MYSQL_HOST`),
  not a CNAME or RDS Proxy endpoint, because the hostname must match the
  server certificate.
- On a new RDS instance, set the parameter `require_secure_transport=ON` so the
  server itself rejects plaintext clients.
- Verify from a client session: `SHOW SESSION STATUS LIKE 'Ssl_cipher';` must
  return a non-empty cipher.
- An existing instance must not still use the expired `rds-ca-2019` CA; rotate
  it to a current CA (e.g. `rds-ca-rsa2048-g1`) before enabling TLS against
  it.
- Rollout: set `DB_URL` with `?sslMode=VERIFY_IDENTITY` and restart; startup
  logs `MySQL TLS verified (Ssl_cipher=...)` or fails. Rolling back is removing
  the parameter (unless `MYSQL_SSL_CA` is also set).

### Curator overrides

Curators can replace parts of the pipeline's output with a vetted version that
wins everywhere results are served (new runs, cache reuse, `/v1/genes/*`,
annotation, enrichment and fusion-evidence jobs, and old shared run links).
Run links and job polls always show the *current* override, so an edit, revert,
or retraction after a run finished is reflected on the next request. Overrides
live in their own tables and never touch `gene_annotations`, `runs`, or job
storage, which hold pure pipeline output:

- `curated_overrides`: one current row per subject, with an optimistic-concurrency
  `version` and a snapshot of the pipeline's evidence PMIDs at curation time.
- `curation_history`: append-only, one row per save or revert.

A subject is a gene annotation (`gene`, keyed like `gene_annotations` by gene and
tumor type), an exact fusion-pair evidence result (`fusion`, keyed by
`GENEA::GENEB` and tumor type), or a fusion-partner precedent lookup
(`fusion_partner`, keyed by the partner gene and the tumor type the lookup
searched; an all-tumor-types search, including the "explore all tumor types"
follow-up, uses the override saved with no tumor type). Overrides match
tumor type exactly: an override saved with no tumor type applies only to
results with no tumor type, never as a fallback for a tumor type that has no
override of its own. A gene override can set the cancer-associated call
(`cancer_associated: true|false`); the curator's call wins wherever the gene
is served (UI, run links, `/v1/genes/*`, exports), counts as a decided call
(`insufficient_evidence: false`), is listed in `curated_fields`, and carries an
info flag `curator_set_cancer_association` naming the pipeline's call. In the UI,
"Edit call" changes only the call (other curated sections are saved verbatim,
no re-evaluation); an evidence edit writes the call only if the curator changes
it, with the re-evaluation's suggested call offered one click away.
A `fusion_partner` save may drop a PMID that the stored override references
only if the request lists it in `removed_pmids`; otherwise it is rejected with
422 (`unacknowledged_removed_pmids`). The check runs inside the save
transaction, against the locked row actually being replaced (after the
`expected_version` check), so a concurrent save can't slip in between. Follow-up
lookups hide PMIDs shown earlier, so this stops a save built from a filtered view
from silently replacing the saved list. The editor always starts from the complete
stored override (or the unfiltered lookup when none is stored) and sends the PMIDs
the curator removed.
A save is rejected with 422 when a section it adds or changes lists a retracted
PMID. A section identical to the stored override's is kept exactly as stored, so a
paper retracted since that section was last edited doesn't block saving another one.
The save response lists such papers in `kept_retracted_pmids` (empty when there are
none); served results leave them out.
`evidence_support_score` stays the pipeline's literature-grounding score, and
benchmarks score pipeline output only. Retracted PMIDs are still stripped from curated
content (flag `curated_retracted_pmids_removed`), and when the pipeline later
cites PMIDs that were not in its evidence at curation time the result carries a
non-blocking `newer_pipeline_evidence` flag. If overrides cannot be loaded,
results are served as pipeline output with a critical `curation_unavailable`
flag and a response-level `curation_unavailable: true`, and the `/v1/curation`
endpoints return 503. Each run stores the tumor type used per gene
(`annotation_tumor_types`) so a shared link finds tumor-scoped overrides; for
runs saved before that, it is reconstructed from the saved request with the
pipeline's own rule, and a gene whose context cannot be resolved gets no
override (flagged `curation_unavailable`) until a later read resolves it.
Reconstructed tumor context and fusion evidence are written to a run as
atomic single-key JSON updates, and retraction write-backs compare-and-swap on
the run's `revision`, so concurrent writers never overwrite each other.
A save or revert returns 409 only when the override's version actually changed;
persistent lock contention returns a retryable 503 (`Retry-After`).

```bash
curl http://127.0.0.1:8000/v1/curation/gene/ALK?tumor_type=LUAD           # current override
curl -X PUT http://127.0.0.1:8000/v1/curation/gene/ALK?tumor_type=LUAD \
  -H 'Content-Type: application/json' \
  -d '{"expected_version": 0, "payload": {"citations": ["17625570"]}}'
curl http://127.0.0.1:8000/v1/curation/gene/ALK/history?tumor_type=LUAD   # audit trail
curl -X DELETE http://127.0.0.1:8000/v1/curation/gene/ALK?tumor_type=LUAD # revert
curl -X PUT http://127.0.0.1:8000/v1/curation/gene/ALK?tumor_type=LUAD \
  -H 'Content-Type: application/json' \
  -d '{"expected_version": 1, "payload": {"cancer_associated": false}}'   # curator-set call
curl -X PUT http://127.0.0.1:8000/v1/curation/fusion_partner/ALK?tumor_type=NSCLC \
  -H 'Content-Type: application/json' \
  -d '{"expected_version": 0, "payload": {"pmids": ["17625570"], "interpretation": "..."}}'
curl -X PUT http://127.0.0.1:8000/v1/curation/fusion_partner/ALK?tumor_type=NSCLC \
  -H 'Content-Type: application/json' \
  -d '{"expected_version": 1, "payload": {"pmids": []}, "removed_pmids": ["17625570"]}'  # deliberate removal
```

Reads are open to every signed-in user, including viewers. Writes (`PUT`,
`DELETE`) require the `curator` or `admin` role (`require_curator`); viewers get
403. New users start as viewers, and an admin grants `curator` on
`/admin/users` (recorded in `role_changes`). Sign-in never sets or lowers a role
from Keycloak roles or SAML groups (they are stored on the user record only),
and every request re-reads the user's current role, so a promotion or demotion
takes effect on the next request, for sessions and API keys alike.
With `USER_STORE_BACKEND=redis` (legacy), members of `KEYCLOAK_ADMIN_ROLES` /
`SAML_ADMIN_GROUPS` are promoted to admin at sign-in; with `mysql`, groups never
change a role.
`GET /auth/me` reports `can_curate`. For local testing, use dev login with
`?role=curator` for a new user (or run with auth disabled, which allows
curation).

## OncoTagger import

ACGC can import OncoTagger's per-gene triage export as
[`gene-assessment/1`](docs/gene-assessment-format.md) records, so assessment
mode can reuse OncoTagger's rule-based verdicts. Everything here is **off by
default** and nothing runs unless you invoke it.

Pieces:

- `src/pipeline/oncotagger_import.py`: converts
  `oncotagger_outputs_<YYYYMMDD>.tar.gz` (streamed, never extracted) to one
  record per gene. The final class is the `headline` column of
  `triage/classes/triage.tsv`. Retracted abstracts are dropped from every
  evidence list, export-wide: a PMID that any gene record marks as retracted is
  dropped from every gene, whether cited as `PMID:<n>`, a bare numeric id or
  inside a nested evidence object. In the Dec-10 export the only marker is the
  title: one starting with `Retracted:`, the bracketed label `[Retracted]`, or
  the label `Retracted Article` / `Retracted Note`. A title that merely begins
  with the word (`[Retracted articles in oncology: a review]`) is kept. A retraction notice
  (`Retraction: ...`) is not itself treated as a retracted paper. `tags/` and `site/` are never read. Reviews whose note
  mentions an alias (`review:alias_noise`) and the triage `driver` column are
  kept only as `flagged_calls`, which consumers never use. The Dec-10 export has
  no structured alias-noise marker, only that free text, which may confirm an
  alias as well as dispute it, so it never drops evidence or changes a verdict. Provenance the export does not record (code, prompt and config
  versions, blinding mode, literature cutoff, produced-at) is written as
  `"unknown"`, never guessed.
- `src/pipeline/assessment_store.py`: MySQL tables `gene_assessments` and
  `assessment_imports` (the ledger). An export loads into a staging table and
  is swapped in with one atomic `RENAME TABLE`, so readers never see a partial
  export. `gene_assessments.final_class` holds the exact triage.tsv headline
  (`Ia` … `IV`); each row's `export_id` is the publication marker. Every load
  first reconciles the ledger against that marker, so a load that died after
  the swap is recorded `done`, never `failed`. Re-loading an export that is
  already loaded (same export ID and SHA-256) does nothing. A failed load leaves
  the previous data in place and records the error. Only the importer and the
  sync job create these tables.
- **Scores.** `triage/scores/scores.tsv`, if the export has it, fills three
  nullable `DOUBLE` columns of `gene_assessments`: `stream1_score`,
  `stream2_score` and `central_score` (indexed with `export_id`). They are
  not part of the `gene-assessment/1` record and never appear in the JSONL;
  `--write-scores` puts `central_score` in a separate sidecar file beside it
  (see "Using OncoTagger records in assessment mode"). Exactly three header spellings are accepted,
  `s1_score`/`s2_score`/`central` (older runs),
  `stream1_score`/`stream2_score`/`central_score` (the Dec-3 download) and
  `stream1_score_v10`/`stream2_score_v10`/`central_score_v10` (the Dec-10
  export); any other header set, including another version suffix, fails the
  import and the error lists the headers found. That includes a score column of
  another version beside a complete set (e.g. `central_score_v11`).
  The file must use exactly one of these sets, complete, with no column from
  another (unrelated columns such as `level`, `label`, `s1_strength` are
  fine). Values must be plain decimal numbers in [0, 1], checked on the exact
  decimal value (so `1.00000000000000001` is out of range); blank, `NA` and
  `nan` are stored as NULL; anything else (including `inf`) fails the import
  for that gene. Duplicate rows follow the
  triage.tsv rules. If scores.tsv is missing, or a gene has no row, the scores
  are NULL and the import still succeeds (counted as `genes_without_scores`);
  rows for genes not in triage.tsv are ignored and counted
  (`score_rows_not_in_triage`). **The scores are percentile ranks within ONE
  export: never compare them across exports, and always filter by
  `export_id`.** Each class sits in its own score band (in the Dec-3 export:
  I 0.8–1.0, II 0.6–0.8, IIIa/IIIb 0.4–0.6, IIIc 0.2–0.4, IV 0–0.1), so the class
  (`final_class`) is the primary filter and the score only adds information
  within IIIa/IIIb. Assessment mode always reads `central_score` together with
  the record, class and export ID in one query; the optional evidence-tier score
  filter (`ONCOTAGGER_EVIDENCE_MIN_SCORE`, see "Using OncoTagger records in
  assessment mode") uses it when set. Existing tables are
  upgraded in place (columns added, and the index added or rebuilt if its
  columns differ) the first time the importer or sync job runs, while holding
  the same MySQL named lock as a load, so the upgrade never overlaps a load.
  `ALTER TABLE` and the publishing `RENAME TABLE` also need MySQL metadata
  locks on the table: a long-running reader transaction on `gene_assessments`
  delays a migration or a swap, and new readers then queue behind the waiting
  ALTER/RENAME until it gets through. Keep reader transactions short.
- **Reading (`ASSESSMENT_MODE_SOURCE=mysql`).** Each run reads only its own
  genes' rows, by the `gene` and `hgnc_id` indexes, in one short transaction, so
  a run never mixes two exports and the next run after an import sees the new
  one. The table is never loaded into memory. Rules about the whole export (two
  records for one gene, no evidence-class record with a score) are checked in SQL
  once per export and process. A stored record that no longer validates makes the
  runs that read it fall back to the normal pipeline; the importer validates every
  record before publishing. A table that does not answer within 60 s counts as
  unreachable. Runs read one at a time per process.
- An export is **all-or-nothing**: if any gene cannot be converted (bad JSON,
  missing or unknown headline, a record the format rejects, a gene missing on
  either side of triage.tsv, two different records for one gene), nothing is
  written or loaded and the error names the gene. Only byte-identical duplicate
  records are tolerated (a copy differing in any byte, even whitespace, is
  rejected). In triage.tsv, manifest.tsv and scores.tsv, column names must be
  unique and every row must have as many cells as the header (explicitly blank
  cells are fine); a repeated gene row is ignored only if it is identical; conflicting rows for one gene, or a TSV that appears twice
  with different bytes, reject the export.
- `src/pipeline/oncotagger_sync.py`: the scheduled job. It lists the exports in
  the Databricks volume and streams in, through the Databricks Files API, the
  newest one that is newer than the live export (older ones are marked
  `superseded` without being downloaded).

### Setup

`databricks-sdk` is a regular dependency (`uv sync` / `pip install .`). Local
use needs only a downloaded tarball and, for `--load-mysql`, the MySQL from
`docker compose up -d mysql` (or any MySQL configured with the usual `MYSQL_*` /
`DB_URL` settings). The loader needs **MySQL 8.0.19 or later** (its ledger
upserts use the `INSERT … AS new ON DUPLICATE KEY UPDATE` row alias);
docker-compose runs `mysql:8`. Rows are inserted in batches of at most 500
rows aimed at 8 MiB each; 8 MiB is a batch target, not a size limit (a single
larger record is sent alone), so `max_allowed_packet` must exceed the largest
record (the default 64 MiB does).

### Environment variables

| Variable | Default | Meaning |
|---|---|---|
| `ONCOTAGGER_SYNC_ENABLED` | `false` | The sync job exits without doing anything unless this is `true`. |
| `ONCOTAGGER_EXPORT_DIR` | `/Volumes/cdsi_prod/oncotagger/files/runs/exports` | Unity Catalog volume directory with the exports. |
| `ONCOTAGGER_SPOOL_DIR` | system temp | Where the sync job and the manual import keep a private copy of the compressed export (~374 MB) while they convert it. Deleted afterwards. |
| `ONCOTAGGER_MAX_CHANGE_FRACTION` | `0.05` | Size guard of every load (sync and `--load-mysql`): the largest accepted change, up or down, of the total, strong and middle gene counts. 0 to 0.5. See "Size guard". |
| `DATABRICKS_HOST` | | Workspace URL (workspace mode-prod). |
| `DATABRICKS_CLIENT_ID` / `DATABRICKS_CLIENT_SECRET` | | Service principal OAuth (M2M) credentials. Never logged. |
| `ASSESSMENT_MODE_SOURCE` | `file` | `mysql` makes assessment mode read `gene_assessments` (falling back to `ASSESSMENT_MODE_FILE`). |
| `ASSESSMENT_MODE_DB_PRODUCER` | `oncotagger` | Whose rows assessment mode reads with `mysql`. |
| `ASSESSMENT_DB_TABLE_PREFIX` | `""` | Table-name prefix (tests and staging environments). |
| `ASSESSMENT_MODE_ALLOW_UNKNOWN_BLINDING_PRODUCERS` | `""` | Comma-separated producers whose `blinding_mode: "unknown"` records pass the full-blinding gate (see below). |
| `ONCOTAGGER_REUSE_MIN_CLASS` | `IIb` | Lowest OncoTagger class whose verdict is reused. |
| `ONCOTAGGER_EVIDENCE_MIN_CLASS` | `IIIb` | Lowest class whose papers are used as evidence. Must be at or below the reuse floor. |
| `ONCOTAGGER_EVIDENCE_MIN_SCORE` | unset | Optional `central_score` minimum for the evidence tier (0-1). Unset: no score filter. Records without a score are then ignored; with an assessment file, scores come from the `<file>.scores.tsv` sidecar. |

The `ASSESSMENT_MODE_*` and `ONCOTAGGER_*_MIN_*` settings belong to the annotation
service (they act when genes are annotated), not to the sync job. An unknown class, an evidence floor above the reuse floor, or
a score outside [0, 1] stops the service at startup.

### Using OncoTagger records in assessment mode

Assessment mode itself still needs `ASSESSMENT_MODE_ENABLED=true` (see
[docs/gene-assessment-format.md](docs/gene-assessment-format.md#how-acgc-consumes-it-assessment-mode))
and either `ASSESSMENT_MODE_SOURCE=mysql` or `ASSESSMENT_MODE_FILE=<converted JSONL>`.

**Blinding.** The export records no blinding mode, so every OncoTagger record has
`blinding_mode: "unknown"`, and the default
`ASSESSMENT_MODE_REQUIRE_FULL_BLINDING=true` ignores all of them. Setting
`ASSESSMENT_MODE_ALLOW_UNKNOWN_BLINDING_PRODUCERS=oncotagger` lets them through.
That is a deliberate trust decision: the operator accepts that the export does
not say whether OncoTagger saw curated (e.g. OncoKB) answers. It admits only records from the
listed producers whose blinding is `unknown`; a record that says
`oncokb_blinded` or `unblinded`, or comes from an unlisted producer, is still
ignored. Prefer this over `ASSESSMENT_MODE_REQUIRE_FULL_BLINDING=false`, which
drops the gate for every producer.

**Class policy.** For `oncotagger` records, read from `gene_assessments` or from
an assessment file, the exact class (the triage.tsv headline: `final_class` in
MySQL, the single entry of `decisions.bucket.subtypes` in a file; order Ia > Ib > IIa > IIb >
IIIa > IIIb > IIIc > IV) picks one of three tiers:

| Tier | Classes (defaults) | What ACGC does |
|---|---|---|
| REUSE | at or above `ONCOTAGGER_REUSE_MIN_CLASS` (Ia, Ib, IIa, IIb) | Adopts OncoTagger's verdict and only writes the rationale (assessment mode as before). |
| EVIDENCE | below that, at or above `ONCOTAGGER_EVIDENCE_MIN_CLASS` (IIIa, IIIb), and `central_score >= ONCOTAGGER_EVIDENCE_MIN_SCORE` if that is set | Runs its normal pipeline. The record's decision-supporting PMIDs are fetched from PubMed (retracted and unknown ones dropped, at most `ASSESSMENT_MODE_MAX_PAPERS`) and join the retrieved papers as candidates. ACGC ranks, selects and decides the class itself; an info flag `oncotagger_evidence_context` says so. These genes never use the normal gene cache, so that cache never depends on assessment mode; they have [their own](docs/gene-assessment-format.md#cache-of-evidence-tier-genes). OncoTagger's levels and trial IDs are not passed to the model. The papers are reported in `external_evidence`, without the class. |
| IGNORE | everything else (IIIc, IV, or a record without exactly one known class) | No effect: the gene is annotated exactly as if there were no record. A low class is never evidence that a gene is not a cancer gene. |

Both sources go through the same code, so the same records get the same tiers.
(Before this, a file skipped the policy and every usable OncoTagger verdict was
reused, whatever its class.) Records from other producers are not tiered: every
usable one is reused. A missing or unknown class is never guessed from the bucket.

**What curators see** (Results and No result tabs). A reused verdict is labelled
with its exact class ("OncoTagger Ib") and credited to OncoTagger, with its
papers at the top of Supporting Evidence. It also says when ACGC's reading of
those papers disagrees, or when ACGC could not check the verdict. An EVIDENCE
gene shows "Verdict by ACGC" and the papers OncoTagger contributed, not its
class. Opening an empty section never replaces a reused verdict.

With a file, `central_score` comes from `<file>.scores.tsv` (columns
`assessment_id`, `central_score`; blank means no score), which
`oncotagger_import --out <file> --write-scores` writes. It is read only when
`ONCOTAGGER_EVIDENCE_MIN_SCORE` is set and the file has evidence-class records.
A record without a score (no sidecar, no row, or a blank value) is ignored on its
own, exactly as a NULL `central_score` in MySQL; reuse records and other
producers' records keep their routes. If no evidence-class record has a score,
from either source, the run carries a warning naming the setting (the benchmark
stops instead). Only a sidecar that exists but is malformed or unreadable makes
the file unusable: every gene then gets the normal pipeline, with a run warning.

**Scores.** Within one export each class occupies its own `central_score` band.
In the Dec-3 export: I 0.8–1.0, II 0.6–0.8, IIIa/IIIb 0.4–0.6, IIIc 0.2–0.4,
IV 0–0.1. So the class is the primary filter, and the score only adds
information inside IIIa/IIIb, which is why it applies to the evidence tier
only. The scores are percentile ranks within one export, so a fixed cutoff
means different things in different exports; there is therefore no default
cutoff, and when one is set it is compared only with the live export's own
scores (one row per gene, all from the live export).

**Coverage.** Against OncoKB's gene list, the Dec-3 export gives (figures from
the analysis behind this policy; ACGC does not compute them):

| Genes included | Genes | OncoKB genes covered |
|---|---|---|
| Classes I-II | 1,022 | 41% |
| I-II plus IIIa/IIIb with score >= 0.50 | 3,067 | 67% |
| I-II plus all IIIa/IIIb | 9,682 | 90% |
| Everything except IV | 18,847 | 99% |

With the defaults (reuse I-II, evidence all IIIa/IIIb), 1,022 genes are reused
and about 8,660 more get OncoTagger's papers as evidence.

### Local usage

```bash
# Convert to JSONL (usable as ASSESSMENT_MODE_FILE)
python -m src.pipeline.oncotagger_import \
  --tarball ~/Downloads/oncotagger_outputs_20261101.tar.gz \
  --out oncotagger-assessments-20261101-gene-assessment-1.jsonl

# Also write central_score to <out>.scores.tsv (needed only for ONCOTAGGER_EVIDENCE_MIN_SCORE)
python -m src.pipeline.oncotagger_import \
  --tarball ~/Downloads/oncotagger_outputs_20261101.tar.gz \
  --out oncotagger-assessments-20261101-gene-assessment-1.jsonl --write-scores

# Load into MySQL gene_assessments (staging table + atomic swap)
python -m src.pipeline.oncotagger_import \
  --tarball ~/Downloads/oncotagger_outputs_20261101.tar.gz --load-mysql

# Both in one pass
python -m src.pipeline.oncotagger_import \
  --tarball ~/Downloads/oncotagger_outputs_20261101.tar.gz --load-mysql \
  --out oncotagger-assessments-20261101-gene-assessment-1.jsonl
```

The tarball is first copied to a private temp file (in `ONCOTAGGER_SPOOL_DIR`),
hashed as it is copied, and only that copy is read. Replacing or overwriting the
original during a run therefore cannot change what is converted: the SHA-256 in
the ledger, and the one given to `--accept-large-change`, is always that of the
published bytes.

`--export-date YYYYMMDD` is needed only if the file was renamed. `--out` is
written to a uniquely named temp file beside it and renamed into place only
when complete; with `--load-mysql` only after MySQL has published the export.
The `--write-scores` sidecar is written the same way, after `--out`.
On any failure an existing `--out` file is left untouched. Each run prints a
summary: records written, exact duplicates skipped, retracted PMIDs dropped,
records whose class disagreed with the headline, genes without scores, and
scores.tsv rows for genes not in triage.tsv. A manual `--load-mysql` of an
export older than the live one is refused, and so is one whose gene counts
changed too much (exit 3; see "Size guard" below).

### Sync job

```bash
ONCOTAGGER_SYNC_ENABLED=true DATABRICKS_HOST=... DATABRICKS_CLIENT_ID=... \
DATABRICKS_CLIENT_SECRET=... python -m src.pipeline.oncotagger_sync
```

**"Newest not yet loaded"** means: the live snapshot only moves forward. The job
lists the `oncotagger_outputs_<YYYYMMDD>.tar.gz` files in the directory, drops
those already `done` or `superseded` in `assessment_imports` (a `failed` export
is retried), and walks the rest newest first:

- an export older than the live one is recorded `superseded` **without being
  downloaded**, so a stale export is never downloaded, now or on a later run;
- the first export newer than the live one (or the newest, if nothing is live)
  is downloaded and loaded; the run stops there;
- if none is newer, the job does nothing and exits 0.

The rule is checked again under the load's MySQL named lock, at load start and
right before the swap: if a newer export became live in the meantime (a faster
run of the job), the older one is refused and recorded `superseded`, and the job
still exits 0. The same holds if the download fails after a newer export went
live. A failure record never overwrites `superseded` (or `done`, or a `running`
load).

#### Size guard

Nobody checks the counts before a scheduled load, so a truncated or skewed
export must not go live by itself. Once an export is staged, still under the
load lock and before the swap, its gene counts are compared with the live
OncoTagger rows. The load is refused if any of these changed by more than
`ONCOTAGGER_MAX_CHANGE_FRACTION` (default 0.05, i.e. 5%) of the live count, up
or down:

- **total** genes;
- **strong** genes (Ia-IIb), whose verdicts are reused directly;
- **middle** genes (IIIa-IIIb), whose papers are used as evidence.

The rest (IIIc, IV) is reported as `other` and covered by the total. With no
live rows there is nothing to compare, so the first load is accepted. The
comparison is always with the export live now, so several small changes in a row
can add up to more than the limit, and it sees only counts, not which genes
moved.

A refusal leaves the live rows as they are, drops the staging table, records
the export as `failed` with the old and new counts in
`assessment_imports.error`, and the sync exits 1 (the manual import exits 3).
A `failed` export is retried, so **every daily run downloads the same export,
refuses it again and exits 1** until a newer export arrives or someone accepts
it. That repeat is harmless and keeps the alert visible.

To accept a large change after checking the counts, pass the SHA-256 of that one
file. The refusal message prints it (it is also in `assessment_imports.sha256`):

```bash
# From the sync job
python -m src.pipeline.oncotagger_sync --accept-large-change <SHA256>

# From a downloaded tarball
python -m src.pipeline.oncotagger_import \
  --tarball ~/Downloads/oncotagger_outputs_20261101.tar.gz --load-mysql \
  --accept-large-change <SHA256>
```

On Kubernetes, run the sync command once as a Job made from the CronJob:

```bash
kubectl -n <NAMESPACE> create job oncotagger-accept --from=cronjob/<CRONJOB> \
  --dry-run=client -o json \
  | jq '.spec.template.spec.containers[0].command += ["--accept-large-change", "<SHA256>"]' \
  | kubectl -n <NAMESPACE> create -f -
```

Nothing is remembered: the flag has no effect on a file with any other SHA-256,
including a later export or a new upload under the same name. There is no
switch that turns the guard off.

The sync's JSON summary has `counts`, with `total`, `strong`, `middle` and `other`
`before` (live) and `after` (this export), both when it loaded an export and
when it refused one (`"status": "refused"`). Runs that staged nothing have no
counts to show. The manual import prints `counts` after a load.

Downloads go straight to the workspace Files API on `DATABRICKS_HOST`
(`disable_experimental_files_api_client`), not through presigned cloud-storage
URLs, so the workspace IP access list is the only egress rule the job needs.

It exits 0 when it loaded an export, when nothing is new and when the only
candidates were stale, and exits 1 on failure, including a refusal by the size guard (also recorded in `assessment_imports.error`). Ledger statuses:
`running`, `done`, `failed`, `superseded`. A `running` row left by a load that
died is resolved on the next run: `done` if its rows are live, `superseded` if a
newer export is live (it can never be published), otherwise `failed`. If MySQL
does not confirm the release of the load lock within 5 seconds, or the job is
cancelled while holding it, the job closes that connection (ending the session
frees the lock) instead of reusing it. A draft Kubernetes
CronJob is in
[docs/k8s/oncotagger-sync-cronjob.yaml](docs/k8s/oncotagger-sync-cronjob.yaml).
All of its values are placeholders.

### Admin prerequisites (to be done by an admin; documented only)

1. A Databricks **service principal** in workspace **mode-prod** with
   `USE CATALOG` on `cdsi_prod`, `USE SCHEMA` on `cdsi_prod.oncotagger`, and
   `READ VOLUME` on `cdsi_prod.oncotagger.files`. It needs no SQL warehouse or
   cluster access, because only the Files API is used.
2. The **oncokb-research EKS cluster's NAT egress IPs** added to the Databricks
   workspace **IP access list**. Egress to the workspace host is enough: the
   job does not use presigned cloud-storage URLs.
3. The service principal's **client ID and secret stored in AWS Secrets
   Manager** and exposed to the pod, for example synced into the Kubernetes
   Secret that the CronJob reads as `DATABRICKS_CLIENT_ID` /
   `DATABRICKS_CLIENT_SECRET`.
4. A **MySQL account** for the job on the ACGC database with `SELECT`, `INSERT`,
   `UPDATE`, `CREATE`, `DROP` and `ALTER` on `gene_assessments`,
   `gene_assessments_staging`, `gene_assessments_old` and `assessment_imports`
   (with `ASSESSMENT_DB_TABLE_PREFIX`, the prefixed names). `RENAME TABLE` has no
   privilege of its own: it needs `ALTER` and `DROP` on the table being renamed
   and `CREATE` and `INSERT` on the new name. `CREATE TABLE … LIKE` and the copy
   of other producers' rows need `SELECT` on `gene_assessments`. `GET_LOCK` needs
   no privilege. The annotation service only needs `SELECT` on
   `gene_assessments` (with `ASSESSMENT_MODE_SOURCE=mysql`).

## Benchmark

Run the benchmark with API credits:

```bash
python -m benchmarks.run_benchmark \
  --route local \
  --mode core \
  --output benchmark_report.json \
  --results-csv benchmark_results.csv
```

Run the benchmark locally and skip the SDK judge call:

```bash
python -m benchmarks.run_benchmark \
  --route local \
  --local codex \
  --no-judge \
  --output benchmark_report.json \
  --results-csv benchmark_results.csv
```

`--no-judge` is required for a fully credit-free benchmark run because `benchmarks/judge.py` still uses the Anthropic SDK for LLM-as-judge summary scoring.

Benchmark outputs:

- `--output benchmark_report.json`: metrics, per-gene deltas, optional judge
  results, and the raw `pipeline_result`.
- `--results-csv benchmark_results.csv`: one-row-per-gene CSV generated from the
  same `pipeline_result` used for metric scoring.

## Tests

```bash
pytest
ruff check src benchmarks tests
docker compose --profile local config --quiet
```
