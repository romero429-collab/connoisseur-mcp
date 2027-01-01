# Connoisseur AI V2 — Dual-Mode AI Restaurant Concierge & MCP 2.0 Platform

**Connoisseur AI V2** is a commercial-grade, open-source hospitality agent platform built on **FastAPI**, **SQLite FTS5 + NumPy hybrid vector search**, and **Model Context Protocol (MCP 2.0)** — designed to serve both **B2C Culinary Discovery Marketplaces** and **Dedicated B2B Restaurant Brand Concierges** from a single zero-trust codebase.

---

## Dual-Mode Commercial Architecture

| Mode | Audience | Route / Locking | Key Capabilities |
| :--- | :--- | :--- | :--- |
| **Mode 1 — Full Agent Discovery** | Diners, tourism boards, culinary guides | `/` (`DEPLOYMENT_MODE=discovery`) | 3-zone editorial split-screen SPA, instant Zero-LLM filters (`<10 ms`), interactive map + cards, multi-turn chat refinement, grounded citations, 2-phase HITL table holds |
| **Mode 2 — Dedicated Brand Mode** | Restaurant groups & boutique hotels | `/b/harbor-group`, `/b/ember-vine`, or locked `DEPLOYMENT_MODE=brand` | Live per-tenant CSS re-theming, strict server-locked `TenantScope`, `0%` competitor-leak firewall, deterministic Allergen Matrix (never coerces `unknown` to `safe`), Private Dining rules, specials & policies |

```mermaid
flowchart LR
    Guest["Diner / Hospitality Guest"] --> SPA["3-Zone Editorial Split-Screen SPA (web/) + Leaflet Map"]
    MCPClient["Claude Desktop / Cursor / MCP 2.0 Clients"] --> MCP["FastMCP 2.0 Surface (/mcp Streamable HTTP & stdio)"]
    SPA -->|"Zero-LLM Filters (<10 ms)"| API["FastAPI Backend (api.py) + Zero-Trust CSP/Scope Middleware"]
    SPA -->|"Two-Stage SSE (cards -> token -> elicitation -> done)"| API
    API --> Router["Two-Tier LLMRouter (Ollama / Gemini / Anthropic / OpenAI / Demo) + LRUTTLCache"]
    API --> Guards["Security Guardrails: CompetitorLeakGuard + SSRF Guard + HMAC-SHA256 HITL BookingService"]
    API --> Store["SQLiteRestaurantStore (FTS5 + NumPy tfidf-v1) -> Postgres/pgvector Scale Path"]
    MCP --> Store
    Store --> Data["Catalog (data/) + Brand Tenants (data/tenants/*.json)"]
```

---

## Key V2 Capabilities

- **3-Zone Editorial Split-Screen Web App (`web/`):** Resy × Michelin Guide inspired UI with zero Node build step and zero `innerHTML` sinks. Features live per-tenant CSS theming, Zero-LLM instant filter chips (`$..$$$$`, Vegan, Vegetarian, Gluten-Free, Region), interactive Leaflet + offline SVG California vector map with bidirectional card/pin sync, slide-over **Details & Menu / Allergen Matrix / Private Dining** drawer, and inline HITL reservation confirmation passes.
- **3-Stage SQLite Hybrid Engine (`store/`):** Stage 1 SQL hard-constraint pre-filtering (`0%` price/dietary/allergen/Haversine radius violations) -> Stage 2 blended scoring (`0.40 * tfidf-v1 cosine + 0.30 * FTS5 BM25 + 0.20 * vibe overlap + 0.10 * rating + proximity bonus`) -> Stage 3 deterministic tie-breaking. Zero external model downloads required.
- **Dual-Mode MCP 2.0 Surface (`mcp_surface.py` + `server.py`):** Exposes 4 backward-compatible V1 tools (`list_restaurants`, `get_restaurant_info`, `recommend_by_vibe`, `get_review`) + `resource://culinary-map/raw` AND 6 V2 commercial/Brand Mode tools (`search_hybrid`, `list_brand_locations`, `get_menu_items`, `check_allergen_matrix`, `get_private_dining_rules`, `get_specials_and_policies`) over both stdio and Streamable HTTP (`/mcp`).
- **2-Phase HITL Signed Reservations (`engine/guardrails.py`):** Chat booking requests emit `event: elicitation` with a 10-minute `status='draft'` hold and HMAC-SHA256 signed `confirmation_token` (0 auto-confirmed rows). Explicit guest confirmation enforces `hmac.compare_digest()`, TTL expiry (`409`), tamper rejection (`403`), anti-IDOR tenant checks (`404`), and `idempotency_key` replay deduplication.
- **5-Suite Automated Enterprise Eval Harness (`evals/`):** Validates 0% constraint violation, 0% competitor leak, `Recall@3 >= 0.85` & `MRR >= 0.75`, `>= 0.90` multi-turn carryover, and 100% HITL booking gate locally or against live Cloud Run URLs.

---

## 60-Second Local Quickstart

### 1. Install Slim V2 Production Dependencies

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

### 2. Build & Verify the SQLite Hybrid Index

```bash
python scripts/build_index.py --verify
```

### 3. Launch Connoisseur AI V2 (Instant Demo Mode — Zero API Keys)

```bash
python api.py
```

- **Mode 1 Discovery Marketplace:** `http://127.0.0.1:8080/`
- **Mode 2 Brand Mode (Harbor & Hearth Hospitality):** `http://127.0.0.1:8080/b/harbor-group`
- **Mode 2 Brand Mode (Ember & Vine Kitchen):** `http://127.0.0.1:8080/b/ember-vine`
- **Streamable HTTP MCP 2.0 Endpoint:** `http://127.0.0.1:8080/mcp`
- **Health Endpoint:** `http://127.0.0.1:8080/healthz`

---

## Local Private Inference with Ollama (`$0` API Spend)

Run completely offline on local GPU/CPU using Ollama (`glm4:latest` or `qwen2.5:14b`):

```bash
# Keep VRAM bounded by loading one model at a time
export OLLAMA_MAX_LOADED_MODELS=1
ollama pull glm4:latest

export LLM_PROVIDER=ollama
export OLLAMA_BASE_URL=http://127.0.0.1:11434/v1
export OLLAMA_MODEL=glm4:latest
python api.py
```

If Ollama is stopped or unreachable, `LLMRouter` gracefully falls back to deterministic grounded synthesis without failing requests.

---

## Google Cloud Run Deployment (`<$5/mo` Scale-to-Zero Economics)

The slim V2 image (`cloud/gcp/Dockerfile`) excludes heavy optional dependencies, auto-seeds `/tmp/connoisseur.db` on cold start, runs non-root (`UID 10001`), caps autoscaling at `--max-instances 2` (ideal under a `$10/mo` GCP billing kill-switch), and supports **Gemini 2.5 Flash / Flash-Lite** via Secret Manager:

```powershell
# Windows PowerShell (zero local Docker required — builds remotely via Cloud Build)
.\cloud\gcp\deploy.ps1 -ProjectId YOUR_GCP_PROJECT -LlmProvider gemini `
  -SecretBindings "GEMINI_API_KEY=connoisseur-gemini-key:latest,BOOKING_SIGNING_SECRET=connoisseur-booking-secret:latest"
```

```bash
# Linux / macOS / Cloud Shell
PROJECT_ID=YOUR_GCP_PROJECT LLM_PROVIDER=demo ./cloud/gcp/deploy.sh
```

To lock a Cloud Run deployment to a single restaurant brand (hiding the Mode Switcher and returning `403` on any cross-tenant request):

```powershell
.\cloud\gcp\deploy.ps1 -ProjectId YOUR_GCP_PROJECT -DeploymentMode brand -BrandTenantId harbor-group
```

---

## Automated Verification & 5-Suite Evals

```bash
# Full pytest regression suite (V1 stdio/client/app + V2 store/API/web)
pytest -v tests/

# 5-suite enterprise eval harness (local in-process ASGI)
python evals/run_evals.py --target local

# Verify a live deployed Cloud Run URL against all 5 eval gates
python evals/run_evals.py --target http --url https://your-service-url.run.app
```

---

## Scale Path: SQLite -> Postgres + `pgvector`

All data access goes through the `RestaurantStore` abstract base class (`store/base.py`), where every method enforces `TenantScope`. Upgrading from single-node SQLite (`SQLiteRestaurantStore`) to multi-region Cloud SQL PostgreSQL with `pgvector` + Row-Level Security (RLS) requires implementing a single `PostgresRestaurantStore(RestaurantStore)` class with zero changes to `api.py`, `mcp_surface.py`, `engine/`, or `web/`.

---

## License

MIT License — see [LICENSE](LICENSE).
