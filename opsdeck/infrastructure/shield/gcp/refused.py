"""Requests answered 4xx or 5xx, the requests of one address or of one
surface, the requests that reached a service by its own address, and refused
database logins, read
from the logs each platform writes on its own, plus the command that blocks
an address. Pure functions.

A Cloud Run service and an App Engine app answer at an address of their own
(`*.run.app`, `*.appspot.com`) besides any domain behind a load balancer. A
request to that address never met the balancer or its Cloud Armor policy; the
host it was sent to says so (`httpRequest.requestUrl`, App Engine's
`protoPayload.host`). Much of that traffic is Google's own machinery calling
the service (Cloud Scheduler, Cloud Tasks, Pub/Sub, App Engine cron), named
as the request's `caller`: by its user agent, which anyone can send, except
App Engine's, which is told by an address only App Engine uses.

`httpRequest.status` is the one field every request log shares: the load
balancer's, Cloud Run's and App Engine's (whose other fields sit in
`protoPayload`, the address included). A request that came through a load
balancer is in two logs; the domain's `outermost` keeps one. Only the fields
a LoggedRequest needs are read: no headers, no query strings (they may carry
tokens), no bodies.

The balancer also says who answered (`jsonPayload.statusDetails`): the
backend, a Cloud Armor policy that denied the request, or Identity-Aware
Proxy, which answers in the service's place until the caller has signed in.
And it says what a rule in preview would have done
(`jsonPayload.previewSecurityPolicy`): such a rule denies nothing, so a
request it would have denied went through and is told as such.
"""

import re
import shlex
from collections.abc import Sequence
from datetime import datetime
from ipaddress import ip_address
from urllib.parse import urlsplit

from opsdeck.domain.common import parse_timestamp
from opsdeck.domain.errors import ValidationError
from opsdeck.domain.logs import TimeRange
from opsdeck.domain.shield import FailedLogin, LoggedRequest, Measure, Surface, SurfaceRole
from opsdeck.domain.shield_rules import plain_path, request_tags
from opsdeck.infrastructure.logs.gcp.expression import range_clause, string_literal

MAX_AGENT = 200
_DENIED = "denied_by_security_policy"
# Identity-Aware Proxy answered at the balancer: a redirect to the sign-in page,
# a 401 to a client that cannot follow one or a 403 to an account not allowed
_SIGN_IN = "handled_by_identity_aware_proxy"

# resource.type -> the surface its entries describe
_SURFACES = {
    "http_load_balancer": (SurfaceRole.GATEWAY, "load_balancer", "url_map_name"),
    "cloud_run_revision": (SurfaceRole.SERVICE, "cloud_run", "service_name"),
    "gae_app": (SurfaceRole.SERVICE, "app_engine", "module_id"),
}
# platform -> the suffix of the address every service of it answers at by itself
_OWN_ADDRESS = {"cloud_run": ".run.app", "app_engine": ".appspot.com"}
# user agent prefix -> the machinery it says it is
_CALLERS = (
    ("Google-Cloud-Scheduler", "Cloud Scheduler"),
    ("Google-Cloud-Tasks", "Cloud Tasks"),
    ("APIs-Google", "Pub/Sub"),
    ("GoogleStackdriverMonitoring-UptimeChecks", "Uptime check"),
)
_APP_ENGINE_ITSELF = "0.1.0."  # cron and task queues: no request from outside carries it
_MYSQL_DENIED = re.compile(r"Access denied for user '([^']*)'@'([^']*)'")
_POSTGRES_DENIED = re.compile(r'password authentication failed for user "([^"]*)"')


def _request_logs(project: str) -> str:
    """The logs requests are written to: the balancer's, Cloud Run's, App Engine's."""
    logs = " OR ".join(
        f"logName={string_literal(f'projects/{project}/logs/{name}')}"
        for name in ("run.googleapis.com%2Frequests", "appengine.googleapis.com%2Frequest_log")
    )
    return f'(resource.type="http_load_balancer" OR {logs})'


def requests_filter(project: str, start: datetime, end: datetime) -> str:
    return f"httpRequest.status>=400 AND {_request_logs(project)} AND {range_clause(TimeRange(start, end))}"


def address_filter(project: str, address: str, start: datetime, end: datetime) -> str:
    """Every request of one address, whatever its status."""
    literal = string_literal(address)
    return (
        f"(httpRequest.remoteIp={literal} OR protoPayload.ip={literal})"
        f" AND {_request_logs(project)} AND {range_clause(TimeRange(start, end))}"
    )


def _log(project: str, name: str) -> str:
    return f"logName={string_literal(f'projects/{project}/logs/{name}')}"


# (role, platform) -> the clause picking the requests one surface logged, by its name
_LOGGED_BY = {
    (SurfaceRole.SERVICE, "cloud_run"): lambda project, name: (
        f"{_log(project, 'run.googleapis.com%2Frequests')} AND resource.labels.service_name={name}"
    ),
    (SurfaceRole.SERVICE, "app_engine"): lambda project, name: (
        f"{_log(project, 'appengine.googleapis.com%2Frequest_log')} AND resource.labels.module_id={name}"
    ),
    (SurfaceRole.GATEWAY, "load_balancer"): lambda _project, name: (
        f'resource.type="http_load_balancer" AND resource.labels.url_map_name={name}'
    ),
    # a policy writes no log of its own: the balancer's entries name the policy that judged them
    (SurfaceRole.PROTECTION, "cloud_armor"): lambda _project, name: (
        f'resource.type="http_load_balancer" AND jsonPayload.enforcedSecurityPolicy.name={name}'
    ),
}
_POLICY_DENIED = 'jsonPayload.enforcedSecurityPolicy.outcome="DENY"'
# how the metrics count a request: by its status, a policy by its verdict (platforms.py)
_ENDED = {
    Measure.OK: "httpRequest.status<400",
    Measure.CLIENT_ERROR: "httpRequest.status>=400 AND httpRequest.status<500",
    Measure.SERVER_ERROR: "httpRequest.status>=500",
    Measure.BLOCKED: _POLICY_DENIED,
}


def surface_clause(project: str, surface: Surface, measure: Measure | None) -> str:
    """The requests one surface logged that ended as `measure`, None being
    all of them, in the terms its metrics count them in. A surface that
    writes no request log the shield knows is refused."""
    logged_by = _LOGGED_BY.get((surface.role, surface.platform))
    if logged_by is None:
        raise ValidationError(f"The shield reads no requests of '{surface.platform}' surfaces")
    clause = logged_by(project, string_literal(surface.name))
    if measure is None:
        return clause
    if surface.role is SurfaceRole.PROTECTION and measure is Measure.OK:
        return f"{clause} AND NOT {_POLICY_DENIED}"
    ended = _ENDED.get(measure)
    if ended is None:
        raise ValidationError(f"No request ends as '{measure}'")
    return f"{clause} AND {ended}"


def database_clause(project: str, surface: Surface) -> str:
    """Everything a database instance logged. Its connections leave no
    request in a log, so what it wrote about them (refused logins, aborted
    connections, errors) is the evidence there is."""
    if surface.platform != "cloud_sql":
        raise ValidationError(f"The shield reads no logs of '{surface.platform}' databases")
    return (
        'resource.type="cloudsql_database"'
        f" AND resource.labels.database_id={string_literal(f'{project}:{surface.name}')}"
    )


def surface_filter(
    project: str, surface: Surface, measure: Measure | None, start: datetime, end: datetime
) -> str:
    return f"{surface_clause(project, surface, measure)} AND {range_clause(TimeRange(start, end))}"


def block_command(project: str, policy: str, address: str, day: str) -> str:
    """`gcloud` creating a deny rule for one address in a Cloud Armor policy.
    The rule's priority is left as the word PRIORITY: which numbers are free,
    and which rules must keep running first, only the policy's owner knows."""
    width = {4: 32, 6: 128}[ip_address(address).version]
    return (
        "gcloud compute security-policies rules create PRIORITY"
        f" --project={shlex.quote(project)} --security-policy={shlex.quote(policy)}"
        f" --src-ip-ranges={shlex.quote(f'{address}/{width}')} --action=deny-403"
        f" --description={shlex.quote(f'Blocked after an OpsDeck review on {day}')}"
    )


def direct_filter(project: str, start: datetime, end: datetime, callers: bool) -> str:
    """The requests sent to a service's own address: the ones the platform's
    callers sent, or everyone else's. The host is matched as a substring of
    the URL and the callers by a pattern, so the parser judges each entry
    again (`direct`, `caller`)."""
    run = string_literal(f"projects/{project}/logs/run.googleapis.com%2Frequests")
    app_engine = string_literal(f"projects/{project}/logs/appengine.googleapis.com%2Frequest_log")
    agents = "|".join(prefix for prefix, _ in _CALLERS)
    itself = _APP_ENGINE_ITSELF.replace(".", "[.]")  # no backslashes to escape twice
    sent_by_callers = (
        f'(httpRequest.userAgent=~"^({agents})" OR protoPayload.userAgent=~"^({agents})"'
        f' OR protoPayload.ip=~"^{itself}")'
    )
    return (
        f'((logName={run} AND httpRequest.requestUrl:"{_OWN_ADDRESS["cloud_run"]}")'
        f' OR (logName={app_engine} AND protoPayload.host:"{_OWN_ADDRESS["app_engine"]}"))'
        f" AND {'' if callers else 'NOT '}{sent_by_callers}"
        f" AND {range_clause(TimeRange(start, end))}"
    )


def logins_filter(start: datetime, end: datetime) -> str:
    return (
        'resource.type="cloudsql_database" AND (textPayload:"Access denied for user"'
        ' OR textPayload:"password authentication failed")'
        f" AND {range_clause(TimeRange(start, end))}"
    )


def _get(record, *path, default=None):
    for key in path:
        if not isinstance(record, dict):
            return default
        record = record.get(key)
    return default if record is None else record


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _network(number) -> str:
    """AS15169 from an autonomous system number, which the API's JSON payloads
    carry as a float."""
    if isinstance(number, bool) or not isinstance(number, int | float) or number != int(number):
        return ""
    return f"AS{int(number)}"


def _rule(number) -> str:
    """A rule as its policy names it: by its priority, which the API's JSON
    payloads carry as a float."""
    if isinstance(number, bool) or not isinstance(number, int | float) or number != int(number):
        return ""
    return str(int(number))


def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _caller(platform: str, address: str, agent: str) -> str:
    if platform == "app_engine" and address.startswith(_APP_ENGINE_ITSELF):
        return "App Engine cron and tasks"
    return next((name for prefix, name in _CALLERS if agent.startswith(prefix)), "")


def _request(item: dict) -> LoggedRequest | None:
    at = parse_timestamp(item.get("timestamp"))
    known = _SURFACES.get(_text(_get(item, "resource", "type")))
    if at is None or known is None:
        return None
    role, platform, label = known
    name = _text(_get(item, "resource", "labels", label))
    http, proto, extra = item.get("httpRequest"), item.get("protoPayload"), item.get("jsonPayload")
    status = _get(http, "status") or _get(proto, "status")
    if isinstance(status, float) and status.is_integer():
        status = int(status)
    if not name or not isinstance(status, int) or isinstance(status, bool):
        return None
    target = _text(_get(http, "requestUrl")) or _text(_get(proto, "resource"))
    info = _get(extra, "securityPolicyRequestData", "remoteIpInfo", default={})
    number = _get(info, "asn")
    policy = _get(extra, "enforcedSecurityPolicy", default={})
    denied = _get(policy, "outcome") == "DENY" or _get(extra, "statusDetails") == _DENIED
    # a rule in preview is evaluated and logged, and the request goes on
    trial = _get(extra, "previewSecurityPolicy", default={})
    would_deny = _get(trial, "outcome") == "DENY" and not denied
    address = _text(_get(http, "remoteIp")) or _text(_get(proto, "ip"))
    agent = _text(_get(http, "userAgent")) or _text(_get(proto, "userAgent"))
    host = _text(_get(proto, "host")).lower() or _host(_text(_get(http, "requestUrl")))
    own = _OWN_ADDRESS.get(platform, "")
    return LoggedRequest(
        at=at,
        surface=Surface(role, platform, name),
        ip=address,
        method=(_text(_get(http, "requestMethod")) or _text(_get(proto, "method"))).upper(),
        path=plain_path(target),
        status=status,
        user_agent=agent[:MAX_AGENT],
        country=_text(_get(info, "regionCode")),
        network=_network(number),
        blocked=denied,
        tags=request_tags(target),
        policy=_text(_get(policy, "name")) or _text(_get(trial, "name")),
        direct=own != "" and host.endswith(own),
        caller=_caller(platform, address, agent),
        turned_away=_get(extra, "statusDetails") == _SIGN_IN,
        preview=_rule(_get(trial, "priority")) if would_deny else "",
    )


def parse_requests(items: Sequence[dict]) -> list[LoggedRequest]:
    found = (_request(item) for item in items if isinstance(item, dict))
    return [request for request in found if request is not None]


def _login(item: dict) -> FailedLogin | None:
    at = parse_timestamp(item.get("timestamp"))
    text = item.get("textPayload")
    if at is None or not isinstance(text, str):
        return None
    database = _text(_get(item, "resource", "labels", "database_id")).rpartition(":")[2]
    mysql = _MYSQL_DENIED.search(text)
    if mysql:
        return FailedLogin(at, database, mysql.group(1), mysql.group(2))
    postgres = _POSTGRES_DENIED.search(text)
    if postgres:
        return FailedLogin(at, database, postgres.group(1))
    return None


def parse_logins(items: Sequence[dict]) -> list[FailedLogin]:
    found = (_login(item) for item in items if isinstance(item, dict))
    return [login for login in found if login is not None]
