"""Connoisseur AI V2 hybrid storage package (SQLite FTS5 + NumPy embeddings + TenantScope)."""

from store.base import RestaurantStore
from store.embeddings import Embedder, OllamaEmbedder, TfidfEmbedder
from store.models import (
    AllergenCheckResult,
    AllergenItemEntry,
    AllergenStatus,
    HybridSearchResult,
    MenuItemRecord,
    PrivateDiningRoom,
    ReservationDraft,
    ReservationRecord,
    ReviewRecord,
    ScoreBreakdown,
    SearchFilters,
    TenantConfig,
    TenantMode,
    TenantScope,
    VenueRecord,
)
from store.sqlite_store import SQLiteRestaurantStore

__all__ = [
    "AllergenCheckResult",
    "AllergenItemEntry",
    "AllergenStatus",
    "Embedder",
    "HybridSearchResult",
    "MenuItemRecord",
    "OllamaEmbedder",
    "PrivateDiningRoom",
    "ReservationDraft",
    "ReservationRecord",
    "RestaurantStore",
    "ReviewRecord",
    "SQLiteRestaurantStore",
    "ScoreBreakdown",
    "SearchFilters",
    "TenantConfig",
    "TenantMode",
    "TenantScope",
    "TfidfEmbedder",
    "VenueRecord",
]
