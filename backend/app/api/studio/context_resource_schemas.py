"""
Pydantic v2 DTO schemas for Anthropic/MCP Read-Only Context Resources
(EPIC-RESOURCE-001 v1.1.0, Phase 1: STATIC_DOC & KNOWLEDGE_BASE).

All write DTOs enforce `ConfigDict(extra="forbid")`.
"""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


ContextResourceSourceType = Literal["STATIC_DOC", "KNOWLEDGE_BASE"]
ContextResourceMimeType = Literal["text/markdown", "text/plain", "application/json"]
ContextResourceVisibility = Literal["PRIVATE", "TENANT_SHARED"]
ResourceAttachMode = Literal["ALWAYS_ATTACH", "ON_DEMAND"]


class CreateContextResourceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=255)
    slug: str = Field(..., min_length=2, max_length=128)
    description: Optional[str] = Field(default=None, max_length=2000)
    category_id: Optional[str] = Field(default=None, max_length=36)
    uri: Optional[str] = Field(default=None, max_length=512)
    source_type: ContextResourceSourceType = Field(default="STATIC_DOC")
    mime_type: ContextResourceMimeType = Field(default="text/markdown")
    content: Optional[str] = Field(default=None, max_length=200000)
    knowledge_base_id: Optional[str] = Field(default=None, max_length=36)
    visibility: ContextResourceVisibility = Field(default="TENANT_SHARED")
    is_mcp_exposed: bool = Field(default=False)
    is_enabled: bool = Field(default=True)
    customer_id: Optional[str] = Field(default=None, max_length=36)


class UpdateContextResourceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(default=None, min_length=1, max_length=255)
    description: Optional[str] = Field(default=None, max_length=2000)
    category_id: Optional[str] = Field(default=None, max_length=36)
    uri: Optional[str] = Field(default=None, max_length=512)
    mime_type: Optional[ContextResourceMimeType] = Field(default=None)
    content: Optional[str] = Field(default=None, max_length=200000)
    knowledge_base_id: Optional[str] = Field(default=None, max_length=36)
    visibility: Optional[ContextResourceVisibility] = Field(default=None)
    is_mcp_exposed: Optional[bool] = Field(default=None)
    is_enabled: Optional[bool] = Field(default=None)


class ContextResourceSummary(BaseModel):
    id: str
    customer_id: str
    category_id: Optional[str] = None
    category_label: Optional[str] = None
    slug: str
    name: str
    description: Optional[str] = None
    uri: str
    source_type: ContextResourceSourceType
    mime_type: ContextResourceMimeType
    knowledge_base_id: Optional[str] = None
    knowledge_base_name: Optional[str] = None
    visibility: ContextResourceVisibility = "TENANT_SHARED"
    is_mcp_exposed: bool = False
    is_enabled: bool = True
    author_id: Optional[str] = None
    author_name: Optional[str] = None
    content_length: int = 0
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class ContextResourceDetailResponse(ContextResourceSummary):
    content: Optional[str] = None
    source_ref: Dict[str, Any] = Field(default_factory=dict)
    mcp_resource_spec: Dict[str, Any] = Field(default_factory=dict)


class ContextResourceListResponse(BaseModel):
    items: List[ContextResourceSummary]
    total: int


class DeleteContextResourceResponse(BaseModel):
    id: str
    deleted: bool = True


class KnowledgeBaseOption(BaseModel):
    id: str
    name: str
    description: Optional[str] = None
    scope: str = "TENANT"
    is_system: bool = False


class KnowledgeBaseOptionListResponse(BaseModel):
    items: List[KnowledgeBaseOption]
    total: int
