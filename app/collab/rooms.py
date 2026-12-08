"""Rooms: the docs editors of a setup page are connected to, one per
project and live part (guide, consent, welcome; `parts.py`).

A room holds the part's doc, relays the y-sync and awareness protocols
between its editors (`pycrdt.websocket.YRoom`), and saves: a couple of
seconds after the last change, the doc's state is stored and, when it makes
a valid value, projected into the part's column on `projectcontent`, which
moves the part's revision. Everything else -- publishing, tests, analysis
-- goes on reading the column.

**The registry is per-process**, like `InterviewSessionManager`. Two workers
would hold two rooms for one project, each saving over the other; more than
one worker needs the rooms relayed (Redis pub/sub) first.

Writes to the column the doc did not make -- restore, translation, a
language removed, the PUTs -- are merged into an open room's doc rather
than lost under its next save: a session listener (below) notices the
column changing on commit and asks the room to save, and a save that finds
the column moved first merges that write in (`merge_guide_data`).
With no room open the next one to open does the same.

The server's own state reaches editors through awareness, as the server's
entry: `{"server": true, "doc_id": ..., "revision": n, "errors": [...],
"saved_at": t}`.
"""

from __future__ import annotations

import asyncio
import gc
import json
import logging
import time
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager
from typing import Any
from uuid import UUID

from pycrdt import (
    Channel,
    Decoder,
    Doc,
    YMessageType,
    YSyncMessageType,
    create_awareness_message,
)
from pycrdt.websocket import YRoom
from sqlalchemy import event, inspect
from sqlalchemy.orm import Session, object_session

from ..db.crud import InterviewDataBase
from ..db.tables import ProjectContentTable
from ..types import ContentError, ContentPart, ContentVersionKind, blocking
from .guide_doc import doc_id, merge_guide_data
from .parts import LIVE_PARTS, DocPart

logger = logging.getLogger(__name__)

#: How long after the last change a room saves.
SAVE_DELAY = 2.0
#: How long a room goes without changes before keeping an `auto` version of
#: what it saved.
SNAPSHOT_IDLE = 300.0
#: The transaction origin of the server's own writes to a doc.
SERVER_ORIGIN = "server"
#: What a save's write answers when the project's languages moved under the
#: room: nothing was saved, and the doc is brought in line first.
_LANGUAGES_MOVED: Any = object()

type DBFactory = Callable[[], AbstractContextManager[InterviewDataBase]]


def _foreign_languages(value: Any, languages: Iterable[str]) -> set[str]:
    """The languages `value` has text in that are not `languages`."""
    texts = getattr(value, "texts", None)
    if texts is None:
        return set()
    return {
        language for _, text in texts() for language, written in text.items() if written
    } - set(languages)


class ReadOnlyChannel(Channel):
    """A viewer's connection: it syncs and shows presence, and whatever it
    sends to change the doc is dropped."""

    def __init__(self, channel: Channel):
        self._channel = channel

    @property
    def path(self) -> str:
        return self._channel.path

    async def send(self, message: bytes) -> None:
        await self._channel.send(message)

    async def recv(self) -> bytes:
        return await self.__anext__()

    async def __anext__(self) -> bytes:
        while True:
            message = await self._channel.__anext__()
            if (
                len(message) > 1
                and message[0] == YMessageType.SYNC
                and message[1] != YSyncMessageType.SYNC_STEP1
            ):
                continue
            return message


class DocMismatchError(Exception):
    """A client's copy of the doc is of another lineage than the room's: the
    doc was dropped and seeded again since it loaded. Merging it would add
    every item a second time, so it must start over."""


class ContentRoom:
    def __init__(
        self,
        project_id: UUID,
        part: DocPart,
        db: DBFactory,
        doc: Doc,
        synced_revision: int,
        base: dict[str, Any],
        languages: tuple[str, ...],
        default_language: str,
        errors: list[ContentError] | None,
    ):
        self.project_id = project_id
        self.part = part
        self._db = db
        self.doc = doc
        self.doc_id = doc_id(doc)
        #: The part's revision the doc last agreed with, and the part's JSON
        #: then: the base of a merge when the column moves.
        self.synced_revision = synced_revision
        self.base = base
        #: The project's languages: every text has one per language.
        self.languages = languages
        self.default_language = default_language
        self.errors = errors
        self.room = YRoom(ydoc=doc, log=logger)
        self._lock = asyncio.Lock()
        self._changed = asyncio.Event()
        #: A save changed the part since the last `auto` version.
        self._unsnapshotted = False
        self._last_change = time.monotonic()
        self._tasks: list[asyncio.Task] = []
        self._subscription = None
        #: Connections the registry has handed this room and not yet seen
        #: close. Counted by the registry under its lock, from before the
        #: connection reaches `YRoom.clients`: a room closing on an empty
        #: `clients` could close on an editor still joining, whose edits would
        #: then never be saved.
        self.connections = 0

    # ---- lifecycle ----

    async def start(self) -> None:
        self.room.on_message = self._speaks_for_server
        self._tasks.append(asyncio.create_task(self.room.start()))
        await self.room.started.wait()
        self._subscription = self.doc.observe(self._on_change)
        self._tasks.append(asyncio.create_task(self._saver()))
        self._tasks.append(asyncio.create_task(self._snapshotter()))
        self._announce()

    async def stop(self) -> None:
        if self._subscription is not None:
            self.doc.unobserve(self._subscription)
        for task in self._tasks[1:]:
            task.cancel()
        try:
            await self.save()
            if self._unsnapshotted:
                await self._snapshot()
        finally:
            # Stopped even when the last save fails: the doc state stored
            # before it is what the next room opens from.
            await self.room.stop()
            self._tasks[0].cancel()

    async def serve(self, channel: Channel) -> None:
        # Everyone already here, and the server's own state: y-websocket
        # clients never ask, and would otherwise see the others only when
        # they next renew their presence (every 15 s).
        states = list(self.room.awareness.states)
        if states:
            await channel.send(
                create_awareness_message(
                    self.room.awareness.encode_awareness_update(states)
                )
            )
        await self.room.serve(channel)

    def _speaks_for_server(self, message: bytes) -> bool:
        """Whether `message` is an awareness update a client sent in the
        server's name -- its client id, or an entry flagged `server` -- which
        the room drops: editors trust that entry for the doc's lineage and
        its errors, and anyone connected, a viewer included, could otherwise
        tell them the doc was reset. A message that does not decode is
        dropped too."""
        if not message or message[0] != YMessageType.AWARENESS:
            return False
        try:
            payload = Decoder(message[1:]).read_message()
            if payload is None:
                return True
            update = Decoder(payload)
            for _ in range(update.read_var_uint()):
                client_id = update.read_var_uint()
                update.read_var_uint()  # clock
                state = json.loads(update.read_var_string())
                if client_id == self.room.awareness.client_id or (
                    isinstance(state, dict) and "server" in state
                ):
                    return True
        except Exception:
            return True
        return False

    # ---- saving ----

    def _on_change(self, _event) -> None:
        self._last_change = time.monotonic()
        self._changed.set()

    async def _saver(self) -> None:
        while True:
            await self._changed.wait()
            await asyncio.sleep(SAVE_DELAY)
            self._changed.clear()
            try:
                await self.save()
            except Exception:
                logger.exception(
                    "Saving the %s doc of %s failed", self.part.part, self.project_id
                )

    async def _snapshotter(self) -> None:
        while True:
            await asyncio.sleep(SNAPSHOT_IDLE / 5)
            idle = time.monotonic() - self._last_change
            if self._unsnapshotted and idle >= SNAPSHOT_IDLE:
                try:
                    await self._snapshot()
                except Exception:
                    logger.exception(
                        "Snapshotting the content of %s failed", self.project_id
                    )

    async def _snapshot(self) -> None:
        def write():
            with self._db() as db:
                db.versions.snapshot(self.project_id, ContentVersionKind.AUTO)
                db.session.commit()

        await asyncio.to_thread(write)
        self._unsnapshotted = False

    async def save(self) -> list[ContentError] | None:
        """Save the doc now, merging in whatever wrote the column since. The
        errors that keep it from being valid, if any."""
        part = self.part
        async with self._lock:
            for _ in range(5):
                data = part.read(self.doc)
                value, errors = part.validate(data, self.default_language)
                if self.languages and _foreign_languages(value, self.languages):
                    # Typed into a language the project does not offer (an
                    # editor opened on one by hand): dropped from the doc,
                    # which tells every editor, before anything is saved.
                    part.apply(self.doc, data, self.languages, SERVER_ORIGIN)
                    continue
                state = self.doc.get_update()

                def write(value=value, errors=errors, state=state):
                    with self._db() as db:
                        column = db.content_docs.column(self.project_id, part.part)
                        if column.languages != self.languages:
                            # Not saved: what the doc holds may be in a
                            # language just removed. Brought in line first.
                            return _LANGUAGES_MOVED, column
                        revision = db.content_docs.save(
                            self.project_id,
                            part.part,
                            state,
                            self.synced_revision,
                            value,
                            errors or None,
                        )
                        # This write is the doc's own: no need to merge it
                        # back in.
                        db.session.info.get(_CHANGED, set()).discard(
                            (self.project_id, part.part)
                        )
                        db.session.commit()
                        return revision, column

                revision, column = await asyncio.to_thread(write)
                self.default_language = column.default_language
                if revision is _LANGUAGES_MOVED:
                    # A language added or removed: every text gets one in it,
                    # or loses it, with whatever was typed into it.
                    self.languages = column.languages
                    part.apply(
                        self.doc, part.read(self.doc), column.languages, SERVER_ORIGIN
                    )
                    continue
                if revision is not None:
                    if revision != self.synced_revision:
                        self._unsnapshotted = True
                    self.synced_revision = revision
                    if not blocking(errors):
                        self.base = part.dump(value)
                    self.errors = errors or None
                    self._announce()
                    return self.errors
                await self._merge_column()
            raise RuntimeError(f"The {part.part} kept changing under the doc")

    async def _merge_column(self) -> None:
        """Merge a write to the column the doc did not make into the doc."""

        part = self.part

        def read():
            with self._db() as db:
                return db.content_docs.column(self.project_id, part.part)

        column = await asyncio.to_thread(read)
        theirs = part.dump(column.value)
        merged = merge_guide_data(self.base, theirs, part.read(self.doc))
        self.languages = column.languages
        part.apply(self.doc, merged, column.languages, SERVER_ORIGIN)
        self.synced_revision = column.revision
        self.base = theirs

    def _announce(self) -> None:
        self.room.awareness.set_local_state(
            {
                "server": True,
                "doc_id": self.doc_id,
                "revision": self.synced_revision,
                "errors": [
                    error.model_dump(mode="json", exclude_none=True)
                    for error in self.errors or []
                ],
                # Moves on every save, so editors can tell their changes have
                # been saved even when the part's revision did not move.
                "saved_at": time.time(),
            }
        )


type RoomKey = tuple[UUID, ContentPart]


class ContentRooms:
    """The registry. See the module docstring."""

    def __init__(self, db: DBFactory):
        self._db = db
        self._rooms: dict[RoomKey, ContentRoom] = {}
        #: Kept once made: a lock dropped while a connection waits on it
        #: would let a second one in. Three per project at most.
        self._locks: dict[RoomKey, asyncio.Lock] = {}
        self._loop: asyncio.AbstractEventLoop | None = None

    def get(self, project_id: UUID, part: ContentPart) -> ContentRoom | None:
        return self._rooms.get((project_id, part))

    async def editing(
        self, project_id: UUID, part: ContentPart
    ) -> tuple[dict[str, Any], list[ContentError] | None]:
        """What editors see of a live part, as data, and why it is not valid,
        if it is not -- for a page to open on, so it shows what the doc will
        sync to rather than the column, which holds the last *valid* doc.

        An open room's doc, checked as it is now rather than as it was last
        saved; else the stored doc, if still in step with the column; else
        the column, which a doc it has moved past becomes when its room next
        opens (the column wins that merge). Read without opening a room.
        """
        doc_part = LIVE_PARTS[part]
        if (room := self.get(project_id, part)) is not None:
            data = doc_part.read(room.doc)
            _value, errors = doc_part.validate(data, room.default_language)
            return data, errors or None

        def load():
            with self._db() as db:
                column = db.content_docs.column(project_id, part)
                row = db.content_docs.get(project_id, part)
                if row is None or row.revision != column.revision:
                    return column, None, None
                return column, row.state, row.errors

        column, state, errors = await asyncio.to_thread(load)
        if state is None:
            return doc_part.dump(column.value), None
        doc = Doc()
        doc.apply_update(state)
        # Languages may have come or gone since it was stored, as on opening.
        doc_part.apply(doc, doc_part.read(doc), column.languages, SERVER_ORIGIN)
        return doc_part.read(doc), errors

    async def _open(self, project_id: UUID, part: DocPart) -> ContentRoom:
        def load():
            with self._db() as db:
                column = db.content_docs.column(project_id, part.part)
                row = db.content_docs.get(project_id, part.part)
                if row is None:
                    return column, None, None, None
                return column, row.state, row.revision, row.errors

        column, state, doc_revision, errors = await asyncio.to_thread(load)
        value, revision = part.dump(column.value), column.revision
        doc = Doc()
        if state is None:
            part.apply(doc, value, column.languages, SERVER_ORIGIN)
            base, synced = value, revision
        else:
            doc.apply_update(state)
            # Languages may have come or gone while it was closed.
            part.apply(doc, part.read(doc), column.languages, SERVER_ORIGIN)
            # When the doc last agreed with the column. If the column has
            # moved since, the first save merges that in, from here.
            base = value if doc_revision == revision else part.read(doc)
            synced = doc_revision
        room = ContentRoom(
            project_id,
            part,
            self._db,
            doc,
            synced,
            base,
            column.languages,
            column.default_language,
            errors,
        )
        await room.start()
        if state is None or synced != revision:
            await room.save()
        return room

    async def serve(
        self,
        project_id: UUID,
        part: ContentPart,
        channel: Channel,
        doc_id: str | None = None,
    ) -> None:
        """Serve one editor's connection until it closes; the room closes,
        saving, with its last editor. `doc_id` is the lineage of the copy
        the client already holds, if any; DocMismatchError if it is not the
        room's."""
        key = (project_id, part)
        self._loop = asyncio.get_running_loop()
        # One lock per room, so opening or closing one (database round trips)
        # holds up no other project's editors.
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            room = self._rooms.get(key)
            if room is None:
                room = self._rooms[key] = await self._open(project_id, LIVE_PARTS[part])
            room.connections += 1
        try:
            if doc_id is not None and doc_id != room.doc_id:
                raise DocMismatchError(doc_id)
            await room.serve(channel)
        finally:
            async with lock:
                room.connections -= 1
                if room.connections == 0 and self._rooms.get(key) is room:
                    del self._rooms[key]
                    try:
                        await room.stop()
                    except Exception:
                        logger.exception(
                            "Closing the %s room of %s failed", part, project_id
                        )
                    del room
                    # pycrdt's objects must be freed on the thread that made
                    # them, and a closed room leaves cycles (the YRoom and its
                    # awareness callbacks). Left to the collector, they can
                    # be freed on a worker thread, where pycrdt refuses and
                    # leaks them. Rooms close rarely; collect here. It walks
                    # only what was made since startup, which the lifespan
                    # freezes (`app/main.py`); otherwise ~0.5s on the loop.
                    gc.collect()

    async def flush(self, project_id: UUID) -> None:
        """Save a project's open rooms now: before publishing, so what is
        published is what editors see."""
        for key, room in list(self._rooms.items()):
            if key[0] == project_id:
                await room.save()

    def column_changed(self, keys: set[RoomKey]) -> None:
        """Something committed a change to these parts' columns. Thread-safe."""
        if self._loop is None or not keys & self._rooms.keys():
            return
        self._loop.call_soon_threadsafe(self._schedule_saves, keys)

    def _schedule_saves(self, keys: set[RoomKey]) -> None:
        for key in keys:
            if (room := self._rooms.get(key)) is not None:
                task = asyncio.create_task(room.save())
                task.add_done_callback(_log_failure)


def _log_failure(task: asyncio.Task) -> None:
    if not task.cancelled() and (error := task.exception()) is not None:
        logger.error("Merging a write into its doc failed", exc_info=error)


def _default_db() -> AbstractContextManager[InterviewDataBase]:
    from contextlib import contextmanager

    from ..dependencies import engine

    @contextmanager
    def session():
        with Session(engine) as s:
            yield InterviewDataBase(s)

    return session()


content_rooms = ContentRooms(_default_db)


# ---- noticing writes to the live parts' columns ----

#: `session.info` key: the (project, part) rooms a session's commit concerns.
_CHANGED = "content_doc_changed"
#: Fields that concern every live part: an open doc gives every text one per
#: language.
_LANGUAGE_FIELDS = ("languages", "default_language")


@event.listens_for(ProjectContentTable, "before_update")
def _note_change(_mapper, _connection, target: ProjectContentTable) -> None:
    attrs = inspect(target).attrs
    languages = any(attrs[f].history.has_changes() for f in _LANGUAGE_FIELDS)
    parts = {
        part
        for part in LIVE_PARTS
        if languages or attrs[part.value].history.has_changes()
    }
    if parts and (session := object_session(target)) is not None:
        changed = session.info.setdefault(_CHANGED, set())
        changed.update((target.project_id, part) for part in parts)


@event.listens_for(Session, "after_commit")
def _notify_rooms(session: Session) -> None:
    if keys := session.info.pop(_CHANGED, None):
        content_rooms.column_changed(keys)


@event.listens_for(Session, "after_rollback")
def _forget(session: Session) -> None:
    session.info.pop(_CHANGED, None)
