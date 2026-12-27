import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware

from app import APP_VERSION
from app.api.v1.router import api_v1_router
from app.core.auth import Actor
from app.core.config import Settings, get_settings, validate_production_security
from app.core.logging import configure_logging
from app.core.middleware import RateLimitMiddleware, SecurityHeadersMiddleware
from app.core.telemetry import refresh_live_metrics, render_prometheus_metrics
from app.db.session import build_engine, build_session_factory, ensure_db_initialized
from app.llm.router import LLMRouter
from app.seed.demo_data import seed_demo_dataset


@asynccontextmanager
async def _lifespan(application: FastAPI) -> AsyncIterator[None]:
    await ensure_db_initialized(application)
    cfg: Settings = application.state.settings
    if cfg.seed_demo_data:
        async with application.state.session_factory() as session:
            await seed_demo_dataset(
                session,
                llm_router=application.state.llm_router,
                settings=cfg,
                actor=Actor(
                    email="system-seed@acme-insops.local",
                    role="admin",
                    auth_method="lifespan",
                ),
                reset=False,
            )
    try:
        yield
    finally:
        await application.state.db_engine.dispose()


def create_app(settings_override: Settings | None = None) -> FastAPI:
    """Construct and configure the FastAPI application."""
    cfg = settings_override or get_settings()
    configure_logging(cfg.log_level, cfg.app_env)
    validate_production_security(cfg)

    engine = build_engine(cfg.database_url)
    session_factory = build_session_factory(engine)

    application = FastAPI(
        title=cfg.app_name,
        version=APP_VERSION,
        description=(
            "Open-source, self-hosted AI insurance operations platform for policy intake, "
            "claims triage, coverage verification, and underwriting support workflows."
        ),
        lifespan=_lifespan,
    )
    application.state.settings = cfg
    application.state.db_engine = engine
    application.state.session_factory = session_factory
    application.state.db_init_lock = asyncio.Lock()
    application.state.db_initialized = False
    application.state.llm_router = LLMRouter(cfg)

    application.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    application.add_middleware(RateLimitMiddleware, settings=cfg)
    application.add_middleware(SecurityHeadersMiddleware, settings=cfg)
    application.include_router(api_v1_router, prefix=cfg.api_v1_prefix)

    @application.get("/metrics", tags=["observability"])
    async def prometheus_metrics(request: Request) -> Response:
        """Expose Prometheus telemetry including live HITL and SHA-256 audit-chain gauges."""
        await refresh_live_metrics(request.app)
        payload, content_type = render_prometheus_metrics()
        return Response(content=payload, media_type=content_type)

    return application


app = create_app()
