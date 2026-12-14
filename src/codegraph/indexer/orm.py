"""Conservative SQLAlchemy declaration and query links from Python syntax."""

from __future__ import annotations

import ast
from collections import defaultdict
from dataclasses import dataclass

from ..db import Database
from .evidence import Evidence, PythonEvidence, call_name, guarded


@dataclass
class Model:
    name: str
    table: int
    columns: dict[str, int]


def _declared_name(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _models(db, python):
    models = defaultdict(list)
    for file_id, tree in python.trees.items():
        path = python.files[file_id]["path"]
        for cls in tree.body:
            if not isinstance(cls, ast.ClassDef):
                continue
            owner = python.unique(f"{path}::{cls.name}")
            if owner is None:
                continue
            fields = {}
            table = None
            for stmt in cls.body:
                if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
                    target = stmt.targets[0]
                elif isinstance(stmt, ast.AnnAssign):
                    target = stmt.target
                else:
                    continue
                if not isinstance(target, ast.Name):
                    continue
                if target.id == "__tablename__":
                    table = _declared_name(stmt.value)
                    continue
                if isinstance(stmt.value, ast.Call) and call_name(stmt.value) in (
                    "Column",
                    "mapped_column",
                ):
                    alias = _declared_name(stmt.value.args[0]) if stmt.value.args else None
                    fields[target.id] = (alias or target.id, stmt.lineno)
                elif (
                    isinstance(stmt, ast.AnnAssign)
                    and isinstance(stmt.annotation, ast.Subscript)
                    and ast.unparse(stmt.annotation.value).split(".")[-1] == "Mapped"
                    and stmt.value is None
                ):
                    fields[target.id] = (target.id, stmt.lineno)
            if not table or not fields:
                continue
            table_id = _resource(db, file_id, owner, "orm_table", path, table, cls.lineno)
            columns = {}
            for name, (column, line) in fields.items():
                columns[name] = _resource(
                    db, file_id, table_id, "orm_column", path, f"{table}.{column}", line
                )
            models[cls.name].append(Model(table, table_id, columns))
    return {name: items[0] for name, items in models.items() if len(items) == 1}


def _resource(db, file, parent, kind, path, name, line):
    node = db.conn.execute(
        "INSERT INTO nodes(file_id,parent_id,type,name,qualified_name,line_start,line_end) "
        "VALUES (?,?,?,?,?,?,?)",
        (file, parent, kind, name, f"{path}::{kind}.{name}", line, line),
    ).lastrowid
    Evidence(file, line, "SQLAlchemy mapping").edge(db, parent, node, "defines", name)
    return node


def index_orm(db: Database, python: PythonEvidence):
    models = _models(db, python)
    if not models:
        return
    for owner, fn in python.functions.items():
        file = python.symbols[owner]["file_id"]
        imports = python.trees[file].body
        symbols = {
            c.name: models[c.name]
            for c in imports
            if isinstance(c, ast.ClassDef) and c.name in models
        }
        operations = {}
        for stmt in imports:
            if isinstance(stmt, ast.ImportFrom):
                for imp in stmt.names:
                    key = imp.asname or imp.name
                    if imp.name in models:
                        symbols[key] = models[imp.name]
                    if (stmt.module or "").split(".")[0] == "sqlalchemy":
                        operations[key] = imp.name
        if not symbols:
            continue
        instances = {}
        for arg in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs):
            if isinstance(arg.annotation, ast.Name) and arg.annotation.id in symbols:
                instances[arg.arg] = symbols[arg.annotation.id]
            symbols.pop(arg.arg, None)
        for node, condition in guarded(fn.body):
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    if isinstance(target, ast.Name):
                        instances.pop(target.id, None)
                        if (
                            not condition
                            and isinstance(node.value, ast.Call)
                            and isinstance(node.value.func, ast.Name)
                            and node.value.func.id in symbols
                        ):
                            instances[target.id] = symbols[node.value.func.id]
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                model = instances.get(node.value.id) or symbols.get(node.value.id)
                if model and node.attr in model.columns:
                    action = "writes" if isinstance(node.ctx, ast.Store) else "reads"
                    Evidence(file, node.lineno, "ORM field access", condition, "heuristic").edge(
                        db, owner, model.columns[node.attr], action, f"{model.name}.{node.attr}"
                    )
            if not isinstance(node, ast.Call) or not node.args:
                continue
            arg = node.args[0]
            if not isinstance(arg, ast.Name):
                continue
            if isinstance(node.func, ast.Name):
                verb = operations.get(node.func.id)
                if verb not in {"select", "insert", "update", "delete"}:
                    continue
                model = symbols.get(arg.id)
            elif (
                isinstance(node.func, ast.Attribute)
                and node.func.attr in {"add", "delete", "get", "query"}
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in {"db", "session"}
            ):
                verb = node.func.attr
                model = (instances if verb in ("add", "delete") else symbols).get(arg.id)
            else:
                continue
            if model:
                action = "reads" if verb in ("select", "get", "query") else "writes"
                Evidence(file, node.lineno, f"SQLAlchemy {verb}", condition, "heuristic").edge(
                    db, owner, model.table, action, model.name
                )
