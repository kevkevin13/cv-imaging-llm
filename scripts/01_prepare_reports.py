#!/usr/bin/env python3
"""Normalize CSV or RPDR pipe-delimited TXT to one report per JSONL line."""
import csv
import re
from common import *

META_FIELDS=['EMPI','EPIC_PMRN','MRN_Type','MRN','Report_Number','Report_Date_Time','Report_Description','Report_Status','Report_Type','Report_Text']
CSV_DEFAULT={'report_id':'report_id','text':'report_text','EMPI':'patient_id','MRN_Type':'hospital','Report_Date_Time':'report_date','Report_Description':'report_description','MRN':'mrn','EPIC_PMRN':'epic_pmrn'}


def csv_records(file,mapping):
    with file.open(encoding='utf-8-sig',newline='') as f:
        reader=csv.DictReader(f)
        for key in ('report_id','text'):
            if mapping[key] not in (reader.fieldnames or []): raise ValueError(f'Missing required column: {mapping[key]}')
        for i,row in enumerate(reader,2):
            rid=(row.get(mapping['report_id']) or '').strip(); text=(row.get(mapping['text']) or '').strip()
            md={k:row.get(v) or '' for k,v in mapping.items() if k not in ('report_id','text')}
            yield {'report_id':rid,'source_file':file.name,'metadata':md,'text':text}


def rpdr_records(file):
    md=None; body=[]
    def record():
        text='\n'.join(body).strip()
        if md is None: return None
        rid=md.get('Report_Number') or file.stem+'__'+sha1_trimmed(text,2000)[:12]
        return {'report_id':rid,'source_file':file.name,'metadata':{k:v for k,v in md.items() if k!='Report_Text'},'text':text}
    with file.open(encoding='utf-8-sig',errors='strict') as f:
        for raw in f:
            line=raw.rstrip('\r\n'); parts=line.split('|',9)
            # Do not mistake body tables for headers: require a report number and recognizable date.
            is_header=len(parts)==10 and bool(parts[4].strip()) and bool(re.match(r'^\s*(?:\d{1,2}/\d{1,2}/\d{4}|\d{4}-\d{2}-\d{2})(?:\s|T|$)',parts[5]))
            if line.strip()=='[report_end]' or is_header:
                previous=record()
                if previous is not None: yield previous
                md=None; body=[]
                if is_header:
                    md=dict(zip(META_FIELDS,(x.strip() for x in parts))); body=[md['Report_Text']]
            elif md is not None: body.append(line)
            elif line.strip() and not (parts[0].strip().lower()=='empi' and len(parts)==10):
                # Fail rather than silently lose an unfamiliar export format.
                raise ValueError(f'Unexpected text outside RPDR report header in {file.name}')
    previous=record()
    if previous is not None: yield previous


def main():
    p=cli(__doc__); a=p.parse_args(); c=load_config(a.config); cfg=c['input']; source=(c['base']/cfg['path']).resolve(); fmt=cfg['format']; stats=Counter()
    if fmt=='csv':
        if not source.is_file(): raise FileNotFoundError('CSV input not found')
        raw=csv_records(source,{**CSV_DEFAULT,**cfg.get('columns',{})})
    elif fmt=='rpdr':
        files=sorted(source.glob('*.txt')) if source.is_dir() else [source]
        if not files or not all(x.is_file() for x in files): raise FileNotFoundError('No RPDR TXT inputs')
        raw=(r for f in files for r in rpdr_records(f))
    else: raise ValueError('input.format must be csv or rpdr')
    def records():
        for r in raw:
            stats['input_records']+=1
            if not r['report_id'] or not r['text'].strip(): stats['excluded_empty_id_or_text']+=1; continue
            stats['written']+=1; yield r
        if not stats['written']: raise ValueError('No nonempty reports found')
    write_immutable_jsonl(path(c,'reports.jsonl'),records()); write_summary(c,'prepare',stats)
if __name__=='__main__': main()
