import json
from decimal import Context, Decimal, ExtendedContext, FloatOperation, Inexact, localcontext

import duckdb
import pytest

from sqlwhy import audit_rows, check_project, diff_rows, trace_row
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
    assert result["target"]["value"] == format(value, "f")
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
    ("INTEGER", 1, duckdb.DoubleValue(1.1)),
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
    assert trace_row(con, SQL, "id", "nan(payload)")["output_rows"] == 1
    assert trace_row(con, SQL, "id", Decimal("1e-999"))["output_rows"] == 2


@pytest.mark.parametrize("kind,stored,target", [
    ("FLOAT", "0.1", 0.1),
    ("FLOAT", 2**24, 2**24 + 1),
    ("FLOAT", 1, 1.00000001),
    ("FLOAT", 0, "1e-60"),
    ("FLOAT", "inf", "1e100"),
    ("DOUBLE", 2**53, 2**53 + 1),
    ("DOUBLE", 1, Decimal("1.00000000000000000001")),
    ("DOUBLE", "inf", "1e999"),
    ("BOOLEAN", True, 2),
])
def test_native_key_cast(con, kind, stored, target):
    con.execute(f"CREATE TABLE t(id {kind})")
    con.execute("INSERT INTO t VALUES (?)", [stored])
    assert trace_row(con, SQL, "id", target)["output_rows"] == 1


@pytest.mark.parametrize("kind", ["FLOAT", "DOUBLE", "DECIMAL(38,38)"])
def test_cli_can_trace_every_printed_numeric_audit_key(tmp_path, capsys, kind):
    db = tmp_path / "keys.duckdb"
    with duckdb.connect(str(db)) as con:
        con.execute(f"CREATE TABLE t(id {kind})")
        if kind == "DECIMAL(38,38)":
            con.execute("INSERT INTO t VALUES ('0.00000000000000000000000000000000000001'), "
                        "('0.01'), ('-0.0000001'), (0), (NULL)")
        else:
            con.execute("INSERT INTO t VALUES (0.1), (9223372036854775808), ('NaN'), ('inf'), ('-inf')")
    query = tmp_path / "report.sql"
    query.write_text(SQL, encoding="utf-8")
    args = [str(query), "--db", str(db)]
    assert main(["audit", *args, "--key", "id", "--expect-rows", "0"]) == 1
    lines = capsys.readouterr().out.splitlines()
    values = [line.split(" = ")[1].split("  [")[0] for line in lines if line.startswith("id = ")]
    assert len(values) == 5
    for value in values:
        assert main([*args, "--trace", f"id={value}", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["output_rows"] == 1


def test_equivalent_decimals_at_maximum_scale(con):
    con.execute("CREATE TABLE t AS SELECT '0.00000000000000000000000000000000000001'::DECIMAL(38,38) AS id")
    with localcontext() as context:
        context.prec = 2
        for value in ["1E-38", "1.0E-38", "1.000000E-38"]:
            assert trace_row(con, SQL, "id", Decimal(value))["output_rows"] == 1
        for value in ["1E+999999999", "1E-999999999"]:
            with pytest.raises((ValueError, duckdb.ConversionException)):
                trace_row(con, SQL, "id", Decimal(value))


@pytest.mark.parametrize("context", [ExtendedContext, Context(prec=2, Emin=-2, Emax=2)])
@pytest.mark.parametrize("text", ["0xff", "0b11111111"])
def test_integer_text_preserves_decimal_context(con, context, text):
    con.execute("CREATE TABLE t AS SELECT 255 AS id")
    with localcontext(context) as caller:
        caller.flags[Inexact] = True
        before = caller.copy()
        assert trace_row(con, SQL, "id", text)["output_rows"] == 1
        assert caller.flags == before.flags
        assert caller.traps == before.traps


def test_decimal_targets_ignore_caller_limits(con):
    con.execute("CREATE TABLE t(id DECIMAL(38,10))")
    con.execute("INSERT INTO t VALUES ('123456789.0000000001'), ('0.0000000001'), (123456789)")
    with localcontext(prec=2, Emin=-2, Emax=2) as caller:
        caller.traps[FloatOperation] = True
        caller.clear_flags()
        for target in ["123456789.0000000001", Decimal("1E-10"), 1e-10, 123456789.0]:
            assert trace_row(con, SQL, "id", target)["output_rows"] == 1
        with pytest.raises(ValueError, match="cannot be represented exactly"):
            trace_row(con, SQL, "id", "123456789.00000000011")
        assert not any(caller.flags.values())


def test_extreme_decimal_zero_stays_compact(con):
    con.execute("CREATE TABLE t AS SELECT 0 AS id")
    result = trace_row(con, SQL, "id", Decimal("0E-10000"))
    assert result["target"]["value"] == "0E-10000"
    assert result["output_rows"] == 1


def test_integer_text_must_pass_duckdb_cast(con):
    con.execute("CREATE TABLE t AS SELECT 0 AS id")
    for text in ["0_0", "0x0", "0b0", "0.0", "_0", "0_", "0__0"]:
        converted = con.execute("SELECT TRY_CAST(? AS INTEGER)", [text]).fetchone()[0]
        if converted is None:
            with pytest.raises(duckdb.ConversionException):
                trace_row(con, SQL, "id", text)
        else:
            assert trace_row(con, SQL, "id", text)["output_rows"] == 1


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


class CustomFloat(float):
    def __repr__(self):
        return f"CustomFloat({float(self)})"


@pytest.mark.parametrize("wrap", [float, CustomFloat, duckdb.DoubleValue, duckdb.FloatValue])
@pytest.mark.parametrize("number,scale", [(1.0, 24), (0.1, 24), (-0.1, 24), (1e22, 15)])
def test_float_selects_exact_decimal_instead_of_binary_cast(con, wrap, number, scale):
    target = wrap(number)
    exact = format(Decimal(repr(number)), "f")
    con.execute(f"CREATE TABLE t(id DECIMAL(38,{scale}))")
    con.execute("INSERT INTO t VALUES (?), (?), (?)", [exact, exact, target])
    assert con.execute("SELECT count(DISTINCT id) FROM t").fetchone() == (2,)
    assert trace_row(con, SQL, "id", target)["output_rows"] == 2


@pytest.mark.parametrize("wrap", [float, CustomFloat, duckdb.DoubleValue, duckdb.FloatValue])
@pytest.mark.parametrize("sign", [1, -1])
@pytest.mark.parametrize("integer,neighbor", [(2**60, 1152921504606847000), (2**53 + 2, 2**53 + 3)])
def test_integral_float_selects_exact_integer_decimal(con, wrap, sign, integer, neighbor):
    integer *= sign
    neighbor *= sign
    con.execute("CREATE TABLE t(id DECIMAL(19,0))")
    con.execute("INSERT INTO t VALUES (?), (?), (?)", [integer, integer, neighbor])
    assert trace_row(con, SQL, "id", wrap(float(integer)))["output_rows"] == 2


def test_nonfinite_float_cannot_target_decimal(con):
    con.execute("CREATE TABLE t(id DECIMAL(38,24))")
    for target in [float("inf"), float("-inf"), float("nan")]:
        with pytest.raises(ValueError, match="cannot be represented exactly"):
            trace_row(con, SQL, "id", target)


def test_cli_decimal_evidence_and_json_keys_are_replayable(tmp_path, capsys):
    db = tmp_path / "keys.duckdb"
    key = "0." + "0" * 37 + "1"
    with duckdb.connect(str(db)) as con:
        con.execute("CREATE TABLE t(id DECIMAL(38,38))")
        con.execute("INSERT INTO t VALUES (?)", [key])
        con.execute("CREATE TABLE empty_keys AS FROM t LIMIT 0")
        reports = [
            trace_row(con, SQL, "id", Decimal("1E-38")),
            audit_rows(con, SQL, "id", 0),
            diff_rows(con, "t", "empty_keys", "id"),
        ]

    query = tmp_path / "report.sql"
    query.write_text(SQL + " WHERE id IS NOT NULL", encoding="utf-8")
    project = tmp_path / "suite.toml"
    project.write_text('''version = 1
database = "keys.duckdb"
[[checks]]
name = "keys"
type = "diff"
before = "t"
after = "empty_keys"
key = "id"
''', encoding="utf-8")
    reports.append(check_project(project))
    for report in reports:
        assert json.dumps(key) in json.dumps(report)

    args = [str(query), "--db", str(db)]
    audit = ["audit", *args, "--key", "id", "--expect-rows", "0"]
    assert main([*audit, "--json"]) == 1
    printed = json.loads(capsys.readouterr().out)["examples"][0]["target"]["value"]
    assert printed == key
    trace = [*args, "--trace", f"id={printed}"]
    diff = ["diff", "t", "empty_keys", "--db", str(db), "--key", "id"]
    for command, code in [(trace, 0), (diff, 1), (["check", str(project)], 1)]:
        for options in [[], ["--json"]]:
            assert main([*command, *options]) == code
            output = capsys.readouterr().out
            assert json.dumps(key) in output
            assert "1E-38" not in output
            if options and command == trace:
                assert json.loads(output)["output_rows"] == 1
