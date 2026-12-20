from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from apps.content_privacy import revoke_credential_snapshots

from ..auth.origin import require_allowed_origin
from ..auth.service import add_audit_log
from ..auth.session import WorkspaceAccess, normalized_utc, require_workspace_member
from ..config import Settings
from ..credentials import CredentialUnavailable, encrypt_workspace_x_token
from ..db import WorkspaceRole, WorkspaceXCredential, get_db
from ..db.models import new_uuid, utc_now
from .management import locked_management_access

router = APIRouter(prefix="/api/v1/workspaces/{workspace_id}/x-credential", tags=["workspace credentials"])
PROVIDER_CREDENTIAL_MODES: dict[str, Literal["official_api", "no_api_public", "no_api_rss", "hybrid"]] = {
    "x_api": "official_api",
    "fxtwitter": "no_api_public",
    "rss": "no_api_rss",
    "auto": "hybrid",
}


class XCredentialWrite(BaseModel):
    bearer_token: str = Field(min_length=1, max_length=4096)

    @field_validator("bearer_token")
    @classmethod
    def valid_token(cls, value: str) -> str:
        token = value.strip()
        if not token or any(ord(character) < 33 or ord(character) > 126 for character in token):
            raise ValueError("X API Bearer Token 格式无效")
        return token


class XCredentialStatus(BaseModel):
    configured: bool
    updated_at: datetime | None
    provider: str
    required: bool
    mode: Literal["official_api", "no_api_public", "no_api_rss", "hybrid"]


def credential_status(credential: WorkspaceXCredential | None, settings: Settings) -> XCredentialStatus:
    provider = settings.x_collector_provider
    return XCredentialStatus(
        configured=credential is not None,
        updated_at=credential.updated_at if credential else None,
        provider=provider,
        required=provider == "x_api",
        mode=PROVIDER_CREDENTIAL_MODES.get(provider, "no_api_public"),
    )


def require_manager(access: WorkspaceAccess) -> None:
    if access.user.telegram_id <= 0:
        raise HTTPException(403, "演示账号不能设置或更改正式采集凭据")
    if access.membership.role not in {WorkspaceRole.owner, WorkspaceRole.admin}:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="只有工作空间管理员可以管理 X API 凭证")


@router.get("", response_model=XCredentialStatus)
def get_x_credential_status(
    request: Request,
    response: Response,
    access: WorkspaceAccess = Depends(require_workspace_member),
    db: Session = Depends(get_db),
) -> XCredentialStatus:
    response.headers["Cache-Control"] = "no-store"
    return credential_status(db.get(WorkspaceXCredential, access.membership.workspace_id), request.app.state.settings)


@router.put("", response_model=XCredentialStatus, dependencies=[Depends(require_allowed_origin)])
def put_x_credential(
    payload: XCredentialWrite,
    request: Request,
    response: Response,
    access: WorkspaceAccess = Depends(locked_management_access),
    db: Session = Depends(get_db),
    expected_updated_at: datetime | None = None,
    expect_empty: bool = False,
) -> XCredentialStatus:
    require_manager(access)
    response.headers["Cache-Control"] = "no-store"
    try:
        ciphertext, fingerprint = encrypt_workspace_x_token(
            payload.bearer_token, request.app.state.settings.credential_encryption_key
        )
    except CredentialUnavailable as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc

    duplicate = db.scalar(select(WorkspaceXCredential.workspace_id).where(WorkspaceXCredential.token_fingerprint == fingerprint))
    if duplicate is not None and duplicate != access.membership.workspace_id:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="此 X API 凭证已用于其他工作空间")

    credential = db.get(WorkspaceXCredential, access.membership.workspace_id)
    if (expect_empty and credential is not None) or (expected_updated_at is not None and (
        credential is None or normalized_utc(credential.updated_at) != normalized_utc(expected_updated_at)
    )):
        raise HTTPException(409, "凭据已变更，请重新核对后再决定是否载入")
    action = "workspace_x_credential.rotate" if credential else "workspace_x_credential.set"
    if credential is None:
        credential = WorkspaceXCredential(workspace_id=access.membership.workspace_id, encrypted_token=ciphertext, token_fingerprint=fingerprint)
        db.add(credential)
    else:
        revoke_credential_snapshots(db, credential.workspace_id, credential.epoch)
        credential.encrypted_token = ciphertext
        credential.token_fingerprint = fingerprint
        # Re-saving the same token also invalidates previously issued grants.
        credential.epoch = new_uuid()
        credential.updated_at = utc_now()
    add_audit_log(db, action=action, actor_user_id=access.user.id, workspace_id=access.membership.workspace_id, target_type="workspace_x_credential", target_id=access.membership.workspace_id)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="此 X API 凭证已用于其他工作空间") from exc
    return credential_status(credential, request.app.state.settings)


@router.delete("", response_model=XCredentialStatus, dependencies=[Depends(require_allowed_origin)])
def delete_x_credential(
    request: Request,
    response: Response,
    access: WorkspaceAccess = Depends(locked_management_access),
    db: Session = Depends(get_db),
    expected_updated_at: datetime | None = None,
) -> XCredentialStatus:
    require_manager(access)
    response.headers["Cache-Control"] = "no-store"
    credential = db.get(WorkspaceXCredential, access.membership.workspace_id)
    if expected_updated_at is not None and (
        credential is None or normalized_utc(credential.updated_at) != normalized_utc(expected_updated_at)
    ):
        raise HTTPException(409, "凭据已变更，请重新查看后再决定是否移除")
    if credential is not None:
        revoke_credential_snapshots(db, credential.workspace_id, credential.epoch)
        db.delete(credential)
        add_audit_log(db, action="workspace_x_credential.delete", actor_user_id=access.user.id, workspace_id=access.membership.workspace_id, target_type="workspace_x_credential", target_id=access.membership.workspace_id)
        db.commit()
    return credential_status(None, request.app.state.settings)
