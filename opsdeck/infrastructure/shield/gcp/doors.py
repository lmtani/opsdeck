"""How Cloud Run services and App Engine services let requests in, read from
their admin APIs (roles/run.viewer and roles/appengine.appViewer).

Cloud Run: the ingress setting says where requests may come from; who may
call is the service's IAM policy (a grant to allUsers or allAuthenticatedUsers
opens it, otherwise callers need an identity that IAM allows), unless
Identity-Aware Proxy sits in front or the invoker check is switched off.
App Engine has no such check: the platform lets anyone in unless the app is
behind Identity-Aware Proxy, and each service has its own ingress setting.

Identity-Aware Proxy is more often switched on at a load balancer, which is
not this module's to read: routes.py reads the load balancers, and the domain
rule puts what they ask on the door.

Cloud SQL (roles/cloudsql.viewer): an instance without a public address is
reached from the private network only; with one, the authorized networks say
who may connect, and with none listed only the Cloud SQL connectors get
through, which ask IAM first. Every connection still needs a database user.

Cloud Storage (roles/iam.securityReviewer, which reads permissions and no
data): every bucket of the project, whatever its traffic. One is open when its
IAM policy grants anything to allUsers or allAuthenticatedUsers, or when its
default object ACL makes new objects public, unless public access prevention
is enforced on it, which keeps those grants from taking effect. Its settings
say what else weakens it: no public access prevention on the bucket itself,
access set object by object, nothing to bring a deleted object back.

Nothing here knows what the application does with a request: an open service
may well ask for a login of its own.
"""

from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor

from opsdeck.domain.errors import ShieldError
from opsdeck.domain.shield import Access, Door, Reach, Store, Stores, Surface, SurfaceRole
from opsdeck.infrastructure.shield.gcp.rest import GoogleRestClient, error_message, json_object

RUN = "https://run.googleapis.com"
APP_ENGINE = "https://appengine.googleapis.com/v1"
COMPUTE = "https://compute.googleapis.com/compute/v1"
SQL = "https://sqladmin.googleapis.com/v1"
STORAGE = "https://storage.googleapis.com/storage/v1"
RESOURCE_MANAGER = "https://cloudresourcemanager.googleapis.com/v1"
MAX_PAGES = 5
IAP = "Identity-Aware Proxy"
_PRODUCTS = {
    "run": ("Cloud Run Admin API", "the Cloud Run services", "roles/run.viewer"),
    "appengine": ("App Engine Admin API", "the App Engine services", "roles/appengine.appViewer"),
    "compute": ("Compute Engine API", "the load balancers and their policies", "roles/compute.viewer"),
    "sqladmin": ("Cloud SQL Admin API", "the Cloud SQL instances", "roles/cloudsql.viewer"),
    "storage": ("Cloud Storage API", "the Cloud Storage buckets", "roles/iam.securityReviewer"),
    "cloudresourcemanager": (
        "Cloud Resource Manager API",
        "the audit log settings",
        "roles/iam.securityReviewer",
    ),
}
MAX_POLICIES = 400  # bucket permissions read per project; the rest are left unread
POLICY_WORKERS = 16  # one small read per bucket: many at once
_BUCKET_FIELDS = (
    "items(name,location,iamConfiguration,versioning/enabled,softDeletePolicy/retentionDurationSeconds,"
    "defaultObjectAcl(entity)),nextPageToken"
)
PUBLIC = {"allUsers": "anyone", "allAuthenticatedUsers": "any Google account"}
NETWORKS_NAMED = 8  # authorized networks spelled out in a door's detail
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


class _Refused(ShieldError):
    """The credentials lack the permission (unlike an API that is not enabled)."""


class ServiceAdminClient(GoogleRestClient):
    """The few reads of the Cloud Run, App Engine, Compute Engine, Cloud SQL,
    Cloud Storage and Resource Manager APIs the doors, the routes, the
    stores and their readers need."""

    name = "The Google Cloud admin APIs"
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
        its name, its Cloud Armor policy, whether Identity-Aware Proxy is on
        and the groups it sends to."""
        url = f"{COMPUTE}/projects/{project}/aggregated/backendServices"
        fields = (
            "items/*/backendServices(name,iap/enabled,securityPolicy,edgeSecurityPolicy,backends/group),"
            "nextPageToken"
        )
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

    def sql_instances(self, project: str) -> list[dict]:
        url = f"{SQL}/projects/{project}/instances"
        found: list[dict] = []
        token = ""
        for _ in range(MAX_PAGES):
            page = self._read(url, [("pageToken", token)] if token else [], project, "sqladmin")
            found += [item for item in page.get("items") or () if isinstance(item, dict)]
            token = page.get("nextPageToken") or ""
            if not token:
                break
        return found

    def buckets(self, project: str) -> list[dict]:
        """Every bucket of the project with the settings its door depends on.
        The default object ACL is only sent to who may read permissions; an
        account that may only list buckets gets them without it."""
        url = f"{STORAGE}/b"
        found: list[dict] = []
        token = ""
        projection = "full"
        for _ in range(MAX_PAGES):
            params = [("project", project), ("projection", projection), ("maxResults", 1000)]
            params += [("fields", _BUCKET_FIELDS)] + ([("pageToken", token)] if token else [])
            try:
                page = self._read(url, params, project, "storage")
            except ShieldError:
                if projection != "full" or found:
                    raise
                projection = "noAcl"
                continue
            found += [item for item in page.get("items") or () if isinstance(item, dict)]
            token = page.get("nextPageToken") or ""
            if not token:
                break
        return found

    def bucket_policy(self, project: str, bucket: str) -> dict:
        url = f"{STORAGE}/b/{bucket}/iam"
        return self._read(url, [("optionsRequestedPolicyVersion", 3)], project, "storage")

    def project_policy(self, project: str) -> dict:
        """The project's own IAM policy, whose audit configs say which Data
        Access logs it writes."""
        url = f"{RESOURCE_MANAGER}/projects/{project}:getIamPolicy"
        body = {"options": {"requestedPolicyVersion": 3}}
        return self._read(url, [], project, "cloudresourcemanager", body)

    def refusals(self, project: str) -> list[str]:
        """What of the project the credentials may not read, one sentence
        each: one small read per product, side by side. Only a refusal for
        lack of permission counts: an API that is not enabled, or a product
        the project does not use, hides nothing."""
        small = [("maxResults", 1), ("fields", "nextPageToken")]
        reads: list[tuple[str, str, list, dict | None]] = [
            ("run", f"{RUN}/apis/serving.knative.dev/v1/namespaces/{project}/services", [("limit", 1)], None),
            ("appengine", f"{APP_ENGINE}/apps/{project}", [("fields", "id")], None),
            ("compute", f"{COMPUTE}/projects/{project}/aggregated/urlMaps", small, None),
            ("sqladmin", f"{SQL}/projects/{project}/instances", small, None),
            ("storage", f"{STORAGE}/b", [("project", project), *small], None),
            (
                "cloudresourcemanager",
                f"{RESOURCE_MANAGER}/projects/{project}:getIamPolicy",
                [],
                {"options": {"requestedPolicyVersion": 3}},
            ),
        ]

        def refused(read: tuple[str, str, list, dict | None]) -> str:
            api, url, params, body = read
            try:
                self._read(url, params, project, api, body)
            except _Refused:
                _, what, role = _PRODUCTS[api]
                return f"{what[0].upper()}{what[1:]} cannot be read: grant {role}"
            except ShieldError:
                pass
            return ""

        with ThreadPoolExecutor(max_workers=len(reads)) as pool:
            return [note for note in pool.map(refused, reads) if note]

    def url_maps(self, project: str) -> list[dict]:
        """Every URL map of the project, global and regional: a load balancer
        as the metrics name it, with the backends its hosts and paths go to."""
        url = f"{COMPUTE}/projects/{project}/aggregated/urlMaps"
        fields = (
            "items/*/urlMaps(name,defaultService,defaultRouteAction,hostRules,pathMatchers),nextPageToken"
        )
        found: list[dict] = []
        token = ""
        for _ in range(MAX_PAGES):
            params = [("fields", fields)] + ([("pageToken", token)] if token else [])
            page = self._read(url, params, project, "compute")
            scopes = page.get("items")
            for scope in scopes.values() if isinstance(scopes, dict) else ():
                found += [item for item in _get(scope, "urlMaps") or () if isinstance(item, dict)]
            token = page.get("nextPageToken") or ""
            if not token:
                break
        return found

    def security_policies(self, project: str) -> list[dict]:
        """Every Cloud Armor policy of the project, global ones first, with
        its rules: what each matches, what it does and whether it is only
        in preview."""
        url = f"{COMPUTE}/projects/{project}/aggregated/securityPolicies"
        fields = (
            "items/*/securityPolicies(name,rules(priority,action,preview,description,"
            "match(config/srcIpRanges,expr/expression),"
            "rateLimitOptions(rateLimitThreshold,banDurationSec,enforceOnKey,exceedAction))),nextPageToken"
        )
        found: list[dict] = []
        token = ""
        for _ in range(MAX_PAGES):
            params = [("fields", fields)] + ([("pageToken", token)] if token else [])
            page = self._read(url, params, project, "compute")
            scopes = page.get("items")
            for scope in scopes.values() if isinstance(scopes, dict) else ():
                found += [item for item in _get(scope, "securityPolicies") or () if isinstance(item, dict)]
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

    def _read(self, url: str, params, project: str, api: str, body: dict | None = None) -> dict:
        response = self._request(url, params, body)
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
            raise _Refused(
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


def _everyone(network: str) -> bool:
    """Whether an authorized network is the whole internet (0.0.0.0/0, ::/0)."""
    return network.strip().endswith("/0")


def sql_door(surface: Surface, instance: dict) -> Door:
    """A Cloud SQL instance's door: which networks may connect to it, and the
    settings that weaken it. Every connection needs a database user, so the
    access is always an identity."""
    settings = _get(instance, "settings") or {}
    ip = _get(settings, "ipConfiguration") or {}
    networks = [item for item in ip.get("authorizedNetworks") or () if isinstance(item, dict)]
    values = [str(item.get("value") or "") for item in networks]
    if ip.get("ipv4Enabled") is not True:
        reach, detail = Reach.INTERNAL, "it has no public address"
    elif not networks:
        reach = Reach.GATEWAY
        detail = "a public address with no authorized network: only the Cloud SQL connectors, which ask IAM"
    else:
        reach = Reach.ANYWHERE if any(_everyone(value) for value in values) else Reach.LISTED
        named = [
            f"{item.get('name')} ({value})" if item.get("name") else value
            for item, value in zip(networks, values, strict=True)
        ]
        more = len(named) - NETWORKS_NAMED
        detail = (
            f"{len(named)} authorized network{'' if len(named) == 1 else 's'}: "
            + ", ".join(named[:NETWORKS_NAMED])
            + (f" and {more} more" if more > 0 else "")
        )
    cautions = []
    plain = ip.get("sslMode") == "ALLOW_UNENCRYPTED_AND_ENCRYPTED" or (
        "sslMode" not in ip and ip.get("requireSsl") is not True
    )
    if plain and reach in (Reach.LISTED, Reach.ANYWHERE):
        cautions.append("Connections may come unencrypted: SSL is not required.")
    replica = instance.get("instanceType") == "READ_REPLICA_INSTANCE"
    if not replica and _get(settings, "backupConfiguration", "enabled") is not True:
        cautions.append("Automated backups are off.")
    if settings.get("deletionProtectionEnabled") is not True:
        cautions.append("Deletion protection is off.")
    listed = tuple(value for value in values if value) if ip.get("ipv4Enabled") is True else ()
    return Door(surface, Access.IDENTITY, reach, detail, cautions=tuple(cautions), networks=listed)


def _public_grants(policy: dict) -> list[str]:
    """What a bucket's IAM policy grants to everyone, as "anyone: role"."""
    bindings = [binding for binding in policy.get("bindings") or () if isinstance(binding, dict)]
    return sorted(
        {
            f"{member} ({binding.get('role')})"
            for binding in bindings
            for member in binding.get("members") or ()
            if member in PUBLIC
        }
    )


def bucket_door(surface: Surface, bucket: dict, policy: dict | None, problem: str = "") -> Door:
    """A Cloud Storage bucket's door. `policy` is its IAM policy; None with
    `problem` when it could not be read, and then the settings still say what
    weakens it. Buckets are reached through the Storage API, so from anywhere."""
    iam = _get(bucket, "iamConfiguration") or {}
    uniform = _get(iam, "uniformBucketLevelAccess", "enabled") is True
    prevented = iam.get("publicAccessPrevention") == "enforced"
    defaults = [] if uniform else [_get(entry, "entity") for entry in bucket.get("defaultObjectAcl") or ()]
    public_default = sorted({entity for entity in defaults if entity in PUBLIC})
    grants = _public_grants(policy) if policy is not None else []
    cautions = []
    if prevented and (grants or public_default):
        given = ", ".join(grants + [f"{entity} (default object ACL)" for entity in public_default])
        cautions.append(
            f"Public access prevention keeps these grants to everyone from taking effect: {given}."
        )
    if policy is None:
        access, detail = None, problem
    elif not prevented and grants:
        access = Access.OPEN
        detail = "it is granted to everyone: " + ", ".join(grants)
    elif not prevented and public_default:
        access = Access.OPEN
        detail = "new objects are readable by " + " and ".join(PUBLIC[entity] for entity in public_default)
    else:
        access, detail = Access.IDENTITY, "only the accounts granted on the bucket or its project"
    if not prevented and access is not Access.OPEN:
        cautions.append(
            "Public access prevention is not enforced on the bucket: a grant to allUsers would make it"
            " public, unless an organization policy prevents it."
        )
    if not uniform:
        cautions.append(
            "Access is also set object by object (fine-grained ACLs): an object made public on its own"
            " shows nowhere here."
        )
    soft_delete = str(_get(bucket, "softDeletePolicy", "retentionDurationSeconds") or "0")
    if soft_delete in ("0", "") and _get(bucket, "versioning", "enabled") is not True:
        cautions.append(
            "Neither soft delete nor versioning is on: a deleted or overwritten object cannot be"
            " brought back."
        )
    return Door(surface, access, Reach.ANYWHERE, detail, cautions=tuple(cautions))


def read_stores(
    client: ServiceAdminClient,
    project: str,
    sizes: dict[str, float] | None = None,
    workers: int = POLICY_WORKERS,
) -> Stores:
    """Every bucket of the project with its door, size (from `sizes`, by
    name) and location: the open ones first, then the largest. A bucket
    whose permissions cannot be read keeps its settings and says why; a list
    that cannot be read is the problem."""
    try:
        buckets = [item for item in client.buckets(project) if isinstance(item.get("name"), str)]
    except ShieldError as error:
        return Stores(problem=str(error))
    known = sizes or {}

    def door(index_bucket: tuple[int, dict]) -> Door:
        index, bucket = index_bucket
        surface = Surface(SurfaceRole.STORAGE, "cloud_storage", bucket["name"])
        if index >= MAX_POLICIES:
            problem = f"Not read: the project has more than {MAX_POLICIES} buckets."
            return bucket_door(surface, bucket, None, problem)
        try:
            return bucket_door(surface, bucket, client.bucket_policy(project, bucket["name"]))
        except ShieldError as error:
            return bucket_door(surface, bucket, None, str(error))

    doors: list[Door] = []
    if buckets:
        with ThreadPoolExecutor(max_workers=min(workers, len(buckets))) as pool:
            doors = list(pool.map(door, enumerate(buckets)))
    stores = [
        Store(door, str(bucket.get("location") or "").lower(), known.get(bucket["name"]))
        for door, bucket in zip(doors, buckets, strict=True)
    ]
    stores.sort(
        key=lambda store: (store.door.access is not Access.OPEN, -(store.size or 0), store.surface.name)
    )
    return Stores(tuple(stores))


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
    unknown, with the reason, instead of failing the others."""
    known: dict[Surface, Door] = {}
    for platform, read in (
        ("cloud_run", _run_doors),
        ("app_engine", _app_engine_doors),
        ("cloud_sql", _sql_doors),
    ):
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
    return [known.get(surface, Door(surface)) for surface in surfaces]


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


def _sql_doors(client: ServiceAdminClient, project: str, surfaces: Sequence[Surface], workers: int):
    instances = {item.get("name"): item for item in client.sql_instances(project)}
    return {
        surface: sql_door(surface, instances[surface.name])
        for surface in surfaces
        if surface.name in instances
    }
