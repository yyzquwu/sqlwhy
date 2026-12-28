import logging
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event

import duckdb
import pytest

from sqlwhy import trace_row
from sqlwhy._logging import suppress_sqlglot_logs
from sqlwhy.agent import run_checks

LOG = logging.getLogger("sqlglot")
DEMO = Path(__file__).resolve().parents[1] / "examples/audit/sqlwhy.toml"


def test_caller_exits_during_another_callers_filter_iteration(monkeypatch, caplog):
    filtering = Event()
    resume = Event()

    class PausingFilters(list):
        def __iter__(self):
            # Pause after fetching the first filter. Removing it here shifts
            # the next filter behind the live list iterator's cursor.
            filters = super().__iter__()
            first = next(filters)
            filtering.set()
            assert resume.wait(timeout=10)
            yield first
            yield from filters

    monkeypatch.setattr(LOG, "filters", PausingFilters(LOG.filters))

    def warn():
        with suppress_sqlglot_logs():
            LOG.warning("second caller SQL")

    with ThreadPoolExecutor(1) as pool:
        try:
            with suppress_sqlglot_logs():
                future = pool.submit(warn)
                assert filtering.wait(timeout=10)
        finally:
            resume.set()
        future.result()
    assert "second caller SQL" not in caplog.text


def test_concurrent_agent_calls(monkeypatch, caplog):
    both_active = Barrier(2, timeout=10)

    def run(*args):
        both_active.wait()
        LOG.warning("agent SQL")
        return {"checks": [], "failed_checks": 0}

    monkeypatch.setattr("sqlwhy.agent._run_checks", run)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(run_checks, [DEMO, DEMO]))
    assert all(result["failed_checks"] == 0 for result in results)
    assert "agent SQL" not in caplog.text


@pytest.mark.parametrize("error", [ValueError, SystemExit])
def test_nested_suppression_restores_library_logging(error, caplog):
    with pytest.raises(error), suppress_sqlglot_logs():
        with suppress_sqlglot_logs():
            LOG.warning("inner SQL")
        LOG.warning("outer SQL")
        raise error()
    assert "inner SQL" not in caplog.text and "outer SQL" not in caplog.text
    with duckdb.connect() as con, pytest.raises(ValueError):
        trace_row(con, "EXPLAIN SELECT id FROM t", "t.id", 1)
    assert "EXPLAIN SELECT id FROM t" in caplog.text
