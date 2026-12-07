"""The shield of `gcp` log sources. platforms.py lists what it knows how to
find (one probe per metric: Cloud Run, App Engine, Cloud SQL, load balancers,
Cloud Armor), metrics.py reads Cloud Monitoring and doors.py the Cloud Run
and App Engine admin APIs, both over the REST client of rest.py, changes.py
reads the audit log and refused.py the request logs; provider.py puts them
together."""

from opsdeck.infrastructure.shield.gcp.doors import ServiceAdminClient
from opsdeck.infrastructure.shield.gcp.metrics import MonitoringClient
from opsdeck.infrastructure.shield.gcp.provider import GcpShieldProvider

__all__ = ["GcpShieldProvider", "MonitoringClient", "ServiceAdminClient"]
