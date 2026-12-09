"""Explore's result cards, from the chunks a search, browse or map chose."""

from collections.abc import Sequence
from uuid import UUID

from ...db.crud import InterviewDataBase
from ...db.repositories.embedding import EmbeddingFilters
from ...schemas.embeddings import EmbeddingSearchHit, HitSource


def search_hits(
    db: InterviewDataBase,
    project_id: UUID,
    scored: Sequence[tuple[HitSource, float | None]],
    filters: EmbeddingFilters,
    *,
    whole_interviews: bool = False,
) -> list[EmbeddingSearchHit]:
    """One card per chunk, in the order given, with the score it was given.

    Each card carries the chunk's turns, its interview's number and its place
    in the current guide. Those are looked up for the whole list at once, which
    costs a response one query each rather than one per card. `filters` is
    passed through to `turns_for`, which marks the keyword matches in the turns.
    """
    places = db.projects.places(project_id)
    turns = db.embeddings.turns_for(
        [chunk for chunk, _ in scored],
        filters,
        whole_interviews=whole_interviews,
        places=places,
    )
    numbers = db.embeddings.interview_numbers(project_id)
    return [
        EmbeddingSearchHit.from_hit(
            chunk,
            score,
            turns.get(chunk.id),
            numbers.get(chunk.interview_id),
            places=places,
        )
        for chunk, score in scored
    ]
