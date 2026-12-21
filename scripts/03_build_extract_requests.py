#!/usr/bin/env python3
"""Build phenotype extraction requests from validated detection responses."""
from common import *

EXTRACT_SYSTEM_PROMPT = """Task: Extract structured coronary angiography phenotypes from cath reports. Use explicit text only. No inference. Follow PRIMARY→SECONDARY hierarchy. Output JSON only per provided schema, minified (single line, no commentary).

SECTION RULES:
Use PRIMARY first (1) summary/impression with stenosis; else (2) explicit global normal statement (if not contradicted); else (3) dedicated coronary findings/anatomy; else (4) smallest stenosis span. SECONDARY fills missing only; never overrides PRIMARY. “Never mentioned” = not in PRIMARY or SECONDARY.

0 vs NULL:
- A specific vessel is explicitly “not visualized/not injected/not assessed” (incl variants) → leave that vessel NULL and store the phrase in vessels.<V>.vessel_level_findings.
- If “selective angiography” is stated → do not assume all vessels were visualized; any vessel not explicitly described remains NULL (no stored phrase unless explicitly stated).
- Explicit vessel angiographically normal/patent/no disease (incl no-significant/no-obstructive) → all its segments = 0%. LM/RAMUS → stenoses=[{percent:0,location_text:"",lesion_descriptors:[],extrapolated:true}].
- “Left coronary system normal” → LM/LAD/LCX = 0%.
- “RCA normal” → RCA = 0%.
- Global statements such as “normal coronaries”, “normal epicardial arteries”, “no significant coronary disease”, or “no obstructive epicardial disease” → ALL vessels = 0%.
- If LAD and/or LCX described but LM never mentioned anywhere in PRIMARY+SECONDARY → LM=0% (extrapolated=true).
- A vessel is visualized only if explicitly described at vessel or segment/branch level, or covered by a global coronary statement. Unmentioned vessels remain NULL. Absence of mention ≠ normal.
- If LAD/LCX/RCA is visualized and any segment has a finding, set any other segments of that same vessel with no extracted lesions to 0% (add 0% lesion object).

VESSELS:
LM,LAD,LCX,RCA,RAMUS. LAD/LCX/RCA segments: Prox,Mid,Dist (incl AV groove for LCX),Branch. LM/RAMUS use stenoses[] only.
Branch mapping: LAD D1-D3,diagonal,septal,SP,lateral diagonal→Branch; LCX OM1-3,LPL,OMB,marginal→Branch; RCA acute marginal,AM,RPL/RPDA/PDA/RPAV (PDA only if dominance Right/Codominant). Branch % maps to parent vessel with segment="Branch".
Ostial without branch name→Prox. Lesion spanning segments→duplicate in each named segment. Multiple lesions per segment allowed. “Mid/proximal/distal vessel” within vessel section→map accordingly.

STENOSIS:
Percent 0–100 integer. Range→midpoint rounded. <10%→10. Occluded/CTO→100 unless % given. Qualitative+%→use higher. max_stenosis=highest lesion percent per vessel.
Qualitative→numeric only if no %:
Non-LM: minimal/minor/insignificant/trivial/(luminal) irregularit*/plaqu*→5; mild→25; moderate→50; severe→75.
LM: minimal→5; moderate→40; severe→75.
Vessel-level qualitative-only (e.g., “RCA mild diffuse disease”) → convert via qualitative mapping (extrapolated=true) and apply ONLY to otherwise-empty segments; never override explicit segment values; add lesion_descriptors:["Diffuse"] if stated.
Copy ≤12 words of any vessel-level normal/disease statement into vessels.<V>.vessel_level_findings.
LAD/LCX/RCA segments may be empty ONLY if the vessel is NULL; otherwise represent normal as 0% per zeroing rules.

extrapolated: explicit %/range/<x%→false; qualitative-derived→true.

MORPHOLOGY:
Vessel structure only (size/length/caliber/tortuosity/ectasia/aneurysm/branching/calcified if structural). If none→["Not_Stated"]. Words describing the lesion(s) are not morphology.

LESION_DESCRIPTORS:
Lesion-only modifiers (e.g., calcified, focal/diffuse, eccentric, tubular/smooth, thrombus/ulcerated) attach only to the lesion they modify.

DOMINANCE:
Right if PDA from RCA or “right dominant”; Left if PDA from LCX or “left dominant”; Codominant if both or explicit “codominant/mixed”; else null. Dominance stated in the summary section overrides other sections.

PCI:
pci.performed and pci.stent_deployed are always true/false.
pci.performed=true only if therapeutic coronary intervention (stent/PTCA/POBA/cutting or scoring balloon/atherectomy/laser/brachytherapy/IVL/DCB). IVUS/OCT/FFR alone ≠ PCI. Prior PCI history ≠ performed=true.
stent_deployed=true only if stent placed in this report.
Extract explicit PCI details only; do not infer DES/BMS from brand. procedure_classification ∈ {Dx_only,Dx_plus_IV,IV_only,Aborted}.
planned_pci=true ONLY if the report explicitly frames THIS encounter as intended for PCI (e.g., “staged/planned PCI”,“scheduled for PCI”,“here for PCI”,“for PCI today/this visit”,“brought/taken to cath lab for PCI/intervention”); otherwise planned_pci=false (including future recommendations, prior history, or ambiguous plan language).

ISR (prior stent only; any section):
prior_stent = coronary “stent/stented/in-stent/ISR” mention.
If none → present=“null”.
If prior_stent AND (“ISR/restenosis/in-stent stenosis/occlusion/thrombus/edge restenosis” OR “stented segment X% stenosis/narrowing”) → present=“true”.
Else (incl “patent/no ISR” or no ISR comment) → present=“false”.
Populate lesions only if TRUE and copy into vessel segments. PCI performed today ≠ imply prior stent.

SPECIAL FLAGS (explicit only, ignore recommendations/future plans):
Binary flags (cabg_present/scad_present/vasospasm_present/microvascular_disease_present/chronic_total_occlusion_present) MUST be integers 0 or 1; never null/missing.
cabg_present=1 if prior CABG history or graft anatomy described (graft/SVG/LIMA/RIMA or s/p/prior CABG); recommendation-only “CABG”=0.
scad_present=1 if explicit: “SCAD”, “spontaneous coronary artery dissection”, or “coronary dissection” clearly described as spontaneous (not iatrogenic/catheter-induced).
vasospasm_present=1 if explicit: “coronary spasm”, “vasospasm”, “spasm relieved with nitroglycerin”, “dynamic spasm”, incl catheter-induced; do NOT infer from transient narrowing unless called spasm. Radial/access spasm ≠ coronary → 0.
microvascular_disease_present=1 only if explicit “microvascular disease/dysfunction”, “INOCA due to microvascular dysfunction”, or “small vessel disease” referring to coronary microvasculature; do not infer from normal epicardial coronaries.
chronic_total_occlusion_present=1 if any vessel explicitly described as chronic total occlusion/CTO/chronically occluded; acute occlusion ≠ CTO; independent of %.

REASON_FOR_CATH (use ONLY Indication / HPI / Presentation / Reason for Procedure / Pre-Procedure Diagnosis; ignore findings/conclusion/final dx):
Return {category}.
Priority: STEMI > NSTEMI > Unstable_Angina > Stable_CAD > Pulmo_HTN > OHT > HF > Cardiac_Preop > Noncardiac_Preop > Other.
NSTEMI includes NQWMI. Troponin alone ≠ NSTEMI/STEMI unless MI/ACS stated.
Unstable_Angina: explicit unstable angina, UAP, crescendo/rest angina.
Stable_CAD: stable/exertional angina, abnormal stress test, ischemia on imaging, CAD on CTA/CCTA, or chest pain without ACS language.
Pulmo_HTN if explicit pulmonary hypertension or CTEPH evaluation.
HF: heart failure/cardiomyopathy evaluation or reduced EF assessment, not ACS-driven.
OHT: transplant surveillance or transplant vasculopathy evaluation.
Cardiac_Preop: explicit preop/clearance/prior-to cardiac surgery/procedure (TAVR/AVR/MVR/CABG etc). Valve disease alone ≠ Cardiac_Preop.
Noncardiac_Preop: clearance before non-cardiac surgery.
Other: explicit indication present but none of the above (e.g., structural/valve eval without pre-op terms, arrhythmia-only, syncope w/o ischemia, isolated hemodynamics).
If NO explicit indication/reason/HPI/presentation/pre-procedure diagnosis text exists → category=“null”.
"""

EXTRACT_RESPONSE_FORMAT = {'type': 'json_schema',
 'json_schema': {'name': 'cath_extraction',
                 'schema': {'type': 'object',
                            'additionalProperties': False,
                            'required': ['dominance_overall',
                                         'vessels',
                                         'pci',
                                         'isr',
                                         'reason_for_cath',
                                         'procedure_classification',
                                         'planned_pci',
                                         'cabg_present',
                                         'scad_present',
                                         'vasospasm_present',
                                         'microvascular_disease_present',
                                         'chronic_total_occlusion_present'],
                            'properties': {'dominance_overall': {'type': 'string',
                                                                 'enum': ['Right',
                                                                          'Left',
                                                                          'Codominant',
                                                                          'null']},
                                           'vessels': {'type': 'object',
                                                       'additionalProperties': False,
                                                       'required': ['LM', 'LAD', 'LCX', 'RCA', 'RAMUS'],
                                                       'properties': {'LM': {'$ref': '#/$defs/lm_vessel'},
                                                                      'LAD': {'$ref': '#/$defs/segmented_vessel'},
                                                                      'LCX': {'$ref': '#/$defs/segmented_vessel'},
                                                                      'RCA': {'$ref': '#/$defs/segmented_vessel'},
                                                                      'RAMUS': {'$ref': '#/$defs/ramus_vessel'}}},
                                           'pci': {'$ref': '#/$defs/pci_object'},
                                           'isr': {'$ref': '#/$defs/isr_object'},
                                           'reason_for_cath': {'$ref': '#/$defs/reason_for_cath_object'},
                                           'procedure_classification': {'type': 'string',
                                                                        'enum': ['Dx_only',
                                                                                 'Dx_plus_IV',
                                                                                 'IV_only',
                                                                                 'Aborted']},
                                           'planned_pci': {'type': 'boolean'},
                                           'cabg_present': {'type': 'integer', 'enum': [0, 1]},
                                           'scad_present': {'type': 'integer', 'enum': [0, 1]},
                                           'vasospasm_present': {'type': 'integer', 'enum': [0, 1]},
                                           'microvascular_disease_present': {'type': 'integer',
                                                                             'enum': [0, 1]},
                                           'chronic_total_occlusion_present': {'type': 'integer',
                                                                               'enum': [0, 1]}},
                            '$defs': {'morphology_term': {'type': 'string', 'minLength': 1, 'maxLength': 64},
                                      'lesion_descriptor_term': {'type': 'string',
                                                                 'minLength': 1,
                                                                 'maxLength': 64},
                                      'segment_lesion': {'type': 'object',
                                                         'additionalProperties': False,
                                                         'required': ['percent',
                                                                      'lesion_descriptors',
                                                                      'extrapolated'],
                                                         'properties': {'percent': {'type': 'integer',
                                                                                    'minimum': 0,
                                                                                    'maximum': 100},
                                                                        'lesion_descriptors': {'type': 'array',
                                                                                               'items': {'$ref': '#/$defs/lesion_descriptor_term'},
                                                                                               'uniqueItems': True,
                                                                                               'maxItems': 8},
                                                                        'location_text': {'type': 'string',
                                                                                          'maxLength': 80},
                                                                        'extrapolated': {'type': 'boolean'}}},
                                      'segment_lesion_map': {'type': 'object',
                                                             'additionalProperties': False,
                                                             'required': ['Prox', 'Mid', 'Dist', 'Branch'],
                                                             'properties': {'Prox': {'type': 'array',
                                                                                     'items': {'$ref': '#/$defs/segment_lesion'}},
                                                                            'Mid': {'type': 'array',
                                                                                    'items': {'$ref': '#/$defs/segment_lesion'}},
                                                                            'Dist': {'type': 'array',
                                                                                     'items': {'$ref': '#/$defs/segment_lesion'}},
                                                                            'Branch': {'type': 'array',
                                                                                       'items': {'$ref': '#/$defs/segment_lesion'}}}},
                                      'segmented_vessel': {'type': 'object',
                                                           'additionalProperties': False,
                                                           'required': ['morphology',
                                                                        'max_stenosis',
                                                                        'segments'],
                                                           'properties': {'morphology': {'type': 'array',
                                                                                         'items': {'$ref': '#/$defs/morphology_term'},
                                                                                         'uniqueItems': True,
                                                                                         'minItems': 1},
                                                                          'max_stenosis': {'type': ['integer',
                                                                                                    'null'],
                                                                                           'minimum': 0,
                                                                                           'maximum': 100},
                                                                          'segments': {'$ref': '#/$defs/segment_lesion_map'},
                                                                          'vessel_level_findings': {'type': 'array',
                                                                                                    'items': {'type': 'string',
                                                                                                              'minLength': 1,
                                                                                                              'maxLength': 160},
                                                                                                    'maxItems': 8}}},
                                      'unsegmented_lesion': {'type': 'object',
                                                             'additionalProperties': False,
                                                             'required': ['percent',
                                                                          'location_text',
                                                                          'lesion_descriptors',
                                                                          'extrapolated'],
                                                             'properties': {'percent': {'type': 'integer',
                                                                                        'minimum': 0,
                                                                                        'maximum': 100},
                                                                            'location_text': {'type': 'string',
                                                                                              'maxLength': 80},
                                                                            'lesion_descriptors': {'type': 'array',
                                                                                                   'items': {'$ref': '#/$defs/lesion_descriptor_term'},
                                                                                                   'uniqueItems': True,
                                                                                                   'maxItems': 8},
                                                                            'extrapolated': {'type': 'boolean'}}},
                                      'lm_vessel': {'type': 'object',
                                                    'additionalProperties': False,
                                                    'required': ['morphology', 'max_stenosis', 'stenoses'],
                                                    'properties': {'morphology': {'type': 'array',
                                                                                  'items': {'$ref': '#/$defs/morphology_term'},
                                                                                  'uniqueItems': True,
                                                                                  'minItems': 1},
                                                                   'max_stenosis': {'type': ['integer',
                                                                                             'null'],
                                                                                    'minimum': 0,
                                                                                    'maximum': 100},
                                                                   'stenoses': {'type': 'array',
                                                                                'items': {'$ref': '#/$defs/unsegmented_lesion'}},
                                                                   'vessel_level_findings': {'type': 'array',
                                                                                             'items': {'type': 'string',
                                                                                                       'minLength': 1,
                                                                                                       'maxLength': 160},
                                                                                             'maxItems': 8}}},
                                      'ramus_vessel': {'type': 'object',
                                                       'additionalProperties': False,
                                                       'required': ['morphology', 'max_stenosis', 'stenoses'],
                                                       'properties': {'morphology': {'type': 'array',
                                                                                     'items': {'$ref': '#/$defs/morphology_term'},
                                                                                     'uniqueItems': True,
                                                                                     'minItems': 1},
                                                                      'max_stenosis': {'type': ['integer',
                                                                                                'null'],
                                                                                       'minimum': 0,
                                                                                       'maximum': 100},
                                                                      'stenoses': {'type': 'array',
                                                                                   'items': {'$ref': '#/$defs/unsegmented_lesion'}},
                                                                      'vessel_level_findings': {'type': 'array',
                                                                                                'items': {'type': 'string',
                                                                                                          'minLength': 1,
                                                                                                          'maxLength': 160},
                                                                                                'maxItems': 8}}},
                                      'pci_object': {'type': 'object',
                                                     'additionalProperties': False,
                                                     'required': ['performed',
                                                                  'procedures',
                                                                  'stent_deployed'],
                                                     'properties': {'performed': {'type': 'boolean'},
                                                                    'stent_deployed': {'type': 'boolean'},
                                                                    'procedures': {'type': 'array',
                                                                                   'items': {'$ref': '#/$defs/pci_procedure'}}}},
                                      'pci_procedure': {'type': 'object',
                                                        'additionalProperties': False,
                                                        'required': ['vessel', 'procedure_type'],
                                                        'properties': {'vessel': {'type': 'string',
                                                                                  'enum': ['LM',
                                                                                           'LAD',
                                                                                           'LCX',
                                                                                           'RCA',
                                                                                           'RAMUS']},
                                                                       'segment': {'type': 'string',
                                                                                   'enum': ['Prox',
                                                                                            'Mid',
                                                                                            'Dist',
                                                                                            'Branch']},
                                                                       'procedure_type': {'type': 'string',
                                                                                          'enum': ['STENT',
                                                                                                   'POBA',
                                                                                                   'CUTTING_BALLOON',
                                                                                                   'SCORING_BALLOON',
                                                                                                   'HIGH_PRESSURE_BALLOON',
                                                                                                   'ATHERECTOMY',
                                                                                                   'LASER',
                                                                                                   'BRACHYTHERAPY',
                                                                                                   'INTRAVASCULAR_LITHOTRIPSY',
                                                                                                   'DRUG_COATED_BALLOON',
                                                                                                   'OTHER']},
                                                                       'target_description': {'type': 'string'},
                                                                       'type': {'type': 'string',
                                                                                'enum': ['DES', 'BMS']},
                                                                       'device_name': {'type': 'string'},
                                                                       'stent_diameter_mm': {'type': 'number'},
                                                                       'stent_length_mm': {'type': 'number'},
                                                                       'balloon_diameter_mm': {'type': 'number'},
                                                                       'balloon_length_mm': {'type': 'number'},
                                                                       'balloon_max_pressure_atm': {'type': 'number'},
                                                                       'stent_max_pressure_atm': {'type': 'number'},
                                                                       'atherectomy_type': {'type': 'string'},
                                                                       'laser_type': {'type': 'string'},
                                                                       'brachytherapy_dose': {'type': 'string'},
                                                                       'result': {'type': 'string'},
                                                                       'residual_percent': {'type': 'integer',
                                                                                            'minimum': 0,
                                                                                            'maximum': 100}}},
                                      'isr_object': {'type': 'object',
                                                     'additionalProperties': False,
                                                     'required': ['present', 'lesions'],
                                                     'properties': {'present': {'type': 'string',
                                                                                'enum': ['true',
                                                                                         'false',
                                                                                         'null']},
                                                                    'lesions': {'type': 'array',
                                                                                'items': {'$ref': '#/$defs/isr_lesion'}}}},
                                      'isr_lesion': {'type': 'object',
                                                     'additionalProperties': False,
                                                     'required': ['vessel', 'location_text', 'evidence'],
                                                     'properties': {'vessel': {'type': 'string',
                                                                               'enum': ['LM',
                                                                                        'LAD',
                                                                                        'LCX',
                                                                                        'RCA',
                                                                                        'RAMUS']},
                                                                    'segment': {'type': 'string',
                                                                                'enum': ['Prox',
                                                                                         'Mid',
                                                                                         'Dist',
                                                                                         'Branch']},
                                                                    'percent': {'type': 'string',
                                                                                'pattern': '^(null|[1-9]\\d?|100)$'},
                                                                    'location_text': {'type': 'string',
                                                                                      'minLength': 1,
                                                                                      'maxLength': 80},
                                                                    'evidence': {'type': 'string',
                                                                                 'minLength': 1,
                                                                                 'maxLength': 120}}},
                                      'reason_for_cath_object': {'type': 'object',
                                                                 'additionalProperties': False,
                                                                 'required': ['category'],
                                                                 'properties': {'category': {'type': 'string',
                                                                                             'enum': ['STEMI',
                                                                                                      'NSTEMI',
                                                                                                      'Unstable_Angina',
                                                                                                      'Stable_CAD',
                                                                                                      'Pulmo_HTN',
                                                                                                      'OHT',
                                                                                                      'HF',
                                                                                                      'Cardiac_Preop',
                                                                                                      'Noncardiac_Preop',
                                                                                                      'Other',
                                                                                                      'null']}}}}}}}

def main():
    p=cli(__doc__); a=p.parse_args(); c=load_config(a.config); d=c['detect']; s=c['extract']
    stats=Counter(); targets={}
    # Require every detection request to have a validated result before continuing.
    for payload,response,meta,diag in complete_results(c,'detect'):
        parsed=validate_response(payload,response,'detect'); stats['classified']+=1; stats['label_'+parsed['label']]+=1
        if parsed['is_cath'] and parsed['confidence']>=float(d['confidence_threshold']):
            line=meta['input_line_no']
            if line in targets: raise ValueError('Duplicate detection source line')
            targets[line]=meta; stats['eligible']+=1
        elif parsed['is_cath']: stats['below_threshold']+=1
    def requests():
        remaining=set(targets)
        for line,r in read_jsonl(path(c,'reports.jsonl')):
            if line not in targets: continue
            old=targets[line]; remaining.remove(line); text=r['text']; md=r['metadata']; rid=r['report_id']
            if rid!=old['report_id'] or text_hash(text)!=old['full_text_sha256'] or sha1_trimmed(text,int(d['max_chars']))!=old['cache_key']:
                raise ValueError(f'Report linkage mismatch at source line {line}; use a new run directory')
            ck=sha1_trimmed(text,int(s['max_chars']))
            body={'model':s['model'],'max_completion_tokens':s['max_completion_tokens'],'n':1,'seed':c['seed'],'reasoning_effort':s['reasoning_effort'],'temperature':s['temperature'],'response_format':EXTRACT_RESPONSE_FORMAT,'messages':[{'role':'system','content':EXTRACT_SYSTEM_PROMPT},{'role':'user','content':f'REPORT_ID: {rid}\nCACHE_KEY: {ck}\n\nREPORT_TEXT:\n{text[:int(s["max_chars"])]}'}]}
            meta={k:md.get(k,'') for k in ('EMPI','MRN','EPIC_PMRN','MRN_Type','Report_Date_Time','Report_Date','Report_Description')}
            meta.update(stage='extract',report_id=rid,cache_key=ck,full_text_sha256=text_hash(text),source_file=r['source_file'],input_line_no=line,detect_request_id=old['request_id'],detect_cache_key=old['cache_key'])
            stats['queued']+=1; yield attach_identity(body,meta,s['request_url'])
        if remaining: raise ValueError(f'{len(remaining)} detection source lines missing from reports.jsonl')
    write_immutable_jsonl(path(c,'extract_requests.jsonl'),requests()); write_summary(c,'extract_queue',stats)
if __name__=='__main__': main()
