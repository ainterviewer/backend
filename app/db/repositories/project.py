import asyncio
import logging
import secrets
import uuid
from collections.abc import Iterable, Sequence
from typing import Any, Literal

from pydantic import UUID4, BaseModel, ValidationError
from sqlalchemy import delete, exists, func, select, update
from sqlalchemy.exc import IntegrityError, NoResultFound
from sqlalchemy.orm import Session

from ainterviewer.agents.config import AgentConfigs
from ainterviewer.config import InterviewConfig
from ainterviewer.exceptions import LanguageNotSupportedError
from ainterviewer.interview_guides import (
    InterviewGuide,
    LocalizedConsent,
    LocalizedInterviewGuide,
    LocalizedWelcome,
)
from ainterviewer.interview_guides.localized import (
    LocalizedQuestion,
    LocalizedQuestionSection,
)
from ainterviewer.interview_guides.translate import translate_missing
from ainterviewer.types import LanguageCode
from ainterviewer.utils import get_language_dict, now

from ...auth import generate_verification_token, hash_token
from ...collab.guide_doc import merge_guide_data
from ...errors import AppError
from ...schemas.common import normalize_email
from ...schemas.content import ProjectLocalizationPublic
from ...schemas.projects import (
    CollaboratorInviteDetails,
    CollaboratorInvitePublic,
    CollaboratorPublic,
    FolderPublic,
    FolderWithProjectsPublic,
    IssuedCollaboratorInvite,
    ProjectLanguage,
    ProjectPublic,
)
from ...settings import app_settings
from ...types import (
    CollaboratorRole,
    CompletionRedirects,
    ContentPart,
    ContentVersionKind,
    ExternalParam,
    InterviewType,
    ParticipantEmail,
    ParticipantEmails,
    ProjectStatus,
    Scope,
)
from ..search.places import Places, project_places
from ..tables import (
    CollaboratorInviteTable,
    CollaboratorTable,
    InterviewTable,
    ProjectContentTable,
    ProjectContentVersionTable,
    ProjectFolderTable,
    ProjectTable,
    TestSetupTable,
    UserTable,
)
from ..versioning import format_semver
from .base import BaseRepository
from .errors import (
    AlreadyCollaboratorError,
    CollaboratorInviteExpiredError,
    CollaboratorInviteInvalidError,
    CollaboratorNotFoundError,
    ContentRevisionError,
    LastAdminError,
    NotPublishedError,
    ProjectLanguageError,
    RoleAboveOwnError,
)
from .permissions import can_moderate_project
from .sample import SampleRepository
from .version import VersionRepository, copy_content

logger = logging.getLogger(__name__)

#: Which of a project's content to read: the draft the editor edits, the
#: version respondents get, or a version by id. See `VersionRepository`.
type ContentSource = Literal["draft", "published"] | UUID4


def _sorted_project_languages(
    languages: Iterable[LanguageCode],
    default: LanguageCode,
    in_progress: Iterable[LanguageCode] = (),
) -> list[ProjectLanguage]:
    """Build the public language list, sorted by name."""
    in_progress = set(in_progress)
    return sorted(
        (
            ProjectLanguage(
                **get_language_dict(language),
                is_default=language == default,
                in_progress=language in in_progress,
            )
            for language in languages
        ),
        key=lambda lan: lan["name"],
    )


def render_default_guide(session: Session, project_id: UUID4) -> InterviewGuide | None:
    """The project's guide in its default language, None if it has none.

    For the analysis views, which label positions with the authored wording.
    """
    row = session.execute(
        select(ProjectContentTable.guide, ProjectContentTable.default_language).where(
            ProjectContentTable.project_id == project_id
        )
    ).one_or_none()
    return None if row is None else row.guide.render(row.default_language)


#: The parts `translate_missing` fills in.
_TRANSLATED = ("guide", "consent", "welcome")


def _dump(value: BaseModel | None) -> Any:
    return None if value is None else value.model_dump(mode="json")


def _merge_translation[T: BaseModel](
    before: Any, current: T | None, translated: T | None
) -> T | None:
    """`translated` (made from `before`) merged into `current`, what the
    column holds now: text an editor changed meanwhile is theirs, the rest
    gains the translation. A part cleared meanwhile stays cleared."""
    if current is None or translated is None:
        return current
    merged = merge_guide_data(before, _dump(current), _dump(translated))
    try:
        return type(translated).model_validate(merged)
    except ValidationError:
        # Edits since made the two incompatible; the editors' version stands
        # and translating again picks up what is still missing.
        logger.warning("Dropped a translation that no longer fits its content")
        return current


def _without_language[
    T: (LocalizedInterviewGuide, LocalizedConsent, LocalizedWelcome, ParticipantEmails)
](content: T, language: LanguageCode) -> T:
    """A copy of `content` with every text in `language` removed."""
    stripped = content.model_copy(deep=True)
    for _, text in stripped.texts():
        text.pop(language, None)
    return stripped


def _language_name(language: str) -> str:
    try:
        return get_language_dict(language)["name"]
    except LanguageNotSupportedError:
        return language


def _require_offered_languages(
    content: ProjectContentTable,
    localized: LocalizedInterviewGuide
    | LocalizedConsent
    | LocalizedWelcome
    | ParticipantEmails
    | None,
) -> None:
    """Refuse text in a language the project does not offer.

    A save carries every language at once, so nothing else stops an editor
    opened on a language the project lacks (a hand-edited URL) from adding
    it by the back door: the text would sit in no language list, never be
    offered to respondents and never be removed with a language."""
    if localized is None:
        return
    written = {
        language
        for _, text in localized.texts()
        for language, value in text.items()
        if value
    }
    if foreign := sorted(written - set(content.languages)):
        names = ", ".join(_language_name(lang) for lang in foreign)
        raise ProjectLanguageError(
            f"The project does not offer {names}. Add the language before "
            "writing text in it."
        )


def _copied_from_label(
    title: str, source: ProjectContentTable | ProjectContentVersionTable
) -> str:
    """What a copy's first version is called: where its content came from,
    readable after the source and its versions are gone."""
    if isinstance(source, ProjectContentTable):
        return f"Copied from {title}"
    if source.major is not None:
        semver = (source.major, source.minor or 0, source.patch or 0)
        return f"Copied from {title}, v{format_semver(semver)}"
    return f"Copied from {title}, version {source.version_no}"


class ProjectRepository(BaseRepository):
    """Repository for Project, Folder, and Localization operations."""

    def __init__(self, session: Session):
        super().__init__(session)
        # `places`, read once per project. A repository lives for one request,
        # so this never has to be invalidated.
        self._places: dict[UUID4, Places] = {}

    def places(self, project_id: UUID4) -> Places:
        """Where the project's questions stand in its current guide
        (`app/db/search/places.py`): what a request's positions are read in
        and a response's are written in, by every analysis route alike."""
        if project_id not in self._places:
            self._places[project_id] = project_places(
                self.session, project_id, render_default_guide(self.session, project_id)
            )
        return self._places[project_id]

    # ==================== Folder Methods ====================

    def create_folder(self, title: str, user_id: UUID4) -> FolderPublic:
        """Create a folder with its creator as admin. Anyone else joins
        through an invite (`create_collaborator_invite`)."""
        folder = ProjectFolderTable(title=title)
        self.session.add(folder)
        self.session.flush()

        collaborator = CollaboratorTable(
            folder_id=folder.id,
            user_id=user_id,
            role=CollaboratorRole.ADMIN,
            added_by_id=user_id,
        )
        self.session.add(collaborator)

        self.session.commit()
        self.session.refresh(folder)

        return FolderPublic.model_validate(folder)

    def get_folders(
        self, user_id: UUID4, with_projects: bool = False
    ) -> list[FolderPublic | FolderWithProjectsPublic]:
        statement = (
            select(ProjectFolderTable)
            .join(CollaboratorTable)
            .where(CollaboratorTable.user_id == user_id)
        )

        folders = self.session.execute(statement).scalars().all()

        if with_projects:
            result = []

            for folder in folders:
                folder_dict = FolderWithProjectsPublic.model_validate(folder)
                folder_dict.projects = self._get_projects(
                    self.session,
                    folder.id,
                    # The dashboard needs each project's default language to
                    # build its per-language links.
                    include_available_languages=True,
                    include_interview_count=True,
                )
                result.append(folder_dict)

            return [
                FolderWithProjectsPublic.model_validate(folder) for folder in result
            ]

        return [FolderPublic.model_validate(folder) for folder in folders]

    def get_folder(self, folder_id: UUID4) -> FolderPublic:
        statement = select(ProjectFolderTable).where(ProjectFolderTable.id == folder_id)
        folder = self.session.execute(statement).scalar_one()
        return FolderPublic.model_validate(folder)

    def update_folder(self, folder_id: UUID4, title: str) -> FolderPublic:
        statement = (
            update(ProjectFolderTable)
            .where(ProjectFolderTable.id == folder_id)
            .values(title=title)
            .returning(ProjectFolderTable)
        )
        folder = self.session.execute(statement).scalar_one()
        self.session.commit()

        return FolderPublic.model_validate(folder)

    def set_folder_archived(self, folder_id: UUID4, archived: bool) -> None:
        """Archive or unarchive a folder. Archiving is not an edit, so the
        folder keeps its `last_updated`."""
        self.session.execute(
            update(ProjectFolderTable)
            .where(ProjectFolderTable.id == folder_id)
            .values(
                archived_at=now() if archived else None,
                last_updated=ProjectFolderTable.last_updated,
            )
        )
        self.session.commit()

    def get_folder_project_ids(self, folder_id: UUID4) -> list[uuid.UUID]:
        """The projects a folder delete takes with it."""
        statement = select(ProjectTable.id).where(ProjectTable.folder_id == folder_id)
        return list(self.session.execute(statement).scalars())

    def get_owned_project_ids(self, user_id: UUID4) -> list[uuid.UUID]:
        """The projects a user delete takes with it."""
        statement = select(ProjectTable.id).where(ProjectTable.owner_id == user_id)
        return list(self.session.execute(statement).scalars())

    def delete_folder(self, folder_id: UUID4):
        self.session.execute(
            delete(ProjectFolderTable)
            .where(ProjectFolderTable.id == folder_id)
            .returning(ProjectFolderTable.id)
        ).scalar_one()
        self.session.commit()

    # ================== Collaborator Methods ==================

    def create_collaborator_invite(
        self,
        folder_id: UUID4,
        email: str,
        role: CollaboratorRole,
        invited_by_id: UUID4,
        actor_role: CollaboratorRole,
    ) -> IssuedCollaboratorInvite:
        """Invite an email to the folder, or refresh its pending invite.

        Behaves the same whether or not the email has an account, so the
        caller learns nothing about who does. Refreshing sets the new role and
        a new token and expiry, so only the newest email's link works.
        """
        if not actor_role.includes(role):
            raise RoleAboveOwnError
        email = normalize_email(email)
        user = self.session.execute(
            select(UserTable).where(UserTable.email == email)
        ).scalar_one_or_none()
        if user is not None and self.session.scalar(
            select(
                exists().where(
                    CollaboratorTable.folder_id == folder_id,
                    CollaboratorTable.user_id == user.id,
                )
            )
        ):
            raise AlreadyCollaboratorError

        invite = self.session.execute(
            select(CollaboratorInviteTable).where(
                CollaboratorInviteTable.folder_id == folder_id,
                CollaboratorInviteTable.email == email,
            )
        ).scalar_one_or_none()
        if invite is None:
            invite = CollaboratorInviteTable(folder_id=folder_id, email=email)
            self.session.add(invite)
        elif not actor_role.includes(invite.role):
            # Resending someone else's admin invite would reissue its link.
            raise RoleAboveOwnError

        token = generate_verification_token()
        invite.role = role
        invite.invited_by_id = invited_by_id
        invite.token_hash = hash_token(token)
        invite.expires_at = (
            now() + app_settings.app.collaborator_invite_expiration.to_timedelta()
        )
        self.session.commit()
        self.session.refresh(invite)

        return IssuedCollaboratorInvite(
            invite=CollaboratorInvitePublic.model_validate(invite),
            token=token,
            has_account=user is not None,
            recipient_first_name=user.first_name if user else None,
            folder_title=invite.folder.title,
        )

    def get_collaborator_invites(
        self, folder_id: UUID4
    ) -> list[CollaboratorInvitePublic]:
        statement = (
            select(CollaboratorInviteTable)
            .where(CollaboratorInviteTable.folder_id == folder_id)
            .order_by(CollaboratorInviteTable.created_at)
        )
        return [
            CollaboratorInvitePublic.model_validate(invite)
            for invite in self.session.execute(statement).scalars()
        ]

    def delete_collaborator_invite(
        self, folder_id: UUID4, invite_id: UUID4, actor_role: CollaboratorRole
    ) -> None:
        """Revoke an invite. Scoped to the folder, whose role the route
        checked, so an editor of one folder cannot revoke another's."""
        invite = self.session.execute(
            select(CollaboratorInviteTable).where(
                CollaboratorInviteTable.id == invite_id,
                CollaboratorInviteTable.folder_id == folder_id,
            )
        ).scalar_one_or_none()
        if invite is None:
            return
        if not actor_role.includes(invite.role):
            raise RoleAboveOwnError
        self.session.delete(invite)
        self.session.commit()

    def _invite_by_token(self, token: str) -> CollaboratorInviteTable:
        invite = self.session.execute(
            select(CollaboratorInviteTable).where(
                CollaboratorInviteTable.token_hash == hash_token(token)
            )
        ).scalar_one_or_none()
        if invite is None:
            raise CollaboratorInviteInvalidError
        if invite.expires_at <= now():
            raise CollaboratorInviteExpiredError
        return invite

    def get_collaborator_invite_details(self, token: str) -> CollaboratorInviteDetails:
        invite = self._invite_by_token(token)
        inviter = invite.invited_by
        return CollaboratorInviteDetails(
            folder_id=invite.folder_id,
            folder_title=invite.folder.title,
            role=invite.role,
            invited_by_name=(
                " ".join(filter(None, [inviter.first_name, inviter.last_name]))
                if inviter
                else None
            ),
            expires_at=invite.expires_at,
        )

    def accept_collaborator_invite(self, token: str, user_id: UUID4) -> FolderPublic:
        """Make the accepting user a collaborator with the invite's role.

        The token is the proof: whoever holds the emailed link may accept it,
        whatever their account's email. Someone already collaborating keeps
        the role they have.
        """
        invite = self._invite_by_token(token)
        folder = invite.folder
        already = self.session.scalar(
            select(
                exists().where(
                    CollaboratorTable.folder_id == invite.folder_id,
                    CollaboratorTable.user_id == user_id,
                )
            )
        )
        if not already:
            self.session.add(
                CollaboratorTable(
                    folder_id=invite.folder_id,
                    user_id=user_id,
                    role=invite.role,
                    added_by_id=invite.invited_by_id,
                )
            )
        self.session.delete(invite)
        try:
            self.session.commit()
        except IntegrityError:
            # Accepted twice at once: the other request made the collaborator
            # and spent the invite.
            self.session.rollback()
        self.session.refresh(folder)
        return FolderPublic.model_validate(folder)

    def decline_collaborator_invite(self, token: str) -> None:
        self.session.delete(self._invite_by_token(token))
        self.session.commit()

    # Collaborator changes are bounded by the caller's own role on the folder
    # (`actor_role`, ADMIN for a platform admin): nobody grants, or changes
    # someone holding, a role above their own -- so only admins touch admins --
    # and a folder always keeps an admin.

    def _collaborator(self, folder_id: UUID4, user_id: UUID4) -> CollaboratorTable:
        collab = self.session.execute(
            select(CollaboratorTable).where(
                CollaboratorTable.folder_id == folder_id,
                CollaboratorTable.user_id == user_id,
            )
        ).scalar_one_or_none()
        if collab is None:
            raise CollaboratorNotFoundError
        return collab

    def _check_keeps_an_admin(self, collab: CollaboratorTable) -> None:
        """Refuse to remove or demote the folder's only admin."""
        if collab.role is not CollaboratorRole.ADMIN:
            return
        admins = self.session.execute(
            select(func.count()).where(
                CollaboratorTable.folder_id == collab.folder_id,
                CollaboratorTable.role == CollaboratorRole.ADMIN,
            )
        ).scalar_one()
        if admins <= 1:
            raise LastAdminError

    def remove_collaborator(
        self, folder_id: UUID4, user_id: UUID4, actor_role: CollaboratorRole
    ) -> None:
        collab = self._collaborator(folder_id, user_id)
        if not actor_role.includes(collab.role):
            raise RoleAboveOwnError
        self._check_keeps_an_admin(collab)
        self.session.delete(collab)
        self.session.commit()

    def leave_folder(self, folder_id: UUID4, user_id: UUID4) -> None:
        """Remove the caller from the folder. Open to every role, since it
        only gives up the caller's own access; the last admin cannot leave."""
        collab = self._collaborator(folder_id, user_id)
        self._check_keeps_an_admin(collab)
        self.session.delete(collab)
        self.session.commit()

    def update_collaborator_role(
        self,
        folder_id: UUID4,
        user_id: UUID4,
        role: CollaboratorRole,
        actor_role: CollaboratorRole,
    ) -> CollaboratorPublic:
        collab = self._collaborator(folder_id, user_id)
        if not (actor_role.includes(collab.role) and actor_role.includes(role)):
            raise RoleAboveOwnError
        if role is not CollaboratorRole.ADMIN:
            self._check_keeps_an_admin(collab)
        collab.role = role
        self.session.commit()
        self.session.refresh(collab)
        return CollaboratorPublic.model_validate(collab)

    def get_collaborators(self, folder_id: UUID4) -> list[CollaboratorPublic]:
        statement = select(CollaboratorTable).where(
            CollaboratorTable.folder_id == folder_id
        )
        collabs = self.session.execute(statement).scalars().all()
        return [CollaboratorPublic.model_validate(c) for c in collabs]

    # ==================== Project Methods ====================

    def create_project(
        self,
        folder_id: UUID4,
        title: str,
        owner_id: UUID4,
        default_language: LanguageCode = "EN",
        interview_config: InterviewConfig | None = None,
        project_id: UUID4 | None = None,
    ) -> UUID4:
        project_kwargs = {}

        if project_id:
            project_kwargs["id"] = project_id

        project = ProjectTable(
            folder_id=folder_id,
            title=title,
            owner_id=owner_id,
            **project_kwargs,
        )

        self.session.add(project)
        self.session.flush()

        # New projects start with a guide containing one empty question so
        # the editor has something to fill in.
        self.session.add(
            ProjectContentTable(
                project_id=project.id,
                languages=[default_language],
                default_language=default_language,
                guide=LocalizedInterviewGuide(
                    question_sections=[
                        LocalizedQuestionSection(questions=[LocalizedQuestion()])
                    ]
                ),
                config=interview_config or InterviewConfig(),
            )
        )
        SampleRepository(self.session).ensure_default(project.id)
        self.session.commit()

        return project.id

    def clone_project(
        self,
        project_id: UUID4,
        owner_id: UUID4,
        version_id: UUID4 | None = None,
        *,
        title: str | None = None,
    ) -> ProjectPublic:
        """
        Copies a project with its content and test setups, but not its
        interviews, test runs or version history.

        The content is the draft's, or that of `version_id`, one of the
        project's versions (NoResultFound otherwise). The copy starts
        unpublished, with one `manual` version holding what it was copied
        from: a version describes interviews the project ran, and the copy
        has run none. `cloned_from_*` record where it came from.
        """
        versions = VersionRepository(self.session)
        # Checked before anything is written: the title loop below rolls back.
        if version_id is not None:
            versions._version(project_id, version_id)

        # 1. Load the original project
        orig_project = self.session.execute(
            select(ProjectTable).where(ProjectTable.id == project_id)
        ).scalar_one()

        # 2. Create the new project. Active whatever the original's status:
        # a copy of a closed study is usually its next round, and an inactive
        # copy would refuse respondents once published.
        base_title = orig_project.title

        copy_attempt = 0
        new_project: ProjectTable | None = None

        while True:
            if title is not None:
                clone_title = title
            elif copy_attempt == 0:
                clone_title = f"{base_title} (Copy)"
            else:
                clone_title = f"{base_title} (Copy {copy_attempt + 1})"

            new_project = ProjectTable(
                folder_id=orig_project.folder_id,
                title=clone_title,
                status=ProjectStatus.ACTIVE,
                owner_id=owner_id,
                cloned_from_project_id=project_id,
                cloned_from_version_id=version_id,
            )

            self.session.add(new_project)

            try:
                self.session.flush()
                break
            except IntegrityError as exc:
                self.session.rollback()
                constraint_name = getattr(
                    getattr(exc.orig, "diag", None), "constraint_name", None
                )
                if constraint_name != "title" and str(exc.orig) != (
                    "UNIQUE constraint failed: project.title, project.folder_id"
                ):
                    raise
                if title is not None:
                    raise AppError(
                        "A project with this title already exists in this folder.",
                        status=409,
                    ) from exc
                copy_attempt += 1

        assert new_project is not None

        # 3. Copy the content, languages and all, and keep it as the copy's
        # first version
        source = (
            self._content(project_id)
            if version_id is None
            else versions._version(project_id, version_id)
        )
        content = ProjectContentTable(project_id=new_project.id)
        copy_content(source, content)
        self.session.add(content)
        self.session.flush()
        versions.snapshot(
            new_project.id,
            ContentVersionKind.MANUAL,
            label=_copied_from_label(base_title, source),
            user_id=owner_id,
        )
        SampleRepository(self.session).copy_all(project_id, new_project.id)
        # A source with no samples (made before they existed, never repaired)
        # still gives the copy its default.
        SampleRepository(self.session).ensure_default(new_project.id)

        # 4. Copy all test setups (configurations only, not their runs/interviews)
        test_setups = (
            self.session.execute(
                select(TestSetupTable).where(TestSetupTable.project_id == project_id)
            )
            .scalars()
            .all()
        )

        for setup in test_setups:
            new_setup = TestSetupTable(
                project_id=new_project.id,
                name=setup.name,
                type=setup.type,
                language=setup.language,
                n_interviews=setup.n_interviews,
                answering_model=setup.answering_model,
                delay_before_answers=setup.delay_before_answers,
                background_info=setup.background_info,
                fixed_answers=setup.fixed_answers,
                fixed_personas=setup.fixed_personas,
            )
            self.session.add(new_setup)

        self.session.commit()

        return ProjectPublic.model_validate(new_project)

    def get_projects(
        self,
        folder_id: UUID4,
        include_available_languages: bool = False,
        include_interview_count: bool = False,
    ) -> list[ProjectPublic]:
        return self._get_projects(
            self.session,
            folder_id,
            include_available_languages,
            include_interview_count,
        )

    def _get_projects(
        self,
        session: Session,
        folder_id: UUID4,
        include_available_languages: bool = False,
        include_interview_count: bool = False,
    ) -> list[ProjectPublic]:
        statement = select(ProjectTable).where(ProjectTable.folder_id == folder_id)
        projects = session.execute(statement).scalars().all()
        result = []
        for project in projects:
            # Convert to dict for manipulation
            project_dict = ProjectPublic.model_validate(project).model_dump()

            # Add optional computed fields
            if include_available_languages:
                project_dict["available_languages"] = (
                    self.get_available_languages_optimized(project.id)
                )

            if include_interview_count:
                project_dict["n_interviews"] = self.get_interview_count_optimized(
                    project.id
                )

            result.append(ProjectPublic.model_validate(project_dict))

        return result

    def project_exists(self, project_id: UUID4) -> bool:
        return bool(
            self.session.scalar(select(exists().where(ProjectTable.id == project_id)))
        )

    def get_project(self, project_id: UUID4) -> ProjectPublic:
        project = self.session.execute(
            select(ProjectTable).where(ProjectTable.id == project_id)
        ).scalar_one()

        public_project = ProjectPublic.model_validate(project)
        public_project.available_languages = self.get_available_languages_optimized(
            project.id
        )

        return public_project

    def change_project_status(
        self,
        project_id: UUID4,
        status: ProjectStatus,
    ):
        statement = (
            update(ProjectTable)
            .where(ProjectTable.id == project_id)
            .values(status=status)
        )
        self.session.execute(statement)
        self.session.commit()

    def set_project_archived(self, project_id: UUID4, archived: bool) -> None:
        """Archive or unarchive a project. Archiving is not an edit -- the
        dashboard sorts by `last_updated`, and an archived project jumping to
        the top would be the opposite of putting it away -- so it keeps it."""
        self.session.execute(
            update(ProjectTable)
            .where(ProjectTable.id == project_id)
            .values(
                archived_at=now() if archived else None,
                last_updated=ProjectTable.last_updated,
            )
        )
        self.session.commit()

    def set_experiment_only(self, project_id: UUID4, experiment_only: bool) -> None:
        self.session.execute(
            update(ProjectTable)
            .where(ProjectTable.id == project_id)
            .values(experiment_only=experiment_only)
        )
        self.session.commit()

    def update_project_title(
        self,
        project_id: UUID4,
        title: str,
    ):
        statement = (
            update(ProjectTable)
            .where(ProjectTable.id == project_id)
            .values(title=title)
        )
        self.session.execute(statement)
        self.session.commit()

    def move_project(self, project_id: UUID4, folder_id: UUID4):
        """Move a project into another folder.

        Raises IntegrityError if the target folder already holds a project with
        the same title (the ("title", "folder_id") unique constraint).
        """
        statement = (
            update(ProjectTable)
            .where(ProjectTable.id == project_id)
            .values(folder_id=folder_id)
        )
        try:
            self.session.execute(statement)
            self.session.commit()
        except IntegrityError:
            self.session.rollback()
            raise

    def delete_project(self, project_id: UUID4):
        self.session.execute(
            delete(ProjectTable)
            .where(ProjectTable.id == project_id)
            .returning(ProjectTable.id)
        ).scalar_one()
        self.session.commit()

    # ==================== Localization Methods ====================

    def _source(
        self, project_id: UUID4, source: ContentSource
    ) -> ProjectContentTable | ProjectContentVersionTable:
        """The draft, the published version or a given version of the
        project's content. Raises NotPublishedError for "published" when
        nothing is, and NoResultFound for a version that is not this
        project's."""
        if source == "draft":
            return self._content(project_id)
        if source == "published":
            version = self._content(project_id).published_version
            if version is None:
                raise NotPublishedError("This study has not been published yet.")
            return version
        return self.session.execute(
            select(ProjectContentVersionTable).where(
                ProjectContentVersionTable.id == source,
                ProjectContentVersionTable.project_id == project_id,
            )
        ).scalar_one()

    def get_project_localization(
        self,
        project_id: UUID4,
        language: LanguageCode,
        *,
        source: ContentSource = "draft",
        or_default: bool = False,
    ) -> ProjectLocalizationPublic:
        """The project as respondents in `language` get it: the content
        rendered in that language, untranslated text in the default's.

        `source` picks what is rendered: the draft (the editor's previews and
        test interviews' snapshots go through their version id), the
        published version (respondents) or a version by id.

        Raises NoResultFound if that content does not offer `language`, unless
        `or_default`, which renders its default language instead.
        """
        content = self._source(project_id, source)
        # Respondents are offered what is not in progress; a test, running the
        # draft or its snapshot, may try a language that still is.
        offered = content.offered if source == "published" else content.languages
        if or_default and language not in offered:
            language = content.default_language
        self._require_language(content, language, offered)
        fallback = [content.default_language]
        return ProjectLocalizationPublic(
            project_id=project_id,
            content_version_id=None
            if isinstance(content, ProjectContentTable)
            else content.id,
            language=language,
            interview_guide=content.guide.render(language, fallback),
            consent=None
            if content.consent is None
            else content.consent.render(language, fallback),
            welcome=None
            if content.welcome is None
            else content.welcome.render(language, fallback),
            prompt_overrides=dict(content.prompt_overrides),
            agent_configs=content.agent_configs,
            config=content.config,
        )

    @staticmethod
    def _require_language(
        content: ProjectContentTable | ProjectContentVersionTable,
        language: LanguageCode,
        offered: Iterable[LanguageCode] | None = None,
    ):
        if language not in (content.languages if offered is None else offered):
            raise NoResultFound(
                f"Project {content.project_id} does not offer {language}."
            )

    async def add_project_language(
        self, project_id: UUID4, language: LanguageCode, translate: bool
    ) -> list[ProjectLanguage]:
        """Offer `language`, machine-translating the content's text into it
        from the default language if `translate`. Adding one already offered
        changes nothing."""
        content = self._content(project_id)
        if language not in content.languages:
            content.languages = [*content.languages, language]
            # In progress until someone marks it ready: untranslated, or only
            # machine-translated, it should neither reach respondents nor
            # block publishing everything else.
            content.languages_in_progress = [*content.languages_in_progress, language]
            # Committed before translating: an LLM call holding SQLite's
            # write lock would make every other write wait on it, the
            # editors' rooms included.
            self.session.commit()
            if translate:
                await self._translate_missing(project_id, language)
        self.session.commit()

        return self.get_available_languages_optimized(project_id)

    def remove_project_language(
        self, project_id: UUID4, language: LanguageCode
    ) -> list[ProjectLanguage]:
        """Stop offering `language`, and delete its text.

        Refuses to remove the default language or the last remaining one:
        either would leave the project without a fallback language, which the
        interview and translation paths assume exists.
        """
        content = self._content(project_id)
        self._require_language(content, language)

        if len(content.languages) <= 1:
            raise ProjectLanguageError("A project must keep at least one language.")

        if language == content.default_language:
            raise ProjectLanguageError(
                f"{get_language_dict(language)['name']} is the project's default "
                "language. Pick a different default before removing it."
            )

        # In one write with the list, so no text outlives its language: kept,
        # it would come back as a stale translation if the language were
        # re-added.
        content.languages = [lang for lang in content.languages if lang != language]
        content.languages_in_progress = [
            lang for lang in content.languages_in_progress if lang != language
        ]
        content.guide = _without_language(content.guide, language)
        if content.consent is not None:
            content.consent = _without_language(content.consent, language)
        if content.welcome is not None:
            content.welcome = _without_language(content.welcome, language)
        content.emails = _without_language(content.emails, language)
        self.session.commit()

        return self.get_available_languages_optimized(project_id)

    def set_default_language(
        self, project_id: UUID4, language: LanguageCode
    ) -> list[ProjectLanguage]:
        """Make `language`, which the project must offer, its default."""
        content = self._content(project_id)
        if language not in content.languages:
            raise ProjectLanguageError(
                f"The project has no {get_language_dict(language)['name']} "
                "localization, so it cannot be the default. Add the language first."
            )

        if language in content.languages_in_progress:
            raise ProjectLanguageError(
                f"{get_language_dict(language)['name']} is still in progress. "
                "Mark it ready before making it the default."
            )

        content.default_language = language
        self.session.commit()

        return self.get_available_languages_optimized(project_id)

    def set_language_in_progress(
        self, project_id: UUID4, language: LanguageCode, in_progress: bool
    ) -> list[ProjectLanguage]:
        """Mark a language the project offers as still being translated, or
        as ready.

        In progress, it stays in the draft -- editors and test interviews use
        it -- but publishing neither offers it to respondents nor requires it to
        be complete. Refuses the default language, which every other one falls
        back to.
        """
        content = self._content(project_id)
        self._require_language(content, language)
        if in_progress and language == content.default_language:
            raise ProjectLanguageError(
                f"{get_language_dict(language)['name']} is the project's default "
                "language, which respondents always get. Pick a different "
                "default first."
            )

        rest = [lang for lang in content.languages_in_progress if lang != language]
        content.languages_in_progress = [*rest, language] if in_progress else rest
        self.session.commit()

        return self.get_available_languages_optimized(project_id)

    async def translate_missing(
        self, project_id: UUID4, language: LanguageCode
    ) -> ProjectContentTable:
        """Translate whatever text the guide, consent and welcome lack in
        `language` from the default language, leaving what it has alone.

        Not the participant emails: they are HTML with Jinja placeholders,
        which the string translator does not preserve.
        """
        self._require_language(self._content(project_id), language)
        await self._translate_missing(project_id, language)
        return self._content(project_id)

    async def _translate_missing(self, project_id: UUID4, language: LanguageCode):
        """Translate the guide, consent and welcome as they stand, then merge
        the translation into them as they stand *after*, and commit.

        The LLM call takes long enough for editors to save meanwhile (their
        rooms write these columns every couple of seconds), and writing the
        translated copies whole would undo whatever they saved. Where an
        editor changed the same text in the meantime, the editor's is kept.
        """
        content = self._content(project_id)
        # This session may have loaded the row before a room last saved it.
        self.session.refresh(content)
        # Dumped now: the translator may change what it is given in place.
        before = {name: _dump(getattr(content, name)) for name in _TRANSLATED}
        kwargs = {
            "target": language,
            "source": content.default_language,
            "model": app_settings.services.translation.model,
        }

        async def maybe[T: (LocalizedConsent, LocalizedWelcome)](part: T | None):
            return None if part is None else await translate_missing(part, **kwargs)

        translated = await asyncio.gather(
            translate_missing(content.guide, **kwargs),
            maybe(content.consent),
            maybe(content.welcome),
        )
        self.session.refresh(content)
        for name, value in zip(_TRANSLATED, translated, strict=True):
            current = getattr(content, name)
            setattr(content, name, _merge_translation(before[name], current, value))
        self.session.commit()

    def get_default_language(self, project_id: UUID4) -> LanguageCode:
        """The project's default language, without loading its content."""
        statement = select(ProjectContentTable.default_language).where(
            ProjectContentTable.project_id == project_id
        )
        return self.session.execute(statement).scalar_one()

    def get_available_languages_optimized(
        self, project_id: uuid.UUID, source: ContentSource = "draft"
    ) -> list[ProjectLanguage]:
        """The languages the project offers, without loading its content when
        they are the draft's. Respondents get the published version's: a
        language added to the draft is not theirs until it is published."""
        if source != "draft":
            version = self._source(project_id, source)
            offered = version.offered if source == "published" else version.languages
            return _sorted_project_languages(
                offered, version.default_language, version.languages_in_progress
            )
        row = self.session.execute(
            select(
                ProjectContentTable.languages,
                ProjectContentTable.default_language,
                ProjectContentTable.languages_in_progress,
            ).where(ProjectContentTable.project_id == project_id)
        ).one()
        return _sorted_project_languages(
            row.languages, row.default_language, row.languages_in_progress
        )

    def get_interview_count_optimized(
        self, project_id: uuid.UUID, exclude_tests: bool = True
    ) -> int:
        """
        Get interview count without loading the full project.
        Optimized query that only counts interviews.
        """

        statement = self.session.query(func.count(InterviewTable.id)).filter(
            InterviewTable.project_id == project_id
        )

        if exclude_tests:
            statement = statement.filter(
                InterviewTable.type == InterviewType.DISTRIBUTED
            )

        return statement.scalar() or 0

    # ==================== Interview Guide / Config Methods ====================

    def _content(
        self,
        project_id: UUID4,
        revision: int | None = None,
        part: ContentPart | None = None,
    ) -> ProjectContentTable:
        """The draft. With `revision`, for writing `part`: raises
        ContentRevisionError unless that part is still at it, so a save based
        on what someone else has since changed is refused, not applied."""
        statement = select(ProjectContentTable).where(
            ProjectContentTable.project_id == project_id
        )
        content = self.session.execute(statement).scalar_one()
        if revision is not None and (current := content.revision_of(part)) != revision:
            raise ContentRevisionError(revision, current, part)
        return content

    def get_revision(self, project_id: UUID4, part: ContentPart) -> int:
        """`part`'s revision, what `If-Match` must carry to write it."""
        return self.session.execute(
            select(getattr(ProjectContentTable, part.revision_column)).where(
                ProjectContentTable.project_id == project_id
            )
        ).scalar_one()

    def get_guide(self, project_id: UUID4) -> LocalizedInterviewGuide:
        return self._content(project_id).guide

    def update_guide(
        self,
        project_id: UUID4,
        guide: LocalizedInterviewGuide,
        revision: int | None = None,
    ):
        content = self._content(project_id, revision, ContentPart.GUIDE)
        _require_offered_languages(content, guide)
        content.guide = guide
        self.session.commit()

    def get_interview_config(
        self, project_id: UUID4, source: ContentSource = "draft"
    ) -> InterviewConfig:
        """The interview config of the draft, the published version or a
        given version (`_source`)."""
        return self._source(project_id, source).config

    def update_interview_config(
        self,
        project_id: UUID4,
        interview_config: InterviewConfig,
        revision: int | None = None,
    ):
        """Write the draft's interview config; with `revision`, refused
        unless the settings part is at it."""
        self._content(
            project_id, revision, ContentPart.SETTINGS
        ).config = interview_config
        self.session.commit()

    def get_external_param_values_for_interview(
        self,
        interview_id: UUID4,
    ) -> dict[str, Any] | None:
        statement = select(InterviewTable).where(InterviewTable.id == interview_id)
        interview = self.session.execute(statement).scalar_one()

        return interview.external_params

    def get_external_param_values_for_interviews(
        self,
        project_id: UUID4,
        interview_ids: Sequence[UUID4],
    ) -> dict[UUID4, dict[str, Any]]:
        """External param values per interview, keyed by interview id.

        Interviews without stored values are omitted.
        """
        if not interview_ids:
            return {}

        statement = select(InterviewTable.id, InterviewTable.external_params).where(
            InterviewTable.project_id == project_id,
            InterviewTable.id.in_(interview_ids),
        )

        return {
            interview_id: values
            for interview_id, values in self.session.execute(statement).all()
            if values
        }

    def get_external_params(self, project_id: UUID4) -> list[ExternalParam]:
        """The project's declared external param schema (empty if unset)."""
        statement = select(ProjectTable.external_params).where(
            ProjectTable.id == project_id
        )

        return self.session.execute(statement).scalar_one() or []

    def update_external_params(
        self,
        project_id: UUID4,
        external_params: list[ExternalParam],
    ):
        statement = (
            update(ProjectTable)
            .where(ProjectTable.id == project_id)
            .values(external_params=external_params)
        )
        self.session.execute(statement)
        self.session.commit()

    def update_redirects(
        self, project_id: UUID4, redirects: CompletionRedirects | None
    ) -> None:
        statement = (
            update(ProjectTable)
            .where(ProjectTable.id == project_id)
            .values(redirects=redirects)
        )
        self.session.execute(statement)
        self.session.commit()

    def get_agent_configs(
        self, project_id: UUID4, source: ContentSource = "draft"
    ) -> AgentConfigs:
        return self._source(project_id, source).agent_configs

    def update_agent_configs(
        self,
        project_id: UUID4,
        agent_configs: AgentConfigs,
        revision: int | None = None,
    ):
        self._content(
            project_id, revision, ContentPart.AGENTS
        ).agent_configs = agent_configs
        self.session.commit()

    # ==================== Consent / Welcome Methods ====================

    def get_consent(self, project_id: UUID4) -> LocalizedConsent | None:
        return self._content(project_id).consent

    def update_consent(
        self,
        project_id: UUID4,
        consent: LocalizedConsent | None,
        revision: int | None = None,
    ):
        content = self._content(project_id, revision, ContentPart.CONSENT)
        _require_offered_languages(content, consent)
        content.consent = consent
        self.session.commit()

    def get_welcome(self, project_id: UUID4) -> LocalizedWelcome | None:
        return self._content(project_id).welcome

    def update_welcome(
        self,
        project_id: UUID4,
        welcome: LocalizedWelcome | None,
        revision: int | None = None,
    ):
        content = self._content(project_id, revision, ContentPart.WELCOME)
        _require_offered_languages(content, welcome)
        content.welcome = welcome
        self.session.commit()

    # ============ Participant Email Template Methods ============

    def _email(
        self, project_id: UUID4, reminder: bool, source: ContentSource = "draft"
    ) -> ParticipantEmail:
        emails = self._source(project_id, source).emails
        return emails.reminder if reminder else emails.invite

    def _set_email(
        self,
        project_id: UUID4,
        reminder: bool,
        email: ParticipantEmail,
        revision: int | None,
    ):
        content = self._content(project_id, revision, ContentPart.EMAILS)
        emails = content.emails.model_copy(
            update={"reminder" if reminder else "invite": email}
        )
        _require_offered_languages(content, emails)
        content.emails = emails
        self.session.commit()

    def _email_in(
        self, project_id: UUID4, language: LanguageCode, reminder: bool
    ) -> tuple[str | None, str | None]:
        self._require_language(self._content(project_id), language)
        return self._email(project_id, reminder).get(language)

    def _emails_ordered(
        self, project_id: UUID4, reminder: bool, source: ContentSource
    ) -> list[tuple[LanguageCode, str | None, str | None]]:
        content = self._source(project_id, source)
        email = self._email(project_id, reminder, source)
        languages = sorted(
            # What is sent goes to languages respondents are offered.
            content.offered if source == "published" else content.languages,
            key=lambda language: (language != content.default_language, language),
        )
        return [(language, *email.get(language)) for language in languages]

    def get_participant_email_template(
        self, project_id: UUID4, language: LanguageCode
    ) -> tuple[str | None, str | None]:
        """Return (subject, template) of the invitation in `language`."""
        return self._email_in(project_id, language, reminder=False)

    def set_participant_email_template(
        self,
        project_id: UUID4,
        language: LanguageCode,
        subject: str | None,
        template: str | None,
        revision: int | None = None,
    ) -> None:
        email = self._email(project_id, reminder=False)
        self._set_email(
            project_id, False, email.set(language, subject, template), revision
        )

    def get_participant_email_templates_ordered(
        self,
        project_id: UUID4,
        source: ContentSource = "published",
    ) -> list[tuple[LanguageCode, str | None, str | None]]:
        """Return (language, subject, template) of the invitation for every
        language `source` offers, the default first. The published version's
        by default: this is what is sent."""
        return self._emails_ordered(project_id, reminder=False, source=source)

    # ====== Participant Reminder Email Template Methods ======

    def get_participant_reminder_email_template(
        self, project_id: UUID4, language: LanguageCode
    ) -> tuple[str | None, str | None]:
        """Return (subject, template) of the reminder email in `language`."""
        return self._email_in(project_id, language, reminder=True)

    def set_participant_reminder_email_template(
        self,
        project_id: UUID4,
        language: LanguageCode,
        subject: str | None,
        template: str | None,
        revision: int | None = None,
    ) -> None:
        email = self._email(project_id, reminder=True)
        self._set_email(
            project_id, True, email.set(language, subject, template), revision
        )

    def get_participant_reminder_email_templates_ordered(
        self,
        project_id: UUID4,
        source: ContentSource = "published",
    ) -> list[tuple[LanguageCode, str | None, str | None]]:
        """Return (language, subject, template) of the reminder email for every
        language `source` offers, the default first. The published version's
        by default: this is what is sent."""
        return self._emails_ordered(project_id, reminder=True, source=source)

    # ==================== Authorization Methods ====================

    def get_user_role_on_folder(
        self, user_id: UUID4, folder_id: UUID4
    ) -> CollaboratorRole | None:
        """Get user's role on a folder, or None if no access."""
        statement = select(CollaboratorTable).where(
            CollaboratorTable.folder_id == folder_id,
            CollaboratorTable.user_id == user_id,
        )
        collab = self.session.execute(statement).scalar_one_or_none()
        return collab.role if collab else None

    def get_user_role_on_project(
        self, user_id: UUID4, project_id: UUID4
    ) -> CollaboratorRole | None:
        """Get user's role on a project via its folder."""
        statement = (
            select(CollaboratorTable.role)
            .join(
                ProjectFolderTable, CollaboratorTable.folder_id == ProjectFolderTable.id
            )
            .join(ProjectTable, ProjectTable.folder_id == ProjectFolderTable.id)
            .where(
                ProjectTable.id == project_id,
                CollaboratorTable.user_id == user_id,
            )
        )
        return self.session.execute(statement).scalar_one_or_none()

    def can_moderate_project(
        self, user_id: UUID4, project_id: UUID4, scope: Scope
    ) -> bool:
        """Whether the user may act on other people's contributions here."""
        return can_moderate_project(self.session, user_id, project_id, scope)

    def is_project_owner(self, user_id: UUID4, project_id: UUID4) -> bool:
        """Check if a user is the owner of a project."""
        result = self.session.execute(
            select(ProjectTable.id).where(
                ProjectTable.id == project_id,
                ProjectTable.owner_id == user_id,
            )
        ).scalar_one_or_none()
        return result is not None

    def is_project_owner_demo_user(self, project_id: UUID4):
        project = self.session.execute(
            select(ProjectTable).where(ProjectTable.id == project_id)
        ).scalar_one()

        return project.owner.scope == Scope.DEMO

    def test_share_nonce(self, project_id: UUID4) -> str | None:
        """What shared test links must carry to be accepted; None while none is."""
        return self.session.execute(
            select(ProjectTable.test_share_nonce).where(ProjectTable.id == project_id)
        ).scalar_one()

    def ensure_test_share_nonce(self, project_id: UUID4) -> str:
        """The nonce for a new shared test link: the current one, so links
        already handed out stay valid, or a fresh one after a revoke."""
        if nonce := self.test_share_nonce(project_id):
            return nonce
        nonce = secrets.token_urlsafe(16)
        self.session.execute(
            update(ProjectTable)
            .where(ProjectTable.id == project_id)
            .values(test_share_nonce=nonce)
        )
        self.session.commit()
        return nonce

    def revoke_test_shares(self, project_id: UUID4) -> None:
        """End every shared test link of the project handed out so far."""
        self.session.execute(
            update(ProjectTable)
            .where(ProjectTable.id == project_id)
            .values(test_share_nonce=None)
        )
        self.session.commit()
