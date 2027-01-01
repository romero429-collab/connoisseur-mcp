"""SQLite FTS5 + NumPy hybrid restaurant store with server-locked TenantScope isolation."""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import logging
import math
import os
import re
import sqlite3
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import numpy as np

import data_loader
from store.base import RestaurantStore
from store.embeddings import Embedder, TfidfEmbedder
from store.models import (
    AllergenCheckResult,
    AllergenItemEntry,
    AllergenStatus,
    HybridSearchResult,
    MenuItemRecord,
    PrivateDiningRoom,
    ReviewRecord,
    ScoreBreakdown,
    SearchFilters,
    TenantConfig,
    TenantScope,
    VenueRecord,
)

logger = logging.getLogger("connoisseur.store.sqlite")

_PRICE_TIER_MAP: dict[str, int] = {
    "$": 1,
    "$$": 2,
    "$$$": 3,
    "$$$$": 4,
}

_ALLERGEN_ALIASES: dict[str, str] = {
    "gluten": "gluten",
    "wheat": "gluten",
    "celiac": "gluten",
    "nut": "nuts",
    "nuts": "nuts",
    "tree nut": "nuts",
    "tree nuts": "nuts",
    "peanut": "nuts",
    "peanuts": "nuts",
    "shellfish": "shellfish",
    "crustacean": "shellfish",
    "crustaceans": "shellfish",
    "mollusk": "shellfish",
    "mollusks": "shellfish",
    "dairy": "dairy",
    "milk": "dairy",
    "lactose": "dairy",
    "soy": "soy",
    "soya": "soy",
    "egg": "egg",
    "eggs": "egg",
    "sesame": "sesame",
}

_ALLERGEN_TO_FREE_TAG: dict[str, str] = {
    "gluten": "gluten_free",
    "nuts": "nut_free",
    "shellfish": "shellfish_free",
    "dairy": "dairy_free",
    "soy": "soy_free",
    "egg": "egg_free",
    "sesame": "sesame_free",
}

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS store_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tenants (
    tenant_id TEXT PRIMARY KEY,
    slug TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    mode TEXT NOT NULL CHECK(mode IN ('discovery', 'brand')),
    data_provenance TEXT NOT NULL,
    theme_json TEXT NOT NULL,
    persona TEXT NOT NULL,
    off_brand_refusal TEXT NOT NULL,
    policies_json TEXT NOT NULL,
    allergen_disclaimer TEXT NOT NULL,
    specials_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS restaurants (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    is_public INTEGER NOT NULL CHECK(is_public IN (0, 1)),
    name TEXT NOT NULL,
    city TEXT NOT NULL,
    region TEXT NOT NULL,
    neighborhood TEXT NOT NULL,
    cuisine TEXT NOT NULL,
    price_tier TEXT NOT NULL,
    price_level INTEGER NOT NULL CHECK(price_level BETWEEN 1 AND 4),
    rating REAL NOT NULL,
    lat REAL,
    lng REAL,
    vibes_json TEXT NOT NULL,
    signature_dishes_json TEXT NOT NULL,
    dietary_options_json TEXT NOT NULL,
    hours TEXT NOT NULL,
    description TEXT NOT NULL,
    booking_policy TEXT NOT NULL,
    data_provenance TEXT NOT NULL,
    narrative_text TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS restaurant_vibe_profiles (
    restaurant_id TEXT PRIMARY KEY REFERENCES restaurants(id) ON DELETE CASCADE,
    tenant_id TEXT NOT NULL,
    embedding_model TEXT NOT NULL,
    embedding_dim INTEGER NOT NULL,
    embedding_blob BLOB NOT NULL,
    vibe_tokens_json TEXT NOT NULL,
    corpus_text TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS menu_items (
    id TEXT PRIMARY KEY,
    venue_id TEXT NOT NULL REFERENCES restaurants(id) ON DELETE CASCADE,
    tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    category TEXT NOT NULL,
    description TEXT NOT NULL,
    price_usd REAL,
    dietary_tags_json TEXT NOT NULL,
    is_signature INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS allergen_matrix (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    menu_item_id TEXT NOT NULL REFERENCES menu_items(id) ON DELETE CASCADE,
    venue_id TEXT NOT NULL REFERENCES restaurants(id) ON DELETE CASCADE,
    tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    allergen TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('safe', 'contains', 'trace_risk', 'unknown')),
    notes TEXT NOT NULL DEFAULT '',
    UNIQUE(menu_item_id, allergen)
);

CREATE TABLE IF NOT EXISTS private_dining_rooms (
    id TEXT PRIMARY KEY,
    venue_id TEXT NOT NULL REFERENCES restaurants(id) ON DELETE CASCADE,
    tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    min_guests INTEGER NOT NULL,
    max_guests INTEGER NOT NULL,
    min_spend_usd REAL NOT NULL,
    av_capabilities_json TEXT NOT NULL,
    rules TEXT NOT NULL,
    description TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    venue_id TEXT REFERENCES restaurants(id) ON DELETE CASCADE,
    tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    restaurant_name TEXT NOT NULL,
    rating REAL,
    critic_summary TEXT NOT NULL,
    atmosphere_notes TEXT NOT NULL,
    must_order_json TEXT NOT NULL,
    best_for_json TEXT NOT NULL,
    augmented_insights TEXT NOT NULL,
    diner_highlights_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reservations (
    draft_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    venue_id TEXT NOT NULL REFERENCES restaurants(id) ON DELETE CASCADE,
    idempotency_key TEXT,
    party_size INTEGER NOT NULL,
    date_iso TEXT NOT NULL,
    time_slot TEXT NOT NULL,
    guest_name TEXT NOT NULL,
    guest_email TEXT NOT NULL DEFAULT '',
    guest_phone TEXT NOT NULL DEFAULT '',
    dietary_notes TEXT NOT NULL DEFAULT '',
    special_requests TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK(status IN ('draft', 'confirmed', 'cancelled', 'expired')),
    token_hash TEXT NOT NULL DEFAULT '',
    expires_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    UNIQUE(tenant_id, idempotency_key)
);

CREATE VIRTUAL TABLE IF NOT EXISTS restaurants_fts USING fts5(
    restaurant_id UNINDEXED,
    tenant_id UNINDEXED,
    name,
    city,
    region,
    neighborhood,
    cuisine,
    vibes,
    signature_dishes,
    description,
    narrative_text,
    review_text,
    tokenize='porter unicode61'
);

CREATE INDEX IF NOT EXISTS idx_restaurants_tenant_public ON restaurants(tenant_id, is_public);
CREATE INDEX IF NOT EXISTS idx_menu_items_tenant_venue ON menu_items(tenant_id, venue_id);
CREATE INDEX IF NOT EXISTS idx_allergen_tenant_allergen ON allergen_matrix(tenant_id, allergen, venue_id);
CREATE INDEX IF NOT EXISTS idx_pdr_tenant_venue ON private_dining_rooms(tenant_id, venue_id);
CREATE INDEX IF NOT EXISTS idx_reviews_tenant ON reviews(tenant_id);
CREATE INDEX IF NOT EXISTS idx_reservations_tenant_status ON reservations(tenant_id, status);
CREATE INDEX IF NOT EXISTS idx_reservations_expires_at ON reservations(status, expires_at);
"""


def _now_utc_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.strip().lower()).strip("-")
    return slug or "venue"


def _normalize_tag(tag: str) -> str:
    cleaned = re.sub(r"[\s\-]+", "_", tag.strip().lower())
    return re.sub(r"[^a-z0-9_]+", "", cleaned).strip("_")


def normalize_allergen(allergen: str) -> str:
    """Normalize an allergen name to its canonical key (e.g. 'tree nuts' -> 'nuts')."""
    cleaned = re.sub(r"\s+", " ", allergen.strip().lower())
    if not cleaned:
        raise ValueError("allergen cannot be empty.")
    if len(cleaned) > 100:
        raise ValueError("allergen exceeds maximum length of 100 characters.")
    if cleaned in _ALLERGEN_ALIASES:
        return _ALLERGEN_ALIASES[cleaned]
    return _normalize_tag(cleaned)


def _price_tier_to_level(price_tier: str) -> int:
    clean = price_tier.strip()
    if clean in _PRICE_TIER_MAP:
        return _PRICE_TIER_MAP[clean]
    dollar_count = clean.count("$")
    if 1 <= dollar_count <= 4:
        return dollar_count
    return 3


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Compute great-circle Haversine distance in kilometers between two WGS84 points."""
    earth_radius_km = 6371.0088
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lng2 - lng1)
    a = (
        math.sin(d_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2.0) ** 2
    )
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))
    return earth_radius_km * c


def _sanitize_fts5_query(query: str) -> str:
    """Build a safe FTS5 OR-query from alphanumeric tokens (immune to FTS5 operator injection)."""
    _, tokens = data_loader._tokenize_vibe(query)
    safe_tokens = [re.sub(r"[^a-z0-9]", "", t.lower()) for t in tokens]
    safe_tokens = [t for t in safe_tokens if len(t) >= 2]
    if not safe_tokens:
        raw = [t for t in re.findall(r"[a-z0-9]+", query.lower()) if len(t) >= 2]
        safe_tokens = list(dict.fromkeys(raw))
    if not safe_tokens:
        return ""
    return " OR ".join(f'"{tok}"' for tok in safe_tokens[:24])


def _scope_sql(scope: TenantScope, table_alias: str = "r") -> tuple[str, list[Any]]:
    """Build the mandatory tenant-isolation SQL predicate and bind parameters."""
    if scope.mode == "brand" or scope.locked:
        return f"{table_alias}.tenant_id = ?", [scope.tenant_id]
    return f"{table_alias}.is_public = 1", []


def _resolve_db_path(explicit_path: str | Path | None = None) -> str:
    """Resolve SQLite DB path safely, falling back to temp dir if target directory is read-only."""
    raw: str | Path | None = explicit_path
    if raw is None:
        env_path = os.environ.get("CONNOISSEUR_DB_PATH", "").strip()
        if env_path:
            raw = env_path
        else:
            raw = data_loader.PROJECT_ROOT / "data" / "connoisseur.db"

    raw_str = str(raw).strip()
    if "\x00" in raw_str:
        raise ValueError("Invalid database path: null byte detected.")
    if raw_str == ":memory:":
        return ":memory:"

    candidate = Path(raw_str)
    if not candidate.is_absolute():
        candidate = (data_loader.PROJECT_ROOT / candidate).resolve()
    else:
        candidate = candidate.resolve()

    if _can_open_sqlite_rw(candidate):
        return str(candidate)

    fallback = Path(tempfile.gettempdir()) / "connoisseur.db"
    logger.warning(
        "SQLite path '%s' is not writable; falling back to '%s'.",
        candidate,
        fallback,
    )
    return str(fallback)


def _can_open_sqlite_rw(path: Path) -> bool:
    """Check whether ``path`` can be opened read-write by SQLite without leaving stray files."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        existed = path.exists()
        conn = sqlite3.connect(str(path), timeout=2.0)
        try:
            conn.execute("PRAGMA quick_check;")
            if not existed:
                conn.execute("CREATE TABLE IF NOT EXISTS _probe (x INT);")
                conn.execute("DROP TABLE _probe;")
                conn.commit()
        finally:
            conn.close()
        if not existed and path.exists() and path.stat().st_size == 0:
            with contextlib.suppress(OSError):
                path.unlink()
        return True
    except (OSError, sqlite3.OperationalError):
        return False


class SQLiteRestaurantStore(RestaurantStore):
    """Production SQLite FTS5 + NumPy hybrid restaurant store with strict TenantScope enforcement."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        data_dir: str | Path | None = None,
        embedder: Embedder | None = None,
        auto_seed: bool = True,
    ) -> None:
        self.data_dir: Path = data_loader.get_data_dir(data_dir)
        self.db_path: str = _resolve_db_path(db_path)
        self._is_memory: bool = self.db_path == ":memory:"
        self._memory_conn: sqlite3.Connection | None = None
        self._embedder: Embedder = embedder if embedder is not None else TfidfEmbedder(dim=384)

        if self._is_memory:
            self._memory_conn = self._create_connection()

        self._init_schema()
        if auto_seed:
            self._ensure_seeded_and_loaded()
        else:
            self._load_embedder_state_if_present()

    def _create_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        if not self._is_memory:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
        return conn

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        if self._is_memory:
            assert self._memory_conn is not None
            yield self._memory_conn
            return
        conn = self._create_connection()
        try:
            yield conn
        finally:
            conn.close()

    def close(self) -> None:
        """Close persistent in-memory SQLite connection if open."""
        if self._memory_conn is not None:
            self._memory_conn.close()
            self._memory_conn = None

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(_SCHEMA_SQL)
            # Migrate legacy global idempotency_key UNIQUE constraint to tenant-scoped UNIQUE(tenant_id, idempotency_key)
            tbl = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'reservations'"
            ).fetchone()
            if tbl and "idempotency_key TEXT UNIQUE" in str(tbl["sql"]):
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    conn.execute("ALTER TABLE reservations RENAME TO _reservations_legacy;")
                    conn.execute(
                        """
                        CREATE TABLE reservations (
                            draft_id TEXT PRIMARY KEY,
                            tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
                            venue_id TEXT NOT NULL REFERENCES restaurants(id) ON DELETE CASCADE,
                            idempotency_key TEXT,
                            party_size INTEGER NOT NULL,
                            date_iso TEXT NOT NULL,
                            time_slot TEXT NOT NULL,
                            guest_name TEXT NOT NULL,
                            guest_email TEXT NOT NULL DEFAULT '',
                            guest_phone TEXT NOT NULL DEFAULT '',
                            dietary_notes TEXT NOT NULL DEFAULT '',
                            special_requests TEXT NOT NULL DEFAULT '',
                            status TEXT NOT NULL CHECK(status IN ('draft', 'confirmed', 'cancelled', 'expired')),
                            token_hash TEXT NOT NULL DEFAULT '',
                            expires_at TEXT NOT NULL DEFAULT '',
                            created_at TEXT NOT NULL,
                            UNIQUE(tenant_id, idempotency_key)
                        );
                        """
                    )
                    conn.execute(
                        """
                        INSERT INTO reservations
                        SELECT draft_id, tenant_id, venue_id, idempotency_key,
                               party_size, date_iso, time_slot, guest_name,
                               guest_email, guest_phone, dietary_notes, special_requests,
                               status, token_hash, expires_at, created_at
                        FROM _reservations_legacy;
                        """
                    )
                    conn.execute("DROP TABLE _reservations_legacy;")
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_reservations_tenant_status ON reservations(tenant_id, status);"
                    )
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_reservations_expires_at ON reservations(status, expires_at);"
                    )
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
            else:
                conn.commit()

    def _load_embedder_state_if_present(self) -> bool:
        if not isinstance(self._embedder, TfidfEmbedder):
            return True
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM store_meta WHERE key = ?",
                ("embedder_state",),
            ).fetchone()
        if row is None:
            return False
        try:
            state = json.loads(row["value"])
            self._embedder = TfidfEmbedder.from_state(state)
            return self._embedder.is_fitted
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            return False

    def _ensure_seeded_and_loaded(self) -> None:
        with self._connect() as conn:
            count_row = conn.execute("SELECT COUNT(*) AS cnt FROM restaurants").fetchone()
            venue_count = int(count_row["cnt"]) if count_row else 0
        if venue_count == 0 or not self._load_embedder_state_if_present():
            self.rebuild_index()

    # ------------------------------------------------------------------
    # Seeding & Index Building
    # ------------------------------------------------------------------

    def _load_tenant_files(self) -> list[dict[str, Any]]:
        tenants_dir = (self.data_dir / "tenants").resolve()
        if not tenants_dir.is_relative_to(self.data_dir) or not tenants_dir.is_dir():
            return []
        payloads: list[dict[str, Any]] = []
        for path in sorted(tenants_dir.glob("*.json")):
            rel_name = f"tenants/{path.name}"
            parsed = data_loader.read_json_safe(rel_name, data_dir=self.data_dir)
            if isinstance(parsed, dict) and parsed.get("tenant_id"):
                payloads.append(parsed)
        return payloads

    def rebuild_index(self) -> dict[str, int]:
        """Idempotently seed all tenants, venues, menus, allergens, PDRs, reviews, FTS5, and embeddings."""
        public_restaurants = data_loader.load_restaurants(data_dir=self.data_dir)
        public_reviews = data_loader.load_reviews(data_dir=self.data_dir)
        raw_map_text = data_loader.load_culinary_map_text(data_dir=self.data_dir)
        map_sections = data_loader.parse_culinary_map_sections(raw_map_text)
        tenant_payloads = self._load_tenant_files()

        # Ensure public_discovery tenant exists even if tenants/ is minimal
        if not any(t.get("tenant_id") == "public_discovery" for t in tenant_payloads):
            tenant_payloads.insert(
                0,
                {
                    "tenant_id": "public_discovery",
                    "slug": "public-discovery",
                    "name": "Connoisseur AI Discovery",
                    "mode": "discovery",
                    "data_provenance": "catalog",
                    "theme": {},
                    "persona": "California dining concierge.",
                    "off_brand_refusal": "",
                    "policies": {},
                    "allergen_disclaimer": (
                        "Confirm all severe allergies directly with the restaurant prior to dining."
                    ),
                    "specials": [],
                    "locations": [],
                },
            )

        # Index public reviews by normalized restaurant name
        public_review_by_name: dict[str, dict[str, Any]] = {}
        for rev in public_reviews:
            norm = data_loader.normalize_name(rev["restaurant_name"])
            public_review_by_name[norm] = rev

        tenant_rows: list[tuple[Any, ...]] = []
        venue_rows: list[tuple[Any, ...]] = []
        menu_rows: list[tuple[Any, ...]] = []
        allergen_rows: list[tuple[Any, ...]] = []
        pdr_rows: list[tuple[Any, ...]] = []
        review_rows: list[tuple[Any, ...]] = []
        fts_rows: list[tuple[Any, ...]] = []
        corpus_entries: list[tuple[str, str, list[str], str]] = []

        for t_data in tenant_payloads:
            t_id = str(t_data["tenant_id"]).strip()
            t_slug = str(t_data.get("slug") or t_id.replace("_", "-")).strip()
            t_name = str(t_data.get("name") or t_id).strip()
            t_mode = str(t_data.get("mode") or "discovery").strip()
            t_prov = str(t_data.get("data_provenance") or "catalog").strip()
            tenant_rows.append(
                (
                    t_id,
                    t_slug,
                    t_name,
                    t_mode,
                    t_prov,
                    json.dumps(t_data.get("theme", {}), ensure_ascii=False),
                    str(t_data.get("persona", "")).strip(),
                    str(t_data.get("off_brand_refusal", "")).strip(),
                    json.dumps(t_data.get("policies", {}), ensure_ascii=False),
                    str(t_data.get("allergen_disclaimer", "")).strip(),
                    json.dumps(t_data.get("specials", []), ensure_ascii=False),
                )
            )

            # Brand tenant locations
            for loc in t_data.get("locations", []):
                if not isinstance(loc, dict):
                    continue
                v_name = str(loc.get("name", "")).strip()
                if not v_name:
                    continue
                v_id = str(loc.get("id") or _slugify(v_name)).strip()
                v_city = str(loc.get("city", "")).strip()
                v_region = str(loc.get("region", "")).strip()
                v_neighborhood = str(loc.get("neighborhood", "")).strip()
                v_cuisine = str(loc.get("cuisine", "")).strip()
                v_price_tier = str(loc.get("price_tier", "$$$")).strip()
                v_price_level = _price_tier_to_level(v_price_tier)
                v_rating = float(loc.get("rating", 4.7))
                v_lat = float(loc["lat"]) if loc.get("lat") is not None else None
                v_lng = float(loc["lng"]) if loc.get("lng") is not None else None
                v_vibes = [str(v).strip() for v in loc.get("vibes", []) if str(v).strip()]
                v_dishes = [
                    str(d).strip() for d in loc.get("signature_dishes", []) if str(d).strip()
                ]
                v_dietary = [
                    _normalize_tag(str(d))
                    for d in loc.get("dietary_options", [])
                    if str(d).strip()
                ]
                v_hours = str(loc.get("hours", "")).strip()
                v_desc = str(loc.get("description", "")).strip()
                v_policy = str(loc.get("booking_policy", "")).strip()
                v_prov = str(loc.get("data_provenance") or t_prov).strip()
                v_narrative = str(loc.get("narrative_text") or v_desc).strip()
                is_public = 1 if t_mode == "discovery" else 0

                venue_rows.append(
                    (
                        v_id,
                        t_id,
                        is_public,
                        v_name,
                        v_city,
                        v_region,
                        v_neighborhood,
                        v_cuisine,
                        v_price_tier,
                        v_price_level,
                        v_rating,
                        v_lat,
                        v_lng,
                        json.dumps(v_vibes, ensure_ascii=False),
                        json.dumps(v_dishes, ensure_ascii=False),
                        json.dumps(v_dietary, ensure_ascii=False),
                        v_hours,
                        v_desc,
                        v_policy,
                        v_prov,
                        v_narrative,
                    )
                )

                menu_names_for_corpus: list[str] = []
                for item in loc.get("menu_items", []):
                    if not isinstance(item, dict) or not item.get("name"):
                        continue
                    m_id = str(item.get("id") or _slugify(f"{v_id}-{item['name']}")).strip()
                    m_name = str(item["name"]).strip()
                    m_cat = str(item.get("category", "")).strip()
                    m_desc = str(item.get("description", "")).strip()
                    m_price = float(item["price_usd"]) if item.get("price_usd") is not None else None
                    m_tags = [
                        _normalize_tag(str(x))
                        for x in item.get("dietary_tags", [])
                        if str(x).strip()
                    ]
                    m_sig = 1 if item.get("is_signature") else 0
                    menu_names_for_corpus.append(f"{m_name} {m_desc}")
                    menu_rows.append(
                        (
                            m_id,
                            v_id,
                            t_id,
                            m_name,
                            m_cat,
                            m_desc,
                            m_price,
                            json.dumps(m_tags, ensure_ascii=False),
                            m_sig,
                        )
                    )
                    raw_allergens = item.get("allergens", {})
                    if isinstance(raw_allergens, dict):
                        for a_key, a_val in raw_allergens.items():
                            norm_a = normalize_allergen(str(a_key))
                            if isinstance(a_val, dict):
                                a_status = str(a_val.get("status", "unknown")).strip().lower()
                                a_notes = str(a_val.get("notes", "")).strip()
                            else:
                                a_status = str(a_val).strip().lower()
                                a_notes = ""
                            if a_status not in ("safe", "contains", "trace_risk", "unknown"):
                                a_status = "unknown"
                            allergen_rows.append(
                                (m_id, v_id, t_id, norm_a, a_status, a_notes)
                            )

                for pdr in loc.get("private_dining_rooms", []):
                    if not isinstance(pdr, dict) or not pdr.get("name"):
                        continue
                    p_id = str(pdr.get("id") or _slugify(f"{v_id}-{pdr['name']}")).strip()
                    pdr_rows.append(
                        (
                            p_id,
                            v_id,
                            t_id,
                            str(pdr["name"]).strip(),
                            int(pdr.get("min_guests", 8)),
                            int(pdr.get("max_guests", 24)),
                            float(pdr.get("min_spend_usd", 0.0)),
                            json.dumps(pdr.get("av_capabilities", []), ensure_ascii=False),
                            str(pdr.get("rules", "")).strip(),
                            str(pdr.get("description", "")).strip(),
                        )
                    )

                review_text_blob = ""
                rev = loc.get("review")
                if isinstance(rev, dict):
                    rev_must = [str(x).strip() for x in rev.get("must_order", []) if str(x).strip()]
                    rev_best = [str(x).strip() for x in rev.get("best_for", []) if str(x).strip()]
                    rev_high = [
                        str(x).strip() for x in rev.get("diner_highlights", []) if str(x).strip()
                    ]
                    rev_summary = str(rev.get("critic_summary", "")).strip()
                    rev_atmo = str(rev.get("atmosphere_notes", "")).strip()
                    rev_aug = str(rev.get("augmented_insights", "")).strip()
                    rev_rating = (
                        float(rev["rating"]) if rev.get("rating") is not None else v_rating
                    )
                    review_rows.append(
                        (
                            v_id,
                            t_id,
                            v_name,
                            rev_rating,
                            rev_summary,
                            rev_atmo,
                            json.dumps(rev_must, ensure_ascii=False),
                            json.dumps(rev_best, ensure_ascii=False),
                            rev_aug,
                            json.dumps(rev_high, ensure_ascii=False),
                        )
                    )
                    review_text_blob = " ".join(
                        [rev_summary, rev_atmo, rev_aug, " ".join(rev_best), " ".join(rev_high)]
                    )

                fts_rows.append(
                    (
                        v_id,
                        t_id,
                        v_name,
                        v_city,
                        v_region,
                        v_neighborhood,
                        v_cuisine,
                        " ".join(v_vibes),
                        " ".join(v_dishes),
                        v_desc,
                        v_narrative,
                        review_text_blob,
                    )
                )
                corpus_doc = " ".join(
                    [
                        v_name,
                        v_city,
                        v_region,
                        v_neighborhood,
                        v_cuisine,
                        " ".join(v_vibes),
                        " ".join(v_vibes),  # Boost vibes gently in semantic corpus
                        " ".join(v_dishes),
                        v_desc,
                        v_narrative,
                        review_text_blob,
                        " ".join(menu_names_for_corpus),
                    ]
                )
                corpus_entries.append((v_id, t_id, v_vibes, corpus_doc))

        # Seed public discovery catalog venues from data/restaurants.json
        for rest in public_restaurants:
            v_name = rest["name"]
            v_id = str(rest.get("id") or _slugify(v_name)).strip()
            v_city = rest.get("city", "")
            v_region = rest.get("region", "")
            v_neighborhood = str(rest.get("neighborhood", "")).strip()
            v_cuisine = rest.get("cuisine", "")
            v_price_tier = rest.get("price_tier", "$$$")
            v_price_level = _price_tier_to_level(v_price_tier)
            norm_name = data_loader.normalize_name(v_name)
            matched_rev = public_review_by_name.get(norm_name)
            if rest.get("rating") is not None:
                v_rating = float(rest["rating"])
            elif matched_rev and matched_rev.get("rating") is not None:
                v_rating = float(matched_rev["rating"])
            else:
                v_rating = 4.7
            v_lat = float(rest["lat"]) if rest.get("lat") is not None else None
            v_lng = float(rest["lng"]) if rest.get("lng") is not None else None
            v_vibes = list(rest.get("vibes", []))
            v_dishes = list(rest.get("signature_dishes", []))
            v_dietary = [
                _normalize_tag(str(d))
                for d in rest.get("dietary_options", [])
                if str(d).strip()
            ]
            v_hours = rest.get("hours", "")
            v_desc = rest.get("description", "")
            v_policy = str(rest.get("booking_policy", "")).strip()
            v_prov = str(rest.get("data_provenance") or "catalog").strip()
            v_narrative = (
                map_sections.get(norm_name)
                or map_sections.get(data_loader._normalize_compact(v_name))
                or v_desc
            )

            venue_rows.append(
                (
                    v_id,
                    "public_discovery",
                    1,
                    v_name,
                    v_city,
                    v_region,
                    v_neighborhood,
                    v_cuisine,
                    v_price_tier,
                    v_price_level,
                    v_rating,
                    v_lat,
                    v_lng,
                    json.dumps(v_vibes, ensure_ascii=False),
                    json.dumps(v_dishes, ensure_ascii=False),
                    json.dumps(v_dietary, ensure_ascii=False),
                    v_hours,
                    v_desc,
                    v_policy,
                    v_prov,
                    v_narrative,
                )
            )

            review_text_blob = ""
            if matched_rev:
                review_rows.append(
                    (
                        v_id,
                        "public_discovery",
                        matched_rev["restaurant_name"],
                        float(matched_rev["rating"])
                        if matched_rev.get("rating") is not None
                        else v_rating,
                        matched_rev.get("critic_summary", ""),
                        matched_rev.get("atmosphere_notes", ""),
                        json.dumps(matched_rev.get("must_order", []), ensure_ascii=False),
                        json.dumps(matched_rev.get("best_for", []), ensure_ascii=False),
                        matched_rev.get("augmented_insights", ""),
                        json.dumps(matched_rev.get("diner_highlights", []), ensure_ascii=False),
                    )
                )
                review_text_blob = " ".join(
                    [
                        matched_rev.get("critic_summary", ""),
                        matched_rev.get("atmosphere_notes", ""),
                        matched_rev.get("augmented_insights", ""),
                        " ".join(matched_rev.get("best_for", [])),
                        " ".join(matched_rev.get("diner_highlights", [])),
                    ]
                )

            fts_rows.append(
                (
                    v_id,
                    "public_discovery",
                    v_name,
                    v_city,
                    v_region,
                    v_neighborhood,
                    v_cuisine,
                    " ".join(v_vibes),
                    " ".join(v_dishes),
                    v_desc,
                    v_narrative,
                    review_text_blob,
                )
            )
            corpus_doc = " ".join(
                [
                    v_name,
                    v_city,
                    v_region,
                    v_neighborhood,
                    v_cuisine,
                    " ".join(v_vibes),
                    " ".join(v_vibes),
                    " ".join(v_dishes),
                    v_desc,
                    v_narrative,
                    review_text_blob,
                ]
            )
            corpus_entries.append((v_id, "public_discovery", v_vibes, corpus_doc))

        # Fit embedder on complete venue corpus so IDF & vectors are deterministic
        corpus_docs = [entry[3] for entry in corpus_entries]
        if isinstance(self._embedder, TfidfEmbedder):
            self._embedder.fit(corpus_docs)
        vectors = self._embedder.embed_texts(corpus_docs)

        vibe_profile_rows: list[tuple[Any, ...]] = []
        for idx, (v_id, t_id, v_vibes, corpus_doc) in enumerate(corpus_entries):
            vec = vectors[idx].astype(np.float32, copy=False)
            vibe_tokens = sorted(
                {
                    tok
                    for tag in v_vibes
                    for tok in data_loader.normalize_name(tag).split()
                    if len(tok) >= 2
                }
            )
            vibe_profile_rows.append(
                (
                    v_id,
                    t_id,
                    self._embedder.model_id,
                    int(vec.shape[0]),
                    vec.tobytes(),
                    json.dumps(vibe_tokens, ensure_ascii=False),
                    corpus_doc,
                )
            )

        now_iso = _now_utc_iso()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute("DELETE FROM allergen_matrix;")
                conn.execute("DELETE FROM menu_items;")
                conn.execute("DELETE FROM private_dining_rooms;")
                conn.execute("DELETE FROM reviews;")
                conn.execute("DELETE FROM restaurant_vibe_profiles;")
                conn.execute("DELETE FROM restaurants_fts;")
                conn.execute("DELETE FROM restaurants;")
                conn.execute("DELETE FROM tenants;")

                conn.executemany(
                    """
                    INSERT INTO tenants (
                        tenant_id, slug, name, mode, data_provenance,
                        theme_json, persona, off_brand_refusal,
                        policies_json, allergen_disclaimer, specials_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    tenant_rows,
                )
                conn.executemany(
                    """
                    INSERT INTO restaurants (
                        id, tenant_id, is_public, name, city, region, neighborhood,
                        cuisine, price_tier, price_level, rating, lat, lng,
                        vibes_json, signature_dishes_json, dietary_options_json,
                        hours, description, booking_policy, data_provenance, narrative_text
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    venue_rows,
                )
                conn.executemany(
                    """
                    INSERT INTO restaurant_vibe_profiles (
                        restaurant_id, tenant_id, embedding_model, embedding_dim,
                        embedding_blob, vibe_tokens_json, corpus_text
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    vibe_profile_rows,
                )
                conn.executemany(
                    """
                    INSERT INTO menu_items (
                        id, venue_id, tenant_id, name, category, description,
                        price_usd, dietary_tags_json, is_signature
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    menu_rows,
                )
                conn.executemany(
                    """
                    INSERT INTO allergen_matrix (
                        menu_item_id, venue_id, tenant_id, allergen, status, notes
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    allergen_rows,
                )
                conn.executemany(
                    """
                    INSERT INTO private_dining_rooms (
                        id, venue_id, tenant_id, name, min_guests, max_guests,
                        min_spend_usd, av_capabilities_json, rules, description
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    pdr_rows,
                )
                conn.executemany(
                    """
                    INSERT INTO reviews (
                        venue_id, tenant_id, restaurant_name, rating, critic_summary,
                        atmosphere_notes, must_order_json, best_for_json,
                        augmented_insights, diner_highlights_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    review_rows,
                )
                conn.executemany(
                    """
                    INSERT INTO restaurants_fts (
                        restaurant_id, tenant_id, name, city, region, neighborhood,
                        cuisine, vibes, signature_dishes, description, narrative_text, review_text
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    fts_rows,
                )

                meta_entries = [
                    ("schema_version", "2.0.0", now_iso),
                    ("embedding_model", self._embedder.model_id, now_iso),
                    ("embedding_dim", str(self._embedder.dim), now_iso),
                    ("seeded_at", now_iso, now_iso),
                ]
                if isinstance(self._embedder, TfidfEmbedder):
                    meta_entries.append(
                        (
                            "embedder_state",
                            json.dumps(self._embedder.to_state(), ensure_ascii=False),
                            now_iso,
                        )
                    )
                conn.executemany(
                    """
                    INSERT INTO store_meta (key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value = excluded.value,
                        updated_at = excluded.updated_at
                    """,
                    meta_entries,
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise

        return {
            "tenants": len(tenant_rows),
            "restaurants": len(venue_rows),
            "vibe_profiles": len(vibe_profile_rows),
            "menu_items": len(menu_rows),
            "allergen_rows": len(allergen_rows),
            "private_dining_rooms": len(pdr_rows),
            "reviews": len(review_rows),
            "fts_rows": len(fts_rows),
        }

    def get_stats(self) -> dict[str, Any]:
        """Return database table counts and index metadata for inspection/verification."""
        with self._connect() as conn:
            stats: dict[str, Any] = {
                "db_path": self.db_path,
                "tenants": conn.execute("SELECT COUNT(*) FROM tenants").fetchone()[0],
                "restaurants": conn.execute("SELECT COUNT(*) FROM restaurants").fetchone()[0],
                "public_restaurants": conn.execute(
                    "SELECT COUNT(*) FROM restaurants WHERE is_public = 1"
                ).fetchone()[0],
                "brand_restaurants": conn.execute(
                    "SELECT COUNT(*) FROM restaurants WHERE is_public = 0"
                ).fetchone()[0],
                "vibe_profiles": conn.execute(
                    "SELECT COUNT(*) FROM restaurant_vibe_profiles"
                ).fetchone()[0],
                "menu_items": conn.execute("SELECT COUNT(*) FROM menu_items").fetchone()[0],
                "allergen_rows": conn.execute(
                    "SELECT COUNT(*) FROM allergen_matrix"
                ).fetchone()[0],
                "private_dining_rooms": conn.execute(
                    "SELECT COUNT(*) FROM private_dining_rooms"
                ).fetchone()[0],
                "reviews": conn.execute("SELECT COUNT(*) FROM reviews").fetchone()[0],
                "fts_rows": conn.execute("SELECT COUNT(*) FROM restaurants_fts").fetchone()[0],
            }
            meta_rows = conn.execute(
                "SELECT key, value FROM store_meta WHERE key != ?",
                ("embedder_state",),
            ).fetchall()
            stats["meta"] = {r["key"]: r["value"] for r in meta_rows}
        return stats

    # ------------------------------------------------------------------
    # Row Mappers
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_tenant(row: sqlite3.Row) -> TenantConfig:
        return TenantConfig(
            tenant_id=row["tenant_id"],
            slug=row["slug"],
            name=row["name"],
            mode=row["mode"],
            data_provenance=row["data_provenance"],
            theme=json.loads(row["theme_json"]),
            persona=row["persona"],
            off_brand_refusal=row["off_brand_refusal"],
            policies=json.loads(row["policies_json"]),
            allergen_disclaimer=row["allergen_disclaimer"],
            specials=json.loads(row["specials_json"]),
        )

    @staticmethod
    def _row_to_venue(row: sqlite3.Row) -> VenueRecord:
        return VenueRecord(
            id=row["id"],
            tenant_id=row["tenant_id"],
            is_public=bool(row["is_public"]),
            name=row["name"],
            city=row["city"],
            region=row["region"],
            neighborhood=row["neighborhood"],
            cuisine=row["cuisine"],
            price_tier=row["price_tier"],
            price_level=int(row["price_level"]),
            rating=float(row["rating"]),
            lat=float(row["lat"]) if row["lat"] is not None else None,
            lng=float(row["lng"]) if row["lng"] is not None else None,
            vibes=json.loads(row["vibes_json"]),
            signature_dishes=json.loads(row["signature_dishes_json"]),
            dietary_options=json.loads(row["dietary_options_json"]),
            hours=row["hours"],
            description=row["description"],
            booking_policy=row["booking_policy"],
            data_provenance=row["data_provenance"],
            narrative_text=row["narrative_text"],
        )

    @staticmethod
    def _row_to_review(row: sqlite3.Row) -> ReviewRecord:
        return ReviewRecord(
            id=int(row["id"]),
            venue_id=row["venue_id"],
            tenant_id=row["tenant_id"],
            restaurant_name=row["restaurant_name"],
            rating=float(row["rating"]) if row["rating"] is not None else None,
            critic_summary=row["critic_summary"],
            atmosphere_notes=row["atmosphere_notes"],
            must_order=json.loads(row["must_order_json"]),
            best_for=json.loads(row["best_for_json"]),
            augmented_insights=row["augmented_insights"],
            diner_highlights=json.loads(row["diner_highlights_json"]),
        )

    # ------------------------------------------------------------------
    # Tenant & Venue Queries (Strictly TenantScope-Fenced)
    # ------------------------------------------------------------------

    def get_tenant_config(self, scope: TenantScope) -> TenantConfig | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM tenants WHERE tenant_id = ?",
                (scope.tenant_id,),
            ).fetchone()
        return self._row_to_tenant(row) if row is not None else None

    def resolve_tenant_by_slug(self, slug: str) -> TenantConfig | None:
        clean = slug.strip().lower()
        if not clean or len(clean) > 64:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM tenants WHERE LOWER(slug) = ? OR LOWER(tenant_id) = ?",
                (clean, clean),
            ).fetchone()
        return self._row_to_tenant(row) if row is not None else None

    def list_venues(
        self, scope: TenantScope, region: str = "", cuisine: str = ""
    ) -> list[VenueRecord]:
        clean_region = data_loader._validate_optional_filter(region, "region")
        clean_cuisine = data_loader._validate_optional_filter(cuisine, "cuisine")
        scope_clause, params = _scope_sql(scope, "r")

        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT r.* FROM restaurants r WHERE {scope_clause} ORDER BY LOWER(r.name) ASC",
                params,
            ).fetchall()

        venues = [self._row_to_venue(r) for r in rows]
        norm_region = data_loader.normalize_name(clean_region)
        norm_cuisine = data_loader.normalize_name(clean_cuisine)

        filtered: list[VenueRecord] = []
        for venue in venues:
            if norm_region:
                haystack_loc = (
                    f"{data_loader.normalize_name(venue.region)} "
                    f"{data_loader.normalize_name(venue.city)} "
                    f"{data_loader.normalize_name(venue.neighborhood)}"
                )
                if norm_region not in haystack_loc:
                    continue
            if norm_cuisine:
                haystack_cuisine = data_loader.normalize_name(venue.cuisine)
                if norm_cuisine not in haystack_cuisine:
                    continue
            filtered.append(venue)
        return filtered

    def get_venue(self, scope: TenantScope, venue_id: str) -> VenueRecord | None:
        clean_id = venue_id.strip()
        if not clean_id or len(clean_id) > 128:
            return None
        scope_clause, scope_params = _scope_sql(scope, "r")
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT r.* FROM restaurants r WHERE r.id = ? AND {scope_clause}",
                [clean_id, *scope_params],
            ).fetchone()
        return self._row_to_venue(row) if row is not None else None

    def find_venue_by_name(
        self, scope: TenantScope, name_query: str
    ) -> tuple[str | None, list[VenueRecord]]:
        cleaned = data_loader.validate_query(name_query, field_name="restaurant_name")
        venues = self.list_venues(scope)
        records = [{"name": v.name, "_venue": v} for v in venues]
        match_type, matched = data_loader._match_ranked_records(
            cleaned, records, name_field="name"
        )
        return match_type, [m["_venue"] for m in matched]

    # ------------------------------------------------------------------
    # 3-Stage Hybrid Search (Stage 1 SQL Hard Constraints -> Stage 2 Blend -> Stage 3 Tie-Break)
    # ------------------------------------------------------------------

    def search_hybrid(
        self,
        scope: TenantScope,
        query: str,
        filters: SearchFilters | None = None,
        limit: int = 10,
    ) -> list[HybridSearchResult]:
        if not isinstance(query, str):
            raise ValueError("query must be a string.")
        clean_query = query.strip()
        if len(clean_query) > data_loader.MAX_QUERY_LENGTH:
            raise ValueError(
                f"query exceeds maximum allowed length of {data_loader.MAX_QUERY_LENGTH} characters."
            )

        clamped_limit = max(1, min(50, int(limit)))
        active_filters = filters or SearchFilters()

        # ---------------- Stage 1: SQL Hard-Constraint Pre-Filter ----------------
        scope_clause, params = _scope_sql(scope, "r")
        where_clauses: list[str] = [scope_clause]

        if active_filters.max_price is not None:
            where_clauses.append("r.price_level <= ?")
            params.append(int(active_filters.max_price))
        if active_filters.min_price is not None:
            where_clauses.append("r.price_level >= ?")
            params.append(int(active_filters.min_price))
        if active_filters.price_tiers:
            clean_tiers = [t.strip() for t in active_filters.price_tiers if t.strip()]
            if clean_tiers:
                placeholders = ", ".join("?" for _ in clean_tiers)
                where_clauses.append(f"r.price_tier IN ({placeholders})")
                params.extend(clean_tiers)

        if active_filters.city and active_filters.city.strip():
            where_clauses.append("LOWER(r.city) LIKE ?")
            params.append(f"%{active_filters.city.strip().lower()}%")

        if active_filters.region and active_filters.region.strip():
            reg_like = f"%{active_filters.region.strip().lower()}%"
            where_clauses.append("(LOWER(r.region) LIKE ? OR LOWER(r.city) LIKE ?)")
            params.extend([reg_like, reg_like])

        if active_filters.cuisines:
            clean_cuisines = [c.strip().lower() for c in active_filters.cuisines if c.strip()]
            if clean_cuisines:
                or_parts = " OR ".join("LOWER(r.cuisine) LIKE ?" for _ in clean_cuisines)
                where_clauses.append(f"({or_parts})")
                params.extend(f"%{c}%" for c in clean_cuisines)

        for raw_diet in active_filters.dietary_required:
            norm_diet = _normalize_tag(raw_diet)
            if not norm_diet:
                continue
            where_clauses.append(
                """
                EXISTS (
                    SELECT 1 FROM json_each(r.dietary_options_json) je
                    WHERE LOWER(REPLACE(REPLACE(je.value, '-', '_'), ' ', '_')) = ?
                )
                """
            )
            params.append(norm_diet)

        for raw_allergen in active_filters.allergen_exclude:
            if not raw_allergen or not raw_allergen.strip():
                continue
            norm_a = normalize_allergen(raw_allergen)
            free_tag = _ALLERGEN_TO_FREE_TAG.get(norm_a, f"{norm_a}_free")
            # Deterministic zero-trust safety:
            # 1) If venue has allergen_matrix rows for this allergen, it MUST have >= 1 'safe' item
            #    (NEVER treating 'unknown', 'trace_risk', or 'contains' as safe).
            # 2) If venue has NO allergen_matrix rows for this allergen, it MUST explicitly declare
            #    the matching '*_free' dietary certification.
            where_clauses.append(
                """
                (
                    EXISTS (
                        SELECT 1 FROM allergen_matrix am
                        WHERE am.venue_id = r.id
                          AND LOWER(am.allergen) = ?
                          AND am.status = 'safe'
                    )
                    OR (
                        NOT EXISTS (
                            SELECT 1 FROM allergen_matrix am2
                            WHERE am2.venue_id = r.id
                              AND LOWER(am2.allergen) = ?
                        )
                        AND EXISTS (
                            SELECT 1 FROM json_each(r.dietary_options_json) je
                            WHERE LOWER(REPLACE(REPLACE(je.value, '-', '_'), ' ', '_')) = ?
                        )
                    )
                )
                """
            )
            params.extend([norm_a, norm_a, free_tag])

        sql = f"""
            SELECT r.*, p.embedding_blob, p.embedding_dim
            FROM restaurants r
            JOIN restaurant_vibe_profiles p ON p.restaurant_id = r.id
            WHERE {' AND '.join(where_clauses)}
        """

        with self._connect() as conn:
            stage1_rows = conn.execute(sql, params).fetchall()

        if not stage1_rows:
            return []

        # Haversine distance calculation & hard radius_km pre-filter
        has_coords = active_filters.user_lat is not None and active_filters.user_lng is not None
        candidates: list[tuple[sqlite3.Row, VenueRecord, float | None]] = []
        for row in stage1_rows:
            venue = self._row_to_venue(row)
            dist_km: float | None = None
            if has_coords:
                assert active_filters.user_lat is not None and active_filters.user_lng is not None
                if venue.lat is not None and venue.lng is not None:
                    dist_km = round(
                        haversine_km(
                            active_filters.user_lat,
                            active_filters.user_lng,
                            venue.lat,
                            venue.lng,
                        ),
                        2,
                    )
                if active_filters.radius_km is not None:
                    if dist_km is None or dist_km > active_filters.radius_km:
                        continue
            candidates.append((row, venue, dist_km))

        if not candidates:
            return []

        # ---------------- Stage 2: Blended Scoring on Filtered Candidates Only ----------------
        candidate_ids = [venue.id for _, venue, _ in candidates]
        fts_scores: dict[str, float] = {}
        fts_query = _sanitize_fts5_query(clean_query) if clean_query else ""

        if fts_query:
            placeholders = ", ".join("?" for _ in candidate_ids)
            with self._connect() as conn:
                try:
                    fts_rows = conn.execute(
                        f"""
                        SELECT restaurant_id, bm25(restaurants_fts) AS raw_bm25
                        FROM restaurants_fts
                        WHERE restaurants_fts MATCH ?
                          AND restaurant_id IN ({placeholders})
                        """,
                        [fts_query, *candidate_ids],
                    ).fetchall()
                except sqlite3.OperationalError:
                    fts_rows = []
            # SQLite FTS5 bm25() returns negative scores (more negative = stronger match)
            raw_pos = {
                r["restaurant_id"]: max(0.0, -float(r["raw_bm25"])) for r in fts_rows
            }
            max_fts = max(raw_pos.values(), default=0.0)
            if max_fts > 0.0:
                fts_scores = {vid: val / max_fts for vid, val in raw_pos.items()}

        q_vec = self._embedder.embed_query(clean_query) if clean_query else None
        norm_phrase, query_tokens = (
            data_loader._tokenize_vibe(clean_query) if clean_query else ("", [])
        )

        scored_results: list[HybridSearchResult] = []
        for row, venue, dist_km in candidates:
            # 1) Semantic cosine similarity
            semantic_cos = 0.0
            if q_vec is not None and row["embedding_blob"] is not None:
                doc_vec = np.frombuffer(row["embedding_blob"], dtype=np.float32)
                if doc_vec.shape[0] == q_vec.shape[0]:
                    semantic_cos = float(np.clip(float(np.dot(q_vec, doc_vec)), 0.0, 1.0))

            # 2) Normalized FTS5 BM25 score
            fts5_norm = float(fts_scores.get(venue.id, 0.0))

            # 3) Vibe tag overlap
            vibe_overlap = 0.0
            if query_tokens and venue.vibes:
                norm_tags = [data_loader.normalize_name(v) for v in venue.vibes]
                matched_toks = 0
                for tok in query_tokens:
                    if any(
                        tok == tag or tok in tag.split() or (len(tok) >= 4 and tok in tag)
                        for tag in norm_tags
                    ):
                        matched_toks += 1
                vibe_overlap = matched_toks / len(query_tokens)
                if norm_phrase and any(norm_phrase in tag for tag in norm_tags):
                    vibe_overlap = min(1.0, vibe_overlap + 0.25)

            # 4) Rating component
            rating_norm = min(max(venue.rating, 0.0), 5.0) / 5.0

            # 5) Small proximity bonus when coordinates provided
            proximity_bonus = 0.0
            if dist_km is not None:
                proximity_bonus = 0.05 * (1.0 / (1.0 + dist_km / 25.0))

            total_score = (
                0.40 * semantic_cos
                + 0.30 * fts5_norm
                + 0.20 * vibe_overlap
                + 0.10 * rating_norm
                + proximity_bonus
            )

            excerpt = data_loader._extract_narrative_excerpt(
                section_text=venue.narrative_text,
                description=venue.description,
                terms=query_tokens,
            )

            scored_results.append(
                HybridSearchResult(
                    venue_id=venue.id,
                    name=venue.name,
                    city=venue.city,
                    region=venue.region,
                    neighborhood=venue.neighborhood,
                    cuisine=venue.cuisine,
                    price_tier=venue.price_tier,
                    rating=venue.rating,
                    lat=venue.lat,
                    lng=venue.lng,
                    distance_km=dist_km,
                    dietary_options=venue.dietary_options,
                    vibes=venue.vibes,
                    signature_dishes=venue.signature_dishes,
                    hours=venue.hours,
                    narrative_excerpt=excerpt,
                    data_provenance=venue.data_provenance,
                    score=round(total_score, 4),
                    score_breakdown=ScoreBreakdown(
                        semantic=round(semantic_cos, 4),
                        fts5=round(fts5_norm, 4),
                        vibe_overlap=round(vibe_overlap, 4),
                        rating=round(rating_norm, 4),
                        proximity_bonus=round(proximity_bonus, 4),
                        total=round(total_score, 4),
                    ),
                )
            )

        # ---------------- Stage 3: Deterministic Tie-Breaking ----------------
        scored_results.sort(
            key=lambda item: (-round(item.score_breakdown.total, 6), -item.rating, item.name.lower())
        )
        return scored_results[:clamped_limit]

    # ------------------------------------------------------------------
    # Menu, Deterministic Allergen Safety, Private Dining & Reviews
    # ------------------------------------------------------------------

    def get_menu_items(
        self,
        scope: TenantScope,
        venue_id: str | None = None,
        category: str = "",
        dietary_tag: str = "",
    ) -> list[MenuItemRecord]:
        if venue_id is not None and venue_id.strip():
            if self.get_venue(scope, venue_id.strip()) is None:
                return []

        scope_clause, params = _scope_sql(scope, "r")
        where = [scope_clause]
        if venue_id is not None and venue_id.strip():
            where.append("m.venue_id = ?")
            params.append(venue_id.strip())
        if category and category.strip():
            where.append("LOWER(m.category) LIKE ?")
            params.append(f"%{category.strip().lower()}%")
        if dietary_tag and dietary_tag.strip():
            norm_tag = _normalize_tag(dietary_tag)
            where.append(
                """
                EXISTS (
                    SELECT 1 FROM json_each(m.dietary_tags_json) je
                    WHERE LOWER(REPLACE(REPLACE(je.value, '-', '_'), ' ', '_')) = ?
                )
                """
            )
            params.append(norm_tag)

        with self._connect() as conn:
            item_rows = conn.execute(
                f"""
                SELECT m.*, r.name AS venue_name
                FROM menu_items m
                JOIN restaurants r ON r.id = m.venue_id
                WHERE {' AND '.join(where)}
                ORDER BY LOWER(r.name) ASC, m.is_signature DESC, LOWER(m.name) ASC
                """,
                params,
            ).fetchall()

            if not item_rows:
                return []

            item_ids = [row["id"] for row in item_rows]
            placeholders = ", ".join("?" for _ in item_ids)
            allergen_rows = conn.execute(
                f"""
                SELECT menu_item_id, allergen, status
                FROM allergen_matrix
                WHERE menu_item_id IN ({placeholders})
                """,
                item_ids,
            ).fetchall()

        allergens_by_item: dict[str, dict[str, AllergenStatus]] = {}
        for a_row in allergen_rows:
            allergens_by_item.setdefault(a_row["menu_item_id"], {})[a_row["allergen"]] = a_row[
                "status"
            ]

        return [
            MenuItemRecord(
                id=row["id"],
                venue_id=row["venue_id"],
                venue_name=row["venue_name"],
                tenant_id=row["tenant_id"],
                name=row["name"],
                category=row["category"],
                description=row["description"],
                price_usd=float(row["price_usd"]) if row["price_usd"] is not None else None,
                dietary_tags=json.loads(row["dietary_tags_json"]),
                is_signature=bool(row["is_signature"]),
                allergens=allergens_by_item.get(row["id"], {}),
            )
            for row in item_rows
        ]

    def check_allergen_matrix(
        self,
        scope: TenantScope,
        allergen: str,
        venue_id: str | None = None,
    ) -> AllergenCheckResult:
        norm_allergen = normalize_allergen(allergen)
        tenant_cfg = self.get_tenant_config(scope)
        disclaimer = (
            tenant_cfg.allergen_disclaimer
            if tenant_cfg and tenant_cfg.allergen_disclaimer
            else "Always confirm severe allergies directly with the restaurant kitchen before ordering."
        )

        clean_venue_id = venue_id.strip() if venue_id and venue_id.strip() else None
        if clean_venue_id is not None:
            if self.get_venue(scope, clean_venue_id) is None:
                return AllergenCheckResult(
                    tenant_id=scope.tenant_id,
                    allergen=norm_allergen,
                    venue_id=clean_venue_id,
                    allergen_disclaimer=disclaimer,
                    total_items_checked=0,
                )

        scope_clause, scope_params = _scope_sql(scope, "r")
        where = [scope_clause]
        params: list[Any] = [norm_allergen, *scope_params]
        if clean_venue_id is not None:
            where.append("m.venue_id = ?")
            params.append(clean_venue_id)

        # LEFT JOIN ensures any menu item lacking an explicit allergen row defaults to 'unknown'
        # and is NEVER coerced to 'safe'.
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT
                    m.id AS menu_item_id,
                    m.name AS menu_item_name,
                    m.venue_id AS venue_id,
                    r.name AS venue_name,
                    m.category AS category,
                    COALESCE(am.status, 'unknown') AS status,
                    COALESCE(am.notes, 'Allergen status unverified; confirm directly with chef.') AS notes
                FROM menu_items m
                JOIN restaurants r ON r.id = m.venue_id
                LEFT JOIN allergen_matrix am
                    ON am.menu_item_id = m.id AND LOWER(am.allergen) = ?
                WHERE {' AND '.join(where)}
                ORDER BY LOWER(r.name) ASC, LOWER(m.name) ASC
                """,
                params,
            ).fetchall()

        safe_items: list[AllergenItemEntry] = []
        contains_items: list[AllergenItemEntry] = []
        trace_items: list[AllergenItemEntry] = []
        unknown_items: list[AllergenItemEntry] = []

        for row in rows:
            raw_status = str(row["status"]).strip().lower()
            status: AllergenStatus = (
                raw_status
                if raw_status in ("safe", "contains", "trace_risk", "unknown")
                else "unknown"
            )
            entry = AllergenItemEntry(
                menu_item_id=row["menu_item_id"],
                menu_item_name=row["menu_item_name"],
                venue_id=row["venue_id"],
                venue_name=row["venue_name"],
                category=row["category"],
                status=status,
                notes=row["notes"],
            )
            if status == "safe":
                safe_items.append(entry)
            elif status == "contains":
                contains_items.append(entry)
            elif status == "trace_risk":
                trace_items.append(entry)
            else:
                unknown_items.append(entry)

        return AllergenCheckResult(
            tenant_id=scope.tenant_id,
            allergen=norm_allergen,
            venue_id=clean_venue_id,
            safe=safe_items,
            contains=contains_items,
            trace_risk=trace_items,
            unknown=unknown_items,
            allergen_disclaimer=disclaimer,
            total_items_checked=len(rows),
        )

    def get_private_dining_rooms(
        self,
        scope: TenantScope,
        venue_id: str | None = None,
        min_guests: int | None = None,
    ) -> list[PrivateDiningRoom]:
        clean_venue_id = venue_id.strip() if venue_id and venue_id.strip() else None
        if clean_venue_id is not None:
            if self.get_venue(scope, clean_venue_id) is None:
                return []

        scope_clause, params = _scope_sql(scope, "r")
        where = [scope_clause]
        if clean_venue_id is not None:
            where.append("p.venue_id = ?")
            params.append(clean_venue_id)
        if min_guests is not None:
            where.append("p.max_guests >= ?")
            params.append(int(min_guests))

        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT p.*, r.name AS venue_name
                FROM private_dining_rooms p
                JOIN restaurants r ON r.id = p.venue_id
                WHERE {' AND '.join(where)}
                ORDER BY LOWER(r.name) ASC, p.max_guests ASC
                """,
                params,
            ).fetchall()

        return [
            PrivateDiningRoom(
                id=row["id"],
                venue_id=row["venue_id"],
                venue_name=row["venue_name"],
                tenant_id=row["tenant_id"],
                name=row["name"],
                min_guests=int(row["min_guests"]),
                max_guests=int(row["max_guests"]),
                min_spend_usd=float(row["min_spend_usd"]),
                av_capabilities=json.loads(row["av_capabilities_json"]),
                rules=row["rules"],
                description=row["description"],
            )
            for row in rows
        ]

    def find_review(
        self, scope: TenantScope, restaurant_name: str
    ) -> tuple[str | None, ReviewRecord | None, list[str]]:
        cleaned = data_loader.validate_query(restaurant_name, field_name="restaurant_name")
        scope_clause, params = _scope_sql(scope, "r")

        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT rev.*
                FROM reviews rev
                JOIN restaurants r ON r.id = rev.venue_id
                WHERE {scope_clause}
                ORDER BY LOWER(rev.restaurant_name) ASC
                """,
                params,
            ).fetchall()

        reviews = [self._row_to_review(row) for row in rows]
        available = [rev.restaurant_name for rev in reviews]
        records = [{"restaurant_name": rev.restaurant_name, "_review": rev} for rev in reviews]
        match_type, matched = data_loader._match_ranked_records(
            cleaned, records, name_field="restaurant_name"
        )
        if not matched or match_type is None:
            return None, None, available
        return match_type, matched[0]["_review"], available

    def get_competitor_names_for_scope(self, scope: TenantScope) -> list[str]:
        with self._connect() as conn:
            if scope.mode == "brand" or scope.locked:
                venue_rows = conn.execute(
                    "SELECT name FROM restaurants WHERE tenant_id != ? ORDER BY LOWER(name) ASC",
                    (scope.tenant_id,),
                ).fetchall()
                brand_rows = conn.execute(
                    "SELECT name FROM tenants WHERE tenant_id != ? AND mode = 'brand' ORDER BY LOWER(name) ASC",
                    (scope.tenant_id,),
                ).fetchall()
                names = [str(r["name"]) for r in venue_rows] + [str(r["name"]) for r in brand_rows]
                return list(dict.fromkeys(names))
            rows = conn.execute(
                "SELECT name FROM restaurants WHERE is_public = 0 ORDER BY LOWER(name) ASC"
            ).fetchall()
        return [str(r["name"]) for r in rows]

    def get_culinary_map_text(self, scope: TenantScope) -> str:
        if scope.mode == "discovery" and not scope.locked:
            return data_loader.load_culinary_map_text(data_dir=self.data_dir)
        # In Brand Mode, synthesize a strictly tenant-scoped narrative guide (0% competitor leak)
        cfg = self.get_tenant_config(scope)
        venues = self.list_venues(scope)
        header_name = cfg.name if cfg else scope.tenant_id
        lines = [
            f"{header_name.upper()} — BRAND DINING GUIDE",
            "=" * (len(header_name) + 21),
            "",
        ]
        for venue in venues:
            lines.append(f"=== {venue.name} ({venue.city}, {venue.region}) ===")
            lines.append(venue.narrative_text or venue.description)
            lines.append("")
        return "\n".join(lines).strip()
