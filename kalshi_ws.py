"""Kalshi WebSocket client for real-time market data.

Connects to the Kalshi trade-api WebSocket for ticker updates,
orderbook deltas, fill notifications, and order status updates.
Supports auto-reconnect with exponential backoff.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Callable, Optional

import websockets
from dotenv import load_dotenv

from kalshi_auth import load_credentials, sign_headers, use_demo

load_dotenv()

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_PROD_WS_URL = "wss://external-api-ws.kalshi.com/trade-api/ws/v2"
_DEMO_WS_URL = "wss://external-api-ws.demo.kalshi.co/trade-api/ws/v2"
_WS_PATH = "/trade-api/ws/v2"
MAX_RECONNECT_DELAY = 60.0


# ---------------------------------------------------------------------------
# Pure parse functions
# ---------------------------------------------------------------------------

def _get_field(inner: dict, dollars_name: str, plain_name: str):
    """Try _dollars/_fp suffixed field first, fall back to plain name."""
    val = inner.get(dollars_name)
    if val is not None:
        return val, dollars_name
    val = inner.get(plain_name)
    if val is not None:
        return val, plain_name
    return None, None


def parse_ticker_msg(msg: dict) -> Optional[dict]:
    """Extract yes_bid, yes_ask, market_ticker from a ticker message.

    Checks both _dollars suffixed fields (fixed-point migration) and plain fields.
    Returns None if the message is not a valid ticker message.
    """
    if not isinstance(msg, dict):
        return None
    if msg.get("type") != "ticker":
        return None
    inner = msg.get("msg")
    if not isinstance(inner, dict):
        return None
    market_ticker = inner.get("market_ticker")
    yes_bid, bid_field = _get_field(inner, "yes_bid_dollars", "yes_bid")
    yes_ask, ask_field = _get_field(inner, "yes_ask_dollars", "yes_ask")
    if market_ticker is None or yes_bid is None or yes_ask is None:
        return None
    return {
        "market_ticker": market_ticker,
        "yes_bid": float(yes_bid),
        "yes_ask": float(yes_ask),
        "_bid_field": bid_field,
        "_ask_field": ask_field,
    }


def parse_fill_msg(msg: dict) -> Optional[dict]:
    """Extract order_id, count, yes_price, no_price from a fill message.

    Checks both _dollars/_fp suffixed fields and plain fields.
    Returns None if the message is not a valid fill message.
    """
    if not isinstance(msg, dict):
        return None
    if msg.get("type") != "fill":
        return None
    inner = msg.get("msg")
    if not isinstance(inner, dict):
        return None
    order_id = inner.get("order_id")
    count, count_field = _get_field(inner, "count_fp", "count")
    if order_id is None or count is None:
        return None
    yes_price, _ = _get_field(inner, "yes_price_dollars", "yes_price")
    no_price, _ = _get_field(inner, "no_price_dollars", "no_price")
    return {
        "order_id": order_id,
        "count": float(count) if count is not None else 0,
        "yes_price": float(yes_price) if yes_price is not None else None,
        "no_price": float(no_price) if no_price is not None else None,
        "trade_id": inner.get("trade_id"),
        "_count_field": count_field,
    }


def parse_orderbook_msg(msg: dict) -> Optional[dict]:
    """Extract data from orderbook_snapshot or orderbook_delta messages.

    Kalshi sends:
    - orderbook_snapshot: initial full book with yes_dollars_fp/no_dollars_fp arrays
    - orderbook_delta: incremental update with price_dollars, delta_fp, side

    Returns None if the message is not a valid orderbook message.
    """
    if not isinstance(msg, dict):
        return None
    msg_type = msg.get("type")
    if msg_type not in ("orderbook_delta", "orderbook_snapshot"):
        return None
    inner = msg.get("msg")
    if not isinstance(inner, dict):
        return None
    market_ticker = inner.get("market_ticker")
    if market_ticker is None:
        return None

    if msg_type == "orderbook_snapshot":
        return {
            "market_ticker": market_ticker,
            "snapshot": True,
            "yes": inner.get("yes_dollars_fp", inner.get("yes", [])),
            "no": inner.get("no_dollars_fp", inner.get("no", [])),
        }
    else:  # orderbook_delta
        price, _ = _get_field(inner, "price_dollars", "price")
        delta, _ = _get_field(inner, "delta_fp", "delta")
        return {
            "market_ticker": market_ticker,
            "snapshot": False,
            "side": inner.get("side"),
            "price": float(price) if price is not None else None,
            "delta": float(delta) if delta is not None else None,
        }


def parse_order_update_msg(msg: dict) -> Optional[dict]:
    """Extract order_id and status from a user_orders message.

    Returns None if the message is not a valid user_orders message.
    """
    if not isinstance(msg, dict):
        return None
    if msg.get("type") != "user_orders":
        return None
    inner = msg.get("msg")
    if not isinstance(inner, dict):
        return None
    order_id = inner.get("order_id")
    status = inner.get("status")
    if order_id is None or status is None:
        return None
    return {
        "order_id": order_id,
        "status": status,
        "market_ticker": inner.get("market_ticker"),
    }


# ---------------------------------------------------------------------------
# KalshiWS
# ---------------------------------------------------------------------------

class KalshiWS:
    """Kalshi WebSocket client for real-time market data.

    Attributes:
        current_yes_bid: Latest yes-side bid price (int cents or None).
        current_yes_ask: Latest yes-side ask price (int cents or None).
        current_ticker: Currently subscribed market ticker.
        on_fill: Callback for fill notifications (set by the bot).
        on_order_update: Callback for order status updates (set by the bot).
    """

    def __init__(self, skip_auth: bool = False) -> None:
        self.ws_url = _DEMO_WS_URL if use_demo() else _PROD_WS_URL
        self._api_key, self._private_key = ("", None) if skip_auth else load_credentials()

        # State tracking
        self.current_yes_bid: Optional[float] = None
        self.current_yes_ask: Optional[float] = None
        self.current_ticker: Optional[str] = None
        self._last_ticker_ts: float = 0.0
        self._last_orderbook_ts: float = 0.0

        # Full orderbook for real-time best bid/ask
        self._orderbooks: dict = {}  # ticker -> {"yes": {cents: qty}, "no": {cents: qty}}

        # Callbacks
        self.on_fill: Optional[Callable] = None
        self.on_order_update: Optional[Callable] = None

        # Internal state
        self._ws = None
        self._ws_task: Optional[asyncio.Task] = None
        self._sub_id: int = 0
        self._running: bool = False
        self._active_sids: set = set()  # Kalshi-assigned subscription IDs
        self._last_sub_cmd_id: int = 0  # our id of the most recent subscribe

        # Startup validation: log first 3 raw messages per channel
        self._raw_log_counts: dict = {"ticker": 0, "fill": 0, "orderbook_delta": 0, "user_orders": 0}
        self._format_logged: bool = False

    # ------------------------------------------------------------------
    # Auth
    # ------------------------------------------------------------------

    def _build_auth_headers(self) -> dict:
        return sign_headers(self._api_key, self._private_key, "GET", _WS_PATH)

    # ------------------------------------------------------------------
    # Staleness helpers
    # ------------------------------------------------------------------

    def ticker_age(self) -> float:
        """Seconds since the last ticker update. Returns inf if never received."""
        if self._last_ticker_ts == 0.0:
            return float("inf")
        return time.time() - self._last_ticker_ts

    def orderbook_age(self) -> float:
        """Seconds since the last orderbook update. Returns inf if never received."""
        if self._last_orderbook_ts == 0.0:
            return float("inf")
        return time.time() - self._last_orderbook_ts

    # ------------------------------------------------------------------
    # Subscribe / unsubscribe
    # ------------------------------------------------------------------

    async def subscribe(self, ticker: str) -> None:
        """Subscribe to ticker, orderbook_delta, fill, and user_orders for a market."""
        self.current_ticker = ticker
        # Clear stale prices and orderbook from previous contract
        self.current_yes_bid = None
        self.current_yes_ask = None
        self._orderbooks.pop(ticker, None)  # force fresh snapshot
        self._sub_id += 1
        # Clear any stale sids — only capture from confirmations matching this cmd_id
        self._active_sids.clear()
        self._last_sub_cmd_id = self._sub_id
        sub_msg = {
            "id": self._sub_id,
            "cmd": "subscribe",
            "params": {
                "channels": ["ticker", "orderbook_delta", "fill", "user_orders"],
                "market_tickers": [ticker],
            },
        }
        if self._ws is not None:
            await self._ws.send(json.dumps(sub_msg))
            logger.info("kalshi_ws: subscribed to %s (id=%d)", ticker, self._sub_id)

    def _update_best_prices(self, ticker: str) -> None:
        """Recompute best bid/ask from the full orderbook."""
        if ticker != self.current_ticker:
            return  # only update prices for the active contract
        book = self._orderbooks.get(ticker, {})
        yes_book = book.get("yes", {})
        no_book = book.get("no", {})

        # Clean near-zero quantities (floating point artifacts)
        for price in list(yes_book.keys()):
            if yes_book[price] < 0.01:
                del yes_book[price]
        for price in list(no_book.keys()):
            if no_book[price] < 0.01:
                del no_book[price]

        yes_bid_cents = max(yes_book.keys()) if yes_book else None
        no_bid_cents = max(no_book.keys()) if no_book else None

        # YES ask = 100 - NO bid
        yes_ask_cents = (100 - no_bid_cents) if no_bid_cents is not None else None

        # Convert to dollars for compatibility with _get_entry_bid
        self.current_yes_bid = yes_bid_cents / 100.0 if yes_bid_cents is not None else None
        self.current_yes_ask = yes_ask_cents / 100.0 if yes_ask_cents is not None else None

    async def unsubscribe(self, ticker: str) -> None:
        """Unsubscribe from all channels for a market using stored sids."""
        if self._ws is not None and self._active_sids:
            self._sub_id += 1
            unsub_msg = {
                "id": self._sub_id,
                "cmd": "unsubscribe",
                "params": {
                    "sids": list(self._active_sids),
                },
            }
            await self._ws.send(json.dumps(unsub_msg))
            logger.info("kalshi_ws: unsubscribed sids=%s from %s", self._active_sids, ticker)
            self._active_sids.clear()
        if self.current_ticker == ticker:
            self.current_ticker = None
            self.current_yes_bid = None
            self.current_yes_ask = None
            self._orderbooks.pop(ticker, None)

    # ------------------------------------------------------------------
    # Message dispatch
    # ------------------------------------------------------------------

    def _handle_message(self, raw: str) -> None:
        """Parse and dispatch a WebSocket message."""
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("kalshi_ws: invalid JSON: %s", raw[:200])
            return

        msg_type = msg.get("type")

        # Capture sids ONLY from "subscribed" confirmation messages that match
        # our current subscribe command id. This prevents stale sids from old
        # subscriptions (whose messages are still in flight) from polluting
        # _active_sids after we move to a new contract.
        if msg_type == "subscribed":
            inner = msg.get("msg", {})
            assigned_sid = inner.get("sid") if isinstance(inner, dict) else None
            msg_id = msg.get("id")
            if assigned_sid is not None and msg_id == self._last_sub_cmd_id:
                self._active_sids.add(assigned_sid)
                logger.debug("kalshi_ws: captured sid=%d for cmd_id=%d", assigned_sid, msg_id)

        # Startup validation: log first 3 raw messages per channel
        # Treat orderbook_snapshot same as orderbook_delta for raw logging
        raw_log_type = "orderbook_delta" if msg_type == "orderbook_snapshot" else msg_type
        if raw_log_type in self._raw_log_counts and self._raw_log_counts[raw_log_type] < 3:
            logger.info("kalshi_ws RAW %s #%d: %s",
                        msg_type, self._raw_log_counts[raw_log_type] + 1,
                        json.dumps(msg)[:500])
            self._raw_log_counts[raw_log_type] += 1

        if msg_type == "ticker":
            parsed = parse_ticker_msg(msg)
            if parsed:
                self._last_ticker_ts = time.time()
                ticker = parsed["market_ticker"]
                # Use orderbook for pricing if available, otherwise ticker
                if ticker in self._orderbooks and self._orderbooks[ticker].get("yes"):
                    # Orderbook is primary — but log if ticker diverges significantly
                    ob_bid = self.current_yes_bid
                    tk_bid = parsed["yes_bid"]
                    if ob_bid is not None and tk_bid is not None:
                        diff = abs(float(ob_bid) - float(tk_bid))
                        if diff > 0.03:  # >3c divergence
                            logger.warning(
                                "kalshi_ws: orderbook bid=%.2f vs ticker bid=%.2f (diff=%.0fc) — resetting from snapshot",
                                ob_bid, tk_bid, diff * 100,
                            )
                            # Orderbook is stale — fall back to ticker until next snapshot
                            self._orderbooks.pop(ticker, None)
                            self.current_yes_bid = parsed["yes_bid"]
                            self.current_yes_ask = parsed["yes_ask"]
                else:
                    self.current_yes_bid = parsed["yes_bid"]
                    self.current_yes_ask = parsed["yes_ask"]
                # Log which field format Kalshi actually uses (once)
                if not self._format_logged:
                    logger.info(
                        "kalshi_ws FORMAT DETECTED: bid_field=%s ask_field=%s "
                        "bid_value=%s ask_value=%s",
                        parsed.get("_bid_field"), parsed.get("_ask_field"),
                        parsed["yes_bid"], parsed["yes_ask"],
                    )
                    self._format_logged = True
                logger.debug(
                    "kalshi_ws ticker: %s bid=%s ask=%s",
                    parsed["market_ticker"],
                    parsed["yes_bid"],
                    parsed["yes_ask"],
                )
            elif not self._format_logged:
                # Parsing failed — log the raw inner msg for debugging
                inner = msg.get("msg", {})
                logger.warning(
                    "kalshi_ws ticker PARSE FAILED — fields present: %s",
                    list(inner.keys()) if isinstance(inner, dict) else "not a dict",
                )

        elif msg_type in ("orderbook_delta", "orderbook_snapshot"):
            parsed = parse_orderbook_msg(msg)
            if parsed:
                ticker = parsed["market_ticker"]
                # Ignore orderbook messages for non-current ticker (stale in-flight data)
                if ticker != self.current_ticker:
                    return
                self._last_orderbook_ts = time.time()
                if parsed.get("snapshot"):
                    # Build full orderbook from snapshot
                    yes_book = {}
                    for entry in parsed.get("yes", []):
                        if isinstance(entry, (list, tuple)) and len(entry) >= 2:
                            price_cents = int(round(float(entry[0]) * 100))
                            qty = float(entry[1])
                            if qty > 0:
                                yes_book[price_cents] = qty
                    no_book = {}
                    for entry in parsed.get("no", []):
                        if isinstance(entry, (list, tuple)) and len(entry) >= 2:
                            price_cents = int(round(float(entry[0]) * 100))
                            qty = float(entry[1])
                            if qty > 0:
                                no_book[price_cents] = qty
                    self._orderbooks[ticker] = {"yes": yes_book, "no": no_book}
                    self._update_best_prices(ticker)
                    logger.debug(
                        "kalshi_ws orderbook snapshot: %s yes_levels=%d no_levels=%d",
                        ticker, len(yes_book), len(no_book),
                    )
                else:
                    # Apply delta to existing orderbook
                    if ticker not in self._orderbooks:
                        self._orderbooks[ticker] = {"yes": {}, "no": {}}
                    side = parsed.get("side", "")
                    price = parsed.get("price")
                    delta = parsed.get("delta")
                    if side in ("yes", "no") and price is not None and delta is not None:
                        price_cents = int(round(float(price) * 100))
                        book = self._orderbooks[ticker].get(side, {})
                        current_qty = book.get(price_cents, 0)
                        new_qty = current_qty + float(delta)
                        if new_qty > 0:
                            book[price_cents] = new_qty
                        else:
                            book.pop(price_cents, None)
                        self._update_best_prices(ticker)
                    logger.debug(
                        "kalshi_ws orderbook delta: %s %s %s %s",
                        ticker, side, price, delta,
                    )

        elif msg_type == "fill":
            parsed = parse_fill_msg(msg)
            if parsed:
                logger.info(
                    "kalshi_ws fill: order=%s count=%s yes_price=%s (field=%s)",
                    parsed["order_id"],
                    parsed["count"],
                    parsed["yes_price"],
                    parsed.get("_count_field", "?"),
                )
                if self.on_fill is not None:
                    self.on_fill(parsed)

        elif msg_type == "user_orders":
            parsed = parse_order_update_msg(msg)
            if parsed:
                logger.info(
                    "kalshi_ws order_update: order=%s status=%s",
                    parsed["order_id"],
                    parsed["status"],
                )
                if self.on_order_update is not None:
                    self.on_order_update(parsed)

        elif msg_type == "error":
            logger.error("kalshi_ws error from server: %s", msg)

        # Silently ignore other message types (subscribed, unsubscribed, etc.)

    # ------------------------------------------------------------------
    # Connection loop with auto-reconnect
    # ------------------------------------------------------------------

    async def _ws_loop(self) -> None:
        """Connect and listen with exponential backoff reconnect.

        Kalshi's server sends ping every 10s at the protocol layer — the
        websockets library handles those automatically and will raise
        ConnectionClosed if the server stops responding to our pings.
        We use ping_interval=20, ping_timeout=20 (library defaults) which
        detects dead connections within ~40s without false positives on
        quiet markets.
        """
        delay = 1.0
        while self._running:
            try:
                extra_headers = (
                    self._build_auth_headers() if self._private_key else {}
                )
                async with websockets.connect(
                    self.ws_url,
                    additional_headers=extra_headers,
                    ping_interval=20,
                    ping_timeout=20,
                    close_timeout=5,
                ) as ws:
                    self._ws = ws
                    self._active_sids.clear()
                    logger.info("kalshi_ws: connected to %s", self.ws_url)
                    delay = 1.0  # reset backoff on success

                    # Re-subscribe if we had an active ticker
                    if self.current_ticker:
                        await self.subscribe(self.current_ticker)

                    # Let the library handle ping/pong — just read messages
                    async for raw_msg in ws:
                        self._handle_message(raw_msg)

            except (
                websockets.ConnectionClosed,
                websockets.InvalidStatusCode,
                OSError,
                asyncio.TimeoutError,
            ) as e:
                self._ws = None
                if not self._running:
                    break
                logger.warning(
                    "kalshi_ws disconnected: %s. Reconnecting in %.1fs",
                    e,
                    delay,
                )
                await asyncio.sleep(delay)
                delay = min(delay * 2, MAX_RECONNECT_DELAY)
            except Exception:
                self._ws = None
                if not self._running:
                    break
                logger.error("kalshi_ws unexpected error", exc_info=True)
                await asyncio.sleep(delay)
                delay = min(delay * 2, MAX_RECONNECT_DELAY)

    # ------------------------------------------------------------------
    # Public lifecycle
    # ------------------------------------------------------------------

    async def connect(self) -> None:
        """Start the WebSocket connection loop in a background task."""
        if self._running:
            logger.warning("kalshi_ws: already running")
            return
        self._running = True
        self._ws_task = asyncio.create_task(self._ws_loop())
        logger.info("kalshi_ws: connection task started")

    async def close(self) -> None:
        """Gracefully shut down the WebSocket connection."""
        self._running = False
        if self._ws is not None:
            await self._ws.close()
            self._ws = None
        if self._ws_task is not None:
            self._ws_task.cancel()
            try:
                await self._ws_task
            except asyncio.CancelledError:
                pass
            self._ws_task = None
        logger.info("kalshi_ws: closed")
