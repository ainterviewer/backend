"""
This module help create synthetic interviews.
"""

# TODO:
# - Add language option and implement in rest of module
# - Handle reconnecting and replay history
import asyncio
import json
import platform
import random
from collections.abc import AsyncGenerator
from typing import Any
from uuid import UUID

import aiohttp
from pydantic import UUID4
from websockets import ClientConnection, ConnectionClosedError
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosedOK

import ainterviewer
from ainterviewer.agents import AnsweringAgent
from ainterviewer.synthesize.interviewees import (
    BackgroundInfoOptions,
    InterviewSubject,
    generate_synthetic_persons,
)
from ainterviewer.types import LanguageCode, MessageRole

from ...api.websockets.schemas import MessageFrame, SecurityFrame
from ...auth import InterviewToken
from ...schemas.interviews import InterviewCreate
from ...settings import app_settings
from ...types import InterviewType


async def fetch_token(
    auth_token: str,
    project_id: str,
    test_run_id: str,
    language: LanguageCode | None = None,
) -> InterviewToken:
    url = f"http://{app_settings.app.api_endpoint}/api/projects/{project_id}/{language}/interviews"

    cookies = {"access_token": auth_token}

    headers = {
        "User-Agent": f"ainterviewer/{ainterviewer.__version__} ({platform.system()} {platform.release()}; Python/{platform.python_version()})"
    }

    payload = InterviewCreate(
        interview_type=InterviewType.SYNTHETIC_TEST,
        test_run_id=test_run_id,
    )

    async with (
        aiohttp.ClientSession(cookies=cookies, headers=headers) as session,
        session.post(url, json=payload.model_dump(mode="json")) as response,
    ):
        print(await response.json())
        response.raise_for_status()

        token = (await response.text()).strip().strip('"')

    return InterviewToken.decode(token)


async def _connect_and_yield_messages(
    token: str,
) -> AsyncGenerator[tuple[dict, ClientConnection], None]:
    """Connect to the websocket and yield parsed messages."""

    cookies = f"interview_token={token}"

    async with connect(
        f"ws://{app_settings.app.api_endpoint}/ws/ai",
        additional_headers=[("Cookie", cookies)],
    ) as websocket:
        try:
            async for message in websocket:
                json_data = json.loads(message)
                yield json_data, websocket
        except ConnectionClosedOK:
            print("Connection closed")
        except ConnectionClosedError as e:
            print(e)


async def run_synthetic_answering_agent(
    agent: AnsweringAgent,
    user_token: str,
    project_id: str,
    test_run_id: str,
    language: LanguageCode | None = None,
    delay_before_answer: tuple[float, float] | None = None,
):
    interview_token = await fetch_token(
        auth_token=user_token,
        project_id=project_id,
        test_run_id=test_run_id,
        language=language,
    )

    if isinstance(agent.interview_subject, InterviewSubject):
        interviewee: dict[str, Any] = agent.interview_subject.model_dump(mode="json")
    else:
        interviewee = agent.interview_subject

    await add_interviewee(
        user_token=user_token,
        project_id=project_id,
        interview_id=interview_token.interview_id,
        interviewee=interviewee,
    )

    async for json_data, websocket in _connect_and_yield_messages(
        interview_token.encode()
    ):
        match json_data["type"]:
            case "message":
                message = MessageFrame(**json_data)
                if not message.can_answer:
                    agent.messages.append(
                        {"role": MessageRole.USER, "content": message.content}
                    )
                else:
                    response_text = await agent.answer(
                        message.content, survey_item=message.survey_item
                    )
                    await _send_response(
                        websocket,
                        {"type": "answer", "content": response_text},
                        delay_before_answer,
                    )

            case "security":
                await _accept_intervention(websocket, SecurityFrame(**json_data))


async def run_synthetic_fixed_answers(
    user_token: str,
    project_id: str,
    test_run_id: str,
    fixed_answers: dict[UUID, str],
    language: LanguageCode | None = None,
    delay_before_answer: tuple[float, float] | None = None,
):
    interview_token = await fetch_token(
        auth_token=user_token,
        project_id=project_id,
        test_run_id=test_run_id,
        language=language,
    )

    async for json_data, websocket in _connect_and_yield_messages(
        interview_token.encode()
    ):
        match json_data["type"]:
            case "message":
                message = MessageFrame(**json_data)
                if message.can_answer:
                    # By the question asked, never by counting: shuffled
                    # sections and conditions change which question comes
                    # next. A question with no answer is skipped.
                    answer = (
                        fixed_answers.get(message.question_id)
                        if message.question_id is not None
                        else None
                    )
                    if message.is_probe or not answer:
                        await _send_response(websocket, {"type": "skip"})
                    else:
                        await _send_response(
                            websocket,
                            {"type": "answer", "content": answer},
                            delay_before_answer,
                        )

            case "security":
                await _accept_intervention(websocket, SecurityFrame(**json_data))


async def _accept_intervention(websocket, intervention: SecurityFrame) -> None:
    """A synthetic respondent lets a security intervention go ahead; one it
    cannot override goes ahead without it."""
    if intervention.respondent_override:
        await _send_response(
            websocket, {"type": "security_override", "answer": "accept"}
        )


async def _send_response(
    websocket,
    frame: dict[str, Any],
    delay_before_answer: tuple[float, float] | None = None,
):
    """Send a client frame, after an optional delay."""
    if delay_before_answer:
        sleep_time = random.uniform(
            delay_before_answer[0] - delay_before_answer[1],
            delay_before_answer[0] + delay_before_answer[1],
        )

        await asyncio.sleep(sleep_time)

    # NOTE:
    # Send the wire payload directly rather than round-tripping through the
    # client frame models. This is the *client* half of the socket, and the
    # server parses what it sends back into those same models -- so any
    # `mode="before"` validator on them would be applied twice to synthetic
    # answers. That is how the old `escape_html` validator produced `&amp;#x27;`
    # in stored messages.
    await websocket.send(json.dumps(frame))


async def add_interviewee(
    user_token: str,
    project_id: str | UUID4,
    interview_id: str | UUID4,
    interviewee: dict[str, Any] | str,
):
    async with (
        aiohttp.ClientSession() as session,
        session.post(
            f"http://{app_settings.app.api_endpoint}/api/projects/{project_id}/interviewee",
            json={
                "interview_id": str(interview_id),
                "interview_subject": interviewee,
            },
            cookies={"access_token": user_token},
        ) as response,
    ):
        response.raise_for_status()


async def run_synthesis_job_fixed_answers(
    project_id: str,
    test_run_id: str,
    user_token: str,
    fixed_answers: dict[UUID, str],
    n_interviews: int,
    language: LanguageCode,
    delay_before_answer: tuple[float, float] | None = None,
):
    tasks = []
    for _ in range(n_interviews):
        task = asyncio.create_task(
            run_synthetic_fixed_answers(
                user_token=user_token,
                project_id=project_id,
                test_run_id=test_run_id,
                fixed_answers=fixed_answers,
                language=language,
                delay_before_answer=delay_before_answer,
            )
        )
        tasks.append(task)
        await asyncio.sleep(1)  # Small delay between starting agents

    # Wait for all agents to complete
    results = await asyncio.gather(*tasks, return_exceptions=True)

    return results


def draw_fixed_personas(fixed_personas: list[str], n_interviews: int) -> list[str]:
    """`n_interviews` personas drawn from a FIXED_AI setup's, with repeats."""
    return [random.choice(fixed_personas) for _ in range(n_interviews)]


async def run_synthesis_job_fixed_ai(
    project_id: str,
    test_run_id: str,
    user_token: str,
    fixed_personas: list[str],
    n_interviews: int,
    answering_model: str,
    language: LanguageCode,
    delay_before_answer: tuple[float, float] | None = None,
    personas: list[str] | None = None,
):
    """`personas`, when given, are the interviewees to play, in order: the
    same in every run being compared. Drawn from `fixed_personas` otherwise."""
    shuffled_personas = personas or draw_fixed_personas(fixed_personas, n_interviews)

    # Create agents
    agents = []
    for persona in shuffled_personas:
        agent = AnsweringAgent(
            model=answering_model,
            interview_subject=persona,
            language=language,
        )
        agents.append(agent)

    # Run agents concurrently but with a small delay between starts
    tasks = []
    for agent in agents:
        task = asyncio.create_task(
            run_synthetic_answering_agent(
                agent=agent,
                user_token=user_token,
                project_id=project_id,
                test_run_id=test_run_id,
                language=language,
                delay_before_answer=delay_before_answer,
            )
        )
        tasks.append(task)
        await asyncio.sleep(1)  # Small delay between starting agents

    # Wait for all agents to complete
    results = await asyncio.gather(*tasks, return_exceptions=True)

    return results


async def run_synthesis_job_shuffled_ai(
    project_id: str,
    test_run_id: str,
    user_token: str,
    background_info_options: BackgroundInfoOptions,
    n_interviews: int,
    answering_model: str,
    language: LanguageCode,
    delay_before_answer: tuple[float, float] | None = None,
    subjects: list[InterviewSubject] | None = None,
):
    """`subjects`, when given, are the interviewees to play, in order: the
    same in every run being compared. Generated otherwise."""
    subjects = subjects or generate_synthetic_persons(
        background_info_options, n_interviews
    )

    # Create agents
    agents = []
    for subject in subjects:
        agent = AnsweringAgent(
            model=answering_model,
            interview_subject=subject,
            language=language,
        )
        agents.append(agent)

    # Run agents concurrently but with a small delay between starts
    tasks = []
    for agent in agents:
        task = asyncio.create_task(
            run_synthetic_answering_agent(
                agent=agent,
                user_token=user_token,
                project_id=project_id,
                test_run_id=test_run_id,
                language=language,
                delay_before_answer=delay_before_answer,
            )
        )
        tasks.append(task)
        await asyncio.sleep(1)  # Small delay between starting agents

    # Wait for all agents to complete
    results = await asyncio.gather(*tasks, return_exceptions=True)

    return results
