"""Who reads the files of a project's Cloud Storage buckets, from its Data
Access audit log, and whether that log is written at all. Pure functions.

Cloud Storage writes a Data Access entry per object read or listing only when
the project (or a folder or the organization above it) turns on Data Read for
Cloud Storage or for all services; the project's own IAM policy says whether
it does (`auditConfigs`, roles/iam.securityReviewer). Reading the entries
takes roles/logging.privateLogViewer, since Data Access logs are private.

Only object reads and listings count: the console's permission checks and
bucket metadata are how people look around, not how files leave. An entry
names the account (`principalEmail`, or `principalSubject` for a federated
identity; none when nobody signed in), the service account key it signed in
with, when one was used, and the caller's address and user agent. The
address is always the public one the request came from, so it tells little
about who is inside: the account and its keys do, and so does the project
a service account belongs to, which its address names.
"""

import re
from collections.abc import Collection, Sequence
from datetime import datetime

from opsdeck.domain.common import parse_timestamp
from opsdeck.domain.logs import TimeRange
from opsdeck.domain.shield import DataRead, ReaderKind, ReadLog
from opsdeck.infrastructure.logs.gcp.expression import range_clause, string_literal

MAX_KNOWN = 200  # readers and keys named in one filter; the others are read as strangers
MAX_AGENT = 200
METHODS = ("storage.objects.get", "storage.objects.list")
_SERVICES = ("storage.googleapis.com", "allServices")
_WHO = "protoPayload.authenticationInfo"
_FEDERATED = ("principal://", "principalSet://")
_OBJECTS = "/objects/"
# the project a service account belongs to, by its address: name@PROJECT.iam… or PROJECT@appspot…
_HOME = (
    re.compile(r"^[^@]+@([a-z][a-z0-9-]{4,28}[a-z0-9])\.iam\.gserviceaccount\.com$"),
    re.compile(r"^([a-z][a-z0-9-]{4,28}[a-z0-9])@appspot\.gserviceaccount\.com$"),
)


def reads_filter(
    project: str, start: datetime, end: datetime, readers: Collection[str] = (), keys: Collection[str] = ()
) -> str:
    """The object reads and listings of the project's buckets. With `readers`,
    only the strangers' ones: by an account not among them, with a key not
    among `keys`, or by nobody signed in."""
    log = string_literal(f"projects/{project}/logs/cloudaudit.googleapis.com%2Fdata_access")
    methods = " OR ".join(string_literal(method) for method in METHODS)
    found = (
        f'logName={log} AND resource.type="gcs_bucket" AND protoPayload.methodName=({methods})'
        f" AND {range_clause(TimeRange(start, end))}"
    )
    names = sorted(name for name in readers if name)[:MAX_KNOWN]  # nobody signed in is never known
    if not names:
        return found  # nobody is known: every reader is a stranger
    accounts = " OR ".join(string_literal(name) for name in names)
    stranger = f"NOT ({_WHO}.principalEmail=({accounts}) OR {_WHO}.principalSubject=({accounts}))"
    with_key = f"{_WHO}.serviceAccountKeyName:*"
    if keys:
        named = " OR ".join(string_literal(f"/keys/{key}") for key in sorted(keys)[:MAX_KNOWN])
        with_key += f" AND NOT {_WHO}.serviceAccountKeyName:({named})"
    return f"{found} AND ({stranger} OR ({with_key}))"


def _get(record, *path, default=None):
    for key in path:
        if not isinstance(record, dict):
            return default
        record = record.get(key)
    return default if record is None else record


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def reader_kind(reader: str) -> ReaderKind:
    if not reader:
        return ReaderKind.ANONYMOUS
    if reader.startswith(_FEDERATED):
        return ReaderKind.FEDERATED
    if reader.endswith(".gserviceaccount.com"):
        return ReaderKind.SERVICE
    return ReaderKind.PERSON


def home(reader: str) -> str:
    """The project a service account belongs to, when its address names
    one; "" for anyone else, and for the accounts Google keeps per project
    number (the default compute account, the service agents)."""
    for pattern in _HOME:
        found = pattern.match(reader)
        if found:
            return found.group(1)
    return ""


def _read(item: dict) -> DataRead | None:
    at = parse_timestamp(item.get("timestamp"))
    proto = item.get("protoPayload")
    bucket = _text(_get(item, "resource", "labels", "bucket_name"))
    if at is None or not isinstance(proto, dict) or not bucket:
        return None
    who = _get(proto, "authenticationInfo", default={})
    reader = _text(_get(who, "principalEmail")) or _text(_get(who, "principalSubject"))
    key = _text(_get(who, "serviceAccountKeyName")).rpartition("/keys/")[2]
    resource = _text(_get(proto, "resourceName"))
    code = _get(proto, "status", "code", default=0)
    return DataRead(
        at=at,
        store=bucket,
        reader=reader,
        kind=reader_kind(reader),
        answered=code == 0,
        key=key,
        address=_text(_get(proto, "requestMetadata", "callerIp")),
        item=resource.partition(_OBJECTS)[2] if _OBJECTS in resource else "",
        agent=_text(_get(proto, "requestMetadata", "callerSuppliedUserAgent"))[:MAX_AGENT],
        id=_text(item.get("insertId")),
        home=home(reader),
    )


def parse_reads(items: Sequence[dict]) -> list[DataRead]:
    found = (_read(item) for item in items if isinstance(item, dict))
    return [read for read in found if read is not None]


def audit_url(project: str) -> str:
    """Where the project's Data Access audit logs are turned on."""
    return f"https://console.cloud.google.com/iam-admin/audit?project={project}"


def read_log(project: str, policy: dict | None, found: bool, problem: str = "") -> ReadLog:
    """Whether the project logs who reads its objects, from its IAM policy's
    audit configs; `found` says some reads were read anyway, which a folder
    or the organization turning the log on would explain."""
    exempted: set[str] = set()
    on = False
    for config in _get(policy, "auditConfigs", default=[]):
        if not isinstance(config, dict) or config.get("service") not in _SERVICES:
            continue
        for item in config.get("auditLogConfigs") or ():
            if isinstance(item, dict) and item.get("logType") == "DATA_READ":
                on = True
                exempted.update(_text(member) for member in item.get("exemptedMembers") or ())
    exempt = tuple(sorted(member for member in exempted if member))
    url = audit_url(project)
    if on or found:
        return ReadLog(True, url=url, exempted=exempt)
    if policy is None:
        return ReadLog(None, f"Whether reads are logged could not be told: {problem}", url)
    return ReadLog(
        False,
        "Reads of Cloud Storage are not logged in this project: turn on Data Read for Cloud Storage"
        " in its Data Access audit logs (they are billed by volume). A folder or the organization"
        " may turn them on too, in which case nobody read anything.",
        url,
    )
