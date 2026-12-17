"""The alerts' pure rules: which open incident comes first, and what a
policy did over a window. No I/O."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

from opsdeck.domain.alerts import AlertPolicy, Incident, Severity, newest_first

# A policy that fired this many times in the window keeps firing: its
# threshold sits where the measure usually is, or the trouble comes and goes.
RESTLESS = 5


@dataclass(frozen=True)
class PolicyActivity:
    """What one policy did over a window: the incidents that were open at
    some point of it, the newest first, and how long they kept it open."""

    policy_id: str
    policy: str
    severity: Severity
    incidents: tuple[Incident, ...]
    time_open: timedelta

    @property
    def count(self) -> int:
        return len(self.incidents)

    @property
    def open(self) -> int:
        return sum(1 for incident in self.incidents if incident.open)

    @property
    def last_opened_at(self) -> datetime:
        return self.incidents[0].opened_at

    @property
    def restless(self) -> bool:
        return self.count >= RESTLESS


@dataclass(frozen=True)
class PolicyCount:
    """How a source's policies are set up: how many there are, how many are
    turned off and how many of the others notify nobody."""

    total: int = 0
    disabled: int = 0
    silent: int = 0


def by_urgency(incidents: Iterable[Incident]) -> list[Incident]:
    """The worst severity first and, within one, the newest: an incident
    that just opened is news, one open for months is furniture."""
    return sorted(newest_first(incidents), key=lambda item: item.severity.rank)


def open_now(incidents: Iterable[Incident]) -> list[Incident]:
    return by_urgency(incident for incident in incidents if incident.open)


def activity(incidents: Iterable[Incident], start: datetime, end: datetime) -> list[PolicyActivity]:
    """One entry per policy with an incident open at some point of
    [start, end): the ones with something open first, then the one that
    fired last. An incident that closed before `start` is left out."""
    grouped: dict[str, list[Incident]] = {}
    for incident in incidents:
        if incident.opened_at < end and (incident.closed_at is None or incident.closed_at >= start):
            grouped.setdefault(incident.policy_id, []).append(incident)
    found = []
    for policy_id, items in grouped.items():
        ordered = newest_first(items)
        found.append(
            PolicyActivity(
                policy_id=policy_id,
                policy=ordered[0].policy,  # as it is called now
                severity=min((item.severity for item in ordered), key=lambda severity: severity.rank),
                incidents=tuple(ordered),
                time_open=sum((item.within(start, end) for item in ordered), timedelta(0)),
            )
        )
    return sorted(found, key=lambda item: (item.open == 0, -item.last_opened_at.timestamp(), item.policy))


def policy_count(policies: Iterable[AlertPolicy]) -> PolicyCount:
    listed = list(policies)
    enabled = [policy for policy in listed if policy.enabled]
    return PolicyCount(
        total=len(listed),
        disabled=len(listed) - len(enabled),
        silent=sum(1 for policy in enabled if policy.channels == 0),
    )
