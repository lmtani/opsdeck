"""Sources: the places OpsDeck watches, which the UI calls projects.

A source is one place in a cloud (today a Google Cloud project). Its `kind`
picks the adapters that talk to it, one per feature that reads sources: the
logs, the shield and the alerts today. A source feeds every feature unless it is turned
off for some (`off`), so a feature added later reads the sources already
there.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import StrEnum
from typing import Protocol

from opsdeck.domain.common import new_id, utc_now
from opsdeck.domain.errors import ValidationError
from opsdeck.domain.repository import Repository

MAX_NAME = 80


class SourceKind(StrEnum):
    GCP = "gcp"  # Google Cloud, one project per source


# the configuration each kind needs, all required text
SOURCE_CONFIG: dict[SourceKind, tuple[str, ...]] = {
    SourceKind.GCP: ("project",),
}


class Feature(StrEnum):
    """A part of OpsDeck that reads sources."""

    LOGS = "logs"
    SHIELD = "shield"
    ALERTS = "alerts"


def _clean(text: str | None) -> str:
    return (text or "").strip()


def _kind(value) -> SourceKind:
    try:
        return SourceKind(value)
    except ValueError:
        raise ValidationError(f"Unknown kind of project: '{value}'") from None


def _check_name(name: str) -> None:
    if not name.strip():
        raise ValidationError("Name is required")
    if len(name) > MAX_NAME:
        raise ValidationError(f"Name must be at most {MAX_NAME} characters")


def _config(kind: SourceKind, config: Mapping[str, str] | None) -> dict[str, str]:
    """The kind's configuration, trimmed; anything else is dropped."""
    given = config or {}
    return {
        key: _clean(value) if isinstance(value := given.get(key), str) else "" for key in SOURCE_CONFIG[kind]
    }


def _check_config(kind: SourceKind, config: Mapping[str, str]) -> None:
    for key in SOURCE_CONFIG[kind]:
        value = config.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValidationError(f"{key.capitalize()} is required")
    unknown = set(config) - set(SOURCE_CONFIG[kind])
    if unknown:
        raise ValidationError(f"Unknown setting '{sorted(unknown)[0]}'")


def _features(values: Iterable[Feature | str] | None) -> list[Feature]:
    """The features named, each once and in their own order."""
    if isinstance(values, str):
        raise ValidationError("The features turned off must be a list")
    named = set()
    for value in values or ():
        try:
            named.add(Feature(value))
        except ValueError:
            raise ValidationError(f"Unknown feature: '{value}'") from None
    return [feature for feature in Feature if feature in named]


@dataclass
class Source:
    """A place OpsDeck watches: a kind of backend plus its configuration (for
    GCP, the project). Its kind cannot change after creation, since the
    filters saved on it are written in that kind's language. `off` names the
    features that leave it out.
    """

    id: str
    name: str
    kind: SourceKind
    config: dict[str, str]
    created_at: datetime = field(default_factory=utc_now)
    off: list[Feature] = field(default_factory=list)

    def __post_init__(self):
        self.kind = _kind(self.kind)
        _check_config(self.kind, self.config)
        _check_name(self.name)
        self.off = _features(self.off)

    @classmethod
    def new(
        cls,
        name: str,
        kind: SourceKind | str,
        config: Mapping[str, str],
        off: Iterable[Feature | str] = (),
    ) -> "Source":
        source_kind = _kind(kind)
        return cls(
            id=new_id(),
            name=_clean(name),
            kind=source_kind,
            config=_config(source_kind, config),
            off=_features(off),
        )

    def update(
        self, name: str, config: Mapping[str, str], off: Iterable[Feature | str] | None = None
    ) -> None:
        """Rename, replace the configuration and, when given, the features
        turned off; id, kind and created_at stay."""
        clean_name, clean_config = _clean(name), _config(self.kind, config)
        clean_off = self.off if off is None else _features(off)
        replace(self, name=clean_name, config=clean_config)  # validates before anything changes
        self.name, self.config, self.off = clean_name, clean_config, clean_off

    def feeds(self, feature: Feature) -> bool:
        """Whether `feature` reads this source."""
        return feature not in self.off

    def same_place(self, kind: SourceKind | str, config: Mapping[str, str]) -> bool:
        """Whether `kind` + `config` describe this very source (imports reuse it)."""
        try:
            other = _kind(kind)
        except ValidationError:
            return False
        return other is self.kind and _config(other, config) == self.config


@dataclass(frozen=True)
class SourceCheck:
    """Whether a feature can read a source. `message` says why not, or, when
    it can, what looks off (e.g. no entries lately: maybe the wrong project);
    `notes` are the parts of it that could not be read, one sentence each,
    saying what to grant."""

    ok: bool
    message: str = ""
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class FeatureCheck:
    """What one feature answered about a source."""

    feature: Feature
    ok: bool
    message: str = ""
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class SourceReport:
    """Whether a source can be read, feature by feature (the ones it feeds)."""

    checks: tuple[FeatureCheck, ...]

    @property
    def ok(self) -> bool:
        return all(check.ok for check in self.checks)


class SourceChecker(Protocol):
    """What a feature's adapter for one kind of source answers before the
    source is saved (the LogProvider, the ShieldProvider and the AlertProvider
    are one each)."""

    def check(self, source: Source) -> SourceCheck: ...


class SourceRepository(Repository[Source]):
    """Sources, by id."""
