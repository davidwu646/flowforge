"""Unit tests for the FlowForge plugin author CLI."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from flowforge.plugins import cli
from flowforge.plugins.authoring import (
    format_lint_report,
    lint_manifest,
    scaffold_manifest,
)
from flowforge.plugins.integrity import compute_digest
from flowforge.plugins.signing import sign_manifest


SIGNING_KEY = "flowforge-test-signing-key-0123456789abcdef0123456789abcdef"
WRONG_KEY = "flowforge-other-signing-key-fedcba9876543210fedcba9876543210"
KEY_ENV = "FLOWFORGE_TEST_SIGNING_KEY"

VALID_MANIFEST: dict[str, object] = {
    "name": "sample-plugin",
    "version": "1.2.3",
    "description": "A sample plugin used by CLI tests.",
}

INVALID_MANIFEST: dict[str, object] = {
    "name": "Not Valid!",
    "version": "not-semver",
    "description": "",
}


class PluginCliTests(unittest.TestCase):
    """Exercise every plugin CLI subcommand and error path."""

    def setUp(self) -> None:
        """Create an isolated temporary directory for each test."""
        temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        self.temp_dir = Path(temporary_directory.name)
        self.manifest_path = self.write_json("manifest.json", VALID_MANIFEST)

    def write_json(self, filename: str, payload: object) -> str:
        """Write a JSON payload to a temporary file and return its path."""
        path = self.temp_dir / filename
        path.write_text(json.dumps(payload), encoding="utf-8")
        return str(path)

    def write_bytes(self, filename: str, content: bytes) -> str:
        """Write raw bytes to a temporary file and return its path."""
        path = self.temp_dir / filename
        path.write_bytes(content)
        return str(path)

    def run_cli(
        self,
        argv: Sequence[str] | None,
        env: Mapping[str, str] | None = None,
    ) -> tuple[int, str, str]:
        """Run the CLI while capturing output and isolating environment data."""
        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch.dict(os.environ, dict(env or {}), clear=True):
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = cli.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def run_cli_expecting_exit(
        self,
        argv: Sequence[str],
        env: Mapping[str, str] | None = None,
    ) -> tuple[int, str, str]:
        """Run the CLI and capture an argparse system exit."""
        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch.dict(os.environ, dict(env or {}), clear=True):
            with redirect_stdout(stdout), redirect_stderr(stderr):
                with self.assertRaises(SystemExit) as context:
                    cli.main(argv)
        self.assertIsInstance(context.exception.code, int)
        return int(context.exception.code), stdout.getvalue(), stderr.getvalue()

    def test_lint_valid_manifest_returns_zero(self) -> None:
        """A valid manifest exits successfully."""
        code, _, _ = self.run_cli(["lint", self.manifest_path])
        self.assertEqual(code, 0)

    def test_lint_valid_manifest_prints_formatted_report(self) -> None:
        """Lint output matches the authoring report formatter."""
        _, stdout, _ = self.run_cli(["lint", self.manifest_path])
        expected = format_lint_report(lint_manifest(VALID_MANIFEST))
        self.assertEqual(stdout.strip(), expected.strip())

    def test_lint_valid_manifest_writes_no_stderr(self) -> None:
        """Successful linting does not write errors to stderr."""
        _, _, stderr = self.run_cli(["lint", self.manifest_path])
        self.assertEqual(stderr, "")

    def test_lint_invalid_manifest_returns_one(self) -> None:
        """A manifest with lint errors exits with status one."""
        path = self.write_json("invalid.json", INVALID_MANIFEST)
        code, _, _ = self.run_cli(["lint", path])
        self.assertEqual(code, 1)

    def test_lint_invalid_manifest_reports_errors(self) -> None:
        """Lint errors are printed to stdout rather than stderr."""
        path = self.write_json("invalid.json", INVALID_MANIFEST)
        code, stdout, stderr = self.run_cli(["lint", path])
        self.assertEqual(code, 1)
        self.assertIn("error", stdout.lower())
        self.assertEqual(stderr, "")

    def test_lint_missing_file_returns_two(self) -> None:
        """A missing manifest is reported to stderr with status two."""
        missing = str(self.temp_dir / "missing.json")
        code, stdout, stderr = self.run_cli(["lint", missing])
        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertIn("not found", stderr.lower())

    def test_lint_invalid_json_returns_two(self) -> None:
        """Malformed JSON is reported to stderr with status two."""
        path = self.temp_dir / "broken.json"
        path.write_text("{not valid json", encoding="utf-8")
        code, stdout, stderr = self.run_cli(["lint", str(path)])
        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertIn("invalid json", stderr.lower())

    def test_lint_non_object_json_returns_two(self) -> None:
        """A JSON value other than an object is rejected with status two."""
        path = self.write_json("array.json", ["not", "a", "manifest"])
        code, stdout, stderr = self.run_cli(["lint", path])
        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertIn("json object", stderr.lower())

    def test_lint_invalid_utf8_returns_two(self) -> None:
        """Undecodable manifest bytes are rejected with status two."""
        path = self.write_bytes("latin1.json", b'{"name": "\xff"}')
        code, stdout, stderr = self.run_cli(["lint", path])
        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertIn("utf-8", stderr.lower())

    def test_digest_prints_canonical_digest(self) -> None:
        """The digest command prints the canonical SHA-256 digest."""
        code, stdout, stderr = self.run_cli(["digest", self.manifest_path])
        self.assertEqual(code, 0)
        self.assertEqual(stdout, f"{compute_digest(VALID_MANIFEST)}\n")
        self.assertEqual(stderr, "")

    def test_digest_missing_file_returns_two(self) -> None:
        """The digest command reports a missing manifest with status two."""
        missing = str(self.temp_dir / "missing.json")
        code, stdout, stderr = self.run_cli(["digest", missing])
        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertIn("not found", stderr.lower())

    def test_digest_invalid_json_returns_two(self) -> None:
        """The digest command rejects malformed JSON with status two."""
        path = self.temp_dir / "broken.json"
        path.write_text("[", encoding="utf-8")
        code, stdout, stderr = self.run_cli(["digest", str(path)])
        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertIn("invalid json", stderr.lower())

    def test_digest_non_object_json_returns_two(self) -> None:
        """The digest command rejects non-object manifests."""
        path = self.write_json("scalar.json", "manifest")
        code, stdout, stderr = self.run_cli(["digest", path])
        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertIn("json object", stderr.lower())

    def test_sign_prints_expected_signature(self) -> None:
        """Signing prints the exact versioned HMAC signature."""
        key_bytes = SIGNING_KEY.encode("utf-8")
        expected = sign_manifest(VALID_MANIFEST, key_bytes)
        code, stdout, stderr = self.run_cli(
            ["sign", self.manifest_path, "--key-env", KEY_ENV],
            {KEY_ENV: SIGNING_KEY},
        )
        self.assertEqual(code, 0)
        self.assertEqual(stdout, f"{expected}\n")
        self.assertEqual(stderr, "")

    def test_sign_does_not_echo_key(self) -> None:
        """The signing key never appears in command output."""
        _, stdout, stderr = self.run_cli(
            ["sign", self.manifest_path, "--key-env", KEY_ENV],
            {KEY_ENV: SIGNING_KEY},
        )
        self.assertNotIn(SIGNING_KEY, stdout)
        self.assertNotIn(SIGNING_KEY, stderr)

    def test_sign_output_is_verifiable(self) -> None:
        """The signature printed by sign verifies through the verify command."""
        _, sign_stdout, _ = self.run_cli(
            ["sign", self.manifest_path, "--key-env", KEY_ENV],
            {KEY_ENV: SIGNING_KEY},
        )
        signature = sign_stdout.strip()
        env = {KEY_ENV: SIGNING_KEY}
        code, stdout, stderr = self.run_cli(
            [
                "verify",
                self.manifest_path,
                "--signature",
                signature,
                "--key-env",
                KEY_ENV,
            ],
            env,
        )
        self.assertEqual(code, 0)
        self.assertEqual(stdout, "")
        self.assertEqual(stderr, "")

    def test_sign_missing_key_environment_returns_two(self) -> None:
        """A missing key environment variable is an invocation error."""
        code, stdout, stderr = self.run_cli(
            ["sign", self.manifest_path, "--key-env", KEY_ENV]
        )
        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertIn(KEY_ENV, stderr)
        self.assertIn("not set", stderr.lower())

    def test_sign_empty_key_returns_two(self) -> None:
        """An empty signing key is rejected without printing a signature."""
        code, stdout, stderr = self.run_cli(
            ["sign", self.manifest_path, "--key-env", KEY_ENV],
            {KEY_ENV: ""},
        )
        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertIn("signing key", stderr.lower())

    def test_sign_short_key_returns_two_without_echo(self) -> None:
        """A too-short key is rejected and never echoed."""
        short_key = "tiny-key"
        code, stdout, stderr = self.run_cli(
            ["sign", self.manifest_path, "--key-env", KEY_ENV],
            {KEY_ENV: short_key},
        )
        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertIn("signing key", stderr.lower())
        self.assertNotIn(short_key, stderr)

    def test_sign_missing_manifest_returns_two(self) -> None:
        """Signing fails before key use when the manifest is missing."""
        missing = str(self.temp_dir / "missing.json")
        code, stdout, stderr = self.run_cli(
            ["sign", missing, "--key-env", KEY_ENV],
            {KEY_ENV: SIGNING_KEY},
        )
        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertIn("not found", stderr.lower())
        self.assertNotIn(SIGNING_KEY, stderr)

    def test_sign_invalid_json_returns_two(self) -> None:
        """Signing fails before key use when manifest JSON is invalid."""
        path = self.temp_dir / "broken.json"
        path.write_text("{broken", encoding="utf-8")
        code, stdout, stderr = self.run_cli(
            ["sign", str(path), "--key-env", KEY_ENV],
            {KEY_ENV: SIGNING_KEY},
        )
        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertIn("invalid json", stderr.lower())

    def test_verify_valid_signature_returns_zero(self) -> None:
        """A valid signature verifies with status zero."""
        signature = sign_manifest(VALID_MANIFEST, SIGNING_KEY.encode("utf-8"))
        code, _, _ = self.run_cli(
            [
                "verify",
                self.manifest_path,
                "--signature",
                signature,
                "--key-env",
                KEY_ENV,
            ],
            {KEY_ENV: SIGNING_KEY},
        )
        self.assertEqual(code, 0)

    def test_verify_valid_signature_has_no_output(self) -> None:
        """Successful verification stays quiet on stdout and stderr."""
        signature = sign_manifest(VALID_MANIFEST, SIGNING_KEY.encode("utf-8"))
        _, stdout, stderr = self.run_cli(
            [
                "verify",
                self.manifest_path,
                "--signature",
                signature,
                "--key-env",
                KEY_ENV,
            ],
            {KEY_ENV: SIGNING_KEY},
        )
        self.assertEqual(stdout, "")
        self.assertEqual(stderr, "")

    def test_verify_invalid_signature_returns_one(self) -> None:
        """A well-formed but incorrect signature fails with status one."""
        signature = "v1:" + ("0" * 64)
        code, stdout, stderr = self.run_cli(
            [
                "verify",
                self.manifest_path,
                "--signature",
                signature,
                "--key-env",
                KEY_ENV,
            ],
            {KEY_ENV: SIGNING_KEY},
        )
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        self.assertIn("failed", stderr.lower())

    def test_verify_malformed_signature_returns_one(self) -> None:
        """A malformed signature is treated as a verification failure."""
        code, stdout, stderr = self.run_cli(
            [
                "verify",
                self.manifest_path,
                "--signature",
                "not-a-signature",
                "--key-env",
                KEY_ENV,
            ],
            {KEY_ENV: SIGNING_KEY},
        )
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        self.assertIn("failed", stderr.lower())

    def test_verify_tampered_manifest_returns_one(self) -> None:
        """Changing the manifest after signing invalidates the signature."""
        signature = sign_manifest(VALID_MANIFEST, SIGNING_KEY.encode("utf-8"))
        tampered = {**VALID_MANIFEST, "description": "A tampered description."}
        path = self.write_json("tampered.json", tampered)
        code, _, _ = self.run_cli(
            [
                "verify",
                path,
                "--signature",
                signature,
                "--key-env",
                KEY_ENV,
            ],
            {KEY_ENV: SIGNING_KEY},
        )
        self.assertEqual(code, 1)

    def test_verify_wrong_key_returns_one(self) -> None:
        """Verification with a different key fails with status one."""
        signature = sign_manifest(VALID_MANIFEST, SIGNING_KEY.encode("utf-8"))
        code, _, _ = self.run_cli(
            [
                "verify",
                self.manifest_path,
                "--signature",
                signature,
                "--key-env",
                KEY_ENV,
            ],
            {KEY_ENV: WRONG_KEY},
        )
        self.assertEqual(code, 1)

    def test_verify_missing_key_environment_returns_two(self) -> None:
        """Verification without its key environment variable returns two."""
        signature = sign_manifest(VALID_MANIFEST, SIGNING_KEY.encode("utf-8"))
        code, stdout, stderr = self.run_cli(
            [
                "verify",
                self.manifest_path,
                "--signature",
                signature,
                "--key-env",
                KEY_ENV,
            ]
        )
        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertIn(KEY_ENV, stderr)

    def test_verify_empty_key_returns_one(self) -> None:
        """An empty verification key is a failed verification."""
        signature = sign_manifest(VALID_MANIFEST, SIGNING_KEY.encode("utf-8"))
        code, stdout, stderr = self.run_cli(
            [
                "verify",
                self.manifest_path,
                "--signature",
                signature,
                "--key-env",
                KEY_ENV,
            ],
            {KEY_ENV: ""},
        )
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        self.assertIn("failed", stderr.lower())

    def test_verify_missing_manifest_returns_two(self) -> None:
        """Verification reports a missing manifest with status two."""
        missing = str(self.temp_dir / "missing.json")
        code, stdout, stderr = self.run_cli(
            [
                "verify",
                missing,
                "--signature",
                "v1:" + ("0" * 64),
                "--key-env",
                KEY_ENV,
            ],
            {KEY_ENV: SIGNING_KEY},
        )
        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertIn("not found", stderr.lower())

    def test_verify_invalid_json_returns_two(self) -> None:
        """Verification reports malformed manifest JSON with status two."""
        path = self.temp_dir / "broken.json"
        path.write_text("[", encoding="utf-8")
        code, stdout, stderr = self.run_cli(
            [
                "verify",
                str(path),
                "--signature",
                "v1:" + ("0" * 64),
                "--key-env",
                KEY_ENV,
            ],
            {KEY_ENV: SIGNING_KEY},
        )
        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertIn("invalid json", stderr.lower())

    def test_scaffold_prints_expected_manifest_json(self) -> None:
        """Scaffold prints the generated manifest as parseable JSON."""
        name = "sample-plugin"
        description = "A generated sample plugin."
        code, stdout, stderr = self.run_cli(
            ["scaffold", name, "--description", description]
        )
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(
            json.loads(stdout),
            scaffold_manifest(name, description),
        )

    def test_scaffold_uses_provided_name_and_description(self) -> None:
        """Scaffold preserves the provided plugin name and description."""
        name = "csv-cleaner"
        description = "Clean malformed rows from CSV files."
        _, stdout, _ = self.run_cli(
            ["scaffold", name, "--description", description]
        )
        manifest = json.loads(stdout)
        self.assertEqual(manifest["name"], name)
        self.assertEqual(manifest["description"], description)

    def test_scaffold_requires_description(self) -> None:
        """Scaffold rejects a missing description through argparse."""
        code, stdout, stderr = self.run_cli_expecting_exit(["scaffold", "sample-plugin"])
        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertIn("--description", stderr)

    def test_unknown_subcommand_exits_with_two(self) -> None:
        """An unknown subcommand is rejected by argparse."""
        code, stdout, stderr = self.run_cli_expecting_exit(["unknown"])
        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertIn("invalid choice", stderr.lower())

    def test_main_reads_sys_argv_when_argv_is_none(self) -> None:
        """Omitting argv makes main read the process argument vector."""
        argv = ["flowforge-plugin", "digest", self.manifest_path]
        with patch.object(sys, "argv", argv):
            code, stdout, stderr = self.run_cli(None)
        self.assertEqual(code, 0)
        self.assertEqual(stdout, f"{compute_digest(VALID_MANIFEST)}\n")
        self.assertEqual(stderr, "")


if __name__ == "__main__":
    unittest.main()
