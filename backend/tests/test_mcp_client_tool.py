import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.types.common import NodeInput
from app.nodes.built_in.mcp_client_tool import MCPClientTool
from app.nodes.properties import property_entries_to_dict
from app.nodes.registry import NodesRegistry
from app.utils.state import WorkflowState
from app.workflows.service import build_workflow_graph, compile_workflow_graph


def _make_mcp_tool() -> MCPClientTool:
    node = MCPClientTool(name="mcp_client_tool", description="External MCP Client", properties={})
    node.user_properties = property_entries_to_dict(node.user_properties)
    node.system_properties = property_entries_to_dict(node.system_properties)
    return node


def _inp(data: dict, config: dict) -> NodeInput:
    return NodeInput(trace_id="trace-mcp", data=json.dumps(data), config=config, context={}, metadata={})


def _mock_http_cm(status_code: int, json_body: dict):
    resp = MagicMock(status_code=status_code)
    resp.json.return_value = json_body
    client = AsyncMock()
    client.post = AsyncMock(return_value=resp)
    cm = AsyncMock()
    cm.__aenter__.return_value = client
    return cm, client


@pytest.mark.asyncio
async def test_positive_list_tools_filters_by_allowlist():
    tool = _make_mcp_tool()
    cm, client = _mock_http_cm(
        200,
        {
            "jsonrpc": "2.0",
            "id": "1",
            "result": {
                "tools": [
                    {"name": "jira_get_issue"},
                    {"name": "jira_delete_project"},
                ]
            },
        },
    )
    with patch("app.nodes.built_in.mcp_client_tool.mcp_client_tool.httpx.AsyncClient", return_value=cm):
        out = await tool.execute(
            _inp(
                {"operation": "list_tools"},
                {
                    "server_url": "https://mcp.atlassian.example/v1/mcp",
                    "auth_type": "bearer",
                    "auth_token": "tok-123",
                    "allowed_hosts": "mcp.atlassian.example",
                    "allowed_tools": "jira_get_issue",
                },
            )
        )
    assert out.status == "success"
    parsed = json.loads(out.data)
    assert [t["name"] for t in parsed["result"]["tools"]] == ["jira_get_issue"]
    sent_headers = client.post.call_args.kwargs["headers"]
    assert sent_headers["Authorization"] == "Bearer tok-123"


@pytest.mark.asyncio
async def test_positive_call_tool_and_rpc_error():
    tool = _make_mcp_tool()
    cm, client = _mock_http_cm(
        200,
        {"jsonrpc": "2.0", "id": "2", "result": {"content": [{"type": "text", "text": "JIRA-42: OPEN"}], "isError": False}},
    )
    with patch("app.nodes.built_in.mcp_client_tool.mcp_client_tool.httpx.AsyncClient", return_value=cm):
        ok = await tool.execute(
            _inp(
                {"operation": "call_tool", "tool_name": "jira_get_issue", "arguments": {"issue_key": "JIRA-42"}},
                {"server_url": "https://mcp.atlassian.example/v1/mcp", "auth_type": "none"},
            )
        )
    assert ok.status == "success"
    assert json.loads(ok.data)["tool_name"] == "jira_get_issue"
    assert client.post.call_args.kwargs["json"]["method"] == "tools/call"

    err_cm, _ = _mock_http_cm(200, {"jsonrpc": "2.0", "id": "3", "error": {"code": -32602, "message": "Invalid params"}})
    with patch("app.nodes.built_in.mcp_client_tool.mcp_client_tool.httpx.AsyncClient", return_value=err_cm):
        err = await tool.execute(
            _inp({"operation": "list_tools"}, {"server_url": "https://mcp.atlassian.example/v1/mcp", "auth_type": "none"})
        )
    assert err.status == "failure" and err.error_code == 502 and "mcp_rpc_error" in err.violations


@pytest.mark.asyncio
async def test_negative_security_allowlists_and_validation():
    tool = _make_mcp_tool()

    # SSRF host guard -> 403
    host_bad = await tool.execute(
        _inp({}, {"server_url": "http://169.254.169.254/mcp", "allowed_hosts": "mcp.atlassian.example"})
    )
    assert host_bad.status == "failure" and host_bad.error_code == 403

    # Remote tool allowlist guard -> 403
    tool_bad = await tool.execute(
        _inp(
            {"operation": "call_tool", "tool_name": "jira_delete_project"},
            {"server_url": "https://mcp.atlassian.example/v1/mcp", "allowed_tools": "jira_get_issue"},
        )
    )
    assert tool_bad.status == "failure" and tool_bad.error_code == 403

    # Missing server_url -> 400
    missing_url = await tool.execute(_inp({}, {}))
    assert missing_url.status == "failure" and missing_url.error_code == 400

    # Missing uri for read_resource -> 400
    missing_uri = await tool.execute(
        _inp({"operation": "read_resource"}, {"server_url": "https://mcp.atlassian.example/v1/mcp"})
    )
    assert missing_uri.status == "failure" and missing_uri.error_code == 400


@pytest.mark.asyncio
async def test_workflow_execution_with_mcp_client_tool():
    tool = _make_mcp_tool()
    NodesRegistry._nodes["mcp_client_tool"] = tool
    fake_entry = SimpleNamespace(is_enabled=True, properties={}, system_properties={}, user_properties={})
    fake_cache = {
        "nodes": {"mcp_client_tool": fake_entry},
        "customer_nodes": {"mcp_client_tool": fake_entry},
        "workflow_properties": {},
    }
    agent_config = {
        "id": "wf-mcp-client-test",
        "version": "1.0.0",
        "customer_id": "test-tenant",
        "nodes_structure": [
            {
                "id": "call_jira",
                "type": "TOOL",
                "data": {
                    "name": "mcp_client_tool",
                    "properties": {
                        "server_url": "https://mcp.atlassian.example/v1/mcp",
                        "operation": "call_tool",
                        "tool_name": "jira_get_issue",
                        "auth_type": "none",
                    },
                },
            }
        ],
        "edges": [],
    }
    cm, _ = _mock_http_cm(200, {"jsonrpc": "2.0", "id": "4", "result": {"key": "JIRA-101", "status": "In Progress"}})
    with (
        patch("app.workflows.service.get_or_populate_cache", new=AsyncMock(return_value=fake_cache)),
        patch("app.nodes.built_in.mcp_client_tool.mcp_client_tool.httpx.AsyncClient", return_value=cm),
    ):
        app = compile_workflow_graph(build_workflow_graph(agent_config))
        res = await app.ainvoke(
            WorkflowState(trace_id="trace-mcp-wf", content='{"arguments":{"issue_key":"JIRA-101"}}', masked_content="{}", context={}, metadata={})
        )
    assert res["agents_executed"][0]["node_id"] == "call_jira"
    assert res["agents_executed"][0]["output"]["result"]["key"] == "JIRA-101"
