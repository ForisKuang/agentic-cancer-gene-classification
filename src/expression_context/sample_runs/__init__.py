"""Curator upload of per-sample RNA-seq expression (part of the optional
expression-context module; removed with it).

A curator or admin uploads one sample's gene-level expression file (TPM) with
its sample id and declared cancer type. The file is parsed and validated
(``parser.py``), normalized to ``{HGNC symbol -> TPM}`` with the gene mapping of
the active statistics bundle, and kept in a private directory
(``storage.py``, never served statically) next to a row in the module-owned
``expression_context_sample_runs`` table (``store.py``).

Analysis of an uploaded sample is a later change: runs stay ``uploaded`` and
``service.enqueue_analysis`` is a documented no-op hook.

Mounted only when both ``EXPRESSION_CONTEXT_ENABLED`` and
``EXPRESSION_CONTEXT_SAMPLES_ENABLED`` are true (see
``src/expression_context/__init__.py``).
"""

SAMPLES_STATE_ATTR = "expression_context_samples"

__all__ = ["SAMPLES_STATE_ATTR"]
