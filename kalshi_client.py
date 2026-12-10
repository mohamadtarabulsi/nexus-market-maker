"""Kalshi REST API client — async, RSA-PSS auth, token bucket rate limiting.

Handles all KXBTC trading operations with correct field names per the v2 OpenAPI spec.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import time
from decimal import Decimal, ROUND_CEILING
from urllib.parse import quote, urlparse
from uuid import uuid4

import aiohttp
from dotenv import load_dotenv

from kalshi_auth import load_credentials, sign_headers, use_demo

load_dotenv()

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Custom exception
# ---------------------------------------------------------------------------

class KalshiAPIError(Exception):
    """Raised on non-retryable HTTP errors from the Kalshi API."""

    def __init__(self, status_code: int, body: str, method: str, path: str):
        self.status_code = status_code
        self.body = body
        self.method = method
        self.path = path
        super().__init__(
            f"KalshiAPIError {status_code} {method} {path}: {body[:300]}"
        )


# ---------------------------------------------------------------------------
# Token bucket rate limiter
# ---------------------------------------------------------------------------

class _TokenBucket:
    """Async token bucket for rate limiting."""

    def __init__(self, rate: float, capacity: float):
        self._rate = rate
        self._capacity = capacity
        self._tokens = capacity
        self._last = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        while True:
            async with self._lock:
                now = time.monotonic()
                elapsed = now - self._last
                self._tokens = min(self._capacity, self._tokens + elapsed * self._rate)
                self._last = now
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return
                wait = (1.0 - self._tokens) / self._rate
            # Release lock before sleeping so other coroutines can proceed
            await asyncio.sleep(wait)


# ---------------------------------------------------------------------------
# Fields we extract from live market responses
# ---------------------------------------------------------------------------

_BTC_SERIES = ["KXBTC", "KXBTC15M", "KXBTCD"]

_MARKET_FIELDS = (
    "ticker",
    "yes_bid_dollars",
    "yes_ask_dollars",
    "no_bid_dollars",
    "no_ask_dollars",
    "last_price_dollars",
    "close_time",
    "yes_sub_title",
    "no_sub_title",
    "floor_strike",
    "cap_strike",
    "strike_type",
    "open_time",
    "result",
    "status",
    "event_ticker",
    "market_type",
    "notional_value_dollars",
    "volume_fp",
    "volume_24h_fp",
    "open_interest_fp",
)


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------

class KalshiClient:
    """Async Kalshi REST API client with signed requests and rate limiting.

    Usage:
        client = KalshiClient()
        balance = await client.get_balance()
        await client.close()
    """

    _PROD_BASE = "https://external-api.kalshi.com/trade-api/v2"
    _DEMO_BASE = "https://external-api.demo.kalshi.co/trade-api/v2"

    _RETRYABLE_STATUSES = frozenset({429, 500, 501, 502, 503, 504})
    _MAX_RETRIES = 3
    _RETRY_BACKOFFS = (1, 2, 4)  # seconds
    _PAUSE_ALERT_TIMEOUT = 10  # seconds

    def __init__(self):
        self.demo = use_demo()
        self.base_url = self._DEMO_BASE if self.demo else self._PROD_BASE
        self._api_path_prefix = urlparse(self.base_url).path
        self._api_key, self._private_key = load_credentials()
        self._order_prefix = os.getenv("KALSHI_ORDER_PREFIX", "nexus").strip()
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,20}", self._order_prefix):
            raise ValueError("KALSHI_ORDER_PREFIX must be 1–20 letters, digits, underscores or hyphens.")
        self._order_tickers: dict[str, str] = {}
        self._orders_paused = False
        # Optional async callback(message) awaited once when order placement pauses.
        self.on_orders_paused = None

        # Lazy session
        self._session: aiohttp.ClientSession | None = None

        # Rate limiters
        self._read_bucket = _TokenBucket(rate=20, capacity=20)
        self._write_bucket = _TokenBucket(rate=10, capacity=10)

        # Series info cache
        self._series_cache: dict | None = None
        self._series_cache_time: float = 0

    # ------------------------------------------------------------------
    # Session management
    # ------------------------------------------------------------------

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()
        self._session = None

    @property
    def orders_paused(self) -> bool:
        return self._orders_paused

    # ------------------------------------------------------------------
    # Request signing
    # ------------------------------------------------------------------

    def _sign_request(self, method: str, path: str) -> dict:
        return sign_headers(self._api_key, self._private_key, method, self._api_path_prefix + path)

    # ------------------------------------------------------------------
    # Core HTTP
    # ------------------------------------------------------------------

    async def _request(
        self,
        method: str,
        path: str,
        params: dict | None = None,
        json_body: dict | None = None,
        is_write: bool = False,
    ) -> dict:
        """Execute an authenticated API request with rate limiting and retry."""
        if is_write and not self.demo and os.getenv("KALSHI_ENABLE_LIVE_TRADING") != "true":
            raise RuntimeError("Set KALSHI_ENABLE_LIVE_TRADING=true to allow production order actions.")
        # Rate limit
        if is_write:
            await self._write_bucket.acquire()
        else:
            await self._read_bucket.acquire()

        url = f"{self.base_url}{path}"
        timeout = aiohttp.ClientTimeout(total=10)

        last_status = None
        last_body = ""
        # POST writes only retry 429; cancels also retry server and network errors, like reads.
        retry_errors = not is_write or method == "DELETE"

        for attempt in range(self._MAX_RETRIES + 1):
            headers = {
                "Accept": "application/json",
                "Content-Type": "application/json",
            }
            if self._private_key:
                headers.update(self._sign_request(method, path))

            session = await self._get_session()
            try:
                async with session.request(
                    method,
                    url,
                    headers=headers,
                    params=params,
                    json=json_body,
                    timeout=timeout,
                    allow_redirects=False,
                ) as resp:
                    if 200 <= resp.status < 300:
                        return await resp.json()

                    last_status = resp.status
                    last_body = await resp.text()

                    retryable = resp.status in self._RETRYABLE_STATUSES if retry_errors else resp.status == 429
                    if retryable and attempt < self._MAX_RETRIES:
                        backoff = self._RETRY_BACKOFFS[attempt]
                        logger.warning(
                            "kalshi: %s %s returned %d, retry %d/%d in %ds",
                            method, path, resp.status, attempt + 1, self._MAX_RETRIES, backoff,
                        )
                        await asyncio.sleep(backoff)
                        continue

                    # Non-retryable or out of retries
                    raise KalshiAPIError(resp.status, last_body, method, path)

            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                if retry_errors and attempt < self._MAX_RETRIES:
                    backoff = self._RETRY_BACKOFFS[attempt]
                    logger.warning(
                        "kalshi: %s %s network error %s, retry %d/%d in %ds",
                        method, path, e, attempt + 1, self._MAX_RETRIES, backoff,
                    )
                    await asyncio.sleep(backoff)
                    continue
                raise KalshiAPIError(0, str(e), method, path)

        # Should not reach here
        raise KalshiAPIError(last_status or 0, last_body, method, path)

    # ------------------------------------------------------------------
    # Market Data
    # ------------------------------------------------------------------

    async def get_btc_markets(self) -> list[dict]:
        """GET /markets — all open BTC markets across KXBTC, KXBTC15M, KXBTCD."""
        all_markets = []
        for series in _BTC_SERIES:
            params = {
                "series_ticker": series,
                "status": "open",
                "mve_filter": "exclude",
            }
            try:
                data = await self._request("GET", "/markets", params=params)
                markets = data.get("markets", [])
                for m in markets:
                    extracted = {}
                    for field in _MARKET_FIELDS:
                        if field in m:
                            extracted[field] = m[field]
                    all_markets.append(extracted)
            except Exception as e:
                logger.warning("Failed to fetch %s markets: %s", series, e)
        return all_markets

    async def get_orderbook(self, ticker: str, depth: int = 10) -> dict:
        """GET /markets/{ticker}/orderbook?depth={depth}

        Response key is orderbook_fp with yes_dollars and no_dollars arrays.
        Each entry is [price_string, count_string] sorted ascending.
        Best bid = LAST element. Parses with Decimal.
        """
        params = {"depth": depth}
        data = await self._request("GET", f"/markets/{ticker}/orderbook", params=params)
        ob = data["orderbook_fp"]

        def parse_levels(levels: list) -> list:
            return [
                (Decimal(entry[0]), Decimal(entry[1]))
                for entry in levels
            ]

        return {
            "yes_dollars": parse_levels(ob.get("yes_dollars", [])),
            "no_dollars": parse_levels(ob.get("no_dollars", [])),
        }

    async def get_market(self, ticker: str) -> dict:
        """GET /markets/{ticker}"""
        data = await self._request("GET", f"/markets/{ticker}")
        return data.get("market", data)

    async def get_series_info(self, series_ticker: str = "KXBTC") -> dict:
        """GET /series/{series_ticker} — cached for 1 hour.

        Returns fee_type, fee_multiplier (as Decimal), and other series metadata.
        """
        now = time.monotonic()
        if self._series_cache is not None and (now - self._series_cache_time) < 3600:
            return self._series_cache

        data = await self._request("GET", f"/series/{series_ticker}")
        series = data.get("series", data)
        series["fee_multiplier"] = Decimal(str(series["fee_multiplier"]))

        self._series_cache = series
        self._series_cache_time = time.monotonic()
        return series

    # ------------------------------------------------------------------
    # Historical
    # ------------------------------------------------------------------

    async def get_historical_btc_markets(self, max_events: int = 10) -> list[dict]:
        """Fetch settled BTC markets across all series.

        For each series, fetches settled events then markets per event.
        """
        all_markets: list[dict] = []

        for series in _BTC_SERIES:
            # Step 1: Get settled events for this series
            events: list[dict] = []
            cursor = ""
            for _ in range(max_events):
                params: dict = {"series_ticker": series, "status": "settled"}
                if cursor:
                    params["cursor"] = cursor
                try:
                    data = await self._request("GET", "/events", params=params)
                except Exception:
                    break
                events.extend(data.get("events", []))
                cursor = data.get("cursor", "")
                if not cursor:
                    break

            # Step 2: Fetch markets per event
            for event in events[:max_events]:
                event_ticker = event.get("event_ticker", "")
                if not event_ticker:
                    continue
                try:
                    data = await self._request(
                        "GET", "/markets", params={"event_ticker": event_ticker}
                    )
                    all_markets.extend(data.get("markets", []))
                except Exception as e:
                    logger.warning("Failed to fetch markets for %s: %s", event_ticker, e)

        logger.info(
            "Fetched %d historical BTC markets across %d series",
            len(all_markets), len(_BTC_SERIES),
        )
        return all_markets

    # ------------------------------------------------------------------
    # Portfolio
    # ------------------------------------------------------------------

    async def get_balance(self) -> Decimal:
        """GET /portfolio/balance — returns balance in dollars as Decimal.

        API returns integer cents. We divide by 100.
        """
        data = await self._request("GET", "/portfolio/balance")
        cents = data["balance"]
        return Decimal(cents) / Decimal(100)

    async def get_positions(self, ticker: str | None = None) -> list[dict]:
        """GET /portfolio/positions — response key is 'market_positions'."""
        params = {}
        if ticker:
            params["ticker"] = ticker
        data = await self._request("GET", "/portfolio/positions", params=params or None)
        return data["market_positions"]

    async def get_fills(self, ticker: str | None = None, limit: int = 100) -> list[dict]:
        """GET /portfolio/fills"""
        params = {"limit": str(limit)}
        if ticker:
            params["ticker"] = ticker
        data = await self._request("GET", "/portfolio/fills", params=params)
        return data["fills"]

    # ------------------------------------------------------------------
    # Orders
    # ------------------------------------------------------------------

    async def create_order(
        self,
        ticker: str,
        side: str,
        count: int,
        price: Decimal,
        action: str = "buy",
        post_only: bool = False,
        time_in_force: str = "good_till_canceled",
    ) -> dict:
        """Translate outcome-side rules into the exchange's single YES book."""
        if self._orders_paused:
            raise RuntimeError("An earlier order needs reconciliation before restarting the bot.")
        if (side not in ("yes", "no") or action not in ("buy", "sell")
                or count <= 0 or not Decimal(0) < price < Decimal(1)):
            raise ValueError("Invalid outcome, order action, quantity or price.")

        yes_bid = (side == "yes") == (action == "buy")
        yes_price = price if side == "yes" else Decimal(1) - price
        order_ref = f"{self._order_prefix}-{uuid4().hex}"
        body = {
            "ticker": ticker,
            "side": "bid" if yes_bid else "ask",
            "count": f"{count:.2f}",
            "price": f"{yes_price:.4f}",
            "client_order_id": order_ref,
            "time_in_force": time_in_force,
            "self_trade_prevention_type": "taker_at_cross",
        }
        if post_only:
            body.update(post_only=True, expiration_time=int(time.time()) + 300, cancel_order_on_pause=True)

        path = "/portfolio/events/orders"
        try:
            result = await self._request("POST", path, json_body=body, is_write=True)
            order_id = result["order_id"]
            self._order_tickers[order_id] = ticker
            filled = Decimal(result["fill_count"])
            remaining = Decimal(result["remaining_count"])
            normalized = {
                **result,
                "fill_count_fp": result["fill_count"],
                "remaining_count_fp": result["remaining_count"],
                "status": "executed" if filled == count else ("resting" if remaining else "canceled"),
            }
            if filled:
                average_yes = Decimal(result["average_fill_price"])
                outcome_price = average_yes if side == "yes" else Decimal(1) - average_yes
                rate = Decimal(result["average_fee_paid"])
                cost_type = "maker" if post_only else "taker"
                normalized[f"{cost_type}_fill_cost_dollars"] = str(outcome_price * filled)
                normalized[f"{cost_type}_fees_dollars"] = str(rate * filled)
            return normalized
        except KalshiAPIError as exc:
            # A 4xx other than 408 is a definite rejection; anything else leaves the outcome unknown.
            if 400 <= exc.status_code < 500 and exc.status_code != 408:
                raise
        except (KeyError, TypeError, ValueError, ArithmeticError):
            pass
        already_paused = self._orders_paused
        self._orders_paused = True
        if not already_paused and self.on_orders_paused is not None:
            try:
                await asyncio.wait_for(
                    self.on_orders_paused(
                        f"Kalshi could not confirm order {order_ref}, so new orders are paused. "
                        "Check open orders and positions on Kalshi, then restart the bot."
                    ),
                    timeout=self._PAUSE_ALERT_TIMEOUT,
                )
            except Exception:
                logger.exception("Order pause alert failed")
        raise RuntimeError(
            f"Could not confirm order {order_ref}. Order placement paused. Check Kalshi before restarting."
        )

    async def cancel_order(self, order_id: str) -> dict:
        ticker = self._order_tickers.get(order_id)
        if ticker is None:
            order = await self._request("GET", f"/portfolio/orders/{quote(order_id, safe='')}")
            ticker = order["order"]["ticker"]
        return await self._request(
            "DELETE", f"/portfolio/events/orders/{quote(order_id, safe='')}",
            params={"market_ticker": ticker}, is_write=True,
        )

    async def batch_cancel_all(self) -> dict:
        """Cancel resting orders belonging to this bot's client order prefix."""
        params = {"status": "resting", "limit": 100}
        seen = set()
        orders = {}
        while True:
            page = await self._request("GET", "/portfolio/orders", params=params)
            for order in page["orders"]:
                if (order.get("client_order_id") or "").startswith(self._order_prefix + "-"):
                    orders[order["order_id"]] = order["ticker"]
            cursor = page.get("cursor")
            if not cursor:
                break
            if cursor in seen:
                raise RuntimeError("Kalshi repeated an orders cursor.")
            seen.add(cursor)
            params["cursor"] = cursor

        self._order_tickers.update(orders)
        failures = []
        results = []
        for order_id in orders:
            try:
                results.append(await self.cancel_order(order_id))
            except KalshiAPIError as exc:
                failures.append((order_id, exc.status_code))
        if failures:
            raise RuntimeError(f"Could not confirm cancellation for {failures}.")
        return {"orders": results}

    async def create_order_group(self, contracts_limit: int = 20) -> dict:
        """POST /portfolio/order_groups/create"""
        body = {"subaccount": 0, "contracts_limit_fp": f"{contracts_limit}.00"}
        return await self._request(
            "POST", "/portfolio/order_groups/create", json_body=body, is_write=True
        )

    # ------------------------------------------------------------------
    # Fees
    # ------------------------------------------------------------------

    async def calculate_fee(
        self,
        price: Decimal,
        contracts: int,
        is_taker: bool = False,
        series_ticker: str = "KXBTC",
    ) -> Decimal:
        """Calculate trading fee based on series fee structure.

        Quadratic: ceil(fee_multiplier * contracts * price * (1 - price))
        Minimum: Decimal("0.01")
        """
        info = await self.get_series_info(series_ticker)
        fee_type = info["fee_type"]
        fee_multiplier = info["fee_multiplier"]

        if fee_type == "quadratic_with_maker_fees":
            if is_taker:
                effective_multiplier = fee_multiplier
            else:
                effective_multiplier = fee_multiplier * Decimal("0.25")  # maker discount
            raw_fee = effective_multiplier * Decimal(contracts) * price * (Decimal(1) - price)
            fee = raw_fee.quantize(Decimal("0.01"), rounding=ROUND_CEILING)
        elif fee_type == "quadratic":
            raw_fee = fee_multiplier * Decimal(contracts) * price * (Decimal(1) - price)
            # Ceil to 2 decimal places
            fee = raw_fee.quantize(Decimal("0.01"), rounding=ROUND_CEILING)
        else:
            # flat fee — just use multiplier
            fee = fee_multiplier * Decimal(contracts)
            fee = fee.quantize(Decimal("0.01"), rounding=ROUND_CEILING)

        # Enforce minimum
        return max(fee, Decimal("0.01"))
