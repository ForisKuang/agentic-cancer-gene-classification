# SYNTHETIC OncoTagger export fixture

Everything here is **invented** test data: gene symbols `SYNTHOT*`, HGNC IDs
`HGNC:9991xx`, PMIDs `9100xxxx`, NCT IDs `NCT9100xxxx`, drugs `synthdrug*`.
None of it is OncoTagger output. It mirrors the layout of
`oncotagger_outputs_<YYYYMMDD>.tar.gz` (see `src/pipeline/oncotagger_import.py`)
so the converter can be tested without the real export.

`build_tarball.py` packs this directory into `oncotagger_outputs_<date>.tar.gz`
under the top directory `oncotagger_outputs_<date>/`. The tests build it at
test time (tmp dir), placing the gene records BEFORE the TSVs to exercise the
converter's ordering handling, and include `tags/` and `site/` to prove they are
ignored.

What each gene exercises:

| Gene | triage.tsv headline | Record bucket | Exercises |
|---|---|---|---|
| SYNTHOT1 | Ib | II | headline wins over the record; a retracted abstract (PMID 91000009) in items and in basis lists |
| SYNTHOT2 | IIIa | III | alias-noise review flag; unrepresentable `GL:` ID |
| SYNTHOT3 (ncRNA) | IV | IV | bucket IV, no levels |
| SYNTHOT4 (pseudogene) | IIb | II | no HGNC ID; drug-label-driven alteration in basis_detail |

`tags/synthetic_tags.tsv` contains the marker `SYNTHETIC_TAG_MARKER_DO_NOT_LEAK`;
the tests assert it never appears in any emitted record.
