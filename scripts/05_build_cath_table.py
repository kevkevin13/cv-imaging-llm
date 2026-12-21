#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
build_cath_table.py (REVISED: trust model output)

Key behavior:
- No "coverage_from_text" heuristics.
- Table values come ONLY from model JSON (choices[0].message.content).
- No forcing:
    • cabg_present/scad_present/vasospasm_present/microvascular_disease_present/chronic_total_occlusion_present
    • pci.performed / pci.stent_deployed / planned_pci
  If missing or nullish -> stays None (and shows up as Unknown in summary).
- Vessel/segment stenosis computed from the NEW schema lesion lists:
    • LM/RAMUS: stenoses = [ {percent:int, extrapolated:bool, ...}, ...]
    • LAD/LCX/RCA: segments.{Prox,Mid,Dist,Branch} = [ lesion, lesion, ... ]
- "not visualized/not injected/..." => treat as None for that vessel/segments (table NULL).
"""

import json
from common import cli, load_config, path, complete_results, write_summary, request_index, valid_records
import csv
import argparse
from collections import OrderedDict, Counter
from pathlib import Path
from datetime import datetime
from statistics import mean
from typing import Any, Dict, List, Optional, Tuple


# ----------------------------
# INPUTS / OUTPUTS
# ----------------------------
SCHEMA_VERSION = "v1.3"


# ----------------------------
# TABLE SCHEMA
# ----------------------------
CATH_TABLE_COLUMNS = list(OrderedDict([
    ("schema_version", None),
    ("Report_ID", None),
    ("EMPI", None),
    ("EPIC_PMRN", None),
    ("MRN", None),
    ("Hospital", None),
    ("Date_of_Cath", None),
    ("Dominance", None),

    ("cabg_present", None),
    ("scad_present", None),
    ("vasospasm_present", None),
    ("microvascular_disease_present", None),
    ("chronic_total_occlusion_present", None),

    ("LMperc", None),
    ("LM_morphology", None),
    ("LMperc_extrapolated", None),

    ("anyLADperc", None),
    ("LAD_morphology", None),
    ("anyLADperc_extrapolated", None),
    ("proxLADperc", None),
    ("proxLADperc_extrapolated", None),
    ("midLADperc", None),
    ("midLADperc_extrapolated", None),
    ("distLADperc", None),
    ("distLADperc_extrapolated", None),
    ("branchLADperc", None),
    ("branchLADperc_extrapolated", None),

    ("anyLCXperc", None),
    ("LCX_morphology", None),
    ("anyLCXperc_extrapolated", None),
    ("proxLCXperc", None),
    ("proxLCXperc_extrapolated", None),
    ("midLCXperc", None),
    ("midLCXperc_extrapolated", None),
    ("distLCXperc", None),
    ("distLCXperc_extrapolated", None),
    ("branchLCXperc", None),
    ("branchLCXperc_extrapolated", None),

    ("anyRCAperc", None),
    ("RCA_morphology", None),
    ("anyRCAperc_extrapolated", None),
    ("proxRCAperc", None),
    ("proxRCAperc_extrapolated", None),
    ("midRCAperc", None),
    ("midRCAperc_extrapolated", None),
    ("distRCAperc", None),
    ("distRCAperc_extrapolated", None),
    ("branchRCAperc", None),
    ("branchRCAperc_extrapolated", None),

    ("RAMUSperc", None),
    ("RAMUS_morphology", None),
    ("RAMUSperc_extrapolated", None),

    ("PCI", None),
    ("PCI_details", None),
    ("Stent_Deployment", None),

    ("ISR", None),
    ("ISR_details", None),

    ("Reason_for_Cath", None),
    ("Procedure_Classification", None),
    ("Planned_PCI", None),

    ("error", None),
    ("extract_cache_key", None),
    ("input_line_no", None),

    ("lesion_descriptions", None),
]))


# ----------------------------
# BASIC HELPERS
# ----------------------------
def empty_row() -> OrderedDict:
    row = OrderedDict()
    for k in CATH_TABLE_COLUMNS:
        row[k] = None
    row["schema_version"] = SCHEMA_VERSION
    return row


def is_nullish(val: Any) -> bool:
    if val is None:
        return True
    if isinstance(val, str) and val.strip().lower() in {"", "null", "none"}:
        return True
    return False


def coerce_binary01(x):
    # bool first (bool is subclass of int)
    if isinstance(x, bool):
        return 1 if x else 0
    if isinstance(x, int) and x in (0, 1):
        return x
    if isinstance(x, float) and x in (0.0, 1.0):
        return int(x)
    if isinstance(x, str):
        s = x.strip().lower()
        if s in ("0", "1"):
            return int(s)
        if s in ("true", "false"):
            return 1 if s == "true" else 0
    return None


def coerce_bool(x: Any) -> Optional[bool]:
    if isinstance(x, bool):
        return x
    if isinstance(x, int) and x in (0, 1):
        return bool(x)
    if isinstance(x, str):
        s = x.strip().lower()
        if s in {"true", "t", "yes", "y", "1"}:
            return True
        if s in {"false", "f", "no", "n", "0"}:
            return False
    return None


def coerce_percent(value: Any) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        v = value.strip().lower()
        if not v or v == "null":
            return None
        if v.isdigit():
            return int(v)
    return None


def flatten_list(values: Any) -> str:
    """Morphology array -> string; schema expects morphology always present, but be defensive."""
    if not isinstance(values, list) or not values:
        return "Not_Stated"
    cleaned = [str(x).strip() for x in values if str(x).strip()]
    if not cleaned:
        return "Not_Stated"
    cleaned_set = sorted(set(cleaned))
    if len(cleaned_set) > 1 and "Not_Stated" in cleaned_set:
        cleaned_set = [x for x in cleaned_set if x != "Not_Stated"]
    return ", ".join(cleaned_set)


def safe_json_dumps(obj: Any) -> Optional[str]:
    try:
        return json.dumps(obj, ensure_ascii=False)
    except Exception:
        return None


def extract_cath_date(meta: dict) -> str:
    raw = meta.get("Report_Date_Time") or meta.get("Report_Date") or ""
    s = str(raw).strip()
    if not s:
        return ""
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        pass
    for fmt in ("%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y %H:%M:%S", "%m/%d/%Y"):
        try:
            dt = datetime.strptime(s, fmt)
            return dt.date().isoformat()
        except Exception:
            continue
    return ""

def parse_model_json_from_response(resp_obj: dict) -> dict:
    """
    Extract assistant JSON from Chat Completions response:
      resp["choices"][0]["message"]["content"] (string JSON)
    """
    choices = resp_obj.get("choices")
    if not choices or not isinstance(choices, list):
        raise ValueError("missing choices")

    msg = choices[0].get("message") or {}
    content = msg.get("content")

    if not isinstance(content, str) or not content.strip():
        raise ValueError("missing_or_unparseable_model_json(choices[0].message.content)")

    try:
        return json.loads(content)
    except Exception as e:
        raise ValueError(f"model_content_not_json: {e}")


def load_reports_records(path: Path) -> list[dict]:
    records: list[dict] = []
    with path.open("r", encoding="utf-8") as f:
        for line_no, raw in enumerate(f, start=1):
            raw = raw.strip()
            if not raw:
                continue
            obj = json.loads(raw)
            rid = str(obj.get("report_id", "")).strip()
            if not rid:
                continue
            records.append(
                {
                    "report_id": rid,
                    "metadata": obj.get("metadata", {}) or {},
                    "text": obj.get("text", "") or "",
                    "source_file": str(obj.get("source_file", "")).strip(),
                    "input_line_no": line_no,
                }
            )
    return records


def build_reports_index(records: list[dict]) -> dict:
    by_line_no: dict[int, dict] = {}
    by_report_id: dict[str, dict] = {}
    for r in records:
        line_no = r.get("input_line_no")
        if isinstance(line_no, int):
            by_line_no[line_no] = r
        rid = r.get("report_id")
        if rid:
            by_report_id[rid] = r
    return {"by_line_no": by_line_no, "by_report_id": by_report_id}


def extract_meta_from_result_record(rec: Any) -> dict:
    """
    Prefer rec[2] meta if present; else request.metadata; else other common shapes.
    """
    if isinstance(rec, list):
        if len(rec) >= 3 and isinstance(rec[2], dict):
            return rec[2]
        if len(rec) >= 1 and isinstance(rec[0], dict):
            md = rec[0].get("metadata")
            if isinstance(md, dict):
                return md

    if isinstance(rec, dict):
        md = rec.get("metadata")
        if isinstance(md, dict):
            return md
        md = rec.get("meta")
        if isinstance(md, dict):
            return md
        req = rec.get("request")
        if isinstance(req, dict) and isinstance(req.get("metadata"), dict):
            return req.get("metadata")

    return {}


def parse_result_record(rec: Any) -> Tuple[dict, dict, dict, str, bool]:
    """
    Return (req, resp, meta, shape_label, resp_was_string_json)
    Supports:
      - [request_body, response_body, optional_meta]
      - {request:..., response:...}
      - raw response dict
    """
    req: dict = {}
    resp: dict = {}
    meta: dict = {}
    shape = "unknown"
    resp_was_string = False

    if isinstance(rec, list) and len(rec) >= 2:
        shape = "list"
        if isinstance(rec[0], dict):
            req = rec[0]
        if isinstance(rec[1], dict):
            resp = rec[1]
        elif isinstance(rec[1], str):
            try:
                resp = json.loads(rec[1])
                resp_was_string = True
            except Exception:
                resp = {}
        if len(rec) >= 3 and isinstance(rec[2], dict):
            meta = rec[2]
        elif isinstance(req.get("metadata"), dict):
            meta = req.get("metadata", {})
        else:
            meta = extract_meta_from_result_record(rec)
        return req, resp, meta, shape, resp_was_string

    if isinstance(rec, dict):
        shape = "dict"
        if "choices" in rec and isinstance(rec.get("choices"), list):
            resp = rec
        elif isinstance(rec.get("response"), dict):
            resp = rec.get("response", {})
        elif isinstance(rec.get("body"), dict):
            resp = rec.get("body", {})
        elif isinstance(rec.get("response"), str):
            try:
                resp = json.loads(rec.get("response", ""))
                resp_was_string = True
            except Exception:
                resp = {}
        req = rec.get("request") if isinstance(rec.get("request"), dict) else {}
        meta = extract_meta_from_result_record(rec)
        return req, resp, meta, shape, resp_was_string

    return req, resp, meta, shape, resp_was_string


def extract_token_usage(resp_obj: dict) -> dict:
    usage = resp_obj.get("usage")
    if not isinstance(usage, dict):
        return {}
    out = {}
    for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
        v = usage.get(k)
        if isinstance(v, int):
            out[k] = v
    return out


def max_percent_from_lesion_list(lesions: Any) -> Optional[int]:
    if not isinstance(lesions, list) or not lesions:
        return None
    vals = []
    for l in lesions:
        if not isinstance(l, dict):
            continue
        p = coerce_percent(l.get("percent"))
        if isinstance(p, int):
            vals.append(p)
    return max(vals) if vals else None


def extrapolated_from_lesion_list(lesions: Any) -> Optional[bool]:
    if not isinstance(lesions, list) or not lesions:
        return None
    max_pct = max_percent_from_lesion_list(lesions)
    if max_pct is None:
        return None
    # True if any lesion with max pct is extrapolated
    any_max = False
    any_max_extrap = False
    for l in lesions:
        if not isinstance(l, dict):
            continue
        p = coerce_percent(l.get("percent"))
        if p == max_pct:
            any_max = True
            if l.get("extrapolated") is True:
                any_max_extrap = True
    if not any_max:
        return None
    return True if any_max_extrap else False


def vessel_not_visualized(vessel_obj: dict) -> bool:
    """Respect your prompt rule: explicit not visualized/not injected/etc => treat vessel as NULL."""
    if not isinstance(vessel_obj, dict):
        return False
    findings = vessel_obj.get("vessel_level_findings") or []
    if not isinstance(findings, list):
        return False
    text = " ".join([str(x).lower() for x in findings if str(x).strip()])
    return any(
        phrase in text
        for phrase in (
            "not visualized",
            "not injected",
            "not imaged",
            "not opacified",
            "not engaged",
            "not evaluated",
            "not assessed",
        )
    )


def segment_max(vessel_obj: dict, seg: str) -> Optional[int]:
    if not isinstance(vessel_obj, dict):
        return None
    if vessel_not_visualized(vessel_obj):
        return None
    segs = vessel_obj.get("segments")
    if not isinstance(segs, dict):
        return None
    return max_percent_from_lesion_list(segs.get(seg))


def segment_extrapolated(vessel_obj: dict, seg: str) -> Optional[bool]:
    if not isinstance(vessel_obj, dict):
        return None
    if vessel_not_visualized(vessel_obj):
        return None
    segs = vessel_obj.get("segments")
    if not isinstance(segs, dict):
        return None
    return extrapolated_from_lesion_list(segs.get(seg))


def vessel_max_stenosis(vessel_obj: dict) -> Optional[int]:
    """
    Compute max across:
      - segments.* lesion lists (LAD/LCX/RCA)
      - stenoses lesion list (LM/RAMUS)
    If vessel is "not visualized" -> None.
    """
    if not isinstance(vessel_obj, dict):
        return None
    if vessel_not_visualized(vessel_obj):
        return None

    # segmented
    if isinstance(vessel_obj.get("segments"), dict):
        vals = []
        for seg in ("Prox", "Mid", "Dist", "Branch"):
            v = segment_max(vessel_obj, seg)
            if isinstance(v, int):
                vals.append(v)
        return max(vals) if vals else None

    # unsegmented
    if isinstance(vessel_obj.get("stenoses"), list):
        return max_percent_from_lesion_list(vessel_obj.get("stenoses"))

    # (optional fallback) if model supplied max_stenosis, use it
    ms = vessel_obj.get("max_stenosis")
    return ms if isinstance(ms, int) else None


def vessel_extrapolated(vessel_obj: dict) -> Optional[bool]:
    if not isinstance(vessel_obj, dict):
        return None
    if vessel_not_visualized(vessel_obj):
        return None

    if isinstance(vessel_obj.get("segments"), dict):
        vmax = vessel_max_stenosis(vessel_obj)
        if vmax is None:
            return None
        # True if any lesion contributing to vmax has extrapolated=True
        segs = vessel_obj.get("segments", {})
        for seg in ("Prox", "Mid", "Dist", "Branch"):
            lesions = segs.get(seg)
            if not isinstance(lesions, list):
                continue
            for l in lesions:
                if not isinstance(l, dict):
                    continue
                if coerce_percent(l.get("percent")) == vmax and l.get("extrapolated") is True:
                    return True
        return False

    if isinstance(vessel_obj.get("stenoses"), list):
        return extrapolated_from_lesion_list(vessel_obj.get("stenoses"))

    return None


def fmt_mm(x):
    try:
        if x is None:
            return None
        return str(int(x)) if float(x).is_integer() else str(x)
    except Exception:
        return None


def fmt_pci_details(pci_obj: dict) -> Optional[str]:
    if not isinstance(pci_obj, dict):
        return None
    procs = pci_obj.get("procedures") or []
    if not isinstance(procs, list) or not procs:
        return None

    parts = []
    for p in procs:
        if not isinstance(p, dict):
            continue
        vessel = p.get("vessel")
        seg = p.get("segment")
        proc_type = p.get("procedure_type")
        typ = p.get("type")
        device = p.get("device_name")
        d = fmt_mm(p.get("stent_diameter_mm"))
        L = fmt_mm(p.get("stent_length_mm"))
        target = p.get("target_description")
        resid = p.get("residual_percent")
        result = p.get("result")

        chunk = ["PCI"]
        if vessel: chunk.append(str(vessel))
        if seg: chunk.append(str(seg))
        if target: chunk.append(f"[{target}]")
        if proc_type: chunk.append(str(proc_type))
        if typ: chunk.append(str(typ))
        if device: chunk.append(str(device))
        if d and L: chunk.append(f"{d}x{L}mm")
        if isinstance(resid, int): chunk.append(f"residual {int(resid)}%")
        if result: chunk.append(str(result))

        parts.append(" ".join(chunk))

    return "; ".join(parts) if parts else None


def fmt_isr_details(isr_obj: dict) -> Optional[str]:
    if not isinstance(isr_obj, dict):
        return None
    lesions = isr_obj.get("lesions") or []
    if not isinstance(lesions, list) or not lesions:
        return None

    parts = []
    for l in lesions:
        if not isinstance(l, dict):
            continue
        vessel = l.get("vessel")
        seg = l.get("segment")
        pct = coerce_percent(l.get("percent"))
        loc = l.get("location_text")

        chunk = ["ISR"]
        if vessel: chunk.append(str(vessel))
        if seg: chunk.append(str(seg))
        if isinstance(pct, int): chunk.append(f"{pct}%")
        if loc and str(loc).strip().lower() != "null": chunk.append(f"[{loc}]")

        parts.append(" ".join(chunk))

    return "; ".join(parts) if parts else None


def fmt_reason_for_cath_details(rfc_obj: dict) -> Optional[str]:
    if not isinstance(rfc_obj, dict):
        return None
    cat = rfc_obj.get("category")
    ev = rfc_obj.get("evidence") or []
    hint = rfc_obj.get("source_hint")

    if not cat or str(cat).strip().lower() == "null":
        return None

    ev_str = "; ".join([str(x) for x in ev if x]) if isinstance(ev, list) else ""
    # keep behavior: include evidence string; don't really need hint
    return f"{cat} | {ev_str}" if ev_str else str(cat)


def fmt_lesion_descriptions(vessels: dict) -> Optional[str]:
    if not isinstance(vessels, dict):
        return None

    out_parts = []

    # LM + RAMUS
    for vname in ("LM", "RAMUS"):
        v = vessels.get(vname)
        if not isinstance(v, dict) or vessel_not_visualized(v):
            continue
        items = []
        for s in (v.get("stenoses") or []):
            if not isinstance(s, dict):
                continue
            pct = coerce_percent(s.get("percent"))
            if not isinstance(pct, int) or pct <= 0:
                continue
            loc = s.get("location_text")
            desc = s.get("lesion_descriptors") or []
            label = (loc if (loc and str(loc).strip().lower() != "null") else "Lesion")
            chunk = f"{label} {pct}%"
            if isinstance(desc, list) and desc:
                dclean = [str(d).replace("_", " ") for d in desc if str(d).strip()]
                if dclean:
                    chunk += f" [{', '.join(sorted(set(dclean)))}]"
            items.append(chunk)
        if items:
            out_parts.append(f"{vname}: " + "; ".join(items))

    # Segmented vessels
    for vname in ("LAD", "LCX", "RCA"):
        v = vessels.get(vname)
        if not isinstance(v, dict) or vessel_not_visualized(v):
            continue
        segs = v.get("segments") or {}
        if not isinstance(segs, dict):
            continue

        items = []
        for seg in ("Prox", "Mid", "Dist", "Branch"):
            lesions = segs.get(seg) or []
            if not isinstance(lesions, list):
                continue
            for s in lesions:
                if not isinstance(s, dict):
                    continue
                pct = coerce_percent(s.get("percent"))
                if not isinstance(pct, int) or pct <= 0:
                    continue
                loc = s.get("location_text")
                desc = s.get("lesion_descriptors") or []
                label = (loc if (seg == "Branch" and loc and str(loc).strip()) else seg)
                chunk = f"{label} {pct}%"
                if isinstance(desc, list) and desc:
                    dclean = [str(d).replace("_", " ") for d in desc if str(d).strip()]
                    if dclean:
                        chunk += f" [{', '.join(sorted(set(dclean)))}]"
                items.append(chunk)

        if items:
            out_parts.append(f"{vname}: " + "; ".join(items))

    return " | ".join(out_parts) if out_parts else None


def percentile(values: List[int], pct: float) -> Optional[int]:
    if not values:
        return None
    if pct <= 0:
        return min(values)
    if pct >= 100:
        return max(values)
    vals = sorted(values)
    k = int(round((pct / 100.0) * (len(vals) - 1)))
    return vals[k]


def token_stats(values: List[int]) -> Optional[dict]:
    if not values:
        return None
    return {
        "count": len(values),
        "min": min(values),
        "max": max(values),
        "mean": round(mean(values), 2),
        "q1": percentile(values, 25),
        "q3": percentile(values, 75),
        "p50": percentile(values, 50),
        "p90": percentile(values, 90),
        "p95": percentile(values, 95),
        "p99": percentile(values, 99),
    }


def normalize_bucket(value: Any, unknown_label: str = "Unknown") -> str:
    if value is None:
        return unknown_label
    if isinstance(value, str) and not value.strip():
        return unknown_label
    return str(value)

def main():
    ap = cli(__doc__)
    ap.add_argument("--allow-partial", action="store_true", help="Export validated rows only to a separately named partial registry")
    args = ap.parse_args()
    config = load_config(args.config)
    out_csv_path = path(config, 'cath_table.csv')
    out_audit_path = path(config, 'cath_table_audit_na.csv')
    # Validate all current requests before publishing the table.
    if path(config,'extract.lock').exists(): raise RuntimeError('Extraction is active or lock is stale; resolve before export')
    idx = request_index(config, 'extract')
    completed = {rec[2]['request_id'] for rec in valid_records(config, 'extract', idx)}
    unresolved = set(idx) - completed
    if unresolved and not args.allow_partial:
        raise RuntimeError(f'extract: {len(unresolved)} unresolved requests; rerun parallel processor before continuing')
    partial = bool(unresolved)
    if partial:
        out_csv_path = path(config, 'cath_table_partial.csv')
        out_audit_path = path(config, 'cath_table_partial_audit_na.csv')
        print(f'[warning] PARTIAL registry: {len(unresolved)} unresolved requests')
    result_records = valid_records(config, 'extract', idx)

    rows = []
    audit_rows = []

    n_total = 0
    n_parsed_ok = 0
    n_errors = 0
    n_skipped_errors = 0
    n_missing_meta = 0
    n_missing_report_join = 0
    n_unknown_shape = 0
    n_resp_string_json = 0

    prompt_tokens = []
    completion_tokens = []
    total_tokens = []
    prompt_tokens_missing = 0
    completion_tokens_missing = 0
    total_tokens_missing = 0

    seen_report_keys = {}  # dedupe_key -> {index, is_successful}

    for line_no, rec in enumerate(result_records, start=1):
        n_total += 1
        row = empty_row()
        is_successful = False

        report_id = ""
        cache_key = ""
        input_line_no = None

        try:

            req, resp, meta3, shape_label, resp_was_string = parse_result_record(rec)
            if shape_label == "unknown":
                n_unknown_shape += 1
            if resp_was_string:
                n_resp_string_json += 1

            # Skip API errors that don't have choices
            if isinstance(resp, dict) and "error" in resp and "choices" not in resp:
                emsg = resp.get("error", {})
                if isinstance(emsg, dict):
                    emsg = emsg.get("message", str(emsg))
                raise ValueError(f"API_error: {emsg}")

            if not meta3:
                n_missing_meta += 1

            report_id = str(meta3.get("report_id") or "").strip()
            cache_key = str(meta3.get("cache_key") or "").strip()
            input_line_no = meta3.get("input_line_no")
            try:
                input_line_no = int(input_line_no) if input_line_no is not None else None
            except Exception:
                input_line_no = None

            row["Report_ID"] = report_id or None
            row["input_line_no"] = input_line_no
            row["extract_cache_key"] = cache_key or None
            row["EMPI"] = meta3.get("EMPI")
            row["EPIC_PMRN"] = meta3.get("EPIC_PMRN")
            row["MRN"] = meta3.get("MRN")
            row["Hospital"] = meta3.get("MRN_Type")
            row["Date_of_Cath"] = extract_cath_date(meta3)

            # Parse model JSON
            parsed = parse_model_json_from_response(resp)
            n_parsed_ok += 1

            def lift_if_nested(parsed: dict, key: str):
                if key in parsed:
                    return
                v = parsed.get("vessels")
                if isinstance(v, dict) and key in v:
                    parsed[key] = v[key]

            # keys that sometimes get incorrectly nested under "vessels"
            for k in [
                "pci", "isr", "reason_for_cath", "procedure_classification", "planned_pci",
                "cabg_present", "scad_present", "vasospasm_present",
                "microvascular_disease_present", "chronic_total_occlusion_present",
            ]:
                lift_if_nested(parsed, k)

            # Tokens
            usage = extract_token_usage(resp)
            if "prompt_tokens" in usage: prompt_tokens.append(usage["prompt_tokens"])
            else: prompt_tokens_missing += 1
            if "completion_tokens" in usage: completion_tokens.append(usage["completion_tokens"])
            else: completion_tokens_missing += 1
            if "total_tokens" in usage: total_tokens.append(usage["total_tokens"])
            else: total_tokens_missing += 1

            if not isinstance(parsed, dict):
                raise ValueError(f"parsed_json_not_dict: {type(parsed)}")

            # Dominance
            dom = parsed.get("dominance_overall")
            row["Dominance"] = None if (dom == "null" or dom is None) else dom

            # Special flags (DO NOT FORCE)
            row["cabg_present"] = coerce_binary01(parsed.get("cabg_present"))
            row["scad_present"] = coerce_binary01(parsed.get("scad_present"))
            row["vasospasm_present"] = coerce_binary01(parsed.get("vasospasm_present"))
            row["microvascular_disease_present"] = coerce_binary01(parsed.get("microvascular_disease_present"))
            row["chronic_total_occlusion_present"] = coerce_binary01(parsed.get("chronic_total_occlusion_present"))

            vessels = parsed.get("vessels") or {}
            if not isinstance(vessels, dict):
                raise ValueError("parsed.vessels_not_object")

            def vobj(name: str) -> dict:
                v = vessels.get(name)
                return v if isinstance(v, dict) else {}

            # LM
            lm = vobj("LM")
            row["LMperc"] = vessel_max_stenosis(lm)
            row["LM_morphology"] = flatten_list(lm.get("morphology"))
            row["LMperc_extrapolated"] = vessel_extrapolated(lm)

            # LAD
            lad = vobj("LAD")
            row["anyLADperc"] = vessel_max_stenosis(lad)
            row["LAD_morphology"] = flatten_list(lad.get("morphology"))
            row["anyLADperc_extrapolated"] = vessel_extrapolated(lad)
            row["proxLADperc"] = segment_max(lad, "Prox")
            row["proxLADperc_extrapolated"] = segment_extrapolated(lad, "Prox")
            row["midLADperc"] = segment_max(lad, "Mid")
            row["midLADperc_extrapolated"] = segment_extrapolated(lad, "Mid")
            row["distLADperc"] = segment_max(lad, "Dist")
            row["distLADperc_extrapolated"] = segment_extrapolated(lad, "Dist")
            row["branchLADperc"] = segment_max(lad, "Branch")
            row["branchLADperc_extrapolated"] = segment_extrapolated(lad, "Branch")

            # LCX
            lcx = vobj("LCX")
            row["anyLCXperc"] = vessel_max_stenosis(lcx)
            row["LCX_morphology"] = flatten_list(lcx.get("morphology"))
            row["anyLCXperc_extrapolated"] = vessel_extrapolated(lcx)
            row["proxLCXperc"] = segment_max(lcx, "Prox")
            row["proxLCXperc_extrapolated"] = segment_extrapolated(lcx, "Prox")
            row["midLCXperc"] = segment_max(lcx, "Mid")
            row["midLCXperc_extrapolated"] = segment_extrapolated(lcx, "Mid")
            row["distLCXperc"] = segment_max(lcx, "Dist")
            row["distLCXperc_extrapolated"] = segment_extrapolated(lcx, "Dist")
            row["branchLCXperc"] = segment_max(lcx, "Branch")
            row["branchLCXperc_extrapolated"] = segment_extrapolated(lcx, "Branch")

            # RCA
            rca = vobj("RCA")
            row["anyRCAperc"] = vessel_max_stenosis(rca)
            row["RCA_morphology"] = flatten_list(rca.get("morphology"))
            row["anyRCAperc_extrapolated"] = vessel_extrapolated(rca)
            row["proxRCAperc"] = segment_max(rca, "Prox")
            row["proxRCAperc_extrapolated"] = segment_extrapolated(rca, "Prox")
            row["midRCAperc"] = segment_max(rca, "Mid")
            row["midRCAperc_extrapolated"] = segment_extrapolated(rca, "Mid")
            row["distRCAperc"] = segment_max(rca, "Dist")
            row["distRCAperc_extrapolated"] = segment_extrapolated(rca, "Dist")
            row["branchRCAperc"] = segment_max(rca, "Branch")
            row["branchRCAperc_extrapolated"] = segment_extrapolated(rca, "Branch")

            # RAMUS
            ramus = vobj("RAMUS")
            row["RAMUSperc"] = vessel_max_stenosis(ramus)
            row["RAMUS_morphology"] = flatten_list(ramus.get("morphology"))
            row["RAMUSperc_extrapolated"] = vessel_extrapolated(ramus)

            # PCI (DO NOT FORCE)
            raw_pci = parsed.get("pci")
            pci = raw_pci if isinstance(raw_pci, dict) else {}
            performed = pci.get("performed")
            stent_deployed = pci.get("stent_deployed")
            row["PCI"] = performed if isinstance(performed, bool) else None
            row["Stent_Deployment"] = stent_deployed if isinstance(stent_deployed, bool) else None
            row["PCI_details"] = fmt_pci_details(pci)

            # ISR
            isr = parsed.get("isr") if isinstance(parsed.get("isr"), dict) else {}
            isr_present_raw = isr.get("present")
            # keep your tri-state ISR representation
            if isinstance(isr_present_raw, str) and isr_present_raw in ("true", "false", "null"):
                row["ISR"] = True if isr_present_raw == "true" else (False if isr_present_raw == "false" else None)
            else:
                row["ISR"] = None
            row["ISR_details"] = fmt_isr_details(isr)

            # Reason for cath
            rfc = parsed.get("reason_for_cath") if isinstance(parsed.get("reason_for_cath"), dict) else {}
            rfc_category = rfc.get("category")
            row["Reason_for_Cath"] = None if is_nullish(rfc_category) else rfc_category

            # Procedure classification
            proc_class = parsed.get("procedure_classification")
            row["Procedure_Classification"] = None if is_nullish(proc_class) else proc_class

            # planned_pci (DO NOT FORCE)
            planned_pci = parsed.get("planned_pci")
            row["Planned_PCI"] = planned_pci if isinstance(planned_pci, bool) else None

            # Lesion descriptions
            row["lesion_descriptions"] = fmt_lesion_descriptions(vessels)

            # Audit rows (help debug schema violations)
            if (
                row["cabg_present"] is None
                or row["scad_present"] is None
                or row["vasospasm_present"] is None
                or row["microvascular_disease_present"] is None
                or row["chronic_total_occlusion_present"] is None
                or row["PCI"] is None
                or row["Stent_Deployment"] is None
                or row["Planned_PCI"] is None
                or is_nullish(proc_class)
            ):
                audit_rows.append({
                    "Report_ID": report_id or None,
                    "extract_cache_key": cache_key or None,
                    "parsed_json_raw": safe_json_dumps(parsed),
                    "cabg_present_raw": parsed.get("cabg_present"),
                    "scad_present_raw": parsed.get("scad_present"),
                    "vasospasm_present_raw": parsed.get("vasospasm_present"),
                    "microvascular_disease_present_raw": parsed.get("microvascular_disease_present"),
                    "chronic_total_occlusion_present_raw": parsed.get("chronic_total_occlusion_present"),
                    "pci_raw": safe_json_dumps(raw_pci),
                    "planned_pci_raw": parsed.get("planned_pci"),
                    "procedure_classification_raw": proc_class,
                })

            is_successful = True

        except Exception as e:
            n_errors += 1
            error_msg = str(e)

            if "API_error" in error_msg or "missing choices" in error_msg or "missing_or_unparseable" in error_msg:
                n_skipped_errors += 1
                continue

            row["error"] = f"line_no={line_no}: {error_msg}"
            is_successful = False

        # Dedup: keep first successful per input_line_no; replace earlier error with later success
        # Fallback only if input_line_no is missing
        dedupe_key = input_line_no if input_line_no is not None else f"RID::{report_id}" if report_id else f"LINE::{line_no}"

        if dedupe_key not in seen_report_keys:
            seen_report_keys[dedupe_key] = {"index": len(rows), "is_successful": is_successful}
            rows.append(row)
        elif is_successful:
            prev = seen_report_keys[dedupe_key]
            if not prev["is_successful"]:
                rows[prev["index"]] = row
                seen_report_keys[dedupe_key]["is_successful"] = True

    if n_total != len(completed): raise RuntimeError("Result ledger changed during export")
    if n_errors or len(rows) != n_total:
        raise ValueError(f"Registry generation failed: {n_errors} errors, {len(rows)} rows for {n_total} validated requests")
    rows.sort(key=lambda row: row["input_line_no"])
    # Write outputs
    out_csv_path.parent.mkdir(parents=True, exist_ok=True)
    with out_csv_path.open("w", newline="", encoding="utf-8") as fout:
        writer = csv.DictWriter(fout, fieldnames=CATH_TABLE_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)

    if not audit_rows and out_audit_path.exists():
        out_audit_path.unlink()
    if audit_rows:
        out_audit_path.parent.mkdir(parents=True, exist_ok=True)
        audit_fields = sorted({k for r in audit_rows for k in r.keys()})
        with out_audit_path.open("w", newline="", encoding="utf-8") as fout:
            writer = csv.DictWriter(fout, fieldnames=audit_fields)
            writer.writeheader()
            writer.writerows(audit_rows)

    print(f"[done] rows_total={n_total}")
    print(f"[done] parsed_ok={n_parsed_ok}")
    print(f"[done] errors={n_errors}")
    print(f"[done] skipped_api_errors={n_skipped_errors}")
    print(f"[done] missing_meta_in_results={n_missing_meta}")
    print(f"[done] missing_report_join={n_missing_report_join}")
    print(f"[done] unique_dedupe_keys_in_output={len(seen_report_keys)}")
    print(f"[done] total_rows_in_output={len(rows)}")
    print(f"[done] wrote -> {out_csv_path.resolve()}")
    if audit_rows:
        print(f"[done] audit_rows={len(audit_rows)}")
        print(f"[done] wrote_audit -> {out_audit_path.resolve()}")
    if n_unknown_shape or n_resp_string_json:
        print(f"[diag] unknown_record_shape={n_unknown_shape} resp_string_json_parsed={n_resp_string_json}")

    # Summary (successful rows only)
    rows_ok = [r for r in rows if not r.get("error")]
    empis = [r.get("EMPI") for r in rows_ok if r.get("EMPI")]
    empi_counts = Counter(empis)
    hospital_counts = Counter(normalize_bucket(r.get("Hospital")) for r in rows_ok)
    dominance_counts = Counter(normalize_bucket(r.get("Dominance")) for r in rows_ok)
    pci_counts = Counter(normalize_bucket(r.get("PCI")) for r in rows_ok)
    stent_counts = Counter(normalize_bucket(r.get("Stent_Deployment")) for r in rows_ok)
    isr_counts = Counter(normalize_bucket(r.get("ISR")) for r in rows_ok)
    cabg_counts = Counter(normalize_bucket(r.get("cabg_present")) for r in rows_ok)
    scad_counts = Counter(normalize_bucket(r.get("scad_present")) for r in rows_ok)
    vasospasm_counts = Counter(normalize_bucket(r.get("vasospasm_present")) for r in rows_ok)
    micro_counts = Counter(normalize_bucket(r.get("microvascular_disease_present")) for r in rows_ok)
    cto_counts = Counter(normalize_bucket(r.get("chronic_total_occlusion_present")) for r in rows_ok)
    rfc_counts = Counter(normalize_bucket(r.get("Reason_for_Cath")) for r in rows_ok)
    proc_type_counts = Counter(normalize_bucket(r.get("Procedure_Classification")) for r in rows_ok)
    planned_pci_counts = Counter(normalize_bucket(r.get("Planned_PCI")) for r in rows_ok)


    print(f"[stats] total_reports={len(rows_ok)}")
    print(f"[stats] total_patients={len(empi_counts)}")
    if empis:
        rpp = list(Counter(empis).values())
        print(f"[stats] reports_per_patient={{'min':{min(rpp)},'max':{max(rpp)},'mean':{round(mean(rpp),2)}}}")
    print(f"[stats] hospital_distribution={dict(hospital_counts)}")
    print(f"[stats] dominance_distribution={dict(dominance_counts)}")
    print(f"[stats] pci_performed_distribution={dict(pci_counts)}")
    print(f"[stats] stent_deployment_distribution={dict(stent_counts)}")
    print(f"[stats] isr_present_distribution={dict(isr_counts)}")
    print(f"[stats] cabg_present_distribution={dict(cabg_counts)}")
    print(f"[stats] scad_present_distribution={dict(scad_counts)}")
    print(f"[stats] vasospasm_present_distribution={dict(vasospasm_counts)}")
    print(f"[stats] microvascular_disease_present_distribution={dict(micro_counts)}")
    print(f"[stats] chronic_total_occlusion_present_distribution={dict(cto_counts)}")
    print(f"[stats] reason_for_cath_distribution={dict(rfc_counts)}")
    print(f"[stats] procedure_type_distribution={dict(proc_type_counts)}")
    print(f"[stats] planned_pci_distribution={dict(planned_pci_counts)}")

    if partial:
        with path(config, 'registry_partial_unresolved_requests.csv').open('w', encoding='utf-8', newline='') as f:
            w = csv.writer(f); w.writerow(['request_id','input_line_no'])
            w.writerows((rid, line) for rid, line in idx.items() if rid in unresolved)
    write_summary(config, "registry_partial" if partial else "registry", {"complete": not partial, "eligible_requests": len(idx), "unresolved_requests": len(unresolved), "validated_extractions": n_total, "registry_rows": len(rows_ok), "audit_rows": len(audit_rows)})

    # Token stats
    pt_stats = token_stats(prompt_tokens)
    ct_stats = token_stats(completion_tokens)
    tt_stats = token_stats(total_tokens)
    if pt_stats: print(f"[tokens] prompt_tokens_stats={pt_stats}")
    if ct_stats: print(f"[tokens] completion_tokens_stats={ct_stats}")
    if tt_stats: print(f"[tokens] total_tokens_stats={tt_stats}")
    if prompt_tokens_missing: print(f"[tokens] prompt_tokens_missing={prompt_tokens_missing}")
    if completion_tokens_missing: print(f"[tokens] completion_tokens_missing={completion_tokens_missing}")
    if total_tokens_missing: print(f"[tokens] total_tokens_missing={total_tokens_missing}")


if __name__ == "__main__":
    main()