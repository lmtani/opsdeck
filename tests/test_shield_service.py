"""ShieldService over a fake provider: frames, the kept readings that bound
the load on the backends, and one source's failure not hiding the others."""

from datetime import timedelta

import pytest

from opsdeck.application.shield import ShieldService
from opsdeck.domain.errors import NotFoundError, ShieldError, ValidationError
from opsdeck.domain.logs import LogSourceKind
from opsdeck.domain.shield import (
    Access,
    Door,
    Level,
    LoggedRequest,
    Measure,
    Reach,
    ShieldWindow,
    Surface,
    SurfaceRole,
)
from tests.fakes import FakeShieldProvider, InMemorySourceRepository, gcp_source, traffic_of, ts

SOURCE = gcp_source("proj-x", id_="s1")
OTHER = gcp_source("proj-y", id_="s2")


class Clock:
    def __init__(self, at="2026-10-31T12:00:30Z"):
        self.now = ts(at)

    def __call__(self):
        return self.now

    def tick(self, **delta):
        self.now += timedelta(**delta)


@pytest.fixture
def world():
    provider, clock = FakeShieldProvider(), Clock()
    service = ShieldService(
        {LogSourceKind.GCP: provider}, InMemorySourceRepository([SOURCE, OTHER]), clock=clock
    )
    return provider, clock, service


def test_the_frame_ends_two_minutes_ago_on_a_whole_minute(world):
    provider, _, service = world
    overview = service.overview("s1", "6h")
    assert (overview.frame.start, overview.frame.end) == (
        ts("2026-10-31T05:58:00Z"),
        ts("2026-10-31T11:58:00Z"),
    )
    assert (overview.source, overview.read_at) == (SOURCE, ts("2026-10-31T12:00:30Z"))
    assert provider.frames == [("s1", overview.frame)]


def test_signals_come_from_every_surface_the_most_urgent_first(world):
    provider, _, service = world
    usual = {"ok": [5000] * 7, "client_error": [20] * 7}
    provider.surfaces = [
        traffic_of("quiet", ok=[5000], client_error=[25], usual=usual),
        traffic_of("probed", ok=[5000], client_error=[90], usual=usual),
        traffic_of("hammered", ok=[5000], client_error=[900], usual=usual),
    ]
    overview = service.overview("s1", ShieldWindow.H1)
    assert [(signal.surface.name, signal.level) for signal in overview.signals] == [
        ("hammered", Level.ALERT),
        ("probed", Level.WATCH),
    ]
    assert len(overview.surfaces) == 3


def test_a_reading_is_kept_for_a_minute_per_source_and_window(world):
    provider, clock, service = world
    first = service.overview("s1", "1h")
    clock.tick(seconds=59)
    assert service.overview("s1", "1h") is first
    service.overview("s1", "6h")  # another window is another reading
    service.overview("s2", "1h")  # and so is another source
    assert len(provider.frames) == 3
    clock.tick(seconds=1)
    assert service.overview("s1", "1h") is not first
    assert len(provider.frames) == 4


def test_a_failed_reading_is_not_kept(world):
    provider, _, service = world
    provider.error = ShieldError("Cloud Monitoring is limiting the reads; try again in a minute.")
    with pytest.raises(ShieldError):
        service.overview("s1", "1h")
    provider.error = None
    assert service.overview("s1", "1h").surfaces == ()


def test_changes_cover_the_last_week_whatever_the_window(world):
    provider, _, service = world
    log = service.changes("s1")
    assert (log.start, log.end) == (ts("2026-10-24T12:00:30Z"), ts("2026-10-31T12:00:30Z"))
    assert provider.intervals == [("changes", log.start, log.end)]
    assert service.changes("s1") is log  # kept like the overviews


def test_the_refused_are_read_over_the_window_up_to_a_limit(world):
    provider, _, service = world
    digest = service.refused("s1", "24h")
    assert provider.intervals == [("refused", ts("2026-10-30T12:00:30Z"), ts("2026-10-31T12:00:30Z"), 1000)]
    assert (digest.start, digest.end, digest.total) == (
        ts("2026-10-30T12:00:30Z"),
        ts("2026-10-31T12:00:30Z"),
        0,
    )


def sent(at, path="/", status=200, ip="9.9.9.9", **extra):
    edge = Surface(SurfaceRole.GATEWAY, "load_balancer", "edge")
    return LoggedRequest(ts(at), edge, ip, "GET", path, status, **extra)


def test_an_address_is_followed_in_every_source_with_a_command_per_policy(world):
    provider, _, service = world
    provider.sent = [
        sent("2026-10-31T11:30:00Z", policy="waf"),
        sent("2026-10-31T11:40:00Z", "/.env", 403, blocked=True, policy="waf"),
        sent("2026-10-31T11:45:00Z", ip="8.8.8.8"),
    ]
    report = service.address(" 9.9.9.9 ", "1h")
    assert (report.address, report.window) == ("9.9.9.9", ShieldWindow.H1)
    assert [item.source.id for item in report.sources] == ["s1", "s2"]
    first = report.sources[0]
    assert first.trail is not None and (first.trail.total, first.trail.bucket) == (2, timedelta(minutes=1))
    assert first.trail.outcomes[Measure.BLOCKED] == 1 and len(first.trail.series[Measure.OK]) == 60
    assert [(command.policy, command.command) for command in first.commands] == [
        ("waf", "block 9.9.9.9 in waf of proj-x")
    ]
    assert sorted(provider.intervals) == [
        ("address", source, "9.9.9.9", ts("2026-10-31T11:00:30Z"), ts("2026-10-31T12:00:30Z"), 1000)
        for source in ("s1", "s2")
    ]
    # asked again within the minute: the kept readings answer
    service.address("9.9.9.9", "1h")
    assert len(provider.intervals) == 2


def test_an_address_without_a_policy_in_front_gets_no_command(world):
    provider, _, service = world
    provider.sent = [sent("2026-10-31T11:30:00Z")]
    assert [item.commands for item in service.address("9.9.9.9", "1h").sources] == [(), ()]


def test_a_source_that_cannot_be_read_says_why_in_the_address_report(world):
    provider, _, service = world
    provider.error = ShieldError("No permission to read the logs of project 'proj-x'.")
    report = service.address("9.9.9.9", "6h")
    assert [(item.trail, item.problem) for item in report.sources] == [(None, str(provider.error))] * 2


def test_what_is_not_an_address_is_refused_before_any_read(world):
    provider, _, service = world
    with pytest.raises(ValidationError, match="not an IP address"):
        service.address('9.9.9.9" OR 1=1', "1h")
    with pytest.raises(ValidationError):
        service.address("9.9.9.9", "90m")
    assert provider.intervals == []


def test_direct_requests_are_read_over_the_window_and_kept(world):
    provider, _, service = world
    api = Surface(SurfaceRole.SERVICE, "cloud_run", "api")
    provider.sent = [
        LoggedRequest(ts("2026-10-31T11:30:00Z"), api, "9.9.9.9", "GET", "/", 200, direct=True),
        LoggedRequest(ts("2026-10-31T11:31:00Z"), api, "9.9.9.9", "GET", "/", 200),  # through a gateway
    ]
    found = service.direct("s1", "6h")
    assert provider.intervals == [("direct", ts("2026-10-31T06:00:30Z"), ts("2026-10-31T12:00:30Z"), 1000)]
    assert (found.outside, found.services[0].surface, found.services[0].answered) == (1, api, 1)
    service.direct("s1", "6h")
    assert len(provider.intervals) == 1
    with pytest.raises(NotFoundError):
        service.direct("nope", "6h")


def test_doors_are_asked_for_the_services_of_the_overview_and_kept_longer(world):
    provider, clock, service = world
    api = Surface(SurfaceRole.SERVICE, "cloud_run", "api")
    provider.surfaces = [
        traffic_of(ok=[5]),
        traffic_of("edge", role=SurfaceRole.GATEWAY, platform="load_balancer", ok=[5]),
    ]
    provider.door_of = {"api": Door(api, Access.IDENTITY, Reach.ANYWHERE, "IAM")}
    assert service.doors("s1", "6h") == (Door(api, Access.IDENTITY, Reach.ANYWHERE, "IAM"),)
    assert provider.asked_doors == [("s1", (api,))]  # the gateway has no door
    assert provider.frames[0][1].window == ShieldWindow.H6
    clock.tick(minutes=9)
    service.doors("s1", "6h")
    service.doors("s1", "24h")  # another window showing the same services
    assert len(provider.asked_doors) == 1  # doors change rarely
    clock.tick(minutes=2)
    service.doors("s1", "6h")
    assert len(provider.asked_doors) == 2


def test_doors_are_read_again_when_the_services_on_screen_change(world):
    provider, _, service = world
    provider.surfaces = [traffic_of(ok=[5])]
    service.doors("s1", "1h")
    provider.surfaces = [traffic_of(ok=[5]), traffic_of("jobs", ok=[1])]
    service.doors("s1", "7d")  # a wider window found a service the hour did not
    assert [len(asked) for _, asked in provider.asked_doors] == [1, 2]


def test_a_surface_living_in_a_place_another_source_watches_is_left_to_it(world):
    provider, _, service = world
    mine, theirs, nobodys = (
        traffic_of("api", ok=[5]),
        traffic_of("shop", ok=[5], scope="proj-y"),  # OTHER watches proj-y
        traffic_of("lab", ok=[5], scope="proj-z"),
    )
    provider.surfaces = [mine, theirs, nobodys]
    assert service.overview("s1", "1h").surfaces == (mine, nobodys)
    assert [door.surface.name for door in service.doors("s1", "1h")] == ["api", "lab"]


def test_a_source_without_services_has_no_doors_to_ask_for(world):
    provider, _, service = world
    assert service.doors("s1", "6h") == () and provider.asked_doors == []
    with pytest.raises(NotFoundError):
        service.doors("nope", "6h")


def test_expired_readings_are_dropped_once_many_addresses_were_looked_up(world):
    _, clock, service = world
    for index in range(200):
        service.address(f"10.0.{index // 250}.{index % 250}", "1h")
    assert len(service._kept) == 400
    clock.tick(minutes=11)  # past the longest any reading is kept
    service.address("9.9.9.9", "1h")
    assert len(service._kept) == 2


def test_standing_reads_the_last_hour_of_every_source(world):
    provider, _, service = world
    provider.surfaces = [
        traffic_of(ok=[100], server_error=[200], usual={"ok": [100] * 7, "server_error": [1] * 7})
    ]
    standing = service.standing()
    assert [(item.source_id, item.alerts, item.watches, item.problem) for item in standing] == [
        ("s1", 1, 0, ""),
        ("s2", 1, 0, ""),
    ]
    assert {frame.window for _, frame in provider.frames} == {ShieldWindow.H1}
    # the tab opened on the same window right after shares those readings
    service.overview("s1", "1h")
    assert len(provider.frames) == 2


def test_standing_says_why_a_source_could_not_be_read(world):
    provider, _, service = world
    provider.error = ShieldError("No permission to read the metrics of project 'proj-x'.")
    assert [(item.alerts, item.problem) for item in service.standing()] == [(0, str(provider.error))] * 2


def test_unknown_sources_and_windows_are_refused(world):
    _, _, service = world
    with pytest.raises(NotFoundError):
        service.overview("nope", "1h")
    with pytest.raises(ValidationError):
        service.overview("s1", "90m")
    with pytest.raises(NotFoundError):
        service.refused("nope", "1h")


def test_a_kind_without_a_shield_is_refused_and_left_out_of_standing():
    service = ShieldService({}, InMemorySourceRepository([SOURCE]))
    with pytest.raises(ValidationError, match="cannot read"):
        service.overview("s1", "1h")
    assert service.standing() == []
