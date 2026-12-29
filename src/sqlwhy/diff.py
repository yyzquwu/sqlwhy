"""Compare the multiplicity of each key in two saved DuckDB relations."""
import re

from .audit import _BIGINT_MAX
from .engine import Key, _ID, _KEY_TYPES, _json, _parts, _quote, _temporal_sql, _unquote
from .query import _FOLD


def _diff_scope(result):
    if result.get("changed_keys") == 0 and "modified_keys" not in result:
        return "Only rows per key were counted. Values were not compared."
    return ""


def _relation(name):
    if not isinstance(name, str) or not re.fullmatch(rf"{_ID}(?:\s*\.\s*{_ID}){{0,2}}", name.strip()):
        raise ValueError("Use a table or view name, optionally qualified by schema or catalog.")
    return ".".join(_quote(_unquote(part)) for part in re.findall(_ID, name.strip()))


def _column(columns, name, role):
    if not isinstance(name, str) or not name:
        raise ValueError(f"Use a {role} column name.")
    for col, kind, *_ in columns:
        if col.translate(_FOLD) == name.translate(_FOLD):
            if kind.id not in _KEY_TYPES:
                raise ValueError(f"Unsupported diff {role} type {kind} for {name!r}.")
            ident = _quote(col)
            # Use a common binary order independent of either relation's text collation.
            return (f"system.main.encode({ident})" if kind.id == "varchar" else ident), kind
    raise ValueError(f"Unknown {role} {name!r}.")


def _display(col, kind):
    if kind.id in ("date", "timestamp"):
        return _temporal_sql(col, kind.id)
    return f"system.main.decode({col})" if kind.id == "varchar" else col


def diff_rows(connection, before: str, after: str, key: Key, *, after_key=None, value=None, limit=5) -> dict:
    """Compare saved outputs with value="MEASURE" for grouped totals.

    Include the full group key in both outputs (list or tuple for multiple columns).
    Replace MEASURE with each total or column that matters, one check each.
    Omit value if the outputs hold nothing besides the key.
    A key-only diff counts rows per key and misses changed totals.
    """
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
        raise ValueError("limit must be a nonnegative integer.")
    left, right = _relation(before), _relation(after)
    lc = connection.execute(f"SELECT * FROM {left} LIMIT 0").description
    rc = connection.execute(f"SELECT * FROM {right} LIMIT 0").description
    baseline = _parts(key)
    candidate = baseline if after_key is None else _parts(after_key)
    if len(baseline) != len(candidate):
        raise ValueError("Supply one after_key column per key column, in the same order.")
    for names in (baseline, candidate):
        if len({name.translate(_FOLD) for name in names}) != len(names):
            raise ValueError("Use each diff key column only once.")
    keys, left_parts, right_parts, displays = [], [], [], []
    for i, (old, new) in enumerate(zip(baseline, candidate, strict=True)):
        lk, lt = _column(lc, old, "key")
        rk, rt = _column(rc, new, "key")
        if lt != rt or str(lt) != str(rt):
            raise ValueError(f"Diff key types must match: {lt} in {before}, {rt} in {after}.")
        alias = f"k{i}"
        keys.append(alias)
        left_parts.append(f"{lk} AS {alias}")
        right_parts.append(rk)
        displays.append(_display(alias, lt))
    order = ", ".join(f"{k} ASC NULLS FIRST" for k in keys)
    key_group = ", ".join(keys)
    counts = "__sqlwhy_diff"
    # Avoid shadowing a supplied table when it appears inside the generated CTE.
    while _quote(counts) in (left.lower(), right.lower()):
        counts += "_"
    display = displays[0] if len(keys) == 1 else f"system.main.row({', '.join(displays)})"
    left_cols, right_cols = ", ".join(left_parts), ", ".join(right_parts)
    group = key_group
    extra = ""
    if value is not None:
        lv, lvt = _column(lc, value, "value")
        rv, rvt = _column(rc, value, "value")
        if lvt != rvt or str(lvt) != str(rvt):
            raise ValueError(f"Diff value types must match: {lvt} in {before}, {rvt} in {after}.")
        left_cols += f", {lv} AS v"
        right_cols += f", {rv}"
        group += ", v"
    grouped = f"""
        SELECT {group}, system.main.count(*) FILTER (WHERE old) AS b, system.main.count(*) FILTER (WHERE NOT old) AS a
        FROM (SELECT {left_cols}, true AS old FROM {left}
              UNION ALL SELECT {right_cols}, false FROM {right}) AS inputs
        GROUP BY {group}
    """
    changed = "b <> a"
    values_only = "false"
    if value is not None:
        v = _display("v", lvt)
        record = f"system.main.struct_pack(value := {v}, before_rows := b, after_rows := a)"
        witness = f"system.main.first({record} ORDER BY v ASC NULLS FIRST)"
        grouped = f"""SELECT {key_group}, system.main.sum(b) AS b, system.main.sum(a) AS a, system.main.bool_or(b <> a) AS different,
                        {witness} FILTER (WHERE b > a) AS lost,
                        {witness} FILTER (WHERE a > b) AS gained
                      FROM ({grouped}) AS bins GROUP BY {key_group}"""
        changed, values_only = "different", "b = a AND different"
        extra = ", decreased_value := lost, increased_value := gained"
    # ARRAY(SELECT ...) would introduce unqualified array_agg and list_value calls.
    result = connection.execute(f"""
        WITH {counts} AS ({grouped})
        SELECT coalesce(system.main.sum(b), 0), coalesce(system.main.sum(a), 0),
               system.main.count(*) FILTER (WHERE b = 0), system.main.count(*) FILTER (WHERE a = 0),
               system.main.count(*) FILTER (WHERE b > 0 AND a > b), system.main.count(*) FILTER (WHERE a > 0 AND a < b),
               system.main.count(*) FILTER (WHERE {values_only}),
               (SELECT system.main.list(
                    system.main.struct_pack(key := {display}, before_rows := b, after_rows := a{extra})
                    ORDER BY {order})
                FROM (SELECT * FROM {counts} WHERE {changed} ORDER BY {order} LIMIT ?))
        FROM {counts}
    """, [min(limit, _BIGINT_MAX)]).fetchone()
    b, a, added, removed, increased, decreased, modified, examples = result
    report = {
        "before_rows": b, "after_rows": a, "added_keys": added, "removed_keys": removed,
        "increased_keys": increased, "decreased_keys": decreased,
        "changed_keys": added + removed + increased + decreased + modified, "examples": _json(examples or []),
    }
    if value is not None:
        report.update(value_column=value, modified_keys=modified)
    return report
