"""What the work-in-progress view reads.

Unmerged work is read in two passes over one thread pool:

1. the ids of every open pull request of the org or the feed's repos (a
   cheap search), side by side with the branches of the repos pushed since
   `since`: GraphQL lists branches by name only (an order by commit date is
   ignored for branches), so every page is read and the dates are compared
   here;
2. the pull requests themselves, a few at a time (review state, checks,
   conflicts and newest commits cost GitHub about 150 ms each, and it gives
   up on a query after about 10 s), and each branch with a commit since
   `since` that never had a pull request, is not the default branch and is
   not the base of an open pull request (an integration branch such as
   develop), compared with the default branch: what it is ahead and behind
   by, and who wrote its newest commit.

A query GitHub gives up on is asked again in halves (`in_halves`), down to a
single pull request, repo or branch, which is then left out with a warning;
when neither half gets through, or the read has used up its WIP_SPLITS, GitHub
is having trouble rather than too much to do, and what is left is given up on
at once instead of asked again and again.
A snapshot is cached for a couple of minutes, keyed by the spec and `since`.
A pull request is kept apart for longer, whatever the period: the next reads
ask only for the ones whose `updatedAt` moved, until WIP_PULL_REFRESH, since
checks and conflicts change without moving it.
"""

import json
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial

from opsdeck.domain.common import parse_timestamp
from opsdeck.domain.github import FeedSpec, WipItem, WipSnapshot
from opsdeck.infrastructure.github.client import GithubClient, GithubTimeout
from opsdeck.infrastructure.github.parsing import branch_wip, pull_wip
from opsdeck.infrastructure.github.repos import org_repos
from opsdeck.infrastructure.github.search import search_queries

WIP_COMMITS = 30  # newest commits read per item: their times are the view's ticks
WIP_ID_PAGE = 100  # pull request ids per search page: an id costs GitHub next to nothing
WIP_SEARCH_MAX_PAGES = 10  # GitHub serves at most 1000 results per search
WIP_PULLS_PER_QUERY = 20  # about 3 s of GitHub's time, well under the 10 s it allows a query
WIP_REPOS_PER_QUERY = 10
WIP_BRANCH_PAGES = 5  # per repo, 100 branches each
WIP_COMPARES_PER_QUERY = 10
WIP_WORKERS = 6
WIP_PULL_REFRESH = 15 * 60  # seconds a pull request read is reused while its updatedAt stays put
WIP_SPLITS = 10  # halvings one read may ask for: each is two more queries of up to 10 s

WIP_IDS_QUERY = f"""
query($q: String!, $after: String) {{
  search(query: $q, type: ISSUE, first: {WIP_ID_PAGE}, after: $after) {{
    issueCount
    pageInfo {{ hasNextPage endCursor }}
    nodes {{ ... on PullRequest {{ id state updatedAt }} }}
  }}
}}
"""
WIP_PULLS_QUERY = f"""
query($ids: [ID!]!) {{
  nodes(ids: $ids) {{
    ... on PullRequest {{
      id number title url state isDraft createdAt headRefName baseRefName
      additions deletions changedFiles mergeable reviewDecision
      repository {{ nameWithOwner }}
      author {{ __typename login avatarUrl }}
      commits(last: {WIP_COMMITS}) {{ totalCount nodes {{ commit {{ authoredDate committedDate }} }} }}
      head: commits(last: 1) {{ nodes {{ commit {{ statusCheckRollup {{ state }} }} }} }}
      reviewRequests(first: 20) {{ nodes {{ requestedReviewer {{
        __typename ... on User {{ login }} ... on Bot {{ login }} ... on Mannequin {{ login }}
        ... on Team {{ slug organization {{ login }} }}
      }} }} }}
      latestOpinionatedReviews(first: 20) {{ nodes {{ state submittedAt author {{ __typename login }} }} }}
      timelineItems(last: 1, itemTypes: [REVIEW_REQUESTED_EVENT, READY_FOR_REVIEW_EVENT]) {{
        nodes {{ ... on ReviewRequestedEvent {{ createdAt }} ... on ReadyForReviewEvent {{ createdAt }} }}
      }}
    }}
  }}
}}
"""
BRANCHES_PART = """
r{index}: repository(owner: {owner}, name: {name}) {{
  nameWithOwner
  defaultBranchRef {{ name }}
  refs(refPrefix: "refs/heads/", first: 100{after}) {{
    pageInfo {{ hasNextPage endCursor }}
    nodes {{
      name
      associatedPullRequests(first: 1) {{ totalCount }}
      target {{ ... on Commit {{ committedDate }} }}
    }}
  }}
}}"""
COMPARE_PART = """
c{index}: repository(owner: {owner}, name: {name}) {{
  defaultBranchRef {{ compare(headRef: {branch}) {{
    aheadBy behindBy
    commits(last: {commits}) {{
      totalCount
      nodes {{ authoredDate committedDate author {{ user {{ login avatarUrl }} }} }}
    }}
  }} }}
}}"""


@dataclass(frozen=True)
class _Branch:
    """A branch worth comparing with its repo's default branch."""

    org: str
    repo: str  # the name within the org, as the feed spells it
    full: str  # "org/name" as GitHub spells it
    name: str
    default: str


@dataclass
class _Listing:
    """What one round of branch listings found."""

    branches: list[_Branch] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    cut: list[str] = field(default_factory=list)  # repos with more branches than WIP_BRANCH_PAGES pages
    slow: list[str] = field(default_factory=list)  # repos GitHub gave up listing


class Splits:
    """How many more halvings one read may ask for, shared by its threads."""

    def __init__(self, left: int):
        self._left = left
        self._lock = threading.Lock()

    def take(self) -> bool:
        with self._lock:
            if self._left <= 0:
                return False
            self._left -= 1
            return True


def in_halves[T, R](run: Callable[[list[T]], R], items: list[T], splits: Splits) -> tuple[list[R], list[T]]:
    """`run` over the items in one call or, when GitHub gives up on it, over
    each half, and so on down to single items: the answers, and the items
    given up on. Only a half that failed beside one that got through is
    halved again, and only while `splits` lasts: when both fail, GitHub is
    having trouble, and asking again would only make the reader wait."""
    try:
        return [run(items)], []
    except GithubTimeout:
        return _halves(run, items, splits)


def _halves[T, R](run: Callable[[list[T]], R], items: list[T], splits: Splits) -> tuple[list[R], list[T]]:
    if len(items) == 1 or not splits.take():
        return [], items
    middle = len(items) // 2
    answers: list[R] = []
    failed: list[list[T]] = []
    for half in (items[:middle], items[middle:]):
        try:
            answers.append(run(half))
        except GithubTimeout:
            failed.append(half)
    if len(failed) == 2:
        return [], items
    gave_up: list[T] = []
    for half in failed:
        more, lost = _halves(run, half, splits)
        answers += more
        gave_up += lost
    return answers, gave_up


def _chunks[T](items: list[T], size: int) -> list[list[T]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


class WipReader:
    def __init__(self, client: GithubClient, clock: Callable[[], float], cache_seconds: float):
        self._client = client
        self._clock = clock
        self._cache_seconds = cache_seconds
        self._cache: dict[tuple, tuple[float, WipSnapshot]] = {}
        self._pulls_read: dict[str, tuple[str, float, dict]] = {}  # id -> updatedAt, read at, node
        self._lock = threading.Lock()

    def work_in_progress(self, spec: FeedSpec, since: datetime) -> WipSnapshot:
        key = (spec.org, spec.repos, since.astimezone(UTC).isoformat())
        cached = self._cache.get(key)
        if cached and cached[0] > self._clock():
            return cached[1]
        viewer = self._client.viewer()
        if spec.repos:
            repos = list(spec.repos)
        else:  # only a repo pushed since `since` can have a branch with a commit since then
            repos = [
                repo.name
                for repo in org_repos(self._client, spec.org)
                if not repo.archived and repo.pushed_at and repo.pushed_at >= since
            ]
        queries = search_queries(spec.org, list(spec.repos), "", base="is:pr is:open archived:false")
        warnings: list[str] = []
        splits = Splits(WIP_SPLITS)
        with ThreadPoolExecutor(max_workers=WIP_WORKERS) as pool:
            searches = [pool.submit(self._search, query) for query in queries]
            listings = [
                pool.submit(self._branches, spec.org, chunk, since, splits)
                for chunk in _chunks(repos, WIP_REPOS_PER_QUERY)
            ]
            updated: dict[str, str] = {}  # pull request id -> updatedAt
            for query, future in zip(queries, searches, strict=True):
                found, listed, total = future.result()
                updated.update(found)
                if total > listed:
                    warnings.append(
                        f"Search returned {listed} of {total} open pull requests for `{query}`:"
                        " the others are missing. Pick fewer repositories."
                    )
            nodes = self._kept_pulls(updated)
            asked = [key for key in updated if key not in nodes]
            reads = [
                pool.submit(in_halves, self._pulls, batch, splits)
                for batch in _chunks(asked, WIP_PULLS_PER_QUERY)
            ]
            slow: set[str] = set()
            for answers, gave_up in (future.result() for future in reads):
                slow.update(gave_up)
                fresh = {node["id"]: node for batch in answers for node in batch if node.get("id")}
                self._keep_pulls(fresh, updated)
                nodes.update(fresh)
            # GitHub answers null, beside an error, for a pull request it cannot resolve
            unresolved = sum(1 for key in asked if key not in nodes and key not in slow)
            pulls: dict[tuple[str, int], WipItem] = {}
            for item in filter(None, map(pull_wip, nodes.values())):
                pulls[(item.repo.lower(), item.number)] = item
            # a branch open pull requests merge into is an integration branch, not work in progress
            bases = {(item.repo.lower(), item.base) for item in pulls.values()}
            candidates: list[_Branch] = []
            found_out = _Listing()
            for listing in (future.result() for future in listings):
                candidates += [b for b in listing.branches if (b.full.lower(), b.name) not in bases]
                found_out.missing += listing.missing
                found_out.cut += listing.cut
                found_out.slow += listing.slow
            compares = [
                pool.submit(in_halves, self._compare, batch, splits)
                for batch in _chunks(candidates, WIP_COMPARES_PER_QUERY)
            ]
            compared = [future.result() for future in compares]

        items = list(pulls.values())
        unlinked = failed = 0
        for batches, uncompared in compared:
            failed += len(uncompared)
            for branch_items, batch_unlinked, batch_failed in batches:
                items += branch_items
                unlinked += batch_unlinked
                failed += batch_failed
        if found_out.missing and spec.repos:
            warnings.insert(
                0,
                f"Could not read the branches of {', '.join(found_out.missing)}:"
                " missing or not visible to the token.",
            )
        if slow:
            warnings.append(
                f"GitHub timed out reading {len(slow)} open pull request{'s' if len(slow) > 1 else ''}:"
                f" {'they are' if len(slow) > 1 else 'it is'} left out."
            )
        if unresolved:
            warnings.append(
                f"GitHub could not return {unresolved} of the open pull requests its search found:"
                f" {'they are' if unresolved > 1 else 'it is'} left out."
            )
        if found_out.slow:
            warnings.append(
                f"GitHub timed out listing the branches of {', '.join(found_out.slow)}:"
                " their branches are left out."
            )
        if found_out.cut:
            warnings.append(
                f"Read only the first {WIP_BRANCH_PAGES * 100} branches of {', '.join(found_out.cut)}:"
                " branches past them are left out."
            )
        if failed:
            warnings.append(
                f"Could not compare {failed} branch{'es' if failed > 1 else ''} with the default branch:"
                " they are left out."
            )
        if unlinked:
            warnings.append(
                f"{unlinked} branch{'es' if unlinked > 1 else ''} left out: the author email of the"
                " newest commit is not linked to a GitHub account."
            )
        snapshot = WipSnapshot(viewer, items, warnings, self._client.quota())
        with self._lock:
            self._cache[key] = (self._clock() + self._cache_seconds, snapshot)
        return snapshot

    def _search(self, query: str) -> tuple[dict[str, str], int, int]:
        """The open pull requests one search finds (up to GitHub's 1000), as
        id -> updatedAt, how many it listed and how many it says there are."""
        found: dict[str, str] = {}
        after = None
        listed = total = 0
        for _ in range(WIP_SEARCH_MAX_PAGES):
            data = self._client.graphql(WIP_IDS_QUERY, {"q": query, "after": after})
            search = data.get("search") or {}
            total = int(search.get("issueCount") or 0)
            for node in search.get("nodes") or []:
                listed += 1
                # the index lags behind a merge or a close, the node itself does not
                if node and node.get("id") and node.get("state") == "OPEN":
                    found[node["id"]] = node.get("updatedAt") or ""
            page = search.get("pageInfo") or {}
            if not page.get("hasNextPage"):
                break
            after = page.get("endCursor")
        return found, listed, total

    def _kept_pulls(self, updated: dict[str, str]) -> dict[str, dict]:
        """The pull requests read lately that have not changed since, by id;
        forgets the reads that are too old to reuse."""
        now = self._clock()
        with self._lock:
            self._pulls_read = {
                key: read for key, read in self._pulls_read.items() if now - read[1] < WIP_PULL_REFRESH
            }
            return {
                key: node
                for key, (stamp, _, node) in self._pulls_read.items()
                if updated.get(key) == stamp and stamp
            }

    def _keep_pulls(self, nodes: dict[str, dict], updated: dict[str, str]) -> None:
        now = self._clock()
        with self._lock:
            for key, node in nodes.items():
                self._pulls_read[key] = (updated.get(key, ""), now, node)

    def _pulls(self, ids: list[str]) -> list[dict]:
        """A few pull requests with everything the view shows of them."""
        data = self._client.graphql(WIP_PULLS_QUERY, {"ids": ids})
        return [node for node in data.get("nodes") or [] if node]

    def _branches(self, org: str, repos: list[str], since: datetime, splits: Splits) -> _Listing:
        """The branches of a few repos worth comparing: a commit since
        `since`, never a pull request, not the default branch. One query per
        page round, as for the default branches' history."""
        listing = _Listing()
        cursors: dict[str, str | None] = dict.fromkeys(repos)
        pages = 0
        while cursors:
            if pages == WIP_BRANCH_PAGES:
                listing.cut += [f"{org}/{name}" for name in cursors]
                break
            pages += 1
            answers, gave_up = in_halves(
                partial(self._branch_page, org, dict(cursors)), list(cursors), splits
            )
            for name in gave_up:
                listing.slow.append(f"{org}/{name}")
                cursors.pop(name)
            for name, repository in (pair for answer in answers for pair in answer.items()):
                if not isinstance(repository, dict):
                    listing.missing.append(f"{org}/{name}")
                    cursors.pop(name)
                    continue
                full = repository.get("nameWithOwner") or f"{org}/{name}"
                default = (repository.get("defaultBranchRef") or {}).get("name") or ""
                refs = repository.get("refs") or {}
                for node in filter(None, refs.get("nodes") or []):
                    branch = node.get("name") or ""
                    committed = parse_timestamp((node.get("target") or {}).get("committedDate"))
                    had_pull = (node.get("associatedPullRequests") or {}).get("totalCount")
                    recent = committed is not None and committed >= since
                    if default and branch not in ("", default) and not had_pull and recent:
                        listing.branches.append(_Branch(org, name, full, branch, default))
                page = refs.get("pageInfo") or {}
                if page.get("hasNextPage"):
                    cursors[name] = page.get("endCursor")
                else:
                    cursors.pop(name)
        return listing

    def _branch_page(self, org: str, cursors: dict[str, str | None], names: list[str]) -> dict:
        """The next page of branches of a few repos, by repo name (None when
        the repo cannot be read)."""
        parts = [
            BRANCHES_PART.format(
                index=index,
                owner=json.dumps(org),
                name=json.dumps(name),
                after=f", after: {json.dumps(cursors[name])}" if cursors[name] else "",
            )
            for index, name in enumerate(names)
        ]
        data = self._client.graphql("query { " + " ".join(parts) + " }", {})
        return {name: data.get(f"r{index}") for index, name in enumerate(names)}

    def _compare(self, branches: list[_Branch]) -> tuple[list[WipItem], int, int]:
        """Branches compared with their default branch in one query: the work
        in progress they hold, how many were left out because their newest
        commit has no linked account, and how many could not be compared."""
        parts = [
            COMPARE_PART.format(
                index=index,
                owner=json.dumps(branch.org),
                name=json.dumps(branch.repo),
                branch=json.dumps(branch.name),
                commits=WIP_COMMITS,
            )
            for index, branch in enumerate(branches)
        ]
        data = self._client.graphql("query { " + " ".join(parts) + " }", {})
        items: list[WipItem] = []
        unlinked = failed = 0
        for index, branch in enumerate(branches):
            repository = data.get(f"c{index}")
            compare = ((repository or {}).get("defaultBranchRef") or {}).get("compare")
            if not isinstance(compare, dict):
                failed += 1
                continue
            item = branch_wip(branch.full, branch.default, branch.name, compare)
            if item is None:
                continue  # nothing the default branch lacks
            if not item.author:
                unlinked += 1
                continue
            items.append(item)
        return items, unlinked, failed
