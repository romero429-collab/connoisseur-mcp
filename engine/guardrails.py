"""Zero-Trust guardrails: SSRF URL validator, Brand Mode CompetitorLeakGuard, and HMAC-SHA256 HITL BookingService."""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import time
from typing import Any
from urllib.parse import urlparse

from store.models import TenantScope
from store.sqlite_store import SQLiteRestaurantStore

logger = logging.getLogger("connoisseur.engine.guardrails")

_BLOCKED_METADATA_HOSTS = frozenset(
    {
        "169.254.169.254",
        "metadata.google.internal",
        "metadata.goog",
        "metadata",
        "instance-data",
        "fd00:ec2::254",
    }
)


# ---------------------------------------------------------------------------
# 1. SSRF URL Guard
# ---------------------------------------------------------------------------


def validate_provider_url(url: str, *, allow_loopback: bool = True) -> str:
    """Validate an outbound LLM/embedding provider URL against SSRF vectors.

    Permits ``http`` and ``https`` only; blocks embedded credentials, cloud metadata
    endpoints (``169.254.169.254``, ``metadata.google.internal``), link-local
    (``169.254.*``, ``fe80::/10``), IPv6 ULA (``fd00::/8``, ``fc00::/7``),
    unspecified addresses, and (when ``allow_loopback=False``) loopback hosts.
    """
    if not isinstance(url, str) or not url.strip():
        raise ValueError("Provider URL must be a non-empty string.")
    cleaned = url.strip()
    if any(ch in cleaned for ch in ("\x00", "\r", "\n")):
        raise ValueError("Provider URL contains forbidden control characters.")

    parsed = urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"Unsupported provider URL scheme '{scheme}': only http/https allowed.")

    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Provider URL must not contain embedded credentials.")

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError("Provider URL must specify a valid hostname.")

    if host in _BLOCKED_METADATA_HOSTS or host.startswith("169.254.") or host.startswith("fd00:"):
        raise ValueError(f"SSRF blocked: cloud metadata or link-local host '{host}' is forbidden.")

    if host == "localhost" and not allow_loopback:
        raise ValueError("SSRF blocked: loopback host 'localhost' is not permitted.")

    # Inspect numeric IPv4/IPv6 literals
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None

    if ip is not None:
        if ip.is_loopback:
            if not allow_loopback:
                raise ValueError(f"SSRF blocked: loopback address '{host}' is not permitted.")
            return cleaned
        if (
            ip.is_link_local
            or ip.is_multicast
            or ip.is_unspecified
            or ip.is_reserved
            or (ip.version == 6 and (ip.packed[0] & 0xFE) == 0xFC)  # fc00::/7 including fd00::/8
        ):
            raise ValueError(f"SSRF blocked: forbidden network address '{host}'.")

    return cleaned


# ---------------------------------------------------------------------------
# 2. Brand Mode Competitor-Leak Guard
# ---------------------------------------------------------------------------


class CompetitorLeakGuard:
    """Deterministic output & input leak firewall for Mode 2 Brand Concierge tenants."""

    def __init__(self, store: SQLiteRestaurantStore) -> None:
        self._store = store
        self._cache: dict[str, list[tuple[str, re.Pattern[str]]]] = {}

    def invalidate(self) -> None:
        self._cache.clear()

    def _get_patterns(self, scope: TenantScope) -> list[tuple[str, re.Pattern[str]]]:
        if scope.mode != "brand" and not scope.locked:
            return []
        if scope.tenant_id in self._cache:
            return self._cache[scope.tenant_id]

        competitor_names = self._store.get_competitor_names_for_scope(scope)
        own_cfg = self._store.get_tenant_config(scope)
        own_name_lower = (own_cfg.name if own_cfg else "").strip().lower()
        own_venue_names = {v.name.strip().lower() for v in self._store.list_venues(scope)}

        terms: list[str] = []
        seen: set[str] = set()
        for raw_name in competitor_names:
            candidates = [raw_name.strip()]
            # Also block base brand prefix (e.g., "Ember & Vine" from "Ember & Vine — St. Helena Estate")
            if "—" in raw_name:
                candidates.append(raw_name.split("—", 1)[0].strip())
            elif " - " in raw_name:
                candidates.append(raw_name.split(" - ", 1)[0].strip())

            for term in candidates:
                low = term.lower()
                if not term or len(term) < 3 or low in seen:
                    continue
                if low == own_name_lower or low in own_venue_names:
                    continue
                seen.add(low)
                terms.append(term)

        # Match longest names first
        terms.sort(key=len, reverse=True)
        compiled = [
            (term, re.compile(rf"(?<!\w){re.escape(term)}(?!\w)", re.IGNORECASE))
            for term in terms
        ]
        self._cache[scope.tenant_id] = compiled
        return compiled

    def find_competitor_mentions(self, scope: TenantScope, text: str) -> list[str]:
        """Return competitor venue/brand names detected in ``text`` under Brand Mode."""
        if not text or (scope.mode != "brand" and not scope.locked):
            return []
        hits: list[str] = []
        for term, pattern in self._get_patterns(scope):
            if pattern.search(text):
                hits.append(term)
        return hits

    def sanitize_response(
        self,
        scope: TenantScope,
        text: str,
        off_brand_refusal: str = "",
    ) -> tuple[str, bool, list[str]]:
        """Replace generated Brand Mode text with ``off_brand_refusal`` if any competitor leaks."""
        if scope.mode != "brand" and not scope.locked:
            return text, False, []
        leaks = self.find_competitor_mentions(scope, text)
        if not leaks:
            return text, False, []
        tenant_cfg = self._store.get_tenant_config(scope)
        refusal = (
            off_brand_refusal.strip()
            or (tenant_cfg.off_brand_refusal.strip() if tenant_cfg else "")
            or (
                f"I am the dedicated concierge for {tenant_cfg.name if tenant_cfg else scope.tenant_id} "
                "and can only assist with our own locations, menus, allergen guide, private dining, "
                "and reservations."
            )
        )
        return refusal, True, leaks


# ---------------------------------------------------------------------------
# 3. Signed HMAC-SHA256 HITL Reservation Service
# ---------------------------------------------------------------------------


class BookingError(Exception):
    """Base error for reservation lifecycle failures."""


class BookingNotFoundError(BookingError):
    """Raised when a venue or draft is missing or belongs to another tenant (404 anti-IDOR)."""


class BookingValidationError(BookingError):
    """Raised when party size, datetime, or required parameters fail validation (422)."""

    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.details = details or {}


class BookingAuthError(BookingError):
    """Raised when an HMAC confirmation token is invalid or tampered (403)."""


class BookingExpiredError(BookingError):
    """Raised when a reservation draft has passed its TTL expiry (409)."""


class BookingConflictError(BookingError):
    """Raised when a draft state or idempotency key conflicts with an existing booking (409)."""


def _parse_requested_datetime(requested_at: str) -> tuple[str, str]:
    """Split a requested date/time hint into canonical ``(date_iso, time_slot)`` strings."""
    cleaned = requested_at.strip()
    if not cleaned:
        raise BookingValidationError("requested_at cannot be empty.")
    if len(cleaned) > 120:
        raise BookingValidationError("requested_at exceeds maximum length of 120 characters.")

    # ISO-8601 date-time (e.g. 2027-02-14T19:00 or 2027-02-14 19:00)
    iso_match = re.match(r"^(\d{4}-\d{2}-\d{2})[T\s]+(.+)$", cleaned)
    if iso_match:
        return iso_match.group(1), iso_match.group(2).strip()

    # Natural language time extraction (e.g. "Friday 7pm", "Saturday at 6:30 PM")
    time_match = re.search(
        r"\b(\d{1,2}(?::\d{2})?\s*(?:am|pm)|\d{2}:\d{2})\b", cleaned, flags=re.IGNORECASE
    )
    if time_match:
        time_slot = time_match.group(1).strip().upper()
        date_part = (
            cleaned[: time_match.start()] + cleaned[time_match.end() :]
        ).strip(" ,@-")
        date_part = re.sub(r"\bat\b", "", date_part, flags=re.IGNORECASE).strip(" ,@-")
        return date_part or "Upcoming Date", time_slot

    return cleaned, "7:00 PM"


class BookingService:
    """Two-phase Human-in-the-Loop (HITL) reservation engine with HMAC-SHA256 tokens & idempotency."""

    def __init__(
        self,
        store: SQLiteRestaurantStore,
        signing_secret: str | bytes | None = None,
        default_ttl_seconds: int = 600,
    ) -> None:
        self._store = store
        self._default_ttl = max(30, int(default_ttl_seconds))
        self._secret_key = self._resolve_secret(signing_secret)

    @staticmethod
    def _resolve_secret(explicit_secret: str | bytes | None) -> bytes:
        raw: str | bytes | None = explicit_secret
        if raw is None:
            env_val = os.environ.get("BOOKING_SIGNING_SECRET", "").strip()
            raw = env_val if env_val else None

        if raw is None:
            logger.warning(
                "BOOKING_SIGNING_SECRET is not set; using ephemeral 32-byte signing key for local dev."
            )
            return secrets.token_bytes(32)

        raw_bytes = raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
        if len(raw_bytes) < 32:
            return hashlib.sha256(raw_bytes).digest()
        return raw_bytes

    def _sign_token(self, claims: dict[str, Any]) -> str:
        canonical = json.dumps(claims, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        payload_b64 = base64.urlsafe_b64encode(canonical.encode("utf-8")).decode("ascii")
        sig = hmac.new(
            self._secret_key, payload_b64.encode("ascii"), hashlib.sha256
        ).hexdigest()
        return f"{payload_b64}.{sig}"

    def _verify_token(self, token: str) -> dict[str, Any]:
        if not isinstance(token, str) or "." not in token:
            raise BookingAuthError("Invalid confirmation token format.")
        parts = token.strip().split(".")
        if len(parts) != 2:
            raise BookingAuthError("Invalid confirmation token format.")
        payload_b64, provided_sig = parts
        if not payload_b64 or not provided_sig:
            raise BookingAuthError("Invalid confirmation token format.")

        expected_sig = hmac.new(
            self._secret_key, payload_b64.encode("ascii"), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(expected_sig, provided_sig):
            raise BookingAuthError("Invalid or tampered confirmation token.")

        try:
            padded = payload_b64 + "=" * (-len(payload_b64) % 4)
            decoded = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
            claims = json.loads(decoded)
        except Exception as exc:  # noqa: BLE001
            raise BookingAuthError("Malformed confirmation token payload.") from exc

        if not isinstance(claims, dict):
            raise BookingAuthError("Malformed confirmation token payload.")
        return claims

    def create_draft(
        self,
        scope: TenantScope,
        *,
        venue_id: str,
        party_size: int,
        requested_at: str,
        guest_name: str = "",
        guest_email: str = "",
        guest_phone: str = "",
        dietary_notes: str = "",
        special_requests: str = "",
        ttl_seconds: int | None = None,
    ) -> dict[str, Any]:
        """Create a 10-minute signed reservation draft strictly inside ``scope``.

        Never writes ``status='confirmed'``; requires explicit human confirmation via
        ``confirm_draft()``.
        """
        venue = self._store.get_venue(scope, venue_id)
        if venue is None:
            raise BookingNotFoundError("Venue not found.")

        tenant_cfg = self._store.get_tenant_config(scope)
        policies = tenant_cfg.policies if tenant_cfg and isinstance(tenant_cfg.policies, dict) else {}
        max_party = int(policies.get("max_online_party_size", 8))
        pdr_email = str(policies.get("private_dining_email", "")).strip()

        if isinstance(party_size, bool) or not isinstance(party_size, int) or party_size < 1:
            raise BookingValidationError("party_size must be a positive integer.")

        if party_size > max_party:
            rooms = self._store.get_private_dining_rooms(
                scope, venue_id=venue.id, min_guests=party_size
            )
            guidance = (
                f"Online table holds support up to {max_party} guests. "
                f"For a party of {party_size}, please inquire with our Private Dining team"
                + (f" at {pdr_email}" if pdr_email else "")
                + "."
            )
            raise BookingValidationError(
                guidance,
                details={
                    "max_online_party_size": max_party,
                    "requested_party_size": party_size,
                    "private_dining_email": pdr_email,
                    "matching_private_rooms": [r.model_dump() for r in rooms],
                },
            )

        date_iso, time_slot = _parse_requested_datetime(requested_at)
        ttl = self._default_ttl if ttl_seconds is None else int(ttl_seconds)
        now_ts = time.time()
        exp_ts = round(now_ts + ttl, 3)
        now_iso = dt.datetime.fromtimestamp(now_ts, tz=dt.timezone.utc).isoformat(timespec="seconds")
        exp_iso = dt.datetime.fromtimestamp(exp_ts, tz=dt.timezone.utc).isoformat(timespec="seconds")

        draft_id = f"drf_{secrets.token_hex(8)}"
        claims = {
            "draft_id": draft_id,
            "tenant_id": scope.tenant_id,
            "venue_id": venue.id,
            "requested_at": f"{date_iso} {time_slot}".strip(),
            "party_size": party_size,
            "exp": exp_ts,
        }
        confirmation_token = self._sign_token(claims)
        token_hash = hashlib.sha256(confirmation_token.encode("utf-8")).hexdigest()

        with self._store._connect() as conn:
            conn.execute(
                """
                INSERT INTO reservations (
                    draft_id, tenant_id, venue_id, idempotency_key,
                    party_size, date_iso, time_slot, guest_name,
                    guest_email, guest_phone, dietary_notes, special_requests,
                    status, token_hash, expires_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    draft_id,
                    scope.tenant_id,
                    venue.id,
                    None,
                    party_size,
                    date_iso,
                    time_slot,
                    guest_name.strip()[:120],
                    guest_email.strip()[:160],
                    guest_phone.strip()[:40],
                    dietary_notes.strip()[:500],
                    special_requests.strip()[:500],
                    "draft",
                    token_hash,
                    exp_iso,
                    now_iso,
                ),
            )
            conn.commit()

        cancellation_policy = (
            str(policies.get("cancellation", "")).strip()
            or venue.booking_policy
            or "Please review venue cancellation guidelines prior to confirming."
        )
        return {
            "draft_id": draft_id,
            "status": "draft",
            "tenant_id": scope.tenant_id,
            "venue_id": venue.id,
            "venue_name": venue.name,
            "city": venue.city,
            "party_size": party_size,
            "requested_at": claims["requested_at"],
            "date_iso": date_iso,
            "time_slot": time_slot,
            "guest_name": guest_name.strip()[:120],
            "dietary_notes": dietary_notes.strip()[:500],
            "expires_at": exp_iso,
            "ttl_seconds": ttl,
            "confirmation_token": confirmation_token,
            "cancellation_policy": cancellation_policy,
            "booking_policy": venue.booking_policy,
            "requires_human_confirmation": True,
        }

    def confirm_draft(
        self,
        scope: TenantScope,
        *,
        draft_id: str,
        confirmation_token: str,
        idempotency_key: str,
        guest_name: str | None = None,
        guest_email: str | None = None,
        guest_phone: str | None = None,
        dietary_notes: str | None = None,
        special_requests: str | None = None,
    ) -> dict[str, Any]:
        """Confirm a signed draft hold with constant-time HMAC verification and idempotency."""
        clean_draft_id = draft_id.strip()
        clean_idem = idempotency_key.strip()
        if not clean_draft_id:
            raise BookingValidationError("draft_id is required.")
        if not clean_idem or len(clean_idem) > 128:
            raise BookingValidationError("idempotency_key must be between 1 and 128 characters.")

        with self._store._connect() as conn:
            # 1. Check idempotency replay scoped strictly to tenant_id
            replay = conn.execute(
                """
                SELECT * FROM reservations
                WHERE idempotency_key = ? AND tenant_id = ? AND status = 'confirmed'
                """,
                (clean_idem, scope.tenant_id),
            ).fetchone()
            if replay is not None:
                if replay["draft_id"] != clean_draft_id:
                    raise BookingConflictError(
                        "idempotency_key was already used to confirm a different reservation."
                    )
                return self._build_receipt(scope, replay, idempotent_replay=True)

            # 2. Fetch draft and enforce anti-IDOR tenant check
            row = conn.execute(
                "SELECT * FROM reservations WHERE draft_id = ?",
                (clean_draft_id,),
            ).fetchone()
            if row is None or row["tenant_id"] != scope.tenant_id:
                raise BookingNotFoundError("Reservation draft not found.")

            # 3. Verify HMAC-SHA256 signature & stored token hash (constant-time)
            claims = self._verify_token(confirmation_token)
            provided_hash = hashlib.sha256(confirmation_token.strip().encode("utf-8")).hexdigest()
            if not hmac.compare_digest(provided_hash, str(row["token_hash"])):
                raise BookingAuthError("Confirmation token does not match reservation draft.")

            if (
                claims.get("draft_id") != row["draft_id"]
                or claims.get("tenant_id") != scope.tenant_id
                or claims.get("venue_id") != row["venue_id"]
                or int(claims.get("party_size", -1)) != int(row["party_size"])
            ):
                raise BookingAuthError("Confirmation token claims mismatch.")

            # 4. Enforce TTL expiry before confirming
            now_ts = time.time()
            exp_ts = float(claims.get("exp", 0.0))
            if now_ts >= exp_ts:
                if row["status"] == "draft":
                    conn.execute(
                        "UPDATE reservations SET status = 'expired' WHERE draft_id = ?",
                        (clean_draft_id,),
                    )
                    conn.commit()
                raise BookingExpiredError(
                    "Reservation draft has expired. Please request a fresh table hold."
                )

            if row["status"] == "confirmed":
                raise BookingConflictError("Reservation draft is already confirmed.")
            if row["status"] != "draft":
                raise BookingConflictError(
                    f"Reservation draft cannot be confirmed from status '{row['status']}'."
                )

            final_guest_name = (
                guest_name.strip()[:120]
                if guest_name is not None and guest_name.strip()
                else str(row["guest_name"] or "Guest")
            )
            final_guest_email = (
                guest_email.strip()[:160]
                if guest_email is not None
                else str(row["guest_email"] or "")
            )
            final_guest_phone = (
                guest_phone.strip()[:40]
                if guest_phone is not None
                else str(row["guest_phone"] or "")
            )
            final_dietary = (
                dietary_notes.strip()[:500]
                if dietary_notes is not None
                else str(row["dietary_notes"] or "")
            )
            final_special = (
                special_requests.strip()[:500]
                if special_requests is not None
                else str(row["special_requests"] or "")
            )

            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    UPDATE reservations
                    SET status = 'confirmed',
                        idempotency_key = ?,
                        guest_name = ?,
                        guest_email = ?,
                        guest_phone = ?,
                        dietary_notes = ?,
                        special_requests = ?
                    WHERE draft_id = ? AND tenant_id = ? AND status = 'draft'
                    """,
                    (
                        clean_idem,
                        final_guest_name,
                        final_guest_email,
                        final_guest_phone,
                        final_dietary,
                        final_special,
                        clean_draft_id,
                        scope.tenant_id,
                    ),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise

            confirmed_row = conn.execute(
                "SELECT * FROM reservations WHERE draft_id = ?",
                (clean_draft_id,),
            ).fetchone()

        assert confirmed_row is not None
        return self._build_receipt(scope, confirmed_row, idempotent_replay=False)

    def _build_receipt(
        self,
        scope: TenantScope,
        row: Any,
        *,
        idempotent_replay: bool,
    ) -> dict[str, Any]:
        venue = self._store.get_venue(scope, row["venue_id"])
        tenant_cfg = self._store.get_tenant_config(scope)
        policies = tenant_cfg.policies if tenant_cfg and isinstance(tenant_cfg.policies, dict) else {}
        cancellation_policy = (
            str(policies.get("cancellation", "")).strip()
            or (venue.booking_policy if venue else "")
            or "Standard venue cancellation policy applies."
        )
        code_hash = hashlib.sha256(str(row["draft_id"]).encode("utf-8")).hexdigest()[:8].upper()
        return {
            "confirmation_code": f"CNS-{code_hash}",
            "draft_id": row["draft_id"],
            "status": row["status"],
            "idempotency_key": row["idempotency_key"],
            "idempotent_replay": idempotent_replay,
            "tenant_id": row["tenant_id"],
            "venue_id": row["venue_id"],
            "venue_name": venue.name if venue else row["venue_id"],
            "city": venue.city if venue else "",
            "party_size": int(row["party_size"]),
            "date_iso": row["date_iso"],
            "time_slot": row["time_slot"],
            "guest_name": row["guest_name"],
            "guest_email": row["guest_email"],
            "dietary_notes": row["dietary_notes"],
            "special_requests": row["special_requests"],
            "cancellation_policy": cancellation_policy,
        }

    def count_reservations(self, scope: TenantScope, status: str | None = None) -> int:
        """Count reservations strictly within ``scope`` (optionally filtered by status)."""
        with self._store._connect() as conn:
            if status is not None:
                row = conn.execute(
                    "SELECT COUNT(*) FROM reservations WHERE tenant_id = ? AND status = ?",
                    (scope.tenant_id, status),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*) FROM reservations WHERE tenant_id = ?",
                    (scope.tenant_id,),
                ).fetchone()
        return int(row[0]) if row else 0
