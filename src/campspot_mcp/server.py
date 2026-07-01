"""campspot_mcp MCP server.

Exposes Campspot's Online Booking API as MCP tools so Claude / Cursor / any
MCP client can read sites, availability, reservations, and rates for an
individual campground.

Quick start:
    pip install -e .
    export CAMPSPOT_API_KEY=...
    export CAMPSPOT_BASE_URL=https://api.campspot.com
    campspot_mcp
"""

from __future__ import annotations

import json
import sys
from typing import Any

import structlog
from mcp.server.fastmcp import FastMCP

from .audit import audit_tool_call
from .client import CampspotClient
from .exceptions import (
    CampspotAPIError,
    CampspotAuthError,
    CampspotConnectionError,
    CampspotError,
    CampspotNotFoundError,
    CampspotRateLimitError,
)

log = structlog.get_logger(__name__)


def _format_error(e: Exception) -> str:
    """Render any Campspot error as a human-readable MCP tool response."""
    if isinstance(e, CampspotAuthError):
        return f"Authentication failed against Campspot. Check CAMPSPOT_API_KEY. Details: {e}"
    if isinstance(e, CampspotNotFoundError):
        return f"Resource not found: {e}"
    if isinstance(e, CampspotRateLimitError):
        wait = f" Retry in {e.retry_after}s." if e.retry_after else ""
        return f"Campspot rate limit hit.{wait} Slow down."
    if isinstance(e, CampspotConnectionError):
        return f"Network failure talking to Campspot: {e}"
    if isinstance(e, CampspotAPIError):
        request_id = f" (request_id: {e.request_id})" if e.request_id else ""
        return f"Campspot API error (HTTP {e.http_status}){request_id}: {e}"
    if isinstance(e, CampspotError):
        return f"Campspot error: {e}"
    return f"Unexpected error: {e!r}"


def _json(data: Any) -> str:
    return json.dumps(data, indent=2, default=str, ensure_ascii=False)


mcp = FastMCP(
    "campspot_mcp",
    instructions=(
        "Tools for Campspot — the leading online booking platform for private "
        "campgrounds (2000+ parks, 200K+ campsites). Read sites, search "
        "availability across date ranges, list and fetch reservations, and "
        "inspect rate plans at the configured park. Auth is a per-park API "
        "key issued by Campspot Marketplace; set CAMPSPOT_API_KEY before "
        "starting. If health_check fails, all other tools will too."
    ),
)


def _client() -> CampspotClient:
    return CampspotClient()


# --- Diagnostic ------------------------------------------------------------


@mcp.tool()
async def health_check() -> str:
    """Verify credentials work. If this fails, all other tools will too.

    Use when: starting a session, debugging auth, or after rotating
    CAMPSPOT_API_KEY. Calls ``GET /park`` as a lightweight endpoint that
    exercises the full auth + transport stack.
    """
    try:
        with audit_tool_call("health_check", {}) as audit:
            result = await _client().get_park_info()
            out = _json({"status": "ok", "park": result})
            audit.set_result(out)
            return out
    except CampspotError:
        raise


# --- Sites -----------------------------------------------------------------


@mcp.tool()
async def list_sites(
    limit: int | None = None,
    offset: int | None = None,
) -> str:
    """List campsites at the configured park.

    Use when: "what sites do I have?", "show me the first 20 sites",
    "what's the offset for the next page?". Returns the API's native page
    shape — dict with ``items`` (site records) and pagination metadata.

    Example: limit=50, offset=0 — first page of 50 sites.
    """
    try:
        with audit_tool_call("list_sites", {"limit": limit, "offset": offset}) as audit:
            result = await _client().list_sites(limit=limit, offset=offset)
            out = _json(result)
            audit.set_result(out)
            return out
    except CampspotError as e:
        return _format_error(e)


@mcp.tool()
async def get_site(site_id: int) -> str:
    """Get details for a single campsite by id.

    Use when: "tell me about site 42", "what's the max occupancy of site
    17?". Returns the full site record (name, type, capacity, rates).
    """
    try:
        with audit_tool_call("get_site", {"site_id": site_id}) as audit:
            result = await _client().get_site(site_id)
            out = _json(result)
            audit.set_result(out)
            return out
    except CampspotError as e:
        return _format_error(e)


# --- Availability ----------------------------------------------------------


@mcp.tool()
async def search_availability(
    start_date: str,
    end_date: str,
    site_ids: str | None = None,
) -> str:
    """Find campsites available across a date range.

    Use when: "is there anything open July 4-7?", "what's free next
    weekend?", "which of these sites is available Aug 1-5?".

    Args:
        start_date: ISO date YYYY-MM-DD (inclusive)
        end_date:   ISO date YYYY-MM-DD (exclusive — night of end_date does
                    not require availability)
        site_ids:   optional comma-separated list of site ids to scope the
                    search. Omit to search the whole park.

    Example: start_date="2026-07-04", end_date="2026-07-07".
    """
    parsed_ids: list[int] | None = None
    if site_ids:
        try:
            parsed_ids = [int(s.strip()) for s in site_ids.split(",") if s.strip()]
        except ValueError as exc:
            return f"Invalid site_ids format: {exc}. Expected comma-separated ints."
    try:
        with audit_tool_call(
            "search_availability",
            {"start_date": start_date, "end_date": end_date, "site_ids": site_ids},
        ) as audit:
            result = await _client().search_availability(
                start_date=start_date,
                end_date=end_date,
                site_ids=parsed_ids,
            )
            out = _json(result)
            audit.set_result(out)
            return out
    except CampspotError as e:
        return _format_error(e)


# --- Reservations ----------------------------------------------------------


@mcp.tool()
async def list_reservations(
    start_date: str | None = None,
    end_date: str | None = None,
    status: str | None = None,
    limit: int | None = None,
    offset: int | None = None,
) -> str:
    """List reservations, optionally filtered by arrival date and status.

    Use when: "what's arriving this weekend?", "show me pending
    reservations", "count cancellations last month".

    Args:
        start_date: ISO date YYYY-MM-DD — only include reservations whose
                    arrival is on or after this date.
        end_date:   ISO date YYYY-MM-DD — only include reservations whose
                    arrival is on or before this date.
        status:     one of "confirmed", "pending", "cancelled", or other
                    upstream-defined value. Omit for all statuses.
        limit:      page size (server default applies if omitted).
        offset:     zero-based offset for pagination.

    Example: start_date="2026-07-01", end_date="2026-07-31",
             status="confirmed", limit=25.
    """
    try:
        with audit_tool_call(
            "list_reservations",
            {
                "start_date": start_date,
                "end_date": end_date,
                "status": status,
                "limit": limit,
                "offset": offset,
            },
        ) as audit:
            result = await _client().list_reservations(
                start_date=start_date,
                end_date=end_date,
                status=status,
                limit=limit,
                offset=offset,
            )
            out = _json(result)
            audit.set_result(out)
            return out
    except CampspotError as e:
        return _format_error(e)


@mcp.tool()
async def get_reservation(reservation_id: int) -> str:
    """Get a single reservation by id.

    Use when: "pull up reservation 9384", "what's the balance on booking
    1102?", "show me the guest details for reservation 445".
    """
    try:
        with audit_tool_call("get_reservation", {"reservation_id": reservation_id}) as audit:
            result = await _client().get_reservation(reservation_id)
            out = _json(result)
            audit.set_result(out)
            return out
    except CampspotError as e:
        return _format_error(e)


# --- Rates -----------------------------------------------------------------


@mcp.tool()
async def list_rates(
    start_date: str | None = None,
    end_date: str | None = None,
) -> str:
    """List rate plans at the park, optionally filtered by effective date.

    Use when: "what rate plans are active in July?", "show me all winter
    rates", "is the weekend plan still configured?".

    Args:
        start_date: ISO date YYYY-MM-DD — only include rate plans effective
                    on or after this date.
        end_date:   ISO date YYYY-MM-DD — only include rate plans effective
                    on or before this date.
    """
    try:
        with audit_tool_call(
            "list_rates",
            {"start_date": start_date, "end_date": end_date},
        ) as audit:
            result = await _client().list_rates(start_date=start_date, end_date=end_date)
            out = _json(result)
            audit.set_result(out)
            return out
    except CampspotError as e:
        return _format_error(e)


# --- Park info -------------------------------------------------------------


@mcp.tool()
async def get_park_info() -> str:
    """Get metadata about the configured park (name, timezone, contact info).

    Use when: "which park am I configured for?", "what timezone are
    reservations in?", "show me the address on file".
    """
    try:
        with audit_tool_call("get_park_info", {}) as audit:
            result = await _client().get_park_info()
            out = _json(result)
            audit.set_result(out)
            return out
    except CampspotError as e:
        return _format_error(e)


def main() -> None:
    try:
        mcp.run()
    except CampspotAuthError as e:
        log.error("server.auth_failed_on_start", error=str(e))
        sys.exit(1)


if __name__ == "__main__":
    main()
