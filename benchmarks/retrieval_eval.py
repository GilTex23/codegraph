"""Offline, one-query diagnostic on the same snapshots as agent_eval."""

import argparse
import json
import re
import statistics
import subprocess
import time
from pathlib import Path

from agent_eval import MODES, cbm_env, score
from puretiktoken import get_encoding

from codegraph.config import load_config
from codegraph.server.tools import GraphTools
from codegraph.tokens import fit_lines, token_count


def rg_evidence(root, anchor):
    result = subprocess.run(
        [
            "rg",
            "--color=never",
            "--sort=path",
            "--path-separator=/",
            "-inF",
            "-C",
            "2",
            "--max-columns",
            "350",
            "--",
            anchor,
            ".",
        ],
        cwd=root,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode not in (0, 1):
        raise RuntimeError(result.stderr)
    return result.stdout.rstrip() or "No matches"


def cbm_evidence(binary, directory, project, anchor, callers):
    if callers:
        pattern = json.dumps(anchor)
        query = (
            f"MATCH (a)-[:CALLS]->(b) WHERE b.name = {pattern} "
            "RETURN a.name,a.file_path,b.file_path LIMIT 50"
        )
        tool, args = "query_graph", {"query": query}
    else:
        tool, args = "search_graph", {"name_pattern": "(?i)" + re.escape(anchor), "limit": 30}
    result = subprocess.run(
        [binary, "cli", tool],
        input=json.dumps(dict(args, project=project)),
        cwd=directory / "source",
        env=cbm_env(directory),
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    data = json.loads(result.stdout)
    if "error" in data:
        raise RuntimeError(data["error"])
    return result.stdout.strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("snapshots", type=Path)
    parser.add_argument("--cbm", type=Path)
    parser.add_argument("--max-tokens", type=int, default=1200)
    args = parser.parse_args()
    projects = json.loads(args.manifest.read_text(encoding="utf-8"))
    if args.max_tokens < 1:
        parser.error("--max-tokens must be positive")
    modes = MODES if args.cbm else MODES[:2]
    results = []
    for name, spec in projects.items():
        directory = args.snapshots.resolve() / name
        snapshot = json.loads((directory / "snapshot.json").read_text(encoding="utf-8"))
        project = snapshot.get("cbm_project")
        if args.cbm and not project:
            parser.error("prepare the snapshot with --cbm before comparing that index")
        graph = GraphTools(load_config(directory / "graph.toml"))
        try:
            for case in spec["cases"]:
                anchor = case["anchor"]
                for mode in modes:
                    start = time.perf_counter()
                    if mode == "rg":
                        raw = rg_evidence(directory / "source", anchor)
                    elif mode == "cbm":
                        raw = cbm_evidence(
                            args.cbm.resolve(),
                            directory,
                            project,
                            anchor,
                            case["intent"] == "callers",
                        )
                    else:
                        raw = graph.context(case["question"] + f" (`{anchor}`)", args.max_tokens)
                    # CLI JSON is a single line. Keep a token prefix so partial rows
                    # still contribute evidence, following a terminal output cap.
                    encoding = get_encoding("o200k_base")
                    ids = encoding.encode_ordinary(raw)
                    evidence = raw
                    if len(ids) > args.max_tokens:
                        evidence = encoding.decode(ids[: args.max_tokens - 1]) + "…"
                    evidence = fit_lines(evidence, args.max_tokens)

                    results.append(
                        dict(
                            project=name,
                            case=case["id"],
                            mode=mode,
                            **score(case, evidence),
                            language=case.get("language"),
                            truncated=evidence != raw
                            or evidence.endswith("…")
                            or "... truncated" in evidence,
                            tokens=token_count(evidence),
                            evidence=evidence,
                            seconds=round(time.perf_counter() - start, 3),
                        )
                    )
        finally:
            graph.close()
    path = args.snapshots / "retrieval.json"
    path.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    for mode in modes:
        rows = [r for r in results if r["mode"] == mode]
        for language in sorted({r["language"] for r in rows if r["language"]}):
            group = [r for r in rows if r["language"] == language]
            precision = [
                r["labelled_precision"] for r in group if r["labelled_precision"] is not None
            ]
            print(
                mode,
                language,
                "cases",
                len(group),
                "mean labelled precision",
                round(statistics.mean(precision), 3) if precision else "n/a",
                "mean recall",
                round(statistics.mean(r["evidence_recall"] for r in group), 3),
            )
        print(
            mode,
            "complete",
            sum(r["passed"] for r in rows),
            "/",
            len(rows),
            "mean evidence recall",
            round(statistics.mean(r["evidence_recall"] for r in rows), 3),
            "median seconds",
            statistics.median(r["seconds"] for r in rows),
            "median payload tokens",
            statistics.median(r["tokens"] for r in rows),
        )


if __name__ == "__main__":
    main()
