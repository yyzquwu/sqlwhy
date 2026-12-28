"""Trace rows identified by a key on a DuckDB SELECT's leftmost table."""

import math
import re
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Context, Decimal, InvalidOperation

import duckdb

from .chain import ChainStep, _label, parse_chain
from .query import _FOLD, Query, UnsupportedSQLShape, _projected_keys, _with_context, needs_native_guard, parse_query

_ID = r'(?:"(?:[^"]|"")+"|[^\W\d][\w$]*)'
_KEY = re.compile(rf"(?:(?P<qual>{_ID})\s*\.\s*)?(?P<col>{_ID})")
_TRUTH = ("TRUE", "FALSE", "UNKNOWN")
_SAMPLE_LIMIT = 3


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
        related = {ident.translate(_FOLD) for ident in (plan.right_alias, plan.right_name) if ident}
        if name != alias and (name != plan.base_name.translate(_FOLD) or name in related):
            raise ValueError(f"The key must refer to the source table ({plan.base_alias}).")
    col = _unquote(col)
    if source_names is not None and col.translate(_FOLD) not in {n.translate(_FOLD) for n in source_names}:
        available = ", ".join(_quote(n) for n in source_names[:8])
        raise ValueError(f"Unknown source key {col!r} on {plan.base_sql}. Use its source name before any rename. "
                         f"Source columns include {available}.")
    return f"{_quote(plan.base_alias)}.{_quote(col)}"


def _cte_name(label: str, plan: Query, relations=()) -> str:
    name = f"__sqlwhy_{label}"
    reserved = {ident.translate(_FOLD) for ident in (plan.base_name, plan.right_name, *relations) if ident}
    while name in reserved:
        name += "_"
    return name


def _columns(connection, relation, prefix=""):
    if relation is None:
        return ()
    return tuple(col[0] for col in connection.execute(f"{prefix}SELECT * FROM {relation} LIMIT 0").description)


def _temporal_sql(col, kind):
    """Format before Python can conflate infinities with finite extrema."""
    day = f"CAST({col} AS DATE)"
    iso = (f"CASE WHEN year({day}) < 0 THEN printf('-%04d', -year({day})) || strftime({day}, '-%m-%d') "
           f"ELSE strftime({day}, '%Y-%m-%d') END")
    if kind == "date":
        return iso
    # The first partial day overflows DuckDB's timestamp formatter. Format
    # the date and clock independently, including all six fractional digits.
    clock = f"CAST({col} AS TIME)"
    fraction = f"(microsecond({clock}) % 1000000)"
    return (f"CASE WHEN isfinite({col}) THEN ({iso}) || 'T' || left(CAST({clock} AS VARCHAR), 8) "
            f"|| CASE WHEN {fraction} = 0 THEN '' ELSE printf('.%06d', {fraction}) END "
            f"ELSE CAST({col} AS VARCHAR) END")


def _sample_columns(connection, plan, prefix):
    if not plan.where_columns:
        return [], {}
    names = ", ".join(plan.where_columns)
    info = connection.execute(f"{prefix}SELECT {names} FROM {plan.base_sql} {plan.join_sql or ''} LIMIT 0").description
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
            samples.append(f"replace(CAST({col} AS VARCHAR), ' ', 'T')")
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


def _scan(plan: Query, key: str, columns: list[str], native_only=False, null_key=False, text_inputs=(),
          prefix="", relations=(), parameter="?") -> tuple[str, int]:
    """Build a single read statement for counts and evidence from one snapshot."""
    rows = _cte_name("rows", plan, relations)
    ctes, stats = [], []
    target = f"cast_to_type({parameter}, {key})"
    key_filter = f"WHERE {key} IS NULL" if null_key else f"WHERE {key} IS NOT DISTINCT FROM {target}"
    args = 1
    if plan.join_sql:
        source = _cte_name("source", plan, relations)
        unmatched = _cte_name("unmatched", plan, relations)
        ctes.extend([
            f"{source} AS (SELECT 1 FROM {plan.base_sql} {key_filter})",
            f"{unmatched} AS (SELECT 1 FROM {plan.base_sql} ANTI JOIN {plan.right_sql}"
            f" ON {plan.on_sql}\n{key_filter})",
        ])
        stats.extend([f"(SELECT count(*) FROM {source})", f"(SELECT count(*) FROM {unmatched})"])
        args += 2

    stats.append("count(*)")
    select, fields = "1", ""
    join = plan.join_sql or ""
    if plan.where_sql and native_only:
        stats.append(f"(SELECT count(*) FROM {plan.base_sql} {join}\n{key_filter} AND ({plan.where_sql}\n))")
        args += 1
    elif plan.where_sql:
        inputs = [f"input{i}" for i in range(len(columns))]
        outcome = f"CAST(({plan.where_sql}\n) AS BOOLEAN)"
        select = ", ".join([outcome, *plan.where_columns]) if inputs else outcome
        fields = f"({', '.join(['outcome', *inputs])})"
        tests = ("TRUE", "FALSE", "NULL")
        stats.extend(f"count(*) FILTER (WHERE outcome IS {test})" for test in tests)
        if inputs:
            # Preserve SQL's collation order, then resolve ties by the original UTF-8 bytes.
            terms = [f"{col} ASC NULLS FIRST" for col in inputs]
            terms.extend(f"encode(input{i}) ASC NULLS FIRST" for i in text_inputs)
            order = ", ".join(terms)
            # Keep native ordering through LIMIT, then format the selected inputs.
            sample = ", ".join(f"{name} := {expr}" for name, expr in zip(inputs, columns, strict=True))
            stats.extend(
                f"(SELECT list(struct_pack({sample}) ORDER BY {order}) FROM (SELECT {', '.join(inputs)} FROM {rows}"
                f" WHERE outcome IS {test} ORDER BY {order} LIMIT {_SAMPLE_LIMIT}) AS sample)"
                for test in tests
            )
    ctes.append(
        f"{rows}{fields} AS (SELECT {select} FROM {plan.base_sql} {join}\n{key_filter})"
    )
    with_sql = f"{prefix}, " if prefix else "WITH "
    return f"{with_sql}{', '.join(ctes)} SELECT {', '.join(stats)} FROM {rows}", 0 if null_key else args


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


def _join_stage(plan: Query, source: int, unmatched: int, joined: int) -> dict:
    left = plan.join_kind == "left"
    preserved = unmatched if left else 0
    removed = unmatched - preserved
    pairs = joined - preserved
    action = "preserved" if left else "removed"
    suffix = " with NULLs on the right" if left else ""
    detail = (
        f"The join produced {pairs} matched pair{'s' if pairs != 1 else ''} "
        f"and {action} {unmatched} unmatched source row{'s' if unmatched != 1 else ''}{suffix}."
    )
    return {
        "stage": "join",
        "clause": plan.join_sql,
        "before": source,
        "after": joined,
        "detail": detail,
        "join_kind": plan.join_kind,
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


_TEMPORAL_PRECISION = {
    "date": 0, "timestamp_s": 0, "timestamp_ms": 3, "timestamp": 6, "timestamp_ns": 9,
    "time": 6, "time_ns": 9, "time with time zone": 6, "timestamp with time zone": 6,
}
_DAY = r"(-?(?:[0-9]{4}|[1-9][0-9]{4,6})-[0-9]{2}-[0-9]{2})"
_CLOCK = r"(?P<clock>(?:[01][0-9]|2[0-3]):[0-5][0-9](?::[0-5][0-9](?:\.(?P<fraction>[0-9]+))?)?)"
_OFFSET = r"(?P<offset>Z|[+-](?:[01][0-9]|2[0-3])(?::?[0-5][0-9](?::[0-5][0-9])?)?)"


@dataclass(frozen=True, slots=True)
class _Timestamp:
    ticks: int
    kind: str
    text: str

    @property
    def sql(self):
        if self.kind == "timestamp_ns":
            return "make_timestamp_ns(?)"
        if self.kind == "timestamp with time zone":
            return "make_timestamptz(?)"
        return "make_timestamp(?)"


def _temporal_parameter(connection, key_type, value):
    kind = key_type.id
    error = f"Trace target cannot be represented exactly as {key_type}."
    if isinstance(value, duckdb.Value):
        value = value.object
    if value is None:
        return None
    zoned = kind.endswith("with time zone")
    clock_only = kind in ("time", "time_ns", "time with time zone")
    if isinstance(value, (datetime, time)) and (value.tzinfo is not None) != zoned:
        raise ValueError(error)
    if isinstance(value, (date, time)):
        # Preserve subclass precision, including pandas' nanosecond suffix.
        value = value.isoformat()
    if not isinstance(value, str):
        raise ValueError(error)
    if not clock_only and value.lower() in ("infinity", "-infinity"):
        return value.lower()

    # Casting and reading back through Python loses sub-microsecond digits.
    # Validate the original fraction before any conversion.
    pattern = rf"(?:{_CLOCK}|24:00(?::00(?:\.0+)?)?)" if clock_only else _DAY
    if kind.startswith("timestamp"):
        pattern += rf"[T ]{_CLOCK}" if zoned else rf"(?:[T ]{_CLOCK})?"
    if zoned:
        pattern += _OFFSET
    match = re.fullmatch(pattern, value)
    if not match or value.startswith("-0000-"):
        raise ValueError(error)
    if not clock_only:
        day = match[1]
        days = connection.execute("SELECT try_cast(? AS DATE) - DATE '1970-01-01'", [day]).fetchone()[0]
        if days is None:
            raise ValueError(error)
        if kind == "date":
            return day

    fraction = (match["fraction"] or "").rstrip("0")
    if len(fraction) > _TEMPORAL_PRECISION[kind]:
        raise ValueError(error)
    offset = match["offset"] if zoned else ""
    if offset == "Z":
        offset = "+00:00"
    if len(offset) == 5:
        offset = offset[:3] + ":" + offset[3:]
    text = (match["clock"] or ("24:00:00" if clock_only else "00:00:00")).split(".")[0]
    if len(text) == 5:
        text += ":00"
    if fraction:
        text += "." + fraction.ljust(9 if len(fraction) > 6 else 6, "0")
    if clock_only:
        if zoned and int(offset[1:3]) > 15:
            raise ValueError(error)
        return text + offset

    # Bind integer epoch ticks. Explicit offsets never consult the session
    # time zone or calendar, and the first partial day needs no timestamp cast.
    clock = time.fromisoformat(text.split(".")[0] + offset)
    seconds = ((days * 24 + clock.hour) * 60 + clock.minute) * 60 + clock.second
    if zoned:
        seconds -= int(clock.utcoffset().total_seconds())
    scale = 9 if kind == "timestamp_ns" else 6
    ticks = seconds * 10**scale + int(fraction.ljust(scale, "0"))
    # DuckDB reserves +/- INT64_MAX for infinity.
    if not -(2**63) <= ticks < 2**63 - 1 or ticks == -(2**63 - 1):
        raise ValueError(error)
    return _Timestamp(ticks, kind, f"{day}T{text}{offset}")


def _key_parameter(connection, key_type, value):
    if key_type.id in _TEMPORAL_PRECISION:
        parameter = _temporal_parameter(connection, key_type, value)
        return parameter, parameter.text if isinstance(parameter, _Timestamp) else parameter
    return _numeric_parameter(connection, key_type, value), value


def _numeric_parameter(connection, key_type, value):
    """Reject rounding onto another fixed-point or integer source key."""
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


def _prepare_trace(connection, plan, key_col, prefix="", *, sample_inputs=True):
    columns, types = _sample_columns(connection, plan, prefix)
    # Count-only callers still need bound types to classify guarded predicates.
    text_inputs = tuple(i for i, kind in enumerate(types.values()) if kind == "VARCHAR")
    return columns, needs_native_guard(plan.where_expr, types), text_inputs, sample_inputs


def _trace_stages(connection, plan, key_col, value, prepared, prefix="", relations=()):
    columns, native_only, text_inputs, sample_inputs = prepared
    statement, args = _scan(plan, key_col, columns if sample_inputs else [],
                            native_only=native_only, null_key=value is None,
                            text_inputs=text_inputs, prefix=prefix, relations=relations,
                            parameter=value.sql if isinstance(value, _Timestamp) else "?")
    if isinstance(value, _Timestamp):
        value = value.ticks
    stats = connection.execute(statement, [value] * args).fetchone()
    source, unmatched, joined, *where = stats if plan.join_sql else (stats[0], 0, *stats)
    stages = [{
        "stage": "source",
        "clause": f"FROM {plan.base_sql}",
        "before": None,
        "after": source,
        "detail": f"Found {source} matching source row{'s' if source != 1 else ''}.",
    }]
    if plan.join_sql:
        stages.append(_join_stage(plan, source, unmatched, joined))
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
        "target": {"key": key, "value": _json(value)},
        "stages": stages,
        "output_rows": output,
    }


def _trace(connection, plan, key, key_col, value, prepared):
    key_type = connection.execute(f"SELECT {key_col} FROM {plan.base_sql} LIMIT 0").description[0][1]
    parameter, value = _key_parameter(connection, key_type, value)
    return _trace_result(key, value, _trace_stages(connection, plan, key_col, parameter, prepared))


@dataclass(frozen=True, slots=True)
class _BoundChain:
    steps: tuple[tuple[ChainStep, str], ...]
    key_type: duckdb.sqltypes.DuckDBPyType
    index: int
    width: int
    relations: tuple[str, ...]


def _bind_chain(connection, steps, key):
    """Track an unambiguous direct key through DuckDB's bound output names."""
    bound = []
    for step in steps:
        plan, prefix = step.query, step.prefix_sql
        try:
            source_names = _columns(connection, plan.base_sql, prefix)
            if bound:
                if len(source_names) != len(report):
                    raise ValueError("could not match source columns to the preceding CTE.")
                # DuckDB may add suffixes to repeated names when binding a CTE as a table.
                key_names = tuple(source_names[i] for i in indices)
                key_col = f"{_quote(plan.base_alias)}.{_quote(key_names[0])}"
            else:
                key_col = _key_column(plan, key, source_names)
                key_name, key_type = connection.execute(
                    f"SELECT {key_col} FROM {plan.base_sql} LIMIT 0"
                ).description[0][:2]
                key_names = (key_name,)
            report = connection.execute(f"DESCRIBE {step.statement_sql}").fetchall()
            indices = _projected_keys(plan, key_names, source_names, _columns(connection, plan.right_sql, prefix),
                                      [column[0] for column in report])
            if any(report[i][1] != str(key_type) for i in indices):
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

    relations = tuple(name for step in steps for name in (step.name, step.query.base_name, step.query.right_name)
                      if name is not None)
    return _BoundChain(tuple(bound), key_type, indices[0], len(report), relations)


def _prepare_chain_trace(connection, chain, *, sample_inputs=True):
    return [_prepare_trace(connection, step.query, key_col, step.prefix_sql, sample_inputs=sample_inputs)
            for step, key_col in chain.steps]


def _trace_chain(connection, chain, key, value, prepared):
    parameter, value = _key_parameter(connection, chain.key_type, value)
    stages = []
    for (step, key_col), evidence in zip(chain.steps, prepared, strict=True):
        try:
            run = _trace_stages(connection, step.query, key_col, parameter, evidence, step.prefix_sql, chain.relations)
        except duckdb.Error as err:
            raise type(err)(f"{_label(step.name)}: {err}") from err
        if stages:
            if run[0]["after"] != stages[-1]["after"]:
                raise ValueError(f"{_label(step.name)}: source count could not be matched to the previous step.")
            run = run[1:]
        stages.extend({**stage, "cte": step.name} for stage in run)
    return _trace_result(key, value, stages)


def trace_row(connection, sql: str, key: str, value) -> dict:
    """Return source, join, and filter evidence for all rows with the source key.

    Use a DuckDB transaction if concurrent writes could change data between CTE steps.
    """
    steps = parse_chain(sql, connection=connection)
    if steps is not None:
        chain = _bind_chain(connection, steps, key)
        return _trace_chain(connection, chain, key, value, _prepare_chain_trace(connection, chain))
    plan = parse_query(sql, connection=connection)
    key_col = _key_column(plan, key)
    connection.execute(f"EXPLAIN {plan.sql}")
    return _trace(connection, plan, key, key_col, value, _prepare_trace(connection, plan, key_col))
