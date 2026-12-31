"""Connoisseur MCP Server Smoke Test — Live stdio health & contract verification CLI."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SERVER_PATH = PROJECT_ROOT / "server.py"

EXPECTED_TOOLS = frozenset(
    {
        "list_restaurants",
        "get_restaurant_info",
        "recommend_by_vibe",
        "get_review",
    }
)
EXPECTED_RESOURCE_URI = "resource://culinary-map/raw"

# Zero-Trust Least-Privilege Allowlist for child MCP server process (zero secrets forwarded)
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
    """Construct a least-privilege environment dict for spawning ``server.py`` over stdio."""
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


def extract_tool_json(result: Any) -> Any:
    """Extract JSON payload from an MCP CallToolResult across FastMCP/MCP SDK versions."""
    structured = getattr(result, "structured_content", None)
    if structured is None:
        structured = getattr(result, "structuredContent", None)
    if structured is not None:
        return structured

    content = getattr(result, "content", None) or []
    for item in content:
        text = getattr(item, "text", None)
        if isinstance(text, str) and text.strip():
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return {"raw_text": text}
    return {"raw_result": str(result)}


def extract_resource_text(result: Any) -> str:
    """Extract plain text content from an MCP ReadResourceResult."""
    contents = getattr(result, "contents", None) or []
    chunks: list[str] = []
    for item in contents:
        text = getattr(item, "text", None)
        if isinstance(text, str):
            chunks.append(text)
    return "\n".join(chunks)


async def run_smoke_test(*, compact: bool = False) -> str:
    """Execute end-to-end health & contract verification against ``server.py`` over stdio."""
    lines: list[str] = []

    def emit(text: str = "") -> None:
        lines.append(text)

    server_params = StdioServerParameters(
        command=sys.executable,
        args=[str(SERVER_PATH)],
        env=build_scrubbed_env(),
    )

    emit("=== Connoisseur MCP Server — Live Stdio Health & Smoke Test ===")
    emit(f"Server Script : {SERVER_PATH.name}")
    emit("Transport     : stdio (Zero-Trust scrubbed least-privilege env)")
    emit("")

    async with stdio_client(server_params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            init_res = await session.initialize()
            server_info = getattr(init_res, "server_info", None) or getattr(
                init_res, "serverInfo", None
            )
            server_name = getattr(server_info, "name", "connoisseur-mcp")
            emit(f"[OK] Connected & initialized MCP session (server: {server_name})")

            # 1. Verify all 4 registered tools
            tools_result = await session.list_tools()
            tools = getattr(tools_result, "tools", [])
            tool_names = {t.name for t in tools}
            missing_tools = EXPECTED_TOOLS - tool_names
            if missing_tools:
                raise RuntimeError(f"Missing expected MCP tools: {sorted(missing_tools)}")
            emit(f"[OK] Discovered {len(tools)} MCP tools: {', '.join(sorted(tool_names))}")

            # 2. Verify registered resource & read payload
            resources_result = await session.list_resources()
            resources = getattr(resources_result, "resources", [])
            resource_uris = {str(r.uri) for r in resources}
            if EXPECTED_RESOURCE_URI not in resource_uris:
                raise RuntimeError(f"Missing expected MCP resource: {EXPECTED_RESOURCE_URI}")

            res_payload = await session.read_resource(EXPECTED_RESOURCE_URI)
            raw_text = extract_resource_text(res_payload)
            if not raw_text.strip():
                raise RuntimeError("Culinary map resource returned empty content.")
            section_headers = re.findall(r"^===\s+([^=\r\n]+?)\s+===$", raw_text, flags=re.MULTILINE)
            emit(
                f"[OK] Read resource {EXPECTED_RESOURCE_URI} "
                f"({len(raw_text.encode('utf-8')):,} bytes, {len(section_headers)} indexed sections)"
            )

            # 3. Live tool call: list_restaurants
            list_res = await session.call_tool("list_restaurants", arguments={"region": "Bay Area"})
            list_data = extract_tool_json(list_res)
            if list_data.get("status") != "ok" or list_data.get("total_returned", 0) < 1:
                raise RuntimeError(f"list_restaurants check failed: {list_data}")
            emit(
                f"[OK] list_restaurants(region='Bay Area') -> "
                f"{list_data['total_returned']}/{list_data['total_catalog']} venues"
            )

            # 4. Live tool call: get_restaurant_info
            info_res = await session.call_tool(
                "get_restaurant_info", arguments={"restaurant_name": "SingleThread"}
            )
            info_data = extract_tool_json(info_res)
            if info_data.get("status") != "found" or info_data.get("restaurant", {}).get("name") != "SingleThread":
                raise RuntimeError(f"get_restaurant_info check failed: {info_data}")
            emit(
                f"[OK] get_restaurant_info('SingleThread') -> "
                f"{info_data['restaurant']['name']} ({info_data['restaurant']['city']})"
            )

            # 5. Live tool call: recommend_by_vibe
            vibe_res = await session.call_tool(
                "recommend_by_vibe", arguments={"vibe": "romantic coastal", "max_results": 3}
            )
            vibe_data = extract_tool_json(vibe_res)
            if vibe_data.get("status") != "ok" or len(vibe_data.get("recommendations", [])) < 1:
                raise RuntimeError(f"recommend_by_vibe check failed: {vibe_data}")
            top_matches = ", ".join(r["name"] for r in vibe_data["recommendations"])
            emit(f"[OK] recommend_by_vibe('romantic coastal', 3) -> {top_matches}")

            # 6. Live tool call: get_review
            review_res = await session.call_tool(
                "get_review", arguments={"restaurant_name": "Benu"}
            )
            review_data = extract_tool_json(review_res)
            if review_data.get("status") != "found" or review_data.get("restaurant_name") != "Benu":
                raise RuntimeError(f"get_review check failed: {review_data}")
            emit(
                f"[OK] get_review('Benu') -> rating {review_data['review'].get('rating')}/5.0"
            )

            if not compact:
                emit("")
                emit("--- Sample Structured Response (get_restaurant_info) ---")
                emit(json.dumps(info_data, indent=2, ensure_ascii=False))

            emit("")
            emit("[PASS] All 4 MCP tools and culinary resource verified over live stdio transport.")

    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run live stdio health and contract smoke tests against the Connoisseur MCP server."
    )
    parser.add_argument(
        "--compact",
        action="store_true",
        help="Suppress verbose JSON payloads and print concise pass/fail lines only.",
    )
    args = parser.parse_args()

    try:
        transcript = asyncio.run(run_smoke_test(compact=args.compact))
        print(transcript)
    except Exception as exc:  # noqa: BLE001
        print(f"[FAIL] Connoisseur MCP smoke test failed: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
