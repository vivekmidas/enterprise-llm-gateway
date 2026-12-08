"""
===============================================================================
BLOCK COMMENT: ENGINE-AGNOSTIC NER PROVIDER PACKAGE
Reference: EPIC-NLP-001 / STORY-NLP-PROVIDER-002
===============================================================================
"""

from app.nodes.built_in.nlp.nlp_analyzer.providers.base import (
    CANONICAL_NER_FIELDS,
    DEFAULT_SPACY_LABEL_MAP,
    NA_VALUE,
    Entity,
    NERProvider,
    extract_contact_fields,
    normalize_entities_to_fields,
)
from app.nodes.built_in.nlp.nlp_analyzer.providers.registry import (
    DEFAULT_NLP_PROVIDERS,
    NLPProviderSecurityError,
    build_provider,
    get_provider_config,
    parse_nlp_providers,
    resolve_plugin_dir,
)

__all__ = [
    "CANONICAL_NER_FIELDS",
    "DEFAULT_NLP_PROVIDERS",
    "DEFAULT_SPACY_LABEL_MAP",
    "Entity",
    "NA_VALUE",
    "NERProvider",
    "NLPProviderSecurityError",
    "build_provider",
    "extract_contact_fields",
    "get_provider_config",
    "normalize_entities_to_fields",
    "parse_nlp_providers",
    "resolve_plugin_dir",
]
