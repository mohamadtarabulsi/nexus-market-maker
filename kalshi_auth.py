"""Configure and sign Kalshi REST and WebSocket requests."""

import base64
import os
import time
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa


def use_demo():
    value = os.getenv("USE_DEMO", "false").strip().lower()
    if value in ("true", "1", "yes"):
        return True
    if value in ("false", "0", "no"):
        return False
    raise ValueError("Set USE_DEMO to true or false.")


def load_credentials():
    key_id = os.getenv("KALSHI_API_KEY_ID", "").strip()
    key_path = os.getenv("KALSHI_PRIVATE_KEY_PATH", "").strip()
    encoded = os.getenv("KALSHI_PRIVATE_KEY_B64", "")
    if not key_id or not (key_path or encoded):
        raise RuntimeError(
            "Set KALSHI_API_KEY_ID and either KALSHI_PRIVATE_KEY_PATH or KALSHI_PRIVATE_KEY_B64."
        )
    try:
        pem = Path(key_path).expanduser().read_bytes() if key_path else base64.b64decode(
            "".join(encoded.split()), validate=True
        )
        key = serialization.load_pem_private_key(pem, password=None)
    except (OSError, ValueError, TypeError) as exc:
        raise RuntimeError("Could not load the configured Kalshi private key.") from exc
    if not isinstance(key, (ed25519.Ed25519PrivateKey, rsa.RSAPrivateKey)):
        raise RuntimeError("Use a Kalshi Ed25519 or RSA key.")
    return key_id, key


def sign_headers(key_id, key, method, path):
    timestamp = str(time.time_ns() // 1_000_000)
    message = (timestamp + method.upper() + path.partition("?")[0]).encode()
    if isinstance(key, ed25519.Ed25519PrivateKey):
        signature = key.sign(message)
    else:
        digest = hashes.SHA256()
        signature = key.sign(message, padding.PSS(mgf=padding.MGF1(digest), salt_length=digest.digest_size), digest)
    return {
        "KALSHI-ACCESS-KEY": key_id,
        "KALSHI-ACCESS-TIMESTAMP": timestamp,
        "KALSHI-ACCESS-SIGNATURE": base64.b64encode(signature).decode("ascii"),
    }
