"""The domain's enums and value types, shared by the tables, the schemas
and the services. SQLAlchemy column types are in `app.db.types`."""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Annotated, Any, Literal, NotRequired, TypedDict
from urllib.parse import quote, urlsplit

from fastapi import WebSocket
from pydantic import AfterValidator, BaseModel, BeforeValidator, Field, model_validator

from ainterviewer.interfaces import SecurityOverride
from ainterviewer.interview_guides import GuideError, LocalizedText
from ainterviewer.interview_guides.types import SecurityAction
from ainterviewer.types import InterviewEndReason, LanguageCode


class Scope(StrEnum):
    ADMIN = "admin"
    USER = "user"
    DEMO = "demo"

    def includes(self, other: Scope) -> bool:
        """Check if this scope includes the permissions of another scope."""
        return other in _SCOPE_HIERARCHY[self]


_SCOPE_HIERARCHY: dict[Scope, set[Scope]] = {
    Scope.ADMIN: {Scope.ADMIN, Scope.USER, Scope.DEMO},
    Scope.USER: {Scope.USER, Scope.DEMO},
    Scope.DEMO: {Scope.DEMO},
}


class PreviewFeature(StrEnum):
    """An unfinished feature a user can be given early access to.

    A value is also the feature's `Preview:` / `Graduates:` commit trailer
    (see AGENTS.md), so one feature has one name across lib, backend and
    frontend. Graduating a feature removes its member along with its gates;
    the name may stay behind in user rows and tokens, which
    `PreviewFeatureList` ignores, so that needs no migration.
    """

    #: Participant management and emailing them.
    PARTICIPANTS = "participants"
    #: The codebook, coding and explore tabs of analysis.
    CODEBOOK = "codebook"
    #: The analysis report.
    REPORT = "report"
    #: Respondents answering by voice (`InterviewConfig.with_audio`).
    AUDIO = "audio"
    #: Choosing the probing strategies (`InterviewConfig.probing_strategy`).
    PROBING = "probing"
    #: The safety check (the security agent) in the agents setup.
    SAFETY = "safety"
    #: Inspecting the interview guide as an interactive flow diagram.
    INTERVIEW_FLOW = "interview_flow"
    #: Webhooks and API keys for a folder's partners: being told about
    #: interviews as they start and end, and fetching them with a key.
    PARTNER_API = "partner_api"


def _known_preview_features(value: Any) -> Any:
    # A feature that graduated is no longer a member, but its name stays in
    # whatever stored or signed it. Dropping it rather than refusing it keeps
    # those rows readable and those tokens valid.
    if not isinstance(value, list | tuple | set):
        return value
    known = {feature.value for feature in PreviewFeature}
    return sorted({item for item in value if isinstance(item, str) and item in known})


#: A user's preview features: known names only, deduplicated and sorted.
PreviewFeatureList = Annotated[
    list[PreviewFeature], BeforeValidator(_known_preview_features)
]


class CollaboratorRole(StrEnum):
    VIEWER = "viewer"
    ANNOTATOR = "annotator"
    EDITOR = "editor"
    ADMIN = "admin"

    def includes(self, other: CollaboratorRole) -> bool:
        """Check if this scope includes the permissions of another scope."""
        return other in _COLLABORATOR_HIERARCHY[self]


_COLLABORATOR_HIERARCHY: dict[CollaboratorRole, set[CollaboratorRole]] = {
    CollaboratorRole.ADMIN: {
        CollaboratorRole.ADMIN,
        CollaboratorRole.EDITOR,
        CollaboratorRole.ANNOTATOR,
        CollaboratorRole.VIEWER,
    },
    CollaboratorRole.EDITOR: {
        CollaboratorRole.EDITOR,
        CollaboratorRole.ANNOTATOR,
        CollaboratorRole.VIEWER,
    },
    CollaboratorRole.ANNOTATOR: {
        CollaboratorRole.ANNOTATOR,
        CollaboratorRole.VIEWER,
    },
    CollaboratorRole.VIEWER: {
        CollaboratorRole.VIEWER,
    },
}


class WebSocketUsers(TypedDict):
    user: NotRequired[WebSocket]
    interviewer: NotRequired[WebSocket]


class WebSocketConversation(TypedDict):
    message_count: int
    users: WebSocketUsers


class TurnRole(StrEnum):
    """Who is speaking in a rendered chunk of interview text.

    Coarser than `MessageRole` on purpose: a reader of a search result cares
    whether a line was asked or answered, not whether the asking was done by
    the agent or by a scripted guide message.
    """

    INTERVIEWER = "interviewer"
    RESPONDENT = "respondent"


class GroupKind(StrEnum):
    """What a cluster map's points are grouped by.

    `CLUSTER` is what HDBSCAN found; the rest are declared rather than
    discovered, and are the baseline the clusters are worth reading against. If
    colouring by one of them reproduces the clustering, the clustering found
    that -- the interview guide, or the respondent's language -- and not a
    theme.
    """

    CLUSTER = "cluster"
    QUESTION = "question"
    SECTION = "section"
    LANGUAGE = "language"


class Projection(StrEnum):
    """How embedding vectors are reduced before clustering and plotting.

    Both run HDBSCAN in exactly the space the scatter shows, so a cluster can
    never be a shape the picture does not contain -- they differ in what that
    space is.

    `PCA` is linear and fast: 50 components, milliseconds, and the two plotted
    axes carry a reported share of the total variance. Its weakness is that
    50 dimensions of text embedding are still high enough for distances to
    concentrate, so HDBSCAN tends to find few large blobs.

    `UMAP` reduces to 2 non-linear dimensions, which separates neighbourhoods
    far more sharply and is usually the readable picture. Three costs: it is
    seconds rather than milliseconds (plus a one-off numba compile on the first
    call of a process), there is no variance ratio to report, and clustering in
    two dimensions can split one topic into several. Read `question_purity`
    and the representatives before trusting a split.
    """

    PCA = "pca"
    UMAP = "umap"


class WSChatRole(StrEnum):
    USER = "user"
    INTERVIEWER = "interviewer"


class ExperimentAllocation(StrEnum):
    """How an experiment picks the project for a new respondent.

    `random` draws by weight. The balanced modes give the respondent to the
    project furthest below its weighted share, counted in assignments or in
    completed interviews. Counting completions steers new respondents towards
    projects people drop out of, which can bias the comparison; it is there for
    studies that need completed interviews in fixed proportions.
    """

    RANDOM = "random"
    BALANCED = "balanced"
    BALANCED_COMPLETED = "balanced_completed"


class ProjectStatus(StrEnum):
    ACTIVE = "active"
    INACTIVE = "inactive"


class TestRunStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class ParticipantEmail(BaseModel):
    """One email to participants, its subject and HTML body per language."""

    subject: LocalizedText = Field(default_factory=dict)
    template: LocalizedText = Field(default_factory=dict)

    def get(self, language: LanguageCode) -> tuple[str | None, str | None]:
        """(subject, template) in `language`, None where it has none. No
        fallback: sending picks one per participant (see
        `api/dashboard/participants.py`)."""
        return self.subject.get(language) or None, self.template.get(language) or None

    def set(
        self, language: LanguageCode, subject: str | None, template: str | None
    ) -> ParticipantEmail:
        """A copy with `language`'s subject and template replaced; None clears."""
        updated = self.model_copy(deep=True)
        for texts, value in ((updated.subject, subject), (updated.template, template)):
            if value:
                texts[language] = value
            else:
                texts.pop(language, None)
        return updated


class ParticipantEmails(BaseModel):
    """The emails a project sends its participants."""

    invite: ParticipantEmail = Field(default_factory=ParticipantEmail)
    reminder: ParticipantEmail = Field(default_factory=ParticipantEmail)

    def texts(self):
        for name in ("invite", "reminder"):
            email: ParticipantEmail = getattr(self, name)
            yield f"{name}.subject", email.subject
            yield f"{name}.template", email.template


class ExternalParam(BaseModel):
    """Definition of a single external URL query parameter."""

    name: str = Field(
        ...,
        pattern=r"^[a-zA-Z_][a-zA-Z0-9_]*$",
        description="Query parameter name (valid identifier)",
    )
    # TODO: Allow lists?
    type: Literal["str", "int", "float", "bool", "enum"] = Field(
        ...,
        description="Value type for the parameter",
    )
    required: bool = True
    default: str | int | float | bool | None = None
    options: list[str] | None = Field(
        None,
        description="Allowed values (required when type='enum')",
    )
    description: str | None = Field(
        None,
        description="Human-readable description of the parameter's purpose",
    )

    @model_validator(mode="after")
    def validate_enum_options(self) -> ExternalParam:
        if self.type == "enum":
            if not self.options:
                raise ValueError("options must be non-empty when type is 'enum'")
            if self.default is not None and str(self.default) not in self.options:
                raise ValueError(
                    f"default '{self.default}' must be one of {self.options}"
                )
        return self


#: `{{ name }}` in a redirect URL: the same syntax as external params in the
#: guide's text, and nothing more of Jinja.
_REDIRECT_PLACEHOLDER = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}")


def _validate_redirect_url(url: str) -> str:
    """An https URL whose host is fixed, with `{{ name }}` placeholders allowed
    in its path, query and fragment only.

    The placeholders take external param values, which come from the
    respondent's own link. One in the host would let anyone who edits a link
    send respondents wherever they like from a page on our domain.
    """
    url = url.strip()
    bare = _REDIRECT_PLACEHOLDER.sub("x", url)
    if "{{" in bare or "}}" in bare or "{%" in bare:
        raise ValueError("Only {{ name }} placeholders are allowed")
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.netloc:
        raise ValueError("Must be an https:// URL")
    if "{" in parts.netloc:
        raise ValueError("Placeholders are not allowed in the host")
    return url


RedirectUrl = Annotated[
    str, Field(max_length=2048), AfterValidator(_validate_redirect_url)
]


class ContentError(GuideError):
    """Why what editors wrote in a co-edited part (guide, consent, welcome)
    is not valid. Guide errors say where they are (`GuideError`); the other
    parts' leave that empty.

    Most errors keep the part from being saved at all: the draft holds it as
    it was before them. A `skipped` one does not -- the draft is saved
    without what it is in (a question with no text yet), so tests run on
    everything else. Publishing waits on every error, skipped ones too."""

    skipped: bool = Field(
        False,
        description="The draft is saved without what this error is in, so "
        "it only holds back publishing.",
    )

    @classmethod
    def of(cls, error: GuideError, *, skipped: bool = False) -> ContentError:
        return cls.model_validate({**error.model_dump(), "skipped": skipped})


def blocking(errors: list[ContentError] | None) -> list[ContentError]:
    """The errors that keep a part from being saved (not `skipped`)."""
    return [error for error in errors or [] if not error.skipped]


class CompletionRedirects(BaseModel):
    """Where a respondent is sent when a distributed interview ends, by how it
    ended -- the return links a survey panel hands out.

    Unset outcomes send nobody anywhere: the respondent stays on the outro.
    Interviews ended by the security check never redirect, whatever is set.
    """

    #: The respondent finished the interview.
    complete: RedirectUrl | None = None
    #: A condition in the guide ended it early, including declined consent.
    screened: RedirectUrl | None = None
    #: How long the outro stays up before the redirect.
    delay_seconds: int = Field(default=5, ge=0, le=60)

    def url_for(self, end_reason: InterviewEndReason | None) -> RedirectUrl | None:
        """The configured URL template for an ending, or None."""
        match end_reason:
            case InterviewEndReason.FINISHED:
                return self.complete
            case InterviewEndReason.CONDITION:
                return self.screened
            case _:
                return None


def render_redirect_url(template: str, values: dict[str, Any]) -> tuple[str, set[str]]:
    """Fill a redirect URL's placeholders from an interview's external param
    values, URL-encoded so a value cannot add path segments or query
    parameters of its own. A missing value is filled in empty rather than
    stranding the respondent; its name comes back so the caller can log it.
    """
    missing: set[str] = set()

    def fill(match: re.Match[str]) -> str:
        value = values.get(match[1])
        if value is None:
            missing.add(match[1])
            return ""
        return quote(str(value), safe="")

    return _REDIRECT_PLACEHOLDER.sub(fill, template), missing


def build_external_params_model(
    params: list[ExternalParam],
) -> type[BaseModel]:
    """Build a dynamic Pydantic model from stored ExternalParam definitions.

    Used at runtime to validate incoming interview query parameters against the
    project's configured external params schema.
    """
    from enum import Enum as PyEnum

    from pydantic import create_model

    type_map: dict[str, type] = {
        "str": str,
        "int": int,
        "float": float,
        "bool": bool,
    }

    fields: dict[str, Any] = {}
    for param in params:
        if param.type == "enum":
            enum_cls = PyEnum(param.name, {v: v for v in param.options})  # ty:ignore[mismatched-type-name, not-iterable]
            field_type = enum_cls
        else:
            field_type = type_map[param.type]

        if param.required and param.default is None:
            fields[param.name] = (field_type, ...)
        elif param.default is not None:
            fields[param.name] = (field_type, param.default)
        else:
            fields[param.name] = (field_type | None, None)

    return create_model("ExternalParams", **fields)


class CodeKind(StrEnum):
    """What a code *is*, which decides what applying it to a passage produces.

    ``TAG`` is the ordinary case: the code either applies or it does not.
    ``SCORE`` asks the coder for a number in the code's own range, for codes
    that are degrees of something rather than presences of it. ``GROUP`` is
    neither -- it organises the branch under it and is never applied, which is
    what keeps a parent's count from pretending to include its children's.
    """

    GROUP = "group"
    TAG = "tag"
    SCORE = "score"


#: The colours a codebook starts with: hues for top-level codes, checked
#: pairwise for colour-vision deficiency. A starting point rather than the set
#: -- the palette is part of the codebook document from there on, and an
#: analyst can edit it, add to it and cut it down.
DEFAULT_PALETTE: tuple[str, ...] = (
    "#0f766e",
    "#b45309",
    "#4338ca",
    "#be185d",
    "#0369a1",
    "#4d7c0f",
    "#7c3aed",
    "#a16207",
)


class AccessRequestStatus(StrEnum):
    WAITING = "waiting"
    FULFILLED = "fulfilled"
    DENIED = "denied"


class ReportReason(StrEnum):
    """Why a respondent reported an interviewer's question.

    A closed list rather than free text because the reason is what the review
    queues are filtered and counted by, and because a respondent who is being
    asked something offensive should be able to say so in one tap. ``OTHER``
    is what makes the list honest: it exists so that the four options never
    have to be stretched to cover something they do not, and a report carrying
    it is expected to carry a comment as well.
    """

    INAPPROPRIATE = "inappropriate"
    OFFENSIVE = "offensive"
    IRRELEVANT = "irrelevant"
    OTHER = "other"


class ReportSource(StrEnum):
    """Who flagged a message: the respondent, or the interview's safety check.

    Both land in the same queues because they ask a reviewer the same thing --
    look at this part of the transcript -- and need the same two review tracks.
    A respondent's report names an interviewer question and carries a
    ``ReportReason``; a safety flag names the respondent answer the check
    intervened on and carries a ``SafetyFlag`` instead.
    """

    RESPONDENT = "respondent"
    SAFETY_CHECK = "safety_check"


class AnswerInputEventKind(StrEnum):
    """Something a respondent did while answering a question, other than
    typing: what `AnswerInputEventTable` records for researchers who want to
    know where an answer's text may have come from."""

    #: Text pasted into an answer field.
    PASTE = "paste"
    #: Text dragged into an answer field.
    DROP = "drop"
    #: A paste refused, in an interview that blocks pasting.
    BLOCKED_PASTE = "blocked_paste"
    #: A drop refused, in an interview that blocks pasting.
    BLOCKED_DROP = "blocked_drop"
    #: Text copied out of the conversation, such as the question itself.
    COPY = "copy"
    #: The interview page hidden (another tab or app) and shown again.
    LEFT_PAGE = "left_page"


class SafetyFlag(BaseModel):
    """What the safety check decided, kept on the report it raised.

    Copied off the check's ``assess_security`` task when the intervention is
    stored, because nothing else joins the two: the task names the answer it
    assessed by its interview-scoped number, and the intervention message
    deliberately carries no decision -- it is sent to the respondent's client.
    Reviewers are not the respondent, and without the decision and its
    reasoning a flag says only that something happened.
    """

    #: The policy decision that triggered, e.g. ``self_harm``.
    decision: str
    probability: float | None = None
    reasoning: str | None = None
    action: SecurityAction
    respondent_override: bool = False
    #: The respondent's answer in the modal, when they were allowed one and
    #: gave it. NULL until then, and on interventions that offered none.
    override: SecurityOverride | None = None


class ReportStatus(StrEnum):
    """Where a report has got to in one review queue.

    A report carries two of these, one per reviewer -- see
    ``MessageReportTable``. ``DISMISSED`` is distinct from ``RESOLVED``
    because "I have looked at this and there is nothing to do" and "I have
    looked at this and fixed it" are different answers, and collapsing them
    would make the resolved count meaningless.
    """

    OPEN = "open"
    RESOLVED = "resolved"
    DISMISSED = "dismissed"


class WebhookEvent(StrEnum):
    """An interview event a webhook endpoint can subscribe to.

    The values are what partners receive and match on: add new ones, never
    rename one.
    """

    #: The respondent opened the interview for the first time. Reconnects and
    #: resumes are not starts (`InterviewTable.started_at`).
    INTERVIEW_STARTED = "interview.started"
    #: The interview ended; `end_reason` says how.
    INTERVIEW_COMPLETED = "interview.completed"
    #: A started interview went untouched for `abandon_after` without
    #: completing. Not a status write: a periodic sweep finds them.
    INTERVIEW_ABANDONED = "interview.abandoned"


class ApiScope(StrEnum):
    """What a partner API key may read. The values are what partners see
    and ask for: add new ones, never rename one.

    `interviews:read` and `transcripts:read` are split so that a partner who
    only needs to know who finished gets a key that cannot read what anyone
    said.
    """

    #: An interview's metadata: status, timings, counts, link parameters.
    INTERVIEWS_READ = "interviews:read"
    #: What was said: the messages of an interview.
    TRANSCRIPTS_READ = "transcripts:read"


class DeliveryStatus(StrEnum):
    """Where a webhook delivery is in being sent."""

    PENDING = "pending"
    #: Claimed by a dispatcher, which is sending it. A claim older than the
    #: lease is returned to `PENDING`: its dispatcher died mid-send.
    IN_FLIGHT = "in_flight"
    SUCCEEDED = "succeeded"
    #: Retries exhausted, or a response retrying cannot change.
    FAILED = "failed"


class InterviewType(StrEnum):
    MANUAL_TEST = "manual_test"
    SYNTHETIC_TEST = "synthetic_test"
    DISTRIBUTED = "distributed"


class ContentVersionKind(StrEnum):
    """Why a `projectcontentversion` was written.

    `PUBLISH` and `MANUAL` are saved by someone on purpose and are never
    deleted. The rest are written as a side effect -- `TEST` for the draft a
    test interview ran on, `RESTORE` for the draft a restore replaced, `AUTO`
    for the autosave snapshots of Phase 4 -- and may be pruned once no
    interview points at them (`VersionRepository.prune`).
    """

    PUBLISH = "publish"
    MANUAL = "manual"
    TEST = "test"
    RESTORE = "restore"
    AUTO = "auto"

    @property
    def is_automatic(self) -> bool:
        return self not in (ContentVersionKind.PUBLISH, ContentVersionKind.MANUAL)


class ContentPart(StrEnum):
    """A part of a project's content that is edited, and revisioned, on its
    own: each has its own counter on `projectcontent` (`<part>_revision`), so
    a save to one never conflicts with a save to another. See
    `ContentColumns.PART_FIELDS` for the columns each part covers.
    """

    GUIDE = "guide"
    CONSENT = "consent"
    WELCOME = "welcome"
    #: `agent_configs` and `prompt_overrides`.
    AGENTS = "agents"
    EMAILS = "emails"
    #: `languages`, `default_language` and `languages_in_progress`.
    LANGUAGES = "languages"
    #: `config`: which screens and features the interview has.
    SETTINGS = "settings"

    @property
    def revision_column(self) -> str:
        return f"{self.value}_revision"


class VerificationPurpose(StrEnum):
    EMAIL_VERIFICATION = "email_verification"
    LOGIN = "login"
    PASSWORD_RESET = "password_reset"
    # A link to a requested new address; the code carries it in `new_email`.
    EMAIL_CHANGE = "email_change"


class EmbeddingTask(StrEnum):
    """Which instruction template a stored vector was produced under.

    Only `DOCUMENT` is ever written today, and it means "no instruction at
    all": the embedding model takes its task on the query side, so one
    document-side vector serves retrieval, classification and reranking alike
    (see `app/services/embeddings/templates.py`). The column exists so that a symmetric task
    -- clustering or semantic similarity, where there is no query/document
    split and a task-prefixed variant might measurably help -- can be added as
    a second vector per chunk without a migration, and so that a mixed index is
    never searched by accident.
    """

    DOCUMENT = "document"
    CLUSTERING = "clustering"


class ErrorCode(StrEnum):
    """What went wrong, for a client to branch on: the `code` of an
    `ApiError` body. `detail` is the sentence to show; this is what to test.

    Only errors a client handles differently carry one. Values are part of
    the API -- the frontend matches on them -- so rename none without it.
    """

    INTERNAL = "internal"
    # A model the request needed could not take it: starting up, at capacity,
    # or not available at all. With `Retry-After` when it is worth trying
    # again (`ModelUnavailable`, raised by the library's `chat`).
    MODEL_UNAVAILABLE = "model_unavailable"
    # Too many requests from one caller; `retry_after` and `Retry-After` say
    # when to try again (`app/ratelimit.py`).
    RATE_LIMITED = "rate_limited"
    # Content and publishing
    NOT_PUBLISHED = "not_published"
    CANNOT_PUBLISH = "cannot_publish"
    NOT_DISTRIBUTABLE = "not_distributable"
    STALE_REVISION = "stale_revision"
    REVISION_REQUIRED = "revision_required"
    PROJECT_LANGUAGE = "project_language"
    # The guide editor: a section added since the last save, which the server
    # does not have yet.
    SECTION_NOT_FOUND = "section_not_found"
    # Interviews
    INVALID_LINK_PARAMS = "invalid_link_params"
    # A shared test link that is malformed, expired, revoked, or whose
    # project no longer allows sharing tests.
    TEST_SHARE_INVALID = "test_share_invalid"
    # Analysis
    INVALID_CODEBOOK = "invalid_codebook"
    INVALID_CODING = "invalid_coding"
    INVALID_COMMENT_THREAD = "invalid_comment_thread"
    INVALID_KEYWORD_QUERY = "invalid_keyword_query"
    # Accounts and invitations
    ALIAS_TAKEN = "alias_taken"
    EMAIL_TAKEN = "email_taken"
    EMAIL_NOT_VERIFIED = "email_not_verified"
    # The account's `expires_at` has passed; it can no longer sign in.
    ACCOUNT_EXPIRED = "account_expired"
    EMAIL_SEND_FAILED = "email_send_failed"
    # A verification or password-reset link that is unknown, used or expired.
    EMAIL_LINK_INVALID = "email_link_invalid"
    INVITE_REQUIRED = "invite_required"
    INVITE_INVALID = "invite_invalid"
    INVITE_EXPIRED = "invite_expired"
    # Folder collaborators: the invited email is already a collaborator.
    ALREADY_COLLABORATOR = "already_collaborator"
    # A change above the caller's own role on the folder.
    ROLE_ABOVE_OWN = "role_above_own"
    # The change would leave the folder without an admin.
    LAST_ADMIN = "last_admin"
    PREVIEW_FEATURES_REQUIRED = "preview_features_required"
    # A demo account calling a route that needs the user scope. Its own code
    # so the dashboard can tell "not with demo access" from any other refusal.
    DEMO_RESTRICTED = "demo_restricted"
    # Partner API: a key that is missing, unknown, revoked or expired -- one
    # code for all of them -- and a valid key without the scope a route needs.
    API_KEY_INVALID = "api_key_invalid"
    API_KEY_SCOPE = "api_key_scope"
    # A webhook URL that is not https, carries credentials, or resolves to an
    # address that is not public.
    WEBHOOK_URL_INVALID = "webhook_url_invalid"
    # Analysis samples: the project's default cannot be deleted (make another
    # the default first); a frozen sample's rules cannot change until it is
    # unfrozen; two samples of one project cannot share a name.
    DEFAULT_SAMPLE = "default_sample"
    SAMPLE_FROZEN = "sample_frozen"
    SAMPLE_NAME_TAKEN = "sample_name_taken"
