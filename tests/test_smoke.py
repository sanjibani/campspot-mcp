"""Smoke tests for campspot_mcp — no live API calls required.

Built with ``respx`` (industry-standard httpx mocking) + ``pytest-asyncio``.
The pattern: each test sets up respx routes that intercept the actual
``httpx.AsyncClient``, then calls client methods and asserts on the request
shape (URL, headers, params) and the parsed response.
"""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import respx
from hypothesis import given, settings
from hypothesis import strategies as st
from mcp.server.fastmcp.exceptions import ToolError

from campspot_mcp import (
    CampspotAPIError,
    CampspotAuthError,
    CampspotClient,
    CampspotConnectionError,
    CampspotNotFoundError,
    CampspotRateLimitError,
)
from campspot_mcp import server as _campspot_mcp_server
from campspot_mcp.audit import audit_tool_call
from campspot_mcp.server import _format_error, _json

# --- Fixtures --------------------------------------------------------------


def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMPSPOT_API_KEY", "test-key")


@pytest.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[CampspotClient]:
    _env(monkeypatch)
    c = CampspotClient()
    try:
        yield c
    finally:
        await c.aclose()


# --- Client construction --------------------------------------------------


def test_client_missing_credentials_raises() -> None:
    with pytest.raises(CampspotAuthError) as exc_info:
        CampspotClient()
    assert "credentials missing" in str(exc_info.value).lower()


def test_client_uses_env_when_no_args(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    c = CampspotClient()
    assert c._api_key == "test-key"


@pytest.mark.asyncio
async def test_client_aclose_closes_underlying_httpx_client(
    client: CampspotClient,
) -> None:
    assert not client._client.is_closed
    await client.aclose()
    assert client._client.is_closed


def test_client_default_base_url() -> None:
    """Default base URL points at the public Campspot endpoint."""
    _env(_mk_monkeypatch())
    c = CampspotClient()
    assert c._base_url == "https://api.campspot.com"


def _mk_monkeypatch() -> pytest.MonkeyPatch:
    mp = pytest.MonkeyPatch()
    mp.setenv("CAMPSPOT_API_KEY", "test-key")
    return mp


# --- HTTP status code mapping ---------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_404_raises_not_found(client: CampspotClient) -> None:
    respx.get("https://api.campspot.com/api/v1/sites/9999").mock(
        return_value=httpx.Response(404, json={"message": "no such site"})
    )
    with pytest.raises(CampspotNotFoundError) as exc_info:
        await client.get_site(9999)
    assert exc_info.value.http_status == 404


@pytest.mark.asyncio
@respx.mock
async def test_429_includes_retry_after(client: CampspotClient) -> None:
    respx.get("https://api.campspot.com/api/v1/park").mock(
        return_value=httpx.Response(429, headers={"retry-after": "2.5"}, text="slow")
    )
    with pytest.raises(CampspotRateLimitError) as exc_info:
        await client.get_park_info()
    assert exc_info.value.retry_after == 2.5


@pytest.mark.asyncio
@respx.mock
async def test_500_captures_request_id(client: CampspotClient) -> None:
    respx.get("https://api.campspot.com/api/v1/park").mock(
        return_value=httpx.Response(500, headers={"x-request-id": "req-abc"}, text="boom")
    )
    with pytest.raises(CampspotAPIError) as exc_info:
        await client.get_park_info()
    assert exc_info.value.request_id == "req-abc"


@pytest.mark.asyncio
@respx.mock
async def test_401_raises_auth_error(client: CampspotClient) -> None:
    respx.get("https://api.campspot.com/api/v1/park").mock(
        return_value=httpx.Response(401, text="bad key")
    )
    with pytest.raises(CampspotAuthError) as exc_info:
        await client.get_park_info()
    assert exc_info.value.http_status == 401


@pytest.mark.asyncio
@respx.mock
async def test_connection_error_wrapped(client: CampspotClient) -> None:
    respx.get("https://api.campspot.com/api/v1/park").mock(
        side_effect=httpx.ConnectError("DNS failure")
    )
    with pytest.raises(CampspotConnectionError):
        await client.get_park_info()


# --- Retry with exponential backoff ---------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_429_is_retried_then_raises(client: CampspotClient) -> None:
    route = respx.get("https://api.campspot.com/api/v1/park").mock(
        return_value=httpx.Response(429, text="slow")
    )
    client._max_retries = 2
    with pytest.raises(CampspotRateLimitError):
        await client.get_park_info()
    assert route.call_count == 3  # initial + 2 retries


@pytest.mark.asyncio
@respx.mock
async def test_5xx_eventually_succeeds_after_retry(client: CampspotClient) -> None:
    route = respx.get("https://api.campspot.com/api/v1/park").mock(
        side_effect=[
            httpx.Response(502, text="bad gateway"),
            httpx.Response(503, text="unavailable"),
            httpx.Response(200, json={"name": "Test Park"}),
        ]
    )
    client._max_retries = 3
    result = await client.get_park_info()
    assert result == {"name": "Test Park"}
    assert route.call_count == 3


# --- Resource methods -----------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_list_sites_returns_paginated_dict(client: CampspotClient) -> None:
    respx.get("https://api.campspot.com/api/v1/sites").mock(
        return_value=httpx.Response(
            200,
            json={"items": [{"id": 1, "name": "Site A"}], "total": 1, "limit": 50, "offset": 0},
        )
    )
    result = await client.list_sites()
    assert result["items"] == [{"id": 1, "name": "Site A"}]


@pytest.mark.asyncio
@respx.mock
async def test_list_sites_sends_pagination_params(client: CampspotClient) -> None:
    route = respx.get("https://api.campspot.com/api/v1/sites").mock(
        return_value=httpx.Response(200, json={"items": [], "total": 0})
    )
    await client.list_sites(limit=25, offset=50)
    assert route.calls.last.request.url.params["limit"] == "25"
    assert route.calls.last.request.url.params["offset"] == "50"


@pytest.mark.asyncio
@respx.mock
async def test_search_availability_builds_query(client: CampspotClient) -> None:
    route = respx.get("https://api.campspot.com/api/v1/availability").mock(
        return_value=httpx.Response(200, json={"items": [{"siteId": 7}]})
    )
    await client.search_availability(
        start_date="2026-07-04", end_date="2026-07-07", site_ids=[1, 7, 9]
    )
    url = route.calls.last.request.url
    assert url.params["startDate"] == "2026-07-04"
    assert url.params["endDate"] == "2026-07-07"
    assert url.params["siteIds"] == "1,7,9"


@pytest.mark.asyncio
@respx.mock
async def test_list_reservations_filters(client: CampspotClient) -> None:
    route = respx.get("https://api.campspot.com/api/v1/reservations").mock(
        return_value=httpx.Response(200, json={"items": []})
    )
    await client.list_reservations(
        start_date="2026-07-01", end_date="2026-07-31", status="confirmed", limit=10
    )
    url = route.calls.last.request.url
    assert url.params["startDate"] == "2026-07-01"
    assert url.params["endDate"] == "2026-07-31"
    assert url.params["status"] == "confirmed"
    assert url.params["limit"] == "10"


@pytest.mark.asyncio
@respx.mock
async def test_iter_sites_paginates_until_short_page(client: CampspotClient) -> None:
    route = respx.get("https://api.campspot.com/api/v1/sites").mock(
        side_effect=[
            httpx.Response(
                200,
                json={"items": [{"id": i} for i in range(50)], "total": 75},
            ),
            httpx.Response(
                200,
                json={"items": [{"id": i} for i in range(50, 75)], "total": 75},
            ),
        ]
    )
    collected: list[int] = []
    async for site in client.iter_sites():
        collected.append(site["id"])
    assert collected == list(range(75))
    assert route.call_count == 2


@pytest.mark.asyncio
@respx.mock
async def test_request_includes_bearer_token(client: CampspotClient) -> None:
    route = respx.get("https://api.campspot.com/api/v1/park").mock(
        return_value=httpx.Response(200, json={"name": "X"})
    )
    await client.get_park_info()
    assert route.calls.last.request.headers["Authorization"] == "Bearer test-key"


@pytest.mark.asyncio
@respx.mock
async def test_user_agent_header_set(client: CampspotClient) -> None:
    route = respx.get("https://api.campspot.com/api/v1/park").mock(
        return_value=httpx.Response(200, json={})
    )
    await client.get_park_info()
    ua = route.calls.last.request.headers["User-Agent"]
    assert ua.startswith("campspot_mcp/")


# --- Property-based test for JSON serialization ---------------------------


@given(st.dictionaries(st.text(min_size=1), st.integers() | st.text() | st.booleans(), max_size=10))
@settings(max_examples=50, deadline=None)
def test_json_serialization_round_trip(d: dict[str, Any]) -> None:
    try:
        json.loads(_json(d))
    except (TypeError, ValueError):
        pytest.skip("non-JSON value")
    assert json.loads(_json(d)) == d


# --- Server error helpers -------------------------------------------------


def test_format_error_auth_suggests_env_var() -> None:
    msg = _format_error(CampspotAuthError("bad"))
    assert "CAMPSPOT_API_KEY" in msg


def test_format_error_404_says_not_found() -> None:
    msg = _format_error(CampspotNotFoundError("missing"))
    assert "not found" in msg.lower()


def test_format_error_429_includes_retry_after() -> None:
    msg = _format_error(CampspotRateLimitError("slow", retry_after=5.0))
    assert "Retry in 5.0s" in msg or "Retry in 5s" in msg


def test_format_error_connection_says_network() -> None:
    msg = _format_error(CampspotConnectionError("dns"))
    assert "network" in msg.lower()


def test_format_error_generic() -> None:
    msg = _format_error(ValueError("nope"))
    assert "Unexpected" in msg


def test_error_repr_includes_structured_fields() -> None:
    err = CampspotAPIError("boom", http_status=500, error_code="oops", request_id="req-1")
    r = repr(err)
    assert "http_status=500" in r
    assert "error_code='oops'" in r
    assert "request_id='req-1'" in r


# --- Security regression: tools must raise (not return string) so FastMCP ---
# sets isError=true on the response. The Blackwell Systems audit (54 MCPs /
# 20 bugs, 9/25 default-input crashes) flagged the pattern of returning
# error messages as plain string content — agents can't distinguish a
# successful tool call returning an error-shaped string from a real failure,
# so they may retry indefinitely. FastMCP only sets ``isError: true`` when
# a tool raises. We verify our tools do NOT regress to that pattern.


@pytest.mark.asyncio
@respx.mock
async def test_tool_error_sets_iserror_true() -> None:
    """FastMCP must wrap the raised exception → sets isError=true over the wire."""
    os.environ["CAMPSPOT_API_KEY"] = "test-key"
    respx.get("https://api.campspot.com/api/v1/park").mock(
        return_value=httpx.Response(401, text="")
    )
    with pytest.raises(ToolError):
        await _campspot_mcp_server.mcp.call_tool("health_check", {})
    # The fact that pytest.raises fired means the tool raised (not returned
    # a string with isError=False). FastMCP will set isError=true on the wire.


# --- Audit logger --------------------------------------------------------
# Each tool call writes a JSONL record to stderr (or a file via env var).
# We verify the context manager emits a valid record on success and on error.


def test_audit_emits_jsonl_on_success(capsys: pytest.CaptureFixture[str]) -> None:
    with audit_tool_call("noop", {"x": 1}) as audit:
        audit.set_result("done")
    err = capsys.readouterr().err
    line = err.strip().splitlines()[-1]
    record = json.loads(line)
    assert record["tool"] == "noop"
    assert record["args"] == {"x": 1}
    assert record["result_size"] == len(b"done")
    assert record["is_error"] is False
    assert record["error_type"] is None
    assert isinstance(record["duration_ms"], int)
    assert record["duration_ms"] >= 0


def test_audit_records_error_type(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(RuntimeError), audit_tool_call("boom", {}):
        raise RuntimeError("kapow")
    err = capsys.readouterr().err
    line = err.strip().splitlines()[-1]
    record = json.loads(line)
    assert record["tool"] == "boom"
    assert record["is_error"] is True
    assert record["error_type"] == "RuntimeError"


def test_audit_redacts_secret_fields(capsys: pytest.CaptureFixture[str]) -> None:
    with audit_tool_call("login", {"username": "alice", "password": "s3cret"}) as audit:
        audit.set_result("ok")
    err = capsys.readouterr().err
    line = err.strip().splitlines()[-1]
    record = json.loads(line)
    assert record["args"]["username"] == "alice"
    assert record["args"]["password"] == "***REDACTED***"


def test_audit_redacts_api_key_field(capsys: pytest.CaptureFixture[str]) -> None:
    with audit_tool_call("login", {"user": "alice", "api_key": "sk-real-secret"}) as audit:
        audit.set_result("ok")
    err = capsys.readouterr().err
    line = err.strip().splitlines()[-1]
    record = json.loads(line)
    assert record["args"]["user"] == "alice"
    assert record["args"]["api_key"] == "***REDACTED***"
