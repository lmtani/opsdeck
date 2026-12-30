"""Cloud Monitoring's incidents (`projects.alerts`) and alert policies over
REST, with Application Default Credentials (roles/monitoring.viewer on each
project read), and the filter of a log-based metric, which Cloud Logging
keeps (roles/logging.viewer)."""

from urllib.parse import quote

from opsdeck.domain.errors import AlertsError
from opsdeck.infrastructure.logs.gcp.provider import LOGIN_HINT
from opsdeck.infrastructure.shield.gcp.rest import GoogleRestClient, Params, error_message, json_object

API = "https://monitoring.googleapis.com/v3"
LOGGING_API = "https://logging.googleapis.com/v2"
PAGE_SIZE = 1000
MAX_PAGES = 10


class AlertingClient(GoogleRestClient):
    name = "Cloud Monitoring"
    scopes = ("https://www.googleapis.com/auth/monitoring.read",)
    error = AlertsError

    def alerts(self, project: str, condition: str, limit: int) -> tuple[list[dict], bool]:
        """The incidents matching `condition` (the API's filter language),
        the ones opened last first: at most `limit`, and whether there were
        more."""
        params = [("filter", condition), ("orderBy", "open_time desc")]
        found = self._pages(project, "alerts", params, limit + 1)
        return found[:limit], len(found) > limit

    def policies(self, project: str) -> list[dict]:
        """Every alert policy of the project."""
        return self._pages(project, "alertPolicies", [], PAGE_SIZE * MAX_PAGES)

    def channels(self, project: str) -> list[dict]:
        """Every notification channel of the project."""
        return self._pages(project, "notificationChannels", [], PAGE_SIZE * MAX_PAGES)

    def _pages(self, project: str, what: str, params: list, limit: int) -> list[dict]:
        items: list[dict] = []
        token = ""
        for _ in range(MAX_PAGES):
            page: Params = [*params, ("pageSize", min(PAGE_SIZE, limit - len(items)))]
            if token:
                page = [*page, ("pageToken", token)]
            body = self._get(project, what, page)
            listed = body.get(what)
            if isinstance(listed, list):
                items += [item for item in listed if isinstance(item, dict)]
            token = body.get("nextPageToken") or ""
            if not token or len(items) >= limit:
                break
        return items[:limit]

    def _get(self, project: str, what: str, params: Params) -> dict:
        response = self._request(f"{API}/projects/{project}/{what}", params)
        if response.status_code == 200:
            body = json_object(response)
            if body is None:
                raise AlertsError("Cloud Monitoring sent an answer that is not JSON")
            return body
        raise AlertsError(self._failure(project, response))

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
                f"No permission to read the alerts of project '{project}'. Grant"
                f" roles/monitoring.viewer on it to the account behind the credentials. ({detail})"
            )
        if status == 404:
            return f"Project '{project}' was not found, or the credentials cannot see it."
        if status == 429:
            return "Cloud Monitoring is limiting the reads; try again in a minute."
        return f"Cloud Monitoring API failed ({status}): {detail}"


class LogMetricsClient(GoogleRestClient):
    """The log-based metrics of a project, read for one thing: which entries
    a metric counts."""

    name = "Cloud Logging"
    scopes = ("https://www.googleapis.com/auth/logging.read",)
    error = AlertsError

    def filter_of(self, project: str, metric: str) -> str:
        """The filter of the project's log-based metric `metric`; "" when
        the metric is not there or may not be read, since an incident is
        worth telling by its resource then."""
        response = self._request(f"{LOGGING_API}/projects/{project}/metrics/{quote(metric, safe='')}")
        body = json_object(response) if response.status_code == 200 else None
        found = (body or {}).get("filter")
        return found if isinstance(found, str) else ""
