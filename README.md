# sqlwhy

**sqlwhy finds the DuckDB join or filter that dropped or duplicated rows**, even when the total count looks right.

Audit every key, trace one ID through common table expressions (CTEs), or compare saved outputs.

## Try the two-order example

Run the self-contained demo from any directory with [uv](https://docs.astral.sh/uv/getting-started/installation/).

```sh
uvx --python 3.12 sqlwhy demo cte-audit
```

Expect **2 violations** and exit **1**. Both output rows belong to order 41.

| Order | Source rows | After the left join | After `WHERE status = 'settled'` |
| --- | ---: | ---: | ---: |
| 41 | 1 | 2 | 2 |
| 42 | 1 | 1 | 0 |
| **Total** | **2** | **3** | **2** |

Order 41 has two settled payments. Order 42 has none, so the filter drops it on a `NULL` status. The repair joins to the primary payment and keeps unpaid orders.

![Terminal demo of sqlwhy finding a duplicated order and a missing order, then passing the repaired report](https://raw.githubusercontent.com/yyzquwu/sqlwhy/v2.5.0/docs/audit.gif)

[Broken SQL](https://github.com/yyzquwu/sqlwhy/blob/v2.5.0/examples/audit/cte_broken.sql) · [Repaired SQL](https://github.com/yyzquwu/sqlwhy/blob/v2.5.0/examples/audit/cte_report.sql) · [CLI, suite format and Python API contracts](https://github.com/yyzquwu/sqlwhy/blob/v2.5.0/docs/contracts.md)

## Install

Use Python 3.11+ in a virtual environment. Run `sqlwhy` or `python -m sqlwhy`.

```sh
python -m pip install sqlwhy
sqlwhy demo flat-counts
```

sqlwhy requires DuckDB `>=1.5.6,<1.6`. For other versions, export CSV or Parquet and compare in an isolated environment or with `uvx`.

## Check an agent's SQL change

In an empty directory with a Python 3.11+ virtual environment, try a filter that drops order 2.

```sh
python -m pip install sqlwhy==2.5.0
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

`list_checks` shows `orders` with `expected_rows: 1`. `run_checks` returns `failed_checks: 1`, `passed: false` and `violation_count: 1`. Completed calls exit 0. Use `sqlwhy check` for CI.

Choose a trusted `--project` with non-sensitive names. Select names from `list_checks` or omit `names` for all checks in one read-only snapshot. Calls accept no SQL or paths. Results omit keys, values, SQL and filenames.

For [MCP](https://modelcontextprotocol.io/specification/2025-11-25/server/tools), replace the example path with the absolute path to your TOML file.

```sh
uvx --python 3.12 --from 'sqlwhy[mcp]==2.5.0' sqlwhy-agent --project /absolute/path/to/sqlwhy.toml --mcp
```

```json
{"mcpServers":{"sqlwhy":{"command":"uvx","args":["--python","3.12","--from","sqlwhy[mcp]==2.5.0","sqlwhy-agent","--project","/absolute/path/to/sqlwhy.toml","--mcp"]}}}
```

- Even a partial run loads all configured sources.
- Limits are 32 checks, 128 characters per name and 0–5 examples per check (default 3). Examples show up to eight stage changes. Totals cover all keys.
- `--call` reads one UTF-8 JSON object up to 64 KiB. Errors exit 2 on stderr. For recognized unsupported SQL or invalid audit keys, read the [reason](https://github.com/yyzquwu/sqlwhy/blob/v2.5.0/docs/contracts.md#agent-errors) and hint in `error`. MCP shows both.
- A refused batch returns no results. If present, `next` (MCP `Next:`) is the whole argument object for `run_checks`. For `example_trace`, run `retry` immediately with its supplied `limit: 0` for totals. Otherwise correct the check before retrying.
- Import `list_checks`, `run_checks` and `CheckError` from `sqlwhy.agent`. Use `err.next_call` if present. Follow the hint for `run_checks(project, **err.retry)`.

Add a second check using `SELECT DISTINCT` and `run_checks` with `{}` refuses the batch. Its `next` value reruns `orders`:

```json
{"names":["orders"],"limit":3}
```

## Audit every key

Start repository examples in the unpacked [source distribution](https://pypi.org/project/sqlwhy/2.5.0/#files). The broken audit exits 1, the repair 0.

```sh
(
  cd examples/audit
  sqlwhy audit cte_broken.sql --table orders=orders.csv --table payments=payments.csv --key o.id --expect-rows 1
  sqlwhy audit cte_report.sql --table orders=orders.csv --table payments=payments.csv --key o.id --expect-rows 1
)
```

With your own database:

```sh
sqlwhy audit report.sql --db warehouse.duckdb --key o.id --expect-rows 1
```

Check **each distinct source key** from the leftmost table. Each step on the audited path must project each component directly under a unique name, e.g. `o.id AS order_id`. Three surviving rows count as three, missing keys as zero. An empty source has no keys.

Expect one only if every key should survive once. Intentional exclusions count too.

One snapshot covers all violations. By default the CLI explains up to five failing keys, NULLs first. Use `--limit 0` for totals or `--json` for full example stages.

### dbt-style imports

The two imports can appear in either order and must have no joins, filters or sorting. A third CTE joins them once with `ON` or `USING`. Subsequent steps form a linear chain. Audit the left import with `--key id` here.

```sql
WITH o AS (SELECT id FROM orders),
     p AS (SELECT order_id, status FROM payments),
     joined AS (
       SELECT o.id, COALESCE(p.status, 'unpaid') AS state
       FROM o LEFT JOIN p ON o.id = p.order_id
     )
SELECT * FROM joined
```

### Two-column keys

Audit or diff with `--key sku --key site`. Trace with `--trace sku=A --trace site=NULL`. Use distinct columns in TOML (`key = ["sku", "site"]`) and Python (same list, matching trace values). NULLs match by position.

**2.3.0 and earlier silently use only the last repeated `--key`, `--after-key` or `--trace`.**

### Check rows before GROUP BY

For revenue by customer, add `--before-group-by` to check each order ID, even if absent from the output. **A pass says nothing about totals.** If a filter intentionally excludes orders, compare grouped values with a trusted output instead.

```sh
sqlwhy audit revenue.sql --db warehouse.duckdb --key order_id --expect-rows 1 --before-group-by
```

Set `before_group_by = true` in TOML or `before_group_by=True` in `audit_rows`. This [input audit](https://github.com/yyzquwu/sqlwhy/blob/v2.5.0/docs/contracts.md#optional-group-by-input-audit) requires a single SELECT with a plain final `GROUP BY`. Even with `COUNT(DISTINCT column)`, it counts duplicate inputs.

## Trace one ID

```sh
sqlwhy examples/report.sql --table orders=examples/orders.csv --table payments=examples/payments.csv --trace o.id=42
sqlwhy examples/report.sql --table orders=examples/orders.csv --table payments=examples/payments.csv --trace o.id=41 --expect-rows 1
```

The second command passes. Substitute `examples/payments_fanout.csv` for the payments file and it fails with `Expected row count 1, got 2.`

- Use a bare column, left table alias or unambiguous base table name. Bare `NULL` means SQL NULL. Text IDs retain leading zeros.
- Integer and DECIMAL targets must be exact. For an INTEGER, `--trace id=1.1` exits 2. FLOAT and DOUBLE use DuckDB’s nearest value.
- DATE and plain TIMESTAMP require exact strings or Python `date` or `datetime` targets. Invalid strings fail even on empty tables. DuckDB can round targets for other temporal types.
- `--expect` checks `present`, `removed` or `source_absent`. Require a source row that disappeared with `--expect removed --expect-rows 0`.
- Filters normally show TRUE, FALSE and UNKNOWN counts with samples. If evaluating a guarded cast separately could fail, native counts mark discarded rows `UNCLASSIFIED`, with a `null` JSON breakdown and no samples.
- Trace stage errors omit values. Isolated steps can read other rows and fail even when totals or ordered reports succeed. Check the target type or step separately. Try `sqlwhy audit --limit 0` for totals. Input errors may quote file lines.

## Compare two report outputs

Compare outputs from one snapshot that contain the full group key. For totals by ID, key by ID. Keying by total can hide swaps between groups. If both outputs already contain a row identifier like `lot`, include it in the diff key to catch swaps within groups.

Even outside the [trace scope](https://github.com/yyzquwu/sqlwhy/blob/v2.5.0/README.md#scope), compare saved measures separately. Substitute each column in `--value MEASURE`, TOML `value = "MEASURE"` or Python `diff_rows(..., value="MEASURE")`. Repeating `--value` exits 2.

```sh
sqlwhy diff old new --table old=before.parquet --table new=after.parquet --key order_id --value total
sqlwhy diff previous_discounts current_discounts --db warehouse.duckdb --key code --value discount_amount
```

Omit `--value` for key-only outputs. This counts rows per key and misses changed totals. Passing checks warn in text, Markdown and agent `scope`.

For renamed keys, repeat `--after-key` in matching order. Corresponding DuckDB types must match. Row order is ignored. Text comparisons use exact UTF-8 bytes.

`--value` compares frequencies per key, including duplicates and NULLs. In the Shopify fixture, one discount changed from 10 to 5 with one row on each side. In the JSON output, `modified_keys` is 1 and the first example identifies `save5`. [Executable comparison](https://github.com/yyzquwu/sqlwhy/blob/v2.5.0/tests/test_diff_values.py)

## Run checks in CI

Configure a DuckDB `database` or CSV/Parquet `[tables]` map. Paths are relative to the TOML file. After installation, run the suite in one read-only transaction:

```yaml
- name: Check reports
  shell: bash
  run: sqlwhy check examples/audit/sqlwhy.toml --markdown >> "$GITHUB_STEP_SUMMARY"
```

[Runnable suite](https://github.com/yyzquwu/sqlwhy/blob/v2.5.0/examples/audit/sqlwhy.toml) · [CI workflow](https://github.com/yyzquwu/sqlwhy/blob/v2.5.0/.github/workflows/test.yml) · [audit benchmark](https://github.com/yyzquwu/sqlwhy/blob/v2.5.0/benchmarks/README.md)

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

Ordinary audits and traces support plain DuckDB SELECTs and linear, nonrecursive `WITH` chains with the import exception above. Each subsequent step reads its predecessor. SELECT lists accept bare `COALESCE` with supported scalar arguments. Ordinary audits and CTE traces require a directly projected source key.

Row-level WHERE and INNER or LEFT joins are supported. Each SELECT accepts one `ON` equijoin on columns or one or more joins with `USING (sku, site)`. Mixed forms are unsupported. NULLs never match in joins. Stages follow logical SQL order and explain compound filters together.

- Audit keys, composite trace keys, diff keys and selected diff values support booleans, fixed-width integers, decimals, floating-point values, text, blobs, UUIDs, DATE and plain microsecond TIMESTAMP. Other temporal types and nested keys are unsupported in audit and diff. See the [Python contracts](https://github.com/yyzquwu/sqlwhy/blob/v2.5.0/docs/contracts.md#python).
- Ordinary audits and traces accept `ORDER BY` in final SELECTs and non-import CTEs. Supported sort keys are columns, output aliases, one-based positions and `ALL`, optionally with `ASC`/`DESC` and `NULLS FIRST`/`LAST`. Computed sorts and `COLLATE` are unsupported.
- Only the input audit accepts plain `GROUP BY`. Other branches, windows, QUALIFY, SELECT DISTINCT (including DISTINCT ON), LIMIT, OFFSET, FETCH, arbitrary functions, CTE column lists and materialization hints remain unsupported. Filter columns must be unambiguous. For an existing report, compare saved outputs with `diff` before editing SQL.
- Traces measure survival before projection. Unordered traces skip conversion errors only in SELECT expressions that no later filter or join uses. Ordered traces run the full report first. DuckDB can push filters before casts.

Use trusted local queries and deterministic sources. Traces may include source values. Review examples before sharing them. [Report an unsupported SQL shape](https://github.com/yyzquwu/sqlwhy/issues/new?template=unsupported-sql.yml)

## How I checked it

On synthetic data, sqlwhy traced lost rows to an inner join on mismatched platform names in an MIT Open Learning report. A Stash query ran in DuckDB but `SELECT DISTINCT` prevented tracing.

All ten reduced pre-fix examples in the [study](https://github.com/yyzquwu/sqlwhy/blob/v2.5.0/research/results.md) were traceable. Two repairs still use unsupported SQL. These cases cannot estimate general coverage. See also the [earlier dbt compilation examples](https://github.com/yyzquwu/sqlwhy/blob/v2.5.0/research/dbt/README.md).

Of 161 public dbt models, 48 passed the SQL shape check, up from 34 with 2.4.0, but the sample favours one publisher and passing the shape check does not mean the model passed a full audit.

```sh
python -m pip install -e ".[test]"
python -m pytest -q
python research/replay.py
```

MIT licensed.
