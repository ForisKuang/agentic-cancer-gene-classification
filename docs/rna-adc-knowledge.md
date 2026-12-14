# RNA subtypes and ADC targets

`src.expression_context.adc_knowledge` provides workbook-backed annotations
for report consumers. The v1 package data contains the source workbook, a JSON
snapshot with its SHA-256 digest, a bladder lineage supplement, and
`modality_overrides.v1.json` with provenance for manual classifications.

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

Each target tier uses the highest-ranked program with `modality="adc"`:
`approved_this_cancer`, `approved_other`, `late_stage`, `clinical_activity`,
or `discontinued_preclinical`. `no_adc` is tier zero. It applies to
non-ADC-only targets and to entries with candidate evidence but no classified
ADC program. Programs with status `unknown` explicitly map to `no_adc`. A `discontinued`
classification for an older program can reflect limited or negative source
evidence. The program's `status_basis` indicates whether the workbook reports
formal discontinuation. `late_stage` identifies a program's development phase,
independent of the cancer associated with a DMT row. For example, the ITGB6
bladder note maps to sigvotatug vedotin, whose phase 3 evidence is in NSCLC.

The tumor-agnostic trastuzumab deruxtecan approval surfaces its HER2 IHC 3+
condition through `ADCTarget.approval_conditions` and the program record.
Pivekimab sunirine remains approved for BPDCN, which has no entry in the
workbook cancer taxonomy. The Leukemia entry covers AML and B-ALL and receives
no BPDCN-specific approval mapping.

`load_knowledge().adcs` and `load_knowledge().other_programs` expose typed
programs with modality and provenance. In the target union, each target
exposes its `adcs` and `other_modalities` programs. The panel's
`other_modalities` contains non-ADC-only targets with tier `no_adc`, including
ROBO1 and ITGB1. A gene-only DMT entry can contribute candidate provenance.
Explicit non-ADC classifications take precedence over ungraded DMT entries.

The snapshot contains cancer and subtype records, cross-cancer classes with
resolved member links, an ADC catalog and an `unresolved_tokens` report. Each
report entry gives the sheet, row, field and original fragment. Group descriptions
such as “low endothelial genes” remain in that report. Named examples extracted
from those fragments can also appear among the markers. Recognized gene
families, non-gene markers and genomic events have their own marker kinds.
Cross-references like “See pan-B row” remain in the evidence notes. The
`normalization_fragments` report records prefixes, suffixes and parenthetical
text removed during parsing. Each entry retains its original fragment and
sheet/row provenance. Every expression gene is checked offline against the
bundled HGNC approved-symbol list derived from the repository's pinned HGNC
snapshot. The converter rejects a workbook checksum mismatch and records the
digest of the DMT index used to generate the snapshot.

Regenerate from the package workbook with Python's isolated mode:

```sh
python -I scripts/convert_rna_adc_knowledge.py
```

The converter reads workbook XML with the standard library and leaves formulas
and external relationships unevaluated. The curated subtype joins and named
drug mappings refer to this version of the workbook.
