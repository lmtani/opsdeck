"""FastAPI app: HTTP routes plus static file serving for the frontend."""

import logging
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, Request, UploadFile
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from opsdeck.application.alerts import AlertService
from opsdeck.application.backup import BackupService
from opsdeck.application.deploys import DeployService
from opsdeck.application.github import GithubActivityService, GithubFeedService
from opsdeck.application.links import ImageService, LinkService
from opsdeck.application.logs import (
    LogFilterService,
    LogQueryService,
    LogResult,
    LogWatchService,
    WatchStatus,
)
from opsdeck.application.settings import SettingsService
from opsdeck.application.sharing import ImportChoice, SharingService
from opsdeck.application.shield import ShieldService
from opsdeck.application.sources import SourceService
from opsdeck.application.updates import UpdateService
from opsdeck.domain.alerts import AlertWindow
from opsdeck.domain.errors import ExternalServiceError, NotFoundError, ValidationError
from opsdeck.domain.github import EventSubject, FeedSpec
from opsdeck.domain.logs import LogQuery
from opsdeck.domain.shield import ShieldWindow, Surface, SurfaceRole
from opsdeck.presentation import schemas


class Services:
    """Dependency container assembled by opsdeck.bootstrap."""

    def __init__(
        self,
        links: LinkService,
        sources: SourceService,
        filters: LogFilterService,
        logs: LogQueryService,
        watch: LogWatchService,
        settings: SettingsService,
        images: ImageService,
        github_feeds: GithubFeedService,
        github: GithubActivityService,
        sharing: SharingService,
        backup: BackupService,
        updates: UpdateService,
        deploys: DeployService,
        shield: ShieldService,
        alerts: AlertService,
    ):
        self.links = links
        self.sources = sources
        self.filters = filters
        self.logs = logs
        self.deploys = deploys
        self.shield = shield
        self.alerts = alerts
        self.watch = watch
        self.settings = settings
        self.images = images
        self.github_feeds = github_feeds
        self.github = github
        self.sharing = sharing
        self.backup = backup
        self.updates = updates


def create_app(services: Services, web_dir: Path, images_dir: Path) -> FastAPI:
    app = FastAPI(title="OpsDeck", docs_url="/api/docs")

    @app.middleware("http")
    async def no_heuristic_caching(request: Request, call_next):
        # Without Cache-Control, browsers cache static files heuristically and
        # may keep stale JS/CSS after a deploy. no-cache forces revalidation
        # (ETag 304s are instant on localhost).
        response = await call_next(request)
        response.headers.setdefault("Cache-Control", "no-cache")
        return response

    @app.exception_handler(NotFoundError)
    async def not_found(request: Request, error: NotFoundError):
        return JSONResponse(status_code=404, content={"detail": str(error)})

    @app.exception_handler(ValidationError)
    async def invalid(request: Request, error: ValidationError):
        return JSONResponse(status_code=422, content={"detail": str(error)})

    @app.exception_handler(Exception)
    async def unexpected(request: Request, error: Exception):
        # last resort: a readable reason instead of a bare "Internal Server Error"
        logging.getLogger("opsdeck").exception("unhandled error on %s", request.url.path)
        detail = str(error).strip().splitlines()[0] if str(error).strip() else ""
        message = f"Unexpected server error ({type(error).__name__})"
        return JSONResponse(
            status_code=500, content={"detail": f"{message}: {detail}" if detail else message}
        )

    @app.exception_handler(ExternalServiceError)
    async def backend_failed(request: Request, error: ExternalServiceError):
        return JSONResponse(status_code=502, content={"detail": str(error)})

    @app.get("/api/health", response_model=schemas.HealthOut)
    def health():
        return schemas.HealthOut(
            logs=services.logs.providers_available(),
            github=services.github.provider_available(),
        )

    @app.get("/api/version", response_model=schemas.VersionOut)
    def version():
        """The running version and, when a newer release is out, that release."""
        status = services.updates.status()
        return schemas.VersionOut(
            current=status.current,
            latest=status.latest.version if status.latest else None,
            newer=status.newer,
            url=status.latest.url if status.latest else None,
            published_at=status.latest.published_at if status.latest else None,
            service=status.service,
        )

    # ----- Links -------------------------------------------------------

    @app.get("/api/links", response_model=list[schemas.LinkOut])
    def list_links():
        return [schemas.LinkOut.model_validate(link) for link in services.links.list_links()]

    @app.post("/api/links", response_model=schemas.LinkOut, status_code=201)
    def create_link(body: schemas.LinkIn):
        return schemas.LinkOut.model_validate(services.links.create_link(**body.model_dump()))

    # declared before the parameterized route so "order" is not read as an id
    @app.put("/api/links/order", status_code=204)
    def reorder_links(body: schemas.ReorderIn):
        services.links.reorder_links(body.ids)

    @app.put("/api/links/{link_id}", response_model=schemas.LinkOut)
    def update_link(link_id: str, body: schemas.LinkIn):
        link = services.links.update_link(link_id, **body.model_dump())
        return schemas.LinkOut.model_validate(link)

    @app.delete("/api/links/{link_id}", status_code=204)
    def delete_link(link_id: str):
        services.links.delete_link(link_id)

    # ----- Sources -------------------------------------------------------

    @app.get("/api/sources", response_model=list[schemas.SourceOut])
    def list_sources():
        return [schemas.SourceOut.model_validate(item) for item in services.sources.list_sources()]

    @app.post("/api/sources/check", response_model=schemas.SourceCheckOut)
    def check_source(body: schemas.SourceCheckIn):
        """Whether each feature could read such a source, without saving it."""
        report = services.sources.check_source(body.kind, body.config, body.off)
        return schemas.SourceCheckOut.model_validate(report)

    @app.post("/api/sources", response_model=schemas.SourceOut, status_code=201)
    def create_source(body: schemas.SourceIn):
        created = services.sources.create_source(body.name, body.kind, body.config, body.off)
        return schemas.SourceOut.model_validate(created)

    @app.put("/api/sources/{source_id}", response_model=schemas.SourceOut)
    def update_source(source_id: str, body: schemas.SourceUpdate):
        updated = services.sources.update_source(source_id, body.name, body.config, body.off)
        return schemas.SourceOut.model_validate(updated)

    @app.delete("/api/sources/{source_id}", status_code=204)
    def delete_source(source_id: str):
        services.sources.delete_source(source_id)

    # ----- Saved log filters -------------------------------------------

    @app.get("/api/filters", response_model=list[schemas.LogFilterOut])
    def list_filters():
        return [schemas.LogFilterOut.model_validate(item) for item in services.filters.list_filters()]

    @app.post("/api/filters", response_model=schemas.LogFilterOut, status_code=201)
    def create_filter(body: schemas.LogFilterIn):
        created = services.filters.create_filter(**body.model_dump())
        return schemas.LogFilterOut.model_validate(created)

    @app.put("/api/filters/order", status_code=204)
    def reorder_filters(body: schemas.ReorderIn):
        services.filters.reorder_filters(body.ids)

    def _watch_out(status: WatchStatus) -> schemas.LogWatchOut:
        count = status.count
        return schemas.LogWatchOut(
            filter_id=status.filter_id,
            since=status.since,
            until=status.until,
            error=count.error,
            warning=count.warning,
            info=count.info,
            other=count.other,
            total=count.total,
            capped=count.capped,
            problem=status.problem,
        )

    @app.get("/api/filters/unseen", response_model=list[schemas.LogWatchOut])
    def unseen_log_entries():
        return [_watch_out(status) for status in services.watch.unseen()]

    @app.put("/api/filters/{filter_id}/watch", response_model=schemas.LogFilterOut)
    def watch_filter(filter_id: str, body: schemas.WatchIn):
        return schemas.LogFilterOut.model_validate(services.watch.set_watch(filter_id, body.watch))

    @app.post("/api/filters/{filter_id}/seen", response_model=schemas.LogFilterOut)
    def mark_filter_seen(filter_id: str, body: schemas.SeenIn | None = None):
        seen_at = body.seen_at if body else None
        return schemas.LogFilterOut.model_validate(services.watch.mark_seen(filter_id, seen_at))

    @app.put("/api/filters/{filter_id}", response_model=schemas.LogFilterOut)
    def update_filter(filter_id: str, body: schemas.LogFilterIn):
        updated = services.filters.update_filter(filter_id, **body.model_dump())
        return schemas.LogFilterOut.model_validate(updated)

    @app.delete("/api/filters/{filter_id}", status_code=204)
    def delete_filter(filter_id: str):
        services.filters.delete_filter(filter_id)

    # ----- Log queries --------------------------------------------------

    def _log_result(result: LogResult) -> schemas.LogQueryOut:
        return schemas.LogQueryOut(
            source_id=result.source.id,
            expression=result.expression,
            command=result.command,
            console_url=result.console_url,
            entries=[schemas.LogEntryOut.model_validate(entry) for entry in result.entries],
            deploy_targets=[schemas.DeployTargetModel.model_validate(item) for item in result.deploy_targets],
        )

    @app.post("/api/filters/{filter_id}/query", response_model=schemas.LogQueryOut)
    def run_saved_filter(filter_id: str, body: schemas.SavedQueryIn | None = None):
        if body is None:
            return _log_result(services.logs.run_saved_filter(filter_id))
        refinements = [item.to_refinement() for item in body.refinements]
        result = services.logs.run_saved_filter(filter_id, refinements, body.time_range(), body.bands)
        return _log_result(result)

    @app.post("/api/logs/query", response_model=schemas.LogQueryOut)
    def query_logs(body: schemas.LogQueryIn):
        query = LogQuery(
            expression=body.expression,
            freshness=body.freshness,
            limit=body.limit,
            refinements=tuple(item.to_refinement() for item in body.refinements),
            time_range=body.time_range(),
            bands=tuple(body.bands),
        )
        return _log_result(services.logs.run_query(body.source_id, query))

    @app.post("/api/deploys", response_model=list[schemas.DeployOut])
    def list_deploys(body: schemas.DeploysIn):
        targets = [item.to_target() for item in body.targets]
        deploys = services.deploys.deploys(body.source_id, targets, body.start, body.end)
        return [schemas.DeployOut.model_validate(item) for item in deploys]

    # ----- Shield -------------------------------------------------------

    @app.get("/api/shield/standing", response_model=list[schemas.StandingOut])
    def shield_standing():
        """Every source's signals over the last hour, for the badge."""
        return [schemas.StandingOut.model_validate(item) for item in services.shield.standing()]

    @app.get("/api/shield/sources/{source_id}", response_model=schemas.ShieldOverviewOut)
    def shield_overview(source_id: str, window: ShieldWindow = ShieldWindow.H6):
        return schemas.ShieldOverviewOut.from_entity(services.shield.overview(source_id, window))

    @app.get("/api/shield/sources/{source_id}/changes", response_model=schemas.ChangeLogOut)
    def shield_changes(source_id: str):
        return schemas.ChangeLogOut.model_validate(services.shield.changes(source_id))

    @app.get("/api/shield/sources/{source_id}/refused", response_model=schemas.RefusedDigestOut)
    def shield_refused(source_id: str, window: ShieldWindow = ShieldWindow.H6):
        return schemas.RefusedDigestOut.model_validate(services.shield.refused(source_id, window))

    @app.get("/api/shield/sources/{source_id}/doors", response_model=schemas.EntrancesOut)
    def shield_doors(source_id: str, window: ShieldWindow = ShieldWindow.H6):
        """How requests get into what the window's overview shows: each
        service's door and the routes through the gateways."""
        return schemas.EntrancesOut.model_validate(services.shield.doors(source_id, window))

    @app.post("/api/shield/sources/{source_id}/exposure/accept", response_model=schemas.ExposureOut)
    def shield_accept(source_id: str, body: schemas.AcceptIn):
        """Takes what the named doors and routes let in now as accepted;
        answers the changes still waiting."""
        changes = services.shield.accept(source_id, body.keys)
        return schemas.ExposureOut(
            changes=[schemas.ExposureChangeOut.model_validate(item) for item in changes]
        )

    @app.get("/api/shield/sources/{source_id}/stores", response_model=schemas.StoresOut)
    def shield_stores(source_id: str):
        """Every bucket of the source's project with its door, whatever the
        window: read whole, kept 10 minutes."""
        return schemas.StoresOut.model_validate(services.shield.stores(source_id))

    @app.get("/api/shield/sources/{source_id}/readers", response_model=schemas.ReadersDigestOut)
    def shield_readers(source_id: str, window: ShieldWindow = ShieldWindow.H6):
        """Who read the files of the source's buckets over the window, and the
        changes still waiting, its new readers among them."""
        found = services.shield.readers(source_id, window)
        answer = schemas.ReadersDigestOut.model_validate(found.digest)
        answer.changes = [schemas.ExposureChangeOut.model_validate(item) for item in found.changes]
        return answer

    @app.get("/api/shield/sources/{source_id}/direct", response_model=schemas.DirectDigestOut)
    def shield_direct(source_id: str, window: ShieldWindow = ShieldWindow.H6):
        """What reached the source's services by their own address, past the gateways."""
        return schemas.DirectDigestOut.model_validate(services.shield.direct(source_id, window))

    @app.get("/api/shield/sources/{source_id}/behind", response_model=schemas.SurfaceReportOut)
    def shield_behind(
        source_id: str,
        role: SurfaceRole,
        platform: str,
        name: str,
        scope: str = "",
        measure: str = "",
        window: ShieldWindow = ShieldWindow.H6,
        since: datetime | None = None,
        until: datetime | None = None,
    ):
        """What one surface was asked for and by whom: its requests that ended
        as `measure` (ok, client_error, server_error, blocked; empty = all),
        over the window or only its stretch from `since` to `until`."""
        surface = Surface(role, platform, name, scope)
        report = services.shield.behind(source_id, surface, measure, window, since, until)
        return schemas.SurfaceReportOut.model_validate(report)

    @app.get("/api/shield/addresses/{address}", response_model=schemas.AddressReportOut)
    def shield_address(address: str, window: ShieldWindow = ShieldWindow.H6):
        """What one IP address did over the window in every source."""
        return schemas.AddressReportOut.from_entity(services.shield.address(address, window))

    # ----- Alerts -------------------------------------------------------

    @app.get("/api/alerts/standing", response_model=list[schemas.AlertsStandingOut])
    def alerts_standing():
        """What is open in every source right now, for the badge."""
        return [schemas.AlertsStandingOut.model_validate(item) for item in services.alerts.standing()]

    @app.get("/api/alerts/sources/{source_id}", response_model=schemas.AlertsOverviewOut)
    def alerts_overview(source_id: str, window: AlertWindow = AlertWindow.D7):
        """What is open in a source and what each policy did over the window."""
        return schemas.AlertsOverviewOut.from_entity(services.alerts.overview(source_id, window))

    @app.get(
        "/api/alerts/sources/{source_id}/incidents/{incident_id}", response_model=schemas.IncidentReportOut
    )
    def alerts_incident(source_id: str, incident_id: str, window: AlertWindow = AlertWindow.D7):
        """One incident with its policy and the policy's guide, filled for it."""
        report = services.alerts.incident(source_id, incident_id, window)
        return schemas.IncidentReportOut.from_entity(report)

    @app.get(
        "/api/alerts/sources/{source_id}/incidents/{incident_id}/logs",
        response_model=schemas.IncidentLogsOut,
    )
    def alerts_incident_logs(source_id: str, incident_id: str, window: AlertWindow = AlertWindow.D7):
        """What the logs say around one incident: the newest entries its
        policy matched, its metric counted or the thing it fired on logged."""
        return schemas.IncidentLogsOut.from_entity(services.alerts.logs(source_id, incident_id, window))

    # ----- GitHub feeds -------------------------------------------------

    def _spec(body: schemas.GithubQueryIn) -> FeedSpec:
        return FeedSpec(
            org=body.org,
            repos=tuple(body.repos),
            event_kinds=tuple(body.event_kinds),
            hide_own=body.hide_own,
            hide_bots=body.hide_bots,
        )

    @app.get("/api/github/feeds", response_model=list[schemas.GithubFeedOut])
    def list_github_feeds():
        return [schemas.GithubFeedOut.model_validate(feed) for feed in services.github_feeds.list_feeds()]

    @app.post("/api/github/feeds", response_model=schemas.GithubFeedOut, status_code=201)
    def create_github_feed(body: schemas.GithubFeedIn):
        created = services.github_feeds.create_feed(**body.model_dump())
        return schemas.GithubFeedOut.model_validate(created)

    # fixed paths declared before /{feed_id} so they are not read as ids
    @app.put("/api/github/feeds/order", status_code=204)
    def reorder_github_feeds(body: schemas.ReorderIn):
        services.github_feeds.reorder_feeds(body.ids)

    @app.get("/api/github/feeds/unseen", response_model=dict[str, int])
    def github_unseen_counts():
        return services.github.unseen_counts()

    @app.get("/api/github/token", response_model=schemas.GithubTokenOut)
    def github_token_status():
        """Checks the token against GitHub and says what is missing, if anything."""
        return schemas.GithubTokenOut.model_validate(services.github.token_status())

    @app.post("/api/github/feeds/preview", response_model=schemas.FeedSpecOut)
    def preview_github_feed(body: schemas.GithubQueryIn):
        """How the server reads a feed: canonical repo names and kinds, or 422."""
        return schemas.FeedSpecOut.model_validate(_spec(body))

    @app.put("/api/github/feeds/{feed_id}", response_model=schemas.GithubFeedOut)
    def update_github_feed(feed_id: str, body: schemas.GithubFeedIn):
        updated = services.github_feeds.update_feed(feed_id, **body.model_dump())
        return schemas.GithubFeedOut.model_validate(updated)

    @app.delete("/api/github/feeds/{feed_id}", status_code=204)
    def delete_github_feed(feed_id: str):
        services.github_feeds.delete_feed(feed_id)

    @app.post("/api/github/feeds/{feed_id}/seen", response_model=schemas.GithubFeedOut)
    def mark_github_feed_seen(feed_id: str, body: schemas.GithubSeenIn):
        feed = services.github_feeds.mark_seen(feed_id, body.seen_at)
        return schemas.GithubFeedOut.model_validate(feed)

    @app.post("/api/github/feeds/{feed_id}/query", response_model=schemas.GithubActivityOut)
    def run_saved_feed(feed_id: str):
        return schemas.GithubActivityOut.from_entity(services.github.run_feed(feed_id))

    @app.post("/api/github/feeds/{feed_id}/contributions", response_model=schemas.GithubContributionsOut)
    def github_feed_contributions(feed_id: str, body: schemas.GithubContributionsIn):
        result = services.github.feed_contributions(feed_id, body.days, body.tz)
        return schemas.GithubContributionsOut.from_entity(result)

    @app.post("/api/github/feeds/{feed_id}/contributions/day", response_model=list[schemas.ContributionOut])
    def github_feed_contribution_day(feed_id: str, body: schemas.ContributionDayIn):
        items = services.github.contribution_day(feed_id, body.days, body.tz, body.login, body.day)
        return [schemas.ContributionOut.model_validate(item) for item in items]

    @app.post("/api/github/feeds/{feed_id}/wip", response_model=schemas.GithubWipOut)
    def github_feed_wip(feed_id: str, body: schemas.GithubWipIn):
        """The feed's open pull requests and the recent branches that have none."""
        return schemas.GithubWipOut.from_entity(services.github.feed_wip(feed_id, body.days))

    @app.post("/api/github/events/query", response_model=schemas.GithubActivityOut)
    def query_github_events(body: schemas.GithubQueryIn):
        return schemas.GithubActivityOut.from_entity(services.github.run_query(_spec(body)))

    @app.post("/api/github/events/context", response_model=schemas.EventContextOut)
    def github_event_context(body: schemas.EventSubjectModel):
        subject = EventSubject(**body.model_dump())  # ValidationError -> 422
        return schemas.EventContextOut.model_validate(services.github.event_context(subject))

    @app.get("/api/github/orgs/{org}/repos", response_model=list[schemas.GithubRepoOut])
    def list_github_org_repos(org: str):
        repos = services.github.list_org_repos(org)
        return [schemas.GithubRepoOut.model_validate(repo) for repo in repos]

    # ----- Settings & images -------------------------------------------

    @app.get("/api/settings", response_model=schemas.SettingsModel)
    def get_settings():
        return schemas.SettingsModel.model_validate(services.settings.get_settings())

    @app.put("/api/settings", response_model=schemas.SettingsModel)
    def update_settings(body: schemas.SettingsUpdate):
        settings = services.settings.update_settings(**body.model_dump())
        return schemas.SettingsModel.model_validate(settings)

    @app.post("/api/images", response_model=schemas.ImageOut, status_code=201)
    async def upload_image(file: UploadFile):
        content = await file.read()
        url = services.images.save_image(content, file.filename or "")
        return schemas.ImageOut(url=url)

    # ----- Sharing (export / import of cards, filters and feeds) ----------

    # ----- Backup (everything, to restore on this or another OpsDeck) ------

    @app.get("/api/backup")
    def download_backup():
        backup = services.backup.create()
        day = backup["created_at"][:10]
        return JSONResponse(
            backup, headers={"Content-Disposition": f'attachment; filename="opsdeck-backup-{day}.json"'}
        )

    @app.post("/api/backup/check", response_model=schemas.BackupSummaryOut)
    def check_backup(body: dict[str, Any] = Body(...)):  # noqa: B008 - FastAPI's way to take a raw JSON body
        return schemas.BackupSummaryOut.model_validate(services.backup.check(body))

    @app.post("/api/backup/restore", response_model=schemas.BackupSummaryOut)
    def restore_backup(body: dict[str, Any] = Body(...)):  # noqa: B008 - FastAPI's way to take a raw JSON body
        return schemas.BackupSummaryOut.model_validate(services.backup.restore(body))

    @app.post("/api/share/export", response_model=schemas.BundleModel)
    def export_bundle(body: schemas.ShareExportIn):
        bundle = services.sharing.export(body.links, body.filters, body.feeds)
        return schemas.BundleModel.from_bundle(bundle)

    @app.post("/api/share/check", response_model=list[schemas.ImportCheckOut])
    def check_bundle(body: schemas.BundleModel):
        checks = services.sharing.check(body.to_bundle())
        return [schemas.ImportCheckOut.model_validate(check) for check in checks]

    @app.post("/api/share/import", response_model=schemas.ImportResultOut)
    def import_bundle(body: schemas.ShareImportIn):
        choices = [ImportChoice(c.type, c.index, c.action) for c in body.choices]
        result = services.sharing.import_bundle(body.bundle.to_bundle(), choices)
        return schemas.ImportResultOut(
            created=[schemas.ImportedItemOut(type=t, id=i) for t, i in result.created],
            replaced=[schemas.ImportedItemOut(type=t, id=i) for t, i in result.replaced],
        )

    # ----- Static frontend (mounted last so /api keeps precedence) ------

    images_dir.mkdir(parents=True, exist_ok=True)
    app.mount("/images", StaticFiles(directory=images_dir), name="images")
    app.mount("/", StaticFiles(directory=web_dir, html=True), name="web")

    return app
