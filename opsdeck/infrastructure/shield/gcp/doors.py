"""How Cloud Run services and App Engine services let requests in, read from
their admin APIs (roles/run.viewer and roles/appengine.appViewer) and, for the
load balancers in front of them, from the Compute Engine API
(roles/compute.viewer).

Cloud Run: the ingress setting says where requests may come from; who may
call is the service's IAM policy (a grant to allUsers or allAuthenticatedUsers
opens it, otherwise callers need an identity that IAM allows), unless
Identity-Aware Proxy sits in front or the invoker check is switched off.
App Engine has no such check: the platform lets anyone in unless the app is
behind Identity-Aware Proxy, and each service has its own ingress setting.

A load balancer reaches a serverless service through a backend service whose
serverless network endpoint group names it, and Identity-Aware Proxy is
switched on per backend service. That sign-in only meets the requests that
come through the load balancer: a service whose ingress is "all" still answers
at its own address without it.

Nothing here knows what the application does with a request: an open service
may well ask for a login of its own.
"""

import re
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

from opsdeck.domain.errors import ShieldError
from opsdeck.domain.shield import Access, Door, Reach, Surface
from opsdeck.infrastructure.shield.gcp.rest import GoogleRestClient, error_message, json_object

RUN = "https://run.googleapis.com"
APP_ENGINE = "https://appengine.googleapis.com/v1"
COMPUTE = "https://compute.googleapis.com/compute/v1"
MAX_PAGES = 5
IAP = "Identity-Aware Proxy"
_PRODUCTS = {
    "run": ("Cloud Run Admin API", "the Cloud Run services", "roles/run.viewer"),
    "appengine": ("App Engine Admin API", "the App Engine services", "roles/appengine.appViewer"),
    "compute": ("Compute Engine API", "the load balancers", "roles/compute.viewer"),
}
# projects/p/regions/r/networkEndpointGroups/n, whatever host the link was written with
_GROUP = re.compile(r"/projects/(?P<path>[^/]+/regions/(?P<region>[^/]+)/networkEndpointGroups/[^/?#]+)$")
EVERYONE = {"allUsers": "allUsers may invoke it", "allAuthenticatedUsers": "any Google account may invoke it"}
_RUN_REACH = {
    "all": Reach.ANYWHERE,
    "internal": Reach.INTERNAL,
    "internal-and-cloud-load-balancing": Reach.GATEWAY,
}
_APP_ENGINE_REACH = {
    "INGRESS_TRAFFIC_ALLOWED_UNSPECIFIED": Reach.ANYWHERE,
    "INGRESS_TRAFFIC_ALLOWED_ALL": Reach.ANYWHERE,
    "INGRESS_TRAFFIC_ALLOWED_INTERNAL_ONLY": Reach.INTERNAL,
    "INGRESS_TRAFFIC_ALLOWED_INTERNAL_AND_LB": Reach.GATEWAY,
}
_OPENNESS = {Access.OPEN: 0, Access.SIGN_IN: 1, Access.IDENTITY: 2}


class ServiceAdminClient(GoogleRestClient):
    """The few reads of the Cloud Run, App Engine and Compute Engine APIs a
    door needs."""

    name = "The Cloud Run, App Engine and Compute Engine APIs"
    scopes = ("https://www.googleapis.com/auth/cloud-platform",)

    def run_services(self, project: str) -> list[dict]:
        """Every Cloud Run service of the project, whatever its region."""
        url = f"{RUN}/apis/serving.knative.dev/v1/namespaces/{project}/services"
        found: list[dict] = []
        token = ""
        for _ in range(MAX_PAGES):
            page = self._read(url, [("continue", token)] if token else [], project, "run")
            found += [item for item in page.get("items") or () if isinstance(item, dict)]
            token = _get(page, "metadata", "continue") or ""
            if not token:
                break
        return found

    def run_policy(self, project: str, location: str, service: str) -> dict:
        url = f"{RUN}/v1/projects/{project}/locations/{location}/services/{service}:getIamPolicy"
        return self._read(url, [], project, "run")

    def app_engine_app(self, project: str) -> dict:
        return self._read(f"{APP_ENGINE}/apps/{project}", [], project, "appengine")

    def app_engine_services(self, project: str) -> list[dict]:
        url = f"{APP_ENGINE}/apps/{project}/services"
        found: list[dict] = []
        token = ""
        for _ in range(MAX_PAGES):
            page = self._read(url, [("pageToken", token)] if token else [], project, "appengine")
            found += [item for item in page.get("services") or () if isinstance(item, dict)]
            token = page.get("nextPageToken") or ""
            if not token:
                break
        return found

    def backend_services(self, project: str) -> list[dict]:
        """Every load balancer backend of the project, global and regional:
        its name, whether Identity-Aware Proxy is on and the groups it sends to."""
        url = f"{COMPUTE}/projects/{project}/aggregated/backendServices"
        fields = "items/*/backendServices(name,iap/enabled,backends/group),nextPageToken"
        found: list[dict] = []
        token = ""
        for _ in range(MAX_PAGES):
            params = [("fields", fields)] + ([("pageToken", token)] if token else [])
            page = self._read(url, params, project, "compute")
            scopes = page.get("items")
            for scope in scopes.values() if isinstance(scopes, dict) else ():
                found += [item for item in _get(scope, "backendServices") or () if isinstance(item, dict)]
            token = page.get("nextPageToken") or ""
            if not token:
                break
        return found

    def endpoint_groups(self, project: str, region: str) -> list[dict]:
        """The network endpoint groups of one region (the aggregated list
        leaves the serverless ones out)."""
        url = f"{COMPUTE}/projects/{project}/regions/{region}/networkEndpointGroups"
        fields = "items(selfLink,appEngine,cloudRun),nextPageToken"
        found: list[dict] = []
        token = ""
        for _ in range(MAX_PAGES):
            params = [("fields", fields)] + ([("pageToken", token)] if token else [])
            page = self._read(url, params, project, "compute")
            found += [item for item in page.get("items") or () if isinstance(item, dict)]
            token = page.get("nextPageToken") or ""
            if not token:
                break
        return found

    def _read(self, url: str, params, project: str, api: str) -> dict:
        response = self._request(url, params)
        status = response.status_code
        if status == 200:
            return json_object(response) or {}
        product, what, role = _PRODUCTS[api]
        detail = error_message(response)
        if status == 403 and ("has not been used" in detail or "is disabled" in detail):
            raise ShieldError(
                f"The {product} is not enabled for project '{project}' (or for the quota project"
                f" of the credentials): `gcloud services enable {api}.googleapis.com --project {project}`."
            )
        if status == 403:
            raise ShieldError(
                f"No permission to read {what} of project '{project}'. Grant {role}"
                " on it to the account behind the credentials."
            )
        raise ShieldError(f"The {product} failed ({status}): {detail}")


def _get(record, *path):
    for key in path:
        if not isinstance(record, dict):
            return None
        record = record.get(key)
    return record


def run_door(surface: Surface, service: dict, policy: dict | None, problem: str = "") -> Door:
    """A Cloud Run service's door. `policy` is its IAM policy; None with
    `problem` when it could not be read."""
    notes = _get(service, "metadata", "annotations") or {}
    reach = _RUN_REACH.get(str(notes.get("run.googleapis.com/ingress", "")))
    if notes.get("run.googleapis.com/iap-enabled") == "true":
        return Door(surface, Access.SIGN_IN, reach, "Identity-Aware Proxy")
    if notes.get("run.googleapis.com/invoker-iam-disabled") == "true":
        return Door(surface, Access.OPEN, reach, "the invoker check is off")
    if policy is None:
        return Door(surface, None, reach, problem)
    members = {
        member
        for binding in policy.get("bindings") or ()
        if isinstance(binding, dict)
        for member in binding.get("members") or ()
    }
    for everyone, words in EVERYONE.items():
        if everyone in members:
            return Door(surface, Access.OPEN, reach, words)
    return Door(surface, Access.IDENTITY, reach, "IAM")


def app_engine_door(surface: Surface, app: dict, service: dict | None) -> Door:
    reach = _APP_ENGINE_REACH.get(
        str(
            _get(service, "networkSettings", "ingressTrafficAllowed") or "INGRESS_TRAFFIC_ALLOWED_UNSPECIFIED"
        )
    )
    if _get(app, "iap", "enabled") is True:
        return Door(surface, Access.SIGN_IN, reach, "Identity-Aware Proxy")
    return Door(surface, Access.OPEN, reach, "App Engine has no check of its own")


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


def gateway_sign_ins(backends: Sequence[dict], groups: Sequence[dict]) -> dict[tuple[str, str], bool]:
    """For each (platform, service) a load balancer leads to, whether every
    backend service on the way asks for a sign-in: one without it is a way in
    that asks nothing."""
    served = {_group_path(group.get("selfLink")): _served(group) for group in groups}
    asks: dict[tuple[str, str], bool] = {}
    for backend in backends:
        signs_in = _get(backend, "iap", "enabled") is True
        for target in backend.get("backends") or ():
            service = served.get(_group_path(_get(target, "group")))
            if service:
                asks[service] = asks.get(service, True) and signs_in
    return asks


def _widest(doors: Sequence[Door]) -> Door:
    """Of one name's services in several regions, the one that lets the most in."""
    return min(
        doors,
        key=lambda door: (
            _OPENNESS.get(door.access, 3) if door.access else 3,
            door.reach is not Reach.ANYWHERE,
        ),
    )


def read_doors(
    client: ServiceAdminClient, project: str, surfaces: Sequence[Surface], workers: int = 6
) -> list[Door]:
    """One door per surface, in order. Each surface is asked about in its own
    project (its scope, else the source's) and only the platforms among the
    surfaces are asked; a platform that cannot be read leaves its doors
    unknown, with the reason, instead of failing the others, and so do the
    load balancers of a project for what its gateways ask."""
    known: dict[Surface, Door] = {}
    for platform, read in (("cloud_run", _run_doors), ("app_engine", _app_engine_doors)):
        for owner in sorted(
            {surface.scope or project for surface in surfaces if surface.platform == platform}
        ):
            mine = [
                surface
                for surface in surfaces
                if surface.platform == platform and (surface.scope or project) == owner
            ]
            try:
                known.update(read(client, owner, mine, workers))
            except ShieldError as error:
                known.update({surface: Door(surface, detail=str(error)) for surface in mine})
    doors = [known.get(surface, Door(surface)) for surface in surfaces]
    fronts: dict[str, dict[tuple[str, str], bool] | str] = {}
    for owner in sorted({door.surface.scope or project for door in doors}):
        try:
            fronts[owner] = _gateways(client, owner, workers)
        except ShieldError as error:
            fronts[owner] = str(error)
    return [_fronted(door, fronts[door.surface.scope or project]) for door in doors]


def _fronted(door: Door, front: dict[tuple[str, str], bool] | str) -> Door:
    if isinstance(front, str):
        return replace(door, gateway=None, gateway_detail=front)
    if front.get((door.surface.platform, door.surface.name)):
        return replace(door, gateway=Access.SIGN_IN, gateway_detail=IAP)
    return replace(door, gateway=Access.OPEN)


def _gateways(client: ServiceAdminClient, project: str, workers: int) -> dict[tuple[str, str], bool]:
    backends = client.backend_services(project)
    regions = group_regions(backends)
    if not regions:
        return {}
    with ThreadPoolExecutor(max_workers=min(workers, len(regions))) as pool:
        groups = [
            group
            for found in pool.map(lambda region: client.endpoint_groups(project, region), regions)
            for group in found
        ]
    return gateway_sign_ins(backends, groups)


def _run_doors(client: ServiceAdminClient, project: str, surfaces: Sequence[Surface], workers: int):
    wanted = {surface.name: surface for surface in surfaces}
    services = [item for item in client.run_services(project) if _get(item, "metadata", "name") in wanted]

    def door(service: dict) -> Door:
        name = _get(service, "metadata", "name")
        location = _get(service, "metadata", "labels", "cloud.googleapis.com/location") or ""
        try:
            return run_door(wanted[name], service, client.run_policy(project, location, name))
        except ShieldError as error:
            return run_door(wanted[name], service, None, str(error))

    found: dict[Surface, list[Door]] = {}
    if services:
        with ThreadPoolExecutor(max_workers=min(workers, len(services))) as pool:
            for item in pool.map(door, services):
                found.setdefault(item.surface, []).append(item)
    return {surface: _widest(doors) for surface, doors in found.items()}


def _app_engine_doors(client: ServiceAdminClient, project: str, surfaces: Sequence[Surface], workers: int):
    app = client.app_engine_app(project)
    services = {item.get("id"): item for item in client.app_engine_services(project)}
    return {surface: app_engine_door(surface, app, services.get(surface.name)) for surface in surfaces}
