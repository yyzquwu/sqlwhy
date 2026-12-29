"""Audit the report row count for every distinct left-source key in DuckDB."""

import duckdb

from .chain import _label, parse_chain
from .engine import (
    Key, _KEY_TYPES, _bind_chain, _columns, _cte_name, _json, _key_columns, _key_metadata,
    _prepare_chain_trace, _prepare_trace, _temporal_sql, _trace, _trace_chain,
)
from .query import UnsupportedSQLShape, _DIFF_FIRST, _FOLD, parse_query, projected_key

GROUP_SCOPE = "GROUP BY input rows only (separate count per source key). Excludes totals, HAVING and grouped rows."
_BIGINT_MAX = 2**63 - 1


class _ExampleFailure(ValueError):
    """The agent can retry completed totals without tracing examples."""


def _check_types(types, label=""):
    for kind in types:
        if kind.id not in _KEY_TYPES:
            raise ValueError(f"{label}Audit does not support key type {kind}. {_DIFF_FIRST}")


def _sample_sql(keys, types):
    # Keep the single-key aggregation and its projection identical to the scalar plan.
    if len(keys) == 1:
        kind = types[0].id
        sample = "k"
        if kind == "varchar":
            sample = "system.main.decode(system.main.min(system.main.encode(k)) FILTER (WHERE is_source))"
        display = _temporal_sql("sample_value", kind) if kind in ("date", "timestamp") else "sample_value"
        return f"{sample} AS sample_value,", display

    # For collated strings choose one actual source spelling for the whole tuple.
    # Independent minima could construct a combination that never occurred.
    text = [k for k, kind in zip(keys, types, strict=True) if kind.id == "varchar"]
    sample = ""
    if text:
        encoded = ", ".join(f"system.main.encode({k})" for k in text)
        if len(text) > 1:
            encoded = f"system.main.row({encoded})"
        sample = f"system.main.min({encoded}) FILTER (WHERE is_source) AS spelling,"
    parts = []
    for k, kind in zip(keys, types, strict=True):
        if kind.id == "varchar":
            field = "spelling" if len(text) == 1 else f"system.main.struct_extract_at(spelling, {text.index(k) + 1})"
            parts.append(f"system.main.decode({field})")
        elif kind.id in ("date", "timestamp"):
            parts.append(_temporal_sql(k, kind.id))
        else:
            parts.append(k)
    return sample, f"system.main.row({', '.join(parts)})"


def _audit_sql(plan, key_col, indices, width, types, statement_sql=None, relations=()):
    report = _cte_name("report", plan, relations)
    counts = _cte_name("counts", plan, relations)
    totals = _cte_name("totals", plan, relations)
    columns = ", ".join(f"c{i}" for i in range(width))
    keys = ["k"] if len(types) == 1 else [f"k{i}" for i in range(len(types))]
    group = ", ".join(keys)
    order = ", ".join(f"{k} ASC NULLS FIRST" for k in keys)
    source = ", ".join(f"{col} AS {k}" for col, k in zip(key_col, keys, strict=True))
    output = ", ".join(f"c{i}" for i in indices)
    sample, display = _sample_sql(keys, types)
    # The column counts force DuckDB to evaluate the original projection, including fallible casts.
    return f"""
        WITH {report}({columns}) AS MATERIALIZED (
            {statement_sql or plan.statement_sql}
        ), {counts} AS (
            SELECT {group}, {sample}
                   system.main.count(*) FILTER (WHERE is_source) AS source_rows,
                   system.main.count(*) FILTER (WHERE NOT is_source) AS output_rows
            FROM (
                SELECT {source}, TRUE AS is_source FROM {plan.base_sql}
                UNION ALL
                SELECT {output}, FALSE FROM {report}
            ) AS all_rows
            GROUP BY {group}
            HAVING system.main.count(*) FILTER (WHERE is_source) > 0
        ), {totals} AS (
            SELECT system.main.count(*) AS report_rows, system.main.count(COLUMNS(*)) FROM {report}
        )
        SELECT source_rows, source_keys, violation_count, matched_report_rows,
               (SELECT system.main.list(
                    system.main.struct_pack(value := {display}, source_rows := source_rows, output_rows := output_rows)
                    ORDER BY {order})
                FROM (SELECT * FROM {counts} WHERE output_rows <> ? ORDER BY {order} LIMIT ?)),
               {totals}.*
        FROM (
            SELECT coalesce(system.main.sum(source_rows), 0) AS source_rows, system.main.count(*) AS source_keys,
                   system.main.count(*) FILTER (WHERE output_rows <> ?) AS violation_count,
                   coalesce(system.main.sum(output_rows), 0) AS matched_report_rows
            FROM {counts}
        ) AS summary CROSS JOIN {totals}
    """


def audit_rows(connection, sql: str, key: Key, expected_rows: int, limit: int = 5, *,
               before_group_by=False, _sample_inputs=True, _key_resolver=None) -> dict:
    """Count all source-key violations and trace at most `limit` examples in key order.

    With before_group_by=True, run the report and audit a separate input
    query. Only the per-key counts before grouping are checked.
    Use a DuckDB transaction if concurrent writes could change data between the
    bulk count and example traces. Keys must round-trip losslessly through Python.
    """
    for label, value in (("expected_rows", expected_rows), ("limit", limit)):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"{label} must be a nonnegative integer.")

    if type(before_group_by) is not bool:
        raise ValueError("before_group_by must be a boolean.")
    steps = None if before_group_by else parse_chain(sql, connection=connection)
    if steps is not None:
        chain = _bind_chain(connection, steps, key, _key_resolver or _key_columns)
        base, key_col = chain.steps[0]
        _check_types(chain.types, f"{_label(base.name)}: ")
        statement = _audit_sql(base.query, key_col, chain.indices, chain.width, chain.types,
                               steps[-1].statement_sql, chain.relations)
    else:
        plan = parse_query(sql, connection=connection, before_group_by=before_group_by)
        source_names = _columns(connection, plan.base_sql) if _key_resolver or not isinstance(key, str) else None
        key_col = (_key_resolver or _key_columns)(plan, key, source_names)
        names, types = _key_metadata(connection, plan, key_col)
        if source_names is None:
            source_names = _columns(connection, plan.base_sql)
            if names[0].translate(_FOLD) not in {name.translate(_FOLD) for name in source_names}:
                raise ValueError(f"Audit requires a key column exposed by the source table. {_DIFF_FIRST}")
        _check_types(types)

        if before_group_by:
            # Force evaluation of every grouped projection before counting a separate key stream.
            connection.execute(
                f"SELECT system.main.count(COLUMNS(*)) FROM ({plan.statement_sql}\n) AS report"
            ).fetchone()
            inputs = f"SELECT {', '.join(key_col)} FROM {plan.base_sql} {plan.join_sql or ''}"
            if plan.where_sql:
                inputs += f"\nWHERE {plan.where_sql}"
            statement = _audit_sql(plan, key_col, range(len(types)), len(types), types, inputs)
        else:
            report = connection.execute(f"DESCRIBE {plan.statement_sql}").fetchall()
            right = tuple(_columns(connection, join.right_sql) for join in plan.joins)
            outputs = [col[0] for col in report]
            indices = [projected_key(plan, name, source_names, right, outputs) for name in names]
            if any(report[i][1] != str(kind) for i, kind in zip(indices, types, strict=True)):
                raise UnsupportedSQLShape("Audit requires the projected source key to keep its original type.",
                                          reason="key_projection")
            statement = _audit_sql(plan, key_col, indices, len(report), types)
    expected = min(expected_rows, _BIGINT_MAX + 1)
    stats = connection.execute(statement, [expected, min(limit, _BIGINT_MAX), expected]).fetchone()
    source_rows, source_keys, violation_count, matched, samples, report_rows, *_ = stats
    if matched != report_rows:
        raise ValueError("Audit could not match all report rows to source keys.")

    examples = []
    if samples:
        try:
            prepared = (_prepare_chain_trace(connection, chain, sample_inputs=_sample_inputs) if steps is not None
                        else _prepare_trace(connection, plan, sample_inputs=_sample_inputs))
            for sample in samples:
                value = sample["value"]
                trace = (_trace_chain(connection, chain, key, value, prepared) if steps is not None
                         else _trace(connection, plan, key, key_col, value, prepared))
                if (trace["output_rows"], trace["stages"][0]["after"]) != (sample["output_rows"], sample["source_rows"]):
                    raise ValueError("Audit example counts changed or could not be reproduced by the trace.")
                examples.append(trace)
        except duckdb.Error as err:
            if _sample_inputs:
                raise
            raise _ExampleFailure() from err
    return {
        "key": _json(key), "expected_rows": expected_rows,
        "source_rows": source_rows, "source_keys": source_keys,
        **({"scope": GROUP_SCOPE, "input_rows": report_rows} if before_group_by else {"report_rows": report_rows}),
        "violation_count": violation_count, "examples": examples,
    }
