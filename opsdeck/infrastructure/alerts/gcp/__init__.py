"""The alerts of `gcp` sources: client.py reads Cloud Monitoring's incidents
and alert policies over REST (the shield's rest.py holds the credentials and
the HTTP), parsing.py turns its answers into the domain's incidents and
policies and fills a policy's documentation for one incident; provider.py
puts them together. Implements the AlertProvider port."""

from opsdeck.infrastructure.alerts.gcp.client import AlertingClient
from opsdeck.infrastructure.alerts.gcp.provider import GcpAlertProvider

__all__ = ["AlertingClient", "GcpAlertProvider"]
