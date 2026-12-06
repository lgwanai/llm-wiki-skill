"""Trace a restricted subset of local factory returns without executing Python."""

from __future__ import annotations

import ast
from dataclasses import dataclass

Scalar = str | bool | None


@dataclass(frozen=True)
class Value:
    value: Scalar
    trace: tuple[dict, ...] = ()


class LocalFactories:
    def __init__(self, tree: ast.Module, imported: dict[str, str]) -> None:
        self.imported = imported
        self.functions = {}
        seen = set(imported)
        ambiguous = set()
        for item in tree.body:
            if isinstance(item, ast.FunctionDef):
                if item.name in seen:
                    ambiguous.add(item.name)
                seen.add(item.name)
                self.functions[item.name] = item
            if isinstance(item, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                targets = item.targets if isinstance(item, ast.Assign) else [item.target]
                for target in targets:
                    if isinstance(target, ast.Name) and target.id in seen:
                        ambiguous.add(target.id)
        for name in ambiguous:
            self.functions.pop(name, None)
        self.imported = {name: value for name, value in imported.items() if name not in ambiguous}

    def value(
        self, expr: ast.expr | None, env: dict[str, Value], stack: tuple[str, ...] = ()
    ) -> Value | None:
        if isinstance(expr, ast.Constant) and (expr.value is None or type(expr.value) is bool):
            return Value(expr.value)
        if isinstance(expr, ast.Name):
            if expr.id in env:
                return env[expr.id]
            if expr.id in self.imported:
                return Value(self.imported[expr.id])
        if isinstance(expr, ast.Attribute):
            parts = []
            head = expr
            while isinstance(head, ast.Attribute):
                parts.append(head.attr)
                head = head.value
            if isinstance(head, ast.Name) and head.id in self.imported and head.id not in env:
                return Value(".".join((self.imported[head.id], *reversed(parts))))
        if (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Name)
            and expr.func.id not in env
        ):
            return self.call(expr.func.id, expr, env, stack)
        return None

    def call(
        self, name: str, expr: ast.Call, env: dict[str, Value], stack: tuple[str, ...]
    ) -> Value | None:
        function = self.functions.get(name)
        if function is None or function.decorator_list or name in stack:
            return None
        args = function.args
        if args.posonlyargs or args.kwonlyargs or args.vararg or args.kwarg:
            return None
        parameters = [arg.arg for arg in args.args]
        if len(expr.args) > len(parameters) or any(
            isinstance(arg, ast.Starred) for arg in expr.args
        ):
            return None
        supplied = dict(zip(parameters, expr.args))
        for keyword in expr.keywords:
            if keyword.arg not in parameters or keyword.arg in supplied:
                return None
            supplied[keyword.arg] = keyword.value
        defaults = dict(zip(reversed(parameters), reversed(args.defaults)))
        bound = {}
        for parameter in parameters:
            incoming = parameter in supplied
            expression = supplied[parameter] if incoming else defaults.get(parameter)
            value = self.value(expression, env if incoming else {}, stack)
            if value is None:
                return None
            bound[parameter] = value
        outcome = self.run(function.body, bound, (*stack, name))
        if outcome is None:
            return None
        result, returned, guards = outcome
        propagation = tuple(step for item in bound.values() for step in item.trace)
        step = {
            "function": name,
            "definition_line": function.lineno,
            "call_line": expr.lineno,
            "return_line": returned.lineno,
            "return_fingerprint": ast.dump(returned),
            "guards": guards,
        }
        return Value(result.value, (*propagation, step, *result.trace))

    def run(
        self,
        body: list[ast.stmt],
        env: dict[str, Value],
        stack: tuple[str, ...],
    ) -> tuple[Value, ast.Return, list[dict]] | None:
        pending = list(body)
        guards = []
        while pending:
            node = pending.pop(0)
            if (
                isinstance(node, ast.Expr)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            ):
                continue
            if isinstance(node, ast.If):
                condition = self.value(node.test, env, stack)
                if condition is None or type(condition.value) is not bool or condition.trace:
                    return None
                guards.append(
                    {"line": node.lineno, "value": condition.value, "test": ast.dump(node.test)}
                )
                pending = (node.body if condition.value else node.orelse) + pending
                continue
            if isinstance(node, ast.Return):
                value = self.value(node.value, env, stack)
                return (value, node, guards) if value is not None else None
            return None
        return None
