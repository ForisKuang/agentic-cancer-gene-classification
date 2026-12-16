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
Absent attachments and inaccessible runs answer 404. A corrupt stored record returns a generic 503. Never put IDs in URLs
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
  `protein_change`, `vaf` (0–1), `chromosome`, `genome_build`, `start` and `end`
  (positive integers). Origin is somatic, germline or unknown. The count of
  excluded Wildtype, LOH and None MAF rows is `mutations.excluded_count`.
  Chromosomes 23 and 24 and lowercase x and y normalize to X and Y. CHRX and CHRY normalize to chrX and chrY. Empty, NA and dot mean missing. NCBI_Build supplies genome_build.
  Empty and NA protein changes are missing. For TERT MAF rows classified
  as `5'Flank`, a missing change becomes `Promoter`. The OncoKB query uses
  [the annotator’s exact TERT alteration, `Promoter Mutation`](https://github.com/oncokb/oncokb-annotator/blob/77521cd2fc568422d87d84b73c24ca65b670a8e4/test_Annotation.py).
- `cnas.findings` entries contain `gene`, `change` and optional numeric `value`.
  Discrete 2, 1, −1 and −2 map to `amplification`, `gain`, `shallow_deletion`
  and `deletion`. A discrete −1.5 also means deletion and retains its value.
  A numeric value must agree with its call. Zero (`neutral`) establishes
  coverage. Ignore NA (`not_assessed`) rows. All NA leaves coverage unknown.
  For CDKN2A, any p14ARF or p16/INK4A transcript row requires all non-NA
  calls to agree, including zero. A disagreement is `conflicting` and stays
  local. Only a gene-level or p16 call matching the merged change supports
  annotation. A p14ARF-only call stays local. JSON considers both
  `source_gene` and the entries in `sources`.
  Repeated literal symbols are errors. Different symbols for one gene merge
  independently of order. Equal calls collapse, including −1.5 and −2.
  One alteration takes precedence over placeholder zeros. The Samples tab
  shows merged `sources` with the original symbols and values. Disagreeing
  alterations, or differing CDKN2A transcript calls even when one is zero,
  are `conflicting` and never sent for annotation. For ERBB2, EGFR and MET,
  symbol/Entrez mismatches do not establish a headline call or coverage, and
  conflicts also appear as `conflicting` in the headline. Otherwise,
  the derived state is `amplified` on amplification, `not_amplified` for
  another call or explicit coverage in an assessed section, otherwise
  `not_assessed`. No coverage is inferred from panel name or missing rows.
- `svs.findings` entries contain `gene1`, optional `gene2`, `description`,
  `origin` (SOMATIC by default or GERMLINE), derived `fusion` (two distinct genes)
  and `sv_type` (DELETION, DUPLICATION, INSERTION, INVERSION, TRANSLOCATION
  or UNKNOWN). A supplied frame survives when the description has none.
  Disagreements set `frame_conflict`. The most cautious interpretation wins,
  in descending priority of antisense, out_of_frame, mid_exon, in_frame
  and unknown. The first three carry an annotation caution. Simple in-frame,
  out-of-frame and frameshift descriptions supply frame evidence. Direct
  “not in frame” and “non in-frame” mean out of frame. Mixed or otherwise
  negated wording adds a visible `frame_wording_unclear` caution without
  conflicting with a structured frame. With no other evidence the frame is unknown.
  An effective out_of_frame, antisense or mid_exon caution takes precedence
  over unclear wording. Display that caution with any level. Same-gene SVs retain their reported
  type locally and use DELETION with functionalFusion false in OncoKB, per
  [the official annotator](https://github.com/oncokb/oncokb-annotator/blob/77521cd2fc568422d87d84b73c24ca65b670a8e4/AnnotatorCore.py#L2017).
  For other reported types, `queried_as_deletion` adds a caution beside the level.
- `msi` and `coverage_qc` have text values, `tmb` nonnegative mutations/Mb,
  and `tumour_purity` a fraction from 0 to 1. Each uses `status` and `value`. An assessed metric requires a value.

### Table conversion and lifecycle

Use UTF-8 tab-separated [cBioPortal data files](https://docs.cbioportal.org/file-formats/)
with gene symbols. For MAF use Tumor_Sample_Barcode, Hugo_Symbol,
Variant_Classification, HGVSp_Short where available, optional Chromosome,
Start_Position and End_Position. VAF comes from VAF/vaf or t_alt_count
divided by t_depth or the sum of t_alt_count and t_ref_count. Discrete CNA
uses Hugo_Symbol and a sample column, or Hugo_Symbol, Sample_Id and Value
for DISCRETE_LONG. NA leaves coverage unknown. SV uses Sample_Id, SV_Status,
one or both of Site1_Hugo_Symbol and Site2_Hugo_Symbol, and optional
Event_Info. Description redaction covers DMP identifiers, patient codes with hyphens or underscores and singular or plural MRN labels while preserving breakpoints, including digits immediately following bp, bp_, chromosome arms and dup. Annotation
is never used as a description. Only exact sample matches are imported. Each file must match, so use
JSON for a negative with no rows. Entrez_Gene_Id (including site-prefixed IDs) resolves
offline with the active RNA bundle for absent and retired symbols. For
retired symbols without a usable ID, only unique previous-symbol mappings
from the shipped HGNC table are accepted. Unresolved Entrez-only rows are
rejected with the line number. Mapped symbols retain `source_gene`,
`source_gene1` or `source_gene2`, or `coverage_sources` for mapped zeros.
Only exact, case-insensitive p14ARF or p16 transcript names can establish
CDKN2A identity without an ID or HGNC mapping. An ARF or P14 substring can
withhold annotation only for a target already resolved to CDKN2A. An exact
transcript with a contradictory Entrez ID retains the mapped gene and source
name, stays local and supplies no coverage or amplification evidence.
An approved symbol with a contradictory resolved Entrez ID stays local
(`gene_id_mismatch`). For mutations and either SV partner, Entrez 1029
accepts only a missing symbol, CDKN2A, explicit p16/INK4A names (including p16-INK4A) or recorded
HGNC previous symbols. Other names remain local with `gene_id_mismatch`
or `p14arf_reading_frame` for ARF or p14 names. Retired symbols resolving to other genes, such as NARFL and ARF4L, retain their HGNC mapping. A single such partner
prevents annotation of the entire SV.
Unsupported symbols, chromosomes and protein changes
remain local with a reason. The protein field accepts up to 16,384 characters
but only supported changes of at most 128 characters can leave the server.

The sample wire and expanded limits each apply across files, including gzip.
Tables use the sample reader's record, field and row budgets with up to 50,000
columns for wide matrices and 10,000 findings per section. Only the normalized
record is written, mode 0600, by atomic rename inside the existing private
run directory as `impact.json`. There is no extra database row. Run deletion
and retention remove it with the directory before dropping the run row.

Each PUT captures the current revision before parsing. The server saves the
validated attachment before calling OncoKB and writes annotations back only
if its revision still matches. Replacements and removals advance a private
random token in `.impact-revision`. A stale PUT returns 409. Refresh before
retrying. Interrupted annotations can remain pending until the next upload.
Shared storage must support POSIX directory flock across replicas and atomic
rename. Run deletion acquires the same lock during directory removal.

### Optional OncoKB

`EXPRESSION_CONTEXT_IMPACT_ONCOKB_ENABLED` defaults to false. Enabling it
also requires `ONCOKB_API_TOKEN`. The [official API](https://www.oncokb.org/swagger-ui/index.html)
receives POST requests under `/api/v1/annotate/` for
`mutations/byProteinChange`, `copyNumberAlterations` and `structuralVariants`.
Only the structured alteration and tumour type are submitted. See the
[endpoint definitions](https://github.com/oncokb/oncokb/blob/master/web/src/main/java/org/mskcc/cbio/oncokb/api/pub/v1/AnnotationsApiController.java)
and [official request models](https://github.com/oncokb/oncokb/tree/master/core/src/main/java/org/mskcc/cbio/oncokb/apiModels/annotation).
Outbound symbols must be on the shipped HGNC list, tumour types in the
[pinned OncoTree release](https://oncotree.mskcc.org/api/tumorTypes?version=oncotree_2026_11_20)
and protein changes in the supported single-letter grammar. The original
`oncotree_code` is preserved. The Samples tab shows the resolved
`oncokb_tumor_type` and counts by skip reason. The pinned precursor table
contains only retired codes with exactly one current successor. Unknown or
ambiguous codes prevent all requests. HTTP 400 batches are bisected under
the same deadline to isolate invalid alterations. Unrecognized
values stay private with a skip reason. Single-gene SVs repeat the same
partner in the request with functionalFusion false. At most 100 queries per
batch, four workers per upload, five-second HTTP timeouts, one retry on
transport errors, 429 or server errors, and a 30-second overall deadline.
All workers share a limit of 320 requests per upload, including retries
and splits. Completed results survive interruption. Remaining queries
receive `retryable: true` with reason `deadline` or `request_limit`. Exhausted
HTTP 429, 5xx and transport retries also leave retryable failures.
Each finding has an `oncokb` object with `status`, nullable `data_version`,
`oncogenic`, `highest_sensitive_level` and `highest_resistance_level`.
An `annotated` record may have no level. Disabled, tokenless, germline
and missing-protein queries remain `not_annotated`. Errors leave `failed`
findings in the saved record. Replacing the upload runs annotation again.
