"""Count-only diagnostics for an operator-selected project. Only names and limit are agent inputs."""

import json

import duckdb

from ._logging import suppress_sqlglot_logs
from .files import load_sql
from .project import _CheckFailure, _load_project, _run_checks
from .query import UnsupportedSQLShape, _PlusMacroError

MAX_CHECKS = 32
MAX_NAME = 128
MAX_LIMIT = 5
MAX_STAGES = 8

_AUDIT = ("expected_rows", "source_rows", "source_keys", "report_rows", "violation_count")
_DIFF = ("before_rows", "after_rows", "added_keys", "removed_keys", "increased_keys",
         "decreased_keys", "modified_keys", "changed_keys")

_DIFF_HINT = " Ask the owner for a saved-output diff."
_SHAPE_HINTS = {
    "distinct": "Cannot trace DISTINCT." + _DIFF_HINT,
    "group_by": "Ask the owner for a separate query before GROUP BY. Check its rows only, not totals.",
    "window_function": "Ask the owner for a separate query before window functions. Check its rows only, not ranks.",
    "limit": "Ask the owner for a separate query before LIMIT/OFFSET. Check its rows only, not top-N membership.",
    "subquery": "Ask the owner to check the subquery separately.",
    "invalid_key": "Ask the owner for one existing source key column. Composite keys are unsupported.",
    "set_operation": "Ask the owner to check each set operation input separately.",
    "multiple_joins": "Ask the owner to check one join per step.",
    "join_type": "Only inner and left joins are traceable." + _DIFF_HINT,
    "join_condition": "Joins require column equalities." + _DIFF_HINT,
    "aggregate": "Ask the owner to check input rows separately from aggregates.",
    "expression": "Cannot trace this expression." + _DIFF_HINT,
    "key_projection": "Ask the owner to project the source key directly through every step.",
    "cte": "Ask the owner to check each CTE separately.",
    "source": "Ask the owner for a table or view as the source.",
    "other": "Cannot trace this query shape." + _DIFF_HINT,
}


class CheckError(ValueError):
    """Run next_call if present. Use retry for the failed check after correction."""

    def __init__(self, message, name, limit, *, reason=None, remaining=None):
        self.reason = reason
        self.retry = {"names": [name], "limit": limit}
        self.next_call = {"names": remaining, "limit": limit} if remaining else None
        if reason:
            action = "Fix before retry." if remaining else "Stop. Fix the report first."
            self.hint = f"{_SHAPE_HINTS[reason]} {action}"
            super().__init__(f"{message} {self.hint} After correction: {json.dumps(self.retry)}")
        else:
            super().__init__(f"{message} Retry with {json.dumps(self.retry)}")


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
    return dict(schema_version=1, checks=[
        dict(name=name, type=kind, expected_rows=args["expected_rows"]) if kind == "audit"
        else dict(name=name, type=kind, compare_values="value" in args)
        for name, kind, args in checks
    ])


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
    return dict(name=name, type=kind, passed=row["passed"], result=counts)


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
    if isinstance(err, UnsupportedSQLShape):
        message = "Unsupported audit query shape."
        if isinstance(err, _PlusMacroError):
            message = "Unsupported audit query shape. " + _PlusMacroError.message
        reason = err.reason if type(err.reason) is str and err.reason in _SHAPE_HINTS else "other"
    else:
        message = "Cannot execute checks. Verify configured sources, queries and columns."
        reason = None
    if isinstance(failure, _CheckFailure) and _check_specific(err):
        remaining = [name for name, _, _ in checks if name != failure.name] if reason else None
        return CheckError(message, failure.name, limit, reason=reason, remaining=remaining)
    return ValueError(message)


def _execute(checks, connect, limit):
    for name, kind, args in checks:
        if kind == "audit":
            try:
                if not isinstance(args["key"], str) or not args["key"].strip():
                    raise UnsupportedSQLShape("Expected a single audit key.", reason="invalid_key")
                args["sql"] = load_sql(args["sql"])
                args["_agent"] = True
            except (OSError, ValueError) as err:
                raise _CheckFailure(name, err) from err
    report = _run_checks(checks, connect, limit)
    return dict(schema_version=1, failed_checks=report["failed_checks"],
                checks=[_summary(row) for row in report["checks"]])
