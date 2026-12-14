"""Follow statically bound HTTP functions through TS helpers and React hooks.

Each value is identified by its syntax node. Only exact resolved calls cross
files. Property and callback slots retain their owning function's identity.
"""

from __future__ import annotations

from collections import defaultdict, deque

from .http_frontend import call_target
from .snapshot import typescript_tree
from .walker import read_source

_FUNCTIONS = {"function_declaration", "arrow_function", "function_expression", "method_definition"}
_SCOPES = _FUNCTIONS | {
    "program",
    "statement_block",
    "catch_clause",
    "for_statement",
    "for_in_statement",
}


def _text(node):
    return node.text.decode("utf-8", "replace") if node else ""


def _field(node, key):
    return node.child_by_field_name(key) if node else None


def _ancestor(node, kinds):
    node = node.parent
    while node and node.type not in kinds:
        node = node.parent
    return node


def _args(call):
    args = _field(call, "arguments")
    return [a for a in args.named_children if a.type != "comment"] if args else []


def _params(fn):
    if not fn:
        return []
    if param := _field(fn, "parameter"):
        return [param]
    params = _field(fn, "parameters")
    return (
        [_field(p, "pattern") for p in params.named_children if p.type != "comment"]
        if params
        else []
    )


def _properties(obj):
    if not obj or obj.type != "object":
        return {}
    fields = {}
    for entry in obj.named_children:
        if entry.type == "comment":
            continue
        if entry.type == "shorthand_property_identifier":
            fields[_text(entry)] = entry
        elif (
            entry.type == "pair"
            and _field(entry, "key")
            and _field(entry, "key").type == "property_identifier"
        ):
            fields[_text(_field(entry, "key"))] = _field(entry, "value")
        else:
            return {}
    return fields


def _identity_return(obj, first):
    """Check that spreading a request preserves its method and path."""
    if not obj or obj.type != "object" or not first:
        return False
    fields = obj.named_children
    if not fields or fields[0].type != "spread_element" or _text(fields[0]) != "..." + _text(first):
        return False
    for field in fields[1:]:
        key = field if field.type == "shorthand_property_identifier" else _field(field, "key")
        if (
            not key
            or key.type == "computed_property_name"
            or _text(key).strip("\"'") in ("path", "method")
        ):
            return False
    return True


class _Flow:
    def __init__(self, exact):
        self.exact = exact
        self.roots = {}
        self.top = {}
        self.bindings = {}
        self.sites = {}
        self.file = {}
        self.returns = defaultdict(list)
        self.providers = defaultdict(list)
        self.renders = []
        self.identity = set()
        self.edges = defaultdict(list)
        self.refs = {}
        self.writes = []
        self.modified = set()
        self.blocked = set()

    def _bind(self, scope, name, value):
        key = (scope, name)
        self.bindings[key] = value if key not in self.bindings else None

    def collect(self, file, root):
        self.roots[root] = file
        stack = [root]
        functions = []
        while stack:
            node = stack.pop()
            stack.extend(node.named_children)
            if node.type in _FUNCTIONS:
                functions.append(node)
                if node.type == "function_declaration":
                    self._bind(_ancestor(node, _SCOPES), _text(_field(node, "name")), node)
                for param in _params(node):
                    if param and param.type == "object_pattern":
                        for prop in param.named_children:
                            if prop.type == "shorthand_property_identifier_pattern":
                                self._bind(node, _text(prop), prop)
                            elif prop.type == "pair_pattern":
                                self._bind(node, _text(_field(prop, "value")), prop)
                    elif param:
                        self._bind(node, _text(param), param)
                if (body := _field(node, "body")) and body.type == "object":
                    self.returns[node].append(body)
            elif node.type == "variable_declarator":
                scope = _ancestor(node, _SCOPES)
                name = _field(node, "name")
                value = _field(node, "value")
                if _text(_field(node.parent, "kind")) != "const":
                    value = None
                if _text(_field(value, "function")) in ("useCallback", "React.useCallback"):
                    value = next(iter(_args(value)), None)
                if name and name.type == "object_pattern":
                    for prop in name.named_children:
                        if prop.type == "shorthand_property_identifier_pattern":
                            self._bind(
                                scope, _text(prop), ("field", value, _text(prop)) if value else None
                            )
                        elif prop.type == "pair_pattern":
                            self._bind(
                                scope,
                                _text(_field(prop, "value")),
                                ("field", value, _text(_field(prop, "key"))) if value else None,
                            )
                else:
                    self._bind(scope, _text(name), value)
            elif node.type == "return_statement" and node.named_children:
                self.returns[_ancestor(node, _FUNCTIONS)].append(node.named_children[-1])
            elif node.type == "call_expression":
                self.file[node] = file
            elif node.type == "assignment_expression":
                self.writes.append(node)
            elif node.type in ("jsx_opening_element", "jsx_self_closing_element"):
                self.renders.append(node)
            elif node.type == "jsx_attribute" and len(node.named_children) == 2:
                key, expr = node.named_children
                parent = _field(node.parent, "name")
                if (
                    _text(key) == "value"
                    and _text(_field(parent, "property")) == "Provider"
                    and expr.named_children
                ):
                    self.providers[_text(_field(parent, "object")), root].append(
                        expr.named_children[0]
                    )
        for fn in functions:
            results = self.returns.get(fn, ())
            if (
                len(results) == 1
                and (params := _params(fn))
                and _identity_return(results[0], params[0])
            ):
                self.identity.add(fn)

    def lookup(self, node, default=None):
        if not node:
            return None
        name = _text(node)
        scope = node.parent
        while scope:
            if (scope, name) in self.bindings:
                value = self.bindings[scope, name]
                return value if value not in self.modified else None
            scope = scope.parent
        return default

    def callee(self, call):
        expr = call_target(call)
        if not expr:
            return None
        if expr.type == "member_expression":
            obj = _field(expr, "object")
            if obj and obj.type == "identifier":
                source = self.lookup(obj)
                field = _text(_field(expr, "property"))
                if field == "current" and source in self.refs:
                    return self.refs[source]
                if source:
                    return ("field", source, field)
            return None
        if expr.type != "identifier":
            return None
        target = self.exact.get((self.file[call], call.start_point[0] + 1, _text(expr)))
        return self.lookup(expr, self.top.get(target))

    def property_source(self, key):
        if not isinstance(key, tuple):
            return key
        _, value, field = key
        if value not in self.file:
            return None
        if (value, field) in self.blocked:
            return None
        return ("return", self.callee(value), field)

    def link(self, src, dst, rule="copy"):
        if src and dst:
            self.edges[src].append((dst, rule))

    def connect(self):
        # A reassignment invalidates the binding for the whole scope. Avoid
        # assuming that a value observed in one branch reaches another.
        for write in self.writes:
            left = _field(write, "left")
            if left and left.type == "identifier":
                if assigned := self.lookup(left):
                    self.modified.add(assigned)
            elif obj := _field(left, "object"):
                self.blocked.add((self.lookup(obj), _text(_field(left, "property"))))
        for (scope, name), value in self.bindings.items():
            if scope in self.roots and value and value not in self.modified:
                self.top[self.roots[scope], name] = value
        for call in self.file:
            if _text(_field(call, "function")) in ("useRef", "React.useRef") and (
                args := _args(call)
            ):
                self.refs[call] = self.lookup(args[0])
        for write in self.writes:
            left = _field(write, "left")
            obj = _field(left, "object")
            if obj and _text(_field(left, "property")) == "current":
                ref = self.lookup(obj)
                if ref in self.refs and self.lookup(_field(write, "right")) != self.refs[ref]:
                    del self.refs[ref]
        self._return_slots()
        self._component_props()
        for call in self.file:
            self._connect_call(call)

    def _component_props(self):
        """Forward a destructured prop only when all local render sites agree."""
        sources = defaultdict(set)
        for render in self.renders:
            name = _field(render, "name")
            if not name or name.type != "identifier" or not _text(name)[:1].isupper():
                continue
            component = self.lookup(name)
            if not component or isinstance(component, tuple) or component.type not in _FUNCTIONS:
                continue
            params = _params(component)
            if not params or not params[0] or params[0].type != "object_pattern":
                continue
            values = {}
            for child in render.named_children:
                if child.type == "jsx_expression":  # unknown spread
                    values.clear()
                if child.type == "jsx_attribute" and len(child.named_children) == 2:
                    prop, expr = child.named_children
                    value = (
                        expr.named_children[0]
                        if expr.type == "jsx_expression" and expr.named_children
                        else None
                    )
                    values[_text(prop)] = self.property_source(self.lookup(value))
            for prop in params[0].named_children:
                key = _field(prop, "key") if prop.type == "pair_pattern" else prop
                sources[prop].add(values.get(_text(key)))
        for prop, values in sources.items():
            if len(values) == 1:
                self.link(next(iter(values)), prop)

    def _return_slots(self):
        """Map returned object properties, including a single local context provider."""
        for fn, results in self.returns.items():
            if not fn or len(results) != 1:
                continue
            value = results[0]
            if value.type == "identifier":
                value = self.lookup(value)
            if not value or isinstance(value, tuple):
                continue
            if _text(_field(value, "function")) in ("useContext", "React.useContext") and (
                args := _args(value)
            ):
                root = _ancestor(value, {"program"})
                options = self.providers.get((_text(args[0]), root), [])
                value = options[0] if len(options) == 1 else None
            for name, prop in _properties(value).items():
                if prop and prop.type in _FUNCTIONS:
                    src = prop
                else:
                    src = self.property_source(self.lookup(prop)) if prop else None
                self.link(src, ("return", fn, name))

    def _connect_call(self, call):
        target = self.property_source(self.callee(call))
        args = _args(call)
        if not target or not args:
            return
        self.sites[call] = target
        if not isinstance(target, tuple):
            for arg, formal in zip(args, _params(target), strict=False):
                callback = self.lookup(arg) if arg.type == "identifier" else arg
                if (
                    formal
                    and callback
                    and not isinstance(callback, tuple)
                    and callback.type in _FUNCTIONS
                ):
                    for i, p in enumerate(_params(callback)):
                        self.link(("callback", formal, i), p)
            if target.type == "identifier" and target.parent.type in (
                "required_parameter",
                "optional_parameter",
                "arrow_function",
            ):
                for i, arg in enumerate(args):
                    if arg.type == "identifier":
                        self.link(self.property_source(self.lookup(arg)), ("callback", target, i))
        fn = _ancestor(call, _FUNCTIONS)
        params = _params(fn)
        if not params or not params[0] or params[0] in self.modified:
            return
        first = params[0]
        path = args[0]
        options = args[1] if len(args) > 1 else None
        if path.type == "identifier" and self.lookup(path) == first:
            if options is None or options.type == "undefined":
                rule = "path"
            elif (
                len(params) > 1
                and options.type == "identifier"
                and self.lookup(options) == params[1]
            ):
                rule = "options"
            else:
                rule = "unchanged"
            self.link(target, fn, rule)
        elif (
            path.type == "member_expression"
            and _text(_field(path, "property")) == "path"
            and options
            and self.lookup(options) == first
            and self.lookup(_field(path, "object")) == first
        ):
            self.link(target, fn, "object")
        elif (
            path.type == "call_expression"
            and self.callee(path) in self.identity
            and (wrapped := _args(path))
            and self.lookup(wrapped[0]) == first
        ):
            self.link(target, fn, "wrapped")

    def propagate(self, seeds):
        """Compute a fixed point and omit calls with conflicting prefixes or methods."""
        forwarded = {"path": "get", "options": "path-options", "object": "request-object"}
        queue = deque((self.top[key], binding) for key, binding in seeds.items() if key in self.top)
        seen = defaultdict(set)
        while queue:
            node, binding = queue.popleft()
            if binding in seen[node]:
                continue
            seen[node].add(binding)
            kind, prefix = binding
            for dst, rule in self.edges.get(node, ()):
                if rule == "copy" or (
                    rule in ("path", "options", "unchanged") and kind in ("request-object", "get")
                ):
                    queue.append((dst, binding))
                elif kind == "path-options" and rule in forwarded:
                    queue.append((dst, (forwarded[rule], prefix)))
                elif kind == "request-object" and rule == "wrapped":
                    queue.append((dst, binding))
        result = defaultdict(dict)
        for call, target in self.sites.items():
            if len(seen.get(target, ())) == 1:
                result[self.file[call]][call.start_byte] = next(iter(seen[target]))
        return result


def infer_wrappers(db, config, rows, seeds):
    if not seeds:
        return {}

    exact = {}
    callers = defaultdict(set)
    for file, line, callee, target, name in db.conn.execute(
        "SELECT s.file_id,e.line,e.dst_full,t.file_id,t.name FROM edges e "
        "JOIN nodes s ON s.id=e.src_id JOIN nodes t ON t.id=e.dst_id "
        "JOIN files f ON f.id=s.file_id "
        "WHERE e.type='calls' AND e.confidence='exact' "
        "AND f.language IN ('typescript','tsx','javascript','jsx')"
    ):
        if file != target:
            exact[file, line, callee] = (target, name)
            callers[target].add(file)
    reachable = set()
    todo = [file for file, _ in seeds]
    while todo:
        file = todo.pop()
        if file not in reachable:
            reachable.add(file)
            todo.extend(callers[file])
    flow = _Flow(exact)
    for row in rows:
        if row["id"] in reachable:
            source = read_source(config.root / row["path"])
            tree, _ = typescript_tree(row["path"], source, row["language"])
            flow.collect(row["id"], tree.root_node)
    flow.connect()
    return flow.propagate(seeds)
