# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

AInterviewer is a FastAPI backend for conducting automated AI-powered interviews at scale. The system integrates with the `ainterviewer` library (a sibling package) to provide real-time interview capabilities via WebSocket, managing interviews, analysis, and synthetic interview generation.

## Essential Commands

### Development

```bash
# Start development server (port 8666)
just dev
# or
uv run -m fastapi dev app/main.py --port 8666

# Install dependencies
uv sync
```

There is no SDK or OpenAPI recipe in this repo. The TypeScript client is
generated from the **frontend** repo against this backend's live
`/api/openapi.json`; see "Making Changes" below.

### Database Migrations (Alembic)

```bash
# Create a new migration
uv run alembic revision --autogenerate -m "description"

# Apply migrations
uv run alembic upgrade head

# Downgrade one revision
uv run alembic downgrade -1

# View migration history
uv run alembic history
```

### Code Quality

```bash
# Run ruff linter and formatter
uv run ruff check .
uv run ruff format .
uv run ty check app

```

### Testing

```bash
# Run tests (pytest)
uv run pytest

# Run load tests (Locust)
uv run locust
```

## Architecture

### Layered Structure

The codebase follows a clean layered architecture with clear separation of concerns:

```
API Layer (app/api) → Services (app/services) → Repository Pattern (app/db) → ORM (tables.py) → Database
```

The analysis routes (`app/api/dashboard/analysis/`) are thin: they take the
parameters, check access and shape the response. What they compute is in
`app/services/analysis/` -- the cohort and its pid dedup (`cohort.py`), the
report's distributions, the monitoring statistics, Explore's filter parsing
(`filters.py`), facets, result cards (`hits.py`) and cluster-map groups -- as
functions of a session or `InterviewDataBase`, never of a request. The
embedding *pipeline* (client, queue, worker, backfill, clustering) stays in
`app/services/embeddings/`.

### Core Components

**1. API Layer (`app/api/`)**

- Organized by feature domain with sub-routers
- Main aggregator: `api/main.py` combines all routes under `/api` prefix
- Key modules:
  - `auth.py`: Login, registration, JWT token management
  - `dashboard/`: Project CRUD, analysis, folders, collaborators, experiments
  - `ws.py`: WebSocket endpoint for real-time interviews
  - `admin/`: Access requests, user management, cloud operations
- Custom operation ID generation for clean SDK client generation
- Generic `PaginatedResponse[T]` pattern for list endpoints

**API schemas (`app/schemas/`)**

Every pydantic model the API speaks, one module per domain (`users`,
`projects`, `content`, `interviews`, `testing`, `participants`, `analysis`,
`monitoring`, `reports`, `embeddings`, `admin`, plus `common`). Requests,
responses, query models and the models repositories return all live there, on
one `Schema` base (`from_attributes=True`). Routes declare none of their own.
`app.schemas` imports nothing from `app.api` or `app.db.repositories`, which is
what lets both import it; keep it that way. It is also why `app/db/__init__.py`
is empty -- import `InterviewDataBase` from `app.db.crud`.

Names follow one convention, because they are the type names of the generated
frontend client:

- `XCreate` / `XUpdate` / `XReplace` -- a body that creates a resource, patches
  it, or replaces a whole document with a PUT.
- `XRequest` -- the body of an action that is not one of those
  (`LoginRequest`, `ReportReviewRequest`).
- `XPublic` -- a stored resource on the way out.
- `XResponse` -- the result of an action, or a list envelope.
- `XParams` -- a query model, taken as `Annotated[XParams, Query()]`. FastAPI
  combines several on one route, so a filter set is one model shared by the
  list route and the bulk-action body (`InterviewFilterParams`).
- Computed read-only views (`ContentStatus`, `MonitoringStats`) and nested
  parts of another model (`FacetCount`, `EmbeddingTurn`) keep plain names;
  models that never reach the wire (`UserRecord`, `UserCreate`) carry no
  wire suffix beyond what describes them.
- `ApiError` is every error body; one that carries more fields is named after
  its `code` (`StaleRevisionError` for `stale_revision`).

PATCH bodies default every field to pydantic's `MISSING`, so an omitted field
is absent from `model_dump()` and an explicit `null` still clears a nullable
column. Repositories write `data.model_dump()` as is. Do not reintroduce an
`UNSET` enum: it reaches the OpenAPI schema and the generated client types it
as a valid value.

**2. Repository Pattern (`app/db/repositories/`)**

- `InterviewDataBase` facade implements `PersistenceProtocol` from ainterviewer library
- All repositories share a single SQLAlchemy session (transactional consistency)
- Specialized repositories (`app/db/repositories/`):
  - `UserRepository`, `AuthRepository`, `VerificationRepository`: users, invites,
    access requests, credentials and email verification
  - `ProjectRepository`: Projects, folders, collaborators, multi-language support
  - `InterviewRepository`: Interview records, messages, feedback tracking
  - `AnalysisRepository`: the codebook, the codings made with it, comments,
    and the filtered-message queries
  - `SampleRepository`: analysis samples -- their rules, pins and frozen
    snapshots (see "Analysis samples")
  - `TestRepository`: Experiment management
  - `ParticipantRepository`, `AssistanceRepository`, `NewsletterRepository`
- `errors.py` holds the domain exceptions repositories raise (e.g.
  `ProjectLanguageError`). They are `AppError`s, so routes let them through
  rather than catching and re-raising them; see "Error responses" below

**3. ORM Layer (`app/db/tables.py`)**

- SQLAlchemy 2.0+ with typed mapped columns and relationships
- UUID primary keys throughout
- JSON/JSONB columns for complex data (interview guides, configs, prompts)
- Automatic timestamps (created_at, updated_at)
- Foreign key constraints with cascade options

**4. Authentication & Authorization (`app/auth.py`)**

- Two token types:
  - `AuthToken`: API access (JWT in secure httponly cookies)
  - `InterviewToken`: Interview participation (includes project/interview IDs)
- Hierarchical scopes: `ADMIN` → `USER` → `GUEST`
- `ScopeChecker` class for dependency injection-based authorization
- Pre-configured aliases: `AdminToken`, `UserToken`, `GuestToken`

**5. WebSocket Management (`app/api/websockets/`)**

- `manager.py` — `InterviewSessionManager`: tracks active sessions per project/interview
- `handler.py` — `WebsocketMessageHandler`: implements `IOProtocol` to bridge WebSocket ↔ ainterviewer library
- `interviews/` — the interview loop itself, including agent/template wiring (`interviews/ai.py`)
- Automatic message queueing for embedding generation after send/receive
- Image upload support (path over WS, full file over HTTP)
- System messages broadcast when users disconnect
- Only pages from `public_url` may open a socket (`origin.py`): CORS does not
  cover websockets, and a cookie's `SameSite` is no access policy. The check
  is a dependency on the router in `main.py`, so a socket included there gets
  it; a handshake without `Origin` (a server-side client) is let through

### Critical Integration: ainterviewer Library

The backend is tightly coupled with the `ainterviewer` library (sibling package at `../lib`). Key imports:

- `ainterviewer.interview.AInterviewer`: Main interview orchestration engine
- `ainterviewer.agents`: AnsweringAgent, probing agents
- `ainterviewer.types`: Core enums (Interviewer, MessageRole, MessageType, LanguageCode, Feedback)
- `ainterviewer.interview_guides`: InterviewGuide, SurveyItem, Image, Consent, Welcome
- `ainterviewer.config`: AgentConfigs, InterviewConfig
- `ainterviewer.interfaces`: Protocol classes (`IOProtocol`, `PersistenceProtocol`)

**Important**: Changes to the ainterviewer library may require updates to the backend's protocol implementations.

### Database Support

**Default: SQLite**

- WAL mode enabled for concurrency
- Everything a connection gets lives in `app/db/sqlite/` (pragmas, the
  `REGEXP`/`regexp_replace`/`md5` functions) and is
  applied to **every** connection via `connect` event listeners, which
  `register_sqlite` installs from `app/dependencies.py`. They are
  per-connection state, so setting them anywhere else (as
  `create_db_and_tables` used to) leaves the pooled connections that actually
  serve requests on SQLite's defaults. Add new pragmas to `_SQLITE_PRAGMAS`
  (`app/db/sqlite/pragmas.py`), never to a one-off `session.execute`.
- **Foreign keys are mandatory on application connections.** Use database cascades for owned rows and SET NULL for references that survive deletion.
  - Every endpoint that deletes interviews calls `session_manager.end(...)`
    first, so live interview sessions stop before their rows go. A session
    left running writes messages and tasks for a deleted interview -- that is
    what orphaned 1,097 rows in production on 2026-10-06. Any new endpoint that
    deletes interviews must do the same. If a write still lands on a deleted
    interview, `insert_message` / `insert_task` raise `InterviewGoneError` and
    the websocket sends the restart frame. The session registry is
    per-process: with more than one worker, that backstop is all that ends
    sessions on other workers (see `InterviewSessionManager`). It then
    removes the deleted rows' files; see "Media storage" below.
  - Validate ids a client supplies (test run, participant, interview) against
    the project and answer 404; don't leave it to the foreign key, which turns
    a stale id into a 500. `is_foreign_key_violation` (`app/db/utils.py`) tells
    a foreign-key failure from a unique one where code expects the latter.
  - Every foreign-key column is indexed (revision `0fa4a271248f`); index new
    ones too, or deleting a parent scans the child table once per row.
  - Alembic runs with foreign keys **off**: `alembic/env.py` builds its own
    engine without the pragmas. Keep it that way -- `batch_alter_table`
    rebuilds a table by dropping it, and with enforcement on that drop deletes
    every row that cascades from it. Point Alembic at another database with
    `-x db_url=sqlite:///path`; it does not read the app settings.
  - `PRAGMA foreign_key_check` should return nothing. Revision `4f8273d9e6f2`
    derives its orphan sweep from the schema and can be re-run safely.
- Storage location: `storage/db.sqlite`
- The triggers in `app/db/triggers.py` that bump a parent's `last_updated`
  stamp `app_now()`, a Python function registered on every connection
  (`register_trigger_functions`, `app/dependencies.py`) so they write the same
  clock and format as the app's `now()`. Never use `CURRENT_TIMESTAMP` there:
  it is UTC with whole seconds, which is how projects came to show a
  `last_updated` hours before their `created_at` (fixed by revision
  `6b1d0e7a9c35`). The cost is that a connection without the function -- the
  `sqlite3` shell, a new engine -- fails writes to `projectcontent`,
  `testsetup` and `testrun` with "no such function: app_now"; register it on
  any engine you build. That includes Alembic's (`alembic/env.py`): older
  migrations call `install_triggers()` mid-run, so the triggers can fire
  during later ones even though env.py takes them down first.

**PostgreSQL: not implemented.** `DatabaseType.POSTGRESQL` exists and the
engine is created with a 20/40 pool, but `DatabaseSettings.connection_string`
builds no URL for it (the branch is a `pass`), so `db = "postgresql"` fails at
startup. Nothing reads a `DATABASE_URL` variable.

### Media storage

Files live under `storage/` (`[storage] base_path`), in a directory per
project, interview and experiment named by its id:
`storage/projects/<id>/`, `storage/interviews/<id>/` (respondents' voice
recordings and uploaded images), `storage/experiments/<id>/`.

- **The library owns the roots, the backend the directories in them.** The
  library's `ProjectStorage` / `InterviewStorage` / `ExperimentStorage` say
  where each root is and nothing more: the library reads and writes no
  media. Every directory is a function in `app/storage/projects.py`,
  `app/storage/interviews.py` or `app/storage/experiments.py`,
  imported as the module (`project_storage.qr_code_path(project_id)`), so
  adding one needs no library release.
- **Media goes to the browser by name.** A guide image is only ever its
  name (`Image` has no `data`): it leaves the interview loop as that, and the browser loads it from
  `GET /interview/images/{name}` (respondents, by their `interview_token`
  cookie, only images of that interview's own guide) or
  `GET /projects/{id}/images/{name}` (viewers): `app/api/dashboard/guide_images.py`.
  Never put file contents in a message or a guide: they were stored once per
  interview (revision `9b4e2f7a6c31` cleared them). Likewise a recording's
  name passes from `IOProtocol` to `PersistenceProtocol`, and the backend
  makes, serves and deletes it.
- **A delete removes its rows' files.** Nothing cascades to the disk, so a
  route gathers the ids of what the delete takes with it *before* the rows go,
  and removes their directories once the delete has committed --
  `StorageToDelete` (`app/storage/cleanup.py`) for projects, folders
  and accounts, `interview_storage.delete_interview_storage` with the ids the
  repository says it deleted for interviews (not the ids the client sent).
  Any new route that deletes a project, interview or experiment must do the
  same: interview files are respondents' data. Removal is best effort, and
  `uv run python -m app.db.cli sweep-storage [--dry-run]` removes whatever
  has no row left, safe to run while the app serves requests.
- **A client's file name never becomes a path as is.** Store an upload under
  `safe_filename(...)` or a generated name plus `safe_suffix(...)`
  (`app/api/files.py`); FastAPI passes an upload's name through with any
  "../" in it. A guide image's `name` is refused on save unless bare
  (`image_name_errors`, `app/collab/parts.py`).
- Tests get a temporary `storage/` (`STORAGE__BASE_PATH`, `tests/conftest.py`).
  To point one at its own, patch `settings.storage.base_path`: the per-entity
  storages are built anew on every access, so patching theirs does nothing.

### Embeddings

Interview text is vectorised by a
[text-embeddings-inference](https://github.com/huggingface/text-embeddings-inference)
server (`microsoft/harrier-oss-v1-0.6b`, 1024d), configured under
`[services.embedding]` / `APP_SERVICE__EMBEDDING__*` and **disabled by
default**: with `enabled = false` nothing is embedded and an unreachable server
changes nothing about how interviews run.

**One vector per chunk, not one per task.** The model is asymmetric on the query
side only -- its card specifies `"Instruct: {task_description}\nQuery: {query}"`
for queries and encodes passages with no prefix at all. So a passage is embedded
once, task-free, and the downstream task lives entirely in how the *query* is
templated (`app/services/embeddings/templates.py`). `EmbeddingTable.task` exists so a
symmetric-task variant (clustering, STS) could be added as a second vector per
chunk without a migration, but only `DOCUMENT` is ever written. Do not
reintroduce a per-task fan-out on the document side; it multiplies storage and
inference for no measurable gain against this model.

**What gets embedded is decided in the library**, in `ainterviewer.embedding`:

- `MESSAGE` -- respondent free text only. Interviewer turns are recoverable
  through their QA pair, and closed-ended survey answers are excluded outright:
  a likert value drawn from a handful of option strings produces near-identical
  vectors in bulk that crowd out real answers and drag clustering toward the
  survey scaffolding. Count those, don't embed them.
- `QA_PAIR` -- the primary analytic unit: a main question, its answer and every
  probe, but only when the group drew at least one free-text answer. A survey
  answer still appears *inside* a qualifying pair as context.
- `INTERVIEW` -- the whole transcript, for interview-level retrieval.

*Assembly* lives in the library because both producers need it and one of them
is inside the library: the interview loop emitting chunks live, and
`app/services/embeddings/backfill.py` re-deriving them from stored messages through
`InterviewHistory.process_history`. Two implementations would drift, and
`content_hash` -- which is what stops the backfill re-embedding everything on
every run -- is only stable if the rendered text is byte-identical between them.

*Policy* is separate and replaceable. The list above is `DefaultChunkPolicy`,
not a law: whether a closed-ended survey answer deserves a vector is a
research-methodology judgement, so every such decision sits on the `ChunkPolicy`
protocol and can be swapped by passing `chunk_policy=` to `AInterviewer` and
`policy=` to the backfill. **A consumer must pass the same policy to both**, or
the live path and the backfill produce different text for the same chunk.

`ChunkPolicy.format_version` rides on every chunk and is stored in
`EmbeddingTable.format_version`. A stored vector is a function of the model
*and* of the rules that chose and rendered its text, so `needs_embedding`
compares both the content hash and the format version -- the hash alone cannot
see a policy change that alters which chunks are included without changing how
the survivors render. Bump `CHUNK_FORMAT_VERSION` whenever the default policy's
output changes, and the next backfill re-embeds exactly what went stale.

**Synthetic test interviews are never embedded.** `app/synthesize/core.py`
simply passes no `embedder` to `AInterviewer`, so the synthetic path
structurally cannot emit chunks, and the backfill filters
`InterviewType.SYNTHETIC_TEST`. This is not a nicety: they are 64% of the
message corpus, and mixing model output into an analysis corpus would let
generated answers surface as if a respondent had said them.

**Search is an exact brute-force scan** (`EmbeddingRepository.search`), not a
vector extension's ANN index. Stored vectors are L2-normalised raw float32 in a
plain BLOB, so scoring is one matrix product and cosine is a plain dot product,
with every SQL filter applied first. `sqlite-vector` was tried and removed
unused: its `vector_quantize_scan` returns a *global* top-k, and the streaming
variant that takes a `WHERE` still scans every project's vectors, so a small
project pays for the largest. Measured on a synthetic 1024d corpus: 1k chunks in
scope ~5ms, 10k ~60ms, 50k ~245ms. About 80% of that is the `SELECT` --
sqlite3 building a row and copying a 4KB blob per chunk; table layout and page
size barely move it -- and scoring 200k vectors already in memory is ~25ms. So
the next step when a project grows is caching each project's stacked matrix in
memory (backend#41), not an ANN index; `_rank` is the seam for either.

**The live path is deliberately lossy.** `AInterviewer` emits chunks through
`QueueEmbedder` into an in-memory `ChunkQueue`; `EmbeddingWorker` (started in
the `lifespan` in `app/main.py`) batches them and stores them. `embed_chunk`
never blocks and never raises -- if the queue is full or the server is down the
chunk is dropped and counted in `queue_dropped`. That is a freshness cost, not
data loss, because the backfill re-derives every chunk from the stored messages.
Blocking there would cost a respondent their session. The same reasoning covers
the gaps the live path cannot see: an abandoned interview never completes its
last question group, and a resumed one replays without re-emitting. **The
backfill is not a one-off migration tool** -- run it on a schedule.

`live = false` (`APP_SERVICE__EMBEDDING__LIVE`) turns the live path off to save
inference cost: interviews get no embedder, and the server is only called for
search and for a backfill someone requested from the dashboard or the CLI. The
worker keeps running regardless, because the dashboard backfill goes through
it. There is no automatic backfill to switch off -- a schedule is a cron
running the CLI, outside this app. The status endpoint reports `live`, so a
corpus that lags behind its interviews reads as configuration, not a fault.

Two ways to run it, for two different situations:

```bash
uv run python -m app.services.embeddings.cli status              # reachability + vector counts
uv run python -m app.services.embeddings.cli backfill --dry-run  # count chunks, call nothing
uv run python -m app.services.embeddings.cli backfill            # embed inline, blocking
```

`POST /projects/{id}/analysis/embeddings/backfill` is the in-app equivalent, but
it only *derives* the chunks (database work, seconds) and queues them for the
worker; embedding them is minutes of network work against a CPU box. Do not
reach for `BackgroundTasks` here -- it holds a threadpool worker for the whole
job, which for a full project means half an hour. Poll
`GET /projects/{id}/analysis/embeddings/status`; `queue_depth` reaching zero is
what "done" looks like.

Search is `GET /projects/{id}/analysis/embeddings/search`, `ProjectViewer`-gated
like the rest of the analysis surface. `task` picks the query instruction and
`kind` the unit searched; results carry the cosine score so a client can cut off
weak matches. It pages with `limit`/`offset` like the rest of the dashboard's
lists, capped at `offset + limit <= MAX_SEARCH_DEPTH` (1000) -- a ranked scan
scores every chunk in scope, so `total` is the length of the ranking and not a
count of matches, and without the cap the endpoint is a way to page a whole
project out one screen at a time. Each page re-embeds the query and re-scores
the candidates rather than caching a ranking: it is the same millisecond-scale
matrix product the first page does, and it keeps a page a function of the query
and the corpus alone. A 409 means the query's dimension no longer matches the stored
vectors -- the model changed and the corpus needs re-embedding.

`GET …/embeddings/{embedding_id}/similar` is "more like this". It reuses the
stored vector, so it costs no inference and works while the embedding server is
down.

**Filters are applied in SQL, before scoring** (`EmbeddingFilters`), which is
the advantage an exact scan has over an ANN index: asking for 10 Danish
results returns 10 Danish ones, not whichever of the global top 10 happen to
be. Every route that filters takes a required `sample_id` (see "Analysis
samples"), and the other filters narrow within it. `candidates` in the
response reports how many chunks were scored, so a client can tell "nothing
matched" from "the filters left nothing to match".

The same ordering matters more for clustering than for search: a filtered-out
chunk is never *fitted*, so scoping to one language removes that dimension
outright rather than subtracting its mean. On the Danish/English project,
`language=DA` + `center_by_question` reached 0.47 question purity against 0.50
for centering both axes over the whole corpus -- filtering is the better
analysis whenever the corpus can afford it. What it costs is the corpus:
`language=EN` there is 246 message chunks and collapses to two clusters, and no
filter can answer whether the two languages talk about a thing the same way.
Filter to analyse a language; centre to compare across them.

`language` is repeatable (`?language=DA&language=EN`) and validated against the
`LANGUAGES` constant via `LanguageFilter` (`app/schemas/common.py`). Both
halves of that matter: a multilingual project is usually analysed over the
languages with enough respondents to say anything, and a bare `LanguageCode`
only checks the shape -- "DK" is Denmark's country code, passes, and matches
nothing, which reads as "no Danish data" rather than as a typo. A malformed code
used to reach the column type and surface as a `StatementError` 500.

**Clustering** is `GET …/embeddings/clusters` (`app/services/embeddings/clustering.py`):
HDBSCAN in a reduced space, with the scatter taken from the first two dimensions
of that *same* space rather than a separate fit, so the picture is always a
sub-projection of where the clusters were found. HDBSCAN rather than k-means
because exploratory work does not know `k` up front and because unplaceable
points come back as outliers instead of being forced into the nearest blob.
Nothing is stored.

`projection` chooses how the dimensions come down, and the invariant above holds
either way:

- `pca` reduces linearly to 50 components and plots the first two of them.
  PCA's components are nested, so those two columns *are* a 2-component PCA. A
  full recompute is ~200ms, which keeps `min_cluster_size` genuinely
  interactive. Its weakness is the reason UMAP was added: 50 dimensions is
  still high enough for distances to concentrate, and HDBSCAN returned few
  large blobs.
- `umap` (the default) reduces non-linearly to 2 dimensions -- through a PCA to
  50 first, which denoises and makes the neighbour search affordable -- and
  clusters in those two. Neighbourhoods separate far more sharply, which is what
  makes the picture readable. Three costs, all visible in the response: seconds
  rather than milliseconds (plus a one-off numba compile the first time a
  process runs one, which is why `umap` is imported inside `_project` and not at
  module scope), `explained_variance_2d` comes back NULL, and clustering in two
  dimensions can manufacture a split between neighbourhoods that are not really
  apart. **Distances on a UMAP scatter mean nothing** -- read which points sit
  together, never how far apart two clusters are or how big one looks. Reach for
  `pca` when the geometry has to mean something.

`n_neighbors` and `min_dist` are UMAP's own knobs and are ignored under PCA.
`min_dist` defaults to 0.0 rather than UMAP's 0.1: HDBSCAN separates on density,
and slack between points blurs exactly the gaps it needs. The UMAP seed is fixed
(`UMAP_RANDOM_STATE`) so the same corpus gives the same picture twice. The fit
uses UMAP's current pipeline (`compatibility_layout=False`, Adam layout), which
stays reproducible under a seed while running in parallel; the 0.5.x pipeline
forced a single thread.

The route runs `cluster_vectors` through `run_in_threadpool`. A seconds-long
UMAP fit inside an `async def` would stall every other request in flight.

**Some of what these vectors encode is scaffolding, not content**, and left
alone it is what clustering finds. Two confounds, both measured on the real
corpus, both handled the same way -- named as a `GroupAxis`, always *reported*
as a per-cluster purity, and optionally *removed* by centering:

- **Question.** A QA-pair chunk repeats its interview question verbatim, and
  every respondent was asked the same one. Uncentred, clusters came out 79-100%
  pure by question, against 28-77% for message chunks. `center_by_question=true`
  takes that to 55%.
- **Language.** A multilingual project embeds every language into one space, and
  the model separates languages before it separates topics. On the Danish/
  English project, `center_by_question` alone gave six clusters of which the two
  largest (628 and 241 chunks) were simply Danish and English -- mean
  `language_purity` 0.99. `center_by_language=true` as well: 52 clusters, mean
  language purity 0.76, question purity 0.50.

Setting both centres on the **composite** key, subtracting the mean of each
language-within-question cell. That is stronger than either alone -- centering
by question does nothing about language, because a question group spans both
languages and the language axis survives inside it. The cost is thinner cells:
outliers went 1/915 to 255/915 on that corpus, because a cell of one chunk
becomes the zero vector. Filtering to a single `language` is the blunter
alternative and analyses one language properly instead of comparing across them.

Do not remove the purity figures to tidy the response -- they are the only thing
that makes these failures visible rather than something an analyst discovers a
month later. The language confound went unnoticed until someone read the
clusters by eye. `groups` now also carries a `language` row per language in
scope, so the scatter can be coloured by language directly; that is the fastest
way to see whether a split is real.

`explained_variance_2d` is the companion honesty signal **under `pca`**: for text
embeddings it runs around 30%, so the plot is a navigation aid, not evidence.
Points far apart on screen really are far apart; points close together may not
be. It is NULL under `umap`, which has no such quantity -- and there, not even
"far apart on screen means far apart" holds.

`EmbeddingTable.text` holds the embedded text in full rather than a preview. It
has to: a QA-pair chunk spans several messages and carries no `message_id`, so
there is nothing a client could resolve it to, and a truncated preview cuts the
average pair mid-sentence. Search hits also carry their interview's timestamp,
status, type and participant, so a result list costs one request rather than one
per row. `uv run python -m app.services.embeddings.cli rehydrate-text` fills the column in for
rows stored before it existed, matching on content hash so no vector is
recomputed and no text can land beside a vector made from something else.

### Analysis samples

A sample is a named set of a project's respondents that analysis counts over,
so that Explore, the codebook's counts, coding and the report all describe
the same people instead of each applying its own filters
(`AnalysisSampleTable`, `SampleRepository`, `app/services/analysis/samples.py`,
routes under `/projects/{id}/analysis/samples`). Viewers read samples and
editors define them. The routes open to holders of either the `codebook` or
the `report` preview feature (`require_preview` takes several) and are closed
to demo accounts.

- **Every analysis view requires a `sample_id`**: Explore's filtering routes
  (`EmbeddingFilterParams`), the report, the coding page's message lists
  (`FilteredMessagesRequest`) and the codebook's counts. `sample_scope`
  resolves it into an `InterviewScope` (the sample's interview-id select and
  a cache key) that the queries compose; another project's sample is a 404.
  Who is analysed is decided only there: the views' own interview filters
  (Explore's `include_synthetic`, participant and date filters, the report's
  types, languages, completed-only and dedup) were removed in its favour.
  What stays narrows within the sample -- Explore's status, language, survey,
  question, keyword and coding filters. Every count a view shows is within
  the sample too, including Explore's embedding status (`coverage`,
  `languages`); only its server and queue fields, and the backfill, are
  project-wide. Monitoring is not an analysis view and keeps
  `MonitoringParams`.
- **Whether a code is in use is still project-wide.** The codebook's counts
  are within the sample, but `save_codebook`'s refusal to make a coded code a
  group counts every coding (`_coding_counts`).
- **Rules, pins, snapshot.** A sample holds (its snapshot if frozen, else
  what its `SampleRules` match now) + pinned in - pinned out. The rules
  apply in a fixed order: the interview's own columns, then survey answers,
  then one per participant (`interview_cohort`, over what qualified), then
  the pins. Pins come last so an analyst can overrule deduplication too.
  Freezing stores the result of the rules before pins
  (`analysissamplemember`), so pins stay editable and unfreezing returns to
  the rules with the pins kept. A frozen sample's rules cannot change
  (`sample_frozen`).
- **Rules name questions and options by id**, never by place: they are
  stored, and outlive guide edits. `survey_filter_by_id` translates them
  into the same `SurveyFilter` Explore's `?survey=` compiles to. An answer
  is a position in the option list its respondent saw, which an edit
  between versions can reorder, so options are placed through the guide of
  the version each interview ran (`SurveyFilter.by_version`; the versions'
  option orders are cached per process, since a version never changes).
  Interviews from before versions have no option ids and are read through
  the draft's order. An option a version does not offer matches none of
  its interviews; one the draft no longer offers is reported in `stale`
  rather than dropped. Explore's own survey filter and the report still
  place options by the current guide's positions. The rules are a JSON
  column validated by `SampleRules`, which lives in `app/schemas/samples.py`
  so the ORM need not import API schemas. `created_before` is exclusive, so
  a range ending on a day is sent as the next day's start.
- **Every project has exactly one default** (a partial unique index),
  "All respondents" (distributed, any status): seeded by revision
  `05862d031e42`, by `create_project`, and by `clone_project`, which copies
  every sample's definition without pins, snapshots, or version and date
  rules (version numbers are each project's own count). `get_default`
  repairs a project with none. The default cannot be deleted
  (`default_sample`).
- **Interview-column conditions are spelled once**, in
  `app/db/search/interviews.py` (`interview_conditions`), shared by sample
  rules and Explore's interview filters
  (`EmbeddingRepository._interview_scope`).
- `revision` is bumped in SQL on every change to what a sample holds, for
  client caches.
- **Statistics** (`SampleStats`: `GET .../samples/{id}/stats`, and in every
  preview) count the funnel -- what is left after each rule step, then the
  pins that changed anything -- and break the sample down by type, status,
  language and version, with its date range. They are not on `SamplePublic`,
  which is listed once per sample. A preview naming the sample it edits
  (`sample_id`) applies that sample's pins.

### Configuration Management

**Multi-source configuration** (`app/settings.py`, on the library's
`ConfigSettings` / `SecretSettings` in `ainterviewer.settings`):

- **config.toml holds no secrets, so it can be committed.** Secrets are
  `AppSecrets` (`app_secrets`, `APP_SECRET__*`) and the library's `ApiKeys`
  (`api_keys`, `OPENAI_API_KEY` etc.), read from the environment and `.env`
  only. They are standalone objects, never fields of `Settings`: a field would
  be read from config.toml too. A secret in config.toml or
  `[tool.ainterviewer]` stops startup (`check_config_file`): a registered
  secret's name, a `[secrets]` table, or a name like `password`/`*_api_key`.
  A new secret goes on a `SecretSettings`, not on a config model.
- Settings sources (priority order): environment variables → `.env` →
  `config.toml` → `pyproject.toml` `[tool.ainterviewer]`.
- **Unknown keys.** Every table is a `ConfigSection` (`extra="forbid"`), so a
  key nothing reads in `[app]`, `[database]`, `[services.*]` or `[llm]` stops
  startup rather than silently falling back to a default. Tables are the unit
  the file is shared at -- the library reads `[llm]`, `[storage]` and `tzinfo`
  from the same file -- so an unknown *top-level* key only warns
  (`ConfigWarning`); `Settings.shares_file_with` names the library so its
  tables are not warned about. Removing a setting means removing it from
  every deployment's config, or tolerating it explicitly as
  `AppSettings.drop_special_registration_tokens` does.
- Prefixes: `APP_SECRET__` and `APP_SERVICE__` for those two sections; every
  other section is read with no prefix and `__` as the nesting delimiter, so
  `[database] db_path` is `DATABASE__DB_PATH`.
  `ServiceSettings` reads `APP_SERVICE__*` itself, which a `[services]` table
  in config.toml overrides, unlike every other section.
- `config.example.toml` and `.env.example` document both; `config.schema.json`
  (`python -m app.cli export-config-schema`) lists no secrets.

## Commits

Commit messages follow Conventional Commits (enforced by the `commit-msg`
hook; run `just install-hooks` once per clone). They are the source of the
release notes users see in the app's "What's new", so the type decides who
hears about a change: `feat`, `fix` and `perf` reach users, everything else
(`refactor`, `docs`, `test`, `build`, `ci`, `chore`) stays internal. When
unsure, ask "would a researcher notice?"

### Preview features

Preview features are given to users one by one. Each is a `PreviewFeature`
(`app/types.py`), and a user holds a list of them (`user.preview_features`,
set by an admin or handed out by an invitation's `user_preview_features`).
The list rides in the auth token, and a route is gated on one feature with
`Depends(require_preview(PreviewFeature.X))` (`app/dependencies.py`); in the
frontend, `hasPreview(user, 'x')` and a sidebar item's `previewFeature`.

A change only users with a preview feature can see takes a `Preview:`
trailer naming that feature -- its `PreviewFeature` value -- in the footer
after a blank line:

```
feat(analysis): add code similarity search

Preview: codebook
```

Without the trailer the change is announced to every user. A `preview` scope
does **not** do this — `feat(preview): …` is an ordinary feature to the
tooling. The rules:

- **Fixes count.** A `fix` or `perf` to a preview feature takes the trailer too.
- **One name per feature, reused everywhere**, across lib, backend and
  frontend: it is the key that collects the feature's history and decides
  who is shown its release highlights (`Highlight.feature`). Use the
  `PreviewFeature` value; a new feature is a new member first.
- **Split mixed commits.** A change touching both a preview and a general path
  is two commits.
- **Squash merges** must keep the trailer in the squash message.

Opening a feature to everyone is its own commit, the one that removes the
gate and the `PreviewFeature` member, with a `Graduates:` trailer:

```
feat(analysis): make the codebook available to all users

Graduates: codebook
```

Removing the member needs no migration: user rows and tokens still naming it
are read through `PreviewFeatureList`, which drops names it does not know.
Its announcement is written from the feature's earlier `Preview:` entries, so
a feature that shipped without them graduates with nothing to describe.
Entries before the list existed used `explore` for what is now `codebook`.

## Development Workflow

### Making Changes

1. **API Endpoint Changes**:
   - Update routes in `app/api/`
   - Add or change their models in `app/schemas/<domain>.py`, named by the
     convention above
   - Regenerate the frontend SDK from the **frontend** repo: `just generate-sdk`
     there, with this backend's dev server running. It reads the live
     `/api/openapi.json` (see `app/openapi.py`) using the generator version
     pinned in the frontend's `package.json` — never generate it via `bunx`,
     which resolves to an unpinned latest and rewrites the vendored client
     runtime.

2. **Database Schema Changes**:
   - Modify ORM models in `app/db/tables.py`
   - Create migration: `uv run alembic revision --autogenerate -m "description"`
   - Review generated migration in `alembic/versions/`
   - Apply: `uv run alembic upgrade head`

3. **Adding New Repositories**:
   - Extend `BaseRepository` class
   - Add to `InterviewDataBase` facade
   - Ensure session sharing for transactional consistency

4. **WebSocket Protocol Changes**:
   - Implement changes in `WebsocketMessageHandler`
   - Ensure compatibility with ainterviewer library's `IOProtocol`
   - Test message serialization/deserialization

### Local plans

Plans for work in progress live in `docs/plans/`, which `.git/info/exclude`
keeps out of the repository: they are one checkout's notes, not the
project's. Nothing tracked points at one -- no code, comment, docstring,
AGENTS.md section or commit message -- because nobody else can open it, and
it moves or goes once the work is done. Write what a reader needs where they
read it: the reason in the comment itself, a design that outlives the change
in a section of this file. A finished plan moves to `docs/plans/archive/`.

### Working with ainterviewer Library

The library is in editable mode from `../lib`. Changes to the library are immediately reflected:

```bash
# Library location
cd ../lib

# Backend uses local version
# See pyproject.toml: ainterviewer = { path = "../lib", editable = true }
```

#### Agent prompt templates

The agents' Jinja prompt templates live in the library
(`../lib/src/ainterviewer/agents/prompts/templates/EN/`) and are resolved at
interview time via `PackageLoader`, so **editing a template there is enough --
no migration is needed and every project picks it up on the next deploy.**

`ProjectContentTable.prompt_overrides` holds only per-project overrides,
keyed by template name (`"probing_agent/system_prompt.jinja"`). It is empty for
virtually every project. The interview loader is a `ChoiceLoader` that tries the
overrides first and falls through to the package
(`app/api/websockets/interviews/ai.py`), which is what makes a newly added
template impossible to "miss" for an existing project.

Do **not** reintroduce snapshotting whole prompt sets into the database. That
was the old design: it froze each project on the templates that existed when it
was created, raised `TemplateNotFound` mid-interview whenever the library added
one, and required a hand-written data migration per template change (see
revisions `f7aaeeea0a76` and `b4e91c07d3a2`). It also looked like it pinned
prompt behaviour but did not -- it captured no agent code, model IDs or schemas,
and the resync migrations overwrote it wholesale anyway. Real reproducibility
needs a pinned library version plus workers running it; that is a separate,
unbuilt concern.

User-facing prompt customisation is exposed through
`agent_configs.probing.prompt_slots`, not through this column.

### Running with Different Configurations

```bash
# Override config values via environment (no APP_ prefix outside the
# secret and service sections)
DATABASE__DB_PATH=/tmp/scratch-db just dev
```

The config file is always `config.toml` in the working directory; there is no
variable to point at another one.

## Important Patterns

### Dependency Injection for Auth

Always use typed annotations for automatic scope checking:

```python
from app.dependencies import AdminToken, UserToken


@router.get("/admin-only")
async def admin_endpoint(token: AdminToken):  # Only ADMIN scope
    # token.user_id is UUID of authenticated user
    pass


@router.get("/user-endpoint")
async def user_endpoint(token: UserToken):  # USER and ADMIN allowed
    pass
```

### Demo accounts

`Scope.DEMO` accounts try the product on their own projects, so some of what
a user may do is closed to them. Analysis, distribution (participants,
emails, monitoring), experiments and publishing are `UserToken` or refused
outright; the interview data routes they share with the test results page
answer them for test interviews only (`_refuse_distributed_to_demo`,
`app/api/dashboard/projects.py`), and the publish in `POST .../versions`
refuses them while saving and restoring versions stay open.

Refuse a demo account with `demo_restricted()` (`app/dependencies.py`; a
403, `code: demo_restricted`), and test for one with `is_demo(token)`.
`ScopeChecker` already answers it when a demo token fails a scope check. The
code is what the dashboard's `demo-interceptor` holds, so a section demo
accounts may not use sits on its skeletons behind the restriction overlay
instead of filling with errors; a refusal without the code shows as one.

### Pagination Pattern

Use `PageParams` and `PaginatedResponse[T]`:

```python
from app.schemas.common import PageParams, PaginatedResponse


@router.get("/items")
async def list_items(
    params: Annotated[PageParams, Query()],
) -> PaginatedResponse[ItemModel]:
    items = db.get_items(limit=params.limit, offset=params.offset)
    total = db.count_items()
    return PaginatedResponse(items=items, total=total)
```

### Project languages and content

**Everything a project says is stored once, not per language.** One
`projectcontent` row (`ProjectContentTable`) per project holds the guide,
consent, welcome and participant emails, plus `agent_configs` and
`prompt_overrides`. Text is stored in the library's localized form
(`ainterviewer.interview_guides.localized`): the structure once -- sections,
questions and their order, settings, survey items, conditions -- and every
piece of text a `{language: text}` map. Every language asks the same questions
in the same order; only the wording differs.

The same row says which languages the project offers (`languages`) and which is
the default (`default_language`). The default is the project's fallback: seeded
at project creation, used when a respondent requests a language the project
does not offer (`app/api/interview.py`, `app/api/websockets/interviews/ai.py`),
the text of anything not yet translated, the translation source, and first in
the participant email templates. A CHECK constraint holds it to a language in
`languages`; a scalar column cannot name two defaults.

- Read one language through `ProjectRepository.get_project_localization`, which
  renders the content in it with the default as fallback and raises
  `NoResultFound` for a language the project does not offer. The interview,
  the websocket and the public consent/welcome routes use it; the analysis
  views use `render_default_guide`. The editor reads and writes the localized
  form: `GET`/`PUT /projects/{id}/guide`, `/consent`, `/welcome`, `/agents`.
- A condition on a choice question names the option by `option_id`; rendering
  writes that option's text in the interview's language into `trigger_value`.
  There is nothing to remap when a language is added or reworded.
- Change the languages only through `add_project_language` (which can
  machine-translate the missing text, as can `POST /projects/{id}/{lang}/translate`),
  `remove_project_language` and `set_default_language`. Removing a language
  deletes its text in the same write, so no translation outlives its language;
  it refuses the default and the last language with `ProjectLanguageError`,
  which the API maps to a 409. Keep the language list out of the Phase 4
  collaborative document: a removal racing someone's typing would bring the
  removed language's text back.
- The participant emails are HTML with Jinja placeholders, so
  `translate_missing` leaves them alone.
- Interviews still store their own rendered, shuffled copy of the guide.

Do **not** go back to content per language. That was the old design: a
`projectlocalization` row per language held a full copy of the guide, consent,
welcome and emails. The copies drifted -- an edit to one language's structure
never reached the others, so the same project asked different questions in
different orders, and every condition on a choice had to be remapped onto each
translation's option text. Revision `916e657898af` merged them, the default
supplying the structure, and dropped the table.

Do **not** reintroduce a `default_language` field on `InterviewConfig` either.
A bare language string in the project's JSON config, with nothing tying it to
the languages it named, went dangling when one was deleted: localization lookup
raised, interview creation and the translation source broke, and the
dashboard's per-language routes went to a language with no data (revision
`a1c4e9f30b57`). `projectcontent.default_language` avoids that by sitting on
the same row as `languages` and the text, under a CHECK.

The public language lists use `ProjectLanguage` (`app/schemas/projects.py`), which is
`LanguageDict` plus `is_default`. The library's `LanguageDict` deliberately
stays free of the flag: it comes straight out of the shared `LANGUAGES`
constant and knows nothing about projects.

### Rows belong to questions, not positions

A message's or chunk's `section` / `main_question` is a place in **its own
interview's copy** of the guide (`interview.interview_guide`), which a shuffle
reorders and an edit between versions moves. Comparing rows of different
interviews by it -- filtering, grouping, labelling them against the current
guide -- mixes questions up. Compare them by `section_id` / `question_id`
instead, on `message` and `embedding`: the ids at that place in that copy.

- **The interview names them.** The library passes the ids of the question
  it asked to `insert_message` (`PersistenceProtocol`; it reads them with
  `InterviewGuide.ids_at`), and `EmbeddingRepository.store` copies a chunk's
  from its interview's messages at the chunk's place. Don't work them out
  anywhere else, and a test that writes rows directly sets them the same way
  (`ids_at`). Revision `b160338eee25` added them and filled them in from each
  interview's guide; `f0d3732761e4` first gave copies from before content
  versions the project's ids.
- **Positions on the wire mean the current guide, and only there.** The
  dashboard builds its filters from the guide and labels cards from it, so a
  position going either way is a place in the current guide. `Places`
  (`app/db/search/places.py`; `project_places`, `ProjectRepository.places`)
  is the one translation, at the edges: a request's places become questions
  (`embedding_filters` builds a `QuestionSelection` and a `SurveyFilter` keyed
  by question id; a place with no question in a survey filter is a 400), and
  a response's questions become places (`of`, `place`;
  `EmbeddingSearchHit.from_hit`, `turns_for`, `transcript` and `vectors_for`
  take `places` as a required argument so none goes out raw). Between the
  edges everything -- the filters, the report's counts, the facets, the
  export's columns -- is keyed by question id. A question the guide no longer has sits in one more
  section after its last (`NO_LONGER_IN_THE_GUIDE`), numbered project-wide,
  so it never takes a current question's place. A row with no question id
  answers no question of the guide and is left out of all of it.
- A row's own position is for anything *within* one interview (pairing a
  question with its answer, grouping a chunk's turns, resuming): there it is
  consistent. Nothing compares it across interviews.

### Content versions: draft, published, revision

**`projectcontent` is the draft; respondents never read it.** They get the
version `projectcontent.published_version_id` points at, an immutable copy of
the content columns in `projectcontentversion` (`VersionRepository`,
`app/db/repositories/version.py`). The columns a version captures are the
`ContentColumns` mixin's, shared by both tables, so a column added there is
versioned automatically; anything that changes what respondents get belongs on
it. The participant emails are versioned too; attachments (files on disk) are
not.

- **The interview config is content too** (`ContentColumns.config`, part
  `settings`): consent and welcome screens, audio answers, probing strategies.
  It used to sit on `project`, where a change reached respondents the moment
  it was saved; revision `081b6053adbe` moved it. `GET /projects/{id}/config`
  serves the published version's, the draft's with `?draft=true`; the POST
  writes the draft with `If-Match`.
- **Who reads what.** Distributed interviews, the public `available_languages`,
  `guide/consent|welcome/{lang}` and `models` routes, and participant email
  sending (invites, reminders, the bundle) read the **published** version, and
  answer `NotPublishedError` (409, `code: not_published`) until there is one --
  never a fallback to the draft. A new project is unpublished. Test interviews
  (manual, synthetic) run the **draft** through a `test` snapshot, deduped by
  content hash. The public routes serve the draft with `?draft=true` to a
  viewer of the project (`RespondentContent`, `app/dependencies.py`), because
  manual tests go through the respondent interview page. The editor and the
  analysis views read the draft.
- **Shared test links** let someone without an account try the draft.
  `POST /projects/{id}/test_share` (editors; refused to demo accounts and on
  demo-owned projects, which may not distribute) mints a `TestShareToken`
  (`app/auth.py`) carrying the project's `test_share_nonce`; `DELETE` clears
  the nonce, revoking every link at once. The token is accepted as `?share=`
  on the draft reads (`RespondentContent`) and as `share_token` in
  `create_interview`, for manual tests only, through `verify_test_share`
  (`app/dependencies.py`; one code, `test_share_invalid`, for every refusal).
  Interviews it starts are `manual_test` with `via_share_link` set. A link
  minted with `redirect` (`TestShareRequest`) makes them follow the
  project's completion redirects too (see "Completion redirects").
- **Render through `get_project_localization(..., source=...)`** (`"draft"`,
  `"published"` or a version id), never a second renderer.
  `InterviewTable.content_version_id` records what an interview ran; the
  websocket takes its agent configs and prompt overrides from there, so
  republishing mid-interview changes nothing for it.
- **Publishing** (`POST /projects/{id}/versions` with `publish: true`) is
  refused while any offered language has untranslated text in the guide,
  consent, welcome or emails (`PublishError`, 409, `code: cannot_publish`,
  `missing` per language).
- **Languages in progress** (`languages_in_progress`, versioned like the rest)
  are in the draft but not *offered*: `ContentColumns.offered` is
  `languages` minus them, and the `"published"` source -- respondents'
  language list, interview creation, consent/welcome, sent emails -- uses
  only that, while the draft and test snapshots keep them so they can be
  tested. Their missing text does not block publishing. A newly added
  language starts in progress until someone marks it ready
  (`PUT …/available_languages/{lang}/in_progress`); marking one ready is a
  minor bump. The default is never in progress (a CHECK, and a 409).
- **Semantic versions.** A publish is numbered by how far it is from the
  published version, by whether interviews stay comparable
  (`app/db/versioning.py`): major when something answered is removed or
  reshaped (a section, question or option removed; a survey item's type or
  scale; conditions), minor for additions and settings (questions added,
  reordering, probing, agent configs, the interview config, languages), patch
  for text only. So
  every interview within one major answered the same questions. The diff
  cannot read meaning, so the publisher may raise the bump, never lower it.
  Only `publish` versions carry one; numbering continues from the highest
  published, so republishing restored content still moves forward.
- **Retention.** `publish` and `manual` versions are never deleted. Automatic
  ones (`test`, `restore`, `auto`) beyond the newest
  `KEEP_AUTOMATIC_VERSIONS` are pruned, except those an interview references.
- **Restore** copies a version, languages and all, into the draft after keeping
  the draft it replaces as a `restore` version. It publishes nothing.
- **Copying a project** (`POST /projects/{id}/clone`) copies the draft, or
  the version named by `version_id`, into a new unpublished project whose
  history is one `manual` version labelled with where it came from ("Copied
  from p, v2.1.0"). None of the source's versions go with it: a version says
  which interviews are comparable, and the copy has none, so carried-over
  numbers and "published" markers would describe data it does not hold.
  `project.cloned_from_project_id` / `cloned_from_version_id` link back and
  go NULL when what they name is deleted or pruned; the label survives that.
  Moving a study with its history would be a transfer, not a copy.

**Revisions stop concurrent editors overwriting each other.** Each part
of the content (`ContentPart`: guide, consent, welcome, agents, emails,
languages; `ContentColumns.PART_FIELDS` maps them to columns) has its own
counter, `projectcontent.<part>_revision`, and `projectcontent.revision`
counts changes to any of them. A `before_update` listener bumps the changed
parts' counters and the overall one whenever a content column changes (not
when publishing), **in SQL** (`col = col + 1`), never from the value the
session loaded: a session holding the row across another writer's commit
would otherwise write that writer's number again, and a room comparing
revisions would never see the write. Each editor GET returns its part's as
`ETag`, and that part's write (`PUT /guide`, `/consent`, `/welcome`, `POST /agents`, the email
template PUTs) requires it back as `If-Match` (`IfMatch`), so saving one part
never conflicts with someone editing another -- which the guide's autosave
would otherwise turn into a 412 on every other page. Publish and restore
cover every part, so they check the overall revision (the versions status
`ETag`). Missing is 428, stale is `ContentRevisionError` (412,
`code: stale_revision`, `current_revision`, `part`, null for the overall
one). New writes go through `ProjectRepository._content(project_id, revision,
part)`, which does the check. All three are `AppError`s, answered by the
one handler (see "Error responses"). Server-side writes that are whole replacements (guide
generation, translation, language changes) take no `If-Match` but still bump
the revisions; translation, which touches three parts, returns each part's in
`revisions`. Add a new content column to a part in `PART_FIELDS`, or to a new
part with its own column and migration.

### Collaborative editing of the setup pages

The guide, consent and welcome editors co-edit a Yjs document each over
`/ws/content/{project_id}/{part}` (`app/api/websockets/content.py`), one
room per project and part (`app/collab/rooms.py`, on `pycrdt` /
`pycrdt-websocket`). **The part's column on `projectcontent` stays the
draft everything else reads**; the doc is how editors write it. The parts
edited live are `LIVE_PARTS` in `app/collab/parts.py`, which holds what
differs per part (how it maps to a doc, what makes it valid); the room is
generic. Other editing pages (agents, emails, simulation setups) save over
HTTP with `If-Match`.

- **The mappings** live in `app/collab/guide_doc.py` (the guide) and
  `flat_doc.py` (consent, welcome: one `content` map) and nowhere else
  server-side; the frontend's `src/lib/collab/` mirrors them key for key.
  Every text is a `Y.Map` of language to `Y.Text`, with an (empty) entry for
  each of the project's languages so nobody creates one by typing; in the
  guide, sections, questions and survey options are keyed by id with
  fractional `order` keys (questions flat, with `section_id`), so a move
  never races an edit, and probes, alternative wordings and timed messages
  are matched by content (`align`) when a write changes them; every other
  value is JSON *text*, because Yjs has only doubles and an int coming back
  a float reads as a changed scale to versioning. pycrdt indexes `Text` in
  UTF-8 bytes (the browser's Yjs in UTF-16), so convert character positions
  before editing one.
- **Saving.** About two seconds after a change the room stores the doc's
  state in `contentdoc` and, when it validates (`DocPart.validate`; for the
  guide, the model and condition order, as the PUT checks), writes it to
  the column, bumping that part's revision. A doc that does not validate
  never overwrites the column: its errors go in `contentdoc.errors`, reach
  editors through the server's awareness entry, show in the versions status
  (`doc_errors`, per part) and block publishing -- only while the doc is at
  its column's revision: once a restore or PUT moves the column past a
  closed doc, that doc becomes the column's value when it next opens, so
  its errors no longer count. A consent or welcome doc with no text (and, for the welcome, no email or video) saves as NULL --
  no screen for respondents -- never as an empty one. Status, publish,
  restore, translate, adding a language and starting a test interview
  flush a project's open rooms first, so they act on what editors see --
  before anything in the request reads the draft, or the session keeps the
  copy it read. After ~5 idle minutes a room keeps an `auto` version.
- **Writes the doc did not make** (restore, translate, generate, a language
  removed, the PUTs, a CLI) write the column as before. A session listener
  in `rooms.py` notices a live part's column or the languages changing on
  commit and asks an open room to save; a save that finds the column moved
  three-way merges that write into the doc (`merge_guide_data`; the column
  wins where both changed the same leaf; probes, alternative wordings and
  timed messages are merged entry by entry) instead of saving over it.
  Nothing needs to call the room, so a new writer cannot forget it. A
  writer that waits between reading and writing -- translation, on an LLM
  -- must not write what it read back whole: rooms save meanwhile.
  `_translate_missing` re-reads after the call and merges the translation
  into what is there (`merge_guide_data`, editors winning), and adding a
  language commits before translating, so the LLM call never holds
  SQLite's write lock.
- **The doc is kept, not re-seeded,** because Yjs merges by item identity: a
  tab holding a copy of an older seed would add every item again. `meta.doc_id`
  names a doc's lineage so a client can tell.
- Viewers are served through `ReadOnlyChannel`, which drops their updates.
  Nobody may speak in the server's name in awareness (its client id, or an
  entry flagged `server`): editors trust that entry for the lineage and the
  errors, so the room drops such updates from any client.
  Auth is the dashboard cookie; close codes 4401 (signed out), 4403, 4404 (a
  part not edited live) and 4409 (another lineage: reload).
- The welcome video is uploaded over HTTP first; only its file name goes in
  the doc.
- pycrdt objects may only be used on the thread that made them: never touch
  a doc from `asyncio.to_thread`. Freeing them on another thread is fine
  since pycrdt 0.14.10, so a closed room is left to the collector.

### Error responses

Every error the API answers has an `ApiError` body (`app/schemas/common.py`):
`detail`, a sentence to show, and `code`, an `ErrorCode` (`app/types.py`) for
a client to branch on, or null for errors no client tells apart. The one
exception is FastAPI's own 422, whose `detail` is a list of validation
errors -- so 422 means "the request did not match the schema" and nothing
else; a check a route makes itself is a 400.

- **Raise `AppError` (`app/errors.py`)** when a client has to tell the error
  apart: `AppError("Invite token expired", code=ErrorCode.INVITE_EXPIRED)`,
  with `status=` (400 by default), `headers=` and extra body fields as
  keywords. Domain exceptions subclass it with `status` and `code` as class
  attributes (`app/db/repositories/errors.py`), so a repository says what
  went wrong and never imports `HTTPException`, and no route maps them.
- A plain `HTTPException` still works and comes out as an `ApiError` with a
  null `code`. Don't put a dict in its `detail`, and don't build an error
  `JSONResponse` by hand -- both are how the API ended up with five shapes.
- `add_error_handlers` (`app/errors.py`) installs the handlers, which also
  turn an unhandled exception into a JSON 500; a test's throwaway app calls
  it too.
- **The schema.** `build_openapi_schema` (`app/openapi.py`) declares
  `ApiError` as every operation's `4XX` and `5XX`, which is what types the
  generated client's `error`. Not as `responses` on the router: a `4XX`
  there stops FastAPI declaring its 422. An error with more fields declares
  its model on the routes that raise it, from `app/api/errors.py`
  (`responses=STALE_REVISION`), as a union with `ApiError` where other errors
  share the status.
- `code` values are API: the frontend matches on them. Add one when a client
  needs it, rename none without the frontend.

### Rate limits

nginx limits per IP in front of the app (platform repo). The backend limits
what nginx cannot see -- an API key, an account, an email address -- with a
`RateLimit` per limit (`app/ratelimit.py`), its rate a field of
`[rate_limit]` (`RateLimitSettings`), so an unknown name stops startup.
`LIMIT.hit(*key)` counts a request and raises `RateLimitExceeded` (429,
`code: rate_limited`, `Retry-After` and `retry_after`) past the rate; declare
`responses=RATE_LIMITED` (`app/api/errors.py`) on routes that can answer it.
Counters are in memory, in a moving window: a restart forgets them, which is
fine for stopping a runaway client and keeps the request path off SQLite's
write lock. `RATE_LIMIT__ENABLED=false` turns every limit off.

### When the model cannot answer

The self-hosted model runs on EC2 instances the proxy stops when idle, and a
cold one takes about two minutes to come up. What a respondent sees while it
does is decided once, where it is known, and passed on rather than guessed:

- **The proxy names it.** A refusal it makes itself answers
  `{"detail", "code", "retry_after"}`: `capacity_starting` and
  `capacity_busy` with `Retry-After`, `capacity_unavailable` (nothing can be
  started) and `inference_disabled` without (`Refusal`, proxy repo).
- **The library raises it.** `chat` turns a 503 or 429 into
  `ModelUnavailable` with a `reason` and `retry_after`, at once: the vLLM
  client runs with no SDK retries, which used to sit through `Retry-After`
  twice per call. Every fallback in the interview loop re-raises it, so a
  missing model is never papered over by asking a suggestion verbatim.
- **The websocket waits** (`run_with_waits`,
  `app/api/websockets/interviews/ai.py`). It sends a `WaitingFrame`
  (`type: "waiting"`, `reason`, `retry_after`) the moment it hears, keeps the
  socket, and runs the turn again from the stored messages after
  `retry_after`. A model that is not coming, or a wait past
  `EXPLAINED_WAIT` (five minutes; a minute, `UNEXPLAINED_WAIT`, for a failure
  nobody explained), ends in `OutgoingData(error="InferenceError")` and the
  "cannot continue" dialog. `InstanceInitializing` is no longer sent.
- **HTTP routes** answer `ModelUnavailable` as a 503 `model_unavailable`
  with `Retry-After` when it is worth trying again (`app/errors.py`).
- **Warming up** (`app/services/inference_warmup.py`). The respondent page's
  preflight (`validate_interview_params`), `create_interview` and the
  websocket ask the proxy's `POST /v1/availability` in the background when
  the interview runs on the self-hosted model, so the boot overlaps the
  consent. At most once per 30 seconds per process; it is not a request
  served, so it keeps no instance from being stopped as idle.
  `[services.inference] warm_up = false` switches it off; tests do
  (`tests/conftest.py`).

### Test-only models and speech

**Respondents' answers only go where the deployment says they may.** `[llm]`
splits the models into `models` (usable everywhere) and `test_only_models`
(drafts and test interviews only); a model in neither counts as test only, so
adding one forces a choice. `available_models` is their union, read-only --
the old key in a config fails validation rather than being ignored.
`[services.speech] test_only` (default `true`) does the same for STT/TTS,
which only run with the project's `with_audio`. `default_model` may be test
only.

`app/distribution.py` decides what counts: every agent that runs on answers
(not `answering`, which only runs in simulations; `security` and `visual` only
when included), plus speech while `with_audio` is on.

- **Publishing** refuses a draft that uses one (`PublishError`,
  `cannot_publish`, with `test_only` mapping agent or `"speech"` to model).
  The versions status reports it for the draft (`test_only`) and for what is
  live (`published_test_only`).
- **Distributed interviews** are refused on a published version that uses one
  (`NotDistributableError`, 409, `not_distributable`), in `create_interview`
  and in the respondent page's preflight (`.../external_params/validate`).
  This is what catches versions published before the rule.
- **`/models`** returns `ModelOption`s with `test_only`, and `/instance`
  carries `speech_test_only`, so the dashboard can label them.
- `uv run python -m app.db.cli fix-distributed-models --to <model>
  [--disable-audio] [--dry-run]` moves published projects off test-only
  models: the published version in place. Drafts keep theirs, so tests stay
  on the hosted model; the command once rewrote drafts too, which moved every
  project's tests onto the local model and its capacity limits.
- Publishing can switch them in the same request (`switch_models_to` on
  `POST .../versions`): the draft's test-only agents move to that model, which
  counts towards the bump, then the draft is published. Drafts are expected to
  sit on hosted models while the local one is down; this is the deliberate
  step to the model respondents get.
- **Simulations compare models without touching the project.**
  `SynthesizeRequest.interviewer_models` starts one run per model, all drawing
  the same synthetic interviewees, and `TestRunTable.interviewer_model` puts
  every interview agent except `answering` and `visual` on it
  (`with_interviewer_model`, applied by the websocket). `GET
  .../tests/{id}/runs/compare?run_id=...` returns the runs' transcripts with
  each interviewee's persona, which the dashboard pairs on.

### Completion redirects

`ProjectTable.redirects` (`CompletionRedirects`, `app/types.py`) sends the
respondent of a **distributed** interview on when it ends -- a survey panel's
return links. It is keyed by `InterviewTable.end_reason`, which the library
records with `COMPLETED` (`InterviewEndReason`): `finished` goes to
`complete`, `condition` (a guide `END_INTERVIEW`, declined consent included)
to `screened`, and `security` nowhere, deliberately, until what each security
decision means for a panel is documented. Test interviews never redirect,
except those started from a shared test link minted with `redirect`
(`TestShareToken.redirect`, stored as `InterviewTable.redirects_on_completion`
because the redirect is resent on reconnect): for piloting a panel's return
links. They stay `manual_test`, and their link params are not validated.

- It lives on the project, not in `ContentColumns`, like `external_params`:
  distribution plumbing, so a fixed URL needs no republish and reaches
  running interviews.
- URLs are https with a fixed host; `{{ name }}` placeholders take the
  interview's external param values, URL-encoded, and only in the path, query
  and fragment. Those values come from the respondent's own link, so a
  placeholder in the host would be an open redirect.
- The websocket sends a backend-owned `RedirectFrame` (`type: "redirect"`)
  after the end frame, and again when a finished interview reconnects, so a
  reload of the end screen still leaves. It is not in the OpenAPI schema.
- Quota-full (an experiment whose arms reached their `target`) is not covered:
  it happens at experiment entry, before any interview exists.

### Webhooks and the partner API

Partners (a survey panel, a customer's own system) hear about a folder's
interviews by webhook and read them with an API key. Both are a contract
with outsiders: their models (`app/schemas/partner.py`, `webhooks.py`) only
ever gain fields, and `tests/snapshots/partner_openapi.json` makes any
change to the partner API a deliberate diff. Behind the `partner_api`
preview feature; until the dashboard manages them, keys and endpoints are
made with `app.db.cli` (`create-api-key`, `create-webhook`, ...).

- **Events come from one place.** `update_interview_status` is the only
  writer of interview status, and it queues deliveries in the same
  transaction (`WebhookRepository.enqueue`). A reconnect is `INACTIVE` then
  `ACTIVE` again, so only the first `ACTIVE` is `interview.started`
  (`started_at`); `interview.abandoned` comes from an idle sweep, not a
  write. `change_active_to_inactive` must keep bypassing it, or every
  restart reports every open interview.
- **Payloads say when, the API says what.** A delivery carries no message
  content, only the interview's metadata and links; the transcript needs a
  key with `transcripts:read`, which `interviews:read` alone does not
  grant. Keep both properties: they are what a DPA can promise.
- **A key reads one folder.** `ApiKeyChecker` (`app/dependencies.py`) turns
  a bearer key into an `ApiKeyContext`, and `PartnerRepository` is built
  with its folder, which every query filters on; an interview elsewhere is
  a 404 like one that does not exist. A new partner route reads through it,
  and `test_no_route_reads_another_folders_interviews` runs over every
  route. Partner routes live in their own app mounted at `/api/v1`
  (`app/api/partner/main.py`), so they are not in the dashboard's schema.
- **Sending** is a background task (`app/services/webhooks/dispatcher.py`):
  atomic claims with a lease, HMAC signatures, backoff, auto-disable after
  `auto_disable_after` failed deliveries, and an SSRF guard that resolves
  the host and connects to the address it checked.

### Folder collaborators join by invite

Adding someone to a folder never adds them directly. `POST
/folders/{id}/invites` stores a `collaboratorinvite` row and emails a link,
and only `POST /collaborator-invites/accept` with that link's token creates the
`collaborator` row. The inviter gets the same response and sees the same
pending row whether or not the email has an account. Before invites, an unknown
email answered 500, which let any folder editor find out who is a user. Do not
add a shortcut that adds existing users straight away: the collaborator list
would show the difference again. The recipient's email is the one place the
two cases differ (no account: request access first).

Accepting goes by the token in the link, not by matching the signed-in
account's email. The link is the proof, so an invite to a work address can be
accepted from a personal account. Signed-out visitors reach the accept page
through `/login?next=…` (the frontend's `loginNext`). These routes are not
rate limited.

### Changing an account's email

`PATCH /me/email` changes nothing. It stores an `EMAIL_CHANGE` verification
code carrying `new_email` and emails a link to the new address. It answers the
same whether or not another account has that address; a taken address is sent
nothing. `POST /confirm-email-change` (no session needed) makes the change,
marks the address verified, ends every other session except the confirming
browser's (`revoke_all_for_user(keep_family=…)`) and tells the old address.
Don't write `user.email` from a route without that link: sign-in codes and
password resets go to it, and an unverified address there let accounts take
addresses they didn't own.

The routes need `FolderEditor`, but what a caller may change is capped by
their own role on the folder (`actor_role`; a platform admin counts as an
admin). Nobody grants a role above their own, or invites, re-invites, revokes,
changes or removes anyone holding one (`role_above_own`, 403), so only admins
touch admins. A folder always keeps an admin (`last_admin`, 409). The checks
live in `ProjectRepository`, so pass the caller's role from any new route that
changes collaborators.

### Repository Session Management

Never create new sessions within repository methods. Always use `self.session`:

```python
class MyRepository(BaseRepository):
    def get_item(self, item_id: UUID) -> Item:
        # Good: uses shared session
        return self.session.get(Item, item_id)

        # Bad: creates new session (breaks transactions)
        # with Session(engine) as session:
        #     return session.get(Item, item_id)
```

### WebSocket Message Flow

Messages are automatically queued for embedding:

```python
# In WebsocketMessageHandler.send_data()
await self.message_queue.put(
    EmbedTask(
        message_id=message.id,
        content=message.content,
        priority=0,  # AI message
        retry_count=0,
    )
)
```

## Known Issues & TODOs

- The content rooms (`app/collab/rooms.py`) are per-process: with more than
  one worker, two rooms for one project and part would save over each other. Relay them
  (Redis pub/sub) before adding workers.
- The interview session registry is per-process, so ending sessions on delete
  and `claim`'s takeover only work within one worker; see
  `InterviewSessionManager` for what degrades with several.
- Rate limit counters (`app/ratelimit.py`) are per-process, so with more
  than one worker a caller gets up to that many times each limit. Move them
  to a shared store with the rooms.
- The test suite (`uv run pytest`) covers specific behaviour rather than every
  endpoint: each module builds its own in-memory SQLite database or none, with
  no shared fixtures beyond the throwaway secrets in `tests/conftest.py`. The
  `ainterviewer` library has its own suite under `../lib/tests`.
- OpenAPI SDK generation pattern needs full implementation (see the TODO at the top of `app/main.py`)
- `create_interview` falls back to the project's default language when a
  respondent requests one the project does not offer, instead of
  surfacing the choice (see the `FIXME` in `app/api/interview.py`)

## Branching & Merging

History on `main` is linear: no merge commits.

- Smaller fixes and self-contained features, a commit that stands on its own,
  may be committed straight to `main`. So does the release commit
  `just publish` makes.
- Anything larger, or spread over several commits, goes on a branch
  (`feat/…`, `fix/…`, `refactor/…`).
- To land a branch, rebase onto `main` and fast-forward:
  `git rebase main <branch> && git switch main && git merge --ff-only <branch>`.
  Several branches land one after another, each rebased onto the result of
  the last.
- Run the checks again after a rebase that touched the same files as `main`;
  a clean rebase is not proof the two changes compose.
- On GitHub, PRs merge by rebase or squash; merge commits are disabled.
- Clones should set `git config pull.rebase true` and
  `git config merge.ff only`, so a stray `git pull` or `git merge` cannot
  create a merge commit.

### Work on a branch in its own worktree

Start a branch in a git worktree, not by switching branches in the main
checkout. Several features can then be in progress at once, each with its own
working tree, and moving between them is a `cd`, not a stash. It also keeps
out of the way of anyone (or any agent session) working in another checkout:
before you edit, check `git status` in the checkout you're about to touch, and
if it holds someone else's uncommitted work, start a worktree instead of
editing beside it.

Worktrees live outside the repos, under `stack/.worktrees/<topic>/`, with
one directory per repo named as the repo, all on the same branch name. The
same practice is written up in every repo of the stack that has an AGENTS.md.

```bash
# From the backend's main checkout:
git worktree add -b refactor/env-only-secrets \
  ../.worktrees/env-secrets/backend main
# A change that spans repos: the same branch in each, side by side.
git -C ../lib worktree add -b refactor/env-only-secrets \
  ../.worktrees/env-secrets/lib main
```

- **Sibling layout matters.** Paths between repos (`../lib` in the commented
  `[tool.uv.sources]` line) resolve inside the same topic directory, so the
  worktrees of one change see each other.
- **A worktree starts with tracked files only.** There is no `.venv`,
  `config.toml`, `.env` or `storage/`. Run `uv sync` in it for its own venv,
  or borrow the main checkout's
  (`../../../backend/.venv/bin/python -m pytest`). Tests need neither config
  file (`tests/conftest.py` seeds what they need); to run the app, copy them
  from `config.example.toml` and `.env.example`.
- **Running the app needs a database of its own.** The SQLite file is
  `storage/db.sqlite`, relative to where the app starts (`db_path`), and
  `storage/` is untracked, so a worktree's app fails at startup with
  `unable to open database file`. Give it a copy of the main checkout's:
  `mkdir -p storage && sqlite3 ../../../backend/storage/db.sqlite
  ".backup storage/db.sqlite"`. Use `.backup`, not `cp`: the dev database
  runs in WAL mode, and a plain copy of a live one can miss what is still in
  `db.sqlite-wal`. A copy, not a symlink: a change's migrations, and
  whatever is clicked through while trying it, then stay out of the main
  checkout's data. Only the database is needed; uploaded files and exports
  elsewhere in `storage/` can be left behind.
- **Testing against unreleased lib changes** without touching the pin or a
  venv: put the lib worktree first on the path,
  `PYTHONPATH=../lib/src ../../../backend/.venv/bin/python -m pytest`, and
  pass `--extra-search-path ../lib/src` to `ty check`.
- **Landing.** `main` stays checked out in the main checkout, and git does not
  let two worktrees check out the same branch, so rebase in the worktree
  (`git rebase main`), then fast-forward from the main checkout
  (`git merge --ff-only <branch>`).
- **Cleaning up.** Once it has landed:
  `git worktree remove ../.worktrees/<topic>/<repo>` from the main checkout,
  then `git branch -d <branch>`. `git worktree list` shows what is open;
  `git worktree prune` forgets a worktree whose directory was deleted by hand.

## Release Process

```bash
# Bump version (patch/minor/major); chains into `just publish`
just bump patch  # or minor, major
```

`just bump` runs `prek` over the tree and bumps the version in
`pyproject.toml`. `just publish` then syncs `uv.lock`, prepends this release's
section to `CHANGELOG.md` via `git-cliff`, commits as `chore(release): vX.Y.Z`,
tags, and pushes with `--follow-tags`.

`just install-hooks` installs this clone's pre-commit and commit-msg hooks.

## Environment Variables

Required secrets (set in `.env` or environment):

```bash
# JWT Authentication
APP_SECRET__JWT_SECRET_KEY=your-secret-key

# Session Management
APP_SECRET__SESSION_SECRET_KEY=your-session-key

# Email Service: required once [services.email] is configured
APP_SECRET__SMTP_PASSWORD=your-smtp-password
```

See `.env.example` for the model providers' keys.

## Package Manager: uv

This project uses `uv` (fast Python package installer/resolver):

- Always use `uv run` to execute commands with project dependencies
- `uv sync` installs/updates all dependencies from `uv.lock`
- `uv add <package>` to add new dependencies
- `uv version --bump <type>` for version management
