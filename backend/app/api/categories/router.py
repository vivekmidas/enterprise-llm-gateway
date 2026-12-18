from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import or_, select
import structlog
from app.api.auth.dependencies import (
    dynamic_api_guard,
    get_current_user,
    require_admin,
    require_system_admin,
)
from app.core.database import get_db
from app.core.types.users import User
from app.models.db_models import CategoryDB
from app.api.categories.schemas import CategoryCreate, CategoryUpdate, CategoryResponse, CategoryListResponse

logger = structlog.get_logger(__name__)
router = APIRouter(prefix="/categories", tags=["categories"], dependencies=[Depends(dynamic_api_guard)])


def _is_sys_admin(user: User) -> bool:
    return (user.role or "").lower() == "system_admin" or (getattr(user, "role_type", None) or "").lower() == "system_admin"


@router.get("", response_model=CategoryListResponse)
async def get_workflow_categories(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Fetches global default categories + caller's tenant-scoped functional categories (EPIC-RESOURCE-001)."""
    logger.info("get_workflow_categories_request")
    try:
        stmt = select(
            CategoryDB.id,
            CategoryDB.customer_id,
            CategoryDB.group,
            CategoryDB.icon,
            CategoryDB.color,
            CategoryDB.label,
            CategoryDB.description,
        )
        if not _is_sys_admin(current_user) and current_user.customer_id:
            stmt = stmt.where(
                or_(
                    CategoryDB.customer_id.is_(None),
                    CategoryDB.customer_id == str(current_user.customer_id),
                )
            )
        rows = (await db.execute(stmt.order_by(CategoryDB.group.asc()))).mappings().all()
        categories = [CategoryResponse(**dict(r)) for r in rows]
        logger.info("get_workflow_categories_response", count=len(categories))
        return {"categories": categories}
    except Exception as e:
        logger.error("failed_to_load_categories", error=str(e))
        return {"categories": []}


@router.post("", response_model=CategoryResponse, status_code=status.HTTP_201_CREATED)
async def create_category(
    category_in: CategoryCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
):
    """Creates a global category (system_admin) or tenant-scoped functional category (tenant_admin)."""
    logger.info("create_category_request", group=category_in.group)
    owner_customer_id = None if _is_sys_admin(user) else (str(user.customer_id) if user.customer_id else None)
    if not _is_sys_admin(user) and not owner_customer_id:
        raise HTTPException(status_code=403, detail="Tenant context required")

    dup = (
        await db.execute(
            select(CategoryDB.id).where(
                CategoryDB.group == category_in.group,
                CategoryDB.customer_id == owner_customer_id if owner_customer_id else CategoryDB.customer_id.is_(None),
            )
        )
    ).scalar_one_or_none()
    if dup:
        raise HTTPException(status_code=409, detail=f"Category '{category_in.group}' already exists")

    db_category = CategoryDB(**category_in.model_dump(), customer_id=owner_customer_id)
    db.add(db_category)
    await db.commit()
    await db.refresh(db_category)
    logger.info("create_category_response", category_id=db_category.id)
    return db_category


@router.get("/{category_id}", response_model=CategoryResponse)
async def get_category(
    category_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Fetches a single category by ID (global or caller's tenant)."""
    result = await db.execute(select(CategoryDB).where(CategoryDB.id == category_id))
    category = result.scalar_one_or_none()
    if not category:
        raise HTTPException(status_code=404, detail="Category not found")
    if (
        category.customer_id is not None
        and not _is_sys_admin(current_user)
        and str(category.customer_id) != str(current_user.customer_id)
    ):
        raise HTTPException(status_code=404, detail="Category not found")
    return category


@router.put("/{category_id}", response_model=CategoryResponse)
async def update_category(
    category_id: str,
    category_in: CategoryUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
):
    """Updates an existing category (tenant_admin may only edit their own tenant categories)."""
    result = await db.execute(select(CategoryDB).where(CategoryDB.id == category_id))
    db_category = result.scalar_one_or_none()
    if not db_category:
        raise HTTPException(status_code=404, detail="Category not found")
    if not _is_sys_admin(user):
        if db_category.customer_id is None or str(db_category.customer_id) != str(user.customer_id):
            raise HTTPException(status_code=403, detail="Cannot edit global or another tenant's category")

    update_data = category_in.model_dump(exclude_unset=True)
    for field, value in update_data.items():
        setattr(db_category, field, value)

    await db.commit()
    await db.refresh(db_category)
    logger.info("update_category_success", category_id=category_id)
    return db_category


@router.delete("/{category_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_category(
    category_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
):
    """Deletes a category (tenant_admin may only delete their own tenant categories)."""
    result = await db.execute(select(CategoryDB).where(CategoryDB.id == category_id))
    db_category = result.scalar_one_or_none()
    if not db_category:
        raise HTTPException(status_code=404, detail="Category not found")
    if not _is_sys_admin(user):
        if db_category.customer_id is None or str(db_category.customer_id) != str(user.customer_id):
            raise HTTPException(status_code=403, detail="Cannot delete global or another tenant's category")

    await db.delete(db_category)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)