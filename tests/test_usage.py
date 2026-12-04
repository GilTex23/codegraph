"""Usage is observed at the MCP boundary, including on independent stdio sessions."""

import asyncio
import json
import sqlite3
import sys
from contextlib import closing

from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client

from codegraph.cli import main
from codegraph.indexer import build
from codegraph.tokens import token_count
from codegraph.usage import usage_path, usage_report


async def call_tools(project, client, calls):
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "codegraph.cli", "serve", "--config", str(project)]
    )
    info = types.Implementation(name=client, version="1")
    async with (
        stdio_client(params) as (reader, writer),
        ClientSession(reader, writer, client_info=info) as session,
    ):
        await session.initialize()
        await session.list_tools()  # Discovery is not a tool invocation.
        return [await session.call_tool(name, args) for name, args in calls]


def test_usage_across_clients_and_full_build(config, summary, capsys):
    async def query():
        return await asyncio.gather(
            call_tools(
                config.root,
                "client-a",
                [
                    ("get_definition", {"name": "TaskService"}),
                    ("context", {"task": "Locate TaskService for private task"}),
                    ("context", {"task": "a private free-form request", "max_tokens": 0}),
                ],
            ),
            call_tools(config.root, "client-b", [("search_symbol", {"query": "TaskService"})]),
        )

    first, second = asyncio.run(query())
    assert first[2].is_error
    expected_tokens = sum(token_count(r.content[0].text) for r in first + second)
    build(config, full=True)
    assert main(["usage", "--config", str(config.root), "--limit", "2", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert "private" not in str(report)
    assert report["recording_enabled"]
    assert (report["calls"], report["errors"], report["sessions"]) == (4, 1, 2)
    assert report["response_tokens"] == expected_tokens
    assert len(report["recent"]) == 2
    assert report["targets"] == [{"target": "TaskService", "calls": 3}]
    assert [(r["client"], r["calls"]) for r in report["clients"]] == [
        ("client-a", 3),
        ("client-b", 1),
    ]
    assert sum(r["calls"] for r in report["tools"]) == 4

    path = usage_path(config)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE calls SET at=0 WHERE client='client-a'")
    assert usage_report(path, days=1, limit=10)["calls"] == 1


def test_disabled_collection_and_unwritable_history(config, summary, capsys):
    path = usage_path(config)
    toml = config.source
    source = toml.read_text(encoding="utf-8")
    toml.write_text(source.replace("[server]", "[server]\nrecord_usage = false"), encoding="utf-8")
    calls = [("get_project_overview", {})]
    assert not asyncio.run(call_tools(config.root, "a", calls))[0].is_error
    assert main(["usage", "--config", str(config.root)]) == 0
    output = capsys.readouterr().out
    assert "Recording disabled" in output and "0 MCP calls" in output
    assert not path.exists()

    toml.write_text(source, encoding="utf-8")
    path.mkdir()  # A directory here makes the sidecar unwritable even on Windows.
    assert not asyncio.run(call_tools(config.root, "b", calls))[0].is_error
