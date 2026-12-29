import json
import logging
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from shutil import copytree

import duckdb
import pytest

from sqlwhy import engine, project
from sqlwhy.agent import MAX_CHECKS, MAX_LIMIT, MAX_NAME, MAX_STAGES, CheckError, list_checks, run_checks

DEMO = Path(__file__).resolve().parents[1] / "examples/audit/sqlwhy.toml"


def test_demo_one_snapshot(monkeypatch):
    listed = list_checks(DEMO)
    audit, diff = listed["checks"]
    assert listed["schema_version"] == 1
    assert audit == dict(name="Keep every order in the payment report", type="audit", expected_rows=1)
    assert diff == dict(name="Input order IDs match the saved snapshot", type="diff", compare_values=False)
    calls = []

    def record(fn):
        def run(con, **args):
            calls.append((con, con.execute("SELECT current_transaction_id()").fetchone()))
            return fn(con, **args)
        return run

    monkeypatch.setattr(project, "audit_rows", record(project.audit_rows))
    monkeypatch.setattr(project, "diff_rows", record(project.diff_rows))
    report = run_checks(DEMO)
    assert len(calls) == 2 and calls[0] == calls[1]
    assert report["schema_version"] == 1 and report["failed_checks"] == 0
    assert all(r["passed"] for r in report["checks"])
    assert report["checks"][0]["result"]["source_keys"] == 2


def test_ordered_suite_matches_unordered(tmp_path):
    folder = copytree(DEMO.parent, tmp_path / "audit")
    cfg = folder / "agent.toml"
    expected = run_checks(cfg)
    for name in ("cte_report.sql", "cte_broken.sql"):
        report = folder / name
        report.write_text(report.read_text() + "\nORDER BY 1 DESC")
    assert run_checks(cfg) == expected


def test_cte_fanout_and_filter(tmp_path):
    cfg = copytree(DEMO.parent, tmp_path / "audit") / DEMO.name
    cfg.write_text(cfg.read_text().replace("cte_report.sql", "cte_broken.sql").replace("../orders", "orders"))
    report = run_checks(cfg)
    audit, diff = report["checks"]
    assert report["failed_checks"] == 1 and not audit["passed"] and diff["passed"]
    assert audit["result"] == dict(
        source_rows=2, source_keys=2, report_rows=2, expected_rows=1, violation_count=2,
        examples=[
            dict(source_rows=1, output_rows=2, change_count=1, changes=[
                dict(index=1, stage="join", before=1, after=2, join_kind="left",
                     matched_pairs=2, unmatched_source_rows=0)]),
            dict(source_rows=1, output_rows=0, change_count=2, changes=[
                dict(index=1, stage="join", before=1, after=1, join_kind="left",
                     matched_pairs=0, unmatched_source_rows=1),
                dict(index=2, stage="where", before=1, after=0, false_rows=0, unknown_rows=1)]),
        ])
    for limit in (0, 1):
        result = run_checks(cfg, [audit["name"]], limit=limit)["checks"][0]["result"]
        assert result["violation_count"] == 2 and len(result["examples"]) == limit
    assert all(s not in json.dumps(report) for s in ("41", "42", "settled", "status", "order_id", "o.id", "sql"))


def test_agent_skips_predicate_samples(monkeypatch):
    cfg = DEMO.with_name("agent.toml")
    samples = []
    where_stage = engine._where_stage

    def record(plan, joined, stats):
        stage = where_stage(plan, joined, stats)
        samples.extend(stage["samples"])
        return stage

    monkeypatch.setattr(engine, "_where_stage", record)
    result = run_checks(cfg, ["before"])["checks"][0]["result"]
    assert result["examples"][1]["changes"][-1]["unknown_rows"] == 1
    assert not samples
    project.check_project(cfg)
    assert samples


def assert_sanitized(error):
    pending, seen = [error], set()
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        pending.extend(e for e in (current.__context__, current.__cause__) if e is not None)
        for frame, _ in traceback.walk_tb(current.__traceback__):
            if frame.f_globals.get("__name__") == "sqlwhy.agent":
                pending.extend(v for v in frame.f_locals.values() if isinstance(v, BaseException))
    assert seen == {error}
    assert error.__context__ is error.__cause__ is None


@pytest.mark.parametrize("call", [list_checks, run_checks])
def test_missing_project_has_no_private_cause(tmp_path, call):
    with pytest.raises(ValueError, match="Cannot load") as failure:
        call(tmp_path / "private.toml")
    assert_sanitized(failure.value)


@pytest.mark.parametrize("source", ["missing", "directory", "invalid_utf8"])
def test_sql_loading_error_has_no_private_cause(tmp_path, source):
    folder = copytree(DEMO.parent, tmp_path / "audit")
    sql = folder / "cte_report.sql"
    sql.unlink()
    if source == "directory":
        sql.mkdir()
    elif source == "invalid_utf8":
        sql.write_bytes(b"SELECT 'private_bytes'\xff")

    with pytest.raises(CheckError, match="Cannot execute") as failure:
        run_checks(folder / "agent.toml", limit=0)
    assert failure.value.retry == {"names": ["after"], "limit": 0}
    assert failure.value.reason is None
    assert_sanitized(failure.value)


def test_parser_warning_suppressed_until_agent_error(tmp_path, caplog):
    from sqlwhy.query import parse_query

    folder = copytree(DEMO.parent, tmp_path / "audit")
    sql = "EXPLAIN SELECT private_column FROM orders"
    (folder / "cte_report.sql").write_text(sql)
    with pytest.raises(CheckError):
        run_checks(folder / "agent.toml", ["after"])
    assert "private_column" not in caplog.text
    with pytest.raises(ValueError):
        parse_query(sql)
    assert "private_column" in caplog.text


def test_shape_error_has_no_private_cause(tmp_path):
    folder = copytree(DEMO.parent, tmp_path / "audit")
    (folder / "cte_report.sql").write_text("SELECT private_fn('private_literal') FROM private_table")
    with pytest.raises(CheckError, match="Unsupported audit query shape") as failure:
        run_checks(folder / "agent.toml", ["after"])
    assert_sanitized(failure.value)


def test_private_diff_selection_and_errors(tmp_path):
    cfg = tmp_path / "private.toml"
    cfg.write_text('''version = 1
[tables]
private_old = "old.csv"
private_new = "new.csv"
[[checks]]
name = "order coverage"
type = "audit"
key = "private_id"
sql = "private.sql"
expect_rows = 1
[[checks]]
name = "compare"
type = "diff"
before = "private_old"
after = "private_new"
key = "private_id"
value = "private_amt"
''')
    assert list_checks(cfg)["checks"][1] == dict(name="compare", type="diff", compare_values=True)
    header = "private_id,private_amt\n"
    (tmp_path / "old.csv").write_text(header + "secret1,past\nsecret2,gone\n")
    (tmp_path / "new.csv").write_text(header + "secret1,current\nsecret3,added\n")
    report = run_checks(cfg, ["compare"], limit=1)
    assert report == dict(schema_version=1, failed_checks=1, checks=[
        dict(name="compare", type="diff", passed=False, result=dict(
            before_rows=2, after_rows=2, changed_keys=3, added_keys=1, removed_keys=1, modified_keys=1,
            decreased_keys=0, increased_keys=0, examples=[dict(change="modified", before_rows=1, after_rows=1)]))])

    def assert_failure(name, reason="Cannot execute"):
        with pytest.raises(CheckError, match=reason) as err:
            run_checks(cfg)
        assert err.value.retry == {"names": [name], "limit": 3}
        assert_sanitized(err.value)
        message = str(err.value)
        assert name in message
        assert all(other not in message for other in ("order coverage", "compare") if other != name)
        assert all(s not in message for s in ("private", "secret", "SELECT", "EXPLAIN", str(tmp_path),
                                               "Catalog Error", "Unknown value", "violation_count", "failed_checks"))

    assert_failure("order coverage")
    sql = tmp_path / "private.sql"
    sql.write_text("SELECT private_id FROM private_old WHERE private_amt = 'private_literal'")
    output = json.dumps(run_checks(cfg, ["order coverage"]))
    assert all(s not in output for s in ("secret", "private", "past", "gone", "SELECT", "samples"))
    (tmp_path / "new.csv").write_text("private_id,private_other\nsecret1,current\n")
    assert_failure("compare")
    sql.write_text("SELECT DISTINCT private_id FROM private_old")
    assert_failure("order coverage", "Unsupported audit query shape")
    sql.write_text("SELECT private_id FROM private_missing")
    assert_failure("order coverage")
    cfg.write_text("private_bad_config = 1")
    with pytest.raises(ValueError, match="Cannot load") as err:
        list_checks(cfg)
    assert_sanitized(err.value)
    assert "private" not in str(err.value)


@pytest.mark.parametrize("names", [[], "audit", [1], [""], [" "], ["x", "x"], ["x" * (MAX_NAME + 1)],
                                   list(map(str, range(MAX_CHECKS + 1)))])
def test_invalid_names(names):
    with pytest.raises(ValueError, match="distinct names"):
        run_checks(DEMO, names)


def test_unknown_name_rejects_entire_selection(monkeypatch):
    monkeypatch.setattr(project, "open_tables", lambda _: pytest.fail("opened data before validation"))
    with pytest.raises(ValueError, match="Unknown check name") as err:
        run_checks(DEMO, [list_checks(DEMO)["checks"][0]["name"], "private_typo"])
    assert "private_typo" not in str(err.value)


def test_retry_round_trips_quoted_name_and_totals_only(tmp_path):
    cfg = tmp_path / "checks.toml"
    name = 'Check "Q1"\nsummary'
    cfg.write_text('version=1\ntables.items="data.csv"\n[[checks]]\ntype="audit"\nkey="id"\n'
                   'expect_rows=1\nsql="query.sql"\nname=' + json.dumps(name))
    (tmp_path / "data.csv").write_text("id\n1\n")
    with pytest.raises(CheckError) as failure:
        run_checks(cfg, limit=0)
    retry = failure.value.retry
    assert retry == {"names": [name], "limit": 0}
    assert json.dumps(retry) in str(failure.value) and "\n" not in str(failure.value)
    (tmp_path / "query.sql").write_text("SELECT id FROM items WHERE id > 1")
    result = run_checks(cfg, **retry)["checks"][0]["result"]
    assert result["violation_count"] == 1 and result["examples"] == []


def test_guarded_filter_cannot_be_mislabeled_as_null(tmp_path):
    cfg = tmp_path / "sqlwhy.toml"
    cfg.write_text('version=1\ntables.items="input.csv"\n[[checks]]\nname="keep"\ntype="audit"\n'
                   'key="id"\nexpect_rows=1\nsql="report.sql"\n')
    (tmp_path / "input.csv").write_text("id,payload\n1,bad\n2,2\n")
    (tmp_path / "report.sql").write_text(
        "SELECT id FROM items WHERE payload <> 'bad' AND CAST(payload AS INTEGER) > 0")
    row = run_checks(cfg)["checks"][0]["result"]["examples"][0]
    assert row["changes"] == [dict(index=1, stage="where", before=1, after=0, unclassified_rows=1)]


def test_original_project_reads_sql_before_sources(tmp_path):
    cfg = tmp_path / "project.toml"
    cfg.write_text('version=1\ndatabase="absent.duckdb"\n[[checks]]\nname="one"\ntype="audit"\n'
                   'sql="missing.sql"\nkey="id"\nexpect_rows=1\n')
    with pytest.raises(ValueError, match="Check 'one'.*missing.sql"):
        project.check_project(cfg)
    assert list_checks(cfg)["checks"][0]["name"] == "one"
    (tmp_path / "missing.sql").write_text("SELECT id FROM orders")
    with pytest.raises(ValueError, match="Cannot execute") as err:
        run_checks(cfg)
    assert not isinstance(err.value, CheckError)
    assert "one" not in str(err.value) and "absent.duckdb" not in str(err.value)


def test_saved_view_cannot_read_external_file_but_identifies_the_diff(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("private.csv").write_text("id\n1\n")
    with duckdb.connect("data.duckdb") as con:
        con.execute("CREATE TABLE original AS SELECT 1 AS id")
        con.execute("CREATE VIEW saved AS SELECT * FROM read_csv_auto('private.csv')")
    cfg = Path("checks.toml")
    cfg.write_text('version=1\ndatabase="data.duckdb"\n[[checks]]\nname="compare"\ntype="diff"\n'
                   'before="original"\nafter="saved"\nkey="id"\n')
    with pytest.raises(CheckError) as err:
        run_checks(cfg)
    assert err.value.retry == {"names": ["compare"], "limit": 3}
    assert all(s not in str(err.value) for s in ("private.csv", "saved", "read_csv", "data.duckdb"))
    with duckdb.connect("data.duckdb") as con:
        con.execute("DROP VIEW saved")
        con.execute("CREATE TABLE saved AS SELECT * FROM original")
    assert run_checks(cfg, **err.value.retry)["failed_checks"] == 0


@pytest.mark.parametrize("error", [duckdb.OutOfMemoryException, duckdb.InterruptException, duckdb.TransactionException])
def test_database_failure_has_no_check_retry(monkeypatch, error):
    def fail(*args, **kwargs):
        if error is duckdb.TransactionException:
            raise ValueError("private diagnostic") from error("private")
        raise error("private")

    monkeypatch.setattr(project, "audit_rows", fail)
    with pytest.raises(ValueError, match="Cannot execute") as err:
        run_checks(DEMO)
    assert not isinstance(err.value, CheckError)
    assert_sanitized(err.value)
    assert "private" not in str(err.value) and "Retry" not in str(err.value)


def test_parser_logging_is_local_to_the_call(monkeypatch, caplog):
    log = logging.getLogger("sqlglot")
    original = log.filters.copy()

    def reject(*args):
        log.warning("private query")
        with ThreadPoolExecutor(1) as pool:
            pool.submit(log.warning, "other caller").result()
        raise ValueError("private query")

    monkeypatch.setattr("sqlwhy.agent._run_checks", reject)
    with pytest.raises(ValueError, match="Cannot execute"):
        run_checks(DEMO)
    assert log.filters == original
    assert "other caller" in caplog.text and "private query" not in caplog.text


@pytest.mark.parametrize("limit", [-1, True, 1.0, "1", MAX_LIMIT + 1])
def test_invalid_limit(limit):
    with pytest.raises(ValueError, match="limit"):
        run_checks(DEMO, limit=limit)


def test_bounded_stages_and_project(tmp_path):
    cfg = tmp_path / "sqlwhy.toml"
    header = 'version=1\ntables.t0="data.csv"\n'
    check = '[[checks]]\ntype="audit"\nsql="report.sql"\nkey="id"\nexpect_rows=1\nname="{}"\n'
    for names in (["x" * (MAX_NAME + 1)], range(MAX_CHECKS + 1)):
        cfg.write_text(header + "".join(check.format(n) for n in names))
        with pytest.raises(ValueError, match="Configure at most"):
            list_checks(cfg)

    cfg.write_text(header + check.format("filters"))
    n = MAX_STAGES + 1
    (tmp_path / "data.csv").write_text("id,seq\n" + "".join(f"private,{i}\n" for i in range(n)))
    steps = [f"t{i+1} AS (SELECT id, seq FROM t{i} WHERE seq > {i})" for i in range(n)]
    (tmp_path / "report.sql").write_text(f"WITH {', '.join(steps)} SELECT id FROM t{n}")
    example = run_checks(cfg)["checks"][0]["result"]["examples"][0]
    assert len(example["changes"]) == MAX_STAGES and example["change_count"] == n
    assert example["source_rows"] == n and example["output_rows"] == 0


@pytest.mark.parametrize("reason, sql", [
    ("join_type", "SELECT * FROM orders o, payments p"),
    ("source", "SELECT o.id FROM orders o, (SELECT 1) p"),
    ("source", "SELECT o.id FROM orders o, range(2) p"),
    ("source", "SELECT o.id FROM orders o, payments p(i)"),
    ("join_type", "SELECT * FROM orders o CROSS JOIN payments p"),
    ("expression", "SELECT CASE WHEN id > 0 THEN id END FROM orders"),
    ("expression", "SELECT id FROM orders WHERE EXISTS (SELECT 1 FROM payments)"),
    ("expression", "SELECT id ^ 2, power(id, 2) FROM orders"),
    ("expression", "SELECT id || id FROM orders"),
    ("expression", "SELECT id FROM orders WHERE id IN (SELECT id FROM payments)"),
    ("expression", "SELECT current_date FROM orders"),
    ("expression", "SELECT power(id, 2) FROM orders"),
    ("key_projection", "SELECT coalesce /* comment */ (id, 0) FROM orders o"),
    ("aggregate", "SELECT id, coalesce(sum(id), 0) FROM orders o"),
    ("expression", "SELECT id, coalesce(random(), 0) FROM orders o"),
    ("expression", "SELECT if(id > 0, id, 0) FROM orders"),
    ("expression", "SELECT extract(year FROM id) FROM orders"),
    ("expression", "SELECT position('x' IN id) FROM orders"),
    ("expression", "SELECT CAST(id AS DECIMAL(8, 2)) FROM orders"),
    ("expression", "SELECT $$sample$$ FROM orders"),
    ("expression", "SELECT main.orders.id FROM orders"),
    ("window_function", "SELECT row_number() OVER w FROM orders WINDOW w AS (ORDER BY id)"),
    ("aggregate", "SELECT sum(id) FILTER (WHERE id > 0) FROM orders"),
    ("aggregate", "SELECT fsum(id) FILTER (WHERE id > 0) FROM orders"),
    ("expression", "SELECT product(id) FROM orders"),
    ("window_function", "SELECT id FROM orders WINDOW w AS (ORDER BY id)"),
    ("distinct", "SELECT DISTINCT id FROM orders"),
    ("group_by", "SELECT id, count(*) FROM orders o GROUP BY id"),
    ("set_operation", "SELECT id FROM orders UNION SELECT id FROM payments"),
    ("multiple_joins", "SELECT * FROM orders o JOIN payments p ON o.id=p.id JOIN payments q ON o.id=q.id"),
    ("join_type", "SELECT * FROM orders o RIGHT JOIN payments p ON o.id=p.id"),
    ("join_condition", "SELECT * FROM orders o JOIN payments p ON o.id>p.id"),
    ("window_function", "SELECT id, row_number() OVER () FROM orders"),
    ("aggregate", "SELECT count(*) FROM orders"),
    ("expression", "SELECT abs(id) FROM orders"),
    ("key_projection", "WITH a AS (SELECT o.id+0 AS id FROM orders o ORDER BY id) SELECT missing FROM a"),
    ("key_projection", "WITH a AS (SELECT o.id+0 AS id, CAST('bad' AS INT) n FROM orders o ORDER BY id) SELECT * FROM a"),
    ("key_projection", "SELECT o.id, o.id FROM orders o"),
    ("key_projection", "WITH a AS (SELECT o.id FROM orders o) SELECT id+1 FROM a"),
    ("cte", "WITH a AS (SELECT o.id FROM orders o) SELECT id FROM orders"),
    ("source", "SELECT * FROM (SELECT id FROM orders) o"),
    ("other", "SELECT id FROM orders LIMIT 1"),
    ("other", "SELECT id FROM orders ORDER BY id LIMIT 1"),
    ("other", "SELECT id FROM orders ORDER BY id OFFSET 1"),
    ("other", "SELECT id FROM orders ORDER BY id FETCH FIRST 1 ROW ONLY"),
    ("other", "SELECT id FROM orders QUALIFY row_number() OVER () = 1 ORDER BY id"),
    ("distinct", "SELECT DISTINCT ON (id) id FROM orders ORDER BY id"),
    ("window_function", "SELECT id FROM orders ORDER BY row_number() OVER ()"),
    ("aggregate", "SELECT id FROM orders ORDER BY sum(id)"),
    ("expression", "SELECT id FROM orders ORDER BY CAST(id AS INTEGER)"),
    ("expression", "SELECT id FROM orders ORDER BY id COLLATE nocase"),
    ("expression", "SELECT id FROM orders ORDER BY id, unnest([1, 2])"),
    ("expression", "SELECT id FROM orders ORDER BY +3"),
    ("expression", "SELECT id FROM orders ORDER BY id, + /* comment */ id"),
    ("expression", "SELECT id FROM orders ORDER BY ((+id))"),
    ("expression", "SELECT id FROM orders ORDER BY abs(sum(id))"),
    ("aggregate", "SELECT id FROM orders ORDER BY sum(id) + 1"),
    ("window_function", "SELECT id FROM orders ORDER BY (row_number() OVER ())"),
    ("other", "WITH a AS (SELECT id FROM orders ORDER BY id LIMIT 1) SELECT * FROM a"),
])
def test_shape_reason(tmp_path, reason, sql):
    folder = copytree(DEMO.parent, tmp_path / "audit")
    (folder / "cte_report.sql").write_text(sql)
    with pytest.raises(CheckError, match="Unsupported audit query shape") as failure:
        run_checks(folder / "agent.toml", ["after"], limit=0)
    assert failure.value.reason == reason
    if reason == "group_by":
        assert "before_group_by = true" in failure.value.hint
    assert failure.value.next_call is None
    assert "Stop" in failure.value.hint
    assert failure.value.retry == {"names": ["after"], "limit": 0}


@pytest.mark.parametrize("sql, reason, advice", [
    ("SELECT o.id FROM orders o JOIN payments p ON o.id=p.id JOIN payments q ON o.id=q.id",
     "multiple_joins", ("ON join per SELECT", "saved-output diff", "one join per CTE", "needed by later joins")),
    ("SELECT o.id FROM orders o, payments p, payments q",
     "multiple_joins", ("Only inner and left joins", "saved-output diff")),
    ("SELECT id + 1 AS id FROM orders WHERE id > 1", "other", ("qualify the column in WHERE",)),
    ("SELECT id + 1 AS x, x + 1 AS y FROM orders WHERE y > 2", "other", ("down to source columns",)),
    ("SELECT p.id AS id, count(*) FROM orders o LEFT JOIN payments p USING(id) WHERE id > 1 GROUP BY p.id",
     "group_by", ("separate query before GROUP BY",)),
    ("SELECT id FROM orders QUALIFY row_number() OVER () = 1", "other", ("before window functions", "not ranks")),
])
def test_refusal_advice(tmp_path, sql, reason, advice):
    folder = copytree(DEMO.parent, tmp_path / "audit")
    (folder / "cte_report.sql").write_text(sql)
    with pytest.raises(CheckError) as failure:
        run_checks(folder / "agent.toml", ["after"])
    assert failure.value.reason == reason
    assert "USING" not in failure.value.hint
    for phrase in advice:
        assert phrase in failure.value.hint


def test_grouped_distinct_count_and_using_recovery(tmp_path):
    folder = copytree(DEMO.parent, tmp_path / "audit")
    cfg = folder / "agent.toml"
    cfg.write_text(cfg.read_text() + "\nbefore_group_by = true\n")
    sql = folder / "cte_report.sql"
    sql.write_text("SELECT id FROM orders QUALIFY row_number() OVER () = 1")
    with pytest.raises(CheckError) as failure:
        run_checks(cfg, ["after"])
    assert failure.value.reason == "other"
    assert "before window functions without before_group_by" in failure.value.hint
    sql.write_text("SELECT count(DISTINCT id) FROM orders o GROUP BY id")
    assert run_checks(cfg, ["after"])["failed_checks"] == 0
    sql.write_text("SELECT count(DISTINCT id) FROM orders o JOIN payments USING (id) GROUP BY id")
    assert run_checks(cfg, ["after"])["checks"][0]["result"]["input_rows"] == 0
    sql.write_text("SELECT count(DISTINCT id) FROM orders o JOIN payments USING (order_id) GROUP BY id")
    with pytest.raises(CheckError) as failure:
        run_checks(cfg, ["after"])
    assert failure.value.reason == "join_condition"
    assert "USING" in failure.value.hint
    assert 'value = "MEASURE"' in failure.value.hint
    assert "full group key in both outputs" in failure.value.hint
    assert "one check each" in failure.value.hint
    assert "misses changed totals" in failure.value.hint
    assert "Fix the report" not in failure.value.hint
    sql.write_text("SELECT count(DISTINCT o.id) FROM orders o RIGHT JOIN payments p ON o.id=p.id GROUP BY o.id")
    with pytest.raises(CheckError) as failure:
        run_checks(cfg, ["after"])
    assert failure.value.reason == "join_type"
    assert "Only inner and left joins" in failure.value.hint


def test_using_join_hint(tmp_path):
    folder = copytree(DEMO.parent, tmp_path / "audit")
    (folder / "cte_report.sql").write_text("SELECT o.id FROM orders o JOIN payments p USING (order_id)")
    with pytest.raises(CheckError) as failure:
        run_checks(folder / "agent.toml", ["after"])
    assert failure.value.reason == "join_condition"
    assert "each USING name exists unambiguously on both sides" in failure.value.hint


def test_unknown_shape_reason(monkeypatch):
    from sqlwhy.query import UnsupportedSQLShape

    def reject(*args, **kwargs):
        raise UnsupportedSQLShape("private_message", reason="private_code")

    monkeypatch.setattr(project, "audit_rows", reject)
    with pytest.raises(CheckError) as failure:
        run_checks(DEMO)
    assert failure.value.reason == "other"
    assert "private" not in str(failure.value)
    assert str(UnsupportedSQLShape("legacy")) == "legacy"


def test_agent_hides_guarded_audit_example_failure(tmp_path):
    cfg = tmp_path / "sqlwhy.toml"
    cfg.write_text('version=1\ntables.t="input.csv"\n[[checks]]\nname="keep"\ntype="audit"\n'
                   'key="id"\nexpect_rows=0\nsql="report.sql"\n')
    (tmp_path / "input.csv").write_text("id,s\n81001,1\n81002,PRIVATE_BAD\n")
    (tmp_path / "report.sql").write_text(
        "WITH a AS (SELECT id, s FROM t WHERE s::INT > 0 AND id > 0) SELECT id FROM a WHERE id = 81001")
    with pytest.raises(CheckError, match="Totals succeeded") as failure:
        run_checks(cfg)
    assert run_checks(cfg, **failure.value.retry)["failed_checks"] == 1
    assert failure.value.__cause__ is failure.value.__context__ is None
    assert "PRIVATE_BAD" not in "".join(traceback.format_exception(failure.value))


@pytest.mark.parametrize("key", [None, '""', '"o.id,private_id"', '["o.id","private_id"]', '"private_id"'])
def test_invalid_audit_key_can_be_isolated(tmp_path, key):
    folder = copytree(DEMO.parent, tmp_path / "audit")
    cfg = folder / "agent.toml"
    cfg.write_text(cfg.read_text().replace('key = "o.id"', '' if key is None else f'key = {key}', 1))
    (folder / "cte_broken.sql").write_text("SELECT o.id FROM orders o")
    with pytest.raises(CheckError) as failure:
        run_checks(cfg, limit=0)
    error = failure.value
    assert error.reason == "invalid_key"
    assert "private_id" not in str(error)
    assert error.next_call == {"names": ["after"], "limit": 0}
    assert run_checks(cfg, **error.next_call)["failed_checks"] == 0


def test_remaining_checks_shrink_in_project_order(tmp_path):
    folder = copytree(DEMO.parent, tmp_path / "audit")
    cfg = folder / "agent.toml"
    (folder / "cte_broken.sql").write_text("SELECT id FROM orders OFFSET 1")
    (folder / "cte_report.sql").write_text("SELECT id, (SELECT 1) FROM orders")
    with pytest.raises(CheckError) as first:
        run_checks(cfg, ["after", "before"])
    assert first.value.reason == "other"
    assert "LIMIT/OFFSET" in first.value.hint
    assert first.value.next_call == {"names": ["after"], "limit": 3}
    with pytest.raises(CheckError) as last:
        run_checks(cfg, **first.value.next_call)
    assert last.value.reason == "expression"
    assert "subquery" in last.value.hint
    assert last.value.next_call is None


@pytest.mark.parametrize("query,reason,hint", [
    ("distinct id from orders", "distinct", "DISTINCT"),
    ("id from orders limit 1", "other", "LIMIT/OFFSET"),
    ("id from orders group by id limit 1", "other", "LIMIT/OFFSET"),
    ("id from orders group by id offset 1", "other", "LIMIT/OFFSET"),
    ("id from orders group by id order by id", "other", "query shape"),
    ("distinct id from orders group by id", "distinct", "DISTINCT"),
    ("id from orders group by id having count(*)>1", "group_by", "separate"),
    ("id from orders group by rollup(id)", "group_by", "separate"),
    ("id from orders group by cube(id)", "group_by", "separate"),
    ("id from orders group by grouping sets ((id),())", "group_by", "separate"),
    ("id from orders group by all", "group_by", "separate"),
    ("id from orders", "group_by", "omit before_group_by"),
    ("id from orders order by id", "other", "omit before_group_by"),
    ("row_number() over () from orders group by id", "window_function", "ranks"),
    ("id from orders group by id window w as ()", "window_function", "ranks"),
    ("count(*) filter(where id>0) from orders group by id", "aggregate", "aggregates"),
    ("count(distinct id+1) from orders group by id", "aggregate", "aggregates"),
    ("id+1 from orders group by id", "expression", "expression"),
    ("coalesce(sum(id), 0) from orders group by id", "expression", "expression"),
    ("coalesce(row_number() over (), 0) from orders group by id", "expression", "expression"),
    ("(select 1) from orders group by id", "expression", "subquery"),
])
def test_group_input_refusal(tmp_path, query, reason, hint):
    folder = copytree(DEMO.parent, tmp_path / "audit")
    cfg = folder / "agent.toml"
    cfg.write_text(cfg.read_text() + "\nbefore_group_by = true\n")
    (folder / "cte_report.sql").write_text("select " + query)
    with pytest.raises(CheckError) as failure:
        run_checks(cfg, ["after"])
    assert failure.value.reason == reason
    assert hint in failure.value.hint
    assert "before_group_by = true" not in failure.value.hint
    if hint in ("DISTINCT", "LIMIT/OFFSET"):
        assert "saved-output diff" in failure.value.hint
        assert "Nothing besides the key? Compare keys only." in failure.value.hint
        assert "omit before_group_by" not in failure.value.hint
    if hint in ("separate", "ranks", "aggregates"):
        assert "without before_group_by" in failure.value.hint


@pytest.mark.parametrize("sql", [
    "select id from orders o group by id having count(*) > 1",
    "select id from orders o group by rollup(id)",
    "select count(distinct id+1) from orders o group by id",
    "select count(*) filter(where id > 0) from orders o group by id",
    "select id from orders o group by id order by id",
    "select o.id from orders o join payments p on o.id < p.id group by o.id",
    "with x as (select id from orders o group by id) select id from x",
])
def test_ineligible_group_hint(tmp_path, sql):
    folder = copytree(DEMO.parent, tmp_path / "audit")
    (folder / "cte_report.sql").write_text(sql)
    with pytest.raises(CheckError) as failure:
        run_checks(folder / "agent.toml", ["after"])
    assert failure.value.reason == "group_by"
    assert "before_group_by" not in failure.value.hint
    assert "separate query before GROUP BY" in failure.value.hint


@pytest.mark.parametrize("condition, reason", [
    ("USING k", "join_condition"), ("USING (o.id)", "join_condition"), ("USING ()", "join_type"),
])
def test_using_syntax_hint(tmp_path, condition, reason):
    folder = copytree(DEMO.parent, tmp_path / "audit")
    (folder / "cte_report.sql").write_text(f"SELECT o.id FROM orders o JOIN payments p {condition}")
    with pytest.raises(CheckError) as failure:
        run_checks(folder / "agent.toml", ["after"])
    assert failure.value.reason == reason
    assert "USING (k)" in failure.value.hint
    assert "comparable types" not in failure.value.hint


def test_using_forward_cte_preserves_other_checks(tmp_path):
    folder = copytree(DEMO.parent, tmp_path / "audit")
    cfg = folder / "agent.toml"
    (folder / "cte_broken.sql").write_text("""
        WITH first AS (SELECT orders.id FROM orders JOIN later USING (id)),
             later AS (SELECT id FROM first)
        SELECT * FROM later
    """)
    with pytest.raises(CheckError) as failure:
        run_checks(cfg)
    assert failure.value.reason == "cte"
    assert failure.value.next_call == {"names": ["after"], "limit": 3}
    assert run_checks(cfg, **failure.value.next_call)["failed_checks"] == 0


@pytest.mark.parametrize("joins, reason, hint", [
    ("RIGHT JOIN payments p USING(id)", "join_condition", "RIGHT JOIN"),
    ("FULL JOIN payments p USING(id)", "join_condition", "Only inner and left"),
    ("JOIN payments p USING(id) NATURAL JOIN payments q", "multiple_joins", "NATURAL JOIN"),
    ("JOIN payments p USING(id) RIGHT JOIN payments q ON o.id=q.id", "multiple_joins", "RIGHT JOIN"),
    ("JOIN payments p ON o.id=p.id RIGHT JOIN payments q ON o.id=q.id", "multiple_joins", "RIGHT JOIN"),
    ("JOIN payments p USING(id) LEFT JOIN payments q USING(missing)", "join_condition", "each USING name"),
])
def test_unsupported_joins_keep_codes_and_name_the_type(tmp_path, joins, reason, hint):
    folder = copytree(DEMO.parent, tmp_path / "audit")
    (folder / "cte_report.sql").write_text(f"SELECT o.id FROM orders o {joins}")
    with pytest.raises(CheckError) as failure:
        run_checks(folder / "agent.toml", ["after"])
    assert failure.value.reason == reason
    assert hint in failure.value.hint


def test_grouped_key_and_mixed_join_guidance(tmp_path):
    folder = copytree(DEMO.parent, tmp_path / "audit")
    cfg = folder / "agent.toml"
    cfg.write_text(cfg.read_text().replace('key = "o.id"', 'key = "o.unknown"'))
    sql = folder / "cte_report.sql"
    sql.write_text("SELECT id FROM orders o GROUP BY id")
    with pytest.raises(CheckError) as failure:
        run_checks(cfg, ["after"])
    assert "existing source key" in failure.value.hint
    cfg.write_text(cfg.read_text() + "\nbefore_group_by = true\n")
    sql.write_text("SELECT id FROM orders o JOIN payments p USING(id) JOIN payments q ON o.id=q.id GROUP BY id")
    with pytest.raises(CheckError) as failure:
        run_checks(cfg, ["after"])
    assert "separate ungrouped query with one join per CTE" in failure.value.hint
    assert "saved-output diff" in failure.value.hint
    # The advice works: the same joins without grouping, one per CTE.
    cfg.write_text(cfg.read_text().replace("o.unknown", "o.id").replace("before_group_by = true", ""))
    sql.write_text("WITH p AS (SELECT o.id FROM orders o LEFT JOIN payments p USING(id)) "
                   "SELECT p.id FROM p LEFT JOIN payments q ON p.id=q.id")
    assert run_checks(cfg, ["after"])["checks"][0]["type"] == "audit"


def test_examples_only_retry_preserves_other_checks(tmp_path):
    cfg = tmp_path / "agent.toml"
    cfg.write_text('version=1\ndatabase="data.duckdb"\n' + "".join(
        f'[[checks]]\nname="{name}"\ntype="audit"\nkey="k"\nexpect_rows=1\nsql="{name}.sql"\n'
        for name in ("first", "mixed", "last")))
    with duckdb.connect(str(tmp_path / "data.duckdb")) as db:
        db.execute("""
            CREATE TABLE a AS SELECT * FROM (VALUES ('01'), ('true')) t(k);
            CREATE TABLE b AS SELECT 'true' AS k;
            CREATE TABLE c AS SELECT true AS k;
        """)
    for name in ("first", "last"):
        (tmp_path / f"{name}.sql").write_text("SELECT k FROM a")
    (tmp_path / "mixed.sql").write_text("SELECT * FROM a JOIN b USING(k) JOIN c USING(k)")
    with pytest.raises(CheckError) as failure:
        run_checks(cfg, limit=2)
    err = failure.value
    assert err.retry == {"names": ["mixed"], "limit": 0}
    assert "limit" in err.hint and "totals" in err.hint
    assert err.next_call == {"names": ["first", "last"], "limit": 2}
    assert run_checks(cfg, **err.next_call)["failed_checks"] == 0
    assert run_checks(cfg, **err.retry)["checks"][0]["result"]["violation_count"] == 1
