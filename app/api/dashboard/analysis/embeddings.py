from dataclasses import replace
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import UUID4
from sqlalchemy.exc import NoResultFound
from starlette.concurrency import run_in_threadpool

from ainterviewer.types import EmbeddingKind

from ....db.repositories.embedding import (
    DEFAULT_BROWSE_GROUPING,
    DEFAULT_BROWSE_ORDER,
    BrowseGrouping,
    BrowseOrder,
    EmbeddingFilters,
)
from ....db.search.code_lookup import CodeIndex
from ....db.search.keyword_query import Scope
from ....dependencies import (
    DBSession,
    ProjectEditor,
    ProjectViewer,
    ScopeChecker,
    require_preview,
)
from ....schemas.embeddings import (
    CodeFacets,
    EmbeddingBackfillResponse,
    EmbeddingBrowseResponse,
    EmbeddingCluster,
    EmbeddingClusterPoint,
    EmbeddingClusterResponse,
    EmbeddingCodeSimilarResponse,
    EmbeddingFilterParams,
    EmbeddingSearchResponse,
    EmbeddingSimilarResponse,
    EmbeddingStatus,
    InterviewTranscript,
    SearchPageParams,
    SurveyFacets,
)
from ....services.analysis.facets import code_facets, survey_facets
from ....services.analysis.filters import checked_keyword, parse_embedding_filters
from ....services.analysis.hits import search_hits
from ....services.analysis.points import point_groups
from ....services.analysis.samples import sample_scope
from ....services.embeddings.backfill import pending_chunks
from ....services.embeddings.client import EmbeddingUnavailable, embedding_client
from ....services.embeddings.clustering import (
    DEFAULT_MIN_CLUSTER_SIZE,
    DEFAULT_MIN_DIST,
    DEFAULT_N_NEIGHBORS,
    GroupAxis,
    cluster_vectors,
)
from ....services.embeddings.queue import chunk_queue
from ....services.embeddings.templates import QueryTask
from ....settings import app_settings
from ....types import GroupKind, PreviewFeature, Projection
from ....types import Scope as TokenScope
from ...errors import INVALID_KEYWORD_QUERY

# The whole explore surface is a preview feature; see `require_preview`.
# Analysis is closed to demo accounts, so these need the user scope as well.
router = APIRouter(
    dependencies=[
        Depends(require_preview(PreviewFeature.CODEBOOK)),
        Depends(ScopeChecker(TokenScope.USER)),
    ]
)


def embedding_filters(
    project_id: UUID4,
    db: DBSession,
    params: Annotated[EmbeddingFilterParams, Query()],
) -> EmbeddingFilters:
    """The filters a search asked for, parsed and checked against the project;
    see `parse_embedding_filters`."""
    return parse_embedding_filters(db, project_id, params)


@router.get(
    "/projects/{project_id}/analysis/embeddings/search", responses=INVALID_KEYWORD_QUERY
)
async def search_embeddings(
    project_id: UUID4,
    db: DBSession,
    jwt: ProjectViewer,
    filters: Annotated[EmbeddingFilters, Depends(embedding_filters)],
    page: Annotated[SearchPageParams, Query()],
    query: Annotated[str, Query(min_length=1, max_length=2000)],
    kind: EmbeddingKind = EmbeddingKind.QA_PAIR,
    task: QueryTask = QueryTask.RETRIEVAL,
    whole_interviews: bool = False,
) -> EmbeddingSearchResponse:
    """Semantic search over one project's embedded interview text.

    `task` selects the instruction the *query* is templated under; the stored
    vectors are task-free, so switching tasks costs a query embedding and
    nothing else. `kind` picks the unit searched -- QA pairs by default, since a
    lone answer is often too short to mean anything out of context.

    Paged with `limit`/`offset`, which together may not reach further than
    `MAX_SEARCH_DEPTH` into the ranking. Every page re-embeds the query and
    re-scores the candidate set, which is what keeps a page a function of the
    query and the corpus rather than of a cached ranking -- and `total` is the
    length of that ranking, not a count of things worth reading. Deep pages of
    a semantic search are the chunks that scored least.

    `whole_interviews` sends interview-unit hits whole rather than as the
    six-turn window a card normally gets -- see the browse endpoint, which is
    where a list of interviews usually comes from.
    """
    if not embedding_client.enabled:
        raise HTTPException(503, detail="Embedding is not enabled on this deployment")

    try:
        query_vector = await embedding_client.embed_query(query, task)
    except EmbeddingUnavailable as error:
        raise HTTPException(503, detail=f"Embedding server unavailable: {error}")

    try:
        result = db.embeddings.search(
            project_id=project_id,
            query_vector=query_vector,
            kind=kind,
            limit=page.limit,
            offset=page.offset,
            filters=filters,
        )
    except ValueError as error:
        # Raised when the query's dimension does not match what is stored,
        # i.e. the model changed and the corpus has not been re-embedded.
        raise HTTPException(409, detail=str(error))

    return EmbeddingSearchResponse(
        query=query,
        kind=kind,
        task=task,
        candidates=result.scored,
        total=result.total,
        interviews=result.interviews,
        offset=page.offset,
        items=search_hits(
            db,
            project_id,
            [(hit.embedding, hit.score) for hit in result.hits],
            filters,
            whole_interviews=whole_interviews,
        ),
    )


@router.get(
    "/projects/{project_id}/analysis/embeddings/browse", responses=INVALID_KEYWORD_QUERY
)
async def browse_embeddings(
    project_id: UUID4,
    db: DBSession,
    jwt: ProjectViewer,
    filters: Annotated[EmbeddingFilters, Depends(embedding_filters)],
    page: Annotated[SearchPageParams, Query()],
    kind: EmbeddingKind = EmbeddingKind.QA_PAIR,
    order: BrowseOrder = DEFAULT_BROWSE_ORDER,
    group_by: BrowseGrouping = DEFAULT_BROWSE_GROUPING,
    seed: Annotated[str, Query(max_length=64, pattern=r"^[A-Za-z0-9_-]*$")] = "",
    whole_interviews: bool = False,
) -> EmbeddingBrowseResponse:
    """The corpus in guide order, with no query and no vectors.

    The resting state of the list view, and the one endpoint here that does not
    need the corpus to have been embedded: it reads message rows and groups them
    into the requested unit itself. That is deliberate. Keyword search and
    structural filtering are things a researcher should be able to do on the day
    they finish collecting, not after somebody remembers to run a backfill.

    Where the project *has* been embedded, each unit is matched back to its
    stored vector, so a row browsed here can still be asked what it is near.
    `embedded` on each item says whether that is available.

    Paged with `limit`/`offset` like the ranked endpoints, but `total` means
    something stronger here: nothing was scored, so every row it counts is a row
    that matched the filters rather than the tail of a ranking.

    `order` defaults to `random`, which is a claim about reading rather than
    about data: a researcher reads the top of this list far more carefully than
    the bottom, so a fixed order means the same interviews are always the
    closely-read ones. `seed` is what makes a shuffle survive paging -- the
    same seed is the same order, so page two continues page one -- and a client
    that draws a fresh seed per page load gets a fresh shuffle per visit.
    Ignored by the other orders, which need no seed to be stable.

    `group_by` is the other half of that ordering and changes what the page is a
    page *of*: `interview` runs one conversation at a time, `guide` runs one
    question at a time with every respondent's answer to it together, which is
    the shape a cross-interview reading wants. Nothing leaves either way, and
    `order` still decides whose answer comes first inside a block. Ignored under
    the interview unit, which has no coordinates to block by.

    `whole_interviews` sends interview-unit hits as whole transcripts rather
    than as the six-turn window a card normally gets. A list of interviews is a
    list of transcripts, and a window onto each of ten of them is ten openings;
    the cost is the whole corpus on the wire a page at a time, so it is asked
    for rather than assumed.
    """
    result = db.embeddings.browse(
        project_id=project_id,
        kind=kind,
        filters=filters,
        limit=page.limit,
        offset=page.offset,
        order=order,
        seed=seed,
        group_by=group_by,
    )

    return EmbeddingBrowseResponse(
        kind=kind,
        total=result.total,
        interviews=result.interviews,
        offset=page.offset,
        items=search_hits(
            db,
            project_id,
            [(unit, None) for unit in result.units],
            filters,
            whole_interviews=whole_interviews,
        ),
    )


@router.get(
    "/projects/{project_id}/analysis/embeddings/survey-facets",
    responses=INVALID_KEYWORD_QUERY,
)
async def read_survey_facets(
    project_id: UUID4,
    db: DBSession,
    jwt: ProjectViewer,
    filters: Annotated[EmbeddingFilters, Depends(embedding_filters)],
) -> SurveyFacets:
    """What the cohort filter in the explore view is built from.

    The *items and their options* come from the whole sample, always: a filter
    must never remove the control that would undo it, so an option nobody left
    in view chose reads zero rather than disappearing.

    The *counts* are of the cohort the view is currently showing -- the
    interview filters, and the selections made in the other survey items. A
    count that ignored them said 62 male interviews beside a list drawn from 52,
    which reads as a bug in one of the two numbers rather than as two different
    questions. Each item is exempt from its own selection; `_facet_cohorts` has
    why.

    The keyword and question filters are deliberately not applied: they choose
    chunks, not people, and "interviews holding a matching chunk" is a
    different unit than the one every other number here is counted in.
    """
    filters = replace(filters, keyword=None, questions=None)
    # The scope is built *without* the survey filter, and the survey filter is
    # handed over separately: an item is exempt from its own selection, and a
    # scope that had already applied every selection would leave nothing for
    # that exemption to give back.
    scope = db.embeddings.interviews_in_scope(project_id, replace(filters, survey=None))

    return await run_in_threadpool(
        survey_facets,
        db.session,
        project_id,
        filters.sample.ids if filters.sample else None,
        scope,
        filters.survey,
    )


@router.get(
    "/projects/{project_id}/analysis/embeddings/code-facets",
    responses=INVALID_KEYWORD_QUERY,
)
async def read_code_facets(
    project_id: UUID4,
    db: DBSession,
    jwt: ProjectViewer,
    filters: Annotated[EmbeddingFilters, Depends(embedding_filters)],
    kind: EmbeddingKind = EmbeddingKind.QA_PAIR,
) -> CodeFacets:
    """How much of what is on screen each code accounts for.

    The badge beside a code row, and the number that decides whether clicking
    *filter* on it is worth doing. Counted over the corpus the view is
    currently showing, so it answers "how much of *this*" rather than "how much
    of the project" -- the same choice the cohort filter's tallies make, and for
    the same reason: two numbers counted over different corpora next to each
    other read as a bug in one of them.

    Every filter applies **except the code terms in the query itself**. A count
    that applied them would take every other code to zero the moment one was
    chosen, leaving the reader inside a selection with nothing on screen
    offering a way out of it. `without_code_terms` is how, and why pruning
    rather than substitution.

    `kind` is the unit, and has to be the one the list is showing: one coding
    is one message, one question group and one interview at once, so a number
    without its unit is three different numbers.

    The counts and the filter can still disagree in one corner: under a
    coverage axis, a grouped chunk is counted here if it carries the code
    anywhere in it, where filtering asks the coverage question of the coded
    rows alone. It takes a coverage axis *and* a code filter together to see
    it, and the alternative -- one query per code -- costs a codebook of round
    trips to close a gap nobody is standing in.
    """
    coverage = await run_in_threadpool(
        db.embeddings.code_coverage,
        project_id=project_id,
        kind=kind,
        filters=filters,
    )
    index = CodeIndex.for_project(db.session, project_id)
    return code_facets(index, coverage, kind)


@router.get(
    "/projects/{project_id}/analysis/embeddings/interviews/{interview_id}/transcript"
)
async def read_interview_transcript(
    project_id: UUID4,
    interview_id: UUID4,
    db: DBSession,
    jwt: ProjectViewer,
    keyword: Annotated[str | None, Query()] = None,
    keyword_scope: Scope = "answer",
) -> InterviewTranscript:
    """One interview in full, with the keyword query marked in it.

    The context around a hit. A card shows a question group; the question of
    whether an answer means what it appears to mean is usually settled by what
    was said just before or just after it, and that is a different unit than
    anything the mosaic can show.

    Deliberately not the messages endpoint the transcript page loads. That one
    carries annotations, comments and audio, and knows nothing about a keyword
    query; this one carries the query's marks and nothing else, because the
    reader arriving here arrived from a search and the first thing they need is
    to see where it hit. Annotating remains the page's, which this links to.

    `keyword` is optional and validated the same way the search endpoints
    validate it, so a query that cannot be read is a 400 here too rather than a
    transcript quietly rendered with nothing marked.
    """
    try:
        turns = db.embeddings.transcript(
            project_id=project_id,
            interview_id=interview_id,
            keyword=checked_keyword(keyword, db.session, project_id),
            keyword_scope=keyword_scope,
            places=db.projects.places(project_id),
        )
    except NoResultFound:
        raise HTTPException(404, detail="Interview not found")

    return InterviewTranscript(interview_id=interview_id, turns=turns)


@router.get(
    "/projects/{project_id}/analysis/embeddings/codes/{code_id}/similar",
    responses=INVALID_KEYWORD_QUERY,
)
async def find_embeddings_like_code(
    project_id: UUID4,
    code_id: UUID4,
    db: DBSession,
    jwt: ProjectViewer,
    filters: Annotated[EmbeddingFilters, Depends(embedding_filters)],
    page: Annotated[SearchPageParams, Query()],
    kind: EmbeddingKind = EmbeddingKind.QA_PAIR,
    subtree: bool = False,
    whole_interviews: bool = False,
) -> EmbeddingCodeSimilarResponse:
    """Chunks most like the ones a code has been applied to -- "find more like
    these".

    The other half of searching from a code, and the half that only exists once
    there is coded data. *Searching by definition* asks what the code says it
    is and needs nothing but the words; this asks what it has *become* in the
    hands of whoever applied it, which on a code used fifty times is a
    different and usually better query. Neither replaces the other, and a code
    nobody has used yet can only be asked the first.

    Costs no inference: every vector is already stored, so it works with the
    embedding server down.

    The already-coded chunks are in the results, near the top by construction.
    Left there rather than hidden: whether they sit together is the one thing
    this ranking says about the code *itself*, and a seed ranking low is a
    passage somebody coded loosely. A reader who wants only where the code has
    not reached writes `-code:x` in the keyword query, which is precise about
    which code it means and composes with every other filter.

    `subtree` averages the branch instead of the one code, which is what
    `code:x/*` selects. A GROUP is never applied on its own, so asking one
    without it is a query with no seeds -- a 409 saying so.
    """
    # Resolved either way, so that a code from another project is a 404 rather
    # than a centroid with no seeds wearing a 409.
    index = CodeIndex.for_project(db.session, project_id)
    branch = index.ids_under(code_id)
    if not branch:
        raise HTTPException(404, detail="Code not found")
    ids = branch if subtree else (code_id,)

    try:
        seeds, result = await run_in_threadpool(
            db.embeddings.like_code,
            project_id=project_id,
            code_ids=ids,
            kind=kind,
            limit=page.limit,
            offset=page.offset,
            filters=filters,
        )
    except ValueError as error:
        raise HTTPException(409, detail=str(error))

    return EmbeddingCodeSimilarResponse(
        code_id=code_id,
        seeds=seeds,
        candidates=result.scored,
        total=result.total,
        interviews=result.interviews,
        offset=page.offset,
        items=search_hits(
            db,
            project_id,
            [(hit.embedding, hit.score) for hit in result.hits],
            filters,
            whole_interviews=whole_interviews,
        ),
    )


@router.get(
    "/projects/{project_id}/analysis/embeddings/{embedding_id}/similar",
    responses=INVALID_KEYWORD_QUERY,
)
async def find_similar_embeddings(
    project_id: UUID4,
    embedding_id: UUID4,
    db: DBSession,
    jwt: ProjectViewer,
    filters: Annotated[EmbeddingFilters, Depends(embedding_filters)],
    page: Annotated[SearchPageParams, Query()],
    whole_interviews: bool = False,
) -> EmbeddingSimilarResponse:
    """Chunks most like an existing one -- "more like this".

    Costs no inference: the query vector is the one already stored, so this
    works even when the embedding server is down. Searches within the source's
    own kind and never returns the source itself, which is why `total` is one
    below `candidates` whenever the source survives the filters.

    Paged with `limit`/`offset` on the same terms as the search endpoint.
    """
    try:
        source, result = db.embeddings.similar_to(
            embedding_id=embedding_id,
            limit=page.limit,
            offset=page.offset,
            filters=filters,
        )
    except NoResultFound:
        raise HTTPException(404, detail="Embedding not found")
    except ValueError as error:
        raise HTTPException(409, detail=str(error))

    if source.project_id != project_id:
        # The route is authorised on project_id, so a chunk from elsewhere must
        # not be reachable through it.
        raise HTTPException(404, detail="Embedding not found")

    # The source is carded with the hits, so the lookups behind them are made
    # once for the whole response.
    source_hit, *hits = search_hits(
        db,
        project_id,
        [(source, 1.0), *((hit.embedding, hit.score) for hit in result.hits)],
        filters,
        whole_interviews=whole_interviews,
    )

    return EmbeddingSimilarResponse(
        source=source_hit,
        candidates=result.scored,
        total=result.total,
        interviews=result.interviews,
        offset=page.offset,
        items=hits,
    )


PREVIEW_CHARS = 240


@router.get(
    "/projects/{project_id}/analysis/embeddings/clusters",
    responses=INVALID_KEYWORD_QUERY,
)
async def cluster_embeddings(
    project_id: UUID4,
    db: DBSession,
    jwt: ProjectViewer,
    filters: Annotated[EmbeddingFilters, Depends(embedding_filters)],
    kind: EmbeddingKind = EmbeddingKind.QA_PAIR,
    projection: Projection = Projection.UMAP,
    min_cluster_size: Annotated[int, Query(ge=2, le=500)] = DEFAULT_MIN_CLUSTER_SIZE,
    min_samples: Annotated[int | None, Query(ge=1, le=500)] = None,
    n_neighbors: Annotated[int, Query(ge=2, le=200)] = DEFAULT_N_NEIGHBORS,
    min_dist: Annotated[float, Query(ge=0.0, le=1.0)] = DEFAULT_MIN_DIST,
    center_by_question: bool = False,
    center_by_language: bool = False,
    n_representatives: Annotated[int, Query(ge=1, le=10)] = 3,
) -> EmbeddingClusterResponse:
    """Cluster a project's chunks and project them to 2D.

    HDBSCAN in whatever space `projection` reduces to, with the scatter taken
    from the first two dimensions of that *same* space -- so the picture is
    always a sub-projection of where the clusters were found, never a separate
    fit. HDBSCAN rather than k-means because exploratory work does not know `k`
    up front, and because points it cannot place come back as outliers instead
    of being forced into the nearest blob.

    `projection=umap` (the default) reduces non-linearly to 2 dimensions and
    clusters in them. It separates neighbourhoods far more sharply than PCA,
    which is what makes the picture readable, but it costs seconds rather than
    milliseconds, reports no `explained_variance_2d`, and can manufacture a
    split between neighbourhoods that are not really apart -- check a suspicious
    cluster's representatives before believing it. **Distances on a UMAP
    scatter carry no meaning**: read which points sit together, never how far
    apart two clusters are or how large one looks. `projection=pca` is the fast
    linear alternative, and the one to use when the plot's geometry has to mean
    something.

    `n_neighbors` and `min_dist` are read under UMAP only -- the first trades
    local detail against global structure, the second how tightly points may
    pack.

    **Read the purities before reading the clusters.** Two things an embedding
    encodes that are scaffolding rather than content, both of which clustering
    will happily recover instead of a theme:

    - A QA-pair chunk repeats its interview question verbatim, and every
      respondent was asked the same one. `question_purity` near 1.0 means the
      cluster is a question; `center_by_question=true` subtracts each question's
      mean vector first.
    - A multilingual project embeds every language into one space, and the model
      separates languages before it separates topics -- on a Danish/English
      project the two largest clusters were simply Danish and English.
      `language_purity` near 1.0 means the cluster is a language;
      `center_by_language=true` subtracts each language's mean vector.

    Both centre on the composite key when set together, subtracting the mean of
    each language-within-question cell, which removes both confounds in one pass
    and costs no re-embedding. The cost is thinner cells: a cell of one chunk
    becomes the zero vector and collects at the origin. Filtering to a single
    `language` is the blunter alternative -- it analyses one language properly
    instead of comparing across them.

    `groups` carries a `language` row per language in scope alongside the guide
    rows, so the same scatter can be coloured by language directly. That is
    usually the fastest way to see whether a split is real.

    Computed per request rather than stored, so `min_cluster_size` stays an
    interactive control rather than a migration.
    """
    places = db.projects.places(project_id)
    ids, matrix, coordinates = db.embeddings.vectors_for(
        project_id=project_id, kind=kind, filters=filters, places=places
    )

    axes = [
        # The question a chunk belongs to, not the probe within it: a MESSAGE
        # chunk carries a sub_question, and centring per probe would subtract a
        # different mean from every turn of the same question.
        GroupAxis(
            name=GroupKind.QUESTION,
            keys=[point.question for point in coordinates],
            center=center_by_question,
        ),
        GroupAxis(
            name=GroupKind.LANGUAGE,
            keys=[point.language for point in coordinates],
            center=center_by_language,
        ),
    ]

    # Off the event loop: a UMAP fit is seconds of CPU (and a one-off numba
    # compile on a process's first call), which would otherwise stall every
    # other request in flight. PCA does not need this, but a branch that
    # sometimes blocks the loop is worse than one thread hop.
    result = await run_in_threadpool(
        cluster_vectors,
        ids,
        matrix,
        projection=projection,
        min_cluster_size=min_cluster_size,
        min_samples=min_samples,
        n_neighbors=n_neighbors,
        min_dist=min_dist,
        n_representatives=n_representatives,
        axes=axes,
    )

    # One hydration for every id any part of the response names.
    wanted = {
        embedding_id for c in result.clusters for embedding_id in c.representatives
    }
    representatives = {
        hit.id: hit
        for hit in search_hits(
            db,
            project_id,
            [(chunk, 1.0) for chunk in db.embeddings.hydrate(list(wanted)).values()],
            filters,
        )
    }
    previews = db.embeddings.previews(ids, PREVIEW_CHARS)

    # What every plotted point is, beyond where clustering put it -- so the
    # scatter can be coloured by the guide or by language as well as by the
    # clustering.
    by_id = dict(zip(ids, coordinates))

    return EmbeddingClusterResponse(
        kind=kind,
        n_points=len(result.points),
        n_clusters=len(result.clusters),
        n_outliers=result.n_outliers,
        projection=result.projection,
        components=result.components,
        explained_variance_2d=result.explained_variance_2d,
        centered_by_question=center_by_question,
        centered_by_language=center_by_language,
        clusters=[
            EmbeddingCluster(
                id=cluster.id,
                size=cluster.size,
                question_purity=cluster.purity.get(GroupKind.QUESTION),
                language_purity=cluster.purity.get(GroupKind.LANGUAGE),
                representatives=[
                    representatives[embedding_id]
                    for embedding_id in cluster.representatives
                    if embedding_id in representatives
                ],
            )
            for cluster in result.clusters
        ],
        groups=point_groups(
            db.session,
            project_id,
            [by_id[point.embedding_id] for point in result.points],
        ),
        points=[
            EmbeddingClusterPoint(
                id=point.embedding_id,
                cluster=point.cluster,
                probability=point.probability,
                x=point.x,
                y=point.y,
                preview=previews.get(point.embedding_id),
                section=by_id[point.embedding_id].section,
                main_question=by_id[point.embedding_id].main_question,
                sub_question=by_id[point.embedding_id].sub_question,
                language=by_id[point.embedding_id].language,
            )
            for point in result.points
        ],
    )


@router.get("/projects/{project_id}/analysis/embeddings/status")
async def get_embedding_status(
    project_id: UUID4,
    sample_id: UUID4,
    db: DBSession,
    jwt: ProjectViewer,
) -> EmbeddingStatus:
    """Coverage of the analysis sample `sample_id`, plus whether the embedding
    server is up.

    Coverage is what tells a client that an empty search means "nothing embedded
    yet" rather than "nothing matched". It is counted over the sample, like
    every other count Explore shows; the server and queue fields are not.

    The counts run in the threadpool: resolving a sample with survey rules
    reads its answers in Python, and Explore polls this during a backfill.
    """
    settings = app_settings.services.embedding

    def counts() -> tuple[dict[str, int], dict[str, int]]:
        sample = sample_scope(db, project_id, sample_id).ids
        return (
            db.embeddings.coverage(project_id, sample),
            db.embeddings.languages(project_id, sample),
        )

    coverage, languages = await run_in_threadpool(counts)
    return EmbeddingStatus(
        enabled=embedding_client.enabled,
        live=embedding_client.live,
        healthy=await embedding_client.health(),
        model=settings.model,
        dimension=settings.dimension,
        coverage=coverage,
        languages=languages,
        total=sum(coverage.values()),
        queue_depth=chunk_queue.depth,
        queue_dropped=chunk_queue.dropped,
    )


@router.post("/projects/{project_id}/analysis/embeddings/backfill", status_code=202)
async def trigger_embedding_backfill(
    project_id: UUID4,
    db: DBSession,
    jwt: ProjectEditor,
) -> EmbeddingBackfillResponse:
    """Queue everything in this project that has no current vector.

    Deriving the chunks is database work and happens here, in the request;
    embedding them is minutes of work against the inference server and is left
    to the background worker, which already batches, retries and survives a
    server outage. Poll the status endpoint -- `queue_depth` falling to zero is
    what "done" looks like.

    Idempotent: a chunk whose text, model and format version are unchanged is
    never queued, so re-triggering while a run is in flight adds nothing.
    """
    if not embedding_client.enabled:
        raise HTTPException(503, detail="Embedding is not enabled on this deployment")

    outstanding, failed = pending_chunks(
        db, model=app_settings.services.embedding.model, project_id=project_id
    )

    queued = sum(chunk_queue.put(chunk) for chunk in outstanding)

    return EmbeddingBackfillResponse(
        queued=queued,
        # Non-zero when the queue filled up: the rest stay unembedded until the
        # next trigger or a CLI run, rather than being silently forgotten.
        skipped=len(outstanding) - queued,
        failed_interviews=[str(interview_id) for interview_id, _ in failed],
        queue_depth=chunk_queue.depth,
    )
