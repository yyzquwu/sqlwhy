import json

import duckdb
import pytest

from sqlwhy import audit_rows, check_project
from sqlwhy.agent import list_checks, run_checks
from sqlwhy.cli import main
from sqlwhy.query import UnsupportedSQLShape


@pytest.fixture
def db():
    with duckdb.connect() as con:
        con.execute("CREATE TABLE a AS SELECT * FROM (VALUES (1, 10), (2, 10), (NULL, 20)) t(id, g)")
        con.execute("CREATE TABLE b AS SELECT * FROM (VALUES (1, true), (1, true)) t(fk, ok)")
        yield con


def test_input_counts_and_stages(db):
    sql = """SELECT g, sum(a.id) AS revenue, count(*) AS n
             FROM a LEFT JOIN b ON a.id=b.fk WHERE ok -- GROUP BY
             GROUP BY g;"""
    with pytest.raises(UnsupportedSQLShape):
        audit_rows(db, sql, "id", 1)
    report = audit_rows(db, sql, "id", 1, before_group_by=True)
    assert report["input_rows"] == 2 and "report_rows" not in report
    assert report["violation_count"] == 3
    assert [[s["after"] for s in t["stages"]] for t in report["examples"]] == [
        [1, 1, 0], [1, 2, 2], [1, 1, 0]
    ]


@pytest.mark.parametrize("sql", [
    "select id from a", "select g from a group by all", "select g from a group by rollup(g)",
    "select g from a group by cube(g)", "select g from a group by grouping sets ((g),())",
    "select g from a group by g having count(*)>1", "select count(distinct id+1) from a group by g",
    "select count(distinct (id,g)) from a group by g", "select sum(distinct id) from a group by g",
    "select count(distinct id) filter(where g=10) from a group by g",
    "select sum(id) filter(where id>0) from a group by g",
    "select row_number() over () from a group by g",
    "with x as (select g from a group by g) select * from x",
    "with x as (select * from a) select g from x group by g",
    "select g from a group by g order by g", "select g from a group by g limit 1",
    "select g from a group by g; select 1", "select g as x from a where x>0 group by g",
])
def test_refuse_uncertain_inputs(db, sql):
    with pytest.raises(ValueError):
        audit_rows(db, sql, "id", 1, before_group_by=True)


def test_count_distinct_keeps_duplicates_and_nulls_in_inputs(db):
    inputs = "FROM a LEFT JOIN b ON a.id = b.fk WHERE a.g > 0"
    sql = f"SELECT g, COUNT(DISTINCT a.id) AS n, COUNT(*) AS rows_in {inputs} GROUP BY g"
    assert sorted(db.sql(sql).fetchall()) == [(10, 2, 3), (20, 0, 1)]
    expected = db.sql(f"SELECT a.id, COUNT(*) {inputs} GROUP BY a.id").fetchall()
    result = audit_rows(db, sql, "a.id", 1, before_group_by=True)
    assert result["input_rows"] == sum(n for _, n in expected) == 4
    assert result["violation_count"] == sum(n != 1 for _, n in expected) == 1
    assert result["examples"][0]["output_rows"] == 2
    with pytest.raises(UnsupportedSQLShape):
        audit_rows(db, sql, "a.id", 1)
    with pytest.raises(duckdb.Error):
        audit_rows(db, sql.replace("DISTINCT a.id", "DISTINCT missing"), "a.id", 1, before_group_by=True)


def test_same_counts_can_hide_different_totals(db):
    reports = ["select g, sum(id) from a group by g", "select g, sum(g) from a group by g"]
    assert db.sql(reports[0]).fetchall() != db.sql(reports[1]).fetchall()
    for sql in reports:
        result = audit_rows(db, sql, "id", 1, before_group_by=True)
        assert result["violation_count"] == 0
        assert "Excludes totals" in result["scope"]


def test_whole_report_must_run(db):
    with pytest.raises(duckdb.Error):
        audit_rows(db, "select id, sum(g) from a group by g", "id", 1, before_group_by=True)
    db.execute("create view v as select id, cast('bad' as int) as amount from a")
    with pytest.raises(duckdb.Error):
        audit_rows(db, "select sum(amount) from v group by id", "id", 1, 0, before_group_by=True)


def test_scope_on_pass(tmp_path, capsys):
    csv = tmp_path / "a.csv"
    csv.write_text("id,g\n1,10\n2,10\n")
    sql = tmp_path / "q.sql"
    sql.write_text("select g, count(*) from a group by g")
    project = tmp_path / "suite.toml"
    project.write_text('''version=1
[tables]
a="a.csv"
[[checks]]
name="sales"
type="audit"
sql="q.sql"
key="id"
expect_rows=1
before_group_by=true
''')
    args = ["audit", str(sql), "--table", f"a={csv}", "--key", "id", "--expect-rows", "1", "--before-group-by"]
    assert main(args + ["--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    scope = result["scope"]
    assert all(term in scope for term in ("GROUP BY", "only", "totals", "HAVING", "grouped rows"))
    assert result["input_rows"] == 2
    for call in (args, ["check", str(project)], ["check", str(project), "--markdown"]):
        assert main(call) == 0
        assert scope in capsys.readouterr().out
    assert list_checks(project)["checks"][0]["scope"] == scope
    for run in (check_project, run_checks):
        row = run(project)["checks"][0]
        assert row["passed"] and row["scope"] == scope
        assert row["result"]["input_rows"] == 2
    project.write_text(project.read_text().replace("=true", '="true"'))
    with pytest.raises(ValueError):
        check_project(project)


def test_group_flag_requires_full_spelling():
    from sqlwhy.cli import _parser

    parser = _parser("audit")
    args = ["q.sql", "--db", "a.db", "--key", "id", "--expect-r", "1"]
    assert parser.parse_args(args + ["--before-group-by"]).before_group_by
    for short in ("--b", "--before-group-b"):
        with pytest.raises(SystemExit) as error:
            parser.parse_args(args + [short])
        assert error.value.code == 2


def test_column_named_distinct_in_filter():
    with duckdb.connect() as con:
        con.execute('CREATE TABLE a AS SELECT 1 AS id, 2 AS "distinct"')
        for col in ("id", "+id"):
            sql = f"SELECT id, count(DISTINCT {col}) FROM a WHERE a.distinct + 1 > 0 GROUP BY id"
            assert audit_rows(con, sql, "id", 1, before_group_by=True)["violation_count"] == 0
