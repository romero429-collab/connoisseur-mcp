"""Dual-Mode MCP 2.0 Surface backed by SQLiteRestaurantStore with server-locked TenantScope.

Exposes:
  - 4 V1 backward-compatible tools (``list_restaurants``, ``get_restaurant_info``,
    ``recommend_by_vibe``, ``get_review``) + ``resource://culinary-map/raw``.
  - 6 V2 commercial & Brand Mode tools (``search_hybrid``, ``list_brand_locations``,
    ``get_menu_items``, ``check_allergen_matrix``, ``get_private_dining_rules``,
    ``get_specials_and_policies``).
  - Supports both stdio transport (``mcp.run(transport="stdio", show_banner=False)``)
    and Streamable HTTP ASGI mounting (``mcp.http_app(path="/mcp")``) in FastMCP 4.x.
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Callable
from typing import Any

from fastmcp import FastMCP

import data_loader
from store.models import SearchFilters, TenantScope, VenueRecord
from store.sqlite_store import SQLiteRestaurantStore

logger = logging.getLogger("connoisseur.mcp.surface")


def _recommend_by_vibe_scoped(
    venues: list[VenueRecord],
    vibe: str,
    max_results: int = 5,
) -> dict[str, Any]:
    """Deterministic two-pass vibe recommendation engine scoped to ``venues``."""
    cleaned_vibe = data_loader.validate_query(vibe, field_name="vibe")
    if isinstance(max_results, bool) or not isinstance(max_results, int):
        try:
            max_results = int(max_results)
        except (TypeError, ValueError) as exc:
            raise ValueError("max_results must be an integer.") from exc
    clamped_max = max(1, min(20, max_results))

    norm_phrase, tokens = data_loader._tokenize_vibe(cleaned_vibe)
    pass_1_candidates: list[dict[str, Any]] = []
    pass_2_candidates: list[dict[str, Any]] = []

    for venue in venues:
        name = venue.name
        vibes_list = list(venue.vibes)
        norm_vibes = [(v, data_loader.normalize_name(v)) for v in vibes_list]

        section_text = venue.narrative_text or ""
        raw_corpus = f"{venue.description} {section_text}".lower()
        norm_corpus = data_loader.normalize_name(raw_corpus)

        matched_vibes: list[str] = []
        matched_vibe_tokens: set[str] = set()
        pass_1_score = 0.0

        for orig_tag, norm_tag in norm_vibes:
            tag_matched = False
            if norm_phrase and (norm_phrase == norm_tag or norm_phrase in norm_tag):
                pass_1_score += 5.0
                tag_matched = True
            for tok in tokens:
                if tok == norm_tag:
                    pass_1_score += 3.5
                    matched_vibe_tokens.add(tok)
                    tag_matched = True
                elif tok in norm_tag.split() or (len(tok) >= 4 and tok in norm_tag):
                    pass_1_score += 2.5
                    matched_vibe_tokens.add(tok)
                    tag_matched = True
            if tag_matched and orig_tag not in matched_vibes:
                matched_vibes.append(orig_tag)

        if len(tokens) > 1 and len(matched_vibe_tokens) > 1:
            pass_1_score += 3.0 * len(matched_vibe_tokens)

        matched_raw_terms: list[str] = []
        pass_2_score = 0.0
        if norm_phrase and norm_phrase in norm_corpus:
            pass_2_score += 4.0
            matched_raw_terms.append(norm_phrase)
        for tok in tokens:
            if re.search(rf"\b{re.escape(tok)}", norm_corpus):
                pass_2_score += 2.0
                if tok not in matched_raw_terms:
                    matched_raw_terms.append(tok)

        excerpt = data_loader._extract_narrative_excerpt(
            section_text=section_text,
            description=venue.description,
            terms=tokens,
        )

        if matched_vibes:
            combined_score = round(pass_1_score + (0.5 * pass_2_score), 2)
            pass_1_candidates.append(
                {
                    "name": name,
                    "city": venue.city,
                    "region": venue.region,
                    "cuisine": venue.cuisine,
                    "price_tier": venue.price_tier,
                    "vibes": vibes_list,
                    "signature_dishes": list(venue.signature_dishes),
                    "hours": venue.hours,
                    "match_pass": "pass_1_structured",
                    "matched_vibes": matched_vibes,
                    "matched_raw_terms": matched_raw_terms,
                    "score": combined_score,
                    "narrative_excerpt": excerpt,
                }
            )
        elif matched_raw_terms:
            pass_2_candidates.append(
                {
                    "name": name,
                    "city": venue.city,
                    "region": venue.region,
                    "cuisine": venue.cuisine,
                    "price_tier": venue.price_tier,
                    "vibes": vibes_list,
                    "signature_dishes": list(venue.signature_dishes),
                    "hours": venue.hours,
                    "match_pass": "pass_2_raw_text",
                    "matched_vibes": [],
                    "matched_raw_terms": matched_raw_terms,
                    "score": round(pass_2_score, 2),
                    "narrative_excerpt": excerpt,
                }
            )

    pass_1_candidates.sort(key=lambda item: (-item["score"], item["name"].lower()))
    pass_2_candidates.sort(key=lambda item: (-item["score"], item["name"].lower()))

    combined = (pass_1_candidates + pass_2_candidates)[:clamped_max]
    p1_count = sum(1 for item in combined if item["match_pass"] == "pass_1_structured")
    p2_count = sum(1 for item in combined if item["match_pass"] == "pass_2_raw_text")

    if not combined:
        return {
            "status": "no_matches",
            "vibe_query": cleaned_vibe,
            "max_results": clamped_max,
            "match_summary": {
                "pass_1_structured": 0,
                "pass_2_raw_text": 0,
                "total_returned": 0,
            },
            "recommendations": [],
            "message": (
                f"No restaurants matched the vibe '{cleaned_vibe}'. "
                "Try terms like 'romantic coastal', 'late-night', 'serene', or 'theatrical'."
            ),
        }

    return {
        "status": "ok",
        "vibe_query": cleaned_vibe,
        "max_results": clamped_max,
        "match_summary": {
            "pass_1_structured": p1_count,
            "pass_2_raw_text": p2_count,
            "total_returned": len(combined),
        },
        "recommendations": combined,
    }


def create_mcp_server(
    store: SQLiteRestaurantStore,
    scope_resolver: Callable[[], TenantScope] | None = None,
    *,
    name: str = "connoisseur-mcp",
    include_v2_tools: bool = True,
) -> FastMCP:
    """Create a FastMCP 2.0 server backed by ``SQLiteRestaurantStore`` and ``TenantScope``.

    Args:
        store: Initialized ``SQLiteRestaurantStore``.
        scope_resolver: Optional callable returning the server-locked ``TenantScope``
            for each invocation. Defaults to ``TenantScope.discovery``.
        name: MCP server name announced during ``initialize``.
        include_v2_tools: Register the 6 V2 commercial & Brand Mode tools in addition
            to the 4 V1 tools (default ``True``).

    Returns:
        Configured ``FastMCP`` instance supporting both stdio and ``http_app(path="/mcp")``.
    """
    resolve_scope: Callable[[], TenantScope] = (
        scope_resolver if scope_resolver is not None else TenantScope.discovery
    )
    mcp = FastMCP(name)

    @mcp.resource("resource://culinary-map/raw", mime_type="text/plain")
    def get_culinary_map_raw() -> str:
        """Return the culinary narrative guide scoped to the active tenant."""
        try:
            scope = resolve_scope()
            return store.get_culinary_map_text(scope)
        except (ValueError, FileNotFoundError, OSError) as exc:
            logger.error("Failed to load culinary map resource: %s", exc)
            raise RuntimeError("Unable to read culinary map resource.") from None

    @mcp.tool()
    def list_restaurants(region: str = "", cuisine: str = "") -> dict[str, Any]:
        """List available restaurants in the dining catalog with optional region and cuisine filters.

        Args:
            region: Optional region or city filter (e.g., 'Bay Area', 'Napa', 'Big Sur').
            cuisine: Optional cuisine filter (e.g., 'Kaiseki', 'Farm-to-Table', 'Mexican').

        Returns:
            JSON-serializable dictionary with matched venues, filter metadata, and catalog counts.
        """
        try:
            scope = resolve_scope()
            clean_region = data_loader._validate_optional_filter(region, "region")
            clean_cuisine = data_loader._validate_optional_filter(cuisine, "cuisine")
            all_venues = store.list_venues(scope)
            matched_venues = store.list_venues(scope, region=clean_region, cuisine=clean_cuisine)

            available_regions = sorted({v.region for v in all_venues if v.region})
            available_cuisines = sorted({v.cuisine for v in all_venues if v.cuisine})
            matched = [
                {
                    "name": v.name,
                    "city": v.city,
                    "region": v.region,
                    "cuisine": v.cuisine,
                    "price_tier": v.price_tier,
                    "vibes": list(v.vibes),
                    "hours": v.hours,
                }
                for v in matched_venues
            ]
            status = "ok" if matched else "no_matches"
            payload: dict[str, Any] = {
                "status": status,
                "filters": {
                    "region": clean_region,
                    "cuisine": clean_cuisine,
                },
                "total_catalog": len(all_venues),
                "total_returned": len(matched),
                "available_regions": available_regions,
                "available_cuisines": available_cuisines,
                "restaurants": matched,
            }
            if not matched:
                payload["message"] = (
                    "No restaurants matched the specified filters. "
                    "Check available_regions or available_cuisines for valid options."
                )
            return payload
        except ValueError as exc:
            logger.warning("Validation error in list_restaurants: %s", exc)
            return {"status": "error", "error": str(exc)}
        except Exception as exc:  # noqa: BLE001
            logger.error("Unexpected error in list_restaurants: %s", exc)
            return {"status": "error", "error": "Unable to list restaurants at this time."}

    @mcp.tool()
    def get_restaurant_info(restaurant_name: str) -> dict[str, Any]:
        """Retrieve structured profile details for a restaurant by exact or partial name.

        Args:
            restaurant_name: Full or partial name of the restaurant (max 500 chars).

        Returns:
            JSON-serializable dictionary with restaurant profile details or a not_found payload.
        """
        try:
            scope = resolve_scope()
            cleaned_query = data_loader.validate_query(
                restaurant_name, field_name="restaurant_name"
            )
            match_type, matches = store.find_venue_by_name(scope, cleaned_query)
            if not matches or match_type is None:
                available = [v.name for v in store.list_venues(scope)]
                return {
                    "status": "not_found",
                    "query": cleaned_query,
                    "message": (
                        f"No restaurant matching '{cleaned_query}' was found in the dining catalog."
                    ),
                    "available_restaurants": available,
                }
            primary = matches[0]
            other_matches = [m.name for m in matches[1:]]
            return {
                "status": "found",
                "query": cleaned_query,
                "match_type": match_type,
                "restaurant": primary.to_legacy_profile(),
                "other_matches": other_matches,
            }
        except ValueError as exc:
            logger.warning("Validation error in get_restaurant_info: %s", exc)
            return {"status": "error", "error": str(exc)}
        except Exception as exc:  # noqa: BLE001
            logger.error("Unexpected error in get_restaurant_info: %s", exc)
            return {
                "status": "error",
                "error": "Unable to retrieve restaurant information at this time.",
            }

    @mcp.tool()
    def recommend_by_vibe(vibe: str, max_results: int = 5) -> dict[str, Any]:
        """Recommend restaurants matching a desired dining vibe, occasion, or atmosphere.

        Args:
            vibe: Desired vibe, mood, or setting (e.g., 'romantic coastal', 'late-night', max 500 chars).
            max_results: Maximum number of recommendations to return (clamped to 1..20).

        Returns:
            JSON-serializable dictionary with match_summary and ranked recommendations.
        """
        try:
            scope = resolve_scope()
            venues = store.list_venues(scope)
            return _recommend_by_vibe_scoped(venues, vibe=vibe, max_results=max_results)
        except ValueError as exc:
            logger.warning("Validation error in recommend_by_vibe: %s", exc)
            return {"status": "error", "error": str(exc)}
        except Exception as exc:  # noqa: BLE001
            logger.error("Unexpected error in recommend_by_vibe: %s", exc)
            return {
                "status": "error",
                "error": "Unable to generate vibe recommendations at this time.",
            }

    @mcp.tool()
    def get_review(restaurant_name: str) -> dict[str, Any]:
        """Retrieve curated critic summaries, diner highlights, and insider dining insights.

        Args:
            restaurant_name: Full or partial name of the restaurant (max 500 chars).

        Returns:
            JSON-serializable dictionary with the curated review record or a not_found payload.
        """
        try:
            scope = resolve_scope()
            cleaned_query = data_loader.validate_query(
                restaurant_name, field_name="restaurant_name"
            )
            match_type, review, available = store.find_review(scope, cleaned_query)
            if review is None or match_type is None:
                return {
                    "status": "not_found",
                    "query": cleaned_query,
                    "message": f"No curated review found matching '{cleaned_query}'.",
                    "available_reviews": available,
                }
            return {
                "status": "found",
                "query": cleaned_query,
                "match_type": match_type,
                "restaurant_name": review.restaurant_name,
                "review": review.to_legacy_review(),
            }
        except ValueError as exc:
            logger.warning("Validation error in get_review: %s", exc)
            return {"status": "error", "error": str(exc)}
        except Exception as exc:  # noqa: BLE001
            logger.error("Unexpected error in get_review: %s", exc)
            return {
                "status": "error",
                "error": "Unable to retrieve restaurant review at this time.",
            }

    if include_v2_tools:

        @mcp.tool()
        def search_hybrid(
            query: str = "",
            max_price: int | None = None,
            min_price: int | None = None,
            price_tiers: list[str] | None = None,
            city: str | None = None,
            region: str | None = None,
            cuisines: list[str] | None = None,
            dietary_required: list[str] | None = None,
            allergen_exclude: list[str] | None = None,
            user_lat: float | None = None,
            user_lng: float | None = None,
            radius_km: float | None = None,
            limit: int = 10,
        ) -> dict[str, Any]:
            """Execute 3-stage hybrid search (SQL hard constraints + FTS5 + NumPy embeddings).

            Args:
                query: Free-text dining query or vibe description (max 500 chars).
                max_price: Maximum price level (1='$' through 4='$$$$').
                min_price: Minimum price level (1='$' through 4='$$$$').
                price_tiers: Optional explicit list of allowed price tiers (e.g. ['$$', '$$$']).
                city: Optional city filter.
                region: Optional region filter.
                cuisines: Optional cuisine substring filters.
                dietary_required: Strict list of required dietary options (e.g. ['vegetarian', 'gluten_free']).
                allergen_exclude: Strict list of allergens to exclude safely (never coerces unknown to safe).
                user_lat: Optional guest latitude for Haversine distance / radius filtering.
                user_lng: Optional guest longitude for Haversine distance / radius filtering.
                radius_km: Optional strict search radius in kilometers (requires user_lat and user_lng).
                limit: Maximum results to return (clamped to 1..50).

            Returns:
                JSON-serializable dictionary with tenant scope metadata and ranked results.
            """
            try:
                scope = resolve_scope()

                def _validate_str_list(
                    items: list[str] | None, field: str, max_items: int = 10, max_len: int = 64
                ) -> list[str]:
                    if items is None:
                        return []
                    if not isinstance(items, list):
                        raise ValueError(f"{field} must be a list of strings.")
                    if len(items) > max_items:
                        raise ValueError(f"{field} cannot exceed {max_items} items.")
                    cleaned_items: list[str] = []
                    for item in items:
                        if not isinstance(item, str):
                            raise ValueError(f"{field} entries must be strings.")
                        s = item.strip()
                        if len(s) > max_len:
                            raise ValueError(f"{field} entry exceeds {max_len} characters.")
                        if s:
                            cleaned_items.append(s)
                    return cleaned_items

                for f_name, f_val in (
                    ("user_lat", user_lat),
                    ("user_lng", user_lng),
                    ("radius_km", radius_km),
                ):
                    if f_val is not None and (isinstance(f_val, bool) or not math.isfinite(float(f_val))):
                        raise ValueError(f"{f_name} must be a finite number.")
                if city is not None and len(city.strip()) > 100:
                    raise ValueError("city exceeds maximum length of 100 characters.")
                if region is not None and len(region.strip()) > 100:
                    raise ValueError("region exceeds maximum length of 100 characters.")

                filters = SearchFilters(
                    price_tiers=_validate_str_list(price_tiers, "price_tiers", max_len=8),
                    max_price=max_price,
                    min_price=min_price,
                    city=city.strip() if isinstance(city, str) and city.strip() else None,
                    region=region.strip() if isinstance(region, str) and region.strip() else None,
                    cuisines=_validate_str_list(cuisines, "cuisines"),
                    dietary_required=_validate_str_list(dietary_required, "dietary_required"),
                    allergen_exclude=_validate_str_list(allergen_exclude, "allergen_exclude"),
                    user_lat=user_lat,
                    user_lng=user_lng,
                    radius_km=radius_km,
                )
                results = store.search_hybrid(scope, query=query, filters=filters, limit=limit)
                return {
                    "status": "ok" if results else "no_matches",
                    "tenant_id": scope.tenant_id,
                    "mode": scope.mode,
                    "query": query.strip(),
                    "total_returned": len(results),
                    "results": [r.model_dump() for r in results],
                }
            except ValueError as exc:
                logger.warning("Validation error in search_hybrid: %s", exc)
                return {"status": "error", "error": str(exc)}
            except Exception as exc:  # noqa: BLE001
                logger.error("Unexpected error in search_hybrid: %s", exc)
                return {"status": "error", "error": "Unable to complete hybrid search."}

        @mcp.tool()
        def list_brand_locations() -> dict[str, Any]:
            """List all dining locations belonging strictly to the active tenant scope."""
            try:
                scope = resolve_scope()
                tenant = store.get_tenant_config(scope)
                venues = store.list_venues(scope)
                return {
                    "status": "ok",
                    "tenant_id": scope.tenant_id,
                    "tenant_name": tenant.name if tenant else scope.tenant_id,
                    "mode": scope.mode,
                    "data_provenance": tenant.data_provenance if tenant else "catalog",
                    "total_locations": len(venues),
                    "locations": [v.to_legacy_profile() for v in venues],
                }
            except Exception as exc:  # noqa: BLE001
                logger.error("Unexpected error in list_brand_locations: %s", exc)
                return {"status": "error", "error": "Unable to list brand locations."}

        @mcp.tool()
        def get_menu_items(
            venue_id: str | None = None,
            category: str = "",
            dietary_tag: str = "",
        ) -> dict[str, Any]:
            """Retrieve scoped menu items with optional venue, category, and dietary tag filters."""
            try:
                scope = resolve_scope()
                if venue_id is not None and len(venue_id.strip()) > 128:
                    raise ValueError("venue_id exceeds maximum length of 128 characters.")
                clean_category = data_loader._validate_optional_filter(category, "category")
                if len(clean_category) > 100:
                    raise ValueError("category exceeds maximum length of 100 characters.")
                clean_dietary = data_loader._validate_optional_filter(dietary_tag, "dietary_tag")
                if len(clean_dietary) > 64:
                    raise ValueError("dietary_tag exceeds maximum length of 64 characters.")
                if venue_id is not None and venue_id.strip():
                    if store.get_venue(scope, venue_id.strip()) is None:
                        return {"status": "not_found", "message": "Venue not found."}
                items = store.get_menu_items(
                    scope,
                    venue_id=venue_id,
                    category=clean_category,
                    dietary_tag=clean_dietary,
                )
                return {
                    "status": "ok" if items else "no_matches",
                    "tenant_id": scope.tenant_id,
                    "total_returned": len(items),
                    "items": [item.model_dump() for item in items],
                }
            except ValueError as exc:
                logger.warning("Validation error in get_menu_items: %s", exc)
                return {"status": "error", "error": str(exc)}
            except Exception as exc:  # noqa: BLE001
                logger.error("Unexpected error in get_menu_items: %s", exc)
                return {"status": "error", "error": "Unable to retrieve menu items."}

        @mcp.tool()
        def check_allergen_matrix(
            allergen: str,
            venue_id: str | None = None,
        ) -> dict[str, Any]:
            """Deterministic SQL allergen safety check grouping items into safe, contains, trace_risk, and unknown.

            Safety invariant: items with unknown or unverified allergen status are NEVER coerced to safe.
            """
            try:
                scope = resolve_scope()
                if venue_id is not None and venue_id.strip():
                    if store.get_venue(scope, venue_id.strip()) is None:
                        return {"status": "not_found", "message": "Venue not found."}
                result = store.check_allergen_matrix(scope, allergen=allergen, venue_id=venue_id)
                return {
                    "status": "ok",
                    **result.model_dump(),
                }
            except ValueError as exc:
                logger.warning("Validation error in check_allergen_matrix: %s", exc)
                return {"status": "error", "error": str(exc)}
            except Exception as exc:  # noqa: BLE001
                logger.error("Unexpected error in check_allergen_matrix: %s", exc)
                return {"status": "error", "error": "Unable to check allergen matrix."}

        @mcp.tool()
        def get_private_dining_rules(
            venue_id: str | None = None,
            min_guests: int | None = None,
        ) -> dict[str, Any]:
            """Retrieve private dining rooms, capacities, minimum spends, AV capabilities, and event rules."""
            try:
                scope = resolve_scope()
                if venue_id is not None and len(venue_id.strip()) > 128:
                    raise ValueError("venue_id exceeds maximum length of 128 characters.")
                if min_guests is not None:
                    if isinstance(min_guests, bool) or not isinstance(min_guests, int):
                        raise ValueError("min_guests must be an integer.")
                    if min_guests < 1 or min_guests > 500:
                        raise ValueError("min_guests must be between 1 and 500.")
                if venue_id is not None and venue_id.strip():
                    if store.get_venue(scope, venue_id.strip()) is None:
                        return {"status": "not_found", "message": "Venue not found."}
                rooms = store.get_private_dining_rooms(
                    scope, venue_id=venue_id, min_guests=min_guests
                )
                tenant = store.get_tenant_config(scope)
                pdr_email = (
                    tenant.policies.get("private_dining_email", "")
                    if tenant and isinstance(tenant.policies, dict)
                    else ""
                )
                return {
                    "status": "ok" if rooms else "no_matches",
                    "tenant_id": scope.tenant_id,
                    "private_dining_email": pdr_email,
                    "total_rooms": len(rooms),
                    "rooms": [r.model_dump() for r in rooms],
                }
            except ValueError as exc:
                logger.warning("Validation error in get_private_dining_rules: %s", exc)
                return {"status": "error", "error": str(exc)}
            except Exception as exc:  # noqa: BLE001
                logger.error("Unexpected error in get_private_dining_rules: %s", exc)
                return {"status": "error", "error": "Unable to retrieve private dining rules."}

        @mcp.tool()
        def get_specials_and_policies() -> dict[str, Any]:
            """Retrieve the active tenant's seasonal specials, hospitality policies, and allergen disclaimer."""
            try:
                scope = resolve_scope()
                tenant = store.get_tenant_config(scope)
                if tenant is None:
                    return {"status": "not_found", "message": "Tenant configuration not found."}
                return {
                    "status": "ok",
                    "tenant_id": tenant.tenant_id,
                    "name": tenant.name,
                    "mode": tenant.mode,
                    "data_provenance": tenant.data_provenance,
                    "specials": tenant.specials,
                    "policies": tenant.policies,
                    "allergen_disclaimer": tenant.allergen_disclaimer,
                }
            except Exception as exc:  # noqa: BLE001
                logger.error("Unexpected error in get_specials_and_policies: %s", exc)
                return {"status": "error", "error": "Unable to retrieve specials and policies."}

    return mcp
