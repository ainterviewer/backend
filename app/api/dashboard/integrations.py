"""A folder's partner integrations: API keys to the partner API and
webhook endpoints. Folder admins only, as a key or an endpoint hands
interview data to someone outside, and behind the `partner_api` preview
feature. `UserToken` refuses demo accounts, which may not distribute.

Every route is under its folder, so `FolderAdmin` checks the folder in the
path and the repository checks the key, endpoint or delivery belongs to it;
one of another folder answers 404 like one that does not exist.
"""

import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import UUID4

from ainterviewer.utils import now

from ...db.tables import WebhookDeliveryTable, WebhookEndpointTable
from ...dependencies import DBSession, FolderAdmin, UserToken, require_preview
from ...errors import AppError
from ...schemas.common import OffsetParams, PaginatedResponse
from ...schemas.integrations import (
    ApiKeyCreate,
    ApiKeyCreateResponse,
    ApiKeyPublic,
    ApiKeyRevokeRequest,
    WebhookDeliveryPublic,
    WebhookEndpointCreate,
    WebhookEndpointCreateResponse,
    WebhookEndpointPublic,
    WebhookEndpointUpdate,
)
from ...services.webhooks.urls import UnsafeWebhookUrl, validate_webhook_url
from ...types import DeliveryStatus, ErrorCode, PreviewFeature

router = APIRouter(
    tags=["integrations"],
    dependencies=[Depends(require_preview(PreviewFeature.PARTNER_API))],
)


# ── API keys ───────────────────────────────────────────────────────────────


@router.get("/folders/{folder_id}/api-keys")
def get_api_keys(
    folder_id: UUID4, db: DBSession, jwt: UserToken, _: FolderAdmin
) -> list[ApiKeyPublic]:
    """The folder's keys, revoked ones included."""
    return [
        ApiKeyPublic.model_validate(key) for key in db.api_keys.list_keys(folder_id)
    ]


@router.post("/folders/{folder_id}/api-keys", status_code=201)
def create_api_key(
    folder_id: UUID4,
    body: ApiKeyCreate,
    db: DBSession,
    jwt: UserToken,
    _: FolderAdmin,
) -> ApiKeyCreateResponse:
    """Issue a key. The response holds the key, which is not shown again."""
    key, raw = db.api_keys.create_key(
        folder_id,
        body.name,
        body.scopes,
        expires_at=(
            None
            if body.expires_in_days is None
            else now() + datetime.timedelta(days=body.expires_in_days)
        ),
        created_by_id=jwt.user_id,
    )
    return ApiKeyCreateResponse(
        **ApiKeyPublic.model_validate(key).model_dump(), key=raw
    )


@router.post("/folders/{folder_id}/api-keys/{key_id}/revoke")
def revoke_api_key(
    folder_id: UUID4,
    key_id: UUID4,
    body: ApiKeyRevokeRequest,
    db: DBSession,
    jwt: UserToken,
    _: FolderAdmin,
) -> ApiKeyPublic:
    """Stop a key working, at once and for good. To rotate a key, create the
    new one first, so the partner can switch before this one stops."""
    if db.api_keys.get_key(folder_id, key_id) is None:
        raise HTTPException(404, "API key not found")
    return ApiKeyPublic.model_validate(db.api_keys.revoke(key_id, body.reason))


# ── Webhooks ───────────────────────────────────────────────────────────────


def _endpoint(
    db: DBSession, folder_id: UUID4, webhook_id: UUID4
) -> WebhookEndpointTable:
    endpoint = db.webhooks.get_endpoint(folder_id, webhook_id)
    if endpoint is None:
        raise HTTPException(404, "Webhook not found")
    return endpoint


def _checked_url(url: str) -> str:
    try:
        # Resolves the host, which is why these routes are plain `def`s.
        return validate_webhook_url(url)
    except UnsafeWebhookUrl as error:
        raise AppError(str(error), code=ErrorCode.WEBHOOK_URL_INVALID) from error


def _check_projects(db: DBSession, folder_id: UUID4, project_ids: list | None) -> None:
    if project_ids and db.webhooks.projects_outside(folder_id, project_ids):
        raise HTTPException(404, "Project not found in this folder")


@router.get("/folders/{folder_id}/webhooks")
def get_webhooks(
    folder_id: UUID4, db: DBSession, jwt: UserToken, _: FolderAdmin
) -> list[WebhookEndpointPublic]:
    return [
        WebhookEndpointPublic.model_validate(endpoint)
        for endpoint in db.webhooks.list_endpoints(folder_id)
    ]


@router.post("/folders/{folder_id}/webhooks", status_code=201)
def create_webhook(
    folder_id: UUID4,
    body: WebhookEndpointCreate,
    db: DBSession,
    jwt: UserToken,
    _: FolderAdmin,
) -> WebhookEndpointCreateResponse:
    """Start sending the folder's interview events to a URL. The response
    holds the signing secret, which is not shown again."""
    url = _checked_url(body.url)
    _check_projects(db, folder_id, body.project_ids)
    endpoint = db.webhooks.create_endpoint(
        folder_id,
        url,
        body.events,
        project_ids=body.project_ids,
        description=body.description,
        include_tests=body.include_tests,
        created_by_id=jwt.user_id,
    )
    return WebhookEndpointCreateResponse.model_validate(endpoint)


@router.patch("/folders/{folder_id}/webhooks/{webhook_id}")
def update_webhook(
    folder_id: UUID4,
    webhook_id: UUID4,
    body: WebhookEndpointUpdate,
    db: DBSession,
    jwt: UserToken,
    _: FolderAdmin,
) -> WebhookEndpointPublic:
    endpoint = _endpoint(db, folder_id, webhook_id)
    values = body.model_dump()
    if "url" in values:
        values["url"] = _checked_url(values["url"])
    _check_projects(db, folder_id, values.get("project_ids"))
    return WebhookEndpointPublic.model_validate(
        db.webhooks.update_endpoint(endpoint, values)
    )


@router.delete("/folders/{folder_id}/webhooks/{webhook_id}", status_code=204)
def delete_webhook(
    folder_id: UUID4,
    webhook_id: UUID4,
    db: DBSession,
    jwt: UserToken,
    _: FolderAdmin,
) -> Response:
    """Stop sending to an endpoint and delete it with its deliveries."""
    db.webhooks.delete_endpoint(_endpoint(db, folder_id, webhook_id))
    return Response(status_code=204)


@router.post("/folders/{folder_id}/webhooks/{webhook_id}/test", status_code=201)
def test_webhook(
    folder_id: UUID4,
    webhook_id: UUID4,
    db: DBSession,
    jwt: UserToken,
    _: FolderAdmin,
) -> WebhookDeliveryPublic:
    """Send a made-up `interview.completed`, for the partner to check their
    signature verification against. It goes out only while the endpoint is
    enabled."""
    endpoint = _endpoint(db, folder_id, webhook_id)
    delivery_id = db.webhooks.enqueue_test(endpoint.id)
    return WebhookDeliveryPublic.model_validate(
        db.session.get_one(WebhookDeliveryTable, delivery_id)
    )


@router.get("/folders/{folder_id}/webhooks/{webhook_id}/deliveries")
def get_webhook_deliveries(
    folder_id: UUID4,
    webhook_id: UUID4,
    db: DBSession,
    jwt: UserToken,
    _: FolderAdmin,
    page: Annotated[OffsetParams, Query()],
) -> PaginatedResponse[WebhookDeliveryPublic]:
    """The endpoint's deliveries, newest first. Sent and failed ones are
    kept for `retention_days`."""
    endpoint = _endpoint(db, folder_id, webhook_id)
    deliveries = db.webhooks.list_deliveries(
        endpoint.id, limit=page.limit, offset=page.offset
    )
    return PaginatedResponse(
        items=[WebhookDeliveryPublic.model_validate(d) for d in deliveries],
        total=db.webhooks.count_deliveries(endpoint.id),
    )


@router.post(
    "/folders/{folder_id}/webhooks/{webhook_id}/deliveries/{delivery_id}/retry"
)
def retry_webhook_delivery(
    folder_id: UUID4,
    webhook_id: UUID4,
    delivery_id: UUID4,
    db: DBSession,
    jwt: UserToken,
    _: FolderAdmin,
) -> WebhookDeliveryPublic:
    """Send a failed delivery again, with all its retries, and the payload
    it was queued with."""
    endpoint = _endpoint(db, folder_id, webhook_id)
    delivery = db.webhooks.get_delivery(endpoint.id, delivery_id)
    if delivery is None:
        raise HTTPException(404, "Delivery not found")
    if delivery.status != DeliveryStatus.FAILED:
        raise HTTPException(409, "Only a failed delivery can be retried")
    return WebhookDeliveryPublic.model_validate(db.webhooks.retry_delivery(delivery))
