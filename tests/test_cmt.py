"""Tests of the CMT review: extraction from a synthetic SeismicNow download, GeoNet's
current origin, the two checks (magnitude and centroid wildly unlike GeoNet's), retiring
the old checks' findings, and which events the collector takes. No network: GeoNet and
SeismicNow are stubbed.

The fixture mirrors the layout of SeismicNow's ``cmt_results?scope=all`` zip for
2026p866048, cut down to the columns the extractor reads.
"""

import csv
import json
import math
import sqlite3
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from auto_scan import cli, engine, issues, publish, registry
from auto_scan.cmt import checks, collect, extract, geonet, source
from auto_scan.config import Config
from auto_scan.db import connect, set_metric

EVENT = "2026p866048"
# 2026p866048's all_stations tensor (N.m, USE): a strike-slip with ISO -10 %.
TENSOR = {
    "Mrr": 4350972039766950.5,
    "Mtt": 5061798033714388.0,
    "Mpp": -1.456451647015713e16,
    "Mrt": -1695745400012436.5,
    "Mrp": 4958711128514116.0,
    "Mtp": -5740849472565725.0,
}


def tensor_matrix(values: dict[str, float]) -> np.ndarray:
    return np.array(
        [
            [values["Mrr"], values["Mrt"], values["Mrp"]],
            [values["Mrt"], values["Mtt"], values["Mtp"]],
            [values["Mrp"], values["Mtp"], values["Mpp"]],
        ]
    )


def deviatoric(values: dict[str, float]) -> dict[str, float]:
    iso = (values["Mrr"] + values["Mtt"] + values["Mpp"]) / 3
    return {**values, "Mrr": values["Mrr"] - iso, "Mtt": values["Mtt"] - iso, "Mpp": values["Mpp"] - iso}


def write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def summary_row(
    values: dict[str, float], *, m0_scale: float = 1.0, mw_constant: float = 9.05, iso_offset: float = 0.0
) -> dict[str, Any]:
    """A solution_summary.csv row consistent with the tensor, unless a bug is planted."""
    matrix = tensor_matrix(values)
    m0 = extract.scalar_moment(matrix) * m0_scale
    return {
        "variance_reduction": 0.55,
        "condition_number": 1.9,
        **values,
        "M0_Nm": m0,
        "Mw": (math.log10(m0) - mw_constant) / 1.5,
        "DC_percent": 35.0,
        "CLVD_percent": -55.0,
        "ISO_percent": extract.iso_percent(matrix) + iso_offset,
    }


def write_run(root: Path, run: str, values: dict[str, float], stations: list[str], **bugs: Any) -> dict[str, Any]:
    """One run's results directory; returns its summary row."""
    summary = summary_row(values, **bugs)
    results = root / run / "results"
    write_csv(results / "solution_summary.csv", [summary])
    write_csv(
        results / "centroid_location.csv",
        [
            {
                "centroid_depth_km": 10.0,
                "centroid_time_shift_s": 1.02,
                "on_grid_edge": False,
                "on_horizontal_boundary": False,
                "on_depth_floor": False,
                "on_depth_ceiling": False,
            }
        ],
    )
    write_csv(results / "grid_edge_diagnostic.csv", [{"realized_radius_km": 10.1, "centroid_edge_reasons": "[]"}])
    write_csv(
        results / "posterior_diagnostics.csv",
        [
            {
                "posterior_effective_cells": 4.0,
                "posterior_mode_probability": 0.4,
                "posterior_active_boundary_probability": 0.01,
                "uncertainty_scale_mode": "chi2",
                "variance_scale": 1.2,
                "sd_scale": 1.1,
                "reduced_chi_square": 1.3,
                "degrees_of_freedom": 21554,
            }
        ],
    )
    write_csv(
        results / "station_df.csv",
        [
            {"network": "NZ", "station": s, "location": "10", "component": c, "used": True, "variance_reduction": 0.6}
            for s in stations
            for c in "ZNE"
        ],
    )
    write_csv(
        results / "station_jackknife.csv",
        [{"network": "NZ", "station": s, "kagan_angle_deg": 5.0, "delta_Mw": 0.01} for s in stations],
    )
    (root / run / "log.txt").write_text(
        "Mouse detection:\n  INZ HHN: MOUSE detected, ignoring component in inversion\n"
    )
    return summary


def write_download(root: Path, *, dev_tensor: dict[str, float] | None = None, **bugs: Any) -> Path:
    """A clean three-run download, with optional bugs in the all_stations run."""
    stations = ["INZ", "LTZ", "WVZ", "GVZ"]
    all_summary = write_run(root, "all_stations", TENSOR, stations, **bugs)
    write_run(root, "azimuth", TENSOR, stations[:3])
    write_run(root, "drop_outliers_dev", dev_tensor or deviatoric(TENSOR), stations)
    write_csv(
        root / "cmt_selection.csv",
        [
            {
                "run": "all_stations",
                "status": "ok",
                "message": "",
                "deviatoric": False,
                "n_stations": 4,
                "variance_reduction": 0.55,
                "Mw": all_summary["Mw"],
                "selected": True,
            },
            {
                "run": "azimuth",
                "status": "ok",
                "message": "",
                "deviatoric": False,
                "n_stations": 3,
                "variance_reduction": 0.4,
                "Mw": all_summary["Mw"],
                "selected": False,
            },
            {
                "run": "drop_outliers_dev",
                "status": "ok",
                "message": "",
                "deviatoric": True,
                "n_stations": 4,
                "variance_reduction": 0.5,
                "Mw": all_summary["Mw"],
                "selected": False,
            },
        ],
    )
    write_csv(
        root / "cmt_solution.csv",
        [
            {
                "PublicID": EVENT,
                "Mw": round(all_summary["Mw"], 2),
                "Mo": all_summary["M0_Nm"] * 1e7,
                "CD": 10.0,
                "Latitude": -43.03,
                "Longitude": 171.75,
            }
        ],
    )
    write_csv(
        root / "event.csv",
        [
            {
                "evid": EVENT,
                "datetime": "2026-11-17T10:30:48.522607Z",
                "mag": 5.66,
                "mag_type": "ML",
                "mag_orig": 5.33,
                "mag_orig_type": "M",
                "lat": -43.0,
                "lon": 171.7,
                "depth": 8.0,
            }
        ],
    )
    write_csv(
        root / "station_vr.csv",
        [
            {"station_id": f"NZ.{s}.10", "outlier_all_stations": False, "outlier_azimuth": False, "dropped": False}
            for s in stations
        ],
    )
    write_csv(
        root / "timings.csv",
        [
            {"run": "pipeline", "stage": "total", "inclusive_s": 962.8},
            {"run": "pipeline", "stage": "run_all_stations", "inclusive_s": 489.5},
            {"run": "pipeline", "stage": "figures", "inclusive_s": 279.5},
            *[
                {"run": run, "stage": stage, "inclusive_s": seconds}
                for run in ("all_stations", "azimuth", "drop_outliers_dev")
                for stage, seconds in (
                    ("mouse_detection", 90.0),
                    ("process_data", 70.0),
                    ("other", 20.0),
                    ("total", 400.0),
                )
            ],
        ],
    )
    (root / "listing.json").write_text(
        json.dumps(
            {
                "event_id": EVENT,
                "origin_time": "2026-11-17T10:30:48+00:00",
                "computed_at": "2026-11-17T10:58:20+00:00",
                "applied_at": "2026-11-17T10:58:38+00:00",
            }
        )
    )
    return root


def ingested(tmp_path: Path, **kwargs: Any) -> sqlite3.Connection:
    """A CMT database holding one event extracted from a synthetic download."""
    root = write_download(tmp_path / EVENT, **kwargs)
    db = connect(":memory:")
    db.execute(
        "INSERT INTO events (event_id, event_dir, origin_time) VALUES (?, ?, ?)",
        (EVENT, EVENT, "2026-11-17T10:30:48+00:00"),
    )
    for run in ("all_stations", "azimuth", "drop_outliers_dev"):
        db.execute(
            "INSERT INTO runs (event_id, resolution, status, written) VALUES (?, ?, 'ok', ?)",
            (EVENT, run, "2026-11-17T10:58:20+00:00"),
        )
    extract.extract_cmt(db, EVENT, root)
    return db


def failing(db: sqlite3.Connection, check: Any) -> dict[str, list[str]]:
    """The subjects a check fails, with the runs (resolutions) it fails on."""
    out: dict[str, list[str]] = {}
    for evaluation in check(db, EVENT):
        if evaluation.failing:
            out.setdefault(evaluation.subject, []).append(evaluation.resolution)
    return out


def test_kagan_angle_and_scalar_moment() -> None:
    m = tensor_matrix(TENSOR)
    assert extract.kagan_angle(m, m) == pytest.approx(0.0, abs=1e-6)
    assert extract.kagan_angle(m, 3.0 * m) == pytest.approx(0.0, abs=1e-6)
    # A vertical strike-slip turned about its null (vertical) axis: 45 degrees is a
    # 45-degree Kagan angle, 90 swaps P and T (90), 180 is the same mechanism (0).
    strike_slip = np.array([[0.0, 0, 0], [0, 0, 1], [0, 1, 0]])

    def turned(degrees: float) -> np.ndarray:
        c, s = math.cos(math.radians(degrees)), math.sin(math.radians(degrees))
        rotation = np.array([[1, 0, 0], [0, c, -s], [0, s, c]])
        return rotation @ strike_slip @ rotation.T

    assert extract.kagan_angle(strike_slip, turned(45)) == pytest.approx(45.0, abs=1e-6)
    assert extract.kagan_angle(strike_slip, turned(90)) == pytest.approx(90.0, abs=1e-6)
    assert extract.kagan_angle(strike_slip, turned(180)) == pytest.approx(0.0, abs=1e-6)
    assert extract.kagan_angle(strike_slip, -strike_slip) == pytest.approx(90.0, abs=1e-6)
    # 2026p866048's all_stations M0 (README) from its tensor.
    assert extract.scalar_moment(m) == pytest.approx(1.7018155827283576e16, rel=1e-9)
    assert extract.iso_percent(m) == pytest.approx(-10.090686771940554, rel=1e-9)


def test_extract_clean_download(tmp_path: Path) -> None:
    db = ingested(tmp_path)
    value = lambda run, metric: db.execute(
        "SELECT value FROM metrics WHERE event_id = ? AND resolution = ? AND metric = ?", (EVENT, run, metric)
    ).fetchone()[0]
    assert value("all_stations", "cmt.m0_tensor_ratio") == pytest.approx(1.0)
    assert value("all_stations", "cmt.mw_m0_diff") == pytest.approx(0.0, abs=1e-9)
    assert value("drop_outliers_dev", "cmt.iso_percent") == pytest.approx(0.0, abs=1e-6)
    assert value("all_stations", "cmt.selected") == 1
    assert value("azimuth", "cmt.kagan_to_selected_deg") == pytest.approx(0.0, abs=1e-6)
    assert value("all_stations", "cmt.mouse_components") == 1
    assert value("all_stations", "cmt.timing.process_data_s") == 70.0
    assert value("", "cmt.timing.total_s") == 962.8
    assert value("", "cmt.mw_minus_geonet") == pytest.approx(value("all_stations", "cmt.mw") - 5.33)
    assert value("", "cmt.solution_mo_ratio") == pytest.approx(1.0)
    assert value("", "cmt.outlier.drop_mismatches") == 0
    assert value("", "cmt.time_to_solution_s") == pytest.approx(27 * 60 + 32)
    origin = json.loads(
        db.execute("SELECT detail FROM metrics WHERE metric = 'cmt.geonet_magnitude'").fetchone()["detail"]
    )
    assert (origin["latitude"], origin["longitude"], origin["depth_km"]) == (-43.0, 171.7, 8.0)
    # Re-extracting replaces rather than duplicates.
    extract.extract_cmt(db, EVENT, tmp_path / EVENT)
    assert db.execute("SELECT count(*) FROM metrics WHERE metric = 'cmt.vr'").fetchone()[0] == 3


def test_extract_without_selection_writes_nothing(tmp_path: Path) -> None:
    root = tmp_path / EVENT
    root.mkdir()
    (root / "README.txt").write_text("an older layout")
    db = connect(":memory:")
    extract.extract_cmt(db, EVENT, root)
    assert db.execute("SELECT count(*) FROM metrics").fetchone()[0] == 0


def listed(event_id: str, applied: str | None) -> source.CmtEvent:
    return source.CmtEvent(event_id=event_id, origin_time="2026-11-17T10:30:48+00:00", applied_at=applied)


def test_new_postings_after_the_watermark_and_reruns() -> None:
    db = connect(":memory:")
    db.execute("INSERT INTO meta VALUES ('cmt_applied:old', '2026-11-01T00:00:00+00:00')")
    events = [
        listed("new", "2026-11-17T10:58:38+00:00"),
        listed("before", "2026-11-10T00:00:00+00:00"),  # posted before the watermark: backlog, not taken
        listed("old", "2026-11-01T00:00:00+00:00"),  # unchanged since ingested
        listed("never", None),  # selected run, but SeismicNow never applied it
    ]
    since = "2026-11-15T00:00:00+00:00"
    assert [e.event_id for e in collect.new_postings(db, events, since)] == ["new"]
    rerun = [listed("old", "2026-11-18T00:00:00+00:00")]
    assert [e.event_id for e in collect.new_postings(db, rerun, since)] == ["old"]


def fake_download(tmp_path: Path) -> Any:
    def download(config: Config, event_id: str, dest: Path) -> dict[str, str]:
        write_download(dest)
        return {"cmt_solution.csv": "2026-11-17T10:58:20", "cmt_selection.csv": "2026-11-17T11:03:00"}

    return download


def test_first_run_sets_the_watermark_and_takes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = Config(cache_dir=tmp_path)
    db = connect(":memory:")
    monkeypatch.setattr(source, "list_cmt_events", lambda config: pytest.fail("listed on the first run"))
    collect.collect(config, db)
    assert db.execute("SELECT value FROM meta WHERE key = 'cmt_since'").fetchone() is not None
    assert db.execute("SELECT count(*) FROM runs").fetchone()[0] == 0


def test_named_event_is_ingested_whatever_its_age(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = Config(cache_dir=tmp_path)
    db = connect(":memory:")
    monkeypatch.setattr(source, "find_event", lambda config, event_id: listed(event_id, "2026-11-17T10:58:38+00:00"))
    monkeypatch.setattr(source, "download_results", fake_download(tmp_path))
    collect.collect(config, db, events=[EVENT])
    runs = db.execute("SELECT resolution, written FROM runs ORDER BY resolution").fetchall()
    assert [r["resolution"] for r in runs] == ["all_stations", "azimuth", "drop_outliers_dev"]
    assert {r["written"] for r in runs} == {"2026-11-17T10:58:20+00:00"}
    assert db.execute("SELECT count(*) FROM metrics WHERE metric = 'cmt.vr'").fetchone()[0] == 3
    # Unchanged: not downloaded again without --force.
    monkeypatch.setattr(source, "download_results", lambda *a: pytest.fail("downloaded an unchanged event"))
    collect.collect(config, db, events=[EVENT])


def test_rerun_forgets_the_old_rows_but_keeps_findings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = Config(cache_dir=tmp_path)
    db = connect(":memory:")
    monkeypatch.setattr(source, "download_results", fake_download(tmp_path))
    collect.ingest(config, db, EVENT, listed(EVENT, "2026-11-17T10:58:38+00:00"))
    db.execute("INSERT INTO evaluations (check_id, event_id, failing) VALUES ('cmt.x', ?, 1)", (EVENT,))
    db.execute(
        "INSERT INTO findings (check_id, kind, severity, status, title) VALUES ('cmt.x', 'science', 'low', 'open', 't')"
    )
    set_metric(db, EVENT, "all_stations", "cmt.stale", 1.0)
    collect.ingest(config, db, EVENT, listed(EVENT, "2026-11-18T00:00:00+00:00"))
    assert db.execute("SELECT count(*) FROM metrics WHERE metric = 'cmt.stale'").fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM evaluations").fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM findings").fetchone()[0] == 1
    assert (
        db.execute("SELECT value FROM meta WHERE key = ?", (f"cmt_applied:{EVENT}",)).fetchone()[0]
        == "2026-11-18T00:00:00+00:00"
    )


def test_listing_row_parsing() -> None:
    event = source.parse_event(
        {
            "event_id": EVENT,
            "origin_time_iso": "2026-11-17T10:30:48.522607Z",
            "cmt_applied_at": "Tue, 17 Nov 2026 10:58:38 GMT",
            "magnitude": 4.79,
            "depth": 10.0,
            "locality": "15 km south-east of Arthur's Pass",
            "geonet_magnitude": 5.33,
        }
    )
    assert event.applied_at == "2026-11-17T10:58:38+00:00"
    assert event.origin_time == "2026-11-17T10:30:48+00:00"
    assert event.magnitude == 4.79 and event.depth_km == 10.0


def test_cmt_store_has_its_own_name_and_history(tmp_path: Path) -> None:
    db_path = tmp_path / "cmt.db"
    connect(db_path).close()
    calls: list[list[str]] = []

    def runner(args: Any) -> Any:
        calls.append(list(args))
        import subprocess

        return subprocess.CompletedProcess(args, 3 if args[1] == "lsjson" else 0, "", "directory not found")

    publish.push(
        Config(state_url="remote:/state"), db_path, datasette=False, runner=runner, store=publish.CMT_STORE_NAME
    )
    targets = [call[-1] for call in calls if call[1] == "copyto"]
    assert targets[0] == "remote:/state/cmt.db"
    assert targets[1].startswith("remote:/state/history/cmt-")


def test_event_row_keeps_a_listed_zero(tmp_path: Path) -> None:
    root = write_download(tmp_path / EVENT)
    zero = source.CmtEvent(event_id=EVENT, depth_km=0.0, magnitude=4.79)
    row = collect._event_row(EVENT, zero, root)
    assert row["depth_km"] == 0.0  # not cmt_solution.csv's 10.0
    assert collect._event_row(EVENT, None, root)["depth_km"] == 10.0


# GeoNet's answer for 2026p889813 (2026-12-03), as /quake/<id> gives it.
QUAKE = {
    "type": "FeatureCollection",
    "features": [
        {
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [174.967712402, -39.046512604]},
            "properties": {
                "publicID": "2026p889813",
                "time": "2026-11-26T05:32:30.371Z",
                "depth": 212.55484008789062,
                "magnitude": 3.3789493960851495,
                "mmi": -1,
                "locality": "30 km south-west of Taumarunui",
                "quality": "best",
            },
        }
    ],
}
ORIGIN_TIME = "2026-11-17T10:30:48+00:00"


@pytest.fixture(autouse=True)
def no_geonet(monkeypatch: pytest.MonkeyPatch) -> None:
    """GeoNet answers a settled origin matching the fixture's posted solution; never the network."""
    origin = geonet.GeonetOrigin(
        magnitude=4.9, latitude=-43.03, longitude=171.75, depth_km=10.0, quality="best", time=ORIGIN_TIME
    )
    monkeypatch.setattr(geonet, "fetch_origin", lambda config, event_id: origin)


def posted_event(
    db: sqlite3.Connection,
    event_id: str = EVENT,
    *,
    mw: float = 4.8,
    lat: float = -43.03,
    lon: float = 171.75,
    depth: float = 10.0,
    origin_time: str = ORIGIN_TIME,
) -> None:
    """An event row and its cmt.mw: the posted solution."""
    db.execute(
        "INSERT INTO events (event_id, event_dir, origin_time, magnitude, latitude, longitude, depth_km)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (event_id, event_id, origin_time, mw, lat, lon, depth),
    )
    set_metric(db, event_id, "", "cmt.mw", mw)


def geonet_now(
    db: sqlite3.Connection,
    event_id: str = EVENT,
    *,
    magnitude: float = 4.6,
    lat: float = -43.03,
    lon: float = 171.75,
    depth: float = 12.0,
    quality: str = "best",
    time: str = ORIGIN_TIME,
    fetched_at: str = "2026-11-17T11:30:48+00:00",
) -> None:
    """GeoNet's stored current origin of an event."""
    origin = geonet.GeonetOrigin(
        magnitude=magnitude, latitude=lat, longitude=lon, depth_km=depth, quality=quality, time=time
    )
    geonet.store_origin(db, event_id, origin, fetched_at)


def evaluate(db: sqlite3.Connection, event_id: str = EVENT) -> dict[str, Any]:
    """Each check's evaluation of an event, by check id (absent: not evaluated)."""
    return {e.check_id: e for check in (checks.magnitude_wild, checks.centroid_wild) for e in check(db, event_id)}


def test_parse_quake() -> None:
    origin = geonet.parse_quake(QUAKE)
    assert origin == geonet.GeonetOrigin(
        magnitude=3.3789493960851495,
        latitude=-39.046512604,
        longitude=174.967712402,
        depth_km=212.55484008789062,
        quality="best",
        time="2026-11-26T05:32:30.371Z",
        locality="30 km south-west of Taumarunui",
    )
    assert geonet.parse_quake({"type": "FeatureCollection", "features": []}) is None
    assert geonet.parse_quake([]) is None


def test_fetch_origin_asks_for_geojson_version_2(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.undo()  # the real fetch_origin, over a stubbed HTTP GET
    calls: list[tuple[str, str, dict[str, str]]] = []
    answers = iter([(200, json.dumps(QUAKE).encode()), (404, b""), (500, b"")])

    def get(url: str, user_agent: str, headers: dict[str, str] | None = None) -> tuple[int, bytes]:
        calls.append((url, user_agent, headers or {}))
        return next(answers)

    monkeypatch.setattr(geonet._http, "get", get)
    config = Config(geonet_api="https://geonet.test")
    assert geonet.fetch_origin(config, "2026p889813") == geonet.parse_quake(QUAKE)
    url, user_agent, headers = calls[0]
    assert url == "https://geonet.test/quake/2026p889813"
    assert headers == {"Accept": "application/vnd.geo+json;version=2"}
    assert user_agent == config.user_agent and not user_agent.startswith("Python-urllib")
    assert geonet.fetch_origin(config, "2026p000000") is None
    with pytest.raises(RuntimeError):
        geonet.fetch_origin(config, "2026p889813")


def test_geonet_api_is_a_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AUTO_SCAN_GEONET_API", raising=False)
    assert Config().geonet_api == "https://api.geonet.org.nz"
    monkeypatch.setenv("AUTO_SCAN_GEONET_API", "https://geonet.test/")
    assert Config().geonet_api == "https://geonet.test"


def test_only_the_two_checks_are_registered() -> None:
    registry.load_cmt_plugins()
    assert registry.CMT_CHECKS == [checks.magnitude_wild, checks.centroid_wild]


def test_a_close_solution_passes_both() -> None:
    db = connect(":memory:")
    posted_event(db)
    geonet_now(db)
    evaluations = evaluate(db)
    assert set(evaluations) == {"cmt.magnitude_wild", "cmt.centroid_wild"}
    assert not any(e.failing for e in evaluations.values())


@pytest.mark.parametrize(("mw", "fails"), [(5.5, False), (5.7, True), (3.5, False), (3.3, True)])
def test_magnitude_wild(mw: float, fails: bool) -> None:
    db = connect(":memory:")
    posted_event(db, mw=mw)
    geonet_now(db, magnitude=4.5)
    set_metric(db, EVENT, "", "cmt.geonet_magnitude", 4.4, None, {"type": "ML"})
    set_metric(db, EVENT, "all_stations", "cmt.selected", 1.0)
    set_metric(db, EVENT, "all_stations", "cmt.vr", 0.05)  # a poor fit: context, never a criterion
    set_metric(db, EVENT, "all_stations", "cmt.n_stations", 2.0)
    evaluation = evaluate(db)["cmt.magnitude_wild"]
    assert evaluation.failing is fails
    assert evaluation.value == pytest.approx(abs(mw - 4.5)) and evaluation.threshold == 1.0
    assert (evaluation.subject, evaluation.resolution, evaluation.kind, evaluation.severity) == (
        "",
        "",
        "science",
        "high",
    )
    assert evaluation.suspect_sources == [checks.CMT_SOLUTIONS, checks.BAYESISOLA]
    assert "needs review" in evaluation.title and "GeoNet" in evaluation.title
    evidence = evaluation.evidence
    assert evidence["posted"]["mw"] == mw and evidence["geonet_now"]["magnitude"] == 4.5
    assert evidence["geonet_now"]["quality"] == "best" and evidence["geonet_now"]["fetched_at"]
    assert evidence["cmt_input_origin"] == {"magnitude": 4.4, "detail": {"type": "ML"}}
    assert (evidence["selected_run"], evidence["selected_vr"], evidence["selected_n_stations"]) == (
        "all_stations",
        0.05,
        2.0,
    )


def test_magnitude_falls_back_on_the_events_row() -> None:
    db = connect(":memory:")
    posted_event(db, mw=6.0)
    db.execute("DELETE FROM metrics WHERE metric = 'cmt.mw'")
    geonet_now(db, magnitude=4.5)
    assert evaluate(db)["cmt.magnitude_wild"].failing


def test_centroid_wild_by_distance_and_by_depth() -> None:
    db = connect(":memory:")
    # 0.6 degrees of latitude is 67 km.
    posted_event(db, "far", lat=-43.03 + 0.6)
    geonet_now(db, "far")
    posted_event(db, "deep", depth=130.0)
    geonet_now(db, "deep", depth=12.0)
    posted_event(db, "near", lat=-43.03 + 0.4, depth=100.0)  # 44.5 km and 88 km: inside both
    geonet_now(db, "near", depth=12.0)
    far = evaluate(db, "far")["cmt.centroid_wild"]
    assert far.failing and far.value == pytest.approx(66.7 / 50.0, rel=0.01) and far.threshold == 1.0
    assert far.evidence["epicentral_km"] == pytest.approx(66.7, rel=0.01)
    assert "67 km" in far.summary and "depth 10 km" in far.summary
    deep = evaluate(db, "deep")["cmt.centroid_wild"]
    assert deep.failing and deep.value == pytest.approx(1.18)
    assert deep.evidence["depth_difference_km"] == pytest.approx(118.0)
    near = evaluate(db, "near")["cmt.centroid_wild"]
    assert not near.failing and near.value == pytest.approx(0.4 * 111.19 / 50.0, rel=1e-3)


def test_epicentral_km() -> None:
    assert checks.epicentral_km(-41.0, 174.0, -41.0, 174.0) == 0.0
    # One degree of a great circle on the 6371 km sphere.
    assert checks.epicentral_km(0.0, 0.0, 1.0, 0.0) == pytest.approx(111.19, rel=1e-4)


@pytest.mark.parametrize(
    ("quality", "fetched_at", "evaluated"),
    [
        ("best", "2026-11-17T10:40:00+00:00", True),  # reviewed: settled at once
        ("preliminary", "2026-11-17T12:30:48+00:00", False),  # 2 h after the origin
        ("automatic", "2026-11-18T10:31:00+00:00", True),  # just over a day after
        ("deleted", "2026-11-20T00:00:00+00:00", False),
    ],
)
def test_only_settled_origins_are_evaluated(quality: str, fetched_at: str, evaluated: bool) -> None:
    db = connect(":memory:")
    posted_event(db, mw=7.0)
    geonet_now(db, magnitude=4.0, quality=quality, fetched_at=fetched_at)
    assert bool(evaluate(db)) is evaluated


def test_no_geonet_origin_no_evaluation() -> None:
    db = connect(":memory:")
    posted_event(db, mw=7.0)
    assert evaluate(db) == {}


def test_geonet_due() -> None:
    db = connect(":memory:")
    now = geonet.parse_time("2026-11-20T00:00:00+00:00")
    for event_id, origin_time in [
        ("never_fetched_old", "2026-10-01T00:00:00+00:00"),
        ("best_recent", "2026-11-19T00:00:00+00:00"),
        ("preliminary_recent", "2026-11-18T00:00:00+00:00"),
        ("preliminary_old", "2026-11-16T00:00:00+00:00"),
    ]:
        posted_event(db, event_id, origin_time=origin_time)
    geonet_now(db, "best_recent", time="2026-11-19T00:00:00Z")
    geonet_now(db, "preliminary_recent", quality="preliminary", time="2026-11-18T00:00:00Z")
    geonet_now(db, "preliminary_old", quality="automatic", time="2026-11-16T00:00:00Z")
    assert collect.geonet_due(db, now) == ["never_fetched_old", "preliminary_recent"]


def test_ingest_stores_geonet_after_the_extractors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = Config(cache_dir=tmp_path)
    db = connect(":memory:")
    monkeypatch.setattr(source, "download_results", fake_download(tmp_path))
    collect.ingest(config, db, EVENT, listed(EVENT, "2026-11-17T10:58:38+00:00"))
    assert (geonet.stored_detail(db, EVENT) or {}).get("quality") == "best"
    assert db.execute("SELECT value FROM metrics WHERE metric = ?", (geonet.DEPTH_KM,)).fetchone()[0] == 10.0

    def down(config: Config, event_id: str) -> geonet.GeonetOrigin:
        raise OSError("GeoNet is down")

    monkeypatch.setattr(geonet, "fetch_origin", down)
    assert collect.ingest(config, db, EVENT, listed(EVENT, "2026-11-18T00:00:00+00:00"))
    assert db.execute("SELECT count(*) FROM events").fetchone()[0] == 1
    assert db.execute("SELECT count(*) FROM metrics WHERE metric = 'cmt.vr'").fetchone()[0] == 3
    assert geonet.stored_detail(db, EVENT) is None  # wiped with the old CMT; due for the next run
    assert collect.geonet_due(db) == [EVENT]


def test_scheduled_collect_refreshes_unsettled_origins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = Config(cache_dir=tmp_path)
    db = connect(":memory:")
    db.execute("INSERT INTO meta VALUES ('cmt_since', '2026-11-01T00:00:00+00:00')")
    posted_event(db, "a")
    posted_event(db, "b")
    posted_event(db, "settled")
    geonet_now(db, "settled")
    geonet_now(db, "b", magnitude=3.0, quality="preliminary")
    monkeypatch.setattr(collect, "geonet_due", lambda db: ["a", "b"])
    monkeypatch.setattr(source, "list_cmt_events", lambda config: [])
    fetched: list[str] = []

    def fetch(config: Config, event_id: str) -> geonet.GeonetOrigin:
        fetched.append(event_id)
        if event_id == "b":
            raise TimeoutError("GeoNet timed out")
        return geonet.GeonetOrigin(magnitude=4.2, latitude=-43.0, longitude=171.7, depth_km=9.0, quality="best")

    monkeypatch.setattr(geonet, "fetch_origin", fetch)
    collect.collect(config, db)
    assert fetched == ["a", "b"]
    assert (
        db.execute("SELECT value FROM metrics WHERE event_id = 'a' AND metric = ?", (geonet.MAGNITUDE,)).fetchone()[0]
        == 4.2
    )
    # b's failed fetch keeps what was stored.
    assert (geonet.stored_detail(db, "b") or {}).get("quality") == "preliminary"
    assert db.execute("SELECT count(*) FROM events").fetchone()[0] == 3


def add_finding(db: sqlite3.Connection, check_id: str, status: str, url: str | None = None) -> int:
    cursor = db.execute(
        "INSERT INTO findings (check_id, subject, kind, severity, status, title, summary, issue_url)"
        " VALUES (?, '', 'science', 'medium', ?, 't', 'old summary', ?)",
        (check_id, status, url),
    )
    assert cursor.lastrowid is not None
    return cursor.lastrowid


def test_retire_findings_dismisses_every_live_finding_of_a_retired_check() -> None:
    db = connect(":memory:")
    url = "https://github.com/ucgmsim/cmt_solutions/issues/1"
    ids = {
        "filed": add_finding(db, "cmt.verdict", "filed", url),
        "fix_pending": add_finding(db, "cmt.low_variance_reduction", "fix_pending", url),
        "open": add_finding(db, "cmt.perf.slow_pipeline", "open"),
        "verified": add_finding(db, "cmt.posterior_overconfident", "verified"),
        "dismissed": add_finding(db, "cmt.perf.stage_regression", "dismissed"),
        "live": add_finding(db, "cmt.magnitude_wild", "filed", url),
    }
    assert checks.retire_findings(db, now="2026-12-03T00:00:00+00:00") == 3
    status = {
        name: db.execute("SELECT status, summary FROM findings WHERE id = ?", (i,)).fetchone()
        for name, i in ids.items()
    }
    assert {name: row["status"] for name, row in status.items()} == {
        "filed": "dismissed",
        "fix_pending": "dismissed",
        "open": "dismissed",
        "verified": "verified",
        "dismissed": "dismissed",
        "live": "filed",
    }
    assert status["filed"]["summary"] == (
        "old summary\n\nDismissed 2026-12-03T00:00:00+00:00: check retired (the CMT review now flags only"
        " magnitudes and centroids wildly different from GeoNet's)."
    )
    assert status["dismissed"]["summary"] == "old summary"
    assert checks.retire_findings(db) == 0

    # Only the live check's finding is followed on GitHub.
    viewed: list[str] = []

    def runner(args: Any) -> Any:
        import subprocess

        viewed.append(args[3])
        assert args[1:3] == ["issue", "view"], f"gh {args[1:3]} on a retired finding"
        return subprocess.CompletedProcess(args, 0, json.dumps({"state": "OPEN"}), "")

    db.execute("UPDATE findings SET issue_url = ? WHERE id = ?", (url + "0", ids["live"]))
    issues.verify(db, runner=runner)
    assert viewed == [url + "0"]


def test_cli_check_and_verify_retire_old_findings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "cmt.db"
    db = connect(db_path)
    old = add_finding(db, "cmt.verdict", "filed", "https://github.com/ucgmsim/cmt_solutions/issues/1")
    db.commit()
    db.close()
    monkeypatch.setattr(issues, "_run", lambda args: pytest.fail(f"ran {args}"))
    assert cli.main(["--db", str(db_path), "--review", "cmt", "verify"]) == 0
    db = connect(db_path)
    assert db.execute("SELECT status FROM findings WHERE id = ?", (old,)).fetchone()[0] == "dismissed"


def wild_history(db: sqlite3.Connection, n_events: int) -> None:
    """``n_events`` events a day apart, of which only the first is wildly off GeoNet's magnitude."""
    for i in range(n_events):
        event_id = f"2026p{i:06d}"
        origin_time = f"2026-11-{i + 1:02d}T00:00:00+00:00"
        posted_event(db, event_id, mw=6.5 if i == 0 else 4.6, origin_time=origin_time)
        geonet_now(db, event_id, magnitude=4.5, time=origin_time)


def test_any_wild_solution_opens_a_finding_and_keeps_it_open() -> None:
    db = connect(":memory:")
    wild_history(db, 6)
    registry.load_cmt_plugins()
    # The simulations' rule leaves a failure followed by passes alone ...
    engine.run_checks(db, checks=registry.CMT_CHECKS)
    assert db.execute("SELECT count(*) FROM findings").fetchone()[0] == 0
    # ... the CMT review opens one finding for every wild solution, across events.
    engine.run_checks(db, checks=registry.CMT_CHECKS, every_failure=True)
    [finding] = db.execute("SELECT * FROM findings").fetchall()
    assert (finding["check_id"], finding["subject"], finding["status"]) == ("cmt.magnitude_wild", "", "open")
    assert finding["first_event"] == finding["last_event"] == "2026p000000"
    engine.run_checks(db, checks=registry.CMT_CHECKS, every_failure=True)
    assert db.execute("SELECT status FROM findings").fetchone()[0] == "open"  # five passes since: not self-closed


def test_brief_lists_every_failing_solution(tmp_path: Path) -> None:
    db = connect(":memory:")
    wild_history(db, 3)
    for event_id in ("2026p000001", "2026p000002"):
        db.execute("UPDATE metrics SET value = 6.0 WHERE event_id = ? AND metric = 'cmt.mw'", (event_id,))
        db.execute("UPDATE events SET magnitude = 6.0 WHERE event_id = ?", (event_id,))
    registry.load_cmt_plugins()
    engine.run_checks(db, checks=registry.CMT_CHECKS, every_failure=True)
    text = issues.brief(db, max_findings=0, review="cmt", config=Config())
    assert text.count("\n## Finding ") == 1
    for i in range(3):
        assert f"cmt_results?event_id=2026p00000{i}&scope=all" in text
    assert "ucgmsim/cmt_solutions" in text and "AaronJR474/BayesISOLA" in text
    assert "rclone" not in text and "bservation" not in text
