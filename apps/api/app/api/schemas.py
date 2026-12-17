from pydantic import BaseModel
from typing import Literal

from ..db import WorkspaceRole


class MiniAppLoginRequest(BaseModel):
    init_data: str


class UserResponse(BaseModel):
    id: str
    telegram_id: int
    first_name: str
    last_name: str | None
    username: str | None
    photo_url: str | None
    is_platform_admin: bool
    is_platform_owner: bool
    account_role: Literal["owner", "admin", "member", "pending"]


class WorkspaceResponse(BaseModel):
    timezone: str = "Asia/Shanghai"
    id: str
    name: str
    role: WorkspaceRole


class AuthMeResponse(BaseModel):
    user: UserResponse
    workspaces: list[WorkspaceResponse]
    current_workspace: WorkspaceResponse | None


class LoginResponse(AuthMeResponse):
    authenticated: bool = True
