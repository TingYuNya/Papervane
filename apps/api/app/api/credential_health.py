from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.orm import Session
from apps.credential_health import credential_snapshot
from ..auth.session import get_current_user
from ..db import TelegramUser, get_db
from ..credentials import workspace_x_credentials_configured

router = APIRouter(prefix='/api/v1/admin/credential-health', tags=['platform administration'])


@router.get('')
def get_health(request: Request, response: Response, user: TelegramUser = Depends(get_current_user), db: Session = Depends(get_db)):
    if not user.is_platform_admin:
        raise HTTPException(403, '当前账号没有平台运营权限', headers={'Cache-Control': 'no-store'})
    response.headers['Cache-Control'] = 'no-store'
    settings = request.app.state.settings
    snapshot = credential_snapshot(db, settings)
    if not settings.x_api_bearer_token and workspace_x_credentials_configured(db, settings.credential_encryption_key):
        item = next(item for item in snapshot['items'] if item['provider'] == 'x')
        item.update(status='unknown', scope='workspace_credentials')
    return snapshot
