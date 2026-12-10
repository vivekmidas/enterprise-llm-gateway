"""
Unified Studio Control Panel API Router (STORY-AGENT-001).
Protected by default-deny `dynamic_api_guard` + `get_current_user`.
"""

from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth.dependencies import dynamic_api_guard, get_current_user
from app.api.studio import service
from app.api.studio.schemas import (
    PinAssetRequest,
    PinAssetResponse,
    StudioAssetListResponse,
    StudioAssetProfileResponse,
    StudioOverviewResponse,
    StudioRunsListResponse,
    StudioSearchResponse,
    StudioToolsCatalogResponse,
)
from app.core.database import get_db
from app.core.types.users import User


async def require_studio_access(
    request: Request,
    current_user: User = Depends(dynamic_api_guard),
) -> User:
    """
    Fail-closed authorization guard for Studio Control Panel endpoints.
    Ensures non-authorized roles (e.g. `tenant_user`) receive 403 even if dynamic
    RoutePermissionDB rules have not been seeded yet.
    """
    if service.is_system_admin(current_user):
        return current_user

    method = (request.method or "GET").upper()
    required_any = (
        ("studio:hub:view", "workflows:builder:view", "admin:workflows:view")
        if method == "GET"
        else ("studio:hub:execute", "studio:hub:manage", "workflows:builder:edit", "admin:workflows:edit")
    )
    if any(current_user.has_permission(p, method) for p in required_any):
        return current_user

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Access Denied: Studio Control Panel permission required",
    )


router = APIRouter(
    prefix="/api/studio",
    tags=["Studio Control Panel"],
    dependencies=[Depends(require_studio_access)],
)


@router.get("/overview", response_model=StudioOverviewResponse)
async def studio_overview(
    customer_id: Optional[str] = Query(default=None, description="Tenant filter (system_admin only)"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await service.get_studio_overview(
        db=db,
        current_user=current_user,
        requested_customer_id=customer_id,
    )


@router.get("/assets", response_model=StudioAssetListResponse)
async def studio_assets(
    asset_type: Literal["all", "agent", "workflow"] = Query(default="all"),
    scope: Literal["all", "mine"] = Query(default="all"),
    status: Literal["all", "enabled", "disabled"] = Query(default="all"),
    model_profile_id: Optional[str] = Query(default=None),
    q: Optional[str] = Query(default=None, max_length=100),
    customer_id: Optional[str] = Query(default=None, description="Tenant filter (system_admin only)"),
    limit: int = Query(default=24, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await service.list_studio_assets(
        db=db,
        current_user=current_user,
        asset_type=asset_type,
        scope=scope,
        status_filter=status,
        model_profile_id=model_profile_id,
        q=q,
        requested_customer_id=customer_id,
        limit=limit,
        offset=offset,
    )


@router.get("/assets/{workflow_id}/profile", response_model=StudioAssetProfileResponse)
async def studio_asset_profile(
    workflow_id: str = Path(..., min_length=1, max_length=255),
    minutes: int = Query(default=1440, ge=5, le=1440),
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await service.get_studio_asset_profile(
        db=db,
        current_user=current_user,
        workflow_id=workflow_id,
        minutes=minutes,
        limit=limit,
        offset=offset,
    )


@router.get("/tools", response_model=StudioToolsCatalogResponse)
async def studio_tools(
    tab: Literal["all", "base", "configured", "mcp"] = Query(default="all"),
    taxonomy: Literal["all", "triggers", "models", "tools", "agents"] = Query(default="all"),
    q: Optional[str] = Query(default=None, max_length=100),
    customer_id: Optional[str] = Query(default=None, description="Tenant filter (system_admin only)"),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await service.list_studio_tools(
        db=db,
        current_user=current_user,
        tab=tab,
        taxonomy=taxonomy,
        q=q,
        requested_customer_id=customer_id,
        limit=limit,
        offset=offset,
    )


@router.get("/runs", response_model=StudioRunsListResponse)
async def studio_runs(
    minutes: int = Query(default=1440, ge=5, le=1440),
    workflow_id: Optional[str] = Query(default=None),
    asset_type: Literal["all", "agent", "workflow"] = Query(default="all"),
    status: Literal["all", "completed", "failed", "running"] = Query(default="all"),
    scope: Literal["all", "mine"] = Query(default="all"),
    customer_id: Optional[str] = Query(default=None, description="Tenant filter (system_admin only)"),
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await service.list_studio_runs(
        db=db,
        current_user=current_user,
        minutes=minutes,
        workflow_id=workflow_id,
        asset_type=asset_type,
        status_filter=status,
        scope=scope,
        requested_customer_id=customer_id,
        limit=limit,
        offset=offset,
    )


@router.get("/search", response_model=StudioSearchResponse)
async def studio_search(
    q: str = Query(..., min_length=1, max_length=100),
    customer_id: Optional[str] = Query(default=None, description="Tenant filter (system_admin only)"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await service.search_studio(
        db=db,
        current_user=current_user,
        q=q,
        requested_customer_id=customer_id,
    )


@router.post("/pins", response_model=PinAssetResponse)
async def pin_asset(
    body: PinAssetRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await service.pin_studio_asset(
        db=db,
        current_user=current_user,
        workflow_id=body.workflow_id,
    )


@router.delete("/pins/{workflow_id}", response_model=PinAssetResponse)
async def unpin_asset(
    workflow_id: str = Path(..., min_length=1, max_length=255),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await service.unpin_studio_asset(
        db=db,
        current_user=current_user,
        workflow_id=workflow_id,
    )
