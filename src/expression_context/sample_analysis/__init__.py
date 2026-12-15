"""Analysis of one uploaded RNA-seq sample run (part of the optional
expression-context module; removed with it).

``engine.analyze_sample`` is pure: gene-level TPM, a declared cancer type and a
loaded reference bundle give one versioned ``models.AnalysisResult``.
``runner.SampleAnalysisRunner`` runs it in the background for stored runs, and
``router`` serves the result. See ``docs/rna-sample-analysis.md``.
"""
