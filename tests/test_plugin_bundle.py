import hashlib
import io
import json
import unittest
import warnings
import zipfile
from typing import Any

from flowforge.plugins.bundle import (
    BundleContents,
    BundleError,
    bundle_digest,
    pack_bundle,
    unpack_bundle,
)

MANIFEST_NAME = "manifest.json"
FIXED_DATE_TIME = (1980, 1, 1, 0, 0, 0)


def _canonical_manifest(manifest: dict[str, Any]) -> bytes:
    return json.dumps(
        manifest,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _make_zip(
    entries: list[tuple[str, bytes]],
    *,
    compression: int = zipfile.ZIP_STORED,
) -> bytes:
    buffer = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        with zipfile.ZipFile(buffer, mode="w", compression=compression) as archive:
            for name, payload in entries:
                archive.writestr(name, payload)
    return buffer.getvalue()


class PackBundleTests(unittest.TestCase):
    def test_pack_returns_valid_zip_bytes(self) -> None:
        packed = pack_bundle({"name": "demo"}, {"main.py": b"print('hi')"})
        self.assertIsInstance(packed, bytes)
        with zipfile.ZipFile(io.BytesIO(packed), mode="r") as archive:
            self.assertIsNone(archive.testzip())

    def test_pack_includes_manifest_and_files(self) -> None:
        manifest = {"name": "demo", "version": "1.0.0"}
        files = {"main.py": b"print('hi')", "assets/data.bin": b"\x00\x01"}
        packed = pack_bundle(manifest, files)
        with zipfile.ZipFile(io.BytesIO(packed), mode="r") as archive:
            self.assertEqual(
                set(archive.namelist()),
                {MANIFEST_NAME, "main.py", "assets/data.bin"},
            )
            self.assertEqual(
                json.loads(archive.read(MANIFEST_NAME).decode("utf-8")),
                manifest,
            )
            for path, payload in files.items():
                self.assertEqual(archive.read(path), payload)

    def test_pack_manifest_uses_canonical_json(self) -> None:
        manifest = {"z": 1, "a": {"y": 2, "x": [3, 4]}}
        packed = pack_bundle(manifest, {"main.py": b""})
        with zipfile.ZipFile(io.BytesIO(packed), mode="r") as archive:
            self.assertEqual(
                archive.read(MANIFEST_NAME),
                b'{"a":{"x":[3,4],"y":2},"z":1}',
            )

    def test_pack_entries_are_sorted_by_path(self) -> None:
        files = {"z.txt": b"z", "a/b.txt": b"b", "a.txt": b"a"}
        packed = pack_bundle({"name": "sorted"}, files)
        with zipfile.ZipFile(io.BytesIO(packed), mode="r") as archive:
            names = archive.namelist()
            self.assertEqual(names, sorted(names))
            self.assertIn(MANIFEST_NAME, names)

    def test_pack_sets_fixed_date_time_for_all_entries(self) -> None:
        packed = pack_bundle({"name": "fixed"}, {"a.txt": b"a", "b.txt": b"b"})
        with zipfile.ZipFile(io.BytesIO(packed), mode="r") as archive:
            for info in archive.infolist():
                self.assertEqual(info.date_time, FIXED_DATE_TIME)

    def test_pack_is_reproducible_for_identical_inputs(self) -> None:
        manifest = {"name": "repeat", "nested": {"b": 2, "a": 1}}
        files = {"b.txt": b"b", "a.txt": b"a"}
        first = pack_bundle(manifest, files)
        second = pack_bundle(manifest, files)
        self.assertEqual(first, second)

    def test_pack_is_reproducible_across_mapping_insertion_order(self) -> None:
        manifest_one = {"b": 2, "a": {"d": 4, "c": 3}}
        manifest_two = {"a": {"c": 3, "d": 4}, "b": 2}
        files_one = {"z.txt": b"z", "a.txt": b"a"}
        files_two = {"a.txt": b"a", "z.txt": b"z"}
        first = pack_bundle(manifest_one, files_one)
        second = pack_bundle(manifest_two, files_two)
        self.assertEqual(first, second)
        self.assertEqual(bundle_digest(first), bundle_digest(second))

    def test_pack_rejects_empty_files(self) -> None:
        with self.assertRaises(BundleError):
            pack_bundle({"name": "empty"}, {})

    def test_pack_rejects_manifest_name_collision(self) -> None:
        with self.assertRaises(BundleError):
            pack_bundle({"name": "collision"}, {MANIFEST_NAME: b"{}"})

    def test_pack_allows_nested_manifest_filename(self) -> None:
        packed = pack_bundle(
            {"name": "nested"},
            {"sub/manifest.json": b"nested manifest"},
        )
        contents = unpack_bundle(packed)
        self.assertEqual(
            contents.files["sub/manifest.json"],
            b"nested manifest",
        )

    def test_pack_rejects_absolute_posix_path(self) -> None:
        with self.assertRaises(BundleError):
            pack_bundle({"name": "abs"}, {"/etc/passwd": b"x"})

    def test_pack_rejects_parent_directory_path(self) -> None:
        with self.assertRaises(BundleError):
            pack_bundle({"name": "traversal"}, {"../evil.txt": b"x"})

    def test_pack_rejects_embedded_parent_traversal(self) -> None:
        with self.assertRaises(BundleError):
            pack_bundle({"name": "traversal"}, {"dir/../../evil.txt": b"x"})

    def test_pack_rejects_windows_drive_path(self) -> None:
        with self.assertRaises(BundleError):
            pack_bundle({"name": "drive"}, {"C:/Windows/evil.txt": b"x"})

    def test_pack_rejects_backslash_traversal(self) -> None:
        with self.assertRaises(BundleError):
            pack_bundle({"name": "backslash"}, {"dir\\..\\evil.txt": b"x"})

    def test_pack_rejects_empty_entry_path(self) -> None:
        with self.assertRaises(BundleError):
            pack_bundle({"name": "empty"}, {"": b"x"})

    def test_pack_rejects_directory_entry_path(self) -> None:
        with self.assertRaises(BundleError):
            pack_bundle({"name": "directory"}, {"dir/": b""})

    def test_pack_rejects_current_directory_segment(self) -> None:
        with self.assertRaises(BundleError):
            pack_bundle({"name": "dot"}, {"./main.py": b"x"})

    def test_pack_rejects_nul_byte_in_path(self) -> None:
        with self.assertRaises(BundleError):
            pack_bundle({"name": "nul"}, {"bad\x00name.txt": b"x"})

    def test_pack_allows_zero_byte_file(self) -> None:
        packed = pack_bundle({"name": "zero"}, {"empty.txt": b""})
        contents = unpack_bundle(packed)
        self.assertEqual(contents.files["empty.txt"], b"")

    def test_pack_round_trips_unicode_names_and_contents(self) -> None:
        files = {"资料/说明.txt": "你好，世界".encode("utf-8")}
        manifest = {"name": "unicode", "说明": "测试"}
        contents = unpack_bundle(pack_bundle(manifest, files))
        self.assertEqual(contents.manifest, manifest)
        self.assertEqual(contents.files, files)

    def test_pack_accepts_bytearray_content(self) -> None:
        packed = pack_bundle({"name": "bytes-like"}, {"a.bin": bytearray(b"\x00\x01")})
        contents = unpack_bundle(packed)
        self.assertEqual(contents.files["a.bin"], b"\x00\x01")
        self.assertIsInstance(contents.files["a.bin"], bytes)

    def test_pack_rejects_non_bytes_file_contents(self) -> None:
        with self.assertRaises(BundleError):
            pack_bundle({"name": "bad-content"}, {"a.txt": "text"})  # type: ignore[dict-item]

    def test_pack_rejects_non_string_file_path(self) -> None:
        with self.assertRaises(BundleError):
            pack_bundle({"name": "bad-path"}, {1: b"x"})  # type: ignore[dict-item]

    def test_pack_rejects_non_dict_manifest(self) -> None:
        with self.assertRaises(BundleError):
            pack_bundle(["not", "a", "dict"], {"a.txt": b"x"})  # type: ignore[arg-type]

    def test_pack_rejects_non_dict_files(self) -> None:
        with self.assertRaises(BundleError):
            pack_bundle({"name": "bad-files"}, [("a.txt", b"x")])  # type: ignore[arg-type]

    def test_pack_rejects_unserializable_manifest(self) -> None:
        with self.assertRaises(BundleError):
            pack_bundle({"name": "bad", "value": object()}, {"a.txt": b"x"})

    def test_pack_rejects_nan_in_manifest(self) -> None:
        with self.assertRaises(BundleError):
            pack_bundle({"name": "nan", "value": float("nan")}, {"a.txt": b"x"})


class UnpackBundleTests(unittest.TestCase):
    def test_unpack_round_trip(self) -> None:
        manifest = {"name": "roundtrip", "version": 2, "enabled": True}
        files = {"main.py": b"print('ok')", "data/blob.bin": b"\xff\x00"}
        contents = unpack_bundle(pack_bundle(manifest, files))
        self.assertEqual(contents.manifest, manifest)
        self.assertEqual(contents.files, files)

    def test_unpack_returns_bundle_contents_dataclass(self) -> None:
        contents = unpack_bundle(pack_bundle({}, {"a.txt": b"a"}))
        self.assertIsInstance(contents, BundleContents)
        self.assertIsInstance(contents.manifest, dict)
        self.assertIsInstance(contents.files, dict)

    def test_unpack_manifest_only_archive(self) -> None:
        data = _make_zip([(MANIFEST_NAME, b'{"name":"manifest-only"}')])
        contents = unpack_bundle(data)
        self.assertEqual(contents.manifest, {"name": "manifest-only"})
        self.assertEqual(contents.files, {})

    def test_unpack_preserves_empty_file(self) -> None:
        packed = pack_bundle({"name": "empty-file"}, {"empty.dat": b""})
        contents = unpack_bundle(packed)
        self.assertEqual(contents.files, {"empty.dat": b""})

    def test_unpack_accepts_whitespace_formatted_manifest(self) -> None:
        data = _make_zip([(MANIFEST_NAME, b'  { "name" : "spaced" }  ')])
        contents = unpack_bundle(data)
        self.assertEqual(contents.manifest, {"name": "spaced"})

    def test_unpack_accepts_bytearray_input(self) -> None:
        packed = pack_bundle({"name": "buffer"}, {"a.txt": b"a"})
        contents = unpack_bundle(bytearray(packed))
        self.assertEqual(contents.files, {"a.txt": b"a"})

    def test_unpack_rejects_empty_archive_bytes(self) -> None:
        with self.assertRaises(BundleError):
            unpack_bundle(b"")

    def test_unpack_rejects_non_zip_bytes(self) -> None:
        with self.assertRaises(BundleError):
            unpack_bundle(b"this is not a zip archive")

    def test_unpack_rejects_truncated_zip(self) -> None:
        packed = pack_bundle({"name": "truncated"}, {"a.txt": b"a"})
        with self.assertRaises(BundleError):
            unpack_bundle(packed[:-12])

    def test_unpack_rejects_corrupt_payload_crc(self) -> None:
        payload = b"CRC_TARGET_PAYLOAD_12345"
        data = _make_zip(
            [
                (MANIFEST_NAME, _canonical_manifest({"name": "crc"})),
                ("a.txt", payload),
            ]
        )
        offset = data.index(payload)
        corrupted = data[:offset] + bytes([data[offset] ^ 0xFF]) + data[offset + 1 :]
        with self.assertRaises(BundleError):
            unpack_bundle(corrupted)

    def test_unpack_rejects_zip_without_manifest(self) -> None:
        data = _make_zip([("a.txt", b"a")])
        with self.assertRaises(BundleError):
            unpack_bundle(data)

    def test_unpack_rejects_empty_zip(self) -> None:
        with self.assertRaises(BundleError):
            unpack_bundle(_make_zip([]))

    def test_unpack_rejects_invalid_manifest_json(self) -> None:
        data = _make_zip([(MANIFEST_NAME, b"{not valid json")])
        with self.assertRaises(BundleError):
            unpack_bundle(data)

    def test_unpack_rejects_invalid_utf8_manifest(self) -> None:
        data = _make_zip([(MANIFEST_NAME, b"\xff\xfe\x00")])
        with self.assertRaises(BundleError):
            unpack_bundle(data)

    def test_unpack_rejects_array_manifest(self) -> None:
        data = _make_zip([(MANIFEST_NAME, b"[]")])
        with self.assertRaises(BundleError):
            unpack_bundle(data)

    def test_unpack_rejects_string_manifest(self) -> None:
        data = _make_zip([(MANIFEST_NAME, b'"manifest"')])
        with self.assertRaises(BundleError):
            unpack_bundle(data)

    def test_unpack_rejects_null_manifest(self) -> None:
        data = _make_zip([(MANIFEST_NAME, b"null")])
        with self.assertRaises(BundleError):
            unpack_bundle(data)

    def test_unpack_rejects_nonstandard_nan_json(self) -> None:
        data = _make_zip([(MANIFEST_NAME, b'{"value":NaN}')])
        with self.assertRaises(BundleError):
            unpack_bundle(data)

    def test_unpack_rejects_duplicate_manifest_entry(self) -> None:
        data = _make_zip(
            [
                (MANIFEST_NAME, b'{"a":1}'),
                (MANIFEST_NAME, b'{"a":2}'),
            ]
        )
        with self.assertRaises(BundleError):
            unpack_bundle(data)

    def test_unpack_rejects_duplicate_file_entry(self) -> None:
        data = _make_zip(
            [
                (MANIFEST_NAME, b"{}"),
                ("a.txt", b"first"),
                ("a.txt", b"second"),
            ]
        )
        with self.assertRaises(BundleError):
            unpack_bundle(data)

    def test_unpack_rejects_parent_traversal_entry(self) -> None:
        data = _make_zip(
            [
                (MANIFEST_NAME, b"{}"),
                ("../evil.txt", b"evil"),
            ]
        )
        with self.assertRaises(BundleError):
            unpack_bundle(data)

    def test_unpack_rejects_absolute_entry(self) -> None:
        data = _make_zip(
            [
                (MANIFEST_NAME, b"{}"),
                ("/tmp/evil.txt", b"evil"),
            ]
        )
        with self.assertRaises(BundleError):
            unpack_bundle(data)

    def test_unpack_rejects_windows_drive_entry(self) -> None:
        data = _make_zip(
            [
                (MANIFEST_NAME, b"{}"),
                ("C:/evil.txt", b"evil"),
            ]
        )
        with self.assertRaises(BundleError):
            unpack_bundle(data)

    def test_unpack_rejects_backslash_entry(self) -> None:
        data = _make_zip(
            [
                (MANIFEST_NAME, b"{}"),
                ("dir\\evil.txt", b"evil"),
            ]
        )
        with self.assertRaises(BundleError):
            unpack_bundle(data)

    def test_unpack_rejects_directory_entry(self) -> None:
        data = _make_zip(
            [
                (MANIFEST_NAME, b"{}"),
                ("assets/", b""),
            ]
        )
        with self.assertRaises(BundleError):
            unpack_bundle(data)

    def test_unpack_rejects_non_bytes_data(self) -> None:
        with self.assertRaises(BundleError):
            unpack_bundle("not bytes")  # type: ignore[arg-type]

    def test_unpack_rejects_file_exceeding_per_file_limit(self) -> None:
        packed = pack_bundle({"name": "limit"}, {"a.bin": b"x" * 64})
        with self.assertRaises(BundleError):
            unpack_bundle(packed, max_file_bytes=32, max_total_bytes=1024)

    def test_unpack_accepts_file_at_per_file_limit(self) -> None:
        packed = pack_bundle({"name": "limit"}, {"a.bin": b"x" * 64})
        contents = unpack_bundle(packed, max_file_bytes=64, max_total_bytes=1024)
        self.assertEqual(contents.files["a.bin"], b"x" * 64)

    def test_unpack_rejects_total_exceeding_limit(self) -> None:
        packed = pack_bundle(
            {},
            {"a.bin": b"a" * 10, "b.bin": b"b" * 10},
        )
        with self.assertRaises(BundleError):
            unpack_bundle(packed, max_file_bytes=10, max_total_bytes=11)

    def test_unpack_accepts_total_at_exact_limit(self) -> None:
        packed = pack_bundle({}, {"a.bin": b"a" * 10})
        contents = unpack_bundle(packed, max_file_bytes=10, max_total_bytes=12)
        self.assertEqual(contents.files["a.bin"], b"a" * 10)

    def test_unpack_total_limit_counts_manifest(self) -> None:
        manifest = b'{"name":"large"}'
        data = _make_zip([(MANIFEST_NAME, manifest)])
        with self.assertRaises(BundleError):
            unpack_bundle(
                data,
                max_file_bytes=len(manifest),
                max_total_bytes=len(manifest) - 1,
            )

    def test_unpack_rejects_manifest_exceeding_per_file_limit(self) -> None:
        manifest = _canonical_manifest({"description": "x" * 200})
        data = _make_zip([(MANIFEST_NAME, manifest), ("a.txt", b"a")])
        with self.assertRaises(BundleError):
            unpack_bundle(data, max_file_bytes=64, max_total_bytes=1024)

    def test_unpack_rejects_compressed_bomb_by_declared_size(self) -> None:
        packed = pack_bundle({"name": "bomb"}, {"zeros.bin": b"\x00" * 100_000})
        self.assertLess(len(packed), 2_000)
        with self.assertRaises(BundleError):
            unpack_bundle(packed, max_file_bytes=1024, max_total_bytes=2048)

    def test_unpack_rejects_negative_file_limit(self) -> None:
        packed = pack_bundle({}, {"a.txt": b"a"})
        with self.assertRaises(BundleError):
            unpack_bundle(packed, max_file_bytes=-1)

    def test_unpack_rejects_negative_total_limit(self) -> None:
        packed = pack_bundle({}, {"a.txt": b"a"})
        with self.assertRaises(BundleError):
            unpack_bundle(packed, max_total_bytes=-1)

    def test_unpack_rejects_non_integer_limit(self) -> None:
        packed = pack_bundle({}, {"a.txt": b"a"})
        with self.assertRaises(BundleError):
            unpack_bundle(packed, max_file_bytes="10")  # type: ignore[arg-type]


class BundleDigestTests(unittest.TestCase):
    def test_bundle_digest_matches_sha256(self) -> None:
        payload = b"bundle bytes"
        self.assertEqual(
            bundle_digest(payload),
            hashlib.sha256(payload).hexdigest(),
        )

    def test_bundle_digest_known_empty_value(self) -> None:
        self.assertEqual(
            bundle_digest(b""),
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        )

    def test_bundle_digest_is_64_lowercase_hex(self) -> None:
        digest = bundle_digest(b"abc")
        self.assertEqual(len(digest), 64)
        self.assertEqual(digest, digest.lower())
        self.assertTrue(all(char in "0123456789abcdef" for char in digest))

    def test_bundle_digest_of_reproducible_bundle_is_stable(self) -> None:
        first = pack_bundle({"name": "stable"}, {"a.txt": b"a"})
        second = pack_bundle({"name": "stable"}, {"a.txt": b"a"})
        self.assertEqual(bundle_digest(first), bundle_digest(second))

    def test_bundle_digest_changes_when_content_changes(self) -> None:
        first = pack_bundle({"name": "changed"}, {"a.txt": b"a"})
        second = pack_bundle({"name": "changed"}, {"a.txt": b"b"})
        self.assertNotEqual(bundle_digest(first), bundle_digest(second))

    def test_bundle_digest_of_packed_bundle_matches_manual_hash(self) -> None:
        packed = pack_bundle({"name": "manual"}, {"a.txt": b"a"})
        self.assertEqual(
            bundle_digest(packed),
            hashlib.sha256(packed).hexdigest(),
        )


if __name__ == "__main__":
    unittest.main()
