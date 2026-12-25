"""Standard-library tests for FlowForge persistence ports and adapters."""

from __future__ import annotations

import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flowforge import (
    DuplicateRecordError,
    EdgeDefinition,
    EnvSecretVault,
    ErrorRecord,
    InMemoryOutbox,
    InMemoryRunRepository,
    InMemorySecretVault,
    InMemoryWorkflowRepository,
    NodeDefinition,
    NodeRun,
    OutboxEvent,
    OutboxStore,
    RecordNotFoundError,
    RunRepository,
    RunStatus,
    SQLiteOutbox,
    SQLiteRunRepository,
    SQLiteStore,
    SQLiteWorkflowRepository,
    SecretNotFoundError,
    SecretResolutionError,
    SerializationError,
    ValidationError,
    VersionConflictError,
    WorkflowDefinition,
    WorkflowRepository,
    WorkflowRun,
    resolve_config_secrets,
    resolve_secret_reference,
)

UTC = timezone.utc
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def make_workflow(workflow_id: str = "orders", *, description: str = "") -> WorkflowDefinition:
    return WorkflowDefinition(
        id=workflow_id,
        name="Orders",
        version="1",
        description=description,
        nodes=(
            NodeDefinition(
                id="start",
                type="trigger",
                config={"kind": "manual", "labels": ["a", "b"]},
            ),
            NodeDefinition(
                id="notify",
                type="action",
                config={"kind": "set_fields", "fields": {"ok": True}},
            ),
        ),
        edges=(EdgeDefinition(source="start", target="notify"),),
    )


def make_run(
    run_id: str,
    *,
    workflow_id: str = "orders",
    status: RunStatus = RunStatus.SUCCEEDED,
    started_at: datetime | None = T0,
    finished_at: datetime | None = None,
    inputs: dict | None = None,
) -> WorkflowRun:
    return WorkflowRun(
        run_id=run_id,
        workflow_id=workflow_id,
        workflow_version="1",
        status=status,
        started_at=started_at,
        finished_at=finished_at,
        duration=0.25,
        inputs={} if inputs is None else inputs,
        node_runs={
            "notify": NodeRun(
                node_id="notify",
                node_type="action",
                idempotency_key=f"{workflow_id}:{run_id}:notify",
                status=RunStatus.SUCCEEDED,
                attempts=1,
                output={"ok": True},
            )
        },
    )


def make_event(
    event_id: str = "evt-1",
    *,
    created_at: datetime = T0,
    payload: dict | None = None,
) -> OutboxEvent:
    return OutboxEvent(
        id=event_id,
        aggregate="run",
        event_type="run.completed",
        payload={"run_id": "run-1"} if payload is None else payload,
        created_at=created_at,
    )


class SerializationRoundTripTests(unittest.TestCase):
    def test_workflow_run_round_trip_preserves_semantics(self) -> None:
        run = make_run(
            "run-1",
            started_at=T0,
            finished_at=T0 + timedelta(seconds=2),
            inputs={"items": [1, 2], "nested": {"ok": True}},
        )
        run.error = ErrorRecord(
            code="NODE_FAILED",
            error_type="RuntimeError",
            message="boom",
            details={"attempt": 2},
            node_id="notify",
            attempt=2,
        )
        payload = run.to_dict()
        restored = WorkflowRun.from_dict(payload)
        self.assertEqual(restored.to_dict(), payload)
        self.assertEqual(restored.status, RunStatus.SUCCEEDED)
        self.assertEqual(restored.started_at, T0)
        self.assertEqual(restored.node_runs["notify"].output, {"ok": True})
        self.assertEqual(restored.error.code, "NODE_FAILED")

    def test_run_from_dict_accepts_minimal_payload_and_rejects_malformed(self) -> None:
        restored = WorkflowRun.from_dict({"run_id": "r", "workflow_id": "w"})
        self.assertEqual(restored.status, RunStatus.PENDING)
        self.assertEqual(restored.inputs, {})
        with self.assertRaises(SerializationError):
            WorkflowRun.from_dict(
                {"run_id": "r", "workflow_id": "w", "status": "not-a-status"}
            )
        with self.assertRaises(SerializationError):
            WorkflowRun.from_dict(
                {
                    "run_id": "r",
                    "workflow_id": "w",
                    "started_at": "not-a-timestamp",
                }
            )
        with self.assertRaises(SerializationError):
            WorkflowRun.from_dict({"run_id": "r", "workflow_id": "w", "extra": 1})

    def test_outbox_event_round_trip_and_payload_immutability(self) -> None:
        event = make_event(payload={"nested": {"ids": [1, 2]}})
        restored = OutboxEvent.from_dict(event.to_dict())
        self.assertEqual(restored.to_dict(), event.to_dict())
        with self.assertRaises(TypeError):
            restored.payload["new"] = "value"  # type: ignore[index]
        with self.assertRaises(SerializationError):
            OutboxEvent.from_dict(
                {
                    "id": "e",
                    "aggregate": "run",
                    "event_type": "run.saved",
                    "payload": [],
                }
            )


class InMemoryWorkflowRepositoryTests(unittest.TestCase):
    def test_workflow_crud_versions_and_protocol(self) -> None:
        repo = InMemoryWorkflowRepository()
        self.assertIsInstance(repo, WorkflowRepository)
        workflow = make_workflow()
        self.assertEqual(repo.save(workflow), 1)
        self.assertEqual(repo.get("orders"), workflow)
        self.assertEqual(repo.get_version("orders"), 1)
        self.assertEqual(repo.get_with_version("orders"), (workflow, 1))

        updated = make_workflow(description="updated")
        self.assertEqual(repo.save(updated, expected_version=1), 2)
        self.assertEqual(repo.get("orders").description, "updated")
        self.assertTrue(repo.delete("orders", expected_version=2))
        self.assertIsNone(repo.get("orders"))
        self.assertFalse(repo.delete("orders"))

    def test_workflow_pagination_and_count(self) -> None:
        repo = InMemoryWorkflowRepository()
        for workflow_id in ("charlie", "alpha", "bravo"):
            repo.save(make_workflow(workflow_id))
        self.assertEqual(repo.count(), 3)
        self.assertEqual([wf.id for wf in repo.list(limit=2)], ["alpha", "bravo"])
        self.assertEqual([wf.id for wf in repo.list(limit=2, offset=2)], ["charlie"])
        with self.assertRaises(ValidationError):
            repo.list(limit=0)

    def test_workflow_optimistic_concurrency_conflict(self) -> None:
        repo = InMemoryWorkflowRepository()
        repo.save(make_workflow())
        with self.assertRaises(VersionConflictError) as caught:
            repo.save(make_workflow(description="stale"), expected_version=0)
        error = caught.exception
        self.assertEqual(error.code, "VERSION_CONFLICT")
        self.assertEqual(error.expected_version, 0)
        self.assertEqual(error.actual_version, 1)
        with self.assertRaises(VersionConflictError):
            repo.delete("orders", expected_version=99)
        self.assertIsNotNone(repo.get("orders"))

    def test_workflow_get_returns_isolated_object(self) -> None:
        repo = InMemoryWorkflowRepository()
        workflow = make_workflow()
        repo.save(workflow)
        first = repo.get("orders")
        second = repo.get("orders")
        self.assertIsNot(first, second)
        self.assertIsNot(first, workflow)
        self.assertEqual(first, second)


class InMemoryRunRepositoryTests(unittest.TestCase):
    def test_run_crud_deep_copy_isolation_and_protocol(self) -> None:
        repo = InMemoryRunRepository()
        self.assertIsInstance(repo, RunRepository)
        run = make_run("run-1", inputs={"nested": {"value": 1}})
        self.assertEqual(repo.save(run), 1)

        run.status = RunStatus.FAILED
        run.inputs["nested"]["value"] = 999
        stored = repo.get("run-1")
        self.assertEqual(stored.status, RunStatus.SUCCEEDED)
        self.assertEqual(stored.inputs["nested"]["value"], 1)

        stored.inputs["nested"]["value"] = 123
        self.assertEqual(repo.get("run-1").inputs["nested"]["value"], 1)
        self.assertTrue(repo.delete("run-1", expected_version=1))
        self.assertIsNone(repo.get("run-1"))

    def test_run_filters_by_status_workflow_time_and_pagination(self) -> None:
        repo = InMemoryRunRepository()
        repo.save(make_run("r1", status=RunStatus.SUCCEEDED, started_at=T0))
        repo.save(
            make_run(
                "r2",
                status=RunStatus.FAILED,
                started_at=T0 + timedelta(minutes=1),
            )
        )
        repo.save(
            make_run(
                "r3",
                workflow_id="other",
                status=RunStatus.SUCCEEDED,
                started_at=T0 + timedelta(minutes=2),
            )
        )
        self.assertEqual([run.run_id for run in repo.list(status="succeeded")], ["r3", "r1"])
        self.assertEqual(
            [run.run_id for run in repo.list(workflow_id="orders", status=RunStatus.FAILED)],
            ["r2"],
        )
        self.assertEqual(
            [
                run.run_id
                for run in repo.list(
                    started_after=T0 + timedelta(seconds=30),
                    started_before=T0 + timedelta(minutes=2),
                )
            ],
            ["r3", "r2"],
        )
        self.assertEqual([run.run_id for run in repo.list(limit=1, offset=1)], ["r2"])
        self.assertEqual(repo.count(status=RunStatus.SUCCEEDED), 2)

    def test_run_optimistic_concurrency_conflict(self) -> None:
        repo = InMemoryRunRepository()
        repo.save(make_run("r1"))
        with self.assertRaises(VersionConflictError) as caught:
            repo.save(make_run("r1", status=RunStatus.FAILED), expected_version=0)
        self.assertEqual(caught.exception.actual_version, 1)
        self.assertEqual(repo.get("r1").status, RunStatus.SUCCEEDED)

    def test_memory_save_run_with_events_is_atomic_on_duplicate(self) -> None:
        outbox = InMemoryOutbox()
        repo = InMemoryRunRepository(outbox=outbox)
        outbox.enqueue(make_event("duplicate"))
        with self.assertRaises(DuplicateRecordError):
            repo.save_run_with_events(
                make_run("atomic-run"),
                [make_event("new-event"), make_event("duplicate")],
            )
        self.assertIsNone(repo.get("atomic-run"))
        self.assertIsNone(outbox.get("new-event"))
        self.assertEqual(outbox.count(), 1)

    def test_memory_repository_is_thread_safe(self) -> None:
        repo = InMemoryRunRepository()

        def save_one(index: int) -> int:
            return repo.save(make_run(f"run-{index}"))

        with ThreadPoolExecutor(max_workers=8) as pool:
            versions = list(pool.map(save_one, range(40)))
        self.assertEqual(versions, [1] * 40)
        self.assertEqual(repo.count(), 40)


class SQLiteRepositoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = SQLiteStore(":memory:")
        self.addCleanup(self.store.close)

    def test_sqlite_workflow_crud_round_trip_and_conflict(self) -> None:
        repo = self.store.workflows
        workflow = make_workflow()
        self.assertIsInstance(repo, WorkflowRepository)
        self.assertEqual(repo.save(workflow), 1)
        self.assertEqual(repo.get("orders"), workflow)
        self.assertEqual(repo.get_with_version("orders"), (workflow, 1))

        with self.assertRaises(VersionConflictError):
            repo.save(make_workflow(description="stale"), expected_version=0)
        self.assertEqual(
            repo.save(make_workflow(description="updated"), expected_version=1),
            2,
        )
        self.assertEqual(repo.get("orders").description, "updated")
        self.assertEqual(repo.count(), 1)
        self.assertTrue(repo.delete("orders", expected_version=2))
        self.assertIsNone(repo.get("orders"))

    def test_sqlite_run_crud_filters_and_pagination(self) -> None:
        repo = self.store.runs
        self.assertIsInstance(repo, RunRepository)
        repo.save(make_run("r1", status=RunStatus.SUCCEEDED, started_at=T0))
        repo.save(
            make_run(
                "r2",
                status=RunStatus.FAILED,
                started_at=T0 + timedelta(minutes=1),
                finished_at=T0 + timedelta(minutes=2),
            )
        )
        repo.save(
            make_run(
                "r3",
                workflow_id="other",
                status=RunStatus.SUCCEEDED,
                started_at=T0 + timedelta(minutes=3),
            )
        )
        self.assertEqual(repo.get("r2").status, RunStatus.FAILED)
        self.assertEqual(repo.get("r2").to_dict(), make_run(
            "r2",
            status=RunStatus.FAILED,
            started_at=T0 + timedelta(minutes=1),
            finished_at=T0 + timedelta(minutes=2),
        ).to_dict())
        self.assertEqual([run.run_id for run in repo.list(status="succeeded")], ["r3", "r1"])
        self.assertEqual(
            [
                run.run_id
                for run in repo.list(
                    workflow_id="orders",
                    started_after=T0 + timedelta(seconds=30),
                    finished_before=T0 + timedelta(minutes=5),
                )
            ],
            ["r2"],
        )
        self.assertEqual([run.run_id for run in repo.list(limit=1, offset=1)], ["r2"])
        self.assertEqual(repo.count(workflow_id="orders"), 2)

    def test_sqlite_optimistic_conflict_rolls_back_update(self) -> None:
        repo = self.store.runs
        repo.save(make_run("r1"))
        with self.assertRaises(VersionConflictError):
            repo.save(make_run("r1", status=RunStatus.FAILED), expected_version=0)
        stored = repo.get("r1")
        self.assertEqual(stored.status, RunStatus.SUCCEEDED)
        self.assertEqual(repo.get_version("r1"), 1)

    def test_sqlite_transaction_rollback_removes_writes(self) -> None:
        with self.assertRaises(RuntimeError):
            with self.store.transaction():
                self.store.workflows.save(make_workflow())
                self.store.outbox.enqueue(make_event())
                raise RuntimeError("abort")
        self.assertIsNone(self.store.workflows.get("orders"))
        self.assertIsNone(self.store.outbox.get("evt-1"))

    def test_sqlite_save_run_with_events_is_atomic_on_duplicate(self) -> None:
        self.store.outbox.enqueue(make_event("duplicate"))
        with self.assertRaises(DuplicateRecordError):
            self.store.save_run_with_events(
                make_run("atomic-run"),
                [make_event("new-event"), make_event("duplicate")],
            )
        self.assertIsNone(self.store.runs.get("atomic-run"))
        self.assertIsNone(self.store.outbox.get("new-event"))
        self.assertEqual(self.store.outbox.count(), 1)

    def test_sqlite_save_run_with_events_commits_together(self) -> None:
        version = self.store.save_run_with_events(
            make_run("run-1"),
            [make_event("evt-1")],
        )
        self.assertEqual(version, 1)
        self.assertEqual(self.store.runs.get("run-1").run_id, "run-1")
        self.assertEqual(self.store.outbox.get("evt-1").id, "evt-1")

    def test_sqlite_file_persistence_and_migration_version(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "flowforge.sqlite3"
            with SQLiteStore(path) as store:
                self.assertEqual(store.schema_version, 1)
                store.workflows.save(make_workflow())
                store.runs.save(make_run("run-1"))
                versions = [
                    row["version"]
                    for row in store.database.connection.execute(
                        "SELECT version FROM schema_migrations ORDER BY version"
                    )
                ]
                self.assertEqual(versions, [1])
            with SQLiteStore(path) as reopened:
                self.assertEqual(reopened.schema_version, 1)
                self.assertEqual(reopened.workflows.get("orders"), make_workflow())
                self.assertEqual(reopened.runs.get("run-1").run_id, "run-1")

    def test_sqlite_queries_are_parameterized(self) -> None:
        repo = self.store.runs
        repo.save(make_run("r1"))
        malicious = "' OR 1=1 --"
        self.assertEqual(repo.list(workflow_id=malicious), [])
        self.assertEqual(repo.count(workflow_id=malicious), 0)
        with self.assertRaises(ValidationError):
            repo.list(status="succeeded' OR '1'='1")

    def test_sqlite_individual_repositories_share_database_object(self) -> None:
        workflows = SQLiteWorkflowRepository(self.store.database)
        runs = SQLiteRunRepository(self.store.database)
        outbox = SQLiteOutbox(self.store.database)
        workflows.save(make_workflow())
        runs.save(make_run("run-1"))
        outbox.enqueue(make_event())
        self.assertEqual(workflows.count(), 1)
        self.assertEqual(runs.count(), 1)
        self.assertEqual(outbox.count(), 1)


class OutboxLifecycleTests(unittest.TestCase):
    def _assert_lifecycle(self, outbox: OutboxStore) -> None:
        self.assertIsInstance(outbox, OutboxStore)
        first = outbox.enqueue(make_event("evt-1", created_at=T0))
        second = outbox.enqueue(
            "run",
            "run.failed",
            {"run_id": "run-2"},
            event_id="evt-2",
            created_at=T0 + timedelta(seconds=1),
        )
        self.assertEqual(first.attempts, 0)
        self.assertEqual(second.attempts, 0)

        claimed = outbox.claim(T0, limit=10, lease_seconds=30)
        self.assertEqual([event.id for event in claimed], ["evt-1", "evt-2"])
        self.assertEqual([event.attempts for event in claimed], [1, 1])
        self.assertEqual(claimed[0].next_attempt_at, T0 + timedelta(seconds=30))
        self.assertEqual(outbox.claim(T0 + timedelta(seconds=29), limit=10), [])

        published = outbox.mark_published("evt-1", published_at=T0 + timedelta(seconds=5))
        self.assertEqual(published.published_at, T0 + timedelta(seconds=5))
        self.assertIsNone(published.next_attempt_at)
        self.assertEqual([event.id for event in outbox.list(published=True)], ["evt-1"])

        failed = outbox.mark_failed(
            "evt-2",
            now=T0 + timedelta(seconds=31),
            base_delay=10,
            max_delay=60,
        )
        self.assertEqual(failed.next_attempt_at, T0 + timedelta(seconds=41))
        self.assertEqual(outbox.claim(T0 + timedelta(seconds=40)), [])
        retried = outbox.claim(T0 + timedelta(seconds=41), limit=10)
        self.assertEqual([event.id for event in retried], ["evt-2"])
        self.assertEqual(retried[0].attempts, 2)

    def test_in_memory_outbox_lifecycle(self) -> None:
        self._assert_lifecycle(InMemoryOutbox())

    def test_sqlite_outbox_lifecycle(self) -> None:
        with SQLiteStore() as store:
            self._assert_lifecycle(store.outbox)

    def test_outbox_failure_backoff_grows_and_caps(self) -> None:
        for outbox in (InMemoryOutbox(), SQLiteOutbox()):
            with self.subTest(adapter=type(outbox).__name__):
                outbox.enqueue(make_event())
                outbox.claim(T0, lease_seconds=1)
                first = outbox.mark_failed("evt-1", now=T0, base_delay=10, max_delay=15)
                self.assertEqual(first.next_attempt_at, T0 + timedelta(seconds=10))
                outbox.claim(T0 + timedelta(seconds=10), lease_seconds=1)
                second = outbox.mark_failed(
                    "evt-1",
                    now=T0 + timedelta(seconds=10),
                    base_delay=10,
                    max_delay=15,
                )
                self.assertEqual(
                    second.next_attempt_at,
                    T0 + timedelta(seconds=25),
                )

    def test_outbox_lease_expiry_allows_reclaim(self) -> None:
        for outbox in (InMemoryOutbox(), SQLiteOutbox()):
            with self.subTest(adapter=type(outbox).__name__):
                outbox.enqueue(make_event())
                self.assertEqual(len(outbox.claim(T0, lease_seconds=10)), 1)
                self.assertEqual(outbox.claim(T0 + timedelta(seconds=9)), [])
                reclaimed = outbox.claim(T0 + timedelta(seconds=10))
                self.assertEqual(len(reclaimed), 1)
                self.assertEqual(reclaimed[0].attempts, 2)

    def test_outbox_duplicate_and_missing_events_raise(self) -> None:
        for outbox in (InMemoryOutbox(), SQLiteOutbox()):
            with self.subTest(adapter=type(outbox).__name__):
                outbox.enqueue(make_event())
                with self.assertRaises(DuplicateRecordError):
                    outbox.enqueue(make_event())
                with self.assertRaises(RecordNotFoundError):
                    outbox.mark_published("missing")
                with self.assertRaises(RecordNotFoundError):
                    outbox.mark_failed("missing")

    def test_outbox_payload_is_isolated_from_caller_mutation(self) -> None:
        source = {"nested": {"value": 1}}
        outbox = InMemoryOutbox()
        outbox.enqueue(make_event(payload=source))
        source["nested"]["value"] = 2
        stored = outbox.get("evt-1")
        self.assertEqual(stored.payload["nested"]["value"], 1)
        with self.assertRaises(TypeError):
            stored.payload["nested"]["value"] = 3  # type: ignore[index]


class SecretVaultTests(unittest.TestCase):
    def test_env_secret_vault_reads_by_reference_name_and_prefix(self) -> None:
        direct = EnvSecretVault({"API_TOKEN": "value-1"})
        self.assertEqual(direct.get("API_TOKEN"), "value-1")
        prefixed = EnvSecretVault(
            {"FLOWFORGE_SECRET_API_TOKEN": "value-2"},
            prefix="FLOWFORGE_SECRET_",
        )
        self.assertEqual(prefixed.get("API_TOKEN"), "value-2")
        with self.assertRaises(SecretNotFoundError):
            direct.get("MISSING")

    def test_memory_secret_vault_set_get_delete(self) -> None:
        vault = InMemorySecretVault({"first": "v1"})
        vault.set("second", "v2")
        self.assertEqual(vault.get("second"), "v2")
        self.assertTrue(vault.delete("first"))
        self.assertFalse(vault.delete("first"))
        with self.assertRaises(SecretNotFoundError):
            vault.get("first")

    def test_resolve_config_secrets_recursively(self) -> None:
        vault = InMemorySecretVault({"api-key": "s3cr3t", "token": "tok"})
        config = {
            "headers": {"Authorization": "Bearer secret://token"},
            "exact": "secret://api-key",
            "nested": [{"value": "secret://token"}],
            "tuple": ("secret://api-key", "plain"),
        }
        resolved = resolve_config_secrets(config, vault)
        self.assertEqual(resolved["headers"]["Authorization"], "Bearer secret://token")
        self.assertEqual(resolved["exact"], "s3cr3t")
        self.assertEqual(resolved["nested"][0]["value"], "tok")
        self.assertEqual(resolved["tuple"], ("s3cr3t", "plain"))
        self.assertEqual(config["exact"], "secret://api-key")

    def test_resolve_secret_reference_rejects_malformed_references(self) -> None:
        vault = InMemorySecretVault({"valid": "v"})
        for reference in ("plain", "secret://", "secret://bad name", "secret://a/b"):
            with self.subTest(reference=reference):
                with self.assertRaises(SecretResolutionError) as caught:
                    resolve_secret_reference(reference, vault)
                self.assertEqual(caught.exception.code, "SECRET_RESOLUTION_ERROR")

    def test_secret_values_do_not_leak_in_errors_or_reprs(self) -> None:
        secret_value = "TOPSECRET-DO-NOT-LEAK-98765"
        memory_vault = InMemorySecretVault({"api_key": secret_value})
        env_vault = EnvSecretVault({"api_key": secret_value})
        for vault in (memory_vault, env_vault):
            with self.subTest(vault=type(vault).__name__):
                self.assertNotIn(secret_value, repr(vault))
                with self.assertRaises(SecretNotFoundError) as caught:
                    vault.get("missing")
                self.assertNotIn(secret_value, str(caught.exception))
                self.assertNotIn(secret_value, repr(caught.exception))
                self.assertNotIn(secret_value, str(caught.exception.to_dict()))

        with self.assertRaises(SecretNotFoundError) as missing:
            resolve_config_secrets({"token": "secret://missing"}, memory_vault)
        self.assertNotIn(secret_value, str(missing.exception))
        self.assertNotIn(secret_value, repr(missing.exception))

        with self.assertRaises(SecretResolutionError) as malformed:
            resolve_secret_reference(f"not-a-reference-{secret_value}", memory_vault)
        self.assertNotIn(secret_value, str(malformed.exception))
        self.assertNotIn(secret_value, repr(malformed.exception))


if __name__ == "__main__":
    unittest.main()
