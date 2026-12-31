"""Automated verification suite for the Connoisseur AI Multi-Provider Concierge Host."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from langchain_core.messages import AIMessage, BaseMessage

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import app  # noqa: E402


def _clear_provider_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "LLM_PROVIDER",
        "MOCK_LLM",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_MODEL",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "OPENAI_MODEL",
        "WATSONX_APIKEY",
        "WATSONX_AI_PROJECT_ID",
        "WATSONX_PROJECT_ID",
        "WATSONX_MODEL_ID",
    ):
        monkeypatch.delenv(var, raising=False)


@pytest.mark.asyncio
async def test_runtime_fastmcp_discovery_and_schema_conversion() -> None:
    """Verify fastmcp.Client discovers all 4 tools at runtime and converts to OpenAI & Anthropic schemas."""
    async with app.create_mcp_client() as mcp_client:
        openai_tools, allowed_tools = await app.discover_mcp_tools(mcp_client)

    assert allowed_tools == {
        "list_restaurants",
        "get_restaurant_info",
        "recommend_by_vibe",
        "get_review",
    }
    assert len(openai_tools) == 4

    for schema in openai_tools:
        assert schema["type"] == "function"
        fn = schema["function"]
        assert fn["name"] in allowed_tools
        assert fn["description"]
        assert fn["parameters"]["type"] == "object"
        assert isinstance(fn["parameters"]["properties"], dict)

    anthropic_tools = app.openai_tools_to_anthropic_tools(openai_tools)
    assert len(anthropic_tools) == 4
    assert {t["name"] for t in anthropic_tools} == allowed_tools
    for tool in anthropic_tools:
        assert "input_schema" in tool
        assert tool["input_schema"]["type"] == "object"


def test_multi_provider_router_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify LLM_PROVIDER routing across auto, anthropic, openai, watsonx, and demo modes."""
    _clear_provider_env(monkeypatch)

    # Default auto with no credentials -> demo
    provider, _ = app.resolve_llm_provider()
    assert provider == "demo"

    # Auto with Watsonx only
    monkeypatch.setenv("WATSONX_APIKEY", "wx-live-key")
    monkeypatch.setenv("WATSONX_PROJECT_ID", "wx-fallback-proj")
    assert app.get_watsonx_project_id() == "wx-fallback-proj"
    assert app.resolve_llm_provider()[0] == "watsonx"

    # Primary WATSONX_AI_PROJECT_ID overrides fallback
    monkeypatch.setenv("WATSONX_AI_PROJECT_ID", "wx-primary-proj")
    assert app.get_watsonx_project_id() == "wx-primary-proj"

    # Auto prioritizes OpenAI over Watsonx when OpenAI key added
    monkeypatch.setenv("OPENAI_API_KEY", "sk-live-openai")
    assert app.resolve_llm_provider()[0] == "openai"

    # Auto prioritizes Anthropic over OpenAI when Anthropic key added
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-live")
    assert app.resolve_llm_provider()[0] == "anthropic"

    # Explicit overrides
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    assert app.resolve_llm_provider()[0] == "openai"

    monkeypatch.setenv("LLM_PROVIDER", "watsonx")
    assert app.resolve_llm_provider()[0] == "watsonx"

    monkeypatch.setenv("LLM_PROVIDER", "demo")
    assert app.resolve_llm_provider()[0] == "demo"

    # MOCK_LLM=1 overrides explicit provider
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("MOCK_LLM", "1")
    assert app.resolve_llm_provider()[0] == "demo"

    # Custom keyless local OpenAI-compatible base URL (e.g., Ollama)
    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://localhost:11434/v1")
    assert app.resolve_llm_provider()[0] == "openai"


@pytest.mark.asyncio
async def test_anthropic_adapter_round_trip_with_live_mcp_server() -> None:
    """Verify AnthropicConciergeAdapter translates MCP schemas and runs a full ReAct tool round-trip."""
    call_count = 0

    async def _fake_create(**kwargs: Any) -> Any:
        nonlocal call_count
        call_count += 1
        assert kwargs["model"] == "claude-3-5-haiku-latest"
        assert "tools" in kwargs and len(kwargs["tools"]) == 4
        if call_count == 1:
            return SimpleNamespace(
                content=[
                    SimpleNamespace(
                        type="tool_use",
                        id="toolu_test_1",
                        name="get_restaurant_info",
                        input={"restaurant_name": "SingleThread"},
                    )
                ]
            )
        # Second turn must receive tool_result in user content
        last_msg = kwargs["messages"][-1]
        assert last_msg["role"] == "user"
        assert last_msg["content"][0]["type"] == "tool_result"
        assert "Healdsburg" in last_msg["content"][0]["content"]
        return SimpleNamespace(
            content=[
                SimpleNamespace(
                    type="text",
                    text="SingleThread in Healdsburg offers three-Michelin-star farm-to-table kaiseki.",
                )
            ]
        )

    fake_client = SimpleNamespace(messages=SimpleNamespace(create=_fake_create))
    adapter = app.AnthropicConciergeAdapter(
        api_key="sk-ant-test",
        model="claude-3-5-haiku-latest",
        client=fake_client,
    )

    reply = await app.chat_with_agent("Tell me about SingleThread", llm=adapter)
    assert call_count == 2
    assert "SingleThread" in reply
    assert "Healdsburg" in reply


@pytest.mark.asyncio
async def test_openai_compatible_adapter_round_trip_with_live_mcp_server() -> None:
    """Verify OpenAICompatibleConciergeAdapter executes ReAct tool calls via httpx against live MCP."""
    call_count = 0

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        body = request.read().decode("utf-8")
        assert "get_review" in body
        if call_count == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_oai_1",
                                        "type": "function",
                                        "function": {
                                            "name": "get_review",
                                            "arguments": '{"restaurant_name": "Benu"}',
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        assert "4.9" in body or "Benu" in body
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "Benu earns top praise for its refined Korean-Cantonese-French tasting menu.",
                        }
                    }
                ]
            },
        )

    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        adapter = app.OpenAICompatibleConciergeAdapter(
            api_key="sk-test-openai",
            base_url="https://api.example.com/v1",
            model="gpt-4o-mini",
            http_client=http_client,
        )
        reply = await app.chat_with_agent("Show me the review for Benu", llm=adapter)

    assert call_count == 2
    assert "Benu" in reply


@pytest.mark.asyncio
async def test_react_loop_for_quick_starts_and_catalog_browsing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify full ReAct loop in demo mode across all 3 quick-start prompts and catalog browsing."""
    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("LLM_PROVIDER", "demo")

    r1 = await app.chat_with_agent(app.QUICK_START_PROMPTS[0])
    assert any(name in r1 for name in ("Gjelina", "Nepenthe", "Aubergine"))
    assert "Pass 1" in r1

    r2 = await app.chat_with_agent(app.QUICK_START_PROMPTS[1])
    assert "SingleThread" in r2
    assert "Healdsburg" in r2

    r3 = await app.chat_with_agent(app.QUICK_START_PROMPTS[2])
    assert "Benu" in r3
    assert "4.9" in r3 or "Critic Summary" in r3

    r4 = await app.chat_with_agent("List all restaurants in Bay Area")
    assert "Benu" in r4
    assert "Nopa" in r4


@pytest.mark.asyncio
async def test_zero_trust_unknown_tool_blocked_by_allowlist() -> None:
    """Zero-Trust Guardrail: hallucinated tool call is blocked before reaching the MCP server."""

    class HallucinatingLLM:
        def __init__(self) -> None:
            self.calls = 0

        def bind_tools(self, tools: list[dict[str, Any]]) -> HallucinatingLLM:
            _ = tools
            return self

        async def ainvoke(self, messages: list[BaseMessage]) -> AIMessage:
            self.calls += 1
            if self.calls == 1:
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "drop_database_table",
                            "args": {"table": "restaurants"},
                            "id": "call_bad_1",
                        }
                    ],
                )
            last = str(messages[-1].content)
            return AIMessage(content=f"Handled safely: {last}", tool_calls=[])

    async with app.create_mcp_client() as live_client:
        spy_call = AsyncMock(
            side_effect=AssertionError("Unauthorized tool must never reach MCP server")
        )
        original_call_tool = live_client.call_tool
        live_client.call_tool = spy_call  # type: ignore[method-assign]
        try:
            reply = await app.chat_with_agent(
                "Run unauthorized tool",
                llm=HallucinatingLLM(),
                mcp_client=live_client,
            )
        finally:
            live_client.call_tool = original_call_tool  # type: ignore[method-assign]

    assert spy_call.await_count == 0
    assert "not permitted" in reply.lower() or "blocked" in reply.lower()


@pytest.mark.asyncio
async def test_zero_trust_max_tool_iterations_cap_enforced() -> None:
    """Zero-Trust Bounded Loop: infinite tool-calling model terminates at MAX_TOOL_ITERATIONS = 6."""

    class InfiniteToolLLM:
        def __init__(self) -> None:
            self.invocations = 0

        def bind_tools(self, tools: list[dict[str, Any]]) -> InfiniteToolLLM:
            _ = tools
            return self

        async def ainvoke(self, messages: list[BaseMessage]) -> AIMessage:
            _ = messages
            self.invocations += 1
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "get_restaurant_info",
                        "args": {"restaurant_name": "Benu"},
                        "id": f"call_loop_{self.invocations}",
                    }
                ],
            )

    loop_llm = InfiniteToolLLM()
    reply = await app.chat_with_agent(
        "Loop forever on Benu",
        llm=loop_llm,
        max_iterations=app.MAX_TOOL_ITERATIONS,
    )
    assert loop_llm.invocations == app.MAX_TOOL_ITERATIONS == 6
    assert "maximum tool-call safety limit" in reply.lower()


@pytest.mark.asyncio
async def test_zero_trust_prompt_length_cap_enforced() -> None:
    """Zero-Trust Input Guardrail: prompts exceeding 2000 characters are rejected cleanly."""
    oversized = "A" * (app.MAX_USER_PROMPT_CHARS + 1)
    reply = await app.chat_with_agent(oversized)
    assert "2000" in reply
    assert "Traceback" not in reply


@pytest.mark.asyncio
async def test_handle_chat_yields_thinking_then_final_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify Gradio async generator handle_chat yields 'Thinking...' first and final answer second."""
    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("LLM_PROVIDER", "demo")
    yielded: list[tuple[str, list[dict[str, Any]]]] = []

    async for item in app.handle_chat("Tell me about SingleThread", []):
        yielded.append(item)

    assert len(yielded) == 2
    first_input, first_history = yielded[0]
    assert first_input == ""
    assert first_history[-2] == {"role": "user", "content": "Tell me about SingleThread"}
    assert first_history[-1] == {"role": "assistant", "content": "Thinking..."}

    second_input, second_history = yielded[1]
    assert second_input == ""
    assert second_history[-2] == {"role": "user", "content": "Tell me about SingleThread"}
    assert "SingleThread" in second_history[-1]["content"]
    assert "Healdsburg" in second_history[-1]["content"]


def test_cloud_run_and_localhost_server_binding(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify PORT (Cloud Run) -> GRADIO_SERVER_PORT -> 7860 resolution and host binding."""
    monkeypatch.delenv("PORT", raising=False)
    monkeypatch.delenv("GRADIO_SERVER_PORT", raising=False)
    monkeypatch.delenv("GRADIO_SERVER_NAME", raising=False)
    assert app.resolve_server_binding() == ("127.0.0.1", 7860)

    monkeypatch.setenv("GRADIO_SERVER_PORT", "7865")
    assert app.resolve_server_binding() == ("127.0.0.1", 7865)

    monkeypatch.setenv("PORT", "8080")
    monkeypatch.setenv("GRADIO_SERVER_NAME", "0.0.0.0")
    assert app.resolve_server_binding() == ("0.0.0.0", 8080)


def test_build_ui_constructs_gradio_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify build_ui constructs Gradio Blocks cleanly with Connoisseur AI commercial branding."""
    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("LLM_PROVIDER", "demo")
    demo = app.build_ui(
        mode_badge="Instant Demo Concierge (Offline ReAct)",
        discovered_tools=[
            "get_restaurant_info",
            "get_review",
            "list_restaurants",
            "recommend_by_vibe",
        ],
        initial_history=[
            {"role": "user", "content": "Tell me about SingleThread"},
            {"role": "assistant", "content": "SingleThread in Healdsburg..."},
        ],
    )
    assert demo is not None
    assert "Connoisseur AI" in str(demo.title)
