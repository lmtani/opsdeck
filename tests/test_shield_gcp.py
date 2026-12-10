"""The shield of GCP sources without network: the Cloud Monitoring client
over httpx.MockTransport, the provider over a fake of that client, and the
audit-log and request-log parsers over fixtures shaped like real entries
(trimmed, with made-up names)."""

from datetime import timedelta
from urllib.parse import quote

import httpx
import pytest
from google.auth import exceptions as auth_exceptions

from opsdeck.domain.errors import LogProviderError, ShieldError, ValidationError
from opsdeck.domain.shield import (
    Access,
    ChangeKind,
    Door,
    Level,
    Measure,
    Policy,
    Reach,
    ReaderKind,
    Route,
    RouteMap,
    RuleAction,
    ShieldFrame,
    ShieldWindow,
    Store,
    Stores,
    Surface,
    SurfaceRole,
)
from opsdeck.domain.sources import SourceCheck
from opsdeck.infrastructure.shield.gcp.changes import changes_filter, parse_changes
from opsdeck.infrastructure.shield.gcp.doors import (
    ServiceAdminClient,
    app_engine_door,
    bucket_door,
    read_doors,
    read_stores,
    run_door,
    sql_door,
)
from opsdeck.infrastructure.shield.gcp.metrics import MonitoringClient, points
from opsdeck.infrastructure.shield.gcp.platforms import PROBES
from opsdeck.infrastructure.shield.gcp.policies import policy_from, read_policies
from opsdeck.infrastructure.shield.gcp.provider import GcpShieldProvider, seasons_ttl
from opsdeck.infrastructure.shield.gcp.reads import home, parse_reads, read_log, reads_filter
from opsdeck.infrastructure.shield.gcp.refused import (
    address_filter,
    block_command,
    direct_filter,
    logins_filter,
    parse_logins,
    parse_requests,
    requests_filter,
    surface_clause,
    surface_filter,
)
from opsdeck.infrastructure.shield.gcp.routes import group_regions, read_routes, routes_from
from tests.fakes import gcp_source, ts

SOURCE = gcp_source("proj-x")
END = ts("2026-10-31T12:00:00Z")
RUN = "run.googleapis.com/request_count"
SQL = "cloudsql.googleapis.com/database/network/connections"
SQL_REFUSED = "cloudsql.googleapis.com/database/mysql/aborted_connects_count"
SQL_POSTGRES = "cloudsql.googleapis.com/database/postgresql/num_backends"
BALANCER = "loadbalancing.googleapis.com/https/request_count"
ARMOR = "networksecurity.googleapis.com/https/request_count"


def series(resource=None, metric=None, values=None, period=timedelta(minutes=5), end=END):
    """A time series as the API sends it: `values` by how many periods before `end`."""
    pts = [
        {
            "interval": {"endTime": (end - ago * period).strftime("%Y-%m-%dT%H:%M:%SZ")},
            "value": {"int64Value": str(value)},
        }
        for ago, value in sorted((values or {}).items())
    ]
    return {"resource": {"labels": resource or {}}, "metric": {"labels": metric or {}}, "points": pts}


# ----- the Cloud Monitoring client ---------------------------------------------------


def client(handler, load=lambda: "creds"):
    return MonitoringClient(
        load_credentials=load,
        headers_for=lambda credentials: {
            "authorization": f"Bearer {credentials}",
            "x-goog-user-project": "quota",
        },
        transport=httpx.MockTransport(handler),
    )


def read(monitoring, peak=False):
    return monitoring.time_series(
        "proj-x",
        RUN,
        ("resource.label.service_name",),
        END - timedelta(hours=1),
        END,
        timedelta(minutes=5),
        peak,
    )


def test_a_read_asks_for_aligned_summed_series_with_the_quota_project():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"timeSeries": [series({"service_name": "api"}, values={0: 7})]})

    assert len(read(client(handler))) == 1
    request = seen[0]
    assert request.url.path == "/v3/projects/proj-x/timeSeries"
    params = request.url.params
    assert params["filter"] == f'metric.type = "{RUN}"'
    assert (params["interval.startTime"], params["interval.endTime"]) == (
        "2026-10-31T11:00:00Z",
        "2026-10-31T12:00:00Z",
    )
    assert (params["aggregation.alignmentPeriod"], params["aggregation.perSeriesAligner"]) == (
        "300s",
        "ALIGN_DELTA",
    )
    assert params.get_list("aggregation.groupByFields") == ["resource.label.service_name"]
    assert (
        request.headers["x-goog-user-project"] == "quota"
    )  # else the shared gcloud client pays, and is spent
    read(client(handler), peak=True)
    assert seen[1].url.params["aggregation.perSeriesAligner"] == "ALIGN_MAX"


def test_pages_are_followed():
    def handler(request):
        if request.url.params.get("pageToken") == "next":
            return httpx.Response(200, json={"timeSeries": [series({"service_name": "b"})]})
        return httpx.Response(
            200, json={"timeSeries": [series({"service_name": "a"})], "nextPageToken": "next"}
        )

    assert [item["resource"]["labels"]["service_name"] for item in read(client(handler))] == ["a", "b"]


@pytest.mark.parametrize(
    ("status", "message", "expected"),
    [
        (403, "Permission monitoring.timeSeries.list denied", "Grant roles/monitoring.viewer"),
        (
            403,
            "Cloud Monitoring API has not been used in project 1 before or it is disabled",
            "gcloud services enable",
        ),
        (404, "not found", "was not found"),
        (429, "Quota exceeded", "try again in a minute"),
        (401, "invalid token", "gcloud auth application-default login"),
        (500, "backend error", "Cloud Monitoring API failed (500): backend error"),
    ],
)
def test_api_failures_say_what_to_do(status, message, expected):
    monitoring = client(lambda request: httpx.Response(status, json={"error": {"message": message}}))
    with pytest.raises(ShieldError, match=expected.replace("(", r"\(").replace(")", r"\)")):
        read(monitoring)


def test_network_and_credential_problems_are_shield_errors():
    def down(request):
        raise httpx.ConnectError("no route")

    with pytest.raises(ShieldError, match="did not answer"):
        read(client(down))

    def expired():
        raise auth_exceptions.RefreshError("invalid_grant: reauth related error")

    with pytest.raises(ShieldError, match="expired or were revoked"):
        read(client(lambda request: httpx.Response(200, json={}), load=expired))


def test_rejected_credentials_are_loaded_again_next_time():
    loads = []

    def load():
        loads.append(1)
        return "creds"

    answers = iter([httpx.Response(401, json={}), httpx.Response(200, json={})])
    monitoring = client(lambda request: next(answers), load=load)
    with pytest.raises(ShieldError):
        read(monitoring)
    assert read(monitoring) == [] and len(loads) == 2


def test_points_are_placed_by_how_many_periods_before_the_end_they_close():
    item = series(values={0: 5, 2: 9})
    item["points"].append(
        {"interval": {"endTime": "2026-10-31T11:57:30Z"}, "value": {"int64Value": "1"}}
    )  # off the grid
    item["points"].append({"interval": {"endTime": "2026-10-31T11:50:00Z"}, "value": {"doubleValue": 1.5}})
    item["points"].append({"interval": {"endTime": "garbage"}, "value": {"int64Value": "1"}})
    assert points(item, END, timedelta(minutes=5)) == {0: 5.0, 2: 1.5}


# ----- the provider ------------------------------------------------------------------


class FakeMetrics:
    """Answers per (metric, period): the series of the window in buckets and
    of the earlier seasons, which the provider asks for with different periods."""

    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def time_series(self, project, metric, group_by, start, end, period, peak=False):
        self.calls.append((metric, period, start, end, peak))
        return self.answers.get((metric, period), [])


H1 = ShieldWindow.H1
MINUTE, HOUR = timedelta(minutes=1), timedelta(hours=1)


def provider(answers, entries=None):
    metrics = FakeMetrics(answers)
    asked = []

    def read_entries(source, filter_, limit):
        asked.append((filter_, limit))
        return (entries or {}).get(_kind_of(filter_), [])

    return GcpShieldProvider(metrics, read_entries), metrics, asked


def _kind_of(filter_):
    if "cloudaudit" in filter_:
        return "changes"
    return "logins" if "cloudsql_database" in filter_ else "requests"


def run(service, code, values, period):
    return series({"service_name": service}, {"response_code_class": code}, values, period)


def test_traffic_puts_each_series_in_its_surfaces_measures_and_buckets():
    answers = {
        (RUN, MINUTE): [run("api", "2xx", {0: 30, 59: 10}, MINUTE), run("api", "4xx", {1: 4}, MINUTE)],
        (RUN, HOUR): [
            run("api", "2xx", {0: 999, 24: 100, 48: 120, 72: 90, 13: 5000}, HOUR),
            run("api", "4xx", {24: 3}, HOUR),
        ],
    }
    shield, metrics, _ = provider(answers)
    (traffic,) = shield.traffic(SOURCE, ShieldFrame(H1, END))
    assert traffic.surface == Surface(SurfaceRole.SERVICE, "cloud_run", "api")
    ok = traffic.series[Measure.OK]
    assert (len(ok), ok[0], ok[-1], sum(ok)) == (60, 10, 30, 40)
    assert traffic.series[Measure.CLIENT_ERROR][-2] == 4
    assert traffic.series[Measure.SERVER_ERROR] == (0.0,) * 60  # reported by the platform, at zero
    # the same hour 1, 2 and 3 days ago; hours in between and the window itself are not seasons
    assert traffic.usual[Measure.OK] == (100, 120, 90)
    assert traffic.usual[Measure.CLIENT_ERROR] == (3, 0, 0)  # none refused that day: zero, not unknown
    assert traffic.ages == (1, 2, 3)
    seasons = next(call for call in metrics.calls if call[0] == RUN and call[1] == HOUR)
    assert (seasons[2], seasons[3]) == (END - timedelta(days=7, hours=1), END)


def test_only_the_platforms_a_project_uses_are_read_and_seasons_are_kept():
    answers = {
        (RUN, MINUTE): [run("api", "2xx", {0: 1}, MINUTE)],
        (RUN, HOUR): [run("api", "2xx", {24: 1}, HOUR)],
    }
    shield, metrics, _ = provider(answers)
    shield.traffic(SOURCE, ShieldFrame(H1, END))
    assert sorted(call[0] for call in metrics.calls if call[1] == HOUR) == sorted(
        probe.metric for probe in PROBES
    )
    assert [call[0] for call in metrics.calls if call[1] == MINUTE] == [RUN]
    before = len(metrics.calls)
    shield.traffic(SOURCE, ShieldFrame(H1, END + timedelta(minutes=4)))
    assert len(metrics.calls) == before + 1  # the window again, the seasons from memory
    shield.traffic(SOURCE, ShieldFrame(H1, END + seasons_ttl(H1)))
    assert len(metrics.calls) == before + 1 + len(PROBES) + 1


def test_a_surface_seen_in_earlier_seasons_but_quiet_now_is_still_listed():
    shield, _, _ = provider({(RUN, HOUR): [run("old", "2xx", {24: 50, 48: 60}, HOUR)]})
    (traffic,) = shield.traffic(SOURCE, ShieldFrame(H1, END))
    assert (traffic.surface.name, traffic.requests, traffic.usual[Measure.OK]) == ("old", 0, (50, 60))


def test_each_season_says_how_many_seasons_ago_it_was():
    # a service that did not exist 2 and 3 days ago: the second season it has is a week back
    shield, _, _ = provider({(RUN, HOUR): [run("api", "2xx", {24: 50, 168: 70}, HOUR)]})
    (traffic,) = shield.traffic(SOURCE, ShieldFrame(H1, END))
    assert (traffic.usual[Measure.OK], traffic.ages) == ((50, 70), (1, 7))


def test_a_database_gathers_two_metrics_and_drops_the_project_from_its_name():
    day = timedelta(days=1)
    frame = ShieldFrame(ShieldWindow.D1, END)
    bucket = ShieldWindow.D1.bucket
    db = {"database_id": "proj-x:orders"}
    answers = {
        (SQL, bucket): [series(db, values={0: 30, 1: 44}, period=bucket)],
        (SQL, day): [series(db, values={1: 40, 2: 41}, period=day)],
        (SQL_REFUSED, bucket): [series(db, values={0: 6}, period=bucket)],
        (SQL_REFUSED, day): [series(db, values={2: 1}, period=day)],
    }
    shield, metrics, _ = provider(answers)
    (traffic,) = shield.traffic(SOURCE, frame)
    assert traffic.surface == Surface(SurfaceRole.DATABASE, "cloud_sql", "orders")
    assert (traffic.total(Measure.CONNECTIONS), traffic.total(Measure.REFUSED)) == (44, 6)
    assert traffic.usual == {Measure.CONNECTIONS: (40, 41), Measure.REFUSED: (0, 1)}
    peaks = {call[0]: call[4] for call in metrics.calls}
    assert peaks[SQL] is True and peaks[SQL_REFUSED] is False  # a level peaks, a count adds up


def test_a_postgresql_instance_is_found_by_its_own_connections_metric():
    day = timedelta(days=1)
    bucket = ShieldWindow.D1.bucket
    db = {"database_id": "proj-x:ledger"}
    answers = {
        (SQL_POSTGRES, bucket): [series(db, values={0: 7, 1: 12}, period=bucket)],
        (SQL_POSTGRES, day): [series(db, values={1: 9}, period=day)],
    }
    shield, metrics, _ = provider(answers)
    (traffic,) = shield.traffic(SOURCE, ShieldFrame(ShieldWindow.D1, END))
    assert traffic.surface == Surface(SurfaceRole.DATABASE, "cloud_sql", "ledger")
    assert (traffic.total(Measure.CONNECTIONS), traffic.usual) == (12, {Measure.CONNECTIONS: (9,)})
    assert {call[0]: call[4] for call in metrics.calls}[SQL_POSTGRES] is True  # a level, like MySQL's


def test_surfaces_come_outside_in_and_a_balancer_without_a_url_map_is_kept():
    answers = {
        (RUN, HOUR): [run("api", "2xx", {24: 1}, HOUR)],
        (BALANCER, HOUR): [
            series({"url_map_name": ""}, {"response_code_class": "200"}, {24: 1}, HOUR),
            series({"url_map_name": "edge"}, {"response_code_class": "400"}, {24: 1}, HOUR),
        ],
        (ARMOR, HOUR): [series({"policy_name": "waf"}, {"blocked": "true"}, {24: 1}, HOUR)],
        (SQL, HOUR): [series({"database_id": "proj-x:db"}, values={24: 1}, period=HOUR)],
    }
    shield, _, _ = provider(answers)
    found = shield.traffic(SOURCE, ShieldFrame(H1, END))
    assert [(item.surface.role.value, item.surface.name) for item in found] == [
        ("protection", "waf"),
        ("gateway", "edge"),
        ("gateway", "unnamed"),
        ("service", "api"),
        ("database", "db"),
    ]
    assert found[0].usual[Measure.BLOCKED] == (1,) and found[1].usual[Measure.CLIENT_ERROR] == (1,)


def test_a_surface_of_another_project_keeps_that_project_as_its_scope():
    """A project hosting a metrics scope answers for every project it monitors."""

    def run_in(project_id, service):
        labels = {"service_name": service, "project_id": project_id}
        return series(labels, {"response_code_class": "2xx"}, {24: 1}, HOUR)

    answers = {(RUN, HOUR): [run_in("proj-x", "api"), run_in("other", "api"), run_in("other", "web")]}
    shield, _, _ = provider(answers)
    found = shield.traffic(SOURCE, ShieldFrame(H1, END))
    assert [(item.surface.scope, item.surface.name) for item in found] == [
        ("", "api"),  # the source's own
        ("other", "api"),  # same name, another project: not merged
        ("other", "web"),
    ]
    # set up by project number, the IDs in the series cannot be compared: all its own
    by_number, _, _ = provider(answers)
    numbered = by_number.traffic(gcp_source("123456"), ShieldFrame(H1, END))
    assert {item.surface.scope for item in numbered} == {""}


def test_the_longest_window_compares_with_the_weeks_before():
    week = timedelta(days=7)
    shield, metrics, _ = provider({(RUN, week): [run("api", "2xx", {1: 700, 2: 800, 4: 600, 5: 1}, week)]})
    (traffic,) = shield.traffic(SOURCE, ShieldFrame(ShieldWindow.D7, END))
    assert traffic.usual[Measure.OK] == (700, 800, 600)  # four weeks back, no further
    assert metrics.calls[0][2] == END - timedelta(days=35)


# ----- changes to access and defenses ----------------------------------------------------

ADMIN = "admin@example.com"


def audit(timestamp, method, resource_type, labels=None, operation=None, **payload):
    item = {
        "timestamp": timestamp,
        "severity": payload.pop("severity", "NOTICE"),
        "resource": {"type": resource_type, "labels": labels or {}},
        "protoPayload": {"methodName": method, "authenticationInfo": {"principalEmail": ADMIN}, **payload},
    }
    if operation:
        item["operation"] = operation
    return item


def delta(action, role, member):
    return {"action": action, "role": role, "member": member}


WEEK = (ts("2026-10-24T12:00:00Z"), END)


def summaries(changes):
    return [(change.kind, change.level, change.summary, change.target) for change in changes]


def test_the_filter_names_the_log_rules_out_the_routine_and_asks_for_the_methods():
    filter_ = changes_filter("proj-x", *WEEK)
    assert 'logName="projects/proj-x/logs/cloudaudit.googleapis.com%2Factivity"' in filter_
    assert 'timestamp>="2026-10-24T12:00:00.000000Z" AND timestamp<"2026-10-31T12:00:00.000000Z"' in filter_
    assert 'NOT resource.type=("gce_instance" OR' in filter_
    assert 'NOT protoPayload.methodName="iam.serviceAccounts.actAs"' in filter_
    assert 'protoPayload.methodName:("SetIamPolicy" OR' in filter_ and '"compute.firewalls"' in filter_


def test_a_project_policy_update_lists_its_binding_changes():
    deltas = [
        delta("ADD", "roles/run.invoker", "allUsers"),
        delta("ADD", "roles/editor", "user:new@example.com"),
        delta("ADD", "roles/logging.viewer", "serviceAccount:ci@proj-x.iam.gserviceaccount.com"),
        delta("REMOVE", "roles/storage.admin", "user:gone@example.com"),
    ]
    item = audit(
        "2026-10-30T10:00:00Z",
        "SetIamPolicy",
        "project",
        {"project_id": "proj-x"},
        serviceData={"policyDelta": {"bindingDeltas": deltas}},
    )
    changes = parse_changes([item], *WEEK)
    assert summaries(changes) == [
        (
            ChangeKind.PUBLIC,
            Level.ALERT,
            "Granted roles/run.invoker to allUsers: open to everyone",
            "project proj-x",
        ),
        (ChangeKind.ACCESS, Level.WATCH, "Granted roles/editor to user:new@example.com", "project proj-x"),
        (
            ChangeKind.ACCESS,
            Level.INFO,
            "Granted roles/logging.viewer to serviceAccount:ci@proj-x.iam.gserviceaccount.com",
            "project proj-x",
        ),
        (
            ChangeKind.ACCESS,
            Level.INFO,
            "Revoked roles/storage.admin from user:gone@example.com",
            "project proj-x",
        ),
    ]
    assert {change.actor for change in changes} == {ADMIN}


def test_a_long_policy_update_is_cut_with_a_count():
    deltas = [delta("ADD", "roles/viewer", f"user:u{index}@example.com") for index in range(11)]
    item = audit(
        "2026-10-30T10:00:00Z",
        "SetIamPolicy",
        "project",
        serviceData={"policyDelta": {"bindingDeltas": deltas}},
    )
    changes = parse_changes([item], *WEEK)
    assert len(changes) == 9 and changes[-1].summary == "…and 3 more binding changes"


def test_a_policy_set_without_deltas_says_whether_it_opens_the_resource():
    labels = {"service_name": "api", "revision_name": "api-1"}
    open_ = audit(
        "2026-10-30T10:00:00Z",
        "google.cloud.run.v1.Services.SetIamPolicy",
        "cloud_run_revision",
        labels,
        request={"policy": {"bindings": [{"role": "roles/run.invoker", "members": ["allUsers"]}]}},
    )
    closed = audit(
        "2026-10-30T11:00:00Z",
        "google.iam.v1.IAMPolicy.SetIamPolicy",
        "pubsub_topic",
        {"topic_id": "jobs"},
        request={
            "policy": {"bindings": [{"role": "roles/pubsub.publisher", "members": ["serviceAccount:a@b"]}]}
        },
    )
    assert summaries(parse_changes([open_, closed], *WEEK)) == [
        (ChangeKind.ACCESS, Level.INFO, "Access policy set (1 binding)", "Pub/Sub topic jobs"),
        # a deploy may set it every time: worth a look, not an alarm
        (
            ChangeKind.PUBLIC,
            Level.WATCH,
            "Access policy set, open to everyone (roles/run.invoker)",
            "Cloud Run service api",
        ),
    ]


def test_keys_firewalls_policies_and_databases_are_named():
    items = [
        audit(
            "2026-10-30T01:00:00Z",
            "google.iam.admin.v1.CreateServiceAccountKey",
            "service_account",
            {"email_id": "ci@p"},
        ),
        audit(
            "2026-10-30T02:00:00Z",
            "google.iam.admin.v1.CreateServiceAccount",
            "service_account",
            {"email_id": "new@p"},
        ),
        audit(
            "2026-10-30T03:00:00Z",
            "v1.compute.firewalls.insert",
            "gce_firewall_rule",
            {"firewall_rule_id": "allow-all"},
        ),
        audit(
            "2026-10-30T04:00:00Z",
            "v1.compute.securityPolicies.removeRule",
            "network_security_policy",
            {"policy_name": "waf"},
        ),
        audit(
            "2026-10-30T05:00:00Z",
            "google.appengine.v1.Firewall.UpdateIngressRule",
            "gae_app",
            {"module_id": "default"},
        ),
        audit(
            "2026-10-30T06:00:00Z",
            "cloudsql.users.update",
            "cloudsql_database",
            {"database_id": "proj-x:orders"},
        ),
        audit(
            "2026-10-30T07:00:00Z",
            "cloudsql.instances.update",
            "cloudsql_database",
            {"database_id": "proj-x:orders"},
            request={
                "body": {"settings": {"ipConfiguration": {"authorizedNetworks": [{"value": "0.0.0.0/0"}]}}}
            },
        ),
        audit(
            "2026-10-30T08:00:00Z",
            "cloudsql.instances.patch",
            "cloudsql_database",
            {"database_id": "proj-x:orders"},
        ),
        audit("2026-10-30T09:00:00Z", "something.Else", "project"),
    ]
    assert summaries(parse_changes(items, *WEEK)) == [
        (ChangeKind.DATABASE, Level.WATCH, "Database settings changed", "Cloud SQL instance orders"),
        (
            ChangeKind.PUBLIC,
            Level.ALERT,
            "Database opened to every address (0.0.0.0/0)",
            "Cloud SQL instance orders",
        ),
        (
            ChangeKind.CREDENTIAL,
            Level.WATCH,
            "Database user changed (password or host)",
            "Cloud SQL instance orders",
        ),
        (ChangeKind.DEFENSE, Level.WATCH, "App Engine firewall rule changed", "App Engine default"),
        (ChangeKind.DEFENSE, Level.WATCH, "Protection rule removed", "Cloud Armor policy waf"),
        (ChangeKind.DEFENSE, Level.WATCH, "Firewall rule created", "firewall rule allow-all"),
        (ChangeKind.IDENTITY, Level.INFO, "Service account created", "service account new@p"),
        (ChangeKind.CREDENTIAL, Level.WATCH, "Service account key created", "service account ci@p"),
    ]


def test_an_operation_counts_once_at_its_end_and_a_refused_exposure_is_not_an_alarm():
    labels = {"policy_name": "waf"}
    first = audit(
        "2026-10-30T10:00:00Z",
        "v1.compute.securityPolicies.patchRule",
        "network_security_policy",
        labels,
        operation={"id": "op-1", "first": True},
    )
    last = audit(
        "2026-10-30T10:00:09Z",
        "v1.compute.securityPolicies.patchRule",
        "network_security_policy",
        labels,
        operation={"id": "op-1", "last": True},
    )
    refused = audit(
        "2026-10-30T11:00:00Z",
        "SetIamPolicy",
        "project",
        {"project_id": "proj-x"},
        severity="ERROR",
        status={"code": 7, "message": "denied"},
        serviceData={"policyDelta": {"bindingDeltas": [delta("ADD", "roles/viewer", "allUsers")]}},
    )
    too_old = audit("2026-10-01T10:00:00Z", "v1.compute.firewalls.insert", "gce_firewall_rule")
    changes = parse_changes([refused, last, first, too_old, "garbage", {"timestamp": "nope"}], *WEEK)
    assert [(change.summary, change.at, change.failed, change.level) for change in changes] == [
        ("Granted roles/viewer to allUsers: open to everyone", ts("2026-10-30T11:00:00Z"), True, Level.WATCH),
        ("Protection rule changed", ts("2026-10-30T10:00:09Z"), False, Level.INFO),
    ]


# ----- refused requests and logins ---------------------------------------------------------


def test_the_request_filter_reads_every_request_log_by_status():
    filter_ = requests_filter("proj-x", ts("2026-10-31T06:00:00Z"), END)
    assert filter_.startswith('httpRequest.status>=400 AND (resource.type="http_load_balancer" OR logName=')
    assert '"projects/proj-x/logs/run.googleapis.com%2Frequests"' in filter_
    assert '"projects/proj-x/logs/appengine.googleapis.com%2Frequest_log"' in filter_
    assert 'timestamp>="2026-10-31T06:00:00.000000Z"' in filter_
    assert 'resource.type="cloudsql_database"' in logins_filter(ts("2026-10-31T06:00:00Z"), END)


BALANCER_ENTRY = {
    "timestamp": "2026-10-31T11:00:00.100Z",
    "resource": {
        "type": "http_load_balancer",
        "labels": {"url_map_name": "edge", "backend_service_name": "b"},
    },
    "httpRequest": {
        "requestMethod": "get",
        "requestUrl": "https://api.example.com/.env?token=secret",
        "status": 403,
        "remoteIp": "9.9.9.9",
        "userAgent": "zgrab/0.x",
    },
    "jsonPayload": {
        "statusDetails": "denied_by_security_policy",
        "enforcedSecurityPolicy": {"name": "waf", "outcome": "DENY", "priority": 1000.0},
        # the API's JSON payloads carry numbers as floats
        "securityPolicyRequestData": {"remoteIpInfo": {"regionCode": "NL", "asn": 64500.0}},
    },
}
RUN_ENTRY = {
    "timestamp": "2026-10-31T11:01:00Z",
    "resource": {"type": "cloud_run_revision", "labels": {"service_name": "api", "revision_name": "api-1"}},
    "httpRequest": {
        "requestMethod": "POST",
        "requestUrl": "https://api.example.com/login",
        "status": 401,
        "remoteIp": "8.8.8.8",
    },
}
APP_ENGINE_ENTRY = {
    "timestamp": "2026-10-31T11:02:00Z",
    "resource": {"type": "gae_app", "labels": {"module_id": "default", "version_id": "v1"}},
    "httpRequest": {"status": 404},
    "protoPayload": {
        "ip": "7.7.7.7",
        "method": "GET",
        "resource": "/wp-login.php?x=1",
        "status": 404,
        "userAgent": "Mozilla/5.0",
        "line": [{"logMessage": "never read"}],
    },
}


def test_requests_are_read_from_each_platforms_own_shape():
    other = {
        "timestamp": "2026-10-31T11:03:00Z",
        "resource": {"type": "gce_instance"},
        "httpRequest": {"status": 500},
    }
    edge, run_, gae = parse_requests([BALANCER_ENTRY, RUN_ENTRY, APP_ENGINE_ENTRY, other, "garbage"])
    assert (edge.surface, edge.ip, edge.method, edge.path, edge.status) == (
        Surface(SurfaceRole.GATEWAY, "load_balancer", "edge"),
        "9.9.9.9",
        "GET",
        "/.env",
        403,
    )
    assert (edge.country, edge.network, edge.blocked, edge.tags, edge.user_agent) == (
        "NL",
        "AS64500",
        True,
        ("secrets",),
        "zgrab/0.x",
    )
    assert (edge.policy, run_.policy) == ("waf", "")
    assert (run_.surface.name, run_.ip, run_.path, run_.status, run_.blocked, run_.tags) == (
        "api",
        "8.8.8.8",
        "/login",
        401,
        False,
        (),
    )
    assert (gae.surface, gae.ip, gae.method, gae.path, gae.status, gae.tags) == (
        Surface(SurfaceRole.SERVICE, "app_engine", "default"),
        "7.7.7.7",
        "GET",
        "/wp-login.php",
        404,
        ("wordpress", "php"),
    )


def test_a_request_the_sign_in_answered_is_told_from_one_the_backend_answered():
    def entry(status, details):
        return {
            **BALANCER_ENTRY,
            "httpRequest": {**BALANCER_ENTRY["httpRequest"], "status": status},
            "jsonPayload": {
                "statusDetails": details,
                "enforcedSecurityPolicy": {"name": "waf", "outcome": "ACCEPT"},
            },
        }

    sent, refused, backend = parse_requests(
        [
            entry(302, "handled_by_identity_aware_proxy"),  # sent to the sign-in page
            entry(403, "handled_by_identity_aware_proxy"),  # signed in, not allowed
            entry(302, "response_sent_by_backend"),  # the application's own redirect
        ]
    )
    assert (sent.turned_away, sent.status, sent.blocked) == (True, 302, False)
    assert (refused.turned_away, backend.turned_away) == (True, False)
    # a policy's denial is not the sign-in's, and the other platforms' logs do not say
    denied, run_, gae = parse_requests([BALANCER_ENTRY, RUN_ENTRY, APP_ENGINE_ENTRY])
    assert (denied.blocked, denied.turned_away, run_.turned_away, gae.turned_away) == (
        True,
        False,
        False,
        False,
    )


def test_a_request_a_rule_in_preview_would_have_denied_names_the_rule():
    def entry(payload):
        return {**BALANCER_ENTRY, "jsonPayload": payload}

    accepted = {"name": "waf", "outcome": "ACCEPT", "priority": 2147483647.0}
    trial = {"name": "waf", "outcome": "DENY", "priority": 2002.0, "preview": True}
    went_through, quiet, denied, unjudged = parse_requests(
        [
            entry({"enforcedSecurityPolicy": accepted, "previewSecurityPolicy": trial}),
            entry(
                {"enforcedSecurityPolicy": accepted, "previewSecurityPolicy": {**trial, "outcome": "ACCEPT"}}
            ),
            # an enforced rule denied it first: the preview one let nothing through
            entry(
                {
                    "statusDetails": "denied_by_security_policy",
                    "enforcedSecurityPolicy": {"name": "waf", "outcome": "DENY"},
                    "previewSecurityPolicy": trial,
                }
            ),
            entry({"previewSecurityPolicy": trial}),
        ]
    )
    assert (went_through.preview, went_through.policy, went_through.blocked) == ("2002", "waf", False)
    assert (quiet.preview, denied.preview, denied.blocked) == ("", "", True)
    assert (unjudged.preview, unjudged.policy) == ("2002", "waf")  # the preview names the policy too


def test_refused_logins_are_read_from_mysql_and_postgres_lines():
    def line(text, at="2026-10-31T11:00:00Z"):
        labels = {"database_id": "proj-x:orders"}
        return {
            "timestamp": at,
            "resource": {"type": "cloudsql_database", "labels": labels},
            "textPayload": text,
        }

    mysql = "2026-10-31T11:00:00.1Z 66 [Note] [MY-010926] [Server] Access denied for user 'root'@'1.2.3.4'"
    postgres = (
        '2026-10-31 11:00:01 UTC [9]: db=app,user=app FATAL:  password authentication failed for user "app"'
    )
    logins = parse_logins([line(f"{mysql} (using password: YES)"), line(postgres), line("an unrelated line")])
    assert [(login.database, login.user, login.host) for login in logins] == [
        ("orders", "root", "1.2.3.4"),
        ("orders", "app", ""),
    ]


def test_the_provider_reads_changes_and_the_refused_through_the_log_reader():
    entries = {
        "changes": [
            audit(
                "2026-10-30T03:00:00Z",
                "v1.compute.firewalls.insert",
                "gce_firewall_rule",
                {"firewall_rule_id": "x"},
            )
        ],
        "requests": [BALANCER_ENTRY, RUN_ENTRY],
        "logins": [],
    }
    shield, _, asked = provider({}, entries)
    assert [change.summary for change in shield.changes(SOURCE, *WEEK)] == ["Firewall rule created"]
    sample = shield.refused(SOURCE, ts("2026-10-31T06:00:00Z"), END, limit=2)
    assert (len(sample.requests), sample.logins, sample.capped) == (2, (), True)  # a full page: more exist
    assert sorted(limit for _, limit in asked) == [2, 300, 500]


# ----- one address ---------------------------------------------------------------------------


def test_the_address_filter_reads_every_request_of_one_address():
    filter_ = address_filter("proj-x", "9.9.9.9", ts("2026-10-31T06:00:00Z"), END)
    assert filter_.startswith(
        '(httpRequest.remoteIp="9.9.9.9" OR protoPayload.ip="9.9.9.9") AND (resource.type='
    )
    assert "status" not in filter_  # answered requests are the point
    assert '"projects/proj-x/logs/appengine.googleapis.com%2Frequest_log"' in filter_
    assert 'timestamp>="2026-10-31T06:00:00.000000Z"' in filter_


def test_the_block_command_is_a_deny_rule_with_the_priority_left_to_the_user():
    assert block_command("proj-x", "waf", "9.9.9.9", "2026-10-31") == (
        "gcloud compute security-policies rules create PRIORITY --project=proj-x --security-policy=waf"
        " --src-ip-ranges=9.9.9.9/32 --action=deny-403"
        " --description='Blocked after an OpsDeck review on 2026-10-31'"
    )
    command = block_command("proj-x", "my policy; rm -rf ~", "2001:db8::1", "2026-10-31")
    assert "--security-policy='my policy; rm -rf ~'" in command  # quoted: pasting it runs one command
    assert "--src-ip-ranges=2001:db8::1/128" in command


def test_the_provider_reads_an_address_through_the_log_reader():
    answered = {
        **RUN_ENTRY,
        "httpRequest": {**RUN_ENTRY["httpRequest"], "status": 200, "remoteIp": "9.9.9.9"},
    }
    shield, _, asked = provider({}, {"requests": [BALANCER_ENTRY, answered]})
    sample = shield.requests_from(SOURCE, "9.9.9.9", ts("2026-10-31T06:00:00Z"), END, limit=5)
    assert [(item.status, item.policy) for item in sample.requests] == [(403, "waf"), (200, "")]
    assert sample.capped is False
    ((filter_, limit),) = asked
    assert 'httpRequest.remoteIp="9.9.9.9"' in filter_ and limit == 5
    assert shield.block_command(SOURCE, "9.9.9.9", "waf").startswith(
        "gcloud compute security-policies rules create PRIORITY --project=proj-x --security-policy=waf"
    )


# ----- past the gateways -----------------------------------------------------------------------


def run_entry(url, agent="", address="9.9.9.9", status=200):
    return {
        "timestamp": "2026-10-31T11:00:00Z",
        "resource": {"type": "cloud_run_revision", "labels": {"service_name": "api"}},
        "httpRequest": {
            "requestMethod": "GET",
            "requestUrl": url,
            "status": status,
            "remoteIp": address,
            "userAgent": agent,
        },
    }


def app_engine_entry(host, address="7.7.7.7", agent="Mozilla/5.0"):
    return {
        "timestamp": "2026-10-31T11:00:00Z",
        "resource": {"type": "gae_app", "labels": {"module_id": "default"}},
        "httpRequest": {"status": 200},
        "protoPayload": {
            "ip": address,
            "host": host,
            "method": "GET",
            "resource": "/",
            "status": 200,
            "userAgent": agent,
        },
    }


def test_the_direct_filter_asks_each_platforms_log_for_its_own_address():
    filter_ = direct_filter("proj-x", ts("2026-10-31T06:00:00Z"), END, callers=False)
    assert (
        '(logName="projects/proj-x/logs/run.googleapis.com%2Frequests" AND httpRequest.requestUrl:".run.app")'
    ) in filter_
    assert (
        '(logName="projects/proj-x/logs/appengine.googleapis.com%2Frequest_log"'
        ' AND protoPayload.host:".appspot.com")'
    ) in filter_
    assert "http_load_balancer" not in filter_ and 'timestamp>="2026-10-31T06:00:00.000000Z"' in filter_
    # the platform's callers are read apart, so they never crowd strangers out
    callers = (
        '(httpRequest.userAgent=~"^(Google-Cloud-Scheduler|Google-Cloud-Tasks|APIs-Google|'
        'GoogleStackdriverMonitoring-UptimeChecks)" OR protoPayload.userAgent=~"^(Google-Cloud-Scheduler|'
        'Google-Cloud-Tasks|APIs-Google|GoogleStackdriverMonitoring-UptimeChecks)"'
        ' OR protoPayload.ip=~"^0[.]1[.]0[.]")'
    )
    assert f" AND NOT {callers} AND " in filter_
    assert f" AND {callers} AND " in direct_filter("proj-x", ts("2026-10-31T06:00:00Z"), END, callers=True)


def test_a_request_is_direct_by_the_host_it_was_sent_to():
    own, custom, tricky, gae_own, gae_custom, edge = parse_requests(
        [
            run_entry("https://api-abc123-uc.a.run.app/v1/x"),
            run_entry("https://api.example.com/v1/x"),
            # the own address only in the query: sent to the custom domain all the same
            run_entry("https://api.example.com/go?next=https://api-abc123-uc.a.run.app/"),
            app_engine_entry("default-dot-proj-x.uc.r.appspot.com"),
            app_engine_entry("www.example.com"),
            BALANCER_ENTRY,
        ]
    )
    assert [item.direct for item in (own, custom, tricky, gae_own, gae_custom, edge)] == [
        True,
        False,
        False,
        True,
        False,
        False,
    ]


def test_the_platforms_own_callers_are_named():
    scheduler, tasks, pubsub, stranger, cron, fetch = parse_requests(
        [
            run_entry("https://api-abc-uc.a.run.app/run", "Google-Cloud-Scheduler", "34.1.1.1"),
            run_entry("https://api-abc-uc.a.run.app/run", "Google-Cloud-Tasks", "35.1.1.1"),
            run_entry("https://api-abc-uc.a.run.app/push", "APIs-Google; (+https://developers.google.com)"),
            run_entry("https://api-abc-uc.a.run.app/", "curl/8.4.0"),
            app_engine_entry(
                "proj-x.appspot.com", "0.1.0.2", "AppEngine-Google; (+http://code.google.com/appengine)"
            ),
            # another App Engine app fetching this one says the same, from an ordinary address
            app_engine_entry(
                "proj-x.appspot.com", "8.8.8.8", "AppEngine-Google; (+http://code.google.com/appengine)"
            ),
        ]
    )
    assert [item.caller for item in (scheduler, tasks, pubsub, stranger, cron, fetch)] == [
        "Cloud Scheduler",
        "Cloud Tasks",
        "Pub/Sub",
        "",
        "App Engine cron and tasks",
        "",
    ]


def test_the_provider_reads_strangers_and_callers_apart_and_judges_each_entry_itself():
    scheduler = run_entry("https://api-abc-uc.a.run.app/run", "Google-Cloud-Scheduler", "34.1.1.1")
    asked = []

    def read_entries(source, filter_, limit):
        asked.append((filter_, limit))
        if " AND NOT (httpRequest.userAgent" in filter_:
            return [
                run_entry("https://api-abc-uc.a.run.app/"),
                # matched the filter by its query string: not sent to the own address
                run_entry("https://api.example.com/go?next=https://api-abc-uc.a.run.app/"),
            ]
        return [scheduler]

    shield = GcpShieldProvider(FakeMetrics({}), read_entries)
    sample = shield.direct(SOURCE, ts("2026-10-31T06:00:00Z"), END, limit=2)
    assert [(item.ip, item.caller) for item in sample.requests] == [("9.9.9.9", "")]
    assert [(item.ip, item.caller) for item in sample.calls] == [("34.1.1.1", "Cloud Scheduler")]
    assert (sample.capped, sample.calls_capped) == (True, False)  # a full page, whatever the parser kept
    assert [limit for _, limit in asked] == [2, 2]


def test_one_surfaces_requests_are_picked_by_its_own_log_and_how_its_metrics_count_them():
    run = Surface(SurfaceRole.SERVICE, "cloud_run", "api")
    app = Surface(SurfaceRole.SERVICE, "app_engine", "default")
    edge = Surface(SurfaceRole.GATEWAY, "load_balancer", "edge")
    waf = Surface(SurfaceRole.PROTECTION, "cloud_armor", 'waf"x')
    assert surface_clause("proj-x", run, Measure.SERVER_ERROR) == (
        'logName="projects/proj-x/logs/run.googleapis.com%2Frequests"'
        ' AND resource.labels.service_name="api" AND httpRequest.status>=500'
    )
    assert surface_clause("proj-x", app, Measure.CLIENT_ERROR) == (
        'logName="projects/proj-x/logs/appengine.googleapis.com%2Frequest_log"'
        ' AND resource.labels.module_id="default" AND httpRequest.status>=400 AND httpRequest.status<500'
    )
    assert surface_clause("proj-x", edge, None) == (
        'resource.type="http_load_balancer" AND resource.labels.url_map_name="edge"'
    )
    # a policy is told by the balancer's entries it judged, and counts verdicts, not statuses
    judged = 'resource.type="http_load_balancer" AND jsonPayload.enforcedSecurityPolicy.name="waf\\"x"'
    denied = 'jsonPayload.enforcedSecurityPolicy.outcome="DENY"'
    assert surface_clause("proj-x", waf, Measure.BLOCKED) == f"{judged} AND {denied}"
    assert surface_clause("proj-x", waf, Measure.OK) == f"{judged} AND NOT {denied}"
    assert surface_filter("proj-x", edge, Measure.OK, ts("2026-10-31T06:00:00Z"), END).endswith(
        ' AND httpRequest.status<400 AND timestamp>="2026-10-31T06:00:00.000000Z"'
        ' AND timestamp<"2026-10-31T12:00:00.000000Z"'
    )
    with pytest.raises(ValidationError, match="reads no requests of 'cloud_sql'"):
        surface_clause("proj-x", Surface(SurfaceRole.DATABASE, "cloud_sql", "main"), None)
    with pytest.raises(ValidationError, match="No request ends as 'connections'"):
        surface_clause("proj-x", run, Measure.CONNECTIONS)


def test_the_provider_reads_one_surfaces_requests_and_links_to_them():
    asked = []

    def read_entries(source, filter_, limit):
        asked.append((filter_, limit))
        return [
            run_entry("https://api-abc-uc.a.run.app/jobs/export", "Google-Cloud-Tasks", "198.51.100.4"),
            run_entry("https://api.example.com/jobs/export"),
        ]

    shield = GcpShieldProvider(FakeMetrics({}), read_entries)
    run = Surface(SurfaceRole.SERVICE, "cloud_run", "api")
    start = ts("2026-10-31T06:00:00Z")
    sample = shield.requests_of(SOURCE, run, Measure.SERVER_ERROR, start, END, limit=2)
    assert asked == [(surface_filter("proj-x", run, Measure.SERVER_ERROR, start, END), 2)]
    assert [(item.caller, item.direct, item.path) for item in sample.requests] == [
        ("Cloud Tasks", True, "/jobs/export"),
        ("", False, "/jobs/export"),
    ]
    assert sample.capped  # a full page
    url = shield.requests_url(SOURCE, run, Measure.SERVER_ERROR, start, END)
    assert url.startswith("https://console.cloud.google.com/logs/query;query=logName%3D%22projects%2Fproj-x")
    assert "httpRequest.status%3E%3D500" in url and url.endswith("?project=proj-x")
    assert ";timeRange=2026-10-31T06%3A00%3A00.000000Z%2F2026-10-31T12%3A00%3A00.000000Z" in url
    # a surface of another project is read where it writes its logs
    there = Surface(SurfaceRole.SERVICE, "cloud_run", "api", "proj-z")
    url = shield.requests_url(SOURCE, there, None, start, END)
    assert "logName%3D%22projects%2Fproj-z%2Flogs%2Frun.googleapis.com%252Frequests%22" in url
    assert url.endswith("?project=proj-z")
    # a database logs no requests: everything its instance logged is the evidence
    database = Surface(SurfaceRole.DATABASE, "cloud_sql", "orders")
    url = shield.requests_url(SOURCE, database, Measure.REFUSED, start, END)
    expected = 'resource.type="cloudsql_database" AND resource.labels.database_id="proj-x:orders"'
    assert f";query={quote(expected, safe='')};" in url
    with pytest.raises(ValidationError, match="no logs of 'spanner' databases"):
        shield.requests_url(SOURCE, Surface(SurfaceRole.DATABASE, "spanner", "ledger"), None, start, END)
    # the balancer Google runs has no name to look for in the logs
    unnamed = Surface(SurfaceRole.GATEWAY, "load_balancer", "unnamed")
    with pytest.raises(ValidationError, match="cannot be told apart"):
        shield.requests_of(SOURCE, unnamed, None, start, END, limit=2)
    with pytest.raises(ValidationError, match="cannot be told apart"):
        shield.requests_url(SOURCE, unnamed, None, start, END)


# ----- how services let requests in ---------------------------------------------------------

API_RUN = Surface(SurfaceRole.SERVICE, "cloud_run", "api")
JOBS_RUN = Surface(SurfaceRole.SERVICE, "cloud_run", "jobs")
WEB_GAE = Surface(SurfaceRole.SERVICE, "app_engine", "default")


def run_service(name, ingress="all", region="us-east1", **notes):
    annotations = {"run.googleapis.com/ingress": ingress}
    annotations |= {f"run.googleapis.com/{key.replace('_', '-')}": value for key, value in notes.items()}
    return {
        "metadata": {
            "name": name,
            "annotations": annotations,
            "labels": {"cloud.googleapis.com/location": region},
        }
    }


def invokers(*members):
    return {"bindings": [{"role": "roles/run.invoker", "members": list(members)}]} if members else {}


def test_a_cloud_run_door_is_its_ingress_and_who_may_invoke_it():
    everyone = run_door(API_RUN, run_service("api"), invokers("allUsers"))
    assert everyone == Door(API_RUN, Access.OPEN, Reach.ANYWHERE, "allUsers may invoke it")
    accounts = run_door(API_RUN, run_service("api", "internal"), invokers("allAuthenticatedUsers"))
    assert (accounts.access, accounts.reach) == (Access.OPEN, Reach.INTERNAL)  # any Google account is anyone
    private = run_door(
        API_RUN,
        run_service("api", "internal-and-cloud-load-balancing"),
        invokers("serviceAccount:caller@proj-x.iam.gserviceaccount.com"),
    )
    assert private == Door(API_RUN, Access.IDENTITY, Reach.GATEWAY, "IAM")
    assert run_door(API_RUN, run_service("api"), {}).access is Access.IDENTITY  # nobody was granted it
    behind_iap = run_door(API_RUN, run_service("api", iap_enabled="true"), invokers("allUsers"))
    assert (behind_iap.access, behind_iap.detail) == (Access.SIGN_IN, "Identity-Aware Proxy")
    unchecked = run_door(API_RUN, run_service("api", "all", invoker_iam_disabled="true"), {})
    assert (unchecked.access, unchecked.detail) == (Access.OPEN, "the invoker check is off")
    unread = run_door(API_RUN, run_service("api"), None, "No permission")
    assert (unread.access, unread.reach, unread.detail) == (None, Reach.ANYWHERE, "No permission")


def test_an_app_engine_door_is_open_unless_a_sign_in_is_in_front():
    service = {
        "id": "default",
        "networkSettings": {"ingressTrafficAllowed": "INGRESS_TRAFFIC_ALLOWED_INTERNAL_AND_LB"},
    }
    assert app_engine_door(WEB_GAE, {}, service) == Door(
        WEB_GAE, Access.OPEN, Reach.GATEWAY, "App Engine has no check of its own"
    )
    behind_iap = app_engine_door(WEB_GAE, {"iap": {"enabled": True}}, {"id": "default"})
    assert (behind_iap.access, behind_iap.reach) == (Access.SIGN_IN, Reach.ANYWHERE)


def admin(handler):
    return ServiceAdminClient(
        load_credentials=lambda: "creds",
        headers_for=lambda credentials: {"authorization": f"Bearer {credentials}"},
        transport=httpx.MockTransport(handler),
    )


def test_doors_are_read_per_platform_and_only_for_the_platforms_asked():
    asked = []

    def handler(request):
        asked.append(request.url.path)
        path = request.url.path
        if path == "/apis/serving.knative.dev/v1/namespaces/proj-x/services":
            if "continue" not in request.url.params:
                return httpx.Response(
                    200,
                    json={
                        "items": [run_service("api"), run_service("other")],
                        "metadata": {"continue": "p2"},
                    },
                )
            # the same name in a second region, closed: the widest door counts
            return httpx.Response(200, json={"items": [run_service("api", "internal", "europe-west1")]})
        if path.endswith("/locations/us-east1/services/api:getIamPolicy"):
            return httpx.Response(200, json=invokers("allUsers"))
        if path.endswith("/locations/europe-west1/services/api:getIamPolicy"):
            return httpx.Response(200, json={})
        return httpx.Response(404, json={"error": {"message": "unexpected"}})

    doors = read_doors(admin(handler), "proj-x", [API_RUN, JOBS_RUN])
    assert doors == [
        Door(API_RUN, Access.OPEN, Reach.ANYWHERE, "allUsers may invoke it"),
        Door(JOBS_RUN),  # not among the project's services any more
    ]
    assert not any("appengine" in path or "/apps/" in path for path in asked)
    assert not any("services/other" in path for path in asked)  # nobody asked about it


def test_a_surface_of_another_project_is_asked_about_there():
    asked = []

    def handler(request):
        asked.append(request.url.path)
        if request.url.path.endswith("/namespaces/other/services"):
            return httpx.Response(200, json={"items": [run_service("api", "internal")]})
        if request.url.path.endswith("/namespaces/proj-x/services"):
            return httpx.Response(200, json={"items": [run_service("api")]})
        return httpx.Response(200, json=invokers("allUsers"))

    elsewhere = Surface(SurfaceRole.SERVICE, "cloud_run", "api", "other")
    own, foreign = read_doors(admin(handler), "proj-x", [API_RUN, elsewhere])
    assert (own.reach, foreign.reach, foreign.surface) == (Reach.ANYWHERE, Reach.INTERNAL, elsewhere)
    assert "/v1/projects/other/locations/us-east1/services/api:getIamPolicy" in asked


def test_a_platform_that_cannot_be_read_leaves_its_doors_unknown_and_says_why():
    def handler(request):
        if request.url.host == "run.googleapis.com":
            return httpx.Response(403, json={"error": {"message": "Permission 'run.services.list' denied"}})
        if request.url.path == "/v1/apps/proj-x":
            return httpx.Response(200, json={"iap": {"enabled": True}})
        return httpx.Response(200, json={"services": [{"id": "default"}]})

    run_, gae = read_doors(admin(handler), "proj-x", [API_RUN, WEB_GAE])
    assert (run_.access, run_.reach) == (None, None) and "roles/run.viewer" in run_.detail
    assert gae == Door(WEB_GAE, Access.SIGN_IN, Reach.ANYWHERE, "Identity-Aware Proxy")


def test_a_policy_that_cannot_be_read_keeps_the_ingress_and_a_disabled_api_says_how_to_enable_it():
    def handler(request):
        if request.url.path.endswith(":getIamPolicy"):
            return httpx.Response(403, json={"error": {"message": "Permission denied"}})
        if request.url.host == "appengine.googleapis.com":
            message = "App Engine Admin API has not been used in project 1 before or it is disabled"
            return httpx.Response(403, json={"error": {"message": message}})
        return httpx.Response(200, json={"items": [run_service("api", "internal")]})

    run_, gae = read_doors(admin(handler), "proj-x", [API_RUN, WEB_GAE])
    assert (run_.access, run_.reach) == (None, Reach.INTERNAL) and "roles/run.viewer" in run_.detail
    assert gae.access is None and "gcloud services enable appengine.googleapis.com" in gae.detail


def test_the_provider_reads_doors_only_with_an_admin_client():
    shield, _, _ = provider({})
    assert shield.doors(SOURCE, [API_RUN]) == [Door(API_RUN)]
    with_admin = GcpShieldProvider(
        FakeMetrics({}),
        lambda *_: [],
        admin=admin(lambda request: httpx.Response(200, json={"items": []})),
    )
    assert with_admin.doors(SOURCE, [API_RUN]) == [Door(API_RUN)]
    assert shield.routes(SOURCE, [API_RUN]) == RouteMap()
    assert with_admin.routes(SOURCE, [API_RUN]) == RouteMap()  # no load balancer in the project


# ----- the doors of the databases ----------------------------------------------------------------

ORDERS_SQL = Surface(SurfaceRole.DATABASE, "cloud_sql", "orders")
PLAIN = "ALLOW_UNENCRYPTED_AND_ENCRYPTED"
OFFICE = {"name": "office", "value": "203.0.113.7/32"}


def sql_instance(name="orders", public=True, networks=(), ssl="ENCRYPTED_ONLY", backups=True, kept=True):
    ip = {"ipv4Enabled": public, "authorizedNetworks": list(networks)}
    if ssl:
        ip["sslMode"] = ssl
    settings = {
        "ipConfiguration": ip,
        "backupConfiguration": {"enabled": backups},
        "deletionProtectionEnabled": kept,
    }
    return {"name": name, "instanceType": "CLOUD_SQL_INSTANCE", "settings": settings}


def test_a_database_door_is_the_networks_that_may_connect():
    private = sql_door(ORDERS_SQL, sql_instance(public=False))
    assert private == Door(ORDERS_SQL, Access.IDENTITY, Reach.INTERNAL, "it has no public address")
    connectors = sql_door(ORDERS_SQL, sql_instance())
    assert connectors.reach is Reach.GATEWAY and "Cloud SQL connectors" in connectors.detail
    listed = sql_door(ORDERS_SQL, sql_instance(networks=[OFFICE, {"value": "198.51.100.0/24"}]))
    assert (listed.reach, listed.detail) == (
        Reach.LISTED,
        "2 authorized networks: office (203.0.113.7/32), 198.51.100.0/24",
    )
    everyone = sql_door(ORDERS_SQL, sql_instance(networks=[OFFICE, {"name": "all", "value": "0.0.0.0/0"}]))
    assert everyone.reach is Reach.ANYWHERE
    many = [{"value": f"203.0.113.{host}"} for host in range(11)]
    assert sql_door(ORDERS_SQL, sql_instance(networks=many)).detail.endswith("203.0.113.7 and 3 more")
    assert all(door.cautions == () for door in (private, connectors, listed, everyone))
    # the networks as written, for a later reading to tell which one was added
    assert (private.networks, connectors.networks) == ((), ())
    assert listed.networks == ("203.0.113.7/32", "198.51.100.0/24")
    assert everyone.networks == ("203.0.113.7/32", "0.0.0.0/0")


def test_a_database_door_says_what_weakens_it():
    weak = sql_door(ORDERS_SQL, sql_instance(networks=[OFFICE], ssl=PLAIN, backups=False, kept=False))
    assert weak.cautions == (
        "Connections may come unencrypted: SSL is not required.",
        "Automated backups are off.",
        "Deletion protection is off.",
    )
    # the older setting, on an instance that never got the newer one
    legacy = sql_door(ORDERS_SQL, sql_instance(networks=[OFFICE], ssl=""))
    assert legacy.cautions == ("Connections may come unencrypted: SSL is not required.",)
    # the connectors always encrypt, and a replica has no backups of its own
    replica = sql_instance(ssl=PLAIN, backups=False) | {"instanceType": "READ_REPLICA_INSTANCE"}
    assert sql_door(ORDERS_SQL, replica).cautions == ()


def test_database_doors_are_read_from_the_cloud_sql_admin_api():
    asked = []

    def handler(request):
        asked.append((request.url.host, request.url.path, request.url.params.get("pageToken")))
        if request.url.host != "sqladmin.googleapis.com":
            return httpx.Response(404, json={"error": {"message": "unexpected"}})
        if "pageToken" not in request.url.params:
            return httpx.Response(200, json={"items": [sql_instance("other")], "nextPageToken": "p2"})
        return httpx.Response(200, json={"items": [sql_instance(public=False)]})

    gone = Surface(SurfaceRole.DATABASE, "cloud_sql", "gone")
    doors = read_doors(admin(handler), "proj-x", [ORDERS_SQL, gone])
    assert doors == [
        Door(ORDERS_SQL, Access.IDENTITY, Reach.INTERNAL, "it has no public address"),
        Door(gone),
    ]
    assert asked == [
        ("sqladmin.googleapis.com", "/v1/projects/proj-x/instances", None),
        ("sqladmin.googleapis.com", "/v1/projects/proj-x/instances", "p2"),
    ]

    def refused(request):
        return httpx.Response(403, json={"error": {"message": "The client is not authorized"}})

    (unread,) = read_doors(admin(refused), "proj-x", [ORDERS_SQL])
    assert unread.reach is None and "roles/cloudsql.viewer" in unread.detail


# ----- the doors of the buckets -------------------------------------------------------------------

REPORTS = Surface(SurfaceRole.STORAGE, "cloud_storage", "reports")
RAW = Surface(SurfaceRole.STORAGE, "cloud_storage", "raw")
GUESS = "Public access prevention is not enforced on the bucket"
PER_OBJECT = "Access is also set object by object"
NO_UNDO = "Neither soft delete nor versioning is on"


def bucket(name="reports", uniform=True, prevented=False, soft_delete="604800", versions=False, **extra):
    iam = {"uniformBucketLevelAccess": {"enabled": uniform}}
    iam["publicAccessPrevention"] = "enforced" if prevented else "inherited"
    record = {
        "name": name,
        "location": "US-EAST1",
        "iamConfiguration": iam,
        "softDeletePolicy": {"retentionDurationSeconds": soft_delete},
        "versioning": {"enabled": versions},
    }
    return record | extra


def policy(*bindings):
    return {"bindings": [{"role": role, "members": list(members)} for role, *members in bindings]}


PRIVATE = policy(("roles/storage.objectAdmin", "serviceAccount:etl@proj-x.iam.gserviceaccount.com"))


def warnings(door, *starts):
    return [any(caution.startswith(start) for caution in door.cautions) for start in starts]


def test_a_bucket_is_open_when_everyone_is_granted_something_on_it():
    private = bucket_door(REPORTS, bucket(prevented=True), PRIVATE)
    assert private == Door(
        REPORTS, Access.IDENTITY, Reach.ANYWHERE, "only the accounts granted on the bucket or its project"
    )
    viewers = policy(("roles/storage.objectViewer", "allUsers", "group:team@example.com"))
    public = bucket_door(REPORTS, bucket(), viewers)
    assert (public.access, public.detail) == (
        Access.OPEN,
        "it is granted to everyone: allUsers (roles/storage.objectViewer)",
    )
    assert warnings(public, GUESS) == [False]  # it already is public
    google = bucket_door(
        REPORTS, bucket(), policy(("roles/storage.legacyBucketReader", "allAuthenticatedUsers"))
    )
    assert google.access is Access.OPEN and "allAuthenticatedUsers" in google.detail
    # objects created from now on are public, whatever the bucket's own policy says
    shared = bucket_door(REPORTS, bucket(uniform=False, defaultObjectAcl=[{"entity": "allUsers"}]), PRIVATE)
    assert (shared.access, shared.detail) == (Access.OPEN, "new objects are readable by anyone")
    # public access prevention keeps every one of those grants from taking effect
    kept = bucket_door(
        REPORTS, bucket(uniform=False, prevented=True, defaultObjectAcl=[{"entity": "allUsers"}]), viewers
    )
    assert kept.access is Access.IDENTITY
    assert kept.cautions[0] == (
        "Public access prevention keeps these grants to everyone from taking effect:"
        " allUsers (roles/storage.objectViewer), allUsers (default object ACL)."
    )


def test_a_bucket_door_says_what_weakens_it():
    sound = bucket_door(REPORTS, bucket(prevented=True), PRIVATE)
    assert sound.cautions == ()
    weak = bucket_door(REPORTS, bucket(uniform=False, soft_delete="0"), PRIVATE)
    assert warnings(weak, GUESS, PER_OBJECT, NO_UNDO) == [True, True, True]
    # versioning brings an object back as well as soft delete does
    versioned = bucket_door(REPORTS, bucket(prevented=True, soft_delete="0", versions=True), PRIVATE)
    assert versioned.cautions == ()
    # a default ACL means nothing once access is uniform
    uniform = bucket_door(REPORTS, bucket(prevented=True, defaultObjectAcl=[{"entity": "allUsers"}]), PRIVATE)
    assert (uniform.access, uniform.cautions) == (Access.IDENTITY, ())
    # unread permissions: the settings still speak
    unread = bucket_door(REPORTS, bucket(soft_delete="0"), None, "No permission")
    assert (unread.access, unread.reach, unread.detail) == (None, Reach.ANYWHERE, "No permission")
    assert warnings(unread, GUESS, NO_UNDO) == [True, True]


def test_buckets_are_listed_whole_with_their_permissions_and_sizes():
    asked = []

    def handler(request):
        params = request.url.params
        asked.append((request.url.path, params.get("projection"), params.get("pageToken")))
        if request.url.path == "/storage/v1/b":
            if params.get("projection") == "full":  # the ACLs need more than listing
                return httpx.Response(
                    403, json={"error": {"message": "does not have storage.buckets.getIamPolicy"}}
                )
            if "pageToken" not in params:
                return httpx.Response(200, json={"items": [bucket("raw")], "nextPageToken": "p2"})
            return httpx.Response(200, json={"items": [bucket("reports"), bucket("site", prevented=True)]})
        name = request.url.path.split("/")[4]
        if name == "site":
            return httpx.Response(
                403, json={"error": {"message": "does not have storage.buckets.getIamPolicy"}}
            )
        grants = policy(("roles/storage.objectViewer", "allUsers")) if name == "reports" else PRIVATE
        return httpx.Response(200, json=grants)

    found = read_stores(admin(handler), "proj-x", {"raw": 4e12, "site": 2e9, "elsewhere": 1.0}, workers=1)
    assert [
        (store.surface.name, store.door.access, store.size, store.location) for store in found.stores
    ] == [
        ("reports", Access.OPEN, None, "us-east1"),  # the open ones first
        ("raw", Access.IDENTITY, 4e12, "us-east1"),  # then the largest
        ("site", None, 2e9, "us-east1"),
    ]
    assert found.listed and "roles/iam.securityReviewer" in found.stores[2].door.detail
    assert asked[:3] == [
        ("/storage/v1/b", "full", None),
        ("/storage/v1/b", "noAcl", None),
        ("/storage/v1/b", "noAcl", "p2"),
    ]
    assert {path for path, *_ in asked[3:]} == {
        f"/storage/v1/b/{name}/iam" for name in ("raw", "reports", "site")
    }

    def disabled(request):
        message = "Cloud Storage API has not been used in project proj-x before or it is disabled"
        return httpx.Response(403, json={"error": {"message": message}})

    unlisted = read_stores(admin(disabled), "proj-x")
    assert unlisted == Stores(problem=unlisted.problem) and not unlisted.listed
    assert "gcloud services enable storage.googleapis.com --project proj-x" in unlisted.problem
    assert read_stores(admin(lambda request: httpx.Response(200, json={})), "proj-x") == Stores()


def test_the_provider_reads_the_buckets_of_its_own_project_with_their_sizes():
    shield, _, _ = provider({})
    assert shield.stores(SOURCE) == Stores()  # no admin client, nothing to read

    def series(name, project, *values):
        return {
            "resource": {"labels": {"bucket_name": name, "project_id": project}},
            "points": [{"value": {"doubleValue": value}} for value in values],
        }

    metrics = FakeMetrics(
        {
            ("storage.googleapis.com/storage/total_bytes", timedelta(days=2)): [
                series("raw", "proj-x", 3e12, 4e12),
                series("raw", "proj-x", 1e12),  # another storage class of the same bucket
                series("raw", "proj-y", 9e15),  # the metrics scope's other project
            ]
        }
    )

    def handler(request):
        if request.url.path == "/storage/v1/b":
            return httpx.Response(200, json={"items": [bucket("raw", prevented=True)]})
        return httpx.Response(200, json=PRIVATE)

    with_admin = GcpShieldProvider(metrics, lambda *_: [], admin=admin(handler))
    assert with_admin.stores(SOURCE).stores == (
        Store(bucket_door(RAW, bucket("raw", prevented=True), PRIVATE), "us-east1", 5e12),
    )
    assert (
        metrics.calls[0][0] == "storage.googleapis.com/storage/total_bytes" and metrics.calls[0][-1] is True
    )

    class Failing(FakeMetrics):
        def time_series(self, *args, **kwargs):
            raise ShieldError("No permission to read the metrics")

    unsized = GcpShieldProvider(Failing({}), lambda *_: [], admin=admin(handler))
    assert unsized.stores(SOURCE).stores[0].size is None  # the sizes only help to rank


# ----- the ways in through the load balancers ---------------------------------------------------

COMPUTE = "https://www.googleapis.com/compute/v1/projects/proj-x"


def backend(name, *groups, iap=None, policy="", edge_policy=""):
    record = {"name": name, "backends": [{"group": f"{COMPUTE}/regions/{group}"} for group in groups]}
    if iap is not None:
        record["iap"] = {"enabled": iap}
    if policy:
        record["securityPolicy"] = f"{COMPUTE}/global/securityPolicies/{policy}"
    if edge_policy:
        record["edgeSecurityPolicy"] = f"{COMPUTE}/global/securityPolicies/{edge_policy}"
    return record


def serverless(region, name, **target):
    # the list answers with the other host of the same API
    link = f"https://compute.googleapis.com/compute/v1/projects/proj-x/regions/{region}/networkEndpointGroups/{name}"
    return {"selfLink": link} | target


def to(name):
    return f"{COMPUTE}/global/backendServices/{name}"


EDGE = {
    "name": "edge",
    "defaultService": to("web"),
    "hostRules": [
        {"hosts": ["api.example.com", "api2.example.com"], "pathMatcher": "api"},
        {"hosts": ["jobs.example.com"], "pathMatcher": "jobs"},
    ],
    "pathMatchers": [
        {
            "name": "api",
            "defaultService": to("api"),
            "pathRules": [{"paths": ["/internal/*"], "service": to("api-internal")}],
            "routeRules": [
                {"routeAction": {"weightedBackendServices": [{"backendService": to("vms")}]}},
                {"service": f"{COMPUTE}/global/backendBuckets/assets"},  # not a backend service
            ],
        },
        {"name": "jobs", "defaultService": to("jobs")},
    ],
}
BACKENDS = [
    backend("web", "us-east1/networkEndpointGroups/web-neg", iap=True, policy="waf"),
    backend("api", "us-east1/networkEndpointGroups/api-neg", iap=True, policy="waf"),
    backend("api-internal", "us-east1/networkEndpointGroups/api-neg", iap=False),
    backend("jobs", "europe-west1/networkEndpointGroups/jobs-neg", edge_policy="edge-waf"),
    backend("vms", "us-east1/instanceGroups/vms", policy="waf"),  # not a serverless group
    backend("unused", "us-east1/networkEndpointGroups/web-neg"),  # no URL map sends to it
]
GROUPS = [
    serverless("us-east1", "web-neg", appEngine={}),  # no service named: the default one
    serverless("us-east1", "api-neg", cloudRun={"service": "api"}),
    serverless("europe-west1", "jobs-neg", cloudRun={"urlMask": "<service>.example.com"}),
]


def test_a_route_is_a_backend_a_url_map_uses_with_its_policy_sign_in_hosts_and_service():
    assert group_regions(BACKENDS) == ["europe-west1", "us-east1"]
    api_hosts = ("api.example.com", "api2.example.com")
    assert routes_from([EDGE], BACKENDS, GROUPS) == [
        Route("edge", "api", "waf", "Identity-Aware Proxy", API_RUN, api_hosts),
        # the same service by a way that asks nothing and no policy judges
        Route("edge", "api-internal", "", "", API_RUN, api_hosts),
        # a group that picks the service from the URL: the route is known, its service is not
        Route("edge", "jobs", "edge-waf", "", None, ("jobs.example.com",)),
        Route("edge", "vms", "waf", "", None, api_hosts),
        Route("edge", "web", "waf", "Identity-Aware Proxy", WEB_GAE, ()),  # whatever no host rule matched
    ]
    elsewhere = routes_from([EDGE], BACKENDS[:1], GROUPS, scope="other")
    assert elsewhere == [
        Route(
            "edge",
            "web",
            "waf",
            "Identity-Aware Proxy",
            Surface(SurfaceRole.SERVICE, "app_engine", "default", "other"),
            scope="other",
        )
    ]


def test_routes_are_read_per_project_and_an_unreadable_one_says_why():
    asked = []

    def handler(request):
        path = request.url.path
        asked.append(path)
        if "/projects/other/" in path:
            return httpx.Response(403, json={"error": {"message": "Required 'compute.urlMaps.list'"}})
        if "/projects/empty/" in path:
            return httpx.Response(200, json={})
        if path.endswith("/aggregated/urlMaps"):
            return httpx.Response(200, json={"items": {"global": {"urlMaps": [EDGE]}, "regions/x": {}}})
        if path.endswith("/aggregated/backendServices"):
            return httpx.Response(200, json={"items": {"global": {"backendServices": BACKENDS}}})
        region = path.split("/regions/")[1].split("/")[0]
        return httpx.Response(
            200, json={"items": [group for group in GROUPS if f"/{region}/" in group["selfLink"]]}
        )

    surfaces = [
        API_RUN,
        Surface(SurfaceRole.GATEWAY, "load_balancer", "edge", "other"),
        Surface(SurfaceRole.SERVICE, "cloud_run", "quiet", "empty"),
    ]
    found = read_routes(admin(handler), "proj-x", surfaces)
    assert [(route.gateway, route.name) for route in found.routes] == [
        ("edge", "api"),
        ("edge", "api-internal"),
        ("edge", "jobs"),
        ("edge", "vms"),
        ("edge", "web"),
    ]
    assert list(found.unread) == ["other"] and "roles/compute.viewer" in found.unread["other"]
    # a project without load balancers costs one call, and each region is listed once
    assert [path for path in asked if "/projects/empty/" in path] == [
        "/compute/v1/projects/empty/aggregated/urlMaps"
    ]
    assert sorted(path.split("/regions/")[1] for path in asked if "/regions/" in path) == [
        "europe-west1/networkEndpointGroups",
        "us-east1/networkEndpointGroups",
    ]


# ----- how the Cloud Armor policies are set up ---------------------------------------

WAF = Surface(SurfaceRole.PROTECTION, "cloud_armor", "waf")


def armor_rule(priority, action="deny(403)", ranges=None, expression="", **extra):
    match = (
        {"expr": {"expression": expression}} if expression else {"config": {"srcIpRanges": ranges or ["*"]}}
    )
    return {"priority": priority, "action": action, "match": match, **extra}


THROTTLE = armor_rule(
    2147483646,
    "throttle",
    description="Default rate limiting rule",
    rateLimitOptions={
        "rateLimitThreshold": {"count": 500, "intervalSec": 60},
        "enforceOnKey": "IP",
        "exceedAction": "deny(403)",
    },
)
ALLOW_REST = armor_rule(2147483647, "allow", preview=False)
WAF_POLICY = {
    "name": "waf",
    "rules": [
        ALLOW_REST,  # the API does not promise an order
        armor_rule(2002, expression="evaluatePreconfiguredWaf('lfi-v33-stable')", preview=True),
        armor_rule(1000, ranges=["203.0.113.7/32", "198.51.100.0/24"], description="Known attackers"),
        armor_rule(1010, ranges=[f"203.0.113.{n}/32" for n in range(10)]),
        THROTTLE,
    ],
}


def test_a_policy_is_its_rules_in_the_order_they_are_tried():
    found = policy_from(WAF, WAF_POLICY)
    assert [(rule.name, rule.action, rule.preview, rule.guards) for rule in found.rules] == [
        ("1000", RuleAction.DENY, False, True),
        ("1010", RuleAction.DENY, False, True),
        ("2002", RuleAction.DENY, True, False),
        ("2147483646", RuleAction.LIMIT, False, True),
        ("2147483647", RuleAction.ALLOW, False, False),
    ]
    assert [(rule.match, rule.detail) for rule in found.rules] == [
        ("203.0.113.7/32, 198.51.100.0/24", "Known attackers"),
        ("10 address ranges", ""),
        ("evaluatePreconfiguredWaf('lfi-v33-stable')", ""),
        ("any address", "500 requests per 60 s per IP, then deny(403); Default rate limiting rule"),
        ("any address", "the default rule"),
    ]
    (asleep,) = found.cautions
    assert found.read and asleep == (
        "1 of its 4 rules that deny or limit are in preview: "
        "they log what they would stop and let it through."
    )


def test_a_policy_says_what_weakens_it():
    def cautions(*rules):
        return policy_from(WAF, {"name": "waf", "rules": list(rules)}).cautions

    assert cautions(ALLOW_REST) == (
        "None of its rules denies or limits anything: every request goes through.",
    )
    asleep, unlimited = cautions(armor_rule(1000, preview=True), ALLOW_REST)
    assert asleep.startswith("Every rule of it that denies or limits is in preview")
    assert unlimited == "No rule limits how often one address may ask."
    # a limit in preview limits nothing; one enforced does, and a list that denies the rest needs none
    assert cautions(armor_rule(1000), {**THROTTLE, "preview": True}, ALLOW_REST)[-1] == unlimited
    assert cautions(armor_rule(1000), THROTTLE, ALLOW_REST) == ()
    assert cautions(armor_rule(1000, "allow", ranges=["203.0.113.0/24"]), armor_rule(2147483647)) == ()
    # an action the shield has no word for is told as the policy writes it
    (redirect,) = policy_from(WAF, {"rules": [armor_rule(5, "redirect")]}).rules
    assert (redirect.action, redirect.detail, redirect.guards) == (RuleAction.OTHER, "redirect", False)


def test_policies_are_read_where_they_live_and_an_unreadable_project_says_why():
    asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        if "/projects/proj-z/" in request.url.path:
            return httpx.Response(
                403, json={"error": {"message": "Required 'compute.securityPolicies.list'"}}
            )
        regional = {**WAF_POLICY, "rules": [ALLOW_REST]}  # a regional policy of the same name
        return httpx.Response(
            200,
            json={
                "items": {
                    "global": {"securityPolicies": [WAF_POLICY]},
                    "regions/us-east1": {"securityPolicies": [regional]},
                    "regions/us-west1": {"warning": {"code": "NO_RESULTS_ON_PAGE"}},
                }
            },
        )

    far = Surface(SurfaceRole.PROTECTION, "cloud_armor", "far", "proj-z")
    gone = Surface(SurfaceRole.PROTECTION, "cloud_armor", "old")
    other = Surface(SurfaceRole.PROTECTION, "some_waf", "x")
    found = read_policies(admin(handler), "proj-x", [WAF, far, gone, other])
    assert [len(item.rules) for item in found] == [5, 0, 0, 0]  # the global policy keeps the name
    assert "No permission to read" in found[1].problem and "roles/compute.viewer" in found[1].problem
    assert found[2].problem == "No Cloud Armor policy by this name is in the project now."
    assert found[3].problem == "The shield reads no rules of 'some_waf'."
    assert asked == [
        "/compute/v1/projects/proj-x/aggregated/securityPolicies",
        "/compute/v1/projects/proj-z/aggregated/securityPolicies",
    ]


def test_the_provider_reads_policies_only_with_an_admin_client():
    reader, _, _ = provider({})
    assert reader.policies(SOURCE, [WAF]) == [Policy(WAF, problem="The admin APIs are not read.")]


# ----- who reads the buckets ---------------------------------------------------------------------


def data_access(
    bucket_name="raw",
    obj="runs/r1/a.txt",
    who="ana@example.com",
    method="storage.objects.get",
    code=None,
    key="",
    timestamp="2026-10-31T11:58:00Z",
    insert="e1",
):
    """A Data Access entry of Cloud Storage, trimmed to what the parser reads."""
    authentication = {"principalEmail": who} if who else {}
    if key:
        authentication["serviceAccountKeyName"] = (
            f"//iam.googleapis.com/projects/proj-x/serviceAccounts/{who}/keys/{key}"
        )
    payload = {
        "methodName": method,
        "authenticationInfo": authentication,
        "requestMetadata": {"callerIp": "203.0.113.9", "callerSuppliedUserAgent": "gcloud-python/2.19.0"},
        "resourceName": f"projects/_/buckets/{bucket_name}" + (f"/objects/{obj}" if obj else ""),
    }
    if code is not None:
        payload["status"] = {"code": code, "message": "PERMISSION_DENIED"}
    return {
        "insertId": insert,
        "timestamp": timestamp,
        "resource": {"type": "gcs_bucket", "labels": {"bucket_name": bucket_name, "project_id": "proj-x"}},
        "protoPayload": payload,
    }


def test_the_reads_filter_asks_for_object_reads_and_reads_past_the_known_ones():
    start, end = END - timedelta(hours=1), END
    everyone = reads_filter("proj-x", start, end)
    assert everyone.startswith(
        'logName="projects/proj-x/logs/cloudaudit.googleapis.com%2Fdata_access"'
        ' AND resource.type="gcs_bucket"'
        ' AND protoPayload.methodName=("storage.objects.get" OR "storage.objects.list")'
    )
    assert 'timestamp>="2026-10-31T11:00:00.000000Z" AND timestamp<"2026-10-31T12:00:00.000000Z"' in everyone
    assert reads_filter("proj-x", start, end, [""]) == everyone  # nobody signed in is never known
    strangers = reads_filter("proj-x", start, end, ["b@example.com", "a@example.com"])
    assert strangers.endswith(
        ' AND (NOT (protoPayload.authenticationInfo.principalEmail=("a@example.com" OR "b@example.com")'
        ' OR protoPayload.authenticationInfo.principalSubject=("a@example.com" OR "b@example.com"))'
        " OR (protoPayload.authenticationInfo.serviceAccountKeyName:*))"
    )
    with_keys = reads_filter("proj-x", start, end, ["a@example.com"], ["k1"])
    assert with_keys.endswith(
        " OR (protoPayload.authenticationInfo.serviceAccountKeyName:*"
        ' AND NOT protoPayload.authenticationInfo.serviceAccountKeyName:("/keys/k1")))'
    )


def test_reads_are_parsed_from_the_data_access_entries():
    entries = [
        data_access(),
        data_access(obj="", method="storage.objects.list", insert="e2"),
        data_access(who="job@proj-x.iam.gserviceaccount.com", key="abc123", insert="e3"),
        data_access(who="", code=7, insert="e4"),
        data_access(who="", insert="e5", obj="index.html"),
        {"protoPayload": {}},  # no time, no bucket: skipped
    ]
    federated = data_access(who="", insert="e6")
    federated["protoPayload"]["authenticationInfo"] = {
        "principalSubject": "principal://iam.googleapis.com/projects/1/locations/global/workloadIdentityPools/p/subject/x"
    }
    found = parse_reads([*entries, federated])
    assert [(read.reader, read.kind, read.answered, read.key, read.item) for read in found] == [
        ("ana@example.com", ReaderKind.PERSON, True, "", "runs/r1/a.txt"),
        ("ana@example.com", ReaderKind.PERSON, True, "", ""),
        ("job@proj-x.iam.gserviceaccount.com", ReaderKind.SERVICE, True, "abc123", "runs/r1/a.txt"),
        ("", ReaderKind.ANONYMOUS, False, "", "runs/r1/a.txt"),
        ("", ReaderKind.ANONYMOUS, True, "", "index.html"),
        (
            federated["protoPayload"]["authenticationInfo"]["principalSubject"],
            ReaderKind.FEDERATED,
            True,
            "",
            "runs/r1/a.txt",
        ),
    ]
    assert [read.home for read in found[:3]] == ["", "", "proj-x"]
    assert home("site@proj-y.appspot.gserviceaccount.com") == ""  # not the App Engine account's shape
    assert home("proj-y@appspot.gserviceaccount.com") == "proj-y"
    assert home("123456789-compute@developer.gserviceaccount.com") == ""  # a project number, not a name
    first = found[0]
    assert (first.store, first.address, first.agent, first.id, first.at) == (
        "raw",
        "203.0.113.9",
        "gcloud-python/2.19.0",
        "e1",
        ts("2026-10-31T11:58:00Z"),
    )


def test_whether_reads_are_logged_comes_from_the_projects_audit_configs():
    def configs(*items):
        return {"auditConfigs": list(items)}

    storage = {
        "service": "storage.googleapis.com",
        "auditLogConfigs": [
            {"logType": "ADMIN_READ"},
            {"logType": "DATA_READ", "exemptedMembers": ["user:ana@example.com"]},
        ],
    }
    on = read_log("proj-x", configs(storage), found=False)
    assert (on.logged, on.exempted) == (True, ("user:ana@example.com",))
    assert on.url == "https://console.cloud.google.com/iam-admin/audit?project=proj-x"
    every = {"service": "allServices", "auditLogConfigs": [{"logType": "DATA_READ"}]}
    assert read_log("proj-x", configs(every), found=False).logged is True
    writes_only = {"service": "storage.googleapis.com", "auditLogConfigs": [{"logType": "DATA_WRITE"}]}
    off = read_log("proj-x", configs(writes_only), found=False)
    assert off.logged is False and off.detail.startswith("Reads of Cloud Storage are not logged")
    # turned on above the project: the reads found say so
    assert read_log("proj-x", configs(), found=True).logged is True
    unknown = read_log("proj-x", None, found=False, problem="No permission to read the audit log settings")
    assert unknown.logged is None and "No permission" in unknown.detail


def test_the_provider_reads_the_newest_reads_and_the_strangers_apart():
    asked = []

    def read_entries(source, filter_, limit):
        asked.append(filter_)
        if "NOT (" in filter_:
            return [data_access(who="", insert="e9", obj="index.html")]
        return [data_access(insert=f"e{index}") for index in range(limit)]

    policies = []

    def handler(request):
        policies.append((request.method, request.url.path))
        return httpx.Response(
            200,
            json={
                "auditConfigs": [{"service": "allServices", "auditLogConfigs": [{"logType": "DATA_READ"}]}]
            },
        )

    shield = GcpShieldProvider(FakeMetrics({}), read_entries, admin=admin(handler))
    sample = shield.reads(SOURCE, END - timedelta(hours=1), END, 3, ["ana@example.com"], [])
    assert (len(sample.reads), sample.capped) == (3, True)
    assert [(read.reader, read.answered) for read in sample.strangers] == [("", True)]
    assert sample.strangers_capped is False and sample.log.logged is True
    assert policies == [("POST", "/v1/projects/proj-x:getIamPolicy")]
    assert len(asked) == 2
    # nobody known yet: the newest reads are the strangers', read once
    asked.clear()
    first = shield.reads(SOURCE, END - timedelta(hours=1), END, 3)
    assert len(asked) == 1 and first.strangers == first.reads and first.strangers_capped


def test_reads_that_cannot_be_read_are_a_problem_that_says_what_to_grant():
    def read_entries(source, filter_, limit):
        raise LogProviderError("No permission to read the logs of project 'proj-x'.")

    def handler(request):
        return httpx.Response(403, json={"error": {"message": "denied"}})

    shield = GcpShieldProvider(FakeMetrics({}), read_entries, admin=admin(handler))
    sample = shield.reads(SOURCE, END - timedelta(hours=1), END, 10)
    assert "roles/logging.privateLogViewer" in sample.problem
    assert sample.log.logged is None and "roles/iam.securityReviewer" in sample.log.detail
    without_admin = GcpShieldProvider(FakeMetrics({}), lambda *_: [])
    assert without_admin.reads(SOURCE, END - timedelta(hours=1), END, 10).log.logged is None


# ----- whether a source can be read ----------------------------------------------------


class RefusingMetrics(FakeMetrics):
    def time_series(self, *args, **kwargs):
        raise ShieldError("No permission to read the metrics of project 'proj-x'.")


def test_a_check_fails_without_the_metrics_and_notes_what_else_cannot_be_read():
    asked = []

    def handler(request):
        asked.append(request.url.host + request.url.path)
        if "run.googleapis.com" in request.url.host or request.url.path.startswith("/storage/"):
            return httpx.Response(403, json={"error": {"message": "denied"}})
        if "sqladmin" in request.url.host:  # nothing there: an API that is off hides nothing
            return httpx.Response(403, json={"error": {"message": "Cloud SQL Admin API has not been used"}})
        if "appengine" in request.url.host:
            return httpx.Response(404, json={"error": {"message": "no app"}})
        return httpx.Response(200, json={})

    def read_entries(source, filter_, limit):
        raise LogProviderError("No permission to read the logs of project 'proj-x'.")

    metrics = FakeMetrics({})
    found = GcpShieldProvider(metrics, read_entries, admin=admin(handler)).check(SOURCE)

    assert found.ok and found.message == ""
    assert found.notes == (
        "The Cloud Run services cannot be read: grant roles/run.viewer",
        "The Cloud Storage buckets cannot be read: grant roles/iam.securityReviewer",
        "Who reads the buckets cannot be read: grant roles/logging.privateLogViewer",
    )
    assert len(metrics.calls) == 1 and len(asked) == 6  # one small read each
    # everything readable, with or without the admin APIs: nothing to note
    assert GcpShieldProvider(FakeMetrics({}), lambda *_: []).check(SOURCE) == SourceCheck(ok=True)

    refused = GcpShieldProvider(RefusingMetrics({}), lambda *_: [], admin=admin(handler))
    asked.clear()
    assert refused.check(SOURCE) == SourceCheck(
        ok=False, message="No permission to read the metrics of project 'proj-x'."
    )
    assert asked == []  # nothing else is read once the metrics are refused


def test_a_check_refuses_what_is_not_a_project_id_before_any_read():
    metrics = FakeMetrics({})
    found = GcpShieldProvider(metrics, lambda *_: []).check(gcp_source("My Project"))
    assert not found.ok and "not a Google Cloud project ID" in found.message
    assert metrics.calls == []
