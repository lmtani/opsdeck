"""Shield context: what faces the internet in each source's project, how
its traffic compares with what is usual, who changed its access and defenses,
who is being refused and who reads the files it keeps.

Nothing here knows a cloud. A ShieldProvider (one per SourceKind) finds the
surfaces a project has, whatever its infrastructure, and reports each one in
the same few measures; the rules in shield_rules.py read those measures only.
A project lights up the layers it has: one without a protection policy simply
has no surface with the PROTECTION role.
"""

from abc import ABC, abstractmethod
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from ipaddress import ip_address
from statistics import median

from opsdeck.domain.errors import ValidationError
from opsdeck.domain.sources import Source, SourceCheck

MAX_NAME = 200


class ShieldWindow(StrEnum):
    """How far back the shield looks. Each window is drawn in buckets and
    compared with the same window in earlier seasons: the same time on the
    previous days, or the previous weeks for the longest one, so a quiet night
    is compared with other nights and a Monday with the Monday before."""

    H1 = "1h"
    H6 = "6h"
    D1 = "24h"
    D7 = "7d"

    @property
    def span(self) -> timedelta:
        return _WINDOWS[self][0]

    @property
    def bucket(self) -> timedelta:
        return _WINDOWS[self][1]

    @property
    def season(self) -> timedelta:
        return _WINDOWS[self][2]

    @property
    def seasons(self) -> int:
        return _WINDOWS[self][3]

    @property
    def buckets(self) -> int:
        return int(self.span / self.bucket)


_DAY = timedelta(days=1)
_WINDOWS: dict[ShieldWindow, tuple[timedelta, timedelta, timedelta, int]] = {
    ShieldWindow.H1: (timedelta(hours=1), timedelta(minutes=1), _DAY, 7),
    ShieldWindow.H6: (timedelta(hours=6), timedelta(minutes=5), _DAY, 7),
    ShieldWindow.D1: (_DAY, timedelta(minutes=20), _DAY, 7),
    ShieldWindow.D7: (timedelta(days=7), timedelta(hours=2), timedelta(days=7), 4),
}


def shield_window(value) -> ShieldWindow:
    try:
        return ShieldWindow(value)
    except ValueError:
        allowed = ", ".join(window.value for window in ShieldWindow)
        raise ValidationError(f"The window must be one of {allowed}") from None


@dataclass(frozen=True)
class ShieldFrame:
    """A window placed in time: [start, end) cut into equal buckets."""

    window: ShieldWindow
    end: datetime

    def __post_init__(self):
        if self.end.tzinfo is None:
            raise ValidationError("A frame needs an end with a time zone")

    @classmethod
    def ending(cls, window: ShieldWindow, at: datetime) -> "ShieldFrame":
        """The frame ending at the last whole minute up to `at`."""
        return cls(window, at.replace(second=0, microsecond=0))

    @property
    def start(self) -> datetime:
        return self.end - self.window.span

    def at(self, bucket: int) -> datetime:
        """When one of the frame's buckets begins; the bucket after the last one begins at its end."""
        return self.start + bucket * self.window.bucket


class SurfaceRole(StrEnum):
    """What a surface is to the project, outermost first."""

    PROTECTION = "protection"  # a policy that lets requests through or blocks them
    GATEWAY = "gateway"  # a load balancer in front of the services
    SERVICE = "service"  # something that answers requests
    DATABASE = "database"
    STORAGE = "storage"  # where files are kept, read whole by name through the provider's API


class Measure(StrEnum):
    """The few numbers every surface is reported in, per bucket."""

    OK = "ok"  # requests answered below 400, or let through by a policy
    CLIENT_ERROR = "client_error"  # answered 4xx: refused, not found, not allowed
    SERVER_ERROR = "server_error"  # answered 5xx: the service failed
    BLOCKED = "blocked"  # denied by a protection policy
    CONNECTIONS = "connections"  # open connections, the peak of each bucket
    REFUSED = "refused"  # connection attempts that failed

    @property
    def is_peak(self) -> bool:
        """A level, summed up as its highest value instead of its total."""
        return self is Measure.CONNECTIONS


REQUEST_MEASURES = (Measure.OK, Measure.CLIENT_ERROR, Measure.SERVER_ERROR, Measure.BLOCKED)


@dataclass(frozen=True)
class Surface:
    """One exposed thing: a service, a database, a load balancer, a policy.
    `platform` is the provider's own name for what it runs on (cloud_run,
    app_engine, cloud_sql…), free text to the domain. `scope` says where it
    lives when that is not the source's own place: a source may report the
    surfaces of other places it watches over, and two of them may share a name."""

    role: SurfaceRole
    platform: str
    name: str
    scope: str = ""

    def __post_init__(self):
        if not isinstance(self.role, SurfaceRole):
            object.__setattr__(self, "role", SurfaceRole(self.role))
        if not self.platform or not self.name or len(self.name) > MAX_NAME:
            raise ValidationError(f"A surface needs a platform and a name of 1 to {MAX_NAME} characters")


def summed(measure: Measure, values: Sequence[float]) -> float:
    """A measure over some buckets: the total, or the peak of a level."""
    if not values:
        return 0.0
    return max(values) if measure.is_peak else sum(values)


@dataclass(frozen=True)
class SurfaceTraffic:
    """A surface over a frame. `series` holds one value per bucket, oldest
    first, for each measure the surface has; `usual` holds, per measure, what
    the whole window came to in each earlier season, the latest first (empty
    when the provider has no history), and `ages` how many seasons ago each of
    them was, the same for every measure (empty = not told): a season the
    surface did not exist in is left out, so the n-th is not always n ago."""

    surface: Surface
    series: Mapping[Measure, tuple[float, ...]]
    usual: Mapping[Measure, tuple[float, ...]]
    ages: tuple[int, ...] = ()

    def total(self, measure: Measure) -> float:
        return summed(measure, self.series.get(measure, ()))

    @property
    def requests(self) -> float:
        """Every request the surface saw, whatever became of it."""
        return sum(self.total(measure) for measure in REQUEST_MEASURES)

    def usually(self, measure: Measure) -> float | None:
        """The median of the earlier seasons; None without enough of them."""
        history = self.usual.get(measure, ())
        return median(history) if len(history) >= MIN_SEASONS else None


MIN_SEASONS = 3  # fewer earlier seasons than this say nothing about what is usual


class Access(StrEnum):
    """Whom the platform lets through to a service, before the service's own
    code runs."""

    OPEN = "open"  # anyone: only the application itself decides who gets in
    IDENTITY = "identity"  # only callers whose identity is allowed to call it
    SIGN_IN = "sign_in"  # only people who signed in at a proxy in front of it


class Reach(StrEnum):
    """Where a service takes requests from."""

    ANYWHERE = "anywhere"  # the internet, its own address included
    GATEWAY = "gateway"  # only through a gateway, or from inside
    LISTED = "listed"  # only from the addresses on a list
    INTERNAL = "internal"  # only from inside


@dataclass(frozen=True)
class Door:
    """How a service lets requests in. `access` is what the service's own
    platform asks; None = the provider could not tell, and `detail` says why;
    otherwise `detail` names the access in the provider's words ("allUsers
    may invoke it"). `gateway` is what the gateways in front of it ask,
    which the routes to it say (`shield_rules.fronted`): a sign-in when every
    one of them does (`gateway_detail` names it), open when one does not or
    there is none, None when that could not be read (`gateway_detail` says
    why). A sign-in at the gateways only covers the requests that come
    through them, which `reach` decides. A database has a door too: its
    `reach` is which networks may connect and `detail` says it in the
    provider's words. `cautions` are the settings that weaken a door or what
    is behind it, in the provider's words, each one a sentence, and `networks`
    the ones on a database's list, as the provider writes them, so that a
    later reading can tell which one was added."""

    surface: Surface
    access: Access | None = None
    reach: Reach | None = None
    detail: str = ""
    gateway: Access | None = None
    gateway_detail: str = ""
    cautions: tuple[str, ...] = ()
    networks: tuple[str, ...] = ()

    @property
    def guarded(self) -> bool:
        """Strangers are turned away before the application runs, whichever
        way they come: by the service's platform, or by its gateways when
        requests can only come through them."""
        if self.access in (Access.IDENTITY, Access.SIGN_IN):
            return True
        return self.gateway is Access.SIGN_IN and self.reach in (Reach.GATEWAY, Reach.INTERNAL)


@dataclass(frozen=True)
class Route:
    """One way in through a gateway: what stands on it and where it leads.
    `gateway` and `policy` are spelled like the names of their surfaces, so a
    route ties a gateway, the protection policy judging its requests and the
    service behind it together."""

    gateway: str
    name: str  # the route's own name, in the provider's words (a backend service)
    policy: str = ""  # "" = no protection policy judges its requests
    sign_in: str = ""  # the sign-in it asks for ("Identity-Aware Proxy"); "" = none
    service: Surface | None = None  # None = it leads to something the shield draws no surface for
    hosts: tuple[str, ...] = ()  # the host names it answers for; () = any other
    scope: str = ""  # the place it lives in, like a surface's


class RuleAction(StrEnum):
    """What a rule of a protection policy does with a request it matches."""

    DENY = "deny"
    ALLOW = "allow"
    LIMIT = "limit"  # lets requests through up to a rate, then turns them away
    OTHER = "other"  # anything else: a redirect, a challenge


@dataclass(frozen=True)
class PolicyRule:
    """One rule of a protection policy, in the provider's words: the `name`
    it goes by within the policy, what it matches and, in `detail`, what else
    the provider says about it (its limit, its description). A rule in
    `preview` only logs what it would do: nothing is turned away by it."""

    name: str
    action: RuleAction
    match: str = ""
    preview: bool = False
    detail: str = ""

    @property
    def guards(self) -> bool:
        """It turns requests away now: it denies or limits, and is enforced."""
        return self.action in (RuleAction.DENY, RuleAction.LIMIT) and not self.preview


@dataclass(frozen=True)
class Policy:
    """A protection policy as it is set up, whatever its traffic: its rules
    in the order they are tried and, as `cautions`, what weakens it, each one
    a sentence in the provider's words. `problem` says why it could not be
    read."""

    surface: Surface
    rules: tuple[PolicyRule, ...] = ()
    cautions: tuple[str, ...] = ()
    problem: str = ""

    @property
    def read(self) -> bool:
        return not self.problem


@dataclass(frozen=True)
class Store:
    """One place files are kept (a bucket), whatever its traffic: its door
    (`access` open when anyone may read it, identity otherwise; it is reached
    through the provider's API, so its `reach` is anywhere), where it is and
    how much it holds (`size` in bytes, None = unknown)."""

    door: Door
    location: str = ""
    size: float | None = None

    @property
    def surface(self) -> Surface:
        return self.door.surface


@dataclass(frozen=True)
class Stores:
    """Every store of a source's place, or why they could not be listed
    (`problem`). The list is whole, unlike the surfaces, which only the ones
    with traffic report: a store new in it is new, and one missing is gone."""

    stores: tuple[Store, ...] = ()
    problem: str = ""

    @property
    def listed(self) -> bool:
        return not self.problem


class ReaderKind(StrEnum):
    """Who read a store's files."""

    PERSON = "person"  # someone's own account
    SERVICE = "service"  # a workload's account
    FEDERATED = "federated"  # an identity from outside the provider, let in through federation
    ANONYMOUS = "anonymous"  # nobody signed in: the file stood open to anyone


@dataclass(frozen=True)
class DataRead:
    """One read of a store's files, answered or refused, as the provider's
    audit log tells it: the `store`, the `reader` ("" = nobody signed in),
    the long-lived `key` it signed in with ("" = none), the `item` read (""
    = a listing), the address and the user agent it sent, and the `home`
    the reader's account belongs to when the provider can tell (a workload
    account of another place, say; "" = unknown). `id` is the entry's own,
    so that one read in two samples counts once."""

    at: datetime
    store: str
    reader: str
    kind: ReaderKind
    answered: bool
    key: str = ""
    address: str = ""
    item: str = ""
    agent: str = ""
    id: str = ""
    home: str = ""


@dataclass(frozen=True)
class ReadLog:
    """Whether the provider logs the reads of the source's stores (`logged`
    None = it could not tell, with the reason in `detail`); otherwise
    `detail` says how to turn that on, in the provider's words, and `url`
    where. `exempted` are the accounts whose reads are never logged."""

    logged: bool | None = None
    detail: str = ""
    url: str = ""
    exempted: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReadSample:
    """The reads of the source's stores in [start, end): the newest ones
    (`reads`) and, read apart with a cap of their own, the `strangers`':
    reads by accounts or with keys the caller did not name as known, or by
    nobody signed in, so that a busy job does not push a newcomer's few
    reads out of the reading. `capped` as in RefusedSample;
    `problem` says why they could not be read."""

    reads: tuple[DataRead, ...] = ()
    capped: bool = False
    strangers: tuple[DataRead, ...] = ()
    strangers_capped: bool = False
    log: ReadLog = field(default_factory=ReadLog)
    problem: str = ""


@dataclass(frozen=True)
class RouteMap:
    """The routes of a source, and the places whose routes could not be read
    with the reason ("" is the source's own place)."""

    routes: tuple[Route, ...] = ()
    unread: Mapping[str, str] = field(default_factory=dict)


class Level(StrEnum):
    INFO = "info"
    WATCH = "watch"  # out of the ordinary
    ALERT = "alert"  # far out of the ordinary, or an exposure

    @property
    def rank(self) -> int:
        return _RANKS[self]


_RANKS = {Level.INFO: 0, Level.WATCH: 1, Level.ALERT: 2}


class SignalKind(StrEnum):
    """What stands out on a surface, each read from one measure."""

    CLIENT_ERRORS = "client_errors"  # probing, scanning, credential guessing
    SERVER_ERRORS = "server_errors"  # the service is hurting
    BLOCKED = "blocked"  # the protection is busy
    TRAFFIC = "traffic"  # far more requests than usual
    REFUSED = "refused"  # failed connection attempts
    CONNECTIONS = "connections"  # far more open connections than usual


@dataclass(frozen=True)
class Signal:
    """A measure far above what its surface usually sees. `since` and `until`
    are the first and the last bucket of the frame in the stretch that stands
    out (a `since` of 0 = when the window started, or before it; None =
    unknown) and `ongoing` says it reaches the window's end
    (`shield_rules.stretch`). `logs_url` is where the provider's console
    shows what the surface logged over that stretch, the evidence; the use
    case sets it, and "" means there is no such place."""

    surface: Surface
    kind: SignalKind
    level: Level
    observed: float
    usual: float  # the median of the earlier seasons
    reference: float  # the high the earlier seasons reach as a pattern (`shield_rules.reference`)
    since: int | None = None
    until: int | None = None
    ongoing: bool = False
    logs_url: str = ""

    def span(self, frame: ShieldFrame, now: datetime) -> tuple[datetime, datetime]:
        """The stretch in time: from the start of its first bucket to the end
        of its last one or, while it is still going, to `now`; the whole frame
        when the stretch is unknown."""
        end = now if self.ongoing else frame.end
        if self.since is None:
            return frame.start, end
        if not self.ongoing and self.until is not None:
            end = frame.at(self.until + 1)
        return frame.at(self.since), end


class Verdict(StrEnum):
    """Why a measure stands out, or why not."""

    FLAGGED = "flagged"  # past the marks: a signal
    NEW = "new"  # too few earlier seasons to tell what is usual
    FEW = "few"  # under the floor: too little to be news
    USUAL = "usual"  # within a few times its median
    SEEN = "seen"  # the earlier seasons reached this high as a pattern


@dataclass(frozen=True)
class Judgement:
    """How one kind of signal was judged on one surface, so that a quiet
    measure can say why it is quiet. `history` holds what the earlier seasons
    came to and `ages` how many seasons ago each was, the latest first, as in
    SurfaceTraffic. `reference` is the high they reach as a pattern, set by
    the season `reference_ago` (None = no season, or unknown ages), and
    `set_aside` names the seasons that went past it once, read as incidents
    rather than as usual. `watch_at` and `alert_at` are what the window has to
    come to for each level; all three are None while the seasons are too few."""

    kind: SignalKind
    verdict: Verdict
    observed: float
    history: tuple[float, ...] = ()
    ages: tuple[int, ...] = ()
    usual: float | None = None
    reference: float | None = None
    reference_ago: int | None = None
    set_aside: tuple[int, ...] = ()
    watch_at: float | None = None
    alert_at: float | None = None
    level: Level | None = None


@dataclass(frozen=True)
class ShieldOverview:
    """A source's surfaces over a frame, what stands out on them and, per
    surface, how each of its measures was judged."""

    source: Source
    frame: ShieldFrame
    surfaces: tuple[SurfaceTraffic, ...]
    signals: tuple[Signal, ...]
    read_at: datetime
    judged: Mapping[Surface, tuple[Judgement, ...]] = field(default_factory=dict)


class ChangeKind(StrEnum):
    """What a change to the project's access or defenses touched."""

    PUBLIC = "public"  # something opened to everyone
    ACCESS = "access"  # who may do what: a grant, a revocation, a policy
    CREDENTIAL = "credential"  # a key or a database user
    DEFENSE = "defense"  # a firewall or a protection policy
    DATABASE = "database"  # a database's settings
    IDENTITY = "identity"  # an account or a role


@dataclass(frozen=True)
class SecurityChange:
    """One change someone made, in the provider's words."""

    at: datetime
    kind: ChangeKind
    level: Level
    summary: str  # what happened, e.g. "Granted roles/run.invoker to allUsers"
    target: str = ""  # what it happened to, e.g. "Cloud Run service api"
    actor: str = ""  # the account that did it
    failed: bool = False  # it was tried and refused or went wrong


@dataclass(frozen=True)
class LoggedRequest:
    """One request, as a layer that logged it saw it: answered, refused (4xx,
    5xx) or denied by a protection policy. `turned_away` says a sign-in in
    front of the service answered it instead of the service, whatever status
    it gave: a redirect to the sign-in page is below 400 and hands nothing
    over. `preview` names the rule in preview that would have denied it, as
    the rule goes by in the policy that judged it: the request went through."""

    at: datetime
    surface: Surface
    ip: str
    method: str
    path: str  # without its query string
    status: int
    user_agent: str = ""
    country: str = ""  # region code, when the layer knows it
    network: str = ""  # the autonomous system, when the layer knows it
    blocked: bool = False  # a protection policy denied it
    tags: tuple[str, ...] = ()  # what the request looks like (shield_rules.request_tags)
    policy: str = ""  # the protection policy that judged it, when one did
    direct: bool = False  # it reached a service by the service's own address, past every gateway
    caller: str = ""  # the platform's own machinery it says it is: a scheduler, a task queue
    turned_away: bool = False  # a sign-in in front answered it: the service never saw it
    preview: str = ""  # the rule that would have denied it, were it not in preview


@dataclass(frozen=True)
class FailedLogin:
    """A database login that was refused."""

    at: datetime
    database: str
    user: str = ""
    host: str = ""


@dataclass(frozen=True)
class RefusedSample:
    """The latest refused requests and logins of [start, end). `capped` says
    the reading stopped at its limit, so older ones exist but were not read."""

    requests: tuple[LoggedRequest, ...] = ()
    logins: tuple[FailedLogin, ...] = ()
    capped: bool = False


@dataclass(frozen=True)
class RequestSample:
    """The latest requests of [start, end) that one address sent or one
    surface got. `capped` as in RefusedSample."""

    requests: tuple[LoggedRequest, ...] = ()
    capped: bool = False


@dataclass(frozen=True)
class DirectSample:
    """The latest requests of [start, end) that reached services past every
    gateway. The ones the platform's own callers sent (`calls`) are read
    apart, each side with its own cap: a scheduler that fires every minute
    must not push a stranger's few requests out of the reading."""

    requests: tuple[LoggedRequest, ...] = ()  # sent by anyone else
    capped: bool = False
    calls: tuple[LoggedRequest, ...] = ()  # each with its `caller`
    calls_capped: bool = False


def client_address(value: object) -> str:
    """An IPv4 or IPv6 address as it was given, trimmed: logs are searched for
    the text a layer wrote, so it is checked but not rewritten. A zone
    ("fe80::1%eth0") is refused: it is free text and names nobody outside."""
    text = value.strip() if isinstance(value, str) else ""
    try:
        if "%" in text:
            raise ValueError
        ip_address(text)
    except ValueError:
        raise ValidationError(f"'{text[:60]}' is not an IP address") from None
    return text


class ShieldProvider(ABC):
    """Reads one kind of source as the shield sees it (one per SourceKind)."""

    def check(self, source: Source) -> SourceCheck:
        """Whether the shield can read this source, by actually reading from
        it: not ok when it would show nothing, and a note for each part of it
        the credentials may not read."""
        return SourceCheck(ok=True)

    @abstractmethod
    def traffic(self, source: Source, frame: ShieldFrame) -> list[SurfaceTraffic]:
        """Every surface found in the source, with its measures over the frame
        and what the same window came to in earlier seasons."""

    @abstractmethod
    def changes(self, source: Source, start: datetime, end: datetime) -> list[SecurityChange]:
        """The changes to access and defenses made in [start, end), newest first."""

    @abstractmethod
    def refused(self, source: Source, start: datetime, end: datetime, limit: int) -> RefusedSample:
        """The newest `limit` failed requests of [start, end) and the failed
        database logins of the same interval."""

    @abstractmethod
    def requests_from(
        self, source: Source, address: str, start: datetime, end: datetime, limit: int
    ) -> RequestSample:
        """The newest `limit` requests `address` sent in [start, end), answered
        or not, as every layer that logged them saw them."""

    @abstractmethod
    def requests_of(
        self,
        source: Source,
        surface: Surface,
        measure: Measure | None,
        start: datetime,
        end: datetime,
        limit: int,
    ) -> RequestSample:
        """The newest `limit` requests `surface` logged in [start, end) that
        ended as `measure` (None = however they ended). A surface whose
        requests the provider cannot read is refused with a ValidationError."""

    @abstractmethod
    def requests_url(
        self, source: Source, surface: Surface, measure: Measure | None, start: datetime, end: datetime
    ) -> str:
        """Where the user can read in the provider's own console what the
        surface logged over [start, end): the requests that ended as `measure`
        (None = all of them) or, for a database, which logs no requests,
        everything it logged. A surface living in another place is read
        there. Empty when there is no such place; a surface whose logs cannot
        be told apart is a ValidationError."""

    @abstractmethod
    def doors(self, source: Source, surfaces: Sequence[Surface]) -> list[Door]:
        """How each of these services and databases lets requests in: one
        Door per surface, in the same order, with nothing set where it could
        not be read. What
        the gateways in front ask is not the provider's to say: the routes do."""

    @abstractmethod
    def policies(self, source: Source, surfaces: Sequence[Surface]) -> list[Policy]:
        """How each of these protection policies is set up: one Policy per
        surface, in the same order, with a `problem` where it could not be
        read. Never an error."""

    @abstractmethod
    def stores(self, source: Source) -> Stores:
        """Every store of the source's own place with its door, the ones that
        stand open first. A store whose permissions cannot be read has a door
        with no access, and `detail` says why; a list that cannot be read is
        a `problem`, never an error."""

    @abstractmethod
    def reads(
        self,
        source: Source,
        start: datetime,
        end: datetime,
        limit: int,
        readers: Collection[str] = (),
        keys: Collection[str] = (),
    ) -> ReadSample:
        """Who read the files of the source's own stores in [start, end): the
        newest `limit` reads and the newest `limit` of the strangers, i.e. of
        any reader not among `readers`, any key not among `keys` and nobody
        signed in (all of them when no reader is known). Says whether such
        reads are logged at all. Never an error: a reading that fails is a
        `problem`."""

    @abstractmethod
    def routes(self, source: Source, surfaces: Sequence[Surface]) -> RouteMap:
        """The ways in through the gateways of the places these surfaces live
        in (the source's own always included). A place that cannot be read is
        reported as unread instead of failing the others."""

    @abstractmethod
    def direct(self, source: Source, start: datetime, end: datetime, limit: int) -> DirectSample:
        """The requests of [start, end) that reached a service by its own
        address instead of a gateway, so no protection policy saw them: the
        newest `limit` from outside and the newest `limit` of the platform's
        own callers."""

    @abstractmethod
    def block_command(self, source: Source, address: str, policy: str) -> str:
        """The command that makes the protection policy `policy` deny `address`,
        for the user to review and run; empty when the provider has none. The
        shield never runs it."""
