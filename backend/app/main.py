"""FastAPI 入口。"""
import asyncio
import ipaddress
import logging
import time
import uuid
import hmac
from pathlib import Path
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from redis.asyncio import Redis
from sqlalchemy import text

from app.api.router import api_router
from app.config import settings
from app.db import SessionLocal, engine
from app.observability.context import bind_context, current_context, reset_context
from app.observability.logging import configure_logging, log_event
from app.observability.metrics import metrics_payload, observe_http
from app.retrieval.segmentation import warmup as warmup_segmenter
from app.services.provider_connection_service import sync_environment_connections
from app.services.demo_service import bootstrap_demo_data, cleanup_expired_demo_data
from app.services.chat_event_buffer import chat_event_buffer
from app.providers.resilience import (
    provider_metadata_health_loop,
    register_environment_provider_routes,
)


logger = logging.getLogger(__name__)


def _request_id(value: str | None) -> str:
    candidate = (value or "").strip()
    if candidate and len(candidate) <= 128 and candidate.replace("-", "").replace("_", "").isalnum():
        return candidate
    return str(uuid.uuid4())


def _route_template(request: Request) -> str:
    route = request.scope.get("route")
    return str(getattr(route, "path", None) or "unmatched")


def _metrics_client_allowed(request: Request) -> bool:
    client = request.client
    if client is None:
        return False
    try:
        address = ipaddress.ip_address(client.host)
    except ValueError:
        return False
    for network_value in settings.metrics_trusted_networks:
        try:
            if address in ipaddress.ip_network(network_value, strict=False):
                return True
        except ValueError:
            logger.warning("Invalid METRICS_TRUSTED_NETWORKS entry")
    return False


@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_logging(
        debug=settings.debug,
        service="backend",
        environment=settings.environment,
        release=settings.git_sha,
    )
    # 建表/迁移由 entrypoint 的 init_db 负责;这里预热 jieba 词典,
    # 避免首个中文关键词查询时的初始化卡顿(无依赖时静默跳过)。
    await asyncio.to_thread(warmup_segmenter)
    async with SessionLocal() as db:
        async with db.begin():
            await sync_environment_connections(db)
        await cleanup_expired_demo_data(db)
        await bootstrap_demo_data(db)
    register_environment_provider_routes()
    provider_health_stop = asyncio.Event()
    provider_health_task = asyncio.create_task(provider_metadata_health_loop(provider_health_stop))
    demo_cleanup_stop = asyncio.Event()

    async def demo_cleanup_loop() -> None:
        interval = max(60, int(settings.demo_cleanup_interval_seconds))
        while not demo_cleanup_stop.is_set():
            try:
                await asyncio.wait_for(demo_cleanup_stop.wait(), timeout=interval)
                return
            except TimeoutError:
                pass
            try:
                async with SessionLocal() as db:
                    removed = await cleanup_expired_demo_data(db)
                if any(removed.values()):
                    logger.info("Expired demo data cleaned: %s", removed)
            except Exception:
                logger.exception("Periodic demo cleanup failed")

    demo_cleanup_task = asyncio.create_task(demo_cleanup_loop())
    try:
        yield
    finally:
        demo_cleanup_stop.set()
        provider_health_stop.set()
        try:
            await demo_cleanup_task
        finally:
            try:
                await provider_health_task
            finally:
                await chat_event_buffer.close()


app = FastAPI(
    title=settings.app_name, version="0.1.0", lifespan=lifespan,
    docs_url="/docs" if settings.debug else None,
    redoc_url="/redoc" if settings.debug else None,
    openapi_url="/openapi.json" if settings.debug else None,
)


def _is_unsafe_method(method: str) -> bool:
    return method.upper() not in {"GET", "HEAD", "OPTIONS", "TRACE"}


def _request_origin(request: Request) -> str | None:
    origin = (request.headers.get("origin") or "").strip()
    if origin:
        return origin
    referer = (request.headers.get("referer") or "").strip()
    if not referer:
        return None
    try:
        from urllib.parse import urlsplit

        parts = urlsplit(referer)
        if not parts.scheme or not parts.netloc:
            return None
        return f"{parts.scheme}://{parts.netloc}"
    except Exception:
        return None


def _origin_allowed(origin: str | None, *, require_present: bool) -> bool:
    if not origin:
        return not require_present
    return origin in settings.cors_origins


@app.middleware("http")
async def observe_request(request: Request, call_next):
    # Cookie-authenticated unsafe requests use a double-submit CSRF token.
    # Bearer-only service clients remain compatible because they have no auth
    # cookie and therefore cannot be CSRF-forged by a browser.
    if (
        _is_unsafe_method(request.method)
        and request.url.path.startswith("/api/v1/")
        and request.url.path != "/api/v1/auth/login"
        and request.cookies.get(settings.auth_cookie_name)
    ):
        cookie_token = request.cookies.get(settings.csrf_cookie_name, "")
        header_token = request.headers.get(settings.csrf_header_name, "")
        if not cookie_token or not hmac.compare_digest(cookie_token, header_token):
            return Response(
                content='{"detail":{"code":"csrf_failed","message":"CSRF 校验失败。"}}',
                status_code=status.HTTP_403_FORBIDDEN,
                media_type="application/json",
            )
        if not _origin_allowed(
            _request_origin(request),
            require_present=settings.require_csrf_origin,
        ):
            return Response(
                content='{"detail":{"code":"csrf_origin_failed","message":"请求来源不受信任。"}}',
                status_code=status.HTTP_403_FORBIDDEN,
                media_type="application/json",
            )
    request_id = _request_id(request.headers.get("X-Request-ID"))
    token = bind_context(request_id=request_id)
    request_context = current_context()
    started = time.perf_counter()
    response: Response | None = None
    route = request.url.path
    deferred = False
    try:
        response = await call_next(request)
        route = _route_template(request)
        response.headers["X-Request-ID"] = request_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
        )
        if not settings.debug:
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        body_iterator = getattr(response, "body_iterator", None)
        if body_iterator is not None:
            deferred = True

            async def observed_stream():
                outcome = "completed"
                status_code = response.status_code
                stream_token = bind_context(**request_context)
                try:
                    async for chunk in body_iterator:
                        yield chunk
                except asyncio.CancelledError:
                    outcome = "client_disconnected"
                    raise
                except BaseException:
                    outcome = "stream_error"
                    raise
                finally:
                    duration = time.perf_counter() - started
                    observe_http(
                        route=route,
                        method=request.method,
                        status_code=status_code,
                        duration_seconds=duration,
                        outcome=outcome,
                    )
                    log_event(
                        logger,
                        "http.request",
                        route=route,
                        method=request.method,
                        status=status_code,
                        outcome=outcome,
                        latency_ms=int(duration * 1000),
                    )
                    reset_context(stream_token)

            response.body_iterator = observed_stream()
        return response
    except BaseException:
        route = _route_template(request)
        duration = time.perf_counter() - started
        observe_http(
            route=route,
            method=request.method,
            status_code=500,
            duration_seconds=duration,
            outcome="error",
        )
        log_event(
            logger,
            "http.request",
            level=logging.ERROR,
            route=route,
            method=request.method,
            status=500,
            outcome="error",
            latency_ms=int(duration * 1000),
        )
        raise
    finally:
        if response is not None and not deferred:
            duration = time.perf_counter() - started
            observe_http(
                route=route,
                method=request.method,
                status_code=response.status_code,
                duration_seconds=duration,
                outcome="completed" if response.status_code < 500 else "error",
            )
            log_event(
                logger,
                "http.request",
                route=route,
                method=request.method,
                status=response.status_code,
                outcome="completed" if response.status_code < 500 else "error",
                latency_ms=int(duration * 1000),
            )
        reset_context(token)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(api_router, prefix="/api/v1")


@app.get("/health", tags=["meta"])
async def health() -> dict:
    return {
        "status": "ok",
        "app": settings.app_name,
        "version": settings.app_version,
        "release": settings.git_sha,
    }


@app.get("/metrics", tags=["meta"], include_in_schema=False)
async def metrics(request: Request) -> Response:
    if not settings.metrics_enabled or not _metrics_client_allowed(request):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    payload, media_type = metrics_payload()
    return Response(content=payload, media_type=media_type)


@app.get("/ready", tags=["meta"])
async def ready() -> dict:
    checks: dict[str, str] = {}
    try:
        async with engine.connect() as conn:
            await conn.execute(text("select 1"))
        checks["database"] = "ok"
    except Exception as exc:  # noqa: BLE001 - readiness must report dependency failures
        checks["database"] = f"fail: {type(exc).__name__}"

    redis = Redis.from_url(settings.redis_url)
    try:
        await redis.ping()
        checks["redis"] = "ok"
    except Exception as exc:  # noqa: BLE001
        checks["redis"] = f"fail: {type(exc).__name__}"
    finally:
        await redis.aclose()

    try:
        upload_dir = Path(settings.upload_dir)
        upload_dir.mkdir(parents=True, exist_ok=True)
        probe = upload_dir / ".ready-check"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        checks["upload_dir"] = "ok"
    except Exception as exc:  # noqa: BLE001
        checks["upload_dir"] = f"fail: {type(exc).__name__}"

    if any(value != "ok" for value in checks.values()):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"status": "not_ready", "checks": checks},
        )
    return {"status": "ready", "checks": checks}
