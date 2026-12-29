import duckdb
import pytest

from sqlwhy import audit_rows, check_project, trace_row
from sqlwhy.agent import CheckError, run_checks
from sqlwhy.query import UnsupportedSQLShape

SETUP = """
    CREATE TABLE orders AS SELECT * FROM (VALUES (1), (2)) t(id);
    CREATE TABLE payments AS SELECT * FROM (VALUES (1, 1), (1, 2)) t(oid, n);
"""
MACRO = 'CREATE MACRO "+"(x) AS row_number() OVER (ORDER BY x)::INT'
REPORT = "SELECT +o.id AS k FROM orders o JOIN payments p ON o.id = p.oid ORDER BY k"


@pytest.mark.parametrize("sql", [
    REPORT,
    "SELECT o.id, +o.id AS n FROM orders o",
    "SELECT o.id FROM orders o JOIN payments p ON +o.id = p.oid",
    "SELECT o.id FROM orders o WHERE +o.id > 0",
    "WITH a AS (SELECT +o.id AS k FROM orders o) SELECT k FROM a",
    "WITH a AS (SELECT o.id FROM orders o) SELECT +id FROM a",
])
@pytest.mark.parametrize("run", [audit_rows, trace_row])
def test_plus_macro_is_unsupported(run, sql):
    with duckdb.connect() as con:
        con.execute(SETUP)
        con.execute(MACRO)
        with pytest.raises(UnsupportedSQLShape, match=r'macro "\+"') as error:
            run(con, sql, "o.id", 1)
        assert error.value.reason == "expression"


def test_builtin_plus_and_temporary_macro():
    with duckdb.connect() as con:
        con.execute(SETUP)
        assert audit_rows(con, REPORT, "o.id", 1)["violation_count"] == 2
        assert trace_row(con, REPORT, "o.id", 1)["output_rows"] == 2
        con.execute('CREATE TEMP MACRO "+"(x) AS x')
        with pytest.raises(UnsupportedSQLShape, match=r'macro "\+"'):
            audit_rows(con, REPORT, "o.id", 1)
        literal = """SELECT id AS "+" FROM orders WHERE '+' = '+' /* + */"""
        assert audit_rows(con, literal, "id", 1)["violation_count"] == 0


@pytest.mark.parametrize("run, error", [(check_project, UnsupportedSQLShape), (run_checks, CheckError)])
def test_saved_plus_macro_cannot_pass_suite_or_agent(tmp_path, run, error):
    with duckdb.connect(str(tmp_path / "orders.duckdb")) as con:
        con.execute(SETUP)
        con.execute(MACRO)
        assert con.execute(REPORT).fetchall() == [(1,), (2,)]
    (tmp_path / "report.sql").write_text(REPORT)
    project = tmp_path / "suite.toml"
    project.write_text("""version = 1
database = "orders.duckdb"
[[checks]]
name = "orders"
type = "audit"
sql = "report.sql"
key = "o.id"
expect_rows = 1
""")
    with pytest.raises(error, match=r'macro "\+"') as failure:
        run(project, limit=0)
    assert failure.value.reason == "expression"


@pytest.mark.parametrize("run", [trace_row, audit_rows])
def test_plus_lookup_once_per_report(monkeypatch, run):
    sql = "WITH a AS (SELECT +id AS k FROM orders ORDER BY k) SELECT +k AS k FROM a"
    execute = duckdb.DuckDBPyConnection.execute
    lookups = []

    def record(con, statement, *args):
        if "duckdb_functions()" in statement:
            lookups.append(statement)
        return execute(con, statement, *args)

    with duckdb.connect() as con:
        con.execute(SETUP)
        monkeypatch.setattr(duckdb.DuckDBPyConnection, "execute", record)
        run(con, sql, "id", 1)
        assert len(lookups) == 1
        con.execute("ATTACH ':memory:' AS other")
        con.execute('CREATE MACRO other.main."+"(x, y) AS x')
        with pytest.raises(UnsupportedSQLShape, match=r'macro "\+"'):
            run(con, sql, "id", 1)
        assert len(lookups) == 2
