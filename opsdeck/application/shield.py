"""Use cases of the shield context: each source's surfaces and what stands
out on them, the changes to its access and defenses, who is refused, what
reaches its services past the gateways, what is behind one surface's requests,
what one address did across every source, who reads the files of its stores
and whether a source lets more in than it did when its doors, routes and
readers were last accepted."""

import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

from opsdeck.domain.common import utc_now
from opsdeck.domain.errors import DomainError, ExternalServiceError, NotFoundError, ValidationError
from opsdeck.domain.shield import (
    REQUEST_MEASURES,
    Door,
    Level,
    Measure,
    Policy,
    Route,
    RouteMap,
    SecurityChange,
    ShieldFrame,
    ShieldOverview,
    ShieldProvider,
    ShieldWindow,
    Signal,
    Stores,
    Surface,
    SurfaceRole,
    client_address,
    shield_window,
)
from opsdeck.domain.shield_exposure import (
    READERS,
    BaselineRepository,
    Entrance,
    Exposure,
    ExposureChange,
    accept,
    exposures,
    known_readers,
    observe,
    pending,
    reader_exposures,
)
from opsdeck.domain.shield_rules import (
    AddressTrail,
    Breakdown,
    DirectDigest,
    ReadersDigest,
    RefusedDigest,
    breakdown,
    by_urgency,
    digest,
    direct_digest,
    flagged,
    fronted,
    judge,
    merged_reads,
    readers_digest,
    signal_measure,
    trail,
)
from opsdeck.domain.sources import Feature, Source, SourceKind, SourceRepository

KEPT_MAX = 256  # readings kept at most; the expired ones go when it is reached
# Reads at most to meet a source's readers the first time: each one reads past
# the readers already met, and a busy project's week can take ten.
MEET_ROUNDS = 12


@dataclass(frozen=True)
class ChangeLog:
    """The changes to a source's access and defenses made in [start, end)."""

    start: datetime
    end: datetime
    changes: tuple[SecurityChange, ...]


@dataclass(frozen=True)
class Standing:
    """How a source stands over the last hour: its signals by level and the
    doors, routes and readers that let more in than what was accepted
    (`exposure`), or why it could not be read."""

    source_id: str
    signals: tuple[Signal, ...] = ()  # the most urgent first
    exposure: tuple[ExposureChange, ...] = ()  # the openings, the most urgent first
    problem: str = ""

    @property
    def alerts(self) -> int:
        return self._at(Level.ALERT)

    @property
    def watches(self) -> int:
        return self._at(Level.WATCH)

    def _at(self, level: Level) -> int:
        levels = [item.level for item in self.signals] + [item.level for item in self.exposure]
        return levels.count(level)


@dataclass(frozen=True)
class Entrances:
    """How requests get into a source's services: each service's door, with
    what its gateways ask, and the routes through the gateways. `unread` says
    why the routes of a place could not be read ("" is the source's own).
    `policies` say how each protection policy is set up: its rules and what
    weakens it. `changes` are the doors, routes and policies that differ from
    what was accepted, whichever window found them."""

    doors: tuple[Door, ...] = ()
    routes: tuple[Route, ...] = ()
    unread: Mapping[str, str] = field(default_factory=dict)
    changes: tuple[ExposureChange, ...] = ()
    policies: tuple[Policy, ...] = ()


@dataclass(frozen=True)
class Readers:
    """Who read the files of a source's stores over a window, and the
    changes still waiting to be accepted, its new readers among them."""

    digest: ReadersDigest
    changes: tuple[ExposureChange, ...] = ()


@dataclass(frozen=True)
class SurfaceReport:
    """What is behind one surface's requests that ended as `measure` (None =
    however they ended), and where the provider's console shows them."""

    surface: Surface
    measure: Measure | None
    breakdown: Breakdown
    logs_url: str = ""


@dataclass(frozen=True)
class BlockCommand:
    """The command that makes one protection policy deny an address."""

    policy: str
    command: str


@dataclass(frozen=True)
class SourceTrail:
    """What an address did in one source, or why that could not be read."""

    source: Source
    trail: AddressTrail | None = None
    commands: tuple[BlockCommand, ...] = ()
    problem: str = ""


@dataclass(frozen=True)
class AddressReport:
    """One address over a window, in every source the shield can read."""

    address: str
    window: ShieldWindow
    sources: tuple[SourceTrail, ...]


def _request_measure(value: Measure | str | None) -> Measure | None:
    """One of the ways a request ends, or None for all of them."""
    if value is None or value == "":
        return None
    try:
        measure = Measure(value)
    except ValueError:
        measure = None
    if measure not in REQUEST_MEASURES:
        allowed = ", ".join(item.value for item in REQUEST_MEASURES)
        raise ValidationError(f"The measure must be one of {allowed}")
    return measure


def _stretch(
    since: datetime | None, until: datetime | None, window: ShieldWindow
) -> tuple[datetime, datetime] | None:
    """The stretch of the window asked for; None = the whole of it."""
    if since is None and until is None:
        return None
    if since is None or until is None:
        raise ValidationError("A stretch needs both its start and its end")
    if since.tzinfo is None or until.tzinfo is None:
        raise ValidationError("A stretch needs times with a time zone")
    if not timedelta(0) < until - since <= window.span:
        raise ValidationError("A stretch must end after it starts and be no longer than the window")
    return since, until


def _with_evidence(
    provider: ShieldProvider, source: Source, frame: ShieldFrame, now: datetime, signal: Signal
) -> Signal:
    """The signal with the place where the provider's console shows what its
    surface logged over the stretch that stands out: what a defender opens
    first. A surface whose logs cannot be told apart gets none."""
    start, end = signal.span(frame, now)
    try:
        url = provider.requests_url(source, signal.surface, signal_measure(signal.kind), start, end)
    except ValidationError:
        return signal
    return replace(signal, logs_url=url)


class ShieldService:
    """Reads through the provider of the source's kind.

    Every reading is kept for `min_interval`, so the tab, its auto refresh and
    the badge share one read of a source however often they ask: the load on
    the backends stays bounded by the number of sources. Metrics take a
    couple of minutes to arrive, so a frame ends `lag` before now instead of
    showing its last buckets half empty.
    """

    def __init__(
        self,
        providers: Mapping[SourceKind, ShieldProvider],
        sources: SourceRepository,
        baselines: BaselineRepository,
        clock: Callable[[], datetime] = utc_now,
        min_interval: timedelta = timedelta(seconds=60),
        lag: timedelta = timedelta(minutes=2),
        changes_span: timedelta = timedelta(days=7),
        refused_limit: int = 1000,
        address_limit: int = 1000,
        direct_limit: int = 1000,
        behind_limit: int = 500,
        reads_limit: int = 1000,
        readers_span: timedelta = timedelta(days=7),
        doors_interval: timedelta = timedelta(minutes=10),
        workers: int = 4,
    ):
        self._providers = providers
        self._sources = sources
        self._baselines = baselines
        self._clock = clock
        self._min_interval = min_interval
        self._lag = lag
        self._changes_span = changes_span
        self._refused_limit = refused_limit
        self._address_limit = address_limit
        self._direct_limit = direct_limit
        self._behind_limit = behind_limit
        self._reads_limit = reads_limit
        self._readers_span = readers_span
        self._doors_interval = doors_interval
        self._workers = workers
        self._kept: dict[tuple, tuple[datetime, object]] = {}
        self._reading: dict[tuple, threading.Lock] = {}
        self._lock = threading.Lock()
        self._observing = threading.Lock()

    def overview(self, source_id: str, window: ShieldWindow | str) -> ShieldOverview:
        source, provider = self._source(source_id)
        chosen = shield_window(window)

        def read(now: datetime) -> ShieldOverview:
            frame = ShieldFrame.ending(chosen, now - self._lag)
            elsewhere = self._watched_elsewhere(source)
            reported = provider.traffic(source, frame)
            surfaces = tuple(traffic for traffic in reported if traffic.surface.scope not in elsewhere)
            judged = {traffic.surface: tuple(judge(traffic, chosen)) for traffic in surfaces}
            found = [
                _with_evidence(provider, source, frame, now, signal)
                for traffic in surfaces
                for signal in flagged(traffic, judged[traffic.surface])
            ]
            return ShieldOverview(source, frame, surfaces, tuple(by_urgency(found)), now, judged)

        return self._kept_or_read(("overview", source.id, chosen), read)

    def changes(self, source_id: str) -> ChangeLog:
        """The last week's changes, newest first, whatever window is on screen:
        they are few, and one made days ago may explain today's traffic."""
        source, provider = self._source(source_id)

        def read(now: datetime) -> ChangeLog:
            start = now - self._changes_span
            return ChangeLog(start, now, tuple(provider.changes(source, start, now)))

        return self._kept_or_read(("changes", source.id), read)

    def refused(self, source_id: str, window: ShieldWindow | str) -> RefusedDigest:
        """Who was refused over the window and what they asked for, from the
        newest `refused_limit` failed requests."""
        source, provider = self._source(source_id)
        chosen = shield_window(window)

        def read(now: datetime) -> RefusedDigest:
            start = now - chosen.span
            return digest(provider.refused(source, start, now, self._refused_limit), start, now)

        return self._kept_or_read(("refused", source.id, chosen), read)

    def doors(self, source_id: str, window: ShieldWindow | str) -> Entrances:
        """How requests get into what the window's overview shows: the door of
        each service and database, the routes through the gateways, which also say what
        the gateways in front of a service ask, and the rules of each
        protection policy. They change rarely, so one
        reading is kept for `doors_interval` and shared by every window
        showing the same surfaces. Each new reading is compared with the
        source's baselines, and what differs from them comes along."""
        source, provider = self._source(source_id)
        self.stores(source.id)  # so that the changes below include the stores'
        surfaces = tuple(traffic.surface for traffic in self.overview(source.id, window).surfaces)
        doored = tuple(
            surface for surface in surfaces if surface.role in (SurfaceRole.SERVICE, SurfaceRole.DATABASE)
        )
        fronts = tuple(surface for surface in surfaces if surface.role is not SurfaceRole.DATABASE)
        guards = tuple(surface for surface in surfaces if surface.role is SurfaceRole.PROTECTION)
        if not doored and not fronts:
            return Entrances(changes=self._changes(source))

        def read(now: datetime) -> Entrances:
            with ThreadPoolExecutor(max_workers=3) as pool:
                asked = pool.submit(provider.routes, source, fronts) if fronts else None
                judged = pool.submit(provider.policies, source, guards) if guards else None
                doors = provider.doors(source, doored) if doored else []
                routes = asked.result() if asked else RouteMap()
                policies = tuple(judged.result()) if judged else ()
            # only a service has gateways in front of it
            doors = [
                fronted(door, routes) if door.surface.role is SurfaceRole.SERVICE else door for door in doors
            ]
            places = {""} | {surface.scope for surface in fronts} if fronts else set()
            self._observe(source, exposures(doors, routes, places, policies=policies), now)
            return Entrances(tuple(doors), tuple(routes.routes), dict(routes.unread), policies=policies)

        key = ("doors", source.id, frozenset(surfaces))
        return replace(self._kept_or_read(key, read, self._doors_interval), changes=self._changes(source))

    def stores(self, source_id: str) -> Stores:
        """Every store of the source's place, whatever its traffic and the
        window: the list is whole, so a store new in it is news. Kept for
        `doors_interval` like the doors, and compared with the baselines
        each time it is read; a list that could not be read compares nothing."""
        source, provider = self._source(source_id)

        def read(now: datetime) -> Stores:
            found = provider.stores(source)
            if found.listed:
                self._observe(source, exposures((store.door for store in found.stores), listed=[""]), now)
            return found

        return self._kept_or_read(("stores", source.id), read, self._doors_interval)

    def readers(self, source_id: str, window: ShieldWindow | str) -> Readers:
        """Who read the files of the source's stores over the window, from the
        newest `reads_limit` reads and the newest `reads_limit` of the
        strangers, the readers and keys the baselines do not know yet. Each
        reading is compared with the baselines, where a reader new to the
        list is news. The list is first made from the last `readers_span`,
        read until no stranger is left, so that whoever reads once a week is
        not news on the first day. Nothing is compared while reads are not
        logged, or cannot be read."""
        source, provider = self._source(source_id)
        chosen = shield_window(window)

        def read(now: datetime) -> ReadersDigest:
            start = now - chosen.span
            with self._lock:  # two windows read at once must not meet the readers twice
                meeting = self._reading.setdefault(("meet", source.id), threading.Lock())
            with meeting:
                if Entrance.place(of=READERS).key not in {
                    item.key for item in self._baselines.of_source(source.id)
                }:
                    self._meet_readers(source, provider, now)
            readers, keys = known_readers(self._baselines.of_source(source.id))
            sample = provider.reads(source, start, now, self._reads_limit, readers, keys)
            if not sample.problem and sample.log.logged:
                self._observe(source, reader_exposures(merged_reads(sample)), now)
            return readers_digest(sample, start, now)

        found = self._kept_or_read(("readers", source.id, chosen), read)
        return Readers(found, self._changes(source))

    def _meet_readers(self, source: Source, provider: ShieldProvider, now: datetime) -> None:
        """The first list of a source's readers: everyone who read over the
        last `readers_span`, each round reading past the ones already met."""
        start = now - self._readers_span
        readers: set[str] = set()
        keys: set[str] = set()
        met = []
        for _ in range(MEET_ROUNDS):
            sample = provider.reads(source, start, now, self._reads_limit, readers, keys)
            if sample.problem or not sample.log.logged:
                return
            found = [read for read in merged_reads(sample) if read.answered]
            met += found
            names = {read.reader for read in found}
            used = {read.key for read in found if read.key}
            if not sample.strangers_capped or (names <= readers and used <= keys):
                break
            readers |= names
            keys |= used
        self._observe(source, reader_exposures(met), now)

    def accept(self, source_id: str, keys: Sequence[str]) -> tuple[ExposureChange, ...]:
        """Takes what the named doors and routes let in now as what the user
        accepts, so they stop standing out; answers the changes still waiting."""
        source, _ = self._source(source_id)
        chosen = set(keys)
        with self._observing:
            now = self._clock()
            waiting = [item for item in self._baselines.of_source(source.id) if item.pending]
            accepted = {item.key: accept(item, now) for item in waiting if item.key in chosen}
            self._baselines.save([item for item in accepted.values() if item is not None])
            self._baselines.delete(source.id, [key for key, item in accepted.items() if item is None])
        return self._changes(source)

    def _observe(self, source: Source, seen: Sequence[Exposure], now: datetime) -> None:
        # one reading at a time: two windows of a source may be read at once
        with self._observing:
            found = observe(source.id, self._baselines.of_source(source.id), seen, now)
            self._baselines.save(found.saved)
            self._baselines.delete(source.id, found.deleted)

    def _changes(self, source: Source) -> tuple[ExposureChange, ...]:
        return tuple(pending(self._baselines.of_source(source.id)))

    def direct(self, source_id: str, window: ShieldWindow | str) -> DirectDigest:
        """What reached the source's services by their own address over the
        window, past the gateways and the policies in front of them, from the
        newest `direct_limit` such requests."""
        source, provider = self._source(source_id)
        chosen = shield_window(window)

        def read(now: datetime) -> DirectDigest:
            start = now - chosen.span
            return direct_digest(provider.direct(source, start, now, self._direct_limit), start, now)

        return self._kept_or_read(("direct", source.id, chosen), read)

    def behind(
        self,
        source_id: str,
        surface: Surface,
        measure: Measure | str | None,
        window: ShieldWindow | str,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> SurfaceReport:
        """What one surface was asked for over the window and by whom, from
        its newest `behind_limit` requests that ended as `measure` (None =
        all of them): what a defender reads next when a measure stands out.
        With `since` and `until`, only that stretch of the window is read:
        the newest requests of the whole window may all have come after it.
        A database logs no requests, and a surface living in another place
        writes its logs there, where this source does not read."""
        source, provider = self._source(source_id)
        chosen = shield_window(window)
        ended = _request_measure(measure)
        stretch = _stretch(since, until, chosen)
        if surface.role is SurfaceRole.DATABASE:
            raise ValidationError("A database logs no requests to look into")
        if surface.scope:
            known = self._at(source, surface.scope)
            raise ValidationError(
                f"'{surface.name}' lives in '{surface.scope}', which writes its own logs: "
                + (
                    f"turn the shield on for '{known.name}' to look into its requests"
                    if known is not None
                    else "add it as a project to look into its requests"
                )
            )

        def read(now: datetime) -> SurfaceReport:
            start, end = stretch or (now - chosen.span, now)
            sample = provider.requests_of(source, surface, ended, start, end, self._behind_limit)
            url = provider.requests_url(source, surface, ended, start, end)
            return SurfaceReport(surface, ended, breakdown(sample, start, end), url)

        return self._kept_or_read(("behind", source.id, surface, ended, chosen, stretch), read)

    def address(self, address: str, window: ShieldWindow | str) -> AddressReport:
        """What one address did over the window in every source, from its
        newest `address_limit` requests in each: answered ones included, which
        the refused never show. A source that cannot be read says why."""
        ip = client_address(address)
        chosen = shield_window(window)
        sources = self._watched()

        def read(source: Source) -> SourceTrail:
            try:
                return self._kept_or_read(
                    ("address", source.id, ip, chosen), lambda now: self._trail(source, ip, chosen, now)
                )
            except ExternalServiceError as error:
                return SourceTrail(source, problem=str(error))

        if not sources:
            return AddressReport(ip, chosen, ())
        with ThreadPoolExecutor(max_workers=min(self._workers, len(sources))) as pool:
            return AddressReport(ip, chosen, tuple(pool.map(read, sources)))

    def _trail(self, source: Source, address: str, window: ShieldWindow, now: datetime) -> SourceTrail:
        provider = self._providers[source.kind]
        start = now - window.span
        sample = provider.requests_from(source, address, start, now, self._address_limit)
        found = trail(sample, start, now, window.bucket)
        commands = (
            BlockCommand(verdict.name, provider.block_command(source, address, verdict.name))
            for verdict in found.policies
        )
        return SourceTrail(source, found, tuple(command for command in commands if command.command))

    def standing(self) -> list[Standing]:
        """Every source over the last hour, for the badge and the notifications.
        A source that cannot be read says why instead of failing the others."""
        # a source turned off keeps its baselines: turned on again, it is no news
        self._baselines.keep_sources([source.id for source in self._sources.list_all()])
        sources = self._watched()
        if not sources:
            return []
        with ThreadPoolExecutor(max_workers=min(self._workers, len(sources))) as pool:
            return [found for found in pool.map(self._standing, sources) if found is not None]

    def _standing(self, source: Source) -> Standing | None:
        """None for a source removed or turned off while the round ran: it
        is left out instead of failing the others."""
        try:
            return self._standing_of(source)
        except DomainError:
            return None

    def _standing_of(self, source: Source) -> Standing:
        self.stores(source.id)  # whole lists, read whatever the traffic says
        with suppress(ExternalServiceError):  # a reading that fails says so in the tab
            self.readers(source.id, ShieldWindow.H1)
        try:
            overview = self.overview(source.id, ShieldWindow.H1)
        except ExternalServiceError as error:
            return Standing(source.id, exposure=self._openings(source), problem=str(error))
        with suppress(ExternalServiceError):  # what earlier readings found still stands
            self.doors(source.id, ShieldWindow.H1)
        return Standing(source.id, signals=overview.signals, exposure=self._openings(source))

    def _openings(self, source: Source) -> tuple[ExposureChange, ...]:
        return tuple(item for item in self._changes(source) if item.level is not Level.INFO)

    def _watched_elsewhere(self, source: Source) -> set[str]:
        """The places the other sources of this kind watch. A provider may
        report surfaces living outside the source's own place (`Surface.scope`);
        one that another source watches is shown there, where its logs are
        read too, instead of twice."""
        return {
            place
            for other in self._watched()
            if other.id != source.id and other.kind is source.kind
            for place in other.config.values()
        }

    def _at(self, source: Source, place: str) -> Source | None:
        """Another source of this kind that is at `place`, read or not."""
        return next(
            (
                other
                for other in self._sources.list_all()
                if other.id != source.id and other.kind is source.kind and place in other.config.values()
            ),
            None,
        )

    def _watched(self) -> list[Source]:
        """The sources the shield reads: of a kind it has a provider for and
        not turned off for it."""
        return [
            source
            for source in self._sources.list_all()
            if source.kind in self._providers and source.feeds(Feature.SHIELD)
        ]

    def _source(self, source_id: str) -> tuple[Source, ShieldProvider]:
        source = self._sources.get(source_id)
        if source is None:
            raise NotFoundError(f"Project '{source_id}' not found")
        provider = self._providers.get(source.kind)
        if provider is None:
            raise ValidationError(f"The shield cannot read projects of kind '{source.kind}'")
        if not source.feeds(Feature.SHIELD):
            raise ValidationError(f"The shield is turned off for '{source.name}'")
        return source, provider

    def _kept_or_read[T](
        self, key: tuple, read: Callable[[datetime], T], interval: timedelta | None = None
    ) -> T:
        """The reading kept under `key` while it is fresh (`interval`, else
        `min_interval`), else a new one. Two callers asking at once wait for
        one read instead of making two."""
        with self._lock:
            reading = self._reading.setdefault(key, threading.Lock())
        with reading:
            now = self._clock()
            kept = self._kept.get(key)
            if kept is not None and now - kept[0] < (interval or self._min_interval):
                return kept[1]  # type: ignore[return-value]
            value = read(now)
            self._kept[key] = (now, value)
        self._forget(now)
        return value

    def _forget(self, now: datetime) -> None:
        """Drops the expired readings once many are kept: every address looked
        up, and every surface looked into, adds its own, unlike the sources and
        windows, which are few."""
        with self._lock:
            if len(self._kept) <= KEPT_MAX:
                return
            longest = max(self._min_interval, self._doors_interval)
            for key in [key for key, (at, _) in self._kept.items() if now - at >= longest]:
                del self._kept[key]
                self._reading.pop(key, None)
