"""Automated verification suite for the Connoisseur MCP Server and catalog loader."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import data_loader  # noqa: E402
from scripts.smoke_test import (  # noqa: E402
    SERVER_PATH,
    build_scrubbed_env,
    extract_resource_text,
    extract_tool_json,
)


def _server_params() -> StdioServerParameters:
    return StdioServerParameters(
        command=sys.executable,
        args=[str(SERVER_PATH)],
        env=build_scrubbed_env(),
    )


@pytest.mark.asyncio
async def test_live_stdio_list_tools_and_read_resource() -> None:
    """Verify live stdio MCP connection, all 4 registered tools, and raw culinary map resource."""
    async with stdio_client(_server_params()) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            init_res = await session.initialize()
            server_info = getattr(init_res, "server_info", None) or getattr(
                init_res, "serverInfo", None
            )
            assert getattr(server_info, "name", "") == "connoisseur-mcp"

            tools_res = await session.list_tools()
            tool_names = {t.name for t in tools_res.tools}
            assert tool_names == {
                "list_restaurants",
                "get_restaurant_info",
                "recommend_by_vibe",
                "get_review",
            }

            resources_res = await session.list_resources()
            resource_uris = {str(r.uri) for r in resources_res.resources}
            assert "resource://culinary-map/raw" in resource_uris

            raw_res = await session.read_resource("resource://culinary-map/raw")
            raw_text = extract_resource_text(raw_res)
            assert "CALIFORNIA CULINARY MAP" in raw_text
            for expected_name in ("SingleThread", "Benu", "Nepenthe", "Aubergine", "The Kitchen"):
                assert expected_name in raw_text


@pytest.mark.asyncio
async def test_list_restaurants_browsing_and_filters() -> None:
    """Verify list_restaurants supports unfiltered catalog listing as well as region and cuisine filters."""
    async with stdio_client(_server_params()) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()

            # Unfiltered full catalog
            all_res = await session.call_tool("list_restaurants", arguments={})
            all_data: dict[str, Any] = extract_tool_json(all_res)
            assert all_data["status"] == "ok"
            assert all_data["total_catalog"] == 12
            assert all_data["total_returned"] == 12
            assert len(all_data["restaurants"]) == 12
            assert len(all_data["available_regions"]) >= 4

            # Filter by region
            bay_res = await session.call_tool(
                "list_restaurants", arguments={"region": "Bay Area"}
            )
            bay_data: dict[str, Any] = extract_tool_json(bay_res)
            assert bay_data["status"] == "ok"
            bay_names = {r["name"] for r in bay_data["restaurants"]}
            assert {"Benu", "Nopa"}.issubset(bay_names)

            # Filter by cuisine
            kaiseki_res = await session.call_tool(
                "list_restaurants", arguments={"cuisine": "Kaiseki"}
            )
            kaiseki_data: dict[str, Any] = extract_tool_json(kaiseki_res)
            assert kaiseki_data["status"] == "ok"
            kaiseki_names = {r["name"] for r in kaiseki_data["restaurants"]}
            assert "SingleThread" in kaiseki_names

            # Combined filter with no matches returns clean no_matches status
            none_res = await session.call_tool(
                "list_restaurants", arguments={"region": "Antarctica", "cuisine": "Martian"}
            )
            none_data: dict[str, Any] = extract_tool_json(none_res)
            assert none_data["status"] == "no_matches"
            assert none_data["total_returned"] == 0
            assert none_data["restaurants"] == []


@pytest.mark.asyncio
async def test_get_restaurant_info_exact_partial_and_not_found() -> None:
    """Verify get_restaurant_info supports exact, partial, not_found, and sanitized validation errors."""
    async with stdio_client(_server_params()) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()

            exact_res = await session.call_tool(
                "get_restaurant_info", arguments={"restaurant_name": "SingleThread"}
            )
            exact_data: dict[str, Any] = extract_tool_json(exact_res)
            assert exact_data["status"] == "found"
            assert exact_data["match_type"] == "exact"
            assert exact_data["restaurant"]["name"] == "SingleThread"
            assert exact_data["restaurant"]["city"] == "Healdsburg"

            partial_res = await session.call_tool(
                "get_restaurant_info", arguments={"restaurant_name": "panisse"}
            )
            partial_data: dict[str, Any] = extract_tool_json(partial_res)
            assert partial_data["status"] == "found"
            assert partial_data["match_type"] == "partial"
            assert partial_data["restaurant"]["name"] == "Chez Panisse"

            missing_res = await session.call_tool(
                "get_restaurant_info", arguments={"restaurant_name": "Nonexistent Atlantis Bistro"}
            )
            missing_data: dict[str, Any] = extract_tool_json(missing_res)
            assert missing_data["status"] == "not_found"
            assert "available_restaurants" in missing_data
            assert len(missing_data["available_restaurants"]) == 12

            overlong_res = await session.call_tool(
                "get_restaurant_info", arguments={"restaurant_name": "A" * 501}
            )
            overlong_data: dict[str, Any] = extract_tool_json(overlong_res)
            assert overlong_data["status"] == "error"
            assert "500" in overlong_data["error"]
            assert "Traceback" not in json.dumps(overlong_data)


@pytest.mark.asyncio
async def test_recommend_by_vibe_two_pass_and_clamping() -> None:
    """Verify two-pass vibe recommendation (Pass 1 structured + Pass 2 raw text) and [1, 20] clamping."""
    async with stdio_client(_server_params()) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()

            coastal_res = await session.call_tool(
                "recommend_by_vibe", arguments={"vibe": "romantic coastal", "max_results": 3}
            )
            coastal_data: dict[str, Any] = extract_tool_json(coastal_res)
            assert coastal_data["status"] == "ok"
            assert coastal_data["max_results"] == 3
            assert coastal_data["match_summary"]["total_returned"] == 3
            assert coastal_data["match_summary"]["pass_1_structured"] >= 1
            for rec in coastal_data["recommendations"]:
                assert rec["narrative_excerpt"]
                assert rec["match_pass"] in ("pass_1_structured", "pass_2_raw_text")

            raw_only_res = await session.call_tool(
                "recommend_by_vibe", arguments={"vibe": "zen sanctuary", "max_results": 5}
            )
            raw_only_data: dict[str, Any] = extract_tool_json(raw_only_res)
            assert raw_only_data["status"] == "ok"
            assert raw_only_data["match_summary"]["pass_2_raw_text"] >= 1
            names = [r["name"] for r in raw_only_data["recommendations"]]
            assert "n/naka" in names
            nnaka_rec = next(r for r in raw_only_data["recommendations"] if r["name"] == "n/naka")
            assert nnaka_rec["match_pass"] == "pass_2_raw_text"
            assert "zen" in nnaka_rec["narrative_excerpt"].lower()

            low_res = await session.call_tool(
                "recommend_by_vibe", arguments={"vibe": "romantic", "max_results": 0}
            )
            low_data: dict[str, Any] = extract_tool_json(low_res)
            assert low_data["max_results"] == 1
            assert len(low_data["recommendations"]) == 1

            high_res = await session.call_tool(
                "recommend_by_vibe", arguments={"vibe": "romantic", "max_results": 999}
            )
            high_data: dict[str, Any] = extract_tool_json(high_res)
            assert high_data["max_results"] == 20
            assert len(high_data["recommendations"]) <= 12


@pytest.mark.asyncio
async def test_get_review_found_and_not_found() -> None:
    """Verify get_review returns curated reviews and handles unknown venues gracefully."""
    async with stdio_client(_server_params()) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()

            found_res = await session.call_tool(
                "get_review", arguments={"restaurant_name": "aubergine"}
            )
            found_data: dict[str, Any] = extract_tool_json(found_res)
            assert found_data["status"] == "found"
            assert found_data["restaurant_name"] == "Aubergine"
            assert found_data["review"]["rating"] >= 4.5
            assert found_data["review"]["augmented_insights"]
            assert len(found_data["review"]["diner_highlights"]) >= 1

            missing_res = await session.call_tool(
                "get_review", arguments={"restaurant_name": "Unknown Mars Diner"}
            )
            missing_data: dict[str, Any] = extract_tool_json(missing_res)
            assert missing_data["status"] == "not_found"
            assert "available_reviews" in missing_data
            assert len(missing_data["available_reviews"]) == 12


def test_zero_trust_path_traversal_rejected() -> None:
    """Zero-Trust Path Containment: safe_resolve_path rejects traversal, absolute, UNC, and null-byte inputs."""
    malicious_inputs = [
        "../server.py",
        r"..\server.py",
        "../../Windows/System32/drivers/etc/hosts",
        r"C:\Windows\win.ini",
        r"\\localhost\C$\Windows\win.ini",
        "/etc/passwd",
        "restaurants.json\x00.txt",
    ]
    for bad_path in malicious_inputs:
        with pytest.raises(ValueError):
            data_loader.safe_resolve_path(bad_path)


def test_zero_trust_external_data_dir_override_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Zero-Trust Path Containment: DATA_DIR pointing outside PROJECT_ROOT raises ValueError."""
    external_dir = str(PROJECT_ROOT.parent)
    monkeypatch.setenv("DATA_DIR", external_dir)
    with pytest.raises(ValueError, match="containment"):
        data_loader.get_data_dir()

    monkeypatch.setenv("DATA_DIR", r"C:\Windows")
    with pytest.raises(ValueError, match="containment"):
        data_loader.load_culinary_map_text()


def test_zero_trust_scrubbed_env_strips_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Zero-Trust Least-Privilege: build_scrubbed_env never forwards API keys or credentials."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret-do-not-leak")
    monkeypatch.setenv("GEMINI_API_KEY", "gem-secret-do-not-leak")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-secret")
    monkeypatch.setenv("BOOKING_SIGNING_SECRET", "hmac-secret-do-not-leak")
    env = build_scrubbed_env()
    assert "ANTHROPIC_API_KEY" not in env
    assert "GEMINI_API_KEY" not in env
    assert "OPENAI_API_KEY" not in env
    assert "BOOKING_SIGNING_SECRET" not in env
