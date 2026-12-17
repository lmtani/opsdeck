"""The AlertProvider of `gcp` sources: a source's project is read through
Cloud Monitoring, incidents and policies alike."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from opsdeck.domain.alerts import AlertPolicy, AlertProvider, Incident, Incidents, newest_first
from opsdeck.domain.errors import AlertsError
from opsdeck.domain.sources import Source, SourceCheck
from opsdeck.infrastructure.alerts.gcp.client import AlertingClient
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
    def __init__(self, client: AlertingClient):
        self._client = client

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
