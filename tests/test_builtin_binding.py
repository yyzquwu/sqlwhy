import json

import duckdb
import pytest

from sqlwhy import audit_rows, diff_rows, trace_row
from sqlwhy.demo import open_demo, trace_flat_counts
from sqlwhy.files import open_tables
from sqlwhy.query import UnsupportedSQLShape


def _functions(node):
    if isinstance(node, list):
        for child in node:
            yield from _functions(child)
    elif isinstance(node, dict):
        if node.get("function_name"):
            yield node
        for child in node.values():
            yield from _functions(child)


def test_generated_functions_resist_shadowing(tmp_path, monkeypatch):
    # Keep fixture SELECTs function-free so every parsed call belongs to sqlwhy.
    csv = tmp_path / "a.csv"
    parquet = tmp_path / "b.parquet"
    csv.write_text("k,v,t\nA,x,2025-01-01\nA,z,2025-01-01\nB,y,2025-01-02\nC,y,2025-01-03\n,y,2025-01-04\n")
    with duckdb.connect() as con:
        con.execute("COPY (SELECT 'A' k, 'X' v) TO ? (FORMAT PARQUET)", [str(parquet)])

    def run():
        with open_demo("flat-counts") as demo, open_tables([f"a={csv}", f"b={parquet}"]) as con:
            con.execute("CREATE VIEW __sqlwhy_diff AS SELECT k,v,t::TIMESTAMP_NS AS ts FROM a")
            report = """SELECT a.k FROM __sqlwhy_diff a LEFT JOIN b ON a.k = b.k
                        WHERE a.v = 'x' AND a.ts IS NOT NULL"""
            chain = f"WITH __sqlwhy_rows AS ({report}) SELECT k FROM __sqlwhy_rows"
            ordered = f"WITH kept AS ({report} ORDER BY a.v) SELECT k FROM kept ORDER BY k"
            typed = []
            for kind in ("INTEGER", "DECIMAL(8,2)", "DOUBLE"):
                con.execute(f"CREATE OR REPLACE VIEW nums AS SELECT i::{kind} k FROM (VALUES (1), (2), (NULL)) t(i)")
                guarded = "SELECT k FROM nums WHERE k IS NOT NULL AND CAST(k AS INT) > 1"
                typed.extend((
                    trace_row(con, guarded, "k", 1),
                    trace_row(con, guarded, "k", None),
                    audit_rows(con, guarded, "k", 1),
                    diff_rows(con, "nums", "nums", "k"),
                ))
            for kind, target in (("DATE", "-0001-02-28"), ("TIMESTAMP", "-290308-12-21T19:59:05.224192")):
                con.execute(f"CREATE OR REPLACE TABLE events(k {kind})")
                if kind == "TIMESTAMP":
                    con.execute("INSERT INTO events VALUES (system.main.make_timestamp(-9223372036854775808))")
                else:
                    con.execute("INSERT INTO events VALUES (?)", [target])
                con.execute("INSERT INTO events VALUES ('2024-02-29'), (NULL)")
                con.execute("CREATE OR REPLACE VIEW missing AS SELECT k FROM events WHERE false")
                filtered = "SELECT k FROM events WHERE k IS NULL"
                typed.extend((
                    trace_row(con, filtered, "k", target),
                    audit_rows(con, filtered, "k", 1),
                    diff_rows(con, "events", "missing", "k", value="k"),
                ))
            return (
                *typed,
                trace_flat_counts(demo),
                audit_rows(con, "SELECT * FROM a", ["k", "v"], 0),
                diff_rows(con, "__sqlwhy_diff", "b", ["k", "v"]),
                diff_rows(con, "__sqlwhy_diff", "b", "k", value="v"),
                diff_rows(con, "a", "b", "k", limit=2),
                trace_row(con, report, "k", None),
                trace_row(con, report, "k", "A"),
                trace_row(con, "SELECT k FROM a WHERE v IN ('x', 'y') AND t > '2020-01-01'", "k", "A"),
                audit_rows(con, report, "k", 1),
                audit_rows(con, chain, "k", 1),
                trace_row(con, ordered, "k", "A"),
                audit_rows(con, ordered, "k", 1),
            )

    calls = []
    execute = duckdb.DuckDBPyConnection.execute

    def capture(con, sql, *args, **kwargs):
        if sql.startswith("CREATE TABLE") and " AS SELECT " in sql:
            sql_body = sql.split(" AS ", 1)[1]
        else:
            sql_body = sql.strip().removeprefix("EXPLAIN ").removeprefix("DESCRIBE ")
        if sql_body.upper().startswith(("SELECT ", "WITH ")):
            # DuckDB exposes implicit calls too, e.g. count_star and ARRAY's array_agg.
            tree = json.loads(execute(parser, "SELECT json_serialize_sql(?)", [sql_body]).fetchone()[0])
            assert not tree["error"], tree
            calls.extend(_functions(tree))
        return execute(con, sql, *args, **kwargs)

    with duckdb.connect() as parser, monkeypatch.context() as patch:
        patch.setattr(duckdb.DuckDBPyConnection, "execute", capture)
        baseline = run()

    connect = duckdb.connect

    arities = {}
    for call in calls:
        arities.setdefault(call["function_name"], set()).add(len(call["children"]))

    def shadowed(*args, **kwargs):
        con = connect(*args, **kwargs)
        con.execute("SET default_order = 'DESC'")
        con.execute("SET default_null_order = 'NULLS_FIRST'")
        for name, sizes in arities.items():
            body = "TABLE SELECT false" if name.startswith("read_") else "false"
            overloads = []
            for size in sorted(sizes):
                params = ", ".join(f"x{i}" for i in range(size))
                overloads.append(f"({params}) AS {body}")
            con.execute(f'CREATE MACRO "{name}"' + ", ".join(overloads))
        return con

    assert calls
    monkeypatch.setattr(duckdb, "connect", shadowed)
    assert run() == baseline
    assert not [c["function_name"] for c in calls if (c["catalog"], c["schema"]) != ("system", "main")]


def test_view_and_filter_keep_native_macro_resolution():
    with duckdb.connect() as con:
        con.execute("""
            ATTACH ':memory:' AS other;
            CREATE SCHEMA other.alt;
            SET search_path = 'other.alt,main';
            CREATE TABLE other.alt.__sqlwhy_rows AS SELECT 'A' k, 1 i;
            CREATE MACRO other.alt.encode(x) AS 'custom';
            CREATE MACRO other.alt."-"(x,y) AS 42;
            CREATE MACRO other.alt."+"(x,y) AS 42;
            CREATE TEMP MACRO cast_to_type(x,y) AS NULL;
            CREATE VIEW other.alt.__sqlwhy_report AS
                SELECT k, i, encode(k) v FROM __sqlwhy_rows
        """)
        with pytest.raises(UnsupportedSQLShape, match=r'macro "\+"'):
            trace_row(con, "SELECT k FROM __sqlwhy_report WHERE i + 1 = 42", "k", "A")
        sql = "SELECT k FROM __sqlwhy_report WHERE i - 1 = 42 AND v = 'custom'"
        assert con.execute(sql).fetchall() == [("A",)]
        assert trace_row(con, sql, "k", "A")["output_rows"] == 1
        assert audit_rows(con, sql, "k", 1)["violation_count"] == 0
