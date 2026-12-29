"""One tool catalog for JSON callers and the optional local MCP server."""

import argparse
import asyncio
import json
import sys
from importlib.metadata import version
from pathlib import Path

from .agent import MAX_CHECKS, MAX_LIMIT, MAX_NAME, CheckError, list_checks, run_checks
from .cli import _Once

_CHECKS = {"type": "array", "maxItems": MAX_CHECKS, "items": {"type": "object", "required": ["name", "type"]}}
_TOOLS = {
    "list_checks": (
        "List the configured DuckDB audits and diffs without loading data. Use the exact names in run_checks.",
        {}, [], {"checks": _CHECKS},
    ),
    "run_checks": (
        "Omit names for all. Inspect failed_checks. A pass covers only the stated scope. "
        "matched_pairs counts pairs. At the join stage, a left join keeps unmatched left rows. "
        "An inner join drops them. No IDs or values. limit=0 for counts only. "
        "Run next if given. Follow the retry hint.",
        {"names": {"type": "array", "minItems": 1, "maxItems": MAX_CHECKS, "uniqueItems": True,
                   "items": {"type": "string", "minLength": 1, "maxLength": MAX_NAME}},
         "limit": {"type": "integer", "minimum": 0, "maximum": MAX_LIMIT, "default": 3}},
        [], {"failed_checks": {"type": "integer"}, "checks": _CHECKS},
    ),
}


def _catalog():
    for name, (description, params, required, fields) in _TOOLS.items():
        output = {"schema_version": {"const": 1}, **fields}
        yield dict(name=name, description=description,
                   inputSchema=dict(type="object", properties=params, required=required, additionalProperties=False),
                   outputSchema=dict(type="object", properties=output, required=list(output)),
                   annotations=dict(readOnlyHint=True, destructiveHint=False, openWorldHint=False))


def _call(name, args, project):
    if name not in _TOOLS or not isinstance(args, dict):
        raise ValueError("Expected a known tool and a JSON argument object.")
    _, params, required, _ = _TOOLS[name]
    if not set(required) <= args.keys() <= params.keys():
        raise ValueError("Check the required and allowed arguments in the tool schema.")
    if "names" in args and args["names"] is None:
        raise ValueError("Omit names for all checks or provide a nonempty list.")
    # JSON Schema considers 2 and 2.0 the same integer. Keep the Python API strict.
    if isinstance(limit := args.get("limit"), float) and limit.is_integer():
        args = {**args, "limit": int(limit)}
    return list_checks(project) if name == "list_checks" else run_checks(project, **args)


async def _serve(project):
    try:
        import anyio
        from mcp.server import Server
        from mcp.server.stdio import stdio_server
        from mcp.types import TextContent, Tool
    except ImportError:
        raise SystemExit('Install the MCP extra with python -m pip install "sqlwhy[mcp]".') from None

    server = Server("sqlwhy", version=version("sqlwhy"))
    lock = asyncio.Lock()

    @server.list_tools()
    async def tools():
        return [Tool(**spec) for spec in _catalog()]

    # Share validation with JSON mode. Never echo client input in validation errors.
    @server.call_tool(validate_input=False)
    async def call(name, arguments):
        async with lock:
            try:
                result = await asyncio.to_thread(_call, name, arguments, project)
            except CheckError as err:
                if err.reason is None:
                    raise
                retry = json.dumps(err.retry, separators=(",", ":"))
                label = "Retry" if err.reason == "example_trace" else "Retry after correction"
                message = f"Reason: {err.reason}. {err.hint} {label}: {retry}"
                if err.next_call:
                    message += f" Next: {json.dumps(err.next_call, separators=(',', ':'))}"
                raise ValueError(message) from None
        return [TextContent(type="text", text=json.dumps(result, separators=(",", ":")))], result

    sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    async with stdio_server(stdout=anyio.wrap_file(sys.stdout)) as streams:
        await server.run(*streams, server.create_initialization_options())


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--project", action=_Once, help="Trusted sqlwhy TOML file")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--describe", action="store_true", help="Print the tool schemas as JSON")
    mode.add_argument("--call", action=_Once, choices=_TOOLS, help="Read one UTF-8 JSON argument object from stdin (64 KiB max)")
    mode.add_argument("--mcp", action="store_true", help="Serve tools over MCP stdio")
    opts = parser.parse_args()
    if opts.describe:
        print(json.dumps({"tools": list(_catalog())}))
        return 0
    if not opts.project:
        parser.error("--project is required for --call and --mcp")
    try:
        project = Path(opts.project).absolute()
        if opts.mcp:
            return asyncio.run(_serve(project))
        raw = sys.stdin.buffer.read(65537)
        if len(raw) > 65536:
            raise ValueError("Input exceeds 64 KiB.")
        try:
            args = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError):
            raise ValueError("Expected a UTF-8 JSON object on stdin.") from None
        print(json.dumps(_call(opts.call, args, project), separators=(",", ":")))
        return 0
    except ValueError as err:
        error = {"schema_version": 1, "error": str(err)}
        if isinstance(err, CheckError):
            error["retry"] = err.retry
            if err.reason is not None:
                error.update(reason=err.reason, error=err.hint)
                if err.next_call:
                    error["next"] = err.next_call
        print(json.dumps(error, separators=(",", ":")), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
