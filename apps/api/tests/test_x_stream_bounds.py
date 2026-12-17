import json
from io import BytesIO

import pytest
from apps.x_api import XApi, XApiError


def event(identifier='one', **extra):
    return json.dumps({'data': {'id': identifier, **extra}}, ensure_ascii=False).encode()+b'\n'


def test_incremental_utf8_frames_blank_heartbeats_and_multiple_buffered_events(monkeypatch):
    body=b'\r\n'+event(text='中文')+event('two')
    class SmallReads(BytesIO):
        def read1(self,size):return super().read1(min(size,1))
    response=SmallReads(body)
    monkeypatch.setattr('apps.x_api.urlopen',lambda *a,**k:response)
    api=XApi('synthetic');stream=api.iter_filtered_stream(stop_after_seconds=10)
    assert next(stream).data=={'id':'one','text':'中文'}
    assert next(stream).data=={'id':'two'}
    with pytest.raises(XApiError,match='stream_disconnected'):next(stream)
    assert response.closed


@pytest.mark.parametrize('mode',['deadline','stop'])
def test_read_returning_after_stop_never_yields_late_event(monkeypatch,mode):
    now=[0];stopped=[False]
    class Response(BytesIO):
        def read1(self,size):
            now[0]=100 if mode=='deadline' else 0
            stopped[0]=mode=='stop'
            return event()
    monkeypatch.setattr('apps.x_api.time.monotonic',lambda:now[0])
    monkeypatch.setattr('apps.x_api.urlopen',lambda *a,**k:Response())
    assert list(XApi('synthetic').iter_filtered_stream(stop_after_seconds=10,should_stop=lambda:stopped[0]))==[]


def test_buffered_second_event_obeys_stop_before_yield(monkeypatch):
    stopped=[False]
    monkeypatch.setattr('apps.x_api.urlopen',lambda *a,**k:BytesIO(event()+event('two')))
    stream=XApi('synthetic').iter_filtered_stream(stop_after_seconds=10,should_stop=lambda:stopped[0])
    assert next(stream).data['id']=='one'
    stopped[0]=True
    assert list(stream)==[]


def test_unterminated_frame_has_bounded_memory_and_read_sizes(monkeypatch):
    sizes=[];total=[0]
    class Unending(BytesIO):
        def read1(self,size):
            sizes.append(size);total[0]+=size
            return b'x'*size
    monkeypatch.setattr('apps.x_api.urlopen',lambda *a,**k:Unending())
    with pytest.raises(XApiError,match='invalid_response'):
        list(XApi('synthetic').iter_filtered_stream(stop_after_seconds=10))
    assert max(sizes)<=65536
    assert total[0]==8*1024*1024+1


def test_slow_drip_rechecks_deadline_between_chunks(monkeypatch):
    now=[0];reads=[0];timeout=[]
    class Slow(BytesIO):
        def read1(self,size):
            reads[0]+=1;now[0]+=4
            return b'x'
    def open_fake(request,**kwargs):timeout.append(kwargs['timeout']);return Slow()
    monkeypatch.setattr('apps.x_api.time.monotonic',lambda:now[0])
    monkeypatch.setattr('apps.x_api.urlopen',open_fake)
    assert list(XApi('synthetic',timeout_seconds=999999).iter_filtered_stream(stop_after_seconds=10))==[]
    assert reads==[3] and timeout==[30]


def test_budget_rechecked_during_unterminated_frame(monkeypatch):
    checks=[0]
    class Budget:
        def reserve(self):pass
        def check_stream(self):
            from apps.platform_policy import RequestLimitReached
            checks[0]+=1
            if checks[0]==4:raise RequestLimitReached('stop')
    class Small(BytesIO):
        def read1(self,size):return b'x'
    monkeypatch.setattr('apps.x_api.urlopen',lambda *a,**k:Small())
    with pytest.raises(XApiError,match='local_request_limit'):
        list(XApi('synthetic',budget=Budget()).iter_filtered_stream(stop_after_seconds=10))
    assert checks==[4]


@pytest.mark.parametrize('body',[b'{"secret":"credential"',b'{"data":'+b'['*1500+b'0'+b']'*1500+b'}\n',b'{"errors":[{"detail":"credential"}]}\n',b'{"data":'+b'9'*5000+b'}\n'])
def test_malformed_deep_or_unknown_event_never_exposes_body(monkeypatch,body):
    monkeypatch.setattr('apps.x_api.urlopen',lambda *a,**k:BytesIO(body))
    with pytest.raises(XApiError) as error:
        list(XApi('synthetic').iter_filtered_stream(stop_after_seconds=10))
    assert 'credential' not in str(error.value) and 'credential' not in error.value.detail


def test_complete_final_eof_frame_preserves_existing_behavior(monkeypatch):
    monkeypatch.setattr('apps.x_api.urlopen',lambda *a,**k:BytesIO(event().rstrip(b'\n')))
    stream=XApi('synthetic').iter_filtered_stream(stop_after_seconds=10)
    assert next(stream).data['id']=='one'
    with pytest.raises(XApiError,match='stream_disconnected'):next(stream)
