"""Row <-> entity mapping for the SQL repositories.

Rows hold only plain values (str, int, bool, list of str): enums become
their values and datetimes ISO-8601 UTC text on the way out, and both are
rebuilt on the way in. The feed's lists, a source's config and the features
it is off for stay lists and a dict here; the SQL repository turns them into text itself. Settings
are name/value text rows, so their booleans and numbers are parsed back.
"""

from dataclasses import asdict, fields

from opsdeck.domain.common import EPOCH, format_timestamp, parse_timestamp
from opsdeck.domain.github import EventKind, GithubFeed
from opsdeck.domain.links import Link
from opsdeck.domain.logs import Freshness, LogFilter
from opsdeck.domain.settings import AppSettings
from opsdeck.domain.shield import Surface
from opsdeck.domain.shield_exposure import Baseline, Entrance, Facts
from opsdeck.domain.sources import Feature, Source, SourceKind


def _text(value) -> str:
    return format_timestamp(value) if value else ""


def _created_at(row: dict):
    # rows written before validation existed could hold ''; keep them sortable
    return parse_timestamp(row.get("created_at")) or EPOCH


def link_to_row(link: Link) -> dict:
    row = asdict(link)
    row["created_at"] = _text(link.created_at)
    return row


def row_to_link(row: dict) -> Link:
    values = dict(row)
    values["created_at"] = _created_at(row)
    return Link(**values)


def filter_to_row(log_filter: LogFilter) -> dict:
    row = asdict(log_filter)
    row["freshness"] = log_filter.freshness.value
    row["watch"] = bool(log_filter.watch)
    row["last_seen_at"] = _text(log_filter.last_seen_at)
    row["created_at"] = _text(log_filter.created_at)
    return row


def row_to_filter(row: dict) -> LogFilter:
    values = dict(row)
    values["freshness"] = Freshness(values.get("freshness") or Freshness.H1)
    values["watch"] = bool(values.get("watch"))  # TINYINT(1) comes back as int
    values["last_seen_at"] = parse_timestamp(values.get("last_seen_at"))
    values["created_at"] = _created_at(row)
    return LogFilter(**values)


def source_to_row(source: Source) -> dict:
    row = asdict(source)
    row["kind"] = source.kind.value
    row["created_at"] = _text(source.created_at)
    row["features_off"] = [feature.value for feature in row.pop("off")]
    return row


def row_to_source(row: dict) -> Source:
    values = dict(row)
    values["kind"] = SourceKind(values["kind"])
    values["config"] = dict(values.get("config") or {})
    values["created_at"] = _created_at(row)
    # a feature this version does not know (a row written by a newer one) is left out
    known = {feature.value for feature in Feature}
    values["off"] = [name for name in values.pop("features_off", None) or [] if name in known]
    return Source(**values)


def feed_to_row(feed: GithubFeed) -> dict:
    row = asdict(feed)
    row["event_kinds"] = [kind.value for kind in feed.event_kinds]
    row["hide_own"] = bool(feed.hide_own)
    row["hide_bots"] = bool(feed.hide_bots)
    row["last_seen_at"] = _text(feed.last_seen_at)
    row["created_at"] = _text(feed.created_at)
    return row


def row_to_feed(row: dict) -> GithubFeed:
    values = dict(row)
    values["repos"] = list(values.get("repos") or [])
    values["event_kinds"] = [EventKind(kind) for kind in values.get("event_kinds") or []]
    # MySQL hands TINYINT(1) back as int
    values["hide_own"] = bool(values.get("hide_own"))
    values["hide_bots"] = bool(values.get("hide_bots"))
    values["last_seen_at"] = parse_timestamp(values.get("last_seen_at"))
    values["created_at"] = _created_at(row)
    return GithubFeed(**values)


def _facts_to_row(facts: Facts | None) -> dict | None:
    if facts is None:
        return None
    return {name: list(value) if isinstance(value, tuple) else value for name, value in facts.items()}


def _row_to_facts(value) -> Facts | None:
    if not isinstance(value, dict):
        return None
    return {
        str(name): tuple(str(item) for item in fact) if isinstance(fact, list) else str(fact)
        for name, fact in value.items()
    }


def baseline_to_row(baseline: Baseline) -> dict:
    """The entrance and the facts stay dicts (None = not there) here."""
    entrance = baseline.entrance
    surface = entrance.surface
    return {
        "source_id": baseline.source_id,
        "entrance": {
            "kind": entrance.kind.value,
            "surface": [surface.role.value, surface.platform, surface.name] if surface else None,
            "gateway": entrance.gateway,
            "name": entrance.name,
            "scope": entrance.scope,
        },
        "accepted": _facts_to_row(baseline.accepted),
        "accepted_at": _text(baseline.accepted_at),
        "current": _facts_to_row(baseline.current),
        "noticed_at": _text(baseline.noticed_at),
    }


def row_to_baseline(row: dict) -> Baseline:
    told = dict(row["entrance"])
    scope = str(told.get("scope") or "")
    surface = told.get("surface")
    entrance = Entrance(
        told["kind"],
        Surface(surface[0], surface[1], surface[2], scope) if surface else None,
        str(told.get("gateway") or ""),
        str(told.get("name") or ""),
        scope,
    )
    return Baseline(
        row["source_id"],
        entrance,
        _row_to_facts(row.get("accepted")),
        parse_timestamp(row.get("accepted_at")) or EPOCH,
        _row_to_facts(row.get("current")),
        parse_timestamp(row.get("noticed_at")),
    )


def values_to_settings(values: dict) -> AppSettings:
    """Unknown names are ignored (a preference that no longer exists) and
    missing ones keep their default."""
    known = {}
    for field in fields(AppSettings):
        if field.name not in values:
            continue
        value = values[field.name]
        if isinstance(field.default, bool):
            value = str(value).strip().lower() in ("1", "true")
        elif isinstance(field.default, int):  # stored as text
            try:
                value = int(value)
            except (TypeError, ValueError):
                continue
        known[field.name] = value
    return AppSettings(**known)
