"""Structured errors for FlowForge API query support."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..domain.errors import FlowForgeError


class QueryError(FlowForgeError):
    """Base class for query parsing, validation, and pagination errors."""

    code = "QUERY_ERROR"

    def __init__(
        self,
        message: str,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message, details=details)


class FilterError(QueryError):
    """Base class for filter DSL errors."""

    code = "QUERY_FILTER_ERROR"


class FilterSyntaxError(FilterError):
    """Raised when a filter expression is syntactically malformed."""

    code = "QUERY_FILTER_SYNTAX_ERROR"


class FilterValidationError(FilterError):
    """Raised when a filter violates schema, operator, or value limits."""

    code = "QUERY_FILTER_VALIDATION_ERROR"


class SortError(QueryError):
    """Base class for sort specification errors."""

    code = "QUERY_SORT_ERROR"


class SortSyntaxError(SortError):
    """Raised when a sort specification is syntactically malformed."""

    code = "QUERY_SORT_SYNTAX_ERROR"


class SortValidationError(SortError):
    """Raised when a sort violates allowlist or option limits."""

    code = "QUERY_SORT_VALIDATION_ERROR"


class PaginationError(QueryError):
    """Base class for pagination and cursor errors."""

    code = "QUERY_PAGINATION_ERROR"


class PaginationValidationError(PaginationError):
    """Raised when pagination arguments or records are invalid."""

    code = "QUERY_PAGINATION_VALIDATION_ERROR"


class CursorError(PaginationError):
    """Base class for opaque cursor failures."""

    code = "QUERY_CURSOR_ERROR"


class CursorValidationError(CursorError):
    """Raised when a cursor token, payload, or codec configuration is invalid."""

    code = "QUERY_CURSOR_VALIDATION_ERROR"


class CursorTamperError(CursorError):
    """Raised when cursor authentication fails."""

    code = "QUERY_CURSOR_TAMPERED"


class CursorExpiredError(CursorError):
    """Raised when a cursor has passed its signed expiry timestamp."""

    code = "QUERY_CURSOR_EXPIRED"


class CursorMismatchError(CursorError):
    """Raised when a cursor belongs to a different filter, sort, or direction."""

    code = "QUERY_CURSOR_MISMATCH"


__all__ = [
    "CursorError",
    "CursorExpiredError",
    "CursorMismatchError",
    "CursorTamperError",
    "CursorValidationError",
    "FilterError",
    "FilterSyntaxError",
    "FilterValidationError",
    "PaginationError",
    "PaginationValidationError",
    "QueryError",
    "SortError",
    "SortSyntaxError",
    "SortValidationError",
]
