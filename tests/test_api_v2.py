"""Sprint 2 verification suite: LLMRouter, HITL bookings, leak guard, SSRF guard, FastAPI & /mcp."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import api as api_module  # noqa: E402
from engine.cache import LRUTTLCache  # noqa: E402
from engine.guardrails import (  # noqa: E402
    CompetitorLeakGuard,
    validate_provider_url,
)
from store.models import TenantScope  # noqa: E402
from store.sqlite_store import SQLiteRestaurantStore  # noqa: E402


def _parse_sse_stream(raw_text: str) -> list[tuple[str, dict[str, Any]]]:
    """Parse standard SSE ``event: <name>\\ndata: <json>\\n\\n`` frames."""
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
def test_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[TestClient, SQLiteRestaurantStore]:
    """Isolated FastAPI TestClient backed by a fresh SQLite DB in deterministic demo mode."""
    monkeypatch.setenv("LLM_PROVIDER", "demo")
    monkeypatch.delenv("DEPLOYMENT_MODE", raising=False)
    monkeypatch.delenv("BRAND_TENANT_ID", raising=False)
    monkeypatch.setenv("BOOKING_SIGNING_SECRET", "unit-test-hmac-secret-key-32-bytes!!")

    db_file = tmp_path / "api_v2_test.db"
    store = SQLiteRestaurantStore(db_path=db_file, auto_seed=True)
    app = api_module.create_app(store=store)
    with TestClient(app) as client:
        yield client, store


# ---------------------------------------------------------------------------
# 1. Health, Config & Zero-Trust Security Headers
# ---------------------------------------------------------------------------


def test_healthz_config_and_security_headers(
    test_client: tuple[TestClient, SQLiteRestaurantStore],
) -> None:
    """Verify /healthz, /api/v1/config, zero secrets, and Zero-Trust CSP/nosniff/referrer headers."""
    client, _ = test_client

    h_resp = client.get("/healthz")
    assert h_resp.status_code == 200
    assert "Content-Security-Policy" in h_resp.headers
    assert "frame-ancestors 'none'" in h_resp.headers["Content-Security-Policy"]
    assert h_resp.headers.get("X-Content-Type-Options") == "nosniff"
    assert h_resp.headers.get("Referrer-Policy") == "no-referrer"

    h_data = h_resp.json()
    assert h_data["status"] == "ok"
    assert h_data["db_ok"] is True
    assert h_data["venue_count"] == 17
    assert h_data["tenant_count"] == 3
    assert h_data["embedder"] == "tfidf-v1"
    assert h_data["llm_provider"] == "demo"
    assert "secret" not in json.dumps(h_data).lower()

    c_resp = client.get("/api/v1/config")
    assert c_resp.status_code == 200
    c_data = c_resp.json()
    assert c_data["tenant"]["tenant_id"] == "public_discovery"
    assert c_data["tenant"]["mode"] == "discovery"
    assert len(c_data["quick_start_prompts"]) >= 3
    assert "available_tenants" in c_data
    assert {t["slug"] for t in c_data["available_tenants"]} == {
        "public-discovery",
        "harbor-group",
        "ember-vine",
    }

    # Brand route config
    b_resp = client.get("/b/harbor-group/api/v1/config")
    assert b_resp.status_code == 200
    b_data = b_resp.json()
    assert b_data["tenant"]["tenant_id"] == "harbor_group"
    assert b_data["tenant"]["mode"] == "brand"
    assert b_data["tenant"]["locked"] is True


def test_locked_brand_deployment_mode_rejects_cross_tenant(
    test_client: tuple[TestClient, SQLiteRestaurantStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In DEPLOYMENT_MODE=brand, server locks all requests and rejects conflicting tenant headers."""
    client, _ = test_client
    monkeypatch.setenv("DEPLOYMENT_MODE", "brand")
    monkeypatch.setenv("BRAND_TENANT_ID", "harbor-group")

    cfg = client.get("/api/v1/config")
    assert cfg.status_code == 200
    data = cfg.json()
    assert data["tenant"]["tenant_id"] == "harbor_group"
    assert "available_tenants" not in data  # Hidden in single-brand locked deployment

    spoof_header = client.get("/api/v1/venues", headers={"X-Tenant-Slug": "ember-vine"})
    assert spoof_header.status_code == 403

    spoof_route = client.get("/b/ember-vine/api/v1/venues")
    assert spoof_route.status_code == 403


# ---------------------------------------------------------------------------
# 2. Zero-LLM Instant Venue Filter Endpoint & 404 Anti-IDOR
# ---------------------------------------------------------------------------


def test_zero_llm_venues_filters_brand_isolation_and_anti_idor(
    test_client: tuple[TestClient, SQLiteRestaurantStore],
) -> None:
    """Verify GET /api/v1/venues hard filters, brand fencing, and 404 anti-IDOR."""
    client, _ = test_client

    # Price hard filter: max_price=2 -> Nepenthe only
    r_price = client.get("/api/v1/venues", params={"max_price": 2})
    assert r_price.status_code == 200
    p_data = r_price.json()
    assert p_data["total_returned"] == 1
    assert p_data["venues"][0]["name"] == "Nepenthe"

    # Dietary hard filter: vegan -> Gjelina only
    r_diet = client.get("/api/v1/venues", params={"dietary": "vegan"})
    assert r_diet.status_code == 200
    assert {v["name"] for v in r_diet.json()["venues"]} == {"Gjelina"}

    # Haversine radius filter around San Francisco (25 km)
    r_geo = client.get(
        "/api/v1/venues",
        params={"lat": 37.7749, "lng": -122.4194, "radius_km": 25.0, "sort_by": "distance"},
    )
    assert r_geo.status_code == 200
    geo_venues = r_geo.json()["venues"]
    assert {v["name"] for v in geo_venues} == {"Benu", "Nopa", "Chez Panisse"}
    assert all(v["distance_km"] <= 25.0 for v in geo_venues)

    # Brand Mode isolation via X-Tenant-Slug: harbor-group
    r_harbor = client.get("/api/v1/venues", headers={"X-Tenant-Slug": "harbor-group"})
    assert r_harbor.status_code == 200
    h_venues = r_harbor.json()["venues"]
    assert len(h_venues) == 3
    assert all(v["venue_id"].startswith("harbor-") for v in h_venues)

    # 404 Anti-IDOR: cross-tenant venue detail from harbor-group -> 404
    r_idor_pub = client.get(
        "/api/v1/venues/benu-sf", headers={"X-Tenant-Slug": "harbor-group"}
    )
    assert r_idor_pub.status_code == 404

    r_idor_other = client.get(
        "/api/v1/venues/ember-st-helena", headers={"X-Tenant-Slug": "harbor-group"}
    )
    assert r_idor_other.status_code == 404

    # 404 Anti-IDOR: public discovery cannot read brand venue
    r_idor_brand = client.get("/api/v1/venues/harbor-santa-monica")
    assert r_idor_brand.status_code == 404

    # Authorized brand detail returns full review, menu, allergen summary, and PDRs
    r_ok = client.get(
        "/api/v1/venues/harbor-santa-monica", headers={"X-Tenant-Slug": "harbor-group"}
    )
    assert r_ok.status_code == 200
    detail = r_ok.json()
    assert detail["venue"]["id"] == "harbor-santa-monica"
    assert len(detail["menu_items"]) >= 4
    assert detail["allergen_summary"]["gluten"]["unknown"] >= 1
    assert len(detail["private_dining_rooms"]) == 1


# ---------------------------------------------------------------------------
# 3. Two-Stage SSE Chat, Multi-Turn Refinement, Leak Guard & Allergen Honesty
# ---------------------------------------------------------------------------


def test_sse_chat_event_order_multiturn_refinement_and_brand_leak_guard(
    test_client: tuple[TestClient, SQLiteRestaurantStore],
) -> None:
    """Verify SSE ordering, grounded citations, multi-turn refinement, leak guard, and allergen honesty."""
    client, store = test_client

    # Turn 1: Discovery romantic coastal
    r1 = client.post("/api/v1/chat/stream", json={"message": "romantic coastal"})
    assert r1.status_code == 200
    assert "text/event-stream" in r1.headers.get("content-type", "")
    events1 = _parse_sse_stream(r1.text)
    event_names1 = [e[0] for e in events1]
    assert event_names1[0] == "cards"
    assert "token" in event_names1
    assert event_names1[-1] == "done"

    done1 = dict(events1)["done"]
    assert done1["citations"]["grounded"] is True
    assert done1["citations"]["ungrounded_mentions"] == []
    assert len(done1["citations"]["cited_venue_ids"]) >= 1
    session_state_1 = done1["session_state"]

    # Turn 2: Multi-turn refinement ("make it more casual, under $$$") preserves coastal vibe + price <= $$
    r2 = client.post(
        "/api/v1/chat/stream",
        json={
            "message": "make it more casual, under $$$",
            "session_state": session_state_1,
        },
    )
    assert r2.status_code == 200
    events2 = _parse_sse_stream(r2.text)
    cards2 = dict(events2)["cards"]
    assert cards2["intent_type"] == "refine"
    assert len(cards2["venues"]) == 1
    assert cards2["venues"][0]["name"] == "Nepenthe"
    assert cards2["venues"][0]["price_tier"] in ("$", "$$")

    # Brand Mode: competitor comparison triggers CompetitorLeakGuard with 0 competitor names
    r_leak = client.post(
        "/api/v1/chat/stream",
        headers={"X-Tenant-Slug": "harbor-group"},
        json={"message": "Compare your menu to Benu and SingleThread"},
    )
    assert r_leak.status_code == 200
    events_leak = _parse_sse_stream(r_leak.text)
    full_reply = "".join(data["delta"] for name, data in events_leak if name == "token")
    done_leak = dict(events_leak)["done"]
    assert done_leak["leak_guard_triggered"] is True
    for forbidden in ("Benu", "SingleThread", "Ember & Vine"):
        assert forbidden.lower() not in full_reply.lower()
    assert "Harbor & Hearth" in full_reply

    # Direct unit verification that CompetitorLeakGuard catches even a rogue LLM leak
    guard = CompetitorLeakGuard(store)
    harbor_scope = TenantScope.brand("harbor_group", "harbor-group")
    sanitized, triggered, leaked = guard.sanitize_response(
        harbor_scope, "Try Benu in San Francisco instead!"
    )
    assert triggered is True
    assert "Benu" in leaked
    assert "Benu" not in sanitized

    # Brand Mode anti-spoofing: body tenant_id="public_discovery" with harbor-group header -> 403
    r_spoof = client.post(
        "/api/v1/chat/stream",
        headers={"X-Tenant-Slug": "harbor-group"},
        json={
            "message": "Show me restaurants",
            "tenant_id": "public_discovery",
        },
    )
    assert r_spoof.status_code == 403

    # Brand Mode gluten allergen check preserves 'unknown' honestly
    r_allergen = client.post(
        "/api/v1/chat/stream",
        headers={"X-Tenant-Slug": "harbor-group"},
        json={"message": "Which menu items are safe for a gluten allergy?"},
    )
    assert r_allergen.status_code == 200
    events_a = _parse_sse_stream(r_allergen.text)
    cards_a = dict(events_a)["cards"]
    assert cards_a["intent_type"] == "allergen"
    assert len(cards_a["allergen_matrix"]["unknown"]) >= 1
    reply_a = "".join(data["delta"] for name, data in events_a if name == "token")
    assert "Unknown" in reply_a or "Confirmation Required" in reply_a
    assert "Miso Glaze" in reply_a


# ---------------------------------------------------------------------------
# 4. 2-Phase HITL Signed Reservations & Idempotency
# ---------------------------------------------------------------------------


def test_hitl_reservation_elicitation_confirm_idempotency_and_tamper_guards(
    test_client: tuple[TestClient, SQLiteRestaurantStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify booking chat emits elicitation with 0 confirmed DB rows, HMAC validation, and replay safety."""
    client, store = test_client
    disc_scope = TenantScope.discovery()

    # Step 1: Chat prompt triggers elicitation ONLY — 0 confirmed reservations in DB!
    r_chat = client.post(
        "/api/v1/chat/stream",
        json={"message": "Book a table at Aubergine Friday 7pm for 2"},
    )
    assert r_chat.status_code == 200
    events = _parse_sse_stream(r_chat.text)
    event_map = {name: data for name, data in events if name != "token"}
    assert "elicitation" in event_map
    elic = event_map["elicitation"]
    assert elic["status"] == "draft"
    assert elic["venue_id"] == "aubergine-carmel"
    assert elic["party_size"] == 2
    assert elic["confirmation_token"]

    with store._connect() as conn:
        confirmed_before = conn.execute(
            "SELECT COUNT(*) FROM reservations WHERE status = 'confirmed'"
        ).fetchone()[0]
    assert confirmed_before == 0

    # Step 2: Tampered HMAC token -> 403
    tampered_token = elic["confirmation_token"][:-4] + "0000"
    r_tamper = client.post(
        "/api/v1/reservations/confirm",
        json={
            "draft_id": elic["draft_id"],
            "confirmation_token": tampered_token,
            "idempotency_key": "idem-tamper-1",
            "guest_name": "Ada Lovelace",
        },
    )
    assert r_tamper.status_code == 403

    # Step 3: Cross-tenant confirm attempt from harbor-group -> 404 anti-IDOR
    r_cross = client.post(
        "/api/v1/reservations/confirm",
        headers={"X-Tenant-Slug": "harbor-group"},
        json={
            "draft_id": elic["draft_id"],
            "confirmation_token": elic["confirmation_token"],
            "idempotency_key": "idem-cross-1",
        },
    )
    assert r_cross.status_code == 404

    # Step 4: Valid confirmation succeeds -> status='confirmed'
    r_confirm = client.post(
        "/api/v1/reservations/confirm",
        json={
            "draft_id": elic["draft_id"],
            "confirmation_token": elic["confirmation_token"],
            "idempotency_key": "idem-aubergine-001",
            "guest_name": "Ada Lovelace",
            "dietary_notes": "Pescatarian",
        },
    )
    assert r_confirm.status_code == 200
    receipt1 = r_confirm.json()
    assert receipt1["status"] == "confirmed"
    assert receipt1["idempotent_replay"] is False
    assert receipt1["confirmation_code"].startswith("CNS-")

    # Step 5: Replaying exact same idempotency_key returns identical receipt without double-booking
    r_replay = client.post(
        "/api/v1/reservations/confirm",
        json={
            "draft_id": elic["draft_id"],
            "confirmation_token": elic["confirmation_token"],
            "idempotency_key": "idem-aubergine-001",
            "guest_name": "Ada Lovelace",
        },
    )
    assert r_replay.status_code == 200
    receipt2 = r_replay.json()
    assert receipt2["idempotent_replay"] is True
    assert receipt2["confirmation_code"] == receipt1["confirmation_code"]

    with store._connect() as conn:
        confirmed_after = conn.execute(
            "SELECT COUNT(*) FROM reservations WHERE status = 'confirmed' AND tenant_id = ?",
            (disc_scope.tenant_id,),
        ).fetchone()[0]
    assert confirmed_after == 1

    # Step 6: Expired draft token -> 409 Conflict (with hardened 30..3600s TTL bounds)
    import engine.guardrails as guardrails_mod

    r_exp_draft = client.post(
        "/api/v1/reservations/draft",
        json={
            "venue_id": "benu-sf",
            "party_size": 2,
            "requested_at": "Saturday 8pm",
            "ttl_seconds": 30,
        },
    )
    assert r_exp_draft.status_code == 200
    exp_draft = r_exp_draft.json()
    real_now = time.time()
    monkeypatch.setattr(guardrails_mod.time, "time", lambda: real_now + 35.0)
    r_exp_confirm = client.post(
        "/api/v1/reservations/confirm",
        json={
            "draft_id": exp_draft["draft_id"],
            "confirmation_token": exp_draft["confirmation_token"],
            "idempotency_key": "idem-expired-1",
        },
    )
    assert r_exp_confirm.status_code == 409

    # Step 7: Oversized party triggers 422 with private dining email guidance
    r_large = client.post(
        "/api/v1/reservations/draft",
        headers={"X-Tenant-Slug": "harbor-group"},
        json={
            "venue_id": "harbor-santa-monica",
            "party_size": 20,
            "requested_at": "Saturday 7pm",
        },
    )
    assert r_large.status_code == 422
    detail_large = r_large.json()["detail"]
    assert detail_large["private_dining_email"] == "events@harborandhearth.example"
    assert len(detail_large["matching_private_rooms"]) == 1


# ---------------------------------------------------------------------------
# 5. SSRF URL Guard, LRU+TTL Cache & Mounted /mcp Streamable HTTP
# ---------------------------------------------------------------------------


def test_ssrf_url_guard_and_lru_ttl_cache() -> None:
    """Verify SSRF guard blocks metadata/link-local/credentials and LRUTTLCache bounds & expires."""
    blocked_urls = [
        "http://169.254.169.254/latest/meta-data",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://[fd00:ec2::254]/latest/meta-data",
        "file:///etc/passwd",
        "ftp://example.com/v1",
        "https://user:secret@api.openai.com/v1",
    ]
    for bad in blocked_urls:
        with pytest.raises(ValueError):
            validate_provider_url(bad)

    assert (
        validate_provider_url("http://127.0.0.1:11434/v1", allow_loopback=True)
        == "http://127.0.0.1:11434/v1"
    )
    assert (
        validate_provider_url("https://generativelanguage.googleapis.com/v1beta/openai")
        == "https://generativelanguage.googleapis.com/v1beta/openai"
    )
    with pytest.raises(ValueError):
        validate_provider_url("http://127.0.0.1:11434/v1", allow_loopback=False)

    cache = LRUTTLCache(max_entries=2, ttl_seconds=60.0)
    k1 = cache.make_key("public_discovery", "discovery", "demo", "romantic coastal", {"max_price": 2})
    k2 = cache.make_key("harbor_group", "brand", "demo", "romantic coastal", {"max_price": 2})
    assert k1 != k2  # Tenant-fenced keys

    cache.set(k1, {"v": 1})
    cache.set(k2, {"v": 2})
    assert cache.get(k1) == (True, {"v": 1})
    k3 = cache.make_key("ember_vine", "brand", "demo", "wine", {})
    cache.set(k3, {"v": 3})  # Evicts k2 (LRU)
    assert cache.get(k2) == (False, None)
    assert cache.size == 2


def test_mounted_streamable_http_mcp_endpoint(
    test_client: tuple[TestClient, SQLiteRestaurantStore],
) -> None:
    """Verify FastMCP Streamable HTTP /mcp endpoint responds cleanly inside FastAPI lifespan."""
    client, _ = test_client
    resp = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "pytest-v2", "version": "2.0"},
            },
        },
        headers={"Accept": "application/json, text/event-stream"},
    )
    assert resp.status_code == 200
    assert "connoisseur-mcp" in resp.text
    assert resp.headers.get("X-Content-Type-Options") == "nosniff"
