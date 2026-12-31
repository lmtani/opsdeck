"""HTTP layer over in-memory fakes: status codes, error mapping and the
route precedence that depends on declaration order (/order, /unseen)."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from opsdeck.application.alerts import AlertService
from opsdeck.application.backup import BackupService
from opsdeck.application.deploys import DeployService
from opsdeck.application.github import GithubActivityService, GithubFeedService
from opsdeck.application.links import ImageService, LinkService
from opsdeck.application.logs import LogFilterService, LogQueryService, LogWatchService
from opsdeck.application.settings import SettingsService
from opsdeck.application.sharing import SharingService
from opsdeck.application.shield import ShieldService
from opsdeck.application.sources import SourceService
from opsdeck.application.updates import UpdateService
from opsdeck.domain.alerts import (
    AlertPolicy,
    Combiner,
    Condition,
    ConditionKind,
    LogEvidence,
    LogsRelation,
    Severity,
)
from opsdeck.domain.common import utc_now
from opsdeck.domain.deploys import Deploy, DeployKind, DeployPlatform, DeployTarget
from opsdeck.domain.errors import AlertsError, GithubError, LogProviderError, ShieldError
from opsdeck.domain.github import (
    Contribution,
    ContributionKind,
    EventContext,
    EventSubject,
    Label,
    PullStats,
    Quota,
    Reviewer,
    ReviewState,
    SubjectType,
    ThreadComment,
    WipReview,
)
from opsdeck.domain.logs import LogEntry, SeverityBand
from opsdeck.domain.shield import (
    Access,
    ChangeKind,
    DataRead,
    Door,
    Level,
    LoggedRequest,
    Policy,
    PolicyRule,
    Reach,
    ReaderKind,
    Route,
    RouteMap,
    RuleAction,
    SecurityChange,
    Store,
    Stores,
    Surface,
    SurfaceRole,
)
from opsdeck.domain.sources import Feature, SourceCheck, SourceKind
from opsdeck.domain.updates import Release
from opsdeck.presentation.api import Services, create_app
from tests.fakes import (
    FakeAlertProvider,
    FakeDeployFeed,
    FakeGithubProvider,
    FakeImageStore,
    FakeLogProvider,
    FakeReleaseFeed,
    FakeShieldProvider,
    InMemoryBaselineRepository,
    InMemoryFeedRepository,
    InMemoryFilterRepository,
    InMemoryLinkRepository,
    InMemorySettingsRepository,
    InMemorySourceRepository,
    incident_of,
    make_code_comment,
    make_event,
    make_push,
    traffic_of,
    ts,
    wip_item,
)


@pytest.fixture
def world(tmp_path):
    fakes = SimpleNamespace(
        links=InMemoryLinkRepository(),
        filters=InMemoryFilterRepository(),
        sources=InMemorySourceRepository(),
        feeds=InMemoryFeedRepository(),
        settings=InMemorySettingsRepository(),
        logs=FakeLogProvider(),
        deploys=FakeDeployFeed(),
        github=FakeGithubProvider(),
        images=FakeImageStore(),
        releases=FakeReleaseFeed(),
        shield=FakeShieldProvider(),
        alerts=FakeAlertProvider(),
        now=datetime(2026, 10, 31, 12, 0, tzinfo=UTC),
    )
    services = Services(
        links=LinkService(fakes.links),
        sources=SourceService(
            fakes.sources,
            fakes.filters,
            {
                Feature.LOGS: {SourceKind.GCP: fakes.logs},
                Feature.SHIELD: {SourceKind.GCP: fakes.shield},
                Feature.ALERTS: {SourceKind.GCP: fakes.alerts},
            },
        ),
        filters=LogFilterService(fakes.filters, fakes.sources),
        logs=LogQueryService(
            {SourceKind.GCP: fakes.logs}, fakes.sources, fakes.filters, {SourceKind.GCP: fakes.deploys}
        ),
        watch=LogWatchService(
            {SourceKind.GCP: fakes.logs}, fakes.sources, fakes.filters, clock=lambda: fakes.now
        ),
        settings=SettingsService(fakes.settings),
        images=ImageService(fakes.images),
        github_feeds=GithubFeedService(fakes.feeds),
        github=GithubActivityService(fakes.github, fakes.feeds),
        sharing=SharingService(
            fakes.links, fakes.filters, fakes.sources, fakes.feeds, ImageService(fakes.images)
        ),
        backup=BackupService(
            fakes.links, fakes.sources, fakes.filters, fakes.feeds, fakes.settings, ImageService(fakes.images)
        ),
        updates=UpdateService(fakes.releases, current="0.2.0"),
        deploys=DeployService({SourceKind.GCP: fakes.deploys}, fakes.sources),
        shield=ShieldService(
            {SourceKind.GCP: fakes.shield},
            fakes.sources,
            InMemoryBaselineRepository(),
            clock=lambda: fakes.now,
        ),
        alerts=AlertService(
            {SourceKind.GCP: fakes.alerts},
            fakes.sources,
            clock=lambda: fakes.now,
            log_providers={SourceKind.GCP: fakes.logs},
        ),
    )
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<h1>ok</h1>")
    app = create_app(services, web_dir=web, images_dir=tmp_path / "images")
    fakes.client = TestClient(app)
    return fakes


def add_source(world, project="p"):
    return world.client.post("/api/sources", json={"name": project, "config": {"project": project}}).json()


# ----- app shell -------------------------------------------------------------


def test_health_reports_each_provider(world):
    add_source(world)
    assert world.client.get("/api/health").json() == {"status": "ok", "logs": True, "github": True}
    world.logs.available = False
    assert world.client.get("/api/health").json()["logs"] is False


def test_static_frontend_is_served_after_the_api_with_no_cache(world):
    page = world.client.get("/")
    assert page.status_code == 200 and "<h1>ok</h1>" in page.text
    assert world.client.get("/api/health").headers["cache-control"] == "no-cache"


# ----- links -----------------------------------------------------------------


def test_links_crud_and_error_mapping(world):
    client = world.client
    created = client.post("/api/links", json={"title": " Console ", "url": "https://x"})
    assert created.status_code == 201
    link = created.json()
    assert link["title"] == "Console" and link["id"]

    assert client.post("/api/links", json={"title": "", "url": "https://x"}).status_code == 422
    missing_url = client.post("/api/links", json={"title": "ok"})
    assert missing_url.status_code == 422
    assert missing_url.json()["detail"] == "URL is required"

    assert [item["id"] for item in client.get("/api/links").json()] == [link["id"]]
    assert client.put("/api/links/ghost", json={"title": "a", "url": "b"}).status_code == 404
    assert client.delete(f"/api/links/{link['id']}").status_code == 204
    assert client.delete(f"/api/links/{link['id']}").status_code == 404


def test_links_order_route_wins_over_the_id_route(world):
    client = world.client
    ids = [client.post("/api/links", json={"title": t, "url": "u"}).json()["id"] for t in "abc"]
    response = client.put("/api/links/order", json={"ids": [ids[2], ids[0], ids[1]]})
    assert response.status_code == 204  # not a 404 for a link called "order"
    assert [item["id"] for item in client.get("/api/links").json()] == [ids[2], ids[0], ids[1]]


def test_links_have_no_command_route(world):
    """Command cards are gone: nothing on the server launches programs."""
    link = world.client.post("/api/links", json={"title": "Console", "url": "https://x"}).json()
    assert "kind" not in link and "command" not in link
    assert world.client.post(f"/api/links/{link['id']}/run").status_code in (404, 405)


# ----- logs ------------------------------------------------------------------


def test_a_source_is_checked_before_it_is_saved(world):
    client = world.client
    ok = client.post("/api/sources/check", json={"kind": "gcp", "config": {"project": " p-prod "}})
    assert ok.json() == {
        "ok": True,
        "checks": [
            {"feature": "logs", "ok": True, "message": "", "notes": []},
            {"feature": "shield", "ok": True, "message": "", "notes": []},
            {"feature": "alerts", "ok": True, "message": "", "notes": []},
        ],
    }
    assert world.logs.checked[-1].config == world.shield.checked[-1].config == {"project": "p-prod"}
    world.logs.check_result = SourceCheck(ok=False, message="Project 'p' was not found")
    world.shield.check_result = SourceCheck(ok=True, notes=("The buckets cannot be read: grant x",))
    failed = client.post("/api/sources/check", json={"config": {"project": "p"}})
    assert failed.status_code == 200 and failed.json() == {
        "ok": False,
        "checks": [
            {"feature": "logs", "ok": False, "message": "Project 'p' was not found", "notes": []},
            {
                "feature": "shield",
                "ok": True,
                "message": "",
                "notes": ["The buckets cannot be read: grant x"],
            },
            {"feature": "alerts", "ok": True, "message": "", "notes": []},
        ],
    }
    # a feature turned off is not asked
    only = client.post("/api/sources/check", json={"config": {"project": "p"}, "off": ["logs"]}).json()
    assert only["ok"] and [check["feature"] for check in only["checks"]] == ["shield", "alerts"]
    unknown = client.post("/api/sources/check", json={"config": {"project": "p"}, "off": ["x"]})
    assert unknown.status_code == 422
    assert client.post("/api/sources/check", json={"config": {}}).status_code == 422
    assert client.get("/api/sources").json() == []  # checking saves nothing


def test_sources_crud(world):
    client = world.client
    assert client.get("/api/health").json()["logs"] is None  # no sources yet: nothing to check
    created = client.post("/api/sources", json={"name": "prod", "config": {"project": "p-prod"}})
    assert created.status_code == 201
    source = created.json()
    assert (source["kind"], source["config"], source["off"]) == ("gcp", {"project": "p-prod"}, [])
    assert client.get("/api/health").json()["logs"] is True

    assert client.post("/api/sources", json={"name": "x", "config": {}}).status_code == 422
    assert client.post("/api/sources", json={"name": "x", "kind": "aws", "config": {}}).status_code == 422
    assert client.post("/api/sources", json={"name": "PROD", "config": {"project": "q"}}).status_code == 422

    renamed = client.put(f"/api/sources/{source['id']}", json={"name": "live", "config": {"project": "q"}})
    assert renamed.json()["name"] == "live" and renamed.json()["config"] == {"project": "q"}
    assert client.put("/api/sources/ghost", json={"name": "a", "config": {"project": "q"}}).status_code == 404

    client.post("/api/filters", json={"name": "a", "source_id": source["id"]})
    in_use = client.delete(f"/api/sources/{source['id']}")
    assert in_use.status_code == 422 and "1 filter still uses 'live'" in in_use.json()["detail"]
    other = add_source(world, "other")
    assert client.delete(f"/api/sources/{other['id']}").status_code == 204
    assert [item["name"] for item in client.get("/api/sources").json()] == ["live"]


def test_a_source_is_turned_off_for_a_feature(world):
    client = world.client
    source = client.post(
        "/api/sources", json={"name": "prod", "config": {"project": "p"}, "off": ["shield"]}
    ).json()
    assert source["off"] == ["shield"]
    url, body = f"/api/sources/{source['id']}", {"name": "prod", "config": {"project": "p"}}
    assert client.put(url, json=body).json()["off"] == ["shield"]  # not named: kept
    # the shield leaves it out, of the badge and when asked for it
    assert client.get("/api/shield/standing").json() == []
    refused = client.get(f"/api/shield/sources/{source['id']}")
    assert refused.status_code == 422 and "turned off for 'prod'" in refused.json()["detail"]
    assert client.put(url, json={**body, "off": []}).json()["off"] == []
    assert client.get(f"/api/shield/sources/{source['id']}").status_code == 200
    # the logs stay on while a filter reads it
    client.post("/api/filters", json={"name": "a", "source_id": source["id"]})
    kept = client.put(url, json={**body, "off": ["logs"]})
    assert kept.status_code == 422 and "turning its logs off" in kept.json()["detail"]


def test_filters_crud_and_order_route(world):
    client = world.client
    source = add_source(world)["id"]
    first = client.post("/api/filters", json={"name": "a", "source_id": source, "expression": "e"}).json()
    second = client.post("/api/filters", json={"name": "b", "source_id": source}).json()
    assert client.post("/api/filters", json={"name": "x", "source_id": ""}).status_code == 422
    assert client.post("/api/filters", json={"name": "x", "source_id": "ghost"}).status_code == 422
    assert client.put("/api/filters/order", json={"ids": [second["id"], first["id"]]}).status_code == 204
    assert [f["name"] for f in client.get("/api/filters").json()] == ["b", "a"]
    updated = client.put(f"/api/filters/{first['id']}", json={"name": "c", "source_id": source}).json()
    assert updated["name"] == "c" and updated["source_id"] == source
    assert client.delete(f"/api/filters/{first['id']}").status_code == 204
    assert client.put("/api/filters/ghost", json={"name": "c", "source_id": source}).status_code == 404


def test_watched_filters_report_new_entries_until_opened(world):
    client = world.client
    source = add_source(world)["id"]
    saved = client.post("/api/filters", json={"name": "a", "source_id": source}).json()
    assert saved["watch"] is False and saved["last_seen_at"] is None
    assert client.get("/api/filters/unseen").json() == []  # beats /api/filters/{id}

    watched = client.put(f"/api/filters/{saved['id']}/watch", json={"watch": True}).json()
    assert watched["watch"] is True and watched["last_seen_at"] == "2026-10-31T12:00:00Z"
    world.logs.entries = [LogEntry(timestamp="2026-10-31T12:01:00Z", severity="WARNING", summary="w")]
    world.now += timedelta(minutes=3)
    [status] = client.get("/api/filters/unseen").json()
    assert (status["filter_id"], status["warning"], status["total"], status["capped"]) == (
        saved["id"],
        1,
        1,
        False,
    )
    assert (status["since"], status["until"]) == ("2026-10-31T12:00:00Z", "2026-10-31T12:02:00Z")

    world.now += timedelta(minutes=1)
    assert client.post(f"/api/filters/{saved['id']}/seen").json()["last_seen_at"] == "2026-10-31T12:04:00Z"
    assert client.get("/api/filters/unseen").json()[0]["total"] == 0
    # the watch state is the user's own: it does not travel in shared files
    bundle = client.post("/api/share/export", json={"filters": [saved["id"]]}).json()
    assert "watch" not in bundle["log_filters"][0] and "last_seen_at" not in bundle["log_filters"][0]

    world.now += timedelta(minutes=1)
    up_to = client.post(f"/api/filters/{saved['id']}/seen", json={"seen_at": "2026-10-31T12:04:30Z"})
    assert up_to.json()["last_seen_at"] == "2026-10-31T12:04:30Z"

    assert client.put("/api/filters/ghost/watch", json={"watch": True}).status_code == 404
    assert client.post("/api/filters/ghost/seen").status_code == 404


def test_log_query_saved_refined_ad_hoc_and_failures(world):
    client = world.client
    source = add_source(world, "proj-x")["id"]
    saved = client.post(
        "/api/filters",
        json={"name": "a", "source_id": source, "expression": "e", "freshness": "6h", "limit": 25},
    ).json()
    result = client.post(f"/api/filters/{saved['id']}/query").json()
    assert result["command"] == "fake --project=proj-x"
    assert result["console_url"] == "https://console.example/proj-x"
    assert (result["source_id"], result["expression"]) == (source, "e")
    assert [e["summary"] for e in result["entries"]] == ["boom"]
    assert (world.logs.last_query.freshness, world.logs.last_query.limit) == ("6h", 25)

    refined = client.post(
        f"/api/filters/{saved['id']}/query",
        json={"refinements": [{"path": ["httpRequest", "status"], "value": 500, "negate": True}]},
    ).json()
    assert refined["expression"] == "e AND httpRequest.status!=500"
    [refinement] = world.logs.last_query.refinements
    assert (refinement.path, refinement.value, refinement.negate) == (("httpRequest", "status"), 500, True)
    bad = client.post(f"/api/filters/{saved['id']}/query", json={"refinements": [{"path": [], "value": "x"}]})
    assert bad.status_code == 422

    # the new entries of a watched filter: an explicit range and bands
    span = {"since": "2026-10-29T14:00:00Z", "until": "2026-10-31T12:00:00Z"}
    client.post(f"/api/filters/{saved['id']}/query", json={**span, "bands": ["warning", "error"]})
    assert world.logs.last_query.bands == (SeverityBand.ERROR, SeverityBand.WARNING)
    assert world.logs.last_query.time_range.start.isoformat() == "2026-10-29T14:00:00+00:00"
    half = client.post(f"/api/filters/{saved['id']}/query", json={"since": span["since"]})
    backwards = client.post(
        f"/api/filters/{saved['id']}/query", json={"since": span["until"], "until": span["since"]}
    )
    unknown = client.post(f"/api/filters/{saved['id']}/query", json={"bands": ["fatal"]})
    assert (half.status_code, backwards.status_code, unknown.status_code) == (422, 422, 422)

    assert client.post("/api/filters/ghost/query").status_code == 404
    ad_hoc = client.post("/api/logs/query", json={"source_id": source, "expression": "x"})
    assert ad_hoc.status_code == 200 and world.logs.last_query.expression == "x"
    assert client.post("/api/logs/query", json={"source_id": "ghost", "expression": "x"}).status_code == 404

    world.logs.error = LogProviderError("gcloud fora")
    failed = client.post("/api/logs/query", json={"source_id": source, "expression": ""})
    assert failed.status_code == 502 and failed.json()["detail"] == "gcloud fora"


def test_a_query_names_its_deploy_targets_and_deploys_are_read_for_them(world):
    client = world.client
    source = add_source(world)["id"]
    world.logs.entries = [
        LogEntry("2026-10-30T12:00:00Z", "ERROR", "boom", "svc", {"name": "api"}),
        LogEntry("2026-10-30T12:01:00Z", "INFO", "ok", "other", {}),
    ]
    result = client.post("/api/logs/query", json={"source_id": source, "expression": "x"}).json()
    assert result["deploy_targets"] == [{"platform": "cloud_run", "name": "api"}]

    api = DeployTarget(DeployPlatform.CLOUD_RUN, "api")
    world.deploys.items = [
        Deploy(api, ts("2026-10-30T11:58:00Z"), DeployKind.DEPLOY, revision="api-00042", actor="ci@x")
    ]
    body = {
        "source_id": source,
        "targets": result["deploy_targets"],
        "start": "2026-10-30T00:00:00Z",
        "end": "2026-10-31T00:00:00Z",
    }
    [deploy] = client.post("/api/deploys", json=body).json()
    assert deploy["target"] == {"platform": "cloud_run", "name": "api"}
    assert (deploy["revision"], deploy["kind"], deploy["live"]) == ("api-00042", "deploy", True)

    assert client.post("/api/deploys", json={**body, "source_id": "ghost"}).status_code == 404
    backwards = {**body, "start": body["end"], "end": body["start"]}
    assert client.post("/api/deploys", json=backwards).status_code == 422
    unknown = {**body, "targets": [{"platform": "lambda", "name": "x"}]}
    assert client.post("/api/deploys", json=unknown).status_code == 422
    world.deploys.error = LogProviderError("no audit log")
    assert client.post("/api/deploys", json=body).status_code == 502


# ----- github ----------------------------------------------------------------


def test_github_feeds_crud_seen_and_fixed_routes(world):
    client = world.client
    created = client.post(
        "/api/github/feeds", json={"name": "Core", "org": "acme", "repos": ["core", "acme/api"]}
    )
    assert created.status_code == 201
    feed = created.json()
    assert feed["repos"] == ["core", "api"] and feed["last_seen_at"].endswith("Z")
    assert client.post("/api/github/feeds", json={"name": "x", "org": "not an org"}).status_code == 422

    other = client.post("/api/github/feeds", json={"name": "Org", "org": "acme"}).json()
    assert client.put("/api/github/feeds/order", json={"ids": [other["id"], feed["id"]]}).status_code == 204
    assert [f["name"] for f in client.get("/api/github/feeds").json()] == ["Org", "Core"]

    seen = client.post(f"/api/github/feeds/{feed['id']}/seen", json={"seen_at": "2099-01-01T00:00:00Z"})
    assert seen.json()["last_seen_at"] == "2099-01-01T00:00:00Z"
    assert client.post(f"/api/github/feeds/{feed['id']}/seen", json={"seen_at": "ontem"}).status_code == 422

    world.github.org["acme"] = [make_event(1, at="2100-01-01T00:00:00Z")]
    unseen = client.get("/api/github/feeds/unseen")
    assert unseen.status_code == 200 and unseen.json()[other["id"]] == 1

    assert (
        client.put(f"/api/github/feeds/{feed['id']}", json={"name": "C2", "org": "acme"}).json()["name"]
        == "C2"
    )
    assert client.delete(f"/api/github/feeds/{feed['id']}").status_code == 204
    assert client.delete(f"/api/github/feeds/{feed['id']}").status_code == 404


def test_github_events_query_and_repos(world):
    client = world.client
    world.github.org["acme"] = [make_event(1, "pr", at="2026-10-22T10:00:00Z")]
    feed = client.post("/api/github/feeds", json={"name": "Org", "org": "acme"}).json()

    by_feed = client.post(f"/api/github/feeds/{feed['id']}/query").json()
    assert [e["id"] for e in by_feed["events"]] == ["1"] and by_feed["viewer"] == "alice"
    assert by_feed["unseen"] == 0 and by_feed["events"][0]["is_new"] is False  # created "caught up"
    world.github.org["acme"].append(make_event(9, "pr", at="2100-01-01T00:00:00Z"))
    fresh = client.post(f"/api/github/feeds/{feed['id']}/query").json()
    assert fresh["unseen"] == 1 and [e["is_new"] for e in fresh["events"]] == [True, False]
    # the details value object is serialized as a plain object the UI can read
    world.github.org["acme"].append(make_push(2, "2026-10-22T11:00:00Z"))
    events = client.post(f"/api/github/feeds/{feed['id']}/query").json()["events"]
    push = next(e for e in events if e["id"] == "2")
    assert (push["kind"], push["source"], push["is_pull"]) == ("push", "events", False)
    assert push["details"] == {"before": "b", "head": "h", "heads": ["h"], "commits": []}
    assert client.post("/api/github/feeds/ghost/query").status_code == 404
    assert client.post("/api/github/events/query", json={}).status_code == 422  # org is required

    ad_hoc = client.post("/api/github/events/query", json={"org": "acme", "event_kinds": ["pr"]})
    assert ad_hoc.status_code == 200 and len(ad_hoc.json()["events"]) == 2  # the PRs, not the push
    assert ad_hoc.json()["unseen"] == 0  # ad hoc: no mark to compare with
    assert client.post("/api/github/events/query", json={"org": "bad org"}).status_code == 422

    world.github.repos[("acme", "core")] = GithubError("GitHub token is invalid")
    failed = client.post("/api/github/events/query", json={"org": "acme", "repos": ["core"]})
    assert failed.status_code == 502 and "token" in failed.json()["detail"]

    preview = client.post(
        "/api/github/feeds/preview",
        json={
            "org": "acme",
            "repos": ["core", "acme/api", "https://github.com/acme/web.git", "CORE"],
            "event_kinds": ["review", "pr"],
        },
    )
    assert preview.status_code == 200
    assert preview.json() == {
        "org": "acme",
        "repos": ["core", "api", "web"],
        "event_kinds": ["pr", "review"],
        "hide_own": False,
        "hide_bots": True,
    }
    bad = client.post("/api/github/feeds/preview", json={"org": "acme", "repos": ["other/x"]})
    assert bad.status_code == 422 and "does not belong" in bad.json()["detail"]

    assert client.get("/api/github/orgs/acme/repos").json() == []
    assert client.get("/api/github/orgs/bad%20org/repos").status_code == 422


# ----- settings & images -----------------------------------------------------


def test_settings_roundtrip(world):
    client = world.client
    defaults = client.get("/api/settings").json()
    assert (defaults["theme"], defaults["polling"]) == ("midnight", True)
    assert (defaults["logs_every"], defaults["github_every"], defaults["feed_refresh_every"]) == (
        120,
        300,
        60,
    )
    assert defaults["every_choices"]["feed_refresh_every"] == [30, 60, 120, 300]  # for the menus
    saved = client.put("/api/settings", json={"theme": "paper"}).json()
    assert (saved["theme"], saved["polling"]) == ("paper", True)
    assert world.settings.load().theme == "paper"


def test_settings_update_is_partial(world):
    client = world.client
    client.put("/api/settings", json={"theme": "paper"})
    paused = client.put("/api/settings", json={"polling": False}).json()
    assert (paused["theme"], paused["polling"]) == ("paper", False)
    # saving the theme alone, as the theme picker does, keeps polling paused
    assert client.put("/api/settings", json={"theme": "ember"}).json()["polling"] is False


def test_settings_intervals_take_only_the_offered_choices(world):
    client = world.client
    assert client.put("/api/settings", json={"logs_every": 600}).json()["logs_every"] == 600
    bad = client.put("/api/settings", json={"logs_every": 5, "theme": "paper"})
    assert bad.status_code == 422 and "logs_every" in bad.json()["detail"]
    kept = world.settings.load()
    assert (kept.logs_every, kept.theme) == (600, "midnight")  # nothing changed


def test_backup_download_check_and_restore(world):
    client = world.client
    client.post("/api/links", json={"title": "Console", "url": "https://console.cloud.google.com"})
    client.put("/api/settings", json={"theme": "paper"})

    download = client.get("/api/backup")
    assert download.status_code == 200
    disposition = download.headers["content-disposition"]  # named after the day it was made
    assert disposition.startswith('attachment; filename="opsdeck-backup-') and disposition.endswith('.json"')
    backup = download.json()
    assert backup["opsdeck_backup"] == 1 and backup["settings"]["theme"] == "paper"

    client.post("/api/links", json={"title": "Later", "url": "https://later.example"})
    client.put("/api/settings", json={"theme": "ember"})
    check = client.post("/api/backup/check", json=backup).json()
    assert (check["links"], check["log_filters"]) == (1, 0)
    assert len(world.links.list_all()) == 2  # a check writes nothing

    restored = client.post("/api/backup/restore", json=backup)
    assert restored.status_code == 200 and restored.json()["links"] == 1
    assert [link.title for link in world.links.list_all()] == ["Console"]
    assert world.settings.load().theme == "paper"

    bad = client.post("/api/backup/restore", json={"opsdeck": 2, "links": []})
    assert bad.status_code == 422 and "export of chosen items" in bad.json()["detail"]
    assert client.post("/api/backup/check", json=[1, 2]).status_code == 422


def test_image_upload(world):
    client = world.client
    ok = client.post("/api/images", files={"file": ("foto.PNG", b"\x89PNG", "image/png")})
    assert ok.status_code == 201 and ok.json() == {"url": "/images/1.png"}
    bad = client.post("/api/images", files={"file": ("run.sh", b"#!", "text/plain")})
    assert bad.status_code == 422 and "Unsupported format" in bad.json()["detail"]


def test_unexpected_errors_return_a_readable_reason(world):
    world.logs.error = OSError("Project was not passed and could not be determined")
    source = add_source(world)["id"]
    saved = world.client.post("/api/filters", json={"name": "a", "source_id": source}).json()
    response = TestClient(world.client.app, raise_server_exceptions=False).post(
        f"/api/filters/{saved['id']}/query"
    )
    assert response.status_code == 500
    assert (
        response.json()["detail"]
        == "Unexpected server error (OSError): Project was not passed and could not be determined"
    )


def test_github_token_status_route(world):
    status = world.client.get("/api/github/token").json()
    assert status == {
        "kind": "other",
        "login": "",
        "scopes": None,
        "usable": True,
        "problems": [],
        "notes": [],
    }


def test_github_event_context_route(world):
    client = world.client
    subject = EventSubject(SubjectType.REVIEW_COMMENT, "acme/core", item_id=5)
    world.github.contexts[subject] = EventContext(
        subject=subject, author="bob", body_html="<p>full</p>", path="a.py", line=3, diff_hunk="@@ +1 @@"
    )
    body = {"type": "review_comment", "repo": "acme/core", "item_id": 5}
    ok = client.post("/api/github/events/context", json=body)
    assert ok.status_code == 200
    assert ok.json()["body_html"] == "<p>full</p>" and ok.json()["subject"] == {**body, "number": 0}
    assert (ok.json()["path"], ok.json()["line"], ok.json()["diff_hunk"]) == ("a.py", 3, "@@ +1 @@")
    gone = client.post("/api/github/events/context", json={**body, "item_id": 6})
    assert gone.status_code == 404 and "no longer exists" in gone.json()["detail"]
    assert client.post("/api/github/events/context", json={**body, "item_id": 0}).status_code == 422
    assert client.post("/api/github/events/context", json={**body, "repo": "acme/.."}).status_code == 422
    assert client.post("/api/github/events/context", json={**body, "type": "wiki"}).status_code == 422


def test_github_events_expose_their_subject(world):
    client = world.client
    world.github.org["acme"] = [make_code_comment(1, "2026-10-22T10:00:00Z")]
    events = client.post("/api/github/events/query", json={"org": "acme"}).json()["events"]
    assert events[0]["subject"] == {"type": "review_comment", "repo": "acme/core", "number": 0, "item_id": 2}


def test_github_event_context_carries_the_thread_and_pull_stats(world):
    client = world.client
    comment = EventSubject(SubjectType.REVIEW_COMMENT, "acme/core", item_id=5)
    world.github.contexts[comment] = EventContext(
        subject=comment, thread=(ThreadComment(id=4, author="bob"), ThreadComment(id=5, author="carol"))
    )
    pull = EventSubject(SubjectType.PULL, "acme/core", number=12)
    world.github.contexts[pull] = EventContext(
        subject=pull,
        pull=PullStats(
            additions=3, labels=(Label("bug", "d73a4a"),), reviewers=(Reviewer("bob", ReviewState.APPROVED),)
        ),
    )
    thread = client.post(
        "/api/github/events/context", json={"type": "review_comment", "repo": "acme/core", "item_id": 5}
    )
    assert [c["id"] for c in thread.json()["thread"]] == [4, 5] and thread.json()["pull"] is None
    stats = client.post(
        "/api/github/events/context", json={"type": "pull", "repo": "acme/core", "number": 12}
    ).json()
    assert stats["pull"]["additions"] == 3 and stats["pull"]["labels"] == [{"name": "bug", "color": "d73a4a"}]
    assert stats["pull"]["reviewers"] == [{"login": "bob", "state": "approved"}]


def test_github_feed_contributions_route(world):
    client = world.client
    feed = client.post("/api/github/feeds", json={"name": "Org", "org": "acme"}).json()
    world.github.contributed = [Contribution("bob", ContributionKind.PR, "acme/core", utc_now(), "")]
    world.github.quota = Quota(remaining=4000, limit=5000)

    body = client.post(f"/api/github/feeds/{feed['id']}/contributions", json={"days": 7, "tz": "UTC"}).json()
    assert body["counts"] == [
        {"login": "bob", "day": body["until"], "kind": "pr", "repo": "acme/core", "count": 1}
    ]
    assert (body["rate_remaining"], body["rate_limit"], body["viewer"]) == (4000, 5000, "alice")
    url = f"/api/github/feeds/{feed['id']}/contributions"
    assert client.post(url, json={"days": 7, "tz": "Nowhere/Here"}).status_code == 422
    assert client.post("/api/github/feeds/ghost/contributions", json={}).status_code == 404
    world.github.contributed = GithubError("GitHub GraphQL failed: boom")
    assert client.post(url, json={}).status_code == 502


def test_github_feed_wip_route(world):
    client = world.client
    feed = client.post("/api/github/feeds", json={"name": "Org", "org": "acme"}).json()
    review = WipReview("ana", ReviewState.APPROVED, utc_now())
    world.github.wip = [
        wip_item(decision=ReviewState.APPROVED, reviews=(review,), requested=("acme/platform",))
    ]
    world.github.quota = Quota(remaining=4000, limit=5000)
    url = f"/api/github/feeds/{feed['id']}/wip"

    body = client.post(url, json={"days": 14}).json()
    (item,) = body["items"]
    assert (item["kind"], item["stage"], item["waits_on_reviewers"]) == ("pull", "approved", False)
    assert item["stage_since"] == item["reviews"][0]["at"] and item["requested"] == ["acme/platform"]
    assert (body["rate_remaining"], body["rate_limit"], body["viewer"]) == (4000, 5000, "alice")
    assert client.post(url, json={"days": 0}).status_code == 422
    assert client.post("/api/github/feeds/ghost/wip", json={}).status_code == 404
    world.github.wip = GithubError("GitHub GraphQL failed: boom")
    assert client.post(url, json={}).status_code == 502


def test_github_feed_contribution_day_route(world):
    client = world.client
    feed = client.post("/api/github/feeds", json={"name": "Org", "org": "acme"}).json()
    review = Contribution(
        "ana",
        ContributionKind.REVIEW,
        "acme/core",
        utc_now(),
        number=7,
        title="Add it",
        url="https://github.com/acme/core/pull/7#pullrequestreview-1",
        review_state=ReviewState.APPROVED,
    )
    world.github.contributed = [review]
    url = f"/api/github/feeds/{feed['id']}/contributions/day"
    today = client.post(f"/api/github/feeds/{feed['id']}/contributions", json={"days": 7}).json()["until"]

    (item,) = client.post(url, json={"days": 7, "login": "ana", "day": today}).json()
    assert (item["kind"], item["number"], item["title"], item["review_state"]) == (
        "review",
        7,
        "Add it",
        "approved",
    )
    assert client.post(url, json={"days": 7, "login": "ana", "day": "2000-01-01"}).status_code == 422
    assert client.post(url, json={"days": 7, "day": today}).status_code == 422  # login is required


# ----- sharing ---------------------------------------------------------------


def test_share_export_check_and_import_round_trip(world):
    client = world.client
    source = add_source(world)["id"]
    created = client.post("/api/filters", json={"name": "errors", "source_id": source}).json()
    bundle = client.post("/api/share/export", json={"filters": [created["id"]]}).json()
    assert bundle["opsdeck"] == 2
    assert bundle["log_filters"][0]["source"] == {"name": "p", "kind": "gcp", "config": {"project": "p"}}
    assert bundle["log_filters"][0]["name"] == "errors"
    assert "id" not in bundle["log_filters"][0]

    checks = client.post("/api/share/check", json=bundle).json()
    assert checks == [
        {
            "type": "filter",
            "index": 0,
            "name": "errors",
            "detail": "p",
            "status": "conflict",
            "error": "",
        }
    ]

    choice = {"type": "filter", "index": 0, "action": "create"}
    result = client.post("/api/share/import", json={"bundle": bundle, "choices": [choice]}).json()
    assert result["replaced"] == [] and result["created"][0]["type"] == "filter"
    assert [f["name"] for f in client.get("/api/filters").json()] == ["errors", "errors (2)"]


def test_share_errors_map_to_http(world):
    client = world.client
    assert client.post("/api/share/export", json={"links": ["nope"]}).status_code == 404
    not_export = client.post("/api/share/check", json={"links": []})
    assert not_export.status_code == 422
    assert not_export.json()["detail"] == "Not an OpsDeck export"
    bad = {"opsdeck": 1, "links": [{"title": "x"}]}
    choice = {"type": "link", "index": 0, "action": "create"}
    rejected = client.post("/api/share/import", json={"bundle": bad, "choices": [choice]})
    assert rejected.status_code == 422
    assert rejected.json()["detail"] == "Link 'x': URL is required"


def test_version_without_a_release(world):
    assert world.client.get("/api/version").json() == {
        "current": "0.2.0",
        "latest": None,
        "newer": False,
        "url": None,
        "published_at": None,
        "service": False,
    }


def test_version_with_a_release(tmp_path):
    feed = FakeReleaseFeed(Release("0.3.0", "https://github.com/lmtani/opsdeck/releases/tag/v0.3.0"))
    services = SimpleNamespace(updates=UpdateService(feed, current="0.2.0"))
    web = tmp_path / "web"
    web.mkdir()
    client = TestClient(create_app(services, web_dir=web, images_dir=tmp_path / "images"))  # type: ignore[arg-type]
    body = client.get("/api/version").json()
    assert (body["latest"], body["newer"]) == ("0.3.0", True)
    assert body["url"].endswith("/v0.3.0")


# ----- shield ------------------------------------------------------------------


def test_shield_overview_draws_the_surfaces_and_flags_what_stands_out(world):
    source = add_source(world)["id"]
    world.shield.surfaces = [
        traffic_of(
            "api", ok=[100] * 72, client_error=[10] * 72, usual={"ok": [7000] * 7, "client_error": [20] * 7}
        )
    ]
    body = world.client.get(f"/api/shield/sources/{source}", params={"window": "6h"}).json()
    assert (body["window"], body["bucket_seconds"], body["season_seconds"]) == ("6h", 300, 86400)
    assert (body["start"], body["end"]) == ("2026-10-31T05:58:00Z", "2026-10-31T11:58:00Z")  # 2 min of lag
    surface = body["surfaces"][0]
    assert surface["surface"] == {"role": "service", "platform": "cloud_run", "name": "api", "scope": ""}
    assert (surface["totals"]["client_error"], surface["usual"]["client_error"]) == (720, 20)
    assert (surface["requests"], len(surface["series"]["ok"])) == (7920, 72)
    assert [(item["kind"], item["level"], item["observed"]) for item in body["signals"]] == [
        ("client_errors", "alert", 720)
    ]
    assert body["signals"][0]["logs_url"] == "https://console.example/p/api/client_error"
    assert (body["signals"][0]["usual"], body["signals"][0]["reference"]) == (20, 20)
    judged = {item["kind"]: item for item in surface["judged"]}
    assert set(judged) == {"client_errors", "traffic"}  # one per kind the surface has
    assert judged["client_errors"] == {
        "kind": "client_errors",
        "verdict": "flagged",
        "observed": 720,
        "history": [20] * 7,
        "ages": [1, 2, 3, 4, 5, 6, 7],
        "usual": 20,
        "reference": 20,
        "reference_ago": 2,  # the second highest of seven equal seasons
        "set_aside": [],
        "watch_at": pytest.approx(73.48, abs=0.01),
        "alert_at": 200,
        "level": "alert",
    }
    assert judged["traffic"]["verdict"] == "usual"


def test_shield_rejects_an_unknown_window_and_an_unknown_source(world):
    source = add_source(world)["id"]
    assert world.client.get(f"/api/shield/sources/{source}", params={"window": "2h"}).status_code == 422
    assert world.client.get("/api/shield/sources/nope").status_code == 404
    assert world.client.get("/api/shield/sources/nope/changes").status_code == 404
    assert world.client.get("/api/shield/sources/nope/refused").status_code == 404


def test_a_shield_backend_failure_is_a_502_and_standing_reports_it_per_source(world):
    source = add_source(world)["id"]
    world.shield.error = ShieldError("No permission to read the metrics of project 'p'.")
    response = world.client.get(f"/api/shield/sources/{source}")
    assert response.status_code == 502
    assert "roles" not in response.json()["detail"] and "No permission" in response.json()["detail"]
    standing = world.client.get("/api/shield/standing").json()
    assert standing == [
        {
            "source_id": source,
            "alerts": 0,
            "watches": 0,
            "signals": [],
            "exposure": [],
            "problem": world.shield.error.args[0],
        }
    ]


def test_shield_standing_counts_the_last_hours_signals(world):
    source = add_source(world)["id"]
    world.shield.surfaces = [
        traffic_of("api", ok=[0] * 60, server_error=[5] * 60, usual={"server_error": [3] * 7})
    ]
    standing = world.client.get("/api/shield/standing").json()
    assert [(item["source_id"], item["alerts"], item["watches"]) for item in standing] == [(source, 1, 0)]
    assert standing[0]["signals"][0]["kind"] == "server_errors"
    assert world.shield.frames[0][1].window == "1h"


def test_shield_changes_and_refused(world):
    source = add_source(world)["id"]
    world.shield.change_log = [
        SecurityChange(
            ts("2026-10-30T09:00:00Z"), ChangeKind.PUBLIC, Level.ALERT, "Granted x to allUsers", "svc", "a@x"
        ),
        SecurityChange(ts("2026-10-01T09:00:00Z"), ChangeKind.ACCESS, Level.INFO, "too old"),
    ]
    log = world.client.get(f"/api/shield/sources/{source}/changes").json()
    assert (log["start"], log["end"]) == ("2026-10-24T12:00:00Z", "2026-10-31T12:00:00Z")
    assert [(item["kind"], item["level"], item["summary"], item["actor"]) for item in log["changes"]] == [
        ("public", "alert", "Granted x to allUsers", "a@x")
    ]

    api = Surface(SurfaceRole.SERVICE, "cloud_run", "api")
    world.shield.failed = [
        LoggedRequest(ts("2026-10-31T11:00:00Z"), api, "9.9.9.9", "GET", "/.env", 404, tags=("secrets",)),
        LoggedRequest(ts("2026-10-31T11:01:00Z"), api, "9.9.9.9", "GET", "/x", 404),
        LoggedRequest(ts("2026-10-31T11:02:00Z"), api, "8.8.8.8", "POST", "/x", 401),
    ]
    world.shield.capped = True
    digest = world.client.get(f"/api/shield/sources/{source}/refused", params={"window": "1h"}).json()
    assert (digest["total"], digest["capped"], digest["since"]) == (3, True, "2026-10-31T11:00:00Z")
    assert digest["statuses"] == [[404, 2], [401, 1]] and digest["tags"] == [["secrets", 1]]
    assert [(item["ip"], item["count"], item["tags"]) for item in digest["offenders"]] == [
        ("9.9.9.9", 2, ["secrets"]),
        ("8.8.8.8", 1, []),
    ]
    assert [(item["path"], item["count"], item["ips"]) for item in digest["targets"]] == [
        ("/x", 2, 2),
        ("/.env", 1, 1),
    ]


def test_shield_says_what_is_behind_a_surfaces_requests(world):
    source = add_source(world)["id"]
    api = Surface(SurfaceRole.SERVICE, "cloud_run", "api")
    world.shield.sent = [
        LoggedRequest(
            ts(f"2026-10-31T11:{minute:02d}:00Z"),
            api,
            "198.51.100.4",
            "POST",
            "/jobs/export",
            500,
            caller="Cloud Tasks",
        )
        for minute in range(4)
    ] + [LoggedRequest(ts("2026-10-31T11:30:00Z"), api, "203.0.113.7", "GET", "/", 200)]
    surface = {"role": "service", "platform": "cloud_run", "name": "api"}
    response = world.client.get(
        f"/api/shield/sources/{source}/behind", params={**surface, "measure": "server_error", "window": "1h"}
    )
    report = response.json()
    assert response.status_code == 200 and report["surface"] == {**surface, "scope": ""}
    assert (report["measure"], report["logs_url"]) == (
        "server_error",
        "https://console.example/p/api/server_error",
    )
    found = report["breakdown"]
    assert (found["pattern"], found["total"], found["outside"], found["callers"]) == (
        "callers",
        4,
        0,
        [["Cloud Tasks", 4]],
    )
    assert [(item["method"], item["path"], item["count"], item["statuses"]) for item in found["asked"]] == [
        ("POST", "/jobs/export", 4, [[500, 4]])
    ]
    everything = world.client.get(f"/api/shield/sources/{source}/behind", params=surface).json()
    assert (everything["measure"], everything["breakdown"]["total"]) == (None, 5)
    assert everything["breakdown"]["senders"][0]["ip"] == "203.0.113.7"


def test_shield_says_who_answered_and_which_senders_scan(world):
    source = add_source(world)["id"]
    edge = Surface(SurfaceRole.GATEWAY, "load_balancer", "edge")
    world.shield.sent = [
        LoggedRequest(
            ts(f"2026-10-31T11:{minute:02d}:00Z"),
            edge,
            "203.0.113.66",
            "GET",
            f"/.env.{minute}",
            302,
            tags=("secrets",),
            turned_away=True,
        )
        for minute in range(5)
    ] + [
        LoggedRequest(ts(f"2026-10-31T11:{30 + minute}:00Z"), edge, "198.51.100.1", "GET", "/", 200)
        for minute in range(10)
    ]
    surface = {"role": "gateway", "platform": "load_balancer", "name": "edge"}
    found = world.client.get(
        f"/api/shield/sources/{source}/behind", params={**surface, "window": "1h"}
    ).json()["breakdown"]
    assert (found["pattern"], found["scanners"], found["scanned"], found["scanned_passed"]) == (
        "scanners",
        1,
        5,
        0,
    )
    assert found["turned_away"] == 5
    assert [
        (item["ip"], item["scanner"], item["tagged"], item["turned_away"]) for item in found["senders"]
    ] == [("198.51.100.1", False, 0, 0), ("203.0.113.66", True, 5, 5)]
    assert {item["turned_away"] for item in found["asked"] if item["tags"]} == {1}
    trail = world.client.get("/api/shield/addresses/203.0.113.66", params={"window": "1h"}).json()
    trail = trail["sources"][0]["trail"]
    assert (trail["outcomes"]["ok"], trail["turned_away"], trail["passed"]) == (5, 5, 0)
    assert trail["answered"][0]["turned_away"] == 1


def test_shield_refuses_to_look_behind_what_logs_no_requests(world):
    source = add_source(world)["id"]
    url = f"/api/shield/sources/{source}/behind"
    api = {"role": "service", "platform": "cloud_run", "name": "api"}
    assert (
        world.client.get(
            url, params={"role": "database", "platform": "cloud_sql", "name": "main"}
        ).status_code
        == 422
    )
    assert world.client.get(url, params={**api, "scope": "proj-z"}).status_code == 422
    assert world.client.get(url, params={**api, "measure": "connections"}).status_code == 422
    assert world.client.get(url, params={**api, "role": "castle"}).status_code == 422
    assert world.client.get(url, params={"role": "service", "platform": "cloud_run"}).status_code == 422
    assert world.client.get("/api/shield/sources/nope/behind", params=api).status_code == 404
    since, until = "2026-10-31T07:00:00Z", "2026-10-31T07:20:00Z"
    told = world.client.get(url, params={**api, "since": since, "until": until}).json()["breakdown"]
    assert (told["start"], told["end"]) == (since, until)
    assert world.client.get(url, params={**api, "since": since}).status_code == 422


def test_shield_follows_an_address_across_the_sources(world):
    source = add_source(world)["id"]
    edge = Surface(SurfaceRole.GATEWAY, "load_balancer", "edge")
    world.shield.sent = [
        LoggedRequest(ts("2026-10-31T11:10:00Z"), edge, "9.9.9.9", "GET", "/", 200, policy="waf"),
        LoggedRequest(
            ts("2026-10-31T11:20:00Z"), edge, "9.9.9.9", "GET", "/.env", 200, tags=("secrets",), policy="waf"
        ),
        LoggedRequest(
            ts("2026-10-31T11:30:00Z"), edge, "9.9.9.9", "GET", "/x", 403, blocked=True, policy="waf"
        ),
        LoggedRequest(ts("2026-10-31T11:40:00Z"), edge, "8.8.8.8", "GET", "/", 200),
    ]
    report = world.client.get("/api/shield/addresses/9.9.9.9", params={"window": "1h"}).json()
    assert (report["address"], report["window"]) == ("9.9.9.9", "1h")
    (found,) = report["sources"]
    trail = found["trail"]
    assert (found["source_id"], found["problem"], trail["total"], trail["exposed"]) == (source, "", 3, 1)
    assert (trail["start"], trail["end"], trail["bucket_seconds"]) == (
        "2026-10-31T11:00:00Z",
        "2026-10-31T12:00:00Z",
        60,
    )
    assert trail["outcomes"] == {"ok": 2, "client_error": 0, "server_error": 0, "blocked": 1}
    assert len(trail["series"]["ok"]) == 60 and trail["series"]["blocked"][30] == 1
    assert [(item["path"], item["statuses"], item["tags"]) for item in trail["answered"]] == [
        ("/.env", [[200, 1]], ["secrets"]),
        ("/", [[200, 1]], []),
    ]
    assert trail["answered"][0]["surfaces"] == [
        {"role": "gateway", "platform": "load_balancer", "name": "edge", "scope": ""}
    ]
    assert trail["surfaces"] == [
        [{"role": "gateway", "platform": "load_balancer", "name": "edge", "scope": ""}, 3]
    ]
    assert trail["policies"] == [{"name": "waf", "judged": 3, "denied": 1, "previewed": 0}]
    assert found["commands"] == [{"policy": "waf", "command": "block 9.9.9.9 in waf of p"}]


def test_shield_lists_what_reaches_the_services_directly(world):
    source = add_source(world)["id"]
    api = Surface(SurfaceRole.SERVICE, "cloud_run", "api")
    world.shield.sent = [
        LoggedRequest(ts("2026-10-31T11:10:00Z"), api, "9.9.9.9", "GET", "/", 200, direct=True),
        LoggedRequest(
            ts("2026-10-31T11:20:00Z"),
            api,
            "34.1.1.1",
            "POST",
            "/run",
            200,
            direct=True,
            caller="Cloud Scheduler",
        ),
        LoggedRequest(ts("2026-10-31T11:30:00Z"), api, "9.9.9.9", "GET", "/", 200),
    ]
    digest = world.client.get(f"/api/shield/sources/{source}/direct", params={"window": "1h"}).json()
    assert (digest["outside"], digest["capped"], digest["since"]) == (1, False, "2026-10-31T11:10:00Z")
    assert digest["callers_capped"] is False
    (service,) = digest["services"]
    assert service["surface"] == {"role": "service", "platform": "cloud_run", "name": "api", "scope": ""}
    assert (service["outside"], service["answered"]) == (1, 1)
    assert service["callers"] == [["Cloud Scheduler", 1]]
    assert [(item["ip"], item["count"]) for item in service["senders"]] == [("9.9.9.9", 1)]
    assert world.client.get("/api/shield/sources/nope/direct").status_code == 404
    trail = world.client.get("/api/shield/addresses/9.9.9.9", params={"window": "1h"}).json()
    assert trail["sources"][0]["trail"]["direct"] == 1


def test_shield_tells_how_each_service_lets_requests_in_and_the_routes_to_it(world):
    source = add_source(world)["id"]
    api = Surface(SurfaceRole.SERVICE, "cloud_run", "api")
    world.shield.surfaces = [traffic_of(ok=[5]), traffic_of("jobs", ok=[1])]
    world.shield.door_of = {
        "api": Door(api, Access.OPEN, Reach.GATEWAY, "allUsers may invoke it"),
        "jobs": Door(
            Surface(SurfaceRole.SERVICE, "cloud_run", "jobs"), cautions=("Deletion protection is off.",)
        ),
    }
    world.shield.route_map = RouteMap(
        (
            Route("edge", "api-backend", "waf", "Identity-Aware Proxy", api, ("api.example.com",)),
            Route("edge", "vms", "", ""),
        ),
        {"other": "No permission to read the load balancers of project 'other'."},
    )
    surface = {"role": "service", "platform": "cloud_run", "name": "api", "scope": ""}
    assert world.client.get(f"/api/shield/sources/{source}/doors", params={"window": "1h"}).json() == {
        "doors": [
            {
                "surface": surface,
                "access": "open",
                "reach": "gateway",
                "detail": "allUsers may invoke it",
                # the service asks nothing, but only the gateway reaches it, and that asks for a sign-in
                "gateway": "sign_in",
                "gateway_detail": "Identity-Aware Proxy",
                "guarded": True,
                "cautions": [],
            },
            # one the provider could not read
            {
                "surface": {"role": "service", "platform": "cloud_run", "name": "jobs", "scope": ""},
                "access": None,
                "reach": None,
                "detail": "",
                "gateway": "open",
                "gateway_detail": "",
                "guarded": False,
                "cautions": ["Deletion protection is off."],
            },
        ],
        "routes": [
            {
                "gateway": "edge",
                "name": "api-backend",
                "policy": "waf",
                "sign_in": "Identity-Aware Proxy",
                "service": surface,
                "hosts": ["api.example.com"],
                "scope": "",
            },
            {
                "gateway": "edge",
                "name": "vms",
                "policy": "",
                "sign_in": "",
                "service": None,
                "hosts": [],
                "scope": "",
            },
        ],
        "unread": {"other": "No permission to read the load balancers of project 'other'."},
        "changes": [],
        "policies": [],
    }


def test_shield_tells_how_a_policy_is_set_up_and_what_its_preview_rules_let_through(world):
    source = add_source(world)["id"]
    waf = Surface(SurfaceRole.PROTECTION, "cloud_armor", "waf")
    world.shield.surfaces = [traffic_of("waf", role=SurfaceRole.PROTECTION, platform="cloud_armor", ok=[5])]
    world.shield.policy_of = {
        "waf": Policy(
            waf,
            (
                PolicyRule("1000", RuleAction.DENY, "203.0.113.0/24", detail="Known attackers"),
                PolicyRule("2000", RuleAction.DENY, "evaluatePreconfiguredWaf('lfi')", preview=True),
                PolicyRule("2147483647", RuleAction.ALLOW, "any address"),
            ),
            ("1 of its 2 rules that deny or limit are in preview.",),
        )
    }
    doors = f"/api/shield/sources/{source}/doors"
    assert world.client.get(doors, params={"window": "1h"}).json()["policies"] == [
        {
            "surface": {"role": "protection", "platform": "cloud_armor", "name": "waf", "scope": ""},
            "rules": [
                {
                    "name": "1000",
                    "action": "deny",
                    "match": "203.0.113.0/24",
                    "preview": False,
                    "detail": "Known attackers",
                },
                {
                    "name": "2000",
                    "action": "deny",
                    "match": "evaluatePreconfiguredWaf('lfi')",
                    "preview": True,
                    "detail": "",
                },
                {
                    "name": "2147483647",
                    "action": "allow",
                    "match": "any address",
                    "preview": False,
                    "detail": "",
                },
            ],
            "cautions": ["1 of its 2 rules that deny or limit are in preview."],
            "problem": "",
        }
    ]
    world.shield.sent = [
        LoggedRequest(
            ts(f"2026-10-31T11:{minute:02d}:00Z"),
            waf,
            "203.0.113.66",
            "GET",
            "/.env",
            302,
            tags=("secrets",),
            policy="waf",
            preview="2000" if minute < 3 else "",
        )
        for minute in range(4)
    ]
    surface = {"role": "protection", "platform": "cloud_armor", "name": "waf"}
    found = world.client.get(
        f"/api/shield/sources/{source}/behind", params={**surface, "window": "1h"}
    ).json()["breakdown"]
    assert found["previewed"] == [{"policy": "waf", "rule": "2000", "count": 3}]
    assert found["senders"][0]["previewed"] == 3
    trail = world.client.get("/api/shield/addresses/203.0.113.66", params={"window": "1h"}).json()
    assert trail["sources"][0]["trail"]["policies"] == [
        {"name": "waf", "judged": 4, "denied": 0, "previewed": 3}
    ]


def test_shield_warns_when_a_policy_stops_enforcing_a_rule(world):
    source = add_source(world)["id"]
    waf = Surface(SurfaceRole.PROTECTION, "cloud_armor", "waf")
    world.shield.surfaces = [traffic_of("waf", role=SurfaceRole.PROTECTION, platform="cloud_armor", ok=[5])]

    def rules(preview):
        return (
            PolicyRule("1000", RuleAction.DENY, "203.0.113.0/24"),
            PolicyRule("2000", RuleAction.DENY, "evaluatePreconfiguredWaf('lfi')", preview=preview),
        )

    doors = f"/api/shield/sources/{source}/doors"
    world.shield.policy_of = {"waf": Policy(waf, rules(preview=False))}
    assert world.client.get(doors, params={"window": "1h"}).json()["changes"] == []
    world.shield.policy_of = {"waf": Policy(waf, rules(preview=True))}
    world.now += timedelta(minutes=11)
    (change,) = world.client.get(doors, params={"window": "1h"}).json()["changes"]
    assert (change["key"], change["shift"], change["level"]) == (
        "door||protection|cloud_armor|waf",
        "opened",
        "watch",
    )
    assert change["drifts"] == [
        {"fact": "enforced", "shift": "opened", "before": "", "after": "", "items": ["2000"]}
    ]
    assert change["facts"] == {"enforced": ["1000"]}


def test_shield_lists_the_buckets_whatever_their_traffic(world):
    source = add_source(world)["id"]
    reports = Surface(SurfaceRole.STORAGE, "cloud_storage", "reports")
    world.shield.store_list = Stores(
        (
            Store(
                Door(
                    reports,
                    Access.OPEN,
                    Reach.ANYWHERE,
                    "it is granted to everyone: allUsers (roles/storage.objectViewer)",
                ),
                "us-east1",
                4e12,
            ),
        )
    )
    answer = world.client.get(f"/api/shield/sources/{source}/stores").json()
    assert answer == {
        "stores": [
            {
                "door": {
                    "surface": {
                        "role": "storage",
                        "platform": "cloud_storage",
                        "name": "reports",
                        "scope": "",
                    },
                    "access": "open",
                    "reach": "anywhere",
                    "detail": "it is granted to everyone: allUsers (roles/storage.objectViewer)",
                    "gateway": None,
                    "gateway_detail": "",
                    "guarded": False,
                    "cautions": [],
                },
                "location": "us-east1",
                "size": 4e12,
            }
        ],
        "problem": "",
    }
    assert world.client.get("/api/shield/sources/nope/stores").status_code == 404


def test_shield_tells_who_reads_the_buckets_and_who_is_new(world):
    source = add_source(world)["id"]
    world.shield.data_reads = [
        DataRead(
            world.now - timedelta(minutes=5),
            "raw",
            "ana@example.com",
            ReaderKind.PERSON,
            True,
            item="a/b.txt",
        )
    ]
    readers = f"/api/shield/sources/{source}/readers"
    first = world.client.get(readers, params={"window": "1h"}).json()
    assert first["changes"] == [] and first["log"] == {
        "logged": True,
        "detail": "",
        "url": "",
        "exempted": [],
    }
    assert first["readers"] == [
        {
            "name": "ana@example.com",
            "kind": "person",
            "answered": 1,
            "refused": 0,
            "items": 1,
            "stores": [["raw", 1]],
            "folders": [["raw/a/", 1]],
            "keys": [],
            "addresses": [],
            "distinct_addresses": 0,
            "agents": [],
            "first": "2026-10-31T11:55:00Z",
            "last": "2026-10-31T11:55:00Z",
            "home": "",
        }
    ]
    world.shield.data_reads.append(
        DataRead(world.now, "raw", "", ReaderKind.ANONYMOUS, True, address="203.0.113.9", item="index.html")
    )
    world.now += timedelta(minutes=2)
    answer = world.client.get(readers, params={"window": "1h"}).json()
    assert [reader["name"] for reader in answer["readers"]] == ["", "ana@example.com"]
    (told,) = answer["changes"]
    assert (told["key"], told["level"], told["appeared"]) == ("reader|||", "alert", True)
    assert told["entrance"] == {"kind": "reader", "surface": None, "gateway": "", "name": "", "scope": ""}
    assert world.client.get("/api/shield/sources/nope/readers").status_code == 404
    assert world.client.get(readers, params={"window": "2h"}).status_code == 422


def test_shield_tells_what_lets_more_in_than_accepted_until_it_is_accepted(world):
    source = add_source(world)["id"]
    orders = Surface(SurfaceRole.DATABASE, "cloud_sql", "orders")
    world.shield.surfaces = [
        traffic_of("orders", role=SurfaceRole.DATABASE, platform="cloud_sql", connections=[3])
    ]
    world.shield.door_of = {
        "orders": Door(
            orders, Access.IDENTITY, Reach.LISTED, "1 authorized network", networks=("203.0.113.0/24",)
        )
    }
    doors = f"/api/shield/sources/{source}/doors"
    assert world.client.get(doors, params={"window": "1h"}).json()["changes"] == []
    world.shield.door_of = {
        "orders": Door(
            orders,
            Access.IDENTITY,
            Reach.ANYWHERE,
            "2 authorized networks",
            networks=("0.0.0.0/0", "203.0.113.0/24"),
        )
    }
    world.now += timedelta(minutes=11)
    (opened,) = world.client.get(doors, params={"window": "1h"}).json()["changes"]
    assert opened == {
        "key": "door||database|cloud_sql|orders",
        "entrance": {
            "kind": "door",
            "surface": {"role": "database", "platform": "cloud_sql", "name": "orders", "scope": ""},
            "gateway": "",
            "name": "",
            "scope": "",
        },
        "shift": "opened",
        "level": "alert",
        "noticed_at": "2026-10-31T12:11:00Z",
        "drifts": [
            {"fact": "networks", "shift": "opened", "before": "", "after": "", "items": ["0.0.0.0/0"]},
            {"fact": "reach", "shift": "opened", "before": "listed", "after": "anywhere", "items": []},
        ],
        "appeared": False,
        "gone": False,
        "facts": {
            "access": "identity",
            "reach": "anywhere",
            "networks": ["0.0.0.0/0", "203.0.113.0/24"],
            "cautions": [],
        },
    }
    (standing,) = world.client.get("/api/shield/standing").json()
    assert (standing["alerts"], standing["exposure"]) == (1, [opened])
    accept = f"/api/shield/sources/{source}/exposure/accept"
    assert world.client.post(accept, json={"keys": []}).status_code == 422
    assert (
        world.client.post("/api/shield/sources/nope/exposure/accept", json={"keys": ["x"]}).status_code == 404
    )
    assert world.client.post(accept, json={"keys": [opened["key"]]}).json() == {"changes": []}
    assert world.client.get(doors, params={"window": "1h"}).json()["changes"] == []
    assert world.client.get("/api/shield/standing").json()[0]["alerts"] == 0
    assert world.client.get("/api/shield/sources/nope/doors").status_code == 404


def test_shield_refuses_what_is_not_an_address_and_reports_unreadable_sources(world):
    source = add_source(world)["id"]
    assert world.client.get("/api/shield/addresses/not-an-ip").status_code == 422
    assert world.client.get("/api/shield/addresses/9.9.9.9", params={"window": "2h"}).status_code == 422
    world.shield.error = ShieldError("No permission to read the logs of project 'p'.")
    report = world.client.get("/api/shield/addresses/2001:db8::1").json()
    assert report["address"] == "2001:db8::1"
    assert report["sources"] == [
        {"source_id": source, "trail": None, "commands": [], "problem": world.shield.error.args[0]}
    ]


# ----- alerts ------------------------------------------------------------------


def test_alerts_overview_lists_what_is_open_and_what_each_policy_did(world):
    source = add_source(world)["id"]
    world.alerts.found = [
        incident_of("i3", "2026-10-31T11:00:00Z", policy="queue stuck", severity=Severity.ERROR, subject="q"),
        incident_of("i2", "2026-10-30T09:00:00Z", "2026-10-30T09:30:00Z"),
        incident_of("i1", "2026-10-29T09:00:00Z", "2026-10-29T10:00:00Z"),
    ]
    world.alerts.policy_list = [
        AlertPolicy("policies/errors", "errors"),
        AlertPolicy("policies/x", "x", enabled=False),
    ]
    body = world.client.get(f"/api/alerts/sources/{source}", params={"window": "7d"}).json()
    assert (body["source_id"], body["window"]) == (source, "7d")
    assert (body["start"], body["end"]) == ("2026-10-24T12:00:00Z", "2026-10-31T12:00:00Z")
    assert [item["id"] for item in body["open"]] == ["i3"]
    assert body["open"][0] | {"labels": {}} == {
        "id": "i3",
        "policy_id": "policies/queue stuck",
        "policy": "queue stuck",
        "severity": "error",
        "opened_at": "2026-10-31T11:00:00Z",
        "closed_at": None,
        "open": True,
        "resource": "",
        "subject": "q",
        "labels": {},
        "measure": "",
        "url": "",
    }
    stuck, errors = body["activity"]
    assert (stuck["policy"], stuck["count"], stuck["open"], stuck["seconds_open"]) == (
        "queue stuck",
        1,
        1,
        3600,
    )
    assert (errors["count"], errors["open"], errors["seconds_open"], errors["restless"]) == (
        2,
        0,
        5400,
        False,
    )
    assert [item["id"] for item in errors["incidents"]] == ["i2", "i1"]
    assert body["policies"] == {"total": 2, "disabled": 1, "silent": 1}
    assert body["roster"] == [
        {
            "id": "policies/errors",
            "name": "errors",
            "severity": "none",
            "enabled": True,
            "silent": True,
            "url": "",
        },
        {"id": "policies/x", "name": "x", "severity": "none", "enabled": False, "silent": False, "url": ""},
    ]
    assert not body["capped"] and body["policies_problem"] == ""


def test_an_incident_comes_with_its_policy_and_the_guide_filled_for_it(world):
    source = add_source(world)["id"]
    world.alerts.found = [incident_of("0.a", "2026-10-31T11:00:00Z", subject="orders", measure="age")]
    world.alerts.policy_list = [
        AlertPolicy(
            "policies/errors",
            "errors",
            conditions=(
                Condition(
                    "too old",
                    "age",
                    'metric.type = "age"',
                    ConditionKind.THRESHOLD,
                    test="> 600",
                    held=timedelta(minutes=5),
                    window=timedelta(minutes=1),
                    summary="max",
                ),
                Condition("dead", "dead", "dead > 0"),
            ),
            guide="Look at {subject}.",
            channels=2,
            url="https://console.example/policy",
            combiner=Combiner.ALL,
            notifies=("Slack: #ops", "Email: on call"),
            auto_close=timedelta(minutes=30),
            repeat=timedelta(days=1),
            created_by="ana@example.com",
            created_at=ts("2026-03-10T12:00:00Z"),
        )
    ]
    body = world.client.get(f"/api/alerts/sources/{source}/incidents/0.a").json()
    assert body["incident"]["id"] == "0.a" and body["fired"] == 1
    assert body["guide"] == "Look at orders."
    assert body["condition"] == {
        "name": "too old",
        "measure": "age",
        "rule": 'metric.type = "age"',
        "kind": "threshold",
        "test": "> 600",
        "held_seconds": 300,
        "window_seconds": 60,
        "summary": "max",
    }
    assert [item["name"] for item in body["policy"]["conditions"]] == ["too old", "dead"]
    assert body["policy"]["conditions"][1] | {"name": "", "measure": "", "rule": ""} == {
        "name": "",
        "measure": "",
        "rule": "",
        "kind": "other",
        "test": "",
        "held_seconds": None,
        "window_seconds": None,
        "summary": "",
    }
    assert body["policy"] | {"conditions": []} == {
        "id": "policies/errors",
        "name": "errors",
        "enabled": True,
        "severity": "none",
        "conditions": [],
        "combiner": "all",
        "channels": 2,
        "notifies": ["Slack: #ops", "Email: on call"],
        "auto_close_seconds": 1800,
        "notify_limit_seconds": None,
        "repeat_seconds": 86400,
        "created_by": "ana@example.com",
        "created_at": "2026-03-10T12:00:00Z",
        "changed_by": "",
        "changed_at": None,
        "url": "https://console.example/policy",
    }
    assert world.client.get(f"/api/alerts/sources/{source}/incidents/nope").status_code == 404


def test_an_incident_comes_with_what_the_logs_say_around_it(world):
    source = add_source(world)["id"]
    world.alerts.found = [incident_of("0.a", "2026-10-31T11:00:00Z", subject="orders")]
    url = f"/api/alerts/sources/{source}/incidents/0.a/logs"
    nothing = world.client.get(url).json()
    assert (nothing["relation"], nothing["entries"], nothing["logs_source_id"]) == (None, [], "")

    world.alerts.evidence_for = lambda source, policy, incident: LogEvidence(
        source, "about orders", LogsRelation.LOGGED, (SeverityBand.ERROR, SeverityBand.WARNING)
    )
    world.logs.entries = [LogEntry("2026-10-31T11:01:00Z", "ERROR", "boom", "svc", {"name": "api"}, {"a": 1})]
    body = world.client.get(url, params={"window": "24h"}).json()
    assert body == {
        "start": "2026-10-31T10:55:00Z",
        "end": "2026-10-31T12:00:00Z",
        "relation": "logged",
        "expression": "about orders",
        "bands": ["error", "warning"],
        "shown": "about orders",
        "entries": [
            {
                "timestamp": "2026-10-31T11:01:00Z",
                "severity": "ERROR",
                "summary": "boom",
                "resource_type": "svc",
                "resource_labels": {"name": "api"},
                "payload": {"a": 1},
                "log_name": "",
                "insert_id": "",
                "trace": "",
                "span_id": "",
                "operation_id": "",
                "fields": {},
            }
        ],
        "capped": False,
        "console_url": "https://console.example/p",
        "logs_source_id": source,
        "place": {},
        "problem": "",
    }
    # what the panel hands to the Logs tab runs as an ad hoc query over the same stretch
    handed = {"source_id": source, "expression": body["expression"], "bands": body["bands"]}
    ran = world.client.post("/api/logs/query", json=handed | {"since": body["start"], "until": body["end"]})
    assert ran.status_code == 200
    query = world.logs.last_query
    assert (query.time_range.start, query.time_range.end) == (
        ts("2026-10-31T10:55:00Z"),
        ts("2026-10-31T12:00:00Z"),
    )
    assert query.bands == (SeverityBand.ERROR, SeverityBand.WARNING)
    assert world.client.post("/api/logs/query", json=handed | {"since": body["start"]}).status_code == 422

    world.logs.error = LogProviderError("No permission to read the logs.")
    failed = world.client.get(url).json()
    assert (failed["problem"], failed["entries"]) == ("No permission to read the logs.", [])
    assert world.client.get(f"/api/alerts/sources/{source}/incidents/nope/logs").status_code == 404


def test_alerts_reject_an_unknown_window_an_unknown_source_and_a_source_turned_off(world):
    source = add_source(world)
    url = f"/api/alerts/sources/{source['id']}"
    assert world.client.get(url, params={"window": "1h"}).status_code == 422
    assert world.client.get("/api/alerts/sources/nope").status_code == 404
    world.client.put(f"/api/sources/{source['id']}", json=source | {"off": ["alerts"]})
    assert world.client.get(url).status_code == 422
    assert world.client.get("/api/alerts/standing").json() == []


def test_an_alerts_backend_failure_is_a_502_and_standing_reports_it_per_source(world):
    source = add_source(world)["id"]
    world.alerts.found = [incident_of("i1", "2026-10-31T11:00:00Z")]
    standing = world.client.get("/api/alerts/standing").json()
    assert [(item["source_id"], [found["id"] for found in item["open"]]) for item in standing] == [
        (source, ["i1"])
    ]
    other = add_source(world, "q")["id"]
    world.alerts.error = AlertsError("No permission to read the alerts of project 'q'.")
    response = world.client.get(f"/api/alerts/sources/{other}")
    assert response.status_code == 502 and "No permission" in response.json()["detail"]
    by_source = {item["source_id"]: item for item in world.client.get("/api/alerts/standing").json()}
    assert by_source[source]["open"] and by_source[source]["problem"] == ""  # kept from a minute ago
    assert by_source[other]["open"] == [] and "No permission" in by_source[other]["problem"]


def test_the_alerts_interval_is_a_setting(world):
    settings = world.client.get("/api/settings").json()
    assert settings["alerts_every"] == 120 and 120 in settings["every_choices"]["alerts_every"]
    assert world.client.put("/api/settings", json={"alerts_every": 300}).json()["alerts_every"] == 300
    assert world.client.put("/api/settings", json={"alerts_every": 7}).status_code == 422
