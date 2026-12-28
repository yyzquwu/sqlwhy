from decimal import Decimal

import duckdb
import pytest

from sqlwhy import audit_rows, trace_row
from sqlwhy.cli import main


@pytest.fixture
def con():
    with duckdb.connect() as connection:
        yield connection


SQL = "SELECT id FROM t"
CHAIN = "WITH items AS (SELECT id FROM t) SELECT id FROM items WHERE id IS NOT NULL"


@pytest.mark.parametrize("sql", [SQL, CHAIN])
def test_trace_source_decimal_without_double_rounding(con, sql):
    con.execute("CREATE TABLE t AS SELECT '0.01'::DECIMAL(38,38) AS id")
    value = con.execute(SQL).fetchone()[0]
    result = trace_row(con, sql, "id", value)
    assert result["target"]["value"] == str(value)
    assert result["status"] == "present"
    assert result["output_rows"] == 1


@pytest.mark.parametrize("sql", [SQL, CHAIN])
def test_audit_replays_distinct_decimal_examples(con, sql):
    con.execute("CREATE TABLE t(id DECIMAL(38,38))")
    con.execute("INSERT INTO t VALUES ('0.01'), ('0.01'), ('0.01000000000000000000000000000000000001')")
    result = audit_rows(con, sql, "id", 0)
    assert result["violation_count"] == 2
    assert [(e["target"]["value"], e["output_rows"]) for e in result["examples"]] == [
        ("0.01000000000000000000000000000000000000", 2),
        ("0.01000000000000000000000000000000000001", 1),
    ]


@pytest.mark.parametrize("kind,stored,target", [
    ("UINTEGER", 1, 1.1),
    ("INTEGER", 1, Decimal("1.1")),
    ("INTEGER", 1, "1.00000000000000000001"),
    ("DECIMAL(6,2)", "1.23", 1.234),
    ("DECIMAL(6,2)", "1.23", Decimal("1.234")),
    ("DECIMAL(6,2)", "1.23", "1234e-3"),
    ("DECIMAL(38,38)", "0." + "0" * 37 + "1", True),
    ("FLOAT", 2**24, 2**24 + 1),
    ("FLOAT", 1, 1.00000001),
    ("FLOAT", 0, "1e-60"),
    ("FLOAT", "inf", "1e100"),
    ("DOUBLE", 2**53, 2**53 + 1),
    ("DOUBLE", 1, Decimal("1.00000000000000000001")),
    ("DOUBLE", "inf", "1e999"),
    ("BOOLEAN", True, 2),
])
def test_lossy_target_cannot_select_another_key(con, kind, stored, target):
    con.execute(f"CREATE TABLE t(id {kind})")
    con.execute("INSERT INTO t VALUES (?)", [stored])
    with pytest.raises(ValueError, match="cannot be represented exactly"):
        trace_row(con, SQL, "id", target)


@pytest.mark.parametrize("sql", [SQL, CHAIN])
def test_integer_target_must_be_integral(con, sql):
    con.execute("CREATE TABLE t AS SELECT 1 AS id")
    for target in [True, 1, 1.0, Decimal("1.00"), "1.0"]:
        assert trace_row(con, sql, "id", target)["output_rows"] == 1
    assert trace_row(con, sql, "id", 2.0)["status"] == "source_absent"
    with pytest.raises(ValueError, match="cannot be represented exactly"):
        trace_row(con, sql, "id", 1.1)


@pytest.mark.parametrize("kind", ["FLOAT", "DOUBLE"])
def test_nonfinite_keys_and_signed_zero(con, kind):
    con.execute(f"CREATE TABLE t(id {kind})")
    con.execute("INSERT INTO t VALUES (0), ('-0'), ('NaN'), ('inf'), ('-inf')")
    for target in [-0.0, Decimal("-0"), "0.0", False]:
        assert trace_row(con, SQL, "id", target)["output_rows"] == 2
    for text in ["NaN", "Infinity", "-Infinity"]:
        for target in [float(text), Decimal(text), text]:
            assert trace_row(con, SQL, "id", target)["output_rows"] == 1
    with pytest.raises(ValueError, match="cannot be represented exactly"):
        trace_row(con, SQL, "id", Decimal("1e-999"))


def test_cli_rejects_fractional_integer_target(tmp_path, capsys):
    db = tmp_path / "keys.duckdb"
    with duckdb.connect(str(db)) as con:
        con.execute("CREATE TABLE t AS SELECT 1 AS id")
    query = tmp_path / "report.sql"
    query.write_text(SQL, encoding="utf-8")
    with pytest.raises(SystemExit) as error:
        main([str(query), "--db", str(db), "--trace", "id=1.1", "--json"])
    assert error.value.code == 2
    output = capsys.readouterr()
    assert not output.out
    assert "cannot be represented exactly" in output.err
