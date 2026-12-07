"""Use cases of the shield context: each source's surfaces and what stands
out on them, the changes to its access and defenses, who is refused, what
reaches its services past the gateways and what one address did across every
source."""

import threading
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta

from opsdeck.domain.common import utc_now
from opsdeck.domain.errors import ExternalServiceError, NotFoundError, ValidationError
from opsdeck.domain.logs import LogSource, LogSourceKind, LogSourceRepository
from opsdeck.domain.shield import (
    Door,
    Level,
    SecurityChange,
    ShieldFrame,
    ShieldOverview,
    ShieldProvider,
    ShieldWindow,
    Signal,
    SurfaceRole,
    client_address,
    shield_window,
)
from opsdeck.domain.shield_rules import (
    AddressTrail,
    DirectDigest,
    RefusedDigest,
    by_urgency,
    digest,
    direct_digest,
    signals,
    trail,
)

KEPT_MAX = 256  # readings kept at most; the expired ones go when it is reached


@dataclass(frozen=True)
class ChangeLog:
    """The changes to a source's access and defenses made in [start, end)."""

    start: datetime
    end: datetime
    changes: tuple[SecurityChange, ...]


@dataclass(frozen=True)
class Standing:
    """How a source stands over the last hour: its signals by level, or why
    it could not be read."""

    source_id: str
    signals: tuple[Signal, ...] = ()  # the most urgent first
    problem: str = ""

    @property
    def alerts(self) -> int:
        return sum(1 for signal in self.signals if signal.level is Level.ALERT)

    @property
    def watches(self) -> int:
        return sum(1 for signal in self.signals if signal.level is Level.WATCH)


@dataclass(frozen=True)
class BlockCommand:
    """The command that makes one protection policy deny an address."""

    policy: str
    command: str


@dataclass(frozen=True)
class SourceTrail:
    """What an address did in one source, or why that could not be read."""

    source: LogSource
    trail: AddressTrail | None = None
    commands: tuple[BlockCommand, ...] = ()
    problem: str = ""


@dataclass(frozen=True)
class AddressReport:
    """One address over a window, in every source the shield can read."""

    address: str
    window: ShieldWindow
    sources: tuple[SourceTrail, ...]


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
        providers: Mapping[LogSourceKind, ShieldProvider],
        sources: LogSourceRepository,
        clock: Callable[[], datetime] = utc_now,
        min_interval: timedelta = timedelta(seconds=60),
        lag: timedelta = timedelta(minutes=2),
        changes_span: timedelta = timedelta(days=7),
        refused_limit: int = 1000,
        address_limit: int = 1000,
        direct_limit: int = 1000,
        doors_interval: timedelta = timedelta(minutes=10),
        workers: int = 4,
    ):
        self._providers = providers
        self._sources = sources
        self._clock = clock
        self._min_interval = min_interval
        self._lag = lag
        self._changes_span = changes_span
        self._refused_limit = refused_limit
        self._address_limit = address_limit
        self._direct_limit = direct_limit
        self._doors_interval = doors_interval
        self._workers = workers
        self._kept: dict[tuple, tuple[datetime, object]] = {}
        self._reading: dict[tuple, threading.Lock] = {}
        self._lock = threading.Lock()

    def overview(self, source_id: str, window: ShieldWindow | str) -> ShieldOverview:
        source, provider = self._source(source_id)
        chosen = shield_window(window)

        def read(now: datetime) -> ShieldOverview:
            frame = ShieldFrame.ending(chosen, now - self._lag)
            elsewhere = self._watched_elsewhere(source)
            reported = provider.traffic(source, frame)
            surfaces = tuple(traffic for traffic in reported if traffic.surface.scope not in elsewhere)
            found = [signal for traffic in surfaces for signal in signals(traffic, chosen)]
            return ShieldOverview(source, frame, surfaces, tuple(by_urgency(found)), read_at=now)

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

    def doors(self, source_id: str, window: ShieldWindow | str) -> tuple[Door, ...]:
        """How each service of the window's overview lets requests in. Doors
        change rarely, so one reading is kept for `doors_interval` and shared
        by every window showing the same services."""
        source, provider = self._source(source_id)
        services = tuple(
            traffic.surface
            for traffic in self.overview(source.id, window).surfaces
            if traffic.surface.role is SurfaceRole.SERVICE
        )
        if not services:
            return ()
        return self._kept_or_read(
            ("doors", source.id, frozenset(services)),
            lambda _: tuple(provider.doors(source, services)),
            self._doors_interval,
        )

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

    def address(self, address: str, window: ShieldWindow | str) -> AddressReport:
        """What one address did over the window in every source, from its
        newest `address_limit` requests in each: answered ones included, which
        the refused never show. A source that cannot be read says why."""
        ip = client_address(address)
        chosen = shield_window(window)
        sources = [source for source in self._sources.list_all() if source.kind in self._providers]

        def read(source: LogSource) -> SourceTrail:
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

    def _trail(self, source: LogSource, address: str, window: ShieldWindow, now: datetime) -> SourceTrail:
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
        sources = [source for source in self._sources.list_all() if source.kind in self._providers]
        if not sources:
            return []
        with ThreadPoolExecutor(max_workers=min(self._workers, len(sources))) as pool:
            return list(pool.map(self._standing, sources))

    def _standing(self, source: LogSource) -> Standing:
        try:
            overview = self.overview(source.id, ShieldWindow.H1)
        except ExternalServiceError as error:
            return Standing(source.id, problem=str(error))
        return Standing(source.id, signals=overview.signals)

    def _watched_elsewhere(self, source: LogSource) -> set[str]:
        """The places the other sources of this kind watch. A provider may
        report surfaces living outside the source's own place (`Surface.scope`);
        one that another source watches is shown there, where its logs are
        read too, instead of twice."""
        return {
            place
            for other in self._sources.list_all()
            if other.id != source.id and other.kind is source.kind
            for place in other.config.values()
        }

    def _source(self, source_id: str) -> tuple[LogSource, ShieldProvider]:
        source = self._sources.get(source_id)
        if source is None:
            raise NotFoundError(f"Log source '{source_id}' not found")
        provider = self._providers.get(source.kind)
        if provider is None:
            raise ValidationError(f"The shield cannot read log sources of kind '{source.kind}'")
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
        up adds its own, unlike the sources and windows, which are few."""
        with self._lock:
            if len(self._kept) <= KEPT_MAX:
                return
            longest = max(self._min_interval, self._doors_interval)
            for key in [key for key, (at, _) in self._kept.items() if now - at >= longest]:
                del self._kept[key]
                self._reading.pop(key, None)
