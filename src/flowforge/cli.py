"""Command-line interface for validating and running FlowForge workflows."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any, TextIO
from wsgiref.simple_server import make_server

from .app import WorkflowService, create_wsgi_app
from .domain import RunStatus
from .domain.errors import FlowForgeError
from .domain.models import WorkflowDefinition
from .engine import HandlerRegistry, WorkflowRunner
from .nodes import node_catalog, register_builtin_nodes
from .persistence import (
    InMemoryRunRepository,
    InMemoryWorkflowRepository,
    SQLiteStore,
)

EXIT_OK = 0
EXIT_RUNTIME_ERROR = 1
EXIT_INPUT_ERROR = 2


class CliInputError(ValueError):
    """Input or configuration error that should exit with status 2."""

    code = "CLI_INPUT_ERROR"


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"Invalid JSON constant: {value}")


def _emit_json(payload: Any, *, stream: TextIO) -> None:
    stream.write(
        json.dumps(
            payload,
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        )
    )
    stream.write("\n")
    stream.flush()


def _emit_error(
    code: str,
    message: str,
    *,
    details: dict[str, Any] | None = None,
) -> None:
    _emit_json(
        {
            "error": {
                "code": code,
                "message": message,
                "details": {} if details is None else details,
            }
        },
        stream=sys.stderr,
    )


def _load_json_file(path: str) -> Any:
    file_path = Path(path)
    try:
        text = file_path.read_text(encoding="utf-8")
    except OSError as error:
        raise CliInputError(f"Unable to read workflow file: {error}") from error
    try:
        return json.loads(text, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError) as error:
        raise CliInputError(f"Workflow file contains invalid JSON: {error}") from error


def _load_workflow(path: str) -> WorkflowDefinition:
    payload = _load_json_file(path)
    if not isinstance(payload, dict):
        raise CliInputError("Workflow JSON must be an object")
    return WorkflowDefinition.from_dict(payload)


def _builtin_registry() -> HandlerRegistry:
    return register_builtin_nodes(HandlerRegistry())


def _validate_with_registry(
    workflow: WorkflowDefinition,
    registry: HandlerRegistry,
) -> None:
    workflow.validate()
    for node in workflow.nodes:
        registry.get_for_node(node)


def _command_validate(args: argparse.Namespace) -> int:
    try:
        workflow = _load_workflow(args.file)
        _validate_with_registry(workflow, _builtin_registry())
    except (CliInputError, FlowForgeError) as error:
        _emit_error(
            getattr(error, "code", "INVALID_WORKFLOW"),
            str(error),
            details=dict(getattr(error, "details", {})),
        )
        return EXIT_INPUT_ERROR
    _emit_json(
        {
            "valid": True,
            "workflow_id": workflow.id,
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
        try:
            inputs = json.loads(
                args.input,
                parse_constant=_reject_json_constant,
            )
        except (json.JSONDecodeError, ValueError) as error:
            raise CliInputError(f"--input contains invalid JSON: {error}") from error
        if not isinstance(inputs, dict):
            raise CliInputError("--input must be a JSON object")
        registry = _builtin_registry()
        _validate_with_registry(workflow, registry)
        runner = WorkflowRunner(registry)
        service = WorkflowService(
            InMemoryWorkflowRepository(),
            runner,
            registry,
            run_repository=InMemoryRunRepository(),
        )
        service.create_workflow(workflow)
        run = service.run_workflow(workflow.id, inputs)
    except (CliInputError, FlowForgeError) as error:
        _emit_error(
            getattr(error, "code", "INVALID_WORKFLOW"),
            str(error),
            details=dict(getattr(error, "details", {})),
        )
        return EXIT_INPUT_ERROR

    _emit_json(run.to_dict(), stream=sys.stdout)
    if run.status != RunStatus.SUCCEEDED:
        return EXIT_RUNTIME_ERROR
    return EXIT_OK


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
    try:
        host, port, api_key, db_path = _read_serve_config()
    except CliInputError as error:
        _emit_error(error.code, str(error))
        return EXIT_INPUT_ERROR

    registry = _builtin_registry()
    runner = WorkflowRunner(registry)
    try:
        with SQLiteStore(db_path) as store:
            service = WorkflowService(store, runner, registry)
            application = create_wsgi_app(service, api_key=api_key)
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
        _emit_error("SERVE_ERROR", str(error))
        return EXIT_RUNTIME_ERROR
    return EXIT_OK


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m flowforge.cli",
        description="Validate, run, inspect, or serve FlowForge workflows.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    validate_parser = subparsers.add_parser(
        "validate",
        help="validate a workflow JSON file",
    )
    validate_parser.add_argument("file", help="path to workflow JSON")
    validate_parser.set_defaults(handler=_command_validate)

    run_parser = subparsers.add_parser(
        "run",
        help="execute a workflow JSON file with in-memory storage",
    )
    run_parser.add_argument("file", help="path to workflow JSON")
    run_parser.add_argument(
        "--input",
        default="{}",
        help="workflow input as a JSON object",
    )
    run_parser.set_defaults(handler=_command_run)

    nodes_parser = subparsers.add_parser(
        "nodes",
        help="print the built-in node catalog",
    )
    nodes_parser.set_defaults(handler=_command_nodes)

    serve_parser = subparsers.add_parser(
        "serve",
        help="serve the WSGI API using FLOWFORGE_HOST/PORT/API_KEY/DB_PATH",
    )
    serve_parser.set_defaults(handler=_command_serve)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
