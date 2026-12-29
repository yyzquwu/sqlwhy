"""Run a versioned TOML suite on one read-only DuckDB snapshot."""
import tomllib
from contextlib import contextmanager
from functools import partial
from pathlib import Path

import duckdb

from .audit import audit_rows
from .diff import diff_rows
from .engine import _parts
from .files import TABLE_NAME, load_sql, open_db, open_tables
from .query import UnsupportedSQLShape, _with_context

_INPUT_ERRORS = {"no_group", "missing_condition", "using", "using_syntax", "invalid_sql"}


@contextmanager
def _report_errors(con, sql):
    try:
        yield
    except UnsupportedSQLShape as err:
        if err.reason == "invalid_key" or err._hint in _INPUT_ERRORS:
            raise
        # Bind a single SELECT without running the report. Keep the original reason code.
        try:
            statements = con.extract_statements(sql)
            if len(statements) == 1 and statements[0].type == duckdb.StatementType.SELECT:
                con.sql(statements[0])
        except duckdb.Error as invalid:
            raise UnsupportedSQLShape(str(invalid), reason=err.reason, _hint="invalid_sql") from invalid
        # The CLI already offers diff first for diagnostics without their own advice.
        if (err._hint in {"diff", "where_alias", "cte_table", "alias", "qualify", "qualify_group"}
                or err.reason == "key_projection"):
            raise _with_context(err, f"Compare saved outputs with diff without rewriting the report. {err}") from err
        raise


class _CheckFailure(Exception):
    """Keep the configured name separate from the underlying diagnostic."""

    def __init__(self, name, error):
        self.name = name
        self.error = error


def _fields(data, required, optional=()):
    if not isinstance(data, dict):
        raise ValueError("Expected a TOML table.")
    missing = sorted(set(required) - data.keys())
    extra = sorted(data.keys() - set(required) - set(optional))
    if missing:
        raise ValueError("Missing field(s): " + ", ".join(missing))
    if extra:
        raise ValueError("Unknown field(s): " + ", ".join(extra))


def _text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a nonempty string.")
    return value


def _field(value, name):
    if name in ("key", "after_key") and isinstance(value, list):
        _parts(value)
        return value
    return _text(value, name)


def _load_checks(items, root, read_sql):
    if not isinstance(items, list) or not items:
        raise ValueError("Define at least one [[checks]] table.")
    checks, names = [], set()
    for index, row in enumerate(items, 1):
        label = f"Check {index}"
        try:
            if not isinstance(row, dict):
                raise ValueError("Expected a [[checks]] table.")
            name = _text(row.get("name"), "name")
            label = f"Check {name!r}"
            if name in names:
                raise ValueError("Duplicate check name.")
            names.add(name)
            kind = row.get("type")
            common = ("name", "type", "key")
            if kind == "audit":
                # The agent defers key validation to the selected check, like SQL loading.
                if not read_sql:
                    row = {"key": None, **row}
                _fields(row, (*common, "sql", "expect_rows"), ("before_group_by",))
                before_group_by = row.get("before_group_by", False)
                if type(before_group_by) is not bool:
                    raise ValueError("before_group_by must be a boolean.")
                n = row["expect_rows"]
                if type(n) is not int or n < 0:
                    raise ValueError("expect_rows must be a nonnegative integer.")
                file = root / _text(row["sql"], "sql")
                sql = load_sql(file) if read_sql else file
                key = _field(row["key"], "key") if read_sql else row["key"]
                args = dict(sql=sql, key=key, expected_rows=n, before_group_by=before_group_by)
            elif kind == "diff":
                _fields(row, (*common, "before", "after"), ("after_key", "value"))
                args = {k: _field(v, k) for k, v in row.items() if k not in ("name", "type")}
            else:
                raise ValueError("type must be 'audit' or 'diff'.")
            checks.append((name, kind, args))
        except (ValueError, OSError) as err:
            raise ValueError(f"{label}: {err}") from err
    return checks


def _load_project(path, *, read_sql=True):
    path = Path(path)
    root = path.parent
    config = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    _fields(config, ("version", "checks"), ("database", "tables"))
    if type(config["version"]) is not int or config["version"] != 1:
        raise ValueError("Expected project version = 1.")
    if ("database" in config) == ("tables" in config):
        raise ValueError("Choose one database file or one [tables] section.")
    checks = _load_checks(config["checks"], root, read_sql)
    if "database" in config:
        connect = partial(open_db, root / _text(config["database"], "database"))
    else:
        tables = config["tables"]
        if not isinstance(tables, dict) or not tables:
            raise ValueError("[tables] must map table names to local CSV or Parquet files.")
        if any(not TABLE_NAME.fullmatch(k) for k in tables):
            raise ValueError("[tables] names must be simple SQL identifiers.")
        connect = partial(open_tables, [f"{k}={root / _text(v, k)}" for k, v in tables.items()])
    return checks, connect


def _run_checks(checks, connect, limit):
    records = []
    with connect() as con:
        con.execute("BEGIN TRANSACTION READ ONLY")
        for name, kind, args in checks:
            try:
                if kind == "audit":
                    with _report_errors(con, args["sql"]):
                        result = audit_rows(con, **args, limit=limit)
                    fails = result["violation_count"]
                else:
                    result = diff_rows(con, **args, limit=limit)
                    fails = result["changed_keys"]
            except (ValueError, duckdb.Error) as err:
                raise _CheckFailure(name, err) from err
            record = dict(name=name, type=kind)
            if "scope" in result:
                record["scope"] = result.pop("scope")
            records.append(dict(record, passed=fails == 0, result=result))
        con.commit()
    return dict(schema_version=1, failed_checks=sum(not r["passed"] for r in records), checks=records)


def check_project(path, *, limit=5) -> dict:
    """Execute all checks. Return complete results or raise on configuration/execution errors."""
    if type(limit) is not int or limit < 0:
        raise ValueError("limit must be a nonnegative integer.")
    try:
        return _run_checks(*_load_project(path), limit)
    except _CheckFailure as failure:
        err = failure.error
        raise _with_context(err, f"Check {failure.name!r}: {err}") from err
