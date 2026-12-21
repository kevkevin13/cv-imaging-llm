# Coronary Angiography LLM Pipeline

A research software pipeline for transforming free-text invasive coronary angiography reports into a structured, report-level registry. It implements the detection and phenotype extraction prompts from the original cath LLM pipeline, followed by parallel API processing and structured CSV generation.

**Status (v0.2.1):** This release provides a reproducible, end-to-end pipeline for LLM-based coronary angiography registry development. The implementation has passed synthetic end-to-end testing with Azure OpenAI, including parallel processing, automatic retries, schema validation, resumability, and compatibility with the original registry format. Further clinical reproducibility and large-scale performance testing are planned.

**Development and contributions:** Developed by the Fahed Lab at Massachusetts General Hospital and the Broad Institute, with contributions from Akl Fahed, Kelvin Supriami, Jennifer L. Halford, and Jose Roberto Tello-Ayala.

## 1. Repository contents

| File | Role |
|---|---|
| `scripts/01_prepare_reports.py` | Convert CSV or RPDR TXT exports to `reports.jsonl` |
| `scripts/02_build_detect_requests.py` | Build coronary angiography detection requests |
| `scripts/03_build_extract_requests.py` | Select eligible reports and build phenotype extraction requests |
| `scripts/04_parallel_processor.py` | Execute either stage asynchronously; validate, retry, and resume |
| `scripts/05_build_cath_table.py` | Convert validated extracted JSON into the structured CSV |
| `scripts/common.py` | Shared configuration, identity, validation and file utilities |
| `config.example.yaml` | Configurable paths, models, endpoints, thresholds and API limits |
| `requirements.txt` | Tested Python package versions |
| `examples/` | Fully synthetic CSV and RPDR examples, plus mock expected output |
| `tests/test_pipeline.py` | Offline integration and failure-recovery test |
| `tests/test_registry_compatibility.py` | All-column regression against the original CSV converter |
| `tests/legacy_fixture.json`, `tests/legacy_expected.csv` | Synthetic extraction fixtures and frozen original CSV output |
| `docs/registry-format.md` | JSONL structure, CSV mapping and compatibility notes |

Workflow:

```text
CSV / RPDR TXT
    -> reports.jsonl
    -> detect_requests.jsonl
    -> detect_results.jsonl
    -> extract_requests.jsonl
    -> extract_results.jsonl
    -> cath_table.csv
```

The same parallel processor handles both LLM stages. This initial package ends at the extracted report-level registry; it does not calculate Gensini scores, disease categories, or other downstream R-derived phenotypes.

## 2. Installation

Use Python 3.11 or later (the development test environment uses Python 3.13). From the repository root, create an isolated environment and install dependencies. Install packages in an institutionally approved environment before accessing clinical reports. If Internet access is restricted, use your institution's approved package mirror or preinstalled environment.

**Windows PowerShell**

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item config.example.yaml config.yaml
```

**Linux/macOS**

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp config.example.yaml config.yaml
```

If PowerShell activation is restricted, use `.\.venv\Scripts\python.exe` instead of `python` in the commands. Optional Azure Key Vault authentication requires `azure-identity` and `azure-keyvault-secrets`. Optional offline tokenizer loading requires `tiktoken` and an approved local `cl100k_base.tiktoken` file. Those optional dependencies are not included in the base environment or the offline test.

## 3. Prepare the input

### Option A: Standard CSV (recommended for collaborators)

One row per report. UTF-8 CSV with header; use normal CSV quoting for commas, quotes and multiline text. Identifiers are treated as strings. The default mapping is:

| CSV column | Required? | Standardized metadata |
|---|---|---|
| `report_id` | Yes | `report_id` |
| `report_text` | Yes | `text` |
| `patient_id` | Optional | `EMPI` |
| `hospital` | Optional | `MRN_Type` |
| `report_date` | Optional | `Report_Date_Time` |
| `report_description` | Optional unless description screening enabled | `Report_Description` |
| `mrn` | Optional | `MRN` |
| `epic_pmrn` | Optional | `EPIC_PMRN` |

Change `input.columns` in `config.yaml` to match your own headers. Prefer study-specific pseudonymous report and patient identifiers. Dates may be ISO `YYYY-MM-DD` or the original RPDR US date/time format. Missing optional metadata becomes blank; a report with no ID or text is counted and excluded. Multiple records with the same report ID are kept as distinct input rows; duplicate clinical encounters are not automatically adjudicated.

For the first test, use `examples/synthetic_reports.csv` (five fictional reports). For a real pilot, create a small approved local CSV of 10–20 reports, including diagnostic, PCI, incomplete and noncoronary examples. Keep this file outside Git and set `input.path` to it.

### Option B: RPDR-format free-text files

Set `input.format: rpdr` and `input.path` to a single TXT file or directory of TXT files. The original metadata order is:

```text
EMPI|EPIC_PMRN|MRN_Type|MRN|Report_Number|Report_Date_Time|Report_Description|Report_Status|Report_Type|Report_Text
```

A report consists of a metadata header with the initial text in field 10, followed by any continuation lines, and normally terminated by `[report_end]` on its own line. The parser also flushes on a new valid header or EOF. The header must contain a nonempty report number and recognizable US or ISO date; the body retains any additional pipes. Unrecognized text outside a report fails rather than silently discarding records. See `examples/synthetic_rpdr.txt`. This parser is a reconstruction of the historical format; test it against your actual approved export before a full run. CSV is the recommended cross-institutional format.

Both modes produce `reports.jsonl`, one JSON object per line, with `report_id`, `source_file`, `metadata`, and `text`. The JSONL file is immutable within a run; do not reorder, append, edit or deduplicate it manually after generating requests.

## 4. Configure the API and run directory

Edit `config.yaml`. Paths are relative to the configuration file (absolute paths are supported). `work_dir` is a separate directory for each dataset/model/prompt configuration; for example `work/pilot_synthetic` or `work/pilot_local_20`.

For both `detect` and `extract`, set the actual Azure deployment name (`model`) and the full institutionally approved Chat Completions URL (`request_url`), including the approved API version. These settings must correspond to the same deployment. The example URLs are placeholders and **will not work until replaced**. The request uses `response_format: json_schema`, `seed`, `n`, `max_completion_tokens`, and stage-specific reasoning/temperature settings; confirm that your endpoint accepts them. Do not silently remove unsupported settings: record any changes and revalidate. Other Chat Completions-compatible providers can use `auth: bearer` if supported, but are not validated here.

| Original scientific setting | Detection | Extraction |
|---|---|---|
| Deployment name in supplied scripts | `gpt-5-nano` | `gpt-5.2` |
| Report text limit (characters) | 12,000 | 14,000 |
| Maximum completion tokens | 10,000 | 20,000 |
| Reasoning effort | `low` | `none` |
| Temperature | Not supplied | 0 |
| Eligibility | — | `is_cath=true` and confidence >= 0.68 |
| Response format | JSON schema | JSON schema |

The example seed is 12345; verify against your production records for exact reproduction. `description_filter: false` is the pilot default to avoid silently excluding reports at a new institution. Set it to `true` to use the original MGB description allowlist or provide your own `report_descriptions` list after local review. Matching is case-sensitive with whitespace normalization, as in the original builder. Metadata-screened reports are not classified by the LLM.

Configure `requests_per_minute`, `tokens_per_minute`, `concurrency`, `max_attempts` and `timeout_seconds` to your deployment quota. The default token estimator uses UTF-8 byte length plus reserved completion tokens (a deliberately conservative heuristic, not billing). For offline tokenizer support, set `tokenizer_file` to the locally approved file and install `tiktoken`. Every request must fit the configured token budget; the processor fails before API calls if one does not fit. Rate limits are per invocation, not shared across concurrent runs; do not launch multiple jobs against the same quota without coordinating limits.

**Authentication:** set the environment variable `CATH_API_KEY` (or the stage-specific `api_key_env` you configure) securely. Do not put a key into YAML or command history. Example PowerShell session (works without PowerShell 7):

```powershell
$secureKey = Read-Host 'Approved API key' -AsSecureString
$env:CATH_API_KEY = [System.Net.NetworkCredential]::new('', $secureKey).Password
Remove-Variable secureKey
```

Bash:

```bash
read -rsp 'Approved API key: ' CATH_API_KEY; echo
export CATH_API_KEY
```

Alternatively, set `keyvault_name` and `keyvault_secret_name` with `DefaultAzureCredential` already configured by your institution, and install optional Azure dependencies. Environment key takes precedence. Never commit actual credential files or sensitive deployment details.

## 5. Offline test (no real API calls)

```bash
python -m unittest discover -s tests -v
```

The test uses a loopback HTTP mock and synthetic reports, not a real LLM. It checks CSV/RPDR conversion, both request stages, asynchronous out-of-order results, invalid schema output, a simulated HTTP failure, interruption recovery, identity-based resume, final CSV values, and report linkage mismatch detection. It is a software smoke test, not a clinical accuracy assessment. Local loopback networking must be permitted for this test.

## 6. Run the first live pilot

Start with the five synthetic reports and a fresh run directory. Execute each command individually; proceed only after the preceding stage succeeds. Commands work in PowerShell and Bash from the repository root.

```bash
python scripts/01_prepare_reports.py --config config.yaml
python scripts/02_build_detect_requests.py --config config.yaml
python scripts/04_parallel_processor.py --config config.yaml --stage detect
python scripts/03_build_extract_requests.py --config config.yaml
python scripts/04_parallel_processor.py --config config.yaml --stage extract
python scripts/05_build_cath_table.py --config config.yaml
```

The processor automatically resumes: rerun the same command with the same config/work directory if there are unresolved requests. Do not delete prior successful results. If the processor was forcibly terminated and a `detect.lock` or `extract.lock` remains, verify no process is using that work directory before removing the corresponding stale lock and restarting. By default the final registry is only generated once every queued extraction has a schema-valid completion. An explicit `--allow-partial` exports a separately named partial registry (see below). The extraction builder similarly requires every queued detection to be complete. Output records are not ordered by request order; linkage is by request identity and original input line. A response may be billed again if the API completed but the local result was not written before an interruption.

For a limited detection-only smoke test on a bigger input, use `--limit 20` on step 2, in a **fresh** work directory; this selects the first 20 passing metadata screening, not a random sample. A preselected small CSV is preferable. For another batch or any changed input, prompt, model, endpoint or scientific setting, choose a new work directory and run the sequence from step 1. Never combine results from separate work directories.

## 7. Review outputs

All output files go to `work_dir`:

| Output | Contents |
|---|---|
| `reports.jsonl` | Standardized input reports |
| `detect_requests.jsonl` / `extract_requests.jsonl` | API request bodies plus local metadata |
| `detect_results.jsonl` / `extract_results.jsonl` | Append-only ledger: `[request, response, local_metadata, diagnostic]`; may contain failed attempts |
| `prepare_summary.json` | Input, accepted, excluded counts |
| `detect_queue_summary.json` | Input, metadata/limit exclusions, requests queued |
| `detect_processing_summary.json` | Total requests, prior validated responses, new successes, unresolved |
| `extract_queue_summary.json` | Classification labels, eligible and below-threshold counts |
| `extract_processing_summary.json` | Extraction success and unresolved counts |
| `cath_table.csv` | Report-level structured registry, original v1.3 table columns |
| `cath_table_audit_na.csv` | Optional missing-field audit, includes parsed JSON; treat as sensitive |
| `registry_summary.json` | Validated extraction count and registry row count |

Important output fields: `Report_ID`, `EMPI`, `Hospital`, `Date_of_Cath`, `Dominance`, vessel/segment stenosis percentages (`LMperc`, `anyLADperc`, `proxLADperc`, etc.), `*_extrapolated` flags, morphology, `PCI`, `Stent_Deployment`, `ISR`, `Reason_for_Cath`, `Procedure_Classification`, `Planned_PCI`, binary CABG/SCAD/vasospasm/microvascular/CTO flags, lesion descriptions, source line and cache key. The table retains the original logic for segment maxima and tri-state fields. A blank stenosis is not 0%; it means no value was available from the accepted extraction. A 0% may be derived from the prompt's normal/zeroing conventions, not necessarily a directly measured value. The raw extraction JSON retains lesion-level details not fully represented in the flat table.

For the synthetic pilot, expect approximately the following if the model follows the prompts (inspect any discrepancies):

| Report | Expected detection | Key expected extraction |
|---|---|---|
| SYN001 | cath | Proximal LAD 80%, no PCI |
| SYN002 | cath | Normal coronaries; stenosis 0% |
| SYN003 | rhc_only | No extraction |
| SYN004 | incomplete | No extraction |
| SYN005 | cath | Mid RCA 90%, PCI true, left system not injected (NULL) |

The files `examples/expected_cath_table.csv` and `examples/expected_extraction.jsonl` are generated from the offline mock responses, not a live model. They illustrate the output format. With the mock responses, exactly 5 detection requests and 3 extraction requests succeed, yielding 3 registry rows. The real model may produce different outputs; manually check each synthetic and pilot report against its extracted fields before scaling. In particular inspect missing vs zero stenosis, PCI history vs current procedure, indication, dominance and report linkage. Do not use schema validity as a proxy for clinical correctness.

## 8. Data governance and release notes

Use only your institution's approved infrastructure, model endpoint, data-use permissions and retention policy. The processor removes the local metadata object from API requests, but **report text, report ID and a text hash remain in the prompt**. Text may contain identifying information. Every intermediate file, audit file, and final CSV is potentially sensitive; store in a restricted directory. Do not upload real reports, API results, screenshots, logs, patient identifiers, or credentials to GitHub. `.gitignore` is a convenience, not an access control; inspect staged files before committing. The demo data are fictional.

Compared with the supplied historical production scripts:
- Preserved the detection system prompt and extraction system prompt/schema from the supplied historical Python scripts exactly, except the detection JSON schema now permits `incomplete` as agreed. The original extraction script includes vasospasm and microvascular disease flags in addition to CABG, SCAD and CTO; both are retained. The shorter manuscript prompt transcription omitted those two rules.
- Replaced line-count resume with identity-based resume, using a SHA-256 fingerprint of payload, local metadata and endpoint; only successful nontruncated responses that pass local schema validation are cached. Failures remain auditable and are retried on restart.
- Replaced Windows/institution-specific paths with YAML configuration and a portable input converter. Retained original character limits and extraction threshold. The RPDR parser was reconstructed from the historical metadata format, not copied verbatim.
- Require report ID, line position and text hash consistency before extraction. Validate completion before passing stages. Retain all input rows with repeated report IDs rather than collapsing solely by ID.
- Retained original flat-table clinical transformation logic, adding ISO date parsing and completeness enforcement. This does not revalidate scientific accuracy.
- Batch parallelism is implemented with bounded asynchronous workers and a single append-only ledger per stage; no separate file-splitting/merging scripts are required. The five-report Azure smoke test succeeded; large runs of this revised implementation have not yet been benchmarked.

Before a public release, obtain institutional approval, confirm the exact production versions/settings against the manuscript, compare local pilot outputs against the original pipeline, benchmark on realistic volume, and add the approved license, citation and author information. No license is asserted in this draft.

## v0.2 — Diagnostics and partial export

Existing v0.1 run directories remain compatible when the original configuration is preserved: request payloads, schema, identity algorithm and ledger layout are unchanged. Stop all processing before replacing scripts. Keep the local `config.yaml` and work directory unchanged; do not regenerate requests to resume. Replace `scripts/04_parallel_processor.py`, `scripts/common.py`, and `scripts/05_build_cath_table.py` together.

Before installing packages in restricted environments, check the existing environment and run the offline test. The MGB pilot passed the offline test under Python 3.12.5, aiohttp 3.10.3, PyYAML 6.0.2 and jsonschema 4.23.0. The subsequent v0.2 live synthetic pilot succeeded in that VM without a successful package upgrade. The pinned development requirements remain unchanged; do not force an upgrade of institutional packages. Optional authentication/tokenizer dependencies may already be installed. To inspect installed versions without downloading packages, run `python -m pip show aiohttp PyYAML jsonschema azure-identity azure-keyvault-secrets tiktoken` and `python -m pip check`. A restricted package mirror may refuse newer versions; use your institution-approved environment rather than bypassing the mirror.

For each stage, `progress_every_seconds` defaults to 60 (0 disables the heartbeat); `rate_limit_cooldown_seconds` defaults to 15. HTTP 429 pauses new requests across the workers in the same invocation, honoring longer Retry-After or retry-after-ms values. In-flight calls are not canceled. Timestamped request starts, retries, sanitized HTTP error codes, schema paths, truncation and progress go to the console and `<stage>_processing.log`. The summary reports `peak_in_flight`, observed token usage (including rejected responses when usage is supplied), and invocation throughput. These are not billing totals. `attempt_errors` preserves sanitized errors in each new ledger record. `<stage>_unresolved_requests.csv` lists the currently unresolved request identities and latest errors. Each invocation resets the usage and peak-concurrency counters, while the text log is appended. Earlier generic errors cannot be reconstructed; retry to obtain new diagnostic details. Do not share logs or ledgers publicly.

Resume with the same config:

```powershell
python scripts/04_parallel_processor.py --config config.yaml --stage extract
```

If unresolved requests remain, inspect `extract_processing.log` and `extract_unresolved_requests.csv`. Do not modify schema, model parameters or request identities to force a pass.

Strict export remains the default. To inspect the valid subset after processing stops:

```powershell
python scripts/05_build_cath_table.py --config config.yaml --allow-partial
```

If incomplete, this writes `cath_table_partial.csv`, `registry_partial_unresolved_requests.csv`, and `registry_partial_summary.json` (and a partial missingness audit if applicable). It does not overwrite the full registry. The completeness denominator is the queued extraction requests, not all original reports. After resolving failures, run the standard export command; older partial snapshots may remain and should not be used as the final registry. Do not export while processing is running.

## v0.2.1 — Registry compatibility release

No changes to the runtime scripts, request identities, prompts or model schemas relative to v0.2. This release adds documentation and a frozen CSV regression fixture generated by the final historical `build_cath_table.py` using four fictional extraction objects. The offline test checks equality of all 64 column names, their order and all values after converting the same extraction objects from the new four-element JSONL ledger. The new converter sorts by input line; comparison with historical exports may require sorting by the same key.

Live v0.2 pilot, December 21, 2026 (MGB Windows VM, five synthetic inputs): detection 5/5 valid, 3 eligible for extraction, 3/3 valid extractions after one schema-validation retry, 3 CSV rows, zero unresolved requests, and a repeat extraction invocation made zero API calls. Peak in-flight requests were 2 for detection and 3 for extraction. These observations were recorded from the operator's console output; the v0.2.1 package was tested offline, not separately rerun against Azure.

The legacy table remains schema version `v1.3`. Numeric PCI fields are optional in the unchanged extraction schema, but if present must have their specified numeric types; JSON null is not accepted for those fields. Do not change the schema merely to accept a failed response. See [registry format](docs/registry-format.md) for the exact mapping and limitations.

To publish an update to an existing GitHub repository, extract the ZIP locally and copy its contents (including hidden `.gitignore` and `.env.example`) into the repository root, replacing tracked pipeline files. Retain your private `config.yaml` and work directories locally; never upload them. Review the diff and staged files before committing. A new collaborator should copy `config.example.yaml` to `config.yaml`, configure an approved endpoint, and use a fresh work directory.
