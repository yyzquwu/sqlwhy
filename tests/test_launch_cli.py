from pathlib import Path

import duckdb
import pytest

from sqlwhy.agent import CheckError, run_checks
from sqlwhy.cli import main

ISSUE = "https://github.com/yyzquwu/sqlwhy/issues/new?template=unsupported-sql.yml"
DIFF = "sqlwhy diff BEFORE AFTER --db ... --key ..."


@pytest.fixture
def inputs(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with duckdb.connect() as con:
        con.execute("COPY (SELECT 42 AS id, {'city': 'LA'} AS shipping) TO 'orders.parquet'")
    Path("ok.sql").write_text("SELECT id FROM orders", encoding="utf-8")
    Path("sqlwhy.toml").write_text(
        'version = 1\n[tables]\norders = "orders.parquet"\n'
        '[[checks]]\nname = "First audit"\ntype = "audit"\nsql = "ok.sql"\nkey = "id"\nexpect_rows = 1\n'
        '[[checks]]\nname = "Report grain"\ntype = "audit"\nsql = "report.sql"\nkey = "id"\nexpect_rows = 1\n',
        encoding="utf-8",
    )
    return ["--table", "orders=orders.parquet", "--json"]


def cli_error(args, capsys):
    with pytest.raises(SystemExit) as err:
        main(args)
    output = capsys.readouterr()
    assert err.value.code == 2
    assert output.out == ""
    return output.err


def test_ordered_trace_protects_other_rows_but_audit_and_check_keep_errors(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    Path("t.csv").write_text("id,s\n81001,1\n81002,PRIVATE_BAD\n")
    Path("sqlwhy.toml").write_text(
        'version = 1\n[tables]\nt = "t.csv"\n'
        '[[checks]]\nname = "Report grain"\ntype = "audit"\nsql = "report.sql"\nkey = "id"\nexpect_rows = 1\n'
    )
    inputs = ["--table", "t=t.csv", "--json"]
    report = Path("report.sql")
    sql = "SELECT id, CAST(s AS INT) AS n FROM t WHERE s <> 'PRIVATE_LITERAL'"
    trace = [report.name, *inputs, "--trace", "id=81001"]
    report.write_text(sql)
    assert main(trace) == 0
    capsys.readouterr()
    for args in (["audit", report.name, *inputs, "--key", "id", "--expect-rows", "1"],
                 ["check", "sqlwhy.toml", "--json"]):
        report.write_text(sql)
        native = cli_error(args, capsys).split("\n\nLINE ", 1)[0]
        assert "Conversion Error" in native and "PRIVATE_BAD" in native
        report.write_text(sql + " ORDER BY n")
        assert cli_error(args, capsys).split("\n\nLINE ", 1)[0] == native
    error = cli_error(trace, capsys)
    assert "PRIVATE" not in error and "SELECT" not in error
    assert error.endswith("error: The whole ordered report must run before one key can be traced. "
                          "It failed. Run the report or sqlwhy audit to see the cause.\n")
    report.write_text(sql + " ORDER BY (99)")
    assert "ORDER term out of range" in cli_error(trace, capsys)


def test_top_level_help_lists_and_exemplifies_each_command(capsys):
    with pytest.raises(SystemExit) as err:
        main(["--help"])
    out = capsys.readouterr()
    assert err.value.code == 0 and not out.err
    overview, examples = out.out.split("Examples\n", 1)
    assert "Commands\n" in overview
    for name, meaning, example in (
        ("QUERY.sql", "Trace one source key", "report.sql"),
        ("audit", "Check expected row counts", "audit report.sql"),
        ("diff", "Compare saved outputs", "diff previous_orders current_orders"),
        ("check", "Run a TOML suite", "check sqlwhy.toml"),
        ("demo", "Try a built-in example", "demo cte-audit"),
    ):
        assert any(line.split()[:1] == [name] and meaning in line for line in overview.splitlines())
        assert f"  sqlwhy {example}" in examples


@pytest.mark.parametrize("cmd", ["trace", "audit", "check"])
def test_unsupported_cte_names_clause_and_suggests_diff(cmd, inputs, capsys):
    Path("report.sql").write_text(
        "WITH base AS (SELECT id FROM orders), grouped AS (SELECT id FROM base GROUP BY id) "
        "SELECT id FROM grouped",
        encoding="utf-8",
    )
    if cmd == "check":
        args = ["check", "sqlwhy.toml", "--json"]
    elif cmd == "audit":
        args = ["audit", "report.sql", "--key", "id", "--expect-rows", "1", *inputs]
    else:
        args = ["report.sql", "--trace", "id=42", *inputs]
    err = cli_error(args, capsys)
    context = "Check 'Report grain': " if cmd == "check" else ""
    assert f"{context}CTE 'grouped': SELECT GROUP clauses are unsupported" in err
    assert "tables or views" in err and DIFF in err and ISSUE in err
    assert DIFF + " --value MEASURE" in err
    assert "full group key in both outputs" in err
    assert "Replace MEASURE with each total or column that matters, one check each" in err
    assert "counts rows per key and misses changed totals" in err


@pytest.mark.parametrize(
    ("sql", "message"),
    [
        ("SELECT DISTINCT id FROM orders", "SELECT DISTINCT clauses are unsupported"),
        ("WITH base AS NOT MATERIALIZED (SELECT id FROM orders) SELECT * FROM base", "CTE column lists"),
        (
            "WITH base AS (SELECT id + 1 AS id FROM orders) SELECT * FROM base",
            "CTE 'base': This step requires the source key to be projected directly in SELECT.",
        ),
    ],
)
def test_unsupported_plain_query_cte_header_and_key_projection(sql, message, inputs, capsys):
    Path("report.sql").write_text(sql, encoding="utf-8")
    err = cli_error(["report.sql", "--trace", "id=42", *inputs], capsys)
    assert message in err and DIFF in err and ISSUE in err
    if sql.startswith("SELECT DISTINCT"):
        assert DIFF + "\n" in err
        assert "Nothing besides the key? Omit --value." in err


@pytest.mark.parametrize(
    ("sql", "key", "message"),
    [
        (None, "id=42", "report.sql"),
        (b"\xff", "id=42", "codec can't decode"),
        (b"SELECT id FROM orders", "missing-equals", "expected KEY=VALUE"),
        (b"SELECT id FROM orders", "missing=42", "Binder Error"),
        (b"SELECT id FROM absent", "id=42", "Table with name absent does not exist"),
        (b"SELECT id FROM", "id=42", "Invalid DuckDB SQL"),
        (b"CREATE TABLE example (id INTEGER)", "id=42", "Expected a plain SELECT"),
        (b"SELECT 1; SELECT 2", "id=42", "Expected exactly one SELECT"),
        (b"WITH base AS", "id=42", "CTE 'base': expected AS (SELECT ...)"),
    ],
)
def test_unrelated_trace_errors_omit_fallback(sql, key, message, inputs, capsys):
    if sql is not None:
        Path("report.sql").write_bytes(sql)
    err = cli_error(["report.sql", "--trace", key, *inputs], capsys)
    assert message in err and DIFF not in err and ISSUE not in err


def test_check_runtime_error_keeps_context_without_fallback(inputs, capsys):
    Path("report.sql").write_text("SELECT id FROM absent", encoding="utf-8")
    err = cli_error(["check", "sqlwhy.toml", "--json"], capsys)
    assert "Check 'Report grain': Catalog Error: Table with name absent does not exist" in err
    assert DIFF not in err and ISSUE not in err


@pytest.mark.parametrize("mode", ["trace", "audit", "check"])
@pytest.mark.parametrize(("sql", "diagnostic", "suggest_diff"), [
    ("SELECT ord.id FROM orders o", 'Referenced table "ord" not found', False),
    ("(SELECT o.id FROM orders o)", "Expected a plain SELECT statement", True),
    ("SELECT o.id, shipping.city FROM orders o", 'dotted reference "shipping"."city"', True),
    ("WITH src AS (SELECT id, shipping AS addr FROM orders) SELECT id FROM src WHERE addr.city = 'LA'",
     'Final SELECT: sqlwhy cannot trace the dotted reference "addr"."city"', True),
    ("SELECT id, shipping.zip FROM orders", 'zip', False),
])
def test_qualifiers_and_wrapped_select(mode, sql, diagnostic, suggest_diff, inputs, capsys):
    Path("report.sql").write_text(sql, encoding="utf-8")
    args = {
        "trace": ["report.sql", "--trace", "id=42", *inputs],
        "audit": ["audit", "report.sql", "--key", "id", "--expect-rows", "1", *inputs],
        "check": ["check", "sqlwhy.toml", "--json"],
    }
    err = cli_error(args[mode], capsys)
    assert diagnostic in err
    assert (DIFF in err) == suggest_diff
    assert (ISSUE in err) == suggest_diff


@pytest.mark.parametrize("args, message", [
    (["diff", "a", "b", "--key", "id", "--db", "a.db", "--value", "sales", "--value=region"],
     "one check per measure"),
    (["diff", "a", "b", "--key", "id", "--db", "a.db", "--db", "b.db"], "--db"),
    (["audit", "ok.sql", "--db", "a.db", "--key", "id", "--expect-r", "0", "--expect-rows=1"], "--expect-rows"),
    (["demo", "--expect", "present", "--expect", "removed"], "--expect"),
    (["demo", "--expect-rows", "1", "--expect-rows", "0"], "--expect-rows"),
])
def test_repeated_scalar_options(args, message, capsys):
    err = cli_error(args, capsys)
    assert "specified only once" in err and message in err


def test_distinct_diff_commands_are_labelled(inputs, capsys):
    Path("report.sql").write_text("SELECT DISTINCT id, shipping FROM orders")
    err = cli_error(["report.sql", "--trace", "id=42", *inputs], capsys)
    assert f"Compare a measure:\n  {DIFF} --value MEASURE" in err
    assert f"Only key columns:\n  {DIFF}\n" in err


@pytest.mark.parametrize("joins", [
    "JOIN orders p", "JOIN orders p ON o.id = p.id JOIN orders q", 'JOIN orders p ON o.id = p.id LEFT JOIN "orders" q',
    "JOIN orders p JOIN orders q USING (id)", "INNER JOIN orders p JOIN orders q ON o.id = q.id",
])
def test_missing_join_condition(inputs, capsys, joins):
    Path("report.sql").write_text(f"SELECT o.id FROM orders o {joins}")
    err = cli_error(["audit", "report.sql", "--key", "id", "--expect-rows", "1", *inputs], capsys)
    assert "ON or USING" in err
    assert "CROSS" not in err and "sqlwhy diff" not in err


def test_grouped_mixed_join_recovery(inputs, capsys):
    Path("report.sql").write_text("SELECT id FROM orders o JOIN orders p USING(id) "
                                  "JOIN orders q ON o.id=q.id GROUP BY id")
    err = cli_error(["audit", "report.sql", "--key", "id", "--expect-rows", "1", "--before-group-by", *inputs], capsys)
    assert "Mixed ON and USING" in err and "one join per CTE" not in err
    assert "compare saved outputs with diff" in err


@pytest.mark.parametrize("sql, reason", [
    ("SELECT a.id AS k, r.id AS id FROM a LEFT JOIN r USING(id) WHERE id IS NULL", "other"),
    ("WITH p AS (SELECT id FROM a), q AS (SELECT id FROM r), "
     "j AS (SELECT p.id FROM p JOIN main.q USING(id)) SELECT * FROM j", "cte"),
    ("WITH p AS (SELECT id FROM a), q AS (SELECT x FROM r), "
     "j AS (SELECT p.id FROM p JOIN bridge USING(id) JOIN q USING(x)) SELECT * FROM j", "multiple_joins"),
    ("SELECT id, COALESCE(x, 0) AS m FROM a WHERE m > 0", "other"),
    ("SELECT id FROM a t(x, id) WHERE id > 0", "source"),
    ("WITH p AS (SELECT a.id, r.id FROM a LEFT JOIN r ON a.id = r.id) SELECT id FROM p WHERE id > 0", "key_projection"),
])
def test_diff_without_changing_report(tmp_path, monkeypatch, capsys, sql, reason):
    monkeypatch.chdir(tmp_path)
    with duckdb.connect("data.duckdb") as con:
        con.execute("""
            CREATE TABLE a AS SELECT * FROM (VALUES (1, NULL), (2, 3)) t(id, x);
            CREATE TABLE r AS SELECT 2 AS id, 3 AS x;
            CREATE TABLE q AS SELECT 1 AS id;
            CREATE TABLE bridge AS SELECT 1 AS id, 3 AS x;
        """)
        con.execute(sql).fetchall()
    Path("sqlwhy.toml").write_text(
        'version=1\ndatabase="data.duckdb"\n[[checks]]\nname="Report grain"\ntype="audit"\n'
        'sql="report.sql"\nkey="id"\nexpect_rows=1\n'
    )
    Path("report.sql").write_text(sql)
    err = cli_error(["check", "sqlwhy.toml"], capsys)
    with pytest.raises(CheckError) as failure:
        run_checks("sqlwhy.toml", ["Report grain"])
    assert failure.value.reason == reason
    assert "compare saved outputs with diff" in err
    assert "Ask the owner for a saved-output diff" in failure.value.hint
    if "JOIN" in sql:
        assert "qualify the column" not in err + failure.value.hint
    for unsafe in ("unqualified names", "join the two", "move", "expand", "one join per CTE",
                   "give a direct key", "ask the owner for a direct", "ask the owner for a plain"):
        assert unsafe.lower() not in (err + failure.value.hint).lower()


@pytest.mark.parametrize("sql, flags, advice", [
    ("SELECT id FROM orders JOIN orders p USING (missing)", [], "USING names"),
    ("SELECT id FROM orders JOIN orders p USING ()", [], "USING (k)"),
    ("SELECT id FROM orders", ["--before-group-by"], "GROUP BY"),
])
def test_wrong_input_gets_only_a_correction(inputs, capsys, sql, flags, advice):
    Path("report.sql").write_text(sql)
    err = cli_error(["audit", "report.sql", "--key", "id", "--expect-rows", "1", *flags, *inputs], capsys)
    assert advice in err and "diff" not in err


def test_unknown_key_correction(inputs, capsys):
    Path("report.sql").write_text("WITH t AS (SELECT id FROM orders) SELECT * FROM t")
    err = cli_error(["audit", "report.sql", "--key", "typo", "--expect-rows", "1", *inputs], capsys)
    assert "source name before any rename" in err and "diff" not in err


def test_group_input_tip(inputs):
    Path("report.sql").write_text("SELECT id, count(*) FROM orders GROUP BY id")
    with pytest.raises(CheckError) as failure:
        run_checks("sqlwhy.toml", ["Report grain"])
    assert "before_group_by = true" in failure.value.hint
    with Path("sqlwhy.toml").open("a") as cfg:
        cfg.write("before_group_by = true\n")
    assert run_checks("sqlwhy.toml", ["Report grain"])["failed_checks"] == 0
