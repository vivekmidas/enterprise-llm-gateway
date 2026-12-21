import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.types.common import NodeInput
from app.nodes.built_in.mails.mail_reader_tool import MailReaderTool
from app.nodes.built_in.set_variable import SetVariableNode
from app.nodes.built_in.webhook.base.scheduler_agent.scheduler_node import SchedulerAgent
from app.nodes.properties import property_entries_to_dict
from app.nodes.registry import NodesRegistry
from app.utils.state import WorkflowState
from app.workflows.service import build_workflow_graph, compile_workflow_graph


def _make_mail_tool() -> MailReaderTool:
    node = MailReaderTool(name="mail_reader_tool", description="Inbox reader", properties={})
    node.user_properties = property_entries_to_dict(node.user_properties)
    node.system_properties = property_entries_to_dict(node.system_properties)
    return node


def _inp(data: dict, config: dict) -> NodeInput:
    return NodeInput(trace_id="trace-mail", data=json.dumps(data), config=config, context={}, metadata={})


@pytest.mark.asyncio
async def test_positive_mock_provider_filters():
    tool = _make_mail_tool()

    unread = await tool.execute(_inp({}, {"provider": "mock", "unread_only": True}))
    assert unread.status == "success"
    parsed = json.loads(unread.data)
    assert parsed["provider"] == "mock"
    assert parsed["count"] == 2
    assert all(not m["is_read"] for m in parsed["messages"])

    filtered = await tool.execute(_inp({"subject_contains": "invoice", "unread_only": True}, {"provider": "mock"}))
    assert filtered.status == "success"
    f_parsed = json.loads(filtered.data)
    assert f_parsed["count"] == 1
    assert f_parsed["messages"][0]["from"] == "billing@acme.example"


@pytest.mark.asyncio
async def test_positive_outlook_graph_mocked():
    tool = _make_mail_tool()
    mock_resp = MagicMock(status_code=200)
    mock_resp.json.return_value = {
        "value": [
            {
                "id": "ol-1",
                "subject": "Urgent Room Maintenance",
                "from": {"emailAddress": {"address": "guest@hotel.example"}},
                "toRecipients": [{"emailAddress": {"address": "concierge@gateway.com"}}],
                "receivedDateTime": "2026-12-22T01:00:00Z",
                "bodyPreview": "AC not cooling in Room 402.",
                "isRead": False,
            }
        ]
    }
    mock_client = AsyncMock()
    mock_client.get = AsyncMock(return_value=mock_resp)
    mock_cm = AsyncMock()
    mock_cm.__aenter__.return_value = mock_client

    with patch("app.nodes.built_in.mails.mail_reader_tool.mail_reader_tool.httpx.AsyncClient", return_value=mock_cm):
        out = await tool.execute(_inp({}, {"provider": "outlook_graph", "outlook_access_token": "tok-123"}))

    assert out.status == "success"
    parsed = json.loads(out.data)
    assert parsed["count"] == 1
    assert parsed["messages"][0]["subject"] == "Urgent Room Maintenance"
    assert parsed["messages"][0]["from"] == "guest@hotel.example"


@pytest.mark.asyncio
async def test_negative_missing_provider_credentials_and_invalid_provider():
    tool = _make_mail_tool()

    for cfg, expected_violation in [
        ({"provider": "bogus"}, "invalid_provider"),
        ({"provider": "imap"}, "missing_imap_config"),
        ({"provider": "gmail_oauth"}, "missing_gmail_config"),
        ({"provider": "outlook_graph"}, "missing_outlook_config"),
    ]:
        out = await tool.execute(_inp({}, cfg))
        assert out.status == "failure" and out.error_code == 400
        assert expected_violation in out.violations


@pytest.mark.asyncio
async def test_workflow_scheduler_to_mail_reader_to_set_variable():
    sched = SchedulerAgent(name="scheduler_agent", description="Scheduler", properties={})
    sched.user_properties = property_entries_to_dict(sched.user_properties)
    sched.system_properties = property_entries_to_dict(sched.system_properties)
    mail = _make_mail_tool()
    set_var = SetVariableNode(name="set_variable", description="Vars", properties={})
    set_var.user_properties = property_entries_to_dict(set_var.user_properties)
    set_var.system_properties = property_entries_to_dict(set_var.system_properties)

    NodesRegistry._nodes["scheduler_agent"] = sched
    NodesRegistry._nodes["mail_reader_tool"] = mail
    NodesRegistry._nodes["set_variable"] = set_var

    fake_entry = SimpleNamespace(is_enabled=True, properties={}, system_properties={}, user_properties={})
    fake_cache = {
        "nodes": {"scheduler_agent": fake_entry, "mail_reader_tool": fake_entry, "set_variable": fake_entry},
        "customer_nodes": {"scheduler_agent": fake_entry, "mail_reader_tool": fake_entry, "set_variable": fake_entry},
        "workflow_properties": {},
    }

    agent_config = {
        "id": "wf-mail-poll-test",
        "version": "1.0.0",
        "customer_id": "test-tenant",
        "nodes_structure": [
            {
                "id": "poll_sched",
                "type": "TRIGGER",
                "data": {
                    "name": "scheduler_agent",
                    "properties": {"schedule_mode": "interval", "interval_value": 5, "interval_unit": "minutes", "payload_template": {"unread_only": True}},
                },
            },
            {"id": "read_inbox", "type": "TOOL", "data": {"name": "mail_reader_tool", "properties": {"provider": "mock"}}},
            {
                "id": "inbox_vars",
                "type": "NODE",
                "data": {
                    "name": "set_variable",
                    "properties": {
                        "variables": [
                            {"name": "unread_count", "type": "number", "source_mode": "expression", "value": "input_data.count", "scope": "context"},
                            {"name": "has_mail", "type": "boolean", "source_mode": "expression", "value": "vars.unread_count > 0", "scope": "output"},
                        ]
                    },
                },
            },
        ],
        "edges": [
            {"source": "poll_sched", "target": "read_inbox", "condition": "success"},
            {"source": "read_inbox", "target": "inbox_vars", "condition": "success"},
        ],
    }

    with patch("app.workflows.service.get_or_populate_cache", new=AsyncMock(return_value=fake_cache)):
        app = compile_workflow_graph(build_workflow_graph(agent_config))
        res = await app.ainvoke(WorkflowState(trace_id="trace-mail-wf", content="{}", masked_content="{}", context={}, metadata={}))

    assert [r["node_id"] for r in res["agents_executed"]] == ["poll_sched", "read_inbox", "inbox_vars"]
    assert res["agents_executed"][2]["output"] == {"unread_count": 2, "has_mail": True}
    assert res["context"]["state"]["unread_count"] == 2
