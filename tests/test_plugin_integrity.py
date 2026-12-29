"""Tests for plugin manifest and package integrity helpers."""

from __future__ import annotations

import math
import unittest

from flowforge.plugins.integrity import (
    IntegrityError,
    IntegrityReport,
    canonical_json,
    canonical_json_bytes,
    canonical_json_dumps,
    compute_digest,
    compute_file_set_digest,
    compute_files_digest,
    verify_digest,
    verify_file_set_digest,
    verify_files_digest,
)


class CanonicalJsonTests(unittest.TestCase):
    def setUp(self) -> None:
        self.manifest = {
            "name": "sample-plugin",
            "version": "1.2.3",
            "description": "示例插件",
            "capabilities": ["network", "filesystem"],
            "enabled": True,
            "count": 2,
            "extra": {"z": None, "a": 1.5},
        }

    def test_canonical_json_sorts_keys(self) -> None:
        result = canonical_json_dumps(self.manifest)
        self.assertTrue(result.startswith('{"capabilities":'))
        self.assertLess(result.index('"capabilities"'), result.index('"count"'))
        self.assertLess(result.index('"count"'), result.index('"description"'))

    def test_canonical_json_uses_compact_separators(self) -> None:
        result = canonical_json_dumps({"b": 1, "a": [2, 3]})
        self.assertEqual(result, '{"a":[2,3],"b":1}')

    def test_canonical_json_keeps_unicode_readable(self) -> None:
        result = canonical_json_dumps({"description": "示例插件"})
        self.assertEqual(result, '{"description":"示例插件"}')

    def test_canonical_json_alias_matches(self) -> None:
        self.assertEqual(canonical_json(self.manifest), canonical_json_dumps(self.manifest))

    def test_canonical_json_is_independent_of_mapping_order(self) -> None:
        first = {"name": "demo", "version": "1.0.0", "extra": {"b": 2, "a": 1}}
        second = {"extra": {"a": 1, "b": 2}, "version": "1.0.0", "name": "demo"}
        self.assertEqual(canonical_json_dumps(first), canonical_json_dumps(second))

    def test_canonical_json_rejects_non_string_key(self) -> None:
        with self.assertRaisesRegex(IntegrityError, "key.*must be a string"):
            canonical_json_dumps({1: "value"})

    def test_canonical_json_rejects_non_finite_float(self) -> None:
        with self.assertRaisesRegex(IntegrityError, "finite"):
            canonical_json_dumps({"value": math.nan})
        with self.assertRaisesRegex(IntegrityError, "finite"):
            canonical_json_dumps({"value": math.inf})

    def test_canonical_json_rejects_unsupported_type(self) -> None:
        with self.assertRaisesRegex(IntegrityError, "unsupported type"):
            canonical_json_dumps({"value": object()})

    def test_canonical_json_rejects_cyclic_mapping(self) -> None:
        cyclic: dict[str, object] = {}
        cyclic["self"] = cyclic
        with self.assertRaisesRegex(IntegrityError, "Cyclic mapping"):
            canonical_json_dumps(cyclic)

    def test_canonical_json_rejects_non_mapping_root(self) -> None:
        with self.assertRaisesRegex(IntegrityError, "must be a mapping"):
            canonical_json_dumps(["not", "a", "mapping"])  # type: ignore[arg-type]

    def test_canonical_json_bytes_are_utf8(self) -> None:
        encoded = canonical_json_bytes({"name": "示例"})
        self.assertEqual(encoded, '{"name":"示例"}'.encode("utf-8"))


class ManifestDigestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.manifest = {"name": "sample-plugin", "version": "1.0.0", "api_version": "1.0"}

    def test_compute_digest_returns_lowercase_sha256(self) -> None:
        digest = compute_digest(self.manifest)
        self.assertEqual(len(digest), 64)
        self.assertEqual(digest, digest.lower())
        self.assertRegex(digest, r"^[0-9a-f]{64}$")

    def test_compute_digest_is_stable_across_key_order(self) -> None:
        reordered = {"api_version": "1.0", "version": "1.0.0", "name": "sample-plugin"}
        self.assertEqual(compute_digest(self.manifest), compute_digest(reordered))

    def test_compute_digest_changes_when_manifest_is_tampered(self) -> None:
        original = compute_digest(self.manifest)
        tampered = dict(self.manifest)
        tampered["version"] = "1.0.1"
        self.assertNotEqual(original, compute_digest(tampered))

    def test_verify_digest_succeeds_for_matching_digest(self) -> None:
        expected = compute_digest(self.manifest)
        report = verify_digest(self.manifest, expected)
        self.assertTrue(report.ok)
        self.assertTrue(report)
        self.assertEqual(report.expected, expected)
        self.assertEqual(report.actual, expected)
        self.assertEqual(report.errors, ())

    def test_verify_digest_accepts_uppercase_expected_digest(self) -> None:
        expected = compute_digest(self.manifest).upper()
        report = verify_digest(self.manifest, expected)
        self.assertTrue(report.ok)
        self.assertEqual(report.expected, expected.lower())

    def test_verify_digest_reports_tampered_manifest(self) -> None:
        expected = compute_digest(self.manifest)
        tampered = dict(self.manifest)
        tampered["api_version"] = "9.9"
        report = verify_digest(tampered, expected)
        self.assertFalse(report.ok)
        self.assertFalse(report)
        self.assertEqual(report.expected, expected)
        self.assertNotEqual(report.actual, expected)
        self.assertEqual(len(report.errors), 1)
        self.assertIn("mismatch", report.errors[0])

    def test_verify_digest_can_raise_on_mismatch(self) -> None:
        expected = compute_digest(self.manifest)
        tampered = dict(self.manifest)
        tampered["name"] = "other-plugin"
        with self.assertRaisesRegex(IntegrityError, "digest mismatch"):
            verify_digest(tampered, expected, raise_on_mismatch=True)

    def test_verify_digest_rejects_wrong_length(self) -> None:
        with self.assertRaisesRegex(IntegrityError, "64 hexadecimal"):
            verify_digest(self.manifest, "abc123")

    def test_verify_digest_rejects_non_hex_digest(self) -> None:
        with self.assertRaisesRegex(IntegrityError, "64 hexadecimal"):
            verify_digest(self.manifest, "z" * 64)

    def test_verify_digest_rejects_non_string_digest(self) -> None:
        with self.assertRaisesRegex(IntegrityError, "must be a SHA-256 hex string"):
            verify_digest(self.manifest, 123)  # type: ignore[arg-type]

    def test_integrity_report_defaults(self) -> None:
        report = IntegrityReport(ok=True)
        self.assertTrue(report.ok)
        self.assertIsNone(report.expected)
        self.assertIsNone(report.actual)
        self.assertEqual(report.errors, ())

    def test_integrity_error_is_value_error(self) -> None:
        self.assertTrue(issubclass(IntegrityError, ValueError))

    def test_verify_digest_handles_single_character_tampering(self) -> None:
        expected = compute_digest(self.manifest)
        tampered = dict(self.manifest)
        tampered["version"] = "1.0.0 "
        self.assertFalse(verify_digest(tampered, expected).ok)


class FileSetDigestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.files = {
            "plugin/__init__.py": b"VALUE = 1\n",
            "plugin/manifest.json": b'{"name":"demo"}',
            "plugin/subdir/module.py": b"def run():\n    return True\n",
        }

    def test_compute_files_digest_returns_sha256(self) -> None:
        digest = compute_files_digest(self.files)
        self.assertRegex(digest, r"^[0-9a-f]{64}$")

    def test_compute_files_digest_is_stable_across_mapping_order(self) -> None:
        reordered = dict(reversed(list(self.files.items())))
        self.assertEqual(compute_files_digest(self.files), compute_files_digest(reordered))

    def test_file_set_aliases_match(self) -> None:
        digest = compute_files_digest(self.files)
        self.assertEqual(compute_file_set_digest(self.files), digest)
        report = verify_file_set_digest(self.files, digest)
        self.assertTrue(report.ok)

    def test_compute_files_digest_changes_when_content_tampered(self) -> None:
        original = compute_files_digest(self.files)
        tampered = dict(self.files)
        tampered["plugin/__init__.py"] = b"VALUE = 2\n"
        self.assertNotEqual(original, compute_files_digest(tampered))

    def test_compute_files_digest_changes_when_file_added(self) -> None:
        original = compute_files_digest(self.files)
        expanded = dict(self.files)
        expanded["plugin/extra.py"] = b""
        self.assertNotEqual(original, compute_files_digest(expanded))

    def test_compute_files_digest_changes_when_path_renamed(self) -> None:
        original = compute_files_digest({"a.txt": b"same"})
        renamed = compute_files_digest({"b.txt": b"same"})
        self.assertNotEqual(original, renamed)

    def test_compute_files_digest_frames_path_and_content_lengths(self) -> None:
        first = compute_files_digest({"a": b"bc"})
        second = compute_files_digest({"ab": b"c"})
        self.assertNotEqual(first, second)

    def test_compute_files_digest_rejects_empty_mapping(self) -> None:
        with self.assertRaisesRegex(IntegrityError, "must not be empty"):
            compute_files_digest({})

    def test_compute_files_digest_rejects_absolute_posix_path(self) -> None:
        with self.assertRaisesRegex(IntegrityError, "must be relative"):
            compute_files_digest({"/etc/passwd": b"x"})

    def test_compute_files_digest_rejects_absolute_windows_path(self) -> None:
        with self.assertRaisesRegex(IntegrityError, "forward slashes"):
            compute_files_digest({"C:\\plugin\\main.py": b"x"})

    def test_compute_files_digest_rejects_parent_traversal(self) -> None:
        with self.assertRaisesRegex(IntegrityError, "invalid segment"):
            compute_files_digest({"../secret.txt": b"x"})

    def test_compute_files_digest_rejects_nested_traversal(self) -> None:
        with self.assertRaisesRegex(IntegrityError, "invalid segment"):
            compute_files_digest({"plugin/../../secret.txt": b"x"})

    def test_compute_files_digest_rejects_dot_segment(self) -> None:
        with self.assertRaisesRegex(IntegrityError, "invalid segment"):
            compute_files_digest({"plugin/./main.py": b"x"})

    def test_compute_files_digest_rejects_empty_path_segment(self) -> None:
        with self.assertRaisesRegex(IntegrityError, "invalid segment"):
            compute_files_digest({"plugin//main.py": b"x"})

    def test_compute_files_digest_rejects_empty_path(self) -> None:
        with self.assertRaisesRegex(IntegrityError, "must not be empty"):
            compute_files_digest({"": b"x"})

    def test_compute_files_digest_rejects_nul_in_path(self) -> None:
        with self.assertRaisesRegex(IntegrityError, "NUL"):
            compute_files_digest({"plugin/main\x00.py": b"x"})

    def test_compute_files_digest_rejects_non_bytes_content(self) -> None:
        with self.assertRaisesRegex(IntegrityError, "must be bytes"):
            compute_files_digest({"plugin/main.py": "text"})  # type: ignore[dict-item]

    def test_compute_files_digest_rejects_bytearray_content(self) -> None:
        with self.assertRaisesRegex(IntegrityError, "must be bytes"):
            compute_files_digest({"plugin/main.py": bytearray(b"x")})  # type: ignore[dict-item]

    def test_verify_files_digest_reports_file_tampering(self) -> None:
        expected = compute_files_digest(self.files)
        tampered = dict(self.files)
        tampered["plugin/manifest.json"] = b'{"name":"evil"}'
        report = verify_files_digest(tampered, expected)
        self.assertFalse(report.ok)
        self.assertEqual(len(report.errors), 1)

    def test_verify_files_digest_can_raise_on_mismatch(self) -> None:
        expected = compute_files_digest(self.files)
        tampered = dict(self.files)
        del tampered["plugin/__init__.py"]
        with self.assertRaisesRegex(IntegrityError, "Package files digest mismatch"):
            verify_files_digest(tampered, expected, raise_on_mismatch=True)

    def test_verify_files_digest_validates_expected_format(self) -> None:
        with self.assertRaisesRegex(IntegrityError, "64 hexadecimal"):
            verify_files_digest(self.files, "not-a-digest")


if __name__ == "__main__":
    unittest.main()
