"""Whether a source lets more in than it used to: every door, every route
and every protection policy is reduced to the few facts worth comparing over time, the facts the user last
accepted are kept as a baseline, and a later reading that differs is a change
to look at until it is accepted.

Pure: the facts come from the doors and routes a ShieldProvider read, and the
baselines live behind the BaselineRepository port. The first reading of a
door is its baseline and says nothing, since a provider only reports the
surfaces with traffic and a quiet service is not a new one. Routes are read
whole per place, and so are the stores, which are listed whatever their
traffic: one that appears in a list already known is news, and one missing
from a list just read is gone.

The readers of the stores' files are kept the same way, as a list that only
grows: a reader is news once the list is known, a reader who stops reading
is not gone, and a key one of them signs in with is added to what it had.
"""

from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from enum import StrEnum

from opsdeck.domain.shield import (
    Access,
    DataRead,
    Door,
    Level,
    Policy,
    Reach,
    ReaderKind,
    RouteMap,
    Surface,
    SurfaceRole,
)

Facts = Mapping[str, str | tuple[str, ...]]

# An informational change (something closed, or changed without letting more
# in) is accepted by itself after this long: it asked for nothing.
SETTLE = timedelta(days=7)

STORES = "stores"  # the place entrance of a list of stores, as opposed to routes
READERS = "readers"  # the place entrance of the readers of the stores

# How much each value of a fact lets in: a higher one is an opening.
_RANKED: dict[str, dict[str, int]] = {
    "access": {Access.IDENTITY: 0, Access.SIGN_IN: 0, Access.OPEN: 1},
    "reach": {Reach.INTERNAL: 0, Reach.GATEWAY: 1, Reach.LISTED: 2, Reach.ANYWHERE: 3},
    "gateway": {Access.SIGN_IN: 0, Access.OPEN: 1},
}
_GUARDS = ("policy", "sign_in")  # a value stands guard; "" = nothing does
# List facts: every item lets more in or weakens what is there, so one added
# is an opening, except in the lists below, whose items stand guard: there
# the opening is an item removed.
_GUARD_LISTS = ("enforced",)


class EntranceKind(StrEnum):
    DOOR = "door"
    ROUTE = "route"
    PLACE = "place"  # a place whose routes (or stores) were read whole, so a new one there is news
    READER = "reader"  # an account that reads the stores' files ("" = nobody signed in)


class Shift(StrEnum):
    OPENED = "opened"  # it lets more in than before
    CLOSED = "closed"  # it lets less in
    CHANGED = "changed"  # different, neither more nor less


@dataclass(frozen=True)
class Entrance:
    """What is watched for changes: a door (`surface`), a route (`gateway`,
    its own `name`, the `scope` it lives in), a place (`scope`), whose
    `name` says what was read whole there ("" its routes, `STORES` its
    stores, `READERS` who reads them) or a reader (`name`)."""

    kind: EntranceKind
    surface: Surface | None = None
    gateway: str = ""
    name: str = ""
    scope: str = ""

    def __post_init__(self):
        if not isinstance(self.kind, EntranceKind):
            object.__setattr__(self, "kind", EntranceKind(self.kind))

    @classmethod
    def door(cls, surface: Surface) -> "Entrance":
        return cls(EntranceKind.DOOR, surface, scope=surface.scope)

    @classmethod
    def route(cls, gateway: str, name: str, scope: str = "") -> "Entrance":
        return cls(EntranceKind.ROUTE, gateway=gateway, name=name, scope=scope)

    @classmethod
    def place(cls, scope: str = "", of: str = "") -> "Entrance":
        return cls(EntranceKind.PLACE, name=of, scope=scope)

    @classmethod
    def reader(cls, name: str, scope: str = "") -> "Entrance":
        return cls(EntranceKind.READER, name=name, scope=scope)

    @property
    def listed_in(self) -> "Entrance | None":
        """The place entrance of the whole list it belongs to: a route's
        place, a store's list, the readers'. None for what is only read when
        it has traffic."""
        if self.kind is EntranceKind.ROUTE:
            return Entrance.place(self.scope)
        if self.kind is EntranceKind.READER:
            return Entrance.place(self.scope, READERS)
        if self.surface is not None and self.surface.role is SurfaceRole.STORAGE:
            return Entrance.place(self.scope, STORES)
        return None

    @property
    def accumulates(self) -> bool:
        """Whether a reading tells only part of it: a reader read today says
        nothing about the ones who did not read, nor about the keys it did
        not use today."""
        return self.kind is EntranceKind.READER

    @property
    def key(self) -> str:
        """Its identity within a source."""
        if self.surface is not None:
            parts: tuple[str, ...] = (self.surface.role, self.surface.platform, self.surface.name)
        else:
            parts = (self.gateway, self.name)
        return "|".join((self.kind, self.scope, *parts))


@dataclass(frozen=True)
class Exposure:
    """What one entrance lets in, as one reading found it."""

    entrance: Entrance
    facts: Facts = field(default_factory=dict)


@dataclass(frozen=True)
class Baseline:
    """One entrance of a source over time: the facts last `accepted` (None =
    it was not there) and the `current` ones (None = it is gone).
    `noticed_at` says since when they differ; None = they do not."""

    source_id: str
    entrance: Entrance
    accepted: Facts | None
    accepted_at: datetime
    current: Facts | None
    noticed_at: datetime | None = None

    @property
    def key(self) -> str:
        return self.entrance.key

    @property
    def pending(self) -> bool:
        return self.noticed_at is not None


@dataclass(frozen=True)
class Drift:
    """One fact that is no longer what was accepted. A list fact names the
    `items` added (an opening) or removed (a closing), the other way around
    for a list of what stands guard (a policy's enforced rules); any other
    its value `before` and `after`, "" being none."""

    fact: str
    shift: Shift
    before: str = ""
    after: str = ""
    items: tuple[str, ...] = ()


@dataclass(frozen=True)
class ExposureChange:
    """An entrance that differs from what was accepted. `level` is an alert
    when it now stands open to anyone and did not before, a watch for any
    other opening, and informational otherwise. `facts` are the current ones
    (the accepted ones of an entrance that is `gone`)."""

    entrance: Entrance
    shift: Shift
    level: Level
    noticed_at: datetime
    drifts: tuple[Drift, ...] = ()
    appeared: bool = False
    gone: bool = False
    facts: Facts = field(default_factory=dict)

    @property
    def key(self) -> str:
        return self.entrance.key


class BaselineRepository(ABC):
    """Keeps the baselines, one per source and entrance."""

    @abstractmethod
    def of_source(self, source_id: str) -> list[Baseline]: ...

    @abstractmethod
    def save(self, baselines: Sequence[Baseline]) -> None:
        """Writes each one over what is kept for its source and entrance."""

    @abstractmethod
    def delete(self, source_id: str, keys: Sequence[str]) -> None: ...

    @abstractmethod
    def keep_sources(self, source_ids: Sequence[str]) -> None:
        """Drops the baselines of every other source."""


# ----- what a reading says ----------------------------------------------------------


def surface_text(surface: Surface | None) -> str:
    """A surface as a fact's value."""
    if surface is None:
        return ""
    return f"{surface.platform} {surface.name}" + (f" ({surface.scope})" if surface.scope else "")


def _door_facts(door: Door) -> dict[str, str | tuple[str, ...]]:
    facts: dict[str, str | tuple[str, ...]] = {"cautions": tuple(sorted(set(door.cautions)))}
    if door.access is not None:
        facts["access"] = door.access.value
    if door.reach is not None:
        facts["reach"] = door.reach.value
    if door.surface.role is SurfaceRole.DATABASE:
        facts["networks"] = tuple(sorted(set(door.networks)))
    elif door.gateway is not None:
        facts["gateway"] = door.gateway.value
    return facts


_NO_ROUTES = RouteMap()


def exposures(
    doors: Iterable[Door],
    routes: RouteMap = _NO_ROUTES,
    places: Iterable[str] = (),
    listed: Iterable[str] = (),
    policies: Iterable[Policy] = (),
) -> list[Exposure]:
    """What a reading found: every door that could be read and, of each of
    `places` whose routes could, the place itself and its routes. `listed`
    are the places whose stores were all listed: each of them, and every
    store there even when its permissions could not be read, since what
    could be read still counts and a store missing from the list is gone.
    Of each of `policies` that could be read, the rules it enforces: one
    that stops turning requests away (put in preview, removed, turned into
    an allow) lets more in. What a rule matches is not compared."""
    whole = set(listed)
    found = [
        Exposure(Entrance.door(door.surface), _door_facts(door))
        for door in doors
        if door.access or (door.surface.role is SurfaceRole.STORAGE and door.surface.scope in whole)
    ]
    found.extend(
        Exposure(
            Entrance.door(policy.surface),
            {"enforced": tuple(sorted(rule.name for rule in policy.rules if rule.guards))},
        )
        for policy in policies
        if policy.read
    )
    found.extend(Exposure(Entrance.place(place, STORES)) for place in sorted(whole))
    read = {place for place in places if place not in routes.unread}
    found.extend(Exposure(Entrance.place(place)) for place in sorted(read))
    for route in routes.routes:
        if route.scope not in read:
            continue
        facts = {"policy": route.policy, "sign_in": route.sign_in, "service": surface_text(route.service)}
        found.append(Exposure(Entrance.route(route.gateway, route.name, route.scope), facts))
    return found


def reader_exposures(reads: Iterable[DataRead]) -> list[Exposure]:
    """The readers' list, read, and every reader who was answered, with the
    keys it signed in with. A reader who was only refused read nothing."""
    keys: dict[str, set[str]] = {}
    kinds: dict[str, ReaderKind] = {}
    for read in reads:
        if read.answered:
            keys.setdefault(read.reader, set()).update([read.key] if read.key else [])
            kinds.setdefault(read.reader, read.kind)
    found = [Exposure(Entrance.place(of=READERS))]
    found.extend(
        Exposure(Entrance.reader(name), {"kind": kinds[name].value, "keys": tuple(sorted(keys[name]))})
        for name in sorted(keys)
    )
    return found


def known_readers(baselines: Iterable[Baseline]) -> tuple[set[str], set[str]]:
    """The readers a source's baselines know, accepted or not, and every key
    they were seen with: whoever else reads is a stranger."""
    readers: set[str] = set()
    keys: set[str] = set()
    for baseline in baselines:
        if baseline.entrance.kind is not EntranceKind.READER:
            continue
        readers.add(baseline.entrance.name)
        for facts in (baseline.accepted, baseline.current):
            found = (facts or {}).get("keys", ())
            keys.update(found if isinstance(found, tuple) else (found,))
    return readers, keys


# ----- what changed -----------------------------------------------------------------


def _scalar(fact: str, before: str, after: str) -> Shift:
    if fact in _RANKED:
        ranks = _RANKED[fact]
        was, now = ranks.get(before, 0), ranks.get(after, 0)
        return Shift.OPENED if now > was else Shift.CLOSED if now < was else Shift.CHANGED
    if fact in _GUARDS and not after:
        return Shift.OPENED
    if fact in _GUARDS and not before:
        return Shift.CLOSED
    return Shift.CHANGED


def drifts(accepted: Facts, current: Facts) -> tuple[Drift, ...]:
    """The facts both readings know that differ. One that either side lacks
    is unknown there, and says nothing."""
    found: list[Drift] = []
    for fact in sorted(set(accepted) & set(current)):
        before, after = accepted[fact], current[fact]
        if before == after:
            continue
        if isinstance(before, tuple) or isinstance(after, tuple):
            was = (before,) if isinstance(before, str) else before
            now = (after,) if isinstance(after, str) else after
            added = tuple(item for item in now if item not in was)
            removed = tuple(item for item in was if item not in now)
            more, less = (
                (Shift.CLOSED, Shift.OPENED) if fact in _GUARD_LISTS else (Shift.OPENED, Shift.CLOSED)
            )
            if added:
                found.append(Drift(fact, more, items=added))
            if removed:
                found.append(Drift(fact, less, items=removed))
        else:
            found.append(Drift(fact, _scalar(fact, before, after), before, after))
    return tuple(found)


def _guarded(facts: Facts) -> bool:
    """`Door.guarded`, from the facts."""
    if facts.get("access") in (Access.IDENTITY, Access.SIGN_IN):
        return True
    return facts.get("gateway") == Access.SIGN_IN and facts.get("reach") in (Reach.GATEWAY, Reach.INTERNAL)


def stands_open(entrance: Entrance, facts: Facts | None) -> bool:
    """Whether anyone on the internet gets to it: a database any network may
    connect to, a service or a store that asks nobody anything and is not
    internal, a route with neither a policy nor a sign-in, files read by
    nobody signed in."""
    if facts is None:
        return False
    if entrance.kind is EntranceKind.ROUTE:
        return not facts.get("policy") and not facts.get("sign_in")
    if entrance.kind is EntranceKind.READER:
        return facts.get("kind") == ReaderKind.ANONYMOUS
    if entrance.surface is None or "reach" not in facts:
        return False
    if entrance.surface.role is SurfaceRole.DATABASE:
        return facts["reach"] == Reach.ANYWHERE
    return "access" in facts and not _guarded(facts) and facts["reach"] != Reach.INTERNAL


def change(baseline: Baseline) -> ExposureChange | None:
    """What differs in a baseline whose current facts are not the accepted
    ones, None when nothing does. A new reader is worth a look, and one who
    read without signing in is an alert."""
    if baseline.noticed_at is None:
        return None
    entrance, accepted, current = baseline.entrance, baseline.accepted, baseline.current
    if accepted is None and current is None:
        return None
    if accepted is None or current is None:
        opened = accepted is None
        level = Level.INFO
        if opened and stands_open(entrance, current):
            # a new door standing open is as bad as one that opened
            level = Level.ALERT if entrance.kind is not EntranceKind.ROUTE else Level.WATCH
        elif opened and entrance.kind is EntranceKind.READER:
            level = Level.WATCH
        return ExposureChange(
            entrance,
            Shift.OPENED if opened else Shift.CLOSED,
            level,
            baseline.noticed_at,
            appeared=opened,
            gone=not opened,
            facts=dict(current if current is not None else accepted or {}),
        )
    found = drifts(accepted, current)
    if not found:
        return None
    shifts = {drift.shift for drift in found}
    shift = next(shift for shift in (Shift.OPENED, Shift.CLOSED, Shift.CHANGED) if shift in shifts)
    level = Level.INFO
    if shift is Shift.OPENED:
        wider = entrance.kind is EntranceKind.DOOR and not stands_open(entrance, accepted)
        level = Level.ALERT if wider and stands_open(entrance, current) else Level.WATCH
    return ExposureChange(entrance, shift, level, baseline.noticed_at, found, facts=dict(current))


def pending(baselines: Iterable[Baseline]) -> list[ExposureChange]:
    """The changes waiting to be accepted: the most urgent first, then the
    newest."""
    found = [item for item in map(change, baselines) if item is not None]
    return sorted(found, key=lambda item: (-item.level.rank, -item.noticed_at.timestamp(), item.key))


def accept(baseline: Baseline, now: datetime) -> Baseline | None:
    """The baseline with its current facts accepted; None when the entrance
    is gone, so that nothing is left to keep."""
    if baseline.current is None:
        return None
    return replace(baseline, accepted=baseline.current, accepted_at=now, noticed_at=None)


@dataclass(frozen=True)
class Observation:
    """What a reading does to a source's baselines."""

    saved: tuple[Baseline, ...] = ()
    deleted: tuple[str, ...] = ()  # keys


def _known(entrance: Entrance, kept: Facts | None, facts: Facts) -> dict[str, str | tuple[str, ...]]:
    """The facts of a reading, a fact it could not tell staying as it was;
    for what a reading tells only part of, the items of a list fact are
    added to the ones kept."""
    known = {**(kept or {}), **facts}
    if entrance.accumulates and kept:
        for fact, value in facts.items():
            was = kept.get(fact)
            if isinstance(value, tuple) and isinstance(was, tuple):
                known[fact] = tuple(sorted({*was, *value}))
    return known


def observe(source_id: str, kept: Iterable[Baseline], seen: Iterable[Exposure], now: datetime) -> Observation:
    """Compares a reading with the baselines of its source. What is seen for
    the first time becomes its own baseline, except a route, a store or a
    reader in a list read before (`Entrance.listed_in`): that one appeared.
    A route or a store missing from a list just read is gone; any other
    door missing says nothing, since only the surfaces with traffic are
    read, and neither does a reader. Informational changes older than
    `SETTLE` are accepted."""
    before = {baseline.key: baseline for baseline in kept}
    after: dict[str, Baseline | None] = {}
    found = {exposure.entrance.key: exposure for exposure in seen}
    lists = {key for key, exposure in found.items() if exposure.entrance.kind is EntranceKind.PLACE}
    for key, exposure in found.items():
        entrance = exposure.entrance
        baseline = before.get(key)
        if baseline is None:
            listed_in = entrance.listed_in
            news = listed_in is not None and listed_in.key in before
            facts = dict(exposure.facts)
            after[key] = Baseline(
                source_id, entrance, None if news else facts, now, facts, now if news else None
            )
            continue
        facts = _known(entrance, baseline.current, exposure.facts)
        if facts == baseline.current:
            continue
        if baseline.accepted is not None and not drifts(baseline.accepted, facts):
            # back to what was accepted, or a fact told for the first time
            after[key] = replace(baseline, accepted=facts, current=facts, noticed_at=None)
        else:
            after[key] = replace(baseline, current=facts, noticed_at=now)
    for key, baseline in before.items():
        listed_in = baseline.entrance.listed_in
        if listed_in is None or listed_in.key not in lists or key in found or baseline.entrance.accumulates:
            continue
        if baseline.accepted is None:
            after[key] = None  # it came and went before anyone accepted it
        elif baseline.current is not None:
            after[key] = replace(baseline, current=None, noticed_at=now)
    for key, baseline in {**before, **after}.items():
        if baseline is None or baseline.noticed_at is None or now - baseline.noticed_at < SETTLE:
            continue
        told = change(baseline)
        if told is None or told.level is Level.INFO:
            after[key] = accept(baseline, now)
    return Observation(
        tuple(baseline for baseline in after.values() if baseline is not None),
        tuple(key for key, baseline in after.items() if baseline is None),
    )
