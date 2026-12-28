"""SQLite-backed tests for the generic PEP 249 DB-API persistence adapter."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier, Lock, Thread
from typing import Any

from flowforge import (
    DDL_STATEMENTS,
    SCHEMA_STATEMENTS,
    SCHEMA_VERSION,
    ConnectionFactory,
    DBAPIConnection,
    DBAPICursor,
    DBAPIDatabase,
    DBAPIOutbox,
    DBAPIOutboxStore,
    DBAPIRunRepository,
    DBAPIStore,
    DBAPIWorkflowRepository,
    DuplicateRecordError,
    EdgeDefinition,
    NodeDefinition,
    NodeRun,
    OutboxEvent,
    OutboxStore,
    PersistenceError,
    RecordNotFoundError,
    RunRepository,
    RunStatus,
    ValidationError,
    VersionConflictError,
    WorkflowDefinition,
    WorkflowRepository,
    WorkflowRun,
)

UTC = timezone.utc
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def make_workflow(
    workflow_id: str = "orders",
    *,
    description: str = "",
) -> WorkflowDefinition:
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
    inputs: dict[str, Any] | None = None,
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
    payload: dict[str, Any] | None = None,
) -> OutboxEvent:
    return OutboxEvent(
        id=event_id,
        aggregate="run",
        event_type="run.completed",
        payload={"run_id": "run-1"} if payload is None else payload,
        created_at=created_at,
    )


class FormatStyleCursor:
    def __init__(self, cursor: sqlite3.Cursor, executed: list[str]) -> None:
        self._cursor = cursor
        self._executed = executed

    @property
    def rowcount(self) -> int:
        return self._cursor.rowcount

    def execute(
        self,
        operation: str,
        parameters: tuple[Any, ...] | None = None,
    ) -> sqlite3.Cursor:
        self._executed.append(operation)
        adapted = operation.replace("%s", "?")
        if parameters is None:
            return self._cursor.execute(adapted)
        return self._cursor.execute(adapted, parameters)

    def fetchone(self) -> Any:
        return self._cursor.fetchone()

    def fetchall(self) -> list[Any]:
        return self._cursor.fetchall()

    def close(self) -> None:
        self._cursor.close()


class FormatStyleConnection:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection
        self.executed: list[str] = []

    @property
    def in_transaction(self) -> bool:
        return self._connection.in_transaction

    def cursor(self) -> FormatStyleCursor:
        return FormatStyleCursor(self._connection.cursor(), self.executed)

    def commit(self) -> None:
        self._connection.commit()

    def rollback(self) -> None:
        self._connection.rollback()

    def close(self) -> None:
        self._connection.close()


class FailingCursor:
    rowcount = -1

    def execute(
        self,
        operation: str,
        parameters: tuple[Any, ...] | None = None,
    ) -> None:
        normalized = operation.lstrip()
        if normalized.startswith(("BEGIN", "CREATE")):
            return None
        raise RuntimeError("driver failure containing DB-SECRET-VALUE")

    def fetchone(self) -> Any:
        return None

    def fetchall(self) -> list[Any]:
        return []

    def close(self) -> None:
        pass


class FailingConnection:
    def __init__(self) -> None:
        self.closed = False

    def cursor(self) -> FailingCursor:
        return FailingCursor()

    def commit(self) -> None:
        pass

    def rollback(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


class DBAPIDatabaseTests(unittest.TestCase):
    def test_schema_ddl_indexes_protocols_and_public_exports(self) -> None:
        connections: list[sqlite3.Connection] = []

        def factory() -> sqlite3.Connection:
            connection = sqlite3.connect(":memory:")
            connections.append(connection)
            return connection

        store = DBAPIStore(factory)
        self.addCleanup(store.close)

        self.assertEqual(len(connections), 1)
        self.assertIs(store.connection, connections[0])
        self.assertEqual(SCHEMA_VERSION, 1)
        self.assertEqual(DDL_STATEMENTS, SCHEMA_STATEMENTS)
        self.assertEqual(store.schema_version, SCHEMA_VERSION)
        self.assertIs(DBAPIOutboxStore, DBAPIOutbox)

        self.assertIsInstance(store.workflows, DBAPIWorkflowRepository)
        self.assertIsInstance(store.runs, DBAPIRunRepository)
        self.assertIsInstance(store.outbox, DBAPIOutbox)
        self.assertIsInstance(store.workflows, WorkflowRepository)
        self.assertIsInstance(store.runs, RunRepository)
        self.assertIsInstance(store.outbox, OutboxStore)

        rows = connections[0].execute(
            "SELECT type, name FROM sqlite_master WHERE type IN ('table', 'index')"
        ).fetchall()
        names = {name for _, name in rows}
        for required in (
            "workflows",
            "runs",
            "outbox_events",
            "idx_runs_workflow_id",
            "idx_runs_status",
            "idx_runs_started_at",
            "idx_runs_finished_at",
            "idx_outbox_pending",
        ):
            self.assertIn(required, names)

        store.close()
        with self.assertRaises(sqlite3.ProgrammingError):
            connections[0].execute("SELECT 1")

    def test_close_is_idempotent_and_closed_database_rejects_operations(self) -> None:
        store = DBAPIStore(lambda: sqlite3.connect(":memory:"))
        store.close()
        store.close()
        with self.assertRaises(PersistenceError):
            store.workflows.count()
        with self.assertRaises(PersistenceError):
            store.outbox.claim()
        with self.assertRaises(PersistenceError):
            store.transaction().__enter__()

    def test_invalid_factory_paramstyle_and_connection_are_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            DBAPIDatabase("not-callable")  # type: ignore[arg-type]
        with self.assertRaises(ValidationError):
            DBAPIDatabase(lambda: sqlite3.connect(":memory:"), paramstyle="named")
        with self.assertRaises(ValidationError):
            DBAPIDatabase(
                lambda: sqlite3.connect(":memory:"),
                initialize="yes",  # type: ignore[arg-type]
            )
        with self.assertRaises(PersistenceError):
            DBAPIDatabase(lambda: None)  # type: ignore[arg-type]
        with self.assertRaises(ValidationError):
            DBAPIWorkflowRepository(object())  # type: ignore[arg-type]
        store = DBAPIStore(lambda: sqlite3.connect(":memory:"))
        try:
            with self.assertRaises(ValidationError):
                store.workflows.list(limit=0)
        finally:
            store.close()

    def test_format_paramstyle_adapts_placeholders_for_full_lifecycle(self) -> None:
        wrapped = FormatStyleConnection(sqlite3.connect(":memory:"))
        store = DBAPIStore(lambda: wrapped, paramstyle="format")
        self.addCleanup(store.close)
        self.assertEqual(store.paramstyle, "%s")

        workflow = make_workflow()
        self.assertEqual(store.workflows.save(workflow), 1)
        self.assertEqual(store.workflows.get(workflow.id), workflow)
        store.runs.save(make_run("run-1"))
        event = make_event("evt-1", payload={"nested": {"value": 1}})
        store.outbox.enqueue(event)
        claimed = store.outbox.claim(T0, lease_seconds=30)
        self.assertEqual([item.id for item in claimed], ["evt-1"])
        store.outbox.ack("evt-1", published_at=T0 + timedelta(seconds=1))
        self.assertIsNotNone(store.outbox.get("evt-1").published_at)

        self.assertTrue(any("%s" in sql for sql in wrapped.executed))
        self.assertFalse(any("?" in sql for sql in wrapped.executed))

    def test_errors_redact_driver_and_factory_sensitive_details(self) -> None:
        def failing_factory() -> Any:
            raise RuntimeError("postgres://admin:DB-PASSWORD-LEAK@host/db")

        with self.assertRaises(PersistenceError) as factory_error:
            DBAPIDatabase(failing_factory)
        self.assertNotIn("DB-PASSWORD-LEAK", str(factory_error.exception))
        self.assertNotIn("DB-PASSWORD-LEAK", repr(factory_error.exception))
        self.assertNotIn("DB-PASSWORD-LEAK", str(factory_error.exception.to_dict()))

        store = DBAPIStore(lambda: FailingConnection())
        self.addCleanup(store.close)
        with self.assertRaises(PersistenceError) as operation_error:
            store.workflows.get("missing")
        self.assertNotIn("DB-SECRET-VALUE", str(operation_error.exception))
        self.assertNotIn("DB-SECRET-VALUE", repr(operation_error.exception))
        self.assertNotIn("DB-SECRET-VALUE", str(operation_error.exception.to_dict()))

    def test_transaction_commit_and_rollback_with_default_and_autocommit_sqlite(
        self,
    ) -> None:
        for isolation_level in ("", None):
            with self.subTest(isolation_level=repr(isolation_level)):
                connection = sqlite3.connect(
                    ":memory:",
                    isolation_level=isolation_level,
                )
                store = DBAPIStore(lambda: connection)
                try:
                    with self.assertRaises(RuntimeError):
                        with store.transaction():
                            store.workflows.save(make_workflow("rolled-back"))
                            store.runs.save(make_run("rolled-back-run"))
                            raise RuntimeError("force rollback")
                    self.assertIsNone(store.workflows.get("rolled-back"))
                    self.assertIsNone(store.runs.get("rolled-back-run"))

                    with store.transaction():
                        store.workflows.save(make_workflow("committed"))
                        with store.transaction():
                            store.runs.save(make_run("nested-run"))

                    self.assertEqual(store.workflows.get("committed").id, "committed")
                    self.assertEqual(store.runs.get("nested-run").run_id, "nested-run")
                finally:
                    store.close()

    def test_database_round_trips_state_across_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "flowforge.sqlite3"
            with DBAPIStore(
                lambda: sqlite3.connect(path, timeout=10, isolation_level=None)
            ) as first:
                workflow = make_workflow(description="durable")
                first.workflows.save(workflow)
                first.runs.save(make_run("persisted-run"))
                first.outbox.enqueue(make_event("persisted-event"))

            with DBAPIStore(
                lambda: sqlite3.connect(path, timeout=10, isolation_level=None)
            ) as second:
                self.assertEqual(second.workflows.get_with_version("orders"), (workflow, 1))
                self.assertEqual(second.runs.get("persisted-run").run_id, "persisted-run")
                self.assertEqual(second.outbox.get("persisted-event").id, "persisted-event")

    def test_sqlite_row_factory_and_unicode_json_round_trip(self) -> None:
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        store = DBAPIStore(lambda: connection)
        self.addCleanup(store.close)

        workflow = make_workflow(description="订单同步")
        store.workflows.save(workflow)
        payload = {"名称": "订单", "tags": ["加急", "🚀"], "nested": {"ok": True}}
        store.outbox.enqueue(make_event("evt-unicode", payload=payload))

        self.assertEqual(store.workflows.get("orders"), workflow)
        self.assertEqual(
            store.outbox.get("evt-unicode").to_dict()["payload"],
            payload,
        )
        claimed = store.outbox.claim(T0)
        self.assertEqual([event.id for event in claimed], ["evt-unicode"])


class DBAPIWorkflowRepositoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = DBAPIStore(lambda: sqlite3.connect(":memory:"))
        self.addCleanup(self.store.close)

    def test_workflow_crud_versions_and_defensive_copies(self) -> None:
        repo = self.store.workflows
        workflow = make_workflow()
        self.assertEqual(repo.save(workflow), 1)
        self.assertEqual(repo.get("orders"), workflow)
        self.assertEqual(repo.get_version("orders"), 1)
        self.assertEqual(repo.get_with_version("orders"), (workflow, 1))

        first = repo.get("orders")
        second = repo.get("orders")
        self.assertIsNot(first, second)
        self.assertIsNot(first, workflow)

        updated = make_workflow(description="updated")
        self.assertEqual(repo.save(updated, expected_version=1), 2)
        self.assertEqual(repo.get("orders").description, "updated")
        self.assertEqual(repo.get_version("orders"), 2)
        self.assertTrue(repo.delete("orders", expected_version=2))
        self.assertFalse(repo.delete("orders"))
        self.assertIsNone(repo.get("orders"))
        self.assertIsNone(repo.get_version("orders"))
        self.assertIsNone(repo.get_with_version("orders"))

    def test_workflow_optimistic_concurrency_conflicts(self) -> None:
        repo = self.store.workflows
        repo.save(make_workflow())
        with self.assertRaises(VersionConflictError) as saved:
            repo.save(make_workflow(description="stale"), expected_version=0)
        self.assertEqual(saved.exception.code, "VERSION_CONFLICT")
        self.assertEqual(saved.exception.expected_version, 0)
        self.assertEqual(saved.exception.actual_version, 1)
        self.assertEqual(repo.get("orders").description, "")

        with self.assertRaises(VersionConflictError) as deleted:
            repo.delete("orders", expected_version=99)
        self.assertEqual(deleted.exception.expected_version, 99)
        self.assertEqual(deleted.exception.actual_version, 1)
        self.assertIsNotNone(repo.get("orders"))

    def test_workflow_pagination_count_and_validation(self) -> None:
        repo = self.store.workflows
        for workflow_id in ("charlie", "alpha", "bravo"):
            repo.save(make_workflow(workflow_id))
        self.assertEqual(repo.count(), 3)
        self.assertEqual([wf.id for wf in repo.list(limit=2)], ["alpha", "bravo"])
        self.assertEqual(
            [wf.id for wf in repo.list(limit=2, offset=2)],
            ["charlie"],
        )
        with self.assertRaises(ValidationError):
            repo.list(limit=0)
        with self.assertRaises(ValidationError):
            repo.list(limit=True)
        with self.assertRaises(ValidationError):
            repo.list(offset=-1)
        with self.assertRaises(ValidationError):
            repo.save(make_workflow(), expected_version=-1)
        with self.assertRaises(ValidationError):
            repo.delete("orders", expected_version=True)

    def test_concurrent_workflow_saves_raise_one_version_conflict(self) -> None:
        store = DBAPIStore(
            lambda: sqlite3.connect(":memory:", check_same_thread=False)
        )
        self.addCleanup(store.close)
        store.workflows.save(make_workflow())
        barrier = Barrier(2)
        outcomes: list[tuple[str, Any]] = []
        lock = Lock()

        def worker(description: str) -> None:
            barrier.wait()
            try:
                version = store.workflows.save(
                    make_workflow(description=description),
                    expected_version=1,
                )
                outcome = ("ok", version)
            except VersionConflictError as exc:
                outcome = ("conflict", (exc.expected_version, exc.actual_version))
            except BaseException as exc:
                outcome = ("error", exc)
            with lock:
                outcomes.append(outcome)

        threads = [Thread(target=worker, args=(f"worker-{i}",)) for i in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(
            sorted(outcomes, key=lambda item: item[0]),
            [("conflict", (1, 2)), ("ok", 2)],
        )
        self.assertEqual(store.workflows.get_version("orders"), 2)

    def test_independent_file_connections_share_optimistic_locking(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "concurrent.sqlite3"
            setup = DBAPIStore(
                lambda: sqlite3.connect(path, timeout=10, isolation_level=None)
            )
            setup.workflows.save(make_workflow())
            setup.close()

            barrier = Barrier(2)
            outcomes: list[tuple[str, int, int]] = []
            lock = Lock()

            def worker() -> None:
                store = DBAPIStore(
                    lambda: sqlite3.connect(
                        path,
                        timeout=10,
                        isolation_level=None,
                    )
                )
                try:
                    barrier.wait()
                    try:
                        version = store.workflows.save(
                            make_workflow(description="race"),
                            expected_version=1,
                        )
                        outcome = ("ok", version, version)
                    except VersionConflictError as exc:
                        outcome = (
                            "conflict",
                            exc.expected_version,
                            exc.actual_version,
                        )
                    with lock:
                        outcomes.append(outcome)
                finally:
                    store.close()

            threads = [Thread(target=worker) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

            self.assertEqual(
                sorted(outcomes),
                [("conflict", 1, 2), ("ok", 2, 2)],
            )


class DBAPIRunRepositoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = DBAPIStore(lambda: sqlite3.connect(":memory:"))
        self.addCleanup(self.store.close)

    def test_run_crud_round_trip_isolation_and_conflict(self) -> None:
        repo = self.store.runs
        run = make_run("run-1", inputs={"nested": {"value": 1}})
        self.assertEqual(repo.save(run), 1)
        self.assertEqual(repo.get_with_version("run-1"), (run, 1))

        run.status = RunStatus.FAILED
        run.inputs["nested"]["value"] = 999
        stored = repo.get("run-1")
        self.assertEqual(stored.status, RunStatus.SUCCEEDED)
        self.assertEqual(stored.inputs["nested"]["value"], 1)

        stored.inputs["nested"]["value"] = 123
        self.assertEqual(repo.get("run-1").inputs["nested"]["value"], 1)

        with self.assertRaises(VersionConflictError) as conflict:
            repo.save(make_run("run-1", status=RunStatus.FAILED), expected_version=0)
        self.assertEqual(conflict.exception.actual_version, 1)
        self.assertEqual(repo.get("run-1").status, RunStatus.SUCCEEDED)

        self.assertEqual(
            repo.save(make_run("run-1", status=RunStatus.RUNNING), expected_version=1),
            2,
        )
        self.assertTrue(repo.delete("run-1", expected_version=2))
        self.assertFalse(repo.delete("run-1"))

    def test_run_filters_ordering_pagination_and_count(self) -> None:
        repo = self.store.runs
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
                finished_at=T0 + timedelta(minutes=4),
            )
        )
        repo.save(make_run("r4", status=RunStatus.PENDING, started_at=None))

        self.assertEqual(
            [run.run_id for run in repo.list(status="succeeded")],
            ["r3", "r1"],
        )
        self.assertEqual(
            [run.run_id for run in repo.list(status=RunStatus.FAILED)],
            ["r2"],
        )
        self.assertEqual(
            [
                run.run_id
                for run in repo.list(
                    workflow_id="orders",
                    started_after=T0 + timedelta(seconds=30),
                    started_before=T0 + timedelta(minutes=5),
                    finished_after=T0 + timedelta(minutes=1, seconds=59),
                    finished_before=T0 + timedelta(minutes=2),
                )
            ],
            ["r2"],
        )
        self.assertEqual(
            [run.run_id for run in repo.list()],
            ["r3", "r2", "r1", "r4"],
        )
        self.assertEqual([run.run_id for run in repo.list(limit=1, offset=1)], ["r2"])
        self.assertEqual(repo.count(status=RunStatus.SUCCEEDED), 2)
        self.assertEqual(repo.count(workflow_id="orders"), 3)

        with self.assertRaises(ValidationError):
            repo.list(status="unknown")
        with self.assertRaises(ValidationError):
            repo.list(started_after="not-a-datetime")  # type: ignore[arg-type]
        with self.assertRaises(ValidationError):
            repo.count(finished_before=object())  # type: ignore[arg-type]

    def test_save_run_with_events_commits_atomically(self) -> None:
        run = make_run("atomic-run")
        version = self.store.save_run_with_events(
            run,
            [make_event("event-a"), make_event("event-b")],
        )
        self.assertEqual(version, 1)
        self.assertEqual(self.store.runs.get("atomic-run"), run)
        self.assertIsNotNone(self.store.outbox.get("event-a"))
        self.assertIsNotNone(self.store.outbox.get("event-b"))
        self.assertEqual(self.store.outbox.count(), 2)

    def test_save_run_with_events_rolls_back_on_duplicate_or_invalid_event(self) -> None:
        self.store.outbox.enqueue(make_event("duplicate"))
        with self.assertRaises(DuplicateRecordError):
            self.store.save_run_with_events(
                make_run("atomic-run"),
                [make_event("new-event"), make_event("duplicate")],
            )
        self.assertIsNone(self.store.runs.get("atomic-run"))
        self.assertIsNone(self.store.outbox.get("new-event"))
        self.assertIsNotNone(self.store.outbox.get("duplicate"))
        self.assertEqual(self.store.outbox.count(), 1)

        with self.assertRaises(ValidationError):
            self.store.save_run_with_events(
                make_run("invalid-events-run"),
                ["not-an-event"],  # type: ignore[list-item]
            )
        self.assertIsNone(self.store.runs.get("invalid-events-run"))
        self.assertEqual(self.store.runs.save(make_run("after-rollback")), 1)


class DBAPIOutboxTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = DBAPIStore(lambda: sqlite3.connect(":memory:"))
        self.addCleanup(self.store.close)

    def test_outbox_enqueue_variants_duplicate_and_ordering(self) -> None:
        outbox = self.store.outbox
        outbox.enqueue(make_event("evt-1", created_at=T0))
        outbox.enqueue(
            "run",
            "run.started",
            {"n": 1},
            event_id="evt-2",
            created_at=T0 + timedelta(seconds=1),
        )
        outbox.enqueue(
            aggregate="run",
            event_type="run.finished",
            payload={"n": 2},
            event_id="evt-3",
            created_at=T0 + timedelta(seconds=2),
        )
        self.assertEqual(outbox.get("evt-1"), make_event("evt-1", created_at=T0))
        self.assertIsNone(outbox.get("missing"))
        self.assertEqual(
            [event.id for event in outbox.list()],
            ["evt-1", "evt-2", "evt-3"],
        )
        self.assertEqual(outbox.count(), 3)

        with self.assertRaises(DuplicateRecordError):
            outbox.enqueue(make_event("evt-1"))
        with self.assertRaises(ValidationError):
            outbox.enqueue(make_event("evt-extra"), event_type="run.started")
        with self.assertRaises(ValidationError):
            outbox.enqueue("run")

    def test_outbox_claim_lease_ack_and_missing_errors(self) -> None:
        outbox = self.store.outbox
        outbox.enqueue(make_event("evt-1", created_at=T0))
        outbox.enqueue(
            OutboxEvent(
                id="evt-2",
                aggregate="run",
                event_type="run.completed",
                payload={"run_id": "run-2"},
                created_at=T0 + timedelta(seconds=1),
                next_attempt_at=T0 + timedelta(days=10),
            )
        )

        claimed = outbox.claim(T0, limit=1, lease_seconds=10)
        self.assertEqual([event.id for event in claimed], ["evt-1"])
        self.assertEqual(claimed[0].attempts, 1)
        self.assertEqual(claimed[0].next_attempt_at, T0 + timedelta(seconds=10))
        self.assertEqual(outbox.claim(T0 + timedelta(seconds=9)), [])

        reclaimed = outbox.claim(T0 + timedelta(seconds=10), lease_seconds=10)
        self.assertEqual([event.id for event in reclaimed], ["evt-1"])
        self.assertEqual(reclaimed[0].attempts, 2)

        published = outbox.mark_published(
            "evt-1",
            published_at=T0 + timedelta(seconds=12),
        )
        self.assertEqual(published.published_at, T0 + timedelta(seconds=12))
        self.assertIsNone(published.next_attempt_at)
        self.assertEqual(
            [event.id for event in outbox.list(published=True)],
            ["evt-1"],
        )
        self.assertEqual(
            [event.id for event in outbox.list(published=False)],
            ["evt-2"],
        )
        self.assertEqual(outbox.claim(T0 + timedelta(days=1), limit=10), [])

        acknowledged = outbox.ack(
            "evt-2",
            published_at=T0 + timedelta(seconds=20),
        )
        self.assertEqual(acknowledged.published_at, T0 + timedelta(seconds=20))
        self.assertEqual(outbox.claim(T0 + timedelta(days=1)), [])

        with self.assertRaises(RecordNotFoundError):
            outbox.mark_published("missing")
        with self.assertRaises(RecordNotFoundError):
            outbox.mark_failed("missing")
        with self.assertRaises(PersistenceError):
            outbox.mark_failed("evt-1", now=T0 + timedelta(days=2))

    def test_outbox_failure_backoff_grows_and_caps(self) -> None:
        outbox = self.store.outbox
        outbox.enqueue(make_event("evt-1", created_at=T0))
        outbox.claim(T0, lease_seconds=1)
        first = outbox.mark_failed("evt-1", now=T0, base_delay=10, max_delay=15)
        self.assertEqual(first.next_attempt_at, T0 + timedelta(seconds=10))
        self.assertEqual(outbox.claim(T0 + timedelta(seconds=9)), [])

        second_claim = outbox.claim(T0 + timedelta(seconds=10), lease_seconds=1)
        self.assertEqual([event.attempts for event in second_claim], [2])
        second = outbox.mark_failed(
            "evt-1",
            now=T0 + timedelta(seconds=10),
            base_delay=10,
            max_delay=15,
        )
        self.assertEqual(second.next_attempt_at, T0 + timedelta(seconds=25))
        self.assertEqual(outbox.claim(T0 + timedelta(seconds=24)), [])
        third_claim = outbox.claim(T0 + timedelta(seconds=25), lease_seconds=1)
        self.assertEqual([event.attempts for event in third_claim], [3])

        with self.assertRaises(ValidationError):
            outbox.mark_failed("evt-1", base_delay=-1)
        with self.assertRaises(ValidationError):
            outbox.mark_failed("evt-1", max_delay=float("nan"))

    def test_outbox_payload_is_frozen_and_isolated_from_caller_mutation(self) -> None:
        source: dict[str, Any] = {"nested": {"value": 1}}
        outbox = self.store.outbox
        outbox.enqueue(make_event("evt-1", payload=source))
        source["nested"]["value"] = 2
        stored = outbox.get("evt-1")
        self.assertEqual(stored.payload["nested"]["value"], 1)
        with self.assertRaises(TypeError):
            stored.payload["nested"]["value"] = 3  # type: ignore[index]

    def test_claim_rejects_invalid_arguments_without_side_effects(self) -> None:
        outbox = self.store.outbox
        outbox.enqueue(make_event("evt-1"))
        invalid_calls = (
            {"limit": 0},
            {"limit": True},
            {"lease_seconds": -1.0},
            {"lease_seconds": float("nan")},
            {"lease_seconds": float("inf")},
        )
        for kwargs in invalid_calls:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValidationError):
                    outbox.claim(T0, **kwargs)  # type: ignore[arg-type]
        with self.assertRaises(ValidationError):
            outbox.claim("not-a-datetime")  # type: ignore[arg-type]
        self.assertEqual(outbox.get("evt-1").attempts, 0)
        self.assertEqual(len(outbox.claim(T0)), 1)

    def test_concurrent_in_memory_claims_never_deliver_same_event_twice(self) -> None:
        store = DBAPIStore(
            lambda: sqlite3.connect(":memory:", check_same_thread=False)
        )
        self.addCleanup(store.close)
        for index in range(20):
            store.outbox.enqueue(
                make_event(
                    f"evt-{index:02d}",
                    created_at=T0 + timedelta(seconds=index),
                )
            )

        barrier = Barrier(4)

        def claim_batch(_: int) -> list[OutboxEvent]:
            barrier.wait()
            return store.outbox.claim(T0, limit=5, lease_seconds=60)

        with ThreadPoolExecutor(max_workers=4) as pool:
            batches = list(pool.map(claim_batch, range(4)))
        claimed = [event for batch in batches for event in batch]
        ids = [event.id for event in claimed]

        self.assertEqual(len(ids), 20)
        self.assertEqual(len(set(ids)), 20)
        self.assertTrue(all(event.attempts == 1 for event in claimed))
        self.assertTrue(
            all(
                event.next_attempt_at == T0 + timedelta(seconds=60)
                for event in claimed
            )
        )
        self.assertEqual(
            store.outbox.claim(T0 + timedelta(seconds=59), limit=100),
            [],
        )

    def test_independent_file_connections_claim_disjoint_batches(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "outbox.sqlite3"
            setup = DBAPIStore(
                lambda: sqlite3.connect(path, timeout=10, isolation_level=None)
            )
            for index in range(12):
                setup.outbox.enqueue(
                    make_event(
                        f"evt-{index:02d}",
                        created_at=T0 + timedelta(seconds=index),
                    )
                )
            setup.close()

            barrier = Barrier(4)
            lock = Lock()
            batches: list[list[OutboxEvent]] = []

            def claim_batch() -> None:
                store = DBAPIStore(
                    lambda: sqlite3.connect(
                        path,
                        timeout=10,
                        isolation_level=None,
                    )
                )
                try:
                    barrier.wait()
                    batch = store.outbox.claim(T0, limit=5, lease_seconds=60)
                    with lock:
                        batches.append(batch)
                finally:
                    store.close()

            threads = [Thread(target=claim_batch) for _ in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

            claimed = [event for batch in batches for event in batch]
            ids = [event.id for event in claimed]
            self.assertEqual(len(ids), 12)
            self.assertEqual(len(set(ids)), 12)
            self.assertTrue(all(event.attempts == 1 for event in claimed))


if __name__ == "__main__":
    unittest.main()
