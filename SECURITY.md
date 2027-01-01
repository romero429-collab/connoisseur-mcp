# Security Policy — Connoisseur AI V2

## Zero-Trust Security Architecture

Connoisseur AI V2 is engineered with defense-in-depth controls for commercial multi-tenant hospitality deployments:

1. **Server-Locked Multi-Tenant Isolation (`TenantScope` & Anti-IDOR)**
   - Every method on `RestaurantStore` (`store/base.py`, `store/sqlite_store.py`) requires a server-constructed `TenantScope`.
   - Mode 1 (`discovery`) queries `WHERE is_public = 1`; Mode 2 (`brand`) queries strictly `WHERE tenant_id = ?`.
   - Cross-tenant `GET /api/v1/venues/{id}`, menu, allergen, private dining, and reservation confirmations return **`404 Not Found`** (anti-IDOR).
   - In `DEPLOYMENT_MODE=brand`, all requests are server-locked to `BRAND_TENANT_ID`; any conflicting header, route, or client-supplied `tenant_id` is rejected with **`403 Forbidden`**.
2. **100% Parameterized SQL & Deterministic Allergen Safety**
   - Every SQLite query uses `?` bind parameters — zero string interpolation in SQL values. FTS5 search terms are tokenized and quoted to prevent operator injection.
   - `check_allergen_matrix()` performs a `LEFT JOIN` over `menu_items` and `allergen_matrix`: missing or `'unknown'` allergen entries are **never** coerced to `'safe'` and always include the tenant `allergen_disclaimer`.
3. **Brand Mode Competitor-Leak Firewall (`CompetitorLeakGuard`)**
   - Word-boundary regexes compiled from `store.get_competitor_names_for_scope(scope)` sanitize generated Brand Mode responses **before** SSE tokens are released, enforcing `0.0%` competitor leakage even under prompt-injection attempts.
4. **2-Phase Human-in-the-Loop (HITL) Reservations (`BookingService`)**
   - Chat requests never auto-confirm bookings; they emit `event: elicitation` with a 10-minute `status='draft'` hold and an **HMAC-SHA256 signed `confirmation_token`** verified via `hmac.compare_digest()`.
   - Confirmations enforce sub-second TTL expiry (`409`), tamper rejection (`403`), tenant matching (`404`), and `idempotency_key` replay deduplication. Only SHA-256 token hashes are persisted in SQLite.
5. **Zero-`innerHTML` Frontend & Strict CSP Headers**
   - `web/app.js` constructs 100% of DOM nodes via `document.createElement()`, `.textContent`, and SVG `createElementNS()` — strictly zero `.innerHTML`, `.outerHTML`, `insertAdjacentHTML`, or `document.write`.
   - `api.py` attaches `Content-Security-Policy` (`object-src 'none'; frame-ancestors 'none'`), `X-Content-Type-Options: nosniff`, and `Referrer-Policy: no-referrer` on all HTTP responses.
6. **Outbound SSRF URL Guard (`validate_provider_url`)**
   - Validates outbound provider URLs (`http`/`https` only), rejecting embedded credentials, cloud metadata endpoints (`169.254.169.254`, `metadata.google.internal`, `fd00:*`), link-local/ULA/reserved IPs, and non-HTTP schemes.
7. **Subprocess Credential Scrubbing & Path Containment**
   - `client.py`, `app.py`, and `scripts/smoke_test.py` spawn `server.py` over stdio with `build_scrubbed_env()` (zero API keys forwarded) and pure stderr logging.
   - `data_loader.safe_resolve_path()` enforces canonical containment inside `PROJECT_ROOT/data` with a 5 MB read-only cap.
8. **Non-Root Slim Cloud Run Container**
   - `cloud/gcp/Dockerfile` runs as non-root `appuser` (UID `10001`) with `allowPrivilegeEscalation: false`, `maxScale: "2"`, and `/healthz` probes.

## Supported Versions

| Version | Supported |
| ------- | --------- |
| 2.0.x   | Yes       |
| 1.0.x   | Security fixes only |

## Reporting a Vulnerability

1. **Do not** open a public GitHub issue with exploit details or exposed credentials.
2. Use GitHub's **Private Vulnerability Reporting** under the repository Security tab or contact the maintainer directly.
3. Include reproduction steps, affected paths, and suggested mitigation. We target 48-hour acknowledgement.
