"""Changes to a project's access and defenses, read from its Admin Activity
audit log: always on, free and readable with roles/logging.viewer. Pure
functions.

The filter asks only for the methods below, since the log is mostly routine
(`actAs`, instance groups resizing). Audit entries carry whole requests; only
the few fields a SecurityChange needs are read, and nothing else of an entry
leaves this module.
"""

from collections.abc import Sequence
from datetime import datetime

from opsdeck.domain.common import parse_timestamp
from opsdeck.domain.logs import TimeRange
from opsdeck.domain.shield import ChangeKind, Level, SecurityChange
from opsdeck.infrastructure.logs.gcp.expression import range_clause, string_literal

MAX_PER_ENTRY = 8  # binding changes of one policy update worth listing
MAX_TEXT = 160

# substrings of protoPayload.methodName (the `:` operator ignores case)
_METHODS = (
    "SetIamPolicy",
    "ServiceAccountKey",
    "CreateServiceAccount",
    "CreateRole",
    "UpdateRole",
    "securityPolicies",
    "setSecurityPolicy",
    "compute.firewalls",
    "IngressRule",
    "cloudsql.instances.create",
    "cloudsql.instances.update",
    "cloudsql.instances.patch",
    "cloudsql.instances.delete",
    "cloudsql.users",
    "cloudsql.sslCerts",
)
_EVERYONE = ("allUsers", "allAuthenticatedUsers")
_ANY_ADDRESS = ("0.0.0.0/0", "::/0")

# resource.type -> what to call it and the label holding its name
_TARGETS = {
    "project": ("project", "project_id"),
    "service_account": ("service account", "email_id"),
    "network_security_policy": ("Cloud Armor policy", "policy_name"),
    "cloud_run_revision": ("Cloud Run service", "service_name"),
    "cloud_run_job": ("Cloud Run job", "job_name"),
    "gae_app": ("App Engine", "module_id"),
    "cloudsql_database": ("Cloud SQL instance", "database_id"),
    "gce_firewall_rule": ("firewall rule", "firewall_rule_id"),
    "gce_backend_service": ("backend service", "backend_service_name"),
    "gcs_bucket": ("bucket", "bucket_name"),
    "pubsub_topic": ("Pub/Sub topic", "topic_id"),
    "pubsub_subscription": ("Pub/Sub subscription", "subscription_id"),
    "iam_role": ("role", "role_name"),
}


# What fills a busy project's audit log without ever being a change to access
# or defenses: instances and their groups coming and going, and every use of a
# service account. Method names are not indexed, so the filter first rules
# these out by resource type; without that, a week of a busy project takes
# close to a minute to scan.
_ROUTINE_RESOURCES = (
    "gce_instance",
    "gce_instance_template",
    "gce_instance_group",
    "gce_instance_group_manager",
    "gce_disk",
    "gce_subnetwork",
    "k8s_cluster",
    "gke_cluster",
    "gke_nodepool",
)
_ROUTINE_METHOD = "iam.serviceAccounts.actAs"


def _any_of(values: Sequence[str]) -> str:
    return "(" + " OR ".join(string_literal(value) for value in values) + ")"


def changes_filter(project: str, start: datetime, end: datetime) -> str:
    log_name = f"projects/{project}/logs/cloudaudit.googleapis.com%2Factivity"
    return (
        f"logName={string_literal(log_name)} AND {range_clause(TimeRange(start, end))}"
        f" AND NOT resource.type={_any_of(_ROUTINE_RESOURCES)}"
        f" AND NOT protoPayload.methodName={string_literal(_ROUTINE_METHOD)}"
        f" AND protoPayload.methodName:{_any_of(_METHODS)}"
    )


# ----- parsing -------------------------------------------------------------------


def _get(record, *path, default=None):
    for key in path:
        if not isinstance(record, dict):
            return default
        record = record.get(key)
    return default if record is None else record


def _text(value) -> str:
    return value.strip()[:MAX_TEXT] if isinstance(value, str) else ""


def _target(item: dict) -> str:
    resource_type = _text(_get(item, "resource", "type"))
    known = _TARGETS.get(resource_type)
    if known:
        what, label = known
        name = _text(_get(item, "resource", "labels", label)).rpartition(":")[2]
        if name:
            return f"{what} {name}"
    name = _text(_get(item, "protoPayload", "resourceName")).rstrip("/").rpartition("/")[2]
    what = resource_type.replace("_", " ") if resource_type else "resource"
    return f"{what} {name}".strip()


def _failed(item: dict) -> bool:
    code = _get(item, "protoPayload", "status", "code")
    return item.get("severity") in ("ERROR", "CRITICAL", "ALERT", "EMERGENCY") or bool(code)


def _privileged(role: str) -> bool:
    lowered = role.lower()
    return lowered in ("roles/owner", "roles/editor") or "admin" in lowered


type _Finding = tuple[ChangeKind, Level, str]


def _policy(item: dict) -> list[_Finding]:
    """A SetIamPolicy: its binding changes when the service reports them,
    else whether the policy it set opens the resource to everyone."""
    deltas = _get(item, "protoPayload", "serviceData", "policyDelta", "bindingDeltas")
    if isinstance(deltas, list) and deltas:
        found: list[_Finding] = []
        listed = [delta for delta in deltas if isinstance(delta, dict)]
        for delta in listed[:MAX_PER_ENTRY]:
            role, member = _text(delta.get("role")), _text(delta.get("member"))
            if delta.get("action") == "ADD":
                if member in _EVERYONE:
                    found.append(
                        (ChangeKind.PUBLIC, Level.ALERT, f"Granted {role} to {member}: open to everyone")
                    )
                else:
                    level = Level.WATCH if _privileged(role) else Level.INFO
                    found.append((ChangeKind.ACCESS, level, f"Granted {role} to {member}"))
            else:
                found.append((ChangeKind.ACCESS, Level.INFO, f"Revoked {role} from {member}"))
        if len(listed) > MAX_PER_ENTRY:
            more = len(listed) - MAX_PER_ENTRY
            found.append((ChangeKind.ACCESS, Level.INFO, f"…and {more} more binding changes"))
        return found
    bindings = _get(item, "protoPayload", "request", "policy", "bindings", default=[])
    bindings = (
        [binding for binding in bindings if isinstance(binding, dict)] if isinstance(bindings, list) else []
    )
    open_roles = [
        _text(binding.get("role"))
        for binding in bindings
        if isinstance(binding.get("members"), list)
        and any(member in _EVERYONE for member in binding["members"])
    ]
    if open_roles:
        roles = ", ".join(dict.fromkeys(open_roles))
        return [(ChangeKind.PUBLIC, Level.WATCH, f"Access policy set, open to everyone ({roles})")]
    count = f"{len(bindings)} binding{'' if len(bindings) == 1 else 's'}"
    return [(ChangeKind.ACCESS, Level.INFO, f"Access policy set ({count})")]


def _database(item: dict, verb: str) -> _Finding:
    if verb == "create":
        return (ChangeKind.DATABASE, Level.INFO, "Database instance created")
    if verb == "delete":
        return (ChangeKind.DATABASE, Level.WATCH, "Database instance deleted")
    networks = _get(
        item, "protoPayload", "request", "body", "settings", "ipConfiguration", "authorizedNetworks"
    )
    values = [_get(network, "value") for network in networks] if isinstance(networks, list) else []
    if any(value in _ANY_ADDRESS for value in values):
        return (ChangeKind.PUBLIC, Level.ALERT, "Database opened to every address (0.0.0.0/0)")
    if values:
        return (
            ChangeKind.DATABASE,
            Level.WATCH,
            f"Database settings changed ({len(values)} authorized networks)",
        )
    return (ChangeKind.DATABASE, Level.WATCH, "Database settings changed")


_POLICY_VERBS = {
    "addrule": (Level.INFO, "Protection rule added"),
    "patchrule": (Level.INFO, "Protection rule changed"),
    "removerule": (Level.WATCH, "Protection rule removed"),
    "insert": (Level.INFO, "Protection policy created"),
    "delete": (Level.WATCH, "Protection policy deleted"),
    "patch": (Level.INFO, "Protection policy changed"),
    "update": (Level.INFO, "Protection policy changed"),
}
_FIREWALL_VERBS = {
    "insert": (Level.WATCH, "Firewall rule created"),
    "patch": (Level.WATCH, "Firewall rule changed"),
    "update": (Level.WATCH, "Firewall rule changed"),
    "delete": (Level.INFO, "Firewall rule deleted"),
}
_USER_VERBS = {
    "create": (Level.WATCH, "Database user created"),
    "update": (Level.WATCH, "Database user changed (password or host)"),
    "delete": (Level.INFO, "Database user deleted"),
}


def _classify(item: dict) -> list[_Finding]:
    method = _text(_get(item, "protoPayload", "methodName"))
    lowered = method.lower()
    verb = lowered.rpartition(".")[2]
    if "setiampolicy" in lowered:
        return _policy(item)
    if "serviceaccountkey" in lowered:
        if verb.startswith("delete"):
            return [(ChangeKind.CREDENTIAL, Level.INFO, "Service account key deleted")]
        done = "uploaded" if verb.startswith("upload") else "created"
        return [(ChangeKind.CREDENTIAL, Level.WATCH, f"Service account key {done}")]
    if "createserviceaccount" in lowered:
        return [(ChangeKind.IDENTITY, Level.INFO, "Service account created")]
    if verb in ("createrole", "updaterole"):
        return [
            (
                ChangeKind.IDENTITY,
                Level.INFO,
                f"Custom role {'created' if verb == 'createrole' else 'changed'}",
            )
        ]
    if "setsecuritypolicy" in lowered:
        return [(ChangeKind.DEFENSE, Level.WATCH, "Protection policy attached to or detached from a backend")]
    if "securitypolicies" in lowered:
        level, text = _POLICY_VERBS.get(verb, (Level.INFO, f"Protection policy: {verb}"))
        return [(ChangeKind.DEFENSE, level, text)]
    if "compute.firewalls" in lowered:
        level, text = _FIREWALL_VERBS.get(verb, (Level.WATCH, f"Firewall rule: {verb}"))
        return [(ChangeKind.DEFENSE, level, text)]
    if "ingressrule" in lowered:
        return [(ChangeKind.DEFENSE, Level.WATCH, "App Engine firewall rule changed")]
    if "cloudsql.instances." in lowered:
        return [_database(item, verb)]
    if "cloudsql.users." in lowered:
        level, text = _USER_VERBS.get(verb, (Level.WATCH, f"Database user: {verb}"))
        return [(ChangeKind.CREDENTIAL, level, text)]
    if "cloudsql.sslcerts." in lowered:
        return [(ChangeKind.CREDENTIAL, Level.INFO, "Database client certificate changed")]
    return []


def parse_changes(items: Sequence[dict], start: datetime, end: datetime) -> list[SecurityChange]:
    """The changes made in [start, end), newest first. A long-running
    operation writes a first and a last entry: it counts once, at its end."""
    operations: dict[str, dict[str, dict]] = {}
    for index, item in enumerate(items):
        if not isinstance(item, dict) or parse_timestamp(item.get("timestamp")) is None:
            continue
        operation = _get(item, "operation", default={})
        key = _text(operation.get("id")) if isinstance(operation, dict) else ""
        ends = operations.setdefault(key or f"entry-{index}", {})
        last = isinstance(operation, dict) and (operation.get("last") or not operation.get("first"))
        ends["last" if last or not key else "first"] = item
    changes: list[SecurityChange] = []
    for ends in operations.values():
        first, done = ends.get("first"), ends.get("last") or ends.get("first")
        if done is None:
            continue
        at = parse_timestamp(done.get("timestamp"))
        if at is None or not start <= at < end:
            continue
        actor = _text(_get(done, "protoPayload", "authenticationInfo", "principalEmail")) or _text(
            _get(first or {}, "protoPayload", "authenticationInfo", "principalEmail")
        )
        failed = _failed(done)
        # the first entry holds the request, when the last one does not
        described = done if _get(done, "protoPayload", "request", "policy") else first or done
        findings = _classify(described)
        for kind, level, summary in findings:
            # an exposure that was tried and refused is worth a look, not an alarm
            shown = Level.WATCH if failed and level is Level.ALERT else level
            changes.append(SecurityChange(at, kind, shown, summary, _target(done), actor, failed))
    return sorted(changes, key=lambda change: change.at, reverse=True)
