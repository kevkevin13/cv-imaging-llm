"""Offline end-to-end test; all API calls use a local mock with synthetic reports."""
import csv, json, os, subprocess, sys, tempfile, threading, time, unittest
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import yaml
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
from common import read_jsonl

def vessel(p,seg=True,location='Prox',not_imaged=False):
    def lesion(x): return {'percent':x,'lesion_descriptors':[],'extrapolated':False}
    v={'morphology':['Not_Stated'],'max_stenosis':p}
    if seg: v['segments']={x:[] if p is None else [lesion(p if x==location else 0)] for x in ['Prox','Mid','Dist','Branch']}
    else: v['stenoses']=[] if p is None else [{**lesion(p),'location_text':''}]
    if not_imaged: v['vessel_level_findings']=['not injected']
    return v

def extraction(rid):
    pci=rid=='SYN005'; normal=rid=='SYN002'; left=None if pci else 0
    v={'LM':vessel(left,False,not_imaged=pci),'LAD':vessel(None if pci else (0 if normal else 80),not_imaged=pci),'LCX':vessel(left,not_imaged=pci),'RCA':vessel(90 if pci else 0,location='Mid'),'RAMUS':vessel(0 if normal else None,False)}
    return {'dominance_overall':'Left' if normal else 'Right','vessels':v,'pci':{'performed':pci,'stent_deployed':pci,'procedures':[{'vessel':'RCA','segment':'Mid','procedure_type':'STENT','type':'DES'}] if pci else []},'isr':{'present':'null','lesions':[]},'reason_for_cath':{'category':'NSTEMI' if pci else 'Stable_CAD'},'procedure_classification':'Dx_plus_IV' if pci else 'Dx_only','planned_pci':False,**{x:0 for x in ['cabg_present','scad_present','vasospasm_present','microvascular_disease_present','chronic_total_occlusion_present']}}

class Handler(BaseHTTPRequestHandler):
    calls=Counter(); fail=True; guard=threading.Lock()
    def log_message(self,*args): pass
    def do_POST(self):
        req=json.loads(self.rfile.read(int(self.headers['Content-Length']))); assert 'metadata' not in req
        rid=req['messages'][1]['content'].splitlines()[0].split(': ',1)[1]; stage=self.path.strip('/')
        with self.guard:
            self.calls[(stage,rid)]+=1; attempt=self.calls[(stage,rid)]
        if stage=='detect' and rid=='SYN001': time.sleep(.2)
        if stage=='detect' and rid=='SYN005' and type(self).fail:
            self.send_response(503); self.end_headers(); return
        if stage=='detect':
            label={'SYN003':'rhc_only','SYN004':'incomplete'}.get(rid,'cath'); parsed={'is_cath':label=='cath','confidence':.5 if label=='incomplete' else .99,'label':label}
            if rid=='SYN002' and attempt==1: parsed['label']='invalid_label'
        else: parsed=extraction(rid)
        response={'choices':[{'finish_reason':'stop','message':{'content':json.dumps(parsed)}}],'usage':{'prompt_tokens':100,'completion_tokens':100,'total_tokens':200}}
        raw=json.dumps(response).encode(); self.send_response(200); self.send_header('Content-Type','application/json'); self.send_header('Content-Length',str(len(raw))); self.end_headers(); self.wfile.write(raw)

class TestPipeline(unittest.TestCase):
    def test_full_workflow_and_resume(self):
        Handler.calls.clear(); Handler.fail=True
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler); thread=threading.Thread(target=server.serve_forever,daemon=True); thread.start()
        try:
            with tempfile.TemporaryDirectory() as temp:
                temp=Path(temp); c=yaml.safe_load((ROOT/'config.example.yaml').read_text()); c['work_dir']=str(temp/'run'); c['input']['path']=str(ROOT/'examples/synthetic_reports.csv')
                for stage in ('detect','extract'):
                    c[stage].update(request_url=f'http://127.0.0.1:{server.server_port}/{stage}',allow_local_mock=True,requests_per_minute=60000,tokens_per_minute=10000000,max_attempts=1)
                config=temp/'config.yaml'; config.write_text(yaml.safe_dump(c)); env={**os.environ,'CATH_API_KEY':'mock-only'}
                def call(script,*args,ok=True):
                    r=subprocess.run([sys.executable,str(ROOT/'scripts'/script),'--config',str(config),*args],env=env,capture_output=True,text=True)
                    if ok: self.assertEqual(r.returncode,0,r.stdout+r.stderr)
                    else: self.assertNotEqual(r.returncode,0,r.stdout+r.stderr)
                call('01_prepare_reports.py'); call('02_build_detect_requests.py'); call('04_parallel_processor.py','--stage','detect',ok=False); call('03_build_extract_requests.py',ok=False)
                ledger=temp/'run/detect_results.jsonl'; first=[r for _,r in read_jsonl(ledger)]; self.assertNotEqual(first[0][2]['report_id'],'SYN001')
                with ledger.open('a') as f: f.write('{"partial":')
                Handler.fail=False; call('04_parallel_processor.py','--stage','detect')
                self.assertEqual(Handler.calls[('detect','SYN002')],2); self.assertEqual(Handler.calls[('detect','SYN005')],2)
                for rid in ('SYN001','SYN003','SYN004'): self.assertEqual(Handler.calls[('detect',rid)],1)
                call('04_parallel_processor.py','--stage','detect'); self.assertEqual(sum(Handler.calls.values()),7)
                call('03_build_extract_requests.py'); call('04_parallel_processor.py','--stage','extract'); call('05_build_cath_table.py')
                with (temp/'run/cath_table.csv').open(newline='') as f: rows={r['Report_ID']:r for r in csv.DictReader(f)}
                self.assertEqual(set(rows),{'SYN001','SYN002','SYN005'}); self.assertEqual(rows['SYN001']['proxLADperc'],'80'); self.assertEqual(rows['SYN002']['LMperc'],'0'); self.assertEqual(rows['SYN005']['LMperc'],''); self.assertEqual(rows['SYN005']['PCI'],'True'); self.assertEqual(rows['SYN005']['Date_of_Cath'],'2025-01-05')
                before=sum(Handler.calls.values()); call('04_parallel_processor.py','--stage','extract'); self.assertEqual(sum(Handler.calls.values()),before)
                reports=temp/'run/reports.jsonl'; recs=[r for _,r in read_jsonl(reports)]; recs[0]['text']+=' Changed.'; reports.write_text(''.join(json.dumps(r)+'\n' for r in recs)); call('03_build_extract_requests.py',ok=False)
                c['work_dir']=str(temp/'rpdr'); c['input'].update(format='rpdr',path=str(ROOT/'examples/synthetic_rpdr.txt')); config.write_text(yaml.safe_dump(c)); call('01_prepare_reports.py')
                rpdr=[r for _,r in read_jsonl(temp/'rpdr/reports.jsonl')]; self.assertEqual(len(rpdr),2); self.assertEqual(rpdr[0]['metadata']['Report_Number'],'SYN001'); self.assertTrue(rpdr[0]['text'].startswith('Indication: stable angina.\n'))
        finally: server.shutdown(); server.server_close(); thread.join()

if __name__=='__main__': unittest.main()
