"""Python parser built on the stdlib ``ast`` module.

Extracts modules, classes, functions/methods, module-level constants, and the
``calls`` / ``imports`` / ``inherits`` / ``decorates`` edges between them.  A
file that does not parse yields just its module node plus an error entry --
never an exception.
"""

from __future__ import annotations

import ast
import symtable
from contextlib import suppress

from ..models import NodeBuilder, ParseResult, clip_docstring
from .snapshot import python_tree

MAX_VALUE_PREVIEW = 80


def parse_python(rel_path: str, source: str) -> ParseResult:
    """Parse one Python file into nodes, edges and import records."""
    builder = NodeBuilder()
    builder.result.language = "python"

    module_name = rel_path.rsplit("/", 1)[-1].removesuffix(".py").removesuffix(".pyi")
    line_count = source.count("\n") + 1

    try:
        tree = python_tree(source, filename=rel_path)
    except (SyntaxError, ValueError) as exc:
        lineno = getattr(exc, "lineno", None) or 1
        builder.result.errors.append(f"{rel_path}:{lineno}: {exc}")
        builder.add_node(
            type="module",
            name=module_name,
            qualified_name=rel_path,
            line_start=1,
            line_end=line_count,
        )
        return builder.result

    module = builder.add_node(
        type="module",
        name=module_name,
        qualified_name=rel_path,
        line_start=1,
        line_end=line_count,
        docstring=clip_docstring(ast.get_docstring(tree)),
    )

    extractor = _Extractor(
        builder,
        rel_path,
        module.local_id,
        is_package_init=rel_path.endswith("__init__.py"),
    )
    # Some files parse into an AST even when their bindings are invalid.
    with suppress(SyntaxError, ValueError):
        extractor.scopes[module.local_id] = symtable.symtable(source, rel_path, "exec")
    extractor.run(tree)
    return builder.result


def _hint(expr):
    if isinstance(expr, ast.Name | ast.Attribute):
        return _dotted(expr)
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return expr.value if all(part.isidentifier() for part in expr.value.split(".")) else None
    if (
        isinstance(expr, ast.BinOp)
        and isinstance(expr.op, ast.BitOr)
        and isinstance(expr.right, ast.Constant)
        and expr.right.value is None
    ):
        return _hint(expr.left)
    if isinstance(expr, ast.Subscript) and _hint(expr.value) in {"Optional", "typing.Optional"}:
        return _hint(expr.slice)
    return None


def _bindings(body, initial=None, returns=None):
    """Conservative assignments in a single lexical scope."""
    types = dict(initial or {})
    returns = returns or {}
    blocked = set()

    def infer(value):
        if isinstance(value, ast.Call):
            name = _hint(value.func)
            if name in returns:
                return returns[name]
            if name == "sqlite3.connect":
                return "sqlite3.Connection"
            return name if name and name.split(".")[-1][:1].isupper() else None
        if isinstance(value, ast.Name):
            return types.get(value.id)
        if isinstance(value, ast.BoolOp) and isinstance(value.op, ast.Or):
            choices = {infer(item) for item in value.values}
            return choices.pop() if len(choices) == 1 else None
        return None

    for stmt in body:
        if isinstance(stmt, ast.With | ast.AsyncWith):
            for item in stmt.items:
                if isinstance(item.optional_vars, ast.Name):
                    key = item.optional_vars.id
                    value = infer(item.context_expr)
                    if value and key not in types and key not in blocked:
                        types[key] = value
                    else:
                        types.pop(key, None)
                        blocked.add(key)
        if isinstance(stmt, ast.Assign | ast.AnnAssign):
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            value = _hint(getattr(stmt, "annotation", None)) or infer(stmt.value)
            for target in targets:
                key = _hint(target)
                if key:
                    if key in types or key in blocked or not value:
                        types.pop(key, None)
                        blocked.add(key)
                    else:
                        types[key] = value
        # A conditional rebind or deletion makes a scope-wide inference unsafe.
        if not isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            for node in ast.walk(stmt):
                if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                    if isinstance(stmt, (ast.Assign, ast.AnnAssign)) and node in targets:
                        continue
                    if isinstance(stmt, (ast.With, ast.AsyncWith)) and any(
                        node is item.optional_vars for item in stmt.items
                    ):
                        continue
                    types.pop(node.id, None)
                    blocked.add(node.id)
    return types


def _params(stmt):
    return {
        arg.arg: name
        for arg in (*stmt.args.posonlyargs, *stmt.args.args, *stmt.args.kwonlyargs)
        if (name := _hint(arg.annotation))
    }


class _Extractor:
    """Recursive descent over the AST, tracking the enclosing declaration."""

    def __init__(
        self,
        builder: NodeBuilder,
        rel_path: str,
        module_local: int,
        *,
        is_package_init: bool,
    ) -> None:
        self.b = builder
        self.parameter_types: dict[int, dict[str, str]] = {}
        self.scopes: dict[int, symtable.SymbolTable] = {}
        self.callable_bindings: dict[int, dict[str, str]] = {}
        self.rel_path = rel_path
        self.module_local = module_local
        self.is_package_init = is_package_init
        self.exported: set[str] | None = None

    def run(self, tree: ast.Module) -> None:
        self.returns = {
            fn.name: result
            for fn in tree.body
            if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef)
            and (result := _hint(fn.returns))
        }
        self.parameter_types[self.module_local] = _bindings(tree.body, returns=self.returns)
        self.exported = _read_dunder_all(tree)
        self._body(tree.body, parent=None, owner=self.module_local, scope="", top_level=True)

    # ------------------------------------------------------------------ body

    def _body(
        self,
        body: list[ast.stmt],
        *,
        parent: int | None,
        owner: int,
        scope: str,
        top_level: bool = False,
        in_class: bool = False,
        collect_calls: bool = True,
    ) -> None:
        for stmt in body:
            if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef):
                self._function(stmt, parent=parent, scope=scope, in_class=in_class)
            elif isinstance(stmt, ast.ClassDef):
                self._class(stmt, parent=parent, scope=scope)
            elif isinstance(stmt, ast.Import | ast.ImportFrom):
                self._import(stmt)
            else:
                if top_level:
                    self._module_constant(stmt)
                # A whole statement is scanned once, at the outermost level that
                # owns it; the nested pass below only looks for declarations, so
                # calls inside if/try/with bodies are not counted twice.
                if collect_calls:
                    self._calls_in(stmt, owner)
                self._recurse_nested(
                    stmt,
                    parent=parent,
                    owner=owner,
                    scope=scope,
                    top_level=top_level,
                    in_class=in_class,
                )

    def _recurse_nested(
        self,
        stmt: ast.stmt,
        *,
        parent: int | None,
        owner: int,
        scope: str,
        top_level: bool,
        in_class: bool,
    ) -> None:
        """Descend into compound statements (if/try/with/for) that hold declarations."""
        for field in ("body", "orelse", "finalbody"):
            inner = getattr(stmt, field, None)
            if isinstance(inner, list) and inner and isinstance(inner[0], ast.stmt):
                self._body(
                    inner,
                    parent=parent,
                    owner=owner,
                    scope=scope,
                    top_level=top_level,
                    in_class=in_class,
                    collect_calls=False,
                )
        for handler in getattr(stmt, "handlers", []) or []:
            self._body(
                handler.body,
                parent=parent,
                owner=owner,
                scope=scope,
                top_level=top_level,
                in_class=in_class,
                collect_calls=False,
            )
        for case in getattr(stmt, "cases", []) or []:
            self._body(
                case.body,
                parent=parent,
                owner=owner,
                scope=scope,
                top_level=top_level,
                in_class=in_class,
                collect_calls=False,
            )

    # ------------------------------------------------------------ declarations

    def _function(
        self,
        stmt: ast.FunctionDef | ast.AsyncFunctionDef,
        *,
        parent: int | None,
        scope: str,
        in_class: bool,
    ) -> None:
        qualified = f"{self.rel_path}::{scope}{stmt.name}"
        node = self.b.add_node(
            type="method" if in_class else "function",
            name=stmt.name,
            qualified_name=qualified,
            parent_local=parent,
            line_start=_start_line(stmt),
            line_end=stmt.end_lineno or stmt.lineno,
            signature=_function_signature(stmt),
            docstring=clip_docstring(ast.get_docstring(stmt)),
            is_exported=self._is_exported(stmt.name, top_level=parent is None),
            is_async=isinstance(stmt, ast.AsyncFunctionDef),
        )
        self._decorators(stmt, node.local_id)
        for default in [*stmt.args.defaults, *[d for d in stmt.args.kw_defaults if d is not None]]:
            self._calls_in(default, node.local_id)
        self._bind_parameters(stmt, parent, node.local_id)
        inherited = self.parameter_types.get(
            parent if parent is not None else self.module_local, {}
        )
        bindings = dict(inherited)
        for arg in (*stmt.args.posonlyargs, *stmt.args.args, *stmt.args.kwonlyargs):
            bindings.pop(arg.arg, None)
        for item in ast.walk(stmt):
            if isinstance(item, ast.Name) and isinstance(item.ctx, (ast.Store, ast.Del)):
                bindings.pop(item.id, None)
        params = _params(stmt)
        positional = stmt.args.posonlyargs + stmt.args.args
        for arg, default in zip(reversed(positional), reversed(stmt.args.defaults)):
            if (
                isinstance(default, ast.Call)
                and _hint(default.func) in {"Depends", "fastapi.Depends"}
                and default.args
                and (provider := _hint(default.args[0])) in self.returns
            ):
                params.setdefault(arg.arg, self.returns[provider])
        bindings.update(_bindings(stmt.body, params, self.returns))
        self.parameter_types[node.local_id] = bindings
        self._body(
            stmt.body,
            parent=node.local_id,
            owner=node.local_id,
            scope=f"{scope}{stmt.name}.",
        )

    def _class(self, stmt: ast.ClassDef, *, parent: int | None, scope: str) -> None:
        qualified = f"{self.rel_path}::{scope}{stmt.name}"
        node = self.b.add_node(
            type="class",
            name=stmt.name,
            qualified_name=qualified,
            parent_local=parent,
            line_start=_start_line(stmt),
            line_end=stmt.end_lineno or stmt.lineno,
            signature=_class_signature(stmt),
            docstring=clip_docstring(ast.get_docstring(stmt)),
            is_exported=self._is_exported(stmt.name, top_level=parent is None),
        )
        fields = dict(self.parameter_types[self.module_local])
        for method in stmt.body:
            if isinstance(method, ast.FunctionDef) and method.name == "__init__":
                fields.update(
                    {
                        k: v
                        for k, v in _bindings(method.body, _params(method), self.returns).items()
                        if k.startswith("self.")
                    }
                )
        self.parameter_types[node.local_id] = fields
        for base in stmt.bases:
            short, full = _target_name(base)
            if short:
                self.b.add_edge(
                    src_local=node.local_id,
                    type="inherits",
                    dst_name=short,
                    dst_full=full,
                    line=getattr(base, "lineno", stmt.lineno),
                )
        self._decorators(stmt, node.local_id)
        self._bind_scope(stmt, parent, node.local_id)
        if parent in self.callable_bindings:
            self.callable_bindings[node.local_id] = self.callable_bindings[parent]
        self._body(
            stmt.body,
            parent=node.local_id,
            owner=node.local_id,
            scope=f"{scope}{stmt.name}.",
            in_class=True,
        )

    def _decorators(self, stmt: ast.stmt, node_local: int) -> None:
        for decorator in getattr(stmt, "decorator_list", []):
            target = decorator.func if isinstance(decorator, ast.Call) else decorator
            short, full = _target_name(target)
            if short:
                self.b.add_edge(
                    src_local=node_local,
                    type="decorates",
                    dst_name=short,
                    dst_full=full,
                    line=getattr(decorator, "lineno", None),
                )

    def _module_constant(self, stmt: ast.stmt) -> None:
        targets: list[ast.expr]
        value: ast.expr | None
        annotation: ast.expr | None = None
        if isinstance(stmt, ast.Assign):
            targets, value = list(stmt.targets), stmt.value
        elif isinstance(stmt, ast.AnnAssign):
            targets, value, annotation = [stmt.target], stmt.value, stmt.annotation
        else:
            return

        for target in targets:
            if not isinstance(target, ast.Name) or not _is_constant_name(target.id):
                continue
            signature = target.id
            if annotation is not None:
                signature += f": {ast.unparse(annotation)}"
            if value is not None:
                signature += f" = {_preview(value)}"
            self.b.add_node(
                type="variable",
                name=target.id,
                qualified_name=f"{self.rel_path}::{target.id}",
                parent_local=self.module_local,
                line_start=stmt.lineno,
                line_end=stmt.end_lineno or stmt.lineno,
                signature=signature,
                is_exported=self._is_exported(target.id, top_level=True),
            )

    def _import(self, stmt: ast.Import | ast.ImportFrom) -> None:
        modules: list[str] = []
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                self.b.add_import(
                    module=alias.name,
                    symbol=None,
                    alias=alias.asname,
                    line=stmt.lineno,
                    level=0,
                    is_relative=False,
                    is_reexport=self.is_package_init,
                )
                modules.append(alias.name)
        else:
            raw = "." * stmt.level + (stmt.module or "")
            for alias in stmt.names:
                self.b.add_import(
                    module=stmt.module or "",
                    symbol=alias.name,
                    alias=alias.asname,
                    line=stmt.lineno,
                    level=stmt.level,
                    is_relative=stmt.level > 0,
                    is_reexport=self.is_package_init
                    or (self.exported is not None and alias.name in self.exported),
                )
            modules.append(raw)

        for module in dict.fromkeys(modules):
            self.b.add_edge(
                src_local=self.module_local,
                type="imports",
                dst_name=module,
                dst_full=module,
                line=stmt.lineno,
            )

    # ----------------------------------------------------------------- calls

    def _bind_scope(
        self,
        stmt: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef,
        parent: int | None,
        owner: int,
    ) -> symtable.SymbolTable | None:
        enclosing = self.scopes.get(self.module_local if parent is None else parent)
        if enclosing is not None:
            for child in enclosing.get_children():
                if child.get_name() == stmt.name and child.get_lineno() == stmt.lineno:
                    self.scopes[owner] = child
                    return child
        return None

    def _bind_parameters(
        self, stmt: ast.FunctionDef | ast.AsyncFunctionDef, parent: int | None, owner: int
    ) -> None:
        scope = self._bind_scope(stmt, parent, owner)
        if scope is None:
            return
        positional = stmt.args.posonlyargs + stmt.args.args
        defaults = {
            arg.arg: val
            for arg, val in zip(
                positional[len(positional) - len(stmt.args.defaults) :], stmt.args.defaults
            )
        }
        defaults.update(
            (arg.arg, val) for arg, val in zip(stmt.args.kwonlyargs, stmt.args.kw_defaults)
        )
        bindings: dict[str, str] = {}
        inherited = self.callable_bindings.get(parent, {}) if parent is not None else {}
        enclosing = self.scopes.get(parent) if parent is not None else None
        for symbol in scope.get_symbols():
            name = symbol.get_name()
            if symbol.is_parameter():
                default = defaults.get(name)
                target = ""
                if (
                    isinstance(default, ast.Name)
                    and not symbol.is_assigned()
                    and (
                        enclosing is None
                        or (
                            default.id in enclosing.get_identifiers()
                            and enclosing.lookup(default.id).is_global()
                        )
                    )
                ):
                    target = default.id
                bindings[name] = target
            elif name in inherited and not symbol.is_global():
                bindings[name] = (
                    inherited[name] if symbol.is_free() and not symbol.is_assigned() else ""
                )
        self.callable_bindings[owner] = bindings

    def _calls_in(self, subtree: ast.AST, owner: int) -> None:
        """Record every call in ``subtree``, not descending into nested scopes."""
        for call in _iter_calls(subtree):
            short, full = _target_name(call.func)
            if short:
                receiver_type = None
                if isinstance(call.func, ast.Attribute):
                    receiver_type = self.parameter_types.get(owner, {}).get(_hint(call.func.value))
                self.b.add_edge(
                    src_local=owner,
                    type="calls",
                    dst_name=short,
                    dst_full=full,
                    line=call.lineno,
                    receiver_type=receiver_type,
                    binding_target=(
                        self.callable_bindings.get(owner, {}).get(call.func.id)
                        if isinstance(call.func, ast.Name)
                        else None
                    ),
                )

    def _is_exported(self, name: str, *, top_level: bool) -> bool:
        if self.exported is not None and top_level:
            return name in self.exported
        return not name.startswith("_")


def _iter_calls(subtree: ast.AST) -> list[ast.Call]:
    """All ``Call`` nodes under ``subtree``, stopping at nested declarations."""
    found: list[ast.Call] = []
    if isinstance(subtree, ast.Call):
        found.append(subtree)
    stack: list[ast.AST] = [subtree]
    while stack:
        current = stack.pop()
        for child in ast.iter_child_nodes(current):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                continue
            if isinstance(child, ast.Call):
                found.append(child)
            stack.append(child)
    return found


def _target_name(expr: ast.expr) -> tuple[str | None, str | None]:
    """Short name and full dotted chain for a call/base/decorator target."""
    if isinstance(expr, ast.Name):
        return expr.id, expr.id
    if isinstance(expr, ast.Attribute):
        return expr.attr, _dotted(expr)
    if isinstance(expr, ast.Subscript):  # e.g. Generic[T] as a base class
        return _target_name(expr.value)
    if isinstance(expr, ast.Call):  # e.g. factory()(...)
        return _target_name(expr.func)
    return None, None


def _dotted(expr: ast.expr) -> str | None:
    parts: list[str] = []
    current: ast.expr = expr
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if isinstance(current, ast.Name):
        parts.append(current.id)
    elif isinstance(current, ast.Call):
        short, _ = _target_name(current.func)
        parts.append(f"{short}()" if short else "()")
    else:
        parts.append("?")
    return ".".join(reversed(parts))


def _start_line(stmt: ast.stmt) -> int:
    """First line of the declaration, decorators included."""
    decorators = getattr(stmt, "decorator_list", [])
    if decorators:
        return min(getattr(d, "lineno", stmt.lineno) for d in decorators)
    return stmt.lineno


def _function_signature(stmt: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    prefix = "async def " if isinstance(stmt, ast.AsyncFunctionDef) else "def "
    try:
        args = ast.unparse(stmt.args)
    except Exception:  # pragma: no cover - defensive, unparse is total in practice
        args = "..."
    returns = ""
    if stmt.returns is not None:
        try:
            returns = f" -> {ast.unparse(stmt.returns)}"
        except Exception:  # pragma: no cover
            returns = ""
    return _one_line(f"{prefix}{stmt.name}({args}){returns}")


def _class_signature(stmt: ast.ClassDef) -> str:
    parts: list[str] = []
    for base in stmt.bases:
        try:
            parts.append(ast.unparse(base))
        except Exception:  # pragma: no cover
            continue
    for keyword in stmt.keywords:
        try:
            parts.append(f"{keyword.arg}={ast.unparse(keyword.value)}")
        except Exception:  # pragma: no cover
            continue
    suffix = f"({', '.join(parts)})" if parts else ""
    return _one_line(f"class {stmt.name}{suffix}")


def _preview(value: ast.expr) -> str:
    try:
        text = _one_line(ast.unparse(value))
    except Exception:  # pragma: no cover
        return "..."
    if len(text) > MAX_VALUE_PREVIEW:
        text = text[: MAX_VALUE_PREVIEW - 1] + "…"
    return text


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _is_constant_name(name: str) -> bool:
    return name.isupper() and any(char.isalpha() for char in name) and not name.startswith("__")


def _read_dunder_all(tree: ast.Module) -> set[str] | None:
    """``__all__`` contents, if the module declares one as a plain list/tuple."""
    for stmt in tree.body:
        targets = stmt.targets if isinstance(stmt, ast.Assign) else []
        if isinstance(stmt, ast.AnnAssign):
            targets = [stmt.target]
        if not any(isinstance(t, ast.Name) and t.id == "__all__" for t in targets):
            continue
        value = stmt.value
        if isinstance(value, ast.List | ast.Tuple | ast.Set):
            names = {
                element.value
                for element in value.elts
                if isinstance(element, ast.Constant) and isinstance(element.value, str)
            }
            if names:
                return names
    return None
