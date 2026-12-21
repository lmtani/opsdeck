"""Work in progress from GraphQL nodes: an open pull request found by search,
or a branch compared with its repo's default branch. Only github.com links
are kept. Pure functions."""

from datetime import datetime
from urllib.parse import quote

from opsdeck.domain.common import parse_timestamp
from opsdeck.domain.github import CheckState, ReviewState, WipItem, WipKind, WipReview
from opsdeck.domain.github_rules import GITHUB_WEB
from opsdeck.infrastructure.github.parsing.common import github_url, graphql_login

_CHECKS = {
    "SUCCESS": CheckState.PASSING,
    "FAILURE": CheckState.FAILING,
    "ERROR": CheckState.FAILING,
    "PENDING": CheckState.PENDING,
    "EXPECTED": CheckState.PENDING,
}
_DECISIONS = {"APPROVED": ReviewState.APPROVED, "CHANGES_REQUESTED": ReviewState.CHANGES_REQUESTED}


def _times(nodes: list[dict], name: str) -> list[datetime]:
    return [at for at in (parse_timestamp(node.get(name)) for node in nodes) if at is not None]


def _requested(nodes: list) -> tuple[str, ...]:
    """Who is asked to review: users by login (a bot's with its "[bot]"
    suffix, so a feed that hides bots hides it), teams as "org/team"; a
    reviewer GitHub no longer shows (null) is left out."""
    names = []
    for node in filter(None, nodes):
        reviewer = node.get("requestedReviewer") or {}
        if reviewer.get("__typename") == "Team":
            org = (reviewer.get("organization") or {}).get("login", "")
            slug = reviewer.get("slug", "")
            if slug:
                names.append(f"{org}/{slug}" if org else slug)
        elif reviewer.get("login"):
            names.append(graphql_login(reviewer)[0])
    return tuple(names)


def _reviews(nodes: list, author: str) -> tuple[WipReview, ...]:
    """Each reviewer's latest approval or request for changes, the author's own left out."""
    reviews = []
    for node in filter(None, nodes):
        state = _DECISIONS.get(node.get("state") or "")
        at = parse_timestamp(node.get("submittedAt"))
        login, _ = graphql_login(node.get("author"))
        if state and at and login != author:
            reviews.append(WipReview(login, state, at))
    return tuple(reviews)


def pull_wip(node: dict) -> WipItem | None:
    """An open pull request of the WIP search; None when the node is not
    one, or no longer open: the search index lags behind a merge or a close."""
    repo = (node.get("repository") or {}).get("nameWithOwner", "")
    number = int(node.get("number") or 0)
    created = parse_timestamp(node.get("createdAt"))
    if not repo or not number or created is None or node.get("state") != "OPEN":
        return None
    author, avatar = graphql_login(node.get("author"))
    commits = node.get("commits") or {}
    nodes = [(item or {}).get("commit") or {} for item in commits.get("nodes") or []]
    written = sorted(_times(nodes, "authoredDate"), reverse=True)
    head = ((node.get("head") or {}).get("nodes") or [None])[-1] or {}
    rollup = ((head.get("commit") or {}).get("statusCheckRollup") or {}).get("state") or ""
    asked = [
        parse_timestamp((item or {}).get("createdAt"))
        for item in (node.get("timelineItems") or {}).get("nodes") or []
    ]
    return WipItem(
        kind=WipKind.PULL,
        repo=repo,
        branch=node.get("headRefName") or "",
        author=author,
        started_at=min([created, *written]),
        last_commit_at=max(_times(nodes, "committedDate"), default=created),
        opened_at=created,
        avatar=avatar,
        number=number,
        title=node.get("title") or "",
        url=github_url(node.get("url")),
        base=node.get("baseRefName") or "",
        draft=bool(node.get("isDraft")),
        decision=_DECISIONS.get(node.get("reviewDecision") or ""),
        review_required=node.get("reviewDecision") == "REVIEW_REQUIRED",
        conflicting=node.get("mergeable") == "CONFLICTING",
        checks=_CHECKS.get(rollup),
        commits=tuple(written),
        commit_count=int(commits.get("totalCount") or len(nodes)),
        additions=int(node.get("additions") or 0),
        deletions=int(node.get("deletions") or 0),
        files=int(node.get("changedFiles") or 0),
        requested=_requested((node.get("reviewRequests") or {}).get("nodes") or []),
        requested_at=max(filter(None, asked), default=None),
        reviews=_reviews((node.get("latestOpinionatedReviews") or {}).get("nodes") or [], author),
    )


def branch_url(repo: str, default: str, branch: str) -> str:
    """The branch compared with the default one, where GitHub also offers to open a pull request."""
    return f"{GITHUB_WEB}/{repo}/compare/{quote(default, safe='/')}...{quote(branch, safe='/')}"


def branch_wip(repo: str, default: str, branch: str, compare: dict) -> WipItem | None:
    """A branch compared with the default branch (a GraphQL Comparison whose
    base is the default branch); None when it has nothing the default branch
    lacks. Its author is the author of its newest commit, "" when that
    commit's email is not linked to an account."""
    ahead = int(compare.get("aheadBy") or 0)
    commits = compare.get("commits") or {}
    nodes = [node for node in commits.get("nodes") or [] if node]
    committed = _times(nodes, "committedDate")
    if not ahead or not committed:
        return None
    written = sorted(_times(nodes, "authoredDate"), reverse=True)
    # GitHub lists them oldest first, and a rebase gives them all one date: the last of a tie wins
    newest = max(reversed(nodes), key=lambda node: parse_timestamp(node.get("committedDate")) or committed[0])
    user = (newest.get("author") or {}).get("user") or {}
    return WipItem(
        kind=WipKind.BRANCH,
        repo=repo,
        branch=branch,
        author=user.get("login") or "",
        started_at=min(written + committed),
        last_commit_at=max(committed),
        avatar=user.get("avatarUrl") or "",
        url=branch_url(repo, default, branch),
        base=default,
        commits=tuple(written),
        commit_count=int(commits.get("totalCount") or len(nodes)),
        ahead=ahead,
        behind=int(compare.get("behindBy") or 0),
    )
