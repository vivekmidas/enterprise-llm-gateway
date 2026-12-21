"""
Service layer for Anthropic/MCP Read-Only Context Resources
(EPIC-RESOURCE-001 v1.1.0, Phase 1: STATIC_DOC & KNOWLEDGE_BASE).

Invariants:
- Explicit SQLAlchemy column projections (zero `SELECT *`).
- Strict tenant isolation & IDOR prevention.
- Read-only context only — never stores credentials or executable actions.
- Separate from Tier-1 `tenant_node_configs` and Tier-2 `tenant_tools`.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException, status
from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.studio.context_resource_schemas import (
    ContextResourceDetailResponse,
    ContextResourceListResponse,
    ContextResourceSummary,
    CreateContextResourceRequest,
    DeleteContextResourceResponse,
    KnowledgeBaseOption,
    KnowledgeBaseOptionListResponse,
    UpdateContextResourceRequest,
)
from app.api.studio.resources_service import _resolve_tenant_id
from app.core.types.users import User
from app.models.db_models import (
    CategoryDB,
    ContextResourceDB,
    KnowledgeBaseDB,
    KnowledgeDocumentDB,
    UserDB,
)

SLUG_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{1,127}$")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_uri(source_type: str, slug: str, raw_uri: Optional[str]) -> str:
    prefix = "kb://" if source_type == "KNOWLEDGE_BASE" else "doc://"
    candidate = (raw_uri or "").strip() or f"{prefix}{slug}"
    if not candidate.startswith(("doc://", "kb://")):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Resource URI must start with 'doc://' or 'kb://'",
        )
    if source_type == "KNOWLEDGE_BASE" and not candidate.startswith("kb://"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="KNOWLEDGE_BASE resource URI must start with 'kb://'",
        )
    if source_type == "STATIC_DOC" and not candidate.startswith("doc://"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="STATIC_DOC resource URI must start with 'doc://'",
        )
    return candidate


def _build_mcp_resource_spec(
    *,
    uri: str,
    name: str,
    description: Optional[str],
    mime_type: str,
) -> Dict[str, Any]:
    spec: Dict[str, Any] = {
        "uri": uri,
        "name": name,
        "mimeType": mime_type,
    }
    if description:
        spec["description"] = description
    return spec


async def _validate_kb_access(db: AsyncSession, tenant_id: str, kb_id: str) -> Dict[str, Any]:
    row = (
        await db.execute(
            select(
                KnowledgeBaseDB.id,
                KnowledgeBaseDB.name,
                KnowledgeBaseDB.description,
                KnowledgeBaseDB.customer_id,
                KnowledgeBaseDB.is_system,
                KnowledgeBaseDB.scope,
            ).where(
                KnowledgeBaseDB.id == kb_id,
                or_(
                    KnowledgeBaseDB.customer_id == tenant_id,
                    KnowledgeBaseDB.is_system.is_(True),
                    KnowledgeBaseDB.scope == "SYSTEM",
                ),
            )
        )
    ).mappings().first()
    if not row:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Knowledge Base '{kb_id}' not found or inaccessible for tenant",
        )
    return dict(row)


async def list_available_knowledge_bases(
    db: AsyncSession,
    current_user: User,
    *,
    requested_customer_id: Optional[str] = None,
) -> KnowledgeBaseOptionListResponse:
    tenant_id = _resolve_tenant_id(current_user, requested_customer_id)
    rows = (
        await db.execute(
            select(
                KnowledgeBaseDB.id,
                KnowledgeBaseDB.name,
                KnowledgeBaseDB.description,
                KnowledgeBaseDB.scope,
                KnowledgeBaseDB.is_system,
            )
            .where(
                or_(
                    KnowledgeBaseDB.customer_id == tenant_id,
                    KnowledgeBaseDB.is_system.is_(True),
                    KnowledgeBaseDB.scope == "SYSTEM",
                )
            )
            .order_by(KnowledgeBaseDB.name.asc())
            .limit(200)
        )
    ).mappings().all()
    items = [
        KnowledgeBaseOption(
            id=str(r["id"]),
            name=str(r["name"]),
            description=r["description"],
            scope=str(r["scope"] or "TENANT"),
            is_system=bool(r["is_system"]),
        )
        for r in rows
    ]
    return KnowledgeBaseOptionListResponse(items=items, total=len(items))


async def list_context_resources(
    db: AsyncSession,
    current_user: User,
    *,
    requested_customer_id: Optional[str] = None,
    source_type: Optional[str] = None,
    category_id: Optional[str] = None,
    mcp_only: bool = False,
    q: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
) -> ContextResourceListResponse:
    tenant_id = _resolve_tenant_id(current_user, requested_customer_id)

    stmt = select(
        ContextResourceDB.id,
        ContextResourceDB.customer_id,
        ContextResourceDB.category_id,
        ContextResourceDB.slug,
        ContextResourceDB.name,
        ContextResourceDB.description,
        ContextResourceDB.uri,
        ContextResourceDB.source_type,
        ContextResourceDB.mime_type,
        ContextResourceDB.content,
        ContextResourceDB.source_ref,
        ContextResourceDB.visibility,
        ContextResourceDB.is_mcp_exposed,
        ContextResourceDB.is_enabled,
        ContextResourceDB.author_id,
        ContextResourceDB.created_at,
        ContextResourceDB.updated_at,
    ).where(ContextResourceDB.customer_id == tenant_id)

    if source_type and source_type in ("STATIC_DOC", "KNOWLEDGE_BASE"):
        stmt = stmt.where(ContextResourceDB.source_type == source_type)
    if category_id:
        stmt = stmt.where(ContextResourceDB.category_id == category_id)
    if mcp_only:
        stmt = stmt.where(ContextResourceDB.is_mcp_exposed.is_(True))
    if q and q.strip():
        like = f"%{q.strip().lower()}%"
        stmt = stmt.where(
            func.lower(ContextResourceDB.name).like(like)
            | func.lower(ContextResourceDB.slug).like(like)
            | func.lower(ContextResourceDB.uri).like(like)
            | func.lower(func.coalesce(ContextResourceDB.description, "")).like(like)
        )

    rows = (
        await db.execute(
            stmt.order_by(ContextResourceDB.name.asc()).limit(min(limit, 200)).offset(max(offset, 0))
        )
    ).mappings().all()

    cat_ids = {str(r["category_id"]) for r in rows if r["category_id"]}
    cat_labels: Dict[str, str] = {}
    if cat_ids:
        c_rows = (
            await db.execute(select(CategoryDB.id, CategoryDB.name).where(CategoryDB.id.in_(list(cat_ids))))
        ).mappings().all()
        cat_labels = {str(c["id"]): str(c["name"]) for c in c_rows}

    author_ids = {str(r["author_id"]) for r in rows if r["author_id"]}
    author_names: Dict[str, str] = {}
    if author_ids:
        u_rows = (
            await db.execute(select(UserDB.id, UserDB.username, UserDB.email).where(UserDB.id.in_(list(author_ids))))
        ).mappings().all()
        author_names = {str(u["id"]): str(u["username"] or u["email"] or u["id"]) for u in u_rows}

    kb_ids = {
        str((r["source_ref"] or {}).get("knowledge_base_id"))
        for r in rows
        if isinstance(r["source_ref"], dict) and (r["source_ref"] or {}).get("knowledge_base_id")
    }
    kb_names: Dict[str, str] = {}
    if kb_ids:
        k_rows = (
            await db.execute(select(KnowledgeBaseDB.id, KnowledgeBaseDB.name).where(KnowledgeBaseDB.id.in_(list(kb_ids))))
        ).mappings().all()
        kb_names = {str(k["id"]): str(k["name"]) for k in k_rows}

    items: List[ContextResourceSummary] = []
    for r in rows:
        sref = r["source_ref"] if isinstance(r["source_ref"], dict) else {}
        kb_id = str(sref["knowledge_base_id"]) if sref.get("knowledge_base_id") else None
        content_str = r["content"] or ""
        items.append(
            ContextResourceSummary(
                id=str(r["id"]),
                customer_id=str(r["customer_id"]),
                category_id=str(r["category_id"]) if r["category_id"] else None,
                category_label=cat_labels.get(str(r["category_id"])) if r["category_id"] else None,
                slug=str(r["slug"]),
                name=str(r["name"]),
                description=r["description"],
                uri=str(r["uri"]),
                source_type=r["source_type"],  # type: ignore[arg-type]
                mime_type=r["mime_type"],  # type: ignore[arg-type]
                knowledge_base_id=kb_id,
                knowledge_base_name=kb_names.get(kb_id) if kb_id else None,
                visibility=r["visibility"] or "TENANT_SHARED",  # type: ignore[arg-type]
                is_mcp_exposed=bool(r["is_mcp_exposed"]),
                is_enabled=bool(r["is_enabled"]),
                author_id=str(r["author_id"]) if r["author_id"] else None,
                author_name=author_names.get(str(r["author_id"])) if r["author_id"] else None,
                content_length=len(content_str),
                created_at=r["created_at"],
                updated_at=r["updated_at"],
            )
        )
    return ContextResourceListResponse(items=items, total=len(items))


async def create_context_resource(
    db: AsyncSession,
    current_user: User,
    payload: CreateContextResourceRequest,
) -> ContextResourceDetailResponse:
    tenant_id = _resolve_tenant_id(current_user, payload.customer_id)
    slug = payload.slug.strip().lower()
    if not SLUG_PATTERN.match(slug):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Slug must start with a lowercase letter and contain only a-z, 0-9, '_', or '-'",
        )

    uri = _normalize_uri(payload.source_type, slug, payload.uri)

    dup = (
        await db.execute(
            select(ContextResourceDB.id).where(
                ContextResourceDB.customer_id == tenant_id,
                or_(ContextResourceDB.slug == slug, ContextResourceDB.uri == uri),
            )
        )
    ).first()
    if dup:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Resource with slug '{slug}' or URI '{uri}' already exists for tenant",
        )

    source_ref: Dict[str, Any] = {}
    content_val: Optional[str] = None
    mime_val = payload.mime_type

    if payload.source_type == "STATIC_DOC":
        if payload.content is None or not payload.content.strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="STATIC_DOC resource requires non-empty content",
            )
        content_val = payload.content
    elif payload.source_type == "KNOWLEDGE_BASE":
        if not payload.knowledge_base_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="KNOWLEDGE_BASE resource requires knowledge_base_id",
            )
        kb = await _validate_kb_access(db, tenant_id, payload.knowledge_base_id)
        source_ref = {"knowledge_base_id": kb["id"], "knowledge_base_name": kb["name"]}
        mime_val = "application/json"

    now = _now_iso()
    rec = ContextResourceDB(
        id=str(uuid.uuid4()),
        customer_id=tenant_id,
        category_id=payload.category_id,
        slug=slug,
        name=payload.name.strip(),
        description=payload.description.strip() if payload.description else None,
        uri=uri,
        source_type=payload.source_type,
        mime_type=mime_val,
        content=content_val,
        source_ref=source_ref,
        visibility=payload.visibility,
        is_mcp_exposed=payload.is_mcp_exposed,
        is_enabled=payload.is_enabled,
        author_id=str(current_user.id) if current_user.id else None,
        created_at=now,
        updated_at=now,
    )
    db.add(rec)
    await db.commit()
    return await get_context_resource(db, current_user, rec.id, requested_customer_id=tenant_id)


async def get_context_resource(
    db: AsyncSession,
    current_user: User,
    resource_id: str,
    *,
    requested_customer_id: Optional[str] = None,
) -> ContextResourceDetailResponse:
    tenant_id = _resolve_tenant_id(current_user, requested_customer_id)
    row = (
        await db.execute(
            select(
                ContextResourceDB.id,
                ContextResourceDB.customer_id,
                ContextResourceDB.category_id,
                ContextResourceDB.slug,
                ContextResourceDB.name,
                ContextResourceDB.description,
                ContextResourceDB.uri,
                ContextResourceDB.source_type,
                ContextResourceDB.mime_type,
                ContextResourceDB.content,
                ContextResourceDB.source_ref,
                ContextResourceDB.visibility,
                ContextResourceDB.is_mcp_exposed,
                ContextResourceDB.is_enabled,
                ContextResourceDB.author_id,
                ContextResourceDB.created_at,
                ContextResourceDB.updated_at,
            ).where(
                ContextResourceDB.id == resource_id,
                ContextResourceDB.customer_id == tenant_id,
            )
        )
    ).mappings().first()
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Context Resource not found")

    sref = row["source_ref"] if isinstance(row["source_ref"], dict) else {}
    kb_id = str(sref["knowledge_base_id"]) if sref.get("knowledge_base_id") else None
    kb_name = sref.get("knowledge_base_name")
    content_str = row["content"] or ""
    return ContextResourceDetailResponse(
        id=str(row["id"]),
        customer_id=str(row["customer_id"]),
        category_id=str(row["category_id"]) if row["category_id"] else None,
        slug=str(row["slug"]),
        name=str(row["name"]),
        description=row["description"],
        uri=str(row["uri"]),
        source_type=row["source_type"],  # type: ignore[arg-type]
        mime_type=row["mime_type"],  # type: ignore[arg-type]
        knowledge_base_id=kb_id,
        knowledge_base_name=str(kb_name) if kb_name else None,
        visibility=row["visibility"] or "TENANT_SHARED",  # type: ignore[arg-type]
        is_mcp_exposed=bool(row["is_mcp_exposed"]),
        is_enabled=bool(row["is_enabled"]),
        author_id=str(row["author_id"]) if row["author_id"] else None,
        content_length=len(content_str),
        content=row["content"],
        source_ref=sref,
        mcp_resource_spec=_build_mcp_resource_spec(
            uri=str(row["uri"]),
            name=str(row["name"]),
            description=row["description"],
            mime_type=str(row["mime_type"]),
        ),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


async def update_context_resource(
    db: AsyncSession,
    current_user: User,
    resource_id: str,
    payload: UpdateContextResourceRequest,
    *,
    requested_customer_id: Optional[str] = None,
) -> ContextResourceDetailResponse:
    tenant_id = _resolve_tenant_id(current_user, requested_customer_id)
    rec = (
        await db.execute(
            select(ContextResourceDB).where(
                ContextResourceDB.id == resource_id,
                ContextResourceDB.customer_id == tenant_id,
            )
        )
    ).scalar_one_or_none()
    if not rec:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Context Resource not found")

    if payload.name is not None:
        rec.name = payload.name.strip()
    if payload.description is not None:
        rec.description = payload.description.strip() or None
    if payload.category_id is not None:
        rec.category_id = payload.category_id or None
    if payload.uri is not None:
        new_uri = _normalize_uri(rec.source_type, rec.slug, payload.uri)
        if new_uri != rec.uri:
            dup = (
                await db.execute(
                    select(ContextResourceDB.id).where(
                        ContextResourceDB.customer_id == tenant_id,
                        ContextResourceDB.uri == new_uri,
                        ContextResourceDB.id != rec.id,
                    )
                )
            ).first()
            if dup:
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"URI '{new_uri}' already in use")
            rec.uri = new_uri
    if payload.mime_type is not None and rec.source_type == "STATIC_DOC":
        rec.mime_type = payload.mime_type
    if payload.content is not None and rec.source_type == "STATIC_DOC":
        rec.content = payload.content
    if payload.knowledge_base_id is not None and rec.source_type == "KNOWLEDGE_BASE":
        kb = await _validate_kb_access(db, tenant_id, payload.knowledge_base_id)
        rec.source_ref = {"knowledge_base_id": kb["id"], "knowledge_base_name": kb["name"]}
    if payload.visibility is not None:
        rec.visibility = payload.visibility
    if payload.is_mcp_exposed is not None:
        rec.is_mcp_exposed = payload.is_mcp_exposed
    if payload.is_enabled is not None:
        rec.is_enabled = payload.is_enabled

    rec.updated_at = _now_iso()
    await db.commit()
    return await get_context_resource(db, current_user, rec.id, requested_customer_id=tenant_id)


async def delete_context_resource(
    db: AsyncSession,
    current_user: User,
    resource_id: str,
    *,
    requested_customer_id: Optional[str] = None,
) -> DeleteContextResourceResponse:
    tenant_id = _resolve_tenant_id(current_user, requested_customer_id)
    res = await db.execute(
        delete(ContextResourceDB).where(
            ContextResourceDB.id == resource_id,
            ContextResourceDB.customer_id == tenant_id,
        )
    )
    if res.rowcount == 0:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Context Resource not found")
    await db.commit()
    return DeleteContextResourceResponse(id=resource_id, deleted=True)


async def render_context_resource_content(
    db: AsyncSession,
    tenant_id: str,
    resource_row: Dict[str, Any],
) -> Tuple[str, str]:
    """Returns `(mime_type, text)` payload for MCP `resources/read` or Agent host context."""
    source_type = resource_row["source_type"]
    mime_type = str(resource_row["mime_type"] or "text/plain")
    if source_type == "STATIC_DOC":
        return mime_type, str(resource_row.get("content") or "")

    # KNOWLEDGE_BASE: return structured metadata + up to 50 indexed document titles
    sref = resource_row.get("source_ref") if isinstance(resource_row.get("source_ref"), dict) else {}
    kb_id = str(sref.get("knowledge_base_id") or "")
    docs_meta: List[Dict[str, Any]] = []
    kb_name = sref.get("knowledge_base_name") or resource_row["name"]
    kb_desc = resource_row.get("description")
    if kb_id:
        kb_row = (
            await db.execute(
                select(KnowledgeBaseDB.name, KnowledgeBaseDB.description).where(
                    KnowledgeBaseDB.id == kb_id,
                    or_(
                        KnowledgeBaseDB.customer_id == tenant_id,
                        KnowledgeBaseDB.is_system.is_(True),
                        KnowledgeBaseDB.scope == "SYSTEM",
                    ),
                )
            )
        ).mappings().first()
        if kb_row:
            kb_name = kb_row["name"]
            kb_desc = kb_row["description"] or kb_desc
        doc_rows = (
            await db.execute(
                select(
                    KnowledgeDocumentDB.id,
                    KnowledgeDocumentDB.title,
                    KnowledgeDocumentDB.file_name,
                    KnowledgeDocumentDB.status,
                )
                .where(KnowledgeDocumentDB.knowledge_base_id == kb_id)
                .limit(50)
            )
        ).mappings().all()
        docs_meta = [
            {
                "id": str(d["id"]),
                "title": d["title"] or d["file_name"],
                "status": d["status"],
            }
            for d in doc_rows
        ]
    payload = {
        "knowledge_base_id": kb_id,
        "name": kb_name,
        "description": kb_desc,
        "documents": docs_meta,
    }
    return "application/json", json.dumps(payload, default=str)


async def list_mcp_context_resources(
    db: AsyncSession,
    current_user: User,
    *,
    requested_customer_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    tenant_id = _resolve_tenant_id(current_user, requested_customer_id)
    rows = (
        await db.execute(
            select(
                ContextResourceDB.uri,
                ContextResourceDB.name,
                ContextResourceDB.description,
                ContextResourceDB.mime_type,
            )
            .where(
                ContextResourceDB.customer_id == tenant_id,
                ContextResourceDB.is_enabled.is_(True),
                ContextResourceDB.is_mcp_exposed.is_(True),
            )
            .order_by(ContextResourceDB.name.asc())
            .limit(200)
        )
    ).mappings().all()
    return [
        _build_mcp_resource_spec(
            uri=str(r["uri"]),
            name=str(r["name"]),
            description=r["description"],
            mime_type=str(r["mime_type"]),
        )
        for r in rows
    ]


async def read_mcp_context_resource(
    db: AsyncSession,
    current_user: User,
    *,
    uri: str,
    requested_customer_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    tenant_id = _resolve_tenant_id(current_user, requested_customer_id)
    row = (
        await db.execute(
            select(
                ContextResourceDB.id,
                ContextResourceDB.name,
                ContextResourceDB.description,
                ContextResourceDB.uri,
                ContextResourceDB.source_type,
                ContextResourceDB.mime_type,
                ContextResourceDB.content,
                ContextResourceDB.source_ref,
            ).where(
                ContextResourceDB.customer_id == tenant_id,
                ContextResourceDB.uri == uri,
                ContextResourceDB.is_enabled.is_(True),
                ContextResourceDB.is_mcp_exposed.is_(True),
            )
        )
    ).mappings().first()
    if not row:
        return None
    mime_type, text = await render_context_resource_content(db, tenant_id, dict(row))
    return {
        "contents": [
            {
                "uri": str(row["uri"]),
                "mimeType": mime_type,
                "text": text,
            }
        ]
    }
