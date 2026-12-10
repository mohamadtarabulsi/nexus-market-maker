"""Order error handling, checked against a local stand-in for the Kalshi REST API."""

import asyncio
import contextlib
from decimal import Decimal

import pytest
from aiohttp import web
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

import kalshi_client
from kalshi_client import KalshiAPIError, KalshiClient

DROP = object()
TICKER = "KXBTC15M-TEST"
ORDER_OK = (201, {"order_id": "srv-1", "fill_count": "0.00", "remaining_count": "1.00", "ts_ms": 1})
CANCEL_OK = (200, {"order_id": "srv-1", "reduced_by": "1.00", "ts_ms": 1})
UNAVAILABLE = (503, {"error": {"code": "service_unavailable"}})


def _error(status, code):
    return status, {"error": {"code": code, "message": code.replace("_", " ")}}


class _FastAsyncio:
    """asyncio for the client module that records retry backoffs instead of waiting."""

    def __init__(self):
        self.sleeps = []

    def __getattr__(self, name):
        return getattr(asyncio, name)

    async def sleep(self, delay):
        self.sleeps.append(delay)
        await asyncio.sleep(0)


class _FakeKalshi:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    async def handle(self, request):
        body = await request.json() if request.can_read_body else None
        self.requests.append((request.method, request.path, body))
        reply = self.responses.pop(0) if self.responses else (500, {"error": {"code": "unexpected_request"}})
        if reply is DROP:
            request.transport.close()
            return web.Response()
        status, payload = reply
        if isinstance(payload, str):
            return web.Response(status=status, text=payload, content_type="application/json")
        return web.json_response(payload, status=status)


class _Alerts:
    def __init__(self):
        self.messages = []

    async def __call__(self, message):
        self.messages.append(message)


@pytest.fixture(autouse=True)
def credentials(tmp_path, monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key_path = tmp_path / "test-key.pem"
    key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ))
    monkeypatch.setenv("USE_DEMO", "true")
    monkeypatch.setenv("KALSHI_API_KEY_ID", "test-key-id")
    monkeypatch.setenv("KALSHI_PRIVATE_KEY_PATH", str(key_path))
    monkeypatch.delenv("KALSHI_PRIVATE_KEY_B64", raising=False)
    monkeypatch.delenv("KALSHI_ORDER_PREFIX", raising=False)
    monkeypatch.delenv("KALSHI_ENABLE_LIVE_TRADING", raising=False)


@pytest.fixture(autouse=True)
def fast_asyncio(monkeypatch):
    fake = _FastAsyncio()
    monkeypatch.setattr(kalshi_client, "asyncio", fake)
    return fake


@contextlib.asynccontextmanager
async def _kalshi(*responses):
    server = _FakeKalshi(responses)
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", server.handle)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    port = runner.addresses[0][1]
    client = KalshiClient()
    client.base_url = f"http://127.0.0.1:{port}/trade-api/v2"
    client._api_path_prefix = "/trade-api/v2"
    alerts = _Alerts()
    client.on_orders_paused = alerts
    try:
        yield server, client, alerts
    finally:
        await client.close()
        await runner.cleanup()


async def _place(client, **kwargs):
    order = {"ticker": TICKER, "side": "yes", "count": 1, "price": Decimal("0.50")}
    order.update(kwargs)
    return await client.create_order(**order)


# ---------------------------------------------------------------------------
# Rejections: raise KalshiAPIError and keep trading
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_fill_or_kill_rejection_is_not_a_pause():
    async with _kalshi(_error(409, "fill_or_kill_insufficient_resting_volume"), ORDER_OK) as (server, client, alerts):
        with pytest.raises(KalshiAPIError) as raised:
            await _place(client, action="sell", time_in_force="fill_or_kill")
        assert raised.value.status_code == 409
        # simple_bot's smart exit matches on these strings
        assert "409" in str(raised.value) and "fill_or_kill" in str(raised.value)
        assert not client.orders_paused
        assert alerts.messages == []

        order = await _place(client)
        assert order["order_id"] == "srv-1"
        assert [r[:2] for r in server.requests] == [("POST", "/trade-api/v2/portfolio/events/orders")] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [
    "trading_is_paused", "market_inactive", "exchange_is_paused", "order_already_exists", "some_new_code",
])
async def test_conflict_is_a_rejection(code):
    async with _kalshi(_error(409, code), ORDER_OK) as (server, client, alerts):
        with pytest.raises(KalshiAPIError) as raised:
            await _place(client)
        assert raised.value.status_code == 409
        assert code in str(raised.value)
        assert not client.orders_paused
        assert alerts.messages == []
        await _place(client)
        assert len(server.requests) == 2


@pytest.mark.asyncio
async def test_bad_request_is_a_rejection():
    async with _kalshi(_error(400, "invalid_order")) as (server, client, alerts):
        with pytest.raises(KalshiAPIError) as raised:
            await _place(client, post_only=True)
        assert raised.value.status_code == 400
        assert not client.orders_paused
        assert alerts.messages == []
        assert len(server.requests) == 1


@pytest.mark.asyncio
async def test_rate_limit_exhausted_is_a_rejection(fast_asyncio):
    limited = _error(429, "too_many_requests")
    async with _kalshi(limited, limited, limited, limited) as (server, client, alerts):
        with pytest.raises(KalshiAPIError) as raised:
            await _place(client)
        assert raised.value.status_code == 429
        assert len(server.requests) == 4
        assert fast_asyncio.sleeps == [1, 2, 4]
        assert not client.orders_paused
        assert alerts.messages == []


@pytest.mark.asyncio
async def test_rate_limit_then_success(fast_asyncio):
    async with _kalshi(_error(429, "too_many_requests"), ORDER_OK) as (server, client, alerts):
        order = await _place(client)
        assert order["status"] == "resting"
        assert len(server.requests) == 2
        assert not client.orders_paused


# ---------------------------------------------------------------------------
# Unknown outcomes: pause order placement and alert once
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_server_error_pauses_and_alerts_once(fast_asyncio):
    async with _kalshi(UNAVAILABLE) as (server, client, alerts):
        with pytest.raises(RuntimeError, match="Order placement paused"):
            await _place(client)
        assert len(server.requests) == 1
        assert fast_asyncio.sleeps == []
        assert client.orders_paused

        order_ref = server.requests[0][2]["client_order_id"]
        assert order_ref.startswith(client._order_prefix + "-")
        assert len(alerts.messages) == 1
        assert order_ref in alerts.messages[0]
        assert "open orders and positions" in alerts.messages[0]

        with pytest.raises(RuntimeError):
            await _place(client)
        assert len(server.requests) == 1
        assert len(alerts.messages) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [408, 500, 502, 504])
async def test_timeout_and_server_statuses_pause(status):
    async with _kalshi(_error(status, "unavailable")) as (server, client, alerts):
        with pytest.raises(RuntimeError, match="Order placement paused"):
            await _place(client)
        assert len(server.requests) == 1
        assert client.orders_paused
        assert len(alerts.messages) == 1


@pytest.mark.asyncio
async def test_dropped_connection_pauses():
    async with _kalshi(DROP) as (server, client, alerts):
        with pytest.raises(RuntimeError, match="Order placement paused"):
            await _place(client)
        assert len(server.requests) == 1
        assert client.orders_paused
        assert len(alerts.messages) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{"unexpected": True}, "{not json", ["srv-1"]])
async def test_unreadable_success_response_pauses(payload):
    async with _kalshi((201, payload)) as (server, client, alerts):
        with pytest.raises(RuntimeError, match="Order placement paused"):
            await _place(client)
        assert client.orders_paused
        assert len(alerts.messages) == 1


@pytest.mark.asyncio
async def test_concurrent_failures_alert_once():
    async with _kalshi(UNAVAILABLE, UNAVAILABLE) as (server, client, alerts):
        results = await asyncio.gather(_place(client), _place(client), return_exceptions=True)
        assert all(isinstance(r, RuntimeError) for r in results)
        assert len(server.requests) == 2
        assert len(alerts.messages) == 1


@pytest.mark.asyncio
async def test_failing_alert_still_raises(caplog):
    async def broken(message):
        raise ConnectionError("telegram down")

    async with _kalshi(UNAVAILABLE) as (server, client, alerts):
        client.on_orders_paused = broken
        with pytest.raises(RuntimeError, match="Order placement paused"):
            await _place(client)
        assert client.orders_paused
        assert "Order pause alert failed" in caplog.text


@pytest.mark.asyncio
async def test_hanging_alert_still_raises(caplog):
    async def hangs(message):
        await asyncio.Event().wait()

    async with _kalshi(UNAVAILABLE) as (server, client, alerts):
        client.on_orders_paused = hangs
        client._PAUSE_ALERT_TIMEOUT = 0.05
        with pytest.raises(RuntimeError, match="Order placement paused"):
            await asyncio.wait_for(_place(client), timeout=5)
        assert client.orders_paused
        assert "Order pause alert failed" in caplog.text


@pytest.mark.asyncio
async def test_pause_without_alert_callback():
    async with _kalshi(UNAVAILABLE) as (server, client, alerts):
        client.on_orders_paused = None
        with pytest.raises(RuntimeError, match="Order placement paused"):
            await _place(client)
        assert client.orders_paused


# ---------------------------------------------------------------------------
# Retries
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_cancel_retries_server_errors(fast_asyncio):
    async with _kalshi(UNAVAILABLE, UNAVAILABLE, CANCEL_OK) as (server, client, alerts):
        client._order_tickers["srv-1"] = TICKER
        result = await client.cancel_order("srv-1")
        assert result["order_id"] == "srv-1"
        assert [r[:2] for r in server.requests] == [("DELETE", "/trade-api/v2/portfolio/events/orders/srv-1")] * 3
        assert fast_asyncio.sleeps == [1, 2]


@pytest.mark.asyncio
async def test_cancel_retries_dropped_connections(fast_asyncio):
    # aiohttp resends an idempotent request once by itself, so drop twice to reach the client's retry.
    async with _kalshi(DROP, DROP, CANCEL_OK) as (server, client, alerts):
        client._order_tickers["srv-1"] = TICKER
        result = await client.cancel_order("srv-1")
        assert result["order_id"] == "srv-1"
        assert len(server.requests) == 3
        assert fast_asyncio.sleeps == [1]


@pytest.mark.asyncio
async def test_cancel_after_one_dropped_connection():
    async with _kalshi(DROP, CANCEL_OK) as (server, client, alerts):
        client._order_tickers["srv-1"] = TICKER
        result = await client.cancel_order("srv-1")
        assert result["order_id"] == "srv-1"
        assert len(server.requests) == 2


@pytest.mark.asyncio
async def test_cancel_gives_up_after_retries(fast_asyncio):
    async with _kalshi(UNAVAILABLE, UNAVAILABLE, UNAVAILABLE, UNAVAILABLE) as (server, client, alerts):
        client._order_tickers["srv-1"] = TICKER
        with pytest.raises(KalshiAPIError) as raised:
            await client.cancel_order("srv-1")
        assert raised.value.status_code == 503
        assert len(server.requests) == 4
        assert fast_asyncio.sleeps == [1, 2, 4]


@pytest.mark.asyncio
async def test_cancel_does_not_retry_rejections():
    async with _kalshi(_error(404, "not_found")) as (server, client, alerts):
        client._order_tickers["srv-1"] = TICKER
        with pytest.raises(KalshiAPIError) as raised:
            await client.cancel_order("srv-1")
        assert raised.value.status_code == 404
        assert len(server.requests) == 1


@pytest.mark.asyncio
async def test_batch_cancel_retries_server_errors():
    async with _kalshi() as (server, client, alerts):
        server.responses = [
            (200, {"orders": [
                {"order_id": "srv-1", "ticker": TICKER, "client_order_id": client._order_prefix + "-abc"},
                {"order_id": "manual-1", "ticker": TICKER, "client_order_id": "manual-1"},
            ], "cursor": ""}),
            UNAVAILABLE,
            CANCEL_OK,
        ]
        result = await client.batch_cancel_all()
        assert len(result["orders"]) == 1
        assert [r[:2] for r in server.requests] == [
            ("GET", "/trade-api/v2/portfolio/orders"),
            ("DELETE", "/trade-api/v2/portfolio/events/orders/srv-1"),
            ("DELETE", "/trade-api/v2/portfolio/events/orders/srv-1"),
        ]


@pytest.mark.asyncio
async def test_order_group_post_is_not_retried():
    async with _kalshi(UNAVAILABLE) as (server, client, alerts):
        with pytest.raises(KalshiAPIError) as raised:
            await client.create_order_group()
        assert raised.value.status_code == 503
        assert len(server.requests) == 1
        assert not client.orders_paused
