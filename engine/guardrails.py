"""Zero-Trust guardrails: input sanitization, rate limiter, SSRF URL validator, Brand Mode CompetitorLeakGuard, and HMAC-SHA256 HITL BookingService."""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import ipaddress
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import threading
import time
import unicodedata
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping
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

_ANSI_ESCAPE_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|[@-Z\\-_])")
_BIDI_CONTROL_RE = re.compile(r"[\u202a-\u202e\u2066-\u2069\u200e\u200f\u061c]")
_CONTROL_CHARS_NO_NL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_CONTROL_CHARS_ALL_RE = re.compile(r"[\x00-\x1f\x7f]")

_INVISIBLE_LEAK_RE = re.compile(
    r"[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180e\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff\uffa0]"
)

# Common Cyrillic and Greek homoglyphs mapped to Latin ASCII for anti-evasion leak scanning
_CONFUSABLES_TABLE = str.maketrans(
    {
        # Cyrillic uppercase
        "\u0410": "A",  # А
        "\u0412": "B",  # В
        "\u0421": "C",  # С
        "\u0415": "E",  # Е
        "\u041d": "H",  # Н
        "\u0406": "I",  # І
        "\u0408": "J",  # Ј
        "\u041a": "K",  # К
        "\u041c": "M",  # М
        "\u041e": "O",  # О
        "\u0420": "P",  # Р
        "\u0405": "S",  # Ѕ
        "\u0422": "T",  # Т
        "\u0425": "X",  # Х
        "\u0423": "Y",  # У
        # Cyrillic lowercase
        "\u0430": "a",  # а
        "\u0432": "b",  # в
        "\u0441": "c",  # с
        "\u0501": "d",  # ԁ
        "\u0435": "e",  # е
        "\u0261": "g",  # ɡ
        "\u04bb": "h",  # һ
        "\u0456": "i",  # і
        "\u0457": "i",  # ї
        "\u0458": "j",  # ј
        "\u043a": "k",  # к
        "\u043c": "m",  # м
        "\u043d": "h",  # н
        "\u043e": "o",  # о
        "\u0440": "p",  # р
        "\u0455": "s",  # ѕ
        "\u0442": "t",  # т
        "\u0443": "y",  # у
        "\u0445": "x",  # х
        # Greek uppercase & lowercase
        "\u0391": "A",  # Α
        "\u0392": "B",  # Β
        "\u0395": "E",  # Ε
        "\u0396": "Z",  # Ζ
        "\u0397": "H",  # Η
        "\u0399": "I",  # Ι
        "\u039a": "K",  # Κ
        "\u039c": "M",  # Μ
        "\u039d": "N",  # Ν
        "\u039f": "O",  # Ο
        "\u03a1": "P",  # Ρ
        "\u03a4": "T",  # Τ
        "\u03a5": "Y",  # Υ
        "\u03a7": "X",  # Χ
        "\u03b1": "a",  # α
        "\u03b2": "b",  # β
        "\u03b5": "e",  # ε
        "\u03b9": "i",  # ι
        "\u03ba": "k",  # κ
        "\u03bc": "m",  # μ
        "\u03bd": "v",  # ν
        "\u03bf": "o",  # ο
        "\u03c1": "p",  # ρ
        "\u03c4": "t",  # τ
        "\u03c5": "u",  # υ
        "\u03c7": "x",  # χ
    }
)

MAX_ACTIVE_DRAFTS_PER_TENANT = 500
MAX_TOTAL_RESERVATIONS = 5000
_IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_PRUNE_INTERVAL_SECONDS = 30.0


# ---------------------------------------------------------------------------
# 0. Input Sanitization & Per-IP Sliding-Window Rate Limiter
# ---------------------------------------------------------------------------


def sanitize_text_input(
    text: str,
    *,
    max_length: int | None = None,
    preserve_newlines: bool = False,
) -> str:
    """Strip ANSI escape sequences, Unicode bidi overrides, and control characters."""
    if not isinstance(text, str):
        return ""
    cleaned = _ANSI_ESCAPE_RE.sub("", text)
    cleaned = _BIDI_CONTROL_RE.sub("", cleaned)
    if preserve_newlines:
        cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
        cleaned = _CONTROL_CHARS_NO_NL_RE.sub("", cleaned)
    else:
        cleaned = _CONTROL_CHARS_ALL_RE.sub(" ", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned)
    cleaned = cleaned.strip()
    if max_length is not None and len(cleaned) > max_length:
        cleaned = cleaned[:max_length].rstrip()
    return cleaned


def _has_forbidden_control_chars(text: str) -> bool:
    """Return True if ``text`` contains null bytes, control chars, ANSI escapes, or bidi overrides."""
    return bool(
        _ANSI_ESCAPE_RE.search(text)
        or _BIDI_CONTROL_RE.search(text)
        or _CONTROL_CHARS_ALL_RE.search(text)
    )


def extract_client_ip(
    headers: Mapping[str, str],
    client_host: str | None = None,
    *,
    trusted_proxy_hops: int | None = None,
) -> str:
    """Extract client IP using rightmost untrusted hop from ``X-Forwarded-For``.

    Never trusts index ``0`` when behind a reverse proxy (prevents XFF spoofing).
    """
    if trusted_proxy_hops is None:
        raw_hops = os.environ.get("TRUSTED_PROXY_HOPS", "1").strip()
        try:
            hops_count = max(0, int(raw_hops))
        except ValueError:
            hops_count = 1
    else:
        hops_count = max(0, int(trusted_proxy_hops))

    xff = ""
    for k, v in headers.items():
        if k.lower() == "x-forwarded-for":
            xff = v
            break

    if hops_count > 0 and xff:
        hops = [part.strip() for part in xff.split(",") if part.strip()]
        if hops:
            target_idx = max(0, len(hops) - hops_count)
            return hops[target_idx][:64]

    return (client_host or "unknown").strip()[:64] or "unknown"


class SlidingWindowRateLimiter:
    """Thread-safe per-key sliding-window rate limiter with bounded LRU/TTL bucket eviction."""

    def __init__(
        self,
        *,
        max_keys: int = 10000,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if max_keys < 1:
            raise ValueError("max_keys must be >= 1.")
        self._max_keys = int(max_keys)
        self._clock: Callable[[], float] = clock if clock is not None else time.monotonic
        self._lock = threading.Lock()
        self._buckets: OrderedDict[str, tuple[float, deque[float]]] = OrderedDict()

    @property
    def size(self) -> int:
        with self._lock:
            return len(self._buckets)

    def clear(self) -> None:
        with self._lock:
            self._buckets.clear()

    def allow(
        self,
        key: str,
        *,
        limit: int,
        window_seconds: float = 60.0,
    ) -> tuple[bool, int, int]:
        """Evaluate rate limit for ``key``.

        Returns ``(allowed, remaining, retry_after_seconds)``.
        """
        now = self._clock()
        cutoff = now - float(window_seconds)

        with self._lock:
            entry = self._buckets.get(key)
            if entry is not None:
                _, dq = entry
                while dq and dq[0] <= cutoff:
                    dq.popleft()
                self._buckets.move_to_end(key)
            else:
                # Prune expired oldest buckets before enforcing hard max_keys LRU cap
                if len(self._buckets) >= self._max_keys:
                    stale_keys: list[str] = []
                    for k, (bucket_win, bdq) in self._buckets.items():
                        b_cut = now - bucket_win
                        while bdq and bdq[0] <= b_cut:
                            bdq.popleft()
                        if not bdq:
                            stale_keys.append(k)
                        if len(self._buckets) - len(stale_keys) < self._max_keys:
                            break
                    for sk in stale_keys:
                        self._buckets.pop(sk, None)
                    while len(self._buckets) >= self._max_keys:
                        self._buckets.popitem(last=False)

                dq = deque()
                self._buckets[key] = (float(window_seconds), dq)

            if len(dq) >= limit:
                retry_after = max(1, math.ceil((dq[0] + float(window_seconds)) - now))
                self._buckets[key] = (float(window_seconds), dq)
                return False, 0, retry_after

            dq.append(now)
            self._buckets[key] = (float(window_seconds), dq)
            remaining = max(0, int(limit) - len(dq))
            return True, remaining, 0


# ---------------------------------------------------------------------------
# 1. SSRF URL Guard
# ---------------------------------------------------------------------------


def validate_provider_url(url: str, *, allow_loopback: bool = True) -> str:
    """Validate an outbound LLM/embedding provider URL against SSRF vectors.

    Permits ``http`` and ``https`` only; blocks embedded credentials, cloud metadata
    endpoints (``169.254.169.254``, ``metadata.google.internal``, ``::ffff:169.254.169.254``),
    link-local (``169.254.*``, ``fe80::/10``), IPv6 ULA (``fd00::/8``, ``fc00::/7``),
    unspecified/reserved/multicast addresses, and (when ``allow_loopback=False``)
    loopback and RFC1918/private addresses.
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

    # Inspect numeric IPv4/IPv6 literals (including IPv4-mapped IPv6 such as ::ffff:169.254.169.254)
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None

    if ip is not None:
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped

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
            or (not allow_loopback and ip.is_private)
        ):
            raise ValueError(f"SSRF blocked: forbidden network address '{host}'.")

    return cleaned


# ---------------------------------------------------------------------------
# 2. Brand Mode Competitor-Leak Guard
# ---------------------------------------------------------------------------


def _normalize_for_leak_scan(text: str) -> tuple[str, str]:
    """Normalize text for anti-evasion competitor leak scanning.

    Strips invisible/zero-width/soft-hyphen/bidi chars, applies NFKC, folds common
    Cyrillic/Greek homoglyphs, strips combining diacritics via NFKD, normalizes
    ``&`` -> `` and ``, and lowercases.

    Returns ``(pre_punct, spaced)`` where ``pre_punct`` retains punctuation/spaces
    for boundary-aware obfuscation matching (e.g. ``B.e.n.u``, ``Single Thread``)
    and ``spaced`` collapses non-alphanumerics to single spaces.
    """
    s = _INVISIBLE_LEAK_RE.sub("", text)
    s = unicodedata.normalize("NFKC", s)
    s = s.translate(_CONFUSABLES_TABLE)
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.replace("&", " and ")
    s = s.lower()
    spaced = re.sub(r"[^a-z0-9]+", " ", s).strip()
    return s, spaced


class CompetitorLeakGuard:
    """Deterministic anti-evasion output & input leak firewall for Mode 2 Brand Concierge tenants."""

    def __init__(self, store: SQLiteRestaurantStore) -> None:
        self._store = store
        self._cache: dict[str, list[tuple[str, re.Pattern[str], re.Pattern[str] | None]]] = {}

    def invalidate(self) -> None:
        self._cache.clear()

    def _get_patterns(
        self, scope: TenantScope
    ) -> list[tuple[str, re.Pattern[str], re.Pattern[str] | None]]:
        if scope.mode != "brand" and not scope.locked:
            return []
        if scope.tenant_id in self._cache:
            return self._cache[scope.tenant_id]

        competitor_names = self._store.get_competitor_names_for_scope(scope)
        own_cfg = self._store.get_tenant_config(scope)
        own_venues = self._store.list_venues(scope)

        own_protected_spaced: set[str] = set()
        if own_cfg and own_cfg.name:
            _, own_norm = _normalize_for_leak_scan(own_cfg.name)
            if own_norm:
                own_protected_spaced.add(own_norm)
        for v in own_venues:
            for own_text in (v.name, v.city, v.region):
                if own_text:
                    _, norm_own = _normalize_for_leak_scan(own_text)
                    if norm_own:
                        own_protected_spaced.add(norm_own)
            if "—" in v.name:
                _, prefix_norm = _normalize_for_leak_scan(v.name.split("—", 1)[0])
                if prefix_norm:
                    own_protected_spaced.add(prefix_norm)

        terms: list[tuple[str, str]] = []
        seen_spaced: set[str] = set()
        for raw_name in competitor_names:
            candidates = [raw_name.strip()]
            # Also block base brand prefix (e.g., "Ember & Vine" from "Ember & Vine — St. Helena Estate")
            if "—" in raw_name:
                candidates.append(raw_name.split("—", 1)[0].strip())
            elif " - " in raw_name:
                candidates.append(raw_name.split(" - ", 1)[0].strip())

            for term in candidates:
                if not term or len(term) < 3:
                    continue
                _, norm_spaced = _normalize_for_leak_scan(term)
                if not norm_spaced or len(norm_spaced) < 3 or norm_spaced in seen_spaced:
                    continue
                if norm_spaced in own_protected_spaced:
                    continue
                seen_spaced.add(norm_spaced)
                terms.append((term, norm_spaced))

        # Match longest normalized names first
        terms.sort(key=lambda item: len(item[1]), reverse=True)
        compiled: list[tuple[str, re.Pattern[str], re.Pattern[str] | None]] = []
        for orig_term, norm_spaced in terms:
            words = norm_spaced.split()
            spaced_pat = re.compile(
                r"(?<!\w)" + r"\s+".join(re.escape(w) for w in words) + r"(?!\w)"
            )
            compact = "".join(words)
            # Boundary-aware separator-evasion pattern (catches B.e.n.u, B-e-n-u, Single Thread, etc.
            # while never false-positiving inside longer words like "be nut-free" or "no pairing")
            obf_pat: re.Pattern[str] | None = None
            if len(compact) >= 4 and len(compact) <= 40:
                obf_body = r"[^a-z0-9]{0,2}".join(re.escape(ch) for ch in compact)
                obf_pat = re.compile(rf"(?<![a-z0-9]){obf_body}(?![a-z0-9])")
            compiled.append((orig_term, spaced_pat, obf_pat))

        self._cache[scope.tenant_id] = compiled
        return compiled

    def find_competitor_mentions(self, scope: TenantScope, text: str) -> list[str]:
        """Return competitor venue/brand names detected in ``text`` under Brand Mode."""
        if not text or (scope.mode != "brand" and not scope.locked):
            return []
        pre_punct, spaced = _normalize_for_leak_scan(text)
        hits: list[str] = []
        for term, spaced_pat, obf_pat in self._get_patterns(scope):
            if spaced_pat.search(spaced) or (obf_pat is not None and obf_pat.search(pre_punct)):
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


class BookingLimitError(BookingError):
    """Raised when active draft or total reservation capacity limits are reached (429/503)."""

    def __init__(self, message: str, *, status_code: int = 429) -> None:
        super().__init__(message)
        self.status_code = int(status_code)


def _validate_booking_text(
    value: str,
    *,
    field_name: str,
    max_length: int,
    required: bool = False,
) -> str:
    """Validate and sanitize a booking text input, rejecting control chars and null bytes."""
    if not isinstance(value, str):
        raise BookingValidationError(f"{field_name} must be a string.")
    if _has_forbidden_control_chars(value):
        raise BookingValidationError(f"{field_name} contains forbidden control characters.")
    cleaned = value.strip()
    if required and not cleaned:
        raise BookingValidationError(f"{field_name} cannot be empty.")
    if len(cleaned) > max_length:
        raise BookingValidationError(
            f"{field_name} exceeds maximum length of {max_length} characters."
        )
    return cleaned


def _parse_requested_datetime(requested_at: str) -> tuple[str, str]:
    """Split a requested date/time hint into canonical ``(date_iso, time_slot)`` strings."""
    cleaned = _validate_booking_text(
        requested_at, field_name="requested_at", max_length=120, required=True
    )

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
        max_active_drafts_per_tenant: int = MAX_ACTIVE_DRAFTS_PER_TENANT,
        max_total_reservations: int = MAX_TOTAL_RESERVATIONS,
    ) -> None:
        self._store = store
        self._default_ttl = max(30, min(3600, int(default_ttl_seconds)))
        self._max_active_drafts_per_tenant = max(1, int(max_active_drafts_per_tenant))
        self._max_total_reservations = max(1, int(max_total_reservations))
        self._secret_key = self._resolve_secret(signing_secret)
        self._prune_lock = threading.Lock()
        self._last_prune_ts: float = 0.0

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

    def prune_expired_drafts(self, *, force: bool = False) -> int:
        """Delete expired reservation rows and stale draft holds past ``expires_at``."""
        now_ts = time.time()
        with self._prune_lock:
            if not force and (now_ts - self._last_prune_ts) < _PRUNE_INTERVAL_SECONDS:
                return 0
            self._last_prune_ts = now_ts

        now_iso = dt.datetime.fromtimestamp(now_ts, tz=dt.timezone.utc).isoformat(timespec="seconds")
        with self._store._connect() as conn:
            cur = conn.execute(
                """
                DELETE FROM reservations
                WHERE status = 'expired'
                   OR (status = 'draft' AND expires_at != '' AND expires_at < ?)
                """,
                (now_iso,),
            )
            deleted = int(cur.rowcount or 0)
            conn.commit()
        return deleted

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
        """Create a signed reservation draft strictly inside ``scope``.

        Never writes ``status='confirmed'``; requires explicit human confirmation via
        ``confirm_draft()``.
        """
        clean_venue_id = _validate_booking_text(
            venue_id, field_name="venue_id", max_length=128, required=True
        )
        venue = self._store.get_venue(scope, clean_venue_id)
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

        clean_guest_name = _validate_booking_text(
            guest_name, field_name="guest_name", max_length=120
        )
        clean_guest_email = _validate_booking_text(
            guest_email, field_name="guest_email", max_length=160
        )
        clean_guest_phone = _validate_booking_text(
            guest_phone, field_name="guest_phone", max_length=40
        )
        clean_dietary = _validate_booking_text(
            dietary_notes, field_name="dietary_notes", max_length=500
        )
        clean_special = _validate_booking_text(
            special_requests, field_name="special_requests", max_length=500
        )

        date_iso, time_slot = _parse_requested_datetime(requested_at)
        raw_ttl = self._default_ttl if ttl_seconds is None else int(ttl_seconds)
        ttl = max(30, min(3600, raw_ttl))

        # Auto-prune expired holds (throttled) and enforce bounded table capacity caps
        self.prune_expired_drafts(force=False)

        def _check_caps(conn: sqlite3.Connection) -> tuple[int, int]:
            tenant_drafts = int(
                conn.execute(
                    "SELECT COUNT(*) FROM reservations WHERE tenant_id = ? AND status = 'draft'",
                    (scope.tenant_id,),
                ).fetchone()[0]
            )
            total_rows = int(conn.execute("SELECT COUNT(*) FROM reservations").fetchone()[0])
            return tenant_drafts, total_rows

        with self._store._connect() as conn:
            tenant_drafts, total_rows = _check_caps(conn)

        if (
            tenant_drafts >= self._max_active_drafts_per_tenant
            or total_rows >= self._max_total_reservations
        ):
            self.prune_expired_drafts(force=True)
            with self._store._connect() as conn:
                tenant_drafts, total_rows = _check_caps(conn)
            if tenant_drafts >= self._max_active_drafts_per_tenant:
                raise BookingLimitError(
                    "Active table-hold capacity reached for this tenant. Please retry shortly.",
                    status_code=429,
                )
            if total_rows >= self._max_total_reservations:
                raise BookingLimitError(
                    "Reservation hold service is temporarily at capacity. Please retry shortly.",
                    status_code=503,
                )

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
                    clean_guest_name,
                    clean_guest_email,
                    clean_guest_phone,
                    clean_dietary,
                    clean_special,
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
            "guest_name": clean_guest_name,
            "dietary_notes": clean_dietary,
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
        """Confirm a signed draft hold with constant-time HMAC verification and atomic idempotency."""
        clean_draft_id = _validate_booking_text(
            draft_id, field_name="draft_id", max_length=64, required=True
        )
        clean_idem = _validate_booking_text(
            idempotency_key, field_name="idempotency_key", max_length=128, required=True
        )
        if not _IDEMPOTENCY_KEY_RE.fullmatch(clean_idem):
            raise BookingValidationError(
                "idempotency_key must match ^[A-Za-z0-9._:-]{1,128}$."
            )

        clean_guest_name = (
            _validate_booking_text(guest_name, field_name="guest_name", max_length=120)
            if guest_name is not None
            else None
        )
        clean_guest_email = (
            _validate_booking_text(guest_email, field_name="guest_email", max_length=160)
            if guest_email is not None
            else None
        )
        clean_guest_phone = (
            _validate_booking_text(guest_phone, field_name="guest_phone", max_length=40)
            if guest_phone is not None
            else None
        )
        clean_dietary = (
            _validate_booking_text(dietary_notes, field_name="dietary_notes", max_length=500)
            if dietary_notes is not None
            else None
        )
        clean_special = (
            _validate_booking_text(special_requests, field_name="special_requests", max_length=500)
            if special_requests is not None
            else None
        )

        with self._store._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                # 1. Check idempotency replay scoped strictly to tenant_id inside write lock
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
                    conn.rollback()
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
                provided_hash = hashlib.sha256(
                    confirmation_token.strip().encode("utf-8")
                ).hexdigest()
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
                            "UPDATE reservations SET status = 'expired' WHERE draft_id = ? AND tenant_id = ?",
                            (clean_draft_id, scope.tenant_id),
                        )
                        conn.commit()
                    else:
                        conn.rollback()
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
                    clean_guest_name
                    if clean_guest_name
                    else str(row["guest_name"] or "Guest")
                )
                final_guest_email = (
                    clean_guest_email
                    if clean_guest_email is not None
                    else str(row["guest_email"] or "")
                )
                final_guest_phone = (
                    clean_guest_phone
                    if clean_guest_phone is not None
                    else str(row["guest_phone"] or "")
                )
                final_dietary = (
                    clean_dietary
                    if clean_dietary is not None
                    else str(row["dietary_notes"] or "")
                )
                final_special = (
                    clean_special
                    if clean_special is not None
                    else str(row["special_requests"] or "")
                )

                try:
                    cur = conn.execute(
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
                except sqlite3.IntegrityError as exc:
                    raise BookingConflictError(
                        "Reservation confirmation conflicted with an existing idempotency key."
                    ) from exc

                if cur.rowcount != 1:
                    raise BookingConflictError("Reservation draft could not be confirmed.")

                conn.commit()
            except Exception:
                if conn.in_transaction:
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
