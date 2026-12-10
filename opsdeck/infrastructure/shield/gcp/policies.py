"""How a project's Cloud Armor policies are set up, read from the Compute
Engine API (roles/compute.viewer).

A policy is a list of rules tried by priority, the lowest number first; the
first one that matches decides. A rule in preview is evaluated and logged, but
never enforced: the balancer's request log says what it would have done
(`previewSecurityPolicy`) and the request goes on to the next rule. So a
policy full of deny rules may be denying nothing, which only its rules tell.

A rule goes by its priority, the one name it has: the request log names the
rule that judged a request the same way.
"""

from collections.abc import Iterator, Sequence

from opsdeck.domain.errors import ShieldError
from opsdeck.domain.shield import Policy, PolicyRule, RuleAction, Surface
from opsdeck.infrastructure.shield.gcp.doors import ServiceAdminClient, _get

PLATFORM = "cloud_armor"
DEFAULT_PRIORITY = 2147483647  # the rule every policy ends with: what no other rule matched
RANGES_NAMED = 3  # address ranges spelled out in a rule's match
MAX_TEXT = 300
_LIMITS = ("throttle", "rate_based_ban")
_ASLEEP = "they log what they would stop and let it through"


def _action(text: str) -> RuleAction:
    if text == "allow":
        return RuleAction.ALLOW
    if text.startswith("deny"):
        return RuleAction.DENY
    if text in _LIMITS:
        return RuleAction.LIMIT
    return RuleAction.OTHER


def _match(rule: dict) -> str:
    """What a rule matches, as the policy writes it: its expression, or the
    address ranges it lists."""
    expression = _get(rule, "match", "expr", "expression")
    if isinstance(expression, str) and expression:
        return expression[:MAX_TEXT]
    listed = _get(rule, "match", "config", "srcIpRanges")
    ranges = [str(item) for item in listed] if isinstance(listed, list) else []
    if ranges == ["*"]:
        return "any address"
    if len(ranges) > RANGES_NAMED:
        return f"{len(ranges)} address ranges"
    return ", ".join(ranges)


def _limit(rule: dict) -> str:
    """A rate limit in the policy's own terms: 500 requests per 60 s per IP,
    then deny(403)."""
    options = rule.get("rateLimitOptions")
    count = _get(options, "rateLimitThreshold", "count")
    seconds = _get(options, "rateLimitThreshold", "intervalSec")
    if not count or not seconds:
        return ""
    key = str(_get(options, "enforceOnKey") or "")
    text = f"{count} requests per {seconds} s" + (f" per {key}" if key and key != "ALL" else "")
    exceeded = _get(options, "exceedAction")
    if exceeded:
        text += f", then {exceeded}"
    banned = _get(options, "banDurationSec")
    return text + (f", banned for {banned} s" if banned else "")


def _priority(rule: dict) -> int:
    value = rule.get("priority")
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _rule(rule: dict) -> PolicyRule:
    said = str(rule.get("description") or "").strip()[:MAX_TEXT]
    if not said and _priority(rule) == DEFAULT_PRIORITY:
        said = "the default rule"
    action = str(rule.get("action") or "")
    kind = _action(action)
    return PolicyRule(
        name=str(_priority(rule)),
        action=kind,
        match=_match(rule),
        preview=rule.get("preview") is True,
        # an action the domain has no word for is told as the policy writes it
        detail="; ".join(
            part for part in (action if kind is RuleAction.OTHER else "", _limit(rule), said) if part
        ),
    )


def _cautions(rules: Sequence[PolicyRule]) -> Iterator[str]:
    stops = [rule for rule in rules if rule.action in (RuleAction.DENY, RuleAction.LIMIT)]
    asleep = [rule for rule in stops if rule.preview]
    if not stops:
        yield "None of its rules denies or limits anything: every request goes through."
        return
    if len(asleep) == len(stops):
        yield f"Every rule of it that denies or limits is in preview: {_ASLEEP}."
    elif asleep:
        yield f"{len(asleep)} of its {len(stops)} rules that deny or limit are in preview: {_ASLEEP}."
    limits = any(rule.action is RuleAction.LIMIT and not rule.preview for rule in rules)
    if rules[-1].action is RuleAction.ALLOW and not limits:
        yield "No rule limits how often one address may ask."


def policy_from(surface: Surface, item: dict) -> Policy:
    """A policy from the API's answer, its rules in the order they are tried."""
    listed = item.get("rules")
    found = sorted((rule for rule in listed or () if isinstance(rule, dict)), key=_priority)
    rules = tuple(_rule(rule) for rule in found)
    return Policy(surface, rules, tuple(_cautions(rules)))


def read_policies(client: ServiceAdminClient, project: str, surfaces: Sequence[Surface]) -> list[Policy]:
    """One Policy per surface, each read in the project it lives in; a project
    that cannot be read leaves its policies with the reason."""
    listed: dict[str, dict[str, dict] | str] = {}
    for owner in sorted({surface.scope or project for surface in surfaces}):
        try:
            # a global policy comes first and keeps its name over a regional one
            found = reversed(client.security_policies(owner))
            listed[owner] = {str(item.get("name")): item for item in found}
        except ShieldError as error:
            listed[owner] = str(error)
    policies = []
    for surface in surfaces:
        known = listed[surface.scope or project]
        if surface.platform != PLATFORM:
            policies.append(Policy(surface, problem=f"The shield reads no rules of '{surface.platform}'."))
        elif isinstance(known, str):
            policies.append(Policy(surface, problem=known))
        elif surface.name in known:
            policies.append(policy_from(surface, known[surface.name]))
        else:
            policies.append(
                Policy(surface, problem="No Cloud Armor policy by this name is in the project now.")
            )
    return policies
