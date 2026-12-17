# Removing the expression-context module

The feature is self-contained by design (see `docs/expression-context.md`,
"Removability requirements"). This removes the ACGC *consumer* only; the
producer (`expression_stats/`, its workflows and its release bundles) has its
own removal notes in that directory.

1. **Delete the package**, which includes the "Expression stats" page, its
   static files (`src/expression_context/static/`, including the "Single"/"Batch"
   tabs, batch view, and the "Download CSV", "Download golden-set row", and
   "Download curator sheet row" controls), the cancer names mapping
   (`src/expression_context/sheet_cancer_names.json`), the persistent batch
   worker, and the CSV export and batch endpoints
   (`/v1/expression-context/genes/{gene}/export.csv`,
   `/v1/expression-context/genes/{gene}/curator-sheet.csv`,
   `/v1/expression-context/export.csv`, `/v1/expression-context/golden-set.csv`,
   `/v1/expression-context/batches`, `/v1/expression-context/batches/{id}`,
   `/v1/expression-context/batches/{id}/cancel`,
   `/v1/expression-context/batches/{id}/export.csv`,
   `/v1/expression-context/batches/{id}/golden-set.csv`,
   `/v1/expression-context/batches/{id}/curator-sheet.csv`):
   `git rm -r src/expression_context/`
   This includes the sample uploads (`src/expression_context/sample_runs/`,
   including its shipped Ensembl → HGNC table `ensembl_hgnc.tsv.gz`,
   the page's "Samples" tab and `/v1/expression-context/samples*`) and their
   analysis (`src/expression_context/sample_analysis/`; then also drop `numpy`
   from `pyproject.toml`, which nothing else uses).
   This includes `dmt_adc_index.json`, its read-only loader, and the page's
   DMT index and alteration-PMID controls. Also remove the standalone
   scripts: `git rm scripts/generate_dmt_adc_index.py scripts/expression_context_batch.py`.
2. **Delete the registration** in `src/main.py` — exactly two lines:
   - `from src.expression_context import register_expression_context`
   - `register_expression_context(app)  # optional module; ...`
3. **Delete the tests and their fixtures**:
   ```sh
   git rm tests/test_expression_context_*.py tests/expression_context_helpers.py
   git rm tests/expression_context_analysis_helpers.py
   git rm tests/frontend/test_expression_context_page.js tests/frontend/test_expression_context_samples.js
   git rm -r tests/fixtures/expression_context/
   ```
   (`test_expression_context_api.py`, `..._boundary.py`, `..._bundle.py`,
   `..._csv.py`, `..._fencing.py`, `..._hardening.py`, `..._lease.py`,
   `..._m3.py`, `..._nullable.py`, `..._releases.py`, `..._store_gate.py`,
   `..._tumor_gate.py`, `..._web.py`; the fixtures folder includes the
   method-m3 set in `tests/fixtures/expression_context/m3/`.)
4. **Delete the design and attachment docs** (optional):
   `git rm docs/expression-context.md docs/rna-sample-analysis.md docs/sample-impact.md`
5. **Drop the tables** (they only exist where the flag was ever enabled; the
   single-loader lease lives in a column of `expression_context_state`, and
   verdicts of the retired v1 literature gate are just rows of
   `expression_context_results` with `literature_gate = 'acgc_pipeline_v1'`,
   so there is nothing else to clean up):
   ```sql
   DROP TABLE IF EXISTS expression_context_batch_genes;
   DROP TABLE IF EXISTS expression_context_batches;
   DROP TABLE IF EXISTS expression_context_results;
   DROP TABLE IF EXISTS expression_context_stats;
   DROP TABLE IF EXISTS expression_context_aliases;
   DROP TABLE IF EXISTS expression_context_bundles;
   DROP TABLE IF EXISTS expression_context_state;
   DROP TABLE IF EXISTS expression_context_sample_runs;
   ```
   If sample uploads were enabled, also delete the `EXPRESSION_SAMPLES_DIR`
   directory (uploaded and normalized sample files).
6. **Remove the env** from the ArgoCD-managed k8s manifests / Helm values /
   `.env`: every `EXPRESSION_CONTEXT_*` variable — at least
   `EXPRESSION_CONTEXT_ENABLED`, `EXPRESSION_CONTEXT_NAV_TAB_ENABLED`, and any
   of `EXPRESSION_CONTEXT_RELEASES_REPO`, `EXPRESSION_CONTEXT_PINNED_BUNDLE_TAG`,
   `EXPRESSION_CONTEXT_GITHUB_TOKEN`
   (and its secret), `EXPRESSION_CONTEXT_REFRESH_INTERVAL`,
   `EXPRESSION_CONTEXT_REFRESH_ERROR_RETRY`, `EXPRESSION_CONTEXT_MAX_RELEASE_PAGES`,
   `EXPRESSION_CONTEXT_BUNDLE_PRUNE_GRACE`, `EXPRESSION_CONTEXT_REDIS_URL`,
   `EXPRESSION_CONTEXT_JUDGE_MODEL`, `EXPRESSION_CONTEXT_JUDGE_MAX_PAPERS`,
   `EXPRESSION_CONTEXT_JUDGE_ABSTRACT_CHARS` that were set.
   This includes `EXPRESSION_CONTEXT_VERDICT_TTL_DAYS` if configured, and the
   sample-upload settings `EXPRESSION_CONTEXT_SAMPLES_ENABLED`,
   `EXPRESSION_SAMPLES_DIR` (or `EXPRESSION_CONTEXT_SAMPLES_DIR`),
   `EXPRESSION_CONTEXT_IMPACT_ONCOKB_ENABLED`,
   `EXPRESSION_CONTEXT_SAMPLES_MAX_UPLOAD_BYTES`,
   `EXPRESSION_CONTEXT_SAMPLES_MAX_DECOMPRESSED_BYTES`,
   `EXPRESSION_CONTEXT_SAMPLES_MIN_MAPPED_GENES`,
   `EXPRESSION_CONTEXT_SAMPLES_RETENTION_DAYS`,
   `EXPRESSION_CONTEXT_SAMPLES_REFERENCE_DIR`,
   `EXPRESSION_CONTEXT_SAMPLES_ANALYSIS_CONCURRENCY`, and the volume mounted there.
7. Optional Redis cleanup (entries expire on their own TTLs):
   `expression_context:lease:*` keys and `job:expression_context:*` job
   snapshots.

**Verify** after steps 1–4: `git grep -n -i "expression.context"` prints
nothing outside `expression_stats/` (the producer), and
`git diff --stat <base>` shows only deletions of the files listed above plus
the two `src/main.py` lines.

Nothing else references the module: `src/config.py` has no
`expression_context` fields, ACGC's own UI (`src/static/`) has no link to the
page (the "Expression stats" tab is injected by the module at runtime), no
existing table was altered, and no dependency was added to `pyproject.toml`.
The guard tests in `tests/test_expression_context_boundary.py` enforce this
while the module exists.

To merely **disable** it, set `EXPRESSION_CONTEXT_ENABLED=false` (the default)
and restart: the API routes, the page and its nav tab disappear, and no
outbound calls (GitHub included) are made; the tables, if created, are left
untouched. To roll back to an earlier bundle without disabling, set
`EXPRESSION_CONTEXT_PINNED_BUNDLE_TAG` to that release tag.
