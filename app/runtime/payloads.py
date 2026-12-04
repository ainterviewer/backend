"""Freezing content for the runtime version it runs on.

The backend keeps one copy of everything in its own library's shape (vB): the
editor, previews, analysis and exports read it, and migrations keep it current.
A worker is never handed that copy. When content is published, or a test runs
the draft, the backend freezes a `runtime_payload` in exactly the shape the
target runtime version accepts, has that version's worker confirm it runs it
(`/validate`), and stores it beside the version. The payload is never
converted again: it only changes by being frozen anew from the vB copy.

Serialising for a runtime version is "what the editor shows is what runs":

1. The vB dump is downgraded to the worker's schema version
   (`ainterviewer.compat`). A breaking change that cannot be expressed there
   raises `Unsupported`, naming the paths.
2. The result is fitted to the worker's `/schema`. A field the worker knows is
   written out with its stored value, so the worker's own defaults never
   decide anything. A field it does not know is dropped while it is at vB's
   default -- the feature is not used -- and kept otherwise, so `/validate`
   refuses it by name.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from pydantic import BaseModel

from ainterviewer.agents.config import AgentConfigs
from ainterviewer.compat import SCHEMA_VERSION, Kind, Unsupported, downgrade, upgrade
from ainterviewer.interview_guides import InterviewGuide
from ainterviewer.types import LanguageCode

from ..db.tables import ContentColumns
from ..errors import AppError
from ..types import ErrorCode
from .workers import PrepareRefused, Problem, Worker, WorkerUnavailable

type Json = dict[str, Any]

# Stands for a value the vB object has no counterpart for.
_MISSING = object()


class UnsupportedContent(AppError):
    """The content uses something its runtime version cannot run: a feature
    added since, or one a breaking change reshaped. `unsupported` holds the
    paths, in the form `/validate` names them (`guide.question_sections.0.
    questions.1.foo`). Removing the features, or moving to a newer runtime
    version, fixes it."""

    status = 409
    code = ErrorCode.UNSUPPORTED_CONTENT

    def __init__(self, runtime_version: str, problems: Iterable[Problem]):
        unsupported = sorted({problem.path for problem in problems})
        super().__init__(
            f"Interviewer version {runtime_version} does not support "
            f"{', '.join(unsupported)}. Remove these features, or move to a "
            "newer interviewer version.",
            runtime_version=runtime_version,
            unsupported=unsupported,
        )
        self.runtime_version = runtime_version
        self.unsupported = unsupported


class RuntimeUnavailable(AppError):
    """The worker of the runtime version the content runs on cannot be used,
    so nothing can be frozen for it or prepared on it."""

    status = 503
    code = ErrorCode.RUNTIME_UNAVAILABLE

    def __init__(self, error: WorkerUnavailable):
        super().__init__(
            f"Interviewer version {error.version} is not available right now. "
            "Try again in a moment.",
            runtime_version=error.version,
        )


# ── Serialising ──────────────────────────────────────────────────────────────


def serialise(value: BaseModel, kind: Kind, schema: Json, schema_version: int) -> Json:
    """`value`, a vB model of `kind`, in the shape of the runtime version
    whose `/schema` for that kind is `schema` and whose contract is at
    `schema_version`. Raises `Unsupported` for what the downgrade cannot
    express."""
    data = value.model_dump(mode="json")
    if schema_version < SCHEMA_VERSION:
        data = downgrade(kind, data, schema_version)
    return _fit(value, data, schema, schema)


def _resolve(node: Json, root: Json) -> Json:
    while "$ref" in node:
        name = node["$ref"].removeprefix("#/$defs/")
        node = root["$defs"][name]
    return node


def _accepts(node: Json, root: Json, data: Any) -> bool:
    """Whether the schema `node` could describe `data`, judged by its JSON
    type alone."""
    node = _resolve(node, root)
    if branches := node.get("anyOf") or node.get("oneOf"):
        return any(_accepts(branch, root, data) for branch in branches)
    kind = node.get("type")
    if kind is None:
        # An object model has `properties`; anything else untyped is `Any`.
        return isinstance(data, dict) or "properties" not in node
    kinds = kind if isinstance(kind, list) else [kind]
    return any(_is_json_type(data, name) for name in kinds)


def _is_json_type(data: Any, name: str) -> bool:
    match name:
        case "null":
            return data is None
        case "object":
            return isinstance(data, dict)
        case "array":
            return isinstance(data, list)
        case "string":
            return isinstance(data, str)
        case "boolean":
            return isinstance(data, bool)
        case "integer":
            return isinstance(data, int) and not isinstance(data, bool)
        case "number":
            return isinstance(data, int | float) and not isinstance(data, bool)
    return False


def _branch(node: Json, root: Json, data: Any) -> Json:
    """The schema `data` is described by: `node` itself, or the branch of a
    union `data` belongs to -- by its discriminator where the union has one,
    otherwise the branch of its JSON type that names most of its keys."""
    node = _resolve(node, root)
    branches = node.get("oneOf") or node.get("anyOf")
    if not branches:
        return node

    discriminator = node.get("discriminator")
    if discriminator and isinstance(data, dict):
        tag = data.get(discriminator["propertyName"])
        if (ref := discriminator.get("mapping", {}).get(tag)) is not None:
            return _branch({"$ref": ref}, root, data)

    fitting = [branch for branch in branches if _accepts(branch, root, data)]
    if not fitting:
        return {}
    if isinstance(data, dict) and len(fitting) > 1:
        return max(
            (_branch(branch, root, data) for branch in fitting),
            key=lambda branch: len(set(branch.get("properties", {})) & set(data)),
        )
    return _branch(fitting[0], root, data)


def _child(value: Any, key: str | int) -> Any:
    if isinstance(key, int):
        if isinstance(value, list | tuple) and key < len(value):
            return value[key]
        return _MISSING
    if isinstance(value, BaseModel):
        return getattr(value, key) if key in type(value).model_fields else _MISSING
    if isinstance(value, dict):
        return value.get(key, _MISSING)
    return _MISSING


def _at_default(value: Any, key: str) -> bool:
    """Whether the field `key` of the vB model `value` holds its default."""
    if not isinstance(value, BaseModel):
        return False
    field = type(value).model_fields.get(key)
    if field is None or field.is_required():
        return False
    default = field.get_default(call_default_factory=True, validated_data={})
    return getattr(value, key) == default


def _fit(value: Any, data: Any, node: Json, root: Json) -> Any:
    node = _branch(node, root, data)

    if isinstance(data, dict):
        properties = node.get("properties")
        if properties is None:
            # A mapping: every value of the same schema, if it has one.
            extra = node.get("additionalProperties")
            if not isinstance(extra, dict):
                return data
            return {
                key: _fit(_child(value, key), item, extra, root)
                for key, item in data.items()
            }
        fitted = {}
        for key, item in data.items():
            if key in properties:
                fitted[key] = _fit(_child(value, key), item, properties[key], root)
            elif not _at_default(value, key):
                # Unknown to the worker and in use: kept for `/validate` to
                # refuse by name.
                fitted[key] = item
        return fitted

    if isinstance(data, list) and isinstance(items := node.get("items"), dict):
        return [
            _fit(_child(value, n), item, items, root) for n, item in enumerate(data)
        ]

    return data


# ── Freezing ─────────────────────────────────────────────────────────────────


def _at(prefix: str, error: Unsupported) -> list[Problem]:
    return [
        Problem(path=f"{prefix}.{path}" if path else prefix, message="Not supported")
        for path in error.paths
    ]


def freeze(content: ContentColumns, runtime_version: str) -> Json:
    """`content` as `runtime_version` runs it: the guide rendered in each of
    its languages, its agent configs and prompt overrides, in that version's
    shape and confirmed by its worker.

    Raises `UnsupportedContent` naming what the version cannot run, and
    `RuntimeUnavailable` when its worker cannot be reached.
    """
    try:
        with Worker(runtime_version) as worker:
            return _freeze(content, worker)
    except WorkerUnavailable as error:
        raise RuntimeUnavailable(error) from error


def _freeze(content: ContentColumns, worker: Worker) -> Json:
    info = worker.version()
    schema = worker.schema()
    problems: list[Problem] = []

    fallback = [content.default_language]
    guides: dict[LanguageCode, Json] = {}
    for language in content.languages:
        try:
            guides[language] = serialise(
                content.guide.render(language, fallback),
                Kind.INTERVIEW_GUIDE,
                schema["interview_guide"],
                info.schema_version,
            )
        except Unsupported as error:
            problems += _at("guide", error)

    try:
        agent_configs = serialise(
            content.agent_configs,
            Kind.AGENT_CONFIGS,
            schema["agent_configs"],
            info.schema_version,
        )
    except Unsupported as error:
        problems += _at("agent_configs", error)
        agent_configs = {}

    prompt_overrides = dict(content.prompt_overrides)

    if not problems:
        # Every language has the guide's structure, so a feature the version
        # lacks shows up at the same path in each: one report per path.
        for guide in guides.values():
            problems += worker.validate({"guide": guide})
        problems += worker.validate(
            {"agent_configs": agent_configs, "prompt_overrides": prompt_overrides}
        )

    if problems:
        raise UnsupportedContent(worker.runtime_version, problems)

    return {
        "schema_version": info.schema_version,
        # The library that confirmed it, for the record: a patch release
        # later runs it as well.
        "lib_version": info.lib_version,
        "guides": guides,
        "agent_configs": agent_configs,
        "prompt_overrides": prompt_overrides,
    }


def frozen_guide(payload: Json, language: LanguageCode) -> Json:
    """The guide `payload` holds for `language`."""
    try:
        return payload["guides"][language]
    except KeyError:
        raise ValueError(f"The frozen content has no guide in {language}") from None


# ── Preparing an interview ───────────────────────────────────────────────────


class StartPointRefused(AppError):
    """A test cannot start where it was asked to: the start point is not in
    the guide, or nothing is left to ask from it."""

    status = 422


@dataclass
class PreparedGuide:
    """An interview's own guide, as `prepare_guide` made it."""

    runtime_version: str
    # As the runtime version runs it, in its shape: `interview.runtime_guide`.
    runtime_guide: Json
    # The same guide in this library's shape: `interview.interview_guide`.
    interview_guide: InterviewGuide
    # The question a test started part-way now starts at.
    start_question_id: UUID | None


def prepare_guide(
    runtime_version: str,
    payload: Json,
    language: LanguageCode,
    *,
    start_section_id: UUID | None = None,
    start_question_id: UUID | None = None,
    reduce: bool = False,
) -> PreparedGuide:
    """One interview's own guide, from the frozen `payload`'s guide in
    `language`, made by its runtime version's worker (`Worker.prepare`):
    cut to a start point, shuffled, reduced.

    The backend's copy is that very guide, upgraded to this library's schema
    version and read with its models, so it holds everything the worker
    decided -- order, cut, the options' drawn order -- and nothing the frozen
    content lacked: a field the runtime version does not know was only left
    out of the payload at its default (`serialise`), which it reads back as.
    Raises `StartPointRefused` and `RuntimeUnavailable`.
    """
    try:
        with Worker(runtime_version) as worker:
            schema_version = worker.version().schema_version
            prepared = worker.prepare(
                frozen_guide(payload, language),
                start_section_id=start_section_id,
                start_question_id=start_question_id,
                reduce=reduce,
            )
    except WorkerUnavailable as error:
        raise RuntimeUnavailable(error) from error
    except PrepareRefused as error:
        start = [p for p in error.problems if p.path.startswith("start_")]
        if start:
            raise StartPointRefused(start[0].message) from error
        # The guide was confirmed by this very version when it was frozen.
        raise

    return PreparedGuide(
        runtime_version=runtime_version,
        runtime_guide=prepared.guide,
        interview_guide=as_interview_guide(prepared.guide, schema_version),
        start_question_id=prepared.start_question_id,
    )


def as_interview_guide(guide: Json, schema_version: int) -> InterviewGuide:
    """A guide in a runtime version's shape, at `schema_version`, as this
    library's model."""
    return InterviewGuide.model_validate(
        upgrade(Kind.INTERVIEW_GUIDE, guide, schema_version)
    )


def as_agent_configs(agent_configs: Json, schema_version: int) -> AgentConfigs:
    """Agent configs in a runtime version's shape, at `schema_version`, as
    this library's model: lossless for frozen ones, as `as_interview_guide`."""
    return AgentConfigs.model_validate(
        upgrade(Kind.AGENT_CONFIGS, agent_configs, schema_version)
    )
