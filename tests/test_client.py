"""Automated verification suite for the Connoisseur MCP Reference Client."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from mcp import ClientSession, types
from mcp.client.stdio import StdioServerParameters, stdio_client

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import client  # noqa: E402


def _server_params() -> StdioServerParameters:
    return StdioServerParameters(
        command=sys.executable,
        args=[str(client.SERVER_PATH)],
        env=client.build_scrubbed_env(),
    )


@pytest.mark.asyncio
async def test_verify_connection_discovers_all_tools_and_resources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify live stdio connection discovers all 4 MCP tools and resource://culinary-map/raw."""
    monkeypatch.setenv("LLM_PROVIDER", "demo")
    captured: list[str] = []

    async with stdio_client(_server_params()) as (read_stream, write_stream):
        async with ClientSession(
            read_stream,
            write_stream,
            list_roots_callback=client.list_roots,
            sampling_callback=client.handle_sampling,
        ) as session:
            info = await client.verify_connection(session, force_demo=True, emit=captured.append)

    assert info["server_name"] == "connoisseur-mcp"
    assert info["allowed_tools"] == {
        "list_restaurants",
        "get_restaurant_info",
        "recommend_by_vibe",
        "get_review",
    }
    assert "resource://culinary-map/raw" in info["resources"]
    assert info["sampling_model"] == "connoisseur-demo-concierge"
    assert any("Demo sampling mode active" in line for line in captured)


@pytest.mark.asyncio
async def test_list_roots_callback_returns_project_file_uri() -> None:
    """Verify list_roots returns a valid file:/// URI pointing to connoisseur-mcp."""
    result = await client.list_roots(context=None)
    assert isinstance(result, types.ListRootsResult)
    assert len(result.roots) == 1

    root = result.roots[0]
    uri_str = str(root.uri)
    assert root.name == "connoisseur-mcp"
    assert uri_str.startswith("file:///")
    assert uri_str.rstrip("/").lower().endswith("/connoisseur-mcp")


@pytest.mark.asyncio
async def test_handle_sampling_demo_mode_returns_valid_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify handle_sampling returns a valid CreateMessageResult in offline demo mode."""
    monkeypatch.setenv("LLM_PROVIDER", "demo")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    params = types.CreateMessageRequestParams(
        messages=[
            types.SamplingMessage(
                role="user",
                content=types.TextContent(
                    type="text",
                    text="Recommend a romantic coastal California dinner.",
                ),
            )
        ],
        maxTokens=200,
    )
    res = await client.handle_sampling(context=None, params=params, force_demo=True)
    assert isinstance(res, types.CreateMessageResult)
    assert res.role == "assistant"
    assert res.model == "connoisseur-demo-concierge"
    stop_reason = getattr(res, "stop_reason", None) or getattr(res, "stopReason", None)
    assert stop_reason == "endTurn"
    assert isinstance(res.content, types.TextContent)
    assert "Aubergine" in res.content.text or "SingleThread" in res.content.text


@pytest.mark.asyncio
async def test_all_four_demos_and_zero_trust_tool_allowlist_enforcement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify shared call_tool executes all 4 demos cleanly and blocks unknown tools before MCP call."""
    monkeypatch.setenv("LLM_PROVIDER", "demo")
    sink: list[str] = []

    async with stdio_client(_server_params()) as (read_stream, write_stream):
        async with ClientSession(
            read_stream,
            write_stream,
            list_roots_callback=client.list_roots,
            sampling_callback=client.handle_sampling,
        ) as session:
            info = await client.verify_connection(session, force_demo=True, emit=sink.append)
            allowed = info["allowed_tools"]

            demo1 = await client.demo_list_restaurants(
                session, allowed_tools=allowed, emit=sink.append
            )
            assert demo1["status"] == "ok"
            assert demo1["total_returned"] >= 2

            demo2 = await client.demo_get_restaurant_info(
                session, allowed_tools=allowed, emit=sink.append
            )
            assert demo2["partial"]["status"] == "found"
            assert demo2["partial"]["restaurant"]["name"] == "Chez Panisse"
            assert demo2["not_found"]["status"] == "not_found"

            demo3 = await client.demo_recommend_by_vibe(
                session, allowed_tools=allowed, emit=sink.append
            )
            assert demo3["status"] == "ok"
            assert demo3["match_summary"]["total_returned"] == 3

            demo4 = await client.demo_get_review(
                session, allowed_tools=allowed, emit=sink.append
            )
            assert demo4["status"] == "found"
            assert demo4["restaurant_name"] == "SingleThread"
            assert demo4["review"]["rating"] >= 4.5

            # Zero-Trust Negative Test: unknown/hallucinated tool rejected BEFORE session.call_tool
            spy_call = AsyncMock(side_effect=AssertionError("Server call_tool must not be invoked"))
            monkeypatch.setattr(session, "call_tool", spy_call)
            with pytest.raises(ValueError, match="Allowlist Violation"):
                await client.call_tool(
                    session,
                    "delete_all_restaurants",
                    {"confirm": True},
                    allowed_tools=allowed,
                    emit=sink.append,
                )
            assert spy_call.await_count == 0


def test_client_scrubbed_env_strips_all_provider_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """Zero-Trust Least-Privilege: client.build_scrubbed_env strips all LLM provider secrets."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret-key")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-secret-key")
    monkeypatch.setenv("WATSONX_APIKEY", "wx-secret-key")
    env = client.build_scrubbed_env()
    assert "ANTHROPIC_API_KEY" not in env
    assert "OPENAI_API_KEY" not in env
    assert "WATSONX_APIKEY" not in env
