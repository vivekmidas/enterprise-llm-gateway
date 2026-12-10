import pytest
import uuid
import time
import json
from unittest.mock import AsyncMock, patch
from httpx import AsyncClient

from app.nodes.registry import NodesRegistry
from app.nodes.built_in.llm.base_llm_node import BaseLLMNode
from app.nodes.built_in.llm.openai_node import OpenAINode
from app.nodes.built_in.llm.ollama_node import OllamaNode
from app.nodes.built_in.llm.gemini_node import GeminiNode
from app.core.types.common import NodeInput
from app.core.security.jwt import create_access_token


def _mock_profile(
    provider: str = "ollama",
    base_url: str = "http://profile-ollama:11434",
    model_name: str = "qwen2.5:14b",
    api_key: str = "profile-secret",
    temperature: float = 0.2,
    max_tokens: int = 300,
    top_p: float = 0.85,
    top_k: int = 25,
    context_length: int = 8192,
    timeout_seconds: float = 45.0,
    score_threshold: float = 0.72,  # RAG-only field; BaseLLMNode must safely ignore it
) -> dict:
    return {
        "provider": provider,
        "model_name": model_name,
        "base_url": base_url,
        "api_key": api_key,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "top_p": top_p,
        "top_k": top_k,
        "context_length": context_length,
        "timeout_seconds": timeout_seconds,
        "score_threshold": score_threshold,
        # Even if a legacy profile blob contains system_prompt, BaseLLMNode must ignore it.
        "system_prompt": "PROFILE_SYSTEM_PROMPT_MUST_BE_IGNORED",
    }


@pytest.mark.asyncio
async def test_llm_nodes_auto_discovery():
    from app.core.database import init_db
    await init_db()
    await NodesRegistry.node_auto_discover()

    openai_node = NodesRegistry.get_node("openai_node")
    ollama_node = NodesRegistry.get_node("ollama_node")
    gemini_node = NodesRegistry.get_node("gemini_node")

    assert openai_node is not None, "openai_node not found in registry"
    assert ollama_node is not None, "ollama_node not found in registry"
    assert gemini_node is not None, "gemini_node not found in registry"

    assert isinstance(openai_node, BaseLLMNode)
    assert isinstance(ollama_node, BaseLLMNode)
    assert isinstance(gemini_node, BaseLLMNode)


@pytest.mark.asyncio
async def test_all_llm_manifests_unified_properties_and_contracts():
    """EPIC-LLM-001: ollama_node, openai_node, and gemini_node share identical governance contracts."""
    for node_cls in (OllamaNode, OpenAINode, GeminiNode):
        node = node_cls()
        defn = node.get_node_definition()

        sys_props = {p["key"]: p for p in defn["system_properties"]}
        user_props = {p["key"]: p for p in defn["user_properties"]}

        assert list(sys_props.keys()) == ["llm_profile_id", "system_prompt", "user_prompt"]
        assert sys_props["llm_profile_id"]["required"] is True
        assert sys_props["llm_profile_id"]["tenant_editable"] is True
        assert sys_props["system_prompt"]["required"] is True
        assert sys_props["system_prompt"]["secret_to_non_admin"] is True
        assert sys_props["user_prompt"]["required"] is True
        assert sys_props["user_prompt"].get("tenant_editable") is not True

        assert list(user_props.keys()) == []

        in_contract = defn["input_contract"]
        assert set(in_contract["properties"].keys()) == {"context", "history"}
        assert in_contract["properties"]["context"]["type"] == "json"
        assert in_contract["required"] == ["context"]
        assert in_contract["additionalProperties"] is True

        out_contract = defn["output_contract"]
        assert set(out_contract["properties"].keys()) == {"answer", "usage", "model", "timestamp", "finish_reason"}
        assert out_contract["required"] == ["answer"]


def test_openai_node_helpers():
    node = NodesRegistry.get_node("openai_node") or OpenAINode()
    assert node is not None

    headers = node.build_auth_headers("test-key")
    assert headers == {"Authorization": "Bearer test-key"}

    payload = node.build_payload([{"role": "user", "content": "hi"}], "gpt-4o", 0.5, 100, 0.9)
    assert payload == {
        "model": "gpt-4o",
        "messages": [{"role": "user", "content": "hi"}],
        "temperature": 0.5,
        "max_tokens": 100,
        "top_p": 0.9,
    }

    assert node.get_completions_endpoint("https://api.openai.com") == "https://api.openai.com/chat/completions"
    assert node.get_completions_endpoint("https://api.openai.com/chat/completions") == "https://api.openai.com/chat/completions"
    assert node.get_models_endpoint("https://api.openai.com/v1") == "https://api.openai.com/v1/models"

    response_mock = {"choices": [{"message": {"role": "assistant", "content": "hello there"}}]}
    assert node.parse_response(response_mock) == "hello there"


def test_ollama_node_helpers():
    node = NodesRegistry.get_node("ollama_node") or OllamaNode()
    assert node is not None

    assert node.build_auth_headers("") == {}
    assert node.build_auth_headers("ollama") == {}
    assert node.build_auth_headers("••••••••") == {}
    assert node.build_auth_headers("my-secret") == {"Authorization": "Bearer my-secret"}

    assert node.get_completions_endpoint("http://localhost:11434") == "http://localhost:11434/api/chat"
    assert node.get_completions_endpoint("http://localhost:11434/v1") == "http://localhost:11434/api/chat"
    assert node.get_completions_endpoint("http://localhost:11434/api/chat") == "http://localhost:11434/api/chat"
    assert node.get_models_endpoint("http://localhost:11434") == "http://localhost:11434/v1/models"

    payload = node.build_payload(
        [{"role": "user", "content": "hi"}],
        "llama3.2",
        0.7,
        512,
        0.9,
        context_length=8192,
        top_k=40,
    )
    assert payload == {
        "model": "llama3.2",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": False,
        "options": {
            "temperature": 0.7,
            "num_predict": 512,
            "num_ctx": 8192,
            "top_p": 0.9,
            "top_k": 40,
        },
    }

    assert node.parse_response({"message": {"role": "assistant", "content": "ollama reply"}}) == "ollama reply"
    assert node.parse_response({"choices": [{"message": {"role": "assistant", "content": "choice reply"}}]}) == "choice reply"


def test_gemini_node_helpers():
    node = NodesRegistry.get_node("gemini_node") or GeminiNode()
    assert node is not None

    assert node.build_auth_headers("any-key") == {}

    messages = [
        {"role": "system", "content": "you are helpful"},
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
        {"role": "user", "content": "how are you"},
    ]
    payload = node.build_request_payload(messages, "gemini-1.5-flash", 0.5, 100, 0.9, top_k=32)
    assert payload["systemInstruction"] == {"parts": [{"text": "you are helpful"}]}
    assert payload["generationConfig"] == {
        "temperature": 0.5,
        "maxOutputTokens": 100,
        "topP": 0.9,
        "topK": 32,
    }
    assert len(payload["contents"]) == 3
    assert payload["contents"][0] == {"role": "user", "parts": [{"text": "hi"}]}
    assert payload["contents"][1] == {"role": "model", "parts": [{"text": "hello"}]}

    assert (
        node.get_completions_endpoint("https://gemini.com", "gemini-1.5", "key123")
        == "https://gemini.com/v1beta/models/gemini-1.5:generateContent?key=key123"
    )
    assert node.parse_response({"candidates": [{"content": {"parts": [{"text": "I am Gemini response"}]}}]}) == "I am Gemini response"


@pytest.mark.asyncio
async def test_all_three_llm_providers_always_send_system_prompt_user_prompt_and_context():
    """
    EPIC-LLM-001: Verify Ollama, OpenAI, and Gemini all emit:
    - Admin-locked system_prompt (immune to workflow config override & LLMProfile system_prompt)
    - Workflow user_prompt override (or fallback to Admin default when blank)
    - Compulsory context (string, JSON object, or JSON array)
    - Profile-backed generation params (incl. top_k for Ollama/Gemini), ignoring score_threshold
    """
    cases = [
        (
            OllamaNode,
            _mock_profile(provider="ollama", base_url="http://ollama:11434", model_name="qwen2.5", top_k=20),
            {"message": {"role": "assistant", "content": "Ollama answer"}, "prompt_eval_count": 30, "eval_count": 10, "done_reason": "stop"},
            {"order_id": "ORD-99", "status": "shipped"},
        ),
        (
            OpenAINode,
            _mock_profile(provider="openai", base_url="https://mock.openai.api/v1", model_name="gpt-4o-mini", api_key="sk-test"),
            {"choices": [{"message": {"role": "assistant", "content": "OpenAI answer"}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20}},
            "Plain text document context.",
        ),
        (
            GeminiNode,
            _mock_profile(provider="gemini", base_url="https://generativelanguage.googleapis.com", model_name="gemini-2.0-flash", api_key="gem-key", top_k=35),
            {"candidates": [{"content": {"parts": [{"text": "Gemini answer"}]}, "finishReason": "STOP"}]},
            ["chunk 1", "chunk 2"],  # array context (e.g. RAG chunks / DB rows)
        ),
    ]

    for node_cls, prof, mock_resp, ctx_payload in cases:
        node = node_cls()
        await node.init()
        # Simulate System Admin node defaults in NodeDB (both prompts locked in system_properties)
        node.system_properties = {
            "llm_profile_id": "prof-approved-1",
            "system_prompt": "You are a strict enterprise compliance assistant.",
            "user_prompt": "Admin default: summarize the context.",
        }
        node.user_properties = {}
        node.properties = {**node.system_properties}

        # Workflow attempts to override BOTH system_prompt and user_prompt (both must be ignored!)
        inp = NodeInput(
            trace_id=str(uuid.uuid4()),
            data=json.dumps({"context": ctx_payload}),
            config={
                "system_prompt": "HACKED_SYSTEM_PROMPT",
                "user_prompt": "HACKED_USER_PROMPT",
                "temperature": 1.9,  # stale override must be ignored
            },
        )

        with (
            patch.object(node, "_load_profile_and_tenant", new=AsyncMock(return_value=(prof, {}))),
            patch("httpx.AsyncClient.post") as mock_post,
        ):
            mock_post.return_value = AsyncMock(
                status_code=200,
                json=lambda r=mock_resp: r,
                raise_for_status=lambda: None,
            )
            result = await node.run(inp)
            assert result.status == "success", f"{node.name} failed: {result.error_message}"
            assert result.violations == []
            out = json.loads(result.data)
            assert out["answer"]
            assert out["model"] == prof["model_name"]
            assert "usage" in out and "timestamp" in out and "finish_reason" in out

            _, kwargs = mock_post.call_args
            sent = kwargs["json"]
            expected_ctx_str = json.dumps(ctx_payload, ensure_ascii=False) if isinstance(ctx_payload, (dict, list)) else ctx_payload

            if node_cls is GeminiNode:
                assert sent["systemInstruction"] == {
                    "parts": [{"text": "You are a strict enterprise compliance assistant."}]
                }
                assert sent["generationConfig"]["topK"] == 35
                user_text = sent["contents"][-1]["parts"][0]["text"]
                assert expected_ctx_str in user_text
                assert "Admin default: summarize the context." in user_text
                assert "HACKED_SYSTEM_PROMPT" not in json.dumps(sent)
                assert "HACKED_USER_PROMPT" not in json.dumps(sent)
            else:
                # Single role:system message + context + user_prompt in role:user
                system_msgs = [m for m in sent["messages"] if m["role"] == "system"]
                assert len(system_msgs) == 1
                assert system_msgs[0]["content"] == "You are a strict enterprise compliance assistant."
                user_msg = sent["messages"][-1]
                assert user_msg["role"] == "user"
                assert user_msg["content"] == f"Context:\n{expected_ctx_str}\n\nAdmin default: summarize the context."
                assert "HACKED_SYSTEM_PROMPT" not in json.dumps(sent)
                assert "HACKED_USER_PROMPT" not in json.dumps(sent)
                if node_cls is OllamaNode:
                    assert sent["options"]["top_k"] == 20
                    assert sent["options"]["num_ctx"] == 8192
                    assert sent["options"]["temperature"] == 0.2


@pytest.mark.asyncio
async def test_llm_context_placeholder_and_no_prose_false_positive():
    """
    Verify:
    1. Explicit `{{ context }}` in workflow user_prompt resolves cleanly without duplicating context.
    2. Prose containing the English word 'context' alongside another Jinja variable does NOT drop context!
    """
    node = OllamaNode()
    await node.init()
    node.system_properties = {
        "llm_profile_id": "prof-1",
        "system_prompt": "Use the context carefully. Tone: {{ tone }}",
        "user_prompt": "Admin prompt: summarize.",
    }
    node.user_properties = {}
    node.properties = {**node.system_properties}

    prof = _mock_profile()
    mock_resp = {"message": {"role": "assistant", "content": "ok"}, "prompt_eval_count": 10, "eval_count": 5}

    with (
        patch.object(node, "_load_profile_and_tenant", new=AsyncMock(return_value=(prof, {}))),
        patch("httpx.AsyncClient.post") as mock_post,
    ):
        mock_post.return_value = AsyncMock(status_code=200, json=lambda: mock_resp, raise_for_status=lambda: None)

        # Case A: system_prompt has English word "context" + {{ tone }} (unresolved in execute) -> MUST still include context!
        inp_prose = NodeInput(
            trace_id="t-prose",
            data=json.dumps({"context": "SECRET_FACTS_123"}),
        )
        res_prose = await node.run(inp_prose)
        assert res_prose.status == "success", res_prose.error_message
        sent_prose = mock_post.call_args.kwargs["json"]["messages"]
        assert sent_prose == [
            {"role": "system", "content": "Use the context carefully. Tone: {{ tone }}"},
            {"role": "user", "content": "Context:\nSECRET_FACTS_123\n\nAdmin prompt: summarize."},
        ]

        # Case B: admin user_prompt explicitly uses {{ context }} -> interpolated in place, no duplication
        mock_post.reset_mock()
        node.system_properties["system_prompt"] = "Explain acronyms clearly."
        node.system_properties["user_prompt"] = "Define RAG using: {{ context }}"
        inp_tpl = NodeInput(
            trace_id="t-tpl",
            data=json.dumps({"context": "RAG stands for Retrieval-Augmented Generation."}),
        )
        res_tpl = await node.run(inp_tpl)
        assert res_tpl.status == "success", res_tpl.error_message
        sent_tpl = mock_post.call_args.kwargs["json"]["messages"]
        assert sent_tpl == [
            {"role": "system", "content": "Explain acronyms clearly."},
            {"role": "user", "content": "Define RAG using: RAG stands for Retrieval-Augmented Generation."},
        ]


@pytest.mark.asyncio
async def test_llm_node_contract_and_compulsory_field_violations():
    node = OllamaNode()
    await node.init()
    node.system_properties = {"llm_profile_id": "prof-1", "system_prompt": "Role: helper.", "user_prompt": "Summarize:"}
    node.user_properties = {}
    node.properties = {**node.system_properties}
    prof = _mock_profile()

    # 1. Missing compulsory context
    out_no_ctx = await node.run(NodeInput(trace_id="t-noctx", data="{}"))
    assert out_no_ctx.status == "failure"
    assert out_no_ctx.error_code == 400
    assert "contract_violation" in out_no_ctx.violations
    assert "context" in (out_no_ctx.error_message or "").lower()

    # 2. Malformed JSON string
    out_bad_json = await node.run(NodeInput(trace_id="t-badjson", data="{not valid json"))
    assert out_bad_json.status == "failure"
    assert out_bad_json.error_code == 400
    assert "valid JSON object" in (out_bad_json.error_message or "")

    # 3. Missing / unresolved LLM Profile
    with patch.object(node, "_load_profile_and_tenant", new=AsyncMock(return_value=({}, {}))):
        out_no_prof = await node.run(NodeInput(trace_id="t-noprof", data=json.dumps({"context": "hello"})))
        assert out_no_prof.status == "failure"
        assert out_no_prof.error_code == 400
        assert "llm_profile_id" in (out_no_prof.error_message or "")

    # 4. Missing admin system_prompt (even if workflow tries to pass one!)
    node.system_properties = {"llm_profile_id": "prof-1", "system_prompt": "", "user_prompt": "Summarize:"}
    with patch.object(node, "_load_profile_and_tenant", new=AsyncMock(return_value=(prof, {}))):
        out_no_sys = await node.run(
            NodeInput(
                trace_id="t-nosys",
                data=json.dumps({"context": "hello"}),
                config={"system_prompt": "Workflow cannot supply system_prompt"},
            )
        )
        assert out_no_sys.status == "failure"
        assert out_no_sys.error_code == 400
        assert "system_prompt" in (out_no_sys.error_message or "")

    # 5. Missing admin user_prompt (even if workflow tries to pass one!)
    node.system_properties = {"llm_profile_id": "prof-1", "system_prompt": "Role: helper.", "user_prompt": ""}
    node.properties = {**node.system_properties}
    with patch.object(node, "_load_profile_and_tenant", new=AsyncMock(return_value=(prof, {}))):
        out_no_user = await node.run(
            NodeInput(
                trace_id="t-nouser",
                data=json.dumps({"context": "hello"}),
                config={"user_prompt": "Workflow cannot supply user_prompt"},
            )
        )
        assert out_no_user.status == "failure"
        assert out_no_user.error_code == 400
        assert "user_prompt" in (out_no_user.error_message or "")

    # 6. Extra upstream parameters are ignored and logged (must NOT fail)
    node.system_properties["user_prompt"] = "Summarize:"
    node.properties = {**node.system_properties}
    mock_ok = {"message": {"role": "assistant", "content": "ok"}, "prompt_eval_count": 5, "eval_count": 2, "done_reason": "stop"}
    with (
        patch.object(node, "_load_profile_and_tenant", new=AsyncMock(return_value=(prof, {}))),
        patch("httpx.AsyncClient.post") as mock_post,
        patch.object(node.logger, "warning") as mock_warn,
    ):
        mock_post.return_value = AsyncMock(status_code=200, json=lambda: mock_ok, raise_for_status=lambda: None)
        out_extra = await node.run(
            NodeInput(
                trace_id="t-extra",
                data=json.dumps({"context": "hello", "rogue_field": "x", "extra_meta": 123}),
            )
        )
        assert out_extra.status == "success", out_extra.error_message
        warn_calls = [c for c in mock_warn.call_args_list if c.args and c.args[0] == "llm_ignored_extra_input_fields"]
        assert len(warn_calls) == 1
        assert sorted(warn_calls[0].kwargs["ignored_keys"]) == ["extra_meta", "rogue_field"]

    # 7. Wrong type for context (numeric)
    out_ctx_type = await node.run(NodeInput(trace_id="t-ctype", data=json.dumps({"context": 12345})))
    assert out_ctx_type.status == "failure"
    assert out_ctx_type.error_code == 400
    assert "$.context" in (out_ctx_type.error_message or "")

    # 8. Invalid history role
    out_hist_role = await node.run(
        NodeInput(
            trace_id="t-hrole",
            data=json.dumps({"context": "hi", "history": [{"role": "invalid", "content": "msg"}]}),
        )
    )
    assert out_hist_role.status == "failure"
    assert out_hist_role.error_code == 400
    assert "history" in (out_hist_role.error_message or "")


@pytest.mark.asyncio
async def test_admin_node_config_requires_system_prompt_user_prompt_and_profile_and_hides_system_prompt(
    client: AsyncClient, system_admin_headers: dict
):
    """
    EPIC-LLM-001 end-to-end API governance test:
    1. System Admin cannot save ollama_node if system_prompt, user_prompt, or llm_profile_id is empty (HTTP 400).
    2. System Admin succeeds when all three compulsory fields + valid LLMProfile are provided.
    3. Tenant Admin cannot overwrite system_prompt (locked) and cannot see system_prompt in GET /nodes/ollama_node.
    4. Workflow Designer cannot see system_prompt in workflow node properties or hydrated workflow, and
       cannot override system_prompt or llm_profile_id via PUT /workflows/{id}/nodes/{node_id}/properties.
    """
    from app.core.database import AsyncSessionLocal
    from app.models.db_models import LLMProfileDB

    await NodesRegistry.node_auto_discover()
    await NodesRegistry.sync_with_db()

    ts = int(time.time())
    cust_res = await client.post(
        "/admin/customers",
        json={"name": f"LLM Gov Tenant {ts}", "domain": f"llmgov-{ts}.com"},
        headers=system_admin_headers,
    )
    assert cust_res.status_code == 201
    customer_id = str(cust_res.json()["id"])

    # Create Tenant Admin & Workflow Designer first so LLMProfileDB.created_by has a valid users.id FK
    tadmin_res = await client.post(
        f"/admin/customers/{customer_id}/users",
        json={"email": f"tadmin_gov_{ts}@llmgov.com", "password": "password123", "name": "Tenant Admin", "role": "tenant_admin"},
        headers=system_admin_headers,
    )
    assert tadmin_res.status_code == 201
    tadmin_db = tadmin_res.json()
    tadmin_headers = {
        "Authorization": f"Bearer {create_access_token({'user_id': str(tadmin_db['id']), 'sub': str(tadmin_db['id']), 'email': tadmin_db['email'], 'role': 'tenant_admin', 'customer_id': customer_id})}"
    }

    designer_res = await client.post(
        f"/admin/customers/{customer_id}/users",
        json={"email": f"designer_gov_{ts}@llmgov.com", "password": "password123", "name": "Designer", "role": "workflow_designer"},
        headers=system_admin_headers,
    )
    assert designer_res.status_code == 201
    designer_db = designer_res.json()
    designer_headers = {
        "Authorization": f"Bearer {create_access_token({'user_id': str(designer_db['id']), 'sub': str(designer_db['id']), 'email': designer_db['email'], 'role': 'workflow_designer', 'customer_id': customer_id})}"
    }

    # Create a real LLMProfile for this tenant
    prof_id = f"prof-gov-{ts}"
    async with AsyncSessionLocal() as session:
        session.add(
            LLMProfileDB(
                id=prof_id,
                name=f"Approved Ollama Profile {ts}",
                customer_id=customer_id,
                created_by=str(tadmin_db["id"]),
                is_default=True,
                settings={
                    "generation": {
                        "provider": "ollama",
                        "model": "llama3.2",
                        "url": "http://127.0.0.1:11434/api/chat",
                        "temperature": 0.3,
                        "max_tokens": 512,
                    }
                },
            )
        )
        await session.commit()

    # 1. System Admin save with empty system_prompt -> MUST fail with HTTP 400 prompting for role
    bad_sys = await client.put(
        "/nodes/customer/config/ollama_node",
        json={"properties": {"system_prompt": "", "user_prompt": "Default user prompt", "llm_profile_id": prof_id}},
        headers=system_admin_headers,
    )
    assert bad_sys.status_code == 400
    assert "role" in bad_sys.json()["detail"].lower()

    # 2. System Admin save with empty user_prompt -> MUST fail with HTTP 400
    bad_usr = await client.put(
        "/nodes/customer/config/ollama_node",
        json={"properties": {"system_prompt": "You are a legal analyst.", "user_prompt": "", "llm_profile_id": prof_id}},
        headers=system_admin_headers,
    )
    assert bad_usr.status_code == 400
    assert "user prompt" in bad_usr.json()["detail"].lower()

    # 3. System Admin save with empty or invalid llm_profile_id -> MUST fail with HTTP 400
    bad_prof = await client.put(
        "/nodes/customer/config/ollama_node",
        json={"properties": {"system_prompt": "You are a legal analyst.", "user_prompt": "Summarize.", "llm_profile_id": ""}},
        headers=system_admin_headers,
    )
    assert bad_prof.status_code == 400
    assert "llm profile" in bad_prof.json()["detail"].lower()

    # 4. System Admin save with all three compulsory values -> MUST succeed
    good_sys = await client.put(
        "/nodes/customer/config/ollama_node",
        json={
            "properties": {
                "system_prompt": "You are a confidential enterprise legal analyst.",
                "user_prompt": "Analyze the provided context.",
                "llm_profile_id": prof_id,
            }
        },
        headers=system_admin_headers,
    )
    assert good_sys.status_code == 200, good_sys.text
    assert good_sys.json()["properties"]["system_prompt"] == "You are a confidential enterprise legal analyst."
    assert good_sys.json()["properties"]["user_prompt"] == "Analyze the provided context."
    assert good_sys.json()["properties"]["llm_profile_id"] == prof_id

    # 5. Tenant Admin attempts to hijack system_prompt & user_prompt while binding tenant llm_profile_id
    tenant_put = await client.put(
        "/nodes/customer/config/ollama_node",
        json={
            "properties": {
                "system_prompt": "HIJACKED_BY_TENANT",
                "user_prompt": "HIJACKED_USER_PROMPT_BY_TENANT",
                "llm_profile_id": prof_id,
            }
        },
        headers=tadmin_headers,
    )
    assert tenant_put.status_code == 200, tenant_put.text
    # system_prompt hidden from Tenant Admin, user_prompt locked to System Admin value!
    assert "system_prompt" not in tenant_put.json()["properties"]
    assert tenant_put.json()["properties"]["user_prompt"] == "Analyze the provided context."
    assert NodesRegistry.get_node("ollama_node").system_properties["system_prompt"] == "You are a confidential enterprise legal analyst."
    assert NodesRegistry.get_node("ollama_node").system_properties["user_prompt"] == "Analyze the provided context."

    # 6. Tenant Admin GET /nodes/ollama_node MUST completely hide system_prompt
    get_node_res = await client.get("/nodes/ollama_node", headers=tadmin_headers)
    assert get_node_res.status_code == 200
    sys_keys_visible = [p["key"] for p in get_node_res.json()["node"]["system_properties"]]
    assert "system_prompt" not in sys_keys_visible
    assert "llm_profile_id" in sys_keys_visible
    assert "user_prompt" in sys_keys_visible

    # 7. Workflow Designer creates a workflow with ollama_node & checks visibility + immutability
    wf_id = f"wf-llm-gov-{ts}"
    node_id = "ollama-gov-1"
    wf_create = await client.post(
        "/workflows",
        json={
            "id": wf_id,
            "name": f"LLM Gov WF {ts}",
            "user_id": str(designer_db["id"]),
            "nodes": [
                {
                    "id": node_id,
                    "type": "custom",
                    "position": {"x": 0, "y": 0},
                    "data": {"name": "ollama_node", "label": "Ollama Chat", "properties": {}},
                }
            ],
            "edges": [],
            "category": "testing",
        },
        headers=designer_headers,
    )
    assert wf_create.status_code in (200, 201)

    # Attempt to override system_prompt, user_prompt & llm_profile_id as Workflow Designer
    wf_put = await client.put(
        f"/workflows/{wf_id}/nodes/{node_id}/properties",
        json={
            "system_prompt": "HIJACKED_IN_WORKFLOW",
            "user_prompt": "HIJACKED_USER_PROMPT_IN_WORKFLOW",
            "llm_profile_id": "evil-profile",
            "mapping_template": {"context": "{{ data }}"},
        },
        headers=designer_headers,
    )
    assert wf_put.status_code == 200

    # GET node properties as Workflow Designer: system_prompt hidden, llm_profile_id & user_prompt locked to System Admin!
    props_res = await client.get(f"/workflows/{wf_id}/nodes/{node_id}/properties", headers=designer_headers)
    assert props_res.status_code == 200
    body = props_res.json()
    assert "system_prompt" not in body["properties"]
    assert "system_prompt" not in body["system_properties"]
    assert "system_prompt" not in body["user_properties"]
    assert all(p["key"] != "system_prompt" for p in body["property_schema"])
    assert body["system_properties"]["llm_profile_id"] == prof_id
    assert body["system_properties"]["user_prompt"] == "Analyze the provided context."
    assert "user_prompt" not in body["user_properties"]

    # GET full hydrated workflow as Workflow Designer: system_prompt hidden
    wf_res = await client.get(f"/workflows/{wf_id}", headers=designer_headers)
    assert wf_res.status_code == 200
    wf_nodes = wf_res.json().get("nodes") or wf_res.json().get("nodes_structure") or []
    ollama_data = wf_nodes[0]["data"]
    assert "system_prompt" not in ollama_data["properties"]
    assert "system_prompt" not in ollama_data["system_properties"]
    assert all(p["key"] != "system_prompt" for p in ollama_data["property_schema"])


@pytest.mark.asyncio
async def test_llm_router_get_llm():
    from app.core.llm_router import LLMRouter
    from langchain_openai import ChatOpenAI, AzureChatOpenAI

    try:
        from langchain_ollama import ChatOllama
    except ImportError:
        try:
            from langchain_community.chat_models import ChatOllama
        except ImportError:
            ChatOllama = None

    router = LLMRouter()

    if ChatOllama is not None:
        ollama_llm = await router.get_llm(
            llm_config={
                "provider": "ollama",
                "url": "http://localhost:11434/v1",
                "model": "llama3.2",
                "temperature": 0.5,
                "max_tokens": 512,
            }
        )
        assert isinstance(ollama_llm, ChatOllama)
        assert ollama_llm.model == "llama3.2"
        assert ollama_llm.base_url == "http://localhost:11434"
    else:
        with pytest.raises(ImportError):
            await router.get_llm(llm_config={"provider": "ollama", "url": "http://localhost:11434/v1"})

    azure_llm = await router.get_llm(
        llm_config={"provider": "azure", "url": "https://my-azure.openai.azure.com", "model": "gpt-4o", "api_key": "test-key"}
    )
    assert isinstance(azure_llm, AzureChatOpenAI)

    with pytest.raises(ValueError):
        await router.get_llm(llm_config={"provider": "azure"})

    openai_llm = await router.get_llm(llm_config={"provider": "openai", "model": "gpt-4o-mini", "api_key": "sk-test"})
    assert isinstance(openai_llm, ChatOpenAI)
    assert openai_llm.model_name == "gpt-4o-mini"

    with pytest.raises(ValueError):
        await router.get_llm(llm_config={"provider": "unsupported_llm_provider"})
