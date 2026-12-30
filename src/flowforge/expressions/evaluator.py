"""Safe tree-walking evaluator for FlowForge expressions."""

from __future__ import annotations

import html
import json
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any

from .errors import (
    EvaluationError,
    MissingVariableError,
    ResultSizeError,
    SandboxLimitError,
    SourcePosition,
    StepLimitError,
    TemplateError,
    TypeEvaluationError,
)
from .functions import (
    DEFAULT_MAX_INTEGER_BITS,
    DEFAULT_MAX_POWER_EXPONENT,
    FunctionLimits,
    FunctionRegistry,
    check_value_limits,
    create_builtin_registry,
    is_number,
    is_truthy,
    type_name,
    values_equal,
)
from .lexer import DEFAULT_MAX_INPUT_LENGTH, DEFAULT_MAX_TOKEN_COUNT
from .parser import (
    AttributeAccess,
    BinaryOp,
    Call,
    DEFAULT_MAX_DEPTH,
    DEFAULT_MAX_NODES,
    Expression,
    IndexAccess,
    ListLiteral,
    Literal,
    Ternary,
    UnaryOp,
    Variable,
    fold_constants,
    parse,
    to_source,
)

DEFAULT_MAX_STEPS = 10_000
DEFAULT_MAX_TEMPLATE_INTERPOLATIONS = 100

_MISSING = object()


class MissingMode(str, Enum):
    """Lookup behavior for absent variables, keys, attributes, and indices."""

    STRICT = "strict"
    LENIENT = "lenient"


@dataclass(frozen=True, slots=True)
class EvaluatorLimits:
    """All parse, evaluation, and value limits used by one evaluation."""

    max_steps: int = DEFAULT_MAX_STEPS
    max_input_length: int = DEFAULT_MAX_INPUT_LENGTH
    max_token_count: int = DEFAULT_MAX_TOKEN_COUNT
    max_depth: int = DEFAULT_MAX_DEPTH
    max_nodes: int = DEFAULT_MAX_NODES
    max_power_exponent: int = DEFAULT_MAX_POWER_EXPONENT
    function_limits: FunctionLimits = FunctionLimits()

    def __post_init__(self) -> None:
        """Validate that every configured limit is usable and positive."""

        if self.max_steps < 1:
            raise ValueError("max_steps must be at least 1")
        if self.max_input_length < 0:
            raise ValueError("max_input_length must be non-negative")
        if self.max_token_count < 0:
            raise ValueError("max_token_count must be non-negative")
        if self.max_depth < 1:
            raise ValueError("max_depth must be at least 1")
        if self.max_nodes < 1:
            raise ValueError("max_nodes must be at least 1")
        if self.max_power_exponent < 0:
            raise ValueError("max_power_exponent must be non-negative")
        if not isinstance(self.function_limits, FunctionLimits):
            raise TypeError("function_limits must be a FunctionLimits instance")


class Evaluator:
    """Evaluate one immutable AST against trusted context data.

    Every AST node consumes one step. Attribute access is limited to mapping
    keys and the safe ``length`` pseudo-property on lists/tuples; arbitrary
    Python attributes, methods, and private/dunder names are never resolved.
    """

    __slots__ = (
        "_expression",
        "_context",
        "_registry",
        "_limits",
        "_missing_mode",
        "_optimize",
        "_steps",
        "_checked_containers",
    )

    def __init__(
        self,
        expression: Expression,
        *,
        context: Mapping[str, Any] | None = None,
        functions: FunctionRegistry | None = None,
        limits: EvaluatorLimits | None = None,
        missing_mode: MissingMode | str = MissingMode.STRICT,
        optimize: bool = True,
    ) -> None:
        if not isinstance(
            expression,
            (
                Literal,
                Variable,
                UnaryOp,
                BinaryOp,
                Ternary,
                ListLiteral,
                AttributeAccess,
                IndexAccess,
                Call,
            ),
        ):
            raise TypeError("expression must be an AST node")
        self._expression = expression
        self._context = dict(context) if context is not None else {}
        self._registry = (
            create_builtin_registry() if functions is None else functions
        )
        if not isinstance(self._registry, FunctionRegistry):
            raise TypeError("functions must be a FunctionRegistry instance")
        self._limits = EvaluatorLimits() if limits is None else limits
        if not isinstance(self._limits, EvaluatorLimits):
            raise TypeError("limits must be an EvaluatorLimits instance")
        try:
            self._missing_mode = MissingMode(missing_mode)
        except ValueError as exc:
            raise ValueError(
                "missing_mode must be 'strict' or 'lenient'"
            ) from exc
        if not isinstance(optimize, bool):
            raise TypeError("optimize must be a bool")
        self._optimize = optimize
        self._steps = 0
        self._checked_containers: set[int] = set()

    @property
    def steps(self) -> int:
        """Return the number of AST operations consumed so far."""

        return self._steps

    def evaluate(self) -> Any:
        """Evaluate the AST and enforce the final value-size limit."""

        self._validate_depth(self._expression, 1)
        function_limits = self._limits.function_limits
        root = (
            fold_constants(
                self._expression,
                max_string_length=function_limits.max_string_length,
                max_integer_bits=function_limits.max_integer_bits,
                max_power_exponent=self._limits.max_power_exponent,
            )
            if self._optimize
            else self._expression
        )
        result = self._evaluate_node(root)
        if result is _MISSING:
            result = None
        check_value_limits(
            result,
            limits=self._limits.function_limits,
            position=root.position,
        )
        return result

    def _validate_depth(self, root: Expression, depth: int) -> None:
        stack: list[tuple[Expression, int]] = [(root, depth)]
        while stack:
            node, current_depth = stack.pop()
            if current_depth > self._limits.max_depth:
                raise SandboxLimitError(
                    f"AST depth exceeds limit {self._limits.max_depth}",
                    position=node.position,
                    details={"limit": self._limits.max_depth},
                )
            if isinstance(node, UnaryOp):
                stack.append((node.operand, current_depth + 1))
            elif isinstance(node, BinaryOp):
                stack.append((node.left, current_depth + 1))
                stack.append((node.right, current_depth + 1))
            elif isinstance(node, Ternary):
                stack.append((node.condition, current_depth + 1))
                stack.append((node.when_true, current_depth + 1))
                stack.append((node.when_false, current_depth + 1))
            elif isinstance(node, ListLiteral):
                stack.extend(
                    (item, current_depth + 1) for item in node.items
                )
            elif isinstance(node, AttributeAccess):
                stack.append((node.target, current_depth + 1))
            elif isinstance(node, IndexAccess):
                stack.append((node.target, current_depth + 1))
                stack.append((node.index, current_depth + 1))
            elif isinstance(node, Call):
                stack.extend(
                    (argument, current_depth + 1)
                    for argument in node.arguments
                )

    def _step(self, node: Expression) -> None:
        self._steps += 1
        if self._steps > self._limits.max_steps:
            raise StepLimitError(
                f"Evaluation exceeded step limit {self._limits.max_steps}",
                position=node.position,
                details={
                    "steps": self._steps,
                    "limit": self._limits.max_steps,
                },
            )

    def _evaluate_node(self, node: Expression) -> Any:
        self._step(node)
        if isinstance(node, Literal):
            return node.value
        if isinstance(node, Variable):
            return self._evaluate_variable(node)
        if isinstance(node, UnaryOp):
            return self._evaluate_unary(node)
        if isinstance(node, BinaryOp):
            return self._evaluate_binary(node)
        if isinstance(node, Ternary):
            return self._evaluate_ternary(node)
        if isinstance(node, ListLiteral):
            return self._evaluate_list(node)
        if isinstance(node, AttributeAccess):
            return self._evaluate_attribute(node)
        if isinstance(node, IndexAccess):
            return self._evaluate_index(node)
        return self._evaluate_call(node)

    def _evaluate_variable(self, node: Variable) -> Any:
        if node.name.startswith("_"):
            raise SandboxLimitError(
                f"Private variable name {node.name!r} is forbidden",
                position=node.position,
                details={"variable": node.name},
            )
        if node.name not in self._context:
            if self._missing_mode is MissingMode.STRICT:
                raise MissingVariableError(
                    f"Unknown variable {node.name!r}",
                    position=node.position,
                    details={"variable": node.name},
                )
            return _MISSING
        value = self._context[node.name]
        self._check_context_value(value, node)
        return value

    def _evaluate_unary(self, node: UnaryOp) -> Any:
        operand = self._evaluate_node(node.operand)
        if node.operator == "not":
            return not is_truthy(None if operand is _MISSING else operand)
        if operand is _MISSING:
            operand = None
        if not is_number(operand):
            self._type_error(
                node,
                f"Unary operator {node.operator!r} requires a number, "
                f"got {type_name(operand)}",
                expected="number",
                actual=operand,
            )
        if type(operand) is float and not math.isfinite(operand):
            self._type_error(
                node,
                "Unary operator requires a finite number",
                expected="finite number",
                actual=operand,
            )
        result = operand if node.operator == "+" else -operand
        self._check_numeric_result(result, node)
        return result

    def _evaluate_binary(self, node: BinaryOp) -> Any:
        operator = node.operator
        if operator == "??":
            left = self._evaluate_node(node.left)
            if left is not _MISSING and left is not None:
                return left
            return self._evaluate_node(node.right)
        if operator == "and":
            left = self._evaluate_node(node.left)
            if not is_truthy(None if left is _MISSING else left):
                return False
            right = self._evaluate_node(node.right)
            return is_truthy(None if right is _MISSING else right)
        if operator == "or":
            left = self._evaluate_node(node.left)
            if is_truthy(None if left is _MISSING else left):
                return True
            right = self._evaluate_node(node.right)
            return is_truthy(None if right is _MISSING else right)

        left = self._evaluate_node(node.left)
        right = self._evaluate_node(node.right)
        if operator in ("==", "!="):
            left_value = None if left is _MISSING else left
            right_value = None if right is _MISSING else right
            equal = values_equal(left_value, right_value)
            return equal if operator == "==" else not equal
        if operator in ("in", "not in"):
            left_value = None if left is _MISSING else left
            right_value = None if right is _MISSING else right
            matched = self._membership(left_value, right_value, node)
            return matched if operator == "in" else not matched

        left_value = None if left is _MISSING else left
        right_value = None if right is _MISSING else right
        if operator in ("<", "<=", ">", ">="):
            return self._order_compare(operator, left_value, right_value, node)
        if operator == "+":
            return self._add(left_value, right_value, node)
        if operator in ("-", "*", "/", "//", "%", "**"):
            return self._arithmetic(operator, left_value, right_value, node)
        raise EvaluationError(
            f"Unsupported binary operator {operator!r}", position=node.position
        )

    def _evaluate_ternary(self, node: Ternary) -> Any:
        condition = self._evaluate_node(node.condition)
        truthy = is_truthy(None if condition is _MISSING else condition)
        return self._evaluate_node(node.when_true if truthy else node.when_false)

    def _evaluate_list(self, node: ListLiteral) -> list[Any]:
        if len(node.items) > self._limits.function_limits.max_collection_items:
            raise ResultSizeError(
                f"List literal has {len(node.items)} items, exceeding limit "
                f"{self._limits.function_limits.max_collection_items}",
                position=node.position,
            )
        items: list[Any] = []
        for item_node in node.items:
            item = self._evaluate_node(item_node)
            items.append(None if item is _MISSING else item)
        return items

    def _evaluate_attribute(self, node: AttributeAccess) -> Any:
        if node.name.startswith("_"):
            raise SandboxLimitError(
                f"Private or dunder attribute {node.name!r} is forbidden",
                position=node.position,
                details={"attribute": node.name},
            )
        target = self._evaluate_node(node.target)
        if target is _MISSING:
            return _MISSING
        if type(target) is dict:
            if node.name in target:
                value = target[node.name]
                self._check_context_value(value, node)
                return value
            return self._missing_path(node)
        if type(target) in (list, tuple):
            if node.name == "length":
                return len(target)
            raise TypeEvaluationError(
                f"List/tuple has no expression attribute {node.name!r}; "
                "only 'length' is available",
                position=node.position,
                details={"attribute": node.name, "actual": type_name(target)},
            )
        raise TypeEvaluationError(
            f"Attribute access is only allowed on dict, list, or tuple, "
            f"got {type_name(target)}",
            position=node.position,
            details={"attribute": node.name, "actual": type_name(target)},
        )

    def _evaluate_index(self, node: IndexAccess) -> Any:
        target = self._evaluate_node(node.target)
        index = self._evaluate_node(node.index)
        if target is _MISSING or index is _MISSING:
            return _MISSING
        if type(target) is dict:
            self._require_hashable_key(index, node)
            if index in target:
                value = target[index]
                self._check_context_value(value, node)
                return value
            return self._missing_path(node)
        if type(target) in (list, tuple, str):
            if type(index) is not int:
                self._type_error(
                    node,
                    f"Index must be int for {type_name(target)}, got {type_name(index)}",
                    expected="int",
                    actual=index,
                )
            try:
                value = target[index]
            except IndexError as exc:
                if self._missing_mode is MissingMode.LENIENT:
                    return _MISSING
                raise EvaluationError(
                    f"Index {index} is out of range for {type_name(target)} "
                    f"of length {len(target)}",
                    position=node.position,
                    details={
                        "index": index,
                        "length": len(target),
                        "actual": type_name(target),
                    },
                ) from exc
            self._check_context_value(value, node)
            return value
        self._type_error(
            node,
            f"Index access is not supported for {type_name(target)}",
            expected="dict, list, tuple, or str",
            actual=target,
        )

    def _evaluate_call(self, node: Call) -> Any:
        arguments: list[Any] = []
        for argument_node in node.arguments:
            argument = self._evaluate_node(argument_node)
            arguments.append(None if argument is _MISSING else argument)
        result = self._registry.call(
            node.name,
            tuple(arguments),
            position=node.position,
            limits=self._limits.function_limits,
        )
        return result

    def _check_value(self, value: Any, node: Expression) -> None:
        check_value_limits(
            value,
            limits=self._limits.function_limits,
            position=node.position,
        )

    def _check_context_value(self, value: Any, node: Expression) -> None:
        check_value_limits(
            value,
            limits=self._limits.function_limits,
            position=node.position,
            allow_opaque=True,
        )

    def _missing_path(self, node: Expression) -> Any:
        if self._missing_mode is MissingMode.LENIENT:
            return _MISSING
        path = to_source(node)
        raise MissingVariableError(
            f"Unknown variable path {path!r}",
            position=node.position,
            details={"path": path},
        )

    def _require_hashable_key(self, key: Any, node: IndexAccess) -> None:
        if type(key) in (list, dict):
            self._type_error(
                node,
                f"Dictionary key must be scalar, got {type_name(key)}",
                expected="scalar key",
                actual=key,
            )
        try:
            hash(key)
        except TypeError:
            self._type_error(
                node,
                f"Dictionary key must be hashable, got {type_name(key)}",
                expected="hashable scalar key",
                actual=key,
            )
        if type(key) is float and not math.isfinite(key):
            self._type_error(
                node,
                "Dictionary key must be finite",
                expected="finite scalar key",
                actual=key,
            )

    def _membership(self, needle: Any, haystack: Any, node: BinaryOp) -> bool:
        if type(haystack) is str:
            if type(needle) is not str:
                self._type_error(
                    node,
                    f"Left operand of 'in' must be str when right operand is str, "
                    f"got {type_name(needle)}",
                    expected="str",
                    actual=needle,
                )
            return needle in haystack
        if type(haystack) in (list, tuple):
            return any(values_equal(item, needle) for item in haystack)
        if type(haystack) is dict:
            self._require_hashable_key(
                needle,
                IndexAccess(
                    node.left,
                    node.right,
                    node.position,
                ),
            )
            return needle in haystack
        self._type_error(
            node,
            f"Right operand of 'in' must be str, list, or dict, "
            f"got {type_name(haystack)}",
            expected="str, list, or dict",
            actual=haystack,
        )
        return False

    def _order_compare(
        self,
        operator: str,
        left: Any,
        right: Any,
        node: BinaryOp,
    ) -> bool:
        numeric = is_number(left) and is_number(right)
        strings = type(left) is str and type(right) is str
        if not (numeric or strings):
            self._type_error(
                node,
                f"Operator {operator!r} requires two numbers or two strings, "
                f"got {type_name(left)} and {type_name(right)}",
                expected="matching numeric or str operands",
                actual=(left, right),
            )
        if numeric:
            self._ensure_finite_operand(left, node)
            self._ensure_finite_operand(right, node)
        if operator == "<":
            return bool(left < right)
        if operator == "<=":
            return bool(left <= right)
        if operator == ">":
            return bool(left > right)
        return bool(left >= right)

    def _add(self, left: Any, right: Any, node: BinaryOp) -> Any:
        if is_number(left) and is_number(right):
            self._ensure_finite_operand(left, node)
            self._ensure_finite_operand(right, node)
            result = left + right
            self._check_numeric_result(result, node)
            return result
        if type(left) is str and type(right) is str:
            length = len(left) + len(right)
            if length > self._limits.function_limits.max_string_length:
                raise ResultSizeError(
                    f"String concatenation length {length} exceeds limit "
                    f"{self._limits.function_limits.max_string_length}",
                    position=node.position,
                    details={
                        "length": length,
                        "limit": self._limits.function_limits.max_string_length,
                    },
                )
            return left + right
        if type(left) in (list, tuple) and type(right) in (list, tuple):
            length = len(left) + len(right)
            if length > self._limits.function_limits.max_collection_items:
                raise ResultSizeError(
                    f"List concatenation length {length} exceeds limit "
                    f"{self._limits.function_limits.max_collection_items}",
                    position=node.position,
                )
            return [*left, *right]
        self._type_error(
            node,
            "Operator '+' requires two numbers, two strings, or two lists; "
            f"got {type_name(left)} and {type_name(right)}",
            expected="matching numbers, str, or list",
            actual=(left, right),
        )

    def _arithmetic(
        self,
        operator: str,
        left: Any,
        right: Any,
        node: BinaryOp,
    ) -> int | float:
        if not (is_number(left) and is_number(right)):
            self._type_error(
                node,
                f"Operator {operator!r} requires two numbers, "
                f"got {type_name(left)} and {type_name(right)}",
                expected="number",
                actual=(left, right),
            )
        self._ensure_finite_operand(left, node)
        self._ensure_finite_operand(right, node)

        if operator in ("/", "//", "%") and right == 0:
            raise EvaluationError(
                f"Division or modulo by zero in operator {operator!r}",
                position=node.position,
                details={"operator": operator},
            )
        if operator == "**":
            return self._power(left, right, node)

        if operator in ("*", "//", "%") and type(left) is int and type(right) is int:
            if operator == "*" and left and right:
                estimated_bits = left.bit_length() + right.bit_length()
                if estimated_bits > self._limits.function_limits.max_integer_bits + 1:
                    raise ResultSizeError(
                        "Integer multiplication exceeds configured bit limit",
                        position=node.position,
                        details={"limit": self._limits.function_limits.max_integer_bits},
                    )
        try:
            if operator == "-":
                result = left - right
            elif operator == "*":
                result = left * right
            elif operator == "/":
                result = left / right
            elif operator == "//":
                result = left // right
            else:
                result = left % right
        except (OverflowError, ZeroDivisionError) as exc:
            raise EvaluationError(
                f"Arithmetic operation {operator!r} failed: {exc}",
                position=node.position,
            ) from exc
        self._check_numeric_result(result, node)
        return result

    def _power(self, base: Any, exponent: Any, node: BinaryOp) -> int | float:
        if abs(exponent) > self._limits.max_power_exponent:
            raise SandboxLimitError(
                f"Power exponent {exponent!r} exceeds limit "
                f"{self._limits.max_power_exponent}",
                position=node.position,
                details={
                    "exponent": exponent,
                    "limit": self._limits.max_power_exponent,
                },
            )
        if type(base) is int and type(exponent) is int and exponent > 0 and abs(base) > 1:
            estimated_bits = max(1, base.bit_length()) * exponent
            if estimated_bits > self._limits.function_limits.max_integer_bits:
                raise ResultSizeError(
                    "Integer power exceeds configured bit limit",
                    position=node.position,
                    details={
                        "estimated_bits": estimated_bits,
                        "limit": self._limits.function_limits.max_integer_bits,
                    },
                )
        try:
            result = base**exponent
        except (OverflowError, ValueError, ZeroDivisionError) as exc:
            raise EvaluationError(
                f"Power operation failed: {exc}", position=node.position
            ) from exc
        if isinstance(result, complex):
            self._type_error(
                node,
                "Power operation produced a complex number, which is unsupported",
                expected="real numeric result",
                actual=(base, exponent),
            )
        self._check_numeric_result(result, node)
        return result

    def _ensure_finite_operand(self, value: Any, node: Expression) -> None:
        if type(value) is float and not math.isfinite(value):
            self._type_error(
                node,
                "Numeric operands must be finite",
                expected="finite number",
                actual=value,
            )

    def _check_numeric_result(self, result: Any, node: Expression) -> None:
        if type(result) is int:
            bits = result.bit_length()
            if bits > self._limits.function_limits.max_integer_bits:
                raise ResultSizeError(
                    f"Integer result uses {bits} bits, exceeding limit "
                    f"{self._limits.function_limits.max_integer_bits}",
                    position=node.position,
                    details={
                        "bits": bits,
                        "limit": self._limits.function_limits.max_integer_bits,
                    },
                )
            return
        if type(result) is float and not math.isfinite(result):
            raise ResultSizeError(
                "Numeric result must be finite", position=node.position
            )

    def _type_error(
        self,
        node: Expression,
        message: str,
        *,
        expected: str,
        actual: Any,
    ) -> None:
        actual_description = (
            f"{type_name(actual[0])} and {type_name(actual[1])}"
            if isinstance(actual, tuple) and len(actual) == 2
            else type_name(actual)
        )
        raise TypeEvaluationError(
            message,
            position=node.position,
            details={"expected": expected, "actual": actual_description},
        )


def evaluate(
    source: str,
    context: Mapping[str, Any] | None = None,
    *,
    functions: FunctionRegistry | None = None,
    limits: EvaluatorLimits | None = None,
    missing_mode: MissingMode | str = MissingMode.STRICT,
    optimize: bool = True,
) -> Any:
    """Parse and safely evaluate one expression under secure default limits."""

    active_limits = EvaluatorLimits() if limits is None else limits
    expression = parse(
        source,
        max_input_length=active_limits.max_input_length,
        max_token_count=active_limits.max_token_count,
        max_depth=active_limits.max_depth,
        max_nodes=active_limits.max_nodes,
    )
    return Evaluator(
        expression,
        context=context,
        functions=functions,
        limits=active_limits,
        missing_mode=missing_mode,
        optimize=optimize,
    ).evaluate()


def evaluate_ast(
    expression: Expression,
    context: Mapping[str, Any] | None = None,
    *,
    functions: FunctionRegistry | None = None,
    limits: EvaluatorLimits | None = None,
    missing_mode: MissingMode | str = MissingMode.STRICT,
    optimize: bool = True,
) -> Any:
    """Evaluate an already parsed immutable AST."""

    return Evaluator(
        expression,
        context=context,
        functions=functions,
        limits=limits,
        missing_mode=missing_mode,
        optimize=optimize,
    ).evaluate()


def _template_position(template: str, offset: int) -> SourcePosition:
    prefix = template[:offset]
    line = prefix.count("\n") + 1
    last_newline = prefix.rfind("\n")
    column = offset + 1 if last_newline < 0 else offset - last_newline
    return SourcePosition(offset=offset, line=line, column=column)


def _find_interpolation_end(template: str, start: int) -> int:
    quote: str | None = None
    escaped = False
    index = start
    while index < len(template) - 1:
        character = template[index]
        if quote is not None:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == quote:
                quote = None
            index += 1
            continue
        if character in ("'", '"'):
            quote = character
            index += 1
            continue
        if character == "}" and template[index + 1] == "}":
            return index
        index += 1
    return -1


def _format_template_value(value: Any, *, max_length: int) -> str:
    if value is None:
        return ""
    if type(value) is bool:
        return "true" if value else "false"
    if type(value) is str:
        rendered = value
    elif type(value) in (int, float):
        if type(value) is float and not math.isfinite(value):
            raise TypeEvaluationError(
                "Template interpolation cannot render a non-finite float"
            )
        rendered = str(value)
    elif type(value) in (list, tuple, dict):
        try:
            rendered = json.dumps(
                value,
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            )
        except (TypeError, ValueError) as exc:
            raise TypeEvaluationError(
                "Template interpolation cannot serialize collection value"
            ) from exc
    else:
        raise TypeEvaluationError(
            f"Template interpolation cannot render type {type_name(value)!r}"
        )
    if len(rendered) > max_length:
        raise ResultSizeError(
            f"Template value length {len(rendered)} exceeds limit {max_length}",
            details={"length": len(rendered), "limit": max_length},
        )
    return rendered


def render_template(
    template: str,
    context: Mapping[str, Any] | None = None,
    *,
    escape: bool | str | Callable[[str], str] = False,
    functions: FunctionRegistry | None = None,
    limits: EvaluatorLimits | None = None,
    missing_mode: MissingMode | str = MissingMode.STRICT,
    optimize: bool = True,
    max_interpolations: int = DEFAULT_MAX_TEMPLATE_INTERPOLATIONS,
) -> str:
    """Render ``{{ expression }}`` placeholders in a bounded text template.

    ``escape=True`` or ``escape='html'`` HTML-escapes each rendered value,
    ``escape='json'`` embeds the JSON representation of the raw value, and a
    callable receives and transforms the rendered string. Literal template
    text is never escaped.
    """

    if not isinstance(template, str):
        raise TypeError("template must be a string")
    if not isinstance(escape, (bool, str)) and not callable(escape):
        raise TypeError("escape must be a bool, 'html', 'json', or a callable")
    if isinstance(escape, str) and escape not in ("html", "json"):
        raise ValueError("escape string must be 'html' or 'json'")
    if type(max_interpolations) is not int or max_interpolations < 0:
        raise ValueError("max_interpolations must be a non-negative int")
    if functions is not None and not isinstance(functions, FunctionRegistry):
        raise TypeError("functions must be a FunctionRegistry instance")
    try:
        MissingMode(missing_mode)
    except ValueError as exc:
        raise ValueError("missing_mode must be 'strict' or 'lenient'") from exc
    if not isinstance(optimize, bool):
        raise TypeError("optimize must be a bool")

    active_limits = EvaluatorLimits() if limits is None else limits
    if not isinstance(active_limits, EvaluatorLimits):
        raise TypeError("limits must be an EvaluatorLimits instance")
    max_template_length = active_limits.max_input_length
    max_rendered_length = active_limits.function_limits.max_string_length
    if len(template) > max_template_length:
        raise TemplateError(
            f"Template length {len(template)} exceeds limit {max_template_length}",
            position=_template_position(template, max_template_length),
        )

    pieces: list[str] = []
    rendered_length = 0
    cursor = 0
    interpolation_count = 0
    while cursor < len(template):
        opening = template.find("{{", cursor)
        closing = template.find("}}", cursor)
        if closing >= 0 and (opening < 0 or closing < opening):
            raise TemplateError(
                "Unexpected closing '}}' in template",
                position=_template_position(template, closing),
            )
        if opening < 0:
            literal = template[cursor:]
            pieces.append(literal)
            rendered_length += len(literal)
            if rendered_length > max_rendered_length:
                raise ResultSizeError(
                    f"Rendered template length {rendered_length} exceeds limit "
                    f"{max_rendered_length}",
                    details={
                        "length": rendered_length,
                        "limit": max_rendered_length,
                    },
                )
            break

        literal = template[cursor:opening]
        pieces.append(literal)
        rendered_length += len(literal)
        if rendered_length > max_rendered_length:
            raise ResultSizeError(
                f"Rendered template length {rendered_length} exceeds limit "
                f"{max_rendered_length}",
                details={
                    "length": rendered_length,
                    "limit": max_rendered_length,
                },
            )
        interpolation_count += 1
        if interpolation_count > max_interpolations:
            raise TemplateError(
                f"Template interpolation count exceeds limit {max_interpolations}",
                position=_template_position(template, opening),
            )

        expression_start = opening + 2
        expression_end = _find_interpolation_end(template, expression_start)
        if expression_end < 0:
            raise TemplateError(
                "Unterminated template interpolation",
                position=_template_position(template, opening),
            )
        expression_source = template[expression_start:expression_end]
        if not expression_source.strip():
            raise TemplateError(
                "Template interpolation cannot be empty",
                position=_template_position(template, opening),
            )
        value = evaluate(
            expression_source,
            context,
            functions=functions,
            limits=active_limits,
            missing_mode=missing_mode,
            optimize=optimize,
        )
        if escape == "json":
            try:
                rendered = json.dumps(
                    value,
                    ensure_ascii=False,
                    separators=(",", ":"),
                    allow_nan=False,
                )
            except (TypeError, ValueError) as exc:
                raise TypeEvaluationError(
                    "Template interpolation cannot serialize value as JSON",
                    position=_template_position(template, opening),
                ) from exc
        else:
            rendered = _format_template_value(
                value,
                max_length=active_limits.function_limits.max_string_length,
            )
            if escape is True or escape == "html":
                rendered = html.escape(rendered, quote=True)
            elif callable(escape):
                rendered = escape(rendered)
                if not isinstance(rendered, str):
                    raise TemplateError(
                        "Template escape callable must return a string",
                        position=_template_position(template, opening),
                    )
        rendered_length += len(rendered)
        if rendered_length > max_rendered_length:
            raise ResultSizeError(
                f"Rendered template length {rendered_length} exceeds limit "
                f"{max_rendered_length}",
                details={
                    "length": rendered_length,
                    "limit": max_rendered_length,
                },
            )
        pieces.append(rendered)
        cursor = expression_end + 2

    return "".join(pieces)


__all__ = [
    "DEFAULT_MAX_TEMPLATE_INTERPOLATIONS",
    "DEFAULT_MAX_INTEGER_BITS",
    "DEFAULT_MAX_STEPS",
    "Evaluator",
    "EvaluatorLimits",
    "MissingMode",
    "evaluate",
    "evaluate_ast",
    "render_template",
]
