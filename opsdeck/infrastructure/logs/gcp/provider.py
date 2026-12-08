"""LogProvider for GCP log sources, backed by the Cloud Logging API client.

Authenticates with Application Default Credentials (the file at
GOOGLE_APPLICATION_CREDENTIALS, else the well-known location), which need
roles/logging.viewer on every project queried; no gcloud CLI is run. The
client is created per queried project, so no GOOGLE_CLOUD_PROJECT is needed: user
credentials from `gcloud auth application-default login` carry none.
Credentials are refreshed before the first query, so expired or revoked ones
fail at once with instructions instead of after a minute of gRPC retries.
`describe` returns the equivalent gcloud command for the UI copy button and
`console_url` the query in the Logs Explorer; both, and the refinements
spelled as Cloud Logging clauses, come from expression.py. It is also the
DeployFeed of GCP sources: the Cloud Run and App Engine deploys of the
project's audit log (deploys.py).
"""

import re
import shlex
import threading
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from itertools import islice
from pathlib import Path

from opsdeck.domain.deploys import Deploy, DeployFeed, DeployTarget, DeployWindow
from opsdeck.domain.errors import LogProviderError
from opsdeck.domain.logs import (
    LogCount,
    LogEntry,
    LogProvider,
    LogQuery,
    LogSource,
    SourceCheck,
    TimeRange,
)
from opsdeck.infrastructure.logs.gcp.deploys import deploy_targets, deploys_filter, parse_deploys
from opsdeck.infrastructure.logs.gcp.entries import parse_entry
from opsdeck.infrastructure.logs.gcp.expression import (
    api_filter,
    gcloud_args,
    logs_explorer_url,
    range_clause,
    refined_expression,
)

SCOPES = ("https://www.googleapis.com/auth/logging.read",)
# a project ID (6 to 30 lowercase letters, digits and hyphens; older ones may carry
# a "domain:" prefix or dots) or a project number
PROJECT_REFERENCE = re.compile(r"^(?:[a-z][a-z0-9.:-]{4,61}[a-z0-9]|\d{6,20})$")
CHECK_LOOKBACK = timedelta(days=30)
MAX_AUDIT_ENTRIES = 300  # a week of busy deploys, each App Engine one counting twice
LOGIN_HINT = (
    "Run `gcloud auth application-default login`; with Docker, copy the new"
    " ~/.config/gcloud/application_default_credentials.json to secrets/gcp-adc.json"
    " (see the Logs tab section of the README)."
)


def _well_known_adc() -> Path:
    """Where `gcloud auth application-default login` writes, as google-auth sees it
    (it honours CLOUDSDK_CONFIG)."""
    from google.auth import _cloud_sdk

    return Path(_cloud_sdk.get_application_default_credentials_path())


def _default_credentials():
    """Application Default Credentials, refreshed once so problems show now."""
    import google.auth
    from google.auth.transport.requests import Request

    credentials, _ = google.auth.default(scopes=SCOPES)
    credentials.refresh(Request())
    return credentials


def _default_client(project: str, credentials):
    from google.cloud import logging as cloud_logging

    return cloud_logging.Client(project=project, credentials=credentials)


class CloudLoggingApiProvider(LogProvider, DeployFeed):
    def __init__(
        self,
        credentials_file: str = "",
        load_credentials: Callable[[], object] = _default_credentials,
        make_client: Callable[[str, object], object] = _default_client,
    ):
        self._credentials_file = credentials_file
        self._load_credentials = load_credentials
        self._make_client = make_client
        self._credentials = None
        self._clients: dict[str, object] = {}
        self._lock = threading.Lock()

    def is_available(self) -> bool:
        """Offline check: a readable credentials file is in place."""
        path = Path(self._credentials_file) if self._credentials_file else _well_known_adc()
        try:
            with path.open("rb"):
                return True
        except OSError:
            return False

    def check(self, source: LogSource) -> SourceCheck:
        """One read of one entry from the last 30 days: it fails the way a
        query would (no permission, unknown project, API disabled, bad
        credentials) and, when it finds nothing, the project may be the wrong one."""
        project = source.config["project"]
        if not PROJECT_REFERENCE.match(project):
            return SourceCheck(
                ok=False,
                message=f"'{project}' is not a Google Cloud project ID. Use the ID (like my-project-123)"
                " shown under the project's name in the console, not its display name.",
            )
        now = datetime.now(UTC)
        try:
            entries = self._read(source, range_clause(TimeRange(now - CHECK_LOOKBACK, now)), 1)
        except LogProviderError as error:
            return SourceCheck(ok=False, message=str(error))
        if not entries:
            return SourceCheck(
                ok=True,
                message=f"Project '{project}' can be read, but it has no log entries in the last 30 days."
                " Check that it is the right one.",
            )
        return SourceCheck(ok=True)

    def expression(self, query: LogQuery) -> str:
        return refined_expression(query)

    def describe(self, source: LogSource, query: LogQuery) -> str:
        return shlex.join(gcloud_args(source.config["project"], query))

    def console_url(self, source: LogSource, query: LogQuery) -> str:
        return logs_explorer_url(source.config["project"], query)

    def query(self, source: LogSource, query: LogQuery) -> list[LogEntry]:
        filter_ = api_filter(query, datetime.now(UTC))
        return [parse_entry(item) for item in self._read(source, filter_, query.limit)]

    def count(self, source: LogSource, query: LogQuery, start: datetime, end: datetime, cap: int) -> LogCount:
        """One page of up to `cap` entries, counted by severity. A full page
        counts as capped: asking for one more entry would cost a second call."""
        counted = replace(query, time_range=TimeRange(start, end), bands=())
        items = self._read(source, api_filter(counted, start), cap)
        return LogCount.of((item.get("severity") or "" for item in items), capped=len(items) >= cap)

    def targets(self, entries: Sequence[LogEntry]) -> list[DeployTarget]:
        return deploy_targets(entries)

    def deploys(self, source: LogSource, window: DeployWindow) -> list[Deploy]:
        if not window.targets:
            return []
        filter_ = deploys_filter(source.config["project"], window)
        return parse_deploys(self._read(source, filter_, MAX_AUDIT_ENTRIES), window)

    def read_entries(self, source: LogSource, filter_: str, limit: int) -> list[dict]:
        """The raw API records of a filter written in the Cloud Logging language,
        for the adapters that read this project's logs for something other than
        the Logs tab (the shield)."""
        return self._read(source, filter_, limit)

    def _read(self, source: LogSource, filter_: str, limit: int) -> list[dict]:
        """Up to `limit` entries, newest first, as API records; the library's
        errors become LogProviderErrors that say what to do."""
        from google.api_core import exceptions as api_exceptions

        project = source.config["project"]
        client = self._client(project)
        try:
            iterator = client.list_entries(
                resource_names=[f"projects/{project}"],
                filter_=filter_,
                order_by="timestamp desc",
                page_size=min(limit, 1000),
            )
            return [entry.to_api_repr() for entry in islice(iterator, limit)]
        except api_exceptions.PermissionDenied as error:
            raise LogProviderError(
                f"No permission to read the logs of project '{project}'. Grant"
                " roles/logging.viewer on it to the account behind the credentials, and"
                f" check that the Cloud Logging API is enabled there. ({_first_line(error)})"
            ) from None
        except api_exceptions.NotFound:
            raise LogProviderError(
                f"Project '{project}' was not found, or the credentials cannot see it."
            ) from None
        except api_exceptions.InvalidArgument as error:
            raise LogProviderError(
                f"Cloud Logging rejected the query: {_first_line(error)}. Check the filter expression."
            ) from None
        except api_exceptions.Unauthenticated:
            self._forget_credentials()
            raise LogProviderError(f"Google rejected the credentials. {LOGIN_HINT}") from None
        except (
            api_exceptions.RetryError,
            api_exceptions.DeadlineExceeded,
            api_exceptions.ServiceUnavailable,
        ) as error:
            raise LogProviderError(
                "Cloud Logging did not answer in time; check the network and try again."
                f" ({_first_line(error)})"
            ) from None
        except api_exceptions.GoogleAPICallError as error:
            raise LogProviderError(f"Cloud Logging API failed: {_first_line(error)}") from None

    # ----- credentials and clients -------------------------------------

    def _client(self, project: str):
        credentials = self._credentials_or_raise()
        with self._lock:
            if project not in self._clients:
                try:
                    self._clients[project] = self._make_client(project, credentials)
                except Exception as error:  # library raises OSError/ValueError on bad input
                    raise LogProviderError(
                        f"Could not create the Cloud Logging client for '{project}': {_first_line(error)}"
                    ) from None
            return self._clients[project]

    def _credentials_or_raise(self):
        with self._lock:
            if self._credentials is not None:
                return self._credentials
            try:
                self._credentials = self._load_credentials()
            except Exception as error:
                problem = credentials_problem(error)
                if problem is None:
                    raise
                raise LogProviderError(problem) from None
            return self._credentials

    def _forget_credentials(self) -> None:
        with self._lock:
            self._credentials = None
            self._clients.clear()


def _first_line(error: Exception) -> str:
    text = getattr(error, "message", None) or str(error)
    return text.strip().splitlines()[0] if text.strip() else type(error).__name__


def credentials_problem(error: Exception) -> str | None:
    """What to tell the user when loading or refreshing the Application
    Default Credentials raised `error`; None when it is not about credentials."""
    from google.auth import exceptions as auth_exceptions

    if isinstance(error, auth_exceptions.DefaultCredentialsError):
        return _missing_credentials_message(error)
    if isinstance(error, auth_exceptions.RefreshError):
        return _refresh_message(error)
    if isinstance(error, auth_exceptions.TransportError):
        return (
            f"Could not reach Google to validate the credentials; check the network. ({_first_line(error)})"
        )
    if isinstance(error, PermissionError):
        return (
            "The credentials file exists but cannot be read by the app. With Docker,"
            " run `chmod 644 secrets/gcp-adc.json`."
        )
    return None


def _missing_credentials_message(error: Exception) -> str:
    text = str(error)
    if "not found" in text.lower() or "could not automatically determine" in text.lower():
        return f"No Google Cloud credentials found. {LOGIN_HINT}"
    return f"The Google Cloud credentials file is not usable: {_first_line(error)}. {LOGIN_HINT}"


def _refresh_message(error: Exception) -> str:
    text = str(error).lower()
    if "invalid_grant" in text or "reauth" in text:
        reason = "The Google Cloud credentials expired or were revoked."
    elif "invalid_client" in text or "unauthorized_client" in text:
        reason = "Google does not recognize these credentials (invalid client)."
    else:
        reason = f"Google rejected the credentials ({_first_line(error)})."
    return f"{reason} {LOGIN_HINT}"
