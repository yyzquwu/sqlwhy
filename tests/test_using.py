"""Native DuckDB USING binding, projection lineage and join evidence."""

import duckdb
import pytest

from sqlwhy import audit_rows, trace_row
from sqlwhy.query import UnsupportedSQLShape


@pytest.fixture
def db():
    with duckdb.connect() as con:
        con.execute("""
            CREATE TABLE orders(channel VARCHAR, "Order ID" INTEGER, region VARCHAR COLLATE nocase);
            INSERT INTO orders VALUES ('web',1,'US'), ('shop',2,'UK'), ('web',NULL,'US');
            CREATE TABLE payments(amount INTEGER, region VARCHAR, "order id" BIGINT);
            INSERT INTO payments VALUES (5,'us',1), (7,'us',1), (9,'us',NULL);
            CREATE TABLE receipts("Order ID" BIGINT);
            INSERT INTO receipts VALUES (1),(1),(2);
        """)
        yield con


JOIN = 'left OUTER JOIN payments p USING ("order ID", REGION)'
KEY = ['o."Order ID"', "region"]


@pytest.mark.parametrize("projection", ["*", "o.*", 'p.*, o."Order ID" AS k, region AS r',
                                        '*, "Order ID" AS k, region AS r'])
def test_star_positions_and_left_key(db, projection):
    sql = f'SELECT {projection} FROM orders o {JOIN} WHERE p."order id" IS NOT NULL ORDER BY o."Order ID"'
    result = audit_rows(db, sql, KEY, 1)
    assert result["report_rows"] == 2
    assert result["violation_count"] == 3
    assert [(ex["target"]["value"], ex["output_rows"]) for ex in result["examples"]] == [
        ([None, "US"], 0), ([1, "US"], 2), ([2, "UK"], 0)]
    assert result["examples"][0]["stages"][1]["unmatched_source_rows"] == 1
    assert result["examples"][1]["stages"][1]["clause"] == JOIN


def test_native_spelling_and_types(db):
    sql = f'SELECT *, p.* FROM orders o {JOIN} WHERE "Order ID" = 1 ORDER BY p.amount'
    rows = db.execute(sql)
    assert [c[0] for c in rows.description] == [
        "channel", "Order ID", "region", "amount", "amount", "region", "order id"]
    assert [str(rows.description[i][1]) for i in (1, 6)] == ["INTEGER", "BIGINT"]
    assert rows.fetchone() == ("web", 1, "US", 5, 5, "us", 1)
    trace = trace_row(db, sql, KEY, [1, "us"])
    assert trace["output_rows"] == 2


def test_chain_reuses_left_value_after_miss(db):
    sql = f'SELECT * FROM orders o {JOIN} JOIN receipts USING ("Order ID")'
    result = audit_rows(db, sql, KEY, 0)
    assert result["report_rows"] == 5
    assert [[s["after"] for s in ex["stages"]] for ex in result["examples"]] == [[1, 2, 4], [1, 1, 1]]
    cte = f'WITH t AS (SELECT * FROM orders o {JOIN}) SELECT * FROM t JOIN receipts USING ("Order ID")'
    assert audit_rows(db, cte, KEY, 0)["report_rows"] == 5


@pytest.mark.parametrize("column", ['"Order ID"', 'o."Order ID"', 'p."order id"', "channel"])
def test_grouped_inputs(db, column):
    sql = f'SELECT {column}, SUM(amount), COUNT(*) FROM orders o {JOIN} GROUP BY {column}'
    result = audit_rows(db, sql, KEY, 1, before_group_by=True)
    assert (result["input_rows"], result["violation_count"]) == (4, 1)


def test_right_key_and_ambiguous_projection(db):
    sql = f'SELECT p."order id" FROM orders o {JOIN}'
    with pytest.raises(ValueError, match="source table"):
        audit_rows(db, sql, 'p."order id"', 1)
    with pytest.raises(UnsupportedSQLShape, match="projected directly"):
        audit_rows(db, sql, '"Order ID"', 1)
    with pytest.raises(UnsupportedSQLShape, match="ambiguous"):
        audit_rows(db, f"SELECT o.*, p.* FROM orders o {JOIN}", "region", 1)


@pytest.mark.parametrize("clause, reason", [
    ("JOIN payments USING (amount)", "left side"),
    ("JOIN payments USING (channel)", "right side"),
    ('JOIN payments p ON o.region=p.region JOIN receipts USING ("Order ID")', "one join per CTE"),
    ("NATURAL JOIN payments", "NATURAL"),
])
def test_invalid_join(db, clause, reason):
    with pytest.raises(UnsupportedSQLShape, match=reason):
        audit_rows(db, f"SELECT * FROM orders o {clause}", "region", 1)


def test_right_collation_does_not_merge_source_keys(db):
    db.execute("""
        CREATE TABLE a(id VARCHAR);
        INSERT INTO a VALUES ('Red'), ('red'), (NULL);
        CREATE TABLE b(id VARCHAR COLLATE nocase);
        INSERT INTO b VALUES ('RED'), ('RED'), (NULL);
    """)
    result = audit_rows(db, "SELECT id FROM a JOIN b USING (id)", "id", 1)
    assert [(ex["target"]["value"], ex["output_rows"]) for ex in result["examples"]] == [
        (None, 0), ("Red", 2), ("red", 2)]
    db.execute("CREATE TABLE c(id VARCHAR COLLATE noaccent)")
    with pytest.raises(UnsupportedSQLShape, match="collation"):
        trace_row(db, "SELECT * FROM b JOIN c USING (id)", "id", "red")


def test_later_join_uses_column_introduced_on_right(db):
    db.execute("CREATE TABLE fees AS SELECT 5 AS amount")
    sql = f'SELECT * FROM orders o {JOIN} JOIN fees USING (amount)'
    result = audit_rows(db, sql, KEY, 0)
    example, = result["examples"]
    assert [stage["after"] for stage in example["stages"]] == [1, 2, 1]
    assert example["stages"][2]["unmatched_source_rows"] == 1
