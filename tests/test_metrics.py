"""Metrics: /metrics exposition, HTTP middleware, and write counters."""

import os

os.environ["TESTING"] = "1"

import mongomock
import pytest
from fastapi.testclient import TestClient
from mongoengine import connect, disconnect

from smarthole import app as app_module
from smarthole import mcp_server
from smarthole.metrics import CARDS_CREATED, CARDS_UPDATED, MCP_TOOL_CALLS
from smarthole.models import Deck, User


@pytest.fixture()
def client():
    disconnect(alias="default")
    connect(
        "smarthole_metrics_test",
        alias="default",
        mongo_client_class=mongomock.MongoClient,
    )
    with TestClient(app_module.app) as c:
        yield c
    disconnect(alias="default")


def _counter_value(counter, **labels) -> float:
    return counter.labels(**labels)._value.get()


def test_metrics_endpoint_is_public_and_lists_starter_metrics(client):
    res = client.get("/metrics")
    assert res.status_code == 200
    assert "text/plain" in res.headers["content-type"]
    for name in (
        "smarthole_http_requests_total",
        "smarthole_http_request_duration_seconds",
        "smarthole_mcp_tool_calls_total",
        "smarthole_cards_created_total",
        "smarthole_cards_updated_total",
    ):
        assert name in res.text


def test_http_middleware_counts_requests_by_route_template(client):
    res = client.get("/api/config")
    assert res.status_code == 200
    body = client.get("/metrics").text
    assert (
        'smarthole_http_requests_total{method="GET",'
        'route="/api/config",status="200"}' in body
    )
    # Scrapes do not count themselves, keeping dashboards clean.
    assert 'route="/metrics"' not in body


def test_rest_card_writes_counted_by_origin(client):
    res = client.post(
        "/api/register",
        json={"email": "metrics@example.com", "password": "password123"},
    )
    assert res.status_code == 201
    user = User.objects(email="metrics@example.com").first()
    deck = Deck(owner=user, name="Metrics Deck").save()

    created_before = _counter_value(CARDS_CREATED, via="web")
    res = client.post(
        "/api/cards",
        json={"deck_id": str(deck.id), "front": "q", "back": "a"},
    )
    assert res.status_code == 201
    assert _counter_value(CARDS_CREATED, via="web") == created_before + 1

    updated_before = _counter_value(CARDS_UPDATED, via="web")
    res = client.put(
        f"/api/cards/{res.json()['card_id']}",
        json={"front": "q2", "back": "a2"},
    )
    assert res.status_code == 200
    assert _counter_value(CARDS_UPDATED, via="web") == updated_before + 1


def test_mcp_tool_wrapper_counts_ok_and_error_and_keeps_name():
    def dummy(fail=False):
        """Dummy tool."""
        if fail:
            raise ValueError("boom")
        return "ok"

    wrapped = mcp_server._counted(dummy)
    assert wrapped.__name__ == "dummy"  # FastMCP tool name/schema intact

    ok_before = _counter_value(MCP_TOOL_CALLS, tool="dummy", status="ok")
    err_before = _counter_value(MCP_TOOL_CALLS, tool="dummy", status="error")
    assert wrapped() == "ok"
    with pytest.raises(ValueError):
        wrapped(fail=True)
    assert _counter_value(MCP_TOOL_CALLS, tool="dummy", status="ok") == ok_before + 1
    assert (
        _counter_value(MCP_TOOL_CALLS, tool="dummy", status="error") == err_before + 1
    )
