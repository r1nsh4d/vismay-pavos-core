"""Read-only distance diagnostics: compare the stored distance, the raw straight-line
sum, the cleaned FORMULA result and the OSRM map-matched result for one or more work
logs, alongside the GPS-quality metrics that explain the gap.

NOTHING is written — this never commits. Use it to understand why the app distance
differs from a vehicle odometer.

Examples (run inside the app container):

    docker exec vismay_app python scripts/diag_distance.py --date 2026-12-05
    docker exec vismay_app python scripts/diag_distance.py --executive "MIDHUN" --date 2026-12-05
    docker exec vismay_app python scripts/diag_distance.py --work-log 616718a3

Optionally pass --speedo 92 to print the app/speedo ratio for a single work log.
"""
import argparse
import asyncio
import os
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import select, func

from app.config import settings
# Force OSRM on for the diagnostic so we always see what it WOULD return, even if the
# app currently has OSRM_ENABLED=false. Read-only — affects this process only.
settings.OSRM_ENABLED = True

from app.database import AsyncSessionLocal
from app.models.attendance import WorkLog, LocationEvent, ShopVisit, LocationEventType
from app.models.user import User
from app.services.attendance import (
    _calculate_total_distance,
    _osrm_distance_km,
    _haversine_km,
    _aware,
)


def _fmt_km(v):
    return "   n/a" if v is None else f"{v:7.2f}"


async def _diagnose(db, log: WorkLog) -> None:
    user = await db.get(User, log.user_id)
    name = f"{user.first_name} {user.last_name or ''}".strip() if user else str(log.user_id)

    events = (await db.execute(
        select(LocationEvent)
        .where(LocationEvent.work_log_id == log.id)
        .order_by(LocationEvent.recorded_at.asc())
    )).scalars().all()

    n_total = len(events)
    by_type = {}
    for e in events:
        by_type[e.event_type.value if hasattr(e.event_type, "value") else str(e.event_type)] = \
            by_type.get(e.event_type.value if hasattr(e.event_type, "value") else str(e.event_type), 0) + 1

    max_acc = settings.TA_GPS_MAX_ACCURACY_M
    kept = [e for e in events if e.accuracy is None or float(e.accuracy) <= max_acc]
    dropped_acc = n_total - len(kept)

    # time span
    span_min = None
    if n_total >= 2:
        span_min = (_aware(events[-1].recorded_at) - _aware(events[0].recorded_at)).total_seconds() / 60.0

    # gap + speed analysis over accuracy-kept points
    dense_gap = settings.TA_DENSE_GAP_S
    max_speed = settings.TA_MAX_SPEED_KMPH
    min_seg = settings.TA_MIN_SEGMENT_M
    big_gaps = 0
    largest_gap_min = 0.0
    teleports = 0
    max_speed_seen = 0.0
    raw_m = 0.0
    for i in range(1, len(kept)):
        a, b = kept[i - 1], kept[i]
        seg_m = _haversine_km(
            float(a.latitude), float(a.longitude),
            float(b.latitude), float(b.longitude),
        ) * 1000.0
        raw_m += seg_m
        gap_s = (_aware(b.recorded_at) - _aware(a.recorded_at)).total_seconds()
        if gap_s > dense_gap:
            big_gaps += 1
        if gap_s / 60.0 > largest_gap_min:
            largest_gap_min = gap_s / 60.0
        if gap_s > 0 and seg_m >= min_seg:
            spd = (seg_m / gap_s) * 3.6
            if spd > max_speed_seen:
                max_speed_seen = spd
            if spd > max_speed:
                teleports += 1

    formula = await _calculate_total_distance(db, log.id)
    try:
        osrm = await _osrm_distance_km(db, log.id)
    except Exception as exc:  # noqa: BLE001
        osrm = None
        print(f"  (OSRM error: {exc})")

    stored = float(log.total_distance_km) if log.total_distance_km is not None else None

    print(f"\n{'='*70}")
    print(f"{name}   |   {log.work_date}   |   work_log {str(log.id)[:8]}")
    print(f"{'-'*70}")
    print(f"  GPS pings: {n_total} total  ({by_type})")
    print(f"  accuracy filter (> {max_acc:.0f} m): dropped {dropped_acc}, kept {len(kept)}")
    if span_min is not None:
        print(f"  time span: {span_min:6.1f} min   | big gaps (> {dense_gap:.0f}s): {big_gaps}"
              f"   | largest gap: {largest_gap_min:5.1f} min")
    print(f"  speed: max implied {max_speed_seen:6.1f} km/h"
          f"   | teleport hops dropped (> {max_speed:.0f} km/h): {teleports}")
    print(f"{'-'*70}")
    print(f"  raw straight-line sum : {_fmt_km(raw_m/1000.0)} km   (no cleaning)")
    print(f"  FORMULA (stored for history) : {_fmt_km(formula)} km")
    print(f"  OSRM map-matched             : {_fmt_km(osrm)} km")
    print(f"  currently stored in DB       : {_fmt_km(stored)} km")


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--executive", help="name fragment (first/last name), case-insensitive")
    ap.add_argument("--date", help="work date YYYY-MM-DD")
    ap.add_argument("--work-log", help="work_log id (full or 8-char prefix)")
    ap.add_argument("--speedo", type=float, help="odometer km, to print app/speedo ratio")
    args = ap.parse_args()

    if not (args.executive or args.date or args.work_log):
        ap.error("give at least one of --executive / --date / --work-log")

    async with AsyncSessionLocal() as db:
        q = select(WorkLog).where(
            WorkLog.is_deleted == False,            # noqa: E712
            WorkLog.checkout_at.isnot(None),
        )
        if args.date:
            q = q.where(WorkLog.work_date == date.fromisoformat(args.date))
        if args.work_log:
            # match full id or 8-char prefix
            q = q.where(func.cast(WorkLog.id, __import__("sqlalchemy").String)
                        .ilike(f"{args.work_log}%"))
        if args.executive:
            frag = f"%{args.executive}%"
            uids = (await db.execute(
                select(User.id).where(
                    (User.first_name.ilike(frag)) | (User.last_name.ilike(frag))
                )
            )).scalars().all()
            if not uids:
                print(f"No executive matching '{args.executive}'.")
                return
            q = q.where(WorkLog.user_id.in_(uids))

        logs = (await db.execute(q.order_by(WorkLog.work_date.asc()))).scalars().all()
        if not logs:
            print("No matching checked-out work logs.")
            return

        for log in logs:
            await _diagnose(db, log)
            if args.speedo and len(logs) == 1:
                stored = float(log.total_distance_km) if log.total_distance_km is not None else 0.0
                ratio = (stored / args.speedo * 100.0) if args.speedo else 0.0
                print(f"  vs speedo {args.speedo:.0f} km  →  {ratio:5.1f}% of odometer")

        print(f"\n{'='*70}")
        print(f"{len(logs)} work log(s) diagnosed. Nothing was written.")


if __name__ == "__main__":
    asyncio.run(main())
