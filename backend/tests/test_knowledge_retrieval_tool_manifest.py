import json
from pathlib import Path

import pytest

from app.core.types.common import NodeInput
from app.nodes.built_in.kb.knowledge_retrieval.knowledge_retrieval_node import KnowledgeRetrievalNode
from app.nodes.properties import property_entries_to_dict

BACKEND_ROOT = Path(__file__).resolve().parents[1]
KR_MANIFEST = BACKEND_ROOT / "app" / "nodes" / "built_in" / "kb" / "knowledge_retrieval" / "manifest.json"
VDB_MANIFEST = BACKEND_ROOT / "app" / "nodes" / "built_in" / "vector_dbs" / "generic_llm_vector_db" / "manifest.json"


def test_knowledge_retrieval_manifest_is_tool_ready():
    manifest = json.loads(KR_MANIFEST.read_text(encoding="utf-8"))
    assert manifest["node_type"] == "TOOL"
    assert manifest["name"] == "knowledge_retrieval"

    in_rules = {r["field_name"]: r for r in manifest["input_contract"]["rules"]}
    assert "query" in in_rules and in_rules["query"]["required"] is True

    out_rules = {r["field_name"] for r in manifest["output_contract"]["rules"]}
    assert {"results", "context", "citations"}.issubset(out_rules)

    user_keys = {p["key"] for p in manifest["user_properties"]}
    sys_keys = {p["key"] for p in manifest["system_properties"]}
    assert {"top_k", "score_threshold"}.issubset(user_keys)
    assert {"llm_profile_id", "knowledge_base_ids"}.issubset(sys_keys)


def test_generic_vector_db_manifest_has_no_blank_keys_and_has_top_k():
    manifest = json.loads(VDB_MANIFEST.read_text(encoding="utf-8"))
    keys = [p["key"] for p in manifest["user_properties"]]
    assert all(isinstance(k, str) and k.strip() for k in keys)
    assert "top_k" in keys


@pytest.mark.asyncio
async def test_knowledge_retrieval_validate_input_positive_and_negative():
    node = KnowledgeRetrievalNode(name="knowledge_retrieval", description="KB search", properties={})
    node.user_properties = property_entries_to_dict(node.user_properties)
    node.system_properties = property_entries_to_dict(node.system_properties)

    ok = await node.validate_input(
        NodeInput(trace_id="t-kr-ok", data=json.dumps({"query": "refund policy"}), config={}, context={}, metadata={})
    )
    assert ok is None

    empty = await node.validate_input(
        NodeInput(trace_id="t-kr-bad", data=json.dumps({"query": "   "}), config={}, context={}, metadata={})
    )
    assert empty is not None and empty.status == "failure"

    missing = await node.validate_input(
        NodeInput(trace_id="t-kr-miss", data=json.dumps({}), config={}, context={}, metadata={})
    )
    assert missing is not None and missing.status == "failure"
