from typing import Literal
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session
from apps.metrics import metrics_snapshot
from ..auth.origin import require_allowed_origin
from ..auth.session import get_current_user, get_current_session, require_workspace_member, WorkspaceAccess
from ..db import TelegramUser, get_db

router = APIRouter(tags=['operational metrics'])


@router.get('/api/v1/admin/metrics')
def platform_metrics(response: Response, days: Literal['7','30'] = '7',
                     user: TelegramUser = Depends(get_current_user), db: Session = Depends(get_db)):
    if not user.is_platform_admin:
        raise HTTPException(403,'当前账号没有平台运营权限')
    response.headers['Cache-Control']='no-store'
    return metrics_snapshot(db,days=int(days))


@router.get('/api/v1/workspaces/{workspace_id}/metrics')
def workspace_metrics(response: Response, days: Literal['7','30'] = '7',
                      access: WorkspaceAccess = Depends(require_workspace_member), db: Session = Depends(get_db)):
    response.headers['Cache-Control']='no-store'
    return metrics_snapshot(db,days=int(days),workspace_id=access.membership.workspace_id)


class FrontendError(BaseModel):
    model_config = ConfigDict(extra='forbid')
    kind: Literal['runtime','unhandled_rejection']


@router.post('/api/v1/metrics/frontend-error',status_code=204,dependencies=[Depends(require_allowed_origin)])
def frontend_error(payload: FrontendError, request: Request, db: Session = Depends(get_db)):
    session = get_current_session(request,db)
    session_id = session.session.id
    db.rollback()
    if not request.app.state.frontend_report_limiter.allow(session_id):
        raise HTTPException(429,'错误报告过于频繁')
    request.app.state.metrics.record([('frontend_' + payload.kind,1)])
    return Response(status_code=204,headers={'Cache-Control':'no-store'})
