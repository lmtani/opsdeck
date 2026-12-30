"""AlertService over a fake provider: the kept readings that bound the load on
the backend, the policies read apart and one source's failure not hiding the
others."""

import threading
from datetime import timedelta

import pytest

from opsdeck.application.alerts import AlertService
from opsdeck.domain.alerts import AlertPolicy, AlertWindow, Condition, LogEvidence, LogsRelation, Severity
from opsdeck.domain.errors import AlertsError, LogProviderError, NotFoundError, ValidationError
from opsdeck.domain.logs import LogEntry, SeverityBand
from opsdeck.domain.sources import Feature, SourceKind
from tests.fakes import (
    FakeAlertProvider,
    FakeLogProvider,
    InMemorySourceRepository,
    gcp_source,
    incident_of,
    ts,
)

SOURCE = gcp_source("proj-x", id_="s1")
OTHER = gcp_source("proj-y", id_="s2")


class Clock:
    def __init__(self, at="2026-10-31T12:00:00Z"):
        self.now = ts(at)

    def __call__(self):
        return self.now

    def tick(self, **delta):
        self.now += timedelta(**delta)


@pytest.fixture
def world():
    provider, clock = FakeAlertProvider(), Clock()
    sources = InMemorySourceRepository([gcp_source("proj-x", id_="s1"), gcp_source("proj-y", id_="s2")])
    service = AlertService({SourceKind.GCP: provider}, sources, clock=clock)
    return service, provider, clock, sources


def test_the_overview_asks_for_what_is_open_and_what_closed_within_the_window(world):
    service, provider, _, _ = world
    provider.found = [
        incident_of("open", "2026-10-01T00:00:00Z", severity=Severity.WARNING),
        incident_of("recent", "2026-10-30T09:00:00Z", "2026-10-30T09:30:00Z"),
        incident_of("before", "2026-10-01T00:00:00Z", "2026-10-02T00:00:00Z"),
    ]
    overview = service.overview("s1", "7d")
    assert provider.asked == [("s1", ts("2026-10-24T12:00:00Z"), 1000)]
    assert (overview.window, overview.start, overview.end) == (
        AlertWindow.D7,
        ts("2026-10-24T12:00:00Z"),
        ts("2026-10-31T12:00:00Z"),
    )
    assert [item.id for item in overview.open] == ["open"]  # however old
    assert [(item.policy, item.count) for item in overview.activity] == [("errors", 2)]
    assert overview.activity[0].time_open == timedelta(days=7, minutes=30)
    assert overview.policies is not None and overview.policies.total == 0


def test_a_reading_is_kept_for_a_minute_and_the_policies_for_ten(world):
    service, provider, clock, _ = world
    service.overview("s1", "7d")
    clock.tick(seconds=59)
    service.overview("s1", "7d")
    assert (len(provider.asked), len(provider.asked_policies)) == (1, 1)
    service.overview("s1", "24h")  # another window is another reading
    assert len(provider.asked) == 2
    clock.tick(seconds=2)
    service.overview("s1", "7d")
    assert (len(provider.asked), len(provider.asked_policies)) == (3, 1)
    clock.tick(minutes=10)
    service.overview("s1", "7d")
    assert len(provider.asked_policies) == 2


def test_the_incidents_show_even_when_the_policies_cannot_be_read(world):
    service, provider, clock, _ = world
    provider.found = [incident_of("i", "2026-10-31T11:00:00Z")]
    provider.policies_error = AlertsError("No permission to read the policies.")
    overview = service.overview("s1", "7d")
    assert [item.id for item in overview.open] == ["i"]
    assert overview.policies is None and "No permission" in overview.policies_problem
    assert overview.roster == ()
    report = service.incident("s1", "i", "7d")
    assert report.policy is None and "No permission" in report.policies_problem
    # a failed read is not kept: the next one asks again
    provider.policies_error = None
    provider.policy_list = [AlertPolicy("policies/errors", "errors", channels=1)]
    clock.tick(seconds=61)
    overview = service.overview("s1", "7d")
    assert overview.policies.total == 1
    assert [(item.id, item.name, item.silent) for item in overview.roster] == [
        ("policies/errors", "errors", False)
    ]


def test_an_incident_reports_its_policy_the_condition_that_fired_and_the_guide(world):
    service, provider, _, _ = world
    provider.found = [
        incident_of("now", "2026-10-31T11:00:00Z", subject="orders", measure="age"),
        incident_of("then", "2026-10-30T11:00:00Z", "2026-10-30T11:10:00Z", subject="orders"),
        incident_of("other", "2026-10-30T11:00:00Z", "2026-10-30T11:10:00Z", policy="cpu"),
    ]
    policy = AlertPolicy(
        "policies/errors",
        "errors",
        conditions=(Condition("too old", "age"), Condition("dead letters", "dead")),
        guide="Look at {subject} first.",
    )
    provider.policy_list = [policy]
    report = service.incident("s1", "now", "7d")
    assert (report.incident.id, report.policy, report.fired) == ("now", policy, 2)
    assert report.condition == Condition("too old", "age")
    assert report.guide == "Look at orders first."
    # its policy was deleted since: the incident still shows
    gone = service.incident("s1", "other", "7d")
    assert (gone.policy, gone.guide, gone.fired) == (None, "", 1)
    with pytest.raises(NotFoundError, match="not among the ones of this window"):
        service.incident("s1", "nope", "7d")


def test_standing_reads_every_source_and_one_failure_does_not_hide_the_others(world):
    service, provider, _, sources = world
    provider.found = [
        incident_of("warn", "2026-10-31T11:00:00Z"),
        incident_of("bad", "2026-10-31T10:00:00Z", severity=Severity.CRITICAL),
        incident_of("over", "2026-10-31T09:00:00Z", "2026-10-31T09:05:00Z"),
    ]
    standing = {item.source_id: item for item in service.standing()}
    assert set(standing) == {"s1", "s2"}
    assert [item.id for item in standing["s1"].open] == ["bad", "warn"]
    assert all(since == ts("2026-10-30T12:00:00Z") for _, since, _ in provider.asked)  # the last day
    # the tab on the same window shares the reading
    service.overview("s1", "24h")
    assert len(provider.asked) == 2

    quiet = sources.get("s2")
    quiet.off = [Feature.ALERTS]
    sources.save(quiet)
    assert [item.source_id for item in service.standing()] == ["s1"]


def test_a_source_whose_configuration_changed_is_read_again_at_once(world):
    service, provider, _, sources = world
    provider.found = [incident_of("old", "2026-10-31T11:00:00Z")]
    provider.policy_list = [AlertPolicy("policies/errors", "errors")]
    assert service.incident("s1", "old", "7d").policy is not None
    assert (len(provider.asked), len(provider.asked_policies)) == (1, 1)

    # the project ID was wrong and is fixed: nothing read from the old one answers for the new
    fixed = sources.get("s1")
    fixed.config = {"project": "proj-z"}
    sources.save(fixed)
    provider.found = [incident_of("new", "2026-10-31T11:30:00Z", policy="queue stuck")]
    provider.policy_list = [AlertPolicy("policies/queue stuck", "queue stuck")]
    overview = service.overview("s1", "7d")
    assert [item.id for item in overview.open] == ["new"]
    assert service.incident("s1", "new", "7d").policy == provider.policy_list[0]
    assert (len(provider.asked), len(provider.asked_policies)) == (2, 2)
    # the readings of the old configuration go with the next round of the badge
    service.standing()
    assert {key[2] for key in service._kept} == {(("project", "proj-z"),), (("project", "proj-y"),)}


class WalkedWhileWritten(dict):
    """A dict that lets something else run in the middle of the first walk
    over it, which is when a write from another thread used to break it."""

    def __init__(self, items, meanwhile):
        super().__init__(items)
        self._meanwhile = meanwhile

    def __iter__(self):
        walk = super().__iter__()
        yield next(walk)
        meanwhile, self._meanwhile = self._meanwhile, None
        if meanwhile:
            meanwhile()
        yield from walk


def test_a_reading_is_not_kept_in_the_middle_of_the_badge_round_dropping_old_ones(world):
    """`standing` walks the kept readings to drop the stale ones while the tab,
    in another thread, may be finishing a first read of a window. Keeping
    that reading waits for the walk: it used to land in the middle of it and
    fail the badge with "dictionary changed size during iteration"."""
    service, provider, _, _ = world
    service.overview("s1", "7d")
    reading, answered = threading.Event(), threading.Event()
    read = provider.incidents

    def slow(source, since, limit):
        if source.id == "s2" and not answered.is_set():
            reading.set()
            answered.wait(5)
        return read(source, since, limit)

    provider.incidents = slow
    reader = threading.Thread(target=service.overview, args=("s2", "30d"))
    reader.start()
    assert reading.wait(5)  # the tab's read is on its way to the backend

    def the_backend_answers():
        answered.set()
        reader.join(0.3)  # long enough to keep the reading, were nothing holding it back

    service._kept = WalkedWhileWritten(service._kept, the_backend_answers)
    standing = service.standing()
    reader.join()
    assert {item.source_id for item in standing} == {"s1", "s2"}
    assert any(key[:2] == ("incidents", "s2") and key[-1] is AlertWindow.D30 for key in service._kept)


def test_standing_says_why_a_source_could_not_be_read(world):
    service, provider, _, _ = world
    provider.error = AlertsError("Cloud Monitoring is limiting the reads; try again in a minute.")
    assert [(item.open, item.problem) for item in service.standing()] == [
        ((), "Cloud Monitoring is limiting the reads; try again in a minute."),
        ((), "Cloud Monitoring is limiting the reads; try again in a minute."),
    ]
    with pytest.raises(AlertsError):
        service.overview("s1", "7d")


def test_a_source_must_exist_feed_the_alerts_and_be_of_a_kind_that_can_be_read(world):
    service, _, _, sources = world
    with pytest.raises(NotFoundError):
        service.overview("nope", "7d")
    with pytest.raises(ValidationError, match="window must be one of 24h, 7d, 30d"):
        service.overview("s1", "1h")
    off = sources.get("s1")
    off.off = [Feature.ALERTS]
    sources.save(off)
    with pytest.raises(ValidationError, match="turned off for 'proj-x'"):
        service.overview("s1", "7d")
    with pytest.raises(ValidationError, match="cannot be read"):
        AlertService({}, sources).overview("s2", "7d")


# ----- the logs around an incident ---------------------------------------------------


@pytest.fixture
def logged():
    provider, logs, clock = FakeAlertProvider(), FakeLogProvider(), Clock()
    sources = InMemorySourceRepository([gcp_source("proj-x", id_="s1"), gcp_source("proj-y", id_="s2")])
    service = AlertService(
        {SourceKind.GCP: provider}, sources, clock=clock, log_providers={SourceKind.GCP: logs}, logs_limit=3
    )
    provider.found = [incident_of("a", "2026-10-31T11:00:00Z", subject="orders")]
    provider.policy_list = [
        AlertPolicy("policies/errors", "errors", conditions=(Condition("slow", held=timedelta(minutes=5)),))
    ]
    provider.evidence_for = lambda source, policy, incident: LogEvidence(
        source, f"about {incident.subject}", LogsRelation.LOGGED, (SeverityBand.ERROR,)
    )
    return service, provider, logs, sources


def test_the_logs_of_an_incident_are_its_evidence_over_its_stretch(logged):
    service, provider, logs, _ = logged
    logs.entries = [LogEntry("2026-10-31T11:01:00Z", "ERROR", "boom")]
    found = service.logs("s1", "a", "24h")
    assert provider.asked_evidence == [("s1", "policies/errors", "a")]
    query = logs.last_query
    assert (query.expression, query.limit, query.bands) == ("about orders", 3, (SeverityBand.ERROR,))
    # from the condition's five minutes plus the lead before the opening, to now
    assert (query.time_range.start, query.time_range.end) == (
        ts("2026-10-31T10:50:00Z"),
        ts("2026-10-31T12:00:00Z"),
    )
    assert (found.start, found.end) == (query.time_range.start, query.time_range.end)
    assert [entry.summary for entry in found.entries] == ["boom"] and not found.capped
    assert (found.expression, found.console_url) == ("about orders", "https://console.example/proj-x")
    assert (found.logs_source_id, found.place, found.problem) == ("s1", {}, "")


def test_a_full_reading_of_the_logs_says_there_were_more(logged):
    service, _, logs, _ = logged
    logs.entries = [LogEntry(f"2026-10-31T11:0{n}:00Z", "ERROR", "boom") for n in range(3)]
    assert service.logs("s1", "a", "24h").capped


def test_an_incident_nothing_tells_the_logs_of_reads_none(logged):
    service, provider, logs, _ = logged
    provider.evidence_for = None
    found = service.logs("s1", "a", "24h")
    assert found.evidence is None and found.entries == () and logs.last_query is None
    assert (found.start, found.end) == (ts("2026-10-31T10:50:00Z"), ts("2026-10-31T12:00:00Z"))


def test_logs_that_cannot_be_read_are_a_problem_that_still_says_where_to_look(logged):
    service, _, logs, _ = logged
    logs.error = LogProviderError("No permission to read the logs of 'proj-x'.")
    found = service.logs("s1", "a", "24h")
    assert found.problem == "No permission to read the logs of 'proj-x'." and found.entries == ()
    assert found.evidence is not None and found.console_url == "https://console.example/proj-x"


def test_the_logs_are_read_where_the_evidence_says_and_opened_only_where_the_logs_tab_reads(logged):
    service, provider, logs, sources = logged
    elsewhere = gcp_source("proj-y", id_="s1")  # the incident's source, pointed at another place
    provider.evidence_for = lambda source, policy, incident: LogEvidence(elsewhere, "x", LogsRelation.COUNTED)
    found = service.logs("s1", "a", "24h")
    assert logs.last_source.config == {"project": "proj-y"}
    assert (found.place, found.logs_source_id) == ({"project": "proj-y"}, "s2")  # proj-y is a source too

    nowhere = gcp_source("proj-z", id_="s1")
    provider.evidence_for = lambda source, policy, incident: LogEvidence(nowhere, "x", LogsRelation.COUNTED)
    assert service.logs("s1", "a", "24h").logs_source_id == ""

    # the logs turned off for the incident's own source: read all the same, opened nowhere
    provider.evidence_for = lambda source, policy, incident: LogEvidence(source, "x", LogsRelation.MATCHED)
    own = sources.get("s1")
    own.update(own.name, own.config, off=[Feature.LOGS])
    sources.save(own)
    found = service.logs("s1", "a", "24h")
    assert (found.logs_source_id, found.place, found.problem) == ("", {}, "")


def test_the_logs_do_without_a_policy_that_cannot_be_read_and_refuse_an_unknown_incident(logged):
    service, provider, logs, _ = logged
    provider.policies_error = AlertsError("No permission")
    service.logs("s1", "a", "24h")
    assert provider.asked_evidence == [("s1", None, "a")]
    assert logs.last_query.time_range.start == ts("2026-10-31T10:55:00Z")  # the lead alone
    with pytest.raises(NotFoundError):
        service.logs("s1", "nope", "24h")
    provider.evidence_error = AlertsError("Cloud Logging did not answer")
    with pytest.raises(AlertsError):
        service.logs("s1", "a", "24h")
