from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import importlib.util
from pathlib import Path
from threading import Event
import sys
import pytest
from test_api import client
from test_translation_jobs import context
from app import models
from app.routers import translation_jobs as jobs
spec=importlib.util.spec_from_file_location('translation_backfill_worker',Path(__file__).parents[1]/'scripts/translation_backfill_worker.py');worker=importlib.util.module_from_spec(spec);sys.modules[spec.name]=worker;spec.loader.exec_module(worker)
def enqueue(c,key):
    body=deepcopy(c['body']);body['request_key']=key;r=client.post(c['base']+'/translations/jobs',json=body,headers=c['headers']);assert r.status_code==202;return r.json()['id']
def test_atomic_race_scope_and_posts_unchanged(context):
    c=context;target=enqueue(c,'allowed');outside=enqueue(c,'outside');unknown=enqueue(c,'unknown')
    with jobs.SessionLocal() as db:db.get(models.TranslationJob,unknown).status='failed_unknown';db.commit()
    scope=worker.Scope(c['base'].split('/')[3],('allowed','unknown'))
    with ThreadPoolExecutor(max_workers=2) as pool:
        a=pool.submit(jobs.prepare_job,target);b=pool.submit(worker.drain,scope,poll_seconds=.01,emit=lambda _:None);a.result();b.result()
    assert c['calls']==['es']
    with jobs.SessionLocal() as db:
        assert db.get(models.TranslationJob,target).status=='prepared';assert db.get(models.TranslationJob,outside).status=='queued';assert db.get(models.TranslationJob,unknown).status=='failed_unknown'
    for l in ['en','es']:assert client.get(c['base']+'/'+c['posts'][l]['id'],headers=c['headers']).json()==c['posts'][l]
def test_drain_and_stop_does_not_claim(context):
    c=context
    for i in range(3):enqueue(c,'drain:'+str(i))
    scope=worker.Scope(c['base'].split('/')[3],tuple('drain:'+str(i) for i in range(3)))
    assert worker.drain(scope,workers=2,poll_seconds=.01,emit=lambda _:None)['statuses']=={'prepared':3};assert len(c['calls'])==3
    extra=enqueue(c,'stopped');stop=Event();stop.set()
    assert worker.drain(worker.Scope(scope.site_id,('stopped',)),stop=stop,emit=lambda _:None)['submitted']==0
    with jobs.SessionLocal() as db:assert db.get(models.TranslationJob,extra).status=='queued'
@pytest.mark.parametrize('value',[{}, {'site_id':'bad','request_keys':['x']},{'site_id':'12345678-1234-1234-1234-123456789abc','request_keys':[]},{'site_id':'12345678-1234-1234-1234-123456789abc','request_keys':['x','x']},{'site_id':['a','b'],'request_keys':['x']}])
def test_invalid_scope(value):
    with pytest.raises(ValueError):worker.parse_scope(value)
def test_cross_site_rejected(context):
    enqueue(context,'cross-site')
    with pytest.raises(ValueError,match='scope_cross_site'):worker.drain(worker.Scope('12345678-1234-1234-1234-123456789abc',('cross-site',)),emit=lambda _:None)

def test_stop_waits_for_started_request_then_leaves_remaining_queued(context,monkeypatch):
    c=context;ids=[enqueue(c,'stop:'+str(i)) for i in range(3)];stop=Event();entered=Event();release=Event();original=jobs.posts.translate_post
    def translate(source):
        entered.set();assert release.wait(5);return original(source)
    monkeypatch.setattr(jobs.posts,'translate_post',translate)
    scope=worker.Scope(c['base'].split('/')[3],tuple('stop:'+str(i) for i in range(3)))
    with ThreadPoolExecutor(max_workers=1) as pool:
        future=pool.submit(worker.drain,scope,workers=1,stop=stop,poll_seconds=.01,emit=lambda _:None)
        assert entered.wait(5);stop.set();assert not future.done();release.set();result=future.result(timeout=5)
    assert result['statuses']=={'prepared':1,'queued':2};assert c['calls']==['es']

def test_existing_api_running_is_not_retried_or_waited(context):
    c=context;identity=enqueue(c,'api-running')
    with jobs.SessionLocal() as db:db.get(models.TranslationJob,identity).status='running';db.commit()
    result=worker.drain(worker.Scope(c['base'].split('/')[3],('api-running',)),emit=lambda _:None)
    assert result['submitted']==0 and result['api_running_not_retried']==1 and c['calls']==[]

def test_http_audit_single_send_safe_ids_and_integer_usage():
    import httpx,json
    from app import translation_service
    calls=[];output=[]
    def transport(request):
        calls.append(request)
        return httpx.Response(200,headers={'x-request-id':'req_safe-123'},json={'id':'resp_safe-456','secret':'never_log_this','usage':{'input_tokens':23,'output_tokens':7,'total_tokens':30,'input_tokens_details':{'cached_tokens':3},'bad_secret':'never_log_this','reasoning_tokens':True}})
    with worker.audited_http(output.append):
        token=worker._job_context.set({'job_id':'job-1','phase':0})
        try:
            with translation_service.httpx.Client(transport=httpx.MockTransport(transport)) as c:
                c.post('https://secret.example/api',headers={'Authorization':'Bearer supersecret'},json={'input':'private_payload'})
        finally:worker._job_context.reset(token)
    assert len(calls)==1
    row=json.loads(output[0]);assert row['usage']=={'input_tokens':23,'output_tokens':7,'total_tokens':30,'input_tokens_details':{'cached_tokens':3}}
    assert row['x_request_id']=='req_safe-123' and row['response_id']=='resp_safe-456' and row['cost_micros'] is None and row['phase']==1
    assert not any(s in ''.join(output) for s in ['secret.example','supersecret','private_payload','never_log_this'])

def test_http_failure_is_not_retried_or_leaked():
    import httpx,json
    from app import translation_service
    calls=[];output=[]
    def transport(request):calls.append(True);raise httpx.ReadTimeout('secret timeout URL and key')
    with worker.audited_http(output.append):
        token=worker._job_context.set({'job_id':'job-2','phase':0})
        try:
            with translation_service.httpx.Client(transport=httpx.MockTransport(transport)) as c:
                with pytest.raises(httpx.ReadTimeout):c.post('https://secret.example')
        finally:worker._job_context.reset(token)
    assert len(calls)==1 and json.loads(output[0])['exception_type']=='ReadTimeout'
    assert 'secret' not in ''.join(output)

def test_failure_rate_pauses_only_extra_admission(context,monkeypatch):
    c=context
    for i in range(9):enqueue(c,'breaker:'+str(i))
    count=[]
    def fail(source):count.append(True);raise RuntimeError('upstream secret')
    monkeypatch.setattr(jobs.posts,'translate_post',fail)
    result=worker.drain(worker.Scope(c['base'].split('/')[3],tuple('breaker:'+str(i) for i in range(9))),workers=1,poll_seconds=.01,emit=lambda _:None)
    assert result['paused_due_to_failure_rate'] is True and result['statuses']=={'failed_unknown':3,'queued':6}
    assert len(count)==3
    # API executor remains able to atomically claim the next queued job.
    with jobs.SessionLocal() as db:queued=db.scalar(worker.select(models.TranslationJob.id).where(models.TranslationJob.status=='queued'))
    jobs.prepare_job(queued)
    assert len(count)==4
