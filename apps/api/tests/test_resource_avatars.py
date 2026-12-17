from datetime import datetime,timezone
from io import BytesIO
from types import SimpleNamespace
import pytest
from sqlalchemy import select
from apps.avatars import AvatarFetcher,MAX_BYTES,image_type,valid_x_avatar_url
from apps.api.app.db import TelegramChannel,XSource,DeliveryTask,WorkspaceMember
from apps.api.tests.test_delivery_pagination import seed_history
from apps.api.tests.test_workspace_resources import login
from apps.api.tests.test_bot_service import FakeTelegramApi,build_service,private_message,seed_workspace_owner
from apps.x_api import XApi,XUser
from apps.x_sources import apply_verified_user

PNG=b'\x89PNG\r\n\x1a\nsynthetic'

@pytest.mark.parametrize('url',[None,'http://pbs.twimg.com/profile_images/a.png','https://evil.example/profile_images/a.png','https://pbs.twimg.com.evil/profile_images/a.png','https://user@pbs.twimg.com/profile_images/a.png','https://pbs.twimg.com:8443/profile_images/a.png','https://pbs.twimg.com/profile_images/a.png#secret','https://pbs.twimg.com/media/a.png','https://pbs.twimg.com/profile_images/a\n.png'])
def test_only_official_avatar_paths_allowed(url):
    assert not valid_x_avatar_url(url)


def test_verified_x_profile_field_and_only_valid_url_persisted(monkeypatch):
    paths=[]
    api=XApi('synthetic')
    monkeypatch.setattr(api,'_request',lambda method,path:paths.append(path) or {'data':{'id':'1','username':'hello','name':'Hello','profile_image_url':'https://pbs.twimg.com/profile_images/a.png'}})
    user=api.lookup_user('hello')
    assert 'profile_image_url' in paths[0]
    source=XSource(username='hello',display_name='Hello')
    apply_verified_user(source,user)
    assert source.profile_image_url==user.profile_image_url
    apply_verified_user(source,XUser('1','hello','Hello','https://evil.example/a.png'))
    assert source.profile_image_url is None


def test_verified_telegram_photo_is_captured_without_file_download(app,settings):
    seed_workspace_owner(app,502)
    api=FakeTelegramApi();api.chat['photo']={'small_file_id':'synthetic-small','big_file_id':'synthetic-big'}
    service=build_service(app,settings,api,request_id=7222)
    service.process_update(private_message('/connect',user_id=502))
    service.process_update({'update_id':2,'message':{'message_id':2,'from':{'id':502,'is_bot':False,'first_name':'User'},'chat':{'id':502,'type':'private'},'chat_shared':{'request_id':7222,'chat_id':-10050001}}})
    with app.state.database.session_factory() as db:assert db.scalar(select(TelegramChannel)).avatar_file_id=='synthetic-small'
    assert all(method!='getFile' for method,_ in api.calls)


def test_download_pins_public_ip_limits_mime_size_and_rejects_redirect(monkeypatch):
    from apps import avatars
    observed=[]
    class Connection:
        sock=None
        def __init__(self,host,address,deadline):observed.append((host,address));self.response=None
        def request(self,*args,**kwargs):pass
        def getresponse(self):return self.response_factory()
        def close(self):pass
    class Response(BytesIO):
        status=200
        def getheader(self,key,default=None):return {'Content-Type':'image/png','Content-Length':str(len(PNG))}.get(key,default)
    Connection.response_factory=staticmethod(lambda:Response(PNG))
    monkeypatch.setattr(avatars,'_PinnedConnection',Connection)
    monkeypatch.setattr(avatars.socket,'getaddrinfo',lambda *a,**k:[(2,1,6,'',('8.8.8.8',443))])
    fetcher=AvatarFetcher()
    try:
        url='https://pbs.twimg.com/profile_images/a.png'
        assert fetcher.fetch('x',url)==(PNG,'image/png')
        assert fetcher.fetch('x',url)==(PNG,'image/png') and len(observed)==2
        monkeypatch.setattr(avatars.socket,'getaddrinfo',lambda *a,**k:[(2,1,6,'',('127.0.0.1',443))])
        assert fetcher.fetch('x',url+'?private') is None and len(observed)==2
        monkeypatch.setattr(avatars.socket,'getaddrinfo',lambda *a,**k:[(2,1,6,'',('8.8.8.8',443))])
        Response.status=302
        assert fetcher.fetch('x',url+'?redirect') is None
        Response.status=200
        Connection.response_factory=staticmethod(lambda:Response(PNG+b'x'*MAX_BYTES))
        assert fetcher.fetch('x',url+'?oversize') is None
        Connection.response_factory=staticmethod(lambda:Response(b'<svg onload="evil"/>'))
        assert fetcher.fetch('x',url+'?svg') is None
        assert image_type(PNG,'text/html') is None
    finally:fetcher.close()


def test_telegram_file_path_is_internal_and_invalid_metadata_fails_closed(monkeypatch):
    api=SimpleNamespace(call=lambda *a,**k:{'file_path':'photos/file_1.jpg','file_size':10})
    fetcher=AvatarFetcher('synthetic:secret',telegram_api=api)
    paths=[]
    monkeypatch.setattr(fetcher,'_download',lambda url,deadline:paths.append(url) or (PNG,'image/png'))
    try:
        assert fetcher.fetch('telegram','file1')==(PNG,'image/png')
        assert paths==['https://api.telegram.org/file/botsynthetic:secret/photos/file_1.jpg']
        api.call=lambda *a,**k:{'file_path':'../secret.jpg'}
        assert fetcher.fetch('telegram','file2') is None and len(paths)==1
        api.call=lambda *a,**k:{'file_path':'photos/file.jpg','file_size':MAX_BYTES+1}
        assert fetcher.fetch('telegram','file3') is None and len(paths)==1
    finally:fetcher.close()


def test_avatar_auth_scope_revalidation_and_channel_list_summary(client,app,settings):
    workspace,channel,source,rule=seed_history(client,app,settings,1)
    paths={kind:f'/api/v1/workspaces/{workspace}/{kind}/{id}/avatar' for kind,id in [('channels',channel['id']),('x-sources',source['id'])]}
    now=datetime.now(timezone.utc)
    with app.state.database.session_factory() as db:
        db.get(TelegramChannel,channel['id']).avatar_file_id='synthetic-file'
        db.get(XSource,source['id']).profile_image_url='https://pbs.twimg.com/profile_images/a.png'
        db.scalar(select(DeliveryTask)).sent_at=now
        db.commit()
    app.state.avatar_fetcher=SimpleNamespace(fetch=lambda *a:(PNG,'image/png'),close=lambda:None)
    listing=client.get(f'/api/v1/workspaces/{workspace}/channels').json()[0]
    assert listing['avatar_url']==paths['channels'] and listing['subscription_count']==1
    assert listing['last_sent_at'] is not None and 'synthetic-file' not in str(listing)
    assert client.get(f'/api/v1/workspaces/{workspace}/x-sources').json()[0]['avatar_url']==paths['x-sources']
    for path in paths.values():
        result=client.get(path)
        assert result.status_code==200 and result.content==PNG and result.headers['cache-control']=='no-store'
        assert result.headers['x-content-type-options']=='nosniff'
    login(client,settings,88002)
    for path in paths.values():assert client.get(path).status_code==404
    login(client,settings,88001)
    def revoke(*args):
        with app.state.database.session_factory() as db:
            member=db.scalar(select(WorkspaceMember).where(WorkspaceMember.workspace_id==workspace));db.delete(member);db.commit()
        return PNG,'image/png'
    app.state.avatar_fetcher.fetch=revoke
    assert client.get(paths['channels']).status_code==404


def test_missing_or_failed_avatar_has_safe_404(client,app,settings):
    workspace,channel,source,_=seed_history(client,app,settings,0)
    path=f'/api/v1/workspaces/{workspace}/x-sources/{source["id"]}/avatar'
    assert client.get(path).status_code==404
    with app.state.database.session_factory() as db:
        db.get(XSource,source['id']).profile_image_url='https://pbs.twimg.com/profile_images/a.png';db.commit()
    app.state.avatar_fetcher=SimpleNamespace(fetch=lambda *a:None,close=lambda:None)
    result=client.get(path)
    assert result.status_code==404 and result.json()=={'detail':'暂无可用头像'}


def test_dns_saturation_does_not_create_unbounded_workers(monkeypatch):
    import threading,time
    from apps import avatars
    release=threading.Event();calls=[]
    def resolve(*args,**kwargs):
        calls.append(args[0]);release.wait(2)
        return [(2,1,6,'',('8.8.8.8',443))]
    monkeypatch.setattr(avatars.socket,'getaddrinfo',resolve)
    fetcher=AvatarFetcher()
    try:
        for _ in range(4):
            with pytest.raises(ValueError,match='avatar_timeout'):fetcher._addresses('pbs.twimg.com',time.monotonic()+.01)
        with pytest.raises(ValueError,match='avatar_dns_busy'):fetcher._addresses('pbs.twimg.com',time.monotonic()+1)
        assert len(calls)==4
    finally:release.set();fetcher.close()


def test_reference_changed_during_download_is_not_returned(client,app,settings):
    workspace,channel,source,_=seed_history(client,app,settings,0)
    with app.state.database.session_factory() as db:
        db.get(XSource,source['id']).profile_image_url='https://pbs.twimg.com/profile_images/old.png';db.commit()
    def replace(*args):
        with app.state.database.session_factory() as db:
            db.get(XSource,source['id']).profile_image_url='https://pbs.twimg.com/profile_images/new.png';db.commit()
        return PNG,'image/png'
    app.state.avatar_fetcher=SimpleNamespace(fetch=replace,close=lambda:None)
    response=client.get(f'/api/v1/workspaces/{workspace}/x-sources/{source["id"]}/avatar')
    assert response.status_code==404 and response.headers['cache-control']=='no-store'
