# sqlwhy 2.x contracts

The CLI runs locally. Use deterministic input tables or views built from the same data snapshot. A row-count or value difference describes the data; the expected grain and the business decision belong to the author of the check.

## Upgrading from 2.4

- Ordinary audits and traces accept [two table imports](#join-rules) and [bare COALESCE in SELECT](#select-lists). Ordinary audits, traces and GROUP BY input audits now accept an unambiguous bare column aliased to itself and referenced in WHERE. For example, an input audit accepts `SELECT id AS id, count(*) FROM orders WHERE id > 1 GROUP BY id`. A previously refused report (exit 2) can now pass (0) or fail an expectation (1). Read completed JSON on stdout for both.
- The join stage can include `lookup_cte`. Unsupported reports may expose a different restriction once an earlier one is lifted.
- When DuckDB runs a report that sqlwhy cannot trace, compare saved outputs with `diff` before editing SQL. Check each measure separately. Invalid keys, flags and missing join conditions are input errors.

## Upgrading from 2.3

- Review scripts that repeat `--key`, `--after-key` or `--trace`. They now build one ordered composite key. Remove unintended repeats. Repeating the same column is an error.
- Repeating `--value`, `--db`, `--expect`, `--expect-rows`, agent `--project` or `--call` now exits 2. Run one diff per measure.
- If an agent reports `example_trace`, use the supplied `retry` with `limit: 0` immediately for totals. The failed call returns no partial results.
- [Input audits](#optional-group-by-input-audit) accept `COUNT(DISTINCT column)` and count every input row, including duplicates. If another restriction applies, the refusal describes it where the parser recognizes it.
- Hints for grouped reports explain how to compare each measure in saved outputs. Passing key-only diffs warn that values were not compared in text, Markdown and agent results.
- INNER and LEFT joins accept `USING` in ordinary audits, traces and GROUP BY input audits.

## Upgrading from 2.2

- Opt into the [GROUP BY input audit](#optional-group-by-input-audit) with `--before-group-by`, `before_group_by = true` in TOML or `before_group_by=True` in Python. Read `scope` and `input_rows` for these checks. A pass covers input counts only.
- Use ISO text for DATE and plain TIMESTAMP trace targets. Integer targets now raise `duckdb.ConversionException` (CLI exit 2) even on empty tables, where 2.2 could return `source_absent`.
- Text audit examples now show joins that dropped source rows even when the row count stayed the same.
- Agent check errors without a reason now say to stop and retry only after correction.

## Upgrading from 2.1

- Invalid DATE and plain TIMESTAMP strings such as `2024-02-30` now raise `duckdb.ConversionException` (CLI exit 2) even on empty tables, where 2.1 could return `source_absent`.
- Agents validate audit keys when a check is selected. Missing, malformed or unknown keys return `invalid_key`.
- On [refusal](#agent-errors), read the hint in `error`. Use `next` if present to run the other checks, including earlier ones. Use `retry` after correcting the refused check.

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
| `sqlwhy diff BEFORE AFTER --key COLUMN [--value MEASURE] …` | A key's multiplicity changes, or its compared values change when `--value` is set | Complete per-category counts plus bounded example keys |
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
| `audit` | `sql`, `key`, `expect_rows` | `before_group_by` (boolean, default false) |
| `diff` | `before`, `after`, `key` | `after_key`, `value` |

Repeat `--key`, `--after-key` or `--trace KEY=VALUE` in order for a composite key. TOML accepts arrays of at least two distinct column names for `key` and `after_key`. Python also accepts tuples. Composite trace values must have the same length and order. JSON returns arrays for composite keys and their targets. Grouping and ordering apply per component, with NULL first and NULL equal to NULL. Ordinary audits and CTE traces require a direct projection of each component under a unique name along the audited path.

Audit keys refer to columns on the leftmost source before any rename. Diff keys name columns in each saved output. For renamed columns, supply all candidate columns in matching order with `after_key`. Relation names accept DuckDB-style quoted identifiers and up to three parts. Key and value arguments for diff take the actual column name, with shell quoting for spaces. A comparison by group requires the full group key in both saved outputs. For grouped reports set `value = "MEASURE"` in TOML or `value="MEASURE"` in Python. Replace `MEASURE` with each total or other column that matters, one check each. Omit it if the outputs hold nothing besides the key. A key-only diff counts rows per key and misses changed totals. If a key has several rows, include an existing column shared by both outputs, such as `lot`, in the diff key to identify each row and catch values swapped between rows. Row order is irrelevant. Equal-count changes in other columns are outside the comparison.

## SELECT lists

Ordinary SELECT lists accept bare `COALESCE` with supported scalar arguments. A quoted call can be a macro and stays unsupported. Audits and CTE traces still require a directly projected source key.

An unqualified name in WHERE that matches a SELECT alias is refused unless the alias is unique and repeats the same bare column name, as in `id AS id`. Qualified columns, unary `+` and computed expressions do not qualify. For an existing report, compare saved outputs with `diff` before editing SQL. Moving a filter can change which rows survive. For example, with `COALESCE(p.status, 'unpaid') AS status`, a same-step `WHERE status = 'unpaid'` tests the source column and excludes NULLs. An outer filter on the computed value includes those rows.

For new SQL only, give the computed value a new, unique alias such as `state` and filter on it in the next step:

```sql
WITH labelled AS (
  SELECT id, COALESCE(status, 'unpaid') AS state FROM payments
)
SELECT id, state FROM labelled WHERE state = 'settled'
```

This form keeps `id` direct. Bare `COALESCE` support excludes WHERE, explicit sort expressions and GROUP BY input audits.

## Join rules

Ordinary chains may begin with two independent single-table projections (including `*`) without filters, joins or ordering, then a third CTE joining them once with ON or USING. In either declaration order the left import supplies the source key and source stage, and the join stage identifies the right import in `lookup_cte`. Only unqualified table names can reference CTEs. A schema-qualified name identifies a physical table even when it shares the import name (for example, `orders AS (SELECT * FROM main.orders)`). A table alias must not hide another CTE.

Each SELECT can use one INNER or LEFT join with ON column equalities, or a sequence of INNER and LEFT joins with USING. USING takes one or more shared column names, for example `LEFT JOIN payments USING (order_id)`. Each name must bind on both sides. DuckDB allows a trailing comma and repeated names such as `USING (id, ID,)`. Mixed ON and USING joins are unsupported. NATURAL joins are unsupported.

DuckDB compares all listed columns for equality. NULL never matches NULL. The merged column keeps the left value, type and spelling, including on unmatched LEFT rows. `*` shows each merged column at its first visible position. When a virtual left `rowid` joins a stored right `rowid`, the right column supplies that position. Qualified stars include all columns on that side. Use the left key or merged name for an audit. A qualified right column can appear in the report but cannot identify the source row. The same join rules apply to GROUP BY input audits within their existing SELECT and grouping limits.

In mixed-type join chains DuckDB can evaluate a cast before an earlier join drops a row during tracing. If a trace reports a conversion error, try `sqlwhy audit --limit 0` for totals.

## Optional GROUP BY input audit

For `SELECT cid, sum(total) FROM orders GROUP BY cid`, run
`sqlwhy audit revenue.sql --db sales.duckdb --key oid --expect-rows 1 --before-group-by`.
In an audit check set `before_group_by = true`, `key = "oid"` and `expect_rows = 1`.
This asks whether each order reaches the grouping once. A customer with two orders
could lose one and still pass a one-row check keyed by customer. An intentional
WHERE exclusion also counts as zero for that source key.

DuckDB evaluates the whole report first. A separate query counts source keys
after the same JOIN and WHERE, which can require another scan. A pass covers
input multiplicity only. It cannot verify totals, HAVING, grouped rows or
whether the right rows survived. Use stable sources and a read-only transaction.
The agent runs only the scope configured by the owner.

This mode requires a single SELECT with a final GROUP BY on column names and the usual
source, join and filter restrictions. The SELECT list can contain columns, simple SUM, AVG, MIN,
MAX or COUNT of a column, COUNT(*) or `COUNT(DISTINCT column)`. The source key may be absent from
the projection. CTEs, HAVING, GROUP BY ALL, grouping extensions, SELECT DISTINCT,
FILTER, windows, ordering and limits are refused in this mode.

## Machine-readable results

Consumers may rely on these fields in 2.x and should accept additional fields. Human-readable formatting and diagnostic wording can change.

- A trace includes `target`, `status`, `output_rows` and `stages`. Status is `present`, `removed` or `source_absent`. Each stage carries its clause and before/after counts. In a CTE trace, `cte` names the step or is null for the outer SELECT.
- An ordinary audit includes `source_rows`, `source_keys`, `report_rows`, `expected_rows`, `key`, `violation_count`, and `examples`. NULL source keys form one group.
- An explicit input audit uses `input_rows` in place of `report_rows`. Example `output_rows` and `expected_rows` refer to the input of GROUP BY. The scope label appears on the standalone result or on the suite and agent check beside `passed`, and in agent discovery.
- A diff includes `before_rows`, `after_rows`, `added_keys`, `removed_keys`, `increased_keys`, `decreased_keys`, `changed_keys` and `examples`. The four categories are disjoint. With `value`, `modified_keys` is a fifth category for equal key counts but different value multiplicities. Examples include key and row counts. Value examples show one decreased and one increased value where present, each with both frequencies. A null witness means no such value; a witness whose `value` is null describes SQL NULL. Text comparisons use exact UTF-8 bytes. Compatible numeric comparisons use DuckDB equality for the same type on both sides.
- Suite JSON has `schema_version: 1`, `failed_checks` and an ordered `checks` array. Each entry has `name`, `type`, `passed` and the corresponding `result`. The Markdown form includes check names, scope labels and counts only. Read agent `scope` alongside `type`. For `audit`, it identifies GROUP BY input counts. For `diff`, the scope warning appears only on passing key-only checks and says “Only rows per key were counted. Values were not compared.” Each combination of key columns counts as one key. The warning also appears in text and Markdown, while suite JSON keeps its existing fields. Source values can appear in text and JSON examples.

## Agent errors

Reason codes apply to unsupported shapes the parser can read. For example, DuckDB accepts `ORDER BY 1!`, but SQLGlot cannot parse it, so sqlwhy reports invalid SQL without a reason code. For a recognized unsupported shape, `run_checks` raises `CheckError` with a fixed `reason` code. JSON includes `reason` and a fixed hint in `error`. MCP includes the same code and hint in its error text.

A refused batch returns no results. Run `next` (MCP `Next:`, Python `err.next_call`) if present. It keeps the original limit and all other selected checks, including earlier ones. For `example_trace`, totals succeeded and tracing examples failed. Run `retry` immediately for totals with `limit: 0`. For other errors, correct the refused check before retrying. Check errors without a reason also tell you to stop and keep the retry arguments for use after correction.

The 2.1.0 codes remain stable. When a newly supported feature exposes another restriction, the code names that restriction. LIMIT/OFFSET still report `other` and expression subqueries report `expression`, with more specific hints. Input checks cannot verify totals, ranks or top-N membership.

- `invalid_key` identifies missing, malformed or unknown audit source keys on selection. A source key lost in projection still reports `key_projection`.
- `expression` covers unsupported scalar expressions, including function calls, operators, predicates and casts. DuckDB aggregates the parser does not recognize, such as `product`, also report `expression` unless they have a `FILTER` clause.
- `aggregate` covers aggregates the parser recognizes and any call with `FILTER`.
- `window_function` covers window functions and named window definitions, even when unused.
- Other specific limits use `distinct`, `group_by`, `set_operation`, `multiple_joins`, `join_type`, `join_condition`, `key_projection`, `cte` or `source`.
- `other` covers unsupported shapes without a specific code.

## Report ordering

Ordinary audit, trace and suite checks accept `ORDER BY` in any otherwise supported SELECT, including a linear CTE. The two independent imports must be unordered. DuckDB binds column references (including `main.orders.id`), aliases, one-based positions and `ALL` and applies direction and NULL placement. Columns and positions can be parenthesized. `(1)` is a position. In `ORDER BY`, unary plus (including `+1` and `+id`) is unsupported. Elsewhere, `SELECT +id` still works for numeric keys. If any catalog on the connection contains a scalar macro named `+`, audit and trace reject both unary and binary `+` operators in the report with reason `expression`, even outside the active search path. Ordering adds no trace stage. After full evaluation, trace drops accepted sorts from every stage, and audit totals use the original report. Audit examples still follow source-key order.

An unordered trace can skip conversions in SELECT expressions unused by later filters or joins. A conversion needed by a later filter or join can still fail.

Standalone ordered traces pay for the full report and sort on every call, even for one key. An alias, position or `ALL` can require a failing conversion on a different key. Binding errors retain DuckDB's diagnostics. If full-report execution fails, Python and the trace CLI report “The whole ordered report must run before one key can be traced. It failed. Run the report or sqlwhy audit to see the cause.” Audit and check retain DuckDB's execution diagnostics, which can include values and SQL. Agent JSON and MCP keep their count-only error contract.

For nested sort expressions the first unsupported node in breadth-first traversal determines the reason. For example, `abs(sum(id))` reports `expression` at `abs`, `sum(id) + 1` reports `aggregate` at `sum`, and `sum(id) OVER ()` reports `window_function` at the window. Other computed sort keys and `COLLATE` report `expression`. `DISTINCT ON` reports `distinct`. `LIMIT`, `OFFSET`, `FETCH` and `QUALIFY` report `other` when they are the only unsupported clause.

## Python

Audit keys, diff keys and selected diff values support booleans, fixed-width integers, DECIMAL, FLOAT/DOUBLE, VARCHAR, BLOB, UUID, DATE and plain microsecond TIMESTAMP. A diff requires matching column types on both sides. Decimal values are rendered as exact fixed-point strings, blobs as hex strings (convert them to bytes before passing one to a trace), and nonfinite floats as strings. For large JSON integers, use a decoder that preserves integer precision.

For DATE and plain microsecond TIMESTAMP keys, trace requires exact targets for strings and Python `date` and `datetime` objects, including subclasses such as pandas `Timestamp`. DuckDB interprets the input. DATE accepts midnight and rejects a nonzero time, offset or zone. For example, `2024-2-29 00:00` selects the leap day and `2024-2-29 12:00` raises `ValueError`. TIMESTAMP requires all fractional digits after the sixth to be zero. Use ASCII digits and a single decimal point per fraction. DuckDB’s time zone rules still apply to TIMESTAMP inputs. For years outside 1–9999, trace rejects timezone-aware objects, so pass ISO text with an offset for TIMESTAMP keys.

Exactness checks raise `ValueError` before trace stages run. For DATE and plain TIMESTAMP keys, trace checks strings and built-in Python integers for conversion before the scan. An invalid target such as `2024-02-30` raises a conversion error naming the target type. Both messages omit the target value.

Other input objects, including NumPy `datetime64` and `duckdb.Value` wrappers, use DuckDB conversion directly. Trace also uses DuckDB conversion for all targets on other temporal key types, including TIMESTAMP_S, TIMESTAMP_MS, TIMESTAMP_NS, TIME, TIME_NS, both zoned types and INTERVAL. These conversions can round or truncate a target onto another key.

Generated SQL binds built-in functions to `system.main`. Audit and diff examples, value witnesses and filter samples use ascending native order with NULLs first, independent of DuckDB’s default sort direction. Filter samples are formatted after selection. DATE and plain TIMESTAMP samples and example keys use ISO text with astronomical years (`0000` for 1 BC, `-0001` for 2 BC) and expanded years beyond 9999. Use `infinity` and `-infinity` explicitly. Python minima and maxima are finite. Replay the example with `--trace k=2024-02-29T12:00:00.000001` or use `k=NULL` for a null key.

The source distribution provides two offline adoption examples beyond the trace parser's SQL subset. The QuickBooks example compares a full pre-fix compilation with a local INNER-to-LEFT repair on synthetic staging data and finds the restored debit and credit for payment 1. The Shopify example compares the compiled query with a local shipping rollup and finds a value change for `save5`. Run `python -m pytest -q tests/test_diff.py tests/test_diff_values.py` after installing the test extra.

The public imports are `trace_row(connection, sql, key, value)`, `audit_rows(connection, sql, key, expected_rows, limit=5, *, before_group_by=False)`, `diff_rows(connection, before, after, key, *, after_key=None, value=None, limit=5)` and `check_project(path, *, limit=5)`. They return dictionaries. Callers of the first three own their DuckDB connection and transaction. Start a read-only transaction before obtaining counts and examples to guard against concurrent changes to data, macros and other definitions. The CLI and `check_project` handle the transaction for you.

Breaking changes to these contracts require a new major version. The supported SQL shapes and exhibited limitations are documented in the [README](../README.md#scope). For grouped tables or views, use `diff_rows(connection, before, after, key, value="MEASURE")`. A key-only diff counts rows per key and misses changed totals.
