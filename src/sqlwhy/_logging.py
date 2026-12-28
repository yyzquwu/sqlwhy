"""Limit parser diagnostics to callers that can safely handle raw SQL."""

import logging
from contextlib import contextmanager
from threading import get_ident


@contextmanager
def suppress_sqlglot_logs():
    # SQLGlot can log the original SQL before rejecting it. Leave unrelated callers' logs alone.
    log, caller = logging.getLogger("sqlglot"), get_ident()

    def other_thread(record):
        return get_ident() != caller

    log.addFilter(other_thread)
    try:
        yield
    finally:
        log.removeFilter(other_thread)
