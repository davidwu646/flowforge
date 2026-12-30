"""Typed errors and source locations for the FlowForge expression engine."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ..domain.errors import FlowForgeError


@dataclass(frozen=True, slots=True)
class SourcePosition:
    """One-based line and column plus zero-based character offset in source."""

    offset: int
    line: int
    column: int

    @property
    def col(self) -> int:
        """Return the one-based column, matching common editor conventions."""

        return self.column

    def to_dict(self) -> dict[str, int]:
        """Return a JSON-compatible mapping representation."""

        return {"offset": self.offset, "line": self.line, "column": self.column}


class ExpressionError(FlowForgeError, ValueError):
    """Base class for all expression lexing, parsing, and evaluation errors."""

    code = "EXPRESSION_ERROR"

    def __init__(
        self,
        message: str,
        *,
        position: SourcePosition | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.position = position
        merged: dict[str, Any] = dict(details) if details is not None else {}
        if position is not None:
            merged.setdefault("position", position.to_dict())
            message = (
                f"{message} at line {position.line}, column {position.column}"
            )
        super().__init__(message, details=merged)


class LexError(ExpressionError):
    """Raised when source text cannot be tokenized safely or unambiguously."""

    code = "EXPRESSION_LEX_ERROR"

    def __init__(
        self,
        message: str,
        *,
        position: SourcePosition,
        character: str | None = None,
    ) -> None:
        self.character = character
        details: dict[str, Any] = {}
        if character is not None:
            details["character"] = character
        super().__init__(message, position=position, details=details)


class ParseError(ExpressionError):
    """Raised when a token stream does not form a valid expression."""

    code = "EXPRESSION_PARSE_ERROR"

    def __init__(
        self,
        message: str,
        *,
        position: SourcePosition,
        expected: tuple[str, ...] = (),
        found: str | None = None,
    ) -> None:
        self.expected = expected
        self.found = found
        details: dict[str, Any] = {
            "expected": list(expected),
            "found": found,
        }
        super().__init__(message, position=position, details=details)


class ParseLimitError(ParseError):
    """Raised when parsing exceeds configured depth or node-count limits."""

    code = "EXPRESSION_PARSE_LIMIT"


class EvaluationError(ExpressionError):
    """Base class for runtime failures while evaluating an expression."""

    code = "EXPRESSION_EVALUATION_ERROR"


class MissingVariableError(EvaluationError):
    """Raised in strict mode when a variable, key, or path does not exist."""

    code = "EXPRESSION_MISSING_VARIABLE"


class TypeEvaluationError(EvaluationError):
    """Raised when an operator or function receives an unsupported type."""

    code = "EXPRESSION_TYPE_ERROR"


class SandboxLimitError(EvaluationError):
    """Raised when evaluation exceeds a configured security limit."""

    code = "EXPRESSION_SANDBOX_LIMIT"


class StepLimitError(SandboxLimitError):
    """Raised when evaluation exceeds its operation budget."""

    code = "EXPRESSION_STEP_LIMIT"


class ResultSizeError(SandboxLimitError):
    """Raised when an intermediate or final result exceeds the size cap."""

    code = "EXPRESSION_RESULT_TOO_LARGE"


class FunctionError(EvaluationError):
    """Base class for registered-function dispatch and execution failures."""

    code = "EXPRESSION_FUNCTION_ERROR"


class UnknownFunctionError(FunctionError):
    """Raised when an expression calls a function that is not registered."""

    code = "EXPRESSION_UNKNOWN_FUNCTION"


class FunctionArityError(FunctionError):
    """Raised when a registered function receives the wrong argument count."""

    code = "EXPRESSION_FUNCTION_ARITY"


class FunctionTypeError(FunctionError, TypeEvaluationError):
    """Raised when a builtin function receives an argument of the wrong type."""

    code = "EXPRESSION_FUNCTION_TYPE"


class FunctionRegistrationError(ExpressionError):
    """Raised when a custom function name or declaration is invalid."""

    code = "EXPRESSION_FUNCTION_REGISTRATION"


class TemplateError(ExpressionError):
    """Raised when a template contains malformed interpolation syntax."""

    code = "EXPRESSION_TEMPLATE_ERROR"


__all__ = [
    "EvaluationError",
    "ExpressionError",
    "FunctionArityError",
    "FunctionError",
    "FunctionRegistrationError",
    "FunctionTypeError",
    "LexError",
    "MissingVariableError",
    "ParseError",
    "ParseLimitError",
    "ResultSizeError",
    "SandboxLimitError",
    "SourcePosition",
    "StepLimitError",
    "TemplateError",
    "TypeEvaluationError",
    "UnknownFunctionError",
]
