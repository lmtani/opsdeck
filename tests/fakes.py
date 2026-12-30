"""In-memory fakes of the domain ports and builders of GitHub events.

Service and API tests use these instead of MySQL, subprocess, Cloud Logging or
HTTP. Each fake records what it was asked, so tests can assert on it.
"""

from opsdeck.domain.alerts import AlertPolicy, AlertProvider, Incident, Incidents, Severity
from opsdeck.domain.common import parse_timestamp
from opsdeck.domain.deploys import Deploy, DeployFeed, DeployTarget
from opsdeck.domain.errors import ExternalServiceError, GithubNotFoundError, ValidationError
from opsdeck.domain.github import (
    ActivitySnapshot,
    CodeCommentDetails,
    ContributionsSnapshot,
    EventKind,
    EventSource,
    EventSubject,
    GithubEvent,
    GithubEventBatch,
    GithubFeed,
    GithubFeedRepository,
    GithubProvider,
    PullDetails,
    PushDetails,
    ReviewDetails,
    ReviewState,
    SubjectType,
    WipItem,
    WipKind,
    WipSnapshot,
)
from opsdeck.domain.links import ImageStore, Link, LinkRepository
from opsdeck.domain.logs import LogCount, LogEntry, LogFilter, LogFilterRepository, LogProvider, LogQuery
from opsdeck.domain.settings import AppSettings, SettingsRepository
from opsdeck.domain.shield import (
    DataRead,
    DirectSample,
    Door,
    LoggedRequest,
    Measure,
    Policy,
    ReadLog,
    ReadSample,
    RefusedSample,
    RequestSample,
    RouteMap,
    SecurityChange,
    ShieldProvider,
    Stores,
    Surface,
    SurfaceRole,
    SurfaceTraffic,
)
from opsdeck.domain.shield_exposure import Baseline, BaselineRepository
from opsdeck.domain.shield_rules import outcome
from opsdeck.domain.sources import Source, SourceCheck, SourceRepository
from opsdeck.domain.updates import Release, ReleaseFeed


def ts(text: str):
    """Shorthand for an aware datetime in tests."""
    return parse_timestamp(text)


def wip_item(**fields) -> WipItem:
    """An open pull request by bob unless `fields` say otherwise."""
    values = {
        "kind": WipKind.PULL,
        "repo": "acme/core",
        "branch": "feat/it",
        "author": "bob",
        "started_at": ts("2026-12-01T10:00:00Z"),
        "last_commit_at": ts("2026-12-02T10:00:00Z"),
        "number": 7,
        "title": "Add it",
        "base": "main",
    }
    return WipItem(**(values | fields))


# ----- repositories --------------------------------------------------------


class InMemoryLinkRepository(LinkRepository):
    def __init__(self):
        self.items: dict[str, Link] = {}

    def list_all(self):
        return list(self.items.values())

    def get(self, link_id):
        return self.items.get(link_id)

    def save(self, link):
        self.items[link.id] = link

    def delete(self, link_id):
        return self.items.pop(link_id, None) is not None


class InMemoryFilterRepository(LogFilterRepository):
    def __init__(self, items: list[LogFilter] | None = None):
        self.items = {item.id: item for item in items or []}

    def list_all(self):
        return list(self.items.values())

    def get(self, filter_id):
        return self.items.get(filter_id)

    def save(self, log_filter):
        self.items[log_filter.id] = log_filter

    def delete(self, filter_id):
        return self.items.pop(filter_id, None) is not None


class InMemorySourceRepository(SourceRepository):
    def __init__(self, items: list[Source] | None = None):
        self.items = {item.id: item for item in items or []}

    def list_all(self):
        return list(self.items.values())

    def get(self, source_id):
        return self.items.get(source_id)

    def save(self, source):
        self.items[source.id] = source

    def delete(self, source_id):
        return self.items.pop(source_id, None) is not None


def gcp_source(project: str = "proj-x", name: str | None = None, id_: str | None = None) -> Source:
    source = Source.new(name=name or project, kind="gcp", config={"project": project})
    if id_:
        source.id = id_
    return source


class FakeDeployFeed(DeployFeed):
    """Targets: one per entry whose resource is 'svc', named by its 'name'
    label. Deploys: the stored ones of the window's targets inside it."""

    def __init__(self, deploys: list[Deploy] | None = None, error: Exception | None = None):
        self.items = deploys or []
        self.error = error
        self.windows: list = []

    def targets(self, entries):
        names = dict.fromkeys(e.resource_labels.get("name") for e in entries if e.resource_type == "svc")
        return [DeployTarget("cloud_run", name) for name in names if name]

    def deploys(self, source, window):
        self.windows.append(window)
        if self.error:
            raise self.error
        inside = [d for d in self.items if d.target in window.targets and window.start <= d.at < window.end]
        return sorted(inside, key=lambda d: d.at, reverse=True)


def traffic_of(
    name="api", usual=None, role=SurfaceRole.SERVICE, platform="cloud_run", scope="", ages=None, **series
):
    """A surface's traffic from keyword measures: traffic_of(ok=[5, 5],
    client_error=[0, 40], usual={"client_error": [2, 3, 1]}). The seasons are
    1, 2, 3… seasons ago unless `ages` says otherwise."""
    history = {
        Measure(measure): tuple(float(value) for value in values) for measure, values in (usual or {}).items()
    }
    if ages is None:
        ages = range(1, max((len(values) for values in history.values()), default=0) + 1)
    return SurfaceTraffic(
        Surface(role, platform, name, scope),
        {Measure(measure): tuple(float(value) for value in values) for measure, values in series.items()},
        history,
        tuple(ages),
    )


class FakeShieldProvider(ShieldProvider):
    """Answers the stored surfaces, changes, refused requests and the requests
    of an address, recording the frames and intervals it was asked for."""

    def __init__(self):
        self.surfaces: list[SurfaceTraffic] = []
        self.change_log: list[SecurityChange] = []
        self.failed: list[LoggedRequest] = []
        self.sent: list[LoggedRequest] = []  # every request, for requests_from and requests_of
        self.door_of: dict[str, Door] = {}  # by service name
        self.asked_doors: list = []
        self.asked_routes: list = []
        self.route_map = RouteMap()
        self.policy_of: dict[str, Policy] = {}  # by policy name; any other could not be read
        self.asked_policies: list = []
        self.store_list = Stores()
        self.asked_stores: list = []
        self.data_reads: list[DataRead] = []
        self.read_log = ReadLog(True)
        self.reads_problem = ""
        self.asked_reads: list = []  # (start, end, readers, keys)
        self.capped = False
        self.error: Exception | None = None
        self.frames: list = []
        self.intervals: list = []
        self.untold: set[str] = set()  # names of surfaces whose logs cannot be told apart
        self.asked_urls: list = []  # (surface name, measure, start, end)
        self.check_result = SourceCheck(ok=True)
        self.checked: list[Source] = []
        self.evidence_for = None  # (source, policy, incident) -> LogEvidence | None
        self.evidence_error: Exception | None = None
        self.asked_evidence: list = []  # (source id, policy id, incident id)

    def check(self, source):
        self.checked.append(source)
        if self.error:
            raise self.error
        return self.check_result

    def traffic(self, source, frame):
        self.frames.append((source.id, frame))
        if self.error:
            raise self.error
        return list(self.surfaces)

    def changes(self, source, start, end):
        self.intervals.append(("changes", start, end))
        if self.error:
            raise self.error
        return [change for change in self.change_log if start <= change.at < end]

    def refused(self, source, start, end, limit):
        self.intervals.append(("refused", start, end, limit))
        if self.error:
            raise self.error
        return RefusedSample(requests=tuple(self.failed), capped=self.capped)

    def requests_from(self, source, address, start, end, limit):
        self.intervals.append(("address", source.id, address, start, end, limit))
        if self.error:
            raise self.error
        return RequestSample(tuple(item for item in self.sent if item.ip == address), self.capped)

    def requests_of(self, source, surface, measure, start, end, limit):
        self.intervals.append(("surface", surface, measure, start, end, limit))
        if self.error:
            raise self.error
        found = [
            item
            for item in self.sent
            if item.surface == surface and (measure is None or outcome(item) is measure)
        ]
        return RequestSample(tuple(found), self.capped)

    def requests_url(self, source, surface, measure, start, end):
        self.asked_urls.append((surface.name, measure, start, end))
        if surface.name in self.untold:
            raise ValidationError(f"'{surface.name}' cannot be told apart in the logs")
        return f"https://console.example/{source.config['project']}/{surface.name}/{measure or 'all'}"

    def doors(self, source, surfaces):
        self.asked_doors.append((source.id, tuple(surfaces)))
        if self.error:
            raise self.error
        return [self.door_of.get(surface.name, Door(surface)) for surface in surfaces]

    def policies(self, source, surfaces):
        self.asked_policies.append((source.id, tuple(surfaces)))
        return [
            self.policy_of.get(surface.name, Policy(surface, problem="It could not be read."))
            for surface in surfaces
        ]

    def stores(self, source):
        self.asked_stores.append(source.id)
        return self.store_list

    def reads(self, source, start, end, limit, readers=(), keys=()):
        """Like the real one: the newest `limit` reads, and the newest
        `limit` of readers or keys not named (everyone, when none is)."""
        self.asked_reads.append((start, end, set(readers), set(keys)))
        if self.reads_problem:
            return ReadSample(log=self.read_log, problem=self.reads_problem)
        inside = sorted(
            (read for read in self.data_reads if start <= read.at < end), key=lambda read: read.at
        )
        inside.reverse()
        known = {name for name in readers if name}
        strangers = [
            read
            for read in inside
            if not known or read.reader not in known or (read.key and read.key not in keys)
        ]
        return ReadSample(
            reads=tuple(inside[:limit]),
            capped=len(inside) >= limit,
            strangers=tuple(strangers[:limit]),
            strangers_capped=len(strangers) >= limit,
            log=self.read_log,
        )

    def routes(self, source, surfaces):
        self.asked_routes.append((source.id, tuple(surfaces)))
        if self.error:
            raise self.error
        return self.route_map

    def direct(self, source, start, end, limit):
        self.intervals.append(("direct", start, end, limit))
        if self.error:
            raise self.error
        found = [item for item in self.sent if item.direct]
        return DirectSample(
            requests=tuple(item for item in found if not item.caller),
            capped=self.capped,
            calls=tuple(item for item in found if item.caller),
        )

    def block_command(self, source, address, policy):
        return f"block {address} in {policy} of {source.config['project']}"


def incident_of(
    id_: str,
    opened: str,
    closed: str | None = None,
    policy: str = "errors",
    severity: Severity = Severity.NONE,
    **extra,
) -> Incident:
    """An incident of the policy `policy` (its id and its name), over [opened, closed)."""
    return Incident(
        id=id_,
        policy_id=f"policies/{policy}",
        policy=policy,
        opened_at=ts(opened),
        closed_at=ts(closed) if closed else None,
        severity=severity,
        **extra,
    )


class FakeAlertProvider(AlertProvider):
    """Answers the stored incidents and policies, recording what it was asked.
    Like the real one, it leaves out what closed before `since`."""

    def __init__(self):
        self.found: list[Incident] = []
        self.capped = False
        self.policy_list: list[AlertPolicy] = []
        self.error: Exception | None = None
        self.policies_error: Exception | None = None
        self.asked: list = []  # (source id, since, limit)
        self.asked_policies: list[str] = []
        self.check_result = SourceCheck(ok=True)
        self.checked: list[Source] = []
        self.evidence_for = None  # (source, policy, incident) -> LogEvidence | None
        self.evidence_error: Exception | None = None
        self.asked_evidence: list = []  # (source id, policy id, incident id)

    def check(self, source):
        self.checked.append(source)
        if self.error:
            raise self.error
        return self.check_result

    def incidents(self, source, since, limit):
        self.asked.append((source.id, since, limit))
        if self.error:
            raise self.error
        kept = [item for item in self.found if item.closed_at is None or item.closed_at >= since]
        return Incidents(tuple(kept[:limit]), capped=self.capped)

    def policies(self, source):
        self.asked_policies.append(source.id)
        if self.policies_error:
            raise self.policies_error
        return list(self.policy_list)

    def guide(self, policy, incident):
        return policy.guide.replace("{subject}", incident.subject)

    def evidence(self, source, policy, incident):
        """What `evidence_for` answers, a function of the three; None for none."""
        self.asked_evidence.append((source.id, policy.id if policy else None, incident.id))
        if self.evidence_error:
            raise self.evidence_error
        return self.evidence_for(source, policy, incident) if self.evidence_for else None


class FakeLogProvider(LogProvider):
    def __init__(
        self, entries: list[LogEntry] | None = None, error: Exception | None = None, available: bool = True
    ):
        self.entries = (
            entries
            if entries is not None
            else [LogEntry(timestamp="2026-01-01T00:00:00Z", severity="ERROR", summary="boom")]
        )
        self.error = error
        self.available = available
        self.last_query: LogQuery | None = None
        self.last_source: Source | None = None
        self.count_calls: list[tuple] = []
        self.check_result = SourceCheck(ok=True)
        self.checked: list[Source] = []

    def is_available(self):
        return self.available

    def check(self, source):
        self.checked.append(source)
        return self.check_result

    def expression(self, query):
        # the refinements spelled plainly, enough to see them ANDed on
        clauses = [
            f"{'.'.join(item.path)}{'!=' if item.negate else '='}{item.value}" for item in query.refinements
        ]
        return " AND ".join(filter(None, [query.expression, *clauses]))

    def query(self, source, query):
        self.last_source, self.last_query = source, query
        if self.error:
            raise self.error
        return list(self.entries)

    def count(self, source, query, start, end, cap):
        """Counts its own entries with a timestamp in [start, end), like a
        backend that reads them; every call is recorded."""
        self.count_calls.append((source.id, query.expression, start, end))
        if self.error:
            raise self.error
        inside = [e.severity for e in self.entries if start <= parse_timestamp(e.timestamp) < end]
        return LogCount.of(inside[:cap], capped=len(inside) >= cap)

    def describe(self, source, query):
        return f"fake --project={source.config['project']}"

    def console_url(self, source, query):
        return f"https://console.example/{source.config['project']}"


class InMemoryBaselineRepository(BaselineRepository):
    def __init__(self):
        self.items: dict[tuple[str, str], Baseline] = {}

    def of_source(self, source_id):
        return [item for (owner, _), item in self.items.items() if owner == source_id]

    def save(self, baselines):
        for baseline in baselines:
            self.items[(baseline.source_id, baseline.key)] = baseline

    def delete(self, source_id, keys):
        for key in keys:
            self.items.pop((source_id, key), None)

    def keep_sources(self, source_ids):
        self.items = {key: item for key, item in self.items.items() if key[0] in source_ids}


class InMemorySettingsRepository(SettingsRepository):
    def __init__(self, settings: AppSettings | None = None):
        self.settings = settings or AppSettings()

    def load(self):
        return AppSettings(**vars(self.settings))

    def save(self, settings):
        self.settings = AppSettings(**vars(settings))


class FakeImageStore(ImageStore):
    def __init__(self):
        self.saved: list[tuple[bytes, str]] = []

    def save(self, content, extension):
        self.saved.append((content, extension))
        return f"/images/{len(self.saved)}.{extension}"

    def load(self, url):
        for index, (content, extension) in enumerate(self.saved, start=1):
            if url == f"/images/{index}.{extension}":
                return content, extension
        return None


# ----- GitHub --------------------------------------------------------------


def make_event(id_, kind="push", repo="acme/core", actor="bob", at="2026-10-22T10:00:00Z", **extra):
    values = dict(
        id=str(id_),
        kind=EventKind(kind),
        type="",
        repo=repo,
        actor=actor,
        created_at=parse_timestamp(at),
        summary=kind,
    )
    values.update(extra)
    return GithubEvent(**values)


def make_push(id_, at, actor="bob", ref="main", before="b", head="h", repo="acme/core"):
    return make_event(
        id_,
        "push",
        repo=repo,
        actor=actor,
        at=at,
        ref=ref,
        type="PushEvent",
        details=PushDetails(before=before, head=head, heads=(head,)),
    )


def make_code_comment(id_, at, number=13, actor="bob"):
    return make_event(
        id_,
        "comment",
        actor=actor,
        at=at,
        number=number,
        type="PullRequestReviewCommentEvent",
        url=f"https://x/{id_}",
        body=f"c{id_}",
        is_pull=True,
        details=CodeCommentDetails(path=f"f{id_}.py"),
        subject=EventSubject(SubjectType.REVIEW_COMMENT, "acme/core", item_id=int(id_) + 1),
    )


def make_batch(times, truncated=True):
    return GithubEventBatch([make_event(i, at=at) for i, at in enumerate(times)], truncated)


def make_pr_action(id_, action, actor="carol", at="2026-10-23T12:12:17Z", number=112, source=""):
    return make_event(
        id_,
        "pr",
        type="PullRequestEvent",
        action=action,
        actor=actor,
        at=at,
        number=number,
        repo="acme/dockerfiles",
        is_pull=True,
        details=PullDetails(),
        source=EventSource(source) if source else EventSource.EVENTS,
    )


def make_review(id_, state, actor="carol", at="2026-10-23T12:12:06Z", source=""):
    return make_event(
        id_,
        "review",
        type="PullRequestReviewEvent",
        action="created",
        actor=actor,
        at=at,
        number=112,
        repo="acme/dockerfiles",
        is_pull=True,
        details=ReviewDetails(state=ReviewState(state)),
        source=EventSource(source) if source else EventSource.EVENTS,
    )


class InMemoryFeedRepository(GithubFeedRepository):
    def __init__(self):
        self.items: dict[str, GithubFeed] = {}

    def list_all(self):
        return list(self.items.values())

    def get(self, feed_id):
        return self.items.get(feed_id)

    def save(self, feed):
        self.items[feed.id] = feed

    def delete(self, feed_id):
        return self.items.pop(feed_id, None) is not None


class FakeGithubProvider(GithubProvider):
    """Builds snapshots from plain dicts. Mirrors the adapter's policy for a
    repo that fails (a warning, unless every repo failed) so service tests
    can exercise the warnings path."""

    def __init__(self):
        self.org = {}  # org -> events
        self.repos = {}  # (org, repo) -> events | Exception
        self.truncated = set()  # org names / (org, repo) cut by the page limit
        self.searched = []  # near-real-time PR events, or an Exception
        self.activity_calls = []  # (spec, realtime_since)
        self.quota = None
        self.prs = {}
        self.pr_calls = []
        self.contexts = {}  # EventSubject -> EventContext | Exception
        self.contributed = []  # Contribution list, or an Exception
        self.contribution_warnings = []
        self.contribution_calls = []  # (spec, since)
        self.wip = []  # WipItem list, or an Exception
        self.wip_warnings = []
        self.wip_calls = []  # (spec, since)

    def activity(self, spec, realtime_since):
        self.activity_calls.append((spec, realtime_since))
        warnings = []
        if not spec.repos:
            events = [GithubEvent(**vars(e)) for e in self.org.get(spec.org, [])]
            batches = [GithubEventBatch(events, spec.org in self.truncated)]
        else:
            batches, errors = [], []
            for repo in spec.repos:
                value = self.repos.get((spec.org, repo), [])
                if isinstance(value, GithubNotFoundError):
                    errors.append(f"{spec.org}/{repo} does not exist or the token cannot see it.")
                    value = []
                elif isinstance(value, Exception):
                    errors.append(value)
                    value = []
                batches.append(
                    GithubEventBatch(
                        [GithubEvent(**vars(e)) for e in value], (spec.org, repo) in self.truncated
                    )
                )
            if errors and len(errors) == len(spec.repos):
                first = errors[0]
                raise first if isinstance(first, Exception) else GithubNotFoundError(first)
            warnings += [str(error) for error in errors]
        if isinstance(self.searched, Exception):
            warnings.append(f"Real-time PR search unavailable: {self.searched}")
            realtime = []
        else:
            realtime = [GithubEvent(**vars(e)) for e in self.searched]
        return ActivitySnapshot(
            viewer="alice", batches=batches, realtime=realtime, warnings=warnings, quota=self.quota
        )

    def contributions(self, spec, since):
        self.contribution_calls.append((spec, since))
        if isinstance(self.contributed, Exception):
            raise self.contributed
        return ContributionsSnapshot(
            viewer="alice",
            contributions=list(self.contributed),
            warnings=list(self.contribution_warnings),
            quota=self.quota,
        )

    def work_in_progress(self, spec, since):
        self.wip_calls.append((spec, since))
        if isinstance(self.wip, Exception):
            raise self.wip
        return WipSnapshot(
            viewer="alice", items=list(self.wip), warnings=list(self.wip_warnings), quota=self.quota
        )

    def org_repos(self, org):
        return []

    def pull_requests(self, refs):
        self.pr_calls.append(list(refs))
        return {ref: self.prs[ref] for ref in refs if ref in self.prs}

    def event_context(self, subject):
        value = self.contexts.get(subject, GithubNotFoundError(f"Not found on GitHub: {subject}"))
        if isinstance(value, Exception):
            raise value
        return value


class FakeReleaseFeed(ReleaseFeed):
    """Answers `release` (None = no release yet) or raises `error`; counts reads."""

    def __init__(self, release: Release | None = None):
        self.release = release
        self.error: ExternalServiceError | None = None
        self.reads = 0

    def latest(self) -> Release | None:
        self.reads += 1
        if self.error:
            raise self.error
        return self.release
