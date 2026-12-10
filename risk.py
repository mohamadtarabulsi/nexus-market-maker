"""Risk management module — kill switch and 7 pre-trade checks.

The risk manager enforces monetary and exposure limits as class constants.
"""

from __future__ import annotations

import asyncio
import logging
from decimal import Decimal
from typing import List, Optional, Tuple

logger = logging.getLogger(__name__)


class RiskManager:
    """Enforces hard limits on every trade before it reaches the exchange."""

    MAX_CONSECUTIVE_LOSSES: int = 8
    MAX_CONCURRENT_POSITIONS: int = 10  # bot only holds 1 at a time; high limit avoids ghost position blocks
    MAX_DAILY_TRADES: int = 999999  # unlimited

    def __init__(self, bankroll: Decimal) -> None:
        self.starting_bankroll: Decimal = bankroll
        self.daily_start_bankroll: Decimal = bankroll
        self.peak_bankroll: Decimal = bankroll
        self.daily_pnl: Decimal = Decimal("0")
        self.consecutive_losses: int = 0
        self.kill_switch_active: bool = False
        self.kill_switch_reason: str = ""
        self.trades_today: int = 0
        self._order_lock: Optional[asyncio.Lock] = None

        # Adjustable via Telegram commands
        self.daily_loss_percent: Decimal = Decimal("0.35")       # 35% of bankroll
        self.max_drawdown_percent: Decimal = Decimal("0.35")     # 35% from peak
        self.max_position_percent: Decimal = Decimal("0.30")     # 30% max (supports dynamic sizing)

    def refresh_bankroll(self, current_bankroll: Decimal) -> None:
        """Update daily_start_bankroll so loss limits scale with growth."""
        self.daily_start_bankroll = current_bankroll
        if current_bankroll > self.peak_bankroll:
            self.peak_bankroll = current_bankroll

    # ------------------------------------------------------------------
    # order_lock — lazily created to avoid event-loop issues at import time
    # ------------------------------------------------------------------

    @property
    def order_lock(self) -> asyncio.Lock:
        """Return the async order lock, creating it inside the running event loop."""
        if self._order_lock is None:
            self._order_lock = asyncio.Lock()
        return self._order_lock

    # ------------------------------------------------------------------
    # Pre-trade gate — ALL 7 checks must pass
    # ------------------------------------------------------------------

    def check_pre_trade(
        self,
        bankroll: Decimal,
        position_cost: Decimal,
        existing_positions: List,
    ) -> Tuple[bool, str]:
        """ALL checks must pass before any order is placed.

        Returns (True, "") if all checks pass, or (False, reason) on the
        FIRST failure encountered.
        """
        # 1. Kill switch
        if self.kill_switch_active:
            return False, f"Kill switch active: {self.kill_switch_reason}"

        # 2. Daily loss limit (percentage of current daily start bankroll)
        daily_loss_limit = -(self.daily_start_bankroll * self.daily_loss_percent)
        if self.daily_pnl < daily_loss_limit:
            self.activate_kill_switch(f"Daily loss limit breached: {self.daily_pnl} < {daily_loss_limit}")
            return False, (
                f"Daily loss limit breached: {self.daily_pnl} "
                f"< {daily_loss_limit} ({self.daily_loss_percent*100:.0f}% of {self.daily_start_bankroll})"
            )

        # 3. Consecutive losses
        if self.consecutive_losses >= self.MAX_CONSECUTIVE_LOSSES:
            self.activate_kill_switch(f"{self.consecutive_losses} consecutive losses")
            return False, (
                f"Consecutive losses limit: {self.consecutive_losses} "
                f">= {self.MAX_CONSECUTIVE_LOSSES}"
            )

        # 4. Max drawdown from peak
        if self.peak_bankroll > 0:
            drawdown = (self.peak_bankroll - bankroll) / self.peak_bankroll
            if drawdown > self.max_drawdown_percent:
                self.activate_kill_switch(f"Max drawdown breached: {drawdown:.4f}")
                return False, (
                    f"Max drawdown breached: {drawdown:.4f} "
                    f"> {self.max_drawdown_percent}"
                )

        # 5. Single position size
        max_position = bankroll * self.max_position_percent
        if position_cost > max_position:
            return False, (
                f"Position size too large: {position_cost} "
                f"> {max_position} ({self.max_position_percent*100:.0f}% of {bankroll})"
            )

        # 6. Concurrent position count
        if len(existing_positions) >= self.MAX_CONCURRENT_POSITIONS:
            return False, (
                f"Concurrent positions limit: {len(existing_positions)} "
                f">= {self.MAX_CONCURRENT_POSITIONS}"
            )

        # 7. Daily trade velocity
        if self.trades_today >= self.MAX_DAILY_TRADES:
            return False, (
                f"Daily trade limit reached: {self.trades_today} "
                f">= {self.MAX_DAILY_TRADES}"
            )

        return True, ""

    # ------------------------------------------------------------------
    # Trade result tracking
    # ------------------------------------------------------------------

    def record_trade_result(self, pnl: Decimal) -> None:
        """Update P&L tracking after each settled trade."""
        self.daily_pnl += pnl
        self.trades_today += 1

        if pnl >= 0:
            # Win (or breakeven): reset consecutive loss counter
            self.consecutive_losses = 0
        else:
            # Loss: increment consecutive loss counter
            self.consecutive_losses += 1

        # Update peak bankroll: starting_bankroll + cumulative daily_pnl
        current_effective = self.starting_bankroll + self.daily_pnl
        if current_effective > self.peak_bankroll:
            self.peak_bankroll = current_effective

    # ------------------------------------------------------------------
    # Kill switch
    # ------------------------------------------------------------------

    def activate_kill_switch(self, reason: str) -> None:
        """IMMEDIATELY halt all trading."""
        self.kill_switch_active = True
        self.kill_switch_reason = reason
        logger.critical(f"KILL SWITCH ACTIVATED: {reason}")

    # ------------------------------------------------------------------
    # Daily reset
    # ------------------------------------------------------------------

    def reset_daily(self) -> None:
        """Called at midnight. Reset daily counters only.

        Does NOT reset: kill_switch, kill_switch_reason, consecutive_losses.
        """
        self.daily_pnl = Decimal("0")
        self.trades_today = 0
