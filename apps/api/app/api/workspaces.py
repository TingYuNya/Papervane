from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from ..auth.session import WorkspaceAccess, get_current_user, require_workspace_member
from ..db import TelegramUser, Workspace, get_db
from .schemas import WorkspaceResponse
from .auth import workspace_responses

router = APIRouter(prefix="/api/v1/workspaces", tags=["workspaces"])


@router.get("", response_model=list[WorkspaceResponse])
def list_workspaces(
    user: TelegramUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[WorkspaceResponse]:
    return workspace_responses(db, user.id)


@router.get("/{workspace_id}", response_model=WorkspaceResponse)
def get_workspace(
    workspace_id: str,
    access: WorkspaceAccess = Depends(require_workspace_member),
    db: Session = Depends(get_db),
) -> WorkspaceResponse:
    workspace = db.get(Workspace, workspace_id)
    if workspace is None:
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail="工作空间不存在")
    return WorkspaceResponse(id=workspace.id, name=workspace.name, timezone=workspace.timezone, role=access.membership.role)
