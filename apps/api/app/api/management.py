from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from ..auth.origin import require_allowed_origin
from ..auth.service import add_audit_log
from ..auth.session import WorkspaceAccess, get_current_session, require_workspace_member
from ..privacy import DeletionError, lock_database
from ..db import TelegramUser, Workspace, WorkspaceMember, WorkspaceRole, get_db

router = APIRouter(prefix="/api/v1/workspaces/{workspace_id}", tags=["workspace management"])


def locked_management_access(workspace_id: str, request: Request, db: Session = Depends(get_db)) -> WorkspaceAccess:
    try:
        lock_database(db)
    except DeletionError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(409, "工作空间正在变更，请稍后重试") from exc
    return require_workspace_member(workspace_id, get_current_session(request, db).user, db)


def require_management_role(access: WorkspaceAccess, *, templates: bool = False) -> None:
    allowed = {WorkspaceRole.owner, WorkspaceRole.admin} if templates else {WorkspaceRole.owner}
    if access.membership.role not in allowed:
        raise HTTPException(403, "当前角色没有执行此操作的权限")


class TemplateSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    layout: Literal["auto", "text_first"]


class WorkspaceSettings(BaseModel):
    name: str
    timezone: str


class SettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(default=None, min_length=1, max_length=120)
    timezone: str = Field(default=None, min_length=1, max_length=64)

    @field_validator("name")
    @classmethod
    def valid_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("工作空间名称不能为空")
        return value

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("时区无效") from exc
        return value

    @model_validator(mode="after")
    def nonempty(self):
        if not self.model_fields_set:
            raise ValueError("至少提供一个字段")
        return self


class MemberRoleUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["admin", "operator", "viewer"]
    expected_role: Literal["admin", "operator", "viewer"]


class MemberCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["admin", "operator", "viewer"]
    telegram_id: int = Field(gt=0, le=9007199254740991, strict=True)


class MemberResponse(BaseModel):
    id: str
    user_id: str
    telegram_id: int
    first_name: str
    last_name: str | None
    username: str | None
    role: WorkspaceRole
    created_at: datetime


def member_response(member: WorkspaceMember, user: TelegramUser) -> MemberResponse:
    return MemberResponse(id=member.id, user_id=user.id, telegram_id=user.telegram_id,
                          first_name=user.first_name, last_name=user.last_name, username=user.username,
                          role=member.role, created_at=member.created_at)


def audit(db: Session, access: WorkspaceAccess, action: str, target_type: str, target_id: str) -> None:
    add_audit_log(db, actor_user_id=access.user.id, workspace_id=access.membership.workspace_id,
                  action=action, target_type=target_type, target_id=target_id)


@router.get("/template", response_model=TemplateSettings)
def get_template(workspace_id: str, access: WorkspaceAccess = Depends(require_workspace_member), db: Session = Depends(get_db)):
    return TemplateSettings(layout=db.get(Workspace, workspace_id).template_layout)


@router.patch("/template", response_model=TemplateSettings, dependencies=[Depends(require_allowed_origin)])
def update_template(workspace_id: str, payload: TemplateSettings, access: WorkspaceAccess = Depends(require_workspace_member), db: Session = Depends(get_db)):
    require_management_role(access, templates=True)
    workspace = db.get(Workspace, workspace_id)
    workspace.template_layout = payload.layout
    audit(db, access, "workspace.template.updated", "workspace", workspace_id)
    db.commit()
    return payload


@router.get("/settings", response_model=WorkspaceSettings)
def get_settings(workspace_id: str, access: WorkspaceAccess = Depends(require_workspace_member), db: Session = Depends(get_db)):
    workspace = db.get(Workspace, workspace_id)
    return WorkspaceSettings(name=workspace.name, timezone=workspace.timezone)


@router.patch("/settings", response_model=WorkspaceSettings, dependencies=[Depends(require_allowed_origin)])
def update_settings(workspace_id: str, payload: SettingsUpdate, access: WorkspaceAccess = Depends(require_workspace_member), db: Session = Depends(get_db)):
    require_management_role(access)
    workspace = db.get(Workspace, workspace_id)
    for key, value in payload.model_dump(exclude_unset=True).items():
        setattr(workspace, key, value)
    audit(db, access, "workspace.settings.updated", "workspace", workspace_id)
    db.commit()
    return WorkspaceSettings(name=workspace.name, timezone=workspace.timezone)


@router.get("/members", response_model=list[MemberResponse])
def list_members(workspace_id: str, access: WorkspaceAccess = Depends(require_workspace_member), db: Session = Depends(get_db)):
    rows = db.execute(select(WorkspaceMember, TelegramUser).join(TelegramUser).where(
        WorkspaceMember.workspace_id == workspace_id).order_by(WorkspaceMember.created_at, WorkspaceMember.id)).all()
    return [member_response(member, user) for member, user in rows]


@router.post("/members", response_model=MemberResponse, status_code=201, dependencies=[Depends(require_allowed_origin)])
def create_member(workspace_id: str, payload: MemberCreate, access: WorkspaceAccess = Depends(locked_management_access), db: Session = Depends(get_db)):
    require_management_role(access)
    raise HTTPException(410, "请创建邀请，由用户确认加入工作空间")


def editable_member(db: Session, workspace_id: str, member_id: str) -> WorkspaceMember:
    member = db.scalar(select(WorkspaceMember).where(WorkspaceMember.id == member_id, WorkspaceMember.workspace_id == workspace_id))
    if member is None:
        raise HTTPException(404, "成员不存在")
    if member.role == WorkspaceRole.owner:
        raise HTTPException(409, "不能修改或移除工作空间所有者")
    return member


@router.patch("/members/{member_id}", response_model=MemberResponse, dependencies=[Depends(require_allowed_origin)])
def update_member(workspace_id: str, member_id: str, payload: MemberRoleUpdate, access: WorkspaceAccess = Depends(locked_management_access), db: Session = Depends(get_db)):
    require_management_role(access)
    member = editable_member(db, workspace_id, member_id)
    if member.role.value != payload.expected_role:
        raise HTTPException(409, "成员角色已变化，请刷新核对后重试")
    member.role = WorkspaceRole(payload.role)
    audit(db, access, "workspace.member.updated", "workspace_member", member.id)
    db.commit()
    return member_response(member, db.get(TelegramUser, member.user_id))


@router.delete("/members/{member_id}", status_code=204, dependencies=[Depends(require_allowed_origin)])
def delete_member(workspace_id: str, member_id: str, access: WorkspaceAccess = Depends(locked_management_access), db: Session = Depends(get_db)):
    require_management_role(access)
    member = editable_member(db, workspace_id, member_id)
    audit(db, access, "workspace.member.deleted", "workspace_member", member.id)
    db.delete(member)
    db.commit()
    return Response(status_code=204)


class OwnershipTransfer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    member_id: str = Field(min_length=1, max_length=36)
    confirmation: Literal["转移所有权"]


@router.post("/ownership", response_model=MemberResponse, dependencies=[Depends(require_allowed_origin)])
def transfer_ownership(workspace_id: str, payload: OwnershipTransfer,
                       access: WorkspaceAccess = Depends(locked_management_access), db: Session = Depends(get_db)):
    require_management_role(access)
    target = db.scalar(select(WorkspaceMember).where(WorkspaceMember.id == payload.member_id,
                                                    WorkspaceMember.workspace_id == workspace_id))
    if target is None:
        raise HTTPException(404, "成员不存在")
    if target.user_id == access.user.id or target.role == WorkspaceRole.owner:
        raise HTTPException(409, "请选择其他成员接任所有者")
    workspace = db.get(Workspace, workspace_id)
    target.role = WorkspaceRole.owner
    owners = list(db.scalars(select(WorkspaceMember).where(WorkspaceMember.workspace_id == workspace_id,
        WorkspaceMember.role == WorkspaceRole.owner, WorkspaceMember.id != target.id)))
    for owner in owners:
        owner.role = WorkspaceRole.admin
    workspace.personal_owner_user_id = None
    audit(db, access, "workspace.ownership.transferred", "workspace_member", target.id)
    db.commit()
    return member_response(target, db.get(TelegramUser, target.user_id))
