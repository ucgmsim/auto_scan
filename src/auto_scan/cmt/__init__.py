"""The CMT review: every automatic CMT inversion SeismicNow posts, checked like a simulation.

SeismicNow (the NZGMDB pipeline) runs ``cmt_solutions``' ``auto_cmt``, which runs
BayesISOLA's 1-D centroid moment tensor inversion three times an event
(``all_stations``, ``azimuth``, ``drop_outliers_dev``), picks a main solution and
posts it. This package flags a posted solution only when its magnitude or its
centroid looks massively wrong: wildly different from GeoNet's current origin.
GeoNet is not a reference, so such a difference asks for a review of the solution
(the triage reads the download and decides which side is wrong), nothing more.
Findings follow the same lifecycle and triage as the simulations', in the review's
own database, ``cmt.db`` (the same schema as ``scan.db``):

==================== ================================================================
table                holds, for the CMT review
==================== ================================================================
events               one row an event with a CMT: origin time, the main solution's Mw
                     and centroid, ``event_dir`` = the event id (its cache directory)
runs                 one row a CMT run: ``resolution`` is the run's name
                     (``all_stations``, ...), ``status`` its status (``ok`` or the
                     failure), ``written`` when SeismicNow applied the solution
                     (``cmt_applied_at``): what orders events as runs of the code
metrics              ``cmt.*``; ``resolution`` is the run, or ``''`` for the event
                     (``cmt.geonet_now.*``: GeoNet's current origin)
evaluations          as for the simulations; check ids start ``cmt.``
findings             as for the simulations
run_sources          empty: SeismicNow's results record no code versions
==================== ================================================================

Modules: ``source`` (SeismicNow's listing and download), ``geonet`` (GeoNet's
current origin of an event), ``collect`` (which events to ingest, and refreshing
GeoNet's origins), ``extract`` (the metrics, kept for the dashboard), ``checks``
(``cmt.magnitude_wild`` and ``cmt.centroid_wild``, and retiring the findings of
checks no longer run).
"""
