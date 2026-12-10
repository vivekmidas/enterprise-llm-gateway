"""
===============================================================================
BLOCK COMMENT: NLP NER ANALYZER v3.0.0 CORE UNIT TESTS
Reference: EPIC-NLP-001 / STORY-NLP-NER-003
===============================================================================
"""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.core.types.common import NodeInput
from app.nodes.built_in.nlp.nlp_analyzer.model_manager import NLPModelManager
from app.nodes.built_in.nlp.nlp_analyzer.nlp_analyzer_node import NLPQueryAnalyzerNode


def _blank_spacy_pipe(text: str):
    return SimpleNamespace(ents=[])


@pytest.mark.asyncio
async def test_nlp_ner_validation_requires_message():
    node = NLPQueryAnalyzerNode()
    await node.init()

    inp = NodeInput(trace_id="test-val-1", data=json.dumps({}))
    val_res = await node.validate_input(inp)
    assert val_res is not None
    assert val_res.status == "failure"
    assert val_res.error_code == 400


@pytest.mark.asyncio
async def test_nlp_ner_empty_message_returns_all_na_without_loading_model():
    NLPModelManager.get_instance().clear()
    node = NLPQueryAnalyzerNode()
    await node.init()

    inp = NodeInput(trace_id="test-empty-1", data=json.dumps({"message": "   "}))
    with patch.object(NLPModelManager, "get_or_load_provider") as mock_load:
        out = await node.run(inp)
        assert out.status == "success", out.error_message
        mock_load.assert_not_called()

    body = json.loads(out.data)
    assert body["person"] == "NA"
    assert body["org"] == "NA"
    assert body["email"] == "NA"
    assert body["phone"] == "NA"
    assert body["entities_raw"] == []
    assert body["nlp_provider_used"] == "spacy_sm"
    assert body["analysis_source"] == "local"


@pytest.mark.asyncio
async def test_nlp_ner_contact_regex_and_na_without_llm(tmp_path: Path):
    (tmp_path / "en_core_web_sm").mkdir(parents=True, exist_ok=True)
    NLPModelManager.get_instance().clear()

    node = NLPQueryAnalyzerNode()
    await node.init()

    inp = NodeInput(
        trace_id="test-contact-1",
        data=json.dumps({
            "chat_message": "Reach me at alice@acme.io or +1 415-555-0199.",
            "message": "Reach me at alice@acme.io or +1 415-555-0199.",
        }),
        config={"nlp_model_cache_dir": str(tmp_path), "nlp_provider": "spacy_sm"},
    )

    with patch("spacy.load", return_value=_blank_spacy_pipe), patch("httpx.AsyncClient.post") as mock_http:
        out = await node.run(inp)
        assert out.status == "success", out.error_message
        mock_http.assert_not_called()  # NA fields never trigger LLM fallback

    body = json.loads(out.data)
    assert body["chat_message"] == "Reach me at alice@acme.io or +1 415-555-0199."
    assert body["email"] == "alice@acme.io"
    assert body["phone"] == "+1 415-555-0199"
    assert body["person"] == "NA"
    assert body["analysis_source"] == "local"
