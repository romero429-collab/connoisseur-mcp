"""CLI tool to build, rebuild, and verify the Connoisseur AI V2 SQLite hybrid index."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from store.models import SearchFilters, TenantScope  # noqa: E402
from store.sqlite_store import SQLiteRestaurantStore  # noqa: E402


def verify_store(store: SQLiteRestaurantStore) -> list[str]:
    """Run deterministic integrity, hybrid recall, and tenant isolation verification checks."""
    checks: list[str] = []
    stats = store.get_stats()

    assert stats["tenants"] == 3, f"Expected 3 tenants, got {stats['tenants']}"
    assert stats["restaurants"] == 17, f"Expected 17 venues, got {stats['restaurants']}"
    assert stats["public_restaurants"] == 12, (
        f"Expected 12 public venues, got {stats['public_restaurants']}"
    )
    assert stats["brand_restaurants"] == 5, (
        f"Expected 5 brand venues, got {stats['brand_restaurants']}"
    )
    assert stats["vibe_profiles"] == 17, f"Expected 17 embeddings, got {stats['vibe_profiles']}"
    assert stats["fts_rows"] == 17, f"Expected 17 FTS5 rows, got {stats['fts_rows']}"
    assert stats["menu_items"] >= 15, f"Expected >= 15 menu items, got {stats['menu_items']}"
    assert stats["allergen_rows"] >= 100, (
        f"Expected >= 100 allergen rows, got {stats['allergen_rows']}"
    )
    assert stats["private_dining_rooms"] == 5, (
        f"Expected 5 private dining rooms, got {stats['private_dining_rooms']}"
    )
    checks.append(
        f"[OK] Seeded counts verified: {stats['tenants']} tenants, {stats['restaurants']} venues "
        f"(12 public + 5 brand), {stats['menu_items']} menu items, "
        f"{stats['allergen_rows']} allergen rows, {stats['private_dining_rooms']} PDRs."
    )

    # Recall check 1: paraphrased coastal cliffside query -> Nepenthe
    disc = TenantScope.discovery()
    cliff_hits = store.search_hybrid(disc, "cliffside ocean sunset", limit=3)
    assert cliff_hits and cliff_hits[0].name == "Nepenthe", (
        f"Expected Nepenthe top hit for 'cliffside ocean sunset', got {[h.name for h in cliff_hits]}"
    )
    checks.append(
        f"[OK] Hybrid recall 'cliffside ocean sunset' -> #1 {cliff_hits[0].name} "
        f"(score={cliff_hits[0].score})"
    )

    # Recall check 2: paraphrased interactive theater query -> The Kitchen
    theater_hits = store.search_hybrid(disc, "interactive dinner theater chefs", limit=3)
    assert theater_hits and theater_hits[0].name == "The Kitchen", (
        f"Expected The Kitchen top hit, got {[h.name for h in theater_hits]}"
    )
    checks.append(
        f"[OK] Hybrid recall 'interactive dinner theater chefs' -> #1 {theater_hits[0].name} "
        f"(score={theater_hits[0].score})"
    )

    # Hard constraint check: max_price=2 -> zero $$$/$$$$ venues
    budget_hits = store.search_hybrid(
        disc, "romantic coastal", filters=SearchFilters(max_price=2), limit=10
    )
    assert budget_hits, "Expected at least one <= $$ venue"
    assert all(h.price_tier in ("$", "$$") for h in budget_hits), (
        f"Hard price constraint violated: {[h.price_tier for h in budget_hits]}"
    )
    checks.append(
        f"[OK] Hard price constraint max_price=2 -> {[h.name for h in budget_hits]} (0 violations)"
    )

    # Brand isolation & anti-IDOR check
    harbor = TenantScope.brand("harbor_group", "harbor-group")
    ember = TenantScope.brand("ember_vine", "ember-vine")
    harbor_venues = store.list_venues(harbor)
    ember_venues = store.list_venues(ember)
    assert len(harbor_venues) == 3 and all(v.tenant_id == "harbor_group" for v in harbor_venues)
    assert len(ember_venues) == 2 and all(v.tenant_id == "ember_vine" for v in ember_venues)
    assert store.get_venue(harbor, "ember-st-helena") is None
    assert store.get_venue(harbor, "benu-sf") is None
    assert store.get_venue(ember, "harbor-santa-monica") is None
    checks.append(
        "[OK] Brand TenantScope fence & anti-IDOR verified (harbor_group=3, ember_vine=2, 0 leaks)."
    )

    # Deterministic allergen safety check (unknown NEVER coerced to safe)
    gluten_check = store.check_allergen_matrix(harbor, "gluten")
    assert len(gluten_check.unknown) >= 1, "Expected explicit 'unknown' allergen items preserved"
    assert gluten_check.allergen_disclaimer, "Expected tenant allergen_disclaimer attached"
    checks.append(
        f"[OK] Deterministic allergen safety (harbor_group/gluten): "
        f"safe={len(gluten_check.safe)}, contains={len(gluten_check.contains)}, "
        f"trace_risk={len(gluten_check.trace_risk)}, unknown={len(gluten_check.unknown)}."
    )

    return checks


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Rebuild and optionally verify the Connoisseur AI V2 SQLite hybrid index."
    )
    parser.add_argument(
        "--db-path",
        default=None,
        help="Optional explicit SQLite DB path (defaults to CONNOISSEUR_DB_PATH or data/connoisseur.db).",
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help="Run post-build schema, recall, hard-constraint, and tenant-isolation checks.",
    )
    args = parser.parse_args()

    store = SQLiteRestaurantStore(db_path=args.db_path, auto_seed=False)
    counts = store.rebuild_index()
    stats = store.get_stats()

    print("=== Connoisseur AI V2 SQLite Hybrid Index Build ===")
    print(f"Database : {stats['db_path']}")
    print(f"Model    : {stats['meta'].get('embedding_model')} (dim={stats['meta'].get('embedding_dim')})")
    print(json.dumps(counts, indent=2))

    if args.verify:
        print("\n=== Post-Build Verification ===")
        for line in verify_store(store):
            print(line)
        print("\n[PASS] SQLite hybrid index build and verification succeeded.")


if __name__ == "__main__":
    main()
