"""End-to-end test chaining the v0.3 node library in one workflow."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

from flowforge import (
    EdgeDefinition,
    EmailMessage,
    HandlerRegistry,
    InMemoryWorkflowResolver,
    NodeDefinition,
    RunStatus,
    WorkflowDefinition,
    WorkflowRunner,
    register_builtin_nodes,
)


class FakeEmailTransport:
    def __init__(self) -> None:
        self.sent: list[EmailMessage] = []

    def send(self, message: EmailMessage) -> str:
        self.sent.append(message)
        return "fake-message-1"


class V03EndToEndTests(unittest.TestCase):
    def test_sales_report_workflow(self) -> None:
        child = WorkflowDefinition(
            id="summarize",
            nodes=(
                NodeDefinition(
                    id="child-start", type="trigger", config={"kind": "manual"}
                ),
                NodeDefinition(
                    id="summary",
                    type="action",
                    config={
                        "kind": "set_fields",
                        "source": "{{node_inputs.child-start}}",
                        "fields": {
                            "branch": {"path": "branch"},
                            "groups": {"path": "groups"},
                        },
                    },
                ),
            ),
            edges=(EdgeDefinition(source="child-start", target="summary"),),
        )
        resolver = InMemoryWorkflowResolver()
        resolver.register(child)
        transport = FakeEmailTransport()

        with tempfile.TemporaryDirectory() as tmp:
            registry = register_builtin_nodes(
                HandlerRegistry(),
                file_root=tmp,
                email_transport=transport,
                subworkflow_resolver=resolver,
            )
            workflow = WorkflowDefinition(
                id="sales-report",
                nodes=(
                    NodeDefinition(
                        id="start", type="trigger", config={"kind": "manual"}
                    ),
                    NodeDefinition(
                        id="paid",
                        type="action",
                        config={
                            "kind": "filter_rows",
                            "source": "{{node_inputs.start.rows}}",
                            "conditions": [
                                {
                                    "field": "status",
                                    "operator": "eq",
                                    "value": "paid",
                                }
                            ],
                        },
                    ),
                    NodeDefinition(
                        id="by_region",
                        type="action",
                        config={
                            "kind": "group_aggregate",
                            "source": "{{node_inputs.paid.rows}}",
                            "group_by": "region",
                            "aggregates": {
                                "total": {"op": "sum", "field": "amount"},
                                "orders": {"op": "count"},
                            },
                        },
                    ),
                    NodeDefinition(
                        id="route",
                        type="condition",
                        config={
                            "kind": "switch",
                            "source": "{{node_inputs.by_region}}",
                            "cases": [
                                {
                                    "name": "has_sales",
                                    "conditions": [
                                        {
                                            "field": "count",
                                            "operator": "gt",
                                            "value": 0,
                                        }
                                    ],
                                }
                            ],
                            "default": "empty",
                        },
                    ),
                    NodeDefinition(
                        id="write_report",
                        type="action",
                        config={
                            "kind": "file_write",
                            "path": "report.txt",
                            "content": (
                                "branch={{node_inputs.route.branch}} "
                                "groups={{node_inputs.by_region.count}}"
                            ),
                        },
                    ),
                    NodeDefinition(
                        id="notify",
                        type="action",
                        config={
                            "kind": "send_email",
                            "from": "reports@example.com",
                            "to": "team@example.com",
                            "subject": "Sales report {{node_inputs.route.branch}}",
                            "text": "Report written.",
                        },
                    ),
                    NodeDefinition(
                        id="call_child",
                        type="action",
                        config={
                            "kind": "sub_workflow",
                            "workflow_id": "summarize",
                            "input": {
                                "branch": {"path": "route.branch"},
                                "groups": {"path": "by_region.count"},
                            },
                        },
                    ),
                ),
                edges=(
                    EdgeDefinition(source="start", target="paid"),
                    EdgeDefinition(source="paid", target="by_region"),
                    EdgeDefinition(source="by_region", target="route"),
                    EdgeDefinition(source="route", target="write_report"),
                    EdgeDefinition(source="by_region", target="write_report"),
                    EdgeDefinition(source="route", target="notify"),
                    EdgeDefinition(source="route", target="call_child"),
                    EdgeDefinition(source="by_region", target="call_child"),
                ),
            )
            run = WorkflowRunner(registry).run(
                workflow,
                {
                    "rows": [
                        {"region": "east", "amount": 100, "status": "paid"},
                        {"region": "east", "amount": 50, "status": "paid"},
                        {"region": "west", "amount": 70, "status": "paid"},
                        {"region": "west", "amount": 999, "status": "refunded"},
                    ]
                },
            )

            self.assertEqual(run.status, RunStatus.SUCCEEDED, run.node_runs)
            self.assertEqual(run.outputs["paid"]["count"], 3)
            groups = {
                group["region"]: group
                for group in run.outputs["by_region"]["groups"]
            }
            self.assertEqual(groups["east"]["total"], 150)
            self.assertEqual(groups["east"]["orders"], 2)
            self.assertEqual(groups["west"]["total"], 70)
            self.assertEqual(run.outputs["route"]["branch"], "has_sales")
            self.assertEqual(
                Path(tmp, "report.txt").read_text(encoding="utf-8"),
                "branch=has_sales groups=2",
            )
            self.assertEqual(len(transport.sent), 1)
            self.assertEqual(
                transport.sent[0].subject, "Sales report has_sales"
            )
            self.assertEqual(
                run.outputs["call_child"]["output"],
                {"branch": "has_sales", "groups": 2},
            )


if __name__ == "__main__":
    unittest.main()
