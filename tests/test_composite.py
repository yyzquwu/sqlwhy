"""Native tuple counts and independent stage queries for composite keys."""
import json

import duckdb
import pytest

from sqlwhy import audit_rows, check_project, diff_rows, trace_row
from sqlwhy.agent_cli import _call
from sqlwhy.cli import main


@pytest.fixture
def stock():
    with duckdb.connect() as con:
        con.execute("""
            CREATE TABLE stock(sku VARCHAR, site VARCHAR, id INT);
            INSERT INTO stock VALUES ('a,b','c',1), ('a','b,c',2), ('a','b,c',3),
                (NULL,'北',4), (NULL,'南',5), ('x',NULL,6), (NULL,NULL,7), (NULL,NULL,8);
            CREATE TABLE flags(id INT, ok BOOLEAN);
            INSERT INTO flags VALUES (1,true),(1,true),(2,false),(3,NULL),(4,true),(6,false),(7,true)
        """)
        yield con


JOIN = " FROM stock s JOIN flags f ON s.id=f.id"
REPORT = "SELECT s.site, s.sku" + JOIN + " WHERE f.ok"


@pytest.mark.parametrize("mode", ["plain", "chain", "inputs"])
def test_tuple_counts_and_stages(stock, mode):
    sql = REPORT
    if mode == "chain":
        sql = ("WITH j AS (SELECT s.site AS loc, s.sku AS a, s.sku AS b, f.ok" + JOIN +
               ") SELECT loc, b FROM j WHERE ok ORDER BY b")
    if mode == "inputs":
        sql = "SELECT site, count(*)" + JOIN + " WHERE f.ok GROUP BY site"
    keys = ["s.sku", "site"]
    result = audit_rows(stock, sql, keys, 1, limit=20, before_group_by=mode == "inputs")
    rows = stock.execute("""
        SELECT sku, site, count(*) FROM stock GROUP BY sku, site
        ORDER BY sku NULLS FIRST, site NULLS FIRST
    """).fetchall()
    outputs = stock.execute(REPORT).fetchall()
    failures = [(a, b) for a, b, _ in rows if outputs.count((b, a)) != 1]
    assert result["source_rows"] == sum(n for _, _, n in rows)
    assert result["source_keys"] == len(rows)
    assert result["input_rows" if mode == "inputs" else "report_rows"] == len(outputs)
    assert result["violation_count"] == len(failures)
    assert [t["target"]["value"] for t in result["examples"]] == list(map(list, failures))
    for sku, site, n in rows:
        target = (sku, site)
        trace = trace_row(stock, REPORT if mode == "inputs" else sql, keys, target)
        if target in failures:
            assert trace == result["examples"][failures.index(target)]
        counts = stock.execute("""
            SELECT count(f.id), count(*) FILTER (WHERE ok), count(*) FILTER (WHERE NOT ok),
                   countif(ok IS NULL AND f.id IS NOT NULL),
                   countif(f.id IS NULL)
            FROM stock s LEFT JOIN flags f ON s.id=f.id
            WHERE (sku, site) IS NOT DISTINCT FROM (?, ?)
        """, target).fetchone()
        joined, kept, rejected, unknown, missing = counts
        source, join, where = trace["stages"]
        assert (source["after"], join["after"], where["after"]) == (n, joined, kept)
        assert (join["unmatched_source_rows"], join["matched_pairs"]) == (missing, joined)
        assert where["truth_counts"] == {"TRUE": kept, "FALSE": rejected, "UNKNOWN": unknown}
        assert trace["output_rows"] == outputs.count((site, sku))
        assert trace["status"] == ("present" if kept else "removed")
        assert join["matched_source_rows"] == n - missing
        assert (join["before"], where["before"]) == (n, joined)


def test_mixed_quoted_exact_and_long(stock):
    text = "猫" * 100000
    stock.execute("""CREATE TABLE mixed AS SELECT ? AS "s,k", DATE '2024-02-29' AS d,
                     12345678901234567890.12::DECIMAL(30,2) AS price, 7 AS n""", [text])
    keys = ('"s,k"', "d", "price", "n")
    sql = "SELECT * FROM mixed"
    target = [text, "2024-02-29", "12345678901234567890.12", 7]
    trace = trace_row(stock, sql, keys, target)
    assert trace["output_rows"] == stock.execute(
        'SELECT count(*) FROM mixed WHERE "s,k"=? AND d=? AND price=? AND n=?', target).fetchone()[0] == 1
    assert audit_rows(stock, sql, keys, 0)["examples"] == [trace]
    with pytest.raises(ValueError, match="exactly"):
        trace_row(stock, sql, keys, [text, target[1], "1.234", 7])


def test_collated_tuple_is_an_actual_source_row(stock):
    stock.execute("""CREATE TABLE t(a VARCHAR COLLATE NOCASE, b VARCHAR COLLATE NOCASE);
                     INSERT INTO t VALUES ('A','b'), ('a','B')""")
    result = audit_rows(stock, "SELECT * FROM t", ["a", "b"], 1)
    assert result["source_keys"] == 1
    assert result["examples"][0]["target"]["value"] == ["A", "b"]


def test_invalid_components(stock):
    for keys in (["sku", "f.id"], ["sku", "s.SKU"], ["sku", "missing"], ["sku", "id+1"]):
        with pytest.raises(ValueError, match="source"):
            audit_rows(stock, REPORT, keys, 1, limit=0)
        with pytest.raises(ValueError, match="source"):
            trace_row(stock, REPORT, keys, ["x", 1])
    with pytest.raises(ValueError, match="projected directly"):
        audit_rows(stock, "SELECT sku FROM stock", ["sku", "site"], 1)
    with pytest.raises(ValueError, match="one trace value"):
        trace_row(stock, REPORT, ["sku", "site"], ["x"])


def test_saved_diff(stock):
    stock.execute("""CREATE TABLE candidate AS
        SELECT sku AS product, site AS loc, id + 1 AS id FROM stock WHERE id <> 3""")
    result = diff_rows(stock, "stock", "candidate", ["sku", "site"],
                       after_key=["product", "loc"], value="id", limit=20)
    assert (result["before_rows"], result["after_rows"]) == (8, 7)
    assert (result["changed_keys"], result["modified_keys"], result["decreased_keys"]) == (6, 5, 1)
    assert [(*ex["key"], ex["before_rows"], ex["after_rows"]) for ex in result["examples"]] == stock.execute("""
        SELECT sku, site, count(*), countif(id <> 3) FROM stock GROUP BY sku, site
        ORDER BY sku NULLS FIRST, site NULLS FIRST
    """).fetchall()


def test_blank_column_name():
    with duckdb.connect() as con:
        con.execute('CREATE TABLE s AS SELECT 1 AS " ", 2 AS b')
        assert diff_rows(con, "s", "s", [" ", "b"])["changed_keys"] == 0
        with pytest.raises(ValueError, match="source column"):
            audit_rows(con, 'SELECT " ", b FROM s', [" ", "b"], 1)


def test_cli_project_and_agent(tmp_path, capsys):
    sql = tmp_path / "report.sql"
    sql.write_text("SELECT sku, site FROM stock WHERE site IS NOT NULL")
    csv = tmp_path / "stock.csv"
    csv.write_text("sku,site\nPRIVATE,\nPRIVATE,west\n")
    options = [str(sql), "--table", f"stock={csv}", "--json"]
    assert main(["audit", *options, "--key", "sku", "--key", "site", "--expect-rows", "1"]) == 1
    audit = json.loads(capsys.readouterr().out)
    assert main([*options, "--trace", "sku=PRIVATE", "--trace", "site=NULL"]) == 0
    assert audit["examples"] == [json.loads(capsys.readouterr().out)]
    cfg = tmp_path / "suite.toml"
    cfg.write_text("""version=1
tables.stock="stock.csv"
[[checks]]
name="inventory"
type="audit"
sql="report.sql"
key=["sku","site"]
expect_rows=1
[[checks]]
name="compare"
type="diff"
before="stock"
after="stock"
key=["sku","site"]
after_key=["sku","site"]
""")
    assert check_project(cfg)["checks"][0]["result"] == audit
    response = _call("run_checks", {}, cfg)
    assert response["failed_checks"] == 1
    assert response["checks"][0]["result"]["source_keys"] == 2
    assert response["checks"][1]["result"]["changed_keys"] == 0
    for marker in ("PRIVATE", "sku", "site", "SELECT"):
        assert marker not in json.dumps(response)


def test_diff_cli_renamed_keys_and_quoted_trace(tmp_path, capsys):
    db = tmp_path / "data.duckdb"
    with duckdb.connect(str(db)) as con:
        con.execute("""
            CREATE TABLE a AS SELECT 'A=B' AS "s=k", NULL::INT AS loc;
            CREATE TABLE b AS SELECT "s=k" AS product, loc AS site FROM a WHERE false
        """)
    options = ["--db", str(db), "--json"]
    assert main(["diff", "a", "b", *options, "--key", "s=k", "--key", "loc",
                 "--after-key", "product", "--after-key", "site"]) == 1
    diff = json.loads(capsys.readouterr().out)
    assert diff["examples"] == [{"key": ["A=B", None], "before_rows": 1, "after_rows": 0}]
    report = tmp_path / "report.sql"
    report.write_text("SELECT * FROM a")
    assert main([str(report), *options, "--trace", '"s=k"=A=B', "--trace", "loc=NULL"]) == 0
    assert json.loads(capsys.readouterr().out)["output_rows"] == 1


def test_limits_and_missing_component_in_chain(stock):
    limited = audit_rows(stock, REPORT, ["sku", "site"], 1, limit=1)
    assert limited["violation_count"] == 4
    assert len(limited["examples"]) == 1
    assert limited["examples"][0]["target"]["value"] == [None, "南"]
    chain = "WITH x AS (SELECT sku, site FROM stock) SELECT sku FROM x"
    with pytest.raises(ValueError, match="projected directly"):
        audit_rows(stock, chain, ["sku", "site"], 1, limit=0)
    with pytest.raises(ValueError, match="projected directly"):
        trace_row(stock, chain, ["sku", "site"], ["x", None])
    with pytest.raises(ValueError, match="after_key"):
        diff_rows(stock, "stock", "stock", ["sku", "site"], after_key="sku")


def test_grouped_distinct_and_diff_scopes_with_composite_keys(tmp_path, capsys):
    # Both single-column distributions survive the swap. Only the pair identifies it.
    (tmp_path / "stock.csv").write_text("sku,site,qty\na,east,1\na,west,2\nb,east,2\nb,west,1\n")
    (tmp_path / "new.csv").write_text("sku,site,qty\na,east,2\na,west,1\nb,east,1\nb,west,2\n")
    (tmp_path / "report.sql").write_text("SELECT sku, COUNT(DISTINCT site) FROM stock GROUP BY sku")
    cfg = tmp_path / "suite.toml"
    cfg.write_text("""version=1
tables.stock="stock.csv"
tables.candidate="new.csv"
[[checks]]
name="inputs"
type="audit"
sql="report.sql"
key=["sku","site"]
expect_rows=1
before_group_by=true
[[checks]]
name="counts"
type="diff"
before="stock"
after="candidate"
key=["sku","site"]
[[checks]]
name="quantities"
type="diff"
before="stock"
after="candidate"
key=["sku","site"]
value="qty"
""")
    audit, counts, values = _call("run_checks", {}, cfg)["checks"]
    assert audit["type"] == "audit" and audit["passed"]
    assert audit["result"]["source_keys"] == audit["result"]["input_rows"] == 4
    assert audit["scope"].startswith("GROUP BY input rows only")
    assert counts["type"] == "diff" and counts["passed"]
    assert counts["scope"] == "Only rows per key were counted. Values were not compared."
    assert "scope" not in values and values["result"]["modified_keys"] == 4
    assert main(["check", str(cfg)]) == 1
    assert capsys.readouterr().out.count(counts["scope"]) == 1
