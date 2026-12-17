#!/usr/bin/env python3
"""Polymarket US markets WebSocket (read-only market data), standard library only.

Polymarket US publishes no REST trade tape, but its authenticated markets socket streams every trade
(SUBSCRIPTION_TYPE_TRADE). This is what lets the reverse direction (rest on Polymarket US, hedge on Kalshi) be
practised: a resting bid counts as filled when a taker sells into it, exactly like the Kalshi tape rule.

The socket is market data only: this module never sends orders.

    python3 scripts/pmus_ws.py SLUG [SLUG ...]      # print trades for 60 s (test)
"""
import base64
import json
import os
import socket
import ssl
import struct
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

HOST, PATH = "api.polymarket.us", "/v1/ws/markets"
MAX_SLUGS = 100  # per subscription (docs)


class MarketSocket:
    def __init__(self, timeout=30, host=HOST, path=PATH, headers=None):
        if headers is None:
            from pmus_readonly import auth_headers
            headers = auth_headers(path)
        raw = socket.create_connection((host, 443), timeout=timeout)
        self.s = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
        key = base64.b64encode(os.urandom(16)).decode()
        hdrs = {"Host": host, "Upgrade": "websocket", "Connection": "Upgrade", "Sec-WebSocket-Key": key,
                "Sec-WebSocket-Version": "13", **headers}
        self.s.sendall((f"GET {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in hdrs.items()) + "\r\n").encode())
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = self.s.recv(4096)
            if not chunk:
                raise ConnectionError("closed during handshake")
            resp += chunk
        head, self.buf = resp.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n")[0]:
            raise ConnectionError(head.decode(errors="replace")[:300])
        self.n = 0

    def _send(self, opcode, payload):
        n, mask = len(payload), os.urandom(4)
        hdr = bytes([0x80 | opcode])
        hdr += bytes([0x80 | n]) if n < 126 else (bytes([0x80 | 126]) + struct.pack(">H", n) if n < 65536
                                                  else bytes([0x80 | 127]) + struct.pack(">Q", n))
        self.s.sendall(hdr + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def send_json(self, obj):
        self._send(0x1, json.dumps(obj).encode())

    def _read(self, n):
        while len(self.buf) < n:
            chunk = self.s.recv(65536)
            if not chunk:
                raise ConnectionError("socket closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def recv(self):
        """Next text message as a dict (answers pings, joins fragments). Raises socket.timeout when idle."""
        parts = []
        while True:
            b1, b2 = self._read(2)
            op, n = b1 & 0x0F, b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            mask = self._read(4) if b2 & 0x80 else None
            data = self._read(n)
            if mask:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if op == 0x9:  # ping
                self._send(0xA, data)
                continue
            if op == 0x8:
                raise ConnectionError("server closed the socket")
            if op in (0x0, 0x1, 0x2):
                parts.append(data)
                if b1 & 0x80:
                    msg = json.loads(b"".join(parts))
                    if "heartbeat" in msg:
                        parts = []
                        continue
                    return msg

    def subscribe_trades(self, slugs):
        for i in range(0, len(slugs), MAX_SLUGS):
            self.n += 1
            self.send_json({"subscribe": {"requestId": f"trades-{self.n}", "subscriptionType": "SUBSCRIPTION_TYPE_TRADE",
                                          "marketSlugs": list(slugs[i:i + MAX_SLUGS])}})

    def close(self):
        try:
            self._send(0x8, b"")
            self.s.close()
        except OSError:
            pass


def parse_trade(msg):
    """-> dict(slug, px, qty, ts, taker_side, taker_intent) or None. px is the YES (long) price."""
    t = msg.get("trade")
    if not t:
        return None
    val = lambda a: float((a or {}).get("value", a) if isinstance(a, dict) else a)  # noqa: E731
    taker = t.get("taker") or {}
    return {"slug": t.get("marketSlug"), "px": val(t.get("price")), "qty": val(t.get("quantity")),
            "ts": t.get("tradeTime"), "taker_side": taker.get("side"), "taker_intent": taker.get("intent")}


if __name__ == "__main__":
    ws = MarketSocket()
    ws.subscribe_trades(sys.argv[1:])
    end = time.time() + 60
    ws.s.settimeout(5)
    while time.time() < end:
        try:
            m = ws.recv()
        except socket.timeout:
            continue
        print(json.dumps(m)[:400])
    ws.close()
