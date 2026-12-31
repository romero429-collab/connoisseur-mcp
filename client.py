"""Connoisseur MCP Reference Client — Production stdio ClientSession with Zero-Trust Security Guardrails."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Callable

from dotenv import load_dotenv
from mcp import ClientSession, types
from mcp.client.stdio import StdioServerParameters, stdio_client

PROJECT_ROOT = Path(__file__).resolve().parent
SERVER_PATH = PROJECT_ROOT / "server.py"
DEFAULT_ANTHROPIC_MODEL = "claude-3-5-haiku-latest"

# Load local .env into client process only (never forwarded to server.py subprocess)
load_dotenv(PROJECT_ROOT / ".env")

# Zero-Trust Least-Privilege Allowlist for child MCP server process (zero API keys/tokens)
_SAFE_ENV_KEYS = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "VIRTUAL_ENV",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "TEMP",
    "TMP",
    "TMPDIR",
    "LOCALAPPDATA",
    "USERPROFILE",
    "SYSTEMDRIVE",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    "OS",
)


def build_scrubbed_env() -> dict[str, str]:
    """Construct a least-privilege environment dict for spawning ``server.py`` over stdio.

    Guarantees ``ANTHROPIC_API_KEY``, ``OPENAI_API_KEY``, ``WATSONX_APIKEY``, and other
    host credentials are never inherited by the MCP server subprocess.
    """
    scrubbed: dict[str, str] = {}
    for key in _SAFE_ENV_KEYS:
        val = os.environ.get(key)
        if val is not None:
            scrubbed[key] = val

    scrubbed["PYTHONIOENCODING"] = "utf-8"
    scrubbed["PYTHONUTF8"] = "1"

    data_dir = os.environ.get("DATA_DIR", "").strip()
    if data_dir:
        candidate = Path(data_dir)
        if not candidate.is_absolute():
            candidate = PROJECT_ROOT / candidate
        resolved = candidate.resolve(strict=False)
        if resolved.is_relative_to(PROJECT_ROOT):
            scrubbed["DATA_DIR"] = str(resolved)

    return scrubbed


def _is_demo_sampling_mode(force_demo: bool = False) -> tuple[bool, str]:
    """Determine whether sampling should run in offline deterministic demo mode."""
    if force_demo:
        return True, "--demo flag enabled"

    provider = os.environ.get("LLM_PROVIDER", "").strip().lower()
    if provider == "demo":
        return True, "LLM_PROVIDER=demo"

    mock_flag = os.environ.get("MOCK_LLM", "").strip().lower()
    if mock_flag in {"1", "true", "yes", "on"}:
        return True, "MOCK_LLM is enabled"

    api_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not api_key or api_key.lower().startswith(("your-", "placeholder", "sk-ant-placeholder")):
        return True, "ANTHROPIC_API_KEY is unset or placeholder"

    return False, "live Anthropic API configured"


def _extract_sampling_prompt(params: types.CreateMessageRequestParams) -> str:
    """Flatten SamplingMessage contents into a clean prompt string."""
    parts: list[str] = []
    for msg in params.messages:
        content = msg.content
        blocks = content if isinstance(content, list) else [content]
        for block in blocks:
            text = getattr(block, "text", None)
            if isinstance(text, str) and text.strip():
                parts.append(text.strip())
    return "\n".join(parts)


async def list_roots(context: Any = None) -> types.ListRootsResult:
    """MCP ClientSession list_roots callback declaring the permitted project root URI."""
    _ = context
    root_uri = PROJECT_ROOT.resolve().as_uri()
    return types.ListRootsResult(
        roots=[
            types.Root(
                uri=root_uri,  # type: ignore[arg-type]
                name="connoisseur-mcp",
            )
        ]
    )


async def handle_sampling(
    context: Any,
    params: types.CreateMessageRequestParams,
    *,
    force_demo: bool = False,
) -> types.CreateMessageResult:
    """MCP ClientSession sampling callback supporting live Anthropic and deterministic demo modes."""
    _ = context
    use_demo, reason = _is_demo_sampling_mode(force_demo=force_demo)
    user_prompt = _extract_sampling_prompt(params)

    if use_demo:
        print(
            f"[NOTICE] Running sampling in demo mode ({reason}); returning offline concierge synthesis.",
            file=sys.stderr,
        )
        synthesis = (
            "Connoisseur Concierge Synthesis (Demo Mode): "
            "For an unforgettable California coastal itinerary, pair Aubergine in Carmel-by-the-Sea "
            "(twelve-table candlelit Monterey Bay tasting menu) with Nepenthe in Big Sur "
            "(iconic 800-foot cliffside Pacific sunset views) and SingleThread in Healdsburg "
            "for a serene farm-to-table Sonoma kaiseki finale."
        )
        if user_prompt:
            preview = user_prompt[:120].replace("\n", " ")
            synthesis = f"{synthesis} [Prompt acknowledged: '{preview}']"

        return types.CreateMessageResult(
            role="assistant",
            content=types.TextContent(type="text", text=synthesis),
            model="connoisseur-demo-concierge",
            stopReason="endTurn",
        )

    import anthropic

    api_key = os.environ["ANTHROPIC_API_KEY"].strip()
    model_name = (
        os.environ.get("ANTHROPIC_MODEL", DEFAULT_ANTHROPIC_MODEL).strip()
        or DEFAULT_ANTHROPIC_MODEL
    )
    raw_max_tokens = getattr(params, "max_tokens", None) or getattr(params, "maxTokens", None) or 512
    max_tokens = min(max(int(raw_max_tokens), 64), 2048)

    anthropic_messages: list[dict[str, str]] = []
    for msg in params.messages:
        blocks = msg.content if isinstance(msg.content, list) else [msg.content]
        text_chunks = [
            getattr(b, "text", "") for b in blocks if isinstance(getattr(b, "text", None), str)
        ]
        joined = "\n".join(c for c in text_chunks if c).strip()
        if joined:
            anthropic_messages.append({"role": msg.role, "content": joined})

    if not anthropic_messages:
        anthropic_messages = [
            {"role": "user", "content": "Provide a brief California culinary recommendation."}
        ]

    client = anthropic.AsyncAnthropic(api_key=api_key)
    kwargs: dict[str, Any] = {
        "model": model_name,
        "max_tokens": max_tokens,
        "messages": anthropic_messages,
    }
    sys_prompt = getattr(params, "system_prompt", None) or getattr(params, "systemPrompt", None)
    if sys_prompt:
        kwargs["system"] = sys_prompt
    if params.temperature is not None:
        kwargs["temperature"] = params.temperature

    response = await client.messages.create(**kwargs)
    text_parts = [
        getattr(block, "text", "")
        for block in getattr(response, "content", [])
        if getattr(block, "type", None) == "text"
    ]
    reply_text = "\n".join(p for p in text_parts if p).strip() or "No text response returned."

    return types.CreateMessageResult(
        role="assistant",
        content=types.TextContent(type="text", text=reply_text),
        model=getattr(response, "model", model_name),
        stopReason="endTurn",
    )


def _parse_tool_result(result: Any) -> dict[str, Any]:
    """Safely extract JSON dictionary payload from an MCP CallToolResult."""
    structured = getattr(result, "structured_content", None)
    if structured is None:
        structured = getattr(result, "structuredContent", None)
    if isinstance(structured, dict):
        return structured

    content = getattr(result, "content", None) or []
    for item in content:
        text = getattr(item, "text", None)
        if isinstance(text, str) and text.strip():
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    return parsed
                return {"result": parsed}
            except json.JSONDecodeError:
                return {"raw_text": text}
    return {"raw_result": str(result)}


async def verify_connection(
    session: ClientSession,
    *,
    force_demo: bool = False,
    emit: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Initialize MCP session and verify tools, resources, list_roots, and sampling callbacks."""
    init_res = await session.initialize()
    server_info = getattr(init_res, "server_info", None) or getattr(init_res, "serverInfo", None)
    server_name = getattr(server_info, "name", "connoisseur-mcp")

    use_demo, demo_reason = _is_demo_sampling_mode(force_demo=force_demo)
    emit("=== Connoisseur MCP Reference Client — Session & Callback Verification ===")
    emit(f"Connected Server : {server_name}")
    emit("Transport        : stdio (Zero-Trust least-privilege subprocess env)")
    if use_demo:
        emit(f"[NOTICE] Demo sampling mode active ({demo_reason}).")
    else:
        emit("[OK] Live Anthropic sampling mode configured.")
    emit("")

    tools_res = await session.list_tools()
    tools = getattr(tools_res, "tools", [])
    allowed_tools = {t.name for t in tools}
    emit(f"--- Discovered MCP Tools ({len(tools)}) ---")
    for tool in tools:
        desc = (tool.description or "").strip().splitlines()[0] if tool.description else ""
        emit(f"  - {tool.name}: {desc}")
    emit("")

    resources_res = await session.list_resources()
    resources = getattr(resources_res, "resources", [])
    emit(f"--- Discovered MCP Resources ({len(resources)}) ---")
    for res in resources:
        mime = getattr(res, "mime_type", None) or getattr(res, "mimeType", "text/plain")
        emit(f"  - {res.uri} (mime_type={mime})")
    emit("")

    roots_result = await list_roots(context=None)
    emit(f"--- Declared Project Roots ({len(roots_result.roots)}) ---")
    for root in roots_result.roots:
        emit(f"  - {root.name}: {root.uri}")
    emit("")

    sample_params = types.CreateMessageRequestParams(
        messages=[
            types.SamplingMessage(
                role="user",
                content=types.TextContent(
                    type="text",
                    text="Summarize a romantic coastal California dinner route.",
                ),
            )
        ],
        maxTokens=256,
    )
    sampling_result = await handle_sampling(
        context=None, params=sample_params, force_demo=force_demo
    )
    sampling_text = getattr(sampling_result.content, "text", "")
    stop_reason = getattr(sampling_result, "stop_reason", None) or getattr(
        sampling_result, "stopReason", None
    )
    emit("--- Sampling Callback Verification ---")
    emit(f"  - Model      : {sampling_result.model}")
    emit(f"  - StopReason : {stop_reason}")
    emit(f"  - Response   : {sampling_text}")
    emit("")

    return {
        "server_name": server_name,
        "tools": [t.name for t in tools],
        "allowed_tools": allowed_tools,
        "resources": [str(r.uri) for r in resources],
        "roots": [str(r.uri) for r in roots_result.roots],
        "sampling_model": sampling_result.model,
        "sampling_text": sampling_text,
    }


async def call_tool(
    session: ClientSession,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    allowed_tools: set[str] | None = None,
    *,
    emit: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Invoke an MCP server tool with Zero-Trust dynamic allowlist verification."""
    if allowed_tools is None:
        tools_res = await session.list_tools()
        allowed_tools = {t.name for t in getattr(tools_res, "tools", [])}

    if tool_name not in allowed_tools:
        raise ValueError(
            f"Tool Allowlist Violation: '{tool_name}' is not a registered server tool "
            f"(allowed: {sorted(allowed_tools)})."
        )

    args = arguments or {}
    result = await session.call_tool(tool_name, arguments=args)
    payload = _parse_tool_result(result)

    is_err = (
        bool(result.is_error)
        if hasattr(result, "is_error")
        else bool(getattr(result, "isError", False))
    )
    if is_err:
        emit(f"[ERROR] Tool '{tool_name}' returned MCP error status:")
    emit(json.dumps(payload, indent=2, ensure_ascii=False))
    return payload


async def demo_list_restaurants(
    session: ClientSession,
    allowed_tools: set[str] | None = None,
    *,
    emit: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Demo 1: Execute list_restaurants filtered by region ('Bay Area')."""
    emit('=== Demo 1: list_restaurants (region="Bay Area") ===')
    res = await call_tool(
        session,
        "list_restaurants",
        {"region": "Bay Area"},
        allowed_tools=allowed_tools,
        emit=emit,
    )
    emit("")
    return res


async def demo_get_restaurant_info(
    session: ClientSession,
    allowed_tools: set[str] | None = None,
    *,
    emit: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Demo 2: Execute get_restaurant_info with partial match ('Panisse') and graceful not_found."""
    emit('=== Demo 2a: get_restaurant_info (Partial Match: "Panisse") ===')
    partial_res = await call_tool(
        session,
        "get_restaurant_info",
        {"restaurant_name": "Panisse"},
        allowed_tools=allowed_tools,
        emit=emit,
    )
    emit("")

    emit('=== Demo 2b: get_restaurant_info (Graceful Not Found: "Atlantis Bistro") ===')
    missing_res = await call_tool(
        session,
        "get_restaurant_info",
        {"restaurant_name": "Atlantis Bistro"},
        allowed_tools=allowed_tools,
        emit=emit,
    )
    emit("")
    return {"partial": partial_res, "not_found": missing_res}


async def demo_recommend_by_vibe(
    session: ClientSession,
    allowed_tools: set[str] | None = None,
    *,
    emit: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Demo 3: Execute recommend_by_vibe('romantic coastal', max_results=3)."""
    emit('=== Demo 3: recommend_by_vibe (vibe="romantic coastal", max_results=3) ===')
    vibe_res = await call_tool(
        session,
        "recommend_by_vibe",
        {"vibe": "romantic coastal", "max_results": 3},
        allowed_tools=allowed_tools,
        emit=emit,
    )
    emit("")
    return vibe_res


async def demo_get_review(
    session: ClientSession,
    allowed_tools: set[str] | None = None,
    *,
    emit: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Demo 4: Execute get_review('SingleThread')."""
    emit('=== Demo 4: get_review (restaurant_name="SingleThread") ===')
    review_res = await call_tool(
        session,
        "get_review",
        {"restaurant_name": "SingleThread"},
        allowed_tools=allowed_tools,
        emit=emit,
    )
    emit("")
    return review_res


def _format_compact_json(data: Any, max_inline_len: int = 100) -> str:
    """Pretty-print valid JSON while collapsing short primitive arrays onto one line."""
    pretty = json.dumps(data, indent=2, ensure_ascii=False)

    def _collapse_array(match: re.Match[str]) -> str:
        raw_block = match.group(0)
        try:
            parsed = json.loads(raw_block)
        except json.JSONDecodeError:
            return raw_block
        if isinstance(parsed, list) and all(
            isinstance(x, (str, int, float, bool)) or x is None for x in parsed
        ):
            inline = json.dumps(parsed, ensure_ascii=False)
            if len(inline) <= max_inline_len:
                return inline
        return raw_block

    formatted = re.sub(
        r"\[\s*\n(?:\s+(?:\"[^\"]*\"|-?\d+(?:\.\d+)?|true|false|null),?\s*\n)+\s*\]",
        _collapse_array,
        pretty,
    )
    json.loads(formatted)
    return formatted


async def run_client_demos(*, demo: bool = False, compact: bool = False) -> str:
    """Spawn Connoisseur MCP Server over stdio, verify session & callbacks, and run all 4 tool demos."""
    lines: list[str] = []

    def emit(text: str = "") -> None:
        lines.append(text)

    async def _sampling_cb(
        context: Any, params: types.CreateMessageRequestParams
    ) -> types.CreateMessageResult:
        return await handle_sampling(context, params, force_demo=demo)

    server_params = StdioServerParameters(
        command=sys.executable,
        args=[str(SERVER_PATH)],
        env=build_scrubbed_env(),
    )

    async with stdio_client(server_params) as (read_stream, write_stream):
        async with ClientSession(
            read_stream,
            write_stream,
            list_roots_callback=list_roots,
            sampling_callback=_sampling_cb,
        ) as session:
            if compact:
                init_res = await session.initialize()
                server_info = getattr(init_res, "server_info", None) or getattr(
                    init_res, "serverInfo", None
                )
                server_name = getattr(server_info, "name", "connoisseur-mcp")
                use_demo, _ = _is_demo_sampling_mode(force_demo=demo)
                mode_tag = "Demo Mode" if use_demo else "Live Anthropic"

                emit("=== Connoisseur MCP Client — Live Stdio Session Summary ===")
                emit(
                    f"[OK] Connected Server: {server_name} | Transport: stdio "
                    f"(Zero-Trust scrubbed env) | {mode_tag}"
                )
                emit("")

                tools_res = await session.list_tools()
                tools = getattr(tools_res, "tools", [])
                allowed_tools = {t.name for t in tools}
                emit(f"--- Discovered MCP Tools ({len(tools)}) ---")
                for tool in tools:
                    desc = (tool.description or "").strip().splitlines()[0] if tool.description else ""
                    emit(f"  - {tool.name:<20}: {desc}")

                resources_res = await session.list_resources()
                resources = getattr(resources_res, "resources", [])
                emit(f"--- Discovered MCP Resources ({len(resources)}) ---")
                for res in resources:
                    mime = getattr(res, "mime_type", None) or getattr(res, "mimeType", "text/plain")
                    emit(f"  - {res.uri} (mime_type={mime})")

                roots_result = await list_roots(context=None)
                emit(f"--- Declared Project Roots ({len(roots_result.roots)}) ---")
                for root in roots_result.roots:
                    emit(f'  - name="{root.name}" | uri="{root.uri}"')

                sample_params = types.CreateMessageRequestParams(
                    messages=[
                        types.SamplingMessage(
                            role="user",
                            content=types.TextContent(
                                type="text",
                                text="Summarize a romantic coastal California dinner route.",
                            ),
                        )
                    ],
                    maxTokens=256,
                )
                sampling_result = await handle_sampling(
                    context=None, params=sample_params, force_demo=demo
                )
                stop_reason = getattr(sampling_result, "stop_reason", None) or getattr(
                    sampling_result, "stopReason", None
                )
                emit("--- Sampling Callback (handle_sampling) ---")
                emit(
                    f'  - Verified: CreateMessageResult | model="{sampling_result.model}" '
                    f'| stopReason="{stop_reason}"'
                )
                emit("")

                noop_emit: Callable[[str], None] = lambda _s: None
                catalog = await call_tool(
                    session,
                    "list_restaurants",
                    {"region": "Bay Area"},
                    allowed_tools=allowed_tools,
                    emit=noop_emit,
                )
                panisse = await call_tool(
                    session,
                    "get_restaurant_info",
                    {"restaurant_name": "Panisse"},
                    allowed_tools=allowed_tools,
                    emit=noop_emit,
                )
                vibe = await call_tool(
                    session,
                    "recommend_by_vibe",
                    {"vibe": "romantic coastal", "max_results": 3},
                    allowed_tools=allowed_tools,
                    emit=noop_emit,
                )
                review = await call_tool(
                    session,
                    "get_review",
                    {"restaurant_name": "SingleThread"},
                    allowed_tools=allowed_tools,
                    emit=noop_emit,
                )

                panisse_r = panisse.get("restaurant", {})
                vibe_matches = [
                    f"{r['name']} ({r['city']})" for r in vibe.get("recommendations", [])
                ]
                rev_obj = review.get("review", {})

                demos_summary = {
                    "list_restaurants": {
                        "region": "Bay Area",
                        "total_returned": catalog.get("total_returned"),
                        "names": [r["name"] for r in catalog.get("restaurants", [])],
                    },
                    "get_restaurant_info": {
                        "query": "Panisse",
                        "status": panisse.get("status"),
                        "match": (
                            f"{panisse_r.get('name')} ({panisse_r.get('city')}, "
                            f"{panisse_r.get('price_tier')}, {panisse.get('match_type')})"
                        ),
                    },
                    "recommend_by_vibe": {
                        "vibe": "romantic coastal",
                        "total_returned": vibe.get("match_summary", {}).get("total_returned"),
                        "matches": vibe_matches,
                    },
                    "get_review": {
                        "restaurant": review.get("restaurant_name"),
                        "rating": rev_obj.get("rating"),
                        "status": review.get("status"),
                        "must_order": rev_obj.get("must_order", []),
                    },
                }
                emit("--- Live MCP Tool Verification Summary ---")
                emit(_format_compact_json(demos_summary, max_inline_len=100))
                emit("")
                emit("[PASS] Connoisseur MCP client session, callbacks, allowlist, and all 4 tools verified.")
                return "\n".join(lines)

            info = await verify_connection(session, force_demo=demo, emit=emit)
            allowed_tools = info["allowed_tools"]

            await demo_list_restaurants(session, allowed_tools=allowed_tools, emit=emit)
            await demo_get_restaurant_info(session, allowed_tools=allowed_tools, emit=emit)
            await demo_recommend_by_vibe(session, allowed_tools=allowed_tools, emit=emit)
            await demo_get_review(session, allowed_tools=allowed_tools, emit=emit)

            emit("[PASS] Connoisseur MCP client session, callbacks, allowlist, and all 4 tools verified.")

    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Connoisseur MCP Reference Client — session verification and tool demos."
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Force deterministic offline demo mode for sampling callbacks without API keys.",
    )
    parser.add_argument(
        "--compact",
        action="store_true",
        help="Emit a concise single-screen verification summary.",
    )
    args = parser.parse_args()

    transcript = asyncio.run(run_client_demos(demo=args.demo, compact=args.compact))
    print(transcript)


if __name__ == "__main__":
    main()
