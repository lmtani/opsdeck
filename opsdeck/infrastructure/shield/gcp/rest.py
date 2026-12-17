"""Read a Google API's JSON over REST with Application Default Credentials.
REST through httpx keeps the dependency list as it is and the clients
testable with a mock transport.

User credentials from `gcloud auth application-default login` name a quota
project; google-auth adds it to the request headers. Without that header the
calls would be billed to the client everyone's gcloud shares, whose quota is
usually spent.
"""

import threading
from collections.abc import Callable, Mapping, Sequence

import httpx

from opsdeck.domain.errors import ExternalServiceError, ShieldError
from opsdeck.infrastructure.logs.gcp.provider import credentials_problem

type Params = Sequence[tuple[str, str | int | float | bool | None]]  # as httpx types a query


def default_credentials(scopes: Sequence[str]):
    """Application Default Credentials, refreshed once so problems show now."""
    import google.auth
    from google.auth.transport.requests import Request

    credentials, _ = google.auth.default(scopes=list(scopes))
    credentials.refresh(Request())
    return credentials


def default_headers(credentials) -> dict[str, str]:
    """The authorization (refreshed when it is about to expire) and quota headers."""
    from google.auth.transport.requests import Request

    headers: dict[str, str] = {}
    credentials.before_request(Request(), "GET", "https://www.googleapis.com", headers)
    return headers


class GoogleRestClient:
    """One Google API read with one set of credentials, loaded on first use
    and again after Google rejects them. `name` is how failures call the API
    and `error` what they are raised as: the error of the feature reading."""

    name = "The Google API"
    scopes: tuple[str, ...] = ()
    error: type[ExternalServiceError] = ShieldError

    def __init__(
        self,
        load_credentials: Callable[[], object] | None = None,
        headers_for: Callable[[object], Mapping[str, str]] = default_headers,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 30.0,
    ):
        self._load_credentials = load_credentials or (lambda: default_credentials(self.scopes))
        self._headers_for = headers_for
        self._http = httpx.Client(transport=transport, timeout=timeout)
        self._credentials: object | None = None
        self._lock = threading.Lock()

    def _request(self, url: str, params: Params = (), body: Mapping | None = None) -> httpx.Response:
        """The API's answer, whatever its status, to a GET or, with a `body`,
        a POST of it (a read some APIs spell as a POST); network and
        credential problems are errors of the client's kind that say what to do."""
        try:
            headers = dict(self._headers())
            if body is None:
                response = self._http.get(url, params=list(params), headers=headers)
            else:
                response = self._http.post(url, params=list(params), headers=headers, json=dict(body))
        except httpx.HTTPError as error:
            raise self.error(
                f"{self.name} did not answer; check the network and try again. ({type(error).__name__})"
            ) from None
        if response.status_code == httpx.codes.UNAUTHORIZED:
            self._forget_credentials()
        return response

    def _headers(self) -> Mapping[str, str]:
        with self._lock:
            try:
                if self._credentials is None:
                    self._credentials = self._load_credentials()
                return self._headers_for(self._credentials)
            except Exception as error:
                self._credentials = None
                problem = credentials_problem(error)
                if problem is None:
                    raise
                raise self.error(problem) from None

    def _forget_credentials(self) -> None:
        with self._lock:
            self._credentials = None


def json_object(response: httpx.Response) -> dict | None:
    """The answer's JSON object; None when it is not one."""
    try:
        body = response.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def error_message(response: httpx.Response) -> str:
    try:
        message = response.json()["error"]["message"]
    except (ValueError, KeyError, TypeError):
        message = response.text
    text = str(message).strip()
    return text.splitlines()[0][:300] if text else "no details"
