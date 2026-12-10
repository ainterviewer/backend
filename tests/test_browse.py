"""Tests for browsing the corpus without vectors.

An in-memory SQLite database with a handful of messages in it: no inference
server, no dev corpus, and nothing that depends on what anybody happens to have
collected. The point of most of these is the chunk policy -- browsing expresses
it a second time, in SQL, and these are what keep the two expressions saying the
same thing.
"""

import math
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.exc import NoResultFound
from sqlalchemy.orm import Session

from ainterviewer.interview_guides import (
    InterviewGuide,
    LocalizedInterviewGuide,
    Question,
    QuestionSection,
)
from ainterviewer.interview_guides.survey_items import NumberItem
from ainterviewer.lpm.types import CustomToken
from ainterviewer.types import EmbeddingKind, MessageRole, MessageType
from app.db.repositories.analysis import AnalysisRepository
from app.db.repositories.embedding import (
    EmbeddingFilters,
    EmbeddingRepository,
    encode_vector,
)
from app.db.repositories.project import ProjectRepository, render_default_guide
from app.db.search.interviews import InterviewScope
from app.db.search.keyword_query import KeywordQueryError
from app.db.sqlite.regexp import register_regexp
from app.db.tables import (
    CodeTable,
    CodingTable,
    EmbeddingTable,
    InterviewTable,
    MessageTable,
    ProjectContentTable,
)
from app.schemas.embeddings import INTERVIEW_PREVIEW_TURNS, EmbeddingSearchHit
from app.types import CodeKind, EmbeddingTask, InterviewType, TurnRole
from tests.helpers import create_schema

PROJECT = uuid.uuid4()


#: The project's guide: enough sections and questions for every place a test
#: writes a message at. Interviews run it as is, so a message's own position
#: is also its place in the current guide.
GUIDE = InterviewGuide(
    question_sections=[
        QuestionSection(
            description=f"Section {s + 1}",
            questions=[
                Question(main_question=f"Question {s + 1}.{q + 1}") for q in range(7)
            ],
        )
        for s in range(4)
    ]
)


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    # Keyword search compiles to a regular expression, and SQLite has no
    # REGEXP of its own -- the app registers one per connection and so must
    # anything that queries with it.
    register_regexp(engine)
    create_schema(engine)
    with Session(engine) as session:
        session.add(
            ProjectContentTable(
                project_id=PROJECT,
                languages=["EN"],
                default_language="EN",
                guide=LocalizedInterviewGuide.from_rendered({"EN": GUIDE}, "EN"),
            )
        )
        session.flush()
        yield session


class Builder:
    """A tiny interview writer, so a test reads as the conversation it sets up."""

    def __init__(self, session: Session, **interview_kwargs):
        self.session = session
        self.interview = InterviewTable(
            id=uuid.uuid4(),
            project_id=PROJECT,
            interview_guide=interview_kwargs.pop("interview_guide", None)
            or render_default_guide(session, PROJECT),
            **{"type": InterviewType.DISTRIBUTED, **interview_kwargs},
        )
        session.add(self.interview)
        self.position = 0

    def say(self, role, content, *, section=0, question=0, **kwargs):
        self.position += 1
        message = MessageTable(
            id=uuid.uuid4(),
            message_id=self.position,
            interview_id=self.interview.id,
            project_id=PROJECT,
            role=role,
            content=content,
            section=section,
            main_question=question,
            message_type=kwargs.pop("message_type", MessageType.TEXT),
            # As the interview stores them: the ids at this place in its guide.
            **dict(
                zip(
                    ("section_id", "question_id"),
                    self.interview.interview_guide.ids_at(section, question),
                    strict=True,
                )
            ),
            **kwargs,
        )
        self.session.add(message)
        return message

    def exchange(self, prompt, answer, **kwargs):
        """An interviewer turn and the respondent turn it drew.

        The survey item belongs to the question, which is exactly the point:
        `Turn.is_free_text` reads it off the question and not off the answer.
        """
        self.say(MessageRole.ASSISTANT, prompt, **kwargs)
        kwargs.pop("survey_item", None)
        return self.say(MessageRole.USER, answer, **kwargs)


def chunk_ids(interview: InterviewTable, section, question) -> dict:
    """The ids a stored chunk carries, as `EmbeddingRepository.store` copies
    them from its interview's messages: the ones at its place in the guide."""
    section_id, question_id = interview.interview_guide.ids_at(section, question)
    return {"section_id": section_id, "question_id": question_id}


def selection(session, questions):
    """Questions picked by place in the guide, as the API turns them into
    what rows carry (`embedding_filters`)."""
    return ProjectRepository(session).places(PROJECT).selection(questions)


def browse(session, kind, *, order=None, group_by=None, **filters):
    if "questions" in filters:
        filters["questions"] = selection(session, filters["questions"])
    return EmbeddingRepository(session).browse(
        project_id=PROJECT,
        kind=kind,
        filters=EmbeddingFilters(**filters),
        limit=100,
        offset=0,
        **({"order": order} if order else {}),
        **({"group_by": group_by} if group_by else {}),
    )


class TestChunkPolicy:
    """Which units exist at all. Every case here is one the library's
    `DefaultChunkPolicy` already decides, restated so the SQL cannot drift."""

    def test_a_free_text_answer_is_a_qa_pair(self, session):
        builder = Builder(session)
        builder.exchange("How is the work going?", "Slowly, but it is going.")
        session.flush()

        assert browse(session, EmbeddingKind.QA_PAIR).total == 1

    def test_a_survey_only_group_is_not(self, session):
        """The answer is a click, not writing. A group of nothing but these is
        survey scaffolding, and embedding it crowds real answers out of the
        neighbour lists."""
        builder = Builder(session)
        builder.exchange("How many hours?", "40", survey_item=NumberItem())
        session.flush()

        assert browse(session, EmbeddingKind.QA_PAIR).total == 0

    def test_the_same_message_is_still_a_message(self, session):
        """The two levels disagree deliberately: `should_embed_message` has no
        survey check, and only `should_embed_question` asks for free text."""
        builder = Builder(session)
        builder.exchange("How many hours?", "40", survey_item=NumberItem())
        session.flush()

        assert browse(session, EmbeddingKind.MESSAGE).total == 1

    def test_free_text_elsewhere_rescues_the_group(self, session):
        """A survey item inside a group that also drew writing is context, not
        a reason to drop the group."""
        builder = Builder(session)
        builder.exchange("How many hours?", "40", survey_item=NumberItem())
        builder.exchange("Why so many?", "The project is behind.")
        session.flush()

        assert browse(session, EmbeddingKind.QA_PAIR).total == 1

    def test_the_interviewer_is_never_a_unit(self, session):
        builder = Builder(session)
        builder.say(MessageRole.ASSISTANT, "How is the work going?")
        session.flush()

        assert browse(session, EmbeddingKind.MESSAGE).total == 0

    def test_a_control_token_is_not_an_answer(self, session):
        """ "Skip this question" is an instruction to the interview loop."""
        builder = Builder(session)
        builder.exchange("How is it going?", CustomToken.skip_question.value)
        session.flush()

        assert browse(session, EmbeddingKind.MESSAGE).total == 0

    def test_an_empty_answer_is_not_an_answer(self, session):
        builder = Builder(session)
        builder.exchange("How is it going?", "   ")
        session.flush()

        assert browse(session, EmbeddingKind.MESSAGE).total == 0

    def test_a_skipped_answer_is_not_an_answer(self, session):
        builder = Builder(session)
        builder.exchange("How is it going?", "Fine", skipped_by_condition=True)
        session.flush()

        assert browse(session, EmbeddingKind.MESSAGE).total == 0

    def test_an_answer_before_the_first_question_is_not_a_unit(self, session):
        """A message with no guide coordinates belongs to no question group."""
        builder = Builder(session)
        builder.say(MessageRole.USER, "Hello?", section=None, question=None)
        session.flush()

        assert browse(session, EmbeddingKind.MESSAGE).total == 0


class TestKeyword:
    def test_narrows_to_matching_messages(self, session):
        builder = Builder(session)
        builder.exchange("And the funding?", "The funding ran out.")
        builder.exchange("And the team?", "Everyone stayed.")
        session.flush()

        assert browse(session, EmbeddingKind.MESSAGE, keyword="funding").total == 1

    def test_is_case_insensitive_by_default(self, session):
        builder = Builder(session)
        builder.exchange("And the funding?", "The Funding ran out.")
        session.flush()

        assert browse(session, EmbeddingKind.MESSAGE, keyword="FUNDING").total == 1

    def test_matches_the_answer_not_the_question(self, session):
        """A chunk restates the question it answers. Matching the rendered chunk
        would let a word the interviewer said count as one the respondent did."""
        builder = Builder(session)
        builder.exchange("What about the funding?", "It was fine.")
        session.flush()

        assert browse(session, EmbeddingKind.MESSAGE, keyword="funding").total == 0

    def test_a_percent_sign_is_a_percent_sign(self, session):
        """Unescaped, `%` is the LIKE wildcard and matches every row."""
        builder = Builder(session)
        builder.exchange("How much?", "About 100% of it.")
        builder.exchange("And the rest?", "Nothing left.")
        session.flush()

        assert browse(session, EmbeddingKind.MESSAGE, keyword="100%").total == 1

    def test_an_underscore_is_an_underscore(self, session):
        builder = Builder(session)
        builder.exchange("Which file?", "The one called a_b.")
        builder.exchange("Any other?", "The one called axb.")
        session.flush()

        assert browse(session, EmbeddingKind.MESSAGE, keyword="a_b").total == 1

    def test_matches_words_not_substrings(self, session):
        """`kat` is not `katalog`. The forgiving substring match is still there
        behind a `*`, but it has to be asked for -- searching for a short word
        and getting every longer word containing it is the more common
        surprise."""
        builder = Builder(session)
        builder.exchange("And then?", "We read the catalogue.")
        session.flush()

        assert browse(session, EmbeddingKind.MESSAGE, keyword="cat").total == 0
        assert browse(session, EmbeddingKind.MESSAGE, keyword="cat*").total == 1
        assert browse(session, EmbeddingKind.MESSAGE, keyword="catalogue").total == 1

    def test_punctuation_does_not_break_a_word_match(self, session):
        """A word at the end of a sentence is still that word."""
        builder = Builder(session)
        builder.exchange("Agree?", "Yes, entirely.")
        session.flush()

        assert browse(session, EmbeddingKind.MESSAGE, keyword="yes").total == 1

    def test_lifts_to_the_group_for_qa_pairs(self, session):
        """A pair matches when a message inside it does."""
        builder = Builder(session)
        builder.exchange("How is it going?", "Slowly.")
        builder.exchange("Why?", "The funding ran out.")
        session.flush()

        assert browse(session, EmbeddingKind.QA_PAIR, keyword="funding").total == 1


class TestBooleanKeywords:
    """The keyword box is a query language, not a string to look for.

    The grammar itself is tested in `test_keyword_query.py`; these check that it
    reaches the database and means there what it means there."""

    @pytest.fixture
    def corpus(self, session):
        builder = Builder(session)
        builder.exchange("Pets?", "We have a dog.")
        builder.exchange("Any more?", "A cat, and a puppy.")
        builder.exchange("Anything else?", "Just the goldfish.")
        session.flush()
        return session

    def count(self, session, keyword):
        return browse(session, EmbeddingKind.MESSAGE, keyword=keyword).total

    def test_or_widens(self, corpus):
        assert self.count(corpus, "dog") == 1
        assert self.count(corpus, "dog OR cat") == 2

    def test_adjacent_terms_mean_and(self, corpus):
        assert self.count(corpus, "cat puppy") == 1
        assert self.count(corpus, "dog puppy") == 0

    def test_not_excludes(self, corpus):
        assert self.count(corpus, "cat AND NOT puppy") == 0
        assert self.count(corpus, "cat -goldfish") == 1

    def test_brackets_group(self, corpus):
        assert self.count(corpus, "(dog OR cat) AND puppy") == 1
        assert self.count(corpus, "dog OR (cat AND puppy)") == 2

    def test_a_phrase_is_its_words_in_order(self, session):
        builder = Builder(session)
        builder.exchange("Who?", "My neighbour said so.")
        builder.exchange("Who else?", "A neighbour of my mother.")
        session.flush()

        assert self.count(session, '"my neighbour"') == 1
        assert self.count(session, "my neighbour") == 2

    def test_a_phrase_matches_across_a_line_break(self, session):
        builder = Builder(session)
        builder.exchange("Who?", "My\n   neighbour said so.")
        session.flush()

        assert self.count(session, '"my neighbour"') == 1

    def test_operators_are_case_insensitive(self, corpus):
        assert self.count(corpus, "dog or cat") == 2

    def test_a_quoted_operator_is_a_word(self, session):
        builder = Builder(session)
        builder.exchange("And?", "Or so they said.")
        session.flush()

        assert self.count(session, '"or"') == 1

    def test_a_malformed_query_raises_rather_than_matching(self, session):
        with pytest.raises(KeywordQueryError):
            self.count(session, "(dog OR cat")


class TestKeywordScope:
    """Which side of the exchange a term is looked for in.

    The default is the answer, and deliberately so: a chunk restates the
    question it answers, so counting the interviewer's words by default would
    let the guide's own phrasing read as a finding."""

    @pytest.fixture
    def corpus(self, session):
        builder = Builder(session)
        builder.exchange("Fortæl om din stress", "Jeg var meget træt")
        builder.exchange("Og dit arbejde?", "Det gik fint")
        session.flush()
        return session

    def count(self, session, keyword, scope="answer", kind=EmbeddingKind.MESSAGE):
        return browse(session, kind, keyword=keyword, keyword_scope=scope).total

    def test_answers_only_by_default(self, corpus):
        assert self.count(corpus, "stress") == 0
        assert self.count(corpus, "træt") == 1

    def test_questions_can_be_asked_for(self, corpus):
        assert self.count(corpus, "stress", "question") == 1
        assert self.count(corpus, "træt", "question") == 0

    def test_both_takes_either_side(self, corpus):
        assert self.count(corpus, "stress", "both") == 1
        assert self.count(corpus, "træt", "both") == 1

    def test_a_question_match_returns_the_answer_that_followed(self, corpus):
        """A message chunk is a respondent message. The question matched, so
        the answer to it is the finding, rendered under the question that drew
        it."""
        page = browse(
            corpus,
            EmbeddingKind.MESSAGE,
            keyword="stress",
            keyword_scope="question",
        )
        turns = EmbeddingRepository(corpus).turns_for(
            page.units,
            EmbeddingFilters(keyword="stress", keyword_scope="question"),
            places=ProjectRepository(corpus).places(PROJECT),
        )

        assert page.total == 1
        assert [turn.text for turn in turns[page.units[0].id].turns] == [
            "Fortæl om din stress",
            "Jeg var meget træt",
        ]

    def test_a_prefix_overrides_the_scope(self, corpus):
        # The whole point of the prefixes: a scope no single toggle can express.
        assert self.count(corpus, "q:stress a:træt") == 1
        assert self.count(corpus, "q:arbejde a:træt") == 0

    def test_a_prefix_works_against_the_other_default(self, corpus):
        assert self.count(corpus, "a:træt", "question") == 1

    def test_a_quoted_operator_survives_a_prefix(self, session):
        builder = Builder(session)
        builder.exchange("Or what?", "Ja")
        session.flush()

        # `q:or` is the word "or" in the question, not a dangling operator.
        assert self.count(session, "q:or") == 1

    def test_a_respondent_writing_twice_answers_no_new_question(self, session):
        """The row before a respondent turn is only a question when an
        interviewer said it."""
        builder = Builder(session)
        builder.exchange("Fortæl om stress", "Jeg var træt")
        builder.say(MessageRole.USER, "og desuden urolig")
        session.flush()

        # Both answers are in scope; only the first has a question above it.
        assert self.count(session, "stress", "question") == 1


class TestFilters:
    def test_questions_narrow_to_the_guide_coordinates(self, session):
        builder = Builder(session)
        builder.exchange("First?", "One.", section=0, question=0)
        builder.exchange("Second?", "Two.", section=0, question=1)
        session.flush()

        page = browse(session, EmbeddingKind.QA_PAIR, questions=[(0, 1)])

        assert page.total == 1
        assert page.units[0].main_question == 1

    def test_a_section_is_kept_when_a_question_inside_it_is_picked(self, session):
        """The same selection, read against a unit that has no question of its
        own: a section chunk carries a section, so the section a reader picked a
        question from is the smallest unit that exists."""
        builder = Builder(session)
        builder.exchange("First?", "One.", section=0, question=0)
        builder.exchange("Second?", "Two.", section=1, question=0)
        session.flush()

        page = browse(session, EmbeddingKind.SECTION, questions=[(1, 0)])

        assert page.total == 1
        assert page.units[0].section == 1

    def test_an_interview_is_kept_when_it_answered_the_question(self, session):
        """An interview carries no coordinates at all, so a question can only
        mean "the interviews where this came up"."""
        answered = Builder(session)
        answered.exchange("First?", "One.", section=0, question=0)
        answered.exchange("Second?", "Two.", section=1, question=0)
        elsewhere = Builder(session)
        elsewhere.exchange("First?", "One.", section=0, question=0)
        session.flush()

        page = browse(session, EmbeddingKind.INTERVIEW, questions=[(1, 0)])

        assert page.total == 1
        assert page.units[0].interview_id == answered.interview.id

    def test_a_kept_section_is_still_rendered_whole(self, session):
        """The filter chooses which units are on screen; it does not cut one
        down. A section read without the answers around the picked question is
        not the unit anybody asked for."""
        builder = Builder(session)
        builder.exchange("First?", "One.", section=0, question=0)
        builder.exchange("Second?", "Two.", section=0, question=1)
        session.flush()

        page = browse(session, EmbeddingKind.SECTION, questions=[(0, 1)])
        turns = EmbeddingRepository(session).turns_for(
            page.units, places=ProjectRepository(session).places(PROJECT)
        )[page.units[0].id]

        assert [turn.text for turn in turns.turns] == [
            "First?",
            "One.",
            "Second?",
            "Two.",
        ]

    def test_the_sample_decides_which_interviews_are_read(self, session):
        builder = Builder(session, type=InterviewType.SYNTHETIC_TEST)
        builder.exchange("How is it going?", "Slowly.")
        session.flush()

        def of_types(*types):
            return InterviewScope(
                key=types,
                ids=select(InterviewTable.id).where(InterviewTable.type.in_(types)),
            )

        distributed = of_types(InterviewType.DISTRIBUTED)
        with_tests = of_types(InterviewType.DISTRIBUTED, InterviewType.SYNTHETIC_TEST)
        assert browse(session, EmbeddingKind.MESSAGE, sample=distributed).total == 0
        assert browse(session, EmbeddingKind.MESSAGE, sample=with_tests).total == 1

    def test_language_is_the_interview_s(self, session):
        """Messages carry no language of their own; the interview does."""
        danish = Builder(session, language="DA")
        danish.exchange("Hvordan går det?", "Langsomt.")
        english = Builder(session, language="EN")
        english.exchange("How is it going?", "Slowly.")
        session.flush()

        page = browse(session, EmbeddingKind.MESSAGE, languages=["DA"])

        assert page.total == 1
        assert page.units[0].language == "DA"


class TestUnits:
    def test_an_unembedded_unit_says_so(self, session):
        """Nothing here has a vector, so nothing can be asked what it is near."""
        builder = Builder(session)
        builder.exchange("How is it going?", "Slowly.")
        session.flush()

        unit = browse(session, EmbeddingKind.QA_PAIR).units[0]

        assert unit.embedded is False
        assert unit.text is None

    def test_an_unembedded_unit_keeps_its_id(self, session):
        """Selection and paging need a row to still be the same row on the next
        request, which a random id would not survive."""
        builder = Builder(session)
        builder.exchange("How is it going?", "Slowly.")
        session.flush()

        first = browse(session, EmbeddingKind.QA_PAIR).units[0]
        second = browse(session, EmbeddingKind.QA_PAIR).units[0]

        assert first.id == second.id

    def test_units_read_as_the_conversation(self, session):
        """Browsing renders through the same `turns_for` the search path uses,
        rather than a second rendering that could drift from it."""
        builder = Builder(session)
        builder.exchange("How is it going?", "Slowly, but it is going.")
        session.flush()

        page = browse(session, EmbeddingKind.QA_PAIR)
        turns = EmbeddingRepository(session).turns_for(
            page.units, places=ProjectRepository(session).places(PROJECT)
        )

        assert [turn.text for turn in turns[page.units[0].id].turns] == [
            "How is it going?",
            "Slowly, but it is going.",
        ]

    def test_paging_walks_a_declared_order(self, session):
        builder = Builder(session)
        for index in range(5):
            builder.exchange(f"Q{index}?", f"A{index}", question=index)
        session.flush()

        repository = EmbeddingRepository(session)
        page = repository.browse(
            project_id=PROJECT,
            kind=EmbeddingKind.QA_PAIR,
            filters=EmbeddingFilters(),
            limit=2,
            offset=2,
        )

        assert page.total == 5
        assert [unit.main_question for unit in page.units] == [2, 3]


class TestInterviewTurns:
    """What an interview-level chunk renders as.

    It used to render as nothing: `turns_for` skipped the kind outright, so the
    card fell back to the chunk's stored `text` -- the ``Q:``/``A:`` string
    built for the model -- and drew it as one flat paragraph. The unit that is
    supposed to be a whole conversation was the only one on the page that did
    not look like one.
    """

    def test_an_interview_reads_as_the_conversation(self, session):
        builder = Builder(session)
        builder.exchange("How is it going?", "Slowly.")
        builder.exchange("Why is that?", "The funding ran out.", question=1)
        session.flush()

        page = browse(session, EmbeddingKind.INTERVIEW)
        turns = EmbeddingRepository(session).turns_for(
            page.units, places=ProjectRepository(session).places(PROJECT)
        )[page.units[0].id]

        assert [turn.text for turn in turns.turns] == [
            "How is it going?",
            "Slowly.",
            "Why is that?",
            "The funding ran out.",
        ]
        assert turns.total == 4

    def test_a_long_interview_is_windowed_and_says_so(self, session):
        """A page of ten whole transcripts is not a list anybody can scan, so
        the card gets a window -- and `total` so it can admit to being one."""
        builder = Builder(session)
        for index in range(10):
            builder.exchange(f"Q{index}?", f"A{index}", question=index)
        session.flush()

        page = browse(session, EmbeddingKind.INTERVIEW)
        turns = EmbeddingRepository(session).turns_for(
            page.units, places=ProjectRepository(session).places(PROJECT)
        )[page.units[0].id]

        assert len(turns.turns) == INTERVIEW_PREVIEW_TURNS
        assert turns.total == 20
        assert turns.turns[0].text == "Q0?"

    def test_whole_interviews_turns_the_window_off(self, session):
        """A list browsing the interview unit is a list *of* interviews, and a
        six-turn window onto each of ten of them is ten openings."""
        builder = Builder(session)
        for index in range(10):
            builder.exchange(f"Q{index}?", f"A{index}", question=index)
        session.flush()

        page = browse(session, EmbeddingKind.INTERVIEW)
        turns = EmbeddingRepository(session).turns_for(
            page.units,
            whole_interviews=True,
            places=ProjectRepository(session).places(PROJECT),
        )[page.units[0].id]

        assert len(turns.turns) == turns.total == 20

    def test_the_window_opens_on_the_keyword_match(self, session):
        """A reader who arrived from a keyword search is here to see the
        keyword. A window fixed to the top would show the opening pleasantries
        -- the one part of an interview that is the same in all of them."""
        builder = Builder(session)
        for index in range(6):
            builder.exchange(f"Q{index}?", f"A{index}", question=index)
        builder.exchange("And the funding?", "The funding ran out.", question=6)
        session.flush()

        filters = EmbeddingFilters(keyword="funding")
        page = browse(session, EmbeddingKind.INTERVIEW, keyword="funding")
        turns = EmbeddingRepository(session).turns_for(
            page.units, filters, places=ProjectRepository(session).places(PROJECT)
        )[page.units[0].id]

        # The question that drew the marked answer, not the answer alone: a
        # match shown without what it answers is the thing the QA pair exists
        # to prevent.
        assert [turn.text for turn in turns.turns] == [
            "And the funding?",
            "The funding ran out.",
        ]
        assert turns.total == 14


class TestMessageTurns:
    """What one message chunk renders as.

    A question group with several probes produces one MESSAGE chunk per probe,
    so what each of them shows decides whether a list of them reads as distinct
    answers or as the same conversation written out N times.
    """

    def test_a_message_is_its_own_probe_and_answer(self, session):
        builder = Builder(session)
        builder.exchange("How is it going?", "Slowly.")
        builder.exchange("Why is that?", "The funding ran out.")
        session.flush()

        repository = EmbeddingRepository(session)
        page = repository.browse(
            project_id=PROJECT,
            kind=EmbeddingKind.MESSAGE,
            filters=EmbeddingFilters(),
            limit=100,
            offset=0,
        )
        turns = repository.turns_for(
            page.units, places=ProjectRepository(session).places(PROJECT)
        )

        assert [
            [turn.text for turn in turns[unit.id].turns] for unit in page.units
        ] == [
            ["How is it going?", "Slowly."],
            ["Why is that?", "The funding ran out."],
        ]

    def test_chunks_of_one_group_do_not_repeat_each_other(self, session):
        """The regression this replaced: each chunk was the whole group up to
        its own message, so three probes rendered as three growing prefixes of
        one conversation."""
        builder = Builder(session)
        builder.exchange("First?", "One.")
        builder.exchange("Second?", "Two.")
        builder.exchange("Third?", "Three.")
        session.flush()

        repository = EmbeddingRepository(session)
        page = repository.browse(
            project_id=PROJECT,
            kind=EmbeddingKind.MESSAGE,
            filters=EmbeddingFilters(),
            limit=100,
            offset=0,
        )
        turns = repository.turns_for(
            page.units, places=ProjectRepository(session).places(PROJECT)
        )

        rendered = [
            text
            for unit in page.units
            for text in (t.text for t in turns[unit.id].turns)
        ]

        assert len(rendered) == len(set(rendered))

    def test_a_message_with_no_probe_before_it_stands_alone(self, session):
        """A respondent writing twice in a row must not borrow the question of
        the message above it."""
        builder = Builder(session)
        builder.exchange("How is it going?", "Slowly.")
        builder.say(MessageRole.USER, "And getting slower.")
        session.flush()

        repository = EmbeddingRepository(session)
        page = repository.browse(
            project_id=PROJECT,
            kind=EmbeddingKind.MESSAGE,
            filters=EmbeddingFilters(),
            limit=100,
            offset=0,
        )
        turns = repository.turns_for(
            page.units, places=ProjectRepository(session).places(PROJECT)
        )

        assert [turn.text for turn in turns[page.units[-1].id].turns] == [
            "And getting slower."
        ]

    def test_the_answer_is_the_turn_marked_as_the_match(self, session):
        """`match` is what a client rings while searching, so it has to be the
        answer rather than the probe."""
        builder = Builder(session)
        builder.exchange("How is it going?", "Slowly.")
        session.flush()

        repository = EmbeddingRepository(session)
        page = repository.browse(
            project_id=PROJECT,
            kind=EmbeddingKind.MESSAGE,
            filters=EmbeddingFilters(),
            limit=100,
            offset=0,
        )
        turns = repository.turns_for(
            page.units, places=ProjectRepository(session).places(PROJECT)
        )
        matched = [turn for turn in turns[page.units[0].id].turns if turn.match]

        assert [turn.text for turn in matched] == ["Slowly."]


class TestMatchSpans:
    """Where a turn says what was searched for.

    Reported by the server so that the thing which decided a row is on screen is
    the thing that marks it -- the scope in particular is only knowable here."""

    @pytest.fixture
    def corpus(self, session):
        builder = Builder(session)
        builder.exchange("Fortæl om din stress", "Jeg var meget træt af stress")
        session.flush()
        return session

    def spans(self, session, keyword, scope="answer"):
        filters = EmbeddingFilters(keyword=keyword, keyword_scope=scope)
        page = browse(
            session, EmbeddingKind.MESSAGE, keyword=keyword, keyword_scope=scope
        )
        turns = EmbeddingRepository(session).turns_for(
            page.units, filters, places=ProjectRepository(session).places(PROJECT)
        )
        return [
            [(turn.text[start:end]) for start, end in turn.matches]
            for turn in turns[page.units[0].id].turns
        ]

    def test_marks_the_answer_it_matched(self, corpus):
        assert self.spans(corpus, "træt") == [[], ["træt"]]

    def test_leaves_the_question_alone_when_scoped_to_answers(self, corpus):
        """The same word is in the question, and under this scope it is not a
        match -- marking it would claim the search found something it did not."""
        assert self.spans(corpus, "stress") == [[], ["stress"]]

    def test_marks_the_question_when_asked_to(self, corpus):
        assert self.spans(corpus, "stress", "question") == [["stress"], []]

    def test_marks_both_sides_when_scoped_to_both(self, corpus):
        assert self.spans(corpus, "stress", "both") == [["stress"], ["stress"]]

    def test_a_prefix_places_the_mark(self, corpus):
        assert self.spans(corpus, "q:stress") == [["stress"], []]

    def test_marks_whole_words_for_a_wildcard(self, session):
        """The database matched the prefix; marking six letters and leaving the
        rest of the word dark would point at a fragment nobody searched for."""
        builder = Builder(session)
        builder.exchange("Og?", "på arbejdspladsen")
        session.flush()

        assert self.spans(session, "arbejd*") == [[], ["arbejdspladsen"]]

    def test_excluded_terms_are_not_marked(self, session):
        """The answer says "børn" and not "skole", so it is a hit. "skole" is on
        screen in the question above it, and marking it would point at the
        reason a chunk was *excluded*, inside one that was not."""
        builder = Builder(session)
        builder.exchange("Noget om skole?", "vores børn")
        session.flush()

        assert self.spans(session, "børn -skole") == [[], ["børn"]]

    def test_no_keyword_marks_nothing(self, session):
        builder = Builder(session)
        builder.exchange("Og?", "et svar")
        session.flush()

        page = browse(session, EmbeddingKind.MESSAGE)
        turns = EmbeddingRepository(session).turns_for(
            page.units, places=ProjectRepository(session).places(PROJECT)
        )

        assert all(turn.matches == [] for turn in turns[page.units[0].id].turns)


class TestExcludedSpans:
    """Where a term the query excluded shows up on the card anyway.

    It can, in two ways, and both are worth seeing rather than hiding: in text
    the scope never searched, and in a sibling turn of a grouped chunk, because
    the condition is checked per message and then lifted to the group."""

    def spans(self, session, keyword, kind=EmbeddingKind.MESSAGE, scope="answer"):
        filters = EmbeddingFilters(keyword=keyword, keyword_scope=scope)
        page = browse(session, kind, keyword=keyword, keyword_scope=scope)
        turns = EmbeddingRepository(session).turns_for(
            page.units, filters, places=ProjectRepository(session).places(PROJECT)
        )
        return [
            (
                [turn.text[a:b] for a, b in turn.matches],
                [turn.text[a:b] for a, b in turn.excluded],
            )
            for turn in turns[page.units[0].id].turns
        ]

    def test_marks_an_excluded_word_in_unsearched_text(self, session):
        """The scope is Answers, so the question was never searched -- but the
        word is on screen, and it is one the reader asked not to see."""
        builder = Builder(session)
        builder.exchange("Noget om skole?", "vores børn")
        session.flush()

        assert self.spans(session, "børn -skole") == [([], ["skole"]), (["børn"], [])]

    def test_marks_an_excluded_word_in_a_sibling_turn(self, session):
        """A pair qualifies when one message says børn and not skole. Another
        answer in the same pair is free to say skole, and does."""
        builder = Builder(session)
        builder.exchange("Og?", "vores børn")
        builder.exchange("Og videre?", "meget skole")
        session.flush()

        marked = self.spans(session, "børn -skole", EmbeddingKind.QA_PAIR)

        assert (["børn"], []) in marked
        assert ([], ["skole"]) in marked

    def test_a_match_wins_over_an_exclusion(self, session):
        """No character is marked twice, whatever a contradictory query asks."""
        builder = Builder(session)
        builder.exchange("Og?", "vores børn")
        session.flush()

        for matches, excluded in self.spans(session, "børn OR -børn"):
            assert not (matches and excluded)

    def test_nothing_excluded_without_a_negation(self, session):
        builder = Builder(session)
        builder.exchange("Og?", "vores børn")
        session.flush()

        assert all(excluded == [] for _, excluded in self.spans(session, "børn"))


class TestResponseModel:
    """Browsed units have to survive the response model, not just the query.

    The rest of this file calls the repository directly, which is why an
    un-embedded unit's id being rejected by `EmbeddingSearchHit` went unseen:
    every test passed and every request 500'd."""

    def test_an_unembedded_unit_serialises(self, session):
        """Its id is a `uuid5` of its coordinates -- deterministic, so version 5.
        The model asked for version 4 and rejected exactly the rows browsing
        exists to serve."""
        builder = Builder(session)
        builder.exchange("Og?", "et svar")
        session.flush()

        page = browse(session, EmbeddingKind.MESSAGE)
        turns = EmbeddingRepository(session).turns_for(
            page.units, places=ProjectRepository(session).places(PROJECT)
        )
        unit = page.units[0]

        hit = EmbeddingSearchHit.from_hit(
            unit,
            None,
            turns.get(unit.id),
            places=ProjectRepository(session).places(PROJECT),
        )

        assert hit.id == unit.id
        assert hit.embedded is False
        assert hit.score is None

    def test_an_embedded_unit_still_serialises(self, session):
        """The other half of the same contract: a real embedding row keeps its
        own version-4 id."""
        builder = Builder(session)
        builder.exchange("Og?", "et svar")
        session.flush()

        page = browse(session, EmbeddingKind.MESSAGE)
        unit = page.units[0]

        places = ProjectRepository(session).places(PROJECT)
        assert EmbeddingSearchHit.from_hit(unit, 0.5, None, places=places).score == 0.5


class TestTranscript:
    """The whole interview behind a hit, as the modal reads it.

    `turns_for` renders a chunk; this renders everything, which is the whole
    reason the two are separate methods -- what a transcript must *not* do is
    drop the turns a chunk left out.
    """

    def transcript(self, session, interview_id, **kwargs):
        return EmbeddingRepository(session).transcript(
            project_id=PROJECT,
            interview_id=interview_id,
            places=ProjectRepository(session).places(PROJECT),
            **kwargs,
        )

    def test_it_keeps_every_turn_not_only_the_chunk(self, session):
        builder = Builder(session)
        builder.exchange("Hvordan?", "godt", question=0)
        builder.exchange("Og arbejde?", "travlt", question=1)
        session.flush()

        turns = self.transcript(session, builder.interview.id)

        assert [turn.text for turn in turns] == [
            "Hvordan?",
            "godt",
            "Og arbejde?",
            "travlt",
        ]

    def test_it_carries_the_guide_coordinates(self, session):
        """What the modal scrolls by: the card knows its own section and
        question, and matching them against these is how it finds the place."""
        builder = Builder(session)
        builder.exchange("Hvordan?", "godt", section=1, question=2)
        session.flush()

        turns = self.transcript(session, builder.interview.id)

        assert all(turn.section == 1 and turn.main_question == 2 for turn in turns)

    def test_a_turn_before_the_first_question_survives(self, session):
        """`turns_for` drops these -- a chunk is a question group and this one
        belongs to none. A transcript is the conversation, so it keeps them."""
        builder = Builder(session)
        builder.say(MessageRole.ASSISTANT, "Velkommen.", section=None, question=None)
        builder.exchange("Hvordan?", "godt")
        session.flush()

        turns = self.transcript(session, builder.interview.id)

        assert turns[0].text == "Velkommen."
        assert turns[0].section is None

    def test_skipped_and_token_turns_are_kept(self, session):
        """Unlike a chunk, which drops both. A question the guide routed around
        and the token that closed a section are part of how the interview went,
        and the transcript page has always shown them."""
        builder = Builder(session)
        builder.say(MessageRole.ASSISTANT, "Sprunget over", skipped_by_condition=True)
        builder.say(MessageRole.ASSISTANT, next(iter(CustomToken)))
        builder.exchange("Hvordan?", "godt")
        session.flush()

        turns = self.transcript(session, builder.interview.id)

        assert [turn.text for turn in turns] == [
            "Sprunget over",
            next(iter(CustomToken)),
            "Hvordan?",
            "godt",
        ]
        assert turns[0].skipped is True
        assert turns[2].skipped is False

    def test_a_survey_item_moves_onto_the_answer(self, session):
        """Stored on the question, read on the answer: what a reader judges is
        the option *and* the options it was chosen from."""
        item = NumberItem(min=1, max=5)
        builder = Builder(session)
        builder.exchange("Hvor ofte?", "3", survey_item=item)
        session.flush()

        question, answer = self.transcript(session, builder.interview.id)

        assert question.survey_item is None
        assert answer.survey_item == item
        assert answer.survey_label == item.type

    def test_the_keyword_is_marked_in_the_answers(self, session):
        builder = Builder(session)
        builder.exchange("Er du stresset?", "ja jeg er stresset")
        session.flush()

        turns = self.transcript(session, builder.interview.id, keyword="stresset")

        question, answer = turns
        # Scope is "answer" by default, so the interviewer saying the word is
        # not a match -- the same rule the mosaic marks by.
        assert question.matches == []
        assert answer.matches == [(10, 18)]

    def test_the_scope_reaches_the_questions(self, session):
        builder = Builder(session)
        builder.exchange("Er du stresset?", "ja")
        session.flush()

        turns = self.transcript(
            session, builder.interview.id, keyword="stresset", keyword_scope="question"
        )

        assert turns[0].matches == [(6, 14)]

    def test_an_excluded_word_is_reported_separately(self, session):
        builder = Builder(session)
        builder.exchange("Og?", "børn men ikke arbejde")
        session.flush()

        turns = self.transcript(session, builder.interview.id, keyword="børn -arbejde")

        answer = turns[1]
        assert answer.matches == [(0, 4)]
        assert answer.excluded == [(14, 21)]

    def test_another_project_s_interview_is_absent_not_forbidden(self, session):
        """The route is authorised on the project, so an interview belonging
        elsewhere must not be readable through it."""
        builder = Builder(session)
        builder.exchange("Hvordan?", "godt")
        session.flush()

        with pytest.raises(NoResultFound):
            other = uuid.uuid4()
            EmbeddingRepository(session).transcript(
                project_id=other,
                interview_id=builder.interview.id,
                places=ProjectRepository(session).places(other),
            )

    def test_a_query_that_cannot_be_read_is_refused(self, session):
        builder = Builder(session)
        builder.exchange("Hvordan?", "godt")
        session.flush()

        with pytest.raises(KeywordQueryError):
            self.transcript(session, builder.interview.id, keyword="(stress")


class TestMarkupIsNotProse:
    """The SQL half of the rule `TestMarkup` pins in Python.

    Two expressions of one idea -- `match_spans` drops a span inside a tag, and
    the keyword condition strips tags before matching -- and they have to agree
    or a search returns a row with nothing in it to see.
    """

    def question(self, session, text):
        builder = Builder(session)
        builder.exchange(text, "et svar")
        session.flush()
        return builder

    def hits(self, session, keyword, scope="question"):
        return browse(
            session,
            EmbeddingKind.QA_PAIR,
            keyword=keyword,
            keyword_scope=scope,
        ).units

    def test_a_word_inside_an_href_does_not_select_the_row(self, session):
        self.question(
            session,
            'Læs mere <a href="https://ku.dk/Stressand-x.aspx">her</a>?',
        )

        assert self.hits(session, "stress*") == []

    def test_the_prose_in_the_same_question_still_selects_it(self, session):
        self.question(
            session,
            'Er du stresset? <a href="https://ku.dk/Stressand-x.aspx">her</a>',
        )

        assert len(self.hits(session, "stress*")) == 1

    def test_a_tag_name_is_not_a_word(self, session):
        # `<u>` is in this project's own guide, and a boundary-matched `u`
        # finds it: `<` and `>` are both non-word characters.
        self.question(session, "Hvor mange timer <u>i gennemsnit</u>?")

        assert self.hits(session, "u") == []

    def test_a_respondent_writing_a_tag_is_writing_text(self, session):
        """Answers are never rendered as markup, so they are not stripped."""
        builder = Builder(session)
        builder.exchange("Og?", "jeg skrev <b>fed</b> tekst")
        session.flush()

        assert len(self.hits(session, "b", scope="answer")) == 1


class TestInterviewCounts:
    """How many interviews a result set is drawn from, and which one a card is.

    A count of chunks says how much there is to read; it says nothing about
    whether it came from forty people or from one who talked a lot, which is
    the difference between a finding and an anecdote.
    """

    def test_the_count_is_of_interviews_not_chunks(self, session):
        first = Builder(session)
        first.exchange("How is it going?", "Slowly.", question=0)
        first.exchange("And now?", "Still slowly.", question=1)
        Builder(session).exchange("How is it going?", "Fine.", question=0)
        session.flush()

        page = browse(session, EmbeddingKind.QA_PAIR)

        assert page.total == 3
        assert page.interviews == 2

    def test_it_counts_everything_matched_not_the_page(self, session):
        for _ in range(4):
            Builder(session).exchange("How is it going?", "Slowly.")
        session.flush()

        page = EmbeddingRepository(session).browse(
            project_id=PROJECT,
            kind=EmbeddingKind.QA_PAIR,
            filters=EmbeddingFilters(),
            limit=1,
            offset=0,
        )

        assert len(page.units) == 1
        assert page.interviews == 4

    def test_a_filter_that_drops_an_interview_drops_it_from_the_count(self, session):
        Builder(session).exchange("How is it going?", "Slowly.")
        Builder(session).exchange("How is it going?", "The funding ran out.")
        session.flush()

        assert browse(session, EmbeddingKind.QA_PAIR, keyword="funding").interviews == 1

    def test_interviews_are_numbered_in_the_order_they_started(self, session):
        first = Builder(session, created_at=datetime(2026, 1, 1, tzinfo=UTC))
        second = Builder(session, created_at=datetime(2026, 2, 1, tzinfo=UTC))
        session.flush()

        numbers = EmbeddingRepository(session).interview_numbers(PROJECT)

        assert numbers[first.interview.id] == 1
        assert numbers[second.interview.id] == 2

    def test_the_number_does_not_move_when_a_filter_does(self, session):
        """The whole point of the number: it identifies an interview across
        searches, so it cannot be a rank within the current result set."""
        Builder(session, created_at=datetime(2026, 1, 1, tzinfo=UTC)).exchange(
            "Q?", "Slowly."
        )
        second = Builder(session, created_at=datetime(2026, 2, 1, tzinfo=UTC))
        second.exchange("Q?", "The funding ran out.")
        session.flush()

        numbers = EmbeddingRepository(session).interview_numbers(PROJECT)
        matched = browse(session, EmbeddingKind.QA_PAIR, keyword="funding").units

        assert [numbers[unit.interview_id] for unit in matched] == [2]

    def test_an_interview_no_filter_admits_is_still_numbered(self, session):
        """Numbering runs over the project, not over what a request left: a
        test run being hidden must not renumber the interviews after it."""
        Builder(
            session,
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
            type=InterviewType.SYNTHETIC_TEST,
        )
        real = Builder(session, created_at=datetime(2026, 2, 1, tzinfo=UTC))
        session.flush()

        assert (
            EmbeddingRepository(session).interview_numbers(PROJECT)[real.interview.id]
            == 2
        )


class TestTurnCoordinates:
    """Where each turn of a chunk sits in the guide.

    A card numbers its messages the way the transcript does, and inside one
    question group the probes are what differ -- so the number has to come from
    the turn rather than from the chunk it belongs to.
    """

    def test_every_turn_carries_its_place_in_the_guide(self, session):
        builder = Builder(session)
        builder.exchange("How is it going?", "Slowly.", section=2, question=1)
        session.flush()

        page = browse(session, EmbeddingKind.QA_PAIR)
        turns = (
            EmbeddingRepository(session)
            .turns_for(page.units, places=ProjectRepository(session).places(PROJECT))[
                page.units[0].id
            ]
            .turns
        )

        assert [(turn.section, turn.main_question) for turn in turns] == [
            (2, 1),
            (2, 1),
        ]

    def test_probes_inside_one_group_are_numbered_apart(self, session):
        builder = Builder(session)
        builder.exchange("How is it going?", "Slowly.", sub_question=1)
        builder.exchange("Why is that?", "The funding ran out.", sub_question=2)
        session.flush()

        page = browse(session, EmbeddingKind.QA_PAIR)
        turns = (
            EmbeddingRepository(session)
            .turns_for(page.units, places=ProjectRepository(session).places(PROJECT))[
                page.units[0].id
            ]
            .turns
        )

        assert [turn.sub_question for turn in turns] == [1, 1, 2, 2]

    def test_a_turn_the_guide_never_numbered_carries_nothing(self, session):
        builder = Builder(session)
        builder.exchange("How is it going?", "Slowly.")
        session.flush()

        page = browse(session, EmbeddingKind.QA_PAIR)
        turns = (
            EmbeddingRepository(session)
            .turns_for(page.units, places=ProjectRepository(session).places(PROJECT))[
                page.units[0].id
            ]
            .turns
        )

        assert [turn.sub_question for turn in turns] == [None, None]


class TestBrowseOrder:
    """Which interview a reader meets first.

    A researcher reads the top of a list more carefully than the bottom, so a
    fixed order quietly decides whose answers get the close reading. These are
    about that, not about the SQL.
    """

    @pytest.fixture
    def corpus(self, session):
        """Five interviews, started a day apart, one Q&A pair each."""
        interviews = []
        for day in range(1, 6):
            builder = Builder(session, created_at=datetime(2026, 1, day, tzinfo=UTC))
            builder.exchange("How is it going?", f"Answer {day}")
            interviews.append(builder.interview.id)
        session.flush()
        return interviews

    def order(self, session, order, seed=""):
        page = EmbeddingRepository(session).browse(
            project_id=PROJECT,
            kind=EmbeddingKind.QA_PAIR,
            filters=EmbeddingFilters(),
            limit=100,
            offset=0,
            order=order,
            seed=seed,
        )
        return [unit.interview_id for unit in page.units]

    def test_ascending_is_the_order_they_were_started(self, session, corpus):
        assert self.order(session, "interview_asc") == corpus

    def test_descending_is_the_reverse(self, session, corpus):
        assert self.order(session, "interview_desc") == list(reversed(corpus))

    def test_a_seed_is_an_order(self, session, corpus):
        """The same seed twice is the same list twice, which is what paging
        rests on: page two has to continue page one, not a new shuffle."""
        assert self.order(session, "random", "abc") == self.order(
            session, "random", "abc"
        )

    def test_a_different_seed_is_a_different_order(self, session, corpus):
        """Several seeds rather than two, because five interviews can land in
        the same order under two seeds by chance -- one time in 120, which is
        often enough to fail a suite. The claim is only that the seed is read
        at all: a shuffle that ignored it would give one order for all four."""
        orders = {
            tuple(str(interview) for interview in self.order(session, "random", seed))
            for seed in ("a", "b", "c", "d")
        }

        assert len(orders) > 1

    def test_a_shuffle_is_still_the_whole_corpus(self, session, corpus):
        assert sorted(map(str, self.order(session, "random", "abc"))) == sorted(
            map(str, corpus)
        )

    def test_paging_a_shuffle_does_not_repeat_or_skip(self, session, corpus):
        repository = EmbeddingRepository(session)
        seen = []
        for offset in (0, 2, 4):
            page = repository.browse(
                project_id=PROJECT,
                kind=EmbeddingKind.QA_PAIR,
                filters=EmbeddingFilters(),
                limit=2,
                offset=offset,
                order="random",
                seed="abc",
            )
            seen.extend(unit.interview_id for unit in page.units)

        assert seen == self.order(session, "random", "abc")

    def test_an_interview_s_chunks_stay_together_when_shuffled(self, session):
        """Interviews move; a conversation does not come apart. Reading one
        interview's answers in sequence is what the card numbers are for."""
        for day in range(1, 4):
            builder = Builder(session, created_at=datetime(2026, 1, day, tzinfo=UTC))
            for question in range(3):
                builder.exchange("Q?", f"A{question}", question=question)
        session.flush()

        order = self.order(session, "random", "abc")
        runs = [
            interview
            for index, interview in enumerate(order)
            if index == 0 or interview != order[index - 1]
        ]

        assert len(order) == 9
        assert len(runs) == 3

    def test_the_guide_still_orders_what_is_inside_one(self, session):
        builder = Builder(session, created_at=datetime(2026, 1, 1, tzinfo=UTC))
        for question in (2, 0, 1):
            builder.exchange("Q?", f"A{question}", question=question)
        session.flush()

        page = EmbeddingRepository(session).browse(
            project_id=PROJECT,
            kind=EmbeddingKind.QA_PAIR,
            filters=EmbeddingFilters(),
            limit=100,
            offset=0,
            order="random",
            seed="abc",
        )

        assert [unit.main_question for unit in page.units] == [0, 1, 2]


class TestQuestionFilterOnVectors:
    """The same reading of the question filter, on the path that scans stored
    vectors rather than messages.

    The browse groups messages and so gets containment for free; search,
    clustering and "more like this" scan rows that are already grouped, and have
    to be told what a question means about a unit that carries fewer coordinates
    than the filter names. These are what keep the two answers the same.
    """

    @pytest.fixture
    def corpus(self, session):
        """One interview answering two questions in two sections, with a stored
        vector per unit."""
        builder = Builder(session)
        builder.exchange("First?", "One.", section=0, question=0)
        builder.exchange("Second?", "Two.", section=1, question=0)
        session.flush()

        units = [
            (EmbeddingKind.QA_PAIR, 0, 0),
            (EmbeddingKind.QA_PAIR, 1, 0),
            (EmbeddingKind.SECTION, 0, None),
            (EmbeddingKind.SECTION, 1, None),
            (EmbeddingKind.INTERVIEW, None, None),
        ]
        for index, (kind, section, question) in enumerate(units):
            session.add(
                EmbeddingTable(
                    id=uuid.uuid4(),
                    kind=kind,
                    project_id=PROJECT,
                    interview_id=builder.interview.id,
                    section=section,
                    main_question=question,
                    **chunk_ids(builder.interview, section, question),
                    model="test",
                    dim=1,
                    chunk_key=f"unit-{index}",
                    content_hash=f"hash-{index}",
                    vector=b"\x00\x00\x80?",
                )
            )
        session.flush()
        return builder.interview.id

    def kept(self, session, kind, questions):
        ids, _, _ = EmbeddingRepository(session).vectors_for(
            project_id=PROJECT,
            places=ProjectRepository(session).places(PROJECT),
            kind=kind,
            filters=EmbeddingFilters(questions=selection(session, questions)),
        )
        return len(ids)

    def test_a_question_group_matches_its_coordinates_exactly(self, session, corpus):
        assert self.kept(session, EmbeddingKind.QA_PAIR, [(1, 0)]) == 1
        assert self.kept(session, EmbeddingKind.QA_PAIR, [(1, 1)]) == 0

    def test_a_section_matches_a_question_inside_it(self, session, corpus):
        """A section chunk carries a section and no question, so the pair it is
        asked about can only be read as one of its own."""
        assert self.kept(session, EmbeddingKind.SECTION, [(1, 0)]) == 1
        assert self.kept(session, EmbeddingKind.SECTION, [(2, 0)]) == 0

    def test_an_interview_matches_when_it_answered_the_question(self, session, corpus):
        """The unit that carries no coordinates at all. Containment is the only
        thing a question can mean about a whole transcript -- and the filter
        used to empty the view instead."""
        assert self.kept(session, EmbeddingKind.INTERVIEW, [(1, 0)]) == 1
        assert self.kept(session, EmbeddingKind.INTERVIEW, [(9, 9)]) == 0

    def test_an_interview_elsewhere_is_not_kept(self, session, corpus):
        """Containment is over the interview's own messages, not the project's:
        somebody else answering the question does not put this transcript in
        scope."""
        other = Builder(session)
        other.exchange("Third?", "Three.", section=2, question=0)
        session.add(
            EmbeddingTable(
                id=uuid.uuid4(),
                kind=EmbeddingKind.INTERVIEW,
                project_id=PROJECT,
                interview_id=other.interview.id,
                model="test",
                dim=1,
                chunk_key="unit-other",
                content_hash="hash-other",
                vector=b"\x00\x00\x80?",
            )
        )
        session.flush()

        assert self.kept(session, EmbeddingKind.INTERVIEW, [(2, 0)]) == 1


class TestBrowseGrouping:
    """Whether a page runs a conversation at a time or a question at a time.

    An ordering and nothing else: the same rows, blocked on a different axis.
    Grouping by the guide is what a reader comparing one question across people
    wants, and reading down an interview is what the default gives them.
    """

    @pytest.fixture
    def corpus(self, session):
        """Three interviews, a day apart, each answering the same two
        questions."""
        for day in range(1, 4):
            builder = Builder(session, created_at=datetime(2026, 1, day, tzinfo=UTC))
            builder.exchange("First?", f"One, {day}.", question=0)
            builder.exchange("Second?", f"Two, {day}.", question=1)
        session.flush()

    def coordinates(self, session, group_by):
        page = browse(
            session,
            EmbeddingKind.QA_PAIR,
            order="interview_asc",
            group_by=group_by,
        )
        return [unit.main_question for unit in page.units]

    def test_by_interview_reads_one_conversation_at_a_time(self, session, corpus):
        assert self.coordinates(session, "interview") == [0, 1, 0, 1, 0, 1]

    def test_by_guide_reads_one_question_at_a_time(self, session, corpus):
        assert self.coordinates(session, "guide") == [0, 0, 0, 1, 1, 1]

    def test_the_order_still_decides_who_comes_first_inside_a_block(
        self, session, corpus
    ):
        """Grouping blocks the page; `order` sequences the interviews within a
        block. Both are read, and neither replaces the other."""
        ascending = browse(
            session, EmbeddingKind.QA_PAIR, order="interview_asc", group_by="guide"
        )
        descending = browse(
            session, EmbeddingKind.QA_PAIR, order="interview_desc", group_by="guide"
        )
        first_question = [
            unit.interview_id for unit in ascending.units if unit.main_question == 0
        ]
        reversed_question = [
            unit.interview_id for unit in descending.units if unit.main_question == 0
        ]

        assert first_question == list(reversed(reversed_question))

    def test_nothing_leaves(self, session, corpus):
        by_interview = browse(session, EmbeddingKind.QA_PAIR, group_by="interview")
        by_guide = browse(session, EmbeddingKind.QA_PAIR, group_by="guide")

        assert by_interview.total == by_guide.total == 6

    def test_an_interview_has_no_coordinate_to_block_by(self, session, corpus):
        """The interview unit spans the guide, so grouping by it is the same
        page -- not an empty one, and not an error."""
        by_interview = browse(session, EmbeddingKind.INTERVIEW, order="interview_asc")
        by_guide = browse(
            session, EmbeddingKind.INTERVIEW, order="interview_asc", group_by="guide"
        )

        assert [unit.interview_id for unit in by_guide.units] == [
            unit.interview_id for unit in by_interview.units
        ]


class TestSections:
    """The unit between a question group and a whole interview.

    It exists for a guide that opens a section with a closed question and then
    asks the open ones about it: at QA-pair level the closed answer is dropped
    as scaffolding and the open answers have nothing saying what they are
    about. A section keeps them together.
    """

    def section(self, session, **filters):
        return EmbeddingRepository(session).browse(
            project_id=PROJECT,
            kind=EmbeddingKind.SECTION,
            filters=EmbeddingFilters(**filters),
            limit=100,
            offset=0,
        )

    def test_a_section_is_one_unit(self, session):
        builder = Builder(session)
        builder.exchange("How is it going?", "Slowly.", section=0, question=0)
        builder.exchange("And the funding?", "It ran out.", section=0, question=1)
        session.flush()

        page = self.section(session)

        assert page.total == 1
        assert (page.units[0].section, page.units[0].main_question) == (0, None)

    def test_sections_are_separate_units(self, session):
        builder = Builder(session)
        builder.exchange("How is it going?", "Slowly.", section=0)
        builder.exchange("And at home?", "Fine.", section=1)
        session.flush()

        assert [unit.section for unit in self.section(session).units] == [0, 1]

    def test_it_renders_as_the_whole_section(self, session):
        """Including the closed answer it opens with -- which is the unit's
        entire reason for existing, and is not a chunk of its own."""
        builder = Builder(session)
        builder.exchange(
            "How often were you stressed?",
            "Always",
            question=0,
            survey_item=NumberItem(),
            message_type=MessageType.SURVEY_ITEM,
        )
        builder.exchange("What caused it?", "Too many deadlines.", question=1)
        session.flush()

        page = self.section(session)
        turns = (
            EmbeddingRepository(session)
            .turns_for(page.units, places=ProjectRepository(session).places(PROJECT))[
                page.units[0].id
            ]
            .turns
        )

        assert [turn.text for turn in turns] == [
            "How often were you stressed?",
            "Always",
            "What caused it?",
            "Too many deadlines.",
        ]

    def test_a_section_of_only_closed_answers_is_not_a_unit(self, session):
        """The same rule a question group is held to, one level up. Otherwise a
        section is the door the survey answers walk back in through."""
        builder = Builder(session)
        builder.exchange(
            "What is your gender?",
            "Male",
            survey_item=NumberItem(),
            message_type=MessageType.SURVEY_ITEM,
        )
        session.flush()

        assert self.section(session).total == 0

    def test_a_turn_of_another_section_stays_out(self, session):
        builder = Builder(session)
        builder.exchange("How is it going?", "Slowly.", section=0)
        builder.exchange("And at home?", "Fine.", section=1)
        session.flush()

        page = self.section(session)
        turns = EmbeddingRepository(session).turns_for(
            page.units, places=ProjectRepository(session).places(PROJECT)
        )

        assert [turn.text for turn in turns[page.units[0].id].turns] == [
            "How is it going?",
            "Slowly.",
        ]

    def test_a_keyword_selects_the_section_holding_it(self, session):
        builder = Builder(session)
        builder.exchange("How is it going?", "Slowly.", section=0)
        builder.exchange("And the funding?", "The funding ran out.", section=1)
        session.flush()

        page = self.section(session, keyword="funding")

        assert [unit.section for unit in page.units] == [1]

    def test_the_counts_are_of_sections(self, session):
        first = Builder(session)
        first.exchange("How is it going?", "Slowly.", section=0)
        first.exchange("And at home?", "Fine.", section=1)
        Builder(session).exchange("How is it going?", "Quickly.", section=0)
        session.flush()

        page = self.section(session)

        assert (page.total, page.interviews) == (3, 2)


class TestCodeFilter:
    """`code:` reaching the database.

    The grammar is `test_keyword_query.py`'s and placing a name is
    `test_code_lookup.py`'s; these are what check that a coding actually selects
    the chunk it sits in.
    """

    @pytest.fixture
    def corpus(self, session):
        """Three exchanges, one code applied in each of the three ways worth
        distinguishing: on an answer, on a question, and on neither."""
        builder = Builder(session)
        stressed = builder.exchange(
            "How is the work going?", "I am stressed.", section=0, question=0
        )
        leading_question = builder.say(
            MessageRole.ASSISTANT,
            "You must be exhausted, surely?",
            section=0,
            question=1,
        )
        builder.say(MessageRole.USER, "Not especially.", section=0, question=1)
        builder.exchange(
            "Anything else?", "The commute is fine.", section=1, question=0
        )

        parent = CodeTable(
            id=uuid.uuid4(), project_id=PROJECT, name="Wellbeing", kind=CodeKind.GROUP
        )
        strain = CodeTable(
            id=uuid.uuid4(),
            project_id=PROJECT,
            parent_id=parent.id,
            name="Strain",
            kind=CodeKind.TAG,
        )
        leading = CodeTable(
            id=uuid.uuid4(), project_id=PROJECT, name="Leading", kind=CodeKind.TAG
        )
        session.add_all([parent, strain, leading])
        session.add(
            CodingTable(
                id=uuid.uuid4(),
                code_id=strain.id,
                message_id=stressed.id,
                user_id=uuid.uuid4(),
            )
        )
        session.add(
            CodingTable(
                id=uuid.uuid4(),
                code_id=leading.id,
                message_id=leading_question.id,
                user_id=uuid.uuid4(),
            )
        )
        session.flush()
        return session

    def count(self, session, keyword, kind=EmbeddingKind.MESSAGE, **filters):
        return browse(session, kind, keyword=keyword, **filters).total

    # -- selecting --------------------------------------------------------

    def test_a_code_selects_the_turn_it_is_on(self, corpus):
        assert self.count(corpus, "code:Strain") == 1

    def test_an_uncoded_corpus_position_is_not_selected(self, corpus):
        assert self.count(corpus, "code:Strain AND commute") == 0

    def test_a_subtree_reaches_a_child(self, corpus):
        """`Wellbeing` is a GROUP and is never applied; the branch under it is
        what holds the coding."""
        assert self.count(corpus, "code:Wellbeing/*") == 1

    def test_it_composes_with_words(self, corpus):
        assert self.count(corpus, "code:Strain AND stressed") == 1
        assert self.count(corpus, "code:Strain AND goldfish") == 0
        assert self.count(corpus, "code:Strain OR commute") == 2

    def test_it_composes_with_negation(self, corpus):
        """Every embeddable answer except the one carrying the code."""
        assert self.count(corpus, "-code:Strain") == 2

    # -- lifting to a unit ------------------------------------------------

    @pytest.mark.parametrize(
        ("kind", "expected"),
        [
            (EmbeddingKind.MESSAGE, 1),
            (EmbeddingKind.QA_PAIR, 1),
            (EmbeddingKind.SECTION, 1),
            (EmbeddingKind.INTERVIEW, 1),
        ],
    )
    def test_one_coding_is_seen_from_every_unit(self, corpus, kind, expected):
        """A chunk matches when a message inside it does -- the same lifting a
        keyword gets, because a code term is the same shape of predicate."""
        assert self.count(corpus, "code:Strain", kind=kind) == expected

    def test_a_section_with_no_coding_in_it_is_not_selected(self, corpus):
        """Section 1 holds only the commute exchange."""
        assert self.count(corpus, "code:Strain", kind=EmbeddingKind.SECTION) == 1

    # -- the interviewer turn ---------------------------------------------

    def test_a_coding_on_the_question_is_found_by_default(self, corpus):
        """The regression that would silently narrow the filter. `Leading` is on
        an interviewer turn, and the default keyword scope is "answer" -- but a
        code term never takes that default, so it is found anyway."""
        assert self.count(corpus, "code:Leading") == 1

    def test_the_default_scope_does_not_reach_it(self, corpus):
        """The same query as a *word* is confined to the answer, which is the
        behaviour the code term deliberately diverges from."""
        assert self.count(corpus, "exhausted") == 0

    def test_it_can_be_asked_for_explicitly(self, corpus):
        assert self.count(corpus, "q:code:Leading") == 1
        assert self.count(corpus, "a:code:Leading") == 0

    def test_a_coding_on_an_answer_is_not_a_coding_on_its_question(self, corpus):
        assert self.count(corpus, "a:code:Strain") == 1
        assert self.count(corpus, "q:code:Strain") == 0

    def test_the_segmented_control_does_not_move_a_code_term(self, corpus):
        """Whatever the control is set to, `code:` means both sides."""
        for scope in ("answer", "question", "both"):
            assert self.count(corpus, "code:Leading", keyword_scope=scope) == 1
            assert self.count(corpus, "code:Strain", keyword_scope=scope) == 1

    # -- what a coding cannot reach ---------------------------------------

    def test_a_coding_on_a_question_whose_answer_is_a_click_finds_nothing(
        self, session
    ):
        """Found on a real codebook, and correct rather than broken.

        A code term reaches an interviewer turn through the answer it drew, and
        a survey answer is not embeddable -- `should_embed_message` takes only
        TEXT and AUDIO. So there is no chunk for the coding to select, and the
        honest answer is none: the explore view shows the corpus, and this
        passage is not in it.

        Worth pinning because it reads as a bug from the outside. The codebook
        says the code has been applied; the filter returns nothing.
        """
        builder = Builder(session)
        asked = builder.say(MessageRole.ASSISTANT, "How often were you stressed?")
        # The answer is the click itself, which `should_embed_message` does not
        # take: only TEXT and AUDIO are corpus.
        builder.say(MessageRole.USER, "Never", message_type=MessageType.SURVEY_ITEM)

        code = CodeTable(
            id=uuid.uuid4(), project_id=PROJECT, name="Leading", kind=CodeKind.TAG
        )
        session.add(code)
        session.add(
            CodingTable(
                id=uuid.uuid4(),
                code_id=code.id,
                message_id=asked.id,
                user_id=uuid.uuid4(),
            )
        )
        session.flush()

        assert self.count(session, "code:Leading") == 0

    def test_the_same_coding_is_found_where_the_answer_is_free_text(self, session):
        """The other half of the pair, so the rule above reads as the chunk
        policy's doing and not as the code filter failing."""
        builder = Builder(session)
        asked = builder.say(MessageRole.ASSISTANT, "How often were you stressed?")
        builder.say(MessageRole.USER, "Most weeks, honestly.")

        code = CodeTable(
            id=uuid.uuid4(), project_id=PROJECT, name="Leading", kind=CodeKind.TAG
        )
        session.add(code)
        session.add(
            CodingTable(
                id=uuid.uuid4(),
                code_id=code.id,
                message_id=asked.id,
                user_id=uuid.uuid4(),
            )
        )
        session.flush()

        assert self.count(session, "code:Leading") == 1

    # -- errors -----------------------------------------------------------

    def test_a_name_nobody_can_place_is_refused(self, corpus):
        with pytest.raises(KeywordQueryError):
            self.count(corpus, "code:Nonsense")


class TestCoverageFilter:
    """`coded` -- whether a chunk carries any coding at all.

    The pass that closes a codebook: what have I not read yet. Deliberately not
    `code:` with a NOT in front, and the difference is the point -- see
    `test_uncoded_is_not_the_same_as_a_negated_code_term`.
    """

    @pytest.fixture
    def corpus(self, session):
        """One section with a coding in it, one without."""
        builder = Builder(session)
        marked = builder.exchange(
            "How is the work going?", "I am stressed.", section=0, question=0
        )
        # A second, uncoded turn in the *same* section, which is what makes the
        # negated-term reading differ from this one.
        builder.exchange("Anything else?", "The coffee is good.", section=0, question=1)
        builder.exchange("And at home?", "Fine, thanks.", section=1, question=0)

        code = CodeTable(
            id=uuid.uuid4(), project_id=PROJECT, name="Strain", kind=CodeKind.TAG
        )
        session.add(code)
        session.add(
            CodingTable(
                id=uuid.uuid4(),
                code_id=code.id,
                message_id=marked.id,
                user_id=uuid.uuid4(),
            )
        )
        session.flush()
        return session

    def count(self, session, kind=EmbeddingKind.SECTION, coded=None, **filters):
        """`coded` as the two coder axes now spell it.

        The axis that used to say this by itself is gone: "anybody has coded
        it" is `any` *or* `any`, and "nobody has" is `none` and `none`. Those
        are exactly the two readings the 2x2 was missing, which is what the
        operator was added for -- so translating here rather than rewriting
        every assertion keeps these as a check that the new model subsumes the
        old one, partitioning and all.
        """
        if coded == "any":
            filters |= {"coded_mine": "any", "coded_others": "any", "coder_join": "or"}
        elif coded == "none":
            filters |= {"coded_mine": "none", "coded_others": "none"}
        return browse(session, kind, **filters).total

    def test_absent_means_every_chunk(self, corpus):
        assert self.count(corpus) == 2

    def test_any_keeps_the_chunks_that_carry_one(self, corpus):
        assert self.count(corpus, coded="any") == 1

    def test_none_keeps_the_rest(self, corpus):
        assert self.count(corpus, coded="none") == 1

    def test_the_two_partition_the_corpus(self, corpus):
        """Unlike a negated code term, which overlaps its positive."""
        assert self.count(corpus, coded="any") + self.count(corpus, coded="none") == (
            self.count(corpus)
        )

    def test_uncoded_is_not_the_same_as_a_negated_code_term(self, corpus):
        """The coded section also holds an uncoded turn, so a negated term --
        checked per message and then lifted -- keeps it. The coverage filter
        asks about the chunk and does not."""
        assert self.count(corpus, keyword="-code:Strain") == 2
        assert self.count(corpus, coded="none") == 1

    @pytest.mark.parametrize(
        "kind",
        [
            EmbeddingKind.MESSAGE,
            EmbeddingKind.QA_PAIR,
            EmbeddingKind.SECTION,
            EmbeddingKind.INTERVIEW,
        ],
    )
    def test_every_unit_partitions(self, corpus, kind):
        """A MESSAGE chunk is the row and the rest are groups, so the two take
        different paths through the query. Neither may lose or double a chunk."""
        total = self.count(corpus, kind=kind)
        assert (
            self.count(corpus, kind=kind, coded="any")
            + self.count(corpus, kind=kind, coded="none")
            == total
        )

    def test_the_whole_interview_counts_as_coded(self, corpus):
        """One coding anywhere in it is enough: the unit spans the conversation."""
        assert self.count(corpus, kind=EmbeddingKind.INTERVIEW, coded="any") == 1
        assert self.count(corpus, kind=EmbeddingKind.INTERVIEW, coded="none") == 0

    def test_a_coding_on_the_question_counts_as_coded(self, session):
        """ "Uncoded" cannot disagree with `code:`, which reaches the question
        that drew an answer. A section whose question somebody marked is a
        section somebody has read."""
        builder = Builder(session)
        asked = builder.say(MessageRole.ASSISTANT, "You must be exhausted?")
        builder.say(MessageRole.USER, "Not especially.")

        code = CodeTable(
            id=uuid.uuid4(), project_id=PROJECT, name="Leading", kind=CodeKind.TAG
        )
        session.add(code)
        session.add(
            CodingTable(
                id=uuid.uuid4(),
                code_id=code.id,
                message_id=asked.id,
                user_id=uuid.uuid4(),
            )
        )
        session.flush()

        assert self.count(session, coded="any") == 1
        assert self.count(session, coded="none") == 0

    def test_it_composes_with_a_keyword(self, corpus):
        assert self.count(corpus, coded="none", keyword="coffee") == 1
        assert self.count(corpus, coded="any", keyword="coffee") == 0


class TestCoverageAxes:
    """`coded_mine` and `coded_others`, joined by `coder_join`.

    Two axes and an operator rather than one filter and a coder, because the
    questions a coder asks are about two scopes at once. Under `and` the pair
    names the four quadrants -- mine, theirs, both, neither -- and under `or`
    it names their complements, which is where the two readings a conjunction
    cannot give come from.
    """

    ADA = uuid.uuid4()
    BEN = uuid.uuid4()

    @pytest.fixture
    def corpus(self, session):
        """Four sections, one for each way two coders can have read one.

        Ada's, Ben's, both, and neither -- which is every cell the axes can
        pick out, so a test can name the one it means.
        """
        builder = Builder(session)
        hers = builder.exchange("How is work?", "I am stressed.", section=0, question=0)
        his = builder.exchange("And at home?", "Quite busy.", section=1, question=0)
        both = builder.exchange("Sleeping?", "Badly.", section=2, question=0)
        builder.exchange("Anything else?", "Not really.", section=3, question=0)

        code = CodeTable(
            id=uuid.uuid4(), project_id=PROJECT, name="Strain", kind=CodeKind.TAG
        )
        session.add(code)
        for message, coder in (
            (hers, self.ADA),
            (his, self.BEN),
            (both, self.ADA),
            (both, self.BEN),
        ):
            session.add(
                CodingTable(
                    id=uuid.uuid4(),
                    code_id=code.id,
                    message_id=message.id,
                    user_id=coder,
                )
            )
        session.flush()
        return session

    def count(self, session, **filters):
        return browse(session, EmbeddingKind.SECTION, **filters).total

    def test_the_corpus_is_four_sections(self, corpus):
        assert self.count(corpus) == 4

    # -- what the operator is for -----------------------------------------

    def test_coded_by_anyone(self, corpus):
        """The reading that is a disjunction, and so cannot be a quadrant:
        mine-or-theirs."""
        assert (
            self.count(
                corpus,
                coded_mine="any",
                coded_others="any",
                coder_join="or",
                coder_id=self.ADA,
            )
            == 3
        )

    def test_not_coded_by_both(self, corpus):
        """The other complement worth asking for: what still needs a reading,
        first or second. Everything except the section the two of them agree
        on."""
        assert (
            self.count(
                corpus,
                coded_mine="none",
                coded_others="none",
                coder_join="or",
                coder_id=self.ADA,
            )
            == 3
        )

    def test_or_is_the_complement_of_and(self, corpus):
        """The rule the whole 2x2 rests on. Each disjunction must be exactly
        the corpus less its conjunction, or the operator is not what the panel
        says it is."""
        total = self.count(corpus)
        for mine, others in (
            ("any", "any"),
            ("any", "none"),
            ("none", "any"),
            ("none", "none"),
        ):
            conjunction = self.count(
                corpus, coded_mine=mine, coded_others=others, coder_id=self.ADA
            )
            # De Morgan: `not (A and B)` is `not A or not B`, so the
            # complement of a quadrant is the *opposite* pair joined by `or`.
            flip = {"any": "none", "none": "any"}
            disjunction = self.count(
                corpus,
                coded_mine=flip[mine],
                coded_others=flip[others],
                coder_join="or",
                coder_id=self.ADA,
            )
            assert conjunction + disjunction == total

    def test_the_operator_is_inert_over_one_axis(self, corpus):
        """`or` of one thing is that thing. What lets a row left at "either"
        simply not participate, instead of widening the corpus to everything.
        """
        for setting in ("any", "none"):
            assert self.count(
                corpus, coded_mine=setting, coder_id=self.ADA
            ) == self.count(
                corpus, coded_mine=setting, coder_join="or", coder_id=self.ADA
            )

    def test_the_operator_alone_asks_nothing(self, corpus):
        assert self.count(corpus, coder_join="or") == 4

    # -- one coder's own --------------------------------------------------

    def test_coded_by_me(self, corpus):
        assert self.count(corpus, coded_mine="any", coder_id=self.ADA) == 2

    def test_not_coded_by_me_includes_what_somebody_else_coded(self, corpus):
        """Ben's section is coded, but not by Ada, so Ada has still not read
        it."""
        assert self.count(corpus, coded_mine="none", coder_id=self.ADA) == 2

    def test_mine_is_not_the_same_question_as_nobody(self, corpus):
        assert (
            self.count(
                corpus, coded_mine="none", coded_others="none", coder_id=self.ADA
            )
            == 1
        )
        assert self.count(corpus, coded_mine="none", coder_id=self.ADA) == 2

    # -- everybody else's -------------------------------------------------

    def test_coded_by_others(self, corpus):
        assert self.count(corpus, coded_others="any", coder_id=self.ADA) == 2

    def test_coded_by_nobody_else(self, corpus):
        assert self.count(corpus, coded_others="none", coder_id=self.ADA) == 2

    # -- the cells that need two axes -------------------------------------

    def test_the_review_pass(self, corpus):
        """What they have coded that I have not -- the cell a single coder
        scope could not express, and the reason for the third axis."""
        assert (
            self.count(corpus, coded_mine="none", coded_others="any", coder_id=self.ADA)
            == 1
        )

    def test_the_agreement_set(self, corpus):
        """Both of us marked it, which is what an agreement check is made of."""
        assert (
            self.count(corpus, coded_mine="any", coded_others="any", coder_id=self.ADA)
            == 1
        )

    def test_only_mine(self, corpus):
        """My readings nobody has checked."""
        assert (
            self.count(corpus, coded_mine="any", coded_others="none", coder_id=self.ADA)
            == 1
        )

    def test_nobody_has_read_it(self, corpus):
        """Neither of us, which is the quadrant a codebook is closed against."""
        assert (
            self.count(
                corpus, coded_mine="none", coded_others="none", coder_id=self.ADA
            )
            == 1
        )

    def test_the_four_two_axis_cells_partition_the_corpus(self, corpus):
        """Every section is read by Ada, by somebody else, by both, or by
        nobody -- so the four cells must add up and not overlap."""
        cells = [
            (mine, others) for mine in ("any", "none") for others in ("any", "none")
        ]
        total = sum(
            self.count(corpus, coded_mine=mine, coded_others=others, coder_id=self.ADA)
            for mine, others in cells
        )
        assert total == self.count(corpus)

    # -- a reader with no id ----------------------------------------------

    def test_without_a_reader_nothing_is_mine(self, corpus):
        """Not "ignore the axis": a caller that asked for their own codings and
        has no id has none, and saying so beats quietly widening the filter."""
        assert self.count(corpus, coded_mine="any") == 0
        assert self.count(corpus, coded_mine="none") == 4

    def test_a_coder_who_has_coded_nothing(self, corpus):
        stranger = uuid.uuid4()
        assert self.count(corpus, coded_mine="any", coder_id=stranger) == 0
        assert self.count(corpus, coded_others="any", coder_id=stranger) == 3

    # -- what the axes deliberately do not touch --------------------------

    def test_they_do_not_narrow_a_code_term(self, corpus):
        """A `code:` term counts anybody's codings, whatever the axes say.

        Narrowing it to the reader would empty the review pass by construction:
        under `coded_mine=none` a coder-scoped term cannot match, so asking for
        "their Strain codings I have not made" would always return nothing.
        """
        assert self.count(corpus, keyword="code:Strain") == 3
        assert (
            self.count(
                corpus,
                keyword="code:Strain",
                coded_mine="none",
                coded_others="any",
                coder_id=self.ADA,
            )
            == 1
        )


class TestCodeFacets:
    """`code_coverage` -- the number beside a code row.

    Its contract is that the badge and the filter agree: a code reading 3 is a
    code whose filter returns 3, so a number is never an invitation into an
    empty view. Most of these are that same assertion asked under a different
    filter.
    """

    @pytest.fixture
    def corpus(self, session):
        """Two sections. The first holds two coded answers -- one of them
        coded twice, with a parent and its child -- and the second holds one
        answer coded on the interviewer's turn."""
        builder = Builder(session)
        stressed = builder.exchange(
            "How is the work going?", "I am stressed.", section=0, question=0
        )
        tired = builder.exchange(
            "And otherwise?", "Tired, mostly.", section=0, question=1
        )
        leading_question = builder.say(
            MessageRole.ASSISTANT,
            "You must be exhausted, surely?",
            section=1,
            question=0,
        )
        builder.say(MessageRole.USER, "Not especially.", section=1, question=0)

        self.group = CodeTable(
            id=uuid.uuid4(), project_id=PROJECT, name="Wellbeing", kind=CodeKind.GROUP
        )
        self.strain = CodeTable(
            id=uuid.uuid4(),
            project_id=PROJECT,
            parent_id=self.group.id,
            name="Strain",
            kind=CodeKind.TAG,
        )
        self.fatigue = CodeTable(
            id=uuid.uuid4(),
            project_id=PROJECT,
            parent_id=self.group.id,
            name="Fatigue",
            kind=CodeKind.TAG,
        )
        self.leading = CodeTable(
            id=uuid.uuid4(), project_id=PROJECT, name="Leading", kind=CodeKind.TAG
        )
        session.add_all([self.group, self.strain, self.fatigue, self.leading])
        for code, message in (
            (self.strain, stressed),
            (self.fatigue, stressed),
            (self.fatigue, tired),
            (self.leading, leading_question),
        ):
            session.add(
                CodingTable(
                    id=uuid.uuid4(),
                    code_id=code.id,
                    message_id=message.id,
                    user_id=uuid.uuid4(),
                )
            )
        session.flush()
        return session

    def coverage(self, session, kind=EmbeddingKind.MESSAGE, **filters):
        return EmbeddingRepository(session).code_coverage(
            project_id=PROJECT, kind=kind, filters=EmbeddingFilters(**filters)
        )

    def counts(self, session, kind=EmbeddingKind.MESSAGE, **filters):
        found = self.coverage(session, kind, **filters)
        return {code_id: len(units) for code_id, units in found.units.items()}

    # -- what a badge counts ----------------------------------------------

    def test_a_code_counts_the_chunks_carrying_it(self, corpus):
        assert self.counts(corpus)[self.strain.id] == 1
        assert self.counts(corpus)[self.fatigue.id] == 2

    def test_a_code_nothing_carries_is_absent(self, corpus):
        """Read as zero by the client. Sending it would be sending the whole
        codebook back on every filter change to say nothing."""
        counts = self.counts(corpus)
        assert self.group.id not in counts

    def test_a_coding_on_the_interviewer_turn_counts_for_the_answer(self, corpus):
        # What a bare `code:` reaches -- its default scope is both sides, so a
        # badge counting only answers would offer a number the filter beat.
        assert self.counts(corpus)[self.leading.id] == 1

    def test_the_total_is_the_chunks_in_view(self, corpus):
        assert self.coverage(corpus).total == 3

    # -- agreeing with the filter -----------------------------------------

    @pytest.mark.parametrize(
        "kind", [EmbeddingKind.MESSAGE, EmbeddingKind.QA_PAIR, EmbeddingKind.SECTION]
    )
    def test_a_badge_is_what_its_filter_returns(self, corpus, kind):
        for code, name in (
            (self.strain, "Strain"),
            (self.fatigue, "Fatigue"),
            (self.leading, "Leading"),
        ):
            assert (
                self.counts(corpus, kind).get(code.id, 0)
                == browse(corpus, kind, keyword=f"code:{name}").total
            )

    def test_a_grouped_unit_counts_once_however_many_codings_it_holds(self, corpus):
        # Both section-0 answers are Fatigue, and they are one section.
        assert self.counts(corpus, EmbeddingKind.SECTION)[self.fatigue.id] == 1

    # -- counted over the current view ------------------------------------

    def test_a_keyword_narrows_what_is_counted(self, corpus):
        counts = self.counts(corpus, keyword="stressed")
        assert counts[self.strain.id] == 1
        assert self.fatigue.id in counts and counts[self.fatigue.id] == 1
        assert self.leading.id not in counts

    def test_a_coverage_axis_narrows_what_is_counted(self, corpus):
        # Chunks nobody has coded carry no codes, so every badge is empty.
        assert self.counts(corpus, coded_mine="none", coded_others="none") == {}

    def test_the_code_terms_in_the_query_are_not_applied(self, corpus):
        """The rule the whole endpoint rests on: filtering by one code must not
        take every other code's badge to zero, or the reader is inside a
        selection with nothing on screen offering a way out."""
        assert self.counts(corpus, keyword="code:Strain") == self.counts(corpus)

    def test_a_negated_code_term_is_pruned_rather_than_falsified(self, corpus):
        # Substituting a true condition for the leaf would make this `NOT True`
        # and empty every badge.
        assert self.counts(corpus, keyword="-code:Strain") == self.counts(corpus)

    def test_the_words_beside_a_code_term_still_apply(self, corpus):
        assert self.counts(corpus, keyword="code:Fatigue AND stressed") == self.counts(
            corpus, keyword="stressed"
        )


def embed_messages(session):
    """A stored MESSAGE vector for every respondent turn in the project.

    Two dimensions and a spread of directions, so a centroid of two seeds is
    not simply one of them again and the ranking has something to order by.
    The real numbers come from a model; what a test needs is only that they
    differ.
    """
    rows = (
        session.execute(
            select(MessageTable)
            .where(
                MessageTable.project_id == PROJECT,
                MessageTable.role == MessageRole.USER,
            )
            .order_by(MessageTable.message_id)
        )
        .scalars()
        .all()
    )
    for index, message in enumerate(rows):
        angle = index * math.pi / (2 * max(len(rows), 1))
        session.add(
            EmbeddingTable(
                id=uuid.uuid4(),
                kind=EmbeddingKind.MESSAGE,
                project_id=PROJECT,
                interview_id=message.interview_id,
                message_id=message.id,
                section=message.section,
                main_question=message.main_question,
                sub_question=message.sub_question,
                section_id=message.section_id,
                question_id=message.question_id,
                model="test",
                dim=2,
                chunk_key=f"message-{message.id}",
                content_hash=f"hash-{message.id}",
                vector=encode_vector([math.cos(angle), math.sin(angle)]),
            )
        )
    session.flush()


class TestLikeCode:
    """`like_code` -- the corpus ranked against what a code has been used on.

    The ranking itself is `_rank`'s and is tested with the search; what these
    pin is which chunks the centroid is built from, and which are left out of
    the answer.
    """

    @pytest.fixture
    def corpus(self, session):
        """Four embedded answers, two of them coded."""
        builder = Builder(session)
        first = builder.exchange(
            "How is work?", "I am stressed.", section=0, question=0
        )
        second = builder.exchange("And then?", "Very tired.", section=1, question=0)
        builder.exchange("At home?", "Fine, thanks.", section=2, question=0)
        builder.exchange("Anything else?", "Not really.", section=3, question=0)

        self.parent = CodeTable(
            id=uuid.uuid4(), project_id=PROJECT, name="Wellbeing", kind=CodeKind.GROUP
        )
        self.strain = CodeTable(
            id=uuid.uuid4(),
            project_id=PROJECT,
            parent_id=self.parent.id,
            name="Strain",
            kind=CodeKind.TAG,
        )
        self.fatigue = CodeTable(
            id=uuid.uuid4(),
            project_id=PROJECT,
            parent_id=self.parent.id,
            name="Fatigue",
            kind=CodeKind.TAG,
        )
        self.unused = CodeTable(
            id=uuid.uuid4(), project_id=PROJECT, name="Unused", kind=CodeKind.TAG
        )
        session.add_all([self.parent, self.strain, self.fatigue, self.unused])
        for code, message in ((self.strain, first), (self.fatigue, second)):
            session.add(
                CodingTable(
                    id=uuid.uuid4(),
                    code_id=code.id,
                    message_id=message.id,
                    user_id=uuid.uuid4(),
                )
            )
        session.flush()
        embed_messages(session)
        return session

    def like(self, session, ids, **kwargs):
        return EmbeddingRepository(session).like_code(
            project_id=PROJECT,
            code_ids=ids,
            kind=EmbeddingKind.MESSAGE,
            limit=10,
            **kwargs,
        )

    def test_it_averages_the_chunks_the_code_sits_on(self, corpus):
        seeds, _ = self.like(corpus, (self.strain.id,))

        assert seeds == 1

    def test_a_branch_averages_every_code_under_it(self, corpus):
        seeds, _ = self.like(corpus, (self.parent.id, self.strain.id, self.fatigue.id))

        assert seeds == 2

    def test_the_seeds_are_in_the_answer(self, corpus):
        """Kept rather than hidden. Whether the passages a code was built from
        sit together is the one thing this ranking says about the code itself,
        and a reader who wants only where it has *not* reached has `-code:x`,
        which is precise about which code it means."""
        _, page = self.like(corpus, (self.strain.id,))

        assert page.total == 4
        assert page.scored == 4
        assert len(page.hits) == 4

    def test_a_negated_term_is_how_a_reader_looks_away_from_them(self, corpus):
        """The filter the reader already has, rather than a flag here saying
        the same thing.

        Exact under MESSAGE, where a chunk *is* the coded row. Under a grouped
        unit it is the looser reading `-code:` has everywhere -- checked per
        message and then lifted, so a question group holding one coded turn and
        one uncoded one survives it. That difference is the grammar's and is
        pinned in `TestCodeFilter`; it is restated here because this is where a
        reader is pointed at the term.
        """
        _, page = self.like(
            corpus, (self.strain.id,), filters=EmbeddingFilters(keyword="-code:Strain")
        )

        assert page.total == 3

    def test_a_coded_but_unembedded_code_says_so_instead(self, session):
        """A badge counts what the *filter* reaches, and browsing works on a
        project nobody has embedded -- so a code can read 1 beside an action
        with no vector to average. The two refusals must not be the same
        sentence, because only one of them is true."""
        builder = Builder(session)
        answer = builder.exchange("How is work?", "I am stressed.")
        code = CodeTable(
            id=uuid.uuid4(), project_id=PROJECT, name="Strain", kind=CodeKind.TAG
        )
        session.add(code)
        session.add(
            CodingTable(
                id=uuid.uuid4(),
                code_id=code.id,
                message_id=answer.id,
                user_id=uuid.uuid4(),
            )
        )
        session.flush()
        # Deliberately not embedded.

        with pytest.raises(ValueError, match="not been embedded"):
            self.like(session, (code.id,))

    def test_a_code_nothing_carries_is_refused(self, corpus):
        """Not answered with the corpus in arbitrary order: a centroid of
        nothing is not a query, and a zero vector would score everything the
        same and look like an answer."""
        with pytest.raises(ValueError, match="nothing to be like"):
            self.like(corpus, (self.unused.id,))

    def test_it_ranks_within_the_filters(self, corpus):
        seeds, page = self.like(
            corpus, (self.strain.id,), filters=EmbeddingFilters(keyword="tired")
        )

        assert seeds == 1
        assert page.total == 1

    def test_a_coding_on_the_question_seeds_it_too(self, session):
        """The seed set is what a bare `code:` term selects, both sides of the
        exchange -- so what it is built from is what the filter would show."""
        builder = Builder(session)
        asked = builder.say(
            MessageRole.ASSISTANT, "You must be exhausted?", section=0, question=0
        )
        builder.say(MessageRole.USER, "Not especially.", section=0, question=0)
        code = CodeTable(
            id=uuid.uuid4(), project_id=PROJECT, name="Leading", kind=CodeKind.TAG
        )
        session.add(code)
        session.add(
            CodingTable(
                id=uuid.uuid4(),
                code_id=code.id,
                message_id=asked.id,
                user_id=uuid.uuid4(),
            )
        )
        session.flush()
        embed_messages(session)

        seeds, _ = self.like(session, (code.id,))
        assert seeds == 1


class TestMainAnswersOnly:
    """`main_answers_only` -- the MESSAGE unit narrowed to main questions.

    The explorer's "main question" unit is this filter over the turn vectors, so
    the browse list and the vector scan must leave out the same probes, and the
    grouped units must not notice it at all.
    """

    @pytest.fixture
    def corpus(self, session):
        """One question answered, then probed twice; another left unprobed."""
        builder = Builder(session)
        builder.exchange("How is work?", "Busy.", question=0, sub_question=0)
        builder.exchange("Busy how?", "Deadlines.", question=0, sub_question=1)
        builder.exchange("Which ones?", "Reports.", question=0, sub_question=2)
        builder.exchange("And home?", "Quiet.", question=1, sub_question=0)
        session.flush()
        embed_messages(session)
        return session

    def test_browsing_keeps_the_answers_to_main_questions(self, corpus):
        page = browse(corpus, EmbeddingKind.MESSAGE, main_answers_only=True)
        assert page.total == 2

        everything = browse(corpus, EmbeddingKind.MESSAGE)
        assert everything.total == 4

    def test_the_vector_scan_leaves_out_the_same_probes(self, corpus):
        page = EmbeddingRepository(corpus).search(
            project_id=PROJECT,
            query_vector=[1.0, 0.0],
            kind=EmbeddingKind.MESSAGE,
            filters=EmbeddingFilters(main_answers_only=True),
        )
        messages = {
            message.id: message.content
            for message in corpus.execute(select(MessageTable)).scalars()
        }
        assert sorted(messages[hit.embedding.message_id] for hit in page.hits) == [
            "Busy.",
            "Quiet.",
        ]

    def test_the_grouped_units_ignore_it(self, corpus):
        for kind in (EmbeddingKind.QA_PAIR, EmbeddingKind.SECTION):
            assert (
                browse(corpus, kind, main_answers_only=True).total
                == browse(corpus, kind).total
            )


class TestQuestionsNotPositions:
    """A message's position is a place in its own interview's copy of the
    guide. Here one interview ran section 1 reversed, as a shuffle would: what
    it asked at 1.1 is the guide's 1.7. The question filter and every position
    sent back go by the question."""

    @staticmethod
    def _reversed(session) -> InterviewGuide:
        guide = render_default_guide(session, PROJECT)
        assert guide is not None
        guide.question_sections[0].questions.reverse()
        return guide

    def _two(self, session):
        Builder(session).exchange("Question 1.1", "In order.")
        Builder(session, interview_guide=self._reversed(session)).exchange(
            "Question 1.7", "Shuffled."
        )
        session.flush()

    def answers(self, units, session) -> set[str]:
        turns = EmbeddingRepository(session).turns_for(
            units, places=ProjectRepository(session).places(PROJECT)
        )
        return {
            turn.text
            for unit in units
            for turn in turns[unit.id].turns
            if turn.role == TurnRole.RESPONDENT
        }

    def test_the_filter_selects_by_question(self, session):
        self._two(session)
        first = browse(session, EmbeddingKind.QA_PAIR, questions=[(0, 0)])
        last = browse(session, EmbeddingKind.QA_PAIR, questions=[(0, 6)])
        assert self.answers(first.units, session) == {"In order."}
        assert self.answers(last.units, session) == {"Shuffled."}

    def test_positions_are_sent_placed(self, session):
        self._two(session)
        repository = EmbeddingRepository(session)
        places = ProjectRepository(session).places(PROJECT)
        page = browse(session, EmbeddingKind.QA_PAIR)
        turns = repository.turns_for(page.units, places=places)
        placed = {
            hit.turns[-1].text: (hit.section, hit.main_question)
            for hit in (
                EmbeddingSearchHit.from_hit(unit, None, turns[unit.id], places=places)
                for unit in page.units
            )
        }
        assert placed == {"In order.": (0, 0), "Shuffled.": (0, 6)}
        for unit in page.units:
            assert {(t.section, t.main_question) for t in turns[unit.id].turns} == {
                placed[turns[unit.id].turns[-1].text]
            }

    def test_the_annotate_filter_selects_by_question(self, session):
        self._two(session)
        messages = AnalysisRepository(session).get_filtered_messages(
            PROJECT,
            select(InterviewTable.id),
            offset=0,
            limit=100,
            question_ids=ProjectRepository(session)
            .places(PROJECT)
            .question_ids([(0, 6)]),
        )
        assert {message.content for message in messages} == {
            "Question 1.7",
            "Shuffled.",
        }

    def _chunks(self, session):
        for interview in session.execute(select(InterviewTable)).scalars():
            session.add(
                EmbeddingTable(
                    kind=EmbeddingKind.QA_PAIR,
                    task=EmbeddingTask.DOCUMENT,
                    project_id=PROJECT,
                    interview_id=interview.id,
                    section=0,
                    main_question=0,
                    **chunk_ids(interview, 0, 0),
                    language="EN",
                    model="m",
                    format_version=1,
                    dim=1,
                    chunk_key=str(interview.id),
                    content_hash="h",
                    text="t",
                    vector=b"\x00\x00\x80\x3f",
                )
            )
        session.flush()

    def test_clustering_groups_chunks_by_question(self, session):
        self._two(session)
        self._chunks(session)
        _, _, coordinates = EmbeddingRepository(session).vectors_for(
            project_id=PROJECT, places=ProjectRepository(session).places(PROJECT)
        )
        assert sorted((c.section, c.main_question) for c in coordinates) == [
            (0, 0),
            (0, 6),
        ]

    def test_the_search_path_selects_chunks_by_question(self, session):
        self._two(session)
        self._chunks(session)
        repository = EmbeddingRepository(session)
        condition = repository._question_condition(
            PROJECT,
            EmbeddingKind.QA_PAIR,
            EmbeddingFilters(questions=selection(session, [(0, 6)])),
        )
        assert condition is not None
        chunks = session.execute(select(EmbeddingTable).where(condition)).scalars()
        guides = [
            session.get(InterviewTable, chunk.interview_id).interview_guide
            for chunk in chunks
        ]
        assert [g.question_sections[0].questions[0].main_question for g in guides] == [
            "Question 1.7"
        ]
