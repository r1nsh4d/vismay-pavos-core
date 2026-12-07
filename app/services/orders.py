import uuid
from datetime import datetime, date, timezone
from typing import Optional, List, Tuple, Union
from sqlalchemy import select, func, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.order import (
    Order, OrderItem, OrderReturn, OrderStatus, OrderType,
    ReturnType, PriceType, VisitType, CANCELLABLE_STATUSES, STOCK_RESTORE_STATUSES,
)
from app.models.product import Product, ProductVariant
from app.models.set_type import SetType, SetTypeItem
from app.models.stock import Stock, BundleStock
from app.models.shop import Shop
from app.schemas.order import (
    BundleOrderCreate, IndividualOrderCreate,
    SplitOrderInput, CreateOrderReturnInput,
    OrderQuoteRequest,
)
from app.core.exceptions import AppException
from app.config import settings
from app.services.attendance import _haversine_km


async def _derive_order_location(db: AsyncSession, shop_id, lat, lng, accuracy):
    """From the order's capture GPS, work out the distance to the shop and whether it
    counts as on-site. Returns (visit_type, distance_m) — both None if we can't tell
    (no order location, or the shop has no coordinates yet).

    on_site when within SHOP_ENTRY_MAX_DISTANCE_M (plus GPS accuracy slack) of the shop,
    otherwise off_site — the same geofence used for shop check-in.
    """
    if lat is None or lng is None:
        return None, None
    shop = await db.scalar(select(Shop).where(Shop.id == shop_id))
    addr = dict(shop.address or {}) if shop else {}
    slat, slng = addr.get("latitude"), addr.get("longitude")
    if slat is None or slng is None:
        return None, None
    distance_m = _haversine_km(float(slat), float(slng), float(lat), float(lng)) * 1000.0
    allowed_m = settings.SHOP_ENTRY_MAX_DISTANCE_M + (accuracy or 0)
    visit = VisitType.on_site if distance_m <= allowed_m else VisitType.off_site
    return visit, round(distance_m, 2)


async def _apply_order_location(db: AsyncSession, order: Order, data) -> None:
    """Store the order's capture GPS on the order and set visit_type + distance.

    Falls back to a client-supplied `visit_type` when no location is captured (so the
    flag still works if the app can't get GPS)."""
    order.order_lat = data.order_lat
    order.order_lng = data.order_lng
    order.order_location_accuracy = data.order_accuracy
    visit, dist = await _derive_order_location(
        db, data.shop_id, data.order_lat, data.order_lng, data.order_accuracy
    )
    order.order_distance_m = dist
    order.visit_type = visit if visit is not None else data.visit_type


# ── Helpers ────────────────────────────────────────────────────────────────────

def _now():
    return datetime.now(timezone.utc)


def _stamp(order: Order, status: OrderStatus) -> None:
    mapping = {
        OrderStatus.placed: "placed_at",
        OrderStatus.verified: "verified_at",
        OrderStatus.assigned: "assigned_at",
        OrderStatus.approved: "approved_at",
        OrderStatus.estimated: "estimated_at",
        OrderStatus.billed: "billed_at",
        OrderStatus.packing: "packing_at",
        OrderStatus.dispatched: "dispatched_at",
        OrderStatus.delivered: "delivered_at",
        OrderStatus.cancelled: "cancelled_at",
        OrderStatus.rejected: "rejected_at",
        OrderStatus.returned: "returned_at",
    }
    field = mapping.get(status)
    if field and not getattr(order, field):
        setattr(order, field, _now())


def _user_full_name(user) -> Optional[str]:
    if not user:
        return None
    return f"{user.first_name} {user.last_name}".strip() if user.last_name else user.first_name


def _distributor_name(user) -> Optional[str]:
    """Returns business_name from profile_data if available, else full name."""
    if not user:
        return None
    if user.profile_data and user.profile_data.get("business_name"):
        return user.profile_data["business_name"]
    return _user_full_name(user)


def _get_unit_price(product: Product, price_type: PriceType) -> float:
    if price_type == PriceType.dp:
        return float(product.dp_price)
    return float(product.mrp)


def _recalculate_totals(order: Order, items=None) -> None:
    source = items if items is not None else order.items
    subtotal = sum(float(i.total_price) for i in source)
    percent_discount = round(subtotal * float(order.discount_percent) / 100, 2)
    flat_discount = float(order.discount_flat)
    discount_amount = round(min(percent_discount + flat_discount, subtotal), 2)
    order.subtotal = subtotal
    order.discount_amount = discount_amount
    order.total_amount = round(subtotal - discount_amount, 2)


async def quote_order(db: AsyncSession, data: OrderQuoteRequest) -> dict:
    """Authoritative cart total — the SAME math as order creation, but creates nothing
    and touches no stock.

    The app should display these numbers instead of computing its own, so the cart total
    can never drift from what the order will actually cost. Mirrors the per-line pricing in
    `create_bundle_order` / `create_individual_order` and the rounding in `_recalculate_totals`.
    """
    lines: list[dict] = []
    subtotal = 0.0

    for item in data.items:
        product = await db.scalar(select(Product).where(Product.id == item.product_id))
        if not product:
            raise AppException(status_code=404, detail=f"Product {item.product_id} not found")
        unit_price = _get_unit_price(product, data.price_type)  # PER PIECE

        if item.set_type_id is not None:
            # Bundle line: `count` is a number of BOXES; a box holds `set_qty` pieces.
            set_type = await db.scalar(select(SetType).where(SetType.id == item.set_type_id))
            if not set_type:
                raise AppException(status_code=404, detail=f"SetType {item.set_type_id} not found")
            set_qty = int(set_type.total_pieces or 0)
            pieces = item.count * set_qty
            line_total = round(unit_price * set_qty * item.count, 2)  # perPiece × piecesPerSet × boxes
            lines.append({
                "product_id": product.id,
                "product_name": product.name,
                "set_type_id": set_type.id,
                "set_type_name": set_type.name,
                "set_qty": set_qty,
                "box_count": item.count,
                "variant_id": None,
                "count": item.count,
                "pieces": pieces,
                "unit_price": unit_price,
                "line_total": line_total,
            })
        else:
            # Individual line: `count` is a number of PIECES.
            pieces = item.count
            line_total = round(unit_price * item.count, 2)
            lines.append({
                "product_id": product.id,
                "product_name": product.name,
                "set_type_id": None,
                "set_type_name": None,
                "set_qty": None,
                "box_count": None,
                "variant_id": item.variant_id,
                "count": item.count,
                "pieces": pieces,
                "unit_price": unit_price,
                "line_total": line_total,
            })
        subtotal += line_total

    subtotal = round(subtotal, 2)
    percent_discount = round(subtotal * float(data.discount_percent) / 100, 2)
    flat_discount = float(data.discount_flat)
    discount_amount = round(min(percent_discount + flat_discount, subtotal), 2)
    total_amount = round(subtotal - discount_amount, 2)

    return {
        "price_type": data.price_type,
        "item_count": len(lines),
        "subtotal": subtotal,
        "discount_percent": float(data.discount_percent),
        "discount_flat": flat_discount,
        "discount_amount": discount_amount,
        "total_amount": total_amount,
        "lines": lines,
    }


# ── Queries ────────────────────────────────────────────────────────────────────

def _order_list_query():
    return (
        select(Order)
        .where(Order.is_deleted == False)  # noqa
        .options(
            selectinload(Order.items).selectinload(OrderItem.product),
            selectinload(Order.items).selectinload(OrderItem.variant),
            selectinload(Order.items).selectinload(OrderItem.set_type),
            selectinload(Order.shop),
            selectinload(Order.creator),
            selectinload(Order.executive),
            selectinload(Order.distributor),
            selectinload(Order.tenant),
        )
    )


def _order_detail_query():
    return (
        select(Order)
        .where(Order.is_deleted == False)  # noqa
        .options(
            selectinload(Order.items).selectinload(OrderItem.product),
            selectinload(Order.items).selectinload(OrderItem.variant),
            selectinload(Order.items).selectinload(OrderItem.set_type),
            selectinload(Order.items).selectinload(OrderItem.item_returns),
            selectinload(Order.child_orders).selectinload(Order.items).selectinload(OrderItem.product),
            selectinload(Order.child_orders).selectinload(Order.items).selectinload(OrderItem.variant),
            selectinload(Order.child_orders).selectinload(Order.items).selectinload(OrderItem.set_type),
            selectinload(Order.child_orders).selectinload(Order.items).selectinload(OrderItem.item_returns),
            selectinload(Order.order_returns).selectinload(OrderReturn.product),
            selectinload(Order.order_returns).selectinload(OrderReturn.variant),
            selectinload(Order.order_returns).selectinload(OrderReturn.set_type),
            selectinload(Order.order_returns).selectinload(OrderReturn.processor),
            selectinload(Order.shop),
            selectinload(Order.creator),
            selectinload(Order.executive),
            selectinload(Order.distributor),
            selectinload(Order.tenant),
        )
    )


# ── Fetch ──────────────────────────────────────────────────────────────────────

async def get_order_by_id(db: AsyncSession, order_id: uuid.UUID) -> Optional[Order]:
    result = await db.execute(_order_detail_query().where(Order.id == order_id))
    return result.scalar_one_or_none()


async def search_orders(
    db: AsyncSession,
    search: Optional[str] = None,
    tenant_id: Optional[uuid.UUID] = None,
    shop_id: Optional[uuid.UUID] = None,
    distributor_id: Optional[uuid.UUID] = None,
    assigned_executive: Optional[uuid.UUID] = None,
    status: Optional[Union[OrderStatus, List[OrderStatus]]] = None,
    order_type: Optional[OrderType] = None,
    parent_only: bool = True,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    page: int = 1,
    limit: int = 20,
) -> Tuple[List[Order], int]:
    filters = [Order.is_deleted == False]  # noqa

    if parent_only:
        filters.append(Order.parent_order_id == None)  # noqa
    if tenant_id:
        filters.append(Order.tenant_id == tenant_id)
    if shop_id:
        filters.append(Order.shop_id == shop_id)
    if distributor_id:
        filters.append(Order.distributor_id == distributor_id)
    if assigned_executive:
        filters.append(Order.assigned_executive == assigned_executive)
    if status:
        if isinstance(status, (list, tuple, set)):
            filters.append(Order.status.in_(list(status)))
        else:
            filters.append(Order.status == status)
    if order_type:
        filters.append(Order.order_type == order_type)
    if date_from:
        filters.append(Order.created_at >= datetime.combine(date_from, datetime.min.time()))
    if date_to:
        filters.append(Order.created_at <= datetime.combine(date_to, datetime.max.time()))
    if search:
        term = f"%{search.strip()}%"
        filters.append(or_(
            Order.order_number.ilike(term),
            Order.bill_number.ilike(term),
            Order.secondary_bill_number.ilike(term),
            Order.notes.ilike(term),
        ))

    total = (await db.execute(
        select(func.count(Order.id)).where(*filters)
    )).scalar() or 0

    result = await db.execute(
        _order_list_query()
        .where(*filters)
        .offset((page - 1) * limit)
        .limit(limit)
        .order_by(Order.created_at.desc())
    )
    return result.scalars().unique().all(), total


# ── Order number ───────────────────────────────────────────────────────────────

async def _generate_order_number(db: AsyncSession) -> str:
    today = datetime.utcnow().strftime("%Y%m%d")
    prefix = f"ORD-{today}-"
    count = (await db.execute(
        select(func.count()).where(Order.order_number.like(f"{prefix}%"))
    )).scalar() or 0
    return f"{prefix}{str(count + 1).zfill(4)}"


# ── Stock helpers ──────────────────────────────────────────────────────────────

async def _get_available_individual(db: AsyncSession, variant_id: uuid.UUID) -> int:
    stock = await db.scalar(select(Stock).where(Stock.variant_id == variant_id))
    return int(stock.individual_count) if stock else 0


async def _get_available_bundle(
    db: AsyncSession, product_id: uuid.UUID, set_type_id: uuid.UUID
) -> int:
    size_items = (await db.execute(
        select(SetTypeItem).where(SetTypeItem.set_type_id == set_type_id)
    )).scalars().all()

    if not size_items:
        return 0

    min_available = None
    for si in size_items:
        variant = await db.scalar(
            select(ProductVariant).where(
                ProductVariant.product_id == product_id,
                ProductVariant.size == si.size,
            )
        )
        if not variant:
            return 0
        stock = await db.scalar(
            select(Stock).where(Stock.variant_id == variant.id)
            .options(selectinload(Stock.bundle_stocks))
        )
        bundle_stock = next(
            (bs for bs in stock.bundle_stocks if bs.set_type_id == set_type_id), None
        ) if stock else None
        available = (
            bundle_stock.bundle_count // si.quantity
        ) if bundle_stock and si.quantity > 0 else 0
        if min_available is None or available < min_available:
            min_available = available

    return min_available or 0


async def _set_qty(db: AsyncSession, set_type_id) -> int:
    """Pieces per set (`set_type.total_pieces`).

    OrderItem.count (and ri.count / diff) are stored in PIECES, while bundle stock maths
    work in SETS. This converts: sets = pieces // set_qty. Orders are always whole sets,
    so the division is exact.
    """
    st = await db.scalar(select(SetType).where(SetType.id == set_type_id))
    return int(st.total_pieces) if st and st.total_pieces else 0


async def _apply_bundle_stock(
    db: AsyncSession, item: OrderItem, pieces: int, sign: int
) -> None:
    """Add (sign=+1) or remove (sign=-1) bundle stock for `pieces` worth of an item.

    `pieces` is converted to whole sets first, then each size's bundle_count is moved by
    `sets * si.quantity` — so returning 1 box of 8 pieces moves exactly 1 set, not 8.
    """
    set_qty = await _set_qty(db, item.set_type_id)
    sets = pieces // set_qty if set_qty else 0
    if not sets:
        return
    size_items = (await db.execute(
        select(SetTypeItem).where(SetTypeItem.set_type_id == item.set_type_id)
    )).scalars().all()
    for si in size_items:
        variant = await db.scalar(
            select(ProductVariant).where(
                ProductVariant.product_id == item.product_id,
                ProductVariant.size == si.size,
            )
        )
        if not variant:
            continue
        stock = await db.scalar(
            select(Stock).where(Stock.variant_id == variant.id)
            .options(selectinload(Stock.bundle_stocks))
        )
        if not stock:
            continue
        bundle_stock = next(
            (bs for bs in stock.bundle_stocks if bs.set_type_id == item.set_type_id), None
        )
        if bundle_stock:
            bundle_stock.bundle_count += sign * sets * si.quantity


async def _deduct_stock_for_item(
    db: AsyncSession, item: OrderItem, order_type: OrderType, count: int
) -> None:
    # `count` is in PIECES (OrderItem.count is stored in pieces for both order types).
    if order_type == OrderType.individual:
        stock = await db.scalar(select(Stock).where(Stock.variant_id == item.variant_id))
        if stock:
            stock.individual_count -= count
    elif order_type == OrderType.bundle:
        await _apply_bundle_stock(db, item, count, sign=-1)
    await db.flush()


async def _restore_stock_for_item(
    db: AsyncSession, item: OrderItem, order_type: OrderType, count: int
) -> None:
    # `count` is in PIECES (mirror of _deduct_stock_for_item).
    if order_type == OrderType.individual:
        stock = await db.scalar(select(Stock).where(Stock.variant_id == item.variant_id))
        if stock:
            stock.individual_count += count
    elif order_type == OrderType.bundle:
        await _apply_bundle_stock(db, item, count, sign=+1)
    await db.flush()


async def _restore_all_stock(db: AsyncSession, order: Order) -> None:
    for item in order.items:
        await _restore_stock_for_item(db, item, order.order_type, item.count)


# ── Create ─────────────────────────────────────────────────────────────────────

async def create_bundle_order(
    db: AsyncSession, data: BundleOrderCreate, created_by: uuid.UUID
) -> Order:
    if not data.items:
        raise AppException(status_code=400, detail="Order must have at least one item")

    order = Order(
        order_number=await _generate_order_number(db),
        tenant_id=data.tenant_id,
        shop_id=data.shop_id,
        created_by=created_by,
        assigned_executive=data.assigned_executive or created_by,
        distributor_id=data.distributor_id,
        order_type=OrderType.bundle,
        price_type=data.price_type,
        notes=data.notes,
        status=OrderStatus.placed,
        discount_percent=0,
        discount_flat=0,
        subtotal=0,
        discount_amount=0,
        total_amount=0,
        stock_deducted=False,
        placed_at=_now(),
    )
    db.add(order)
    await db.flush()
    await _apply_order_location(db, order, data)

    order_items = []
    for item in data.items:
        product = await db.scalar(select(Product).where(Product.id == item.product_id))
        if not product:
            raise AppException(status_code=404, detail=f"Product {item.product_id} not found")
        set_type = await db.scalar(select(SetType).where(SetType.id == item.set_type_id))
        if not set_type:
            raise AppException(status_code=404, detail=f"SetType {item.set_type_id} not found")

        unit_price = _get_unit_price(product, data.price_type)
        set_qty = set_type.total_pieces

        oi = OrderItem(
            order_id=order.id,
            product_id=item.product_id,
            set_type_id=item.set_type_id,
            variant_id=None,
            count=item.count * set_qty,
            unit_price=unit_price,
            total_price=unit_price * set_qty * item.count,
        )
        db.add(oi)
        order_items.append((oi, item.count))  # carry the bundle count

    await db.flush()
    _recalculate_totals(order, items=[oi for oi, _ in order_items])

    for oi, _bundle_count in order_items:
        # oi.count is in PIECES (sets × set_qty); the helper converts back to sets.
        await _deduct_stock_for_item(db, oi, OrderType.bundle, oi.count)

    order.stock_deducted = True
    await db.flush()
    return await get_order_by_id(db, order.id)


async def create_individual_order(
    db: AsyncSession, data: IndividualOrderCreate, created_by: uuid.UUID
) -> Order:
    if not data.items:
        raise AppException(status_code=400, detail="Order must have at least one item")

    order = Order(
        order_number=await _generate_order_number(db),
        tenant_id=data.tenant_id,
        shop_id=data.shop_id,
        created_by=created_by,
        assigned_executive=data.assigned_executive or created_by,
        distributor_id=data.distributor_id,
        order_type=OrderType.individual,
        price_type=data.price_type,
        notes=data.notes,
        status=OrderStatus.placed,
        discount_percent=0,
        discount_flat=0,
        subtotal=0,
        discount_amount=0,
        total_amount=0,
        stock_deducted=False,
        placed_at=_now(),
    )
    db.add(order)
    await db.flush()
    await _apply_order_location(db, order, data)

    order_items = []
    for item in data.items:
        product = await db.scalar(select(Product).where(Product.id == item.product_id))
        if not product:
            raise AppException(status_code=404, detail=f"Product {item.product_id} not found")
        variant = await db.scalar(
            select(ProductVariant).where(
                ProductVariant.id == item.variant_id,
                ProductVariant.product_id == item.product_id,
            )
        )
        if not variant:
            raise AppException(
                status_code=404,
                detail=f"Variant {item.variant_id} not found for product {item.product_id}"
            )

        unit_price = _get_unit_price(product, data.price_type)
        oi = OrderItem(
            order_id=order.id,
            product_id=item.product_id,
            variant_id=item.variant_id,
            set_type_id=None,
            count=item.count,
            unit_price=unit_price,
            total_price=unit_price * item.count,
        )
        db.add(oi)
        order_items.append(oi)

    await db.flush()
    _recalculate_totals(order, items=order_items)

    for oi in order_items:
        await _deduct_stock_for_item(db, oi, OrderType.individual, oi.count)

    order.stock_deducted = True
    await db.flush()
    return await get_order_by_id(db, order.id)


# ── Edit item at pre-bill stage ────────────────────────────────────────────────

async def _change_item_count(db: AsyncSession, order: Order, item: OrderItem, new_count: int) -> None:
    """Change a single line's count and adjust stock by the difference (no commit, no totals).

    Units: `count` is in PIECES for both order types. For a bundle item it must be a whole
    multiple of the set size (1 box = set_qty pieces), matching how bundle orders are created.
    Stock is only touched when the order already has its stock deducted (`stock_deducted`).
    An increase is checked against available stock and rejected (409) if short — nothing is
    changed. Raises AppException on any invalid input, which rolls back the whole request.
    """
    if new_count is None or new_count <= 0:
        raise AppException(
            status_code=400,
            detail="Count must be at least 1. To remove a line, cancel or split the order instead.",
            error_code="INVALID_COUNT",
        )

    diff = new_count - item.count
    if diff == 0:
        return

    set_name = item.set_type.name if item.set_type else "this set"

    if order.order_type == OrderType.bundle:
        set_qty = await _set_qty(db, item.set_type_id)
        if set_qty <= 0:
            raise AppException(status_code=400, detail=f"Set size unknown for {set_name}", error_code="SET_SIZE_UNKNOWN")
        if new_count % set_qty != 0:
            raise AppException(
                status_code=400,
                detail=(f"Count for {set_name} must be a whole number of boxes: a multiple of "
                        f"{set_qty} pieces (1 box = {set_qty} pieces). Got {new_count}."),
                error_code="NOT_WHOLE_BOX",
            )
        if order.stock_deducted and diff > 0:
            available_sets = await _get_available_bundle(db, item.product_id, item.set_type_id)
            sets_needed = diff // set_qty
            if available_sets < sets_needed:
                raise AppException(
                    status_code=409,
                    detail=(f"Only {available_sets} boxes ({available_sets * set_qty} pieces) of "
                            f"{set_name} available, cannot increase by {sets_needed} boxes."),
                    error_code="INSUFFICIENT_STOCK",
                )
    else:  # individual — count and stock are both in units
        if order.stock_deducted and diff > 0:
            available = await _get_available_individual(db, item.variant_id)
            if available < diff:
                raise AppException(
                    status_code=409,
                    detail=f"Only {available} units available, cannot increase by {diff}.",
                    error_code="INSUFFICIENT_STOCK",
                )

    if order.stock_deducted:
        if diff > 0:
            await _deduct_stock_for_item(db, item, order.order_type, diff)
        else:
            await _restore_stock_for_item(db, item, order.order_type, abs(diff))

    item.count = new_count
    item.total_price = float(item.unit_price) * new_count


async def update_order_item(
    db: AsyncSession,
    order: Order,
    order_item_id: uuid.UUID,
    new_count: int,
) -> Order:
    item = next((i for i in order.items if i.id == order_item_id), None)
    if not item:
        raise AppException(status_code=404, detail="Order item not found")
    await _change_item_count(db, order, item, new_count)
    _recalculate_totals(order)
    await db.flush()
    return await get_order_by_id(db, order.id)


async def update_order_items_bulk(
    db: AsyncSession,
    order: Order,
    changes: list[tuple[uuid.UUID, int]],
) -> Order:
    """Apply several item-count changes atomically. Any failure raises and the request rolls
    back, so it's all-or-nothing. `changes` is a list of (order_item_id, new_count)."""
    if not changes:
        raise AppException(status_code=400, detail="No item changes provided", error_code="EMPTY_BULK")
    items_by_id = {i.id: i for i in order.items}
    seen: set = set()
    for item_id, new_count in changes:
        if item_id in seen:
            raise AppException(
                status_code=400,
                detail=f"Order item {item_id} listed more than once",
                error_code="DUPLICATE_ITEM",
            )
        seen.add(item_id)
        item = items_by_id.get(item_id)
        if not item:
            raise AppException(
                status_code=404,
                detail=f"Order item {item_id} not found in this order",
                error_code="ITEM_NOT_FOUND",
            )
        await _change_item_count(db, order, item, new_count)
    _recalculate_totals(order)
    await db.flush()
    return await get_order_by_id(db, order.id)


async def update_order_price_type(
    db: AsyncSession,
    order: Order,
    new_price_type: PriceType,
    notes: Optional[str] = None,
) -> Order:
    """Switch an order between MRP and DP pricing. Re-prices every line from its product at
    the new price type, then recomputes subtotal / discount / total. Any existing discount
    (percent or flat) is preserved and re-applied against the new subtotal. Counts are not
    touched, so no stock moves. Caller enforces the before-billing + role guards."""
    order.price_type = new_price_type
    for item in order.items:
        if item.product is None:
            continue  # defensive: product is eager-loaded, but never divide the order over a gap
        item.unit_price = _get_unit_price(item.product, new_price_type)
        item.total_price = float(item.unit_price) * item.count
    if notes:
        order.notes = notes
    _recalculate_totals(order)
    await db.flush()
    return await get_order_by_id(db, order.id)


# ── Full pre-verified edit ──────────────────────────────────────────────────────

async def _add_order_line(db: AsyncSession, order: Order, inp) -> None:
    """Add a brand-new line to an existing (stock-deducted) order, deducting stock.

    The line must match the order's type: bundle lines need `set_type_id` and `count` in BOXES;
    individual lines need `variant_id` and `count` in pieces. Availability is checked and a 409
    is raised (rolling back the whole edit) if stock is short.
    """
    if not inp.product_id:
        raise AppException(status_code=400, detail="productId is required to add a new line", error_code="MISSING_PRODUCT")
    if inp.count is None or inp.count <= 0:
        raise AppException(status_code=400, detail="A new line needs a count of at least 1", error_code="INVALID_COUNT")

    product = await db.scalar(select(Product).where(Product.id == inp.product_id))
    if not product:
        raise AppException(status_code=404, detail=f"Product {inp.product_id} not found")

    unit_price = _get_unit_price(product, order.price_type)

    if order.order_type == OrderType.bundle:
        if not inp.set_type_id:
            raise AppException(status_code=400, detail="setTypeId is required to add a bundle line", error_code="MISSING_SET_TYPE")
        set_type = await db.scalar(select(SetType).where(SetType.id == inp.set_type_id))
        if not set_type:
            raise AppException(status_code=404, detail=f"SetType {inp.set_type_id} not found")
        set_qty = int(set_type.total_pieces or 0)
        if set_qty <= 0:
            raise AppException(status_code=400, detail=f"Set size unknown for {set_type.name}", error_code="SET_SIZE_UNKNOWN")
        boxes = inp.count
        pieces = boxes * set_qty
        if order.stock_deducted:
            available_sets = await _get_available_bundle(db, inp.product_id, inp.set_type_id)
            if available_sets < boxes:
                raise AppException(
                    status_code=409,
                    detail=(f"Only {available_sets} boxes ({available_sets * set_qty} pieces) of "
                            f"{set_type.name} available, cannot add {boxes} boxes."),
                    error_code="INSUFFICIENT_STOCK",
                )
        oi = OrderItem(
            order_id=order.id,
            product_id=inp.product_id,
            set_type_id=inp.set_type_id,
            variant_id=None,
            count=pieces,
            unit_price=unit_price,
            total_price=unit_price * pieces,
        )
        db.add(oi)
        await db.flush()
        if order.stock_deducted:
            await _deduct_stock_for_item(db, oi, OrderType.bundle, pieces)
    else:  # individual
        if not inp.variant_id:
            raise AppException(status_code=400, detail="variantId is required to add an individual line", error_code="MISSING_VARIANT")
        variant = await db.scalar(
            select(ProductVariant).where(
                ProductVariant.id == inp.variant_id,
                ProductVariant.product_id == inp.product_id,
            )
        )
        if not variant:
            raise AppException(
                status_code=404,
                detail=f"Variant {inp.variant_id} not found for product {inp.product_id}",
            )
        if order.stock_deducted:
            available = await _get_available_individual(db, inp.variant_id)
            if available < inp.count:
                raise AppException(
                    status_code=409,
                    detail=f"Only {available} units available, cannot add {inp.count}.",
                    error_code="INSUFFICIENT_STOCK",
                )
        oi = OrderItem(
            order_id=order.id,
            product_id=inp.product_id,
            variant_id=inp.variant_id,
            set_type_id=None,
            count=inp.count,
            unit_price=unit_price,
            total_price=unit_price * inp.count,
        )
        db.add(oi)
        await db.flush()
        if order.stock_deducted:
            await _deduct_stock_for_item(db, oi, OrderType.individual, inp.count)


async def full_edit_order(db: AsyncSession, order: Order, data) -> Order:
    """Fully edit a pre-verified order in one call: price type, discount, notes, and the line
    items (change counts, add lines, remove lines). Stock is moved for every count change /
    add / remove; the bundle whole-box rule still holds. Totals are recomputed at the end.

    Caller enforces the guards (super_admin + status == placed). Any failure raises and the
    whole edit rolls back — it is all-or-nothing.
    """
    # 1. Price type — re-price every existing line before counts change.
    if data.price_type is not None and data.price_type != order.price_type:
        order.price_type = data.price_type
        for item in order.items:
            if item.product is not None:
                item.unit_price = _get_unit_price(item.product, data.price_type)
                item.total_price = float(item.unit_price) * item.count

    # 2. Discount + notes.
    if data.discount_percent is not None:
        if data.discount_percent < 0:
            raise AppException(status_code=400, detail="discountPercent cannot be negative", error_code="INVALID_DISCOUNT")
        order.discount_percent = data.discount_percent
    if data.discount_flat is not None:
        if data.discount_flat < 0:
            raise AppException(status_code=400, detail="discountFlat cannot be negative", error_code="INVALID_DISCOUNT")
        order.discount_flat = data.discount_flat
    if data.notes is not None:
        order.notes = data.notes

    # 3. Line items — update / remove / add.
    if data.items:
        items_by_id = {i.id: i for i in order.items}
        for inp in data.items:
            if inp.order_item_id:
                item = items_by_id.get(inp.order_item_id)
                if not item:
                    raise AppException(
                        status_code=404,
                        detail=f"Order item {inp.order_item_id} not found in this order",
                        error_code="ITEM_NOT_FOUND",
                    )
                if inp.count == 0:
                    # Remove the line — restore the stock it was holding, then delete it.
                    if order.stock_deducted:
                        await _restore_stock_for_item(db, item, order.order_type, item.count)
                    await db.delete(item)
                else:
                    if order.order_type == OrderType.bundle:
                        set_qty = await _set_qty(db, item.set_type_id)
                        if set_qty <= 0:
                            raise AppException(status_code=400, detail="Set size unknown for this line", error_code="SET_SIZE_UNKNOWN")
                        new_pieces = inp.count * set_qty  # count is BOXES → pieces
                    else:
                        new_pieces = inp.count
                    await _change_item_count(db, order, item, new_pieces)
            else:
                await _add_order_line(db, order, inp)

    await db.flush()

    # 4. Recompute totals over whatever lines remain; never leave an empty order.
    remaining = (await db.execute(
        select(OrderItem).where(OrderItem.order_id == order.id)
    )).scalars().all()
    if not remaining:
        raise AppException(
            status_code=400,
            detail="An order must have at least one item. Cancel the order instead of removing every line.",
            error_code="EMPTY_ORDER",
        )
    _recalculate_totals(order, items=remaining)
    await db.flush()
    return await get_order_by_id(db, order.id)


# ── Estimate split preview ─────────────────────────────────────────────────────

async def get_estimate_split_preview(db: AsyncSession, order: Order) -> dict:
    shortfall_items = []
    fully_available_items = []

    for item in order.items:
        if order.order_type == OrderType.individual:
            available_now = await _get_available_individual(db, item.variant_id)  # pieces
            set_qty = None  # individual lines have no box size
        else:
            # _get_available_bundle returns whole SETS; item.count is in PIECES, so convert
            # to pieces (sets × set_qty). Bundle availability is therefore always a whole
            # number of boxes — never a part-box.
            available_sets = await _get_available_bundle(db, item.product_id, item.set_type_id)
            set_qty = await _set_qty(db, item.set_type_id)
            available_now = available_sets * set_qty  # pieces

        available_at_placement = available_now + item.count
        coverable = min(item.count, max(0, available_at_placement))
        shortfall = item.count - coverable

        item_data = {
            "orderItemId": str(item.id),
            "productId": str(item.product_id),
            "productName": item.product.name if item.product else None,
            "variantId": str(item.variant_id) if item.variant_id else None,
            "variantSize": item.variant.size if item.variant else None,
            "variantColor": item.variant.color if item.variant else None,
            "setTypeId": str(item.set_type_id) if item.set_type_id else None,
            "setTypeName": item.set_type.name if item.set_type else None,
            "setQty": set_qty or None,
            "boxCount": (item.count // set_qty) if set_qty else None,
            "requested": item.count,
            "available": coverable,
            "shortfall": shortfall,
        }

        if shortfall > 0:
            shortfall_items.append(item_data)
        else:
            fully_available_items.append(serialize_order_item(item))

    return {
        "hasShortfall": len(shortfall_items) > 0,
        "shortfallItems": shortfall_items,
        "fullyAvailableItems": fully_available_items,
    }


# ── Split ──────────────────────────────────────────────────────────────────────

async def split_order(
    db: AsyncSession,
    order: Order,
    split_input: SplitOrderInput,
    created_by: uuid.UUID,
) -> Order:
    # ── 1. Validate the split request against parent's current items ──────
    parent_items_by_id = {item.id: item for item in order.items}
    validated = []

    for si in split_input.items:
        parent_item = parent_items_by_id.get(si.order_item_id)
        if not parent_item:
            raise AppException(
                status_code=404,
                detail=f"OrderItem {si.order_item_id} not found in order {order.order_number}"
            )
        if si.count <= 0:
            raise AppException(
                status_code=400, detail="Split count must be greater than 0",
                error_code="INVALID_COUNT",
            )
        if si.count > parent_item.count:
            raise AppException(
                status_code=400,
                detail=f"Split count {si.count} exceeds item count {parent_item.count}",
                error_code="COUNT_EXCEEDS_LINE",
            )
        # Bundle lines move in whole boxes only (1 box = set_qty pieces). Because the parent
        # line is itself a whole number of boxes, a whole-box split keeps both the moved part
        # and the remainder whole — matching order creation and the item-quantity edit rule.
        if order.order_type == OrderType.bundle:
            set_qty = await _set_qty(db, parent_item.set_type_id)
            set_name = parent_item.set_type.name if parent_item.set_type else "this set"
            if set_qty <= 0:
                raise AppException(
                    status_code=400, detail=f"Set size unknown for {set_name}",
                    error_code="SET_SIZE_UNKNOWN",
                )
            if si.count % set_qty != 0:
                raise AppException(
                    status_code=400,
                    detail=(f"Split count for {set_name} must be a whole number of boxes: a "
                            f"multiple of {set_qty} pieces (1 box = {set_qty} pieces). "
                            f"Got {si.count}."),
                    error_code="NOT_WHOLE_BOX",
                )
        validated.append({"parent_item": parent_item, "split_count": si.count})

    # Sanity guard: refuse to move EVERY line item — parent would be empty.
    if len(validated) == len(order.items) and all(
        v["split_count"] == v["parent_item"].count for v in validated
    ):
        raise AppException(
            status_code=400,
            detail="Cannot split all items — parent order would become empty"
        )

    # ── 2. Create the new (child or sibling) order shell ─────────────────
    is_child = split_input.create_as == "child"
    new_order = Order(
        order_number=await _generate_order_number(db),
        tenant_id=order.tenant_id,
        shop_id=order.shop_id,
        created_by=created_by,
        assigned_executive=order.assigned_executive,
        distributor_id=order.distributor_id,
        parent_order_id=order.id if is_child else None,
        order_type=order.order_type,
        price_type=order.price_type,
        status=OrderStatus.approved,
        placed_at=_now(),
        discount_percent=0,
        discount_flat=0,
        subtotal=0,
        discount_amount=0,
        total_amount=0,
        stock_deducted=True,
        notes=split_input.notes or f"Split from {order.order_number}",
    )
    # A split CHILD is the same commercial order as its parent, just fulfilled in
    # parts later. Inherit the parent's order date so the whole split family reports
    # in the month the ORIGINAL order arrived — not the month the split happened.
    # (The split moment itself is still captured in `placed_at` for audit.) Because
    # every child inherits from its parent, nested splits chain back to the root date.
    # Siblings (create_as="sibling") are deliberately standalone orders, so they keep
    # their own creation date and appear as fresh orders in the split month.
    if is_child:
        new_order.created_at = order.created_at
    db.add(new_order)
    await db.flush()

    # ── 3. Move items: create new on child, reduce or mark-for-removal on parent ──
    new_items: List[OrderItem] = []
    items_to_remove: List[OrderItem] = []

    for v in validated:
        parent_item = v["parent_item"]
        split_count = v["split_count"]
        remaining = parent_item.count - split_count

        new_item = OrderItem(
            order_id=new_order.id,
            product_id=parent_item.product_id,
            variant_id=parent_item.variant_id,
            set_type_id=parent_item.set_type_id,
            count=split_count,
            unit_price=parent_item.unit_price,
            total_price=float(parent_item.unit_price) * split_count,
        )
        db.add(new_item)
        new_items.append(new_item)

        if remaining == 0:
            # Whole line moves to child — drop from parent
            items_to_remove.append(parent_item)
        else:
            # Partial move — reduce on parent
            parent_item.count = remaining
            parent_item.total_price = float(parent_item.unit_price) * remaining

    # ── 4. Sync the in-memory collection with the DB delete ──────────────
    # This is the critical fix: without remove(), order.items still holds the
    # deleted rows in memory, _recalculate_totals sums them, and the wrong
    # subtotal gets persisted. The remove() keeps both sides consistent.
    for item in items_to_remove:
        if item in order.items:
            order.items.remove(item)
        await db.delete(item)

    await db.flush()

    # ── 5. Recalculate totals using the now-correct in-memory state ──────
    _recalculate_totals(order)
    _recalculate_totals(new_order, items=new_items)

    await db.flush()

    return await get_order_by_id(db, new_order.id)


# ── Status transitions ─────────────────────────────────────────────────────────

async def verify_order(db: AsyncSession, order: Order, notes: Optional[str]) -> Order:
    order.status = OrderStatus.verified
    _stamp(order, OrderStatus.verified)
    if notes:
        order.notes = notes
    await db.flush()
    return await get_order_by_id(db, order.id)


async def assign_distributor(
    db: AsyncSession, order: Order, distributor_id: uuid.UUID, notes: Optional[str]
) -> Order:
    order.distributor_id = distributor_id
    order.status = OrderStatus.assigned
    _stamp(order, OrderStatus.assigned)
    if notes:
        order.notes = notes
    await db.flush()
    return await get_order_by_id(db, order.id)


async def approve_order(db: AsyncSession, order: Order, notes: Optional[str]) -> Order:
    order.status = OrderStatus.approved
    _stamp(order, OrderStatus.approved)
    if notes:
        order.notes = notes
    await db.flush()
    return await get_order_by_id(db, order.id)


async def hold_order(db: AsyncSession, order: Order, notes: Optional[str]) -> Order:
    order.status = OrderStatus.on_hold
    if notes:
        order.notes = notes
    await db.flush()
    return await get_order_by_id(db, order.id)


async def unhold_order(db: AsyncSession, order: Order, notes: Optional[str]) -> Order:
    order.status = OrderStatus.assigned
    if notes:
        order.notes = notes
    await db.flush()
    return await get_order_by_id(db, order.id)


async def reject_order(db: AsyncSession, order: Order, notes: Optional[str]) -> Order:
    if order.stock_deducted:
        await _restore_all_stock(db, order)
        order.stock_deducted = False
    order.status = OrderStatus.rejected
    _stamp(order, OrderStatus.rejected)
    if notes:
        order.notes = notes
    await db.flush()
    return await get_order_by_id(db, order.id)


async def cancel_order(db: AsyncSession, order: Order, notes: Optional[str]) -> Order:
    if order.status not in CANCELLABLE_STATUSES:
        raise AppException(
            status_code=400,
            detail=f"Order in status '{order.status}' cannot be cancelled"
        )
    if order.stock_deducted:
        await _restore_all_stock(db, order)
        order.stock_deducted = False
    order.status = OrderStatus.cancelled
    _stamp(order, OrderStatus.cancelled)
    if notes:
        order.notes = notes
    await db.flush()
    return await get_order_by_id(db, order.id)


async def estimate_order(db: AsyncSession, order: Order, notes: Optional[str]) -> Order:
    _recalculate_totals(order)
    order.status = OrderStatus.estimated
    _stamp(order, OrderStatus.estimated)
    if notes:
        order.notes = notes
    await db.flush()
    return await get_order_by_id(db, order.id)


def _apply_bill_numbers(
    order: Order,
    bill_number: Optional[str] = None,
    secondary_bill_number: Optional[str] = None,
) -> None:
    """Set/update the bill numbers when a non-empty value is supplied (never wipes an existing one)."""
    if bill_number:
        order.bill_number = bill_number
    if secondary_bill_number:
        order.secondary_bill_number = secondary_bill_number


async def bill_order(
    db: AsyncSession, order: Order, bill_number: Optional[str] = None, notes: Optional[str] = None,
    secondary_bill_number: Optional[str] = None,) -> Order:
    order.status = OrderStatus.billed
    _stamp(order, OrderStatus.billed)
    _apply_bill_numbers(order, bill_number, secondary_bill_number)
    if notes:
        order.notes = notes
    await db.flush()
    return await get_order_by_id(db, order.id)


async def apply_discount(
    db: AsyncSession,
    order: Order,
    discount_percent: Optional[float],
    discount_flat: Optional[float],
    notes: Optional[str],
    bill_number: Optional[str] = None,
    secondary_bill_number: Optional[str] = None,
) -> Order:
    if discount_percent is not None:
        if not (0 <= discount_percent <= 100):
            raise AppException(status_code=400, detail="discount_percent must be between 0 and 100")
        order.discount_percent = discount_percent
    if discount_flat is not None:
        if discount_flat < 0:
            raise AppException(status_code=400, detail="discount_flat must be >= 0")
        order.discount_flat = discount_flat
    if notes:
        order.notes = notes
    _apply_bill_numbers(order, bill_number, secondary_bill_number)
    _recalculate_totals(order)
    await db.flush()
    return await get_order_by_id(db, order.id)


async def move_to_packing(
    db: AsyncSession, order: Order, notes: Optional[str], bill_number: Optional[str] = None,
    secondary_bill_number: Optional[str] = None,
) -> Order:
    order.status = OrderStatus.packing
    _stamp(order, OrderStatus.packing)
    if notes:
        order.notes = notes
    _apply_bill_numbers(order, bill_number, secondary_bill_number)
    await db.flush()
    return await get_order_by_id(db, order.id)


async def dispatch_order(
    db: AsyncSession,
    order: Order,
    delivery_partner: str,
    tracking_number: Optional[str],
    tracking_link: Optional[str],
    delivery_notes: Optional[str],
    dispatched_box_count: Optional[int],
    notes: Optional[str],
    bill_number: Optional[str] = None,
    secondary_bill_number: Optional[str] = None,
) -> Order:
    order.status = OrderStatus.dispatched
    _stamp(order, OrderStatus.dispatched)
    order.delivery_partner = delivery_partner
    order.tracking_number = tracking_number
    order.tracking_link = tracking_link
    order.delivery_notes = delivery_notes
    order.dispatched_box_count = dispatched_box_count if dispatched_box_count else 0
    if notes:
        order.notes = notes
    _apply_bill_numbers(order, bill_number, secondary_bill_number)
    await db.flush()
    return await get_order_by_id(db, order.id)


async def deliver_order(
    db: AsyncSession, order: Order, notes: Optional[str], bill_number: Optional[str] = None,
    secondary_bill_number: Optional[str] = None,
) -> Order:
    order.status = OrderStatus.delivered
    _stamp(order, OrderStatus.delivered)
    if notes:
        order.notes = notes
    _apply_bill_numbers(order, bill_number, secondary_bill_number)
    await db.flush()
    return await get_order_by_id(db, order.id)


async def update_delivered_at(
    db: AsyncSession, order: Order, delivered_at: datetime, notes: Optional[str],
    bill_number: Optional[str] = None,
    secondary_bill_number: Optional[str] = None,
) -> Order:
    order.delivered_at = delivered_at
    if notes:
        order.notes = notes
    _apply_bill_numbers(order, bill_number, secondary_bill_number)
    await db.flush()
    return await get_order_by_id(db, order.id)


async def soft_delete_order(db: AsyncSession, order: Order) -> None:
    # Return stock to inventory if this order still holds a deduction (e.g. a 'placed'
    # order). 'rejected'/'cancelled' orders already restored it, so the guard skips them.
    if order.stock_deducted:
        await _restore_all_stock(db, order)
        order.stock_deducted = False
    order.is_deleted = True
    await db.flush()


# ── Returns ────────────────────────────────────────────────────────────────────

async def process_return(
    db: AsyncSession,
    order: Order,
    return_input: CreateOrderReturnInput,
    processed_by: uuid.UUID,
) -> List[OrderReturn]:
    order_items_by_id = {item.id: item for item in order.items}
    created_returns = []

    for ri in return_input.items:
        order_item = order_items_by_id.get(ri.order_item_id)
        if not order_item:
            raise AppException(
                status_code=404,
                detail=f"OrderItem {ri.order_item_id} not found in order"
            )
        if ri.count <= 0:
            raise AppException(
                status_code=400, detail="Return count must be greater than 0",
                error_code="INVALID_COUNT",
            )

        # Bundle lines return in whole boxes only — every stock-restore path floors
        # pieces // set_qty, so a part-box return would silently lose the remainder.
        if order.order_type == OrderType.bundle and order_item.set_type_id:
            set_qty = await _set_qty(db, order_item.set_type_id)
            set_name = order_item.set_type.name if order_item.set_type else "this set"
            if set_qty > 0 and ri.count % set_qty != 0:
                raise AppException(
                    status_code=400,
                    detail=(f"Return count for {set_name} must be a whole number of boxes: a "
                            f"multiple of {set_qty} pieces (1 box = {set_qty} pieces). "
                            f"Got {ri.count}."),
                    error_code="NOT_WHOLE_BOX",
                )

        already_returned = (await db.execute(
            select(func.coalesce(func.sum(OrderReturn.count), 0)).where(
                OrderReturn.order_item_id == ri.order_item_id,
                OrderReturn.order_id == order.id,
            )
        )).scalar() or 0

        if already_returned + ri.count > order_item.count:
            raise AppException(
                status_code=400,
                detail=f"Total returned ({already_returned + ri.count}) exceeds "
                       f"original count ({order_item.count}) for item {ri.order_item_id}",
                error_code="RETURN_EXCEEDS_LINE",
            )

        await _restore_stock_by_return_type(db, order_item, ri.return_type, ri.count)

        order_return = OrderReturn(
            order_id=order.id,
            order_item_id=order_item.id,
            product_id=order_item.product_id,
            variant_id=order_item.variant_id,
            set_type_id=order_item.set_type_id,
            return_type=ri.return_type,
            count=ri.count,
            processed_by=processed_by,
            notes=ri.notes or return_input.notes,
        )
        db.add(order_return)
        created_returns.append(order_return)

    await db.flush()
    await _update_order_return_status(db, order)
    await db.flush()
    return created_returns


async def _restore_stock_by_return_type(
    db: AsyncSession,
    order_item: OrderItem,
    return_type: ReturnType,
    count: int,
) -> None:
    # `count` is in PIECES (OrderReturn.count mirrors OrderItem.count).
    if return_type == ReturnType.individual:
        if order_item.variant_id:
            # True individual item — count is pieces, restore directly.
            stock = await db.scalar(
                select(Stock).where(Stock.variant_id == order_item.variant_id)
            )
            if stock:
                stock.individual_count += count
        else:
            # Bundle item returned as loose pieces — convert pieces → sets first, then
            # restore sets × si.quantity pieces of each size to individual stock.
            set_qty = await _set_qty(db, order_item.set_type_id)
            sets = count // set_qty if set_qty else 0
            if sets:
                size_items = (await db.execute(
                    select(SetTypeItem).where(SetTypeItem.set_type_id == order_item.set_type_id)
                )).scalars().all()
                for si in size_items:
                    variant = await db.scalar(
                        select(ProductVariant).where(
                            ProductVariant.product_id == order_item.product_id,
                            ProductVariant.size == si.size,
                        )
                    )
                    if not variant:
                        continue
                    stock = await db.scalar(
                        select(Stock).where(Stock.variant_id == variant.id)
                    )
                    if stock:
                        stock.individual_count += sets * si.quantity

    elif return_type == ReturnType.bundle:
        # Restore whole sets back to bundle stock (pieces → sets handled inside).
        await _apply_bundle_stock(db, order_item, count, sign=+1)

    await db.flush()


async def _update_order_return_status(db: AsyncSession, order: Order) -> None:
    total_ordered = sum(item.count for item in order.items)
    total_returned = (await db.execute(
        select(func.coalesce(func.sum(OrderReturn.count), 0)).where(
            OrderReturn.order_id == order.id
        )
    )).scalar() or 0

    if total_returned <= 0:
        return
    elif total_returned >= total_ordered:
        order.status = OrderStatus.returned
        _stamp(order, OrderStatus.returned)
        order.stock_deducted = False
    else:
        order.status = OrderStatus.partially_returned


async def get_returns_for_order(
    db: AsyncSession, order_id: uuid.UUID
) -> List[OrderReturn]:
    result = await db.execute(
        select(OrderReturn)
        .where(OrderReturn.order_id == order_id)
        .options(
            selectinload(OrderReturn.product),
            selectinload(OrderReturn.variant),
            selectinload(OrderReturn.set_type),
            selectinload(OrderReturn.processor),
        )
        .order_by(OrderReturn.created_at.desc())
    )
    return result.scalars().all()


# ── Order hierarchy ────────────────────────────────────────────────────────────

async def get_order_hierarchy(db: AsyncSession, order_id: uuid.UUID) -> Optional[dict]:
    """
    Returns the full order tree rooted at the top-most ancestor of order_id.

    Walks up parent_order_id to find the root (cycle-safe), then BFS downward
    to collect every descendant. Builds a recursive tree with depth markers.

    Example for A → B → C chain queried with any of A/B/C id:
      {
        "rootOrderId": "<A.id>",
        "requestedOrderId": "<C.id>",
        "totalOrders": 3,
        "totalItems": 5,
        "totalAmount": 12500.00,
        "tree": {
            ...A serialized..., "depth": 0, "isRoot": true,
            "children": [
              { ...B..., "depth": 1, "children": [
                  { ...C..., "depth": 2, "children": [] }
              ]}
            ]
        }
      }
    """
    # 1. Verify starting order exists
    start = (await db.execute(
        select(Order.id).where(
            Order.id == order_id, Order.is_deleted == False  # noqa
        )
    )).scalar_one_or_none()
    if not start:
        return None

    # 2. Walk up to find root (cycle-safe)
    root_id = order_id
    current_id = order_id
    visited: set[uuid.UUID] = set()
    while True:
        if current_id in visited:
            break  # cycle guard — root_id holds last safe value
        visited.add(current_id)
        root_id = current_id
        parent_id = (await db.execute(
            select(Order.parent_order_id).where(Order.id == current_id)
        )).scalar_one_or_none()
        if not parent_id:
            break
        current_id = parent_id

    # 3. BFS downward from root to collect every order in the chain
    all_orders: dict[uuid.UUID, Order] = {}
    queue: List[uuid.UUID] = [root_id]
    while queue:
        oid = queue.pop(0)
        if oid in all_orders:
            continue
        order_obj = await get_order_by_id(db, oid)
        if not order_obj:
            continue
        all_orders[oid] = order_obj
        child_ids = (await db.execute(
            select(Order.id).where(
                Order.parent_order_id == oid,
                Order.is_deleted == False,  # noqa
            )
        )).scalars().all()
        queue.extend(child_ids)

    # 4. Build recursive tree
    def _build_node(oid: uuid.UUID, depth: int) -> dict:
        o = all_orders[oid]
        node = serialize_order_list(o)
        node["depth"] = depth
        node["isRoot"] = depth == 0
        node["children"] = [
            _build_node(child_id, depth + 1)
            for child_id, child_o in all_orders.items()
            if child_o.parent_order_id == oid
        ]
        return node

    tree = _build_node(root_id, 0)

    # 5. Aggregate totals across the whole chain
    total_items = sum(len(o.items) for o in all_orders.values())
    total_amount = sum(float(o.total_amount) for o in all_orders.values())
    total_subtotal = sum(float(o.subtotal) for o in all_orders.values())
    total_discount = sum(float(o.discount_amount) for o in all_orders.values())

    return {
        "rootOrderId": str(root_id),
        "requestedOrderId": str(order_id),
        "totalOrders": len(all_orders),
        "totalItems": total_items,
        "totalSubtotal": round(total_subtotal, 2),
        "totalDiscount": round(total_discount, 2),
        "totalAmount": round(total_amount, 2),
        "tree": tree,
    }


# ── Serialization ──────────────────────────────────────────────────────────────

def _ts(val) -> Optional[str]:
    return val.isoformat() if val else None


def serialize_order_item(item: OrderItem) -> dict:
    total_returned = sum(r.count for r in item.item_returns) if hasattr(item, "item_returns") and item.item_returns else 0
    # Box size (pieces per set) carried on the line itself, so the app never has to resolve it
    # from the separate set-types list. This still works when the set type was soft-deleted —
    # the line's set_type relation loads regardless of is_deleted. None for individual lines.
    set_qty = (
        int(item.set_type.total_pieces)
        if item.set_type and item.set_type.total_pieces else None
    )
    return {
        "id": str(item.id),
        "productId": str(item.product_id),
        "productName": item.product.name if item.product else None,
        "productMrp": float(item.product.mrp) if item.product else None,
        "productDpPrice": float(item.product.dp_price) if item.product else None,
        "variantId": str(item.variant_id) if item.variant_id else None,
        "variantSku": item.variant.sku if item.variant else None,
        "variantSize": item.variant.size if item.variant else None,
        "variantColor": item.variant.color if item.variant else None,
        "variantPattern": item.variant.pattern if item.variant else None,
        "variantThumbnailUrl": item.variant.thumbnail_url if item.variant else None,
        "setTypeId": str(item.set_type_id) if item.set_type_id else None,
        "setTypeName": item.set_type.name if item.set_type else None,
        # Pieces per box for this line (None for individual lines).
        "setQty": set_qty,
        # Whole boxes = count / setQty (None when box size is unknown).
        "boxCount": (item.count // set_qty) if set_qty else None,
        "count": item.count,
        "returnedCount": total_returned,
        "remainingCount": item.count - total_returned,
        "unitPrice": float(item.unit_price),
        "totalPrice": float(item.total_price),
    }


def serialize_order_return(r: OrderReturn) -> dict:
    processor = r.processor
    processor_name = None
    if processor:
        processor_name = (
            f"{processor.first_name} {processor.last_name}".strip()
            if processor.last_name else processor.first_name
        )
    return {
        "id": str(r.id),
        "orderId": str(r.order_id),
        "orderItemId": str(r.order_item_id),
        "productId": str(r.product_id),
        "productName": r.product.name if r.product else None,
        "variantId": str(r.variant_id) if r.variant_id else None,
        "variantSize": r.variant.size if r.variant else None,
        "variantColor": r.variant.color if r.variant else None,
        "variantPattern": r.variant.pattern if r.variant else None,
        "setTypeId": str(r.set_type_id) if r.set_type_id else None,
        "setTypeName": r.set_type.name if r.set_type else None,
        "returnType": r.return_type,
        "count": r.count,
        "processedBy": str(r.processed_by),
        "processedByName": processor_name,
        "notes": r.notes,
        "createdAt": r.created_at.isoformat(),
    }


def serialize_order_list(order: Order) -> dict:
    return {
        "id": str(order.id),
        "orderNumber": order.order_number,
        "billNumber": order.bill_number,
        "secondaryBillNumber": order.secondary_bill_number,
        "tenantId": str(order.tenant_id),
        "tenantName": order.tenant.name if order.tenant else None,
        "shopId": str(order.shop_id),
        "shopName": order.shop.name if order.shop else None,
        "shopPhone": order.shop.phone if order.shop else None,
        "createdBy": str(order.created_by),
        "createdByName": _user_full_name(order.creator),
        "assignedExecutive": str(order.assigned_executive) if order.assigned_executive else None,
        "assignedExecutiveName": _user_full_name(order.executive),
        "distributorId": str(order.distributor_id) if order.distributor_id else None,
        "distributorName": _distributor_name(order.distributor),
        "parentOrderId": str(order.parent_order_id) if order.parent_order_id else None,
        "orderType": order.order_type,
        "status": order.status,
        "priceType": order.price_type,
        "visitType": order.visit_type,
        "orderLat": float(order.order_lat) if order.order_lat is not None else None,
        "orderLng": float(order.order_lng) if order.order_lng is not None else None,
        "orderLocationAccuracy": float(order.order_location_accuracy) if order.order_location_accuracy is not None else None,
        "orderDistanceM": float(order.order_distance_m) if order.order_distance_m is not None else None,
        "orderTakenFrom": (
            f"https://www.google.com/maps?q={order.order_lat},{order.order_lng}"
            if order.order_lat is not None and order.order_lng is not None else None
        ),
        "discountPercent": float(order.discount_percent),
        "discountFlat": float(order.discount_flat),
        "subtotal": float(order.subtotal),
        "discountAmount": float(order.discount_amount),
        "totalAmount": float(order.total_amount),
        "notes": order.notes,
        "stockDeducted": order.stock_deducted,
        "itemCount": sum(i.count for i in order.items),
        "placedAt": _ts(order.placed_at),
        "createdAt": order.created_at.isoformat(),
        "updatedAt": order.updated_at.isoformat(),
    }


def serialize_order(order: Order) -> dict:
    return {
        "id": str(order.id),
        "orderNumber": order.order_number,
        "billNumber": order.bill_number,
        "secondaryBillNumber": order.secondary_bill_number,
        "tenantId": str(order.tenant_id),
        "tenantName": order.tenant.name if order.tenant else None,
        "shopId": str(order.shop_id),
        "shopName": order.shop.name if order.shop else None,
        "shopContactPerson": order.shop.contact_person if order.shop else None,
        "shopContactNumber": order.shop.contact_number if order.shop else None,
        "shopPhone": order.shop.phone if order.shop else None,
        "shopAddress": order.shop.address if order.shop else None,
        "createdBy": str(order.created_by),
        "createdByName": _user_full_name(order.creator),
        "assignedExecutive": str(order.assigned_executive) if order.assigned_executive else None,
        "assignedExecutiveName": _user_full_name(order.executive),
        "distributorId": str(order.distributor_id) if order.distributor_id else None,
        "distributorName": _distributor_name(order.distributor),
        "distributorPhone": order.distributor.phone if order.distributor else None,
        "parentOrderId": str(order.parent_order_id) if order.parent_order_id else None,
        "orderType": order.order_type,
        "status": order.status,
        "priceType": order.price_type,
        "visitType": order.visit_type,
        "orderLat": float(order.order_lat) if order.order_lat is not None else None,
        "orderLng": float(order.order_lng) if order.order_lng is not None else None,
        "orderLocationAccuracy": float(order.order_location_accuracy) if order.order_location_accuracy is not None else None,
        "orderDistanceM": float(order.order_distance_m) if order.order_distance_m is not None else None,
        "orderTakenFrom": (
            f"https://www.google.com/maps?q={order.order_lat},{order.order_lng}"
            if order.order_lat is not None and order.order_lng is not None else None
        ),
        "discountPercent": float(order.discount_percent),
        "discountFlat": float(order.discount_flat),
        "subtotal": float(order.subtotal),
        "discountAmount": float(order.discount_amount),
        "totalAmount": float(order.total_amount),
        "notes": order.notes,
        "stockDeducted": order.stock_deducted,
        "deliveryPartner": order.delivery_partner,
        "trackingNumber": order.tracking_number,
        "trackingLink": order.tracking_link,
        "deliveryNotes": order.delivery_notes,
        "statusTimestamps": {
            "placedAt": _ts(order.placed_at),
            "verifiedAt": _ts(order.verified_at),
            "assignedAt": _ts(order.assigned_at),
            "approvedAt": _ts(order.approved_at),
            "estimatedAt": _ts(order.estimated_at),
            "billedAt": _ts(order.billed_at),
            "packingAt": _ts(order.packing_at),
            "dispatchedAt": _ts(order.dispatched_at),
            "deliveredAt": _ts(order.delivered_at),
            "cancelledAt": _ts(order.cancelled_at),
            "rejectedAt": _ts(order.rejected_at),
            "returnedAt": _ts(order.returned_at),
        },
        "items": [serialize_order_item(i) for i in order.items],
        "childOrders": [
            {
                "id": str(co.id),
                "orderNumber": co.order_number,
                "billNumber": co.bill_number,
                "secondaryBillNumber": co.secondary_bill_number,
                "status": co.status,
                "orderType": co.order_type,
                "priceType": co.price_type,
                "subtotal": float(co.subtotal),
                "discountPercent": float(co.discount_percent),
                "discountFlat": float(co.discount_flat),
                "discountAmount": float(co.discount_amount),
                "totalAmount": float(co.total_amount),
                "notes": co.notes,
                "stockDeducted": co.stock_deducted,
                "isChild": co.parent_order_id is not None,
                "itemCount": sum(i.count for i in co.items),
                "items": [serialize_order_item(i) for i in co.items],
                "placedAt": _ts(co.placed_at),
                "createdAt": co.created_at.isoformat(),
                "updatedAt": co.updated_at.isoformat(),
            }
            for co in order.child_orders
        ],
        "orderReturns": [serialize_order_return(r) for r in order.order_returns],
        "createdAt": order.created_at.isoformat(),
        "updatedAt": order.updated_at.isoformat(),
    }