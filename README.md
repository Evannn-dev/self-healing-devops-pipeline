# Self-Healing CI/CD Pipeline

A complete, runnable DevOps project: a FastAPI service shipped through GitHub
Actions, deployed with Docker Compose, and healed automatically at runtime when
health checks fail.

[![ci](https://github.com/Evannn-dev/self-healing-devops-pipeline/actions/workflows/ci.yml/badge.svg)](https://github.com/Evannn-dev/self-healing-devops-pipeline/actions/workflows/ci.yml)

---

## What "self-healing" means here

Four independent layers, so a failure in one does not disable the rest:

| Layer | Mechanism | Handles |
| --- | --- | --- |
| 1. Process | Docker `restart: unless-stopped` | Crashed / OOM-killed process |
| 2. Runtime health | `healer` watches the container healthcheck and restarts it with cooldown + backoff | Hung process, failed readiness |
| 3. Deploy safety | `scripts/deploy.sh` health gate + automatic rollback to the previous image | Bad release that passes CI but breaks at runtime |
| 4. Detection | Prometheus rules → Alertmanager → healer webhook + Grafana dashboard | Alerts, audit trail, SLO signals |

The healer escalates: **restart → restart → restart → rollback**. All actions are
counted in a rolling window (`MAX_ACTIONS` per `WINDOW_SECONDS`) so it can never
loop forever.

## Architecture

```mermaid
flowchart LR
    dev[git push] --> ci[GitHub Actions]
    ci --> q[Lint + unit tests + compose config]
    q --> e2e[Full-stack self-healing e2e]
    q --> img[Build image → Trivy scan → GHCR]
    img --> gate{Health gate}
    gate -- pass --> runtime
    gate -- fail --> rollback[Auto-rollback to previous image]

    subgraph runtime["Docker Compose stack"]
        app[FastAPI app<br/>/healthz /readyz /metrics]
        prom[Prometheus] --> am[Alertmanager]
        am -->|webhook| healer[Healer]
        healer -->|docker restart| app
        healer -->|docker compose rollback| app
        graf[Grafana]
        ui[Control Room :8080]
        prom --> graf
        prom --> ui
        am --> ui
        healer --> ui
        ui -->|chaos proxy| app
    end
```

Services started by `docker compose up`:

| Service | Port (localhost) | Purpose |
| --- | --- | --- |
| `app` | 8000 | Demo FastAPI service with `/docs` |
| `dashboard` | 8080 | Custom live Control Room (status, charts, alerts, chaos) |
| `prometheus` | 9090 | Metrics, alert rules |
| `alertmanager` | 9093 | Routes firing alerts to the healer |
| `grafana` | 3000 | Dashboard, provisioned automatically |
| `healer` | 9101 | Remediation engine (`/status`, `/metrics`) |

## Quickstart

Requirements: Docker with Compose v2, `make`, `curl`.

```bash
cp .env.example .env
make up            # builds images, starts the stack, runs the health gate
```

Then:

- Dashboard: <http://127.0.0.1:8080>
- App + Swagger UI: <http://127.0.0.1:8000/docs>
- Grafana: <http://127.0.0.1:3000> (`admin` / value of `GRAFANA_ADMIN_PASSWORD`)
- Prometheus: <http://127.0.0.1:9090>
- Healer state: <http://127.0.0.1:9101/status>

Check the stack:

```bash
make ps
curl -s localhost:8000/readyz
```

## Monitoring dashboard

The **Control Room** at <http://127.0.0.1:8080> is a dependency-free dashboard
served by nginx:

- live application, healer, Prometheus and Alertmanager status badges
- request rate, 5xx error ratio and p95 latency charts over the last 30 minutes
- firing alerts pulled from Alertmanager
- healing timeline (restarts, rollbacks, skips) with deploy state and healer tuning
- one-click chaos: restore healthy, fail readiness, or crash the process

nginx proxies Prometheus, Alertmanager and the healer under `/api/*`, so the
browser never deals with CORS. The chaos token is injected server-side and never
sent to the client. The dashboard binds to `127.0.0.1` like every other port
unless you set `BIND_ADDR`; see the security notes before exposing it.

![Self-Healing Control Room dashboard](docs/dashboard.jpeg)

```bash
make dashboard   # open http://127.0.0.1:8080
```

## Watch it heal itself

**Readiness failure.** Makes the healthcheck fail; the healer restarts the app.

```bash
make chaos MODE=unready        # or: ./scripts/chaos.sh unready
docker compose -p selfheal-demo logs -f healer
```

Expected: healthcheck turns `unhealthy`, healer logs a restart, app returns to
`healthy`, and Grafana shows the heal action. Recovery takes ~60–90s (grace +
cooldown).

**Process crash.** The restart policy and the healer both react.

```bash
make chaos MODE=crash
```

**Full automated proof** (boots, breaks, heals, then tears down):

```bash
make e2e
```

This is the same script CI runs in the `Full-stack self-healing e2e` job.

## Deployment and rollback

`scripts/deploy.sh` records the current and previous image in
`deploy/state/deploy.json`, deploys, then runs `scripts/smoke-test.sh`. If the
smoke test fails, it rolls back automatically and exits non-zero, failing the
pipeline.

```bash
# local build + deploy
make up

# deploy a published image
make deploy IMAGE=ghcr.io/evannn-dev/self-healing-devops-pipeline:sha-<commit>

# manual rollback
make rollback

# health gate only
make smoke
```

The healer performs the same rollback automatically when a service fails to
recover after repeated restarts.

## CI/CD pipeline

`.github/workflows/ci.yml` runs on pushes to `main`, tags, and pull requests:

1. **Quality** — Ruff, pytest, `docker compose config -q`.
2. **Integration** — boots the entire stack, injects `unready` and `crash`
   faults, asserts recovery, uploads logs on failure.
3. **Build & push** — multi-stage Buildx image, tags `sha-<full>`, `latest`
   (default branch) and semver tags, pushed to GHCR, scanned with Trivy.
4. **Deploy** — runs `scripts/deploy.sh` on a self-hosted runner, gated by the
   repository variable `ENABLE_SELF_HOSTED_DEPLOY`.

### Enabling automatic deploys from Actions

The deploy job targets this machine through a self-hosted runner:

1. Create a repository variable: `Settings → Actions → Variables →
   ENABLE_SELF_HOSTED_DEPLOY = true`.
2. Register a runner with the label `selfheal`:
   `Settings → Actions → Runners → New self-hosted runner`.
   Start it with `./run.sh` (add `--labels selfheal` when configuring).
3. Make sure the runner user can access the Docker socket and this checkout.

Until then the deploy job is skipped — CI still builds, scans and pushes images,
and `make deploy` works locally.

The GHCR package is private by default even for a public repository. A runner
or host pulling it must `docker login ghcr.io` (the deploy job does this with
`GITHUB_TOKEN`). To make the package public:
`Profile → Packages → self-healing-devops-pipeline → Package settings → Change
visibility`.

## Configuration

Copy `.env.example` to `.env`. Everything has a safe default.

| Variable | Default | Purpose |
| --- | --- | --- |
| `APP_IMAGE` | GHCR `latest` | Image to deploy |
| `CHAOS_TOKEN` | `let-me-heal` | Required by `POST /api/chaos` |
| `GRAFANA_ADMIN_PASSWORD` | `change-me` | Grafana admin password |
| `NOTIFY_WEBHOOK` | empty | Slack-compatible heal/rollback notifications |
| `HEALER_POLL_SECONDS` | `10` | Inspection interval |
| `HEALER_GRACE_SECONDS` | `30` | How long unhealthy before acting |
| `HEALER_COOLDOWN_SECONDS` | `60` | Minimum gap between actions |
| `HEALER_MAX_ACTIONS` | `3` | Actions before escalating to rollback |
| `HEALER_WINDOW_SECONDS` | `900` | Rolling window for `MAX_ACTIONS` |
| `BIND_ADDR` | `127.0.0.1` | Published port address (`0.0.0.0` on servers) |
| `DOCKER_SOCKET` | `/var/run/docker.sock` | Docker socket path (macOS: `$HOME/.docker/run/docker.sock`) |

## App API

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/healthz` | Liveness, always 200 while the process runs |
| GET | `/readyz` | Readiness, 503 during chaos `unready` |
| GET | `/metrics` | Prometheus metrics |
| GET | `/api/version` | Version + start time |
| GET | `/api/items` | List items |
| POST | `/api/items` | Create `{"name": "...", "description": "..."}` |
| POST | `/api/chaos` | `{"mode": "healthy\|unready\|crash"}`, needs `X-Chaos-Token` |

## Repository layout

```
.
├── app/                      FastAPI service, Dockerfile, tests
├── dashboard/                Custom Control Room UI (nginx + static assets)
├── docs/                     Dashboard screenshot
├── healer/                   Self-healing watcher (stdlib Python + docker CLI)
├── monitoring/
│   ├── prometheus/           scrape config + alert rules
│   ├── alertmanager/         webhook route to the healer
│   └── grafana/              provisioned datasource + dashboard
├── scripts/
│   ├── deploy.sh             health-gated deploy + auto-rollback
│   ├── rollback.sh           manual/CI rollback
│   ├── smoke-test.sh         health gate
│   ├── chaos.sh              fault injection helper
│   └── e2e-selfheal.sh       full self-healing test
├── deploy/state/             current/previous image (runtime, gitignored)
├── .github/workflows/ci.yml  CI/CD pipeline
├── docker-compose.yml        full stack
└── Makefile                  developer shortcuts
```

## Security notes

- The healer mounts the Docker socket because it must restart containers and
  recreate the app on rollback. This is effectively root on the host. For
  production, put a socket proxy (e.g. `tecnativa/docker-socket-proxy`) in front
  of it and allow only `CONTAINERS`, `START`, `STOP`, `RESTART`, `POST`, or run
  the healer on a dedicated host.
- The app runs as a non-root user in the container.
- The dashboard's `/api/chaos` proxy is unauthenticated by design for the demo
  and can crash the app. Keep it bound to `127.0.0.1`, or put auth/TLS in front
  before exposing port 8080.
- Published ports bind to `127.0.0.1` by default. Set `BIND_ADDR=0.0.0.0` behind
  a reverse proxy with TLS and firewall rules.
- `NOTIFY_WEBHOOK` and `CHAOS_TOKEN` belong in `.env`, never in git (ignored).
- Trivy currently reports without failing the build. Set `exit-code: "1"` in
  `.github/workflows/ci.yml` to make CRITICAL/HIGH fixed vulnerabilities a hard
  gate.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| `make up` fails health gate | `docker compose -p selfheal-demo logs app` |
| Healer does not restart | `curl localhost:9101/status`; is the container name `selfheal-demo-app-1`? |
| Grafana has no data | Prometheus targets page: <http://127.0.0.1:9090/targets> |
| Rollback fails | `deploy/state/deploy.json` needs a non-empty `previous` (deploy twice) |
| Ports already in use | Change published ports in `docker-compose.yml` or `BIND_ADDR` |
| Healer cannot reach Docker | Set `DOCKER_SOCKET` (macOS: `$HOME/.docker/run/docker.sock`) |
| Dashboard shows degraded | `docker compose -p selfheal-demo ps`; the proxy needs app, Prometheus, Alertmanager and healer running |
| e2e logs | `deploy/state/e2e-logs.txt` |

## Teardown

```bash
make down       # keep volumes (Grafana dashboards, Prometheus data)
make down-v     # remove volumes too
```

## License

MIT — see [LICENSE](LICENSE).
