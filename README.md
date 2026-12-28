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

![Terminal demo of sqlwhy finding a duplicated order and a missing order, then passing the repaired report](https://raw.githubusercontent.com/yyzquwu/sqlwhy/v1.0.1/docs/audit.gif)

[Broken SQL](https://github.com/yyzquwu/sqlwhy/blob/v1.0.1/examples/audit/cte_broken.sql) · [Repaired SQL](https://github.com/yyzquwu/sqlwhy/blob/v1.0.1/examples/audit/cte_report.sql) · [CLI, suite format and Python API contracts](https://github.com/yyzquwu/sqlwhy/blob/v1.1.0/docs/contracts.md)

## Install

Use Python 3.11+ in a virtual environment. The examples below use the installed `sqlwhy` command. You can also run `python -m sqlwhy`.

```sh
python -m pip install sqlwhy
sqlwhy demo flat-counts
```

The package pins DuckDB to `>=1.5.6,<1.6`. If your application runs a different version, export CSV or Parquet and use an isolated environment or `uvx` for the comparison.

## Check an agent's SQL change

Give an agent a [suite of named checks](https://github.com/yyzquwu/sqlwhy/blob/v1.1.0/examples/audit/agent.toml). It can list expectations and run all or selected checks on one read-only snapshot. The host chooses the project. Calls cannot supply SQL, database paths or table paths.

Install from PyPI. These commands use the repository’s example files. For your own checks, substitute your TOML path.

```sh
python -m pip install sqlwhy==1.1.0
sqlwhy-agent --describe
echo '{}' | sqlwhy-agent --project examples/audit/agent.toml --call list_checks
echo '{"names":["before","after"],"limit":2}' | sqlwhy-agent --project examples/audit/agent.toml --call run_checks
```

`before` reports two violations. One example grows from one row to two at a join. The other loses its only row to a filter with an unknown SQL truth value. `after` passes.

If one check cannot run, the agent returns an error without partial results. A missing SQL file for `before` in the example above gives you `{"names":["before"],"limit":2}` to retry just that check after a fix. The original example limit carries over, including zero.

The JSON command puts these arguments in `retry` on stderr. MCP includes them in the error text. In Python, catch `sqlwhy.agent.CheckError` as `err` and call `run_checks(project, **err.retry)`. Project, connection and resource errors omit the retry arguments.

For unsupported audit queries, Python exposes `err.reason` and JSON includes `reason` alongside `retry` (for example, `expression` for unsupported scalar expressions). The [reason code](https://github.com/yyzquwu/sqlwhy/blob/v1.1.0/docs/contracts.md#agent-errors) describes an audit limit, not a defect in the report, and MCP suggests a user-configured diff of saved outputs alongside the code.

For a local [MCP](https://modelcontextprotocol.io/specification/2025-11-25/server/tools) client, use `uvx` and set the absolute project path in the stdio configuration.

```sh
uvx --python 3.12 --from 'sqlwhy[mcp]==1.1.0' sqlwhy-agent --project /absolute/path/to/sqlwhy.toml --mcp
```

```json
{"mcpServers":{"sqlwhy":{"command":"uvx","args":["--python","3.12","--from","sqlwhy[mcp]==1.1.0","sqlwhy-agent","--project","/absolute/path/to/sqlwhy.toml","--mcp"]}}}
```

- Choose a trusted suite and inputs. Each call reads the configuration again. Discovery reads only TOML. Running a selection loads the configured data sources together and reads SQL only for selected audits. Use non-sensitive check names, which are returned alongside counts. Keys, values, SQL text and filenames stay out of results.
- Use up to 32 checks with names up to 128 characters. Omit `names` for all checks. `limit` controls examples per check (0–5, default 3). Totals cover all keys. Each example includes up to eight stage changes. Stage 0 is the source. `change_count` includes changes beyond that cap.
- `--call` accepts one UTF-8 JSON object up to 64 KiB. A completed run exits 0, including failed expectations. Inspect `failed_checks` and each `passed` flag. Invalid requests or execution errors exit 2. For a CI exit code on failed expectations use `sqlwhy check`. Python integrations can import `list_checks` and `run_checks` from `sqlwhy.agent`.

## Audit every key

From this checkout, run the broken and repaired queries on the same inputs. The first audit exits `1`. The second exits `0`.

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

Choose a key from the leftmost table and carry it through each SELECT under a unique output name. A direct rename like `o.id AS order_id` works. The expectation applies **per distinct source key**. Three source rows with the same ID that all survive count as three. All NULL keys form one group. A missing output key counts as zero. An empty source has no keys to check.

I use this check when the report has a clear rule for every key. If unpaid orders are supposed to disappear, a one-row expectation for every order would flag legitimate exclusions.

The CLI counts all violations in one snapshot and explains up to five failing keys by default, sorted with NULL first. Use `--limit 0` for totals or `--json` for the full stages of the displayed examples.

## Trace one ID

```sh
sqlwhy examples/report.sql --table orders=examples/orders.csv --table payments=examples/payments.csv --trace o.id=42
sqlwhy examples/report.sql --table orders=examples/orders.csv --table payments=examples/payments.csv --trace o.id=41 --expect-rows 1
```

The second command passes. Substitute `examples/payments_fanout.csv` for the payments file and it fails with `Expected row count 1, got 2.`

- `--trace` accepts an unqualified key, the left table alias or an unambiguous base table name. Bare `NULL` means SQL NULL. Leading zeros in `0042` survive for text IDs.
- `--expect` checks `present`, `removed` or `source_absent`. Combine `--expect removed --expect-rows 0` to require that the ID existed in the source and disappeared.
- A filter normally reports TRUE, FALSE and UNKNOWN counts with example inputs. When a guarded cast could fail if evaluated separately, sqlwhy uses DuckDB's native counts and marks discarded rows `UNCLASSIFIED`. The unavailable JSON breakdown is `null` and samples are omitted.

## Compare two report outputs

Export both reports from the same data snapshot. A diff works on saved results even if the SQL that produced them falls outside the [trace scope](#scope).

```sh
sqlwhy diff old new --table old=before.parquet --table new=after.parquet --key order_id
sqlwhy diff previous_discounts current_discounts --db warehouse.duckdb --key code --value discount_amount
```

By default the diff compares the number of rows for each key, ignoring row order. Use `--after-key` if the candidate renamed the key. Corresponding columns must have matching supported DuckDB types. Text comparisons use exact UTF-8 bytes.

With `--value`, sqlwhy compares how often each value occurs within a key, including duplicates and NULLs. In the Shopify fixture, the discount for `save5` changed from 10 to 5 while each report still had one row. The key appears in `modified_keys`. [Executable comparison](https://github.com/yyzquwu/sqlwhy/blob/v1.0.1/tests/test_diff_values.py)

## Run checks in CI

Keep recurring audits and diffs in one TOML file. Choose a DuckDB `database` or a `[tables]` map of CSV and Parquet inputs. Paths resolve relative to the TOML file. The CLI runs the checks in one read-only transaction. After installing sqlwhy in your workflow, add this step.

```yaml
- name: Check reports
  shell: bash
  run: sqlwhy check examples/audit/sqlwhy.toml --markdown >> "$GITHUB_STEP_SUMMARY"
```

[Runnable suite](https://github.com/yyzquwu/sqlwhy/blob/v1.0.1/examples/audit/sqlwhy.toml) · [CI workflow](https://github.com/yyzquwu/sqlwhy/blob/v1.1.0/.github/workflows/test.yml) · [audit benchmark](https://github.com/yyzquwu/sqlwhy/blob/v1.0.1/benchmarks/README.md)

| Exit | Meaning |
| ---: | --- |
| 0 | The supplied expectations passed, or a trace completed without expectations. |
| 1 | An expectation failed or a diff found changes. Read stdout for the report, including when using `--json`. |
| 2 | The command could not complete. Check stderr for invalid input, unsupported SQL or execution errors. |

## Python API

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

The caller owns the connection and transaction. The CLI opens `--db` read-only or imports each `--table` into memory. DuckDB infers CSV types. Parquet keeps its stored types.

## Scope

Audit and trace support plain DuckDB SELECTs and linear, nonrecursive `WITH` chains. Each step reads its predecessor and can add one INNER or LEFT equijoin and a row-level WHERE. Stages follow logical SQL order. Compound filters are explained as a whole.

- Supported keys include booleans, fixed-width integers, decimals, floating-point values, text, blobs and UUIDs. Temporal and nested keys are unsupported.
- Branches, grouping, window functions, DISTINCT, ORDER BY, LIMIT, arbitrary functions, CTE column lists and materialization hints fall outside the parser's scope. Use projection aliases to rename a key. Qualify ambiguous source columns in filters.
- The trace measures row survival before projection. It skips conversion errors in the SELECT list. DuckDB may push a later filter ahead of an earlier cast, so a CTE can fail in isolation even when the full query succeeds. Try `audit --limit 0` for native totals alone.

Use trusted local queries and deterministic sources. Traces may include source values. Review examples before sharing them. [Report an unsupported SQL shape](https://github.com/yyzquwu/sqlwhy/issues/new?template=unsupported-sql.yml)

## How I checked it

On synthetic data, sqlwhy traced an unchanged MIT Open Learning report to the inner join where mismatched platform names dropped a row. A Stash query exposed a limit. DuckDB ran the query, but its `SELECT DISTINCT` prevented a trace.

The [ten-case study](https://github.com/yyzquwu/sqlwhy/blob/v1.0.1/research/results.md) documents the source queries, reductions and counts. All ten reduced pre-fix examples were traceable. Two repaired examples still use unsupported SQL. These cases illustrate specific behaviors and cannot estimate coverage of arbitrary SQL. See also the [dbt compilation and compatibility results](https://github.com/yyzquwu/sqlwhy/blob/v1.0.1/research/dbt/README.md).

```sh
python -m pip install -e ".[test]"
python -m pytest -q
python research/replay.py
```

MIT licensed.
