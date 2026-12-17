import secrets
from typing import Annotated, Any

import aiofiles
from fastapi import (
    APIRouter,
    File,
    Form,
    Header,
    HTTPException,
    Request,
    Response,
    UploadFile,
)
from fastapi import Path as URLPath
from fastapi.responses import StreamingResponse
from jose.exceptions import JWTError
from pydantic import UUID4, ValidationError
from sqlalchemy.exc import NoResultFound
from uvicorn.config import logger

from ainterviewer.types import InterviewStatus, LanguageCode, MessageRole, TestType

from ..auth import AuthToken, InterviewToken, create_interview_token, hash_token
from ..collab.rooms import content_rooms
from ..db.repositories.errors import ResumeTokenError
from ..db.repositories.project import ContentSource
from ..dependencies import (
    AdminToken,
    AuthError,
    DBSession,
    InterviewCredential,
    ResourceRoleChecker,
    ScopeChecker,
    verify_test_share,
)
from ..errors import AppError
from ..schemas.common import MediaUploadResponse
from ..schemas.interviews import (
    AnswerInputEventCreate,
    AnswerInputEventPublic,
    InterviewCreate,
    InterviewResumeResponse,
    MessageFeedbackRequest,
    MessageFeedbackResponse,
    SpeechRequest,
)
from ..schemas.projects import (
    ExperimentEntryRequest,
    ExperimentEntryResponse,
    ValidateExternalParamsRequest,
)
from ..schemas.reports import MessageReportCreate, MessageReportPublic
from ..services import inference_warmup
from ..services.audio import SpeechNotConfigured, SpeechUnavailable, generate_speech
from ..services.guide_start import StartPointError, start_guide_at
from ..settings import app_settings
from ..storage import interviews as interview_storage
from ..types import (
    CollaboratorRole,
    ContentVersionKind,
    ErrorCode,
    ExternalParam,
    InterviewType,
    Scope,
    build_external_params_model,
)
from ..utils import generate_random_filename
from .files import file_response, safe_suffix

CHUNK_SIZE = 1024 * 1024

router = APIRouter(tags=["interviews"])


def validate_external_params(
    schema: list[ExternalParam] | None,
    values: dict[str, Any] | None,
    project_id: UUID4,
) -> None:
    """Validate submitted query params against a project's declared schema.

    A project without a schema accepts anything; a project with one is
    validated against `{}` when the respondent supplied nothing, so missing
    required params are caught.

    The 400 body is deliberately opaque. Pydantic's error list names the
    parameters the link is expected to carry (and, for enums, their allowed
    values), which is exactly the hint a respondent would need to fabricate
    one. The detail is logged for the project owner instead; the interview page
    only tells the respondent the link is invalid.
    """
    if not schema:
        return

    params_model = build_external_params_model(schema)
    try:
        params_model.model_validate(values or {})
    except ValidationError as e:
        logger.info(
            f"External param validation failed for project {project_id}: {e.errors()}"
        )
        raise AppError(
            "Invalid interview link parameters", code=ErrorCode.INVALID_LINK_PARAMS
        ) from None


# NOTE: Unauthenticated like the consent/welcome endpoints: the interview page
# calls this before showing anything, so a broken link fails on arrival rather
# than after the respondent has read and accepted the consent text.
@router.post("/projects/{project_id}/external_params/validate")
async def validate_interview_params(
    db: DBSession,
    project_id: Annotated[UUID4, URLPath],
    params: ValidateExternalParamsRequest,
) -> None:
    """Check that a distributed interview could start from this link without
    creating one: the link's query params against the project's schema, and
    that the project is active and its published version open to respondents
    (`not_distributable`, see `VersionRepository.check_distributable`).

    `create_interview` runs the same checks; this only moves the feedback
    earlier, it does not replace them.

    Also starts the self-hosted model booting, when the published version
    runs on it (`app/services/inference_warmup.py`).
    """
    project = db.projects.get_project(project_id)
    validate_external_params(
        project.external_params, params.external_params, project_id
    )
    db.versions.check_distributable(project_id)

    # The first the backend hears of a respondent, before the consent screen:
    # the earliest the self-hosted model can start booting for them.
    inference_warmup.warm_up(db.versions.published_agent_configs(project_id))


def set_interview_cookie(response: Response, interview_token: str) -> None:
    """Attach the credential the websocket handshake authenticates with.

    The cookie is also what a respondent resumes by: the interview page reads
    it server-side and reconnects to the interview it names. max_age is
    required for that: without it this is a session cookie that the browser
    drops on close, while the JWT inside stays valid for
    jwt_interview_token_expiration, and a respondent coming back is sent into
    a new interview. Derive it from the setting rather than restating the
    duration; a shorter cookie lifetime than the token's was once a bug.

    SameSite=Lax means a page framed by another site cannot use it: the
    browser neither stores it from nor sends it to a cross-site frame. Don't
    widen it to make embedding work -- that would hand every respondent's
    credential to any site that frames the interview.

    Shared by interview creation and resume-link redemption so the two cannot
    drift apart in exactly that way again.
    """
    response.set_cookie(
        key="interview_token",
        value=interview_token,
        max_age=int(
            app_settings.app.jwt_interview_token_expiration.to_timedelta().total_seconds()
        ),
        secure=True,
        httponly=True,
        samesite="lax",
        path="/",
    )


#: The browser's handle in experiments: an opaque random value, stored only as
#: its hash. It lets the browser resume the interview its assignment led to,
#: so it is httponly like `interview_token`, and lives as long.
RESPONDENT_COOKIE = "respondent"


def _cookie_lifetime() -> int:
    return int(
        app_settings.app.jwt_interview_token_expiration.to_timedelta().total_seconds()
    )


def _decoded_interview_token(token: str | None) -> InterviewToken | None:
    if token is None:
        return None
    try:
        return InterviewToken.decode(token)
    except (JWTError, ValidationError):
        return None


@router.post("/experiments/{experiment_id}/enter")
async def enter_experiment(
    request: Request,
    experiment_id: UUID4,
    entry: ExperimentEntryRequest,
    response: Response,
    db: DBSession,
) -> ExperimentEntryResponse:
    """Give this respondent a project of the experiment, and set their browser
    up to take part in it.

    Public: the experiment's link is handed out to respondents, who hold no
    account. The project is decided here and held in `experiment_assignment`,
    never taken from a link, so a respondent cannot pick one. A respondent
    keeps their assignment while its project is open -- a known participant
    (`pid`) for good, anyone else for as long as their `respondent` cookie
    lasts, the lifetime of an interview they could resume.

    The interview cookie is pointed at the assignment's own interview when this
    browser started one that is not finished, so it resumes; otherwise an
    interview cookie for the same project is cleared, so the page starts a new
    interview instead of resuming one from another experiment or link.
    """
    respondent = request.cookies.get(RESPONDENT_COOKIE)
    if respondent is None:
        respondent = secrets.token_urlsafe(32)
        response.set_cookie(
            key=RESPONDENT_COOKIE,
            value=respondent,
            max_age=_cookie_lifetime(),
            secure=True,
            httponly=True,
            samesite="lax",
            path="/",
        )
    respondent_hash = hash_token(respondent)

    try:
        assignment = db.tests.enter_experiment(
            experiment_id, respondent_hash, entry.pid
        )
    except NoResultFound:
        raise HTTPException(status_code=404, detail="Experiment not found")
    if assignment is None:
        raise HTTPException(
            status_code=409, detail="This study is not accepting responses right now."
        )

    current = _decoded_interview_token(request.cookies.get("interview_token"))
    resumable = None
    if (
        assignment.interview_id is not None
        and assignment.respondent_hash == respondent_hash
    ):
        try:
            resumable = db.interviews.get_resume_target(
                assignment.project_id, assignment.interview_id
            )
        except NoResultFound:
            resumable = None
        if resumable is not None and resumable.status == InterviewStatus.COMPLETED:
            resumable = None

    if resumable is not None:
        if current is None or current.interview_id != resumable.id:
            set_interview_cookie(
                response,
                create_interview_token(
                    project_id=resumable.project_id,
                    interviewer=resumable.interviewer,
                    interview_id=resumable.id,
                ),
            )
    elif current is not None and current.project_id == assignment.project_id:
        response.delete_cookie(
            "interview_token", path="/", secure=True, httponly=True, samesite="lax"
        )

    return ExperimentEntryResponse(project_id=assignment.project_id)


@router.post("/projects/{project_id}/{lang}/interviews")
async def create_interview(
    request: Request,
    new_interview: InterviewCreate,
    response: Response,
    db: DBSession,
    project_id: Annotated[UUID4, URLPath],
    lang: Annotated[LanguageCode, URLPath],
    user_agent: Annotated[str | None, Header()] = None,
    ip_address: Annotated[str | None, Header(alias="X-Real-IP")] = None,
) -> str:
    project = db.projects.get_project(project_id)

    # Starting part-way is for trying out a guide from the editor. Checked
    # before anything is written, so a bad request leaves no snapshot behind.
    starts_part_way = (
        new_interview.start_section_id is not None
        or new_interview.start_question_id is not None
    )
    if starts_part_way and new_interview.interview_type != InterviewType.MANUAL_TEST:
        raise HTTPException(
            status_code=422,
            detail="Only a manual test can start part-way through the guide",
        )

    via_share_link = False
    redirects_on_completion = False
    if new_interview.interview_type == InterviewType.DISTRIBUTED:
        if project.owner.scope == Scope.DEMO:
            raise AuthError(
                status_code=403,
                detail="Forbidden, scope required: " + Scope.USER,
            )
    elif new_interview.share_token is not None:
        # Someone a collaborator shared a test link with: no account needed.
        if new_interview.interview_type != InterviewType.MANUAL_TEST:
            raise HTTPException(
                status_code=400,
                detail="A shared test link only starts manual tests",
            )
        share = verify_test_share(db, project_id, new_interview.share_token)
        via_share_link = True
        redirects_on_completion = share.redirect
    else:
        if not (token := request.cookies.get("access_token")):
            raise AuthError(
                status_code=403,
                detail="Forbidden, scope required: " + Scope.DEMO,
            )

        try:
            auth_token = AuthToken.decode(token)
        except (JWTError, ValidationError):
            raise AuthError(status_code=401, detail="Could not validate credentials")

        ScopeChecker(Scope.DEMO)(auth_token=auth_token)
        ResourceRoleChecker(CollaboratorRole.VIEWER, "project")(
            project_id=project_id, token=auth_token, db=db
        )

    # Test runs are started from the dashboard by a collaborator or from a
    # shared test link, not from a distributed link, so there are no link
    # params to satisfy.
    if new_interview.interview_type == InterviewType.DISTRIBUTED:
        validate_external_params(
            project.external_params, new_interview.external_params, project_id
        )
        # Nothing for tests only on respondents' answers (app/distribution.py),
        # whatever was published before that rule or switched on since.
        db.versions.check_distributable(project_id)

    # Respondents get the published version, and nothing until there is one
    # (NotPublishedError, a 409). A test runs the draft, through a snapshot so
    # the interview records exactly what it ran; after the auth checks above,
    # so nobody without access to the project writes one.
    source: ContentSource
    if new_interview.interview_type == InterviewType.DISTRIBUTED:
        source = "published"
    else:
        # What editors see, not what their rooms last saved. A doc that does
        # not validate is not saved: the test runs the last valid draft.
        await content_rooms.flush(project_id)
        source = db.versions.snapshot(project_id, ContentVersionKind.TEST).id

    # FIXME: A language the project does not offer should let the respondent
    # pick one instead of falling back to the default
    project_localization = db.projects.get_project_localization(
        project_id, lang, source=source, or_default=True
    )

    if not (interview_guide := project_localization.interview_guide):
        raise ValueError("Interview guide is not set")

    # A test has no preflight to warm up from, and a link with no consent
    # comes straight here.
    inference_warmup.warm_up(project_localization.agent_configs)

    # Cut before shuffling: the start point means "from here on" in the order
    # the guide was written, not wherever a shuffle happened to put it.
    start_question_id = None
    if starts_part_way:
        try:
            start_question_id = start_guide_at(
                interview_guide,
                section_id=new_interview.start_section_id,
                question_id=new_interview.start_question_id,
            )
        except StartPointError as exc:
            raise HTTPException(status_code=422, detail=str(exc))

    # Apply shuffling before the interview is created, to store the shuffled
    # state
    interview_guide.shuffle()

    if new_interview.synthetic_test_type == TestType.FIXED_ANSWERS:
        interview_guide.reduce()

    participant_id = new_interview.participant_id
    if participant_id is None and new_interview.pid is not None:
        try:
            participant_id = db.participants.resolve_link_by_pid(
                project_id, new_interview.pid
            )
        except NoResultFound:
            raise HTTPException(
                status_code=404,
                detail=f"No participant with pid '{new_interview.pid}' in this project",
            )

    # Checked here rather than left to the foreign keys, which would turn a
    # stale or foreign id into an IntegrityError and a 500. A test run goes
    # stale when its setup is deleted while the run is still starting agents.
    if new_interview.test_run_id is not None and not db.tests.run_in_project(
        new_interview.test_run_id, project_id
    ):
        raise HTTPException(status_code=404, detail="Test run not found")

    if participant_id is not None and not db.participants.link_in_project(
        participant_id, project_id
    ):
        raise HTTPException(
            status_code=404, detail="No such participant in this project"
        )

    # The experiment comes from the respondent's assignment, never from the
    # request: a link cannot put an interview in an experiment, or in a
    # project the experiment did not give them.
    assignment = None
    respondent = request.cookies.get(RESPONDENT_COOKIE)
    respondent_hash = hash_token(respondent) if respondent else None
    if new_interview.interview_type == InterviewType.DISTRIBUTED:
        assignment = db.tests.assignment_for_interview(
            project_id, respondent_hash, new_interview.pid
        )
        if assignment is None and project.experiment_only:
            logger.info(
                "Refusing interview: project %s takes respondents only through "
                "an experiment, and this one was not assigned to it",
                project_id,
            )
            raise AppError(
                "Invalid interview link parameters", code=ErrorCode.INVALID_LINK_PARAMS
            )

    interview = db.interviews.create_interview(
        project_id,
        interview_guide=interview_guide,
        interview_type=new_interview.interview_type,
        interviewer=new_interview.interviewer,
        test_run_id=new_interview.test_run_id,
        user_agent=user_agent,
        referer=new_interview.referer,
        external_params=new_interview.external_params,
        ip_address=ip_address,
        language=project_localization.language,
        participant_id=participant_id,
        experiment_id=assignment.experiment_id if assignment else None,
        content_version_id=project_localization.content_version_id,
        start_question_id=start_question_id,
        via_share_link=via_share_link,
        redirects_on_completion=redirects_on_completion,
    )
    if assignment is not None:
        db.tests.record_assignment_interview(
            assignment.id, interview.id, respondent_hash
        )

    interview_token = create_interview_token(
        project_id=project_id,
        interviewer=new_interview.interviewer,
        interview_id=interview.id,
    )

    set_interview_cookie(response, interview_token)

    return interview_token


# NOTE: POST, not GET, and deliberately so. The resume link is single-use, and
# corporate mail security (Outlook Safe Links, Proofpoint and friends)
# pre-fetches URLs in email before the recipient ever clicks. A link that
# burned on GET would routinely be spent by a scanner, stranding the very
# respondent it was issued for. Scanners follow GETs; they do not submit
# forms, so the frontend lands on an interstitial and only the button redeems.
@router.post("/interviews/resume/{resume_token}")
async def redeem_interview_resume_link(
    resume_token: str,
    response: Response,
    db: DBSession,
) -> InterviewResumeResponse:
    """Spend a one-time resume link and hand back an interview session.

    Unauthenticated by design: the token *is* the credential, which is why it
    is high-entropy, single-use, expiring and revocable.

    Every failure is the same opaque 404. Saying which of "unknown", "already
    used" or "expired" applied would confirm to someone probing tokens that a
    guess had once been real.
    """
    try:
        interview = db.interviews.redeem_resume_token(hash_token(resume_token))
    except ResumeTokenError as exc:
        logger.info("Rejecting interview resume link: %s", exc.reason)
        raise HTTPException(
            status_code=404,
            detail="This link is no longer valid. Please ask for a new one.",
        )

    interview_token = create_interview_token(
        project_id=interview.project_id,
        interviewer=interview.interviewer,
        interview_id=interview.id,
    )
    set_interview_cookie(response, interview_token)

    logger.info(
        "interview resume link redeemed: interview=%s project=%s",
        interview.id,
        interview.project_id,
    )

    return InterviewResumeResponse(
        project_id=interview.project_id,
        interview_id=interview.id,
    )


@router.patch("/feedback", response_model=MessageFeedbackResponse)
async def put_feedback(
    interview_token: InterviewCredential,
    feedback_request: MessageFeedbackRequest,
    db: DBSession,
) -> MessageFeedbackResponse:
    """Record a respondent's thumbs up/down on one interviewer message.

    Authenticated with the participant's interview token, like the speech and
    transcription endpoints, and scoped the same way: the interview and project
    come from the token, and the message is looked up inside them. Previously
    both ids were taken from the request body under a user-account token, so
    any account could write feedback onto any interview's message given its id
    -- and a respondent, holding no account at all, could not use it.
    """
    try:
        db.interviews.get_message(
            message_id=feedback_request.message_id,
            interview_id=interview_token.interview_id,
            project_id=interview_token.project_id,
        )
    except NoResultFound:
        raise HTTPException(status_code=404, detail="Message not found")

    db.interviews.update_feedback(
        message_id=feedback_request.message_id,
        interview_id=interview_token.interview_id,
        feedback=feedback_request.feedback,
    )
    return MessageFeedbackResponse(
        interview_id=interview_token.interview_id,
        project_id=interview_token.project_id,
        message_id=feedback_request.message_id,
        feedback=feedback_request.feedback,
    )


# Not `/report`: that prefix is the analysis router's generated reports (see
# `app.api.dashboard.analysis.report`), and this is a respondent reporting one
# question. Sibling of `/feedback` above.
@router.post("/report-question", response_model=MessageReportPublic, status_code=201)
async def report_message(
    interview_token: InterviewCredential,
    report: MessageReportCreate,
    db: DBSession,
) -> MessageReportPublic:
    """Record a respondent's report of one interviewer message.

    Scoped exactly as `put_feedback`: the interview and project come from the
    interview token, never from the body, so a report can only ever land on a
    message of the caller's own transcript. The respondent holds no account,
    which is why this is the interview credential and not an account token.

    A POST rather than a PATCH because reports accumulate -- see
    `InterviewRepository.create_message_report`.
    """
    try:
        return db.interviews.create_message_report(
            interview_id=interview_token.interview_id,
            project_id=interview_token.project_id,
            report=report,
        )
    except NoResultFound:
        raise HTTPException(status_code=404, detail="Message not found")


@router.post("/input-event", response_model=AnswerInputEventPublic, status_code=201)
async def record_input_event(
    interview_token: InterviewCredential,
    event: AnswerInputEventCreate,
    db: DBSession,
) -> AnswerInputEventPublic:
    """Record something a respondent did while answering a question: pasting
    or dropping text into an answer, copying text out of the conversation, or
    leaving the page.

    Scoped like `report_message`: the interview and project come from the
    interview token, and the question is looked up inside them.
    """
    try:
        return db.interviews.create_input_event(
            interview_id=interview_token.interview_id,
            project_id=interview_token.project_id,
            event=event,
        )
    except NoResultFound:
        raise HTTPException(status_code=404, detail="Message not found")


def _checked_interview(db: DBSession, project_id: UUID4, interview_id: UUID4) -> None:
    """Reject an upload that names an interview not in the given project.

    Both ids arrive as form fields, so without this the pair is whatever the
    caller said it was, and the interview id goes on to become a directory
    name. Being UUID4-typed already rules out path traversal; this rules out
    writing into an unrelated -- or entirely non-existent -- interview's
    storage.

    !! SECURITY: these two endpoints are admin-only, which is the only reason
    trusting the caller's ids is survivable here. If they are ever opened up to
    respondents (see the FIXMEs below), this check is NOT enough: take
    project_id and interview_id from the InterviewCredential token instead and
    drop the form fields, exactly as put_feedback and synthesize_speech do. An
    endpoint that lets its caller name the interview it acts on is an IDOR the
    moment it stops being admin-only.
    """
    try:
        db.interviews.get_interview(project_id=project_id, interview_id=interview_id)
    except NoResultFound:
        raise HTTPException(status_code=404, detail="Interview not found.")


@router.post("/image")
async def upload_interview_image(
    auth_token: AdminToken,
    db: DBSession,
    project_id: Annotated[UUID4, Form()],
    interview_id: Annotated[UUID4, Form()],
    file: Annotated[UploadFile, File()],
) -> MediaUploadResponse:
    # FIXME: This should be accessible to the users, however need better
    # security, to avoid misuse. Read _checked_interview first: opening this up
    # means sourcing both ids from the interview token, not just relaxing the
    # dependency above.
    _checked_interview(db, project_id, interview_id)

    # The client's name supplies the extension and nothing else.
    filename = generate_random_filename() + safe_suffix(file.filename)

    filepath = interview_storage.image_path(interview_id) / filename

    async with aiofiles.open(filepath, "wb") as f:
        while chunk := await file.read(CHUNK_SIZE):
            await f.write(chunk)

    return MediaUploadResponse(message="Image uploaded successfully", filename=filename)


@router.post("/audio")
async def upload_audio(
    auth_token: AdminToken,
    db: DBSession,
    project_id: Annotated[UUID4, Form()],
    interview_id: Annotated[UUID4, Form()],
    file: Annotated[UploadFile, File()],
) -> MediaUploadResponse:
    # FIXME: This should be accessible to the users, however need better
    # security, to avoid misuse. Read _checked_interview first: opening this up
    # means sourcing both ids from the interview token, not just relaxing the
    # dependency above.
    _checked_interview(db, project_id, interview_id)

    # The client's name supplies the extension and nothing else.
    filename = generate_random_filename() + safe_suffix(file.filename)

    filepath = interview_storage.audio_path(interview_id) / filename

    async with aiofiles.open(filepath, "wb") as f:
        while chunk := await file.read(CHUNK_SIZE):
            await f.write(chunk)

    return MediaUploadResponse(message="Audio uploaded successfully", filename=filename)


@router.post(
    "/speech",
    response_class=StreamingResponse,
    responses=file_response("audio/mpeg"),
)
async def synthesize_speech(
    request: Request, speech_request: SpeechRequest, db: DBSession
):
    """Synthesize speech for an interviewer message, streaming the MP3 back as
    it is generated.

    Authenticated with the participant's interview token cookie, like the
    transcription endpoint. The text is looked up by message id within the
    token's interview, so participants can't synthesize arbitrary text.
    """
    token = request.cookies.get("interview_token")
    if token is None:
        raise HTTPException(status_code=401, detail="Unauthorized")
    try:
        interview_token = InterviewToken.decode(token)
    except (JWTError, ValidationError):
        raise HTTPException(status_code=401, detail="Could not validate credentials")

    try:
        message = db.interviews.get_message(
            message_id=speech_request.message_id,
            interview_id=interview_token.interview_id,
            project_id=interview_token.project_id,
        )
        interview = db.interviews.get_interview(
            project_id=interview_token.project_id,
            interview_id=interview_token.interview_id,
        )
    except NoResultFound:
        raise HTTPException(status_code=404, detail="Message not found")

    if message.role == MessageRole.USER:
        raise HTTPException(
            status_code=403, detail="Only interviewer messages can be synthesized"
        )
    if not (text := message.content.strip()):
        raise HTTPException(status_code=400, detail="Message has no text content")

    try:
        stream = await generate_speech(text, interview.language)
    except SpeechNotConfigured:
        raise HTTPException(status_code=503, detail="Text-to-speech not configured")
    except SpeechUnavailable as e:
        logger.error(str(e))
        raise HTTPException(status_code=502, detail="Speech synthesis failed")

    return StreamingResponse(stream, media_type="audio/mpeg")
