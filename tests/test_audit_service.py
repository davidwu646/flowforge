"""Standard-library tests for the FlowForge audit service."""

from __future__ import annotations

import hashlib
import io
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest import TestCase

from flowforge.audit import (
    AuditArchiveError,
    AuditChainError,
    AuditImportError,
    AuditOutcome,
    AuditService,
    AuditSortOrder,
    AuditValidationError,
    InMemoryAuditLog,
)
from flowforge.audit.service import AuditRetentionPolicy

T0 = datetime(2026, 12, 28, 9, 0, tzinfo=timezone.utc)


class AuditServiceTestCase(TestCase):
    def setUp(self) -> None:
        self.log = InMemoryAuditLog()
        self.service = AuditService(self.log)
        self.events = [
            self.log.append(
                "alice",
                "workflow.run",
                "workflow",
                "wf-1",
                "success",
                request_id="req-1",
                occurred_at=T0,
            ),
            self.log.append(
                "bob",
                "workflow.run",
                "workflow",
                "wf-2",
                "failure",
                request_id="req-2",
                occurred_at=T0 + timedelta(minutes=1),
            ),
            self.log.append(
                "alice",
                "secret.read",
                "secret",
                "s-1",
                "denied",
                occurred_at=T0 + timedelta(minutes=2),
            ),
            self.log.append(
                "alice",
                "workflow.run",
                "workflow",
                "wf-3",
                "success",
                occurred_at=T0 + timedelta(minutes=3),
            ),
        ]
        self.service = AuditService(self.log)


class AuditQueryTests(AuditServiceTestCase):
    def test_query_filters_actor_action_outcome_and_time_range(self) -> None:
        result = self.service.query(
            actor="alice",
            action="workflow.run",
            outcome=AuditOutcome.SUCCESS,
            occurred_from=T0,
            occurred_to=T0 + timedelta(minutes=2),
        )
        self.assertEqual([event.sequence for event in result.items], [1])
        self.assertEqual(result.total, 1)
        self.assertFalse(result.has_more)
        self.assertEqual(result.events, result.items)

    def test_query_pagination_and_descending_sort(self) -> None:
        page = self.service.query(limit=2, offset=1, sort_order=AuditSortOrder.DESCENDING)
        self.assertEqual([event.sequence for event in page.items], [3, 2])
        self.assertEqual(page.total, 4)
        self.assertEqual(page.limit, 2)
        self.assertEqual(page.offset, 1)
        self.assertEqual(page.sort_order, AuditSortOrder.DESCENDING)
        self.assertTrue(page.has_more)
        self.assertEqual(page.to_dict()["sort_order"], "desc")

    def test_query_returns_empty_page_and_maps_sort_order_strings(self) -> None:
        result = self.service.query(action="missing.action", sort_order="asc")
        self.assertEqual(result.items, ())
        self.assertEqual(result.total, 0)
        self.assertFalse(result.has_more)
        self.assertEqual(result.sort_order, AuditSortOrder.ASCENDING)
        descending = self.service.query(action="missing.action", sort_order="desc")
        self.assertEqual(descending.items, ())
        self.assertEqual(descending.sort_order, AuditSortOrder.DESCENDING)

    def test_query_validates_filters_pagination_and_sort_order(self) -> None:
        with self.assertRaises(AuditValidationError):
            self.service.query(limit=0)
        with self.assertRaises(AuditValidationError):
            self.service.query(offset=-1)
        with self.assertRaises(AuditValidationError):
            self.service.query(actor="")
        with self.assertRaises(AuditValidationError):
            self.service.query(outcome="unknown")
        with self.assertRaises(AuditValidationError):
            self.service.query(sort_order="sideways")
        with self.assertRaises(AuditValidationError):
            self.service.query(
                occurred_from=T0 + timedelta(minutes=5),
                occurred_to=T0,
            )


class AuditVerificationTests(AuditServiceTestCase):
    def test_verify_chain_reports_valid_chain_and_bounds(self) -> None:
        report = self.service.verify_chain()
        self.assertTrue(report.valid)
        self.assertEqual(report.checked_events, 4)
        self.assertEqual(report.anchor_sequence, 0)
        self.assertEqual(report.anchor_hash, "0" * 64)
        self.assertEqual(report.head_sequence, 4)
        self.assertEqual(report.head_hash, self.events[-1].event_hash)
        self.assertIsNone(report.first_issue)
        self.assertEqual(report.issues, ())
        self.assertEqual(report.to_dict()["first_issue"], None)
        empty = self.service.verify_events((), anchor_hash="0" * 64, anchor_sequence=0)
        self.assertTrue(empty.valid)
        self.assertEqual(empty.checked_events, 0)
        with self.assertRaises(AuditValidationError):
            self.service.verify_events((), anchor_hash="f" * 64, anchor_sequence=0)

    def test_verify_chain_locates_first_content_tampering(self) -> None:
        tampered = list(self.log.snapshot())
        tampered[1] = replace(tampered[1], action="workflow.delete")
        tampered[3] = replace(tampered[3], action="workflow.delete")

        report = self.service.verify_events(tampered)

        self.assertFalse(report.valid)
        self.assertEqual(report.first_issue.reason, "event_hash_mismatch")
        self.assertEqual(report.broken_at_sequence, 2)
        self.assertEqual(report.first_issue.index, 1)
        self.assertEqual(report.first_issue.event_id, self.events[1].event_id)
        self.assertEqual(report.issues, (report.first_issue,))

    def test_verify_chain_locates_first_previous_hash_break(self) -> None:
        tampered = list(self.log.snapshot())
        tampered[2] = replace(tampered[2], previous_hash="f" * 64)
        tampered[3] = replace(tampered[3], previous_hash="f" * 64)

        report = self.service.verify_events(tampered)

        self.assertFalse(report.valid)
        self.assertEqual(report.broken_at_sequence, 3)
        self.assertEqual(report.first_issue.reason, "previous_hash_mismatch")
        self.assertEqual(report.first_issue.expected, self.events[1].event_hash)
        self.assertEqual(report.first_issue.actual, "f" * 64)

    def test_verify_chain_reports_sequence_gap(self) -> None:
        tampered = list(self.log.snapshot())
        tampered[1] = replace(tampered[1], sequence=5)

        report = self.service.verify_events(tampered)

        self.assertFalse(report.valid)
        self.assertEqual(report.first_issue.reason, "sequence_mismatch")
        self.assertEqual(report.first_issue.expected_sequence, 2)
        self.assertEqual(report.first_issue.sequence, 5)

    def test_verify_chain_or_raise_raises_structured_chain_error(self) -> None:
        tampered = list(self.log.snapshot())
        tampered[0] = replace(tampered[0], actor_id="mallory")

        with self.assertRaises(AuditChainError) as caught:
            self.service.verify_chain_or_raise(tampered)
        self.assertEqual(caught.exception.reason, "event_hash_mismatch")
        self.assertEqual(caught.exception.sequence, 1)
        self.assertEqual(caught.exception.index, 0)


class AuditExportImportTests(AuditServiceTestCase):
    def test_export_import_jsonl_round_trip_preserves_chain(self) -> None:
        exported = self.service.export_jsonl(exported_at=T0 + timedelta(minutes=10))
        self.assertEqual(exported.event_count, 4)
        self.assertIn('"record_type":"header"', exported.jsonl)
        self.assertIn('"record_type":"footer"', exported.jsonl)

        metadata, events, footer = self.service.validate_export(exported.jsonl)
        self.assertEqual(metadata, dict(exported.metadata))
        self.assertEqual(len(events), 4)
        self.assertEqual(footer, dict(exported.footer))

        target_log = InMemoryAuditLog()
        target = AuditService(target_log)
        imported = target.import_jsonl(exported.jsonl)
        self.assertEqual(imported.imported_count, 4)
        self.assertEqual(imported.first_sequence, 1)
        self.assertEqual(imported.last_sequence, 4)
        self.assertEqual(target_log.latest_hash(), self.log.latest_hash())
        target_log.verify_chain()

    def test_export_subrange_and_append_to_existing_target(self) -> None:
        exported = self.service.export_jsonl(after_sequence=4)
        empty_meta, empty_events, _ = self.service.validate_export(exported.jsonl)
        self.assertEqual(empty_events, ())
        self.assertEqual(empty_meta["anchor_sequence"], 4)
        self.assertEqual(empty_meta["anchor_hash"], self.events[-1].event_hash)

        suffix = self.service.export_jsonl(after_sequence=1, through_sequence=3)
        target_log = InMemoryAuditLog()
        target = AuditService(target_log)
        first = target.import_jsonl(self.service.export_jsonl(through_sequence=1).jsonl)
        second = target.import_jsonl(suffix.jsonl)
        self.assertEqual(first.imported_count, 1)
        self.assertEqual(second.imported_count, 2)
        self.assertEqual([event.sequence for event in target_log.list()], [1, 2, 3])

    def test_import_rejects_malformed_json_and_tampered_event(self) -> None:
        with self.assertRaises(AuditImportError):
            self.service.import_jsonl("{not json}\n")
        exported = self.service.export_jsonl()
        lines = exported.jsonl.splitlines()
        event_record = json.loads(lines[1])
        event_record["actor_id"] = "mallory"
        lines[1] = json.dumps(event_record, sort_keys=True, separators=(",", ":"))
        with self.assertRaises(AuditImportError):
            self.service.import_jsonl("\n".join(lines) + "\n")

    def test_import_conflict_does_not_modify_target_log(self) -> None:
        target_log = InMemoryAuditLog()
        target_log.append("carol", "workflow.run", "workflow", "wf-9", "success", occurred_at=T0)
        target = AuditService(target_log)
        exported = self.service.export_jsonl()

        with self.assertRaises(AuditChainError):
            target.import_jsonl(exported.jsonl)
        self.assertEqual(len(target_log), 1)
        self.assertEqual(target_log.get(1).actor_id, "carol")

    def test_export_to_stream_and_invalid_ranges(self) -> None:
        stream = io.StringIO()
        metadata = self.service.export_to_stream(stream, through_sequence=2, exported_at=T0)
        self.assertEqual(metadata["event_count"], 2)
        self.assertEqual(self.service.validate_export(stream.getvalue())[1][-1].sequence, 2)
        with self.assertRaises(AuditValidationError):
            self.service.export_jsonl(after_sequence=3, through_sequence=2)
        with self.assertRaises(AuditValidationError):
            self.service.export_jsonl(after_sequence=-1)
        with self.assertRaises(AuditValidationError):
            self.service.import_jsonl(io.StringIO(""), verify=False)
        with self.assertRaises(AuditImportError):
            self.service.validate_export(123)  # type: ignore[arg-type]
        with self.assertRaises(AuditImportError):
            self.service.validate_export(b"\xff\xfe")


class AuditArchiveTests(AuditServiceTestCase):
    def test_archive_retention_policy_creates_sha256_manifest(self) -> None:
        policy = AuditRetentionPolicy(retain_latest=1)
        plan = self.service.archive(
            policy=policy,
            archive_id="archive-1",
            created_at=T0 + timedelta(hours=1),
        )

        self.assertEqual(plan.archive_id, "archive-1")
        self.assertEqual(plan.event_count, 3)
        self.assertEqual(plan.first_sequence, 1)
        self.assertEqual(plan.last_sequence, 3)
        self.assertEqual(plan.sha256, hashlib.sha256(plan.manifest.jsonl.encode("utf-8")).hexdigest())
        self.assertEqual(plan.manifest.jsonl_sha256, plan.sha256)
        self.assertEqual(plan.to_dict()["sha256"], plan.sha256)
        self.assertEqual(self.service.get_archive("archive-1"), self.service.list_archives()[0])
        verification = self.service.verify_archive("archive-1")
        self.assertTrue(verification.valid)
        self.assertEqual(verification.event_count, 3)
        self.assertEqual(verification.sha256, plan.sha256)
        self.assertIsNone(verification.first_broken_sequence)
        self.assertEqual(verification.to_dict()["valid"], True)
        self.assertEqual(self.service.verify_all_archives()[0].valid, True)

    def test_archive_verification_detects_rehashed_chain_tampering(self) -> None:
        plan = self.service.archive(
            retain_latest=1,
            archive_id="archive-tampered",
            created_at=T0,
        )
        lines = plan.manifest.jsonl.splitlines()
        record = json.loads(lines[1])
        record["action"] = "workflow.delete"
        lines[1] = json.dumps(record, sort_keys=True, separators=(",", ":"))
        tampered_jsonl = "\n".join(lines) + "\n"
        encoded = tampered_jsonl.encode("utf-8")
        tampered_manifest = replace(
            plan.manifest,
            jsonl=tampered_jsonl,
            jsonl_bytes=len(encoded),
            jsonl_sha256=hashlib.sha256(encoded).hexdigest(),
        )

        result = self.service.verify_archive(tampered_manifest)

        self.assertFalse(result.valid)
        self.assertIsNotNone(result.error)
        self.assertEqual(result.first_broken_sequence, 1)

    def test_archive_with_before_and_max_events_and_trim(self) -> None:
        plan = self.service.archive(
            before=T0 + timedelta(minutes=3),
            max_events=2,
            archive_id="archive-trim",
            trim=True,
        )
        self.assertEqual(plan.event_count, 2)
        self.assertEqual(plan.last_sequence, 2)
        self.assertEqual(self.log.anchor_sequence, 2)
        self.assertEqual(self.log.anchor_hash, self.events[1].event_hash)
        self.assertEqual(len(self.log), 2)
        appended = self.log.append("dave", "workflow.run", "workflow", "wf-4", "success")
        self.assertEqual(appended.sequence, 5)
        self.assertEqual(appended.previous_hash, self.events[3].event_hash)
        self.service.verify_chain_or_raise()

    def test_archive_error_paths(self) -> None:
        with self.assertRaises(AuditValidationError):
            AuditRetentionPolicy(max_age=-1)
        with self.assertRaises(AuditValidationError):
            AuditRetentionPolicy(retain_latest=-1)
        with self.assertRaises(AuditArchiveError):
            self.service.archive(policy=AuditRetentionPolicy(retain_latest=10))
        with self.assertRaises(AuditValidationError):
            self.service.archive()
        with self.assertRaises(AuditArchiveError):
            self.service.verify_archive("missing-archive")
        fixed_now = T0 + timedelta(minutes=2)
        service = AuditService(self.log, clock=lambda: fixed_now)
        plan = service.archive(
            policy=AuditRetentionPolicy(max_age=60, retain_latest=0),
            archive_id="archive-age",
        )
        self.assertEqual(plan.event_count, 2)
        self.assertEqual(plan.first_sequence, 1)
        self.assertEqual(plan.last_sequence, 2)
        self.assertTrue(service.verify_archive(plan.manifest).valid)


if __name__ == "__main__":
    import unittest

    unittest.main()
