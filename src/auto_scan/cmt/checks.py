"""The CMT review's checks: is a posted CMT's magnitude or centroid wildly unlike GeoNet's?

A posted CMT is flagged only when its resolved magnitude or its centroid looks
massively wrong. Everything else the inversion reports (variance reduction, the
number of stations, isotropic parts, grid edges, disagreement between the runs, the
jackknife, posterior scaling, timings) is context for a reviewer, never a reason to
flag.

The yardstick is GeoNet's current origin (``auto_scan.cmt.geonet``), but GeoNet is
not a reference: it is another solution, and a difference from it does not make a
CMT wrong. A wild disagreement only says that one of the two needs a look; the
triage reads the CMT's download and decides which side is wrong.

- ``cmt.magnitude_wild``: the posted Mw differs from GeoNet's current magnitude by
  more than ``MAGNITUDE_DIFF_MAX``.
- ``cmt.centroid_wild``: the posted centroid is more than ``EPICENTRE_DIFF_MAX_KM``
  from GeoNet's current epicentre, or more than ``DEPTH_DIFF_MAX_KM`` from its depth.

The posted solution is the event's ``cmt.mw`` and its ``events`` row's latitude,
longitude and depth (SeismicNow's active values once the CMT is applied). An event
is evaluated only once GeoNet's origin has settled (``settled``), and never when
GeoNet deleted it or its origin was never fetched. Each check is one finding across
events (subject ``""``), ``science``, ``high``, with suspect sources
``cmt_solutions`` (``auto_cmt``: the runs, the selection, the grid set-up) and
``BayesISOLA`` (the inversion itself).

``retire_findings`` dismisses the live findings of every check the review no longer
runs, so none of them can be followed on GitHub again.
"""

import datetime as dt
import json
import math
import sqlite3
from collections.abc import Iterator
from typing import Any

from auto_scan.cmt import geonet
from auto_scan.db import get_metric
from auto_scan.registry import Evaluation, cmt_check

CMT_SOLUTIONS = "cmt_solutions"
BAYESISOLA = "BayesISOLA"
MAGNITUDE_WILD = "cmt.magnitude_wild"
CENTROID_WILD = "cmt.centroid_wild"
LIVE_CHECK_IDS = (MAGNITUDE_WILD, CENTROID_WILD)

# Mw against GeoNet's ML/M: for NZ the two differ by a few tenths routinely (ML runs
# 0.2-0.5 above Mw for small events, Ristau 2009), and moment tensor catalogues agree
# to about 0.2. A whole unit is a factor of 30 in moment: beyond any magnitude-scale
# difference, so one of the two solutions is broken.
MAGNITUDE_DIFF_MAX = 1.0
# Epicentre against GeoNet's: a regional centroid sits within ~10-20 km of the
# hypocentre for the magnitudes posted here (rupture lengths of a few km, a search grid
# of ~10 km radius). 50 km is several grid radii: the centroid is in the wrong place.
EPICENTRE_DIFF_MAX_KM = 50.0
# Depth against GeoNet's: depths are the least resolved coordinate, and 1-D
# inversions and GeoNet's locations differ by tens of km for deep events. 100 km is a
# crustal event placed in the slab, or the reverse.
DEPTH_DIFF_MAX_KM = 100.0
# GeoNet revises an origin for hours after the earthquake; a day on, an origin that is
# still not reviewed ("best") is as good as it will get.
SETTLED_AFTER = dt.timedelta(hours=24)
EARTH_RADIUS_KM = 6371.0
RETIRED_NOTE = "check retired (the CMT review now flags only magnitudes and centroids wildly different from GeoNet's)."


def _now() -> str:
    """The current time, UTC ISO 8601 to the second."""
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


def epicentral_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """The great-circle distance between two points on a spherical Earth.

    Parameters
    ----------
    lat1, lon1 : float
        The first point, degrees.
    lat2, lon2 : float
        The second point, degrees.

    Returns
    -------
    float
        The distance, km (haversine, radius ``EARTH_RADIUS_KM``).
    """
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = phi2 - phi1
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(a)))


def settled(detail: dict[str, Any] | None, origin_time: str | None = None) -> bool:
    """Whether GeoNet's stored origin is settled enough to compare with.

    Settled: its quality is ``best`` (reviewed), or it was fetched more than
    ``SETTLED_AFTER`` after the origin time. The fetch time, not the current time,
    decides, so an origin fetched an hour after the earthquake stays unsettled
    until it is fetched again (``collect`` refreshes it). Never settled when GeoNet
    deleted the event or nothing was fetched.

    Parameters
    ----------
    detail : dict or None
        The detail of ``cmt.geonet_now.magnitude``: ``quality``, ``time``,
        ``fetched_at``.
    origin_time : str, optional
        The origin time to fall back on when GeoNet's has none.

    Returns
    -------
    bool
        Whether to evaluate the event.
    """
    if not detail:
        return False
    quality = detail.get("quality")
    if quality == "deleted":
        return False
    if quality == "best":
        return True
    origin = geonet.parse_time(detail.get("time") or origin_time)
    fetched = geonet.parse_time(detail.get("fetched_at"))
    return origin is not None and fetched is not None and fetched - origin > SETTLED_AFTER


def _event(db: sqlite3.Connection, event_id: str) -> sqlite3.Row | None:
    """The event's row: the posted Mw and centroid."""
    return db.execute("SELECT * FROM events WHERE event_id = ?", (event_id,)).fetchone()


def _detail(db: sqlite3.Connection, event_id: str, resolution: str, metric: str) -> Any:
    """A metric's detail, decoded, or None."""
    row = db.execute(
        "SELECT detail FROM metrics WHERE event_id = ? AND resolution = ? AND metric = ?",
        (event_id, resolution, metric),
    ).fetchone()
    if row is None or row["detail"] is None:
        return None
    try:
        return json.loads(row["detail"])
    except ValueError:
        return row["detail"]


def _selected_run(db: sqlite3.Connection, event_id: str) -> str | None:
    """The run of the main solution."""
    row = db.execute(
        "SELECT resolution FROM metrics WHERE event_id = ? AND metric = 'cmt.selected' AND value = 1", (event_id,)
    ).fetchone()
    return None if row is None else row["resolution"]


def _posted_mw(db: sqlite3.Connection, event_id: str, event: sqlite3.Row | None) -> float | None:
    """The posted Mw: ``cmt.mw``, else the events row's magnitude."""
    mw = get_metric(db, event_id, "", "cmt.mw")
    if mw is None and event is not None:
        mw = event["magnitude"]
    return mw


def _context(
    db: sqlite3.Connection, event_id: str, event: sqlite3.Row | None, detail: dict[str, Any]
) -> dict[str, Any]:
    """Everything a reviewer wants beside the two numbers compared.

    VR and the station count are context only: neither is a criterion.
    """
    run = _selected_run(db, event_id)
    return {
        "posted": {
            "mw": _posted_mw(db, event_id, event),
            "latitude": event["latitude"] if event is not None else None,
            "longitude": event["longitude"] if event is not None else None,
            "depth_km": event["depth_km"] if event is not None else None,
            "origin_time": event["origin_time"] if event is not None else None,
            "location": event["location"] if event is not None else None,
        },
        "geonet_now": {
            "magnitude": get_metric(db, event_id, "", geonet.MAGNITUDE),
            "latitude": get_metric(db, event_id, "", geonet.LATITUDE),
            "longitude": get_metric(db, event_id, "", geonet.LONGITUDE),
            "depth_km": get_metric(db, event_id, "", geonet.DEPTH_KM),
            "quality": detail.get("quality"),
            "origin_time": detail.get("time"),
            "fetched_at": detail.get("fetched_at"),
            "locality": detail.get("locality"),
        },
        "cmt_input_origin": {
            "magnitude": get_metric(db, event_id, "", "cmt.geonet_magnitude"),
            "detail": _detail(db, event_id, "", "cmt.geonet_magnitude"),
        },
        "selected_run": run,
        "selected_vr": get_metric(db, event_id, run, "cmt.vr") if run else None,
        "selected_n_stations": get_metric(db, event_id, run, "cmt.n_stations") if run else None,
        "files": ["cmt_solution.csv", "cmt_selection.csv", "event.csv"],
    }


def _evaluation(
    check_id: str, event_id: str, failing: bool, title: str, summary: str, value: float, evidence: dict[str, Any]
) -> Evaluation:
    """An evaluation of one of the two checks, threshold 1.0."""
    return Evaluation(
        check_id=check_id,
        event_id=event_id,
        failing=failing,
        title=title,
        summary=summary,
        kind="science",
        severity="high",
        value=value,
        threshold=1.0,
        evidence=evidence,
        suspect_sources=[CMT_SOLUTIONS, BAYESISOLA],
    )


@cmt_check
def magnitude_wild(db: sqlite3.Connection, event_id: str) -> Iterator[Evaluation]:
    """``cmt.magnitude_wild``: the posted Mw differs wildly from GeoNet's current magnitude.

    Value: abs(posted Mw - GeoNet's magnitude), threshold ``MAGNITUDE_DIFF_MAX``.

    Parameters
    ----------
    db : sqlite3.Connection
        The CMT database.
    event_id : str
        The event.

    Yields
    ------
    Evaluation
        One, when GeoNet's origin is settled and both magnitudes are known.
    """
    event = _event(db, event_id)
    detail = geonet.stored_detail(db, event_id)
    if detail is None or not settled(detail, event["origin_time"] if event is not None else None):
        return
    mw = _posted_mw(db, event_id, event)
    magnitude = get_metric(db, event_id, "", geonet.MAGNITUDE)
    if mw is None or magnitude is None:
        return
    difference = mw - magnitude
    failing = abs(difference) > MAGNITUDE_DIFF_MAX
    summary = (
        f"Posted Mw {mw:.2f}; GeoNet's current magnitude {magnitude:.2f} ({detail.get('quality')}):"
        f" {difference:+.2f} (limit +/-{MAGNITUDE_DIFF_MAX:.1f})."
        + (" Either may be wrong: the CMT's download decides which." if failing else "")
    )
    yield _evaluation(
        MAGNITUDE_WILD,
        event_id,
        failing,
        "A posted CMT's Mw differs wildly from GeoNet's magnitude; needs review",
        summary,
        abs(difference) / MAGNITUDE_DIFF_MAX,
        {
            "mw_minus_geonet_now": difference,
            "magnitude_diff_max": MAGNITUDE_DIFF_MAX,
            **_context(db, event_id, event, detail),
        },
    )


@cmt_check
def centroid_wild(db: sqlite3.Connection, event_id: str) -> Iterator[Evaluation]:
    """``cmt.centroid_wild``: the posted centroid is far from GeoNet's current origin.

    Value: the larger of epicentral distance / ``EPICENTRE_DIFF_MAX_KM`` and
    abs(depth difference) / ``DEPTH_DIFF_MAX_KM``; threshold 1.

    Parameters
    ----------
    db : sqlite3.Connection
        The CMT database.
    event_id : str
        The event.

    Yields
    ------
    Evaluation
        One, when GeoNet's origin is settled and both locations are known.
    """
    event = _event(db, event_id)
    detail = geonet.stored_detail(db, event_id)
    if event is None or detail is None or not settled(detail, event["origin_time"]):
        return
    lat = get_metric(db, event_id, "", geonet.LATITUDE)
    lon = get_metric(db, event_id, "", geonet.LONGITUDE)
    depth = get_metric(db, event_id, "", geonet.DEPTH_KM)
    posted = (event["latitude"], event["longitude"], event["depth_km"])
    if None in (lat, lon, depth) or None in posted:
        return
    assert lat is not None and lon is not None and depth is not None  # for the type checker
    distance = epicentral_km(posted[0], posted[1], lat, lon)
    depth_difference = posted[2] - depth
    value = max(distance / EPICENTRE_DIFF_MAX_KM, abs(depth_difference) / DEPTH_DIFF_MAX_KM)
    failing = value > 1.0
    summary = (
        f"Posted centroid {distance:.0f} km from GeoNet's current epicentre (limit {EPICENTRE_DIFF_MAX_KM:.0f} km);"
        f" depth {posted[2]:.0f} km against GeoNet's {depth:.0f} km ({depth_difference:+.0f} km, limit"
        f" {DEPTH_DIFF_MAX_KM:.0f} km); GeoNet quality {detail.get('quality')}."
        + (" Either may be wrong: the CMT's download decides which." if failing else "")
    )
    yield _evaluation(
        CENTROID_WILD,
        event_id,
        failing,
        "A posted CMT's centroid is far from GeoNet's origin; needs review",
        summary,
        value,
        {
            "epicentral_km": distance,
            "depth_difference_km": depth_difference,
            "epicentre_diff_max_km": EPICENTRE_DIFF_MAX_KM,
            "depth_diff_max_km": DEPTH_DIFF_MAX_KM,
            **_context(db, event_id, event, detail),
        },
    )


def retire_findings(db: sqlite3.Connection, now: str | None = None) -> int:
    """Dismiss every live finding of a check the CMT review no longer runs.

    ``issues.verify`` follows only ``filed`` and ``fix_pending`` findings, so a
    dismissed one is never commented on or reopened on GitHub again.

    Parameters
    ----------
    db : sqlite3.Connection
        The CMT database; not committed.
    now : str, optional
        The time written in the summary, by default the current time.

    Returns
    -------
    int
        How many findings were dismissed.
    """
    now = now or _now()
    rows = db.execute(
        f"SELECT id, summary FROM findings WHERE check_id NOT IN ({', '.join('?' * len(LIVE_CHECK_IDS))})"
        " AND status NOT IN ('dismissed', 'verified')",
        LIVE_CHECK_IDS,
    ).fetchall()
    for row in rows:
        summary = f"{(row['summary'] or '').rstrip()}\n\nDismissed {now}: {RETIRED_NOTE}".lstrip()
        db.execute(
            "UPDATE findings SET status = 'dismissed', summary = ?, updated_at = ? WHERE id = ?",
            (summary, now, row["id"]),
        )
    return len(rows)
