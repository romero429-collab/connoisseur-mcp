"""Connoisseur MCP Server — Production Model Context Protocol server over stdio."""

from __future__ import annotations

import logging
import sys
from typing import Any

from fastmcp import FastMCP

import data_loader

# Zero-Trust Stdio Isolation: diagnostic logs write strictly to stderr so stdout remains pure JSON-RPC.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stderr,
    force=True,
)
logger = logging.getLogger("connoisseur.mcp.server")

mcp = FastMCP("connoisseur-mcp")


@mcp.resource("resource://culinary-map/raw", mime_type="text/plain")
def get_culinary_map_raw() -> str:
    """Return the full culinary narrative guide as plain text."""
    try:
        return data_loader.load_culinary_map_text()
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
        return data_loader.list_restaurants(region=region, cuisine=cuisine)
    except ValueError as exc:
        logger.warning("Validation error in list_restaurants: %s", exc)
        return {
            "status": "error",
            "error": str(exc),
        }
    except Exception as exc:  # noqa: BLE001
        logger.error("Unexpected error in list_restaurants: %s", exc)
        return {
            "status": "error",
            "error": "Unable to list restaurants at this time.",
        }


@mcp.tool()
def get_restaurant_info(restaurant_name: str) -> dict[str, Any]:
    """Retrieve structured profile details for a restaurant by exact or partial name.

    Args:
        restaurant_name: Full or partial name of the restaurant (max 500 chars).

    Returns:
        JSON-serializable dictionary with restaurant profile details or a not_found payload.
    """
    try:
        return data_loader.find_restaurant(restaurant_name)
    except ValueError as exc:
        logger.warning("Validation error in get_restaurant_info: %s", exc)
        return {
            "status": "error",
            "error": str(exc),
        }
    except Exception as exc:  # noqa: BLE001
        logger.error("Unexpected error in get_restaurant_info: %s", exc)
        return {
            "status": "error",
            "error": "Unable to retrieve restaurant information at this time.",
        }


@mcp.tool()
def recommend_by_vibe(vibe: str, max_results: int = 5) -> dict[str, Any]:
    """Recommend restaurants matching a desired dining vibe, occasion, or atmosphere.

    Uses a deterministic two-pass recommendation engine:
      - Pass 1: Structured vibe tag matching in ``restaurants.json``.
      - Pass 2: Narrative raw-text fallback and excerpt enrichment from the culinary guide.

    Args:
        vibe: Desired vibe, mood, or setting (e.g., 'romantic coastal', 'late-night', max 500 chars).
        max_results: Maximum number of recommendations to return (clamped to 1..20).

    Returns:
        JSON-serializable dictionary with match_summary and ranked recommendations.
    """
    try:
        return data_loader.recommend_restaurants_by_vibe(vibe=vibe, max_results=max_results)
    except ValueError as exc:
        logger.warning("Validation error in recommend_by_vibe: %s", exc)
        return {
            "status": "error",
            "error": str(exc),
        }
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
        return data_loader.find_review(restaurant_name)
    except ValueError as exc:
        logger.warning("Validation error in get_review: %s", exc)
        return {
            "status": "error",
            "error": str(exc),
        }
    except Exception as exc:  # noqa: BLE001
        logger.error("Unexpected error in get_review: %s", exc)
        return {
            "status": "error",
            "error": "Unable to retrieve restaurant review at this time.",
        }


if __name__ == "__main__":
    mcp.run(transport="stdio", show_banner=False)
