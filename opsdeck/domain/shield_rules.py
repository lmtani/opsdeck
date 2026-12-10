"""The shield's pure rules: when a measure stands out, what a request looks
like, which layer's record of a request counts, who is being refused the
most, what one address did, what reaches the services past the gateways,
what is behind one surface's requests and who reads the stores.
No I/O; every threshold is a constant below, so a signal can always be
explained ("4xx: 1,204 against a usual 190, and the week reaches 310 now and then").
"""

import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum
from statistics import median

from opsdeck.domain.shield import (
    MIN_SEASONS,
    REQUEST_MEASURES,
    Access,
    DataRead,
    DirectSample,
    Door,
    FailedLogin,
    Judgement,
    Level,
    LoggedRequest,
    Measure,
    ReaderKind,
    ReadLog,
    ReadSample,
    RefusedSample,
    RequestSample,
    RouteMap,
    ShieldWindow,
    Signal,
    SignalKind,
    Surface,
    SurfaceRole,
    SurfaceTraffic,
    Verdict,
)

# ----- signals -----------------------------------------------------------------

# A measure stands out when it is this many times its median AND this many
# times the high the earlier seasons reach as a pattern (`reference`): the
# first asks "is it a lot more than usual", the second "does it get this high
# now and then anyway".
WATCH = (3.0, 1.5)
ALERT = (10.0, 3.0)

# With seasons a day apart, the one this many seasons ago is the same weekday:
# a weekly job comes once in seven seasons and is a pattern all the same.
WEEKLY = 7

# Below these, per hour of window, nothing is reported: three 404s against a
# usual one is not news. Longer windows scale by the square root of their
# hours, since a day's noise is not 24 times an hour's.
FLOOR_PER_HOUR: dict[SignalKind, float] = {
    SignalKind.CLIENT_ERRORS: 30,
    SignalKind.SERVER_ERRORS: 15,
    SignalKind.BLOCKED: 30,
    SignalKind.TRAFFIC: 300,
    SignalKind.REFUSED: 10,
}
CONNECTIONS_FLOOR = 20  # a level, the same for every window

_MEASURE_OF: dict[SignalKind, Measure] = {
    SignalKind.CLIENT_ERRORS: Measure.CLIENT_ERROR,
    SignalKind.SERVER_ERRORS: Measure.SERVER_ERROR,
    SignalKind.BLOCKED: Measure.BLOCKED,
    SignalKind.REFUSED: Measure.REFUSED,
    SignalKind.CONNECTIONS: Measure.CONNECTIONS,
}


def signal_measure(kind: SignalKind) -> Measure | None:
    """The measure a kind of signal is read from; None for TRAFFIC, which is every request."""
    return _MEASURE_OF.get(kind)


def floor(kind: SignalKind, window: ShieldWindow) -> float:
    if kind is SignalKind.CONNECTIONS:
        return CONNECTIONS_FLOOR
    hours = window.span / timedelta(hours=1)
    return FLOOR_PER_HOUR[kind] * hours**0.5


def reference(
    history: Sequence[float], ages: Sequence[int], window: ShieldWindow
) -> tuple[float, int | None, tuple[int, ...]]:
    """The high the earlier seasons reach as a pattern, the season that set it
    and the seasons set aside above it. A level reached in one season only is
    an incident, often the very one still going, and must not hide the next:
    the second highest season counts, or, with seasons a day apart, the one a
    week ago when it is higher, since a weekly job comes once in seven days.
    `ages` (seasons ago, as in SurfaceTraffic) may be empty: the ages of the
    seasons are then not told and no weekday is known."""
    if not history:
        return 0.0, None, ()
    known = len(ages) == len(history)
    seasons = list(zip(ages if known else [None] * len(history), history, strict=True))
    ranked = sorted(seasons, key=lambda season: -season[1])  # stable: the latest first among equals
    candidates = [ranked[1] if len(ranked) > 1 else (None, 0.0)]
    if known and window.season == timedelta(days=1):
        candidates += [season for season in seasons if season[0] == WEEKLY]
    ago, value = max(candidates, key=lambda season: season[1])
    set_aside = tuple(age for age, high in seasons if high > value and age is not None)
    return value, ago, set_aside


def _reading(traffic: SurfaceTraffic, kind: SignalKind) -> tuple[float, tuple[float, ...]] | None:
    """What was observed and what the earlier seasons came to, for a kind the
    surface has; TRAFFIC adds up every request measure, season by season."""
    if kind is SignalKind.TRAFFIC:
        measures = [measure for measure in REQUEST_MEASURES if measure in traffic.series]
        if not measures:
            return None
        histories = [traffic.usual.get(measure, ()) for measure in measures]
        seasons = min(len(history) for history in histories)
        history = tuple(sum(history[index] for history in histories) for index in range(seasons))
        return traffic.requests, history
    measure = _MEASURE_OF[kind]
    if measure not in traffic.series:
        return None
    return traffic.total(measure), tuple(traffic.usual.get(measure, ()))


def _mark(
    kind: SignalKind, window: ShieldWindow, usual: float, high: float, over: tuple[float, float]
) -> float:
    """What the window has to come to for one level: past the floor, the
    usual and the reference, each times the level's factor."""
    over_usual, over_reference = over
    return max(floor(kind, window), max(usual, 1.0) * over_usual, high * over_reference)


def judge(traffic: SurfaceTraffic, window: ShieldWindow) -> list[Judgement]:
    """How each kind of signal the surface has was judged: what it came to,
    against what, and why it stands out or stays quiet."""
    judged = []
    for kind in SignalKind:
        reading = _reading(traffic, kind)
        if reading is None:
            continue
        observed, history = reading
        ages = traffic.ages if len(traffic.ages) == len(history) else ()
        if len(history) < MIN_SEASONS:
            judged.append(Judgement(kind, Verdict.NEW, observed, history, ages))
            continue
        usual = median(history)
        high, ago, set_aside = reference(history, ages, window)
        watch_at = _mark(kind, window, usual, high, WATCH)
        alert_at = _mark(kind, window, usual, high, ALERT)
        level = Level.ALERT if observed >= alert_at else Level.WATCH if observed >= watch_at else None
        if level is not None:
            verdict = Verdict.FLAGGED
        elif observed < floor(kind, window):
            verdict = Verdict.FEW
        elif observed < max(usual, 1.0) * WATCH[0]:
            verdict = Verdict.USUAL
        else:
            verdict = Verdict.SEEN
        judged.append(
            Judgement(
                kind, verdict, observed, history, ages, usual, high, ago, set_aside, watch_at, alert_at, level
            )
        )
    return judged


def flagged(traffic: SurfaceTraffic, judged: Iterable[Judgement]) -> list[Signal]:
    """The signals among a surface's judgements, the most serious first, each
    with the stretch it stands out in."""
    found = []
    for judgement in judged:
        if judgement.level is None or judgement.usual is None or judgement.reference is None:
            continue
        kind = judgement.kind
        hot = stretch(_buckets(traffic, kind), judgement.usual, kind is SignalKind.CONNECTIONS)
        found.append(
            Signal(
                traffic.surface,
                kind,
                judgement.level,
                judgement.observed,
                judgement.usual,
                judgement.reference,
                *(hot or ()),
            )
        )
    return sorted(found, key=lambda signal: -signal.level.rank)


def signals(traffic: SurfaceTraffic, window: ShieldWindow) -> list[Signal]:
    """What stands out on one surface, the most serious first. Without enough
    earlier seasons there is nothing to compare with, so nothing is said."""
    return flagged(traffic, judge(traffic, window))


# A bucket belongs to the stretch that stands out when it holds this many
# times its usual share of the window, and the stretch goes on over this many
# cooler buckets in a row: errors come in bursts, not one per bucket.
HOT = 2.0
GAP = 3


def _buckets(traffic: SurfaceTraffic, kind: SignalKind) -> tuple[float, ...]:
    """The kind's value in each bucket; TRAFFIC adds the request measures up."""
    if kind is SignalKind.TRAFFIC:
        series = [traffic.series[measure] for measure in REQUEST_MEASURES if measure in traffic.series]
        return tuple(sum(values) for values in zip(*series, strict=False))
    return tuple(traffic.series.get(_MEASURE_OF[kind], ()))


def stretch(values: Sequence[float], usual: float, level: bool = False) -> tuple[int, int, bool] | None:
    """Since when a measure stands out: the stretch of hot buckets around the
    highest one, as the bucket it began in, the last one it holds and whether
    it reaches the end of the window (it is still going). `usual` is what the
    whole window usually comes to: a total shared out over the buckets, or,
    for a `level`, the level itself. None when nothing was measured."""
    if not values or max(values) <= 0:
        return None
    bar = (usual if level else usual / len(values)) * HOT
    top = max(range(len(values)), key=lambda index: values[index])

    def edge(step: int) -> int:
        reached, cool, index = top, 0, top + step
        while 0 <= index < len(values) and cool <= GAP:
            if values[index] > bar:
                reached, cool = index, 0
            else:
                cool += 1
            index += step
        return reached

    last = edge(1)
    return edge(-1), last, last >= len(values) - 1 - GAP


def by_urgency(found: Iterable[Signal]) -> list[Signal]:
    """Alerts first, then how far above the usual."""
    return sorted(found, key=lambda signal: (-signal.level.rank, -signal.observed / max(signal.usual, 1.0)))


# ----- what a request looks like --------------------------------------------------

# Requests nobody sends by accident. The first matching tag of each line is
# kept; a request may carry several.
_TAGS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "secrets",
        re.compile(
            r"/\.env|/\.git(/|$)|/\.aws|/\.ssh|id_rsa|\.htpasswd|wp-config|/\.DS_Store"
            r"|/(config|credentials|secrets?|settings)\.(json|ya?ml|php|ini|bak)|\.(sql|bak|old)(\.gz)?$",
            re.IGNORECASE,
        ),
    ),
    (
        "wordpress",
        re.compile(r"/wp-(login|admin|content|includes|json)|/xmlrpc\.php|/wordpress", re.IGNORECASE),
    ),
    ("php", re.compile(r"\.php\d?(/|$|\?)", re.IGNORECASE)),
    (
        "admin",
        re.compile(
            r"/phpmyadmin|/pma(/|$)|/manager/html|/actuator|/solr|/jenkins|/server-status|/_ignition"
            r"|/telescope|/adminer|/hudson|/v2/_catalog|/\.well-known/security\.txt",
            re.IGNORECASE,
        ),
    ),
    (
        "traversal",
        re.compile(r"\.\./|\.\.%2f|%2e%2e|/etc/passwd|/proc/self|/windows/win\.ini", re.IGNORECASE),
    ),
    (
        "injection",
        re.compile(
            r"<script|%3cscript|union[\s+%20]+select|\$\{jndi|/cgi-bin/|/bin/(ba)?sh|;\s*(wget|curl)\s"
            r"|(\?|&)(cmd|exec)=|sleep\(\d|information_schema",
            re.IGNORECASE,
        ),
    ),
)
MAX_PATH = 160


def request_tags(target: str) -> tuple[str, ...]:
    """What a request's target (path and query) gives away: the files, panels
    and tricks scanners try. Empty for an ordinary request."""
    return tuple(tag for tag, pattern in _TAGS if pattern.search(target or ""))


def plain_path(target: str) -> str:
    """The path alone: no scheme or host, no query string (which may carry
    tokens), cut to a readable length."""
    text = target or ""
    if "://" in text:
        text = "/" + text.split("://", 1)[1].partition("/")[2]
    text = text.split("?", 1)[0].split("#", 1)[0] or "/"
    return text if len(text) <= MAX_PATH else text[: MAX_PATH - 1] + "…"


# ----- one record per request ----------------------------------------------------

SAME_REQUEST = timedelta(seconds=5)


def outermost(requests: Sequence[LoggedRequest]) -> list[LoggedRequest]:
    """A request that came through a load balancer is logged twice: by the
    balancer and by the service behind it. Keep the balancer's record (it knows
    the country and the policy) and drop the service's copy: same address,
    method, path and status within a few seconds. Newest first."""
    edge: dict[tuple, list[datetime]] = {}
    for request in requests:
        if request.surface.role in (SurfaceRole.GATEWAY, SurfaceRole.PROTECTION):
            edge.setdefault(_identity(request), []).append(request.at)
    kept = []
    for request in requests:
        inner = request.surface.role not in (SurfaceRole.GATEWAY, SurfaceRole.PROTECTION)
        if inner and any(abs(request.at - at) <= SAME_REQUEST for at in edge.get(_identity(request), ())):
            continue
        kept.append(request)
    return sorted(kept, key=lambda request: request.at, reverse=True)


def _identity(request: LoggedRequest) -> tuple:
    return (request.ip, request.method, request.path, request.status)


# ----- who is being refused --------------------------------------------------------

TOP = 12


@dataclass(frozen=True)
class Offender:
    """One address among some requests: the refused ones, a surface's, the
    ones that reached a service by its own address."""

    ip: str
    count: int
    blocked: int  # how many of them a protection policy denied
    turned_away: int  # how many a sign-in in front answered instead of the service
    tagged: int  # how many ask for what scanners ask for
    scanner: bool  # most of what it sent is that (`is_scanner`)
    previewed: int  # how many a rule in preview would have denied: they went through
    statuses: tuple[tuple[int, int], ...]  # (status, count), the most frequent first
    paths: tuple[tuple[str, int], ...]  # its most requested paths
    distinct_paths: int
    tags: tuple[str, ...]
    country: str
    network: str
    user_agent: str  # the one it used most
    first: datetime
    last: datetime


@dataclass(frozen=True)
class Target:
    """One path among the refused requests."""

    path: str
    count: int
    ips: int  # distinct addresses asking for it
    statuses: tuple[tuple[int, int], ...]
    tags: tuple[str, ...]


@dataclass(frozen=True)
class LoginTarget:
    """Refused logins of one user from one host on one database."""

    database: str
    user: str
    host: str
    count: int
    last: datetime


@dataclass(frozen=True)
class RefusedDigest:
    """The refused requests and logins of an interval, summed up. `since` is
    the oldest request read: with `capped`, older ones exist beyond it."""

    start: datetime
    end: datetime
    total: int
    capped: bool
    since: datetime | None
    statuses: tuple[tuple[int, int], ...]
    tags: tuple[tuple[str, int], ...]
    offenders: tuple[Offender, ...]
    targets: tuple[Target, ...]
    logins: tuple[LoginTarget, ...]
    login_total: int


def _ranked(counter: Counter) -> tuple[tuple, ...]:
    """(value, count) pairs, the most frequent first, ties in a stable order."""
    return tuple(sorted(counter.items(), key=lambda pair: (-pair[1], str(pair[0]))))


def _tags_of(requests: Iterable[LoggedRequest]) -> tuple[str, ...]:
    seen = Counter(tag for request in requests for tag in request.tags)
    return tuple(tag for tag, _ in _ranked(seen))


SCANNER_MIN = 5  # fewer tagged requests than this may be one stray link, not a scanner


def is_scanner(count: int, tagged: int) -> bool:
    """Whether an address that sent `count` requests, `tagged` of them asking
    for what scanners ask for, is a scanner: several such requests, and they
    are most of what it sent. Judged address by address, so that the people
    using a service at the same time do not hide it."""
    return tagged >= SCANNER_MIN and tagged >= count * SCANNED


def _offender(ip: str, requests: list[LoggedRequest]) -> Offender:
    paths = Counter(request.path for request in requests)
    agents = Counter(request.user_agent for request in requests if request.user_agent)
    tagged = sum(1 for request in requests if request.tags)
    return Offender(
        ip=ip,
        count=len(requests),
        blocked=sum(1 for request in requests if request.blocked),
        turned_away=sum(1 for request in requests if request.turned_away),
        tagged=tagged,
        scanner=is_scanner(len(requests), tagged),
        previewed=sum(1 for request in requests if request.preview),
        statuses=_ranked(Counter(request.status for request in requests)),
        paths=_ranked(paths)[:3],
        distinct_paths=len(paths),
        tags=_tags_of(requests),
        country=next((request.country for request in requests if request.country), ""),
        network=next((request.network for request in requests if request.network), ""),
        user_agent=_ranked(agents)[0][0] if agents else "",
        first=min(request.at for request in requests),
        last=max(request.at for request in requests),
    )


def _target(path: str, requests: list[LoggedRequest]) -> Target:
    return Target(
        path=path,
        count=len(requests),
        ips=len({request.ip for request in requests}),
        statuses=_ranked(Counter(request.status for request in requests)),
        tags=_tags_of(requests),
    )


def _logins(logins: Sequence[FailedLogin]) -> tuple[LoginTarget, ...]:
    groups: dict[tuple[str, str, str], list[FailedLogin]] = {}
    for login in logins:
        groups.setdefault((login.database, login.user, login.host), []).append(login)
    found = [
        LoginTarget(database, user, host, len(items), max(item.at for item in items))
        for (database, user, host), items in groups.items()
    ]
    return tuple(sorted(found, key=lambda item: (-item.count, item.database, item.user, item.host))[:TOP])


def digest(sample: RefusedSample, start: datetime, end: datetime) -> RefusedDigest:
    """Who was refused and what they asked for, each request counted once."""
    requests = outermost(sample.requests)
    by_ip: dict[str, list[LoggedRequest]] = {}
    by_path: dict[str, list[LoggedRequest]] = {}
    for request in requests:
        by_ip.setdefault(request.ip or "unknown", []).append(request)
        by_path.setdefault(request.path, []).append(request)
    offenders = sorted(
        (_offender(ip, items) for ip, items in by_ip.items()), key=lambda item: (-item.count, item.ip)
    )
    targets = sorted(
        (_target(path, items) for path, items in by_path.items()), key=lambda item: (-item.count, item.path)
    )
    return RefusedDigest(
        start=start,
        end=end,
        total=len(requests),
        capped=sample.capped,
        since=min((request.at for request in requests), default=None),
        statuses=_ranked(Counter(request.status for request in requests)),
        tags=_ranked(Counter(tag for request in requests for tag in request.tags)),
        offenders=tuple(offenders[:TOP]),
        targets=tuple(targets[:TOP]),
        logins=_logins(sample.logins),
        login_total=len(sample.logins),
    )


# ----- what one address did --------------------------------------------------------

TRAIL_MEASURES = (Measure.OK, Measure.CLIENT_ERROR, Measure.SERVER_ERROR, Measure.BLOCKED)
SERVER_ERRORS, CLIENT_ERRORS, REDIRECTS, SUCCESSES = 500, 400, 300, 200


def outcome(request: LoggedRequest) -> Measure:
    """What became of a request, in the measures every surface shares. A
    request a protection policy denied is blocked whatever status it got."""
    if request.blocked:
        return Measure.BLOCKED
    if request.status >= SERVER_ERRORS:
        return Measure.SERVER_ERROR
    if request.status >= CLIENT_ERRORS:
        return Measure.CLIENT_ERROR
    return Measure.OK


def served(request: LoggedRequest) -> bool:
    """The request got content back: a 2xx nobody denied. A redirect counts as
    answered, but it hands nothing over."""
    return not request.blocked and SUCCESSES <= request.status < REDIRECTS


def passed(request: LoggedRequest) -> bool:
    """The service itself answered it below 400: no policy denied it and no
    sign-in in front answered in its place."""
    return outcome(request) is Measure.OK and not request.turned_away


@dataclass(frozen=True)
class TrailPath:
    """One path an address asked for, among its answered or its refused requests."""

    path: str
    count: int
    statuses: tuple[tuple[int, int], ...]
    tags: tuple[str, ...]
    surfaces: tuple[Surface, ...]  # where it arrived, the most frequent first
    last: datetime
    turned_away: int = 0  # how many a sign-in in front answered instead of the service


@dataclass(frozen=True)
class PolicyVerdict:
    """What one protection policy did with an address's requests: `denied`
    of the ones it `judged`, and `previewed` more that a rule in preview would
    have denied, which went through."""

    name: str
    judged: int
    denied: int
    previewed: int = 0


@dataclass(frozen=True)
class AddressTrail:
    """Everything one address sent in [start, end), each request counted once.
    `series` holds one count per `bucket` of the interval, the oldest first;
    `first` is the oldest request read: with `capped`, older ones exist.
    `exposed` counts the paths scanners ask for that were served (a 2xx),
    which is what to look at first; a deny rule does not stop the `direct`
    requests, which no policy sees. `turned_away` counts the requests a
    sign-in in front answered instead of a service, and `passed` the ones a
    service itself answered below 400: an address sent to the sign-in page
    every time was answered and got nowhere."""

    start: datetime
    end: datetime
    bucket: timedelta
    total: int
    capped: bool
    first: datetime | None
    last: datetime | None
    outcomes: Mapping[Measure, int]
    series: Mapping[Measure, tuple[int, ...]]
    statuses: tuple[tuple[int, int], ...]
    tags: tuple[tuple[str, int], ...]
    answered: tuple[TrailPath, ...]  # paths answered below 400, the tagged and served first
    answered_paths: int
    exposed: int
    refused: tuple[TrailPath, ...]  # paths answered 4xx or 5xx, or denied
    refused_paths: int
    direct: int  # requests that reached a service past every gateway: no policy judged them
    agents: tuple[tuple[str, int], ...]
    surfaces: tuple[tuple[Surface, int], ...]
    policies: tuple[PolicyVerdict, ...]
    country: str
    network: str
    turned_away: int = 0
    passed: int = 0


def _trail_path(path: str, requests: list[LoggedRequest]) -> TrailPath:
    surfaces = _ranked(Counter(request.surface for request in requests))
    return TrailPath(
        path=path,
        count=len(requests),
        statuses=_ranked(Counter(request.status for request in requests)),
        tags=_tags_of(requests),
        surfaces=tuple(surface for surface, _ in surfaces),
        last=max(request.at for request in requests),
        turned_away=sum(1 for request in requests if request.turned_away),
    )


def _by_path(requests: Iterable[LoggedRequest]) -> dict[str, list[LoggedRequest]]:
    groups: dict[str, list[LoggedRequest]] = {}
    for request in requests:
        groups.setdefault(request.path, []).append(request)
    return groups


def trail(sample: RequestSample, start: datetime, end: datetime, bucket: timedelta) -> AddressTrail:
    """What an address did over [start, end): how its requests ended, when,
    which paths were answered and which refused, and the policies that judged
    them."""
    requests = outermost(sample.requests)
    buckets = max(1, -((end - start) // -bucket))
    series = {measure: [0] * buckets for measure in TRAIL_MEASURES}
    for request in requests:
        index = min(max(int((request.at - start) / bucket), 0), buckets - 1)
        series[outcome(request)][index] += 1
    answered = _by_path(request for request in requests if outcome(request) is Measure.OK)
    refused = _by_path(request for request in requests if outcome(request) is not Measure.OK)
    exposed = {path for path, items in answered.items() if any(item.tags and served(item) for item in items)}
    judged = Counter(request.policy for request in requests if request.policy)
    denied = Counter(request.policy for request in requests if request.policy and request.blocked)
    previewed = Counter(request.policy for request in requests if request.policy and request.preview)
    return AddressTrail(
        start=start,
        end=end,
        bucket=bucket,
        total=len(requests),
        capped=sample.capped,
        first=min((request.at for request in requests), default=None),
        last=max((request.at for request in requests), default=None),
        outcomes={measure: sum(values) for measure, values in series.items()},
        series={measure: tuple(values) for measure, values in series.items()},
        statuses=_ranked(Counter(request.status for request in requests)),
        tags=_ranked(Counter(tag for request in requests for tag in request.tags)),
        answered=tuple(
            sorted(
                (_trail_path(path, items) for path, items in answered.items()),
                key=lambda item: (item.path not in exposed, not item.tags, -item.count, item.path),
            )[:TOP]
        ),
        answered_paths=len(answered),
        exposed=len(exposed),
        refused=tuple(
            sorted(
                (_trail_path(path, items) for path, items in refused.items()),
                key=lambda item: (-item.count, item.path),
            )[:TOP]
        ),
        refused_paths=len(refused),
        direct=sum(1 for request in requests if request.direct),
        agents=_ranked(Counter(request.user_agent for request in requests if request.user_agent))[:3],
        surfaces=_ranked(Counter(request.surface for request in requests)),
        policies=tuple(
            PolicyVerdict(name, count, denied[name], previewed[name]) for name, count in _ranked(judged)
        ),
        country=next((request.country for request in requests if request.country), ""),
        network=next((request.network for request in requests if request.network), ""),
        turned_away=sum(1 for request in requests if request.turned_away),
        passed=sum(1 for request in requests if passed(request)),
    )


# ----- what reaches the services past the gateways -----------------------------------

SENDERS = 5


@dataclass(frozen=True)
class DirectService:
    """The requests one service got by its own address. `callers` are the
    platform's own machinery (a scheduler, a task queue), by name; the rest
    came from `outside`, of which `answered` got an answer below 400: a
    service that refuses them all is closed to strangers anyway. `statuses`,
    `tags` and `senders` describe the outside ones only."""

    surface: Surface
    callers: tuple[tuple[str, int], ...]
    outside: int
    answered: int
    statuses: tuple[tuple[int, int], ...]
    tags: tuple[str, ...]
    senders: tuple[Offender, ...]  # the addresses that sent the most
    distinct_senders: int


@dataclass(frozen=True)
class DirectDigest:
    """The requests of [start, end) that reached services past every gateway,
    by service, the ones answering strangers first. `outside` counts the ones
    no platform caller sent; `since` is the oldest of them read: with
    `capped`, older ones exist beyond it. With `callers_capped` the callers'
    counts are lower bounds."""

    start: datetime
    end: datetime
    outside: int
    capped: bool
    since: datetime | None
    callers_capped: bool
    services: tuple[DirectService, ...]


def _direct_service(
    surface: Surface, outside: list[LoggedRequest], calls: list[LoggedRequest]
) -> DirectService:
    by_ip: dict[str, list[LoggedRequest]] = {}
    for request in outside:
        by_ip.setdefault(request.ip or "unknown", []).append(request)
    senders = sorted(
        (_offender(ip, items) for ip, items in by_ip.items()), key=lambda item: (-item.count, item.ip)
    )
    return DirectService(
        surface=surface,
        callers=_ranked(Counter(request.caller for request in calls)),
        outside=len(outside),
        answered=sum(1 for request in outside if outcome(request) is Measure.OK),
        statuses=_ranked(Counter(request.status for request in outside)),
        tags=_tags_of(outside),
        senders=tuple(senders[:SENDERS]),
        distinct_senders=len(senders),
    )


def direct_digest(sample: DirectSample, start: datetime, end: datetime) -> DirectDigest:
    """Which services are reached past the gateways, by whom and how they answer."""
    outside: dict[Surface, list[LoggedRequest]] = {}
    calls: dict[Surface, list[LoggedRequest]] = {}
    for request in sample.requests:
        outside.setdefault(request.surface, []).append(request)
    for request in sample.calls:
        calls.setdefault(request.surface, []).append(request)
    services = sorted(
        (
            _direct_service(surface, outside.get(surface, []), calls.get(surface, []))
            for surface in outside.keys() | calls.keys()
        ),
        key=lambda item: (-item.answered, -item.outside, item.surface.platform, item.surface.name),
    )
    return DirectDigest(
        start=start,
        end=end,
        outside=len(sample.requests),
        capped=sample.capped,
        since=min((request.at for request in sample.requests), default=None),
        callers_capped=sample.calls_capped,
        services=tuple(services),
    )


# ----- what is behind a surface's requests ---------------------------------------

MOSTLY = 0.8  # with this share, the platform's callers or one address are the whole story
SCANNED = 0.5  # with this share of them asking for what scanners ask for, it is a scan
NOTABLE = 0.2  # with this share of them sent by scanners, the scanners are part of the story
ASKED = 8


class Pattern(StrEnum):
    """Who is behind a surface's requests, which says what to do about them."""

    CALLERS = "callers"  # the platform's own machinery: a job of the project's own
    ONE_SENDER = "one_sender"  # one address
    SCAN = "scan"  # many of them ask for what scanners ask for
    SCANNERS = "scanners"  # some senders are scanners, among others who are not
    SPREAD = "spread"  # many senders and none stands out: it happens to everyone


@dataclass(frozen=True)
class Asked:
    """One method and path among a surface's requests."""

    method: str
    path: str
    count: int
    ips: int  # distinct addresses asking for it
    statuses: tuple[tuple[int, int], ...]
    tags: tuple[str, ...]
    turned_away: int = 0  # how many a sign-in in front answered instead of the service


@dataclass(frozen=True)
class WouldDeny:
    """The requests one rule in preview would have denied: it only logs, so
    they went through. `rule` is its name in `policy`."""

    policy: str
    rule: str
    count: int


@dataclass(frozen=True)
class Breakdown:
    """A surface's requests of one kind over [start, end), summed up: what was
    asked for and by whom. `callers` are the platform's own machinery (a
    scheduler, a task queue), by the name it gives; the rest came from
    `outside`, and `senders` are the addresses that sent the most of those.
    `since` is the oldest request read: with `capped`, older ones exist.
    `pattern` is None when there was nothing to read. Every outside address
    is judged by itself (`is_scanner`): `scanners` of them are scanners, which
    sent `scanned` requests, `scanned_passed` of them answered below 400 by
    the service itself. `turned_away` counts the requests of anyone that a
    sign-in in front answered instead of the service, and `previewed` the
    ones each rule in preview would have denied, the busiest rule first."""

    start: datetime
    end: datetime
    total: int
    capped: bool
    since: datetime | None
    statuses: tuple[tuple[int, int], ...]
    tags: tuple[tuple[str, int], ...]
    asked: tuple[Asked, ...]  # the most frequent first
    distinct_asked: int
    callers: tuple[tuple[str, int], ...]
    outside: int
    senders: tuple[Offender, ...]
    distinct_senders: int
    direct: int  # how many came by the service's own address, past every gateway
    pattern: Pattern | None
    turned_away: int = 0
    scanners: int = 0
    scanned: int = 0
    scanned_passed: int = 0
    previewed: tuple[WouldDeny, ...] = ()


def _pattern(
    requests: Sequence[LoggedRequest], outside: int, top_sender: int, scanned: int
) -> Pattern | None:
    total = len(requests)
    if not total:
        return None
    if total - outside >= total * MOSTLY:
        return Pattern.CALLERS
    if top_sender >= total * MOSTLY:
        return Pattern.ONE_SENDER
    if sum(1 for request in requests if request.tags) >= total * SCANNED:
        return Pattern.SCAN
    if scanned >= total * NOTABLE:
        return Pattern.SCANNERS
    return Pattern.SPREAD


def breakdown(sample: RequestSample, start: datetime, end: datetime) -> Breakdown:
    """What a surface was asked for and who asked, from the requests read."""
    requests = sample.requests
    by_ask: dict[tuple[str, str], list[LoggedRequest]] = {}
    by_ip: dict[str, list[LoggedRequest]] = {}
    for request in requests:
        by_ask.setdefault((request.method, request.path), []).append(request)
        if not request.caller:
            by_ip.setdefault(request.ip or "unknown", []).append(request)
    asked = sorted(
        (
            Asked(
                method=method,
                path=path,
                count=len(items),
                ips=len({item.ip for item in items}),
                statuses=_ranked(Counter(item.status for item in items)),
                tags=_tags_of(items),
                turned_away=sum(1 for item in items if item.turned_away),
            )
            for (method, path), items in by_ask.items()
        ),
        key=lambda item: (-item.count, item.path, item.method),
    )
    senders = sorted(
        (_offender(ip, items) for ip, items in by_ip.items()), key=lambda item: (-item.count, item.ip)
    )
    outside = sum(sender.count for sender in senders)
    scanners = [sender for sender in senders if sender.scanner]
    scanned = sum(sender.count for sender in scanners)
    previewed = Counter((request.policy, request.preview) for request in requests if request.preview)
    return Breakdown(
        start=start,
        end=end,
        total=len(requests),
        capped=sample.capped,
        since=min((request.at for request in requests), default=None),
        statuses=_ranked(Counter(request.status for request in requests)),
        tags=_ranked(Counter(tag for request in requests for tag in request.tags)),
        asked=tuple(asked[:ASKED]),
        distinct_asked=len(asked),
        callers=_ranked(Counter(request.caller for request in requests if request.caller)),
        outside=outside,
        senders=tuple(senders[:SENDERS]),
        distinct_senders=len(senders),
        direct=sum(1 for request in requests if request.direct),
        pattern=_pattern(requests, outside, senders[0].count if senders else 0, scanned),
        turned_away=sum(1 for request in requests if request.turned_away),
        scanners=len(scanners),
        scanned=scanned,
        scanned_passed=sum(1 for sender in scanners for request in by_ip[sender.ip] if passed(request)),
        previewed=tuple(WouldDeny(policy, rule, count) for (policy, rule), count in _ranked(previewed)),
    )


# ----- who reads the stores ---------------------------------------------------------

FOLDERS = 5
AGENTS = 3


@dataclass(frozen=True)
class Reader:
    """One reader of the stores' files ("" = nobody signed in): how many of
    its reads were `answered` and `refused`, the distinct `items` it read,
    the stores and the folders it read most (a folder named with its store),
    the keys it signed in with, where it read from and with what, and the
    place its account belongs to ("" = unknown)."""

    name: str
    kind: ReaderKind
    answered: int
    refused: int
    items: int
    stores: tuple[tuple[str, int], ...]
    folders: tuple[tuple[str, int], ...]
    keys: tuple[str, ...]
    addresses: tuple[tuple[str, int], ...]
    distinct_addresses: int
    agents: tuple[tuple[str, int], ...]
    first: datetime
    last: datetime
    home: str = ""


@dataclass(frozen=True)
class ReadersDigest:
    """Who read the stores over [start, end), the ones worth a look first:
    answered without signing in, then signed in with a key, then the busiest.
    `since` is the oldest of the newest reads: with `capped`, older ones
    exist beyond it and the busiest readers' counts are lower bounds; the
    strangers' are whole unless `strangers_capped`."""

    start: datetime
    end: datetime
    total: int
    answered: int
    capped: bool
    since: datetime | None
    strangers_capped: bool
    readers: tuple[Reader, ...]
    log: ReadLog
    problem: str = ""


def merged_reads(sample: ReadSample) -> list[DataRead]:
    """The sample's reads and its strangers', each read once."""
    seen: set[str] = set()
    found: list[DataRead] = []
    for read in (*sample.reads, *sample.strangers):
        if read.id and read.id in seen:
            continue
        seen.add(read.id)
        found.append(read)
    return found


def _folder(read: DataRead) -> str:
    folder, slash, _ = read.item.rpartition("/")
    return f"{read.store}/{folder}{slash}"


def _reader(name: str, reads: list[DataRead]) -> Reader:
    answered = [read for read in reads if read.answered]
    addresses = _ranked(Counter(read.address for read in reads if read.address))
    return Reader(
        name=name,
        kind=reads[0].kind,
        answered=len(answered),
        refused=len(reads) - len(answered),
        items=len({(read.store, read.item) for read in answered if read.item}),
        stores=_ranked(Counter(read.store for read in answered)),
        folders=_ranked(Counter(_folder(read) for read in answered if read.item))[:FOLDERS],
        keys=tuple(sorted({read.key for read in reads if read.key})),
        addresses=addresses[:SENDERS],
        distinct_addresses=len(addresses),
        agents=_ranked(Counter(read.agent for read in reads if read.agent))[:AGENTS],
        first=min(read.at for read in reads),
        last=max(read.at for read in reads),
        home=next((read.home for read in reads if read.home), ""),
    )


def _reader_order(reader: Reader) -> tuple:
    open_ = reader.kind is ReaderKind.ANONYMOUS and reader.answered > 0
    return (not open_, not reader.keys, -reader.answered, -reader.refused, reader.name)


def readers_digest(sample: ReadSample, start: datetime, end: datetime) -> ReadersDigest:
    """Who read what over the interval, one Reader per account."""
    reads = merged_reads(sample)
    by_reader: dict[str, list[DataRead]] = {}
    for read in reads:
        by_reader.setdefault(read.reader, []).append(read)
    readers = sorted((_reader(name, items) for name, items in by_reader.items()), key=_reader_order)
    return ReadersDigest(
        start=start,
        end=end,
        total=len(reads),
        answered=sum(1 for read in reads if read.answered),
        capped=sample.capped,
        since=min((read.at for read in sample.reads), default=None),
        strangers_capped=sample.strangers_capped,
        readers=tuple(readers),
        log=sample.log,
        problem=sample.problem,
    )


def fronted(door: Door, routes: RouteMap) -> Door:
    """The door with what the gateways in front of it ask. A sign-in counts
    only when every route to the service asks for one: a route without it is
    a way in that asks nothing. Unknown, with the reason, when the routes of
    the door's place could not be read."""
    place = door.surface.scope
    if place in routes.unread:
        return replace(door, gateway=None, gateway_detail=routes.unread[place])
    sign_ins = {route.sign_in for route in routes.routes if route.service == door.surface}
    if sign_ins and "" not in sign_ins:
        return replace(door, gateway=Access.SIGN_IN, gateway_detail=min(sign_ins))
    return replace(door, gateway=Access.OPEN, gateway_detail="")
