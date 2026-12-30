# OpsDeck

A personal devops dashboard that runs on your machine:

- **GitHub**: activity feeds for an organization or some of its repositories, with contributors, network and work-in-progress views.
- **Logs**: saved Google Cloud Logging queries, with click-to-refine, trace drill-down and filters watched in the background.
- **Shield**: what each Google Cloud project exposes to the internet (Cloud Armor, load balancers, Cloud Run, App Engine, Cloud SQL), its traffic against what is usual and, for what stands out, since when, what was asked for, by whom (telling a scanner from the people using a service, and a request the sign-in page answered from one the service did) and what changed just before, the changes to access and defenses, who is being refused, how each service lets requests in (open, IAM, sign-in), which networks reach each database, which Cloud Storage buckets anyone may read and who reads their files, which Cloud Armor policy and sign-in stand on each way in through the load balancers (also drawn as a map of the ways in), which rules of each policy are enforced and which only log (preview), with what those would have denied, what reaches the services around the protection, everything one address did across the projects, and a warning when a door, a route or a database starts letting more in than what you last accepted, or a policy stops enforcing a rule, or a new account reads the files.
- **Alerts**: the incidents the Cloud Monitoring alert policies of every project opened, in one place: what is open now, what each policy did over the last day, week or month on one clock, and what the policy's author wrote to do about it. The board is yours to arrange: sections group related projects, rows move by drag and drop, a stretch of the timeline zooms in, and an incident opens beside the timeline instead of over it, with the log entries that tell about it: what its policy matched, what its log-based metric counted or what the thing it fired on logged from a warning up, one click away from the same stretch in the Logs tab.
- **Links**: cards for the consoles, dashboards and tools you open every day.

What each tab does is described in [docs/features.md](docs/features.md).

## Install

Works on Linux and macOS (Intel or Apple silicon). Requirements: [uv](https://docs.astral.sh/uv/), which fetches Python 3.12 if needed; no compiler or Xcode is needed.

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh   # or, on macOS: brew install uv
uv tool install git+https://github.com/lmtani/opsdeck@stable
opsdeck             # http://127.0.0.1:8765
```

If the shell does not find `opsdeck`, run `uv tool update-shell` once and open a new terminal.

The Links tab works right away; the other two need [credentials](#credentials). Your data is a SQLite file in the user's data directory (`~/.local/share/opsdeck` on Linux, `~/Library/Application Support/opsdeck` on macOS); `opsdeck info` shows where. The box button in the top bar downloads a backup of everything and restores one, here or on another machine. OpsDeck can also be installed as an app from Chrome or Edge (the install icon in the address bar).

### Update

```bash
uv tool upgrade opsdeck
```

`stable` is the latest [release](https://github.com/lmtani/opsdeck/releases), and OpsDeck shows a newer one in the top bar (`OPSDECK_UPDATE_CHECK=off` turns that off). The database migrates itself on the next start. To stay on one release, install its tag instead (`…/opsdeck@v0.6.0`); to follow every merged change, install without `@stable`.

### Start at login (optional)

`opsdeck` runs in the terminal until you stop it. To keep it running in the background instead, started at login and restarted if it crashes:

```bash
opsdeck service install      # a systemd user service on Linux, a launchd agent on macOS; no sudo
opsdeck service status       # whether it runs, and where its logs are
opsdeck service restart      # after `uv tool upgrade opsdeck`
opsdeck service uninstall    # stop it and remove it; your data stays
```

`install` takes `--host` and `--port` and keeps the OpsDeck variables set in your shell (`GITHUB_TOKEN`, `DASHBOARD_DB_URL`…) for the service, so run it again after changing them.

### Uninstall

`opsdeck service uninstall` (if you installed the service), then `uv tool uninstall opsdeck`, then delete the data directory that `opsdeck info` shows.

## Credentials

**GitHub**: if the `gh` CLI is logged in, nothing else is needed. Otherwise set `GITHUB_TOKEN` to a [classic token](https://github.com/settings/tokens) with the `repo` and `read:org` scopes. A [fine-grained token](https://github.com/settings/personal-access-tokens) also works for one organization: set its resource owner to the organization and grant *Events* (organization), *Metadata*, *Pull requests* and *Contents* (repository) read access; some organizations must approve it or do not allow it. When the token falls short, the GitHub tab says what to change.

**Logs**: the tab uses Google Cloud Application Default Credentials with `roles/logging.viewer` on the projects you query. Create them once:

```bash
gcloud auth application-default login
```

**Shield**: the same credentials, with `roles/monitoring.viewer` on those projects as well (the tab reads Cloud Monitoring metrics; the Cloud Monitoring API must be enabled in the projects and in the quota project of the credentials). To say how each service lets requests in it also reads their configuration, which takes `roles/run.viewer` for Cloud Run, `roles/appengine.appViewer` for App Engine, `roles/cloudsql.viewer` for Cloud SQL `roles/compute.viewer` for the load balancers in front of them (where Cloud Armor policies are attached, whose rules it reads too, and Identity-Aware Proxy is usually switched on) and `roles/iam.securityReviewer` to list the Cloud Storage buckets and read who may read them (it reads permissions, no data). Who reads the files comes from the Cloud Storage Data Access audit log, which a project must turn on (Data Read for Cloud Storage) and which takes `roles/logging.privateLogViewer` to read; without them the rest of the tab works and those services show a `?` or say what could not be read.

**Alerts**: the same credentials and the same `roles/monitoring.viewer`, which lists the alert policies of a project and the incidents they opened. Nothing is written: the policies stay where they are kept. The logs around an incident need `roles/logging.viewer`, as the Logs tab does, in the project the incident's resource lives in.

Add the projects with the **projects** button of the top bar: saving one reads a little from it and says, for Logs, for Shield and for Alerts, what can be read and which of these roles are missing.

## Docker Compose

Runs the released image, `ghcr.io/lmtani/opsdeck` (amd64 and arm64), with its own MySQL.

```bash
cp .env.example .env    # set GITHUB_TOKEN here, e.g. echo "GITHUB_TOKEN=$(gh auth token)" >> .env
cp ~/.config/gcloud/application_default_credentials.json secrets/gcp-adc.json
chmod 644 secrets/gcp-adc.json
docker compose pull && docker compose up -d    # http://127.0.0.1:8765
```

Run the same pull and up to update. `OPSDECK_VERSION=0.6.0` in `.env` pins a release, and `docker compose up -d --build` builds the image from the checkout instead.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `OPSDECK_DATA_DIR` | the user's data directory | Where the SQLite file and the uploaded card images live |
| `DASHBOARD_DB_URL` | SQLite in the data directory | Database URL, e.g. `mysql+pymysql://user:password@host:3306/opsdeck` (the database is created if missing) |
| `DASHBOARD_DB_HOST`, `_PORT`, `_USER`, `_PASSWORD`, `_NAME` | empty, `3306`, `root`, empty, `opsdeck` | MySQL by parts, as Compose sets it |
| `GITHUB_TOKEN` | the `gh` login | Token for the GitHub tab |
| `GOOGLE_APPLICATION_CREDENTIALS` | the gcloud location | Credentials file for the Logs tab |
| `OPSDECK_UPDATE_CHECK` | `on` | `off` stops looking for newer releases on GitHub |
| `DASHBOARD_HOST`, `DASHBOARD_PORT` | `127.0.0.1`, `8765` | Address the server listens on (or `opsdeck --host … --port …`) |

## Contributing

FastAPI backend in ports-and-adapters layers, vanilla JavaScript frontend with no build step; the architecture notes are in [CLAUDE.md](CLAUDE.md).

```bash
uv run opsdeck                      # run from the clone (same data directory as the installed one)
uv run pre-commit install           # once per clone: ruff, mypy, Biome, gitleaks, pip-audit, zizmor
uv run pytest -q
make package-check                  # the wheel installed outside the clone serves (what CI checks, on Linux)
make package-check-service          # the same plus the background service, for real (needs none installed)
uv run opsdeck revision "add x"     # after editing tables.py: draft the next migration, then review it
```

Commit messages follow [Conventional Commits](https://www.conventionalcommits.org/) (`feat(logs): …`, `fix(web): …`): the release notes are written from them by [git-cliff](https://git-cliff.org/) (`cliff.toml`; `uv run git-cliff --unreleased` previews the next ones).

macOS is not checked on every pull request: the **macOS package** workflow (Actions > macOS package > Run workflow, on the branch you choose) installs the wheel on Apple silicon and runs the launchd agent for real. Run it before a release and after changing `opsdeck/service.py` or the packaging.

To release, open a pull request that raises `version` in `pyproject.toml`, runs `uv lock` and, as its last commit (`chore(release): 0.5.0`), regenerates the changelog with `uv run git-cliff --tag v0.5.0 -o CHANGELOG.md`. Once it is merged, tag main and push the tag (`git tag v0.5.0 && git push origin v0.5.0`). The Release workflow checks that the tag matches the version and is on main, runs the tests, pushes the image to GHCR as `0.5.0`, `0.5` and `latest`, and publishes a GitHub Release with the wheel and the notes of the commits since the previous tag.

A clone that kept its data in `data/` (before OpsDeck was a package) has it copied to the data directory on the first start, as long as that directory does not exist yet.
