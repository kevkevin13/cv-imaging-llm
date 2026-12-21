#!/usr/bin/env python3
"""Bounded asynchronous API processing with validated, identity-based resume."""
import asyncio
import random
import time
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
        if rpm<1 or tpm<1: raise ValueError('Rate limits must be >=1')
        self.rpm=rpm; self.tpm=tpm; self.r=1.; self.t=tpm; self.last=time.monotonic(); self.lock=asyncio.Lock()
    async def acquire(self,tokens):
        if tokens>self.tpm: raise ValueError('One request exceeds configured tokens_per_minute; increase quota setting or adjust validated configuration')
        async with self.lock:
            while True:
                now=time.monotonic(); dt=now-self.last; self.last=now
                self.r=min(1.,self.r+dt*self.rpm/60); self.t=min(self.tpm,self.t+dt*self.tpm/60)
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


async def run(c,stage):
    s=c[stage]; url=s['request_url']; u=urlsplit(url)
    if not (u.scheme=='https' and u.hostname) and not (s.get('allow_local_mock',False) and u.scheme=='http' and u.hostname in ('127.0.0.1','localhost')): raise ValueError('Use an institutionally approved HTTPS endpoint')
    if u.username or u.password: raise ValueError('Do not embed credentials in endpoint URL')
    idx=request_index(c,stage); out=path(c,stage+'_results.jsonl'); repair_tail(out)
    completed={rec[2]['request_id'] for rec in valid_records(c,stage,idx)}
    stats=Counter(total_requests=len(idx),previously_completed=len(completed),new_success=0,failed=0,api_calls=0)
    started=time.monotonic(); pending=len(idx)-len(completed)
    if not pending:
        stats.update(validated_total=len(completed),unresolved=0); write_summary(c,stage+'_processing',stats); return
    concurrency=int(s.get('concurrency',4)); attempts=int(s.get('max_attempts',5))
    if min(concurrency,attempts)<1: raise ValueError('Invalid concurrency or max_attempts')
    count=token_counter(s,c); limiter=RateLimiter(float(s['requests_per_minute']),float(s['tokens_per_minute']))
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
                while True:
                    item=await queue.get()
                    try:
                        if item is None: return
                        payload,meta=item; error='unknown'; response=None; ok=False; status=None
                        for attempt in range(1,attempts+1):
                            await limiter.acquire(count(payload)); stats['api_calls']+=1; retry=True; delay=0
                            try:
                                async with session.post(url,headers=headers,json=payload,allow_redirects=False) as r:
                                    status=r.status
                                    if 200<=status<300:
                                        response=await r.json(content_type=None); validate_response(payload,response,stage); ok=True; break
                                    error=f'HTTP {status}'; retry=status in (408,409,429) or 500<=status<=599
                                    try: delay=min(120.,max(0.,float(r.headers.get('Retry-After',0))))
                                    except ValueError: pass
                            except (aiohttp.ClientError,asyncio.TimeoutError,ValueError,TypeError) as e:
                                error=type(e).__name__ # No clinical text or response bodies in errors/logs.
                            if not retry: break
                            if attempt<attempts: await asyncio.sleep(max(delay,min(30,2**(attempt-1))+random.random()/2))
                        diag={'status':'success' if ok else 'failed','attempts':attempt,'http_status':status}
                        if not ok: diag['error']=error
                        rec=[payload,response if ok else {'error':error},meta,diag]
                        async with lock:
                            ledger.write(canonical(rec)+'\n'); ledger.flush(); stats['new_success' if ok else 'failed']+=1
                            done=stats['new_success']+stats['failed']
                            if done%max(1,int(s.get('progress_every',100)))==0: print(f'{stage}: {done}/{pending} processed',flush=True)
                    finally: queue.task_done()
            async def producer():
                for _,req in read_jsonl(path(c,stage+'_requests.jsonl')):
                    payload,meta=unpack(req,url,stage)
                    if meta['request_id'] not in completed: await queue.put((payload,meta))
                for _ in range(concurrency): await queue.put(None)
            async with asyncio.TaskGroup() as group:
                for _ in range(concurrency): group.create_task(worker())
                group.create_task(producer())
    stats.update(validated_total=len(completed)+stats['new_success'],unresolved=stats['failed'],elapsed_seconds=round(time.monotonic()-started,2))
    write_summary(c,stage+'_processing',stats)
    if stats['unresolved']: raise SystemExit(2)


def main():
    p=cli(__doc__); p.add_argument('--stage',required=True,choices=['detect','extract']); a=p.parse_args(); c=load_config(a.config)
    # Exclusive per-stage run lock. If killed, verify no process remains before removing stale lock.
    lock=path(c,a.stage+'.lock'); fd=os.open(lock,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
    try:
        with os.fdopen(fd,'w') as f: f.write(str(os.getpid())+'\n')
        asyncio.run(run(c,a.stage))
    finally: lock.unlink(missing_ok=True)
if __name__=='__main__': main()
