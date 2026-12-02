"""Ingest the CMT inversions SeismicNow posts: download, record, extract.

Which events
------------
With event ids (``auto-scan --review cmt collect <id> ...``, or the workflow's
``events`` input), exactly those, whatever their age: this is how older events
are reviewed. Without, the new postings: SeismicNow's listing of earthquakes with
a CMT (the newest ``source.MAX_PAGES`` pages) is read, and an event is taken when

- it is not in the database and SeismicNow applied its CMT after the watermark
  (meta ``cmt_since``), or
- it is in the database and its ``cmt_applied_at`` changed (the CMT was re-run).

The first run with no watermark sets it to the current time and takes nothing,
so the automatic scan starts from the next posting and never works through the
backlog by itself. ``cmt_applied_at`` of each ingested event is kept in meta
``cmt_applied:<event_id>``.

One event
---------
The ``scope=all`` zip is unpacked into ``<cache_dir>/cmt/<event_id>/`` with
``listing.json`` beside it (SeismicNow's listing row, plus ``computed_at``, the
zip's time of ``cmt_solution.csv``). Then, in one transaction: an event seen
before loses every row derived from its old CMT (runs, metrics, evaluations; its
findings stay, so a re-run that passes can verify a fix); its ``events`` row and
one ``runs`` row a run of ``cmt_selection.csv`` are written; every CMT extractor
runs. ``runs.written`` is ``computed_at`` (else ``cmt_applied_at``, else now): it
orders events as runs of the code. An event whose download has no
``cmt_selection.csv`` gets no runs; its ``cmt_applied`` meta row is still written,
so it isn't downloaded again until SeismicNow re-applies it.

GeoNet's current origin
-----------------------
After its extractors, an ingested event gets GeoNet's origin as it is now
(``auto_scan.cmt.geonet``: the ``cmt.geonet_now.*`` metrics), which the checks
compare the posted CMT with. GeoNet revises origins after the CMT is posted, so the
scheduled run (no events named) also fetches it again for every stored event whose
origin was never stored, or whose stored quality is not ``best`` and whose
earthquake is under ``GEONET_REFRESH_DAYS`` old (``geonet_due``). A failed fetch is
logged and changes nothing; the event is kept either way.
"""

import dataclasses
import datetime as dt
import hashlib
import json
import sqlite3
import sys
import traceback
from pathlib import Path
from typing import Any

from auto_scan import registry
from auto_scan.cmt import geonet, source
from auto_scan.cmt.extract import first_row, number, read_rows
from auto_scan.config import Config

WATERMARK = "cmt_since"
# GeoNet reviews an origin within hours to a day or two; an origin still not "best"
# after 3 days is taken as final (the checks compare with it once a day old), and
# refreshing it each run after that would only cost requests.
GEONET_REFRESH_DAYS = 3


def _now() -> str:
    """The current time, UTC ISO 8601 to the second."""
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


def _log(message: str) -> None:
    """One line on stderr."""
    print(f"auto-scan: cmt: {message}", file=sys.stderr, flush=True)


def _meta(db: sqlite3.Connection, key: str) -> str | None:
    """A meta value."""
    row = db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return None if row is None else row["value"]


def _set_meta(db: sqlite3.Connection, key: str, value: str | None) -> None:
    """Set a meta value (None deletes it)."""
    if value is None:
        db.execute("DELETE FROM meta WHERE key = ?", (key,))
    else:
        db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))


def event_cache(config: Config, event_id: str) -> Path:
    """Where an event's CMT download is unpacked.

    Parameters
    ----------
    config : Config
        The settings.
    event_id : str
        The event.

    Returns
    -------
    Path
        ``<cache_dir>/cmt/<event_id>``.
    """
    return config.cache_dir / "cmt" / event_id


def _forget(db: sqlite3.Connection, event_id: str) -> None:
    """Delete every row derived from an event's CMT, keeping its findings."""
    for table in ("runs", "run_sources", "metrics", "evaluations"):
        db.execute(f"DELETE FROM {table} WHERE event_id = ?", (event_id,))


def _event_row(event_id: str, listed: source.CmtEvent | None, event_dir: Path) -> dict[str, Any]:
    """The ``events`` row: SeismicNow's active values, else the download's own."""
    origin = first_row(read_rows(event_dir / "event.csv"))
    solution = first_row(read_rows(event_dir / "cmt_solution.csv"))

    def prefer(field: str, fallback: Any) -> Any:
        """SeismicNow's value of a field when it has one, else ``fallback``.

        Parameters
        ----------
        field : str
            The ``source.CmtEvent`` attribute.
        fallback : Any
            The download's own value.

        Returns
        -------
        Any
            The listed value unless it is None (a 0.0 depth is a value).
        """
        value = getattr(listed, field) if listed is not None else None
        return fallback if value is None else value

    row: dict[str, Any] = {
        "event_id": event_id,
        "cycle": None,
        "event_dir": event_id,
        "origin_time": prefer("origin_time", source.http_date_to_iso(origin.get("datetime"))),
        "magnitude": prefer("magnitude", number(solution.get("Mw"))),
        "latitude": prefer("latitude", number(solution.get("Latitude"))),
        "longitude": prefer("longitude", number(solution.get("Longitude"))),
        "depth_km": prefer("depth_km", number(solution.get("CD"))),
        "location": listed.locality if listed else None,
    }
    return row


def _sha256(path: Path) -> str | None:
    """A file's sha256, or None if it is missing."""
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def ingest(config: Config, db: sqlite3.Connection, event_id: str, listed: source.CmtEvent | None) -> bool:
    """Download, record and extract one event's CMT.

    Parameters
    ----------
    config : Config
        The settings.
    db : sqlite3.Connection
        The CMT database; committed once.
    event_id : str
        The event.
    listed : source.CmtEvent or None
        Its row in SeismicNow's listing, if known.

    Returns
    -------
    bool
        True when runs were recorded; False when SeismicNow has no CMT results
        for it, or they have no ``cmt_selection.csv``.
    """
    event_dir = event_cache(config, event_id)
    times = source.download_results(config, event_id, event_dir)
    applied = listed.applied_at if listed else None
    if times is None:
        _log(f"{event_id}: SeismicNow has no CMT results")
        return False
    computed = times.get("cmt_solution.csv") or times.get("cmt_selection.csv")
    computed_at = f"{computed}+00:00" if computed else None
    listing = {**(dataclasses.asdict(listed) if listed else {"event_id": event_id}), "computed_at": computed_at}
    (event_dir / "listing.json").write_text(json.dumps(listing, indent=2))

    _forget(db, event_id)
    _set_meta(db, f"cmt_applied:{event_id}", applied or "")
    selection = read_rows(event_dir / "cmt_selection.csv")
    if not selection:
        db.commit()
        _log(f"{event_id}: the download has no cmt_selection.csv; nothing to review")
        return False
    row = _event_row(event_id, listed, event_dir)
    columns = list(row)
    db.execute(
        f"INSERT INTO events ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})"
        f" ON CONFLICT (event_id) DO UPDATE SET {', '.join(f'{c} = excluded.{c}' for c in columns[1:])}",
        [row[c] for c in columns],
    )
    written = computed_at or applied or _now()
    sha = _sha256(event_dir / "cmt_selection.csv")
    now = _now()
    for run in selection:
        if run.get("run"):
            db.execute(
                "INSERT OR REPLACE INTO runs VALUES (?, ?, ?, ?, ?, ?, ?)",
                (event_id, run["run"], run.get("status") or None, written, None, sha, now),
            )
    failures = []
    for extractor in registry.CMT_EXTRACTORS:
        try:
            extractor(db, event_id, event_dir)
        except Exception:  # noqa: BLE001 - one extractor's bug must not lose the event
            failures.append(getattr(extractor, "__qualname__", str(extractor)))
            _log(f"{event_id}: extractor {failures[-1]} failed:\n{traceback.format_exc()}")
    db.commit()
    statuses = ", ".join(f"{r['run']} {r.get('status')}" for r in selection if r.get("run"))
    _log(f"{event_id}: {statuses}; computed {computed_at}, applied {applied}; {len(failures)} extractor failure(s)")
    # After the extractors, which clear every cmt.* metric of the event.
    refresh_geonet(config, db, event_id)
    return True


def refresh_geonet(config: Config, db: sqlite3.Connection, event_id: str) -> bool:
    """Fetch and store GeoNet's current origin of an event (``auto_scan.cmt.geonet``).

    Parameters
    ----------
    config : Config
        The settings.
    db : sqlite3.Connection
        The CMT database; committed when the origin is stored.
    event_id : str
        The event.

    Returns
    -------
    bool
        Whether an origin was stored. A failed fetch, or an event GeoNet does not
        know, is logged and leaves the stored metrics as they were.
    """
    try:
        origin = geonet.fetch_origin(config, event_id)
    except Exception:  # noqa: BLE001 - GeoNet being down must not lose the event or stop the scan
        _log(f"{event_id}: fetching GeoNet's origin failed:\n{traceback.format_exc()}")
        return False
    if origin is None:
        _log(f"{event_id}: GeoNet has no such event")
        return False
    geonet.store_origin(db, event_id, origin, _now())
    db.commit()
    _log(f"{event_id}: GeoNet now M {origin.magnitude}, depth {origin.depth_km} km, quality {origin.quality}")
    return True


def geonet_due(db: sqlite3.Connection, now: dt.datetime | None = None) -> list[str]:
    """The stored events whose GeoNet origin should be fetched again.

    Due: GeoNet's origin was never stored (an event ingested before the review
    fetched it, or whose fetch failed), or its stored quality is not ``best`` and
    the earthquake is under ``GEONET_REFRESH_DAYS`` old.

    Parameters
    ----------
    db : sqlite3.Connection
        The CMT database.
    now : datetime, optional
        The current time, by default now.

    Returns
    -------
    list of str
        Event ids, oldest origin first.
    """
    now = now or dt.datetime.now(dt.UTC)
    due = []
    for row in db.execute("SELECT event_id, origin_time FROM events ORDER BY origin_time, event_id"):
        detail = geonet.stored_detail(db, row["event_id"])
        if detail is None:
            due.append(row["event_id"])
            continue
        if detail.get("quality") == "best":
            continue
        origin = geonet.parse_time(detail.get("time") or row["origin_time"])
        if origin is not None and now - origin < dt.timedelta(days=GEONET_REFRESH_DAYS):
            due.append(row["event_id"])
    return due


def new_postings(db: sqlite3.Connection, listed: list[source.CmtEvent], since: str) -> list[source.CmtEvent]:
    """The listed events to ingest: posted after ``since``, or re-applied since ingested.

    Parameters
    ----------
    db : sqlite3.Connection
        The CMT database.
    listed : list of source.CmtEvent
        SeismicNow's listing.
    since : str
        The watermark, ISO 8601 UTC.

    Returns
    -------
    list of source.CmtEvent
        The events to ingest, oldest posting first.
    """
    chosen = []
    for event in listed:
        if not event.applied_at:
            continue
        seen = _meta(db, f"cmt_applied:{event.event_id}")
        if seen is None:
            if event.applied_at > since:
                chosen.append(event)
        elif seen != event.applied_at:
            chosen.append(event)
    return sorted(chosen, key=lambda event: event.applied_at or "")


def collect(config: Config, db: sqlite3.Connection, events: list[str] | None = None, force: bool = False) -> None:
    """Ingest new CMT postings, or the events named; refresh GeoNet's origins when none are.

    Parameters
    ----------
    config : Config
        The settings.
    db : sqlite3.Connection
        The CMT database; committed after each event.
    events : list of str, optional
        Only these event ids, whatever their age. Each is ingested unless its
        ``cmt_applied_at`` is unchanged since it was (or ``force``).
    force : bool, optional
        Re-ingest named events even when unchanged.
    """
    registry.load_cmt_plugins()
    if events:
        for event_id in dict.fromkeys(events):
            try:
                listed = source.find_event(config, event_id)
                seen = _meta(db, f"cmt_applied:{event_id}")
                known = db.execute("SELECT 1 FROM runs WHERE event_id = ?", (event_id,)).fetchone() is not None
                if not force and known and listed is not None and seen == (listed.applied_at or ""):
                    _log(f"{event_id}: unchanged since scanned (use --force to redo)")
                    continue
                ingest(config, db, event_id, listed)
            except Exception:  # noqa: BLE001 - one event's bad download must not stop the others
                db.rollback()
                _log(f"{event_id} failed:\n{traceback.format_exc()}")
        return
    since = _meta(db, WATERMARK)
    if since is None:
        _set_meta(db, WATERMARK, _now())
        db.commit()
        _log(f"first run: reviewing CMTs posted from now ({_meta(db, WATERMARK)}); name older events to review them")
        return
    ingested: set[str] = set()
    try:
        listed = source.list_cmt_events(config)
    except Exception:  # noqa: BLE001 - SeismicNow being down must not stop the verify and push after
        _log(f"listing SeismicNow's CMTs failed:\n{traceback.format_exc()}")
        listed = []
    chosen = new_postings(db, listed, since)
    _log(f"{len(listed)} listed CMT event(s), {len(chosen)} new or re-run since scanned")
    for event in chosen:
        try:
            ingest(config, db, event.event_id, event)
            ingested.add(event.event_id)
        except Exception:  # noqa: BLE001
            db.rollback()
            _log(f"{event.event_id} failed:\n{traceback.format_exc()}")
    due = [event_id for event_id in geonet_due(db) if event_id not in ingested]
    if due:
        _log(f"refreshing GeoNet's origin of {len(due)} event(s)")
    for event_id in due:
        refresh_geonet(config, db, event_id)
