"""The exposure rules: what a reading says, what differs from the baseline,
how urgent that is, and what a reading does to the baselines."""

from datetime import timedelta

from opsdeck.domain.shield import (
    Access,
    DataRead,
    Door,
    Level,
    Policy,
    PolicyRule,
    Reach,
    ReaderKind,
    Route,
    RouteMap,
    RuleAction,
    Surface,
    SurfaceRole,
)
from opsdeck.domain.shield_exposure import (
    READERS,
    SETTLE,
    STORES,
    Baseline,
    Drift,
    Entrance,
    EntranceKind,
    Exposure,
    Shift,
    accept,
    change,
    drifts,
    exposures,
    known_readers,
    observe,
    pending,
    reader_exposures,
)
from tests.fakes import ts

NOW = ts("2026-10-31T12:00:00Z")
LATER = NOW + timedelta(minutes=10)
API = Surface(SurfaceRole.SERVICE, "cloud_run", "api")
ORDERS = Surface(SurfaceRole.DATABASE, "cloud_sql", "orders")
DOOR, DATABASE = Entrance.door(API), Entrance.door(ORDERS)
WAY = Entrance.route("edge", "api-backend")
GUARDED = {"access": "identity", "reach": "anywhere", "gateway": "open", "cautions": ()}
OPEN = {**GUARDED, "access": "open"}


def kept(entrance, accepted, current=None, noticed_at=None):
    return Baseline("s1", entrance, accepted, NOW, accepted if current is None else current, noticed_at)


def differing(entrance, accepted, current):
    return change(Baseline("s1", entrance, accepted, NOW, current, LATER))


def after(baselines, seen, now=LATER):
    """The baselines once a reading was observed, by key."""
    found = observe("s1", baselines, seen, now)
    state = {item.key: item for item in baselines} | {item.key: item for item in found.saved}
    return {key: item for key, item in state.items() if key not in found.deleted}


def test_a_reading_is_reduced_to_the_facts_worth_comparing():
    doors = [
        Door(API, Access.OPEN, Reach.GATEWAY, "allUsers may invoke it", gateway=Access.SIGN_IN),
        Door(
            ORDERS,
            Access.IDENTITY,
            Reach.LISTED,
            "2 authorized networks",
            cautions=("Deletion protection is off.",),
            networks=("203.0.113.0/24", "198.51.100.7", "203.0.113.0/24"),  # one written twice
        ),
        Door(Surface(SurfaceRole.SERVICE, "cloud_run", "jobs"), detail="No permission"),  # unread
    ]
    routes = RouteMap(
        (
            Route("edge", "api-backend", "waf", "Identity-Aware Proxy", API),
            Route("edge", "vms"),
            Route("far", "theirs", scope="other"),
        ),
        {"other": "No permission to read the load balancers of project 'other'."},
    )
    assert exposures(doors, routes, ["", "other"]) == [
        Exposure(DOOR, {"access": "open", "reach": "gateway", "gateway": "sign_in", "cautions": ()}),
        Exposure(
            DATABASE,
            {
                "access": "identity",
                "reach": "listed",
                "networks": ("198.51.100.7", "203.0.113.0/24"),
                "cautions": ("Deletion protection is off.",),
            },
        ),
        # the place whose routes could not be read is not one that was read
        Exposure(Entrance.place()),
        Exposure(WAY, {"policy": "waf", "sign_in": "Identity-Aware Proxy", "service": "cloud_run api"}),
        Exposure(Entrance.route("edge", "vms"), {"policy": "", "sign_in": "", "service": ""}),
    ]
    assert DOOR.key != DATABASE.key != WAY.key != Entrance.route("edge", "api-backend", "other").key


def test_each_fact_says_whether_it_lets_more_in():
    assert drifts(GUARDED, OPEN) == (Drift("access", Shift.OPENED, "identity", "open"),)
    assert drifts(OPEN, GUARDED) == (Drift("access", Shift.CLOSED, "open", "identity"),)
    assert drifts(GUARDED, {**GUARDED, "access": "sign_in"})[0].shift is Shift.CHANGED
    assert drifts({"reach": "internal"}, {"reach": "gateway"})[0].shift is Shift.OPENED
    assert drifts({"reach": "anywhere"}, {"reach": "listed"})[0].shift is Shift.CLOSED
    assert drifts({"gateway": "sign_in"}, {"gateway": "open"})[0].shift is Shift.OPENED
    # a policy or a sign-in stands guard: losing it opens, another one only changes
    assert drifts({"policy": "waf"}, {"policy": ""})[0].shift is Shift.OPENED
    assert drifts({"sign_in": ""}, {"sign_in": "Identity-Aware Proxy"})[0].shift is Shift.CLOSED
    assert drifts({"policy": "waf"}, {"policy": "strict"})[0].shift is Shift.CHANGED
    assert drifts({"service": "cloud_run api"}, {"service": "cloud_run web"})[0].shift is Shift.CHANGED
    # a list names what was added and what was removed
    assert drifts({"networks": ("a", "b")}, {"networks": ("b", "c", "d")}) == (
        Drift("networks", Shift.OPENED, items=("c", "d")),
        Drift("networks", Shift.CLOSED, items=("a",)),
    )
    # a fact one side could not tell says nothing
    assert drifts({"access": "open"}, {"access": "open", "gateway": "open"}) == ()


def test_an_opening_is_an_alert_when_it_leaves_the_door_open_to_anyone():
    told = differing(DOOR, GUARDED, OPEN)
    assert (told.shift, told.level, told.noticed_at, told.key) == (Shift.OPENED, Level.ALERT, LATER, DOOR.key)
    # the balancer stopped asking for a sign-in, and nothing else asks
    behind = {"access": "open", "reach": "gateway", "gateway": "sign_in"}
    assert differing(DOOR, behind, {**behind, "gateway": "open"}).level is Level.ALERT
    # it was open to anyone already: more of the same is a watch
    assert differing(DOOR, {**OPEN, "gateway": "sign_in"}, OPEN).level is Level.WATCH
    # still guarded, or internal: a watch
    assert differing(DOOR, {**GUARDED, "reach": "internal"}, GUARDED).level is Level.WATCH
    assert differing(DOOR, {**OPEN, "reach": "internal"}, OPEN).level is Level.ALERT
    assert (
        differing(DOOR, GUARDED, {**GUARDED, "cautions": ("Deletion protection is off.",)}).level
        is Level.WATCH
    )
    # closing and neutral changes are informational
    assert differing(DOOR, OPEN, GUARDED).level is Level.INFO
    assert differing(DOOR, GUARDED, {**GUARDED, "access": "sign_in"}).shift is Shift.CHANGED


def test_a_database_is_an_alert_when_any_network_may_connect():
    listed = {"access": "identity", "reach": "listed", "networks": ("203.0.113.0/24",), "cautions": ()}
    more = {**listed, "networks": ("198.51.100.7", "203.0.113.0/24")}
    assert differing(DATABASE, listed, more).level is Level.WATCH
    everyone = {**listed, "reach": "anywhere", "networks": ("0.0.0.0/0", "203.0.113.0/24")}
    told = differing(DATABASE, listed, everyone)
    assert (told.level, [drift.fact for drift in told.drifts]) == (Level.ALERT, ["networks", "reach"])
    # it opened and closed at once: the opening decides
    mixed = differing(DATABASE, more, {**listed, "reach": "anywhere"})
    assert (mixed.shift, mixed.level) == (Shift.OPENED, Level.ALERT)


def test_a_route_that_lost_its_guard_is_a_watch():
    judged = {"policy": "waf", "sign_in": "", "service": "cloud_run api"}
    told = differing(WAY, judged, {**judged, "policy": ""})
    assert (told.shift, told.level, told.facts["policy"]) == (Shift.OPENED, Level.WATCH, "")
    assert differing(WAY, judged, {**judged, "policy": "strict"}).level is Level.INFO


def test_a_route_that_appeared_is_a_watch_only_when_nothing_judges_it():
    bare = differing(WAY, None, {"policy": "", "sign_in": "", "service": ""})
    assert (bare.appeared, bare.gone, bare.shift, bare.level) == (True, False, Shift.OPENED, Level.WATCH)
    assert differing(WAY, None, {"policy": "waf", "sign_in": "", "service": ""}).level is Level.INFO
    gone = differing(WAY, {"policy": "waf", "sign_in": "", "service": ""}, None)
    assert (gone.gone, gone.shift, gone.level, gone.facts["policy"]) == (
        True,
        Shift.CLOSED,
        Level.INFO,
        "waf",
    )
    assert change(kept(WAY, {"policy": "waf"})) is None  # nothing differs


def test_the_changes_waiting_come_the_most_urgent_first_then_the_newest():
    older = Baseline("s1", DATABASE, {"reach": "internal"}, NOW, {"reach": "gateway"}, NOW)
    newer = Baseline("s1", WAY, {"policy": "waf"}, NOW, {"policy": ""}, LATER)
    alert = Baseline("s1", DOOR, GUARDED, NOW, OPEN, NOW)
    quiet = kept(Entrance.route("edge", "vms"), {"policy": ""})
    assert [item.key for item in pending([older, quiet, newer, alert])] == [DOOR.key, WAY.key, DATABASE.key]


def test_the_first_reading_is_the_baseline_and_says_nothing():
    seen = [Exposure(DOOR, OPEN), Exposure(Entrance.place()), Exposure(WAY, {"policy": "", "sign_in": ""})]
    state = after([], seen, NOW)
    assert set(state) == {DOOR.key, WAY.key, Entrance.place().key}
    assert state[DOOR.key] == Baseline("s1", DOOR, OPEN, NOW, OPEN)
    assert pending(state.values()) == []
    assert observe("s1", state.values(), seen, LATER).saved == ()  # the same again: nothing to write


def test_a_door_that_changed_waits_until_it_is_accepted_or_goes_back():
    state = after([kept(DOOR, GUARDED)], [Exposure(DOOR, OPEN)])
    assert (state[DOOR.key].accepted, state[DOOR.key].current, state[DOOR.key].noticed_at) == (
        GUARDED,
        OPEN,
        LATER,
    )
    # read again unchanged: it keeps the time it was noticed
    again = after(state.values(), [Exposure(DOOR, OPEN)], LATER + timedelta(hours=1))
    assert again[DOOR.key].noticed_at == LATER
    back = after(state.values(), [Exposure(DOOR, GUARDED)], LATER + timedelta(hours=1))
    assert back[DOOR.key] == kept(DOOR, GUARDED)
    accepted = accept(state[DOOR.key], LATER)
    assert (accepted.accepted, accepted.accepted_at, accepted.pending) == (OPEN, LATER, False)


def test_a_door_that_is_not_in_a_reading_says_nothing():
    state = after([kept(DOOR, GUARDED), kept(DATABASE, {"reach": "internal"})], [Exposure(DOOR, GUARDED)])
    assert pending(state.values()) == [] and DATABASE.key in state


def test_a_fact_a_reading_cannot_tell_stays_as_it_was():
    unread = {key: value for key, value in GUARDED.items() if key != "gateway"}
    state = after([kept(DOOR, GUARDED)], [Exposure(DOOR, unread)])
    assert state[DOOR.key] == kept(DOOR, GUARDED)
    # and one told for the first time joins the baseline without a word
    first = after([kept(DOOR, unread)], [Exposure(DOOR, GUARDED)])
    assert first[DOOR.key] == kept(DOOR, GUARDED)


def test_a_new_route_is_news_only_where_the_routes_were_read_before():
    bare = Exposure(Entrance.route("edge", "vms"), {"policy": "", "sign_in": "", "service": ""})
    place = Exposure(Entrance.place())
    known = after([kept(Entrance.place(), {})], [place, bare])
    assert [(item.key, item.appeared, item.level) for item in pending(known.values())] == [
        (bare.entrance.key, True, Level.WATCH)
    ]
    # another place read for the first time: its routes are its baseline
    far = Exposure(Entrance.route("far", "theirs", "other"), {"policy": "", "sign_in": ""})
    state = after(known.values(), [Exposure(Entrance.place("other")), far])
    assert state[far.entrance.key].pending is False


def test_a_route_missing_from_a_place_just_read_is_gone():
    judged = {"policy": "waf", "sign_in": "", "service": ""}
    far = Entrance.route("far", "theirs", "other")
    baselines = [kept(Entrance.place(), {}), kept(WAY, judged), kept(far, judged)]
    state = after(baselines, [Exposure(Entrance.place())])
    assert (state[WAY.key].current, state[WAY.key].noticed_at) == (None, LATER)
    assert state[far.key] == kept(far, judged)  # its place was not read this time
    assert [item.gone for item in pending(state.values())] == [True]
    assert accept(state[WAY.key], LATER) is None  # accepted: nothing is left to keep
    back = after(state.values(), [Exposure(Entrance.place()), Exposure(WAY, judged)])
    assert back[WAY.key] == kept(WAY, judged)
    # a place that could not be read says nothing about its routes
    assert after(baselines, [])[WAY.key] == kept(WAY, judged)


def test_a_route_that_came_and_went_unaccepted_is_forgotten():
    appeared = Baseline("s1", WAY, None, NOW, {"policy": ""}, NOW)
    found = observe("s1", [kept(Entrance.place(), {}), appeared], [Exposure(Entrance.place())], LATER)
    assert (found.saved, found.deleted) == ((), (WAY.key,))


def test_informational_changes_settle_by_themselves_and_openings_never_do():
    closed = Baseline("s1", DOOR, OPEN, NOW, GUARDED, NOW)
    opened = Baseline("s1", DATABASE, {"reach": "internal"}, NOW, {"reach": "anywhere"}, NOW)
    gone = Baseline("s1", WAY, {"policy": "waf"}, NOW, None, NOW)
    baselines = [closed, opened, gone]
    assert observe("s1", baselines, [], NOW + SETTLE - timedelta(minutes=1)).saved == ()
    state = after(baselines, [], NOW + SETTLE)
    assert state[DOOR.key] == Baseline("s1", DOOR, GUARDED, NOW + SETTLE, GUARDED)
    assert state[DATABASE.key] == opened and WAY.key not in state


def test_an_entrance_is_rebuilt_with_its_kind():
    assert Entrance("door", API).kind is EntranceKind.DOOR
    assert Entrance.door(Surface(SurfaceRole.SERVICE, "cloud_run", "api", "other")).scope == "other"


# ----- stores: listed whole whatever their traffic -----------------------------------------------

STORE = Entrance.door(Surface(SurfaceRole.STORAGE, "cloud_storage", "reports"))
LIST = Entrance.place(of=STORES)
PRIVATE_STORE = {"access": "identity", "reach": "anywhere", "cautions": ()}
PUBLIC_STORE = {**PRIVATE_STORE, "access": "open"}


def test_stores_are_read_as_a_whole_list():
    private = Door(STORE.surface, Access.IDENTITY, Reach.ANYWHERE, "members only")
    unread = Door(
        Surface(SurfaceRole.STORAGE, "cloud_storage", "site"),
        reach=Reach.ANYWHERE,
        detail="No permission",
        cautions=("Deletion is final.",),
    )
    assert exposures([private, unread], listed=[""]) == [
        Exposure(STORE, PRIVATE_STORE),
        # what could be read of it still counts, and it is still on the list
        Exposure(Entrance.door(unread.surface), {"reach": "anywhere", "cautions": ("Deletion is final.",)}),
        Exposure(LIST),
    ]
    assert exposures([unread]) == []  # not listed whole: an unread door says nothing
    assert (STORE.listed_in, WAY.listed_in, DOOR.listed_in) == (LIST, Entrance.place(), None)
    assert LIST.key != Entrance.place().key == "place|||"  # the routes' place keeps its key


def test_a_store_that_turns_public_is_an_alert():
    assert differing(STORE, PRIVATE_STORE, PUBLIC_STORE).level is Level.ALERT
    assert differing(STORE, PUBLIC_STORE, PRIVATE_STORE).level is Level.INFO
    caution = {**PRIVATE_STORE, "cautions": ("Public access prevention is not enforced.",)}
    assert differing(STORE, PRIVATE_STORE, caution).level is Level.WATCH


def test_a_new_store_is_news_once_the_list_was_read_and_an_alert_when_public():
    first = after([], [Exposure(LIST), Exposure(STORE, PRIVATE_STORE)], NOW)
    assert pending(first.values()) == []  # the first list is the baseline
    fresh = Entrance.door(Surface(SurfaceRole.STORAGE, "cloud_storage", "dump"))
    state = after(
        first.values(), [Exposure(LIST), Exposure(STORE, PRIVATE_STORE), Exposure(fresh, PUBLIC_STORE)]
    )
    (told,) = pending(state.values())
    assert (told.key, told.appeared, told.level) == (fresh.key, True, Level.ALERT)
    quiet = after(
        first.values(), [Exposure(LIST), Exposure(STORE, PRIVATE_STORE), Exposure(fresh, PRIVATE_STORE)]
    )
    assert [(item.appeared, item.level) for item in pending(quiet.values())] == [(True, Level.INFO)]


def test_a_store_missing_from_the_list_is_gone_and_an_unread_one_keeps_its_facts():
    baselines = [kept(LIST, {}), kept(STORE, PUBLIC_STORE)]
    gone = after(baselines, [Exposure(LIST)])
    assert [(item.gone, item.level) for item in pending(gone.values())] == [(True, Level.INFO)]
    # a list that could not be read is not in the reading: it says nothing
    assert after(baselines, [])[STORE.key] == kept(STORE, PUBLIC_STORE)
    # permissions unread this time: the access stays what it was
    unread = {"reach": "anywhere", "cautions": ()}
    assert after(baselines, [Exposure(LIST), Exposure(STORE, unread)])[STORE.key] == kept(STORE, PUBLIC_STORE)


# ----- readers ------------------------------------------------------------------------

READERS_LIST = Entrance.place(of=READERS)
ANA = Entrance.reader("ana@example.com")
JOB = Entrance.reader("job@proj-x.iam.gserviceaccount.com")
NOBODY = Entrance.reader("")
PERSON = {"kind": "person", "keys": ()}
SERVICE = {"kind": "service", "keys": ()}


def read(reader, kind=ReaderKind.PERSON, answered=True, key="", minute=0):
    return DataRead(NOW - timedelta(minutes=minute), "raw", reader, kind, answered, key=key, item="a/b.txt")


def test_the_readers_who_were_answered_are_read_with_their_keys():
    reads = [
        read("ana@example.com"),
        read("ana@example.com", minute=1),
        read(JOB.name, ReaderKind.SERVICE, key="k2"),
        read(JOB.name, ReaderKind.SERVICE, key="k1"),
        read("mallory@example.com", answered=False),  # refused: read nothing
        read("", ReaderKind.ANONYMOUS, answered=False),
    ]
    assert reader_exposures(reads) == [
        Exposure(READERS_LIST),
        Exposure(ANA, PERSON),
        Exposure(JOB, {"kind": "service", "keys": ("k1", "k2")}),
    ]
    assert ANA.listed_in == READERS_LIST and READERS_LIST.key == "place|||readers"
    assert ANA.key == "reader|||ana@example.com"


def test_the_first_readers_are_the_baseline_and_a_new_one_is_a_watch():
    first = after([], [Exposure(READERS_LIST), Exposure(ANA, PERSON)], NOW)
    assert pending(first.values()) == []
    state = after(first.values(), [Exposure(READERS_LIST), Exposure(JOB, SERVICE)])
    (told,) = pending(state.values())
    assert (told.key, told.appeared, told.level, told.facts) == (JOB.key, True, Level.WATCH, SERVICE)
    # ana did not read this time: a reader is never gone
    assert state[ANA.key] == first[ANA.key]


def test_files_read_by_nobody_signed_in_are_an_alert():
    first = after([], [Exposure(READERS_LIST)], NOW)
    state = after(
        first.values(), [Exposure(READERS_LIST), Exposure(NOBODY, {"kind": "anonymous", "keys": ()})]
    )
    (told,) = pending(state.values())
    assert (told.key, told.level) == ("reader|||", Level.ALERT)
    accepted = {key: accept(item, LATER) for key, item in state.items()}
    again = after(
        [item for item in accepted.values() if item],
        [Exposure(READERS_LIST), Exposure(NOBODY, {"kind": "anonymous", "keys": ()})],
        LATER + timedelta(hours=1),
    )
    assert pending(again.values()) == []  # accepted, it says nothing more


def test_a_known_reader_with_a_new_key_is_a_watch_and_keys_only_add_up():
    baselines = [kept(READERS_LIST, {}), kept(JOB, {"kind": "service", "keys": ("k1",)})]
    state = after(baselines, [Exposure(READERS_LIST), Exposure(JOB, {"kind": "service", "keys": ("k2",)})])
    (told,) = pending(state.values())
    assert told.level is Level.WATCH
    assert told.drifts == (Drift("keys", Shift.OPENED, items=("k2",)),)
    assert state[JOB.key].current == {"kind": "service", "keys": ("k1", "k2")}  # k1 is not dropped
    # a reading without any key keeps both
    quiet = after(baselines, [Exposure(READERS_LIST), Exposure(JOB, SERVICE)])
    assert quiet[JOB.key] == baselines[1]


def test_the_known_readers_and_keys_come_from_the_baselines():
    baselines = [
        kept(READERS_LIST, {}),
        kept(ANA, PERSON),
        Baseline("s1", JOB, None, NOW, {"kind": "service", "keys": ("k9",)}, LATER),  # not accepted yet
        kept(DOOR, GUARDED),
    ]
    assert known_readers(baselines) == ({ANA.name, JOB.name}, {"k9"})


# ----- protection policies ----------------------------------------------------------

WAF = Surface(SurfaceRole.PROTECTION, "cloud_armor", "waf")
GUARD = Entrance.door(WAF)


def policy(*rules, problem=""):
    return Policy(
        WAF,
        tuple(PolicyRule(name, action, preview=preview) for name, action, preview in rules),
        problem=problem,
    )


def test_a_policy_is_reduced_to_the_rules_it_enforces():
    read = policy(
        ("2000", RuleAction.DENY, True),  # in preview: it only logs
        ("1000", RuleAction.DENY, False),
        ("3000", RuleAction.LIMIT, False),
        ("9999", RuleAction.ALLOW, False),
    )
    assert exposures((), policies=[read]) == [Exposure(GUARD, {"enforced": ("1000", "3000")})]
    # one that could not be read says nothing, so nothing is compared
    assert exposures((), policies=[policy(problem="No permission")]) == []


def test_a_rule_that_stops_guarding_is_an_opening_and_one_that_starts_a_closing():
    assert drifts({"enforced": ("1000", "2000")}, {"enforced": ("1000",)}) == (
        Drift("enforced", Shift.OPENED, items=("2000",)),
    )
    assert drifts({"enforced": ("1000",)}, {"enforced": ("1000", "2000")}) == (
        Drift("enforced", Shift.CLOSED, items=("2000",)),
    )
    # any other list lets more in with every item, as before
    assert drifts({"networks": ()}, {"networks": ("203.0.113.0/24",)})[0].shift is Shift.OPENED
    lost = differing(GUARD, {"enforced": ("1000", "2000")}, {"enforced": ("1000",)})
    assert (lost.shift, lost.level) == (Shift.OPENED, Level.WATCH)
    gained = differing(GUARD, {"enforced": ("1000",)}, {"enforced": ("1000", "2000")})
    assert (gained.shift, gained.level) == (Shift.CLOSED, Level.INFO)


def test_the_first_sight_of_a_policy_is_its_baseline_and_a_quiet_one_is_not_gone():
    first = after([], exposures((), policies=[policy(("1000", RuleAction.DENY, False))]))
    assert first[GUARD.key].pending is False
    preview = after(list(first.values()), exposures((), policies=[policy(("1000", RuleAction.DENY, True))]))
    assert (preview[GUARD.key].pending, preview[GUARD.key].current) == (True, {"enforced": ()})
    # a policy without traffic is not read: it says nothing
    assert after(list(preview.values()), [])[GUARD.key].current == {"enforced": ()}
