"""Connoisseur AI V2.1 Production FastAPI Application & Hardened Streamable HTTP /mcp Surface."""

from __future__ import annotations

import contextvars
import hmac
import json
import logging
import math
import os
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from engine.cache import LRUTTLCache
from engine.guardrails import (
    BookingAuthError,
    BookingConflictError,
    BookingExpiredError,
    BookingLimitError,
    BookingNotFoundError,
    BookingService,
    BookingValidationError,
    CompetitorLeakGuard,
    SlidingWindowRateLimiter,
    extract_client_ip,
    sanitize_text_input,
)
from engine.router import IntentType, LLMRouter, SearchIntent, SortBy
from mcp_surface import create_mcp_server
from store.models import SearchFilters, TenantConfig, TenantScope, VenueRecord
from store.sqlite_store import SQLiteRestaurantStore

logger = logging.getLogger("connoisseur.api")

_CSP_HEADER = (
    "default-src 'self'; "
    "base-uri 'none'; "
    "form-action 'self'; "
    "script-src 'self' https://unpkg.com/leaflet@1.9.4/dist/leaflet.js; "
    "style-src 'self' 'unsafe-inline' https://unpkg.com/leaflet@1.9.4/dist/leaflet.css https://fonts.googleapis.com; "
    "font-src 'self' https://fonts.gstatic.com; "
    "img-src 'self' data: https://*.tile.openstreetmap.org https://*.basemaps.cartocdn.com; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "frame-ancestors 'none'"
)

_PERMISSIONS_POLICY = "camera=(), microphone=(), geolocation=(), payment=(), usb=()"
_HSTS_HEADER = "max-age=31536000; includeSubDomains"

MAX_BODY_BYTES_DEFAULT = 65536
MAX_BODY_BYTES_MCP = 262144

_CURRENT_MCP_SCOPE: contextvars.ContextVar[TenantScope] = contextvars.ContextVar(
    "connoisseur_mcp_scope",
    default=TenantScope.discovery(),
)

PROJECT_ROOT = Path(__file__).resolve().parent
WEB_DIR = PROJECT_ROOT / "web"
INDEX_HTML_PATH = WEB_DIR / "index.html"

_DISCOVERY_QUICK_STARTS = [
    "Romantic coastal sunset spot under $$$",
    "Interactive dinner theater with chefs in Sacramento",
    "Quiet luxury Japanese kaiseki with vegetarian tasting",
    "Book a table at Aubergine Friday 7pm for 2",
]


# ---------------------------------------------------------------------------
# Strict Bounded Request Schemas
# ---------------------------------------------------------------------------

_ShortTag = Annotated[str, Field(min_length=1, max_length=64)]
_PriceTag = Annotated[str, Field(min_length=1, max_length=8)]


class ChatFiltersRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    price_tiers: list[_PriceTag] = Field(default_factory=list, max_length=10)
    dietary_required: list[_ShortTag] = Field(default_factory=list, max_length=10)
    allergen_exclude: list[_ShortTag] = Field(default_factory=list, max_length=10)
    cuisines: list[_ShortTag] = Field(default_factory=list, max_length=10)
    region: str | None = Field(default=None, max_length=64)
    city: str | None = Field(default=None, max_length=64)
    max_price: int | None = Field(default=None, ge=1, le=4)
    min_price: int | None = Field(default=None, ge=1, le=4)
    user_lat: float | None = Field(default=None, ge=-90.0, le=90.0, allow_inf_nan=False)
    user_lng: float | None = Field(default=None, ge=-180.0, le=180.0, allow_inf_nan=False)
    radius_km: float | None = Field(default=None, gt=0.0, le=20000.0, allow_inf_nan=False)


class ChatSessionStateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent_type: IntentType = "discover"
    region: str | None = Field(default=None, max_length=64)
    city: str | None = Field(default=None, max_length=64)
    radius_km: float | None = Field(default=None, gt=0.0, le=20000.0, allow_inf_nan=False)
    user_lat: float | None = Field(default=None, ge=-90.0, le=90.0, allow_inf_nan=False)
    user_lng: float | None = Field(default=None, ge=-180.0, le=180.0, allow_inf_nan=False)
    price_tiers: list[_PriceTag] = Field(default_factory=list, max_length=10)
    cuisines: list[_ShortTag] = Field(default_factory=list, max_length=10)
    dietary_required: list[_ShortTag] = Field(default_factory=list, max_length=10)
    allergen_exclude: list[_ShortTag] = Field(default_factory=list, max_length=10)
    party_size: int | None = Field(default=None, ge=1, le=500)
    datetime_hint: str | None = Field(default=None, max_length=120)
    vibe_query: str = Field(default="", max_length=500)
    target_venue: str | None = Field(default=None, max_length=128)
    target_allergen: str | None = Field(default=None, max_length=64)
    sort_by: SortBy = "relevance"


class ChatStreamRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: str = Field(..., min_length=1, max_length=2000)
    session_state: ChatSessionStateRequest | None = None
    filters: ChatFiltersRequest | None = None
    tenant_id: str | None = Field(default=None, max_length=64)
    tenant_slug: str | None = Field(default=None, max_length=64)

    @field_validator("message")
    @classmethod
    def _sanitize_message(cls, value: str) -> str:
        cleaned = sanitize_text_input(value, max_length=2000)
        if not cleaned:
            raise ValueError("message cannot be empty.")
        return cleaned


class ReservationDraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    venue_id: str = Field(..., min_length=1, max_length=128)
    party_size: int = Field(..., ge=1, le=50)
    requested_at: str = Field(..., min_length=1, max_length=120)
    guest_name: str = Field(default="", max_length=120)
    guest_email: str = Field(default="", max_length=160)
    guest_phone: str = Field(default="", max_length=40)
    dietary_notes: str = Field(default="", max_length=500)
    special_requests: str = Field(default="", max_length=500)
    ttl_seconds: int | None = Field(default=None, ge=30, le=3600)
    tenant_id: str | None = Field(default=None, max_length=64)
    tenant_slug: str | None = Field(default=None, max_length=64)


class ReservationConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    draft_id: str = Field(..., min_length=1, max_length=64)
    confirmation_token: str = Field(..., min_length=1, max_length=2048)
    idempotency_key: str = Field(
        ..., min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]{1,128}$"
    )
    guest_name: str | None = Field(default=None, max_length=120)
    guest_email: str | None = Field(default=None, max_length=160)
    guest_phone: str | None = Field(default=None, max_length=40)
    dietary_notes: str | None = Field(default=None, max_length=500)
    special_requests: str | None = Field(default=None, max_length=500)
    tenant_id: str | None = Field(default=None, max_length=64)
    tenant_slug: str | None = Field(default=None, max_length=64)


# ---------------------------------------------------------------------------
# Security & Helper Utilities
# ---------------------------------------------------------------------------


def _is_mcp_path(path: str) -> bool:
    return path == "/mcp" or path.startswith("/mcp/")


def _is_sse_path(path: str) -> bool:
    return path == "/api/v1/chat/stream" or (
        path.startswith("/b/") and path.endswith("/api/v1/chat/stream")
    )


def _is_no_store_path(path: str) -> bool:
    return (
        path == "/healthz"
        or path.startswith("/api/v1/")
        or (path.startswith("/b/") and "/api/v1/" in path)
        or _is_mcp_path(path)
    )


def _is_https_request(headers: Any, scheme: str = "http") -> bool:
    if os.environ.get("ENV", "").strip().lower() == "production":
        return True
    if scheme.lower() == "https":
        return True
    xfp = ""
    if hasattr(headers, "get"):
        xfp = str(headers.get("x-forwarded-proto") or "").strip().lower()
    return xfp == "https"


def _apply_security_headers(response: Response, path: str, is_https: bool) -> Response:
    """Attach full Zero-Trust defense-in-depth HTTP security headers to every response."""
    response.headers["Content-Security-Policy"] = _CSP_HEADER
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Permissions-Policy"] = _PERMISSIONS_POLICY
    response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    if is_https:
        response.headers["Strict-Transport-Security"] = _HSTS_HEADER
    if _is_sse_path(path):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, no-transform"
    elif _is_no_store_path(path):
        response.headers["Cache-Control"] = "no-store"
    return response


def _get_cors_allowed_origins() -> list[str]:
    raw = os.environ.get("CORS_ALLOWED_ORIGINS", "").strip()
    if not raw:
        return []
    return [part.strip().rstrip("/") for part in raw.split(",") if part.strip()]


def _get_allowed_hosts() -> list[str]:
    raw = os.environ.get("ALLOWED_HOSTS", "").strip()
    if not raw:
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


def _is_rate_limit_enabled() -> bool:
    raw = os.environ.get("RATE_LIMIT_ENABLED", "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


def _classify_rate_tier(path: str) -> tuple[str, int] | None:
    """Return ``(tier_name, requests_per_minute)`` or ``None`` for exempt health probes."""
    if path in ("/api/v1/health", "/healthz"):
        return None
    if _is_sse_path(path):
        return ("chat", _env_int("RATE_LIMIT_CHAT_PER_MIN", 30))
    if "/api/v1/reservations/" in path:
        return ("booking", _env_int("RATE_LIMIT_BOOKING_PER_MIN", 20))
    if _is_mcp_path(path):
        return ("mcp", _env_int("RATE_LIMIT_MCP_PER_MIN", 60))
    if path.startswith("/api/v1/") or (path.startswith("/b/") and "/api/v1/" in path):
        return ("api", _env_int("RATE_LIMIT_API_PER_MIN", 120))
    return None


def _validate_mcp_origin(request: Request) -> bool:
    """Validate optional Origin header on /mcp against request Host or CORS_ALLOWED_ORIGINS."""
    origin = (request.headers.get("origin") or "").strip()
    if not origin:
        return True
    norm_origin = origin.rstrip("/")
    allowed_cors = _get_cors_allowed_origins()
    if norm_origin in allowed_cors:
        return True
    parsed = urlparse(norm_origin)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    req_host = (request.headers.get("host") or request.url.netloc or "").strip().lower()
    return bool(req_host) and parsed.netloc.lower() == req_host


def _check_mcp_bearer_auth(request: Request) -> bool:
    """Enforce optional MCP_API_KEY bearer authentication using constant-time comparison."""
    expected_key = os.environ.get("MCP_API_KEY", "").strip()
    if not expected_key:
        return True
    auth_header = (request.headers.get("authorization") or "").strip()
    if not auth_header:
        return False
    parts = auth_header.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return False
    return hmac.compare_digest(parts[1].strip(), expected_key)


class BodySizeLimitMiddleware:
    """Pure ASGI middleware enforcing hard request body byte limits (Content-Length + streamed)."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        default_max_bytes: int = MAX_BODY_BYTES_DEFAULT,
        mcp_max_bytes: int = MAX_BODY_BYTES_MCP,
    ) -> None:
        self.app = app
        self.default_max_bytes = int(default_max_bytes)
        self.mcp_max_bytes = int(mcp_max_bytes)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = str(scope.get("method", "GET")).upper()
        if method not in ("POST", "PUT", "PATCH"):
            await self.app(scope, receive, send)
            return

        path = str(scope.get("path", ""))
        max_bytes = self.mcp_max_bytes if _is_mcp_path(path) else self.default_max_bytes
        raw_headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in scope.get("headers", [])
        }
        is_https = _is_https_request(raw_headers, str(scope.get("scheme", "http")))

        async def _send_413() -> None:
            resp = JSONResponse(
                {"detail": f"Request body exceeds maximum allowed size of {max_bytes} bytes."},
                status_code=413,
            )
            _apply_security_headers(resp, path, is_https)
            await resp(scope, receive, send)

        content_length_raw = raw_headers.get("content-length")
        if content_length_raw is not None:
            try:
                declared_len = int(content_length_raw.strip())
            except ValueError:
                resp = JSONResponse({"detail": "Invalid Content-Length header."}, status_code=400)
                _apply_security_headers(resp, path, is_https)
                await resp(scope, receive, send)
                return
            if declared_len < 0 or declared_len > max_bytes:
                await _send_413()
                return

        # Buffer bounded body chunks to enforce limit even on chunked or misdeclared payloads
        chunks: list[bytes] = []
        total_bytes = 0
        more_body = True
        while more_body:
            message: Message = await receive()
            if message["type"] == "http.disconnect":
                return
            if message["type"] != "http.request":
                continue
            chunk = message.get("body", b"")
            if chunk:
                total_bytes += len(chunk)
                if total_bytes > max_bytes:
                    await _send_413()
                    return
                chunks.append(chunk)
            more_body = bool(message.get("more_body", False))

        full_body = b"".join(chunks)
        body_sent = False

        async def _replay_receive() -> Message:
            nonlocal body_sent
            if not body_sent:
                body_sent = True
                return {"type": "http.request", "body": full_body, "more_body": False}
            return await receive()

        await self.app(scope, _replay_receive, send)


def _format_sse(event_name: str, payload: dict[str, Any]) -> str:
    return f"event: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _parse_csv_list(
    raw: str | None,
    *,
    field_name: str = "filter",
    max_items: int = 10,
    max_item_len: int = 64,
) -> list[str]:
    if not raw:
        return []
    parts = [part.strip() for part in raw.split(",") if part.strip()]
    if len(parts) > max_items:
        raise HTTPException(
            status_code=422,
            detail=f"{field_name} cannot contain more than {max_items} values.",
        )
    for item in parts:
        if len(item) > max_item_len:
            raise HTTPException(
                status_code=422,
                detail=f"{field_name} item exceeds maximum length of {max_item_len} characters.",
            )
    return parts


def _deployment_mode() -> str:
    return os.environ.get("DEPLOYMENT_MODE", "discovery").strip().lower() or "discovery"


def _brand_quick_starts(cfg: TenantConfig) -> list[str]:
    if cfg.tenant_id == "harbor_group":
        return [
            "Show me your California coastal locations and sunset specials",
            "Which menu items are safe for a gluten or shellfish allergy?",
            "What private dining rooms can host 20 guests?",
            "Book a table at Harbor & Hearth — Santa Monica Friday 7pm for 4",
        ]
    if cfg.tenant_id == "ember_vine":
        return [
            "Tell me about your St. Helena Estate and Healdsburg Courtyard menus",
            "Which dishes are safe for a tree nut allergy?",
            "Tell me about The Barrel Vault private dining rules",
            "Book a table at Ember & Vine — St. Helena Estate Saturday 6:30pm for 2",
        ]
    return [
        f"Show me {cfg.name} locations and hours",
        "Check allergen matrix for gluten",
        "What private dining rooms are available?",
        "Show specials, corkage, and cancellation policies",
    ]


def resolve_scope(
    request: Request,
    store: SQLiteRestaurantStore,
    *,
    route_slug: str | None = None,
    body_tenant_id: str | None = None,
    body_tenant_slug: str | None = None,
) -> TenantScope:
    """Server-locked TenantScope resolver enforcing zero-trust tenant isolation."""
    header_slug = (request.headers.get("X-Tenant-Slug") or "").strip()
    clean_route = (route_slug or "").strip()
    clean_body_id = (body_tenant_id or "").strip()
    clean_body_slug = (body_tenant_slug or "").strip()

    # 1. Single-Brand Locked Deployment Mode
    if _deployment_mode() == "brand":
        locked_target = os.environ.get("BRAND_TENANT_ID", "").strip()
        cfg = store.resolve_tenant_by_slug(locked_target) if locked_target else None
        if cfg is None or cfg.mode != "brand":
            raise HTTPException(
                status_code=503,
                detail="Brand deployment misconfigured: BRAND_TENANT_ID not found.",
            )
        locked_scope = TenantScope.brand(cfg.tenant_id, cfg.slug)
        allowed_identifiers = {cfg.tenant_id.lower(), cfg.slug.lower()}
        for candidate in (clean_route, header_slug, clean_body_id, clean_body_slug):
            if candidate and candidate.lower() not in allowed_identifiers:
                raise HTTPException(
                    status_code=403,
                    detail="Cross-tenant access denied: server is locked to a single brand tenant.",
                )
        return locked_scope

    # 2. Multi-Tenant / Discovery Deployment Mode
    if clean_route and header_slug and clean_route.lower() != header_slug.lower():
        raise HTTPException(
            status_code=403,
            detail="Tenant scope mismatch between route path and X-Tenant-Slug header.",
        )

    effective_slug = clean_route or header_slug
    if effective_slug:
        cfg = store.resolve_tenant_by_slug(effective_slug)
        if cfg is None:
            raise HTTPException(status_code=404, detail="Tenant not found.")
        scope = (
            TenantScope.brand(cfg.tenant_id, cfg.slug)
            if cfg.mode == "brand"
            else TenantScope.discovery()
        )
    else:
        scope = TenantScope.discovery()

    # Anti-spoofing: reject client body attempting to override resolved scope
    if clean_body_id and clean_body_id.lower() != scope.tenant_id.lower():
        raise HTTPException(
            status_code=403,
            detail="Tenant scope mismatch: client body tenant_id does not match active scope.",
        )
    if clean_body_slug and clean_body_slug.lower() != scope.slug.lower():
        raise HTTPException(
            status_code=403,
            detail="Tenant scope mismatch: client body tenant_slug does not match active scope.",
        )
    return scope


def _sort_results(
    results: list[Any],
    sort_by: Literal["relevance", "rating", "price_asc", "price_desc", "distance"],
) -> list[Any]:
    price_map = {"$": 1, "$$": 2, "$$$": 3, "$$$$": 4}
    if sort_by == "rating":
        return sorted(results, key=lambda r: (-r.rating, -r.score, r.name.lower()))
    if sort_by == "price_asc":
        return sorted(
            results,
            key=lambda r: (price_map.get(r.price_tier, 3), -r.rating, r.name.lower()),
        )
    if sort_by == "price_desc":
        return sorted(
            results,
            key=lambda r: (-price_map.get(r.price_tier, 3), -r.rating, r.name.lower()),
        )
    if sort_by == "distance":
        return sorted(
            results,
            key=lambda r: (
                r.distance_km if r.distance_km is not None else 999999.0,
                -r.score,
                r.name.lower(),
            ),
        )
    return results


def _list_available_tenants(store: SQLiteRestaurantStore) -> list[dict[str, Any]]:
    with store._connect() as conn:
        rows = conn.execute(
            """
            SELECT tenant_id, slug, name, mode, data_provenance
            FROM tenants
            ORDER BY CASE mode WHEN 'discovery' THEN 0 ELSE 1 END, LOWER(name) ASC
            """
        ).fetchall()
    return [
        {
            "tenant_id": r["tenant_id"],
            "slug": r["slug"],
            "name": r["name"],
            "mode": r["mode"],
            "data_provenance": r["data_provenance"],
        }
        for r in rows
    ]


# ---------------------------------------------------------------------------
# FastAPI App Factory
# ---------------------------------------------------------------------------


def create_app(
    store: SQLiteRestaurantStore | None = None,
    *,
    db_path: str | Path | None = None,
    signing_secret: str | bytes | None = None,
    rate_limiter: SlidingWindowRateLimiter | None = None,
) -> FastAPI:
    """Create the hardened Connoisseur AI V2.1 FastAPI application with mounted /mcp."""
    active_store = store if store is not None else SQLiteRestaurantStore(db_path=db_path)
    cache = LRUTTLCache(max_entries=512, ttl_seconds=900.0)
    leak_guard = CompetitorLeakGuard(active_store)
    booking_service = BookingService(active_store, signing_secret=signing_secret)
    router = LLMRouter(store=active_store, cache=cache, leak_guard=leak_guard)
    limiter = rate_limiter if rate_limiter is not None else SlidingWindowRateLimiter(max_keys=10000)

    mcp_server = create_mcp_server(
        store=active_store,
        scope_resolver=lambda: _CURRENT_MCP_SCOPE.get(),
        name="connoisseur-mcp",
        include_v2_tools=True,
    )
    mcp_app = mcp_server.http_app(path="/mcp", stateless_http=True)

    @asynccontextmanager
    async def lifespan(fastapi_app: FastAPI) -> AsyncIterator[None]:
        fastapi_app.state.store = active_store
        fastapi_app.state.cache = cache
        fastapi_app.state.leak_guard = leak_guard
        fastapi_app.state.booking_service = booking_service
        fastapi_app.state.router = router
        fastapi_app.state.mcp_server = mcp_server
        fastapi_app.state.rate_limiter = limiter
        async with mcp_app.lifespan(fastapi_app):
            yield

    is_prod = os.environ.get("ENV", "").strip().lower() == "production"
    enable_docs = os.environ.get("ENABLE_API_DOCS", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    show_docs = (not is_prod) or enable_docs

    app = FastAPI(
        title="Connoisseur AI V2.1",
        version="2.1.0",
        description=(
            "Dual-Mode AI Restaurant Concierge & MCP 2.0 Platform "
            "(Mode 1 Discovery + Mode 2 Brand Concierge)."
        ),
        lifespan=lifespan,
        docs_url="/docs" if show_docs else None,
        redoc_url="/redoc" if show_docs else None,
        openapi_url="/openapi.json" if show_docs else None,
    )

    # ------------------------------------------------------------------
    # Global Exception Handlers (Zero Stack-Trace & Raw-Input Leakage)
    # ------------------------------------------------------------------

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        sanitized_errors: list[dict[str, Any]] = []
        for err in exc.errors():
            clean_err = {
                "type": err.get("type", "value_error"),
                "loc": err.get("loc", ()),
                "msg": err.get("msg", "Invalid input."),
            }
            sanitized_errors.append(clean_err)
        resp = JSONResponse({"detail": sanitized_errors}, status_code=422)
        return _apply_security_headers(
            resp, request.url.path, _is_https_request(request.headers, request.url.scheme)
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(
        request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        resp = JSONResponse(
            {"detail": exc.detail},
            status_code=exc.status_code,
            headers=exc.headers,
        )
        return _apply_security_headers(
            resp, request.url.path, _is_https_request(request.headers, request.url.scheme)
        )

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        logger.exception(
            "Unhandled server exception on %s %s (%s)",
            request.method,
            request.url.path,
            type(exc).__name__,
        )
        resp = JSONResponse({"detail": "Internal server error."}, status_code=500)
        return _apply_security_headers(
            resp, request.url.path, _is_https_request(request.headers, request.url.scheme)
        )

    # ------------------------------------------------------------------
    # Zero-Trust Security Headers, Rate Limiting & /mcp Auth/Origin/Scope
    # ------------------------------------------------------------------

    @app.middleware("http")
    async def security_rate_and_scope_middleware(request: Request, call_next: Any) -> Any:
        path = request.url.path
        is_https = _is_https_request(request.headers, request.url.scheme)

        # 1. Per-IP sliding-window rate limiting
        if _is_rate_limit_enabled():
            tier_info = _classify_rate_tier(path)
            if tier_info is not None:
                tier_name, limit_per_min = tier_info
                client_host = request.client.host if request.client else None
                client_ip = extract_client_ip(request.headers, client_host)
                allowed, _remaining, retry_after = limiter.allow(
                    f"{tier_name}:{client_ip}",
                    limit=limit_per_min,
                    window_seconds=60.0,
                )
                if not allowed:
                    resp = JSONResponse(
                        {"detail": "Rate limit exceeded. Please retry shortly."},
                        status_code=429,
                        headers={"Retry-After": str(retry_after)},
                    )
                    return _apply_security_headers(resp, path, is_https)

        # 2. Hardened /mcp exact-path gate: Origin anti-DNS-rebinding, Bearer auth, TenantScope
        token: contextvars.Token[TenantScope] | None = None
        if _is_mcp_path(path):
            if not _validate_mcp_origin(request):
                resp = JSONResponse(
                    {"detail": "Origin not permitted for /mcp endpoint."},
                    status_code=403,
                )
                return _apply_security_headers(resp, path, is_https)

            if not _check_mcp_bearer_auth(request):
                resp = JSONResponse(
                    {"detail": "Unauthorized: valid Bearer token required for /mcp."},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
                return _apply_security_headers(resp, path, is_https)

            try:
                mcp_scope = resolve_scope(request, active_store)
            except HTTPException as exc:
                resp = JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
                return _apply_security_headers(resp, path, is_https)
            token = _CURRENT_MCP_SCOPE.set(mcp_scope)

        try:
            response = await call_next(request)
        finally:
            if token is not None:
                _CURRENT_MCP_SCOPE.reset(token)

        return _apply_security_headers(response, path, is_https)

    # Explicit CORS (deny cross-origin by default unless CORS_ALLOWED_ORIGINS is configured)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_get_cors_allowed_origins(),
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type", "X-Tenant-Slug", "Authorization", "Accept"],
    )

    # Hard request body byte limit (64 KiB default, 256 KiB on /mcp)
    app.add_middleware(BodySizeLimitMiddleware)

    # Optional TrustedHostMiddleware when ALLOWED_HOSTS is configured
    allowed_hosts = _get_allowed_hosts()
    if allowed_hosts:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)

    # ------------------------------------------------------------------
    # Health & Config Endpoints
    # ------------------------------------------------------------------

    def _build_health_payload() -> dict[str, Any]:
        stats = active_store.get_stats()
        provider, model = router.resolve_provider()
        return {
            "status": "ok",
            "db_ok": stats["restaurants"] > 0,
            "venue_count": stats["restaurants"],
            "tenant_count": stats["tenants"],
            "llm_provider": provider,
            "llm_active_model": model,
            "embedder": stats["meta"].get("embedding_model", "tfidf-v1"),
            "cache_size": cache.size,
            "deployment_mode": _deployment_mode(),
        }

    @app.get("/api/v1/health")
    async def api_health() -> dict[str, Any]:
        return _build_health_payload()

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return _build_health_payload()

    def _build_config_payload(scope: TenantScope) -> dict[str, Any]:
        cfg = active_store.get_tenant_config(scope)
        if cfg is None:
            raise HTTPException(status_code=404, detail="Tenant configuration not found.")
        venues = active_store.list_venues(scope)
        price_tiers = sorted(
            {v.price_tier for v in venues if v.price_tier},
            key=lambda p: len(p),
        )
        cuisines = sorted({v.cuisine for v in venues if v.cuisine})
        dietary_options = sorted({d for v in venues for d in v.dietary_options})
        regions = sorted({v.region for v in venues if v.region})

        payload: dict[str, Any] = {
            "tenant": {
                "tenant_id": cfg.tenant_id,
                "slug": cfg.slug,
                "name": cfg.name,
                "mode": cfg.mode,
                "locked": scope.locked,
                "data_provenance": cfg.data_provenance,
                "theme": cfg.theme,
                "persona": cfg.persona,
                "policies": cfg.policies,
                "specials": cfg.specials,
                "allergen_disclaimer": cfg.allergen_disclaimer,
            },
            "quick_start_prompts": (
                _DISCOVERY_QUICK_STARTS
                if cfg.mode == "discovery"
                else _brand_quick_starts(cfg)
            ),
            "facets": {
                "price_tiers": price_tiers,
                "cuisines": cuisines,
                "dietary_options": dietary_options,
                "regions": regions,
            },
            "mode_locked": _deployment_mode() == "brand",
            "deployment_mode": _deployment_mode(),
        }
        if _deployment_mode() != "brand":
            payload["available_tenants"] = _list_available_tenants(active_store)
        return payload

    @app.get("/api/v1/config")
    async def get_config(request: Request) -> dict[str, Any]:
        scope = resolve_scope(request, active_store)
        return _build_config_payload(scope)

    @app.get("/b/{slug}/api/v1/config")
    async def get_brand_config(slug: str, request: Request) -> dict[str, Any]:
        scope = resolve_scope(request, active_store, route_slug=slug)
        return _build_config_payload(scope)

    # ------------------------------------------------------------------
    # Zero-LLM Instant Filter & Detail Endpoints
    # ------------------------------------------------------------------

    def _query_venues(
        scope: TenantScope,
        *,
        q: str,
        price: str | None,
        max_price: int | None,
        dietary: str | None,
        allergen_exclude: str | None,
        cuisine: str | None,
        region: str | None,
        city: str | None,
        lat: float | None,
        lng: float | None,
        radius_km: float | None,
        limit: int,
        sort_by: Literal["relevance", "rating", "price_asc", "price_desc", "distance"],
    ) -> dict[str, Any]:
        for fname, fval in (("lat", lat), ("lng", lng), ("radius_km", radius_km)):
            if fval is not None and not math.isfinite(fval):
                raise HTTPException(status_code=422, detail=f"{fname} must be a finite number.")

        t0 = time.perf_counter()
        filters = SearchFilters(
            price_tiers=_parse_csv_list(price, field_name="price", max_item_len=8),
            max_price=max_price,
            city=sanitize_text_input(city, max_length=100) if city else None,
            region=sanitize_text_input(region, max_length=100) if region else None,
            cuisines=_parse_csv_list(cuisine, field_name="cuisine"),
            dietary_required=_parse_csv_list(dietary, field_name="dietary"),
            allergen_exclude=_parse_csv_list(allergen_exclude, field_name="allergen_exclude"),
            user_lat=lat,
            user_lng=lng,
            radius_km=radius_km,
        )
        clean_q = sanitize_text_input(q or "", max_length=500)
        results = active_store.search_hybrid(scope, query=clean_q, filters=filters, limit=limit)
        sorted_results = _sort_results(results, sort_by)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return {
            "status": "ok" if sorted_results else "no_matches",
            "tenant_id": scope.tenant_id,
            "mode": scope.mode,
            "total_returned": len(sorted_results),
            "elapsed_ms": elapsed_ms,
            "venues": [r.model_dump() for r in sorted_results],
        }

    @app.get("/api/v1/venues")
    async def list_venues_api(
        request: Request,
        q: str = Query(default="", max_length=500),
        price: str | None = Query(default=None, max_length=200),
        max_price: int | None = Query(default=None, ge=1, le=4),
        dietary: str | None = Query(default=None, max_length=200),
        allergen_exclude: str | None = Query(default=None, max_length=200),
        cuisine: str | None = Query(default=None, max_length=200),
        region: str | None = Query(default=None, max_length=200),
        city: str | None = Query(default=None, max_length=200),
        lat: float | None = Query(default=None, ge=-90.0, le=90.0),
        lng: float | None = Query(default=None, ge=-180.0, le=180.0),
        radius_km: float | None = Query(default=None, gt=0.0, le=20000.0),
        limit: int = Query(default=12, ge=1, le=50),
        sort_by: Literal["relevance", "rating", "price_asc", "price_desc", "distance"] = Query(
            default="relevance"
        ),
    ) -> dict[str, Any]:
        scope = resolve_scope(request, active_store)
        return _query_venues(
            scope,
            q=q,
            price=price,
            max_price=max_price,
            dietary=dietary,
            allergen_exclude=allergen_exclude,
            cuisine=cuisine,
            region=region,
            city=city,
            lat=lat,
            lng=lng,
            radius_km=radius_km,
            limit=limit,
            sort_by=sort_by,
        )

    @app.get("/b/{slug}/api/v1/venues")
    async def list_brand_venues_api(
        slug: str,
        request: Request,
        q: str = Query(default="", max_length=500),
        price: str | None = Query(default=None, max_length=200),
        max_price: int | None = Query(default=None, ge=1, le=4),
        dietary: str | None = Query(default=None, max_length=200),
        allergen_exclude: str | None = Query(default=None, max_length=200),
        cuisine: str | None = Query(default=None, max_length=200),
        region: str | None = Query(default=None, max_length=200),
        city: str | None = Query(default=None, max_length=200),
        lat: float | None = Query(default=None, ge=-90.0, le=90.0),
        lng: float | None = Query(default=None, ge=-180.0, le=180.0),
        radius_km: float | None = Query(default=None, gt=0.0, le=20000.0),
        limit: int = Query(default=12, ge=1, le=50),
        sort_by: Literal["relevance", "rating", "price_asc", "price_desc", "distance"] = Query(
            default="relevance"
        ),
    ) -> dict[str, Any]:
        scope = resolve_scope(request, active_store, route_slug=slug)
        return _query_venues(
            scope,
            q=q,
            price=price,
            max_price=max_price,
            dietary=dietary,
            allergen_exclude=allergen_exclude,
            cuisine=cuisine,
            region=region,
            city=city,
            lat=lat,
            lng=lng,
            radius_km=radius_km,
            limit=limit,
            sort_by=sort_by,
        )

    def _venue_detail_payload(scope: TenantScope, venue_id: str) -> dict[str, Any]:
        venue: VenueRecord | None = active_store.get_venue(scope, venue_id)
        if venue is None:
            raise HTTPException(status_code=404, detail="Venue not found.")
        _, review, _ = active_store.find_review(scope, venue.name)
        menus = active_store.get_menu_items(scope, venue_id=venue.id)
        rooms = active_store.get_private_dining_rooms(scope, venue_id=venue.id)
        tenant_cfg = active_store.get_tenant_config(scope)

        allergen_summary: dict[str, dict[str, int]] = {}
        if menus:
            for allergen in ("gluten", "nuts", "shellfish", "dairy", "soy", "egg", "sesame"):
                chk = active_store.check_allergen_matrix(scope, allergen, venue_id=venue.id)
                allergen_summary[allergen] = {
                    "safe": len(chk.safe),
                    "contains": len(chk.contains),
                    "trace_risk": len(chk.trace_risk),
                    "unknown": len(chk.unknown),
                }

        return {
            "status": "found",
            "tenant_id": scope.tenant_id,
            "mode": scope.mode,
            "venue": venue.model_dump(),
            "review": review.model_dump() if review else None,
            "menu_items": [m.model_dump() for m in menus],
            "allergen_summary": allergen_summary,
            "allergen_disclaimer": tenant_cfg.allergen_disclaimer if tenant_cfg else "",
            "private_dining_rooms": [r.model_dump() for r in rooms],
        }

    @app.get("/api/v1/venues/{venue_id}")
    async def get_venue_detail_api(venue_id: str, request: Request) -> dict[str, Any]:
        scope = resolve_scope(request, active_store)
        return _venue_detail_payload(scope, venue_id)

    @app.get("/b/{slug}/api/v1/venues/{venue_id}")
    async def get_brand_venue_detail_api(
        slug: str, venue_id: str, request: Request
    ) -> dict[str, Any]:
        scope = resolve_scope(request, active_store, route_slug=slug)
        return _venue_detail_payload(scope, venue_id)

    # ------------------------------------------------------------------
    # Two-Stage SSE Concierge Endpoint
    # ------------------------------------------------------------------

    async def _chat_stream_response(
        scope: TenantScope, body: ChatStreamRequest
    ) -> StreamingResponse:
        async def event_generator() -> AsyncIterator[str]:
            try:
                t_start = time.perf_counter()
                tenant_cfg = active_store.get_tenant_config(scope)
                prior_dict = body.session_state.model_dump() if body.session_state else None

                # Tier 1: Intent extraction + multi-turn state merge
                intent: SearchIntent = router.extract_intent(
                    prompt=body.message,
                    scope=scope,
                    prior_state=prior_dict,
                )

                # Merge any explicit typed UI filter overrides from request body
                if body.filters is not None:
                    f_in = body.filters
                    if f_in.price_tiers:
                        intent.price_tiers = list(f_in.price_tiers)
                    if f_in.dietary_required:
                        intent.dietary_required = list(f_in.dietary_required)
                    if f_in.allergen_exclude:
                        intent.allergen_exclude = list(f_in.allergen_exclude)
                    if f_in.cuisines:
                        intent.cuisines = list(f_in.cuisines)
                    if f_in.region:
                        intent.region = sanitize_text_input(f_in.region, max_length=64)
                    if f_in.city:
                        intent.city = sanitize_text_input(f_in.city, max_length=64)
                    if f_in.user_lat is not None and f_in.user_lng is not None:
                        intent.user_lat = f_in.user_lat
                        intent.user_lng = f_in.user_lng
                    if f_in.radius_km is not None:
                        intent.radius_km = f_in.radius_km

                # Stage 1: Execute deterministic SQLite lookup strictly within scope
                venues = []
                allergen_result = None
                menu_items = None
                private_rooms = None
                review_record = None
                elicitation_payload: dict[str, Any] | None = None
                elicitation_error: str | None = None

                if intent.intent_type == "off_brand":
                    venues = []
                elif intent.intent_type == "allergen" and intent.target_allergen:
                    allergen_result = active_store.check_allergen_matrix(
                        scope,
                        allergen=intent.target_allergen,
                        venue_id=intent.target_venue,
                    )
                    venues = active_store.search_hybrid(
                        scope,
                        query=intent.vibe_query,
                        filters=SearchFilters(
                            city=intent.city,
                            region=intent.region,
                            allergen_exclude=[intent.target_allergen],
                        ),
                        limit=6,
                    )
                elif intent.intent_type == "private_dining":
                    private_rooms = active_store.get_private_dining_rooms(
                        scope,
                        venue_id=intent.target_venue,
                        min_guests=intent.party_size,
                    )
                    venues = active_store.search_hybrid(scope, query=intent.vibe_query, limit=6)
                elif intent.intent_type == "menu":
                    menu_items = active_store.get_menu_items(scope, venue_id=intent.target_venue)
                    venues = active_store.search_hybrid(scope, query=intent.vibe_query, limit=6)
                elif intent.intent_type == "reserve":
                    target_venue_obj = (
                        active_store.get_venue(scope, intent.target_venue)
                        if intent.target_venue
                        else None
                    )
                    if target_venue_obj is not None:
                        venues = active_store.search_hybrid(
                            scope, query=target_venue_obj.name, limit=1
                        )
                        try:
                            elicitation_payload = booking_service.create_draft(
                                scope,
                                venue_id=target_venue_obj.id,
                                party_size=intent.party_size or 2,
                                requested_at=intent.datetime_hint or "Friday 7:00 PM",
                                dietary_notes=", ".join(intent.dietary_required),
                            )
                        except (BookingValidationError, BookingLimitError) as exc:
                            elicitation_error = str(exc)
                    else:
                        venues = active_store.search_hybrid(
                            scope,
                            query=intent.vibe_query,
                            filters=intent.to_search_filters(),
                            limit=5,
                        )
                else:
                    if intent.target_venue and intent.intent_type in ("detail", "review"):
                        target_v = active_store.get_venue(scope, intent.target_venue)
                        if target_v is not None:
                            _, review_record, _ = active_store.find_review(scope, target_v.name)
                            venues = active_store.search_hybrid(scope, query=target_v.name, limit=3)
                    if not venues:
                        venues = active_store.search_hybrid(
                            scope,
                            query=intent.vibe_query,
                            filters=intent.to_search_filters(),
                            limit=8,
                        )
                        venues = _sort_results(venues, intent.sort_by)

                t_stage1_ms = round((time.perf_counter() - t_start) * 1000.0, 2)

                # Emit Event 1: cards (instant deterministic visual results)
                cards_event: dict[str, Any] = {
                    "tenant_id": scope.tenant_id,
                    "scope_mode": scope.mode,
                    "intent_type": intent.intent_type,
                    "applied_filters": intent.to_search_filters().model_dump(exclude_none=True),
                    "venues": [v.model_dump() for v in venues],
                }
                if allergen_result is not None:
                    cards_event["allergen_matrix"] = allergen_result.model_dump()
                if private_rooms is not None:
                    cards_event["private_dining_rooms"] = [r.model_dump() for r in private_rooms]
                if menu_items is not None:
                    cards_event["menu_items"] = [m.model_dump() for m in menu_items[:12]]
                yield _format_sse("cards", cards_event)

                # Stage 2: Tier-2 Grounded Synthesis (buffered through CompetitorLeakGuard in Brand Mode)
                synth = await router.synthesize_response(
                    prompt=body.message,
                    scope=scope,
                    tenant=tenant_cfg,
                    intent=intent,
                    venues=venues,
                    allergen_result=allergen_result,
                    menu_items=menu_items,
                    private_rooms=private_rooms,
                    review=review_record,
                    elicitation=elicitation_payload,
                    elicitation_error=elicitation_error,
                )

                # Emit Event 2: token stream
                async for delta in router.stream_tokens(synth["text"]):
                    yield _format_sse("token", {"delta": delta})

                # Emit Event 3: elicitation (ONLY for reserve drafts — 0 confirmed DB rows!)
                if elicitation_payload is not None:
                    yield _format_sse("elicitation", elicitation_payload)

                # Emit Event 4: done
                total_ms = round((time.perf_counter() - t_start) * 1000.0, 2)
                done_event = {
                    "timings_ms": {
                        "stage1_sql_hybrid": t_stage1_ms,
                        "total": total_ms,
                    },
                    "provider": synth["provider"],
                    "model": synth["model"],
                    "citations": synth["citations"],
                    "applied_filters": intent.to_search_filters().model_dump(exclude_none=True),
                    "session_state": intent.model_dump(),
                    "cache_hit": synth["cache_hit"],
                    "leak_guard_triggered": synth["leak_guard_triggered"],
                }
                yield _format_sse("done", done_event)
            except Exception as exc:  # noqa: BLE001
                logger.exception("Unhandled SSE stream error (%s)", type(exc).__name__)
                yield _format_sse(
                    "error",
                    {"detail": "Unable to complete concierge response. Please retry."},
                )

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-store, no-cache, must-revalidate, no-transform",
                "X-Accel-Buffering": "no",
            },
        )

    @app.post("/api/v1/chat/stream")
    async def chat_stream_api(body: ChatStreamRequest, request: Request) -> StreamingResponse:
        scope = resolve_scope(
            request,
            active_store,
            body_tenant_id=body.tenant_id,
            body_tenant_slug=body.tenant_slug,
        )
        return await _chat_stream_response(scope, body)

    @app.post("/b/{slug}/api/v1/chat/stream")
    async def brand_chat_stream_api(
        slug: str, body: ChatStreamRequest, request: Request
    ) -> StreamingResponse:
        scope = resolve_scope(
            request,
            active_store,
            route_slug=slug,
            body_tenant_id=body.tenant_id,
            body_tenant_slug=body.tenant_slug,
        )
        return await _chat_stream_response(scope, body)

    # ------------------------------------------------------------------
    # 2-Phase HITL Signed Reservation Endpoints
    # ------------------------------------------------------------------

    def _handle_create_draft(
        scope: TenantScope, body: ReservationDraftRequest
    ) -> dict[str, Any]:
        try:
            return booking_service.create_draft(
                scope,
                venue_id=body.venue_id,
                party_size=body.party_size,
                requested_at=body.requested_at,
                guest_name=body.guest_name,
                guest_email=body.guest_email,
                guest_phone=body.guest_phone,
                dietary_notes=body.dietary_notes,
                special_requests=body.special_requests,
                ttl_seconds=body.ttl_seconds,
            )
        except BookingNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        except BookingLimitError as exc:
            headers = {"Retry-After": "60"} if exc.status_code == 429 else None
            raise HTTPException(
                status_code=exc.status_code, detail=str(exc), headers=headers
            ) from None
        except BookingValidationError as exc:
            raise HTTPException(
                status_code=422,
                detail={"message": str(exc), **exc.details},
            ) from None

    def _handle_confirm_draft(
        scope: TenantScope, body: ReservationConfirmRequest
    ) -> dict[str, Any]:
        try:
            return booking_service.confirm_draft(
                scope,
                draft_id=body.draft_id,
                confirmation_token=body.confirmation_token,
                idempotency_key=body.idempotency_key,
                guest_name=body.guest_name,
                guest_email=body.guest_email,
                guest_phone=body.guest_phone,
                dietary_notes=body.dietary_notes,
                special_requests=body.special_requests,
            )
        except BookingNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        except BookingAuthError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from None
        except BookingExpiredError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        except BookingConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        except BookingValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

    @app.post("/api/v1/reservations/draft")
    async def create_reservation_draft_api(
        body: ReservationDraftRequest, request: Request
    ) -> dict[str, Any]:
        scope = resolve_scope(
            request,
            active_store,
            body_tenant_id=body.tenant_id,
            body_tenant_slug=body.tenant_slug,
        )
        return _handle_create_draft(scope, body)

    @app.post("/b/{slug}/api/v1/reservations/draft")
    async def create_brand_reservation_draft_api(
        slug: str, body: ReservationDraftRequest, request: Request
    ) -> dict[str, Any]:
        scope = resolve_scope(
            request,
            active_store,
            route_slug=slug,
            body_tenant_id=body.tenant_id,
            body_tenant_slug=body.tenant_slug,
        )
        return _handle_create_draft(scope, body)

    @app.post("/api/v1/reservations/confirm")
    async def confirm_reservation_api(
        body: ReservationConfirmRequest, request: Request
    ) -> dict[str, Any]:
        scope = resolve_scope(
            request,
            active_store,
            body_tenant_id=body.tenant_id,
            body_tenant_slug=body.tenant_slug,
        )
        return _handle_confirm_draft(scope, body)

    @app.post("/b/{slug}/api/v1/reservations/confirm")
    async def confirm_brand_reservation_api(
        slug: str, body: ReservationConfirmRequest, request: Request
    ) -> dict[str, Any]:
        scope = resolve_scope(
            request,
            active_store,
            route_slug=slug,
            body_tenant_id=body.tenant_id,
            body_tenant_slug=body.tenant_slug,
        )
        return _handle_confirm_draft(scope, body)

    # Mount Static Commercial SPA Assets & Dual-Mode HTML Entrypoints
    if WEB_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    async def serve_discovery_spa(request: Request) -> FileResponse:
        resolve_scope(request, active_store)
        if not INDEX_HTML_PATH.is_file():
            raise HTTPException(status_code=404, detail="Web UI assets not found.")
        return FileResponse(str(INDEX_HTML_PATH), media_type="text/html; charset=utf-8")

    @app.get("/b/{slug}", include_in_schema=False)
    async def serve_brand_spa(slug: str, request: Request) -> FileResponse:
        resolve_scope(request, active_store, route_slug=slug)
        if not INDEX_HTML_PATH.is_file():
            raise HTTPException(status_code=404, detail="Web UI assets not found.")
        return FileResponse(str(INDEX_HTML_PATH), media_type="text/html; charset=utf-8")

    # Mount FastMCP Streamable HTTP /mcp routes directly (zero 307 redirect, zero root hijack)
    for route in mcp_app.routes:
        app.router.routes.append(route)

    return app


app = create_app()


def resolve_api_binding() -> tuple[str, int]:
    """Resolve FastAPI bind host and port (PORT -> 8080, HOST -> 0.0.0.0 if PORT set else 127.0.0.1)."""
    raw_port = os.environ.get("PORT", "").strip() or "8080"
    port = int(raw_port)
    default_host = "0.0.0.0" if os.environ.get("PORT", "").strip() else "127.0.0.1"
    host = os.environ.get("HOST", "").strip() or default_host
    return host, port


if __name__ == "__main__":
    import uvicorn

    bind_host, bind_port = resolve_api_binding()
    uvicorn.run(
        "api:app",
        host=bind_host,
        port=bind_port,
        reload=False,
        proxy_headers=True,
        server_header=False,
        timeout_keep_alive=30,
    )
