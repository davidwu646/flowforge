"""Text tokenization, lightweight stemming, and query parsing."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from .errors import QuerySyntaxError

ENGLISH_STOP_WORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "been",
        "being",
        "but",
        "by",
        "can",
        "could",
        "did",
        "do",
        "does",
        "doing",
        "for",
        "from",
        "had",
        "has",
        "have",
        "having",
        "he",
        "her",
        "here",
        "hers",
        "him",
        "his",
        "how",
        "i",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "just",
        "me",
        "more",
        "most",
        "my",
        "no",
        "nor",
        "not",
        "of",
        "on",
        "only",
        "or",
        "our",
        "ours",
        "out",
        "over",
        "she",
        "should",
        "so",
        "some",
        "such",
        "than",
        "that",
        "the",
        "their",
        "theirs",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "to",
        "too",
        "under",
        "up",
        "very",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "who",
        "whom",
        "why",
        "will",
        "with",
        "would",
        "you",
        "your",
        "yours",
    }
)

CHINESE_STOP_WORDS = frozenset(
    {
        "的",
        "了",
        "和",
        "是",
        "在",
        "与",
        "及",
        "或",
        "也",
        "都",
        "就",
        "而",
        "把",
        "被",
        "这",
        "那",
        "个",
        "一个",
        "我们",
        "你们",
        "他们",
        "这个",
        "那个",
        "以及",
        "但是",
        "因为",
        "所以",
    }
)

DEFAULT_STOP_WORDS = ENGLISH_STOP_WORDS | CHINESE_STOP_WORDS
STOP_WORDS = DEFAULT_STOP_WORDS

_CJK_RUN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
_LEXICAL = re.compile(
    r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+|[^\W_]+(?:['’][^\W_]+)*",
    re.UNICODE,
)
_FIELD_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")
_VOWELS = frozenset("aeiou")
_OPERATORS = frozenset({"AND", "OR", "NOT"})


@dataclass(frozen=True, slots=True)
class Token:
    """A normalized token with both ordinal and character positions."""

    term: str
    position: int
    start: int
    end: int
    raw: str = ""
    field: str | None = None

    @property
    def text(self) -> str:
        """Return the original token text when available."""

        return self.raw or self.term


def _has_vowel(value: str) -> bool:
    return any(character in _VOWELS for character in value)


def _undouble(value: str) -> str:
    if len(value) >= 3 and value[-1] == value[-2] and value[-1] not in "lsz":
        return value[:-1]
    return value


def stem_word(word: str) -> str:
    """Apply conservative English suffix stripping to a lower-case word."""

    normalized = word.lower()
    if len(normalized) <= 3 or not normalized.isalpha():
        return normalized
    if normalized.endswith("ies") and len(normalized) > 4:
        normalized = normalized[:-3] + "y"
    elif normalized.endswith("sses"):
        normalized = normalized[:-2]
    elif (
        normalized.endswith("es")
        and len(normalized) > 4
        and normalized[:-2].endswith(("s", "x", "z", "ch", "sh"))
    ):
        normalized = normalized[:-2]
    elif (
        normalized.endswith("s")
        and not normalized.endswith(("ss", "us", "is"))
        and len(normalized) > 3
    ):
        normalized = normalized[:-1]

    if normalized.endswith("ied") and len(normalized) > 4:
        normalized = normalized[:-3] + "y"
    elif normalized.endswith("ing") and len(normalized) > 5:
        base = normalized[:-3]
        if _has_vowel(base):
            normalized = _undouble(base)
    elif normalized.endswith("ed") and len(normalized) > 4:
        base = normalized[:-2]
        if _has_vowel(base):
            normalized = _undouble(base)

    if normalized.endswith("ly") and len(normalized) > 4:
        normalized = normalized[:-2]
    return normalized


stem = stem_word


def normalize_stop_words(stop_words: Iterable[str] | None) -> frozenset[str]:
    """Normalize an optional custom stop-word collection."""

    if stop_words is None:
        return DEFAULT_STOP_WORDS
    if isinstance(stop_words, str):
        items: Iterable[str] = (stop_words,)
    else:
        items = stop_words
    return frozenset(str(item).lower() for item in items)


def tokenize(
    text: str,
    *,
    field: str | None = None,
    stop_words: Iterable[str] | None = None,
    stem: bool = True,
) -> list[Token]:
    """Tokenize English words and overlapping Chinese character bigrams."""

    if not isinstance(text, str):
        raise TypeError("text must be a string")
    stop_set = normalize_stop_words(stop_words)
    tokens: list[Token] = []
    lexical_position = 0
    for match in _LEXICAL.finditer(text):
        raw = match.group(0)
        start = match.start()
        if _CJK_RUN.fullmatch(raw):
            run_length = len(raw)
            if run_length == 1:
                term = raw
                if term not in stop_set:
                    tokens.append(
                        Token(
                            term=term,
                            position=lexical_position,
                            start=start,
                            end=start + 1,
                            raw=raw,
                            field=field,
                        )
                    )
            else:
                for offset in range(run_length - 1):
                    term = raw[offset : offset + 2]
                    if term in stop_set:
                        continue
                    tokens.append(
                        Token(
                            term=term,
                            position=lexical_position + offset,
                            start=start + offset,
                            end=start + offset + 2,
                            raw=term,
                            field=field,
                        )
                    )
            lexical_position += run_length
            continue

        normalized = raw.lower()
        position = lexical_position
        lexical_position += 1
        if normalized in stop_set:
            continue
        term = stem_word(normalized) if stem else normalized
        if not term:
            continue
        tokens.append(
            Token(
                term=term,
                position=position,
                start=start,
                end=match.end(),
                raw=raw,
                field=field,
            )
        )
    return tokens


class QueryNode:
    """Base class for parsed query AST nodes."""

    def to_dict(self) -> dict[str, Any]:
        raise NotImplementedError


@dataclass(frozen=True, slots=True)
class MatchAllQuery(QueryNode):
    """Query node matching every indexed document."""

    def to_dict(self) -> dict[str, Any]:
        return {"type": "match_all"}


@dataclass(frozen=True, slots=True)
class NoMatchQuery(QueryNode):
    """Query node that matches no documents."""

    raw: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"type": "no_match", "raw": self.raw}


@dataclass(frozen=True, slots=True)
class TermQuery(QueryNode):
    """A single normalized term, optionally restricted to one field."""

    term: str
    field: str | None = None
    raw: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"type": "term", "term": self.term, "field": self.field, "raw": self.raw}


@dataclass(frozen=True, slots=True)
class PhraseQuery(QueryNode):
    """An ordered sequence of terms with relative position offsets."""

    terms: tuple[str, ...]
    offsets: tuple[int, ...] = ()
    field: str | None = None
    raw: str = ""

    def __post_init__(self) -> None:
        terms = tuple(self.terms)
        offsets = tuple(self.offsets) if self.offsets else tuple(range(len(terms)))
        if len(terms) != len(offsets):
            raise ValueError("phrase terms and offsets must have the same length")
        object.__setattr__(self, "terms", terms)
        object.__setattr__(self, "offsets", offsets)

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": "phrase",
            "terms": list(self.terms),
            "offsets": list(self.offsets),
            "field": self.field,
            "raw": self.raw,
        }


@dataclass(frozen=True, slots=True)
class WildcardQuery(QueryNode):
    """A prefix wildcard query."""

    prefix: str
    field: str | None = None
    raw: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": "wildcard",
            "prefix": self.prefix,
            "field": self.field,
            "raw": self.raw,
        }


@dataclass(frozen=True, slots=True)
class FieldQuery(QueryNode):
    """A field-scoped expression such as ``title:(foo OR bar)``."""

    field: str
    child: QueryNode

    def to_dict(self) -> dict[str, Any]:
        return {"type": "field", "field": self.field, "child": self.child.to_dict()}


@dataclass(frozen=True, slots=True)
class AndQuery(QueryNode):
    """Logical conjunction of child queries."""

    children: tuple[QueryNode, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        object.__setattr__(self, "children", tuple(self.children))

    def to_dict(self) -> dict[str, Any]:
        return {"type": "and", "children": [child.to_dict() for child in self.children]}


@dataclass(frozen=True, slots=True)
class OrQuery(QueryNode):
    """Logical disjunction of child queries."""

    children: tuple[QueryNode, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        object.__setattr__(self, "children", tuple(self.children))

    def to_dict(self) -> dict[str, Any]:
        return {"type": "or", "children": [child.to_dict() for child in self.children]}


@dataclass(frozen=True, slots=True)
class NotQuery(QueryNode):
    """Logical negation of a child query."""

    child: QueryNode

    def to_dict(self) -> dict[str, Any]:
        return {"type": "not", "child": self.child.to_dict()}


TermNode = TermQuery
PhraseNode = PhraseQuery
WildcardNode = WildcardQuery
FieldNode = FieldQuery
AndNode = AndQuery
OrNode = OrQuery
NotNode = NotQuery
MatchAll = MatchAllQuery


@dataclass(frozen=True, slots=True)
class _Lexeme:
    kind: str
    value: str
    start: int
    end: int


def _lex(query: str) -> list[_Lexeme]:
    lexemes: list[_Lexeme] = []
    index = 0
    length = len(query)
    while index < length:
        character = query[index]
        if character.isspace():
            index += 1
            continue
        if character in "():":
            lexemes.append(_Lexeme(character, character, index, index + 1))
            index += 1
            continue
        if character == '"':
            start = index
            index += 1
            parts: list[str] = []
            while index < length:
                current = query[index]
                if current == "\\" and index + 1 < length:
                    parts.append(query[index + 1])
                    index += 2
                    continue
                if current == '"':
                    index += 1
                    break
                parts.append(current)
                index += 1
            else:
                raise QuerySyntaxError(
                    f"Unterminated quoted phrase at position {start}",
                    position=start,
                    query=query,
                )
            lexemes.append(_Lexeme("QUOTED", "".join(parts), start, index))
            continue
        if character == "*":
            raise QuerySyntaxError(
                f"Wildcard must follow a prefix at position {index}",
                position=index,
                query=query,
            )
        if character == "-" and (
            index + 1 < length and not query[index + 1].isspace() and (
                index == 0 or query[index - 1].isspace() or query[index - 1] in "("
            )
        ):
            lexemes.append(_Lexeme("MINUS", "-", index, index + 1))
            index += 1
            continue
        start = index
        while index < length and not query[index].isspace() and query[index] not in '():*"':
            index += 1
        if index < length and query[index] == "*":
            index += 1
            while index < length and not query[index].isspace() and query[index] not in '():"':
                index += 1
        value = query[start:index]
        upper = value.upper()
        if upper in _OPERATORS:
            lexemes.append(_Lexeme(upper, value, start, index))
        else:
            lexemes.append(_Lexeme("WORD", value, start, index))
    return lexemes


class _Parser:
    def __init__(
        self,
        query: str,
        *,
        stop_words: Iterable[str] | None,
        stem: bool,
    ) -> None:
        self.query = query
        self.stop_words = normalize_stop_words(stop_words)
        self.stem = stem
        self.lexemes = _lex(query)
        self.index = 0

    def parse(self) -> QueryNode:
        if not self.lexemes:
            return MatchAllQuery()
        node = self._parse_or()
        if self._peek() is not None:
            token = self._peek()
            raise QuerySyntaxError(
                f"Unexpected token {token.value!r} at position {token.start}",
                position=token.start,
                query=self.query,
            )
        return node

    def _peek(self, offset: int = 0) -> _Lexeme | None:
        position = self.index + offset
        return self.lexemes[position] if position < len(self.lexemes) else None

    def _advance(self) -> _Lexeme:
        token = self._peek()
        if token is None:
            raise QuerySyntaxError(
                f"Unexpected end of query at position {len(self.query)}",
                position=len(self.query),
                query=self.query,
            )
        self.index += 1
        return token

    def _parse_or(self) -> QueryNode:
        children = [self._parse_and()]
        while self._peek() is not None and self._peek().kind == "OR":
            self._advance()
            children.append(self._parse_and())
        if len(children) == 1:
            return children[0]
        flat: list[QueryNode] = []
        for child in children:
            flat.extend(child.children if isinstance(child, OrQuery) else (child,))
        return OrQuery(tuple(flat))

    def _parse_and(self) -> QueryNode:
        children = [self._parse_not()]
        while True:
            token = self._peek()
            if token is None or token.kind in {"OR", ")"}:
                break
            if token.kind == "AND":
                self._advance()
            elif token.kind in {"WORD", "QUOTED", "(", "NOT", "MINUS"}:
                pass
            else:
                break
            if self._peek() is None:
                raise QuerySyntaxError(
                    f"Expected expression at position {len(self.query)}",
                    position=len(self.query),
                    query=self.query,
                )
            children.append(self._parse_not())
        if len(children) == 1:
            return children[0]
        flat: list[QueryNode] = []
        for child in children:
            flat.extend(child.children if isinstance(child, AndQuery) else (child,))
        return AndQuery(tuple(flat))

    def _parse_not(self) -> QueryNode:
        token = self._peek()
        if token is not None and token.kind in {"NOT", "MINUS"}:
            self._advance()
            child = self._parse_not()
            return NotQuery(child)
        return self._parse_primary()

    def _parse_primary(self) -> QueryNode:
        token = self._peek()
        if token is None:
            raise QuerySyntaxError(
                f"Expected expression at position {len(self.query)}",
                position=len(self.query),
                query=self.query,
            )
        if token.kind == "(":
            self._advance()
            if self._peek() is not None and self._peek().kind == ")":
                closing = self._peek()
                raise QuerySyntaxError(
                    f"Empty group at position {closing.start}",
                    position=closing.start,
                    query=self.query,
                )
            child = self._parse_or()
            closing = self._peek()
            if closing is None or closing.kind != ")":
                raise QuerySyntaxError(
                    f"Unclosed parenthesis at position {token.start}",
                    position=token.start,
                    query=self.query,
                )
            self._advance()
            return child
        if token.kind == ")":
            raise QuerySyntaxError(
                f"Unexpected closing parenthesis at position {token.start}",
                position=token.start,
                query=self.query,
            )
        if token.kind in {"AND", "OR"}:
            raise QuerySyntaxError(
                f"Unexpected operator {token.value!r} at position {token.start}",
                position=token.start,
                query=self.query,
            )
        if token.kind in {"WORD", "QUOTED"} and self._peek(1) is not None and self._peek(1).kind == ":":
            field_token = self._advance()
            if field_token.kind != "WORD" or not _FIELD_NAME.fullmatch(field_token.value):
                raise QuerySyntaxError(
                    f"Invalid field name {field_token.value!r} at position {field_token.start}",
                    position=field_token.start,
                    query=self.query,
                )
            self._advance()
            field_name = field_token.value.lower()
            value_token = self._peek()
            if value_token is None:
                raise QuerySyntaxError(
                    f"Expected field value at position {len(self.query)}",
                    position=len(self.query),
                    query=self.query,
                )
            if value_token.kind == "(":
                child = self._parse_primary()
                return FieldQuery(field_name, child)
            return self._parse_constraint(field=field_name)
        if token.kind == "NOT":
            self._advance()
            return NotQuery(self._parse_not())
        if token.kind == "WORD":
            self._advance()
            return self._word_constraint(token.value, token.start, field=None)
        if token.kind == "QUOTED":
            self._advance()
            return self._phrase_constraint(token.value, token.start, field=None)
        raise QuerySyntaxError(
            f"Unexpected token {token.value!r} at position {token.start}",
            position=token.start,
            query=self.query,
        )

    def _parse_constraint(self, *, field: str) -> QueryNode:
        token = self._advance()
        if token.kind == "QUOTED":
            return self._phrase_constraint(token.value, token.start, field=field)
        if token.kind in {"WORD", "AND", "OR", "NOT"}:
            return self._word_constraint(token.value, token.start, field=field)
        raise QuerySyntaxError(
            f"Invalid field value at position {token.start}",
            position=token.start,
            query=self.query,
        )

    def _word_constraint(self, raw: str, start: int, *, field: str | None) -> QueryNode:
        if "*" in raw:
            if raw.count("*") != 1 or not raw.endswith("*") or len(raw) == 1:
                star_position = start + raw.index("*")
                raise QuerySyntaxError(
                    f"Invalid wildcard at position {star_position}",
                    position=star_position,
                    query=self.query,
                )
            prefix = raw[:-1].lower()
            if not prefix:
                raise QuerySyntaxError(
                    f"Wildcard prefix is empty at position {start}",
                    position=start,
                    query=self.query,
                )
            return WildcardQuery(prefix=prefix, field=field, raw=raw)
        tokens = tokenize(
            raw,
            field=field,
            stop_words=self.stop_words,
            stem=self.stem,
        )
        if not tokens:
            return NoMatchQuery(raw=raw)
        if len(tokens) == 1:
            return TermQuery(term=tokens[0].term, field=field, raw=raw)
        children = tuple(
            TermQuery(term=token.term, field=field, raw=token.raw) for token in tokens
        )
        return AndQuery(children)

    def _phrase_constraint(self, raw: str, start: int, *, field: str | None) -> QueryNode:
        tokens = tokenize(
            raw,
            field=field,
            stop_words=self.stop_words,
            stem=self.stem,
        )
        if not tokens:
            return NoMatchQuery(raw=raw)
        base = tokens[0].position
        offsets = tuple(token.position - base for token in tokens)
        return PhraseQuery(
            terms=tuple(token.term for token in tokens),
            offsets=offsets,
            field=field,
            raw=raw,
        )


def parse_query(
    query: str,
    *,
    stop_words: Iterable[str] | None = None,
    stem: bool = True,
) -> QueryNode:
    """Parse a query string into an AST with positional syntax errors."""

    if not isinstance(query, str):
        raise TypeError("query must be a string")
    return _Parser(query, stop_words=stop_words, stem=stem).parse()


parse = parse_query


def collect_terms(node: QueryNode) -> tuple[str, ...]:
    """Collect positive query terms in deterministic traversal order."""

    found: list[str] = []
    seen: set[str] = set()

    def visit(current: QueryNode) -> None:
        if isinstance(current, TermQuery):
            candidates = (current.term,)
        elif isinstance(current, PhraseQuery):
            candidates = current.terms
        else:
            candidates = ()
        for term in candidates:
            if term not in seen:
                seen.add(term)
                found.append(term)
        if isinstance(current, AndQuery) or isinstance(current, OrQuery):
            for child in current.children:
                visit(child)
        elif isinstance(current, (NotQuery, FieldQuery)):
            if isinstance(current, FieldQuery):
                visit(current.child)

    visit(node)
    return tuple(found)
