"""
===============================================================================
BLOCK COMMENT: HUGGINGFACE TOKEN-CLASSIFICATION NER PROVIDER ADAPTER
Reference: EPIC-NLP-001 / STORY-NLP-PROVIDER-002
Module: backend/app/nodes/built_in/nlp/nlp_analyzer/providers/huggingface_provider.py
Description:
    Optional built-in HuggingFace NER adapter wrapping
    `transformers.pipeline("token-classification", aggregation_strategy="simple")`.
    - Lazy imports `transformers` only when `load()` is invoked.
    - Checks `<NLP_MODEL_CACHE_DIR>/<model_dir>` first, then local HF cache
      (`local_files_only=True` to avoid unexpected runtime downloads).
    - Fails fast with `NLPModelNotAvailableError` if `transformers` or model
      artifacts are not staged.
===============================================================================
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any, Dict, List, Optional

import structlog

from app.nodes.built_in.nlp.nlp_analyzer.model_manager import (
    NLPModelManager,
    NLPModelNotAvailableError,
)
from app.nodes.built_in.nlp.nlp_analyzer.providers.base import Entity, NERProvider

logger = structlog.get_logger("HuggingFaceNERProvider")


class HuggingFaceNERProvider(NERProvider):
    """NERProvider implementation backed by HuggingFace `token-classification` pipeline."""

    def __init__(self, key: str, model: str, label_map: Optional[Dict[str, str]] = None) -> None:
        super().__init__(key=key, model=model, label_map=label_map)
        self._pipeline: Any = None

    @staticmethod
    def _find_disk_dir(model_name: str, cache_dir: Optional[str] = None) -> Optional[Path]:
        clean = str(model_name or "").strip()
        if not clean or ".." in clean or clean.startswith(("/", "\\")):
            return None
        base_dir = NLPModelManager.resolve_cache_dir(cache_dir)
        # Support either exact subdir (e.g. `dslim/bert-base-NER`) or flattened (`dslim--bert-base-NER`)
        candidates = [
            base_dir / clean,
            base_dir / clean.replace("/", "--"),
        ]
        for cand in candidates:
            try:
                if cand.is_dir() and cand.resolve().is_relative_to(base_dir.resolve()):
                    return cand
            except Exception:
                continue
        return None

    @staticmethod
    def _transformers_installed() -> bool:
        try:
            return importlib.util.find_spec("transformers") is not None
        except Exception:
            return False

    def check_availability(self, cache_dir: Optional[str] = None) -> Dict[str, Any]:
        disk_dir = self._find_disk_dir(self.model, cache_dir=cache_dir)
        tf_ok = self._transformers_installed()
        return {
            "available": tf_ok and (disk_dir is not None),
            "on_disk": disk_dir is not None,
            "in_python_env": tf_ok,
        }

    def load(self, cache_dir: Optional[str] = None) -> None:
        if self._pipeline is not None:
            return

        try:
            import transformers  # Lazy import on first execution
        except ImportError as exc:
            raise NLPModelNotAvailableError(
                f"Optional package 'transformers' is required for HuggingFace provider '{self.key}': {exc}"
            ) from exc

        disk_dir = self._find_disk_dir(self.model, cache_dir=cache_dir)
        target = str(disk_dir) if disk_dir is not None else self.model
        logger.info("hf_provider_loading", provider=self.key, model=self.model, target=target)
        try:
            self._pipeline = transformers.pipeline(
                "token-classification",
                model=target,
                aggregation_strategy="simple",
                model_kwargs={"local_files_only": True},
            )
        except Exception as exc:
            raise NLPModelNotAvailableError(
                f"Failed to load HuggingFace NER model '{self.model}' (provider '{self.key}'): {exc}"
            ) from exc

    def extract(self, text: str) -> List[Entity]:
        if self._pipeline is None:
            raise RuntimeError(f"HuggingFaceNERProvider '{self.key}' must be loaded before extract().")
        raw_preds = self._pipeline(text) or []
        entities: List[Entity] = []
        for item in raw_preds:
            if not isinstance(item, dict):
                continue
            word = str(item.get("word") or item.get("text") or "").strip()
            label = str(item.get("entity_group") or item.get("entity") or item.get("label") or "").strip()
            if not word or not label:
                continue
            raw_score = item.get("score")
            entities.append(
                Entity(
                    text=word,
                    label=label,
                    start=int(item.get("start") or 0),
                    end=int(item.get("end") or 0),
                    score=float(raw_score) if raw_score is not None else None,
                )
            )
        return entities
