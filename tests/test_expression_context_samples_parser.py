"""Sample-upload parser (expression-context sample_runs): delimiter/header
detection, gene id types, value-column choice, validation and normalization.
Pure functions: no app, MySQL or Redis."""

from __future__ import annotations

import gzip

import pytest

from src.expression_context.sample_runs.cancer_types import (
    AmbiguousCancerType,
    UnknownCancerType,
    resolve_cancer_type,
)
from src.expression_context.sample_runs.gene_map import GeneMapper
from src.expression_context.sample_runs.parser import (
    SampleFileError,
    decompress,
    parse_expression_file,
    split_filename,
)

N = 10_000
TPM = 1_000_000 / N  # every gene the same: sums to exactly 1e6


def symbols(n=N):
    return [f"GENE{i}" for i in range(n)]


def mapper(n=N, **kw):
    genes = [(s, 100_000 + i) for i, s in enumerate(symbols(n))]
    return GeneMapper.build("bundle:test", genes, kw.get("aliases", ()), kw.get("ensembl", ()))


def table(rows, header=None, sep="\t"):
    lines = [sep.join(header)] if header else []
    lines += [sep.join(str(v) for v in row) for row in rows]
    return ("\n".join(lines) + "\n").encode()


def parse(data, name="sample.tsv", m=None, **kw):
    return parse_expression_file(data, name, mapper=m or mapper(), **kw)


def rejected(data, name="sample.tsv", **kw) -> str:
    with pytest.raises(SampleFileError) as info:
        parse(data, name, **kw)
    assert info.value.report.accepted is False
    return " ".join(info.value.report.errors)


def codes(result):
    return {w.code for w in result.report.warnings}


# ------------------------------------------------------------- id types


def test_symbol_tsv_with_header():
    result = parse(table([(s, TPM) for s in symbols()], header=("gene", "TPM")))
    report = result.report
    assert report.accepted and report.has_header and report.delimiter == "tab"
    assert (report.gene_column, report.gene_id_type, report.value_column) == ("gene", "symbol", "TPM")
    assert report.n_genes == N and report.n_mapped == N and report.n_unmapped == 0
    assert report.tpm_sum == pytest.approx(1e6)
    assert codes(result) == set()
    assert result.normalized["GENE0"] == pytest.approx(TPM)


def test_symbols_map_case_insensitively_and_through_aliases():
    rows = [(s.lower(), TPM) for s in symbols()]
    rows[0] = ("OLDNAME", TPM)
    result = parse(table(rows, header=("symbol", "tpm")), m=mapper(aliases=[("OLDNAME", "GENE0")]))
    assert result.report.n_unmapped == 0
    assert set(result.normalized) == set(symbols())


def test_ensembl_ids_strip_versions_and_skip_par_y():
    rows = [(f"ENSG{i:011d}.{i % 7 + 1}", TPM) for i in range(N)]
    rows.append(("ENSG00000000001.3_PAR_Y", 0))
    ensembl = [(f"ENSG{i:011d}", s) for i, s in enumerate(symbols())]
    result = parse(table(rows, header=("gene_id", "TPM")), m=mapper(ensembl=ensembl))
    report = result.report
    assert report.gene_id_type == "ensembl" and report.n_genes == N and report.n_unmapped == 0
    assert report.n_skipped_rows == 1 and "par_y_rows" in codes(result)
    assert result.values["ENSG00000000005"] == pytest.approx(TPM)


def test_ensembl_without_mapping_is_accepted_but_unmapped():
    rows = [(f"ENSG{i:011d}", TPM) for i in range(N)]
    result = parse(table(rows, header=("gene_id", "TPM")))
    assert result.report.n_unmapped == N and result.normalized == {}
    assert {"ensembl_mapping_unavailable", "unmapped_genes"} <= codes(result)


def test_symbol_column_wins_over_ensembl_column():
    rows = [(f"ENSG{i:011d}.1", s, TPM) for i, s in enumerate(symbols())]
    result = parse(table(rows, header=("gene_id", "gene_name", "TPM")))
    assert (result.report.gene_column, result.report.gene_id_type) == ("gene_name", "symbol")


def test_entrez_ids_csv_with_header():
    rows = [(100_000 + i, TPM) for i in range(N)]
    result = parse(table(rows, header=("Entrez_Gene_Id", "TPM"), sep=","), "s.csv")
    report = result.report
    assert report.delimiter == "comma" and report.gene_id_type == "entrez"
    assert report.n_unmapped == 0 and result.normalized["GENE3"] == pytest.approx(TPM)


def test_entrez_without_header_uses_first_column():
    rows = [(100_000 + i, TPM) for i in range(N)]
    result = parse(table(rows), "s.txt")
    assert result.report.has_header is False and result.report.gene_id_type == "entrez"
    assert result.report.value_column == "column_2"


def test_quoted_csv_with_r_row_names_header():
    lines = ['"TPM"'] + [f'"{s}",{TPM}' for s in symbols()]
    result = parse(("\n".join(lines) + "\n").encode(), "s.csv")
    assert result.report.has_header and result.report.value_column == "TPM"
    assert result.report.n_genes == N


def test_gzip_and_comment_lines():
    data = b"# produced by test\n" + table([(s, TPM) for s in symbols()], header=("gene", "TPM"))
    result = parse(gzip.compress(data), "sample.tsv.gz")
    assert result.report.n_genes == N


def test_unknown_mapping_keeps_symbols_with_warning():
    data = table([(s, TPM) for s in symbols()], header=("gene", "TPM"))
    result = parse(data, m=GeneMapper.unavailable())
    assert result.report.gene_mapping == "unavailable" and result.report.n_unmapped == 0
    assert "gene_mapping_unavailable" in codes(result)


def test_rsem_style_picks_tpm_among_numeric_columns():
    header = ("gene_id", "transcript_id(s)", "length", "effective_length", "expected_count", "TPM", "FPKM")
    rows = [(s, f"T{i}.1,T{i}.2", 1000, 900.5, 12.0, TPM, TPM * 1.1) for i, s in enumerate(symbols())]
    result = parse(table(rows, header=header))
    assert (result.report.gene_column, result.report.value_column) == ("gene_id", "TPM")


def test_single_unlabelled_numeric_column_is_used_with_warning():
    result = parse(table([(s, TPM) for s in symbols()], header=("gene", "FPKM")))
    assert result.report.value_column == "FPKM"
    assert "value_column_not_tpm" in codes(result)


# ----------------------------------------------------------- validation


def test_duplicates_are_summed_with_warning():
    rows = [(s, TPM) for s in symbols()] + [("GENE1", 5.0), ("GENE1", 5.0), ("GENE2", 1.0)]
    result = parse(table(rows, header=("gene", "TPM")))
    assert result.report.n_duplicate_rows == 3
    assert result.values["GENE1"] == pytest.approx(TPM + 10)
    warning = next(w for w in result.report.warnings if w.code == "duplicate_genes")
    assert warning.count == 3


@pytest.mark.parametrize("bad", ["NA", "nan", "", "abc", "inf", "-1.5"])
def test_bad_values_reject_the_file(bad):
    rows = [(s, TPM) for s in symbols()]
    rows[7] = ("GENE7", bad)
    message = rejected(table(rows, header=("gene", "TPM")))
    assert "data line 9" in message and "GENE7" in message


def test_too_few_genes_rejected():
    message = rejected(table([(s, TPM) for s in symbols(500)], header=("gene", "TPM")))
    assert "Only 500 distinct genes" in message


def test_log_scale_and_tpm_sum_warnings():
    result = parse(table([(s, 5.0) for s in symbols()], header=("gene", "TPM")))
    assert {"log_scale_suspected", "tpm_sum_out_of_range"} <= codes(result)


def test_counts_like_sum_warns():
    result = parse(table([(s, 1000) for s in symbols()], header=("gene", "TPM")))
    assert "tpm_sum_out_of_range" in codes(result)
    assert "log_scale_suspected" not in codes(result)


def test_ambiguous_numeric_columns_rejected():
    rows = [(s, TPM, TPM * 2) for s in symbols()]
    message = rejected(table(rows, header=("gene", "sample_a", "sample_b")))
    assert "Ambiguous value column" in message and "sample_a" in message


def test_two_tpm_columns_rejected():
    rows = [(s, TPM, TPM) for s in symbols()]
    assert "several TPM columns" in rejected(table(rows, header=("gene", "TPM", "TPM_2")))


def test_header_only_and_ragged_rows_rejected():
    assert "no data rows" in rejected(b"gene\tTPM\n")
    rows = table([(s, TPM) for s in symbols()], header=("gene", "TPM")) + b"EXTRA\t1\t2\n"
    assert "do not have 2 columns" in rejected(rows)


def test_no_gene_column_rejected():
    rows = [(i * 0.5, TPM) for i in range(N)]
    assert "No gene identifier column" in rejected(table(rows, header=("x", "TPM")))


def test_file_types_and_gzip_checks():
    assert split_filename("a.TSV.GZ") == (".tsv", True)
    with pytest.raises(SampleFileError):
        split_filename("a.xlsx")
    assert "not gzip" in rejected(b"gene\tTPM\n", "a.tsv.gz")
    with pytest.raises(SampleFileError, match="larger than"):
        decompress(gzip.compress(b"x" * 5000), max_bytes=1000)
    assert decompress(gzip.compress(b"ab") + gzip.compress(b"cd"), max_bytes=10) == b"abcd"


def test_binary_rejected():
    assert "binary" in rejected(b"\x00\x01\x02" * 10, "a.txt")


def test_normalized_tsv_round_trip():
    result = parse(table([(s, TPM) for s in symbols()], header=("gene", "TPM")))
    lines = result.normalized_tsv().decode().splitlines()
    assert lines[0] == "hugo_symbol\ttpm" and len(lines) == N + 1
    symbol, value = lines[1].split("\t")
    assert float(value) == pytest.approx(result.normalized[symbol])


# --------------------------------------------------------- cancer types


@pytest.mark.parametrize(
    "raw, code",
    [("BRCA", "BRCA"), ("brca", "BRCA"), ("TCGA-BRCA", "BRCA"), ("Breast cancer", "BRCA"),
     ("TNBC", "BRCA"), ("coad", "COADREAD"), ("lung_adenocarcinoma", "LUAD"),
     ("Clear cell renal cell carcinoma", "KIRC")],
)
def test_cancer_type_resolution(raw, code):
    assert resolve_cancer_type(raw) == code


def test_cancer_type_unknown_and_ambiguous():
    with pytest.raises(UnknownCancerType):
        resolve_cancer_type("not a tumor")
    with pytest.raises(UnknownCancerType):
        resolve_cancer_type("  ")
    with pytest.raises(AmbiguousCancerType) as info:
        resolve_cancer_type("NSCLC")
    assert info.value.candidates == ["LUAD", "LUSC"]
