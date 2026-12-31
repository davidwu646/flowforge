import unittest

from flowforge.search import (
    AndQuery,
    FieldQuery,
    MatchAllQuery,
    NoMatchQuery,
    NotQuery,
    OrQuery,
    PhraseQuery,
    QueryNode,
    QuerySyntaxError,
    TermQuery,
    WildcardQuery,
    collect_terms,
    parse_query,
    stem_word,
    tokenize,
)


class TokenizerTests(unittest.TestCase):
    def terms(self, text, **kwargs):
        return [token.term for token in tokenize(text, **kwargs)]

    def test_english_lowercased(self):
        self.assertEqual(self.terms("Hello WORLD"), ["hello", "world"])

    def test_english_stop_words_removed(self):
        self.assertEqual(self.terms("the quick and brown"), ["quick", "brown"])

    def test_stop_word_positions_preserved(self):
        tokens = tokenize("quick and brown")
        self.assertEqual([token.position for token in tokens], [0, 2])

    def test_character_spans_preserved(self):
        tokens = tokenize("Hi, workflow!")
        self.assertEqual((tokens[1].start, tokens[1].end), (4, 12))

    def test_raw_text_preserved(self):
        token = tokenize("Running")[0]
        self.assertEqual(token.raw, "Running")
        self.assertEqual(token.text, "Running")

    def test_plural_suffix(self):
        self.assertEqual(stem_word("workflows"), "workflow")

    def test_ies_suffix(self):
        self.assertEqual(stem_word("cities"), "city")

    def test_es_suffix_after_x(self):
        self.assertEqual(stem_word("boxes"), "box")

    def test_es_suffix_after_s(self):
        self.assertEqual(stem_word("buses"), "bus")

    def test_es_suffix_after_ch(self):
        self.assertEqual(stem_word("watches"), "watch")

    def test_ing_suffix(self):
        self.assertEqual(stem_word("indexing"), "index")

    def test_ing_doubled_consonant(self):
        self.assertEqual(stem_word("running"), "run")

    def test_ed_suffix(self):
        self.assertEqual(stem_word("played"), "play")

    def test_ed_doubled_consonant(self):
        self.assertEqual(stem_word("stopped"), "stop")

    def test_ied_suffix(self):
        self.assertEqual(stem_word("studied"), "study")

    def test_ly_suffix(self):
        self.assertEqual(stem_word("quickly"), "quick")

    def test_short_word_unchanged(self):
        self.assertEqual(stem_word("go"), "go")

    def test_regular_word_unchanged(self):
        self.assertEqual(stem_word("workflow"), "workflow")

    def test_numbers_retained(self):
        self.assertEqual(self.terms("retry 3 times"), ["retry", "3", "time"])

    def test_punctuation_discarded(self):
        self.assertEqual(self.terms("alpha, beta! gamma"), ["alpha", "beta", "gamma"])

    def test_chinese_bigrams(self):
        self.assertEqual(self.terms("流程引擎"), ["流程", "程引", "引擎"])

    def test_chinese_single_character(self):
        self.assertEqual(self.terms("流"), ["流"])

    def test_chinese_bigram_positions(self):
        tokens = tokenize("流程引擎")
        self.assertEqual([token.position for token in tokens], [0, 1, 2])
        self.assertEqual([(token.start, token.end) for token in tokens], [(0, 2), (1, 3), (2, 4)])

    def test_chinese_punctuation_breaks_positions(self):
        tokens = tokenize("流程，引擎")
        self.assertEqual([token.term for token in tokens], ["流程", "引擎"])
        self.assertEqual([token.position for token in tokens], [0, 2])

    def test_mixed_language_positions(self):
        tokens = tokenize("go 流程")
        self.assertEqual([(token.term, token.position) for token in tokens], [("go", 0), ("流程", 1)])

    def test_chinese_stop_word_filter(self):
        self.assertNotIn("这个", self.terms("这个流程"))

    def test_field_is_attached(self):
        tokens = tokenize("hello", field="title")
        self.assertEqual(tokens[0].field, "title")

    def test_custom_stop_words(self):
        self.assertEqual(self.terms("foo bar", stop_words=["foo"]), ["bar"])

    def test_empty_stop_word_collection(self):
        self.assertEqual(self.terms("the and", stop_words=[]), ["the", "and"])

    def test_string_stop_words_supported(self):
        self.assertEqual(self.terms("hello world", stop_words="hello"), ["world"])

    def test_empty_text(self):
        self.assertEqual(tokenize(""), [])

    def test_non_string_text_rejected(self):
        with self.assertRaises(TypeError):
            tokenize(None)

    def test_stemming_can_be_disabled(self):
        self.assertEqual(self.terms("running", stem=False), ["running"])


class QueryParserTests(unittest.TestCase):
    def test_empty_query_is_match_all(self):
        self.assertIsInstance(parse_query(""), MatchAllQuery)

    def test_blank_query_is_match_all(self):
        self.assertIsInstance(parse_query("   "), MatchAllQuery)

    def test_single_term_normalized(self):
        node = parse_query("Running")
        self.assertIsInstance(node, TermQuery)
        self.assertEqual(node.term, "run")

    def test_implicit_and(self):
        node = parse_query("alpha beta")
        self.assertIsInstance(node, AndQuery)
        self.assertEqual([child.term for child in node.children], ["alpha", "beta"])

    def test_explicit_and(self):
        node = parse_query("alpha AND beta")
        self.assertIsInstance(node, AndQuery)
        self.assertEqual(len(node.children), 2)

    def test_or_query(self):
        node = parse_query("alpha OR beta")
        self.assertIsInstance(node, OrQuery)
        self.assertEqual(len(node.children), 2)

    def test_not_query(self):
        node = parse_query("NOT alpha")
        self.assertIsInstance(node, NotQuery)
        self.assertEqual(node.child.term, "alpha")

    def test_unary_minus_query(self):
        node = parse_query("-alpha")
        self.assertIsInstance(node, NotQuery)

    def test_and_binds_tighter_than_or(self):
        node = parse_query("alpha OR beta AND gamma")
        self.assertIsInstance(node, OrQuery)
        self.assertIsInstance(node.children[1], AndQuery)

    def test_not_binds_tighter_than_and(self):
        node = parse_query("NOT alpha AND beta")
        self.assertIsInstance(node, AndQuery)
        self.assertIsInstance(node.children[0], NotQuery)

    def test_parentheses_override_precedence(self):
        node = parse_query("(alpha OR beta) AND gamma")
        self.assertIsInstance(node, AndQuery)
        self.assertIsInstance(node.children[0], OrQuery)

    def test_adjacent_and_terms_flattened(self):
        node = parse_query("alpha beta gamma")
        self.assertIsInstance(node, AndQuery)
        self.assertEqual(len(node.children), 3)

    def test_adjacent_or_terms_flattened(self):
        node = parse_query("alpha OR beta OR gamma")
        self.assertIsInstance(node, OrQuery)
        self.assertEqual(len(node.children), 3)

    def test_keywords_case_insensitive(self):
        node = parse_query("alpha or beta and not gamma")
        self.assertIsInstance(node, OrQuery)

    def test_quoted_phrase(self):
        node = parse_query('"quick brown"')
        self.assertIsInstance(node, PhraseQuery)
        self.assertEqual(node.terms, ("quick", "brown"))

    def test_phrase_offsets_with_stop_word(self):
        node = parse_query('"quick the brown"')
        self.assertEqual(node.offsets, (0, 2))

    def test_single_word_phrase_stays_phrase(self):
        self.assertIsInstance(parse_query('"workflow"'), PhraseQuery)

    def test_escaped_quote_in_phrase(self):
        node = parse_query(r'"say \"hi\""')
        self.assertEqual(node.terms, ("say", "hi"))

    def test_field_term(self):
        node = parse_query("title:workflow")
        self.assertIsInstance(node, TermQuery)
        self.assertEqual(node.field, "title")

    def test_field_phrase(self):
        node = parse_query('title:"quick brown"')
        self.assertIsInstance(node, PhraseQuery)
        self.assertEqual(node.field, "title")

    def test_field_wildcard(self):
        node = parse_query("title:work*")
        self.assertIsInstance(node, WildcardQuery)
        self.assertEqual((node.prefix, node.field), ("work", "title"))

    def test_field_group(self):
        node = parse_query("title:(alpha OR beta)")
        self.assertIsInstance(node, FieldQuery)
        self.assertEqual(node.field, "title")
        self.assertIsInstance(node.child, OrQuery)

    def test_multiple_field_constraints(self):
        node = parse_query("title:alpha AND body:beta")
        self.assertEqual(node.children[0].field, "title")
        self.assertEqual(node.children[1].field, "body")

    def test_prefix_wildcard(self):
        node = parse_query("work*")
        self.assertIsInstance(node, WildcardQuery)
        self.assertEqual(node.prefix, "work")

    def test_wildcard_keyword_value(self):
        node = parse_query("title:AND", stop_words=[])
        self.assertIsInstance(node, TermQuery)
        self.assertEqual(node.term, "and")

    def test_stop_word_only_query_is_no_match(self):
        self.assertIsInstance(parse_query("the"), NoMatchQuery)

    def test_chinese_query_creates_bigram_and(self):
        node = parse_query("流程引擎")
        self.assertIsInstance(node, AndQuery)
        self.assertEqual([child.term for child in node.children], ["流程", "程引", "引擎"])

    def test_query_is_query_node(self):
        self.assertIsInstance(parse_query("alpha"), QueryNode)

    def test_collect_terms_excludes_negation(self):
        node = parse_query('alpha OR NOT beta OR "gamma delta"')
        self.assertEqual(collect_terms(node), ("alpha", "gamma", "delta"))

    def test_to_dict_roundtrip_shape(self):
        payload = parse_query("title:alpha").to_dict()
        self.assertEqual(payload["type"], "term")
        self.assertEqual(payload["field"], "title")

    def test_leading_wildcard_error_position(self):
        with self.assertRaises(QuerySyntaxError) as caught:
            parse_query("*alpha")
        self.assertEqual(caught.exception.position, 0)

    def test_infix_wildcard_error_position(self):
        with self.assertRaises(QuerySyntaxError) as caught:
            parse_query("alpha*beta")
        self.assertEqual(caught.exception.position, 5)

    def test_double_wildcard_rejected(self):
        with self.assertRaises(QuerySyntaxError) as caught:
            parse_query("alpha**")
        self.assertEqual(caught.exception.position, 5)

    def test_unterminated_quote_error_position(self):
        with self.assertRaises(QuerySyntaxError) as caught:
            parse_query('title:"alpha')
        self.assertEqual(caught.exception.position, 6)

    def test_trailing_and_error_position(self):
        with self.assertRaises(QuerySyntaxError) as caught:
            parse_query("alpha AND")
        self.assertEqual(caught.exception.position, 9)

    def test_double_or_error_position(self):
        with self.assertRaises(QuerySyntaxError) as caught:
            parse_query("alpha OR OR beta")
        self.assertEqual(caught.exception.position, 9)

    def test_unclosed_parenthesis_position(self):
        with self.assertRaises(QuerySyntaxError) as caught:
            parse_query("(alpha")
        self.assertEqual(caught.exception.position, 0)

    def test_unexpected_closing_parenthesis_position(self):
        with self.assertRaises(QuerySyntaxError) as caught:
            parse_query("alpha )")
        self.assertEqual(caught.exception.position, 6)

    def test_empty_group_error_position(self):
        with self.assertRaises(QuerySyntaxError) as caught:
            parse_query("()")
        self.assertEqual(caught.exception.position, 1)

    def test_missing_field_value_position(self):
        with self.assertRaises(QuerySyntaxError) as caught:
            parse_query("title:")
        self.assertEqual(caught.exception.position, 6)

    def test_invalid_field_name_position(self):
        with self.assertRaises(QuerySyntaxError) as caught:
            parse_query("1title:alpha")
        self.assertEqual(caught.exception.position, 0)

    def test_non_string_query_rejected(self):
        with self.assertRaises(TypeError):
            parse_query(None)


if __name__ == "__main__":
    unittest.main()
