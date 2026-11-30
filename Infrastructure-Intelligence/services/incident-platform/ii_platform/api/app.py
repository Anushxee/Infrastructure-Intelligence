"""FastAPI application factory.  Run:  uvicorn --factory ii_platform.api.app:create_app  (env: DATABASE_URL, II_API_TOKENS)"""
from __future__ import annotations
import asyncio
from datetime import datetime, timezone
import logging
import os
from pathlib import Path
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from starlette.exceptions import HTTPException as StarletteHTTPException

from ..db import database_url
from . import errors, idempotency
from .auth import Principal, load_tokens
from .routes import router
from ..security import SecurityConfig, guard as security_guard, ratelimit
from ..security.middleware import RequestGuard
from .scenario_routes import router as scenario_router
from .evaluation_routes import router as evaluation_router
from .overview_routes import router as overview_router
from ..investigator import DeterministicProvider
from .ws import router as ws_router
from .telemetry_routes import router as telemetry_router
from .fault_routes import router as fault_router, reconcile_fault_runs_on_startup
from .ml_baseline_routes import router as ml_baseline_router
from .ml_ground_truth_routes import router as ml_ground_truth_router
from ..realtime import Bus, Hub
from ..scenarios import service as scenario_svc
from concurrent.futures import ThreadPoolExecutor

log = logging.getLogger("ii_platform.api")
# No inline script/style, nothing from other origins: an injected <script> or remote beacon in incident text cannot run or exfiltrate.
UI_CSP = "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"


@dataclass
class Settings:
    database_url: str = field(default_factory=database_url)
    tokens: dict[str, Principal] | None = None
    pool_max: int = 20
    redis_url: str | None = field(default_factory=lambda: os.environ.get("REDIS_URL") or None)   # None => no Redis: clients poll the DB
    ws_poll_seconds: float = field(default_factory=lambda: float(os.environ.get("II_WS_POLL_SECONDS", "2")))
    ws_max_clients: int = 200
    actions_mode: str | None = None            # 'dry_run' (default) | 'live'; env II_ACTIONS_MODE
    executor: object | None = None             # tests inject a fake runner
    clock: object | None = None                # tests inject a controllable clock
    ai_provider: object | None = None          # default: deterministic rules (no external LLM, free). Any provider's output still passes the grounding guard
    scenario_workers: int = 2                  # bounded background workers executing scenario runs
    security: object | None = None             # SecurityConfig (rate limits, signing policy, size limits); default from the environment


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    tokens = settings.tokens if settings.tokens is not None else load_tokens()          # raises if auth is not configured
    sec = settings.security or SecurityConfig()
    for pr in tokens.values():                                                          # fail at startup, not at the first request, if a role that must sign has no key
        if pr.role in sec.require_signing_roles and not pr.signing_keys:
            raise RuntimeError(f"principal {pr.actor!r} has role {pr.role!r}, which II_REQUIRE_SIGNED_ROLES requires to sign requests, but no signing_keys are configured for it")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        pool = ConnectionPool(settings.database_url, min_size=1, max_size=settings.pool_max, kwargs={"row_factory": dict_row, "autocommit": True}, open=False)
        pool.open(wait=True, timeout=15)
        app.state.pool = pool
        sub = asyncio.create_task(app.state.bus.subscribe_forever(app.state.hub))
        with pool.connection() as c:
            idempotency.purge_expired(c)
            ratelimit.purge(c, app.state.clock().timestamp(), sec)                       # finished rate windows and expired nonces are dropped; live ones survive a restart
            security_guard.purge_nonces(c)
            scenario_svc.sync_catalog(c)                                  # the validated definitions -> the scenarios table (files stay the source of truth)
            scenario_svc.fail_interrupted_at_startup(c)                  # runs whose worker died with the previous process can never finish
        fault_reconciliation = await asyncio.to_thread(reconcile_fault_runs_on_startup, app)
        log.info("Fault Lab startup reconciliation: %s", fault_reconciliation)
        detection_task = None
        rca_task = None
        if os.environ.get("II_LIVE_DETECTION_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"}:
            from ..detection.live import detection_loop
            detection_task = asyncio.create_task(detection_loop(app), name="ii-live-telemetry-detection")
        if os.environ.get("II_LIVE_RCA_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"}:
            from ..detection.live_rca import live_rca_loop
            rca_task = asyncio.create_task(live_rca_loop(app), name="ii-live-correlation-rca")
        try:
            yield
        finally:
            if rca_task is not None:
                rca_task.cancel()
                try: await rca_task
                except BaseException: pass
            if detection_task is not None:
                detection_task.cancel()
                try: await detection_task
                except BaseException: pass
            app.state.scenario_executor.shutdown(wait=False, cancel_futures=True)
            app.state.fault_traffic_executor.shutdown(wait=False, cancel_futures=True)
            sub.cancel()
            try: await sub
            except BaseException: pass                                   # noqa: BLE001
            pool.close()

    app = FastAPI(title="Infrastructure Intelligence - Incident Platform API", version="1.0.0", lifespan=lifespan,
                  description="PostgreSQL is the durable source of truth. All errors use {error:{code,message,details}}. Auth: Authorization: Bearer <token>.")
    app.state.tokens = tokens
    app.state.security = sec
    app.add_middleware(RequestGuard, cfg=sec)                                              # size / depth caps + rate-limit headers (pure ASGI, before routing)
    from ..actions.executor import Executor
    app.state.executor = settings.executor or Executor(settings.actions_mode)
    app.state.ai_provider = settings.ai_provider or DeterministicProvider()
    app.state.clock = settings.clock or (lambda: datetime.now(timezone.utc))
    app.state.bus, app.state.hub, app.state.ws_poll = Bus(settings.redis_url), Hub(settings.ws_max_clients), settings.ws_poll_seconds
    app.state.scenario_executor = ThreadPoolExecutor(max_workers=max(1, settings.scenario_workers), thread_name_prefix="scenario-run")
    app.state.fault_traffic_executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="real-fault-traffic")
    app.include_router(router)
    app.include_router(scenario_router)
    app.include_router(evaluation_router)
    app.include_router(overview_router)
    app.include_router(ws_router)
    app.include_router(telemetry_router)
    app.include_router(fault_router)
    app.include_router(ml_baseline_router)
    app.include_router(ml_ground_truth_router)

    # ---- Incident Room UI: static files only (no build step, no CDN). The API itself stays token-protected; the static assets contain no data.
    ui_dir = Path(os.environ.get("II_UI_DIR") or Path(__file__).resolve().parents[4] / "frontend" / "incident-room")
    if ui_dir.is_dir():
        app.mount("/ui", StaticFiles(directory=ui_dir, html=True), name="ui")

        @app.get("/", include_in_schema=False)
        def _root():
            return RedirectResponse("/ui/")

        @app.middleware("http")
        async def _ui_headers(request: Request, call_next):
            resp = await call_next(request)
            if request.url.path.startswith("/ui"):
                resp.headers["Content-Security-Policy"] = UI_CSP
                resp.headers["X-Content-Type-Options"] = "nosniff"
                resp.headers["Referrer-Policy"] = "no-referrer"
                resp.headers["Cache-Control"] = "no-cache"
            return resp

    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, e: RequestValidationError):
        details = {"errors": [{"loc": [str(x) for x in err["loc"]], "message": err["msg"], "type": err["type"]} for err in e.errors()]}
        return JSONResponse(errors.body("VALIDATION_ERROR", "request validation failed", details), status_code=400)

    @app.exception_handler(StarletteHTTPException)
    async def _http(_: Request, e: StarletteHTTPException):
        code = {404: "NOT_FOUND", 405: "METHOD_NOT_ALLOWED"}.get(e.status_code, "HTTP_ERROR")
        return JSONResponse(errors.body(code, str(e.detail)), status_code=e.status_code)

    # Domain exceptions get EXPLICIT handlers. A handler registered for plain `Exception` runs inside Starlette's
    # ServerErrorMiddleware, which RE-RAISES after responding - so every ordinary 4xx would be logged as a crash with a traceback.
    async def _domain(_: Request, e: Exception):
        status, payload = errors.translate(e)
        return JSONResponse(payload, status_code=status, headers=getattr(e, "headers", None) or None)

    for exc_type in (errors.ApiError, errors.PlatformError, errors.InvalidTransition):
        app.add_exception_handler(exc_type, _domain)

    @app.exception_handler(Exception)
    async def _unexpected(_: Request, e: Exception):                        # genuine bugs only: 500, logged, no internals leaked
        log.exception("unhandled error")
        return JSONResponse(errors.body("INTERNAL_ERROR", "internal server error"), status_code=500)

    def custom_openapi():
        if app.openapi_schema:
            return app.openapi_schema
        from fastapi.openapi.utils import get_openapi
        schema = get_openapi(title=app.title, version=app.version, description=app.description, routes=app.routes)
        schema.setdefault("components", {}).setdefault("securitySchemes", {})["bearerAuth"] = {"type": "http", "scheme": "bearer"}
        for path, ops in schema["paths"].items():
            if path != "/health":
                for op in ops.values():
                    op.setdefault("security", [{"bearerAuth": []}])
        app.openapi_schema = schema
        return schema

    app.openapi = custom_openapi
    return app
