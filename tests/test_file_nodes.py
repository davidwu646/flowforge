"""Standard-library tests for sandboxed FlowForge file nodes."""

from __future__ import annotations

import base64
import hashlib
import tempfile
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from unittest.mock import patch

from flowforge import (
    EdgeDefinition,
    ExecutionContext,
    FileListNode,
    FileReadNode,
    FileWriteNode,
    HandlerRegistry,
    NodeConfigError,
    NodeDefinition,
    NodeExecutionError,
    NodeType,
    RunStatus,
    WorkflowDefinition,
    WorkflowRunner,
    file_list,
    file_read,
    file_write,
    find_node_spec,
    register_builtin_nodes,
)


def make_context(
    config: Mapping[str, Any],
    *,
    inputs: Mapping[str, Any] | None = None,
    node_inputs: Mapping[str, Any] | None = None,
    node_outputs: Mapping[str, Any] | None = None,
) -> ExecutionContext:
    node = NodeDefinition(id="node", type="action", config=dict(config))
    workflow = WorkflowDefinition(id="test-flow", nodes=(node,))
    return ExecutionContext(
        run_id="run-1",
        workflow=workflow,
        inputs=inputs or {},
        node=node,
        node_inputs=node_inputs or {},
        node_outputs=node_outputs or {},
        idempotency_key="test-flow:run-1:node",
    )


class FileNodeRegistrationAndCatalogTests(unittest.TestCase):
    def test_catalog_contains_file_specs_and_schema_limits(self) -> None:
        read_spec = find_node_spec("action", "file_read")
        write_spec = find_node_spec("action", "file_write")
        list_spec = find_node_spec("action", "file_list")
        self.assertIsNotNone(read_spec)
        self.assertIsNotNone(write_spec)
        self.assertIsNotNone(list_spec)
        assert read_spec is not None
        assert write_spec is not None
        assert list_spec is not None

        self.assertEqual(read_spec.to_dict()["key"], "action.file_read")
        read_props = read_spec.config_schema["properties"]
        self.assertEqual(read_props["encoding"]["default"], "utf-8")
        self.assertEqual(read_props["max_bytes"]["default"], 1048576)
        self.assertEqual(read_props["max_bytes"]["maximum"], 10485760)

        write_props = write_spec.config_schema["properties"]
        self.assertEqual(write_props["overwrite"]["default"], False)
        self.assertEqual(write_props["create_parents"]["default"], False)
        self.assertEqual(write_spec.config_schema["required"], ["path", "content"])

        list_props = list_spec.config_schema["properties"]
        self.assertEqual(list_props["pattern"]["default"], "*")
        self.assertEqual(list_props["recursive"]["default"], False)
        self.assertEqual(list_props["max_entries"]["default"], 1000)
        self.assertEqual(list_props["max_entries"]["maximum"], 10000)

    def test_register_builtin_nodes_accepts_file_root(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            registry = register_builtin_nodes(HandlerRegistry(), file_root=root)
            action_kinds = set(registry.registered_kinds[NodeType.ACTION])
            self.assertTrue(
                {"file_read", "file_write", "file_list"}.issubset(action_kinds)
            )

    def test_file_nodes_require_injected_root_at_execution(self) -> None:
        registry = register_builtin_nodes(HandlerRegistry())
        cases = [
            ("file_read", {"kind": "file_read", "path": "missing.txt"}),
            (
                "file_write",
                {"kind": "file_write", "path": "out.txt", "content": "x"},
            ),
            ("file_list", {"kind": "file_list"}),
        ]
        for kind, config in cases:
            with self.subTest(kind=kind):
                node = NodeDefinition(id="node", type="action", config=config)
                handler = registry.get_for_node(node)
                with self.assertRaises(NodeConfigError) as caught:
                    handler(make_context(config))
                self.assertEqual(caught.exception.details["field"], "file_root")
                self.assertIn("file_root", str(caught.exception))

    def test_invalid_file_root_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            not_directory = Path(directory) / "file.txt"
            not_directory.write_text("x", encoding="utf-8")
            with self.assertRaises(NodeConfigError) as caught:
                register_builtin_nodes(HandlerRegistry(), file_root=not_directory)
            self.assertEqual(caught.exception.details["field"], "file_root")
            with self.assertRaises(NodeConfigError):
                register_builtin_nodes(HandlerRegistry(), file_root="")

    def test_registered_workflow_roundtrip_with_templates(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            registry = register_builtin_nodes(HandlerRegistry(), file_root=root)
            workflow = WorkflowDefinition(
                id="file-flow",
                nodes=(
                    NodeDefinition(id="start", type="trigger", config={"kind": "manual"}),
                    NodeDefinition(
                        id="write",
                        type="action",
                        config={
                            "kind": "file_write",
                            "path": "{{inputs.path}}",
                            "content": "{{inputs.content}}",
                            "create_parents": True,
                        },
                    ),
                    NodeDefinition(
                        id="read",
                        type="action",
                        config={
                            "kind": "file_read",
                            "path": "{{nodes.write.output.path}}",
                        },
                    ),
                    NodeDefinition(
                        id="list",
                        type="action",
                        config={
                            "kind": "file_list",
                            "recursive": True,
                            "pattern": "*.txt",
                        },
                    ),
                ),
                edges=(
                    EdgeDefinition(source="start", target="write"),
                    EdgeDefinition(source="write", target="read"),
                    EdgeDefinition(source="read", target="list"),
                ),
            )
            run = WorkflowRunner(registry).run(
                workflow,
                {
                    "path": "nested/hello.txt",
                    "content": "hello 世界",
                },
            )
            self.assertEqual(run.status, RunStatus.SUCCEEDED)
            self.assertEqual(run.outputs["read"]["content"], "hello 世界")
            self.assertEqual(run.outputs["read"]["path"], "nested/hello.txt")
            self.assertEqual(run.outputs["list"]["count"], 1)
            self.assertEqual(
                run.outputs["list"]["entries"][0]["path"],
                "nested/hello.txt",
            )


class FileReadWriteTests(unittest.TestCase):
    def test_write_read_utf8_metadata_and_sha256(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw = "hello 世界\n".encode("utf-8")

            written = FileWriteNode(root)(
                make_context(
                    {
                        "kind": "file_write",
                        "path": "nested/data.txt",
                        "content": "hello 世界\n",
                        "create_parents": True,
                    }
                )
            )
            self.assertEqual(
                written,
                {
                    "path": "nested/data.txt",
                    "size": len(raw),
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "created": True,
                    "overwritten": False,
                },
            )
            self.assertEqual((root / "nested" / "data.txt").read_bytes(), raw)

            read = FileReadNode(root)(
                make_context(
                    {
                        "kind": "file_read",
                        "path": "nested/data.txt",
                    }
                )
            )
            self.assertEqual(read["content"], "hello 世界\n")
            self.assertEqual(read["size"], len(raw))
            self.assertEqual(read["sha256"], hashlib.sha256(raw).hexdigest())
            self.assertEqual(read["path"], "nested/data.txt")

    def test_file_paths_and_content_support_templates(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = file_write(
                make_context(
                    {
                        "kind": "file_write",
                        "path": "{{inputs.name}}.txt",
                        "content": "prefix-{{inputs.value}}",
                    },
                    inputs={"name": "report", "value": "ok"},
                ),
                file_root=root,
            )
            self.assertEqual(output["path"], "report.txt")
            read = file_read(
                make_context(
                    {
                        "kind": "file_read",
                        "path": "{{inputs.file}}",
                    },
                    inputs={"file": "report.txt"},
                ),
                file_root=root,
            )
            self.assertEqual(read["content"], "prefix-ok")

    def test_overwrite_conflict_and_explicit_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "existing.txt"
            target.write_text("old", encoding="utf-8")

            with self.assertRaises(NodeExecutionError) as caught:
                FileWriteNode(root)(
                    make_context(
                        {
                            "kind": "file_write",
                            "path": "existing.txt",
                            "content": "new",
                        }
                    )
                )
            self.assertEqual(caught.exception.details["reason"], "file_exists")
            self.assertEqual(target.read_text(encoding="utf-8"), "old")

            overwritten = FileWriteNode(root)(
                make_context(
                    {
                        "kind": "file_write",
                        "path": "existing.txt",
                        "content": "new",
                        "overwrite": True,
                    }
                )
            )
            self.assertEqual(target.read_text(encoding="utf-8"), "new")
            self.assertFalse(overwritten["created"])
            self.assertTrue(overwritten["overwritten"])

            created = FileWriteNode(root)(
                make_context(
                    {
                        "kind": "file_write",
                        "path": "fresh.txt",
                        "content": "fresh",
                        "overwrite": True,
                    }
                )
            )
            self.assertTrue(created["created"])
            self.assertFalse(created["overwritten"])

    def test_create_parents_defaults_to_false(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaises(NodeExecutionError) as caught:
                FileWriteNode(root)(
                    make_context(
                        {
                            "kind": "file_write",
                            "path": "missing/child.txt",
                            "content": "x",
                        }
                    )
                )
            self.assertEqual(caught.exception.details["reason"], "parent_not_found")
            self.assertFalse((root / "missing").exists())

            FileWriteNode(root)(
                make_context(
                    {
                        "kind": "file_write",
                        "path": "missing/child.txt",
                        "content": "x",
                        "create_parents": True,
                    }
                )
            )
            self.assertEqual(
                (root / "missing" / "child.txt").read_text(encoding="utf-8"),
                "x",
            )

    def test_base64_roundtrip_binary_content(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw = b"\x00\xff\xfehello\x80"
            encoded = base64.b64encode(raw).decode("ascii")
            written = FileWriteNode(root)(
                make_context(
                    {
                        "kind": "file_write",
                        "path": "binary.dat",
                        "content": encoded,
                        "encoding": "base64",
                    }
                )
            )
            self.assertEqual(written["size"], len(raw))
            self.assertEqual((root / "binary.dat").read_bytes(), raw)

            read = FileReadNode(root)(
                make_context(
                    {
                        "kind": "file_read",
                        "path": "binary.dat",
                        "encoding": "base64",
                    }
                )
            )
            self.assertEqual(read["content"], encoded)
            self.assertEqual(base64.b64decode(read["content"]), raw)
            self.assertEqual(read["size"], len(raw))

            with self.assertRaises(NodeExecutionError) as caught:
                FileReadNode(root)(
                    make_context(
                        {
                            "kind": "file_read",
                            "path": "binary.dat",
                            "encoding": "utf-8",
                        }
                    )
                )
            self.assertEqual(caught.exception.details["reason"], "decode_error")

    def test_file_read_max_bytes_default_custom_and_upper_bound(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "five.txt").write_bytes(b"12345")
            (root / "large.bin").write_bytes(b"x" * (1024 * 1024 + 1))

            with self.assertRaises(NodeExecutionError) as caught:
                FileReadNode(root)(
                    make_context(
                        {
                            "kind": "file_read",
                            "path": "five.txt",
                            "max_bytes": 4,
                        }
                    )
                )
            self.assertEqual(caught.exception.details["reason"], "file_too_large")
            self.assertEqual(caught.exception.details["size"], 5)
            self.assertEqual(caught.exception.details["max_bytes"], 4)
            self.assertEqual((root / "five.txt").read_bytes(), b"12345")

            read = FileReadNode(root)(
                make_context(
                    {
                        "kind": "file_read",
                        "path": "five.txt",
                        "max_bytes": 5,
                    }
                )
            )
            self.assertEqual(read["content"], "12345")

            with self.assertRaises(NodeExecutionError) as caught_default:
                FileReadNode(root)(
                    make_context(
                        {"kind": "file_read", "path": "large.bin"}
                    )
                )
            self.assertEqual(
                caught_default.exception.details["max_bytes"],
                1024 * 1024,
            )

            with self.assertRaises(NodeConfigError):
                FileReadNode(root)(
                    make_context(
                        {
                            "kind": "file_read",
                            "path": "five.txt",
                            "max_bytes": 10 * 1024 * 1024 + 1,
                        }
                    )
                )

    def test_file_write_size_limit_rejects_without_writing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            oversized = "a" * (10 * 1024 * 1024 + 1)
            with self.assertRaises(NodeExecutionError) as caught:
                FileWriteNode(root)(
                    make_context(
                        {
                            "kind": "file_write",
                            "path": "too-big.txt",
                            "content": oversized,
                        }
                    )
                )
            self.assertEqual(caught.exception.details["reason"], "file_too_large")
            self.assertEqual(caught.exception.details["max_bytes"], 10 * 1024 * 1024)
            self.assertEqual(list(root.iterdir()), [])

    def test_atomic_write_leaves_no_temp_file_on_success_or_failure(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            node = FileWriteNode(root)
            node(
                make_context(
                    {
                        "kind": "file_write",
                        "path": "target.txt",
                        "content": "old",
                    }
                )
            )
            self.assertEqual([path.name for path in root.iterdir()], ["target.txt"])

            with patch(
                "flowforge.nodes.file_nodes.os.replace",
                side_effect=OSError(5, "replace failed"),
            ):
                with self.assertRaises(NodeExecutionError) as caught:
                    node(
                        make_context(
                            {
                                "kind": "file_write",
                                "path": "target.txt",
                                "content": "new",
                                "overwrite": True,
                            }
                        )
                    )
            self.assertEqual(caught.exception.details["reason"], "os_error")
            self.assertEqual([path.name for path in root.iterdir()], ["target.txt"])
            self.assertEqual(
                (root / "target.txt").read_text(encoding="utf-8"),
                "old",
            )

            node(
                make_context(
                    {
                        "kind": "file_write",
                        "path": "success.txt",
                        "content": "ok",
                    }
                )
            )
            self.assertEqual(
                sorted(path.name for path in root.iterdir()),
                ["success.txt", "target.txt"],
            )


class FileListTests(unittest.TestCase):
    def test_file_list_patterns_and_recursive_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "a.txt").write_bytes(b"abc")
            (root / "b.log").write_bytes(b"abcd")
            (root / "sub").mkdir()
            (root / "sub" / "c.txt").write_bytes(b"cd")
            (root / "sub" / "value.json").write_text("{}", encoding="utf-8")

            listed = FileListNode(root)(make_context({"kind": "file_list"}))
            self.assertFalse(listed["truncated"])
            self.assertEqual(listed["count"], 3)
            by_path = {entry["path"]: entry for entry in listed["entries"]}
            self.assertEqual(
                by_path,
                {
                    "a.txt": {"path": "a.txt", "is_dir": False, "size": 3},
                    "b.log": {"path": "b.log", "is_dir": False, "size": 4},
                    "sub": {"path": "sub", "is_dir": True, "size": 0},
                },
            )

            recursive = file_list(
                make_context(
                    {
                        "kind": "file_list",
                        "pattern": "*.txt",
                        "recursive": True,
                    }
                ),
                file_root=root,
            )
            self.assertEqual(
                [entry["path"] for entry in recursive["entries"]],
                ["a.txt", "sub/c.txt"],
            )
            self.assertEqual(recursive["count"], 2)
            self.assertFalse(recursive["truncated"])

            subdir = FileListNode(root)(
                make_context(
                    {
                        "kind": "file_list",
                        "path": "sub",
                        "pattern": "*.json",
                    }
                )
            )
            self.assertEqual(
                subdir["entries"],
                [{"path": "sub/value.json", "is_dir": False, "size": 2}],
            )

    def test_file_list_max_entries_and_truncation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("a.txt", "b.txt", "c.txt"):
                (root / name).write_text(name, encoding="utf-8")

            limited = FileListNode(root)(
                make_context(
                    {
                        "kind": "file_list",
                        "pattern": "*.txt",
                        "max_entries": 2,
                    }
                )
            )
            self.assertEqual(
                [entry["path"] for entry in limited["entries"]],
                ["a.txt", "b.txt"],
            )
            self.assertEqual(limited["count"], 2)
            self.assertTrue(limited["truncated"])

            exact = FileListNode(root)(
                make_context(
                    {
                        "kind": "file_list",
                        "pattern": "*.txt",
                        "max_entries": 3,
                    }
                )
            )
            self.assertEqual(exact["count"], 3)
            self.assertFalse(exact["truncated"])

            with self.assertRaises(NodeConfigError):
                FileListNode(root)(
                    make_context(
                        {
                            "kind": "file_list",
                            "max_entries": 10001,
                        }
                    )
                )
            with self.assertRaises(NodeConfigError):
                FileListNode(root)(
                    make_context(
                        {
                            "kind": "file_list",
                            "max_entries": 0,
                        }
                    )
                )

    def test_file_list_does_not_follow_symlink_escape_or_include_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "root"
            outside = base / "outside"
            root.mkdir()
            outside.mkdir()
            (root / "real.txt").write_text("safe", encoding="utf-8")
            (outside / "secret.txt").write_text("secret", encoding="utf-8")
            try:
                (root / "escape_dir").symlink_to(outside, target_is_directory=True)
                (root / "escape_file.txt").symlink_to(outside / "secret.txt")
                (root / "inside_link.txt").symlink_to(root / "real.txt")
            except (OSError, NotImplementedError):
                self.skipTest("symlinks are not supported in this environment")

            listed = FileListNode(root)(
                make_context(
                    {
                        "kind": "file_list",
                        "recursive": True,
                    }
                )
            )
            self.assertEqual(
                listed["entries"],
                [{"path": "real.txt", "is_dir": False, "size": 4}],
            )

    def test_file_list_rejects_file_target_and_invalid_pattern(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "file.txt").write_text("x", encoding="utf-8")
            with self.assertRaises(NodeExecutionError) as caught:
                FileListNode(root)(
                    make_context(
                        {
                            "kind": "file_list",
                            "path": "file.txt",
                        }
                    )
                )
            self.assertEqual(caught.exception.details["reason"], "not_a_directory")

            with self.assertRaises(NodeConfigError):
                FileListNode(root)(
                    make_context(
                        {
                            "kind": "file_list",
                            "pattern": "",
                        }
                    )
                )


class FileSecurityTests(unittest.TestCase):
    def test_absolute_and_parent_traversal_paths_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "root"
            root.mkdir()
            outside = base / "outside.txt"
            outside.write_text("outside", encoding="utf-8")
            node = FileReadNode(root)

            cases = [
                (str(outside), "absolute_path"),
                ("../outside.txt", "path_traversal"),
                ("sub/../../outside.txt", "path_traversal"),
                ("C:\\temp\\outside.txt", "absolute_path"),
                ("\\\\server\\share\\outside.txt", "absolute_path"),
            ]
            for raw_path, reason in cases:
                with self.subTest(path=raw_path):
                    with self.assertRaises(NodeConfigError) as caught:
                        node(
                            make_context(
                                {
                                    "kind": "file_read",
                                    "path": raw_path,
                                }
                            )
                        )
                    self.assertEqual(caught.exception.details["reason"], reason)

            with self.assertRaises(NodeConfigError) as caught_write:
                FileWriteNode(root)(
                    make_context(
                        {
                            "kind": "file_write",
                            "path": "../outside.txt",
                            "content": "changed",
                            "overwrite": True,
                        }
                    )
                )
            self.assertEqual(
                caught_write.exception.details["reason"],
                "path_traversal",
            )
            self.assertEqual(outside.read_text(encoding="utf-8"), "outside")

    def test_symlink_escape_is_rejected_for_read_write_and_list(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "root"
            outside = base / "outside"
            root.mkdir()
            outside.mkdir()
            secret = outside / "secret.txt"
            secret.write_text("secret", encoding="utf-8")
            escape_dir = root / "escape"
            try:
                escape_dir.symlink_to(outside, target_is_directory=True)
                (root / "escape.txt").symlink_to(secret)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks are not supported in this environment")

            with self.assertRaises(NodeConfigError) as caught_read:
                FileReadNode(root)(
                    make_context(
                        {
                            "kind": "file_read",
                            "path": "escape/secret.txt",
                        }
                    )
                )
            self.assertEqual(
                caught_read.exception.details["reason"],
                "symlink_escape",
            )

            with self.assertRaises(NodeConfigError) as caught_link:
                FileReadNode(root)(
                    make_context(
                        {
                            "kind": "file_read",
                            "path": "escape.txt",
                        }
                    )
                )
            self.assertEqual(
                caught_link.exception.details["reason"],
                "symlink_escape",
            )

            with self.assertRaises(NodeConfigError) as caught_list:
                FileListNode(root)(
                    make_context(
                        {
                            "kind": "file_list",
                            "path": "escape",
                        }
                    )
                )
            self.assertEqual(
                caught_list.exception.details["reason"],
                "symlink_escape",
            )

            with self.assertRaises(NodeConfigError):
                FileWriteNode(root)(
                    make_context(
                        {
                            "kind": "file_write",
                            "path": "escape/new.txt",
                            "content": "new",
                            "create_parents": True,
                        }
                    )
                )
            self.assertFalse((outside / "new.txt").exists())
            self.assertEqual(secret.read_text(encoding="utf-8"), "secret")

    def test_read_missing_file_and_directory_are_structured_errors(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "folder").mkdir()
            with self.assertRaises(NodeExecutionError) as missing:
                FileReadNode(root)(
                    make_context(
                        {
                            "kind": "file_read",
                            "path": "missing.txt",
                        }
                    )
                )
            self.assertEqual(missing.exception.details["reason"], "not_found")

            with self.assertRaises(NodeExecutionError) as directory_error:
                FileReadNode(root)(
                    make_context(
                        {
                            "kind": "file_read",
                            "path": "folder",
                        }
                    )
                )
            self.assertEqual(
                directory_error.exception.details["reason"],
                "not_a_file",
            )


if __name__ == "__main__":
    unittest.main()
