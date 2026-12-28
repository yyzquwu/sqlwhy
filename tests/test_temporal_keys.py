import json
import random
from datetime import date, datetime, timezone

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
    ("DATE", ["2024-02-29T00:00:00", "2024-02-29 12:00:00", datetime(2024, 2, 29),
              "2023-02-29", "5881580-07-11", "-5877641-06-24"]),
    ("TIMESTAMP", ["2024-02-29T12:34:56.1234561", "2024-02-29T00:00:00Z",
                   "2024-02-29 00:00:00+01", "2024-02-29T24:00:00", "2024-02-29T23:59:60",
                   "294247-01-10T04:00:54.775807", "-290308-12-21T19:59:05.224193"]),
])
def test_lossy_or_invalid_target(con, kind, bad):
    con.execute(f"CREATE TABLE t(k {kind})")
    for target in [*bad, datetime(2024, 2, 29, tzinfo=timezone.utc)]:
        with pytest.raises(ValueError, match="cannot be represented exactly"):
            trace_row(con, "SELECT k FROM t", "k", target)


def test_exact_timestamp_forms(con):
    con.execute("CREATE TABLE t AS SELECT timestamp '2024-02-29' AS k")
    for target in [date(2024, 2, 29), "2024-02-29 00:00:00.0000000"]:
        trace = trace_row(con, "SELECT k FROM t", "k", target)
        assert trace["output_rows"] == 1
        assert trace["target"]["value"] == "2024-02-29T00:00:00"


@pytest.mark.parametrize("kind", ["TIMESTAMPTZ", "TIMETZ", "TIMESTAMP_NS", "TIMESTAMP_MS", "TIMESTAMP_S"])
def test_other_precisions_and_zones_are_unsupported(con, kind):
    con.execute(f"CREATE TABLE t(k {kind})")
    with pytest.raises(ValueError, match="key type"):
        audit_rows(con, "SELECT k FROM t", "k", 1, limit=0)
    with pytest.raises(ValueError, match="key type"):
        diff_rows(con, "t", "t", "k")
    with pytest.raises(ValueError, match="key type"):
        trace_row(con, "SELECT k FROM t", "k", "2024-02-29")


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
