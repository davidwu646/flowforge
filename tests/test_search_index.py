import unittest
from datetime import date, datetime, timezone

from flowforge.search import (
    DocumentNotFoundError,
    DuplicateDocumentError,
    FieldFilter,
    Filter,
    InvertedIndex,
    QuerySyntaxError,
    SearchDocument,
    SearchHit,
    SearchValidationError,
    parse_query,
)


class InvertedIndexSearchTests(unittest.TestCase):
    def test_add_and_search(self):
        index = InvertedIndex()
        index.add("one", {"title": "Workflow engine", "body": "deploy apps"})
        result = index.search("workflow")
        self.assertEqual((result.total, result[0].id), (1, "one"))

    def test_title_weight_beats_body(self):
        index = InvertedIndex()
        index.add("title", {"title": "engine", "body": "other"})
        index.add("body", {"title": "other", "body": "engine"})
        result = index.search("engine")
        self.assertEqual([hit.id for hit in result], ["title", "body"])
        self.assertGreater(result[0].score, result[1].score)

    def test_tags_are_searchable(self):
        index = InvertedIndex()
        index.add("one", {"title": "x", "tags": ["ops", "deploy"]})
        self.assertEqual(index.search("deploy").total, 1)

    def test_body_is_searchable(self):
        index = InvertedIndex()
        index.add("one", {"body": "retry policy configured"})
        self.assertEqual(index.search("retry").total, 1)

    def test_bm25_relative_ordering(self):
        index = InvertedIndex()
        index.add("short", {"body": "engine workflow"})
        index.add("long", {"body": "engine workflow " + "filler " * 20})
        result = index.search("engine")
        self.assertEqual([hit.id for hit in result], ["short", "long"])

    def test_bm25_term_frequency_ordering(self):
        index = InvertedIndex()
        index.add("many", {"body": "engine engine engine"})
        index.add("one", {"body": "engine other words"})
        result = index.search("engine")
        self.assertEqual(result[0].id, "many")

    def test_k1_changes_scores(self):
        docs = {"a": {"body": "engine engine other"}}
        low = InvertedIndex(k1=0.1)
        high = InvertedIndex(k1=3.0)
        low.add("a", docs["a"])
        high.add("a", docs["a"])
        self.assertNotEqual(low.search("engine")[0].score, high.search("engine")[0].score)

    def test_b_changes_length_penalty(self):
        docs = [("short", {"body": "engine"}), ("long", {"body": "engine " + "x " * 30})]
        no_norm = InvertedIndex(b=0.0)
        full_norm = InvertedIndex(b=1.0)
        for doc_id, fields in docs:
            no_norm.add(doc_id, fields)
            full_norm.add(doc_id, fields)
        self.assertNotEqual(no_norm.search("engine")[0].score, full_norm.search("engine")[0].score)

    def test_field_query_restricts_search(self):
        index = InvertedIndex()
        index.add("one", {"title": "engine", "body": "other"})
        index.add("two", {"title": "other", "body": "engine"})
        result = index.search("title:engine")
        self.assertEqual([hit.id for hit in result], ["one"])

    def test_phrase_matches_in_order(self):
        index = InvertedIndex()
        index.add("yes", {"body": "quick brown fox"})
        index.add("no", {"body": "brown quick fox"})
        self.assertEqual([hit.id for hit in index.search('"quick brown"')], ["yes"])

    def test_phrase_requires_adjacency(self):
        index = InvertedIndex()
        index.add("yes", {"body": "quick brown"})
        index.add("no", {"body": "quick very brown"})
        self.assertEqual([hit.id for hit in index.search('"quick brown"')], ["yes"])

    def test_phrase_preserves_stop_word_gap(self):
        index = InvertedIndex()
        index.add("gap", {"body": "quick and brown"})
        index.add("tight", {"body": "quick brown"})
        self.assertEqual([hit.id for hit in index.search('"quick and brown"')], ["gap"])

    def test_wildcard_expands_prefix(self):
        index = InvertedIndex()
        index.add("one", {"body": "workflow worker"})
        index.add("two", {"body": "service"})
        self.assertEqual([hit.id for hit in index.search("work*")], ["one"])

    def test_wildcard_expansion_limit(self):
        index = InvertedIndex(max_wildcard_expansions=1)
        index.add("alpha", {"body": "alpha"})
        index.add("alpine", {"body": "alpine"})
        self.assertEqual(index.search("al*").total, 1)

    def test_filter_equality(self):
        index = InvertedIndex()
        index.add("one", {"title": "deploy", "status": "active"})
        index.add("two", {"title": "deploy", "status": "draft"})
        result = index.search("deploy", filters={"status": "active"})
        self.assertEqual([hit.id for hit in result], ["one"])

    def test_filter_not_equal(self):
        index = InvertedIndex()
        index.add("one", {"title": "deploy", "status": "active"})
        index.add("two", {"title": "deploy", "status": "draft"})
        result = index.search("deploy", filters={"status": {"ne": "active"}})
        self.assertEqual([hit.id for hit in result], ["two"])

    def test_filter_range_mapping(self):
        index = InvertedIndex()
        index.add("low", {"title": "job", "score": 1})
        index.add("mid", {"title": "job", "score": 3})
        index.add("high", {"title": "job", "score": 7})
        result = index.search("job", filters={"score": {"gte": 2, "lt": 5}})
        self.assertEqual([hit.id for hit in result], ["mid"])

    def test_filter_between(self):
        index = InvertedIndex()
        index.add("low", {"title": "job", "score": 1})
        index.add("mid", {"title": "job", "score": 3})
        result = index.search("job", filters=FieldFilter.between("score", 2, 4))
        self.assertEqual([hit.id for hit in result], ["mid"])

    def test_filter_in_list(self):
        index = InvertedIndex()
        index.add("one", {"title": "job", "priority": "high"})
        index.add("two", {"title": "job", "priority": "low"})
        result = index.search("job", filters={"priority": ["high", "critical"]})
        self.assertEqual([hit.id for hit in result], ["one"])

    def test_filter_tags_membership(self):
        index = InvertedIndex()
        index.add("one", {"title": "job", "tags": ["ops", "deploy"]})
        index.add("two", {"title": "job", "tags": ["billing"]})
        result = index.search("job", filters={"tags": "ops"})
        self.assertEqual([hit.id for hit in result], ["one"])

    def test_filter_dot_path(self):
        index = InvertedIndex()
        index.add("one", {"title": "job", "metadata": {"owner": "alice"}})
        index.add("two", {"title": "job", "metadata": {"owner": "bob"}})
        result = index.search("job", filters={"metadata.owner": "alice"})
        self.assertEqual([hit.id for hit in result], ["one"])

    def test_filter_contains(self):
        index = InvertedIndex()
        index.add("one", {"title": "deploy", "note": "production cluster"})
        index.add("two", {"title": "deploy", "note": "staging cluster"})
        result = index.search("deploy", filters={"note": {"contains": "PROD"}})
        self.assertEqual([hit.id for hit in result], ["one"])

    def test_filter_date_range(self):
        index = InvertedIndex()
        index.add("old", {"title": "job", "updated_at": "2026-01-01"})
        index.add("new", {"title": "job", "updated_at": "2026-03-01"})
        result = index.search("job", filters={"updated_at": {"gte": "2026-02-01"}})
        self.assertEqual([hit.id for hit in result], ["new"])

    def test_filter_datetime_values(self):
        index = InvertedIndex()
        early = datetime(2026, 1, 1, tzinfo=timezone.utc)
        late = datetime(2026, 2, 1, tzinfo=timezone.utc)
        index.add("early", {"title": "job", "when": early})
        index.add("late", {"title": "job", "when": late})
        result = index.search("job", filters={"when": {"gt": date(2026, 1, 15)}})
        self.assertEqual([hit.id for hit in result], ["late"])

    def test_filter_missing_field_excludes_document(self):
        index = InvertedIndex()
        index.add("one", {"title": "job", "status": "active"})
        index.add("two", {"title": "job"})
        self.assertEqual(index.search("job", filters={"status": "active"}).total, 1)

    def test_filter_and_query_together(self):
        index = InvertedIndex()
        index.add("one", {"body": "deploy", "env": "prod"})
        index.add("two", {"body": "deploy", "env": "dev"})
        index.add("three", {"body": "rollback", "env": "prod"})
        self.assertEqual(index.search("deploy", filters={"env": "prod"}).total, 1)

    def test_filter_only_search(self):
        index = InvertedIndex()
        index.add("one", {"status": "active"})
        index.add("two", {"status": "draft"})
        self.assertEqual(index.search("", filters={"status": "active"}).total, 1)

    def test_sort_by_time_descending(self):
        index = InvertedIndex()
        index.add("old", {"title": "job"}, timestamp=100)
        index.add("new", {"title": "job"}, timestamp=200)
        result = index.search("job", sort="time")
        self.assertEqual([hit.id for hit in result], ["new", "old"])

    def test_sort_by_time_ascending(self):
        index = InvertedIndex()
        index.add("old", {"title": "job"}, timestamp=100)
        index.add("new", {"title": "job"}, timestamp=200)
        result = index.search("job", sort="time_asc")
        self.assertEqual([hit.id for hit in result], ["old", "new"])

    def test_sort_missing_time_last(self):
        index = InvertedIndex()
        index.add("missing", {"title": "job"})
        index.add("present", {"title": "job"}, timestamp=100)
        self.assertEqual(index.search("job", sort="time")[0].id, "present")
        self.assertEqual(index.search("job", sort="time_asc")[-1].id, "missing")

    def test_pagination_returns_total(self):
        index = InvertedIndex()
        for number in range(5):
            index.add(str(number), {"title": "job"})
        result = index.search("job", page=2, page_size=2)
        self.assertEqual((len(result), result.total, result.page), (2, 5, 2))

    def test_page_beyond_results_keeps_total(self):
        index = InvertedIndex()
        index.add("one", {"title": "job"})
        result = index.search("job", page=4, page_size=10)
        self.assertEqual((len(result), result.total), (0, 1))

    def test_invalid_page_rejected(self):
        with self.assertRaises(SearchValidationError):
            InvertedIndex().search("job", page=0)

    def test_invalid_page_size_rejected(self):
        with self.assertRaises(SearchValidationError):
            InvertedIndex().search("job", page_size=0)

    def test_page_size_limit_enforced(self):
        with self.assertRaises(SearchValidationError):
            InvertedIndex(max_page_size=5).search("job", page_size=6)


class InvertedIndexFeatureTests(unittest.TestCase):
    def test_highlight_wraps_term(self):
        index = InvertedIndex()
        index.add("one", {"title": "Workflow engine", "body": "deploy workflow"})
        hit = index.search("workflow")[0]
        self.assertIn("<mark>Workflow</mark>", hit.highlights["title"][0])

    def test_highlight_phrase_terms(self):
        index = InvertedIndex()
        index.add("one", {"body": "quick brown fox"})
        hit = index.search('"quick brown"')[0]
        self.assertEqual(hit.highlights["body"], ("<mark>quick</mark> <mark>brown</mark> fox",))

    def test_highlight_escapes_html(self):
        index = InvertedIndex()
        index.add("one", {"body": "<script>alert('x')</script> safe"})
        snippet = index.search("safe")[0].highlights["body"][0]
        self.assertNotIn("<script>", snippet)
        self.assertIn("&lt;script&gt;", snippet)
        self.assertIn("&#x27;x&#x27;", snippet)

    def test_highlight_escapes_fake_mark_tags(self):
        index = InvertedIndex()
        index.add("one", {"body": "<mark>safe</mark> text"})
        snippet = index.search("safe")[0].highlights["body"][0]
        self.assertEqual(snippet.count("<mark>"), 1)
        self.assertIn("&lt;mark&gt;", snippet)

    def test_highlight_context_adds_ellipsis(self):
        index = InvertedIndex()
        text = "prefix " + "x" * 20 + " target " + "y" * 20 + " suffix"
        index.add("one", {"body": text})
        snippet = index.search("target", context_chars=5)[0].highlights["body"][0]
        self.assertTrue(snippet.startswith("…"))
        self.assertTrue(snippet.endswith("…"))

    def test_highlight_max_fragments(self):
        index = InvertedIndex()
        text = "foo aaaaa bbbbb ccccc ddddd foo eeeee fffff ggggg hhhhh foo"
        index.add("one", {"body": text})
        snippets = index.search("foo", context_chars=0, max_fragments=2)[0].highlights["body"]
        self.assertEqual(len(snippets), 2)

    def test_highlight_respects_field_query(self):
        index = InvertedIndex()
        index.add("one", {"title": "deploy", "body": "deploy"})
        hit = index.search("body:deploy")[0]
        self.assertEqual(set(hit.highlights), {"body"})

    def test_highlight_chinese_overlapping_bigrams(self):
        index = InvertedIndex()
        index.add("one", {"body": "流程引擎"})
        hit = index.search("流程引擎")[0]
        self.assertEqual(hit.highlights["body"], ("<mark>流程引擎</mark>",))

    def test_highlight_can_be_disabled(self):
        index = InvertedIndex()
        index.add("one", {"title": "workflow"})
        self.assertEqual(dict(index.search("workflow", highlight=False)[0].highlights), {})

    def test_highlight_method_rejects_unknown_document(self):
        with self.assertRaises(DocumentNotFoundError):
            InvertedIndex().highlight("missing", "workflow")

    def test_stats_empty_index(self):
        stats = InvertedIndex().stats()
        self.assertEqual((stats.document_count, stats.term_count, stats.average_length), (0, 0, 0.0))

    def test_stats_counts_documents_terms_and_length(self):
        index = InvertedIndex()
        index.add("one", {"title": "one two", "body": "three"})
        index.add("two", {"title": "one"})
        stats = index.stats()
        self.assertEqual((stats.document_count, stats.term_count, stats.token_count), (2, 3, 4))
        self.assertEqual(stats.average_length, 2.0)
        self.assertEqual(stats["documents"], 2)

    def test_stats_per_field(self):
        index = InvertedIndex()
        index.add("one", {"title": "one two", "body": "three"})
        stats = index.stats()
        self.assertEqual(stats.fields["title"].token_count, 2)
        self.assertEqual(stats.fields["title"].average_length, 2.0)

    def test_serialization_roundtrip(self):
        index = InvertedIndex(k1=1.5, b=0.5)
        index.add("one", {"title": "workflow engine", "tags": ["ops"]}, timestamp=123)
        restored = InvertedIndex.from_dict(index.to_dict())
        self.assertEqual(restored.stats().to_dict(), index.stats().to_dict())
        self.assertEqual(restored.search("workflow")[0].id, "one")
        self.assertEqual(restored.k1, 1.5)

    def test_serialization_preserves_filters_and_time(self):
        index = InvertedIndex()
        index.add("one", {"title": "job", "status": "active"}, timestamp=10)
        index.add("two", {"title": "job", "status": "draft"}, timestamp=20)
        restored = InvertedIndex.from_dict(index.to_dict())
        self.assertEqual(restored.search("", filters={"status": "active"}).total, 1)
        self.assertEqual(restored.search("job", sort="time")[0].id, "two")

    def test_serialization_rejects_unknown_version(self):
        with self.assertRaises(SearchValidationError):
            InvertedIndex.from_dict({"version": 99, "documents": []})

    def test_update_removes_old_terms(self):
        index = InvertedIndex()
        index.add("one", {"title": "oldterm"})
        index.update("one", {"title": "newterm"})
        self.assertEqual(index.search("oldterm").total, 0)
        self.assertEqual(index.search("newterm").total, 1)

    def test_update_preserves_timestamp_when_omitted(self):
        index = InvertedIndex()
        index.add("one", {"title": "old"}, timestamp=42)
        index.update("one", {"title": "new"})
        self.assertEqual(index.get("one").timestamp, 42)

    def test_update_missing_document_rejected(self):
        with self.assertRaises(DocumentNotFoundError):
            InvertedIndex().update("missing", {"title": "new"})

    def test_add_duplicate_document_rejected(self):
        index = InvertedIndex()
        index.add("one", {"title": "old"})
        with self.assertRaises(DuplicateDocumentError):
            index.add("one", {"title": "new"})

    def test_remove_clears_postings_and_stats(self):
        index = InvertedIndex()
        index.add("one", {"title": "unique"})
        self.assertTrue(index.remove("one"))
        self.assertEqual((index.document_count, index.term_count, index.search("unique").total), (0, 0, 0))

    def test_remove_missing_returns_false(self):
        self.assertFalse(InvertedIndex().remove("missing"))

    def test_upsert_reports_created_then_updated(self):
        index = InvertedIndex()
        self.assertTrue(index.upsert("one", {"title": "first"}))
        self.assertFalse(index.upsert("one", {"title": "second"}))
        self.assertEqual(index.search("second").total, 1)

    def test_add_search_document(self):
        index = InvertedIndex()
        index.add(SearchDocument("one", {"title": "workflow"}))
        self.assertEqual(index.get("one").fields["title"], "workflow")

    def test_clear_empties_index(self):
        index = InvertedIndex()
        index.add("one", {"title": "workflow"})
        index.clear()
        self.assertEqual(len(index), 0)


class InvertedIndexMiscTests(unittest.TestCase):
    def test_suggest_ranks_by_frequency(self):
        index = InvertedIndex()
        index.add("one", {"body": "engine engine engine"})
        index.add("two", {"body": "engine engineer"})
        self.assertEqual(index.suggest("eng")[0], "engine")

    def test_suggest_respects_prefix(self):
        index = InvertedIndex()
        index.add("one", {"body": "workflow worker"})
        self.assertEqual(index.suggest("work"), ("worker", "workflow"))

    def test_suggest_respects_limit(self):
        index = InvertedIndex()
        index.add("one", {"body": "alpha alpine algebra"})
        self.assertEqual(len(index.suggest("al", limit=2)), 2)

    def test_suggest_stems_prefix(self):
        index = InvertedIndex()
        index.add("one", {"body": "running"})
        self.assertIn("run", index.suggest("running"))

    def test_suggest_invalid_limit(self):
        with self.assertRaises(SearchValidationError):
            InvertedIndex().suggest("a", limit=0)

    def test_search_accepts_ast(self):
        index = InvertedIndex()
        index.add("one", {"title": "workflow"})
        self.assertEqual(index.search(parse_query("workflow")).total, 1)

    def test_search_fields_restrict_scope(self):
        index = InvertedIndex()
        index.add("one", {"title": "engine", "body": "other"})
        index.add("two", {"title": "other", "body": "engine"})
        self.assertEqual([hit.id for hit in index.search("engine", search_fields=["body"])], ["two"])

    def test_or_query_unions_documents(self):
        index = InvertedIndex()
        index.add("one", {"body": "alpha"})
        index.add("two", {"body": "beta"})
        self.assertEqual(index.search("alpha OR beta").total, 2)

    def test_not_query_excludes_matches(self):
        index = InvertedIndex()
        index.add("one", {"body": "alpha"})
        index.add("two", {"body": "beta"})
        self.assertEqual([hit.id for hit in index.search("NOT alpha")], ["two"])

    def test_and_query_intersects_documents(self):
        index = InvertedIndex()
        index.add("one", {"body": "alpha beta"})
        index.add("two", {"body": "alpha"})
        self.assertEqual([hit.id for hit in index.search("alpha beta")], ["one"])

    def test_unknown_field_query_is_empty(self):
        index = InvertedIndex()
        index.add("one", {"title": "alpha"})
        self.assertEqual(index.search("unknown:alpha").total, 0)

    def test_result_is_sequence(self):
        index = InvertedIndex()
        index.add("one", {"title": "alpha"})
        result = index.search("alpha")
        self.assertIsInstance(result[0], SearchHit)
        self.assertEqual(tuple(result), result.hits)

    def test_result_to_dict(self):
        index = InvertedIndex()
        index.add("one", {"title": "alpha"})
        payload = index.search("alpha").to_dict()
        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["hits"][0]["id"], "one")

    def test_invalid_k1_rejected(self):
        with self.assertRaises(SearchValidationError):
            InvertedIndex(k1=-1)

    def test_zero_k1_is_supported(self):
        index = InvertedIndex(k1=0)
        index.add("one", {"body": "engine"})
        self.assertEqual(index.search("engine").total, 1)

    def test_invalid_b_rejected(self):
        with self.assertRaises(SearchValidationError):
            InvertedIndex(b=2)

    def test_negative_field_weight_rejected(self):
        with self.assertRaises(SearchValidationError):
            InvertedIndex(field_weights={"title": -1})

    def test_custom_field_weight_changes_order(self):
        index = InvertedIndex(field_weights={"body": 10.0, "title": 1.0})
        index.add("title", {"title": "engine", "body": "other"})
        index.add("body", {"title": "other", "body": "engine"})
        self.assertEqual(index.search("engine")[0].id, "body")

    def test_custom_searchable_fields(self):
        index = InvertedIndex(searchable_fields=("title",))
        index.add("one", {"title": "visible", "body": "hidden"})
        self.assertEqual(index.search("visible").total, 1)
        self.assertEqual(index.search("hidden").total, 0)

    def test_filter_field_filter_instance(self):
        index = InvertedIndex()
        index.add("one", {"title": "job", "score": 5})
        self.assertEqual(index.search("job", filters=Filter("score", 4, "gte")).total, 1)

    def test_invalid_query_syntax_propagates(self):
        with self.assertRaises(QuerySyntaxError):
            InvertedIndex().search('"unclosed')

    def test_timestamp_coercion(self):
        index = InvertedIndex()
        index.add("one", {"title": "job"}, timestamp=datetime(2026, 1, 1))
        self.assertEqual(index.get("one").timestamp, 1767225600.0)

    def test_timestamp_from_updated_at_field(self):
        index = InvertedIndex()
        index.add("one", {"title": "job", "updated_at": "2026-01-01T00:00:00Z"})
        self.assertEqual(index.get("one").timestamp, 1767225600.0)


if __name__ == "__main__":
    unittest.main()
