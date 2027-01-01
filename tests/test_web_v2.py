"""Sprint 3 verification suite: Editorial Split-Screen Web SPA, /b/{slug} routing & Zero-Trust zero-innerHTML audit."""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import api as api_module  # noqa: E402
from store.sqlite_store import SQLiteRestaurantStore  # noqa: E402


@pytest.fixture()
def web_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("LLM_PROVIDER", "demo")
    monkeypatch.delenv("DEPLOYMENT_MODE", raising=False)
    monkeypatch.delenv("BRAND_TENANT_ID", raising=False)
    store = SQLiteRestaurantStore(db_path=tmp_path / "web_v2_test.db", auto_seed=True)
    app = api_module.create_app(store=store)
    with TestClient(app) as client:
        yield client


def test_spa_root_and_brand_routes_with_security_headers(web_client: TestClient) -> None:
    """Verify GET /, /b/harbor-group, /b/ember-vine return 200 HTML with CSP headers, and unknown returns 404."""
    r_root = web_client.get("/")
    assert r_root.status_code == 200
    assert "text/html" in r_root.headers.get("content-type", "")
    assert "Connoisseur AI" in r_root.text
    assert "Content-Security-Policy" in r_root.headers
    assert "object-src 'none'" in r_root.headers["Content-Security-Policy"]
    assert "frame-ancestors 'none'" in r_root.headers["Content-Security-Policy"]
    assert r_root.headers.get("X-Content-Type-Options") == "nosniff"
    assert r_root.headers.get("Referrer-Policy") == "no-referrer"

    for valid_slug in ("harbor-group", "ember-vine"):
        r_brand = web_client.get(f"/b/{valid_slug}")
        assert r_brand.status_code == 200
        assert "text/html" in r_brand.headers.get("content-type", "")
        assert "Content-Security-Policy" in r_brand.headers

    r_missing = web_client.get("/b/nonexistent-brand")
    assert r_missing.status_code == 404


def test_locked_brand_mode_enforces_403_on_other_brand_spa_route(
    web_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In DEPLOYMENT_MODE=brand, /b/{other} returns 403 and /api/v1/config sets mode_locked=True."""
    monkeypatch.setenv("DEPLOYMENT_MODE", "brand")
    monkeypatch.setenv("BRAND_TENANT_ID", "harbor-group")

    r_ok = web_client.get("/b/harbor-group")
    assert r_ok.status_code == 200

    r_forbidden = web_client.get("/b/ember-vine")
    assert r_forbidden.status_code == 403

    cfg = web_client.get("/api/v1/config").json()
    assert cfg["mode_locked"] is True
    assert "available_tenants" not in cfg


def test_static_assets_and_zero_unsafe_innerhtml_security_audit(
    web_client: TestClient,
) -> None:
    """Verify /static/app.js and /static/styles.css serve cleanly and contain ZERO unsafe innerHTML sinks."""
    r_js = web_client.get("/static/app.js")
    assert r_js.status_code == 200
    js_src = r_js.text

    # Zero-Trust XSS Guard: strictly 0 occurrences of unsafe HTML DOM sinks
    assert ".innerHTML" not in js_src
    assert ".outerHTML" not in js_src
    assert "insertAdjacentHTML" not in js_src
    assert re.search(r"\bdocument\.write\b", js_src) is None

    r_css = web_client.get("/static/styles.css")
    assert r_css.status_code == 200
    assert "--brand-primary" in r_css.text


def test_venues_endpoint_returns_coordinates_for_map_and_binding_resolution(
    web_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify /api/v1/venues includes lat/lng for map pins and resolve_api_binding honors env precedence."""
    r = web_client.get("/api/v1/venues")
    assert r.status_code == 200
    venues = r.json()["venues"]
    assert len(venues) == 12
    assert all(
        isinstance(v.get("lat"), float) and isinstance(v.get("lng"), float) for v in venues
    )

    monkeypatch.delenv("PORT", raising=False)
    monkeypatch.delenv("GRADIO_SERVER_PORT", raising=False)
    monkeypatch.delenv("HOST", raising=False)
    monkeypatch.delenv("GRADIO_SERVER_NAME", raising=False)
    assert api_module.resolve_api_binding() == ("127.0.0.1", 8080)

    monkeypatch.setenv("PORT", "9090")
    assert api_module.resolve_api_binding() == ("0.0.0.0", 9090)
