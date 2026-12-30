"""A bounded, position-aware tokenizer for FlowForge expressions."""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum
from typing import Any

from .errors import LexError, SourcePosition

DEFAULT_MAX_INPUT_LENGTH = 10_000
DEFAULT_MAX_TOKEN_COUNT = 2_048
MAX_NUMBER_LITERAL_LENGTH = 256


class TokenType(str, Enum):
    """Stable token kinds produced by :class:`Lexer`."""

    NUMBER = "NUMBER"
    STRING = "STRING"
    IDENTIFIER = "IDENTIFIER"
    TRUE = "TRUE"
    FALSE = "FALSE"
    NULL = "NULL"
    AND = "AND"
    OR = "OR"
    NOT = "NOT"
    IN = "IN"
    PLUS = "PLUS"
    MINUS = "MINUS"
    STAR = "STAR"
    SLASH = "SLASH"
    FLOOR_DIV = "FLOOR_DIV"
    PERCENT = "PERCENT"
    POWER = "POWER"
    EQ = "EQ"
    NE = "NE"
    LT = "LT"
    LE = "LE"
    GT = "GT"
    GE = "GE"
    QUESTION = "QUESTION"
    COLON = "COLON"
    COALESCE = "COALESCE"
    LPAREN = "LPAREN"
    RPAREN = "RPAREN"
    LBRACKET = "LBRACKET"
    RBRACKET = "RBRACKET"
    COMMA = "COMMA"
    DOT = "DOT"
    EOF = "EOF"


_KEYWORDS: dict[str, TokenType] = {
    "true": TokenType.TRUE,
    "false": TokenType.FALSE,
    "null": TokenType.NULL,
    "and": TokenType.AND,
    "or": TokenType.OR,
    "not": TokenType.NOT,
    "in": TokenType.IN,
}

_SINGLE_CHAR_TOKENS: dict[str, TokenType] = {
    "+": TokenType.PLUS,
    "-": TokenType.MINUS,
    "*": TokenType.STAR,
    "/": TokenType.SLASH,
    "%": TokenType.PERCENT,
    "?": TokenType.QUESTION,
    ":": TokenType.COLON,
    "(": TokenType.LPAREN,
    ")": TokenType.RPAREN,
    "[": TokenType.LBRACKET,
    "]": TokenType.RBRACKET,
    ",": TokenType.COMMA,
    ".": TokenType.DOT,
}

_TWO_CHAR_TOKENS: dict[str, TokenType] = {
    "//": TokenType.FLOOR_DIV,
    "**": TokenType.POWER,
    "==": TokenType.EQ,
    "!=": TokenType.NE,
    "<=": TokenType.LE,
    ">=": TokenType.GE,
    "??": TokenType.COALESCE,
}

_SIMPLE_ESCAPES: dict[str, str] = {
    "\\": "\\",
    "'": "'",
    '"': '"',
    "/": "/",
    "a": "\a",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "b": "\b",
    "f": "\f",
    "v": "\v",
    "0": "\0",
}


@dataclass(frozen=True, slots=True)
class Token:
    """One immutable token with decoded value, raw lexeme, and source position."""

    type: TokenType
    value: Any
    lexeme: str
    position: SourcePosition

    @property
    def kind(self) -> TokenType:
        """Alias for :attr:`type` for callers that prefer ``kind``."""

        return self.type

    @property
    def line(self) -> int:
        """Return the token's one-based source line."""

        return self.position.line

    @property
    def column(self) -> int:
        """Return the token's one-based source column."""

        return self.position.column

    @property
    def offset(self) -> int:
        """Return the token's zero-based character offset."""

        return self.position.offset


class Lexer:
    """Tokenize expression source without dynamic code execution.

    The lexer enforces both character and token budgets. Number literals must
    be finite decimal integers or floats; ``nan``/``inf`` names and numeric
    overflow are rejected at tokenization time.
    """

    __slots__ = (
        "_source",
        "_length",
        "_offset",
        "_line",
        "_column",
        "_max_input_length",
        "_max_token_count",
    )

    def __init__(
        self,
        source: str,
        *,
        max_input_length: int = DEFAULT_MAX_INPUT_LENGTH,
        max_token_count: int = DEFAULT_MAX_TOKEN_COUNT,
    ) -> None:
        if not isinstance(source, str):
            raise TypeError("Expression source must be a string")
        if max_input_length < 0:
            raise ValueError("max_input_length must be non-negative")
        if max_token_count < 0:
            raise ValueError("max_token_count must be non-negative")
        self._source = source
        self._length = len(source)
        self._offset = 0
        self._line = 1
        self._column = 1
        self._max_input_length = max_input_length
        self._max_token_count = max_token_count

    def tokenize(self) -> list[Token]:
        """Return all tokens, ending with an ``EOF`` token."""

        if self._length > self._max_input_length:
            raise LexError(
                f"Expression length {self._length} exceeds limit "
                f"{self._max_input_length}",
                position=SourcePosition(
                    offset=self._max_input_length, line=1, column=self._max_input_length + 1
                ),
            )

        tokens: list[Token] = []
        while self._offset < self._length:
            character = self._source[self._offset]
            if character.isspace():
                self._advance_whitespace()
                continue
            if character in ("'", '"'):
                token = self._scan_string(character)
            elif character.isdigit():
                token = self._scan_number()
            elif character.isalpha() or character == "_":
                token = self._scan_identifier()
            else:
                token = self._scan_operator()
            tokens.append(token)
            if len(tokens) > self._max_token_count:
                raise LexError(
                    f"Token count exceeds limit {self._max_token_count}",
                    position=token.position,
                )

        tokens.append(
            Token(
                type=TokenType.EOF,
                value=None,
                lexeme="",
                position=self._position(),
            )
        )
        return tokens

    def _position(self) -> SourcePosition:
        return SourcePosition(
            offset=self._offset,
            line=self._line,
            column=self._column,
        )

    def _advance(self) -> str:
        character = self._source[self._offset]
        self._offset += 1
        if character == "\n":
            self._line += 1
            self._column = 1
        else:
            self._column += 1
        return character

    def _advance_whitespace(self) -> None:
        while self._offset < self._length and self._source[self._offset].isspace():
            character = self._source[self._offset]
            if character == "\r":
                self._offset += 1
                if self._offset < self._length and self._source[self._offset] == "\n":
                    self._offset += 1
                self._line += 1
                self._column = 1
            else:
                self._advance()

    def _scan_string(self, quote: str) -> Token:
        start = self._position()
        start_offset = self._offset
        self._advance()
        characters: list[str] = []

        while self._offset < self._length:
            character = self._source[self._offset]
            if character == quote:
                self._advance()
                return Token(
                    type=TokenType.STRING,
                    value="".join(characters),
                    lexeme=self._source[start_offset : self._offset],
                    position=start,
                )
            if character in ("\n", "\r"):
                raise LexError(
                    "Unterminated string literal",
                    position=self._position(),
                    character=character,
                )
            if character == "\\":
                characters.append(self._scan_escape(start))
                continue
            characters.append(self._advance())

        raise LexError("Unterminated string literal", position=start)

    def _scan_escape(self, string_start: SourcePosition) -> str:
        escape_position = self._position()
        self._advance()
        if self._offset >= self._length:
            raise LexError("Unterminated string escape", position=string_start)
        marker = self._advance()
        if marker in _SIMPLE_ESCAPES:
            return _SIMPLE_ESCAPES[marker]
        if marker in ("x", "u", "U"):
            digits = {"x": 2, "u": 4, "U": 8}[marker]
            return self._scan_unicode_escape(escape_position, digits)
        raise LexError(
            f"Invalid string escape \\{marker}",
            position=escape_position,
            character=marker,
        )

    def _scan_unicode_escape(self, position: SourcePosition, digits: int) -> str:
        if self._offset + digits > self._length:
            raise LexError("Incomplete unicode escape", position=position)
        raw = self._source[self._offset : self._offset + digits]
        if any(character not in "0123456789abcdefABCDEF" for character in raw):
            raise LexError(
                f"Invalid hexadecimal escape {raw!r}",
                position=position,
            )
        for _ in range(digits):
            self._advance()
        codepoint = int(raw, 16)
        if codepoint > 0x10FFFF or 0xD800 <= codepoint <= 0xDFFF:
            raise LexError(
                f"Invalid character code point U+{codepoint:04X}",
                position=position,
            )
        return chr(codepoint)

    def _scan_number(self) -> Token:
        start = self._position()
        start_offset = self._offset
        while self._offset < self._length and self._source[self._offset].isdigit():
            self._advance()

        is_float = False
        if (
            self._offset + 1 < self._length
            and self._source[self._offset] == "."
            and self._source[self._offset + 1].isdigit()
        ):
            is_float = True
            self._advance()
            while self._offset < self._length and self._source[self._offset].isdigit():
                self._advance()

        if self._offset < self._length and self._source[self._offset] in ("e", "E"):
            is_float = True
            exponent_position = self._position()
            self._advance()
            if self._offset < self._length and self._source[self._offset] in ("+", "-"):
                self._advance()
            exponent_start = self._offset
            while self._offset < self._length and self._source[self._offset].isdigit():
                self._advance()
            if exponent_start == self._offset:
                raise LexError(
                    "Invalid numeric exponent", position=exponent_position
                )

        lexeme = self._source[start_offset : self._offset]
        if len(lexeme) > MAX_NUMBER_LITERAL_LENGTH:
            raise LexError(
                f"Numeric literal exceeds {MAX_NUMBER_LITERAL_LENGTH} characters",
                position=start,
            )

        try:
            value: int | float
            value = float(lexeme) if is_float else int(lexeme)
        except (OverflowError, ValueError) as exc:
            raise LexError("Invalid numeric literal", position=start) from exc
        if isinstance(value, float) and not math.isfinite(value):
            raise LexError(
                "Numeric literal must be finite; inf/nan are not supported",
                position=start,
            )
        return Token(
            type=TokenType.NUMBER,
            value=value,
            lexeme=lexeme,
            position=start,
        )

    def _scan_identifier(self) -> Token:
        start = self._position()
        start_offset = self._offset
        while self._offset < self._length:
            character = self._source[self._offset]
            if not (character.isalnum() or character == "_"):
                break
            self._advance()
        lexeme = self._source[start_offset : self._offset]
        lowered = lexeme.lower()
        if lowered in {"nan", "inf", "infinity"}:
            raise LexError(
                "Numeric literals must be finite; inf/nan are not supported",
                position=start,
                character=lexeme,
            )
        token_type = _KEYWORDS.get(lexeme, TokenType.IDENTIFIER)
        if token_type is TokenType.TRUE:
            value: Any = True
        elif token_type is TokenType.FALSE:
            value = False
        elif token_type is TokenType.NULL:
            value = None
        else:
            value = lexeme
        return Token(type=token_type, value=value, lexeme=lexeme, position=start)

    def _scan_operator(self) -> Token:
        start = self._position()
        start_offset = self._offset
        two_character = self._source[self._offset : self._offset + 2]
        if two_character in _TWO_CHAR_TOKENS:
            self._advance()
            self._advance()
            return Token(
                type=_TWO_CHAR_TOKENS[two_character],
                value=two_character,
                lexeme=two_character,
                position=start,
            )

        character = self._source[self._offset]
        single_type = _SINGLE_CHAR_TOKENS.get(character)
        if single_type is not None:
            self._advance()
            return Token(
                type=single_type,
                value=character,
                lexeme=character,
                position=start,
            )

        if character in ("<", ">"):
            self._advance()
            token_type = TokenType.LT if character == "<" else TokenType.GT
            return Token(
                type=token_type,
                value=character,
                lexeme=character,
                position=start,
            )

        self._advance()
        raise LexError(
            f"Unexpected character {character!r}",
            position=start,
            character=character,
        )


def tokenize(
    source: str,
    *,
    max_input_length: int = DEFAULT_MAX_INPUT_LENGTH,
    max_token_count: int = DEFAULT_MAX_TOKEN_COUNT,
) -> list[Token]:
    """Tokenize ``source`` with secure default limits."""

    return Lexer(
        source,
        max_input_length=max_input_length,
        max_token_count=max_token_count,
    ).tokenize()


__all__ = [
    "DEFAULT_MAX_INPUT_LENGTH",
    "DEFAULT_MAX_TOKEN_COUNT",
    "MAX_NUMBER_LITERAL_LENGTH",
    "Lexer",
    "Token",
    "TokenType",
    "tokenize",
]
