"""Drain an exact credential-free whitelist; generate candidates, never publish."""
import argparse
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from dataclasses import dataclass
import json
from pathlib import Path
import re
import signal
from queue import SimpleQueue
import sys
from threading import Event
from uuid import UUID
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from sqlalchemy import select
from app import models, translation_service
from app.routers import translation_jobs as jobs

_job_context = ContextVar('backfill_job', default=None)
_USAGE_KEYS = {'input_tokens','output_tokens','total_tokens','prompt_tokens','completion_tokens','cached_tokens','reasoning_tokens','audio_tokens','accepted_prediction_tokens','rejected_prediction_tokens'}
_DETAILS = {'input_tokens_details','output_tokens_details','prompt_tokens_details','completion_tokens_details'}
def safe_id(value):
    return value if isinstance(value,str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}',value) else None

def safe_usage(value):
    if not isinstance(value,dict): return None
    result={}
    for key,item in value.items():
        if key in _USAGE_KEYS and type(item) is int and item>=0:result[key]=item
        elif key in _DETAILS and isinstance(item,dict):result[key]=safe_usage(item)
    return result or None

@contextmanager
def audited_http(emit):
    original=translation_service.httpx
    class AuditedClient(original.Client):
        def post(self,*args,**kwargs):
            context=_job_context.get()
            if context is None:return super().post(*args,**kwargs)
            context['phase']+=1
            row={'job_id':context['job_id'],'phase':context['phase'],'at':datetime.now(timezone.utc).isoformat(),'http_status':None,'x_request_id':None,'response_id':None,'usage':None,'cost_micros':None,'exception_type':None}
            try:
                response=super().post(*args,**kwargs) # Exactly one send, no retry.
                row['http_status']=response.status_code
                row['x_request_id']=safe_id(response.headers.get('x-request-id'))
                try:
                    data=response.json()
                    if isinstance(data,dict):
                        row['response_id']=safe_id(data.get('id'))
                        row['usage']=safe_usage(data.get('usage'))
                except Exception as exc:row['exception_type']=type(exc).__name__
                emit(json.dumps(row));return response
            except Exception as exc:
                row['exception_type']=type(exc).__name__;emit(json.dumps(row));raise
    class Proxy:
        Client=AuditedClient
        def __getattr__(self,name):return getattr(original,name)
    translation_service.httpx=Proxy()
    try:yield
    finally:translation_service.httpx=original

def audited_prepare(identity):
    token=_job_context.set({'job_id':identity,'phase':0})
    try:return jobs.prepare_job(identity)
    finally:_job_context.reset(token)

@dataclass(frozen=True)
class Scope:
    site_id: str
    request_keys: tuple[str,...]

def parse_scope(value):
    if not isinstance(value,dict) or set(value)!={'site_id','request_keys'}: raise ValueError('scope_fields_invalid')
    site=value['site_id']; keys=value['request_keys']
    if not isinstance(site,str): raise ValueError('scope_site_invalid')
    try: UUID(site)
    except ValueError: raise ValueError('scope_site_invalid') from None
    if not isinstance(keys,list) or not keys or any(not isinstance(k,str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,160}',k) for k in keys) or len(set(keys))!=len(keys): raise ValueError('scope_keys_invalid')
    return Scope(site,tuple(keys))

def drain(scope,workers=6,stop=None,poll_seconds=.25,emit=print):
    if isinstance(workers,bool) or not isinstance(workers,int) or not 1<=workers<=6: raise ValueError('worker_count_invalid')
    if poll_seconds<=0: raise ValueError('poll_interval_invalid')
    scope=parse_scope({'site_id':scope.site_id,'request_keys':list(scope.request_keys)})
    def scoped(): return select(models.TranslationJob).where(models.TranslationJob.site_id==scope.site_id,models.TranslationJob.request_key.in_(scope.request_keys))
    with jobs.SessionLocal() as db:
        foreign=db.scalar(select(models.TranslationJob.id).where(models.TranslationJob.request_key.in_(scope.request_keys),models.TranslationJob.site_id!=scope.site_id).limit(1))
        if foreign: raise ValueError('scope_cross_site')
    stop=stop if stop is not None else Event(); futures={};attempted=set();submitted=errors=0;recent=deque(maxlen=6);paused=False;completed=SimpleQueue()
    with audited_http(emit), ThreadPoolExecutor(max_workers=workers,thread_name_prefix='translation-backfill') as pool:
        while True:
            while not completed.empty():
                f=completed.get()
                if f in futures:
                    identity=futures.pop(f)
                    try: f.result()
                    except Exception as exc:
                        errors+=1;emit(json.dumps({'job_id':identity,'exception_type':type(exc).__name__}))
                    with jobs.SessionLocal() as db:
                        terminal=db.get(models.TranslationJob,identity).status
                    if terminal in {'prepared','published','failed_unknown'}:recent.append(terminal)
                    if recent.count('failed_unknown')>=3:paused=True
            if not stop.is_set() and not paused and len(futures)<workers:
                with jobs.SessionLocal() as db:
                    q=scoped().where(models.TranslationJob.status=='queued')
                    if attempted:q=q.where(models.TranslationJob.id.not_in(list(attempted)))
                    ids=[x.id for x in db.scalars(q.order_by(models.TranslationJob.id).limit(workers-len(futures))).all()]
                for identity in ids:
                    if stop.is_set():break
                    attempted.add(identity);future=pool.submit(audited_prepare,identity);futures[future]=identity;future.add_done_callback(completed.put);submitted+=1
            if not futures:break
            wait(futures,timeout=poll_seconds,return_when=FIRST_COMPLETED)
    with jobs.SessionLocal() as db: statuses=[x.status for x in db.scalars(scoped()).all()]
    counts={s:statuses.count(s) for s in sorted(set(statuses))}
    result={'submitted':submitted,'worker_exceptions':errors,'statuses':counts,'stopped':stop.is_set(),'paused_due_to_failure_rate':paused,'api_running_not_retried':counts.get('running',0)}
    emit(json.dumps(result));return result

def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--scope',required=True,type=Path);parser.add_argument('--workers',type=int,default=6);args=parser.parse_args(argv);stop=Event()
    def halt(signum,frame):stop.set()
    signal.signal(signal.SIGTERM,halt);signal.signal(signal.SIGINT,halt)
    try:
        result=drain(parse_scope(json.loads(args.scope.read_text())),workers=args.workers,stop=stop)
        return 2 if result['paused_due_to_failure_rate'] else 1 if result['worker_exceptions'] else 0
    except Exception as exc:
        print(json.dumps({'exception_type':type(exc).__name__}));return 1
if __name__=='__main__':raise SystemExit(main())
