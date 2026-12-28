"""Standard-library tests for the extended FlowForge CLI."""

from __future__ import annotations

import io
import json
import os
import stat
import tempfile
import unittest
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from flowforge import SQLiteStore, __version__
from flowforge.cli import (
    EXIT_INPUT_ERROR,
    EXIT_OK,
    EXIT_RUNTIME_ERROR,
    main as cli_main,
)
from flowforge.portability import BUNDLE_FORMAT, BUNDLE_SCHEMA_VERSION


def workflow_payload(
    workflow_id: str = "cli-demo",
    *,
    name: str = "CLI Demo",
    fail: bool = False,
) -> dict[str, Any]:
    fields: dict[str, Any] = (
        {"value": {"path": "missing.path"}}
        if fail
        else {"ok": {"const": True}}
    )
    return {
        "id": workflow_id,
        "name": name,
        "version": "1",
        "nodes": [
            {"id": "start", "type": "trigger", "config": {"kind": "manual"}},
            {
                "id": "prepare",
                "type": "action",
                "config": {"kind": "set_fields", "fields": fields},
            },
        ],
        "edges": [{"source": "start", "target": "prepare"}],
    }


class CliCommandTests(unittest.TestCase):
    def _write_json(self, directory: str, name: str, payload: Any) -> Path:
        path = Path(directory) / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def _invoke(
        self,
        args: list[str],
        *,
        env: dict[str, str] | None = None,
    ) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        context = (
            patch.dict(os.environ, env, clear=True)
            if env is not None
            else nullcontext()
        )
        with context, redirect_stdout(stdout), redirect_stderr(stderr):
            exit_code = cli_main(args)
        return exit_code, stdout.getvalue(), stderr.getvalue()

    def _export_workflow(
        self,
        directory: str,
        workflow: dict[str, Any],
        *,
        workflow_name: str = "workflow.json",
        bundle_name: str = "bundle.json",
    ) -> tuple[Path, Path]:
        workflow_path = self._write_json(directory, workflow_name, workflow)
        bundle_path = Path(directory) / bundle_name
        exit_code, stdout, stderr = self._invoke(
            ["export", str(workflow_path), "--output", str(bundle_path)]
        )
        self.assertEqual(exit_code, EXIT_OK, stderr)
        self.assertTrue(json.loads(stdout)["exported"])
        return workflow_path, bundle_path

    def _run_persisted(
        self,
        workflow_path: Path,
        database_path: Path,
        *,
        expect_code: int = EXIT_OK,
    ) -> dict[str, Any]:
        exit_code, stdout, stderr = self._invoke(
            ["run", str(workflow_path), "--db", str(database_path)]
        )
        self.assertEqual(exit_code, expect_code, stderr)
        return json.loads(stdout)

    def test_validate_success_outputs_empty_issue_list(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workflow_path = self._write_json(
                directory,
                "workflow.json",
                workflow_payload("valid-cli"),
            )
            exit_code, stdout, stderr = self._invoke(
                ["validate", str(workflow_path), "--json"]
            )
        payload = json.loads(stdout)
        self.assertEqual(exit_code, EXIT_OK)
        self.assertEqual(stderr, "")
        self.assertTrue(payload["valid"])
        self.assertEqual(payload["issues"], [])
        self.assertEqual(payload["workflow_id"], "valid-cli")
        self.assertEqual(payload["topological_order"], ["start", "prepare"])

    def test_validate_semantic_error_outputs_issue_list(self) -> None:
        payload = workflow_payload("bad-node")
        payload["nodes"][1]["config"]["kind"] = "unknown_kind"
        with tempfile.TemporaryDirectory() as directory:
            workflow_path = self._write_json(directory, "workflow.json", payload)
            exit_code, stdout, stderr = self._invoke(["validate", str(workflow_path)])
        error_payload = json.loads(stderr)
        self.assertEqual(exit_code, EXIT_INPUT_ERROR)
        self.assertEqual(stdout, "")
        self.assertEqual(error_payload["error"]["code"], "UNKNOWN_NODE_KIND")
        self.assertEqual(len(error_payload["issues"]), 1)
        self.assertEqual(error_payload["issues"][0]["code"], "UNKNOWN_NODE_KIND")
        self.assertNotIn("Traceback", stderr)

    def test_validate_invalid_json_and_missing_file_return_input_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "broken.json"
            path.write_text("{not-json", encoding="utf-8")
            malformed_code, malformed_stdout, malformed_stderr = self._invoke(
                ["validate", str(path)]
            )
            missing = Path(directory) / "missing.json"
            missing_code, missing_stdout, missing_stderr = self._invoke(
                ["validate", str(missing)]
            )
        malformed = json.loads(malformed_stderr)
        self.assertEqual(malformed_code, EXIT_INPUT_ERROR)
        self.assertEqual(malformed_stdout, "")
        self.assertEqual(malformed["error"]["code"], "CLI_INPUT_ERROR")
        self.assertEqual(malformed["issues"][0]["code"], "CLI_INPUT_ERROR")
        self.assertEqual(missing_code, EXIT_INPUT_ERROR)
        self.assertEqual(missing_stdout, "")
        self.assertEqual(json.loads(missing_stderr)["error"]["code"], "CLI_INPUT_ERROR")
        self.assertNotIn("Traceback", missing_stderr)

    def test_validate_traceback_only_with_verbose(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "broken.json"
            path.write_text("{broken", encoding="utf-8")
            normal_code, _stdout, normal_stderr = self._invoke(
                ["validate", str(path)]
            )
            verbose_code, _stdout, verbose_stderr = self._invoke(
                ["--verbose", "validate", str(path)]
            )
        self.assertEqual(normal_code, EXIT_INPUT_ERROR)
        self.assertEqual(verbose_code, EXIT_INPUT_ERROR)
        self.assertNotIn("traceback", json.loads(normal_stderr))
        verbose_payload = json.loads(verbose_stderr)
        self.assertIn("Traceback", verbose_payload["traceback"])

    def test_version_command_accepts_global_json_flag(self) -> None:
        exit_code, stdout, stderr = self._invoke(["--json", "version"])
        payload = json.loads(stdout)
        self.assertEqual(exit_code, EXIT_OK)
        self.assertEqual(stderr, "")
        self.assertEqual(payload["name"], "flowforge")
        self.assertEqual(payload["version"], __version__)

    def test_doctor_reports_checks_and_redacts_api_key(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "flowforge.db"
            secret = "doctor-super-secret-key"
            exit_code, stdout, stderr = self._invoke(
                ["doctor", "--json"],
                env={
                    "FLOWFORGE_HOST": "127.0.0.1",
                    "FLOWFORGE_PORT": "8123",
                    "FLOWFORGE_API_KEY": secret,
                    "FLOWFORGE_DB_PATH": str(database_path),
                },
            )
        report = json.loads(stdout)
        checks = {check["name"]: check for check in report["checks"]}
        self.assertEqual(exit_code, EXIT_OK)
        self.assertEqual(stderr, "")
        self.assertEqual(report["status"], "ok")
        self.assertEqual(
            set(checks),
            {
                "python",
                "directory.cwd",
                "directory.temp",
                "directory.database",
                "configuration",
                "optional_dependencies",
            },
        )
        self.assertTrue(checks["configuration"]["details"]["api_key_configured"])
        self.assertNotIn(secret, stdout + stderr)

    def test_doctor_invalid_config_returns_input_error(self) -> None:
        exit_code, stdout, stderr = self._invoke(
            ["doctor", "--json"],
            env={
                "FLOWFORGE_HOST": "127.0.0.1",
                "FLOWFORGE_PORT": "not-a-port",
                "FLOWFORGE_DB_PATH": ":memory:",
            },
        )
        report = json.loads(stdout)
        config = next(
            check for check in report["checks"] if check["name"] == "configuration"
        )
        self.assertEqual(exit_code, EXIT_INPUT_ERROR)
        self.assertEqual(stderr, "")
        self.assertEqual(report["status"], "error")
        self.assertEqual(config["status"], "error")

    def test_doctor_invalid_database_directory_returns_runtime_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            not_a_directory = Path(directory) / "file"
            not_a_directory.write_text("x", encoding="utf-8")
            database_path = not_a_directory / "flowforge.db"
            exit_code, stdout, _stderr = self._invoke(
                ["doctor", "--json"],
                env={
                    "FLOWFORGE_HOST": "127.0.0.1",
                    "FLOWFORGE_PORT": "8000",
                    "FLOWFORGE_DB_PATH": str(database_path),
                },
            )
        report = json.loads(stdout)
        database_check = next(
            check
            for check in report["checks"]
            if check["name"] == "directory.database"
        )
        self.assertEqual(exit_code, EXIT_RUNTIME_ERROR)
        self.assertEqual(database_check["status"], "error")

    def test_export_to_bundle_file_with_secure_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workflow_path, bundle_path = self._export_workflow(
                directory,
                workflow_payload("export-demo"),
            )
            self.assertTrue(workflow_path.is_file())
            bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
            mode = stat.S_IMODE(bundle_path.stat().st_mode)
        self.assertEqual(bundle["format"], BUNDLE_FORMAT)
        self.assertEqual(bundle["schema_version"], BUNDLE_SCHEMA_VERSION)
        self.assertEqual([item["id"] for item in bundle["workflows"]], ["export-demo"])
        self.assertEqual(mode, 0o600)

    def test_export_stdout_and_reject_source_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workflow_path = self._write_json(
                directory,
                "workflow.json",
                workflow_payload("stdout-export"),
            )
            exit_code, stdout, stderr = self._invoke(
                ["export", str(workflow_path)]
            )
            overwrite_code, overwrite_stdout, overwrite_stderr = self._invoke(
                ["export", str(workflow_path), "-o", str(workflow_path)]
            )
            original_still_valid = json.loads(
                workflow_path.read_text(encoding="utf-8")
            )
        self.assertEqual(exit_code, EXIT_OK)
        self.assertEqual(stderr, "")
        self.assertEqual(json.loads(stdout)["workflows"][0]["id"], "stdout-export")
        self.assertEqual(overwrite_code, EXIT_INPUT_ERROR)
        self.assertEqual(overwrite_stdout, "")
        self.assertEqual(
            json.loads(overwrite_stderr)["error"]["code"],
            "CLI_INPUT_ERROR",
        )
        self.assertEqual(original_still_valid["id"], "stdout-export")

    def test_import_bundle_into_sqlite(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            _workflow_path, bundle_path = self._export_workflow(
                directory,
                workflow_payload("import-demo"),
            )
            database_path = Path(directory) / "flowforge.db"
            exit_code, stdout, stderr = self._invoke(
                [
                    "import",
                    str(bundle_path),
                    "--db",
                    str(database_path),
                    "--json",
                ]
            )
            with SQLiteStore(database_path) as store:
                stored = store.workflows.get("import-demo")
            export_code, export_stdout, export_stderr = self._invoke(
                [
                    "export",
                    "--workflow-id",
                    "import-demo",
                    "--db",
                    str(database_path),
                ]
            )
            all_code, all_stdout, all_stderr = self._invoke(
                ["export", "--all", "--db", str(database_path)]
            )
        summary = json.loads(stdout)
        self.assertEqual(exit_code, EXIT_OK, stderr)
        self.assertEqual(summary["imported"], 1)
        self.assertEqual(summary["skipped"], 0)
        self.assertIsNotNone(stored)
        self.assertEqual(stored.id, "import-demo")
        self.assertEqual(export_code, EXIT_OK, export_stderr)
        self.assertEqual(json.loads(export_stdout)["workflows"][0]["id"], "import-demo")
        self.assertEqual(all_code, EXIT_OK, all_stderr)
        self.assertEqual(json.loads(all_stdout)["workflows"][0]["id"], "import-demo")

    def test_import_is_idempotent_for_identical_workflow(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            _workflow_path, bundle_path = self._export_workflow(
                directory,
                workflow_payload("idempotent-demo"),
            )
            database_path = Path(directory) / "flowforge.db"
            first_code, _first_stdout, first_stderr = self._invoke(
                ["import", str(bundle_path), "--db", str(database_path)]
            )
            second_code, second_stdout, second_stderr = self._invoke(
                ["import", str(bundle_path), "--db", str(database_path)]
            )
        second = json.loads(second_stdout)
        self.assertEqual(first_code, EXIT_OK, first_stderr)
        self.assertEqual(second_code, EXIT_OK, second_stderr)
        self.assertEqual(second["imported"], 0)
        self.assertEqual(second["skipped"], 1)

    def test_import_conflict_requires_replace(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "flowforge.db"
            _first_path, first_bundle = self._export_workflow(
                directory,
                workflow_payload("conflict-demo", name="Original"),
                workflow_name="first.json",
                bundle_name="first-bundle.json",
            )
            import_code, _stdout, import_stderr = self._invoke(
                ["import", str(first_bundle), "--db", str(database_path)]
            )
            _second_path, second_bundle = self._export_workflow(
                directory,
                workflow_payload("conflict-demo", name="Updated"),
                workflow_name="second.json",
                bundle_name="second-bundle.json",
            )
            conflict_code, conflict_stdout, conflict_stderr = self._invoke(
                ["import", str(second_bundle), "--db", str(database_path)]
            )
            replace_code, replace_stdout, replace_stderr = self._invoke(
                [
                    "import",
                    str(second_bundle),
                    "--db",
                    str(database_path),
                    "--replace",
                ]
            )
            with SQLiteStore(database_path) as store:
                stored = store.workflows.get("conflict-demo")
        self.assertEqual(import_code, EXIT_OK, import_stderr)
        self.assertEqual(conflict_code, EXIT_RUNTIME_ERROR)
        self.assertEqual(conflict_stdout, "")
        conflict_error = json.loads(conflict_stderr)
        self.assertEqual(conflict_error["error"]["code"], "IMPORT_CONFLICT")
        self.assertEqual(
            conflict_error["error"]["details"]["workflow_ids"],
            ["conflict-demo"],
        )
        self.assertEqual(replace_code, EXIT_OK, replace_stderr)
        self.assertEqual(json.loads(replace_stdout)["replaced"], 1)
        self.assertIsNotNone(stored)
        self.assertEqual(stored.name, "Updated")

    def test_import_rejects_invalid_bundle_payloads(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bundle_path = self._write_json(
                directory,
                "bundle.json",
                {
                    "format": "wrong-format",
                    "schema_version": 99,
                    "exported_at": "not-a-time",
                    "workflows": [],
                },
            )
            exit_code, stdout, stderr = self._invoke(
                ["import", str(bundle_path), "--db", str(Path(directory) / "x.db")]
            )
            broken_path = Path(directory) / "broken-bundle.json"
            broken_path.write_text("{broken", encoding="utf-8")
            broken_code, broken_stdout, broken_stderr = self._invoke(
                ["import", str(broken_path), "--db", str(Path(directory) / "x.db")]
            )
        error_payload = json.loads(stderr)
        self.assertEqual(exit_code, EXIT_INPUT_ERROR)
        self.assertEqual(stdout, "")
        self.assertEqual(
            error_payload["error"]["code"],
            "PORTABILITY_FORMAT_ERROR",
        )
        self.assertEqual(len(error_payload["issues"]), 1)
        self.assertEqual(
            broken_code,
            EXIT_INPUT_ERROR,
        )
        self.assertEqual(broken_stdout, "")
        self.assertEqual(
            json.loads(broken_stderr)["error"]["code"],
            "PORTABILITY_FORMAT_ERROR",
        )

    def test_import_dry_run_does_not_write(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            _workflow_path, bundle_path = self._export_workflow(
                directory,
                workflow_payload("dry-run-demo"),
            )
            database_path = Path(directory) / "flowforge.db"
            exit_code, stdout, stderr = self._invoke(
                [
                    "import",
                    str(bundle_path),
                    "--db",
                    str(database_path),
                    "--dry-run",
                ]
            )
            with SQLiteStore(database_path) as store:
                count = store.workflows.count()
        summary = json.loads(stdout)
        self.assertEqual(exit_code, EXIT_OK, stderr)
        self.assertTrue(summary["dry_run"])
        self.assertEqual(summary["imported"], 0)
        self.assertEqual(summary["planned_changes"], 1)
        self.assertEqual(summary["workflows"][0]["status"], "would_import")
        self.assertEqual(count, 0)

    def test_run_with_db_persists_and_runs_lists_json(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workflow_path = self._write_json(
                directory,
                "workflow.json",
                workflow_payload("persisted-run"),
            )
            database_path = Path(directory) / "flowforge.db"
            run = self._run_persisted(workflow_path, database_path)
            exit_code, stdout, stderr = self._invoke(
                ["runs", "--db", str(database_path), "--json"]
            )
        listing = json.loads(stdout)
        self.assertEqual(exit_code, EXIT_OK, stderr)
        self.assertEqual(listing["total"], 1)
        self.assertEqual(len(listing["items"]), 1)
        self.assertEqual(listing["items"][0]["run_id"], run["run_id"])
        self.assertEqual(listing["items"][0]["status"], "succeeded")
        self.assertFalse(listing["has_more"])

    def test_runs_filters_and_pagination_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "flowforge.db"
            success_path = self._write_json(
                directory,
                "success.json",
                workflow_payload("wf-ok"),
            )
            failure_path = self._write_json(
                directory,
                "failure.json",
                workflow_payload("wf-fail", fail=True),
            )
            self._run_persisted(success_path, database_path)
            self._run_persisted(
                failure_path,
                database_path,
                expect_code=EXIT_RUNTIME_ERROR,
            )
            page_code, page_stdout, page_stderr = self._invoke(
                [
                    "runs",
                    "--db",
                    str(database_path),
                    "--limit",
                    "1",
                    "--offset",
                    "0",
                    "--json",
                ]
            )
            filter_code, filter_stdout, filter_stderr = self._invoke(
                [
                    "runs",
                    "--db",
                    str(database_path),
                    "--workflow-id",
                    "wf-fail",
                    "--status",
                    "failed",
                    "--json",
                ]
            )
        page = json.loads(page_stdout)
        filtered = json.loads(filter_stdout)
        self.assertEqual(page_code, EXIT_OK, page_stderr)
        self.assertEqual(page["total"], 2)
        self.assertEqual(len(page["items"]), 1)
        self.assertTrue(page["has_more"])
        self.assertEqual(filter_code, EXIT_OK, filter_stderr)
        self.assertEqual(filtered["total"], 1)
        self.assertEqual(filtered["items"][0]["workflow_id"], "wf-fail")
        self.assertEqual(filtered["items"][0]["status"], "failed")

    def test_runs_show_and_direct_run_id_alias(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workflow_path = self._write_json(
                directory,
                "workflow.json",
                workflow_payload("show-run"),
            )
            database_path = Path(directory) / "flowforge.db"
            run = self._run_persisted(workflow_path, database_path)
            show_code, show_stdout, show_stderr = self._invoke(
                [
                    "runs",
                    "show",
                    run["run_id"],
                    "--db",
                    str(database_path),
                    "--json",
                ]
            )
            alias_code, alias_stdout, alias_stderr = self._invoke(
                ["runs", run["run_id"], "--db", str(database_path)]
            )
        self.assertEqual(show_code, EXIT_OK, show_stderr)
        self.assertEqual(alias_code, EXIT_OK, alias_stderr)
        self.assertEqual(json.loads(show_stdout)["run_id"], run["run_id"])
        self.assertEqual(json.loads(alias_stdout)["workflow_id"], "show-run")

    def test_runs_missing_record_and_invalid_status_errors(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            missing_code, missing_stdout, missing_stderr = self._invoke(
                [
                    "runs",
                    "show",
                    "missing-run",
                    "--db",
                    str(Path(directory) / "flowforge.db"),
                    "--json",
                ]
            )
            status_code, status_stdout, status_stderr = self._invoke(
                [
                    "runs",
                    "--status",
                    "not-a-status",
                    "--db",
                    str(Path(directory) / "flowforge.db"),
                    "--json",
                ]
            )
        self.assertEqual(missing_code, EXIT_RUNTIME_ERROR)
        self.assertEqual(missing_stdout, "")
        self.assertEqual(json.loads(missing_stderr)["error"]["code"], "NOT_FOUND")
        self.assertNotIn("Traceback", missing_stderr)
        self.assertEqual(status_code, EXIT_INPUT_ERROR)
        self.assertEqual(status_stdout, "")
        self.assertEqual(
            json.loads(status_stderr)["error"]["code"],
            "VALIDATION_ERROR",
        )
        self.assertNotIn("Traceback", status_stderr)

    def test_unknown_command_returns_structured_input_error(self) -> None:
        exit_code, stdout, stderr = self._invoke(["does-not-exist"])
        payload = json.loads(stderr)
        self.assertEqual(exit_code, EXIT_INPUT_ERROR)
        self.assertEqual(stdout, "")
        self.assertEqual(payload["error"]["code"], "CLI_INPUT_ERROR")
        self.assertNotIn("Traceback", stderr)

if __name__ == "__main__":
    unittest.main()
