import copy
import unittest

from flowforge.editor import (
    Conflict,
    MergeResult,
    Presence,
    PresenceTracker,
    VersionVector,
    color_for_user,
    document_from_dict,
    merge_documents,
)


class FakeClock:
    def __init__(self, now=100.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, delta):
        self.now += delta


def _node(node_id, *, node_type="generic", label="", x=0, y=0, config=None, inputs=(), outputs=(), disabled=False):
    return {
        "id": node_id,
        "type": node_type,
        "label": label,
        "position": {"x": x, "y": y},
        "config": copy.deepcopy(config or {}),
        "inputs": [{"id": port_id} for port_id in inputs],
        "outputs": [{"id": port_id} for port_id in outputs],
        "disabled": disabled,
    }


def _edge(edge_id, source, target, source_port="out", target_port="in", *, label="", condition=None):
    return {
        "id": edge_id,
        "source": source,
        "target": target,
        "source_port": source_port,
        "target_port": target_port,
        "label": label,
        "condition": condition,
    }


def _group(group_id, *, label="", node_ids=(), color="#abcdef", collapsed=False):
    return {
        "id": group_id,
        "label": label,
        "node_ids": list(node_ids),
        "color": color,
        "collapsed": collapsed,
    }


def _doc(nodes=None, edges=None, groups=None, *, doc_id="doc-1", version=1):
    nodes = copy.deepcopy(list(nodes or []))
    edges = copy.deepcopy(list(edges or []))
    by_id = {node["id"]: node for node in nodes}
    for edge in edges:
        source = by_id.get(edge["source"])
        target = by_id.get(edge["target"])
        if source is not None and not any(port.get("id") == edge["source_port"] for port in source["outputs"]):
            source["outputs"].append({"id": edge["source_port"]})
        if target is not None and not any(port.get("id") == edge["target_port"] for port in target["inputs"]):
            target["inputs"].append({"id": edge["target_port"]})
    return document_from_dict(
        {
            "id": doc_id,
            "name": "Document",
            "version": version,
            "nodes": nodes,
            "edges": edges,
            "groups": copy.deepcopy(list(groups or [])),
        }
    )


def _node_map(document):
    return {node.id: node for node in document.nodes}


class PresenceTests(unittest.TestCase):
    def test_presence_color_is_deterministic(self):
        first = Presence("alice")
        second = Presence("alice")
        self.assertEqual(first.color, second.color)
        self.assertEqual(first.color, color_for_user("alice"))

    def test_presence_colors_differ_for_common_users(self):
        self.assertNotEqual(color_for_user("alice"), color_for_user("bob"))

    def test_presence_color_is_hex(self):
        color = color_for_user("alice")
        self.assertTrue(color.startswith("#"))
        self.assertEqual(len(color), 7)

    def test_presence_rejects_empty_user_id(self):
        with self.assertRaises(ValueError):
            Presence("")

    def test_presence_accepts_tuple_cursor(self):
        presence = Presence("alice", cursor=(10, 20))
        self.assertEqual(presence.cursor, (10, 20))

    def test_presence_accepts_mapping_cursor(self):
        presence = Presence("alice", cursor={"x": 10, "y": 20})
        self.assertEqual(presence.cursor, {"x": 10, "y": 20})

    def test_presence_rejects_invalid_cursor(self):
        with self.assertRaises(ValueError):
            Presence("alice", cursor=(1, 2, 3))

    def test_presence_normalizes_selection(self):
        presence = Presence("alice", selection=["n2", "n1", "n2"])
        self.assertEqual(presence.selection, frozenset({"n1", "n2"}))

    def test_presence_accepts_single_string_selection(self):
        presence = Presence("alice", selection="n1")
        self.assertEqual(presence.selection, frozenset({"n1"}))

    def test_presence_rejects_invalid_selection(self):
        with self.assertRaises(ValueError):
            Presence("alice", selection=[1])

    def test_presence_to_dict(self):
        presence = Presence("alice", cursor={"x": 5, "y": 6}, selection={"n1"}, last_seen=12)
        self.assertEqual(
            presence.to_dict(),
            {
                "user_id": "alice",
                "color": presence.color,
                "cursor": {"x": 5, "y": 6},
                "selection": ["n1"],
                "last_seen": 12.0,
            },
        )

    def test_tracker_join_uses_injected_clock(self):
        clock = FakeClock(50)
        tracker = PresenceTracker(clock=clock)
        presence = tracker.join("alice")
        self.assertEqual(presence.last_seen, 50.0)

    def test_tracker_join_tracks_user(self):
        tracker = PresenceTracker(clock=FakeClock())
        tracker.join("alice", cursor=(1, 2), selection={"n1"})
        self.assertIn("alice", tracker)
        self.assertEqual(tracker["alice"].cursor, (1, 2))

    def test_tracker_join_existing_refreshes_last_seen(self):
        clock = FakeClock(10)
        tracker = PresenceTracker(clock=clock)
        tracker.join("alice")
        clock.advance(5)
        refreshed = tracker.join("alice", cursor=(3, 4))
        self.assertEqual(refreshed.last_seen, 15.0)
        self.assertEqual(refreshed.color, color_for_user("alice"))

    def test_tracker_leave_removes_user(self):
        tracker = PresenceTracker(clock=FakeClock())
        tracker.join("alice")
        removed = tracker.leave("alice")
        self.assertIsNotNone(removed)
        self.assertNotIn("alice", tracker)

    def test_tracker_leave_missing_returns_none(self):
        tracker = PresenceTracker(clock=FakeClock())
        self.assertIsNone(tracker.leave("nobody"))

    def test_tracker_update_changes_cursor_and_selection(self):
        clock = FakeClock(1)
        tracker = PresenceTracker(clock=clock)
        tracker.join("alice")
        clock.advance(2)
        updated = tracker.update("alice", cursor=(5, 6), selection={"n2"})
        self.assertEqual(updated.cursor, (5, 6))
        self.assertEqual(updated.selection, frozenset({"n2"}))
        self.assertEqual(updated.last_seen, 3.0)

    def test_tracker_update_unknown_user_raises(self):
        tracker = PresenceTracker(clock=FakeClock())
        with self.assertRaises(KeyError):
            tracker.update("missing", cursor=(1, 2))

    def test_tracker_touch_refreshes_timestamp(self):
        clock = FakeClock(5)
        tracker = PresenceTracker(clock=clock)
        tracker.join("alice")
        clock.advance(4)
        touched = tracker.touch("alice")
        self.assertEqual(touched.last_seen, 9.0)

    def test_tracker_expire_keeps_fresh_presence(self):
        clock = FakeClock(0)
        tracker = PresenceTracker(clock=clock, ttl=10)
        tracker.join("alice")
        clock.advance(9)
        self.assertEqual(tracker.expire(), [])
        self.assertIn("alice", tracker)

    def test_tracker_expire_removes_at_ttl(self):
        clock = FakeClock(0)
        tracker = PresenceTracker(clock=clock, ttl=10)
        tracker.join("alice")
        clock.advance(10)
        tracker.expire()
        self.assertNotIn("alice", tracker)

    def test_tracker_expire_returns_removed_presences(self):
        clock = FakeClock(0)
        tracker = PresenceTracker(clock=clock, ttl=5)
        tracker.join("alice")
        clock.advance(6)
        expired = tracker.expire()
        self.assertEqual([presence.user_id for presence in expired], ["alice"])

    def test_tracker_expire_only_removes_stale_users(self):
        clock = FakeClock(0)
        tracker = PresenceTracker(clock=clock, ttl=5)
        tracker.join("old")
        clock.advance(4)
        tracker.join("new")
        clock.advance(2)
        expired = tracker.expire()
        self.assertEqual([presence.user_id for presence in expired], ["old"])
        self.assertIn("new", tracker)

    def test_tracker_active_expires_stale_users(self):
        clock = FakeClock(0)
        tracker = PresenceTracker(clock=clock, ttl=3)
        tracker.join("alice")
        clock.advance(3)
        self.assertEqual(tracker.active(), {})

    def test_tracker_timeout_alias(self):
        clock = FakeClock(0)
        tracker = PresenceTracker(clock=clock, timeout=7)
        self.assertEqual(tracker.ttl, 7.0)

    def test_tracker_presences_property_is_copy(self):
        tracker = PresenceTracker(clock=FakeClock())
        tracker.join("alice")
        snapshot = tracker.presences
        snapshot.clear()
        self.assertIn("alice", tracker)

    def test_tracker_mapping_interface(self):
        tracker = PresenceTracker(clock=FakeClock())
        tracker.join("alice")
        self.assertEqual(len(tracker), 1)
        self.assertEqual(list(tracker), ["alice"])
        self.assertIs(tracker.get("alice"), tracker["alice"])

    def test_tracker_rejects_non_positive_ttl(self):
        with self.assertRaises(ValueError):
            PresenceTracker(ttl=0)

    def test_tracker_rejects_non_callable_clock(self):
        with self.assertRaises(TypeError):
            PresenceTracker(clock=123)


class VersionVectorTests(unittest.TestCase):
    def test_version_vector_empty(self):
        self.assertEqual(VersionVector().to_dict(), {})

    def test_version_vector_mapping_init(self):
        vector = VersionVector({"alice": 2, "bob": 1})
        self.assertEqual(vector.to_dict(), {"alice": 2, "bob": 1})

    def test_version_vector_increment_in_place(self):
        vector = VersionVector()
        returned = vector.increment("alice")
        self.assertIs(returned, vector)
        self.assertEqual(vector["alice"], 1)

    def test_version_vector_increment_amount(self):
        vector = VersionVector({"alice": 2}).increment("alice", 3)
        self.assertEqual(vector["alice"], 5)

    def test_version_vector_increment_rejects_empty_actor(self):
        with self.assertRaises(ValueError):
            VersionVector().increment("")

    def test_version_vector_increment_rejects_zero_amount(self):
        with self.assertRaises(ValueError):
            VersionVector().increment("alice", 0)

    def test_version_vector_rejects_negative_entry(self):
        with self.assertRaises(ValueError):
            VersionVector({"alice": -1})

    def test_version_vector_merge_componentwise_max(self):
        left = VersionVector({"alice": 2, "bob": 1})
        right = VersionVector({"alice": 1, "bob": 3, "carol": 1})
        self.assertEqual(
            left.merge(right).to_dict(),
            {"alice": 2, "bob": 3, "carol": 1},
        )

    def test_version_vector_merge_does_not_mutate_originals(self):
        left = VersionVector({"alice": 2})
        right = VersionVector({"alice": 3})
        left.merge(right)
        self.assertEqual(left["alice"], 2)
        self.assertEqual(right["alice"], 3)

    def test_version_vector_merge_mapping(self):
        merged = VersionVector({"alice": 2}).merge({"alice": 1, "bob": 4})
        self.assertEqual(merged.to_dict(), {"alice": 2, "bob": 4})

    def test_version_vector_merge_inplace(self):
        vector = VersionVector({"alice": 2})
        returned = vector.merge_inplace({"alice": 1, "bob": 4})
        self.assertIs(returned, vector)
        self.assertEqual(vector.to_dict(), {"alice": 2, "bob": 4})

    def test_version_vector_compare_equal(self):
        self.assertEqual(VersionVector({"a": 1}).compare({"a": 1}), "equal")

    def test_version_vector_compare_after(self):
        self.assertEqual(VersionVector({"a": 2}).compare({"a": 1}), "after")

    def test_version_vector_compare_before(self):
        self.assertEqual(VersionVector({"a": 1}).compare({"a": 2}), "before")

    def test_version_vector_compare_concurrent(self):
        left = VersionVector({"a": 1, "b": 0})
        right = VersionVector({"a": 0, "b": 1})
        self.assertEqual(left.compare(right), "concurrent")

    def test_version_vector_dominates_greater(self):
        self.assertTrue(VersionVector({"a": 2, "b": 1}).dominates({"a": 1, "b": 1}))

    def test_version_vector_dominates_equal(self):
        self.assertTrue(VersionVector({"a": 2}).dominates({"a": 2}))

    def test_version_vector_does_not_dominate_concurrent(self):
        self.assertFalse(VersionVector({"a": 2}).dominates({"a": 1, "b": 1}))

    def test_version_vector_concurrent_helper(self):
        left = VersionVector({"a": 1})
        right = VersionVector({"b": 1})
        self.assertTrue(left.concurrent(right))
        self.assertFalse(left.concurrent(left))

    def test_version_vector_to_dict_is_copy(self):
        vector = VersionVector({"a": 1})
        vector.to_dict()["a"] = 99
        self.assertEqual(vector["a"], 1)

    def test_version_vector_equality_with_mapping(self):
        self.assertEqual(VersionVector({"a": 1}), {"a": 1})
        self.assertNotEqual(VersionVector({"a": 1}), {"a": 2})

    def test_version_vector_missing_key_is_zero(self):
        self.assertEqual(VersionVector()["missing"], 0)
        self.assertEqual(VersionVector().get("missing"), 0)

    def test_version_vector_copy_is_independent(self):
        original = VersionVector({"a": 1})
        copied = original.copy().increment("a")
        self.assertEqual(original["a"], 1)
        self.assertEqual(copied["a"], 2)


class MergeDocumentTests(unittest.TestCase):
    def _base_doc(self):
        return _doc(
            [
                _node("n1", node_type="webhook", label="Start", x=0, y=0, config={"method": "POST"}),
                _node("n2", node_type="code", label="Run", x=100, y=0, config={"source": "a"}),
            ],
            [_edge("e1", "n1", "n2")],
            [_group("g1", label="Main", node_ids=["n1", "n2"])],
        )

    def test_merge_no_changes(self):
        base = self._base_doc()
        result = merge_documents(base, base, base)
        self.assertEqual(_node_map(result.document)["n1"], _node_map(base)["n1"])
        self.assertEqual(result.conflicts, ())

    def test_merge_single_side_node_label(self):
        base = self._base_doc()
        ours = _doc(
            [_node("n1", node_type="webhook", label="Changed", config={"method": "POST"}), _node("n2", node_type="code", label="Run", x=100, config={"source": "a"})],
            [_edge("e1", "n1", "n2")],
            [_group("g1", label="Main", node_ids=["n1", "n2"])],
        )
        result = merge_documents(base, ours, base)
        self.assertEqual(_node_map(result.document)["n1"].label, "Changed")
        self.assertIn("node:n1.label", result.auto_merged)

    def test_merge_single_side_node_position(self):
        base = self._base_doc()
        theirs = _doc(
            [_node("n1", node_type="webhook", label="Start", x=50, y=0, config={"method": "POST"}), _node("n2", node_type="code", label="Run", x=100, config={"source": "a"})],
            [_edge("e1", "n1", "n2")],
            [_group("g1", label="Main", node_ids=["n1", "n2"])],
        )
        result = merge_documents(base, base, theirs)
        self.assertEqual(_node_map(result.document)["n1"].position.x, 50)
        self.assertIn("node:n1.position", result.auto_merged)

    def test_merge_single_side_edge_field(self):
        base = self._base_doc()
        theirs = _doc(
            [_node("n1", node_type="webhook", label="Start", config={"method": "POST"}), _node("n2", node_type="code", label="Run", x=100, config={"source": "a"})],
            [_edge("e1", "n1", "n2", label="yes")],
            [_group("g1", label="Main", node_ids=["n1", "n2"])],
        )
        result = merge_documents(base, base, theirs)
        self.assertEqual(result.document.edges[0].label, "yes")
        self.assertIn("edge:e1.label", result.auto_merged)

    def test_merge_single_side_group_field(self):
        base = self._base_doc()
        theirs = _doc(
            [_node("n1", node_type="webhook", label="Start", config={"method": "POST"}), _node("n2", node_type="code", label="Run", x=100, config={"source": "a"})],
            [_edge("e1", "n1", "n2")],
            [_group("g1", label="Renamed", node_ids=["n1", "n2"])],
        )
        result = merge_documents(base, base, theirs)
        self.assertEqual(result.document.groups[0].label, "Renamed")
        self.assertIn("group:g1.label", result.auto_merged)

    def test_merge_same_side_identical_changes_no_conflict(self):
        base = self._base_doc()
        side = _doc(
            [_node("n1", node_type="webhook", label="Same", config={"method": "POST"}), _node("n2", node_type="code", label="Run", x=100, config={"source": "a"})],
            [_edge("e1", "n1", "n2")],
            [_group("g1", label="Main", node_ids=["n1", "n2"])],
        )
        result = merge_documents(base, side, side)
        self.assertEqual(_node_map(result.document)["n1"].label, "Same")
        self.assertEqual(result.conflicts, ())

    def test_merge_conflict_ours_strategy(self):
        base = self._base_doc()
        ours = _doc(
            [_node("n1", node_type="webhook", label="Ours", config={"method": "POST"}), _node("n2", node_type="code", label="Run", x=100, config={"source": "a"})],
            [_edge("e1", "n1", "n2")],
            [_group("g1", label="Main", node_ids=["n1", "n2"])],
        )
        theirs = _doc(
            [_node("n1", node_type="webhook", label="Theirs", config={"method": "POST"}), _node("n2", node_type="code", label="Run", x=100, config={"source": "a"})],
            [_edge("e1", "n1", "n2")],
            [_group("g1", label="Main", node_ids=["n1", "n2"])],
        )
        result = merge_documents(base, ours, theirs, strategy="ours")
        self.assertEqual(_node_map(result.document)["n1"].label, "Ours")
        self.assertEqual(result.conflicts[0].resolution, "ours")

    def test_merge_conflict_theirs_strategy(self):
        base = self._base_doc()
        ours = _doc(
            [_node("n1", node_type="webhook", label="Ours", config={"method": "POST"}), _node("n2", node_type="code", label="Run", x=100, config={"source": "a"})],
            [_edge("e1", "n1", "n2")],
            [_group("g1", label="Main", node_ids=["n1", "n2"])],
        )
        theirs = _doc(
            [_node("n1", node_type="webhook", label="Theirs", config={"method": "POST"}), _node("n2", node_type="code", label="Run", x=100, config={"source": "a"})],
            [_edge("e1", "n1", "n2")],
            [_group("g1", label="Main", node_ids=["n1", "n2"])],
        )
        result = merge_documents(base, ours, theirs, strategy="theirs")
        self.assertEqual(_node_map(result.document)["n1"].label, "Theirs")
        self.assertEqual(result.conflicts[0].resolution, "theirs")

    def test_merge_conflict_record_fields(self):
        base = self._base_doc()
        ours = _doc(
            [_node("n1", node_type="webhook", label="Ours"), _node("n2", node_type="code", label="Run", x=100)],
            [_edge("e1", "n1", "n2")],
            [_group("g1", label="Main", node_ids=["n1", "n2"])],
        )
        theirs = _doc(
            [_node("n1", node_type="webhook", label="Theirs"), _node("n2", node_type="code", label="Run", x=100)],
            [_edge("e1", "n1", "n2")],
            [_group("g1", label="Main", node_ids=["n1", "n2"])],
        )
        conflict = merge_documents(base, ours, theirs).conflicts[0]
        self.assertEqual(conflict.kind, "field")
        self.assertEqual(conflict.entity_type, "node")
        self.assertEqual(conflict.entity_id, "n1")
        self.assertEqual(conflict.field, "label")
        self.assertEqual(conflict.base, "Start")
        self.assertEqual(conflict.ours, "Ours")
        self.assertEqual(conflict.theirs, "Theirs")

    def test_merge_conflict_tracks_multiple_fields(self):
        base = self._base_doc()
        ours = _doc(
            [_node("n1", node_type="webhook", label="Ours", x=10, config={"method": "POST"}), _node("n2", node_type="code", label="Run", x=100, config={"source": "a"})],
            [_edge("e1", "n1", "n2")],
            [_group("g1", label="Main", node_ids=["n1", "n2"])],
        )
        theirs = _doc(
            [_node("n1", node_type="webhook", label="Theirs", x=20, config={"method": "POST"}), _node("n2", node_type="code", label="Run", x=100, config={"source": "a"})],
            [_edge("e1", "n1", "n2")],
            [_group("g1", label="Main", node_ids=["n1", "n2"])],
        )
        result = merge_documents(base, ours, theirs)
        self.assertEqual({conflict.field for conflict in result.conflicts}, {"label", "position.x"})

    def test_merge_config_different_keys_auto(self):
        base = _doc([_node("n1", config={"a": 1, "b": 2})])
        ours = _doc([_node("n1", config={"a": 9, "b": 2})])
        theirs = _doc([_node("n1", config={"a": 1, "b": 8})])
        result = merge_documents(base, ours, theirs)
        self.assertEqual(result.document.nodes[0].config, {"a": 9, "b": 8})
        self.assertEqual(result.conflicts, ())

    def test_merge_config_same_key_conflict(self):
        base = _doc([_node("n1", config={"timeout": 1})])
        ours = _doc([_node("n1", config={"timeout": 2})])
        theirs = _doc([_node("n1", config={"timeout": 3})])
        result = merge_documents(base, ours, theirs, strategy="theirs")
        self.assertEqual(result.document.nodes[0].config["timeout"], 3)
        self.assertEqual(result.conflicts[0].field, "config.timeout")

    def test_merge_position_different_axes_auto(self):
        base = _doc([_node("n1", x=0, y=0)])
        ours = _doc([_node("n1", x=10, y=0)])
        theirs = _doc([_node("n1", x=0, y=20)])
        result = merge_documents(base, ours, theirs)
        self.assertEqual((result.document.nodes[0].position.x, result.document.nodes[0].position.y), (10, 20))
        self.assertEqual(result.conflicts, ())

    def test_merge_position_same_axis_conflict(self):
        base = _doc([_node("n1", x=0, y=0)])
        ours = _doc([_node("n1", x=10, y=0)])
        theirs = _doc([_node("n1", x=20, y=0)])
        result = merge_documents(base, ours, theirs)
        self.assertEqual(result.document.nodes[0].position.x, 10)
        self.assertEqual(result.conflicts[0].field, "position.x")

    def test_merge_add_node_from_ours(self):
        base = _doc([])
        ours = _doc([_node("n1")])
        result = merge_documents(base, ours, base)
        self.assertEqual([node.id for node in result.document.nodes], ["n1"])
        self.assertIn("node:n1", result.auto_merged)

    def test_merge_add_node_from_theirs(self):
        base = _doc([])
        theirs = _doc([_node("n1")])
        result = merge_documents(base, base, theirs)
        self.assertEqual([node.id for node in result.document.nodes], ["n1"])

    def test_merge_add_node_both_same(self):
        base = _doc([])
        added = _doc([_node("n1", label="A")])
        result = merge_documents(base, added, added)
        self.assertEqual(result.document.nodes[0].label, "A")
        self.assertEqual(result.conflicts, ())

    def test_merge_add_node_both_different_conflict(self):
        base = _doc([])
        ours = _doc([_node("n1", label="Ours")])
        theirs = _doc([_node("n1", label="Theirs")])
        result = merge_documents(base, ours, theirs, strategy="theirs")
        self.assertEqual(result.document.nodes[0].label, "Theirs")
        self.assertTrue(result.conflicts)

    def test_merge_delete_node_from_ours(self):
        base = _doc([_node("n1")])
        result = merge_documents(base, _doc([]), base)
        self.assertEqual(result.document.nodes, ())
        self.assertEqual(result.conflicts, ())

    def test_merge_delete_node_from_theirs(self):
        base = _doc([_node("n1")])
        result = merge_documents(base, base, _doc([]))
        self.assertEqual(result.document.nodes, ())

    def test_merge_delete_node_both(self):
        base = _doc([_node("n1")])
        result = merge_documents(base, _doc([]), _doc([]))
        self.assertEqual(result.document.nodes, ())
        self.assertEqual(result.conflicts, ())

    def test_merge_delete_modify_ours_strategy_keeps_deletion(self):
        base = _doc([_node("n1", label="Base")])
        theirs = _doc([_node("n1", label="Modified")])
        result = merge_documents(base, _doc([]), theirs, strategy="ours")
        self.assertEqual(result.document.nodes, ())
        self.assertEqual(result.conflicts[0].kind, "delete_modify")

    def test_merge_delete_modify_theirs_strategy_keeps_modification(self):
        base = _doc([_node("n1", label="Base")])
        theirs = _doc([_node("n1", label="Modified")])
        result = merge_documents(base, _doc([]), theirs, strategy="theirs")
        self.assertEqual(result.document.nodes[0].label, "Modified")

    def test_merge_delete_modify_record(self):
        base = _doc([_node("n1", label="Base")])
        ours = _doc([_node("n1", label="Modified")])
        conflict = merge_documents(base, ours, _doc([])).conflicts[0]
        self.assertEqual(conflict.kind, "delete_modify")
        self.assertEqual(conflict.entity_id, "n1")
        self.assertIsNone(conflict.field)
        self.assertIsNone(conflict.theirs)

    def test_merge_edge_delete_modify_conflict(self):
        base = _doc([_node("a"), _node("b")], [_edge("e1", "a", "b")])
        ours = _doc([_node("a"), _node("b")], [_edge("e1", "a", "b", label="changed")])
        theirs = _doc([_node("a"), _node("b")], [])
        result = merge_documents(base, ours, theirs, strategy="ours")
        self.assertEqual(result.document.edges[0].label, "changed")
        self.assertEqual(result.conflicts[0].entity_type, "edge")

    def test_merge_group_delete_modify_conflict(self):
        base = _doc([_node("a")], groups=[_group("g1", label="Base", node_ids=["a"])])
        ours = _doc([_node("a")], groups=[])
        theirs = _doc([_node("a")], groups=[_group("g1", label="Changed", node_ids=["a"])])
        result = merge_documents(base, ours, theirs, strategy="theirs")
        self.assertEqual(result.document.groups[0].label, "Changed")
        self.assertEqual(result.conflicts[0].entity_type, "group")

    def test_merge_version_is_incremented(self):
        base = _doc([_node("a")], version=3)
        ours = _doc([_node("a", label="Ours")], version=4)
        theirs = _doc([_node("a")], version=5)
        result = merge_documents(base, ours, theirs)
        self.assertEqual(result.document.version, 6)

    def test_merge_invalid_strategy_raises(self):
        base = _doc([])
        with self.assertRaises(ValueError):
            merge_documents(base, base, base, strategy="both")

    def test_merge_invalid_document_type_raises(self):
        with self.assertRaises(TypeError):
            merge_documents(_doc([]), object(), _doc([]))

    def test_merge_result_has_conflicts_property(self):
        base = _doc([_node("a", label="Base")])
        ours = _doc([_node("a", label="Ours")])
        theirs = _doc([_node("a", label="Theirs")])
        result = merge_documents(base, ours, theirs)
        self.assertIsInstance(result, MergeResult)
        self.assertTrue(result.has_conflicts)

    def test_merge_auto_merged_reports_paths(self):
        base = _doc([_node("a", label="Base")])
        ours = _doc([_node("a", label="Ours")])
        result = merge_documents(base, ours, base)
        self.assertIn("node:a.label", result.auto_merged)

    def test_merge_node_disabled_single_change(self):
        base = _doc([_node("a", disabled=False)])
        ours = _doc([_node("a", disabled=True)])
        result = merge_documents(base, ours, base)
        self.assertTrue(result.document.nodes[0].disabled)

    def test_merge_edge_condition_single_change(self):
        base = _doc([_node("a"), _node("b")], [_edge("e1", "a", "b", condition=None)])
        theirs = _doc([_node("a"), _node("b")], [_edge("e1", "a", "b", condition="ok")])
        result = merge_documents(base, base, theirs)
        self.assertEqual(result.document.edges[0].condition, "ok")

    def test_merge_group_collapsed_single_change(self):
        base = _doc([_node("a")], groups=[_group("g1", node_ids=["a"], collapsed=False)])
        theirs = _doc([_node("a")], groups=[_group("g1", node_ids=["a"], collapsed=True)])
        result = merge_documents(base, base, theirs)
        self.assertTrue(result.document.groups[0].collapsed)

    def test_merge_preserves_untouched_nodes(self):
        base = self._base_doc()
        ours = _doc(
            [_node("n1", node_type="webhook", label="Start", config={"method": "GET"}), _node("n2", node_type="code", label="Run", x=100, config={"source": "a"})],
            [_edge("e1", "n1", "n2")],
            [_group("g1", label="Main", node_ids=["n1", "n2"])],
        )
        result = merge_documents(base, ours, base)
        self.assertEqual(_node_map(result.document)["n2"], _node_map(base)["n2"])

    def test_merge_dangling_edge_is_pruned(self):
        base = _doc([_node("a", outputs=("out",)), _node("b", inputs=("in",))])
        ours = _doc(
            [_node("a", outputs=("out",)), _node("b", inputs=("in",))],
            [_edge("e1", "a", "b")],
        )
        theirs = _doc([_node("a")])
        result = merge_documents(base, ours, theirs)
        self.assertEqual(result.document.edges, ())
        self.assertIn("edge:e1", result.auto_merged)

    def test_merge_conflict_is_conflict_instance(self):
        base = _doc([_node("a", label="Base")])
        ours = _doc([_node("a", label="Ours")])
        theirs = _doc([_node("a", label="Theirs")])
        self.assertIsInstance(merge_documents(base, ours, theirs).conflicts[0], Conflict)


if __name__ == "__main__":
    unittest.main()
