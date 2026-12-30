"""Use cases of the alerts context: what is firing in each source, what its
policies did over a window, one incident with what its policy says to do
about it, and what the logs say around it."""

import threading
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta

from opsdeck.domain.alerts import (
    AlertPolicy,
    AlertProvider,
    AlertWindow,
    Condition,
    Incident,
    Incidents,
    LogEvidence,
    alert_window,
)
from opsdeck.domain.alerts_rules import (
    PolicyActivity,
    PolicyBrief,
    PolicyCount,
    activity,
    evidence_span,
    open_now,
    policy_count,
    roster,
)
from opsdeck.domain.common import utc_now
from opsdeck.domain.errors import DomainError, ExternalServiceError, NotFoundError, ValidationError
from opsdeck.domain.logs import LogEntry, LogProvider, LogQuery, TimeRange
from opsdeck.domain.sources import Feature, Source, SourceKind, SourceRepository


@dataclass(frozen=True)
class AlertsOverview:
    """A source's alerting over [start, end): what is open now, the most
    urgent first and however old, and what each policy did in the window.
    `policies` counts how the policies are set up, None with the reason in
    `policies_problem` when they could not be read, and `roster` names every
    one of them, whether it fired in the window or not. `capped` says the
    reading was full, so the oldest incidents of the window are missing."""

    source: Source
    window: AlertWindow
    start: datetime
    end: datetime
    open: tuple[Incident, ...] = ()
    activity: tuple[PolicyActivity, ...] = ()
    policies: PolicyCount | None = None
    roster: tuple[PolicyBrief, ...] = ()
    policies_problem: str = ""
    capped: bool = False


@dataclass(frozen=True)
class IncidentReport:
    """One incident with what is known around it: its policy as it is set up
    (None when the policies could not be read, or the policy is gone), the
    condition that fired when that can be told, the policy's guide filled for
    this incident and how many times the policy fired in the window."""

    incident: Incident
    policy: AlertPolicy | None = None
    condition: Condition | None = None
    guide: str = ""
    fired: int = 1
    policies_problem: str = ""


@dataclass(frozen=True)
class IncidentLogs:
    """What the logs say around an incident of `source`, over [start, end):
    the newest `entries` of its `evidence`, `capped` when there were more
    than were read, and the same query in the provider's console. `evidence`
    is None when nothing tells which entries are about the incident, and
    `problem` says why they could not be read. `logs_source_id` is the source
    of the evidence's place that the Logs tab reads, "" when there is none
    (the place is not a source, or its logs are turned off): the entries are
    read all the same, but cannot be opened there."""

    source: Source
    incident: Incident
    start: datetime
    end: datetime
    evidence: LogEvidence | None = None
    expression: str = ""  # the evidence's, with its severity bands spelled out
    entries: tuple[LogEntry, ...] = ()
    capped: bool = False
    console_url: str = ""
    logs_source_id: str = ""
    problem: str = ""

    @property
    def place(self) -> Mapping[str, str]:
        """Where the entries were read when that is not the incident's own
        source, as a source's configuration; empty when it is."""
        if self.evidence is None or self.evidence.source.config == self.source.config:
            return {}
        return self.evidence.source.config


@dataclass(frozen=True)
class AlertsStanding:
    """What is open in a source right now, the most urgent first, or why it
    could not be read."""

    source_id: str
    open: tuple[Incident, ...] = ()
    problem: str = ""


def _place(source: Source) -> tuple[str, tuple]:
    """What a kept reading belongs to: the source as it is configured. A
    source whose configuration was edited is another place to read, and what
    was read from the old one must not answer for it."""
    return source.id, tuple(sorted(source.config.items()))


class AlertService:
    """Reads through the provider of the source's kind.

    A reading of the incidents is kept for `min_interval`, so the tab, its
    auto refresh and the badge share one read of a source; the policies
    change rarely and are kept for `policies_interval`. Readings are kept per
    source as it is configured (`_place`). The logs around an incident are
    read through `log_providers`, the LogProvider of each kind, and never
    kept: they are asked for one incident at a time, by whoever opens it.
    """

    def __init__(
        self,
        providers: Mapping[SourceKind, AlertProvider],
        sources: SourceRepository,
        clock: Callable[[], datetime] = utc_now,
        min_interval: timedelta = timedelta(seconds=60),
        policies_interval: timedelta = timedelta(minutes=10),
        incidents_limit: int = 1000,
        workers: int = 4,
        log_providers: Mapping[SourceKind, LogProvider] | None = None,
        logs_limit: int = 30,
    ):
        self._providers = providers
        self._log_providers = log_providers or {}
        self._logs_limit = logs_limit
        self._sources = sources
        self._clock = clock
        self._min_interval = min_interval
        self._policies_interval = policies_interval
        self._incidents_limit = incidents_limit
        self._workers = workers
        self._kept: dict[tuple, tuple[datetime, object]] = {}
        self._reading: dict[tuple, threading.Lock] = {}
        self._lock = threading.Lock()

    def overview(self, source_id: str, window: AlertWindow | str) -> AlertsOverview:
        source, provider = self._source(source_id)
        chosen = alert_window(window)
        with ThreadPoolExecutor(max_workers=2) as pool:
            asked = pool.submit(self._policies, source, provider)
            read_at, found = self._incidents(source, provider, chosen)
            policies, problem = asked.result()
        start = read_at - chosen.span
        return AlertsOverview(
            source=source,
            window=chosen,
            start=start,
            end=read_at,
            open=tuple(open_now(found.incidents)),
            activity=tuple(activity(found.incidents, start, read_at)),
            policies=None if problem else policy_count(policies),
            roster=tuple(roster(policies)),
            policies_problem=problem,
            capped=found.capped,
        )

    def incident(self, source_id: str, incident_id: str, window: AlertWindow | str) -> IncidentReport:
        """One incident of the window's reading (or open now), with its
        policy's guide. An incident closed before the window is a 404."""
        source, provider = self._source(source_id)
        incident, found = self._incident(source, provider, incident_id, window)
        fired = sum(1 for item in found.incidents if item.policy_id == incident.policy_id)
        policies, problem = self._policies(source, provider)
        policy = next((item for item in policies if item.id == incident.policy_id), None)
        if policy is None:
            return IncidentReport(incident, fired=fired, policies_problem=problem)
        return IncidentReport(
            incident=incident,
            policy=policy,
            condition=policy.fired(incident),
            guide=provider.guide(policy, incident) if policy.guide else "",
            fired=fired,
        )

    def logs(self, source_id: str, incident_id: str, window: AlertWindow | str) -> IncidentLogs:
        """What the logs say around one incident of the window's reading: the
        newest entries of its evidence, over the stretch `evidence_span`
        gives. Logs that cannot be read are a `problem` in the answer, which
        still says what was asked and where to look for it; so is a policy
        that could not be read, whose incident is told by its resource alone."""
        source, provider = self._source(source_id)
        incident, _ = self._incident(source, provider, incident_id, window)
        policies, _ = self._policies(source, provider)
        policy = next((item for item in policies if item.id == incident.policy_id), None)
        start, end = evidence_span(incident, policy.fired(incident) if policy else None, self._clock())
        evidence = provider.evidence(source, policy, incident)
        logs = self._log_providers.get(evidence.source.kind) if evidence else None
        if evidence is None or logs is None:
            return IncidentLogs(source, incident, start, end)
        query = LogQuery(
            expression=evidence.expression,
            limit=self._logs_limit,
            time_range=TimeRange(start, end),
            bands=evidence.bands,
        )
        entries: list[LogEntry] = []
        problem = ""
        try:
            entries = logs.query(evidence.source, query)
        except ExternalServiceError as error:
            problem = str(error)
        return IncidentLogs(
            source=source,
            incident=incident,
            start=start,
            end=end,
            evidence=evidence,
            expression=logs.expression(query),
            entries=tuple(entries),
            capped=len(entries) >= self._logs_limit,
            console_url=logs.console_url(evidence.source, query),
            logs_source_id=self._logs_source(evidence.source),
            problem=problem,
        )

    def _logs_source(self, place: Source) -> str:
        """The id of the source at `place` that feeds the logs, "" for none."""
        for source in self._sources.list_all():
            if source.same_place(place.kind, place.config) and source.feeds(Feature.LOGS):
                return source.id
        return ""

    def _incident(
        self, source: Source, provider: AlertProvider, incident_id: str, window: AlertWindow | str
    ) -> tuple[Incident, Incidents]:
        """One incident of the window's reading, and that reading."""
        _, found = self._incidents(source, provider, alert_window(window))
        incident = next((item for item in found.incidents if item.id == incident_id), None)
        if incident is None:
            raise NotFoundError(f"Incident '{incident_id}' is not among the ones of this window")
        return incident, found

    def standing(self) -> list[AlertsStanding]:
        """What is open in every source, for the badge and the notifications.
        A source that cannot be read says why instead of failing the others."""
        sources = self._watched()
        self._forget({_place(source) for source in sources})
        if not sources:
            return []
        with ThreadPoolExecutor(max_workers=min(self._workers, len(sources))) as pool:
            return [found for found in pool.map(self._standing, sources) if found is not None]

    def _standing(self, source: Source) -> AlertsStanding | None:
        """None for a source removed or turned off while the round ran."""
        try:
            _, provider = self._source(source.id)
            _, found = self._incidents(source, provider, AlertWindow.D1)
        except DomainError:
            return None
        except ExternalServiceError as error:
            return AlertsStanding(source.id, problem=str(error))
        return AlertsStanding(source.id, open=tuple(open_now(found.incidents)))

    def _incidents(
        self, source: Source, provider: AlertProvider, window: AlertWindow
    ) -> tuple[datetime, Incidents]:
        """The window's reading and when it was made."""

        def read(now: datetime) -> tuple[datetime, Incidents]:
            return now, provider.incidents(source, now - window.span, self._incidents_limit)

        return self._kept_or_read(("incidents", *_place(source), window), read, self._min_interval)

    def _policies(self, source: Source, provider: AlertProvider) -> tuple[tuple[AlertPolicy, ...], str]:
        """The source's policies, or the reason they could not be read: the
        incidents are worth showing without them. A failed read is not kept."""

        def read(_: datetime) -> tuple[AlertPolicy, ...]:
            return tuple(provider.policies(source))

        try:
            return self._kept_or_read(("policies", *_place(source)), read, self._policies_interval), ""
        except ExternalServiceError as error:
            return (), str(error)

    def _watched(self) -> list[Source]:
        """The sources the alerts read: of a kind there is a provider for and
        not turned off for them."""
        return [
            source
            for source in self._sources.list_all()
            if source.kind in self._providers and source.feeds(Feature.ALERTS)
        ]

    def _source(self, source_id: str) -> tuple[Source, AlertProvider]:
        source = self._sources.get(source_id)
        if source is None:
            raise NotFoundError(f"Project '{source_id}' not found")
        provider = self._providers.get(source.kind)
        if provider is None:
            raise ValidationError(f"The alerts of projects of kind '{source.kind}' cannot be read")
        if not source.feeds(Feature.ALERTS):
            raise ValidationError(f"The alerts are turned off for '{source.name}'")
        return source, provider

    def _kept_or_read[T](self, key: tuple, read: Callable[[datetime], T], interval: timedelta) -> T:
        """The reading kept under `key` while it is fresh, else a new one. Two
        callers asking at once wait for one read instead of making two."""
        with self._lock:
            reading = self._reading.setdefault(key, threading.Lock())
        with reading:
            now = self._clock()
            kept = self._kept.get(key)
            if kept is not None and now - kept[0] < interval:
                return kept[1]  # type: ignore[return-value]
            value = read(now)
            # under the lock _forget walks the readings with: a round of the
            # badge and a first read of a window may run at the same moment
            with self._lock:
                self._kept[key] = (now, value)
        return value

    def _forget(self, watched: set[tuple[str, tuple]]) -> None:
        """Drops the readings of sources no longer watched, and the ones made
        of a source before its configuration changed."""
        with self._lock:
            for key in [key for key in self._kept if (key[1], key[2]) not in watched]:
                del self._kept[key]
                self._reading.pop(key, None)
