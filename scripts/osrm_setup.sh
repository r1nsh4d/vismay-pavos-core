#!/usr/bin/env bash
#
# One-time OSRM preprocessing for TA/DA road-snapping.
#
# Downloads the Geofabrik "Southern Zone" OpenStreetMap extract (Kerala + Tamil Nadu +
# Karnataka + the rest of South India, one 535 MB file) and builds the OSRM MLD graph
# that the `osrm` container serves. Run this ONCE on the server, from the repo root,
# BEFORE starting the osrm service:
#
#     bash scripts/osrm_setup.sh
#     docker compose up -d osrm        # (or: docker-compose up -d osrm)
#
# Re-run it later to refresh the map (new roads).
#
# MEMORY: osrm-extract on this 535 MB extract peaks around ~4-5 GB RAM. On a 4 GB box
# you MUST add swap first or it will be OOM-killed. 8 GB swap is comfortable:
#     fallocate -l 8G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
# Preprocessing then takes ~20-45 min (slow due to swapping) but it's one-time.
# DISK: keep ~4 GB free (535 MB pbf + ~2-3 GB of processed .osrm files).
#
# To narrow coverage (smaller RAM/disk), replace REGION_URL with a tighter BBBike
# bounding-box extract and update PBF/BASE + the .osrm filename in docker-compose.yml.
set -euo pipefail

OSRM_IMAGE="ghcr.io/project-osrm/osrm-backend:v5.27.1"
REGION_URL="https://download.geofabrik.de/asia/india/southern-zone/southern-zone-latest.osm.pbf"
PBF="southern-zone-latest.osm.pbf"
BASE="southern-zone-latest"      # must match the .osrm name in docker-compose.yml

DATA_DIR="$(pwd)/osrm-data"
mkdir -p "$DATA_DIR"

echo "==> Downloading $PBF (skip if already present) ..."
if [ ! -f "$DATA_DIR/$PBF" ]; then
  if command -v wget >/dev/null 2>&1; then
    wget -O "$DATA_DIR/$PBF" "$REGION_URL"
  else
    curl -L -o "$DATA_DIR/$PBF" "$REGION_URL"
  fi
fi

echo "==> osrm-extract (car profile) ..."
docker run --rm -t -v "$DATA_DIR:/data" "$OSRM_IMAGE" \
  osrm-extract -p /opt/car.lua "/data/$PBF"

echo "==> osrm-partition ..."
docker run --rm -t -v "$DATA_DIR:/data" "$OSRM_IMAGE" \
  osrm-partition "/data/$BASE.osrm"

echo "==> osrm-customize ..."
docker run --rm -t -v "$DATA_DIR:/data" "$OSRM_IMAGE" \
  osrm-customize "/data/$BASE.osrm"

echo ""
echo "==> OSRM data ready in $DATA_DIR"
echo "    Next:"
echo "      docker compose up -d osrm"
echo "      # then set OSRM_ENABLED=true in .env and restart the app:"
echo "      docker compose restart app"
