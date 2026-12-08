"""Cloud Monitoring's timeSeries.list over REST, with Application Default
Credentials (roles/monitoring.viewer on each project read); rest.py holds the
credentials and the HTTP.
"""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from opsdeck.domain.common import parse_timestamp
from opsdeck.domain.errors import ShieldError
from opsdeck.infrastructure.logs.gcp.provider import LOGIN_HINT
from opsdeck.infrastructure.shield.gcp.rest import GoogleRestClient, error_message, json_object

API = "https://monitoring.googleapis.com/v3"
MAX_PAGES = 5

type _Params = list[tuple[str, str | int | float | bool | None]]  # as httpx types a query
PAGE_SIZE = 100_000  # points per page, the API's maximum


def _instant(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class MonitoringClient(GoogleRestClient):
    name = "Cloud Monitoring"
    scopes = ("https://www.googleapis.com/auth/monitoring.read",)

    def time_series(
        self,
        project: str,
        metric: str,
        group_by: Sequence[str],
        start: datetime,
        end: datetime,
        period: timedelta,
        peak: bool = False,
    ) -> list[dict]:
        """The metric's series over [start, end), summed per `group_by` and
        aligned in periods that end exactly at `end`: per period the count of
        a metric that counts, or the highest level with `peak`."""
        params: _Params = [
            ("filter", f'metric.type = "{metric}"'),
            ("interval.startTime", _instant(start)),
            ("interval.endTime", _instant(end)),
            ("aggregation.alignmentPeriod", f"{int(period.total_seconds())}s"),
            ("aggregation.perSeriesAligner", "ALIGN_MAX" if peak else "ALIGN_DELTA"),
            ("aggregation.crossSeriesReducer", "REDUCE_SUM"),
            ("pageSize", str(PAGE_SIZE)),
        ]
        params += [("aggregation.groupByFields", field) for field in group_by]
        series: list[dict] = []
        token = ""
        for _ in range(MAX_PAGES):
            page = self._get(project, [*params, ("pageToken", token)] if token else params)
            found = page.get("timeSeries")
            if isinstance(found, list):
                series += [item for item in found if isinstance(item, dict)]
            token = page.get("nextPageToken") or ""
            if not token:
                break
        return series

    def _get(self, project: str, params: _Params) -> dict:
        response = self._request(f"{API}/projects/{project}/timeSeries", params)
        if response.status_code == 200:
            body = json_object(response)
            if body is None:
                raise ShieldError("Cloud Monitoring sent an answer that is not JSON")
            return body
        raise ShieldError(self._failure(project, response))

    def _failure(self, project: str, response) -> str:
        detail = error_message(response)
        status = response.status_code
        if status == 401:
            return f"Google rejected the credentials. {LOGIN_HINT}"
        if status == 403 and ("has not been used" in detail or "is disabled" in detail):
            return (
                f"The Cloud Monitoring API is not enabled for project '{project}' (or for the quota"
                " project of the credentials). Enable it with"
                f" `gcloud services enable monitoring.googleapis.com --project {project}`."
            )
        if status == 403:
            return (
                f"No permission to read the metrics of project '{project}'. Grant"
                f" roles/monitoring.viewer on it to the account behind the credentials. ({detail})"
            )
        if status == 404:
            return f"Project '{project}' was not found, or the credentials cannot see it."
        if status == 429:
            return "Cloud Monitoring is limiting the reads; try again in a minute."
        return f"Cloud Monitoring API failed ({status}): {detail}"


# ----- reading a series -----------------------------------------------------------


def label(series: dict, field: str) -> str:
    """The value of "resource.label.x" or "metric.label.x" in a series."""
    kind, _, name = field.partition(".label.")
    labels = (series.get(kind) or {}).get("labels") if isinstance(series.get(kind), dict) else None
    value = labels.get(name) if isinstance(labels, dict) else None
    return value if isinstance(value, str) else ""


def points(series: dict, end: datetime, period: timedelta) -> dict[int, float]:
    """The series' values by how many periods before `end` each one ends
    (0 = the period ending at `end`). Periods without a point are absent:
    nothing was reported, which for a count means zero."""
    found: dict[int, float] = {}
    for point in series.get("points") or ():
        if not isinstance(point, dict):
            continue
        at = parse_timestamp((point.get("interval") or {}).get("endTime"))
        value = _number(point.get("value"))
        if at is None or value is None:
            continue
        steps = (end - at) / period
        if steps >= -0.01 and abs(steps - round(steps)) < 0.01:
            found[round(steps)] = value
    return found


def values(series: dict) -> list[float]:
    """Every value of a series, whenever it was written."""
    found = (_number(point.get("value")) for point in series.get("points") or () if isinstance(point, dict))
    return [value for value in found if value is not None]


def _number(value) -> float | None:
    if not isinstance(value, dict):
        return None
    for key in ("int64Value", "doubleValue"):
        if key in value:
            try:
                return float(value[key])
            except (TypeError, ValueError):
                return None
    return None
