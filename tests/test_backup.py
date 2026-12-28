"""Standard-library tests for FlowForge backup and atomic restore."""

from __future__ import annotations

import io
import json
import unittest
import zipfile
from datetime import datetime, timedelta, timezone

from flowforge.audit import InMemoryAuditLog
from flowforge.backup import (
    BACKUP_FORMAT,
    BACKUP_VERSION,
    BackupAtomicityError,
    BackupError,
    BackupIntegrityError,
    BackupManifest,
    BackupRestoreConflictError,
    BackupService,
    BackupValidationError,
    BackupVersionError,
    ConflictPolicy,
    RestoreAction,
)
from flowforge.credentials import (
    CredentialRecord,
    CredentialType,
    CredentialVersion,
    InMemoryCredentialRepository,
)
from flowforge.domain import EdgeDefinition, NodeDefinition, WorkflowDefinition
from flowforge.engine.models import WorkflowRun
from flowforge.persistence.memory import InMemoryRunRepository, InMemoryWorkflowRepository
from flowforge.scheduling import CronExpression, InMemoryScheduleStore, MisfirePolicy, Schedule

UTC = timezone.utc
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def make_workflow(workflow_id: str = "orders", *, name: str = "Orders") -> WorkflowDefinition:
    return WorkflowDefinition(
        id=workflow_id,
        name=name,
        version="1",
        description="backup fixture",
        nodes=(
            NodeDefinition(id="start", type="trigger", config={"kind": "manual"}),
            NodeDefinition(
                id="notify",
                type="action",
                config={"kind": "set_fields", "fields": {"ok": True}},
            ),
        ),
        edges=(EdgeDefinition(source="start", target="notify"),),
    )


def make_run(run_id: str = "run-1", *, workflow_id: str = "orders") -> WorkflowRun:
    return WorkflowRun(
        run_id=run_id,
        workflow_id=workflow_id,
        workflow_version="1",
        status="succeeded",
        started_at=T0,
        finished_at=T0 + timedelta(seconds=1),
        duration=1.0,
        inputs={"items": [1, 2]},
    )


def make_schedule(schedule_id: str = "sched-1") -> Schedule:
    return Schedule(
        schedule_id=schedule_id,
        workflow_id="orders",
        cron=CronExpression.parse("*/5 * * * *"),
        timezone="UTC",
        enabled=True,
        misfire_policy=MisfirePolicy.FIRE_ONCE,
        max_concurrent=2,
    )


def make_credential(name: str = "api-cred") -> CredentialRecord:
    return CredentialRecord(
        name=name,
        credential_type=CredentialType.API_KEY,
        created_at=T0,
        updated_at=T0,
        current_version=1,
        versions=(
            CredentialVersion(
                version=1,
                created_at=T0,
                field_names=("api_key", "header_name"),
                expires_at=T0 + timedelta(days=30),
            ),
        ),
        description="metadata only",
        revision=1,
    )


class FakeClock:
    def __init__(self, value: datetime = T0) -> None:
        self.value = value

    def now(self) -> datetime:
        return self.value


class BackupFixture:
    def __init__(self) -> None:
        self.workflows = InMemoryWorkflowRepository()
        self.runs = InMemoryRunRepository()
        self.schedules = InMemoryScheduleStore()
        self.audit = InMemoryAuditLog()
        self.credentials = InMemoryCredentialRepository()
        self.service = BackupService(
            workflows=self.workflows,
            runs=self.runs,
            schedules=self.schedules,
            audit=self.audit,
            credentials=self.credentials,
            clock=FakeClock(),
        )

    def populate(self) -> None:
        self.workflows.save(make_workflow())
        self.workflows.save(make_workflow("billing", name="Billing"))
        self.runs.save(make_run())
        self.schedules.add(make_schedule())
        self.audit.append(
            "alice",
            "workflow.run",
            "workflow",
            "orders",
            "success",
            request_id="req-1",
            occurred_at=T0,
        )
        self.audit.append(
            "bob",
            "workflow.update",
            "workflow",
            "billing",
            "success",
            occurred_at=T0 + timedelta(seconds=1),
        )
        self.credentials.save(make_credential())


class FailingRunRepository(InMemoryRunRepository):
    def __init__(self) -> None:
        super().__init__()
        self.fail_on_save = False

    def save(self, run: WorkflowRun, *, expected_version: int | None = None) -> int:
        if self.fail_on_save:
            raise RuntimeError("simulated storage failure with secret-like detail")
        return super().save(run, expected_version=expected_version)


class BackupRoundTripTests(unittest.TestCase):
    def test_json_export_manifest_and_round_trip_restore(self) -> None:
        source = BackupFixture()
        source.populate()
        exported = source.service.export_json()
        document = json.loads(exported)
        manifest = document["manifest"]

        self.assertEqual(manifest["format"], BACKUP_FORMAT)
        self.assertEqual(manifest["version"], BACKUP_VERSION)
        self.assertEqual(manifest["created_at"], "2026-01-01T12:00:00.000000+00:00")
        self.assertEqual(
            {name: info["count"] for name, info in manifest["sections"].items()},
            {"workflows": 2, "runs": 1, "schedules": 1, "audit": 2, "credentials": 1},
        )
        self.assertTrue(all(len(info["sha256"]) == 64 for info in manifest["sections"].values()))

        target = BackupFixture()
        result = target.service.restore(exported)

        self.assertFalse(result.dry_run)
        self.assertTrue(result.applied)
        self.assertEqual(result.created, 7)
        self.assertEqual(result.overwritten, 0)
        self.assertEqual(result.skipped, 0)
        self.assertEqual(target.workflows.get("orders"), source.workflows.get("orders"))
        self.assertEqual(target.workflows.get("billing"), source.workflows.get("billing"))
        self.assertEqual(target.runs.get("run-1").to_dict(), source.runs.get("run-1").to_dict())
        self.assertEqual(target.schedules.get("sched-1"), source.schedules.get("sched-1"))
        self.assertEqual(
            [event.to_dict() for event in target.audit.list()],
            [event.to_dict() for event in source.audit.list()],
        )
        self.assertEqual(target.credentials.get("api-cred"), source.credentials.get("api-cred"))
        self.assertTrue(target.audit.verify_chain() is None)

    def test_zip_round_trip_is_deterministic_and_matches_json_counts(self) -> None:
        first = BackupFixture()
        second = BackupFixture()
        first.populate()
        second.populate()

        zip_one = first.service.export_zip()
        zip_two = first.service.export_zip()
        self.assertEqual(zip_one, zip_two)
        self.assertTrue(zipfile.is_zipfile(io.BytesIO(zip_one)))
        with zipfile.ZipFile(io.BytesIO(zip_one)) as archive:
            self.assertEqual(sorted(archive.namelist()), ["manifest.json", "payload.json"])

        package = first.service.parse(zip_one)
        self.assertEqual(package.counts(), {
            "workflows": 2,
            "runs": 1,
            "schedules": 1,
            "audit": 2,
            "credentials": 1,
        })
        target = BackupFixture()
        target.service.restore(zip_one)
        self.assertEqual(target.workflows.count(), 2)
        self.assertEqual(target.audit.count(), 2)

    def test_export_without_credentials_or_schedules_is_valid(self) -> None:
        workflows = InMemoryWorkflowRepository()
        workflows.save(make_workflow())
        service = BackupService(
            workflows=workflows,
            runs=InMemoryRunRepository(),
            schedules=InMemoryScheduleStore(),
            audit=InMemoryAuditLog(),
            clock=FakeClock(),
        )
        package = service.parse(service.export_json())
        self.assertEqual(package.counts(), {
            "workflows": 1,
            "runs": 0,
            "schedules": 0,
            "audit": 0,
            "credentials": 0,
        })
        self.assertEqual(package.manifest.audit_head["count"], 0)
        self.assertEqual(package.manifest.audit_head["latest_hash"], "0" * 64)

    def test_export_rejects_credentials_when_no_credential_sink_configured(self) -> None:
        source = BackupFixture()
        source.populate()
        service = BackupService(
            workflows=source.workflows,
            runs=source.runs,
            schedules=source.schedules,
            audit=source.audit,
            clock=FakeClock(),
        )
        package = source.service.parse(source.service.export_json())
        with self.assertRaises(BackupValidationError):
            service.plan_restore(package)


class BackupIntegrityAndValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = BackupFixture()
        self.fixture.populate()
        self.exported = self.fixture.service.export_json()

    def test_tampered_section_content_is_rejected(self) -> None:
        document = json.loads(self.exported)
        document["sections"]["workflows"][0]["name"] = "Tampered"
        tampered = json.dumps(document, sort_keys=True, separators=(",", ":"))

        with self.assertRaises(BackupIntegrityError) as caught:
            self.fixture.service.parse_json(tampered)
        self.assertEqual(caught.exception.details["section"], "workflows")

    def test_tampered_manifest_digest_or_count_is_rejected(self) -> None:
        document = json.loads(self.exported)
        document["manifest"]["sections"]["runs"]["sha256"] = "a" * 64
        with self.assertRaises(BackupIntegrityError):
            self.fixture.service.parse_json(json.dumps(document))

        document = json.loads(self.exported)
        document["manifest"]["sections"]["runs"]["count"] = 9
        with self.assertRaises(BackupIntegrityError):
            self.fixture.service.parse_json(json.dumps(document))

    def test_tampered_audit_chain_is_rejected_even_with_matching_file_digest(self) -> None:
        document = json.loads(self.exported)
        events = document["sections"]["audit"]
        events[0]["actor_id"] = "mallory"
        canonical = json.dumps(
            {"items": events, "head": document["manifest"]["audit_head"]},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        import hashlib

        document["manifest"]["sections"]["audit"]["sha256"] = hashlib.sha256(canonical).hexdigest()
        tampered = json.dumps(document, sort_keys=True, separators=(",", ":"))

        with self.assertRaises(BackupIntegrityError):
            self.fixture.service.parse_json(tampered)

    def test_tampered_zip_payload_and_unexpected_entry_are_rejected(self) -> None:
        original = self.fixture.service.export_zip()
        manifest_bytes = zipfile.ZipFile(io.BytesIO(original)).read("manifest.json")
        payload = json.loads(zipfile.ZipFile(io.BytesIO(original)).read("payload.json"))
        payload["sections"]["workflows"][0]["name"] = "Changed"
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("manifest.json", manifest_bytes)
            archive.writestr("payload.json", json.dumps(payload))
        with self.assertRaises(BackupIntegrityError):
            self.fixture.service.parse_zip(buffer.getvalue())

        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("manifest.json", manifest_bytes)
            archive.writestr("payload.json", "{}")
            archive.writestr("extra.txt", "unexpected")
        with self.assertRaises(BackupIntegrityError):
            self.fixture.service.parse_zip(buffer.getvalue())

    def test_unsupported_version_and_format_are_rejected(self) -> None:
        document = json.loads(self.exported)
        document["manifest"]["version"] = BACKUP_VERSION + 1
        with self.assertRaises(BackupVersionError) as caught:
            self.fixture.service.parse_json(json.dumps(document))
        self.assertEqual(caught.exception.supported_version, BACKUP_VERSION)
        self.assertEqual(caught.exception.actual_version, BACKUP_VERSION + 1)

        document = json.loads(self.exported)
        document["manifest"]["format"] = "other.backup.format"
        with self.assertRaises(BackupVersionError):
            self.fixture.service.parse_json(json.dumps(document))

    def test_malformed_json_zip_and_bad_types_are_rejected(self) -> None:
        with self.assertRaises(BackupValidationError):
            self.fixture.service.parse_json("not-json")
        with self.assertRaises(BackupValidationError):
            self.fixture.service.parse_json("[]")
        with self.assertRaises(BackupIntegrityError):
            self.fixture.service.parse_zip(b"PK\x03\x04broken")
        with self.assertRaises(BackupValidationError):
            self.fixture.service.parse(123)  # type: ignore[arg-type]

    def test_manifest_validates_required_sections_and_hashes(self) -> None:
        raw = json.loads(self.exported)["manifest"]
        with self.assertRaises(BackupValidationError):
            BackupManifest.from_dict({key: value for key, value in raw.items() if key != "sections"})
        broken = json.loads(self.exported)["manifest"]
        broken["sections"]["audit"]["sha256"] = "not-a-digest"
        with self.assertRaises(BackupIntegrityError):
            BackupManifest.from_dict(broken)

    def test_bad_policy_and_dry_run_type_are_rejected(self) -> None:
        package = self.fixture.service.parse(self.exported)
        with self.assertRaises(BackupValidationError):
            self.fixture.service.plan_restore(package, policy="merge")
        with self.assertRaises(BackupValidationError):
            self.fixture.service.restore(package, dry_run="yes")  # type: ignore[arg-type]


class BackupRestoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.source = BackupFixture()
        self.source.populate()
        self.exported = self.source.service.export_json()

    def test_dry_run_previews_create_overwrite_and_skip_without_mutation(self) -> None:
        target = BackupFixture()
        target.workflows.save(make_workflow("orders", name="Existing"))
        differing_credential = make_credential()
        diff_version = CredentialVersion(
            version=1,
            created_at=T0,
            field_names=("api_key",),
            expires_at=T0 + timedelta(days=1),
        )
        differing_credential = CredentialRecord(
            name="api-cred",
            credential_type=CredentialType.API_KEY,
            created_at=T0,
            updated_at=T0,
            current_version=1,
            versions=(diff_version,),
            description="different local metadata",
            revision=2,
        )
        target.credentials.save(differing_credential)
        before_workflow = target.workflows.get("orders")
        before_credential = target.credentials.get("api-cred")

        result = target.service.restore(
            self.exported,
            policy=ConflictPolicy.OVERWRITE,
            dry_run=True,
        )
        self.assertTrue(result.dry_run)
        self.assertFalse(result.applied)
        self.assertEqual(result.plan.policy, ConflictPolicy.OVERWRITE)
        self.assertEqual(result.created, 5)
        self.assertEqual(result.overwritten, 2)
        self.assertEqual(result.skipped, 0)
        self.assertTrue(result.plan.changed)
        items = {(item.section, item.record_id): item.action for item in result.plan.items}
        self.assertEqual(items[("workflows", "orders")], RestoreAction.OVERWRITE)
        self.assertEqual(items[("workflows", "billing")], RestoreAction.CREATE)
        self.assertEqual(target.workflows.get("orders"), before_workflow)
        self.assertEqual(target.credentials.get("api-cred"), before_credential)
        self.assertEqual(target.audit.count(), 0)

    def test_conflict_skip_preserves_existing_records(self) -> None:
        target = BackupFixture()
        target.populate()
        target.workflows.save(make_workflow("orders", name="Locally Modified"))
        target.audit = InMemoryAuditLog()
        target.audit.append(
            "local",
            "workflow.run",
            "workflow",
            "orders",
            "success",
            occurred_at=T0 + timedelta(hours=2),
        )
        target.service = BackupService(
            workflows=target.workflows,
            runs=target.runs,
            schedules=target.schedules,
            audit=target.audit,
            credentials=target.credentials,
            clock=FakeClock(),
        )

        result = target.service.restore(self.exported, policy="skip")
        self.assertEqual(result.skipped, 7)
        self.assertEqual(result.created, 0)
        self.assertEqual(target.workflows.get("orders").name, "Locally Modified")
        self.assertEqual(target.audit.count(), 1)

    def test_conflict_overwrite_replaces_existing_records_and_is_idempotent(self) -> None:
        target = BackupFixture()
        target.workflows.save(make_workflow("orders", name="Old Local"))
        target.schedules.add(make_schedule())
        target.schedules.remove("sched-1")
        target.schedules.add(
            Schedule(
                schedule_id="sched-1",
                workflow_id="orders",
                cron=CronExpression.parse("0 0 * * *"),
                enabled=False,
            )
        )

        result = target.service.restore(self.exported, policy=ConflictPolicy.OVERWRITE)
        self.assertEqual(result.overwritten, 2)
        self.assertEqual(result.created, 5)
        self.assertEqual(target.workflows.get("orders").name, "Orders")
        self.assertEqual(target.schedules.get("sched-1").cron.expression, "*/5 * * * *")

        second = target.service.restore(self.exported, policy=ConflictPolicy.OVERWRITE)
        self.assertEqual(second.overwritten, 0)
        self.assertEqual(second.created, 0)
        self.assertEqual(second.skipped, 7)
        self.assertFalse(second.plan.changed)

    def test_conflict_error_aborts_before_writing_anything(self) -> None:
        target = BackupFixture()
        target.workflows.save(make_workflow("orders", name="Existing"))
        count_before = target.runs.count()
        with self.assertRaises(BackupRestoreConflictError) as caught:
            target.service.restore(self.exported, policy=ConflictPolicy.ERROR)
        self.assertEqual(caught.exception.section, "workflows")
        self.assertEqual(target.workflows.get("orders").name, "Existing")
        self.assertEqual(target.runs.count(), count_before)

    def test_failed_restore_rolls_back_all_mutated_sections(self) -> None:
        failing_runs = FailingRunRepository()
        target = BackupFixture()
        target.runs = failing_runs
        target.workflows.save(make_workflow("orders", name="Before Failure"))
        target.schedules.add(
            Schedule(
                schedule_id="sched-1",
                workflow_id="orders",
                cron=CronExpression.parse("0 0 * * *"),
                enabled=False,
            )
        )
        target.audit.append(
            "local",
            "workflow.run",
            "workflow",
            "orders",
            "success",
            occurred_at=T0,
        )
        target.service = BackupService(
            workflows=target.workflows,
            runs=failing_runs,
            schedules=target.schedules,
            audit=target.audit,
            credentials=target.credentials,
            clock=FakeClock(),
        )
        failing_runs.fail_on_save = True

        with self.assertRaises(BackupError) as caught:
            target.service.restore(self.exported, policy=ConflictPolicy.OVERWRITE)
        self.assertNotIn("secret-like", str(caught.exception))

        self.assertEqual(target.workflows.get("orders").name, "Before Failure")
        self.assertIsNone(target.workflows.get("billing"))
        self.assertEqual(target.runs.count(), 0)
        self.assertEqual(target.schedules.get("sched-1").cron.expression, "0 0 * * *")
        self.assertEqual(target.audit.count(), 1)

    def test_audit_restore_rejects_conflicting_chain_and_appends_matching_prefix(self) -> None:
        conflicting = BackupFixture()
        conflicting.audit.append(
            "other",
            "workflow.update",
            "workflow",
            "other",
            "success",
            occurred_at=T0 + timedelta(hours=3),
        )
        with self.assertRaises(BackupRestoreConflictError):
            conflicting.service.restore(self.exported, policy=ConflictPolicy.OVERWRITE)

        prefix = BackupFixture()
        prefix.audit = InMemoryAuditLog()
        source_events = list(self.source.audit.list())
        prefix.audit.import_events(source_events[:1])
        prefix.service = BackupService(
            workflows=prefix.workflows,
            runs=prefix.runs,
            schedules=prefix.schedules,
            audit=prefix.audit,
            credentials=prefix.credentials,
            clock=FakeClock(),
        )
        result = prefix.service.restore(self.exported, policy=ConflictPolicy.OVERWRITE)
        self.assertEqual(result.skipped, 1)
        self.assertEqual(result.created, 6)
        self.assertEqual(prefix.audit.count(), 2)
        self.assertEqual(prefix.audit.latest_hash(), source_events[-1].event_hash)
        prefix.audit.verify_chain()

    def test_restore_from_package_object_supports_skip_and_empty_backup(self) -> None:
        package = self.source.service.parse(self.exported)
        target = BackupFixture()
        result = target.service.restore(package, policy=ConflictPolicy.SKIP)
        self.assertEqual(result.created, 7)

        empty_source = BackupFixture()
        empty_export = empty_source.service.export_json()
        empty_target = BackupFixture()
        empty_result = empty_target.service.restore(empty_export)
        self.assertEqual(empty_result.created, 0)
        self.assertEqual(empty_result.skipped, 0)
        self.assertFalse(empty_result.plan.changed)


if __name__ == "__main__":
    unittest.main()
