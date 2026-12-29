"""Plan a linear chain of ordinary DuckDB SELECTs without rewriting them."""

from dataclasses import dataclass
from functools import cache

from sqlglot.errors import TokenError
from sqlglot.tokens import TokenType as TT

from .query import Query, UnsupportedSQLShape, _DUCKDB, _FOLD, _bind_using, _check_plus_macro, _with_context, parse_query


@dataclass(frozen=True, slots=True)
class ChainStep:
    name: str | None
    query: Query
    _sql: str
    _prefix_end: int
    _start: int

    @property
    def prefix_sql(self) -> str:
        return self._sql[:self._prefix_end] + "\n" if self._prefix_end else ""

    @property
    def statement_sql(self) -> str:
        return self.prefix_sql + self.query.statement_sql


def _label(name):
    return "Final SELECT" if name is None else f"CTE {name!r}"


def _step(sql, start, end, prefix_end, name, connection, check_plus):
    try:
        prefix = sql[:prefix_end] + "\n" if prefix_end else ""
        query = parse_query(sql[start:end], connection=connection, prefix=prefix, check_plus=check_plus,
                            defer_using=True)
    except ValueError as err:
        raise _with_context(err, f"{_label(name)}: {err}") from err
    return ChainStep(name, query, sql, prefix_end, start)


def trace_sql(steps):
    """Splice only validated SELECT bodies, preserving all CTE delimiters."""
    sql = steps[-1]._sql
    parts = []
    cursor = 0
    for step in steps:
        parts.append(sql[cursor:step._start])
        parts.append(step.query.trace_sql)
        cursor = step._start + len(step.query.sql)
    return "".join(parts)


def _body_end(tokens, start, name):
    depth = 1
    for i in range(start, len(tokens)):
        kind = tokens[i].token_type
        if kind == TT.L_PAREN:
            depth += 1
        elif kind == TT.R_PAREN:
            depth -= 1
            if not depth:
                return i
        elif kind == TT.SEMICOLON:
            raise ValueError(f"{_label(name)}: expected one SELECT body without a semicolon")
    raise ValueError(f"{_label(name)}: missing closing parenthesis")


def _plan(sql, spans, names, connection):
    steps = []
    previous = None
    # Share a successful catalog check only within this report.
    check_plus = cache(_check_plus_macro)
    for span in spans:
        step = _step(sql, *span, connection, check_plus)
        q = step.query
        label = _label(step.name)
        base = q.base_name.translate(_FOLD)
        if previous is None:
            if not q.base_qualified and base in names:
                raise UnsupportedSQLShape(f"{label}: FROM uses CTE name {q.base_name!r}. Qualify the physical table.",
                                          reason="cte")
        elif q.base_qualified or base != previous.translate(_FOLD):
            raise UnsupportedSQLShape(f"{label}: FROM must reference preceding CTE {previous!r}, got {q.base_sql}",
                                      reason="cte")
        for join in q.joins:
            if join.right_qualified or join.right_name.translate(_FOLD) not in names:
                continue
            raise UnsupportedSQLShape(f"{label}: JOIN must use a physical lookup table, got CTE {join.right_name!r}",
                                      reason="cte")
        previous = step.name
        steps.append(step)
    # Resolve physical lookups only after rejecting forward CTE references.
    for step in steps:
        try:
            _bind_using(connection, step.query, step.prefix_sql)
        except UnsupportedSQLShape as err:
            raise _with_context(err, f"{_label(step.name)}: {err}") from err
    return tuple(steps)


def parse_chain(sql: str, *, connection=None) -> tuple[ChainStep, ...] | None:
    """Validate every SELECT and return ordered CTE steps followed by the final SELECT."""
    try:
        tokens = _DUCKDB.tokenize(sql)
    except TokenError as e:
        raise ValueError(f"Invalid DuckDB SQL: {e}") from e
    if not tokens or tokens[0].token_type != TT.WITH:
        return None
    if (len(tokens) > 2 and tokens[1].token_type == TT.RECURSIVE
            and tokens[2].token_type not in (TT.ALIAS, TT.L_PAREN)):
        raise UnsupportedSQLShape(f"{_label(tokens[2].text)}: WITH RECURSIVE is unsupported", reason="cte")

    spans, names = [], set()
    try:
        spans.extend(_spans(sql, tokens, names))
    except ValueError:
        # A malformed or unsupported header must not mask an earlier invalid step.
        _plan(sql, spans, names, connection)
        raise
    return _plan(sql, spans, names, connection)


def _spans(sql, tokens, names):
    i, prefix_end = 1, 0
    while i < len(tokens):
        token = tokens[i]
        name = token.text
        label = _label(name)
        raw = sql[token.start:token.end + 1]
        if not name or (token.token_type != TT.IDENTIFIER
                        and (raw.startswith("$") or not raw.replace("$", "_").isidentifier())):
            raise ValueError(f"{label}: expected a CTE identifier")
        folded = name.translate(_FOLD)
        if folded in names:
            raise ValueError(f"{label}: duplicate CTE name")
        names.add(folded)
        as_body = tokens[i + 1:i + 3]
        if [t.token_type for t in as_body] != [TT.ALIAS, TT.L_PAREN]:
            col_list = as_body and as_body[0].token_type == TT.L_PAREN
            modifier = as_body and as_body[0].token_type == TT.ALIAS and (
                [t.text.upper() for t in tokens[i + 2:i + 4]] in (["MATERIALIZED", "("], ["NOT", "MATERIALIZED"])
            )
            message = f"{label}: expected AS (SELECT ...). CTE column lists and modifiers are unsupported."
            if col_list or modifier:
                raise UnsupportedSQLShape(message, reason="cte")
            raise ValueError(message)
        end = _body_end(tokens, i + 3, name)
        yield as_body[-1].end + 1, tokens[end].start, prefix_end, name
        i = end + 1
        if i == len(tokens):
            raise ValueError(f"{label}: expected a final SELECT")
        prefix_end = tokens[i].start
        if tokens[i].token_type != TT.COMMA:
            yield prefix_end, len(sql), prefix_end, None
            return
        i += 1
    raise ValueError("WITH requires a CTE before the final SELECT")
