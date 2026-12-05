"""Prometheus metrics for smarthole (scraped via ``GET /metrics``).

Starter set: HTTP request rate/latency (RED) for every route, MCP tool
calls by tool name, and card create/update counts split by origin
(``web`` = REST UI, ``mcp`` = MCP tool). All no-ops until scraped; the
CloudWatch agent's Prometheus scraper ships them off the box.
"""

from __future__ import annotations

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    Counter,
    Histogram,
    generate_latest,
)

HTTP_REQUESTS = Counter(
    "smarthole_http_requests_total",
    "HTTP requests by method, route template, and status code.",
    ["method", "route", "status"],
)
HTTP_DURATION = Histogram(
    "smarthole_http_request_duration_seconds",
    "HTTP request latency by method and route template.",
    ["method", "route"],
)
MCP_TOOL_CALLS = Counter(
    "smarthole_mcp_tool_calls_total",
    "MCP tool calls by tool name and outcome.",
    ["tool", "status"],
)
CARDS_CREATED = Counter(
    "smarthole_cards_created_total",
    "Cards created, by origin (web REST UI or mcp tool).",
    ["via"],
)
CARDS_UPDATED = Counter(
    "smarthole_cards_updated_total",
    "Cards updated, by origin (web REST UI or mcp tool).",
    ["via"],
)


def _route_template(request) -> str:
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    return path or "unknown"


def observe_request(request, status_code: int, elapsed: float) -> None:
    """Record one finished HTTP request (call from middleware)."""
    route = _route_template(request)
    HTTP_REQUESTS.labels(
        method=request.method, route=route, status=str(status_code)
    ).inc()
    HTTP_DURATION.labels(method=request.method, route=route).observe(elapsed)


def render_metrics() -> tuple[bytes, str]:
    """Return the current Prometheus exposition (body, content type)."""
    return generate_latest(), CONTENT_TYPE_LATEST
