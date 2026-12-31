"""Fake DB-API tests for the PostgreSQL production adapter."""
from __future__ import annotations
import json
import unittest
from datetime import datetime, timezone
from flowforge.adapters import (AdapterConflictError, AdapterConnectionError, AdapterError, AdapterMigrationError, AdapterNotFoundError, AdapterQueryError, MIGRATIONS, PostgresConfig, PostgresConnectionPool, PostgresHealthChecker, PostgresOutboxRepository, PostgresRunRepository, PostgresWorkflowRepository, QueryTimer, ReadWriteRouter, build_append_outbox, build_claim_pending, build_fetch_unpublished, build_get_run, build_get_workflow, build_insert_run, build_list_runs_by_workflow, build_list_workflows, build_mark_published, build_soft_delete_workflow, build_update_run_status, build_upsert_workflow, fingerprint_sql, migrate, migration_plan)
from flowforge.domain import NodeDefinition, RunStatus, WorkflowDefinition
from flowforge.engine import NodeRun, WorkflowRun
from flowforge.persistence import OutboxEvent
UTC = timezone.utc
T0 = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
class FakeCursor:
    def __init__(self, connection):
        self.connection=connection; self.rowcount=1; self.rows=[]; self.index=0
    def execute(self,sql,params=None):
        self.connection.executed.append((sql,tuple(params) if params is not None else None))
        self.connection.statements.append(sql.strip().split()[0].upper())
        b=self.connection.behavior
        if callable(b):
            b=b(sql,params)
        if isinstance(b,BaseException):
            raise b
        if isinstance(b,dict):
            self.rows=b.get("rows",[])
            self.rowcount=b.get("rowcount",len(self.rows))
        elif isinstance(b,(list,tuple)):
            self.rows=list(b)
            self.rowcount=len(self.rows)
        return self
    def fetchone(self):
        seen=getattr(self,"seen",0)
        if seen>=len(self.rows):
            return None
        self.seen=seen+1
        return self.rows[seen]
    def fetchall(self):
        seen=getattr(self,"seen",0)
        self.seen=len(self.rows)
        return list(self.rows[seen:])
    def close(self):
        self.connection.closed_cursors+=1
class FakeConnection:
    def __init__(self,behavior=None,*,healthy=True):
        self.behavior=behavior; self.healthy=healthy
        self.executed=[]; self.statements=[]
        self.commits=0; self.rollbacks=0; self.closed_cursors=0; self.closed=False
    def cursor(self): return FakeCursor(self)
    def commit(self): self.commits+=1
    def rollback(self): self.rollbacks+=1
    def close(self): self.closed=True
    def last_sql(self): return self.executed[-1][0]
    def last_params(self): return self.executed[-1][1]
class PgError(Exception):
    def __init__(self,code): super().__init__("driver failure"); self.sqlstate=code
def workflow(workflow_id="orders"):
    return WorkflowDefinition(id=workflow_id,name="Orders",nodes=(NodeDefinition(id="start",type="trigger"),))
def run_record(run_id="run-1",status=RunStatus.PENDING):
    return WorkflowRun(run_id=run_id,workflow_id="orders",workflow_version="1",status=status,started_at=T0,node_runs={"start":NodeRun(node_id="start",node_type="trigger",idempotency_key=f"orders:{run_id}:start",status=status)})
def event_record(event_id="evt-1"):
    return OutboxEvent(id=event_id,aggregate="run",event_type="run.completed",payload={"run_id":"run-1"},created_at=T0)
def workflow_row(record=None,*,version=1):
    record=workflow() if record is None else record
    return (record.id,json.dumps(record.to_dict()),version,T0,T0,None)
def run_row(record=None,*,version=2,status="succeeded"):
    record=run_record() if record is None else record
    return (record.run_id,record.workflow_id,status,T0,None,json.dumps(record.to_dict()),version,T0,T0,None)
def event_row(event=None):
    event=event_record() if event is None else event
    return (event.id,event.aggregate,event.event_type,json.dumps(dict(event.payload)),event.created_at.isoformat(),None,event.attempts,None)
class ConfigAndErrorTests(unittest.TestCase):
    def test_defaults_and_properties(self):
        config = PostgresConfig()
        self.assertEqual(config.host, "localhost")
        self.assertEqual(config.port, 5432)
        self.assertEqual(config.pool_size, 10)
        self.assertEqual(config.pool_timeout, 5.0)
        self.assertEqual(config.statement_timeout_ms, 30000)
        self.assertFalse(config.has_password)
    def test_redacted_dsn_never_contains_real_password(self):
        config = PostgresConfig(host="db", dbname="ff", user="app", password="s3cr@t/value")
        self.assertNotIn("s3cr", config.dsn())
        self.assertNotIn("s3cr", repr(config))
        self.assertIn(":***@", config.dsn())
        self.assertIn("app", config.dsn())
    def test_connection_dsn_contains_real_password(self):
        config = PostgresConfig(password="p@ss/word")
        self.assertIn("p%40ss%2Fword", config.connection_dsn())
        self.assertNotEqual(config.dsn(), config.connection_dsn())
    def test_repr_never_leaks_password(self):
        rendered = repr(PostgresConfig(password="topsecret"))
        self.assertIn("password='***'", rendered)
        self.assertNotIn("topsecret", rendered)
    def test_from_env_loads_all_fields(self):
        env = {
            "FLOWFORGE_PG_HOST": "h",
            "FLOWFORGE_PG_PORT": "15432",
            "FLOWFORGE_PG_DBNAME": "d",
            "FLOWFORGE_PG_USER": "u",
            "FLOWFORGE_PG_PASSWORD": "p",
            "FLOWFORGE_PG_SSLMODE": "verify-full",
            "FLOWFORGE_PG_POOL_SIZE": "4",
            "FLOWFORGE_PG_POOL_TIMEOUT": "1.5",
            "FLOWFORGE_PG_STATEMENT_TIMEOUT_MS": "9000",
        }
        config = PostgresConfig.from_env(env)
        self.assertEqual((config.host, config.port, config.dbname), ("h", 15432, "d"))
        self.assertEqual((config.user, config.password, config.sslmode), ("u", "p", "verify-full"))
        self.assertEqual((config.pool_size, config.pool_timeout), (4, 1.5))
        self.assertEqual(config.statement_timeout_ms, 9000)
    def test_from_env_uses_defaults_for_missing_values(self):
        self.assertEqual(PostgresConfig.from_env({}), PostgresConfig())
    def test_from_env_accepts_lowercase_and_upper_prefix(self):
        self.assertEqual(PostgresConfig.from_env({"FLOWFORGE_PG_host": "low"}).host, "low")
        self.assertEqual(PostgresConfig.from_env({"flowforge_pg_HOST": "up"}).host, "up")
    def test_from_env_invalid_port(self):
        with self.assertRaises(Exception):
            PostgresConfig.from_env({"FLOWFORGE_PG_PORT": "abc"})
class PoolTests(unittest.TestCase):
    def test_bad_connection_on_acquire_is_discarded_and_rebuilt(self):
        connections = [FakeConnection(healthy=False), FakeConnection(healthy=True)]
        calls = []
        def factory():
            created = connections.pop(0)
            calls.append(created)
            return created
        pool = PostgresConnectionPool(factory, max_size=1, health_check=lambda c: c.healthy)
        with pool.acquire() as conn:
            self.assertIs(conn, calls[-1])
            self.assertTrue(conn.healthy)
        stats = pool.stats()
        self.assertEqual(stats.created, 2)
        self.assertGreaterEqual(stats.discarded, 1)
    def test_health_check_failure_on_reused_connection_repairs_pool(self):
        created = []
        def factory():
            new_conn = FakeConnection()
            created.append(new_conn)
            return new_conn
        pool = PostgresConnectionPool(
            factory,
            max_size=1,
            health_check=lambda c: c.healthy,
        )
        with pool.acquire():
            pass
        first = created[0]
        first.healthy = False
        with pool.acquire() as second:
            self.assertIsNot(second, first)
            self.assertIs(second, created[-1])
        self.assertGreaterEqual(pool.stats().discarded, 1)
        self.assertTrue(first.closed)
    def test_pool_full_times_out_with_fake_clock(self):
        now = [0.0]
        pool = PostgresConnectionPool(
            FakeConnection,
            max_size=1,
            acquire_timeout=2.0,
            clock=lambda: now[0],
        )
        with pool.acquire():
            now[0] = 2.1
            with self.assertRaises(AdapterConnectionError):
                with pool.acquire():
                    pass
        self.assertEqual(pool.stats().discarded, 0)
    def test_timeout_override_is_honored(self):
        now = [0.0]
        pool = PostgresConnectionPool(FakeConnection, max_size=1, clock=lambda: now[0])
        with pool.acquire():
            now[0] = 50
            with self.assertRaises(AdapterConnectionError):
                with pool.acquire(timeout=0):
                    pass
    def test_exception_in_body_rolls_back_and_returns_connection(self):
        conn = FakeConnection()
        pool = PostgresConnectionPool(lambda: conn, max_size=1)
        with self.assertRaises(RuntimeError):
            with pool.acquire():
                raise RuntimeError("boom")
        self.assertEqual(conn.rollbacks, 1)
        self.assertEqual(pool.stats().checked_out, 0)
    def test_adapter_error_rollback_keeps_healthy_connection(self):
        conn = FakeConnection()
        pool = PostgresConnectionPool(lambda: conn, max_size=1)
        with self.assertRaises(AdapterQueryError):
            with pool.acquire():
                raise AdapterQueryError("query failed")
        self.assertEqual(pool.stats().created, 1)
        self.assertEqual(pool.stats().discarded, 0)
        with pool.acquire() as reused:
            self.assertIs(reused, conn)
    def test_discard_marks_connection_for_close(self):
        conn = FakeConnection()
        pool = PostgresConnectionPool(lambda: conn, max_size=1)
        with pool.acquire() as checked:
            pool.discard(checked)
        self.assertTrue(conn.closed)
        self.assertEqual(pool.stats().discarded, 1)
    def test_close_closes_idle_and_rejects_acquire(self):
        conn = FakeConnection()
        pool = PostgresConnectionPool(lambda: conn, max_size=1)
        with pool.acquire():
            pass
        pool.close()
        self.assertTrue(conn.closed)
        self.assertTrue(pool.closed)
        with self.assertRaises(AdapterConnectionError):
            with pool.acquire():
                pass
    def test_snapshot_contains_all_pool_metrics(self):
        pool = PostgresConnectionPool(FakeConnection, max_size=3)
        snapshot = pool.snapshot()
        for key in ("checked_out", "created", "discarded", "idle", "max_size", "waiting", "closed"):
            self.assertIn(key, snapshot)
        self.assertEqual(snapshot["max_size"], 3)
    def test_context_manager_closes_pool(self):
        conn = FakeConnection()
        with PostgresConnectionPool(lambda: conn, max_size=1) as pool:
            with pool.acquire():
                pass
        self.assertTrue(pool.closed)
        self.assertTrue(conn.closed)
    def test_invalid_constructor_arguments(self):
        for kwargs in ({"max_size": 0}, {"acquire_timeout": -1}, {"max_size": True}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                PostgresConnectionPool(FakeConnection, **kwargs)
        with self.assertRaises(TypeError):
            PostgresConnectionPool("not-callable")
class MigrationTests(unittest.TestCase):
    def test_versions_are_strictly_increasing(self):
        versions = [item.version for item in MIGRATIONS]
        self.assertEqual(versions, sorted(set(versions)))
    def test_migration_plan_empty_when_all_applied(self):
        self.assertEqual(migration_plan(item.version for item in MIGRATIONS), [])
    def test_migration_plan_returns_pending_in_order(self):
        self.assertEqual([m.version for m in migration_plan([])], [m.version for m in MIGRATIONS])
    def test_migrate_creates_tracking_table_and_applies_pending(self):
        conn = FakeConnection(lambda sql, params: {"rows": []} if sql.strip().startswith("SELECT version FROM schema_migrations") else None)
        applied = migrate(conn)
        self.assertEqual(applied, [item.version for item in MIGRATIONS])
        self.assertTrue(any("CREATE TABLE IF NOT EXISTS schema_migrations" in sql for sql, _ in conn.executed))
        self.assertEqual(conn.commits, 1)
        self.assertTrue(any("INSERT INTO schema_migrations" in sql for sql, _ in conn.executed))
    def test_migrate_is_idempotent_when_already_applied(self):
        conn = FakeConnection(lambda sql, params: {"rows": [(item.version,) for item in MIGRATIONS]} if sql.strip().startswith("SELECT version FROM schema_migrations") else None)
        before = len(conn.executed)
        applied = migrate(conn)
        self.assertEqual(applied, [])
        new_sql = [sql for sql, _ in conn.executed[before:]]
        self.assertTrue(any("CREATE TABLE IF NOT EXISTS schema_migrations" in sql for sql in new_sql))
        self.assertFalse(any("CREATE TABLE IF NOT EXISTS workflows" in sql for sql in new_sql))
        self.assertFalse(any("INSERT INTO schema_migrations" in sql for sql in new_sql))
    def test_migrate_failure_rolls_back(self):
        def behavior(sql, params):
            if "CREATE TABLE IF NOT EXISTS workflows" in sql:
                return RuntimeError("bad ddl")
            return None
        conn = FakeConnection(behavior=behavior)
        with self.assertRaises(AdapterMigrationError):
            migrate(conn)
        self.assertGreaterEqual(conn.rollbacks, 1)
    def test_upsert_sql_uses_insert_on_conflict_returning(self):
        sql, params = build_upsert_workflow(workflow(), updated_at=T0)
        self.assertIn("INSERT INTO workflows", sql)
        self.assertIn("ON CONFLICT (workflow_id) DO UPDATE", sql)
        self.assertIn("RETURNING version", sql)
        self.assertEqual(params[0], "orders")
        self.assertEqual(params[2], T0.isoformat())
    def test_upsert_serializes_definition_as_json(self):
        sql, params = build_upsert_workflow(workflow())
        self.assertIn("%s::jsonb", sql)
        self.assertEqual(json.loads(params[1])["id"], "orders")
    def test_upsert_with_expected_version_adds_predicate(self):
        sql, params = build_upsert_workflow(workflow(), expected_version=3)
        self.assertIn("WHERE workflows.version = %s", sql)
        self.assertEqual(params[-1], 3)
    def test_upsert_rejects_invalid_expected_version(self):
        for value in (-1, True, "1"):
            with self.subTest(value=value), self.assertRaises(Exception):
                build_upsert_workflow(workflow(), expected_version=value)
    def test_get_workflow_filters_soft_deleted(self):
        sql, params = build_get_workflow("orders")
        self.assertIn("WHERE workflow_id = %s AND deleted_at IS NULL", sql)
        self.assertEqual(params, ("orders",))
    def test_list_workflow_keyset_without_cursor(self):
        sql, params = build_list_workflows(limit=25)
        self.assertNotIn("workflow_id > %s", sql)
        self.assertEqual(params, (25,))
        self.assertIn("ORDER BY workflow_id ASC LIMIT %s", sql)
    def test_list_workflow_keyset_with_cursor(self):
        sql, params = build_list_workflows(limit=10, after="orders-2")
        self.assertIn("workflow_id > %s", sql)
        self.assertEqual(params, ("orders-2", 10))
    def test_soft_delete_sets_timestamp_and_bumps_version(self):
        sql, params = build_soft_delete_workflow("orders", deleted_at=T0)
        self.assertIn("SET deleted_at = %s", sql)
        self.assertIn("version = version + 1", sql)
        self.assertIn("deleted_at IS NULL", sql)
        self.assertIn("RETURNING version", sql)
        self.assertEqual(params[:3], (T0.isoformat(), T0.isoformat(), "orders"))
    def test_soft_delete_with_expected_version(self):
        sql, params = build_soft_delete_workflow("orders", expected_version=4)
        self.assertIn("AND version = %s", sql)
        self.assertEqual(params[-1], 4)
    def test_workflow_repository_upsert_returns_version(self):
        conn = FakeConnection({ "rows": [(1,)] })
        repo = PostgresWorkflowRepository(conn)
        self.assertEqual(repo.save(workflow(), expected_version=0), 1)
        self.assertEqual(conn.commits, 1)
        self.assertIn("RETURNING version", conn.last_sql())
    def test_workflow_repository_save_conflict_on_missing_return(self):
        conn = FakeConnection()
        conn.behavior = lambda sql, params: (
            {"rows": []} if sql.lstrip().startswith(("INSERT", "UPDATE")) else (
                {"rows": [(1,)]} if sql.lstrip().startswith("SELECT version") else None
            )
        )
        repo = PostgresWorkflowRepository(conn)
        with self.assertRaises(AdapterConflictError) as raised:
            repo.save(workflow())
        self.assertEqual(raised.exception.details["actual_version"], 1)
        self.assertGreaterEqual(conn.rollbacks, 1)
    def test_workflow_repository_get_returns_definition(self):
        record = workflow("billing")
        conn = FakeConnection({"rows": [workflow_row(record, version=5)]})
        repo = PostgresWorkflowRepository(conn)
        loaded = repo.get("billing")
        self.assertEqual(loaded, record)
        self.assertIsNone(PostgresWorkflowRepository(FakeConnection({"rows": []})).get("missing"))
    def test_workflow_repository_delete_soft_deletes(self):
        conn = FakeConnection(lambda sql, params: {"rows": [(3,)]} if "SELECT version FROM workflows WHERE workflow_id" in sql else ({"rows": [(4,)]} if "SET deleted_at" in sql else None))
        repo = PostgresWorkflowRepository(conn)
        self.assertTrue(repo.delete("orders", expected_version=3))
        self.assertEqual(conn.commits, 1)
        self.assertTrue(any("SET deleted_at" in sql for sql, _ in conn.executed))
    def test_workflow_repository_delete_version_conflict(self):
        conn = FakeConnection({"rows": [(5,)]})
        repo = PostgresWorkflowRepository(conn)
        with self.assertRaises(AdapterConflictError):
            repo.delete("orders", expected_version=4)
    def test_workflow_repository_delete_race_conflict(self):
        conn = FakeConnection(lambda sql, params: {"rows": [(3,)]} if "SELECT version FROM workflows WHERE workflow_id" in sql else ({"rows": []} if "SET deleted_at" in sql else None))
        repo = PostgresWorkflowRepository(conn)
        with self.assertRaises(AdapterConflictError):
            repo.delete("orders")
    def test_workflow_repository_maps_constraint_violation(self):
        conn = FakeConnection()
        conn.behavior = lambda sql, params: PgError("23505")
        with self.assertRaises(AdapterConflictError):
            PostgresWorkflowRepository(conn).save(workflow())
    def test_workflow_repository_maps_query_failure(self):
        conn = FakeConnection(lambda sql, params: RuntimeError("network"))
        with self.assertRaises(AdapterQueryError):
            PostgresWorkflowRepository(conn).get("x")
class RunSqlTests(unittest.TestCase):
    def test_insert_run_sql_and_parameters(self):
        record = run_record()
        sql, params = build_insert_run(record, created_at=T0)
        self.assertIn("INSERT INTO runs", sql)
        self.assertIn("RETURNING version", sql)
        self.assertEqual(sql.count("%s"), len(params))
        self.assertEqual(params[0], "run-1")
        self.assertEqual(params[1], "orders")
        self.assertEqual(params[2], "pending")
        self.assertEqual(json.loads(params[5])["run_id"], "run-1")
        self.assertEqual(params[6], T0.isoformat())
    def test_insert_run_optional_timestamps_are_nullable(self):
        record = run_record()
        record.started_at = None
        record.finished_at = None
        _, params = build_insert_run(record)
        self.assertIsNone(params[3])
        self.assertIsNone(params[4])
    def test_update_run_status_sql_updates_jsonb_and_version(self):
        sql, params = build_update_run_status("run-1", RunStatus.SUCCEEDED, expected_version=2, updated_at=T0)
        self.assertIn("jsonb_set(run_json, '{status}'", sql)
        self.assertIn("version = version + 1", sql)
        self.assertIn("WHERE run_id = %s AND version = %s AND deleted_at IS NULL", sql)
        self.assertEqual(params, ("succeeded", "succeeded", T0.isoformat(), "run-1", 2))
    def test_get_run_sql_filters_deleted(self):
        sql, params = build_get_run("run-1")
        self.assertIn("WHERE run_id = %s AND deleted_at IS NULL", sql)
        self.assertEqual(params, ("run-1",))
    def test_list_runs_keyset_and_filters(self):
        sql, params = build_list_runs_by_workflow("orders", limit=20, after="run-2", status=RunStatus.FAILED)
        self.assertIn("workflow_id = %s", sql)
        self.assertIn("AND status = %s", sql)
        self.assertIn("AND run_id > %s", sql)
        self.assertIn("ORDER BY run_id ASC LIMIT %s", sql)
        self.assertEqual(params, ("orders", "failed", "run-2", 20))
    def test_list_runs_without_optional_filters(self):
        sql, params = build_list_runs_by_workflow("orders", limit=5)
        self.assertNotIn("AND status", sql)
        self.assertNotIn("AND run_id >", sql)
        self.assertEqual(params, ("orders", 5))
    def test_claim_pending_uses_skip_locked_semantics(self):
        sql, params = build_claim_pending(limit=5, now=T0)
        self.assertIn("FOR UPDATE SKIP LOCKED", sql)
        self.assertIn("status = 'pending'", sql)
        self.assertIn("UPDATE runs AS r", sql)
        self.assertIn("SET status = 'running'", sql)
        self.assertIn("version = r.version + 1", sql)
        self.assertEqual(params, (5, T0.isoformat(), T0.isoformat()))
    def test_claim_pending_validates_limit(self):
        with self.assertRaises(Exception):
            build_claim_pending(limit=0)
    def test_run_repository_create_returns_version(self):
        conn = FakeConnection({"rows": [(1,)]})
        self.assertEqual(PostgresRunRepository(conn).create(run_record()), 1)
        self.assertEqual(conn.commits, 1)
    def test_run_repository_get_with_version(self):
        record = run_record()
        conn = FakeConnection({"rows": [run_row(record, version=4)]})
        loaded, version = PostgresRunRepository(conn).get_with_version("run-1")
        self.assertEqual(loaded.run_id, "run-1")
        self.assertEqual(version, 4)
    def test_run_repository_update_status_success(self):
        conn = FakeConnection({"rows": [(3,)]})
        repo = PostgresRunRepository(conn)
        self.assertEqual(repo.update_status("run-1", "succeeded", expected_version=2), 3)
        self.assertEqual(conn.commits, 1)
        self.assertTrue(any("RETURNING version" in sql for sql, _ in conn.executed))
    def test_run_repository_update_status_conflict(self):
        conn = FakeConnection(lambda sql, params: {"rows": []} if sql.strip().startswith("UPDATE") else {"rows": [(5,)]})
        repo = PostgresRunRepository(conn)
        with self.assertRaises(AdapterConflictError) as raised:
            repo.update_status("run-1", "failed", expected_version=2)
        self.assertEqual(raised.exception.details["actual_version"], 5)
        self.assertEqual(raised.exception.details["expected_version"], 2)
        self.assertGreaterEqual(conn.rollbacks, 1)
    def test_run_repository_update_status_missing_raises_not_found(self):
        conn = FakeConnection({"rows": []})
        repo = PostgresRunRepository(conn)
        with self.assertRaises(AdapterNotFoundError):
            repo.update_status("missing", "failed", expected_version=1)
    def test_run_repository_list_by_workflow(self):
        conn = FakeConnection({"rows": [run_row(version=2)]})
        repo = PostgresRunRepository(conn)
        loaded = repo.list_by_workflow("orders", limit=10, after="run-0", status="succeeded")
        self.assertEqual(loaded[0].run_id, "run-1")
        self.assertEqual(conn.last_params(), ("orders", "succeeded", "run-0", 10))
    def test_run_repository_claim_pending_parses_returned_rows(self):
        record = run_record(status=RunStatus.RUNNING)
        row = ("run-1", "orders", "running", json.dumps(record.to_dict()), 2)
        conn = FakeConnection({"rows": [row]})
        claimed = PostgresRunRepository(conn).claim_pending(limit=1)
        self.assertEqual(len(claimed), 1)
        self.assertEqual(claimed[0].status, RunStatus.RUNNING)
        self.assertIn("FOR UPDATE SKIP LOCKED", conn.last_sql())
class OutboxSqlTests(unittest.TestCase):
    def test_append_outbox_sql_uses_jsonb_and_all_columns(self):
        event = event_record()
        sql, params = build_append_outbox(event)
        self.assertIn("INSERT INTO outbox", sql)
        self.assertIn("%s::jsonb", sql)
        self.assertEqual(sql.count("%s"), len(params))
        self.assertEqual(params[0], "evt-1")
        self.assertEqual(params[2], "run.completed")
        self.assertEqual(json.loads(params[3]), {"run_id": "run-1"})
        self.assertEqual(params[4], T0.isoformat())
    def test_append_outbox_preserves_optional_timestamps(self):
        event = OutboxEvent(
            id="evt-2",
            aggregate="run",
            event_type="x",
            payload={},
            next_attempt_at=T0,
        )
        _, params = build_append_outbox(event)
        self.assertIsNone(params[5])
        self.assertEqual(params[7], T0.isoformat())
    def test_fetch_unpublished_filters_and_orders(self):
        sql, params = build_fetch_unpublished(limit=50, now=T0)
        self.assertIn("published_at IS NULL", sql)
        self.assertIn("next_attempt_at IS NULL OR next_attempt_at <= %s", sql)
        self.assertIn("ORDER BY created_at ASC, id ASC", sql)
        self.assertIn("LIMIT %s", sql)
        self.assertEqual(params, (T0.isoformat(), 50))
    def test_mark_published_batch_sql(self):
        sql, params = build_mark_published(["a", "b", "a"], published_at=T0)
        self.assertIn("WHERE id = ANY(%s)", sql)
        self.assertIn("published_at IS NULL", sql)
        self.assertIn("RETURNING id", sql)
        self.assertEqual(params, (T0.isoformat(), ["a", "b"]))
    def test_outbox_repository_append(self):
        conn = FakeConnection()
        repo = PostgresOutboxRepository(conn)
        event = event_record()
        self.assertEqual(repo.append(event), event)
        self.assertEqual(conn.commits, 1)
        self.assertEqual(conn.last_params()[0], "evt-1")
    def test_outbox_repository_fetch_unpublished(self):
        event = event_record()
        conn = FakeConnection({"rows": [event_row(event)]})
        loaded = PostgresOutboxRepository(conn).fetch_unpublished(limit=10)
        self.assertEqual(loaded, [event])
        self.assertEqual(conn.last_params()[1], 10)
    def test_outbox_repository_mark_published_batch_returns_count(self):
        conn = FakeConnection({"rows": [("a",), ("b",)]})
        repo = PostgresOutboxRepository(conn)
        count = repo.mark_published(["a", "b"], published_at=T0)
        self.assertEqual(count, 2)
        self.assertEqual(conn.commits, 1)
        self.assertEqual(conn.last_params()[1], ["a", "b"])
    def test_outbox_repository_mark_published_empty_is_noop(self):
        conn = FakeConnection()
        self.assertEqual(PostgresOutboxRepository(conn).mark_published([]), 0)
        self.assertEqual(conn.executed, [])
class HealthAndRoutingTests(unittest.TestCase):
    def test_fingerprint_removes_string_literals(self):
        sql = "SELECT * FROM workflows WHERE name = 'orders'"
        self.assertEqual(fingerprint_sql(sql), "SELECT * FROM workflows WHERE name = ?")
    def test_fingerprint_removes_escaped_quotes_and_comments(self):
        sql = "SELECT 'it''s fine' -- comment\nFROM t /* block */ WHERE id = 42"
        self.assertEqual(fingerprint_sql(sql), "SELECT ? FROM t WHERE id = ?")
    def test_fingerprint_removes_numbers_and_normalizes_whitespace(self):
        sql = "SELECT 1, 2.5, 3e10 FROM t   WHERE x >  -7"
        self.assertEqual(fingerprint_sql(sql), "SELECT ?, ?, ? FROM t WHERE x > -?")
    def test_fingerprint_keeps_identifiers_with_digits(self):
        self.assertEqual(fingerprint_sql("SELECT col2 FROM table1 WHERE x1 = 7"), "SELECT col2 FROM table1 WHERE x1 = ?")
    def test_fingerprint_accepts_same_query_with_different_literals(self):
        first = fingerprint_sql("SELECT * FROM runs WHERE id = 'a' AND version = 1")
        second = fingerprint_sql("SELECT  *  FROM runs WHERE id = 'b' AND version = 99")
        self.assertEqual(first, second)
    def test_fingerprint_rejects_non_string(self):
        with self.assertRaises(TypeError):
            fingerprint_sql(123)
    def test_query_timer_records_only_above_threshold(self):
        timer = QueryTimer(threshold_ms=10)
        self.assertIsNone(timer.record("SELECT 1", 10))
        entry = timer.record("SELECT * FROM runs WHERE id = 'a'", 10.5)
        self.assertIsNotNone(entry)
        self.assertEqual(entry.duration_ms, 10.5)
        self.assertEqual(timer.total_queries, 2)
        self.assertEqual(timer.slow_queries, 1)
        self.assertEqual(len(timer.records), 1)
    def test_query_timer_timed_context_uses_clock(self):
        ticks = [0.0, 0.05]
        timer = QueryTimer(threshold_ms=20, clock=lambda: ticks.pop(0))
        with timer.timed("UPDATE runs SET status = 'running' WHERE version = 3"):
            pass
        self.assertEqual(timer.slow_queries, 1)
        self.assertEqual(timer.records[0].duration_ms, 50.0)
        self.assertEqual(timer.records[0].fingerprint, "UPDATE runs SET status = ? WHERE version = ?")
    def test_health_checker_probes_select_1_and_tracks_latency(self):
        ticks = [0.0, 0.010, 0.020, 0.050]
        conn = FakeConnection({"rows": [(1,)]})
        pool = PostgresConnectionPool(lambda: conn, max_size=1, clock=lambda: ticks.pop(0))
        checker = PostgresHealthChecker(pool, clock=lambda: ticks.pop(0))
        result = checker.check()
        self.assertTrue(result["healthy"])
        self.assertIn("pool", result)
        self.assertEqual(result["pool"]["created"], 1)
        self.assertEqual(result["pool"]["checked_out"], 0)
        self.assertEqual(result["latency"].samples, 1)
        self.assertIsNotNone(result["latency"].avg_ms)
        self.assertTrue(any(sql == "SELECT 1" for sql, _ in conn.executed))
    def test_health_checker_records_failure_and_discards(self):
        conn = FakeConnection()
        conn.behavior = lambda sql, params: (
            {"rows": [(1,)]} if len(conn.executed) == 1 else RuntimeError("database down")
        )
        pool = PostgresConnectionPool(lambda: conn, max_size=1)
        checker = PostgresHealthChecker(pool)
        result = checker.check()
        self.assertFalse(result["healthy"])
        self.assertEqual(result["error_type"], "RuntimeError")
        self.assertEqual(result["latency"].failures, 1)
        self.assertGreaterEqual(pool.stats().discarded, 1)
    def test_read_write_router_round_robins_replicas(self):
        router = ReadWriteRouter("primary", ["r1", "r2"])
        self.assertEqual([router.reader() for _ in range(4)], ["r1", "r2", "r1", "r2"])
    def test_read_write_router_ejects_failed_replica_and_fails_over(self):
        router = ReadWriteRouter("primary", ["r1", "r2"])
        calls = []
        def query(target):
            calls.append(target)
            if target == "r1":
                raise OSError("replica down")
            return target
        self.assertEqual(router.execute_read(query), "r2")
        self.assertEqual(calls, ["r1", "r2"])
        snapshot = router.snapshot()
        self.assertFalse(snapshot["replicas"][0]["healthy"])
        self.assertTrue(snapshot["replicas"][1]["healthy"])
    def test_read_write_router_recovers_after_cooldown(self):
        now = [0.0]
        router = ReadWriteRouter("primary", ["r1"], clock=lambda: now[0], replica_cooldown_s=10)
        router.report_failure("r1")
        self.assertEqual(router.reader(), "primary")
        now[0] = 10.0
        self.assertEqual(router.reader(), "r1")
        self.assertTrue(router.snapshot()["replicas"][0]["healthy"])
    def test_read_write_router_health_probe_controls_recovery(self):
        now = [0.0]
        healthy = [False]
        router = ReadWriteRouter(
            "primary",
            ["r1"],
            clock=lambda: now[0],
            replica_cooldown_s=5,
            health_check=lambda target: healthy[0],
        )
        router.report_failure("r1")
        now[0] = 6
        self.assertEqual(router.reader(), "primary")
        healthy[0] = True
        now[0] = 12
        self.assertEqual(router.reader(), "r1")
    def test_query_timer_caps_and_clears(self):
        timer = QueryTimer(threshold_ms=0, max_records=2)
        for index in range(4): timer.record(f"SELECT {index}", 1)
        self.assertEqual(len(timer.records), 2); self.assertEqual(timer.total_queries, 4)
        timer.clear(); self.assertEqual(timer.records, ())
    def test_query_timer_default_clock_and_fingerprint_whitespace(self):
        timer = QueryTimer(threshold_ms=1000)
        with timer.timed("SELECT  1"): pass
        self.assertEqual(timer.total_queries, 1)
        self.assertEqual(fingerprint_sql("  SELECT\t1\nFROM t "), "SELECT ? FROM t")
    def test_health_checker_failure_via_connection_error(self):
        now = [0.0]
        pool = PostgresConnectionPool(FakeConnection, max_size=1, acquire_timeout=0, clock=lambda: now[0])
        checker = PostgresHealthChecker(pool, clock=lambda: now[0])
        with pool.acquire():
            result = checker.check(timeout=0)
        self.assertFalse(result["healthy"]); self.assertEqual(result["latency"].failures, 1)
    def test_health_checker_snapshot_pool_metrics(self):
        conn = FakeConnection({"rows": [(1,)]})
        checker = PostgresHealthChecker(PostgresConnectionPool(lambda: conn, max_size=2))
        result = checker.check()
        self.assertEqual(result["pool"]["max_size"], 2); self.assertEqual(result["pool"]["checked_out"], 0)
    def test_read_write_router_no_replicas_and_validation(self):
        router = ReadWriteRouter("primary")
        self.assertEqual(router.writer(), "primary"); self.assertEqual(router.reader(), "primary")
        self.assertEqual(router.execute_read(lambda target: target), "primary")
        with self.assertRaises(ValueError): ReadWriteRouter("primary", ["r"], replica_cooldown_s=-1)
    def test_read_write_router_report_failure_success(self):
        router = ReadWriteRouter("primary", ["r1"])
        self.assertTrue(router.report_failure("r1")); self.assertFalse(router.report_failure("primary"))
        self.assertTrue(router.report_success("r1")); self.assertFalse(router.report_success("primary"))
        self.assertTrue(router.snapshot()["replicas"][0]["healthy"])
