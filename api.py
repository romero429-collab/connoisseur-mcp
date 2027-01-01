"""Connoisseur AI V2 Production FastAPI Application & Mounted Streamable HTTP /mcp Surface."""

from __future__ import annotations

import contextvars
import json
import logging
import os
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from engine.cache import LRUTTLCache
from engine.guardrails import (
    BookingAuthError,
    BookingConflictError,
    BookingExpiredError,
    BookingNotFoundError,
    BookingService,
    BookingValidationError,
    CompetitorLeakGuard,
)
from engine.router import LLMRouter, SearchIntent
from mcp_surface import create_mcp_server
from store.models import SearchFilters, TenantConfig, TenantScope, VenueRecord
from store.sqlite_store import SQLiteRestaurantStore

logger = logging.getLogger("connoisseur.api")

_CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self' https://unpkg.com; "
    "style-src 'self' 'unsafe-inline' https://unpkg.com https://fonts.googleapis.com; "
    "font-src 'self' https://fonts.gstatic.com; "
    "img-src 'self' data: https://*.tile.openstreetmap.org https://*.basemaps.cartocdn.com; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "frame-ancestors 'none'"
)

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
# Request Schemas
# ---------------------------------------------------------------------------


class ChatStreamRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=2000)
    session_state: dict[str, Any] | None = None
    filters: dict[str, Any] | None = None
    tenant_id: str | None = None
    tenant_slug: str | None = None


class ReservationDraftRequest(BaseModel):
    venue_id: str = Field(..., min_length=1, max_length=128)
    party_size: int = Field(..., ge=1, le=500)
    requested_at: str = Field(..., min_length=1, max_length=120)
    guest_name: str = Field(default="", max_length=120)
    guest_email: str = Field(default="", max_length=160)
    guest_phone: str = Field(default="", max_length=40)
    dietary_notes: str = Field(default="", max_length=500)
    special_requests: str = Field(default="", max_length=500)
    ttl_seconds: int | None = Field(default=None, ge=1, le=3600)
    tenant_id: str | None = None
    tenant_slug: str | None = None


class ReservationConfirmRequest(BaseModel):
    draft_id: str = Field(..., min_length=1, max_length=64)
    confirmation_token: str = Field(..., min_length=1, max_length=2048)
    idempotency_key: str = Field(..., min_length=1, max_length=128)
    guest_name: str | None = Field(default=None, max_length=120)
    guest_email: str | None = Field(default=None, max_length=160)
    guest_phone: str | None = Field(default=None, max_length=40)
    dietary_notes: str | None = Field(default=None, max_length=500)
    special_requests: str | None = Field(default=None, max_length=500)
    tenant_id: str | None = None
    tenant_slug: str | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _format_sse(event_name: str, payload: dict[str, Any]) -> str:
    return f"event: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _parse_csv_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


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
    """Server-locked TenantScope resolver enforcing zero-trust tenant isolation.

    - In ``DEPLOYMENT_MODE=brand``, locks EVERY request to ``BRAND_TENANT_ID`` and returns
      ``403`` on any client attempt to request a different tenant.
    - Otherwise resolves from ``route_slug`` or ``X-Tenant-Slug`` against the allowlisted
      ``tenants`` table (unknown slug -> ``404``), and rejects any mismatched client-supplied
      ``body_tenant_id`` / ``body_tenant_slug`` with ``403``.
    """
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
) -> FastAPI:
    """Create the production Connoisseur AI V2 FastAPI application with mounted /mcp."""
    active_store = store if store is not None else SQLiteRestaurantStore(db_path=db_path)
    cache = LRUTTLCache(max_entries=512, ttl_seconds=900.0)
    leak_guard = CompetitorLeakGuard(active_store)
    booking_service = BookingService(active_store, signing_secret=signing_secret)
    router = LLMRouter(store=active_store, cache=cache, leak_guard=leak_guard)

    mcp_server = create_mcp_server(
        store=active_store,
        scope_resolver=lambda: _CURRENT_MCP_SCOPE.get(),
        name="connoisseur-mcp",
        include_v2_tools=True,
    )
    mcp_app = mcp_server.http_app(path="/mcp")

    @asynccontextmanager
    async def lifespan(fastapi_app: FastAPI) -> AsyncIterator[None]:
        fastapi_app.state.store = active_store
        fastapi_app.state.cache = cache
        fastapi_app.state.leak_guard = leak_guard
        fastapi_app.state.booking_service = booking_service
        fastapi_app.state.router = router
        fastapi_app.state.mcp_server = mcp_server
        async with mcp_app.lifespan(fastapi_app):
            yield

    app = FastAPI(
        title="Connoisseur AI V2",
        version="2.0.0",
        description=(
            "Dual-Mode AI Restaurant Concierge & MCP 2.0 Platform "
            "(Mode 1 Discovery + Mode 2 Brand Concierge)."
        ),
        lifespan=lifespan,
    )

    # Zero-Trust Security Headers + /mcp TenantScope ContextVar Middleware
    @app.middleware("http")
    async def security_and_scope_middleware(request: Request, call_next: Any) -> Any:
        token: contextvars.Token[TenantScope] | None = None
        if request.url.path.startswith("/mcp"):
            try:
                mcp_scope = resolve_scope(request, active_store)
            except HTTPException as exc:
                from fastapi.responses import JSONResponse

                resp = JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
                resp.headers["Content-Security-Policy"] = _CSP_HEADER
                resp.headers["X-Content-Type-Options"] = "nosniff"
                resp.headers["Referrer-Policy"] = "no-referrer"
                return resp
            token = _CURRENT_MCP_SCOPE.set(mcp_scope)

        try:
            response = await call_next(request)
        finally:
            if token is not None:
                _CURRENT_MCP_SCOPE.reset(token)

        response.headers["Content-Security-Policy"] = _CSP_HEADER
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    # ------------------------------------------------------------------
    # Health & Config Endpoints
    # ------------------------------------------------------------------

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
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
        t0 = time.perf_counter()
        filters = SearchFilters(
            price_tiers=_parse_csv_list(price),
            max_price=max_price,
            city=city,
            region=region,
            cuisines=_parse_csv_list(cuisine),
            dietary_required=_parse_csv_list(dietary),
            allergen_exclude=_parse_csv_list(allergen_exclude),
            user_lat=lat,
            user_lng=lng,
            radius_km=radius_km,
        )
        results = active_store.search_hybrid(scope, query=q or "", filters=filters, limit=limit)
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
        price: str | None = Query(default=None),
        max_price: int | None = Query(default=None, ge=1, le=4),
        dietary: str | None = Query(default=None),
        allergen_exclude: str | None = Query(default=None),
        cuisine: str | None = Query(default=None),
        region: str | None = Query(default=None),
        city: str | None = Query(default=None),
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
        price: str | None = Query(default=None),
        max_price: int | None = Query(default=None, ge=1, le=4),
        dietary: str | None = Query(default=None),
        allergen_exclude: str | None = Query(default=None),
        cuisine: str | None = Query(default=None),
        region: str | None = Query(default=None),
        city: str | None = Query(default=None),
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
            t_start = time.perf_counter()
            tenant_cfg = active_store.get_tenant_config(scope)

            # Tier 1: Intent extraction + multi-turn state merge
            intent: SearchIntent = router.extract_intent(
                prompt=body.message,
                scope=scope,
                prior_state=body.session_state,
            )

            # Merge any explicit UI filter overrides from request body
            if body.filters:
                f_in = body.filters
                if f_in.get("price_tiers"):
                    intent.price_tiers = list(f_in["price_tiers"])
                if f_in.get("dietary_required"):
                    intent.dietary_required = list(f_in["dietary_required"])
                if f_in.get("allergen_exclude"):
                    intent.allergen_exclude = list(f_in["allergen_exclude"])
                if f_in.get("region"):
                    intent.region = str(f_in["region"])
                if f_in.get("city"):
                    intent.city = str(f_in["city"])
                if f_in.get("user_lat") is not None and f_in.get("user_lng") is not None:
                    intent.user_lat = float(f_in["user_lat"])
                    intent.user_lng = float(f_in["user_lng"])
                if f_in.get("radius_km") is not None:
                    intent.radius_km = float(f_in["radius_km"])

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
                    except BookingValidationError as exc:
                        elicitation_error = str(exc)
                else:
                    venues = active_store.search_hybrid(
                        scope, query=intent.vibe_query, filters=intent.to_search_filters(), limit=5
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

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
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
        # Enforce locked DEPLOYMENT_MODE=brand if active
        resolve_scope(request, active_store)
        if not INDEX_HTML_PATH.is_file():
            raise HTTPException(status_code=404, detail="Web UI assets not found.")
        return FileResponse(str(INDEX_HTML_PATH), media_type="text/html; charset=utf-8")

    @app.get("/b/{slug}", include_in_schema=False)
    async def serve_brand_spa(slug: str, request: Request) -> FileResponse:
        # Validates slug against allowlisted tenants (404 unknown, 403 cross-brand when locked)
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
    """Resolve FastAPI bind host and port (PORT -> GRADIO_SERVER_PORT -> 8080)."""
    raw_port = (
        os.environ.get("PORT", "").strip()
        or os.environ.get("GRADIO_SERVER_PORT", "").strip()
        or "8080"
    )
    port = int(raw_port)
    default_host = "0.0.0.0" if os.environ.get("PORT", "").strip() else "127.0.0.1"
    host = (
        os.environ.get("HOST", "").strip()
        or os.environ.get("GRADIO_SERVER_NAME", "").strip()
        or default_host
    )
    return host, port


if __name__ == "__main__":
    import uvicorn

    bind_host, bind_port = resolve_api_binding()
    uvicorn.run("api:app", host=bind_host, port=bind_port, reload=False)
