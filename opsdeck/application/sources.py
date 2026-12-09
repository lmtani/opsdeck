"""Use cases of the sources (the UI's projects): the list every feature
reads, and whether a source can be read before it is saved."""

from collections.abc import Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

from opsdeck.domain.errors import ExternalServiceError, NotFoundError, ValidationError
from opsdeck.domain.logs import LogFilterRepository
from opsdeck.domain.sources import (
    Feature,
    FeatureCheck,
    Source,
    SourceChecker,
    SourceKind,
    SourceReport,
    SourceRepository,
)

type Checkers = Mapping[Feature, Mapping[SourceKind, SourceChecker]]


def _by_name(sources: list[Source]) -> list[Source]:
    return sorted(sources, key=lambda source: (source.name.casefold(), source.created_at, source.id))


class SourceService:
    """Sources are listed by name. Names are unique (case-insensitive), so a
    filter's source reads unambiguously in the sidebar and in imports."""

    def __init__(
        self,
        sources: SourceRepository,
        filters: LogFilterRepository,
        checkers: Checkers | None = None,
    ):
        self._sources = sources
        self._filters = filters
        self._checkers = checkers or {}

    def check_source(
        self, kind: SourceKind | str, config: Mapping[str, str], off: Iterable[Feature | str] = ()
    ) -> SourceReport:
        """Whether a source with this configuration could be read, before it
        is saved: one answer per feature it feeds, asked side by side. A
        configuration missing a required field is a ValidationError."""
        source = Source.new(name="check", kind=kind, config=config, off=off)
        wanted = [feature for feature in Feature if source.feeds(feature)]
        if not wanted:
            return SourceReport(())
        with ThreadPoolExecutor(max_workers=len(wanted)) as pool:
            return SourceReport(tuple(pool.map(lambda feature: self._check(source, feature), wanted)))

    def _check(self, source: Source, feature: Feature) -> FeatureCheck:
        checker = self._checkers.get(feature, {}).get(source.kind)
        if checker is None:  # nothing to ask: this build does not read it
            return FeatureCheck(feature, ok=True)
        try:
            found = checker.check(source)
        except ExternalServiceError as error:
            return FeatureCheck(feature, ok=False, message=str(error))
        return FeatureCheck(feature, found.ok, found.message, found.notes)

    def list_sources(self) -> list[Source]:
        return _by_name(self._sources.list_all())

    def create_source(
        self,
        name: str,
        kind: SourceKind | str,
        config: Mapping[str, str],
        off: Iterable[Feature | str] = (),
    ) -> Source:
        source = Source.new(name=name, kind=kind, config=config, off=off)
        self._check_name_free(source)
        self._sources.save(source)
        return source

    def update_source(
        self,
        source_id: str,
        name: str,
        config: Mapping[str, str],
        off: Iterable[Feature | str] | None = None,
    ) -> Source:
        """`off` None keeps the features as they are. The logs cannot be
        turned off while a filter still reads the source."""
        saved = self._get(source_id)
        had_logs = saved.feeds(Feature.LOGS)
        source = replace(saved)  # a copy: nothing changes unless every rule holds
        source.update(name=name, config=config, off=off)
        self._check_name_free(source)
        if had_logs and not source.feeds(Feature.LOGS):  # only the turning off is refused
            used = self._filters_of(source)
            if used:
                raise ValidationError(
                    f"{_count(used)} still use{'s' if used == 1 else ''} '{source.name}';"
                    " move or remove them before turning its logs off"
                )
        self._sources.save(source)
        return source

    def delete_source(self, source_id: str) -> None:
        source = self._get(source_id)
        used = self._filters_of(source)
        if used:
            raise ValidationError(
                f"{_count(used)} still use{'s' if used == 1 else ''} '{source.name}';"
                " move or remove them first"
            )
        self._sources.delete(source.id)

    def _filters_of(self, source: Source) -> int:
        return sum(1 for item in self._filters.list_all() if item.source_id == source.id)

    def _get(self, source_id: str) -> Source:
        source = self._sources.get(source_id)
        if source is None:
            raise NotFoundError(f"Project '{source_id}' not found")
        return source

    def _check_name_free(self, source: Source) -> None:
        wanted = source.name.casefold()
        others = (other for other in self._sources.list_all() if other.id != source.id)
        if any(other.name.casefold() == wanted for other in others):
            raise ValidationError(f"There is already a project named '{source.name}'")


def _count(filters: int) -> str:
    return f"{filters} filter{'s' if filters > 1 else ''}"
