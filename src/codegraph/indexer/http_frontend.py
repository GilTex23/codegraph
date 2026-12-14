"""Find statically identifiable HTTP requests in TypeScript."""

from __future__ import annotations

import re

from .snapshot import typescript_tree

HTTP_METHODS = ("get", "post", "put", "patch", "delete", "head", "options")

# A literal that plausibly names an API path.
_PATH_LIKE = re.compile(r"^/[^\s?#]*(?:[?#].*)?$")


def call_target(node):
    # Tree-sitter can attach await to the identifier of an awaited generic call.
    target = node.child_by_field_name("function")
    if target and target.type == "await_expression" and len(target.named_children) == 1:
        target = target.named_children[0]
    return target


def discover_wrappers(
    source: str, language: str, *, file_path: str | None = None
) -> dict[str, tuple[str, str]]:
    """Named fetch wrappers with a statically visible path parameter and prefix."""
    tree, data = typescript_tree(file_path, source, language)
    wrappers = {}
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        stack.extend(node.named_children)
        if node.type != "call_expression":
            continue
        callee = call_target(node)
        args = node.child_by_field_name("arguments")
        if not callee or _ts_text(callee, data) != "fetch" or not args or not args.named_children:
            continue
        fn = node.parent
        while fn and fn.type not in (
            "function_declaration",
            "function_expression",
            "arrow_function",
            "method_definition",
        ):
            fn = fn.parent
        if not fn or fn.type == "method_definition":
            continue
        name = fn.child_by_field_name("name")
        scope = fn.parent
        if scope.type == "variable_declarator":
            name = scope.child_by_field_name("name")
            scope = scope.parent.parent
        if scope and scope.type == "export_statement":
            scope = scope.parent
        # The seed table is keyed by module and exported or local top-level name.
        if not scope or scope.type != "program" or not name:
            continue
        params = fn.child_by_field_name("parameters")
        if param := fn.child_by_field_name("parameter"):
            names = [_ts_text(param, data)]
        elif params:
            names = [
                _ts_text(p, data)
                for arg in params.named_children
                if (p := arg.child_by_field_name("pattern"))
            ]
        else:
            continue
        if not names or "fetch" in names:
            continue
        path = args.named_children[0]
        prefix = ""
        operator = path.child_by_field_name("operator")
        if path.type == "binary_expression" and operator and operator.type == "+":
            prefix = _ts_string(path.child_by_field_name("left"), data)
            path = path.child_by_field_name("right")
        if prefix is None or (prefix and not prefix.startswith("/")) or path is None:
            continue
        value = _ts_text(path, data)
        opts = args.named_children[1] if len(args.named_children) > 1 else None
        method = _object_field(opts, "method", data)
        if (
            value == names[0] + ".path"
            and method
            and _ts_text(method, data) == names[0] + ".method"
        ):
            kind = "request-object"
        elif value == names[0]:
            if opts is None:
                kind = "get"
            elif len(names) > 1 and (
                _ts_text(opts, data) == names[1]
                or (method and _ts_text(method, data).replace("?.", ".") == names[1] + ".method")
            ):
                kind = "path-options"
            else:
                continue
        else:
            continue
        wrappers.setdefault(_ts_text(name, data), set()).add((kind, prefix))
    return {key: next(iter(values)) for key, values in wrappers.items() if len(values) == 1}


def find_api_calls(
    source: str,
    language: str,
    wrappers: dict[str, str] | None = None,
    base_path: str = "",
    *,
    direct: bool = True,
    file_path: str | None = None,
    inferred: dict[int, tuple[str, str]] | None = None,
    inferred_calls: set | None = None,
) -> list[tuple[str | None, str, int]]:
    """``client.get('/tasks')`` / ``fetch(`/tasks/${id}`)`` -> (METHOD, path, line)."""
    kind = "tsx" if language in ("tsx", "jsx", "javascript") else "typescript"
    tree, data = typescript_tree(file_path, source, kind)

    found: list[tuple[str | None, str, int]] = []
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        for child in node.named_children:
            stack.append(child)
        if node.type != "call_expression":
            continue
        callee = call_target(node)
        arguments = node.child_by_field_name("arguments")
        if callee is None or arguments is None:
            continue
        args = [arg for arg in arguments.named_children if arg.type != "comment"]
        name = _ts_text(callee, data)
        wrapper = (wrappers or {}).get(name)
        prefix = base_path
        if not wrapper and inferred:
            wrapper, detected = inferred.get(node.start_byte, (None, ""))
            prefix = base_path or detected
        if wrapper and args:
            path, method = _wrapper_request(args, wrapper, data)
            if path and method and _PATH_LIKE.match(path):
                entry = (method, prefix.rstrip("/") + path, node.start_point[0] + 1)
                found.append(entry)
                if inferred_calls is not None and name not in (wrappers or {}):
                    inferred_calls.add(entry)
            continue
        method = _http_method_of(callee, data) if direct else None
        if method is None:
            continue
        if method == "":
            literal = _ts_string(args[0], data) if args else None
            if literal and _PATH_LIKE.match(literal):
                options = args[1] if len(args) > 1 else None
                method = _request_method(options, data) or ""
                found.append((method or None, literal, node.start_point[0] + 1))
            continue
        for argument in args:
            literal = _ts_string(argument, data)
            if literal and _PATH_LIKE.match(literal):
                found.append((method or None, literal, node.start_point[0] + 1))
                break
    return found


def _ts_text(node, data: bytes) -> str:
    return data[node.start_byte : node.end_byte].decode("utf-8", "replace")


def _wrapper_request(args, kind: str, data: bytes) -> tuple[str | None, str | None]:
    if kind == "request-object":
        path = _ts_string(_object_field(args[0], "path", data), data)
        return path, _request_method(args[0], data, default=None)
    options = args[1] if len(args) > 1 and kind == "path-options" else None
    return _ts_string(args[0], data), _request_method(options, data)


def _spread_can_override(spread, key: str, data: bytes) -> bool:
    """A conditional spread of known, unrelated fields preserves earlier options."""
    value = spread.named_children[-1] if spread.named_children else None
    while value and value.type == "parenthesized_expression":
        value = value.named_children[-1] if value.named_children else None
    if value and value.type == "binary_expression":
        operator = value.child_by_field_name("operator")
        if operator and operator.type == "&&":
            value = value.child_by_field_name("right")
    if not value or value.type != "object":
        return True
    for field in value.named_children:
        if field.type == "comment":
            continue
        name = field.child_by_field_name("key") if field.type == "pair" else None
        if (
            not name
            or name.type == "computed_property_name"
            or _ts_text(name, data).strip("\"'") == key
        ):
            return True
    return False


def _object_field(node, key: str, data: bytes):
    if node is None or node.type != "object":
        return None
    for field in reversed(node.named_children):
        if field.type == "spread_element":
            if _spread_can_override(field, key, data):
                return None
            continue
        if field.type == "shorthand_property_identifier" and _ts_text(field, data) == key:
            return field
        if field.type == "pair":
            field_key = field.child_by_field_name("key")
            if field_key is None or field_key.type == "computed_property_name":
                return None
            if _ts_text(field_key, data).strip("\"'") == key:
                return field.child_by_field_name("value")
    return None


def _request_method(node, data: bytes, default: str | None = "GET") -> str | None:
    if node is None or node.type == "undefined":
        return default
    field = _object_field(node, "method", data)
    if field is None:
        if node.type == "object" and all(
            child.type != "spread_element"
            and (
                child.type != "pair"
                or (
                    (key := child.child_by_field_name("key")) is not None
                    and key.type != "computed_property_name"
                )
            )
            for child in node.named_children
        ):
            return default
        return None
    value = _ts_string(field, data)
    return value.upper() if value and value.lower() in HTTP_METHODS else None


def _ts_string(node, data: bytes, depth: int = 0) -> str | None:
    if node is None or depth > 12:
        return None
    literal = _string_literal(node, data)
    if literal is not None:
        return literal
    if node.type == "binary_expression":
        operator = node.child_by_field_name("operator")
        if operator is not None and operator.type == "+":
            left = _ts_string(node.child_by_field_name("left"), data, depth + 1)
            right = _ts_string(node.child_by_field_name("right"), data, depth + 1)
            if left is not None and right is not None:
                return left + right
    if node.type in ("identifier", "shorthand_property_identifier"):
        value = _ts_constant(node, data)
        return _ts_string(value, data, depth + 1)
    return None


def _ts_constant(node, data: bytes):
    name = _ts_text(node, data)
    scope = node.parent
    while scope is not None:
        parameters = scope.child_by_field_name("parameters")
        if parameters is not None and any(
            (pattern := child.child_by_field_name("pattern")) is not None
            and _ts_text(pattern, data) == name
            for child in parameters.named_children
        ):
            return None
        parameter = scope.child_by_field_name("parameter")
        if parameter is not None and _ts_text(parameter, data) == name:
            return None
        if scope.type in ("program", "statement_block"):
            for statement in scope.named_children:
                if statement.type == "export_statement":
                    statement = statement.child_by_field_name("declaration")
                if statement is None or statement.type not in (
                    "lexical_declaration",
                    "variable_declaration",
                ):
                    continue
                for declaration in statement.named_children:
                    binding = declaration.child_by_field_name("name")
                    if binding is None or _ts_text(binding, data) != name:
                        continue
                    kind = statement.child_by_field_name("kind")
                    if (
                        kind is not None
                        and kind.type == "const"
                        and binding.end_byte < node.start_byte
                    ):
                        return declaration.child_by_field_name("value")
                    return None
        scope = scope.parent
    return None


def _http_method_of(callee, data: bytes) -> str | None:
    """Returns the HTTP verb, ``''`` for a generic fetch, ``None`` if not a request."""
    text = _ts_text(callee, data)
    tail = text.rsplit(".", 1)[-1]
    if tail.lower() in HTTP_METHODS:
        return tail.upper()
    if tail in ("fetch", "request"):
        return ""
    return None


def _string_literal(node, data: bytes) -> str | None:
    if node.type == "string":
        fragment = next((c for c in node.named_children if c.type == "string_fragment"), None)
        if fragment is None:
            return ""
        return data[fragment.start_byte : fragment.end_byte].decode("utf-8", "replace")
    if node.type == "template_string":
        text = data[node.start_byte : node.end_byte].decode("utf-8", "replace")
        return text.strip("`")
    return None
