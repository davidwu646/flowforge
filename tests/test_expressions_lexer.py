"""Tests for the FlowForge expression lexer and package exports."""

from __future__ import annotations

import unittest
from dataclasses import FrozenInstanceError

import flowforge.expressions as expressions
from flowforge.expressions import (
    DEFAULT_MAX_INPUT_LENGTH,
    DEFAULT_MAX_TOKEN_COUNT,
    MAX_NUMBER_LITERAL_LENGTH,
    LexError,
    Lexer,
    SourcePosition,
    Token,
    TokenType,
    errors,
    evaluator,
    functions,
    lexer,
    parser,
    tokenize,
)


class PublicApiTests(unittest.TestCase):
    def test_package_exports_every_module_public_name_once(self) -> None:
        expected = set(errors.__all__)
        for module in (lexer, parser, evaluator, functions):
            expected.update(module.__all__)

        self.assertEqual(set(expressions.__all__), expected)
        self.assertEqual(len(expressions.__all__), len(set(expressions.__all__)))
        for name in expressions.__all__:
            with self.subTest(name=name):
                self.assertTrue(hasattr(expressions, name))


class LexerTokenTests(unittest.TestCase):
    def test_empty_input_produces_only_eof(self) -> None:
        tokens = tokenize("")
        self.assertEqual(len(tokens), 1)
        self.assertIs(tokens[0].type, TokenType.EOF)
        self.assertIsNone(tokens[0].value)
        self.assertEqual(tokens[0].lexeme, "")
        self.assertEqual(tokens[0].position, SourcePosition(0, 1, 1))

    def test_whitespace_is_skipped_and_eof_position_is_tracked(self) -> None:
        tokens = tokenize(" \t\n  ")
        self.assertEqual(len(tokens), 1)
        self.assertEqual(tokens[0].position, SourcePosition(5, 2, 3))

    def test_keywords_decode_values_and_types(self) -> None:
        tokens = tokenize("true false null and or not in")
        pairs = [(token.type, token.value, token.lexeme) for token in tokens[:-1]]
        self.assertEqual(
            pairs,
            [
                (TokenType.TRUE, True, "true"),
                (TokenType.FALSE, False, "false"),
                (TokenType.NULL, None, "null"),
                (TokenType.AND, "and", "and"),
                (TokenType.OR, "or", "or"),
                (TokenType.NOT, "not", "not"),
                (TokenType.IN, "in", "in"),
            ],
        )
        self.assertIs(tokens[-1].type, TokenType.EOF)

    def test_all_punctuation_and_operators_are_tokenized(self) -> None:
        source = "+ - * / // % ** == != < <= > >= ? : ?? ( ) [ ] , ."
        tokens = tokenize(source)
        self.assertEqual(
            [token.type for token in tokens[:-1]],
            [
                TokenType.PLUS,
                TokenType.MINUS,
                TokenType.STAR,
                TokenType.SLASH,
                TokenType.FLOOR_DIV,
                TokenType.PERCENT,
                TokenType.POWER,
                TokenType.EQ,
                TokenType.NE,
                TokenType.LT,
                TokenType.LE,
                TokenType.GT,
                TokenType.GE,
                TokenType.QUESTION,
                TokenType.COLON,
                TokenType.COALESCE,
                TokenType.LPAREN,
                TokenType.RPAREN,
                TokenType.LBRACKET,
                TokenType.RBRACKET,
                TokenType.COMMA,
                TokenType.DOT,
            ],
        )

    def test_identifiers_allow_alphanumeric_and_underscores(self) -> None:
        tokens = tokenize("alpha_1 _private name2 café True")
        self.assertEqual(
            [(token.type, token.value) for token in tokens[:-1]],
            [
                (TokenType.IDENTIFIER, "alpha_1"),
                (TokenType.IDENTIFIER, "_private"),
                (TokenType.IDENTIFIER, "name2"),
                (TokenType.IDENTIFIER, "café"),
                (TokenType.IDENTIFIER, "True"),
            ],
        )

    def test_integer_float_and_exponent_literals(self) -> None:
        tokens = tokenize("0 42 3.14 1e3 2.5E-2")
        values = [token.value for token in tokens[:-1]]
        self.assertEqual(values, [0, 42, 3.14, 1000.0, 0.025])
        self.assertTrue(all(type(value) is not bool for value in values))
        self.assertTrue(all(token.type is TokenType.NUMBER for token in tokens[:-1]))

    def test_rejects_non_finite_float_overflow(self) -> None:
        with self.assertRaises(LexError) as caught:
            tokenize("1e309")
        self.assertIn("finite", str(caught.exception))
        self.assertEqual(caught.exception.position, SourcePosition(0, 1, 1))

    def test_rejects_inf_and_nan_names_case_insensitively(self) -> None:
        for name in ("nan", "NaN", "inf", "INF", "infinity", "Infinity"):
            with self.subTest(name=name):
                with self.assertRaises(LexError) as caught:
                    tokenize(name)
                self.assertEqual(caught.exception.details.get("character"), name)

    def test_rejects_invalid_numeric_exponents(self) -> None:
        for source in ("1e", "1e+", "1e-"):
            with self.subTest(source=source):
                with self.assertRaises(LexError) as caught:
                    tokenize(source)
                self.assertIn("exponent", str(caught.exception).lower())
                self.assertEqual(caught.exception.position.column, 2)

    def test_rejects_oversized_numeric_literal_but_accepts_limit(self) -> None:
        accepted = tokenize("1" * MAX_NUMBER_LITERAL_LENGTH)
        self.assertEqual(len(str(accepted[0].value)), MAX_NUMBER_LITERAL_LENGTH)
        with self.assertRaises(LexError):
            tokenize("1" * (MAX_NUMBER_LITERAL_LENGTH + 1))

    def test_rejects_bare_dot_without_leading_digit_as_number(self) -> None:
        tokens = tokenize(".5")
        self.assertIs(tokens[0].type, TokenType.DOT)
        self.assertIs(tokens[1].type, TokenType.NUMBER)

    def test_tokenizes_simple_string_escapes(self) -> None:
        source = r"""'\n\t\r\b\f\v\0\\\/\''"""
        token = tokenize(source)[0]
        self.assertIs(token.type, TokenType.STRING)
        self.assertEqual(token.value, "\n\t\r\b\f\v\0\\/'")

    def test_tokenizes_double_quoted_string_and_escaped_quote(self) -> None:
        token = tokenize(r'"quote: \" ok"')[0]
        self.assertEqual(token.value, 'quote: " ok')

    def test_tokenizes_unicode_escapes(self) -> None:
        source = r"""'\x41\u03bb\U0001F600'"""
        token = tokenize(source)[0]
        self.assertEqual(token.value, "Aλ😀")

    def test_rejects_invalid_string_escape(self) -> None:
        with self.assertRaises(LexError) as caught:
            tokenize(r"'\q'")
        self.assertEqual(caught.exception.position, SourcePosition(1, 1, 2))
        self.assertEqual(caught.exception.character, "q")

    def test_rejects_incomplete_and_invalid_unicode_escapes(self) -> None:
        for source in (r"'\u12'", r"'\x4'"):
            with self.subTest(source=source):
                with self.assertRaises(LexError):
                    tokenize(source)
        with self.assertRaises(LexError) as caught:
            tokenize(r"'\u12G4'")
        self.assertIn("hexadecimal", str(caught.exception).lower())

    def test_rejects_surrogate_and_out_of_range_unicode_codepoints(self) -> None:
        for source in (r"'\uD800'", r"'\U00110000'"):
            with self.subTest(source=source):
                with self.assertRaises(LexError) as caught:
                    tokenize(source)
                self.assertIn("code point", str(caught.exception).lower())

    def test_rejects_unterminated_strings_at_eof_and_newline(self) -> None:
        with self.assertRaises(LexError) as eof_error:
            tokenize("'abc")
        self.assertEqual(eof_error.exception.position, SourcePosition(0, 1, 1))

        with self.assertRaises(LexError) as newline_error:
            tokenize("'abc\n'")
        self.assertEqual(newline_error.exception.position, SourcePosition(4, 1, 5))
        self.assertEqual(newline_error.exception.character, "\n")

    def test_rejects_unexpected_character_with_position_details(self) -> None:
        with self.assertRaises(LexError) as caught:
            tokenize("1 @ 2")
        error = caught.exception
        self.assertEqual(error.code, "EXPRESSION_LEX_ERROR")
        self.assertEqual(error.position, SourcePosition(2, 1, 3))
        self.assertEqual(error.character, "@")
        self.assertEqual(error.details["character"], "@")
        self.assertIn("line 1, column 3", str(error))

    def test_tracks_positions_across_lines(self) -> None:
        tokens = tokenize("a +\n  b")
        self.assertEqual(tokens[0].position, SourcePosition(0, 1, 1))
        self.assertEqual(tokens[1].position, SourcePosition(2, 1, 3))
        self.assertEqual(tokens[2].position, SourcePosition(6, 2, 3))
        self.assertEqual(tokens[-1].position, SourcePosition(7, 2, 4))

    def test_tracks_crlf_and_lone_cr_line_breaks(self) -> None:
        tokens = tokenize("a\r\nb\nc\rd")
        self.assertEqual(
            [token.position for token in tokens],
            [
                SourcePosition(0, 1, 1),
                SourcePosition(3, 2, 1),
                SourcePosition(5, 3, 1),
                SourcePosition(7, 4, 1),
                SourcePosition(8, 4, 2),
            ],
        )

    def test_token_convenience_properties_and_immutability(self) -> None:
        token = tokenize("value")[0]
        self.assertIs(token.kind, TokenType.IDENTIFIER)
        self.assertEqual(token.line, 1)
        self.assertEqual(token.column, 1)
        self.assertEqual(token.offset, 0)
        with self.assertRaises(FrozenInstanceError):
            token.value = "changed"  # type: ignore[misc]
        position = SourcePosition(5, 2, 3)
        self.assertEqual(position.col, 3)
        self.assertEqual(position.to_dict(), {"offset": 5, "line": 2, "column": 3})

    def test_token_type_is_string_enum(self) -> None:
        self.assertIsInstance(TokenType.NUMBER, str)
        self.assertEqual(TokenType.NUMBER, "NUMBER")
        self.assertEqual(TokenType.NUMBER.value, "NUMBER")

    def test_enforces_max_input_length(self) -> None:
        with self.assertRaises(LexError) as caught:
            tokenize("12345", max_input_length=4)
        self.assertEqual(caught.exception.position.column, 5)
        self.assertEqual(len(tokenize("12345", max_input_length=5)), 2)

    def test_enforces_max_token_count_without_counting_eof(self) -> None:
        self.assertEqual(len(tokenize("1 + 2", max_token_count=3)), 4)
        with self.assertRaises(LexError) as caught:
            tokenize("1 + 2", max_token_count=2)
        self.assertIn("Token count", str(caught.exception))
        self.assertEqual(len(tokenize("", max_token_count=0)), 1)

    def test_lexer_constructor_validation(self) -> None:
        with self.assertRaises(TypeError):
            Lexer(123)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            Lexer("", max_input_length=-1)
        with self.assertRaises(ValueError):
            Lexer("", max_token_count=-1)

    def test_defaults_match_documented_constants(self) -> None:
        self.assertEqual(DEFAULT_MAX_INPUT_LENGTH, 10_000)
        self.assertEqual(DEFAULT_MAX_TOKEN_COUNT, 2_048)
        with self.assertRaises(LexError):
            tokenize("1" * (DEFAULT_MAX_INPUT_LENGTH + 1))


if __name__ == "__main__":
    unittest.main()
