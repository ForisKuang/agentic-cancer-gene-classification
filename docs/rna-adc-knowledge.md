# RNA subtypes and ADC targets

`src.expression_context.adc_knowledge` provides workbook-backed annotations
for report consumers. The v1 package data contains the source workbook, a JSON
snapshot with its SHA-256 digest, and a separate bladder lineage supplement.

- `get_cancer_type("BLCA")` resolves cancer names, IDs and TCGA cohorts and
  exposes the subtype records, pan-target rows and source notes.
- `subtype_markers("Bladder", "Neuroendocrine-like")` returns typed markers with
  direction and the original token text.
- `lineage_panel("Bladder")` groups expression genes by shared class and local
  subtype. Each marker includes provenance. Bladder's neuroendocrine group
  includes DLL3 and SEZ6 from the shared class plus NCAM1 from the curated
  supplement. The bladder luminal group includes supplemental FOXA1 and UPK1A.
- `adc_targets("EG")` returns pan, fixed, subtype, class-linked and any-cancer
  targets. Fixed targets use the pan rows when present and the local subtype
  targets otherwise. The esophagogastric fallback gives CLDN18, ERBB2, MET and
  EGFR. The any-cancer union includes DMT entries and their submitted tissue
  and notes. DMT entries explicitly flagged as non-ADC or ligands are omitted.

Each target tier uses the highest-ranked named program in the snapshot:
`approved_this_cancer`, `approved_other`, `late_stage`, `clinical_activity`,
or `discontinued_preclinical`. A target with only an ungraded index entry
receives the last tier. Approval tiers summarize cancer-level indications
including HER2 IHC 3+ solid tumors. Product-specific eligibility, indication
text and trial outcomes are retained in the source evidence. The tiers are
annotations for a report and confer no individual treatment eligibility.

The snapshot contains cancer and subtype records, cross-cancer classes with
resolved member links, an ADC catalog and an `unresolved_tokens` report. Each
report entry gives the sheet, row, field and original fragment. Group descriptions
such as “low endothelial genes” remain in that report. Named examples extracted
from those fragments can also appear among the markers. Recognized gene
families, non-gene markers and genomic events have their own marker kinds.
Cross-references like “See pan-B row” remain in the evidence notes.

Regenerate from the package workbook with Python's isolated mode:

```sh
python -I scripts/convert_rna_adc_knowledge.py
```

The converter reads workbook XML with the standard library and leaves formulas
and external relationships unevaluated. The curated subtype joins and named
drug mappings refer to this version of the workbook.
