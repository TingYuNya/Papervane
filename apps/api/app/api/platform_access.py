from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator
from sqlalchemy import String, cast, func, or_, select, update
from sqlalchemy.exc import SQLAlchemyError

from ..auth.origin import require_allowed_origin
from ..auth.service import demo_history, is_formal_user
from ..auth.session import get_current_session
from ..db import AuditLog, TelegramUser, Workspace, WorkspaceMember, WorkspaceRole, WorkspaceInvitation, ChannelBindingRequest
from ..db.models import utc_now
from ..privacy import DeletionError, lock_database

router = APIRouter(prefix='/api/v1/admin/access', tags=['platform access'])


class WorkspaceCreate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: str = Field(min_length=1, max_length=120)
    confirmed: StrictBool

    @field_validator('name')
    @classmethod
    def valid_name(cls, value):
        value = value.strip()
        if not value:
            raise ValueError('工作空间名称不能为空')
        return value


def user_item(db, user):
    rows = db.execute(select(Workspace, WorkspaceMember).join(WorkspaceMember,
        WorkspaceMember.workspace_id == Workspace.id).where(WorkspaceMember.user_id == user.id)
        .order_by(Workspace.created_at, Workspace.id)).all()
    role = ('owner' if user.is_platform_admin else 'admin' if any(member.role in {WorkspaceRole.owner, WorkspaceRole.admin}
            for _, member in rows) else 'member' if rows else 'pending')
    return dict(id=user.id, name=' '.join(part for part in (user.first_name, user.last_name) if part),
                username=user.username, telegram_id=str(user.telegram_id), account_role=role,
                workspaces=[dict(id=workspace.id, name=workspace.name, role=member.role.value, member_id=member.id)
                            for workspace, member in rows])


def require_owner(request, db):
    context = get_current_session(request, db)
    if not context.user.is_platform_admin:
        raise HTTPException(403, '仅平台所有者可以管理工作空间授权')
    return context.user


@router.get('')
def list_access(request: Request, response: Response, query: str = Query('', max_length=120),
                cursor: str | None = Query(None, min_length=1, max_length=36),
                limit: int = Query(25, ge=1, le=100)):
    response.headers['Cache-Control'] = 'no-store'
    with request.app.state.database.session_factory() as db:
        actor = require_owner(request, db)
        statement = select(TelegramUser).where(TelegramUser.telegram_id > 0, ~demo_history(TelegramUser.id))
        escaped = query.strip().removeprefix('@').replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
        if escaped:
            fields = [TelegramUser.id, TelegramUser.first_name, TelegramUser.last_name,
                      TelegramUser.username, cast(TelegramUser.telegram_id, String)]
            statement = statement.where(or_(*(field.ilike('%' + escaped + '%', escape='\\') for field in fields)))
        if cursor:
            if db.scalar(statement.where(TelegramUser.id == cursor)) is None:
                raise HTTPException(404, '分页位置已失效，请从首页重新查询')
            statement = statement.where(TelegramUser.id > cursor)
        rows = list(db.scalars(statement.order_by(TelegramUser.id).limit(limit + 1)))
        return dict(current_user_id=actor.id,
                    owner_count=db.scalar(select(func.count()).select_from(TelegramUser).where(TelegramUser.is_platform_admin.is_(True))),
                    items=[user_item(db, row) for row in rows[:limit]],
                    next_cursor=rows[limit - 1].id if len(rows) > limit else None)


@router.patch('/{user_id}', dependencies=[Depends(require_allowed_origin)])
def retired_platform_grant(user_id: str, request: Request):
    with request.app.state.database.session_factory() as db:
        require_owner(request, db)
    raise HTTPException(410, '平台管理员授权入口已停用，请为用户开通独立工作空间')


@router.post('/{user_id}/workspace', dependencies=[Depends(require_allowed_origin)], status_code=201)
def create_workspace(user_id: str, payload: WorkspaceCreate, request: Request, response: Response):
    response.headers['Cache-Control'] = 'no-store'
    if not payload.confirmed:
        raise HTTPException(400, '请确认开通独立工作空间')
    with request.app.state.database.session_factory() as db:
        try:
            lock_database(db)
            actor = require_owner(request, db)
            target = db.get(TelegramUser, user_id)
            if target is None:
                raise HTTPException(404, '用户不存在')
            if not is_formal_user(db, target):
                raise HTTPException(409, '演示账号不能开通正式工作空间')
            if db.scalar(select(WorkspaceMember.id).where(WorkspaceMember.user_id == target.id,
                    WorkspaceMember.role == WorkspaceRole.owner)) or db.scalar(select(Workspace.id).where(Workspace.personal_owner_user_id == target.id)):
                raise HTTPException(409, '该用户已有自己的工作空间')
            workspace = Workspace(name=payload.name, personal_owner_user_id=target.id)
            db.add(workspace)
            db.flush()
            db.add(WorkspaceMember(workspace_id=workspace.id, user_id=target.id, role=WorkspaceRole.owner))
            db.add(AuditLog(actor_user_id=actor.id, workspace_id=workspace.id,
                action='workspace.provisioned', target_type='telegram_user', target_id=target.id))
            db.flush()
            result = dict(workspace=dict(id=workspace.id, name=workspace.name, timezone=workspace.timezone, role='owner'), user=user_item(db, target))
            db.commit()
            return result
        except DeletionError as exc:
            raise HTTPException(exc.status_code, str(exc)) from exc
        except SQLAlchemyError as exc:
            raise HTTPException(409, '权限状态正在变化，请稍后重试') from exc


class WorkspaceAccessExpected(BaseModel):
    model_config = ConfigDict(extra='forbid')
    expected_role: Literal['owner', 'admin', 'operator', 'viewer']
    expected_member_id: str = Field(min_length=1, max_length=36, strict=True)


class WorkspaceAccessRoleUpdate(WorkspaceAccessExpected):
    role: Literal['owner', 'admin', 'operator', 'viewer']


class WorkspaceAccessRevoke(WorkspaceAccessExpected):
    confirmed: StrictBool


def mutate_workspace_access(user_id, workspace_id, payload, request, response, *, revoke):
    response.headers['Cache-Control'] = 'no-store'
    with request.app.state.database.session_factory() as db:
        try:
            lock_database(db)
            actor = require_owner(request, db)
            target = db.get(TelegramUser, user_id)
            if target is None:
                raise HTTPException(404, '用户不存在')
            if not revoke and not is_formal_user(db, target):
                raise HTTPException(409, '演示账号不能获得正式工作空间权限')
            if target.is_platform_admin:
                raise HTTPException(409, '平台所有者拥有所有工作空间权限，不能通过成员授权撤回')
            workspace = db.get(Workspace, workspace_id)
            if workspace is None:
                raise HTTPException(404, '工作空间不存在')
            member = db.scalar(select(WorkspaceMember).where(WorkspaceMember.workspace_id == workspace_id,
                                                             WorkspaceMember.user_id == user_id))
            if member is None or member.id != payload.expected_member_id or member.role.value != payload.expected_role:
                raise HTTPException(409, '成员授权已变化，请刷新后重试')
            if revoke and not payload.confirmed:
                raise HTTPException(400, '请确认撤回工作空间授权')
            if not revoke and payload.role == 'owner' and db.scalar(select(WorkspaceMember.id).where(
                    WorkspaceMember.workspace_id == workspace_id, WorkspaceMember.user_id != user_id,
                    WorkspaceMember.role == WorkspaceRole.owner)):
                raise HTTPException(409, '工作空间已有所有者，请先使用所有权交接')
            changed = revoke or member.role.value != payload.role
            if changed:
                if workspace.personal_owner_user_id == user_id and (revoke or payload.role != 'owner'):
                    workspace.personal_owner_user_id = None
                if revoke or (member.role in {WorkspaceRole.owner, WorkspaceRole.admin}
                              and payload.role not in {'owner', 'admin'}):
                    db.execute(update(WorkspaceInvitation).where(
                        WorkspaceInvitation.workspace_id == workspace_id,
                        WorkspaceInvitation.created_by_user_id == user_id,
                        WorkspaceInvitation.accepted_at.is_(None),
                        WorkspaceInvitation.revoked_at.is_(None)).values(revoked_at=utc_now()))
                    db.execute(update(ChannelBindingRequest).where(
                        ChannelBindingRequest.workspace_id == workspace_id,
                        ChannelBindingRequest.requested_by_user_id == user_id,
                        ChannelBindingRequest.completed_at.is_(None)).values(expires_at=utc_now()))
                member_id = member.id
                if revoke:
                    db.delete(member)
                else:
                    member.role = WorkspaceRole(payload.role)
                db.add(AuditLog(actor_user_id=actor.id, workspace_id=workspace_id,
                    action='workspace.access.revoked' if revoke else 'workspace.access.role_changed',
                    target_type='workspace_member', target_id=member_id))
                db.flush()
            result = dict(user=user_item(db, target))
            db.commit()
            return result
        except DeletionError as exc:
            raise HTTPException(exc.status_code, str(exc)) from exc
        except SQLAlchemyError as exc:
            raise HTTPException(409, '权限状态正在变化，请稍后重试') from exc


@router.patch('/{user_id}/workspaces/{workspace_id}', dependencies=[Depends(require_allowed_origin)])
def update_workspace_access(user_id: str, workspace_id: str, payload: WorkspaceAccessRoleUpdate,
                            request: Request, response: Response):
    return mutate_workspace_access(user_id, workspace_id, payload, request, response, revoke=False)


@router.post('/{user_id}/workspaces/{workspace_id}/revoke', dependencies=[Depends(require_allowed_origin)])
def revoke_workspace_access(user_id: str, workspace_id: str, payload: WorkspaceAccessRevoke,
                            request: Request, response: Response):
    return mutate_workspace_access(user_id, workspace_id, payload, request, response, revoke=True)
