"""Conservative SQLAlchemy declaration and query links from Python syntax."""

from __future__ import annotations

import ast
from collections import defaultdict
from dataclasses import dataclass
from pathlib import PurePosixPath

from ..db import Database
from .evidence import Evidence, PythonEvidence, call_name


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
    models = {}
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
                    if not alias:
                        alias = next(
                            (
                                _declared_name(k.value)
                                for k in stmt.value.keywords
                                if k.arg == "name"
                            ),
                            None,
                        )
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
                    db,
                    file_id,
                    table_id,
                    "orm_column",
                    path,
                    f"{table}.{column}",
                    line,
                    f"{cls.name}.{name}",
                )
            models[owner] = Model(table, table_id, columns)
    return models


def _resource(db, file, parent, kind, path, name, line, signature=None):
    node = db.conn.execute(
        "INSERT INTO nodes(file_id,parent_id,type,name,qualified_name,"
        "line_start,line_end,signature) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (file, parent, kind, name, f"{path}::{kind}.{name}", line, line, signature),
    ).lastrowid
    Evidence(file, line, "SQLAlchemy mapping").edge(db, parent, node, "defines", name)
    return node


def _bindings(python):
    """Resolve classes and functions by source module, including relative re-exports."""
    names = defaultdict(dict)
    imports = []
    by_path = {r["path"]: key for key, r in python.files.items()}
    for file, tree in python.trees.items():
        path = python.files[file]["path"]
        for stmt in tree.body:
            if isinstance(stmt, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                names[file][stmt.name] = python.unique(f"{path}::{stmt.name}")
            if isinstance(stmt, ast.Import):
                for imp in stmt.names:
                    if imp.name == "sqlalchemy":
                        names[file][imp.asname or imp.name] = "sqlalchemy"
            if not isinstance(stmt, ast.ImportFrom):
                continue
            module = stmt.module or ""
            if stmt.level:
                base = PurePosixPath(path).parents
                if stmt.level > len(base):
                    continue
                target = (base[stmt.level - 1] / module.replace(".", "/")).as_posix()
                other = by_path.get(target + ".py") or by_path.get(target + "/__init__.py")
            else:
                candidates = python.modules.get(module, ())
                other = candidates[0] if len(candidates) == 1 else None
            for imp in stmt.names:
                key = imp.asname or imp.name
                if other is not None:
                    imports.append((file, key, other, imp.name))
                elif module == "pydantic" and imp.name == "BaseModel":
                    names[file][key] = "BaseModel"
                elif module.split(".")[0] == "sqlalchemy":
                    names[file][key] = imp.name
    for _ in range(6):
        changed = False
        for file, key, other, symbol in imports:
            if key not in names[file] and symbol in names[other]:
                names[file][key] = names[other][symbol]
                changed = True
        if not changed:
            break
    return names


def _type_names(node):
    if isinstance(node, ast.Name):
        yield node.id
    elif isinstance(node, ast.Constant) and isinstance(node.value, str):
        yield node.value
    elif isinstance(node, ast.Subscript):
        yield from _type_names(node.slice)
    elif isinstance(node, ast.Tuple):
        for part in node.elts:
            yield from _type_names(part)
    elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        yield from _type_names(node.left)
        yield from _type_names(node.right)


def _schemas(python, names):
    """Return Pydantic classes and the declarations of inherited fields."""
    classes = {}
    for file, tree in python.trees.items():
        for cls in tree.body:
            if not isinstance(cls, ast.ClassDef) or not cls.bases:
                continue
            owner = names[file].get(cls.name)
            if not isinstance(owner, int):
                continue
            bases = [names[file].get(b.id) for b in cls.bases if isinstance(b, ast.Name)]
            fields = {
                s.target.id: (file, s.lineno)
                for s in cls.body
                if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name)
            }
            classes[owner] = bases, fields
    schemas = {}
    for _ in range(8):
        changed = False
        for owner, (bases, fields) in classes.items():
            if owner in schemas or not any(b == "BaseModel" or b in schemas for b in bases):
                continue
            inherited = {}
            for base in reversed(bases):
                inherited.update(schemas.get(base, {}))
            schemas[owner] = {**inherited, **fields}
            changed = True
        if not changed:
            break
    return schemas


def _unwrap(node):
    return node.value if isinstance(node, ast.Await) else node


def _chain(node):
    """Visit a fluent expression from the outermost call to its source."""
    node = _unwrap(node)
    while isinstance(node, ast.Call):
        yield node
        if not isinstance(node.func, ast.Attribute):
            return
        node = _unwrap(node.func.value)


def _operation(call, scope):
    if isinstance(call.func, ast.Name):
        return scope.get(call.func.id)
    if (
        isinstance(call.func, ast.Attribute)
        and isinstance(call.func.value, ast.Name)
        and (
            call.func.value.id in {"db", "session"}
            or scope.get(call.func.value.id) in {"sqlalchemy", "session_instance"}
        )
    ):
        return call.func.attr
    return None


def _query_model(node, scope, models):
    for call in _chain(node):
        op = _operation(call, scope)
        if op in ("select", "query", "update", "delete", "insert") and len(call.args) == 1:
            arg = call.args[0]
            if isinstance(arg, ast.Name):
                return models.get(scope.get(arg.id)), op
    return None, None


def _instance(node, scope, models, returns, instances, results):
    node = _unwrap(node)
    if isinstance(node, ast.Name):
        return instances.get(node.id)
    if not isinstance(node, ast.Call):
        return None
    kind = _operation(node, scope)
    if isinstance(kind, int):
        return models.get(kind) or returns.get(kind)
    if kind == "get" and node.args and isinstance(node.args[0], ast.Name):
        return models.get(scope.get(node.args[0].id))
    if kind == "scalar" and node.args:
        return _query_model(node.args[0], scope, models)[0]
    if call_name(node) not in {
        "first",
        "one",
        "one_or_none",
        "scalar_one",
        "scalar_one_or_none",
        "scalar",
    }:
        return None
    scalar = call_name(node).startswith("scalar")
    for step in _chain(node):
        scalar = scalar or call_name(step) == "scalars"
        op = _operation(step, scope)
        if op in ("execute", "scalars") and step.args and scalar:
            return _query_model(step.args[0], scope, models)[0]
        if op == "query":
            return _query_model(step, scope, models)[0]
        if isinstance(step.func, ast.Attribute) and isinstance(step.func.value, ast.Name):
            result = results.get(step.func.value.id)
            if result and (scalar or result[1]):
                return result[0]
    return None


def _return_model(annotation, scope, models):
    # A collection or an arbitrary union does not identify a single instance.
    if (
        isinstance(annotation, ast.Subscript)
        and isinstance(annotation.value, ast.Name)
        and annotation.value.id == "Optional"
    ):
        annotation = annotation.slice
    if isinstance(annotation, ast.BinOp) and isinstance(annotation.op, ast.BitOr):
        if isinstance(annotation.right, ast.Constant) and annotation.right.value is None:
            annotation = annotation.left
        else:
            return None
    if isinstance(annotation, (ast.Name, ast.Constant)):
        return models.get(scope.get(next(_type_names(annotation), None)))
    return None


def _response(db, owner, fn, file, scope, schemas, python):
    annotation = fn.returns
    for deco in fn.decorator_list:
        if isinstance(deco, ast.Call):
            for kw in deco.keywords:
                if kw.arg == "response_model":
                    annotation = kw.value
    for name in sorted(set(_type_names(annotation))):
        schema = scope.get(name)
        if schema in schemas:
            Evidence(file, annotation.lineno, "Pydantic response type").edge(
                db, owner, schema, "response_schema", python.symbols[schema]["name"]
            )


def index_orm(db: Database, python: PythonEvidence):
    models = _models(db, python)
    if not models:
        return
    names = _bindings(python)
    schemas = _schemas(python, names)
    returns = {
        owner: _return_model(fn.returns, names[python.symbols[owner]["file_id"]], models)
        for owner, fn in python.functions.items()
    }
    for owner, fn in python.functions.items():
        file = python.symbols[owner]["file_id"]
        scope = names[file].copy()
        _response(db, owner, fn, file, scope, schemas, python)
        if not any(key in models or returns.get(key) for key in scope.values()):
            continue
        instances = {}
        results = {}
        for arg in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs):
            model = _return_model(arg.annotation, names[file], models)
            if model:
                instances[arg.arg] = model
            scope.pop(arg.arg, None)
            if isinstance(arg.annotation, ast.Name) and names[file].get(arg.annotation.id) in (
                "Session",
                "AsyncSession",
            ):
                scope[arg.arg] = "session_instance"
        filters = set()
        write_keys = set()
        for node, condition in python.facts(owner):
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    if not isinstance(target, ast.Name):
                        continue
                    value = _unwrap(node.value)
                    model = _instance(value, scope, models, returns, instances, results)
                    instances.pop(target.id, None)
                    results.pop(target.id, None)
                    scope.pop(target.id, None)
                    if condition:
                        continue
                    if model:
                        instances[target.id] = model
                    elif isinstance(value, ast.Call) and value.args:
                        op = _operation(value, scope)
                        if op in ("execute", "scalars"):
                            result = _query_model(value.args[0], scope, models)[0]
                            if result:
                                results[target.id] = (result, op == "scalars")
                continue
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                if node in write_keys or isinstance(node.ctx, ast.Del):
                    continue
                model = instances.get(node.value.id)
                if not model and isinstance(node.ctx, ast.Load):
                    model = models.get(scope.get(node.value.id))
                if model and node.attr in model.columns:
                    action = "writes" if isinstance(node.ctx, ast.Store) else "reads"
                    reason = "SQLAlchemy filter" if node in filters else "ORM field access"
                    Evidence(file, node.lineno, reason, condition, "heuristic").edge(
                        db, owner, model.columns[node.attr], action, f"{model.name}.{node.attr}"
                    )
                continue
            if not isinstance(node, ast.Call):
                continue
            method = call_name(node)
            if method in {"where", "filter", "having"} or (
                method == "append"
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in ("filters", "conditions")
            ):
                filters.update(
                    n for arg in node.args for n in ast.walk(arg) if isinstance(n, ast.Attribute)
                )
            op = _operation(node, scope)
            if op in schemas:
                for kw in node.keywords:
                    attr = kw.value
                    if (
                        kw.arg not in schemas[op]
                        or not isinstance(attr, ast.Attribute)
                        or not isinstance(attr.value, ast.Name)
                    ):
                        continue
                    model = instances.get(attr.value.id)
                    if model and attr.attr in model.columns:
                        Evidence(
                            file,
                            kw.lineno,
                            f"{python.symbols[op]['name']}.{kw.arg}",
                            condition,
                            "heuristic",
                        ).edge(db, op, model.columns[attr.attr], "serializes", kw.arg)
                continue
            model = models.get(op)
            if model:
                _keywords(db, owner, file, node, condition, model, "writes", "constructor")
            if method in ("values", "filter_by", "update") and isinstance(node.func, ast.Attribute):
                model, base = _query_model(node.func.value, scope, models)
                if model and (
                    method == "filter_by"
                    or base in ("update", "insert")
                    or (base == "query" and method == "update")
                ):
                    action = "reads" if method == "filter_by" else "writes"
                    _keywords(db, owner, file, node, condition, model, action, method)
                    if action == "writes" and node.args and isinstance(node.args[0], ast.Dict):
                        for key in node.args[0].keys:
                            if (
                                isinstance(key, ast.Attribute)
                                and isinstance(key.value, ast.Name)
                                and models.get(scope.get(key.value.id)) is model
                                and key.attr in model.columns
                            ):
                                write_keys.add(key)
                                Evidence(
                                    file, key.lineno, f"SQLAlchemy {method}", condition, "heuristic"
                                ).edge(
                                    db,
                                    owner,
                                    model.columns[key.attr],
                                    "writes",
                                    f"{model.name}.{key.attr}",
                                )
            if not node.args or not isinstance(node.args[0], ast.Name):
                continue
            arg = node.args[0].id
            if op not in {"select", "get", "query", "add", "insert", "update", "delete"}:
                continue
            if op == "add" or (op == "delete" and isinstance(node.func, ast.Attribute)):
                model = instances.get(arg)
            else:
                model = models.get(scope.get(arg))
            if model:
                action = "reads" if op in {"select", "get", "query"} else "writes"
                Evidence(file, node.lineno, f"SQLAlchemy {op}", condition, "heuristic").edge(
                    db, owner, model.table, action, model.name
                )


def _keywords(db, owner, file, node, condition, model, action, method):
    fields = [(k.arg, k.lineno) for k in node.keywords]
    if node.args and isinstance(node.args[0], ast.Dict):
        for key in node.args[0].keys:
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                fields.append((key.value, key.lineno))
    for field, line in fields:
        if field in model.columns:
            Evidence(file, line, f"SQLAlchemy {method}", condition, "heuristic").edge(
                db, owner, model.columns[field], action, f"{model.name}.{field}"
            )
