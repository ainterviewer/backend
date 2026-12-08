"""How the report reads a choice answer into its bars (`_categorical_counts`).

What was chosen is read with the item the respondent saw
(`SurveyItem.chosen_options`); where it sits is decided by position in that
snapshot, so a translated option lands on the authored one.
"""

from ainterviewer.interview_guides.survey_items import CheckboxItem, RadioItem
from app.api.dashboard.analysis.report import _Answer, _categorical_counts

AUTHORED = CheckboxItem(options=["Yes, often", "No"], with_other=True)
DANISH = CheckboxItem(options=["Ja, ofte", "Nej"], with_other=True)


def _answer(content: str, item=None, language="EN") -> _Answer:
    return _Answer(
        content=content,
        language=language,
        options=getattr(item, "options", None),
        item=item,
    )


def _bars(item, answers):
    counts, _, _ = _categorical_counts(item, answers)
    return [(bar.label, bar.count, bar.is_other) for bar in counts]


def test_a_translated_answer_with_a_comma_lands_on_the_authored_options():
    answers = [_answer("Ja, ofte, Nej, rødt, grønt", DANISH, "DA")]
    assert _bars(AUTHORED, answers) == [
        ("Yes, often", 1, False),
        ("No", 1, False),
        ("rødt, grønt", 1, True),
    ]


def test_an_answer_without_a_snapshot_is_read_with_the_authored_item():
    assert _bars(AUTHORED, [_answer("yes,  OFTEN")]) == [
        ("Yes, often", 1, False),
        ("No", 0, False),
    ]


def test_a_snapshot_of_another_kind_of_item_is_not_used_to_split():
    # The question was a single choice when this respondent answered it.
    before = RadioItem(options=["Yes, often", "No"])
    assert _bars(AUTHORED, [_answer("Yes, often", before)]) == [
        ("Yes, often", 1, False),
        ("No", 0, False),
    ]


def test_a_single_choice_ignores_case_and_spacing():
    item = RadioItem(options=["Agree", "Disagree"])
    assert _bars(item, [_answer(" agree ", item), _answer("Disagree", item)]) == [
        ("Agree", 1, False),
        ("Disagree", 1, False),
    ]
