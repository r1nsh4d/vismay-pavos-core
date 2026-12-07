"""OSRM map-matching client.

Snaps a cleaned GPS track onto the real road network and returns the driven road
distance — the "Swiggy-class" distance used for defensible TA/DA. Falls back silently
(returns None) whenever OSRM is disabled, unreachable, or can't match the track, so the
caller can use the formula-based estimate instead.

Only called once per day (at checkout), never per ping, to keep server load low.
"""
from typing import List, Optional, Tuple

import httpx

from app.config import settings

# A cleaned track point: (lat, lng, accuracy_m or None)
TrackPoint = Tuple[float, float, Optional[float]]


async def matched_distance_km(points: List[TrackPoint]) -> Optional[float]:
    """Return road-snapped distance in km for the given ordered track, or None.

    The track is matched in overlapping chunks (OSRM caps coordinates per request), and
    the per-matching distances are summed. Geometry-only match (no timestamps) — robust
    against duplicate/again-same-second fixes.
    """
    if not settings.OSRM_ENABLED or not points or len(points) < 2:
        return None

    base = settings.OSRM_URL.rstrip("/")
    profile = settings.OSRM_PROFILE
    chunk = max(2, int(settings.OSRM_CHUNK_SIZE))
    total_m = 0.0
    matched_any = False

    try:
        async with httpx.AsyncClient(timeout=settings.OSRM_TIMEOUT_S) as client:
            i = 0
            while i < len(points) - 1:
                seg = points[i:i + chunk]
                if len(seg) < 2:
                    break
                coords = ";".join(f"{lng:.6f},{lat:.6f}" for lat, lng, _ in seg)
                # OSRM search radius per point — at least 10 m, capped at 50 m, from GPS accuracy.
                radiuses = ";".join(
                    str(int(min(max((acc if acc is not None else 20.0), 10.0), 50.0)))
                    for _, _, acc in seg
                )
                url = f"{base}/match/v1/{profile}/{coords}"
                params = {
                    "overview": "false",
                    "tidy": "true",
                    "gaps": "ignore",
                    "radiuses": radiuses,
                }
                resp = await client.get(url, params=params)
                if resp.status_code != 200:
                    return None
                data = resp.json()
                if data.get("code") != "Ok":
                    return None
                for m in data.get("matchings", []):
                    dist = m.get("distance")
                    if dist:
                        total_m += float(dist)
                        matched_any = True
                # Overlap by one point so consecutive chunks join without a gap.
                i += chunk - 1
    except (httpx.HTTPError, ValueError, KeyError):
        return None

    if not matched_any or total_m <= 0:
        return None
    return round(total_m / 1000.0, 2)
