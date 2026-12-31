"""Structured errors for FlowForge full-text search."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any


class SearchError(Exception):
    """Base class for all search parsing, indexing, and service errors."""

    code = "SEARCH_ERROR"

    def __init__(
        self,
        message: str,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.message = message
        self.details: Mapping[str, Any] = MappingProxyType(
            dict(details) if details is not None else {}
        )
        super().__init__(message)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation of this error."""

        return {
            "code": self.code,
            "message": self.message,
            "details": dict(self.details),
        }


class SearchValidationError(SearchError, ValueError):
    """Raised when search input, configuration, or data is invalid."""

    code = "SEARCH_VALIDATION_ERROR"


class QuerySyntaxError(SearchValidationError):
    """Raised when a query expression contains a syntax error."""

    code = "SEARCH_QUERY_SYNTAX_ERROR"

    def __init__(
        self,
        message: str,
        *,
        position: int,
        query: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.position = position
        self.query = query
        payload = dict(details) if details is not None else {}
        payload.setdefault("position", position)
        if query is not None:
            payload.setdefault("query", query)
        super().__init__(message, details=payload)


class DuplicateDocumentError(SearchValidationError):
    """Raised when adding a document whose identifier already exists."""

    code = "SEARCH_DUPLICATE_DOCUMENT"

    def __init__(self, document_id: str) -> None:
        self.document_id = document_id
        super().__init__(
            f"Document {document_id!r} is already indexed",
            details={"document_id": document_id},
        )


class DocumentNotFoundError(SearchError, LookupError):
    """Raised when an index operation targets an unknown document."""

    code = "SEARCH_DOCUMENT_NOT_FOUND"

    def __init__(self, document_id: str) -> None:
        self.document_id = document_id
        super().__init__(
            f"Document {document_id!r} is not indexed",
            details={"document_id": document_id},
        )
