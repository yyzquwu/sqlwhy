import json
import random
from datetime import date, datetime, time, timezone

import duckdb
import pytest

from sqlwhy import audit_rows, diff_rows, trace_row
from sqlwhy.agent import run_checks
from sqlwhy.cli import main


@pytest.fixture
def con():
    with duckdb.connect() as connection:
        yield connection


@pytest.mark.parametrize("kind,values", [
    ("DATE", ["-5877641-06-25", "-0001-12-31", "0000-02-29", date.min, date.max, "5881580-07-10"]),
    ("TIMESTAMP", [datetime.min, datetime(2024, 2, 29, 0, 0, 0, 1), datetime.max,
                   "294247-01-10T04:00:54.775806"]),
])
def test_native_order_and_exact_replay(con, kind, values):
    con.execute(f"CREATE TABLE t(k {kind})")
    con.execute("INSERT INTO t VALUES (NULL), ('-infinity'), ('infinity')")
    for value in values:
        con.execute("INSERT INTO t VALUES (?)", [str(value)])
    targets = [None, "-infinity", *values, "infinity"]
    if kind == "TIMESTAMP":
        con.execute("INSERT INTO t VALUES (make_timestamp(-9223372036854775808)), (make_timestamp(-9223372036854775806))")
        # INT64_MIN sorts immediately before DuckDB's -infinity sentinel.
        targets.insert(1, "-290308-12-21T19:59:05.224192")
        targets.insert(3, "-290308-12-21T19:59:05.224194")
    expected = [v.isoformat() if isinstance(v, date) else v for v in targets]
    sql = "WITH x AS (SELECT k FROM t) SELECT k FROM x WHERE k IS NULL"
    result = audit_rows(con, sql, "k", 2, limit=20)
    assert [e["target"]["value"] for e in result["examples"]] == expected
    for target, example in zip(targets, result["examples"], strict=True):
        assert trace_row(con, sql, "k", target) == example
        assert example["stages"][-1]["samples"][0]["inputs"]['"k"'] == example["target"]["value"]
    con.execute("CREATE VIEW empty_t AS SELECT * FROM t WHERE false")
    diff = diff_rows(con, "t", "empty_t", "k", value="k", limit=20)
    assert [e["key"] for e in diff["examples"]] == expected
    assert [e["decreased_value"]["value"] for e in diff["examples"]] == expected


@pytest.mark.parametrize("kind,bad", [
    ("DATE", ["2024-02-29 12:00:00", datetime(2024, 2, 29, 0, 0, 1),
              "2024-02-29T00:00:00.0000001", "2024/2/29 0:0:0 UTC", "2024-02-29+00",
              "2024-02-29T00:00:00Z", datetime(2024, 2, 29, tzinfo=timezone.utc)]),
    ("DATE", ["2024-02-29١", "2024-02-29 00:00:00.000000.1"]),
    ("TIMESTAMP", ["2024-02-29T12:34:56.1234561", "2024-02-29 00:00:00.١",
                   "2024-02-29 00:00:00.123456.1", "2024-02-29 00:00:00.1+01:00:00.0000001"]),
])
def test_lossy_target(con, kind, bad):
    con.execute(f"CREATE TABLE t(k {kind})")
    key_type = con.sql("SELECT k FROM t").types[0]
    for target in bad:
        with pytest.raises(ValueError, match=f"represented exactly as {key_type}[.] Compare saved outputs with diff"):
            trace_row(con, "SELECT k FROM t", "k", target)


@pytest.mark.parametrize("kind", ["DATE", "TIMESTAMP"])
@pytest.mark.parametrize("chain", [False, True])
def test_ordered_temporal_target_errors(con, kind, chain):
    con.execute(f"CREATE TABLE t AS SELECT '2024-02-29'::{kind} k")
    sql = "SELECT k FROM t ORDER BY k"
    if chain:
        sql = f"WITH events AS ({sql}) SELECT k FROM events"
    with pytest.raises(ValueError, match=f"represented exactly as {kind}[.] Compare saved outputs with diff"):
        trace_row(con, sql, "k", "2024-02-29T00:00:00.0000001")
    with pytest.raises(duckdb.ConversionException, match="Check that the target fits the key type") as exc:
        trace_row(con, sql, "k", "2024-02-30")
    assert "2024-02-30" not in str(exc.value)
    assert exc.value.__context__ is None


@pytest.mark.parametrize("kind,targets", [
    ("DATE", ["2024-2-29", "2024/02/29", "0001-01-01 (BC)", "2024-02-29T00:00:00",
              " 2024-02-29 ", datetime(2024, 2, 29), "epoch"]),
    ("TIMESTAMP", ["2024-02-29 24:00", "epoch", "2024-02-29 12:00:00 UTC",
                   "2024-02-29 00:00:00.0000000", date(2024, 2, 29)]),
    ("TIME", ["12:34:5", " 12:34:56 "]),
    ("TIMETZ", ["12:34:00", time(12, 34), "12:34:00+05:30:15", "12:34:00+0530:15"]),
    ("TIMESTAMPTZ", ["2024-02-29 12:00:00 Europe/Berlin", "2024-02-29 12:00:00 UTC",
                     "2024-02-29 12:00:00", datetime(2024, 2, 29, 12)]),
])
def test_trace_inherits_duckdb_casts(con, kind, targets):
    for zone in ("UTC", "America/New_York", "Asia/Kathmandu"):
        con.execute(f"SET TimeZone='{zone}'")
        for target in targets:
            con.execute(f"CREATE OR REPLACE TABLE t AS SELECT CAST(? AS {kind}) AS k", [target])
            assert trace_row(con, "SELECT k FROM t", "k", target)["output_rows"] == 1


@pytest.mark.parametrize("kind", ["DATE", "TIMESTAMP"])
def test_integer_temporal_target_on_empty_table(tmp_path, capsys, kind):
    db = tmp_path / "events.duckdb"
    report = tmp_path / "report.sql"
    report.write_text("SELECT id FROM events")
    message = f"Trace target cannot be converted to {kind}."
    with duckdb.connect(str(db)) as con:
        con.execute(f"CREATE TABLE events(id {kind})")
        for target in (20240230, 10**5000):
            with pytest.raises(duckdb.ConversionException, match=message):
                trace_row(con, report.read_text(), "id", target)
    with pytest.raises(SystemExit) as error:
        main([str(report), "--db", str(db), "--trace", "id=20240230", "--expect", "source_absent"])
    assert error.value.code == 2
    captured = capsys.readouterr()
    assert not captured.out
    assert message in captured.err


@pytest.mark.parametrize("kind", ["TIMESTAMPTZ", "TIMETZ", "TIMESTAMP_NS", "TIMESTAMP_MS", "TIMESTAMP_S"])
def test_other_precisions_and_zones_are_trace_only(con, kind):
    con.execute(f"CREATE TABLE t(k {kind})")
    with pytest.raises(ValueError, match="key type"):
        audit_rows(con, "SELECT k FROM t", "k", 1, limit=0)
    with pytest.raises(ValueError, match="key type"):
        diff_rows(con, "t", "t", "k")
    con.execute("INSERT INTO t VALUES (NULL)")
    assert trace_row(con, "SELECT k FROM t", "k", None)["output_rows"] == 1


@pytest.mark.parametrize("kind,exact,lossy", [
    ("TIMESTAMP_S", "1969-12-31 23:59:59", "1969-12-31 23:59:59.1"),
    ("TIMESTAMP_MS", "1969-12-31 23:59:59.123", "1969-12-31 23:59:59.1234"),
    ("TIMESTAMP_NS", "1969-12-31 23:59:59.123456789", "1969-12-31 23:59:59.1234567891"),
    ("TIMESTAMPTZ", "2024-03-10 02:30:00.123456-05", "2024-03-10 02:30:00.1234561-05"),
    ("TIMETZ", "12:34:56.123456+05:45", "12:34:56.1234561+05:45"),
    ("TIME", "12:34:56.123456", "12:34:56.1234561"),
    ("TIME_NS", "12:34:56.123456789", "12:34:56.1234567891"),
])
def test_other_temporal_keys_use_duckdb_casts(con, kind, exact, lossy):
    con.execute(f"CREATE TABLE t(k {kind})")
    con.execute("INSERT INTO t VALUES (?)", [exact])
    sql = "WITH x AS (SELECT k FROM t) SELECT k FROM x"
    for zone in ("UTC", "America/New_York", "Asia/Kathmandu"):
        con.execute(f"SET TimeZone='{zone}'")
        assert trace_row(con, sql, "k", exact)["output_rows"] == 1
        assert trace_row(con, sql, "k", lossy)["output_rows"] == 1


def test_ns_lower_edge(con):
    con.execute("CREATE TABLE t AS SELECT make_timestamp_ns(-9223372036854775806) k")
    # The current DuckDB parser rejects the first partial day.
    target = "1677-09-21T00:12:43.145224194"
    with pytest.raises(duckdb.ConversionException):
        con.execute("SELECT ?::TIMESTAMP_NS", [target])
    with pytest.raises(duckdb.ConversionException):
        trace_row(con, "SELECT k FROM t", "k", target)


def test_diff_ascending_examples_and_witnesses(con):
    con.execute("CREATE TABLE a AS SELECT * FROM (VALUES (1, 4), (1, 3), (2, 2)) t(k,v)")
    con.execute("CREATE VIEW b AS SELECT * FROM a WHERE false")
    con.execute("SET default_order='desc'")
    example, = diff_rows(con, "a", "b", "k", value="v", limit=1)["examples"]
    assert (example["key"], example["decreased_value"]["value"]) == (1, 3)


@pytest.mark.parametrize("kind", ["DATE", "TIMESTAMP"])
def test_filter_selects_native_first_three(con, kind):
    con.execute(f"CREATE TABLE t(k INTEGER, d {kind})")
    con.execute("INSERT INTO t VALUES (1,'-0002-01-01'), (1,'-0001-01-01'), (1,'9999-01-01'), (1,'10000-01-01')")
    con.execute("SET default_order='desc'")
    trace = trace_row(con, "SELECT k FROM t WHERE d IS NOT NULL", "k", 1)
    samples = trace["stages"][-1]["samples"]
    assert [s["inputs"]['"d"'].split("T")[0] for s in samples] == ["-0002-01-01", "-0001-01-01", "9999-01-01"]


def test_calendar_subclasses(con):
    class Day(date):
        pass

    class Stamp(datetime):
        pass

    class Nanos(Stamp):
        def isoformat(self):
            return super().isoformat() + "001"

    con.execute("CREATE TABLE t AS SELECT date '2024-02-29' d, timestamp '2024-02-29 12:34:56.000001' k")
    sql = "SELECT d, k FROM t"
    assert trace_row(con, sql, "d", Day(2024, 2, 29))["output_rows"] == 1
    assert trace_row(con, sql, "k", Stamp(2024, 2, 29, 12, 34, 56, 1))["output_rows"] == 1
    with pytest.raises(ValueError, match="exactly"):
        trace_row(con, sql, "k", Nanos(2024, 2, 29, 12, 34, 56, 1))


@pytest.mark.parametrize("kind", ["DATE", "TIMESTAMP"])
def test_extended_year_uses_iso_text(con, kind):
    class ExtendedStamp(datetime):
        # Like pandas, expose a different year from the underlying datetime.
        year = 10000

        def isoformat(self):
            return f"{self.year:04d}-01-01T00:00:00"

    class AwareStamp(ExtendedStamp):
        def isoformat(self):
            return super().isoformat() + "+00:00"

    target = ExtendedStamp(1972, 1, 1)
    aware = AwareStamp(1972, 1, 1, tzinfo=timezone.utc)
    con.execute(f"CREATE TABLE t AS SELECT make_date(y, 1, 1)::{kind} k, y "
                "FROM (VALUES (-1), (0), (10000), (70000), (1972)) years(y)")
    for year in (-1, 0, 10000, 70000):
        target.year = year
        sql = f"SELECT k FROM t WHERE y = {year}"
        assert trace_row(con, sql, "k", target)["output_rows"] == 1
        aware.year = year
        with pytest.raises(ValueError, match=f"represented exactly as {kind}[.] Compare saved outputs with diff"):
            trace_row(con, "SELECT k FROM t", "k", aware)
    target.isoformat = lambda: "unreadable"
    with pytest.raises(duckdb.ConversionException):
        trace_row(con, "SELECT k FROM t", "k", target)


@pytest.mark.parametrize("kind", ["DATE", "TIMESTAMP"])
@pytest.mark.parametrize("chain", [False, True])
@pytest.mark.parametrize("sort", ["k", "priority"])
def test_ordered_temporal_replay(tmp_path, capsys, kind, chain, sort):
    db = tmp_path / "events.duckdb"
    with duckdb.connect(str(db)) as c:
        c.execute(f"CREATE TABLE events(k {kind}, priority INTEGER)")
        if kind == "TIMESTAMP":
            c.execute("INSERT INTO events VALUES (make_timestamp(-9223372036854775808), 1), "
                      "('2024-02-29 00:00:00.000001', 2)")
            keys = ["-290308-12-21T19:59:05.224192", "2024-02-29T00:00:00.000001"]
        else:
            c.execute("INSERT INTO events VALUES ('-0001-01-01', 1), ('2024-02-29', 2)")
            keys = ["-0001-01-01", "2024-02-29"]

    report = f"SELECT k, priority FROM events ORDER BY {sort} DESC"
    if chain:
        report = f"WITH ordered AS ({report}) SELECT k FROM ordered"
    sql = tmp_path / "report.sql"
    sql.write_text(report)
    args = [str(sql), "--db", str(db)]
    assert main(["audit", *args, "--key", "k", "--expect-rows", "2", "--json"]) == 1
    audit = json.loads(capsys.readouterr().out)
    assert audit["report_rows"] == audit["violation_count"] == 2
    assert [example["target"]["value"] for example in audit["examples"]] == keys
    for example in audit["examples"]:
        assert main([*args, "--trace", f"k={example['target']['value']}", "--json"]) == 0
        assert json.loads(capsys.readouterr().out) == example

    project = tmp_path / "suite.toml"
    project.write_text('''version = 1
database = "events.duckdb"
[[checks]]
name = "events"
type = "audit"
sql = "report.sql"
key = "k"
expect_rows = 2
''')
    agent = run_checks(project)
    result = agent["checks"][0]["result"]
    assert result["violation_count"] == len(result["examples"]) == 2
    assert all(key not in json.dumps(agent) for key in keys)


@pytest.mark.parametrize("kind", ["DATE", "TIMESTAMP"])
@pytest.mark.parametrize("chain", [False, True])
def test_ordered_inexact_target_preserves_transaction(con, kind, chain):
    sql = "SELECT k, s::INT n FROM t ORDER BY n"
    if chain:
        sql = f"WITH ordered AS ({sql}) SELECT k FROM ordered"
    con.execute(f"CREATE TABLE t(k {kind}, s VARCHAR)")
    con.execute("BEGIN")
    con.execute("INSERT INTO t VALUES ('2024-02-29', 'bad')")
    with pytest.raises(ValueError, match="exactly"):
        trace_row(con, sql, "k", "2024-02-29T00:00:00.0000001")
    con.execute("COMMIT")
    assert con.execute("SELECT s FROM t").fetchall() == [("bad",)]


@pytest.mark.parametrize("chain", [False, True])
@pytest.mark.parametrize("ordered", [False, True])
def test_first_day_target_preserves_transaction(con, chain, ordered):
    sql = "SELECT k, s::INT n FROM t"
    if chain:
        sql = f"WITH events AS ({sql}) SELECT k, n FROM events"
    if ordered:
        sql += " ORDER BY n"
    con.execute("CREATE TABLE t(k TIMESTAMP, s VARCHAR)")
    con.execute("BEGIN")
    con.execute("INSERT INTO t VALUES (make_timestamp(-9223372036854775808), 'bad')")
    day = "-290308-12-21T"
    for clock in ("00:00:00", "19:59:05.224191", "19:59:05.224193", "24:00:00", "99:00:00"):
        with pytest.raises(ValueError, match="cannot be represented exactly as TIMESTAMP"):
            trace_row(con, sql, "k", day + clock)
    assert con.execute("SELECT s FROM t").fetchall() == [("bad",)]
    con.execute("COMMIT")
    con.execute("BEGIN")
    minimum = day + "19:59:05.224192"
    if ordered:
        with pytest.raises(duckdb.ConversionException, match="whole ordered report"):
            trace_row(con, sql, "k", minimum)
    else:
        assert trace_row(con, sql, "k", minimum)["output_rows"] == 1
    con.execute("ROLLBACK")
    con.execute("UPDATE t SET s = '1'")
    assert trace_row(con, sql, "k", minimum)["output_rows"] == 1


def test_cli_and_agent(tmp_path, capsys):
    db = tmp_path / "test.duckdb"
    with duckdb.connect(str(db)) as c:
        c.execute("CREATE TABLE t AS SELECT timestamp '2024-02-29 01:02:03.000001' AS k")
    sql = tmp_path / "report.sql"
    sql.write_text("SELECT k FROM t WHERE false")
    project = tmp_path / "suite.toml"
    project.write_text('''version = 1
database = "test.duckdb"
[[checks]]
name = "events"
type = "audit"
sql = "report.sql"
key = "k"
expect_rows = 1
''')
    args = [str(sql), "--db", str(db)]
    assert main(["audit", *args, "--key", "k", "--expect-rows", "1", "--json"]) == 1
    example, = json.loads(capsys.readouterr().out)["examples"]
    value = example["target"]["value"]
    assert value == "2024-02-29T01:02:03.000001"
    assert main([*args, "--trace", f"k={value}", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == example
    assert main(["check", str(project)]) == 1
    assert value in capsys.readouterr().out
    assert main(["check", str(project), "--markdown"]) == 1
    assert "2024" not in capsys.readouterr().out
    assert "2024" not in json.dumps(run_checks(project))


@pytest.mark.parametrize("kind", ["DATE", "TIMESTAMP"])
def test_seeded_native_counts(con, kind):
    rng = random.Random(20240229)
    con.execute(f"CREATE TABLE t(k {kind}, keep BOOLEAN)")
    for _ in range(200):
        value = datetime.fromordinal(rng.randint(1, date.max.toordinal())).replace(microsecond=rng.randrange(1000000))
        key = value.date() if kind == "DATE" else value
        con.execute("INSERT INTO t SELECT ?, i < ? FROM range(3) r(i)", [key, rng.randrange(3)])
    con.execute("CREATE VIEW kept AS SELECT k FROM t WHERE keep")
    native = con.execute("SELECT k, count(*), countif(keep) FROM t GROUP BY k ORDER BY k").fetchall()
    audit = audit_rows(con, "SELECT k FROM t WHERE keep", "k", 3, limit=200)
    diff = diff_rows(con, "t", "kept", "k", limit=200)
    expected = [(k.isoformat(), n, kept) for k, n, kept in native]
    assert [(e["target"]["value"], e["stages"][0]["after"], e["output_rows"])
            for e in audit["examples"]] == expected
    assert [(e["key"], e["before_rows"], e["after_rows"]) for e in diff["examples"]] == expected
