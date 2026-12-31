"""In-memory inverted index with BM25 scoring, filters, and highlighting."""

from __future__ import annotations

import html
import json
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from enum import StrEnum
from types import MappingProxyType
from typing import Any, overload

from .errors import (
    DocumentNotFoundError,
    DuplicateDocumentError,
    SearchValidationError,
)
from .tokenizer import (
    AndQuery,
    FieldQuery,
    MatchAllQuery,
    NoMatchQuery,
    NotQuery,
    OrQuery,
    PhraseQuery,
    QueryNode,
    TermQuery,
    Token,
    WildcardQuery,
    normalize_stop_words,
    parse_query,
    stem_word,
    tokenize,
)

INDEX_FORMAT_VERSION = 1
DEFAULT_K1 = 1.2
DEFAULT_B = 0.75
DEFAULT_MAX_WILDCARD_EXPANSIONS = 100
DEFAULT_MAX_PAGE_SIZE = 1000
DEFAULT_PAGE_SIZE = 20
DEFAULT_FIELD_WEIGHTS: dict[str, float] = {
    "title": 3.0,
    "tags": 2.0,
    "body": 1.0,
}
DEFAULT_SEARCHABLE_FIELDS = tuple(DEFAULT_FIELD_WEIGHTS)

_FILTER_ALIASES = {
    "=": "eq",
    "==": "eq",
    "eq": "eq",
    "!=": "ne",
    "<>": "ne",
    "ne": "ne",
    ">": "gt",
    "gt": "gt",
    ">=": "gte",
    "gte": "gte",
    "<": "lt",
    "lt": "lt",
    "<=": "lte",
    "lte": "lte",
    "in": "in",
    "nin": "nin",
    "notin": "nin",
    "between": "between",
    "contains": "contains",
}
_MISSING = object()


def _utc_timestamp(value: datetime | date) -> float:
    if isinstance(value, datetime):
        moment = value
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.timestamp()
    return datetime(
        value.year,
        value.month,
        value.day,
        tzinfo=timezone.utc,
    ).timestamp()


def coerce_timestamp(value: Any) -> float | None:
    """Convert supported timestamp values to UTC epoch seconds."""

    if value is None:
        return None
    if isinstance(value, bool):
        raise SearchValidationError(
            "timestamp must be a date, datetime, number, or ISO-8601 string",
            details={"value": repr(value)},
        )
    if isinstance(value, (datetime, date)):
        return _utc_timestamp(value)
    if isinstance(value, (int, float)):
        numeric = float(value)
        if not math.isfinite(numeric):
            raise SearchValidationError(
                "timestamp must be finite",
                details={"value": repr(value)},
            )
        return numeric
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            return _utc_timestamp(datetime.fromisoformat(text))
        except ValueError:
            try:
                return _utc_timestamp(date.fromisoformat(text))
            except ValueError as exc:
                raise SearchValidationError(
                    f"Invalid timestamp {value!r}",
                    details={"value": value},
                ) from exc
    raise SearchValidationError(
        "timestamp must be a date, datetime, number, or ISO-8601 string",
        details={"value": repr(value)},
    )


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_json_safe(item) for item in value), key=repr)
    return str(value)


def _field_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        keys = sorted((str(key) for key in value), key=str)
        return " ".join(keys)
    if isinstance(value, (set, frozenset)):
        return " ".join(sorted((str(item) for item in value), key=str))
    if isinstance(value, (list, tuple)):
        return " ".join(_field_text(item) for item in value if item is not None)
    return str(value)


def _normalize_operator(operator: str | "FilterOperator") -> "FilterOperator":
    if isinstance(operator, FilterOperator):
        return operator
    if not isinstance(operator, str):
        raise SearchValidationError("filter operator must be a string")
    key = operator.strip().lower().lstrip("$")
    normalized = _FILTER_ALIASES.get(key)
    if normalized is None:
        raise SearchValidationError(f"Unsupported filter operator {operator!r}")
    return FilterOperator(normalized)


class FilterOperator(StrEnum):
    """Operators supported by field filters."""

    EQ = "eq"
    NE = "ne"
    GT = "gt"
    GTE = "gte"
    LT = "lt"
    LTE = "lte"
    IN = "in"
    NIN = "nin"
    BETWEEN = "between"
    CONTAINS = "contains"


@dataclass(frozen=True, slots=True)
class FieldFilter:
    """A single field equality, range, set, or containment predicate."""

    field: str
    value: Any
    operator: FilterOperator | str = FilterOperator.EQ

    def __post_init__(self) -> None:
        if not isinstance(self.field, str) or not self.field.strip():
            raise SearchValidationError("filter field must be a non-empty string")
        object.__setattr__(self, "field", self.field.strip())
        normalized = _normalize_operator(self.operator)
        object.__setattr__(self, "operator", normalized)
        if normalized is FilterOperator.BETWEEN:
            if (
                isinstance(self.value, (str, bytes))
                or not isinstance(self.value, Sequence)
                or len(self.value) != 2
            ):
                raise SearchValidationError(
                    "between filters require a two-item range",
                    details={"field": self.field},
                )

    @classmethod
    def eq(cls, field: str, value: Any) -> "FieldFilter":
        return cls(field, value, FilterOperator.EQ)

    @classmethod
    def ne(cls, field: str, value: Any) -> "FieldFilter":
        return cls(field, value, FilterOperator.NE)

    @classmethod
    def gte(cls, field: str, value: Any) -> "FieldFilter":
        return cls(field, value, FilterOperator.GTE)

    @classmethod
    def between(cls, field: str, low: Any, high: Any) -> "FieldFilter":
        return cls(field, (low, high), FilterOperator.BETWEEN)


Filter = FieldFilter


@dataclass(frozen=True, slots=True)
class SearchDocument:
    """A document supplied to or retrieved from an inverted index."""

    id: str
    fields: Mapping[str, Any] = field(default_factory=dict)
    timestamp: float | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not self.id.strip():
            raise SearchValidationError("document id must be a non-empty string")
        if not isinstance(self.fields, Mapping):
            raise SearchValidationError("document fields must be a mapping")
        object.__setattr__(self, "fields", MappingProxyType(dict(self.fields)))
        object.__setattr__(self, "timestamp", coerce_timestamp(self.timestamp))

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "fields": _json_safe(dict(self.fields)),
            "timestamp": self.timestamp,
        }


@dataclass(frozen=True, slots=True)
class _IndexedDocument:
    id: str
    fields: Mapping[str, Any]
    searchable: Mapping[str, str]
    tokens: Mapping[str, tuple[Token, ...]]
    term_frequencies: Mapping[str, int]
    timestamp: float | None


@dataclass(frozen=True, slots=True)
class SearchHit:
    """One ranked search result with highlighting and stored fields."""

    id: str
    score: float
    highlights: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    fields: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        normalized_highlights = {
            str(key): tuple(str(item) for item in value)
            for key, value in dict(self.highlights).items()
        }
        object.__setattr__(
            self,
            "highlights",
            MappingProxyType(normalized_highlights),
        )
        object.__setattr__(self, "fields", MappingProxyType(dict(self.fields)))

    @property
    def document_id(self) -> str:
        return self.id

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "score": self.score,
            "highlights": {
                key: list(value) for key, value in self.highlights.items()
            },
            "fields": _json_safe(dict(self.fields)),
        }


@dataclass(frozen=True, slots=True)
class SearchResult(Sequence[SearchHit]):
    """A paginated search result carrying the total pre-pagination count."""

    hits: tuple[SearchHit, ...] = field(default_factory=tuple)
    total: int = 0
    page: int = 1
    page_size: int = DEFAULT_PAGE_SIZE
    query: QueryNode | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "hits", tuple(self.hits))

    @overload
    def __getitem__(self, index: int) -> SearchHit: ...

    @overload
    def __getitem__(self, index: slice) -> tuple[SearchHit, ...]: ...

    def __getitem__(self, index: int | slice) -> SearchHit | tuple[SearchHit, ...]:
        return self.hits[index]

    def __len__(self) -> int:
        return len(self.hits)

    @property
    def items(self) -> tuple[SearchHit, ...]:
        return self.hits

    @property
    def has_more(self) -> bool:
        return self.page * self.page_size < self.total

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "hits": [hit.to_dict() for hit in self.hits],
            "total": self.total,
            "page": self.page,
            "page_size": self.page_size,
        }
        if self.query is not None:
            payload["query"] = self.query.to_dict()
        return payload


@dataclass(frozen=True, slots=True)
class Suggestion:
    """A prefix suggestion and its corpus frequency."""

    term: str
    frequency: int

    @property
    def text(self) -> str:
        return self.term

    def to_dict(self) -> dict[str, Any]:
        return {"term": self.term, "frequency": self.frequency}


@dataclass(frozen=True, slots=True)
class FieldStats:
    """Per-field index statistics."""

    document_count: int
    term_count: int
    token_count: int
    average_length: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "document_count": self.document_count,
            "term_count": self.term_count,
            "token_count": self.token_count,
            "average_length": self.average_length,
        }


@dataclass(frozen=True, slots=True)
class IndexStats:
    """Aggregate index statistics across all searchable fields."""

    document_count: int
    term_count: int
    token_count: int
    average_length: float
    fields: Mapping[str, FieldStats] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "fields", MappingProxyType(dict(self.fields)))

    @property
    def doc_count(self) -> int:
        return self.document_count

    @property
    def vocabulary_size(self) -> int:
        return self.term_count

    @property
    def total_tokens(self) -> int:
        return self.token_count

    @property
    def average_document_length(self) -> float:
        return self.average_length

    def to_dict(self) -> dict[str, Any]:
        return {
            "document_count": self.document_count,
            "documents": self.document_count,
            "term_count": self.term_count,
            "terms": self.term_count,
            "token_count": self.token_count,
            "tokens": self.token_count,
            "average_length": self.average_length,
            "fields": {
                name: stats.to_dict() for name, stats in self.fields.items()
            },
        }

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.to_dict().get(key, default)


class InvertedIndex:
    """In-memory full-text index with weighted BM25 and rich querying."""

    def __init__(
        self,
        *,
        k1: float = DEFAULT_K1,
        b: float = DEFAULT_B,
        field_weights: Mapping[str, float] | None = None,
        searchable_fields: Iterable[str] | None = None,
        max_wildcard_expansions: int = DEFAULT_MAX_WILDCARD_EXPANSIONS,
        max_page_size: int = DEFAULT_MAX_PAGE_SIZE,
        stop_words: Iterable[str] | None = None,
        stem: bool = True,
    ) -> None:
        if (
            isinstance(k1, bool)
            or not isinstance(k1, (int, float))
            or not math.isfinite(float(k1))
            or k1 < 0
        ):
            raise SearchValidationError("k1 must be a non-negative finite number")
        if (
            isinstance(b, bool)
            or not isinstance(b, (int, float))
            or not math.isfinite(float(b))
            or not 0.0 <= b <= 1.0
        ):
            raise SearchValidationError("b must be within [0, 1]")
        if (
            isinstance(max_wildcard_expansions, bool)
            or not isinstance(max_wildcard_expansions, int)
            or max_wildcard_expansions <= 0
        ):
            raise SearchValidationError(
                "max_wildcard_expansions must be a positive integer"
            )
        if (
            isinstance(max_page_size, bool)
            or not isinstance(max_page_size, int)
            or max_page_size <= 0
        ):
            raise SearchValidationError("max_page_size must be a positive integer")

        merged_weights = dict(DEFAULT_FIELD_WEIGHTS)
        if field_weights is not None:
            if not isinstance(field_weights, Mapping):
                raise SearchValidationError("field_weights must be a mapping")
            for name, weight in field_weights.items():
                if not isinstance(name, str) or not name.strip():
                    raise SearchValidationError("field weight names must be non-empty strings")
                if (
                    isinstance(weight, bool)
                    or not isinstance(weight, (int, float))
                    or not math.isfinite(float(weight))
                    or weight < 0
                ):
                    raise SearchValidationError(
                        f"field weight for {name!r} must be a non-negative number"
                    )
                merged_weights[name] = float(weight)
        if searchable_fields is None:
            searchable = tuple(merged_weights.keys())
        else:
            if isinstance(searchable_fields, str):
                searchable = (searchable_fields,)
            else:
                searchable = tuple(str(name) for name in searchable_fields)
            if not searchable or any(not name.strip() for name in searchable):
                raise SearchValidationError(
                    "searchable_fields must contain at least one non-empty field name"
                )
            for name in searchable:
                merged_weights.setdefault(name, 1.0)

        self.k1 = float(k1)
        self.b = float(b)
        self.field_weights: dict[str, float] = merged_weights
        self.searchable_fields: tuple[str, ...] = searchable
        self.max_wildcard_expansions = max_wildcard_expansions
        self.max_page_size = max_page_size
        self.stop_words = normalize_stop_words(stop_words)
        self._custom_stop_words = stop_words is not None
        self.stem = bool(stem)
        self._documents: dict[str, _IndexedDocument] = {}
        self._postings: dict[str, dict[str, dict[str, tuple[int, ...]]]] = {
            name: {} for name in self.searchable_fields
        }
        self._field_lengths: dict[str, dict[str, int]] = {
            name: {} for name in self.searchable_fields
        }
        self._field_token_counts: dict[str, int] = {
            name: 0 for name in self.searchable_fields
        }
        self._field_document_counts: dict[str, int] = {
            name: 0 for name in self.searchable_fields
        }
        self._term_doc_freq: dict[str, int] = {}
        self._term_frequency: dict[str, int] = {}
        self._total_token_count = 0

    def __len__(self) -> int:
        return len(self._documents)

    def __contains__(self, document_id: object) -> bool:
        return isinstance(document_id, str) and document_id in self._documents

    @property
    def document_count(self) -> int:
        return len(self._documents)

    @property
    def term_count(self) -> int:
        return len(self._term_frequency)

    @property
    def token_count(self) -> int:
        return self._total_token_count

    @property
    def average_length(self) -> float:
        if not self._documents:
            return 0.0
        return self._total_token_count / len(self._documents)

    @property
    def document_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._documents))

    def add(
        self,
        document_id: str | SearchDocument,
        fields: Mapping[str, Any] | None = None,
        *,
        timestamp: Any = None,
        **field_values: Any,
    ) -> None:
        """Add a new document, rejecting duplicate identifiers."""

        if isinstance(document_id, SearchDocument):
            if fields is not None or timestamp is not None or field_values:
                raise SearchValidationError(
                    "field arguments cannot accompany a SearchDocument"
                )
            document = document_id
        else:
            merged = self._merge_fields(fields, field_values)
            document = SearchDocument(document_id, merged, timestamp=timestamp)
        if document.id in self._documents:
            raise DuplicateDocumentError(document.id)
        record = self._build_record(
            document.id,
            document.fields,
            document.timestamp,
        )
        self._insert_record(record)

    def update(
        self,
        document_id: str | SearchDocument,
        fields: Mapping[str, Any] | None = None,
        *,
        timestamp: Any = None,
        **field_values: Any,
    ) -> None:
        """Replace an existing document and rebuild all of its postings."""

        if isinstance(document_id, SearchDocument):
            if fields is not None or timestamp is not None or field_values:
                raise SearchValidationError(
                    "field arguments cannot accompany a SearchDocument"
                )
            document = document_id
        else:
            if document_id not in self._documents:
                raise DocumentNotFoundError(document_id)
            merged = self._merge_fields(fields, field_values)
            if timestamp is None and not any(
                key in merged for key in ("timestamp", "updated_at", "created_at")
            ):
                timestamp = self._documents[document_id].timestamp
            document = SearchDocument(document_id, merged, timestamp=timestamp)
        if document.id not in self._documents:
            raise DocumentNotFoundError(document.id)
        record = self._build_record(
            document.id,
            document.fields,
            document.timestamp,
        )
        self._remove_record(self._documents[document.id])
        self._insert_record(record)

    def upsert(
        self,
        document_id: str | SearchDocument,
        fields: Mapping[str, Any] | None = None,
        *,
        timestamp: Any = None,
        **field_values: Any,
    ) -> bool:
        """Insert or replace a document, returning whether it was newly added."""

        target_id = document_id.id if isinstance(document_id, SearchDocument) else document_id
        created = target_id not in self._documents
        if created:
            self.add(document_id, fields, timestamp=timestamp, **field_values)
        else:
            self.update(document_id, fields, timestamp=timestamp, **field_values)
        return created

    def remove(self, document_id: str) -> bool:
        """Remove a document and return whether it existed."""

        record = self._documents.get(document_id)
        if record is None:
            return False
        self._remove_record(record)
        return True

    delete = remove

    def clear(self) -> None:
        """Remove every indexed document."""

        self.__init__(
            k1=self.k1,
            b=self.b,
            field_weights=self.field_weights,
            searchable_fields=self.searchable_fields,
            max_wildcard_expansions=self.max_wildcard_expansions,
            max_page_size=self.max_page_size,
            stop_words=list(self.stop_words) if self._custom_stop_words else None,
            stem=self.stem,
        )

    def get(self, document_id: str) -> SearchDocument | None:
        record = self._documents.get(document_id)
        if record is None:
            return None
        return SearchDocument(
            record.id,
            dict(record.fields),
            timestamp=record.timestamp,
        )

    def search(
        self,
        query: str | QueryNode = "",
        *,
        filters: Any = None,
        sort: str = "relevance",
        page: int = 1,
        page_size: int | None = None,
        highlight: bool = True,
        highlight_fields: Iterable[str] | None = None,
        context_chars: int = 60,
        max_fragments: int = 3,
        search_fields: Iterable[str] | None = None,
    ) -> SearchResult:
        """Execute a query, filter, sort, paginate, and highlight documents."""

        if isinstance(page, bool) or not isinstance(page, int) or page < 1:
            raise SearchValidationError("page must be a positive integer")
        resolved_page_size = DEFAULT_PAGE_SIZE if page_size is None else page_size
        if (
            isinstance(resolved_page_size, bool)
            or not isinstance(resolved_page_size, int)
            or resolved_page_size <= 0
        ):
            raise SearchValidationError("page_size must be a positive integer")
        if resolved_page_size > self.max_page_size:
            raise SearchValidationError(
                f"page_size must not exceed {self.max_page_size}",
                details={"max_page_size": self.max_page_size},
            )
        if not isinstance(highlight, bool):
            raise SearchValidationError("highlight must be a boolean")
        if (
            isinstance(context_chars, bool)
            or not isinstance(context_chars, int)
            or context_chars < 0
        ):
            raise SearchValidationError("context_chars must be a non-negative integer")
        if (
            isinstance(max_fragments, bool)
            or not isinstance(max_fragments, int)
            or max_fragments <= 0
        ):
            raise SearchValidationError("max_fragments must be a positive integer")

        parsed = self._coerce_query(query)
        active_fields = self._resolve_search_fields(search_fields)
        filter_list = self._coerce_filters(filters)
        scored = self._evaluate_query(parsed, active_fields)
        filtered = [
            (document_id, score)
            for document_id, score in scored.items()
            if self._matches_filters(
                self._documents[document_id],
                filter_list,
            )
        ]
        ordered = self._sort_entries(filtered, sort)
        total = len(ordered)
        start = (page - 1) * resolved_page_size
        selected = ordered[start : start + resolved_page_size]
        output_fields = (
            tuple(self._searchable_fields(highlight_fields))
            if highlight_fields is not None
            else self.searchable_fields
        )
        hits: list[SearchHit] = []
        for document_id, score in selected:
            record = self._documents[document_id]
            highlights = (
                self._highlight_record(
                    record,
                    parsed,
                    active_fields,
                    output_fields,
                    context_chars=context_chars,
                    max_fragments=max_fragments,
                )
                if highlight
                else {}
            )
            hits.append(
                SearchHit(
                    id=document_id,
                    score=score,
                    highlights=highlights,
                    fields=dict(record.fields),
                )
            )
        return SearchResult(
            hits=tuple(hits),
            total=total,
            page=page,
            page_size=resolved_page_size,
            query=parsed,
        )

    def highlight(
        self,
        document_id: str,
        query: str | QueryNode,
        *,
        fields: Iterable[str] | None = None,
        context_chars: int = 60,
        max_fragments: int = 3,
    ) -> dict[str, tuple[str, ...]]:
        """Generate escaped highlight snippets for a single indexed document."""

        record = self._documents.get(document_id)
        if record is None:
            raise DocumentNotFoundError(document_id)
        if (
            isinstance(context_chars, bool)
            or not isinstance(context_chars, int)
            or context_chars < 0
        ):
            raise SearchValidationError("context_chars must be a non-negative integer")
        if (
            isinstance(max_fragments, bool)
            or not isinstance(max_fragments, int)
            or max_fragments <= 0
        ):
            raise SearchValidationError("max_fragments must be a positive integer")
        parsed = self._coerce_query(query)
        active_fields = self._resolve_search_fields(None)
        output_fields = (
            tuple(self._searchable_fields(fields))
            if fields is not None
            else self.searchable_fields
        )
        return self._highlight_record(
            record,
            parsed,
            active_fields,
            output_fields,
            context_chars=context_chars,
            max_fragments=max_fragments,
        )

    def suggest(self, prefix: str, limit: int = 10) -> tuple[str, ...]:
        """Return vocabulary suggestions ranked by corpus frequency."""

        return tuple(
            suggestion.term
            for suggestion in self.suggest_detailed(prefix, limit=limit)
        )

    def suggest_detailed(self, prefix: str, limit: int = 10) -> tuple[Suggestion, ...]:
        if not isinstance(prefix, str):
            raise SearchValidationError("prefix must be a string")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise SearchValidationError("limit must be a positive integer")
        normalized = prefix.strip().lower()
        prefixes = {normalized}
        if normalized and self.stem:
            prefixes.add(stem_word(normalized))
        candidates = [
            Suggestion(term, frequency)
            for term, frequency in self._term_frequency.items()
            if any(term.startswith(value) for value in prefixes)
        ]
        candidates.sort(key=lambda item: (-item.frequency, item.term))
        return tuple(candidates[:limit])

    def stats(self) -> IndexStats:
        """Return document, vocabulary, token, and average-length statistics."""

        field_stats: dict[str, FieldStats] = {}
        for name in self.searchable_fields:
            field_documents = self._field_document_counts[name]
            field_tokens = self._field_token_counts[name]
            field_stats[name] = FieldStats(
                document_count=field_documents,
                term_count=len(self._postings[name]),
                token_count=field_tokens,
                average_length=(
                    field_tokens / field_documents if field_documents else 0.0
                ),
            )
        return IndexStats(
            document_count=len(self._documents),
            term_count=len(self._term_frequency),
            token_count=self._total_token_count,
            average_length=self.average_length,
            fields=field_stats,
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize the index configuration and source documents."""

        return {
            "version": INDEX_FORMAT_VERSION,
            "config": {
                "k1": self.k1,
                "b": self.b,
                "field_weights": dict(self.field_weights),
                "searchable_fields": list(self.searchable_fields),
                "max_wildcard_expansions": self.max_wildcard_expansions,
                "max_page_size": self.max_page_size,
                "stop_words": (
                    sorted(self.stop_words) if self._custom_stop_words else None
                ),
                "stem": self.stem,
            },
            "documents": [
                {
                    "id": record.id,
                    "fields": _json_safe(dict(record.fields)),
                    "timestamp": record.timestamp,
                }
                for document_id, record in sorted(self._documents.items())
            ],
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "InvertedIndex":
        """Deserialize an index produced by :meth:`to_dict`."""

        if not isinstance(payload, Mapping):
            raise SearchValidationError("index payload must be a mapping")
        version = payload.get("version", INDEX_FORMAT_VERSION)
        if version != INDEX_FORMAT_VERSION:
            raise SearchValidationError(
                f"Unsupported index version {version!r}",
                details={"version": version},
            )
        config = payload.get("config", {})
        if not isinstance(config, Mapping):
            raise SearchValidationError("index config must be a mapping")
        field_weights = config.get("field_weights")
        searchable_fields = config.get("searchable_fields")
        stop_words = config.get("stop_words")
        index = cls(
            k1=config.get("k1", DEFAULT_K1),
            b=config.get("b", DEFAULT_B),
            field_weights=field_weights,
            searchable_fields=searchable_fields,
            max_wildcard_expansions=config.get(
                "max_wildcard_expansions",
                DEFAULT_MAX_WILDCARD_EXPANSIONS,
            ),
            max_page_size=config.get("max_page_size", DEFAULT_MAX_PAGE_SIZE),
            stop_words=stop_words,
            stem=config.get("stem", True),
        )
        documents = payload.get("documents", [])
        if not isinstance(documents, Sequence) or isinstance(documents, (str, bytes)):
            raise SearchValidationError("index documents must be a sequence")
        for item in documents:
            if isinstance(item, SearchDocument):
                document = item
            elif isinstance(item, Mapping):
                document = SearchDocument(
                    id=item.get("id"),
                    fields=item.get("fields", {}),
                    timestamp=item.get("timestamp"),
                )
            else:
                raise SearchValidationError("serialized document must be a mapping")
            index.add(document)
        return index

    def _merge_fields(
        self,
        fields: Mapping[str, Any] | None,
        overrides: Mapping[str, Any],
    ) -> dict[str, Any]:
        if fields is not None and not isinstance(fields, Mapping):
            raise SearchValidationError("document fields must be a mapping")
        merged = dict(fields) if fields is not None else {}
        merged.update(overrides)
        return merged

    def _build_record(
        self,
        document_id: str,
        fields: Mapping[str, Any],
        timestamp: float | None,
    ) -> _IndexedDocument:
        if timestamp is None:
            for key in ("timestamp", "updated_at", "created_at"):
                candidate = fields.get(key)
                if candidate is not None:
                    timestamp = coerce_timestamp(candidate)
                    break
        searchable: dict[str, str] = {}
        tokens_by_field: dict[str, tuple[Token, ...]] = {}
        frequencies: dict[str, int] = {}
        for field_name in self.searchable_fields:
            if field_name not in fields:
                continue
            text = _field_text(fields[field_name])
            tokens = tuple(
                tokenize(
                    text,
                    field=field_name,
                    stop_words=self.stop_words,
                    stem=self.stem,
                )
            )
            searchable[field_name] = text
            tokens_by_field[field_name] = tokens
            for token in tokens:
                frequencies[token.term] = frequencies.get(token.term, 0) + 1
        return _IndexedDocument(
            id=document_id,
            fields=MappingProxyType(dict(fields)),
            searchable=MappingProxyType(searchable),
            tokens=MappingProxyType(tokens_by_field),
            term_frequencies=MappingProxyType(frequencies),
            timestamp=timestamp,
        )

    def _insert_record(self, record: _IndexedDocument) -> None:
        self._documents[record.id] = record
        for field_name, tokens in record.tokens.items():
            if not tokens:
                continue
            positions_by_term: dict[str, list[int]] = {}
            for token in tokens:
                positions_by_term.setdefault(token.term, []).append(token.position)
            field_postings = self._postings[field_name]
            for term, positions in positions_by_term.items():
                field_postings.setdefault(term, {})[record.id] = tuple(positions)
            length = len(tokens)
            self._field_lengths[field_name][record.id] = length
            self._field_token_counts[field_name] += length
            self._field_document_counts[field_name] += 1
            self._total_token_count += length
        for term, frequency in record.term_frequencies.items():
            self._term_doc_freq[term] = self._term_doc_freq.get(term, 0) + 1
            self._term_frequency[term] = self._term_frequency.get(term, 0) + frequency

    def _remove_record(self, record: _IndexedDocument) -> None:
        for field_name, tokens in record.tokens.items():
            if not tokens:
                continue
            positions_by_term: dict[str, set[int]] = {}
            for token in tokens:
                positions_by_term.setdefault(token.term, set()).add(token.position)
            field_postings = self._postings[field_name]
            for term in positions_by_term:
                postings = field_postings.get(term)
                if postings is not None:
                    postings.pop(record.id, None)
                    if not postings:
                        field_postings.pop(term, None)
            length = len(tokens)
            self._field_lengths[field_name].pop(record.id, None)
            self._field_token_counts[field_name] -= length
            self._field_document_counts[field_name] -= 1
            self._total_token_count -= length
        for term, frequency in record.term_frequencies.items():
            remaining_df = self._term_doc_freq.get(term, 0) - 1
            if remaining_df > 0:
                self._term_doc_freq[term] = remaining_df
            else:
                self._term_doc_freq.pop(term, None)
            remaining_frequency = self._term_frequency.get(term, 0) - frequency
            if remaining_frequency > 0:
                self._term_frequency[term] = remaining_frequency
            else:
                self._term_frequency.pop(term, None)
        self._documents.pop(record.id, None)

    def _coerce_query(self, query: str | QueryNode) -> QueryNode:
        if isinstance(query, QueryNode):
            return query
        if not isinstance(query, str):
            raise SearchValidationError("query must be a string or QueryNode")
        return parse_query(query, stop_words=self.stop_words, stem=self.stem)

    def _resolve_search_fields(self, search_fields: Iterable[str] | None) -> tuple[str, ...]:
        if search_fields is None:
            return self.searchable_fields
        if isinstance(search_fields, str):
            requested: Iterable[str] = (search_fields,)
        else:
            requested = search_fields
        allowed = set(self.searchable_fields)
        resolved: list[str] = []
        for name in requested:
            if not isinstance(name, str):
                raise SearchValidationError("search field names must be strings")
            if name in allowed and name not in resolved:
                resolved.append(name)
        return tuple(resolved)

    def _searchable_fields(self, fields: Iterable[str]) -> list[str]:
        if isinstance(fields, str):
            requested: Iterable[str] = (fields,)
        else:
            requested = fields
        allowed = set(self.searchable_fields)
        return [name for name in requested if isinstance(name, str) and name in allowed]

    def _evaluate_query(
        self,
        node: QueryNode,
        search_fields: tuple[str, ...],
        context_field: str | None = None,
    ) -> dict[str, float]:
        if isinstance(node, MatchAllQuery):
            return {document_id: 0.0 for document_id in self._documents}
        if isinstance(node, NoMatchQuery):
            return {}
        if isinstance(node, FieldQuery):
            return self._evaluate_query(node.child, search_fields, node.field)
        if isinstance(node, TermQuery):
            fields = self._query_fields(node.field, search_fields, context_field)
            return self._score_term(node.term, fields)
        if isinstance(node, PhraseQuery):
            fields = self._query_fields(node.field, search_fields, context_field)
            return self._score_phrase(node, fields)
        if isinstance(node, WildcardQuery):
            fields = self._query_fields(node.field, search_fields, context_field)
            return self._score_wildcard(node, fields)
        if isinstance(node, NotQuery):
            excluded = self._evaluate_query(node.child, search_fields, context_field)
            return {
                document_id: 0.0
                for document_id in self._documents
                if document_id not in excluded
            }
        if isinstance(node, AndQuery):
            result: dict[str, float] | None = None
            for child in node.children:
                child_scores = self._evaluate_query(child, search_fields, context_field)
                if result is None:
                    result = dict(child_scores)
                else:
                    result = {
                        document_id: score + child_scores[document_id]
                        for document_id, score in result.items()
                        if document_id in child_scores
                    }
                if not result:
                    return {}
            return result or {}
        if isinstance(node, OrQuery):
            result: dict[str, float] = {}
            for child in node.children:
                child_scores = self._evaluate_query(child, search_fields, context_field)
                for document_id, score in child_scores.items():
                    result[document_id] = result.get(document_id, 0.0) + score
            return result
        raise SearchValidationError(f"Unsupported query node {type(node).__name__}")

    def _query_fields(
        self,
        explicit_field: str | None,
        search_fields: tuple[str, ...],
        context_field: str | None,
    ) -> tuple[str, ...]:
        allowed = set(search_fields)
        requested = explicit_field or context_field
        if requested is not None:
            return (requested,) if requested in allowed else ()
        return search_fields

    def _idf(self, term: str) -> float:
        document_count = len(self._documents)
        if document_count == 0:
            return 0.0
        doc_frequency = self._term_doc_freq.get(term, 0)
        return math.log(
            1.0 + (document_count - doc_frequency + 0.5) / (doc_frequency + 0.5)
        )

    def _term_field_score(
        self,
        term: str,
        field_name: str,
        document_id: str,
        tf: int,
        idf: float,
    ) -> float:
        field_documents = self._field_document_counts[field_name]
        if field_documents == 0 or tf <= 0:
            return 0.0
        average = self._field_token_counts[field_name] / field_documents
        if average <= 0:
            return 0.0
        document_length = self._field_lengths[field_name].get(document_id, 0)
        denominator = tf + self.k1 * (
            1.0 - self.b + self.b * document_length / average
        )
        if denominator <= 0:
            return 0.0
        weight = self.field_weights.get(field_name, 1.0)
        return weight * idf * (tf * (self.k1 + 1.0) / denominator)

    def _score_term(self, term: str, fields: tuple[str, ...]) -> dict[str, float]:
        if not term or not fields:
            return {}
        idf = self._idf(term)
        scores: dict[str, float] = {}
        for field_name in fields:
            postings = self._postings.get(field_name, {}).get(term)
            if not postings:
                continue
            for document_id, positions in postings.items():
                value = self._term_field_score(
                    term,
                    field_name,
                    document_id,
                    len(positions),
                    idf,
                )
                scores[document_id] = scores.get(document_id, 0.0) + value
        return scores

    def _score_phrase(self, query: PhraseQuery, fields: tuple[str, ...]) -> dict[str, float]:
        if not query.terms or not fields:
            return {}
        if len(query.terms) == 1:
            return self._score_term(query.terms[0], fields)
        scores: dict[str, float] = {}
        idfs = {term: self._idf(term) for term in set(query.terms)}
        for field_name in fields:
            field_postings = self._postings.get(field_name, {})
            term_postings = [field_postings.get(term) for term in query.terms]
            if any(postings is None for postings in term_postings):
                continue
            candidate_ids = set(term_postings[0])  # type: ignore[arg-type]
            for postings in term_postings[1:]:
                candidate_ids.intersection_update(postings)  # type: ignore[arg-type]
            position_sets = [
                {document_id: set(positions) for document_id, positions in postings.items()}
                for postings in term_postings
                if postings is not None
            ]
            for document_id in candidate_ids:
                matched = False
                first_positions = term_postings[0][document_id]  # type: ignore[index]
                for start in first_positions:
                    if all(
                        start + offset in position_sets[index][document_id]
                        for index, offset in enumerate(query.offsets)
                    ):
                        matched = True
                        break
                if not matched:
                    continue
                phrase_score = 0.0
                for index, term in enumerate(query.terms):
                    postings = term_postings[index]
                    assert postings is not None
                    phrase_score += self._term_field_score(
                        term,
                        field_name,
                        document_id,
                        len(postings[document_id]),
                        idfs[term],
                    )
                scores[document_id] = scores.get(document_id, 0.0) + phrase_score
        return scores

    def _expand_prefix(self, prefix: str, fields: tuple[str, ...]) -> tuple[str, ...]:
        normalized = prefix.lower()
        candidates = {normalized}
        if normalized and self.stem:
            candidates.add(stem_word(normalized))
        vocabulary: set[str] = set()
        for field_name in fields:
            vocabulary.update(self._postings.get(field_name, {}))
        matched = sorted(
            term
            for term in vocabulary
            if any(term.startswith(candidate) for candidate in candidates)
        )
        return tuple(matched[: self.max_wildcard_expansions])

    def _score_wildcard(
        self,
        query: WildcardQuery,
        fields: tuple[str, ...],
    ) -> dict[str, float]:
        scores: dict[str, float] = {}
        for term in self._expand_prefix(query.prefix, fields):
            for document_id, score in self._score_term(term, fields).items():
                scores[document_id] = scores.get(document_id, 0.0) + score
        return scores

    def _coerce_filters(self, filters: Any) -> tuple[FieldFilter, ...]:
        if filters is None:
            return ()
        if isinstance(filters, FieldFilter):
            return (filters,)
        if isinstance(filters, Mapping):
            return tuple(self._filters_from_mapping(filters))
        if isinstance(filters, (str, bytes)):
            raise SearchValidationError("filters must be a mapping or filter sequence")
        try:
            items = list(filters)
        except TypeError as exc:
            raise SearchValidationError(
                "filters must be a mapping or filter sequence"
            ) from exc
        result: list[FieldFilter] = []
        for item in items:
            if isinstance(item, FieldFilter):
                result.append(item)
            elif isinstance(item, Mapping):
                result.extend(self._filters_from_mapping(item))
            elif isinstance(item, tuple) and len(item) == 3:
                field_name, operator, value = item
                result.append(FieldFilter(field_name, value, operator))
            else:
                raise SearchValidationError(f"Unsupported filter item {item!r}")
        return tuple(result)

    def _filters_from_mapping(self, mapping: Mapping[str, Any]) -> list[FieldFilter]:
        if "field" in mapping and "value" in mapping:
            return [
                FieldFilter(
                    mapping["field"],
                    mapping["value"],
                    mapping.get("operator", FilterOperator.EQ),
                )
            ]
        result: list[FieldFilter] = []
        for field_name, condition in mapping.items():
            if isinstance(condition, Mapping) and condition and all(
                isinstance(key, str) and key.lower().lstrip("$") in _FILTER_ALIASES
                for key in condition
            ):
                for operator, value in condition.items():
                    result.append(FieldFilter(field_name, value, operator))
            elif (
                isinstance(condition, (tuple, list))
                and len(condition) == 2
                and isinstance(condition[0], str)
                and condition[0].lower().lstrip("$") in _FILTER_ALIASES
            ):
                result.append(FieldFilter(field_name, condition[1], condition[0]))
            elif isinstance(condition, (list, tuple, set, frozenset)):
                result.append(FieldFilter(field_name, list(condition), FilterOperator.IN))
            else:
                result.append(FieldFilter(field_name, condition, FilterOperator.EQ))
        return result

    def _matches_filters(
        self,
        record: _IndexedDocument,
        filters: tuple[FieldFilter, ...],
    ) -> bool:
        for field_filter in filters:
            value = self._resolve_field(record, field_filter.field)
            if value is _MISSING:
                return False
            if not self._match_filter(value, field_filter):
                return False
        return True

    def _resolve_field(self, record: _IndexedDocument, path: str) -> Any:
        if path in {"timestamp", "_timestamp"} and path not in record.fields:
            return record.timestamp if record.timestamp is not None else _MISSING
        current: Any = record.fields
        for part in path.split("."):
            if isinstance(current, Mapping) and part in current:
                current = current[part]
            else:
                return _MISSING
        return current

    def _match_filter(self, actual: Any, field_filter: FieldFilter) -> bool:
        operator = field_filter.operator
        expected = field_filter.value
        if operator is FilterOperator.EQ:
            if isinstance(actual, (list, tuple, set, frozenset)) and not isinstance(
                expected, (list, tuple, set, frozenset)
            ):
                return any(self._values_equal(item, expected) for item in actual)
            return self._values_equal(actual, expected)
        if operator is FilterOperator.NE:
            return not self._match_filter(
                actual,
                FieldFilter(field_filter.field, expected, FilterOperator.EQ),
            )
        if operator is FilterOperator.IN:
            candidates = expected if isinstance(expected, (list, tuple, set, frozenset)) else (expected,)
            for candidate in candidates:
                if isinstance(actual, (list, tuple, set, frozenset)):
                    if any(self._values_equal(item, candidate) for item in actual):
                        return True
                elif self._values_equal(actual, candidate):
                    return True
            return False
        if operator is FilterOperator.NIN:
            return not self._match_filter(
                actual,
                FieldFilter(field_filter.field, expected, FilterOperator.IN),
            )
        if operator is FilterOperator.CONTAINS:
            if isinstance(actual, str) and isinstance(expected, str):
                return expected.casefold() in actual.casefold()
            if isinstance(actual, Mapping):
                return expected in actual
            if isinstance(actual, (list, tuple, set, frozenset)):
                return any(self._values_equal(item, expected) for item in actual)
            return False
        if operator is FilterOperator.BETWEEN:
            low, high = expected
            lower = self._compare_values(actual, low)
            upper = self._compare_values(actual, high)
            return lower is not None and upper is not None and lower >= 0 and upper <= 0
        comparison = self._compare_values(actual, expected)
        if comparison is None:
            return False
        if operator is FilterOperator.GT:
            return comparison > 0
        if operator is FilterOperator.GTE:
            return comparison >= 0
        if operator is FilterOperator.LT:
            return comparison < 0
        if operator is FilterOperator.LTE:
            return comparison <= 0
        return False

    def _values_equal(self, left: Any, right: Any) -> bool:
        if isinstance(left, bool) != isinstance(right, bool):
            return False
        if isinstance(left, Mapping) or isinstance(right, Mapping):
            return left == right
        if isinstance(left, (datetime, date, str)) or isinstance(
            right,
            (datetime, date, str),
        ):
            comparison = self._compare_values(left, right)
            if comparison is not None:
                return comparison == 0
        return left == right

    def _compare_values(self, left: Any, right: Any) -> int | None:
        normalized_left = self._comparable(left)
        normalized_right = self._comparable(right)
        try:
            if normalized_left < normalized_right:
                return -1
            if normalized_left > normalized_right:
                return 1
            return 0
        except TypeError:
            return None

    def _comparable(self, value: Any) -> Any:
        if isinstance(value, (datetime, date)):
            return _utc_timestamp(value)
        if isinstance(value, str):
            text = value.strip()
            if text.endswith(("Z", "z")):
                text = text[:-1] + "+00:00"
            try:
                return _utc_timestamp(datetime.fromisoformat(text))
            except ValueError:
                try:
                    return _utc_timestamp(date.fromisoformat(text))
                except ValueError:
                    return value
        return value

    def _sort_entries(
        self,
        entries: list[tuple[str, float]],
        sort: str,
    ) -> list[tuple[str, float]]:
        if not isinstance(sort, str):
            raise SearchValidationError("sort must be a string")
        normalized = sort.strip().lower()
        if normalized in {"relevance", "score", "-relevance", "-score"}:
            return sorted(entries, key=lambda item: (-item[1], item[0]))
        if normalized in {"relevance_asc", "score_asc", "+relevance", "+score"}:
            return sorted(entries, key=lambda item: (item[1], item[0]))
        if normalized in {"time", "timestamp", "updated_at", "-time", "-timestamp", "-updated_at"}:
            return sorted(
                entries,
                key=lambda item: (
                    self._documents[item[0]].timestamp is None,
                    -(self._documents[item[0]].timestamp or 0.0),
                    -item[1],
                    item[0],
                ),
            )
        if normalized in {"time_asc", "+time", "timestamp_asc", "updated_at_asc", "oldest"}:
            return sorted(
                entries,
                key=lambda item: (
                    self._documents[item[0]].timestamp is None,
                    self._documents[item[0]].timestamp or 0.0,
                    -item[1],
                    item[0],
                ),
            )
        raise SearchValidationError(f"Unsupported sort order {sort!r}")

    def _highlight_record(
        self,
        record: _IndexedDocument,
        query: QueryNode,
        active_fields: tuple[str, ...],
        output_fields: tuple[str, ...],
        *,
        context_chars: int,
        max_fragments: int,
    ) -> dict[str, tuple[str, ...]]:
        terms_by_field, prefixes_by_field = self._highlight_patterns(
            query,
            active_fields,
        )
        if not any(terms_by_field.values()) and not any(prefixes_by_field.values()):
            return {}
        global_terms = terms_by_field.get(None, set())
        global_prefixes = prefixes_by_field.get(None, set())
        highlights: dict[str, tuple[str, ...]] = {}
        for field_name in output_fields:
            text = record.searchable.get(field_name)
            tokens = record.tokens.get(field_name)
            if not text or not tokens:
                continue
            terms = global_terms | terms_by_field.get(field_name, set())
            prefixes = global_prefixes | prefixes_by_field.get(field_name, set())
            if not terms and not prefixes:
                continue
            spans = [
                (token.start, token.end)
                for token in tokens
                if token.term in terms
                or any(token.term.startswith(prefix) for prefix in prefixes)
            ]
            if not spans:
                continue
            snippets = self._build_snippets(
                text,
                spans,
                context_chars=context_chars,
                max_fragments=max_fragments,
            )
            if snippets:
                highlights[field_name] = snippets
        return highlights

    def _highlight_patterns(
        self,
        node: QueryNode,
        active_fields: tuple[str, ...],
        context_field: str | None = None,
    ) -> tuple[dict[str | None, set[str]], dict[str | None, set[str]]]:
        terms_by_field: dict[str | None, set[str]] = {}
        prefixes_by_field: dict[str | None, set[str]] = {}
        if isinstance(node, FieldQuery):
            return self._highlight_patterns(node.child, active_fields, node.field)
        if isinstance(node, (MatchAllQuery, NoMatchQuery, NotQuery)):
            return terms_by_field, prefixes_by_field
        if isinstance(node, (AndQuery, OrQuery)):
            for child in node.children:
                child_terms, child_prefixes = self._highlight_patterns(
                    child,
                    active_fields,
                    context_field,
                )
                for field_name, values in child_terms.items():
                    terms_by_field.setdefault(field_name, set()).update(values)
                for field_name, values in child_prefixes.items():
                    prefixes_by_field.setdefault(field_name, set()).update(values)
            return terms_by_field, prefixes_by_field
        requested = context_field
        if isinstance(node, (TermQuery, PhraseQuery, WildcardQuery)):
            requested = node.field or context_field
        if requested is not None and requested not in active_fields:
            return terms_by_field, prefixes_by_field
        fields = (requested,) if requested is not None else active_fields
        if isinstance(node, TermQuery):
            terms_by_field.setdefault(requested, set()).add(node.term)
        elif isinstance(node, PhraseQuery):
            terms_by_field.setdefault(requested, set()).update(node.terms)
        elif isinstance(node, WildcardQuery):
            expanded = self._expand_prefix(node.prefix, fields)
            terms_by_field.setdefault(requested, set()).update(expanded)
        return terms_by_field, prefixes_by_field

    def _build_snippets(
        self,
        text: str,
        spans: list[tuple[int, int]],
        *,
        context_chars: int,
        max_fragments: int,
    ) -> tuple[str, ...]:
        merged: list[tuple[int, int]] = []
        for start, end in sorted(spans):
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))
        windows: list[tuple[int, int]] = []
        for start, end in merged:
            window_start = max(0, start - context_chars)
            window_end = min(len(text), end + context_chars)
            if windows and window_start <= windows[-1][1]:
                windows[-1] = (windows[-1][0], max(windows[-1][1], window_end))
            else:
                windows.append((window_start, window_end))
        snippets: list[str] = []
        for window_start, window_end in windows[:max_fragments]:
            parts: list[str] = []
            cursor = window_start
            for span_start, span_end in merged:
                if span_end <= window_start or span_start >= window_end:
                    continue
                clipped_start = max(span_start, window_start)
                clipped_end = min(span_end, window_end)
                if clipped_start > cursor:
                    parts.append(html.escape(text[cursor:clipped_start], quote=True))
                if clipped_end > clipped_start:
                    parts.append(
                        "<mark>"
                        + html.escape(text[clipped_start:clipped_end], quote=True)
                        + "</mark>"
                    )
                cursor = max(cursor, clipped_end)
            if cursor < window_end:
                parts.append(html.escape(text[cursor:window_end], quote=True))
            snippet = "".join(parts)
            if window_start > 0:
                snippet = "…" + snippet
            if window_end < len(text):
                snippet = snippet + "…"
            snippets.append(snippet)
        return tuple(snippets)
