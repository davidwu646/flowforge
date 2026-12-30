"""Bounded recursive-descent parser and immutable AST for expressions."""

from __future__ import annotations

import json
import math
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, TypeAlias

from .errors import ParseError, ParseLimitError, SourcePosition
from .lexer import (
    DEFAULT_MAX_INPUT_LENGTH,
    DEFAULT_MAX_TOKEN_COUNT,
    Token,
    TokenType,
    tokenize,
)

DEFAULT_MAX_DEPTH = 128
DEFAULT_MAX_NODES = 4_096
MAX_CONSTANT_STRING_LENGTH = 10_000
MAX_CONSTANT_POWER_EXPONENT = 64
MAX_CONSTANT_INTEGER_BITS = 4_096


@dataclass(frozen=True, slots=True)
class Literal:
    """A literal integer, float, string, boolean, or null value."""

    value: int | float | str | bool | None
    position: SourcePosition


@dataclass(frozen=True, slots=True)
class Variable:
    """A root variable lookup by identifier."""

    name: str
    position: SourcePosition


@dataclass(frozen=True, slots=True)
class UnaryOp:
    """A prefix unary operation (``+``, ``-``, or ``not``)."""

    operator: str
    operand: Expression
    position: SourcePosition


@dataclass(frozen=True, slots=True)
class BinaryOp:
    """An infix binary operation, including short-circuit operators."""

    operator: str
    left: Expression
    right: Expression
    position: SourcePosition


@dataclass(frozen=True, slots=True)
class Ternary:
    """A right-associative conditional expression."""

    condition: Expression
    when_true: Expression
    when_false: Expression
    position: SourcePosition


@dataclass(frozen=True, slots=True)
class ListLiteral:
    """A list literal whose elements are evaluated left to right."""

    items: tuple[Expression, ...]
    position: SourcePosition


@dataclass(frozen=True, slots=True)
class AttributeAccess:
    """A safe mapping/list attribute lookup such as ``input.user``."""

    target: Expression
    name: str
    position: SourcePosition


@dataclass(frozen=True, slots=True)
class IndexAccess:
    """A safe sequence/mapping index lookup such as ``items[0]``."""

    target: Expression
    index: Expression
    position: SourcePosition


@dataclass(frozen=True, slots=True)
class Call:
    """A call to a registered function by bare name."""

    name: str
    arguments: tuple[Expression, ...]
    position: SourcePosition


Expression: TypeAlias = (
    Literal
    | Variable
    | UnaryOp
    | BinaryOp
    | Ternary
    | ListLiteral
    | AttributeAccess
    | IndexAccess
    | Call
)


@dataclass(frozen=True, slots=True)
class VariableReference:
    """A statically discovered variable path and its root identifier."""

    root: str
    path: str
    position: SourcePosition


_PRECEDENCE: dict[type[object], int] = {
    Ternary: 10,
    BinaryOp: 20,
    UnaryOp: 30,
    Literal: 90,
    Variable: 90,
    ListLiteral: 90,
    Call: 90,
    AttributeAccess: 90,
    IndexAccess: 90,
}

_BINARY_PRECEDENCE: dict[str, int] = {
    "??": 20,
    "or": 25,
    "and": 35,
    "==": 45,
    "!=": 45,
    "<": 45,
    "<=": 45,
    ">": 45,
    ">=": 45,
    "in": 45,
    "not in": 45,
    "+": 55,
    "-": 55,
    "*": 65,
    "/": 65,
    "//": 65,
    "%": 65,
    "**": 75,
}

_COMPARISON_TOKENS: dict[TokenType, str] = {
    TokenType.EQ: "==",
    TokenType.NE: "!=",
    TokenType.LT: "<",
    TokenType.LE: "<=",
    TokenType.GT: ">",
    TokenType.GE: ">=",
    TokenType.IN: "in",
}

_TOKEN_LABELS: dict[TokenType, str] = {
    TokenType.RPAREN: "')'",
    TokenType.RBRACKET: "']'",
    TokenType.COLON: "':'",
    TokenType.IDENTIFIER: "identifier",
    TokenType.EOF: "end of input",
}


class Parser:
    """Parse a bounded token stream into an immutable AST."""

    __slots__ = (
        "_tokens",
        "_index",
        "_max_depth",
        "_max_nodes",
        "_node_count",
        "_nesting",
    )

    def __init__(
        self,
        tokens: list[Token],
        *,
        max_depth: int = DEFAULT_MAX_DEPTH,
        max_nodes: int = DEFAULT_MAX_NODES,
    ) -> None:
        if not tokens or tokens[-1].type is not TokenType.EOF:
            raise ValueError("Token stream must end with EOF")
        if max_depth < 1:
            raise ValueError("max_depth must be at least 1")
        if max_nodes < 1:
            raise ValueError("max_nodes must be at least 1")
        self._tokens = tokens
        self._index = 0
        self._max_depth = max_depth
        self._max_nodes = max_nodes
        self._node_count = 0
        self._nesting = 0

    def parse(self) -> Expression:
        """Parse exactly one expression and verify its AST depth."""

        expression = self._parse_expression()
        if not self._check(TokenType.EOF):
            token = self._current()
            raise ParseError(
                f"Unexpected token {self._describe(token)} after expression",
                position=token.position,
                expected=("end of input",),
                found=self._describe(token),
            )
        self._validate_ast_depth(expression)
        return expression

    def _current(self) -> Token:
        return self._tokens[self._index]

    def _previous(self) -> Token:
        return self._tokens[self._index - 1]

    def _check(self, token_type: TokenType) -> bool:
        return self._current().type is token_type

    def _match(self, *token_types: TokenType) -> Token | None:
        if self._current().type in token_types:
            return self._advance()
        return None

    def _advance(self) -> Token:
        token = self._current()
        if token.type is not TokenType.EOF:
            self._index += 1
        return token

    def _expect(self, token_type: TokenType, description: str) -> Token:
        if self._check(token_type):
            return self._advance()
        token = self._current()
        raise ParseError(
            f"Expected {description}, found {self._describe(token)}",
            position=token.position,
            expected=(description,),
            found=self._describe(token),
        )

    @staticmethod
    def _describe(token: Token) -> str:
        if token.type is TokenType.EOF:
            return "end of input"
        if token.lexeme:
            return repr(token.lexeme)
        return token.type.value

    def _new_node(self, node: Expression, token: Token) -> Expression:
        self._node_count += 1
        if self._node_count > self._max_nodes:
            raise ParseLimitError(
                f"AST node count exceeds limit {self._max_nodes}",
                position=token.position,
                expected=(f"at most {self._max_nodes} nodes",),
                found="node limit exceeded",
            )
        return node

    def _enter_nesting(self, token: Token) -> None:
        self._nesting += 1
        if self._nesting > self._max_depth:
            raise ParseLimitError(
                f"Expression nesting exceeds limit {self._max_depth}",
                position=token.position,
                expected=(f"nesting depth at most {self._max_depth}",),
                found="nesting limit exceeded",
            )

    def _leave_nesting(self) -> None:
        self._nesting -= 1

    def _parse_expression(self) -> Expression:
        return self._parse_ternary()

    def _parse_ternary(self) -> Expression:
        condition = self._parse_coalesce()
        question = self._match(TokenType.QUESTION)
        if question is None:
            return condition
        self._enter_nesting(question)
        try:
            when_true = self._parse_expression()
            self._expect(TokenType.COLON, "':'")
            when_false = self._parse_ternary()
        finally:
            self._leave_nesting()
        return self._new_node(
            Ternary(condition, when_true, when_false, question.position),
            question,
        )

    def _parse_coalesce(self) -> Expression:
        expression = self._parse_or()
        while (operator := self._match(TokenType.COALESCE)) is not None:
            right = self._parse_or()
            expression = self._new_node(
                BinaryOp("??", expression, right, operator.position),
                operator,
            )
        return expression

    def _parse_or(self) -> Expression:
        expression = self._parse_and()
        while (operator := self._match(TokenType.OR)) is not None:
            right = self._parse_and()
            expression = self._new_node(
                BinaryOp("or", expression, right, operator.position),
                operator,
            )
        return expression

    def _parse_and(self) -> Expression:
        expression = self._parse_not()
        while (operator := self._match(TokenType.AND)) is not None:
            right = self._parse_not()
            expression = self._new_node(
                BinaryOp("and", expression, right, operator.position),
                operator,
            )
        return expression

    def _parse_not(self) -> Expression:
        operator = self._match(TokenType.NOT)
        if operator is None:
            return self._parse_comparison()
        self._enter_nesting(operator)
        try:
            operand = self._parse_not()
        finally:
            self._leave_nesting()
        return self._new_node(
            UnaryOp("not", operand, operator.position),
            operator,
        )

    def _parse_comparison(self) -> Expression:
        expression = self._parse_additive()
        while True:
            operator = self._match(*_COMPARISON_TOKENS)
            operator_name: str | None = None
            if operator is not None:
                operator_name = _COMPARISON_TOKENS[operator.type]
            elif self._check(TokenType.NOT) and self._peek(1).type is TokenType.IN:
                operator = self._advance()
                self._advance()
                operator_name = "not in"
            if operator is None or operator_name is None:
                break
            right = self._parse_additive()
            expression = self._new_node(
                BinaryOp(operator_name, expression, right, operator.position),
                operator,
            )
        return expression

    def _parse_additive(self) -> Expression:
        expression = self._parse_multiplicative()
        while (operator := self._match(TokenType.PLUS, TokenType.MINUS)) is not None:
            right = self._parse_multiplicative()
            expression = self._new_node(
                BinaryOp(operator.lexeme, expression, right, operator.position),
                operator,
            )
        return expression

    def _parse_multiplicative(self) -> Expression:
        expression = self._parse_unary()
        while (
            operator := self._match(
                TokenType.STAR,
                TokenType.SLASH,
                TokenType.FLOOR_DIV,
                TokenType.PERCENT,
            )
        ) is not None:
            right = self._parse_unary()
            expression = self._new_node(
                BinaryOp(operator.lexeme, expression, right, operator.position),
                operator,
            )
        return expression

    def _parse_unary(self) -> Expression:
        operator = self._match(TokenType.PLUS, TokenType.MINUS)
        if operator is None:
            return self._parse_power()
        self._enter_nesting(operator)
        try:
            operand = self._parse_unary()
        finally:
            self._leave_nesting()
        return self._new_node(
            UnaryOp(operator.lexeme, operand, operator.position),
            operator,
        )

    def _parse_power(self) -> Expression:
        left = self._parse_postfix()
        operator = self._match(TokenType.POWER)
        if operator is None:
            return left
        self._enter_nesting(operator)
        try:
            right = self._parse_unary()
        finally:
            self._leave_nesting()
        return self._new_node(
            BinaryOp("**", left, right, operator.position),
            operator,
        )

    def _parse_postfix(self) -> Expression:
        expression = self._parse_primary()
        while True:
            if (dot := self._match(TokenType.DOT)) is not None:
                name = self._expect(TokenType.IDENTIFIER, "identifier")
                expression = self._new_node(
                    AttributeAccess(expression, str(name.value), dot.position),
                    dot,
                )
                continue
            if (bracket := self._match(TokenType.LBRACKET)) is not None:
                self._enter_nesting(bracket)
                try:
                    index = self._parse_expression()
                    self._expect(TokenType.RBRACKET, "']'")
                finally:
                    self._leave_nesting()
                expression = self._new_node(
                    IndexAccess(expression, index, bracket.position),
                    bracket,
                )
                continue
            return expression

    def _parse_primary(self) -> Expression:
        token = self._current()
        if token.type in (TokenType.NUMBER, TokenType.STRING):
            self._advance()
            return self._new_node(Literal(token.value, token.position), token)
        if token.type is TokenType.TRUE:
            self._advance()
            return self._new_node(Literal(True, token.position), token)
        if token.type is TokenType.FALSE:
            self._advance()
            return self._new_node(Literal(False, token.position), token)
        if token.type is TokenType.NULL:
            self._advance()
            return self._new_node(Literal(None, token.position), token)
        if token.type is TokenType.IDENTIFIER:
            self._advance()
            if self._match(TokenType.LPAREN) is not None:
                return self._parse_call(token)
            return self._new_node(Variable(str(token.value), token.position), token)
        if token.type is TokenType.LPAREN:
            self._advance()
            self._enter_nesting(token)
            try:
                expression = self._parse_expression()
                self._expect(TokenType.RPAREN, "')'")
            finally:
                self._leave_nesting()
            return expression
        if token.type is TokenType.LBRACKET:
            self._advance()
            return self._parse_list(token)
        raise ParseError(
            f"Expected expression, found {self._describe(token)}",
            position=token.position,
            expected=("expression",),
            found=self._describe(token),
        )

    def _parse_call(self, name_token: Token) -> Expression:
        self._enter_nesting(name_token)
        try:
            arguments: list[Expression] = []
            if not self._check(TokenType.RPAREN):
                while True:
                    arguments.append(self._parse_expression())
                    if self._match(TokenType.COMMA) is None:
                        break
                    if self._check(TokenType.RPAREN):
                        break
            self._expect(TokenType.RPAREN, "')'")
        finally:
            self._leave_nesting()
        return self._new_node(
            Call(str(name_token.value), tuple(arguments), name_token.position),
            name_token,
        )

    def _parse_list(self, bracket: Token) -> Expression:
        self._enter_nesting(bracket)
        try:
            items: list[Expression] = []
            if not self._check(TokenType.RBRACKET):
                while True:
                    items.append(self._parse_expression())
                    if self._match(TokenType.COMMA) is None:
                        break
                    if self._check(TokenType.RBRACKET):
                        break
            self._expect(TokenType.RBRACKET, "']'")
        finally:
            self._leave_nesting()
        return self._new_node(ListLiteral(tuple(items), bracket.position), bracket)

    def _peek(self, distance: int) -> Token:
        index = min(self._index + distance, len(self._tokens) - 1)
        return self._tokens[index]

    def _validate_ast_depth(self, root: Expression) -> None:
        stack: list[tuple[Expression, int]] = [(root, 1)]
        while stack:
            node, depth = stack.pop()
            if depth > self._max_depth:
                raise ParseLimitError(
                    f"AST depth exceeds limit {self._max_depth}",
                    position=node.position,
                    expected=(f"depth at most {self._max_depth}",),
                    found="depth limit exceeded",
                )
            for child in iter_child_nodes(node):
                stack.append((child, depth + 1))


def parse(
    source: str,
    *,
    max_input_length: int = DEFAULT_MAX_INPUT_LENGTH,
    max_token_count: int = DEFAULT_MAX_TOKEN_COUNT,
    max_depth: int = DEFAULT_MAX_DEPTH,
    max_nodes: int = DEFAULT_MAX_NODES,
) -> Expression:
    """Tokenize and parse one expression under explicit resource limits."""

    tokens = tokenize(
        source,
        max_input_length=max_input_length,
        max_token_count=max_token_count,
    )
    return Parser(tokens, max_depth=max_depth, max_nodes=max_nodes).parse()


def iter_child_nodes(node: Expression) -> Iterator[Expression]:
    """Yield direct AST children in source order."""

    if isinstance(node, UnaryOp):
        yield node.operand
    elif isinstance(node, BinaryOp):
        yield node.left
        yield node.right
    elif isinstance(node, Ternary):
        yield node.condition
        yield node.when_true
        yield node.when_false
    elif isinstance(node, ListLiteral):
        yield from node.items
    elif isinstance(node, AttributeAccess):
        yield node.target
    elif isinstance(node, IndexAccess):
        yield node.target
        yield node.index
    elif isinstance(node, Call):
        yield from node.arguments


def walk(node: Expression) -> Iterator[Expression]:
    """Yield every AST node in pre-order."""

    stack: list[Expression] = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(tuple(iter_child_nodes(current))))


def _node_precedence(node: Expression) -> int:
    if isinstance(node, BinaryOp):
        return _BINARY_PRECEDENCE[node.operator]
    if isinstance(node, UnaryOp):
        return 30 if node.operator == "not" else 70
    return _PRECEDENCE[type(node)]


def _quote_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _format_node(node: Expression, parent_precedence: int = 0) -> str:
    precedence = _node_precedence(node)
    if isinstance(node, Literal):
        if isinstance(node.value, str):
            rendered = _quote_string(node.value)
        elif node.value is True:
            rendered = "true"
        elif node.value is False:
            rendered = "false"
        elif node.value is None:
            rendered = "null"
        elif isinstance(node.value, float):
            rendered = repr(node.value)
        else:
            rendered = str(node.value)
    elif isinstance(node, Variable):
        rendered = node.name
    elif isinstance(node, UnaryOp):
        if node.operator == "not":
            operand = _format_node(node.operand, 45)
            rendered = f"not {operand}"
        else:
            operand = _format_node(node.operand, precedence)
            rendered = f"{node.operator}{operand}"
    elif isinstance(node, BinaryOp):
        right_associative = node.operator == "**"
        left = _format_node(node.left)
        if _node_precedence(node.left) < precedence or (
            right_associative and _node_precedence(node.left) == precedence
        ):
            left = f"({left})"
        right = _format_node(node.right)
        if _node_precedence(node.right) < precedence or (
            not right_associative and _node_precedence(node.right) == precedence
        ):
            right = f"({right})"
        rendered = f"{left} {node.operator} {right}"
    elif isinstance(node, Ternary):
        condition = _format_node(node.condition)
        if _node_precedence(node.condition) <= precedence:
            condition = f"({condition})"
        when_true = _format_node(node.when_true)
        when_false = _format_node(node.when_false)
        rendered = f"{condition} ? {when_true} : {when_false}"
    elif isinstance(node, ListLiteral):
        rendered = "[" + ", ".join(_format_node(item) for item in node.items) + "]"
    elif isinstance(node, AttributeAccess):
        target = _format_node(node.target)
        if _node_precedence(node.target) < precedence:
            target = f"({target})"
        rendered = f"{target}.{node.name}"
    elif isinstance(node, IndexAccess):
        target = _format_node(node.target)
        if _node_precedence(node.target) < precedence:
            target = f"({target})"
        rendered = f"{target}[{_format_node(node.index)}]"
    else:
        arguments = ", ".join(_format_node(argument) for argument in node.arguments)
        rendered = f"{node.name}({arguments})"

    if precedence < parent_precedence:
        return f"({rendered})"
    return rendered


def to_source(node: Expression) -> str:
    """Render an AST back to a precedence-safe, parseable expression."""

    return _format_node(node)


def _chain_reference(node: Expression) -> tuple[str, str] | None:
    if isinstance(node, Variable):
        return node.name, node.name
    if isinstance(node, AttributeAccess):
        inner = _chain_reference(node.target)
        if inner is None:
            return None
        return inner[0], f"{inner[1]}.{node.name}"
    if isinstance(node, IndexAccess):
        inner = _chain_reference(node.target)
        if inner is None:
            return None
        return inner[0], f"{inner[1]}[{to_source(node.index)}]"
    return None


def collect_variable_references(node: Expression) -> tuple[VariableReference, ...]:
    """Collect maximal variable paths and variable expressions inside indices.

    Function names are not variables. Dynamic index expressions are traversed
    and reported independently, while the enclosing path includes their
    rendered source text.
    """

    references: list[VariableReference] = []

    def visit(current: Expression) -> None:
        if isinstance(current, Variable):
            references.append(
                VariableReference(current.name, current.name, current.position)
            )
            return
        if isinstance(current, (AttributeAccess, IndexAccess)):
            chain = _chain_reference(current)
            if chain is not None:
                root, path = chain
                references.append(
                    VariableReference(root, path, current.position)
                )
                index_expressions: list[Expression] = []
                cursor: Expression = current
                while isinstance(cursor, (AttributeAccess, IndexAccess)):
                    if isinstance(cursor, IndexAccess):
                        index_expressions.append(cursor.index)
                        cursor = cursor.target
                    else:
                        cursor = cursor.target
                for index_expression in reversed(index_expressions):
                    visit(index_expression)
                return
        for child in iter_child_nodes(current):
            visit(child)

    visit(node)
    return tuple(references)


def collect_variable_roots(node: Expression) -> frozenset[str]:
    """Return the unique root variable names referenced by ``node``."""

    return frozenset(reference.root for reference in collect_variable_references(node))


def collect_variable_paths(node: Expression) -> frozenset[str]:
    """Return the unique rendered variable paths referenced by ``node``."""

    return frozenset(reference.path for reference in collect_variable_references(node))


collect_variables = collect_variable_references


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _literal_value(node: Expression) -> tuple[bool, Any]:
    if isinstance(node, Literal):
        return True, node.value
    return False, None


def _constant_equal(left: Any, right: Any) -> bool:
    if _is_number(left) and _is_number(right):
        return left == right
    if type(left) is not type(right):
        return False
    return bool(left == right)


def _safe_power(
    base: int | float,
    exponent: int | float,
    *,
    max_power_exponent: int,
    max_integer_bits: int,
) -> int | float | None:
    if not _is_number(base) or not _is_number(exponent):
        return None
    if abs(exponent) > max_power_exponent:
        return None
    if isinstance(exponent, int):
        if isinstance(base, int) and exponent > 0 and abs(base) > 1:
            estimated_bits = max(1, abs(base).bit_length()) * exponent
            if estimated_bits > max_integer_bits:
                return None
    elif not math.isfinite(exponent):
        return None
    try:
        result = base**exponent
    except (OverflowError, ValueError, ZeroDivisionError):
        return None
    if isinstance(result, complex):
        return None
    if isinstance(result, int) and result.bit_length() > max_integer_bits:
        return None
    if isinstance(result, float) and not math.isfinite(result):
        return None
    return result


def _fold_binary(
    operator: str,
    left: Any,
    right: Any,
    *,
    max_string_length: int,
    max_integer_bits: int,
    max_power_exponent: int,
) -> tuple[bool, Any]:
    if operator == "+":
        if _is_number(left) and _is_number(right):
            result = left + right
        elif isinstance(left, str) and isinstance(right, str):
            if len(left) + len(right) > max_string_length:
                return False, None
            result = left + right
        else:
            return False, None
    elif operator in ("-", "*"):
        if not (_is_number(left) and _is_number(right)):
            return False, None
        try:
            result = left - right if operator == "-" else left * right
        except (OverflowError, ZeroDivisionError):
            return False, None
    elif operator in ("/", "//", "%"):
        if not (_is_number(left) and _is_number(right)) or right == 0:
            return False, None
        try:
            if operator == "/":
                result = left / right
            elif operator == "//":
                result = left // right
            else:
                result = left % right
        except (OverflowError, ZeroDivisionError):
            return False, None
    elif operator == "**":
        result = _safe_power(
            left,
            right,
            max_power_exponent=max_power_exponent,
            max_integer_bits=max_integer_bits,
        )
        if result is None:
            return False, None
    elif operator == "==":
        return True, _constant_equal(left, right)
    elif operator == "!=":
        return True, not _constant_equal(left, right)
    elif operator in ("<", "<=", ">", ">="):
        if not ((_is_number(left) and _is_number(right)) or (isinstance(left, str) and isinstance(right, str))):
            return False, None
        if operator == "<":
            result = left < right
        elif operator == "<=":
            result = left <= right
        elif operator == ">":
            result = left > right
        else:
            result = left >= right
    elif operator in ("in", "not in"):
        if isinstance(right, str) and isinstance(left, str):
            matched = left in right
        elif isinstance(right, list):
            matched = any(_constant_equal(item, left) for item in right)
        else:
            return False, None
        return True, matched if operator == "in" else not matched
    else:
        return False, None

    if isinstance(result, int) and result.bit_length() > max_integer_bits:
        return False, None
    if isinstance(result, float) and not math.isfinite(result):
        return False, None
    return True, result


def _fold_constants(
    node: Expression,
    max_string_length: int,
    max_integer_bits: int,
    max_power_exponent: int,
) -> Expression:
    if isinstance(node, Literal):
        return node
    if isinstance(node, Variable):
        return node
    if isinstance(node, AttributeAccess):
        target = _fold_constants(
            node.target,
            max_string_length,
            max_integer_bits,
            max_power_exponent,
        )
        if target is node.target:
            return node
        return AttributeAccess(target, node.name, node.position)
    if isinstance(node, IndexAccess):
        target = _fold_constants(
            node.target,
            max_string_length,
            max_integer_bits,
            max_power_exponent,
        )
        index = _fold_constants(
            node.index,
            max_string_length,
            max_integer_bits,
            max_power_exponent,
        )
        if target is node.target and index is node.index:
            return node
        return IndexAccess(target, index, node.position)
    if isinstance(node, ListLiteral):
        items = tuple(
            _fold_constants(
                item,
                max_string_length,
                max_integer_bits,
                max_power_exponent,
            )
            for item in node.items
        )
        if all(new is old for new, old in zip(items, node.items, strict=True)):
            return node
        return ListLiteral(items, node.position)
    if isinstance(node, Call):
        arguments = tuple(
            _fold_constants(
                argument,
                max_string_length,
                max_integer_bits,
                max_power_exponent,
            )
            for argument in node.arguments
        )
        if all(new is old for new, old in zip(arguments, node.arguments, strict=True)):
            return node
        return Call(node.name, arguments, node.position)
    if isinstance(node, UnaryOp):
        operand = _fold_constants(
            node.operand,
            max_string_length,
            max_integer_bits,
            max_power_exponent,
        )
        known, value = _literal_value(operand)
        if known:
            if node.operator == "not":
                return Literal(not bool(value), node.position)
            if _is_number(value):
                result = value if node.operator == "+" else -value
                if isinstance(result, float) and not math.isfinite(result):
                    return UnaryOp(node.operator, operand, node.position)
                if isinstance(result, int) and result.bit_length() > max_integer_bits:
                    return UnaryOp(node.operator, operand, node.position)
                return Literal(result, node.position)
        if operand is node.operand:
            return node
        return UnaryOp(node.operator, operand, node.position)
    if isinstance(node, Ternary):
        condition = _fold_constants(
            node.condition,
            max_string_length,
            max_integer_bits,
            max_power_exponent,
        )
        known, value = _literal_value(condition)
        if known:
            return _fold_constants(
                node.when_true if bool(value) else node.when_false,
                max_string_length,
                max_integer_bits,
                max_power_exponent,
            )
        when_true = _fold_constants(
            node.when_true,
            max_string_length,
            max_integer_bits,
            max_power_exponent,
        )
        when_false = _fold_constants(
            node.when_false,
            max_string_length,
            max_integer_bits,
            max_power_exponent,
        )
        if (
            condition is node.condition
            and when_true is node.when_true
            and when_false is node.when_false
        ):
            return node
        return Ternary(condition, when_true, when_false, node.position)
    if isinstance(node, BinaryOp):
        left = _fold_constants(
            node.left,
            max_string_length,
            max_integer_bits,
            max_power_exponent,
        )
        if node.operator == "and":
            left_known, left_value = _literal_value(left)
            if left_known:
                if not bool(left_value):
                    return Literal(False, node.position)
                right = _fold_constants(
                    node.right,
                    max_string_length,
                    max_integer_bits,
                    max_power_exponent,
                )
                right_known, right_value = _literal_value(right)
                if right_known:
                    return Literal(bool(right_value), node.position)
                if left is node.left and right is node.right:
                    return node
                return BinaryOp("and", left, right, node.position)
        elif node.operator == "or":
            left_known, left_value = _literal_value(left)
            if left_known:
                if bool(left_value):
                    return Literal(True, node.position)
                right = _fold_constants(
                    node.right,
                    max_string_length,
                    max_integer_bits,
                    max_power_exponent,
                )
                right_known, right_value = _literal_value(right)
                if right_known:
                    return Literal(bool(right_value), node.position)
                if left is node.left and right is node.right:
                    return node
                return BinaryOp("or", left, right, node.position)
        elif node.operator == "??":
            left_known, left_value = _literal_value(left)
            if left_known:
                if left_value is not None:
                    return left
                return _fold_constants(
                    node.right,
                    max_string_length,
                    max_integer_bits,
                    max_power_exponent,
                )

        right = _fold_constants(
            node.right,
            max_string_length,
            max_integer_bits,
            max_power_exponent,
        )
        left_known, left_value = _literal_value(left)
        right_known, right_value = _literal_value(right)
        if left_known and right_known:
            folded, value = _fold_binary(
                node.operator,
                left_value,
                right_value,
                max_string_length=max_string_length,
                max_integer_bits=max_integer_bits,
                max_power_exponent=max_power_exponent,
            )
            if folded:
                return Literal(value, node.position)
        if left is node.left and right is node.right:
            return node
        return BinaryOp(node.operator, left, right, node.position)
    return node


def fold_constants(
    node: Expression,
    *,
    max_string_length: int = MAX_CONSTANT_STRING_LENGTH,
    max_integer_bits: int = MAX_CONSTANT_INTEGER_BITS,
    max_power_exponent: int = MAX_CONSTANT_POWER_EXPONENT,
) -> Expression:
    """Fold safe, side-effect-free literal subtrees without calling functions.

    Operations that could overflow, allocate excessively, divide by zero, or
    depend on runtime type errors are deliberately left for the evaluator.
    Optional resource caps let callers align folding with evaluation limits.
    """
    if max_string_length < 0:
        raise ValueError("max_string_length must be non-negative")
    if max_integer_bits < 1:
        raise ValueError("max_integer_bits must be at least 1")
    if max_power_exponent < 0:
        raise ValueError("max_power_exponent must be non-negative")
    return _fold_constants(
        node,
        max_string_length,
        max_integer_bits,
        max_power_exponent,
    )


__all__ = [
    "AttributeAccess",
    "BinaryOp",
    "Call",
    "DEFAULT_MAX_DEPTH",
    "DEFAULT_MAX_NODES",
    "Expression",
    "IndexAccess",
    "ListLiteral",
    "Literal",
    "MAX_CONSTANT_INTEGER_BITS",
    "MAX_CONSTANT_POWER_EXPONENT",
    "MAX_CONSTANT_STRING_LENGTH",
    "ParseError",
    "Parser",
    "Ternary",
    "UnaryOp",
    "Variable",
    "VariableReference",
    "collect_variable_paths",
    "collect_variable_references",
    "collect_variable_roots",
    "collect_variables",
    "fold_constants",
    "iter_child_nodes",
    "parse",
    "to_source",
    "walk",
]
