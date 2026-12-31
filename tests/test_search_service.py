import unittest
from datetime import datetime, timezone

from flowforge.domain import NodeDefinition, NodeType, WorkflowDefinition
from flowforge.editor import EditorDocument, EditorNode
from flowforge.search import (
    InvertedIndex,
    SearchHit,
    SearchValidationError,
    WorkflowSearchService,
)


def workflow(workflow_id="wf-1", **overrides):
    payload = {
        "id": workflow_id,
        "name": "Deploy Service",
        "description": "Deploy production applications",
        "tags": ["ops", "deploy"],
        "status": "active",
        "owner": "alice",
        "priority": 3,
        "metadata": {"team": "platform"},
        "nodes": [
            {
                "id": "send",
                "label": "Send Email",
                "type": "action",
                "config": {"retry_policy": {"max_attempts": 3}, "channel": "ops"},
            },
            {
                "id": "notify",
                "label": "Notify Slack",
                "type": "action",
                "config": {"webhook_url": "secret-value"},
            },
        ],
    }
    payload.update(overrides)
    return payload


class WorkflowIndexingTests(unittest.TestCase):
    def test_index_workflow_definition(self):
        service = WorkflowSearchService()
        definition = WorkflowDefinition(
            id="wf-def",
            name="Deploy Definition",
            description="Deploy production",
            nodes=(
                NodeDefinition(
                    id="email",
                    type=NodeType.ACTION,
                    name="Send Email",
                    config={"retry_policy": {"max_attempts": 3}},
                ),
            ),
        )
        self.assertEqual(service.upsert(definition), "created")
        self.assertEqual(service.search("email").total, 1)
        self.assertEqual(service.search("retry").total, 1)
        self.assertEqual(service.search("max").total, 1)

    def test_index_editor_document(self):
        service = WorkflowSearchService()
        document = EditorDocument(
            id="doc-flow",
            name="Visual Flow",
            nodes=(
                EditorNode(
                    id="notify",
                    type="action",
                    label="Notify Slack",
                    config={"channel_name": "ops"},
                ),
            ),
        )
        self.assertEqual(service.upsert(document), "created")
        self.assertEqual(service.search("slack").total, 1)
        self.assertEqual(service.search("channel").total, 1)

    def test_metadata_title_and_description_indexed(self):
        service = WorkflowSearchService()
        service.upsert(workflow())
        self.assertEqual(service.search("title:deploy").total, 1)
        self.assertEqual(service.search("body:production").total, 1)

    def test_tags_indexed(self):
        service = WorkflowSearchService()
        service.upsert(workflow())
        self.assertEqual(service.search("tags:ops").total, 1)

    def test_node_label_indexed(self):
        service = WorkflowSearchService()
        service.upsert(workflow())
        self.assertEqual(service.search("email").total, 1)
        self.assertEqual(service.search("slack").total, 1)

    def test_node_config_keys_indexed(self):
        service = WorkflowSearchService()
        service.upsert(workflow())
        self.assertEqual(service.search("retry").total, 1)
        self.assertEqual(service.search("webhook").total, 1)

    def test_node_config_values_not_indexed(self):
        service = WorkflowSearchService()
        service.upsert(workflow())
        self.assertEqual(service.search("secret").total, 0)

    def test_nested_config_keys_indexed(self):
        service = WorkflowSearchService()
        service.upsert(workflow())
        hit = service.search("max").hits[0]
        self.assertIn("max_attempts", hit.fields["config_keys"])
        self.assertIn("retry_policy.max_attempts", hit.fields["config_keys"])

    def test_node_summaries_omit_config_values(self):
        service = WorkflowSearchService()
        service.upsert(workflow())
        hit = service.search("email").hits[0]
        node = hit.fields["nodes"][0]
        self.assertEqual(node["label"], "Send Email")
        self.assertNotIn("config", node)
        self.assertEqual(sorted(node["config_keys"]), ["channel", "max_attempts", "retry_policy", "retry_policy.max_attempts"])

    def test_extra_workflow_metadata_preserved(self):
        service = WorkflowSearchService()
        service.upsert(workflow(environment="prod", category="release"))
        hit = service.search("deploy").hits[0]
        self.assertEqual(hit.fields["environment"], "prod")
        self.assertEqual(hit.fields["category"], "release")

    def test_metadata_fields_exposed_at_top_level(self):
        service = WorkflowSearchService()
        service.upsert(workflow())
        hit = service.search("deploy").hits[0]
        self.assertEqual(hit.fields["team"], "platform")
        self.assertEqual(hit.fields["metadata"]["team"], "platform")

    def test_metadata_owner_used_when_top_missing(self):
        service = WorkflowSearchService()
        data = workflow()
        data.pop("owner")
        data["metadata"]["owner"] = "carol"
        service.upsert(data)
        self.assertEqual(service.search("deploy", filters={"owner": "carol"}).total, 1)

    def test_metadata_tags_used_when_top_missing(self):
        service = WorkflowSearchService()
        data = workflow()
        data.pop("tags")
        data["metadata"]["tags"] = ["billing"]
        service.upsert(data)
        self.assertEqual(service.search("tags:billing").total, 1)

    def test_tag_string_normalized(self):
        service = WorkflowSearchService()
        service.upsert(workflow(tags="single-tag"))
        hit = service.search("single").hits[0]
        self.assertEqual(hit.fields["tags"], ["single-tag"])

    def test_workflow_definition_node_type_searchable(self):
        service = WorkflowSearchService()
        definition = WorkflowDefinition(
            id="wf-type",
            name="Typed Flow",
            nodes=(NodeDefinition(id="cond", type=NodeType.CONDITION, name="Branch"),),
        )
        service.upsert(definition)
        self.assertEqual(service.search("condition").total, 1)

    def test_missing_workflow_id_rejected(self):
        with self.assertRaises(SearchValidationError):
            WorkflowSearchService().upsert({"name": "No Id"})

    def test_blank_workflow_id_rejected(self):
        with self.assertRaises(SearchValidationError):
            WorkflowSearchService().upsert({"id": "   ", "name": "Blank"})

    def test_workflow_id_alias_supported(self):
        service = WorkflowSearchService()
        service.upsert({"workflow_id": "alias-id", "name": "Alias Flow"})
        self.assertIn("alias-id", service.document_ids)


class WorkflowSearchTests(unittest.TestCase):
    def setUp(self):
        self.service = WorkflowSearchService()
        self.service.upsert(workflow("wf-1"))
        self.service.upsert(workflow("wf-2", name="Billing Service", description="Invoice billing", tags=["finance"], status="draft", owner="bob", priority=5))

    def test_search_returns_search_hits(self):
        result = self.service.search("deploy")
        self.assertIsInstance(result.hits[0], SearchHit)
        self.assertEqual(result.hits[0].id, "wf-1")

    def test_search_hit_fields_and_highlights(self):
        hit = self.service.search("deploy").hits[0]
        self.assertEqual(hit.fields["title"], "Deploy Service")
        self.assertIn("<mark>Deploy</mark>", hit.highlights["title"][0])

    def test_search_status_filter(self):
        result = self.service.search("service", filters={"status": "active"})
        self.assertEqual([hit.id for hit in result], ["wf-1"])

    def test_search_owner_filter(self):
        result = self.service.search("service", filters={"owner": "bob"})
        self.assertEqual([hit.id for hit in result], ["wf-2"])

    def test_search_metadata_dot_filter(self):
        self.service.upsert(workflow("wf-3", name="Other Service", metadata={"team": "security"}))
        result = self.service.search("service", filters={"metadata.team": "security"})
        self.assertEqual([hit.id for hit in result], ["wf-3"])

    def test_search_priority_range_filter(self):
        result = self.service.search("service", filters={"priority": {"gte": 4}})
        self.assertEqual([hit.id for hit in result], ["wf-2"])

    def test_search_combined_text_and_filter(self):
        result = self.service.search("email OR invoice", filters={"status": "draft"})
        self.assertEqual([hit.id for hit in result], ["wf-2"])

    def test_search_pagination_and_total(self):
        result = self.service.search("service", page=1, page_size=1)
        self.assertEqual((len(result), result.total), (1, 2))

    def test_search_highlights_node_label(self):
        hit = self.service.search("email").hits[0]
        self.assertIn("<mark>Email</mark>", hit.highlights["body"][0])

    def test_search_can_disable_highlights(self):
        hit = self.service.search("deploy", highlight=False).hits[0]
        self.assertEqual(dict(hit.highlights), {})

    def test_search_empty_query_returns_all(self):
        self.assertEqual(self.service.search("").total, 2)

    def test_search_sort_by_time(self):
        service = WorkflowSearchService()
        service.upsert(workflow("old", updated_at="2026-01-01"))
        service.upsert(workflow("new", updated_at="2026-03-01"))
        self.assertEqual([hit.id for hit in service.search("deploy", sort="time")], ["new", "old"])

    def test_search_by_id_filter(self):
        self.assertEqual(self.service.search("service", filters={"id": "wf-1"}).total, 1)

    def test_chinese_workflow_search(self):
        service = WorkflowSearchService()
        service.upsert({"id": "zh-1", "name": "订单流程", "description": "处理订单"})
        self.assertEqual(service.search("订单").total, 1)

    def test_result_to_dict(self):
        payload = self.service.search("deploy").to_dict()
        self.assertEqual(payload["hits"][0]["id"], "wf-1")


class WorkflowSuggestionTests(unittest.TestCase):
    def test_suggest_returns_frequent_terms(self):
        service = WorkflowSearchService()
        service.upsert({"id": "one", "name": "Engine engine engine"})
        service.upsert({"id": "two", "name": "Engineer"})
        self.assertEqual(service.suggest("eng")[0], "engine")

    def test_suggest_respects_prefix(self):
        service = WorkflowSearchService()
        service.upsert({"id": "one", "name": "Workflow worker"})
        self.assertEqual(set(service.suggest("work")), {"workflow", "worker"})

    def test_suggest_limit(self):
        service = WorkflowSearchService()
        service.upsert({"id": "one", "name": "alpha alpine algebra"})
        self.assertEqual(len(service.suggest("al", limit=2)), 2)

    def test_suggest_after_delete_updates_frequency(self):
        service = WorkflowSearchService()
        service.upsert({"id": "one", "name": "engine"})
        service.upsert({"id": "two", "name": "engineer"})
        service.delete("one")
        self.assertEqual(service.suggest("eng"), ("engineer",))


class WorkflowIncrementalSyncTests(unittest.TestCase):
    def test_upsert_creates_then_updates(self):
        service = WorkflowSearchService()
        self.assertEqual(service.upsert(workflow("wf-1")), "created")
        changed = workflow("wf-1", name="Updated Service")
        self.assertEqual(service.upsert(changed), "updated")

    def test_upsert_unchanged_detection(self):
        service = WorkflowSearchService()
        data = workflow("wf-1", updated_at="2026-01-01")
        self.assertEqual(service.upsert(data), "created")
        self.assertEqual(service.upsert(data), "unchanged")

    def test_upsert_update_removes_old_label_terms(self):
        service = WorkflowSearchService()
        service.upsert(workflow("wf-1"))
        service.upsert(workflow("wf-1", nodes=[{"id": "n", "label": "Publish Report", "config": {}}]))
        self.assertEqual(service.search("email").total, 0)
        self.assertEqual(service.search("publish").total, 1)

    def test_delete_removes_workflow(self):
        service = WorkflowSearchService()
        service.upsert(workflow("wf-1"))
        self.assertTrue(service.delete("wf-1"))
        self.assertEqual(service.search("deploy").total, 0)

    def test_delete_missing_returns_false(self):
        self.assertFalse(WorkflowSearchService().delete("missing"))

    def test_remove_alias(self):
        service = WorkflowSearchService()
        service.upsert(workflow("wf-1"))
        self.assertTrue(service.remove("wf-1"))

    def test_sync_upserts_collection(self):
        service = WorkflowSearchService()
        report = service.sync([workflow("wf-1"), workflow("wf-2", name="Billing")])
        self.assertEqual((report.created, report.updated, report.deleted), (2, 0, 0))

    def test_sync_keeps_stale_when_not_requested(self):
        service = WorkflowSearchService()
        service.upsert(workflow("wf-old"))
        report = service.sync([workflow("wf-new")])
        self.assertEqual(report.deleted, 0)
        self.assertEqual(service.document_count, 2)

    def test_sync_deletes_missing_when_requested(self):
        service = WorkflowSearchService()
        service.upsert(workflow("wf-old"))
        report = service.sync([workflow("wf-new")], delete_missing=True)
        self.assertEqual(report.deleted, 1)
        self.assertNotIn("wf-old", service.document_ids)

    def test_sync_reports_unchanged(self):
        service = WorkflowSearchService()
        data = workflow("wf-1", updated_at="2026-01-01")
        service.upsert(data)
        report = service.sync([data])
        self.assertEqual((report.created, report.updated, report.unchanged), (0, 0, 1))

    def test_sync_reports_update(self):
        service = WorkflowSearchService()
        data = workflow("wf-1", updated_at="2026-01-01")
        service.upsert(data)
        report = service.sync([workflow("wf-1", name="Changed", updated_at="2026-02-01")])
        self.assertEqual((report.created, report.updated), (0, 1))

    def test_rebuild_replaces_index(self):
        service = WorkflowSearchService()
        service.upsert(workflow("wf-old"))
        report = service.rebuild([workflow("wf-new")])
        self.assertEqual(report.created, 1)
        self.assertEqual(service.document_ids, ("wf-new",))

    def test_index_workflow_alias(self):
        service = WorkflowSearchService()
        self.assertEqual(service.index_workflow(workflow("wf-1")), "created")

    def test_existing_index_is_used(self):
        index = InvertedIndex()
        service = WorkflowSearchService(index)
        service.upsert(workflow("wf-1"))
        self.assertEqual(index.document_count, 1)

    def test_get_returns_document(self):
        service = WorkflowSearchService()
        service.upsert(workflow("wf-1"))
        self.assertEqual(service.get("wf-1").id, "wf-1")
        self.assertIsNone(service.get("missing"))

    def test_stats_delegate(self):
        service = WorkflowSearchService()
        service.upsert(workflow("wf-1"))
        self.assertEqual(service.stats().document_count, 1)

    def test_document_count_property(self):
        service = WorkflowSearchService()
        service.upsert(workflow("wf-1"))
        self.assertEqual(service.document_count, 1)

    def test_clock_callable_used_for_missing_timestamp(self):
        fixed = datetime(2026, 4, 1, 12, 0, tzinfo=timezone.utc)
        service = WorkflowSearchService(clock=lambda: fixed)
        service.upsert(workflow("wf-1"))
        self.assertEqual(service.get("wf-1").timestamp, fixed.timestamp())

    def test_clock_object_with_now_used(self):
        class Clock:
            def now(self):
                return 1000.0

        service = WorkflowSearchService(clock=Clock())
        service.upsert(workflow("wf-1"))
        self.assertEqual(service.get("wf-1").timestamp, 1000.0)

    def test_created_and_updated_fields_present(self):
        service = WorkflowSearchService(clock=lambda: 1000.0)
        service.upsert(workflow("wf-1"))
        hit = service.search("deploy").hits[0]
        self.assertIn("created_at", hit.fields)
        self.assertIn("updated_at", hit.fields)

    def test_sync_result_to_dict(self):
        report = WorkflowSearchService().sync([workflow("wf-1")])
        self.assertEqual(report.to_dict()["upserted"], 1)

    def test_invalid_clock_rejected(self):
        service = WorkflowSearchService(clock=object())
        with self.assertRaises(SearchValidationError):
            service.upsert(workflow("wf-1"))


if __name__ == "__main__":
    unittest.main()
