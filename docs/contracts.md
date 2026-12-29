# sqlwhy 2.x contracts

The CLI runs locally. Use deterministic input tables or views built from the same data snapshot. A row-count or value difference describes the data; the expected grain and the business decision belong to the author of the check.

## Upgrading from 2.0

- Rerun checks if database macros shadow built-ins such as `count` or `encode`. Generated SQL now uses DuckDB’s built-ins. Diff examples and value witnesses use ascending order even with `default_order = 'DESC'`.
- If the database defines a scalar macro named `+`, sqlwhy rejects reports using the `+` operator with reason `expression`.
- Trace stage errors identify the stage and omit row values. Audit and suite errors from executing the full report can still include data.
- Reports can use [ORDER BY](#report-ordering). An ordered trace runs the whole report first, so a conversion on another row can make it fail. Unsupported sort expressions can now return a specific reason code such as `expression` instead of `other`.
- Audit and diff accept DATE and plain TIMESTAMP. Version 2.0 discarded nonzero times or zones from DATE [trace targets](#python) and extra fractional digits from TIMESTAMP targets. A nonzero time or zone on DATE or nonzero digits past microseconds on TIMESTAMP now cause CLI exit 2 or Python `ValueError`.

## Upgrading from 1.x

- Integer and DECIMAL trace targets must be exact. For example, `--trace id=1.1` on an INTEGER key now exits 2 instead of selecting 1.
- Named CSV and Parquet inputs use only stored columns. In `year=2026/orders.csv`, include a `year` column to check it.
- SQL files keep their line endings. A literal containing CRLF now compares unequal to the same text with LF.
- Decimal values print as fixed-point strings. For example, `1E-7` prints as `0.0000001`.

## Commands and exit codes

| Command | Exit 1 when | Evidence |
| --- | --- | --- |
| `sqlwhy report.sql --trace KEY=VALUE …` | An explicit status or row-count expectation fails | One key through its source, joins and filters |
| `sqlwhy audit report.sql --key COLUMN --expect-rows N …` | Any distinct source key produces a different count | Total violations plus bounded traces |
| `sqlwhy diff BEFORE AFTER --key COLUMN …` | A key's multiplicity changes, or its compared values change when `--value` is set | Complete per-category counts plus bounded example keys |
| `sqlwhy check project.toml` | Any named check fails | All completed checks in file order |

Exit 0 means completion with the supplied expectations met. Exit 2 means the command could not complete. For CLI JSON on completed runs, read stdout regardless of exit 0 or 1. On an input or execution error, read stderr. For a suite execution error, the CLI reports the failing check and emits no partial JSON report. Standalone traces can write expectation diagnostics to stderr on exit 1. `--limit 0` preserves totals and suppresses examples for audit, diff and check.

For `--trace` and Python `trace_row`, supply a target that the integer or DECIMAL source type can represent exactly. For example, `1.234` for DECIMAL(6,2) raises a Python `ValueError` and the CLI exits 2. FLOAT and DOUBLE keys still use DuckDB’s nearest-value comparison.

SQL files are decoded as `utf-8-sig`, which strips an optional UTF-8 BOM and preserves CRLF, LF and lone CR. Line endings inside multi-line literals affect comparisons, so the same query saved with different line endings can produce different results.

Plain-text SQL evidence displays LF and CRLF as line breaks and keeps tabs. It shows lone CR as `\r` and other C0 controls, DEL and C1 controls as `\xNN`. JSON-quoted text keys use JSON escapes, including `\u00NN` for DEL and C1, so they can be reused with `--trace`. Executed SQL and clause text in JSON retain the original characters.

## Suite files

Use `version = 1` and exactly one input source: `database = "path.duckdb"` or a `[tables]` map of simple table names to CSV or Parquet paths. Paths to data and SQL are relative to the suite file. Check names must be unique. Unsupported fields are errors.

Explicit CSV and Parquet inputs (`[tables]` and `--table`) use only columns stored in the file. DuckDB still infers CSV headers and column types. A directory such as `id=1` neither overrides a stored `id` nor supplies a missing one. If a check relies on a path-only column, include that column in the file.

| Check type | Required fields beyond `name` and `type` | Optional fields |
| --- | --- | --- |
| `audit` | `sql`, `key`, `expect_rows` | — |
| `diff` | `before`, `after`, `key` | `after_key`, `value` |

An audit's key refers to the leftmost source column before any rename. A diff's key names a column of each saved output; use `after_key` for a renamed candidate column. Relation names accept DuckDB-style quoted identifiers and up to three parts. Key and value arguments for diff take the actual column name, with shell quoting for spaces. A diff checks multiplicities and optionally one column's values. Row order is irrelevant. Equal-count changes in other columns are outside the comparison.

## Machine-readable results

Consumers may rely on these fields in 2.x and should accept additional fields. Human-readable formatting and diagnostic wording can change.

- A trace includes `target`, `status`, `output_rows` and `stages`. Status is `present`, `removed` or `source_absent`. Each stage carries its clause and before/after counts. In a CTE trace, `cte` names the step or is null for the outer SELECT.
- An audit includes `source_rows`, `source_keys`, `report_rows`, `expected_rows`, `key`, `violation_count`, and `examples`. NULL source keys form one group.
- A diff includes `before_rows`, `after_rows`, `added_keys`, `removed_keys`, `increased_keys`, `decreased_keys`, `changed_keys` and `examples`. The four categories are disjoint. With `value`, `modified_keys` is a fifth category for equal key counts but different value multiplicities. Examples include key and row counts. Value examples show one decreased and one increased value where present, each with both frequencies. A null witness means no such value; a witness whose `value` is null describes SQL NULL. Text comparisons use exact UTF-8 bytes. Compatible numeric comparisons use DuckDB equality for the same type on both sides.
- Suite JSON has `schema_version: 1`, `failed_checks` and an ordered `checks` array. Each entry has `name`, `type`, `passed` and the corresponding `result`. The Markdown form includes check names and aggregate counts only. Source values can appear in text and JSON examples.

## Agent errors

Reason codes apply to unsupported shapes the parser can read. For example, DuckDB accepts `ORDER BY 1!`, but SQLGlot cannot parse it, so sqlwhy reports invalid SQL without a reason code. For a recognized unsupported shape, `run_checks` raises `CheckError` with a fixed `reason` code. JSON includes `reason` and a fixed hint in `error`. MCP includes the same code and hint in its error text.

One refusal stops the batch. If JSON includes `next` (MCP `Next:`, Python `err.next_call`), pass that object to `run_checks` to run the remaining selected checks with the same limit. This includes earlier checks because the aborted call returned no results. Another refusal shrinks the selection again. Without a next call, stop and ask the owner to correct the refused report. The existing `retry` arguments still select the failed check alone after correction. Errors without a reason retain their original retry behavior.

**Compatibility with 2.1.0.** Callers matching the documented `other` for LIMIT/OFFSET or `expression` for subqueries can break. Accept the new codes below and handle unfamiliar codes as refusals. The 2.x allowance for extra fields covers `next`, but does not protect an exhaustive match on code values.

- `limit` covers LIMIT and OFFSET. A separate input audit before a limit, grouping or window step checks only those input rows. It cannot verify top-N membership, totals or ranks.
- `subquery` covers IN and EXISTS subqueries and scalar subqueries encountered during expression validation. Derived table sources still report `source`.
- `invalid_key` covers a missing, malformed, composite or unknown audit source key. The agent validates it on selection so other checks can run. A valid key lost in projection still reports `key_projection`.
- `expression` covers unsupported scalar expressions, including function calls, operators, predicates and casts. DuckDB aggregates the parser does not recognize, such as `product`, also report `expression` unless they have a `FILTER` clause.
- `aggregate` covers aggregates the parser recognizes and any call with `FILTER`.
- `window_function` covers window functions and named window definitions, even when unused.
- Other specific limits use `distinct`, `group_by`, `set_operation`, `multiple_joins`, `join_type`, `join_condition`, `key_projection`, `cte` or `source`.
- `other` covers unsupported shapes without a specific code.

## Report ordering

Audit, trace and suite checks accept `ORDER BY` in any otherwise supported SELECT, including a linear CTE. DuckDB binds column references (including `main.orders.id`), aliases, one-based positions and `ALL` and applies direction and NULL placement. Columns and positions can be parenthesized. `(1)` is a position. In `ORDER BY`, unary plus (including `+1` and `+id`) is unsupported. Elsewhere, `SELECT +id` still works for numeric keys. If any catalog on the connection contains a scalar macro named `+`, audit and trace reject both unary and binary `+` operators in the report with reason `expression`, even outside the active search path. Ordering adds no trace stage. After full evaluation, trace drops accepted sorts from every stage, and audit totals use the original report. Audit examples still follow source-key order.

An unordered trace does not check whether other rows or SELECT expressions fail.

Standalone ordered traces pay for the full report and sort on every call, even for one key. An alias, position or `ALL` can require a failing conversion on a different key. Binding errors retain DuckDB's diagnostics. If full-report execution fails, Python and the trace CLI report “The whole ordered report must run before one key can be traced. It failed. Run the report or sqlwhy audit to see the cause.” Audit and check retain DuckDB's execution diagnostics, which can include values and SQL. Agent JSON and MCP keep their count-only error contract.

For nested sort expressions the first unsupported node in breadth-first traversal determines the reason. For example, `abs(sum(id))` reports `expression` at `abs`, `sum(id) + 1` reports `aggregate` at `sum`, and `sum(id) OVER ()` reports `window_function` at the window. Other computed sort keys and `COLLATE` report `expression`. `DISTINCT ON` reports `distinct`. `LIMIT` and `OFFSET` report `limit`. `FETCH` and `QUALIFY` report `other` when they are the only unsupported clause.

## Python

Audit keys, diff keys and selected diff values support booleans, fixed-width integers, DECIMAL, FLOAT/DOUBLE, VARCHAR, BLOB, UUID, DATE and plain microsecond TIMESTAMP. A diff requires matching column types on both sides. Decimal values are rendered as exact fixed-point strings, blobs as hex strings, and nonfinite floats as strings. For large JSON integers, use a decoder that preserves integer precision.

For DATE and plain microsecond TIMESTAMP keys, trace requires exact targets for strings and Python `date` and `datetime` objects, including subclasses such as pandas `Timestamp`. DuckDB interprets the input. DATE accepts midnight and rejects a nonzero time, offset or zone. For example, `2024-2-29 00:00` selects the leap day and `2024-2-29 12:00` raises `ValueError`. TIMESTAMP requires all fractional digits after the sixth to be zero. Use ASCII digits and a single decimal point per fraction. DuckDB’s time zone rules still apply to TIMESTAMP inputs. For years outside 1–9999, trace rejects timezone-aware objects, so pass ISO text with an offset for TIMESTAMP keys.

Exactness checks raise `ValueError` before trace stages run. For DATE and plain TIMESTAMP strings, DuckDB also checks conversion before the scan. An invalid target such as `2024-02-30` raises a conversion error naming the target type. Both messages omit the target value.

Other input objects, including NumPy `datetime64` and `duckdb.Value` wrappers, use DuckDB conversion directly. Trace also uses DuckDB conversion for all targets on other temporal key types, including TIMESTAMP_S, TIMESTAMP_MS, TIMESTAMP_NS, TIME, TIME_NS, both zoned types and INTERVAL. These conversions can round or truncate a target onto another key.

Generated SQL binds built-in functions to `system.main`. Audit and diff examples, value witnesses and filter samples use ascending native order with NULLs first, independent of DuckDB’s default sort direction. Filter samples are formatted after selection. DATE and plain TIMESTAMP samples and example keys use ISO text with astronomical years (`0000` for 1 BC, `-0001` for 2 BC) and expanded years beyond 9999. Use `infinity` and `-infinity` explicitly. Python minima and maxima are finite. Replay the example with `--trace k=2024-02-29T12:00:00.000001` or use `k=NULL` for a null key.

The source distribution provides two offline adoption examples beyond the trace parser's SQL subset. The QuickBooks example compares a full pre-fix compilation with a local INNER-to-LEFT repair on synthetic staging data and finds the restored debit and credit for payment 1. The Shopify example compares the compiled query with a local shipping rollup and finds a value change for `save5`. Run `python -m pytest -q tests/test_diff.py tests/test_diff_values.py` after installing the test extra.

The public imports are `trace_row(connection, sql, key, value)`, `audit_rows(connection, sql, key, expected_rows, limit=5)`, `diff_rows(connection, before, after, key, *, after_key=None, value=None, limit=5)` and `check_project(path, *, limit=5)`. They return dictionaries. Callers of the first three own their DuckDB connection and transaction. Start a read-only transaction before obtaining counts and examples to guard against concurrent changes to data, macros and other definitions. The CLI and `check_project` handle the transaction for you.

Breaking changes to these contracts require a new major version. The supported SQL shapes and exhibited limitations are documented in the [README](../README.md#scope). A full-output diff runs on already-built tables or views, including outputs from SQL beyond the trace parser's scope.
