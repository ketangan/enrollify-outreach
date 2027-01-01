"""Shared ZIP-center distance and wording policy for Pontora outreach."""
from enum import Enum
from functools import lru_cache
import gzip
import logging
import re

from src import config, regions


class Tier(Enum):
    LOCAL = "based here in LA"
    REGIONAL = "based in Southern California"
    REMOTE = "based in Los Angeles"
    UNKNOWN = ""

    @property
    def visit(self):
        return self is Tier.LOCAL


@lru_cache(maxsize=1)
def _centers():
    # GeoNames US postal data via pgeocode, reduced to ZIP and centroid.
    # Bundled so a clean scheduled runner needs no geocoding API or downloads.
    path = config.PROJECT_ROOT / "config/us_zip_centers.csv.gz"
    with gzip.open(path, "rt", encoding="ascii") as f:
        return {z: (float(lat), float(lng)) for z, lat, lng in
                (line.split(",") for line in f)}


def _zip(value):
    match = re.fullmatch(r"([0-9]{5})(?:-[0-9]{4})?", str(value or "").strip())
    return match[1] if match else None


def tier_for_miles(miles):
    if miles < config.LOCAL_VISIT_MAX_MILES:
        return Tier.LOCAL
    if miles <= config.REGIONAL_MAX_MILES:
        return Tier.REGIONAL
    return Tier.REMOTE


def tier(zip_code):
    origin, destination = _zip(config.HOME_ZIP), _zip(zip_code)
    if not origin or not destination:
        return Tier.UNKNOWN
    try:
        centers = _centers()
    except (OSError, EOFError, ValueError):
        logging.getLogger(__name__).exception("ZIP data unavailable, using neutral wording")
        return Tier.UNKNOWN
    if origin not in centers or destination not in centers:
        return Tier.UNKNOWN
    return tier_for_miles(regions._haversine_miles(*centers[origin], *centers[destination]))
