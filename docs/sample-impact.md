# Paired IMPACT DNA (Samples tab)

Open **IMPACT DNA** on an RNA run. Enter the exact DNA sample ID, OncoTree
code and an explicit pairing decision. Choose one JSON record or one or more
cBioPortal tables. Saving replaces the whole attachment. Removing DNA leaves
the RNA run intact. No report is rendered here.

Under `/v1/expression-context/samples/{run_id}/impact`, use GET to read the
record, DELETE to remove it (204), and PUT with multipart fields
`impact_sample_id`, `oncotree_code`, `pairing`, optional `assay` and
`panel_version`, and file parts `json` or any of `maf`, `cna`, `sv`.
Pairing must be `same_specimen_confirmed` or
`same_patient_specimen_unconfirmed`. Different recognizable numeric P or
TCGA patient prefixes reject a pair. Matching names never confirm one.
The server records the authenticated curator's email and UTC time on every
save. The sample routes' role, ownership, same-origin and cache rules apply.
Absent attachments and inaccessible runs answer 404. Never put IDs in URLs
or feedback. Raw uploads and filenames are discarded.

### JSON schema version 1

Minimal example with explicit negative mutations, covered CNA targets and
an unassessed SV section (omission has the same meaning as unassessed).

```json
{
  "schema_version": 1,
  "impact_sample_id": "SYNTHETIC-DNA",
  "mutations": {"status": "assessed", "findings": []},
  "cnas": {
    "status": "assessed",
    "covered_genes": ["ERBB2", "EGFR"],
    "findings": [{"gene": "ERBB2", "change": "amplification", "value": 2}]
  },
  "svs": {"status": "not_assessed"},
  "tmb": {"status": "assessed", "value": 4.5}
}
```

The canonical type is `sample_impact.ImpactRecord`. JSON requires the version
and matching sample ID. The server fills in `run_id` and form metadata
(duplicates must match), replaces `confirmed_by`, `confirmed_at` and
annotations, and derives `amplification`. A GET response can be re-uploaded.
Unknown fields are rejected. Every section has `status` of `assessed` or
`not_assessed`. Only assessed sections may contain results. An assessed
empty list is negative. Missing metrics are never zero.

- `mutations.findings` entries contain `gene`, `consequence`, optional
  `protein_change`, `vaf` (0–1), `chromosome`, `start` and `end` (positive integers).
- `cnas.findings` entries contain `gene`, `change` and optional numeric `value`.
  Discrete 2, 1, −1 and −2 map to `amplification`, `gain`, `shallow_deletion`
  and `deletion`. Zero establishes coverage only. For ERBB2, EGFR and MET,
  the derived state is `amplified` on amplification, `not_amplified` for
  another call or explicit coverage in an assessed section, otherwise
  `not_assessed`. No coverage is inferred from panel name or missing rows.
- `svs.findings` entries contain `gene1`, `gene2`, `description`, optional
  `origin` (SOMATIC by default or GERMLINE), `fusion` (boolean, default false)
  and `sv_type` (DELETION, DUPLICATION, INSERTION, INVERSION, TRANSLOCATION
  or UNKNOWN).
- `msi` and `coverage_qc` have text values, `tmb` nonnegative mutations/Mb,
  and `tumour_purity` a fraction from 0 to 1. Each uses `status` and `value`.

### Table conversion and lifecycle

Use UTF-8 tab-separated [cBioPortal data files](https://docs.cbioportal.org/file-formats/)
with gene symbols. For MAF use Tumor_Sample_Barcode, Hugo_Symbol,
Variant_Classification, HGVSp_Short where available, optional Chromosome,
Start_Position and End_Position. VAF comes from VAF/vaf or t_alt_count
divided by t_depth or the sum of t_alt_count and t_ref_count. Discrete CNA
uses Hugo_Symbol and a sample column, or Hugo_Symbol, Sample_Id and Value
for DISCRETE_LONG. NA leaves coverage unknown. SV uses Sample_Id, SV_Status,
Site1_Hugo_Symbol, Site2_Hugo_Symbol and Event_Info (fallback Annotation or
Class). Only exact sample matches are imported. Each file must match, so use
JSON for a negative with no rows. Entrez-only files and single-ended SVs
need conversion to the two-gene or symbol-based schema before upload.

The sample wire and expanded limits each apply across files, including gzip.
Tables use the sample reader's record, field and row budgets with up to 8192
columns for wide matrices and 10,000 findings per section. Only the normalized
record is written, mode 0600, by atomic rename inside the existing private
run directory as `impact.json`. There is no extra database row. Run deletion
and retention remove it with the directory before dropping the run row.

### Optional OncoKB

`EXPRESSION_CONTEXT_IMPACT_ONCOKB_ENABLED` defaults to false. Enabling it
also requires `ONCOKB_API_TOKEN`. The [official API](https://www.oncokb.org/swagger-ui/index.html)
receives POST requests under `/api/v1/annotate/` for
`mutations/byProteinChange`, `copyNumberAlterations` and `structuralVariants`.
Only the structured alteration and tumour type are submitted. See the
[endpoint definitions](https://github.com/oncokb/oncokb/blob/master/web/src/main/java/org/mskcc/cbio/oncokb/api/pub/v1/AnnotationsApiController.java)
and [official request models](https://github.com/oncokb/oncokb/tree/master/core/src/main/java/org/mskcc/cbio/oncokb/apiModels/annotation).
At most four workers per upload, five-second HTTP timeouts, one retry on
transport errors, 429 or server errors, and a 30-second overall deadline.
Each finding has an `oncokb` object with `status`, nullable `data_version`,
`oncogenic`, `highest_sensitive_level` and `highest_resistance_level`.
An `annotated` record may have no level. Disabled, tokenless, germline SV
and missing-protein queries remain `not_annotated`. Errors leave `failed`
findings in the saved record. Replacing the upload runs annotation again.
