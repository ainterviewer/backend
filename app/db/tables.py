import datetime
import uuid
from typing import Any, ClassVar, Optional
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy import (
    JSON,
    CheckConstraint,
    Float,
    ForeignKey,
    Index,
    LargeBinary,
    MetaData,
    Text,
    UniqueConstraint,
    Uuid,
    event,
    inspect,
    select,
)
from sqlalchemy import Enum as SQLEnum
from sqlalchemy.ext.associationproxy import association_proxy
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship
from sqlalchemy.sql import func

from ainterviewer.agents.config import AgentConfigs
from ainterviewer.config import InterviewConfig
from ainterviewer.interfaces import SecurityIntervention
from ainterviewer.interview_guides import (
    Image,
    InterviewGuide,
    LocalizedConsent,
    LocalizedInterviewGuide,
    LocalizedWelcome,
    SurveyItem,
)
from ainterviewer.synthesize.interviewees import (
    DEFAULT_BACKGROUND_INFO_OPTIONS,
    BackgroundInfoOptions,
    InterviewSubject,
)
from ainterviewer.types import (
    EmbeddingKind,
    Feedback,
    InterviewEndReason,
    Interviewer,
    InterviewStatus,
    LanguageCode,
    MessageRole,
    MessageType,
    TestType,
    TimeDelta,
)
from ainterviewer.utils import now
from app.platform_release import PlatformManifest

from ..types import (
    AccessRequestStatus,
    AnswerInputEventKind,
    ApiScope,
    CodeKind,
    CollaboratorRole,
    CompletionRedirects,
    ContentError,
    ContentPart,
    ContentVersionKind,
    DeliveryStatus,
    EmbeddingTask,
    ExperimentAllocation,
    ExternalParam,
    InterviewType,
    ParticipantEmails,
    ProjectStatus,
    ReportReason,
    ReportSource,
    ReportStatus,
    SafetyFlag,
    Scope,
    TestRunStatus,
    VerificationPurpose,
    WebhookEvent,
)
from ._extra import PydanticJSONB
from .types import AppDateTime, LanguageType

naming_convention = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

metadata_obj = MetaData(naming_convention=naming_convention)


class Base(DeclarativeBase):
    metadata = metadata_obj
    # Every datetime column reads back aware; see AppDateTime. `float` is
    # pinned to Float because SQLAlchemy 2.1 maps it to Double, which
    # autogenerate would report as a type change on every float column.
    type_annotation_map: ClassVar = {
        datetime.datetime: AppDateTime,
        float: Float,
    }

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid4, unique=True
    )


############
# Metadata #
############


class PlatformReleaseTable(Base):
    __tablename__ = "platform_release"

    platform_release_version: Mapped[str] = mapped_column(unique=True)
    platform_manifest: Mapped[PlatformManifest] = mapped_column(
        PydanticJSONB(PlatformManifest)
    )
    created_at: Mapped[datetime.datetime] = mapped_column(default=now)


##########
# Access #
##########


class AccessRequestTable(Base):
    __tablename__ = "access_requests"

    name: Mapped[str] = mapped_column()
    email: Mapped[str] = mapped_column(unique=True)
    organization: Mapped[str | None] = mapped_column()
    message: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime.datetime] = mapped_column(default=now)
    updated_at: Mapped[datetime.datetime] = mapped_column(default=now, onupdate=now)
    status: Mapped[AccessRequestStatus] = mapped_column(
        default=AccessRequestStatus.WAITING
    )
    processed_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("user.id", ondelete="SET NULL"), index=True
    )

    # Relationships
    processed_by: Mapped[Optional["UserTable"]] = relationship(
        back_populates="processed_requests"
    )
    # No delete cascade: deleting an access request detaches its invitation
    # rather than deleting it (see the FK's SET NULL, and
    # UserRepository.delete_access_requests).
    invitation: Mapped[Optional["InvitationTable"]] = relationship(
        back_populates="access_request",
        uselist=False,
    )


class InvitationTable(Base):
    __tablename__ = "invitation"

    email: Mapped[str | None] = mapped_column(unique=True, nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(default=now)
    expires_at: Mapped[datetime.datetime | None] = mapped_column(nullable=True)
    redeemed_at: Mapped[datetime.datetime | None] = mapped_column(default=None)

    reuseable: Mapped[bool] = mapped_column(default=False)
    user_scope: Mapped[Scope] = mapped_column(default=Scope.USER)
    user_expires: Mapped[datetime.datetime | TimeDelta | None] = mapped_column(
        PydanticJSONB(datetime.datetime | TimeDelta | None), default=None
    )
    title: Mapped[str | None] = mapped_column(default=None)
    # A readable token the sign-up link carries instead of the id; stored
    # normalised (`normalize_invitation_alias`, app/db/models.py).
    alias: Mapped[str | None] = mapped_column(unique=True, default=None)
    # Copied onto the user at registration, like `user_scope`: NULL leaves the
    # user on the configured default (`app.demo_limits`).
    user_demo_concurrent_limit: Mapped[int | None] = mapped_column(default=None)
    user_demo_daily_limit: Mapped[int | None] = mapped_column(default=None)
    user_demo_lifetime_limit: Mapped[int | None] = mapped_column(default=None)
    # Preview features given to the user who registers with this invitation.
    user_preview_features: Mapped[list[str]] = mapped_column(
        JSON, default=list, server_default="[]"
    )

    # SET NULL, not CASCADE: an invitation outlives the access request it came
    # from. Pruning the request list must never revoke a pending invite.
    access_request_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("access_requests.id", ondelete="SET NULL"),
        index=True,
    )

    # Relationships
    access_request: Mapped[Optional["AccessRequestTable"]] = relationship(
        back_populates="invitation"
    )


##############
# Newsletter #
##############


class NewsletterSubscriptionTable(Base):
    __tablename__ = "newsletter_subscription"

    email: Mapped[str] = mapped_column(unique=True, index=True)
    created_at: Mapped[datetime.datetime] = mapped_column(default=now)
    unsubscribed_at: Mapped[datetime.datetime | None] = mapped_column(default=None)
    opt_out_token: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), unique=True, default=uuid4
    )


################
# Refresh Token #
################


class RefreshTokenTable(Base):
    __tablename__ = "refresh_token"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user.id", ondelete="CASCADE"), index=True
    )
    token_hash: Mapped[str] = mapped_column(unique=True, index=True)
    family_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), index=True)
    is_revoked: Mapped[bool] = mapped_column(default=False)
    is_used: Mapped[bool] = mapped_column(default=False)
    # When it was spent; NULL while unused, and for tokens spent before the
    # column existed.
    used_at: Mapped[datetime.datetime | None] = mapped_column(default=None)
    extended: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime.datetime] = mapped_column(default=now)
    expires_at: Mapped[datetime.datetime] = mapped_column()

    # Relationships
    user: Mapped["UserTable"] = relationship(back_populates="refresh_tokens")


#####################
# Verification Code #
#####################


class VerificationCodeTable(Base):
    """One-time secrets for email verification and password reset (magic-link
    tokens) and login two-factor (OTP code). All store only a sha256 hash of
    the raw value."""

    __tablename__ = "verification_code"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user.id", ondelete="CASCADE"), index=True
    )
    code_hash: Mapped[str] = mapped_column(index=True)
    purpose: Mapped[VerificationPurpose] = mapped_column(SQLEnum(VerificationPurpose))
    attempts: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[datetime.datetime] = mapped_column(default=now)
    expires_at: Mapped[datetime.datetime] = mapped_column()
    consumed_at: Mapped[datetime.datetime | None] = mapped_column(default=None)
    # The address an EMAIL_CHANGE code moves the account to once its link is
    # followed; NULL for every other purpose.
    new_email: Mapped[str | None] = mapped_column(default=None)

    # Relationships
    user: Mapped["UserTable"] = relationship(back_populates="verification_codes")


########
# User #
########


class UserTable(Base):
    __tablename__ = "user"

    email: Mapped[str] = mapped_column(unique=True)
    password: Mapped[str] = mapped_column()
    first_name: Mapped[str] = mapped_column()
    last_name: Mapped[str | None] = mapped_column()
    email_verified: Mapped[bool] = mapped_column(
        default=False, server_default=sa.false()
    )
    two_factor_enabled: Mapped[bool] = mapped_column(
        default=True, server_default=sa.true()
    )
    created_at: Mapped[datetime.datetime] = mapped_column(default=now)
    last_active: Mapped[datetime.datetime] = mapped_column(default=now)
    # NULL until the user first logs in.
    last_login: Mapped[datetime.datetime | None] = mapped_column(default=None)
    scope: Mapped[Scope] = mapped_column(SQLEnum(Scope), default=Scope.USER)
    invite_token: Mapped[uuid.UUID | None] = mapped_column()
    registration_token: Mapped[str | None] = mapped_column(default=None)
    research_consent: Mapped[bool] = mapped_column(default=False)
    invitation_title: Mapped[str | None] = mapped_column(default=None)
    expires_at: Mapped[datetime.datetime | None] = mapped_column(default=None)
    access_request_message: Mapped[str | None] = mapped_column(Text, default=None)
    organization: Mapped[str | None] = mapped_column(default=None)
    admin_note: Mapped[str | None] = mapped_column(Text, default=None)
    admin_note_updated_at: Mapped[datetime.datetime | None] = mapped_column(
        default=None
    )
    #: `PreviewFeature` values. Plain strings, so a feature that graduated
    #: stays readable here; `PreviewFeatureList` drops it on the way out.
    preview_features: Mapped[list[str]] = mapped_column(
        JSON, default=list, server_default="[]"
    )
    # Per-user overrides of the `Scope.DEMO` synthetic-interview budgets, NULL
    # meaning the configured default (`app.demo_limits`). Kept when the scope
    # changes, so a user moved back to DEMO gets the same budget again.
    demo_concurrent_limit: Mapped[int | None] = mapped_column(default=None)
    demo_daily_limit: Mapped[int | None] = mapped_column(default=None)
    demo_lifetime_limit: Mapped[int | None] = mapped_column(default=None)

    # Relationships
    processed_requests: Mapped[list["AccessRequestTable"]] = relationship(
        back_populates="processed_by"
    )
    folder_collaborations: Mapped[list["CollaboratorTable"]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
        foreign_keys="CollaboratorTable.user_id",
    )
    collaborating_folders = association_proxy(
        "folder_collaborations",
        "folder",
        creator=lambda folder: CollaboratorTable(folder=folder),
    )
    codings: Mapped[list["CodingTable"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    comments: Mapped[list["MessageCommentTable"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    experiments: Mapped[list["ExperimentTable"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    owned_projects: Mapped[list["ProjectTable"]] = relationship(
        back_populates="owner",
        foreign_keys="ProjectTable.owner_id",
        cascade="all, delete-orphan",
    )
    refresh_tokens: Mapped[list["RefreshTokenTable"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    verification_codes: Mapped[list["VerificationCodeTable"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    activity: Mapped[list["UserActivityTable"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )


class UserActivityTable(Base):
    """One row per user per day on which they used the dashboard.

    `UserTable.last_active` is a single overwritten stamp, so it can say who
    was active recently but never who was active on a given day; this is the
    history behind the admin overview's daily/weekly active counts and
    retention. `day` is the app time zone's calendar date.

    Written by `record_activity` (app/dependencies.py), debounced in-process
    so a busy user costs one write per `last_active_debounce`, not one per
    request.
    """

    __tablename__ = "user_activity"
    __table_args__ = (UniqueConstraint("user_id", "day", name="user_day"),)

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user.id", ondelete="CASCADE"), index=True
    )
    day: Mapped[datetime.date] = mapped_column(sa.Date, index=True)
    first_seen: Mapped[datetime.datetime] = mapped_column(default=now)
    last_seen: Mapped[datetime.datetime] = mapped_column(default=now)

    user: Mapped["UserTable"] = relationship(back_populates="activity")


#############
# Project #
#############


class ProjectFolderTable(Base):
    __tablename__ = "projectfolder"

    title: Mapped[str] = mapped_column()
    created_at: Mapped[datetime.datetime] = mapped_column(default=now)
    last_updated: Mapped[datetime.datetime | None] = mapped_column(
        default=now, onupdate=now
    )
    #: When the folder was archived: hidden from the dashboard by default, for
    #: every collaborator, and otherwise untouched. NULL while it is not.
    archived_at: Mapped[datetime.datetime | None] = mapped_column(default=None)

    # Relationsiphs
    projects: Mapped[list["ProjectTable"]] = relationship(
        back_populates="folder", cascade="all, delete-orphan"
    )
    folder_collaborations: Mapped[list["CollaboratorTable"]] = relationship(
        back_populates="folder",
        cascade="all, delete-orphan",
        foreign_keys="CollaboratorTable.folder_id",
    )
    collaborators = association_proxy(
        "folder_collaborations",
        "user",
        creator=lambda user: CollaboratorTable(user=user),
    )
    participants: Mapped[list["ParticipantTable"]] = relationship(
        back_populates="folder", cascade="all, delete-orphan"
    )
    collaborator_invites: Mapped[list["CollaboratorInviteTable"]] = relationship(
        back_populates="folder", cascade="all, delete-orphan"
    )
    webhook_endpoints: Mapped[list["WebhookEndpointTable"]] = relationship(
        back_populates="folder", cascade="all, delete-orphan"
    )
    api_keys: Mapped[list["ApiKeyTable"]] = relationship(
        back_populates="folder", cascade="all, delete-orphan"
    )


############
# Webhooks #
############


class WebhookEndpointTable(Base):
    """A partner's URL that is told about a folder's interviews.

    Scoped to a folder, like collaborators and participants: a partner is
    configured once per study programme, and `project_ids` narrows it to some
    of the folder's projects. See AGENTS.md, "Webhooks and the partner API".
    """

    __tablename__ = "webhook_endpoint"

    folder_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projectfolder.id", ondelete="CASCADE"), index=True
    )
    #: The folder's projects it is told about; NULL for all of them, those
    #: added later included.
    project_ids: Mapped[list[uuid.UUID] | None] = mapped_column(
        PydanticJSONB(list[uuid.UUID] | None), default=None
    )
    url: Mapped[str] = mapped_column()
    #: The HMAC key deliveries are signed with. Stored as is, because signing
    #: needs it; it is no credential into our API.
    secret: Mapped[str] = mapped_column()
    events: Mapped[list[WebhookEvent]] = mapped_column(
        PydanticJSONB(list[WebhookEvent])
    )
    enabled: Mapped[bool] = mapped_column(default=True, server_default=sa.true())
    description: Mapped[str | None] = mapped_column(default=None)
    #: Also tell it about manual test interviews, share-link pilots included.
    #: Synthetic tests are never sent.
    include_tests: Mapped[bool] = mapped_column(
        default=False, server_default=sa.false()
    )
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("user.id", ondelete="SET NULL"), index=True, default=None
    )
    created_at: Mapped[datetime.datetime] = mapped_column(default=now)
    last_updated: Mapped[datetime.datetime | None] = mapped_column(
        default=now, onupdate=now
    )
    #: Failed deliveries in a row; enough of them disable the endpoint.
    consecutive_failures: Mapped[int] = mapped_column(default=0)
    disabled_at: Mapped[datetime.datetime | None] = mapped_column(default=None)
    disabled_reason: Mapped[str | None] = mapped_column(default=None)

    folder: Mapped["ProjectFolderTable"] = relationship(
        back_populates="webhook_endpoints"
    )
    deliveries: Mapped[list["WebhookDeliveryTable"]] = relationship(
        back_populates="endpoint", cascade="all, delete-orphan"
    )


class WebhookDeliveryTable(Base):
    """One event to send to one endpoint: the outbox the dispatcher drains.

    Written in the same transaction as the status change it reports, so an
    event is never sent for a change that rolled back nor lost for one that
    committed. `payload` is frozen then: a retry hours later sends what was
    true when it happened.
    """

    __tablename__ = "webhook_delivery"
    __table_args__ = (
        Index("ix_webhook_delivery_due", "status", "next_attempt_at"),
        Index("ix_webhook_delivery_endpoint_created_at", "endpoint_id", "created_at"),
    )

    endpoint_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("webhook_endpoint.id", ondelete="CASCADE"), index=True
    )
    #: Cascades: the payload holds the interview's external params, often a
    #: panel's respondent id, which must not outlive a deletion. NULL only for
    #: an endpoint's test deliveries.
    interview_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("interview.id", ondelete="CASCADE"), index=True, default=None
    )
    event: Mapped[WebhookEvent] = mapped_column(SQLEnum(WebhookEvent))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)
    status: Mapped[DeliveryStatus] = mapped_column(
        SQLEnum(DeliveryStatus), default=DeliveryStatus.PENDING
    )
    attempts: Mapped[int] = mapped_column(default=0)
    next_attempt_at: Mapped[datetime.datetime] = mapped_column(default=now)
    #: When a dispatcher claimed it; the lease an `IN_FLIGHT` row is
    #: recovered by.
    claimed_at: Mapped[datetime.datetime | None] = mapped_column(default=None)
    last_response_code: Mapped[int | None] = mapped_column(default=None)
    last_error: Mapped[str | None] = mapped_column(Text, default=None)
    created_at: Mapped[datetime.datetime] = mapped_column(default=now)
    delivered_at: Mapped[datetime.datetime | None] = mapped_column(default=None)

    endpoint: Mapped["WebhookEndpointTable"] = relationship(back_populates="deliveries")


############
# API keys #
############


class ApiKeyTable(Base):
    """A partner's key to the partner API (`/api/v1`), for one folder.

    Only the key's SHA-256 is stored: it is 256 random bits, so there is
    nothing for a slow hash to protect, and a fast one can be looked up by
    index on every request. Revoking is soft, so who had access when stays
    on record; deleting the folder deletes its keys.
    """

    __tablename__ = "api_key"

    folder_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projectfolder.id", ondelete="CASCADE"), index=True
    )
    token_hash: Mapped[str] = mapped_column(unique=True, index=True)
    #: The key's first characters (`aik_live_8Kj2`), to tell keys apart.
    prefix: Mapped[str] = mapped_column()
    name: Mapped[str] = mapped_column()
    scopes: Mapped[list[ApiScope]] = mapped_column(PydanticJSONB(list[ApiScope]))
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("user.id", ondelete="SET NULL"), index=True, default=None
    )
    created_at: Mapped[datetime.datetime] = mapped_column(default=now)
    #: NULL for a key that never expires.
    expires_at: Mapped[datetime.datetime | None] = mapped_column(default=None)
    #: Written at most once a minute per key, so reads stay reads.
    last_used_at: Mapped[datetime.datetime | None] = mapped_column(default=None)
    revoked_at: Mapped[datetime.datetime | None] = mapped_column(default=None)
    revoked_reason: Mapped[str | None] = mapped_column(default=None)

    folder: Mapped["ProjectFolderTable"] = relationship(back_populates="api_keys")


class ProjectTable(Base):
    __tablename__ = "project"
    __table_args__ = (UniqueConstraint("title", "folder_id", name="title"),)

    folder_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projectfolder.id", ondelete="CASCADE"),
        index=True,
    )
    title: Mapped[str] = mapped_column()
    created_at: Mapped[datetime.datetime] = mapped_column(default=now)
    # Also bumped by DB triggers when its ProjectContent, or any TestSetup or
    # TestRun row changes; see app/db/triggers.py.
    last_updated: Mapped[datetime.datetime | None] = mapped_column(
        default=now, onupdate=now
    )
    status: Mapped[ProjectStatus] = mapped_column(
        SQLEnum(ProjectStatus), default=ProjectStatus.ACTIVE
    )
    #: When the project was archived. Only hides it from the dashboard: its
    #: status, links and interviews carry on as they were. NULL while it is not.
    archived_at: Mapped[datetime.datetime | None] = mapped_column(default=None)
    #: Refuse distributed interviews from respondents no experiment assigned
    #: here, so the project's own link cannot bypass an experiment's
    #: randomisation. Test interviews are unaffected.
    experiment_only: Mapped[bool] = mapped_column(
        default=False, server_default=sa.false()
    )
    external_params: Mapped[list[ExternalParam] | None] = mapped_column(
        PydanticJSONB(list[ExternalParam]), default=None
    )
    #: Where respondents of distributed interviews are sent when the interview
    #: ends, e.g. a survey panel's return links. On the project rather than
    #: the versioned content: like `external_params` it is plumbing for one
    #: way of distributing the project, so fixing a URL needs no republish and
    #: reaches interviews already running.
    redirects: Mapped[CompletionRedirects | None] = mapped_column(
        PydanticJSONB(CompletionRedirects), default=None
    )
    #: The codebook's palette. It lives on the project rather than on a code
    #: because it is the set a colour is *chosen from* -- an analyst edits it
    #: with no code selected, and a colour dropped from it must survive on the
    #: codes already painted with it. Read and written only by the codebook
    #: endpoints; it is deliberately absent from ``ProjectPublic``.
    #: Plain `JSON`, not `PydanticJSONB`: a list of colour strings has no
    #: model to validate against, and that decoder expects one.
    codebook_palette: Mapped[list[str] | None] = mapped_column(JSON, default=None)
    #: What shared test links of this project must carry to be accepted
    #: (`TestShareToken.nonce`). Created by the first link, cleared on revoke,
    #: which ends every link handed out so far. NULL while none is valid.
    test_share_nonce: Mapped[str | None] = mapped_column(default=None)
    owner_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user.id", ondelete="CASCADE"),
        index=True,
    )
    #: The project this one was copied from, and the version of its content
    #: the copy started from (NULL when it started from that project's
    #: draft). Provenance only: a copy carries none of the source's history,
    #: since versions describe the interviews a project ran
    #: (app/db/versioning.py). Each goes NULL when what it names is deleted;
    #: the label on the copy's first version is the record that survives.
    cloned_from_project_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("project.id", ondelete="SET NULL"), index=True, default=None
    )
    cloned_from_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(
            "projectcontentversion.id",
            ondelete="SET NULL",
            # project -> version -> project is a cycle, which table sorting
            # has to be told about.
            use_alter=True,
        ),
        index=True,
        default=None,
    )

    # Relationships
    owner: Mapped["UserTable"] = relationship(
        back_populates="owned_projects", foreign_keys=[owner_id]
    )
    interviews: Mapped[list["InterviewTable"]] = relationship(
        back_populates="project", cascade="all, delete-orphan"
    )
    content: Mapped["ProjectContentTable"] = relationship(
        back_populates="project", cascade="all, delete-orphan"
    )
    folder: Mapped["ProjectFolderTable"] = relationship(back_populates="projects")
    tests: Mapped[list["TestSetupTable"]] = relationship(
        back_populates="project", cascade="all, delete-orphan"
    )
    codes: Mapped[list["CodeTable"]] = relationship(
        back_populates="project", cascade="all, delete-orphan"
    )
    experiment_projects: Mapped[list["ExperimentProjectTable"]] = relationship(
        back_populates="project", cascade="all, delete-orphan"
    )
    experiments = association_proxy(
        "experiment_projects",
        "experiment",
        creator=lambda experiment: ExperimentProjectTable(experiment=experiment),
    )
    project_participants: Mapped[list["ProjectParticipantTable"]] = relationship(
        back_populates="project", cascade="all, delete-orphan"
    )
    participants = association_proxy(
        "project_participants",
        "participant",
        creator=lambda participant: ProjectParticipantTable(participant=participant),
    )

    @property
    def collaborators(self) -> list["UserTable"]:
        return self.folder.collaborators if self.folder else []


class ContentColumns:
    """The columns a version of a project's content captures: everything the
    project says, in every language it offers, and how its agents run.

    Shared by the draft (`ProjectContentTable`) and its snapshots
    (`ProjectContentVersionTable`), so a column added here is versioned without
    anyone having to remember to. Anything that changes what respondents get
    belongs here; bookkeeping (revision, timestamps, the published pointer)
    does not.
    """

    #: In the order they were added, the default first when migrated.
    languages: Mapped[list[LanguageCode]] = mapped_column(JSON)
    default_language: Mapped[LanguageCode] = mapped_column(LanguageType)
    #: Languages still being translated: in the draft, so editors and test
    #: interviews can use them, but not offered to respondents and not held to
    #: being complete when publishing. Never the default. See `offered`.
    languages_in_progress: Mapped[list[LanguageCode]] = mapped_column(
        JSON, default=list, server_default=sa.text("'[]'")
    )
    guide: Mapped[LocalizedInterviewGuide] = mapped_column(
        PydanticJSONB(LocalizedInterviewGuide),
        default=lambda: LocalizedInterviewGuide(),
    )
    consent: Mapped[LocalizedConsent | None] = mapped_column(
        PydanticJSONB(LocalizedConsent), default=None
    )
    welcome: Mapped[LocalizedWelcome | None] = mapped_column(
        PydanticJSONB(LocalizedWelcome), default=None
    )
    # Overrides for the agents' Jinja prompt templates, keyed by template name
    # (e.g. "probing_agent/system_prompt.jinja"). Usually empty; the templates
    # ship with the `ainterviewer` package and anything absent here falls
    # through to it. See app/api/websockets/interviews/ai.py.
    prompt_overrides: Mapped[dict[str, str]] = mapped_column(
        JSON, default=dict, server_default=sa.text("'{}'")
    )
    agent_configs: Mapped[AgentConfigs] = mapped_column(
        PydanticJSONB(AgentConfigs),
        default=lambda: AgentConfigs(),
    )
    #: Which screens (consent, welcome) and features (audio answers, probing
    #: strategies) the interview has. Versioned like the rest: it changes what
    #: respondents get, and a test of the draft has to run the draft's.
    config: Mapped[InterviewConfig] = mapped_column(
        PydanticJSONB(InterviewConfig),
        default=lambda: InterviewConfig(),
    )
    #: The invitation and reminder emails sent to participants, text per
    #: language like the rest. Sending reads the published version's.
    emails: Mapped[ParticipantEmails] = mapped_column(
        PydanticJSONB(ParticipantEmails),
        default=lambda: ParticipantEmails(),
    )

    @property
    def offered(self) -> list[LanguageCode]:
        """The languages respondents may choose: all but those in progress."""
        return [
            lang for lang in self.languages if lang not in self.languages_in_progress
        ]

    #: The columns above by the part they are edited and revisioned as.
    PART_FIELDS: ClassVar[dict[ContentPart, tuple[str, ...]]] = {
        ContentPart.LANGUAGES: (
            "languages",
            "default_language",
            "languages_in_progress",
        ),
        ContentPart.GUIDE: ("guide",),
        ContentPart.CONSENT: ("consent",),
        ContentPart.WELCOME: ("welcome",),
        ContentPart.AGENTS: ("prompt_overrides", "agent_configs"),
        ContentPart.EMAILS: ("emails",),
        ContentPart.SETTINGS: ("config",),
    }

    #: The attribute names of the columns above, for copying between the
    #: draft and a version.
    CONTENT_FIELDS: ClassVar[tuple[str, ...]] = tuple(
        field for fields in PART_FIELDS.values() for field in fields
    )


class ProjectContentTable(ContentColumns, Base):
    """The draft of everything a project says, in every language it offers,
    and how its agents run. What the editor reads and writes.

    The guide, consent, welcome and participant emails are stored once per
    project with their text per language (`ainterviewer.interview_guides.
    localized`): every language asks the same questions in the same order, so
    only the wording is per-language. Read one language through `render`.

    `languages` is what the project offers and `default_language` the one
    whose text fills anything untranslated and is the translation source. They
    sit on this row, beside the text they govern, so adding or removing a
    language and its text is one write; the CHECK holds the default to a
    language the project offers. A separate table rather than `ProjectTable`
    columns so that listing projects never loads a guide.

    Respondents never read this row: distributed interviews, the public routes
    and participant emails read `published_version`, a snapshot in
    `projectcontentversion`. Test interviews run the draft through a snapshot
    of their own. See `VersionRepository`.
    """

    __tablename__ = "projectcontent"
    __table_args__ = (
        # SQLite stores the JSON list as text, and a language code is two
        # upper-case letters, so a quoted substring match is exact.
        CheckConstraint(
            """instr(languages, '"' || default_language || '"') > 0""",
            name="default_language_offered",
        ),
        # The default is what everything untranslated falls back to, so it
        # cannot be one respondents are not offered.
        CheckConstraint(
            """instr(languages_in_progress, '"' || default_language || '"') = 0""",
            name="default_language_not_in_progress",
        ),
    )

    # One row per project; the unique index also serves the foreign key.
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("project.id", ondelete="CASCADE"), unique=True, index=True
    )
    #: Bumped on every write to a content column (see the `before_update`
    #: listener below), never by publishing. Publishing and restoring send it
    #: back as `If-Match`: they cover every part, so a change to any part
    #: since the caller looked is refused rather than released unreviewed.
    revision: Mapped[int] = mapped_column(default=1, server_default=sa.text("1"))
    #: One counter per `ContentPart`, bumped with `revision` when that part's
    #: columns change. Each editor sends its own part's back as `If-Match`, so
    #: saving the consent never conflicts with someone editing the guide --
    #: which, autosaving, would otherwise make every other save look stale.
    guide_revision: Mapped[int] = mapped_column(default=1, server_default=sa.text("1"))
    consent_revision: Mapped[int] = mapped_column(
        default=1, server_default=sa.text("1")
    )
    welcome_revision: Mapped[int] = mapped_column(
        default=1, server_default=sa.text("1")
    )
    agents_revision: Mapped[int] = mapped_column(default=1, server_default=sa.text("1"))
    emails_revision: Mapped[int] = mapped_column(default=1, server_default=sa.text("1"))
    settings_revision: Mapped[int] = mapped_column(
        default=1, server_default=sa.text("1")
    )
    languages_revision: Mapped[int] = mapped_column(
        default=1, server_default=sa.text("1")
    )
    #: What respondents get. NULL until the project is first published.
    published_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("projectcontentversion.id", ondelete="SET NULL"),
        index=True,
        default=None,
    )
    created_at: Mapped[datetime.datetime] = mapped_column(default=now)
    # Changes here also bump ProjectTable.last_updated via a DB trigger;
    # see app/db/triggers.py.
    last_updated: Mapped[datetime.datetime | None] = mapped_column(
        default=now, onupdate=now
    )

    project: Mapped["ProjectTable"] = relationship(back_populates="content")
    published_version: Mapped[Optional["ProjectContentVersionTable"]] = relationship(
        foreign_keys=[published_version_id]
    )

    def revision_of(self, part: ContentPart | None) -> int:
        """`part`'s revision, or the overall one for None."""
        return self.revision if part is None else getattr(self, part.revision_column)


@event.listens_for(ProjectContentTable, "before_update")
def _bump_content_revision(_mapper, _connection, target: ProjectContentTable):
    # In a listener rather than in each writer, so a new way of changing the
    # content cannot forget it. Only the content columns count: publishing
    # moves `published_version_id`, and must not make every open editor's
    # next save look stale.
    #
    # Counted up in SQL, not from the value this session loaded: a session
    # that loaded the row before another one wrote it (a translation held
    # across an LLM call) would otherwise write the same revision the other
    # one did, and a room comparing revisions would never see its write.
    state = inspect(target)
    changed = [
        part
        for part, fields in ContentColumns.PART_FIELDS.items()
        if any(state.attrs[field].history.has_changes() for field in fields)
    ]
    for part in changed:
        column = part.revision_column
        setattr(target, column, getattr(ProjectContentTable, column) + 1)
    if changed:
        target.revision = ProjectContentTable.revision + 1


class ProjectContentVersionTable(ContentColumns, Base):
    """A snapshot of a project's content: the whole study, every language.

    Written by publishing, by saving a named version, before a restore and for
    each distinct draft a test interview runs. Immutable once written.
    `content_hash` dedupes them: a snapshot of content an existing version
    already holds reuses that version instead. See `VersionRepository`.
    """

    __tablename__ = "projectcontentversion"
    __table_args__ = (
        UniqueConstraint("project_id", "version_no", name="project_version_no"),
        UniqueConstraint(
            "project_id", "major", "minor", "patch", name="project_semver"
        ),
    )

    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("project.id", ondelete="CASCADE"), index=True
    )
    #: 1, 2, 3... per project, in the order written. Never reused, even after
    #: a prune, so "version 7" names the same thing for as long as it exists.
    version_no: Mapped[int] = mapped_column()
    kind: Mapped[ContentVersionKind] = mapped_column(SQLEnum(ContentVersionKind))
    #: The semantic version, on `publish` versions only: how far each is from
    #: the one published before it, by whether interviews stay comparable
    #: (app/db/versioning.py). NULL on every other kind.
    major: Mapped[int | None] = mapped_column(default=None)
    minor: Mapped[int | None] = mapped_column(default=None)
    patch: Mapped[int | None] = mapped_column(default=None)
    label: Mapped[str | None] = mapped_column(default=None)
    #: sha256 of the content columns' canonical JSON (`content_hash`). NULL for
    #: the versions revision 1a7c2e94b5d3 migrated, which no new snapshot
    #: dedupes against.
    content_hash: Mapped[str | None] = mapped_column(index=True, default=None)
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("user.id", ondelete="SET NULL"), index=True, default=None
    )
    created_at: Mapped[datetime.datetime] = mapped_column(default=now)

    created_by: Mapped[Optional["UserTable"]] = relationship()


class ContentDocTable(Base):
    """A collaborative document a setup page is co-edited through: the Yjs
    state open editors share (`app/collab/`), one per project and live part
    (guide, consent, welcome).

    The draft stays the part's column on `projectcontent`, which everything
    else reads; the room projects the doc into it whenever it validates. The
    doc is kept rather than re-seeded from the column because Yjs merges by
    item identity: an editor reconnecting with a copy of an older seed would
    add every item a second time.

    `revision` is the part's revision (`projectcontent.<part>_revision`) the
    doc last agreed with. A write to the column the doc did not make (restore,
    translate, a language removed) leaves the two apart, and the room merges
    the column into the doc before it next saves. `errors` holds why the doc
    does not make a valid part, while it does not; publishing is refused
    meanwhile.
    """

    __tablename__ = "contentdoc"
    __table_args__ = (UniqueConstraint("project_id", "part", name="project_part"),)

    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("project.id", ondelete="CASCADE"), index=True
    )
    part: Mapped[ContentPart] = mapped_column(SQLEnum(ContentPart))
    state: Mapped[bytes] = mapped_column(LargeBinary)
    revision: Mapped[int] = mapped_column()
    errors: Mapped[list[ContentError] | None] = mapped_column(
        PydanticJSONB(list[ContentError]), default=None
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(default=now, onupdate=now)


################
# Participants #
################


class ParticipantTable(Base):
    """Folder-scoped participant. Holds shared profile/state; linked to projects
    via ProjectParticipantTable so the same person can appear in multiple
    projects within the same folder while sharing fields like email, name,
    participating status, and opt-out reason."""

    __tablename__ = "participant"
    __table_args__ = (
        UniqueConstraint("folder_id", "pid", name="uq_participant_folder_pid"),
    )

    folder_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projectfolder.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str | None] = mapped_column(default=None)
    email: Mapped[str | None] = mapped_column(default=None)
    pid: Mapped[str | None] = mapped_column(default=None)
    lang: Mapped[LanguageCode | None] = mapped_column(None)
    created_at: Mapped[datetime.datetime] = mapped_column(default=now)
    participating: Mapped[bool] = mapped_column(default=True, server_default=sa.true())
    opt_out_reason: Mapped[str | None] = mapped_column(default=None)
    opt_out_token: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), unique=True, default=uuid4
    )

    # Relationships
    folder: Mapped["ProjectFolderTable"] = relationship(back_populates="participants")
    project_participants: Mapped[list["ProjectParticipantTable"]] = relationship(
        back_populates="participant", cascade="all, delete-orphan"
    )
    projects = association_proxy(
        "project_participants",
        "project",
        creator=lambda project: ProjectParticipantTable(project=project),
    )


class ProjectParticipantTable(Base):
    """Join row linking a folder-scoped Participant to a specific Project.
    Per-project state lives here; shared profile state lives on
    ParticipantTable."""

    __tablename__ = "project_participant"
    __table_args__ = (
        UniqueConstraint("project_id", "participant_id", name="uq_project_participant"),
    )

    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("project.id", ondelete="CASCADE"), index=True
    )
    participant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("participant.id", ondelete="CASCADE"), index=True
    )
    created_at: Mapped[datetime.datetime] = mapped_column(default=now)

    # Relationships
    project: Mapped["ProjectTable"] = relationship(
        back_populates="project_participants"
    )
    participant: Mapped["ParticipantTable"] = relationship(
        back_populates="project_participants"
    )
    interviews: Mapped[list["InterviewTable"]] = relationship(
        back_populates="project_participant"
    )

    @hybrid_property
    def latest_interview_at(self) -> datetime.datetime | None:
        candidates = [(i.last_updated or i.created_at) for i in self.interviews]
        return max(candidates) if candidates else None

    @latest_interview_at.expression
    def latest_interview_at(cls):
        return (
            select(
                func.max(
                    func.coalesce(
                        InterviewTable.last_updated, InterviewTable.created_at
                    )
                )
            )
            .where(InterviewTable.participant_id == cls.id)
            .scalar_subquery()
        )

    @hybrid_property
    def latest_interview_status(self) -> InterviewStatus | None:
        if not self.interviews:
            return None
        latest = max(self.interviews, key=lambda i: i.last_updated or i.created_at)
        return latest.status

    @latest_interview_status.expression
    def latest_interview_status(cls):
        return (
            select(InterviewTable.status)
            .where(InterviewTable.participant_id == cls.id)
            .order_by(
                func.coalesce(
                    InterviewTable.last_updated, InterviewTable.created_at
                ).desc()
            )
            .limit(1)
            .scalar_subquery()
        )


#################
# Collaborators #
#################


class CollaboratorTable(Base):
    __tablename__ = "collaborator"
    __table_args__ = (UniqueConstraint("folder_id", "user_id", name="uq_collaborator"),)

    folder_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projectfolder.id", ondelete="CASCADE")
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user.id", ondelete="CASCADE"),
        index=True,
    )
    added_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("user.id", ondelete="SET NULL"),
        index=True,
    )
    added_at: Mapped[datetime.datetime] = mapped_column(default=now)
    role: Mapped[CollaboratorRole] = mapped_column(SQLEnum(CollaboratorRole))

    # Relationships
    folder: Mapped["ProjectFolderTable"] = relationship(
        back_populates="folder_collaborations"
    )
    user: Mapped["UserTable"] = relationship(
        back_populates="folder_collaborations",
        foreign_keys=[user_id],
    )
    added_by: Mapped[Optional["UserTable"]] = relationship(foreign_keys=[added_by_id])


class CollaboratorInviteTable(Base):
    """An invitation to collaborate on a folder, pending until accepted.

    Every addition goes through one, whether or not the email belongs to an
    account: the inviter sees a pending row either way, so adding someone
    cannot be used to find out who has an account. It is accepted by the token
    in the email it sends -- never by matching the accepting account's email,
    which `PATCH /me/email` changes without verifying the new address.
    """

    __tablename__ = "collaboratorinvite"
    __table_args__ = (
        UniqueConstraint("folder_id", "email", name="uq_collaboratorinvite"),
    )

    folder_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projectfolder.id", ondelete="CASCADE"), index=True
    )
    # Stored lowercased.
    email: Mapped[str] = mapped_column()
    role: Mapped[CollaboratorRole] = mapped_column(SQLEnum(CollaboratorRole))
    invited_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("user.id", ondelete="SET NULL"), index=True
    )
    # SHA-256 of the token in the emailed link (`hash_token`); re-inviting
    # replaces it, so only the newest email's link works.
    token_hash: Mapped[str] = mapped_column(unique=True)
    created_at: Mapped[datetime.datetime] = mapped_column(default=now)
    expires_at: Mapped[datetime.datetime] = mapped_column()

    folder: Mapped["ProjectFolderTable"] = relationship(
        back_populates="collaborator_invites"
    )
    invited_by: Mapped[Optional["UserTable"]] = relationship()


##############
# Experiment #
##############


class ExperimentProjectTable(Base):
    """Association table for many-to-many relationship between experiments and projects."""

    __tablename__ = "experiment_project"
    __table_args__ = (
        UniqueConstraint("experiment_id", "project_id", name="uq_experiment_project"),
    )

    experiment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("experiment.id", ondelete="CASCADE")
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("project.id", ondelete="CASCADE"),
        index=True,
    )
    weight: Mapped[float | None] = mapped_column(default=None)
    #: Completed interviews wanted from this project. Once reached it takes no
    #: new respondents; those already assigned may still finish, so it can end
    #: slightly over. None for no limit.
    target: Mapped[int | None] = mapped_column(default=None)
    added_at: Mapped[datetime.datetime] = mapped_column(default=now)

    # Relationships
    experiment: Mapped["ExperimentTable"] = relationship(
        back_populates="experiment_projects"
    )
    project: Mapped["ProjectTable"] = relationship(back_populates="experiment_projects")


class ExperimentTable(Base):
    __tablename__ = "experiment"

    title: Mapped[str] = mapped_column()
    created_at: Mapped[datetime.datetime] = mapped_column(default=now)
    status: Mapped[ProjectStatus] = mapped_column(
        SQLEnum(ProjectStatus), default=ProjectStatus.ACTIVE
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user.id", ondelete="CASCADE"), index=True
    )
    allocation: Mapped[ExperimentAllocation] = mapped_column(
        SQLEnum(ExperimentAllocation),
        default=ExperimentAllocation.RANDOM,
        server_default=ExperimentAllocation.RANDOM.name,
    )

    # Relationships
    user: Mapped["UserTable"] = relationship(back_populates="experiments")
    experiment_projects: Mapped[list["ExperimentProjectTable"]] = relationship(
        back_populates="experiment", cascade="all, delete-orphan"
    )
    projects = association_proxy(
        "experiment_projects",
        "project",
        creator=lambda project: ExperimentProjectTable(project=project),
    )
    interviews: Mapped[list["InterviewTable"]] = relationship(
        back_populates="experiment"
    )


class ExperimentAssignmentTable(Base):
    """Which project an experiment gave a respondent.

    A respondent is the browser holding a `respondent` cookie, stored here as
    its hash because the cookie lets that browser resume the assignment's
    interview, or a known participant's pid. A pid assignment holds for good;
    a browser's lasts as long as its cookie. Recorded whether or not an
    interview follows, so assignments per project can be compared with
    completed interviews.
    """

    __tablename__ = "experiment_assignment"
    __table_args__ = (
        UniqueConstraint("experiment_id", "pid", name="uq_experiment_assignment_pid"),
    )

    experiment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("experiment.id", ondelete="CASCADE"), index=True
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("project.id", ondelete="CASCADE"), index=True
    )
    respondent_hash: Mapped[str | None] = mapped_column(default=None, index=True)
    pid: Mapped[str | None] = mapped_column(default=None)
    #: The latest interview started from this assignment, which entering the
    #: experiment again from the same browser resumes.
    interview_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("interview.id", ondelete="SET NULL"), index=True, default=None
    )
    created_at: Mapped[datetime.datetime] = mapped_column(default=now)
    #: Bumped on every entry: an interview is tagged with the respondent's
    #: most recently entered assignment for its project.
    entered_at: Mapped[datetime.datetime] = mapped_column(default=now)


#############
# Interview #
#############


class InterviewTable(Base):
    __tablename__ = "interview"
    __table_args__ = (
        UniqueConstraint("id", "project_id", name="_unique_interview_ids"),
        # Nearly every dashboard query filters interviews by project and type,
        # and the list then orders by created_at. Carrying the sort column in
        # the index is what lets the list read one page instead of sorting the
        # whole project: at 10k interviews the default view measured 62ms with
        # a temp B-tree for the ORDER BY and 4.5ms reading straight off this.
        Index(
            "ix_interview_project_id_type_created_at",
            "project_id",
            "type",
            "created_at",
        ),
    )

    interview_guide: Mapped[InterviewGuide] = mapped_column(
        PydanticJSONB(InterviewGuide)
    )
    language: Mapped[LanguageCode] = mapped_column(LanguageType, default="EN")
    type: Mapped[InterviewType] = mapped_column(SQLEnum(InterviewType))
    interviewer: Mapped[Interviewer] = mapped_column(
        SQLEnum(Interviewer), default=Interviewer.AI
    )
    status: Mapped[InterviewStatus] = mapped_column(
        SQLEnum(InterviewStatus), default=InterviewStatus.INACTIVE
    )
    #: How a completed interview ended: finished, or ended early by a
    #: condition or the security check. NULL while it is not completed, and
    #: for interviews completed before it was recorded.
    end_reason: Mapped[InterviewEndReason | None] = mapped_column(
        SQLEnum(InterviewEndReason), default=None
    )

    created_at: Mapped[datetime.datetime] = mapped_column(default=now)
    last_updated: Mapped[datetime.datetime | None] = mapped_column(onupdate=now)
    total_time_spent: Mapped[int] = mapped_column(default=0)
    survey_token: Mapped[str | None] = mapped_column()
    user_agent: Mapped[str | None] = mapped_column()
    ip_address: Mapped[str | None] = mapped_column()
    referer: Mapped[str | None] = mapped_column()
    platform_version: Mapped[str | None] = mapped_column(default=None)
    external_params: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("project.id", ondelete="CASCADE")
    )
    experiment_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("experiment.id", ondelete="SET NULL"),
        index=True,
    )
    test_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("testrun.id", ondelete="CASCADE"),
        index=True,
    )
    #: The version of the project's content this interview runs: the published
    #: one for a distributed interview, a snapshot of the draft for a test.
    #: Its agent configs and prompt overrides are what the websocket uses;
    #: the guide itself is `interview_guide`, this interview's own rendered,
    #: shuffled copy. NULL for interviews from before versions existed, and
    #: for a test whose snapshot was pruned.
    content_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("projectcontentversion.id", ondelete="SET NULL"),
        index=True,
        default=None,
    )
    participant_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("project_participant.id", ondelete="SET NULL"),
        default=None,
        index=True,
    )
    #: The question a manual test started at, when it was started part-way
    #: through the guide; `interview_guide` then holds only what comes from it
    #: on. NULL for an interview run from the beginning. No foreign key: a
    #: question is an id inside the guide's JSON, not a row.
    start_question_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    #: A manual test started from a shared test link, by someone who need not
    #: be a collaborator, rather than by a collaborator trying the draft.
    via_share_link: Mapped[bool] = mapped_column(
        default=False, server_default=sa.false()
    )
    #: A test interview that redirects when it ends, as a distributed one
    #: does (`completion_redirect`): one started from a shared test link
    #: minted with `redirect`. Stored because the redirect is sent again on
    #: reconnect, long after the link was seen.
    redirects_on_completion: Mapped[bool] = mapped_column(
        default=False, server_default=sa.false()
    )
    #: When the respondent first opened it: set by the first `ACTIVE` write
    #: and never again, so a reconnect or resume -- `INACTIVE` then `ACTIVE`
    #: again -- is not a start. What `interview.started` fires on. NULL for an
    #: interview nobody has opened.
    started_at: Mapped[datetime.datetime | None] = mapped_column(default=None)
    #: When `interview.abandoned` was emitted for it, so the idle sweep emits
    #: it at most once. NULL while it has not been.
    abandoned_notified_at: Mapped[datetime.datetime | None] = mapped_column(
        default=None
    )

    # Relationships
    project: Mapped["ProjectTable"] = relationship(back_populates="interviews")
    experiment: Mapped[Optional["ExperimentTable"]] = relationship(
        back_populates="interviews"
    )
    test_run: Mapped[Optional["TestRunTable"]] = relationship(
        back_populates="interviews"
    )
    project_participant: Mapped[Optional["ProjectParticipantTable"]] = relationship(
        back_populates="interviews"
    )
    messages: Mapped[list["MessageTable"]] = relationship(
        back_populates="interview", cascade="all, delete-orphan"
    )
    tasks: Mapped[list["TaskTable"]] = relationship(
        back_populates="interview", cascade="all, delete-orphan"
    )
    interviewee: Mapped[list["IntervieweeTable"]] = relationship(
        back_populates="interview", cascade="all, delete-orphan"
    )
    resume_tokens: Mapped[list["InterviewResumeTokenTable"]] = relationship(
        back_populates="interview", cascade="all, delete-orphan"
    )
    embeddings: Mapped[list["EmbeddingTable"]] = relationship(
        back_populates="interview", cascade="all, delete-orphan"
    )

    @hybrid_property
    def n_messages(self) -> int:
        return len(self.messages) if self.messages else 0

    @n_messages.expression
    def n_messages(cls):
        return (
            select(func.count(MessageTable.id))
            .where(MessageTable.interview_id == cls.id)
            .scalar_subquery()
        )

    @property
    def test_name(self) -> str | None:
        if self.type != InterviewType.SYNTHETIC_TEST or self.test_run is None:
            return None
        return self.test_run.test_setup.name if self.test_run.test_setup else None


class InterviewService:
    """Service class to handle Interview business logic"""

    def __init__(self, db: Session):
        self.db = db

    def get_n_messages(self, interview: InterviewTable) -> int:
        """Get the number of messages for an interview"""
        return len(interview.messages)


########################
# Interview resume link #
########################


class InterviewResumeTokenTable(Base):
    """A one-time link letting a respondent resume one specific interview in a
    browser that has neither the ``interview_token`` cookie nor the
    localStorage entry the frontend normally resumes from.

    Only a sha256 hash is stored, as in RefreshTokenTable: the plaintext is
    shown to the project member once, at creation, and is unrecoverable after
    that. The token is a bearer credential for a single interview transcript,
    which is why it is minted deliberately per interview rather than issued
    with every distribution email, and why it is bound to ``interview_id``
    rather than to a participant -- it can neither start a new interview nor
    reach a different one.

    Redemption is recorded rather than deleted so the dashboard can tell "not
    used yet" from "already used", and so an unexpected redemption stays
    visible after the fact.
    """

    __tablename__ = "interview_resume_token"

    interview_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("interview.id", ondelete="CASCADE"), index=True
    )
    token_hash: Mapped[str] = mapped_column(unique=True, index=True)
    # SET NULL rather than CASCADE: deleting the member who issued a link must
    # not silently delete the audit trail of the link itself.
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("user.id", ondelete="SET NULL"),
        default=None,
        index=True,
    )
    created_at: Mapped[datetime.datetime] = mapped_column(default=now)
    expires_at: Mapped[datetime.datetime] = mapped_column()
    redeemed_at: Mapped[datetime.datetime | None] = mapped_column(default=None)
    revoked_at: Mapped[datetime.datetime | None] = mapped_column(default=None)

    # Relationships
    interview: Mapped["InterviewTable"] = relationship(back_populates="resume_tokens")


###########
# Message #
###########


class MessageTable(Base):
    __tablename__ = "message"
    __table_args__ = (
        UniqueConstraint(
            "message_id", "interview_id", "project_id", name="_unique_message_ids"
        ),
        # Foreign keys are not indexed automatically; both of these are
        # joined/filtered on by the monitoring and analysis queries.
        Index("ix_message_interview_id", "interview_id"),
        Index("ix_message_project_id", "project_id"),
    )

    message_id: Mapped[int] = mapped_column()
    content: Mapped[str] = mapped_column(Text)
    role: Mapped[MessageRole] = mapped_column(SQLEnum(MessageRole))
    interview_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("interview.id", ondelete="CASCADE")
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("project.id", ondelete="CASCADE")
    )
    message_type: Mapped[MessageType] = mapped_column(
        SQLEnum(MessageType), default=MessageType.TEXT
    )
    section: Mapped[int | None] = mapped_column()
    main_question: Mapped[int | None] = mapped_column()
    sub_question: Mapped[int | None] = mapped_column()
    # Which section and question of the guide `section` / `main_question` are,
    # as the interview names them (`PersistenceProtocol.insert_message`). The
    # place is only a position in this interview's own copy of the guide,
    # which a shuffle reorders and an edit between versions moves; the ids are
    # what is the same for every interview. NULL where there is no question.
    section_id: Mapped[uuid.UUID | None] = mapped_column(default=None, index=True)
    question_id: Mapped[uuid.UUID | None] = mapped_column(default=None, index=True)
    is_introduction: Mapped[bool] = mapped_column(default=False)
    outro: Mapped[bool] = mapped_column(default=False)
    # The guide's `TimedMessage.id` on a timed message, NULL on any other:
    # what a resumed interview reads to not send it again.
    timed_message_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    can_answer: Mapped[bool] = mapped_column(default=True)
    include_in_history: Mapped[bool] = mapped_column(default=True)
    attachment: Mapped[str | None] = mapped_column()  # Path stored as string
    # Filename of the audio recording the message was transcribed from,
    # relative to the interview's audio storage directory.
    audio_file: Mapped[str | None] = mapped_column()
    feedback: Mapped[Feedback | None] = mapped_column(SQLEnum(Feedback))
    created_at: Mapped[datetime.datetime] = mapped_column(default=now)
    image: Mapped[Image | None] = mapped_column(PydanticJSONB(Image))
    survey_item: Mapped[SurveyItem | None] = mapped_column(PydanticJSONB(SurveyItem))
    skipped_by_condition: Mapped[bool] = mapped_column(default=False)
    # Set on a message sent by the interview's security check, which the
    # respondent is shown in a modal rather than in the chat.
    security_intervention: Mapped[SecurityIntervention | None] = mapped_column(
        PydanticJSONB(SecurityIntervention), default=None
    )
    # On a probe asked from one of the question's suggested probes, under
    # reword or strict steering: that suggestion, NULL on any other message.
    # What a resumed interview reads to not ask it again.
    suggested_probe: Mapped[str | None] = mapped_column(default=None)

    # Relationships
    interview: Mapped["InterviewTable"] = relationship(back_populates="messages")
    codings: Mapped[list["CodingTable"]] = relationship(
        back_populates="message", cascade="all, delete-orphan"
    )
    # Every comment on the message, roots and replies alike, so deleting the
    # message takes the whole discussion with it. Callers that want the thread
    # shape read the roots (parent_id is None) and walk their `replies`.
    comments: Mapped[list["MessageCommentTable"]] = relationship(
        back_populates="message",
        cascade="all, delete-orphan",
        order_by="MessageCommentTable.created_at",
    )
    embeddings: Mapped[list["EmbeddingTable"]] = relationship(
        back_populates="message", cascade="all, delete-orphan"
    )
    reports: Mapped[list["MessageReportTable"]] = relationship(
        back_populates="message",
        cascade="all, delete-orphan",
        order_by="MessageReportTable.created_at",
    )
    # What the respondent did while this question was open: pasting, copying,
    # leaving the page. Hangs off the question, not the answer, because the
    # answer does not exist yet when it happens.
    input_events: Mapped[list["AnswerInputEventTable"]] = relationship(
        back_populates="message",
        cascade="all, delete-orphan",
        order_by="AnswerInputEventTable.created_at",
    )

    @hybrid_property
    def interview_type(self) -> InterviewType | None:
        return self.interview.type if self.interview else None

    @interview_type.expression
    def interview_type(cls):
        return (
            select(InterviewTable.type)
            .where(InterviewTable.id == cls.interview_id)
            .scalar_subquery()
        )


########
# Task #
########


class TaskTable(Base):
    __tablename__ = "task"

    created_at: Mapped[datetime.datetime] = mapped_column(default=now)
    message_id: Mapped[int] = mapped_column()
    interview_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("interview.id", ondelete="CASCADE"),
        index=True,
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("project.id", ondelete="CASCADE"),
        index=True,
    )
    task: Mapped[str] = mapped_column(Text)
    reason: Mapped[str | None] = mapped_column(Text)
    context: Mapped[str | None] = mapped_column(Text)
    content: Mapped[str | None] = mapped_column(Text)
    response: Mapped[str | None] = mapped_column(Text)
    model: Mapped[str | None] = mapped_column()
    time_spend: Mapped[int | None] = mapped_column()

    # Relationships
    interview: Mapped["InterviewTable"] = relationship(back_populates="tasks")


###################
# Synthetic Tests #
###################


class TestSetupTable(Base):
    __tablename__ = "testsetup"

    name: Mapped[str | None] = mapped_column()
    type: Mapped[TestType] = mapped_column(SQLEnum(TestType))
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("project.id", ondelete="CASCADE"), index=True
    )
    created_at: Mapped[datetime.datetime] = mapped_column(default=now)
    # Also bumped by a DB trigger when any TestRun row for this setup changes,
    # and changes here bump ProjectTable.last_updated; see app/db/triggers.py.
    last_updated: Mapped[datetime.datetime | None] = mapped_column(onupdate=now)
    language: Mapped[LanguageCode] = mapped_column(LanguageType, default="EN")
    n_interviews: Mapped[int] = mapped_column(default=5)
    answering_model: Mapped[str] = mapped_column()
    delay_before_answers: Mapped[Any | None] = mapped_column(JSON)
    background_info: Mapped[BackgroundInfoOptions] = mapped_column(
        PydanticJSONB(BackgroundInfoOptions),
        default=DEFAULT_BACKGROUND_INFO_OPTIONS,
    )
    #: The answer to each answerable question, by the guide question's id:
    #: a position would land on another question once the guide is
    #: reordered, or the interview shuffles or skips one.
    fixed_answers: Mapped[dict[str, str] | None] = mapped_column(JSON)
    fixed_personas: Mapped[list[str] | None] = mapped_column(JSON)
    #: Moves on every save of what the setup page edits -- background info,
    #: fixed answers, fixed personas -- so a save based on an older one is
    #: refused (412) rather than overwriting someone else's. The GETs return
    #: it as `ETag`; the writes require it as `If-Match`.
    revision: Mapped[int] = mapped_column(default=1, server_default=sa.text("1"))

    # Relationships
    test_runs: Mapped[list["TestRunTable"]] = relationship(
        back_populates="test_setup", cascade="all, delete-orphan"
    )
    project: Mapped["ProjectTable"] = relationship(back_populates="tests")

    @hybrid_property
    def n_runs(self) -> int:
        """Get the number of test runs for a test setup"""
        return len(self.test_runs)


class TestRunTable(Base):
    __tablename__ = "testrun"

    test_setup_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("testsetup.id", ondelete="CASCADE"),
        index=True,
    )
    language: Mapped[LanguageCode] = mapped_column(LanguageType, default="EN")
    n_interviews: Mapped[int] = mapped_column()
    answering_model: Mapped[str | None] = mapped_column()
    #: The model every interview agent ran on instead of the project's own,
    #: to compare models; null for the project's agent configs.
    interviewer_model: Mapped[str | None] = mapped_column()
    delay_before_answers: Mapped[Any | None] = mapped_column(JSON)
    created_at: Mapped[datetime.datetime] = mapped_column(default=now)
    # Changes here also bump TestSetupTable.last_updated and
    # ProjectTable.last_updated via DB triggers; see app/db/triggers.py.
    last_updated: Mapped[datetime.datetime | None] = mapped_column(onupdate=now)
    status: Mapped[TestRunStatus] = mapped_column(
        SQLEnum(TestRunStatus), default=TestRunStatus.PENDING
    )
    # Who pressed Run; null for runs from before this was recorded. Used to cap
    # how many synthetic interviews a demo user can have in flight at once.
    started_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("user.id", ondelete="SET NULL"), index=True
    )

    # Relationships
    test_setup: Mapped["TestSetupTable"] = relationship(back_populates="test_runs")
    interviews: Mapped[list["InterviewTable"]] = relationship(
        back_populates="test_run", cascade="all, delete-orphan"
    )


class IntervieweeTable(Base):
    __tablename__ = "interviewee"

    interview_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("interview.id", ondelete="CASCADE"),
        index=True,
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("project.id", ondelete="CASCADE"),
        index=True,
    )
    interview_subject: Mapped[InterviewSubject | str] = mapped_column(
        PydanticJSONB(InterviewSubject | str)
    )

    # Relationships
    interview: Mapped["InterviewTable"] = relationship(back_populates="interviewee")


############
# Analysis #
############


class CodeTable(Base):
    """One code in a project's codebook.

    Codes are held flat and point at their parent rather than nesting, because
    a codebook is edited by moving branches around and every such move on a
    nested structure is a splice at two depths. The tree is a *reading* of the
    rows, recovered by ordering on ``parent_id`` and ``rank``.

    ``rank`` is the code's seat among its siblings. It is dense and rewritten
    wholesale whenever the codebook is saved, so it cannot drift from the order
    the client sent -- see ``AnalysisRepository.save_codebook``.

    The primary key is supplied by the client. A code has to exist in the
    editor, be dragged, renamed and coded with before anything is saved, and an
    id handed out later would mean every unsaved reference was a placeholder to
    be rewritten. UUIDs make that safe.
    """

    __tablename__ = "code"
    __table_args__ = (Index("ix_code_project_id", "project_id"),)

    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("project.id", ondelete="CASCADE")
    )
    #: NULL for a top-level code.
    parent_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("code.id", ondelete="CASCADE"), default=None, index=True
    )
    name: Mapped[str] = mapped_column(default="")
    #: What counts as this code -- the rule a second coder would apply.
    definition: Mapped[str] = mapped_column(Text, default="")
    #: The analyst's own thinking: why it exists, what it borders on.
    memo: Mapped[str] = mapped_column(Text, default="")
    color: Mapped[str] = mapped_column(default="")
    kind: Mapped[CodeKind] = mapped_column(SQLEnum(CodeKind), default=CodeKind.TAG)
    #: The ends of a score's scale, inclusive. Both NULL on any other kind.
    min_value: Mapped[int | None] = mapped_column(default=None)
    max_value: Mapped[int | None] = mapped_column(default=None)
    #: Where the analyst dragged the node on the coding canvas, if anywhere.
    position_x: Mapped[float | None] = mapped_column(default=None)
    position_y: Mapped[float | None] = mapped_column(default=None)
    #: Seat among siblings; see the class docstring.
    rank: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[datetime.datetime] = mapped_column(default=now)
    updated_at: Mapped[datetime.datetime] = mapped_column(default=now, onupdate=now)

    # Relationships
    project: Mapped["ProjectTable"] = relationship(back_populates="codes")
    children: Mapped[list["CodeTable"]] = relationship(
        back_populates="parent", cascade="all, delete-orphan"
    )
    parent: Mapped[Optional["CodeTable"]] = relationship(
        back_populates="children", remote_side="CodeTable.id"
    )
    codings: Mapped[list["CodingTable"]] = relationship(
        back_populates="code", cascade="all, delete-orphan"
    )


class CodingTable(Base):
    """One application of one code to one passage, by one coder.

    ``start_offset``/``end_offset`` are character offsets into the message's
    content and are both NULL when the whole message is coded. Nullable rather
    than 0/len because "this turn is about cost" and "these nine words are
    about cost" are different claims, and a span that happened to cover the
    whole message would otherwise be indistinguishable from the first.

    ``value_int`` carries the number a ``SCORE`` code was given and is NULL for
    a ``TAG``. A ``GROUP`` code is never applied at all, which the repository
    enforces rather than the schema.
    """

    __tablename__ = "coding"
    __table_args__ = (
        Index("ix_coding_message_id", "message_id"),
        Index("ix_coding_code_id", "code_id"),
    )

    code_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("code.id", ondelete="CASCADE")
    )
    message_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("message.id", ondelete="CASCADE")
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user.id", ondelete="CASCADE"),
        index=True,
    )
    start_offset: Mapped[int | None] = mapped_column(default=None)
    end_offset: Mapped[int | None] = mapped_column(default=None)
    value_int: Mapped[int | None] = mapped_column(default=None)
    created_at: Mapped[datetime.datetime] = mapped_column(default=now)
    updated_at: Mapped[datetime.datetime] = mapped_column(default=now, onupdate=now)

    # Relationships
    code: Mapped["CodeTable"] = relationship(back_populates="codings")
    message: Mapped["MessageTable"] = relationship(back_populates="codings")
    user: Mapped["UserTable"] = relationship(back_populates="codings")


############
# Comments #
############


class MessageCommentTable(Base):
    """A comment on one message, or a reply to such a comment.

    Threads are two levels deep by design: ``parent_id`` is NULL on a root
    comment and points at a root on a reply. A reply to a reply is rejected in
    ``AnalysisRepository.add_message_comment`` rather than silently re-pointed
    at the root, so a frontend that builds the wrong parent fails loudly
    instead of quietly reshaping the discussion.

    Several users can comment on the same message and answer each other; this
    is the discussion surface, while CodingTable stays the coding one.

    Deleting a root comment cascades to its replies.
    """

    __tablename__ = "message_comment"

    message_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("message.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user.id", ondelete="CASCADE"),
        index=True,
    )
    # NULL on a root comment; a root's id on a reply.
    parent_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("message_comment.id", ondelete="CASCADE"), default=None, index=True
    )
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime.datetime] = mapped_column(default=now)
    updated_at: Mapped[datetime.datetime] = mapped_column(default=now, onupdate=now)

    # Relationships
    message: Mapped["MessageTable"] = relationship(back_populates="comments")
    user: Mapped["UserTable"] = relationship(back_populates="comments")
    replies: Mapped[list["MessageCommentTable"]] = relationship(
        back_populates="parent",
        cascade="all, delete-orphan",
        order_by="MessageCommentTable.created_at",
    )
    parent: Mapped[Optional["MessageCommentTable"]] = relationship(
        back_populates="replies", remote_side="MessageCommentTable.id"
    )


####################
# Analysis samples #
####################


class AnalysisSampleTable(Base):
    """A named set of a project's respondents that analysis counts over.

    Defined by `rules` (a `SampleRules`, stored as JSON and validated on the
    way in and out by `SampleRepository`), re-evaluated on every read so new
    interviews that match join it. *Freezing* stores the rules' result in
    `AnalysisSampleMemberTable` and reads that instead, so a finished analysis
    stops moving; pins in `AnalysisSampleOverrideTable` apply on top either
    way. See `app/services/analysis/samples.py`.

    Every project has exactly one default (`is_default`, a partial unique
    index): the sample an analysis view counts over until another is chosen.
    `revision` is bumped in SQL on every change to what the sample holds, so
    a client can key what it caches on it.
    """

    __tablename__ = "analysissample"
    __table_args__ = (
        UniqueConstraint("project_id", "name", name="analysissample_project_name"),
        Index(
            "uq_analysissample_default",
            "project_id",
            unique=True,
            sqlite_where=sa.text("is_default"),
            postgresql_where=sa.text("is_default"),
        ),
    )

    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("project.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column()
    description: Mapped[str] = mapped_column(Text, default="")
    rules: Mapped[dict[str, Any]] = mapped_column(JSON)
    is_default: Mapped[bool] = mapped_column(default=False)
    #: When the sample was frozen, or NULL while its rules decide.
    frozen_at: Mapped[datetime.datetime | None] = mapped_column(default=None)
    revision: Mapped[int] = mapped_column(default=1)
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("user.id", ondelete="SET NULL"), index=True, default=None
    )
    created_at: Mapped[datetime.datetime] = mapped_column(default=now)
    updated_at: Mapped[datetime.datetime] = mapped_column(default=now, onupdate=now)


class AnalysisSampleOverrideTable(Base):
    """One interview pinned into (`included`) or out of a sample by hand."""

    __tablename__ = "analysissampleoverride"
    __table_args__ = (
        UniqueConstraint(
            "sample_id", "interview_id", name="analysissampleoverride_interview"
        ),
    )

    sample_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("analysissample.id", ondelete="CASCADE"), index=True
    )
    interview_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("interview.id", ondelete="CASCADE"), index=True
    )
    included: Mapped[bool] = mapped_column()
    created_at: Mapped[datetime.datetime] = mapped_column(default=now)


class AnalysisSampleMemberTable(Base):
    """One interview of a frozen sample's snapshot: what its rules matched
    when it was frozen, before any pins."""

    __tablename__ = "analysissamplemember"
    __table_args__ = (
        UniqueConstraint(
            "sample_id", "interview_id", name="analysissamplemember_interview"
        ),
    )

    sample_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("analysissample.id", ondelete="CASCADE"), index=True
    )
    interview_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("interview.id", ondelete="CASCADE"), index=True
    )


###########
# Reports #
###########


class MessageReportTable(Base):
    """A message flagged for review: a respondent's report of one interviewer
    question, or the safety check intervening on one of their answers.

    ``source`` says which. A safety flag is written by the backend when the
    intervention message is stored (``InterviewRepository.insert_message``),
    names the respondent's answer the check assessed, has no ``reason`` and
    carries ``safety`` instead. It is never written for synthetic tests: a run
    built to probe the safety check would bury the queue, and test runs show
    their interventions in their own results. A manual test's flag is written
    but served on the project track only (``ReportRepository``): the owner
    trying their own safety setup wants to see it fire, and the platform has
    nothing to review in a researcher provoking their own check. Respondent
    reports are served on both tracks whatever the interview type.
    Everything below -- the two tracks, read state, the badges -- is shared.

    This is the respondent's own channel, and the only one they have: they
    hold no account, so the report is written under the ``interview_token``
    cookie and can only ever land on a message of their own interview (see
    ``app.api.interview.report_message``). It is deliberately not
    ``MessageTable.feedback``, which is a thumbs rating -- "I disliked this"
    and "this question is offensive" are different claims, and a report
    carries a reason and a note besides.

    ``interview_id`` and ``project_id`` are denormalized from the message, as
    on ``TaskTable`` and ``EmbeddingTable``. Both review queues are scoped to
    a project and read alongside the interview list, and without them every
    such query is a three-table join back through ``message``.

    **Two review tracks.** ``status``/``resolved_by_id``/``resolved_at`` is
    the project owner's, ``admin_status``/``admin_resolved_by_id``/
    ``admin_resolved_at`` the platform admin's. They are separate columns
    rather than one status because an owner resolving "badly worded, I will
    fix the guide" and an admin resolving "safety issue, reviewed" are
    different acts on different queues: neither must be able to clear the
    other's. Both start ``OPEN``.

    ``ondelete="SET NULL"`` on the resolver foreign keys, as on
    ``AccessRequestTable.processed_by_id``: deleting the member who reviewed a
    report must not delete the record that it was reviewed.
    """

    __tablename__ = "message_report"
    __table_args__ = (
        Index("ix_message_report_message_id", "message_id"),
        Index("ix_message_report_interview_id", "interview_id"),
        # Both queues list a project's open reports newest-first.
        Index(
            "ix_message_report_project_id_status_created_at",
            "project_id",
            "status",
            "created_at",
        ),
    )

    message_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("message.id", ondelete="CASCADE")
    )
    interview_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("interview.id", ondelete="CASCADE")
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("project.id", ondelete="CASCADE")
    )
    source: Mapped[ReportSource] = mapped_column(
        SQLEnum(ReportSource),
        default=ReportSource.RESPONDENT,
        # Every row written before safety flags existed is a respondent's.
        server_default=ReportSource.RESPONDENT.name,
    )
    #: Set on every respondent report, never on a safety flag.
    reason: Mapped[ReportReason | None] = mapped_column(
        SQLEnum(ReportReason), default=None
    )
    #: The respondent's own words. Optional on every reason but expected on
    #: ``OTHER``, which says nothing on its own.
    comment: Mapped[str | None] = mapped_column(Text, default=None)
    #: Set on every safety flag, never on a respondent report.
    safety: Mapped[SafetyFlag | None] = mapped_column(
        PydanticJSONB(SafetyFlag), default=None
    )
    created_at: Mapped[datetime.datetime] = mapped_column(default=now)
    updated_at: Mapped[datetime.datetime] = mapped_column(default=now, onupdate=now)

    # Project-owner review track
    status: Mapped[ReportStatus] = mapped_column(
        SQLEnum(ReportStatus), default=ReportStatus.OPEN
    )
    resolved_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("user.id", ondelete="SET NULL"), default=None, index=True
    )
    resolved_at: Mapped[datetime.datetime | None] = mapped_column(default=None)

    # Platform-admin review track
    admin_status: Mapped[ReportStatus] = mapped_column(
        SQLEnum(ReportStatus), default=ReportStatus.OPEN
    )
    admin_resolved_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("user.id", ondelete="SET NULL"), default=None, index=True
    )
    admin_resolved_at: Mapped[datetime.datetime | None] = mapped_column(default=None)

    # Relationships
    message: Mapped["MessageTable"] = relationship(back_populates="reports")
    resolved_by: Mapped[Optional["UserTable"]] = relationship(
        foreign_keys=[resolved_by_id]
    )
    admin_resolved_by: Mapped[Optional["UserTable"]] = relationship(
        foreign_keys=[admin_resolved_by_id]
    )
    reads: Mapped[list["MessageReportReadTable"]] = relationship(
        back_populates="report", cascade="all, delete-orphan"
    )


class AnswerInputEventTable(Base):
    """Something a respondent did while answering a question, other than
    typing: pasting or dropping text into an answer, copying text out of the
    conversation, or leaving the page.

    Keyed on the question that was open (the latest interviewer message), as
    the answer is not stored until it is sent. Holds how much, never what: the
    length of the text, not the text, so no respondent words are kept beyond
    the answer they chose to send. Written in every interview; one that
    blocks pasting (`InterviewConfig.block_paste`) records the refused
    attempts as `BLOCKED_PASTE` and `BLOCKED_DROP` instead.
    """

    __tablename__ = "answer_input_event"
    __table_args__ = (
        Index("ix_answer_input_event_message_id", "message_id"),
        Index("ix_answer_input_event_interview_id", "interview_id"),
    )

    message_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("message.id", ondelete="CASCADE")
    )
    interview_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("interview.id", ondelete="CASCADE")
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("project.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[AnswerInputEventKind] = mapped_column(SQLEnum(AnswerInputEventKind))
    #: Characters pasted, dropped or copied, or refused. NULL on `LEFT_PAGE`.
    length: Mapped[int | None] = mapped_column(default=None)
    #: How long the page was hidden, on `LEFT_PAGE`. NULL on any other kind.
    duration_ms: Mapped[int | None] = mapped_column(default=None)
    created_at: Mapped[datetime.datetime] = mapped_column(default=now)

    message: Mapped["MessageTable"] = relationship(back_populates="input_events")


class MessageReportReadTable(Base):
    """One reviewer has seen one report.

    A join row rather than a list of ids on the report, so that "unread by me"
    is a condition the database can answer: a JSON array can be neither joined
    nor counted, which is exactly what the queue needs it for. The same shape
    as ``CollaboratorTable`` -- a unique pair plus the timestamp.

    Not scoped to a reviewer *role*: a project member and a platform admin
    both read the same row, and which queue they were looking at is not what
    "I have seen this" means.
    """

    __tablename__ = "message_report_read"
    __table_args__ = (
        UniqueConstraint("report_id", "user_id", name="uq_message_report_read"),
    )

    report_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("message_report.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user.id", ondelete="CASCADE"), index=True
    )
    read_at: Mapped[datetime.datetime] = mapped_column(default=now)

    # Relationships
    report: Mapped["MessageReportTable"] = relationship(back_populates="reads")
    user: Mapped["UserTable"] = relationship()


##############
# Assistance #
##############


class AssistanceSessionTable(Base):
    __tablename__ = "assistance_session"

    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("project.id", ondelete="CASCADE"),
        index=True,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user.id", ondelete="CASCADE"),
        index=True,
    )
    created_at: Mapped[datetime.datetime] = mapped_column(default=now)

    # Relationships
    message_chunks: Mapped[list["AssistanceMessageChunkTable"]] = relationship(
        back_populates="session", cascade="all, delete-orphan"
    )


class AssistanceMessageChunkTable(Base):
    """One row per agent run — stores the raw JSON from new_messages_json()."""

    __tablename__ = "assistance_message_chunk"

    session_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("assistance_session.id", ondelete="CASCADE"),
        index=True,
    )
    messages_json: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime.datetime] = mapped_column(default=now)

    # Relationships
    session: Mapped["AssistanceSessionTable"] = relationship(
        back_populates="message_chunks"
    )


##############
# Embeddings #
##############


class EmbeddingTable(Base):
    """One embedding vector for one unit of interview text.

    The unit is given by ``kind`` (`EmbeddingKind`): a single respondent
    message, a whole question group with its probes, or an entire interview.
    Which text qualifies, and how it is rendered, is decided in the library
    (`ainterviewer.embedding`) so that the live interview loop and the backfill
    produce byte-identical chunks -- otherwise ``content_hash`` would differ
    between them and every backfill would re-embed everything.

    ``chunk_key`` rather than a composite unique constraint: the natural key
    involves columns that are NULL for some kinds (``message_id`` on a QA pair,
    the structural coordinates on an interview), and both SQLite and PostgreSQL
    treat NULLs as distinct in a UNIQUE constraint -- so a composite constraint
    would silently fail to deduplicate exactly the rows that need it most. The
    key is built by `EmbeddingRepository.chunk_key`.

    ``content_hash`` is the hash of the text actually sent to the model, after
    truncation. Together with ``model`` it is what makes re-running the backfill
    cheap: a chunk whose text and model are unchanged is skipped, and one whose
    text has changed is re-embedded.
    """

    __tablename__ = "embedding"
    __table_args__ = (
        UniqueConstraint("chunk_key", name="uq_embedding_chunk_key"),
        # Every search is scoped to a project and one kind; the vectors for that
        # slice are read in bulk and scored in process.
        Index("ix_embedding_project_id_kind_task", "project_id", "kind", "task"),
        Index("ix_embedding_interview_id", "interview_id"),
        Index("ix_embedding_content_hash", "content_hash"),
    )

    kind: Mapped[EmbeddingKind] = mapped_column(SQLEnum(EmbeddingKind))
    task: Mapped[EmbeddingTask] = mapped_column(
        SQLEnum(EmbeddingTask), default=EmbeddingTask.DOCUMENT
    )

    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("project.id", ondelete="CASCADE")
    )
    interview_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("interview.id", ondelete="CASCADE")
    )
    # Set for MESSAGE chunks only; a QA pair spans several messages and an
    # interview chunk spans all of them.
    message_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("message.id", ondelete="CASCADE"),
        default=None,
        index=True,
    )

    # The interview-guide coordinates the chunk covers. NULL on an interview
    # chunk; sub_question is NULL on a QA pair, which spans the whole group.
    section: Mapped[int | None] = mapped_column(default=None)
    main_question: Mapped[int | None] = mapped_column(default=None)
    sub_question: Mapped[int | None] = mapped_column(default=None)
    # The ids of that section and question, copied from the interview's
    # messages there when the chunk is stored: what chunks of different
    # interviews are compared by.
    section_id: Mapped[uuid.UUID | None] = mapped_column(default=None, index=True)
    question_id: Mapped[uuid.UUID | None] = mapped_column(default=None, index=True)

    language: Mapped[LanguageCode] = mapped_column(LanguageType, default="EN")
    model: Mapped[str] = mapped_column()
    # The `ChunkPolicy.format_version` the text was produced under. A stored
    # vector is a function of the model *and* of the rules that decided what
    # text to feed it, so a policy change has to be visible here -- otherwise a
    # corpus silently ends up half in one format and half in another.
    format_version: Mapped[str] = mapped_column(default="1", server_default="1")
    dim: Mapped[int] = mapped_column()
    chunk_key: Mapped[str] = mapped_column(Text)
    content_hash: Mapped[str] = mapped_column()
    # The embedded text itself, exactly as the model saw it. Stored rather than
    # re-derived because a QA-pair chunk spans several messages and has no
    # message row to join back to: without this a search result cannot be
    # rendered at all. The whole corpus is ~1.25MB of text against ~8.7MB of
    # vectors, so keeping it costs nothing worth counting.
    text: Mapped[str | None] = mapped_column(Text, default=None)
    vector: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime.datetime] = mapped_column(default=now)

    # Relationships
    interview: Mapped["InterviewTable"] = relationship(back_populates="embeddings")
    message: Mapped[Optional["MessageTable"]] = relationship(
        back_populates="embeddings"
    )
