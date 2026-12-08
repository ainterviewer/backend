from fastapi import APIRouter

from ...dependencies import AnyApiKey
from ...schemas.partner import PartnerKeyPublic

router = APIRouter(tags=["keys"])


@router.get("/me")
def get_key(key: AnyApiKey) -> PartnerKeyPublic:
    """The key this request was made with: its folder, scopes and expiry.
    Needs no scope, so it is the call to check a key with."""
    return PartnerKeyPublic(
        id=key.key_id,
        name=key.name,
        prefix=key.prefix,
        folder_id=key.folder_id,
        scopes=sorted(key.scopes),
        created_at=key.created_at,
        expires_at=key.expires_at,
    )
