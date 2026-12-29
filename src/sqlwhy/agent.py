"""Count-only diagnostics for an operator-selected project. Only names and limit are agent inputs."""

import json

import duckdb

from ._logging import suppress_sqlglot_logs
from .audit import GROUP_SCOPE, _ExampleFailure
from .diff import _diff_scope
from .engine import _key_columns, _parts
from .files import load_sql
from .project import _CheckFailure, _load_project, _run_checks
from .query import UnsupportedSQLShape, _KEEP_COLUMNS, _PlusMacroError, parse_query

MAX_CHECKS = 32
MAX_NAME = 128
MAX_LIMIT = 5
MAX_STAGES = 8

_AUDIT = ("expected_rows", "source_rows", "source_keys", "report_rows", "input_rows", "violation_count")
_DIFF = ("before_rows", "after_rows", "added_keys", "removed_keys", "increased_keys",
         "decreased_keys", "modified_keys", "changed_keys")

_DIFF_HINT = "Ask the owner for {diff}."
_WINDOW_HINT = "Ask the owner for a separate query before window functions. Check its rows only, not ranks."
_DIFF_ACTION = ('a saved-output diff. Include the full group key in both outputs (TOML array for multiple columns). '
                'Nothing besides the key? Compare keys only. In value = "MEASURE", '
                'replace MEASURE with each relevant total or column, one check each. '
                'A key-only diff counts rows per key and misses changed totals')
_DETAIL_HINTS = {
    "coalesce_macro": "A COALESCE macro exists in a connected catalog. " + _DIFF_HINT,
    "qualify": "QUALIFY refused. " + _WINDOW_HINT,
    "where_alias": ("Column and alias? Ask the owner to qualify the column in WHERE. "
                    "Alias only? Expand down to source columns."),
    "no_group": "No GROUP BY. Ask the owner to omit before_group_by for this report.",
    "group_inputs": "Ask the owner for a separate input query without before_group_by. Rows only, not totals.",
    "eligible_group": "Ask the owner to set before_group_by = true with an existing source key. Input rows only, not totals.",
    "limit": "Cannot trace LIMIT/OFFSET. " + _DIFF_HINT,
    "subquery": "Cannot trace this subquery. " + _DIFF_HINT,
    "using_syntax": "Ask the owner for parenthesized column names, for example USING (k).",
    "using": "Ask the owner to check that each USING name exists unambiguously on both sides with comparable types.",
    "join_type": "Only inner and left joins are traceable. " + _DIFF_HINT,
    "missing_condition": "Ask the owner for a JOIN with ON or USING.",
    "right": "Cannot trace RIGHT JOIN. Only inner and left joins are traceable. " + _DIFF_HINT,
    "natural": "Cannot trace NATURAL JOIN. " + _DIFF_HINT,
    "cte_table": "Ask the owner for a schema-qualified table name when a physical table shares a CTE name.",
    "import_join": "Ask the owner to join the two imports once and to move other joins to later CTEs.",
    "alias": "Ask the owner to choose table aliases that do not hide other CTE names.",
    "mixed": "Ask the owner for one join per CTE with unique names for shared columns.",
    "plus": _PlusMacroError.message + " " + _DIFF_HINT,
}
_SHAPE_HINTS = {
    "distinct": "Cannot trace DISTINCT. " + _DIFF_HINT,
    "group_by": "Ask the owner for a separate query before GROUP BY. Check its rows only, not totals.",
    "window_function": _WINDOW_HINT,
    "invalid_key": "Ask the owner for distinct existing key columns on the leftmost source table.",
    "set_operation": _DIFF_HINT,
    "multiple_joins": "One ON join per SELECT is supported. No SQL edits needed for diff. " + _DIFF_HINT,
    "join_type": _DETAIL_HINTS["join_type"],
    "join_condition": "Joins require ON column equalities or USING with shared names. " + _DIFF_HINT,
    "aggregate": "Ask the owner to check input rows separately from aggregates.",
    "expression": "Cannot trace this expression. " + _DIFF_HINT,
    "key_projection": "Ask the owner for a direct, unchanged source key with a unique output name at each step.",
    "cte": "Cannot trace this CTE structure. " + _DIFF_HINT,
    "source": "Ask the owner for a plain table or view without a column alias list.",
    "other": "Cannot trace this query shape. " + _DIFF_HINT,
}
_INPUT_HINTS = {
    "cte": "Input audits require a single SELECT without WITH. For ungrouped reports omit before_group_by.",
    "qualify": ("QUALIFY refused. Ask the owner for a query before window functions without before_group_by. "
                "Rows only, not ranks."),
    "window_function": "Ask the owner for a query before GROUP BY without before_group_by. Input rows only, not window ranks.",
    "aggregate": "Ask the owner for a separate input query without before_group_by to check rows before aggregates.",
    "mixed": "Ask the owner for a separate ungrouped query with one join per CTE without before_group_by.",
}


class CheckError(ValueError):
    """Run next_call if present. Follow the hint when retrying the failed check."""

    def __init__(self, message, name, limit, *, reason=None, hint=None, remaining=None):
        self.reason = reason
        self.retry = {"names": [name], "limit": limit}
        self.next_call = {"names": remaining, "limit": limit} if remaining else None
        if reason == "example_trace":
            self.retry["limit"] = 0
            self.hint = f"{message} Retry with limit: 0 for totals without changing the check."
            if remaining:
                self.hint += " Run next for all other checks."
            super().__init__(f"{self.hint} Retry: {json.dumps(self.retry)}")
        elif reason:
            action = "Next includes earlier checks." if remaining else "Stop."
            self.hint = f"{hint} No results. {action}"
            super().__init__(f"{message} {self.hint} After correction: {json.dumps(self.retry)}")
        else:
            super().__init__(f"No results. Stop. {message} Retry only after correction: {json.dumps(self.retry)}")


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


def _audit_hint(err, reason, args):
    detail = "plus" if isinstance(err, _PlusMacroError) else err._hint
    if reason == "multiple_joins" and not detail:
        split = ("a separate ungrouped query with one join per CTE without before_group_by"
                 if args.get("before_group_by") else "one join per CTE")
        return f"{_SHAPE_HINTS[reason]} Alternatively, ask the owner for {split}. {_KEEP_COLUMNS}"
    hint = _DETAIL_HINTS.get(detail, _SHAPE_HINTS[reason])
    if args.get("before_group_by"):
        if detail == "qualify_group":
            return "Cannot trace QUALIFY. " + _INPUT_HINTS["window_function"]
        return _INPUT_HINTS.get(detail or reason, hint)
    if reason == "group_by" and "sql" in args:
        # Check the whole shape, including CTEs and joins, without executing the report.
        try:
            plan = parse_query(args["sql"], before_group_by=True)
            _key_columns(plan, args["key"])
        except ValueError:
            return _SHAPE_HINTS[reason]
        return _DETAIL_HINTS["eligible_group"]
    return hint


def _execution_error(failure, limit, checks):
    err = failure.error if isinstance(failure, _CheckFailure) else failure
    if isinstance(failure, _CheckFailure) and isinstance(err, _ExampleFailure) and _check_specific(err):
        remaining = [name for name, _, _ in checks if name != failure.name]
        return CheckError("Totals succeeded but examples failed.", failure.name, limit,
                          reason="example_trace", remaining=remaining)
    if isinstance(err, UnsupportedSQLShape):
        message = "Unsupported audit query shape."
        reason = err.reason if type(err.reason) is str and err.reason in _SHAPE_HINTS else "other"
        failed_name = failure.name if isinstance(failure, _CheckFailure) else None
        args = next((params for name, _, params in checks if name == failed_name), {})
        hint = _audit_hint(err, reason, args)
        grouped = reason == "group_by" or args.get("before_group_by")
        if grouped and err._hint not in ("no_group", "missing_condition") and _DIFF_HINT not in hint:
            hint = _DIFF_HINT + " " + hint
        hint = hint.format(diff=_DIFF_ACTION)
    else:
        hint = None
        message = "Cannot execute checks. Verify configured sources, queries and columns."
        reason = None
    if isinstance(failure, _CheckFailure) and _check_specific(err):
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
