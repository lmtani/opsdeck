"""What the shield knows how to find in a Google Cloud project: one probe per
Cloud Monitoring metric. A probe says which surfaces the metric describes
(the resource label that names them) and how its points become the domain's
measures (the metric label that says what became of a request). Supporting
another platform is one more line here; a project that does not use a
platform has no series for its metric and so no surfaces of it.

Every metric here is written by Google Cloud itself, with nothing to enable
or configure in the project.
"""

from collections.abc import Callable
from dataclasses import dataclass

from opsdeck.domain.shield import Measure, SurfaceRole


def _by_status(value: str) -> Measure:
    """A response code or its class, however the metric spells it: 404, 4xx, 400."""
    first = value.strip()[:1]
    if first == "4":
        return Measure.CLIENT_ERROR
    if first == "5":
        return Measure.SERVER_ERROR
    return Measure.OK


def _by_verdict(value: str) -> Measure:
    return Measure.BLOCKED if value.strip().lower() == "true" else Measure.OK


def _always(measure: Measure) -> Callable[[str], Measure]:
    return lambda _value: measure


def _instance(value: str) -> str:
    """Cloud SQL names an instance "project:instance"."""
    return value.rpartition(":")[2]


@dataclass(frozen=True)
class Probe:
    platform: str
    role: SurfaceRole
    metric: str
    name_label: str  # the resource label naming the surface
    measure: Callable[[str], Measure]  # from the split label's value
    split_label: str = ""  # the metric label that tells the measures apart
    name: Callable[[str], str] = str.strip
    unnamed: str = ""  # what to call a surface whose label is empty; "" = leave it out

    @property
    def group_by(self) -> tuple[str, ...]:
        # the project too: a metrics scope reports the surfaces of every project it monitors
        fields = [f"resource.label.{self.name_label}", "resource.label.project_id"]
        if self.split_label:
            fields.append(f"metric.label.{self.split_label}")
        return tuple(fields)


PROBES: tuple[Probe, ...] = (
    Probe(
        "cloud_armor",
        SurfaceRole.PROTECTION,
        "networksecurity.googleapis.com/https/request_count",
        "policy_name",
        _by_verdict,
        "blocked",
    ),
    Probe(
        "load_balancer",
        SurfaceRole.GATEWAY,
        "loadbalancing.googleapis.com/https/request_count",
        "url_map_name",
        _by_status,
        "response_code_class",
        # the balancer Google runs in front of a serverless domain mapping has no URL map
        unnamed="unnamed",
    ),
    Probe(
        "cloud_run",
        SurfaceRole.SERVICE,
        "run.googleapis.com/request_count",
        "service_name",
        _by_status,
        "response_code_class",
    ),
    Probe(
        "app_engine",
        SurfaceRole.SERVICE,
        "appengine.googleapis.com/http/server/response_count",
        "module_id",
        _by_status,
        "response_code",
    ),
    Probe(
        "cloud_sql",
        SurfaceRole.DATABASE,
        "cloudsql.googleapis.com/database/network/connections",
        "database_id",
        _always(Measure.CONNECTIONS),
        name=_instance,
    ),
    Probe(  # the metric above is MySQL's and SQL Server's; PostgreSQL counts its backends per database
        "cloud_sql",
        SurfaceRole.DATABASE,
        "cloudsql.googleapis.com/database/postgresql/num_backends",
        "database_id",
        _always(Measure.CONNECTIONS),
        name=_instance,
    ),
    Probe(  # MySQL only; PostgreSQL's refused logins show among the refused (refused.py)
        "cloud_sql",
        SurfaceRole.DATABASE,
        "cloudsql.googleapis.com/database/mysql/aborted_connects_count",
        "database_id",
        _always(Measure.REFUSED),
        name=_instance,
    ),
)
