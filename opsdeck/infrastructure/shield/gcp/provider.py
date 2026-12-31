"""ShieldProvider for GCP sources.

Traffic comes from Cloud Monitoring: for each probe of platforms.py, the
window in buckets and, cached, what the same window came to in each earlier
season. A probe whose metric has no series in the project is not read again
until the cache of seasons expires, so a project costs one call per platform
it actually uses. Changes, refused requests and an address's requests come
from the project's Cloud Logging entries, through the reader of the GCP log provider,
and so do the reads of its buckets, from the Data Access audit log.
"""

import threading
from collections.abc import Callable, Collection, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta

from opsdeck.domain.common import utc_now
from opsdeck.domain.errors import ExternalServiceError, ShieldError, ValidationError
from opsdeck.domain.logs import LogQuery, TimeRange
from opsdeck.domain.shield import (
    DirectSample,
    Door,
    Measure,
    Policy,
    ReadSample,
    RefusedSample,
    RequestSample,
    RouteMap,
    SecurityChange,
    ShieldFrame,
    ShieldProvider,
    ShieldWindow,
    Stores,
    Surface,
    SurfaceRole,
    SurfaceTraffic,
)
from opsdeck.domain.sources import Source, SourceCheck
from opsdeck.infrastructure.logs.gcp.expression import PROJECT_REFERENCE, logs_explorer_url
from opsdeck.infrastructure.shield.gcp.changes import changes_filter, parse_changes
from opsdeck.infrastructure.shield.gcp.doors import ServiceAdminClient, read_doors, read_stores
from opsdeck.infrastructure.shield.gcp.metrics import MonitoringClient, label, points, values
from opsdeck.infrastructure.shield.gcp.platforms import PROBES, Probe
from opsdeck.infrastructure.shield.gcp.policies import read_policies
from opsdeck.infrastructure.shield.gcp.reads import parse_reads, read_log, reads_filter
from opsdeck.infrastructure.shield.gcp.refused import (
    address_filter,
    block_command,
    database_clause,
    direct_filter,
    logins_filter,
    parse_logins,
    parse_requests,
    requests_filter,
    surface_clause,
    surface_filter,
)
from opsdeck.infrastructure.shield.gcp.routes import read_routes

MAX_CHANGES = 300
SIZE_METRIC = "storage.googleapis.com/storage/total_bytes"
SIZE_GROUP = ("resource.label.bucket_name", "resource.label.project_id")
SIZE_SPAN = timedelta(days=2)  # the metric is written about once a day
MAX_LOGINS = 500
CHECK_SPAN = timedelta(minutes=10)  # what a check reads: enough to be refused

type _Seasons = dict[Surface, dict[Measure, dict[int, float]]]  # value by how many seasons ago


@dataclass(frozen=True)
class _Usual:
    """What a project's surfaces came to in the earlier seasons of a window."""

    end: datetime  # the frame these seasons were read for
    seasons: _Seasons
    metrics: frozenset[str]  # the metrics that had series: the platforms in use


def seasons_ttl(window: ShieldWindow) -> timedelta:
    """How long the earlier seasons of a window stay good: they end a day or a
    week before the frame, so a frame a few minutes later compares the same."""
    return min(max(window.span / 12, timedelta(minutes=5)), timedelta(hours=1))


class GcpShieldProvider(ShieldProvider):
    def __init__(
        self,
        metrics: MonitoringClient,
        read_entries: Callable[[Source, str, int], list[dict]],
        probes: tuple[Probe, ...] = PROBES,
        workers: int = 6,
        admin: ServiceAdminClient | None = None,
    ):
        self._metrics = metrics
        self._read_entries = read_entries
        self._admin = admin
        self._probes = probes
        self._workers = workers
        self._usual: dict[tuple[str, ShieldWindow], _Usual] = {}
        self._lock = threading.Lock()

    # ----- whether a source can be read --------------------------------------

    def check(self, source: Source) -> SourceCheck:
        """One read of one metric: without the metrics the shield shows
        nothing. Then, side by side, one small read of each thing it shows
        around the traffic, with a note for those the credentials may not read."""
        project = source.config["project"]
        if not PROJECT_REFERENCE.match(project):
            return SourceCheck(ok=False, message=f"'{project}' is not a Google Cloud project ID.")
        end = utc_now().replace(second=0, microsecond=0)
        probe = self._probes[0]
        try:
            self._metrics.time_series(
                project, probe.metric, probe.group_by, end - CHECK_SPAN, end, CHECK_SPAN, _is_peak(probe)
            )
        except ShieldError as error:
            return SourceCheck(ok=False, message=str(error))
        with ThreadPoolExecutor(max_workers=2) as pool:
            refusals = pool.submit(self._admin.refusals, project) if self._admin else None
            readers = pool.submit(self._readers_note, source, end)
            notes = [*(refusals.result() if refusals else ()), readers.result()]
        return SourceCheck(ok=True, notes=tuple(note for note in notes if note))

    def _readers_note(self, source: Source, end: datetime) -> str:
        """Whether who reads the buckets can be read: that log is private."""
        try:
            self._read_entries(source, reads_filter(source.config["project"], end - CHECK_SPAN, end), 1)
        except ExternalServiceError as error:
            if str(error).startswith("No permission"):
                return "Who reads the buckets cannot be read: grant roles/logging.privateLogViewer"
        return ""

    # ----- traffic -----------------------------------------------------------

    def traffic(self, source: Source, frame: ShieldFrame) -> list[SurfaceTraffic]:
        project = source.config["project"]
        usual = self._seasons(project, frame)
        probes = [probe for probe in self._probes if probe.metric in usual.metrics]
        window = frame.window
        series: dict[Surface, dict[Measure, list[float]]] = {surface: {} for surface in usual.seasons}

        def read(probe: Probe) -> list[dict]:
            return self._metrics.time_series(
                project, probe.metric, probe.group_by, frame.start, frame.end, window.bucket, _is_peak(probe)
            )

        for probe, found in zip(probes, self._all(read, probes), strict=True):
            for item in found:
                surface, measure = _reading(probe, item, project)
                if surface is None:
                    continue
                buckets = series.setdefault(surface, {}).setdefault(measure, [0.0] * window.buckets)
                for ago, value in points(item, frame.end, window.bucket).items():
                    if ago < window.buckets:
                        buckets[window.buckets - 1 - ago] += value
        # a surface is drawn in every measure its platform reports, even at zero
        for probe in probes:
            for surface in series:
                if surface.platform == probe.platform:
                    for measure in _measures(probe):
                        series[surface].setdefault(measure, [0.0] * window.buckets)
        return [
            SurfaceTraffic(
                surface,
                {measure: tuple(values) for measure, values in measures.items()},
                *_history(usual.seasons.get(surface, {}), measures),
            )
            for surface, measures in sorted(series.items(), key=lambda pair: _order(pair[0]))
        ]

    def _seasons(self, project: str, frame: ShieldFrame) -> _Usual:
        window = frame.window
        key = (project, window)
        with self._lock:
            cached = self._usual.get(key)
        if cached is not None and timedelta(0) <= frame.end - cached.end < seasons_ttl(window):
            return cached
        start = frame.end - window.season * window.seasons - window.span
        step = round(window.season / window.span)  # periods between one season and the next

        def read(probe: Probe) -> list[dict]:
            return self._metrics.time_series(
                project, probe.metric, probe.group_by, start, frame.end, window.span, _is_peak(probe)
            )

        seasons: _Seasons = {}
        metrics = set()
        for probe, found in zip(self._probes, self._all(read, self._probes), strict=True):
            for item in found:
                surface, measure = _reading(probe, item, project)
                if surface is None:
                    continue
                metrics.add(probe.metric)
                values = seasons.setdefault(surface, {}).setdefault(measure, {})
                for ago, value in points(item, frame.end, window.span).items():
                    if ago and ago % step == 0 and ago // step <= window.seasons:
                        values[ago // step] = values.get(ago // step, 0.0) + value
        usual = _Usual(frame.end, seasons, frozenset(metrics))
        with self._lock:
            self._usual[key] = usual
        return usual

    def _all(self, read: Callable[[Probe], list[dict]], probes) -> list[list[dict]]:
        """Every probe's answer, read side by side; the first failure is raised."""
        if not probes:
            return []
        with ThreadPoolExecutor(max_workers=min(self._workers, len(probes))) as pool:
            return list(pool.map(read, probes))

    # ----- changes and the refused ---------------------------------------------

    def changes(self, source: Source, start: datetime, end: datetime) -> list[SecurityChange]:
        filter_ = changes_filter(source.config["project"], start, end)
        return parse_changes(self._read_entries(source, filter_, MAX_CHANGES), start, end)

    def refused(self, source: Source, start: datetime, end: datetime, limit: int) -> RefusedSample:
        project = source.config["project"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            requests = pool.submit(self._read_entries, source, requests_filter(project, start, end), limit)
            logins = pool.submit(self._read_entries, source, logins_filter(start, end), MAX_LOGINS)
            items = requests.result()
            return RefusedSample(
                requests=tuple(parse_requests(items)),
                logins=tuple(parse_logins(logins.result())),
                capped=len(items) >= limit,
            )

    def requests_from(
        self, source: Source, address: str, start: datetime, end: datetime, limit: int
    ) -> RequestSample:
        filter_ = address_filter(source.config["project"], address, start, end)
        items = self._read_entries(source, filter_, limit)
        return RequestSample(tuple(parse_requests(items)), capped=len(items) >= limit)

    def requests_of(
        self,
        source: Source,
        surface: Surface,
        measure: Measure | None,
        start: datetime,
        end: datetime,
        limit: int,
    ) -> RequestSample:
        filter_ = surface_filter(source.config["project"], self._logged(surface), measure, start, end)
        items = self._read_entries(source, filter_, limit)
        return RequestSample(tuple(parse_requests(items)), capped=len(items) >= limit)

    def requests_url(
        self, source: Source, surface: Surface, measure: Measure | None, start: datetime, end: datetime
    ) -> str:
        project = surface.scope or source.config["project"]  # a surface writes its logs where it lives
        if surface.role is SurfaceRole.DATABASE:
            clause = database_clause(project, surface)
        else:
            clause = surface_clause(project, self._logged(surface), measure)
        return logs_explorer_url(project, LogQuery(expression=clause, time_range=TimeRange(start, end)))

    def _logged(self, surface: Surface) -> Surface:
        """The surface, when its requests can be told apart in the logs: one
        called by a probe's stand-in name has no name to look for."""
        if any(
            probe.platform == surface.platform and probe.unnamed == surface.name for probe in self._probes
        ):
            raise ValidationError(
                f"'{surface.name}' stands for a {surface.platform.replace('_', ' ')} without a name "
                "(the platform runs it, in front of a domain mapped straight to a service): "
                "its requests cannot be told apart in the logs"
            )
        return surface

    def doors(self, source: Source, surfaces: Sequence[Surface]) -> list[Door]:
        if self._admin is None:
            return [Door(surface) for surface in surfaces]
        return read_doors(self._admin, source.config["project"], surfaces, self._workers)

    def policies(self, source: Source, surfaces: Sequence[Surface]) -> list[Policy]:
        if self._admin is None:
            return [Policy(surface, problem="The admin APIs are not read.") for surface in surfaces]
        return read_policies(self._admin, source.config["project"], surfaces)

    def stores(self, source: Source) -> Stores:
        if self._admin is None:
            return Stores()
        project = source.config["project"]
        return read_stores(self._admin, project, self._sizes(project))

    def _sizes(self, project: str) -> dict[str, float]:
        """What each bucket of the project holds, in bytes, by name: the
        highest of the last two days, since the metric is written once a day.
        Empty when the metrics cannot be read: the sizes only help to rank."""
        end = utc_now().replace(second=0, microsecond=0)
        try:
            found = self._metrics.time_series(
                project, SIZE_METRIC, SIZE_GROUP, end - SIZE_SPAN, end, SIZE_SPAN, peak=True
            )
        except ShieldError:
            return {}
        sizes: dict[str, float] = {}
        for item in found:
            name = label(item, "resource.label.bucket_name")
            owner = label(item, "resource.label.project_id")
            if not name or (owner and owner != project):
                continue  # a metrics scope also answers for its other projects
            written = values(item)
            if written:
                sizes[name] = sizes.get(name, 0.0) + max(written)
        return sizes

    def reads(
        self,
        source: Source,
        start: datetime,
        end: datetime,
        limit: int,
        readers: Collection[str] = (),
        keys: Collection[str] = (),
    ) -> ReadSample:
        project = source.config["project"]
        known = any(readers)
        with ThreadPoolExecutor(max_workers=3) as pool:
            audit = pool.submit(self._audit_policy, project)
            newest = pool.submit(self._read_entries, source, reads_filter(project, start, end), limit)
            others = (
                pool.submit(
                    self._read_entries, source, reads_filter(project, start, end, readers, keys), limit
                )
                if known
                else None
            )
            policy, unread = audit.result()
            try:
                items = newest.result()
                strangers = others.result() if others else items
            except ExternalServiceError as error:
                return ReadSample(log=read_log(project, policy, False, unread), problem=_reads_problem(error))
        return ReadSample(
            reads=tuple(parse_reads(items)),
            capped=len(items) >= limit,
            strangers=tuple(parse_reads(strangers)),
            strangers_capped=len(strangers) >= limit,
            log=read_log(project, policy, bool(items or strangers), unread),
        )

    def _audit_policy(self, project: str) -> tuple[dict | None, str]:
        """The project's IAM policy, or why it could not be read."""
        if self._admin is None:
            return None, "the admin APIs are not read"
        try:
            return self._admin.project_policy(project), ""
        except ShieldError as error:
            return None, str(error)

    def routes(self, source: Source, surfaces: Sequence[Surface]) -> RouteMap:
        if self._admin is None:
            return RouteMap()
        return read_routes(self._admin, source.config["project"], surfaces, self._workers)

    def direct(self, source: Source, start: datetime, end: datetime, limit: int) -> DirectSample:
        project = source.config["project"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            reads = [
                pool.submit(self._read_entries, source, direct_filter(project, start, end, callers), limit)
                for callers in (False, True)
            ]
            outside, calls = (read.result() for read in reads)
        # the parser has the last word on what is direct and who is a caller
        found = [request for request in parse_requests([*outside, *calls]) if request.direct]
        return DirectSample(
            requests=tuple(request for request in found if not request.caller),
            capped=len(outside) >= limit,
            calls=tuple(request for request in found if request.caller),
            calls_capped=len(calls) >= limit,
        )

    def block_command(self, source: Source, address: str, policy: str) -> str:
        return block_command(source.config["project"], policy, address, f"{utc_now():%Y-%m-%d}")


def _reads_problem(error: ExternalServiceError) -> str:
    """Data Access logs are private: reading them takes more than the logs viewer."""
    text = str(error)
    if text.startswith("No permission"):
        return (
            "No permission to read the Data Access audit logs: grant roles/logging.privateLogViewer"
            " on the project to the account behind the credentials."
        )
    return text


def _is_peak(probe: Probe) -> bool:
    return any(measure.is_peak for measure in _measures(probe))


def _measures(probe: Probe) -> tuple[Measure, ...]:
    """The measures a probe can report (its split label's possible outcomes)."""
    outcomes = ("200", "404", "500", "true", "false") if probe.split_label else ("",)
    return tuple(dict.fromkeys(probe.measure(outcome) for outcome in outcomes))


def _reading(probe: Probe, series: dict, project: str) -> tuple[Surface | None, Measure]:
    name = probe.name(label(series, f"resource.label.{probe.name_label}")) or probe.unnamed
    split = label(series, f"metric.label.{probe.split_label}") if probe.split_label else ""
    measure = probe.measure(split)
    return (Surface(probe.role, probe.platform, name, _scope(series, project)) if name else None), measure


def _scope(series: dict, project: str) -> str:
    """The surface's own project when it is not the source's: a project that
    hosts a metrics scope answers with the series of every project it
    monitors. A source set up by project number cannot be compared with the
    IDs the series carry, so its surfaces are all taken as its own."""
    owner = label(series, "resource.label.project_id")
    return owner if owner and owner != project and not project.isdigit() else ""


def _history(
    seasons: dict[Measure, dict[int, float]], measures
) -> tuple[dict[Measure, tuple[float, ...]], tuple[int, ...]]:
    """Per measure, the earlier seasons the surface existed in, the latest
    first, and how many seasons ago each was. A season counts when any
    measure reported in it: a service that answered requests but refused none
    had zero refused, while one that did not exist yet says nothing about what
    is usual."""
    present = tuple(sorted({ago for values in seasons.values() for ago in values}))
    history = {
        measure: tuple(seasons.get(measure, {}).get(ago, 0.0) for ago in present) for measure in measures
    }
    return history, present


_ROLE_ORDER = {role: index for index, role in enumerate(("protection", "gateway", "service", "database"))}


def _order(surface: Surface) -> tuple:
    return (_ROLE_ORDER.get(surface.role.value, 9), surface.scope, surface.platform, surface.name.casefold())
