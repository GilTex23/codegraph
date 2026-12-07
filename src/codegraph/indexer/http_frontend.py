"""Find statically identifiable HTTP requests in TypeScript."""

from __future__ import annotations

import re

HTTP_METHODS = ("get", "post", "put", "patch", "delete", "head", "options")

# A literal that plausibly names an API path.
_PATH_LIKE = re.compile(r"^/[^\s?#]*(?:[?#].*)?$")


def find_api_calls(
    source: str,
    language: str,
    wrappers: dict[str, str] | None = None,
    base_path: str = "",
    *,
    direct: bool = True,
) -> list[tuple[str | None, str, int]]:
    """``client.get('/tasks')`` / ``fetch(`/tasks/${id}`)`` -> (METHOD, path, line)."""
    from .ts_parser import parse_tree  # local import: keeps grammar loading lazy

    kind = "tsx" if language == "tsx" else "typescript"
    tree, data = parse_tree(kind, source.encode("utf-8"))

    found: list[tuple[str | None, str, int]] = []
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        for child in node.named_children:
            stack.append(child)
        if node.type != "call_expression":
            continue
        callee = node.child_by_field_name("function")
        arguments = node.child_by_field_name("arguments")
        if callee is None or arguments is None:
            continue
        args = [arg for arg in arguments.named_children if arg.type != "comment"]
        wrapper = (wrappers or {}).get(_ts_text(callee, data))
        if wrapper and args:
            path, method = _wrapper_request(args, wrapper, data)
            if path and method and _PATH_LIKE.match(path):
                found.append((method, base_path.rstrip("/") + path, node.start_point[0] + 1))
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


def _object_field(node, key: str, data: bytes):
    if node is None or node.type != "object":
        return None
    for field in reversed(node.named_children):
        if field.type == "spread_element":
            return None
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
