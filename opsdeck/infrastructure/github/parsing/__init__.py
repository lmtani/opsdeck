"""Pure functions that turn GitHub API payloads into domain objects: events
(REST events API and the GraphQL PR search), the context of one subject,
the contributions of the contributors view and the work in progress of the
wip view. No I/O."""

from opsdeck.infrastructure.github.parsing.context import (
    context_from_api,
    pull_number,
    pull_stats_from_api,
    review_thread,
    thread_comment_from_api,
)
from opsdeck.infrastructure.github.parsing.contributions import commit_contributions, search_contributions
from opsdeck.infrastructure.github.parsing.events import events_from_search_pull, parse_event, ref_name
from opsdeck.infrastructure.github.parsing.wip import branch_wip, pull_wip

__all__ = [
    "branch_wip",
    "commit_contributions",
    "context_from_api",
    "events_from_search_pull",
    "parse_event",
    "pull_number",
    "pull_stats_from_api",
    "pull_wip",
    "ref_name",
    "review_thread",
    "search_contributions",
    "thread_comment_from_api",
]
