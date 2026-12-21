"""Compare all 64 columns with a frozen output of the original registry builder."""
import csv, json, ast, subprocess, sys, tempfile, unittest
from pathlib import Path
import yaml
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
from common import attach_identity, unpack, validate_response

class TestRegistryCompatibility(unittest.TestCase):
    def test_legacy_registry_equivalence(self):
        tree=ast.parse((ROOT/'scripts/03_build_extract_requests.py').read_text(encoding='utf-8'))
        fmt=next(ast.literal_eval(n.value) for n in tree.body if isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='EXTRACT_RESPONSE_FORMAT' for t in n.targets))
        fixtures=json.loads((ROOT/'tests/legacy_fixture.json').read_text(encoding='utf-8'))
        with tempfile.TemporaryDirectory() as d:
            d=Path(d); c=yaml.safe_load((ROOT/'config.example.yaml').read_text()); c['work_dir']='run'; (d/'run').mkdir(); cfg=d/'config.yaml'; cfg.write_text(yaml.safe_dump(c)); url=c['extract']['request_url']; requests=[]; results=[]
            for f in fixtures:
                payload={'response_format':fmt}; req=attach_identity(payload,f['metadata'],url); payload,meta=unpack(req,url,'extract'); response={'choices':[{'finish_reason':'stop','message':{'content':json.dumps(f['extraction'])}}]}; validate_response(payload,response,'extract'); requests.append(req); results.append([payload,response,meta,{'status':'success'}])
            # Deliberately reverse completion order: the new exporter restores input order.
            for name,records in [('extract_requests.jsonl',requests),('extract_results.jsonl',list(reversed(results)))]:
                (d/'run'/name).write_text(''.join(json.dumps(r)+'\n' for r in records),encoding='utf-8')
            p=subprocess.run([sys.executable,str(ROOT/'scripts/05_build_cath_table.py'),'--config',str(cfg)],capture_output=True,text=True); self.assertEqual(p.returncode,0,p.stdout+p.stderr)
            with (ROOT/'tests/legacy_expected.csv').open(newline='',encoding='utf-8') as f: expected=list(csv.reader(f))
            with (d/'run/cath_table.csv').open(newline='',encoding='utf-8') as f: actual=list(csv.reader(f))
            self.assertEqual(len(expected[0]),64); self.assertEqual(actual,expected)
            self.assertEqual(len(actual)-1,4)
            # The original flat format deliberately omits separate balloon metrics.
            self.assertNotIn('balloon_diameter_mm',actual[0])

if __name__=='__main__': unittest.main()
