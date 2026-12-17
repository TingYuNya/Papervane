from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.orm import Session
from apps.channel_alerts import alert_channel_id, channel_recipients
from ..auth.session import get_current_user, normalized_utc
from ..db import OperationalAlert, TelegramChannel, TelegramUser, get_db

router = APIRouter(prefix='/api/v1/workspaces/{workspace_id}/channels/{channel_id}/alerts', tags=['channel-alerts'])


@router.get('/{event_id}')
def channel_alert(workspace_id: str, channel_id: str, event_id: str, response: Response,
                  user: TelegramUser = Depends(get_current_user), db: Session = Depends(get_db)):
    response.headers['Cache-Control'] = 'no-store'
    channel = db.get(TelegramChannel, channel_id)
    alert = db.get(OperationalAlert, event_id)
    if (channel is None or channel.workspace_id != workspace_id or alert is None
            or alert_channel_id(alert) != channel_id
            or user.id not in {item.id for item in channel_recipients(db, channel_id)}):
        raise HTTPException(status_code=404, detail='告警不存在或无权查看', headers={'Cache-Control': 'no-store'})
    return {
        'id': alert.id, 'code': alert.code, 'episode': alert.episode, 'active': alert.active,
        'resolution': alert.resolution, 'workspace_id': workspace_id, 'channel_id': channel_id,
        'channel_title': channel.title, 'first_observed_at': normalized_utc(alert.first_observed_at),
        'last_observed_at': normalized_utc(alert.last_observed_at),
        'resolved_at': normalized_utc(alert.resolved_at) if alert.resolved_at else None,
        'detail': {key: alert.detail.get(key) for key in ('count', 'since')},
    }
