"""The SQL adapter on a real SQLite file: migrations, the repositories'
upsert/delete semantics and the schema/migration agreement. With
OPSDECK_TEST_MYSQL_URL (a server URL whose database may be dropped, e.g.
mysql+pymysql://root:1234@127.0.0.1:13306/opsdeck_test) the same tests also
run on MySQL, whose upsert is spelled differently."""

import os
from datetime import timedelta

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

from opsdeck.domain.github import EventKind, GithubFeed
from opsdeck.domain.links import Link
from opsdeck.domain.logs import Freshness, LogFilter
from opsdeck.domain.settings import AppSettings
from opsdeck.domain.shield import Surface, SurfaceRole
from opsdeck.domain.shield_exposure import Baseline, Entrance
from opsdeck.domain.sources import Feature, Source
from opsdeck.infrastructure.persistence.sql import (
    SqlBaselineRepository,
    SqlGithubFeedRepository,
    SqlLinkRepository,
    SqlLogFilterRepository,
    SqlSettingsRepository,
    SqlSourceRepository,
    create_database_engine,
    run_migrations,
)
from opsdeck.infrastructure.persistence.sql.migrations import _config
from opsdeck.infrastructure.persistence.sql.tables import metadata
from tests.fakes import ts

MYSQL_URL = os.environ.get("OPSDECK_TEST_MYSQL_URL", "")
LEGACY = {"links", "sources", "log_filters", "github_feeds", "settings"}


def _drop_mysql_database(url: str) -> None:
    parsed = make_url(url)
    server = create_engine(parsed.set(database=""))
    with server.begin() as connection:
        connection.execute(text(f"DROP DATABASE IF EXISTS `{parsed.database}`"))
    server.dispose()


@pytest.fixture(params=["sqlite", "mysql"])
def engine(request, tmp_path):
    if request.param == "mysql":
        if not MYSQL_URL:
            pytest.skip("set OPSDECK_TEST_MYSQL_URL to run on MySQL")
        _drop_mysql_database(MYSQL_URL)
        url = MYSQL_URL
    else:
        url = f"sqlite:///{tmp_path / 'nested' / 'opsdeck.db'}"
    engine = create_database_engine(url)
    assert run_migrations(engine) == ["0001", "0002", "0003", "0004"]
    yield engine
    engine.dispose()
    if request.param == "mysql":
        _drop_mysql_database(MYSQL_URL)


def test_migrations_build_exactly_the_declared_schema(engine):
    assert run_migrations(engine) == []  # nothing pending the second time
    with engine.connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), metadata) == []
        assert MigrationContext.configure(connection).get_current_revision() == "0004"


def test_a_database_of_the_plain_sql_migrations_is_adopted(tmp_path):
    """Built by 0001-0008: stamped at the baseline, nothing recreated, then
    brought to the head."""
    engine = create_database_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    # the tables those migrations built; the later ones are for the migrations to add
    metadata.create_all(engine, tables=[table for table in metadata.sorted_tables if table.name in LEGACY])
    with engine.begin() as connection:
        # the sources were the logs' own table, feeding every feature
        connection.execute(text("ALTER TABLE sources DROP COLUMN features_off"))
        connection.execute(text("ALTER TABLE sources RENAME TO log_sources"))
        connection.execute(
            text("INSERT INTO log_sources (id, name, kind, config) VALUES (:id, 'prod', 'gcp', :config)"),
            {"id": "s" * 32, "config": '{"project": "p"}'},
        )
        # the baseline links table still had the command card columns
        connection.execute(text("ALTER TABLE links ADD COLUMN kind VARCHAR(16) NOT NULL DEFAULT 'url'"))
        connection.execute(text("ALTER TABLE links ADD COLUMN command VARCHAR(1024) NOT NULL DEFAULT ''"))
        connection.execute(text("CREATE TABLE schema_migrations (version VARCHAR(255) PRIMARY KEY)"))
        for number in range(1, 9):
            connection.execute(text("INSERT INTO schema_migrations VALUES (:v)"), {"v": f"000{number}_x.sql"})
        connection.execute(text("DELETE FROM schema_migrations WHERE version = '0008_x.sql'"))
        connection.execute(text("INSERT INTO schema_migrations VALUES ('0008_add_log_filter_watch.sql')"))
        connection.execute(
            text("INSERT INTO links (id, title, url, image_url) VALUES (:id, 'kept', 'https://x', '')"),
            {"id": "k" * 32},
        )

    assert run_migrations(engine) == ["0002", "0003", "0004"]
    assert [link.title for link in SqlLinkRepository(engine).list_all()] == ["kept"]
    assert [(source.name, source.off) for source in SqlSourceRepository(engine).list_all()] == [("prod", [])]
    assert "schema_migrations" not in inspect(engine).get_table_names()


def test_command_cards_are_deleted_with_their_columns(tmp_path, caplog):
    """0002: OpsDeck no longer runs commands, so command cards go."""
    engine = create_database_engine(f"sqlite:///{tmp_path / 'cards.db'}")
    with engine.begin() as connection:
        command.upgrade(_config(connection), "0001")
        for id_, title, kind in (("a", "Console", "url"), ("b", "IGV", "command")):
            connection.execute(
                text(
                    "INSERT INTO links (id, title, url, kind, command, image_url)"
                    " VALUES (:id, :title, 'https://x', :kind, 'igv.sh', '')"
                ),
                {"id": id_ * 32, "title": title, "kind": kind},
            )
    with caplog.at_level("WARNING", logger="opsdeck.migrations"):
        assert run_migrations(engine) == ["0002", "0003", "0004"]
    assert "IGV" in caplog.text
    assert [link.title for link in SqlLinkRepository(engine).list_all()] == ["Console"]
    assert {"kind", "command"}.isdisjoint(c["name"] for c in inspect(engine).get_columns("links"))


def test_a_database_left_at_an_older_plain_sql_migration_is_refused(tmp_path):
    engine = create_database_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE schema_migrations (version VARCHAR(255) PRIMARY KEY)"))
        connection.execute(text("INSERT INTO schema_migrations VALUES ('0006_add_github_feeds.sql')"))
    with pytest.raises(RuntimeError, match="older schema"):
        run_migrations(engine)


def test_links_save_updates_in_place_and_delete_reports_a_hit(engine):
    links = SqlLinkRepository(engine)
    first = Link.new(title="Wiki", url="https://wiki.example")
    second = Link.new(title="Console", url="https://console.cloud.google.com")
    second.created_at = first.created_at + timedelta(seconds=1)
    links.save(first)
    links.save(second)

    first.title, first.position = "Wiki 2", 3
    original = first.created_at
    first.created_at = original + timedelta(days=1)  # an upsert never rewrites created_at
    links.save(first)
    stored = links.get(first.id)
    assert (stored.title, stored.position, stored.created_at) == ("Wiki 2", 3, original)
    assert [link.id for link in links.list_all()] == [first.id, second.id]  # by created_at
    assert links.delete(first.id) is True and links.delete(first.id) is False
    assert links.get(first.id) is None


def test_filters_and_sources_roundtrip(engine):
    sources, filters = SqlSourceRepository(engine), SqlLogFilterRepository(engine)
    source = Source.new(name="Prod", kind="gcp", config={"project": "proj-é"})
    sources.save(source)
    assert sources.get(source.id) == source and source.off == []
    source.update("Prod", source.config, off=["shield", "logs"])
    sources.save(source)
    assert sources.get(source.id).off == [Feature.LOGS, Feature.SHIELD]
    source.update("Prod", source.config, off=[])
    sources.save(source)
    assert sources.get(source.id) == source

    log_filter = LogFilter.new(
        name="errors", source_id=source.id, expression="severity>=ERROR", freshness="6h"
    )
    log_filter.set_watch(True, ts("2026-10-31T10:00:00Z"))
    filters.save(log_filter)
    stored = filters.get(log_filter.id)
    assert stored == log_filter
    assert (stored.freshness, stored.watch, stored.last_seen_at) == (
        Freshness.H6,
        True,
        ts("2026-10-31T10:00:00Z"),
    )


def test_feeds_keep_their_lists_and_flags(engine):
    feeds = SqlGithubFeedRepository(engine)
    feed = GithubFeed.new(name="Core", org="acme", repos=["core", "api"], event_kinds=["pr", "review"])
    feeds.save(feed)
    stored = feeds.get(feed.id)
    assert stored == feed
    assert stored.event_kinds == [EventKind.PR, EventKind.REVIEW] and stored.hide_bots is True

    empty = GithubFeed.new(name="Org", org="acme")
    feeds.save(empty)
    assert feeds.get(empty.id).repos == [] and feeds.get(empty.id).event_kinds == []


def test_settings_default_until_saved_then_read_back(engine):
    repository = SqlSettingsRepository(engine)
    assert repository.load() == AppSettings()
    repository.save(AppSettings(theme="paper", polling=False, logs_every=600))
    repository.save(AppSettings(theme="ember", polling=False, logs_every=600))  # upsert by name
    assert repository.load() == AppSettings(theme="ember", polling=False, logs_every=600)


def test_baselines_are_kept_per_source_and_entrance(engine):
    repository = SqlBaselineRepository(engine)
    api = Entrance.door(Surface(SurfaceRole.SERVICE, "cloud_run", "api", "proj-é"))
    way = Entrance.route("edge", "api-backend")
    facts = {"access": "open", "reach": "anywhere", "cautions": ("Deletion protection is off.",)}
    door = Baseline("a" * 32, api, facts, ts("2026-10-31T10:00:00Z"), facts)
    appeared = Baseline(
        "a" * 32, way, None, ts("2026-10-31T10:00:00Z"), {"policy": ""}, ts("2026-10-31T11:00:00Z")
    )
    other = Baseline(
        "b" * 32, way, {"policy": "waf"}, ts("2026-10-31T10:00:00Z"), None, ts("2026-10-31T11:00:00Z")
    )
    repository.save([door, appeared, other])
    assert sorted(repository.of_source("a" * 32), key=lambda item: item.key) == [door, appeared]
    assert repository.of_source("b" * 32) == [other]

    opened = Baseline(
        "a" * 32, api, facts, door.accepted_at, {**facts, "cautions": ()}, ts("2026-10-31T12:00:00Z")
    )
    repository.save([opened])  # written over the one kept for that source and entrance
    assert sorted(repository.of_source("a" * 32), key=lambda item: item.key) == [opened, appeared]
    repository.delete("a" * 32, [way.key, "nope"])
    repository.delete("a" * 32, [])
    assert repository.of_source("a" * 32) == [opened] and repository.of_source("b" * 32) == [other]
    repository.keep_sources(["b" * 32])
    assert repository.of_source("a" * 32) == [] and repository.of_source("b" * 32) == [other]
    repository.keep_sources([])
    assert repository.of_source("b" * 32) == []
