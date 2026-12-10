# Nexus Market Maker

Post two-sided limit quotes on a Kalshi event market at prices and sizes you choose. Nexus moves quotes outward when needed to avoid crossing the book. Quotes are post-only and expire on the exchange. The bot attempts to cancel remaining orders between cycles and stops when it detects a fill or cannot confirm cancellation.

## Install

Use Python 3.11 or newer.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

## Preview and quote

Choose an open market in [Kalshi Demo](https://demo.kalshi.co/). Preview requires no credentials.

```sh
python maker.py --ticker YOUR_DEMO_TICKER --bid-cents 40 --ask-cents 60 --contracts 1
```

To quote on your own demo account, generate an API key and store its downloaded private key outside the repository.

```sh
export KALSHI_API_KEY_ID='your-demo-key-id'
export KALSHI_PRIVATE_KEY_PATH="$HOME/.config/kalshi/demo.pem"
python maker.py --ticker YOUR_DEMO_TICKER --bid-cents 40 --ask-cents 60 --contracts 1 \
  --quote-seconds 15 --cycles 3 --execute
```

Both prices are expressed on the YES book. The bid buys YES. The ask is equivalent to buying NO at one dollar minus the quoted YES ask. Quotes use whole cents. The example prices are illustrative.

For production, use your own production credentials and a production ticker, then include both `--live` and `--execute`. The displayed maximum gross premium covers both orders in one cycle before fees and excludes positions and orders from other runs. An interruption or unconfirmed API response can leave an order active until the exchange-side expiration printed at entry. Check the orders and positions in Kalshi before restarting an interrupted run.

## Offline simulation

Run `python paper_maker.py` to replay a fictional resting order, partial fills, and cancellation without an account.

[Kalshi API keys](https://docs.kalshi.com/getting_started/api_keys) · [Order API](https://docs.kalshi.com/api-reference/orders/create-order-v2) · [Cancel API](https://docs.kalshi.com/api-reference/orders/cancel-order-v2)

MIT licensed.
