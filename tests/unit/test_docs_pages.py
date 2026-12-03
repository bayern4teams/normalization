"""ADR-023 amendment 2026-11-26 (owner: "turn it on completely"): /docs and
/redoc are served again, from vendored same-origin assets only; and the
served OpenAPI version is the release version, not a hand-bumped string.

Negative on old code: /docs and /redoc answered 404 (built-ins off, no
replacement routes); openapi().info.version was the hardcoded "0.1.1".
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

from fastapi.testclient import TestClient
from normapi.app import create_app

_NO_REMOTE_URL = re.compile(r"(?:https?:)?//[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

_UI_DIST = Path(__file__).resolve().parents[2] / "ui" / "dist"


def _client() -> TestClient:
    return TestClient(create_app(pg_dsn=None))


def test_docs_page_is_local_only() -> None:
    r = _client().get("/docs")
    assert r.status_code == 200
    assert "swagger-ui" in r.text
    assert not _NO_REMOTE_URL.findall(r.text)
    assert "/vendor/swagger-ui.css" in r.text and 'href="/vendor' in r.text


def test_redoc_page_is_local_only() -> None:
    r = _client().get("/redoc")
    assert r.status_code == 200
    assert "redoc" in r.text
    assert not _NO_REMOTE_URL.findall(r.text)


def test_docs_pages_not_in_the_openapi_schema() -> None:
    schema = _client().get("/openapi.json").json()
    assert "/docs" not in schema["paths"] and "/redoc" not in schema["paths"]


def test_vendored_assets_serve_from_the_ui_dist_mount() -> None:
    if not (_UI_DIST / "vendor" / "swagger-ui.css").is_file():
        return  # API-only checkout: dist not built; the ship-test covers this
    c = _client()
    for asset in (
        "/vendor/swagger-ui.css",
        "/vendor/swagger-ui-bundle.js",
        "/vendor/swagger-ui-standalone-preset.js",
        "/vendor/redoc.standalone.js",
    ):
        assert c.get(asset).status_code == 200, asset


def test_served_version_is_the_pyproject_version() -> None:
    want = tomllib.loads(
        (Path(__file__).resolve().parents[2] / "packages/normapi/pyproject.toml").read_text()
    )["project"]["version"]
    schema = _client().get("/openapi.json").json()
    assert schema["info"]["version"] == want
