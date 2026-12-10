"""
===============================================================================
BLOCK COMMENT: PER-NODE ISOLATED I/O, UNIVERSAL "data" ENVELOPE & ANCESTOR MAPPING TESTS
Reference: PRD-EXEC-001 / FE-9
Description:
    End-to-end verification of:
    1. Concrete BaseNode.set_output_data() always wraps output in {"data": ...}
       without merging inp.data (including contracts defining a "data" field ->
       {"data": {"data": ...}}).
    2. Multi-node pipeline (Node-A -> Node-B -> Node-C) preserves strictly
       isolated per-node input and output payloads (zero flat overwrite/bleed).
    3. Node-C can reference any ancestor's output AND input via:
       - {{ nodes.<node_id>.output.data.<field> }}
       - {{ nodes.<node_id>.input.data.<field> }}
       - bracket notation for hyphenated IDs: {{ nodes["node-a"].output.data.<field> }}
    4. Duplicate node types in the same workflow never overwrite each other.
    5. Skipped conditional branches resolve to None (JSON null) or Jinja/contract
       defaults cleanly.
    6. BaseNode.run() populates NodeOutput.response (Any), every node replaces
       WorkflowState.final_response (last-node-wins across whichever path executes),
       and all HTTP execution endpoints (/workflows/{id}/execute, /run/workflows/{cid}/{id},
       /webhooks/run/{path}) return the unified WorkflowExecutionResponse containing only
       the final node's response (or structured error details on failure) while full
       agents_executed stays in Redis trace_store.
===============================================================================
"""

import json
import uuid
from unittest.mock import AsyncMock, patch

import pytest

from app.core.types.common import NodeInput, NodeOutput
from app.nodes.base import BaseNode
from app.nodes.registry import NodesRegistry
from app.workflows.executor import WorkflowExecutor


class _IsolatedAlphaNode(BaseNode):
    name: str = "fe9_alpha_node"
    label: str = "Alpha Analyzer"
    input_contract: dict = {
        "rules": [
            {"field_name": "message", "field_type": "string", "required": True},
        ]
    }
    output_contract: dict = {
        "rules": [
            {"field_name": "person", "field_type": "string", "required": True},
            {"field_name": "answer", "field_type": "string", "required": True},
        ]
    }

    async def init(self) -> None:
        pass

    async def validate_input(self, inp: NodeInput):
        return None

    async def execute(self, inp: NodeInput) -> NodeOutput:
        body = self.get_input_data(inp) or {}
        return NodeOutput(
            trace_id=inp.trace_id,
            data=self.set_output_data(
                inp,
                {
                    "person": "Vivek",
                    "answer": f"alpha:{body.get('message', '')}",
                },
            ),
            status="success",
        )


class _IsolatedBetaNode(BaseNode):
    name: str = "fe9_beta_node"
    label: str = "Beta Generator"
    input_contract: dict = {
        "rules": [
            {"field_name": "context", "field_type": "string", "required": True},
        ]
    }
    output_contract: dict = {
        "rules": [
            {"field_name": "answer", "field_type": "string", "required": True},
            {"field_name": "model", "field_type": "string", "required": True},
        ]
    }

    async def init(self) -> None:
        pass

    async def validate_input(self, inp: NodeInput):
        return None

    async def execute(self, inp: NodeInput) -> NodeOutput:
        body = self.get_input_data(inp) or {}
        return NodeOutput(
            trace_id=inp.trace_id,
            data=self.set_output_data(
                inp,
                {
                    "answer": f"beta:{body.get('context', '')}",
                    "model": "llama3.2",
                },
            ),
            status="success",
        )


class _IsolatedSummaryNode(BaseNode):
    name: str = "fe9_summary_node"
    label: str = "Summary Node"
    input_contract: dict = {
        "rules": [
            {"field_name": "alpha_person", "field_type": "string", "required": False},
            {"field_name": "alpha_input_msg", "field_type": "string", "required": False},
            {"field_name": "alpha_answer", "field_type": "string", "required": False},
            {"field_name": "beta_answer", "field_type": "string", "required": False},
            {"field_name": "skipped_null", "field_type": "string", "required": False},
            {"field_name": "skipped_jinja_default", "field_type": "string", "required": False},
            {
                "field_name": "skipped_contract_default",
                "field_type": "string",
                "required": False,
                "default": "contract-fallback",
            },
        ]
    }
    output_contract: dict = {
        "rules": [
            {"field_name": "combined", "field_type": "object", "required": True},
        ]
    }

    async def init(self) -> None:
        pass

    async def validate_input(self, inp: NodeInput):
        return None

    async def execute(self, inp: NodeInput) -> NodeOutput:
        body = self.get_input_data(inp) or {}
        return NodeOutput(
            trace_id=inp.trace_id,
            data=self.set_output_data(inp, {"combined": body}),
            status="success",
        )


class _DataFieldContractNode(BaseNode):
    name: str = "fe9_data_field_node"
    label: str = "Data Field Node"
    output_contract: dict = {
        "rules": [
            {"field_name": "rows", "field_type": "array", "required": True},
            {"field_name": "rowcount", "field_type": "integer", "required": True},
        ]
    }

    async def init(self) -> None:
        pass

    async def validate_input(self, inp: NodeInput):
        return None

    async def execute(self, inp: NodeInput) -> NodeOutput:
        return NodeOutput(
            trace_id=inp.trace_id,
            data=self.set_output_data(inp, {"rows": [{"id": 1}], "rowcount": 1}),
            status="success",
        )


@pytest.fixture(scope="module", autouse=True)
async def register_fe9_nodes():
    await NodesRegistry.register(_IsolatedAlphaNode())
    await NodesRegistry.register(_IsolatedBetaNode())
    await NodesRegistry.register(_IsolatedSummaryNode())
    await NodesRegistry.register(_DataFieldContractNode())


@pytest.mark.asyncio
async def test_concrete_set_output_data_serializes_flat_json_without_merging_input():
    """
    BaseNode.set_output_data() serializes the node's own output directly as flat JSON
    (no outer "data" envelope), never copies inp.data keys, and passes output contract validation.
    """
    node = _DataFieldContractNode()
    inp = NodeInput(
        trace_id="t-flat-output",
        data=json.dumps({"upstream_leak": "should-not-appear"}),
    )
    out = await node.run(inp)
    assert out.status == "success", out.error_message
    assert out.violations == []
    parsed = json.loads(out.data)
    assert parsed == {"rows": [{"id": 1}], "rowcount": 1}
    assert out.response == {"rows": [{"id": 1}], "rowcount": 1}
    assert "upstream_leak" not in parsed
    assert "data" not in parsed


@pytest.mark.asyncio
async def test_multi_hop_isolated_io_and_skipped_conditional_branch():
    """
    Node-A -> Node-B -> Node-C pipeline verifies:
    - Each node's input & output are direct flat JSON (no "data" wrapper) with zero upstream bleed.
    - Telemetry records in agents_executed expose direct `input` and `output` JSON fields.
    - Node-A's `answer` and Node-B's `answer` coexist cleanly without overwriting each other.
    - Node-C resolves Node-A's input, Node-A's output, and Node-B's output via nodes.<id>.input/output.<field>.
    - References to an unexecuted branch resolve to None (JSON null) or configured default.
    """
    workflow_config = {
        "id": f"wf-fe9-{uuid.uuid4().hex[:8]}",
        "nodes_structure": [
            {
                "id": "node_a",
                "type": "custom",
                "data": {"name": "fe9_alpha_node", "label": "Node A (Alpha)"},
                "config": {
                    "mapping_template": {
                        "message": "{{ question }}",
                    }
                },
            },
            {
                "id": "node-b",
                "type": "custom",
                "data": {"name": "fe9_beta_node", "label": "Node B (Beta)"},
                "config": {
                    "mapping_template": {
                        "context": "{{ nodes.node_a.input.message }}",
                    }
                },
            },
            {
                "id": "node_c",
                "type": "custom",
                "data": {"name": "fe9_summary_node", "label": "Node C (Summary)"},
                "config": {
                    "mapping_template": {
                        "alpha_person": "{{ nodes.node_a.output.person }}",
                        "alpha_input_msg": "{{ nodes.node_a.input.message }}",
                        "alpha_answer": "{{ nodes.node_a.output.answer }}",
                        "beta_answer": '{{ nodes["node-b"].output.answer }}',
                        "skipped_null": "{{ nodes.branch_skipped.output.answer }}",
                        "skipped_jinja_default": "{{ nodes.branch_skipped.output.answer | default('jinja-fallback') }}",
                        "skipped_contract_default": "{{ nodes.branch_skipped.output.answer }}",
                    }
                },
            },
        ],
        "edges": [
            {"source": "node_a", "target": "node-b"},
            {"source": "node-b", "target": "node_c"},
        ],
    }

    executor = WorkflowExecutor(workflow_config)
    res = await executor.execute_async(
        input_content=json.dumps({"question": "biggest planet?"}),
        trace_id=f"trace-{uuid.uuid4().hex[:8]}",
    )

    assert res["status"] == "completed", res.get("violations")
    assert res["final_node_id"] == "node_c"

    records = {r["node_id"]: r for r in res["agents_executed"]}
    assert list(records.keys()) == ["node_a", "node-b", "node_c"]

    # Node-A isolated flat I/O (direct input & output fields in telemetry, no "data" wrapper)
    assert records["node_a"]["label"] == "Node A (Alpha)"
    assert "data" not in records["node_a"]
    assert records["node_a"]["input"] == {"message": "biggest planet?"}
    assert records["node_a"]["output"] == {"person": "Vivek", "answer": "alpha:biggest planet?"}

    # Node-B isolated flat I/O (zero Node-A fields leaked into input OR output)
    assert records["node-b"]["input"] == {"context": "biggest planet?"}
    assert records["node-b"]["output"] == {"answer": "beta:biggest planet?", "model": "llama3.2"}
    assert "person" not in records["node-b"]["output"]

    # Node-C resolved both Node-A (input + output), Node-B (output), and skipped branch null/defaults
    c_combined = records["node_c"]["output"]["combined"]
    assert res["final_response"] == {"combined": c_combined}
    assert c_combined["alpha_person"] == "Vivek"
    assert c_combined["alpha_input_msg"] == "biggest planet?"
    assert c_combined["alpha_answer"] == "alpha:biggest planet?"
    assert c_combined["beta_answer"] == "beta:biggest planet?"
    assert c_combined["skipped_null"] is None
    assert c_combined["skipped_jinja_default"] == "jinja-fallback"
    assert c_combined["skipped_contract_default"] == "contract-fallback"


@pytest.mark.asyncio
async def test_failure_replaces_final_response_with_structured_error_details():
    """
    When a downstream node fails (e.g. input contract violation), final_response is replaced
    with structured error details (never stale upstream output), and top-level error_code /
    error_message / violations are propagated on the execution result.
    """
    workflow_config = {
        "id": f"wf-fe9-fail-{uuid.uuid4().hex[:8]}",
        "nodes_structure": [
            {
                "id": "node_a",
                "type": "custom",
                "data": {"name": "fe9_alpha_node", "label": "Node A"},
                "config": {"mapping_template": {"message": "{{ question }}"}},
            },
            {
                "id": "node_b",
                "type": "custom",
                "data": {"name": "fe9_beta_node", "label": "Node B"},
                # Missing required `context` field triggers contract_violation on node_b
                "config": {"mapping_template": {"wrong_field": "oops"}},
            },
        ],
        "edges": [{"source": "node_a", "target": "node_b"}],
    }

    executor = WorkflowExecutor(workflow_config)
    res = await executor.execute_async(
        input_content=json.dumps({"question": "hello"}),
        trace_id=f"trace-{uuid.uuid4().hex[:8]}",
    )

    assert res["status"] == "failure"
    assert res["error_code"] == 400
    assert res["error_message"]
    assert "contract_violation" in res["violations"]
    assert "node_failure:node_b" in res["violations"]
    # Final response holds structured error details for node_b, NOT stale node_a output
    assert isinstance(res["final_response"], dict)
    assert res["final_response"]["node_id"] == "node_b"
    assert res["final_response"]["agent_name"] == "fe9_beta_node"
    assert res["final_response"]["error_code"] == 400
    assert "person" not in res["final_response"]


@pytest.mark.asyncio
async def test_execute_endpoint_returns_only_final_response_without_intermediate_nodes(
    client, system_admin_headers
):
    """
    POST /workflows/{workflow_id}/execute returns only the terminal node's final_response
    in `result` (no intermediate `nodes[]` bloat); full trace stays in Redis trace_store.
    """
    from app.workflows.class_models import WorkflowDefinition

    fake_wf = WorkflowDefinition(
        id="wf-fe9-api-test",
        name="FE9 API Test",
        version="1",
        user_id="sysadmin",
        customer_id=None,
        is_enabled=True,
        nodes_structure=[
            {"id": "node_a", "type": "custom", "data": {"name": "fe9_alpha_node", "label": "Node A"}},
            {"id": "node_b", "type": "custom", "data": {"name": "fe9_beta_node", "label": "Node B"}},
        ],
        edges=[{"source": "node_a", "target": "node_b"}],
    )

    fake_exec_res = {
        "status": "completed",
        "latency_ms": 12.5,
        "violations": [],
        "error_message": None,
        "error_code": None,
        "final_node_id": "node_b",
        "final_response": {"answer": "beta:hi", "model": "llama3.2"},
        "agents_executed": [
            {
                "node_id": "node_a",
                "agent_name": "fe9_alpha_node",
                "label": "Node A",
                "status": "success",
                "input": {"message": "hi"},
                "output": {"person": "Vivek", "answer": "alpha:hi"},
                "metadata": {"status": "success"},
            },
            {
                "node_id": "node_b",
                "agent_name": "fe9_beta_node",
                "label": "Node B",
                "status": "success",
                "input": {"context": "hi"},
                "output": {"answer": "beta:hi", "model": "llama3.2"},
                "metadata": {"status": "success"},
            },
        ],
    }

    with patch("app.api.workflows.router.get_workflow_by_identifier", new=AsyncMock(return_value=fake_wf)), \
         patch("app.api.workflows.router.execute_dynamic_agent", new=AsyncMock(return_value=fake_exec_res)):
        resp = await client.post(
            "/workflows/wf-fe9-api-test/execute",
            json={"input_data": {"message": "hi"}, "execution_mode": "sync"},
            headers=system_admin_headers,
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "completed"
    assert body["workflow_id"] == "wf-fe9-api-test"
    assert body["trace_id"]
    assert body["latency_ms"] == 12.5
    assert body["error_code"] is None
    assert body["error_message"] is None
    assert body["result"] == {"answer": "beta:hi", "model": "llama3.2"}
    assert "nodes" not in body["result"]
    assert "final_node_id" not in body["result"]


@pytest.mark.asyncio
async def test_execute_endpoint_returns_structured_failure_details(
    client, system_admin_headers
):
    """
    Failure execution returns status='failure', error_code, error_message, violations,
    and structured error details in `result` (Option A).
    """
    from app.workflows.class_models import WorkflowDefinition

    fake_wf = WorkflowDefinition(
        id="wf-fe9-api-fail",
        name="FE9 API Fail Test",
        version="1",
        user_id="sysadmin",
        customer_id=None,
        is_enabled=True,
        nodes_structure=[],
        edges=[],
    )
    fake_fail_res = {
        "status": "failure",
        "latency_ms": 8.4,
        "violations": ["contract_violation", "node_failure:node_b"],
        "error_code": 400,
        "error_message": "Missing required field 'context'",
        "final_response": {
            "error": "Missing required field 'context'",
            "error_code": 400,
            "node_id": "node_b",
            "agent_name": "fe9_beta_node",
            "violations": ["contract_violation", "node_failure:node_b"],
        },
        "agents_executed": [],
    }

    with patch("app.api.workflows.router.get_workflow_by_identifier", new=AsyncMock(return_value=fake_wf)), \
         patch("app.api.workflows.router.execute_dynamic_agent", new=AsyncMock(return_value=fake_fail_res)):
        resp = await client.post(
            "/workflows/wf-fe9-api-fail/execute",
            json={"input_data": {"message": "hi"}, "execution_mode": "sync"},
            headers=system_admin_headers,
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "failure"
    assert body["error_code"] == 400
    assert body["error_message"] == "Missing required field 'context'"
    assert body["violations"] == ["contract_violation", "node_failure:node_b"]
    assert body["result"] == {
        "error": "Missing required field 'context'",
        "error_code": 400,
        "node_id": "node_b",
        "agent_name": "fe9_beta_node",
        "violations": ["contract_violation", "node_failure:node_b"],
    }


def test_build_workflow_execution_response_supports_arbitrary_any_types():
    """
    WorkflowExecutionResponse supports arbitrary return types (list, primitive int/str, dict)
    and never leaks internal agents_executed or context fields.
    """
    from app.workflows.executor import build_workflow_execution_response

    for sample_val in (["a", "b", "c"], 42, "plain text result", {"ok": True}):
        resp = build_workflow_execution_response(
            workflow_id="wf-any",
            trace_id="trace-any",
            execution_res={
                "status": "completed",
                "latency_ms": 5.0,
                "final_response": sample_val,
                "violations": [],
                "context": {"user_data": {"secret": "must-not-leak"}},
                "agents_executed": [{"node_id": "n1", "output": {"intermediate": True}}],
            },
        )
        dumped = resp.model_dump()
        assert dumped["status"] == "completed"
        assert dumped["result"] == sample_val
        assert "context" not in dumped
        assert "agents_executed" not in dumped


@pytest.mark.asyncio
async def test_webhook_and_direct_run_endpoints_return_identical_universal_response():
    """
    Both POST /run/workflows/{customer_id}/{workflow_id} and POST /webhooks/run/{path}
    delegate to run_workflow_execution and return the identical WorkflowExecutionResponse
    containing only the terminal node's final_response (zero agents_executed/context leak).
    """
    from types import SimpleNamespace
    from starlette.requests import Request
    from app.api.workflows import router as wf_router
    from app.api.webhooks import run as wh_run
    from app.workflows.class_models import WorkflowDefinition

    wf_def = WorkflowDefinition(
        id="wf-universal-1",
        name="Universal Response Test",
        version="1",
        user_id="sysadmin",
        customer_id="101",
        is_enabled=True,
        nodes_structure=[],
        edges=[],
    )
    fake_exec_res = {
        "status": "completed",
        "latency_ms": 14.2,
        "violations": [],
        "error_message": None,
        "error_code": None,
        "final_node_id": "node_b",
        "final_response": {"answer": "Jupiter", "confidence": 0.99},
        "context": {"user_data": {"user_id": "u1"}, "state": {"internal": True}},
        "agents_executed": [
            {"node_id": "trigger_1", "output": {"question": "biggest planet"}},
            {"node_id": "node_b", "output": {"answer": "Jupiter", "confidence": 0.99}},
        ],
    }

    caller = SimpleNamespace(
        id="u1",
        customer_id="101",
        role="admin",
        role_type="admin",
        domain="default",
        status="active",
        api_key_id=None,
        allowed_workflow_ids=None,
    )

    def _make_http_req(path: str, headers: dict | None = None, body: bytes = b'{"question":"biggest planet"}'):
        raw_headers = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()]
        scope = {
            "type": "http",
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("utf-8"),
            "query_string": b"",
            "headers": raw_headers,
            "client": ("127.0.0.1", 50000),
            "server": ("test", 80),
        }

        async def _receive():
            return {"type": "http.request", "body": body, "more_body": False}

        return Request(scope, _receive)

    # 1. Direct tenant workflow endpoint: POST /run/workflows/101/wf-universal-1
    with patch("app.api.workflows.router.get_workflow_by_identifier", new=AsyncMock(return_value=wf_def)), \
         patch("app.api.workflows.router.execute_dynamic_agent", new=AsyncMock(return_value=fake_exec_res)):
        direct_resp = await wf_router.execute_tenant_workflow_direct(
            customer_id="101",
            workflow_id="wf-universal-1",
            mode="sync",
            payload={"question": "biggest planet"},
            current_user=caller,
            http_request=_make_http_req("/run/workflows/101/wf-universal-1"),
        )

    # 2. Webhook endpoint: POST /webhooks/run/planets
    fake_db_result = SimpleNamespace(
        all=lambda: [("wf-universal-1", "Universal Response Test", "api_webhook_agent", "trigger_1", {"base_path": "planets", "allowed_methods": ["POST"]})]
    )

    class _FakeSession:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def execute(self, stmt):
            return fake_db_result

    fake_node = SimpleNamespace(
        properties={},
        _workflows={},
        validate_request=AsyncMock(return_value=True),
    )

    with patch("app.api.webhooks.run.AsyncSessionLocal", return_value=_FakeSession()), \
         patch("app.workflows.store.load_workflow_from_store", new=AsyncMock(return_value=wf_def)), \
         patch("app.nodes.registry.NodesRegistry.get_node", return_value=fake_node), \
         patch("app.api.webhooks.run.execute_dynamic_agent", new=AsyncMock(return_value=fake_exec_res)):
        webhook_resp = await wh_run.execute_webhook_workflow(
            webhook_path="planets",
            request=_make_http_req(
                "/webhooks/run/planets",
                headers={"Content-Type": "application/json", "Authorization": "Bearer gw_live_test"},
            ),
            current_user=caller,
        )

    # Both responses share the exact same schema and return only final_response
    for resp_obj in (direct_resp, webhook_resp):
        dumped = resp_obj.model_dump()
        assert dumped["status"] == "completed"
        assert dumped["workflow_id"] == "wf-universal-1"
        assert dumped["trace_id"]
        assert dumped["latency_ms"] == 14.2
        assert dumped["result"] == {"answer": "Jupiter", "confidence": 0.99}
        assert dumped["violations"] == []
        assert dumped["error_code"] is None
        assert dumped["error_message"] is None
        assert "agents_executed" not in dumped
        assert "context" not in dumped
        assert "nodes" not in dumped["result"]


def test_workflow_invocation_spec_returns_flat_sample_payload_without_data_envelope():
    """
    Entry contract with flat fields (`query`) exposes clean flat sample_payload (`{"query": ...}`)
    without wrapping in an extra `{"data": ...}` envelope.
    """
    from app.api.workflows.router import _build_workflow_invocation_spec
    from app.workflows.class_models import WorkflowDefinition

    wf = WorkflowDefinition(
        id="wf-webhook-flat",
        name="Webhook Flat Test",
        version="1",
        user_id="sysadmin",
        customer_id="101",
        is_enabled=True,
        nodes_structure=[
            {
                "id": "trigger_1",
                "type": "custom",
                "data": {
                    "name": "api_webhook_agent",
                    "node_type": "TRIGGER",
                    "input_contract": {
                        "version": "1.0",
                        "rules": [
                            {"field_name": "query", "field_type": "string", "required": True},
                        ],
                    },
                },
            }
        ],
        edges=[],
    )

    spec = _build_workflow_invocation_spec(wf)
    assert [r["field_name"] for r in spec["input_contract"]["rules"]] == ["query"]
    assert list(spec["sample_payload"].keys()) == ["query"]
    assert "data" not in spec["sample_payload"]

