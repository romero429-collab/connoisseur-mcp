"""Connoisseur MCP Server — Production Model Context Protocol server over stdio."""

from __future__ import annotations

import logging
import os
import sys

import data_loader
from mcp_surface import create_mcp_server
from store.models import TenantScope
from store.sqlite_store import SQLiteRestaurantStore

# Zero-Trust Stdio Isolation: diagnostic logs write strictly to stderr so stdout remains pure JSON-RPC.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stderr,
    force=True,
)
logger = logging.getLogger("connoisseur.mcp.server")


def _v2_tools_enabled() -> bool:
    flag = os.environ.get("CONNOISSEUR_MCP_V2_TOOLS", "").strip().lower()
    return flag in {"1", "true", "yes", "on"}


def _build_stdio_scope_resolver(store: SQLiteRestaurantStore | None = None):
    active_store = store if store is not None else _store
    tenant_slug = os.environ.get("CONNOISSEUR_TENANT_SLUG", "").strip()
    if not tenant_slug:
        return TenantScope.discovery
    cfg = active_store.resolve_tenant_by_slug(tenant_slug)
    if cfg is not None and cfg.mode == "brand":
        locked_scope = TenantScope.brand(cfg.tenant_id, cfg.slug)
        return lambda: locked_scope
    logger.error(
        "Refusing to start MCP stdio server: invalid or non-brand CONNOISSEUR_TENANT_SLUG=%r",
        tenant_slug,
    )
    raise ValueError(f"Invalid or unknown CONNOISSEUR_TENANT_SLUG: {tenant_slug!r}")


_store = SQLiteRestaurantStore(data_dir=data_loader.get_data_dir())
mcp = create_mcp_server(
    store=_store,
    scope_resolver=_build_stdio_scope_resolver(),
    name="connoisseur-mcp",
    include_v2_tools=_v2_tools_enabled(),
)


if __name__ == "__main__":
    mcp.run(transport="stdio", show_banner=False)
