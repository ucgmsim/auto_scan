"""GeoNet's current origin of an event: what a posted CMT is compared with.

``GET {geonet_api}/quake/<event_id>`` with ``Accept: application/vnd.geo+json;version=2``
answers GeoJSON: ``features[0].properties`` has ``magnitude``, ``depth`` (km),
``quality`` (``best``, ``preliminary``, ``automatic`` or ``deleted``), ``time`` (ISO
8601) and ``locality``; ``features[0].geometry.coordinates`` is ``[lon, lat]``.

GeoNet revises an origin for hours to days after the earthquake, while the CMT is
run within the hour on the origin of the time (``event.csv``). So the review keeps
GeoNet's origin as it is now, refreshed until it settles, as event metrics
(resolution ``''``):

================================ ======= ==========================================================
metric                           unit    meaning
================================ ======= ==========================================================
cmt.geonet_now.magnitude         -       GeoNet's preferred magnitude; detail: ``quality``, ``time``
                                         (origin time), ``fetched_at``, ``locality``
cmt.geonet_now.latitude          deg     GeoNet's epicentre
cmt.geonet_now.longitude         deg
cmt.geonet_now.depth_km          km      GeoNet's hypocentral depth
================================ ======= ==========================================================

GeoNet is not a reference: it is another automatic or reviewed solution, and a
difference from it says only that one of the two needs a look.
"""

import datetime as dt
import json
import sqlite3
import urllib.parse
from dataclasses import dataclass
from typing import Any

from auto_scan.config import Config
from auto_scan.db import set_metric
from auto_scan.sources import _http

ACCEPT = "application/vnd.geo+json;version=2"
MAGNITUDE = "cmt.geonet_now.magnitude"
LATITUDE = "cmt.geonet_now.latitude"
LONGITUDE = "cmt.geonet_now.longitude"
DEPTH_KM = "cmt.geonet_now.depth_km"
METRICS = (MAGNITUDE, LATITUDE, LONGITUDE, DEPTH_KM)


@dataclass(frozen=True)
class GeonetOrigin:
    """GeoNet's current origin of one event.

    Attributes
    ----------
    magnitude : float or None
        The preferred magnitude.
    latitude, longitude : float or None
        The epicentre, degrees.
    depth_km : float or None
        The depth, km.
    quality : str or None
        ``best``, ``preliminary``, ``automatic`` or ``deleted``.
    time : str or None
        The origin time, ISO 8601 as GeoNet gives it.
    locality : str or None
        "30 km south-west of Taumarunui".
    """

    magnitude: float | None = None
    latitude: float | None = None
    longitude: float | None = None
    depth_km: float | None = None
    quality: str | None = None
    time: str | None = None
    locality: str | None = None


def _float(value: Any) -> float | None:
    """A JSON number as a float, or None."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def parse_quake(payload: Any) -> GeonetOrigin | None:
    """Read GeoNet's ``/quake/<id>`` GeoJSON.

    Parameters
    ----------
    payload : Any
        The decoded response body.

    Returns
    -------
    GeonetOrigin or None
        The first feature's origin, or None when there is no feature.
    """
    features = payload.get("features") if isinstance(payload, dict) else None
    if not features or not isinstance(features[0], dict):
        return None
    properties = features[0].get("properties") or {}
    coordinates = (features[0].get("geometry") or {}).get("coordinates") or []
    longitude = _float(coordinates[0]) if len(coordinates) > 0 else None
    latitude = _float(coordinates[1]) if len(coordinates) > 1 else None
    quality = properties.get("quality")
    return GeonetOrigin(
        magnitude=_float(properties.get("magnitude")),
        latitude=latitude,
        longitude=longitude,
        depth_km=_float(properties.get("depth")),
        quality=str(quality) if quality is not None else None,
        time=properties.get("time"),
        locality=properties.get("locality"),
    )


def fetch_origin(config: Config, event_id: str) -> GeonetOrigin | None:
    """GeoNet's current origin of an event.

    Parameters
    ----------
    config : Config
        The settings (``geonet_api``, ``user_agent``).
    event_id : str
        The GeoNet public id.

    Returns
    -------
    GeonetOrigin or None
        The origin, or None when GeoNet has no such event.

    Raises
    ------
    RuntimeError
        When GeoNet answers anything but 200 or 404.
    """
    url = f"{config.geonet_api}/quake/{urllib.parse.quote(event_id)}"
    status, body = _http.get(url, config.user_agent, headers={"Accept": ACCEPT})
    if status == 404:
        return None
    if status != 200:
        raise RuntimeError(f"GeoNet answered HTTP {status} for {url}")
    return parse_quake(json.loads(body))


def store_origin(db: sqlite3.Connection, event_id: str, origin: GeonetOrigin, fetched_at: str) -> None:
    """Record GeoNet's current origin as the event's ``cmt.geonet_now.*`` metrics.

    Parameters
    ----------
    db : sqlite3.Connection
        The CMT database; not committed.
    event_id : str
        The event.
    origin : GeonetOrigin
        What GeoNet answered.
    fetched_at : str
        When, ISO 8601 UTC.
    """
    detail = {"quality": origin.quality, "time": origin.time, "fetched_at": fetched_at, "locality": origin.locality}
    set_metric(db, event_id, "", MAGNITUDE, origin.magnitude, None, detail)
    set_metric(db, event_id, "", LATITUDE, origin.latitude, "deg")
    set_metric(db, event_id, "", LONGITUDE, origin.longitude, "deg")
    set_metric(db, event_id, "", DEPTH_KM, origin.depth_km, "km")


def stored_detail(db: sqlite3.Connection, event_id: str) -> dict[str, Any] | None:
    """The detail of an event's stored ``cmt.geonet_now.magnitude``.

    Parameters
    ----------
    db : sqlite3.Connection
        The CMT database.
    event_id : str
        The event.

    Returns
    -------
    dict or None
        ``quality``, ``time``, ``fetched_at`` and ``locality``, or None when
        GeoNet's origin was never stored.
    """
    row = db.execute(
        "SELECT detail FROM metrics WHERE event_id = ? AND resolution = '' AND metric = ?", (event_id, MAGNITUDE)
    ).fetchone()
    if row is None:
        return None
    try:
        detail = json.loads(row["detail"]) if row["detail"] else {}
    except ValueError:
        detail = {}
    return detail if isinstance(detail, dict) else {}


def parse_time(value: str | None) -> dt.datetime | None:
    """An ISO 8601 time as an aware datetime (naive taken as UTC), or None.

    Parameters
    ----------
    value : str or None
        e.g. ``2026-11-26T05:32:30.371Z``.

    Returns
    -------
    datetime or None
        The time, or None when missing or unreadable.
    """
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.UTC)
