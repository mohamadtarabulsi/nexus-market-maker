"""
Maker bot core functions: vol calculation, tier qualification, sizing, and maker fees.

Includes the MakerBot main loop: scan, entry modes (early + normal),
order management, settlement handling, and Telegram commands.
"""

import asyncio
import json
import logging
import math
import os
import signal
import sys
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from dotenv import load_dotenv

logger = logging.getLogger("maker_bot")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

MAKER_FEE_MULTIPLIER = 0.0175

BASE_TIERS = [
    {"name": "T1", "min_dist": 140, "max_mr": 9, "max_bid": 0.85},
    {"name": "T2", "min_dist":  95, "max_mr": 7, "max_bid": 0.90},
    {"name": "T3", "min_dist":  70, "max_mr": 4, "max_bid": 0.85},
]

# ---------------------------------------------------------------------------
# Vol helpers
# ---------------------------------------------------------------------------

def compute_vol_ewma_abs(btc_prices: dict, ts: int, window: int = 30) -> float:
    """
    EWMA of absolute dollar BTC price changes per minute.

    Args:
        btc_prices: dict mapping unix_timestamp_string -> float price
        ts: current unix timestamp (int)
        window: number of minutes to look back

    Returns:
        EWMA vol floored at 10.
    """
    LAMBDA = 0.93

    # Collect timestamps within the window, sorted ascending
    timestamps = sorted(
        int(k) for k in btc_prices
        if (ts - window * 60) <= int(k) <= ts
    )

    if len(timestamps) < 2:
        return 10.0

    # Build list of absolute changes per minute gap
    changes = []
    for i in range(1, len(timestamps)):
        prev_price = btc_prices[str(timestamps[i - 1])]
        curr_price = btc_prices[str(timestamps[i])]
        changes.append(abs(curr_price - prev_price))

    if not changes:
        return 10.0

    # Seed with mean of first 3 changes (or fewer if not enough)
    seed_count = min(3, len(changes))
    vol = sum(changes[:seed_count]) / seed_count

    # Apply EWMA starting from the element after the seed
    for change in changes[seed_count:]:
        vol = LAMBDA * vol + (1 - LAMBDA) * change

    return max(vol, 10.0)


def compute_vol_scale(vol_per_min: float) -> float:
    """
    Scale factor derived from vol.  vol_per_min / 30, clamped [0.5, 3.0].
    """
    return max(0.5, min(vol_per_min / 30, 3.0))


# ---------------------------------------------------------------------------
# Tier qualification
# ---------------------------------------------------------------------------

def check_tier_qualification(dist: float, mr: float, bid: float,
                             vol_scale: float) -> tuple:
    """
    Check whether (dist, mr, bid) qualifies under any base tier after
    applying vol_scale to the distance threshold.

    Returns:
        (True, tier_name) if any tier qualifies, else (False, None).
        Tiers are checked in order T1 -> T2 -> T3; first match wins.
    """
    for tier in BASE_TIERS:
        scaled_dist = tier["min_dist"] * vol_scale
        if dist >= scaled_dist and mr <= tier["max_mr"] and bid <= tier["max_bid"]:
            return (True, tier["name"])
    return (False, None)


# ---------------------------------------------------------------------------
# Sizing
# ---------------------------------------------------------------------------

def compute_sizing(vol_per_min: float, balance: float) -> tuple:
    """
    Determine position sizing percentage and reason.

    Returns:
        (pct, reason_string)
    """
    if vol_per_min < 25:
        pct = 0.15
        reason = "low vol 1.5x"
    else:
        pct = 0.10
        reason = "normal vol"

    max_spend = min(balance * pct, 10000)  # noqa: F841 — available for callers
    return (pct, reason)


# ---------------------------------------------------------------------------
# Fees
# ---------------------------------------------------------------------------

def compute_maker_fee(price: float, contracts: int) -> float:
    """
    Maker fee = 0.0175 * contracts * price * (1 - price)
    """
    return MAKER_FEE_MULTIPLIER * contracts * price * (1 - price)


# ---------------------------------------------------------------------------
# Momentum / Trend / Speed helpers
# ---------------------------------------------------------------------------

def compute_momentum_toward(prices, distance_sign, n_candles=5):
    """
    Average $/candle BTC is moving TOWARD strike.

    Positive = toward (bad for our position).
    Negative = away (good).

    For yes side (distance_sign > 0): BTC dropping = toward strike, so negate.
    For no side  (distance_sign < 0): BTC rising  = toward strike, keep sign.
    """
    if len(prices) < 2:
        return 0
    moves = []
    for i in range(1, min(n_candles + 1, len(prices))):
        move = prices[-i] - prices[-(i + 1)]
        if distance_sign > 0:
            moves.append(-move)   # yes: BTC dropping = toward
        else:
            moves.append(move)    # no: BTC rising = toward
    return sum(moves) / len(moves) if moves else 0


def check_trend_away(btc_now, btc_5min_ago, distance_sign):
    """
    Return True if the 5-min BTC trend is AWAY from strike.

    Yes side (distance_sign > 0): btc_now > btc_5min_ago  (rising = away).
    No  side (distance_sign < 0): btc_now < btc_5min_ago  (dropping = away).
    """
    if distance_sign > 0:
        return btc_now > btc_5min_ago
    else:
        return btc_now < btc_5min_ago


def compute_btc_speed(prices, n_minutes=3):
    """
    Average absolute distance change per minute over last *n_minutes*.

    Uses the last n_minutes+1 prices. Returns abs(last - first) / n.
    """
    n = min(n_minutes, len(prices) - 1)
    if n <= 0:
        return 0.0
    return abs(prices[-1] - prices[-(n + 1)]) / n


# ---------------------------------------------------------------------------
# Entry logic
# ---------------------------------------------------------------------------

def check_early_entry(current_dist, mr, speed_per_min, vol_scale, bid,
                      trend_ok, mom_ok):
    """
    Project distance and MR one minute ahead and check tier qualification.

    Returns dict {"qualifies": bool, "projected_tier": str | None}.
    """
    if not trend_ok or not mom_ok:
        return {"qualifies": False, "projected_tier": None}

    projected_dist = current_dist + speed_per_min
    projected_mr = mr - 1

    if projected_mr < 0.5:
        return {"qualifies": False, "projected_tier": None}

    qualified, tier_name = check_tier_qualification(
        projected_dist, projected_mr, bid, vol_scale
    )
    return {"qualifies": qualified, "projected_tier": tier_name}


def check_normal_entry(dist, mr, bid, vol_scale, trend_ok, mom_ok):
    """
    Check whether current conditions qualify for any tier RIGHT NOW.

    Returns dict {"qualifies": bool, "tier": str | None}.
    """
    if not trend_ok or not mom_ok:
        return {"qualifies": False, "tier": None}

    qualified, tier_name = check_tier_qualification(dist, mr, bid, vol_scale)
    return {"qualifies": qualified, "tier": tier_name}


def should_cancel_early_order(posted_ts, now_ts, btc_crossed, tier_qualified,
                              mr):
    """
    Determine whether an early order should be cancelled.

    Returns a reason string, or None if no cancel is needed.
    Priority order:
        1. btc_crossed          -> "btc_crossed_strike"
        2. mr < 1               -> "mr_below_1"
        3. tier_qualified       -> "tier_qualified_handoff"
        4. age > 90s            -> "timeout_90s"
        5. None
    """
    if btc_crossed:
        return "btc_crossed_strike"
    if mr < 1:
        return "mr_below_1"
    if tier_qualified:
        return "tier_qualified_handoff"
    if now_ts - posted_ts > 90:
        return "timeout_90s"
    return None


# ---------------------------------------------------------------------------
# Order tracking
# ---------------------------------------------------------------------------

class OrderTracker:
    def __init__(self, order_id, ticker, side, limit_price, mode, tier, posted_ts):
        self.order_id = order_id
        self.ticker = ticker
        self.side = side
        self.limit_price = limit_price
        self.mode = mode       # "early" or "normal"
        self.tier = tier       # "T1", "T2", "T3"
        self.posted_ts = posted_ts
        self.fills = []        # list of {"price": float, "count": float, "cost": float}
        self.total_filled = 0
        self.total_cost = 0.0
        self.total_ordered = 0  # set by _post_maker_order for fill-based promotion
        self.penny_ahead_done = False  # True after one penny-ahead bump

    def record_fill(self, price, count, cost):
        self.fills.append({"price": price, "count": count, "cost": cost})
        self.total_filled += count
        self.total_cost += cost

    def avg_entry(self):
        if self.total_filled == 0:
            return 0
        return self.total_cost / self.total_filled

    def is_filled(self):
        return self.total_filled > 0


# ---------------------------------------------------------------------------
# Stats tracking with mode-split (early vs normal) and persistence
# ---------------------------------------------------------------------------

class StatsTracker:
    STATS_FILE = "maker_stats.json"

    def __init__(self):
        self.wins = 0
        self.losses = 0
        self.session_pnl = 0.0
        self.daily_start_balance = 0
        self.peak_balance = 0
        self.daily_pnl = 0.0
        self.trade_history = []  # last 100 trades
        # Mode-split tracking
        self.early_count = 0
        self.early_wins = 0
        self.early_total_price = 0.0
        self.early_pnl = 0.0
        self.normal_count = 0
        self.normal_wins = 0
        self.normal_total_price = 0.0
        self.normal_pnl = 0.0
        # Fill rate tracking
        self.orders_posted = 0
        self.orders_filled = 0

    @property
    def early_avg_price(self):
        return self.early_total_price / self.early_count if self.early_count > 0 else 0

    @property
    def normal_avg_price(self):
        return self.normal_total_price / self.normal_count if self.normal_count > 0 else 0

    def record_trade(self, mode, tier, won, pnl, fill_price, **kwargs):
        """Record a completed trade."""
        if won:
            self.wins += 1
        else:
            self.losses += 1
        self.session_pnl += pnl
        self.daily_pnl += pnl

        if mode == "early":
            self.early_count += 1
            self.early_total_price += fill_price
            self.early_pnl += pnl
            if won:
                self.early_wins += 1
        else:
            self.normal_count += 1
            self.normal_total_price += fill_price
            self.normal_pnl += pnl
            if won:
                self.normal_wins += 1

        self.trade_history.append({
            "mode": mode, "tier": tier, "won": won, "pnl": round(pnl, 2),
            "fill_price": fill_price, **kwargs
        })
        if len(self.trade_history) > 100:
            self.trade_history = self.trade_history[-100:]

        self.save_stats()

    def daily_limit_hit(self, balance):
        """Returns True if drawdown from peak exceeds 25%."""
        if self.peak_balance <= 0:
            return False
        # Update peak (high-water mark)
        if balance > self.peak_balance:
            self.peak_balance = balance
        loss_pct = (self.peak_balance - balance) / self.peak_balance
        return loss_pct >= 0.25

    def reset_daily(self, balance):
        self.daily_start_balance = balance
        self.peak_balance = balance
        self.daily_pnl = 0.0

    def save_stats(self):
        import json
        data = {
            "wins": self.wins, "losses": self.losses,
            "session_pnl": round(self.session_pnl, 2),
            "early_count": self.early_count, "early_wins": self.early_wins,
            "early_pnl": round(self.early_pnl, 2),
            "normal_count": self.normal_count, "normal_wins": self.normal_wins,
            "normal_pnl": round(self.normal_pnl, 2),
            "trade_history": self.trade_history,
            "orders_posted": self.orders_posted,
            "orders_filled": self.orders_filled,
        }
        with open(self.STATS_FILE, "w") as f:
            json.dump(data, f, indent=2)

    def load_stats(self):
        import json
        from pathlib import Path
        p = Path(self.STATS_FILE)
        if not p.exists():
            return
        try:
            data = json.loads(p.read_text())
            self.wins = data.get("wins", 0)
            self.losses = data.get("losses", 0)
            self.session_pnl = data.get("session_pnl", 0)
            self.early_count = data.get("early_count", 0)
            self.early_wins = data.get("early_wins", 0)
            self.early_pnl = data.get("early_pnl", 0)
            self.normal_count = data.get("normal_count", 0)
            self.normal_wins = data.get("normal_wins", 0)
            self.normal_pnl = data.get("normal_pnl", 0)
            self.trade_history = data.get("trade_history", [])
            self.orders_posted = data.get("orders_posted", 0)
            self.orders_filled = data.get("orders_filled", 0)
        except Exception as e:
            logger.warning("Failed to load stats: %s", e)


# ---------------------------------------------------------------------------
# MakerBot — main loop
# ---------------------------------------------------------------------------

class MakerBot:
    """KXBTC15M Nexus — real-time orderbook, 1-min trend filter.

    Vol: max(EWMA, max_5min_move).
    MR-adaptive distance with both-direction vol scaling:
      MR 0-2 (frontrun):  $20 × clamp(hybrid_vol/20, 0.5, 3.0)
      MR 2-4 (mid):       $100 × clamp(hybrid_vol/35, 0.5, 3.0)
      MR 4-6 (late):      $200 × clamp(hybrid_vol/35, 0.5, 3.0)
      MR 6+:              SKIP

    Entry: 70-99c maker only.
    Adaptive repost: 1s (MR<2), 10s (MR<4), 30s (MR>4).
    Consecutive loss pause: 5 losses → 30 min halt.
    Hold to settlement.
    """

    SCAN_INTERVAL = 0.25       # 250ms scan loop
    EARLY_TIMEOUT = 90         # seconds before early order is cancelled
    MAX_CONTRACTS = 99999      # no hard cap — sizing controls position size
    MAX_SPEND = Decimal("10000")
    DAILY_LOSS_LIMIT = 0.25    # 25% of daily start balance

    def __init__(self, dry_run=False):
        load_dotenv()
        self.dry_run = dry_run

        # Lazy imports to avoid circular / env issues at module load time
        from kalshi_client import KalshiClient
        from kalshi_ws import KalshiWS
        from price_feed import PriceFeed

        self.kalshi = KalshiClient()
        self.kalshi.on_orders_paused = self._on_orders_paused
        self.kalshi_ws = KalshiWS()
        self.price_feed = PriceFeed()
        self.risk = None
        self.telegram = None
        self.stats = StatsTracker()

        # Order state
        self.resting_order = None       # OrderTracker or None
        self.current_position = None    # dict with ticker, side, contracts, entry_price, mode, tier
        self._traded_tickers = set()
        self._current_ticker = None
        self._current_strike = 0
        self._current_close_time = None
        self._next_contract_ticker = None
        self._pending_settlement_ticker = None  # ticker awaiting result from Kalshi
        self._pending_settlement_position = None  # saved position for background settlement
        self._shutdown = asyncio.Event()

        # BTC price history for momentum/speed  — (timestamp, price) tuples
        self._btc_history = []

        # Balance cache
        self._balance_cache = None
        self._balance_cache_ts = 0

        # Market list cache (REST is expensive at 250ms scan rate)
        self._market_cache = None
        self._market_cache_ts = 0
        self._MARKET_CACHE_TTL = 2.0  # refresh every 2 seconds

        # Configurable sizing (adjustable via Telegram)
        self._sizing_pct_normal = 0.10   # 10%
        self._sizing_pct_low = 0.15      # 15%

        # REST latency tracking
        self._last_rest_latency = 0.0

        # Vol regime tracking (for logging transitions)
        self._last_vol_regime = None

        # Consecutive loss tracking + pause
        self._consecutive_losses = 0
        self._pause_until = 0.0       # unix timestamp; 0 = not paused
        self._MAX_CONSEC_LOSSES = 5   # pause after this many in a row
        self._PAUSE_DURATION = 1800   # 30 minutes

        # Toggleable settings (adjustable via Telegram)
        self._early_entry_enabled = True
        self._early_max_bid = 0.95
        self._normal_max_bid = 0.98
        self._trend_filter_enabled = True
        self._orderbook_pricing = True  # True=orderbook, False=ticker fallback

        # Background tasks for cleanup
        self._tasks = []

    # ------------------------------------------------------------------
    # Run — main entry point
    # ------------------------------------------------------------------

    async def run(self):
        """Start all subsystems and enter the scan loop."""
        # Load persisted stats
        self.stats.load_stats()

        # --- Price feed ---
        await self.price_feed.bootstrap_history()
        logger.info("Price feed ready: %d candles", len(self.price_feed.candle_closes_1min))
        self._tasks.append(asyncio.create_task(self.price_feed._ws_connect_coinbase()))
        self._tasks.append(asyncio.create_task(self.price_feed._ws_connect_kraken()))
        self._tasks.append(asyncio.create_task(self.price_feed._ws_connect_bitstamp()))
        self._tasks.append(asyncio.create_task(self.price_feed._ws_connect_gemini()))
        self._tasks.append(asyncio.create_task(self.price_feed.candle_aggregation_loop()))

        # Wait for at least one BTC price
        for _ in range(30):
            try:
                self.price_feed.get_brti_proxy()
                break
            except Exception:
                await asyncio.sleep(1)

        # --- Balance + Risk ---
        balance = await self.kalshi.get_balance()
        self._balance_cache = balance
        self._balance_cache_ts = time.time()

        from risk import RiskManager
        self.risk = RiskManager(balance)
        self.risk.peak_bankroll = balance
        self.risk.daily_pnl = Decimal("0")
        self.risk.consecutive_losses = 0
        self.risk.kill_switch_active = False
        self.risk.kill_switch_reason = ""

        if self.stats.daily_start_balance <= 0:
            self.stats.reset_daily(float(balance))

        # --- Kalshi WebSocket ---
        await self.kalshi_ws.connect()

        # Wire fill + order_update callbacks
        self.kalshi_ws.on_fill = self._on_fill_sync
        self.kalshi_ws.on_order_update = self._on_order_update_sync

        # --- Telegram ---
        try:
            token = os.getenv("TELEGRAM_BOT_TOKEN", "")
            chat_id = os.getenv("TELEGRAM_CHAT_ID", "")
            if token and chat_id:
                from telegram_bot import TelegramNotifier
                self.telegram = TelegramNotifier(token, chat_id)
                # Don't call set_trading_bot — that's for simple_bot.py commands
                # We register our own commands via _register_telegram_commands
                await self._register_telegram_commands()
                try:
                    await self.telegram.send(
                        f"\U0001F7E2 BOT STARTED  (Nexus)\n"
                        f"\n"
                        f"\U0001F4B0 Balance  ${balance}\n"
                        f"\U0001F4CA Record  {self.stats.wins}W/{self.stats.losses}L  ${self.stats.session_pnl:+.2f}\n"
                        f"\n"
                        f"\U0001F3AF Strategy  Hybrid Vol + 1min Trend\n"
                        f"\U000023F1 MR 0-2  $20 \u00D7 hybrid/20\n"
                        f"\U000023F1 MR 2-4  $100 \u00D7 hybrid/35\n"
                        f"\U000023F1 MR 4-6  $200 \u00D7 hybrid/35\n"
                        f"\U0001F6AB MR 6+  SKIP\n"
                        f"\n"
                        f"\U0001F4D6 Real-time orderbook pricing\n"
                        f"\U0001F6E1 1-min trend filter (block toward-strike)\n"
                        f"\U0001F4B3 Entry 70-98c  |  Maker only\n"
                        f"\U0001F504 Repost  1s/10s/30s adaptive\n"
                        f"\U000026A0 Pause after 5 consecutive losses"
                    )
                except Exception:
                    pass
        except Exception as e:
            logger.warning("Telegram init failed: %s", e)

        # --- Cancel any leftover resting orders ---
        if not self.dry_run:
            try:
                await self.kalshi.batch_cancel_all()
                logger.info("Cleared any leftover resting orders")
            except Exception as e:
                logger.warning("Failed to clear leftover orders: %s", e)

        # --- Recover open positions from Kalshi (crash recovery) ---
        try:
            positions = await self.kalshi.get_positions()
            for pos in positions:
                count = float(pos.get("position_fp", pos.get("position", "0")))
                ticker = pos.get("ticker", pos.get("market_ticker", ""))
                if count != 0 and ticker.startswith("KXBTC15M"):
                    side = "yes" if count > 0 else "no"
                    # Get market info for entry price estimate
                    try:
                        mkt = await self.kalshi.get_market(ticker)
                        market_result = mkt.get("result", "")
                        if market_result in ("yes", "no"):
                            # Already settled — skip
                            logger.info("Recovered settled position %s (%s) — ignoring", ticker, market_result)
                            continue
                    except Exception:
                        pass
                    self.current_position = {
                        "ticker": ticker,
                        "side": side,
                        "contracts": int(abs(count)),
                        "entry_price": 0.70,  # approximate — exact price unknown after crash
                        "mode": "recovered",
                        "tier": "?",
                        "total_cost": 0,
                        "timestamp": time.time(),
                        "time_to_fill": 0,
                    }
                    self._traded_tickers.add(ticker)
                    logger.warning("RECOVERED position: %s %d %s (entry unknown)", side, int(abs(count)), ticker)
                    if self.telegram:
                        try:
                            await self.telegram.send(
                                f"RECOVERED position from crash:\n"
                                f"{side.upper()} {int(abs(count))} {ticker}\n"
                                f"Entry price unknown — holding to settlement"
                            )
                        except Exception:
                            pass
                    break  # only one position at a time
        except Exception as e:
            logger.warning("Position recovery failed: %s", e)

        # --- Signal handlers ---
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, lambda: self._shutdown.set())

        # --- Scan loop ---
        logger.info("Nexus Maker Bot scan loop starting (%.0fms interval)", self.SCAN_INTERVAL * 1000)
        try:
            while not self._shutdown.is_set():
                try:
                    await self._scan()
                except Exception:
                    logger.error("Scan error", exc_info=True)
                await asyncio.sleep(self.SCAN_INTERVAL)
        finally:
            await self._cleanup()

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------

    async def _cleanup(self):
        """Graceful shutdown."""
        logger.info("Shutting down...")

        # Send shutdown alert before closing connections
        if self.telegram:
            try:
                pos_str = "None"
                if self.current_position:
                    p = self.current_position
                    pos_str = f"{p['side'].upper()} {p['contracts']} {p['ticker']}"
                total = self.stats.wins + self.stats.losses
                wr = (self.stats.wins / total * 100) if total > 0 else 0
                await self.telegram.send(
                    f"\U0001F534 BOT STOPPED\n"
                    f"\n"
                    f"\U0001F4CA {self.stats.wins}W/{self.stats.losses}L ({wr:.1f}%)  ${self.stats.session_pnl:+.2f}\n"
                    f"\U0001F4E6 Position  {pos_str}\n"
                    f"\U0001F4DD Resting  {'Yes' if self.resting_order else 'None'}"
                )
            except Exception:
                pass

        # Cancel resting order
        if self.resting_order:
            try:
                await self._cancel_resting_order("shutdown")
            except Exception:
                pass

        # Close connections
        try:
            await self.kalshi_ws.close()
        except Exception:
            pass
        try:
            await self.price_feed.close()
        except Exception:
            pass
        try:
            await self.kalshi.close()
        except Exception:
            pass

        # Cancel background tasks
        for t in self._tasks:
            if not t.done():
                t.cancel()
        for t in self._tasks:
            try:
                await t
            except asyncio.CancelledError:
                pass

        # Stop Telegram
        if hasattr(self, '_telegram_app') and self._telegram_app:
            try:
                await self._telegram_app.updater.stop()
                await self._telegram_app.stop()
                await self._telegram_app.shutdown()
            except Exception:
                pass

        logger.info("Shutdown complete")

    # ------------------------------------------------------------------
    # Scan — single 250ms iteration
    # ------------------------------------------------------------------

    async def _scan(self):
        # 1. BTC price staleness
        btc_staleness = self.price_feed.get_price_staleness()
        if btc_staleness > 1.0:
            if btc_staleness > 5.0:
                logger.warning("BTC price stale: %.1fs", btc_staleness)
            return

        # 1b. Check pending settlement from previous contract
        if self._pending_settlement_ticker:
            ticker = self._pending_settlement_ticker
            try:
                result_data = await self.kalshi.get_market(ticker)
                result = result_data.get("result", "")
                if result in ("yes", "no"):
                    saved_pos = getattr(self, '_pending_settlement_position', None)
                    if saved_pos and saved_pos.get("ticker") == ticker:
                        # Temporarily restore position for settlement handler
                        new_contract_pos = self.current_position
                        self.current_position = saved_pos
                        await self._handle_settlement(ticker, result)
                        # Restore the new contract's position (if we entered one)
                        self.current_position = new_contract_pos
                    else:
                        logger.warning("Pending settlement %s -> %s but no saved position", ticker, result)
                    self._pending_settlement_ticker = None
                    self._pending_settlement_position = None
                    logger.info("Pending settlement resolved: %s -> %s", ticker, result)
            except Exception:
                pass  # will retry next scan

        # 2. Kalshi data staleness
        kalshi_age = self.kalshi_ws.ticker_age()
        if kalshi_age > 2.0 and self._current_ticker:
            logger.debug("Kalshi data stale: %.1fs", kalshi_age)

        # 3. Get active KXBTC15M contract (cached to avoid hammering REST)
        now = time.time()
        if self._market_cache is None or (now - self._market_cache_ts) >= self._MARKET_CACHE_TTL:
            try:
                self._market_cache = await self.kalshi.get_btc_markets()
                self._market_cache_ts = now
            except Exception as e:
                logger.warning("get_btc_markets failed: %s", e)
                if self._market_cache is None:
                    return
        markets = self._market_cache

        active_market = None
        for m in markets:
            ticker = m.get("ticker", "")
            if ticker.startswith("KXBTC15M") and m.get("status") in ("active", "open"):
                active_market = m
                break

        if not active_market:
            return

        new_ticker = active_market["ticker"]
        # Log ALL market fields once per contract for debugging strike issues
        if new_ticker != self._current_ticker:
            logger.info("RAW MARKET DATA for %s: %s", new_ticker,
                        {k: v for k, v in active_market.items()
                         if k in ("floor_strike", "cap_strike", "strike_price",
                                  "custom_strike", "strike_type", "yes_sub_title",
                                  "no_sub_title", "notional_value_dollars")})
        # Try multiple strike field names — Kalshi API may vary
        new_strike = 0
        for field in ("floor_strike", "cap_strike", "strike_price", "custom_strike"):
            val = active_market.get(field)
            if val is not None:
                try:
                    s = float(val)
                    if s > 1000:  # must be a real BTC price
                        new_strike = s
                        break
                except (ValueError, TypeError):
                    pass
        # Fallback: try to extract strike from subtitle (e.g., "above $72,032")
        if new_strike == 0:
            import re
            for sub_field in ("yes_sub_title", "no_sub_title"):
                subtitle = active_market.get(sub_field, "") or ""
                matches = re.findall(r"\$?([\d,]+\.?\d*)", subtitle)
                for match in matches:
                    try:
                        val = float(match.replace(",", ""))
                        if val > 10000:
                            new_strike = val
                            logger.info("Strike from subtitle '%s': $%.2f", subtitle, val)
                            break
                    except ValueError:
                        pass
                if new_strike > 0:
                    break
        if new_strike == 0:
            logger.error("Strike parse FAILED for %s — ALL fields: %s",
                         new_ticker, dict(active_market))
        close_str = active_market.get("close_time", "")

        # 4. Contract transition
        if new_ticker != self._current_ticker:
            if self._current_ticker is not None:
                await self._handle_contract_transition(new_ticker)
            self._current_ticker = new_ticker
            self._current_strike = new_strike
            try:
                self._current_close_time = datetime.fromisoformat(
                    close_str.replace("Z", "+00:00")
                )
            except Exception:
                self._current_close_time = None
            await self.kalshi_ws.subscribe(new_ticker)
            logger.info("Tracking contract: %s  strike=$%.0f", new_ticker, new_strike)

        strike = self._current_strike
        if strike <= 0:
            return

        # Sanity check: strike must be near current BTC price
        try:
            btc_sanity = float(self.price_feed.get_brti_proxy())
            if abs(btc_sanity - strike) > 5000:
                logger.warning("Strike sanity FAIL: strike=$%.0f btc=$%.0f (diff=$%.0f), skipping",
                               strike, btc_sanity, abs(btc_sanity - strike))
                return
        except Exception:
            pass

        # 5. Minutes remaining
        mr = self.compute_minutes_remaining()

        # 5b. Settlement check — non-blocking background task
        if self.current_position and mr is not None and mr <= 0.1:
            settle_cooldown = getattr(self, '_last_settle_check_ts', 0)
            if time.time() - settle_cooldown >= 20:
                self._last_settle_check_ts = time.time()
                asyncio.create_task(self._check_settlement_via_api())

        if mr is None or mr < 0:
            return
        # Don't enter new positions in the last 15 seconds — order won't fill
        can_enter = mr >= 0.25

        # 6. Prefetch next contract when MR < 1.5
        if mr < 1.5 and self._next_contract_ticker is None:
            self._prefetch_next_contract(markets)

        # 8. Daily loss limit
        balance = await self.get_current_bankroll()
        if self.stats.daily_limit_hit(float(balance)):
            if not (self.risk and self.risk.kill_switch_active):
                logger.warning("Daily loss limit hit — cancelling all orders")
                # Cancel any resting order IMMEDIATELY
                if self.resting_order:
                    await self._cancel_resting_order("daily_loss_limit")
                try:
                    await self.kalshi.batch_cancel_all()
                except Exception:
                    pass
                if self.risk:
                    self.risk.activate_kill_switch("Daily loss limit (25%)")
                if self.telegram:
                    try:
                        await self.telegram.send("DAILY LOSS LIMIT (25%) — all orders cancelled, trading halted\n\nUse /resume confirm to resume", level="CRITICAL")
                    except Exception:
                        pass
            return

        if self.risk and self.risk.kill_switch_active:
            return

        # 8b. Consecutive loss pause flag (blocks new entries, not order management)
        loss_paused = time.time() < self._pause_until

        # 9. Compute entry signals
        try:
            btc_price = float(self.price_feed.get_brti_proxy())
        except Exception:
            return

        distance = btc_price - strike
        abs_dist = abs(distance)
        side = "yes" if distance > 0 else "no"
        distance_sign = 1 if distance > 0 else -1

        # Vol
        candles = list(self.price_feed.candle_closes_1min)
        candle_prices_float = [float(c) for c in candles[-35:]] if candles else []
        vol_per_min = 10.0
        if len(candle_prices_float) >= 2:
            # Build a simple btc_prices dict for compute_vol_ewma_abs
            now_ts = int(time.time())
            btc_dict = {}
            for i, p in enumerate(candle_prices_float):
                ts_key = str(now_ts - (len(candle_prices_float) - 1 - i) * 60)
                btc_dict[ts_key] = p
            vol_per_min = compute_vol_ewma_abs(btc_dict, now_ts)
        vol_scale = compute_vol_scale(vol_per_min)

        # Log vol regime transitions
        if vol_per_min < 25:
            regime = "low"
        elif vol_per_min < 70:
            regime = "normal"
        elif vol_per_min < 150:
            regime = "high"
        else:
            regime = "extreme"
        if self._last_vol_regime is not None and regime != self._last_vol_regime:
            logger.info("Vol regime change: %s -> %s (vol=$%.0f/min, scale=%.2f)",
                        self._last_vol_regime, regime, vol_per_min, vol_scale)
        self._last_vol_regime = regime

        # Momentum and trend
        btc_list = [p for _, p in self._btc_history[-60:]]
        if btc_price not in btc_list[-1:]:
            btc_list.append(btc_price)

        momentum = compute_momentum_toward(btc_list, distance_sign)
        mom_ok = momentum <= 20  # skip only if >$20/candle toward strike

        # Trend: 5-min lookback using 1-minute candle closes (NOT raw history)
        candles_for_trend = [float(c) for c in self.price_feed.candle_closes_1min]
        if len(candles_for_trend) >= 6:
            btc_5min_ago = candles_for_trend[-6]  # 5 minutes ago (index -6 = 5 candles back from -1)
        else:
            btc_5min_ago = candles_for_trend[0] if candles_for_trend else btc_price
        trend_ok = True  # vol-scaled distance provides sufficient safety

        # 10. Check yes bid from WS
        yes_bid_cents = self.kalshi_ws.current_yes_bid
        yes_ask_cents = self.kalshi_ws.current_yes_ask

        # BTC crossed strike?
        btc_crossed = (side == "yes" and btc_price < strike) or (side == "no" and btc_price > strike)

        # 10b. Dry run: simulate fill after 30 seconds
        if self.dry_run and self.resting_order and not self.current_position:
            age = time.time() - self.resting_order.posted_ts
            if age >= 30:
                tracker = self.resting_order
                fill_price = tracker.limit_price
                count = tracker.total_ordered or 4
                cost = fill_price * count
                tracker.record_fill(fill_price, count, cost)
                logger.info("[DRY RUN] Simulated fill: %s %d @ %.2f after %.0fs",
                            tracker.side, count, fill_price, age)
                self._set_position_from_tracker(tracker, count)
                self.resting_order = None
                if self.telegram:
                    try:
                        await self.telegram.send(
                            f"[DRY RUN] FILL: {tracker.side.upper()} {count} @ {int(fill_price*100)}c\n"
                            f"Simulated fill after {age:.0f}s"
                        )
                    except Exception:
                        pass

        # 11. Resting order management
        if self.resting_order and not self.current_position:
            order = self.resting_order
            age = time.time() - order.posted_ts

            if btc_crossed:
                await self._cancel_resting_order("btc_crossed_strike")
            elif mr < 0.5:
                await self._cancel_resting_order("mr_below_0.5")
            else:
                # Penny ahead disabled — adaptive repost handles fills well enough
                pa_fired = False

                # Adaptive repost: faster near settlement
                repost_interval = 1 if mr < 2 else (10 if mr < 4 else 30)
                if not pa_fired and age >= repost_interval and not order.is_filled():
                    # Re-check trend before reposting — cancel if trend reversed
                    repost_trend_bad = False
                    recent_prices = [float(c) for c in self.price_feed.candle_closes_1min][-6:]
                    repost_vol = vol_per_min
                    if len(recent_prices) >= 2:
                        repost_vol = max(vol_per_min, max(abs(recent_prices[i] - recent_prices[i+1]) for i in range(len(recent_prices)-1)))
                    if repost_vol > 50:
                        now_ts = time.time()
                        hist_30s = [p for ts_h, p in self._btc_history if now_ts - ts_h <= 30]
                        if len(hist_30s) >= 2:
                            if (side == "yes" and btc_price < hist_30s[0]) or \
                               (side == "no" and btc_price > hist_30s[0]):
                                repost_trend_bad = True
                    else:
                        candles_1m = [float(c) for c in self.price_feed.candle_closes_1min]
                        if len(candles_1m) >= 2:
                            if (side == "yes" and btc_price < candles_1m[-2]) or \
                               (side == "no" and btc_price > candles_1m[-2]):
                                repost_trend_bad = True

                    if repost_trend_bad:
                        logger.info("REPOST CANCEL: trend reversed toward strike, cancelling instead of reposting")
                        await self._cancel_resting_order("trend_reversed")
                    else:
                        # Repost: cancel stale maker, repost at current bid (may have moved)
                        new_bid = self._get_entry_bid(distance_sign)
                        old_bid = order.limit_price
                        if new_bid is not None and abs(new_bid - old_bid) >= 0.005:
                            # Bid moved by at least 0.5c — repost at new price
                            logger.info("REPOST: bid moved %.2f → %.2f after %.0fs (interval=%ds), reposting", old_bid, new_bid, age, repost_interval)
                            mode = order.mode; tier = order.tier
                            await self._cancel_resting_order("repost_stale")
                            if not self.current_position and not self.resting_order and 0.70 <= new_bid <= 0.98:
                                await self._post_maker_order(distance_sign, new_bid, mode, tier, mr=mr, dist=abs_dist, vol_scale=vol_scale)

        # 12. Entry logic — MR-adaptive distance, skip MR > 6
        if not self.current_position and not self.resting_order and can_enter and not loss_paused:
            # Anti-churn: skip tickers we already traded
            if self._current_ticker in self._traded_tickers:
                pass
            elif mr > 6:
                pass  # SKIP — all losses came from MR > 6
            else:
                # MR-adaptive distance with vol scaling (#10 config)
                if mr <= 2:
                    base_dist = 20; vb = 20    # frontrun
                elif mr <= 4:
                    base_dist = 100; vb = 35   # mid
                else:
                    base_dist = 200; vb = 35   # late

                # Hybrid vol: max(EWMA, max 5-min move)
                recent_prices = [float(c) for c in self.price_feed.candle_closes_1min][-6:]
                if len(recent_prices) >= 2:
                    max_move = max(abs(recent_prices[i] - recent_prices[i+1]) for i in range(len(recent_prices)-1))
                    hybrid_vol = max(vol_per_min, max_move)
                else:
                    hybrid_vol = vol_per_min

                vs = max(0.5, min(hybrid_vol / vb, 3.0))
                min_dist = base_dist * vs

                # Check if distance qualifies
                qualifies_now = abs_dist >= min_dist
                early_entry = False

                # Early entry — 60% threshold, capped at early_max_bid
                if self._early_entry_enabled and not qualifies_now and abs_dist >= min_dist * 0.6 and mr > 0.75:
                    if len(self._btc_history) >= 30:
                        now_ts = time.time()
                        prices_30s = [(ts_h, p) for ts_h, p in self._btc_history if now_ts - ts_h <= 30]
                        if len(prices_30s) >= 5:
                            oldest_p = prices_30s[0][1]
                            newest_p = prices_30s[-1][1]
                            elapsed = prices_30s[-1][0] - prices_30s[0][0]
                            if elapsed > 5:
                                speed = (newest_p - oldest_p) / elapsed * 60
                                speed_away = speed * distance_sign
                                if speed_away > 0:
                                    projected_dist = abs_dist + speed_away
                                    if projected_dist >= min_dist:
                                        early_entry = True
                                        logger.info(
                                            "EARLY: dist=$%.0f < $%.0f but trending away at $%.0f/min, projected=$%.0f",
                                            abs_dist, min_dist, speed_away, projected_dist,
                                        )

                # Adaptive trend filter: skip if BTC moved toward strike
                trend_blocked = False
                if (qualifies_now or early_entry) and self._trend_filter_enabled:
                    # Adaptive trend: 30s lookback in high vol, 60s in low vol
                    if hybrid_vol > 50:
                        # High vol: use 30s trend from tick history
                        now_ts = time.time()
                        hist_30s = [p for ts_h, p in self._btc_history if now_ts - ts_h <= 30]
                        if len(hist_30s) >= 2:
                            btc_ago = hist_30s[0]
                            if (side == "yes" and btc_price < btc_ago) or \
                               (side == "no" and btc_price > btc_ago):
                                trend_blocked = True
                                logger.debug(
                                    "TREND BLOCK (30s): %s btc=$%.0f 30s_ago=$%.0f vol=$%.0f",
                                    side, btc_price, btc_ago, hybrid_vol,
                                )
                        else:
                            trend_blocked = True  # not enough data yet, block to be safe
                    else:
                        # Low vol: use 1-min trend from candle closes
                        candles_1m = [float(c) for c in self.price_feed.candle_closes_1min]
                        if len(candles_1m) >= 2:
                            btc_1min_ago = candles_1m[-2]
                            if (side == "yes" and btc_price < btc_1min_ago) or \
                               (side == "no" and btc_price > btc_1min_ago):
                                trend_blocked = True
                                logger.debug(
                                    "TREND BLOCK (1m): %s btc=$%.0f 1m_ago=$%.0f vol=$%.0f",
                                    side, btc_price, btc_1min_ago, hybrid_vol,
                                )
                        else:
                            trend_blocked = True  # not enough data yet, block to be safe

                if (qualifies_now or early_entry) and not trend_blocked:
                    # Bid cap: configurable per entry type
                    max_bid = self._early_max_bid if early_entry else self._normal_max_bid
                    bid = self._get_entry_bid(distance_sign)
                    if bid is not None and 0.70 <= bid <= max_bid:
                        # Check ask exists — skip if book is completely empty
                        yes_ask_c = self.kalshi_ws.current_yes_ask
                        yes_bid_c = self.kalshi_ws.current_yes_bid
                        book_dead = (yes_ask_c is None or yes_bid_c is None)
                        if book_dead:
                            logger.info(
                                "SKIP: no orderbook (bid=%s ask=%s), mr=%.1f",
                                yes_bid_c, yes_ask_c, mr,
                            )

                        if not book_dead:
                            mode_prefix = "early-" if early_entry else ""
                            mode = mode_prefix + ("frontrun" if mr <= 2 else ("mid" if mr <= 4 else "late"))
                            logger.info(
                                "ENTRY: %s dist=$%.0f mr=%.1f bid=%.2f min_dist=$%.0f (base=$%d × %.2f) ewma=$%.0f hybrid=$%.0f",
                                mode, abs_dist, mr, bid, min_dist, base_dist, vs, vol_per_min, hybrid_vol,
                            )
                            await self._post_maker_order(
                                distance_sign, bid, mode, f"D{min_dist:.0f}",
                                mr=mr, dist=abs_dist, vol_scale=vs,
                            )

        # 13. Track BTC price history
        self._btc_history.append((time.time(), btc_price))
        # Keep last 5 minutes at ~4 samples/sec
        if len(self._btc_history) > 1200:
            self._btc_history = self._btc_history[-600:]

    # ------------------------------------------------------------------
    # Contract transition
    # ------------------------------------------------------------------

    async def _handle_contract_transition(self, new_ticker):
        """Handle transition from one 15-min contract to the next."""
        old_ticker = self._current_ticker
        logger.info("Contract transition: %s -> %s", old_ticker, new_ticker)

        # Cancel any resting order
        if self.resting_order:
            try:
                await self._cancel_resting_order("contract_transition")
            except Exception:
                logger.warning("Failed to cancel resting order on transition")

        # Save old position for background settlement, clear immediately
        # so new contract can trade without waiting for Kalshi result
        if self.current_position and self.current_position.get("ticker") == old_ticker:
            self._pending_settlement_position = dict(self.current_position)
            self._pending_settlement_ticker = old_ticker
            self.current_position = None  # unblock new entries immediately
            logger.info("Saved position for background settlement: %s", old_ticker)
            # Try to settle immediately (non-blocking)
            try:
                result_data = await self.kalshi.get_market(old_ticker)
                result = result_data.get("result", "")
                if result in ("yes", "no"):
                    # Temporarily restore position for _handle_settlement
                    self.current_position = self._pending_settlement_position
                    await self._handle_settlement(old_ticker, result)
                    self._pending_settlement_ticker = None
                    self._pending_settlement_position = None
            except Exception as e:
                logger.debug("Immediate settlement check failed: %s (will retry)", e)

        # Unsubscribe old ticker
        if old_ticker:
            try:
                await self.kalshi_ws.unsubscribe(old_ticker)
            except Exception:
                pass

        # Reset state
        self._next_contract_ticker = None

    # ------------------------------------------------------------------
    # Mode 1: Early entry (projected)
    # ------------------------------------------------------------------

    async def _check_mode1_early(self, btc_price, strike, mr, vol_scale,
                                  abs_dist, distance_sign, mom_ok, trend_ok,
                                  candle_prices):
        """Try early entry if projected conditions qualify in ~1 minute."""
        # Only try early when mr > 1.5 (still time for projection)
        if mr <= 1.5:
            return False

        speed = compute_btc_speed(
            [p for _, p in self._btc_history[-16:]] or [btc_price],
            n_minutes=3
        )

        # Get current bid from WS
        bid = self._get_entry_bid(distance_sign)
        if bid is None or bid <= 0:
            return False

        result = check_early_entry(
            current_dist=abs_dist,
            mr=mr,
            speed_per_min=speed,
            vol_scale=vol_scale,
            bid=bid,
            trend_ok=trend_ok,
            mom_ok=mom_ok,
        )

        if not result["qualifies"]:
            return False

        tier = result["projected_tier"]
        logger.info(
            "Mode1 EARLY: projected %s  dist=$%.0f  mr=%.1f  speed=$%.1f/min  bid=%.2f",
            tier, abs_dist, mr, speed, bid,
        )

        await self._post_maker_order(distance_sign, bid, "early", tier,
                                     mr=mr, dist=abs_dist, vol_scale=vol_scale)
        return True

    # ------------------------------------------------------------------
    # Mode 2: Normal entry (current qualification)
    # ------------------------------------------------------------------

    async def _check_mode2_normal(self, btc_price, strike, mr, vol_scale,
                                   abs_dist, distance_sign, mom_ok, trend_ok):
        """Enter if current conditions qualify a tier right now."""
        bid = self._get_entry_bid(distance_sign)
        if bid is None or bid <= 0:
            return False

        result = check_normal_entry(
            dist=abs_dist,
            mr=mr,
            bid=bid,
            vol_scale=vol_scale,
            trend_ok=trend_ok,
            mom_ok=mom_ok,
        )

        if not result["qualifies"]:
            return False

        tier = result["tier"]
        logger.info(
            "Mode2 NORMAL: %s  dist=$%.0f  mr=%.1f  bid=%.2f",
            tier, abs_dist, mr, bid,
        )

        await self._post_maker_order(distance_sign, bid, "normal", tier,
                                     mr=mr, dist=abs_dist, vol_scale=vol_scale)
        return True

    # ------------------------------------------------------------------
    # Bid helper
    # ------------------------------------------------------------------

    def _get_entry_bid(self, distance_sign):
        """Return the bid price in dollars (0-1 range) for our side.

        Yes side: use yes_bid from WS (already in dollars).
        No side: no_bid = 1 - yes_ask (already in dollars).
        """
        yes_bid = self.kalshi_ws.current_yes_bid
        yes_ask = self.kalshi_ws.current_yes_ask

        if yes_bid is None or yes_ask is None:
            return None

        if distance_sign > 0:
            bid = float(yes_bid)  # already in dollars
        else:
            bid = 1.0 - float(yes_ask)  # no_bid = 1 - yes_ask

        # Sanity check — silently skip extreme prices (normal near expiry)
        if bid < 0.01 or bid > 0.99:
            return None
        return bid

    # ------------------------------------------------------------------
    # Post maker order
    # ------------------------------------------------------------------

    async def _post_maker_order(self, distance_sign, bid_price, mode, tier,
                               mr=0, dist=0, vol_scale=1.0):
        """Compute sizing and post a maker-only order.

        Guards: skips if a position or resting order already exists.
        """
        # Guard: don't double-up
        if self.current_position or self.resting_order:
            return

        side = "yes" if distance_sign > 0 else "no"

        # Sizing
        balance = await self.get_current_bankroll()
        vol_per_min = 10.0
        candles = list(self.price_feed.candle_closes_1min)
        if len(candles) >= 2:
            now_ts = int(time.time())
            btc_dict = {}
            prices_f = [float(c) for c in candles[-35:]]
            for i, p in enumerate(prices_f):
                ts_key = str(now_ts - (len(prices_f) - 1 - i) * 60)
                btc_dict[ts_key] = p
            vol_per_min = compute_vol_ewma_abs(btc_dict, now_ts)

        # Use instance-level sizing (adjustable via /setsize)
        if vol_per_min < 25:
            pct = self._sizing_pct_low
            sizing_reason = f"low vol {pct*100:.1f}%"
        else:
            pct = self._sizing_pct_normal
            sizing_reason = f"normal {pct*100:.1f}%"

        spend = float(balance) * pct
        spend = min(spend, float(self.MAX_SPEND))
        if spend <= 0 or bid_price <= 0:
            return

        contracts = int(spend / bid_price)
        contracts = min(contracts, self.MAX_CONTRACTS)
        if contracts <= 0:
            return

        # Risk pre-trade check
        if self.risk:
            position_cost = Decimal(str(bid_price)) * Decimal(str(contracts))
            ok, reason = self.risk.check_pre_trade(
                balance, position_cost, [self.current_position] if self.current_position else []
            )
            if not ok:
                logger.info("Risk blocked: %s", reason)
                return

        # Place order
        vol_est = vol_scale * 30
        prefix = "[DRY RUN] " if self.dry_run else ""

        if self.dry_run:
            logger.info(
                "DRY RUN: WOULD POST %s %dx @ %.2f | MR=%.1f dist=$%.0f vol=$%.0f tier=%s mode=%s",
                side, contracts, bid_price, mr, dist, vol_est, tier, mode,
            )
            # Simulate: create a fake order that "fills" after 30s
            order_id = f"dry-{int(time.time())}"
            status = "resting"
            fill_count = 0
        else:
            price_decimal = Decimal(str(round(bid_price, 2)))
            try:
                resp = await self.kalshi.create_order(
                    ticker=self._current_ticker,
                    side=side,
                    count=contracts,
                    price=price_decimal,
                    post_only=True,
                )
            except Exception as e:
                logger.error("Order creation failed: %s", e)
                return
            order_id = resp.get("order_id", "")
            status = resp.get("status", "")
            fill_count = int(float(resp.get("fill_count_fp", "0")))

        logger.info(
            "%sOrder placed: %s %s %d @ %.2f  mode=%s tier=%s  MR=%.1f dist=$%.0f vol=$%.0f scale=%.2f  status=%s  fills=%d",
            prefix, side, self._current_ticker, contracts, bid_price, mode, tier,
            mr, dist, vol_est, vol_scale, status, fill_count,
        )

        # Create tracker
        tracker = OrderTracker(
            order_id=order_id,
            ticker=self._current_ticker,
            side=side,
            limit_price=bid_price,
            mode=mode,
            tier=tier,
            posted_ts=time.time(),
        )
        tracker.total_ordered = contracts

        # If immediately filled (post_only can still fill if price crosses)
        if fill_count > 0:
            fill_price = bid_price
            cost = fill_price * fill_count
            tracker.record_fill(fill_price, fill_count, cost)

        self.stats.orders_posted += 1

        if status in ("executed", "filled") or fill_count >= contracts:
            # Fully filled immediately
            self._set_position_from_tracker(tracker, contracts)
        else:
            # Resting
            self.resting_order = tracker

        # Telegram alert
        if self.telegram:
            try:
                dr = "[DRY RUN] " if self.dry_run else ""
                await self.telegram.send(
                    f"\U0001F4E4 ORDER  {mode.upper()} {tier}\n"
                    f"{side.upper()} {contracts} @ {int(bid_price*100)}c\n"
                    f"MR {mr:.1f}m  |  dist ${dist:.0f}  |  vol ${vol_est:.0f}/m (x{vol_scale:.1f})\n"
                    f"Size {pct*100:.1f}% ({sizing_reason})\n"
                    f"{self._current_ticker}"
                )
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Taker IOC fallback (when maker doesn't fill)
    # ------------------------------------------------------------------

    async def _post_taker_ioc(self, distance_sign, bid_price, mode, tier, mr=0, dist=0):
        """Post a taker IOC order as fallback when maker didn't fill.

        Uses the YES ask (or NO ask) to cross the spread and get an immediate fill.
        """
        if self.current_position or self.resting_order:
            return

        side = "yes" if distance_sign > 0 else "no"

        # Get the ask price (taker crosses the spread)
        yes_ask = self.kalshi_ws.current_yes_ask
        yes_bid = self.kalshi_ws.current_yes_bid
        if yes_ask is None or yes_bid is None:
            return

        if distance_sign > 0:
            ask_price = float(yes_ask)  # buying YES at ask
        else:
            ask_price = 1.0 - float(yes_bid)  # buying NO at no_ask = 1 - yes_bid

        if ask_price < 0.70 or ask_price > 0.99:
            return

        # Sizing (same as maker)
        balance = await self.get_current_bankroll()
        vol_per_min = 10.0
        candles = list(self.price_feed.candle_closes_1min)
        if len(candles) >= 2:
            now_ts = int(time.time())
            btc_dict = {}
            prices_f = [float(c) for c in candles[-35:]]
            for i, p in enumerate(prices_f):
                ts_key = str(now_ts - (len(prices_f) - 1 - i) * 60)
                btc_dict[ts_key] = p
            vol_per_min = compute_vol_ewma_abs(btc_dict, now_ts)

        if vol_per_min < 25:
            pct = self._sizing_pct_low
        else:
            pct = self._sizing_pct_normal

        spend = float(balance) * pct
        spend = min(spend, float(self.MAX_SPEND))
        if spend <= 0:
            return

        contracts = int(spend / ask_price)
        contracts = min(contracts, self.MAX_CONTRACTS)
        if contracts <= 0:
            return

        if self.dry_run:
            logger.info("DRY RUN: TAKER IOC %s %d @ %.2f", side, contracts, ask_price)
            return

        price_decimal = Decimal(str(round(ask_price, 2)))
        try:
            resp = await self.kalshi.create_order(
                ticker=self._current_ticker,
                side=side,
                count=contracts,
                price=price_decimal,
                post_only=False,
                time_in_force="immediate_or_cancel",
            )
        except Exception as e:
            logger.error("Taker IOC failed: %s", e)
            return

        order_id = resp.get("order_id", "")
        fill_count = int(float(resp.get("fill_count_fp", "0")))
        status = resp.get("status", "")

        logger.info(
            "TAKER IOC: %s %s %d @ %.2f  mode=%s  status=%s  fills=%d",
            side, self._current_ticker, contracts, ask_price, mode, status, fill_count,
        )

        if fill_count > 0:
            tracker = OrderTracker(
                order_id=order_id, ticker=self._current_ticker,
                side=side, limit_price=ask_price, mode=f"{mode}_taker",
                tier=tier, posted_ts=time.time(),
            )
            tracker.total_ordered = contracts
            tracker.record_fill(ask_price, fill_count, ask_price * fill_count)
            self.stats.orders_posted += 1
            self._set_position_from_tracker(tracker, fill_count)

            if self.telegram:
                try:
                    await self.telegram.send(
                        f"TAKER FALLBACK FILL: {side.upper()} {fill_count} @ {int(ask_price*100)}c\n"
                        f"Maker unfilled → IOC taker at ask\n"
                        f"{self._current_ticker}"
                    )
                except Exception:
                    pass

    # ------------------------------------------------------------------
    # Cancel resting order
    # ------------------------------------------------------------------

    async def _cancel_resting_order(self, reason):
        """Cancel the current resting order."""
        if not self.resting_order:
            return

        order_id = self.resting_order.order_id
        mode = self.resting_order.mode

        if self.dry_run:
            logger.info("DRY RUN: WOULD CANCEL %s order %s reason=%s", mode, order_id, reason)
        else:
            logger.info("Cancelling %s order %s: %s", mode, order_id, reason)
            try:
                await self.kalshi.cancel_order(order_id)
            except Exception as e:
                logger.warning("Cancel order failed: %s", e)

        # If partial fills happened, we have a position
        if self.resting_order.is_filled():
            self._set_position_from_tracker(self.resting_order, self.resting_order.total_filled)
            logger.info("Partial fill retained as position: %d contracts", self.resting_order.total_filled)

        if self.telegram:
            try:
                await self.telegram.send(
                    f"\U0000274C CANCEL  {mode} {order_id[:8]}\n"
                    f"Reason  {reason}"
                )
            except Exception:
                pass

        self.resting_order = None

    # ------------------------------------------------------------------
    # Fill callback (WebSocket — called synchronously from KalshiWS)
    # ------------------------------------------------------------------

    def _on_fill_sync(self, fill_data):
        """Synchronous callback wired to KalshiWS.on_fill.

        Schedules the async handler on the event loop.
        """
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self._handle_fill(fill_data))
        except RuntimeError:
            logger.warning("No event loop for fill callback")

    async def _handle_fill(self, fill_data):
        """Process a fill notification from WebSocket."""
        order_id = fill_data.get("order_id")
        count = fill_data.get("count", 0)
        yes_price = fill_data.get("yes_price")
        no_price = fill_data.get("no_price")

        if not self.resting_order or self.resting_order.order_id != order_id:
            logger.debug("Fill for unknown order: %s", order_id)
            return

        tracker = self.resting_order
        # Determine fill price in dollars (WS prices are already in dollars)
        if tracker.side == "yes" and yes_price is not None:
            fill_price = float(yes_price)  # already dollars
        elif tracker.side == "no" and no_price is not None:
            fill_price = float(no_price)  # already dollars
        else:
            fill_price = tracker.limit_price

        cost = fill_price * count
        tracker.record_fill(fill_price, count, cost)

        logger.info(
            "Fill: %s %d @ %.2f  total=%d  order=%s",
            tracker.side, count, fill_price, tracker.total_filled, order_id[:8],
        )

        # Promote to position if all contracts filled (safety net for missed order_update)
        if tracker.total_ordered > 0 and tracker.total_filled >= tracker.total_ordered:
            self._set_position_from_tracker(tracker, tracker.total_filled)
            self.resting_order = None
            logger.info("Position promoted from fill callback (all %d filled)", tracker.total_filled)

        if self.telegram:
            try:
                time_to_fill = time.time() - tracker.posted_ts
                await self.telegram.send(
                    f"\U00002705 FILL  {tracker.side.upper()} {count} @ {int(fill_price*100)}c\n"
                    f"Total {tracker.total_filled}/{tracker.total_ordered}\n"
                    f"Avg entry {int(tracker.avg_entry()*100)}c  |  {tracker.mode} {tracker.tier}\n"
                    f"Fill time {time_to_fill:.0f}s"
                )
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Order update callback
    # ------------------------------------------------------------------

    def _on_order_update_sync(self, update_data):
        """Synchronous callback for order status changes."""
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self._handle_order_update(update_data))
        except RuntimeError:
            pass

    async def _handle_order_update(self, update_data):
        """Process order status updates (cancelled, executed, etc.)."""
        order_id = update_data.get("order_id")
        status = update_data.get("status")

        if not self.resting_order or self.resting_order.order_id != order_id:
            return

        tracker = self.resting_order

        if status in ("executed", "filled"):
            # If fill messages already arrived, promote now with real fill price.
            # Otherwise, let _handle_fill promote when they arrive (prevents losing
            # the real fill price to limit_price fallback).
            if tracker.total_filled > 0:
                logger.info("Order %s executed — promoting with %d fills", order_id[:8], tracker.total_filled)
                self._set_position_from_tracker(tracker, tracker.total_filled)
                self.resting_order = None
            else:
                # Mark as executed; _handle_fill will promote when fills arrive
                tracker._order_update_executed = True
                logger.info("Order %s marked executed, waiting for fill messages", order_id[:8])
        elif status in ("cancelled", "canceled"):
            # Cancelled externally (e.g. by exchange)
            if tracker.is_filled():
                self._set_position_from_tracker(tracker, tracker.total_filled)
                logger.info("Order cancelled but had %d partial fills", tracker.total_filled)
            else:
                logger.info("Order %s cancelled with no fills", order_id[:8])
            self.resting_order = None

    # ------------------------------------------------------------------
    # Position from tracker
    # ------------------------------------------------------------------

    def _set_position_from_tracker(self, tracker, contracts):
        """Set current_position from an OrderTracker."""
        if contracts <= 0:
            return
        self.stats.orders_filled += 1
        entry_price = tracker.avg_entry() if tracker.avg_entry() > 0 else tracker.limit_price
        self.current_position = {
            "ticker": tracker.ticker,
            "side": tracker.side,
            "contracts": contracts,
            "entry_price": entry_price,
            "mode": tracker.mode,
            "tier": tracker.tier,
            "total_cost": tracker.total_cost,
            "timestamp": time.time(),
            "time_to_fill": round(time.time() - tracker.posted_ts, 1),
        }
        self._traded_tickers.add(tracker.ticker)
        logger.info(
            "Position set: %s %d %s @ %.2f  mode=%s tier=%s",
            tracker.side, contracts, tracker.ticker, entry_price, tracker.mode, tracker.tier,
        )

    # ------------------------------------------------------------------
    # Settlement
    # ------------------------------------------------------------------

    async def _check_settlement_via_api(self):
        """Check if current position's contract has settled.

        Kalshi settles KXBTC15M using CF Benchmarks BRTI — a 60-second
        average of per-second prices from 7 exchanges.  We MUST use
        Kalshi's official result, not our local BTC feed.

        Called when MR <= 0.1.  Retries up to 5 times with 3s gaps so we
        detect the result within ~15s of Kalshi publishing it.
        """
        if not self.current_position:
            return
        ticker = self.current_position["ticker"]
        for attempt in range(5):
            try:
                market_data = await self.kalshi.get_market(ticker)
                result = market_data.get("result", "")
                if result in ("yes", "no"):
                    await self._handle_settlement(ticker, result)
                    return
            except Exception as e:
                logger.debug("Settlement check attempt %d error: %s", attempt + 1, e)
            if attempt < 4:
                await asyncio.sleep(3)

    async def _handle_settlement(self, ticker, result):
        """Process a settled contract."""
        if not self.current_position or self.current_position["ticker"] != ticker:
            return

        pos = self.current_position
        side = pos["side"]
        contracts = pos["contracts"]
        entry_price = pos["entry_price"]
        mode = pos.get("mode", "normal")
        tier = pos.get("tier", "T1")

        # Won = our side matches the result
        won = (side == result)

        # PnL calculation
        if won:
            # Payout is $1 per contract; cost is entry_price per contract
            pnl = (1.0 - entry_price) * contracts
        else:
            # Lost everything we paid
            pnl = -entry_price * contracts

        # Subtract maker fees
        fee = compute_maker_fee(entry_price, contracts)
        pnl -= fee

        logger.info(
            "SETTLED: %s %s %d @ %.2f  result=%s  won=%s  pnl=$%.2f  fee=$%.2f",
            side, ticker, contracts, entry_price, result, won, pnl, fee,
        )

        # Track consecutive losses + pause
        if won:
            self._consecutive_losses = 0
        else:
            self._consecutive_losses += 1
            if self._consecutive_losses >= self._MAX_CONSEC_LOSSES:
                self._pause_until = time.time() + self._PAUSE_DURATION
                logger.warning(
                    "%d consecutive losses — pausing %d min",
                    self._consecutive_losses, self._PAUSE_DURATION // 60,
                )
                if self.telegram:
                    try:
                        await self.telegram.send(
                            f"\U000026A0 {self._consecutive_losses} consecutive losses\n"
                            f"Pausing trading for {self._PAUSE_DURATION // 60} min"
                        )
                    except Exception:
                        pass

        # Record in stats
        time_to_fill = pos.get("time_to_fill", 0)
        self.stats.record_trade(
            mode=mode,
            tier=tier,
            won=won,
            pnl=pnl,
            fill_price=entry_price,
            ticker=ticker,
            side=side,
            contracts=contracts,
            result=result,
            time_to_fill=time_to_fill,
        )

        # Update risk manager
        if self.risk and hasattr(self.risk, 'record_trade_result'):
            self.risk.record_trade_result(Decimal(str(round(pnl, 2))))

        # Clear position
        self.current_position = None

        # Telegram alert
        if self.telegram:
            try:
                emoji_str = "WIN" if won else "LOSS"
                pnl_str = f"+${pnl:.2f}" if pnl >= 0 else f"-${abs(pnl):.2f}"
                total = self.stats.wins + self.stats.losses
                wr = (self.stats.wins / total * 100) if total > 0 else 0
                icon = "\U0001F4B0" if won else "\U0001F6A8"
                await self.telegram.send(
                    f"{icon} {emoji_str}  {side.upper()} {contracts} @ {int(entry_price*100)}c\n"
                    f"Result {result.upper()}  |  P&L {pnl_str}  (fee ${fee:.2f})\n"
                    f"\U0001F4CA {self.stats.wins}W/{self.stats.losses}L ({wr:.1f}%)  ${self.stats.session_pnl:+.2f}\n"
                    f"{ticker}"
                )
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Minutes remaining
    # ------------------------------------------------------------------

    def compute_minutes_remaining(self):
        """Compute minutes remaining on the current contract."""
        if self._current_close_time is None:
            return None
        now = datetime.now(timezone.utc)
        delta = (self._current_close_time - now).total_seconds()
        return max(0, delta / 60.0)

    # ------------------------------------------------------------------
    # Balance cache
    # ------------------------------------------------------------------

    async def get_current_bankroll(self):
        """Real balance from Kalshi API. Cached 30 seconds."""
        now = time.time()
        if self._balance_cache is not None and (now - self._balance_cache_ts) < 30:
            return self._balance_cache
        try:
            t0 = time.time()
            self._balance_cache = await self.kalshi.get_balance()
            self._last_rest_latency = time.time() - t0
            self._balance_cache_ts = now
        except Exception:
            pass
        return self._balance_cache or Decimal("0")

    # ------------------------------------------------------------------
    # Prefetch next contract
    # ------------------------------------------------------------------

    def _prefetch_next_contract(self, markets):
        """Identify the next KXBTC15M contract for smooth transition."""
        current = self._current_ticker
        for m in markets:
            ticker = m.get("ticker", "")
            if ticker.startswith("KXBTC15M") and ticker != current:
                self._next_contract_ticker = ticker
                logger.debug("Next contract prefetched: %s", ticker)
                return

    # ------------------------------------------------------------------
    # Telegram command registration
    # ------------------------------------------------------------------

    async def _on_orders_paused(self, message):
        """Alert the operator when the Kalshi client pauses order placement."""
        if self.telegram:
            await self.telegram.send(message, level="CRITICAL")
        else:
            logger.error(message)

    async def _register_telegram_commands(self):
        """Register Telegram command handlers for this bot."""
        if not self.telegram:
            return

        from telegram.ext import Application, CommandHandler, ContextTypes
        from telegram import Update

        app = Application.builder().token(self.telegram.bot_token).build()

        async def _check(update):
            return str(update.effective_chat.id) == str(self.telegram.chat_id)

        async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
            if not await _check(update):
                return
            try:
                bal = await self.get_current_bankroll()
                btc = float(self.price_feed.get_brti_proxy())

                candles = list(self.price_feed.candle_closes_1min)
                vol_per_min = 10.0
                vol_scale = 0.5
                if len(candles) >= 2:
                    now_ts = int(time.time())
                    btc_dict = {}
                    prices_f = [float(c) for c in candles[-35:]]
                    for i, p in enumerate(prices_f):
                        ts_key = str(now_ts - (len(prices_f) - 1 - i) * 60)
                        btc_dict[ts_key] = p
                    vol_per_min = compute_vol_ewma_abs(btc_dict, now_ts)
                    vol_scale = compute_vol_scale(vol_per_min)

                if vol_per_min < 25:
                    pct = self._sizing_pct_low
                    sizing_reason = f"low vol {pct*100:.1f}%"
                else:
                    pct = self._sizing_pct_normal
                    sizing_reason = f"normal {pct*100:.1f}%"

                pos_str = "None"
                if self.current_position:
                    p = self.current_position
                    pos_str = (
                        f"{p['side'].upper()} {p['contracts']} "
                        f"{p['ticker']} @ {int(p['entry_price']*100)}c"
                    )
                resting_str = "None"
                if self.resting_order:
                    r = self.resting_order
                    resting_str = (
                        f"{r.mode} {r.tier} {r.side.upper()} @ {int(r.limit_price*100)}c "
                        f"fills={r.total_filled}"
                    )

                regime = "low" if vol_per_min < 25 else ("high" if vol_per_min > 60 else "normal")
                btc_age = self.price_feed.get_price_staleness()
                k_age = self.kalshi_ws.ticker_age()
                kill = "Active" if not (self.risk and self.risk.kill_switch_active) else "KILLED"

                s = self.stats
                fr = (s.orders_filled / s.orders_posted * 100) if s.orders_posted > 0 else 0

                mr_val = self.compute_minutes_remaining()
                mr_str = f"{mr_val:.1f}" if mr_val is not None else "N/A"
                dist_str = f"${abs(btc - self._current_strike):.0f}" if self._current_strike else "N/A"
                # Vol-scaled distance thresholds (#10 config)
                vs_fr = max(0.5, min(vol_per_min / 20, 3.0))
                vs_w1 = max(0.5, min(vol_per_min / 35, 3.0))
                if mr_val is not None and mr_val <= 2:
                    req = f"${20*vs_fr:.0f}"
                elif mr_val is not None and mr_val <= 4:
                    req = f"${100*vs_w1:.0f}"
                elif mr_val is not None and mr_val <= 6:
                    req = f"${200*vs_w1:.0f}"
                else:
                    req = "SKIP"

                total = s.wins + s.losses
                wr = (s.wins / total * 100) if total > 0 else 0

                kill_icon = "\U0001F7E2" if kill == "Active" else "\U0001F534"
                await update.message.reply_text(
                    f"\U000020BF  ${btc:,.2f}  |  Strike ${self._current_strike:,.0f}\n"
                    f"\U0001F4CF Dist {dist_str}  |  Need {req}\n"
                    f"\U000023F1 MR {mr_str}m  |  Vol ${vol_per_min:.0f}/m [{regime}]\n"
                    f"\n"
                    f"\U0001F3C6 {s.wins}W / {s.losses}L  ({wr:.1f}%)\n"
                    f"\U0001F4B5 PnL  ${s.session_pnl:+.2f}\n"
                    f"\U0001F4E5 Fills  {s.orders_filled}/{s.orders_posted} ({fr:.0f}%)\n"
                    f"\n"
                    f"\U0001F4E6 {pos_str}\n"
                    f"\U0001F4DD {resting_str}\n"
                    f"\U0001F4B0 Bal ${bal}  |  Size {pct*100:.1f}%\n"
                    f"\n"
                    f"{kill_icon} {kill}  |  BTC {btc_age:.1f}s  |  Kalshi {k_age:.1f}s"
                )
            except Exception as e:
                await update.message.reply_text(f"Error: {e}")

        async def cmd_config(update: Update, context: ContextTypes.DEFAULT_TYPE):
            if not await _check(update):
                return
            try:
                candles = list(self.price_feed.candle_closes_1min)
                vol_per_min = 10.0
                vol_scale = 0.5
                if len(candles) >= 2:
                    now_ts = int(time.time())
                    btc_dict = {}
                    prices_f = [float(c) for c in candles[-35:]]
                    for i, p in enumerate(prices_f):
                        ts_key = str(now_ts - (len(prices_f) - 1 - i) * 60)
                        btc_dict[ts_key] = p
                    vol_per_min = compute_vol_ewma_abs(btc_dict, now_ts)
                    vol_scale = compute_vol_scale(vol_per_min)

                vs_fr = max(0.5, min(vol_per_min / 20, 3.0))
                vs_w1 = max(0.5, min(vol_per_min / 35, 3.0))

                lines = ["CONFIG — Nexus (Hybrid Vol + 1min Trend)"]
                lines.append(f"Vol: ${vol_per_min:.1f}/min")
                lines.append("")
                lines.append("Distance Thresholds (base \u00D7 vol_scale):")
                lines.append(f"  MR 0-2: $20 \u00D7 {vs_fr:.2f} = ${20*vs_fr:.0f} (vb=20)")
                lines.append(f"  MR 2-4: $100 \u00D7 {vs_w1:.2f} = ${100*vs_w1:.0f} (vb=35)")
                lines.append(f"  MR 4-6: $200 \u00D7 {vs_w1:.2f} = ${200*vs_w1:.0f} (vb=35)")
                lines.append(f"  MR 6+:  SKIP")
                mode = "Nexus" if self._trend_filter_enabled and self._early_entry_enabled else ("Conservative" if not self._early_entry_enabled else "Custom")
                lines.append(f"\nMode: {mode}")
                lines.append(f"Early entry: {'ON' if self._early_entry_enabled else 'OFF'} (cap {self._early_max_bid*100:.0f}c)")
                lines.append(f"Trend filter: {'ON' if self._trend_filter_enabled else 'OFF'}")
                lines.append(f"Normal bid cap: {self._normal_max_bid*100:.0f}c")
                lines.append(f"Sizing: {self._sizing_pct_normal*100:.1f}% / {self._sizing_pct_low*100:.1f}% low vol")
                lines.append(f"Repost: 1s/10s/30s adaptive")
                lines.append(f"Consec loss pause: {self._MAX_CONSEC_LOSSES} losses -> {self._PAUSE_DURATION // 60} min halt")

                await update.message.reply_text("\n".join(lines))
            except Exception as e:
                await update.message.reply_text(f"Error: {e}")

        async def cmd_trades(update: Update, context: ContextTypes.DEFAULT_TYPE):
            if not await _check(update):
                return
            trades = self.stats.trade_history[-10:]
            if not trades:
                await update.message.reply_text("No trades yet")
                return
            lines = ["RECENT TRADES"]
            for t in trades:
                w = "W" if t.get("won") else "L"
                pnl = t.get("pnl", 0)
                mode = t.get("mode", "?")
                tier = t.get("tier", "?")
                fp = t.get("fill_price", 0)
                side = t.get("side", "?")
                ttf = t.get("time_to_fill", 0)
                lines.append(
                    f"{w} {side.upper()} {mode}/{tier} @ {int(fp*100)}c | "
                    f"${pnl:+.2f} | {ttf:.0f}s fill"
                )
            await update.message.reply_text("\n".join(lines))

        async def cmd_pnl(update: Update, context: ContextTypes.DEFAULT_TYPE):
            if not await _check(update):
                return
            s = self.stats
            total = s.wins + s.losses
            wr = (s.wins / total * 100) if total > 0 else 0

            early_wr = (s.early_wins / s.early_count * 100) if s.early_count > 0 else 0
            normal_wr = (s.normal_wins / s.normal_count * 100) if s.normal_count > 0 else 0
            fr = (s.orders_filled / s.orders_posted * 100) if s.orders_posted > 0 else 0

            await update.message.reply_text(
                f"P&L BREAKDOWN\n"
                f"Total: {s.wins}W/{s.losses}L ({wr:.0f}%) ${s.session_pnl:+.2f}\n"
                f"Fill rate: {s.orders_filled}/{s.orders_posted} ({fr:.0f}%)\n\n"
                f"Early: {s.early_count} trades ({early_wr:.0f}% WR)\n"
                f"  P&L: ${s.early_pnl:+.2f}  avg entry: {s.early_avg_price:.2f}\n\n"
                f"Normal: {s.normal_count} trades ({normal_wr:.0f}% WR)\n"
                f"  P&L: ${s.normal_pnl:+.2f}  avg entry: {s.normal_avg_price:.2f}"
            )

        async def cmd_health(update: Update, context: ContextTypes.DEFAULT_TYPE):
            if not await _check(update):
                return
            try:
                pf = self.price_feed
                cb_age = time.time() - pf.coinbase_last_update if pf.coinbase_last_update else 999
                kr_age = time.time() - pf.kraken_last_update if pf.kraken_last_update else 999
                bs_age = time.time() - pf.bitstamp_last_update if pf.bitstamp_last_update else 999
                gm_age = time.time() - pf.gemini_last_update if pf.gemini_last_update else 999
                btc_age = pf.get_price_staleness()
                k_ticker_age = self.kalshi_ws.ticker_age()
                k_ob_age = self.kalshi_ws.orderbook_age()

                cb_ok = "\U0001F7E2" if cb_age < 10 else "\U0001F534"
                kr_ok = "\U0001F7E2" if kr_age < 10 else "\U0001F534"
                bs_ok = "\U0001F7E2" if bs_age < 30 else "\U0001F534"
                gm_ok = "\U0001F7E2" if gm_age < 30 else "\U0001F534"
                k_ok = "\U0001F7E2" if k_ticker_age < 10 else "\U0001F534"
                ob_ok = "\U0001F7E2" if k_ob_age < 10 else "\U0001F534"

                mr_val = self.compute_minutes_remaining()
                mr_str = f"{mr_val:.1f}m" if mr_val is not None else "N/A"

                yes_bid = self.kalshi_ws.current_yes_bid
                yes_ask = self.kalshi_ws.current_yes_ask
                # Determine which side the bot would trade
                try:
                    btc_now = float(self.price_feed.get_brti_proxy())
                    strike = self._current_strike
                    if strike > 0:
                        bot_side = "YES" if btc_now > strike else "NO"
                        dist_now = abs(btc_now - strike)
                        if bot_side == "YES":
                            our_bid = f"{yes_bid*100:.0f}c" if yes_bid is not None else "N/A"
                            our_ask = f"{yes_ask*100:.0f}c" if yes_ask is not None else "N/A"
                        else:
                            # NO bid = 1 - yes_ask, NO ask = 1 - yes_bid
                            no_bid = (1.0 - yes_ask) if yes_ask is not None else None
                            no_ask = (1.0 - yes_bid) if yes_bid is not None else None
                            our_bid = f"{no_bid*100:.0f}c" if no_bid is not None else "N/A"
                            our_ask = f"{no_ask*100:.0f}c" if no_ask is not None else "N/A"
                    else:
                        bot_side = "?"
                        dist_now = 0
                        our_bid = f"{yes_bid*100:.0f}c" if yes_bid is not None else "N/A"
                        our_ask = f"{yes_ask*100:.0f}c" if yes_ask is not None else "N/A"
                except Exception:
                    bot_side = "?"
                    dist_now = 0
                    our_bid = f"{yes_bid*100:.0f}c" if yes_bid is not None else "N/A"
                    our_ask = f"{yes_ask*100:.0f}c" if yes_ask is not None else "N/A"
                spread_str = "N/A"
                if yes_bid is not None and yes_ask is not None:
                    spread = float(yes_ask) - float(yes_bid)
                    spread_str = f"{spread*100:.0f}c"
                ob_src = "orderbook" if (self._current_ticker and self._current_ticker in self.kalshi_ws._orderbooks) else "ticker"

                pause_str = ""
                if self._pause_until > time.time():
                    remaining = int(self._pause_until - time.time())
                    pause_str = f"\n\U000026A0 PAUSED {remaining}s remaining ({self._consecutive_losses} consec losses)"

                await update.message.reply_text(
                    f"\U0001F4E1 WS HEALTH\n"
                    f"{cb_ok} Coinbase  {cb_age:.0f}s\n"
                    f"{kr_ok} Kraken  {kr_age:.0f}s\n"
                    f"{bs_ok} Bitstamp  {bs_age:.0f}s\n"
                    f"{gm_ok} Gemini  {gm_age:.0f}s\n"
                    f"{k_ok} Kalshi ticker  {k_ticker_age:.0f}s\n"
                    f"{ob_ok} Kalshi book  {k_ob_age:.0f}s\n"
                    f"\n"
                    f"\U0001F4CA BTC age {btc_age:.1f}s  |  REST {self._last_rest_latency*1000:.0f}ms\n"
                    f"\U0001F4D6 {bot_side} Bid {our_bid}  |  Ask {our_ask}  |  Spread {spread_str}  [{ob_src}]\n"
                    f"\U0001F4CB {self._current_ticker or 'None'}  |  MR {mr_str}  |  Dist ${dist_now:.0f}"
                    f"{pause_str}"
                )
            except Exception as e:
                await update.message.reply_text(f"Error: {e}")

        async def cmd_kill(update: Update, context: ContextTypes.DEFAULT_TYPE):
            if not await _check(update):
                return
            self._shutdown.set()
            if self.risk:
                self.risk.activate_kill_switch("Manual kill via Telegram")
            try:
                await self.kalshi.batch_cancel_all()
            except Exception:
                pass
            await update.message.reply_text("Kill switch ACTIVATED. Bot shutting down.")

        async def cmd_resume(update: Update, context: ContextTypes.DEFAULT_TYPE):
            if not await _check(update):
                return
            if context.args and context.args[0] == "confirm":
                self._shutdown.clear()
                self._pause_until = 0.0
                self._consecutive_losses = 0
                if self.risk:
                    self.risk.kill_switch_active = False
                    self.risk.kill_switch_reason = ""
                    self.risk.consecutive_losses = 0
                await update.message.reply_text("Resumed. Kill switch + loss pause cleared.")
            else:
                await update.message.reply_text("Type /resume confirm")

        async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
            if not await _check(update):
                return
            await update.message.reply_text(
                "NEXUS MAKER BOT\n\n"
                "Info:\n"
                "/status - BTC, strike, distance, MR, record\n"
                "/config - distances, sizing, mode\n"
                "/trades - last 10 trades\n"
                "/pnl - PnL breakdown\n"
                "/health - WS connections, orderbook\n\n"
                "Mode:\n"
                "/mode - show current mode\n"
                "/mode nexus - full optimizations\n"
                "/mode conservative - safer settings\n"
                "/early on|off [cap] - toggle early entry\n"
                "/trend on|off - toggle trend filter\n"
                "/cap N [E] - set bid caps (normal, early)\n\n"
                "Settings:\n"
                "/setsize N [L] - sizing %\n"
                "/setmaxcontracts N - max contracts\n"
                "/fixstats W L PnL - correct record\n\n"
                "Control:\n"
                "/kill - stop + cancel all\n"
                "/resume confirm - resume"
            )

        async def cmd_fixstats(update: Update, context: ContextTypes.DEFAULT_TYPE):
            if not await _check(update):
                return
            if not context.args or len(context.args) < 3:
                await update.message.reply_text("Usage: /fixstats WINS LOSSES PNL\nExample: /fixstats 10 2 150.50")
                return
            try:
                wins = int(context.args[0])
                losses = int(context.args[1])
                pnl = float(context.args[2])
                old = f"{self.stats.wins}W/{self.stats.losses}L ${self.stats.session_pnl:+.2f}"
                self.stats.wins = wins
                self.stats.losses = losses
                self.stats.session_pnl = pnl
                self.stats.save_stats()
                await update.message.reply_text(
                    f"Stats updated:\n"
                    f"Old: {old}\n"
                    f"New: {wins}W/{losses}L ${pnl:+.2f}"
                )
                logger.info("Stats manually fixed: %dW/%dL $%.2f", wins, losses, pnl)
            except Exception as e:
                await update.message.reply_text(f"Error: {e}")

        async def cmd_setsize(update: Update, context: ContextTypes.DEFAULT_TYPE):
            if not await _check(update):
                return
            if not context.args:
                await update.message.reply_text(
                    f"Current sizing: normal={self._sizing_pct_normal*100:.1f}%, "
                    f"low_vol={self._sizing_pct_low*100:.1f}%\n"
                    f"Usage: /setsize NORMAL [LOW]\n"
                    f"Example: /setsize 5 7.5"
                )
                return
            try:
                normal_pct = float(context.args[0])
                if normal_pct < 1 or normal_pct > 30:
                    await update.message.reply_text("Sizing must be between 1% and 30%")
                    return
                low_pct = float(context.args[1]) if len(context.args) >= 2 else normal_pct * 1.5
                if low_pct < 1 or low_pct > 30:
                    await update.message.reply_text("Low vol sizing must be between 1% and 30%")
                    return
                old_normal = self._sizing_pct_normal
                old_low = self._sizing_pct_low
                self._sizing_pct_normal = normal_pct / 100
                self._sizing_pct_low = low_pct / 100
                await update.message.reply_text(
                    f"Sizing updated:\n"
                    f"Normal: {old_normal*100:.1f}% → {normal_pct:.1f}%\n"
                    f"Low vol: {old_low*100:.1f}% → {low_pct:.1f}%"
                )
                logger.info("Sizing changed: %.1f%% normal, %.1f%% low vol", normal_pct, low_pct)
            except Exception as e:
                await update.message.reply_text(f"Error: {e}")

        async def cmd_setmaxcontracts(update: Update, context: ContextTypes.DEFAULT_TYPE):
            if not await _check(update):
                return
            if not context.args:
                await update.message.reply_text(f"Current max contracts: {self.MAX_CONTRACTS}\nUsage: /setmaxcontracts N")
                return
            try:
                n = int(context.args[0])
                if n < 1 or n > 99999:
                    await update.message.reply_text("Must be between 1 and 99999")
                    return
                old = self.MAX_CONTRACTS
                self.MAX_CONTRACTS = n
                await update.message.reply_text(f"Max contracts: {old} → {n}")
                logger.info("Max contracts changed: %d → %d", old, n)
            except Exception as e:
                await update.message.reply_text(f"Error: {e}")

        async def cmd_mode(update: Update, context: ContextTypes.DEFAULT_TYPE):
            if not await _check(update):
                return
            try:
                args = context.args
                if not args:
                    # Show current mode
                    mode = "Nexus" if self._trend_filter_enabled and self._orderbook_pricing else "Conservative"
                    await update.message.reply_text(
                        f"\U0001F3AF MODE: {mode}\n\n"
                        f"Early entry: {'ON' if self._early_entry_enabled else 'OFF'}\n"
                        f"Trend filter: {'ON' if self._trend_filter_enabled else 'OFF'}\n"
                        f"Orderbook pricing: {'ON' if self._orderbook_pricing else 'OFF'}\n"
                        f"Early bid cap: {self._early_max_bid*100:.0f}c\n"
                        f"Normal bid cap: {self._normal_max_bid*100:.0f}c\n"
                        f"Sizing: {self._sizing_pct_normal*100:.1f}%/{self._sizing_pct_low*100:.1f}%\n"
                        f"\nUse /mode nexus or /mode conservative"
                    )
                    return

                mode = args[0].lower()
                if mode == "nexus":
                    self._early_entry_enabled = True
                    self._early_max_bid = 0.95
                    self._normal_max_bid = 0.98
                    self._trend_filter_enabled = True
                    self._orderbook_pricing = True
                    self._sizing_pct_normal = 0.10
                    self._sizing_pct_low = 0.15
                    await update.message.reply_text(
                        "\U0001F7E2 NEXUS MODE\n"
                        "Early entry ON (95c cap)\n"
                        "Trend filter ON\n"
                        "Orderbook pricing ON\n"
                        "Sizing 10%/15%"
                    )
                elif mode in ("conservative", "safe"):
                    self._early_entry_enabled = False
                    self._early_max_bid = 0.90
                    self._normal_max_bid = 0.99
                    self._trend_filter_enabled = True
                    self._orderbook_pricing = True
                    self._sizing_pct_normal = 0.05
                    self._sizing_pct_low = 0.075
                    await update.message.reply_text(
                        "\U0001F7E1 CONSERVATIVE MODE\n"
                        "Early entry OFF\n"
                        "Trend filter ON\n"
                        "Orderbook pricing ON\n"
                        "Sizing 5%/7.5%\n"
                        "Normal bid cap 99c"
                    )
                else:
                    await update.message.reply_text("Usage: /mode nexus or /mode conservative")
            except Exception as e:
                await update.message.reply_text(f"Error: {e}")

        async def cmd_early(update: Update, context: ContextTypes.DEFAULT_TYPE):
            if not await _check(update):
                return
            args = context.args
            if not args:
                await update.message.reply_text(
                    f"Early entry: {'ON' if self._early_entry_enabled else 'OFF'} (cap {self._early_max_bid*100:.0f}c)\n"
                    f"Usage: /early on|off [cap_cents]"
                )
                return
            cmd = args[0].lower()
            if cmd == "on":
                self._early_entry_enabled = True
                if len(args) > 1:
                    self._early_max_bid = int(args[1]) / 100.0
                await update.message.reply_text(f"\U0001F7E2 Early entry ON (cap {self._early_max_bid*100:.0f}c)")
            elif cmd == "off":
                self._early_entry_enabled = False
                await update.message.reply_text("\U0001F534 Early entry OFF")
            else:
                await update.message.reply_text("Usage: /early on|off [cap_cents]")

        async def cmd_trend(update: Update, context: ContextTypes.DEFAULT_TYPE):
            if not await _check(update):
                return
            args = context.args
            if not args:
                await update.message.reply_text(f"Trend filter: {'ON' if self._trend_filter_enabled else 'OFF'}\nUsage: /trend on|off")
                return
            cmd = args[0].lower()
            if cmd == "on":
                self._trend_filter_enabled = True
                await update.message.reply_text("\U0001F7E2 Trend filter ON")
            elif cmd == "off":
                self._trend_filter_enabled = False
                await update.message.reply_text("\U0001F534 Trend filter OFF (dangerous!)")
            else:
                await update.message.reply_text("Usage: /trend on|off")

        async def cmd_cap(update: Update, context: ContextTypes.DEFAULT_TYPE):
            if not await _check(update):
                return
            args = context.args
            if not args:
                await update.message.reply_text(
                    f"Normal bid cap: {self._normal_max_bid*100:.0f}c\n"
                    f"Early bid cap: {self._early_max_bid*100:.0f}c\n"
                    f"Usage: /cap NORMAL_CENTS [EARLY_CENTS]"
                )
                return
            try:
                normal = int(args[0])
                early = int(args[1]) if len(args) > 1 else normal
                if not (70 <= normal <= 99 and 70 <= early <= 99):
                    await update.message.reply_text("Must be between 70 and 99")
                    return
                self._normal_max_bid = normal / 100.0
                self._early_max_bid = early / 100.0
                await update.message.reply_text(f"Bid caps: normal={normal}c early={early}c")
            except Exception as e:
                await update.message.reply_text(f"Error: {e}")

        app.add_handler(CommandHandler("status", cmd_status))
        app.add_handler(CommandHandler("config", cmd_config))
        app.add_handler(CommandHandler("trades", cmd_trades))
        app.add_handler(CommandHandler("pnl", cmd_pnl))
        app.add_handler(CommandHandler("health", cmd_health))
        app.add_handler(CommandHandler("fixstats", cmd_fixstats))
        app.add_handler(CommandHandler("setsize", cmd_setsize))
        app.add_handler(CommandHandler("setmaxcontracts", cmd_setmaxcontracts))
        app.add_handler(CommandHandler("kill", cmd_kill))
        app.add_handler(CommandHandler("resume", cmd_resume))
        app.add_handler(CommandHandler("mode", cmd_mode))
        app.add_handler(CommandHandler("early", cmd_early))
        app.add_handler(CommandHandler("trend", cmd_trend))
        app.add_handler(CommandHandler("cap", cmd_cap))
        app.add_handler(CommandHandler("help", cmd_help))

        await app.initialize()
        await app.start()
        await app.updater.start_polling(drop_pending_updates=True)
        self._telegram_app = app
        logger.info("B24 Maker Bot Telegram commands registered")


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    dry = "--dry-run" in sys.argv
    if dry:
        logger.info("DRY RUN MODE — no real orders will be placed")
    bot = MakerBot(dry_run=dry)
    try:
        asyncio.run(bot.run())
    except KeyboardInterrupt:
        logger.info("Shutdown by keyboard")
