import secrets
from datetime import timedelta
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import and_, or_, select
from sqlalchemy.exc import SQLAlchemyError

from ..auth.origin import require_allowed_origin
from ..auth.service import add_audit_log, formal_workspace, is_formal_user
from ..auth.session import (
    cap_admin_expiry, current_authority, hash_session_token, normalized_utc, require_formal_account,
    require_workspace_member,
)
from ..db import TelegramUser, Workspace, WorkspaceInvitation, WorkspaceMember, WorkspaceRole
from ..db.models import utc_now
from ..privacy import DeletionError, lock_database
from .auth import auth_response

router = APIRouter(prefix='/api/v1', tags=['workspace invitations'])


class InvitationCreate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    role: Literal['operator', 'viewer']
    client_request_id: UUID = Field(default_factory=uuid4)
    expires_in_days: int = Field(default=7, ge=1, le=7, strict=True)


class InvitationRevoke(BaseModel):
    model_config = ConfigDict(extra='forbid')
    confirmed: StrictBool


class InvitationAccept(BaseModel):
    model_config = ConfigDict(extra='forbid')
    code: str = Field(min_length=20, max_length=128)


def _space_manager(db, uid, workspace_id):
    return db.scalar(select(WorkspaceMember.id).where(WorkspaceMember.workspace_id == workspace_id,
        WorkspaceMember.user_id == uid, WorkspaceMember.role.in_([WorkspaceRole.owner, WorkspaceRole.admin]))) is not None


def creator_valid(db, invitation):
    user = db.get(TelegramUser, invitation.created_by_user_id) if invitation.created_by_user_id else None
    if not is_formal_user(db, user):
        return False
    if db.scalar(select(Workspace.id).where(Workspace.id == invitation.workspace_id, formal_workspace())) is None:
        return False
    return (_space_manager(db, user.id, invitation.workspace_id)
            or current_authority(db, user, invitation.created_at) is not None)


def invitation_record(db, invitation):
    status = ('accepted' if invitation.accepted_at else 'revoked' if invitation.revoked_at else
              'expired' if normalized_utc(invitation.expires_at) <= utc_now() else
              'invalid' if not creator_valid(db, invitation) else 'pending')
    return dict(id=invitation.id, workspace_id=invitation.workspace_id, role=invitation.role,
        client_request_id=invitation.client_request_id,
        created_at=normalized_utc(invitation.created_at), expires_at=normalized_utc(invitation.expires_at),
        revoked_at=normalized_utc(invitation.revoked_at) if invitation.revoked_at else None,
        accepted_at=normalized_utc(invitation.accepted_at) if invitation.accepted_at else None, status=status)


def manager(request, db, workspace_id):
    user = require_formal_account(request, db)
    access = require_workspace_member(workspace_id, user, db)
    if access.membership.role not in {WorkspaceRole.owner, WorkspaceRole.admin}:
        raise HTTPException(403, '仅工作空间管理员可以管理邀请')
    return user


@router.get('/workspaces/{workspace_id}/invitations')
def list_invitations(workspace_id: str, request: Request, response: Response, client_request_id: UUID | None = None,
                     cursor: str | None = Query(None, min_length=1, max_length=36),
                     limit: int = Query(50, ge=1, le=50)):
    response.headers['Cache-Control'] = 'no-store'
    with request.app.state.database.session_factory() as db:
        manager(request, db, workspace_id)
        statement = select(WorkspaceInvitation).where(WorkspaceInvitation.workspace_id == workspace_id)
        if client_request_id is not None:
            statement = statement.where(WorkspaceInvitation.client_request_id == str(client_request_id))
        if cursor is not None:
            anchor = db.scalar(statement.where(WorkspaceInvitation.id == cursor))
            if anchor is None:
                raise HTTPException(404, '分页位置已失效，请重新打开邀请记录。')
            statement = statement.where(or_(
                WorkspaceInvitation.created_at < anchor.created_at,
                and_(WorkspaceInvitation.created_at == anchor.created_at, WorkspaceInvitation.id < anchor.id),
            ))
        invitations = db.scalars(statement.order_by(
            WorkspaceInvitation.created_at.desc(), WorkspaceInvitation.id.desc()).limit(limit + 1)).all()
        items = [invitation_record(db, invitation) for invitation in invitations[:limit]]
        if client_request_id is not None:
            return {'items': items}
        return {'items': items, 'next_cursor': invitations[limit - 1].id if len(invitations) > limit else None}


@router.post('/workspaces/{workspace_id}/invitations', status_code=201, dependencies=[Depends(require_allowed_origin)])
def create_invitation(workspace_id: str, payload: InvitationCreate, request: Request, response: Response):
    response.headers['Cache-Control'] = 'no-store'
    with request.app.state.database.session_factory() as db:
        try:
            lock_database(db)
            actor = manager(request, db, workspace_id)
            previous = db.scalar(select(WorkspaceInvitation).where(WorkspaceInvitation.workspace_id == workspace_id,
                WorkspaceInvitation.client_request_id == str(payload.client_request_id)))
            if previous is not None:
                if previous.created_by_user_id != actor.id or previous.role != payload.role:
                    raise HTTPException(409, "该请求编号已用于其他邀请，请刷新核对")
                response.status_code = 200
                return dict(invitation=invitation_record(db, previous), code=None)
            code = secrets.token_urlsafe(32)
            expiry = utc_now() + timedelta(days=payload.expires_in_days)
            if actor.is_platform_admin and not _space_manager(db, actor.id, workspace_id):
                expiry = cap_admin_expiry(db, actor, expiry)
            invitation = WorkspaceInvitation(workspace_id=workspace_id, role=payload.role,
                token_hash=hash_session_token(code), client_request_id=str(payload.client_request_id), created_by_user_id=actor.id,
                expires_at=expiry)
            db.add(invitation)
            db.flush()
            add_audit_log(db, action='workspace.invitation.created', actor_user_id=actor.id,
                workspace_id=workspace_id, target_type='workspace_invitation', target_id=invitation.id)
            result = dict(invitation=invitation_record(db, invitation), code=code)
            db.commit()
            return result
        except DeletionError as exc:
            raise HTTPException(exc.status_code, str(exc)) from exc
        except SQLAlchemyError as exc:
            raise HTTPException(409, '邀请状态正在变化，请稍后重试') from exc


@router.post('/workspaces/{workspace_id}/invitations/{invitation_id}/revoke', dependencies=[Depends(require_allowed_origin)])
def revoke_invitation(workspace_id: str, invitation_id: str, payload: InvitationRevoke, request: Request, response: Response):
    response.headers['Cache-Control'] = 'no-store'
    if not payload.confirmed:
        raise HTTPException(400, '请确认撤销邀请')
    with request.app.state.database.session_factory() as db:
        try:
            lock_database(db)
            actor = manager(request, db, workspace_id)
            invitation = db.get(WorkspaceInvitation, invitation_id)
            if invitation is None or invitation.workspace_id != workspace_id:
                raise HTTPException(404, '邀请不存在')
            if invitation.accepted_at:
                raise HTTPException(409, '邀请已使用，请在成员列表管理权限')
            if invitation.revoked_at is None:
                invitation.revoked_at = utc_now()
                add_audit_log(db, action='workspace.invitation.revoked', actor_user_id=actor.id,
                    workspace_id=workspace_id, target_type='workspace_invitation', target_id=invitation.id)
            result = dict(invitation=invitation_record(db, invitation))
            db.commit()
            return result
        except DeletionError as exc:
            raise HTTPException(exc.status_code, str(exc)) from exc
        except SQLAlchemyError as exc:
            raise HTTPException(409, '邀请状态正在变化，请稍后重试') from exc


@router.post('/invitations/accept', dependencies=[Depends(require_allowed_origin)])
def accept_invitation(payload: InvitationAccept, request: Request, response: Response):
    response.headers['Cache-Control'] = 'no-store'
    with request.app.state.database.session_factory() as db:
        try:
            lock_database(db)
            actor = require_formal_account(request, db)
            if actor.is_platform_admin:
                raise HTTPException(409, '平台所有者已可管理所有空间，请直接切换空间，无需使用邀请码。')
            invitation = db.scalar(select(WorkspaceInvitation).where(WorkspaceInvitation.token_hash == hash_session_token(payload.code.strip())))
            if invitation is None:
                raise HTTPException(404, '邀请码无效')
            if invitation.accepted_at:
                if invitation.accepted_by_user_id == actor.id:
                    authorized = db.scalar(select(WorkspaceMember.id).where(
                        WorkspaceMember.workspace_id == invitation.workspace_id,
                        WorkspaceMember.user_id == actor.id))
                    if authorized is None:
                        raise HTTPException(409, '成员权限已撤回，请联系管理员重新邀请')
                    return auth_response(db, actor, workspace_id=invitation.workspace_id)
                raise HTTPException(409, '邀请码已被使用')
            if invitation_record(db, invitation)['status'] != 'pending':
                raise HTTPException(409, '邀请已失效，请联系管理员重新邀请')
            member = db.scalar(select(WorkspaceMember).where(WorkspaceMember.workspace_id == invitation.workspace_id,
                WorkspaceMember.user_id == actor.id))
            if member is None:
                db.add(WorkspaceMember(workspace_id=invitation.workspace_id, user_id=actor.id, role=WorkspaceRole(invitation.role)))
            invitation.accepted_at = utc_now()
            invitation.accepted_by_user_id = actor.id
            add_audit_log(db, action='workspace.invitation.accepted', actor_user_id=actor.id,
                workspace_id=invitation.workspace_id, target_type='workspace_invitation', target_id=invitation.id)
            db.flush()
            result = auth_response(db, actor, workspace_id=invitation.workspace_id)
            db.commit()
            return result
        except DeletionError as exc:
            raise HTTPException(exc.status_code, str(exc)) from exc
        except SQLAlchemyError as exc:
            raise HTTPException(409, '邀请状态正在变化，请稍后重试') from exc
