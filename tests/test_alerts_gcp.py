"""The alerts of GCP sources without network: the Cloud Monitoring client over
httpx.MockTransport, the provider over it and the parsers over answers shaped
like real ones (trimmed, with made-up names)."""

from dataclasses import replace
from datetime import timedelta

import httpx
import pytest

from opsdeck.domain.alerts import AlertPolicy, Combiner, Condition, ConditionKind, Severity
from opsdeck.domain.errors import AlertsError
from opsdeck.infrastructure.alerts.gcp import AlertingClient, GcpAlertProvider
from opsdeck.infrastructure.alerts.gcp.parsing import (
    channel_name,
    condition_from,
    filled_guide,
    incident_from,
    policy_from,
    span,
)
from tests.fakes import gcp_source, incident_of, ts

SOURCE = gcp_source("proj-x", id_="s1")
SINCE = ts("2026-10-24T12:00:00Z")
POLICY = "projects/proj-x/alertPolicies/111"

OPEN_ALERT = {
    "name": "projects/proj-x/alerts/0.abc",
    "state": "OPEN",
    "openTime": "2026-10-31T09:00:00Z",
    "resource": {
        "type": "pubsub_subscription",
        "labels": {"subscription_id": "orders-push", "project_id": "proj-x"},
    },
    "metric": {"type": "pubsub.googleapis.com/subscription/oldest_unacked_message_age"},
    "policy": {"name": POLICY, "displayName": "Orders undelivered", "severity": "WARNING"},
}
CLOSED_ALERT = {
    "name": "projects/proj-x/alerts/0.def",
    "state": "CLOSED",
    "openTime": "2026-10-30T09:00:00Z",
    "closeTime": "2026-10-30T09:20:00Z",
    "resource": {"type": "gae_app", "labels": {"module_id": "web", "project_id": "proj-x"}},
    "policy": {"name": "projects/proj-x/alertPolicies/222", "displayName": "Signed up"},
}
POLICY_ITEM = {
    "name": POLICY,
    "displayName": "Orders undelivered",
    "enabled": True,
    "severity": "WARNING",
    "documentation": {
        "content": "Subscription `${resource.label.subscription_id}` of ${project}:"
        " ${condition.display_name}. See ${metric.label.unknown}.\n",
        "mimeType": "text/markdown",
    },
    "conditions": [
        {
            "displayName": "Older than 10 minutes",
            "conditionThreshold": {
                "filter": 'resource.type = "pubsub_subscription" AND'
                ' metric.type = "pubsub.googleapis.com/subscription/oldest_unacked_message_age"',
                "comparison": "COMPARISON_GT",
                "thresholdValue": 600,
                "duration": "300s",
                "aggregations": [
                    {
                        "alignmentPeriod": "60s",
                        "perSeriesAligner": "ALIGN_MAX",
                        "crossSeriesReducer": "REDUCE_MAX",
                        "groupByFields": ["resource.label.subscription_id"],
                    }
                ],
            },
        },
        {
            "displayName": "Sent to the dead letter",
            "conditionThreshold": {
                "filter": 'metric.type = "pubsub.googleapis.com/subscription/dead_letter_message_count"'
            },
        },
    ],
    "notificationChannels": ["projects/proj-x/notificationChannels/1"],
    "creationRecord": {"mutateTime": "2026-03-10T12:00:00.123456789Z", "mutatedBy": "ana@example.com"},
    "mutationRecord": {"mutateTime": "2026-09-01T08:30:00Z", "mutatedBy": "bo@example.com"},
    "alertStrategy": {
        "autoClose": "1800s",
        "notificationChannelStrategy": [
            {
                "notificationChannelNames": ["projects/proj-x/notificationChannels/1"],
                "renotifyInterval": "86400s",
            }
        ],
    },
}
CHANNELS = [
    {"name": "projects/proj-x/notificationChannels/1", "type": "google_chat", "displayName": "ops room"},
    {
        "name": "projects/proj-x/notificationChannels/2",
        "type": "slack",
        "displayName": "#old",
        "enabled": False,
    },
]


def client(handler):
    return AlertingClient(
        load_credentials=lambda: "creds",
        headers_for=lambda credentials: {"authorization": f"Bearer {credentials}"},
        transport=httpx.MockTransport(handler),
    )


# ----- parsing ---------------------------------------------------------------------


def test_an_incident_takes_its_name_from_the_resource_and_links_to_the_console():
    incident = incident_from("proj-x", OPEN_ALERT)
    expected = incident_of(
        "0.abc",
        "2026-10-31T09:00:00Z",
        policy="Orders undelivered",
        severity=Severity.WARNING,
        resource="pubsub_subscription",
        subject="orders-push",
        labels={"subscription_id": "orders-push", "project_id": "proj-x"},
        measure="pubsub.googleapis.com/subscription/oldest_unacked_message_age",
        url="https://console.cloud.google.com/monitoring/alerting/alerts/0.abc?project=proj-x",
    )
    assert incident == replace(expected, policy_id=POLICY)
    assert incident.open


def test_a_log_match_incident_has_no_measure_and_an_unknown_resource_no_subject():
    closed = incident_from("proj-x", CLOSED_ALERT)
    assert (closed.closed_at, closed.measure, closed.subject) == (ts("2026-10-30T09:20:00Z"), "", "web")
    assert closed.severity is Severity.NONE and not closed.open
    odd = incident_from("proj-x", CLOSED_ALERT | {"resource": {"type": "brand_new", "labels": {"zone": "z"}}})
    assert (odd.resource, odd.subject, odd.labels) == ("brand_new", "", {"zone": "z"})
    assert incident_from("proj-x", CLOSED_ALERT | {"resource": None}).resource == ""


def test_an_incident_said_closed_without_a_time_is_over_all_the_same():
    item = {key: value for key, value in CLOSED_ALERT.items() if key != "closeTime"}
    assert incident_from("proj-x", item).closed_at == ts("2026-10-30T09:00:00Z")


@pytest.mark.parametrize("missing", ["name", "openTime", "policy"])
def test_an_entry_missing_what_an_incident_needs_is_left_out(missing):
    assert (
        incident_from("proj-x", {key: value for key, value in OPEN_ALERT.items() if key != missing}) is None
    )


def test_a_policy_keeps_its_conditions_its_guide_and_how_many_it_notifies():
    policy = policy_from("proj-x", POLICY_ITEM)
    assert (policy.id, policy.name, policy.enabled, policy.severity) == (
        POLICY,
        "Orders undelivered",
        True,
        Severity.WARNING,
    )
    assert [(item.name, item.measure) for item in policy.conditions] == [
        ("Older than 10 minutes", "pubsub.googleapis.com/subscription/oldest_unacked_message_age"),
        ("Sent to the dead letter", "pubsub.googleapis.com/subscription/dead_letter_message_count"),
    ]
    assert policy.conditions[0].rule.startswith('resource.type = "pubsub_subscription"')
    assert policy.channels == 1 and policy.guide.startswith("Subscription `${resource.label")
    assert policy.url == "https://console.cloud.google.com/monitoring/alerting/policies/111?project=proj-x"


def test_a_bare_policy_is_enabled_silent_and_without_guide_and_other_conditions_keep_their_rule():
    bare = policy_from("proj-x", {"name": "projects/proj-x/alertPolicies/9"})
    assert (bare.name, bare.enabled, bare.channels, bare.guide, bare.conditions) == ("9", True, 0, "", ())
    assert policy_from("proj-x", {"displayName": "nameless"}) is None
    logs = policy_from(
        "proj-x",
        {
            "name": "projects/proj-x/alertPolicies/9",
            "enabled": False,
            "documentation": {"subject": "only a subject"},
            "conditions": [
                {"displayName": "match", "conditionMatchedLog": {"filter": 'textPayload:"signed up"'}},
                {"displayName": "query", "conditionPrometheusQueryLanguage": {"query": "up == 0"}},
            ],
        },
    )
    assert not logs.enabled and logs.guide == ""
    assert logs.conditions == (
        Condition("match", "", 'textPayload:"signed up"', ConditionKind.LOG),
        Condition("query", "", "up == 0", ConditionKind.QUERY),
    )
    assert (bare.combiner, bare.notifies, bare.auto_close, bare.notify_limit, bare.repeat) == (
        Combiner.ANY,
        (),
        None,
        None,
        None,
    )


def test_a_threshold_condition_says_what_it_compares_for_how_long_and_over_which_window():
    older, dead = policy_from("proj-x", POLICY_ITEM).conditions
    assert (older.kind, older.test, older.held, older.window) == (
        ConditionKind.THRESHOLD,
        "> 600",
        timedelta(minutes=5),
        timedelta(minutes=1),
    )
    assert older.summary == "max, then max across series by resource.label.subscription_id"
    # the API leaves out a threshold of zero, and what it does not set stays unknown
    assert (dead.test, dead.held, dead.window, dead.summary) == ("? 0", None, None, "")
    below = condition_from(
        {
            "displayName": "low",
            "conditionThreshold": {
                "filter": 'metric.type = "m"',
                "comparison": "COMPARISON_LT",
                "thresholdValue": 0.5,
                "duration": "0s",
                "aggregations": [{"alignmentPeriod": "300s", "perSeriesAligner": "ALIGN_RATE"}],
            },
        }
    )
    assert (below.test, below.held, below.window, below.summary) == (
        "< 0.5",
        timedelta(0),
        timedelta(minutes=5),
        "rate",
    )


def test_the_other_kinds_of_condition_keep_what_they_have():
    absent = condition_from(
        {"displayName": "silent", "conditionAbsent": {"filter": 'metric.type = "m"', "duration": "600s"}}
    )
    assert (absent.kind, absent.test, absent.held, absent.measure) == (
        ConditionKind.ABSENCE,
        "",
        timedelta(minutes=10),
        "m",
    )
    query = condition_from(
        {"displayName": "q", "conditionPrometheusQueryLanguage": {"query": "up == 0", "duration": "120s"}}
    )
    assert (query.kind, query.rule, query.held, query.test) == (
        ConditionKind.QUERY,
        "up == 0",
        timedelta(minutes=2),
        "",
    )
    assert condition_from({"displayName": "new kind", "conditionOfTomorrow": {}}) == Condition("new kind")


def test_a_policy_says_how_it_combines_notifies_repeats_and_closes():
    names = {item["name"]: channel_name(item) for item in CHANNELS}
    policy = policy_from("proj-x", POLICY_ITEM, names)
    assert (policy.combiner, policy.channels, policy.notifies) == (
        Combiner.ANY,
        1,
        ("Google Chat: ops room",),
    )
    assert (policy.auto_close, policy.repeat, policy.notify_limit) == (
        timedelta(minutes=30),
        timedelta(days=1),
        None,
    )
    logs = policy_from(
        "proj-x",
        POLICY_ITEM
        | {
            "combiner": "AND_WITH_MATCHING_RESOURCE",
            "notificationChannels": [
                "projects/proj-x/notificationChannels/1",
                "projects/proj-x/notificationChannels/9",
            ],
            "alertStrategy": {"notificationRateLimit": {"period": "3600s"}, "autoClose": "604800s"},
        },
        names,
    )
    assert (logs.combiner, logs.notify_limit, logs.auto_close, logs.repeat) == (
        Combiner.ALL_ON_ONE,
        timedelta(hours=1),
        timedelta(days=7),
        None,
    )
    # one channel is not among the ones read: the count stands, without half a list
    assert (logs.channels, logs.notifies) == (2, ())
    assert policy_from("proj-x", POLICY_ITEM | {"combiner": "AND"}).combiner is Combiner.ALL


def test_a_policy_says_who_wrote_it_and_who_changed_it_last():
    policy = policy_from("proj-x", POLICY_ITEM)
    assert (policy.created_by, policy.changed_by) == ("ana@example.com", "bo@example.com")
    assert policy.created_at == ts("2026-03-10T12:00:00.123456Z")
    assert policy.changed_at == ts("2026-09-01T08:30:00Z")
    # an old policy may carry neither record
    bare = policy_from("proj-x", {"name": "projects/proj-x/alertPolicies/9", "creationRecord": "?"})
    assert (bare.created_by, bare.created_at, bare.changed_by, bare.changed_at) == ("", None, "", None)


def test_a_channel_is_named_by_its_kind_and_says_when_it_is_off():
    assert [channel_name(item) for item in CHANNELS] == ["Google Chat: ops room", "Slack: #old (off)"]
    assert channel_name({"name": "projects/p/notificationChannels/7", "type": "campfire"}) == "campfire: 7"
    assert (span("300s"), span("0.5s"), span("soon"), span(None)) == (
        timedelta(minutes=5),
        timedelta(seconds=0.5),
        None,
        None,
    )


def test_the_guide_is_filled_with_what_the_incident_tells_and_the_rest_stays_as_written():
    policy, incident = policy_from("proj-x", POLICY_ITEM), incident_from("proj-x", OPEN_ALERT)
    assert filled_guide(policy, incident) == (
        "Subscription `orders-push` of proj-x: Older than 10 minutes. See ${metric.label.unknown}."
    )
    # which condition fired cannot be told: its name stays a placeholder
    twin = AlertPolicy(
        POLICY, "p", conditions=(Condition("a", "m"), Condition("b", "m")), guide="${condition.display_name}"
    )
    assert filled_guide(twin, incident) == "${condition.display_name}"
    plain = AlertPolicy(
        POLICY, "p", guide="${policy.display_name} on ${resource.type} (${resource.labels.project_id})"
    )
    assert filled_guide(plain, incident) == "p on pubsub_subscription (proj-x)"


# ----- the client -------------------------------------------------------------------


def test_alerts_are_read_page_by_page_up_to_the_limit_and_say_when_there_were_more():
    asked = []

    def handler(request):
        asked.append(dict(request.url.params))
        assert request.headers["authorization"] == "Bearer creds"
        assert request.url.path == "/v3/projects/proj-x/alerts"
        if "pageToken" not in request.url.params:
            return httpx.Response(200, json={"alerts": [OPEN_ALERT, CLOSED_ALERT], "nextPageToken": "t2"})
        return httpx.Response(200, json={"alerts": [CLOSED_ALERT, CLOSED_ALERT]})

    found, more = client(handler).alerts("proj-x", 'state="OPEN"', 3)
    assert (len(found), more) == (3, True)
    assert asked[0] == {"filter": 'state="OPEN"', "orderBy": "open_time desc", "pageSize": "4"}
    assert asked[1]["pageToken"] == "t2" and asked[1]["pageSize"] == "2"
    found, more = client(handler).alerts("proj-x", 'state="OPEN"', 10)
    assert (len(found), more) == (4, False)


def test_an_empty_answer_is_no_incident():
    assert client(lambda request: httpx.Response(200, json={})).alerts("proj-x", "x", 5) == ([], False)


@pytest.mark.parametrize(
    ("status", "message", "said"),
    [
        (401, "Request had invalid authentication credentials.", "Google rejected the credentials"),
        (
            403,
            "Cloud Monitoring API has not been used in project 1 before",
            "gcloud services enable monitoring",
        ),
        (403, "Permission monitoring.alerts.list denied", "roles/monitoring.viewer"),
        (404, "not found", "'proj-x' was not found"),
        (429, "Quota exceeded", "limiting the reads"),
        (500, "backend error", "failed (500): backend error"),
    ],
)
def test_a_failure_says_what_to_do(status, message, said):
    def handler(request):
        return httpx.Response(status, json={"error": {"message": message}})

    with pytest.raises(AlertsError, match=said.replace("(", r"\(").replace(")", r"\)")):
        client(handler).policies("proj-x")


def test_a_network_failure_is_an_alerts_error():
    def handler(request):
        raise httpx.ConnectError("no route")

    with pytest.raises(AlertsError, match="did not answer"):
        client(handler).alerts("proj-x", "x", 1)


# ----- the provider ------------------------------------------------------------------


def provider(alerts=(), policies=(), filters=None, channels=()):
    def handler(request):
        if request.url.path.endswith("/alertPolicies"):
            return httpx.Response(200, json={"alertPolicies": list(policies)})
        if request.url.path.endswith("/notificationChannels"):
            if channels is None:
                return httpx.Response(403, json={"error": {"message": "Permission denied"}})
            return httpx.Response(200, json={"notificationChannels": list(channels)})
        condition = request.url.params["filter"]
        if filters is not None:
            filters.append(condition)
        wanted = "OPEN" if condition == 'state="OPEN"' else "CLOSED"
        return httpx.Response(200, json={"alerts": [item for item in alerts if item["state"] == wanted]})

    return GcpAlertProvider(client(handler))


def test_incidents_are_what_is_open_plus_what_closed_since_each_once_and_the_newest_first():
    filters = []
    earlier = OPEN_ALERT | {"name": "projects/proj-x/alerts/0.old", "openTime": "2026-06-01T00:00:00Z"}
    found = provider([earlier, CLOSED_ALERT, OPEN_ALERT], filters=filters).incidents(SOURCE, SINCE, 100)
    assert [item.id for item in found.incidents] == ["0.abc", "0.def", "0.old"]
    assert not found.capped
    assert sorted(filters) == ['close_time>="2026-10-24T12:00:00Z"', 'state="OPEN"']


def test_a_full_reading_is_capped():
    many = [CLOSED_ALERT | {"name": f"projects/proj-x/alerts/0.{index}"} for index in range(5)]
    found = provider(many).incidents(SOURCE, SINCE, 3)
    assert len(found.incidents) == 3 and found.capped


def test_policies_come_sorted_by_name():
    other = POLICY_ITEM | {"name": "projects/proj-x/alertPolicies/5", "displayName": "a first"}
    assert [item.name for item in provider(policies=[POLICY_ITEM, other]).policies(SOURCE)] == [
        "a first",
        "Orders undelivered",
    ]


def test_policies_name_who_they_notify_and_do_without_the_names_when_channels_cannot_be_read():
    named = provider(policies=[POLICY_ITEM], channels=CHANNELS).policies(SOURCE)
    assert [(item.channels, item.notifies) for item in named] == [(1, ("Google Chat: ops room",))]
    unnamed = provider(policies=[POLICY_ITEM], channels=None).policies(SOURCE)
    assert [(item.channels, item.notifies) for item in unnamed] == [(1, ())]


def test_the_check_reads_both_and_says_when_there_is_no_policy_or_no_access():
    assert provider(policies=[POLICY_ITEM]).check(SOURCE).ok
    empty = provider().check(SOURCE)
    assert empty.ok and "no alert policy" in empty.message
    wrong = provider().check(gcp_source("My Project", id_="s9"))
    assert not wrong.ok and "not a Google Cloud project ID" in wrong.message

    def refuse(request):
        return httpx.Response(403, json={"error": {"message": "Permission denied"}})

    denied = GcpAlertProvider(client(refuse)).check(SOURCE)
    assert not denied.ok and "roles/monitoring.viewer" in denied.message


def test_the_guide_goes_through_the_parser():
    policy = policy_from("proj-x", POLICY_ITEM)
    incident = incident_from("proj-x", OPEN_ALERT)
    assert provider().guide(policy, incident).startswith("Subscription `orders-push` of proj-x")
