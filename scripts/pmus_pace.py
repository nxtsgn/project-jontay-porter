"""One slow lane to Polymarket US for the practice programs on the server (on() is called by hedger.py only).

The live bot runs at the same address. On 2026-12-27 19:04 UTC Polymarket US refused it (HTTP 429) for several seconds and it stopped
itself, while the practice hedger was reading dozens of books every 5 seconds, 4 at a time. That it counts both together is likely,
not proven. Elsewhere (the collector on GitHub) nothing changes: pace() returns at once."""
import threading
import time

PACE_S, HOLD_S = 0.2, 10  # between two requests; and after a refusal, so the live bot gets through first
_lock, _on, _next, _hold_until = threading.Lock(), False, 0.0, 0.0


def on():
    global _on
    with _lock:
        _on = True


def pace(url, skip_if_holding=False):
    """Wait for this request's turn. Returns False if skip_if_holding and a 429 hold is active."""
    global _next
    if "polymarket.us" not in url:
        return True
    while True:
        with _lock:
            if not _on:
                return True
            now = time.monotonic()
            if skip_if_holding and now < _hold_until:
                return False
            wait = max(_next, _hold_until) - now
            if wait <= 0:
                # Space actual dispatches even if several sleepers wake late together.
                _next = now + PACE_S
                return True
        time.sleep(wait)


def holding():
    """Refused a moment ago: skip what can be skipped."""
    with _lock:
        return _on and time.monotonic() < _hold_until


def refused(url, e):
    """Call with any error of a request: after "too many requests" everybody waits."""
    global _next, _hold_until
    if "polymarket.us" in url and getattr(e, "code", None) == 429:
        with _lock:
            if _on:
                until = time.monotonic() + HOLD_S
                _hold_until = max(_hold_until, until)
                _next = max(_next, until)
