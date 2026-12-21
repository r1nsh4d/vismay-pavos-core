from pydantic_settings import BaseSettings
from functools import lru_cache


class Settings(BaseSettings):
    # App
    APP_NAME: str = "vismay-pavos-core"
    APP_ENV: str = "development"
    DEBUG: bool = True

    # Database
    DATABASE_URL: str = "sqlite+aiosqlite:///./dev.db"

    # JWT
    SECRET_KEY: str = "secret1"
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    # Hetzner Object Storage
    HETZNER_ACCESS_KEY: str = ""
    HETZNER_SECRET_KEY: str = ""
    HETZNER_BUCKET_NAME: str = "vismay-pavos-products"
    HETZNER_ENDPOINT_URL: str = ""  # e.g. https://fsn1.your-objectstorage.com
    HETZNER_PUBLIC_BASE_URL: str = ""  # e.g. https://vismay-pavis-products.fsn1.your-objectstorage.com

    # Image upload settings
    IMAGE_MAX_FILE_SIZE_MB: int = 5
    IMAGE_MIN_DIMENSION: int = 400
    IMAGE_QUALITY: int = 90
    IMAGE_THUMBNAIL_QUALITY: int = 78
    IMAGE_THUMBNAIL_SIZE: int = 300  # square — used as (N, N)

    # Travel-allowance daily distance calculation (all tunable via .env)
    TA_GPS_MAX_ACCURACY_M: float = 50.0   # drop pings whose GPS accuracy radius is worse than this
    TA_MIN_SEGMENT_M: float = 30.0        # ignore hops shorter than this (GPS drift while stationary)
    TA_ROAD_FACTOR: float = 1.3           # road-estimate factor, applied ONLY to under-sampled hops
    TA_EXCLUDE_IN_SHOP: bool = True       # don't count drift accumulated while parked inside a shop
    TA_MAX_SPEED_KMPH: float = 100.0      # drop hops implying a faster speed (GPS spikes / teleports)
    TA_DENSE_GAP_S: float = 60.0          # hops sampled within this gap already trace the road (factor 1.0)

    # OSRM road-snapping (map matching) — authoritative, road-snapped TA/DA distance.
    # OFF until the OSRM service + Kerala map data are set up (see scripts/osrm_setup.sh),
    # then set OSRM_ENABLED=true in .env. When off/unreachable the formula above is used.
    OSRM_ENABLED: bool = False
    OSRM_URL: str = "http://osrm:5000"    # internal compose address of the osrm service
    OSRM_PROFILE: str = "driving"         # path segment in the OSRM match API
    OSRM_TIMEOUT_S: float = 15.0          # per-request timeout; on timeout we fall back to the formula
    OSRM_CHUNK_SIZE: int = 90             # max coordinates per match request (OSRM caps this)
    OSRM_GAP_SPLIT_S: float = 240.0       # split the track into continuous sub-tracks at gaps
                                          # longer than this; each sub-track is map-matched and
                                          # the gaps are bridged with a straight-line estimate so
                                          # a tracking dropout no longer wipes out the distance.
    OSRM_MIN_FRACTION: float = 0.5        # at checkout, only trust the OSRM distance if it is at
                                          # least this fraction of the formula estimate; otherwise
                                          # OSRM likely dropped a stretch → fall back to the formula.

    # Shop-entry geofence
    SHOP_ENTRY_GEOFENCE: bool = True         # validate the executive is near the shop on entry
    SHOP_ENTRY_MAX_DISTANCE_M: float = 200.0 # allowed distance (metres) from the shop's coordinates

    class Config:
        env_file = ".env"
        case_sensitive = True
        extra = "ignore"  # ← this is the fix


@lru_cache()
def get_settings() -> Settings:
    return Settings()


settings = get_settings()