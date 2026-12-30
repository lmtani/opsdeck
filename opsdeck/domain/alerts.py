"""Alerts context: what each source's alerting says is wrong right now and
what it said lately. No I/O.

An alert policy is a rule someone set up in the provider (a threshold on a
metric, a match in the logs) and an incident is one time it fired, on one
thing: it opens, and closes when the condition is over. OpsDeck neither
creates policies nor closes incidents; it reads both, for every source at
once.
"""

from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum

from opsdeck.domain.errors import ValidationError
from opsdeck.domain.logs import SeverityBand
from opsdeck.domain.sources import Source, SourceCheck


class AlertWindow(StrEnum):
    """How far back the history goes. What is open now is shown whatever the
    window."""

    D1 = "24h"
    D7 = "7d"
    D30 = "30d"

    @property
    def span(self) -> timedelta:
        return _SPANS[self]


_SPANS = {
    AlertWindow.D1: timedelta(days=1),
    AlertWindow.D7: timedelta(days=7),
    AlertWindow.D30: timedelta(days=30),
}


def alert_window(value: "AlertWindow | str") -> AlertWindow:
    try:
        return AlertWindow(value)
    except ValueError:
        allowed = ", ".join(window.value for window in AlertWindow)
        raise ValidationError(f"The window must be one of {allowed}") from None


class Severity(StrEnum):
    """How bad the policy's author said it is; most policies say nothing."""

    CRITICAL = "critical"
    ERROR = "error"
    WARNING = "warning"
    NONE = "none"

    @property
    def rank(self) -> int:
        """0 is the worst."""
        return _RANKS[self]


_RANKS = {severity: rank for rank, severity in enumerate(Severity)}


@dataclass(frozen=True)
class Incident:
    """One time a policy fired. `resource` is the kind of thing it fired on
    and `subject` that thing's name, both in the provider's words ("" when the
    provider does not say); `labels` is everything the provider tells about
    it. `measure` is what was being measured ("" for a match in the logs) and
    `url` the incident in the provider's console."""

    id: str
    policy_id: str
    policy: str
    opened_at: datetime
    closed_at: datetime | None = None
    severity: Severity = Severity.NONE
    resource: str = ""
    subject: str = ""
    labels: Mapping[str, str] = field(default_factory=dict)
    measure: str = ""
    url: str = ""

    @property
    def open(self) -> bool:
        return self.closed_at is None

    def lasted(self, now: datetime) -> timedelta:
        """How long it was open, up to `now` while it still is."""
        return max((self.closed_at or now) - self.opened_at, timedelta(0))

    def within(self, start: datetime, end: datetime) -> timedelta:
        """How much of [start, end) it was open for."""
        opened = max(self.opened_at, start)
        closed = min(self.closed_at or end, end)
        return max(closed - opened, timedelta(0))


@dataclass(frozen=True)
class Incidents:
    """A reading of a source's incidents; `capped` when there were more than
    the reading holds, so the older ones are missing."""

    incidents: tuple[Incident, ...] = ()
    capped: bool = False


class ConditionKind(StrEnum):
    THRESHOLD = "threshold"  # a measure compared with a value
    ABSENCE = "absence"  # a measure that stops arriving
    LOG = "log"  # an entry in the logs
    QUERY = "query"  # a query in the provider's own language
    OTHER = "other"


class Combiner(StrEnum):
    """How many of a policy's conditions it takes to open an incident."""

    ANY = "any"
    ALL = "all"
    ALL_ON_ONE = "all_on_one"  # all of them, on the same resource


@dataclass(frozen=True)
class Condition:
    """One thing a policy watches: its name, what it measures ("" for a match
    in the logs) and the rule as the provider writes it (a filter or a
    query). The rest is how the rule is judged, each part empty or None when
    the kind has none or the provider does not say: `test` is what the
    measure is compared with ("> 10"), `held` for how long that must stay
    true before an incident opens (zero: at the first point), `window` the
    stretch each point sums up and `summary` how, in the provider's words."""

    name: str
    measure: str = ""
    rule: str = ""
    kind: ConditionKind = ConditionKind.OTHER
    test: str = ""
    held: timedelta | None = None
    window: timedelta | None = None
    summary: str = ""


@dataclass(frozen=True)
class AlertPolicy:
    """A policy as it is set up. `guide` is what its author wrote for whoever
    gets the alert, as written (its placeholders unfilled); `channels` is how
    many places it notifies, 0 being nobody, and `notifies` those places by
    name when they could be read. `auto_close` is how long an open incident
    waits, with nothing new to say, before it closes by itself, `notify_limit`
    the least time between two notifications and `repeat` how often an
    incident still open is announced again: None when the policy does not set
    them and the provider's own default applies. `created_by` and `changed_by`
    are who wrote the policy and who changed it last, as the provider names
    them ("" when it does not say), with when."""

    id: str
    name: str
    enabled: bool = True
    severity: Severity = Severity.NONE
    conditions: tuple[Condition, ...] = ()
    guide: str = ""
    channels: int = 0
    url: str = ""
    combiner: Combiner = Combiner.ANY
    notifies: tuple[str, ...] = ()
    auto_close: timedelta | None = None
    notify_limit: timedelta | None = None
    repeat: timedelta | None = None
    created_by: str = ""
    created_at: datetime | None = None
    changed_by: str = ""
    changed_at: datetime | None = None

    def fired(self, incident: Incident) -> Condition | None:
        """The condition an incident is about: the only one there is, or the
        only one measuring what the incident measured; None when that does
        not tell them apart."""
        if len(self.conditions) == 1:
            return self.conditions[0]
        measuring = [item for item in self.conditions if item.measure == incident.measure]
        return measuring[0] if len(measuring) == 1 else None


class LogsRelation(StrEnum):
    """What the entries read for an incident have to do with it."""

    MATCHED = "matched"  # the entries its policy matches
    COUNTED = "counted"  # the entries the metric it measures counts
    LOGGED = "logged"  # what the thing it fired on logged


@dataclass(frozen=True)
class LogEvidence:
    """Where the logs that tell about an incident are: the `source` to read
    (the incident's own, or the place the thing it fired on lives in when
    that is another), the `expression` in the language of that source's kind
    and what the entries have to do with the incident. `bands` keeps only
    those severity bands: what a thing logged is worth reading from a warning
    up, while what a policy matched or counted is read whole."""

    source: Source
    expression: str
    relation: LogsRelation
    bands: tuple[SeverityBand, ...] = ()


class AlertProvider(ABC):
    """Reads the alerting of one kind of source (one per SourceKind)."""

    def check(self, source: Source) -> SourceCheck:
        """Whether the alerts of this source can be read, by reading them."""
        return SourceCheck(ok=True)

    @abstractmethod
    def incidents(self, source: Source, since: datetime, limit: int) -> Incidents:
        """Every incident open now, however old, and the ones closed at or
        after `since`: at most `limit`, the newest first."""

    @abstractmethod
    def policies(self, source: Source) -> list[AlertPolicy]:
        """Every alert policy of the source, enabled or not."""

    @abstractmethod
    def guide(self, policy: AlertPolicy, incident: Incident) -> str:
        """The policy's guide as it reads for this incident: the placeholders
        the provider would fill are filled, the others left as written."""

    @abstractmethod
    def evidence(self, source: Source, policy: AlertPolicy | None, incident: Incident) -> LogEvidence | None:
        """Which logs tell about this incident, the most exact the provider
        can name: what its policy matched, what its metric counted, or what
        the thing it fired on logged. `policy` is None when it could not be
        read. None when nothing tells which entries those would be. Reads no
        log itself: the answer is for a LogProvider of the same kind."""


def newest_first(incidents: Iterable[Incident]) -> list[Incident]:
    return sorted(incidents, key=lambda item: (item.opened_at, item.id), reverse=True)
