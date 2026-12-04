"""Versions of a project's content: publish, snapshot, restore, prune.

The draft is `projectcontent`; a version is an immutable copy of its content
columns (`ContentColumns`) in `projectcontentversion`. Respondents read the
version `projectcontent.published_version_id` points at, test interviews a
snapshot of the draft, and the editor the draft itself.

The versions interviews run -- published ones and test snapshots -- also hold
their content frozen for the runtime version they run on
(`app/runtime/payloads.py`), confirmed by that version's worker when they are
written.
"""

import copy
import hashlib
import json
from typing import Any

from pydantic import UUID4, BaseModel
from pydantic_core import to_jsonable_python
from sqlalchemy import delete, exists, func, or_, select

from ainterviewer.agents.config import AgentConfigs
from ainterviewer.settings import settings as lib_settings
from ainterviewer.utils import get_language_dict

from ...distribution import (
    SPEECH,
    describe_uses,
    switch_test_only,
    uses_of_test_only,
)
from ...runtime.payloads import freeze
from ...schemas.content import (
    ContentDraftPublic,
    ContentStatus,
    ContentVersionPublic,
    ContentVersionSummaryPublic,
)
from ...types import ContentError, ContentPart, ContentVersionKind, blocking
from ..tables import (
    ContentColumns,
    InterviewTable,
    ProjectContentTable,
    ProjectContentVersionTable,
)
from ..versioning import FIRST_VERSION, Bump, SemVer, bumped, classify, format_semver
from .base import BaseRepository
from .content_doc import ContentDocRepository
from .errors import (
    ContentRevisionError,
    NotDistributableError,
    NotPublishedError,
    PublishError,
)
from .runtime import RuntimeRepository

#: What the publish refusal calls a part whose doc has errors.
_PAGE_NAMES = {
    ContentPart.GUIDE: "guide",
    ContentPart.CONSENT: "consent",
    ContentPart.WELCOME: "welcome page",
}


def _write_first(errors: dict[ContentPart, list[ContentError]]) -> str:
    """Why publishing waits on what the draft is saved without: the welcome
    page's contact box, missing a valid email; questions with no text."""
    sentences = []
    if welcome := errors.get(ContentPart.WELCOME):
        # "Enter a contact email address."
        sentences.append(
            f"{welcome[0].message.removesuffix('.')} on the welcome page, or stop "
            "showing the contact box, before publishing."
        )
    if guide := errors.get(ContentPart.GUIDE):
        them = (
            "the question, or delete it"
            if len(guide) == 1
            else ("the questions, or delete them")
        )
        sentences.append(
            " ".join(e.message for e in guide) + f" Write {them}, before publishing."
        )
    return " ".join(sentences)


#: Automatic versions kept per project by `prune`, newest first. Ones an
#: interview runs on, and the published one, are kept beyond it.
KEEP_AUTOMATIC_VERSIONS = 20


def _test_only(source: ContentColumns) -> dict[str, str]:
    """`uses_of_test_only` for `source`'s agents and interview config."""
    return uses_of_test_only(source.agent_configs, source.config)


def content_hash(source: ContentColumns) -> str:
    """sha256 of the content columns' canonical JSON, as the models dump it.

    Compares content, not bytes stored: two rows holding the same content hash
    the same whichever wrote them. It does change when the library adds a
    field to a model, so a stored hash only dedupes; `has_unpublished_changes`
    recomputes both sides.
    """
    payload = {
        field: to_jsonable_python(getattr(source, field))
        for field in ContentColumns.CONTENT_FIELDS
    }
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _copied(value: Any) -> Any:
    return (
        value.model_copy(deep=True)
        if isinstance(value, BaseModel)
        else copy.deepcopy(value)
    )


def copy_content(source: ContentColumns, target: ContentColumns) -> None:
    """Write `source`'s content columns onto `target`, as copies."""
    for field in ContentColumns.CONTENT_FIELDS:
        setattr(target, field, _copied(getattr(source, field)))


def missing_text(source: ContentColumns) -> dict[str, list[str]]:
    """Per offered language, the paths of the text it lacks: written in some
    language, but not in it. Languages lacking nothing are left out, and so
    are those in progress: respondents are not offered them, so they do not
    hold back publishing the rest."""
    parts = {
        "guide": source.guide,
        "consent": source.consent,
        "welcome": source.welcome,
        "emails": source.emails,
    }
    missing: dict[str, list[str]] = {}
    for language in source.offered:
        paths = [
            f"{name}.{path}"
            for name, part in parts.items()
            if part is not None
            for path, text in part.texts()
            if not text.get(language) and any(text.values())
        ]
        if paths:
            missing[language] = paths
    return missing


def _content_fields(source: ContentColumns) -> dict[str, Any]:
    """`source`'s columns, as `ContentPublic` takes them."""
    return {
        "languages": list(source.languages),
        "default_language": source.default_language,
        "languages_in_progress": list(source.languages_in_progress),
        "guide": source.guide,
        "consent": source.consent,
        "welcome": source.welcome,
        "emails": source.emails,
        "agent_configs": source.agent_configs,
        "prompt_overrides": dict(source.prompt_overrides),
    }


def _semver_of(version: ProjectContentVersionTable) -> SemVer:
    assert version.major is not None
    return (version.major, version.minor or 0, version.patch or 0)


class VersionRepository(BaseRepository):
    """Versions of a project's content. See the module docstring."""

    # ==================== Reading ====================

    def _content(self, project_id: UUID4) -> ProjectContentTable:
        return self.session.execute(
            select(ProjectContentTable).where(
                ProjectContentTable.project_id == project_id
            )
        ).scalar_one()

    def _version(
        self, project_id: UUID4, version_id: UUID4
    ) -> ProjectContentVersionTable:
        """The version, if it is this project's; NoResultFound otherwise."""
        return self.session.execute(
            select(ProjectContentVersionTable).where(
                ProjectContentVersionTable.id == version_id,
                ProjectContentVersionTable.project_id == project_id,
            )
        ).scalar_one()

    def published(self, project_id: UUID4) -> ProjectContentVersionTable:
        """What respondents get. Raises NotPublishedError if nothing is."""
        version = self._content(project_id).published_version
        if version is None:
            raise NotPublishedError("This study has not been published yet.")
        return version

    def is_published(self, project_id: UUID4) -> bool:
        return self._content(project_id).published_version_id is not None

    def check_distributable(self, project_id: UUID4) -> None:
        """Raise NotDistributableError unless a distributed interview may
        start on the published version (app/distribution.py), and
        NotPublishedError if nothing is published."""
        content = self._content(project_id)
        if content.published_version is None:
            raise NotPublishedError("This study has not been published yet.")
        if _test_only(content.published_version):
            raise NotDistributableError(
                "This study is not open to respondents right now."
            )

    def published_agent_configs(self, project_id: UUID4) -> AgentConfigs | None:
        """The agent configs distributed interviews run on: the published
        version's, None while nothing is published."""
        version = self._content(project_id).published_version
        return version.agent_configs if version is not None else None

    def frozen(
        self, project_id: UUID4, version_id: UUID4
    ) -> tuple[str, dict[str, Any]]:
        """The runtime version a version runs on, and its content frozen for
        it. Every version an interview runs has both."""
        version = self._version(project_id, version_id)
        if version.runtime_version is None or version.runtime_payload is None:
            raise ValueError(
                f"Version {version.version_no} of project {project_id} is not "
                "frozen for a runtime version"
            )
        return version.runtime_version, version.runtime_payload

    def check_revision(
        self, project_id: UUID4, revision: int, part: ContentPart | None = None
    ) -> None:
        """Raise ContentRevisionError unless `part` of the draft is at
        `revision`. The overall revision by default: what publishing and
        restoring cover is every part."""
        current = self._content(project_id).revision_of(part)
        if current != revision:
            raise ContentRevisionError(revision, current, part)

    def _summary(
        self,
        version: ProjectContentVersionTable,
        content: ProjectContentTable,
        draft_digest: str | None = None,
    ) -> ContentVersionSummaryPublic:
        """`draft_digest` is `content_hash(content)`, passed in when
        summarising many versions against the same draft."""
        author = version.created_by
        if draft_digest is None:
            draft_digest = content_hash(content)
        return ContentVersionSummaryPublic(
            id=version.id,
            version_no=version.version_no,
            kind=version.kind,
            semver=None
            if version.major is None
            else format_semver(_semver_of(version)),
            label=version.label,
            created_at=version.created_at,
            created_by_id=version.created_by_id,
            created_by_name=None
            if author is None
            else " ".join(filter(None, (author.first_name, author.last_name))),
            is_published=version.id == content.published_version_id,
            # Recomputed rather than read from the stored hash, which a
            # library upgrade that adds a field would leave stale.
            matches_draft=content_hash(version) == draft_digest,
            languages=version.languages,
            default_language=version.default_language,
            languages_in_progress=list(version.languages_in_progress),
        )

    def list_versions(
        self, project_id: UUID4, limit: int, offset: int
    ) -> tuple[list[ContentVersionSummaryPublic], int]:
        """The project's versions, newest first, and how many there are."""
        content = self._content(project_id)
        digest = content_hash(content)
        versions = self.session.execute(
            select(ProjectContentVersionTable)
            .where(ProjectContentVersionTable.project_id == project_id)
            .order_by(ProjectContentVersionTable.version_no.desc())
            .limit(limit)
            .offset(offset)
        ).scalars()
        total = self.session.execute(
            select(func.count(ProjectContentVersionTable.id)).where(
                ProjectContentVersionTable.project_id == project_id
            )
        ).scalar_one()
        return [self._summary(v, content, digest) for v in versions], total

    def get_version(self, project_id: UUID4, version_id: UUID4) -> ContentVersionPublic:
        version = self._version(project_id, version_id)
        summary = self._summary(version, self._content(project_id))
        return ContentVersionPublic(
            **{**summary.model_dump(), **_content_fields(version)}
        )

    def get_draft(self, project_id: UUID4) -> ContentDraftPublic:
        content = self._content(project_id)
        return ContentDraftPublic(revision=content.revision, **_content_fields(content))

    def _latest_semver(self, project_id: UUID4) -> SemVer | None:
        """The highest version published so far, None if none ever was."""
        row = self.session.execute(
            select(
                ProjectContentVersionTable.major,
                ProjectContentVersionTable.minor,
                ProjectContentVersionTable.patch,
            )
            .where(
                ProjectContentVersionTable.project_id == project_id,
                ProjectContentVersionTable.major.is_not(None),
            )
            .order_by(
                ProjectContentVersionTable.major.desc(),
                ProjectContentVersionTable.minor.desc(),
                ProjectContentVersionTable.patch.desc(),
            )
            .limit(1)
        ).one_or_none()
        return None if row is None else (row.major, row.minor, row.patch)

    def _pending(self, content: ProjectContentTable) -> tuple[Bump, SemVer]:
        """What publishing the draft now would bump, and the version it would
        get. Numbered on from the highest published, not from the current
        one, so republishing restored content still moves forward."""
        published = content.published_version
        latest = self._latest_semver(content.project_id)
        if latest is None:
            return Bump.MAJOR, FIRST_VERSION
        if published is None:
            # Published before, but that version is gone: treat as major.
            return Bump.MAJOR, bumped(latest, Bump.MAJOR)
        bump = classify(published, content)
        return bump, bumped(latest, bump)

    def status(self, project_id: UUID4) -> ContentStatus:
        content = self._content(project_id)
        published = content.published_version
        bump, next_semver = self._pending(content)
        summary = None if published is None else self._summary(published, content)
        return ContentStatus(
            revision=content.revision,
            published=summary,
            has_unpublished_changes=summary is None or not summary.matches_draft,
            pending_bump=bump.label,
            languages_in_progress=list(content.languages_in_progress),
            next_semver=format_semver(next_semver),
            missing=missing_text(content),
            doc_errors=self._doc_errors(project_id),
            test_only=_test_only(content),
            published_test_only=({} if published is None else _test_only(published)),
        )

    def _doc_errors(self, project_id: UUID4) -> dict[ContentPart, list[ContentError]]:
        return ContentDocRepository(self.session).errors(project_id)

    # ==================== Writing ====================

    def _write(
        self,
        content: ProjectContentTable,
        kind: ContentVersionKind,
        label: str | None,
        user_id: UUID4 | None,
        digest: str,
    ) -> ProjectContentVersionTable:
        version_no = (
            self.session.execute(
                select(func.max(ProjectContentVersionTable.version_no)).where(
                    ProjectContentVersionTable.project_id == content.project_id
                )
            ).scalar_one()
            or 0
        ) + 1
        version = ProjectContentVersionTable(
            project_id=content.project_id,
            version_no=version_no,
            kind=kind,
            label=label,
            content_hash=digest,
            created_by_id=user_id,
        )
        copy_content(content, version)
        self.session.add(version)
        self.session.flush()
        return version

    def snapshot(
        self,
        project_id: UUID4,
        kind: ContentVersionKind,
        *,
        label: str | None = None,
        user_id: UUID4 | None = None,
    ) -> ProjectContentVersionTable:
        """A version holding the draft as it stands. Flushed, not committed.

        An automatic one reuses the newest version already holding the same
        content, so running ten tests on an unchanged draft writes one
        snapshot, and none at all when the draft is what was published. A
        manual or published one is always written: it records who saved what
        and when, which reusing an older row would lose.

        A version interviews run (`publish`, `test`) is frozen for the
        runtime version the draft publishes to, and a test reuses a version
        only if it was frozen for the same one, or not frozen yet. Raises
        `UnsupportedContent` and `RuntimeUnavailable` (app/runtime/payloads.py)
        before anything is written.
        """
        content = self._content(project_id)
        digest = content_hash(content)
        runs = kind in (ContentVersionKind.PUBLISH, ContentVersionKind.TEST)
        target = (
            RuntimeRepository(self.session).target_version(project_id) if runs else None
        )
        if kind.is_automatic:
            reusable = select(ProjectContentVersionTable).where(
                ProjectContentVersionTable.project_id == project_id,
                ProjectContentVersionTable.content_hash == digest,
            )
            if target is not None:
                reusable = reusable.where(
                    or_(
                        ProjectContentVersionTable.runtime_version == target,
                        ProjectContentVersionTable.runtime_version.is_(None),
                    )
                )
            existing = self.session.execute(
                reusable.order_by(ProjectContentVersionTable.version_no.desc()).limit(1)
            ).scalar_one_or_none()
            if existing is not None:
                if target is not None and existing.runtime_version is None:
                    # Frozen once, from the same content: the version itself
                    # does not change.
                    existing.runtime_payload = freeze(existing, target)
                    existing.runtime_version = target
                    self.session.flush()
                return existing

        payload = None if target is None else freeze(content, target)
        version = self._write(content, kind, label, user_id, digest)
        if target is not None:
            version.runtime_version = target
            version.runtime_payload = payload
            self.session.flush()
        if kind.is_automatic:
            self.prune(project_id)
        return version

    def save_version(
        self, project_id: UUID4, user_id: UUID4, label: str | None
    ) -> ContentVersionSummaryPublic:
        """Save the draft as a named version, without publishing it."""
        version = self.snapshot(
            project_id, ContentVersionKind.MANUAL, label=label, user_id=user_id
        )
        self.session.commit()
        return self._summary(version, self._content(project_id))

    def publish(
        self,
        project_id: UUID4,
        user_id: UUID4,
        label: str | None,
        bump: Bump | None = None,
        switch_models_to: str | None = None,
    ) -> ContentVersionSummaryPublic:
        """Make the draft what respondents get, numbered by how far it is from
        the published version (app/db/versioning.py).

        `bump` raises the computed bump -- a rewording that changes what a
        question means is a patch to the diff -- and is refused with
        PublishError if it would lower it. Refused too while an offered
        language lacks text: the respondent would get the default language's
        in its place. Publishing a draft identical to the published version
        changes nothing.

        `switch_models_to` first moves the agents on test-only models to that
        model in the draft (app/distribution.py), so it is published with the
        rest; refused unless respondents' answers may be sent to it.
        """
        content = self._content(project_id)
        if switch_models_to is not None:
            if lib_settings.llm.is_test_only(switch_models_to):
                raise PublishError(
                    f"{switch_models_to} is for test interviews only; choose a "
                    "model respondents' answers may be sent to.",
                    {},
                )
            switched = switch_test_only(content.agent_configs, switch_models_to)
            if switched != content.agent_configs:
                # Flushed now so the revisions move before the checks below,
                # and the version written is the switched draft.
                content.agent_configs = switched
                self.session.flush()
        if errors := self._doc_errors(project_id):
            if refused := [part for part, errs in errors.items() if blocking(errs)]:
                pages = " and ".join(
                    _PAGE_NAMES.get(part, part.value) for part in refused
                )
                raise PublishError(
                    f"Fix the problems in the {pages} before publishing: it would "
                    "publish them as they were before.",
                    {},
                )
            # Only what the draft is saved without (`skipped`).
            raise PublishError(_write_first(errors), {})
        # Saves refuse an empty question, but a guide no one has saved since
        # can still hold one: a new project's starts with one, for its editor
        # to discover the question settings on.
        if empty := content.guide.empty_question_errors():
            raise PublishError(
                " ".join(e.message for e in empty)
                + " Write the questions, or delete them, before publishing.",
                {},
            )
        if unwritten := content.guide.missing_end_message_errors():
            raise PublishError(
                " ".join(e.message for e in unwritten)
                + " Write the messages before publishing.",
                {},
            )
        if missing := missing_text(content):
            names = ", ".join(get_language_dict(lang)["name"] for lang in missing)
            raise PublishError(
                f"Translate everything into {names} before publishing.", missing
            )
        if test_only := _test_only(content):
            fixes = [
                f"choose {'other models' if len(agents) > 1 else 'another model'}"
                for agents in [[a for a in test_only if a != SPEECH]]
                if agents
            ]
            if SPEECH in test_only:
                fixes.append("turn off audio answers")
            raise PublishError(
                f"{describe_uses(test_only).capitalize()} "
                f"{'are' if len(test_only) > 1 else 'is'} set up for test "
                "interviews only, so respondents' answers may not be sent "
                f"there. {' or '.join(fixes).capitalize()} before publishing.",
                {},
                test_only,
            )
        published = content.published_version
        if published is not None and content_hash(published) == content_hash(content):
            # A switch that brought the draft back to what is published is
            # still the draft's change to keep.
            self.session.commit()
            return self._summary(published, content)

        computed, _ = self._pending(content)
        if bump is not None and bump < computed:
            raise PublishError(
                f"These changes need at least a {computed.name.lower()} version; "
                f"a {bump.name.lower()} one would hide them.",
                {},
            )
        semver = bumped(
            self._latest_semver(project_id) or (0, 0, 0),
            max(computed, bump or Bump.NONE),
        )

        version = self.snapshot(
            project_id, ContentVersionKind.PUBLISH, label=label, user_id=user_id
        )
        version.major, version.minor, version.patch = semver
        content.published_version_id = version.id
        self.session.commit()
        return self._summary(version, content)

    def restore(
        self, project_id: UUID4, version_id: UUID4, user_id: UUID4
    ) -> ProjectContentTable:
        """Replace the draft with a version's content, languages and all.

        The draft it replaces is kept as a `restore` version first, so a
        restore can itself be undone. Publishes nothing.
        """
        version = self._version(project_id, version_id)
        self.snapshot(
            project_id,
            ContentVersionKind.RESTORE,
            label=f"Before restoring version {version.version_no}",
            user_id=user_id,
        )
        content = self._content(project_id)
        copy_content(version, content)
        self.session.commit()
        return content

    def prune(self, project_id: UUID4, keep: int = KEEP_AUTOMATIC_VERSIONS) -> int:
        """Delete automatic versions beyond the newest `keep`, except the
        published one and any an interview runs on. Returns how many went.

        `publish` and `manual` versions are never deleted.
        """
        published_id = self._content(project_id).published_version_id
        automatic = [k for k in ContentVersionKind if k.is_automatic]
        surplus = (
            select(ProjectContentVersionTable.id)
            .where(
                ProjectContentVersionTable.project_id == project_id,
                ProjectContentVersionTable.kind.in_(automatic),
            )
            .order_by(ProjectContentVersionTable.version_no.desc())
            .offset(keep)
        )
        candidates = [
            version_id
            for version_id in self.session.execute(surplus).scalars()
            if version_id != published_id
        ]
        if not candidates:
            return 0
        referenced = exists().where(
            InterviewTable.content_version_id == ProjectContentVersionTable.id
        )
        result = self.session.execute(
            delete(ProjectContentVersionTable)
            .where(ProjectContentVersionTable.id.in_(candidates), ~referenced)
            .execution_options(synchronize_session=False)
        )
        return result.rowcount  # ty:ignore[missing-attribute]
