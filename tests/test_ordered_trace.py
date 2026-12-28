"""An ordered trace evaluates the report, then runs the unordered stage SQL."""

import json
import random

import duckdb
import pytest

from sqlwhy import audit_rows, trace_row
from sqlwhy.cli import main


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
            stages = calls.copy()
            calls.clear()
            assert trace_row(con, ordered, "id", 1) == expected
            assert calls[1][0].startswith("SELECT system.main.count(COLUMNS(*)) FROM (")
            assert "ORDER /* ) */ BY" in calls[1][0]
            assert calls[2:] == stages
