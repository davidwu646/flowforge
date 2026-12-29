"""Command-line tools for authoring FlowForge plugin manifests."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Sequence

from .authoring import format_lint_report, lint_manifest, scaffold_manifest
from .integrity import IntegrityError, compute_digest
from .signing import SigningError, sign_manifest, verify_signature


class _ManifestFileError(ValueError):
    """Raised when a manifest file cannot be loaded as a JSON object."""


class _KeyEnvironmentError(ValueError):
    """Raised when the signing key environment variable is unavailable."""


def _print_error(message: str) -> None:
    """Write a user-facing error message to standard error.

    Args:
        message: Error text to display.
    """
    print(f"error: {message}", file=sys.stderr)


def _load_manifest(path: str) -> dict[str, Any]:
    """Load a plugin manifest from a UTF-8 JSON file.

    Args:
        path: Filesystem path to the manifest JSON document.

    Returns:
        The decoded manifest dictionary.

    Raises:
        _ManifestFileError: If the file is missing, unreadable, contains
            invalid JSON, or does not contain a JSON object.
    """
    manifest_path = Path(path)
    try:
        with manifest_path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except FileNotFoundError as exc:
        raise _ManifestFileError(f"manifest file not found: {path}") from exc
    except UnicodeDecodeError as exc:
        raise _ManifestFileError(
            f"manifest file is not valid UTF-8: {path}"
        ) from exc
    except json.JSONDecodeError as exc:
        raise _ManifestFileError(
            f"invalid JSON in {path}: {exc.msg} "
            f"(line {exc.lineno}, column {exc.colno})"
        ) from exc
    except OSError as exc:
        detail = exc.strerror or str(exc)
        raise _ManifestFileError(
            f"cannot read manifest file {path}: {detail}"
        ) from exc

    if not isinstance(payload, dict):
        raise _ManifestFileError(f"manifest must be a JSON object: {path}")
    return payload


def _read_key_from_env(variable: str) -> bytes:
    """Read a signing key from an environment variable as UTF-8 bytes.

    Args:
        variable: Name of the environment variable containing the key.

    Returns:
        The environment value encoded as UTF-8 bytes.

    Raises:
        _KeyEnvironmentError: If the environment variable is not set.
    """
    value = os.environ.get(variable)
    if value is None:
        raise _KeyEnvironmentError(
            f"environment variable {variable!r} is not set"
        )
    return value.encode("utf-8")


def _handle_lint(args: argparse.Namespace) -> int:
    """Lint a manifest file and print its formatted report.

    Args:
        args: Parsed command-line arguments.

    Returns:
        ``1`` when linting reports errors, otherwise ``0``.
    """
    manifest = _load_manifest(args.manifest)
    report = lint_manifest(manifest)
    print(format_lint_report(report))
    return 1 if report.errors else 0


def _handle_digest(args: argparse.Namespace) -> int:
    """Print the canonical digest of a manifest file.

    Args:
        args: Parsed command-line arguments.

    Returns:
        ``0`` on success, or ``2`` when the digest cannot be computed.
    """
    manifest = _load_manifest(args.manifest)
    try:
        digest = compute_digest(manifest)
    except IntegrityError as exc:
        _print_error(f"cannot compute manifest digest: {exc}")
        return 2
    print(digest)
    return 0


def _handle_sign(args: argparse.Namespace) -> int:
    """Sign a manifest with a key read from an environment variable.

    Args:
        args: Parsed command-line arguments.

    Returns:
        ``0`` on success, or ``2`` when the signing key is invalid.
    """
    manifest = _load_manifest(args.manifest)
    key = _read_key_from_env(args.key_env)
    try:
        signature = sign_manifest(manifest, key)
    except SigningError:
        _print_error(
            f"invalid signing key in environment variable {args.key_env!r}"
        )
        return 2
    print(signature)
    return 0


def _handle_verify(args: argparse.Namespace) -> int:
    """Verify a manifest signature with a key from the environment.

    Args:
        args: Parsed command-line arguments.

    Returns:
        ``0`` for a valid signature, otherwise ``1``.
    """
    manifest = _load_manifest(args.manifest)
    key = _read_key_from_env(args.key_env)
    try:
        is_valid = verify_signature(manifest, args.signature, key)
    except SigningError:
        is_valid = False
    if is_valid:
        return 0
    _print_error("signature verification failed")
    return 1


def _handle_scaffold(args: argparse.Namespace) -> int:
    """Print a starter manifest generated for a plugin author.

    Args:
        args: Parsed command-line arguments.

    Returns:
        ``0`` on success, or ``2`` when scaffolding fails.
    """
    try:
        manifest = scaffold_manifest(args.name, args.description)
    except ValueError as exc:
        _print_error(f"cannot scaffold manifest: {exc}")
        return 2
    print(json.dumps(manifest, indent=2))
    return 0


def _build_parser() -> argparse.ArgumentParser:
    """Build the plugin author command-line argument parser.

    Returns:
        A configured argument parser with all authoring subcommands.
    """
    parser = argparse.ArgumentParser(
        prog="flowforge-plugin",
        description=(
            "Author, inspect, sign, and verify FlowForge plugin manifests."
        ),
    )
    subparsers = parser.add_subparsers(
        dest="command",
        required=True,
        help="Available plugin authoring commands.",
    )

    lint_parser = subparsers.add_parser(
        "lint",
        help="lint a plugin manifest",
    )
    lint_parser.add_argument(
        "manifest",
        help="path to the plugin manifest JSON file",
    )
    lint_parser.set_defaults(handler=_handle_lint)

    digest_parser = subparsers.add_parser(
        "digest",
        help="print a plugin manifest's canonical digest",
    )
    digest_parser.add_argument(
        "manifest",
        help="path to the plugin manifest JSON file",
    )
    digest_parser.set_defaults(handler=_handle_digest)

    sign_parser = subparsers.add_parser(
        "sign",
        help="sign a plugin manifest",
    )
    sign_parser.add_argument(
        "manifest",
        help="path to the plugin manifest JSON file",
    )
    sign_parser.add_argument(
        "--key-env",
        required=True,
        metavar="VAR",
        help="environment variable containing the signing key",
    )
    sign_parser.set_defaults(handler=_handle_sign)

    verify_parser = subparsers.add_parser(
        "verify",
        help="verify a plugin manifest signature",
    )
    verify_parser.add_argument(
        "manifest",
        help="path to the plugin manifest JSON file",
    )
    verify_parser.add_argument(
        "--signature",
        required=True,
        metavar="SIG",
        help="signature to verify",
    )
    verify_parser.add_argument(
        "--key-env",
        required=True,
        metavar="VAR",
        help="environment variable containing the signing key",
    )
    verify_parser.set_defaults(handler=_handle_verify)

    scaffold_parser = subparsers.add_parser(
        "scaffold",
        help="print a starter plugin manifest",
    )
    scaffold_parser.add_argument(
        "name",
        help="lowercase hyphenated plugin name",
    )
    scaffold_parser.add_argument(
        "--description",
        required=True,
        metavar="TEXT",
        help="human-readable plugin description",
    )
    scaffold_parser.set_defaults(handler=_handle_scaffold)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the FlowForge plugin author command-line interface.

    Args:
        argv: Optional argument vector excluding the program name. When
            omitted, arguments are read from :data:`sys.argv`.

    Returns:
        ``0`` on success, ``1`` for lint or verification failures, and ``2``
        for manifest loading, environment, or digest failures.
    """
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except (_ManifestFileError, _KeyEnvironmentError) as exc:
        _print_error(str(exc))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
