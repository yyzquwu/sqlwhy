"""Trace scans can encounter values from outside the requested key."""

import traceback

import duckdb
import pytest

from sqlwhy import audit_rows, trace_row


@pytest.fixture
def con():
    with duckdb.connect() as db:
        db.execute("CREATE TABLE t AS FROM (VALUES (1, '2'), (2, 'PRIVATE_BAD')) v(id, s)")
        yield db


def check_error(error, stage, reason="Conversion error"):
    assert str(error) == (
        f"{reason} in {stage} trace, which may have read other rows. "
        "Check that the target fits the key type or run the step separately. "
        "If the report runs, use sqlwhy audit --limit 0 for totals."
    )
    assert error.__cause__ is error.__context__ is None
    assert "PRIVATE_BAD" not in "".join(traceback.format_exception(error))


def test_direct_csv(con, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    con.execute("""
        COPY (SELECT i id, IF(i=90000, 'PRIVATE_BAD', '1') s FROM range(100000) t(i))
        TO 'items.csv' (HEADER)
    """)
    with pytest.raises(duckdb.ConversionException) as failure:
        trace_row(con, 'SELECT id FROM "items.csv" x WHERE s > 0', "id", 1)
    check_error(failure.value, "WHERE")


@pytest.mark.parametrize("source", ["view", "relation"])
def test_sample_input_before_key_filter(con, source):
    query = "SELECT id, s::INT n FROM t OFFSET 0"
    if source == "view":
        con.execute(f"CREATE VIEW items AS {query}")
    else:
        con.execute("SET python_scan_all_frames=true")
        items = con.sql(query)  # DuckDB finds this relation by name.
    with pytest.raises(duckdb.ConversionException) as failure:
        trace_row(con, "SELECT id FROM items WHERE n > 0", "id", 1)
    check_error(failure.value, "WHERE")


def test_generated_key(con):
    con.execute("""
        SET VARIABLE enabled = false;
        CREATE TABLE g(s VARCHAR, id INT GENERATED ALWAYS AS (IF(getvariable('enabled'), s::INT, 0)));
        INSERT INTO g SELECT s FROM t;
        SET VARIABLE enabled = true;
    """)
    with pytest.raises(duckdb.ConversionException) as failure:
        trace_row(con, "SELECT id FROM g", "id", 2)
    check_error(failure.value, "source")


def test_same_name_in_another_schema(con):
    sql = "SELECT id FROM t WHERE s::INT > 0"
    for ddl in ["", "CREATE SCHEMA other; CREATE VIEW other.t AS SELECT 1 id"]:
        if ddl:
            con.execute(ddl)
        with pytest.raises(duckdb.ConversionException) as failure:
            trace_row(con, sql, "id", 2)
        check_error(failure.value, "WHERE")
    with pytest.raises(duckdb.ConversionException, match="PRIVATE_BAD"):
        audit_rows(con, sql, "id", 1)
    with pytest.raises(duckdb.BinderException, match="missing_column"):
        trace_row(con, "SELECT id FROM t WHERE missing_column > 0", "id", 1)


def test_cte_metadata_does_not_run_filter(con):
    con.execute("SET disabled_optimizers='filter_pushdown'")
    sql = "WITH a AS (SELECT id, s FROM t WHERE s::INT > 0) SELECT id FROM a WHERE id=1"
    with pytest.raises(duckdb.ConversionException) as failure:
        trace_row(con, sql, "id", 1)
    check_error(failure.value, "Final SELECT: WHERE")


def test_audit_example(con):
    sql = "WITH a AS (SELECT id FROM t WHERE s::INT > 0) SELECT id FROM a WHERE id=1"
    assert audit_rows(con, sql, "id", 1, limit=0)["violation_count"] == 1
    with pytest.raises(duckdb.ConversionException) as failure:
        audit_rows(con, sql, "id", 1)
    check_error(failure.value, "CTE 'a': WHERE")


def test_interrupted_scan(con, monkeypatch):
    execute = duckdb.DuckDBPyConnection.execute

    def interrupt(db, sql, *args, **kwargs):
        if sql.startswith("WITH __sqlwhy_rows"):
            raise duckdb.InterruptException("PRIVATE_BAD")
        return execute(db, sql, *args, **kwargs)

    monkeypatch.setattr(duckdb.DuckDBPyConnection, "execute", interrupt)
    with pytest.raises(duckdb.InterruptException) as failure:
        trace_row(con, "SELECT id FROM t", "id", 1)
    check_error(failure.value, "source", "Interruption")


def test_memory_limit(con):
    con.execute("SET threads=1; SET memory_limit='1MB'")
    with pytest.raises(duckdb.OutOfMemoryException) as failure:
        trace_row(con, "SELECT id FROM t WHERE id > 0", "id", 1)
    check_error(failure.value, "WHERE", "Out of memory")


@pytest.mark.parametrize("view", [False, True])
def test_absent_key_does_not_force_lookup_cast(con, view):
    con.execute("CREATE TABLE orders(k INT); CREATE TABLE lookup AS SELECT 'bad' AS j")
    sql = "SELECT o.k FROM orders o LEFT JOIN lookup l ON o.k = l.j"
    if view:
        con.execute(f"CREATE VIEW joined AS {sql}")
        sql = "SELECT k FROM joined"
    assert trace_row(con, sql, "k", 2)["status"] == "source_absent"


@pytest.mark.parametrize("replay", [False, True])
def test_removed_key_does_not_force_lookup_cast(con, replay):
    con.execute("CREATE TABLE lookup AS SELECT 'bad' AS j")
    join = "SELECT a.id FROM a LEFT JOIN lookup l ON a.id = l.j"
    sql = "WITH a AS (SELECT id FROM t WHERE id IS NULL)"
    sql += f", b AS ({join}) SELECT id FROM b" if replay else f" {join}"
    assert audit_rows(con, sql, "id", 1, limit=0)["violation_count"] == 2
    trace = trace_row(con, sql, "id", 1)
    assert trace["status"] == "removed"
    assert audit_rows(con, sql, "id", 1, limit=1)["examples"] == [trace]


@pytest.mark.parametrize("kind, value", [("DATE", "2020-01-01"), ("UUID", "00000000-0000-0000-0000-000000000001")])
def test_invalid_target_advice(con, kind, value):
    con.execute(f"CREATE TABLE keyed(id {kind})")
    con.execute("INSERT INTO keyed VALUES (?)", [value])
    target = "PRIVATE_BAD"
    with pytest.raises(duckdb.ConversionException) as failure:
        trace_row(con, "SELECT id FROM keyed", "id", target)
    if kind == "DATE":
        assert str(failure.value) == (
            "Trace target cannot be converted to DATE. Check that the target fits the key type."
        )
        assert failure.value.__cause__ is failure.value.__context__ is None
        assert target not in "".join(traceback.format_exception(failure.value))
    else:
        check_error(failure.value, "source")


@pytest.mark.parametrize("sql, stage", [
    ("SELECT id FROM t WHERE s::INT > 0 AND id=81001 ORDER BY id", "WHERE"),
    ("WITH a AS (SELECT id, s FROM t WHERE s::INT > 0 AND id > 0) "
     "SELECT id FROM a WHERE id=81001", "CTE 'a': WHERE"),
    ("WITH a AS (SELECT id, s FROM t WHERE s::INT > 0 AND id > 0 ORDER BY id) "
     "SELECT id FROM a WHERE id=81001", "CTE 'a': WHERE"),
])
def test_stage_failure_after_successful_report(con, sql, stage):
    con.execute("UPDATE t SET id=id+81000")
    assert con.execute(sql).fetchall() == [(81001,)]
    assert audit_rows(con, sql, "id", 0, limit=0)["violation_count"] == 1
    with pytest.raises(duckdb.ConversionException) as failure:
        trace_row(con, sql, "id", "81001")
    check_error(failure.value, stage)
    with pytest.raises(duckdb.ConversionException) as failure:
        audit_rows(con, sql, "id", 0)
    check_error(failure.value, stage)


@pytest.mark.parametrize("target", ["2024-02-30", "not-a-date", ""])
@pytest.mark.parametrize("tail", ["WHERE i=1", "JOIN t ON i=id", "JOIN t ON i=id WHERE i=1"])
@pytest.mark.parametrize("columns", ["d DATE, i INT", "i INT, d DATE"])
def test_invalid_date_target_is_not_a_clause_error(con, target, tail, columns):
    con.execute(f"CREATE TABLE events({columns})")
    con.execute("INSERT INTO events(d,i) VALUES ('2024-02-29',1)")
    sql = f"SELECT d FROM events {tail}"
    assert trace_row(con, sql, "d", "2024-02-29 00:00")["status"] == "present"
    with pytest.raises(ValueError, match="exactly as DATE"):
        trace_row(con, sql, "d", "2024-02-29 12:00")
    with pytest.raises(duckdb.ConversionException, match="Trace target.*DATE") as failure:
        trace_row(con, sql, "d", target)
    assert failure.value.__context__ is None
    assert not any(word in str(failure.value) for word in ("JOIN", "WHERE", "2024-02-30", "not-a-date"))


@pytest.mark.parametrize("chain", [False, True])
@pytest.mark.parametrize("sql", [
    "SELECT d FROM events WHERE s::DATE > d",
    "SELECT d, s::DATE FROM events WHERE d > '2024-02-29'",
])
def test_failed_report_cannot_explain_a_missing_date(con, chain, sql):
    con.execute("""CREATE TABLE events AS FROM (VALUES
        (DATE '2024-02-29', '2024-02-29'), (DATE '2024-03-01', 'PRIVATE_BAD')) v(d,s)""")
    if chain:
        sql = f"WITH a AS ({sql}) SELECT * FROM a"
    with pytest.raises(duckdb.ConversionException):
        con.execute(sql).fetchall()
    with pytest.raises(duckdb.ConversionException, match="report") as failure:
        trace_row(con, sql, "d", "2024-02-29")
    assert "PRIVATE_BAD" not in str(failure.value)
    assert failure.value.__cause__ is failure.value.__context__ is None


@pytest.mark.parametrize("tail", ["WHERE d = 'PRIVATE_BAD'", "JOIN t ON d = s"])
def test_bad_date_in_report_is_not_a_target_error(con, tail):
    con.execute("CREATE TABLE events AS SELECT DATE '2024-02-29' d")
    sql = f"SELECT d FROM events {tail}"
    with pytest.raises(duckdb.ConversionException):
        con.execute(sql).fetchall()
    with pytest.raises(duckdb.ConversionException) as failure:
        trace_row(con, sql, "d", "2024-02-29")
    check_error(failure.value, tail.split()[0])
