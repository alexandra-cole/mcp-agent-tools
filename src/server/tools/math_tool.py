"""Deterministic, sandboxed arithmetic evaluator built on Python's ``ast`` module.

There is no ``eval()``, ``exec()`` or ``compile()`` anywhere in this module.
The expression is parsed into a syntax tree, and a whitelist visitor walks it:
every node type that is not explicitly allowed is rejected *before* anything is
computed. That means attribute access (``().__class__``), names such as
``__import__``, subscripts, lambdas, comprehensions and keyword arguments can
never execute, because the visitor has no code path for them.

Resource guards stop "math bombs" such as ``9**9**9**9`` that would otherwise
pin a CPU core forever.
"""

from __future__ import annotations

import ast
import json
import math
import operator
from typing import Any, Callable

MAX_EXPRESSION_CHARS = 500
MAX_AST_NODES = 200
MAX_EXPONENT = 1_000
MAX_ABS_VALUE = 1e100
MAX_FACTORIAL = 69  # 69! ~ 1.7e98, just under MAX_ABS_VALUE

BINARY_OPERATORS: dict[type[ast.operator], Callable[[Any, Any], Any]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}

UNARY_OPERATORS: dict[type[ast.unaryop], Callable[[Any], Any]] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}


def _factorial(x: float) -> int:
    if x != int(x) or x < 0 or x > MAX_FACTORIAL:
        raise ValueError(f"factorial() needs a whole number between 0 and {MAX_FACTORIAL}")
    return math.factorial(int(x))


SAFE_FUNCTIONS: dict[str, Callable[..., Any]] = {
    "abs": abs, "round": round, "min": min, "max": max,
    "sqrt": math.sqrt, "exp": math.exp, "log": math.log, "log10": math.log10,
    "log2": math.log2, "sin": math.sin, "cos": math.cos, "tan": math.tan,
    "asin": math.asin, "acos": math.acos, "atan": math.atan,
    "floor": math.floor, "ceil": math.ceil, "factorial": _factorial,
    "radians": math.radians, "degrees": math.degrees, "hypot": math.hypot,
}

SAFE_CONSTANTS: dict[str, float] = {"pi": math.pi, "e": math.e, "tau": math.tau}


class UnsafeExpressionError(ValueError):
    """Raised when the expression contains a node outside the whitelist."""


class _SafeEvaluator(ast.NodeVisitor):
    """Whitelist visitor. Any node without a ``visit_*`` method is rejected."""

    def generic_visit(self, node: ast.AST) -> Any:  # called for every unlisted node type
        raise UnsafeExpressionError(f"Disallowed syntax: {type(node).__name__}")

    def visit_Expression(self, node: ast.Expression) -> Any:
        return self.visit(node.body)

    def visit_Constant(self, node: ast.Constant) -> Any:
        # bool is a subclass of int, so exclude it explicitly; no str/bytes/complex.
        if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
            raise UnsafeExpressionError("Only numeric literals are allowed")
        return node.value

    def visit_Name(self, node: ast.Name) -> Any:
        if node.id in SAFE_CONSTANTS:
            return SAFE_CONSTANTS[node.id]
        raise UnsafeExpressionError(f"Unknown name '{node.id}'")

    def visit_UnaryOp(self, node: ast.UnaryOp) -> Any:
        op = UNARY_OPERATORS.get(type(node.op))
        if op is None:
            raise UnsafeExpressionError(f"Disallowed operator: {type(node.op).__name__}")
        return _check(op(self.visit(node.operand)))

    def visit_BinOp(self, node: ast.BinOp) -> Any:
        op = BINARY_OPERATORS.get(type(node.op))
        if op is None:
            hint = " (use ** for exponents)" if isinstance(node.op, ast.BitXor) else ""
            raise UnsafeExpressionError(f"Disallowed operator: {type(node.op).__name__}{hint}")
        left, right = self.visit(node.left), self.visit(node.right)
        if isinstance(node.op, ast.Pow):
            if abs(right) > MAX_EXPONENT:
                raise UnsafeExpressionError(f"Exponent too large (limit {MAX_EXPONENT})")
            if abs(left) > 1 and abs(right) * math.log10(abs(left)) > 100:
                raise UnsafeExpressionError("Result would be too large")
        return _check(op(left, right))

    def visit_Call(self, node: ast.Call) -> Any:
        # Only bare names from the whitelist: blocks obj.method(), __import__(), etc.
        if not isinstance(node.func, ast.Name):
            raise UnsafeExpressionError("Attribute access / method calls are not allowed")
        if node.func.id not in SAFE_FUNCTIONS:
            raise UnsafeExpressionError(f"Function not allowed: {node.func.id}")
        if node.keywords or len(node.args) > 4:
            raise UnsafeExpressionError("Keyword arguments / too many arguments are not allowed")
        args = [self.visit(a) for a in node.args]
        return _check(SAFE_FUNCTIONS[node.func.id](*args))


def _check(value: Any) -> Any:
    if isinstance(value, complex):
        raise ValueError("Result is a complex number (e.g. a fractional power of a negative)")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise UnsafeExpressionError("Non-numeric result")
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        raise ValueError("Result is not a finite number")
    if abs(value) > MAX_ABS_VALUE:
        raise UnsafeExpressionError("Result magnitude exceeds the safety limit")
    return value


def safe_evaluate(expression: str) -> float | int:
    """Parse and evaluate ``expression``. Raises UnsafeExpressionError / ValueError."""
    if not isinstance(expression, str) or not expression.strip():
        raise UnsafeExpressionError("Expression must be a non-empty string")
    if len(expression) > MAX_EXPRESSION_CHARS:
        raise UnsafeExpressionError(f"Expression exceeds {MAX_EXPRESSION_CHARS} characters")
    try:
        tree = ast.parse(expression.strip(), mode="eval")
    except SyntaxError as exc:
        raise ValueError(f"Invalid syntax: {exc.msg}") from None
    if sum(1 for _ in ast.walk(tree)) > MAX_AST_NODES:
        raise UnsafeExpressionError("Expression is too complex")
    return _SafeEvaluator().visit(tree)


def calculate(expression: str) -> str:
    """Tool entry point. Always returns a JSON string, never raises."""
    try:
        value = safe_evaluate(expression)
    except UnsafeExpressionError as exc:
        return json.dumps({"ok": False, "error_type": "SECURITY_REJECTED", "message": str(exc)})
    except ZeroDivisionError:
        return json.dumps({"ok": False, "error_type": "MATH_ERROR", "message": "Division by zero"})
    except (ValueError, OverflowError, TypeError) as exc:
        return json.dumps({"ok": False, "error_type": "MATH_ERROR", "message": str(exc)[:200]})
    if isinstance(value, float):
        value = round(value, 10)
        if value.is_integer():
            value = int(value)
    return json.dumps({"ok": True, "expression": expression.strip(), "result": value})
