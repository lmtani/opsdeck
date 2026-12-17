"""Sources use cases: the list every feature reads, the features a source is
turned off for and whether it can be read. In-memory fakes only."""

import pytest

from opsdeck.application.sources import SourceService
from opsdeck.domain.errors import NotFoundError, ShieldError, ValidationError
from opsdeck.domain.logs import LogFilter
from opsdeck.domain.sources import Feature, FeatureCheck, SourceCheck, SourceKind
from tests.fakes import (
    FakeAlertProvider,
    FakeLogProvider,
    FakeShieldProvider,
    InMemoryFilterRepository,
    InMemorySourceRepository,
    gcp_source,
)


def service_with(sources=(), filters=(), checkers=None):
    return SourceService(
        InMemorySourceRepository(list(sources)), InMemoryFilterRepository(list(filters)), checkers
    )


def test_create_source_trims_and_lists_by_name():
    service = service_with()
    created = service.create_source(" Prod ", "gcp", {"project": " proj-prod ", "zone": "x"})
    service.create_source("billing", "gcp", {"project": "proj-billing"})

    assert (created.name, created.kind, created.config, created.off) == (
        "Prod",
        SourceKind.GCP,
        {"project": "proj-prod"},
        [],
    )
    assert [source.name for source in service.list_sources()] == ["billing", "Prod"]


@pytest.mark.parametrize(
    ("name", "kind", "config", "off", "message"),
    [
        (" ", "gcp", {"project": "p"}, (), "Name is required"),
        ("a", "gcp", {"project": " "}, (), "Project is required"),
        ("a", "gcp", {}, (), "Project is required"),
        ("a", "splunk", {"project": "p"}, (), "Unknown kind"),
        ("a", "gcp", {"project": "p"}, ["pubsub"], "Unknown feature"),
    ],
)
def test_create_source_validates(name, kind, config, off, message):
    service = service_with()
    with pytest.raises(ValidationError, match=message):
        service.create_source(name, kind, config, off)
    assert service.list_sources() == []


def test_source_names_are_unique_ignoring_case():
    service = service_with()
    first = service.create_source("Prod", "gcp", {"project": "a"})
    second = service.create_source("staging", "gcp", {"project": "b"})
    with pytest.raises(ValidationError, match="already a project named"):
        service.create_source("prod", "gcp", {"project": "c"})
    with pytest.raises(ValidationError, match="already a project named"):
        service.update_source(second.id, "PROD", {"project": "b"})
    assert service.update_source(first.id, "prod", {"project": "a2"}).config == {"project": "a2"}


def test_update_source_keeps_identity_and_kind():
    service = service_with()
    created = service.create_source("a", "gcp", {"project": "p"})
    updated = service.update_source(created.id, "b", {"project": "q"})
    assert (updated.id, updated.kind, updated.created_at) == (created.id, created.kind, created.created_at)
    assert (updated.name, updated.config) == ("b", {"project": "q"})
    with pytest.raises(ValidationError):
        service.update_source(created.id, "b", {"project": ""})
    assert updated.config == {"project": "q"}  # an invalid update changes nothing
    with pytest.raises(NotFoundError):
        service.update_source("ghost", "b", {"project": "q"})


def test_a_source_in_use_cannot_be_deleted():
    service = service_with(
        [gcp_source(id_="s1"), gcp_source("other", id_="s2")],
        [LogFilter(id="f1", name="a", source_id="s1")],
    )
    with pytest.raises(ValidationError, match="1 filter still uses"):
        service.delete_source("s1")
    service.delete_source("s2")
    assert [source.id for source in service.list_sources()] == ["s1"]
    with pytest.raises(NotFoundError):
        service.delete_source("s2")


# ----- the features a source feeds ---------------------------------------------


def test_a_source_feeds_every_feature_until_one_is_turned_off():
    service = service_with()
    created = service.create_source("a", "gcp", {"project": "p"}, off=["shield", "shield"])
    assert created.off == [Feature.SHIELD]
    assert created.feeds(Feature.LOGS) and not created.feeds(Feature.SHIELD)
    # an update that names no features keeps them
    assert service.update_source(created.id, "a", {"project": "p"}).off == [Feature.SHIELD]
    assert service.update_source(created.id, "a", {"project": "p"}, off=[]).off == []
    both = service.update_source(created.id, "a", {"project": "p"}, off=["shield", "logs"])
    assert both.off == [Feature.LOGS, Feature.SHIELD]  # in the features' own order


def test_the_logs_cannot_be_turned_off_while_a_filter_reads_the_source():
    filters = [LogFilter(id="f1", name="a", source_id="s1"), LogFilter(id="f2", name="b", source_id="s1")]
    service = service_with([gcp_source(id_="s1")], filters)
    with pytest.raises(ValidationError, match=r"2 filters still use 'proj-x'.*turning its logs off"):
        service.update_source("s1", "proj-x", {"project": "proj-x"}, off=["logs"])
    assert service.list_sources()[0].off == []
    assert service.update_source("s1", "proj-x", {"project": "proj-x"}, off=["shield"]).off == ["shield"]


def test_a_source_whose_logs_are_already_off_can_still_be_edited():
    # a filter left on it (by an older file, say) must not lock the source
    quiet = gcp_source(id_="s1")
    quiet.off = [Feature.LOGS]
    service = service_with([quiet], [LogFilter(id="f1", name="a", source_id="s1")])
    renamed = service.update_source("s1", "renamed", {"project": "proj-x"})
    assert (renamed.name, renamed.off) == ("renamed", [Feature.LOGS])
    both = service.update_source("s1", "renamed", {"project": "proj-x"}, off=["logs", "shield"])
    assert both.off == [Feature.LOGS, Feature.SHIELD]
    assert service.update_source("s1", "renamed", {"project": "proj-x"}, off=[]).off == []


# ----- whether a source can be read --------------------------------------------


def checkers(logs=None, shield=None, alerts=None):
    return {
        Feature.LOGS: {SourceKind.GCP: logs or FakeLogProvider()},
        Feature.SHIELD: {SourceKind.GCP: shield or FakeShieldProvider()},
        Feature.ALERTS: {SourceKind.GCP: alerts or FakeAlertProvider()},
    }


def test_a_check_asks_every_feature_without_saving():
    logs, shield, alerts = FakeLogProvider(), FakeShieldProvider(), FakeAlertProvider()
    logs.check_result = SourceCheck(ok=True, message="no entries lately")
    shield.check_result = SourceCheck(ok=False, message="no permission", notes=("grant x",))
    alerts.check_result = SourceCheck(ok=True, message="no alert policy yet")
    service = service_with(checkers=checkers(logs, shield, alerts))

    report = service.check_source("gcp", {"project": " proj "})

    assert not report.ok
    assert report.checks == (
        FeatureCheck(Feature.LOGS, True, "no entries lately"),
        FeatureCheck(Feature.SHIELD, False, "no permission", ("grant x",)),
        FeatureCheck(Feature.ALERTS, True, "no alert policy yet"),
    )
    assert logs.checked[0].config == shield.checked[0].config == {"project": "proj"}
    assert alerts.checked[0].config == {"project": "proj"}
    assert service.list_sources() == []
    with pytest.raises(ValidationError):
        service.check_source("gcp", {"project": ""})


def test_a_check_leaves_out_the_features_turned_off():
    logs, shield = FakeLogProvider(), FakeShieldProvider()
    shield.check_result = SourceCheck(ok=False, message="no permission")
    service = service_with(checkers=checkers(logs, shield))

    report = service.check_source("gcp", {"project": "p"}, off=["shield"])

    assert report.ok and [check.feature for check in report.checks] == [Feature.LOGS, Feature.ALERTS]
    assert shield.checked == []
    assert service.check_source("gcp", {"project": "p"}, off=["logs", "shield", "alerts"]).checks == ()


def test_a_feature_that_fails_to_answer_is_not_ok_and_one_nobody_reads_is():
    shield = FakeShieldProvider()
    shield.error = ShieldError("metrics are down")
    report = service_with(checkers={Feature.SHIELD: {SourceKind.GCP: shield}}).check_source(
        "gcp", {"project": "p"}
    )
    # this build has no adapter that reads the logs of the kind: nothing to ask
    assert report.checks == (
        FeatureCheck(Feature.LOGS, True),
        FeatureCheck(Feature.SHIELD, False, "metrics are down"),
        FeatureCheck(Feature.ALERTS, True),
    )
