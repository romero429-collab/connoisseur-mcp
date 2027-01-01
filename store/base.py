"""Abstract storage interface enforcing server-locked TenantScope on all data operations."""

from __future__ import annotations

from abc import ABC, abstractmethod

from store.models import (
    AllergenCheckResult,
    HybridSearchResult,
    MenuItemRecord,
    PrivateDiningRoom,
    ReviewRecord,
    SearchFilters,
    TenantConfig,
    TenantScope,
    VenueRecord,
)


class RestaurantStore(ABC):
    """Storage abstraction where EVERY data read/write requires a server-locked ``TenantScope``."""

    @abstractmethod
    def get_tenant_config(self, scope: TenantScope) -> TenantConfig | None:
        """Return the TenantConfig for the active scope."""

    @abstractmethod
    def resolve_tenant_by_slug(self, slug: str) -> TenantConfig | None:
        """Resolve a tenant configuration by URL slug (e.g. 'harbor-group', 'ember-vine')."""

    @abstractmethod
    def list_venues(
        self, scope: TenantScope, region: str = "", cuisine: str = ""
    ) -> list[VenueRecord]:
        """List venues strictly within ``scope`` with optional region/city and cuisine filters."""

    @abstractmethod
    def get_venue(self, scope: TenantScope, venue_id: str) -> VenueRecord | None:
        """Fetch a single venue by ID strictly within ``scope``; returns ``None`` for cross-tenant IDs."""

    @abstractmethod
    def find_venue_by_name(
        self, scope: TenantScope, name_query: str
    ) -> tuple[str | None, list[VenueRecord]]:
        """Find venues strictly within ``scope`` via exact > prefix > substring name ranking."""

    @abstractmethod
    def search_hybrid(
        self,
        scope: TenantScope,
        query: str,
        filters: SearchFilters | None = None,
        limit: int = 10,
    ) -> list[HybridSearchResult]:
        """Execute 3-stage hybrid search strictly inside ``scope``."""

    @abstractmethod
    def get_menu_items(
        self,
        scope: TenantScope,
        venue_id: str | None = None,
        category: str = "",
        dietary_tag: str = "",
    ) -> list[MenuItemRecord]:
        """Return menu items strictly within ``scope``."""

    @abstractmethod
    def check_allergen_matrix(
        self,
        scope: TenantScope,
        allergen: str,
        venue_id: str | None = None,
    ) -> AllergenCheckResult:
        """Deterministic SQL allergen safety lookup strictly within ``scope``.

        Items with ``unknown`` status or missing matrix rows are NEVER coerced to ``safe``.
        """

    @abstractmethod
    def get_private_dining_rooms(
        self,
        scope: TenantScope,
        venue_id: str | None = None,
        min_guests: int | None = None,
    ) -> list[PrivateDiningRoom]:
        """Return private dining rooms strictly within ``scope``."""

    @abstractmethod
    def find_review(
        self, scope: TenantScope, restaurant_name: str
    ) -> tuple[str | None, ReviewRecord | None, list[str]]:
        """Find a curated review strictly within ``scope``, returning (match_type, review, available_names)."""

    @abstractmethod
    def get_competitor_names_for_scope(self, scope: TenantScope) -> list[str]:
        """Return venue names belonging to OTHER tenants (for Brand Mode leak guardrails)."""

    @abstractmethod
    def get_culinary_map_text(self, scope: TenantScope) -> str:
        """Return the narrative guide text appropriate for ``scope``."""

    @abstractmethod
    def rebuild_index(self) -> dict[str, int]:
        """Idempotently rebuild the storage index and return seeded row counts."""
