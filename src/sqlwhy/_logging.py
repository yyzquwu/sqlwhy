"""Limit parser diagnostics to callers that can safely handle raw SQL."""

import logging
from contextlib import contextmanager
from threading import local


class _Suppression(local):
    depth = 0


_suppression = _Suppression()


def _allow_sqlglot_log(record):
    return _suppression.depth == 0


# Logging iterates the live filter list. Removing a per-call filter can skip
# another caller's filter while SQLGlot is logging the original SQL.
logging.getLogger("sqlglot").addFilter(_allow_sqlglot_log)


@contextmanager
def suppress_sqlglot_logs():
    _suppression.depth += 1
    try:
        yield
    finally:
        _suppression.depth -= 1
