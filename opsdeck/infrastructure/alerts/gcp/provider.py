"""The AlertProvider of `gcp` sources: a source's project is read through
Cloud Monitoring, incidents and policies alike."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime

from opsdeck.domain.alerts import (
    AlertPolicy,
    AlertProvider,
    Incident,
    Incidents,
    LogEvidence,
    newest_first,
)
from opsdeck.domain.errors import AlertsError
from opsdeck.domain.sources import Source, SourceCheck
from opsdeck.infrastructure.alerts.gcp.client import AlertingClient, LogMetricsClient
from opsdeck.infrastructure.alerts.gcp.evidence import counted_metric, evidence_of, log_project
from opsdeck.infrastructure.alerts.gcp.parsing import (
    channel_name,
    filled_guide,
    incident_from,
    instant,
    policy_from,
)
from opsdeck.infrastructure.logs.gcp.expression import PROJECT_REFERENCE

OPEN = 'state="OPEN"'


class GcpAlertProvider(AlertProvider):
    """`metrics` reads the filter of a log-based metric; without it an
    incident on such a metric is told by its resource alone."""

    def __init__(self, client: AlertingClient, metrics: LogMetricsClient | None = None):
        self._client = client
        self._metrics = metrics

    def check(self, source: Source) -> SourceCheck:
        """One read of each thing the alerts show. A project nobody set an
        alert policy in can be read, and says so: there will be nothing to
        show."""
        project = source.config["project"]
        if not PROJECT_REFERENCE.match(project):
            return SourceCheck(ok=False, message=f"'{project}' is not a Google Cloud project ID.")
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                asked = pool.submit(self._client.policies, project)
                self._client.alerts(project, OPEN, 1)
                policies = asked.result()
        except AlertsError as error:
            return SourceCheck(ok=False, message=str(error))
        if not policies:
            return SourceCheck(ok=True, message="It has no alert policy yet, so nothing will fire.")
        return SourceCheck(ok=True)

    def incidents(self, source: Source, since: datetime, limit: int) -> Incidents:
        """Two reads side by side, so that a policy that fired a thousand
        times cannot push what is open out of the reading."""
        project = source.config["project"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            asked = pool.submit(self._client.alerts, project, f'close_time>="{instant(since)}"', limit)
            still, more_open = self._client.alerts(project, OPEN, limit)
            closed, more_closed = asked.result()
        found: dict[str, Incident] = {}
        for item in (*still, *closed):
            incident = incident_from(project, item)
            if incident is not None:
                found.setdefault(incident.id, incident)
        return Incidents(tuple(newest_first(found.values())), capped=more_open or more_closed)

    def policies(self, source: Source) -> list[AlertPolicy]:
        """The policies, and beside them the notification channels, so that a
        policy says who it notifies by name. Channels that cannot be read
        cost only the names: the count comes with the policy."""
        project = source.config["project"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            asked = pool.submit(self._client.channels, project)
            listed = self._client.policies(project)
            try:
                channels = asked.result()
            except AlertsError:
                channels = []
        names = {item["name"]: channel_name(item) for item in channels if isinstance(item.get("name"), str)}
        parsed = (policy_from(project, item, names) for item in listed)
        return sorted(
            (policy for policy in parsed if policy is not None), key=lambda item: item.name.casefold()
        )

    def guide(self, policy: AlertPolicy, incident: Incident) -> str:
        return filled_guide(policy, incident)

    def evidence(self, source: Source, policy: AlertPolicy | None, incident: Incident) -> LogEvidence | None:
        """The filter comes from `evidence_of`; the one read made here is of
        the log-based metric the incident measures, when it measures one, in
        the project its logs are in. A metric that cannot be read costs only
        the exactness: the incident is still told by its resource."""
        project = log_project(source.config["project"], incident)
        metric = counted_metric(incident)
        counted = ""
        if metric and self._metrics is not None:
            try:
                counted = self._metrics.filter_of(project, metric)
            except AlertsError:
                counted = ""
        found = evidence_of(policy, incident, counted)
        if found is None:
            return None
        expression, relation, bands = found
        # the logs of a thing living in another project are read there
        own = project == source.config["project"]
        place = source if own else replace(source, config={"project": project})
        return LogEvidence(place, expression, relation, bands)
