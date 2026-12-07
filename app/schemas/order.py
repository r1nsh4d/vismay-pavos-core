import uuid
from typing import Optional, List, Literal
from datetime import datetime
from app.models.order import OrderType, OrderStatus, ReturnType, PriceType, VisitType
from app.schemas.base import CamelModel


# ── Create ─────────────────────────────────────────────────────────────────────

class BundleOrderItemCreate(CamelModel):
    product_id: uuid.UUID
    set_type_id: uuid.UUID
    count: int


class IndividualOrderItemCreate(CamelModel):
    product_id: uuid.UUID
    variant_id: uuid.UUID
    count: int


class BundleOrderCreate(CamelModel):
    tenant_id: uuid.UUID
    shop_id: uuid.UUID
    distributor_id: Optional[uuid.UUID] = None
    assigned_executive: Optional[uuid.UUID] = None
    notes: Optional[str] = None
    price_type: PriceType = PriceType.mrp
    # Where the order was taken — the app sends the executive's GPS; the backend derives
    # visit_type (on_site/off_site) from the distance to the shop. visit_type is an
    # optional fallback for when no GPS is available.
    order_lat: Optional[float] = None
    order_lng: Optional[float] = None
    order_accuracy: Optional[float] = None
    visit_type: Optional[VisitType] = None
    items: List[BundleOrderItemCreate]


class IndividualOrderCreate(CamelModel):
    tenant_id: uuid.UUID
    shop_id: uuid.UUID
    distributor_id: Optional[uuid.UUID] = None
    assigned_executive: Optional[uuid.UUID] = None
    notes: Optional[str] = None
    price_type: PriceType = PriceType.mrp
    order_lat: Optional[float] = None
    order_lng: Optional[float] = None
    order_accuracy: Optional[float] = None
    visit_type: Optional[VisitType] = None
    items: List[IndividualOrderItemCreate]


# ── Quote (cart total preview; creates nothing, touches no stock) ────────────────

class QuoteItemInput(CamelModel):
    """One cart line.

    - Bundle line: send `setTypeId`; `count` is the number of BOXES (sets).
    - Individual line: send `variantId` (optional); `count` is the number of PIECES.
    """
    product_id: uuid.UUID
    set_type_id: Optional[uuid.UUID] = None
    variant_id: Optional[uuid.UUID] = None
    count: int


class OrderQuoteRequest(CamelModel):
    """Ask the backend for the authoritative total of a cart. Same math as order
    creation, so what the app shows always matches what the order will actually cost."""
    price_type: PriceType = PriceType.mrp
    discount_percent: float = 0
    discount_flat: float = 0
    items: List[QuoteItemInput]


class QuoteLineResponse(CamelModel):
    product_id: uuid.UUID
    product_name: Optional[str] = None
    set_type_id: Optional[uuid.UUID] = None
    set_type_name: Optional[str] = None
    set_qty: Optional[int] = None     # pieces per box (bundle lines only)
    box_count: Optional[int] = None   # number of boxes (bundle lines only)
    variant_id: Optional[uuid.UUID] = None
    count: int                        # exactly what the app sent (boxes or pieces)
    pieces: int                       # total pieces this line represents
    unit_price: float                 # PER PIECE
    line_total: float


class OrderQuoteResponse(CamelModel):
    price_type: PriceType
    item_count: int
    subtotal: float
    discount_percent: float
    discount_flat: float
    discount_amount: float
    total_amount: float
    lines: List[QuoteLineResponse]


# ── Updates ────────────────────────────────────────────────────────────────────

class OrderNoteUpdate(CamelModel):
    notes: Optional[str] = None


class OrderNoteBillUpdate(CamelModel):
    """Note update for post-billing transitions that may also set/update the bill number."""
    notes: Optional[str] = None
    bill_number: Optional[str] = None
    secondary_bill_number: Optional[str] = None


class OrderBillUpdate(CamelModel):
    bill_number: Optional[str] = None
    secondary_bill_number: Optional[str] = None
    notes: Optional[str] = None


class OrderAssignDistributorInput(CamelModel):
    distributor_id: uuid.UUID
    notes: Optional[str] = None


class OrderDiscountUpdate(CamelModel):
    discount_percent: Optional[float] = None
    discount_flat: Optional[float] = None
    notes: Optional[str] = None
    bill_number: Optional[str] = None
    secondary_bill_number: Optional[str] = None


class OrderDispatchInput(CamelModel):
    delivery_partner: str
    tracking_number: Optional[str] = None
    tracking_link: Optional[str] = None
    delivery_notes: Optional[str] = None
    dispatched_box_count: int = None
    notes: Optional[str] = None
    bill_number: Optional[str] = None
    secondary_bill_number: Optional[str] = None


class UpdateDeliveredAtInput(CamelModel):
    delivered_at: datetime
    notes: Optional[str] = None
    bill_number: Optional[str] = None
    secondary_bill_number: Optional[str] = None


class UpdateOrderItemInput(CamelModel):
    count: int


class OrderPriceTypeUpdate(CamelModel):
    """Change an order's pricing basis (MRP ↔ DP). Re-prices every line and recomputes totals."""
    price_type: PriceType
    notes: Optional[str] = None


class BulkOrderItemChange(CamelModel):
    """One line's new count in a bulk item-quantity update."""
    order_item_id: uuid.UUID
    count: int


class OrderEditItem(CamelModel):
    """One line in a full order edit (see OrderFullEdit).

    - Edit an existing line: send `orderItemId` and the new `count`.
    - Remove an existing line: send `orderItemId` with `count = 0` (stock is restored).
    - Add a new line: omit `orderItemId` and send `productId` plus `setTypeId` (bundle order)
      or `variantId` (individual order).

    `count` units match order creation — bundle: number of BOXES (sets); individual: pieces.
    A new line must match the order's own type (you can't add an individual line to a bundle
    order or vice-versa).
    """
    order_item_id: Optional[uuid.UUID] = None
    product_id: Optional[uuid.UUID] = None
    variant_id: Optional[uuid.UUID] = None
    set_type_id: Optional[uuid.UUID] = None
    count: int


class OrderFullEdit(CamelModel):
    """Full pre-verified order edit (super_admin only, order status must be `placed`).

    Every field is optional; anything omitted is left unchanged. `items` is a PARTIAL list —
    only the lines you send are touched, lines you don't mention stay as they are. Changing
    counts / adding / removing lines moves warehouse stock accordingly; totals are recomputed.
    """
    price_type: Optional[PriceType] = None
    discount_percent: Optional[float] = None
    discount_flat: Optional[float] = None
    notes: Optional[str] = None
    items: Optional[List[OrderEditItem]] = None


# ── Split ──────────────────────────────────────────────────────────────────────

class SplitItemInput(CamelModel):
    order_item_id: uuid.UUID
    count: int


class SplitOrderInput(CamelModel):
    create_as: Literal["child", "new"]
    items: List[SplitItemInput]
    notes: Optional[str] = None


# ── Return ─────────────────────────────────────────────────────────────────────

class ReturnItemInput(CamelModel):
    order_item_id: uuid.UUID
    return_type: ReturnType
    count: int
    notes: Optional[str] = None


class CreateOrderReturnInput(CamelModel):
    items: List[ReturnItemInput]
    notes: Optional[str] = None


# ── Responses ──────────────────────────────────────────────────────────────────

class OrderItemResponse(CamelModel):
    id: uuid.UUID
    product_id: uuid.UUID
    product_name: Optional[str] = None
    product_mrp: Optional[float] = None
    product_dp_price: Optional[float] = None
    variant_id: Optional[uuid.UUID] = None
    variant_sku: Optional[str] = None
    variant_size: Optional[str] = None
    variant_color: Optional[str] = None
    variant_pattern: Optional[str] = None
    variant_thumbnail_url: Optional[str] = None
    set_type_id: Optional[uuid.UUID] = None
    set_type_name: Optional[str] = None
    set_qty: Optional[int] = None   # pieces per box (bundle lines only)
    box_count: Optional[int] = None  # whole boxes = count / setQty
    count: int
    returned_count: int = 0
    remaining_count: int = 0
    unit_price: float
    total_price: float


class OrderReturnResponse(CamelModel):
    id: uuid.UUID
    order_id: uuid.UUID
    order_item_id: uuid.UUID
    product_id: uuid.UUID
    product_name: Optional[str] = None
    variant_id: Optional[uuid.UUID] = None
    variant_size: Optional[str] = None
    variant_color: Optional[str] = None
    set_type_id: Optional[uuid.UUID] = None
    set_type_name: Optional[str] = None
    return_type: ReturnType
    count: int
    processed_by: uuid.UUID
    processed_by_name: Optional[str] = None
    notes: Optional[str] = None
    created_at: datetime


class ChildOrderSummary(CamelModel):
    id: uuid.UUID
    order_number: str
    status: OrderStatus
    order_type: OrderType
    price_type: PriceType
    subtotal: float
    discount_percent: float
    discount_flat: float
    discount_amount: float
    total_amount: float
    notes: Optional[str] = None
    stock_deducted: bool
    is_child: bool
    item_count: int = 0
    items: List[OrderItemResponse] = []
    created_at: datetime
    updated_at: datetime


class StatusTimestamps(CamelModel):
    placed_at: Optional[datetime] = None
    verified_at: Optional[datetime] = None
    assigned_at: Optional[datetime] = None
    approved_at: Optional[datetime] = None
    estimated_at: Optional[datetime] = None
    billed_at: Optional[datetime] = None
    packing_at: Optional[datetime] = None
    dispatched_at: Optional[datetime] = None
    delivered_at: Optional[datetime] = None
    cancelled_at: Optional[datetime] = None
    rejected_at: Optional[datetime] = None
    returned_at: Optional[datetime] = None


class OrderListResponse(CamelModel):
    id: uuid.UUID
    order_number: str
    tenant_id: uuid.UUID
    tenant_name: Optional[str] = None
    shop_id: uuid.UUID
    shop_name: Optional[str] = None
    shop_phone: Optional[str] = None
    created_by: uuid.UUID
    created_by_name: Optional[str] = None
    assigned_executive: Optional[uuid.UUID] = None
    assigned_executive_name: Optional[str] = None
    distributor_id: Optional[uuid.UUID] = None
    distributor_name: Optional[str] = None
    parent_order_id: Optional[uuid.UUID] = None
    order_type: OrderType
    status: OrderStatus
    price_type: PriceType
    discount_percent: float
    discount_flat: float
    subtotal: float
    discount_amount: float
    total_amount: float
    notes: Optional[str] = None
    stock_deducted: bool
    item_count: int = 0
    placed_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime


class OrderResponse(CamelModel):
    id: uuid.UUID
    order_number: str
    tenant_id: uuid.UUID
    tenant_name: Optional[str] = None
    shop_id: uuid.UUID
    shop_name: Optional[str] = None
    shop_contact_person: Optional[str] = None
    shop_contact_number: Optional[str] = None
    shop_phone: Optional[str] = None
    shop_address: Optional[dict] = None
    created_by: uuid.UUID
    created_by_name: Optional[str] = None
    assigned_executive: Optional[uuid.UUID] = None
    assigned_executive_name: Optional[str] = None
    distributor_id: Optional[uuid.UUID] = None
    distributor_name: Optional[str] = None
    distributor_phone: Optional[str] = None
    parent_order_id: Optional[uuid.UUID] = None
    order_type: OrderType
    status: OrderStatus
    price_type: PriceType
    discount_percent: float
    discount_flat: float
    subtotal: float
    discount_amount: float
    total_amount: float
    notes: Optional[str] = None
    stock_deducted: bool
    delivery_partner: Optional[str] = None
    tracking_number: Optional[str] = None
    tracking_link: Optional[str] = None
    delivery_notes: Optional[str] = None
    status_timestamps: Optional[StatusTimestamps] = None
    items: List[OrderItemResponse] = []
    child_orders: List[ChildOrderSummary] = []
    order_returns: List[OrderReturnResponse] = []
    created_at: datetime
    updated_at: datetime