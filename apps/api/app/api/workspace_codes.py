import secrets
from datetime import timedelta
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator
from sqlalchemy import select, tuple_
from sqlalchemy.exc import SQLAlchemyError

from ..auth.origin import require_allowed_origin
from ..auth.service import add_audit_log, is_formal_user
from ..auth.session import cap_admin_expiry, current_authority, hash_session_token, normalized_utc, require_formal_account
from ..db import (
    TelegramUser,
    Workspace,
    WorkspaceCodeRedemption,
    WorkspaceCreationCode,
    WorkspaceMember,
    WorkspaceRole,
)
from ..db.models import utc_now
from ..privacy import DeletionError, lock_database
from .auth import auth_response
from .platform_access import require_owner

router = APIRouter(prefix='/api/v1', tags=['workspace creation codes'])


class CodeCreate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    label: str = Field(default='', max_length=80)
    max_uses: int = Field(ge=1, le=1000, strict=True)
    expires_in_days: int = Field(default=7, ge=1, le=30, strict=True)
    client_request_id: UUID

    @field_validator('label')
    @classmethod
    def trim_label(cls, value):
        return value.strip()


class CodeRevoke(BaseModel):
    model_config = ConfigDict(extra='forbid')
    confirmed: StrictBool


class CodeRedeem(BaseModel):
    model_config = ConfigDict(extra='forbid')
    code: str = Field(min_length=20, max_length=128)
    name: str = Field(min_length=1, max_length=120)

    @field_validator('name')
    @classmethod
    def valid_name(cls, value):
        value = value.strip()
        if not value:
            raise ValueError('工作空间名称不能为空')
        return value


def code_record(db, code):
    creator = db.get(TelegramUser, code.created_by_user_id) if code.created_by_user_id else None
    status = ('revoked' if code.revoked_at else 'expired' if normalized_utc(code.expires_at) <= utc_now() else
              'invalid' if not is_formal_user(db, creator) or not current_authority(db, creator, code.created_at) else
              'exhausted' if code.used_count >= code.max_uses else 'pending')
    return dict(id=code.id, label=code.label, max_uses=code.max_uses, used_count=code.used_count,
                remaining_uses=code.max_uses - code.used_count, status=status,
                expires_at=normalized_utc(code.expires_at),
                revoked_at=normalized_utc(code.revoked_at) if code.revoked_at else None,
                created_at=normalized_utc(code.created_at), client_request_id=code.client_request_id)


@router.get('/admin/workspace-codes')
def list_codes(request: Request, response: Response, client_request_id: UUID | None = None,
               limit: int = Query(100, ge=1, le=100),
               cursor: str | None = Query(None, min_length=1, max_length=36), newer: bool = False):
    response.headers['Cache-Control'] = 'no-store'
    with request.app.state.database.session_factory() as db:
        require_owner(request, db)
        model = WorkspaceCreationCode
        statement = select(model)
        if (client_request_id is not None and cursor) or (newer and not cursor):
            raise HTTPException(422, '开通码分页条件无效，请从首页重新查询')
        if client_request_id is not None:
            statement = statement.where(model.client_request_id == str(client_request_id))
        if cursor:
            anchor = db.get(model, cursor)
            if anchor is None:
                raise HTTPException(404, '分页位置已失效，请从首页重新查询')
            key = tuple_(model.created_at, model.id)
            boundary = (anchor.created_at, anchor.id)
            statement = statement.where(key > boundary if newer else key < boundary)
        order = (model.created_at, model.id) if newer else (model.created_at.desc(), model.id.desc())
        rows = list(db.scalars(statement.order_by(*order).limit(limit + 1)))
        more = len(rows) > limit
        page = rows[:limit]
        if newer:
            page.reverse()
        has_newer, has_older = (more, True) if newer else (bool(cursor), more)
        result = {'items': [code_record(db, row) for row in page]}
        if page and has_newer:
            result['previous_cursor'] = page[0].id
        if page and has_older:
            result['next_cursor'] = page[-1].id
        return result


@router.post('/admin/workspace-codes', status_code=201, dependencies=[Depends(require_allowed_origin)])
def create_code(payload: CodeCreate, request: Request, response: Response):
    response.headers['Cache-Control'] = 'no-store'
    with request.app.state.database.session_factory() as db:
        try:
            lock_database(db)
            actor = require_owner(request, db)
            previous = db.scalar(select(WorkspaceCreationCode).where(
                WorkspaceCreationCode.client_request_id == str(payload.client_request_id)))
            if previous is not None:
                if (previous.created_by_user_id != actor.id or previous.label != payload.label
                        or previous.max_uses != payload.max_uses or previous.expires_in_days != payload.expires_in_days):
                    raise HTTPException(409, '该请求编号已用于其他开通码，请刷新核对')
                response.status_code = 200
                return dict(code_record=code_record(db, previous), code=None)
            raw_code = 'rdw_' + secrets.token_urlsafe(32)
            code = WorkspaceCreationCode(label=payload.label, token_hash=hash_session_token(raw_code),
                client_request_id=str(payload.client_request_id), created_by_user_id=actor.id,
                max_uses=payload.max_uses, expires_in_days=payload.expires_in_days,
                expires_at=cap_admin_expiry(db, actor, utc_now() + timedelta(days=payload.expires_in_days)))
            db.add(code)
            db.flush()
            add_audit_log(db, action='workspace.code.created', actor_user_id=actor.id,
                          target_type='workspace_creation_code', target_id=code.id)
            result = dict(code_record=code_record(db, code), code=raw_code)
            db.commit()
            return result
        except DeletionError as exc:
            raise HTTPException(exc.status_code, str(exc)) from exc
        except SQLAlchemyError as exc:
            raise HTTPException(409, '开通码状态正在变化，请稍后重试') from exc


@router.post('/admin/workspace-codes/{code_id}/revoke', dependencies=[Depends(require_allowed_origin)])
def revoke_code(code_id: str, payload: CodeRevoke, request: Request, response: Response):
    response.headers['Cache-Control'] = 'no-store'
    if not payload.confirmed:
        raise HTTPException(400, '请确认停用开通码')
    with request.app.state.database.session_factory() as db:
        try:
            lock_database(db)
            actor = require_owner(request, db)
            code = db.get(WorkspaceCreationCode, code_id)
            if code is None:
                raise HTTPException(404, '开通码不存在')
            if code.revoked_at is None:
                code.revoked_at = utc_now()
                add_audit_log(db, action='workspace.code.revoked', actor_user_id=actor.id,
                              target_type='workspace_creation_code', target_id=code.id)
            result = dict(code_record=code_record(db, code))
            db.commit()
            return result
        except DeletionError as exc:
            raise HTTPException(exc.status_code, str(exc)) from exc
        except SQLAlchemyError as exc:
            raise HTTPException(409, '开通码状态正在变化，请稍后重试') from exc


@router.post('/workspace-codes/redeem', dependencies=[Depends(require_allowed_origin)])
def redeem_code(payload: CodeRedeem, request: Request, response: Response):
    response.headers['Cache-Control'] = 'no-store'
    with request.app.state.database.session_factory() as db:
        try:
            lock_database(db)
            actor = require_formal_account(request, db)
            code = db.scalar(select(WorkspaceCreationCode).where(
                WorkspaceCreationCode.token_hash == hash_session_token(payload.code.strip())))
            if code is None:
                raise HTTPException(404, '开通码无效，请检查后重试')
            previous = db.scalar(select(WorkspaceCodeRedemption).where(
                WorkspaceCodeRedemption.code_id == code.id, WorkspaceCodeRedemption.user_id == actor.id))
            if previous is not None:
                membership = db.scalar(select(WorkspaceMember).where(
                    WorkspaceMember.workspace_id == previous.workspace_id, WorkspaceMember.user_id == actor.id))
                if previous.workspace_id is None or membership is None:
                    raise HTTPException(409, '原工作空间访问权限已变化，请联系平台所有者')
                return auth_response(db, actor, workspace_id=previous.workspace_id)
            status = code_record(db, code)['status']
            if status != 'pending':
                raise HTTPException(409, '开通码名额已用完' if status == 'exhausted' else '开通码已失效，请联系平台所有者')
            if (db.scalar(select(WorkspaceMember.id).where(WorkspaceMember.user_id == actor.id,
                    WorkspaceMember.role == WorkspaceRole.owner)) or
                    db.scalar(select(Workspace.id).where(Workspace.personal_owner_user_id == actor.id))):
                raise HTTPException(409, '你已经有自己的工作空间，无需重复开通')
            workspace = Workspace(name=payload.name, personal_owner_user_id=actor.id)
            db.add(workspace)
            db.flush()
            db.add(WorkspaceMember(workspace_id=workspace.id, user_id=actor.id, role=WorkspaceRole.owner))
            redemption = WorkspaceCodeRedemption(code_id=code.id, user_id=actor.id, workspace_id=workspace.id)
            db.add(redemption)
            code.used_count += 1
            db.flush()
            add_audit_log(db, action='workspace.code.redeemed', actor_user_id=actor.id, workspace_id=workspace.id,
                          target_type='workspace_code_redemption', target_id=redemption.id)
            result = auth_response(db, actor, workspace_id=workspace.id)
            db.commit()
            return result
        except DeletionError as exc:
            raise HTTPException(exc.status_code, str(exc)) from exc
        except SQLAlchemyError as exc:
            raise HTTPException(409, '开通码状态正在变化，请稍后重试') from exc
