"""Connoisseur AI — Commercial Multi-Provider AI Restaurant Concierge & MCP Host."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sys
import uuid
from pathlib import Path
from typing import Any, AsyncGenerator

import gradio as gr
import httpx
from dotenv import load_dotenv
from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage

PROJECT_ROOT = Path(__file__).resolve().parent
SERVER_PATH = PROJECT_ROOT / "server.py"

# Load local .env into application process only (never forwarded to server.py subprocess)
load_dotenv(PROJECT_ROOT / ".env")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stderr,
    force=True,
)
logger = logging.getLogger("connoisseur.app")

# Zero-Trust Security Guardrails & Runtime Bounds
MAX_TOOL_ITERATIONS: int = 6
TOOL_CALL_TIMEOUT_SEC: float = 15.0
MAX_USER_PROMPT_CHARS: int = 2000
LLM_HTTP_TIMEOUT_SEC: float = 45.0

DEFAULT_ANTHROPIC_MODEL = "claude-3-5-haiku-latest"
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_OPENAI_MODEL = "gpt-4o-mini"
DEFAULT_WATSONX_URL = "https://us-south.ml.cloud.ibm.com"
DEFAULT_WATSONX_MODEL_ID = "ibm/granite-3-8b-instruct"

SUPPORTED_PROVIDERS = frozenset({"auto", "anthropic", "openai", "watsonx", "demo"})

QUICK_START_PROMPTS: tuple[str, str, str] = (
    "Romantic coastal dinner spots",
    "Tell me about SingleThread",
    "Show me the review for Benu",
)

SYSTEM_PROMPT = (
    "You are Connoisseur AI, a refined restaurant concierge powered by the Model Context Protocol (MCP). "
    "Use the connected MCP tools to browse the dining catalog, look up restaurant profiles, "
    "match venues to dining vibes and occasions, and retrieve curated critic and diner reviews. "
    "Always ground recommendations strictly in tool outputs, never fabricate venues or menu items, "
    "and present concise, warm, actionable hospitality guidance."
)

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

_PLACEHOLDER_PREFIXES = (
    "your-",
    "your_",
    "placeholder",
    "changeme",
    "sk-ant-placeholder",
    "sk-placeholder",
)


def _is_real_credential(value: str) -> bool:
    """Return True when a credential string is non-empty and not a template placeholder."""
    cleaned = value.strip()
    if not cleaned:
        return False
    return not cleaned.lower().startswith(_PLACEHOLDER_PREFIXES)


def build_scrubbed_env() -> dict[str, str]:
    """Build a least-privilege env dict for spawning ``server.py`` (zero API keys forwarded)."""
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


def create_mcp_client() -> Client:
    """Create a FastMCP stdio Client targeting ``server.py`` with Zero-Trust scrubbed env."""
    transport = StdioTransport(
        command=sys.executable,
        args=[str(SERVER_PATH)],
        env=build_scrubbed_env(),
    )
    return Client(transport)


def mcp_tool_to_openai_schema(tool: Any) -> dict[str, Any]:
    """Convert a runtime-discovered MCP Tool definition to an OpenAI-style function schema."""
    name = str(getattr(tool, "name", "")).strip()
    description = str(getattr(tool, "description", "") or "").strip()
    raw_schema = getattr(tool, "input_schema", None)
    if raw_schema is None:
        raw_schema = getattr(tool, "inputSchema", None)
    if not isinstance(raw_schema, dict):
        raw_schema = {"type": "object", "properties": {}}

    parameters: dict[str, Any] = {
        "type": raw_schema.get("type", "object"),
        "properties": raw_schema.get("properties", {}),
    }
    if "required" in raw_schema:
        parameters["required"] = list(raw_schema["required"])

    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": parameters,
        },
    }


def openai_tools_to_anthropic_tools(openai_tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert OpenAI-style function tool schemas to native Anthropic tool definitions."""
    anthropic_tools: list[dict[str, Any]] = []
    for item in openai_tools:
        fn = item.get("function", {}) if isinstance(item, dict) else {}
        name = str(fn.get("name", "")).strip()
        if not name:
            continue
        params = fn.get("parameters")
        if not isinstance(params, dict):
            params = {"type": "object", "properties": {}}
        anthropic_tools.append(
            {
                "name": name,
                "description": str(fn.get("description", "") or "").strip(),
                "input_schema": params,
            }
        )
    return anthropic_tools


async def discover_mcp_tools(mcp_client: Client) -> tuple[list[dict[str, Any]], set[str]]:
    """Discover tools from the live MCP server at runtime (zero hardcoded tool schemas)."""
    tools = await mcp_client.list_tools()
    openai_tools = [mcp_tool_to_openai_schema(t) for t in tools]
    allowed_tools = {
        schema["function"]["name"] for schema in openai_tools if schema["function"]["name"]
    }
    return openai_tools, allowed_tools


def get_watsonx_project_id() -> str:
    """Resolve IBM watsonx.ai project ID (WATSONX_AI_PROJECT_ID primary, WATSONX_PROJECT_ID fallback)."""
    primary = os.environ.get("WATSONX_AI_PROJECT_ID", "").strip()
    if primary:
        return primary
    return os.environ.get("WATSONX_PROJECT_ID", "").strip()


def has_anthropic_credentials() -> bool:
    """Return True if a non-placeholder Anthropic API key is configured."""
    return _is_real_credential(os.environ.get("ANTHROPIC_API_KEY", ""))


def has_openai_credentials() -> bool:
    """Return True if an OpenAI-compatible API key or custom local base URL is configured."""
    api_key = os.environ.get("OPENAI_API_KEY", "")
    if _is_real_credential(api_key):
        return True
    base_url = os.environ.get("OPENAI_BASE_URL", "").strip()
    # Allow keyless local OpenAI-compatible gateways (e.g., Ollama / vLLM) when explicitly configured
    if base_url and "api.openai.com" not in base_url.lower():
        return True
    return False


def has_watsonx_credentials() -> bool:
    """Return True if IBM watsonx.ai API key and project ID are configured."""
    return _is_real_credential(os.environ.get("WATSONX_APIKEY", "")) and _is_real_credential(
        get_watsonx_project_id()
    )


def resolve_llm_provider() -> tuple[str, str]:
    """Resolve the active LLM provider (`anthropic` | `openai` | `watsonx` | `demo`) and reason."""
    mock_flag = os.environ.get("MOCK_LLM", "").strip().lower()
    if mock_flag in {"1", "true", "yes", "on"}:
        return "demo", "MOCK_LLM enabled"

    requested = os.environ.get("LLM_PROVIDER", "auto").strip().lower() or "auto"
    if requested not in SUPPORTED_PROVIDERS:
        return "demo", f"unsupported LLM_PROVIDER '{requested}'; falling back to demo mode"

    if requested == "demo":
        return "demo", "LLM_PROVIDER=demo"

    if requested == "anthropic":
        if has_anthropic_credentials():
            return "anthropic", "LLM_PROVIDER=anthropic"
        return "demo", "ANTHROPIC_API_KEY not configured; falling back to demo mode"

    if requested == "openai":
        if has_openai_credentials():
            return "openai", "LLM_PROVIDER=openai"
        return "demo", "OPENAI_API_KEY not configured; falling back to demo mode"

    if requested == "watsonx":
        if has_watsonx_credentials():
            return "watsonx", "LLM_PROVIDER=watsonx"
        return "demo", "WATSONX_APIKEY or project ID not configured; falling back to demo mode"

    # requested == "auto"
    if has_anthropic_credentials():
        return "anthropic", "auto-detected ANTHROPIC_API_KEY"
    if has_openai_credentials():
        return "openai", "auto-detected OPENAI_API_KEY / OPENAI_BASE_URL"
    if has_watsonx_credentials():
        return "watsonx", "auto-detected IBM watsonx.ai credentials"
    return "demo", "no external LLM credentials configured"


def get_provider_badge(provider: str | None = None) -> str:
    """Return a user-facing commercial badge describing the active LLM provider and model."""
    active = provider or resolve_llm_provider()[0]
    if active == "anthropic":
        model = (
            os.environ.get("ANTHROPIC_MODEL", DEFAULT_ANTHROPIC_MODEL).strip()
            or DEFAULT_ANTHROPIC_MODEL
        )
        return f"Anthropic Claude ({model})"
    if active == "openai":
        model = os.environ.get("OPENAI_MODEL", DEFAULT_OPENAI_MODEL).strip() or DEFAULT_OPENAI_MODEL
        base_url = os.environ.get("OPENAI_BASE_URL", "").strip()
        if base_url and "generativelanguage.googleapis.com" in base_url.lower():
            return f"Google Gemini via OpenAI API ({model})"
        if base_url and "api.openai.com" not in base_url.lower():
            return f"OpenAI-Compatible ({model})"
        return f"OpenAI ({model})"
    if active == "watsonx":
        model = (
            os.environ.get("WATSONX_MODEL_ID", DEFAULT_WATSONX_MODEL_ID).strip()
            or DEFAULT_WATSONX_MODEL_ID
        )
        return f"IBM watsonx.ai ({model})"
    return "Instant Demo Concierge (Offline ReAct)"


def resolve_server_binding() -> tuple[str, int]:
    """Resolve bind host and port (Cloud Run ``PORT`` -> ``GRADIO_SERVER_PORT`` -> ``7860``)."""
    host = os.environ.get("GRADIO_SERVER_NAME", "127.0.0.1").strip() or "127.0.0.1"
    raw_port = (
        os.environ.get("PORT", "").strip()
        or os.environ.get("GRADIO_SERVER_PORT", "").strip()
        or "7860"
    )
    try:
        port = int(raw_port)
    except ValueError:
        port = 7860
    return host, port


def _extract_ai_text(ai_msg: BaseMessage) -> str:
    """Safely extract readable text from an AIMessage (str or content-block list)."""
    content = ai_msg.content
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "\n".join(parts).strip()
    return str(content).strip()


class AnthropicConciergeAdapter:
    """Native Anthropic AsyncAnthropic tool-use adapter returning LangChain AIMessage objects."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str = DEFAULT_ANTHROPIC_MODEL,
        max_tokens: int = 1024,
        temperature: float = 0.2,
        bound_tools: list[dict[str, Any]] | None = None,
        client: Any | None = None,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.max_tokens = max_tokens
        self.temperature = temperature
        self._bound_tools: list[dict[str, Any]] = list(bound_tools or [])
        self._client = client

    def bind_tools(self, tools: list[dict[str, Any]]) -> AnthropicConciergeAdapter:
        """Bind runtime-discovered OpenAI-format MCP tool schemas."""
        return AnthropicConciergeAdapter(
            api_key=self.api_key,
            model=self.model,
            max_tokens=self.max_tokens,
            temperature=self.temperature,
            bound_tools=tools,
            client=self._client,
        )

    def _get_client(self) -> Any:
        if self._client is None:
            import anthropic

            self._client = anthropic.AsyncAnthropic(api_key=self.api_key)
        return self._client

    @staticmethod
    def _convert_messages(messages: list[BaseMessage]) -> tuple[str, list[dict[str, Any]]]:
        """Translate LangChain messages into Anthropic ``system`` prompt and ``messages`` payload."""
        system_parts: list[str] = []
        converted: list[dict[str, Any]] = []
        idx = 0

        while idx < len(messages):
            msg = messages[idx]
            if isinstance(msg, SystemMessage):
                text = str(msg.content).strip()
                if text:
                    system_parts.append(text)
                idx += 1
                continue

            if isinstance(msg, HumanMessage):
                converted.append({"role": "user", "content": str(msg.content)})
                idx += 1
                continue

            if isinstance(msg, AIMessage):
                tool_calls = getattr(msg, "tool_calls", None) or []
                if tool_calls:
                    blocks: list[dict[str, Any]] = []
                    text = _extract_ai_text(msg)
                    if text:
                        blocks.append({"type": "text", "text": text})
                    for tc in tool_calls:
                        blocks.append(
                            {
                                "type": "tool_use",
                                "id": str(tc.get("id") or f"toolu_{uuid.uuid4().hex[:10]}"),
                                "name": str(tc.get("name", "")),
                                "input": tc.get("args", {}) if isinstance(tc.get("args"), dict) else {},
                            }
                        )
                    converted.append({"role": "assistant", "content": blocks})
                else:
                    converted.append({"role": "assistant", "content": _extract_ai_text(msg)})
                idx += 1
                continue

            if isinstance(msg, ToolMessage):
                tool_blocks: list[dict[str, Any]] = []
                while idx < len(messages) and isinstance(messages[idx], ToolMessage):
                    tm = messages[idx]
                    tool_blocks.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": str(getattr(tm, "tool_call_id", "")),
                            "content": str(tm.content),
                        }
                    )
                    idx += 1
                converted.append({"role": "user", "content": tool_blocks})
                continue

            idx += 1

        return "\n\n".join(system_parts), converted

    async def ainvoke(self, messages: list[BaseMessage]) -> AIMessage:
        """Invoke Anthropic Messages API with MCP tool definitions and return an AIMessage."""
        system_prompt, anthropic_messages = self._convert_messages(messages)
        anthropic_tools = openai_tools_to_anthropic_tools(self._bound_tools)

        kwargs: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
            "messages": anthropic_messages,
        }
        if system_prompt:
            kwargs["system"] = system_prompt
        if anthropic_tools:
            kwargs["tools"] = anthropic_tools

        response = await self._get_client().messages.create(**kwargs)
        text_parts: list[str] = []
        tool_calls: list[dict[str, Any]] = []

        for block in getattr(response, "content", []) or []:
            block_type = getattr(block, "type", None) or (
                block.get("type") if isinstance(block, dict) else None
            )
            if block_type == "text":
                text_val = getattr(block, "text", None) if not isinstance(block, dict) else block.get("text")
                if isinstance(text_val, str) and text_val:
                    text_parts.append(text_val)
            elif block_type == "tool_use":
                if isinstance(block, dict):
                    tc_name = str(block.get("name", ""))
                    tc_input = block.get("input", {})
                    tc_id = str(block.get("id") or f"toolu_{uuid.uuid4().hex[:10]}")
                else:
                    tc_name = str(getattr(block, "name", ""))
                    tc_input = getattr(block, "input", {})
                    tc_id = str(getattr(block, "id", None) or f"toolu_{uuid.uuid4().hex[:10]}")
                tool_calls.append(
                    {
                        "name": tc_name,
                        "args": tc_input if isinstance(tc_input, dict) else {},
                        "id": tc_id,
                    }
                )

        return AIMessage(content="\n".join(text_parts).strip(), tool_calls=tool_calls)


class OpenAICompatibleConciergeAdapter:
    """Async OpenAI-compatible tool-use adapter over httpx (OpenAI, Gemini, Ollama, vLLM)."""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = DEFAULT_OPENAI_BASE_URL,
        model: str = DEFAULT_OPENAI_MODEL,
        max_tokens: int = 1024,
        temperature: float = 0.2,
        bound_tools: list[dict[str, Any]] | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.max_tokens = max_tokens
        self.temperature = temperature
        self._bound_tools: list[dict[str, Any]] = list(bound_tools or [])
        self._http_client = http_client

    def bind_tools(self, tools: list[dict[str, Any]]) -> OpenAICompatibleConciergeAdapter:
        """Bind runtime-discovered OpenAI-format MCP tool schemas."""
        return OpenAICompatibleConciergeAdapter(
            api_key=self.api_key,
            base_url=self.base_url,
            model=self.model,
            max_tokens=self.max_tokens,
            temperature=self.temperature,
            bound_tools=tools,
            http_client=self._http_client,
        )

    @staticmethod
    def _convert_messages(messages: list[BaseMessage]) -> list[dict[str, Any]]:
        """Translate LangChain messages into OpenAI Chat Completions message objects."""
        oai_messages: list[dict[str, Any]] = []
        for msg in messages:
            if isinstance(msg, SystemMessage):
                oai_messages.append({"role": "system", "content": str(msg.content)})
            elif isinstance(msg, HumanMessage):
                oai_messages.append({"role": "user", "content": str(msg.content)})
            elif isinstance(msg, AIMessage):
                tool_calls = getattr(msg, "tool_calls", None) or []
                if tool_calls:
                    oai_tool_calls = [
                        {
                            "id": str(tc.get("id") or f"call_{uuid.uuid4().hex[:10]}"),
                            "type": "function",
                            "function": {
                                "name": str(tc.get("name", "")),
                                "arguments": json.dumps(
                                    tc.get("args", {}) if isinstance(tc.get("args"), dict) else {},
                                    ensure_ascii=False,
                                ),
                            },
                        }
                        for tc in tool_calls
                    ]
                    entry: dict[str, Any] = {
                        "role": "assistant",
                        "content": _extract_ai_text(msg) or None,
                        "tool_calls": oai_tool_calls,
                    }
                    oai_messages.append(entry)
                else:
                    oai_messages.append({"role": "assistant", "content": _extract_ai_text(msg)})
            elif isinstance(msg, ToolMessage):
                oai_messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": str(getattr(msg, "tool_call_id", "")),
                        "content": str(msg.content),
                    }
                )
        return oai_messages

    async def ainvoke(self, messages: list[BaseMessage]) -> AIMessage:
        """Invoke an OpenAI-compatible ``/chat/completions`` endpoint and return an AIMessage."""
        endpoint = f"{self.base_url}/chat/completions"
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        payload: dict[str, Any] = {
            "model": self.model,
            "messages": self._convert_messages(messages),
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
        }
        if self._bound_tools:
            payload["tools"] = self._bound_tools
            payload["tool_choice"] = "auto"

        if self._http_client is not None:
            response = await self._http_client.post(endpoint, headers=headers, json=payload)
            response.raise_for_status()
            data = response.json()
        else:
            async with httpx.AsyncClient(timeout=LLM_HTTP_TIMEOUT_SEC) as client:
                response = await client.post(endpoint, headers=headers, json=payload)
                response.raise_for_status()
                data = response.json()

        choices = data.get("choices") or []
        if not choices:
            return AIMessage(content="", tool_calls=[])

        message = choices[0].get("message") or {}
        content = message.get("content") or ""
        if isinstance(content, list):
            content = "\n".join(
                str(b.get("text", "")) if isinstance(b, dict) else str(b) for b in content
            ).strip()

        parsed_tool_calls: list[dict[str, Any]] = []
        for tc in message.get("tool_calls") or []:
            fn = tc.get("function") or {}
            raw_args = fn.get("arguments", "{}")
            if isinstance(raw_args, dict):
                parsed_args = raw_args
            elif isinstance(raw_args, str) and raw_args.strip():
                try:
                    loaded = json.loads(raw_args)
                    parsed_args = loaded if isinstance(loaded, dict) else {}
                except json.JSONDecodeError:
                    parsed_args = {}
            else:
                parsed_args = {}

            parsed_tool_calls.append(
                {
                    "name": str(fn.get("name", "")).strip(),
                    "args": parsed_args,
                    "id": str(tc.get("id") or f"call_{uuid.uuid4().hex[:10]}"),
                }
            )

        return AIMessage(content=str(content).strip(), tool_calls=parsed_tool_calls)


def _extract_candidate_restaurant_name(prompt: str) -> str:
    """Extract a clean restaurant name target from natural-language prompts."""
    cleaned = prompt.strip()
    patterns = [
        r"(?:review|reviews|critic|rating|insights?)\s+(?:for|of|about|on)\s+([A-Za-z0-9/'\-\s]+)",
        r"(?:tell me about|info(?:rmation)? (?:on|about|for)|details (?:on|about|for)|about|profile for)\s+([A-Za-z0-9/'\-\s]+)",
        r"(?:what is|who is|describe)\s+([A-Za-z0-9/'\-\s]+)",
    ]
    for pat in patterns:
        match = re.search(pat, cleaned, flags=re.IGNORECASE)
        if match:
            candidate = match.group(1).strip(" ?!.,;:\"'")
            if candidate:
                return candidate
    return cleaned.strip(" ?!.,;:\"'")


def _extract_vibe_query(prompt: str) -> str:
    """Extract concise vibe keywords from a recommendation request."""
    cleaned = prompt.strip(" ?!.,")
    stripped = re.sub(
        r"^(?:can you\s+|please\s+)?(?:recommend|find|suggest|show me|give me|looking for|i want)\s+",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    stripped = re.sub(
        r"\b(?:restaurants?|spots?|places?|dinner|dining|in california|california)\b",
        " ",
        stripped,
        flags=re.IGNORECASE,
    )
    normalized = re.sub(r"\s+", " ", stripped).strip(" ?!.,")
    return normalized if normalized else cleaned


def _extract_catalog_filters(prompt: str) -> dict[str, str]:
    """Extract optional region and cuisine filters for catalog browsing requests."""
    lowered = prompt.lower()
    region = ""
    cuisine = ""

    region_match = re.search(
        r"\b(?:in|around|near)\s+(bay area|san francisco|napa|sonoma|east bay|berkeley|big sur|carmel|los angeles|venice|sacramento|santa barbara|central coast|socal)\b",
        lowered,
    )
    if region_match:
        region = region_match.group(1).title()

    cuisine_match = re.search(
        r"\b(kaiseki|farm-to-table|bistro|mexican|japanese|italian|seafood|asian|coastal|tasting)\b",
        lowered,
    )
    if cuisine_match:
        cuisine = cuisine_match.group(1)

    return {"region": region, "cuisine": cuisine}


def _format_concierge_response(tool_name: str, payload: dict[str, Any]) -> str:
    """Synthesize a polished hospitality concierge Markdown response from live MCP JSON data."""
    status = payload.get("status")
    if status in {"error", "blocked"}:
        return f"I could not complete that lookup: {payload.get('error', 'Unknown error.')}"

    if status == "not_found":
        avail = payload.get("available_restaurants") or payload.get("available_reviews") or []
        sample = ", ".join(avail[:6])
        msg = payload.get("message", "No matching restaurant was found.")
        return (
            f"{msg}\n\n"
            f"**Featured venues in our dining catalog include:** {sample}"
            + (" (and more)." if len(avail) > 6 else ".")
        )

    if tool_name == "list_restaurants":
        venues = payload.get("restaurants", [])
        if not venues:
            regions = ", ".join(payload.get("available_regions", []))
            return (
                f"{payload.get('message', 'No venues matched your filters.')}\n\n"
                f"**Available Regions:** {regions}"
            )
        filters = payload.get("filters", {})
        filter_bits = []
        if filters.get("region"):
            filter_bits.append(f"Region: {filters['region']}")
        if filters.get("cuisine"):
            filter_bits.append(f"Cuisine: {filters['cuisine']}")
        filter_str = f" ({' | '.join(filter_bits)})" if filter_bits else ""
        lines = [
            f"### Curated Dining Catalog{filter_str}",
            f"*Showing {payload.get('total_returned', len(venues))} of {payload.get('total_catalog', len(venues))} venues*\n",
        ]
        for venue in venues:
            lines.append(
                f"- **{venue.get('name')}** ({venue.get('city')}, {venue.get('region')}) — "
                f"{venue.get('cuisine')} | {venue.get('price_tier')} | *{venue.get('hours')}*"
            )
        return "\n".join(lines)

    if tool_name == "get_restaurant_info" and isinstance(payload.get("restaurant"), dict):
        r = payload["restaurant"]
        vibes = ", ".join(r.get("vibes", []))
        dishes = "\n".join(f"- {d}" for d in r.get("signature_dishes", []))
        return (
            f"### {r.get('name')} — {r.get('city')}, {r.get('region')}\n"
            f"**Cuisine:** {r.get('cuisine')} | **Price Tier:** {r.get('price_tier')} | **Hours:** {r.get('hours')}\n\n"
            f"{r.get('description')}\n\n"
            f"**Atmosphere & Vibes:** {vibes}\n\n"
            f"**Signature Dishes:**\n{dishes}"
        )

    if tool_name == "recommend_by_vibe":
        recs = payload.get("recommendations", [])
        if not recs:
            return payload.get("message", "No restaurants matched that vibe.")
        summary = payload.get("match_summary", {})
        header = (
            f'### Top Recommendations for "{payload.get("vibe_query", "")}"\n'
            f"*Matched {summary.get('total_returned', len(recs))} venue(s) "
            f"(Pass 1 structured: {summary.get('pass_1_structured', 0)}, "
            f"Pass 2 narrative: {summary.get('pass_2_raw_text', 0)})*\n"
        )
        blocks: list[str] = [header]
        for idx, rec in enumerate(recs, start=1):
            dishes = ", ".join(rec.get("signature_dishes", [])[:2])
            blocks.append(
                f"{idx}. **{rec.get('name')}** ({rec.get('city')}, {rec.get('region')} — "
                f"{rec.get('cuisine')}, {rec.get('price_tier')})\n"
                f"   - *Why it fits:* {rec.get('narrative_excerpt')}\n"
                f"   - *Signature picks:* {dishes}\n"
                f"   - *Hours:* {rec.get('hours')}"
            )
        return "\n\n".join(blocks)

    if tool_name == "get_review" and isinstance(payload.get("review"), dict):
        rev = payload["review"]
        must_order = ", ".join(rev.get("must_order", []))
        best_for = ", ".join(rev.get("best_for", []))
        highlights = "\n".join(f'- "{h}"' for h in rev.get("diner_highlights", []))
        return (
            f"### Critic & Diner Review: {rev.get('restaurant_name')} ({rev.get('rating')}/5.0)\n"
            f"**Critic Summary:** {rev.get('critic_summary')}\n\n"
            f"**Atmosphere:** {rev.get('atmosphere_notes')}\n\n"
            f"**Must-Order Dishes:** {must_order}\n"
            f"**Best For:** {best_for}\n\n"
            f"**Concierge Insider Note:** {rev.get('augmented_insights')}\n\n"
            f"**Diner Highlights:**\n{highlights}"
        )

    return f"Here is the dining catalog data retrieved:\n```json\n{json.dumps(payload, indent=2)}\n```"


class DemoConciergeModel:
    """Deterministic offline ReAct concierge implementing ``.bind_tools()`` and ``.ainvoke()``."""

    def __init__(self, bound_tools: list[dict[str, Any]] | None = None) -> None:
        self._bound_tools: list[dict[str, Any]] = list(bound_tools or [])
        self._tool_names: set[str] = {
            t["function"]["name"]
            for t in self._bound_tools
            if isinstance(t, dict)
            and isinstance(t.get("function"), dict)
            and t["function"].get("name")
        }

    def bind_tools(self, tools: list[dict[str, Any]]) -> DemoConciergeModel:
        """Bind runtime-discovered OpenAI-format tool definitions."""
        return DemoConciergeModel(bound_tools=tools)

    async def ainvoke(self, messages: list[BaseMessage]) -> AIMessage:
        """Execute Turn 1 (emit tool_calls) or Turn 2 (synthesize reply from ToolMessage)."""
        last_human_idx = -1
        for idx, msg in enumerate(messages):
            if isinstance(msg, HumanMessage):
                last_human_idx = idx

        trailing = messages[last_human_idx + 1 :] if last_human_idx >= 0 else messages
        tool_messages = [m for m in trailing if isinstance(m, ToolMessage)]

        if tool_messages:
            latest_tool_msg = tool_messages[-1]
            tool_name = str(getattr(latest_tool_msg, "name", "") or "")
            raw_content = str(latest_tool_msg.content)
            try:
                payload = json.loads(raw_content)
                if not isinstance(payload, dict):
                    payload = {"result": payload}
            except json.JSONDecodeError:
                payload = {"status": "error", "error": raw_content}

            reply = _format_concierge_response(tool_name, payload)
            return AIMessage(content=reply, tool_calls=[])

        prompt = str(messages[last_human_idx].content) if last_human_idx >= 0 else ""
        lowered = prompt.lower()

        if any(kw in lowered for kw in ("review", "critic", "rating", "diner", "must order", "insights")):
            target_tool = "get_review"
            target_args: dict[str, Any] = {
                "restaurant_name": _extract_candidate_restaurant_name(prompt)
            }
        elif any(
            kw in lowered
            for kw in ("list all", "list restaurants", "browse", "catalog", "all restaurants", "what restaurants")
        ):
            target_tool = "list_restaurants"
            target_args = _extract_catalog_filters(prompt)
        elif any(
            kw in lowered
            for kw in (
                "vibe",
                "recommend",
                "romantic",
                "coastal",
                "dinner",
                "spots",
                "places",
                "sunset",
                "late-night",
                "zen",
                "theatrical",
                "patio",
                "date",
                "bohemian",
                "industrial",
            )
        ):
            target_tool = "recommend_by_vibe"
            target_args = {"vibe": _extract_vibe_query(prompt), "max_results": 3}
        else:
            target_tool = "get_restaurant_info"
            target_args = {"restaurant_name": _extract_candidate_restaurant_name(prompt)}

        if self._tool_names and target_tool not in self._tool_names:
            return AIMessage(
                content="The requested concierge tool is not currently available from the MCP server.",
                tool_calls=[],
            )

        call_id = f"call_demo_{uuid.uuid4().hex[:10]}"
        return AIMessage(
            content="",
            tool_calls=[
                {
                    "name": target_tool,
                    "args": target_args,
                    "id": call_id,
                }
            ],
        )


def build_llm(openai_tools: list[dict[str, Any]]) -> tuple[Any, str]:
    """Instantiate and bind the selected multi-provider LLM router backend."""
    provider, reason = resolve_llm_provider()
    badge = get_provider_badge(provider)

    if provider == "anthropic":
        api_key = os.environ["ANTHROPIC_API_KEY"].strip()
        model = (
            os.environ.get("ANTHROPIC_MODEL", DEFAULT_ANTHROPIC_MODEL).strip()
            or DEFAULT_ANTHROPIC_MODEL
        )
        adapter = AnthropicConciergeAdapter(api_key=api_key, model=model)
        return adapter.bind_tools(openai_tools), badge

    if provider == "openai":
        api_key = os.environ.get("OPENAI_API_KEY", "").strip()
        base_url = (
            os.environ.get("OPENAI_BASE_URL", DEFAULT_OPENAI_BASE_URL).strip()
            or DEFAULT_OPENAI_BASE_URL
        )
        model = os.environ.get("OPENAI_MODEL", DEFAULT_OPENAI_MODEL).strip() or DEFAULT_OPENAI_MODEL
        adapter = OpenAICompatibleConciergeAdapter(
            api_key=api_key,
            base_url=base_url,
            model=model,
        )
        return adapter.bind_tools(openai_tools), badge

    if provider == "watsonx":
        from langchain_ibm import ChatWatsonx

        model_id = (
            os.environ.get("WATSONX_MODEL_ID", DEFAULT_WATSONX_MODEL_ID).strip()
            or DEFAULT_WATSONX_MODEL_ID
        )
        url = os.environ.get("WATSONX_URL", DEFAULT_WATSONX_URL).strip() or DEFAULT_WATSONX_URL
        project_id = get_watsonx_project_id()
        apikey = os.environ["WATSONX_APIKEY"].strip()

        chat_model = ChatWatsonx(
            model_id=model_id,
            url=url,
            project_id=project_id,
            apikey=apikey,
            params={"temperature": 0.2, "max_tokens": 800},
        )
        return chat_model.bind_tools(openai_tools), badge

    logger.info("Using DemoConciergeModel (%s).", reason)
    return DemoConciergeModel().bind_tools(openai_tools), badge


def _serialize_call_tool_result(result: Any) -> str:
    """Convert a FastMCP CallToolResult into a clean JSON string for ToolMessage."""
    structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict):
        return json.dumps(structured, ensure_ascii=False)

    data = getattr(result, "data", None)
    if isinstance(data, (dict, list)):
        return json.dumps(data, ensure_ascii=False)

    content = getattr(result, "content", None) or []
    for item in content:
        text = getattr(item, "text", None)
        if isinstance(text, str) and text.strip():
            return text

    return json.dumps({"raw_result": str(result)}, ensure_ascii=False)


def _history_to_langchain_messages(chat_history: list[dict[str, Any]] | None) -> list[BaseMessage]:
    """Convert Gradio Chatbot message history dicts into LangChain HumanMessage/AIMessage list."""
    lc_messages: list[BaseMessage] = []
    if not chat_history:
        return lc_messages

    for entry in chat_history[-10:]:
        if not isinstance(entry, dict):
            continue
        role = entry.get("role")
        raw_content = entry.get("content", "")
        if isinstance(raw_content, list):
            text = " ".join(
                str(b.get("text", "")) if isinstance(b, dict) else str(b) for b in raw_content
            ).strip()
        else:
            text = str(raw_content).strip()

        if not text or text == "Thinking...":
            continue
        if role == "user":
            lc_messages.append(HumanMessage(content=text))
        elif role == "assistant":
            lc_messages.append(AIMessage(content=text))
    return lc_messages


async def _execute_react_loop(
    cleaned_prompt: str,
    chat_history: list[dict[str, Any]] | None,
    mcp_client: Client,
    *,
    llm: Any | None = None,
    max_iterations: int = MAX_TOOL_ITERATIONS,
    tool_timeout_sec: float = TOOL_CALL_TIMEOUT_SEC,
) -> str:
    """Core bounded ReAct execution loop against a connected FastMCP client."""
    openai_tools, allowed_tools = await discover_mcp_tools(mcp_client)

    if llm is None:
        bound_llm, _ = build_llm(openai_tools)
    else:
        bound_llm = llm.bind_tools(openai_tools) if hasattr(llm, "bind_tools") else llm

    # Zero-Trust Prompt Isolation: tool outputs are strictly confined to ToolMessage turns
    messages: list[BaseMessage] = [
        SystemMessage(content=SYSTEM_PROMPT),
        *_history_to_langchain_messages(chat_history),
        HumanMessage(content=cleaned_prompt),
    ]

    for iteration in range(max_iterations):
        ai_msg = await bound_llm.ainvoke(messages)
        messages.append(ai_msg)

        tool_calls = getattr(ai_msg, "tool_calls", None) or []
        if not tool_calls:
            final_text = _extract_ai_text(ai_msg)
            return (
                final_text
                or "I was unable to generate a response. Please try rephrasing your dining question."
            )

        for tc_idx, tc in enumerate(tool_calls):
            tool_name = str(tc.get("name", "")).strip()
            tool_args = tc.get("args", {})
            if not isinstance(tool_args, dict):
                tool_args = {}
            call_id = str(tc.get("id") or f"call_{iteration}_{tc_idx}")

            # Zero-Trust Dynamic Tool Allowlist Gate
            if tool_name not in allowed_tools:
                logger.warning("Allowlist blocked unauthorized tool call: %s", tool_name)
                blocked_payload = json.dumps(
                    {
                        "status": "blocked",
                        "error": f"Tool '{tool_name}' is not permitted by the runtime MCP tool allowlist.",
                    }
                )
                messages.append(
                    ToolMessage(content=blocked_payload, tool_call_id=call_id, name=tool_name)
                )
                continue

            try:
                tool_result = await asyncio.wait_for(
                    mcp_client.call_tool(tool_name, tool_args, raise_on_error=False),
                    timeout=tool_timeout_sec,
                )
                serialized = _serialize_call_tool_result(tool_result)
            except asyncio.TimeoutError:
                logger.error("MCP tool '%s' timed out after %.1fs", tool_name, tool_timeout_sec)
                serialized = json.dumps(
                    {
                        "status": "error",
                        "error": f"Tool '{tool_name}' timed out after {tool_timeout_sec:.0f}s.",
                    }
                )
            except Exception as exc:  # noqa: BLE001
                logger.error("MCP tool '%s' execution failed: %s", tool_name, exc)
                serialized = json.dumps(
                    {
                        "status": "error",
                        "error": f"Tool '{tool_name}' could not be completed.",
                    }
                )

            messages.append(
                ToolMessage(content=serialized, tool_call_id=call_id, name=tool_name)
            )

    return (
        f"Reached the maximum tool-call safety limit ({max_iterations} iterations). "
        "Please try a more specific restaurant or dining question."
    )


async def chat_with_agent(
    user_prompt: str,
    chat_history: list[dict[str, Any]] | None = None,
    *,
    llm: Any | None = None,
    mcp_client: Client | None = None,
    max_iterations: int = MAX_TOOL_ITERATIONS,
    tool_timeout_sec: float = TOOL_CALL_TIMEOUT_SEC,
) -> str:
    """Run the bounded ReAct concierge with Zero-Trust guardrails and sanitized error boundary."""
    if not isinstance(user_prompt, str) or not user_prompt.strip():
        return "Please enter a restaurant, cuisine, vibe, or review question."

    cleaned_prompt = user_prompt.strip()
    if len(cleaned_prompt) > MAX_USER_PROMPT_CHARS:
        return (
            f"Your message exceeds the maximum allowed length of {MAX_USER_PROMPT_CHARS} characters. "
            "Please shorten your prompt and try again."
        )

    try:
        if mcp_client is not None:
            return await _execute_react_loop(
                cleaned_prompt,
                chat_history,
                mcp_client,
                llm=llm,
                max_iterations=max_iterations,
                tool_timeout_sec=tool_timeout_sec,
            )

        async with create_mcp_client() as live_client:
            return await _execute_react_loop(
                cleaned_prompt,
                chat_history,
                live_client,
                llm=llm,
                max_iterations=max_iterations,
                tool_timeout_sec=tool_timeout_sec,
            )
    except Exception as exc:  # noqa: BLE001
        logger.error("Sanitized agent error: %s", exc)
        return (
            "Sorry, Connoisseur AI encountered an internal issue while consulting the dining "
            "catalog. Please try again."
        )


run_react_agent = chat_with_agent


async def handle_chat(
    user_message: str,
    history: list[dict[str, Any]] | None,
) -> AsyncGenerator[tuple[str, list[dict[str, Any]]], None]:
    """Gradio async generator handler: immediately yields 'Thinking...', then final ReAct reply."""
    current_history = list(history or [])
    cleaned = (user_message or "").strip()
    if not cleaned:
        yield "", current_history
        return

    thinking_history = current_history + [
        {"role": "user", "content": cleaned},
        {"role": "assistant", "content": "Thinking..."},
    ]
    yield "", thinking_history

    reply = await chat_with_agent(cleaned, current_history)
    final_history = current_history + [
        {"role": "user", "content": cleaned},
        {"role": "assistant", "content": reply},
    ]
    yield "", final_history


chat_handler = handle_chat


async def build_demo_exchange(
    prompt: str = QUICK_START_PROMPTS[0],
) -> list[dict[str, Any]]:
    """Execute a live MCP-backed ReAct turn so the UI can launch with a preloaded conversation."""
    reply = await chat_with_agent(prompt, [])
    return [
        {"role": "user", "content": prompt},
        {"role": "assistant", "content": reply},
    ]


def _discover_startup_metadata() -> tuple[str, list[str]]:
    """Discover active LLM provider badge and live MCP tools at UI build time."""
    mode_badge = get_provider_badge()

    async def _probe() -> list[str]:
        async with create_mcp_client() as client:
            _, allowed = await discover_mcp_tools(client)
            return sorted(allowed)

    try:
        discovered = asyncio.run(_probe())
    except Exception as exc:  # noqa: BLE001
        logger.warning("Startup MCP tool probe deferred: %s", exc)
        discovered = []
    return mode_badge, discovered


def build_ui(
    *,
    mode_badge: str | None = None,
    discovered_tools: list[str] | None = None,
    initial_history: list[dict[str, Any]] | None = None,
) -> gr.Blocks:
    """Construct the commercial Connoisseur AI Gradio interface."""
    if mode_badge is None or discovered_tools is None:
        probed_badge, probed_tools = _discover_startup_metadata()
        mode_badge = mode_badge or probed_badge
        discovered_tools = discovered_tools if discovered_tools is not None else probed_tools

    tool_count = len(discovered_tools)
    tools_display = (
        ", ".join(f"`{t}`" for t in discovered_tools)
        if discovered_tools
        else "`Discovered dynamically at runtime`"
    )

    with gr.Blocks(title="Connoisseur AI — Restaurant Concierge") as demo:
        gr.Markdown(
            f"# Connoisseur AI — Restaurant Concierge\n"
            f"### Open-Source Hospitality Discovery Platform powered by Model Context Protocol (MCP)\n"
            f"**LLM Provider:** `{mode_badge}` &nbsp;|&nbsp; "
            f"**Live MCP Tools ({tool_count}):** {tools_display}\n\n"
            f"Discover curated restaurants, match dining atmospheres, and read insider critic "
            f"and diner reviews grounded in live MCP tool data."
        )

        chatbot = gr.Chatbot(
            value=list(initial_history) if initial_history else [],
            label="Connoisseur AI Concierge",
            height=620,
            latex_delimiters=[],
        )

        with gr.Row():
            quick_btn_1 = gr.Button(QUICK_START_PROMPTS[0], variant="secondary")
            quick_btn_2 = gr.Button(QUICK_START_PROMPTS[1], variant="secondary")
            quick_btn_3 = gr.Button(QUICK_START_PROMPTS[2], variant="secondary")

        with gr.Row():
            msg_input = gr.Textbox(
                placeholder="Ask Connoisseur AI about restaurants, dining vibes, cuisines, or critic reviews...",
                show_label=False,
                scale=5,
            )
            send_btn = gr.Button("Send", variant="primary", scale=1)
            clear_btn = gr.Button("Clear", variant="secondary", scale=1)

        gr.Markdown(
            "---\n"
            "**Connoisseur AI** &bull; Open-Source AI Restaurant Concierge & MCP Platform &bull; "
            "Multi-Provider LLM Router (Anthropic / OpenAI / Gemini / IBM watsonx.ai / Demo) &bull; "
            "Zero-Trust Security Guardrails Active (`MAX_TOOL_ITERATIONS=6`)"
        )

        send_btn.click(
            fn=handle_chat,
            inputs=[msg_input, chatbot],
            outputs=[msg_input, chatbot],
        )
        msg_input.submit(
            fn=handle_chat,
            inputs=[msg_input, chatbot],
            outputs=[msg_input, chatbot],
        )
        clear_btn.click(
            fn=lambda: ("", []),
            inputs=None,
            outputs=[msg_input, chatbot],
        )

        def _make_quick_handler(prompt_text: str):
            async def _run(history: list[dict[str, Any]] | None):
                async for out in handle_chat(prompt_text, history):
                    yield out

            return _run

        quick_btn_1.click(
            fn=_make_quick_handler(QUICK_START_PROMPTS[0]),
            inputs=[chatbot],
            outputs=[msg_input, chatbot],
        )
        quick_btn_2.click(
            fn=_make_quick_handler(QUICK_START_PROMPTS[1]),
            inputs=[chatbot],
            outputs=[msg_input, chatbot],
        )
        quick_btn_3.click(
            fn=_make_quick_handler(QUICK_START_PROMPTS[2]),
            inputs=[chatbot],
            outputs=[msg_input, chatbot],
        )

    return demo


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Launch the Connoisseur AI Restaurant Concierge web application."
    )
    parser.add_argument(
        "--demo-exchange",
        action="store_true",
        help="Run a live MCP-backed ReAct turn on startup and preload the conversation.",
    )
    parser.add_argument(
        "--demo-prompt",
        type=str,
        default=QUICK_START_PROMPTS[0],
        help="Prompt to execute when --demo-exchange is set.",
    )
    args = parser.parse_args(argv)

    provider, reason = resolve_llm_provider()
    logger.info("Starting Connoisseur AI (provider=%s, reason=%s)", provider, reason)

    initial_history: list[dict[str, Any]] | None = None
    if args.demo_exchange:
        initial_history = asyncio.run(build_demo_exchange(args.demo_prompt))

    server_name, server_port = resolve_server_binding()

    demo = build_ui(initial_history=initial_history)
    demo.launch(
        server_name=server_name,
        server_port=server_port,
        share=False,  # Hardcoded Zero-Trust control: never create public Gradio tunnels
        theme=gr.themes.Soft(),
    )


if __name__ == "__main__":
    main()
