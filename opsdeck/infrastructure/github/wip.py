"""What the work-in-progress view reads.

Unmerged work is read in two passes over one thread pool:

1. every open pull request of the org or the feed's repos (a search, with
   review state, checks, conflicts and newest commits), side by side with
   the branches of the repos pushed since `since`: GraphQL lists branches
   by name only (an order by commit date is ignored for branches), so every
   page is read and the dates are compared here;
2. each branch with a commit since `since` that never had a pull request,
   is not the default branch and is not the base of an open pull request
   (an integration branch such as develop), compared with the default
   branch: what it is ahead and behind by, and who wrote its newest commit.

A snapshot is cached for a couple of minutes, keyed by the spec and `since`.
"""

import json
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime

from opsdeck.domain.common import parse_timestamp
from opsdeck.domain.github import FeedSpec, WipItem, WipSnapshot
from opsdeck.infrastructure.github.client import GithubClient
from opsdeck.infrastructure.github.parsing import branch_wip, pull_wip
from opsdeck.infrastructure.github.repos import org_repos
from opsdeck.infrastructure.github.search import search_queries

WIP_COMMITS = 30  # newest commits read per item: their times are the view's ticks
WIP_SEARCH_PAGE = 50  # pull requests per search page: each brings its commits and reviews
WIP_SEARCH_MAX_PAGES = 20  # GitHub serves at most 1000 results per search
WIP_REPOS_PER_QUERY = 10
WIP_BRANCH_PAGES = 5  # per repo, 100 branches each
WIP_COMPARES_PER_QUERY = 10
WIP_WORKERS = 6

WIP_SEARCH_QUERY = f"""
query($q: String!, $after: String) {{
  search(query: $q, type: ISSUE, first: {WIP_SEARCH_PAGE}, after: $after) {{
    issueCount
    pageInfo {{ hasNextPage endCursor }}
    nodes {{
      ... on PullRequest {{
        number title url isDraft createdAt headRefName baseRefName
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

    branches: list[_Branch]
    missing: list[str]
    cut: list[str]  # repos with more branches than WIP_BRANCH_PAGES pages


class WipReader:
    def __init__(self, client: GithubClient, clock: Callable[[], float], cache_seconds: float):
        self._client = client
        self._clock = clock
        self._cache_seconds = cache_seconds
        self._cache: dict[tuple, tuple[float, WipSnapshot]] = {}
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
        chunks = [repos[i : i + WIP_REPOS_PER_QUERY] for i in range(0, len(repos), WIP_REPOS_PER_QUERY)]
        queries = search_queries(spec.org, list(spec.repos), "", base="is:pr is:open archived:false")
        warnings: list[str] = []
        with ThreadPoolExecutor(max_workers=WIP_WORKERS) as pool:
            searches = [pool.submit(self._search, query) for query in queries]
            listings = [pool.submit(self._branches, spec.org, chunk, since) for chunk in chunks]
            pulls: dict[tuple[str, int], WipItem] = {}
            for query, future in zip(queries, searches, strict=True):
                nodes, total = future.result()
                for item in filter(None, map(pull_wip, nodes)):
                    pulls[(item.repo.lower(), item.number)] = item
                if total > len(nodes):
                    warnings.append(
                        f"Search returned {len(nodes)} of {total} open pull requests for `{query}`:"
                        " the others are missing. Pick fewer repositories."
                    )
            # a branch open pull requests merge into is an integration branch, not work in progress
            bases = {(item.repo.lower(), item.base) for item in pulls.values()}
            candidates: list[_Branch] = []
            missing: list[str] = []
            cut: list[str] = []
            for listing in (future.result() for future in listings):
                candidates += [b for b in listing.branches if (b.full.lower(), b.name) not in bases]
                missing += listing.missing
                cut += listing.cut
            batches = [
                candidates[i : i + WIP_COMPARES_PER_QUERY]
                for i in range(0, len(candidates), WIP_COMPARES_PER_QUERY)
            ]
            compared = [future.result() for future in [pool.submit(self._compare, b) for b in batches]]

        items = list(pulls.values())
        unlinked = failed = 0
        for found, batch_unlinked, batch_failed in compared:
            items += found
            unlinked += batch_unlinked
            failed += batch_failed
        if missing and spec.repos:
            warnings.insert(
                0,
                f"Could not read the branches of {', '.join(missing)}: missing or not visible to the token.",
            )
        if cut:
            warnings.append(
                f"Read only the first {WIP_BRANCH_PAGES * 100} branches of {', '.join(cut)}:"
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

    def _search(self, query: str) -> tuple[list[dict], int]:
        """The open pull requests one search finds (up to GitHub's 1000), and
        how many it says there are."""
        nodes: list[dict] = []
        after = None
        total = 0
        for _ in range(WIP_SEARCH_MAX_PAGES):
            data = self._client.graphql(WIP_SEARCH_QUERY, {"q": query, "after": after})
            search = data.get("search") or {}
            total = int(search.get("issueCount") or 0)
            nodes.extend(node for node in search.get("nodes") or [] if node)
            page = search.get("pageInfo") or {}
            if not page.get("hasNextPage"):
                break
            after = page.get("endCursor")
        return nodes, total

    def _branches(self, org: str, repos: list[str], since: datetime) -> _Listing:
        """The branches of a few repos worth comparing: a commit since
        `since`, never a pull request, not the default branch. One query per
        page round, as for the default branches' history."""
        listing = _Listing([], [], [])
        cursors: dict[str, str | None] = dict.fromkeys(repos)
        pages = 0
        while cursors:
            if pages == WIP_BRANCH_PAGES:
                listing.cut += [f"{org}/{name}" for name in cursors]
                break
            pages += 1
            names = list(cursors)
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
            for index, name in enumerate(names):
                repository = data.get(f"r{index}")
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
