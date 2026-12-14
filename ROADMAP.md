# Codegraph roadmap

Agreed on 2026-12-13. The numbered sections describe the agreed scope and acceptance criteria.
The [README](README.md) describes the commands available today.

The goal is one installation per user and one independent graph per project.
The user runs `install.ps1` once on Windows or `install.sh` on Linux and macOS,
then `codegraph init` in each project. Agents can use MCP and run project
commands without switching Python environments.

The graph should lead an agent from a question to the relevant code with
enough evidence to verify each step. A wrong target can misdirect an entire
change. Correctness takes priority over increasing the number of resolved edges.

## Priorities and delivery order

The stage numbers give the recommended order within and across priorities.
The last two stages depend on measurements or demonstrated project needs.

| Stage | Priority | Outcome | Depends on |
| ---: | --- | --- | --- |
| 1 | P0 · Critical | Isolated installation, project setup and migration | Existing CLI and MCP registration |
| 2 | P0 · Critical | Reliable call targets and repeatable builds | Full-build reference fixtures |
| 3 | P1 · Very high | Fast unchanged builds and shared parsing | Stage 2 equivalence checks |
| 4 | P1 · Very high | Index quality, freshness and MCP update controls | Stages 1–3 |
| 5 | P1 · Very high | Python and TypeScript type and scope analysis | Stages 2 and 4 |
| 6 | P2 · High | React components, hooks and callbacks | Stage 5 |
| 7 | P2 · High | HTTP client discovery and route matching | Stages 4 and 5 |
| 8 | P2 · High | Better evidence in `context` and specialized tools | Stages 5–7 |
| 9 | P2 · High | SQLAlchemy models, fields and data access | Stages 5 and 7 |
| 10 | P2 · High | Usage reports and end-to-end evaluation | Stages 4 and 8–9 |
| 11 | Conditional | Recompute only affected dependencies | Stages 2–4 and measured bottlenecks |
| 12 | On demand | Additional language and framework support | Representative projects and fixtures |

Record a baseline before changing each subsystem. Stage 10 expands the
evaluation tools. Regression tests and timing checks belong with each change.

## Implementation checkpoint · 2026-12-13

| Stages | Working now | Remaining verification or development |
| --- | --- | --- |
| 1 | Isolated installer, extras, initial build, `doctor` and path migration. Two independent projects exercised over stdio on Windows. | Verify persistent PATH updates in a disposable Windows profile and run the shell scripts on Linux and macOS. Test projects used `-NoPath`. |
| 2–4 | Regression fixtures for the eight failures below, reusable source snapshots and Python ASTs, fast unchanged builds, quality reports and explicit MCP updates. | Broaden equivalence fixtures, distinguish standard library from other external calls and measure per-language precision. Jedi builds still run analysis each time. |
| 5–7 | Common typed receivers, JSX, callbacks, React context, multiple FastAPI mounts and HTTP wrapper forwarding. | Interface dispatch, complex hooks, router paths and dynamic state still need more evidence. |
| 8–10 | Compact explanation queries, exact route priority, initial ORM fields and access links, versioned usage details and evaluation metrics. | Complete cross-layer traces, evaluate ranking and run controlled agent comparisons. |
| 11 | Selective resolution for edits that preserve bindings, with separate frontend and backend reuse. | Broader invalidation after declaration changes and automatic refresh remain deferred. |
| 12 | On demand. | Expand language coverage with representative fixtures. |

The following runs used temporary graphs before the React forwarding changes. The unchanged column is the
median of three builds. For the edit, one Python file received a comment
in memory. A separate clean build measured Python allocations with
`tracemalloc`. Native parser and SQLite allocations can lie outside this total.

| Snapshot | Files | Clean | Unchanged | Single edit | Peak Python allocations |
| --- | ---: | ---: | ---: | ---: | ---: |
| Codegraph | 54 | 0.944 s | 0.071 s | 0.527 s | 26.1 MiB |
| Kvazar Legacy | 135 | 3.607 s | 0.126 s | 1.922 s | 56.9 MiB |
| Production Scheduler | 246 | 4.630 s | 0.192 s | 2.543 s | 66.8 MiB |

After one edit, enrichment alone took 0.879 s on Kvazar and 1.147 s on
the scheduler. Profile these passes before narrowing invalidation.
## React and HTTP checkpoint · 2026-12-14

Kvazar has five `RuntimeActions` render sites. Following typed generic
calls, named callbacks, JSX props and hook return values increased automatic
request linkage from 4 requests to 36 across 32 distinct routes. Adding the
three manual wrapper settings yielded the same links. With automatic wrapper
analysis disabled, the three explicit settings linked 28 requests to 26 routes.
All 28 also appeared in the automatic result. The scheduler linked
194 discovered requests to 193 of 202 routes. For both projects, the
calling path and line, HTTP method, route and handler agreed across clean
and repeated builds. Agreement checks consistency. It cannot prove that
every request in the application was discovered or routed correctly.

Symbol indexing, wrapper discovery, call analysis and test references reuse
the same Tree-sitter tree and repaired source buffer within a build. The cache
limits retained input buffers to 4 MiB. Native tree memory is additional.


## Incremental indexing checkpoint · 2026-12-14

Stage 11 now uses a conservative fast path. For each changed file the
indexer compares the declarations, imports, re-exports and base classes
with their previous snapshot. When these match, it resolves the edited
files and the incoming links whose targets were replaced. Other symbol
links remain intact. The resolver falls back to a project-wide pass for
structural changes, changed settings or tools, uncertain parses, optional
Jedi analysis, WordPress and batches of more than 128 files.

For TypeScript-only edits the backend routes, operations and data links
survive. The indexer refreshes frontend calls, polling clients and tests.
For Python-only edits, it rematches client requests against newly extracted
routes and reruns the backend passes. Data, ORM, operation and test analysis
share one traversal of each Python function during a build.

With three consecutive simulated Python edits, the median build time fell
from 1.909 s to 0.805 s on Kvazar and from 2.318 s to 1.210 s on the
scheduler. The edits added a module-level call without changing declarations.

A separate [offline benchmark](benchmarks/index_eval.py) checked each edit
against a fresh full build, including duplicate edges, source locations,
confidence, evidence, imports, diagnostics and bridge totals. All 12 comparisons
matched. The table shows medians of three trials per scenario. Counts cover
the static resolver only. These timings depend on the machine and edit.

| Project | Edited file | Edit time | Static edges checked / full |
| --- | --- | ---: | ---: |
| Kvazar Legacy | `agent/kvazar_agent/__main__.py` | 0.855 s | 311 / 16,181 |
| Kvazar Legacy | `frontend/src/access.tsx` | 0.404 s | 115 / 16,181 |
| Production Scheduler | `backend/app/api/analytics.py` | 0.998 s | 309 / 24,521 |
| Production Scheduler | `frontend/src/App.tsx` | 0.320 s | 127 / 24,521 |

The next performance question is whether backend data analysis can reuse
facts across Python edits without losing cross-file evidence. Query-time
refresh remains an open decision.

## Field tracing and evaluation checkpoint · 2026-12-14

- **Stages 4–6.** Quality reports distinguish recognized Python and `node:`
  standard-library calls and count linked fields and UI paths. Nested
  declarations stay within their enclosing scopes. TypeScript dispatch
  through a single explicit interface implementation is heuristic.
  React Router literal paths, imported lazy wrappers and named React Query
  callbacks have fixtures, including shadowing and dynamic alternatives.
- **Stages 8–9.** `trace-field`, the MCP tool `trace_field` and `context`
  accept an ORM attribute or its SQL column name. Analysis follows typed
  helpers, scalar queries, common async session operations and assignments.
  Results separate filters, writes, reads, explicit Pydantic mappings and
  declared response types. Routes, client functions, React components and
  related test sites carry source locations. Inferred paths require source
  verification. Unresolved edges and global name guesses are excluded.
- **Stage 10.** Usage reports include flags and measured counts across
  calls. Both benchmarks accept labelled negative fragments. Offline
  retrieval supports a local ripgrep comparison without a model or a third
  indexing tool. Live model trials remain separate.
- **Stages 11–12.** JavaScript and JSX share frontend analysis with
  TypeScript, including ES imports, HTTP, test references and selective
  updates. Existing explicit language lists need `"javascript"` to opt in.
  Python and TSX edits on both projects still matched all 12 full rebuilds.

The scheduler's 246-file graph had 484 of 551 mapped columns with access
or serialization evidence, 21 linked React Router paths and 194 of 194
detected HTTP requests linked to 193 distinct routes. The bounded trace
for `ProductionOrder.status` found 7 write sites, 2 filters, 18 reads,
2 explicit schema mappings, 28 possible API routes, 10 UI components
and 9 test references. These counts describe static evidence. They do
not measure database transactions, runtime coverage or assertion quality.

A single offline lookup per task used a 1,200-token cap on Git snapshots
`d244dab` (Kvazar frontend) and `f4d77d4` (scheduler backend and frontend).
The baseline used a literal anchor with two surrounding lines. The graph
received the question and anchor. The table shows matching required
fragments and returned tokens. No labelled negative occurred.

| Task | Codegraph hits | Tokens | ripgrep hits | Tokens |
| --- | ---: | ---: | ---: | ---: |
| Five JSX render sites for `RuntimeActions` | 5/5 | 97 | 5/5 | 1,042 |
| Four backend functions, client and page for `ProductionOrder.status` | 6/6 | 900 | 0/6 | 306 |
| File containing `approve_production_order` | 1/1 | 450 | 1/1 | 1,200 |

This small sample tests retrieval only. Broader labelled cases, controlled
agent sessions and verification of total session costs remain open. Other
open items include platform-specific installer tests, dynamic state and
ORM patterns, and the decision about automatic index refresh. Expand
PHP, WordPress and state-library coverage when concrete projects justify it.

## Project upgrade checkpoint · 2026-12-14

`codegraph upgrade` now previews changes with `--dry-run` and applies
versioned settings migrations, existing client path repairs, missing Codex
read-tool approvals, Git ignore rules and the index refresh. Only previously
generated instruction blocks are refreshed. Local package environments and
Git tracking decisions remain under user control. The first migration was
tested twice on temporary copies of both projects' settings with a sample
source file. The original projects received read-only previews.

## 1. Keep project dependencies intact

### Installation and updates

- Check for a compatible Python (currently 3.11+) and create a dedicated
  environment for Codegraph. Keep installation independent of the active
  project environment, including when a project virtualenv is active.
  Support installation without requiring `uv`.
- The default installation includes all supported capabilities and works
  after the source checkout is removed. For development, `install.ps1 -Editable`
  links the isolated installation to the checkout. Source changes take effect
  on the next CLI invocation or MCP restart. Rerun the installer in the same
  mode to refresh dependencies.
- On Windows, use `%LOCALAPPDATA%\Codegraph\` with `venv\`, a launcher at
  `bin\codegraph.cmd` and an installation record in `installation.json`.
  Add only `bin\` to the user PATH, preserving other entries and avoiding
  duplicates. Update the invoking PowerShell session when the script runs
  in that session. Explain when other terminals or IDEs need a restart.
  No administrator privileges or manual PATH edits should be required.
- Provide equivalent per-user setup on Linux and macOS. Pair the installers
  with `uninstall.ps1` and `uninstall.sh`. Remove only files and PATH entries
  owned by the installation. Preserve project data and the source checkout.
- Verify the installed command and report shadowing by older installations.
  Never add the tool environment's Python or pip to the user's PATH.

### Packaging and Python analysis

Keep a small Python indexing, SQLite and CLI core. Make optional imports
lazy and explain how to install a missing capability when requested.

| Extra | Capability |
| --- | --- |
| `mcp` | MCP server and its SDK dependencies |
| `typescript` | TypeScript, TSX and React parsing |
| `php` | PHP and WordPress support |
| `deployment` | YAML and deployment analysis |
| `semantic` | Existing optional Jedi analysis |
| `all` | Full installation used by the installer |

Keep static indexing usable without project dependencies. For optional Jedi
analysis, support `[index].python_interpreter` and discovery of project
`.venv` or `venv` directories. An explicit setting takes precedence.
The selected interpreter is for project analysis only. Codegraph and MCP
continue running in their own environment.

**Acceptance.** Test installation, repeat installation, updates and removal
with a project virtualenv active. Its package versions, dependency files,
`python` and `pip` must stay unchanged. Verify that one installation serves
two independent projects, including a project without a Python environment.

### Connect projects and diagnose existing installations

Before stage 1, `init` detected the layout, wrote configuration and registered clients.
It left the first build to the user. Refreshing registrations with
`init --force` can also replace a customized `.codegraph.toml`.

| Command | Behavior |
| --- | --- |
| `codegraph init` | Configure the project, register clients, build the first graph and verify setup. |
| `codegraph init --no-build` | Configure without indexing. Preserve the existing client and gitignore options. |
| `codegraph doctor` | Diagnose the installation and current project without modifying either. |
| `codegraph upgrade` | Apply project settings migrations, refresh existing clients and indexing, and update managed instructions. |
| `codegraph migrate` | Refresh MCP registrations independently of index configuration and move existing projects to the shared executable. |

- Keep `.codegraph.toml`, the SQLite graph and usage history local to each
  project. Preserve custom settings and unrelated client entries. Keep
  insertion of agent instructions explicit via `codegraph instructions`.
- Register Codex and Claude with the absolute path to the shared executable
  and the correct project configuration. Set the working directory where
  supported. Explain when an existing MCP session needs to reconnect.
- Check the executable, project root, configuration paths, available
  dependencies, registered tools, graph compatibility and freshness.
  Detect paths pointing at another checkout even if both directories exist.
- Detect old local installations that take precedence over the shared CLI.
  Report conflicts and show how to invoke the shared tool explicitly.
  Migration preserves usage history and never removes or downgrades project
  packages automatically.
- Use one version source for package metadata, CLI, MCP, diagnostics and
  new usage records.

**Acceptance.** Move a configured project while keeping the old path valid.
Verify that diagnostics identify the mismatch, migration corrects both
clients and a second migration leaves the configuration unchanged.
Check that each client queries and records usage in the intended project.

**Existing projects.** The legacy gateway's MCP settings pointed at a sibling
checkout. The scheduler environment had an incompatible FastAPI and Starlette
combination and other differences from its pinned requirements. Track
registration repair and environment recovery separately. Reconcile the
scheduler against its own requirements and supported Python version.

## 2. Make graph results reliable and repeatable

**Invariant.** For the same source tree, configuration and analyzer versions,
an incremental build must produce the same graph as a clean full build.
Compare nodes and edges by stable identities, including targets, kinds,
locations, confidence, evidence and diagnostics. Ignore database row IDs,
timestamps and build durations. Preserve duplicate call sites in comparisons.

Turn the following observed failures into regression fixtures. Check a full
build, a repeat with no changes and an incremental build after an edit.
Include additions, deletions, renames and configuration changes.

| Failure | Required behavior |
| --- | --- |
| SQLite calls such as `db.execute()` appeared under `Controller.execute` | Require evidence about the receiver for member calls. A unique method name alone cannot establish the target. |
| Five `Journal.meta` calls lost their targets on the second build | Exclude tables, endpoints and other incompatible node kinds from callable candidates. Keep derived nodes from a previous build out of name resolution. |
| Disabling the HTTP bridge left endpoint nodes behind | Remove obsolete derived nodes and edges when disabling or switching a framework. |
| A router mounted under `/v1` and `/v2` exposed one prefix | Keep all valid mount paths, with cycle protection and duplicate handling. |
| Two TS projects shared `@/` and an import crossed project boundaries | Resolve aliases in the importing file's applicable `tsconfig`. Cover overlapping aliases and ambiguous matches. |
| A TS callback parameter resolved to a global function of the same name | Respect lexical shadowing. Leave an unknown callback target unresolved. |
| Adding a project-defined `filter` failed to restore a previously discarded call | Retain or recover the original call evidence when builtin classification changes. |
| An unchanged broken file disappeared from the next build's error report | Persist diagnostics per file until the file is fixed, removed or excluded. |

### Explain why a target was selected

Keep the existing resolution and confidence fields compatible. Record the
reason for a match separately, using the existing evidence and source
coordinates where possible. Distinguish explicit imports, local declarations,
class members, constructor assignments, type annotations, return types,
framework bindings and unique-name guesses. Distinguish ambiguous candidates,
known external symbols and genuinely unknown targets.

**Acceptance.** Verify the graph invariant and the public caller, callee and
impact results on each fixture. Include negative assertions for misleading
matches. A database call must never consume a result slot for an unrelated
controller method.

## 3. Speed up unchanged builds and reuse syntax trees

The baseline build skipped initial parsing for unchanged files. It still
resolved edges across the project and repeated bridge and enrichment work.
Several passes read and parsed the same Python files independently.

Local baseline on 2026-12-13 using temporary databases and the existing
project configurations. Each row represents one clean build and the median
of three subsequent builds without edits. These are comparison points for
similar runs on the same machine.

| Project | Files | Clean build | Unchanged build |
| --- | ---: | ---: | ---: |
| Codegraph | 49 | 0.90 s | 0.58 s |
| Kvazar Legacy | 135 | 4.75 s | 2.61 s |
| Production Scheduler | 246 | 4.67 s | 2.84 s |

1. Skip resolution, bridge and enrichment work when the last build completed
   successfully and all relevant inputs are unchanged. Check file membership
   and content hashes, effective index and bridge settings, alias configs,
   schema, analyzer versions and relevant semantic analysis inputs.
   Preserve diagnostics and honor explicit full rebuilds.
2. Share a consistent source snapshot and parsed trees across symbol,
   route, RPC, data and test analysis within a build. Measure peak memory
   and release trees when no remaining pass needs them.
3. Measure discovery, hashing, parsing, resolution, bridges, enrichment,
   database work and total time for clean, unchanged and single-edit builds.

**Acceptance.** Verify that an unchanged build skips the expensive phases,
an interrupted build is retried and all stage 2 comparisons pass. Evaluate
100–300 ms as an initial target for unchanged projects of the measured size.
Report actual timings and memory use before adopting a performance budget.

## 4. Diagnose index quality and expose freshness to agents

- Extend `codegraph doctor` with actionable warnings for stale or incomplete
  indexes, parse errors, skipped files, missing imports, ambiguous aliases
  and absent frontend links when client code is present.
- Add `codegraph stats --quality`. Break down files, symbols and calls by
  language, internal confirmed and inferred links, ambiguous and unresolved
  calls, known standard library and third-party calls, routes, handlers,
  frontend matches and JSX references as support becomes available.
- Report the number of detected requests separately from distinct routes
  reached. Measure precision and missed links against fixtures with known
  answers. A matched request alone does not establish a correct target.
- Add MCP `get_index_status()` for read-only freshness checks and
  `update_index()` for incremental builds. Treat updates as writes with
  separate approval handling in generated client settings.

**Acceptance.** A user can tell which files or relationships need attention
and why. Verify that a status query leaves the graph untouched, a source or
config edit makes it stale and a successful update restores freshness.

## 5. Improve Python and TypeScript type analysis

- Track lexical scope, aliases, assignments, reassignment, constructors,
  parameter annotations, return types, fields and inherited methods.
  Follow imports and re-exports within the applicable project boundaries.
- For Python, handle qualified annotations such as `sqlite3.Connection`,
  attributes assigned in `__init__`, `with ... as` bindings and FastAPI
  `Depends` providers. Keep Jedi optional for deeper inference.
- For TypeScript, track interfaces, implementations, typed receivers,
  function parameters and callback bindings. Preserve uncertainty across
  dynamic dispatch, ambiguous unions and conflicting assignments.

**Acceptance.** Resolve calls on constructed and typed services to the
appropriate candidates. Verify that shadowing, reassignment and unrelated
library objects cannot create false confirmed links. Compare precision
and coverage with stage 4 fixtures, with and without optional inference.

## 6. Connect React components, hooks and callbacks

1. Index JSX uses of local, imported, aliased and re-exported components.
   Distinguish rendering, hook use, prop passing and callback passing.
2. Trace custom hooks, React Router routes, context providers and consumers,
   lazy components and statically identifiable dynamic imports.
3. Include these relationships in caller, neighbor and impact queries.
   Keep callback passing distinct from evidence of actual invocation.
4. Evaluate React Query on projects that use it. Add Zustand and Redux
   support when representative usage justifies the framework-specific work.

**Acceptance.** Reproduce the five missing `RuntimeActions` JSX sites across
three files. Trace a page through a custom hook to an API client and show
the component receiving a callback without inventing a call.

## 7. Discover HTTP clients and connect frontend to backend

- Detect simple wrappers around `fetch` and existing supported HTTP client
  patterns, including literal base prefixes, path arguments, method options
  and request objects. Follow usages through imports and aliases.
- Preserve explicit `frontend_api_dir`, `frontend_base_path` and
  `frontend_wrappers` settings. Give them precedence over inferred values.
  Suggest uncertain mappings through `init` or `doctor` for review.
- Match normalized parameters and methods across all valid FastAPI mounts.
  Prefer exact matches and expose uncertainty for suffix or dynamic matches.

**Acceptance.** Use fixtures for `http(path, options)`, `read(path)` and
`command.send({ path, method })`. Compare automatic discovery with manual
configuration. On the measured Kvazar snapshot, explicit wrappers linked
24 requests to 22 distinct routes where the original configuration found
none. The scheduler matched 194 discovered requests across a backend with
202 endpoints. Verify method and handler identity on known examples.

## 8. Improve graph evidence and context selection

Keep `context` as the main entry point and retain specialized tools for
precise requests. Keep retrieval local and deterministic, with no LLM
calls or embeddings. Align MCP guidance and generated agent instructions
with the available tools, including operation tracing where applicable.
Rank confirmed evidence first in `context`, `get_callers`, `get_callees`,
`get_neighbors` and `get_change_impact`. Explain inferred targets concisely
and limit weak candidates so they cannot crowd out stronger results.
Expose cross-layer evidence in `trace_endpoint` and `trace_operation`.

| Observed case | Expected behavior |
| --- | --- |
| `reconcile` returned a single location | Keep location lookups short. For explanation requests, include the signature, relationship counts, selected callers and callees, and useful follow-up calls. |
| `activation` selected a test fixture | Rank by intent, file role and symbol type. Surface relevant alternatives when ambiguous and retain explicit fixture lookups. |
| `RuntimeActions` had five JSX uses and no recorded callers | Index JSX component usage across local and imported references and expose it in relationship and impact queries. |
| `/` matched unrelated endpoints | Prefer exact paths before fragment matches, respect HTTP methods and handle multiple verbs on the same path. |

Use the following initial budgets for tuning. Respect the caller's
`max_tokens` limit and keep truncation visible.

| Intent | Target response tokens |
| --- | ---: |
| Locate a declaration | 20–80 |
| Understand a symbol | 100–300 |
| Inspect dependencies | 200–500 |
| Trace an HTTP route | 200–700 |
| Trace a complex operation | Up to 1,200 by default |

**Acceptance.** Cover these cases with reproducible fixtures, including
English and Russian questions, explicit paths and ambiguous names.
Distinguish confirmed and heuristic relationships in compact responses.

## 9. Trace SQLAlchemy data access

Build on existing SQLite and file access analysis. Map SQLAlchemy models
to tables and fields to columns where statically known. Trace reads,
filters and writes through queries, ORM mutations and session operations,
including async usage. Require evidence for the affected model or instance.
An isolated `commit()` cannot establish which table changed.

Connect data access to services, Pydantic schemas, HTTP handlers, TypeScript
clients, React consumers and relevant tests. Extend stage 8 responses with
these relationships, including source locations and confidence.

**Acceptance.** For a production order status change, show which code reads,
filters or writes the field, which API and UI paths use it, and which tests
reference the affected behavior. Verify each supported link and expose gaps
where static analysis cannot prove the connection.

## 10. Measure usefulness and cost

`usage` currently records external MCP calls. One `context` request may
use several graph queries. A successful request can return no matches.
Keep the external call count stable and report internal selection separately.

- Extend text and JSON reports with the selected lookup type, match and
  relationship counts, declaration-only responses, ambiguity, empty results,
  truncation, stale indexes and repeated targets within a session.
- Include median and p95 latency, response tokens and the serving Codegraph
  version. Preserve older history and mark unavailable fields as unknown.
- Keep collection local and optional. Continue omitting full questions,
  response bodies and source code from usage history.
- Extend [retrieval evaluation](benchmarks/retrieval_eval.py) and
  [agent evaluation](benchmarks/agent_eval.py) to compare answer accuracy,
  relevant evidence, follow-up reads, latency and total session tokens
  against a text-search baseline. MCP usage alone cannot measure shell
  activity or total session savings.

**Acceptance.** A file outline reached through `context` counts as one MCP
call with an outline selection. A direct outline request counts as one
separate call. Evaluate improvements by task accuracy and token cost.
There is no target distribution of tool calls.

## 11. Recompute affected dependencies when measurements justify it

Profile single-file edits after stage 3. If whole-project resolution remains
a significant cost, track reverse dependencies and invalidate affected
callers, imports, exports, framework bindings, data relationships and tests.
Account for newly introduced names, ambiguous matches, deleted files,
configuration changes and renames. Fall back to a complete pass when the
affected set cannot be determined reliably.

**Acceptance.** Compare edit sequences against clean builds after every
step. Require stage 2 equivalence and a measurable improvement on
representative projects before enabling selective recomputation by default.

Evaluate automatic incremental refresh before queries only after measuring
latency and freshness on representative projects. Keep explicit index
updates available. Automatic refresh remains an open decision.

## 12. Expand language and framework coverage on demand

Prioritize ordinary `.js` and `.jsx` discovery and parsing alongside TS
and TSX. Extend PHP, WordPress and other framework integrations as concrete
projects require. Each addition needs representative positive and negative
fixtures, import resolution and a check for cross-language false matches.

## Architecture to retain

Keep Git-aware discovery with a filesystem fallback, normalized UTF-8 source
hashes, Python AST, Tree-sitter, SQLite with FTS5, and separate parsing,
resolution and framework passes. Keep indexing and retrieval local and
deterministic. The current plan requires no graph database migration,
embeddings, LLM, mandatory language server, background daemon or rewrite
in another language. Revisit parallel indexing after profiling the optimized
pipeline.
