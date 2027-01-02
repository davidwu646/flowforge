"""Tests for label matcher routing, nested trees, and continue semantics."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from flowforge.alerts import (
    Alert,
    AlertRoutingError,
    LabelMatcher,
    Route,
    RouteMatch,
    Router,
    Routing,
)

UTC = timezone.utc
T0 = datetime(2026, 1, 1, tzinfo=UTC)


def make_alert(labels: dict[str, str]) -> Alert:
    return Alert(labels=labels, starts_at=T0)


class RoutingTests(unittest.TestCase):
    def test_exact_match_routes_to_receiver(self) -> None:
        routing = Routing(Route("default", routes=[Route("api", [("service", "api")])]))
        self.assertEqual(routing.route({"service": "api"}), ["api"])

    def test_regex_match_routes_to_receiver(self) -> None:
        routing = Routing(Route("default", routes=[Route("api", [("service", "=~", "api.*")])]))
        self.assertEqual(routing.route({"service": "api-v2"}), ["api"])
        self.assertEqual(routing.route({"service": "web-api"}), ["default"])

    def test_negative_match_routes_to_receiver(self) -> None:
        routing = Routing(Route("default", routes=[Route("non-prod", [("env", "!=", "prod")])]))
        self.assertEqual(routing.route({"env": "dev"}), ["non-prod"])
        self.assertEqual(routing.route({"env": "prod"}), ["default"])
        self.assertEqual(routing.route({}), ["non-prod"])

    def test_multiple_matchers_are_all_required(self) -> None:
        route = Route("api", [("service", "api"), ("env", "=~", "prod|stage")])
        routing = Routing(Route("default", routes=[route]))
        self.assertEqual(routing.route({"service": "api", "env": "prod"}), ["api"])
        self.assertEqual(routing.route({"service": "api", "env": "dev"}), ["default"])

    def test_nested_child_overrides_parent_receiver(self) -> None:
        tree = Route(
            "default",
            routes=[
                Route(
                    "prod",
                    [("env", "prod")],
                    routes=[
                        Route("api", [("service", "api")]),
                        Route("web", [("service", "web")]),
                    ],
                )
            ],
        )
        routing = Routing(tree)
        self.assertEqual(routing.route({"env": "prod", "service": "api"}), ["api"])
        self.assertEqual(routing.route({"env": "prod", "service": "web"}), ["web"])

    def test_parent_receiver_used_when_no_child_matches(self) -> None:
        tree = Route(
            "default",
            routes=[
                Route(
                    "prod",
                    [("env", "prod")],
                    routes=[Route("api", [("service", "api")])],
                )
            ],
        )
        routing = Routing(tree)
        self.assertEqual(routing.route({"env": "prod", "service": "db"}), ["prod"])

    def test_root_receiver_used_as_catch_all(self) -> None:
        routing = Routing(Route("default", routes=[Route("api", [("service", "api")])]))
        self.assertEqual(routing.route({"service": "worker"}), ["default"])

    def test_root_matcher_mismatch_returns_no_receiver(self) -> None:
        routing = Routing(Route("default", [("env", "prod")], routes=[Route("api", [("service", "api")])]))
        self.assertEqual(routing.route({"env": "dev", "service": "api"}), [])

    def test_continue_false_stops_sibling_matching(self) -> None:
        tree = Route(
            "default",
            routes=[
                Route("first", [("service", "api")]),
                Route("second", [("env", "prod")]),
            ],
        )
        routing = Routing(tree)
        self.assertEqual(routing.route({"service": "api", "env": "prod"}), ["first"])

    def test_continue_true_matches_multiple_siblings(self) -> None:
        tree = Route(
            "default",
            routes=[
                Route("first", [("service", "api")], continue_matching=True),
                Route("second", [("env", "prod")], continue_matching=True),
                Route("third", [("service", "api")]),
            ],
        )
        routing = Routing(tree)
        self.assertEqual(routing.route({"service": "api", "env": "prod"}), ["first", "second", "third"])

    def test_continue_true_skips_non_matching_sibling(self) -> None:
        tree = Route(
            "default",
            routes=[
                Route("first", [("service", "api")], continue_matching=True),
                Route("second", [("env", "prod")]),
            ],
        )
        routing = Routing(tree)
        self.assertEqual(routing.route({"service": "api", "env": "dev"}), ["first"])

    def test_nested_continue_controls_only_that_level(self) -> None:
        tree = Route(
            "default",
            routes=[
                Route(
                    "prod",
                    [("env", "prod")],
                    routes=[
                        Route("api", [("service", "api")], continue_matching=True),
                        Route("critical", [("severity", "critical")]),
                    ],
                )
            ],
        )
        routing = Routing(tree)
        labels = {"env": "prod", "service": "api", "severity": "critical"}
        self.assertEqual(routing.route(labels), ["api", "critical"])

    def test_continue_on_top_level_route_without_root(self) -> None:
        routing = Routing(
            routes=[
                Route("first", [("env", "prod")], continue_matching=True),
                Route("second", [("service", "api")]),
            ]
        )
        self.assertEqual(routing.route({"env": "prod", "service": "api"}), ["first", "second"])

    def test_top_level_route_without_continue_stops(self) -> None:
        routing = Routing(
            routes=[
                Route("first", [("env", "prod")]),
                Route("second", [("service", "api")]),
            ]
        )
        self.assertEqual(routing.route({"env": "prod", "service": "api"}), ["first"])

    def test_duplicate_receivers_are_deduplicated(self) -> None:
        tree = Route(
            "default",
            routes=[
                Route("team", [("service", "api")], continue_matching=True),
                Route("team", [("env", "prod")]),
            ],
        )
        routing = Routing(tree)
        self.assertEqual(routing.route({"service": "api", "env": "prod"}), ["team"])

    def test_route_accepts_alert_and_helpers(self) -> None:
        routing = Routing(Route("default", routes=[Route("api", [("service", "api")])]))
        alert = make_alert({"service": "api"})
        self.assertEqual(routing.route_alert(alert), ["api"])
        self.assertEqual(routing.receivers(alert), ["api"])
        self.assertEqual(routing.match(alert), ["api"])
        self.assertEqual(routing(alert), ["api"])

    def test_match_details_and_matched_routes(self) -> None:
        api = Route("api", [("service", "api")])
        routing = Routing(Route("default", routes=[api]))
        details = routing.match_details({"service": "api"})
        self.assertEqual(details, (RouteMatch("api", api),))
        self.assertEqual(routing.matched_routes({"service": "api"}), (api,))

    def test_route_serialization_roundtrip(self) -> None:
        route = Route(
            "default",
            [("env", "=~", "prod.*")],
            routes=[Route("api", [("service", "api")], continue_matching=True)],
        )
        restored = Route.from_dict(route.to_dict())
        self.assertEqual(restored, route)

    def test_route_continue_aliases(self) -> None:
        first = Route("a", continue_=True)
        second = Route("b", **{"continue": True})
        self.assertTrue(first.continue_matching)
        self.assertTrue(first.continue_)
        self.assertTrue(second.continue_matching)

    def test_route_rejects_invalid_fields(self) -> None:
        with self.assertRaises(AlertRoutingError):
            Route("")
        with self.assertRaises(AlertRoutingError):
            Route("a", continue_matching="yes")  # type: ignore[arg-type]
        with self.assertRaises(AlertRoutingError):
            Route("a", routes="not-routes")
        with self.assertRaises(AlertRoutingError):
            Route("a", routes=["not-a-route"])  # type: ignore[list-item]
        with self.assertRaises(AlertRoutingError):
            Route("a", unknown=True)
        with self.assertRaises(AlertRoutingError):
            Route("a", continue_=True, **{"continue": True})

    def test_route_from_dict_validation(self) -> None:
        with self.assertRaises(AlertRoutingError):
            Route.from_dict({})
        with self.assertRaises(AlertRoutingError):
            Route.from_dict({"receiver": "a", "matchers": "bad"})
        with self.assertRaises(AlertRoutingError):
            Route.from_dict({"receiver": "a", "routes": "bad"})

    def test_routing_accepts_receiver_and_top_level_routes(self) -> None:
        routing = Routing(receiver="default", routes=[Route("api", [("service", "api")])])
        self.assertIsNotNone(routing.root)
        self.assertEqual(routing.route({"service": "api"}), ["api"])
        self.assertEqual(routing.route({"service": "db"}), ["default"])

    def test_routing_rejects_conflicting_root_configuration(self) -> None:
        with self.assertRaises(AlertRoutingError):
            Routing(Route("a"), receiver="b")
        with self.assertRaises(AlertRoutingError):
            Routing("not-a-route")  # type: ignore[arg-type]
        with self.assertRaises(AlertRoutingError):
            Routing(matchers=[("a", "b")])
        with self.assertRaises(AlertRoutingError):
            Routing(routes="bad")  # type: ignore[arg-type]
        with self.assertRaises(AlertRoutingError):
            Routing(routes=["bad"])  # type: ignore[list-item]

    def test_routing_rejects_invalid_target(self) -> None:
        routing = Routing(Route("default"))
        with self.assertRaises(AlertRoutingError):
            routing.route(["service", "api"])  # type: ignore[arg-type]

    def test_router_alias_and_properties(self) -> None:
        root = Route("default")
        routing = Router(root)
        self.assertIs(Router, Routing)
        self.assertEqual(routing.root, root)
        self.assertEqual(routing.routes, (root,))

    def test_label_matcher_accepts_mapping_and_object(self) -> None:
        routing = Routing(
            Route("default", routes=[Route("api", [LabelMatcher("service", "api")])])
        )
        self.assertEqual(routing.route({"service": "api"}), ["api"])


if __name__ == "__main__":
    unittest.main()
