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
