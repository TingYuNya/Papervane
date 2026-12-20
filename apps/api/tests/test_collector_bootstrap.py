from datetime import datetime, timezone

import pytest
from sqlalchemy import func, select

from apps.api.app.db import (ChannelStatus, DeliveryTask, Subscription, SubscriptionStatus,
                            TelegramChannel, WorkspaceXSource, XPost)
from apps.api.tests.test_post_pipeline import activate_pipeline, envelope
from apps.api.tests.test_workspace_resources import create_channel, create_rule
from apps.collector.service import CollectorService
from apps.x_api import XApiError


def instant(hour):
    return datetime(2026,10,18,hour,tzinfo=timezone.utc)


class Timeline:
    def __init__(self, posts=(), failure=None):
        self.posts=list(posts)
        self.failure=failure
        self.calls=[]

    def fetch_user_posts(self,user_id,**kwargs):
        self.calls.append((user_id,kwargs))
        if self.failure:raise self.failure
        return self.posts


@pytest.fixture
def bootstrap(client,app,settings):
    workspace,channel,source,rule=activate_pipeline(client,app,settings,telegram_id=992100)
    with app.state.database.session_factory() as db:
        link=db.scalar(select(WorkspaceXSource))
        link.created_at=instant(10)
        link.stream_rule_id='workspace-rule'
        db.get(Subscription,rule['id']).updated_at=instant(11)
        db.commit()
    return workspace,channel,source,rule


def post(source,id,hour,**kwargs):
    item=envelope(source['id'],post_id=id,**kwargs)
    item.data['created_at']=instant(hour).isoformat()
    return item


def test_new_source_bootstraps_from_active_rule_then_uses_real_cursor(bootstrap,app):
    workspace,_,source,_=bootstrap
    api=Timeline([post(source,'100',12),post(source,'99',10)])
    service=CollectorService(app.state.database.session_factory,api,workspace_id=workspace)
    assert service.compensate()==1
    assert api.calls==[('44196397',{'start_time':'2026-10-18T11:00:00Z','max_pages':3})]
    with app.state.database.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(DeliveryTask))==1
        assert db.scalar(select(WorkspaceXSource)).last_seen_post_id=='100'
        assert db.scalar(select(func.count()).select_from(XPost))==1
    api.posts=[post(source,'100',12)]
    assert service.compensate()==0
    assert api.calls[-1]==('44196397',{'since_id':'100','max_pages':3})


def test_initial_fanout_respects_each_rule_activation(bootstrap,client,app):
    workspace,_,source,_=bootstrap
    channel=create_channel(client,workspace,-100992101)
    rule=create_rule(client,workspace,channel['id'],source['id'])
    with app.state.database.session_factory() as db:
        record=db.get(TelegramChannel,channel['id']);record.status=ChannelStatus.active;record.bot_can_post=True
        record=db.get(Subscription,rule['id']);record.status=SubscriptionStatus.active;record.updated_at=instant(13)
        db.commit()
    api=Timeline([post(source,'100',12),post(source,'101',14)])
    assert CollectorService(app.state.database.session_factory,api,workspace_id=workspace).compensate()==2
    with app.state.database.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(DeliveryTask))==3
        tasks=list(db.scalars(select(DeliveryTask).where(DeliveryTask.channel_id==channel['id'])))
        assert len(tasks)==1 and tasks[0].post.x_post_id=='101'


@pytest.mark.parametrize('mode',['failure','empty','paused','channel_lost'])
def test_bootstrap_does_not_invent_cursor_or_fetch_unusable_rule(bootstrap,app,mode,caplog):
    workspace,channel,_,rule=bootstrap
    if mode in ('paused','channel_lost'):
        with app.state.database.session_factory() as db:
            if mode=='paused':db.get(Subscription,rule['id']).status=SubscriptionStatus.paused
            else:db.get(TelegramChannel,channel['id']).bot_can_post=False
            db.commit()
    api=Timeline(failure=XApiError(429,'limited','') if mode=='failure' else None)
    service=CollectorService(app.state.database.session_factory,api,workspace_id=workspace)
    assert service.compensate()==0
    if mode=='failure':
        assert 'reason=rate_limited' in caplog.text
        assert service.compensate()==0 and len(api.calls)==1
    assert bool(api.calls)==(mode in ('empty','failure'))
    with app.state.database.session_factory() as db:
        assert db.scalar(select(WorkspaceXSource)).last_seen_post_id is None
        assert db.scalar(select(func.count()).select_from(DeliveryTask))==0


@pytest.mark.parametrize('change',['pause','unfollow','credential'])
def test_bootstrap_late_result_keeps_authorization_gates(bootstrap,app,change):
    from apps.api.app.db import WorkspaceXCredential
    workspace,_,source,rule=bootstrap
    with app.state.database.session_factory() as db:
        db.add(WorkspaceXCredential(workspace_id=workspace,encrypted_token='synthetic',token_fingerprint='before'))
        db.commit()
    class LateTimeline(Timeline):
        def fetch_user_posts(self,*args,**kwargs):
            with app.state.database.session_factory() as db:
                if change=='pause':db.get(Subscription,rule['id']).status=SubscriptionStatus.paused
                elif change=='unfollow':db.delete(db.scalar(select(WorkspaceXSource)))
                else:db.get(WorkspaceXCredential,workspace).token_fingerprint='after'
                db.commit()
            return [post(source,'100',12)]
    CollectorService(app.state.database.session_factory,LateTimeline(),workspace_id=workspace,
                     credential_fingerprint='before').compensate()
    with app.state.database.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(DeliveryTask))==0
        if change=='credential':assert db.scalar(select(WorkspaceXSource)).last_seen_post_id is None


def test_bootstrap_filters_replies_and_requires_image_without_duplicate_tasks(bootstrap,app):
    workspace,_,source,rule=bootstrap
    with app.state.database.session_factory() as db:
        record=db.get(Subscription,rule['id']);record.include_replies=False;record.require_image=True
        record.updated_at=instant(11)
        db.commit()
    no_image=post(source,'100',12)
    no_image.data.pop('attachments')
    api=Timeline([no_image,post(source,'101',12,referenced_type='replied_to'),post(source,'102',12)])
    service=CollectorService(app.state.database.session_factory,api,workspace_id=workspace)
    assert service.compensate()==3
    with app.state.database.session_factory() as db:
        tasks=list(db.scalars(select(DeliveryTask)))
        assert len(tasks)==1 and tasks[0].post.x_post_id=='102'
        assert db.scalar(select(WorkspaceXSource)).last_seen_post_id=='102'
    assert service.compensate()==0
    with app.state.database.session_factory() as db:assert db.scalar(select(func.count()).select_from(DeliveryTask))==1


def test_bootstrap_floors_request_seconds_but_preserves_exact_local_boundary(bootstrap,app):
    workspace,_,source,rule=bootstrap
    with app.state.database.session_factory() as db:
        db.get(Subscription,rule['id']).updated_at=instant(11).replace(microsecond=500000)
        db.commit()
    before=post(source,'100',11)
    after=post(source,'101',11)
    after.data['created_at']=instant(11).replace(microsecond=600000).isoformat()
    api=Timeline([before,after])
    assert CollectorService(app.state.database.session_factory,api,workspace_id=workspace).compensate()==1
    assert api.calls[0][1]['start_time']=='2026-10-18T11:00:00Z'
    with app.state.database.session_factory() as db:
        assert db.scalar(select(DeliveryTask)).post.x_post_id=='101'


def test_bootstrap_rechecks_updated_rule_boundary_after_timeline_response(bootstrap,app):
    workspace,_,source,rule=bootstrap
    class LateTimeline(Timeline):
        def fetch_user_posts(self,*args,**kwargs):
            with app.state.database.session_factory() as db:
                db.get(Subscription,rule['id']).updated_at=instant(13)
                db.commit()
            return [post(source,'100',12),post(source,'101',14)]
    assert CollectorService(app.state.database.session_factory,LateTimeline(),workspace_id=workspace).compensate()==2
    with app.state.database.session_factory() as db:
        tasks=list(db.scalars(select(DeliveryTask)))
        assert len(tasks)==1 and tasks[0].post.x_post_id=='101'


def test_multiple_new_sources_bootstrap_independently_and_do_not_duplicate(bootstrap,client,app):
    from apps.api.app.db import XSource, XSourceStatus
    from apps.api.tests.test_workspace_resources import create_source
    workspace,channel,first,_=bootstrap
    second=create_source(client,workspace,'secondaccount')
    second_rule=create_rule(client,workspace,channel['id'],second['id'])
    with app.state.database.session_factory() as db:
        record=db.get(XSource,second['id']);record.x_user_id='222222';record.status=XSourceStatus.active
        link=db.scalar(select(WorkspaceXSource).where(WorkspaceXSource.x_source_id==second['id']))
        link.stream_rule_id='second-rule';link.created_at=instant(10)
        rule=db.get(Subscription,second_rule['id']);rule.status=SubscriptionStatus.active;rule.updated_at=instant(11)
        db.commit()
    first_post=post(first,'100',12)
    second_post=post(second,'200',12)
    second_post.data['author_id']='222222'
    class SourceTimelines(Timeline):
        def fetch_user_posts(self,user_id,**kwargs):
            self.calls.append((user_id,kwargs))
            return [first_post if user_id=='44196397' else second_post]
    api=SourceTimelines()
    service=CollectorService(app.state.database.session_factory,api,workspace_id=workspace)
    assert service.compensate()==2
    assert {user_id for user_id,_ in api.calls}=={'44196397','222222'}
    assert all(params=={'start_time':'2026-10-18T11:00:00Z','max_pages':3} for _,params in api.calls)
    with app.state.database.session_factory() as db:
        assert dict(db.execute(select(WorkspaceXSource.x_source_id,WorkspaceXSource.last_seen_post_id)).all())=={
            first['id']:'100',second['id']:'200'}
        assert set(db.execute(select(XPost.x_source_id,XPost.x_post_id)).all())=={(first['id'],'100'),(second['id'],'200')}
        assert db.scalar(select(func.count()).select_from(DeliveryTask))==2
    assert service.compensate()==0
    assert set((user_id,params['since_id']) for user_id,params in api.calls[2:])=={('44196397','100'),('222222','200')}
    with app.state.database.session_factory() as db:assert db.scalar(select(func.count()).select_from(DeliveryTask))==2


def test_interrupted_bootstrap_keeps_activation_filter_on_since_id_retry(bootstrap,client,app,caplog):
    workspace,_,source,_=bootstrap
    channel=create_channel(client,workspace,-100992102)
    rule=create_rule(client,workspace,channel['id'],source['id'])
    with app.state.database.session_factory() as db:
        record=db.get(TelegramChannel,channel['id']);record.status=ChannelStatus.active;record.bot_can_post=True
        record=db.get(Subscription,rule['id']);record.status=SubscriptionStatus.active;record.updated_at=instant(13)
        db.commit()
    api=Timeline([post(source,'100',12),post(source,'101',12),post(source,'102',14)])
    service=CollectorService(app.state.database.session_factory,api,workspace_id=workspace)
    original=service._posts.persist
    def interrupted(db,item,**kwargs):
        if item.data['id']=='101':raise RuntimeError('synthetic process interruption')
        return original(db,item,**kwargs)
    service._posts.persist=interrupted
    assert service.compensate()==2
    assert 'reason=persist_failed' in caplog.text
    assert 'synthetic process interruption' not in caplog.text
    with app.state.database.session_factory() as db:
        assert db.scalar(select(WorkspaceXSource)).last_seen_post_id=='100'
        assert set(db.scalars(select(XPost.x_post_id)))=={'100','102'}
    retry_api=Timeline(api.posts[1:])
    retry=CollectorService(app.state.database.session_factory,retry_api,workspace_id=workspace)
    assert retry.compensate()==1
    assert retry_api.calls[0][1]['since_id']=='100'
    with app.state.database.session_factory() as db:
        assert set(db.scalars(select(XPost.x_post_id)))=={'100','101','102'}
        assert db.scalar(select(WorkspaceXSource)).last_seen_post_id=='102'
        assert db.scalar(select(func.count()).select_from(DeliveryTask))==4
        tasks=list(db.scalars(select(DeliveryTask).where(DeliveryTask.channel_id==channel['id'])))
        assert len(tasks)==1 and tasks[0].post.x_post_id=='102'


def test_restored_rule_filters_all_old_first_batch_and_mixed_second_batch(bootstrap,app):
    workspace,_,source,rule=bootstrap
    with app.state.database.session_factory() as db:
        db.scalar(select(WorkspaceXSource)).last_seen_post_id='99'
        db.get(Subscription,rule['id']).updated_at=instant(13)
        db.commit()
    api=Timeline([post(source,'100',12)])
    service=CollectorService(app.state.database.session_factory,api,workspace_id=workspace)
    assert service.compensate()==1
    with app.state.database.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(DeliveryTask))==0
        assert db.scalar(select(WorkspaceXSource)).last_seen_post_id=='100'
    api.posts=[post(source,'101',12),post(source,'102',14)]
    assert service.compensate()==2
    with app.state.database.session_factory() as db:
        tasks=list(db.scalars(select(DeliveryTask)))
        assert len(tasks)==1 and tasks[0].post.x_post_id=='102'


def test_unfollow_readd_rejects_old_timeline_and_preserves_new_link_cursor(bootstrap,app):
    workspace,_,source,_=bootstrap
    class ReaddedTimeline(Timeline):
        def fetch_user_posts(self,*args,**kwargs):
            with app.state.database.session_factory() as db:
                previous=db.scalar(select(WorkspaceXSource));db.delete(previous);db.flush()
                db.add(WorkspaceXSource(workspace_id=workspace,x_source_id=source['id'],
                                        stream_rule_id='new-rule',created_at=instant(13)))
                db.commit()
            return [post(source,'100',14)]
    service=CollectorService(app.state.database.session_factory,ReaddedTimeline(),workspace_id=workspace)
    assert service.compensate()==0
    with app.state.database.session_factory() as db:
        assert db.scalar(select(WorkspaceXSource)).last_seen_post_id is None
        assert db.scalar(select(func.count()).select_from(DeliveryTask))==0
        assert db.scalar(select(func.count()).select_from(XPost))==0
