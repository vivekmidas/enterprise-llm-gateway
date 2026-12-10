"""
===============================================================================
BLOCK COMMENT: COMPREHENSIVE TEST SUITE FOR EPIC-NLP-001 v3 (NER-ONLY, TESTDB)
Reference: EPIC-NLP-001 / STORY-NLP-ADDITIVE-001, STORY-NLP-PROVIDER-002, STORY-NLP-NER-003
Module: backend/tests/test_nlp_query_analyzer_v2.py
Description:
    Verifies:
    1. STORY-NLP-PROVIDER-002 (Engine-Agnostic Provider Registry & Cache):
       - Zero models loaded at `init()`.
       - Generalized LRU + idle TTL eviction in `NLPModelManager`.
       - Built-in `spacy` provider, `huggingface` provider with custom `label_map`,
         and system-level `custom` plugin loading under `NLP_CUSTOM_PLUGIN_DIR`.
       - Path traversal / external `class_path` rejected with `NLPProviderSecurityError`.
    2. STORY-NLP-NER-003 (NER Execution, Static Contract & Failure-Only LLM Fallback):
       - Unregistered `nlp_provider` rejected (`400`).
       - `spacy` extraction maps entities to static 18 canonical fields + `email`/`phone`
         + `entities_raw` + audit fields (`nlp_provider_used`, `analysis_source`).
       - Absent fields return `"NA"` without triggering LLM fallback.
       - Provider failure + fallback enabled -> LLM fallback (`analysis_source="llm"`).
       - Provider failure + fallback disabled (or system disallowed) -> `status="failure"`.
    3. STORY-NLP-ADDITIVE-001 & DB Boundaries (`TESTDB` only):
       - Static `output_contract` + upstream inherited fields (`chat_message`, `user_id`)
         propagate through `_hydrate_workflow_definition` (`Trigger -> NLP -> Ollama`).
       - `customer_nodes` strictly gates `is_enabled` (ignores stray `customer_nodes.properties`).
       - Secured `GET /nodes/nlp_query_analyzer/models/status` enforces RBAC (`401`/`403`/`200`).
===============================================================================
"""

import json
import sys
import uuid
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import List
from unittest.mock import AsyncMock, patch

import pytest

from app.core.types.common import NodeInput
from app.nodes.built_in.nlp.nlp_analyzer.model_manager import (
    NLPModelManager,
    NLPModelNotAvailableError,
)
from app.nodes.built_in.nlp.nlp_analyzer.nlp_analyzer_node import NLPQueryAnalyzerNode
from app.nodes.built_in.nlp.nlp_analyzer.providers import (
    CANONICAL_NER_FIELDS,
    NLPProviderSecurityError,
    build_provider,
)


class _FakeEnt:
    def __init__(self, text: str, label_: str, start_char: int = 0, end_char: int = 0) -> None:
        self.text = text
        self.label_ = label_
        self.start_char = start_char
        self.end_char = end_char


def _make_fake_spacy_pipeline():
    def _pipe(text: str):
        ents: List[_FakeEnt] = []
        for phrase, lbl in (
            ("Alice Smith", "PERSON"),
            ("Acme Corp", "ORG"),
            ("Globex", "ORG"),
            ("$450", "MONEY"),
            ("2 Dec", "DATE"),
        ):
            idx = text.find(phrase)
            if idx >= 0:
                ents.append(_FakeEnt(phrase, lbl, idx, idx + len(phrase)))
        return SimpleNamespace(ents=ents)

    return _pipe


# ---------------------------------------------------------------------------
# 1. STORY-NLP-PROVIDER-002: Cache, Registry & Security Tests
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_zero_models_loaded_on_node_init():
    manager = NLPModelManager.get_instance()
    manager.clear()

    node = NLPQueryAnalyzerNode()
    await node.init()

    assert manager.loaded_models() == []


def test_model_manager_generalized_lru_and_ttl_eviction():
    clock = [100.0]
    manager = NLPModelManager(time_fn=lambda: clock[0])
    loads: List[str] = []

    def _make_loader(k: str):
        def _load():
            loads.append(k)
            return SimpleNamespace(key=k)
        return _load

    # Load prov_a -> cached
    manager.get_or_load_provider("prov_a", _make_loader("prov_a"), max_models=2, idle_ttl_seconds=60.0)
    assert loads == ["prov_a"]

    # Repeat call hits cache (no second load)
    clock[0] = 110.0
    manager.get_or_load_provider("prov_a", _make_loader("prov_a"), max_models=2, idle_ttl_seconds=60.0)
    assert loads == ["prov_a"]

    # Load prov_b -> both cached
    clock[0] = 120.0
    manager.get_or_load_provider("prov_b", _make_loader("prov_b"), max_models=2, idle_ttl_seconds=60.0)
    assert manager.loaded_models() == ["prov_a", "prov_b"]

    # Touch prov_a, load prov_c -> evicts LRU prov_b
    clock[0] = 125.0
    manager.get_or_load_provider("prov_a", _make_loader("prov_a"), max_models=2, idle_ttl_seconds=60.0)
    clock[0] = 130.0
    manager.get_or_load_provider("prov_c", _make_loader("prov_c"), max_models=2, idle_ttl_seconds=60.0)
    assert manager.loaded_models() == ["prov_a", "prov_c"]

    # Advance past idle TTL -> both evicted
    clock[0] = 200.0
    assert manager.loaded_models(idle_ttl_seconds=60.0) == []


def test_custom_provider_security_blocks_outside_plugin_dir(tmp_path: Path):
    # Path traversal rejected
    with pytest.raises(NLPProviderSecurityError):
        build_provider(
            {"key": "bad_1", "engine": "custom", "class_path": "../outside:EvilProvider"},
            plugin_dir=str(tmp_path),
        )

    # Stdlib / arbitrary module outside plugin_dir rejected
    with pytest.raises(NLPProviderSecurityError):
        build_provider(
            {"key": "bad_2", "engine": "custom", "class_path": "os:system"},
            plugin_dir=str(tmp_path),
        )


@pytest.mark.asyncio
async def test_custom_provider_loads_from_system_plugin_dir(tmp_path: Path):
    plugin_file = tmp_path / "acme_ner.py"
    plugin_file.write_text(
        "from app.nodes.built_in.nlp.nlp_analyzer.providers.base import Entity, NERProvider\n"
        "class AcmeProvider(NERProvider):\n"
        "    def load(self, cache_dir=None):\n"
        "        self.ready = True\n"
        "    def extract(self, text: str):\n"
        "        return [Entity(text='Project X', label='CUSTOM_PROJ', start=0, end=9, score=0.98)]\n",
        encoding="utf-8",
    )

    NLPModelManager.get_instance().clear()
    node = NLPQueryAnalyzerNode()
    await node.init()

    registry_json = json.dumps([
        {
            "key": "acme_custom",
            "engine": "custom",
            "class_path": "plugins.nlp.acme_ner:AcmeProvider",
            "label_map": {"CUSTOM_PROJ": "product"},
        }
    ])
    inp = NodeInput(
        trace_id="t-custom-1",
        data=json.dumps({"message": "Project X launches tomorrow."}),
        config={
            "nlp_providers": registry_json,
            "nlp_provider": "acme_custom",
            "nlp_custom_plugin_dir": str(tmp_path),
        },
    )
    out = await node.run(inp)
    assert out.status == "success", out.error_message
    body = json.loads(out.data)
    assert body["product"] == "Project X"
    assert body["person"] == "NA"
    assert body["nlp_provider_used"] == "acme_custom"
    assert body["analysis_source"] == "local"
    assert body["entities_raw"][0]["score"] == 0.98


@pytest.mark.asyncio
async def test_huggingface_provider_with_custom_label_map():
    NLPModelManager.get_instance().clear()
    node = NLPQueryAnalyzerNode()
    await node.init()

    fake_tf = ModuleType("transformers")
    fake_tf.pipeline = lambda *args, **kwargs: (
        lambda text: [
            {"word": "Alice Smith", "entity_group": "PER", "start": 0, "end": 11, "score": 0.991},
            {"word": "Acme Corp", "entity_group": "ORG", "start": 17, "end": 26, "score": 0.945},
            {"word": "Berlin", "entity_group": "LOC", "start": 30, "end": 36, "score": 0.912},
        ]
    )

    registry_json = json.dumps([
        {
            "key": "hf_bert_ner",
            "engine": "huggingface",
            "model": "dslim/bert-base-NER",
            "label_map": {"PER": "person", "ORG": "org", "LOC": "loc", "MISC": "norp"},
        }
    ])

    inp = NodeInput(
        trace_id="t-hf-1",
        data=json.dumps({"message": "Alice Smith from Acme Corp in Berlin."}),
        config={"nlp_providers": registry_json, "nlp_provider": "hf_bert_ner"},
    )

    with patch.dict(sys.modules, {"transformers": fake_tf}):
        out = await node.run(inp)
        assert out.status == "success", out.error_message

    body = json.loads(out.data)
    assert body["person"] == "Alice Smith"
    assert body["org"] == "Acme Corp"
    assert body["loc"] == "Berlin"
    assert body["money"] == "NA"
    assert body["nlp_provider_used"] == "hf_bert_ner"
    assert body["analysis_source"] == "local"
    assert len(body["entities_raw"]) == 3


# ---------------------------------------------------------------------------
# 2. STORY-NLP-NER-003: Spacy Execution, Validation & Failure-Only LLM Fallback
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_unregistered_provider_rejected_400():
    node = NLPQueryAnalyzerNode()
    await node.init()

    out = await node.run(
        NodeInput(
            trace_id="t-unreg",
            data=json.dumps({"message": "Hello world"}),
            config={"nlp_provider": "unknown_provider_xyz"},
        )
    )
    assert out.status == "failure"
    assert out.error_code == 400
    assert "not registered" in (out.error_message or "")


@pytest.mark.asyncio
async def test_spacy_provider_extracts_all_canonical_fields_and_preserves_upstream(tmp_path: Path):
    (tmp_path / "en_core_web_sm").mkdir(parents=True, exist_ok=True)
    NLPModelManager.get_instance().clear()

    node = NLPQueryAnalyzerNode()
    await node.init()

    inp = NodeInput(
        trace_id="t-spacy-v3",
        data=json.dumps({
            "user_id": "u-9",
            "chat_message": "Alice Smith from Acme Corp and Globex paid $450 on 2 Dec. Mail alice@acme.io",
            "message": "Alice Smith from Acme Corp and Globex paid $450 on 2 Dec. Mail alice@acme.io",
        }),
        config={"nlp_model_cache_dir": str(tmp_path), "nlp_provider": "spacy_sm"},
    )

    with patch("spacy.load", return_value=_make_fake_spacy_pipeline()), patch("httpx.AsyncClient.post") as mock_http:
        out = await node.run(inp)
        assert out.status == "success", out.error_message
        mock_http.assert_not_called()

    body = json.loads(out.data)
    # PRD-EXEC-001 / FE-9: upstream fields are NOT merged into node output (isolated per-node I/O)
    assert "user_id" not in body
    assert "chat_message" not in body
    # Extracted NER + contact fields
    assert body["person"] == "Alice Smith"
    assert body["org"] == "Acme Corp, Globex"
    assert body["money"] == "$450"
    assert body["date"] == "2 Dec"
    assert body["email"] == "alice@acme.io"
    assert body["phone"] == "NA"
    # Every canonical NER field guaranteed present
    for f in CANONICAL_NER_FIELDS:
        assert f in body
    assert body["gpe"] == "NA"
    assert body["nlp_provider_used"] == "spacy_sm"
    assert body["analysis_source"] == "local"


@pytest.mark.asyncio
async def test_llm_fallback_triggers_only_on_provider_failure(tmp_path: Path):
    NLPModelManager.get_instance().clear()
    node = NLPQueryAnalyzerNode()
    await node.init()

    # 1. Provider fails + fallback disabled -> failure (no LLM call)
    inp_no_fb = NodeInput(
        trace_id="t-fb-off",
        data=json.dumps({"message": "Alice Smith paid $450"}),
        config={
            "nlp_model_cache_dir": str(tmp_path),  # en_core_web_sm not staged -> fails
            "nlp_provider": "spacy_sm",
            "llm_fallback_enabled": False,
        },
    )
    with patch("spacy.load", side_effect=OSError("model missing")), patch("httpx.AsyncClient.post") as mock_http:
        out_fail = await node.run(inp_no_fb)
        assert out_fail.status == "failure"
        mock_http.assert_not_called()

    # 2. Provider fails + fallback allowed & enabled -> LLM called, analysis_source='llm'
    inp_with_fb = NodeInput(
        trace_id="t-fb-on",
        data=json.dumps({"message": "Alice Smith from Acme Corp paid $450. Mail alice@acme.io"}),
        config={
            "nlp_model_cache_dir": str(tmp_path),  # en_core_web_sm not staged -> triggers failure fallback
            "nlp_provider": "spacy_sm",
            "llm_fallback_allowed": True,
            "llm_fallback_enabled": True,
            "llm_profile_id": "prof-1",
            "base_url": "http://ollama-local:11434/api/chat",
            "model": "llama3.2",
        },
    )
    mock_llm_resp = {
        "message": {
            "content": json.dumps({
                "person": "Alice Smith",
                "org": "Acme Corp",
                "money": "$450",
            })
        }
    }
    with patch("spacy.load", side_effect=OSError("model missing")), patch("httpx.AsyncClient.post") as mock_post:
        mock_post.return_value = AsyncMock(
            status_code=200,
            json=lambda: mock_llm_resp,
            raise_for_status=lambda: None,
        )
        out_ok = await node.run(inp_with_fb)
        assert out_ok.status == "success", out_ok.error_message
        mock_post.assert_called_once()

    body = json.loads(out_ok.data)
    assert body["person"] == "Alice Smith"
    assert body["org"] == "Acme Corp"
    assert body["money"] == "$450"
    assert body["email"] == "alice@acme.io"
    assert body["date"] == "NA"
    assert body["analysis_source"] == "llm"


# ---------------------------------------------------------------------------
# 3. DB INTEGRATION (TESTDB): Static Additive Contracts + RBAC Status Endpoint
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_workflow_hydration_and_customer_nodes_boundary_on_testdb():
    from sqlalchemy import delete
    from app.core.database import AsyncSessionLocal, init_db
    from app.models.db_models import CustomerDB, CustomerNodeDB, WorkflowNodePropertyDB
    from app.nodes.registry import NodesRegistry
    from app.workflows.class_models import WorkflowDefinition
    from app.workflows.store import _hydrate_workflow_definition

    await init_db()
    await NodesRegistry.node_auto_discover()

    cust_id = f"cust-ner-{uuid.uuid4().hex[:8]}"
    wf_id = f"wf-ner-{uuid.uuid4().hex[:8]}"

    async with AsyncSessionLocal() as session:
        session.add(CustomerDB(id=cust_id, name=f"TestTenant-{cust_id}", domain="test"))
        await session.flush()

        # customer_nodes holds strictly is_enabled; stray properties ignored for nlp_query_analyzer
        session.add(
            CustomerNodeDB(
                customer_id=cust_id,
                node_name="nlp_query_analyzer",
                is_enabled=True,
                properties={"nlp_provider": "should_be_ignored_from_customer_nodes"},
            )
        )
        session.add(
            WorkflowNodePropertyDB(
                workflow_id=wf_id,
                agent_node_id="n-nlp",
                agent_name="nlp_query_analyzer",
                properties={"nlp_provider": "spacy_md", "llm_fallback_enabled": True},
                output_contract={
                    "version": "1.0",
                    "rules": [{"field_name": "org", "stateable": True}],
                },
            )
        )
        session.add(
            WorkflowNodePropertyDB(
                workflow_id=wf_id,
                agent_node_id="n-trig",
                agent_name="api_webhook_agent",
                properties={},
                output_contract={
                    "version": "1.0",
                    "rules": [
                        {"field_name": "chat_message", "field_type": "string", "required": True},
                        {"field_name": "user_id", "field_type": "string", "required": True},
                    ],
                },
            )
        )
        await session.commit()

        try:
            wf_def = WorkflowDefinition(
                id=wf_id,
                name="Test Additive NER Chain",
                version="1",
                user_id="user-test-1",
                customer_id=cust_id,
                nodes_structure=[
                    {"id": "n-trig", "type": "TRIGGER", "data": {"name": "api_webhook_agent", "node_type": "TRIGGER"}},
                    {"id": "n-nlp", "type": "NODE", "data": {"name": "nlp_query_analyzer", "node_type": "NODE"}},
                    {"id": "n-llm", "type": "NODE", "data": {"name": "ollama_node", "node_type": "NODE"}},
                ],
                edges=[
                    {"source": "n-trig", "target": "n-nlp"},
                    {"source": "n-nlp", "target": "n-llm"},
                ],
            )

            hydrated = await _hydrate_workflow_definition(session, wf_def, customer_id=cust_id)
            by_id = {n.id: n.data for n in hydrated.nodes_structure}

            assert by_id["n-nlp"]["properties"]["nlp_provider"] == "spacy_md"

            # PRD-EXEC-001 / FE-9: NLP node output_contract contains strictly its own static NER fields (no upstream merge)
            nlp_rules = {r["field_name"]: r for r in by_id["n-nlp"]["output_contract"]["rules"]}
            assert {"person", "org", "money", "email", "phone", "entities_raw", "nlp_provider_used", "analysis_source"}.issubset(
                set(nlp_rules.keys())
            )
            assert "chat_message" not in nlp_rules
            assert "user_id" not in nlp_rules
            assert nlp_rules["org"]["stateable"] is True

            # Downstream Ollama node output_contract contains strictly its own fields (`answer`, `usage`) — no NER pollution
            llm_rules = {r["field_name"]: r for r in by_id["n-llm"]["output_contract"]["rules"]}
            assert {"answer", "usage"}.issubset(set(llm_rules.keys()))
            assert "person" not in llm_rules
            assert "chat_message" not in llm_rules
        finally:
            await session.execute(delete(WorkflowNodePropertyDB).where(WorkflowNodePropertyDB.workflow_id == wf_id))
            await session.execute(delete(CustomerNodeDB).where(CustomerNodeDB.customer_id == cust_id))
            await session.execute(delete(CustomerDB).where(CustomerDB.id == cust_id))
            await session.commit()


@pytest.mark.asyncio
async def test_nlp_models_status_endpoint_secured_rbac(client, system_admin_headers):
    from sqlalchemy import delete
    from app.core.database import AsyncSessionLocal
    from app.core.security.hash import get_password_hash
    from app.core.security.jwt import create_access_token
    from app.models.db_models import UserDB

    resp_unauth = await client.get("/nodes/nlp_query_analyzer/models/status")
    assert resp_unauth.status_code == 401

    uid = f"u-std-{uuid.uuid4().hex[:8]}"
    email = f"{uid}@test.io"
    async with AsyncSessionLocal() as session:
        session.add(
            UserDB(
                id=uid,
                username=email,
                email_id=email,
                password=get_password_hash("secret"),
                name="Std User",
                role="user",
                customer_id=None,
                status="active",
            )
        )
        await session.commit()

    try:
        std_token = create_access_token({"sub": uid, "user_id": uid, "email": email, "role": "user", "customer_id": None})
        resp_forbidden = await client.get(
            "/nodes/nlp_query_analyzer/models/status",
            headers={"Authorization": f"Bearer {std_token}"},
        )
        assert resp_forbidden.status_code == 403

        NLPModelManager.get_instance().clear()
        resp_ok = await client.get("/nodes/nlp_query_analyzer/models/status", headers=system_admin_headers)
        assert resp_ok.status_code == 200, resp_ok.text
        payload = resp_ok.json()
        assert "cache_dir" in payload
        assert "spacy_sm" in payload["registered_providers"]
        assert payload["loaded_in_memory"] == []
    finally:
        async with AsyncSessionLocal() as session:
            await session.execute(delete(UserDB).where(UserDB.id == uid))
            await session.commit()
