"""Trace rows identified by a key on a DuckDB SELECT's leftmost table."""

import math
import re
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Context, Decimal, InvalidOperation

import duckdb

from .chain import ChainStep, _label, parse_chain, trace_sql
from .query import (
    _FOLD, Join, Query, UnsupportedSQLShape, _bind_using, _projected_keys, _with_context, needs_native_guard, parse_query,
    projected_key,
)

_ID = r'(?:"(?:[^"]|"")+"|[^\W\d][\w$]*)'
_KEY = re.compile(rf"(?:(?P<qual>{_ID})\s*\.\s*)?(?P<col>{_ID})")
_TRUTH = ("TRUE", "FALSE", "UNKNOWN")
_SAMPLE_LIMIT = 3
_KEY_TYPES = {
    "boolean", "tinyint", "smallint", "integer", "bigint", "hugeint",
    "utinyint", "usmallint", "uinteger", "ubigint", "uhugeint", "decimal",
    "float", "double", "varchar", "blob", "uuid", "date", "timestamp",
}
Key = str | list[str] | tuple[str, ...]


def _quote(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def _unquote(ident: str) -> str:
    return ident[1:-1].replace('""', '"') if ident.startswith('"') else ident


def _key_column(plan: Query, key: str, source_names=None) -> str:
    match = _KEY.fullmatch(key.strip())
    if not match:
        raise ValueError("Use a source column name or a qualified source column as the key.")
    qualifier, col = match.groups()
    if qualifier:
        name = _unquote(qualifier).translate(_FOLD)
        alias = plan.base_alias.translate(_FOLD)
        related = {ident.translate(_FOLD) for join in plan.joins for ident in (join.right_alias, join.right_name)}
        if name != alias and (name != plan.base_name.translate(_FOLD) or name in related):
            raise ValueError(f"The key must refer to the source table ({plan.base_alias}).")
    col = _unquote(col)
    if source_names is not None and col.translate(_FOLD) not in {n.translate(_FOLD) for n in source_names}:
        available = ", ".join(_quote(n) for n in source_names[:8])
        raise ValueError(f"Unknown source key {col!r} on {plan.base_sql}. Use its source name before any rename. "
                         f"Source columns include {available}.")
    return f"{_quote(plan.base_alias)}.{_quote(col)}"


def _parts(key: Key) -> tuple[str, ...]:
    if isinstance(key, str):
        return (key,)
    if isinstance(key, (list, tuple)) and len(key) >= 2 and all(isinstance(k, str) and k for k in key):
        return tuple(key)
    raise ValueError("Use one column name or a list of at least two key columns.")


def _key_columns(plan, key, source_names=None):
    if isinstance(key, str):
        return (_key_column(plan, key, source_names),)
    columns = tuple(_key_column(plan, part, source_names) for part in _parts(key))
    if len({col.translate(_FOLD) for col in columns}) != len(columns):
        raise ValueError("Use each source key column only once.")
    return columns


def _key_metadata(connection, plan, columns):
    description = connection.sql(f"SELECT {', '.join(columns)} FROM {plan.base_sql}").description
    return tuple(col[0] for col in description), tuple(col[1] for col in description)


def _cte_name(label: str, plan: Query, relations=()) -> str:
    name = f"__sqlwhy_{label}"
    reserved = {ident.translate(_FOLD) for ident in (plan.base_name, *relations)}
    reserved.update(join.right_name.translate(_FOLD) for join in plan.joins)
    while name in reserved:
        name += "_"
    return name


def _columns(connection, relation, prefix=""):
    if relation is None:
        return ()
    return tuple(col[0] for col in connection.execute(f"DESCRIBE {prefix}SELECT * FROM {relation}").fetchall())


def _temporal_sql(col, kind):
    """Format before Python can conflate infinities with finite extrema."""
    day = f"CAST({col} AS DATE)"
    iso = (f"CASE WHEN system.main.year({day}) < 0 THEN system.main.printf('-%04d%s', "
           f"system.main.abs(system.main.year({day})), system.main.strftime({day}, '-%m-%d')) "
           f"ELSE system.main.strftime({day}, '%Y-%m-%d') END")
    if kind == "date":
        return iso
    # The first partial day overflows DuckDB's timestamp formatter. Format
    # the date and clock independently, including all six fractional digits.
    clock = f"CAST({col} AS TIME)"
    fraction = f"system.main.mod(system.main.microsecond({clock}), 1000000)"
    return (f"CASE WHEN system.main.isfinite({col}) THEN system.main.printf('%sT%s%s', ({iso}), "
            f"system.main.left(CAST({clock} AS VARCHAR), 8), "
            f"CASE WHEN {fraction} = 0 THEN '' ELSE system.main.printf('.%06d', {fraction}) END) "
            f"ELSE CAST({col} AS VARCHAR) END")


def _sample_columns(connection, plan, prefix):
    if not plan.where_columns:
        return [], {}
    names = ", ".join(plan.where_columns)
    # Bind lazily for DuckDB type objects. Even LIMIT 0 can execute a CTE.
    info = connection.sql(f"{prefix}SELECT {names} FROM {plan.base_sql} {plan.join_sql or ''}").description
    types = {col: row[1] for col, row in zip(plan.where_columns, info, strict=True)}
    bound_types = {col: str(kind) for col, kind in types.items()}
    # DuckDB's Python client discards UNION tags even when the tag determines
    # equality. Keep the counts but omit examples whose inputs would be lossy.
    if any(re.search(r"\bUNION\(", kind) for kind in bound_types.values()):
        return [], bound_types
    samples = []
    for i, kind in enumerate(types.values()):
        col = f"input{i}"
        projected = _sample_type(kind)
        if kind.id in ("date", "timestamp"):
            samples.append(_temporal_sql(col, kind.id))
        elif kind.id in ("time_ns", "timestamp_ns"):
            samples.append(f"system.main.replace(CAST({col} AS VARCHAR), ' ', 'T')")
        elif projected != kind:
            samples.append(f"CAST({col} AS {projected})")
        else:
            samples.append(col)
    return samples, bound_types


def _sample_type(kind):
    """Change only nanosecond leaves to text before DuckDB converts them to Python."""
    if kind.id in ("timestamp_ns", "time_ns"):
        return duckdb.sqltypes.VARCHAR
    if kind.id == "list":
        return duckdb.list_type(_sample_type(kind.children[0][1]))
    if kind.id == "array":
        child, size = kind.children
        return duckdb.array_type(_sample_type(child[1]), size[1])
    if kind.id == "map":
        return duckdb.map_type(*(_sample_type(t) for _, t in kind.children))
    if kind.id == "struct":
        return duckdb.struct_type({k: _sample_type(t) for k, t in kind.children})
    return kind


def _scan(plan: Query, key_filter: str, columns: list[str], native_only=False, text_inputs=(),
          prefix="", relations=()) -> tuple[str, int]:
    """Build a single read statement for counts and evidence from one snapshot."""
    rows = _cte_name("rows", plan, relations)
    ctes, stats = [], []
    args = 1
    # Each join consumes every row of the preceding prefix, including
    # duplicates and null-extended rows.
    left = plan.base_sql
    for index, step in enumerate(plan.joins):
        suffix = str(index) if index else ""
        source = _cte_name("source" + suffix, plan, relations)
        unmatched = _cte_name("unmatched" + suffix, plan, relations)
        # Generated columns can be non-NULL even on a null-extended right row.
        misses = f"{left} ANTI JOIN {step.right_sql} {step.condition}\n{key_filter}"
        ctes.extend([
            f"{source} AS (SELECT 1 FROM {left} {key_filter})",
            f"{unmatched} AS (SELECT 1 FROM {misses})",
        ])
        stats.extend([f"(SELECT system.main.count(*) FROM {source})", f"(SELECT system.main.count(*) FROM {unmatched})"])
        args += 2
        left += " " + step.sql

    stats.append("system.main.count(*)")
    select, fields = "1", ""
    join = plan.join_sql or ""
    if plan.where_sql and native_only:
        stats.append(f"(SELECT system.main.count(*) FROM {plan.base_sql} {join}\n{key_filter} AND ({plan.where_sql}\n))")
        args += 1
    elif plan.where_sql:
        inputs = [f"input{i}" for i in range(len(columns))]
        outcome = f"CAST(({plan.where_sql}\n) AS BOOLEAN)"
        select = ", ".join([outcome, *plan.where_columns]) if inputs else outcome
        fields = f"({', '.join(['outcome', *inputs])})"
        tests = ("TRUE", "FALSE", "NULL")
        stats.extend(f"system.main.count(*) FILTER (WHERE outcome IS {test})" for test in tests)
        if inputs:
            # Preserve SQL's collation order, then resolve ties by the original UTF-8 bytes.
            terms = [f"{col} ASC NULLS FIRST" for col in inputs]
            terms.extend(f"system.main.encode(input{i}) ASC NULLS FIRST" for i in text_inputs)
            order = ", ".join(terms)
            # Keep native ordering through LIMIT, then format the selected inputs.
            sample = ", ".join(f"{name} := {expr}" for name, expr in zip(inputs, columns, strict=True))
            stats.extend(
                f"(SELECT system.main.list(system.main.struct_pack({sample}) ORDER BY {order})"
                f" FROM (SELECT {', '.join(inputs)} FROM {rows}"
                f" WHERE outcome IS {test} ORDER BY {order} LIMIT {_SAMPLE_LIMIT}) AS sample)"
                for test in tests
            )
    ctes.append(
        f"{rows}{fields} AS (SELECT {select} FROM {plan.base_sql} {join}\n{key_filter})"
    )
    with_sql = f"{prefix}, " if prefix else "WITH "
    return f"{with_sql}{', '.join(ctes)} SELECT {', '.join(stats)} FROM {rows}", args


def _json(value):
    if value is None or isinstance(value, (str, int, bool)):
        return value
    if isinstance(value, Decimal) and value.is_finite() and -38 <= value.adjusted() <= 38:
        return format(value, "f")
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        return [_json(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _json(item) for key, item in value.items()}
    if isinstance(value, bytes):
        return "0x" + value.hex()
    return str(value)


def _join_stage(join: Join, source: int, unmatched: int, joined: int) -> dict:
    left = join.kind == "left"
    preserved = unmatched if left else 0
    removed = unmatched - preserved
    pairs = joined - preserved
    action = "preserved" if left else "removed"
    detail = (
        f"The join produced {pairs} matched pair{'s' if pairs != 1 else ''} "
        f"and {action} {unmatched} unmatched source row{'s' if unmatched != 1 else ''}."
    )
    return {
        "stage": "join",
        "clause": join.sql,
        "before": source,
        "after": joined,
        "detail": detail,
        "join_kind": join.kind,
        "matched_source_rows": source - unmatched,
        "matched_pairs": pairs,
        "unmatched_source_rows": unmatched,
        "preserved_unmatched_rows": preserved,
        "removed_source_rows": removed,
    }


def _where_stage(plan: Query, joined: int, stats: list) -> dict:
    if len(stats) == 1:
        kept = stats[0]
        return {
            "stage": "where", "clause": f"WHERE {plan.where_sql}", "before": joined, "after": kept,
            "detail": (f"DuckDB's WHERE filter kept {kept} of {joined} rows. The compound predicate "
                       "may guard an operation, so rejected rows are unclassified."),
            "truth_counts": {"TRUE": kept, "FALSE": None, "UNKNOWN": None, "UNCLASSIFIED": joined - kept},
            "samples": [],
        }
    kept, false, unknown, *samples = stats
    counts = {"TRUE": kept, "FALSE": false, "UNKNOWN": unknown}
    detail = (f"WHERE kept {kept} of {joined} row{'s' if joined != 1 else ''}. "
              f"{false} evaluated to FALSE and {unknown} to UNKNOWN (SQL NULL).")
    return {
        "stage": "where",
        "clause": f"WHERE {plan.where_sql}",
        "before": joined,
        "after": kept,
        "detail": detail,
        "truth_counts": counts,
        "samples": [
            {"outcome": outcome, "inputs": {
                col: _json(row[f"input{i}"])
                for i, col in enumerate(plan.where_columns)}}
            for outcome, rows in zip(_TRUTH, samples)
            for row in rows or []
        ],
    }


@dataclass(frozen=True, slots=True)
class _FirstDay:
    micros: int


def _bind_value(parameter):
    return parameter.micros if isinstance(parameter, _FirstDay) else parameter


def _temporal_parameter(key_type, value):
    """Check for lost fields before DuckDB parses a DATE or microsecond TIMESTAMP."""
    text = value.isoformat() if isinstance(value, date) else value
    if not isinstance(text, str):
        return value

    error = f"Trace target cannot be represented exactly as {key_type}."
    if any(ch.isdigit() and not ch.isascii() for ch in text):
        raise ValueError(error)
    for fraction in re.findall(r"\.([0-9.]*)", text):
        if "." in fraction or fraction[6:].strip("0"):
            raise ValueError(error)
    # DuckDB can bind a pandas timestamp's underlying placeholder year.
    if isinstance(value, date) and (value.year < 1 or value.year > 9999):
        if isinstance(value, datetime) and value.utcoffset() is not None:
            raise ValueError(error)
        value = text
    if key_type.id == "date":
        # DATE ignores the suffix after year, month and day, even a zone.
        parts = re.split(r"\d+", text, maxsplit=3)
        suffix = parts[-1].strip().upper().removeprefix("(BC)")
        if len(parts) == 4 and re.search(r"[^0T:.\s]", suffix):
            raise ValueError(error)
        return value
    if re.fullmatch(r"-290308-12-21T\d\d:\d\d:\d\d(?:\.\d{6})?", text):
        # Only sqlwhy's ISO spelling on the first partial day needs integer
        # binding: DuckDB's timestamp parser overflows at midnight.
        try:
            clock = time.fromisoformat(text.split("T")[1])
        except ValueError:
            raise ValueError(error) from None
        seconds = clock.hour * 3600 + clock.minute * 60 + clock.second
        micros = (-106_751_992 * 86_400 + seconds) * 1_000_000 + clock.microsecond
        if micros < -(2**63) or micros == -(2**63) + 1:  # -infinity
            raise ValueError(error)
        return _FirstDay(micros)
    return value


def _key_parameter(connection, key_type, value):
    """Reject loss of precision before casting a trace target to the key type."""
    if key_type.id in ("date", "timestamp"):
        parameter = _temporal_parameter(key_type, value)
        # Validate independently of the scan, even when a filter skips every row.
        if isinstance(parameter, str) or type(parameter) is int:
            # Integers outside HUGEINT and UHUGEINT fail to bind before TRY_CAST runs.
            invalid = type(parameter) is int and not -(2**127) <= parameter < 2**128
            if not invalid:
                invalid = connection.execute(f"SELECT TRY_CAST(? AS {key_type}) IS NULL", [parameter]).fetchone()[0]
            if invalid:
                raise duckdb.ConversionException(
                    f"Trace target cannot be converted to {key_type}. Check that the target fits the key type."
                )
        return parameter
    if key_type.id != "decimal" and not key_type.id.endswith(("int", "integer")):
        return value
    target = value.object if isinstance(value, duckdb.Value) else value
    if not isinstance(target, (str, int, float, Decimal)):
        return value

    error = f"Trace target cannot be represented exactly as {key_type}."
    if key_type.id == "decimal" and isinstance(target, float):
        # Shortest float spellings can round large integers such as 2**60.
        target = value = (
            Decimal.from_float(target) if float.is_integer(target) else Decimal(float.__repr__(target))
        )
    if isinstance(value, Decimal):
        # Python Decimal can bind as DOUBLE. Bound the expansion by the
        # magnitude, independent of trailing zeros and the decimal context.
        if not value.is_finite() or (not value.is_zero() and not -38 <= value.adjusted() <= 38):
            raise ValueError(error)
        value = "0" if value.is_zero() else format(value, "f")

    converted = connection.execute(f"SELECT CAST(? AS {key_type})", [value]).fetchone()[0]
    if isinstance(target, str):
        try:
            target = Decimal(target, Context(traps=[InvalidOperation]))
        except InvalidOperation:
            # DuckDB already accepted a nondecimal spelling such as 0xff.
            return value
    if converted != target:
        raise ValueError(error)
    return value


def _prepare_trace(connection, plan, prefix="", *, sample_inputs=True):
    columns, types = _sample_columns(connection, plan, prefix)
    # Count-only callers still need bound types to classify guarded predicates.
    text_inputs = tuple(i for i, kind in enumerate(types.values()) if kind == "VARCHAR")
    return columns, needs_native_guard(plan.where_expr, types), text_inputs, sample_inputs


def _trace_query(connection, statement, params, plan, label="", *, bind_only=False):
    try:
        result = connection.execute(statement, params)
        return None if bind_only else result.fetchone()
    except duckdb.Error as err:
        error_type = type(err)
        reason = "Execution error"
        if isinstance(err, duckdb.ConversionException):
            reason = "Conversion error"
        elif isinstance(err, duckdb.InterruptException):
            reason = "Interruption"
        elif isinstance(err, duckdb.OutOfMemoryException):
            reason = "Out of memory"
    # Raise outside the handler so __context__ cannot expose another row.
    stages = [name for name, clause in (("JOIN", plan.join_sql), ("WHERE", plan.where_sql)) if clause]
    stage = " and ".join(stages) or "source"
    raise error_type(f"{reason} in {label}{stage} trace, which may have read other rows. "
                     "Check that the target fits the key type or run the step separately. "
                     "If the report runs, use sqlwhy audit --limit 0 for totals.")


def _parameters(connection, types, value):
    if len(types) == 1:
        return (_key_parameter(connection, types[0], value),)
    for kind in types:
        if kind.id not in _KEY_TYPES:
            raise ValueError(f"Composite trace does not support key type {kind}. Use scalar audit key types.")
    if not isinstance(value, (list, tuple)) or len(types) != len(value):
        raise ValueError("Supply one trace value per key column in the same order.")
    return tuple(_key_parameter(connection, kind, item) for kind, item in zip(types, value, strict=True))


def _check_bindings(connection, parameters, plan, label=""):
    expressions = ", ".join("?" for _ in parameters)
    _trace_query(connection, f"SELECT {expressions}", list(map(_bind_value, parameters)), plan, label, bind_only=True)


def _trace_stages(connection, plan, keys, parameters, prepared, prefix="", relations=(), label=""):
    columns, native_only, text_inputs, sample_inputs = prepared
    predicates, bindings = [], []
    for column, value in zip(keys, parameters, strict=True):
        if value is None:
            predicates.append(f"{column} IS NULL")
        else:
            parameter = "system.main.make_timestamp(?)" if isinstance(value, _FirstDay) else "?"
            predicates.append(f"{column} IS NOT DISTINCT FROM system.main.cast_to_type({parameter}, {column})")
            bindings.append(_bind_value(value))
    statement, repeats = _scan(plan, "WHERE " + " AND ".join(predicates), columns if sample_inputs else [],
                               native_only=native_only, text_inputs=text_inputs, prefix=prefix, relations=relations)
    stats = _trace_query(connection, statement, bindings * repeats, plan, label)
    source = stats[0]
    joined, *where = stats[2 * len(plan.joins):]
    stages = [{
        "stage": "source",
        "clause": f"FROM {plan.base_sql}",
        "before": None,
        "after": source,
        "detail": f"Found {source} matching source row{'s' if source != 1 else ''}.",
    }]
    for index, join in enumerate(plan.joins):
        before, unmatched, after = stats[2 * index:2 * index + 3]
        stages.append(_join_stage(join, before, unmatched, after))
    if plan.where_sql:
        stage = _where_stage(plan, joined, where)
        if plan.where_columns and not columns:
            stage["detail"] += " Samples omitted because a predicate input contains a tagged UNION."
        stages.append(stage)
    return stages


def _trace_result(key, value, stages):
    source, output = stages[0]["after"], stages[-1]["after"]
    return {
        "status": "present" if output else "removed" if source else "source_absent",
        "target": {"key": _json(key), "value": _json(value)},
        "stages": stages,
        "output_rows": output,
    }


def _projection(connection, plan, names, types, source_names):
    report = connection.execute(f"DESCRIBE {plan.statement_sql}").fetchall()
    right = tuple(_columns(connection, join.right_sql) for join in plan.joins)
    outputs = [col[0] for col in report]
    indices = [projected_key(plan, name, source_names, right, outputs) for name in names]
    if any(report[i][1] != str(kind) for i, kind in zip(indices, types, strict=True)):
        raise UnsupportedSQLShape("Audit requires the projected source key to keep its original type.",
                                  reason="key_projection")
    return indices, len(report)


def _trace(connection, plan, key, key_col, value, prepared, *, standalone=False):
    names, types = _key_metadata(connection, plan, key_col)
    parameters = _parameters(connection, types, value)
    if standalone and (plan.order_start is not None or plan.has_coalesce):
        if plan.has_coalesce:
            _projection(connection, plan, names, types, _columns(connection, plan.base_sql))
        else:
            connection.execute(f"DESCRIBE {plan.statement_sql}")
        _check_bindings(connection, parameters, plan)
        _evaluate_report(connection, plan.statement_sql, ordered=not plan.has_coalesce)
    return _trace_result(key, value, _trace_stages(connection, plan, key_col, parameters, prepared))


@dataclass(frozen=True, slots=True)
class _BoundChain:
    steps: tuple[tuple[ChainStep, tuple[str, ...]], ...]
    types: tuple[duckdb.sqltypes.DuckDBPyType, ...]
    indices: tuple[int, ...]
    width: int
    relations: tuple[str, ...]
    evaluation_sql: str | None
    has_coalesce: bool


def _bind_chain(connection, steps, key, key_column=_key_columns):
    """Track an unambiguous direct key through DuckDB's bound output names."""
    has_coalesce = any(step.query.has_coalesce for step in steps)
    ordered = [step for step in steps if step.query.order_start is not None]
    statement = steps[-1].statement_sql if ordered or has_coalesce else None
    if ordered:
        # A sort in any earlier CTE can force unrelated rows to be evaluated
        # when a later stage runs in isolation. Audit examples use this plan too.
        # Only sorts were removed. All operators were checked on the original SQL.
        steps = parse_chain(trace_sql(steps))
    bound = []
    for step in steps:
        plan, prefix = step.query, step.prefix_sql
        try:
            if step.is_lookup:
                connection.execute(f"DESCRIBE {step.statement_sql}")
                continue
            source_names = _columns(connection, plan.base_sql, prefix)
            if bound:
                if len(source_names) != len(report):
                    raise ValueError("could not match source columns to the preceding CTE.")
                # DuckDB may add suffixes to repeated names when binding a CTE as a table.
                # Each component can have several surviving direct aliases.
                aliases = [tuple(source_names[i] for i in group) for group in projections]
                key_col = tuple(f"{_quote(plan.base_alias)}.{_quote(names[0])}" for names in aliases)
            else:
                key_col = key_column(plan, key, source_names)
                names, types = _key_metadata(connection, plan, key_col)
                aliases = [(name,) for name in names]
            # Bind USING only after earlier CTEs have passed their own DESCRIBE.
            _bind_using(connection, plan, prefix)
            report = connection.execute(f"DESCRIBE {step.statement_sql}").fetchall()
            right = tuple(_columns(connection, join.right_sql, prefix) for join in plan.joins)
            outputs = [column[0] for column in report]
            projections = [_projected_keys(plan, names, source_names, right, outputs) for names in aliases]
            if any(report[i][1] != str(kind) for group, kind in zip(projections, types, strict=True) for i in group):
                raise UnsupportedSQLShape("requires the projected source key to keep its original type.",
                                          reason="key_projection")
        except ValueError as err:
            message = str(err)
            if message.startswith("Audit "):
                message = "This step " + message.removeprefix("Audit ")
            raise _with_context(err, f"{_label(step.name)}: {message}") from err
        except (duckdb.BinderException, duckdb.CatalogException, duckdb.ParserException) as err:
            raise type(err)(f"{_label(step.name)}: {err}") from err
        bound.append((step, key_col))

    if ordered:
        try:
            connection.execute(f"DESCRIBE {statement}")
        except duckdb.BinderException:
            # The unsorted steps bound successfully. Locate the failing ORDER BY.
            for step in ordered:
                try:
                    connection.execute(f"DESCRIBE {step.statement_sql}")
                except duckdb.BinderException as err:
                    raise type(err)(f"{_label(step.name)}: {err}") from err
            raise
    relations = tuple(
        name for step in steps
        for name in (step.name, step.query.base_name, *(join.right_name for join in step.query.joins))
        if name is not None
    )
    return _BoundChain(tuple(bound), types, tuple(group[0] for group in projections), len(report),
                       relations, statement, has_coalesce)


def _prepare_chain_trace(connection, chain, *, sample_inputs=True):
    return [_prepare_trace(connection, step.query, step.prefix_sql, sample_inputs=sample_inputs)
            for step, _ in chain.steps]


def _trace_chain(connection, chain, key, value, prepared, *, standalone=False):
    parameters = _parameters(connection, chain.types, value)
    if standalone and chain.evaluation_sql is not None:
        # Match the first stage's parameter error before reading any report rows.
        first, _ = chain.steps[0]
        _check_bindings(connection, parameters, first.query, f"{_label(first.name)}: ")
        _evaluate_report(connection, chain.evaluation_sql, ordered=not chain.has_coalesce)
    stages = []
    for (step, key_col), evidence in zip(chain.steps, prepared, strict=True):
        try:
            run = _trace_stages(connection, step.query, key_col, parameters, evidence, step.prefix_sql,
                                chain.relations, f"{_label(step.name)}: ")
        except duckdb.Error as err:
            if not chain.has_coalesce:
                raise
            raise type(err)("An isolated trace can evaluate earlier projections on rows the report skipped. "
                            "Run sqlwhy audit --limit 0 for totals.") from None
        if stages:
            if run[0]["after"] != stages[-1]["after"]:
                raise ValueError(f"{_label(step.name)}: source count could not be matched to the previous step.")
            run = run[1:]
        if step.lookup_cte is not None:
            run[0]["lookup_cte"] = step.lookup_cte
        stages.extend({**stage, "cte": step.name} for stage in run)
    return _trace_result(key, value, stages)


def _evaluate_report(connection, statement, ordered):
    # An alias, position or ALL can force a fallible projection on another key.
    # Evaluate the original report before tracing just the requested key.
    try:
        connection.execute(f"SELECT system.main.count(COLUMNS(*)) FROM ({statement}\n) AS report").fetchone()
        return
    except duckdb.Error as err:
        error_type = type(err)
    # Raise outside the handler so even __context__ cannot reveal another row.
    report = "ordered report" if ordered else "report"
    raise error_type(f"The whole {report} must run before one key can be traced. "
                     "It failed. Run the report or sqlwhy audit to see the cause.")


def trace_row(connection, sql: str, key: Key, value) -> dict:
    """Return source, join, and filter evidence for all rows with the source key.

    Use a DuckDB transaction if concurrent writes could change data between CTE steps.
    """
    steps = parse_chain(sql, connection=connection)
    if steps is not None:
        chain = _bind_chain(connection, steps, key)
        return _trace_chain(connection, chain, key, value, _prepare_chain_trace(connection, chain),
                            standalone=True)
    plan = parse_query(sql, connection=connection)
    key_col = _key_columns(plan, key, None if isinstance(key, str) else _columns(connection, plan.base_sql))
    connection.execute(f"EXPLAIN {plan.trace_sql}")
    return _trace(connection, plan, key, key_col, value, _prepare_trace(connection, plan), standalone=True)
