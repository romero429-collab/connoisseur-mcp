# Security Policy — Connoisseur AI V2.1

## Zero-Trust Security Architecture

Connoisseur AI V2.1 is engineered with defense-in-depth controls for commercial multi-tenant hospitality deployments:

1. **Server-Locked Multi-Tenant Isolation (`TenantScope` & Anti-IDOR)**
   - Every method on `RestaurantStore` (`store/base.py`, `store/sqlite_store.py`) requires a server-constructed `TenantScope`.
   - Mode 1 (`discovery`) queries `WHERE is_public = 1`; Mode 2 (`brand`) queries strictly `WHERE tenant_id = ?`.
   - Cross-tenant `GET /api/v1/venues/{id}`, menu, allergen, private dining, and reservation confirmations return **`404 Not Found`** (anti-IDOR).
   - In `DEPLOYMENT_MODE=brand`, all requests are server-locked to `BRAND_TENANT_ID`; any conflicting header, route, or client-supplied `tenant_id` is rejected with **`403 Forbidden`**.
   - In `server.py` (stdio MCP), setting an invalid or unknown `CONNOISSEUR_TENANT_SLUG` fails closed on startup rather than falling back to discovery.
2. **Per-IP Rate Limiting, Body Size Caps & Strict Schema Validation**
   - `SlidingWindowRateLimiter` (`engine/guardrails.py`) enforces tiered per-IP rate limits (`429` + `Retry-After`) with bounded LRU/TTL bucket eviction (`max_keys=10000`) and rightmost untrusted `X-Forwarded-For` extraction (`TRUSTED_PROXY_HOPS`).
   - `BodySizeLimitMiddleware` rejects payloads exceeding `65536` bytes (`262144` bytes on `/mcp`) with **`413`** across both `Content-Length` and chunked/streamed bodies.
   - All filter and session-state endpoints enforce strict typed Pydantic models (`extra="forbid"`, finite floats, bounded list lengths and string lengths), and validation errors strip raw `input` fields.
3. **100% Parameterized SQL & Deterministic Allergen Safety**
   - Every SQLite query uses `?` bind parameters — zero string interpolation in SQL values. FTS5 search terms are tokenized and quoted to prevent operator injection.
   - `check_allergen_matrix()` performs a `LEFT JOIN` over `menu_items` and `allergen_matrix`: missing or `'unknown'` allergen entries are **never** coerced to `'safe'` and always include the tenant `allergen_disclaimer`.
4. **Anti-Evasion Brand Mode Competitor-Leak Firewall (`CompetitorLeakGuard`)**
   - Normalizes text by stripping zero-width/invisible/soft-hyphen/bidi characters, applying NFKC/NFKD, folding Cyrillic/Greek homoglyphs, normalizing `&` to `and`, and scanning both word-bounded and boundary-aware separator-obfuscation patterns compiled from both `restaurants` and `tenants`.
   - Buffers and sanitizes Brand Mode responses **before** SSE tokens are released, and enforces grounded citation refusal on ungrounded live-LLM venue mentions (`0.0%` competitor leak).
   - User prompts are sanitized at ingress and delimited inside `<user_query>` / `<grounded_catalog>` tags with explicit anti-override instructions.
5. **Atomic 2-Phase HITL Reservations (`BookingService`)**
   - Chat requests never auto-confirm bookings; they emit `event: elicitation` with a bounded `status='draft'` hold (`30..3600s` TTL) and an **HMAC-SHA256 signed `confirmation_token`** verified via `hmac.compare_digest()`.
   - Confirmations acquire `BEGIN IMMEDIATE` prior to reading status, enforce `cur.rowcount == 1`, handle `sqlite3.IntegrityError` as `409 Conflict`, scope uniqueness to `UNIQUE(tenant_id, idempotency_key)`, auto-prune expired holds, and enforce per-tenant (`500`) and total (`5000`) row caps.
6. **Hardened `/mcp` Streamable HTTP Surface**
   - Exact `/mcp` path matching, stateless HTTP mode (`stateless_http=True`), optional `MCP_API_KEY` constant-time Bearer authentication (`401` + `WWW-Authenticate: Bearer`), and `Origin` anti-DNS-rebinding validation (`403`).
7. **Zero-`innerHTML` Frontend & Full HTTP Security Headers**
   - `web/app.js` constructs 100% of DOM nodes via `document.createElement()`, `.textContent`, and SVG `createElementNS()` — strictly zero `.innerHTML`, `.outerHTML`, `insertAdjacentHTML`, or `document.write` — and validates tenant theme colors against `^#[0-9a-fA-F]{3,8}$`.
   - Every response (including middleware short-circuits and exception handlers) sets strict `Content-Security-Policy` (`base-uri 'none'`, `form-action 'self'`, pinned Leaflet script URL, `object-src 'none'`, `frame-ancestors 'none'`), `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, `Permissions-Policy`, `Cross-Origin-Opener-Policy: same-origin`, `Cache-Control: no-store` on API/MCP/SSE routes, and `Strict-Transport-Security` over HTTPS / `ENV=production`.
   - CORS denies cross-origin requests by default (`CORS_ALLOWED_ORIGINS=""`), `/docs` and `/openapi.json` are disabled when `ENV=production`, and unhandled exceptions return generic `500` JSON with zero tracebacks.
8. **Outbound SSRF URL Guard (`validate_provider_url`)**
   - Permits `http`/`https` only, unwraps IPv4-mapped IPv6 (`::ffff:169.254.169.254`), blocks embedded credentials, cloud metadata endpoints, link-local/ULA/reserved/multicast IPs, and loopback/RFC1918 addresses when `allow_loopback=False`. Both `LLMRouter` and `OllamaEmbedder` enforce `follow_redirects=False`.
9. **Non-Root Read-Only Cloud Run Container & Fail-Safe Billing Kill-Switch**
   - `cloud/gcp/Dockerfile` installs only production `requirements.txt`, keeps `/app` owned by `root:root` read-only (`chmod -R a+rX,a-w /app`), runs as non-root `appuser` (UID `10001`), sets `PYTHONHASHSEED=random`, caps `maxScale: "2"`, and probes `/api/v1/health`.
   - `cloud/gcp/billing-killswitch/main.py` validates finite USD amounts, optional `ALLOWED_PROJECT_IDS`, and uses an inverted `if not (cost_amount >= budget_amount)` guard behind `--ingress-settings=internal-only`.

## Supported Versions

| Version | Supported |
| ------- | --------- |
| 2.1.x   | Yes       |
| 2.0.x   | Security fixes only |

## Reporting a Vulnerability

1. **Do not** open a public GitHub issue with exploit details or exposed credentials.
2. Use GitHub's **Private Vulnerability Reporting** under the repository Security tab or contact the maintainer directly.
3. Include reproduction steps, affected paths, and suggested mitigation. We target 48-hour acknowledgement.
