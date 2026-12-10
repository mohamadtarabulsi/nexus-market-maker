"""Run a bounded two-sided Kalshi quote session with user-supplied prices."""

import argparse
import sys
import time
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, DecimalException
from uuid import uuid4

import httpx

from kalshi import ExchangeError, Kalshi, best_bid


def quote_prices(book, bid, ask):
    best_yes = best_bid(book, "yes")
    best_no = best_bid(book, "no")
    if best_no is not None:
        highest_bid = (100 * (1 - best_no)).to_integral_value(rounding=ROUND_CEILING) - 1
        bid = min(bid, highest_bid)
    if best_yes is not None:
        lowest_ask = (100 * best_yes).to_integral_value(rounding=ROUND_FLOOR) + 1
        ask = max(ask, lowest_ask)
    if not 1 <= bid < ask <= 99:
        raise ValueError("The market book leaves no valid resting two-sided quote.")
    return Decimal(bid) / 100, Decimal(ask) / 100


def quote_once(exchange, args, bid, ask):
    order_ids = []
    filled = False
    # Exchange-side expiry also covers interruptions before a response is received.
    expires_at = int(time.time()) + args.quote_seconds + 25
    try:
        for side, price in (("bid", bid), ("ask", ask)):
            client_id = str(uuid4())
            print(f"Submitting {side} with client order ID {client_id}; expiry {expires_at}.", flush=True)
            try:
                result = exchange.place_order(
                    args.ticker, side, price, args.contracts, client_id, expires_at=expires_at
                )
                order_id = result["order_id"]
                order_ids.append(order_id)
                if Decimal(result["remaining_count"]) == 0:
                    order_ids.pop()
                if Decimal(result["fill_count"]) > 0:
                    filled = True
                    break
            except (ExchangeError, KeyError, TypeError, DecimalException) as exc:
                raise ExchangeError(f"Check the status of quote {client_id} in Kalshi before restarting.") from exc
        if not filled:
            time.sleep(args.quote_seconds)
    finally:
        unresolved = []
        for order_id in order_ids:
            try:
                result = exchange.cancel_order(args.ticker, order_id)
                canceled = Decimal(result["reduced_by"])
                filled |= canceled < args.contracts
                print(f"Canceled {canceled} contracts on order {order_id}.", flush=True)
            except (ExchangeError, KeyError, TypeError, DecimalException):
                unresolved.append(order_id)
        if unresolved:
            raise ExchangeError(
                "Cancellation could not be confirmed. Check Kalshi before restarting. "
                + "Order IDs: " + ", ".join(unresolved)
            )
    return filled


def trade(exchange, args):
    for _ in range(args.cycles if args.execute else 1):
        bid, ask = quote_prices(exchange.orderbook(args.ticker), args.bid_cents, args.ask_cents)
        exposure = args.contracts * (bid + 1 - ask)
        print(f"{args.ticker}: YES bid ${bid:.2f}, YES ask ${ask:.2f}, {args.contracts} per side."
              f" Maximum gross premium ${exposure:.2f} before fees.", flush=True)
        if not args.execute:
            print("Preview only. Add --execute to quote on this market.")
            break
        if quote_once(exchange, args, bid, ask):
            print("A fill may have occurred. Review your position before restarting.")
            break


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ticker", required=True, help="A Kalshi event market ticker")
    parser.add_argument("--bid-cents", type=int, required=True, help="Highest YES bid")
    parser.add_argument("--ask-cents", type=int, required=True, help="Lowest YES ask")
    parser.add_argument("--contracts", type=int, required=True, help="Maximum contracts per side")
    parser.add_argument("--quote-seconds", type=int, default=15)
    parser.add_argument("--cycles", type=int, default=1, help="Maximum cycles before stopping")
    parser.add_argument("--execute", action="store_true", help="Place expiring post-only orders")
    parser.add_argument("--live", action="store_true", help="Use production instead of Kalshi Demo")
    args = parser.parse_args()
    if not 1 <= args.bid_cents < args.ask_cents <= 99:
        parser.error("Set bid and ask between 1 and 99 cents, with bid below ask.")
    if min(args.contracts, args.quote_seconds, args.cycles) < 1:
        parser.error("Contracts, quote seconds and cycles must be positive integers.")

    try:
        with httpx.Client(timeout=10) as http:
            exchange = Kalshi(http, live=args.live, authenticated=args.execute)
            print("Production" if args.live else "Kalshi Demo", flush=True)
            trade(exchange, args)
    except (ExchangeError, DecimalException, OSError, ValueError, KeyError, TypeError) as exc:
        print(f"Stopped: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
