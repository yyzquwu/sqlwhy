# sqlwhy

Two orders go into a DuckDB query. Two rows come out. The row count looks right, but both rows belong to order 41.

I built **sqlwhy** to find the join or filter where a key gained or lost rows. You can audit a report, trace one ID through a chain of common table expressions (CTEs), or compare saved outputs when all you have is a pair of files.

## Try the two-order example

Run this from any directory with [uv](https://docs.astral.sh/uv/getting-started/installation/). The demo supplies the SQL and data.

```sh
uvx --python 3.12 sqlwhy demo cte-audit
```

Expect **2 violations** and exit code **1**. Here's where the counts change.

| Order | Source rows | After the left join | After `WHERE status = 'settled'` |
| --- | ---: | ---: | ---: |
| 41 | 1 | 2 | 2 |
| 42 | 1 | 1 | 0 |
| **Total** | **2** | **3** | **2** |

Order 41 has two settled payments. Order 42 has no payment, so its status is SQL `NULL` and the filter removes it. For a report that should keep every order once, I join to the primary payment and keep unpaid orders.

![Terminal demo of sqlwhy finding a duplicated order and a missing order, then passing the repaired report](https://raw.githubusercontent.com/yyzquwu/sqlwhy/v2.3.0/docs/audit.gif)

[Broken SQL](https://github.com/yyzquwu/sqlwhy/blob/v2.3.0/examples/audit/cte_broken.sql) · [Repaired SQL](https://github.com/yyzquwu/sqlwhy/blob/v2.3.0/examples/audit/cte_report.sql) · [CLI, suite format and Python API contracts](https://github.com/yyzquwu/sqlwhy/blob/v2.3.0/docs/contracts.md)

## Install

Use Python 3.11+ in a virtual environment. The examples below use the installed `sqlwhy` command. You can also run `python -m sqlwhy`.

```sh
python -m pip install sqlwhy
sqlwhy demo flat-counts
```

The package pins DuckDB to `>=1.5.6,<1.6`. If your application runs a different version, export CSV or Parquet and use an isolated environment or `uvx` for the comparison.

## Check an agent's SQL change

Run this in an empty directory with a Python 3.11+ virtual environment. The report drops order 2.

```sh
python -m pip install sqlwhy==2.3.0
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

`list_checks` lists one audit named `orders` with `expected_rows: 1`. `run_checks` returns `failed_checks: 1`, `passed: false` and `violation_count: 1`. The filter takes one row to zero. Completed calls exit 0. Use `sqlwhy check` for a failing CI exit code.

For your own suite, set `--project` and use your own check names from `list_checks`. Omit `names` to run all checks in one read-only snapshot. Choose a trusted project and non-sensitive names. Calls accept no SQL or paths. Results include names and counts and omit keys, values, SQL and filenames.

For [MCP](https://modelcontextprotocol.io/specification/2025-11-25/server/tools), replace the example path with the absolute path to your TOML file.

```sh
uvx --python 3.12 --from 'sqlwhy[mcp]==2.3.0' sqlwhy-agent --project /absolute/path/to/sqlwhy.toml --mcp
```

```json
{"mcpServers":{"sqlwhy":{"command":"uvx","args":["--python","3.12","--from","sqlwhy[mcp]==2.3.0","sqlwhy-agent","--project","/absolute/path/to/sqlwhy.toml","--mcp"]}}}
```

- Each run loads all configured data sources, even when you select only some checks.
- Use up to 32 checks with names up to 128 characters. Set `limit` to 0–5 examples per check (default 3). Each example shows up to eight stage changes. Totals cover all keys.
- `--call` reads one UTF-8 JSON object up to 64 KiB. Errors exit 2 and go to stderr. For recognized unsupported SQL shapes and invalid audit keys, read the [reason code](https://github.com/yyzquwu/sqlwhy/blob/v2.3.0/docs/contracts.md#agent-errors) and the hint in `error`. MCP includes both in its error text. **After 2.3.0**, hints for grouped totals explain how to compare each measure in saved outputs.
- A refused batch returns no results. If present, the value of `next` (MCP `Next:`) is the whole argument object for `run_checks`. For `example_trace`, run `retry` immediately with its supplied `limit: 0` for totals. For other errors, correct the check before retrying.
- Python callers can import `list_checks`, `run_checks` and `CheckError` from `sqlwhy.agent`. Use `err.next_call` if present. Follow the hint and retry with `run_checks(project, **err.retry)`.

If you add a second check that uses `SELECT DISTINCT`, `run_checks` with `{}` refuses the batch and returns this `next` value to rerun `orders`:

```json
{"names":["orders"],"limit":3}
```

## Audit every key

For the examples below that use repository files, unpack the [source distribution](https://pypi.org/project/sqlwhy/2.3.0/#files) and start in its root directory. Run both queries on the same inputs. The first audit exits `1`. The second exits `0`.

```sh
(
  cd examples/audit
  sqlwhy audit cte_broken.sql --table orders=orders.csv --table payments=payments.csv --key o.id --expect-rows 1
  sqlwhy audit cte_report.sql --table orders=orders.csv --table payments=payments.csv --key o.id --expect-rows 1
)
```

For your own DuckDB report, substitute your SQL file, database and source key.

```sh
sqlwhy audit report.sql --db warehouse.duckdb --key o.id --expect-rows 1
```

For an ordinary audit, choose a key from the leftmost table and carry it through each SELECT under a unique output name. A direct rename like `o.id AS order_id` works. The expectation applies **per distinct source key**. Three source rows with the same ID that all survive count as three. All NULL keys form one group. A missing output key counts as zero. An empty source has no keys to check.

**Not in 2.3.0 yet.** That version silently keeps only the last repeated flag. For stock kept per SKU and site, use `--key sku --key site` or trace one pair with `--trace sku=A --trace site=NULL`. Use `key = ["sku", "site"]` in TOML and the same list in Python, with a matching list of trace values. Each column must come from the leftmost table. NULL matches NULL in its own position. Diffs accept the same syntax with one `--after-key` per column if renamed. For totals, [compare each measure](#compare-two-report-outputs).

I use this check when the report has a clear rule for every key. If unpaid orders are supposed to disappear, a one-row expectation for every order would flag legitimate exclusions.

The CLI counts all violations in one snapshot and explains up to five failing keys by default, sorted with NULL first. Use `--limit 0` for totals or `--json` for the full stages of the displayed examples.

### Check rows before GROUP BY

If a report sums orders by customer, use `--before-group-by` to catch orders lost or duplicated by a join or filter. Choose the order ID from the leftmost table as the key, even if only the customer ID appears in the output. **A pass says nothing about totals.**

Expect 1 only when every source order should reach GROUP BY exactly once. If a filter removes rows on purpose, such as a date window, [compare the grouped value](#compare-two-report-outputs) with a trusted output instead.

```sh
sqlwhy audit revenue.sql --db warehouse.duckdb --key order_id --expect-rows 1 --before-group-by
```

Use `before_group_by = true` in an audit check or `before_group_by=True` in `audit_rows`. This [input audit](https://github.com/yyzquwu/sqlwhy/blob/v2.3.0/docs/contracts.md#optional-group-by-input-audit) requires a single SELECT with a plain final `GROUP BY`. **Not in 2.3.0 yet.** Input audits accept `COUNT(DISTINCT column)` and still count duplicate input rows.

## Trace one ID

```sh
sqlwhy examples/report.sql --table orders=examples/orders.csv --table payments=examples/payments.csv --trace o.id=42
sqlwhy examples/report.sql --table orders=examples/orders.csv --table payments=examples/payments.csv --trace o.id=41 --expect-rows 1
```

The second command passes. Substitute `examples/payments_fanout.csv` for the payments file and it fails with `Expected row count 1, got 2.`

- `--trace` accepts an unqualified key, the left table alias or an unambiguous base table name. Bare `NULL` means SQL NULL. Leading zeros in `0042` survive for text IDs.
- Integer and DECIMAL keys require an exactly representable target. For example, `--trace id=1.1` on an INTEGER key exits 2. FLOAT and DOUBLE keys still use DuckDB’s nearest-value comparison.
- DATE and plain TIMESTAMP trace targets must be exact for strings and Python `date` and `datetime` values. Invalid DATE and plain TIMESTAMP strings give a conversion error even on empty tables. Other temporal key types use DuckDB conversion and can round targets.
- `--expect` checks `present`, `removed` or `source_absent`. Combine `--expect removed --expect-rows 0` to require that the ID existed in the source and disappeared.
- A filter normally reports TRUE, FALSE and UNKNOWN counts with example inputs. When a guarded cast could fail if evaluated separately, sqlwhy uses DuckDB's native counts and marks discarded rows `UNCLASSIFIED`. The unavailable JSON breakdown is `null` and samples are omitted.
- Trace stage errors omit values even when an ordered report or audit totals succeed, because a step can read other rows in isolation. Check that the target fits the key type or run the step separately. If the report runs, use `sqlwhy audit --limit 0` for totals. Errors while opening or parsing an input file can quote lines from that file.

## Compare two report outputs

Export both reports from the same data snapshot. Include the full group key in both outputs, even if you need to add columns to the SELECT list. For example, save `SELECT id, sum(v) AS total FROM a GROUP BY id` and compare by `id`. Using the total as the key can hide totals swapped between groups.

For grouped totals use `--value MEASURE`, TOML `value = "MEASURE"` or Python `diff_rows(..., value="MEASURE")`. Replace `MEASURE` with each total or other column that matters, one check each. A key-only diff counts rows per key and misses changed totals. If a key has several rows, add a column such as `lot` to the key to identify each row and catch values swapped between rows. If the output holds nothing besides the key, such as `SELECT DISTINCT id`, compare by `id` alone. A diff works on saved results even if the SQL that produced them falls outside the [trace scope](https://github.com/yyzquwu/sqlwhy/blob/v2.3.0/README.md#scope).

```sh
sqlwhy diff old new --table old=before.parquet --table new=after.parquet --key order_id --value MEASURE
sqlwhy diff previous_discounts current_discounts --db warehouse.duckdb --key code --value discount_amount
```

**Not in 2.3.0 yet.** When a key-only diff passes, the text output and the agent’s `scope` field say that values were not compared.

Row order is ignored. Use `--after-key` if the candidate renamed the key. Corresponding columns must have matching supported DuckDB types. Text comparisons use exact UTF-8 bytes.

With `--value`, sqlwhy compares how often each value occurs within a key, including duplicates and NULLs. In the Shopify fixture, the discount for `save5` changed from 10 to 5 while each report still had one row. In the JSON output, `modified_keys` is 1 and the first example identifies `save5`. [Executable comparison](https://github.com/yyzquwu/sqlwhy/blob/v2.3.0/tests/test_diff_values.py)

## Run checks in CI

Keep recurring audits and diffs in one TOML file. Choose a DuckDB `database` or a `[tables]` map of CSV and Parquet inputs. Paths resolve relative to the TOML file. The CLI runs the checks in one read-only transaction. After installing sqlwhy in your workflow, add this step.

```yaml
- name: Check reports
  shell: bash
  run: sqlwhy check examples/audit/sqlwhy.toml --markdown >> "$GITHUB_STEP_SUMMARY"
```

[Runnable suite](https://github.com/yyzquwu/sqlwhy/blob/v2.3.0/examples/audit/sqlwhy.toml) · [CI workflow](https://github.com/yyzquwu/sqlwhy/blob/v2.3.0/.github/workflows/test.yml) · [audit benchmark](https://github.com/yyzquwu/sqlwhy/blob/v2.3.0/benchmarks/README.md)

| Exit | Meaning |
| ---: | --- |
| 0 | The supplied expectations passed, or a trace completed without expectations. |
| 1 | An expectation failed or a diff found changes. Read stdout for the report, including when using `--json`. |
| 2 | The command could not complete. Check stderr for invalid input, unsupported SQL or execution errors. |

## Python API

This example requires a local `warehouse.duckdb` containing `orders(id)` and a UTF-8 `report.sql` that selects `orders.id` directly from that table.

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

Ordinary audits and traces support plain DuckDB SELECTs and linear, nonrecursive `WITH` chains. Each step reads its predecessor and can add INNER or LEFT equijoins and a row-level WHERE. Use one join with `ON` column equalities or one or more joins with `USING (id, region)` (**USING requires a version newer than 2.3.0**). Stages follow logical SQL order. Compound filters are explained as a whole.

- Audit keys, composite trace keys, diff keys and selected diff values support booleans, fixed-width integers, decimals, floating-point values, text, blobs, UUIDs, DATE and plain microsecond TIMESTAMP. Other temporal types and nested keys are unsupported in audit and diff. See the [Python contracts](https://github.com/yyzquwu/sqlwhy/blob/v2.3.0/docs/contracts.md#python).
- Ordinary audits (including suite checks) and traces accept `ORDER BY` in the final SELECT or a CTE. Sort by columns, output aliases, one-based positions or `ALL`, with optional `ASC`/`DESC` and `NULLS FIRST`/`LAST`. Explicit sort expressions such as `CAST(...)` and `COLLATE` remain unsupported.
- Only the optional input audit accepts plain `GROUP BY`. Branches, window functions, QUALIFY, SELECT DISTINCT (including DISTINCT ON), LIMIT, OFFSET, FETCH, arbitrary functions, CTE column lists and materialization hints fall outside the parser's scope. Use projection aliases to rename a key. Qualify ambiguous source columns in filters.
- The trace measures row survival before projection. Unordered traces skip conversion errors in the SELECT list. With ordering, a standalone trace first evaluates the full report because a sort key can depend on a computed output. DuckDB may push a later filter ahead of an earlier cast, so a CTE can fail in isolation even when the full query succeeds. Try `audit --limit 0` for native totals alone.

Use trusted local queries and deterministic sources. Traces may include source values. Review examples before sharing them. [Report an unsupported SQL shape](https://github.com/yyzquwu/sqlwhy/issues/new?template=unsupported-sql.yml)

## How I checked it

On synthetic data, sqlwhy traced an unchanged MIT Open Learning report to the inner join where mismatched platform names dropped a row. A Stash query exposed a limit. DuckDB ran the query, but its `SELECT DISTINCT` prevented a trace.

The [ten-case study](https://github.com/yyzquwu/sqlwhy/blob/v2.3.0/research/results.md) documents the source queries, reductions and counts. All ten reduced pre-fix examples were traceable. Two repaired examples still use unsupported SQL. These cases illustrate specific behaviors and cannot estimate coverage of arbitrary SQL. See also the [dbt compilation and compatibility results](https://github.com/yyzquwu/sqlwhy/blob/v2.3.0/research/dbt/README.md).

```sh
python -m pip install -e ".[test]"
python -m pytest -q
python research/replay.py
```

MIT licensed.
