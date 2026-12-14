"""Time local builds and verify every simulated edit against a clean graph."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from unittest.mock import patch

from codegraph.config import load_config
from codegraph.db import Database
from codegraph.indexer import build
from codegraph.indexer.walker import hash_text, walk

# Compare multisets so duplicate references at a single line remain visible.
_QUERIES = {
    "files": "SELECT path,language,content_hash FROM files",
    "nodes": """SELECT f.path,n.qualified_name,n.name,n.type,n.signature,n.line_start,n.line_end,
        n.is_exported,n.is_async,n.docstring,p.qualified_name,p.line_start FROM nodes n
        JOIN files f ON f.id=n.file_id LEFT JOIN nodes p ON p.id=n.parent_id""",
    "imports": """SELECT f.path,i.module,i.symbol,i.alias,i.line,i.level,i.is_relative,i.is_reexport
        FROM imports i JOIN files f ON f.id=i.file_id""",
    "edges": """SELECT sf.path,s.qualified_name,s.line_start,e.line,e.type,e.dst_name,e.dst_full,
        tf.path,t.qualified_name,t.line_start,e.confidence,e.resolved,e.evidence,ef.path,
        e.condition,e.receiver_type,e.binding_target FROM edges e
        JOIN nodes s ON s.id=e.src_id JOIN files sf ON sf.id=s.file_id
        LEFT JOIN nodes t ON e.dst_id=t.id LEFT JOIN files tf ON tf.id=t.file_id
        LEFT JOIN files ef ON ef.id=e.evidence_file_id""",
}


def snapshot(config):
    with Database.open_readonly(config.db_path) as db:
        return {
            kind: Counter(tuple(row) for row in db.conn.execute(query))
            for kind, query in _QUERIES.items()
        }


def measure(project: Path, language: str, repeats: int, path: str | None):
    config = load_config(cwd=project)
    if config.index.python_semantics:
        raise ValueError("This benchmark requires static indexing with python_semantics disabled")
    target = path

    def simulate(**kwargs):
        nonlocal target
        files, skipped = walk(**kwargs)
        for file in files:
            if file.language != language or (
                file.path != target if target else len(file.content) <= 2000
            ):
                continue
            target = file.path
            suffix = (
                f"print(len([{revision}]))" if language == "python" else f"console.log({revision})"
            )
            file.content += f"\n{suffix}\n"
            file.content_hash = hash_text(file.content)
            file.size_bytes = len(file.content.encode("utf-8"))
            return files, skipped
        raise ValueError(
            f"No suitable indexed {language} file. Specify --file for a small project."
        )

    with TemporaryDirectory() as work:
        config.project.db_path = Path(work) / "profile.db"
        cold = build(config)
        warm = [build(config) for _ in range(repeats)]
        if not all(item.cached for item in warm):
            raise RuntimeError("The project changed during the unchanged builds")
        edits = []
        with patch("codegraph.indexer.walk", simulate):
            for revision in range(repeats):
                edited = build(config)
                if edited.parsed != 1 or edited.removed:
                    raise RuntimeError("Expected one edited source")
                observed = snapshot(config)
                clean = build(config, full=True)
                reference = snapshot(config)
                mismatch = [kind for kind in observed if observed[kind] != reference[kind]]
                for key in ("bridge", "parse_errors", "problems", "dropped_builtin_edges"):
                    if getattr(edited, key) != getattr(clean, key):
                        mismatch.append(key)
                if mismatch:
                    raise RuntimeError(
                        f"Edit {revision + 1} differs from a full build in {mismatch}"
                    )
                edits.append(edited)
        return {
            "file": target,
            "project_files": cold.files,
            "cold_s": cold.duration_seconds,
            "unchanged_median_s": median(item.duration_seconds for item in warm),
            "edit_median_s": median(item.duration_seconds for item in edits),
            "edit_phase_median_s": {
                phase: median(item.timings[phase] for item in edits) for phase in edits[0].timings
            },
            "full_static_edges": cold.checked_edges,
            "checked_static_edges": [item.checked_edges for item in edits],
            "selective_edits": sum(item.selective for item in edits),
            "verified_edits": len(edits),
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=Path)
    parser.add_argument(
        "--language", choices=("python", "typescript", "tsx", "javascript", "jsx"), default="python"
    )
    parser.add_argument("--file", help="Indexed path relative to the project root, using /")
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    if args.repeats < 1 or not args.project.is_dir():
        parser.error("Provide a project directory and a positive repeat count")
    result = measure(args.project, args.language, args.repeats, args.file)
    print(json.dumps(result, indent=2, ensure_ascii=False))
