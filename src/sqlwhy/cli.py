import argparse
import html
import json
import re
import sys
from importlib.metadata import version
from pathlib import Path

import duckdb

from ._logging import suppress_sqlglot_logs
from .audit import GROUP_SCOPE, audit_rows
from .demo import DEMOS, open_demo, trace_flat_counts
from .diff import _diff_scope, diff_rows
from .engine import _KEY, trace_row
from .files import load_sql, open_db, open_tables
from .project import check_project
from .query import UnsupportedSQLShape

_DIFF_GUIDE = ("Include the full group key in both outputs. Repeat --key per key column. "
               "Replace MEASURE with each total or column that matters, one check each. "
               "Nothing besides the key? Omit --value. A key-only diff counts rows per key and misses changed totals.")
STATUSES = ("present", "removed", "source_absent")


def _trace_arg(arg):
    # An equals sign inside a quoted identifier belongs to the name.
    arg = arg.lstrip()
    match = _KEY.match(arg)
    split = match.end() if match else 0
    suffix, sep, raw = arg[split:].partition("=")
    key = arg[:split] + suffix
    if not sep or not key.strip():
        raise argparse.ArgumentTypeError("expected KEY=VALUE, such as orders.id=42")
    if raw.startswith('"'):
        try:
            val = json.loads(raw)
        except json.JSONDecodeError as err:
            raise argparse.ArgumentTypeError("invalid JSON-quoted trace value") from err
    elif raw.upper() == "NULL":
        val = None
    else:
        val = int(raw) if re.fullmatch(r"0|-?[1-9][0-9]*", raw) else raw
    return key.strip(), val


def _nonnegative_int(raw):
    try:
        count = int(raw)
    except ValueError:
        count = -1
    if count < 0:
        raise argparse.ArgumentTypeError("expected a nonnegative integer")
    return count


class _Once(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest) is not None:
            advice = " Run one check per measure." if self.dest == "value" else ""
            parser.error(f"{option_string} can be specified only once.{advice}")
        setattr(namespace, self.dest, values)


def _inputs(parser):
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--db", action=_Once, type=Path, help="existing DuckDB file opened read-only")
    inputs.add_argument("--table", action="append", metavar="NAME=FILE",
                        help="local CSV or Parquet file to load as NAME (repeatable)")


class _ArgumentParser(argparse.ArgumentParser):
    def _get_option_tuples(self, option_string):
        # argparse handles exact matches first. Exclude only this opt-in from prefix matches.
        return [match for match in super()._get_option_tuples(option_string)
                if match[1] != "--before-group-by"]

    def error(self, message):
        super().error(_display(message))


def _parser(command):
    if command == "check":
        parser = _ArgumentParser(prog="sqlwhy check", description="Run the audit and diff checks in a TOML suite.")
        parser.add_argument("project", type=Path, help="path to the project TOML")
        parser.add_argument("--limit", type=_nonnegative_int, default=5, help="maximum examples per check")
        output = parser.add_mutually_exclusive_group()
        output.add_argument("--json", action="store_true", help="print the versioned suite report")
        output.add_argument("--markdown", action="store_true", help="print a CI job summary with counts only")
        return parser
    if command == "diff":
        parser = _ArgumentParser(prog="sqlwhy diff", description="Use --value MEASURE for totals. " + _DIFF_GUIDE)
        parser.add_argument("before", help="baseline table or view")
        parser.add_argument("after", help="candidate table or view")
        _inputs(parser)
        parser.add_argument("--key", action="append", required=True, help="baseline key column (same name on both sides by default)")
        parser.add_argument("--after-key", action="append", help="if renamed, repeat for every candidate key column in order")
        parser.add_argument("--value", action=_Once, help="compare values in this column within each key, including duplicates")
        parser.add_argument("--limit", type=_nonnegative_int, default=5, help="maximum examples (default: 5)")
        parser.add_argument("--json", action="store_true", help="print the result as JSON")
        return parser
    demo, audit = command == "demo", command == "audit"
    names = "\n".join(f"  {name:<16} {description}" for name, (description, _) in DEMOS.items())
    examples = (
        "Examples\n"
        "  sqlwhy report.sql --db audit.duckdb --trace orders.id=42\n"
        "  sqlwhy report.sql --table orders=orders.csv --trace orders.id=42\n"
        "  sqlwhy audit report.sql --db audit.duckdb --key orders.id --expect-rows 1\n"
        "  sqlwhy diff previous_orders current_orders --key order_id --value MEASURE --db audit.duckdb\n"
        "  sqlwhy check sqlwhy.toml\n"
        "  sqlwhy demo cte-audit\n\n"
    )
    overview = (
        "Find missing or duplicated source keys in DuckDB query results.\n\n"
        "Commands\n"
        "  QUERY.sql   Trace one source key through a query's joins and filters.\n"
        "  audit       Check expected row counts for every source key.\n"
        f"  diff        Compare saved outputs with --value MEASURE. {_DIFF_GUIDE}\n"
        "  check       Run a TOML suite of audit and diff checks.\n"
        "  demo        Try a built-in example with sample data."
    )
    parser = _ArgumentParser(
        prog=f"sqlwhy {command}" if command else "sqlwhy",
        description=("Run a built-in row trace or CTE audit." if demo else
                     "Check the report row count for every source key." if audit else
                     overview),
        epilog=None if audit else ("" if demo else examples) + "Built-in demos\n" + names,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    if command is None:
        parser.add_argument("--version", action="version", version=f"sqlwhy {version('sqlwhy')}")
    if demo:
        parser.add_argument("name", nargs="?", choices=DEMOS, default="left-join-null")
    else:
        parser.add_argument("sql_file", metavar="QUERY.sql", type=Path, help="UTF-8 SQL file")
        _inputs(parser)
        if audit:
            parser.add_argument("--key", action="append", required=True, metavar="COLUMN", help="key column on the leftmost table")
            parser.add_argument("--before-group-by", action="store_true", help=GROUP_SCOPE)
        else:
            parser.add_argument("--trace", action="append", required=True, metavar="KEY=VALUE", type=_trace_arg,
                                help="source key and value (NULL for SQL NULL, double quotes for text)")
    if audit or demo:
        parser.add_argument("--limit", metavar="N", type=_nonnegative_int,
                            help="maximum examples for cte-audit (default: 5)" if demo else
                                 "maximum audit examples (default: 5)")
    parser.add_argument("--json", action="store_true", help="print the result as JSON")
    if not audit:
        parser.add_argument("--expect", action=_Once, choices=STATUSES, help="exit 1 when the trace status differs")
    parser.add_argument("--expect-rows", action=_Once, metavar="N", type=_nonnegative_int, required=audit,
                        help="exit 1 when any source key has a different row count in the selected scope"
                        if audit else "expected report rows per source key")
    return parser


_CONTROL_ESCAPES = {
    code: f"\\x{code:02x}"
    for code in (*range(32), *range(127, 160))
    if code not in (9, 10)
}
_CONTROL_ESCAPES[13] = r"\r"


def _one_or_many(items):
    return items[0] if items and len(items) == 1 else items


def _display(text):
    """Keep line breaks and tabs readable without allowing terminal control sequences."""
    if isinstance(text, list):
        return _literal(text)
    return text.replace("\r\n", "\n").translate(_CONTROL_ESCAPES)


# JSON already escapes C0. Keep the remaining escapes valid for --trace.
_JSON_ESCAPES = {code: f"\\u{code:04x}" for code in range(127, 160)}


def _literal(value):
    if value is None:
        return "NULL"
    return json.dumps(value, ensure_ascii=False, default=str).translate(_JSON_ESCAPES)


def _clause(stage):
    clause = stage["clause"]
    if "cte" in stage:
        label = stage["cte"] if stage["cte"] is not None else "final SELECT"
        clause = f"[{label}] {clause}"
    return _display(clause)


def _show_stage(stage):
    count = str(stage["after"])
    if stage["before"] is not None:
        count = f"{stage['before']} -> {count}"
    print(f"  {_clause(stage)}  [{count}]")
    print(f"    {_display(stage['detail'])}")
    for sample in stage.get("samples", ()):
        inputs = ", ".join(f"{_display(key)} = {_literal(val)}" for key, val in sample["inputs"].items())
        if inputs:
            print(f"    {sample['outcome']} with {inputs}")


def _show(result):
    target = result["target"]
    print(f"Tracing {_display(target['key'])} = {_literal(target['value'])}")
    for stage in result["stages"]:
        _show_stage(stage)
    print(f"Result  {result['status']}")


def _show_flat_counts(result):
    print(f"Source rows: {result['source_rows']}  |  Report rows: {result['result_rows']}")
    for trace in result["traces"]:
        print(f"\nOrder {trace['target']['value']}")
        for stage in trace["stages"][1:]:
            if stage["before"] != stage["after"]:
                _show_stage(stage)


def _show_audit(result):
    expected = result["expected_rows"]
    examples = result["examples"]
    rows = "row" if expected == 1 else "rows"
    if "scope" in result:
        print(result["scope"])
    label = "input" if "input_rows" in result else "report"
    count = result[f"{label}_rows"]
    print(f"Expected {expected} {label} {rows} per {_display(result['key'])}")
    print(f"Source rows {result['source_rows']}  |  Source keys {result['source_keys']}"
          f"  |  {label.title()} rows {count}")
    print(f"Violations {result['violation_count']}  |  Examples shown {len(examples)}")
    for trace in examples:
        target = trace["target"]
        source, *stages = trace["stages"]
        print(f"\n{_display(target['key'])} = {_literal(target['value'])}  [expected {expected}, got {trace['output_rows']}]")
        if source["after"] != expected:
            print(f"  {_clause(source)}  [source count already differs: {source['after']}]")
        elif stages and "lookup_cte" in stages[0]:
            print(f"  {_clause(source)}  [source rows: {source['after']}]")
        for stage in stages:
            detail = ""
            if stage["before"] == stage["after"]:
                if not stage.get("removed_source_rows") and "lookup_cte" not in stage:
                    continue
                detail = f"  {stage['detail']}"
            if truth := stage.get("truth_counts"):
                detail = (f"  {truth['UNCLASSIFIED']} unclassified" if "UNCLASSIFIED" in truth else
                          f"  FALSE {truth['FALSE']}, UNKNOWN {truth['UNKNOWN']} (SQL NULL)")
            print(f"  {_clause(stage)}  [{stage['before']} -> {stage['after']}]{detail}")


def _show_diff(result):
    print(f"Report rows {result['before_rows']} -> {result['after_rows']}  |  Changed keys {result['changed_keys']}")
    print(f"Added {result['added_keys']}  |  Removed {result['removed_keys']}  |  "
          f"Increased {result['increased_keys']}  |  Decreased {result['decreased_keys']}")
    for ex in result["examples"]:
        print(f"  {_literal(ex['key'])}  [{ex['before_rows']} -> {ex['after_rows']}]")
        for side in ("decreased_value", "increased_value"):
            if v := ex.get(side):
                print(f"    {_display(result['value_column'])} = {_literal(v['value'])}  "
                      f"[{v['before_rows']} -> {v['after_rows']}]")
    if "modified_keys" in result:
        print(f"Equal-count keys with changed values: {result['modified_keys']}")
    elif scope := _diff_scope(result):
        print(scope)


def _cli_error(parser, err):
    msg = str(err)
    # A broken join or a wrong flag needs a correction, not a comparison.
    wrong_input = getattr(err, "_hint", None) in ("missing_condition", "using", "using_syntax") or (
        getattr(err, "_hint", None) == "no_group" and err.reason == "group_by")
    if isinstance(err, UnsupportedSQLShape) and not wrong_input:
        command = "  sqlwhy diff BEFORE AFTER --db ... --key ..."
        if err.reason == "distinct":
            command = f"Compare a measure:\n{command} --value MEASURE\nOnly key columns:\n{command}"
        else:
            command += " --value MEASURE"
        msg += ("\n\nIf DuckDB can run the report, compare saved outputs with diff without changing it. "
                "Save both outputs as tables or views. "
                f"{_DIFF_GUIDE}\n{command}\n"
                "Report an unsupported SQL shape at "
                "https://github.com/yyzquwu/sqlwhy/issues/new?template=unsupported-sql.yml")
    parser.error(msg)


@suppress_sqlglot_logs()
def main(argv=None):
    console = argv is None
    if console:
        for stream in (sys.stdout, sys.stderr):
            if getattr(stream, "reconfigure", None):
                stream.reconfigure(errors="backslashreplace")
        argv = sys.argv[1:]
    command = argv[0] if argv and argv[0] in ("demo", "audit", "diff", "check") else None
    demo, audit = command == "demo", command == "audit"
    parser = _parser(command)
    args = parser.parse_args(argv[1:] if command else argv)
    if command == "check":
        try:
            report = check_project(args.project, limit=args.limit)
        except (OSError, ValueError, duckdb.Error) as err:
            _cli_error(parser, err)
        if args.json:
            print(json.dumps(report, indent=2))
        elif args.markdown:
            if console and getattr(sys.stdout, "reconfigure", None):
                sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
            print(f"### sqlwhy · {len(report['checks'])} checks, {report['failed_checks']} failed\n")
            for row in report["checks"]:
                audit = row["type"] == "audit"
                count = row["result"]["violation_count" if audit else "changed_keys"]
                unit = "violation" if audit else "changed key"
                name = html.escape(" ".join(_display(row["name"]).splitlines()))
                label = row.get("scope") or _diff_scope(row["result"])
                scope = f" {label}" if label else ""
                print(f"- **{'PASS' if row['passed'] else 'FAIL'}**{scope} <code>{name}</code> "
                      f"({count} {unit}{'' if count == 1 else 's'})")
        else:
            for row in report["checks"]:
                label = row.get("scope") or _diff_scope(row["result"])
                scope = f"  {label}" if label else ""
                print(f"{'PASS' if row['passed'] else 'FAIL'}{scope}  {_display(row['name'])}")
                if not row["passed"]:
                    (_show_audit if row["type"] == "audit" else _show_diff)(row["result"])
            print(f"{len(report['checks'])} checks, {report['failed_checks']} failed")
        return int(report["failed_checks"] > 0)
    flat = demo and args.name == "flat-counts"
    cte_demo = demo and args.name == "cte-audit"
    if demo and args.limit is not None and not cte_demo:
        parser.error("--limit applies to the cte-audit demo.")
    if cte_demo and args.expect:
        parser.error("cte-audit checks all keys. Use --expect-rows for a per-key count.")
    if flat and (args.expect is not None or args.expect_rows is not None):
        parser.error("flat-counts traces two orders. Use --expect and --expect-rows with a single trace.")
    try:
        if demo:
            sql = DEMOS[args.name][1]
            con = open_demo(args.name)
        else:
            if command != "diff":
                sql = load_sql(args.sql_file)
            con = open_db(args.db) if args.db else open_tables(args.table)
        with con:
            con.execute("BEGIN TRANSACTION READ ONLY")
            if command == "diff":
                result = diff_rows(con, args.before, args.after, _one_or_many(args.key),
                                   after_key=_one_or_many(args.after_key),
                                   value=args.value, limit=args.limit)
            elif audit or cte_demo:
                result = audit_rows(con, sql, "o.id" if cte_demo else _one_or_many(args.key),
                                    1 if args.expect_rows is None else args.expect_rows,
                                    limit=5 if args.limit is None else args.limit,
                                    before_group_by=audit and args.before_group_by)
            elif flat:
                result = trace_flat_counts(con)
            else:
                if demo or len(args.trace) == 1:
                    key, value = ("o.id", 42) if demo else args.trace[0]
                else:
                    key, value = zip(*args.trace, strict=True)
                result = trace_row(con, sql, key, value)
            con.commit()
    except (OSError, ValueError, duckdb.Error) as err:
        _cli_error(parser, err)
    if args.json:
        print(json.dumps(result, indent=2, default=str))
    elif command == "diff":
        _show_diff(result)
    elif audit or cte_demo:
        _show_audit(result)
    elif flat:
        _show_flat_counts(result)
    else:
        _show(result)
    if command == "diff":
        return int(result["changed_keys"] > 0)
    if audit or cte_demo:
        return int(result["violation_count"] > 0)
    code = 0
    if args.expect and args.expect != result["status"]:
        print(f"Expected {args.expect}, got {result['status']}.", file=sys.stderr)
        code = 1
    if args.expect_rows is not None and args.expect_rows != result["output_rows"]:
        print(f"Expected row count {args.expect_rows}, got {result['output_rows']}.", file=sys.stderr)
        code = 1
    return code
