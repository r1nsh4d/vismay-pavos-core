"""Verify the per-status COUNT and VALUE breakdown on the Executive Performance API.

For a date range it takes what `get_executive_performance` returns (the same figures the
dashboard shows) and independently re-queries the Order table per status, then checks:

  1. every status count  matches the raw DB count
  2. every status value  matches the raw DB value
  3. Σ(status counts)  == the row's `orders`       (totals reconcile)
  4. Σ(status values)  == the row's `orderValue`

Read-only. Nothing is written.

Example (inside the app container):
    docker exec vismay_app python scripts/check_exec_status.py --date-from 2026-12-01 --date-to 2026-12-17
    docker exec vismay_app python scripts/check_exec_status.py --date 2026-12-17
"""
import argparse
import asyncio
import os
import sys
from datetime import date, datetime, time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import select, func

from app.database import AsyncSessionLocal
from app.models.order import Order, OrderStatus
from app.services import dashboard as dash_svc

CENTS = 0.01  # money comparison tolerance (rounding)


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="single day YYYY-MM-DD (shorthand for from==to)")
    ap.add_argument("--date-from", help="range start YYYY-MM-DD")
    ap.add_argument("--date-to", help="range end YYYY-MM-DD")
    ap.add_argument("--tenant", help="tenant id (optional)")
    args = ap.parse_args()

    if args.date:
        d_from = d_to = date.fromisoformat(args.date)
    else:
        if not (args.date_from and args.date_to):
            ap.error("give --date, or both --date-from and --date-to")
        d_from = date.fromisoformat(args.date_from)
        d_to = date.fromisoformat(args.date_to)
    tenant_id = args.tenant or None

    async with AsyncSessionLocal() as db:
        rows = await dash_svc.get_executive_performance(db, d_from, d_to, tenant_id)
        print(f"Range {d_from} .. {d_to}  |  {len(rows)} executive(s)\n")

        all_ok = True
        for r in rows:
            uid = r["userId"]

            # Independent raw per-status count + value, SAME filters the service uses:
            # parent orders only, not deleted, assigned to this exec, created in range.
            filters = [
                Order.is_deleted == False,                 # noqa: E712
                Order.assigned_executive == uid,
                Order.parent_order_id == None,             # noqa: E711
                Order.created_at >= datetime.combine(d_from, time.min),
                Order.created_at <= datetime.combine(d_to, time.max),
            ]
            if tenant_id:
                filters.append(Order.tenant_id == tenant_id)

            raw = {s.value: (0, 0.0) for s in OrderStatus}
            for stt, cnt, val in (await db.execute(
                select(Order.status, func.count(Order.id),
                       func.coalesce(func.sum(Order.total_amount), 0))
                .where(*filters).group_by(Order.status)
            )).all():
                key = stt.value if hasattr(stt, "value") else str(stt)
                raw[key] = (int(cnt), round(float(val), 2))

            problems = []
            for s in OrderStatus:
                api = r["byStatus"][s.value]
                rc, rv = raw[s.value]
                if api["count"] != rc:
                    problems.append(f"{s.value}: count api={api['count']} raw={rc}")
                if abs(api["value"] - rv) > CENTS:
                    problems.append(f"{s.value}: value api={api['value']} raw={rv}")

            sum_c = sum(v[0] for v in raw.values())
            sum_v = round(sum(v[1] for v in raw.values()), 2)
            if sum_c != r["orders"]:
                problems.append(f"Σcount={sum_c} != orders={r['orders']}")
            if abs(sum_v - r["orderValue"]) > CENTS:
                problems.append(f"Σvalue={sum_v} != orderValue={r['orderValue']}")

            status = "OK  " if not problems else "FAIL"
            if problems:
                all_ok = False
            print(f"[{status}] {r['name']:<22} orders={r['orders']:>3}  "
                  f"value={r['orderValue']:>12,.2f}")
            # show the non-zero statuses so you can eyeball them
            nz = [f"{s.value}={raw[s.value][0]}/{raw[s.value][1]:,.2f}"
                  for s in OrderStatus if raw[s.value][0]]
            if nz:
                print("        " + "  ".join(nz))
            for p in problems:
                print("        ! " + p)

        print("\n" + ("ALL CHECKS PASSED — the status counts/values are true." if all_ok
                       else "MISMATCHES FOUND — see the ! lines above."))
        print("Nothing was written.")


if __name__ == "__main__":
    asyncio.run(main())
