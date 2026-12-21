"""Recompute `total_distance_km` for completed (checked-out) work logs.

By default it uses the cleaned FORMULA. Pass --osrm to use the authoritative road-snapped
figure (OSRM when available and plausible, else the formula) — the same logic as checkout.

Only checked-out days are touched; open days are left blank on purpose.

ALWAYS dry-run first. Nothing is written unless you pass --apply.

Examples (run inside the app container):

    # preview the OSRM recompute for one day, write nothing:
    docker exec vismay_app python scripts/backfill_distance.py --osrm --date 2026-12-07

    # preview a single work log:
    docker exec vismay_app python scripts/backfill_distance.py --osrm --work-log a88ab518

    # actually write the OSRM recompute for everything:
    docker exec vismay_app python scripts/backfill_distance.py --osrm --apply
"""
import argparse
import asyncio
import os
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import select, String, cast

from app.config import settings
from app.database import AsyncSessionLocal
from app.models.attendance import WorkLog
from app.services.attendance import _calculate_total_distance, _final_distance_km


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--osrm", action="store_true",
                    help="use the road-snapped OSRM figure (guarded) instead of the formula")
    ap.add_argument("--apply", action="store_true",
                    help="write the changes; without it this is a dry run")
    ap.add_argument("--date", help="only this work date YYYY-MM-DD")
    ap.add_argument("--work-log", help="only this work_log id (full or 8-char prefix)")
    args = ap.parse_args()

    if args.osrm:
        # Make sure OSRM is actually consulted even if the process env has it off.
        settings.OSRM_ENABLED = True

    async with AsyncSessionLocal() as db:
        q = select(WorkLog).where(
            WorkLog.is_deleted == False,            # noqa: E712
            WorkLog.checkout_at.isnot(None),
        )
        if args.date:
            q = q.where(WorkLog.work_date == date.fromisoformat(args.date))
        if args.work_log:
            q = q.where(cast(WorkLog.id, String).ilike(f"{args.work_log}%"))

        logs = (await db.execute(q.order_by(WorkLog.work_date.asc()))).scalars().all()

        engine = "OSRM (guarded)" if args.osrm else "formula"
        mode = "APPLY" if args.apply else "DRY RUN"
        print(f"[{mode}] recomputing {len(logs)} work log(s) with {engine}\n")

        changed = 0
        for log in logs:
            new_dist = (await _final_distance_km(db, log.id)) if args.osrm \
                else (await _calculate_total_distance(db, log.id))
            old = float(log.total_distance_km) if log.total_distance_km is not None else None
            if old != new_dist:
                changed += 1
                if len(logs) <= 60:  # only itemise small runs
                    print(f"  {str(log.id)[:8]}  {log.work_date}  {old} -> {new_dist}")
                if args.apply:
                    log.total_distance_km = new_dist

        if args.apply:
            await db.commit()
            print(f"\nAPPLIED: {changed} of {len(logs)} work logs updated.")
        else:
            print(f"\nDRY RUN: {changed} of {len(logs)} would change. Nothing written. "
                  f"Re-run with --apply to write.")


if __name__ == "__main__":
    asyncio.run(main())
