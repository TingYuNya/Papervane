from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import select
from sqlalchemy.orm import Session
from ..auth.session import WorkspaceAccess, get_current_session, require_workspace_member
from ..db import TelegramChannel, WorkspaceXSource, XSource, get_db

router=APIRouter(prefix='/api/v1/workspaces/{workspace_id}',tags=['resource avatars'])


def reference(db,workspace_id,kind,resource_id):
    if kind=='channels':
        resource=db.scalar(select(TelegramChannel).where(TelegramChannel.id==resource_id,TelegramChannel.workspace_id==workspace_id))
        value=resource.avatar_file_id if resource else None
    else:
        resource=db.scalar(select(XSource).join(WorkspaceXSource,WorkspaceXSource.x_source_id==XSource.id).where(
            XSource.id==resource_id,WorkspaceXSource.workspace_id==workspace_id))
        value=resource.profile_image_url if resource else None
    if not value:raise HTTPException(404,'暂无可用头像',headers={'Cache-Control':'no-store'})
    return value


def avatar_response(kind,resource_id,request,access,db):
    workspace_id,user_id=access.membership.workspace_id,access.user.id
    current=reference(db,workspace_id,kind,resource_id)
    db.rollback()
    image=request.app.state.avatar_fetcher.fetch('telegram' if kind=='channels' else 'x',current)
    session=get_current_session(request,db)
    if session.user.id!=user_id:raise HTTPException(401,'会话已过期')
    require_workspace_member(workspace_id,session.user,db)
    if reference(db,workspace_id,kind,resource_id)!=current or image is None:raise HTTPException(404,'暂无可用头像',headers={'Cache-Control':'no-store'})
    return Response(content=image[0],media_type=image[1],headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff','Content-Security-Policy':"default-src 'none'; sandbox"})


@router.get('/channels/{channel_id}/avatar')
def channel_avatar(channel_id:str,request:Request,access:WorkspaceAccess=Depends(require_workspace_member),db:Session=Depends(get_db)):
    return avatar_response('channels',channel_id,request,access,db)


@router.get('/x-sources/{source_id}/avatar')
def source_avatar(source_id:str,request:Request,access:WorkspaceAccess=Depends(require_workspace_member),db:Session=Depends(get_db)):
    return avatar_response('x-sources',source_id,request,access,db)
