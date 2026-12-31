"""ShieldService over a fake provider: frames, the kept readings that bound
the load on the backends, and one source's failure not hiding the others."""

from dataclasses import replace
from datetime import timedelta

import pytest

from opsdeck.application.shield import ShieldService
from opsdeck.domain.errors import NotFoundError, ShieldError, ValidationError
from opsdeck.domain.shield import (
    Access,
    DataRead,
    Door,
    Level,
    LoggedRequest,
    Measure,
    Policy,
    PolicyRule,
    Reach,
    ReaderKind,
    ReadLog,
    Route,
    RouteMap,
    RuleAction,
    ShieldWindow,
    SignalKind,
    Store,
    Stores,
    Surface,
    SurfaceRole,
    Verdict,
)
from opsdeck.domain.shield_exposure import Drift, Shift
from opsdeck.domain.sources import Feature, SourceKind
from tests.fakes import (
    FakeShieldProvider,
    InMemoryBaselineRepository,
    InMemorySourceRepository,
    gcp_source,
    traffic_of,
    ts,
)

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
        {SourceKind.GCP: provider},
        InMemorySourceRepository([SOURCE, OTHER]),
        InMemoryBaselineRepository(),
        clock=clock,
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


def test_the_overview_says_how_every_surface_was_judged_quiet_ones_included(world):
    provider, _, service = world
    usual = {"ok": [5000] * 7, "client_error": [20] * 7}
    provider.surfaces = [
        traffic_of("quiet", ok=[5000], client_error=[25], usual=usual),
        traffic_of("hammered", ok=[5000], client_error=[900], usual=usual),
    ]
    overview = service.overview("s1", ShieldWindow.H1)
    verdicts = {
        surface.name: {judgement.kind: judgement.verdict for judgement in judged}
        for surface, judged in overview.judged.items()
    }
    assert verdicts["quiet"][SignalKind.CLIENT_ERRORS] is Verdict.FEW
    assert verdicts["hammered"][SignalKind.CLIENT_ERRORS] is Verdict.FLAGGED
    assert set(verdicts["hammered"]) == {SignalKind.CLIENT_ERRORS, SignalKind.TRAFFIC}


def test_a_signal_links_to_what_its_surface_logged_over_its_stretch(world):
    provider, _, service = world
    usual = {"ok": [5000] * 7, "server_error": [5] * 7}
    ended = [0] * 40 + [100] * 10 + [0] * 10  # buckets 40 to 49 of the hour
    going = [0] * 50 + [100] * 10  # from bucket 50 to the end of the window
    provider.surfaces = [
        traffic_of("api", ok=[80] * 60, server_error=ended, usual=usual),
        traffic_of("jobs", ok=[80] * 60, server_error=going, usual=usual),
        traffic_of("unnamed", ok=[80] * 60, server_error=ended, usual=usual, role=SurfaceRole.GATEWAY),
    ]
    provider.untold = {"unnamed"}
    overview = service.overview("s1", "1h")  # 10:58 to 11:58, read at 12:00:30
    assert {signal.surface.name: signal.logs_url for signal in overview.signals} == {
        "api": "https://console.example/proj-x/api/server_error",
        "jobs": "https://console.example/proj-x/jobs/server_error",
        "unnamed": "",  # its logs cannot be told apart
    }
    assert provider.asked_urls == [
        ("api", Measure.SERVER_ERROR, ts("2026-10-31T11:38:00Z"), ts("2026-10-31T11:48:00Z")),
        ("jobs", Measure.SERVER_ERROR, ts("2026-10-31T11:48:00Z"), ts("2026-10-31T12:00:30Z")),  # up to now
        ("unnamed", Measure.SERVER_ERROR, ts("2026-10-31T11:38:00Z"), ts("2026-10-31T11:48:00Z")),
    ]


def test_a_traffic_signal_links_to_every_request(world):
    provider, _, service = world
    provider.surfaces = [traffic_of("api", ok=[3000] * 60, usual={"ok": [5000] * 7})]
    (signal,) = service.overview("s1", "1h").signals
    assert signal.logs_url == "https://console.example/proj-x/api/all"
    assert provider.asked_urls[0][1] is None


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


def test_what_is_behind_a_surface_is_read_from_its_own_requests_of_one_kind(world):
    provider, _, service = world
    api = Surface(SurfaceRole.SERVICE, "cloud_run", "api")
    other = Surface(SurfaceRole.SERVICE, "cloud_run", "orders")
    provider.sent = [
        LoggedRequest(ts("2026-10-31T11:30:00Z"), api, "203.0.113.7", "POST", "/jobs/export", 500),
        LoggedRequest(ts("2026-10-31T11:31:00Z"), api, "203.0.113.7", "GET", "/", 200),
        LoggedRequest(ts("2026-10-31T11:32:00Z"), other, "203.0.113.7", "GET", "/", 500),
    ]
    report = service.behind("s1", api, "server_error", "6h")
    start, end = ts("2026-10-31T06:00:30Z"), ts("2026-10-31T12:00:30Z")
    assert provider.intervals == [("surface", api, Measure.SERVER_ERROR, start, end, 500)]
    assert (report.surface, report.measure, report.breakdown.total) == (api, Measure.SERVER_ERROR, 1)
    assert report.breakdown.asked[0].path == "/jobs/export"
    assert report.logs_url == "https://console.example/proj-x/api/server_error"
    service.behind("s1", api, Measure.SERVER_ERROR, "6h")
    assert len(provider.intervals) == 1  # kept, like every reading
    # without a measure: however its requests ended
    everything = service.behind("s1", api, "", "6h")
    assert (everything.measure, everything.breakdown.total) == (None, 2)
    assert everything.logs_url.endswith("/api/all")


def test_what_is_behind_a_surface_can_be_read_over_one_stretch(world):
    provider, _, service = world
    api = Surface(SurfaceRole.SERVICE, "cloud_run", "api")
    since, until = ts("2026-10-31T07:00:00Z"), ts("2026-10-31T07:20:00Z")
    report = service.behind("s1", api, "client_error", "6h", since, until)
    assert provider.intervals == [("surface", api, Measure.CLIENT_ERROR, since, until, 500)]
    assert (report.breakdown.start, report.breakdown.end) == (since, until)
    assert provider.asked_urls[-1] == ("api", Measure.CLIENT_ERROR, since, until)
    service.behind("s1", api, "client_error", "6h", since, until)
    assert len(provider.intervals) == 1  # kept
    service.behind("s1", api, "client_error", "6h")
    assert len(provider.intervals) == 2  # the whole window is another reading
    for start, end, why in (
        (since, None, "both its start and its end"),
        (None, until, "both its start and its end"),
        (since.replace(tzinfo=None), until.replace(tzinfo=None), "time zone"),
        (until, since, "end after it starts"),
        (since, since + timedelta(hours=7), "no longer than the window"),
    ):
        with pytest.raises(ValidationError, match=why):
            service.behind("s1", api, None, "6h", start, end)


def test_only_surfaces_that_log_requests_here_can_be_looked_into(world):
    provider, _, service = world
    database = Surface(SurfaceRole.DATABASE, "cloud_sql", "main")
    elsewhere = Surface(SurfaceRole.SERVICE, "cloud_run", "api", "proj-z")
    api = Surface(SurfaceRole.SERVICE, "cloud_run", "api")
    with pytest.raises(ValidationError, match="logs no requests"):
        service.behind("s1", database, None, "6h")
    with pytest.raises(ValidationError, match=r"lives in 'proj-z'.*add it as a project"):
        service.behind("s1", elsewhere, None, "6h")
    for measure in ("connections", "refused", "nonsense"):
        with pytest.raises(ValidationError, match="must be one of ok, client_error"):
            service.behind("s1", api, measure, "6h")
    with pytest.raises(NotFoundError):
        service.behind("nope", api, None, "6h")
    assert provider.intervals == []


def test_doors_are_asked_for_the_services_of_the_overview_and_kept_longer(world):
    provider, clock, service = world
    api = Surface(SurfaceRole.SERVICE, "cloud_run", "api")
    provider.surfaces = [
        traffic_of(ok=[5]),
        traffic_of("edge", role=SurfaceRole.GATEWAY, platform="load_balancer", ok=[5]),
    ]
    edge = Surface(SurfaceRole.GATEWAY, "load_balancer", "edge")
    provider.door_of = {"api": Door(api, Access.IDENTITY, Reach.ANYWHERE, "IAM")}
    # the routes were read and none leads to it: nothing in front asks anything
    known = Door(api, Access.IDENTITY, Reach.ANYWHERE, "IAM", gateway=Access.OPEN)
    assert service.doors("s1", "6h").doors == (known,)
    assert provider.asked_doors == [("s1", (api,))]  # the gateway has no door
    assert provider.asked_routes == [("s1", (api, edge))]  # but it is a place to read routes of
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


def test_the_routes_say_what_the_gateways_in_front_of_a_service_ask(world):
    provider, _, service = world
    api, shop = (Surface(SurfaceRole.SERVICE, "cloud_run", name) for name in ("api", "shop"))
    provider.surfaces = [
        traffic_of(ok=[5]),
        traffic_of("shop", ok=[5]),
        traffic_of("far", ok=[5], scope="proj-z"),
        traffic_of("orders", role=SurfaceRole.DATABASE, platform="cloud_sql", connections=[3]),
    ]
    provider.door_of = {
        "api": Door(api, Access.OPEN, Reach.GATEWAY, "allUsers may invoke it"),
        "shop": Door(shop, Access.OPEN, Reach.GATEWAY, "allUsers may invoke it"),
    }
    routes = (
        Route("edge", "api-backend", "waf", "Identity-Aware Proxy", api),
        Route("edge", "shop-backend", "waf", "Identity-Aware Proxy", shop),
        Route("edge", "shop-internal", "", "", shop),  # a way to the shop that asks nothing
    )
    provider.route_map = RouteMap(routes, {"proj-z": "No permission to read the load balancers."})
    entrances = service.doors("s1", "1h")
    behind, around, unread, database = entrances.doors
    # a database has a door too, but no gateway in front of it to ask anything
    assert (database.surface.name, database.gateway, database.gateway_detail) == ("orders", None, "")
    assert (behind.gateway, behind.gateway_detail, behind.guarded) == (
        Access.SIGN_IN,
        "Identity-Aware Proxy",
        True,
    )
    assert (around.gateway, around.guarded) == (Access.OPEN, False)
    assert (unread.gateway, unread.gateway_detail) == (None, "No permission to read the load balancers.")
    assert entrances.routes == routes and dict(entrances.unread) == dict(provider.route_map.unread)
    # databases are not a place to look for load balancers
    assert [surface.name for surface in provider.asked_routes[0][1]] == ["api", "shop", "far"]


def test_the_policies_on_screen_are_read_with_the_doors_and_a_rule_put_in_preview_stands_out(world):
    provider, clock, service = world
    waf = Surface(SurfaceRole.PROTECTION, "cloud_armor", "waf")
    provider.surfaces = [
        traffic_of(ok=[5]),
        traffic_of("waf", role=SurfaceRole.PROTECTION, platform="cloud_armor", ok=[5]),
    ]

    def set_up(preview):
        return Policy(
            waf,
            (
                PolicyRule("1000", RuleAction.DENY, "203.0.113.0/24"),
                PolicyRule("2000", RuleAction.DENY, "a preconfigured rule", preview=preview),
            ),
        )

    provider.policy_of = {"waf": set_up(preview=False)}
    entrances = service.doors("s1", "1h")
    assert entrances.policies == (set_up(preview=False),) and entrances.changes == ()
    assert provider.asked_policies == [("s1", (waf,))]  # only the protection surfaces
    provider.policy_of = {"waf": set_up(preview=True)}
    clock.tick(minutes=11)
    (opened,) = service.doors("s1", "1h").changes
    assert (opened.entrance.surface, opened.level, opened.drifts) == (
        waf,
        Level.WATCH,
        (Drift("enforced", Shift.OPENED, items=("2000",)),),
    )
    # the badge counts it, and accepting it takes the rules as they are
    standing = next(item for item in service.standing() if item.source_id == "s1")
    assert (standing.alerts, standing.watches) == (0, 1)
    assert service.accept("s1", [opened.key]) == ()


def test_a_policy_that_cannot_be_read_is_told_and_compared_with_nothing(world):
    provider, _, service = world
    waf = Surface(SurfaceRole.PROTECTION, "cloud_armor", "waf")
    provider.surfaces = [traffic_of("waf", role=SurfaceRole.PROTECTION, platform="cloud_armor", ok=[5])]
    entrances = service.doors("s1", "1h")
    assert entrances.policies == (Policy(waf, problem="It could not be read."),)
    assert entrances.changes == ()


def test_a_surface_living_in_a_place_another_source_watches_is_left_to_it(world):
    provider, _, service = world
    mine, theirs, nobodys = (
        traffic_of("api", ok=[5]),
        traffic_of("shop", ok=[5], scope="proj-y"),  # OTHER watches proj-y
        traffic_of("lab", ok=[5], scope="proj-z"),
    )
    provider.surfaces = [mine, theirs, nobodys]
    assert service.overview("s1", "1h").surfaces == (mine, nobodys)
    assert [door.surface.name for door in service.doors("s1", "1h").doors] == ["api", "lab"]


def test_a_source_without_services_has_no_doors_to_ask_for(world):
    provider, _, service = world
    assert service.doors("s1", "6h").doors == () and provider.asked_doors == []
    assert provider.asked_routes == []
    # databases alone: their doors are read, and there is no load balancer to look for
    orders = traffic_of("orders", role=SurfaceRole.DATABASE, platform="cloud_sql", connections=[3])
    provider.surfaces = [orders]
    assert [door.surface for door in service.doors("s1", "1h").doors] == [orders.surface]
    assert provider.asked_routes == []
    with pytest.raises(NotFoundError):
        service.doors("nope", "6h")


def test_a_door_that_opens_stands_out_until_it_is_accepted(world):
    provider, clock, service = world
    api = Surface(SurfaceRole.SERVICE, "cloud_run", "api")
    provider.surfaces = [traffic_of(ok=[5])]
    provider.door_of = {"api": Door(api, Access.IDENTITY, Reach.ANYWHERE, "IAM")}
    assert service.doors("s1", "1h").changes == ()  # the first reading is the baseline
    provider.door_of = {"api": Door(api, Access.OPEN, Reach.ANYWHERE, "allUsers may invoke it")}
    assert service.doors("s1", "1h").changes == ()  # the reading is kept: nothing was compared yet
    clock.tick(minutes=11)
    (opened,) = service.doors("s1", "1h").changes
    assert (opened.entrance.surface, opened.level, opened.noticed_at) == (api, Level.ALERT, clock.now)
    assert [(drift.fact, drift.before, drift.after) for drift in opened.drifts] == [
        ("access", "identity", "open")
    ]
    # whichever window is on screen, and for the badge
    assert service.doors("s1", "7d").changes == (opened,)
    standing = {item.source_id: item for item in service.standing()}
    assert (standing["s1"].alerts, standing["s1"].exposure) == (1, (opened,))
    assert standing["s2"].exposure == ()  # the other source has its own baseline
    assert service.accept("s1", ["nope"]) == (opened,)
    assert service.accept("s1", [opened.key]) == ()
    assert service.doors("s1", "1h").changes == ()  # the kept reading does not bring it back
    clock.tick(minutes=11)
    assert service.doors("s1", "1h").changes == ()
    with pytest.raises(NotFoundError):
        service.accept("nope", ["x"])


def test_a_route_that_loses_its_policy_stands_out_and_closing_is_only_told(world):
    provider, clock, service = world
    api = Surface(SurfaceRole.SERVICE, "cloud_run", "api")
    provider.surfaces = [traffic_of(ok=[5])]
    provider.door_of = {"api": Door(api, Access.OPEN, Reach.GATEWAY, "allUsers may invoke it")}
    provider.route_map = RouteMap((Route("edge", "api-backend", "waf", "", api),))
    assert service.doors("s1", "1h").changes == ()
    provider.route_map = RouteMap((Route("edge", "api-backend", "", "Identity-Aware Proxy", api),))
    clock.tick(minutes=11)
    changes = service.doors("s1", "1h").changes
    # the route lost its policy; the door behind it now has a sign-in in front
    assert [(item.entrance.kind, item.shift, item.level) for item in changes] == [
        ("route", "opened", Level.WATCH),
        ("door", "closed", Level.INFO),
    ]
    (standing,) = [item for item in service.standing() if item.source_id == "s1"]
    assert (standing.watches, [item.entrance.name for item in standing.exposure]) == (1, ["api-backend"])


def test_routes_that_could_not_be_read_say_nothing_about_what_changed(world):
    provider, clock, service = world
    api = Surface(SurfaceRole.SERVICE, "cloud_run", "api")
    provider.surfaces = [traffic_of(ok=[5])]
    provider.door_of = {"api": Door(api, Access.OPEN, Reach.GATEWAY, "allUsers may invoke it")}
    provider.route_map = RouteMap((Route("edge", "api-backend", "waf", "Identity-Aware Proxy", api),))
    service.doors("s1", "1h")
    provider.route_map = RouteMap(
        unread={"": "No permission to read the load balancers of project 'proj-x'."}
    )
    clock.tick(minutes=11)
    assert service.doors("s1", "1h").changes == ()


def store(name, access=Access.IDENTITY, size=None):
    surface = Surface(SurfaceRole.STORAGE, "cloud_storage", name)
    return Store(Door(surface, access, Reach.ANYWHERE, "IAM"), "us-east1", size)


def test_stores_are_listed_whatever_the_traffic_and_a_new_public_one_is_an_alert(world):
    provider, clock, service = world
    provider.store_list = Stores((store("raw", size=4e12),))
    assert service.stores("s1") == provider.store_list
    assert service.doors("s1", "1h").changes == ()  # nothing has traffic, and the first list is the baseline
    provider.store_list = Stores((store("dump", Access.OPEN), store("raw", size=4e12)))
    service.stores("s1")
    assert provider.asked_stores == ["s1"]  # kept as long as the doors
    clock.tick(minutes=11)
    (opened,) = service.doors("s1", "6h").changes
    assert (opened.entrance.surface.name, opened.appeared, opened.level) == ("dump", True, Level.ALERT)
    standing = {item.source_id: item for item in service.standing()}
    assert (standing["s1"].alerts, standing["s1"].exposure) == (1, (opened,))
    # a list that cannot be read compares nothing: the bucket is not gone
    provider.store_list = Stores(
        problem="No permission to read the Cloud Storage buckets of project 'proj-x'."
    )
    clock.tick(minutes=11)
    assert service.stores("s1").problem and service.doors("s1", "1h").changes == (opened,)
    with pytest.raises(NotFoundError):
        service.stores("nope")


def test_standing_keeps_the_openings_when_the_metrics_cannot_be_read(world):
    provider, clock, service = world
    provider.store_list = Stores((store("raw"),))
    service.stores("s1")
    provider.store_list = Stores((store("raw", Access.OPEN),))
    provider.error = ShieldError("No permission to read the metrics of project 'proj-x'.")
    clock.tick(minutes=11)
    standing = {item.source_id: item for item in service.standing()}
    assert (standing["s1"].alerts, standing["s1"].problem) == (1, str(provider.error))


def test_the_baselines_of_a_deleted_source_are_dropped(world):
    provider, _, service = world
    provider.surfaces = [traffic_of(ok=[5])]
    provider.door_of = {"api": Door(Surface(SurfaceRole.SERVICE, "cloud_run", "api"), Access.OPEN)}
    service.doors("s1", "1h")
    service.doors("s2", "1h")
    assert {item.source_id for item in service._baselines.items.values()} == {"s1", "s2"}
    service._sources.items.pop("s2")
    service.standing()
    assert {item.source_id for item in service._baselines.items.values()} == {"s1"}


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
    service = ShieldService({}, InMemorySourceRepository([SOURCE]), InMemoryBaselineRepository())
    with pytest.raises(ValidationError, match="cannot read"):
        service.overview("s1", "1h")
    assert service.standing() == []


def test_a_source_turned_off_for_the_shield_is_left_out():
    provider = FakeShieldProvider()
    quiet = gcp_source("proj-quiet", id_="s3")
    quiet.off = [Feature.SHIELD]
    service = ShieldService(
        {SourceKind.GCP: provider}, InMemorySourceRepository([SOURCE, quiet]), InMemoryBaselineRepository()
    )
    assert [item.source_id for item in service.standing()] == ["s1"]
    assert [trail.source.id for trail in service.address("9.9.9.9", "1h").sources] == ["s1"]
    with pytest.raises(ValidationError, match="turned off for 'proj-quiet'"):
        service.overview("s3", "1h")
    # a surface living in its place is shown here, since nobody else watches it
    provider.surfaces = [traffic_of(ok=[100], scope="proj-quiet")]
    assert len(service.overview("s1", "6h").surfaces) == 1


def test_a_source_turned_off_or_removed_during_a_round_is_left_out_of_standing():
    class Changing(InMemorySourceRepository):
        """Lists the sources as the round found them and answers each as it is by now."""

        def get(self, source_id):
            found = super().get(source_id)
            if source_id == "s3":
                return replace(found, off=[Feature.SHIELD])
            return None if source_id == "s4" else found

    sources = Changing([SOURCE, gcp_source("proj-quiet", id_="s3"), gcp_source("proj-gone", id_="s4")])
    service = ShieldService({SourceKind.GCP: FakeShieldProvider()}, sources, InMemoryBaselineRepository())
    assert [item.source_id for item in service.standing()] == ["s1"]


def test_a_surface_living_in_a_source_the_shield_is_off_for_says_to_turn_it_on():
    quiet = gcp_source("proj-quiet", name="Quiet", id_="s3")
    quiet.off = [Feature.SHIELD]
    service = ShieldService(
        {SourceKind.GCP: FakeShieldProvider()},
        InMemorySourceRepository([SOURCE, quiet]),
        InMemoryBaselineRepository(),
    )
    elsewhere = Surface(SurfaceRole.SERVICE, "cloud_run", "api", "proj-quiet")
    with pytest.raises(ValidationError, match="turn the shield on for 'Quiet'"):
        service.behind("s1", elsewhere, None, "6h")


def data_read(reader, ago, kind=ReaderKind.PERSON, answered=True, key="", item="runs/a.txt"):
    at = ts("2026-10-31T12:00:30Z") - ago
    return DataRead(at, "raw", reader, kind, answered, key=key, item=item, id=f"{reader}-{at.isoformat()}")


def test_the_first_readers_are_met_over_the_last_week_and_a_new_one_is_a_watch():
    provider, clock = FakeShieldProvider(), Clock()
    service = ShieldService(
        {SourceKind.GCP: provider},
        InMemorySourceRepository([SOURCE]),
        InMemoryBaselineRepository(),
        clock=clock,
        reads_limit=2,
    )
    busy = [
        data_read("job@proj-x.iam.gserviceaccount.com", timedelta(minutes=n), ReaderKind.SERVICE)
        for n in range(5)
    ]
    weekly = data_read("ana@example.com", timedelta(days=5))
    provider.data_reads = [*busy, weekly]
    found = service.readers("s1", "1h")
    assert found.changes == ()  # whoever read over the last week is the baseline
    assert [reader.name for reader in found.digest.readers] == ["job@proj-x.iam.gserviceaccount.com"]
    # the busy job filled the first read: a second one read past it and met ana
    first, second = provider.asked_reads[:2]
    assert first[0] == ts("2026-10-24T12:00:30Z") and first[2] == set()
    assert second[2] == {"job@proj-x.iam.gserviceaccount.com"}
    # a newcomer is news, whatever the busy job does
    provider.data_reads.append(data_read("bob@example.com", timedelta(seconds=10)))
    clock.tick(minutes=2)
    (told,) = service.readers("s1", "1h").changes
    assert (told.key, told.appeared, told.level) == ("reader|||bob@example.com", True, Level.WATCH)
    assert provider.asked_reads[-1][2] == {"job@proj-x.iam.gserviceaccount.com", "ana@example.com"}
    standing = service.standing()
    assert (standing[0].watches, standing[0].exposure) == (1, (told,))
    assert service.accept("s1", [told.key]) == ()


def test_files_read_without_signing_in_are_an_alert(world):
    provider, clock, service = world
    provider.data_reads = [data_read("ana@example.com", timedelta(minutes=3))]
    service.readers("s1", "6h")
    provider.data_reads.append(data_read("", timedelta(minutes=1), ReaderKind.ANONYMOUS, item="index.html"))
    provider.data_reads.append(data_read("", timedelta(minutes=2), ReaderKind.ANONYMOUS, answered=False))
    clock.tick(minutes=2)
    found = service.readers("s1", "6h")
    assert [(reader.name, reader.answered, reader.refused) for reader in found.digest.readers] == [
        ("", 1, 1),
        ("ana@example.com", 1, 0),
    ]
    (told,) = found.changes
    assert (told.key, told.level) == ("reader|||", Level.ALERT)


def test_readers_are_kept_a_minute_and_compared_only_when_their_reads_are_logged(world):
    provider, clock, service = world
    provider.read_log = ReadLog(False, "Reads of Cloud Storage are not logged in this project.")
    found = service.readers("s1", "1h")
    assert found.digest.log.logged is False and service._baselines.of_source("s1") == []
    service.readers("s1", "1h")
    assert len(provider.asked_reads) == 2  # one meeting round and one reading, then kept
    provider.read_log = ReadLog(True)
    provider.reads_problem = "No permission to read the Data Access audit logs."
    clock.tick(minutes=2)
    assert service.readers("s1", "1h").digest.problem == provider.reads_problem
    assert service._baselines.of_source("s1") == []
    provider.reads_problem = ""
    clock.tick(minutes=2)
    service.readers("s1", "1h")
    assert [item.key for item in service._baselines.of_source("s1")] == ["place|||readers"]
    with pytest.raises(NotFoundError):
        service.readers("nope", "1h")
