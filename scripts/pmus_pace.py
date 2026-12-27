"""One slow lane to Polymarket US for the practice programs on the server (on() is called by hedger.py only).

Polymarket US counts requests per address, and the live bot shares the server's address. On 2026-12-27 19:04 UTC the bot was refused
(HTTP 429) for several seconds and stopped itself while the practice hedger was reading up to 70 books every 5 seconds, 4 at a time.
Elsewhere (the collector on GitHub) nothing changes: pace() returns at once."""
import threading
import time

PACE_S, HOLD_S = 0.2, 10  # between two requests; and after a refusal, so the live bot gets through first
_lock, _on, _next = threading.Lock(), False, 0.0


def on():
    global _on
    _on = True


def pace(url):
    """Wait for this request's turn."""
    global _next
    if _on and "polymarket.us" in url:
        with _lock:
            time.sleep(max(0.0, _next - time.monotonic()))
            _next = max(_next, time.monotonic()) + PACE_S


def refused(url, e):
    """Call with any error of a request: after "too many requests" everybody waits."""
    global _next
    if _on and "polymarket.us" in url and getattr(e, "code", None) == 429:
        _next = max(_next, time.monotonic() + HOLD_S)
