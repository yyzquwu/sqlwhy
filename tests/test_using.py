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
    ('JOIN payments p ON o.region=p.region JOIN receipts USING ("Order ID")', "Mixed ON and USING"),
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


@pytest.mark.parametrize("names", ["region,", "region,region", "region,REGION", "region,REGION,"])
def test_using_list_preserves_spelling_and_multiplicity(db, names):
    clause = f"JOIN payments USING ({names})"
    sql = f"SELECT * FROM orders {clause}"
    result = audit_rows(db, sql, "region", 1)
    assert result["report_rows"] == len(db.execute(sql).fetchall()) == 6
    assert result["examples"][0]["stages"][1]["clause"] == clause


def test_virtual_rowid_first_visible_star_member(db):
    db.execute("""
        CREATE TABLE a(id INTEGER);
        INSERT INTO a VALUES (10), (11);
        CREATE TABLE b(label VARCHAR, rowid BIGINT);
        INSERT INTO b VALUES ('first', 0), ('again', 0);
    """)
    sql = "SELECT *, a.id AS audit_id FROM a LEFT JOIN b USING (rowid) LEFT JOIN b c USING (rowid)"
    rows = db.execute(sql + " ORDER BY id")
    assert [col[0] for col in rows.description] == ["id", "label", "rowid", "label", "audit_id"]
    assert rows.fetchall()[-1] == (11, None, 1, None, 11)
    result = audit_rows(db, sql, "id", 1)
    assert result["report_rows"] == 5
    assert [s["after"] for s in result["examples"][0]["stages"]] == [1, 2, 4]


def test_later_join_early_cast_allows_totals(db):
    db.execute("""
        CREATE TABLE a(k VARCHAR);
        INSERT INTO a VALUES ('01'), ('true');
        CREATE TABLE b(k VARCHAR);
        INSERT INTO b VALUES ('true');
        CREATE TABLE c(k BOOLEAN);
        INSERT INTO c VALUES (true);
    """)
    sql = "SELECT * FROM a JOIN b USING (k) JOIN c USING (k)"
    assert db.execute(sql).fetchall() == [("true",)]
    assert audit_rows(db, sql, "k", 1, limit=0)["report_rows"] == 1
    try:
        trace = trace_row(db, sql, "k", "01")
    except duckdb.ConversionException as err:
        assert "Conversion error in JOIN trace" in str(err)
        assert "Compare saved outputs with diff" in str(err)
    else:
        assert [s["after"] for s in trace["stages"]] == [1, 0, 0]
        assert trace["stages"][2]["unmatched_source_rows"] == 0


def test_count_distinct_using_preserves_composite_input_counts(db):
    sql = f'SELECT channel, COUNT(DISTINCT p."order id") FROM orders o {JOIN} GROUP BY channel'
    assert sorted(db.execute(sql).fetchall()) == [("shop", 0), ("web", 1)]
    result = audit_rows(db, sql, KEY, 1, before_group_by=True)
    assert (result["source_keys"], result["input_rows"], result["violation_count"]) == (3, 4, 1)
    example, = result["examples"]
    assert example["target"]["value"] == [1, "US"]
    assert [stage["after"] for stage in example["stages"]] == [1, 2]


@pytest.mark.parametrize("kind, preserved", [("INNER", 0), ("LEFT", 1)])
def test_generated_key_on_unmatched_row(db, kind, preserved):
    db.execute("""
        CREATE TABLE a AS SELECT 2 AS k;
        CREATE TABLE b AS SELECT 2 AS k;
        CREATE TABLE d(x INTEGER, k INTEGER GENERATED ALWAYS AS (coalesce(x, 0)));
        INSERT INTO d VALUES (1);
    """)
    sql = f"SELECT a.k FROM a JOIN b USING(k) {kind} JOIN d USING(k)"
    stage = trace_row(db, sql, "a.k", 2)["stages"][-1]
    assert stage["matched_pairs"] == stage["matched_source_rows"] == 0
    assert stage["unmatched_source_rows"] == 1
    assert stage["preserved_unmatched_rows"] == stage["after"] == preserved
    assert stage["removed_source_rows"] == 1 - preserved


def test_using_does_not_mask_earlier_binding_error(db):
    sql = "WITH p AS (SELECT region FROM orders WHERE missing=1) SELECT * FROM p JOIN payments USING(region)"
    with pytest.raises(duckdb.BinderException, match="CTE 'p': .*missing"):
        audit_rows(db, sql, "region", 1)


@pytest.mark.parametrize("clause", ["NATURAL JOIN receipts", "RIGHT JOIN receipts r ON o.region=r.region"])
def test_mixed_join_type_precedes_split_advice(db, clause):
    sql = f"SELECT o.region FROM orders o JOIN payments USING(region) {clause}"
    with pytest.raises(UnsupportedSQLShape, match=clause.split()[0]) as failure:
        audit_rows(db, sql, "region", 1)
    assert failure.value.reason == "multiple_joins"
    assert "one join per CTE" not in str(failure.value)


@pytest.mark.parametrize("join", ["ON o.region=p.region", "USING(region)"])
@pytest.mark.parametrize("tail", ["USING SAMPLE 10% (system", "WHERE o.using =", "ORDER BY o.using +"])
def test_unparseable_sql_keeps_syntax_error(db, join, tail):
    with pytest.raises(ValueError, match="Invalid DuckDB SQL"):
        audit_rows(db, f"SELECT o.region FROM orders o JOIN payments p {join} {tail}", "region", 1)
