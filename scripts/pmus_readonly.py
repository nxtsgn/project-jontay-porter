#!/usr/bin/env python3
"""Read-only Polymarket US account client (practice mode).

Loads POLYMARKET_KEY_ID / POLYMARKET_SECRET_KEY from ~/.config/jontay/pmus.env
(or the environment). Only GET requests are allowed: this module cannot place,
change or cancel orders. Never prints the secret.

Usage: python3 scripts/pmus_readonly.py [balances|positions|orders|activities]
"""
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request

from cryptography.hazmat.primitives.asymmetric import ed25519

BASE = "https://api.polymarket.us"
ENV_FILE = os.path.expanduser("~/.config/jontay/pmus.env")
ENDPOINTS = {
    "balances": "/v1/account/balances",
    "positions": "/v1/portfolio/positions",
    "orders": "/v1/orders/open",
    "activities": "/v1/portfolio/activities",
}


def load_creds():
    vals = {}
    if os.path.exists(ENV_FILE):
        with open(ENV_FILE) as f:
            for line in f:
                if "=" in line:
                    k, v = line.strip().split("=", 1)
                    vals[k] = v
    kid = os.environ.get("POLYMARKET_KEY_ID") or vals.get("POLYMARKET_KEY_ID")
    sec = os.environ.get("POLYMARKET_SECRET_KEY") or vals.get("POLYMARKET_SECRET_KEY")
    if not kid or not sec:
        sys.exit(f"missing credentials (expected {ENV_FILE})")
    return kid.strip(), sec.strip()


def auth_headers(path):
    """Signed headers for a GET (or WebSocket handshake) on path: Ed25519 over timestamp + "GET" + path."""
    kid, sec = load_creds()
    key = ed25519.Ed25519PrivateKey.from_private_bytes(base64.b64decode(sec)[:32])
    ts = str(int(time.time() * 1000))
    sig = base64.b64encode(key.sign(f"{ts}GET{path}".encode())).decode()
    return {"X-PM-Access-Key": kid, "X-PM-Timestamp": ts, "X-PM-Signature": sig}


def get(path, query=""):
    """Signed GET. The signature covers timestamp + method + path (no query)."""
    req = urllib.request.Request(
        BASE + path + (("?" + query) if query else ""),
        method="GET",
        headers={**auth_headers(path), "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, {"error": e.read().decode(errors="replace")[:300]}


if __name__ == "__main__":
    what = sys.argv[1] if len(sys.argv) > 1 else "balances"
    status, body = get(ENDPOINTS[what], "limit=20" if what == "activities" else "")
    print("HTTP", status)
    print(json.dumps(body, indent=2)[:3000])
