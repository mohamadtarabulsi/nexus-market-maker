"""Live BTC price feed from BRTI constituent exchanges via WebSocket.

Connects to Coinbase and Kraken WebSocket feeds (both BRTI constituents)
to get real-time BTC-USD trade prices.  Provides a BRTI proxy price,
candle aggregation, rolling log returns, and EWMA volatility.

BRTI settles on Coinbase, Kraken, Bitstamp, Gemini, LMAX,
Bullish, and Crypto.com.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import List, Optional

import aiohttp
import numpy as np
import websockets

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Custom exceptions
# ---------------------------------------------------------------------------

class StaleDataError(Exception):
    """Raised when all price feeds are stale (>30s without update)."""
    pass


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

COINBASE_WS_URL = "wss://ws-feed.exchange.coinbase.com"
KRAKEN_WS_URL = "wss://ws.kraken.com"
BITSTAMP_WS_URL = "wss://ws.bitstamp.net"
GEMINI_WS_URL = "wss://api.gemini.com/v1/marketdata/BTCUSD"
COINBASE_REST_BASE = "https://api.exchange.coinbase.com"

STALENESS_THRESHOLD = 30.0  # seconds
MAX_RECONNECT_DELAY = 60.0  # seconds
EWMA_LAMBDA = 0.93
CANDLE_MAXLEN = 1500  # 25 hours of 1-min candles
CANDLES_PER_REQUEST = 300  # Coinbase REST max per call


# ---------------------------------------------------------------------------
# PriceFeed
# ---------------------------------------------------------------------------

class PriceFeed:
    """Real-time BTC price aggregation from Coinbase, Kraken, Bitstamp, and Gemini WebSockets.

    Attributes:
        coinbase_price: Latest Coinbase trade price (Decimal).
        kraken_price: Latest Kraken trade price (Decimal).
        bitstamp_price: Latest Bitstamp trade price (Decimal).
        gemini_price: Latest Gemini trade price (Decimal).
        coinbase_last_update: time.time() of last Coinbase message.
        kraken_last_update: time.time() of last Kraken message.
        bitstamp_last_update: time.time() of last Bitstamp message.
        gemini_last_update: time.time() of last Gemini message.
        candle_closes_1min: Rolling 25-hour window of 1-min close prices.
        current_candle_prices: Trade prices accumulated within the current minute.
        returns_15min: Rolling 15-minute log returns (np.ndarray).
        returns_1hr: Rolling 1-hour log returns (np.ndarray).
        ewma_vol: EWMA volatility on 5-min returns with lambda=0.93.
    """

    def __init__(self) -> None:
        # Latest prices from each exchange
        self.coinbase_price: Optional[Decimal] = None
        self.kraken_price: Optional[Decimal] = None
        self.bitstamp_price: Optional[Decimal] = None
        self.gemini_price: Optional[Decimal] = None

        # Timestamps of last updates
        self.coinbase_last_update: float = 0.0
        self.kraken_last_update: float = 0.0
        self.bitstamp_last_update: float = 0.0
        self.gemini_last_update: float = 0.0

        # Candle data
        self.candle_closes_1min: deque = deque(maxlen=CANDLE_MAXLEN)
        self.current_candle_prices: List[Decimal] = []
        self._candle_ranges: deque = deque(maxlen=60)

        # Derived analytics
        self.returns_15min: np.ndarray = np.array([])
        self.returns_1hr: np.ndarray = np.array([])
        self.ewma_vol: float = 0.0

        # Incremental return deques
        self._returns_15min_deque: deque = deque(maxlen=1000)
        self._returns_1hr_deque: deque = deque(maxlen=500)

        # WebSocket tasks for close()
        self._ws_tasks: list[asyncio.Task] = []

    # ------------------------------------------------------------------
    # Subscribe message builders
    # ------------------------------------------------------------------

    @staticmethod
    def _coinbase_subscribe_message() -> dict:
        """Return the Coinbase WebSocket subscribe message."""
        return {
            "type": "subscribe",
            "channels": [{"name": "matches", "product_ids": ["BTC-USD"]}],
        }

    @staticmethod
    def _kraken_subscribe_message() -> dict:
        """Return the Kraken WebSocket subscribe message."""
        return {
            "event": "subscribe",
            "pair": ["XBT/USD"],
            "subscription": {"name": "trade"},
        }

    @staticmethod
    def _bitstamp_subscribe_message() -> dict:
        """Return the Bitstamp WebSocket subscribe message."""
        return {
            "event": "bts:subscribe",
            "data": {"channel": "live_trades_btcusd"},
        }

    # ------------------------------------------------------------------
    # Message handlers
    # ------------------------------------------------------------------

    def _handle_coinbase_message(self, msg: dict) -> None:
        """Parse a Coinbase WebSocket message and update state.

        Coinbase match messages have format:
            {"type": "match", "price": "87234.50", ...}
        """
        try:
            if not isinstance(msg, dict):
                return
            if msg.get("type") != "match":
                return
            price_str = msg.get("price")
            if price_str is None:
                return
            price = Decimal(price_str)
            self.coinbase_price = price
            self.coinbase_last_update = time.time()
            self.current_candle_prices.append(price)
        except Exception:
            logger.warning("Failed to parse Coinbase message: %s", msg, exc_info=True)

    def _handle_kraken_message(self, msg) -> None:
        """Parse a Kraken WebSocket message and update state.

        Kraken trade messages have format:
            [channelID, [[price, volume, time, side, orderType, misc], ...],
             "trade", "XBT/USD"]
        """
        try:
            if not isinstance(msg, list):
                return
            if len(msg) < 4:
                return
            # msg[2] should be "trade"
            if msg[-2] != "trade":
                return
            trades = msg[1]
            if not isinstance(trades, list) or len(trades) == 0:
                return
            # Take the most recent trade (last in the list)
            last_trade = trades[-1]
            price_str = last_trade[0]
            price = Decimal(price_str)
            self.kraken_price = price
            self.kraken_last_update = time.time()
            self.current_candle_prices.append(price)
        except Exception:
            logger.warning("Failed to parse Kraken message: %s", msg, exc_info=True)

    def _handle_bitstamp_message(self, msg: dict) -> None:
        """Parse a Bitstamp WebSocket message and update state.

        Bitstamp live trade messages have format:
            {"event": "trade", "channel": "live_trades_btcusd",
             "data": {"price": 72345.67, ...}}

        Price is a number.  Bitstamp prices are supplementary to the BRTI
        proxy only — they are NOT appended to current_candle_prices to
        avoid double-counting with Coinbase/Kraken in candle aggregation.
        """
        try:
            if not isinstance(msg, dict):
                return
            if msg.get("event") != "trade":
                return
            data = msg.get("data")
            if not isinstance(data, dict):
                return
            raw_price = data.get("price")
            if raw_price is None:
                return
            price = Decimal(str(raw_price))
            if price <= 0:
                return
            self.bitstamp_price = price
            self.bitstamp_last_update = time.time()
        except Exception:
            logger.warning("Failed to parse Bitstamp message: %s", msg, exc_info=True)

    def _handle_gemini_message(self, msg: dict) -> None:
        """Parse a Gemini WebSocket market-data message and update state.

        Gemini update messages have format:
            {"type": "update", "events": [
                {"type": "trade", "price": "72345.67", ...}, ...
            ]}

        Price is a string.  Gemini prices are supplementary to the BRTI
        proxy only — they are NOT appended to current_candle_prices.
        Takes the last trade in a batch (most recent).
        """
        try:
            if not isinstance(msg, dict):
                return
            if msg.get("type") != "update":
                return
            events = msg.get("events")
            if not isinstance(events, list) or len(events) == 0:
                return
            trade_price: Optional[Decimal] = None
            for event in events:
                if not isinstance(event, dict):
                    continue
                if event.get("type") != "trade":
                    continue
                price_str = event.get("price")
                if price_str is None:
                    continue
                trade_price = Decimal(str(price_str))
            if trade_price is None or trade_price <= 0:
                return
            self.gemini_price = trade_price
            self.gemini_last_update = time.time()
        except Exception:
            logger.warning("Failed to parse Gemini message: %s", msg, exc_info=True)

    # ------------------------------------------------------------------
    # BRTI proxy and staleness
    # ------------------------------------------------------------------

    def get_brti_proxy(self) -> Decimal:
        """Average of all fresh exchange prices as a 4-source BRTI proxy.

        Averages Coinbase, Kraken, Bitstamp, and Gemini feeds.  Any feed
        stale >30s is excluded.  If all are stale, raises StaleDataError.
        """
        now = time.time()
        fresh_prices: List[Decimal] = []

        if (self.coinbase_price is not None
                and (now - self.coinbase_last_update) <= STALENESS_THRESHOLD):
            fresh_prices.append(self.coinbase_price)

        if (self.kraken_price is not None
                and (now - self.kraken_last_update) <= STALENESS_THRESHOLD):
            fresh_prices.append(self.kraken_price)

        if (self.bitstamp_price is not None
                and (now - self.bitstamp_last_update) <= STALENESS_THRESHOLD):
            fresh_prices.append(self.bitstamp_price)

        if (self.gemini_price is not None
                and (now - self.gemini_last_update) <= STALENESS_THRESHOLD):
            fresh_prices.append(self.gemini_price)

        if not fresh_prices:
            raise StaleDataError(
                "All price feeds (Coinbase, Kraken, Bitstamp, Gemini) are stale "
                f"(>{STALENESS_THRESHOLD:.0f}s without update)"
            )

        return sum(fresh_prices, Decimal(0)) / len(fresh_prices)

    def get_price_staleness(self) -> float:
        """Seconds since the most recent price update from any feed."""
        candidates = []
        if self.coinbase_price is not None:
            candidates.append(self.coinbase_last_update)
        if self.kraken_price is not None:
            candidates.append(self.kraken_last_update)
        if self.bitstamp_price is not None:
            candidates.append(self.bitstamp_last_update)
        if self.gemini_price is not None:
            candidates.append(self.gemini_last_update)
        if not candidates:
            return float("inf")
        return time.time() - max(candidates)

    # ------------------------------------------------------------------
    # Volatility spike detection
    # ------------------------------------------------------------------

    def is_vol_spike(self) -> bool:
        """Check if current 1-min candle range exceeds 2x the avg 60-candle range.

        Returns True if the current minute's price range is more than twice
        the average range of the last 60 completed candles.
        """
        if not self.current_candle_prices or len(self._candle_ranges) == 0:
            return False

        current_high = max(self.current_candle_prices)
        current_low = min(self.current_candle_prices)
        current_range = current_high - current_low

        avg_range = sum(self._candle_ranges) / len(self._candle_ranges)

        return current_range > 2 * avg_range

    # ------------------------------------------------------------------
    # Candle and return computations
    # ------------------------------------------------------------------

    def compute_returns(self, period_minutes: int) -> np.ndarray:
        """Compute log returns: ln(close[i] / close[i - period]).

        Args:
            period_minutes: Number of minutes for each return period.

        Returns:
            numpy array of log returns.
        """
        closes = list(self.candle_closes_1min)
        n = len(closes)
        if n <= period_minutes:
            return np.array([])

        returns = []
        for i in range(period_minutes, n):
            current = float(closes[i])
            previous = float(closes[i - period_minutes])
            if previous > 0 and current > 0:
                returns.append(math.log(current / previous))
        return np.array(returns)

    def get_regime_returns(self, period_minutes: int) -> np.ndarray:
        """Return subset of historical returns matching current vol regime.

        Falls back to all returns if insufficient data or small bucket.
        """
        all_returns = self.compute_returns(period_minutes)
        if len(all_returns) < 200:
            return all_returns

        recent_returns = all_returns[-60:] if len(all_returns) >= 60 else all_returns
        current_vol = float(np.std(recent_returns))

        rolling_vols = []
        for i in range(60, len(all_returns)):
            window = all_returns[i - 60:i]
            rolling_vols.append(float(np.std(window)))

        if len(rolling_vols) < 100:
            return all_returns

        p33 = float(np.percentile(rolling_vols, 33))
        p67 = float(np.percentile(rolling_vols, 67))

        if current_vol < p33:
            regime = "low"
        elif current_vol > p67:
            regime = "high"
        else:
            regime = "medium"

        regime_returns = []
        for i in range(60, len(all_returns)):
            vol = rolling_vols[i - 60]
            if regime == "low" and vol < p33:
                regime_returns.append(all_returns[i])
            elif regime == "high" and vol > p67:
                regime_returns.append(all_returns[i])
            elif regime == "medium" and p33 <= vol <= p67:
                regime_returns.append(all_returns[i])

        if len(regime_returns) < 100:
            return all_returns

        return np.array(regime_returns)

    def get_60s_return(self) -> float:
        """Log return over the last 60 seconds from candle closes.

        Uses the last two 1-min candle closes as a proxy for 60-second
        price movement.  Returns 0.0 if insufficient data.
        """
        closes = list(self.candle_closes_1min)
        if len(closes) < 2:
            return 0.0
        current = float(closes[-1])
        previous = float(closes[-2])
        if current <= 0 or previous <= 0:
            return 0.0
        return math.log(current / previous)

    def _recompute_ewma_vol(self) -> None:
        """Recompute EWMA volatility on 5-minute returns with lambda=0.93."""
        returns_5 = self.compute_returns(5)
        if len(returns_5) == 0:
            self.ewma_vol = 0.0
            return

        # EWMA variance: var_t = lambda * var_{t-1} + (1 - lambda) * r_t^2
        var = returns_5[0] ** 2
        for r in returns_5[1:]:
            var = EWMA_LAMBDA * var + (1 - EWMA_LAMBDA) * r ** 2

        self.ewma_vol = float(np.sqrt(var))

    def _recompute_all_analytics(self) -> None:
        """Recompute returns and EWMA vol from current candle data."""
        self.returns_15min = self.compute_returns(15)
        self.returns_1hr = self.compute_returns(60)
        self._returns_15min_deque = deque(self.returns_15min.tolist(), maxlen=1000)
        self._returns_1hr_deque = deque(self.returns_1hr.tolist(), maxlen=500)
        self._recompute_ewma_vol()

    # ------------------------------------------------------------------
    # Bootstrap historical data from Coinbase REST
    # ------------------------------------------------------------------

    async def bootstrap_history(self) -> None:
        """Pull last 1500 1-min candles from Coinbase REST API.

        Makes 5 sequential requests of 300 candles each (the REST API max).
        Coinbase candle format: [timestamp, low, high, open, close, volume]
        Close price is at index 4.
        """
        logger.info("Bootstrapping 1500 historical 1-min candles from Coinbase REST")

        all_candles = []
        now = datetime.now(timezone.utc)

        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for batch in range(5):
                # Sliding windows: most recent batch last
                # Batch 0 = oldest 300 candles, batch 4 = newest 300
                end_offset = (4 - batch) * 300  # minutes from now
                start_offset = end_offset + 300

                start_time = now - timedelta(minutes=start_offset)
                end_time = now - timedelta(minutes=end_offset)

                start_iso = start_time.strftime("%Y-%m-%dT%H:%M:%SZ")
                end_iso = end_time.strftime("%Y-%m-%dT%H:%M:%SZ")

                url = (
                    f"{COINBASE_REST_BASE}/products/BTC-USD/candles"
                    f"?granularity=60&start={start_iso}&end={end_iso}"
                )

                async with session.get(url) as resp:
                    if resp.status != 200:
                        logger.error(
                            "Coinbase REST returned %d for batch %d", resp.status, batch
                        )
                        continue
                    candles = await resp.json()

                # Coinbase returns newest first, so reverse to chronological order
                candles.sort(key=lambda c: c[0])
                all_candles.extend(candles)

                logger.info(
                    "Bootstrap batch %d: got %d candles", batch, len(candles)
                )

        # Extract close prices (index 4) and populate deque
        for candle in all_candles:
            close_price = Decimal(str(candle[4]))
            self.candle_closes_1min.append(close_price)

        # Compute candle ranges for vol spike detection
        for i in range(max(0, len(all_candles) - 60), len(all_candles)):
            candle = all_candles[i]
            high = Decimal(str(candle[2]))
            low = Decimal(str(candle[1]))
            self._candle_ranges.append(high - low)

        logger.info(
            "Bootstrap complete: %d candles loaded", len(self.candle_closes_1min)
        )

        # Compute initial analytics
        self._recompute_all_analytics()

    # ------------------------------------------------------------------
    # Candle aggregation loop
    # ------------------------------------------------------------------

    async def candle_aggregation_loop(self) -> None:
        """Every 60 seconds: close current candle, append, update analytics incrementally.

        Takes the last trade price as the candle close. Resets
        current_candle_prices for the next minute.
        """
        while True:
            await asyncio.sleep(60)
            try:
                if self.current_candle_prices:
                    close = self.current_candle_prices[-1]
                    high = max(self.current_candle_prices)
                    low = min(self.current_candle_prices)

                    self.candle_closes_1min.append(close)
                    self._candle_ranges.append(high - low)
                    self.current_candle_prices = []

                    # Incremental return computation
                    closes = list(self.candle_closes_1min)
                    n = len(closes)
                    if n > 15:
                        new_ret = math.log(float(closes[-1]) / float(closes[-16]))
                        self._returns_15min_deque.append(new_ret)
                        self.returns_15min = np.array(self._returns_15min_deque)
                    if n > 60:
                        new_ret = math.log(float(closes[-1]) / float(closes[-61]))
                        self._returns_1hr_deque.append(new_ret)
                        self.returns_1hr = np.array(self._returns_1hr_deque)
                    self._recompute_ewma_vol()

                    logger.debug(
                        "Candle closed: %s | candles=%d | ewma_vol=%.6f",
                        close, len(self.candle_closes_1min), self.ewma_vol,
                    )
                else:
                    logger.warning("No trades in the last 60s, skipping candle")
            except Exception:
                logger.error("Error in candle aggregation", exc_info=True)

    # ------------------------------------------------------------------
    # WebSocket connection loops with auto-reconnect
    # ------------------------------------------------------------------

    async def _ws_connect_coinbase(self) -> None:
        """Connect to Coinbase WebSocket with library ping/pong detection."""
        delay = 1.0
        while True:
            try:
                async with websockets.connect(
                    COINBASE_WS_URL,
                    ping_interval=20,
                    ping_timeout=20,
                    close_timeout=5,
                ) as ws:
                    logger.info("Connected to Coinbase WebSocket")
                    delay = 1.0
                    await ws.send(json.dumps(self._coinbase_subscribe_message()))

                    async for raw_msg in ws:
                        try:
                            msg = json.loads(raw_msg)
                            self._handle_coinbase_message(msg)
                        except json.JSONDecodeError:
                            logger.warning("Coinbase: invalid JSON: %s", raw_msg[:200])

            except (
                websockets.ConnectionClosed,
                websockets.InvalidStatusCode,
                OSError,
            ) as e:
                logger.warning("Coinbase WS disconnected: %s. Reconnecting in %.1fs", e, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, MAX_RECONNECT_DELAY)
            except Exception:
                logger.error("Coinbase WS unexpected error", exc_info=True)
                await asyncio.sleep(delay)
                delay = min(delay * 2, MAX_RECONNECT_DELAY)

    async def _ws_connect_kraken(self) -> None:
        """Connect to Kraken WebSocket with library ping/pong detection."""
        delay = 1.0
        while True:
            try:
                async with websockets.connect(
                    KRAKEN_WS_URL,
                    ping_interval=20,
                    ping_timeout=20,
                    close_timeout=5,
                ) as ws:
                    logger.info("Connected to Kraken WebSocket")
                    delay = 1.0
                    await ws.send(json.dumps(self._kraken_subscribe_message()))

                    async for raw_msg in ws:
                        try:
                            msg = json.loads(raw_msg)
                            self._handle_kraken_message(msg)
                        except json.JSONDecodeError:
                            logger.warning("Kraken: invalid JSON: %s", raw_msg[:200])

            except (
                websockets.ConnectionClosed,
                websockets.InvalidStatusCode,
                OSError,
            ) as e:
                logger.warning("Kraken WS disconnected: %s. Reconnecting in %.1fs", e, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, MAX_RECONNECT_DELAY)
            except Exception:
                logger.error("Kraken WS unexpected error", exc_info=True)
                await asyncio.sleep(delay)
                delay = min(delay * 2, MAX_RECONNECT_DELAY)

    async def _ws_connect_bitstamp(self) -> None:
        """Connect to Bitstamp WebSocket with library ping/pong detection."""
        delay = 1.0
        while True:
            try:
                async with websockets.connect(
                    BITSTAMP_WS_URL,
                    ping_interval=20,
                    ping_timeout=20,
                    close_timeout=5,
                ) as ws:
                    logger.info("Connected to Bitstamp WebSocket")
                    delay = 1.0
                    await ws.send(json.dumps(self._bitstamp_subscribe_message()))

                    async for raw_msg in ws:
                        try:
                            msg = json.loads(raw_msg)
                            self._handle_bitstamp_message(msg)
                        except json.JSONDecodeError:
                            logger.warning("Bitstamp: invalid JSON: %s", raw_msg[:200])

            except (
                websockets.ConnectionClosed,
                websockets.InvalidStatusCode,
                OSError,
            ) as e:
                logger.warning("Bitstamp WS disconnected: %s. Reconnecting in %.1fs", e, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, MAX_RECONNECT_DELAY)
            except Exception:
                logger.error("Bitstamp WS unexpected error", exc_info=True)
                await asyncio.sleep(delay)
                delay = min(delay * 2, MAX_RECONNECT_DELAY)

    async def _ws_connect_gemini(self) -> None:
        """Connect to Gemini WebSocket with library ping/pong detection.

        Gemini market-data streams require no subscribe message — the server
        begins pushing updates immediately after connection.
        """
        delay = 1.0
        while True:
            try:
                async with websockets.connect(
                    GEMINI_WS_URL,
                    ping_interval=20,
                    ping_timeout=20,
                    close_timeout=5,
                ) as ws:
                    logger.info("Connected to Gemini WebSocket")
                    delay = 1.0

                    async for raw_msg in ws:
                        try:
                            msg = json.loads(raw_msg)
                            self._handle_gemini_message(msg)
                        except json.JSONDecodeError:
                            logger.warning("Gemini: invalid JSON: %s", raw_msg[:200])

            except (
                websockets.ConnectionClosed,
                websockets.InvalidStatusCode,
                OSError,
            ) as e:
                logger.warning("Gemini WS disconnected: %s. Reconnecting in %.1fs", e, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, MAX_RECONNECT_DELAY)
            except Exception:
                logger.error("Gemini WS unexpected error", exc_info=True)
                await asyncio.sleep(delay)
                delay = min(delay * 2, MAX_RECONNECT_DELAY)

    # ------------------------------------------------------------------
    # Shutdown
    # ------------------------------------------------------------------

    async def close(self) -> None:
        """Cancel any running WebSocket and candle-aggregation tasks."""
        for task in self._ws_tasks:
            if not task.done():
                task.cancel()
        for task in self._ws_tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._ws_tasks.clear()
        logger.info("PriceFeed closed")

    # ------------------------------------------------------------------
    # Main entry point
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Bootstrap history, then launch WebSocket feeds and candle aggregation.

        Runs three parallel tasks:
        1. Coinbase WebSocket feed
        2. Kraken WebSocket feed
        3. Candle aggregation loop (every 60s)
        """
        await self.bootstrap_history()

        logger.info("Starting WebSocket feeds and candle aggregation loop")
        await asyncio.gather(
            self._ws_connect_coinbase(),
            self._ws_connect_kraken(),
            self.candle_aggregation_loop(),
        )
