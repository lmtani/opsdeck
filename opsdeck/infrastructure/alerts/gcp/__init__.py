"""The alerts of `gcp` sources: client.py reads Cloud Monitoring's incidents
and alert policies over REST (the shield's rest.py holds the credentials and
the HTTP), parsing.py turns its answers into the domain's incidents and
policies and fills a policy's documentation for one incident, evidence.py
writes the Cloud Logging filter of the entries that tell about an incident
(client.py reading a log-based metric's own filter for it); provider.py puts
them together. Implements the AlertProvider port."""

from opsdeck.infrastructure.alerts.gcp.client import AlertingClient, LogMetricsClient
from opsdeck.infrastructure.alerts.gcp.provider import GcpAlertProvider

__all__ = ["AlertingClient", "GcpAlertProvider", "LogMetricsClient"]
