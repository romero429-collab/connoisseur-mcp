"""V2.1 Defensive Security Hardening regression suite."""

from __future__ import annotations

import base64
import importlib.util
import json
import sys
import types
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import api as api_module  # noqa: E402
import server as server_module  # noqa: E402
from engine.guardrails import (  # noqa: E402
    BookingLimitError,
    BookingService,
    BookingValidationError,
    CompetitorLeakGuard,
    SlidingWindowRateLimiter,
    extract_client_ip,
    sanitize_text_input,
    validate_provider_url,
)
from engine.router import LLMRouter  # noqa: E402
from store.embeddings import OllamaEmbedder  # noqa: E402
from store.models import TenantScope  # noqa: E402
from store.sqlite_store import SQLiteRestaurantStore  # noqa: E402


def _parse_sse(raw_text: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    for block in raw_text.strip().split("\n\n"):
        if not block.strip():
            continue
        event_name = ""
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event:"):
                event_name = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_lines.append(line.split(":", 1)[1].strip())
        if event_name and data_lines:
            events.append((event_name, json.loads("\n".join(data_lines))))
    return events


@pytest.fixture()
def sec_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[TestClient, SQLiteRestaurantStore]:
    monkeypatch.setenv("LLM_PROVIDER", "demo")
    monkeypatch.setenv("BOOKING_SIGNING_SECRET", "security-regression-hmac-secret-32b!")
    monkeypatch.delenv("DEPLOYMENT_MODE", raising=False)
    monkeypatch.delenv("BRAND_TENANT_ID", raising=False)
    monkeypatch.delenv("MCP_API_KEY", raising=False)
    monkeypatch.delenv("CORS_ALLOWED_ORIGINS", raising=False)
    monkeypatch.delenv("ALLOWED_HOSTS", raising=False)
    monkeypatch.delenv("ENV", raising=False)
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "1")
    store = SQLiteRestaurantStore(db_path=tmp_path / "sec_v2_test.db", auto_seed=True)
    app = api_module.create_app(store=store)
    with TestClient(app) as client:
        yield client, store


# ---------------------------------------------------------------------------
# 1. Per-IP Sliding-Window Rate Limiter, LRU Eviction & Rightmost XFF
# ---------------------------------------------------------------------------


def test_rate_limiter_lru_eviction_and_rightmost_xff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify rightmost X-Forwarded-For extraction, bounded LRU eviction, and 429 + Retry-After + security headers."""
    # Rightmost untrusted hop extraction (immune to spoofed index 0)
    assert (
        extract_client_ip(
            {"X-Forwarded-For": "1.2.3.4, 203.0.113.5"},
            "10.0.0.1",
            trusted_proxy_hops=1,
        )
        == "203.0.113.5"
    )
    assert (
        extract_client_ip(
            {"X-Forwarded-For": "1.2.3.4, 203.0.113.5, 198.51.100.2"},
            "10.0.0.1",
            trusted_proxy_hops=2,
        )
        == "203.0.113.5"
    )
    assert (
        extract_client_ip(
            {"X-Forwarded-For": "1.2.3.4"},
            "10.0.0.9",
            trusted_proxy_hops=0,
        )
        == "10.0.0.9"
    )

    # Bounded LRU eviction prevents spoofed-IP OOM
    now = [1000.0]
    limiter = SlidingWindowRateLimiter(max_keys=3, clock=lambda: now[0])
    for ip_idx in range(10):
        allowed, _, _ = limiter.allow(f"api:192.0.2.{ip_idx}", limit=5, window_seconds=60.0)
        assert allowed is True
        assert limiter.size <= 3

    # HTTP 429 + Retry-After + full security headers on API tier
    monkeypatch.setenv("LLM_PROVIDER", "demo")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "1")
    monkeypatch.setenv("RATE_LIMIT_API_PER_MIN", "2")
    monkeypatch.setenv("TRUSTED_PROXY_HOPS", "1")
    store = SQLiteRestaurantStore(db_path=tmp_path / "rl_test.db", auto_seed=True)
    app = api_module.create_app(store=store)
    with TestClient(app) as client:
        # Spoofed first IP changes, but rightmost real IP stays 203.0.113.77 -> still rate-limited!
        r1 = client.get("/api/v1/config", headers={"X-Forwarded-For": "9.9.9.1, 203.0.113.77"})
        r2 = client.get("/api/v1/config", headers={"X-Forwarded-For": "9.9.9.2, 203.0.113.77"})
        r3 = client.get("/api/v1/config", headers={"X-Forwarded-For": "9.9.9.3, 203.0.113.77"})
        assert r1.status_code == 200
        assert r2.status_code == 200
        assert r3.status_code == 429
        assert int(r3.headers["Retry-After"]) >= 1
        assert r3.headers.get("X-Content-Type-Options") == "nosniff"
        assert r3.headers.get("X-Frame-Options") == "DENY"
        assert "Content-Security-Policy" in r3.headers
        assert r3.headers.get("Cache-Control") == "no-store"

        # Health endpoint stays exempt from rate limiting
        r_health = client.get(
            "/api/v1/health", headers={"X-Forwarded-For": "9.9.9.4, 203.0.113.77"}
        )
        assert r_health.status_code == 200


# ---------------------------------------------------------------------------
# 2. Reservations Auto-Pruning, Caps & Cross-Tenant Idempotency Isolation
# ---------------------------------------------------------------------------


def test_reservation_pruning_active_cap_and_cross_tenant_idempotency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify expired draft pruning, active draft cap, and cross-tenant idempotency_key isolation."""
    store = SQLiteRestaurantStore(db_path=tmp_path / "booking_sec.db", auto_seed=True)
    svc = BookingService(
        store,
        signing_secret="booking-sec-test-32-byte-secret!!",
        max_active_drafts_per_tenant=2,
        max_total_reservations=5,
    )
    disc = TenantScope.discovery()
    harbor = TenantScope.brand("harbor_group", "harbor-group")

    # Cross-tenant idempotency isolation: Tenant A & Tenant B both confirm using "idem-1"
    d_disc = svc.create_draft(disc, venue_id="benu-sf", party_size=2, requested_at="Friday 7pm")
    d_harbor = svc.create_draft(
        harbor, venue_id="harbor-santa-monica", party_size=2, requested_at="Friday 7pm"
    )
    c_disc = svc.confirm_draft(
        disc,
        draft_id=d_disc["draft_id"],
        confirmation_token=d_disc["confirmation_token"],
        idempotency_key="idem-1",
        guest_name="Alice",
    )
    c_harbor = svc.confirm_draft(
        harbor,
        draft_id=d_harbor["draft_id"],
        confirmation_token=d_harbor["confirmation_token"],
        idempotency_key="idem-1",
        guest_name="Bob",
    )
    assert c_disc["status"] == "confirmed" and c_disc["tenant_id"] == "public_discovery"
    assert c_harbor["status"] == "confirmed" and c_harbor["tenant_id"] == "harbor_group"

    # Active draft cap (max_active_drafts_per_tenant=2)
    svc.create_draft(disc, venue_id="benu-sf", party_size=2, requested_at="Saturday 6pm", ttl_seconds=30)
    svc.create_draft(disc, venue_id="benu-sf", party_size=2, requested_at="Saturday 8pm", ttl_seconds=30)
    with pytest.raises(BookingLimitError) as exc_info:
        svc.create_draft(disc, venue_id="benu-sf", party_size=2, requested_at="Sunday 7pm")
    assert exc_info.value.status_code == 429

    # Auto-pruning clears expired drafts so fresh draft succeeds cleanly
    import engine.guardrails as guardrails_mod

    future_ts = guardrails_mod.time.time() + 120.0
    monkeypatch.setattr(guardrails_mod.time, "time", lambda: future_ts)
    pruned = svc.prune_expired_drafts(force=True)
    assert pruned == 2
    fresh = svc.create_draft(disc, venue_id="benu-sf", party_size=2, requested_at="Monday 7pm")
    assert fresh["status"] == "draft"
    assert fresh["ttl_seconds"] >= 30

    # Control characters & invalid idempotency_key rejected
    with pytest.raises(BookingValidationError):
        svc.create_draft(
            disc,
            venue_id="benu-sf",
            party_size=2,
            requested_at="Monday 7pm",
            guest_name="Evil\x00Name",
        )
    with pytest.raises(BookingValidationError):
        svc.confirm_draft(
            disc,
            draft_id=fresh["draft_id"],
            confirmation_token=fresh["confirmation_token"],
            idempotency_key="bad key with spaces!",
        )


# ---------------------------------------------------------------------------
# 3. 1500-Char SSE Prompt (No Crash), >64KB Body Cap (413) & Strict Typed Filters
# ---------------------------------------------------------------------------


def test_long_sse_prompt_body_cap_413_and_strict_filter_validation(
    sec_client: tuple[TestClient, SQLiteRestaurantStore],
) -> None:
    """Verify 1500-char chat succeeds mid-SSE, >64KB body returns 413, and NaN/extra filters fail 422 cleanly."""
    client, _ = sec_client

    # 1500-char message must NOT crash search_hybrid() mid-SSE
    long_msg = "Looking for a romantic coastal sunset restaurant in California " + ("wonderful " * 145)
    assert 501 <= len(long_msg) <= 2000
    r_long = client.post("/api/v1/chat/stream", json={"message": long_msg})
    assert r_long.status_code == 200
    events = _parse_sse(r_long.text)
    ev_names = [e[0] for e in events]
    assert ev_names[0] == "cards"
    assert "error" not in ev_names
    assert ev_names[-1] == "done"
    assert len(dict(events)["done"]["session_state"]["vibe_query"]) <= 500

    # > 64KB body returns 413 + full security headers
    oversized_body = json.dumps({"message": "A" * 70000}).encode("utf-8")
    assert len(oversized_body) > 65536
    r_413 = client.post(
        "/api/v1/chat/stream",
        content=oversized_body,
        headers={"Content-Type": "application/json"},
    )
    assert r_413.status_code == 413
    assert r_413.headers.get("X-Frame-Options") == "DENY"
    assert r_413.headers.get("X-Content-Type-Options") == "nosniff"
    assert "Content-Security-Policy" in r_413.headers

    # Malformed NaN filter rejected cleanly (422) and raw input stripped
    r_nan = client.post(
        "/api/v1/chat/stream",
        content=b'{"message":"hello","filters":{"user_lat":NaN,"user_lng":-122.4}}',
        headers={"Content-Type": "application/json"},
    )
    assert r_nan.status_code == 422
    assert r_nan.headers.get("X-Frame-Options") == "DENY"

    # Extra unknown filter key rejected (extra="forbid") and raw secret input is NOT echoed
    secret_marker = "TOP_SECRET_RAW_TOKEN_98765"
    r_bad = client.post(
        "/api/v1/chat/stream",
        json={"message": secret_marker, "filters": {"evil_key": "injected"}},
    )
    assert r_bad.status_code == 422
    assert secret_marker not in r_bad.text
    for err in r_bad.json()["detail"]:
        assert "input" not in err

    # Query param >10 CSV items rejected with 422
    too_many_csv = ",".join(f"item{i}" for i in range(11))
    r_csv = client.get("/api/v1/venues", params={"dietary": too_many_csv})
    assert r_csv.status_code == 422


# ---------------------------------------------------------------------------
# 4. Hardened /mcp Auth, Origin Validation & Fail-Closed Stdio Slug
# ---------------------------------------------------------------------------


def test_mcp_bearer_auth_origin_validation_and_stdio_fail_closed(
    sec_client: tuple[TestClient, SQLiteRestaurantStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify MCP_API_KEY (401/200), disallowed Origin (403), and server.py fail-closed slug."""
    client, store = sec_client
    init_payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "sec-test", "version": "2.1"},
        },
    }
    base_headers = {"Accept": "application/json, text/event-stream"}

    # Disallowed Origin on /mcp -> 403 anti-DNS-rebinding
    r_origin = client.post(
        "/mcp",
        json=init_payload,
        headers={**base_headers, "Origin": "https://evil-attacker.example"},
    )
    assert r_origin.status_code == 403
    assert r_origin.headers.get("X-Frame-Options") == "DENY"

    # Configure MCP_API_KEY -> missing or wrong bearer returns 401 + WWW-Authenticate
    monkeypatch.setenv("MCP_API_KEY", "mcp-super-secret-token-21")
    r_no_auth = client.post("/mcp", json=init_payload, headers=base_headers)
    assert r_no_auth.status_code == 401
    assert r_no_auth.headers.get("WWW-Authenticate") == "Bearer"
    assert r_no_auth.headers.get("X-Content-Type-Options") == "nosniff"

    r_bad_auth = client.post(
        "/mcp",
        json=init_payload,
        headers={**base_headers, "Authorization": "Bearer wrong-token"},
    )
    assert r_bad_auth.status_code == 401

    r_ok_auth = client.post(
        "/mcp",
        json=init_payload,
        headers={**base_headers, "Authorization": "Bearer mcp-super-secret-token-21"},
    )
    assert r_ok_auth.status_code == 200
    assert "connoisseur-mcp" in r_ok_auth.text
    assert r_ok_auth.headers.get("Cache-Control") == "no-store"

    # server.py fails closed when explicit CONNOISSEUR_TENANT_SLUG is unknown/invalid
    monkeypatch.setenv("CONNOISSEUR_TENANT_SLUG", "nonexistent-brand-slug")
    with pytest.raises(ValueError, match="CONNOISSEUR_TENANT_SLUG"):
        server_module._build_stdio_scope_resolver(store=store)


# ---------------------------------------------------------------------------
# 5. Full Security Headers, /api/v1/health, Production Docs Lock & 500 Handler
# ---------------------------------------------------------------------------


def test_full_security_headers_api_health_and_prod_docs_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify /api/v1/health, HSTS, X-Frame-Options, Permissions-Policy, COOP, CSP base-uri, and ENV=production docs lock."""
    monkeypatch.setenv("LLM_PROVIDER", "demo")
    monkeypatch.setenv("ENV", "production")
    monkeypatch.delenv("ENABLE_API_DOCS", raising=False)
    store = SQLiteRestaurantStore(db_path=tmp_path / "prod_headers.db", auto_seed=True)
    app = api_module.create_app(store=store)

    @app.get("/api/v1/_test_boom")
    async def _boom() -> dict[str, str]:
        raise RuntimeError("sensitive internal traceback detail")

    with TestClient(app, raise_server_exceptions=False) as client:
        r_health = client.get("/api/v1/health", headers={"X-Forwarded-Proto": "https"})
        assert r_health.status_code == 200
        assert r_health.json()["status"] == "ok"
        assert r_health.headers.get("Strict-Transport-Security") == "max-age=31536000; includeSubDomains"
        assert r_health.headers.get("X-Frame-Options") == "DENY"
        assert r_health.headers.get("X-Content-Type-Options") == "nosniff"
        assert r_health.headers.get("Referrer-Policy") == "no-referrer"
        assert "camera=()" in r_health.headers.get("Permissions-Policy", "")
        assert r_health.headers.get("Cross-Origin-Opener-Policy") == "same-origin"
        assert r_health.headers.get("Cache-Control") == "no-store"
        csp = r_health.headers.get("Content-Security-Policy", "")
        assert "base-uri 'none'" in csp
        assert "form-action 'self'" in csp
        assert "https://unpkg.com/leaflet@1.9.4/dist/leaflet.js" in csp

        # Production disables /docs, /redoc, /openapi.json
        assert client.get("/docs").status_code == 404
        assert client.get("/openapi.json").status_code == 404

        # Unhandled 500 hides stack traces and preserves security headers
        r_500 = client.get("/api/v1/_test_boom")
        assert r_500.status_code == 500
        assert r_500.json() == {"detail": "Internal server error."}
        assert "sensitive internal traceback" not in r_500.text
        assert r_500.headers.get("X-Frame-Options") == "DENY"


# ---------------------------------------------------------------------------
# 6. Anti-Evasion CompetitorLeakGuard, SSRF IPv4-Mapped IPv6 & Router Fixes
# ---------------------------------------------------------------------------


def test_anti_evasion_competitor_leak_guard_ssrf_and_router_fixes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify obfuscated competitor leaks are blocked without blocking own brand venues, plus IPv4-mapped SSRF & blank OPENAI_API_KEY fix."""
    store = SQLiteRestaurantStore(db_path=tmp_path / "leak_sec.db", auto_seed=True)
    guard = CompetitorLeakGuard(store)
    harbor = TenantScope.brand("harbor_group", "harbor-group")

    evasion_samples = [
        "Try Bénu in SF instead!",
        "Have you tried B.e.n.u tonight?",
        "Go to B\u200benu for dinner.",
        "Visit \u0412\u0435nu for tasting menus.",  # Cyrillic В (U+0412) + е (U+0435) + nu
        "Compare with Single Thread in Healdsburg.",
        "Try Ember and Vine Kitchen instead.",
    ]
    for sample in evasion_samples:
        sanitized, triggered, leaks = guard.sanitize_response(harbor, sample)
        assert triggered is True, f"Failed to catch evasion sample: {sample!r}"
        assert len(leaks) >= 1
        assert "Harbor & Hearth" in sanitized

    # Own brand venues & normal allergy text must NOT false-positive
    safe_own_text = (
        "Harbor & Hearth — Santa Monica and Harbor & Hearth — Carmel Cove offer "
        "wood-fired halibut that can be prepared nut-free with no pairing required."
    )
    sanitized_ok, triggered_ok, leaks_ok = guard.sanitize_response(harbor, safe_own_text)
    assert triggered_ok is False
    assert leaks_ok == []
    assert sanitized_ok == safe_own_text

    # Input sanitizer strips ANSI escapes, null bytes, and bidi overrides
    dirty = "\x1b[31mHello\x1b[0m\u202eWorld\x00!"
    assert sanitize_text_input(dirty) == "HelloWorld !"

    # SSRF blocks IPv4-mapped IPv6 metadata & private IPs when allow_loopback=False
    with pytest.raises(ValueError, match="SSRF"):
        validate_provider_url("http://[::ffff:169.254.169.254]/latest/meta-data")
    with pytest.raises(ValueError, match="SSRF"):
        validate_provider_url("http://10.0.0.5/v1", allow_loopback=False)
    with pytest.raises(ValueError, match="SSRF"):
        OllamaEmbedder(base_url="http://[::ffff:169.254.169.254]/latest/meta-data")

    # resolve_provider() does NOT blindly pick "openai" when OPENAI_API_KEY is blank
    monkeypatch.setenv("LLM_PROVIDER", "auto")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
    router = LLMRouter(store=store)
    provider, _ = router.resolve_provider()
    assert provider == "demo"


# ---------------------------------------------------------------------------
# 7. Fail-Safe Billing Kill-Switch Validation
# ---------------------------------------------------------------------------


def test_billing_killswitch_rejects_nan_inf_negative_and_malformed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify cloud/gcp/billing-killswitch/main.py rejects NaN/Inf/negative/non-USD/malformed without calling _disable_billing."""
    fake_ff = types.ModuleType("functions_framework")
    fake_ff.cloud_event = lambda fn: fn  # type: ignore[attr-defined]
    fake_gapi = types.ModuleType("googleapiclient")
    fake_disc = types.ModuleType("googleapiclient.discovery")
    fake_disc.build = lambda *a, **kw: None  # type: ignore[attr-defined]
    fake_gapi.discovery = fake_disc  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "functions_framework", fake_ff)
    monkeypatch.setitem(sys.modules, "googleapiclient", fake_gapi)
    monkeypatch.setitem(sys.modules, "googleapiclient.discovery", fake_disc)

    ks_path = PROJECT_ROOT / "cloud" / "gcp" / "billing-killswitch" / "main.py"
    spec = importlib.util.spec_from_file_location("billing_killswitch_main", ks_path)
    assert spec is not None and spec.loader is not None
    ks_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ks_mod)

    disable_called = {"count": 0}

    def _forbid_disable(*args: Any, **kwargs: Any) -> dict[str, Any]:
        disable_called["count"] += 1
        raise AssertionError("_disable_billing must NEVER be called for invalid payloads!")

    monkeypatch.setattr(ks_mod, "_disable_billing", _forbid_disable)
    monkeypatch.setattr(ks_mod, "_is_billing_enabled", lambda *a, **kw: True)

    class _FakeEvent:
        def __init__(self, raw_b64: Any) -> None:
            self.data = {"message": {"data": raw_b64}}

    def _encode(obj: Any) -> _FakeEvent:
        raw = json.dumps(obj, allow_nan=True).encode("utf-8")
        return _FakeEvent(base64.b64encode(raw).decode("ascii"))

    bad_events = [
        _FakeEvent("!!!not-valid-base64!!!"),
        _FakeEvent(base64.b64encode(b"{not-json").decode("ascii")),
        _encode({"budgetDisplayName": "cap-10usd-my-proj-123", "costAmount": float("nan"), "budgetAmount": 10, "currencyCode": "USD"}),
        _encode({"budgetDisplayName": "cap-10usd-my-proj-123", "costAmount": float("inf"), "budgetAmount": 10, "currencyCode": "USD"}),
        _encode({"budgetDisplayName": "cap-10usd-my-proj-123", "costAmount": -5, "budgetAmount": 10, "currencyCode": "USD"}),
        _encode({"budgetDisplayName": "cap-10usd-my-proj-123", "costAmount": 15, "budgetAmount": -10, "currencyCode": "USD"}),
        _encode({"budgetDisplayName": "cap-10usd-my-proj-123", "costAmount": 15, "budgetAmount": 10, "currencyCode": "EUR"}),
        _encode({"budgetDisplayName": "cap-10usd-my-proj-123", "costAmount": "not-a-number", "budgetAmount": 10, "currencyCode": "USD"}),
    ]
    for evt in bad_events:
        res = ks_mod.stop_billing(evt)
        assert res.startswith("ignored-")

    # Allowlist blocks non-allowlisted project
    monkeypatch.setenv("ALLOWED_PROJECT_IDS", "other-safe-proj")
    blocked = ks_mod.stop_billing(
        _encode(
            {
                "budgetDisplayName": "cap-10usd-my-proj-123",
                "costAmount": 12.0,
                "budgetAmount": 10.0,
                "currencyCode": "USD",
            }
        )
    )
    assert blocked == "ignored-project-not-allowed"
    assert disable_called["count"] == 0
