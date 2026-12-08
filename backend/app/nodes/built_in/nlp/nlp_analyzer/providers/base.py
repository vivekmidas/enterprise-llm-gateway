"""
===============================================================================
BLOCK COMMENT: NER PROVIDER ABSTRACT INTERFACE & CANONICAL NORMALIZATION
Reference: EPIC-NLP-001 / STORY-NLP-PROVIDER-002 & STORY-NLP-NER-003
Module: backend/app/nodes/built_in/nlp/nlp_analyzer/providers/base.py
Description:
    Defines the engine-agnostic `NERProvider` interface, `Entity` span model,
    canonical 18 NER fields (`CANONICAL_NER_FIELDS`), regex contact extraction
    (`email`, `phone`), and label-map normalization so every NER engine
    (spaCy, HuggingFace, custom plugin) produces identical output_contract keys
    with literal `"NA"` when a field is absent or inapplicable.
===============================================================================
"""

from __future__ import annotations

import abc
import re
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Tuple

NA_VALUE = "NA"

CANONICAL_NER_FIELDS: Tuple[str, ...] = (
    "person",
    "norp",
    "fac",
    "org",
    "gpe",
    "loc",
    "product",
    "event",
    "work_of_art",
    "law",
    "language",
    "date",
    "time",
    "percent",
    "money",
    "quantity",
    "ordinal",
    "cardinal",
)

CONTACT_FIELDS: Tuple[str, ...] = ("email", "phone")

DEFAULT_SPACY_LABEL_MAP: Dict[str, str] = {
    field.upper(): field for field in CANONICAL_NER_FIELDS
}

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?\d{1,3}[\s.-]?)?(?:\(?\d{3}\)?[\s.-]?)\d{3}[\s.-]?\d{4}(?!\d)")


@dataclass(frozen=True)
class Entity:
    """Normalized entity span emitted by any NERProvider."""

    text: str
    label: str
    start: int = 0
    end: int = 0
    score: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "text": self.text,
            "label": self.label,
            "start": self.start,
            "end": self.end,
            "score": round(float(self.score), 4) if self.score is not None else None,
        }


def _dedupe_join(items: Iterable[str], sep: str = ", ") -> str:
    seen = set()
    ordered: List[str] = []
    for raw in items:
        val = str(raw or "").strip()
        if val and val not in seen:
            seen.add(val)
            ordered.append(val)
    return sep.join(ordered) if ordered else NA_VALUE


def extract_contact_fields(text: str) -> Dict[str, str]:
    """Engine-independent regex extraction for `email` and `phone`, returning `'NA'` when absent."""
    if not text or not text.strip():
        return {"email": NA_VALUE, "phone": NA_VALUE}
    return {
        "email": _dedupe_join(_EMAIL_RE.findall(text)),
        "phone": _dedupe_join(_PHONE_RE.findall(text)),
    }


def normalize_entities_to_fields(
    entities: List[Entity],
    label_map: Optional[Dict[str, str]] = None,
) -> Tuple[Dict[str, str], List[Dict[str, Any]]]:
    """
    Maps engine-native entity labels onto the 18 canonical NER fields using
    `label_map` (merged over `DEFAULT_SPACY_LABEL_MAP`), deduplicates and
    comma-joins values per field, fills absent fields with `'NA'`, and returns
    `(canonical_fields_dict, entities_raw_list)`.
    """
    effective_map: Dict[str, str] = dict(DEFAULT_SPACY_LABEL_MAP)
    if isinstance(label_map, dict):
        for raw_k, raw_v in label_map.items():
            k = str(raw_k or "").strip().upper()
            v = str(raw_v or "").strip().lower()
            if k and v in CANONICAL_NER_FIELDS:
                effective_map[k] = v

    grouped: Dict[str, List[str]] = {f: [] for f in CANONICAL_NER_FIELDS}
    raw_list: List[Dict[str, Any]] = []

    for ent in entities or []:
        if not ent or not str(ent.text or "").strip():
            continue
        raw_list.append(ent.to_dict())
        native_label = str(ent.label or "").strip().upper()
        # Strip BIO prefixes if an adapter emits e.g. B-PER / I-ORG
        if native_label.startswith(("B-", "I-")) and len(native_label) > 2:
            native_label = native_label[2:]
        canonical = effective_map.get(native_label)
        if canonical is None and native_label.lower() in grouped:
            canonical = native_label.lower()
        if canonical in grouped:
            grouped[canonical].append(ent.text.strip())

    canonical_values = {f: _dedupe_join(grouped[f]) for f in CANONICAL_NER_FIELDS}
    return canonical_values, raw_list


class NERProvider(abc.ABC):
    """Abstract base class implemented by all NER provider adapters (spaCy, HF, custom)."""

    def __init__(self, key: str, model: str = "", label_map: Optional[Dict[str, str]] = None) -> None:
        self.key = key
        self.model = model
        self.label_map = dict(label_map or {})

    @abc.abstractmethod
    def load(self, cache_dir: Optional[str] = None) -> None:
        """Loads model artifacts on demand into this provider instance (called inside worker thread)."""

    @abc.abstractmethod
    def extract(self, text: str) -> List[Entity]:
        """Runs synchronous NER inference on `text` and returns normalized `Entity` spans."""

    def check_availability(self, cache_dir: Optional[str] = None) -> Dict[str, Any]:
        """Inspects whether model artifacts are staged without loading them into RAM."""
        return {"available": False, "on_disk": False, "in_python_env": False}
