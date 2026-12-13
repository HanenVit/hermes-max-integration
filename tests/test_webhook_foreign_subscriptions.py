"""Webhook startup must surface foreign subscriptions and never delete them.

MAX keeps a *list* of webhook subscriptions per bot: registering a new URL does
not remove an older one, and an endpoint that stops answering keeps its entry
(the documented "unsubscribe after 8 hours" does not fire in practice). Webhook
startup therefore reads the list once and warns about every subscription that
is not this adapter's own endpoint.

Invariants pinned here:

* a foreign subscription is reported with its URL and creation time;
* nothing is deleted — removing a subscription is an external state change and
  stays an explicit operator decision;
* the check is best effort: a failing or malformed list never breaks startup.
"""

import logging
import socket

import httpx
import pytest
from max.mixins.webhook import _format_subscription_time, _safe_subscription_url

import adapter

WEBHOOK_URL = "https://max.example.com/max/webhook"
WEBHOOK_SECRET = "my-secret-abc123"
WEBHOOK_PATH = "/max/webhook"
FOREIGN_URL = "https://stale.example.net/max/webhook"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _documented_env(monkeypatch, port: int) -> None:
    monkeypatch.setenv("MAX_BOT_TOKEN", "test-token")
    monkeypatch.setenv("MAX_WEBHOOK_URL", WEBHOOK_URL)
    monkeypatch.setenv("MAX_WEBHOOK_SECRET", WEBHOOK_SECRET)
    monkeypatch.setenv("MAX_WEBHOOK_HOST", "127.0.0.1")
    monkeypatch.setenv("MAX_WEBHOOK_PORT", str(port))
    monkeypatch.setenv("MAX_WEBHOOK_PATH", WEBHOOK_PATH)


def _make_adapter():
    from gateway.config import PlatformConfig

    return adapter.MaxAdapter(PlatformConfig(enabled=True, token="test-token"))


def _mock_api(calls, *, subscriptions=None, list_response=None):
    """MockTransport handler recording every call; ``list_response`` overrides GET."""

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url)))
        if request.url.path == "/subscriptions":
            if request.method == "GET":
                if list_response is not None:
                    if isinstance(list_response, Exception):
                        raise list_response
                    return list_response
                return httpx.Response(200, json={"subscriptions": subscriptions or []})
            return httpx.Response(200, json={"success": True})
        return httpx.Response(200, json={"username": "maxbot", "user_id": 1})

    return httpx.MockTransport(handler)


def _warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.asyncio
async def test_foreign_subscription_is_reported_and_kept(monkeypatch, caplog):
    port = _free_port()
    _documented_env(monkeypatch, port)
    calls: list = []
    a = _make_adapter()
    a._http_client = httpx.AsyncClient(
        transport=_mock_api(
            calls,
            subscriptions=[
                {"url": WEBHOOK_URL, "time": 1796000000000},
                {"url": FOREIGN_URL, "time": 1793000000000},
            ],
        )
    )
    caplog.set_level(logging.WARNING)
    try:
        assert await a._start_webhook() is True
    finally:
        await a.disconnect()

    reported = [m for m in _warnings(caplog) if FOREIGN_URL in m]
    assert reported, "a foreign subscription must be reported"
    assert "2026-10-26" in reported[0], "the creation time must be readable"
    assert not [c for c in calls if c[0] == "DELETE"], (
        "webhook startup must never delete a subscription"
    )


@pytest.mark.asyncio
async def test_own_subscription_only_is_silent(monkeypatch, caplog):
    port = _free_port()
    _documented_env(monkeypatch, port)
    calls: list = []
    a = _make_adapter()
    a._http_client = httpx.AsyncClient(
        transport=_mock_api(calls, subscriptions=[{"url": WEBHOOK_URL}])
    )
    caplog.set_level(logging.WARNING)
    try:
        assert await a._start_webhook() is True
    finally:
        await a.disconnect()

    assert not [m for m in _warnings(caplog) if "foreign webhook subscription" in m]


@pytest.mark.asyncio
async def test_entry_without_time_is_still_reported(monkeypatch, caplog):
    port = _free_port()
    _documented_env(monkeypatch, port)
    calls: list = []
    a = _make_adapter()
    a._http_client = httpx.AsyncClient(
        transport=_mock_api(calls, subscriptions=[{"url": FOREIGN_URL}])
    )
    caplog.set_level(logging.WARNING)
    try:
        assert await a._start_webhook() is True
    finally:
        await a.disconnect()

    reported = [m for m in _warnings(caplog) if FOREIGN_URL in m]
    assert reported, "an entry without a usable time must still be reported"
    assert "unknown" in reported[0]


@pytest.mark.asyncio
async def test_foreign_url_is_logged_without_userinfo_query_or_fragment(monkeypatch, caplog):
    port = _free_port()
    _documented_env(monkeypatch, port)
    calls: list = []
    a = _make_adapter()
    leaky = "https://user:s3cr3t@stale.example.net/max/webhook?token=querysecret#frag"
    a._http_client = httpx.AsyncClient(
        transport=_mock_api(calls, subscriptions=[{"url": leaky, "time": 1793000000000}])
    )
    caplog.set_level(logging.WARNING)
    try:
        assert await a._start_webhook() is True
    finally:
        await a.disconnect()

    reported = [m for m in _warnings(caplog) if "stale.example.net" in m]
    assert reported, "the foreign entry must still be reported"
    message = reported[0]
    for secret in ("s3cr3t", "querysecret", "user:", "@stale", "frag"):
        assert secret not in message, f"log must not carry {secret!r}"
    assert "https://stale.example.net/max/webhook" in message


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_time", [10**30, -10**30, "not-a-number", None])
async def test_unusable_time_never_breaks_startup(monkeypatch, caplog, bad_time):
    port = _free_port()
    _documented_env(monkeypatch, port)
    calls: list = []
    a = _make_adapter()
    a._http_client = httpx.AsyncClient(
        transport=_mock_api(calls, subscriptions=[{"url": FOREIGN_URL, "time": bad_time}])
    )
    caplog.set_level(logging.WARNING)
    try:
        assert await a._start_webhook() is True
        assert a._webhook_ready is True
    finally:
        await a.disconnect()

    reported = [m for m in _warnings(caplog) if FOREIGN_URL in m]
    assert reported, "an entry with an unusable time must still be reported"
    assert "unknown" in reported[0]
    assert not [c for c in calls if c[0] == "DELETE"]


@pytest.mark.parametrize(
    "value",
    [None, "", "not-a-number", float("inf"), float("-inf"), 10**30, -10**30, {"a": 1}],
)
def test_format_subscription_time_never_raises(value):
    assert _format_subscription_time(value) == "unknown"


def test_format_subscription_time_renders_utc():
    assert _format_subscription_time(1793000000000).startswith("2026-10-26T")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://stale.example.net/max/webhook", "https://stale.example.net/max/webhook"),
        (
            "https://user:s3cr3t@stale.example.net:8443/max/webhook?token=q#frag",
            "https://stale.example.net:8443/max/webhook",
        ),
        ("not-a-url", "[invalid-url]"),
        ("https:///only-path", "[invalid-url]"),
    ],
)
def test_safe_subscription_url_drops_userinfo_query_and_fragment(raw, expected):
    assert _safe_subscription_url(raw) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "list_response",
    [
        httpx.Response(500, json={"success": False}),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"subscriptions": "not-a-list"}),
        httpx.Response(200, json={"subscriptions": ["not-a-dict", {"time": 1}]}),
        httpx.ConnectError("connection reset"),
    ],
)
async def test_unusable_list_never_breaks_startup(monkeypatch, caplog, list_response):
    port = _free_port()
    _documented_env(monkeypatch, port)
    calls: list = []
    a = _make_adapter()
    a._http_client = httpx.AsyncClient(
        transport=_mock_api(calls, list_response=list_response)
    )
    caplog.set_level(logging.WARNING)
    try:
        assert await a._start_webhook() is True
        assert a._webhook_ready is True
    finally:
        await a.disconnect()

    assert not [c for c in calls if c[0] == "DELETE"]
