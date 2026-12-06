"""Source-only binding of instance callables initialized by simple constructor guards."""

from __future__ import annotations

import ast
from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .factory import LocalFactories

if TYPE_CHECKING:
    from .python_graph import PythonGraph


UNKNOWN = "<unknown>"


def dotted(expr: ast.expr) -> str:
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        head = dotted(expr.value)
        return f"{head}.{expr.attr}" if head else ""
    return ""


def qualified(expr: ast.expr, names: dict[str, str]) -> str:
    raw = dotted(expr)
    first, dot, rest = raw.partition(".")
    return names.get(first, first) + dot + rest if first else UNKNOWN


@dataclass(frozen=True)
class Scenario:
    name: str
    receiver: str
    arguments: dict[str, str | None]
    factory_traces: dict[str, tuple[dict, ...]]
    path: str
    line: int
    end: int
    fingerprint: str
    positional: int
    opaque: bool


def parse_scenarios(tree: ast.Module, path: str, names: dict[str, str]) -> list[Scenario]:
    functions = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}
    factories = LocalFactories(
        tree, {name: resolved for name, resolved in names.items() if name not in functions}
    )
    scenarios = []
    # Treat names assigned more than once as uncertain.
    outputs = Counter(
        pair[0].id
        for node in ast.walk(tree)
        if isinstance(node, ast.stmt)
        and (pair := simple_assignment(node))
        and isinstance(pair[0], ast.Name)
    )
    for node in tree.body:
        pair = simple_assignment(node)
        if not pair or not isinstance(pair[0], ast.Name) or not isinstance(pair[1], ast.Call):
            continue
        target, call = pair
        if outputs[target.id] != 1:
            continue
        values = {}
        traces = {}
        for keyword in call.keywords:
            if keyword.arg is None:
                continue
            value = factories.value(keyword.value, {})
            if value is None or (value.value is not None and not isinstance(value.value, str)):
                values[keyword.arg] = UNKNOWN
            else:
                values[keyword.arg] = value.value
                if value.trace:
                    traces[keyword.arg] = value.trace
        opaque = any(keyword.arg is None for keyword in call.keywords)
        opaque |= any(isinstance(arg, ast.Starred) for arg in call.args)
        scenarios.append(
            Scenario(
                target.id,
                qualified(call.func, names),
                values,
                traces,
                path,
                node.lineno,
                node.end_lineno or node.lineno,
                ast.dump(node),
                len(call.args),
                opaque,
            )
        )
    return scenarios


def simple_assignment(node: ast.stmt) -> tuple[ast.expr, ast.expr] | None:
    if isinstance(node, ast.Assign) and len(node.targets) == 1:
        return node.targets[0], node.value
    if isinstance(node, ast.AnnAssign) and node.value is not None:
        return node.target, node.value
    return None


def none_guard(node: ast.stmt, parameter: str, instance: str) -> str | None:
    if not isinstance(node, ast.If) or node.orelse or len(node.body) != 1:
        return None
    test = node.test
    if not (
        isinstance(test, ast.Compare)
        and dotted(test.left) == parameter
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.Is)
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value is None
    ):
        return None
    pair = simple_assignment(node.body[0])
    if pair and dotted(pair[0]) == parameter and isinstance(pair[1], ast.Attribute):
        if dotted(pair[1].value) == instance:
            return pair[1].attr
    return None


def infer_binding(dispatch: PythonGraph, scenario: Scenario, attribute: str) -> dict | None:
    """Recognize a single parameter assignment with a None / class-default guard."""
    receiver = dispatch.canonical(scenario.receiver)
    constructor = dispatch.resolve(receiver, "__init__")
    if constructor is None or scenario.opaque:
        return None
    owner, symbol, method = constructor
    positional = method.args.posonlyargs + method.args.args
    if not positional:
        return None
    instance = positional[0].arg
    matches = []
    for statement in method.body:
        pair = simple_assignment(statement)
        if pair and dotted(pair[0]) == f"{instance}.{attribute}" and isinstance(pair[1], ast.Name):
            matches.append((statement, pair[1].id))
    writes = [
        node
        for node in ast.walk(method)
        if isinstance(node, ast.Attribute)
        and isinstance(node.ctx, ast.Store)
        and dotted(node) == f"{instance}.{attribute}"
    ]
    if len(matches) != 1 or len(writes) != 1:
        return None
    assignment, param = matches[0]
    before = method.body[: method.body.index(assignment)]
    guards = [(stmt, name) for stmt in before if (name := none_guard(stmt, param, instance))]
    reassignments = [
        node
        for node in ast.walk(method)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) and node.id == param
    ]
    if len(guards) != 1 or len(reassignments) != 1:
        return None
    guard, attr = guards[0]

    positional_names = [arg.arg for arg in positional[1:]]
    if param in positional_names and scenario.positional > positional_names.index(param):
        return None  # The prototype only binds this parameter through a known keyword.
    defaults = dict(zip((arg.arg for arg in reversed(positional)), reversed(method.args.defaults)))
    defaults.update(zip((arg.arg for arg in method.args.kwonlyargs), method.args.kw_defaults))
    value = scenario.arguments.get(param)
    mode = (
        "explicit-keyword"
        if value is not None
        else ("explicit-none" if param in scenario.arguments else "omitted")
    )
    trace = scenario.factory_traces.get(param, ())
    if trace:
        mode = "factory-none" if value is None else "factory-class"
    default_path = default_line = default_symbol = None
    if value is None:
        if mode == "omitted" and not (
            isinstance(defaults.get(param), ast.Constant) and defaults[param].value is None
        ):
            return None
        for candidate in dispatch.mro(receiver):
            info = dispatch.classes.get(candidate)
            if info and attr in info.attributes:
                expression, default_line = info.attributes[attr]
                value = qualified(expression, info.names)
                default_path = info.path
                default_symbol = candidate
                break
    if value is not None:
        value = dispatch.canonical(value)
    if value not in dispatch.classes:
        return None
    return {
        "scenario": scenario.name,
        "receiver": scenario.receiver,
        "attribute": attribute,
        "parameter": param,
        "mode": mode,
        "bound_class": value,
        "scenario_line": scenario.line,
        "factory_trace": list(trace),
        "constructor": symbol,
        "constructor_path": dispatch.classes[owner].path,
        "guard_line": guard.lineno,
        "assignment_line": assignment.lineno,
        "default_path": default_path,
        "default_line": default_line,
        "default_symbol": default_symbol,
    }
