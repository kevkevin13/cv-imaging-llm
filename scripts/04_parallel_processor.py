#!/usr/bin/env python3
"""Bounded asynchronous API processing with validated, identity-based resume."""
import asyncio
import random
import time
import logging
import csv
import math
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import aiohttp
from common import *


def api_key(s):
    key=os.getenv(s.get('api_key_env','OPENAI_API_KEY'))
    if key: return key
    if s.get('keyvault_name') and s.get('keyvault_secret_name'):
        from azure.identity import DefaultAzureCredential
        from azure.keyvault.secrets import SecretClient
        return SecretClient(vault_url=f"https://{s['keyvault_name']}.vault.azure.net",credential=DefaultAzureCredential()).get_secret(s['keyvault_secret_name']).value
    raise ValueError('Set the API key environment variable or configure Azure Key Vault')


def token_counter(s,c):
    # Estimate rate-limit consumption, not actual billing; include schema and reserved output.
    if s.get('tokenizer_file'):
        import base64
        import tiktoken
        ranks={}
        with (c['base']/s['tokenizer_file']).open('rb') as f:
            for line in f:
                if line.strip():
                    token,rank=line.split(); ranks[base64.b64decode(token)]=int(rank)
        enc=tiktoken.Encoding(name='cl100k_base_local',pat_str=r"'(?i:[sdmt]|ll|ve|re)|[^\r\n\p{L}\p{N}]?+\p{L}++|\p{N}{1,3}+| ?[^\s\p{L}\p{N}]++[\r\n]*+|\s++$|\s*[\r\n]|\s+(?!\S)|\s",mergeable_ranks=ranks,special_tokens={'<|endoftext|>':100257,'<|fim_prefix|>':100258,'<|fim_middle|>':100259,'<|fim_suffix|>':100260,'<|endofprompt|>':100276})
        count=lambda x:len(enc.encode_ordinary(x))
    else:
        # No outbound tokenizer download needed. UTF-8 byte count is a deliberately conservative heuristic.
        count=lambda x:len(x.encode('utf-8'))
    return lambda payload:count(canonical(payload))+int(payload['max_completion_tokens'])*int(payload.get('n',1))


class RateLimiter:
    def __init__(self,rpm,tpm):
        if not all(math.isfinite(x) and x>=1 for x in (rpm,tpm)): raise ValueError('Rate limits must be >=1')
        self.rpm=rpm; self.tpm=tpm; self.r=1.; self.t=tpm; self.last=time.monotonic(); self.lock=asyncio.Lock(); self.cooldown_until=0.
    def cool_down(self,seconds):
        self.cooldown_until=max(self.cooldown_until,time.monotonic()+seconds)
    async def acquire(self,tokens):
        if tokens>self.tpm: raise ValueError('One request exceeds configured tokens_per_minute; increase quota setting or adjust validated configuration')
        async with self.lock:
            while True:
                now=time.monotonic(); dt=now-self.last; self.last=now
                self.r=min(1.,self.r+dt*self.rpm/60); self.t=min(self.tpm,self.t+dt*self.tpm/60)
                if now<self.cooldown_until:
                    await asyncio.sleep(self.cooldown_until-now); continue
                if self.r>=1 and self.t>=tokens:
                    self.r-=1; self.t-=tokens; return
                await asyncio.sleep(max((1-self.r)*60/self.rpm,(tokens-self.t)*60/self.tpm,0.001))


def repair_tail(file):
    """Repair only a crash-interrupted final record; interior corruption is fatal."""
    if not file.exists() or not file.stat().st_size: return
    with file.open('rb+') as f:
        f.seek(-1,2)
        if f.read(1)==b'\n': return
        end=f.tell(); pos=end; buf=b''
        while pos>0:
            n=min(65536,pos); pos-=n; f.seek(pos); buf=f.read(n)+buf
            if b'\n' in buf: break
        start=pos+buf.rfind(b'\n')+1; tail=buf[buf.rfind(b'\n')+1:]
        try: json.loads(tail)
        except (ValueError,UnicodeError): f.truncate(start); print('Recovered interrupted final ledger record')
        else: f.seek(0,2); f.write(b'\n')


def retry_after(headers):
    try:
        if headers.get('retry-after-ms'): value=float(headers['retry-after-ms'])/1000
        else:
            value=headers.get('Retry-After','0')
            try: value=float(value)
            except ValueError: value=(parsedate_to_datetime(value)-datetime.now(timezone.utc)).total_seconds()
        return max(0.,value) if math.isfinite(value) else 0.
    except (ValueError,TypeError,OverflowError): return 0.


def failure_audit(c,stage,idx,completed):
    latest={}; file=path(c,stage+'_results.jsonl')
    if file.exists():
        for _,rec in read_jsonl(file):
            rid=rec[2]['request_id']
            if rid not in completed: latest[rid]=rec[3]
    dest=path(c,stage+'_unresolved_requests.csv'); tmp=dest.with_suffix('.tmp')
    with tmp.open('w',encoding='utf-8',newline='') as f:
        w=csv.writer(f); w.writerow(['request_id','input_line_no','error','http_status','attempts'])
        for rid,line in idx.items():
            if rid not in completed:
                d=latest.get(rid,{}); w.writerow([rid,line,d.get('error','not_completed'),d.get('http_status'),d.get('attempts')])
    tmp.replace(dest)


async def run(c,stage):
    s=c[stage]; url=s['request_url']; u=urlsplit(url)
    if not (u.scheme=='https' and u.hostname) and not (s.get('allow_local_mock',False) and u.scheme=='http' and u.hostname in ('127.0.0.1','localhost')): raise ValueError('Use an institutionally approved HTTPS endpoint')
    if u.username or u.password: raise ValueError('Do not embed credentials in endpoint URL')
    idx=request_index(c,stage); out=path(c,stage+'_results.jsonl'); repair_tail(out)
    completed={rec[2]['request_id'] for rec in valid_records(c,stage,idx)}
    stats=Counter(total_requests=len(idx),previously_completed=len(completed),new_success=0,failed=0,api_calls=0)
    started=time.monotonic(); pending=len(idx)-len(completed); active=0
    stats.update(peak_in_flight=0,rate_limit_errors=0,http_errors=0,validation_errors=0,network_errors=0,prompt_tokens=0,completion_tokens=0,total_tokens=0,usage_responses=0)
    logging.info("Job started stage=%s total=%d cached=%d pending=%d concurrency=%s",stage,len(idx),len(completed),pending,s.get("concurrency",4))
    if not pending:
        failure_audit(c,stage,idx,completed); stats.update(validated_total=len(completed),unresolved=0,elapsed_seconds=round(time.monotonic()-started,2),requests_per_second=0); logging.info('All requests already validated'); write_summary(c,stage+'_processing',stats); return
    concurrency=int(s.get('concurrency',4)); attempts=int(s.get('max_attempts',5))
    if min(concurrency,attempts)<1: raise ValueError('Invalid concurrency or max_attempts')
    count=token_counter(s,c); limiter=RateLimiter(float(s['requests_per_minute']),float(s['tokens_per_minute']))
    interval=float(s.get('progress_every_seconds',60)); cooldown=float(s.get('rate_limit_cooldown_seconds',15))
    if not all(math.isfinite(x) and x>=0 for x in (interval,cooldown)): raise ValueError('Invalid logging or cooldown settings')
    def progress():
        logging.info('Progress: succeeded=%d failed=%d pending=%d in_flight=%d cached=%d api_calls=%d 429=%d validation_errors=%d elapsed=%.1fs',stats['new_success'],stats['failed'],pending-stats['new_success']-stats['failed'],active,len(completed),stats['api_calls'],stats['rate_limit_errors'],stats['validation_errors'],time.monotonic()-started)
    async def heartbeat():
        while True:
            await asyncio.sleep(interval); progress()
    # Check token budgets before any network traffic.
    for _,req in read_jsonl(path(c,stage+'_requests.jsonl')):
        payload,meta=unpack(req,url,stage)
        if meta['request_id'] not in completed and count(payload)>limiter.tpm: raise ValueError('One request exceeds tokens_per_minute; no requests sent')
    key=api_key(s); auth=s.get('auth','api-key')
    if auth not in ('api-key','bearer'): raise ValueError('auth must be api-key or bearer')
    headers={'api-key':key} if auth=='api-key' else {'Authorization':'Bearer '+key}
    timeout=aiohttp.ClientTimeout(total=float(s.get('timeout_seconds',180)))
    queue=asyncio.Queue(maxsize=concurrency*2); lock=asyncio.Lock(); out.parent.mkdir(parents=True,exist_ok=True)
    with out.open('a',encoding='utf-8',newline='\n') as ledger:
        async with aiohttp.ClientSession(timeout=timeout,connector=aiohttp.TCPConnector(limit=concurrency)) as session:
            async def worker():
                nonlocal active
                while True:
                    item=await queue.get()
                    try:
                        if item is None: return
                        payload,meta=item; error='unknown'; response=None; ok=False; status=None; history=[]; tag=meta['request_id'][:12]; tokens=count(payload)
                        for attempt in range(1,attempts+1):
                            await limiter.acquire(tokens); stats['api_calls']+=1; retry=True; delay=0; status=None
                            active+=1; stats['peak_in_flight']=max(stats['peak_in_flight'],active)
                            logging.info('Starting request %s input_line=%s attempt=%d/%d in_flight=%d',tag,meta['input_line_no'],attempt,attempts,active)
                            try:
                                async with session.post(url,headers=headers,json=payload,allow_redirects=False) as r:
                                    status=r.status
                                    if 200<=status<300:
                                        try: response=await r.json(content_type=None)
                                        except (ValueError,UnicodeError): error='Invalid HTTP JSON'; stats['validation_errors']+=1
                                        else:
                                            usage=response.get('usage',{}) if isinstance(response,dict) else {}
                                            if isinstance(usage,dict) and usage:
                                                stats['usage_responses']+=1
                                                for field in ('prompt_tokens','completion_tokens','total_tokens'):
                                                    val=usage.get(field)
                                                    if type(val) is int and val>=0: stats[field]+=val
                                            try: validate_response(payload,response,stage)
                                            except ValueError as e: error=str(e); stats['validation_errors']+=1
                                            else: ok=True
                                    else:
                                        error=f'HTTP {status}'; retry=status in (408,409,429) or 500<=status<=599
                                        stats['http_errors']+=1; delay=retry_after(r.headers)
                                        if status==429:
                                            stats['rate_limit_errors']+=1; delay=max(delay,cooldown); limiter.cool_down(delay)
                                            logging.warning('Global cooldown %.1fs after HTTP 429',delay)
                                        try:
                                            body=await r.json(content_type=None); code=body.get('error',{}).get('code')
                                            if isinstance(code,str) and code in {'RateLimitReached','TooManyRequests','DeploymentNotFound','InvalidRequest','BadRequest','Unauthorized','Forbidden','content_filter','invalid_request_error','UnsupportedParameter','OperationNotSupported'}: error+=' '+code
                                        except (ValueError,TypeError,AttributeError): pass
                            except (aiohttp.ClientError,asyncio.TimeoutError) as e:
                                error=type(e).__name__; stats['network_errors']+=1
                            finally: active-=1
                            if ok:
                                logging.info('Request %s validated (HTTP %s)',tag,status); break
                            history.append({'attempt':attempt,'http_status':status,'error':error})
                            logging.warning('Request %s failed attempt=%d HTTP=%s reason=%s retryable=%s',tag,attempt,status,error,retry)
                            if not retry: break
                            if attempt<attempts:
                                wait=max(delay,min(30,2**(attempt-1))+random.random()/2)
                                logging.info('Retrying request %s in %.2fs',tag,wait); await asyncio.sleep(wait)
                        diag={'status':'success' if ok else 'failed','attempts':attempt,'http_status':status,'attempt_errors':history}
                        if not ok: diag['error']=error
                        rec=[payload,response if ok else {'error':error},meta,diag]
                        async with lock:
                            ledger.write(canonical(rec)+'\n'); ledger.flush(); stats['new_success' if ok else 'failed']+=1
                            done=stats['new_success']+stats['failed']
                            if done%max(1,int(s.get('progress_every',100)))==0: progress()
                    finally: queue.task_done()
            async def producer():
                for _,req in read_jsonl(path(c,stage+'_requests.jsonl')):
                    payload,meta=unpack(req,url,stage)
                    if meta['request_id'] not in completed: await queue.put((payload,meta))
                for _ in range(concurrency): await queue.put(None)
            monitor=asyncio.create_task(heartbeat()) if interval else None
            try:
                async with asyncio.TaskGroup() as group:
                    for _ in range(concurrency): group.create_task(worker())
                    group.create_task(producer())
            finally:
                if monitor:
                    monitor.cancel(); await asyncio.gather(monitor,return_exceptions=True)
    validated={rec[2]['request_id'] for rec in valid_records(c,stage,idx)}
    failure_audit(c,stage,idx,validated)
    elapsed=round(time.monotonic()-started,2)
    stats.update(validated_total=len(validated),unresolved=len(idx)-len(validated),elapsed_seconds=elapsed,requests_per_second=round(stats['new_success']/max(elapsed,.001),3))
    progress(); logging.info('Job finished validated=%d/%d unresolved=%d peak_in_flight=%d elapsed=%.2fs',len(validated),len(idx),stats['unresolved'],stats['peak_in_flight'],elapsed)
    write_summary(c,stage+'_processing',stats)
    if stats['unresolved']: raise SystemExit(2)


def main():
    p=cli(__doc__); p.add_argument('--stage',required=True,choices=['detect','extract']); a=p.parse_args(); c=load_config(a.config)
    # Exclusive per-stage run lock. If killed, verify no process remains before removing stale lock.
    lock=path(c,a.stage+'.lock'); fd=os.open(lock,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
    try:
        with os.fdopen(fd,'w') as f: f.write(str(os.getpid())+'\n')
        logging.basicConfig(level=logging.INFO,format="%(asctime)s %(levelname)s: %(message)s",handlers=[logging.StreamHandler(),logging.FileHandler(path(c,a.stage+"_processing.log"),encoding="utf-8")])
        # SDK diagnostics may include infrastructure details; keep routine logs focused on our own sanitized messages.
        logging.getLogger("azure").setLevel(logging.ERROR)
        asyncio.run(run(c,a.stage))
    finally: lock.unlink(missing_ok=True)
if __name__=='__main__': main()
