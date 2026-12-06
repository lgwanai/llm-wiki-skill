"""Resolve ordinary Python calls, receiver dispatch, and known constructor arguments."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from copy import copy
from dataclasses import dataclass
from importlib.util import resolve_name
from pathlib import PurePosixPath

from .binding import Scenario, infer_binding, parse_scenarios, qualified, simple_assignment
from .model import Graph, Source, Span, digest

Function = ast.FunctionDef | ast.AsyncFunctionDef
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
TRANSPARENT_BASES = frozenset({"object", "builtins.object", "typing.Generic", "typing.Protocol"})


@dataclass
class Module:
    name: str
    path: str
    tree: ast.Module
    imports: dict[str, str]
    names: dict[str, str]


@dataclass
class ClassInfo:
    module: Module
    node: ast.ClassDef
    bases: tuple[str, ...]
    methods: dict[str, Function]
    attributes: dict[str, tuple[ast.expr, int]]

    @property
    def path(self) -> str:
        return self.module.path

    @property
    def names(self) -> dict[str, str]:
        return self.module.names


@dataclass(frozen=True)
class Topic:
    name: str
    kind: str
    vertex: str
    spans: tuple[Span, ...]


def statements(nodes: list[ast.stmt]) -> Iterator[ast.AST]:
    """Walk this scope without entering nested definitions."""
    pending: list[ast.AST] = list(reversed(nodes))
    while pending:
        node = pending.pop()
        yield node
        if not isinstance(node, (*FUNCTIONS, ast.ClassDef, ast.Lambda)):
            pending.extend(reversed(list(ast.iter_child_nodes(node))))


def module_name(path: str, prefix: str) -> str:
    parts = PurePosixPath(path).with_suffix("").parts
    if len(parts) > 1 and parts[0] == "src" and not prefix:
        parts = parts[1:]
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(filter(None, (prefix, *parts))) or "__init__"


def imported_names(tree: ast.Module, module: str, is_package: bool) -> dict[str, str]:
    names = {}
    package = module if is_package else module.rpartition(".")[0]
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            prefix = node.module or ""
            if node.level:
                try:
                    prefix = resolve_name("." * node.level + prefix, package)
                except ImportError:
                    continue
            for alias in node.names:
                if alias.name != "*":
                    names[alias.asname or alias.name] = f"{prefix}.{alias.name}"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                head = alias.name.split(".")[0]
                names[alias.asname or head] = alias.name if alias.asname else head
    return names


def node_span(path: str, node: Function | ast.ClassDef | ast.stmt, symbol: str) -> Span:
    starts = [node.lineno, *(item.lineno for item in getattr(node, "decorator_list", []))]
    return Span(path, min(starts), node.end_lineno or node.lineno, symbol)


def argument_names(args: ast.arguments) -> set[str]:
    return {arg.arg for arg in ast.iter_child_nodes(args) if isinstance(arg, ast.arg)}


class PythonGraph:
    def __init__(self, sources: dict[str, Source], prefix: str = "") -> None:
        self.sources = sources
        self.modules: dict[str, Module] = {}
        self.classes: dict[str, ClassInfo] = {}
        self.functions: dict[str, tuple[Module, Function]] = {}
        self.symbols: dict[str, Topic] = {}
        self.topics: dict[str, Topic] = {}
        self.graph: Graph = {}
        self.details: dict[str, list[dict]] = {}
        self.warnings: list[str] = []
        self.mros: dict[str, tuple[str, ...]] = {}
        self.binding_cache: dict[tuple[str, str, str], dict | None] = {}

        for path, source in sources.items():
            if PurePosixPath(path).suffix.lower() not in {".py", ".pyi"}:
                self.add_file(path)
                continue
            try:
                tree = ast.parse(source.text, filename=path)
            except (SyntaxError, RecursionError):
                self.warnings.append(f"{path}: Python parse unavailable. File evidence only.")
                self.add_file(path)
                continue
            name = module_name(path, prefix)
            # Keep both files searchable when a selected tree has conflicting module names.
            if name in self.modules:
                self.warnings.append(f"{path}: ambiguous module {name}. File evidence only.")
                self.add_file(path)
                continue
            imports = imported_names(tree, name, PurePosixPath(path).stem == "__init__")
            names = dict(imports)
            names.update(
                (node.name, f"{name}.{node.name}")
                for node in tree.body
                if isinstance(node, (*FUNCTIONS, ast.ClassDef))
            )
            self.modules[name] = Module(name, path, tree, imports, names)

        for module in self.modules.values():
            self.index(module)
        for name, (module, function) in self.functions.items():
            self.topics[name] = self.symbols[name]
            self.function_context(module, function, name)
        for name, info in self.classes.items():
            self.topics[name] = self.symbols[name]
            self.add_node(name, "", [self.body(name)])
            for method in info.methods:
                symbol = f"{name}.{method}"
                target = self.resolve(name, method)
                if target:
                    context = self.method_context(name, target)
                    body = self.symbols[symbol]
                    self.topics[symbol] = Topic(body.name, body.kind, context, body.spans)
                else:
                    self.topics[symbol] = self.symbols[symbol]
                    self.function_context(info.module, info.methods[method], symbol)
        for module in self.modules.values():
            for scenario in parse_scenarios(module.tree, module.path, module.names):
                self.add_scenario(scenario)

    def add_node(self, key: str, fingerprint: str, callees: list[str]) -> None:
        self.graph[key] = {"sha256": fingerprint, "callees": sorted(set(callees))}

    @staticmethod
    def body(symbol: str) -> str:
        return f"body:{symbol}"

    def add_file(self, path: str, declarations: list[Span] | None = None) -> None:
        source = self.sources[path]
        covered = sorted(declarations or [])
        spans = []
        cursor = 1
        for span in covered:
            spans.extend(self.file_chunks(path, cursor, span.start - 1))
            cursor = max(cursor, span.end + 1)
        spans.extend(self.file_chunks(path, cursor, len(source.lines)))
        if not spans and source.lines:
            spans = self.file_chunks(path, 1, 1)
        key = f"file:{path}"
        fingerprint = digest(
            [source.excerpt(span).strip() for span in spans if source.excerpt(span).strip()]
        )
        self.add_node(key, fingerprint, [])
        self.topics[key] = Topic(path, "file", key, tuple(spans))

    @staticmethod
    def file_chunks(path: str, start: int, end: int) -> list[Span]:
        return [Span(path, at, min(at + 119, end), path) for at in range(start, end + 1, 120)]

    def register(self, name: str, kind: str, spans: tuple[Span, ...], fingerprint: str) -> None:
        self.symbols[name] = Topic(name, kind, name, spans)
        self.add_node(self.body(name), digest([spans[0].path, fingerprint]), [])

    def index(self, module: Module) -> None:
        last_definition = {
            node.name: node
            for node in module.tree.body
            if isinstance(node, (*FUNCTIONS, ast.ClassDef))
        }
        excluded = []
        for name, node in last_definition.items():
            symbol = f"{module.name}.{name}"
            span = node_span(module.path, node, symbol)
            excluded.append(span)
            if isinstance(node, FUNCTIONS):
                self.functions[symbol] = (module, node)
                self.register(symbol, "function", (span,), digest(ast.dump(node)))
                continue
            bases = tuple(
                qualified(base.value if isinstance(base, ast.Subscript) else base, module.names)
                for base in node.bases
            )
            methods: dict[str, Function] = {}
            attributes = {}
            class_body = []
            class_spans = []
            for statement in node.body:
                if isinstance(statement, FUNCTIONS):
                    methods[statement.name] = statement
                    attributes.pop(statement.name, None)
                    continue
                if (pair := simple_assignment(statement)) and isinstance(pair[0], ast.Name):
                    attributes[pair[0].id] = (pair[1], statement.lineno)
                    methods.pop(pair[0].id, None)
                class_body.append(statement)
                class_spans.append(node_span(module.path, statement, symbol))
            header = Span(
                module.path, span.start, max(node.lineno, node.body[0].lineno - 1), symbol
            )
            skeleton = copy(node)
            skeleton.body = class_body
            self.classes[symbol] = ClassInfo(module, node, bases, methods, attributes)
            self.register(symbol, "class", (header, *class_spans), digest(ast.dump(skeleton)))
            for method, definition in methods.items():
                key = f"{symbol}.{method}"
                method_span = node_span(module.path, definition, key)
                self.register(key, "method", (method_span,), digest(ast.dump(definition)))
        self.add_file(module.path, excluded)

    def canonical(self, name: str) -> str:
        """Follow indexed re-exports until a declaration or opaque import is reached."""
        seen = set()
        while name not in seen and name not in self.symbols:
            seen.add(name)
            parts = name.split(".")
            replacement = None
            for index in range(len(parts) - 1, 0, -1):
                module = self.modules.get(".".join(parts[:index]))
                if module and (alias := module.imports.get(parts[index])):
                    replacement = ".".join([alias, *parts[index + 1 :]])
                    break
            if replacement is None:
                break
            name = replacement
        return name

    def mro(self, receiver: str, stack: tuple[str, ...] = ()) -> tuple[str, ...]:
        if receiver in self.mros:
            return self.mros[receiver]
        if receiver in TRANSPARENT_BASES:
            return (receiver,)
        if receiver not in self.classes or receiver in stack:
            return ()
        info = self.classes[receiver]
        if info.node.decorator_list:
            return ()
        bases = [self.canonical(base) for base in info.bases]
        sequences = [list(self.mro(base, (*stack, receiver))) for base in bases]
        if any(not chain for chain in sequences):
            return ()
        sequences.append(bases.copy())
        result = [receiver]
        while active := [chain for chain in sequences if chain]:
            candidate = next(
                (
                    chain[0]
                    for chain in active
                    if all(chain[0] not in other[1:] for other in active)
                ),
                None,
            )
            if candidate is None:
                return ()
            result.append(candidate)
            for chain in active:
                if chain[0] == candidate:
                    chain.pop(0)
        self.mros[receiver] = tuple(result)
        return self.mros[receiver]

    def resolve(
        self,
        receiver: str,
        name: str,
        after: str | None = None,
    ) -> tuple[str, str, Function] | None:
        order = self.mro(receiver)
        if after:
            order = order[order.index(after) + 1 :] if after in order else ()
        for owner in order:
            info = self.classes.get(owner)
            if info is None:
                continue
            if name in info.attributes:
                return None
            if method := info.methods.get(name):
                if method.decorator_list or not (method.args.posonlyargs or method.args.args):
                    return None
                return owner, f"{owner}.{name}", method
        return None

    def direct_calls(self, module: Module, function: Function) -> Iterator[tuple[ast.Call, str]]:
        nodes = list(statements(function.body))
        shadowed = argument_names(function.args)
        for node in nodes:
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                shadowed.add(node.id)
            elif isinstance(node, (*FUNCTIONS, ast.ClassDef)):
                shadowed.add(node.name)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                shadowed.update(alias.asname or alias.name.split(".")[0] for alias in node.names)
        for node in nodes:
            if not isinstance(node, ast.Call):
                continue
            target = qualified(node.func, module.names)
            root = qualified(node.func, {}).split(".")[0]
            if root in shadowed:
                continue
            target = self.canonical(target)
            if target in self.symbols:
                yield node, target

    def direct_edge(self, target: str) -> str:
        if target in self.classes and (constructor := self.resolve(target, "__init__")):
            return self.method_context(target, constructor)
        owner = target.rpartition(".")[0]
        if owner in self.classes and (method := self.resolve(owner, target.rsplit(".", 1)[-1])):
            return self.method_context(owner, method)
        return target

    def function_context(self, module: Module, function: Function, name: str) -> None:
        self.add_node(name, "", [self.body(name)])
        callees = [self.body(name)]
        for call, target in self.direct_calls(module, function):
            callees.append(self.direct_edge(target))
            self.add_call(name, module.path, call.lineno, "direct", target)
        self.add_node(name, "", callees)

    def add_call(
        self,
        key: str,
        path: str,
        line: int,
        kind: str,
        target: str,
        binding: dict | None = None,
    ) -> None:
        self.details.setdefault(key, []).append(
            {
                "site": Span(path, line, line, key.rsplit("->", 1)[-1]),
                "kind": kind,
                "target": target,
                "binding": binding,
            }
        )

    def binding(self, scenario: Scenario | None, attribute: str) -> dict | None:
        if scenario is None:
            return None
        key = (scenario.path, scenario.name, attribute)
        if key not in self.binding_cache:
            value = infer_binding(self, scenario, attribute)
            self.binding_cache[key] = value
            if value:
                vertex = f"binding:{scenario.path}::{scenario.name}.{attribute}"
                inputs = [self.body(value["constructor"])]
                if value["default_symbol"]:
                    inputs.append(self.body(value["default_symbol"]))
                route = [
                    [
                        step["function"],
                        step["return_fingerprint"],
                        [[guard["test"], guard["value"]] for guard in step["guards"]],
                    ]
                    for step in value["factory_trace"]
                ]
                self.add_node(vertex, digest([value["bound_class"], value["mode"], route]), inputs)
                value["vertex"] = vertex
                value["scenario_path"] = scenario.path
        return self.binding_cache[key]

    def signer_return(
        self,
        receiver: str,
        factory: str,
        scenario: Scenario | None,
    ) -> tuple[str, dict] | None:
        resolved = self.resolve(receiver, factory)
        if resolved is None:
            return None
        _, implementation, method = resolved
        returns = [node for node in statements(method.body) if isinstance(node, ast.Return)]
        if len(returns) != 1 or returns[0] not in method.body:
            return None
        call = returns[0].value
        instance = (method.args.posonlyargs or method.args.args)[0].arg
        if (
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Attribute)
            and isinstance(call.func.value, ast.Name)
            and call.func.value.id == instance
        ):
            if bound := self.binding(scenario, call.func.attr):
                return implementation, bound
        return None

    def method_context(
        self,
        receiver: str,
        target: tuple[str, str, Function],
        scenario: Scenario | None = None,
    ) -> str:
        owner, symbol, method = target
        scope = f"{scenario.path}::{scenario.name}" if scenario else receiver
        key = f"dispatch:{scope}->{symbol}"
        if key in self.graph:
            return key
        self.add_node(key, "", [])
        module = self.classes[owner].module
        callees = [self.body(symbol)]
        for call, direct in self.direct_calls(module, method):
            callees.append(self.direct_edge(direct))
            self.add_call(key, module.path, call.lineno, "direct", direct)
        instance = (method.args.posonlyargs or method.args.args)[0].arg
        for call in statements(method.body):
            if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
                continue
            base, name = call.func.value, call.func.attr
            kind = ""
            bound = None
            selected_receiver = receiver
            selected_scenario = scenario
            selected = None
            if isinstance(base, ast.Name) and base.id == instance:
                kind = "self"
                selected = self.resolve(receiver, name)
                if selected is None and (bound := self.binding(scenario, name)):
                    kind = "bound constructor"
                    selected_receiver, selected_scenario = bound["bound_class"], None
                    selected = self.resolve(selected_receiver, "__init__")
            elif isinstance(base, ast.Call):
                if (
                    isinstance(base.func, ast.Name)
                    and base.func.id == "super"
                    and not (base.args or base.keywords)
                ):
                    kind = "super"
                    selected = self.resolve(receiver, name, after=owner)
                elif (
                    isinstance(base.func, ast.Attribute)
                    and isinstance(base.func.value, ast.Name)
                    and base.func.value.id == instance
                ):
                    kind = "factory result"
                    if flow := self.signer_return(receiver, base.func.attr, scenario):
                        _, bound = flow
                        selected_receiver, selected_scenario = bound["bound_class"], None
                        selected = self.resolve(selected_receiver, name)
            if selected:
                callees.append(self.method_context(selected_receiver, selected, selected_scenario))
                if bound:
                    callees.append(bound["vertex"])
                self.add_call(key, module.path, call.lineno, kind, selected[1], bound)
            elif kind:
                self.add_call(key, module.path, call.lineno, f"unresolved {kind}", name)
        self.add_node(key, "", callees)
        return key

    def add_scenario(self, scenario: Scenario) -> None:
        receiver = self.canonical(scenario.receiver)
        constructor = self.resolve(receiver, "__init__")
        if constructor is None:
            return
        info = self.classes[receiver]
        key = f"instance:{scenario.path}::{scenario.name}"
        name = f"{info.module.name}.{info.node.name} · {scenario.name}"
        span = Span(scenario.path, scenario.line, scenario.end, scenario.name)
        callees = [self.method_context(receiver, constructor, scenario)]
        methods = {
            method
            for owner in self.mro(receiver)
            if owner in self.classes
            for method in self.classes[owner].methods
            if not method.startswith("_")
        }
        for method in sorted(methods):
            if target := self.resolve(receiver, method):
                callees.append(self.method_context(receiver, target, scenario))
        self.topics[key] = Topic(name, "instance", key, (span,))
        self.add_node(key, digest(scenario.fingerprint), callees)
