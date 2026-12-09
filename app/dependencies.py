import datetime
import logging
import secrets
import threading
from collections.abc import Generator
from dataclasses import dataclass
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Cookie, Depends, Header, HTTPException, Query, Response
from fastapi.security import APIKeyCookie, HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError
from pydantic import UUID4, ValidationError
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError, NoResultFound, SQLAlchemyError
from sqlalchemy.orm import Session

from ainterviewer.types import LanguageCode
from ainterviewer.utils import now

from .auth import AuthToken, InterviewToken, TestShareToken
from .db.crud import InterviewDataBase
from .db.sqlite import register_sqlite
from .db.utils import is_foreign_key_violation
from .errors import AppError
from .ratelimit import PARTNER_API
from .settings import app_settings
from .types import ApiScope, CollaboratorRole, ErrorCode, PreviewFeature, Scope

# from .websockets import WebSocketConnectionManager


logger = logging.getLogger(__name__)


class AuthError(HTTPException): ...


auth_cookie_scheme = APIKeyCookie(name="access_token", auto_error=False)


# TODO:
# - Should probably be async instead
# - get_db should yield a session instead, update crud manager accordingly,
# greatly reduces the number of required lines of code
# - encrypt data with SQLCipher
engine = create_engine(
    app_settings.database.connection_string,
    pool_size=20,
    max_overflow=40,
)

register_sqlite(engine)


def get_db() -> Generator[InterviewDataBase, None, None]:
    with Session(engine) as session:
        db = InterviewDataBase(session)
        yield db


# manager = WebSocketConnectionManager()
#
#
# def get_ws_manager():
#     return manager


def _decode_token(
    token: str | None = Depends(auth_cookie_scheme),
) -> AuthToken:
    if token is None:
        raise AuthError(status_code=401, detail="Not authenticated")
    try:
        return AuthToken.decode(token)
    except (JWTError, ValidationError):
        raise AuthError(status_code=401, detail="Could not validate credentials")


def _decode_optional_token(
    token: str | None = Depends(auth_cookie_scheme),
) -> AuthToken | None:
    """The caller's token if they sent a valid one, otherwise None.

    For endpoints that serve everyone but tailor the response to who is asking.
    An expired or malformed token is treated as no token rather than refused.
    """
    if token is None:
        return None
    try:
        return AuthToken.decode(token)
    except (JWTError, ValidationError):
        return None


# When this process last recorded each user's activity. Per-process like the
# session registry: with several workers each records once per debounce, which
# only costs a few extra idempotent upserts.
_activity_recorded: dict[UUID, datetime.datetime] = {}
_activity_lock = threading.Lock()


def _record_activity(
    auth_token: AuthToken = Depends(_decode_token),
    db: InterviewDataBase = Depends(get_db),
) -> AuthToken:
    """Note that the caller used the dashboard today; see `UserActivityTable`.

    Every scope- or role-checked endpoint passes through here (`ScopeChecker`,
    `ResourceRoleChecker`), so this is what feeds the admin overview's
    active-user counts and `user.last_active`. The in-process cache keeps it
    off the database for all but the first request of a day and one per
    `last_active_debounce` after that. `/refresh` does not come through here,
    so a backgrounded tab refreshing its token does not count as activity.

    A failed write is logged and swallowed: losing a sample of activity must
    never cost the user their request. The slot is given back on failure, so
    the next request tries again rather than waiting out the debounce.

    This commits the request's own session (`get_db` is cached per request),
    while dependencies are still being resolved: nothing is pending yet, but
    a dependency that runs before this one and leaves writes in the session
    would have them committed here, and objects it loaded expired.
    """
    timestamp = now()
    debounce = app_settings.app.last_active_debounce.to_timedelta()
    with _activity_lock:
        last = _activity_recorded.get(auth_token.user_id)
        if (
            last is not None
            and last.date() == timestamp.date()
            and timestamp - last < debounce
        ):
            return auth_token
        # Claimed before writing, so concurrent requests don't all write.
        _activity_recorded[auth_token.user_id] = timestamp
    try:
        db.users.record_activity(auth_token.user_id, timestamp)
    except IntegrityError as error:
        db.session.rollback()
        # A database reset or account deletion can leave a still-valid JWT in
        # a browser. It is no longer an authenticated session once its user
        # row is gone; do not turn that ordinary state into a server error.
        if is_foreign_key_violation(error):
            with _activity_lock:
                if _activity_recorded.get(auth_token.user_id) == timestamp:
                    if last is None:
                        del _activity_recorded[auth_token.user_id]
                    else:
                        _activity_recorded[auth_token.user_id] = last
            raise AuthError(status_code=401, detail="Session is no longer valid")
        logger.exception("Could not record activity for %s", auth_token.user_id)
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception("Could not record activity for %s", auth_token.user_id)
        with _activity_lock:
            if _activity_recorded.get(auth_token.user_id) == timestamp:
                if last is None:
                    del _activity_recorded[auth_token.user_id]
                else:
                    _activity_recorded[auth_token.user_id] = last
    return auth_token


def is_demo(token: AuthToken) -> bool:
    """Whether the token carries the demo scope and nothing above it."""
    return {Scope(scope) for scope in token.scope.split()} == {Scope.DEMO}


def demo_restricted() -> AppError:
    """The refusal for something demo accounts may not do.

    Its own code so the dashboard can tell "not with demo access" from any
    other refusal: in a section demo accounts may not use, it leaves the page
    on its loading state behind the restriction overlay instead of an error
    (`demo-interceptor.ts`).
    """
    return AppError(
        "Not available with demo access.", status=403, code=ErrorCode.DEMO_RESTRICTED
    )


class ScopeChecker:
    def __init__(self, required_scope: Scope = Scope.ADMIN):
        self.required_scope = required_scope

    def has_required_scope(self, user_scopes: set[Scope]) -> bool:
        """Check if any of the user's scopes include the required scope."""
        return any(
            user_scope.includes(self.required_scope) for user_scope in user_scopes
        )

    def __call__(
        self,
        auth_token: AuthToken = Depends(_record_activity),
    ) -> AuthToken:
        scope_strings = set(auth_token.scope.split())
        user_scopes = {Scope(scope) for scope in scope_strings}

        if not self.has_required_scope(user_scopes):
            if is_demo(auth_token):
                raise demo_restricted()
            raise AuthError(
                status_code=403,
                detail="Insufficient permissions",
            )
        return auth_token


class ResourceRoleChecker:
    """Check user has required CollaboratorRole on a resource.

    This checker only validates the user's role on the resource.
    Scope checking should be handled separately at the endpoint level
    using scope aliases (e.g. UserToken, DemoToken).

    Usage at endpoints:
        async def my_endpoint(
            jwt: UserToken,      # scope check
            _: FolderAdmin,      # role check
            db: DBSession,
        ): ...
    """

    def __init__(
        self,
        required_role: CollaboratorRole,
        resource_type: Literal["project", "folder"],
    ):
        self.required_role = required_role
        self.resource_type = resource_type

    def __call__(
        self,
        project_id: UUID4 | None = None,
        folder_id: UUID4 | None = None,
        # Several routes (analysis, synthesis, assistance) are gated by role
        # alone, so activity is recorded here as well as in `ScopeChecker`.
        token: AuthToken = Depends(_record_activity),
        db: InterviewDataBase = Depends(get_db),
    ) -> AuthToken:
        # Admin scope bypasses resource checks
        if Scope.ADMIN in {Scope(s) for s in token.scope.split()}:
            return token

        if self.resource_type == "project" and project_id:
            user_role = db.projects.get_user_role_on_project(token.user_id, project_id)
        elif self.resource_type == "folder" and folder_id:
            user_role = db.projects.get_user_role_on_folder(token.user_id, folder_id)
        else:
            raise HTTPException(400, "Missing resource identifier")

        if user_role is None:
            raise HTTPException(404, "Resource not found")

        if not user_role.includes(self.required_role):
            raise HTTPException(403, f"Requires {self.required_role} role")

        return token


def require_preview(*features: PreviewFeature):
    """A dependency refusing callers whose token carries none of `features`.

    Several features where a surface belongs to more than one: analysis
    samples serve both the codebook and the report, so either opens them.

    Read from the token rather than the user row so the check costs no query;
    the claim is re-read from the database on every refresh. No admin bypass,
    matching the dashboard, which hides these features from admins too until
    they are given them on their own account.
    """

    def check(token: AuthToken = Depends(_decode_token)) -> AuthToken:
        if not any(token.has_preview(feature) for feature in features):
            # Its own code so the frontend can tell a token minted before an
            # admin gave the feature -- which a refresh fixes -- from any other
            # refusal, and refresh and retry once on it.
            raise AppError(
                "This feature is not enabled for your account.",
                status=403,
                code=ErrorCode.PREVIEW_FEATURES_REQUIRED,
            )
        return token

    return check


# ── Partner API keys ───────────────────────────────────────────────────────
#
# A machine's way in to `/api/v1`, parallel to the cookie checks above rather
# than folded into them: making `_decode_token` or `ResourceRoleChecker`
# accept a key would touch every dashboard route, and could open one never
# meant for a machine.

api_key_scheme = HTTPBearer(auto_error=False, description="A partner API key")

#: When each key's `last_used_at` was last written, so a request is a write at
#: most once a minute per key. Per process, like `_activity_recorded`.
_key_used: dict[UUID, datetime.datetime] = {}
_key_used_lock = threading.Lock()
KEY_USED_EVERY = datetime.timedelta(minutes=1)


@dataclass(frozen=True)
class ApiKeyContext:
    """The key a partner API request was made with. `folder_id` is all it
    may read: pass it to `PartnerRepository`."""

    key_id: UUID
    folder_id: UUID
    scopes: frozenset[ApiScope]
    name: str
    prefix: str
    created_at: datetime.datetime
    expires_at: datetime.datetime | None


def _invalid_key() -> AppError:
    # One answer for a missing, unknown, revoked or expired key, so a caller
    # learns nothing about keys it does not hold.
    return AppError(
        "Missing or invalid API key.",
        status=401,
        code=ErrorCode.API_KEY_INVALID,
        headers={"WWW-Authenticate": "Bearer"},
    )


def _note_key_used(db: InterviewDataBase, key_id: UUID) -> None:
    timestamp = now()
    with _key_used_lock:
        last = _key_used.get(key_id)
        if last is not None and timestamp - last < KEY_USED_EVERY:
            return
        _key_used[key_id] = timestamp
    try:
        db.api_keys.touch(key_id, timestamp)
    except SQLAlchemyError:
        # A missed sample of when a key was used must not cost the request.
        db.session.rollback()
        logger.exception("Could not record use of API key %s", key_id)


class ApiKeyChecker:
    """Authenticate a partner API request by its `Authorization: Bearer`
    key, count it against the key's rate limit, and require `scopes`."""

    def __init__(self, *scopes: ApiScope):
        self.scopes = frozenset(scopes)

    def __call__(
        self,
        credentials: HTTPAuthorizationCredentials | None = Depends(api_key_scheme),
        db: InterviewDataBase = Depends(get_db),
    ) -> ApiKeyContext:
        if credentials is None:
            raise _invalid_key()
        key = db.api_keys.authenticate(credentials.credentials)
        if key is None:
            raise _invalid_key()
        # Before the scope check, so a key hammering a route it may not use
        # is slowed down like any other.
        PARTNER_API.hit(str(key.id))
        context = ApiKeyContext(
            key_id=key.id,
            folder_id=key.folder_id,
            scopes=frozenset(key.scopes),
            name=key.name,
            prefix=key.prefix,
            created_at=key.created_at,
            expires_at=key.expires_at,
        )
        if missing := sorted(self.scopes - context.scopes):
            raise AppError(
                f"This API key lacks the {', '.join(missing)} scope.",
                status=403,
                code=ErrorCode.API_KEY_SCOPE,
                missing=missing,
            )
        _note_key_used(db, key.id)
        return context


AnyApiKey = Annotated[ApiKeyContext, Depends(ApiKeyChecker())]
InterviewsReadKey = Annotated[
    ApiKeyContext, Depends(ApiKeyChecker(ApiScope.INTERVIEWS_READ))
]
TranscriptsReadKey = Annotated[
    ApiKeyContext, Depends(ApiKeyChecker(ApiScope.TRANSCRIPTS_READ))
]


DBSession = Annotated[InterviewDataBase, Depends(get_db)]
LocalizationCookie = Annotated[LanguageCode, Cookie(alias="localization")]
LanguageCookie = Annotated[LanguageCode, Cookie(alias="language")]


def _require_interview_token(
    interview_token: Annotated[str | None, Cookie()] = None,
) -> InterviewToken:
    """The respondent's credential for one interview, from its httponly cookie.

    This is what a participant in a running interview actually holds -- they
    have no user account and so no `access_token`. It carries the project and
    interview ids, which is the point: an endpoint acting inside an interview
    must take those ids from here rather than from the request, or a caller can
    name someone else's interview and act on it.
    """
    if interview_token is None:
        raise AuthError(status_code=401, detail="Unauthorized")
    try:
        return InterviewToken.decode(interview_token)
    except (JWTError, ValidationError):
        raise AuthError(status_code=401, detail="Could not validate credentials")


# The interview a respondent is in, as proven by their interview_token cookie.
InterviewCredential = Annotated[InterviewToken, Depends(_require_interview_token)]

# User tokens
AdminToken = Annotated[AuthToken, Depends(ScopeChecker(Scope.ADMIN))]
UserToken = Annotated[AuthToken, Depends(ScopeChecker(Scope.USER))]
DemoToken = Annotated[AuthToken, Depends(ScopeChecker(Scope.DEMO))]

# The caller's token when there is one; never refuses.
OptionalToken = Annotated[AuthToken | None, Depends(_decode_optional_token)]


# Resource checks
ProjectViewer = Annotated[
    AuthToken, Depends(ResourceRoleChecker(CollaboratorRole.VIEWER, "project"))
]
ProjectAnnotator = Annotated[
    AuthToken, Depends(ResourceRoleChecker(CollaboratorRole.ANNOTATOR, "project"))
]
ProjectEditor = Annotated[
    AuthToken, Depends(ResourceRoleChecker(CollaboratorRole.EDITOR, "project"))
]
ProjectAdmin = Annotated[
    AuthToken, Depends(ResourceRoleChecker(CollaboratorRole.ADMIN, "project"))
]

FolderViewer = Annotated[
    AuthToken, Depends(ResourceRoleChecker(CollaboratorRole.VIEWER, "folder"))
]
FolderAnnotator = Annotated[
    AuthToken, Depends(ResourceRoleChecker(CollaboratorRole.ANNOTATOR, "folder"))
]
FolderEditor = Annotated[
    AuthToken, Depends(ResourceRoleChecker(CollaboratorRole.EDITOR, "folder"))
]
FolderAdmin = Annotated[
    AuthToken, Depends(ResourceRoleChecker(CollaboratorRole.ADMIN, "folder"))
]


def verify_test_share(
    db: InterviewDataBase, project_id: UUID4, share: str
) -> TestShareToken:
    """The link's token, once it lets its holder try this project's draft.

    Refuse a shared test link that does not let its holder try this
    project's draft: malformed, expired, for another project, revoked, or of
    a project owned by a demo account -- which may not distribute, and a
    link anyone can open would be distributing.

    One code for all of them (`test_share_invalid`): whoever holds the link
    can do nothing about which it is but ask for a new one.
    """
    invalid = AppError(
        "This test link is no longer valid.",
        status=403,
        code=ErrorCode.TEST_SHARE_INVALID,
    )
    try:
        token = TestShareToken.decode(share)
    except (JWTError, ValidationError):
        raise invalid
    if token.project_id != project_id:
        raise invalid
    try:
        nonce = db.projects.test_share_nonce(project_id)
    except NoResultFound:
        raise invalid
    if nonce is None or not secrets.compare_digest(nonce, token.nonce):
        raise invalid
    if db.projects.is_project_owner_demo_user(project_id):
        raise invalid
    return token


def _respondent_content(
    project_id: UUID4,
    db: DBSession,
    token: OptionalToken,
    draft: bool = False,
    share: Annotated[str | None, Query()] = None,
) -> Literal["draft", "published"]:
    """Which content a public, respondent-facing route serves: the published
    version, or with `?draft=true` the draft, for a viewer of the project or
    for whoever holds one of its shared test links (`share`).

    Test interviews run the draft through the same interview page
    respondents use, so that page has to be able to ask for it; nobody else
    may, because the draft is unreleased work.
    """
    if not draft:
        return "published"
    if share is not None:
        verify_test_share(db, project_id, share)
        return "draft"
    if token is None:
        raise AuthError(status_code=401, detail="Not authenticated")
    ScopeChecker(Scope.DEMO)(auth_token=token)
    ResourceRoleChecker(CollaboratorRole.VIEWER, "project")(
        project_id=project_id, token=token, db=db
    )
    return "draft"


RespondentContent = Annotated[
    Literal["draft", "published"], Depends(_respondent_content)
]


def _if_match(if_match: Annotated[str | None, Header()] = None) -> int:
    """The content revision a write is based on, from `If-Match`.

    Required: a write that does not say what it was based on could overwrite
    anyone's work (428). The value is the `ETag` the GET returned, quoted.
    """
    if if_match is None:
        raise AppError(
            "Send the content's ETag as If-Match, so a save cannot "
            "overwrite changes you have not seen.",
            status=428,
            code=ErrorCode.REVISION_REQUIRED,
        )
    try:
        return int(if_match.removeprefix("W/").strip().strip('"'))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Malformed If-Match") from exc


#: The revision a content write is based on: its part's, or the overall one
#: for publish and restore. See `ProjectContentTable.revision`.
IfMatch = Annotated[int, Depends(_if_match)]


def set_etag(response: Response, revision: int) -> None:
    """Tell the client a revision, to send back as If-Match."""
    response.headers["ETag"] = f'"{revision}"'
