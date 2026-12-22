"""Serialize conditional checks and writes in the single-worker server."""

from functools import wraps
from threading import RLock

raw_store_lock = RLock()


def locked_raw_store(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        with raw_store_lock:
            return fn(*args, **kwargs)

    return wrapped
