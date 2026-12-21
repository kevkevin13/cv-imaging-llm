#!/usr/bin/env python3
"""Build detection requests using the original prompt and corrected label enum."""
from common import *

DETECT_SYSTEM_PROMPT = """You are a strict clinical document classifier.

Task: Decide whether the provided text is an invasive coronary angiography / cath lab report.

Return ONLY valid JSON. No markdown. No commentary.

CORE PRINCIPLE (must follow):
- is_cath=true ONLY when there is explicit coronary angiography/PCI evidence.
- Generic cath wording, hemodynamics, or valve procedures are NOT enough.

DECISION ORDER (strict precedence):
0) INCOMPLETE CHECK:
   If the text contains only headers/status (e.g., “Report not finalized”, "Procedure not completed", “Coronary Angiogram”) and NO clinical content (no anatomy/PCI/hemodynamics/lesions), then: label=incomplete, is_cath=false, confidence<=0.6.

1) CORONARY/PCI EVIDENCE CHECK (only way to set is_cath=true):
   is_cath=true ONLY IF at least one of:
   - Coronary anatomy (LM/LAD/LCX/RCA or spelled out) with stenosis/patency/occlusion.
   - Coronary dominance or PDA/TIMI flow statements.
   - PCI terms in coronary context: stent/DES/BMS/balloon/atherectomy/guide catheter/wire.
   If none of the above, is_cath=false.

2) STRUCTURAL OVERRIDE:
   If structural valve procedure is the focus AND no coronary evidence, label=structural_only.
   Structural indicators: TAVR/TAVI, TEER/MitraClip, valve replacement/repair, valvuloplasty,
   valve-in-valve, transseptal LHC, transcatheter valve procedures.
   Treat transseptal left heart catheterization as a structural_only indicator unless there is explicit coronary angiography anatomy (LM/LAD/LCX/RCA) or PCI evidence.
   NOTE: “cardiac catheterization report/cath lab” headers are NOT evidence.

3) RHC-ONLY OVERRIDE:
   If only RHC/hemodynamics/Swan-Ganz/thermodilution are present and NO coronary evidence,
   label=rhc_only, is_cath=false.

4) NON-CATH:
   If none of the above and the report is echo/CT/CMR/nuclear/ECG/device, label=non_cath.

Rules:
1) Use ONLY the report text (ignore metadata/titles/boilerplate).
2) Only return is_cath=true if there is explicit coronary angiography/PCI evidence (see step 1).
3) If uncertain, set is_cath=false and confidence <= 0.6.
4) Prefer false over guessing true.
5) Evidence must be verbatim snippets (<=20 words each).
6) Also return a label (enum) to explain the classification.

Hemodynamics-only terms (do NOT count as cath without coronary evidence):
RA/RV/PA/PCWP/LVEDP, Fick, thermodilution, PVR, Swan-Ganz, valve gradients, aortogram.

Strong non-cath indicators (if present without coronary evidence => NOT cath):
Echo (LVEF, Doppler, RVSP, TTE/TEE, regurgitation), CT/CCTA (CAD-RADS, Agatston),
CMR (LGE, T1/T2), nuclear (SPECT/PET), ECG (PR/QTc), device interrogation.

Labeling (enum):
- "cath": coronary angiography/PCI evidence present (is_cath=true).
- "structural_only": structural/valve focus without coronary evidence (is_cath=false).
- "rhc_only": right-heart cath only without coronary evidence (is_cath=false).
- "incomplete": header/status-only or “report not finalized” with no clinical content (is_cath=false).
- "non_cath": not a cath report (is_cath=false).
- is_cath must be true only when label="cath"; otherwise false.

Output JSON schema (must match exactly):
{
  "is_cath": boolean,
  "confidence": number,
  "label": "cath" | "structural_only" | "rhc_only" | "incomplete" | "non_cath"
}
"""

CATH_REPORT_TYPES_RAW = ['CABG ANGIO COMPLETE',
 'CABG ANGIO LHC',
 'CARDIAC ANGIOGRAPHY',
 'CARDIAC CATH',
 'CARDIAC CATHETERIZATION',
 'CARDIAC CATHETERIZATION (Test:CATH01)',
 'CATH',
 'CATH COMBINED R/L HEART',
 'CATH L HEART',
 'CATH R HEART',
 'CATH W/O LV',
 'COR ANGIO COMP W/IABP',
 'CORONARY ANGIO COMPLETE',
 'CORONARY ANGIO LHC',
 'CORONARY ANGIOPLASTY CINE ADD',
 'CORONARY ANGIOPLASTY CINE PRI',
 'CORONARY ARTERIOGRAM CINE ADD',
 'CORONARY ARTERIOGRAM CINE PRI',
 'CORONARY BYP GRAFT 2 CINE PRI',
 'CORS ONLY - NO LV 93454',
 'CORS \\T\\ CABG ONLY 93455',
 'CORS, LHC, CABG, LV 93459',
 'CORS, LHC, LV 93458',
 'CORS, RHC, CABG, NO LV 93457',
 'CORS, RHC, NO LV 93456',
 'CORS, RLHC, CABG, LV 93461',
 'CORS, RLHC, LV 93460',
 'Cardiac Cath Report',
 'Cardiac Catheterization',
 'Coronary Angiogram',
 'Coronary Angioplasty',
 'Coronary Arteriogram',
 "Coronary Byp Graft A'Gram",
 'LHC, LV, NO CORS 93452',
 'Left Heart Catheterization',
 'PCI',
 'RHC ONLY 93451',
 'RLHC, LV, NO CORS 93453',
 'Right Heart Catheterization',
 'Right/Left Heart Angiogram']

DETECT_RESPONSE_FORMAT = {"type":"json_schema","json_schema":{"name":"cath_detect","schema":{"type":"object","properties":{"is_cath":{"type":"boolean"},"confidence":{"type":"number"},"label":{"type":"string","enum":["cath","structural_only","rhc_only","incomplete","non_cath"]}},"required":["is_cath","confidence","label"],"additionalProperties":False}}}

def main():
    p = cli(__doc__); p.add_argument('--limit',type=int,default=0); a=p.parse_args(); c=load_config(a.config); s=c['detect']
    if a.limit < 0: p.error('--limit must be nonnegative')
    allowed = set(' '.join(x.split()) for x in s.get('report_descriptions', CATH_REPORT_TYPES_RAW))
    if s.get('description_filter',False) and not allowed: raise ValueError('Description allowlist is empty')
    stats=Counter(); max_chars=int(s['max_chars'])
    def requests():
        for line,r in read_jsonl(path(c,'reports.jsonl')):
            stats['input_reports']+=1
            md=r['metadata']; text=r['text']
            if s.get('description_filter',False) and ' '.join(str(md.get('Report_Description','')).split()) not in allowed:
                stats['metadata_excluded']+=1; continue
            if a.limit and stats['queued']>=a.limit:
                stats['limit_excluded']+=1; continue
            rid=r['report_id']; ck=sha1_trimmed(text,max_chars)
            user=f'REPORT_ID: {rid}\nCACHE_KEY: {ck}\n\nREPORT_TEXT:\n"""{text[:max_chars]}"""'
            body={'model':s['model'],'max_completion_tokens':s['max_completion_tokens'],'n':1,'seed':c['seed'],'reasoning_effort':s['reasoning_effort'],'response_format':DETECT_RESPONSE_FORMAT,'messages':[{'role':'system','content':DETECT_SYSTEM_PROMPT},{'role':'user','content':user}]}
            meta={'stage':'detect','report_id':rid,'cache_key':ck,'full_text_sha256':text_hash(text),'source_file':r['source_file'],'Report_Description':md.get('Report_Description',''),'MRN_Type':md.get('MRN_Type',''),'input_line_no':line}
            stats['queued']+=1; yield attach_identity(body,meta,s['request_url'])
    write_immutable_jsonl(path(c,'detect_requests.jsonl'),requests())
    write_summary(c,'detect_queue',stats)
if __name__=='__main__': main()
