"""Small Kalshi REST client shared by the public trading examples."""

import base64
import os
import time
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa

HOSTS = {
    False: "https://external-api.demo.kalshi.co",
    True: "https://external-api.kalshi.com",
}
PREFIX = "/trade-api/v2"
ORDERS = "/portfolio/events/orders"


class ExchangeError(RuntimeError):
    pass


class Kalshi:
    def __init__(self, http, *, live=False, authenticated=False):
        self.http = http
        self.host = HOSTS[live]
        self.key_id = None
        if authenticated:
            self.key_id = os.environ.get("KALSHI_API_KEY_ID")
            key_file = os.environ.get("KALSHI_PRIVATE_KEY_PATH")
            if not self.key_id or not key_file:
                raise ValueError("Set KALSHI_API_KEY_ID and KALSHI_PRIVATE_KEY_PATH.")
            self.key = serialization.load_pem_private_key(
                Path(key_file).expanduser().read_bytes(), password=None
            )
            if not isinstance(self.key, (ed25519.Ed25519PrivateKey, rsa.RSAPrivateKey)):
                raise ValueError("Use an Ed25519 or RSA Kalshi private key.")

    def _headers(self, method, path):
        if not self.key_id:
            raise ValueError("This operation requires credentials.")
        timestamp = str(time.time_ns() // 1_000_000)
        message = (timestamp + method + path).encode()
        if isinstance(self.key, ed25519.Ed25519PrivateKey):
            signature = self.key.sign(message)
        else:
            sha256 = hashes.SHA256()
            signature = self.key.sign(
                message, padding.PSS(mgf=padding.MGF1(sha256), salt_length=sha256.digest_size),
                sha256,
            )
        return {
            "KALSHI-ACCESS-KEY": self.key_id,
            "KALSHI-ACCESS-TIMESTAMP": timestamp,
            "KALSHI-ACCESS-SIGNATURE": base64.b64encode(signature).decode("ascii"),
        }

    def _request(self, method, path, *, signed=False, params=None, payload=None):
        path = PREFIX + path
        headers = self._headers(method, path) if signed else {}
        try:
            response = self.http.request(
                method, self.host + path, headers=headers, params=params, json=payload,
                follow_redirects=False,
            )
        except httpx.RequestError as exc:
            raise ExchangeError(f"Kalshi {method} request failed ({type(exc).__name__}).") from None
        if not response.is_success:
            raise ExchangeError(f"Kalshi {method} request returned HTTP {response.status_code}.")
        try:
            return response.json()
        except ValueError:
            raise ExchangeError("Kalshi returned an unreadable response.") from None

    def get_public(self, path, **params):
        return self._request("GET", path, params=params)

    def orderbook(self, ticker):
        return self.get_public(f"/markets/{quote(ticker, safe='')}/orderbook")["orderbook_fp"]

    def place_order(self, ticker, side, price, quantity, client_order_id, *, expires_at=None):
        if side not in ("bid", "ask") or not Decimal(0) < price < Decimal(1) or quantity <= 0:
            raise ValueError("Use a valid book side, price, and positive order quantity.")
        payload = {
            "ticker": ticker,
            "side": side,
            "price": f"{price:.4f}",
            "count": f"{quantity:.2f}",
            "client_order_id": client_order_id,
            "time_in_force": "immediate_or_cancel" if expires_at is None else "good_till_canceled",
            "self_trade_prevention_type": "taker_at_cross",
        }
        if expires_at is not None:
            payload.update(expiration_time=expires_at, post_only=True, cancel_order_on_pause=True)
        return self._request("POST", ORDERS, signed=True, payload=payload)

    def cancel_order(self, ticker, order_id):
        return self._request(
            "DELETE", f"{ORDERS}/{quote(order_id, safe='')}", signed=True,
            params={"market_ticker": ticker},
        )


def best_bid(book, outcome):
    return max(
        (Decimal(price) for price, quantity in book[f"{outcome}_dollars"] if Decimal(quantity) > 0),
        default=None,
    )
