"""Shared configuration, immutable run files, request identity and validation."""
import argparse
import hashlib
import json
import os
import tempfile
from collections import Counter
from pathlib import Path
from functools import lru_cache
from urllib.parse import urlsplit
import yaml
from jsonschema import Draft202012Validator


def cli(description):
    p=argparse.ArgumentParser(description=description)
    p.add_argument('--config',default='config.yaml',help='Path to YAML configuration')
    return p


def load_config(filename):
    f=Path(filename).resolve(); c=yaml.safe_load(f.read_text(encoding='utf-8'))
    c['base']=f.parent; c['work_dir']=(f.parent/c['work_dir']).resolve()
    c['work_dir'].mkdir(parents=True,exist_ok=True)
    for stage in ('detect','extract'):
        s=c[stage]
        if int(s['max_chars'])<=0 or int(s['max_completion_tokens'])<=0: raise ValueError('Invalid character or token limits')
    if not 0<=float(c['detect']['confidence_threshold'])<=1: raise ValueError('Invalid confidence threshold')
    return c


def path(c,name): return c['work_dir']/name

def canonical(obj): return json.dumps(obj,sort_keys=True,ensure_ascii=False,separators=(',',':'),allow_nan=False)
def text_hash(text): return hashlib.sha256(text.encode('utf-8')).hexdigest()
def sha1_trimmed(text,n): return hashlib.sha1(text[:n].encode('utf-8')).hexdigest()

def identity(payload,meta,url):
    return text_hash(canonical({'payload':payload,'metadata':{k:v for k,v in meta.items() if k!='request_id'},'endpoint':url}))

def attach_identity(payload,meta,url):
    meta=dict(meta); meta['request_id']=identity(payload,meta,url); return {**payload,'metadata':meta}

def unpack(req,url,stage):
    payload={k:v for k,v in req.items() if k!='metadata'}; meta=req['metadata']
    if meta['stage']!=stage or meta['request_id']!=identity(payload,meta,url): raise ValueError('Request identity or stage mismatch; use the original configuration or a new run directory')
    return payload,meta


def read_jsonl(file):
    with file.open(encoding='utf-8') as f:
        for i,line in enumerate(f,1):
            if not line.strip(): continue
            try: yield i,json.loads(line)
            except (ValueError,TypeError): raise ValueError(f'Invalid JSONL record at line {i} in {file.name}') from None


def file_hash(file):
    h=hashlib.sha256()
    with file.open('rb') as f:
        for chunk in iter(lambda:f.read(1024*1024),b''): h.update(chunk)
    return h.hexdigest()


def write_immutable_jsonl(file,records):
    file.parent.mkdir(parents=True,exist_ok=True)
    fd,tmp=tempfile.mkstemp(prefix='.'+file.name,dir=file.parent); os.close(fd); tmp=Path(tmp)
    try:
        with tmp.open('w',encoding='utf-8',newline='\n') as f:
            for record in records: f.write(canonical(record)+'\n')
        if file.exists():
            if file_hash(file)!=file_hash(tmp): raise ValueError(f'{file.name} already exists with different content; choose a new work_dir')
        else: tmp.replace(file)
    finally: tmp.unlink(missing_ok=True)


def write_summary(c,name,stats):
    stats=dict(stats); out=path(c,name+'_summary.json'); tmp=out.with_suffix('.tmp')
    tmp.write_text(json.dumps(stats,indent=2,sort_keys=True)+'\n',encoding='utf-8'); tmp.replace(out)
    print(json.dumps(stats,sort_keys=True))

@lru_cache(maxsize=16)
def validator(schema_text):
    schema=json.loads(schema_text); Draft202012Validator.check_schema(schema); return Draft202012Validator(schema)


def validate_response(payload,response,stage):
    if not isinstance(response,dict) or 'error' in response: raise ValueError('API error or non-object response')
    try:
        choice=response['choices'][0]; message=choice['message']; finish=choice.get('finish_reason')
    except (KeyError,IndexError,TypeError,AttributeError): raise ValueError('Missing completion') from None
    if finish!='stop':
        raise ValueError('Truncated completion (finish_reason=length)' if finish=='length' else 'Completion did not finish normally')
    if not isinstance(message,dict): raise ValueError('Missing message')
    if message.get('refusal'): raise ValueError('Model refusal')
    try: parsed=json.loads(message['content'],parse_constant=lambda _: (_ for _ in ()).throw(ValueError('Nonfinite JSON')))
    except (KeyError,TypeError,ValueError): raise ValueError('Invalid model JSON') from None
    v=validator(canonical(payload['response_format']['json_schema']['schema']))
    errors=[]
    for e in v.iter_errors(parsed):
        # Only schema paths, never instance values or arbitrary model keys.
        errors.append('/'+'/'.join(map(str,e.absolute_schema_path)))
        if len(errors)>=10: break
    if errors: raise ValueError('Schema validation failed: '+ '; '.join(errors))
    if stage=='detect' and (parsed['is_cath']!=(parsed['label']=='cath') or not 0<=parsed['confidence']<=1): raise ValueError('Inconsistent detection label or confidence')
    return parsed


def request_index(c,stage):
    idx={}; url=c[stage]['request_url']
    for _,req in read_jsonl(path(c,stage+'_requests.jsonl')):
        _,meta=unpack(req,url,stage); rid=meta['request_id']
        if rid in idx: raise ValueError('Duplicate request identity')
        idx[rid]=meta['input_line_no']
    return idx


def valid_records(c,stage,idx):
    file=path(c,stage+'_results.jsonl'); seen=set(); url=c[stage]['request_url']
    if not file.exists(): return
    # An interrupted final write can be malformed; processor repairs the final tail before append.
    for _,rec in read_jsonl(file):
        try:
            payload,response,meta,diag=rec
            rid=meta['request_id']
            if rid not in idx or rid!=identity(payload,meta,url) or meta['stage']!=stage: raise ValueError('Result identity mismatch; do not mix runs')
            if rid in seen: continue
            if diag.get('status')!='success': continue
            validate_response(payload,response,stage)
        except (TypeError,KeyError,IndexError,AttributeError): raise ValueError('Malformed result ledger') from None
        except ValueError as e:
            if str(e).startswith('Result identity'): raise
            continue
        seen.add(rid); yield rec


def complete_results(c,stage):
    idx=request_index(c,stage)
    completed={rec[2]['request_id'] for rec in valid_records(c,stage,idx)}
    if len(completed)!=len(idx): raise RuntimeError(f'{stage}: {len(idx)-len(completed)} unresolved requests; rerun parallel processor before continuing')
    return valid_records(c,stage,idx)
