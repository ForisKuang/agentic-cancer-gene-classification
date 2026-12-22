from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator, List, Literal, Mapping, Optional
from urllib.parse import urlsplit

from pydantic import Field, PrivateAttr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Version of the GFO evidence-evaluation prompt and tool schema
# (src/pipeline/fusion_oncogenicity_evidence.py). Together with
# fusion_oncogenicity.RUBRIC_VERSION it forms the classification cache key, so
# bump it whenever the prompt or tool schema changes.
FUSION_GFO_PROMPT_VERSION = "gfo-evidence-v7"

# Version token in the cache keys of all four STRICT (GFO-path) PubMed layers:
# strict ESearch, strict EFetch, strict exact-pair evidence and strict partner
# precedent (src/pipeline/literature.py). Bump it whenever the strict
# validation/acceptance rules change, so payloads cached under older rules are
# never served. Lenient keys do not include it.
FUSION_GFO_STRICT_CACHE_VERSION = "gfo-strict-v5"

# OncoTagger's final classes (triage.tsv headline), strongest first.
ONCOTAGGER_CLASS_ORDER = ("Ia", "Ib", "IIa", "IIb", "IIIa", "IIIb", "IIIc", "IV")


# Setting values that apply only in the current context; see settings_override.
_SETTINGS_OVERRIDES: ContextVar[Optional[Mapping[str, Any]]] = ContextVar(
    "settings_overrides", default=None
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    def __getattribute__(self, name: str) -> Any:
        overrides = _SETTINGS_OVERRIDES.get()
        if overrides is not None and name in overrides:
            return overrides[name]
        return super().__getattribute__(name)

    anthropic_sdk_provider: str = "anthropic"
    anthropic_api_key: str = ""
    oncokb_api_token: str = ""
    ncbi_api_key: str = ""
    oncokbdev_private_access_token: str = ""
    github_repo: str = "oncokb/agentic-cancer-gene-classification"

    synthesis_model: str = "claude-opus-4-7"
    synthesis_fast_model: str = "claude-haiku-4-5-20251001"
    synthesis_model_escalation: bool = True
    synthesis_escalation_min_support_score: float = 0.5
    synthesis_escalation_min_citations: int = 1
    synthesis_escalation_tier2: bool = True
    # When the fast pass's evidence-support score already meets this bar, skip
    # escalation entirely — including the tier2/citations checks below — since
    # a second, slower deep-model call adds latency without adding confidence
    # once the evidence is already this strong.
    synthesis_escalation_sufficient_score: float = 0.75
    core_synthesis_max_tokens: int = 640
    core_synthesis_abstract_chars: int = 500
    core_synthesis_max_papers: int = 6
    core_synthesis_escalation_min_support_score: float = 0.0
    core_synthesis_escalation_tier2: bool = False
    # Core mode already escalates on evidence quality far less than full mode
    # (min_support_score 0.0, tier2 escalation off), so default this high
    # enough that the new short-circuit doesn't change core mode's existing
    # too_few_verified_citations behavior.
    core_synthesis_escalation_sufficient_score: float = 1.01
    selection_model: str = "claude-haiku-4-5-20251001"
    feedback_issue_creation_enabled: bool = True
    # Labels applied to bot-created feedback issues. These are best-effort: if
    # GitHub rejects the labels on creation (e.g. a label doesn't exist in the
    # repo), issue creation is retried once without labels so the feedback is
    # still filed.
    feedback_issue_labels: List[str] = Field(
        default_factory=lambda: ["feedback", "needs-triage"]
    )
    feedback_rate_limit_per_hour: int = Field(default=10, ge=1)
    ui_events_enabled: bool = False
    ui_events_rate_limit_per_minute: int = Field(default=120, ge=1)
    ui_events_metric_flag_keys: str = ""
    # Best-effort check of PMIDs cited in feedback. The check is appended to the
    # issue body; a timeout or any PubMed/HGNC error renders "check unavailable"
    # instead of failing the submission.
    feedback_citation_check_enabled: bool = True
    feedback_citation_check_timeout_seconds: float = 8.0
    feedback_citation_alias_timeout_seconds: float = 2.0
    feedback_citation_max_pmids: int = 5
    feedback_model: str = "claude-haiku-4-5-20251001"
    retrieval_model: str = "claude-haiku-4-5-20251001"

    # Background (fire-and-forget, never blocking annotation) distillation of
    # retrieved abstracts into the permanent pmid_evidence cache — see
    # src/pipeline/pmid_distillation.py and orchestrator.py's _annotate_gene.
    pmid_distillation_enabled: bool = False
    pmid_distillation_model: str = "claude-haiku-4-5-20251001"
    bedrock_synthesis_model: str = ""
    bedrock_synthesis_fast_model: str = ""
    bedrock_selection_model: str = ""
    bedrock_retrieval_model: str = ""
    bedrock_aws_access_key_id: str = ""
    bedrock_aws_secret_access_key: str = ""
    bedrock_aws_session_token: str = ""
    bedrock_aws_default_region: str = ""
    bedrock_aws_profile: str = ""
    bedrock_reverse_proxy: str = ""
    aws_region: str = ""
    aws_default_region: str = ""
    aws_profile: str = ""
    acgc_dev_mode: bool = False
    # Grants every signed-in user admin and enables dev login: local use only
    # (see dev_mode_startup_error).
    agcg_dev_mode: bool = False
    public_app_base_url: str = "https://acgc.oncokb.org"
    # Whether PUBLIC_APP_BASE_URL came from the environment / .env rather than
    # the default above; captured once at construction.
    _public_app_base_url_configured: bool = PrivateAttr(default=False)

    @model_validator(mode="after")
    def record_configured_base_url(self) -> "Settings":
        self._public_app_base_url_configured = "public_app_base_url" in self.model_fields_set
        return self
    pubmed_max_results: int = 50
    # Shared per-gene budget for partner queries in retrieval and freshness probes.
    pubmed_max_partner_queries: int = Field(default=8, ge=1)
    fusion_evidence_max_results: int = 20
    fusion_evidence_cache_ttl_seconds: int = 604800
    fusion_evidence_concurrency: int = 2
    fusion_partner_evidence_max_results: int = 20
    fusion_partner_evidence_cache_ttl_seconds: int = 604800
    min_papers_for_strong_association: int = 4
    max_papers_for_synthesis: int = 8
    max_citations_per_annotation: int = 8
    annotation_gene_concurrency: int = 3
    llm_concurrency: int = 2
    pubmed_staged_retrieval: bool = True
    selection_llm_threshold: int = 24

    # Composite pre-ranking heuristic, applied to the deduplicated retrieval pool
    # before the Haiku citation selection pass. Four signals combined into a
    # weighted average (weights renormalized per-paper over whichever signals
    # actually apply — e.g. fusion co-occurrence is skipped for standalone genes).
    citation_score_query_tier_weight: float = 0.30
    citation_score_fusion_cooccurrence_weight: float = 0.20
    citation_score_recency_weight: float = 0.15
    citation_score_publication_type_weight: float = 0.35
    # Recency decays as 0.5 ** (age_years / half_life) — larger relaxes the decay
    # for genes whose key literature skews older.
    citation_score_recency_half_life_years: float = 8.0
    # How many extra review-leaning papers (from the context-weighted ranking) to
    # merge into the citation-ranked candidate pool as background-framing support.
    citation_score_review_supplement_count: int = 2

    # Publication-type weight tables. "citation" favors original research, for the
    # candidate pool synthesis draws verified PMID citations from. "context" favors
    # reviews/meta-analyses, for the small supplement used only for summary framing.
    citation_score_pubtype_trial_weight: float = 1.0
    citation_score_pubtype_comparative_weight: float = 0.85
    citation_score_pubtype_original_research_weight: float = 0.8
    citation_score_pubtype_meta_analysis_weight: float = 0.6
    citation_score_pubtype_case_report_weight: float = 0.5
    citation_score_pubtype_review_weight: float = 0.4
    citation_score_pubtype_editorial_weight: float = 0.2
    # PubMed-indexed bioRxiv/medRxiv preprints (PublicationType "Preprint") have
    # not been peer reviewed. Applied as a cap on whatever study-design weight the
    # record otherwise earns, so a preprint never outranks the equivalent
    # peer-reviewed paper; sits at case-report level, below original research.
    citation_score_pubtype_preprint_weight: float = 0.5

    context_score_pubtype_review_weight: float = 1.0
    context_score_pubtype_meta_analysis_weight: float = 0.9
    context_score_pubtype_trial_weight: float = 0.6
    context_score_pubtype_comparative_weight: float = 0.6
    context_score_pubtype_original_research_weight: float = 0.5
    context_score_pubtype_case_report_weight: float = 0.3
    context_score_pubtype_editorial_weight: float = 0.15
    context_score_pubtype_preprint_weight: float = 0.3
    curation_reevaluate_max_pmids: int = Field(default=50, ge=1)
    curation_reevaluate_max_inflight_jobs: int = Field(default=2, ge=1)
    annotate_max_inputs: int = Field(
        default=50, ge=1,
        description="Maximum inputs per annotation or fusion-evidence request (ANNOTATE_MAX_INPUTS).",
    )
    # Async job status snapshots (annotation, enrichment, gene-query and
    # fusion-evidence jobs) expire this long after the job's last update.
    # Unset means 24h; see src.job_store.job_ttl_seconds().
    job_ttl_seconds: Optional[int] = None
    # Deprecated: used for every job kind only when JOB_TTL_SECONDS is unset.
    annotation_job_ttl_seconds: Optional[int] = None
    # Max entries accepted per gene query API request (POST /v1/genes/query[/jobs]).
    gene_query_max_genes: int = 50

    redis_url: str = "redis://localhost:6379/0"
    redis_cache_ttl_seconds: int = 86400

    # Redis Sentinel (master/replica with automatic failover). When enabled,
    # takes over from redis_url entirely for cache connections.
    redis_sentinel_enabled: bool = False
    redis_sentinel_hosts: str = ""  # comma-separated host:port, e.g. "sentinel-0:26379,sentinel-1:26379"
    redis_sentinel_master_set: str = "mymaster"
    redis_sentinel_password: str = ""

    gene_cache_enabled: bool = True
    gene_cache_oncokb_check_days: int = 90
    gene_cache_high_support_days: int = 60
    gene_cache_medium_support_days: int = 30
    gene_cache_low_support_days: int = 14
    gene_cache_final_annotation_days: int = 180
    gene_cache_high_support_threshold: float = 0.8
    gene_cache_medium_support_threshold: float = 0.5
    gene_cache_freshness_pmids: int = 20

    # Assessment mode (docs/gene-assessment-format.md): reuse an external
    # rule-based gene assessment (e.g. OncoTagger) for the verdict and only
    # write the rationale. Default OFF; when off the file is never read and
    # the pipeline is unchanged.
    assessment_mode_enabled: bool = False
    assessment_mode_file: str = ""
    assessment_mode_rationale_model: str = "claude-haiku-4-5-20251001"
    assessment_mode_max_papers: int = Field(default=15, ge=1, le=100)
    assessment_mode_require_full_blinding: bool = True
    # Comma-separated producer names (e.g. "oncotagger") whose records may pass
    # the blinding gate above with provenance.blinding_mode "unknown". A
    # deliberate trust decision, per producer: OncoTagger records its blinding
    # as "unknown" (the export does not say), but its triage is rule-based.
    # Empty (default): nothing changes. Never admits another producer, and
    # never any blinding_mode other than "all_curated_blinded" or "unknown".
    assessment_mode_allow_unknown_blinding_producers: str = ""
    assessment_mode_allow_synthetic: bool = False
    # Where assessment mode reads records: "file" (ASSESSMENT_MODE_FILE) or
    # "mysql" (the gene_assessments table, rows of ASSESSMENT_MODE_DB_PRODUCER),
    # which falls back to ASSESSMENT_MODE_FILE when the table is unreadable or empty.
    assessment_mode_source: Literal["file", "mysql"] = "file"
    assessment_mode_db_producer: str = "oncotagger"
    # OncoTagger class policy (src/pipeline/oncotagger_policy.py), applied only
    # to producer "oncotagger" records, from gene_assessments or a file alike.
    # By the exact headline:
    # - at or above ONCOTAGGER_REUSE_MIN_CLASS: REUSE (assessment mode adopts
    #   OncoTagger's verdict and only writes the rationale);
    # - below it, at or above ONCOTAGGER_EVIDENCE_MIN_CLASS (and, if set,
    #   central_score >= ONCOTAGGER_EVIDENCE_MIN_SCORE): EVIDENCE (its papers
    #   join ACGC's candidate pool; ACGC decides the class itself);
    # - anything else: IGNORE (no effect at all).
    oncotagger_reuse_min_class: str = "IIb"
    oncotagger_evidence_min_class: str = "IIIb"
    # None/unset: no score filter. Scores are percentile ranks within one
    # export; each gene's row is compared only within its own export. An
    # assessment file needs its <file>.scores.tsv sidecar for this filter.
    oncotagger_evidence_min_score: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    # Prefix for the gene_assessments / assessment_imports tables
    # (src/pipeline/assessment_store.py); empty in production.
    assessment_db_table_prefix: str = ""

    # OncoTagger export sync (python -m src.pipeline.oncotagger_sync). Default
    # OFF. Pulls the newest oncotagger_outputs_<YYYYMMDD>.tar.gz from a Unity
    # Catalog volume through the Databricks Files API (OAuth M2M service
    # principal) and loads it into gene_assessments.
    oncotagger_sync_enabled: bool = False
    oncotagger_export_dir: str = "/Volumes/cdsi_prod/oncotagger/files/runs/exports"
    # Where the sync and the manual import spool the compressed export while it
    # is converted ("" = system temp).
    oncotagger_spool_dir: str = ""
    # Size guard of every gene_assessments load (sync job and manual import;
    # src/pipeline/assessment_store.py): refuse an export whose total, strong
    # (Ia-IIb) or middle (IIIa-IIIb) gene count differs from the live one by
    # more than this fraction, up or down. Capped at 0.5 so that it cannot be
    # used to switch the guard off: a large change is accepted per file, with
    # --accept-large-change <sha256>.
    oncotagger_max_change_fraction: float = Field(default=0.05, ge=0.0, le=0.5)
    databricks_host: str = ""
    databricks_client_id: str = ""
    databricks_client_secret: str = ""

    mysql_host: str = "localhost"
    mysql_port: int = 3306
    mysql_user: str = "acgc"
    mysql_password: str = ""
    mysql_database: str = "acgc"
    mysql_pool_minsize: int = Field(default=1, ge=0)
    mysql_pool_maxsize: int = Field(default=10, ge=1)
    mysql_pool_recycle_seconds: int = Field(default=3600, ge=-1)

    @field_validator("mysql_pool_recycle_seconds")
    @classmethod
    def validate_mysql_pool_recycle_seconds(cls, value: int) -> int:
        if value == 0:
            raise ValueError("MYSQL_POOL_RECYCLE_SECONDS must be -1 or at least 1")
        return value

    @model_validator(mode="after")
    def validate_oncotagger_class_policy(self) -> "Settings":
        floors = {
            "ONCOTAGGER_REUSE_MIN_CLASS": self.oncotagger_reuse_min_class,
            "ONCOTAGGER_EVIDENCE_MIN_CLASS": self.oncotagger_evidence_min_class,
        }
        for name, value in floors.items():
            if value not in ONCOTAGGER_CLASS_ORDER:
                raise ValueError(
                    f"{name}={value!r} is not an OncoTagger class; "
                    f"expected one of {', '.join(ONCOTAGGER_CLASS_ORDER)}"
                )
        reuse = ONCOTAGGER_CLASS_ORDER.index(self.oncotagger_reuse_min_class)
        evidence = ONCOTAGGER_CLASS_ORDER.index(self.oncotagger_evidence_min_class)
        if evidence < reuse:
            raise ValueError(
                f"ONCOTAGGER_EVIDENCE_MIN_CLASS={self.oncotagger_evidence_min_class} is above "
                f"ONCOTAGGER_REUSE_MIN_CLASS={self.oncotagger_reuse_min_class}; the evidence floor "
                "must be at or below the reuse floor"
            )
        return self

    @model_validator(mode="after")
    def validate_mysql_pool_sizes(self) -> "Settings":
        if self.mysql_pool_minsize > self.mysql_pool_maxsize:
            raise ValueError("MYSQL_POOL_MINSIZE must be <= MYSQL_POOL_MAXSIZE")
        return self

    # Alternative to MYSQL_HOST/MYSQL_PORT: a JDBC-style connection string
    # (e.g. "jdbc:mysql://host:3306"), as used by this org's shared RDS
    # secrets. When set, host/port are parsed from it and take precedence
    # over MYSQL_HOST/MYSQL_PORT. DB_USERNAME/DB_PASSWORD similarly take
    # precedence over MYSQL_USER/MYSQL_PASSWORD when set. MYSQL_DATABASE
    # is unaffected — a JDBC URL identifies a server, not a database.
    # Its query string is honoured, not dropped: `?sslMode=VERIFY_IDENTITY`
    # (or VERIFY_CA/REQUIRED, all fully verified) turns on MySQL TLS with the
    # baked RDS bundle; an unsupported parameter fails startup. See
    # src/mysql_tls.py (resolve_mysql_tls) for the full rules.
    db_url: str = ""
    db_username: str = ""
    db_password: str = ""

    # Optional verified TLS for MySQL: path to a PEM CA bundle (e.g. the RDS
    # global bundle, /app/certs/rds-global-bundle.pem in the image). When set,
    # connections require TLS with certificate + hostname verification and a
    # server not offering TLS is refused before authentication. It also picks
    # the bundle when DB_URL's sslMode requests TLS, and a URL saying
    # sslMode=DISABLED can't turn it off. Empty (the default) leaves TLS to
    # DB_URL's sslMode (off when absent). Never read this directly to decide
    # TLS: use src.mysql_tls.mysql_connection_kwargs / effective_mysql_tls.
    mysql_ssl_ca: str = ""

    # Upper bound on how long startup schema changes to `runs` wait for the
    # table's metadata lock. On timeout the app starts without them (see
    # RunStore._ensure_runs_schema) instead of stalling behind long queries.
    runs_ddl_lock_wait_timeout_seconds: int = Field(default=10, ge=1)

    fusion_annotation_api_enabled: bool = False
    fusion_annotation_api_base_url: str = ""
    fusion_annotation_api_timeout_seconds: float = 15.0
    fusion_context_cache_ttl_seconds: int = 604800
    fusion_gfo_readthrough_cutoff_bp: int = Field(default=200_000, ge=0)
    fusion_gfo_readthrough_half_life_bp: int = Field(default=200_000, gt=0)
    # Experimental VICC GFO oncogenicity scoring, computed per fusion inside the
    # background fusion-evidence job. Needs the fusion-annotation API above;
    # when that is disabled each fusion gets an unscored result with a reason.
    fusion_gfo_scoring_enabled: bool = False
    fusion_gfo_cache_ttl_seconds: int = 604800
    fusion_gfo_max_tokens: int = Field(default=4096, gt=0)
    # Strict PubMed lookups on the GFO scoring path: an incomplete response (a
    # search page short of its reported count, or a fetch missing requested
    # PMIDs) is retried this many times with exponential backoff, then accepted
    # as EMPTY ("no result") and cached for fusion_gfo_incomplete_ttl_seconds, with a
    # warning on the classification. Hard failures are never cached.
    fusion_gfo_incomplete_retries: int = Field(default=2, ge=0)
    fusion_gfo_incomplete_backoff_seconds: float = Field(default=0.5, ge=0)
    fusion_gfo_incomplete_ttl_seconds: int = Field(default=86400, gt=0)

    # Offline CIViC accepted-only snapshot index. Default-off; when disabled,
    # the app does not import or open the index and behavior is byte-identical.
    civic_evidence_enabled: bool = False
    civic_index_path: str = "data/civic/civic_01-Dec-2026.sqlite"

    # Optional: OpenEvidence clinical-guideline / trial evidence lookup.
    # Off by default. When enabled, the UI renders an independent, on-demand
    # card per gene from GET /v1/genes/{gene}/openevidence (see main.py) —
    # never part of core gene annotation or the synthesis prompt, and its
    # citations are never treated as verified PMIDs. Live (uncached) calls
    # require org-provisioned API access (Order Form) — see
    # github.com/oncokb/oe-api-exp; already-cached results are served without
    # a key. Leave disabled until access, pricing, rate limits, and
    # redistribution rights are confirmed.
    openevidence_enabled: bool = False
    openevidence_api_key: str = ""
    openevidence_base_url: str = "https://api.openevidence.com"
    # Lower latency: benchmarks/openevidence_osler_vs_darwin_report.md (PR #103).
    openevidence_model: str = "osler"
    # A live-verified smoke test against the real API took ~220s and still
    # hadn't finished a single moderately complex clinical question — 60s is
    # a more realistic floor than the old 30s default, but OpenEvidence may
    # still frequently exceed even this for complex questions. That's an
    # accepted tradeoff: this lookup is explicitly best-effort/supplementary
    # (the sidecar endpoint returns {"available": false} on failure), a
    # timeout is not retried (see openevidence.py's
    # _is_transient_openevidence_error), and it never blocks or fails the core
    # gene annotation either way.
    openevidence_timeout_seconds: float = 60.0
    openevidence_cache_ttl_seconds: int = 604800
    # Concurrency for benchmarks/warm_openevidence_cache.py, deliberately
    # independent of ANNOTATION_GENE_CONCURRENCY — an offline warmup pass is
    # not live annotation traffic and can safely fan out wider than the
    # semaphore that gates concurrent per-gene annotation requests.
    openevidence_warmup_concurrency: int = 5
    # Currently unused. It was the cooldown for the pre-sidecar
    # OpenEvidence-freshness-driven re-synthesis, which no longer exists now
    # that OpenEvidence is served only by the on-demand sidecar endpoint.
    # Kept so existing deployments that set
    # OPENEVIDENCE_REFRESH_COOLDOWN_SECONDS still load unchanged.
    openevidence_refresh_cooldown_seconds: int = 900
    # Caps concurrent live OpenEvidence calls across ALL requests to
    # GET /v1/genes/{gene}/openevidence (see main.py). Without this, a single
    # batch-result page can fire one call per rendered gene card the moment
    # it loads — e.g. 20 concurrent 130-185s calls — with nothing left to
    # throttle it, since OpenEvidence is not part of annotation_gene_concurrency's
    # gated critical path (see orchestrator.py's _annotate_gene).
    openevidence_sidecar_concurrency: int = 3
    # "Pending + poll" sidecar (see GET /v1/genes/{gene}/openevidence). A cold
    # OpenEvidence call (~90-290s) can outlive the prod ingress's 300s request
    # timeout, so a cache miss starts the lookup in the background and answers
    # "pending" instead of holding the request open.
    # How long a cache-miss request waits for the background lookup before
    # answering "pending" (a fast lookup/failure still answers inline).
    openevidence_sidecar_pending_wait_seconds: float = 2.0
    # retry_after_seconds / Retry-After hint sent with a "pending" answer.
    openevidence_sidecar_retry_after_seconds: int = 10
    # TTL of the Redis "lookup in flight" marker that dedupes lookups across
    # workers/pods. Longer than the slowest expected call (EGFR took 282s in
    # prod) but short enough that a pod dying mid-call can't wedge a key.
    openevidence_sidecar_inflight_ttl_seconds: int = 600
    # How long a failed lookup answers "failed" (without re-calling the paid
    # API) before a new request may retry it. Failed answers are never cached.
    openevidence_sidecar_failed_ttl_seconds: int = 300
    # Overall wall-clock budget for one background lookup's upstream call
    # (queue time behind openevidence_sidecar_concurrency excluded); a lookup
    # past it answers "failed". openevidence_timeout_seconds is only a
    # per-read inactivity timeout, so a trickling stream needs this cap. It
    # is never applied below openevidence_timeout_seconds x 1.25 (see main.py's
    # _openevidence_sidecar_lookup_budget_seconds), and the in-flight lease is
    # heartbeat-renewed throughout, so it may exceed the lease TTL. Keep it
    # below the UI's 20-minute polling deadline (OPENEVIDENCE_POLL.totalCapMs
    # in app.js), or the card gives up before the lookup does.
    openevidence_sidecar_lookup_timeout_seconds: float = 900.0

    # Authentication & SSO Settings
    auth_enabled: bool = False
    auth_secret_key: str = ""
    auth_cookie_name: str = "agcg_session"
    auth_session_ttl_seconds: int = 604800  # 7 days
    allowed_email_domains: str = "mskcc.org,openevidence.com"
    allowed_emails: str = ""  # Optional comma-separated list of individual authorized emails
    additional_allowed_emails: str = ""  # Individual email exceptions to the allowlists
    # Deadline for reading admin-managed external access grants; on timeout
    # DB grants are not honored (ADDITIONAL_ALLOWED_EMAILS still is).
    external_grants_refresh_timeout_seconds: float = Field(default=2.0, gt=0, le=30)
    # Hard limit on the grants read itself (connect + query, client and
    # server side); past it the read is cancelled and retried after a backoff.
    external_grants_read_timeout_seconds: float = Field(default=10.0, gt=0, le=120)
    google_client_id: str = ""
    google_client_secret: str = ""
    google_redirect_uri: str = ""  # If left empty, computed from request or public_app_base_url
    dev_login_enabled: bool = False  # Allows mock SSO login during local development/testing

    # Enterprise SAML & SSO Settings
    saml_enabled: bool = False
    saml_sp_entity_id: str = ""  # If empty, defaults to {PUBLIC_APP_BASE_URL}/auth/saml/metadata
    saml_idp_sso_url: str = ""  # IdP Single Sign-On HTTP-POST / Redirect URL
    saml_idp_entity_id: str = ""  # IdP Issuer / Entity ID
    saml_allowed_groups: str = ""  # Comma-separated list of required SAML groups (optional)
    saml_admin_groups: str = ""  # Groups that map to the "admin" role

    # Keycloak OIDC & PingID SSO Settings (via keycloak.oncokb.org)
    keycloak_url: str = "https://keycloak.oncokb.org"
    keycloak_realm: str = "oncokb-public"
    keycloak_client_id: str = ""
    keycloak_client_secret: str = ""
    keycloak_ping_idp_alias: str = "msk-ping"
    keycloak_redirect_uri: str = ""  # If left empty, computed from request or public_app_base_url
    keycloak_allowed_roles: str = ""  # Optional comma-separated list of required Keycloak roles
    keycloak_admin_roles: str = ""  # Keycloak roles that map to "admin" role

    # JIT (Just-In-Time) Provisioning Settings
    jit_provisioning_enabled: bool = True
    # Role for new users with the redis user store (viewer, curator or admin);
    # the mysql store always starts new users as viewers. Curator is granted
    # by an admin on /admin/users, never derived from IdP groups.
    jit_default_role: str = "viewer"
    jit_require_admin_approval: bool = False  # If True, new JIT users start in pending status

    # Where sign-in and per-request permission checks read user records:
    # "redis" (agcg:user:<email>, the default) or "mysql" (the users table).
    # With "mysql", new users start as active viewers (pending if
    # JIT_REQUIRE_ADMIN_APPROVAL) and sign-in never changes an existing role.
    user_store_backend: Literal["redis", "mysql"] = "redis"
    # Comma-separated emails made admin once (at startup or sign-in) when
    # USER_STORE_BACKEND=mysql; never re-granted after an admin removes it.
    bootstrap_admin_emails: str = ""

    # ACGC API keys (scripted access: `Authorization: Bearer acgc_...`)
    api_key_rate_limit_per_minute: int = Field(default=60, ge=1)  # Per-key request budget
    api_key_max_expires_in_days: int = Field(default=365, ge=1)  # Upper bound for expires_in_days
    api_key_last_used_update_seconds: int = Field(default=60, ge=0)  # Throttle for last_used_at writes

    @property
    def keycloak_enabled(self) -> bool:
        return bool(self.keycloak_url.strip() and self.keycloak_client_id.strip())

    @property
    def assessment_mode_allow_unknown_blinding_producers_list(self) -> List[str]:
        value = self.assessment_mode_allow_unknown_blinding_producers
        return [p.strip() for p in value.split(",") if p.strip()]

    @property
    def keycloak_allowed_roles_list(self) -> List[str]:
        if not self.keycloak_allowed_roles:
            return []
        return [r.strip() for r in self.keycloak_allowed_roles.split(",") if r.strip()]

    @property
    def keycloak_admin_roles_list(self) -> List[str]:
        if not self.keycloak_admin_roles:
            return []
        return [r.strip() for r in self.keycloak_admin_roles.split(",") if r.strip()]

    @property
    def allowed_domains_list(self) -> List[str]:
        if not self.allowed_email_domains:
            return []
        return [d.strip().lower() for d in self.allowed_email_domains.split(",") if d.strip()]

    @property
    def allowed_emails_list(self) -> List[str]:
        if not self.allowed_emails:
            return []
        return [e.strip().lower() for e in self.allowed_emails.split(",") if e.strip()]

    @property
    def additional_allowed_emails_list(self) -> List[str]:
        if not self.additional_allowed_emails:
            return []
        return [e.strip().lower() for e in self.additional_allowed_emails.split(",") if e.strip()]

    @property
    def bootstrap_admin_emails_list(self) -> List[str]:
        if not self.bootstrap_admin_emails:
            return []
        return [e.strip().lower() for e in self.bootstrap_admin_emails.split(",") if e.strip()]

    @property
    def saml_allowed_groups_list(self) -> List[str]:
        if not self.saml_allowed_groups:
            return []
        return [g.strip() for g in self.saml_allowed_groups.split(",") if g.strip()]

    @property
    def saml_admin_groups_list(self) -> List[str]:
        if not self.saml_admin_groups:
            return []
        return [g.strip() for g in self.saml_admin_groups.split(",") if g.strip()]

    log_level: str = "INFO"

    datadog_metrics_enabled: bool = False
    datadog_metrics_namespace: str = "acgc"
    # Left blank by default so the DogStatsd client falls through to its own
    # DD_DOGSTATSD_URL/DD_AGENT_HOST/DD_DOGSTATSD_PORT env var detection —
    # which is what actually resolves to the Datadog Agent in this cluster
    # (a Unix domain socket injected by the admission controller, not a
    # UDP host:port). Only set these to override that with a fixed target.
    datadog_statsd_host: str = ""
    datadog_statsd_port: int = 0
    datadog_user_id_header: str = "x-user-id"
    datadog_tag_user_metrics: bool = True
    # Fixed, low-cardinality watchlist for per-gene latency breakdowns.
    # Tagging gene.total_duration_ms with the raw gene symbol would make it a
    # high-cardinality custom metric (one tag value per unique gene queried);
    # bucketing to this list plus "other" keeps cardinality bounded while still
    # surfacing latency for the recurrent fusion partners that matter most.
    datadog_gene_latency_watchlist: str = (
        "ALK,ROS1,RET,NTRK1,NTRK2,NTRK3,BRAF,EGFR,MET,FGFR1,FGFR2,FGFR3,"
        "ABL1,KMT2A,ETV6,EWSR1,TMPRSS2,ERG,PAX3,PAX7,FOXO1,DDIT3,NUTM1,BCR"
    )


# PUBLIC_APP_BASE_URL hosts that count as a local deployment.
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})


def dev_mode_startup_error(config: Settings) -> Optional[str]:
    """Why the app must refuse to start with AGCG_DEV_MODE on, or None.

    Dev mode makes every signed-in user an admin, so it's only allowed when
    PUBLIC_APP_BASE_URL is absent (not provided at all) or names a local host
    (localhost, 127.0.0.1, ::1, 0.0.0.0; any scheme or port). A base URL
    whose host can't be parsed is treated as non-local, and so is one
    provided but blank: the app then takes its public URL from each request.
    """
    if not config.agcg_dev_mode or not config._public_app_base_url_configured:
        return None
    url = config.public_app_base_url.strip()
    if not url:
        return (
            "Refusing to start: AGCG_DEV_MODE is on, which grants every signed-in user admin "
            "privileges, and PUBLIC_APP_BASE_URL is set but blank, so the public URL would come "
            "from each request's host. Unset AGCG_DEV_MODE for deployed environments, or set "
            "PUBLIC_APP_BASE_URL to a localhost URL (or leave it out entirely) for local development."
        )
    try:
        host = urlsplit(url if "://" in url else f"//{url}").hostname
    except ValueError:
        host = None
    if host in _LOCAL_HOSTS:
        return None
    return (
        f"Refusing to start: AGCG_DEV_MODE is on, which grants every signed-in user admin "
        f"privileges, but PUBLIC_APP_BASE_URL points at a non-local host ({host or url!r}). "
        "Unset AGCG_DEV_MODE for deployed environments, or point PUBLIC_APP_BASE_URL at "
        "localhost for local development."
    )


settings = Settings()


@contextmanager
def settings_override(values: Mapping[str, Any]) -> Iterator[None]:
    """Read ``settings`` with ``values`` inside this block, for the caller only.

    Nothing shared is changed: the values live in a ContextVar, so code the block
    awaits, and tasks and ``asyncio.to_thread`` calls it starts, see them, while
    work running concurrently in other tasks does not. Used by the benchmarks
    (benchmarks/assessment_arms.py), never by the service.
    """
    for name in values:
        getattr(settings, name)  # AttributeError for a name that is not a setting
    token = _SETTINGS_OVERRIDES.set({**(_SETTINGS_OVERRIDES.get() or {}), **values})
    try:
        yield
    finally:
        _SETTINGS_OVERRIDES.reset(token)
