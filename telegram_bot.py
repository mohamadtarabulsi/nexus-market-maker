"""Telegram bot integration for KXBTC trading alerts and commands."""

import asyncio
import logging
import time
from datetime import datetime
from decimal import Decimal
from typing import Optional

from telegram import Bot as TGBot, Update
from telegram.ext import Application, CommandHandler, ContextTypes

logger = logging.getLogger(__name__)


class TelegramNotifier:
    """Sends trading alerts and accepts commands via Telegram."""

    def __init__(self, bot_token: str, chat_id: str):
        self.bot_token = bot_token
        self.chat_id = chat_id
        self.bot = TGBot(token=bot_token)
        self._app: Optional[Application] = None
        self._trading_bot = None  # Reference to the main Bot instance

    def set_trading_bot(self, trading_bot):
        """Set reference to the main trading Bot for command handlers."""
        self._trading_bot = trading_bot

    # ------------------------------------------------------------------
    # Notifications (bot → user)
    # ------------------------------------------------------------------

    async def send(self, message: str, level: str = "INFO") -> None:
        """Send a message to the configured chat. Never raises — logs errors."""
        prefix = {"INFO": "\u2139\ufe0f", "WARNING": "\u26a0\ufe0f", "CRITICAL": "\U0001f6a8"}.get(level, "")
        try:
            await self.bot.send_message(
                chat_id=self.chat_id,
                text=f"{prefix} {message}",
            )
        except Exception as e:
            logger.warning("Telegram send failed: %s", e)

    async def notify_trade(self, side: str, contracts: int, ticker: str,
                           edge: float, price: float, btc_price: float) -> None:
        """Notify when a trade is placed."""
        emoji = "\U0001f7e2 BUY" if side == "yes" else "\U0001f534 BUY"
        await self.send(
            f"<b>TRADE</b>\n"
            f"{emoji} {contracts} {side.upper()}\n"
            f"Contract: <code>{ticker}</code>\n"
            f"Price: {int(price * 100)}\u00a2 | Edge: {edge * 100:.1f}%\n"
            f"BTC: ${btc_price:,.2f}"
        )

    async def notify_settlement(self, ticker: str, result: str, pnl: Decimal) -> None:
        """Notify when a position settles."""
        emoji = "\u2705" if pnl >= 0 else "\u274c"
        pnl_str = f"+${float(pnl):.2f}" if pnl >= 0 else f"-${abs(float(pnl)):.2f}"
        await self.send(
            f"{emoji} <b>SETTLED</b>\n"
            f"<code>{ticker}</code>\n"
            f"Result: {result.upper()} | P&L: {pnl_str}"
        )

    async def notify_kill_switch(self, reason: str) -> None:
        """Notify when kill switch activates."""
        await self.send(
            f"<b>KILL SWITCH ACTIVATED</b>\n"
            f"Reason: {reason}\n"
            f"All trading halted. Manual restart required.",
            level="CRITICAL"
        )

    async def notify_startup(self, bankroll: Decimal, brier: float,
                              historical_markets: int) -> None:
        """Notify successful startup."""
        await self.send(
            f"<b>BOT STARTED</b>\n"
            f"Bankroll: ${float(bankroll):.2f}\n"
            f"Brier Score: {brier:.4f}\n"
            f"Backtested: {historical_markets} markets"
        )

    async def notify_daily_summary(self, trades: int, wins: int, losses: int,
                                    pnl: Decimal, brier: Optional[float]) -> None:
        """Send end-of-day summary."""
        brier_str = f"{brier:.3f}" if brier is not None else "N/A"
        await self.send(
            f"<b>DAILY SUMMARY</b>\n"
            f"Trades: {trades} ({wins}W / {losses}L)\n"
            f"P&L: {'+'if pnl >= 0 else ''}${float(pnl):.2f}\n"
            f"Brier: {brier_str}"
        )

    async def notify_warning(self, message: str) -> None:
        """Send a warning notification."""
        await self.send(message, level="WARNING")

    # ------------------------------------------------------------------
    # Commands (user → bot)
    # ------------------------------------------------------------------

    async def setup_commands(self) -> None:
        """Register command handlers and start polling in background."""
        self._app = Application.builder().token(self.bot_token).build()

        self._app.add_handler(CommandHandler("status", self._cmd_status))
        self._app.add_handler(CommandHandler("balance", self._cmd_balance))
        self._app.add_handler(CommandHandler("positions", self._cmd_positions))
        self._app.add_handler(CommandHandler("trades", self._cmd_trades))
        self._app.add_handler(CommandHandler("config", self._cmd_config))
        self._app.add_handler(CommandHandler("pnl", self._cmd_pnl))
        self._app.add_handler(CommandHandler("kill", self._cmd_kill))
        self._app.add_handler(CommandHandler("resume", self._cmd_resume))
        self._app.add_handler(CommandHandler("setsize", self._cmd_setsize))
        self._app.add_handler(CommandHandler("setdrawdown", self._cmd_setdrawdown))
        self._app.add_handler(CommandHandler("health", self._cmd_health))
        self._app.add_handler(CommandHandler("fixstats", self._cmd_fixstats))
        self._app.add_handler(CommandHandler("help", self._cmd_help))

        # Initialize and start polling (non-blocking)
        await self._app.initialize()
        await self._app.start()
        await self._app.updater.start_polling(drop_pending_updates=True)
        logger.info("Telegram command polling started")

    async def stop(self) -> None:
        """Stop the Telegram bot polling."""
        if self._app:
            try:
                await self._app.updater.stop()
                await self._app.stop()
                await self._app.shutdown()
            except Exception as e:
                logger.warning("Telegram shutdown error: %s", e)

    def _check_auth(self, update: Update) -> bool:
        """Only respond to the configured chat_id."""
        return str(update.effective_chat.id) == str(self.chat_id)

    async def _cmd_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._check_auth(update): return
        bot = self._trading_bot
        if not bot: return
        try:
            real_bal = await bot.get_current_bankroll()
            btc = float(bot.price_feed.get_brti_proxy())
            vol = bot.price_feed.ewma_vol * btc
            pos_str = "None"
            if bot.current_position:
                p = bot.current_position
                pos_str = f"{p['side'].upper()} {p['contracts']} {p['ticker']} @ {p['entry_price']}c"
            kill = "Active" if not (bot.risk and bot.risk.kill_switch_active) else "KILLED"
            gap = ""
            if bot._last_trade_time:
                secs = (datetime.now() - bot._last_trade_time).total_seconds()
                gap = f"\nLast trade: {int(secs/60)}min ago"
            manual = ""
            if bot.manual_wins + bot.manual_losses > 0:
                manual = f"\nManual: {bot.manual_wins}W/{bot.manual_losses}L ${float(bot.manual_pnl):+.2f}"
            await update.message.reply_text(
                f"STATUS\nBTC: ${btc:,.2f}\nVol: +/-${vol:.0f}/min\n"
                f"Balance: ${real_bal}\nPosition: {pos_str}\n"
                f"Bot: {bot.wins}W/{bot.losses}L ${float(bot.session_pnl):+.2f}{manual}\n"
                f"Kill Switch: {kill}{gap}")
        except Exception as e:
            await update.message.reply_text(f"Error: {e}")

    async def _cmd_balance(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._check_auth(update): return
        bot = self._trading_bot
        if not bot: return
        try:
            real_bal = await bot.get_current_bankroll()
            await update.message.reply_text(
                f"BALANCE\nKalshi: ${real_bal}\nBot P&L: ${float(bot.session_pnl):+.2f}\n"
                f"Wins: {bot.wins} | Losses: {bot.losses}")
        except Exception as e:
            await update.message.reply_text(f"Error: {e}")

    async def _cmd_positions(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._check_auth(update): return
        bot = self._trading_bot
        if not bot: return
        try:
            pos = bot.current_position
            if not pos:
                await update.message.reply_text("No open position")
                return
            btc = float(bot.price_feed.get_brti_proxy())
            await update.message.reply_text(
                f"POSITION\nContract: {pos['ticker']}\nSide: {pos['side'].upper()}\n"
                f"Contracts: {pos['contracts']}\nEntry: {pos['entry_price']}c\nBTC: ${btc:,.2f}")
        except Exception as e:
            await update.message.reply_text(f"Error: {e}")

    async def _cmd_trades(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._check_auth(update): return
        bot = self._trading_bot
        if not bot: return
        try:
            trades = bot.trade_history[-10:]
            if not trades:
                await update.message.reply_text("No trades this session")
                return
            lines = ["RECENT TRADES"]
            for t in trades:
                emoji = "WIN" if t.get("won") else "LOSS"
                lines.append(f"{emoji} {t['ticker']} {t['side'].upper()} @ {t['entry_price']}c | ${t['pnl']:+.2f}")
            await update.message.reply_text("\n".join(lines))
        except Exception as e:
            await update.message.reply_text(f"Error: {e}")

    async def _cmd_config(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._check_auth(update): return
        bot = self._trading_bot
        if not bot: return
        try:
            real_bal = await bot.get_current_bankroll()
            trade_size = float(real_bal) * float(bot.POSITION_PCT)
            capped = min(trade_size, float(bot.MAX_SPEND))
            await update.message.reply_text(
                f"CONFIG — G1-4 Evolved\n"
                f"Balance: ${real_bal} ({int(float(bot.POSITION_PCT)*100)}% = ${capped:.0f}/trade)\n\n"
                f"Entry: 55-82c\nTime: 0.5-15 min remaining\n"
                f"Distance: $25+ from target\nSafety ratio: > 0.3\n"
                f"Trend: 5-min BTC direction required\n"
                f"Max spend: $10,000/trade\n\n"
                f"Smart Exit (all 3 must be true):\n"
                f"  Up 10%+ from entry\n"
                f"  BTC within $50 of strike\n"
                f"  Momentum toward strike >$10/candle\n"
                f"Otherwise: hold to settlement")
        except Exception as e:
            await update.message.reply_text(f"Error: {e}")

    async def _cmd_pnl(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._check_auth(update): return
        bot = self._trading_bot
        if not bot: return
        try:
            real_bal = await bot.get_current_bankroll()
            trades = bot.trade_history
            total_wins_pnl = sum(t["pnl"] for t in trades if t.get("won"))
            total_losses_pnl = sum(t["pnl"] for t in trades if not t.get("won"))
            avg_win = total_wins_pnl / max(bot.wins, 1)
            avg_loss = total_losses_pnl / max(bot.losses, 1)
            wr = bot.wins / max(bot.wins + bot.losses, 1) * 100
            pf = abs(total_wins_pnl / min(total_losses_pnl, -0.01))
            await update.message.reply_text(
                f"P&L BREAKDOWN\nBalance: ${real_bal}\nBot P&L: ${float(bot.session_pnl):+.2f}\n"
                f"Record: {bot.wins}W/{bot.losses}L ({wr:.0f}%)\n\n"
                f"Total won: ${total_wins_pnl:+.2f}\nTotal lost: ${total_losses_pnl:+.2f}\n"
                f"Avg win: ${avg_win:+.2f}\nAvg loss: ${avg_loss:+.2f}\nProfit factor: {pf:.1f}x")
        except Exception as e:
            await update.message.reply_text(f"Error: {e}")

    async def _cmd_kill(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._check_auth(update): return
        bot = self._trading_bot
        if not bot: return
        try:
            if bot.risk:
                bot.risk.kill_switch_active = True
                bot.risk.kill_switch_reason = "Manual kill via Telegram"
            try:
                await bot.kalshi.batch_cancel_all()
            except Exception:
                pass
            await update.message.reply_text("Kill switch ACTIVATED. Use /resume confirm to restart.")
        except Exception as e:
            await update.message.reply_text(f"Error: {e}")

    async def _cmd_resume(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._check_auth(update): return
        bot = self._trading_bot
        if not bot: return
        try:
            if context.args and context.args[0] == "confirm":
                if bot.risk:
                    bot.risk.kill_switch_active = False
                    bot.risk.kill_switch_reason = ""
                    bot.risk.consecutive_losses = 0
                await update.message.reply_text("Resumed trading.")
            else:
                await update.message.reply_text("Type /resume confirm")
        except Exception as e:
            await update.message.reply_text(f"Error: {e}")

    async def _cmd_setsize(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._check_auth(update): return
        bot = self._trading_bot
        if not bot: return
        try:
            if not context.args:
                await update.message.reply_text("Usage: /setsize 20")
                return
            new_pct = int(context.args[0])
            if new_pct < 1 or new_pct > 50:
                await update.message.reply_text("Size must be 1-50%")
                return
            bot.POSITION_PCT = Decimal(str(new_pct)) / 100
            real_bal = await bot.get_current_bankroll()
            trade_size = float(real_bal) * float(bot.POSITION_PCT)
            await update.message.reply_text(f"Size set to {new_pct}% (${trade_size:.0f}/trade)")
        except Exception as e:
            await update.message.reply_text(f"Error: {e}")

    async def _cmd_setdrawdown(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._check_auth(update): return
        bot = self._trading_bot
        if not bot: return
        try:
            if not context.args:
                real_bal = await bot.get_current_bankroll()
                dd = float(bot.risk.daily_loss_percent) * 100
                limit = float(real_bal) * float(bot.risk.daily_loss_percent)
                await update.message.reply_text(
                    f"Current drawdown: {dd:.0f}%\nAt ${real_bal}: ${limit:.0f} max daily loss\n\nUsage: /setdrawdown 25")
                return
            pct = int(context.args[0])
            if pct < 5 or pct > 50:
                await update.message.reply_text("Must be 5-50%")
                return
            bot.risk.daily_loss_percent = Decimal(str(pct)) / 100
            bot.risk.max_drawdown_percent = Decimal(str(pct)) / 100
            real_bal = await bot.get_current_bankroll()
            limit = float(real_bal) * pct / 100
            await update.message.reply_text(f"Drawdown set to {pct}% (${limit:.0f} max daily loss at ${real_bal})")
        except Exception as e:
            await update.message.reply_text(f"Error: {e}")

    async def _cmd_health(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._check_auth(update): return
        bot = self._trading_bot
        if not bot: return
        try:
            pf = bot.price_feed
            cb_age = time.time() - pf.coinbase_last_update if pf.coinbase_last_update else 999
            kr_age = time.time() - pf.kraken_last_update if pf.kraken_last_update else 999
            cb_status = "ON" if cb_age < 10 else "OFF"
            kr_status = "ON" if kr_age < 10 else "OFF"
            price_age = pf.get_price_staleness()
            vol = pf.ewma_vol * float(pf.get_brti_proxy()) if pf.coinbase_price else 0
            pos_str = "None"
            if bot.current_position:
                p = bot.current_position
                held = int((datetime.now() - p.get("timestamp", datetime.now())).total_seconds())
                pos_str = f"{p['side'].upper()} {p['contracts']} {p['ticker']} ({held}s)"
            await update.message.reply_text(
                f"HEALTH\n"
                f"Coinbase WS: {cb_status} ({cb_age:.0f}s ago)\n"
                f"Kraken WS: {kr_status} ({kr_age:.0f}s ago)\n"
                f"Price age: {price_age:.1f}s\n"
                f"Vol: ${vol:.0f}/min\n"
                f"Position: {pos_str}\n"
                f"Session: {bot.wins}W/{bot.losses}L"
            )
        except Exception as e:
            await update.message.reply_text(f"Health error: {e}")

    async def _cmd_fixstats(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Manually correct wins, losses, P&L. Usage: /fixstats 17 3 134"""
        if not self._check_auth(update): return
        bot = self._trading_bot
        if not bot: return
        try:
            if not context.args or len(context.args) < 3:
                await update.message.reply_text("Usage: /fixstats <wins> <losses> <pnl>\nExample: /fixstats 17 3 134")
                return
            from decimal import Decimal
            new_wins = int(context.args[0])
            new_losses = int(context.args[1])
            new_pnl = Decimal(context.args[2])
            old = f"{bot.wins}W/{bot.losses}L ${float(bot.session_pnl):+.2f}"
            bot.wins = new_wins
            bot.losses = new_losses
            bot.session_pnl = new_pnl
            bot._last_known_wins = new_wins
            bot._last_known_losses = new_losses
            bot.save_stats()
            await update.message.reply_text(
                f"Stats corrected\nOld: {old}\nNew: {new_wins}W/{new_losses}L ${float(new_pnl):+.2f}")
        except Exception as e:
            await update.message.reply_text(f"Error: {e}")

    async def _cmd_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._check_auth(update): return
        await update.message.reply_text(
            "COMMANDS\n/status - overview\n/balance - real Kalshi balance\n"
            "/positions - current position\n/trades - last 10 trades\n"
            "/config - strategy + smart exit settings\n/pnl - P&L breakdown\n"
            "/health - connection health\n"
            "/kill - stop trading\n/resume confirm - resume\n"
            "/setsize 20 - change sizing %\n"
            "/setdrawdown 25 - change daily loss limit %\n"
            "/fixstats 17 3 134 - manually set W/L/PnL\n/help - this message")
