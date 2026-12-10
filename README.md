# Nexus Market Maker

Nexus runs an automated maker strategy on Kalshi's 15-minute Bitcoin contracts. It uses a multi-exchange BTC price feed, hybrid volatility scaling, expiry tiers, and trend filters to select an outcome and place post-only orders. The bot monitors fills and market movement, reprices resting orders, supports its taker fallback, and tracks positions through settlement.

## Install and connect

Use Python 3.11 or newer from the repository directory.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
```

Create an API key in your regular [Kalshi account](https://kalshi.com/account/profile). Set `KALSHI_API_KEY_ID` and `KALSHI_PRIVATE_KEY_PATH` in your local `.env`. Both Ed25519 and RSA are supported. You can also use `KALSHI_PRIVATE_KEY_B64` in place of the PEM path.

```sh
python maker_bot.py --dry-run
python maker_bot.py
```

Start in dry-run to check data and simulated fills. Set `KALSHI_ENABLE_LIVE_TRADING=true` before running the second command to submit orders with real money. To use the optional demo environment, set `USE_DEMO=true` and supply a separate demo key.

The original thresholds and sizing rules live in `maker_bot.py` and `risk.py`. Add `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` for alerts and controls, including `/status`, `/config`, `/health`, `/mode`, `/setsize`, and `/kill`. Use a distinct `KALSHI_ORDER_PREFIX` per runner so cleanup only cancels its orders. Use a dedicated account or subaccount to keep position recovery and sizing separate from other strategies. If Kalshi cannot confirm an order after a timeout or server error, the bot pauses new orders and sends a Telegram alert. Check open orders and positions on Kalshi, then restart the bot.

`price_feed.py` tracks BTC across Coinbase, Kraken, Bitstamp, and Gemini. The REST and WebSocket clients handle exchange data and execution. Trade statistics and operator state are generated locally. A sample systemd unit is in `deploy/`.

[Kalshi API key setup](https://docs.kalshi.com/getting_started/api_keys) · [Kalshi demo setup](https://docs.kalshi.com/getting_started/demo_env)

MIT licensed.
