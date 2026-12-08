"""Partner API keys (`ApiKeyTable`): issuing, checking and revoking them.

Which interviews a key may read is the partner repository's business
(`PartnerRepository`); this module only says whether a key is good.
"""

import datetime
from uuid import UUID

from sqlalchemy import select, update

from ainterviewer.utils import now

from ...auth import generate_api_key, hash_token
from ...types import ApiScope
from ..tables import ApiKeyTable
from .base import BaseRepository

#: How much of a key is kept in the clear to tell keys apart: the
#: `aik_live_` tag and four characters of the secret.
PREFIX_LENGTH = len("aik_live_") + 4


class ApiKeyRepository(BaseRepository):
    def create_key(
        self,
        folder_id: UUID,
        name: str,
        scopes: list[ApiScope],
        *,
        expires_at: datetime.datetime | None,
        created_by_id: UUID | None = None,
    ) -> tuple[ApiKeyTable, str]:
        """Issue a key; returns the row and the raw key, which is not stored
        and cannot be shown again."""
        if not scopes:
            raise ValueError("An API key needs at least one scope")
        raw = generate_api_key()
        key = ApiKeyTable(
            folder_id=folder_id,
            token_hash=hash_token(raw),
            prefix=raw[:PREFIX_LENGTH],
            name=name,
            scopes=sorted(set(scopes)),
            expires_at=expires_at,
            created_by_id=created_by_id,
        )
        self.session.add(key)
        self.session.commit()
        return key, raw

    def authenticate(self, raw: str) -> ApiKeyTable | None:
        """The key `raw` is, if it is one and neither revoked nor expired."""
        key = self.session.scalar(
            select(ApiKeyTable).where(ApiKeyTable.token_hash == hash_token(raw))
        )
        if key is None or key.revoked_at is not None:
            return None
        if key.expires_at is not None and key.expires_at <= now():
            return None
        return key

    def get_key(self, folder_id: UUID, key_id: UUID) -> ApiKeyTable | None:
        """The key, if it is one of the folder's."""
        return self.session.scalar(
            select(ApiKeyTable).where(
                ApiKeyTable.id == key_id, ApiKeyTable.folder_id == folder_id
            )
        )

    def touch(self, key_id: UUID, at: datetime.datetime) -> None:
        self.session.execute(
            update(ApiKeyTable).where(ApiKeyTable.id == key_id).values(last_used_at=at)
        )
        self.session.commit()

    def revoke(self, key_id: UUID, reason: str | None = None) -> ApiKeyTable:
        """Stop a key working. The row stays, for the record; revoking a
        revoked key keeps the first revocation."""
        key = self.session.get_one(ApiKeyTable, key_id)
        if key.revoked_at is None:
            key.revoked_at = now()
            key.revoked_reason = reason
            self.session.commit()
        return key

    def list_keys(self, folder_id: UUID) -> list[ApiKeyTable]:
        return list(
            self.session.scalars(
                select(ApiKeyTable)
                .where(ApiKeyTable.folder_id == folder_id)
                .order_by(ApiKeyTable.created_at)
            )
        )
