"""Pydantic request/response models for the HTTP API.

The *Out models are the response contract: they read the entity's
attributes by name (from_attributes), so a field is only sent when it is
declared here, and the models with a shape of their own (events, activity,
contributions, work in progress) are built explicitly.
"""

from collections.abc import Sequence
from dataclasses import asdict
from datetime import date, datetime, timedelta
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from opsdeck.application.alerts import AlertsOverview, IncidentLogs, IncidentReport
from opsdeck.application.sharing import Bundle, ImportAction, ImportStatus, ItemType
from opsdeck.application.shield import AddressReport
from opsdeck.domain.alerts import (
    AlertPolicy,
    AlertWindow,
    Combiner,
    Condition,
    ConditionKind,
    LogsRelation,
    Severity,
)
from opsdeck.domain.alerts_rules import PolicyActivity
from opsdeck.domain.deploys import DeployKind, DeployPlatform, DeployTarget
from opsdeck.domain.errors import ValidationError
from opsdeck.domain.github import (
    CheckState,
    ContributionKind,
    EventKind,
    EventSource,
    GithubActivity,
    GithubContributions,
    GithubEvent,
    GithubWip,
    ItemState,
    ReviewState,
    SubjectType,
    WipKind,
    WipStage,
)
from opsdeck.domain.logs import Freshness, Refinement, SeverityBand, TimeRange
from opsdeck.domain.settings import EVERY_CHOICES
from opsdeck.domain.shield import (
    Access,
    ChangeKind,
    Judgement,
    Level,
    Measure,
    Reach,
    ReaderKind,
    RuleAction,
    ShieldOverview,
    ShieldWindow,
    SignalKind,
    SurfaceRole,
    SurfaceTraffic,
    Verdict,
)
from opsdeck.domain.shield_exposure import EntranceKind, Shift
from opsdeck.domain.shield_rules import AddressTrail, Pattern
from opsdeck.domain.sources import Feature, SourceKind


class LinkIn(BaseModel):
    title: str = Field(min_length=1)
    url: str = ""
    description: str = ""
    image_url: str = ""
    category: str = ""
    accent: str = Field(default="", max_length=24)


class LinkOut(LinkIn):
    model_config = ConfigDict(from_attributes=True)

    id: str
    position: int = 0
    created_at: datetime


class ReorderIn(BaseModel):
    ids: list[str]


class SourceUpdate(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    config: dict[str, str] = Field(default_factory=dict)  # per kind; gcp: {"project": ...}
    off: list[Feature] | None = None  # the features that leave it out; None keeps them


class SourceIn(SourceUpdate):
    kind: SourceKind = SourceKind.GCP
    off: list[Feature] = Field(default_factory=list)


class SourceCheckIn(BaseModel):
    kind: SourceKind = SourceKind.GCP
    config: dict[str, str] = Field(default_factory=dict)
    off: list[Feature] = Field(default_factory=list)  # features not to ask


class FeatureCheckOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    feature: Feature
    ok: bool
    message: str = ""  # why not, or what looks off when it can be read
    notes: list[str] = []  # the parts of it that could not be read, and what to grant


class SourceCheckOut(BaseModel):
    """Whether a source can be read, one answer per feature that reads it."""

    model_config = ConfigDict(from_attributes=True)

    ok: bool
    checks: list[FeatureCheckOut]


class SourceOut(SourceIn):
    model_config = ConfigDict(from_attributes=True)

    id: str
    created_at: datetime


class LogFilterIn(BaseModel):
    name: str = Field(min_length=1)
    source_id: str = Field(min_length=1)
    expression: str = ""
    freshness: Freshness = Freshness.H1
    limit: int = Field(default=50, ge=1, le=500)
    description: str = ""
    line_format: str = Field(default="", max_length=240)


class LogFilterOut(LogFilterIn):
    model_config = ConfigDict(from_attributes=True)

    id: str
    watch: bool = False
    last_seen_at: datetime | None = None
    position: int = 0
    created_at: datetime


class WatchIn(BaseModel):
    watch: bool


class LogWatchOut(BaseModel):
    """New entries of a watched filter since it was last opened, per severity
    band, with a timestamp in [since, until). `capped`: a lower bound."""

    filter_id: str
    since: datetime
    until: datetime
    error: int
    warning: int
    info: int
    other: int
    total: int
    capped: bool
    problem: str = ""


class RefinementIn(BaseModel):
    """`path` (the field's segments in the entry record) = or != `value`."""

    path: list[str] = Field(min_length=1, max_length=8)
    value: bool | int | float | str
    negate: bool = False

    def to_refinement(self) -> Refinement:
        return Refinement(path=tuple(self.path), value=self.value, negate=self.negate)


class SavedQueryIn(BaseModel):
    """Refinements ANDed onto a saved filter for one run (not saved). `since`
    and `until` (both or neither) replace its window with [since, until);
    `bands` keeps only those severity bands."""

    refinements: list[RefinementIn] = Field(default_factory=list, max_length=20)
    since: datetime | None = None
    until: datetime | None = None
    bands: list[SeverityBand] = Field(default_factory=list, max_length=4)

    def time_range(self) -> TimeRange | None:
        if self.since is None and self.until is None:
            return None
        if self.since is None or self.until is None:
            raise ValidationError("Give both since and until, or neither")
        return TimeRange(self.since, self.until)


class SeenIn(BaseModel):
    """Entries up to `seen_at` were seen; none = up to now."""

    seen_at: datetime | None = None


class LogQueryIn(SavedQueryIn):
    """An ad-hoc query on a source; saved filters run through POST
    /api/filters/{id}/query. Like theirs, its `since` and `until` replace the
    freshness and its `bands` keep only those severity bands."""

    source_id: str = Field(min_length=1)
    expression: str = ""
    freshness: Freshness = Freshness.H1
    limit: int = Field(default=50, ge=1, le=500)


class LogEntryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    timestamp: str
    severity: str
    summary: str
    resource_type: str = ""
    resource_labels: dict = {}
    payload: dict | str | None = None
    log_name: str = ""
    insert_id: str = ""
    trace: str = ""
    span_id: str = ""
    operation_id: str = ""
    fields: dict = {}


class DeployTargetModel(BaseModel):
    """A deployable thing: a Cloud Run service or job, an App Engine service."""

    model_config = ConfigDict(from_attributes=True)

    platform: DeployPlatform
    name: str = Field(min_length=1, max_length=100)

    def to_target(self) -> DeployTarget:
        return DeployTarget(self.platform, self.name)


class LogQueryOut(BaseModel):
    source_id: str
    expression: str  # what ran, refinements included, in the source's language
    command: str
    console_url: str = ""
    entries: list[LogEntryOut]
    deploy_targets: list[DeployTargetModel] = []  # what the entries came from, for POST /api/deploys


class DeploysIn(BaseModel):
    """The deploys of some targets of a source over [start, end)."""

    source_id: str = Field(min_length=1)
    targets: list[DeployTargetModel] = Field(default_factory=list, max_length=20)
    start: datetime
    end: datetime


class TrafficShareOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    target: str  # the revision or version; "" = the latest revision
    percent: int


class DeployOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    target: DeployTargetModel
    at: datetime
    kind: DeployKind
    revision: str = ""
    image: str = ""
    actor: str = ""
    failed: bool = False
    message: str = ""
    traffic: list[TrafficShareOut] = []
    live: bool = True


def _every_choices() -> dict[str, list[int]]:
    return {name: list(choices) for name, choices in EVERY_CHOICES.items()}


class SettingsModel(BaseModel):
    """The preferences, plus the intervals each `*_every` may take (seconds)."""

    model_config = ConfigDict(from_attributes=True)

    theme: str = "midnight"
    polling: bool = True
    logs_every: int = 120
    github_every: int = 300
    feed_refresh_every: int = 60
    shield_every: int = 300
    alerts_every: int = 120
    every_choices: dict[str, list[int]] = Field(default_factory=_every_choices)


class SettingsUpdate(BaseModel):
    """A partial update: fields left out keep their saved value."""

    theme: str | None = None
    polling: bool | None = None
    logs_every: int | None = None
    github_every: int | None = None
    feed_refresh_every: int | None = None
    shield_every: int | None = None
    alerts_every: int | None = None


class ImageOut(BaseModel):
    url: str


class HealthOut(BaseModel):
    status: str = "ok"
    logs: bool | None  # every kind of source in use can be queried; None without sources
    github: bool = False  # GitHub credentials are configured


class VersionOut(BaseModel):
    current: str
    latest: str | None  # the newest release; None when unknown or turned off
    newer: bool  # latest is newer than current
    url: str | None  # its release notes
    published_at: datetime | None
    service: bool = False  # runs as a service: restart it after upgrading


class GithubFeedIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    org: str = Field(min_length=1, max_length=39)
    repos: list[str] = Field(default_factory=list, max_length=40)
    event_kinds: list[EventKind] = Field(default_factory=list)
    hide_own: bool = False
    hide_bots: bool = True
    description: str = Field(default="", max_length=160)


class GithubFeedOut(GithubFeedIn):
    model_config = ConfigDict(from_attributes=True)

    id: str
    last_seen_at: datetime | None = None
    position: int = 0
    created_at: datetime


class GithubSeenIn(BaseModel):
    seen_at: datetime | None = None  # None (or "") = now

    @field_validator("seen_at", mode="before")
    @classmethod
    def _empty_is_none(cls, value):
        return None if value == "" else value


class GithubQueryIn(BaseModel):
    """An ad-hoc feed; saved feeds run through POST /api/github/feeds/{id}/query."""

    org: str = Field(min_length=1)
    repos: list[str] = Field(default_factory=list, max_length=40)
    event_kinds: list[EventKind] = Field(default_factory=list)
    hide_own: bool = False
    hide_bots: bool = True


class GithubTokenOut(BaseModel):
    """What the configured GitHub token can do; problems are user-facing advice."""

    model_config = ConfigDict(from_attributes=True)

    kind: str
    login: str = ""
    scopes: list[str] | None = None
    usable: bool
    problems: list[str] = []
    notes: list[str] = []


class FeedSpecOut(BaseModel):
    """A feed specification as the server normalizes it."""

    model_config = ConfigDict(from_attributes=True)

    org: str
    repos: list[str] = []
    event_kinds: list[EventKind] = []
    hide_own: bool = False
    hide_bots: bool = True


class EventSubjectModel(BaseModel):
    """What an event is about: the frontend sends it back as is to read the
    event's full context (POST /api/github/events/context)."""

    model_config = ConfigDict(from_attributes=True)

    type: SubjectType
    repo: str
    number: int = 0
    item_id: int = 0


class ThreadCommentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    author: str
    author_avatar: str = ""
    created_at: datetime | None = None
    body_html: str = ""  # sanitized server-side
    url: str = ""
    path: str = ""
    line: int | None = None
    diff_hunk: str = ""


class LabelOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    name: str
    color: str = ""  # six hex digits or empty: safe to use in a style


class ReviewerOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    login: str
    state: ReviewState | None = None  # None: review requested, not given yet


class PullStatsOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    additions: int = 0
    deletions: int = 0
    changed_files: int = 0
    commits: int = 0
    head_ref: str = ""
    base_ref: str = ""
    labels: list[LabelOut] = []
    reviewers: list[ReviewerOut] = []


class EventContextOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    subject: EventSubjectModel
    url: str = ""
    author: str = ""
    author_avatar: str = ""
    created_at: datetime | None = None
    title: str = ""
    state: ItemState | None = None
    review_state: ReviewState | None = None
    body_html: str = ""  # sanitized server-side: safe to set as innerHTML
    path: str = ""
    line: int | None = None
    diff_hunk: str = ""
    thread: list[ThreadCommentOut] = []
    pull: PullStatsOut | None = None


class GithubEventOut(BaseModel):
    id: str
    kind: EventKind
    type: str
    repo: str
    actor: str
    created_at: datetime
    summary: str
    url: str = ""
    actor_avatar: str = ""
    action: str = ""
    ref: str = ""
    number: int = 0
    title: str = ""
    state: ItemState | None = None
    body: str = ""
    is_pull: bool = False
    source: EventSource = EventSource.EVENTS
    details: dict | None = None  # shape depends on the event: push, PR, review, code comment, ref
    count: int = 1
    is_new: bool = False
    subject: EventSubjectModel | None = None  # absent: nothing more to open

    @classmethod
    def from_entity(cls, event: GithubEvent) -> "GithubEventOut":
        built = ("details", "subject")
        values = {name: getattr(event, name) for name in cls.model_fields if name not in built}
        return cls(
            details=asdict(event.details) if event.details is not None else None,
            subject=EventSubjectModel.model_validate(event.subject) if event.subject else None,
            **values,
        )


class GithubActivityOut(BaseModel):
    events: list[GithubEventOut]
    viewer: str = ""
    fetched_at: datetime
    warnings: list[str] = []
    coverage_start: datetime | None = None
    rate_remaining: int | None = None
    rate_limit: int | None = None
    unseen: int = 0

    @classmethod
    def from_entity(cls, activity: GithubActivity) -> "GithubActivityOut":
        return cls(
            events=[GithubEventOut.from_entity(event) for event in activity.events],
            viewer=activity.viewer,
            fetched_at=activity.fetched_at,
            warnings=activity.warnings,
            coverage_start=activity.coverage_start,
            unseen=activity.unseen,
            rate_remaining=activity.quota.remaining if activity.quota else None,
            rate_limit=activity.quota.limit if activity.quota else None,
        )


class GithubContributionsIn(BaseModel):
    days: int = 28
    tz: str = "UTC"  # IANA name of the browser's time zone: days are local days


class ContributionDayIn(GithubContributionsIn):
    """One cell of the grid: send the same days and tz as the grid's query."""

    login: str = Field(min_length=1)
    day: date


class ContributionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    login: str
    kind: ContributionKind
    repo: str
    at: datetime
    number: int = 0
    title: str = ""
    url: str = ""
    review_state: ReviewState | None = None


class DailyContributionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    login: str
    day: date
    kind: ContributionKind
    repo: str
    count: int


class GithubContributionsOut(BaseModel):
    since: date
    until: date
    counts: list[DailyContributionOut]
    avatars: dict[str, str] = {}
    viewer: str = ""
    fetched_at: datetime
    warnings: list[str] = []
    rate_remaining: int | None = None
    rate_limit: int | None = None

    @classmethod
    def from_entity(cls, result: GithubContributions) -> "GithubContributionsOut":
        return cls(
            since=result.since,
            until=result.until,
            counts=[DailyContributionOut.model_validate(count) for count in result.counts],
            avatars=result.avatars,
            viewer=result.viewer,
            fetched_at=result.fetched_at,
            warnings=result.warnings,
            rate_remaining=result.quota.remaining if result.quota else None,
            rate_limit=result.quota.limit if result.quota else None,
        )


class GithubWipIn(BaseModel):
    days: int = 28  # branches without a pull request count when they had a commit in these days


class WipReviewOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    login: str
    state: ReviewState
    at: datetime


class WipItemOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    kind: WipKind
    repo: str
    branch: str
    author: str
    avatar: str = ""
    number: int = 0
    title: str = ""
    url: str = ""
    base: str = ""
    started_at: datetime
    last_commit_at: datetime
    stage: WipStage
    stage_since: datetime  # since when it stands where it is
    waits_on_reviewers: bool  # whose move it is: the reviewers', else the author's
    conflicting: bool = False
    checks: CheckState | None = None
    commits: list[datetime] = []  # when the newest commits were written, newest first
    commit_count: int = 0
    additions: int = 0
    deletions: int = 0
    files: int = 0
    ahead: int = 0
    behind: int = 0
    requested: list[str] = []
    reviews: list[WipReviewOut] = []


class GithubWipOut(BaseModel):
    since: datetime
    items: list[WipItemOut]
    viewer: str = ""
    fetched_at: datetime
    warnings: list[str] = []
    rate_remaining: int | None = None
    rate_limit: int | None = None

    @classmethod
    def from_entity(cls, result: GithubWip) -> "GithubWipOut":
        return cls(
            since=result.since,
            items=[WipItemOut.model_validate(item) for item in result.items],
            viewer=result.viewer,
            fetched_at=result.fetched_at,
            warnings=result.warnings,
            rate_remaining=result.quota.remaining if result.quota else None,
            rate_limit=result.quota.limit if result.quota else None,
        )


class GithubRepoOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    name: str
    full_name: str
    private: bool = False
    archived: bool = False
    description: str = ""
    pushed_at: datetime | None = None
    url: str = ""


# ----- Sharing ----------------------------------------------------------------

MAX_BUNDLE_ITEMS = 500


class BundleModel(BaseModel):
    """The export file. Items stay plain objects: each one is checked on its
    own (POST /api/share/check), so one bad item does not reject the file."""

    opsdeck: int = 0  # format version; 0 = not an OpsDeck export
    exported_at: datetime | None = None
    links: list[dict[str, Any]] = Field(default_factory=list, max_length=MAX_BUNDLE_ITEMS)
    log_filters: list[dict[str, Any]] = Field(default_factory=list, max_length=MAX_BUNDLE_ITEMS)
    github_feeds: list[dict[str, Any]] = Field(default_factory=list, max_length=MAX_BUNDLE_ITEMS)

    def to_bundle(self) -> Bundle:
        return Bundle(
            links=self.links,
            log_filters=self.log_filters,
            github_feeds=self.github_feeds,
            version=self.opsdeck,
            exported_at=self.exported_at,
        )

    @classmethod
    def from_bundle(cls, bundle: Bundle) -> "BundleModel":
        return cls(
            opsdeck=bundle.version,
            exported_at=bundle.exported_at,
            links=bundle.links,
            log_filters=bundle.log_filters,
            github_feeds=bundle.github_feeds,
        )


class BackupSummaryOut(BaseModel):
    """What a backup holds, or what restoring it wrote."""

    model_config = ConfigDict(from_attributes=True)

    created_at: datetime | None
    links: int
    sources: int
    log_filters: int
    github_feeds: int
    images: int
    command_cards: int = 0  # left out of the restore: OpsDeck no longer has command cards


class ShareExportIn(BaseModel):
    links: list[str] = Field(default_factory=list)
    filters: list[str] = Field(default_factory=list)
    feeds: list[str] = Field(default_factory=list)


class ImportCheckOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    type: ItemType
    index: int
    name: str
    detail: str
    status: ImportStatus
    error: str = ""


class ImportChoiceIn(BaseModel):
    type: ItemType
    index: int = Field(ge=0)
    action: ImportAction


class ShareImportIn(BaseModel):
    bundle: BundleModel
    choices: list[ImportChoiceIn]


class ImportedItemOut(BaseModel):
    type: ItemType
    id: str


class ImportResultOut(BaseModel):
    created: list[ImportedItemOut]
    replaced: list[ImportedItemOut]


# ----- Shield ---------------------------------------------------------------


class SurfaceOut(BaseModel):
    """One exposed thing: a service, a database, a load balancer, a policy."""

    model_config = ConfigDict(from_attributes=True)

    role: SurfaceRole
    platform: str  # the provider's name for what it runs on: cloud_run, app_engine, cloud_sql…
    name: str
    scope: str = ""  # where it lives, when not in the source's own place (another project)


class JudgementOut(BaseModel):
    """How one kind of signal was judged on a surface: why it stands out or
    stays quiet, and against what."""

    model_config = ConfigDict(from_attributes=True)

    kind: SignalKind
    verdict: Verdict
    observed: float
    history: list[float]  # what each earlier season came to, the latest first
    ages: list[int]  # how many seasons ago each was; empty = not told
    usual: float | None  # the median of the history; null = too few seasons
    reference: float | None  # the high the seasons reach as a pattern
    reference_ago: int | None  # the season that set it
    set_aside: list[int]  # the seasons above it, read as incidents
    watch_at: float | None  # what the window has to come to for each level
    alert_at: float | None
    level: Level | None


class SurfaceTrafficOut(BaseModel):
    surface: SurfaceOut
    series: dict[Measure, list[float]]  # one value per bucket, oldest first
    totals: dict[Measure, float]  # the window's total, or the peak of a level
    usual: dict[Measure, float | None]  # the median of the earlier seasons; null = too few to tell
    requests: float
    judged: list[JudgementOut] = []

    @classmethod
    def from_entity(cls, traffic: SurfaceTraffic, judged: Sequence[Judgement] = ()) -> "SurfaceTrafficOut":
        return cls(
            surface=SurfaceOut.model_validate(traffic.surface),
            series={measure: list(values) for measure, values in traffic.series.items()},
            totals={measure: traffic.total(measure) for measure in traffic.series},
            usual={measure: traffic.usually(measure) for measure in traffic.series},
            requests=traffic.requests,
            judged=[JudgementOut.model_validate(judgement) for judgement in judged],
        )


class SignalOut(BaseModel):
    """A measure far above what its surface usually sees."""

    model_config = ConfigDict(from_attributes=True)

    surface: SurfaceOut
    kind: SignalKind
    level: Level
    observed: float
    usual: float  # the median of the earlier seasons
    reference: float  # the high they reach as a pattern
    since: int | None = None  # the bucket of the window the stretch that stands out began in
    until: int | None = None  # the last bucket of that stretch
    ongoing: bool = False  # it reaches the end of the window
    logs_url: str = ""  # what the surface logged over that stretch in the provider's console


class ShieldOverviewOut(BaseModel):
    source_id: str
    window: ShieldWindow
    start: datetime
    end: datetime
    bucket_seconds: int
    season_seconds: int  # how far apart the windows it is compared with are
    surfaces: list[SurfaceTrafficOut]
    signals: list[SignalOut]
    read_at: datetime

    @classmethod
    def from_entity(cls, overview: ShieldOverview) -> "ShieldOverviewOut":
        window = overview.frame.window
        return cls(
            source_id=overview.source.id,
            window=window,
            start=overview.frame.start,
            end=overview.frame.end,
            bucket_seconds=int(window.bucket.total_seconds()),
            season_seconds=int(window.season.total_seconds()),
            surfaces=[
                SurfaceTrafficOut.from_entity(traffic, overview.judged.get(traffic.surface, ()))
                for traffic in overview.surfaces
            ],
            signals=[SignalOut.model_validate(signal) for signal in overview.signals],
            read_at=overview.read_at,
        )


class SecurityChangeOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    at: datetime
    kind: ChangeKind
    level: Level
    summary: str
    target: str = ""
    actor: str = ""
    failed: bool = False


class ChangeLogOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    start: datetime
    end: datetime
    changes: list[SecurityChangeOut]


class OffenderOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    ip: str
    count: int
    blocked: int
    turned_away: int = 0  # answered by a sign-in in front instead of the service
    tagged: int = 0  # asking for what scanners ask for
    scanner: bool = False  # most of what it sent is that
    previewed: int = 0  # a rule in preview would have denied them: they went through
    statuses: list[tuple[int, int]]  # (status, count), the most frequent first
    paths: list[tuple[str, int]]
    distinct_paths: int
    tags: list[str]
    country: str = ""
    network: str = ""
    user_agent: str = ""
    first: datetime
    last: datetime


class TargetOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    path: str
    count: int
    ips: int
    statuses: list[tuple[int, int]]
    tags: list[str]


class LoginTargetOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    database: str
    user: str = ""
    host: str = ""
    count: int
    last: datetime


class RefusedDigestOut(BaseModel):
    """The refused requests and logins of [start, end); `capped` = only the
    newest were read, back to `since`."""

    model_config = ConfigDict(from_attributes=True)

    start: datetime
    end: datetime
    total: int
    capped: bool
    since: datetime | None
    statuses: list[tuple[int, int]]
    tags: list[tuple[str, int]]
    offenders: list[OffenderOut]
    targets: list[TargetOut]
    logins: list[LoginTargetOut]
    login_total: int


class AskedOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    method: str
    path: str
    count: int
    ips: int
    statuses: list[tuple[int, int]]
    tags: list[str]
    turned_away: int = 0


class WouldDenyOut(BaseModel):
    """The requests one rule in preview would have denied; it only logs."""

    model_config = ConfigDict(from_attributes=True)

    policy: str
    rule: str
    count: int


class BreakdownOut(BaseModel):
    """A surface's requests of one kind, summed up; `capped` = only the newest
    were read, back to `since`. `pattern` says who is behind them (`callers`,
    `one_sender`, `scan`, `scanners` = some senders scan among others who do
    not, `spread`), null when there were none. `scanners` addresses were
    judged scanners one by one; they sent `scanned` requests, `scanned_passed`
    of them answered below 400 by the service itself. `turned_away` = answered
    by a sign-in in front instead of the service; `previewed` = what each
    rule in preview would have denied, and let through."""

    model_config = ConfigDict(from_attributes=True)

    start: datetime
    end: datetime
    total: int
    capped: bool
    since: datetime | None
    statuses: list[tuple[int, int]]
    tags: list[tuple[str, int]]
    asked: list[AskedOut]
    distinct_asked: int
    callers: list[tuple[str, int]]  # the platform's own machinery, by the name it gives
    outside: int  # sent by anyone else
    senders: list[OffenderOut]
    distinct_senders: int
    direct: int
    pattern: Pattern | None
    turned_away: int = 0
    scanners: int = 0
    scanned: int = 0
    scanned_passed: int = 0
    previewed: list[WouldDenyOut] = []


class SurfaceReportOut(BaseModel):
    """What is behind one surface's requests that ended as `measure` (null =
    however they ended) and where the provider's console shows them."""

    model_config = ConfigDict(from_attributes=True)

    surface: SurfaceOut
    measure: Measure | None
    breakdown: BreakdownOut
    logs_url: str = ""


class DoorOut(BaseModel):
    """How a service lets requests in; a null `access` = it could not be
    read, and `detail` says why (otherwise it names the access in the
    provider's words). `gateway` is what the gateways in front ask (null =
    unread, `gateway_detail` says why) and `guarded` whether strangers are
    turned away before the application runs, whichever way they come."""

    model_config = ConfigDict(from_attributes=True)

    surface: SurfaceOut
    access: Access | None = None
    reach: Reach | None = None
    detail: str = ""
    gateway: Access | None = None
    gateway_detail: str = ""
    guarded: bool = False
    cautions: list[str] = []


class StoreOut(BaseModel):
    """One place files are kept (a bucket): its door (`access` open = anyone
    may read it), where it is and what it holds (`size` in bytes, null =
    unknown)."""

    model_config = ConfigDict(from_attributes=True)

    door: DoorOut
    location: str = ""
    size: float | None = None


class StoresOut(BaseModel):
    """Every store of a source's place, the open ones first, then the
    largest; `problem` says why they could not be listed."""

    model_config = ConfigDict(from_attributes=True)

    stores: list[StoreOut] = []
    problem: str = ""


class RouteOut(BaseModel):
    """One way in through a gateway: the protection `policy` and the
    `sign_in` on it ("" = none), the `service` it leads to (null = not one
    of the surfaces) and the `hosts` it answers for (none = any other)."""

    model_config = ConfigDict(from_attributes=True)

    gateway: str
    name: str
    policy: str = ""
    sign_in: str = ""
    service: SurfaceOut | None = None
    hosts: list[str] = []
    scope: str = ""


class PolicyRuleOut(BaseModel):
    """One rule of a protection policy, in the provider's words; one in
    `preview` only logs what it would do."""

    model_config = ConfigDict(from_attributes=True)

    name: str
    action: RuleAction
    match: str = ""
    preview: bool = False
    detail: str = ""


class PolicyOut(BaseModel):
    """How a protection policy is set up: its rules in the order they are
    tried and what weakens it; `problem` says why it could not be read."""

    model_config = ConfigDict(from_attributes=True)

    surface: SurfaceOut
    rules: list[PolicyRuleOut] = []
    cautions: list[str] = []
    problem: str = ""


class DriftOut(BaseModel):
    """One fact of a door or route that is no longer what was accepted: a
    list fact (`networks`, `cautions`, a policy's `enforced` rules) names
    the `items` added or removed, any other its value `before` and `after`,
    "" being none."""

    model_config = ConfigDict(from_attributes=True)

    fact: str
    shift: Shift
    before: str = ""
    after: str = ""
    items: list[str] = []


class EntranceOut(BaseModel):
    """What changed: a door (`surface`), a route (`gateway` and `name`), a
    reader of the stores (`name`, "" = nobody signed in) or a whole list
    (`place`)."""

    model_config = ConfigDict(from_attributes=True)

    kind: EntranceKind
    surface: SurfaceOut | None = None
    gateway: str = ""
    name: str = ""
    scope: str = ""


class ExposureChangeOut(BaseModel):
    """A door or a route that differs from what the user last accepted,
    named by `key` when accepting it. `level`: an alert when it now stands
    open to anyone and did not, a watch for any other opening, info for the
    rest. A route may have `appeared` or be `gone`; `facts` are what it lets
    in now (what it did, when gone)."""

    model_config = ConfigDict(from_attributes=True)

    key: str
    entrance: EntranceOut
    shift: Shift
    level: Level
    noticed_at: datetime
    drifts: list[DriftOut] = []
    appeared: bool = False
    gone: bool = False
    facts: dict[str, str | list[str]] = {}


class AcceptIn(BaseModel):
    """The keys of the exposure changes to accept."""

    keys: list[str] = Field(min_length=1, max_length=500)


class ExposureOut(BaseModel):
    changes: list[ExposureChangeOut]


class EntrancesOut(BaseModel):
    """How requests get into a source: the doors of its services and the
    routes through its gateways; `unread` says why the routes of a place
    could not be read ("" is the source's own place). `policies` are the
    protection policies with their rules. `changes` are the doors, routes
    and policies that differ from what was accepted, the most urgent first."""

    model_config = ConfigDict(from_attributes=True)

    doors: list[DoorOut]
    routes: list[RouteOut]
    unread: dict[str, str] = {}
    changes: list[ExposureChangeOut] = []
    policies: list[PolicyOut] = []


class ReaderOut(BaseModel):
    """One reader of the stores' files ("" = nobody signed in): reads
    `answered` and `refused`, distinct `items` read, the stores and folders
    it read most, the keys it signed in with, where from and with what, and
    the `home` its account belongs to ("" = unknown)."""

    model_config = ConfigDict(from_attributes=True)

    name: str
    kind: ReaderKind
    answered: int
    refused: int
    items: int
    stores: list[tuple[str, int]]
    folders: list[tuple[str, int]]
    keys: list[str]
    addresses: list[tuple[str, int]]
    distinct_addresses: int
    agents: list[tuple[str, int]]
    first: datetime
    last: datetime
    home: str = ""


class ReadLogOut(BaseModel):
    """Whether reads are logged (null = unknown, `detail` says why); when
    not, `detail` says how to turn that on and `url` where. `exempted` are
    the accounts whose reads are never logged."""

    model_config = ConfigDict(from_attributes=True)

    logged: bool | None = None
    detail: str = ""
    url: str = ""
    exempted: list[str] = []


class ReadersDigestOut(BaseModel):
    """Who read the stores over [start, end), the ones worth a look first;
    `capped` = only the newest reads were read, back to `since`, while the
    strangers' (readers and keys not known yet) were read apart, whole unless
    `strangers_capped`. `changes` are those still waiting to be accepted."""

    model_config = ConfigDict(from_attributes=True)

    start: datetime
    end: datetime
    total: int
    answered: int
    capped: bool
    since: datetime | None
    strangers_capped: bool
    readers: list[ReaderOut]
    log: ReadLogOut
    problem: str = ""
    changes: list[ExposureChangeOut] = []


class DirectServiceOut(BaseModel):
    """The requests a service got by its own address: `callers` are the
    platform's own machinery, the rest came from `outside`, `answered` of
    them below 400; statuses, tags and senders describe the outside ones."""

    model_config = ConfigDict(from_attributes=True)

    surface: SurfaceOut
    callers: list[tuple[str, int]]
    outside: int
    answered: int
    statuses: list[tuple[int, int]]
    tags: list[str]
    senders: list[OffenderOut]
    distinct_senders: int


class DirectDigestOut(BaseModel):
    """The requests of [start, end) that reached services past every gateway;
    `capped` = only the newest from outside were read, back to `since`;
    `callers_capped` = the callers' counts are lower bounds."""

    model_config = ConfigDict(from_attributes=True)

    start: datetime
    end: datetime
    outside: int
    capped: bool
    since: datetime | None
    callers_capped: bool
    services: list[DirectServiceOut]


class TrailPathOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    path: str
    count: int
    statuses: list[tuple[int, int]]
    tags: list[str]
    surfaces: list[SurfaceOut]
    last: datetime
    turned_away: int = 0


class PolicyVerdictOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    name: str
    judged: int
    denied: int
    previewed: int = 0  # a rule in preview would have denied them


class AddressTrailOut(BaseModel):
    """What one address sent in [start, end), each request counted once;
    `series` has one count per bucket, oldest first. `capped` = only the
    newest were read, back to `first`. `exposed` = paths scanners ask for
    that were served. `turned_away` = answered by a sign-in in front instead
    of a service; `passed` = answered below 400 by a service itself."""

    start: datetime
    end: datetime
    bucket_seconds: int
    total: int
    capped: bool
    first: datetime | None
    last: datetime | None
    outcomes: dict[Measure, int]
    series: dict[Measure, list[int]]
    statuses: list[tuple[int, int]]
    tags: list[tuple[str, int]]
    answered: list[TrailPathOut]
    answered_paths: int
    exposed: int
    refused: list[TrailPathOut]
    refused_paths: int
    direct: int  # requests that reached a service past every gateway
    agents: list[tuple[str, int]]
    surfaces: list[tuple[SurfaceOut, int]]
    policies: list[PolicyVerdictOut]
    country: str = ""
    network: str = ""
    turned_away: int = 0
    passed: int = 0

    @classmethod
    def from_entity(cls, trail: AddressTrail) -> "AddressTrailOut":
        return cls(
            start=trail.start,
            end=trail.end,
            bucket_seconds=int(trail.bucket.total_seconds()),
            total=trail.total,
            capped=trail.capped,
            first=trail.first,
            last=trail.last,
            outcomes=dict(trail.outcomes),
            series={measure: list(values) for measure, values in trail.series.items()},
            statuses=list(trail.statuses),
            tags=list(trail.tags),
            answered=[TrailPathOut.model_validate(item) for item in trail.answered],
            answered_paths=trail.answered_paths,
            exposed=trail.exposed,
            refused=[TrailPathOut.model_validate(item) for item in trail.refused],
            refused_paths=trail.refused_paths,
            direct=trail.direct,
            agents=list(trail.agents),
            surfaces=[(SurfaceOut.model_validate(surface), count) for surface, count in trail.surfaces],
            policies=[PolicyVerdictOut.model_validate(item) for item in trail.policies],
            country=trail.country,
            network=trail.network,
            turned_away=trail.turned_away,
            passed=trail.passed,
        )


class BlockCommandOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    policy: str
    command: str


class SourceTrailOut(BaseModel):
    """An address in one source: its trail, the commands that would block it
    (never run by OpsDeck), or why the source could not be read."""

    source_id: str
    trail: AddressTrailOut | None = None
    commands: list[BlockCommandOut] = []
    problem: str = ""


class AddressReportOut(BaseModel):
    address: str
    window: str
    sources: list[SourceTrailOut]

    @classmethod
    def from_entity(cls, report: AddressReport) -> "AddressReportOut":
        return cls(
            address=report.address,
            window=report.window.value,
            sources=[
                SourceTrailOut(
                    source_id=item.source.id,
                    trail=AddressTrailOut.from_entity(item.trail) if item.trail else None,
                    commands=[BlockCommandOut.model_validate(command) for command in item.commands],
                    problem=item.problem,
                )
                for item in report.sources
            ],
        )


class StandingOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    source_id: str
    alerts: int = 0
    watches: int = 0
    signals: list[SignalOut] = []  # the most urgent first
    exposure: list[ExposureChangeOut] = []  # the doors and routes that let more in than accepted
    problem: str = ""


# ----- Alerts ---------------------------------------------------------


class IncidentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    policy_id: str
    policy: str
    severity: Severity
    opened_at: datetime
    closed_at: datetime | None = None
    open: bool
    resource: str = ""  # the kind of thing it fired on, in the provider's words
    subject: str = ""  # that thing's name
    labels: dict[str, str] = {}
    measure: str = ""
    url: str = ""


class PolicyActivityOut(BaseModel):
    policy_id: str
    policy: str
    severity: Severity
    count: int
    open: int
    seconds_open: int  # within the window
    last_opened_at: datetime
    restless: bool
    incidents: list[IncidentOut]  # the newest first

    @classmethod
    def from_entity(cls, found: PolicyActivity) -> "PolicyActivityOut":
        return cls(
            policy_id=found.policy_id,
            policy=found.policy,
            severity=found.severity,
            count=found.count,
            open=found.open,
            seconds_open=int(found.time_open.total_seconds()),
            last_opened_at=found.last_opened_at,
            restless=found.restless,
            incidents=[IncidentOut.model_validate(item) for item in found.incidents],
        )


class PolicyCountOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    total: int
    disabled: int
    silent: int  # enabled, notifying nobody


class PolicyBriefOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    severity: Severity
    enabled: bool
    silent: bool  # enabled, notifying nobody
    url: str = ""


class AlertsOverviewOut(BaseModel):
    source_id: str
    window: AlertWindow
    start: datetime
    end: datetime
    open: list[IncidentOut]  # the most urgent first, however old
    activity: list[PolicyActivityOut]
    policies: PolicyCountOut | None = None  # None: could not be read, see policies_problem
    roster: list[PolicyBriefOut] = []  # every policy by name, the ones that did not fire too
    policies_problem: str = ""
    capped: bool = False

    @classmethod
    def from_entity(cls, overview: AlertsOverview) -> "AlertsOverviewOut":
        return cls(
            source_id=overview.source.id,
            window=overview.window,
            start=overview.start,
            end=overview.end,
            open=[IncidentOut.model_validate(item) for item in overview.open],
            activity=[PolicyActivityOut.from_entity(item) for item in overview.activity],
            policies=PolicyCountOut.model_validate(overview.policies) if overview.policies else None,
            roster=[PolicyBriefOut.model_validate(item) for item in overview.roster],
            policies_problem=overview.policies_problem,
            capped=overview.capped,
        )


def _seconds(span: timedelta | None) -> int | None:
    return None if span is None else int(span.total_seconds())


class ConditionOut(BaseModel):
    name: str
    measure: str = ""
    rule: str = ""
    kind: ConditionKind = ConditionKind.OTHER
    test: str = ""  # what the measure is compared with: "> 10"
    held_seconds: int | None = None  # how long the rule must hold; 0: at the first point
    window_seconds: int | None = None  # the stretch each point sums up
    summary: str = ""  # how it is summed up, in the provider's words

    @classmethod
    def from_entity(cls, condition: Condition) -> "ConditionOut":
        return cls(
            name=condition.name,
            measure=condition.measure,
            rule=condition.rule,
            kind=condition.kind,
            test=condition.test,
            held_seconds=_seconds(condition.held),
            window_seconds=_seconds(condition.window),
            summary=condition.summary,
        )


class AlertPolicyOut(BaseModel):
    id: str
    name: str
    enabled: bool
    severity: Severity
    conditions: list[ConditionOut] = []
    combiner: Combiner = Combiner.ANY
    channels: int = 0
    notifies: list[str] = []  # the channels by name; empty when they could not be read
    # None: the policy does not set it and the provider's default applies
    auto_close_seconds: int | None = None
    notify_limit_seconds: int | None = None
    repeat_seconds: int | None = None
    created_by: str = ""  # as the provider names who wrote it; "" when it does not say
    created_at: datetime | None = None
    changed_by: str = ""
    changed_at: datetime | None = None
    url: str = ""

    @classmethod
    def from_entity(cls, policy: AlertPolicy) -> "AlertPolicyOut":
        return cls(
            id=policy.id,
            name=policy.name,
            enabled=policy.enabled,
            severity=policy.severity,
            conditions=[ConditionOut.from_entity(item) for item in policy.conditions],
            combiner=policy.combiner,
            channels=policy.channels,
            notifies=list(policy.notifies),
            auto_close_seconds=_seconds(policy.auto_close),
            notify_limit_seconds=_seconds(policy.notify_limit),
            repeat_seconds=_seconds(policy.repeat),
            created_by=policy.created_by,
            created_at=policy.created_at,
            changed_by=policy.changed_by,
            changed_at=policy.changed_at,
            url=policy.url,
        )


class IncidentReportOut(BaseModel):
    incident: IncidentOut
    policy: AlertPolicyOut | None = None
    condition: ConditionOut | None = None  # the one that fired, when that can be told
    guide: str = ""  # the policy's documentation, filled for this incident (Markdown)
    fired: int = 1  # times the policy fired in the window
    policies_problem: str = ""

    @classmethod
    def from_entity(cls, report: IncidentReport) -> "IncidentReportOut":
        return cls(
            incident=IncidentOut.model_validate(report.incident),
            policy=AlertPolicyOut.from_entity(report.policy) if report.policy else None,
            condition=ConditionOut.from_entity(report.condition) if report.condition else None,
            guide=report.guide,
            fired=report.fired,
            policies_problem=report.policies_problem,
        )


class IncidentLogsOut(BaseModel):
    """What the logs say around an incident, over [start, end)."""

    start: datetime
    end: datetime
    relation: LogsRelation | None = None  # None: nothing tells which entries are about it
    expression: str = ""  # what was read, in the source's language, without the bands
    bands: list[SeverityBand] = []  # the severity bands read; empty = all
    shown: str = ""  # the expression with the bands spelled in
    entries: list[LogEntryOut] = []  # the newest first
    capped: bool = False  # there were more than the entries read
    console_url: str = ""
    logs_source_id: str = ""  # the source the Logs tab can open this in; "" = none
    place: dict[str, str] = {}  # where it was read, when not the incident's own source
    problem: str = ""  # why the entries could not be read

    @classmethod
    def from_entity(cls, logs: IncidentLogs) -> "IncidentLogsOut":
        evidence = logs.evidence
        return cls(
            start=logs.start,
            end=logs.end,
            relation=evidence.relation if evidence else None,
            expression=evidence.expression if evidence else "",
            bands=list(evidence.bands) if evidence else [],
            shown=logs.expression,
            entries=[LogEntryOut.model_validate(item) for item in logs.entries],
            capped=logs.capped,
            console_url=logs.console_url,
            logs_source_id=logs.logs_source_id,
            place=dict(logs.place),
            problem=logs.problem,
        )


class AlertsStandingOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    source_id: str
    open: list[IncidentOut] = []  # the most urgent first
    problem: str = ""
