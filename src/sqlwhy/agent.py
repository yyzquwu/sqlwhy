"""Count-only diagnostics for an operator-selected project. Only names and limit are agent inputs."""

import json

import duckdb

from ._logging import suppress_sqlglot_logs
from .audit import GROUP_SCOPE, _ExampleFailure
from .diff import _diff_scope
from .engine import _key_columns, _parts
from .files import load_sql
from .project import _CheckFailure, _load_project, _run_checks
from .query import UnsupportedSQLShape, _PlusMacroError

MAX_CHECKS = 32
MAX_NAME = 128
MAX_LIMIT = 5
MAX_STAGES = 8

_AUDIT = ("expected_rows", "source_rows", "source_keys", "report_rows", "input_rows", "violation_count")
_DIFF = ("before_rows", "after_rows", "added_keys", "removed_keys", "increased_keys",
         "decreased_keys", "modified_keys", "changed_keys")

_DIFF_HINT = "Ask the owner for a saved-output diff without rewriting the report."
_DIFF_GUIDE = ('Include the full group key in both outputs (TOML array for multiple columns). '
               'Nothing besides the key? Compare keys only. Otherwise set value = "MEASURE" '
               'for each relevant column, one check each. A key-only diff misses changed totals.')
_DETAIL_HINTS = {
    "qualify": "Cannot trace QUALIFY.",
    "where_alias": "A name in WHERE matches a SELECT alias.",
    "no_group": "Input audits require GROUP BY.",
    "group_inputs": "Input audits require a plain final GROUP BY.",
    "limit": "Cannot trace LIMIT/OFFSET.",
    "subquery": "Cannot trace this subquery.",
    "using_syntax": "USING requires parenthesized column names.",
    "using": "Cannot bind the USING names or comparison types.",
    "join_type": "Only inner and left joins are traceable.",
    "missing_condition": "JOIN needs ON or USING.",
    "right": "Cannot trace RIGHT JOIN.",
    "natural": "Cannot trace NATURAL JOIN.",
    "cte_table": "A source name conflicts with a CTE name.",
    "import_join": "Cannot trace multiple joins at the import step.",
    "alias": "A table alias hides another CTE name.",
    "mixed": "Cannot trace mixed ON and USING joins.",
    "plus": _PlusMacroError.message,
}
_SHAPE_HINTS = {
    "distinct": "Cannot trace DISTINCT.",
    "group_by": "Cannot trace GROUP BY.",
    "window_function": "Cannot trace window functions.",
    "invalid_key": "Invalid source key.",
    "set_operation": "Cannot trace set operations.",
    "multiple_joins": "One ON join per SELECT is supported.",
    "join_type": _DETAIL_HINTS["join_type"],
    "join_condition": "Cannot trace this join condition.",
    "aggregate": "Cannot trace these aggregates.",
    "expression": "Cannot trace this expression.",
    "key_projection": "Cannot track the projected source key.",
    "cte": "Cannot trace this CTE structure.",
    "source": "Cannot trace this source.",
    "other": "Cannot trace this query shape.",
}


class CheckError(ValueError):
    """Run next_call if present. Follow the hint when retrying the failed check."""

    def __init__(self, message, name, limit, *, reason=None, hint=None, remaining=None):
        self.reason = reason
        self.retry = {"names": [name], "limit": limit}
        self.next_call = {"names": remaining, "limit": limit} if remaining else None
        if reason == "example_trace":
            self.retry["limit"] = 0
            self.hint = f"{_DIFF_HINT} {message} Retry with limit: 0 for totals without changing the check."
            if remaining:
                self.hint += " Run next for all other checks."
            super().__init__(f"{self.hint} Retry: {json.dumps(self.retry)}")
        elif reason:
            action = "Next includes earlier checks." if remaining else "Stop."
            self.hint = f"{hint} No results. {action}"
            super().__init__(f"{message} {self.hint} After correction: {json.dumps(self.retry)}")
        else:
            super().__init__(f"{message} No results. Stop. Retry only after correction: {json.dumps(self.retry)}")


def _check_specific(err):
    # Query validation can wrap a DuckDB error in one or more ValueErrors.
    while isinstance(err, ValueError) and isinstance(err.__cause__, (ValueError, duckdb.Error)):
        err = err.__cause__
    return isinstance(err, (ValueError, FileNotFoundError, IsADirectoryError, NotADirectoryError,
                            PermissionError, duckdb.PermissionException, duckdb.ProgrammingError,
                            duckdb.DataError, duckdb.NotSupportedError))


def _suite(project):
    try:
        checks, connect = _load_project(project, read_sql=False)
    except (OSError, TypeError, ValueError):
        checks = None
    if checks is None:
        raise ValueError("Cannot load the configured project. Check its TOML and file access.")
    if len(checks) > MAX_CHECKS or any(len(name) > MAX_NAME for name, _, _ in checks):
        raise ValueError(f"Configure at most {MAX_CHECKS} checks with names up to {MAX_NAME} characters.")
    return checks, connect


def list_checks(project) -> dict:
    """List configured expectations without reading SQL or opening data sources."""
    checks, _ = _suite(project)
    catalog = []
    for name, kind, args in checks:
        entry = dict(name=name, type=kind)
        if kind == "audit":
            if args["before_group_by"]:
                entry["scope"] = GROUP_SCOPE
            entry["expected_rows"] = args["expected_rows"]
        else:
            entry["compare_values"] = "value" in args
        catalog.append(entry)
    return dict(schema_version=1, checks=catalog)


def _trace(example):
    # Index 0 is the source. Keep unmatched joins even when fanout masks the loss.
    stages = example["stages"]
    changes, count = [], 0
    for i, s in enumerate(stages):
        if not i or (s["before"] == s["after"] and not s.get("unmatched_source_rows")):
            continue
        count += 1
        if count > MAX_STAGES:
            continue
        change = dict(index=i, stage=s["stage"], before=s["before"], after=s["after"])
        if s["stage"] == "join":
            change.update(join_kind=s["join_kind"], matched_pairs=s["matched_pairs"],
                          unmatched_source_rows=s["unmatched_source_rows"])
        else:
            truth = s["truth_counts"]
            if "UNCLASSIFIED" in truth:
                change["unclassified_rows"] = truth["UNCLASSIFIED"]
            else:
                change.update(false_rows=truth["FALSE"], unknown_rows=truth["UNKNOWN"])
        changes.append(change)
    return dict(source_rows=stages[0]["after"], output_rows=example["output_rows"],
                change_count=count, changes=changes)


def _diff(example):
    b, a = example["before_rows"], example["after_rows"]
    if not a or not b:
        change = "added" if a else "removed"
    else:
        change = "modified" if a == b else "increased" if a > b else "decreased"
    return dict(change=change, before_rows=b, after_rows=a)


def _summary(row):
    name, kind, result = row["name"], row["type"], row["result"]
    audit = kind == "audit"
    counts = {k: result[k] for k in (_AUDIT if audit else _DIFF) if k in result}
    counts["examples"] = list(map(_trace if audit else _diff, result["examples"]))
    label = row.get("scope") if audit else _diff_scope(result)
    scope = {"scope": label} if label else {}
    return dict(name=name, type=kind, **scope, passed=row["passed"], result=counts)


@suppress_sqlglot_logs()
def run_checks(project, names=None, *, limit=3) -> dict:
    """Run all or a nonempty exact selection in project order on one read-only snapshot."""
    if type(limit) is not int or not 0 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be an integer from 0 to {MAX_LIMIT}.")
    checks, connect = _suite(project)
    if names is not None:
        if (not isinstance(names, list) or not 1 <= len(names) <= MAX_CHECKS
                or any(not isinstance(n, str) or len(n) > MAX_NAME or not n.strip() for n in names)):
            raise ValueError(f"Use 1 to {MAX_CHECKS} distinct names from list_checks or omit names for all.")
        selected = set(names)
        if len(selected) != len(names):
            raise ValueError("Use distinct names from list_checks.")
        checks = [c for c in checks if c[0] in selected]
        if len(checks) != len(selected):
            raise ValueError("Unknown check name. Use exact names from list_checks.")

    try:
        return _execute(checks, connect, limit)
    except Exception as failure:
        error = _execution_error(failure, limit, checks)
    # Keep the private exception and loaded SQL out of the public traceback.
    del checks, connect
    raise error


def _execution_error(failure, limit, checks):
    err = failure.error if isinstance(failure, _CheckFailure) else failure
    if isinstance(failure, _CheckFailure) and isinstance(err, _ExampleFailure) and _check_specific(err):
        remaining = [name for name, _, _ in checks if name != failure.name]
        return CheckError("Totals succeeded but examples failed.", failure.name, limit,
                          reason="example_trace", remaining=remaining)
    if isinstance(err, UnsupportedSQLShape):
        message = "Unsupported audit query shape."
        reason = err.reason if type(err.reason) is str and err.reason in _SHAPE_HINTS else "other"
        detail = "plus" if isinstance(err, _PlusMacroError) else err._hint
        diagnostic = _DETAIL_HINTS.get(detail, _SHAPE_HINTS[reason])
        hint = f"{_DIFF_HINT} {diagnostic} {_DIFF_GUIDE}"
    else:
        hint = None
        message = "Cannot execute checks. Verify configured sources, queries and columns."
        reason = None
    if isinstance(failure, _CheckFailure) and _check_specific(err):
        if reason is None and any(name == failure.name and kind == "audit" for name, kind, _ in checks):
            message = f"{_DIFF_HINT} {message}"
        remaining = [name for name, _, _ in checks if name != failure.name] if reason else None
        return CheckError(message, failure.name, limit, reason=reason, hint=hint, remaining=remaining)
    return ValueError(message)


def _agent_key(plan, key, source_names):
    try:
        return _key_columns(plan, key, source_names)
    except ValueError as err:
        raise UnsupportedSQLShape("Expected source key columns.", reason="invalid_key") from err


def _validate_key(key):
    try:
        parts = _parts(key)
    except ValueError as err:
        raise UnsupportedSQLShape("Expected source key columns.", reason="invalid_key") from err
    if not all(part.strip() for part in parts):
        raise UnsupportedSQLShape("Expected source key columns.", reason="invalid_key")


def _execute(checks, connect, limit):
    for name, kind, args in checks:
        if kind == "audit":
            try:
                _validate_key(args["key"])
                args["sql"] = load_sql(args["sql"])
                args["_sample_inputs"] = False
                args["_key_resolver"] = _agent_key
            except (OSError, ValueError) as err:
                raise _CheckFailure(name, err) from err
    report = _run_checks(checks, connect, limit)
    return dict(schema_version=1, failed_checks=report["failed_checks"],
                checks=[_summary(row) for row in report["checks"]])
