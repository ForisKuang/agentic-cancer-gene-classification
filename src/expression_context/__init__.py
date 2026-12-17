"""Optional, removable expression-context module.

Surfaces (gene, TCGA cancer type) pairs where RNA-seq expression is
significantly enriched in that tumor type (precomputed by ``expression_stats/``
and published as GitHub release bundles) AND the literature characterizes the
gene there (literature gate). Also serves the "Expression stats" page.

ACGC uses exactly one entry point, from ``src/main.py``::

    register_expression_context(app)

With ``EXPRESSION_CONTEXT_ENABLED`` unset/false this is a no-op: no routes,
no page or nav entry, no tables, no outbound calls (GitHub included), no
startup work, and the rest of the module is not even imported. Curator sample
uploads (``sample_runs/``) additionally need ``EXPRESSION_CONTEXT_SAMPLES_ENABLED``. See
``REMOVAL.md`` to delete the feature and ``docs/expression-context.md`` for the
design.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Any, Awaitable, Callable, Optional

from src.expression_context.settings import ExpressionContextSettings

logger = logging.getLogger(__name__)

ServiceFactory = Callable[[Any, ExpressionContextSettings], Awaitable[Any]]
# (app, settings, the module's service) -> the sample-runs service.
SamplesFactory = Callable[[Any, ExpressionContextSettings, Any], Awaitable[Any]]

__all__ = ["ExpressionContextSettings", "register_expression_context"]


async def _default_service_factory(app: Any, settings: ExpressionContextSettings) -> Any:
    from src.expression_context.bundle_loader import BundleRefresher
    from src.expression_context.bundle_store import MySQLBundleStore
    from src.expression_context.catalog import StatsCatalog
    from src.expression_context.github_releases import ReleasesClient
    from src.expression_context.lease import VerdictLease
    from src.expression_context.literature_gate import TumorSpecificGate
    from src.expression_context.models import JobRecord
    from src.expression_context.redis_client import ModuleRedis
    from src.expression_context.service import ExpressionContextService
    from src.expression_context.store import MySQLExpressionContextStore
    from src.job_store import JobStore

    store = await MySQLExpressionContextStore.create(maxsize=settings.mysql_pool_maxsize)
    bundles = MySQLBundleStore(store.pool)
    try:
        await store.ensure_schema()
        await bundles.ensure_schema()
    except BaseException:
        await store.close()
        raise
    redis = ModuleRedis(redis_url=settings.redis_url)  # one lazily-built client, shared
    catalog = StatsCatalog(bundles, cache_seconds=settings.active_bundle_cache_seconds)
    releases = ReleasesClient(settings)
    refresher = BundleRefresher(
        settings, bundles=bundles, releases=releases, on_activated=catalog.invalidate
    )
    return ExpressionContextService(
        catalog=catalog,
        gate=TumorSpecificGate(
            model=settings.judge_model or None,
            max_papers=settings.judge_max_papers,
            abstract_chars=settings.judge_abstract_chars,
        ),
        store=store,
        jobs=JobStore("expression_context", JobRecord),
        literature_concurrency=settings.literature_concurrency,
        verdict_ttl_days=settings.verdict_ttl_days,
        history_max_limit=settings.history_max_limit,
        lease=VerdictLease(ttl_seconds=settings.lease_ttl_seconds, redis=redis),
        lease_wait_seconds=settings.lease_wait_seconds,
        lease_poll_seconds=settings.lease_poll_seconds,
        refresher=refresher,
        closers=[releases.aclose, bundles.close],
        releases_repo=settings.releases_repo,
        pinned_bundle_tag=settings.pinned_bundle_tag,
    )


async def _default_samples_factory(app: Any, settings: ExpressionContextSettings, service: Any) -> Any:
    from src.expression_context.sample_analysis.reference import ReferenceProvider
    from src.expression_context.sample_analysis.runner import SampleAnalysisRunner
    from src.expression_context.sample_analysis.store import MySQLAnalysisStore
    from src.expression_context.sample_runs.gene_map import MySQLGeneMapSource
    from src.expression_context.sample_runs.service import SampleRunService
    from src.expression_context.sample_runs.storage import SampleStorage
    from src.expression_context.sample_runs.store import MySQLSampleRunStore

    pool = service.store.pool  # the module's pool; owned and closed by the service
    store = MySQLSampleRunStore(pool)
    await store.ensure_schema()
    storage = SampleStorage(settings.samples_dir)
    return SampleRunService(
        store=store,
        storage=storage,
        analysis=SampleAnalysisRunner(
            runs=store,
            store=MySQLAnalysisStore(pool),
            storage=storage,
            reference=ReferenceProvider(settings.samples_reference_dir),
            concurrency=settings.samples_analysis_concurrency,
        ),
        catalog=service.catalog,
        gene_maps=MySQLGeneMapSource(pool),
        max_upload_bytes=settings.samples_max_upload_bytes,
        max_decompressed_bytes=settings.samples_max_expanded_bytes,
        min_mapped_genes=settings.samples_min_mapped_genes,
        retention_days=settings.samples_retention_days,
    )


def register_expression_context(
    app: Any,
    *,
    settings: Optional[ExpressionContextSettings] = None,
    service_factory: Optional[ServiceFactory] = None,
    samples_factory: Optional[SamplesFactory] = None,
) -> bool:
    """Mount the module on ``app`` if enabled. Returns whether it was mounted."""
    settings = settings or ExpressionContextSettings()
    if not settings.enabled:
        return False

    from src.expression_context.router import STATE_ATTR, router
    from src.expression_context.web import NavLinkMiddleware, page_router

    factory = service_factory or _default_service_factory
    app.include_router(router)
    app.include_router(page_router)
    if settings.samples_enabled:
        from src.expression_context.sample_analysis.router import router as analysis_router
        from src.expression_context.sample_runs.router import router as samples_router

        from src.expression_context.sample_impact.router import router as impact_router

        app.state.impact_oncokb_enabled = settings.impact_oncokb_enabled
        app.include_router(impact_router)
        app.include_router(samples_router)
        app.include_router(analysis_router)
    app.add_middleware(NavLinkMiddleware, nav_tab_enabled=settings.nav_tab_enabled)

    inner_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(app_: Any):
        async with inner_lifespan(app_) as state:
            service = await factory(app_, settings)
            setattr(app_.state, STATE_ATTR, service)
            samples = None
            if settings.samples_enabled:
                from src.expression_context.sample_runs import SAMPLES_STATE_ATTR

                try:
                    samples = await (samples_factory or _default_samples_factory)(
                        app_, settings, service
                    )
                except BaseException:
                    setattr(app_.state, STATE_ATTR, None)
                    await service.aclose()
                    raise
                setattr(app_.state, SAMPLES_STATE_ATTR, samples)
                samples.start()  # retention purge, when configured
            start = getattr(service, "start", None)
            if callable(start):
                start()  # background bundle refresher; first check runs now
            logger.info(
                "Expression context enabled (bundles from %s%s)",
                settings.releases_repo,
                f", pinned to {settings.pinned_bundle_tag}" if settings.pinned_bundle_tag else "",
            )
            try:
                yield state
            finally:
                setattr(app_.state, STATE_ATTR, None)
                if samples is not None:
                    setattr(app_.state, SAMPLES_STATE_ATTR, None)
                    await samples.aclose()
                await service.aclose()

    app.router.lifespan_context = lifespan
    return True
