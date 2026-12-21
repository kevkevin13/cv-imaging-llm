# Registry format and backward compatibility

The CSV uses the historical `v1.3` 64-column schema. The extraction response format (the entire nested JSON schema object) is unchanged from the supplied final extraction builder. The transport ledger is not the same as the old three-element JSONL format: each line is `[request_body, response_body, local_metadata, diagnostic]`. The clinical object is still JSON text at `response_body.choices[0].message.content`. `diagnostic.status` must be `success`, request identity must match, and the response must be complete and schema-valid before export. Retry failures can remain in the ledger; they do not become registry rows. `examples/expected_extraction.jsonl` is an illustrative simplified fixture, not an API ledger.

## Mapping

| JSON source | CSV destination / rule |
|---|---|
| Local metadata | `Report_ID`, `EMPI`, `EPIC_PMRN`, `MRN`, `Hospital` (MRN_Type), `Date_of_Cath` (report date), `extract_cache_key`, `input_line_no` |
| `dominance_overall` | `Dominance`; string `null` becomes blank |
| Five top-level special flags | Same names; integer 0/1; no default forcing |
| `vessels.LM.stenoses`, `vessels.RAMUS.stenoses` | `LMperc`, `RAMUSperc`: maximum lesion percent |
| `vessels.{LAD,LCX,RCA}.segments.{Prox,Mid,Dist,Branch}` | Segment percentages are maxima of their lesion lists; `any*perc` is the maximum across all four segments |
| Lesion `extrapolated` | Segment/vessel flag true if any lesion tied at the relevant maximum is extrapolated |
| `vessel_level_findings` | Explicit nonvisualization phrases override numeric stenosis values to blank for that vessel, as in original converter |
| Vessel `morphology` | Deduplicated, sorted comma-separated terms; `Not_Stated` fallback |
| `pci.performed`, `pci.stent_deployed` | `PCI`, `Stent_Deployment`; booleans, not forced from report text |
| `pci.procedures` | `PCI_details`: original formatted text with vessel, segment, target, procedure/type, device, stent dimensions (when both supplied), integer residual percent, result |
| `isr.present`, `isr.lesions` | `ISR` (true/false/blank), `ISR_details` |
| `reason_for_cath.category` | `Reason_for_Cath`; nullish values blank |
| `procedure_classification`, `planned_pci` | `Procedure_Classification`, `Planned_PCI` |
| Lesion location, percentage and descriptors | `lesion_descriptions` (positive stenoses only, original formatting) |
| Constant / conversion error | `schema_version` = v1.3; `error` blank on successful exports |

The flat table is intentionally lossy: individual lesion objects, balloon dimensions/pressures, stent pressures, and other optional PCI details do not all get separate CSV columns. Preserve the raw extraction ledger locally for future analyses. No new clinical columns are introduced. Empty stenosis cells must not be converted to zero. The original converter's defensive parsing helpers are retained, but the validated pipeline rejects schema-invalid outputs before conversion (including misplaced top-level fields that the legacy converter could sometimes salvage). Dates are now also accepted in ISO format. A repeated report ID alone is not grounds for deduplication; the current run uses validated request identities and input lines. The historical `error` column is retained for compatibility but failed rows cannot be included in a complete or partial validated registry.

## Verification

The frozen `tests/legacy_expected.csv` was produced by executing the user-supplied final legacy converter against four fictional objects in its historical three-element ledger format, with synthetic identifiers and US-format dates. The new regression wraps the same objects in the current four-element ledger (out of order) and compares the complete ordered CSV, including all headers and every cell. It covers zero and missing vessels, maximum ties, extrapolation, morphology, branch lesions, stent dimensions, residual 0%, ISR true/false/null, indication missingness, and all five disease flags. It is a software compatibility test, not evidence of identical LLM outputs or clinical accuracy.

## Exact column order

```text
schema_version, Report_ID, EMPI, EPIC_PMRN, MRN, Hospital, Date_of_Cath, Dominance, cabg_present, scad_present, vasospasm_present, microvascular_disease_present, chronic_total_occlusion_present, LMperc, LM_morphology, LMperc_extrapolated, anyLADperc, LAD_morphology, anyLADperc_extrapolated, proxLADperc, proxLADperc_extrapolated, midLADperc, midLADperc_extrapolated, distLADperc, distLADperc_extrapolated, branchLADperc, branchLADperc_extrapolated, anyLCXperc, LCX_morphology, anyLCXperc_extrapolated, proxLCXperc, proxLCXperc_extrapolated, midLCXperc, midLCXperc_extrapolated, distLCXperc, distLCXperc_extrapolated, branchLCXperc, branchLCXperc_extrapolated, anyRCAperc, RCA_morphology, anyRCAperc_extrapolated, proxRCAperc, proxRCAperc_extrapolated, midRCAperc, midRCAperc_extrapolated, distRCAperc, distRCAperc_extrapolated, branchRCAperc, branchRCAperc_extrapolated, RAMUSperc, RAMUS_morphology, RAMUSperc_extrapolated, PCI, PCI_details, Stent_Deployment, ISR, ISR_details, Reason_for_Cath, Procedure_Classification, Planned_PCI, error, extract_cache_key, input_line_no, lesion_descriptions
```
