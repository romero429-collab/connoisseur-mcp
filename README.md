# Connoisseur AI — Open-Source AI Restaurant Concierge & MCP Platform

**Connoisseur AI** is a production-ready, open-source hospitality concierge and **Model Context Protocol (MCP)** server engineered for restaurants, boutique hotel groups, culinary guides, and dining platforms.

Connect your venue catalog once and serve accurate, grounded dining recommendations everywhere — inside a turnkey Gradio web concierge, inside **Claude Desktop** or **Cursor**, or deployed globally on **Google Cloud Run** with scale-to-zero economics.

---

## Architecture

```mermaid
flowchart LR
    Diner["Diner / Hospitality Guest"] --> UI["Gradio Web Concierge (app.py)"]
    External["Claude Desktop / Cursor / MCP Clients"] --> Server["FastMCP Stdio Server (server.py)"]
    UI --> Router["Multi-Provider LLM Router (Anthropic / OpenAI / Gemini / watsonx / Demo)"]
    Router --> Loop["Bounded ReAct Engine (Allowlist + 6-Turn Cap)"]
    Loop -->|"Zero-Trust Scrubbed Stdio"| Server
    Server --> Loader["Zero-Trust Catalog Loader (data_loader.py)"]
    Loader --> Data["Restaurant Catalog (restaurants.json, augmented_reviews.json, narrative guide)"]
```

---

## Key Capabilities

- **MCP-Native Hospitality Server (`server.py`):** Exposes 4 production tools (`list_restaurants`, `get_restaurant_info`, `recommend_by_vibe`, `get_review`) and 1 full-text guide resource (`resource://culinary-map/raw`) over pure JSON-RPC stdio.
- **Pluggable Multi-Provider LLM Router (`app.py`):** Switch seamlessly across **Anthropic Claude**, **OpenAI**, **Google Gemini (OpenAI-compatible)**, **Ollama / vLLM**, **IBM watsonx.ai**, or **Instant Demo Mode** via a single `LLM_PROVIDER` environment variable — with zero vendor lock-in.
- **Two-Pass Deterministic Vibe Engine (`data_loader.py`):** Ranks venues using Pass 1 structured vibe tags corroborated by Pass 2 narrative guide excerpts so recommendations stay fast, grounded, and hallucination-free.
- **Turnkey Venue Onboarding:** Drop in your own restaurant group JSON and editorial guide under `data/` (or set `DATA_DIR` inside the repository) with zero code changes.
- **Zero-Trust Security Guardrails:** Subprocess credential scrubbing (API keys never reach `server.py`), strict path traversal containment, 5 MB read-only file caps, dynamic runtime tool allowlists, `ToolMessage` prompt isolation, and bounded ReAct iteration caps.
- **Google Cloud Run Ready (`cloud/gcp/`):** Non-root Dockerfile, Cloud Build pipeline, Knative `service.yaml`, Secret Manager bindings, and turnkey shell/PowerShell deployment scripts.

---

## 60-Second Local Quickstart

### 1. Install Dependencies

```bash
git clone https://github.com/your-org/connoisseur-mcp.git
cd connoisseur-mcp

python -m venv .venv
# Linux / macOS:
source .venv/bin/activate
# Windows PowerShell:
# .\.venv\Scripts\Activate.ps1

pip install -r requirements.txt
```

### 2. Launch Instant Demo Mode (Zero API Keys Required)

```bash
python app.py
```

Open `http://127.0.0.1:7860` to chat immediately with the live MCP-backed concierge using the built-in California Culinary catalog.

### 3. Enable a Live LLM Provider

Copy `.env.example` to `.env` and set your preferred provider key:

```env
# Option A: Anthropic Claude (recommended)
LLM_PROVIDER=anthropic
ANTHROPIC_API_KEY=sk-ant-...
ANTHROPIC_MODEL=claude-3-5-haiku-latest

# Option B: OpenAI or Google Gemini (OpenAI-compatible)
LLM_PROVIDER=openai
OPENAI_API_KEY=sk-...
OPENAI_BASE_URL=https://api.openai.com/v1
OPENAI_MODEL=gpt-4o-mini

# Option C: IBM watsonx.ai
LLM_PROVIDER=watsonx
WATSONX_APIKEY=...
WATSONX_AI_PROJECT_ID=...
```

When `LLM_PROVIDER=auto` (the default), Connoisseur automatically selects the first configured provider in priority order: **Anthropic → OpenAI-compatible → IBM watsonx.ai → Instant Demo Mode**.

---

## MCP Tools & Resource Contract

| Type | Identifier | Description |
| :--- | :--- | :--- |
| **Tool** | `list_restaurants(region="", cuisine="")` | Browse venues in the catalog with optional region/city and cuisine filtering |
| **Tool** | `get_restaurant_info(restaurant_name)` | Case-insensitive exact, prefix, and partial lookup for venue profiles and signature dishes |
| **Tool** | `recommend_by_vibe(vibe, max_results=5)` | Two-pass deterministic vibe matcher (`max_results` clamped to `[1, 20]`) with narrative excerpts |
| **Tool** | `get_review(restaurant_name)` | Curated critic summary, ratings, must-order dishes, insider notes, and diner highlights |
| **Resource** | `resource://culinary-map/raw` | Full editorial dining narrative (`text/plain`) |

---

## Restaurant Catalog Onboarding Guide

To onboard your own hospitality portfolio or regional dining guide, place three files in `data/` (or a custom subdirectory inside the repository referenced via `DATA_DIR=data/my_group`):

1. **`restaurants.json`** — Array of venue profiles (extra fields like `reservation_url` or `dietary_options` are preserved automatically):
   ```json
   [
     {
       "name": "Harbor & Hearth",
       "city": "Santa Barbara",
       "region": "Central Coast",
       "cuisine": "Wood-Fired Coastal Seafood",
       "price_tier": "$$$",
       "vibes": ["romantic", "coastal", "patio", "sunset"],
       "signature_dishes": ["Charred Local Halibut", "Saffron Cioppino"],
       "hours": "Tue-Sun 5:00 PM - 10:00 PM",
       "description": "Candlelit oceanfront terrace featuring wood-fired local catch and Santa Ynez wines."
     }
   ]
   ```
2. **`augmented_reviews.json`** — Curated critic summaries, ratings, must-order items, and diner highlights keyed by `restaurant_name`.
3. **`california_culinary_map.txt`** — Editorial venue profiles delimited by `=== Venue Name (City, Region) ===` headers used for Pass 2 narrative matching and excerpt enrichment.

> **Containment Rule:** For security, `DATA_DIR` must resolve inside the repository root and each file must be `<= 5 MB`.

---

## Connecting External MCP Clients (Claude Desktop & Cursor)

Connoisseur's MCP server (`server.py`) speaks standard MCP over stdio and connects directly to desktop AI hosts.

### Claude Desktop (`claude_desktop_config.json`)

```json
{
  "mcpServers": {
    "connoisseur-mcp": {
      "command": "/absolute/path/to/connoisseur-mcp/.venv/bin/python",
      "args": ["/absolute/path/to/connoisseur-mcp/server.py"],
      "env": {
        "PYTHONUTF8": "1"
      }
    }
  }
}
```

### Cursor (`.cursor/mcp.json`)

```json
{
  "mcpServers": {
    "connoisseur-mcp": {
      "command": "/absolute/path/to/connoisseur-mcp/.venv/bin/python",
      "args": ["/absolute/path/to/connoisseur-mcp/server.py"]
    }
  }
}
```

*(On Windows, point `command` to `.venv/Scripts/python.exe`.)*

---

## Google Cloud Run Production Deployment

Deploy Connoisseur AI globally on **Google Cloud Run** with automatic scale-to-zero (`--min-instances=0`) and zero local Docker setup required:

```bash
export PROJECT_ID="your-gcp-project-id"
./cloud/gcp/deploy.sh
```

Or on Windows PowerShell:

```powershell
.\cloud\gcp\deploy.ps1 -ProjectId "your-gcp-project-id"
```

See the full hospitality deployment guide — including **Secret Manager** configuration for Anthropic/OpenAI/Gemini/watsonx keys, Knative `service.yaml`, custom restaurant domain mapping, and cost optimization — in [`cloud/gcp/README.md`](cloud/gcp/README.md).

---

## Verification, Reference Client & Security

```bash
# 1. Syntax check across all entrypoints
python -m py_compile data_loader.py server.py client.py app.py scripts/smoke_test.py

# 2. Live stdio MCP server health & contract smoke test
python scripts/smoke_test.py

# 3. Run the reference MCP client verification & demos
python client.py --demo --compact

# 4. Run the full automated pytest suite
pytest -v tests/
```

Security architecture, subprocess secret scrubbing, path containment guarantees, and vulnerability reporting procedures are documented in [`SECURITY.md`](SECURITY.md).

## License

Released under the [MIT License](LICENSE).
