# Nexus Market Maker

[![Tests](https://github.com/mohamadtarabulsi/nexus-market-maker/actions/workflows/tests.yml/badge.svg)](https://github.com/mohamadtarabulsi/nexus-market-maker/actions/workflows/tests.yml)

_Built April 2026. Published on GitHub in December 2026._

An automated maker bot for Kalshi's 15-minute Bitcoin contracts that posts post-only orders when BTC is far enough from the strike for the current volatility and time to expiry.

Nexus is a separate strategy built on the Kalshi client core it shares with [kxbtc-trading-bot](https://github.com/mohamadtarabulsi/kxbtc-trading-bot): request signing ([`kalshi_auth.py`](kalshi_auth.py)) is identical, and the REST client ([`kalshi_client.py`](kalshi_client.py)) differs only in its default order prefix and one extra lookup method in kxbtc.

## What it does

- **Watches the market:** streams BTC trades from Coinbase, Kraken, Bitstamp and Gemini and Kalshi's order book for the current contract, and scans every 250 ms.
- **Scales to volatility:** uses the larger of an EWMA of per-minute moves and the largest one-minute move over the last five minutes, and scales the required distance from the strike by it.
- **Times entries by expiry:** applies a different distance rule when 0 to 2, 2 to 4 or 4 to 6 minutes remain, and skips contracts with more than 6 minutes left. An early entry can fire when BTC is moving away from the strike fast enough, and a trend filter blocks entries when BTC has moved toward the strike.
- **Manages orders:** posts post-only orders, reposts stale orders faster as expiry nears, cancels instead of reposting if the trend turns, tracks fills over the WebSocket, and holds filled positions to settlement.
- **Limits risk:** pre-trade checks in [`risk.py`](risk.py) (kill switch, daily loss limit, drawdown from peak, consecutive losses, position size), a 30-minute pause after 5 losses in a row, open-position recovery from Kalshi after a restart, and order cleanup scoped to the runner's `KALSHI_ORDER_PREFIX`.
- **Reports:** optional Telegram alerts and controls, and trade statistics saved locally.

## Architecture

[`price_feed.py`](price_feed.py) tracks BTC across the four exchanges, loads one-minute candle history from Coinbase, and computes volatility measures. [`kalshi_ws.py`](kalshi_ws.py) keeps the order book for the current contract and reports fills and order updates. [`kalshi_client.py`](kalshi_client.py) signs REST requests, rate-limits reads and writes, places and cancels orders, and pauses new orders if one cannot be confirmed. [`maker_bot.py`](maker_bot.py) runs the scan loop, entry and repricing rules, checks `risk.py` before each order, and sends alerts and takes commands through Telegram. Trade statistics are saved locally in `maker_stats.json`.

```mermaid
flowchart LR
    EX["Coinbase, Kraken,<br/>Bitstamp, Gemini"] -->|BTC trades| PF["price_feed.py"]
    KWS["Kalshi WebSocket"] -->|order book, fills| WS["kalshi_ws.py"]
    PF --> MB["maker_bot.py<br/>scan loop"]
    WS --> MB
    MB -->|pre-trade checks| RK["risk.py"]
    MB -->|orders, balance, positions| KC["kalshi_client.py"]
    KC -->|signed REST| KAPI["Kalshi REST API"]
    MB <-->|alerts, commands| TG["Telegram"]
```

## Tech stack

- Python 3.11+ with asyncio
- aiohttp (REST calls), websockets (exchange and Kalshi streams), cryptography (Ed25519 or RSA-PSS request signing), numpy, python-telegram-bot, python-dotenv
- Kalshi Trade API v2 (REST and WebSocket), public BTC market data from Coinbase, Kraken, Bitstamp and Gemini, and the Telegram Bot API
- Sample systemd unit in [`deploy/`](deploy/maker-bot.service.example)
- pytest, pytest-asyncio and GitHub Actions

## Run it locally in paper mode

Use Python 3.11 or newer from the repository directory.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
```

There is no offline mode for the bot itself. Both paper options need a Kalshi API key and network access to Kalshi and the BTC exchanges. Create one in your regular [Kalshi account](https://kalshi.com/account/profile). Set `KALSHI_API_KEY_ID` and `KALSHI_PRIVATE_KEY_PATH` in your local `.env`. Both Ed25519 and RSA are supported. You can also use `KALSHI_PRIVATE_KEY_B64` in place of the PEM path.

**Dry run.** This reads your balance, positions and live markets, logs the orders it would post and simulates fills instead of submitting them:

```sh
python maker_bot.py --dry-run
```

**Kalshi demo exchange.** To trade with paper money on Kalshi's demo exchange, set `USE_DEMO=true` and supply a separate demo key. See [Kalshi demo setup](https://docs.kalshi.com/getting_started/demo_env).

**Live trading.** `KALSHI_ENABLE_LIVE_TRADING` gates the production exchange only. Set `KALSHI_ENABLE_LIVE_TRADING=true` before running `python maker_bot.py` to submit orders with real money.

Thresholds and sizing rules live in `maker_bot.py` and `risk.py`. Add `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` for alerts and controls, including `/status`, `/config`, `/health`, `/mode`, `/setsize`, and `/kill`. Use a distinct `KALSHI_ORDER_PREFIX` per runner so cleanup only cancels its orders. Use a dedicated account or subaccount to keep position recovery and sizing separate from other strategies. If Kalshi cannot confirm an order after a timeout or server error, the bot pauses new orders and sends a Telegram alert. Check open orders and positions on Kalshi, then restart the bot.

[Kalshi API key setup](https://docs.kalshi.com/getting_started/api_keys) · [Kalshi demo setup](https://docs.kalshi.com/getting_started/demo_env)

## Run the tests

```sh
python -m pip install -r requirements-dev.txt
python -m pytest -q
```

The test suite runs fully offline and needs no Kalshi account. It covers the Kalshi client's order error handling against a local stand-in for the Kalshi REST API, and the momentum helper the scan loop uses. The entry, volatility and repricing rules are written inline in the scan loop and are not yet covered by unit tests. [GitHub Actions](.github/workflows/tests.yml) runs the suite on every push and pull request.

## What I'd do next

- Move the shared Kalshi client into one package both bots install, instead of keeping two copies in sync.
- Replay recorded order-book data to backtest the repricing and expiry rules.
- Look up an unconfirmed order by its client order ID and resume automatically instead of waiting for a restart.

## License

MIT licensed. See [LICENSE](LICENSE).
