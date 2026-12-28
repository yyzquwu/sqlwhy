import json
import subprocess
import sys

import duckdb
import pytest

from sqlwhy import check_project


def run_check(project, entry, *cli_args):
    if entry == "api":
        report = check_project(project)
    elif entry == "agent":
        run = subprocess.run(
            ["sqlwhy-agent", "--project", str(project), "--call", "run_checks"],
            input=b"{}", capture_output=True, timeout=60, check=True,
        )
        report = json.loads(run.stdout)
    else:
        run = subprocess.run(
            [sys.executable, "-m", "sqlwhy", *cli_args, "--json"],
            cwd=project.parent, capture_output=True, timeout=60,
        )
        assert run.returncode == 1, run.stderr
        return json.loads(run.stdout)
    check, = report["checks"]
    assert report["failed_checks"] == 1 and not check["passed"]
    return check["result"]


@pytest.mark.parametrize("entry", ["api", "agent", "cli"])
@pytest.mark.parametrize("ext", ["parquet", "csv"])
def test_diff_uses_stored_keys(tmp_path, entry, ext):
    folder = tmp_path / "id=1"
    folder.mkdir()
    with duckdb.connect() as con:
        for key, name in enumerate(("a", "b"), 1):
            con.execute(f"COPY (SELECT {key} AS id) TO ?", [str(folder / f"{name}.{ext}")])
    project = tmp_path / "suite.toml"
    project.write_text(f'''version = 1
[tables]
a = "id=1/a.{ext}"
b = "id=1/b.{ext}"
[[checks]]
name = "keys"
type = "diff"
before = "a"
after = "b"
key = "id"
''')
    result = run_check(project, entry, "diff", "a", "b", "--key", "id",
                       "--table", f"a=id=1/a.{ext}", "--table", f"b=id=1/b.{ext}")
    assert (result["changed_keys"], result["removed_keys"], result["added_keys"]) == (2, 1, 1)


@pytest.mark.parametrize("entry", ["api", "agent", "cli"])
@pytest.mark.parametrize("newline", ["\r\n", "\r"])
@pytest.mark.parametrize("cte", [False, True])
def test_audit_preserves_sql_newlines(tmp_path, entry, newline, cte):
    (tmp_path / "t.csv").write_bytes(b"id\n1\n")
    clause = f"WHERE 'a{newline}b'='a\nb'"
    sql = f"SELECT id FROM t {clause}"
    if cte:
        sql = newline.join([
            "-- report", "WITH first_step AS (SELECT id FROM t), -- next",
            "filtered AS (", f"SELECT id FROM first_step {clause}", ")",
            "SELECT id FROM filtered;",
        ])
    (tmp_path / "report.sql").write_bytes(sql.encode("utf-8-sig"))
    project = tmp_path / "suite.toml"
    project.write_text('''version = 1
[tables]
t = "t.csv"
[[checks]]
name = "rows"
type = "audit"
sql = "report.sql"
key = "t.id"
expect_rows = 1
''')
    result = run_check(project, entry, "audit", "report.sql", "--table", "t=t.csv", "--key", "t.id", "--expect-rows", "1")
    assert (result["report_rows"], result["violation_count"]) == (0, 1)
    example, = result["examples"]
    assert example["output_rows"] == 0
    if entry == "agent":
        change, = example["changes"]
        assert (change["stage"], change["false_rows"]) == ("where", 1)
    else:
        stage = example["stages"][-1]
        assert stage["clause"] == clause
        if cte:
            assert stage["cte"] == "filtered"


@pytest.mark.parametrize("mode", ["trace", "audit", "check", "markdown"])
def test_terminal_controls_in_evidence(tmp_path, mode):
    (tmp_path / "t.csv").write_bytes(b"id\n1\n")
    cte = "step\rlabel\x1b"
    clause = "WHERE 'abcdefghij\rPASS\x1b[2J\x07\x08\x1f\x7f\x85\x9b' = 'x'\r\n\tAND id = 1\nAND id > 0"
    sql = f'WITH "{cte}" AS (SELECT id FROM t {clause}) SELECT id FROM "{cte}"'
    (tmp_path / "report.sql").write_bytes(sql.encode())
    (tmp_path / "suite.toml").write_text(r'''version = 1
[tables]
t = "t.csv"
[[checks]]
name = "rows\r\u001B\u009B"
type = "audit"
sql = "report.sql"
key = "t.id"
expect_rows = 1
''')
    args = {
        "trace": ["report.sql", "--table", "t=t.csv", "--trace", "t.id=1"],
        "audit": ["audit", "report.sql", "--table", "t=t.csv", "--key", "t.id", "--expect-rows", "1"],
        "check": ["check", "suite.toml"],
        "markdown": ["check", "suite.toml", "--markdown"],
    }[mode]

    def run(*flags):
        proc = subprocess.run([sys.executable, "-m", "sqlwhy", *args, *flags],
                              cwd=tmp_path, capture_output=True, timeout=60)
        assert proc.returncode == (0 if mode == "trace" else 1), proc.stderr
        return proc.stdout

    out = run().replace(b"\r\n", b"\n")
    assert all(byte in (9, 10) or 32 <= byte < 127 for byte in out.replace("·".encode(), b""))
    if mode in ("check", "markdown"):
        assert rb"rows\r\x1b\x9b" in out
    if mode == "markdown":
        return
    assert rb"[step\rlabel\x1b] WHERE 'abcdefghij\rPASS\x1b[2J\x07\x08\x1f\x7f\x85\x9b' = 'x'" in out
    assert b"\n\tAND id = 1\nAND id > 0" in out

    report = json.loads(run("--json"))
    if mode == "check":
        report = report["checks"][0]["result"]
    trace = report if mode == "trace" else report["examples"][0]
    stage = trace["stages"][-1]
    assert (stage["cte"], stage["clause"]) == (cte, clause)


@pytest.mark.parametrize("args", [
    ["report.sql", "--table", "t=t.csv", "--trace", "t.id=1"],
    ["report.sql", "--table", "t=t.csv", "--trace", "t.id=1", "--json"],
    ["audit", "report.sql", "--table", "t=t.csv", "--key", "t.id", "--expect-rows", "1"],
    ["audit", "report.sql", "--table", "t=t.csv", "--key", "t.id", "--expect-rows", "1", "--json"],
    ["check", "suite.toml"],
    ["check", "suite.toml", "--json"],
    ["check", "suite.toml", "--markdown"],
])
def test_sqlglot_warning_does_not_reach_stderr(tmp_path, args):
    (tmp_path / "t.csv").write_bytes(b"id\n1\n")
    (tmp_path / "report.sql").write_bytes(b"EXPLAIN SELECT 'a\rPASS' FROM t")
    (tmp_path / "suite.toml").write_text('''version = 1
[tables]
t = "t.csv"
[[checks]]
name = "rows"
type = "audit"
sql = "report.sql"
key = "t.id"
expect_rows = 1
''')
    proc = subprocess.run([sys.executable, "-m", "sqlwhy", *args],
                          cwd=tmp_path, capture_output=True, timeout=60)
    assert proc.returncode == 2 and not proc.stdout
    assert b"error:" in proc.stderr
    assert b"\r" not in proc.stderr.replace(b"\r\n", b"\n")
    assert b"PASS" not in proc.stderr


def test_unknown_option_escapes_controls():
    proc = subprocess.run([sys.executable, "-m", "sqlwhy", "demo", "--bad\r\x1b"],
                          capture_output=True, timeout=60)
    assert proc.returncode == 2
    assert rb"--bad\r\x1b" in proc.stderr
