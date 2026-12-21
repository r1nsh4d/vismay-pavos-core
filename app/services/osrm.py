"""OSRM map-matching client.

Snaps a cleaned GPS track onto the real road network and returns the driven road
distance — the "Swiggy-class" distance used for defensible TA/DA. Falls back silently
(returns None) when OSRM is disabled, unreachable, or can't match anything, so the caller
can use the formula-based estimate instead.

Gap-aware: a day's track is split into continuous sub-tracks wherever the GPS went quiet
for longer than OSRM_GAP_SPLIT_S. Each sub-track is map-matched on its own; the quiet gaps
between them are bridged with a straight-line (crow-flies × road factor) estimate. This is
what stops a tracking dropout from collapsing the whole day to a tiny fragment — the old
`gaps=ignore` behaviour silently dropped the unmatched stretch.

Only called once per day (at checkout / backfill), never per ping, to keep server load low.
"""
import math
from typing import List, Optional, Tuple

import httpx

from app.config import settings

# A cleaned track point: (lat, lng, accuracy_m or None, epoch_seconds or None)
TrackPoint = Tuple[float, float, Optional[float], Optional[float]]


def _haversine_m(a: TrackPoint, b: TrackPoint) -> float:
    R = 6371000.0
    lat1, lng1 = math.radians(a[0]), math.radians(a[1])
    lat2, lng2 = math.radians(b[0]), math.radians(b[1])
    dlat = lat2 - lat1
    dlng = lng2 - lng1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlng / 2) ** 2
    return R * 2 * math.atan2(math.sqrt(h), math.sqrt(1 - h))


def _crow_m(pts: List[TrackPoint]) -> float:
    """Straight-line sum over consecutive points (no road factor)."""
    return sum(_haversine_m(pts[i - 1], pts[i]) for i in range(1, len(pts)))


def _split_subtracks(points: List[TrackPoint]) -> List[List[TrackPoint]]:
    """Break the ordered track into continuous runs, cutting at big time gaps."""
    split_gap = settings.OSRM_GAP_SPLIT_S
    subtracks: List[List[TrackPoint]] = []
    cur: List[TrackPoint] = [points[0]]
    for prev, p in zip(points, points[1:]):
        ts_prev, ts = prev[3], p[3]
        gap = (ts - ts_prev) if (ts_prev is not None and ts is not None) else 0.0
        if gap is not None and gap > split_gap:
            subtracks.append(cur)
            cur = [p]
        else:
            cur.append(p)
    subtracks.append(cur)
    return subtracks


async def _match_subtrack(client: httpx.AsyncClient, pts: List[TrackPoint]) -> Optional[float]:
    """Map-matched metres for one continuous sub-track, or None if OSRM couldn't match it.
    Raises on transport errors so the caller can treat OSRM as unreachable."""
    base = settings.OSRM_URL.rstrip("/")
    profile = settings.OSRM_PROFILE
    chunk = max(2, int(settings.OSRM_CHUNK_SIZE))
    total_m = 0.0
    matched = False
    i = 0
    while i < len(pts) - 1:
        seg = pts[i:i + chunk]
        if len(seg) < 2:
            break
        coords = ";".join(f"{lng:.6f},{lat:.6f}" for lat, lng, _, _ in seg)
        # OSRM search radius per point — at least 10 m, capped at 50 m, from GPS accuracy.
        radiuses = ";".join(
            str(int(min(max((acc if acc is not None else 20.0), 10.0), 50.0)))
            for _, _, acc, _ in seg
        )
        url = f"{base}/match/v1/{profile}/{coords}"
        params = {"overview": "false", "tidy": "true", "gaps": "ignore", "radiuses": radiuses}
        resp = await client.get(url, params=params)
        if resp.status_code != 200:
            return None  # OSRM responded but can't match this stretch → caller bridges it
        data = resp.json()
        if data.get("code") != "Ok":
            return None
        for m in data.get("matchings", []):
            dist = m.get("distance")
            if dist:
                total_m += float(dist)
                matched = True
        i += chunk - 1  # overlap by one point so consecutive chunks join without a gap
    return total_m if matched else None


async def matched_distance_km(points: List[TrackPoint]) -> Optional[float]:
    """Return the gap-aware road-snapped distance in km for the ordered track, or None.

    Each continuous sub-track is map-matched; a sub-track OSRM can't match falls back to its
    own straight-line length, and the quiet gaps between sub-tracks are bridged with
    straight-line × road factor. Returns None only when OSRM is off/unreachable or matched
    nothing at all, so the caller uses the formula instead.
    """
    if not settings.OSRM_ENABLED or not points or len(points) < 2:
        return None

    road_factor = settings.TA_ROAD_FACTOR
    subtracks = _split_subtracks(points)

    total_m = 0.0
    any_ok = False
    try:
        async with httpx.AsyncClient(timeout=settings.OSRM_TIMEOUT_S) as client:
            for st in subtracks:
                if len(st) < 2:
                    continue
                matched_m = await _match_subtrack(client, st)
                if matched_m is not None:
                    total_m += matched_m
                    any_ok = True
                else:
                    total_m += _crow_m(st)  # OSRM couldn't match → keep straight-line length
    except (httpx.HTTPError, ValueError, KeyError):
        return None  # OSRM unreachable → let the caller use the formula

    # Bridge each quiet gap between sub-tracks with a straight-line road estimate.
    for a, b in zip(subtracks, subtracks[1:]):
        if a and b:
            total_m += _haversine_m(a[-1], b[0]) * road_factor

    # If OSRM matched nothing at all, it effectively failed — defer to the formula.
    if not any_ok or total_m <= 0:
        return None
    return round(total_m / 1000.0, 2)
