"""One app-wide cap on simultaneous AI calls, so parallel parts and early packs can't flood the free tier."""

import functools
import threading

MAX_PARALLEL_AI_CALLS = 4
_slots = threading.BoundedSemaphore(MAX_PARALLEL_AI_CALLS)


def ai_slot():
    """Context manager: wait for a free slot, hold it for the call."""
    return _slots


def limited(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _slots:
            return fn(*args, **kwargs)
    return wrapper
