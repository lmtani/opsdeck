"""Whether a source lets more in than it used to: every door and every route
is reduced to the few facts worth comparing over time, the facts the user last
accepted are kept as a baseline, and a later reading that differs is a change
to look at until it is accepted.

Pure: the facts come from the doors and routes a ShieldProvider read, and the
baselines live behind the BaselineRepository port. The first reading of a
door is its baseline and says nothing, since a provider only reports the
surfaces with traffic and a quiet service is not a new one. Routes are read
whole per place, so a route that appears in a place already known is news.
"""

from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from enum import StrEnum

from opsdeck.domain.shield import Access, Door, Level, Reach, RouteMap, Surface, SurfaceRole

Facts = Mapping[str, str | tuple[str, ...]]

# An informational change (something closed, or changed without letting more
# in) is accepted by itself after this long: it asked for nothing.
SETTLE = timedelta(days=7)

# How much each value of a fact lets in: a higher one is an opening.
_RANKED: dict[str, dict[str, int]] = {
    "access": {Access.IDENTITY: 0, Access.SIGN_IN: 0, Access.OPEN: 1},
    "reach": {Reach.INTERNAL: 0, Reach.GATEWAY: 1, Reach.LISTED: 2, Reach.ANYWHERE: 3},
    "gateway": {Access.SIGN_IN: 0, Access.OPEN: 1},
}
_GUARDS = ("policy", "sign_in")  # a value stands guard; "" = nothing does
_LISTS = ("networks", "cautions")  # every item lets more in, or weakens what is there


class EntranceKind(StrEnum):
    DOOR = "door"
    ROUTE = "route"
    PLACE = "place"  # a place whose routes have been read, so a new one there is news


class Shift(StrEnum):
    OPENED = "opened"  # it lets more in than before
    CLOSED = "closed"  # it lets less in
    CHANGED = "changed"  # different, neither more nor less


@dataclass(frozen=True)
class Entrance:
    """What is watched for changes: a door (`surface`), a route (`gateway`,
    its own `name`, the `scope` it lives in) or a place (`scope`)."""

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
    def place(cls, scope: str = "") -> "Entrance":
        return cls(EntranceKind.PLACE, scope=scope)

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
    `items` added (an opening) or removed (a closing); any other its value
    `before` and `after`, "" being none."""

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


def exposures(doors: Iterable[Door], routes: RouteMap, places: Iterable[str]) -> list[Exposure]:
    """What a reading of `places` found: every door that could be read and,
    of each place whose routes could, the place itself and its routes."""
    found = [Exposure(Entrance.door(door.surface), _door_facts(door)) for door in doors if door.access]
    read = {place for place in places if place not in routes.unread}
    found.extend(Exposure(Entrance.place(place)) for place in sorted(read))
    for route in routes.routes:
        if route.scope not in read:
            continue
        facts = {"policy": route.policy, "sign_in": route.sign_in, "service": surface_text(route.service)}
        found.append(Exposure(Entrance.route(route.gateway, route.name, route.scope), facts))
    return found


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
            if added:
                found.append(Drift(fact, Shift.OPENED, items=added))
            if removed:
                found.append(Drift(fact, Shift.CLOSED, items=removed))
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
    connect to, a service that asks nobody anything and is not internal, a
    route with neither a policy nor a sign-in."""
    if facts is None:
        return False
    if entrance.kind is EntranceKind.ROUTE:
        return not facts.get("policy") and not facts.get("sign_in")
    if entrance.surface is None or "reach" not in facts:
        return False
    if entrance.surface.role is SurfaceRole.DATABASE:
        return facts["reach"] == Reach.ANYWHERE
    return "access" in facts and not _guarded(facts) and facts["reach"] != Reach.INTERNAL


def change(baseline: Baseline) -> ExposureChange | None:
    """What differs in a baseline whose current facts are not the accepted
    ones, None when nothing does."""
    if baseline.noticed_at is None:
        return None
    entrance, accepted, current = baseline.entrance, baseline.accepted, baseline.current
    if accepted is None and current is None:
        return None
    if accepted is None or current is None:
        opened = accepted is None
        bare = opened and stands_open(entrance, current)
        return ExposureChange(
            entrance,
            Shift.OPENED if opened else Shift.CLOSED,
            Level.WATCH if bare else Level.INFO,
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


def _known(kept: Facts | None, facts: Facts) -> dict[str, str | tuple[str, ...]]:
    """The facts of a reading, a fact it could not tell staying as it was."""
    return {**(kept or {}), **facts}


def observe(source_id: str, kept: Iterable[Baseline], seen: Iterable[Exposure], now: datetime) -> Observation:
    """Compares a reading with the baselines of its source. What is seen for
    the first time becomes its own baseline, except a route in a place whose
    routes were read before: that one appeared. A route missing from a place
    just read is gone; a door missing says nothing, since only the surfaces
    with traffic are read. Informational changes older than `SETTLE` are
    accepted."""
    before = {baseline.key: baseline for baseline in kept}
    after: dict[str, Baseline | None] = {}
    found = {exposure.entrance.key: exposure for exposure in seen}
    places = {
        exposure.entrance.scope for exposure in found.values() if exposure.entrance.kind is EntranceKind.PLACE
    }
    for key, exposure in found.items():
        entrance = exposure.entrance
        baseline = before.get(key)
        if baseline is None:
            news = entrance.kind is EntranceKind.ROUTE and Entrance.place(entrance.scope).key in before
            facts = dict(exposure.facts)
            after[key] = Baseline(
                source_id, entrance, None if news else facts, now, facts, now if news else None
            )
            continue
        facts = _known(baseline.current, exposure.facts)
        if facts == baseline.current:
            continue
        if baseline.accepted is not None and not drifts(baseline.accepted, facts):
            # back to what was accepted, or a fact told for the first time
            after[key] = replace(baseline, accepted=facts, current=facts, noticed_at=None)
        else:
            after[key] = replace(baseline, current=facts, noticed_at=now)
    for key, baseline in before.items():
        entrance = baseline.entrance
        if entrance.kind is not EntranceKind.ROUTE or entrance.scope not in places or key in found:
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
