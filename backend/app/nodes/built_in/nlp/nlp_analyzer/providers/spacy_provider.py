"""
===============================================================================
BLOCK COMMENT: SPACY NER PROVIDER ADAPTER
Reference: EPIC-NLP-001 / STORY-NLP-PROVIDER-002
Module: backend/app/nodes/built_in/nlp/nlp_analyzer/providers/spacy_provider.py
Description:
    Built-in spaCy NER adapter:
    - Lazy imports `spacy` only when `load()` is invoked on demand.
    - Checks `<NLP_MODEL_CACHE_DIR>/<model>` first, then installed Python wheel
      via `importlib.util.find_spec(model)`.
    - Fails fast with `NLPModelNotAvailableError` if not staged (no downloads).
===============================================================================
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

import structlog

from app.nodes.built_in.nlp.nlp_analyzer.model_manager import (
    NLPModelManager,
    NLPModelNotAvailableError,
)
from app.nodes.built_in.nlp.nlp_analyzer.providers.base import Entity, NERProvider

logger = structlog.get_logger("SpacyNERProvider")


class SpacyNERProvider(NERProvider):
    """NERProvider implementation backed by a local spaCy pipeline."""

    def __init__(self, key: str, model: str, label_map: Optional[Dict[str, str]] = None) -> None:
        super().__init__(key=key, model=model, label_map=label_map)
        self._pipeline: Any = None

    @staticmethod
    def _find_disk_dir(model_name: str, cache_dir: Optional[str] = None) -> Optional[Path]:
        safe_name = os.path.basename(str(model_name or "").strip())
        if not safe_name or safe_name != str(model_name).strip() or safe_name in {".", ".."}:
            return None
        base_dir = NLPModelManager.resolve_cache_dir(cache_dir)
        candidate = base_dir / safe_name
        return candidate if candidate.is_dir() else None

    @staticmethod
    def _is_wheel_installed(model_name: str) -> bool:
        safe_name = str(model_name or "").strip()
        if not safe_name or "/" in safe_name or "\\" in safe_name or "." in safe_name:
            return False
        try:
            return importlib.util.find_spec(safe_name) is not None
        except (ImportError, ValueError, AttributeError):
            return False

    def check_availability(self, cache_dir: Optional[str] = None) -> Dict[str, Any]:
        disk_dir = self._find_disk_dir(self.model, cache_dir=cache_dir)
        wheel_ok = self._is_wheel_installed(self.model)
        return {
            "available": (disk_dir is not None) or wheel_ok,
            "on_disk": disk_dir is not None,
            "in_python_env": wheel_ok,
        }

    def load(self, cache_dir: Optional[str] = None) -> None:
        if self._pipeline is not None:
            return

        disk_dir = self._find_disk_dir(self.model, cache_dir=cache_dir)
        wheel_ok = False if disk_dir is not None else self._is_wheel_installed(self.model)

        if disk_dir is None and not wheel_ok:
            resolved_dir = NLPModelManager.resolve_cache_dir(cache_dir)
            raise NLPModelNotAvailableError(
                f"spaCy model '{self.model}' (provider '{self.key}') is not pre-installed. "
                f"Stage it under '{resolved_dir / self.model}' or install wheel '{self.model}'."
            )

        try:
            import spacy  # Lazy import on first execution
        except ImportError as exc:
            raise NLPModelNotAvailableError(
                f"Python package 'spacy' is not installed in runtime: {exc}"
            ) from exc

        load_target = str(disk_dir) if disk_dir is not None else self.model
        source = "disk_cache" if disk_dir is not None else "python_wheel"
        logger.info("spacy_provider_loading", provider=self.key, model=self.model, source=source)
        try:
            self._pipeline = spacy.load(load_target)
        except Exception as exc:
            raise NLPModelNotAvailableError(
                f"Failed to load spaCy model '{self.model}' from {source}: {exc}"
            ) from exc

    def extract(self, text: str) -> List[Entity]:
        if self._pipeline is None:
            raise RuntimeError(f"SpacyNERProvider '{self.key}' must be loaded before extract().")
        doc = self._pipeline(text)
        entities: List[Entity] = []
        for ent in getattr(doc, "ents", None) or []:
            ent_text = str(getattr(ent, "text", "") or "").strip()
            ent_label = str(getattr(ent, "label_", "") or "").strip()
            if ent_text and ent_label:
                entities.append(
                    Entity(
                        text=ent_text,
                        label=ent_label,
                        start=int(getattr(ent, "start_char", 0) or 0),
                        end=int(getattr(ent, "end_char", 0) or 0),
                        score=None,
                    )
                )
        return entities
