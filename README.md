# sqlwhy

**sqlwhy finds the join or filter that dropped or duplicated rows in a DuckDB report**, even when the total row count looks right.

Audit every key, trace one ID through common table expressions (CTEs), or compare two saved outputs.

## Try the two-order example

Run the self-contained demo from any directory with [uv](https://docs.astral.sh/uv/getting-started/installation/).

```sh
uvx --python 3.12 sqlwhy demo cte-audit
```

Expect **2 violations** and exit code **1**. Two orders go in. Both output rows belong to order 41.

| Order | Source rows | After the left join | After `WHERE status = 'settled'` |
| --- | ---: | ---: | ---: |
| 41 | 1 | 2 | 2 |
| 42 | 1 | 1 | 0 |
| **Total** | **2** | **3** | **2** |

Order 41 has two settled payments. Order 42 has none, so its status is SQL `NULL` and the filter drops the order. The repair joins to the primary payment and keeps unpaid orders.

![Terminal demo of sqlwhy finding a duplicated order and a missing order, then passing the repaired report](https://raw.githubusercontent.com/yyzquwu/sqlwhy/v2.4.0/docs/audit.gif)

[Broken SQL](https://github.com/yyzquwu/sqlwhy/blob/v2.4.0/examples/audit/cte_broken.sql) · [Repaired SQL](https://github.com/yyzquwu/sqlwhy/blob/v2.4.0/examples/audit/cte_report.sql) · [CLI, suite format and Python API contracts](https://github.com/yyzquwu/sqlwhy/blob/v2.4.0/docs/contracts.md)

## Install

Use Python 3.11+ in a virtual environment. Run `sqlwhy` or `python -m sqlwhy`.

```sh
python -m pip install sqlwhy
sqlwhy demo flat-counts
```

sqlwhy requires DuckDB `>=1.5.6,<1.6`. For other versions, export CSV or Parquet and compare in an isolated environment or with `uvx`.

## Check an agent's SQL change

Start in an empty directory with a Python 3.11+ virtual environment. The filter drops order 2.

```sh
python -m pip install sqlwhy==2.4.0
printf 'id\n1\n2\n' > orders.csv
echo 'SELECT id FROM orders WHERE id = 1' > report.sql
cat > sqlwhy.toml <<'TOML'
version = 1
[tables]
orders = "orders.csv"
[[checks]]
name = "orders"
type = "audit"
sql = "report.sql"
key = "id"
expect_rows = 1
TOML

sqlwhy-agent --describe
echo '{}' | sqlwhy-agent --project sqlwhy.toml --call list_checks
echo '{"names":["orders"]}' | sqlwhy-agent --project sqlwhy.toml --call run_checks
```

`list_checks` shows the `orders` audit with `expected_rows: 1`. `run_checks` returns `failed_checks: 1`, `passed: false` and `violation_count: 1`. Completed calls exit 0. Use `sqlwhy check` for a failing CI exit code.

Point `--project` at a trusted suite with non-sensitive names. Use names from `list_checks` or omit `names` to run all checks in one read-only snapshot. Calls accept no SQL or paths. Results omit keys, values, SQL and filenames.

For [MCP](https://modelcontextprotocol.io/specification/2025-11-25/server/tools), replace the example path with the absolute path to your TOML file.

```sh
uvx --python 3.12 --from 'sqlwhy[mcp]==2.4.0' sqlwhy-agent --project /absolute/path/to/sqlwhy.toml --mcp
```

```json
{"mcpServers":{"sqlwhy":{"command":"uvx","args":["--python","3.12","--from","sqlwhy[mcp]==2.4.0","sqlwhy-agent","--project","/absolute/path/to/sqlwhy.toml","--mcp"]}}}
```

- Even a partial run loads all configured sources.
- Limits are 32 checks, 128 characters per name and 0–5 examples per check (default 3). Examples show up to eight stage changes. Totals cover all keys.
- `--call` reads one UTF-8 JSON object up to 64 KiB. Errors exit 2 on stderr. Recognized unsupported SQL shapes and invalid audit keys include a [reason code](https://github.com/yyzquwu/sqlwhy/blob/v2.4.0/docs/contracts.md#agent-errors) and a hint in `error`. MCP includes both in error text.
- A refused batch returns no results. If present, `next` (MCP `Next:`) is the whole argument object for `run_checks`. For `example_trace`, run `retry` immediately with its supplied `limit: 0` for totals. Otherwise correct the check before retrying.
- Import `list_checks`, `run_checks` and `CheckError` from `sqlwhy.agent`. Use `err.next_call` if present. Follow the hint for `run_checks(project, **err.retry)`.

If you add a second check that uses `SELECT DISTINCT`, `run_checks` with `{}` refuses the batch and returns this `next` value to rerun `orders`:

```json
{"names":["orders"],"limit":3}
```

## Audit every key

For repository examples, start in the unpacked [source distribution](https://pypi.org/project/sqlwhy/2.4.0/#files). On identical inputs the first audit exits 1, the second 0.

```sh
(
  cd examples/audit
  sqlwhy audit cte_broken.sql --table orders=orders.csv --table payments=payments.csv --key o.id --expect-rows 1
  sqlwhy audit cte_report.sql --table orders=orders.csv --table payments=payments.csv --key o.id --expect-rows 1
)
```

Substitute your report, database and source key:

```sh
sqlwhy audit report.sql --db warehouse.duckdb --key o.id --expect-rows 1
```

An ordinary audit checks **each distinct key** from the leftmost table. Carry each column directly through every SELECT under a unique name, e.g. `o.id AS order_id`. Three surviving rows with the same key count as three. Missing keys count as zero. An empty source has no keys.

Expect one row only if every source key should survive once. Intentional exclusions count as violations too.

The CLI counts all violations in one snapshot and explains up to five failing keys by default, NULLs first. Use `--limit 0` for counts only or `--json` for full example stages.

### Two-column keys

For stock per SKU and site, audit or diff with `--key sku --key site`. Trace a pair with `--trace sku=A --trace site=NULL`. Use `key = ["sku", "site"]` in TOML and the same list in Python with matching trace values. Use distinct columns. Key comparisons match NULLs in the same position.

**2.3.0 and earlier silently use only the last repeated `--key`, `--after-key` or `--trace`.**

### Check rows before GROUP BY

For revenue by customer, add `--before-group-by` to check each order ID, even if absent from the output. **A pass says nothing about totals.** If a filter intentionally excludes orders, compare grouped values with a trusted output instead.

```sh
sqlwhy audit revenue.sql --db warehouse.duckdb --key order_id --expect-rows 1 --before-group-by
```

Set `before_group_by = true` in TOML or `before_group_by=True` in `audit_rows`. This [input audit](https://github.com/yyzquwu/sqlwhy/blob/v2.4.0/docs/contracts.md#optional-group-by-input-audit) requires a single SELECT with a plain final `GROUP BY`. Even with `COUNT(DISTINCT column)`, it counts duplicate inputs.

## Trace one ID

```sh
sqlwhy examples/report.sql --table orders=examples/orders.csv --table payments=examples/payments.csv --trace o.id=42
sqlwhy examples/report.sql --table orders=examples/orders.csv --table payments=examples/payments.csv --trace o.id=41 --expect-rows 1
```

The second command passes. Substitute `examples/payments_fanout.csv` for the payments file and it fails with `Expected row count 1, got 2.`

- `--trace` accepts an unqualified key, the left table alias or an unambiguous base table name. Bare `NULL` means SQL NULL. Leading zeros in `0042` survive for text IDs.
- Integer and DECIMAL keys require an exactly representable target. For example, `--trace id=1.1` on an INTEGER key exits 2. FLOAT and DOUBLE keys still use DuckDB’s nearest-value comparison.
- DATE and plain TIMESTAMP require exact strings or Python `date` or `datetime` targets. Invalid strings fail even on empty tables. DuckDB can round targets for other temporal types.
- `--expect` checks `present`, `removed` or `source_absent`. Combine `--expect removed --expect-rows 0` to require that the ID existed in the source and disappeared.
- Filters normally show TRUE, FALSE and UNKNOWN counts with samples. If evaluating a guarded cast separately could fail, native counts mark discarded rows `UNCLASSIFIED`, with a `null` JSON breakdown and no samples.
- Trace stage errors omit values because isolated stages can read other rows. Even when totals or an ordered report succeed, check the target type or run the step separately. For totals alone try `sqlwhy audit --limit 0`. Input file errors may quote lines.

## Compare two report outputs

Use the same snapshot and include the full group key in both outputs. For `SELECT id, sum(v) AS total FROM a GROUP BY id`, key by `id`. Using the total as key can hide swaps between groups. For multiple rows per key, add a column like `lot` to catch swaps within groups.

Compare each measure separately with `--value MEASURE`, TOML `value = "MEASURE"` or Python `diff_rows(..., value="MEASURE")`. Substitute the column name. Repeating `--value` exits 2. Saved outputs can come from SQL beyond the [trace scope](https://github.com/yyzquwu/sqlwhy/blob/v2.4.0/README.md#scope).

```sh
sqlwhy diff old new --table old=before.parquet --table new=after.parquet --key order_id --value total
sqlwhy diff previous_discounts current_discounts --db warehouse.duckdb --key code --value discount_amount
```

Omit `--value` for key-only outputs like `SELECT DISTINCT id`. This counts rows per key and misses changed totals. A pass carries that warning in text, Markdown and agent `scope`.

For renamed keys, supply one `--after-key` per column in matching order. Corresponding columns must have matching supported DuckDB types. Row order is ignored. Text comparisons use exact UTF-8 bytes.

`--value` compares frequencies per key, including duplicates and NULLs. In the Shopify fixture, one discount changed from 10 to 5 with one row on each side. In the JSON output, `modified_keys` is 1 and the first example identifies `save5`. [Executable comparison](https://github.com/yyzquwu/sqlwhy/blob/v2.4.0/tests/test_diff_values.py)

## Run checks in CI

Use one TOML suite with a DuckDB `database` or a `[tables]` map of CSV and Parquet files. Paths are relative to the suite. After installing sqlwhy, run all checks in one read-only transaction:

```yaml
- name: Check reports
  shell: bash
  run: sqlwhy check examples/audit/sqlwhy.toml --markdown >> "$GITHUB_STEP_SUMMARY"
```

[Runnable suite](https://github.com/yyzquwu/sqlwhy/blob/v2.4.0/examples/audit/sqlwhy.toml) · [CI workflow](https://github.com/yyzquwu/sqlwhy/blob/v2.4.0/.github/workflows/test.yml) · [audit benchmark](https://github.com/yyzquwu/sqlwhy/blob/v2.4.0/benchmarks/README.md)

| Exit | Meaning |
| ---: | --- |
| 0 | The supplied expectations passed, or a trace completed without expectations. |
| 1 | An expectation failed or a diff found changes. Read stdout for the report, including when using `--json`. |
| 2 | The command could not complete. Check stderr for invalid input, unsupported SQL or execution errors. |

## Python API

Provide `orders(id)` in `warehouse.duckdb` and a UTF-8 `report.sql` selecting `orders.id` directly.

```python
from pathlib import Path

import duckdb
from sqlwhy import audit_rows, trace_row

with duckdb.connect("warehouse.duckdb", read_only=True) as con:
    sql = Path("report.sql").read_bytes().decode("utf-8-sig")
    con.execute("BEGIN TRANSACTION READ ONLY")
    audit = audit_rows(con, sql, "orders.id", expected_rows=1, limit=3)
    print(audit["violation_count"])
    result = trace_row(con, sql, "orders.id", 42)
    print(result["status"], result["output_rows"])
    con.commit()
```

For a DECIMAL key, `trace_row` interprets a Python `float` target using its shortest decimal text. Integral floats retain their exact integer value. Use a string or `Decimal` for exact control.

The caller owns the connection and transaction. The CLI opens `--db` read-only or imports each `--table` into memory. DuckDB infers CSV types. Parquet keeps its stored types.

## Scope

Ordinary audits and traces support plain DuckDB SELECTs and linear, nonrecursive `WITH` chains. Each step reads its predecessor and can add a row-level WHERE and INNER or LEFT joins. Use one `ON` equijoin on columns or one or more joins like `LEFT JOIN stock USING (sku, site)`. NULLs never match in joins. Split mixed forms into separate CTEs. Stages follow logical SQL order. Compound filters are explained together.

**New since 2.4.0:** A chain can also start with two independent table imports in either order, each without joins, filters or sorting, followed by a third CTE that joins them once with `ON` or `USING`. Audit the source key of the left import and continue with ordinary linear steps. Ordinary SELECT lists also accept built-in `COALESCE` alongside a directly projected source key.

- Audit keys, composite trace keys, diff keys and selected diff values support booleans, fixed-width integers, decimals, floating-point values, text, blobs, UUIDs, DATE and plain microsecond TIMESTAMP. Other temporal types and nested keys are unsupported in audit and diff. See the [Python contracts](https://github.com/yyzquwu/sqlwhy/blob/v2.4.0/docs/contracts.md#python).
- Ordinary audits (including suite checks) and traces accept `ORDER BY` in the final SELECT or a CTE. Sort by columns, output aliases, one-based positions or `ALL`, with optional `ASC`/`DESC` and `NULLS FIRST`/`LAST`. Explicit sort expressions such as `CAST(...)` and `COLLATE` remain unsupported.
- Only the optional input audit accepts plain `GROUP BY`. Other branches, window functions, QUALIFY, SELECT DISTINCT (including DISTINCT ON), LIMIT, OFFSET, FETCH, arbitrary functions, CTE column lists and materialization hints fall outside the parser's scope. Use projection aliases to rename a key. Qualify ambiguous source columns in filters.
- Traces measure survival before projection. Unordered traces skip SELECT-list conversion errors. Ordered traces evaluate the full report first because sorting can depend on computed values. DuckDB can push filters before casts, so isolated CTEs can fail even if the report succeeds.

Use trusted local queries and deterministic sources. Traces may include source values. Review examples before sharing them. [Report an unsupported SQL shape](https://github.com/yyzquwu/sqlwhy/issues/new?template=unsupported-sql.yml)

## How I checked it

On synthetic data, sqlwhy traced missing rows in an MIT Open Learning report to mismatched platform names in an inner join. DuckDB ran a Stash query whose `SELECT DISTINCT` prevented tracing.

The [ten-case study](https://github.com/yyzquwu/sqlwhy/blob/v2.4.0/research/results.md) documents sources, reductions and counts. All ten reduced pre-fix examples were traceable. Two repairs still use unsupported SQL. These examples cannot estimate general coverage. See [dbt compilation and compatibility results](https://github.com/yyzquwu/sqlwhy/blob/v2.4.0/research/dbt/README.md).

```sh
python -m pip install -e ".[test]"
python -m pytest -q
python research/replay.py
```

MIT licensed.
