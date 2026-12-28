# sqlwhy 2.x contracts

The CLI runs locally. Use deterministic input tables or views built from the same data snapshot. A row-count or value difference describes the data; the expected grain and the business decision belong to the author of the check.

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

When an audit query falls outside the supported scope, `run_checks` raises `CheckError` with a fixed `reason` code. The JSON error includes `reason` alongside `retry`. MCP includes the code and a fixed hint.

- `expression` covers unsupported scalar expressions, including function calls, operators, predicates and casts. DuckDB aggregates the parser does not recognize, such as `product`, also report `expression` unless they have a `FILTER` clause.
- `aggregate` covers aggregates the parser recognizes and any call with `FILTER`.
- `window_function` covers window functions and named window definitions, even when unused.
- Other specific limits use `distinct`, `group_by`, `set_operation`, `multiple_joins`, `join_type`, `join_condition`, `key_projection`, `cte` or `source`.
- `other` covers unsupported shapes without a specific code.

## Python

Audit keys, diff keys and selected diff values support booleans, fixed-width integers, DECIMAL, FLOAT/DOUBLE, VARCHAR, BLOB and UUID. A diff requires matching column types on both sides. Decimal values are rendered as exact fixed-point strings, blobs as hex strings, and nonfinite floats as strings. For large JSON integers, use a decoder that preserves integer precision.

The unreleased checkout also supports DATE and plain TIMESTAMP keys and diff values. Use `YYYY-MM-DD` or a Python `date` for DATE. A time component is an error, even at midnight. For TIMESTAMP, use `YYYY-MM-DDTHH:MM:SS[.ffffff]` (a space also works), a naive Python `datetime`, or a date for midnight. Unzoned keys reject UTC offsets and timezone-aware objects.

Trace also accepts TIMESTAMP_S, TIMESTAMP_MS, TIMESTAMP_NS, TIME, TIME_NS, TIMESTAMP WITH TIME ZONE and TIME WITH TIME ZONE. Use a clock such as `12:34:56.123456` or a Python `time` for time keys. For finite zoned targets, include a numeric UTC offset or `Z`, or use an aware Python object. For example, `2024-03-10T02:30:00-05:00` specifies an instant even across a daylight saving transition. Named zones and session defaults cannot supply the offset. TIME WITH TIME ZONE retains the offset as part of the key.

Fractional digits beyond the key precision must all be zero. The limits are zero digits for TIMESTAMP_S, three for TIMESTAMP_MS, nine for the NS types and six for the other clocks and timestamps. INTERVAL trace targets still use DuckDB conversion rules.

Filter samples are selected in native DuckDB order before formatting. DATE and plain TIMESTAMP samples and example keys use ISO text with astronomical years (`0000` for 1 BC, `-0001` for 2 BC) and expanded years beyond 9999. Use `infinity` and `-infinity` explicitly. Python minima and maxima are finite. Replay the example with `--trace k=2024-02-29T12:00:00.000001` or use `k=NULL` for a null key.

The checkout provides two offline adoption examples beyond the trace parser's SQL subset. The QuickBooks example compares a full pre-fix compilation with a local INNER-to-LEFT repair on synthetic staging data and finds the restored debit and credit for payment 1. The Shopify example compares the compiled query with a local shipping rollup and finds a value change for `save5`. Run `python -m pytest -q tests/test_diff.py tests/test_diff_values.py` after installing the test extra.

The public imports are `trace_row(connection, sql, key, value)`, `audit_rows(connection, sql, key, expected_rows, limit=5)`, `diff_rows(connection, before, after, key, *, after_key=None, value=None, limit=5)` and `check_project(path, *, limit=5)`. They return dictionaries. Callers of the first three own their DuckDB connection and transaction. When data can change concurrently, start a read-only transaction before obtaining counts and examples. The CLI and `check_project` handle the transaction for you.

Breaking changes to these contracts require a new major version. The supported SQL shapes and exhibited limitations are documented in the [README](../README.md#scope). A full-output diff runs on already-built tables or views, including outputs from SQL beyond the trace parser's scope.
