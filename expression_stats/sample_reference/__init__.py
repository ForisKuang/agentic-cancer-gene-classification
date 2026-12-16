"""Offline per-sample RNA-seq reference: TCGA TPM statistics plus a projection model.

Builds a versioned bundle (JSON manifest + NumPy ``.npz`` arrays, never pickles) that
later ACGC features consume to place one uploaded sample among the 32 TCGA PanCancer
cohorts and to compare its genes against its cancer type. See
``docs/sample-reference.md`` for the bundle contract.
"""

SCHEMA_VERSION = "1"
METHOD_VERSION = "1"

# The 32 TCGA PanCancer Atlas cohorts (COAD and READ combined as COADREAD), named by
# their datahub study prefix, exactly as Expression Context labels them.
COHORTS = (
    "ACC", "BLCA", "BRCA", "CESC", "CHOL", "COADREAD", "DLBC", "ESCA", "GBM", "HNSC",
    "KICH", "KIRC", "KIRP", "LAML", "LGG", "LIHC", "LUAD", "LUSC", "MESO", "OV", "PAAD",
    "PCPG", "PRAD", "SARC", "SKCM", "STAD", "TGCT", "THCA", "THYM", "UCEC", "UCS", "UVM",
)  # fmt: skip

PARAMS = dict(
    units="log2(TPM+1)",
    # Toil values are log2(TPM+0.001) at 4-decimal precision; TPM below this is zero.
    zero_tpm_threshold=1e-4,
    # TPM is renormalised to this total over the protein-coding reference genes.
    renormalize_total=1e6,
    coarse_quantile_points=21,
    fine_quantile_points=101,
    panel_subsample_per_cohort=150,
    seed=20261214,
    pca_top_variable_genes=5000,
    pca_components=50,
    knn_k=15,
    # Placement withholds a cohort call when the upload covers less than these fractions
    # of the reference universe / of the PCA genes (missing PCA genes are mean-imputed).
    min_gene_coverage=0.5,
    min_pca_gene_coverage=0.8,
    tsne_perplexity=30.0,
    tsne_seed=20261214,
)
