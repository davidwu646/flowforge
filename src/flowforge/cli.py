"""Command-line interface for validating, running, and operating FlowForge."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import platform
import re
import sys
import tempfile
import traceback
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, NoReturn, TextIO
from wsgiref.simple_server import make_server

from . import __version__
from .cli_editor import (
    editor_compile,
    editor_export,
    editor_import,
    editor_layout,
    editor_stats,
    editor_validate,
)
from .app import (
    BadRequestError,
    NotFoundError,
    ValidationError as AppValidationError,
    WorkflowService,
    create_wsgi_app,
)
from .domain import RunStatus
from .domain.errors import FlowForgeError
from .domain.errors import ValidationError as DomainValidationError
from .domain.models import WorkflowDefinition
from .engine import HandlerRegistry, WorkflowRunner
from .nodes import node_catalog, register_builtin_nodes
from .persistence import (
    InMemoryRunRepository,
    InMemoryWorkflowRepository,
    SQLiteStore,
)
from .portability import (
    PortabilityError,
    PortabilityFormatError,
    PortabilityIOError,
    PortabilityLimitError,
    bundle_to_json,
    create_bundle,
    read_bundle,
    write_bundle,
)

EXIT_OK = 0
EXIT_RUNTIME_ERROR = 1
EXIT_INPUT_ERROR = 2
EXIT_INTERRUPTED = 130

MINIMUM_PYTHON = (3, 12)
_OPTIONAL_DEPENDENCIES = (
    ("psycopg", "PostgreSQL DB-API driver"),
    ("redis", "Redis protocol client"),
    ("sqlalchemy", "Optional ORM integration"),
)
_SENSITIVE_ENV_MARKERS = ("API_KEY", "CREDENTIAL", "PASSWD", "PASSWORD", "SECRET", "TOKEN")
_SENSITIVE_KEY_PATTERN = re.compile(
    r"(api[_-]?key|secret|token|password|passwd|credential|authorization)",
    re.IGNORECASE,
)
_URI_CREDENTIAL_PATTERN = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/@\s]+)@")
_BEARER_TOKEN_PATTERN = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+")


class CliInputError(ValueError):
    """Input or configuration error that should exit with status 2."""

    code = "CLI_INPUT_ERROR"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        details: Mapping[str, Any] | None = None,
        issues: Sequence[Mapping[str, Any]] | None = None,
    ) -> None:
        if code is not None:
            self.code = code
        self.details = dict(details or {})
        self.issues = tuple(dict(issue) for issue in (issues or ()))
        super().__init__(message)


class CliRuntimeError(RuntimeError):
    """Runtime failure that should exit with status 1."""

    code = "CLI_RUNTIME_ERROR"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        if code is not None:
            self.code = code
        self.details = dict(details or {})
        super().__init__(message)


class _CliArgumentParser(argparse.ArgumentParser):
    def exit(self, status: int = 0, message: str | None = None) -> NoReturn:
        if message:
            sys.stderr.write(message)
        raise _ParserExit(status)

    def error(self, message: str) -> NoReturn:
        raise CliInputError(
            f"Invalid command line: {message}",
            details={"usage": self.format_usage().strip()},
        )


class _ParserExit(Exception):
    def __init__(self, status: int) -> None:
        self.status = int(status)
        super().__init__(status)


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"Invalid JSON constant: {value}")


def _sensitive_environment_values() -> tuple[str, ...]:
    values = {
        value
        for name, value in os.environ.items()
        if value
        and any(marker in name.upper() for marker in _SENSITIVE_ENV_MARKERS)
        and (name.upper().startswith("FLOWFORGE_") or len(value) >= 6)
    }
    return tuple(sorted(values, key=len, reverse=True))


def _redact_text(text: str) -> str:
    redacted = text
    for value in _sensitive_environment_values():
        redacted = redacted.replace(value, "***")
    redacted = _URI_CREDENTIAL_PATTERN.sub(r"\1***@", redacted)
    return _BEARER_TOKEN_PATTERN.sub(r"\1***", redacted)


def _sanitize_value(value: Any) -> Any:
    if isinstance(value, str):
        return _redact_text(value)
    if isinstance(value, Mapping):
        return {
            str(key): (
                "***"
                if _SENSITIVE_KEY_PATTERN.search(str(key))
                else _sanitize_value(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(item) for item in value]
    return value


def _safe_message(error: BaseException) -> str:
    return _redact_text(str(error).strip() or type(error).__name__)


def _error_details(error: BaseException) -> dict[str, Any]:
    raw = getattr(error, "details", None)
    sanitized = _sanitize_value(raw) if isinstance(raw, Mapping) else {}
    return sanitized if isinstance(sanitized, dict) else {}


def _issue_from_error(error: BaseException) -> dict[str, Any]:
    return {
        "code": str(getattr(error, "code", "CLI_INPUT_ERROR")),
        "message": _safe_message(error),
        "details": _error_details(error),
    }


def _as_input_error(
    error: BaseException,
    *,
    with_issue: bool = False,
) -> CliInputError:
    return CliInputError(
        _safe_message(error),
        code=str(getattr(error, "code", "CLI_INPUT_ERROR")),
        details=_error_details(error),
        issues=(_issue_from_error(error),) if with_issue else None,
    )


def _emit_json(payload: Any, *, stream: TextIO) -> None:
    stream.write(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False))
    stream.write("\n")
    stream.flush()


def _emit_error(
    code: str,
    message: str,
    *,
    details: Mapping[str, Any] | None = None,
    issues: Sequence[Mapping[str, Any]] | None = None,
    traceback_text: str | None = None,
    stream: TextIO | None = None,
) -> None:
    payload: dict[str, Any] = {
        "error": {
            "code": code,
            "message": _redact_text(message),
            "details": {} if details is None else _sanitize_value(dict(details)),
        }
    }
    if issues is not None:
        payload["issues"] = _sanitize_value(list(issues))
    if traceback_text:
        payload["traceback"] = _redact_text(traceback_text)
    _emit_json(payload, stream=sys.stderr if stream is None else stream)


def _format_traceback(error: BaseException) -> str:
    return "".join(traceback.format_exception(type(error), error, error.__traceback__))


def _load_json_file(path: str) -> Any:
    file_path = Path(path)
    try:
        text = file_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        reason = getattr(error, "strerror", None) or str(error)
        raise CliInputError(
            f"Unable to read workflow file: {reason}",
            details={"path": str(file_path)},
        ) from error
    try:
        return json.loads(text, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError) as error:
        raise CliInputError(f"Workflow file contains invalid JSON: {error}") from error


def _load_workflow(path: str) -> WorkflowDefinition:
    payload = _load_json_file(path)
    if not isinstance(payload, dict):
        raise CliInputError("Workflow JSON must be an object")
    return WorkflowDefinition.from_dict(payload)


def _parse_inputs(raw_input: str) -> dict[str, Any]:
    try:
        inputs = json.loads(raw_input, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError) as error:
        raise CliInputError(f"--input contains invalid JSON: {error}") from error
    if not isinstance(inputs, dict):
        raise CliInputError("--input must be a JSON object")
    return inputs


def _build_service(store: SQLiteStore | None = None) -> WorkflowService:
    registry = register_builtin_nodes(HandlerRegistry())
    runner = WorkflowRunner(registry)
    if store is not None:
        return WorkflowService(store, runner, registry)
    return WorkflowService(
        InMemoryWorkflowRepository(),
        runner,
        registry,
        run_repository=InMemoryRunRepository(),
    )


def _configured_database(args: argparse.Namespace) -> tuple[str, bool]:
    explicit = getattr(args, "db", None)
    if explicit is not None:
        value = explicit.strip()
        if not value:
            raise CliInputError("--db must not be empty")
        return value, True
    environment_value = os.environ.get("FLOWFORGE_DB_PATH", "").strip()
    return (environment_value, True) if environment_value else (":memory:", False)


def _command_validate(args: argparse.Namespace) -> int:
    try:
        workflow = _build_service().validate_workflow(_load_workflow(args.file))
    except (CliInputError, FlowForgeError) as error:
        raise _as_input_error(error, with_issue=True) from error
    _emit_json(
        {
            "valid": True,
            "issues": [],
            "workflow_id": workflow.id,
            "workflow_version": workflow.version,
            "node_count": len(workflow.nodes),
            "edge_count": len(workflow.edges),
            "topological_order": list(workflow.topological_sort()),
        },
        stream=sys.stdout,
    )
    return EXIT_OK


def _command_run(args: argparse.Namespace) -> int:
    try:
        workflow = _load_workflow(args.file)
        inputs = _parse_inputs(args.input)
    except (CliInputError, FlowForgeError) as error:
        raise _as_input_error(error) from error

    database_path = getattr(args, "db", None)
    if database_path is None:
        service = _build_service()
        try:
            service.create_workflow(workflow)
        except (CliInputError, FlowForgeError) as error:
            raise _as_input_error(error) from error
        run = service.run_workflow(workflow.id, inputs)
    else:
        normalized_path = database_path.strip()
        if not normalized_path:
            raise CliInputError("--db must not be empty")
        with SQLiteStore(normalized_path) as store:
            service = _build_service(store)
            try:
                existing = store.workflows.get(workflow.id)
                if existing is None:
                    service.create_workflow(workflow)
                elif existing.to_dict() != workflow.to_dict():
                    service.update_workflow(workflow.id, workflow)
            except (CliInputError, FlowForgeError) as error:
                raise _as_input_error(error) from error
            run = service.run_workflow(workflow.id, inputs)
    _emit_json(run.to_dict(), stream=sys.stdout)
    return EXIT_OK if run.status == RunStatus.SUCCEEDED else EXIT_RUNTIME_ERROR


def _command_nodes(_args: argparse.Namespace) -> int:
    items = [spec.to_dict() for spec in node_catalog()]
    _emit_json({"items": items, "total": len(items)}, stream=sys.stdout)
    return EXIT_OK


def _read_serve_config() -> tuple[str, int, str | None, str]:
    host = os.environ.get("FLOWFORGE_HOST", "127.0.0.1").strip() or "127.0.0.1"
    raw_port = os.environ.get("FLOWFORGE_PORT", "8000").strip() or "8000"
    try:
        port = int(raw_port, 10)
    except ValueError as error:
        raise CliInputError("FLOWFORGE_PORT must be an integer") from error
    if port < 1 or port > 65535:
        raise CliInputError("FLOWFORGE_PORT must be between 1 and 65535")
    api_key = os.environ.get("FLOWFORGE_API_KEY") or None
    db_path = os.environ.get("FLOWFORGE_DB_PATH", ":memory:").strip() or ":memory:"
    return host, port, api_key, db_path


def _command_serve(_args: argparse.Namespace) -> int:
    host, port, api_key, db_path = _read_serve_config()
    try:
        with SQLiteStore(db_path) as store:
            application = create_wsgi_app(_build_service(store), api_key=api_key)
            server = make_server(host, port, application)
            _emit_json(
                {
                    "status": "listening",
                    "host": host,
                    "port": port,
                    "auth": "enabled" if api_key is not None else "disabled",
                    "database": db_path,
                },
                stream=sys.stdout,
            )
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                return EXIT_OK
            finally:
                server.server_close()
    except Exception as error:
        raise CliRuntimeError(
            f"Unable to serve FlowForge API: {_safe_message(error)}",
            code="SERVE_ERROR",
        ) from error
    return EXIT_OK


def _load_workflow_from_database(
    workflow_id: str,
    database_path: str,
) -> WorkflowDefinition:
    with SQLiteStore(database_path) as store:
        workflow = store.workflows.get(workflow_id)
    if workflow is None:
        raise NotFoundError("Workflow", workflow_id)
    return workflow


def _list_all_workflows(store: SQLiteStore) -> list[WorkflowDefinition]:
    workflows: list[WorkflowDefinition] = []
    offset = 0
    while offset < store.workflows.count():
        batch = store.workflows.list(limit=100, offset=offset)
        if not batch:
            break
        workflows.extend(batch)
        offset += len(batch)
    return workflows


def _command_export(args: argparse.Namespace) -> int:
    if sum(map(bool, (args.all, args.workflow_id, args.source))) != 1:
        raise CliInputError("export requires exactly one of SOURCE, --workflow-id, or --all")
    if (
        args.output
        and args.source
        and Path(args.source).is_file()
        and Path(args.output).resolve() == Path(args.source).resolve()
    ):
        raise CliInputError("Export output path must differ from the workflow file")
    database_path, database_configured = _configured_database(args)
    try:
        if args.all:
            with SQLiteStore(database_path) as store:
                workflows = _list_all_workflows(store)
                service = _build_service(store)
                for workflow in workflows:
                    service.validate_workflow(workflow)
            bundle = create_bundle(workflows)
        else:
            if args.workflow_id is not None:
                workflow = _load_workflow_from_database(
                    args.workflow_id, database_path
                )
            else:
                source_path = Path(args.source)
                if source_path.is_file() or source_path.suffix.lower() == ".json":
                    workflow = _load_workflow(args.source)
                elif database_configured:
                    workflow = _load_workflow_from_database(args.source, database_path)
                else:
                    workflow = _load_workflow(args.source)
            workflow = _build_service().validate_workflow(workflow)
            bundle = create_bundle((workflow,))
    except CliInputError:
        raise
    except FlowForgeError as error:
        if isinstance(error, (NotFoundError, PortabilityError)):
            raise
        raise _as_input_error(error, with_issue=True) from error

    if args.output in (None, "-"):
        sys.stdout.write(f"{bundle_to_json(bundle)}\n")
        sys.stdout.flush()
        return EXIT_OK
    write_bundle(bundle, args.output)
    _emit_json(
        {
            "exported": True,
            "format": bundle.format,
            "schema_version": bundle.schema_version,
            "workflow_count": len(bundle.workflows),
            "workflow_ids": [workflow.id for workflow in bundle.workflows],
            "output": str(Path(args.output)),
        },
        stream=sys.stdout,
    )
    return EXIT_OK


def _command_import(args: argparse.Namespace) -> int:
    if args.file and args.file_option:
        raise CliInputError("Specify the bundle path either positionally or via --file")
    bundle_path = args.file or args.file_option
    if not bundle_path:
        raise CliInputError("import requires a portability bundle path")
    try:
        bundle = read_bundle(bundle_path)
    except PortabilityError as error:
        raise _as_input_error(error, with_issue=True) from error

    database_path, _configured = _configured_database(args)
    results: list[dict[str, str]] = []
    conflicts: list[str] = []
    with SQLiteStore(database_path) as store:
        service = _build_service(store)
        try:
            for workflow in bundle.workflows:
                service.validate_workflow(workflow)
        except FlowForgeError as error:
            raise _as_input_error(error, with_issue=True) from error
        with store.transaction():
            for workflow in bundle.workflows:
                existing = store.workflows.get(workflow.id)
                if existing is None:
                    if not args.dry_run:
                        service.create_workflow(workflow)
                    status = "would_import" if args.dry_run else "imported"
                elif existing.to_dict() == workflow.to_dict():
                    status = "skipped"
                elif args.replace:
                    if not args.dry_run:
                        store.workflows.save(
                            workflow,
                            expected_version=store.workflows.get_version(workflow.id),
                        )
                    status = "would_replace" if args.dry_run else "replaced"
                else:
                    conflicts.append(workflow.id)
                    status = "conflict"
                results.append({"id": workflow.id, "status": status})
            if conflicts:
                raise CliRuntimeError(
                    "Workflow import conflicted with existing definitions",
                    code="IMPORT_CONFLICT",
                    details={"workflow_ids": conflicts},
                )
    _emit_json(
        {
            "format": bundle.format,
            "schema_version": bundle.schema_version,
            "database": database_path,
            "dry_run": bool(args.dry_run),
            "workflow_count": len(bundle.workflows),
            "imported": sum(item["status"] == "imported" for item in results),
            "replaced": sum(item["status"] == "replaced" for item in results),
            "skipped": sum(item["status"] == "skipped" for item in results),
            "planned_changes": sum(
                item["status"].startswith("would_") for item in results
            ),
            "conflicts": 0,
            "workflows": results,
        },
        stream=sys.stdout,
    )
    return EXIT_OK


def _check(
    name: str,
    status: str,
    message: str,
    **details: Any,
) -> dict[str, Any]:
    return {"name": name, "status": status, "message": message, "details": details}


def _directory_check(name: str, path: str | Path) -> dict[str, Any]:
    directory = Path(path).expanduser()
    try:
        exists = directory.exists()
        is_directory = exists and directory.is_dir()
        writable = is_directory and os.access(directory, os.W_OK | os.X_OK)
    except OSError as error:
        return _check(
            name,
            "error",
            f"Unable to inspect directory: {_safe_message(error)}",
            path=str(directory),
            exists=False,
            writable=False,
        )
    if not exists:
        return _check(
            name,
            "error",
            "Directory does not exist",
            path=str(directory),
            exists=False,
            writable=False,
        )
    if not is_directory:
        return _check(
            name,
            "error",
            "Path is not a directory",
            path=str(directory),
            exists=True,
            is_dir=False,
            writable=False,
        )
    if not writable:
        return _check(
            name,
            "error",
            "Directory is not writable",
            path=str(directory),
            exists=True,
            is_dir=True,
            writable=False,
        )
    return _check(
        name,
        "ok",
        "Directory is writable",
        path=str(directory),
        exists=True,
        is_dir=True,
        writable=True,
    )


def _database_directory_check(db_path: str) -> dict[str, Any]:
    if db_path == ":memory:":
        return _check(
            "directory.database",
            "ok",
            "Using an in-memory SQLite database",
            path=db_path,
            mode="memory",
            writable=True,
        )
    database_file = Path(db_path).expanduser()
    parent = database_file.parent if str(database_file.parent) else Path(".")
    check = _directory_check("directory.database", parent)
    if check["status"] != "ok":
        return check
    if database_file.exists() and (
        not database_file.is_file() or not os.access(database_file, os.W_OK)
    ):
        return _check(
            "directory.database",
            "error",
            "Database path is not a writable regular file",
            path=str(database_file),
            writable=False,
        )
    check["details"]["path"] = str(database_file)
    return check


def _python_version_check() -> dict[str, Any]:
    supported = sys.version_info[:3] >= MINIMUM_PYTHON
    current = platform.python_version()
    required = f"{MINIMUM_PYTHON[0]}.{MINIMUM_PYTHON[1]}"
    return _check(
        "python",
        "ok" if supported else "error",
        f"Python {current} {'satisfies' if supported else 'does not satisfy'} >= {required}",
        version=current,
        required=f">={required}",
        executable=sys.executable,
    )


def _configuration_check() -> dict[str, Any]:
    try:
        host, port, api_key, db_path = _read_serve_config()
    except CliInputError as error:
        return _check(
            "configuration",
            "error",
            _safe_message(error),
            error_code=error.code,
            **_error_details(error),
        )
    return _check(
        "configuration",
        "ok",
        "Environment configuration is valid",
        host=host,
        port=port,
        api_key_configured=api_key is not None,
        db_path=db_path,
    )


def _optional_dependencies_check() -> dict[str, Any]:
    packages = []
    for name, purpose in _OPTIONAL_DEPENDENCIES:
        try:
            available = importlib.util.find_spec(name) is not None
        except (ImportError, ValueError):
            available = False
        packages.append(
            {"name": name, "available": available, "required": False, "purpose": purpose}
        )
    available_count = sum(package["available"] for package in packages)
    return _check(
        "optional_dependencies",
        "ok",
        f"{available_count} of {len(packages)} optional packages available; core requires none",
        packages=packages,
    )


def _command_doctor(_args: argparse.Namespace) -> int:
    raw_db_path = os.environ.get("FLOWFORGE_DB_PATH", ":memory:").strip() or ":memory:"
    checks = [
        _python_version_check(),
        _directory_check("directory.cwd", Path.cwd()),
        _directory_check("directory.temp", tempfile.gettempdir()),
        _database_directory_check(raw_db_path),
        _configuration_check(),
        _optional_dependencies_check(),
    ]
    errors = [check for check in checks if check["status"] == "error"]
    _emit_json(
        {
            "status": "ok" if not errors else "error",
            "checks": checks,
            "summary": {
                "total": len(checks),
                "ok": len(checks) - len(errors),
                "error": len(errors),
            },
        },
        stream=sys.stdout,
    )
    if any(check["name"] == "configuration" for check in errors):
        return EXIT_INPUT_ERROR
    return EXIT_RUNTIME_ERROR if errors else EXIT_OK


def _list_runs(args: argparse.Namespace) -> int:
    database_path, _configured = _configured_database(args)
    with SQLiteStore(database_path) as store:
        page = _build_service(store).list_runs(
            workflow_id=args.workflow_id,
            status=args.status,
            limit=args.limit,
            offset=args.offset,
        )
    _emit_json(
        {
            "items": [run.to_dict() for run in page.items],
            "total": page.total,
            "limit": page.limit,
            "offset": page.offset,
            "has_more": page.has_more,
        },
        stream=sys.stdout,
    )
    return EXIT_OK


def _show_run(args: argparse.Namespace, run_id: str) -> int:
    if not run_id.strip():
        raise CliInputError("Run ID must not be empty")
    database_path, _configured = _configured_database(args)
    with SQLiteStore(database_path) as store:
        run = _build_service(store).get_run(run_id)
    _emit_json(run.to_dict(), stream=sys.stdout)
    return EXIT_OK


def _command_runs(args: argparse.Namespace) -> int:
    target, run_id = args.target, args.run_id
    if target in (None, "list"):
        if run_id is not None:
            raise CliInputError("Unexpected second positional argument for runs list")
        return _list_runs(args)
    if target == "show":
        if run_id is None:
            raise CliInputError("runs show requires a run ID")
        return _show_run(args, run_id)
    if run_id is not None:
        raise CliInputError("Unexpected positional argument for runs")
    return _show_run(args, target)


def _command_version(_args: argparse.Namespace) -> int:
    _emit_json(
        {
            "name": "flowforge",
            "version": __version__,
            "python_version": platform.python_version(),
        },
        stream=sys.stdout,
    )
    return EXIT_OK


def _add_common_options(parser: argparse.ArgumentParser, *, suppress: bool = False) -> None:
    default: bool | str = argparse.SUPPRESS if suppress else False
    parser.add_argument("--json", action="store_true", dest="json_output", default=default)
    parser.add_argument("--verbose", action="store_true", default=default)


def _subparser(
    subparsers: Any,
    name: str,
    help_text: str,
) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(name, help=help_text)
    _add_common_options(parser, suppress=True)
    return parser


_EDITOR_FORMATS = {
    "flowforge-editor",
    "flowforge-generic",
    "generic",
    "n8n",
    "n8n-workflow",
    "native",
}


def _editor_format_name(value: str) -> str:
    return value.strip().lower().replace("_", "-")


def _resolve_editor_output(args: argparse.Namespace) -> str | None:
    return (
        getattr(args, "output_option", None)
        or getattr(args, "out_path", None)
        or None
    )


def _resolve_editor_format(args: argparse.Namespace) -> str:
    option = getattr(args, "format_option", None)
    if option:
        return option
    positional = getattr(args, "format_args", None) or []
    if positional:
        return positional[0]
    return getattr(args, "format", None) or "native"


def _resolve_editor_import_args(args: argparse.Namespace) -> tuple[str, str]:
    values = list(getattr(args, "format_args", None) or [])
    format_name = getattr(args, "format_option", None) or None
    output = getattr(args, "output_option", None) or None
    if len(values) > 2:
        raise CliInputError("editor import accepts FORMAT and OUTPUT")
    if len(values) == 2:
        first, second = values
        if _editor_format_name(first) in _EDITOR_FORMATS or format_name:
            format_name = format_name or first
            output = output or second
        else:
            output = output or first
            format_name = format_name or second
    elif len(values) == 1:
        value = values[0]
        if _editor_format_name(value) in _EDITOR_FORMATS and not format_name:
            format_name = value
        elif output is None:
            output = value
        elif format_name is None:
            format_name = value
        else:
            raise CliInputError("editor import received too many positional values")
    if not format_name or not output:
        raise CliInputError("editor import requires FORMAT and output path")
    return format_name, output


def _command_editor(args: argparse.Namespace) -> int:
    writer = sys.stdout.write
    command = args.editor_command
    if command == "validate":
        return editor_validate(args.path, writer)
    if command == "compile":
        return editor_compile(args.path, writer)
    if command == "layout":
        output = _resolve_editor_output(args) or args.path
        return editor_layout(args.path, output, writer)
    if command == "export":
        return editor_export(args.path, _resolve_editor_format(args), writer)
    if command == "import":
        format_name, output = _resolve_editor_import_args(args)
        return editor_import(args.path, format_name, output, writer)
    if command == "stats":
        return editor_stats(args.path, writer)
    raise CliInputError(f"unknown editor subcommand: {command}")


def _build_parser() -> argparse.ArgumentParser:
    parser = _CliArgumentParser(
        prog="python -m flowforge.cli",
        description="Validate, run, export, inspect, or serve FlowForge workflows.",
    )
    _add_common_options(parser)
    parser.add_argument("--version", action="version", version=f"flowforge {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True)

    validate_parser = _subparser(subparsers, "validate", "validate a workflow file")
    validate_parser.add_argument("file", help="path to workflow JSON")
    validate_parser.set_defaults(handler=_command_validate)

    run_parser = _subparser(subparsers, "run", "execute a workflow JSON file")
    run_parser.add_argument("file", help="path to workflow JSON")
    run_parser.add_argument("--input", default="{}", help="workflow input JSON object")
    run_parser.add_argument("--db", help="persist workflow and run to SQLite")
    run_parser.set_defaults(handler=_command_run)

    nodes_parser = _subparser(subparsers, "nodes", "print the built-in node catalog")
    nodes_parser.set_defaults(handler=_command_nodes)

    export_parser = _subparser(subparsers, "export", "export workflows as a JSON bundle")
    export_parser.add_argument("source", nargs="?", help="workflow file or stored ID")
    export_parser.add_argument("--workflow-id", dest="workflow_id")
    export_parser.add_argument("--all", action="store_true")
    export_parser.add_argument("-o", "--output", help="bundle path; omit for stdout")
    export_parser.add_argument("--db", help="SQLite database path")
    export_parser.set_defaults(handler=_command_export)

    import_parser = _subparser(subparsers, "import", "import workflows from a JSON bundle")
    import_parser.add_argument("file", nargs="?", help="bundle JSON path")
    import_parser.add_argument("--file", dest="file_option", help="bundle JSON path")
    import_parser.add_argument("--db", help="SQLite database path")
    import_parser.add_argument("--replace", "--force", action="store_true", dest="replace")
    import_parser.add_argument("--dry-run", action="store_true")
    import_parser.set_defaults(handler=_command_import)

    editor_parser = _subparser(
        subparsers,
        "editor",
        "validate, compile, lay out, import, export, or inspect editor documents",
    )
    editor_commands = editor_parser.add_subparsers(dest="editor_command", required=True)

    editor_validate_parser = _subparser(
        editor_commands, "validate", "lint an editor document JSON file"
    )
    editor_validate_parser.add_argument("path", help="path to editor document JSON")
    editor_validate_parser.set_defaults(handler=_command_editor)

    editor_compile_parser = _subparser(
        editor_commands, "compile", "compile an editor document JSON file"
    )
    editor_compile_parser.add_argument("path", help="path to editor document JSON")
    editor_compile_parser.set_defaults(handler=_command_editor)

    editor_layout_parser = _subparser(
        editor_commands, "layout", "apply automatic layout and write the document"
    )
    editor_layout_parser.add_argument("path", help="path to editor document JSON")
    editor_layout_parser.add_argument("out_path", nargs="?", help="output document path")
    editor_layout_parser.add_argument("-o", "--output", "--out", dest="output_option")
    editor_layout_parser.set_defaults(handler=_command_editor)

    editor_export_parser = _subparser(
        editor_commands, "export", "export an editor document as JSON"
    )
    editor_export_parser.add_argument("path", help="path to editor document JSON")
    editor_export_parser.add_argument(
        "format_args", nargs="*", metavar="FORMAT", help="generic, n8n, or native"
    )
    editor_export_parser.add_argument(
        "-f", "--format", dest="format_option", help="generic, n8n, or native"
    )
    editor_export_parser.set_defaults(handler=_command_editor)

    editor_import_parser = _subparser(
        editor_commands, "import", "import a JSON payload as an editor document"
    )
    editor_import_parser.add_argument("path", help="path to interchange JSON input")
    editor_import_parser.add_argument(
        "format_args", nargs="*", metavar="FORMAT_OR_OUTPUT"
    )
    editor_import_parser.add_argument("-o", "--output", "--out", dest="output_option")
    editor_import_parser.add_argument(
        "-f", "--format", dest="format_option", help="generic, n8n, or native"
    )
    editor_import_parser.set_defaults(handler=_command_editor)

    editor_stats_parser = _subparser(
        editor_commands, "stats", "print editor document counts and bounds"
    )
    editor_stats_parser.add_argument("path", help="path to editor document JSON")
    editor_stats_parser.set_defaults(handler=_command_editor)

    doctor_parser = _subparser(subparsers, "doctor", "run environment self-checks")
    doctor_parser.set_defaults(handler=_command_doctor)

    runs_parser = _subparser(subparsers, "runs", "list or inspect persisted runs")
    runs_parser.add_argument("target", nargs="?", metavar="[list|show|RUN_ID]")
    runs_parser.add_argument("run_id", nargs="?", help="run ID with 'show'")
    runs_parser.add_argument("--workflow-id", dest="workflow_id")
    runs_parser.add_argument("--status")
    runs_parser.add_argument("--limit", type=int, default=50)
    runs_parser.add_argument("--offset", type=int, default=0)
    runs_parser.add_argument("--db", help="SQLite database path")
    runs_parser.set_defaults(handler=_command_runs)

    serve_parser = _subparser(subparsers, "serve", "serve the WSGI API")
    serve_parser.set_defaults(handler=_command_serve)

    version_parser = _subparser(subparsers, "version", "print version information")
    version_parser.set_defaults(handler=_command_version)
    return parser


def _exit_code_for_error(error: BaseException) -> int:
    if isinstance(
        error,
        (
            BadRequestError,
            AppValidationError,
            DomainValidationError,
            PortabilityFormatError,
            PortabilityLimitError,
        ),
    ):
        return EXIT_INPUT_ERROR
    if isinstance(error, PortabilityIOError):
        details = getattr(error, "details", {})
        return (
            EXIT_INPUT_ERROR
            if isinstance(details, Mapping) and details.get("operation") == "read"
            else EXIT_RUNTIME_ERROR
        )
    return EXIT_RUNTIME_ERROR


def _report_error(
    error: BaseException,
    *,
    code: str,
    exit_code: int,
    verbose: bool,
    issues: Sequence[Mapping[str, Any]] | None = None,
    stream: TextIO | None = None,
) -> int:
    _emit_error(
        code,
        _safe_message(error),
        details=_error_details(error),
        issues=issues,
        traceback_text=_format_traceback(error) if verbose else None,
        stream=stream,
    )
    return exit_code


def _is_editor_invocation(arguments: Sequence[str]) -> bool:
    for argument in arguments:
        if not argument.startswith("-"):
            return argument == "editor"
    return False


def main(argv: Sequence[str] | None = None) -> int:
    raw_arguments = list(sys.argv[1:] if argv is None else argv)
    verbose = "--verbose" in raw_arguments
    try:
        args = _build_parser().parse_args(raw_arguments)
        verbose = bool(getattr(args, "verbose", verbose))
        return int(args.handler(args))
    except _ParserExit as exc:
        return exc.status
    except KeyboardInterrupt:
        _emit_error("INTERRUPTED", "Operation interrupted")
        return EXIT_INTERRUPTED
    except CliInputError as error:
        return _report_error(
            error,
            code=error.code,
            exit_code=EXIT_INPUT_ERROR,
            verbose=verbose,
            issues=error.issues or None,
            stream=sys.stdout if _is_editor_invocation(raw_arguments) else None,
        )
    except CliRuntimeError as error:
        return _report_error(
            error,
            code=error.code,
            exit_code=EXIT_RUNTIME_ERROR,
            verbose=verbose,
        )
    except FlowForgeError as error:
        return _report_error(
            error,
            code=str(getattr(error, "code", "CLI_RUNTIME_ERROR")),
            exit_code=_exit_code_for_error(error),
            verbose=verbose,
        )
    except OSError as error:
        return _report_error(
            error,
            code="CLI_IO_ERROR",
            exit_code=EXIT_RUNTIME_ERROR,
            verbose=verbose,
        )
    except Exception as error:
        return _report_error(
            error,
            code="CLI_RUNTIME_ERROR",
            exit_code=EXIT_RUNTIME_ERROR,
            verbose=verbose,
        )


if __name__ == "__main__":
    raise SystemExit(main())
