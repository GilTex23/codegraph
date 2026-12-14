# codegraph

A local code-graph indexer. It parses a project into SQLite — declarations,
calls, imports, inheritance, and the HTTP routes that join a frontend to its
backend — and serves that graph to AI coding agents over MCP.

Use the graph for questions that cross file or language boundaries. A targeted
text search is often cheaper for a known literal or a single declaration.

Fully offline and deterministic: no LLMs, no embeddings, no vector store, no
network calls, no graph database. Python's `ast` for Python, `tree-sitter` for
TypeScript, JavaScript and PHP, `sqlite3` for storage.

## Install

Run the installer once per user from this checkout with Python 3.11 or newer.
It installs all supported extras in a dedicated environment. Your project's
Python, pip and dependency versions stay in place. Only the directory with
the `codegraph` launcher is added to your user PATH.

```powershell
.\install.ps1
```

On Windows the installation lives under `%LOCALAPPDATA%\Codegraph`.
Use `.\install.ps1 -Python C:\path\to\python.exe` to choose Python.
The script also updates the current PowerShell session. Restart other
terminals and IDEs to pick up PATH changes. Use `-NoPath` to skip them.

```sh
sh install.sh
```

On Linux and macOS the installer uses `python3` (override with `PYTHON`),
`~/.local/share/codegraph` and a PATH entry in the shell startup file.
Open a fresh terminal. Use `--no-path` to skip the startup file change.

Rerun the same installer to update. The standard installation works after
removing the checkout. For development, use `.\install.ps1 -Editable` or
`sh install.sh --editable` and keep the checkout. Restart MCP after edits.
Run `.\uninstall.ps1` or `sh uninstall.sh` to remove the managed installation.
Project settings, graphs and usage history stay in each project.

For a minimal installation in a separate tool environment, `pip install .`
provides Python indexing and the CLI. Extras are `mcp`, `typescript`,
`php`, `deployment`, `semantic` and `all`.

## Use

Run `codegraph init` in each project root. It detects the layout, writes
`.codegraph.toml`, registers the MCP clients, updates Git ignore rules,
and builds `.codegraph/graph.db`. Restart the agent to load its new settings.
Your project commands continue to use your usual Python environment.

```bash
codegraph init --claude      # Claude only
codegraph init --codex       # Codex only
codegraph init --no-clients  # skip client setup
codegraph init --no-build    # defer the first build
```

The default selects both clients. `--no-gitignore` leaves Git settings alone.
Reserve `init --force` for replacing generated settings, including the project
configuration. To repair existing client paths after a move or an upgrade,
use the shared executable. If a project virtualenv shadows it, the Windows
launcher is `& "$env:LOCALAPPDATA\Codegraph\bin\codegraph.cmd" doctor`.
On Linux and macOS use `~/.local/share/codegraph/bin/codegraph doctor`.

```bash
codegraph doctor          # check configuration, client paths and index health
codegraph migrate         # update paths in existing project registrations
codegraph build           # refresh the graph after edits
codegraph stats --quality # inspect calls, JSX, imports and HTTP coverage
codegraph usage           # inspect MCP requests and context selections
codegraph query Task
codegraph trace-field ProductionOrder.status --max-tokens 1200
codegraph context "Who calls TaskService.list_tasks?" --max-tokens 300
codegraph instructions    # preview the optional agent instructions
codegraph serve           # MCP server on stdio
```

Migration leaves the index configuration and history in place. Restart MCP
after changing paths. If an earlier installation changed application packages,
restore them separately from the application's pinned requirements.

Builds reuse unchanged files by hash. With unchanged inputs and static
analysis, a repeat build also skips resolution, bridges and enrichment.
For body edits that preserve declarations, imports and inheritance, the
resolver checks outgoing links in edited files and incoming links to their
replaced nodes. TypeScript and JavaScript edits confined to the frontend
can keep backend routes and data relationships. Python-only edits can reuse client request locations while
matching them against the new backend routes.

Adding or removing files, changing bindings or settings, editing a file with
parse errors, or enabling Jedi triggers project-wide resolution. WordPress
and batches larger than 128 edited files also use that path. Unchanged files
still retain their parsed declarations. Use `codegraph build --verbose` for
phase timings and the number of static edges checked. Use `--full` to parse
all files again and rebuild the graph from scratch.

## Upgrade an existing project

After updating the shared installation, run these commands from the project
root. Use `--config PATH` to select a project directory or a TOML file.

```powershell
codegraph upgrade --dry-run
codegraph upgrade
codegraph doctor
```

On Windows, if an old project environment shadows the shared command,
use `& "$env:LOCALAPPDATA\Codegraph\bin\codegraph.cmd" upgrade`.
Restart the agent after upgrading. The command operates on the project.
It never installs packages, removes virtual environments or edits the Git index.

- `--dry-run` lists planned settings, client changes and index work without
  writing files or building a graph.
- Existing Codex and Claude stdio registrations receive the current paths.
  Codex gains missing approval entries for read-only tools. Existing
  approvals, exclusions and allowlists stay in effect. Index writes receive
  no automatic approval. Use `init` to register a missing client.
- `[project].config_version` records the applied settings migration.
  Version 1 adds missing Python analysis options, the usage recording
  default and the FastAPI base path setting where applicable. Existing
  values, custom include and exclude lists, wrapper definitions and comments
  survive. Legacy TypeScript lists gain JavaScript once. Pass
  `--keep-languages` on the first upgrade to preserve a restricted list.
  A later manual opt-out survives subsequent upgrades.
- The graph refreshes by default. `--no-build` defers it. Usage history
  stays in its own database. Only existing marked Codegraph blocks in
  `AGENTS.md` and `CLAUDE.md` are refreshed. `--no-instructions` skips them.
- Use `migrate` for path repairs alone. If a custom TOML layout cannot be
  updated safely, the upgrade stops before rewriting settings.

### Git and local settings

`init` and `upgrade` add `.codegraph.toml`, `.codegraph/` and the selected
clients' local paths to `.gitignore` by default. Inside a Git working tree
they create the file if missing. Use `--no-gitignore` to leave it untouched.
Use `--share-config` on either command to skip adding the TOML ignore rule.
This flag applies to that invocation and leaves existing rules in place.
For a public project, consider committing a reviewed `.codegraph.example.toml`
with relative paths instead of personal interpreter paths or RPC settings.

An ignore rule cannot hide files already tracked by Git. Codegraph warns
about these files. If the team wants to stop tracking a local configuration,
check that the ignore rule exists and review the staged deletion before
committing it. This keeps the file on the current machine.

```bash
git ls-files -- .codegraph.toml
git rm --cached -- .codegraph.toml
git diff --cached --stat
```

Previous commits retain the file. Avoid storing secrets in configuration.

## Trace a database field

After updating Codegraph, run `codegraph build` in the project and restart
its MCP connection. A read-only MCP request to `trace_field("ProductionOrder.status")`
or a question such as `codegraph context "Кто меняет ProductionOrder.status?"`
can follow a mapped SQLAlchemy column. The CLI accepts the model attribute
or the database name, including a renamed column.

```bash
codegraph trace-field ProductionOrder.status
codegraph trace-field production_orders.status --max-tokens 2400
```

The result separates writes, filters, reads and explicit Pydantic field mappings.
It shows possible routes through services, handlers, declared response types,
HTTP clients, React components and test references. A response type alone
does not establish that the handler serializes this field. A constructor
sets an in-memory value. Neither a constructor nor `commit()` by itself
proves a database change.

The trace follows resolved links up to four levels on each side of HTTP,
with a frontier of 120 nodes. It skips global guesses based solely on a name.
Increasing the token budget can show more examples per group, up to the
configured result limit. Counts describe indexed evidence within this search.
Multiple matches produce qualified names for a narrower query. Missing
links can reflect dynamic code, unsupported patterns or an incomplete index.
Verify inferred paths in source and check freshness with `codegraph doctor`.

## Agent usage

`codegraph usage` shows call counts by MCP client and by tool, the most
requested targets in the project, and the
latest calls with UTC timestamps. Use `codegraph usage --days 7 --limit 20` to
inspect the last week or add `--json` for a machine-readable report. One
session is one stdio server process with a recorded call. The client name
comes from MCP. An error counts a failed MCP request. An empty search result
is a successful call.

Each `context` request counts once, even if it runs several graph queries.
Reports show lookup modes, declaration-only responses, ambiguity, empty
results, truncation, stale indexes, repeated targets within sessions, serving
versions, median and p95 latency. Match and relationship totals include the
number of calls that provided each metric. For a field, relationships count
direct access and serialization evidence before display limits. JSON also
includes per-call details when available. Older entries retain their original
counts and show unknown versions and modes.

Counts are recorded locally from the first call to the updated server. Already
running clients need to reconnect. The history lives beside the graph in
`graph.db.usage.sqlite3` by default and survives full builds. Set
`record_usage = false` under `[server]` to stop collection on the next
connection. Reports remain available. Recorded targets include requested
paths, symbol names, search terms, domains, routes and Git refs. For
`context`, the recorder keeps the symbol, path or route selected by the
search. A free-text fallback or an invalid task has an empty target. The
question and response bodies are omitted from the history.

Response tokens count the returned text blocks with `o200k_base`. Elapsed
time measures tool handling before the statistics write. Shell commands,
direct file reads and the model's total token consumption are outside the
MCP server's view.

## Configuration

Put `.codegraph.toml` in the project root. Everything has a default, so the
file is optional — with no config at all, `codegraph build` indexes the current
directory with sensible exclusions.

```toml
[project]
root = "."
db_path = ".codegraph/graph.db"

[index]
include = ["backend/", "frontend/src/"]
languages = ["python", "typescript", "javascript"]
exclude = [
    "**/node_modules/**", "**/.venv/**", "**/venv/**",
    "**/__pycache__/**", "**/dist/**", "**/build/**",
    "**/*.min.js", "**/*.d.ts", "**/migrations/**",
    "**/alembic/versions/**", "**/.git/**",
]
max_file_size_kb = 512

[server]
max_results = 50
snippet_max_lines = 40
record_usage = true

# Optional: link frontend API calls to backend route handlers.
[bridge]
enabled = true
backend_framework = "fastapi"
frontend_api_dir = "frontend/src/api/"
```

In a Git working tree, both `init` and `build` inspect tracked files and
untracked files Git does not ignore. The `include`, `languages`, and `exclude`
filters still apply. Without Git, those filters apply to the filesystem walk.

To enable JavaScript manually, add `"javascript"` to
`[index].languages` to include `.js`, `.jsx`, `.mjs` and `.cjs`. The installer
includes the shared Tree-sitter grammar in the `typescript` extra. JavaScript
uses the TSX parser and ES module resolution. Dynamic CommonJS exports can
remain unresolved.

`frontend_api_dir` can also name a single file such as `frontend/src/api.ts`.
FastAPI route indexing also works without a frontend. For TypeScript and JavaScript, Codegraph
detects simple `fetch` wrappers and follows resolved imports, path and
options arguments, request objects and some React bindings. These include
`useCallback`, a single local context provider, callback parameters, refs,
returned methods and destructured JSX props. Inferred calls carry the
`[heuristic]` label. Ambiguous prefixes or multiple providers can prevent a link.

To override the detected prefix or describe custom wrappers explicitly,
configure the bridge as follows.

```toml
[bridge]
enabled = true
backend_framework = "fastapi"
frontend_api_dir = "frontend/src/api.ts"
frontend_base_path = "/api/v1"

[bridge.frontend_wrappers]
http = "path-options"          # http(path, { method: ... }), GET by default
read = "get"                   # read(path, ...) always issues GET
"command.send" = "request-object" # command.send({ path, method, ... })
```

With a single-file client, configured wrappers are also searched in the
client's parent directory and its descendants. Wrapper keys match the
callee as written. A wrapper edge requires a statically identifiable path
and method. `frontend_base_path` is prepended to paths found through wrappers.

For Linux deployment, `init` enables the `deployment` language group when it
finds Shell scripts, systemd units, Compose manifests, or Dockerfiles. For an
existing config, add `"deployment"` to `[index].languages` and include the
deployment files in `[index].include`. Use `get_file_outline` for systemd
directives and `get_neighbors` for activation, dependencies, and entry points.
The deployment index reads source files on disk. A uniquely named Python
script at an installed path is shown as a heuristic source link.

To extend FastAPI traces to a Unix RPC agent, describe the transport and
dispatcher in the project config:

```toml
[bridge.unix_rpc]
socket_path = "/run/example/api.sock"
client = "backend/protocol.py::native_call"
handler_factory = "backend/app.py::create_app.endpoint"
dispatcher = "agent/management.py::Controller.read"
operation_parameter = "method"
skip_when_true = "gated"
```

The first positional argument of the configured factory must identify the
operation. The bridge follows literal equality branches in the configured
dispatcher that return a single `self.method(…)` target. It can link to the
declared socket unit when the socket path is indexed. The RPC edges describe
the configured transport and inferred downstream code.

For a queued Unix RPC implementation, identify the admission, worker and
journal functions as well:

```toml
[bridge.unix_rpc.async_operations]
submitter = "agent/management.py::Controller.submit"
worker = "agent/socket.py::execute_jobs"
executor = "agent/management.py::Controller.execute"
enqueue = "agent/journal.py::Journal.admit"
claim = "agent/journal.py::Journal.work"
finish = "agent/journal.py::Journal.finish"
receipt = "agent/journal.py::Journal.operation"
poll_operation = "operations.get"
```

CodeGraph checks the indexed call sites between the configured functions
and looks for a literal operation branch in the worker's executor.
Use `trace_operation("dns.replace")` over MCP or
`codegraph trace-operation dns.replace` on the command line.

The index also records literal SQLite reads and writes, statically identifiable
Python file accesses, and environment key names. It follows file path
arguments through up to two layers of simple wrappers. Test edges record
calls from indexed test code, literal HTTP requests, and identifiable job
helpers. Each added edge carries the source location, the reason for the
link, and an enclosing branch condition where available.

## Viewing the graph

`codegraph view` opens an interactive HTML snapshot of the existing index.
The project overview aggregates resolved relationships by top-level
directory. Open a directory or search for a symbol, route or operation to
explore the underlying graph. Follow arrowheads for direction, use the
distance and relationship filters to narrow the view, and select an arrow
to see its evidence. Dashed arrows denote heuristic relationships.
Repeated edges with the same endpoints, direction, type and confidence
share one arrow. The inspector lists each source location separately.

Drag the canvas to pan, scroll or pinch to zoom, and use **Fit** to recenter.
On a desktop, drag a node to adjust its placement or double-click to focus
its neighborhood. Use **Connections** for the same view as a keyboard-
accessible list. The URL fragment keeps the view, focus and filters when
you open the same snapshot again.

```bash
codegraph view
codegraph view dns.replace
codegraph view --output graph.html --no-open
```

The default HTML file is written beside the index database. It works offline
in a browser. Re-run the command to refresh the snapshot after a build.

## Connecting an agent

The server speaks MCP over stdio, so any MCP client can run it. Every path
`codegraph init` writes is absolute — the shared executable when available, and the
config it just generated — because an agent launches the server with the
system PATH and knows nothing about the virtualenv codegraph lives in. A bare
`codegraph` there is not found, and the server dies before it can say why.

**Claude Code** (CLI, desktop app, IDE extensions) reads `.mcp.json` from the
project root. `codegraph init --claude` writes two files, and the second
matters as much as the first:

`.mcp.json` — the server:

```json
{
  "mcpServers": {
    "codegraph": {
      "type": "stdio",
      "command": "C:/Users/me/AppData/Local/Codegraph/venv/Scripts/codegraph.exe",
      "args": ["serve", "--config", "C:/project/.codegraph.toml"]
    }
  }
}
```

`.claude/settings.local.json` — permission to load it:

```json
{ "enabledMcpjsonServers": ["codegraph"] }
```

A server declared in `.mcp.json` stays dormant until you approve it, and an
unanswered approval prompt is indistinguishable from a working setup: no tools,
no error, the agent quietly reads files instead. `enabledMcpjsonServers` is
that approval written down. `"enableAllProjectMcpServers": true` is the blunter
form, and `init` leaves it alone if you already have it.

Servers are read at startup, so restart the agent after `init`. To see what it
picked up: `/mcp` in a session, or `claude mcp list` outside one. With the CLI
you can register by hand instead — note that everything stays absolute:

```bash
claude mcp add -s local codegraph -- /full/path/to/codegraph serve --config /full/path/to/.codegraph.toml
```

**Claude Desktop** — the chat app, a different client from Claude Code — has
its own config at `%APPDATA%\Claude\claude_desktop_config.json` on Windows
(`~/Library/Application Support/Claude/` on macOS), which the app opens from
Settings → Developer → Edit Config. `init` does not write this one:

```json
{
  "mcpServers": {
    "codegraph": {
      "command": "C:/Users/me/AppData/Local/Codegraph/venv/Scripts/codegraph.exe",
      "args": ["serve", "--config", "C:/project/.codegraph.toml"]
    }
  }
}
```

**Codex** gets a project-local `.codex/config.toml` from `codegraph init
--codex`:

```toml
[mcp_servers.codegraph]
enabled = true
command = 'C:\Users\me\AppData\Local\Codegraph\venv\Scripts\codegraph.exe'
args = [
    'serve',
    '--config',
    'C:\project\.codegraph.toml',
]
cwd = 'C:\project'
startup_timeout_sec = 30
```

`cwd` is pinned too, because Codex launches the server with no project
context at all. Generated Codex settings pre-approve read tools. Index updates
remain subject to client approval. The same block works in the
global `~/.codex/config.toml` if you would rather keep it there — give each
project a distinct table name (`[mcp_servers.codegraph_shop]`) since that file
is shared.

None of the generated client files can be shared: each names an executable on
one machine, and `.claude/settings.local.json` records one person's decision.
`init` ignores these files, `.codegraph.toml` and `.codegraph/` by default. A teammate runs
`codegraph init` themselves — it takes two seconds and gets their paths
right.

Rebuild the graph after substantial edits — it is a snapshot, not a live view.
A build records a fingerprint of codegraph's own sources, so upgrading or
editing the tool makes the next `codegraph build` rebuild from scratch on its
own; you never have to remember `--full`.
A `post-commit` and `post-merge` git hook running `codegraph build` keeps it
current for a couple of seconds per commit:

```bash
printf '#!/bin/sh\ncodegraph build >/dev/null 2>&1 || true\n' > .git/hooks/post-commit
chmod +x .git/hooks/post-commit
```

## Telling the agent the graph exists

A connected client already gets the server's own instructions and every tool's
"reach for me when..." docstring, so in principle nothing else is needed. What a
repo file adds is the part codegraph can measure and you should not have to
maintain by hand:

```bash
codegraph instructions                     # print the block
codegraph instructions --write AGENTS.md   # insert it between markers
```

The generated table counts the full text and outline of up to three of the
largest indexed files with the bundled `o200k_base` tokenizer. Session usage
also includes tool descriptions, repeated inputs, cached inputs and follow-up reads.

`--write` without a filename picks the `AGENTS.md` or `CLAUDE.md` already in the
project. It never creates one — an agent file is someone's own writing — and a
second run replaces the block between `<!-- codegraph:start -->` and
`<!-- codegraph:end -->` instead of appending a second copy, so refreshing the
numbers after a big change is one command. Claude Code reads `CLAUDE.md` and not
`AGENTS.md`; if you write to `AGENTS.md` and no `CLAUDE.md` imports it with
`@AGENTS.md`, the command tells you the block will not be loaded.

Keep it short around the block: an agent file is read at the start of every
session, and everything in it competes for the same context as the work.

## MCP tools

| Tool | Use it when |
| --- | --- |
| `context(task, max_tokens=1200)` | start with a symbol, a file, a route such as `GET /api/tasks/{id}`, or a question about its callers |
| `get_project_overview()` | starting a task in an unfamiliar repo |
| `get_domain_slice(domain)` | you need every layer touching one entity, in one call |
| `search_symbol(query, type=None)` | you know roughly what something is called |
| `get_definition(name)` | you need one declaration's signature, doc and source |
| `get_callers(name)` | before changing a signature or deleting code |
| `get_callees(name)` | to see what a function does without reading it |
| `get_file_outline(path)` | instead of reading a whole file |
| `get_directory_outline(path)` | which file you want, before opening one |
| `get_change_impact(base=None)` | what you are editing and what it breaks |
| `get_imports(path)` | to map module boundaries and blast radius |
| `get_neighbors(name, depth=1)` | to get context around an unfamiliar symbol |
| `trace_field(name, max_tokens=1200)` | find where an ORM attribute or database column is used across layers |
| `trace_endpoint(path_or_name)` | to follow one HTTP route end to end |
| `trace_operation(name)` | follow a queued RPC operation and its receipt |
| `get_index_status()` | check freshness and parse problems without changing the graph |
| `update_index()` | explicitly rebuild the local index after source edits |

Query tools open SQLite read-only. `update_index` writes the graph.
Reconnect after changing project settings. `context` limits the returned text to the
specified number of `o200k_base` tokens, including a final ellipsis when lines
are omitted. The MCP envelope and the client's tokenizer can affect actual usage.
Quote an identifier in backticks to give it priority over other words in a
question. For ambiguous names use `path/to/file.py::Class.method`. Callers
point at call sites and callees at definitions. `get_definition` checks the
file's normalized content hash before returning coordinates or source. Other
graph relationships describe the last build.

`get_change_impact` reads the git working tree when it can — changed files, the
declarations inside the changed line ranges, and the callers of those. Git is
not a requirement: without a repository, without the binary, or where it cannot
be run, it compares the working tree against the hashes the graph already
stores and says which source it used. A missing git is a different answer, not
an error.

## What it extracts

**Python** (`ast`): modules, classes, functions and methods with full
annotated signatures, module-level `UPPER_CASE` constants, docstrings;
`calls`, `imports`, `inherits` and `decorates` edges.

**TypeScript / TSX and JavaScript / JSX** (`tree-sitter`): functions (declarations, named arrow
functions and function expressions), classes and methods, interfaces, type
aliases, enums, module-level constants, JSDoc; `export`-awareness; functions
returning JSX are typed `component`. Same edge kinds, plus `implements`.

**PHP** (`tree-sitter`, mixed HTML/PHP grammar so templates parse): functions,
classes, methods, interfaces, traits, enums, `const` and `define()` constants,
docblocks; visibility drives the export flag; `require`/`include` and `use`
become imports. A block-bodied closure passed as an argument gets a node named
after the call receiving it (`add_action(wp_head)`) — WordPress themes keep
most of their logic there, and without a node the block would be invisible and
every call inside it credited to a file thousands of lines long.

For WordPress code using global PHP functions, the resolver links a bare call
to a unique project-wide top-level declaration and treats an undeclared bare
function as external. These rules assume a global function name. In PHP code
using namespaces or function aliases, verify the target at the call site.

**Resolution** distinguishes a direct `self.method()` from `self.db.method()`.
For Python parameters with a simple class annotation, it can identify the
method of that class, including a class imported under an alias. These targets
are marked heuristic because subclasses can override a method at runtime.
A call to a Python parameter can point to its statically identifiable default
function. That edge is heuristic because callers can pass another callable.
A qualified receiver alone cannot establish an exact same-file match.
The installer includes optional Jedi analysis. For deeper Python inference, set
`python_semantics = true` under `[index]` in the target project. A build then
asks Jedi about unresolved or heuristic member calls with indexed candidate
names. It accepts a single matching method declaration in the index. These
inferred targets retain the heuristic label. The default build skips this
additional analysis. Set `python_interpreter` under `[index]` to select the
project interpreter explicitly. Otherwise Codegraph checks `.venv` and `venv`.

The resolver also tracks simple constructor bindings, typed receivers and
inherited methods. A TypeScript interface can point to a single explicit
implementation with heuristic confidence. JSX rendering and callback passing
have distinct edges. Literal React Router paths include nested prefixes.
Imported `lazyX` wrappers around a single literal dynamic import can point
to a default export with heuristic confidence. React Query callbacks passed
as `queryFn` or `mutationFn` are recorded separately from calls.
Simple fetch wrappers can link UI requests to FastAPI routes. SQLAlchemy
model and column references provide evidence for reads and writes where
static analysis identifies the model. Check inferred links at their source.

Resolution checks a local declaration for a bare name, explicit imports, a
project-globally unique name (heuristic), otherwise unresolved with the raw
target name kept. Re-export chains are followed to the real declaration, so
`from app.models import Task` lands on `app/models/task.py`, not on
`app/models/__init__.py` — and the same for TypeScript barrels
(`export * from './x'`). Depth is capped and cycles are guarded.

Three rules keep the graph honest rather than merely full:

- Calls to language builtins (`len`, `isinstance`, `parseInt`, `Date`, …) are
  dropped rather than stored as unresolved noise — they were a third of all
  call edges on real code and tell an agent nothing. A project that declares
  its own `len` keeps those edges, since the resolver checks project-wide names
  first.
- A name imported from a module outside the indexed tree (`useState` from
  `react`, `Depends` from `fastapi`) is recorded with `confidence = 'external'`.
  `codegraph stats --quality` distinguishes recognized Python standard-library
  and `node:` calls from other external calls. It also reports linked JSX
  references, React Router paths and ORM columns with field evidence.
- The unique-name heuristic never crosses the Python/TypeScript boundary. A
  Python `db.add(...)` resolving to a TypeScript `add()` is worse than no edge
  at all, because nothing downstream can tell it is wrong.

### A grammar defect worth knowing about

`tree-sitter-typescript` does not apply TypeScript's automatic semicolon
insertion inside object types, so this valid code fails to parse — and
everything after it in the file is lost:

```ts
type Dashboard = {
  total_hours: number
  in_progress: number   // read as `number in ...`
}
```

Any member name starting with `in` triggers it, and `in_progress` is a very
common status name. Since 0.23.2 is the latest published grammar, codegraph
repairs it: on a failed parse it inserts a semicolon next to the error and
retries, keeping the result only while the parse actually improves. Semicolons
add no lines, so reported line numbers still match the file on disk. Genuinely
broken files still report an error and are not silently "fixed".

**The bridge** (optional) reconstructs links no language expresses. Pick the
pack with `[bridge] backend_framework`.

*wordpress* (`indexer/wordpress.py`) reads the theme's string-based wiring:
`add_action`/`add_filter` become `hook` nodes with a `handles` edge to the
callback — a named function or the closure written inline; `wp_ajax_*` is an
HTTP endpoint hiding in a hook name and becomes an `endpoint`;
`get_template_part('template-parts/hero')` becomes a `renders` edge to the file
it pulls in; `register_rest_route` becomes an endpoint too.

*fastapi* (`indexer/bridge.py`) reads FastAPI route
decorators into `endpoint` nodes — folding in `APIRouter(prefix=…)` and
`include_router(…, prefix=…)`. It also reads `add_api_route` calls, including
registrations in loops over literal route tables and simple handler factories.
It matches frontend request paths against the resulting endpoints. Both sides
are normalised (`/tasks/{task_id}` and `/tasks/${id}` both
become `/tasks/:param`), so a page can be traced to the handler it hits.
Disable it with `enabled = false` and the whole pass is skipped.

## Cross-platform notes

Developed on Windows, intended to be identical on Linux:

- every path in the database is relative to `project.root` and uses `/`;
- files are read as UTF-8 explicitly, with newlines normalised, so a CRLF file
  and an LF file with the same content hash identically and report the same
  line numbers your editor shows;
- import resolution compares paths case-insensitively as a fallback, but the
  database keeps the original case.

## Notes on the schema

Two deliberate departures from the obvious design, both load-bearing:

- `edges.dst_id` is `ON DELETE SET NULL`, not `CASCADE`. With `CASCADE`,
  re-indexing file B would delete edges pointing into B from an unchanged file
  A, and A is never re-parsed — the graph would rot a little on every
  incremental build. The resolver can identify incoming links to replaced
  nodes by their retained `resolved` flag and cleared target ID.
- There is an `imports` table alongside the `imports` *edges*. Edges cannot
  carry the module/symbol/alias/relative-level structure the resolver needs to
  follow re-export chains, and that structure has to survive builds in which
  the importing file is skipped.

The schema version lives in `PRAGMA user_version`. A normal build upgrades
versions 1–3 to version 4 and refreshes their parsed evidence.

## Measuring incremental builds

Run the offline benchmark from a Codegraph development environment.

```bash
python benchmarks/index_eval.py /path/to/project --language python
python benchmarks/index_eval.py /path/to/project --language tsx --file frontend/src/App.tsx
```

The benchmark uses a temporary database and simulates a source edit in
memory. By default it selects the first indexed file of the requested
language longer than 2,000 characters. `--file` accepts a project-relative
path. Each of the three edits is checked against a clean rebuild, including
duplicate links, source coordinates, confidence, evidence and diagnostics.
The JSON output includes median times and the number of links checked.
Use `--repeats` to change the sample count. Keep the project unchanged
during the run and use static indexing with Jedi disabled.

## Measuring agent tasks

`benchmarks/agent_eval.py` uses a private JSON manifest of projects and questions.
Each project specifies a Git root, a pinned revision, source pathspecs in
`include`, an optional `framework`, and `cases` with an ID, question and required
answer fragments. Keep the manifest and results outside your source snapshots.

```bash
python benchmarks/agent_eval.py cases.json results --prepare-only
python benchmarks/retrieval_eval.py cases.json results --max-tokens 1200
```

Preparation copies committed Python, TypeScript, JavaScript and PHP source
into a dedicated directory and builds a local index. Set `frontend_api_dir`
and `frontend_base_path` on the project when needed. For the offline
diagnostic add an `anchor` and an `intent` (`callers` or `search`) per case.
One lookup per tool compares ripgrep with Codegraph. Add `--cbm PATH` to
both commands for a third comparison with Codebase Memory MCP.

Optional `forbidden` fragments flag known false matches. Labelled precision
counts required hits divided by all required and forbidden hits, when
negative labels and hits exist. It says nothing about unlabelled text.
An optional `language` groups cases for reporting. Inspect the returned
evidence before drawing conclusions about accuracy.

Replacing `--prepare-only` with `--model MODEL` starts fresh read-only Codex
sessions using the specified model and account. Source fragments read by the
agent are sent to its provider. The JSONL includes answers, fragment checks,
token usage, commands after the first graph call, call counts and elapsed
seconds. Total tokens sum input and output and include cached input once.
Completed trials are skipped on restart.

## Development

```bash
python -m venv .venv
.venv/bin/pip install -e ".[dev]"
pytest
ruff check src tests
```
