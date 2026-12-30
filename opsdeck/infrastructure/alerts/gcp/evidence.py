"""Which Cloud Logging entries tell about an incident, as a filter. Pure: no
I/O.

Three answers, the most exact first. A policy that matches the logs names its
entries itself, in its filter. A policy on a log-based metric of the project
(`logging.googleapis.com/user/…`) is about the entries that metric counts:
the metric's filter. Any other incident fired on something that keeps a log
of its own, and what that thing logged from a warning up is where its trouble
shows. The first two are narrowed to that thing as well, since an incident is
one thing's: a log-based metric reports under the resource of the entries it
counts.
"""

from opsdeck.domain.alerts import AlertPolicy, ConditionKind, Incident, LogsRelation
from opsdeck.domain.logs import Refinement, SeverityBand
from opsdeck.infrastructure.logs.gcp.expression import PROJECT_REFERENCE, grouped, refinement_clause

USER_METRIC = "logging.googleapis.com/user/"
# What a thing logged is read from a warning up: the rest is its routine.
WORTH_READING = (SeverityBand.ERROR, SeverityBand.WARNING)
# The label that says where a resource lives, which is where its logs are
# read: never part of the filter.
PLACE = "project_id"
# Resources the logs know by another type, and the labels both give them.
LOGGED_AS = {
    "https_lb_rule": ("http_load_balancer", ("url_map_name", "forwarding_rule_name", "target_proxy_name")),
}
# What keeps no log of its own: a check made from outside, and the types that
# stand for the whole project.
UNLOGGED = frozenset({"uptime_url", "global", "metric", "generic_node", "generic_task"})


def log_project(project: str, incident: Incident) -> str:
    """The project whose logs tell about the incident: the one its resource
    lives in, which a project hosting a metrics scope is not always. The
    label is always a project ID, so a source saved by its project number
    cannot be compared with it: its resources are taken to be its own, which
    they are unless it hosts a metrics scope."""
    named = incident.labels.get(PLACE, "")
    if project.isdigit() or not PROJECT_REFERENCE.match(named):
        return project
    return named


def counted_metric(incident: Incident) -> str:
    """The id of the log-based metric the incident measures, "" when it
    measures something else."""
    measure = incident.measure
    return measure.removeprefix(USER_METRIC) if measure.startswith(USER_METRIC) else ""


def resource_clause(incident: Incident) -> str:
    """The thing the incident fired on, as the logs name it: its type and
    every label that tells it apart; "" when it keeps no log of its own."""
    if not incident.resource or incident.resource in UNLOGGED:
        return ""
    kind, shared = LOGGED_AS.get(incident.resource, (incident.resource, None))
    labels = [
        (name, value)
        for name, value in sorted(incident.labels.items())
        if name != PLACE and value and (shared is None or name in shared)
    ]
    clauses = [refinement_clause(Refinement(("resource", "type"), kind))]
    clauses += [refinement_clause(Refinement(("resource", "labels", name), value)) for name, value in labels]
    return " AND ".join(clauses)


def _narrowed(rule: str, clause: str) -> str:
    return f"{grouped(rule)} AND {clause}" if clause else rule


def evidence_of(
    policy: AlertPolicy | None, incident: Incident, counted: str = ""
) -> tuple[str, LogsRelation, tuple[SeverityBand, ...]] | None:
    """The filter, what its entries have to do with the incident and the
    severity bands worth reading. `counted` is the filter of the log-based
    metric the incident measures, "" when it measures another thing or the
    metric could not be read. None when nothing tells which entries."""
    clause = resource_clause(incident)
    condition = policy.fired(incident) if policy else None
    if condition is not None and condition.kind is ConditionKind.LOG and condition.rule.strip():
        return _narrowed(condition.rule.strip(), clause), LogsRelation.MATCHED, ()
    if counted.strip():
        return _narrowed(counted.strip(), clause), LogsRelation.COUNTED, ()
    if clause:
        return clause, LogsRelation.LOGGED, WORTH_READING
    return None
