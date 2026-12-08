"""
===============================================================================
BLOCK COMMENT: ENGINE-AGNOSTIC NER PROVIDER REGISTRY & SECURE PLUGIN LOADER
Reference: EPIC-NLP-001 / STORY-NLP-PROVIDER-002
Module: backend/app/nodes/built_in/nlp/nlp_analyzer/providers/registry.py
Description:
    Parses System Admin `nlp_providers` JSON from `NodeDB.system_properties`
    and instantiates the matching `NERProvider` (`spacy`, `huggingface`, or
    `custom`).
    SECURITY:
    - `engine="custom"` ONLY loads Python modules located strictly inside the
      system-level `NLP_CUSTOM_PLUGIN_DIR` (`./plugins/nlp`).
    - Rejects path traversal, arbitrary stdlib/third-party modules, and classes
      that do not subclass `NERProvider`.
===============================================================================
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.nodes.built_in.nlp.nlp_analyzer.providers.base import NERProvider

DEFAULT_NLP_PROVIDERS: List[Dict[str, Any]] = [
    {"key": "spacy_sm", "engine": "spacy", "model": "en_core_web_sm", "label_map": {}},
    {"key": "spacy_md", "engine": "spacy", "model": "en_core_web_md", "label_map": {}},
    {"key": "spacy_lg", "engine": "spacy", "model": "en_core_web_lg", "label_map": {}},
]

_SAFE_MODULE_PART_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class NLPProviderSecurityError(PermissionError):
    """Raised when a custom NER provider class_path violates the approved plugin directory boundary."""


def resolve_plugin_dir(explicit_plugin_dir: Optional[str] = None) -> Path:
    if explicit_plugin_dir and str(explicit_plugin_dir).strip():
        return Path(str(explicit_plugin_dir).strip())
    env_override = os.getenv("NLP_CUSTOM_PLUGIN_DIR")
    if env_override and env_override.strip():
        return Path(env_override.strip())
    try:
        from app.core.config import get_settings
        return Path(get_settings().NLP_CUSTOM_PLUGIN_DIR)
    except Exception:
        return Path("./plugins/nlp")


def parse_nlp_providers(system_props: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """Parses and normalizes `nlp_providers` from System Admin `system_properties`."""
    raw = (system_props or {}).get("nlp_providers")
    parsed: Any = raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return [dict(p) for p in DEFAULT_NLP_PROVIDERS]
        try:
            parsed = json.loads(text)
        except Exception:
            return [dict(p) for p in DEFAULT_NLP_PROVIDERS]

    if not isinstance(parsed, list) or not parsed:
        return [dict(p) for p in DEFAULT_NLP_PROVIDERS]

    normalized: List[Dict[str, Any]] = []
    seen = set()
    for item in parsed:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "").strip()
        engine = str(item.get("engine") or "spacy").strip().lower()
        if not key or key in seen or engine not in {"spacy", "huggingface", "custom"}:
            continue
        seen.add(key)
        entry: Dict[str, Any] = {
            "key": key,
            "engine": engine,
            "model": str(item.get("model") or "").strip(),
            "label_map": dict(item.get("label_map") or {}) if isinstance(item.get("label_map"), dict) else {},
        }
        if item.get("class_path"):
            entry["class_path"] = str(item["class_path"]).strip()
        normalized.append(entry)

    return normalized if normalized else [dict(p) for p in DEFAULT_NLP_PROVIDERS]


def get_provider_config(
    provider_key: str,
    system_props: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    target = str(provider_key or "").strip()
    for p in parse_nlp_providers(system_props):
        if p["key"] == target:
            return p
    return None


def _load_custom_provider_class(class_path: str, plugin_dir: Optional[str] = None) -> type:
    """
    Securely loads a custom `NERProvider` subclass strictly from `NLP_CUSTOM_PLUGIN_DIR`.
    Accepted formats:
      - `acme_ner:AcmeProvider` -> `<plugin_dir>/acme_ner.py`
      - `subpkg.acme_ner:AcmeProvider` -> `<plugin_dir>/subpkg/acme_ner.py`
      - `plugins.nlp.acme_ner:AcmeProvider` -> strips leading `plugins.nlp.` prefix
    """
    raw = str(class_path or "").strip()
    if ":" not in raw:
        raise NLPProviderSecurityError(
            f"Invalid custom provider class_path '{raw}'. Expected 'module_path:ClassName'."
        )
    mod_part, cls_name = raw.split(":", 1)
    mod_part = mod_part.strip()
    cls_name = cls_name.strip()

    if not mod_part or not cls_name or not _SAFE_MODULE_PART_RE.match(cls_name):
        raise NLPProviderSecurityError(f"Invalid custom provider class_path '{raw}'.")

    # Strip optional `plugins.nlp.` prefix if System Admin writes package-style path
    if mod_part.startswith("plugins.nlp."):
        mod_part = mod_part[len("plugins.nlp."):]

    parts = mod_part.split(".")
    if not parts or any(not _SAFE_MODULE_PART_RE.match(p) for p in parts):
        raise NLPProviderSecurityError(
            f"Unsafe module path in custom provider class_path '{raw}'."
        )

    base_dir = resolve_plugin_dir(plugin_dir).resolve()
    rel_file = Path(*parts[:-1]) / f"{parts[-1]}.py" if len(parts) > 1 else Path(f"{parts[0]}.py")
    candidate = (base_dir / rel_file).resolve()

    if not candidate.is_relative_to(base_dir):
        raise NLPProviderSecurityError(
            f"Custom provider path '{raw}' escapes approved plugin directory '{base_dir}'."
        )
    if not candidate.is_file():
        raise NLPProviderSecurityError(
            f"Custom provider module '{candidate.name}' not found inside approved plugin directory '{base_dir}'."
        )

    module_name = f"_nlp_custom_plugin_{'_'.join(parts)}"
    spec = importlib.util.spec_from_file_location(module_name, str(candidate))
    if spec is None or spec.loader is None:
        raise NLPProviderSecurityError(f"Unable to load custom provider module from '{candidate}'.")

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    cls_obj = getattr(module, cls_name, None)
    if not isinstance(cls_obj, type) or not issubclass(cls_obj, NERProvider):
        raise NLPProviderSecurityError(
            f"Custom provider '{cls_name}' in '{candidate.name}' must subclass NERProvider."
        )
    return cls_obj


def build_provider(
    provider_cfg: Dict[str, Any],
    *,
    plugin_dir: Optional[str] = None,
) -> NERProvider:
    """Instantiates an unloaded `NERProvider` for the given registry config dict."""
    key = str(provider_cfg.get("key") or "").strip()
    engine = str(provider_cfg.get("engine") or "spacy").strip().lower()
    model = str(provider_cfg.get("model") or "").strip()
    label_map = provider_cfg.get("label_map") if isinstance(provider_cfg.get("label_map"), dict) else {}

    if engine == "spacy":
        from app.nodes.built_in.nlp.nlp_analyzer.providers.spacy_provider import SpacyNERProvider
        return SpacyNERProvider(key=key, model=model, label_map=label_map)

    if engine == "huggingface":
        from app.nodes.built_in.nlp.nlp_analyzer.providers.huggingface_provider import (
            HuggingFaceNERProvider,
        )
        return HuggingFaceNERProvider(key=key, model=model, label_map=label_map)

    if engine == "custom":
        class_path = str(provider_cfg.get("class_path") or "").strip()
        cls_obj = _load_custom_provider_class(class_path, plugin_dir=plugin_dir)
        return cls_obj(key=key, model=model, label_map=label_map)

    raise ValueError(f"Unsupported NER provider engine '{engine}' for key '{key}'.")
