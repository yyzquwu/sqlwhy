"""Audit the report row count for every distinct left-source key in DuckDB."""

from .chain import _label, parse_chain
from .engine import (
    _bind_chain, _columns, _cte_name, _key_column, _prepare_chain_trace, _prepare_trace,
    _temporal_sql, _trace, _trace_chain,
)
from .query import UnsupportedSQLShape, _FOLD, parse_query, projected_key

_KEY_TYPES = {
    "boolean", "tinyint", "smallint", "integer", "bigint", "hugeint",
    "utinyint", "usmallint", "uinteger", "ubigint", "uhugeint", "decimal",
    "float", "double", "varchar", "blob", "uuid", "date", "timestamp",
}
_BIGINT_MAX = 2**63 - 1


def _audit_sql(plan, key_col, index, width, kind, statement_sql=None, relations=()):
    report = _cte_name("report", plan, relations)
    counts = _cte_name("counts", plan, relations)
    totals = _cte_name("totals", plan, relations)
    columns = ", ".join(f"c{i}" for i in range(width))
    sample = "system.main.decode(system.main.min(system.main.encode(k)) FILTER (WHERE is_source))" if kind == "varchar" else "k"
    display = _temporal_sql("sample_value", kind) if kind in ("date", "timestamp") else "sample_value"
    # The column counts force DuckDB to evaluate the original projection, including fallible casts.
    return f"""
        WITH {report}({columns}) AS MATERIALIZED (
            {statement_sql or plan.statement_sql}
        ), {counts} AS (
            SELECT k, {sample} AS sample_value,
                   system.main.count(*) FILTER (WHERE is_source) AS source_rows,
                   system.main.count(*) FILTER (WHERE NOT is_source) AS output_rows
            FROM (
                SELECT {key_col} AS k, TRUE AS is_source FROM {plan.base_sql}
                UNION ALL
                SELECT c{index}, FALSE FROM {report}
            ) AS all_rows
            GROUP BY k
            HAVING system.main.count(*) FILTER (WHERE is_source) > 0
        ), {totals} AS (
            SELECT system.main.count(*) AS report_rows, system.main.count(COLUMNS(*)) FROM {report}
        )
        SELECT source_rows, source_keys, violation_count, matched_report_rows,
               (SELECT system.main.list(
                    system.main.struct_pack(value := {display}, source_rows := source_rows, output_rows := output_rows)
                    ORDER BY k ASC NULLS FIRST)
                FROM (SELECT * FROM {counts} WHERE output_rows <> ? ORDER BY k ASC NULLS FIRST LIMIT ?)),
               {totals}.*
        FROM (
            SELECT coalesce(system.main.sum(source_rows), 0) AS source_rows, system.main.count(*) AS source_keys,
                   system.main.count(*) FILTER (WHERE output_rows <> ?) AS violation_count,
                   coalesce(system.main.sum(output_rows), 0) AS matched_report_rows
            FROM {counts}
        ) AS summary CROSS JOIN {totals}
    """


def audit_rows(connection, sql: str, key: str, expected_rows: int, limit: int = 5, *,
               _agent=False) -> dict:
    """Count all source-key violations and trace at most `limit` examples in key order.

    Use a DuckDB transaction if concurrent writes could change data between the
    bulk count and example traces. Keys must round-trip losslessly through Python.
    """
    for label, value in (("expected_rows", expected_rows), ("limit", limit)):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"{label} must be a nonnegative integer.")

    steps = parse_chain(sql, connection=connection)
    if steps is not None:
        chain = _bind_chain(connection, steps, key)
        base, key_col = chain.steps[0]
        key_type = chain.key_type
        if key_type.id not in _KEY_TYPES:
            raise ValueError(f"{_label(base.name)}: Audit does not support key type {key_type}.")
        statement = _audit_sql(base.query, key_col, chain.index, chain.width, key_type.id,
                               steps[-1].statement_sql, chain.relations)
    else:
        plan = parse_query(sql, connection=connection)
        # Check the configured column directly instead of interpreting DuckDB binder errors.
        source_names = _columns(connection, plan.base_sql) if _agent else None
        key_col = _key_column(plan, key, source_names)
        key_name, key_type = connection.sql(f"SELECT {key_col} FROM {plan.base_sql}").description[0][:2]
        if source_names is None:
            source_names = _columns(connection, plan.base_sql)
        if key_name.translate(_FOLD) not in {name.translate(_FOLD) for name in source_names}:
            raise ValueError("Audit requires a key column exposed by the source table.")
        if key_type.id not in _KEY_TYPES:
            raise ValueError(f"Audit does not support key type {key_type}.")

        report = connection.execute(f"DESCRIBE {plan.statement_sql}").fetchall()
        index = projected_key(plan, key_name, source_names,
                              _columns(connection, plan.right_sql), [col[0] for col in report])
        if report[index][1] != str(key_type):
            raise UnsupportedSQLShape("Audit requires the projected source key to keep its original type.",
                                      reason="key_projection")
        statement = _audit_sql(plan, key_col, index, len(report), key_type.id)
    expected = min(expected_rows, _BIGINT_MAX + 1)
    stats = connection.execute(statement, [expected, min(limit, _BIGINT_MAX), expected]).fetchone()
    source_rows, source_keys, violation_count, matched, samples, report_rows, *_ = stats
    if matched != report_rows:
        raise ValueError("Audit could not match all report rows to source keys.")

    examples = []
    if samples:
        prepared = (_prepare_chain_trace(connection, chain, sample_inputs=not _agent) if steps is not None
                    else _prepare_trace(connection, plan, key_col, sample_inputs=not _agent))
        for sample in samples:
            value = sample["value"]
            trace = (_trace_chain(connection, chain, key, value, prepared) if steps is not None
                     else _trace(connection, plan, key, key_col, value, prepared))
            if (trace["output_rows"], trace["stages"][0]["after"]) != (sample["output_rows"], sample["source_rows"]):
                raise ValueError("Audit example counts changed or could not be reproduced by the trace.")
            examples.append(trace)
    return {
        "key": key, "expected_rows": expected_rows, "source_rows": source_rows, "source_keys": source_keys,
        "report_rows": report_rows, "violation_count": violation_count, "examples": examples,
    }
