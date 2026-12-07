"""Blocking service calls in these handlers must not run on the event loop.

A stand-in service whose methods sleep (as a slow object-store read would) is
installed, the handler is driven through ASGI on a single loop, and a ticker
task on that same loop records its longest gap. A handler that calls the
service directly stalls the loop for about the sleep; one that goes through
``asyncio.to_thread`` leaves the ticker running. Each test also checks that the
response is unchanged.
"""

import asyncio
import time
from contextlib import ExitStack
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI

import src.api.auth as auth_mod
from src.api.routes import analysis, hyperspaces, spaces
from src.mcp.tools import analysis_tools

SLEEP_S = 0.3
MAX_STALL_S = 0.1  # well below SLEEP_S, far above scheduling jitter


class SlowService:
    """Stand-in for CodeKBService: every method sleeps, then returns a fixed value."""

    def __init__(self):
        self.calls = []

    def _slow(self, name, result, *args, **kwargs):
        self.calls.append((name, args, kwargs))
        time.sleep(SLEEP_S)
        return result

    def get_analysis_status(self, *a, **kw):
        return self._slow("get_analysis_status", {"space_id": a[0], "status": "READY"}, *a, **kw)

    def refresh_space(self, *a, **kw):
        return self._slow("refresh_space", {"status": "REFRESHING"}, *a, **kw)

    def get_knowledge_base_raw(self, *a, **kw):
        return self._slow("get_knowledge_base_raw", {"components": []}, *a, **kw)

    def get_space_overview_document(self, *a, **kw):
        return self._slow("get_space_overview_document", "# Overview", *a, **kw)

    def start_overview_generation(self, *a, **kw):
        return self._slow("start_overview_generation", {"status": "started"}, *a, **kw)

    def generate_upload_url(self, *a, **kw):
        return self._slow("generate_upload_url", {"upload_url": "https://example.test/u"}, *a, **kw)

    def start_upload_analysis(self, *a, **kw):
        return self._slow("start_upload_analysis", {"space_id": kw["space_id"]}, *a, **kw)

    def get_space(self, *a, **kw):
        return self._slow(
            "get_space",
            {
                "space_id": a[0],
                "source_directory": "/src",
                "component_count": 3,
                "version": "1",
                "statistics": {"files_analyzed": 2, "components_by_language": {"python": 3}},
            },
            *a,
            **kw,
        )

    def mark_space_deleting(self, *a, **kw):
        return self._slow("mark_space_deleting", None, *a, **kw)

    async def delete_space(self, space_id):
        return None

    def create_hyperspace(self, *a, **kw):
        return self._slow("create_hyperspace", {"hyperspace_id": "h-1", "name": a[0]}, *a, **kw)


def _app():
    app = FastAPI()
    app.include_router(analysis.router, prefix="/api/spaces")
    app.include_router(spaces.router, prefix="/api/spaces")
    app.include_router(hyperspaces.router, prefix="/api/hyperspaces")
    return app


def _patched(svc):
    stack = ExitStack()
    stack.enter_context(patch.object(auth_mod, "_REQUIRE_AUTH", False))
    stack.enter_context(
        patch("src.service.codekb_service.CodeKBService.instance", return_value=svc)
    )
    stack.enter_context(patch("src.api.gates.require_authorization", return_value=False))
    stack.enter_context(patch.object(analysis, "overview_generation_enabled", lambda: True))
    stack.enter_context(patch.object(spaces, "zip_upload_enabled", lambda: True))
    stack.enter_context(patch.object(analysis_tools, "gate_space_read", lambda *a, **k: None))
    return stack


async def _with_ticker(make_call):
    """Run ``make_call()`` while a ticker on the same loop records its longest gap."""
    stop = False
    max_gap = 0.0

    async def ticker():
        nonlocal max_gap
        last = time.monotonic()
        while not stop:
            await asyncio.sleep(0.005)
            now = time.monotonic()
            max_gap = max(max_gap, now - last)
            last = now

    task = asyncio.create_task(ticker())
    await asyncio.sleep(0.02)  # let the ticker start
    try:
        result = await make_call()
    finally:
        stop = True
        await task
    return result, max_gap


def _request(method, url, **kwargs):
    svc = SlowService()

    async def go():
        transport = httpx.ASGITransport(app=_app())
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await _with_ticker(lambda: client.request(method, url, **kwargs))

    with _patched(svc):
        (resp, stall) = asyncio.run(go())
    return resp, stall, svc


ROUTES = {
    "refresh": ("POST", "/api/spaces/sp1/refresh", {}, 202, "refresh_space"),
    "status": ("GET", "/api/spaces/sp1/status", {}, 200, "get_analysis_status"),
    "knowledge_base": ("GET", "/api/spaces/sp1/knowledge-base", {}, 200, "get_knowledge_base_raw"),
    "overview_document": (
        "GET",
        "/api/spaces/sp1/overview/business_overview",
        {},
        200,
        "get_space_overview_document",
    ),
    "generate_overview": (
        "POST",
        "/api/spaces/sp1/generate-overview",
        {"json": {"overview_language": "ja"}},
        202,
        "start_overview_generation",
    ),
    "upload_url": (
        "POST",
        "/api/spaces/upload-url",
        {"json": {"space_name": "demo"}},
        200,
        "generate_upload_url",
    ),
    "start_upload": (
        "POST",
        "/api/spaces/upload",
        {"json": {"space_id": "sp1", "space_name": "demo", "analysis_language": "ja"}},
        201,
        "start_upload_analysis",
    ),
    "get_space": ("GET", "/api/spaces/sp1", {}, 200, "get_space"),
    "delete_space": ("DELETE", "/api/spaces/sp1", {}, 202, "mark_space_deleting"),
    "create_hyperspace": (
        "POST",
        "/api/hyperspaces",
        {"json": {"name": "hs", "space_ids": ["sp1", "sp2"]}},
        201,
        "create_hyperspace",
    ),
}


@pytest.mark.parametrize("key", list(ROUTES))
def test_route_does_not_block_the_loop(key):
    method, url, kwargs, status, service_method = ROUTES[key]
    resp, stall, svc = _request(method, url, **kwargs)
    assert resp.status_code == status, resp.text
    assert [c[0] for c in svc.calls][0] == service_method
    assert stall < MAX_STALL_S, f"event loop stalled {stall:.3f}s in {key}"


def test_route_responses_are_unchanged():
    resp, _, _ = _request("GET", "/api/spaces/sp1/status")
    assert resp.json()["status"] == "READY" and resp.json()["space_id"] == "sp1"

    resp, _, _ = _request("GET", "/api/spaces/sp1/knowledge-base")
    assert resp.json() == {"components": []}

    resp, _, _ = _request("GET", "/api/spaces/sp1/overview/business_overview")
    assert resp.text == "# Overview"
    assert resp.headers["content-type"].startswith("text/markdown")

    resp, _, _ = _request("POST", "/api/spaces/upload-url", json={"space_name": "demo"})
    assert resp.json() == {"upload_url": "https://example.test/u"}

    resp, _, _ = _request("GET", "/api/spaces/sp1")
    assert resp.json()["component_count"] == 3

    resp, _, _ = _request("POST", "/api/hyperspaces", json={"name": "hs", "space_ids": ["a"]})
    assert resp.json() == {"hyperspace_id": "h-1", "name": "hs"}


def test_generate_overview_passes_the_language_through():
    _, _, svc = _request(
        "POST", "/api/spaces/sp1/generate-overview", json={"overview_language": "ja"}
    )
    assert svc.calls[0][2] == {"overview_language": "ja"}
    _, _, svc = _request("POST", "/api/spaces/sp1/generate-overview")
    assert svc.calls[0][2] == {"overview_language": None}


def test_start_upload_passes_the_language_arguments_through():
    _, _, svc = _request(
        "POST",
        "/api/spaces/upload",
        json={"space_id": "sp1", "space_name": "n", "analysis_language": "ja"},
    )
    kwargs = svc.calls[0][2]
    assert kwargs["space_id"] == "sp1"
    assert kwargs["analysis_language"] == "ja"
    assert kwargs["overview_language"] is None


def test_service_errors_keep_their_status_codes():
    from src.service.codekb_service import ServiceError, SpaceBusyError, SpaceNotFoundError

    def raising(exc):
        def _raise(self, *a, **kw):
            raise exc

        return _raise

    cases = [
        (
            "POST",
            "/api/spaces/sp1/refresh",
            "refresh_space",
            ServiceError("x", status_code=409),
            409,
        ),
        ("POST", "/api/spaces/sp1/refresh", "refresh_space", SpaceNotFoundError("sp1"), 404),
        (
            "GET",
            "/api/spaces/sp1/knowledge-base",
            "get_knowledge_base_raw",
            SpaceNotFoundError("sp1"),
            404,
        ),
        (
            "GET",
            "/api/spaces/sp1/overview/k",
            "get_space_overview_document",
            SpaceNotFoundError("sp1"),
            404,
        ),
        (
            "POST",
            "/api/spaces/sp1/generate-overview",
            "start_overview_generation",
            ServiceError("x"),
            409,
        ),
        (
            "POST",
            "/api/spaces/sp1/generate-overview",
            "start_overview_generation",
            SpaceNotFoundError("sp1"),
            404,
        ),
        ("GET", "/api/spaces/sp1", "get_space", SpaceNotFoundError("sp1"), 404),
        ("DELETE", "/api/spaces/sp1", "mark_space_deleting", SpaceNotFoundError("sp1"), 404),
        ("DELETE", "/api/spaces/sp1", "mark_space_deleting", SpaceBusyError("sp1"), 409),
        ("POST", "/api/hyperspaces", "create_hyperspace", SpaceNotFoundError("sp1"), 404),
    ]
    for method, url, name, exc, expected in cases:
        kwargs = {"json": {"name": "h", "space_ids": ["a"]}} if "hyperspaces" in url else {}
        with patch.object(SlowService, name, raising(exc)):
            resp, _, _ = _request(method, url, **kwargs)
        assert resp.status_code == expected, (name, resp.text)


def test_load_knowledge_base_tool_does_not_block_the_loop():
    svc = SlowService()

    async def go():
        return await _with_ticker(lambda: analysis_tools.load_knowledge_base("sp1"))

    with _patched(svc):
        out, stall = asyncio.run(go())
    assert out.startswith("Knowledge base loaded!")
    assert "Components: 3" in out and "Languages: python" in out
    assert svc.calls[0][0] == "get_space"
    assert stall < MAX_STALL_S, f"event loop stalled {stall:.3f}s"
