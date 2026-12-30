"""The alerts' pure rules: which open incident comes first, what a policy
did over a window and which stretch of the logs tells about an incident."""

from datetime import timedelta

from opsdeck.domain.alerts import AlertPolicy, Condition, Severity
from opsdeck.domain.alerts_rules import (
    EVIDENCE_MAX,
    LEAD,
    LEAD_MAX,
    RESTLESS,
    TAIL,
    activity,
    by_urgency,
    evidence_span,
    open_now,
    policy_count,
    roster,
)
from tests.fakes import incident_of, ts

START, END = ts("2026-10-24T12:00:00Z"), ts("2026-10-31T12:00:00Z")


def test_the_worst_severity_comes_first_and_then_the_newest():
    found = [
        incident_of("months", "2026-06-01T00:00:00Z"),
        incident_of("warned", "2026-10-31T11:00:00Z", severity=Severity.WARNING),
        incident_of("fresh", "2026-10-31T11:30:00Z"),
        incident_of("critical", "2026-10-30T00:00:00Z", severity=Severity.CRITICAL),
        incident_of("error", "2026-10-31T11:59:00Z", severity=Severity.ERROR),
    ]
    assert [item.id for item in by_urgency(found)] == ["critical", "error", "warned", "fresh", "months"]


def test_open_now_leaves_out_what_closed():
    found = [
        incident_of("over", "2026-10-31T10:00:00Z", "2026-10-31T10:05:00Z", severity=Severity.CRITICAL),
        incident_of("still", "2026-10-31T09:00:00Z"),
    ]
    assert [item.id for item in open_now(found)] == ["still"]


def test_an_incident_counts_for_the_time_it_was_open_within_the_window():
    earlier = incident_of("i", "2026-10-20T00:00:00Z", "2026-10-25T12:00:00Z")
    still = incident_of("j", "2026-10-31T06:00:00Z")
    assert earlier.within(START, END) == timedelta(days=1)
    assert still.within(START, END) == timedelta(hours=6)
    assert incident_of("k", "2026-10-01T00:00:00Z", "2026-10-02T00:00:00Z").within(START, END) == timedelta(0)
    assert still.lasted(END) == timedelta(hours=6) and earlier.lasted(END) == timedelta(days=5, hours=12)


def test_activity_groups_by_policy_with_what_is_open_first_and_then_what_fired_last():
    found = [
        incident_of("a1", "2026-10-30T09:00:00Z", "2026-10-30T09:30:00Z", policy="a"),
        incident_of("a2", "2026-10-31T09:00:00Z", "2026-10-31T09:10:00Z", policy="a"),
        incident_of("b1", "2026-10-26T00:00:00Z", policy="b", severity=Severity.ERROR),
        incident_of("c1", "2026-10-29T00:00:00Z", "2026-10-29T01:00:00Z", policy="c"),
        incident_of("old", "2026-10-01T00:00:00Z", "2026-10-02T00:00:00Z", policy="gone"),
    ]
    b, a, c = activity(found, START, END)
    assert (b.policy, b.count, b.open, b.severity) == ("b", 1, 1, Severity.ERROR)
    assert b.time_open == timedelta(days=5, hours=12)
    assert (a.policy, a.count, a.open, a.time_open) == ("a", 2, 0, timedelta(minutes=40))
    assert [item.id for item in a.incidents] == ["a2", "a1"] and a.last_opened_at == ts(
        "2026-10-31T09:00:00Z"
    )
    assert c.policy == "c" and not c.restless


def test_a_policy_that_fired_many_times_in_the_window_is_restless():
    found = [
        incident_of(f"i{hour}", f"2026-10-30T{hour:02d}:00:00Z", f"2026-10-30T{hour:02d}:05:00Z")
        for hour in range(RESTLESS)
    ]
    assert activity(found, START, END)[0].restless
    assert not activity(found[1:], START, END)[0].restless


def test_policies_are_counted_by_how_they_are_set_up():
    policies = [
        AlertPolicy("1", "notifies", channels=2),
        AlertPolicy("2", "silent"),
        AlertPolicy("3", "off", enabled=False),  # turned off: its silence is not news
    ]
    count = policy_count(policies)
    assert (count.total, count.disabled, count.silent) == (3, 1, 1)


def test_the_roster_names_every_policy_and_says_which_would_tell_nobody():
    policies = [
        AlertPolicy("3", "off", enabled=False),  # turned off: its silence is not news
        AlertPolicy("2", "Silent", severity=Severity.ERROR, url="https://console.example/2"),
        AlertPolicy("1", "notifies", channels=2),
    ]
    listed = roster(policies)
    assert [(item.name, item.enabled, item.silent) for item in listed] == [
        ("notifies", True, False),
        ("off", False, False),
        ("Silent", True, True),
    ]
    assert (listed[2].id, listed[2].severity, listed[2].url) == (
        "2",
        Severity.ERROR,
        "https://console.example/2",
    )


def test_the_condition_that_fired_is_told_only_when_it_cannot_be_another():
    age, dead = Condition("too old", "age"), Condition("dead letters", "dead")
    incident = incident_of("i", "2026-10-31T00:00:00Z", measure="dead")
    assert AlertPolicy("1", "one", conditions=(age,)).fired(incident) is age
    assert AlertPolicy("1", "two", conditions=(age, dead)).fired(incident) is dead
    assert AlertPolicy("1", "same", conditions=(dead, dead)).fired(incident) is None
    assert AlertPolicy("1", "none").fired(incident) is None


def test_the_logs_of_an_incident_start_before_it_opened_by_what_its_condition_looks_back_on():
    now = ts("2026-10-31T12:00:00Z")
    still = incident_of("a", "2026-10-31T11:00:00Z")
    held = Condition("slow", held=timedelta(minutes=5), window=timedelta(minutes=1))
    assert evidence_span(still, held, now) == (ts("2026-10-31T10:49:00Z"), now)
    # a condition that cannot be told looks back on nothing: the lead alone
    assert evidence_span(still, None, now) == (still.opened_at - LEAD, now)
    assert evidence_span(still, Condition("bare"), now) == (still.opened_at - LEAD, now)
    patient = Condition("patient", held=timedelta(hours=6))
    assert evidence_span(still, patient, now)[0] == still.opened_at - LEAD_MAX


def test_the_logs_of_an_incident_end_a_little_after_it_closed_and_never_before_it_opened():
    now = ts("2026-10-31T12:00:00Z")
    over = incident_of("a", "2026-10-31T09:00:00Z", "2026-10-31T09:30:00Z")
    assert evidence_span(over, None, now) == (ts("2026-10-31T08:55:00Z"), ts("2026-10-31T09:32:00Z"))
    just = incident_of("b", "2026-10-31T11:00:00Z", "2026-10-31T11:59:30Z")
    assert evidence_span(just, None, now)[1] == now  # its tail is not logged yet
    ahead = incident_of("c", "2026-10-31T12:00:30Z")  # the provider's clock runs ahead of ours
    start, end = evidence_span(ahead, None, now)
    assert start < ahead.opened_at < end == ahead.opened_at + TAIL


def test_an_incident_open_for_weeks_is_read_over_its_newest_part():
    now = ts("2026-10-31T12:00:00Z")
    old = incident_of("a", "2026-09-01T00:00:00Z")
    assert evidence_span(old, None, now) == (now - EVIDENCE_MAX, now)
