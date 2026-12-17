"""Cloud Monitoring's answers as the domain's incidents and policies, and a
policy's documentation filled for one incident. Pure: no I/O."""

import re
from collections.abc import Mapping
from datetime import UTC, datetime
from urllib.parse import quote

from opsdeck.domain.alerts import AlertPolicy, Condition, Incident, Severity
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
# what each kind of condition calls its rule
_RULES = (
    ("conditionThreshold", "filter"),
    ("conditionAbsent", "filter"),
    ("conditionMatchedLog", "filter"),
    ("conditionMonitoringQueryLanguage", "query"),
    ("conditionPrometheusQueryLanguage", "query"),
    ("conditionSql", "query"),
)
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


def condition_from(item: Mapping) -> Condition:
    rule = ""
    for kind, field in _RULES:
        body = item.get(kind)
        if isinstance(body, dict):
            rule = _text(body.get(field))
            break
    found = _METRIC.search(rule)
    return Condition(name=_text(item.get("displayName")), measure=found.group(1) if found else "", rule=rule)


def policy_from(project: str, item: Mapping) -> AlertPolicy | None:
    """One entry of `alertPolicies.list`; None without a name."""
    name = _text(item.get("name"))
    if not name:
        return None
    documentation = _object(item.get("documentation"))
    listed = item.get("conditions")
    conditions = listed if isinstance(listed, list) else []
    channels = item.get("notificationChannels")
    return AlertPolicy(
        id=name,
        name=_text(item.get("displayName")) or _last(name),
        enabled=item.get("enabled") is not False,  # absent means enabled
        severity=severity_of(item.get("severity")),
        conditions=tuple(condition_from(entry) for entry in conditions if isinstance(entry, dict)),
        guide=_text(documentation.get("content")).strip(),
        channels=len(channels) if isinstance(channels, list) else 0,
        url=f"{CONSOLE}/policies/{quote(_last(name), safe='')}?project={quote(project, safe=':.')}",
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
