"""Sprint 1 verification suite: SQLite hybrid store, dual-mode TenantScope, and MCP 2.0 surface."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastmcp import Client as FastMCPClient

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from mcp_surface import create_mcp_server  # noqa: E402
from store.embeddings import TfidfEmbedder  # noqa: E402
from store.models import SearchFilters, TenantScope  # noqa: E402
from store.sqlite_store import SQLiteRestaurantStore  # noqa: E402


@pytest.fixture()
def temp_store(tmp_path: Path) -> SQLiteRestaurantStore:
    """Isolated file-backed SQLite hybrid store per test."""
    db_file = tmp_path / "connoisseur_test.db"
    return SQLiteRestaurantStore(db_path=db_file, auto_seed=True)


def _extract_mcp_payload(call_result: Any) -> dict[str, Any]:
    """Extract JSON dict from a FastMCP Client CallToolResult."""
    data = getattr(call_result, "data", None)
    if isinstance(data, dict):
        return data
    structured = getattr(call_result, "structured_content", None)
    if isinstance(structured, dict):
        return structured
    content = getattr(call_result, "content", None) or []
    for item in content:
        text = getattr(item, "text", None)
        if isinstance(text, str) and text.strip():
            return json.loads(text)
    raise AssertionError(f"Could not extract JSON payload from MCP result: {call_result}")


# ---------------------------------------------------------------------------
# 1. Seeding Integrity, Idempotency & Embedding Persistence
# ---------------------------------------------------------------------------


def test_seeding_integrity_and_idempotent_rebuild(tmp_path: Path) -> None:
    """Verify exact seeded counts across 3 tenants, 17 venues, menus, allergens, PDRs, and FTS5."""
    db_file = tmp_path / "seed_verify.db"
    store = SQLiteRestaurantStore(db_path=db_file, auto_seed=True)
    stats = store.get_stats()

    assert stats["tenants"] == 3
    assert stats["restaurants"] == 17
    assert stats["public_restaurants"] == 12
    assert stats["brand_restaurants"] == 5
    assert stats["vibe_profiles"] == 17
    assert stats["fts_rows"] == 17
    assert stats["menu_items"] == 17
    assert stats["allergen_rows"] == 119  # 17 menu items x 7 allergens
    assert stats["private_dining_rooms"] == 5
    assert stats["reviews"] == 17
    assert stats["meta"]["embedding_model"] == "tfidf-v1"
    assert stats["meta"]["embedding_dim"] == "384"

    # Rebuilding must be 100% idempotent
    counts_again = store.rebuild_index()
    assert counts_again["restaurants"] == 17
    assert counts_again["tenants"] == 3
    assert counts_again["allergen_rows"] == 119

    # Reopening existing DB must restore persisted TfidfEmbedder IDF state identically
    q_before = store._embedder.embed_query("cliffside ocean sunset")
    reopened = SQLiteRestaurantStore(db_path=db_file, auto_seed=True)
    q_after = reopened._embedder.embed_query("cliffside ocean sunset")
    assert isinstance(reopened._embedder, TfidfEmbedder)
    assert reopened._embedder.is_fitted
    assert np.allclose(q_before, q_after, atol=1e-6)


# ---------------------------------------------------------------------------
# 2. Stage 1 SQL Hard-Constraint Filtering (0% Violation Guarantee)
# ---------------------------------------------------------------------------


def test_hard_constraint_price_dietary_allergen_and_radius_filters(
    temp_store: SQLiteRestaurantStore,
) -> None:
    """Verify Stage 1 SQL filters enforce 0% violations across price, dietary, allergen, and Haversine."""
    disc = TenantScope.discovery()

    # max_price=2 -> ZERO $$$ or $$$$ venues
    budget = temp_store.search_hybrid(
        disc, "romantic coastal dinner", filters=SearchFilters(max_price=2), limit=10
    )
    assert len(budget) == 1
    assert budget[0].name == "Nepenthe"
    assert all(r.price_tier in ("$", "$$") for r in budget)

    # min_price=4 -> ONLY $$$$ venues
    luxury = temp_store.search_hybrid(
        disc, "tasting menu", filters=SearchFilters(min_price=4), limit=20
    )
    assert len(luxury) >= 5
    assert all(r.price_tier == "$$$$" for r in luxury)

    # Strict dietary_required (must satisfy ALL requested tags)
    vegan = temp_store.search_hybrid(
        disc, "california patio", filters=SearchFilters(dietary_required=["vegan"]), limit=10
    )
    assert len(vegan) == 1
    assert vegan[0].name == "Gjelina"
    assert "vegan" in vegan[0].dietary_options

    veg_gf = temp_store.search_hybrid(
        disc,
        "california dining",
        filters=SearchFilters(dietary_required=["vegetarian", "gluten-free"]),
        limit=20,
    )
    assert len(veg_gf) >= 5
    for res in veg_gf:
        assert "vegetarian" in res.dietary_options
        assert "gluten_free" in res.dietary_options

    # Strict allergen_exclude in discovery: dairy -> ONLY venues declaring dairy_free
    dairy_safe = temp_store.search_hybrid(
        disc,
        "coastal california",
        filters=SearchFilters(allergen_exclude=["dairy"]),
        limit=10,
    )
    assert {r.name for r in dairy_safe} == {"Nepenthe", "Gjelina"}

    # Strict allergen_exclude for uncertified allergen (sesame has no sesame_free in public catalog) -> 0 results
    sesame_public = temp_store.search_hybrid(
        disc,
        "coastal",
        filters=SearchFilters(allergen_exclude=["sesame"]),
        limit=10,
    )
    assert sesame_public == []

    # Haversine radius filter centered in downtown San Francisco (25 km radius)
    sf_near = temp_store.search_hybrid(
        disc,
        "california dining",
        filters=SearchFilters(user_lat=37.7749, user_lng=-122.4194, radius_km=25.0),
        limit=10,
    )
    sf_names = {r.name for r in sf_near}
    assert sf_names == {"Benu", "Nopa", "Chez Panisse"}
    for res in sf_near:
        assert res.distance_km is not None
        assert res.distance_km <= 25.0
        assert res.score_breakdown.proximity_bonus > 0.0


# ---------------------------------------------------------------------------
# 3. Hybrid FTS5 + NumPy tfidf-v1 Recall on Paraphrased Non-Keyword Queries
# ---------------------------------------------------------------------------


def test_hybrid_recall_on_paraphrased_queries_and_injection_resilience(
    temp_store: SQLiteRestaurantStore,
) -> None:
    """Verify FTS5 + tfidf-v1 recall on paraphrased queries and immunity to SQL/FTS5 injection."""
    disc = TenantScope.discovery()

    # Paraphrased query 1: cliffside ocean sunset -> Nepenthe
    cliff = temp_store.search_hybrid(disc, "cliffside ocean sunset", limit=3)
    assert cliff[0].name == "Nepenthe"
    assert cliff[0].score_breakdown.semantic > 0.0
    assert cliff[0].score_breakdown.fts5 > 0.0
    assert cliff[0].narrative_excerpt

    # Paraphrased query 2: interactive dinner theater chefs -> The Kitchen
    theater = temp_store.search_hybrid(disc, "interactive dinner theater chefs", limit=3)
    assert theater[0].name == "The Kitchen"
    assert theater[0].score_breakdown.semantic > 0.0

    # Paraphrased query 3: tranquil zen japanese tasting -> n/naka
    zen = temp_store.search_hybrid(disc, "tranquil zen japanese tasting", limit=3)
    assert "n/naka" in [r.name for r in zen[:2]]

    # Paraphrased query 4: midnight wood fired pork chop -> Nopa
    late_night = temp_store.search_hybrid(disc, "midnight wood fired pork chop", limit=3)
    assert late_night[0].name == "Nopa"

    # Parameterized SQL & FTS5 sanitization resilience against injection payloads
    sql_payload = "'; DROP TABLE restaurants; --"
    res = temp_store.search_hybrid(disc, sql_payload, limit=5)
    assert isinstance(res, list)
    assert temp_store.get_stats()["restaurants"] == 17  # Table completely intact

    fts_syntax_payload = 'romantic OR ("coastal" NOT * ^ : )'
    res2 = temp_store.search_hybrid(disc, fts_syntax_payload, limit=5)
    assert len(res2) >= 1


# ---------------------------------------------------------------------------
# 4. Brand Mode 0% Competitor Leak & Anti-IDOR Enforcement
# ---------------------------------------------------------------------------


def test_brand_mode_zero_competitor_leak_and_anti_idor(
    temp_store: SQLiteRestaurantStore,
) -> None:
    """Verify strict TenantScope fencing across discovery, harbor_group, and ember_vine."""
    disc = TenantScope.discovery()
    harbor = TenantScope.brand("harbor_group", "harbor-group")
    ember = TenantScope.brand("ember_vine", "ember-vine")

    # Discovery sees ONLY 12 public catalog venues (0 brand venues)
    disc_venues = temp_store.list_venues(disc)
    assert len(disc_venues) == 12
    assert all(v.is_public for v in disc_venues)
    assert all(v.tenant_id == "public_discovery" for v in disc_venues)
    assert temp_store.get_venue(disc, "harbor-santa-monica") is None
    assert temp_store.get_venue(disc, "ember-st-helena") is None

    # Harbor & Hearth sees ONLY its 3 coastal locations
    harbor_venues = temp_store.list_venues(harbor)
    assert len(harbor_venues) == 3
    assert {v.id for v in harbor_venues} == {
        "harbor-santa-monica",
        "harbor-carmel-cove",
        "harbor-la-jolla",
    }
    harbor_search = temp_store.search_hybrid(harbor, "romantic coastal", limit=10)
    assert len(harbor_search) == 3
    assert all(r.venue_id.startswith("harbor-") for r in harbor_search)
    assert all(r.data_provenance == "demo_seeded" for r in harbor_search)

    # Ember & Vine sees ONLY its 2 Napa/Sonoma locations
    ember_venues = temp_store.list_venues(ember)
    assert len(ember_venues) == 2
    assert {v.id for v in ember_venues} == {"ember-st-helena", "ember-healdsburg"}
    ember_search = temp_store.search_hybrid(ember, "wine country hearth", limit=10)
    assert len(ember_search) == 2
    assert all(r.venue_id.startswith("ember-") for r in ember_search)

    # Anti-IDOR: cross-tenant get_venue returns None
    assert temp_store.get_venue(harbor, "ember-st-helena") is None
    assert temp_store.get_venue(harbor, "benu-sf") is None
    assert temp_store.get_venue(ember, "harbor-carmel-cove") is None
    assert temp_store.get_venue(ember, "singlethread-healdsburg") is None

    # Anti-IDOR: cross-tenant menu, allergen, and PDR queries return empty
    assert temp_store.get_menu_items(harbor, venue_id="ember-st-helena") == []
    assert temp_store.get_private_dining_rooms(ember, venue_id="harbor-santa-monica") == []
    cross_allergen = temp_store.check_allergen_matrix(
        harbor, "gluten", venue_id="ember-st-helena"
    )
    assert cross_allergen.total_items_checked == 0

    # Brand guide narrative contains zero competitor names
    harbor_map = temp_store.get_culinary_map_text(harbor)
    assert "Harbor & Hearth — Santa Monica" in harbor_map
    assert "SingleThread" not in harbor_map
    assert "Ember & Vine" not in harbor_map

    # Competitor list for Harbor includes public + Ember & Vine, excludes Harbor venues
    competitors = set(temp_store.get_competitor_names_for_scope(harbor))
    assert {"Benu", "SingleThread", "Nepenthe", "Ember & Vine — St. Helena Estate"}.issubset(
        competitors
    )
    assert "Harbor & Hearth — Santa Monica" not in competitors


# ---------------------------------------------------------------------------
# 5. Deterministic Allergen Safety (unknown NEVER coerced to safe)
# ---------------------------------------------------------------------------


def test_deterministic_allergen_matrix_preserves_unknown_status(
    temp_store: SQLiteRestaurantStore,
) -> None:
    """Zero-Trust Allergen Safety: unknown or unmapped items are NEVER coerced to safe."""
    harbor = TenantScope.brand("harbor_group", "harbor-group")
    ember = TenantScope.brand("ember_vine", "ember-vine")

    # Harbor gluten: rotating miso glaze must stay in 'unknown', never 'safe'
    harbor_gluten = temp_store.check_allergen_matrix(harbor, "gluten")
    assert harbor_gluten.allergen == "gluten"
    assert harbor_gluten.allergen_disclaimer
    assert harbor_gluten.total_items_checked == 11
    unknown_ids = {item.menu_item_id for item in harbor_gluten.unknown}
    safe_ids = {item.menu_item_id for item in harbor_gluten.safe}
    assert "hh-sm-market-glaze" in unknown_ids
    assert "hh-sm-market-glaze" not in safe_ids
    assert "hh-sm-halibut" in safe_ids

    # Harbor shellfish: verifies all 4 buckets (safe, contains, trace_risk, unknown)
    harbor_shellfish = temp_store.check_allergen_matrix(harbor, "shellfish")
    assert {i.menu_item_id for i in harbor_shellfish.unknown} == {"hh-cc-foraged-broth"}
    assert "hh-sm-oysters" in {i.menu_item_id for i in harbor_shellfish.contains}
    assert "hh-sm-halibut" in {i.menu_item_id for i in harbor_shellfish.trace_risk}
    assert "hh-sm-squash" in {i.menu_item_id for i in harbor_shellfish.safe}

    # Ember tree nuts alias ('tree nuts' -> 'nuts'): rotating tartine must remain 'unknown'
    ember_nuts = temp_store.check_allergen_matrix(ember, "tree nuts")
    assert ember_nuts.allergen == "nuts"
    assert "ev-hb-harvest-salad" in {i.menu_item_id for i in ember_nuts.unknown}
    assert "ev-hb-harvest-salad" not in {i.menu_item_id for i in ember_nuts.safe}

    # Unlisted allergen (missing matrix rows): LEFT JOIN classifies ALL items as 'unknown', ZERO as 'safe'
    unlisted = temp_store.check_allergen_matrix(harbor, "lupin")
    assert unlisted.safe == []
    assert unlisted.contains == []
    assert unlisted.trace_risk == []
    assert len(unlisted.unknown) == unlisted.total_items_checked == 11


# ---------------------------------------------------------------------------
# 6. Dual-Mode MCP 2.0 Surface (Tools + Resource + Streamable HTTP http_app)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mcp_surface_v2_tools_brand_mode_and_http_app(
    temp_store: SQLiteRestaurantStore,
) -> None:
    """Verify create_mcp_server() exposes all 10 tools, enforces Brand Mode, and builds http_app."""
    harbor_scope = TenantScope.brand("harbor_group", "harbor-group")
    mcp = create_mcp_server(
        store=temp_store,
        scope_resolver=lambda: harbor_scope,
        name="connoisseur-mcp-harbor",
        include_v2_tools=True,
    )

    # Confirm FastMCP 4.x Streamable HTTP ASGI app creation succeeds cleanly
    http_app = mcp.http_app(path="/mcp")
    assert http_app is not None
    assert callable(http_app)
    route_paths = {getattr(r, "path", "") for r in getattr(http_app, "routes", [])}
    assert "/mcp" in route_paths

    # Exercise all 10 tools via in-memory FastMCP Client
    async with FastMCPClient(mcp) as client:
        tools = await client.list_tools()
        tool_names = {t.name for t in tools}
        assert tool_names == {
            "list_restaurants",
            "get_restaurant_info",
            "recommend_by_vibe",
            "get_review",
            "search_hybrid",
            "list_brand_locations",
            "get_menu_items",
            "check_allergen_matrix",
            "get_private_dining_rules",
            "get_specials_and_policies",
        }

        loc_res = _extract_mcp_payload(await client.call_tool("list_brand_locations", {}))
        assert loc_res["status"] == "ok"
        assert loc_res["tenant_id"] == "harbor_group"
        assert loc_res["total_locations"] == 3

        search_res = _extract_mcp_payload(
            await client.call_tool(
                "search_hybrid",
                {"query": "oceanfront sunset oysters", "limit": 5},
            )
        )
        assert search_res["status"] == "ok"
        assert search_res["mode"] == "brand"
        assert all(r["venue_id"].startswith("harbor-") for r in search_res["results"])

        allergen_res = _extract_mcp_payload(
            await client.call_tool("check_allergen_matrix", {"allergen": "gluten"})
        )
        assert allergen_res["status"] == "ok"
        assert len(allergen_res["unknown"]) == 1
        assert allergen_res["allergen_disclaimer"]

        # Anti-IDOR through MCP tool surface
        idor_res = _extract_mcp_payload(
            await client.call_tool("get_menu_items", {"venue_id": "ember-st-helena"})
        )
        assert idor_res["status"] == "not_found"

        pdr_res = _extract_mcp_payload(
            await client.call_tool("get_private_dining_rules", {"min_guests": 20})
        )
        assert pdr_res["status"] == "ok"
        assert pdr_res["private_dining_email"] == "events@harborandhearth.example"
        assert pdr_res["total_rooms"] == 2  # Santa Monica (36) & La Jolla (42)

        pol_res = _extract_mcp_payload(await client.call_tool("get_specials_and_policies", {}))
        assert pol_res["status"] == "ok"
        assert pol_res["data_provenance"] == "demo_seeded"
        assert len(pol_res["specials"]) == 3
        assert pol_res["policies"]["max_online_party_size"] == 8
