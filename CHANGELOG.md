# Changelog

Generated from [Conventional Commits](https://www.conventionalcommits.org) by
[git-cliff](https://git-cliff.org). Releases older than the earliest entry below
predate this changelog — see `git log` for their history.

## [0.11.10] - 2026-12-18

### Internal

- (deps) Bump ainterviewer to v0.9.11

## [0.11.9] - 2026-12-18

### Bug Fixes

- (websockets) Refuse handshakes from other sites' pages

### Preview

- [report] (analysis) Add analysis samples
- [report] (analysis) Count every analysis view over a sample
- [report] (analysis) Count Explore's status within the sample, and describe samples
- [report] (analysis) List the interviews a sample leaves out
- [report] (analysis) Let a sample select the interviews from before versions

### Internal

- (analysis) Spell the interview-column conditions once
- Describe what the interview cookie is for now
- (deps) Bump ainterviewer to v0.9.10

## [0.11.8] - 2026-12-16

### Preview

- [codebook] (analysis) Serialise UMAP fits so concurrent clusterings cannot crash the worker

### Internal

- (seed) Give seeded messages the ids of their questions
- (seed) Let seeded interviews start, and come in over days

## [0.11.7] - 2026-12-16

### Bug Fixes

- (distribution) Stop inactive projects from taking new interviews
- (projects) Start a copy of an inactive project as active
- (experiments) Stop sending respondents to a project that cannot take them

### Preview

- [participants] Send no emails while their links would not open

## [0.11.6] - 2026-12-15

### Internal

- (deps) Bump ainterviewer to v0.9.9
- (logs) Log in the shared format, with request durations
- (logs) Log one line per interview turn
- (logs) Log the respondent's side of a turn, in the access columns

## [0.11.5] - 2026-12-15

### Internal

- (seed) Name the collaborator's login and print it after seeding
- (deps) Bump ainterviewer to v0.9.8

## [0.11.4] - 2026-12-15

### Internal

- (deps) Bump ainterviewer to v0.9.7

## [0.11.3] - 2026-12-14

### Features

- (interview) Record pastes, copies and page leaves while respondents answer

### Internal

- (deps) Bump ainterviewer to v0.9.6

## [0.11.2] - 2026-12-12

### Internal

- (analysis) Move the cohort and histogram helpers to services/analysis
- (analysis) Move the monitoring statistics to services/analysis
- (analysis) Move the report's distributions to services/analysis
- (analysis) Move explore's filters, facets and cards to services/analysis
- (embeddings) Scan the same interview scope that browsing does
- (analysis) Drop the filtered-message context options nothing passes
- Say where the analysis computation lives now

## [0.11.1] - 2026-12-08

### Performance

- (collab) Stop a closing editor room from pausing interviews

### Internal

- Freeze what collection imported
- Hash passwords at bcrypt's minimum cost
- Run the suite on four workers with pytest-xdist
- Import sklearn and WeasyPrint where they are used
- (interviews) Read an interview without its transcript, not noload
- (report) Ask for distinct languages with select().distinct()
- Give each account its own client, not per-request cookies
- Copy each test's schema from one built per process
- Stop pytest offering to collect the app's Test* classes
- (collab) Leave a closed room to the garbage collector
- (deps) Bump ainterviewer to v0.9.5

## [0.11.0] - 2026-12-08

### Features

- (survey) Name "Other" in transcripts as the item does

### Preview

- [partner_api] (partner-api) Register partner API preview feature
- [partner_api] (webhooks) Add webhook endpoint and delivery tables
- [partner_api] (webhooks) Enqueue interview events on status changes
- [partner_api] (webhooks) Send queued deliveries with a background dispatcher
- [partner_api] (partner-api) Add folder-scoped API keys
- [partner_api] (partner-api) Serve a folder's interviews and transcripts at /api/v1
- [partner_api] (partner-api) List only the partner API's own error codes in its schema
- [partner_api] (partner-api) Let folder admins manage API keys and webhooks
- [partner_api] (partner-api) Default new API keys to 90 days

### Internal

- (api) Add an in-memory rate limiter for per-caller limits
- (exports) Read transcripts once for the exports and the partner API
- (api) Include the folder in a project's response
- (survey) Read what an answer chose from its survey item
- (webhooks) Point code comments at AGENTS.md, not a local plan
- Keep pointers to local plans out of the repository

## [0.10.51] - 2026-12-04

### Features

- (seed) Add four-way mutually exclusive condition branch
- (seed) Cover condition matching and action precedence

### Preview

- [interview_flow] (guide) Register interview flow preview feature

## [0.10.50] - 2026-12-04

### Features

- (projects) Accept a title when cloning a project

## [0.10.49] - 2026-12-03

### Features

- (simulations) Delete selected runs and their interviews
- (interviews) Export survey responses as one table
- (survey) Rank between a fewest and a most number of options

### Preview

- [codebook] (analysis) Filter by survey answers to the question, not its position
- [report] (analysis) Count report answers under the question they answered
- [codebook] (analysis) Match and label explore and coding by question, not position

### Internal

- (services) Organize interview synthesis and clarify speech naming
- Reorganize embeddings and media storage packages
- (db) Group search and SQLite connection setup into subpackages
- Drop the unused sqlite-vector extension
- (db) Fetch backups through the platform repo
- (deps) Bump ainterviewer to v0.9.1
- (db) Share question ids across pre-version interview guides
- (analysis) Pair survey answers with their questions in one place
- (db) Store each message's section and question id
- (analysis) Key questions by id, and positions only at the edges
- (deps) Bump ainterviewer to v0.9.3
- (db) Enforce foreign keys and use cascades for deletion

## [0.10.48] - 2026-11-29

### Internal

- Fetch the lib without a token now that it is public

## [0.10.47] - 2026-11-29

### Internal

- (deps) Bump ainterviewer to v0.9.0

## [0.10.46] - 2026-11-28

### Bug Fixes

- (interviews) Remember which suggested probe a probe was asked from
- (interview) Tell respondents at once when the model is starting

### Internal

- (seed) Add a demo account with a project of its own
- (deps) Bump ainterviewer to v0.8.15

## [0.10.45] - 2026-11-27

### Performance

- (boot) Set up, migrate and serve in one process

### Internal

- Point cliff.toml at the platform repo
- Point the manifest recipe at the platform repo
- (docker) Compile bytecode into the image

## [0.10.44] - 2026-11-27

### Features

- (admin) Give preview features out one by one

### Internal

- (deps) Bump ainterviewer to v0.8.13
- (db) Rename stored refusal tasks to contains_refusal

## [0.10.43] - 2026-11-26

### Internal

- (deps) Bump ainterviewer to v0.8.12

## [0.10.42] - 2026-11-25

### Features

- (projects) Copy a project from one of its versions

### Internal

- (deps) Bump ainterviewer to v0.8.11
- (images) Serve guide images by name
- (db) Remove the guide images stored in messages
- (seed) Add a concept-test project whose guide shows images

## [0.10.41] - 2026-11-25

### Features

- (consent) Attach PDFs to the consent

### Bug Fixes

- (uploads) Keep client file names from leaving their directory
- (storage) Delete interviews' recordings and images with them
- (interview) Tell a reconnecting respondent whose turn it is

### Internal

- (seed) Add Arabic and Swahili interview guides
- (seed) Add forks and nested conditions to the control-flow guide
- (seed) Let the control-flow role question take "Other"
- (api) Share the upload filename helpers in app/api/files.py
- Keep tests out of the developer's media storage
- (storage) Define the backend's media paths in the backend
- (storage) Define the interview media paths in the backend
- (deps) Bump ainterviewer to v0.8.9
- (deps) Bump ainterviewer to v0.8.10

## [0.10.40] - 2026-11-24

### Internal

- (deps) Bump ainterviewer to v0.8.8

## [0.10.39] - 2026-11-24

### Internal

- (deps) Bump ainterviewer to v0.8.7

## [0.10.38] - 2026-11-20

### Features

- (tests) Let shared test links follow completion redirects

## [0.10.37] - 2026-11-20

### Features

- (db) Rename platform versions to YYYY.MM-NN
- (releases) Validate platform_version as YYYY.MM-NN

## [0.10.36] - 2026-11-20

### Internal

- (seed) Add sample platform release history
- (deps) Bump ainterviewer to v0.8.6
- (just) Add pin-lib and lib-local recipes

## [0.10.35] - 2026-11-20

## [0.10.34] - 2026-11-20

### Features

- (dev) Add resettable development seed database
- (dev) Seed completed interview transcripts

### Bug Fixes

- (auth) Reject sessions after account deletion
- (auth) Answer /me with 401 when the session's user is gone

### Internal

- (dev) Reload the dev server after seeding
- (seed) Add mutually exclusive and negated question conditions
- (seed) Use stable resource UUIDs by default
- (deps) Bump ainterviewer to v0.8.5

## [0.10.33] - 2026-11-19

### Bug Fixes

- (collab) Save a part's first doc when it changes the column

### Internal

- (collab) Drop alternative phrasings from the guide doc
- (deps) Bump ainterviewer to v0.8.4

## [0.10.32] - 2026-11-19

### Features

- (setup) Save the guide and welcome page without what is unfinished

### Internal

- Note the database a worktree's app needs

## [0.10.31] - 2026-11-18

### Features

- (welcome) Let a welcome without the contact box have no email

### Bug Fixes

- (guide) Refuse to save a guide with a question that has no text
- (content) Serve the setup editors the doc being edited

## [0.10.30] - 2026-11-18

### Internal

- (admin) Log why the EC2 manager refused a proxied request

## [0.10.29] - 2026-11-18

### Features

- (admin) Let invitations without an expiry never expire
- (conditions) Let a question carry several conditions
- (interviews) Send each timed message once, and as a modal when asked

### Bug Fixes

- (db) Leave drafts alone in fix-distributed-models

### Preview

- [explore] Lay out UMAP clusters with the current optimizer

### Internal

- (deps) Hash passwords with bcrypt directly, dropping passlib

## [0.10.28] - 2026-11-17

### Breaking Changes

- (settings) Rename APP_SERVICE__EMAIL__SENDER__PASSWORD to
APP_SECRET__SMTP_PASSWORD and drop APP_SERVICE__EMAIL__RECIPIENT__PASSWORD.
A config.toml holding a secret or a table key nothing reads now fails
startup. Bumps ainterviewer to v0.7.14, the release that adds ConfigSettings;
neither change works without the other.

### Features

- (simulations) Compare interviewer models
- (publish) Keep respondents' answers off test-only models
- (tests) Let anyone with a shared link try a project's draft

### Bug Fixes

- (content) Refuse text in a language the project does not offer
- (settings) Stop .env lines landing in [services], and print no values

### Internal

- (deps) Bump ainterviewer to v0.7.13
- Work on each branch in its own worktree
- (settings) Keep secrets out of config.toml [**breaking**]
- (deps) Bump ainterviewer to v0.7.15
- (docker) Keep the dev dependency group out of the image

## [0.10.27] - 2026-11-17

### Features

- (interviews) Return the guide version each interview ran in the list
- (interviews) Filter interviews by guide version
- (survey) Support list and ranking questions

### Bug Fixes

- (auth) Close analysis, interview data and publishing to demo accounts
- (explore) Show a Likert grid's ratings rather than its JSON

### Internal

- (ws) Move replay_history next to the interview websocket
- (deps) Bump ainterviewer to v0.7.12
- (export) Describe any structured survey answer, not just a grid's

## [0.10.26] - 2026-11-14

### Bug Fixes

- (assistance) Keep a separate conversation in each project
- (assistance) Let the assistant explain a generation that failed

### Performance

- (assistance) Show the assistant the guide without its settings

### Internal

- (deps) Update lib

## [0.10.25] - 2026-11-14

### Features

- (assistance) Write generated sections and questions in the guide's language
- (assistance) Flag questions in the guide's introduction and outro

### Bug Fixes

- (assistance) Open a chat session only to its owner in its project
- (assistance) Keep a turn that fails or is abandoned, and pick sections by id
- (guide) Generate sections and questions in the language being edited

### Internal

- (deps) Bump pydantic-ai-slim to 2.68
- (deps) Update lib

## [0.10.24] - 2026-11-13

### Internal

- (deps) Update lib

## [0.10.23] - 2026-11-13

### Features

- (guide) Send guide errors with the question they are in
- (guide) Mark history versions that hold the same content as the draft

### Bug Fixes

- (guide) Name questions in condition order errors as the editor numbers them

### Preview

- [participants] Download email attachments

### Internal

- (deps) Update lib

## [0.10.22] - 2026-11-12

### Internal

- (deps) Update lib

## [0.10.21] - 2026-11-11

### Features

- (interviews) Redirect respondents when an interview ends

### Internal

- (settings) Default the assistant and translation to OpenRouter
- Describe completion redirects
- (deps) Upgrade dependencies and ainterviewer to v0.7.6

## [0.10.20] - 2026-11-10

### Features

- (versions) Serve the draft's content to compare versions against

## [0.10.19] - 2026-11-10

### Features

- (survey) Support Likert grid questions
- (interview) Replay survey questions with their items and answers

### Bug Fixes

- (survey) Keep a checkbox option that contains a comma whole
- (export) Show a Likert grid's ratings in the message table

### Preview

- [report] Break a Likert grid down by row

### Internal

- Update lib

## [0.10.18] - 2026-11-05

### Features

- (tests) Start a manual test part-way through the guide

## [0.10.17] - 2026-11-05

### Internal

- (account) Give the access request tests their own admin inbox

## [0.10.16] - 2026-11-05

### Features

- (folders) Invite collaborators by email, and let them leave

### Bug Fixes

- (account) Confirm a new email address before switching to it
- (account) Treat email addresses the same in any casing
- (account) Stop sign-up revealing which emails have accounts
- (folders) Keep invite emails from carrying the inviter's own text
- (account) Stop access requests revealing who has already asked

### Internal

- Allow small self-contained commits straight to main

## [0.10.15] - 2026-11-05

### Bug Fixes

- (reports) Let demo users mark read and review their projects' reports

## [0.10.14] - 2026-11-04

### Internal

- Update lib

## [0.10.13] - 2026-10-28

### Internal

- (assistance) Configure the guide assistant's model, built on first use
- (translation) Configure the translation model

## [0.10.12] - 2026-10-28

### Breaking Changes

- (settings) App.public_url and app.contact_email must be set when
app_env is production or staging; the backend refuses to start without
them rather than mail out localhost links or a placeholder address.

### Features

- Add generate_names utility script

### Internal

- Document commit types and the Preview: trailer
- Rename CLAUDE.md to AGENTS.md
- (settings) Take deployment addresses from config [**breaking**]
- (db) Migrate the database the app is configured to use
- (db) Create the database on first start
- (just) Remove recipes for a module that no longer exists

## [0.10.11] - 2026-10-27

### Features

- (participants) Page, sort and filter the participant list on the server
- (experiments) Assign respondents on the backend, with balancing and quotas
- (experiments) Edit an experiment's settings
- (interview) Replay a waiting question with its can_skip

### Bug Fixes

- (participants) Scope single-participant routes to their project
- (experiments) Require editor role on linked projects and own the QR
- (report) Count condition evaluations under their correct name

### Internal

- Update lib

## [0.10.10] - 2026-10-26

### Features

- (invitations) Count the accounts registered through each invitation

## [0.10.9] - 2026-10-23

### Bug Fixes

- (auth) Tolerate concurrent refreshes, remember sessions past the browser, enforce account expiry

### Internal

- Update any-llm-sdk

## [0.10.8] - 2026-10-23

### Features

- (api) Tell a spent email link apart with email_link_invalid
- (api) Declare file downloads as binary

## [0.10.7] - 2026-10-22

### Internal

- (api) Add note to comment
- (auth) Don't run the lifespan for the exit route test
- Point the app's database at a temp dir for the whole suite

## [0.10.6] - 2026-10-22

### Features

- (api) Tell an unsaved guide section apart with section_not_found

## [0.10.5] - 2026-10-22

### Breaking Changes

- (projects) ProjectPublic no longer has a tests field.
- (api) Checks a route makes itself are 400, not 422, which is
left to FastAPI's validation errors. Registration's invite errors are 400
with invite_required/invite_invalid/invite_expired rather than 406, a
duplicate access request is 409 with `detail` rather than `details`, a
keyword query error is a flat body with `position`, and the preview-feature
403 carries code preview_features_required instead of it as the detail.
- (auth) The sentence is `message`, not `detail`, which is
now only ever an error's.
- (api) The schema, and so the client type, is renamed.

### Features

- (api) Answer every error with an ApiError body [**breaking**]
- (auth) Type the auth routes' success bodies [**breaking**]
- (api) Declare response types on routes that returned untyped bodies

### Bug Fixes

- (auth) Keep a single-use invite when registration fails
- (tests) Refuse a shuffled-AI run without a model before starting it
- (api) Stop extra models overwriting the components FastAPI generated

### Performance

- (projects) Stop sending every test setup with each project [**breaking**]

### Internal

- (api) Rename UploadParticipantsResponse to ParticipantUploadResponse [**breaking**]
- (api) Point the error comments at add_error_handlers

## [0.10.4] - 2026-10-22

### Breaking Changes

- (analysis) The query parameter skip is now offset.

### Bug Fixes

- (schemas) Drop ProjectBase's odd config, read the default model per setup
- (analysis) Page the coding page's messages in a fixed order [**breaking**]

### Internal

- (api) Share the report and analysis query models, type from_hit
- (types) Keep app/db/types.py to column types, enums in app/types.py

## [0.10.3] - 2026-10-22

### Breaking Changes

- (schemas) OpenAPI schema names change (operation ids do not), so the
frontend SDK has to be regenerated and the types it names updated:
CodeBase -> CodeInput, CodebookPut -> CodebookReplace, CodingsForMessages ->
CodingLookupRequest, ContentVersionSummary -> ContentVersionSummaryPublic,
CreateInterviewRequest -> InterviewCreate, CreateProjectRequest ->
ProjectCreate, ExternalParamsRequest -> ExternalParamsReplace,
InterviewFilters -> InterviewFilterParams, InterviewResumeLinkCreated ->
InterviewResumeLinkResponse, InterviewResumeRedeemed ->
InterviewResumeResponse, LoginData -> LoginRequest, ParticipantEmailAttachment
-> ParticipantEmailAttachmentPublic, ProjectFolder{Create,Edit,Public,
WithProjects} -> Folder{Create,Update,Public,WithProjectsPublic},
SaveVersionRequest -> ContentVersionCreate, UserAdmin -> UserAdminPublic,
UserCreateRequest -> RegisterRequest.

### Internal

- (models) Replace the UNSET sentinel with pydantic's MISSING, drop dead models
- (schemas) Move the API's pydantic models into app/schemas by domain
- (api) Take query parameters as FastAPI parameter models
- (schemas) Name the API schemas by one convention [**breaking**]
- Collapse short imports the schema move left wrapped

## [0.10.2] - 2026-10-22

### Bug Fixes

- (assistance) Replay every part of a turn, and test the stream offline

### Internal

- (deps) Bump fastapi, sqlalchemy 2.1, polars 2, pydantic-ai 2
- (deps) Bump the ruff pre-commit hook to v0.17.1
- Bump lib dep

## [0.10.1] - 2026-10-22

### Internal

- Pin lib to released v0.7.0

## [0.10.0] - 2026-10-22

### Features

- Add safety-agent handling
- Add message reporting functionality
- Add reported messages notifications
- Add user facing report queues
- Flag safety-check interventions for review
- Record daily user activity and serve admin overview stats
- Flag safety interventions in manual tests for the project only
- Per-user demo limits
- Archive folders and projects
- (explore) Filter the turn unit to main-question answers
- (projects) Encode the link's query params in the project QR code
- (invitations) Readable aliases that replace special registration tokens

### Bug Fixes

- Record activity on role-gated routes and retry failed writes
- Leave last_login empty until a first login, seed activity from last_active
- Start the all-time admin stats on a Monday
- Pass QR output path by keyword, not as the embedded icon

### Internal

- Chain the report migration after the safety-agent ones
- Clean up gitignore
- Chain the user activity migration after the safety-flag ones
- Pin ainterviewer to the security check retry fix

## [0.9.1] - 2026-10-16

### Bug Fixes

- Keep concurrent writes to the content from undoing each other

## [0.9.0] - 2026-10-15

### Features

- A revision per part of the content
- Co-edit the guide over a Yjs document
- Co-edit the consent and welcome pages live
- Refuse stale saves of a test setup

### Bug Fixes

- Match a guide's list entries by content, not position
- Key fixed answers by question id

### Internal

- (deps) Ainterviewer v0.6.1

## [0.8.1] - 2026-10-14

### Features

- Languages in progress

### Bug Fixes

- Never move a model to another provider unasked
- Give the migrated first version no label

## [0.8.0] - 2026-10-14

### Breaking Changes

- The dashboard reads and writes the guide, consent,
welcome and agents at the project level (GET/PUT /projects/{id}/guide,
/consent, /welcome; GET/POST /projects/{id}/agents) in their localized
form. POST /projects/{id}/{lang}/guide, /{lang}/agents and
/guide/consent|welcome/{language} are gone; the welcome video uploads
through POST /projects/{id}/welcome/video; question generation takes a
section_id. POST /projects/{id}/{lang}/translate fills in a language's
missing text.
- Content saves need If-Match; projects must be published
before respondents can start interviews (migration 1a7c2e94b5d3 publishes
every existing project as 1.0.0).

### Features

- One multilingual content row per project [**breaking**]
- Versions of project content, publishing and revision checks [**breaking**]

### Bug Fixes

- Render the probing prompt preview again
- Rename the gpt-oss-120b model to openai/gpt-oss-120b

### Internal

- Move migration tests to the local-only tests/migrations
- Keep the live trigger clock tests apart from their migration test

## [0.7.0] - 2026-10-14

### Breaking Changes

- (guide) Conditions in the guide API carry `question_index` and a
required `question_id` instead of `section` and `question`.

### Features

- (interviews) Bulk delete and export by list filters
- (analysis) Let demo users comment and code
- (interviews) Export as CSV, Excel, Word or PDF, one file or a ZIP
- (guide) Stable ids on guide sections and questions [**breaking**]

### Bug Fixes

- (db) Read datetimes back aware and honour offsets on the way in

### Internal

- (deps) Bump ainterviewer to v0.5.0

## [0.6.7] - 2026-10-13

### Internal

- Seed an OpenAI key so the full router imports in CI

## [0.6.6] - 2026-10-13

### Features

- (releases) Serve preview highlights only to preview users

### Internal

- Route preview and graduation trailers in the changelog

## [0.6.5] - 2026-10-13

### Features

- Improved embedding batching
- (synthesize) Limit demo users' synthetic interviews per user
- (auth) Add password reset via emailed magic link
- (auth) Enforce preview features on the API
- (db) Enforce foreign keys by default
- (codebook) Carry merges in the codebook save
- (embed) Add a live flag to stop embedding during interviews

### Bug Fixes

- (export) Infer the messages dataframe schema from every row
- (migrations) Keep the testrun triggers through the started_by migration
- (migrations) Let alembic own the touch-last_updated triggers
- (participants) Return 404 for opt-out links that match nobody
- (websockets) End live sessions before deleting their interviews
- (interviews) Refuse stale test-run, participant and interview ids
- (interviews) End the session when a write hits a deleted interview
- (synthesize) Scope test-setup routes to the project in their path
- (db) Stamp trigger-bumped last_updated with the app clock
- (migrations) Register app_now on alembic's engine
- (migrations) Stop the orphan sweep deleting children of live parents
- (ws) Run AI interviews in the interview's own language

### Performance

- (db) Index every foreign-key column

### Internal

- Update just backup-db recipe to use sudo when running backup script on remote
- (migrations) Merge the release/0.4.x hotfix migrations into main
- (release) Let only the final-release rule set latest
- (migrations) Name e5f2a91c4d80 as the cause of the lost testrun triggers
- (users) Rename with_demo_features to with_preview_features
- Keep main linear with rebase and fast-forward merges
- (settings) Correct the database env-var prefix and Postgres notes
- (migrations) Delete foreign-key orphans again
- (settings) Regenerate config.schema.json
- Record the per-process session registry and last_updated clocks
- (just) Disable two-factor on fetched database copies
## [0.6.4] - 2026-09-22

### Internal

- Update db justfile recipes to match new ENV structure
- Fix service settings default values
## [0.6.3] - 2026-09-22

### Internal

- Remove old dead translations module
- Publish a staging tag on every release
- Preview a feature branch on staging
- Reenable pytest in release wf and run on pull requests
- Better release version detection in wf
- Bump lib version
## [0.6.2] - 2026-09-17

### Features

- Implement better code exploration integration
- Add similarity search based on coded turns
## [0.6.1] - 2026-09-16

### Features

- Improve duration trimming for interviews by capping answer gaps to 5min
## [0.6.0] - 2026-09-16

### Features

- Switch from old annotations to new codebook analytical framework
## [0.5.8] - 2026-09-14

### Features

- Implement shared interview filtering for report, and add deduplicate_by_pid argument

### Internal

- Move interview filtering to standalone module
## [0.5.7] - 2026-09-14

### Internal

- Bump lib version
## [0.5.6] - 2026-09-14

### Features

- Add condition carrier counts to report
## [0.5.5] - 2026-09-11

### Internal

- Move relabel resumed survey answers from scripts to alemibc migration
## [0.5.4] - 2026-09-11

### Internal

- Bump lib version
## [0.5.3] - 2026-09-11

### Internal

- (scripts) Relabel survey answers stored as free text
## [0.5.2] - 2026-09-11

### Features

- Add groupby controls (interview/guide) and question filtering to all units
## [0.5.1] - 2026-09-10

### Features

- Improve embeddings service
- Add chunks for interview kinds
## [0.5.0] - 2026-09-10

### Features

- Add report endpoint
- Let comments be author specific and implement comment replies
- Add comment authorship and permissions
- (report) Add conditions to report payload
- (monitoring) Change characters to log scale and duration from seconds -> minutes
- Add embedding components
- Implement new and better any-llm exception handling
- Improved embedding chunk turn identification and grouping
- Add umap embeddings and add language information to embedding chunks
- Improve language filtering for embeddings
- Implement pagination for embeddings endpoints
- Add question filtering for data exploration
- Add browsing with keywords
- Improve keyword search match
- Streamline transcript payloads
- Add survey filtering for embeddings
- Add order and filtering to browsing endpoints
- Add sections as embedding kind

### Bug Fixes

- Cascade delete annotations when interviews are deleted
- (build) Commit only release files in publish recipe
- Update a users last_active status on token refresh
- Better timeout handling for embedding client
- Harden language type across api
- Don't cast synthetic messages to ReceivedData before sumbission
- Harden API authorization for annotations

### Internal

- Move histogram utility tools from monitor.py to shared histogram.py module
- Bump ruff pre-commit
- Update dev dependencies
- Filter unnecessary umap warning
- Refine db backup commands
- Bump lib version

## [0.6.4] - 2026-09-22

### Internal

- Update db justfile recipes to match new ENV structure
- Fix service settings default values

## [0.6.3] - 2026-09-22

### Internal

- Remove old dead translations module
- Publish a staging tag on every release
- Preview a feature branch on staging
- Reenable pytest in release wf and run on pull requests
- Better release version detection in wf
- Bump lib version

## [0.6.2] - 2026-09-17

### Features

- Implement better code exploration integration
- Add similarity search based on coded turns

## [0.6.1] - 2026-09-16

### Features

- Improve duration trimming for interviews by capping answer gaps to 5min

## [0.6.0] - 2026-09-16

### Features

- Switch from old annotations to new codebook analytical framework

## [0.5.8] - 2026-09-14

### Features

- Implement shared interview filtering for report, and add deduplicate_by_pid argument

### Internal

- Move interview filtering to standalone module

## [0.5.7] - 2026-09-14

### Internal

- Bump lib version

## [0.5.6] - 2026-09-14

### Features

- Add condition carrier counts to report

## [0.5.5] - 2026-09-11

### Internal

- Move relabel resumed survey answers from scripts to alemibc migration

## [0.5.4] - 2026-09-11

### Internal

- Bump lib version

## [0.5.3] - 2026-09-11

### Internal

- (scripts) Relabel survey answers stored as free text

## [0.5.2] - 2026-09-11

### Features

- Add groupby controls (interview/guide) and question filtering to all units

## [0.5.1] - 2026-09-10

### Features

- Improve embeddings service
- Add chunks for interview kinds

## [0.5.0] - 2026-09-10

### Features

- Add report endpoint
- Let comments be author specific and implement comment replies
- Add comment authorship and permissions
- (report) Add conditions to report payload
- (monitoring) Change characters to log scale and duration from seconds -> minutes
- Add embedding components
- Implement new and better any-llm exception handling
- Improved embedding chunk turn identification and grouping
- Add umap embeddings and add language information to embedding chunks
- Improve language filtering for embeddings
- Implement pagination for embeddings endpoints
- Add question filtering for data exploration
- Add browsing with keywords
- Improve keyword search match
- Streamline transcript payloads
- Add survey filtering for embeddings
- Add order and filtering to browsing endpoints
- Add sections as embedding kind

### Bug Fixes

- Cascade delete annotations when interviews are deleted
- (build) Commit only release files in publish recipe
- Update a users last_active status on token refresh
- Better timeout handling for embedding client
- Harden language type across api
- Don't cast synthetic messages to ReceivedData before sumbission
- Harden API authorization for annotations

### Internal

- Move histogram utility tools from monitor.py to shared histogram.py module
- Bump ruff pre-commit
- Update dev dependencies
- Filter unnecessary umap warning
- Refine db backup commands
- Bump lib version

## [0.4.36] - 2026-08-27

### Features

- Add participant deduplication to monitor stats
- Add Participation Rate and Language Distribution to monitoring payload

### Internal

- (release) Add tag guard to docker release step
- Move tts/stt components into audio services

## [0.4.35] - 2026-08-26

### Internal

- Fix broken url in readme

## [0.4.34] - 2026-08-26

### Features

- (email) Implement template substitution in email subject line
- Add pid to InterviewSummaryPublic
- Add resumeable respondent links
- Improve dropout monitoring with full section/question range and guide content

### Bug Fixes

- Harden interview auth and remove unused and redundant guest scope

## [0.4.33] - 2026-08-26

### Features

- Better email template validation

## [0.4.32] - 2026-08-25

### Features

- (interviews) Filter, search and facet the interview list server-side

### Internal

- Add citation information

## [0.4.31] - 2026-08-21

### Features

- Update InterviewTable.last_updated on message insert

### Bug Fixes

- Sort interviews based on completed status correctly
- Sorting by last_updated on InterviewTable now correctly falls back to created_at when it is not set
- Auth session cookie for interviews now survives browser close. And an invalid/outdated auth now also displays a proper message before restarting.
- Better error handling for interview loop
- Move sqlite pragmas to engine
- When deleting an interview, also delete messages, tasks, interviewees
- Add cascade on testrun and experiment_project foreign keys
- Invitation.access_request_id on delete set null and remove cascade="all, delete-orphan"

### Internal

- (interview) Remove dead create argument for get_interview
- Remove outdated comment
- Bump lib version
- Improve alembic env with logger and better target url handling
- Remove orphaned table rows
- Move message loadin for interviews to improve speed

## [0.4.30] - 2026-08-20

### Bug Fixes

- (security) Harden file upload and file serving

## [0.4.29] - 2026-08-20

### Bug Fixes

- Add project storage helpers to manage storage such as email attachments and project deletion

## [0.4.28] - 2026-08-20

### Bug Fixes

- Interview creation external params should only be validated for DISTRIBUTED interviews

## [0.4.27] - 2026-08-20

### Features

- Add new validate_interview_params public api endpoint so we can gate the interview before any content is shown to the user

## [0.4.26] - 2026-08-20

### Internal

- Bump lib

## [0.4.25] - 2026-08-19

### Internal

- Bump lib

## [0.4.24] - 2026-08-19

### Bug Fixes

- Strip blank particinapts from uploads

## [0.4.23] - 2026-08-19

### Internal

- Remove unused analysis dependencies

## [0.4.22] - 2026-08-19

### Internal

- Update dependencies

## [0.4.21] - 2026-08-19

### Bug Fixes

- Improved prompt version overwriting based on lib content
- (api) Return 404 instead of 500 for a missing localization

### Internal

- Move project default language from config to project localization table column
- Update CLAUDE.md

## [0.4.20] - 2026-08-14

### Internal

- Bump lib version

## [0.4.19] - 2026-08-14

### Internal

- Bump lib version

## [0.4.18] - 2026-08-13

### Features

- (monitoring) Histogram ends now follow ranges that read as "round"

## [0.4.17] - 2026-08-13

### Features

- (db-optimization) Optimized db tables and calls to improve loading speed for heavy monitoring reads.

### Internal

- Add seed-release just command

## [0.4.16] - 2026-08-13

### Features

- (export) Exporting an interview now also exports external params

## [0.4.15] - 2026-08-12

### Features

- Add manifest release highlight

## [0.4.14] - 2026-08-12

### Features

- Update manifest to hold release notes and change range

## [0.4.13] - 2026-08-12

### Features

- (projects) Let a project be moved from one folder to another

### Bug Fixes

- (lint) Change models type from list to Sequence

### Internal

- (api) Use the custom patched openapi.json file as the one served by the api
- Update openapi.json file
- (justfile) Remove static openapi spec command and output file
- (justfile) Lint
- Implement cliff and release note strategy
