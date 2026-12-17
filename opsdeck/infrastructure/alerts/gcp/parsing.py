"""Cloud Monitoring's answers as the domain's incidents and policies, and a
policy's documentation filled for one incident. Pure: no I/O."""

import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

from opsdeck.domain.alerts import AlertPolicy, Combiner, Condition, ConditionKind, Incident, Severity
from opsdeck.domain.common import parse_timestamp

CONSOLE = "https://console.cloud.google.com/monitoring/alerting"

# The label that names the thing an incident fired on, per resource type. A
# type missing here still shows, with all its labels and no name.
NAMED_BY = {
    "pubsub_subscription": "subscription_id",
    "pubsub_topic": "topic_id",
    "cloud_run_revision": "service_name",
    "cloud_run_job": "job_name",
    "gae_app": "module_id",
    "cloud_function": "function_name",
    "cloudsql_database": "database_id",
    "cloud_tasks_queue": "queue_id",
    "gce_instance": "instance_id",
    "gcs_bucket": "bucket_name",
    "k8s_container": "container_name",
    "k8s_pod": "pod_name",
    "k8s_cluster": "cluster_name",
    "uptime_url": "host",
    "https_lb_rule": "url_map_name",
    "bigquery_dataset": "dataset_id",
    "redis_instance": "instance_id",
    "cloud_scheduler_job": "job_id",
}
_SEVERITIES = {"CRITICAL": Severity.CRITICAL, "ERROR": Severity.ERROR, "WARNING": Severity.WARNING}
# each kind of condition: what the API calls it, what it calls its rule and what it is
_RULES = (
    ("conditionThreshold", "filter", ConditionKind.THRESHOLD),
    ("conditionAbsent", "filter", ConditionKind.ABSENCE),
    ("conditionMatchedLog", "filter", ConditionKind.LOG),
    ("conditionMonitoringQueryLanguage", "query", ConditionKind.QUERY),
    ("conditionPrometheusQueryLanguage", "query", ConditionKind.QUERY),
    ("conditionSql", "query", ConditionKind.QUERY),
)
_COMPARISONS = {
    "COMPARISON_GT": ">",
    "COMPARISON_GE": "≥",
    "COMPARISON_LT": "<",
    "COMPARISON_LE": "≤",
    "COMPARISON_EQ": "=",
    "COMPARISON_NE": "≠",
}
_COMBINERS = {"AND": Combiner.ALL, "AND_WITH_MATCHING_RESOURCE": Combiner.ALL_ON_ONE}
# notification channel types by the name people know them by; others show as the API spells them
_CHANNELS = {
    "email": "Email",
    "google_chat": "Google Chat",
    "slack": "Slack",
    "pagerduty": "PagerDuty",
    "sms": "SMS",
    "pubsub": "Pub/Sub",
    "mobile": "Mobile app",
    "webhook_tokenauth": "Webhook",
    "webhook_basicauth": "Webhook",
}
_SECONDS = re.compile(r"^(\d+(?:\.\d+)?)s$")
_METRIC = re.compile(r'metric\.type\s*=\s*"([^"]+)"')
_PLACEHOLDER = re.compile(r"\$\{([A-Za-z0-9_.]+)\}")
_PROJECT = re.compile(r"^projects/([^/]+)/")


def _text(value) -> str:
    return value if isinstance(value, str) else ""


def _object(value) -> dict:
    return value if isinstance(value, dict) else {}


def _labels(value) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return {key: item for key, item in value.items() if isinstance(key, str) and isinstance(item, str)}


def _last(name: str) -> str:
    return name.rsplit("/", 1)[-1]


def instant(at: datetime) -> str:
    """A time as the API's filters spell it."""
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def severity_of(value) -> Severity:
    return _SEVERITIES.get(_text(value).upper(), Severity.NONE)


def incident_from(project: str, item: Mapping) -> Incident | None:
    """One entry of `projects.alerts`; None when it lacks what an incident
    cannot do without (its name, its policy or when it opened)."""
    name = _text(item.get("name"))
    policy = _object(item.get("policy"))
    opened_at = parse_timestamp(item.get("openTime"))
    if not name or opened_at is None or not _text(policy.get("name")):
        return None
    resource = _object(item.get("resource"))
    metric = _object(item.get("metric"))
    kind = _text(resource.get("type"))
    labels = _labels(resource.get("labels"))
    # the API says CLOSED before it tells when: such an incident is over all the same
    closed_at = parse_timestamp(item.get("closeTime"))
    if closed_at is None and _text(item.get("state")).upper() == "CLOSED":
        closed_at = opened_at
    return Incident(
        id=_last(name),
        policy_id=_text(policy.get("name")),
        policy=_text(policy.get("displayName")) or _last(_text(policy.get("name"))),
        opened_at=opened_at,
        closed_at=closed_at,
        severity=severity_of(policy.get("severity")),
        resource=kind,
        subject=labels.get(NAMED_BY.get(kind, ""), ""),
        labels=labels,
        measure=_text(metric.get("type")),
        url=f"{CONSOLE}/alerts/{quote(_last(name), safe='.')}?project={quote(project, safe=':.')}",
    )


def span(value) -> timedelta | None:
    """A duration as the API spells it ("300s"); None when absent or unreadable."""
    found = _SECONDS.match(_text(value))
    return timedelta(seconds=float(found.group(1))) if found else None


def _number(value) -> str:
    """A threshold without the noise of a float: 10, not 10.0."""
    number = float(value) if isinstance(value, int | float) and not isinstance(value, bool) else 0.0
    return str(int(number)) if number.is_integer() else f"{number:g}"


def _words(value, prefix: str) -> str:
    """ALIGN_COUNT_FALSE as "count false"; "" for the API's way of saying none."""
    name = _text(value).removeprefix(prefix)
    return "" if name in ("", "NONE") else name.replace("_", " ").lower()


def _summary(aggregation: Mapping) -> str:
    """How a window is summed up: each series first, then the series together."""
    each = _words(aggregation.get("perSeriesAligner"), "ALIGN_")
    together = _words(aggregation.get("crossSeriesReducer"), "REDUCE_")
    fields = aggregation.get("groupByFields")
    by = ", ".join(field for field in fields if isinstance(field, str)) if isinstance(fields, list) else ""
    if together:
        together = f"{together} across series" + (f" by {by}" if by else "")
    return ", then ".join(part for part in (each, together) if part)


def condition_from(item: Mapping) -> Condition:
    rule, kind, body = "", ConditionKind.OTHER, {}
    for key, field, what in _RULES:
        if isinstance(item.get(key), dict):
            body, kind = item[key], what
            rule = _text(body.get(field))
            break
    found = _METRIC.search(rule)
    test = ""
    if kind is ConditionKind.THRESHOLD:
        # the API leaves out a threshold of zero
        test = f"{_COMPARISONS.get(_text(body.get('comparison')), '?')} {_number(body.get('thresholdValue'))}"
    listed = body.get("aggregations")
    aggregation = _object(listed[0]) if isinstance(listed, list) and listed else {}
    return Condition(
        name=_text(item.get("displayName")),
        measure=found.group(1) if found else "",
        rule=rule,
        kind=kind,
        test=test,
        held=span(body.get("duration")),
        window=span(aggregation.get("alignmentPeriod")),
        summary=_summary(aggregation),
    )


def channel_name(item: Mapping) -> str:
    """A notification channel as "Slack: #ops"; " (off)" when it is disabled."""
    kind = _text(item.get("type"))
    name = _text(item.get("displayName")) or _last(_text(item.get("name")))
    off = " (off)" if item.get("enabled") is False else ""
    return f"{_CHANNELS.get(kind, kind)}: {name}{off}" if kind else f"{name}{off}"


def policy_from(
    project: str, item: Mapping, channel_names: Mapping[str, str] | None = None
) -> AlertPolicy | None:
    """One entry of `alertPolicies.list`; None without a name. `channel_names`
    names the project's notification channels by their resource name: a
    policy's channels show by name when every one of them is there."""
    name = _text(item.get("name"))
    if not name:
        return None
    documentation = _object(item.get("documentation"))
    listed = item.get("conditions")
    conditions = listed if isinstance(listed, list) else []
    channels = item.get("notificationChannels")
    asked = [entry for entry in channels if isinstance(entry, str)] if isinstance(channels, list) else []
    known = channel_names or {}
    strategy = _object(item.get("alertStrategy"))
    created = _object(item.get("creationRecord"))
    changed = _object(item.get("mutationRecord"))
    per_channel = strategy.get("notificationChannelStrategy")
    repeats = [
        found
        for entry in (per_channel if isinstance(per_channel, list) else [])
        if (found := span(_object(entry).get("renotifyInterval"))) is not None
    ]
    return AlertPolicy(
        id=name,
        name=_text(item.get("displayName")) or _last(name),
        enabled=item.get("enabled") is not False,  # absent means enabled
        severity=severity_of(item.get("severity")),
        conditions=tuple(condition_from(entry) for entry in conditions if isinstance(entry, dict)),
        guide=_text(documentation.get("content")).strip(),
        channels=len(channels) if isinstance(channels, list) else 0,
        url=f"{CONSOLE}/policies/{quote(_last(name), safe='')}?project={quote(project, safe=':.')}",
        combiner=_COMBINERS.get(_text(item.get("combiner")), Combiner.ANY),
        notifies=tuple(known[entry] for entry in asked) if all(entry in known for entry in asked) else (),
        auto_close=span(strategy.get("autoClose")),
        notify_limit=span(_object(strategy.get("notificationRateLimit")).get("period")),
        repeat=min(repeats) if repeats else None,
        created_by=_text(created.get("mutatedBy")),
        created_at=parse_timestamp(created.get("mutateTime")),
        changed_by=_text(changed.get("mutatedBy")),
        changed_at=parse_timestamp(changed.get("mutateTime")),
    )


def filled_guide(policy: AlertPolicy, incident: Incident) -> str:
    """The policy's documentation with the variables Cloud Monitoring fills
    in a notification, as far as an incident tells them; the others stay as
    written, since a wrong guess would mislead."""
    condition = policy.fired(incident)
    project = _PROJECT.match(policy.id)
    known = {
        "policy.display_name": policy.name,
        "policy.name": policy.id,
        "resource.type": incident.resource,
        "metric.type": incident.measure,
        "condition.display_name": condition.name if condition else "",
        "project": project.group(1) if project else "",
        "resource.project": incident.labels.get("project_id", ""),
    }

    def fill(match: re.Match) -> str:
        name = match.group(1)
        for prefix in ("resource.label.", "resource.labels."):
            if name.startswith(prefix):
                return incident.labels.get(name.removeprefix(prefix)) or match.group(0)
        return known.get(name) or match.group(0)

    return _PLACEHOLDER.sub(fill, policy.guide)
