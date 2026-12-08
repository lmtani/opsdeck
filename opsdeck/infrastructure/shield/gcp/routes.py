"""The ways in through a project's load balancers, read from the Compute
Engine API (roles/compute.viewer).

A URL map (the load balancer the metrics name) sends each host and path to a
backend service. The backend service is where a Cloud Armor policy is attached
and where Identity-Aware Proxy is switched on, and its serverless network
endpoint group names the App Engine or Cloud Run service behind it. So one
route is one (URL map, backend service) pair: a backend service no URL map
uses is not a way in and is left out.
"""

import re
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor

from opsdeck.domain.errors import ShieldError
from opsdeck.domain.shield import Route, RouteMap, Surface, SurfaceRole
from opsdeck.infrastructure.shield.gcp.doors import IAP, ServiceAdminClient, _get

# projects/p/regions/r/networkEndpointGroups/n, whatever host the link was written with
_GROUP = re.compile(r"/projects/(?P<path>[^/]+/regions/(?P<region>[^/]+)/networkEndpointGroups/[^/?#]+)$")
_BACKEND_KEYS = ("service", "defaultService", "backendService")


def _last(link: object) -> str:
    return link.rstrip("/").rpartition("/")[2] if isinstance(link, str) else ""


def _backends_in(node: object) -> list[str]:
    """The backend services a piece of a URL map sends to, in order."""
    found: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key in _BACKEND_KEYS and isinstance(value, str):
                if "/backendServices/" in value:  # not a backend bucket
                    found.append(_last(value))
            else:
                found += _backends_in(value)
    elif isinstance(node, list):
        for item in node:
            found += _backends_in(item)
    return found


def _leads(url_map: dict) -> dict[str, set[str]]:
    """Each backend service a URL map uses, with the hosts sent to it; no
    hosts = it only takes what no host rule matched."""
    hosts_of: dict[str, set[str]] = {}
    for rule in url_map.get("hostRules") or ():
        if isinstance(rule, dict):
            hosts = {str(host) for host in rule.get("hosts") or ()}
            hosts_of.setdefault(str(rule.get("pathMatcher") or ""), set()).update(hosts)
    leads: dict[str, set[str]] = {}
    default = {key: url_map.get(key) for key in ("defaultService", "defaultRouteAction")}
    for backend in _backends_in(default):
        leads.setdefault(backend, set())
    for matcher in url_map.get("pathMatchers") or ():
        if isinstance(matcher, dict):
            for backend in _backends_in(matcher):
                leads.setdefault(backend, set()).update(hosts_of.get(str(matcher.get("name") or ""), ()))
    return leads


def _served(group: dict) -> tuple[str, str] | None:
    """The (platform, service) a serverless endpoint group leads to; None for
    any other group and for one that picks the service from the URL."""
    for key, platform, fallback in (("appEngine", "app_engine", "default"), ("cloudRun", "cloud_run", "")):
        target = group.get(key)
        if isinstance(target, dict) and not target.get("urlMask"):
            name = str(target.get("service") or fallback)
            return (platform, name) if name else None
    return None


def _group_path(link: object) -> str:
    found = _GROUP.search(link) if isinstance(link, str) else None
    return found["path"] if found else ""


def group_regions(backends: Sequence[dict]) -> list[str]:
    """The regions whose endpoint groups the backends send to."""
    regions = set()
    for backend in backends:
        for target in backend.get("backends") or ():
            found = _GROUP.search(str(_get(target, "group") or ""))
            if found:
                regions.add(found["region"])
    return sorted(regions)


def routes_from(
    url_maps: Sequence[dict], backends: Sequence[dict], groups: Sequence[dict], scope: str = ""
) -> list[Route]:
    """One route per backend service a URL map uses and per service behind
    it, ordered by gateway and name."""
    served = {_group_path(group.get("selfLink")): _served(group) for group in groups}
    by_name = {str(backend.get("name")): backend for backend in backends}
    routes: list[Route] = []
    for url_map in url_maps:
        gateway = str(url_map.get("name") or "")
        for name, hosts in _leads(url_map).items():
            backend = by_name.get(name)
            if backend is None:
                continue
            policy = _last(backend.get("securityPolicy")) or _last(backend.get("edgeSecurityPolicy"))
            sign_in = IAP if _get(backend, "iap", "enabled") is True else ""
            targets: list[tuple[str, str] | None] = []
            for target in backend.get("backends") or ():
                service = served.get(_group_path(_get(target, "group")))
                if service and service not in targets:
                    targets.append(service)
            for service in targets or [None]:
                surface = Surface(SurfaceRole.SERVICE, *service, scope) if service else None
                routes.append(Route(gateway, name, policy, sign_in, surface, tuple(sorted(hosts)), scope))
    return sorted(routes, key=lambda route: (route.gateway, route.name))


def read_routes(
    client: ServiceAdminClient, project: str, surfaces: Sequence[Surface], workers: int = 6
) -> RouteMap:
    """The routes of the source's project and of every other project among
    the surfaces; one that cannot be read is reported with the reason."""
    routes: list[Route] = []
    unread: dict[str, str] = {}
    for owner in sorted({project} | {surface.scope for surface in surfaces if surface.scope}):
        scope = "" if owner == project else owner
        try:
            routes += _routes(client, owner, scope, workers)
        except ShieldError as error:
            unread[scope] = str(error)
    return RouteMap(tuple(routes), unread)


def _routes(client: ServiceAdminClient, project: str, scope: str, workers: int) -> list[Route]:
    url_maps = client.url_maps(project)
    if not url_maps:
        return []
    used = {name for url_map in url_maps for name in _leads(url_map)}
    backends = [backend for backend in client.backend_services(project) if backend.get("name") in used]
    regions = group_regions(backends)
    groups: list[dict] = []
    if regions:
        with ThreadPoolExecutor(max_workers=min(workers, len(regions))) as pool:
            for found in pool.map(lambda region: client.endpoint_groups(project, region), regions):
                groups += found
    return routes_from(url_maps, backends, groups, scope)
