# DeploySphere

DeploySphere is a local-first Docker deployment platform for connecting GitHub
repositories to a local development machine. It clones a repository, detects
application and build files, builds a supported Docker image, and manages
containers through the machine's local Docker Engine. It is **not public cloud
hosting**: deployments and their published ports are accessible only on the
local host.

## Workflow

1. Register a public GitHub repository URL and branch.
2. Clone the selected branch into a local workspace.
3. Run deterministic file-based application and build-method detection.
4. Build a Docker image for a supported application with one unambiguous
   Dockerfile.
5. Deploy the image to the local Docker Engine.
6. Review deployment history and stop or restart a deployment.

## Existing features

- Register and list GitHub projects; track clone status and cloned commit.
- Clone public GitHub HTTPS repositories into project-specific local workspaces.
- Detect Python and Node.js application indicators and recognized build files.
- Build and record Docker images, including bounded build-log excerpts.
- Create local deployments, view active deployments and history, and stop or
  restart managed containers.
- Report API/MongoDB health and expose a read-only startup snapshot of
  deployment/container state. This snapshot is historical, not continuous
  monitoring.
- Expose a MongoDB project text-search API and deployment status aggregation.
- Provide read-only query-plan diagnostics for deployment history.

## Features added in Batch 1

- Search registered projects from the project list. Search is ranked by the
  existing MongoDB text index across project name, repository URL, and branch;
  results retain the loaded project state so clone, detection, build, and
  deployment actions continue to use their existing data.
- View build totals, succeeded/failed counts, success percentage, average
  duration, failure counts by structured error code, and recent build or
  deployment failures with project association.
- Filter build and failure analytics to the last 7, 30, or 90 days and,
  optionally, one project. The API accepts `days` from 1 to 365 and a recent
  failure limit from 1 to 50 at `GET /api/analytics/builds`.

MongoDB text search uses the existing weighted `projects` text index and
`$text`/`textScore`; Batch 1 does not create another index. Build summaries use
aggregation to filter by the selected time range, group statuses, calculate
durations, and group known failed builds by error code. Success percentage is
calculated only from succeeded and failed builds. Queued, building,
cancelled, and unknown outcomes are not counted as failures. Missing numeric
durations are ignored, and failed records with no usable error code are shown
as `unspecified`.

The existing deployment status summary remains all-time and grouped by status.
Per-project build analytics can use the existing `(project_id, created_at)`
index. Global analytics are date-bounded, but the current schema has no
`created_at`-leading index for a global time-range scan; no index or schema
change was made for this feature.

## Supported applications and build path

The supported image-build path requires a successfully detected **Python or
Node.js application** and **exactly one unambiguous Dockerfile** in its cloned
workspace. The Dockerfile is used to build the image; DeploySphere does not
perform a separate native build.

Detection can recognize other methods, including native manifests and Docker
Compose files. Recognition is not the same as support: native-only,
Compose-only, mixed, ambiguous, or unsupported application detections cannot
use the current image-build workflow.

## Architecture

- **Frontend:** React and Vite, with the development UI under `frontend/`.
- **API:** Python and FastAPI, served by Uvicorn.
- **Metadata:** MongoDB accessed through PyMongo. Project, workspace,
  detection, image-build, and deployment metadata are stored there.
- **Source checkout:** Git clones repositories to the local filesystem.
- **Build and runtime:** the local Docker CLI and Docker Engine build images and
  run DeploySphere-managed containers.

## Prerequisites

- Python 3.11 or newer.
- MongoDB reachable by the backend.
- Git available on `PATH`.
- Docker Engine/Desktop available through a local Docker context.
- Node.js and npm for the frontend. The repository does not declare a Node.js
  engine range.
- Windows PowerShell for the backend launcher shown below.

The Python requirements are listed in `requirements.txt` and
`requirements-dev.txt`, but are not version-pinned. A fresh Python install
therefore does not reproduce an exact dependency set.

## Fresh installation (Windows PowerShell)

Run backend setup commands from the repository root. Start MongoDB before
initializing its schema.

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -c "from backend.database.initialize import initialize_database; initialize_database()"
.\run_backend.ps1
```

`initialize_database()` creates missing collections with validators and
ensures the declared indexes. The backend does not call it automatically on
startup. It is intended to be safe to rerun against the same compatible schema;
it retains existing documents and can fail if existing data or indexes
conflict with unique constraints. For an existing audited database, review the
separate migration scripts in `scripts/` rather than treating them as fresh
database setup.

In a second PowerShell window, install and start the frontend:

```powershell
Set-Location .\frontend
npm ci
npm run dev
```

Vite serves the development frontend at `http://localhost:5173` by default.
The backend runner binds to `http://127.0.0.1:8001`. The runner expects the
`.venv` interpreter to exist, starts exactly one Uvicorn worker, and does not
enable reload.

## Configuration

The backend loads environment settings through `python-dotenv`. The values
below are source-code defaults; set overrides in the process environment or a
local, untracked root `.env` file. Do not commit credentials.

| Variable | Default | Purpose |
| --- | --- | --- |
| `MONGODB_URI` | `mongodb://127.0.0.1:27017` | MongoDB connection URI |
| `MONGODB_DATABASE` | `deploysphere` | Metadata database name |
| `DEPLOYSPHERE_WORKSPACE_ROOT` | `~/.deploysphere/workspaces` | Root directory for cloned repositories |
| `DEPLOYSPHERE_GIT_TIMEOUT_SECONDS` | `300` | Git command timeout; valid range 1–3600 seconds |
| `VITE_API_BASE_URL` | `http://127.0.0.1:8001` | Frontend API base URL |

Optional application-detection limits in the backend are:

| Variable | Default |
| --- | ---: |
| `DEPLOYSPHERE_DETECTION_MAX_DEPTH` | `12` |
| `DEPLOYSPHERE_DETECTION_MAX_ENTRIES` | `10000` |
| `DEPLOYSPHERE_DETECTION_MAX_FILE_SIZE_BYTES` | `1048576` |
| `DEPLOYSPHERE_DETECTION_MAX_SCAN_SECONDS` | `10` |

Optional Docker image-build limits are:

| Variable | Default |
| --- | ---: |
| `DEPLOYSPHERE_BUILD_MAX_CONTEXT_BYTES` | `1073741824` |
| `DEPLOYSPHERE_BUILD_MAX_FILES` | `20000` |
| `DEPLOYSPHERE_BUILD_MAX_ENTRIES` | `50000` |
| `DEPLOYSPHERE_BUILD_MAX_FILE_SIZE_BYTES` | `104857600` |
| `DEPLOYSPHERE_BUILD_MAX_DEPTH` | `32` |
| `DEPLOYSPHERE_BUILD_TIMEOUT_SECONDS` | `1800` |
| `DEPLOYSPHERE_BUILD_MAX_OUTPUT_BYTES` | `10485760` |
| `DEPLOYSPHERE_BUILD_MAX_OUTPUT_LINES` | `100000` |

Deployments publish application ports on `127.0.0.1` using a dynamically
allocated host port. The backend accepts only local Docker endpoints; remote
SSH/TCP Docker endpoints are not supported.

New deployments perform a bounded HTTP readiness check against the selected
container port through its allocated loopback port. `health_path` is a local
path (default `/`); only a 2xx response marks the deployment `running`. A
readiness failure leaves the deployment in `unknown` with an active reservation
because DeploySphere does not stop the container automatically. An operator can
reconcile that state from the dashboard. Reconciliation verifies the stored
container identity and ownership labels, then releases the reservation only if
Docker confirms the owned container is stopped or the exact stored container
ID is missing. If Docker is unavailable, identity verification fails, or the
container is still running, the reservation remains active. The lifecycle
readiness and reconciliation tests use mocked runtime operations and in-memory
database fakes; they do not verify live Docker or MongoDB behavior.
Project-scoped idempotency keys replay only when the image build, container
port, and validated health path match the original request; a changed parameter
returns HTTP 409 without creating another container.

The backend process lock is per OS user. On Windows it uses
`%LOCALAPPDATA%\DeploySphere\backend.lock` and requires `LOCALAPPDATA` to be an
absolute path. On Linux/Unix it uses
`$XDG_STATE_HOME/deploysphere/backend.lock` when `XDG_STATE_HOME` is set, or
`~/.local/state/deploysphere/backend.lock` otherwise. Keep all backend
instances under the same OS user and using the same lock path. The lock file
may remain after shutdown; OS lock ownership is what matters.

## API documentation and health

With the backend running, open FastAPI's Swagger UI at
[`http://127.0.0.1:8001/docs`](http://127.0.0.1:8001/docs). The health endpoint
is `http://127.0.0.1:8001/api/health`.


## Historical Project Recovery

DeploySphere supports displaying previously recovered project, image-build,
and deployment records from a separate MongoDB database.

### Recovery architecture

- **Active database:** `deploysphere`
- **Recovery database:** `deploysphere_recovery`
- **Recovery API:** `GET /api/recovered/projects`
- **Backend router:** `backend/routers/recovered_history.py`
- **Frontend component:** `frontend/src/RecoveredHistory.jsx`

The recovery router creates a separate MongoDB client and selects the
`deploysphere_recovery` database. It retrieves historical project records
along with their associated repository workspace, application detection,
image-build, and deployment records.

### Read-only behavior

The recovery API exposes a GET endpoint and does not provide POST, PUT,
PATCH, or DELETE operations.

The dashboard displays recovered records separately from active projects.
Historical deployment records are informational and do not represent
currently running containers.

The recovery dashboard requests project pages rather than loading the
unbounded legacy response. It appends additional project pages without
duplicates and loads build/deployment history only when a project is expanded.
Expanded history is cached in the page state. Build and deployment pages keep
independent cursors and can be loaded independently.

### Bounded recovery APIs

The original `GET /api/recovered/projects` endpoint remains unchanged and
returns the complete nested history. It is unbounded; clients with large
recovery datasets should use the paginated endpoints:

- `GET /api/recovered/projects/page` returns a project page (default 20,
  maximum 50) with workspace and detection metadata. Its response includes
  `has_more` and an opaque `next_cursor`, but no total-database count.
- `GET /api/recovered/projects/{project_id}/history` returns independent
  build and deployment pages (default 10 each, maximum 50 each), with
  separate cursors and `has_more` values.

Paginated endpoints order records by `created_at` descending and `_id`
descending. Records without a BSON date in `created_at` are excluded from
these pages because they cannot be positioned reliably in that cursor order.
The legacy endpoint retains its existing behavior, including its handling of
records without a valid date.

Project cursors are scoped to the project-list endpoint. Build and deployment
cursors are separately scoped to their history type and project, and malformed
or mismatched cursors return HTTP 400. The paginated APIs require BSON
ObjectId document identifiers; an unsupported identifier is reported as a
controlled data-integrity error instead of being skipped. Invalid optional
metadata is returned as `null` or a safe fallback. Association lookup uses the
declared unique indexes for one workspace per project and one detection per
project/workspace pair. If restored data nevertheless contains duplicate
associations, the record with the greatest ObjectId is selected consistently.

### Recovery verification

The historical dataset was verified at recovery time to contain:

| Collection | Recovered records |
| --- | ---: |
| Projects | 1 |
| Image builds | 18 |
| Deployments | 3 |

The recovery API returned HTTP 405 for POST, PUT, PATCH, and DELETE
requests during verification.

### Security considerations

The recovery API is read-only at the application level. This does not
provide database-level read-only authorization.

The current local MongoDB configuration binds to `127.0.0.1` and does
not explicitly enable authorization. A dedicated MongoDB read-only
account and database-level permissions remain future hardening work.

The recovery database must not be initialized or modified by the normal
active-database initialization workflow.

The pagination sort includes `_id` as a stable tie-breaker. The current
projects indexes do not include `created_at`, and the project/workspace
history indexes do not include `_id` as a tie-breaker. No index changes were
made for recovery pagination; query plans should be reviewed before using this
read path with a large recovery database.

## Limitations

- Deployments use the local Docker Engine and are not hosted on a public cloud.
- Published container ports bind to loopback; there is no public ingress,
  domain management, or TLS termination.
- There is no autoscaling or CI/CD integration.
- Health reporting covers the API and MongoDB. Deployment startup inspection
  is a historical container-state snapshot and does not guarantee application
  health.
- Docker resource limits are applied to managed containers, but this is not a
  complete Docker sandbox or production-grade isolation. Dockerfile build
  instructions execute inside Docker; use care with untrusted repositories.
- Detection may recognize build methods that the image-build workflow does not
  support.
- DeploySphere v1 supports one backend process. Do not start additional
  workers or enable Uvicorn reload. Backend instances must share the same OS
  user and process-lock path.

## Testing

Before running the full suite, configure `MONGODB_URI` to use a dedicated,
disposable MongoDB instance. The tests use the server selected by `MONGODB_URI`;
they do not automatically use a separate test server. **Never point
`MONGODB_URI` at production or at a MongoDB instance containing important data.**
Keep `MONGODB_DATABASE=deploysphere` for the full suite because
`test_mongodb_connection.py` expects that database name.

Several tests create UUID-named databases, insert, update, and delete records,
initialize collections, validators, and indexes, then drop those databases.
Cleanup is best-effort: some setup failures can happen before cleanup
protection begins, leaving a test database behind. There is no global
integration-test flag to skip all MongoDB-dependent tests.

From the repository root, install the development dependencies and run pytest:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest
```

Some tests may skip symlink-specific cases when the operating system does not
permit creating symlinks.

The project-search API and Batch 1 analytics endpoint also have
MongoDB-independent API tests that use fake collections; they do not create or
drop databases.

## Repository structure

```text
backend/
  database/   MongoDB connection and schema initialization
  routers/    FastAPI endpoints
  services/   Git, detection, image-build, and Docker lifecycle logic
frontend/
  src/        React application and API client
scripts/      Audited MongoDB schema migration utilities
tests/        Backend unit and MongoDB-backed tests
requirements.txt
requirements-dev.txt
run_backend.ps1
```
