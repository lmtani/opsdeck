"""Normalization of raw GitHub events (payload shapes as served in 2026)."""

import pytest

from opsdeck.domain.common import parse_timestamp
from opsdeck.domain.github import (
    CheckState,
    CodeCommentDetails,
    ContributionKind,
    EventKind,
    EventSource,
    EventSubject,
    ItemState,
    Label,
    PullDetails,
    ReviewDetails,
    Reviewer,
    ReviewState,
    SubjectType,
    WipKind,
    WipReview,
    WipStage,
)
from opsdeck.domain.github_rules import compare_url, is_bot
from opsdeck.infrastructure.github.parsing import (
    branch_wip,
    commit_contributions,
    context_from_api,
    events_from_search_pull,
    parse_event,
    pull_number,
    pull_stats_from_api,
    pull_wip,
    review_thread,
    search_contributions,
)

ACTOR = {
    "id": 1,
    "login": "alice",
    "display_login": "alice",
    "avatar_url": "https://avatars.githubusercontent.com/u/1?",
}


def _raw(type_, payload, repo="acme/core"):
    return {
        "id": "100",
        "type": type_,
        "actor": ACTOR,
        "repo": {"id": 9, "name": repo},
        "payload": payload,
        "public": False,
        "created_at": "2026-10-22T17:59:52Z",
    }


def test_push_links_the_compared_range():
    event = parse_event(
        _raw(
            "PushEvent",
            {
                "repository_id": 9,
                "push_id": 1,
                "ref": "refs/heads/main",
                "head": "3cd190fd7c526366cd7bb0c41608e10504b11aa6",
                "before": "55f827639276481bf18857294e58232d54a00d6f",
            },
        )
    )
    assert event.kind == "push"
    assert event.ref == "main"
    assert event.summary == "pushed to main"
    assert event.url == "https://github.com/acme/core/compare/55f8276...3cd190f"
    assert event.actor == "alice" and event.actor_avatar.startswith("https://avatars")


def test_push_of_a_new_branch_links_the_head_commit():
    assert compare_url("acme/core", "0" * 40, "abc") == "https://github.com/acme/core/commit/abc"


def test_trimmed_pull_request_event_has_number_but_no_title():
    event = parse_event(
        _raw(
            "PullRequestEvent",
            {
                "action": "merged",
                "number": 36,
                "pull_request": {
                    "number": 36,
                    "head": {"ref": "fix/front", "sha": "9928ac8"},
                    "base": {"ref": "main", "sha": "691bf11"},
                },
            },
        )
    )
    assert event.kind == "pr"
    assert event.summary == "merged PR #36"
    assert event.state == "merged"
    assert event.title == ""
    assert event.url == "https://github.com/acme/core/pull/36"
    assert event.is_pull is True
    assert event.details == PullDetails(head_ref="fix/front", base_ref="main")


def test_legacy_closed_and_merged_pull_request_counts_as_merge():
    event = parse_event(
        _raw(
            "PullRequestEvent",
            {
                "action": "closed",
                "number": 7,
                "pull_request": {
                    "number": 7,
                    "merged": True,
                    "state": "closed",
                    "title": "Fix",
                    "html_url": "https://github.com/acme/core/pull/7",
                },
            },
        )
    )
    assert event.action == "merged"
    assert event.state == "merged" and event.title == "Fix"


def test_review_state_drives_the_verb():
    event = parse_event(
        _raw(
            "PullRequestReviewEvent",
            {
                "action": "created",
                "review": {
                    "state": "approved",
                    "body": "LGTM",
                    "html_url": "https://github.com/acme/core/pull/12#pullrequestreview-1",
                },
                "pull_request": {"number": 12, "head": {"ref": "feat/x"}},
            },
        )
    )
    assert event.kind == "review"
    assert event.summary == "approved PR #12"
    assert event.body == "LGTM"
    assert event.url.endswith("#pullrequestreview-1")
    assert event.ref == "feat/x"


def test_review_comment_keeps_path_and_link():
    event = parse_event(
        _raw(
            "PullRequestReviewCommentEvent",
            {
                "action": "created",
                "comment": {
                    "path": "backend/x.py",
                    "body": "Poxa…",
                    "line": 21,
                    "_links": {"html": {"href": "https://github.com/acme/core/pull/13#discussion_r1"}},
                },
                "pull_request": {"number": 13},
            },
        )
    )
    assert event.kind == "comment"
    assert event.summary == "left a review comment on PR #13"
    assert event.url.endswith("#discussion_r1")
    assert event.is_pull is True
    assert event.details == CodeCommentDetails(path="backend/x.py", line=21)


def test_issue_comment_on_a_pull_request():
    event = parse_event(
        _raw(
            "IssueCommentEvent",
            {
                "action": "created",
                "issue": {
                    "number": 1102,
                    "title": "feat: coverage",
                    "state": "closed",
                    "html_url": "https://github.com/acme/core/pull/1102",
                    "pull_request": {"url": "x"},
                },
                "comment": {
                    "body": "ok",
                    "html_url": "https://github.com/acme/core/pull/1102#issuecomment-1",
                },
            },
        )
    )
    assert event.summary == "commented on PR #1102"
    assert event.title == "feat: coverage"
    assert event.state is None  # resolved later via GraphQL (closed may mean merged)
    assert event.is_pull is True and event.details is None


def test_branch_creation_and_deletion():
    created = parse_event(_raw("CreateEvent", {"ref": "fix/x", "ref_type": "branch"}))
    deleted = parse_event(_raw("DeleteEvent", {"ref": "v1.0", "ref_type": "tag"}))
    assert created.kind == deleted.kind == "branch"
    assert created.summary == "created branch fix/x"
    assert created.url == "https://github.com/acme/core/tree/fix/x"
    assert deleted.summary == "deleted tag v1.0"


def test_unknown_types_fall_back_to_other():
    event = parse_event(_raw("SponsorshipEvent", {}))
    assert event.kind == "other"
    assert event.summary == "Sponsorship"
    assert event.url == "https://github.com/acme/core"


def test_bots_are_recognized_by_login_suffix():
    assert is_bot("dependabot[bot]") and not is_bot("alice")


def test_bot_actors_keep_the_bot_suffix_from_login():
    raw = _raw("PushEvent", {"ref": "refs/heads/main", "before": "a", "head": "b"})
    raw["actor"] = {"login": "dependabot[bot]", "display_login": "dependabot"}
    event = parse_event(raw)
    assert event.actor == "dependabot[bot]"
    assert is_bot(event.actor)


# ----- PR search nodes (GraphQL) ---------------------------------------------


SEARCH_PULL = {
    "number": 112,
    "title": "feat(bwa-mem3-picard): imagem",
    "url": "https://github.com/acme/dockerfiles/pull/112",
    "state": "MERGED",
    "isDraft": False,
    "createdAt": "2026-10-20T14:57:38Z",
    "mergedAt": "2026-10-23T12:12:17Z",
    "closedAt": "2026-10-23T12:12:17Z",
    "headRefName": "feat/bwa-mem3",
    "baseRefName": "main",
    "repository": {"nameWithOwner": "acme/dockerfiles"},
    "author": {"__typename": "User", "login": "alice", "avatarUrl": "https://a/1"},
    "mergedBy": {"__typename": "User", "login": "renan", "avatarUrl": "https://a/2"},
    "reviews": {
        "nodes": [
            {
                "state": "APPROVED",
                "submittedAt": "2026-10-23T12:12:06Z",
                "body": "",
                "url": "https://github.com/acme/dockerfiles/pull/112#pullrequestreview-1",
                "author": {"__typename": "User", "login": "renan", "avatarUrl": "https://a/2"},
            },
            {"state": "PENDING", "submittedAt": None, "author": {"login": "x"}},
            {"state": "COMMENTED", "submittedAt": "2026-10-19T10:00:00Z", "author": {"login": "y"}},
        ]
    },
}


def test_search_pull_becomes_merge_and_review_events_inside_the_window():
    events = events_from_search_pull(SEARCH_PULL, since=parse_timestamp("2026-10-23T00:00:00Z"))
    merged, review = events  # opened is older than the window; pending/old reviews skipped
    assert (merged.type, merged.action, merged.actor) == ("PullRequestEvent", "merged", "renan")
    assert merged.summary == "merged PR #112"
    assert merged.state == "merged" and merged.title.startswith("feat(bwa-mem3")
    assert merged.source is EventSource.SEARCH and merged.is_pull is True
    assert merged.details == PullDetails(head_ref="feat/bwa-mem3", base_ref="main")
    assert (review.kind, review.details) == (EventKind.REVIEW, ReviewDetails(ReviewState.APPROVED))
    assert review.summary == "approved PR #112"
    assert review.url.endswith("#pullrequestreview-1")


def test_search_pull_opened_and_bot_authors():
    pull = dict(
        SEARCH_PULL,
        state="OPEN",
        isDraft=True,
        mergedAt=None,
        closedAt=None,
        reviews={"nodes": []},
        author={"__typename": "Bot", "login": "dependabot", "avatarUrl": ""},
    )
    (opened,) = events_from_search_pull(pull, since=parse_timestamp("2026-10-20T00:00:00Z"))
    assert opened.action == "opened" and opened.state == "draft"
    assert opened.actor == "dependabot[bot]" and is_bot(opened.actor)


# ----- subjects and full context --------------------------------------------


@pytest.mark.parametrize(
    ("type_", "payload", "subject"),
    [
        ("PullRequestEvent", {"action": "opened", "number": 12}, EventSubject("pull", "acme/core", 12)),
        (
            "PullRequestReviewEvent",
            {"review": {"id": 77, "state": "approved"}, "pull_request": {"number": 12}},
            EventSubject("review", "acme/core", 12, 77),
        ),
        (
            "PullRequestReviewCommentEvent",
            {"comment": {"id": 5, "path": "a.py"}, "pull_request": {"number": 13}},
            EventSubject("review_comment", "acme/core", item_id=5),
        ),
        (
            "IssueCommentEvent",
            {"issue": {"number": 4}, "comment": {"id": 6}},
            EventSubject("issue_comment", "acme/core", item_id=6),
        ),
        ("IssuesEvent", {"action": "opened", "issue": {"number": 4}}, EventSubject("issue", "acme/core", 4)),
        (
            "ReleaseEvent",
            {"release": {"id": 8, "tag_name": "v1"}},
            EventSubject("release", "acme/core", item_id=8),
        ),
        (
            "CommitCommentEvent",
            {"comment": {"id": 9}},
            EventSubject("commit_comment", "acme/core", item_id=9),
        ),
        ("PushEvent", {"ref": "refs/heads/main", "head": "abc", "before": "def"}, None),
    ],
)
def test_events_carry_the_subject_of_their_full_context(type_, payload, subject):
    assert parse_event(_raw(type_, payload)).subject == subject


def test_a_payload_without_the_id_still_parses_without_a_subject():
    event = parse_event(_raw("IssueCommentEvent", {"issue": {"number": 4}, "comment": {"body": "hi"}}))
    assert event.body == "hi" and event.subject is None


def test_searched_events_point_at_the_pull_request_or_the_review():
    pull = dict(
        SEARCH_PULL,
        reviews={"nodes": [dict(SEARCH_PULL["reviews"]["nodes"][0], databaseId=501)]},
    )
    merged, review = events_from_search_pull(pull, since=parse_timestamp("2026-10-23T00:00:00Z"))
    assert merged.subject == EventSubject(SubjectType.PULL, "acme/dockerfiles", 112)
    assert review.subject == EventSubject(SubjectType.REVIEW, "acme/dockerfiles", 112, 501)


def test_context_of_a_review_comment_keeps_the_code_it_refers_to():
    subject = EventSubject(SubjectType.REVIEW_COMMENT, "acme/core", item_id=5)
    context = context_from_api(
        subject,
        {
            "html_url": "https://github.com/acme/core/pull/13#discussion_r5",
            "user": {"login": "bob", "avatar_url": "https://a/b"},
            "created_at": "2026-10-22T10:00:00Z",
            "path": "app/x.py",
            "original_line": 21,
            "diff_hunk": "@@ -1,2 +1,3 @@\n a\n+b",
            "body_html": "<p>Use <code>b</code></p><script>alert(1)</script>",
        },
    )
    assert (context.author, context.path, context.line) == ("bob", "app/x.py", 21)
    assert context.diff_hunk.endswith("+b") and context.url.endswith("#discussion_r5")
    assert context.created_at == parse_timestamp("2026-10-22T10:00:00Z")
    assert context.body_html == "<p>Use <code>b</code></p>"  # sanitized


def test_context_of_a_pull_request_and_of_a_release():
    pull = context_from_api(
        EventSubject(SubjectType.PULL, "acme/core", 12),
        {"title": "feat: x", "state": "closed", "merged_at": "2026-10-22T10:00:00Z", "body_html": ""},
    )
    assert (pull.title, pull.state) == ("feat: x", ItemState.MERGED)
    release = context_from_api(
        EventSubject(SubjectType.RELEASE, "acme/core", item_id=8),
        {"name": "v1.2", "published_at": "2026-10-21T09:00:00Z", "author": {"login": "carol"}},
    )
    assert (release.title, release.author) == ("v1.2", "carol")
    assert release.created_at == parse_timestamp("2026-10-21T09:00:00Z")
    review = context_from_api(EventSubject(SubjectType.REVIEW, "acme/core", 12, 7), {"state": "APPROVED"})
    assert (review.review_state, review.state) == (ReviewState.APPROVED, None)


def _comment(id_, at, reply_to=None, login="bob", **extra):
    return {
        "id": id_,
        "in_reply_to_id": reply_to,
        "created_at": at,
        "user": {"login": login},
        "body_html": f"<p>c{id_}</p>",
        **extra,
    }


def test_review_thread_is_the_root_and_its_replies_oldest_first():
    root = _comment(1, "2026-10-22T10:00:00Z", path="a.py", diff_hunk="@@ +1 @@")
    listed = [
        _comment(3, "2026-10-22T12:00:00Z", reply_to=1, login="carol"),
        _comment(2, "2026-10-22T11:00:00Z", reply_to=1),
        _comment(9, "2026-10-22T11:30:00Z", reply_to=8),  # another thread
        _comment(3, "2026-10-22T12:00:00Z", reply_to=1, login="carol"),  # listed twice
    ]
    thread = review_thread(root, listed)
    assert [c.id for c in thread] == [1, 2, 3]
    assert thread[0].diff_hunk == "@@ +1 @@" and thread[2].author == "carol"
    assert thread[1].body_html == "<p>c2</p>"


def test_pull_number_from_its_rest_url():
    assert pull_number("https://api.github.com/repos/acme/core/pulls/26") == 26
    assert pull_number("") == pull_number(None) == 0


def test_pull_stats_keep_each_reviewers_latest_verdict():
    pull = {
        "user": {"login": "alice"},
        "additions": 120,
        "deletions": 30,
        "changed_files": 8,
        "commits": 5,
        "head": {"ref": "feat/x"},
        "base": {"ref": "main"},
        "labels": [
            {"name": "bug", "color": "d73a4a"},
            {"name": "odd", "color": "fff;background:url(x)"},  # never reaches a style
            {"name": ""},
        ],
        "requested_reviewers": [{"login": "erin"}, {"login": "dave"}],
        "requested_teams": [{"slug": "infra"}],
    }
    reviews = [
        {"user": {"login": "bob"}, "state": "CHANGES_REQUESTED"},
        {"user": {"login": "bob"}, "state": "APPROVED"},
        {"user": {"login": "carol"}, "state": "APPROVED"},
        {"user": {"login": "carol"}, "state": "COMMENTED"},  # does not undo the approval
        {"user": {"login": "alice"}, "state": "COMMENTED"},  # the author answering
        {"user": {"login": "dave"}, "state": "APPROVED"},  # re-requested since
        {"user": {"login": "x"}, "state": "PENDING"},
    ]
    stats = pull_stats_from_api(pull, reviews)
    assert (stats.additions, stats.deletions, stats.changed_files, stats.commits) == (120, 30, 8, 5)
    assert (stats.head_ref, stats.base_ref) == ("feat/x", "main")
    assert stats.labels == (Label("bug", "d73a4a"), Label("odd", ""))
    assert stats.reviewers == (
        Reviewer("bob", ReviewState.APPROVED),
        Reviewer("carol", ReviewState.APPROVED),
        Reviewer("erin"),
        Reviewer("dave"),
        Reviewer("infra"),
    )


# ----- contributions ---------------------------------------------------------


def _commit(at, login="bob", parents=1):
    return {
        "committedDate": at,
        "messageHeadline": "fix: the thing",
        "url": "https://github.com/acme/core/commit/abc",
        "parents": {"totalCount": parents},
        "author": {"user": {"login": login, "avatarUrl": "https://a/bob"} if login else None},
    }


def test_commit_contributions_skip_merge_commits_and_count_unlinked_authors():
    nodes = [
        _commit("2026-10-22T10:00:00Z"),
        _commit("2026-10-22T11:00:00Z", parents=2),  # merge commit
        _commit("2026-10-22T12:00:00Z", login=None),  # email not linked to an account
    ]
    contributions, unlinked = commit_contributions("acme/core", nodes)
    assert [(c.login, c.kind, c.repo, c.avatar, c.title, c.url) for c in contributions] == [
        (
            "bob",
            ContributionKind.COMMIT,
            "acme/core",
            "https://a/bob",
            "fix: the thing",
            "https://github.com/acme/core/commit/abc",
        )
    ]
    assert unlinked == 1


def test_search_contributions_of_a_pull_request_and_its_reviews():
    since = parse_timestamp("2026-10-20T00:00:00Z")
    pull = {
        "__typename": "PullRequest",
        "number": 7,
        "title": "Add the thing",
        "url": "https://github.com/acme/core/pull/7",
        "createdAt": "2026-10-21T09:00:00Z",
        "repository": {"nameWithOwner": "acme/core"},
        "author": {"__typename": "User", "login": "bob", "avatarUrl": ""},
        "reviews": {
            "nodes": [
                {
                    "submittedAt": "2026-10-21T10:00:00Z",
                    "state": "APPROVED",
                    "url": "https://github.com/acme/core/pull/7#pullrequestreview-1",
                    "author": {"__typename": "User", "login": "ana"},
                },
                {"submittedAt": "2026-10-21T11:00:00Z", "author": {"__typename": "User", "login": "bob"}},
                {"submittedAt": None, "author": {"__typename": "User", "login": "eve"}},  # pending
                {"submittedAt": "2026-10-19T10:00:00Z", "author": {"__typename": "User", "login": "eve"}},
                {"submittedAt": "2026-10-21T12:00:00Z", "author": {"__typename": "Bot", "login": "copilot"}},
            ]
        },
    }
    found = [(c.login, c.kind.value) for c in search_contributions(pull, since)]
    assert found == [("bob", "pr"), ("ana", "review"), ("copilot[bot]", "review")]
    opened, approval, bot_review = search_contributions(pull, since)
    assert (opened.number, opened.title, opened.url) == (
        7,
        "Add the thing",
        "https://github.com/acme/core/pull/7",
    )
    assert (approval.number, approval.review_state, approval.url) == (
        7,
        ReviewState.APPROVED,
        "https://github.com/acme/core/pull/7#pullrequestreview-1",
    )
    assert (bot_review.review_state, bot_review.url) == (None, "https://github.com/acme/core/pull/7")
    not_github = {**pull, "url": "javascript:alert(1)", "reviews": {"nodes": []}}
    assert search_contributions(not_github, since)[0].url == ""

    older = {**pull, "createdAt": "2026-10-01T09:00:00Z", "reviews": {"nodes": []}}
    assert search_contributions(older, since) == []  # updated in the window, opened before it
    issue = {**pull, "__typename": "Issue"}
    assert [c.kind.value for c in search_contributions(issue, since)] == ["issue"]


# ----- work in progress ------------------------------------------------------


def _pull_node(**fields):
    node = {
        "number": 41,
        "title": "Retry webhook deliveries",
        "url": "https://github.com/acme/core/pull/41",
        "state": "OPEN",
        "isDraft": False,
        "createdAt": "2026-12-10T12:00:00Z",
        "headRefName": "feat/retries",
        "baseRefName": "main",
        "additions": 120,
        "deletions": 30,
        "changedFiles": 6,
        "mergeable": "CONFLICTING",
        "reviewDecision": "CHANGES_REQUESTED",
        "repository": {"nameWithOwner": "acme/core"},
        "author": {"__typename": "User", "login": "bob", "avatarUrl": "https://a/bob"},
        "commits": {
            "totalCount": 3,
            "nodes": [
                # written before the pull request was opened, then rebased
                {"commit": {"authoredDate": "2026-12-08T09:00:00Z", "committedDate": "2026-12-11T09:00:00Z"}},
                {"commit": {"authoredDate": "2026-12-09T09:00:00Z", "committedDate": "2026-12-11T09:00:00Z"}},
                {"commit": {"authoredDate": "2026-12-11T08:00:00Z", "committedDate": "2026-12-11T09:00:00Z"}},
            ],
        },
        "head": {"nodes": [{"commit": {"statusCheckRollup": {"state": "FAILURE"}}}]},
        "reviewRequests": {
            "nodes": [
                {"requestedReviewer": None},  # someone GitHub no longer shows
                {"requestedReviewer": {"__typename": "User", "login": "ana"}},
                {"requestedReviewer": {"__typename": "Bot", "login": "copilot-pull-request-reviewer"}},
                {
                    "requestedReviewer": {
                        "__typename": "Team",
                        "slug": "platform",
                        "organization": {"login": "acme"},
                    }
                },
            ]
        },
        "latestOpinionatedReviews": {
            "nodes": [
                {
                    "state": "CHANGES_REQUESTED",
                    "submittedAt": "2026-12-12T10:00:00Z",
                    "author": {"login": "cid"},
                },
                {"state": "COMMENTED", "submittedAt": "2026-12-12T11:00:00Z", "author": {"login": "dan"}},
                {
                    "state": "APPROVED",
                    "submittedAt": "2026-12-12T12:00:00Z",
                    "author": {"login": "bob"},
                },  # own
            ]
        },
        "timelineItems": {"nodes": [{"createdAt": "2026-12-10T12:05:00Z"}]},
    }
    return node | fields


def test_pull_wip_reads_review_state_checks_conflicts_and_commits():
    item = pull_wip(_pull_node())
    assert (item.kind, item.repo, item.number, item.branch, item.base) == (
        WipKind.PULL,
        "acme/core",
        41,
        "feat/retries",
        "main",
    )
    assert (item.author, item.avatar, item.title) == ("bob", "https://a/bob", "Retry webhook deliveries")
    assert item.started_at == parse_timestamp("2026-12-08T09:00:00Z")  # the oldest commit beats the opening
    assert item.opened_at == parse_timestamp("2026-12-10T12:00:00Z")
    assert item.last_commit_at == parse_timestamp("2026-12-11T09:00:00Z")
    assert item.commits[0] == parse_timestamp("2026-12-11T08:00:00Z") and item.commit_count == 3
    assert item.conflicting and item.checks is CheckState.FAILING
    assert item.requested == ("ana", "copilot-pull-request-reviewer[bot]", "acme/platform")
    assert item.requested_at == parse_timestamp("2026-12-10T12:05:00Z")
    assert item.reviews == (
        WipReview("cid", ReviewState.CHANGES_REQUESTED, parse_timestamp("2026-12-12T10:00:00Z")),
    )
    assert item.stage is WipStage.CHANGES and (item.additions, item.deletions, item.files) == (120, 30, 6)


def test_pull_wip_of_a_draft_without_checks_and_of_a_node_that_is_not_a_pull():
    node = _pull_node(isDraft=True, mergeable="UNKNOWN", reviewDecision="REVIEW_REQUIRED", head={"nodes": []})
    item = pull_wip(node | {"url": "https://evil.example/x"})
    assert item.stage is WipStage.DRAFT and item.review_required and item.decision is None
    assert item.checks is None and not item.conflicting and item.url == ""
    assert pull_wip({}) is None


@pytest.mark.parametrize("state", ["MERGED", "CLOSED", None])
def test_pull_wip_leaves_out_a_pull_request_that_is_no_longer_open(state):
    assert pull_wip(_pull_node(state=state)) is None


def test_branch_wip_is_owned_by_the_author_of_its_newest_commit():
    compare = {
        "aheadBy": 2,
        "behindBy": 40,
        "commits": {
            "totalCount": 2,
            "nodes": [
                {
                    "authoredDate": "2026-12-01T10:00:00Z",
                    "committedDate": "2026-12-01T10:00:00Z",
                    "author": {"user": {"login": "ana", "avatarUrl": "https://a/ana"}},
                },
                {
                    "authoredDate": "2026-12-03T10:00:00Z",
                    "committedDate": "2026-12-03T10:00:00Z",
                    "author": {"user": {"login": "bob", "avatarUrl": "https://a/bob"}},
                },
            ],
        },
    }
    item = branch_wip("acme/core", "main", "spike/cache#2", compare)
    assert (item.kind, item.author, item.ahead, item.behind, item.base) == (
        WipKind.BRANCH,
        "bob",
        2,
        40,
        "main",
    )
    assert item.started_at == parse_timestamp("2026-12-01T10:00:00Z")
    assert item.last_commit_at == parse_timestamp("2026-12-03T10:00:00Z")
    assert item.url == "https://github.com/acme/core/compare/main...spike/cache%232"
    assert item.stage is WipStage.BRANCH and item.number == 0

    # rebased by bob: every commit has the same date, and the last one is his
    rebased = {
        "aheadBy": 2,
        "commits": {
            "nodes": [
                node | {"committedDate": "2026-12-05T10:00:00Z"} for node in compare["commits"]["nodes"]
            ]
        },
    }
    assert branch_wip("acme/core", "main", "x", rebased).author == "bob"

    unlinked = compare | {
        "commits": {"nodes": [{"committedDate": "2026-12-03T10:00:00Z", "author": {"user": None}}]}
    }
    assert branch_wip("acme/core", "main", "x", unlinked).author == ""
    assert branch_wip("acme/core", "main", "x", compare | {"aheadBy": 0}) is None  # merged already
