"""An ordered trace evaluates the report, then runs the unordered stage SQL."""

import json
import random
from fractions import Fraction

import duckdb
import pytest

from sqlwhy import audit_rows, trace_row
from sqlwhy.cli import main
from sqlwhy.query import UnsupportedSQLShape


@pytest.mark.parametrize("sorts", ["repro", "a", "b", "c", "abc", "abcd"])
def test_sorted_view_does_not_force_other_keys_in_later_stages(tmp_path, capsys, sorts):
    db = tmp_path / "report.duckdb"
    report = tmp_path / "report.sql"
    if sorts == "repro":
        template = """WITH a AS (SELECT t.id, t.g, u.n FROM t JOIN u ON t.g=u.g{a}),
            b AS (SELECT id, g FROM a WHERE id > 0) SELECT id FROM b WHERE g = 1"""
        sorts = "a"
    else:
        template = """WITH a AS (SELECT t.id, t.g, u.n FROM t JOIN u ON t.g=u.g{a}),
            b AS (SELECT id, g, n FROM a WHERE id > 0{b}),
            c AS (SELECT id, g, n FROM b WHERE g > 0{c}) SELECT id FROM c WHERE g = 1{d}"""
    plain = template.format(a="", b="", c="", d="")
    ordered = template.format(**{k: " ORDER BY n" if k in sorts else "" for k in "abcd"})
    with duckdb.connect(str(db)) as con:
        con.execute("""
            CREATE TABLE t AS FROM (VALUES (81001,1),(81001,3),(81002,2)) v(id,g);
            CREATE TABLE codes AS FROM (VALUES (1,'1'),(3,'3'),(2,'PRIVATE_BAD')) v(g,s);
            CREATE VIEW u AS SELECT g, s::INT AS n FROM codes;
        """)
        assert con.execute(ordered).fetchall() == [(81001,)]
        expected = trace_row(con, plain, "id", 81001)
        assert expected["output_rows"] == 1
        assert trace_row(con, ordered, "id", 81001) == expected
        assert audit_rows(con, ordered, "id", 1) == audit_rows(con, plain, "id", 1)
    report.write_text(ordered)
    assert main([str(report), "--db", str(db), "--trace", "id=81001", "--json"]) == 0
    output = capsys.readouterr()
    assert not output.err and "PRIVATE_BAD" not in output.out
    assert json.loads(output.out) == expected


def _outcome(con, operation, sql):
    try:
        return operation(con, sql, "id", 1)
    except (ValueError, duckdb.Error) as err:
        if str(err).startswith("The whole ordered report must run"):
            assert operation is trace_row
            return "full evaluation failed"
        return type(err), getattr(err, "reason", None)

def test_seeded_stage_sql_matches_after_full_evaluation(monkeypatch):
    rng = random.Random(521902)
    calls = []
    execute = duckdb.DuckDBPyConnection.execute

    def record(con, sql, *args):
        calls.append((sql, args))
        return execute(con, sql, *args)

    with duckdb.connect() as con:
        con.execute("""
            SET threads = 1;
            CREATE TABLE t AS FROM (VALUES (1,1),(1,3),(2,2)) v(id,g);
            CREATE TABLE codes AS FROM (VALUES (1,'1'),(3,'3'),(2,'PRIVATE_BAD')) v(g,s);
            CREATE VIEW u AS SELECT g, CAST(s AS INT) n FROM codes;
        """)
        monkeypatch.setattr(duckdb.DuckDBPyConnection, "execute", record)
        for i in range(400):
            newline = rng.choice(["\n", "\r\n", "\r"])
            base = f"""SELECT t.id, t.g, u.n, 'ORDER BY )' AS "order by"
                FROM t JOIN u ON t.g=u.g WHERE ((t.g > -{i + 1})) /* ORDER BY */"""
            template = newline.join([
                "WITH a AS (" + base + " {a}), -- ORDER BY )",
                """b AS (SELECT * FROM a WHERE "order by" = 'ORDER BY )' {b} /* keep */),""",
                "c AS (SELECT id, g, n FROM b WHERE id > 0 {c})",
                "SELECT id FROM c WHERE g = 1 {d}; -- tail",
            ])
            keys = ["((n))", "(1) DESC", "ALL", "g ASC NULLS FIRST, id"]
            selected = rng.sample("abcd", rng.randint(1, 4))
            sorts = {k: "ORDER /* ) */ BY " + rng.choice(keys) if k in selected else "" for k in "abcd"}
            plain = template.format(a="", b="", c="", d="")
            ordered = template.format(**sorts)
            assert execute(con, ordered).fetchall() == execute(con, plain).fetchall() == [(1,)]
            calls.clear()
            expected = trace_row(con, plain, "id", 1)
            evaluation, args = calls.pop()
            assert evaluation.startswith("SELECT system.main.count(COLUMNS(*)) FROM (")
            assert "ORDER /* ) */ BY" not in evaluation and not args
            stages = calls.copy()
            calls.clear()
            assert trace_row(con, ordered, "id", 1) == expected
            evaluation = next(j for j, (sql, _) in enumerate(calls)
                              if sql.startswith("SELECT system.main.count(COLUMNS(*)) FROM ("))
            assert "ORDER /* ) */ BY" in calls[evaluation][0]
            binding = next(j for j, (sql, _) in enumerate(calls) if "ORDER /* ) */ BY" in sql)
            assert calls[binding][0].startswith("DESCRIBE ")
            assert binding < evaluation - 1
            assert calls[evaluation - 1] == ("SELECT ?", ([1],))
            del calls[evaluation - 1:evaluation + 1]
            calls.pop(binding)
            assert calls == stages

            # An earlier invalid key must win even if a later SELECT cannot bind.
            def invalid(sql):
                return sql.replace("t.id,", "t.id+0 AS id,", 1).replace("SELECT id FROM c", "SELECT missing FROM c")

            for operation in (trace_row, audit_rows):
                error = _outcome(con, operation, invalid(plain))
                assert error == (UnsupportedSQLShape, "key_projection")
                assert _outcome(con, operation, invalid(ordered)) == error


@pytest.mark.parametrize("operation", [trace_row, audit_rows])
@pytest.mark.parametrize("template,key,error", [
    ("WITH a AS (SELECT id+0 AS id FROM t{}) SELECT missing FROM a", "id", UnsupportedSQLShape),
    ("WITH a AS (SELECT id+0 AS id, s::INT n FROM t{}) SELECT * FROM a", "id", UnsupportedSQLShape),
    ("WITH a AS (SELECT id, s::INT n FROM t{}) SELECT * FROM a", "missing", ValueError),
    ("SELECT id, s::INT n FROM t{}", "missing", duckdb.BinderException),
])
def test_rejected_key_preserves_transaction(operation, template, key, error):
    with duckdb.connect() as con:
        con.execute("CREATE TABLE t(id INT, s VARCHAR)")
        con.execute("BEGIN")
        con.execute("INSERT INTO t VALUES (1, 'PRIVATE_BAD')")
        for sort in ("", " ORDER BY id"):
            with pytest.raises(error) as failure:
                operation(con, template.format(sort), key, 1)
            if error is UnsupportedSQLShape:
                assert failure.value.reason == "key_projection"
                assert str(failure.value).startswith("CTE 'a':")
            assert con.execute("SELECT id FROM t").fetchall() == [(1,)]
        con.execute("INSERT INTO t VALUES (2, '2')")
        con.execute("COMMIT")
        assert con.execute("SELECT id FROM t ORDER BY id").fetchall() == [(1,), (2,)]


@pytest.mark.parametrize("chain", [False, True])
def test_reject_inexact_target_before_evaluating_report(chain):
    sql = "SELECT id, s::INT n FROM t ORDER BY n"
    if chain:
        sql = f"WITH a AS ({sql}) SELECT * FROM a"
    with duckdb.connect() as con:
        con.execute("CREATE TABLE t AS SELECT 1 id, 'bad' s")
        with pytest.raises(ValueError, match="cannot be represented exactly"):
            trace_row(con, sql, "id", 1.5)


@pytest.mark.parametrize("operation", [trace_row, audit_rows])
def test_ordered_error_pairs(operation):
    with duckdb.connect() as con:
        con.execute("CREATE TABLE t AS SELECT 1 id, 'bad' s")
        for projection in ("id", "id+0 AS id", "id, id", "missing AS id", "id, s::INT n"):
            for final in ("*", "id+1", "missing"):
                template = f"WITH a AS (SELECT {projection} FROM t{{}}) SELECT {final} FROM a"
                plain = _outcome(con, operation, template.format(""))
                ordered = _outcome(con, operation, template.format(" ORDER BY 1"))
                if operation is trace_row and projection == "id, s::INT n" and final == "*":
                    assert ordered == "full evaluation failed"
                else:
                    assert ordered == plain, template


@pytest.mark.parametrize("chain", [False, True])
@pytest.mark.parametrize("kind,target", [
    ("DOUBLE", 10**400),
    ("DOUBLE", duckdb.Value(2**63, duckdb.sqltypes.BIGINT)),
    ("INTEGER", Fraction(1, 2)),
], ids=["huge-int", "overflow-bigint", "fraction"])
def test_unbindable_target_preserves_transaction(chain, kind, target):
    template = "SELECT id, s::INT n FROM t{}"
    if chain:
        template = f"WITH a AS ({template}) SELECT * FROM a"
    with duckdb.connect() as con:
        con.execute(f"CREATE TABLE t(id {kind}, s VARCHAR)")
        con.execute("BEGIN")
        con.execute("INSERT INTO t VALUES (1, 'bad')")
        with pytest.raises(duckdb.Error) as plain:
            trace_row(con, template.format(""), "id", target)
        with pytest.raises(type(plain.value)) as ordered:
            trace_row(con, template.format(" ORDER BY n"), "id", target)
        assert str(ordered.value) == str(plain.value)
        assert con.execute("SELECT id FROM t").fetchall() == [(1,)]
        con.execute("COMMIT")
        assert con.execute("SELECT id FROM t").fetchall() == [(1,)]


@pytest.mark.parametrize("chain", [False, True])
def test_ordered_bind_preserves_typed_parameter(chain, monkeypatch):
    sql = "SELECT id FROM t"
    if chain:
        sql = f"WITH a AS ({sql}) SELECT * FROM a"
    target = duckdb.Value(1, duckdb.sqltypes.BIGINT)
    calls = []
    execute = duckdb.DuckDBPyConnection.execute

    def record(con, statement, *args):
        if args:
            calls.append((statement, args[0]))
        return execute(con, statement, *args)

    with duckdb.connect() as con:
        con.execute("CREATE TABLE t AS SELECT 1::DOUBLE id")
        monkeypatch.setattr(duckdb.DuckDBPyConnection, "execute", record)
        expected = trace_row(con, sql, "id", target)
        assert expected["output_rows"] == 1
        assert all(statement != "SELECT ?" for statement, _ in calls)
        stages = calls.copy()
        calls.clear()
        assert trace_row(con, sql + " ORDER BY id", "id", target) == expected
        assert calls.pop(0) == ("SELECT ?", [target])
        assert calls == stages
        assert all(params[0] is target for _, params in calls)
