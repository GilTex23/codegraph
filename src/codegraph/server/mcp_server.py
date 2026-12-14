"""MCP server exposing the graph over stdio.

Thin on purpose: every tool is a docstring plus a one-line delegation to
``GraphTools``.  The docstrings matter more than they look -- they are the only
thing the agent sees when deciding whether to query the graph or fall back to
reading files, so each one says *when* to reach for it.

Written against the ``mcp`` 2.x API (``mcp.server.MCPServer``); the 1.x
``FastMCP`` class no longer exists.
"""

from __future__ import annotations

from .. import __version__
from ..config import Config, ConfigError
from .tools import GraphTools

INSTRUCTIONS = """\
A pre-built graph of this codebase: declarations, calls, imports, inheritance,
and (when configured) the HTTP routes joining frontend to backend.

Use context(task) for cross-file questions with a known symbol, route or path.
For a known literal or a single declaration, a targeted text search also works.
  get_project_overview     -> orient yourself in an unfamiliar repo
  get_domain_slice("task") -> every layer touching one domain entity, in one call
  search_symbol / get_definition -> find and read one declaration
  get_callers / get_callees / get_neighbors -> follow the blast radius of a change
  get_directory_outline    -> which file do I want, before opening one
  get_file_outline         -> instead of reading a whole file
  get_change_impact        -> what am I editing, and what does it break
  trace_field              -> SQLAlchemy field access, schemas, API, UI and tests
  trace_endpoint           -> follow one HTTP route end to end
  trace_operation          -> follow one queued RPC operation and its receipt

A result tagged `[heuristic]` is a candidate inferred from names, types or
route patterns. Check the call site to confirm it. `third-party` identifies a
symbol supplied by a library outside the graph.

Use get_index_status() to check freshness. update_index() writes the local graph.
The graph is a snapshot; re-run `codegraph build` after large edits.
"""


def build_server(config: Config):
    """Create the MCP server bound to a project's graph."""
    try:
        from mcp.server import MCPServer
    except ImportError as exc:
        raise ConfigError("Install codegraph[mcp] to run the MCP server") from exc

    from ..usage import UsageRecorder, usage_path

    tools = GraphTools(config)
    server = MCPServer(
        name="codegraph",
        version=__version__,
        instructions=INSTRUCTIONS,
        middleware=[UsageRecorder(usage_path(config))] if config.server.record_usage else [],
    )

    @server.tool()
    def context(task: str, max_tokens: int = 1200) -> str:
        """Find compact evidence for a task. Include a symbol, HTTP route or file path.

        Ask who calls a symbol to see call sites. max_tokens bounds the returned
        text in o200k_base tokens. A trailing ellipsis marks omitted lines.
        """
        return tools.context(task, max_tokens)

    @server.tool()
    def search_symbol(query: str, type: str | None = None) -> str:
        """Full-text search for declarations by name, signature or docstring.

        Use this first when you know roughly what something is called. Returns
        name, kind, file:line and signature -- never function bodies. Optional
        `type` filters to one of: module, class, function, method, variable,
        interface, type_alias, enum, component, endpoint.
        """
        return tools.search_symbol(query, type)

    @server.tool()
    def get_definition(name: str) -> str:
        """Show one symbol's definition: signature, docstring, path, line range.

        Includes the full source only when the declaration is shorter than the
        configured snippet limit; otherwise it tells you which lines to read.
        Pass a `qualified_name` (`path/to/file.py::Class.method`) when a plain
        name is ambiguous.
        """
        return tools.get_definition(name)

    @server.tool()
    def get_callers(name: str) -> str:
        """List everything that calls `name`, with file and call-site line.

        Use before changing a signature or deleting code. Check call sites
        tagged `[heuristic]` to confirm the inferred target.
        """
        return tools.get_callers(name)

    @server.tool()
    def get_callees(name: str) -> str:
        """List what `name` calls, with resolved targets where known.

        Use to understand what a function does without reading its body.
        Unresolved entries still show the raw target name, which is a good
        search term.
        """
        return tools.get_callees(name)

    @server.tool()
    def get_file_outline(path: str) -> str:
        """Structure of one file: every declaration, nested, with line ranges.

        Use this **instead of reading the file** when you only need to know
        what is in it. Bodies are never included.
        """
        return tools.get_file_outline(path)

    @server.tool()
    def get_directory_outline(path: str) -> str:
        """What is in a directory: one line per file with its exported names.

        Use this to decide **which** file you want, before spending a
        `get_file_outline` on it. Coarser on purpose — names only, no
        signatures — so a folder of twenty files still costs a few hundred
        tokens.
        """
        return tools.get_directory_outline(path)

    @server.tool()
    def get_change_impact(base: str | None = None) -> str:
        """What you are editing right now, and who calls it.

        Use at the start of a task to see the blast radius of work in progress:
        changed files, the declarations inside the changed lines, and their
        callers. `base` optionally names a git ref to compare against (a branch
        or commit); by default it reports uncommitted work. Falls back to
        comparing the working tree against the graph when git is unavailable.
        """
        return tools.get_change_impact(base)

    @server.tool()
    def get_imports(path: str) -> str:
        """What a file imports and which files import it.

        Use to map module boundaries, find the real source of a re-exported
        symbol, or judge the blast radius of editing a module.
        """
        return tools.get_imports(path)

    @server.tool()
    def get_neighbors(name: str, depth: int = 1) -> str:
        """The subgraph around a symbol: callers, callees, imports, inheritance.

        Use when a symbol is unfamiliar and you want its context in one call.
        `depth` is capped at 2 and the output is hard-limited; prefer depth 1.
        """
        return tools.get_neighbors(name, depth)

    @server.tool()
    def get_project_overview() -> str:
        """Directory-level map: file counts plus the key exported symbols.

        Use at the very start of a task in an unfamiliar repository, before
        any searching.
        """
        return tools.get_project_overview()

    @server.tool()
    def get_domain_slice(domain: str) -> str:
        """Every layer touching one domain entity, grouped model/schema/api/service/frontend.

        The highest-value query on a layered codebase: one call replaces a
        dozen searches. Naming style and plurals are normalised, so
        "design request", `design_requests` and `DesignRequest` are the same
        domain. Returns file paths and signatures only.
        """
        return tools.get_domain_slice(domain)

    @server.tool()
    def trace_endpoint(path_or_name: str) -> str:
        """Follow one HTTP route: endpoint -> handler -> callees -> frontend callers.

        Accepts a URL path (`/tasks/{task_id}`), a fragment of one, or a
        handler name. If the HTTP bridge is disabled the backend half is still
        returned, marked as such.
        """
        return tools.trace_endpoint(path_or_name)

    @server.tool()
    def trace_field(name: str, max_tokens: int = 1200) -> str:
        """Trace a SQLAlchemy Model.field or table.column through services, API, UI and tests.

        Heuristic links identify possible dependencies. Check locations before changing behavior.
        """
        return tools.trace_field(name, max_tokens)

    @server.tool()
    def trace_operation(name: str) -> str:
        """Trace a named queued RPC operation from admission through execution and polling."""
        return tools.trace_operation(name)

    @server.tool()
    def get_index_status() -> str:
        """Check source and configuration freshness without rebuilding the graph."""
        from ..diagnostics import status

        return status(config)

    @server.tool()
    def update_index() -> str:
        """Write an incremental update to this project's local graph."""
        from ..config import load_config
        from ..indexer import build

        if config.source and load_config(config.source) != config:
            raise ConfigError("Configuration changed. Reconnect MCP before updating.")
        with tools._lock:
            return build(config).render()

    return server


def serve(config: Config) -> None:
    """Run the MCP server on stdio until the client disconnects."""
    build_server(config).run("stdio")
