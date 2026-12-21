import base64
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import fitz  # PyMuPDF - used only in test to synthesize a real PDF in-memory
import pytest

from app.core.types.common import NodeInput
from app.nodes.built_in.document_extract_tool import DocumentExtractTool
from app.nodes.built_in.set_variable import SetVariableNode
from app.nodes.properties import property_entries_to_dict
from app.nodes.registry import NodesRegistry
from app.utils.state import WorkflowState
from app.workflows.service import build_workflow_graph, compile_workflow_graph


def _make_tool() -> DocumentExtractTool:
    node = DocumentExtractTool(name="document_extract_tool", description="Doc reader", properties={})
    node.user_properties = property_entries_to_dict(node.user_properties)
    node.system_properties = property_entries_to_dict(node.system_properties)
    return node


def _inp(data: dict, config: dict | None = None) -> NodeInput:
    return NodeInput(trace_id="trace-doc", data=json.dumps(data), config=config or {}, context={}, metadata={})


def _build_pdf_bytes(pages: list[str]) -> bytes:
    doc = fitz.open()
    for text in pages:
        page = doc.new_page()
        page.insert_text((72, 72), text)
    raw = doc.tobytes()
    doc.close()
    return raw


@pytest.mark.asyncio
async def test_positive_csv_and_json_extraction():
    tool = _make_tool()

    csv_out = await tool.execute(
        _inp(
            {"content": "sku,qty,price\nSKU-1,10,50\nSKU-2,5,20\nSKU-3,2,100", "filename": "stock.csv"},
            {"max_rows": 2},
        )
    )
    assert csv_out.status == "success"
    csv_parsed = json.loads(csv_out.data)
    assert csv_parsed["format"] == "csv"
    assert csv_parsed["columns"] == ["sku", "qty", "price"]
    assert csv_parsed["row_count"] == 2
    assert csv_parsed["truncated"] is True
    assert csv_parsed["records"][0] == {"sku": "SKU-1", "qty": "10", "price": "50"}

    json_out = await tool.execute(
        _inp({"content": '[{"id": 1, "status": "OPEN"}, {"id": 2, "status": "CLOSED"}]'})
    )
    assert json_out.status == "success"
    json_parsed = json.loads(json_out.data)
    assert json_parsed["format"] == "json"
    assert json_parsed["row_count"] == 2
    assert json_parsed["truncated"] is False


@pytest.mark.asyncio
async def test_positive_pdf_base64_and_allowlisted_file_path(tmp_path: Path):
    tool = _make_tool()
    pdf_bytes = _build_pdf_bytes(["Invoice #1001 Total 1500", "Page 2 Payment Terms Net 30"])

    # Base64 inline PDF
    b64 = base64.b64encode(pdf_bytes).decode("ascii")
    pdf_out = await tool.execute(_inp({"content": b64, "is_base64": True, "filename": "invoice.pdf"}))
    assert pdf_out.status == "success"
    parsed = json.loads(pdf_out.data)
    assert parsed["format"] == "pdf"
    assert parsed["page_count"] == 2
    assert "Invoice #1001" in parsed["text"]
    assert "Net 30" in parsed["pages"][1]["text"]

    # Allowlisted file_path read
    file_path = tmp_path / "sample.csv"
    file_path.write_text("name,role\nAlice,admin\n", encoding="utf-8")
    fp_out = await tool.execute(
        _inp({"file_path": str(file_path)}, {"allowed_base_dirs": str(tmp_path)})
    )
    assert fp_out.status == "success"
    assert json.loads(fp_out.data)["records"] == [{"name": "Alice", "role": "admin"}]


@pytest.mark.asyncio
async def test_negative_security_and_validation_guards(tmp_path: Path):
    tool = _make_tool()

    # file_path blocked when allowed_base_dirs empty -> 403
    blocked = await tool.execute(_inp({"file_path": "/etc/passwd"}, {}))
    assert blocked.status == "failure" and blocked.error_code == 403

    # path traversal outside allowed_base_dirs -> 403
    outside = tmp_path.parent / "secret.txt"
    traversal = await tool.execute(_inp({"file_path": str(outside)}, {"allowed_base_dirs": str(tmp_path)}))
    assert traversal.status == "failure" and traversal.error_code == 403

    # size cap exceeded -> 413
    too_big = await tool.execute(_inp({"content": "a,b\n1,2\n3,4"}, {"max_bytes": 5}))
    assert too_big.status == "failure" and too_big.error_code == 413

    # invalid base64 -> 400
    bad_b64 = await tool.execute(_inp({"content": "%%%not-b64%%%", "is_base64": True, "format": "pdf"}))
    assert bad_b64.status == "failure" and bad_b64.error_code == 400

    # missing content & file_path -> 400
    missing = await tool.execute(_inp({}))
    assert missing.status == "failure" and missing.error_code == 400


@pytest.mark.asyncio
async def test_workflow_chaining_extract_to_set_variable():
    doc_tool = _make_tool()
    set_var = SetVariableNode(name="set_variable", description="Assign vars", properties={})
    set_var.user_properties = property_entries_to_dict(set_var.user_properties)
    set_var.system_properties = property_entries_to_dict(set_var.system_properties)
    NodesRegistry._nodes["document_extract_tool"] = doc_tool
    NodesRegistry._nodes["set_variable"] = set_var

    fake_entry = SimpleNamespace(is_enabled=True, properties={}, system_properties={}, user_properties={})
    fake_cache = {
        "nodes": {"document_extract_tool": fake_entry, "set_variable": fake_entry},
        "customer_nodes": {"document_extract_tool": fake_entry, "set_variable": fake_entry},
        "workflow_properties": {},
    }

    agent_config = {
        "id": "wf-doc-chain-test",
        "version": "1.0.0",
        "customer_id": "test-tenant",
        "nodes_structure": [
            {"id": "extract_csv", "type": "TOOL", "data": {"name": "document_extract_tool", "properties": {"format": "csv"}}},
            {
                "id": "summarize_vars",
                "type": "NODE",
                "data": {
                    "name": "set_variable",
                    "properties": {
                        "variables": [
                            {"name": "row_count", "type": "number", "source_mode": "expression", "value": "input_data.row_count", "scope": "context"},
                            {"name": "has_rows", "type": "boolean", "source_mode": "expression", "value": "vars.row_count > 0", "scope": "output"},
                        ]
                    },
                },
            },
        ],
        "edges": [{"source": "extract_csv", "target": "summarize_vars", "condition": "success"}],
    }

    payload = json.dumps({"content": "sku,qty\nA,10\nB,20"})
    with patch("app.workflows.service.get_or_populate_cache", new=AsyncMock(return_value=fake_cache)):
        app = compile_workflow_graph(build_workflow_graph(agent_config))
        res = await app.ainvoke(WorkflowState(trace_id="trace-doc-wf", content=payload, masked_content=payload, context={}, metadata={}))

    assert [r["node_id"] for r in res["agents_executed"]] == ["extract_csv", "summarize_vars"]
    assert res["agents_executed"][1]["output"] == {"row_count": 2, "has_rows": True}
    assert res["context"]["state"]["row_count"] == 2
