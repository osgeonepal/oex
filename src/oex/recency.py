"""When a layer's features were last edited in OpenStreetMap, from HeiGIT's ohsome quality API."""

import json
import os
from dataclasses import dataclass

import requests
from requests.adapters import HTTPAdapter
from urllib3.util import Retry

from oex.config.schema import CategoryOsm
from oex.logging_setup import get_logger

logger = get_logger(__name__)

_CURRENTNESS_URL = "https://api.heigit.org/ohsome-quality-api/v2/indicators/currentness"
_CONNECT_TIMEOUT_S = 10
_READ_TIMEOUT_S = 180
_NOT_POINTS_SQL = "ST_GeometryType(geometry) <> 'POINT'"

_session = requests.Session()
# Waits of 0, 30 and 60 seconds outlast a limit counted per minute.
_adapter = HTTPAdapter(
    max_retries=Retry(
        total=3,
        connect=0,
        read=0,
        status_forcelist=(429,),
        allowed_methods=("POST",),
        backoff_factor=15,
        respect_retry_after_header=False,
    )
)
_session.mount("https://", _adapter)
_session.mount("http://", _adapter)


@dataclass(frozen=True)
class Recency:
    as_of: str
    description: str
    # Share of features by month of last edit, in HeiGIT's three age groups, most recent first.
    groups: dict[str, dict[str, float]]
    source: str = "HeiGIT ohsome quality API"


def ohsome_filter(osm: CategoryOsm) -> str | None:
    """The category's tag filter in ohsome's syntax; None when `where` holds any other SQL."""
    if not osm.filter or osm.where not in ([], [_NOT_POINTS_SQL]):
        return None
    wanted, required = [], []
    for key, value in osm.filter.items():
        name = _quoted(key)
        if isinstance(value, list):
            wanted.append(f"{name} in ({', '.join(_quoted(item) for item in value)})")
        elif isinstance(value, str):
            wanted.append(f"{name}={_quoted(value)}")
        elif value:
            wanted.append(f"{name}=*")
        else:
            required.append(f"{name}!=*")
    if wanted:
        required.insert(0, f"({' or '.join(wanted)})")
    if osm.where:
        required.append("not geometry:point")
    return " and ".join(required)


def _quoted(text: str) -> str:
    return json.dumps(text, ensure_ascii=False)


def fetch_recency(osm: CategoryOsm, boundary_geojson: str, log_prefix: str) -> Recency | None:
    """None when ohsome has no usable answer: the layer is still worth publishing."""
    filter_text = ohsome_filter(osm)
    if filter_text is None:
        logger.warning("%s no recency: no osm.filter, or osm.where is not translatable", log_prefix)
        return None
    api_key = os.environ.get("HEIGIT_API_KEY")
    if not api_key:
        logger.warning("%s no recency: HEIGIT_API_KEY is not set", log_prefix)
        return None
    try:
        response = _session.post(
            _CURRENTNESS_URL,
            headers={"Authorization": api_key},
            json={
                "topic": "custom-topic",
                "topicTitle": "Features",
                "topicFilter": filter_text,
                "measure": "count",
                "bpolys": {
                    "type": "FeatureCollection",
                    "features": [
                        {
                            "type": "Feature",
                            "properties": {},
                            "geometry": json.loads(boundary_geojson),
                        }
                    ],
                },
            },
            timeout=(_CONNECT_TIMEOUT_S, _READ_TIMEOUT_S),
        )
        if not response.ok:
            logger.warning(
                "%s no recency: ohsome answered %d %s",
                log_prefix,
                response.status_code,
                response.text[:300],
            )
            return None
        result = response.json()["result"][0]["result"]
        recency = Recency(
            as_of=result["timestampOSM"][:10],
            description=result["description"].strip(),
            # The unnamed traces repeat the named ones as absolute counts.
            groups={
                trace["name"]: {
                    end[:7]: round(share, 6)
                    for end, share in zip(trace["x"], trace["y"], strict=True)
                }
                for trace in result["figure"]["data"]
                if trace.get("name")
            },
        )
    # An unreachable service or an unexpected answer: the layer is published without recency.
    except (requests.RequestException, AttributeError, LookupError, TypeError, ValueError) as exc:
        logger.warning("%s no recency from ohsome: %r", log_prefix, exc)
        return None
    if len(recency.groups) != 3 or not any(
        share > 0 for shares in recency.groups.values() for share in shares.values()
    ):
        logger.warning("%s no recency: ohsome has no age groups for it", log_prefix)
        return None
    return recency
