"""The laboratory's branch claims agree with the actual runtime evaluator."""

import pytest

from ainterviewer.interview_guides import ConditionAction
from ainterviewer.interview_guides.conditions import (
    ConditionEvaluator,
    strongest_action,
)
from app.db.seed.guides import control_flow


@pytest.mark.anyio
@pytest.mark.parametrize(
    "answer,expected",
    [
        ("A|B", 0),
        ("a|b", 0),
        ("STRASSE", 1),
        ("Straße", 1),
        ("A", 2),
        ("B", 2),
        ("other", 2),
    ],
)
async def test_runtime_text_alternatives(answer, expected):
    questions = control_flow().render("EN").question_sections[-1].questions
    evaluator = ConditionEvaluator()
    asked = []
    for index, question in enumerate(questions[1:4]):
        if not await evaluator.evaluate_condition([answer], question.conditions[0]):
            asked.append(index)
    assert asked == [expected]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "answer,expected", [("Continue", None), ("End now", ConditionAction.END_INTERVIEW)]
)
async def test_competing_actions_choose_the_strongest(answer, expected):
    questions = control_flow().render("EN").question_sections[-1].questions
    rules = questions[-2].conditions
    evaluator = ConditionEvaluator()
    fired = [
        rule.action
        for rule in rules
        if await evaluator.evaluate_condition([answer], rule)
    ]
    assert strongest_action(fired) == expected
    assert strongest_action(reversed(fired)) == expected


@pytest.mark.anyio
async def test_mixed_rule_waits_for_own_answer():
    questions = control_flow().render("EN").question_sections[-1].questions
    question = questions[-1]
    rule = question.conditions[0]
    assert rule.blocks[-1].question_context.question_id == question.id
    evaluator = ConditionEvaluator()
    assert await evaluator.evaluate_condition(["Continue", None], rule) is None
    assert await evaluator.evaluate_condition(["Continue", "End now"], rule) is True
    assert await evaluator.evaluate_condition(["Continue", "Continue"], rule) is False
