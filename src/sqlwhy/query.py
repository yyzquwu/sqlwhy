"""Validate and extract the supported read-only DuckDB SELECT shape."""

from collections import Counter
from dataclasses import dataclass
from typing import Literal

import duckdb
from sqlglot import Dialect, exp
from sqlglot.errors import ParseError, TokenError
from sqlglot.tokens import TokenType as TT

_DUCKDB = Dialect.get_or_raise("duckdb")
_FOLD = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_SCALARS = (
    exp.Identifier, exp.Column, exp.Literal, exp.Null, exp.Boolean, exp.Paren,
    exp.And, exp.Or, exp.Not, exp.Is, exp.EQ, exp.NEQ, exp.NullSafeEQ, exp.NullSafeNEQ,
    exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Between, exp.In, exp.Like, exp.ILike, exp.Escape,
    exp.Add, exp.Sub, exp.Mul, exp.Div, exp.IntDiv, exp.Mod, exp.Neg,
    exp.Cast, exp.TryCast, exp.DataType,
)
_CAST_TYPES = {
    exp.DType.BOOLEAN, exp.DType.INT, exp.DType.BIGINT, exp.DType.DOUBLE, exp.DType.FLOAT,
    exp.DType.TEXT, exp.DType.VARCHAR, exp.DType.DATE, exp.DType.TIME, exp.DType.TIMESTAMP,
    exp.DType.TIMESTAMPNTZ, exp.DType.TIMESTAMPTZ,
}


class UnsupportedSQLShape(ValueError):
    """The query is outside the SQL shapes that sqlwhy can trace or audit."""

    def __init__(self, *args, reason="other", _hint=None):
        super().__init__(*args)
        self.reason = reason
        self._hint = _hint


class _PlusMacroError(UnsupportedSQLShape):
    message = 'The + operator is unsupported because a DuckDB macro "+" can redefine it.'


def _with_context(err, message):
    if isinstance(err, UnsupportedSQLShape):
        return type(err)(message, reason=err.reason, _hint=err._hint)
    return ValueError(message)


@dataclass(frozen=True, slots=True)
class Join:
    sql: str
    kind: Literal["inner", "left"]
    right_sql: str
    right_alias: str
    right_name: str
    right_qualified: bool
    condition: str
    using: frozenset[str]


@dataclass(frozen=True, slots=True)
class Query:
    sql: str
    statement_sql: str
    projections: tuple[exp.Expr, ...]
    base_sql: str
    base_alias: str
    base_name: str
    joins: tuple[Join, ...]
    where_sql: str | None
    where_columns: tuple[str, ...]
    where_expr: exp.Expr | None
    base_qualified: bool = False
    order_start: int | None = None

    @property
    def join_sql(self):
        return " ".join(join.sql for join in self.joins) or None

    @property
    def join_kind(self):
        return self.joins[0].kind if self.joins else None

    @property
    def right_sql(self):
        return self.joins[0].right_sql if self.joins else None

    @property
    def right_name(self):
        return self.joins[0].right_name if self.joins else None

    @property
    def right_alias(self):
        return self.joins[0].right_alias if self.joins else None

    @property
    def right_qualified(self):
        return bool(self.joins and self.joins[0].right_qualified)

    @property
    def on_sql(self):
        if self.joins and not self.joins[0].using:
            return self.joins[0].condition.removeprefix("ON ")
        return None

    @property
    def trace_sql(self):
        if self.order_start is None:
            return self.sql
        # The validated sort ends at the last statement token. Keep trailing
        # comments and the original line endings outside that span.
        return self.sql[:self.order_start] + self.sql[len(self.statement_sql):]


def _render(node: exp.Expr) -> str:
    return node.sql(dialect="duckdb", identify=True, comments=False)


def _extra(node, allowed):
    return next((k.rstrip("_").upper() for k, v in node.args.items() if v and k not in allowed), None)


def _table(node, clause, tokens):
    if (
        not isinstance(node, exp.Table)
        or any(not isinstance(p, exp.Identifier) or tokens.get(p.meta.get("start")) == TT.STRING
               for p in node.parts)
        or _extra(node, {"this", "db", "catalog", "alias"})
    ):
        raise UnsupportedSQLShape(f"{clause} must name a table without derived sources, readers or table modifiers",
                                  reason="source")
    alias = node.args.get("alias")
    if alias and (not isinstance(alias.this, exp.Identifier) or _extra(alias, {"this"})):
        raise UnsupportedSQLShape(f"{clause} does not support column aliases on a table", reason="source")
    return node


def _column(node, star=False):
    return (isinstance(node, exp.Column) and isinstance(node.this, exp.Star if star else exp.Identifier)
            and not _extra(node, {"this", "table"}))


def _scalar(expr, clause, sql):
    for node in expr.walk():
        if isinstance(node, exp.Column) and not _column(node):
            raise UnsupportedSQLShape(f"{clause} column references may use one source alias as qualifier",
                                      reason="expression")
        if isinstance(node, exp.DataType) and (node.this not in _CAST_TYPES or node.expressions):
            raise UnsupportedSQLShape(f"{clause} only supports simple built-in cast types",
                                      reason="expression")
        if isinstance(node, exp.In) and _extra(node, {"this", "expressions"}):
            raise UnsupportedSQLShape(f"{clause} IN only supports a list of scalar expressions",
                                      reason="expression", _hint="subquery" if node.args.get("query") else None)
        if type(node) in _SCALARS:
            continue
        if isinstance(node, exp.AggFunc):
            raise UnsupportedSQLShape(f"{clause} does not support aggregate functions", reason="aggregate")
        if isinstance(node, exp.Window):
            raise UnsupportedSQLShape(f"{clause} does not support window functions", reason="window_function")
        hint = "subquery" if isinstance(node, (exp.Exists, exp.Subquery)) else None
        if isinstance(node, exp.Func):
            start, end = node.meta.get("start"), node.meta.get("end")
            name = sql[start:end + 1] if start is not None and end is not None else node.sql_name()
            raise UnsupportedSQLShape(f"{clause} does not support the {name.upper()} function",
                                      reason="expression", _hint=hint)
        reason = "aggregate" if isinstance(node, exp.Filter) else "expression"
        raise UnsupportedSQLShape(f"{clause} does not support {type(node).__name__} expressions",
                                  reason=reason, _hint=hint)


def _unparen(node):
    while isinstance(node, exp.Paren):
        node = node.this
    return node


_ON_ERROR = "JOIN ON must compare two columns for equality, with optional AND conditions"
_ON_LIMIT = ("Only one JOIN with ON is supported per SELECT. "
             "Compare saved outputs with diff without rewriting the report.")
_KEEP_COLUMNS = "Keep every column needed by later joins under a unique name."
_WHERE_ALIAS = ("A name in WHERE matches a SELECT alias. If the name is both a column and an alias, "
                "qualify the column in WHERE. For an alias alone, expand it down to source columns.")


def _check_on(node):
    node = _unparen(node)
    if isinstance(node, exp.And):
        _check_on(node.this)
        _check_on(node.expression)
    elif not isinstance(node, exp.EQ) or not all(
        _column(_unparen(op)) for op in (node.this, node.expression)
    ):
        raise UnsupportedSQLShape(_ON_ERROR, reason="join_condition")


def _check_order(order, sql):
    for term in order.expressions:
        key = _unparen(term.this)
        if isinstance(key, exp.Column) and all(isinstance(part, exp.Identifier) for part in key.parts):
            continue
        if isinstance(key, exp.Literal) and key.is_int:
            continue
        if isinstance(key, exp.Var) and key.name.upper() == "ALL" and len(order.expressions) == 1:
            continue
        # Preserve specific reasons for window functions and aggregates.
        _scalar(key, "ORDER BY", sql)
        raise UnsupportedSQLShape("ORDER BY requires columns, aliases, positions or ALL", reason="expression")


def _check_plus_macro(connection):
    # SQLGlot erases unary +, so the AST can mistake a macro call for a direct key.
    # Check all attached catalogs, including temporary macros and overloads.
    if connection.execute("""
        SELECT 1 FROM system.main.duckdb_functions()
        WHERE function_name = '+' AND function_type = 'macro' LIMIT 1
    """).fetchone():
        raise _PlusMacroError(_PlusMacroError.message, reason="expression")


def _group_boundary(stmt, tokens, sql):
    group = stmt.args.get("group")
    if (not group or not group.expressions or group.args.get("all") is not None or _extra(group, {"expressions"})
            or any(isinstance(col, (exp.Rollup, exp.Cube, exp.GroupingSets)) for col in group.expressions)
            or stmt.args.get("having")):
        raise UnsupportedSQLShape("Input audits require a plain final GROUP BY on columns.",
                                  reason="group_by", _hint="group_inputs" if group else "no_group")
    for col in group.expressions:
        if not _column(col):
            _scalar(col, "GROUP BY", sql)
            raise UnsupportedSQLShape("Input audits require GROUP BY on columns.", reason="expression")
    for projection in stmt.expressions:
        expr = projection.unalias()
        if _column(expr):
            continue
        if isinstance(expr, (exp.Sum, exp.Min, exp.Max, exp.Avg, exp.Count)) and not _extra(expr, {"this", "big_int"}):
            if _column(expr.this) or (isinstance(expr, exp.Count) and isinstance(expr.this, exp.Star)
                                      and not _extra(expr.this, set())):
                continue
            # DISTINCT applies inside COUNT only. The input query retains every joined row.
            if isinstance(expr, exp.Count) and isinstance(expr.this, exp.Distinct):
                distinct = expr.this
                if (not _extra(distinct, {"expressions"}) and len(distinct.expressions) == 1
                        and _column(distinct.expressions[0])):
                    continue
        _scalar(expr, "SELECT", sql)
        raise UnsupportedSQLShape("Input audits require columns or simple aggregates.", reason="expression")
    boundaries = [i for i, token in enumerate(tokens) if token.token_type == TT.GROUP_BY]
    if len(boundaries) != 1 or any(t.token_type == TT.PLUS for t in tokens[boundaries[0]:]):
        raise UnsupportedSQLShape("Expected one GROUP BY boundary.", reason="group_by", _hint="group_inputs")
    return boundaries[0]


def _after_table(table, tokens):
    last_end = max(part.meta["end"] for part in table.find_all(exp.Identifier))
    return next((i for i, token in enumerate(tokens) if token.start > last_end), len(tokens))


def _using_syntax(reason="join_condition"):
    return UnsupportedSQLShape("Expected a parenthesized list of plain column names, for example USING (k).",
                               reason=reason, _hint="using_syntax")


def _using_join(join, right, kind, tokens, start, sql):
    # SQLGlot can discard qualifiers in USING. Match every original token
    # before using the identifiers to account for columns hidden by star.
    first = _after_table(right, tokens)
    columns = join.args["using"]
    if (first + 1 >= len(tokens) or tokens[first].token_type != TT.USING
            or tokens[first + 1].token_type != TT.L_PAREN):
        raise _using_syntax()
    end = first + 2
    for index, column in enumerate(columns):
        if (end >= len(tokens) or not isinstance(column, exp.Identifier)
                or column.meta.get("start") != tokens[end].start):
            raise _using_syntax()
        end += 1
        if end < len(tokens) and tokens[end].token_type == TT.COMMA:
            end += 1  # DuckDB also accepts a comma after the last name.
        elif index + 1 < len(columns):
            raise _using_syntax()
    if end >= len(tokens) or tokens[end].token_type != TT.R_PAREN:
        raise _using_syntax()
    clause = sql[tokens[start].start:tokens[end].end + 1]
    condition = sql[tokens[first].start:tokens[end].end + 1]
    using = frozenset(col.name.translate(_FOLD) for col in columns)
    return Join(clause, kind, _render(right), right.alias_or_name, right.name,
                len(right.parts) > 1, condition, using), end + 1


def _lacks_condition(join, tokens):
    if join.method or join.args.get("on") or join.args.get("using") is not None:
        return False
    if join.kind != "CROSS":
        return bool(join.side or join.kind) and join.kind in {"", "INNER", "OUTER"}
    # SQLGlot turns a bare JOIN without a condition into CROSS JOIN.
    if not isinstance(join.this, exp.Table) or not isinstance(join.this.parts[0], exp.Identifier):
        return False
    first = join.this.parts[0].meta["start"]
    before = [t.token_type for t in tokens if t.start < first][-2:]
    return before[-1] == TT.JOIN and before[0] != TT.CROSS


def _join_kind(join, reason):
    if join.method:
        raise UnsupportedSQLShape(f"{join.method} JOIN is unsupported", reason=reason,
                                  _hint="natural" if join.method == "NATURAL" else "join_type")
    if _extra(join, {"this", "side", "kind", "on", "using"}):
        raise UnsupportedSQLShape("JOIN modifiers are unsupported", reason=reason, _hint="join_type")
    # A single comma must reach the right-hand source and alias checks first.
    kind = join.kind
    if (reason == "multiple_joins" and not kind and not join.side
            and not join.args.get("on") and not join.args.get("using")):
        kind = "CROSS"
    if (join.side, kind) in {("", ""), ("", "INNER")}:
        return "inner"
    if (join.side, kind) in {("LEFT", ""), ("LEFT", "OUTER")}:
        return "left"
    name = " ".join(part for part in (join.side, kind, "JOIN") if part)
    raise UnsupportedSQLShape(f"{name} is unsupported. Only INNER JOIN and LEFT JOIN are supported",
                              reason=reason, _hint="right" if join.side == "RIGHT" else "join_type")


def _bind_using(connection, plan, prefix):
    if connection is None or not plan.joins or not plan.joins[0].using:
        return
    try:
        connection.execute(f"DESCRIBE {prefix}SELECT * FROM {plan.base_sql} {plan.join_sql}")
    except duckdb.BinderException as err:
        raise UnsupportedSQLShape(f"{err} Check the USING names and comparison types on both sides.",
                                  reason="join_condition", _hint="using") from err


def _identity_alias(expressions, name, tokens):
    column = expressions[0]
    if len(expressions) != 1 or not _column(column) or column.name.translate(_FOLD) != name:
        raise UnsupportedSQLShape(_WHERE_ALIAS, _hint="where_alias")
    # SQLGlot drops unary +, including inside parentheses.
    start = column.parts[0].meta["start"]
    previous = next(t for t in reversed(tokens) if t.start < start and t.token_type != TT.L_PAREN)
    if previous.token_type == TT.PLUS:
        raise UnsupportedSQLShape(_WHERE_ALIAS, _hint="where_alias")
    return column


def _check_where_aliases(connection, prefix, plan, columns, table_names):
    # Bind without SELECT aliases. DuckDB accepts the projected column grouped by
    # the bare name only when both bind to the same column, even across USING.
    source = f"FROM {plan.base_sql} {plan.join_sql or ''}"
    try:
        # A bare table alias can also bind to the entire row as a STRUCT.
        possible_rows = table_names.intersection(c.name.translate(_FOLD) for c in columns)
        if possible_rows:
            fields = connection.execute(f"DESCRIBE {prefix}SELECT * {source}").fetchall()
            if possible_rows.difference(row[0].translate(_FOLD) for row in fields):
                raise UnsupportedSQLShape(_WHERE_ALIAS, _hint="where_alias")
        for column in columns:
            connection.execute(f"DESCRIBE {prefix}SELECT {_render(column)} "
                               f"{source} GROUP BY {_render(column.this)}")
    except duckdb.Error:
        try:
            connection.execute(f"DESCRIBE {prefix}SELECT 1 {source}")
        except duckdb.Error:
            return  # An earlier step or this join is wrong. Binding the report names it.
        raise UnsupportedSQLShape(_WHERE_ALIAS, _hint="where_alias") from None


def parse_query(sql: str, *, connection=None, prefix="", check_plus=_check_plus_macro,
                before_group_by=False, defer_using=False) -> Query:
    """Extract one SELECT while preserving the original join and filter semantics."""
    try:
        tokens = _DUCKDB.tokenize(sql)
        if tokens and tokens[-1].token_type == TT.SEMICOLON:
            tokens.pop()
        if not tokens or any(t.token_type == TT.SEMICOLON for t in tokens):
            raise ValueError("Expected exactly one SELECT statement")
        stmt, = _DUCKDB.parser().parse(tokens, sql)
    except ParseError as e:
        raise ValueError(f"Invalid DuckDB SQL: {e.errors[0]['description']}") from e
    except TokenError as e:
        raise ValueError(f"Invalid DuckDB SQL: {e}") from e

    if connection is not None and any(t.token_type == TT.PLUS for t in tokens):
        check_plus(connection)

    if isinstance(stmt, exp.SetOperation):
        raise UnsupportedSQLShape("SELECT set operations are unsupported", reason="set_operation")
    if isinstance(stmt, exp.Select) and stmt.args.get("with_"):
        if before_group_by:
            raise UnsupportedSQLShape("--before-group-by requires a single SELECT without WITH.", reason="cte")
        raise UnsupportedSQLShape("SELECT WITH clauses are unsupported", reason="cte")
    if not isinstance(stmt, exp.Select):
        error_type = UnsupportedSQLShape if isinstance(stmt, (exp.Query, exp.Values)) else ValueError
        raise error_type("Expected a plain SELECT statement")
    if tokens[0].token_type != TT.SELECT:
        raise UnsupportedSQLShape("Expected a plain SELECT statement")
    allowed = {"from_", "joins", "expressions", "where"}
    allowed.update({"group", "having"} if before_group_by else {"order"})
    extra = _extra(stmt, allowed)
    if extra:
        if extra == "QUALIFY":
            grouped = before_group_by and stmt.args.get("group")
            boundary = "GROUP BY" if grouped else "window functions"
            flag = " without --before-group-by" if before_group_by else ""
            advice = f"Check a separate query before {boundary}{flag}."
            raise UnsupportedSQLShape(f"QUALIFY is unsupported. {advice} This checks input rows only, not ranks.",
                                      _hint="qualify_group" if grouped else "qualify")
        reason = {"DISTINCT": "distinct", "GROUP": "group_by", "WINDOWS": "window_function"}.get(extra, "other")
        limited = extra == "OFFSET" or (extra == "LIMIT" and isinstance(stmt.args["limit"], exp.Limit))
        hint = "limit" if limited else None
        if before_group_by and not stmt.args.get("group") and not limited and extra != "DISTINCT":
            hint = "no_group"
        raise UnsupportedSQLShape(f"SELECT {extra} clauses are unsupported", reason=reason, _hint=hint)
    group_start = _group_boundary(stmt, tokens, sql) if before_group_by else None
    src = stmt.args.get("from_")
    if not src or _extra(src, {"this"}):
        raise UnsupportedSQLShape("SELECT must have one base table in FROM", reason="source")

    token_types = {t.start: t.token_type for t in tokens}
    base = _table(src.this, "FROM", token_types)
    joins = stmt.args.get("joins", [])
    has_using = any(join.args.get("using") for join in joins)
    # Unsupported join types keep their 2.3 codes. The hint names the type.
    join_reason = "join_condition" if has_using else "join_type"
    if len(joins) > 1:
        join_reason = "multiple_joins"
    if any(join.args.get("using") == [] for join in joins):
        raise _using_syntax(join_reason)
    start = _after_table(base, tokens)
    # A single LEFT or INNER JOIN must reach the right-hand source checks first.
    if any(_lacks_condition(join, tokens) and (len(joins) > 1 or join.kind == "CROSS") for join in joins):
        raise UnsupportedSQLShape("JOIN needs ON or USING.", reason=join_reason, _hint="missing_condition")
    kinds = [_join_kind(join, join_reason) for join in joins]
    if len(joins) > 1 and not has_using:
        split = ("Alternatively, check a separate ungrouped query with one join per CTE without --before-group-by."
                 if before_group_by else "Alternatively, put one join per CTE.")
        raise UnsupportedSQLShape(f"{_ON_LIMIT} {split} {_KEEP_COLUMNS}", reason="multiple_joins")
    if len(joins) > 1 and not all(join.args.get("using") for join in joins):
        advice = ("Diff saved totals, or check a separate ungrouped query with one join per CTE without --before-group-by."
                  if before_group_by else "Use one join per CTE.")
        raise UnsupportedSQLShape(f"Mixed joins can leave ambiguous USING columns. {advice}",
                                  reason="multiple_joins", _hint="mixed")
    parsed = []
    names = {base.alias_or_name.translate(_FOLD)}
    for join, kind in zip(joins, kinds, strict=True):
        right = _table(join.this, "JOIN", token_types)
        alias = right.alias_or_name.translate(_FOLD)
        if alias in names:
            raise ValueError("JOIN sources must have different aliases")
        names.add(alias)
        if join.args.get("using"):
            step, start = _using_join(join, right, kind, tokens, start, sql)
            parsed.append(step)
            continue
        if join.args.get("on") is None:
            if tokens[start].token_type == TT.COMMA:
                raise UnsupportedSQLShape("CROSS JOIN is unsupported. Only INNER JOIN and LEFT JOIN are supported",
                                          reason="join_type")
            raise UnsupportedSQLShape(_ON_ERROR, reason="join_type")
        start = _after_table(right, tokens)
        _check_on(join.args["on"])

    if not stmt.expressions:
        raise ValueError("SELECT must have a projection")
    aliases = {}
    for proj in stmt.expressions:
        expr = proj
        if isinstance(proj, exp.Alias):
            aliases.setdefault(proj.alias.translate(_FOLD), []).append(_unparen(proj.this))
            expr = proj.this
        if before_group_by:
            continue  # Already validated. Keep aliases for the WHERE guard.
        star = expr if isinstance(expr, exp.Star) else expr.this if isinstance(expr, exp.Column) else None
        if proj is expr and isinstance(star, exp.Star):
            if _extra(star, set()):
                raise UnsupportedSQLShape("SELECT wildcard modifiers are unsupported")
            if expr is not star and not _column(expr, star=True):
                raise UnsupportedSQLShape("SELECT wildcards may use one source alias as qualifier")
        else:
            _scalar(expr, "SELECT", sql)

    where = stmt.args.get("where")
    where_columns = ()
    identities = []
    if where:
        _scalar(where.this, "WHERE", sql)
        cols = list(where.find_all(exp.Column, bfs=False))
        for name in {c.name.translate(_FOLD) for c in cols if not c.table} & aliases.keys():
            identities.append(_identity_alias(aliases[name], name, tokens))
        where_columns = tuple(dict.fromkeys(map(_render, cols)))

    order = stmt.args.get("order")
    if order:
        _check_order(order, sql)

    # A two-part name can bind to a STRUCT field or a table alias. Ask DuckDB
    # only after validating the SELECT, and use DESCRIBE so no rows are read.
    for col in stmt.find_all(exp.Column):
        # Sort keys stay in the original report and are bound only by DuckDB.
        if order and col.find_ancestor(exp.Order) is order:
            continue
        if col.table and col.table.translate(_FOLD) not in names:
            if connection is not None:
                try:
                    connection.execute(f"DESCRIBE {prefix}{sql[:tokens[-1].end + 1]}")
                except duckdb.Error as err:
                    raise ValueError(str(err)) from err
            raise UnsupportedSQLShape(f"sqlwhy cannot trace the dotted reference {_render(col)} in this query.")

    # SQLGlot can normalize DuckDB syntax with different semantics, such as IN lists.
    end = group_start if before_group_by else next(
        (i for i in range(start, len(tokens)) if tokens[i].token_type == TT.ORDER_BY), len(tokens))
    # SQLGlot drops unary plus. DuckDB treats +1 as a constant, not a position.
    if any(t.token_type == TT.PLUS for t in tokens[end:]):
        raise UnsupportedSQLShape("ORDER BY does not support unary plus", reason="expression")
    stop = next((i for i in range(start, end)
                 if tokens[i].token_type == TT.WHERE and tokens[i - 1].token_type != TT.DOT), end)
    if parsed:
        if start != stop:
            raise _using_syntax()
    elif joins:
        on_sql = sql[tokens[start + 1].start:tokens[stop - 1].end + 1]
        right_sql = _render(right)
        parsed.append(Join(f"{kind.upper()} JOIN {right_sql} ON {on_sql}", kind, right_sql,
                           right.alias_or_name, right.name, len(right.parts) > 1, f"ON {on_sql}", frozenset()))
    where_sql = sql[tokens[stop + 1].start:tokens[end - 1].end + 1] if where else None
    plan = Query(
        sql=sql, statement_sql=sql[:tokens[-1].end + 1], projections=tuple(stmt.expressions),
        order_start=tokens[end].start if order else None,
        base_sql=_render(base), base_alias=base.alias_or_name, base_name=base.name,
        joins=tuple(parsed),
        where_sql=where_sql, where_columns=where_columns, where_expr=where.this if where else None,
        base_qualified=len(base.parts) > 1,
    )
    # The agent's GROUP BY eligibility probe cannot verify these bindings.
    if identities and before_group_by and connection is None:
        raise UnsupportedSQLShape(_WHERE_ALIAS, _hint="where_alias")
    # Ordered traces reparse the already bound query without a connection.
    if identities and connection is not None:
        _check_where_aliases(connection, prefix, plan, identities, names)
    if not defer_using:
        _bind_using(connection, plan, prefix)
    return plan


def projected_key(plan: Query, key_name: str, source_names, right_names, output_names) -> int:
    """Find the first unambiguous direct projection of the left-source key."""
    return _projected_keys(plan, (key_name,), source_names, right_names, output_names)[0]


def _projected_keys(plan: Query, key_names, source_names, right_names, output_names) -> tuple[int, ...]:
    keys = {name.translate(_FOLD) for name in key_names}
    base = plan.base_alias.translate(_FOLD)
    origins = []
    for proj in plan.projections:
        expr = _unparen(proj.this if isinstance(proj, exp.Alias) else proj)
        if isinstance(expr, exp.Star):
            origins.extend(name.translate(_FOLD) in keys for name in source_names)
            # A virtual rowid participates in USING but has no star slot.
            # DuckDB emits the first visible member of each merged group.
            visible = {name.translate(_FOLD) for name in source_names}
            for join, columns in zip(plan.joins, right_names, strict=True):
                for name in columns:
                    folded = name.translate(_FOLD)
                    if folded not in join.using or folded not in visible:
                        origins.append(False)
                    visible.add(folded)
        elif isinstance(expr, exp.Column) and isinstance(expr.this, exp.Star):
            if expr.table.translate(_FOLD) == base:
                origins.extend(name.translate(_FOLD) in keys for name in source_names)
            else:
                for join, columns in zip(plan.joins, right_names, strict=True):
                    if join.right_alias.translate(_FOLD) == expr.table.translate(_FOLD):
                        origins.extend(False for _ in columns)
        else:
            origins.append(isinstance(expr, exp.Column) and expr.name.translate(_FOLD) in keys
                           and (not expr.table or expr.table.translate(_FOLD) == base))

    if len(origins) != len(output_names):
        raise ValueError("Audit could not determine the report's projected columns.")
    matches = [i for i, is_key in enumerate(origins) if is_key]
    if not matches:
        raise UnsupportedSQLShape("Audit requires the source key to be projected directly in SELECT.",
                                  reason="key_projection")
    names = [name.translate(_FOLD) for name in output_names]
    counts = Counter(names)
    unique = tuple(i for i in matches if counts[names[i]] == 1)
    if not unique:
        raise UnsupportedSQLShape("Audit found an ambiguous projected source key. Give a direct key projection a unique name.",
                                  reason="key_projection")
    return unique


def needs_native_guard(expr, types):
    """Only project compound filters when their atoms require no fallible operation."""
    if expr is None or expr.find(exp.And, exp.Or, exp.Between, exp.In) is None:
        return False

    def family(node):
        if isinstance(node, exp.Column):
            kind = types.get(_render(node))
            if kind in {"TINYINT", "SMALLINT", "INTEGER", "BIGINT", "FLOAT", "DOUBLE"}:
                return "number"
            return kind
        if isinstance(node, exp.Literal):
            return "VARCHAR" if node.is_string else "number"
        if isinstance(node, exp.Boolean):
            return "BOOLEAN"
        return None

    def safe(node):
        node = _unparen(node)
        if isinstance(node, (exp.And, exp.Or)):
            return safe(node.this) and safe(node.expression)
        if isinstance(node, exp.Not):
            return safe(node.this)
        if isinstance(node, exp.Is) and isinstance(node.expression, exp.Null):
            return isinstance(node.this, exp.Column)
        if isinstance(node, (exp.Between, exp.In)):
            options = [node.args["low"], node.args["high"]] if isinstance(node, exp.Between) else node.expressions
            left = family(node.this)
            return left in {"BOOLEAN", "VARCHAR", "number"} and all(
                isinstance(item, exp.Null) or family(item) == left for item in options
            )
        if isinstance(node, (exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE)):
            left = family(node.this)
            return left in {"BOOLEAN", "VARCHAR", "number"} and left == family(node.expression)
        return family(node) == "BOOLEAN"

    return not safe(expr)
