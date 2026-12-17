"""The web page: its files, its headers, and what it asks the server for before it can draw anything."""

import re
from pathlib import Path

import httpx2 as httpx
import pytest

from scheduler.api import STATIC, build_app


async def test_info_tells_the_page_how_to_show_times(http, settings):
    info = (await http.get("/api/v1/info")).json()
    assert info == {
        "timezone": settings.default_timezone,
        "workday_start_hour": settings.workday_start_hour,
        "workday_end_hour": settings.workday_end_hour,
        "planners": ["rules"],  # no LLM key in the tests
        "mcp_url": "/mcp",  # the combined app serves the MCP server itself
    }


async def test_info_points_to_the_separate_mcp_service_when_there_is_one(settings):
    separate = settings.model_copy(update={"mcp_public_url": "http://localhost:8001/mcp"})
    app = build_app(separate, include_mcp=False)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        assert (await client.get("/api/v1/info")).json()["mcp_url"] == "http://localhost:8001/mcp"
    without = build_app(settings, include_mcp=False)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=without), base_url="http://localhost"
    ) as client:
        assert (await client.get("/api/v1/info")).json()["mcp_url"] is None


async def test_page_forbids_everything_it_does_not_need(http):
    page = await http.get("/")
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    policy = page.headers["content-security-policy"]
    assert "default-src 'self'" in policy and "frame-ancestors 'none'" in policy
    assert "unsafe-inline" not in policy and "unsafe-eval" not in policy
    assert page.headers["x-content-type-options"] == "nosniff"
    assert "<script>" not in page.text  # every script is a file, so the policy can stay strict


@pytest.mark.parametrize(
    ("path", "kind"),
    [
        ("/static/app.css", "text/css"),
        ("/static/js/app.js", "text/javascript"),
        ("/static/theme.js", "text/javascript"),
        ("/static/logo.svg", "image/svg+xml"),
        ("/static/fonts/ibm-plex-sans.woff2", "font/woff2"),
    ],
)
async def test_static_files_are_served_with_the_right_type(http, path, kind):
    response = await http.get(path)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith(kind)
    assert response.headers["cache-control"] == "no-cache"  # a deployment never mixes old and new files


async def test_every_file_the_page_loads_exists(http):
    """Follows the page's own references, so a renamed file cannot go unnoticed."""
    page = (await http.get("/")).text
    wanted = set(re.findall(r'(?:src|href)="(/static/[^"]+)"', page))
    for script in sorted(wanted):
        if script.endswith(".js"):
            wanted |= imports_of(STATIC / script.removeprefix("/static/"))
    assert len(wanted) > 5
    for path in sorted(wanted):
        assert (await http.get(path)).status_code == 200, path


def imports_of(script: Path, seen: set[Path] | None = None) -> set[str]:
    seen = seen if seen is not None else set()
    found = set()
    for name in re.findall(r'from "(\./[^"]+)"', script.read_text(encoding="utf-8")):
        target = (script.parent / name).resolve()
        if target not in seen:
            seen.add(target)
            found |= {"/static/" + target.relative_to(STATIC.resolve()).as_posix()} | imports_of(target, seen)
    return found


async def test_api_key_does_not_hide_the_page_files(settings):
    """The page has to load before it can ask for the key. The files contain no data."""
    app = build_app(settings.model_copy(update={"api_key": "secret"}), include_mcp=False)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        assert (await client.get("/static/app.css")).status_code == 200
        assert (await client.get("/static/js/app.js")).status_code == 200
        assert (await client.get("/api/v1/info")).status_code == 401  # but the settings stay behind the key
        assert (await client.get("/api/v1/info", headers={"X-API-Key": "secret"})).status_code == 200


async def test_files_outside_the_static_folder_are_not_reachable(http):
    for path in ("/static/../api.py", "/static/%2e%2e/api.py", "/static/..%2fconfig.py"):
        assert (await http.get(path)).status_code in (400, 404), path
