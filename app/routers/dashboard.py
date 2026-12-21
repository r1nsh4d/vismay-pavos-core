import uuid
from datetime import date, datetime, timezone
from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import require_roles, get_current_user
from app.schemas.common import CommonResponse, ResponseModel
from app.models.order import OrderStatus
from app.models.user import User
from app.services import dashboard as dash_svc
from app.services.report_export import generate_excel
from app.routers.reports import excel_response, _now_str

# Admin dashboard — read-only. Restricted to management roles.
router = APIRouter(
    prefix="/dashboard", tags=["Dashboard"],
    dependencies=[Depends(require_roles("super_admin", "admin", "scm_user"))],
)

# Self-service dashboard — any authenticated user, scoped to their OWN data only.
# Used by the mobile app so an executive can see their own earnings vs targets.
me_router = APIRouter(prefix="/dashboard/me", tags=["Dashboard — Self"])


def _default_range(date_from: date | None, date_to: date | None) -> tuple[date, date]:
    """Default an unset date range to today, so the dashboard shows current-day data."""
    today = datetime.now(timezone.utc).date()
    return (date_from or today, date_to or today)


def _executive_excel_rows(rows: list[dict]) -> list[dict]:
    """Flatten executive KPI/performance rows for Excel — one row per executive, with a
    COUNT (#) and VALUE (₹) column for every order status, plus targets and attendance."""
    flat = []
    for r in rows:
        d = {
            "Executive": r["name"], "Phone": r["phone"], "Districts": r["districts"],
            "Orders": r["orders"], "Order Value": r["orderValue"], "Pieces": r["pieces"],
            "Delivery Rate %": r["deliveryRate"],
            "Count Target": r["orderCountTarget"], "Count Achv %": r["countAchievement"],
            "Value Target": r["orderValueTarget"], "Value Achv %": r["valueAchievement"],
            "Pieces Target": r["orderPiecesTarget"], "Pieces Achv %": r["piecesAchievement"],
            "Days Worked": r["daysWorked"], "Distance (km)": r["distanceKm"],
            "Work Hours": r["workHours"], "Shops Visited": r["shopsVisited"],
        }
        # One pair of columns per status: "<Status> #" (count) and "<Status> ₹" (value).
        for stt in OrderStatus:
            s = r["byStatus"][stt.value]
            label = stt.value.replace("_", " ").title()
            d[f"{label} #"] = s["count"]
            d[f"{label} ₹"] = s["value"]
        flat.append(d)
    return flat


@me_router.get("/earnings", response_model=CommonResponse)
async def my_earnings(
    date_from: date | None = None,
    date_to: date | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """The logged-in user's OWN earnings — tenant → category → product vs their targets.

    Mobile app endpoint for an executive to see their own performance. Scoped to the
    caller's user id, so no role gate is needed; it can only ever return the caller's
    own data. Defaults to today when no dates are given.
    """
    date_from, date_to = _default_range(date_from, date_to)
    data = await dash_svc.get_executive_earnings(db, current_user.id, date_from, date_to)
    return ResponseModel(data=data, message="My earnings fetched")


@router.get("/orders/summary", response_model=CommonResponse)
async def order_summary(
    date_from: date | None = None,
    date_to: date | None = None,
    status: OrderStatus | None = None,
    tenant_id: uuid.UUID | None = None,
    lineage: str = Query("both", pattern="^(parent|child|both)$",
                         description="Pie-chart hierarchy filter: parent | child | both"),
    db: AsyncSession = Depends(get_db),
):
    """Per-day order counts / value / pieces with status + date filters.

    Defaults to **today** when no dates are given. Single day: date_from == date_to; any range works.
    `byStatus` always lists every status (zero-filled), so billed / on_hold are always present.
    `lineage` filters the pie chart to parent-only, child-only, or both.
    """
    date_from, date_to = _default_range(date_from, date_to)
    data = await dash_svc.get_order_dashboard(
        db, date_from=date_from, date_to=date_to, status=status,
        tenant_id=tenant_id, lineage=lineage,
    )
    return ResponseModel(data=data, message="Order dashboard fetched")


@router.get("/map/shops", response_model=CommonResponse)
async def map_shops(
    district_id: uuid.UUID | None = None,
    is_active: bool | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Shops with coordinates for the map. Frontend renders the markers."""
    data = await dash_svc.get_map_shops(db, district_id=district_id, is_active=is_active)
    return ResponseModel(data=data, message="Shop map data fetched")


@router.get("/executives/status", response_model=CommonResponse)
async def executive_status(
    user_id: uuid.UUID | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Live status + latest location of executives today (for map markers + status list).

    Pass user_id to get a single executive; omit for all.
    """
    data = await dash_svc.get_executive_status_list(db, user_id=user_id)
    return ResponseModel(data=data, message="Executive status fetched")


@router.get("/attendance/summary", response_model=CommonResponse)
async def attendance_summary(
    db: AsyncSession = Depends(get_db),
):
    """Today's attendance roll-up: how many executives are logged in + the clickable agent list.

    `data.counts` for the header (activeNow / checkedOut / notCheckedIn …); `data.executives[]`
    is the list — click one and fetch GET /attendance/activity/{userId} for that agent's activity.
    """
    data = await dash_svc.get_attendance_overview(db)
    return ResponseModel(data=data, message="Attendance summary fetched")


# ── BI / Analytics tab (read-only; date range defaults to today) ─────────────────

@router.get("/top-products", response_model=CommonResponse)
async def top_products(
    date_from: date | None = None,
    date_to: date | None = None,
    tenant_id: uuid.UUID | None = None,
    limit: int = 10,
    db: AsyncSession = Depends(get_db),
):
    """Top products by order value (with pieces) for the range."""
    date_from, date_to = _default_range(date_from, date_to)
    data = await dash_svc.get_top_products(db, date_from, date_to, tenant_id, limit)
    return ResponseModel(data=data, message="Top products fetched")


@router.get("/executive-performance", response_model=CommonResponse)
async def executive_performance(
    date_from: date | None = None,
    date_to: date | None = None,
    tenant_id: uuid.UUID | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Per-executive orders / value / delivered / pieces for the range."""
    date_from, date_to = _default_range(date_from, date_to)
    data = await dash_svc.get_executive_performance(db, date_from, date_to, tenant_id)
    return ResponseModel(data=data, message="Executive performance fetched")


@router.get("/executive-performance/excel")
async def executive_performance_excel(
    date_from: date | None = None,
    date_to: date | None = None,
    tenant_id: uuid.UUID | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Executive performance table as Excel — every executive, every value."""
    date_from, date_to = _default_range(date_from, date_to)
    rows = await dash_svc.get_executive_performance(db, date_from, date_to, tenant_id)
    flat = _executive_excel_rows(rows)
    return excel_response(generate_excel(flat, "Executive Performance"),
                          f"executive_performance_{_now_str()}")


@router.get("/breakdown", response_model=CommonResponse)
async def breakdown(
    by: str = Query(..., description="Group by: district | shop | tenant | category"),
    date_from: date | None = None,
    date_to: date | None = None,
    tenant_id: uuid.UUID | None = None,
    limit: int = 50,
    db: AsyncSession = Depends(get_db),
):
    """Sales grouped by district / shop / tenant / category for the range."""
    date_from, date_to = _default_range(date_from, date_to)
    data = await dash_svc.get_breakdown(db, by, date_from, date_to, tenant_id, limit)
    return ResponseModel(data=data, message=f"Breakdown by {by} fetched")


@router.get("/trend", response_model=CommonResponse)
async def trend(
    group: str = Query("day", description="Bucket by: day | week | month"),
    date_from: date | None = None,
    date_to: date | None = None,
    tenant_id: uuid.UUID | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Order count + value over time, bucketed by day/week/month."""
    date_from, date_to = _default_range(date_from, date_to)
    data = await dash_svc.get_trend(db, group, date_from, date_to, tenant_id)
    return ResponseModel(data=data, message="Trend fetched")


@router.get("/compare", response_model=CommonResponse)
async def compare(
    date_from: date | None = None,
    date_to: date | None = None,
    tenant_id: uuid.UUID | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Current range vs the preceding range of equal length, with % change."""
    date_from, date_to = _default_range(date_from, date_to)
    data = await dash_svc.get_period_comparison(db, date_from, date_to, tenant_id)
    return ResponseModel(data=data, message="Period comparison fetched")


# ── KPI monitoring tab (entity-level metrics; date range defaults to today) ──────

@router.get("/kpi/overview", response_model=CommonResponse)
async def kpi_overview(
    date_from: date | None = None,
    date_to: date | None = None,
    tenant_id: uuid.UUID | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Headline counts for every entity + order/attendance metrics — the KPI tab's top cards."""
    date_from, date_to = _default_range(date_from, date_to)
    data = await dash_svc.get_kpi_overview(db, date_from, date_to, tenant_id)
    return ResponseModel(data=data, message="KPI overview fetched")


@router.get("/kpi/executives", response_model=CommonResponse)
async def kpi_executives(
    date_from: date | None = None,
    date_to: date | None = None,
    tenant_id: uuid.UUID | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Per-executive KPIs — orders, value, delivery, plus attendance (days, distance, shops)."""
    date_from, date_to = _default_range(date_from, date_to)
    data = await dash_svc.get_executive_kpis(db, date_from, date_to, tenant_id)
    return ResponseModel(data=data, message="Executive KPIs fetched")


@router.get("/kpi/distributors", response_model=CommonResponse)
async def kpi_distributors(
    date_from: date | None = None,
    date_to: date | None = None,
    tenant_id: uuid.UUID | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Per-distributor KPIs — orders handled, delivered, value, pieces for the range."""
    date_from, date_to = _default_range(date_from, date_to)
    data = await dash_svc.get_distributor_kpis(db, date_from, date_to, tenant_id)
    return ResponseModel(data=data, message="Distributor KPIs fetched")


@router.get("/kpi/shops", response_model=CommonResponse)
async def kpi_shops(
    date_from: date | None = None,
    date_to: date | None = None,
    district_id: uuid.UUID | None = None,
    tenant_id: uuid.UUID | None = None,
    limit: int = 100,
    db: AsyncSession = Depends(get_db),
):
    """Per-shop KPIs — orders, value, pieces and last order date for the range."""
    date_from, date_to = _default_range(date_from, date_to)
    data = await dash_svc.get_shop_kpis(db, date_from, date_to, district_id, tenant_id, limit)
    return ResponseModel(data=data, message="Shop KPIs fetched")


@router.get("/executives/{user_id}/earnings", response_model=CommonResponse)
async def executive_earnings(
    user_id: uuid.UUID,
    date_from: date | None = None,
    date_to: date | None = None,
    db: AsyncSession = Depends(get_db),
):
    """One executive's earnings broken down by tenant → category → product, each measured
    against that executive's tenant and category targets. Defaults to today when no dates.

    Shape: `{ totals, byTenant: [{ tenant, orders, value, pieces, orderValueTarget,
    valueAchievement, …, byCategory: [{ category, pieces, value, targetPieces,
    targetValue, …, byProduct: [{ product, pieces, value }] }] }] }`.
    """
    date_from, date_to = _default_range(date_from, date_to)
    data = await dash_svc.get_executive_earnings(db, user_id, date_from, date_to)
    return ResponseModel(data=data, message="Executive earnings fetched")


@router.get("/executives/{user_id}/route", response_model=CommonResponse)
async def executive_route(
    user_id: uuid.UUID,
    date: date | None = None,
    db: AsyncSession = Depends(get_db),
):
    """An executive's travelled route for a day — map-ready polyline + shop/check-in markers.

    Defaults to today. Draw `route` as a polyline; place markers from `checkin`, `checkout`
    and `shopVisits`.
    """
    day = date or datetime.now(timezone.utc).date()
    data = await dash_svc.get_executive_route(db, user_id, day)
    return ResponseModel(data=data, message="Executive route fetched")


# ── KPI table Excel exports (the same rows as the JSON KPI endpoints, flattened) ──

@router.get("/kpi/executives/excel")
async def kpi_executives_excel(
    date_from: date | None = None,
    date_to: date | None = None,
    tenant_id: uuid.UUID | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Executive KPI table as Excel (per-category detail is omitted from the flat sheet)."""
    date_from, date_to = _default_range(date_from, date_to)
    rows = await dash_svc.get_executive_kpis(db, date_from, date_to, tenant_id)
    flat = _executive_excel_rows(rows)
    return excel_response(generate_excel(flat, "Executive KPIs"), f"executive_kpis_{_now_str()}")


@router.get("/kpi/distributors/excel")
async def kpi_distributors_excel(
    date_from: date | None = None,
    date_to: date | None = None,
    tenant_id: uuid.UUID | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Distributor KPI table as Excel."""
    date_from, date_to = _default_range(date_from, date_to)
    rows = await dash_svc.get_distributor_kpis(db, date_from, date_to, tenant_id)
    flat = [{
        "Distributor": r["name"], "Phone": r["phone"],
        "Orders Handled": r["ordersHandled"], "Value": r["value"], "Pieces": r["pieces"],
        "Delivered": r["delivered"], "Delivery Rate %": r["deliveryRate"],
    } for r in rows]
    return excel_response(generate_excel(flat, "Distributor KPIs"), f"distributor_kpis_{_now_str()}")


@router.get("/kpi/shops/excel")
async def kpi_shops_excel(
    date_from: date | None = None,
    date_to: date | None = None,
    district_id: uuid.UUID | None = None,
    tenant_id: uuid.UUID | None = None,
    limit: int = 1000,
    db: AsyncSession = Depends(get_db),
):
    """Shop KPI table as Excel."""
    date_from, date_to = _default_range(date_from, date_to)
    rows = await dash_svc.get_shop_kpis(db, date_from, date_to, district_id, tenant_id, limit)
    flat = [{
        "Shop": r["name"], "District": r["district"], "Taluk": r["taluk"],
        "Status": "Active" if r["isActive"] else "Inactive",
        "EBO": "Yes" if r["isEbo"] else "No",
        "Orders": r["orders"], "Value": r["value"], "Pieces": r["pieces"],
        "Last Order": (r["lastOrderDate"][:10] if r["lastOrderDate"] else ""),
    } for r in rows]
    return excel_response(generate_excel(flat, "Shop KPIs"), f"shop_kpis_{_now_str()}")


# ── BI analysis tab — Excel downloads (breakdown / trend / compare / top products) ──

@router.get("/breakdown/excel")
async def breakdown_excel(
    by: str = Query(..., description="Group by: district | shop | tenant | category"),
    date_from: date | None = None,
    date_to: date | None = None,
    tenant_id: uuid.UUID | None = None,
    limit: int = 1000,
    db: AsyncSession = Depends(get_db),
):
    """BI breakdown (sales by district/shop/tenant/category) as Excel."""
    date_from, date_to = _default_range(date_from, date_to)
    rows = await dash_svc.get_breakdown(db, by, date_from, date_to, tenant_id, limit)
    flat = [{
        by.title(): r["label"], "Orders": r["orders"],
        "Value": r["value"], "Pieces": r["pieces"],
    } for r in rows]
    return excel_response(generate_excel(flat, f"Breakdown by {by}"), f"breakdown_{by}_{_now_str()}")


@router.get("/trend/excel")
async def trend_excel(
    group: str = Query("day", description="Bucket by: day | week | month"),
    date_from: date | None = None,
    date_to: date | None = None,
    tenant_id: uuid.UUID | None = None,
    db: AsyncSession = Depends(get_db),
):
    """BI trend (orders + value over time) as Excel."""
    date_from, date_to = _default_range(date_from, date_to)
    rows = await dash_svc.get_trend(db, group, date_from, date_to, tenant_id)
    flat = [{"Period": r["period"], "Orders": r["orders"], "Value": r["value"]} for r in rows]
    return excel_response(generate_excel(flat, f"Trend by {group}"), f"trend_{group}_{_now_str()}")


@router.get("/compare/excel")
async def compare_excel(
    date_from: date | None = None,
    date_to: date | None = None,
    tenant_id: uuid.UUID | None = None,
    db: AsyncSession = Depends(get_db),
):
    """BI period comparison (current vs preceding range, with % change) as Excel."""
    date_from, date_to = _default_range(date_from, date_to)
    data = await dash_svc.get_period_comparison(db, date_from, date_to, tenant_id)
    cur, prev, chg = data["current"], data["previous"], data["change"]
    flat = [
        {"Range": "Current", "From": cur["dateFrom"], "To": cur["dateTo"],
         "Orders": cur["orders"], "Value": cur["value"], "Pieces": cur["pieces"]},
        {"Range": "Previous", "From": prev["dateFrom"], "To": prev["dateTo"],
         "Orders": prev["orders"], "Value": prev["value"], "Pieces": prev["pieces"]},
        {"Range": "Change %", "From": "", "To": "",
         "Orders": chg["ordersPct"], "Value": chg["valuePct"], "Pieces": chg["piecesPct"]},
    ]
    return excel_response(generate_excel(flat, "Period Comparison"), f"compare_{_now_str()}")


@router.get("/top-products/excel")
async def top_products_excel(
    date_from: date | None = None,
    date_to: date | None = None,
    tenant_id: uuid.UUID | None = None,
    limit: int = 100,
    db: AsyncSession = Depends(get_db),
):
    """BI top products (by order value, with pieces) as Excel."""
    date_from, date_to = _default_range(date_from, date_to)
    rows = await dash_svc.get_top_products(db, date_from, date_to, tenant_id, limit)
    flat = [{
        "Product": r["productName"], "Category": r["category"],
        "Pieces": r["pieces"], "Value": r["value"],
    } for r in rows]
    return excel_response(generate_excel(flat, "Top Products"), f"top_products_{_now_str()}")
