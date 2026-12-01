import uuid
from typing import List, Tuple
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.category import Category
from app.models.product import Product
from app.schemas.category import CategoryCreate, CategoryUpdate
from app.core.exceptions import AppException


def _base_query():
    return select(Category).where(Category.is_deleted == False)


async def get_category_by_id(db: AsyncSession, category_id: uuid.UUID) -> Category | None:
    result = await db.execute(_base_query().where(Category.id == category_id))
    return result.scalar_one_or_none()


async def get_all_categories(
    db: AsyncSession,
    tenant_id: uuid.UUID | None = None,
    is_active: bool | None = None,
    page: int = 1,
    limit: int = 20,
) -> Tuple[List[Category], int]:
    query = _base_query()

    if tenant_id:
        query = query.where(Category.tenant_id == tenant_id)
    if is_active is not None:
        query = query.where(Category.is_active == is_active)

    total = (await db.execute(select(func.count()).select_from(query.subquery()))).scalar() or 0
    result = await db.execute(query.offset((page - 1) * limit).limit(limit))
    return result.scalars().all(), total


async def create_category(db: AsyncSession, cat_in: CategoryCreate) -> Category:
    cat = Category(**cat_in.model_dump())
    db.add(cat)
    await db.flush()
    await db.refresh(cat)  # load server-generated timestamps before serialization
    return cat


async def update_category(db: AsyncSession, cat: Category, cat_in: CategoryUpdate) -> Category:
    for field, value in cat_in.model_dump(exclude_unset=True).items():
        setattr(cat, field, value)
    await db.flush()
    # `updated_at` has a server-side onupdate (func.now()); SQLAlchemy expires it after the
    # UPDATE, so refresh reloads it inside the async context — otherwise serializing the
    # object triggers a lazy DB read on a sync attribute access → MissingGreenlet (500).
    await db.refresh(cat)
    return cat


async def soft_delete_category(db: AsyncSession, cat: Category) -> None:
    product_count = (await db.execute(
        select(func.count()).select_from(
            select(Product).where(
                Product.category_id == cat.id,
                Product.is_deleted == False,
            ).subquery()
        )
    )).scalar() or 0

    if product_count > 0:
        raise AppException(
            status_code=400,
            detail=f"Cannot delete category with {product_count} active product(s) assigned"
        )

    cat.is_deleted = True
    await db.flush()