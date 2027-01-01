"""Pydantic v2 domain models for Connoisseur AI V2 hybrid storage & multi-tenant isolation."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

AllergenStatus = Literal["safe", "contains", "trace_risk", "unknown"]
TenantMode = Literal["discovery", "brand"]
ReservationStatus = Literal["draft", "confirmed", "cancelled", "expired"]


class TenantScope(BaseModel):
    """Server-locked tenant isolation scope passed to every RestaurantStore method."""

    tenant_id: str = Field(default="public_discovery", min_length=1, max_length=64)
    mode: TenantMode = Field(default="discovery")
    locked: bool = Field(default=False)
    slug: str = Field(default="public-discovery", max_length=64)

    @model_validator(mode="after")
    def _enforce_brand_lock(self) -> TenantScope:
        if self.mode == "brand":
            self.locked = True
            if self.tenant_id == "public_discovery":
                raise ValueError("Brand mode TenantScope cannot target 'public_discovery'.")
        return self

    @classmethod
    def discovery(cls) -> TenantScope:
        """Construct the default Mode 1 public discovery scope."""
        return cls(
            tenant_id="public_discovery",
            mode="discovery",
            locked=False,
            slug="public-discovery",
        )

    @classmethod
    def brand(cls, tenant_id: str, slug: str = "") -> TenantScope:
        """Construct a server-locked Mode 2 Brand Concierge scope."""
        clean_id = tenant_id.strip()
        if not clean_id or clean_id == "public_discovery":
            raise ValueError("Brand TenantScope requires a non-public tenant_id.")
        return cls(
            tenant_id=clean_id,
            mode="brand",
            locked=True,
            slug=slug.strip() or clean_id.replace("_", "-"),
        )


class TenantConfig(BaseModel):
    """Full tenant configuration including theme tokens, persona, policies, and specials."""

    tenant_id: str
    slug: str
    name: str
    mode: TenantMode
    data_provenance: str = "catalog"
    theme: dict[str, Any] = Field(default_factory=dict)
    persona: str = ""
    off_brand_refusal: str = ""
    policies: dict[str, Any] = Field(default_factory=dict)
    allergen_disclaimer: str = ""
    specials: list[dict[str, Any]] = Field(default_factory=list)


class SearchFilters(BaseModel):
    """Stage 1 SQL hard-constraint filters for hybrid venue search."""

    price_tiers: list[str] = Field(default_factory=list)
    max_price: int | None = Field(default=None, ge=1, le=4)
    min_price: int | None = Field(default=None, ge=1, le=4)
    city: str | None = None
    region: str | None = None
    cuisines: list[str] = Field(default_factory=list)
    dietary_required: list[str] = Field(default_factory=list)
    allergen_exclude: list[str] = Field(default_factory=list)
    user_lat: float | None = Field(default=None, ge=-90.0, le=90.0, allow_inf_nan=False)
    user_lng: float | None = Field(default=None, ge=-180.0, le=180.0, allow_inf_nan=False)
    radius_km: float | None = Field(default=None, gt=0.0, le=20000.0, allow_inf_nan=False)


class VenueRecord(BaseModel):
    """Canonical restaurant / location record stored in SQLite."""

    id: str
    tenant_id: str
    is_public: bool = True
    name: str
    city: str = ""
    region: str = ""
    neighborhood: str = ""
    cuisine: str = ""
    price_tier: str = ""
    price_level: int = Field(default=3, ge=1, le=4)
    rating: float = Field(default=4.5, ge=0.0, le=5.0)
    lat: float | None = None
    lng: float | None = None
    vibes: list[str] = Field(default_factory=list)
    signature_dishes: list[str] = Field(default_factory=list)
    dietary_options: list[str] = Field(default_factory=list)
    hours: str = ""
    description: str = ""
    booking_policy: str = ""
    data_provenance: str = "catalog"
    narrative_text: str = ""

    def to_legacy_profile(self) -> dict[str, Any]:
        """Convert to backward-compatible restaurant profile dict matching V1 data_loader."""
        return {
            "id": self.id,
            "name": self.name,
            "city": self.city,
            "region": self.region,
            "neighborhood": self.neighborhood,
            "lat": self.lat,
            "lng": self.lng,
            "cuisine": self.cuisine,
            "price_tier": self.price_tier,
            "rating": self.rating,
            "vibes": list(self.vibes),
            "signature_dishes": list(self.signature_dishes),
            "dietary_options": list(self.dietary_options),
            "hours": self.hours,
            "description": self.description,
            "booking_policy": self.booking_policy,
            "data_provenance": self.data_provenance,
        }


class MenuItemRecord(BaseModel):
    """Scoped venue menu item with explicit allergen statuses."""

    id: str
    venue_id: str
    venue_name: str = ""
    tenant_id: str
    name: str
    category: str = ""
    description: str = ""
    price_usd: float | None = None
    dietary_tags: list[str] = Field(default_factory=list)
    is_signature: bool = False
    allergens: dict[str, AllergenStatus] = Field(default_factory=dict)


class AllergenItemEntry(BaseModel):
    """Single menu item classification for a specific allergen."""

    menu_item_id: str
    menu_item_name: str
    venue_id: str
    venue_name: str
    category: str = ""
    status: AllergenStatus
    notes: str = ""


class AllergenCheckResult(BaseModel):
    """Deterministic allergen safety lookup result.

    Zero-Trust Safety Invariant: items with ``unknown`` status (or missing matrix rows)
    are NEVER coerced into ``safe``.
    """

    tenant_id: str
    allergen: str
    venue_id: str | None = None
    safe: list[AllergenItemEntry] = Field(default_factory=list)
    contains: list[AllergenItemEntry] = Field(default_factory=list)
    trace_risk: list[AllergenItemEntry] = Field(default_factory=list)
    unknown: list[AllergenItemEntry] = Field(default_factory=list)
    allergen_disclaimer: str = ""
    total_items_checked: int = 0


class PrivateDiningRoom(BaseModel):
    """Private dining space metadata and event rules for a venue."""

    id: str
    venue_id: str
    venue_name: str = ""
    tenant_id: str
    name: str
    min_guests: int = Field(ge=1)
    max_guests: int = Field(ge=1)
    min_spend_usd: float = Field(ge=0.0)
    av_capabilities: list[str] = Field(default_factory=list)
    rules: str = ""
    description: str = ""


class ReviewRecord(BaseModel):
    """Curated critic and diner review insight record."""

    id: int | None = None
    venue_id: str | None = None
    tenant_id: str = "public_discovery"
    restaurant_name: str
    rating: float | None = None
    critic_summary: str = ""
    atmosphere_notes: str = ""
    must_order: list[str] = Field(default_factory=list)
    best_for: list[str] = Field(default_factory=list)
    augmented_insights: str = ""
    diner_highlights: list[str] = Field(default_factory=list)

    def to_legacy_review(self) -> dict[str, Any]:
        """Convert to backward-compatible review dict matching V1 data_loader."""
        return {
            "restaurant_name": self.restaurant_name,
            "rating": self.rating,
            "critic_summary": self.critic_summary,
            "atmosphere_notes": self.atmosphere_notes,
            "must_order": list(self.must_order),
            "best_for": list(self.best_for),
            "augmented_insights": self.augmented_insights,
            "diner_highlights": list(self.diner_highlights),
        }


class ScoreBreakdown(BaseModel):
    """Transparent component scores for Stage 2 hybrid ranking."""

    semantic: float = 0.0
    fts5: float = 0.0
    vibe_overlap: float = 0.0
    rating: float = 0.0
    proximity_bonus: float = 0.0
    total: float = 0.0


class HybridSearchResult(BaseModel):
    """Structured result row returned by 3-stage hybrid search."""

    venue_id: str
    name: str
    city: str = ""
    region: str = ""
    neighborhood: str = ""
    cuisine: str = ""
    price_tier: str = ""
    rating: float = 0.0
    lat: float | None = None
    lng: float | None = None
    distance_km: float | None = None
    dietary_options: list[str] = Field(default_factory=list)
    vibes: list[str] = Field(default_factory=list)
    signature_dishes: list[str] = Field(default_factory=list)
    hours: str = ""
    narrative_excerpt: str = ""
    data_provenance: str = "catalog"
    score: float = 0.0
    score_breakdown: ScoreBreakdown = Field(default_factory=ScoreBreakdown)


class ReservationDraft(BaseModel):
    """Guest reservation draft prior to explicit human-in-the-loop confirmation."""

    draft_id: str
    tenant_id: str
    venue_id: str
    party_size: int = Field(ge=1, le=50)
    date_iso: str
    time_slot: str
    guest_name: str
    guest_email: str = ""
    guest_phone: str = ""
    dietary_notes: str = ""
    special_requests: str = ""
    idempotency_key: str | None = None
    expires_at: str = ""


class ReservationRecord(ReservationDraft):
    """Persisted reservation record with confirmation token hash and lifecycle status."""

    status: ReservationStatus = "draft"
    token_hash: str = ""
    created_at: str = ""
