"""Sample-upload parser (expression-context sample_runs): delimiter/header
detection, gene id types and column choice, the shipped Ensembl → HGNC map,
validation (values, finiteness, mapped-gene minimum), resource limits and
normalization. Pure functions: no app, MySQL or Redis."""

from __future__ import annotations

import gzip
import zlib
from itertools import islice

import pytest

from src.expression_context.sample_runs.cancer_types import (
    AmbiguousCancerType,
    UnknownCancerType,
    resolve_cancer_type,
)
from src.expression_context.sample_runs.gene_map import (
    GeneMapper,
    MySQLGeneMapSource,
    ensembl_map_provenance,
    ensembl_table,
)
from src.expression_context.sample_runs.parser import (
    ParseLimits,
    SampleFileError,
    decompress,
    parse_expression_file,
    split_filename,
)

N = 10_000
TPM = 1_000_000 / N  # every gene the same: sums to exactly 1e6


def symbols(n=N):
    return [f"GENE{i}" for i in range(n)]


def mapper(n=N, aliases=(), ensembl=None):
    """A bundle-backed mapper over GENE0..; ``ensembl`` defaults to an empty
    table so these tests don't depend on the shipped file (tests that use it
    say so)."""
    genes = [(s, 100_000 + i) for i, s in enumerate(symbols(n))]
    return GeneMapper.build("bundle:test", genes, aliases, {} if ensembl is None else ensembl)


def table(rows, header=None, sep="\t"):
    lines = [sep.join(header)] if header else []
    lines += [sep.join(str(v) for v in row) for row in rows]
    return ("\n".join(lines) + "\n").encode()


def parse(data, name="sample.tsv", m=None, **kw):
    return parse_expression_file(data, name, mapper=m or mapper(), **kw)


def rejected(data, name="sample.tsv", **kw):
    with pytest.raises(SampleFileError) as info:
        parse(data, name, **kw)
    assert info.value.report.accepted is False
    return " ".join(info.value.report.errors)


def report_of(data, name="sample.tsv", **kw):
    with pytest.raises(SampleFileError) as info:
        parse(data, name, **kw)
    return info.value.report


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
    ensembl = {f"ENSG{i:011d}": (s,) for i, s in enumerate(symbols())}
    result = parse(table(rows, header=("gene_id", "TPM")), m=mapper(ensembl=ensembl))
    report = result.report
    assert report.gene_id_type == "ensembl" and report.n_genes == N and report.n_unmapped == 0
    assert report.n_skipped_rows == 1 and "par_y_rows" in codes(result)
    assert result.values["ENSG00000000005"] == pytest.approx(TPM)


def _shipped_sample(n=N):
    """(ENSG id, approved symbol) pairs from the shipped mapping file."""
    return [(ensembl, names[0]) for ensembl, names in islice(sorted(ensembl_table().items()), n)]


def test_shipped_ensembl_map_has_provenance_and_known_genes():
    provenance = ensembl_map_provenance()
    assert provenance["format_version"] == "2"
    assert provenance["source"] == (
        "https://storage.googleapis.com/public-download-files/hgnc/archive/archive/monthly/tsv/"
        "hgnc_complete_set_2026-12-01.txt"
    )
    assert provenance["source_sha256"] == (
        "93072525b78fe9af096a1ce20faf94aaa2f82344ee45bf690bd7111cf8937d6f"
    )
    assert "built" not in provenance  # no build-time stamp: reproducible
    assert len(provenance["source_sha256"]) == 64 and provenance["source_date"]
    assert int(provenance["rows"]) > 40_000
    table_ = ensembl_table()
    assert table_["ENSG00000141510"][0] == "TP53"
    assert table_["ENSG00000141736"][0] == "ERBB2"


def test_ensembl_only_upload_through_default_mapping():
    """No ``ensembl=`` given: GeneMapper.build loads the shipped HGNC table,
    as the production loaders do."""
    pairs = _shipped_sample()
    bundle = GeneMapper.build("bundle:prod", [(symbol, None) for _, symbol in pairs])
    rows = [(f"{ensembl}.{i % 5 + 1}", float(i % 50) * 2.0 + 1.0) for i, (ensembl, _) in enumerate(pairs)]
    result = parse(table(rows, header=("gene_id", "TPM")), m=bundle)
    report = result.report
    assert report.gene_id_type == "ensembl" and report.n_mapped == N and report.n_unmapped == 0
    for i, (_, symbol) in enumerate(pairs[:50]):
        assert result.normalized[symbol] == pytest.approx(float(i % 50) * 2.0 + 1.0)


def test_ensembl_maps_to_previous_symbol_the_bundle_uses():
    ensembl = {"ENSG00000000001": ("NEWNAME", "OLDNAME")}
    bundle = GeneMapper.build("bundle:old", [("OLDNAME", None)], ensembl=ensembl)
    assert bundle.map("ENSG00000000001", "ensembl") == "OLDNAME"
    assert GeneMapper.unavailable(ensembl=ensembl).map("ENSG00000000001", "ensembl") == "NEWNAME"


async def test_production_mysql_loader_includes_ensembl_table():
    class Cursor:
        def __init__(self):
            self.results = [[("TP53", 7157)], [("P53", "TP53")]]

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def execute(self, sql, params):
            return None

        async def fetchall(self):
            return self.results.pop(0)

    class Conn:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def cursor(self):
            return Cursor()

    class Pool:
        def acquire(self):
            return Conn()

    loaded = await MySQLGeneMapSource(Pool()).load("tag1")
    assert loaded.map("ENSG00000141510", "ensembl") == "TP53"
    assert loaded.map("7157", "entrez") == "TP53" and loaded.map("p53", "symbol") == "TP53"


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
    result = parse(data, m=GeneMapper.unavailable(ensembl={}))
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


# ------------------------------------------------- mapped-gene minimum (1)


def test_zero_mapped_genes_rejected():
    rows = [(f"ENSG{i:011d}", TPM) for i in range(N)]
    report = report_of(table(rows, header=("gene_id", "TPM")), m=mapper(ensembl={}))
    assert report.n_genes == N and report.n_mapped == 0 and report.n_unmapped == N
    assert "Only 0 distinct HGNC symbols from 10000 genes" in report.errors[0]


def test_mapped_genes_below_configured_minimum_rejected():
    rows = [(s, TPM) for s in symbols()]
    small = mapper(n=3000)  # GENE3000.. unknown to the bundle
    message = rejected(table(rows, header=("gene", "TPM")), m=small, min_mapped_genes=5000)
    assert "Only 3000 distinct HGNC symbols" in message and "at least 5000" in message
    ok = parse(table(rows, header=("gene", "TPM")), m=small, min_mapped_genes=3000)
    assert ok.report.n_mapped == 3000 and "unmapped_genes" in codes(ok)


# --------------------------------------------------- header detection (2)


def test_headerless_first_row_counts_as_data():
    data = table([("GENE0", 7.0)] + [(s, TPM) for s in symbols()[1:]], sep=",")
    result = parse(data, "s.csv")
    assert result.report.has_header is False and result.normalized["GENE0"] == 7.0


def test_recognized_header_with_custom_value_label():
    rows = [(s, TPM) for s in symbols()]
    result = parse(table(rows, header=("Hugo_Symbol", "P-0000000-T01-TG1")))
    assert result.report.has_header and result.report.value_column == "P-0000000-T01-TG1"
    assert "value_column_not_tpm" in codes(result)


def test_value_is_validated_before_skipping_an_invalid_identifier():
    rows = [(s, TPM) for s in symbols()] + [("__no_feature", "abc")]
    message = rejected(table(rows, header=("gene", "TPM")))
    assert "'abc'" in message and "__no_feature" in message
    rows[-1] = ("__no_feature", 3)
    result = parse(table(rows, header=("gene", "TPM")))
    assert "invalid_gene_ids" in codes(result)


# ------------------------------------------------- gene-column choice (3)


def test_recognized_entrez_header_beats_text_row_labels():
    rows = [(f"row{i}", 100_000 + i, TPM) for i in range(N)]
    result = parse(table(rows, header=("row_label", "entrez_id", "TPM"), sep=","), "s.csv")
    assert (result.report.gene_column, result.report.gene_id_type) == ("entrez_id", "entrez")
    assert result.report.n_unmapped == 0


def test_mapping_coverage_breaks_ties_between_unrecognized_headers():
    rows = [(f"lbl{i}", s, TPM) for i, s in enumerate(symbols())]
    result = parse(table(rows, header=("label", "feature", "TPM")))
    assert result.report.gene_column == "feature"


def test_unresolved_gene_column_tie_is_rejected():
    rows = [(s, s, TPM) for s in symbols()]
    message = rejected(table(rows, header=("left", "right", "TPM")))
    assert "Ambiguous gene column" in message and "'left'" in message and "'right'" in message


# ----------------------------------------------------------- validation


def test_duplicates_are_summed_with_warning():
    rows = [(s, TPM) for s in symbols()] + [("GENE1", 5.0), ("GENE1", 5.0), ("GENE2", 1.0)]
    result = parse(table(rows, header=("gene", "TPM")))
    assert result.report.n_duplicate_rows == 3
    assert result.values["GENE1"] == pytest.approx(TPM + 10)
    warning = next(w for w in result.report.warnings if w.code == "duplicate_genes")
    assert warning.count == 3


@pytest.mark.parametrize("bad", ["NA", "nan", "", "abc", "inf", "-1.5", "1e400"])
def test_bad_values_reject_the_file(bad):
    rows = [(s, TPM) for s in symbols()]
    rows[7] = ("GENE7", bad)
    message = rejected(table(rows, header=("gene", "TPM")))
    assert "line 9" in message and "GENE7" in message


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
    assert "expected 2 columns, found 3" in rejected(rows)


def test_no_gene_column_rejected():
    rows = [(i * 0.5, TPM) for i in range(N)]
    assert "No gene identifier column" in rejected(table(rows, header=("x", "TPM")))


def test_binary_rejected():
    assert "binary" in rejected(b"\x00\x01\x02" * 10, "a.txt")


def test_normalized_tsv_round_trip():
    result = parse(table([(s, TPM) for s in symbols()], header=("gene", "TPM")))
    lines = result.normalized_tsv().decode().splitlines()
    assert lines[0] == "hugo_symbol\ttpm" and len(lines) == N + 1
    symbol, value = lines[1].split("\t")
    assert float(value) == pytest.approx(result.normalized[symbol])


# ------------------------------------------------------- non-finite (5)


def test_duplicate_rows_overflowing_are_rejected():
    rows = [(s, 1.0) for s in symbols(10)] + [("GENE1", 1e308), ("GENE1", 1e308)]
    report = report_of(table(rows, header=("gene", "TPM")), min_genes=1, min_mapped_genes=1)
    assert "summing duplicate 'GENE1' overflows" in report.errors[0]


def test_distinct_rows_overflowing_total_are_rejected():
    rows = [(s, 1e308) for s in symbols(10)]
    report = report_of(table(rows, header=("gene", "TPM")), min_genes=1, min_mapped_genes=1)
    assert "non-finite total" in report.errors[0]


def test_collapsing_mapped_symbols_cannot_overflow():
    # Two inputs mapping to one symbol: bounded by the (finite) total.
    rows = [("GENE0", 8e307), ("OLDNAME", 8e307)] + [(s, 1.0) for s in symbols(10)[1:]]
    result = parse(table(rows, header=("gene", "TPM")), m=mapper(aliases=[("OLDNAME", "GENE0")]),
                   min_genes=1, min_mapped_genes=1)
    assert result.normalized["GENE0"] == pytest.approx(1.6e308)


# ------------------------------------------------------ resource limits (4)


def test_file_types_and_gzip_checks():
    assert split_filename("a.TSV.GZ") == (".tsv", True)
    with pytest.raises(SampleFileError):
        split_filename("a.xlsx")
    assert "not gzip" in rejected(b"gene\tTPM\n", "a.tsv.gz")
    with pytest.raises(SampleFileError, match="larger than"):
        decompress(gzip.compress(b"x" * 5000), max_bytes=1000)


def test_decompress_bounded_chunks_and_concatenated_members():
    members = [gzip.compress(bytes([65 + i]) * 3000) for i in range(5)]
    data = b"".join(members)
    out = decompress(data, max_bytes=15_000, chunk_bytes=7)
    assert out == b"".join(bytes([65 + i]) * 3000 for i in range(5))
    assert decompress(gzip.compress(b"ab") + gzip.compress(b"cd"), max_bytes=10) == b"abcd"
    with pytest.raises(SampleFileError, match="larger than"):
        decompress(data, max_bytes=14_999, chunk_bytes=7)
    with pytest.raises(SampleFileError, match="truncated"):
        decompress(members[0][:-6], max_bytes=10_000, chunk_bytes=5)
    with pytest.raises(SampleFileError, match="not valid gzip"):
        decompress(members[0] + b"\x1f\x8bgarbage", max_bytes=10_000)


def test_decompress_never_inflates_much_past_the_cap(monkeypatch):
    # A bomb: ~10 MB of zeros in a few KB. Output requested per call is capped,
    # so total work is bounded by the budget, not by the bomb.
    bomb = gzip.compress(b"\x00" * 10_000_000)
    produced = []
    real = zlib.decompressobj

    def tracking(*args):
        inner = real(*args)

        class Wrapper:
            def decompress(self, chunk, max_length):
                out = inner.decompress(chunk, max_length)
                produced.append(len(out))
                return out

            def __getattr__(self, name):
                return getattr(inner, name)

        return Wrapper()

    monkeypatch.setattr(zlib, "decompressobj", tracking)
    with pytest.raises(SampleFileError, match="larger than"):
        decompress(bomb, max_bytes=100_000)
    assert sum(produced) <= 100_001


def test_plain_file_over_expanded_cap_rejected():
    data = table([(s, TPM) for s in symbols()], header=("gene", "TPM"))
    assert "byte limit" in rejected(data, max_decompressed_bytes=len(data) - 1)


def test_gzip_within_wire_limit_but_over_expanded_cap_rejected():
    data = table([(s, TPM) for s in symbols()], header=("gene", "TPM"))
    packed = gzip.compress(data)
    assert len(packed) < len(data) // 3
    report = report_of(packed, "s.tsv.gz", max_decompressed_bytes=len(data) // 2)
    assert "decompressed file is larger" in report.errors[0]


def test_parse_limits_columns_fields_rows():
    rows = [(s, TPM) for s in symbols()]
    data = table(rows, header=("gene", "TPM"))
    assert "More than 3 data rows" in rejected(
        data, limits=ParseLimits(max_rows=3, profile_rows=2), min_genes=1
    )
    wide = table([(s, TPM, *range(10)) for s in symbols(20)], header=("gene", "TPM", *map(str, range(10))))
    assert "more than 5 columns" in rejected(wide, limits=ParseLimits(max_columns=5))
    long_field = table([(s, TPM) for s in symbols(20)] + [("G" * 100, 1.0)], header=("gene", "TPM"))
    assert "longer than 50 characters" in rejected(
        long_field, limits=ParseLimits(max_field_chars=50), min_genes=1
    )


def test_rows_beyond_profile_window_are_still_validated():
    rows = [(s, TPM) for s in symbols()]
    rows[-1] = ("GENE9999", "-3")
    message = rejected(table(rows, header=("gene", "TPM")), limits=ParseLimits(profile_rows=100))
    assert "negative value -3" in message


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


# ============================================ review round 2: parser fixes


def test_tpm1_gene_in_headerless_first_row_is_data():
    rows = [("TPM1", 7.5)] + [(s, TPM) for s in symbols()]
    m = GeneMapper.build("bundle:t", [(s, None) for s in symbols()] + [("TPM1", None)], ensembl={})
    result = parse(table(rows), m=m)
    assert result.report.has_header is False and result.report.value_column == "column_2"
    assert result.normalized["TPM1"] == 7.5 and result.report.n_genes == N + 1


def test_tpm_token_matching():
    rows = [(s, TPM) for s in symbols()]
    for label in ("TPM", "tpm_1", "sample.TPM"):
        assert parse(table(rows, header=("gene", label))).report.value_column == label
        assert "value_column_not_tpm" not in codes(parse(table(rows, header=("gene", label))))


def test_quoted_multiline_and_delimiter_inside_quotes():
    lines = ['gene,description,TPM']
    for i, s in enumerate(symbols()):
        description = '"spans\ntwo lines, with commas, too"' if i % 1000 == 0 else '"plain, text"'
        lines.append(f"{s},{description},{TPM}")
    lines.append('GENE5,"a ""quoted"" word",oops')  # line numbers count physical lines
    data = ("\n".join(lines) + "\n").encode()
    report = report_of(data, "s.csv", limits=ParseLimits(max_columns=3))
    assert report.delimiter == "comma" and report.has_header and report.value_column == "TPM"
    assert report.errors[0].startswith(f"line {N + 2 + N // 1000}: missing or non-numeric value 'oops'")
    ok = parse(("\n".join(lines[:-1]) + "\n").encode(), "s.csv", limits=ParseLimits(max_columns=3))
    assert ok.report.n_genes == N and ok.report.n_rows == N


def test_quoted_tsv_fields_and_crlf():
    lines = ['"gene"\t"TPM"'] + [f'"{s}"\t{TPM}' for s in symbols()]
    result = parse(("\r\n".join(lines) + "\r\n").encode())
    assert result.report.has_header and result.report.n_genes == N


@pytest.mark.parametrize("size, expected", [
    (20_000, "a field is longer than 16384 characters"),  # our cap
    (200_000, "malformed record"),  # past csv's own field limit: a report, not csv.Error
    (2_000_000, "a record is longer than 1048576 characters"),  # record budget
])
def test_long_fields_become_validation_reports(size, expected):
    rows = [f"{s},{TPM}" for s in symbols()]
    rows.insert(50, f'GENEX,"{"x" * size}"')
    data = ("gene,TPM\n" + "\n".join(rows) + "\n").encode()
    report = report_of(data, "s.csv")
    assert "line 52" in report.errors[0] and expected in report.errors[0]


def test_unterminated_quote_is_bounded_and_reported():
    rows = [f"{s},{TPM}" for s in symbols()]
    rows.insert(100, 'GENEX,"oops')
    data = ("gene,TPM\n" + "\n".join(rows) + "\n").encode()
    report = report_of(data, "s.csv", limits=ParseLimits(max_record_chars=10_000))
    assert "line 102: a record is longer than 10000 characters" in report.errors[0]
    assert "unterminated quote" in report.errors[0]


def test_column_cap_counts_parsed_fields():
    wide = "gene,TPM," + ",".join(f"c{i}" for i in range(10))
    data = (wide + "\n" + "\n".join(f"{s},{TPM}," + ",".join("1" * 10) for s in symbols(20)) + "\n").encode()
    assert "line 1: more than 5 columns" in rejected(data, "s.csv", limits=ParseLimits(max_columns=5))


def test_overlong_selected_label_rejected_before_storage():
    label = "TPM_" + "x" * 300
    report = report_of(table([(s, TPM) for s in symbols()], header=("gene", label)))
    assert "value column header is longer than 255 characters" in report.errors[0]
    assert len(report.value_column) == 255  # the report itself stays storable


def test_mapped_floor_counts_distinct_normalized_symbols():
    rows = [(f"ENSG{i:011d}", TPM) for i in range(N)]
    ensembl = {f"ENSG{i:011d}": (f"GENE{i % 3}",) for i in range(N)}
    report = report_of(table(rows, header=("gene_id", "TPM")), m=mapper(ensembl=ensembl),
                       min_mapped_genes=5)
    assert report.n_mapped == N
    assert "Only 3 distinct HGNC symbols from 10000 genes (10000 mapped)" in report.errors[0]


# ------------------------------------------------ reproducible mapping build


HGNC_FIXTURE = (
    "hgnc_id\tsymbol\tstatus\tprev_symbol\tensembl_gene_id\n"
    "HGNC:1\tTP53\tApproved\t\tENSG00000141510\n"
    "HGNC:2\tERBB2\tApproved\tNGL|HER2X\tENSG00000141736\n"
    "HGNC:3\tOLD1\tEntry Withdrawn\t\tENSG00000000001\n"
    "HGNC:4\tNOENS\tApproved\t\t\n"
)


def test_mapping_build_is_reproducible_and_pinned(tmp_path):
    import hashlib

    from src.expression_context.sample_runs import build_ensembl_map as builder

    source = tmp_path / "hgnc.txt"
    source.write_text(HGNC_FIXTURE)
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    first = builder.build(source, tmp_path / "a.gz", expected_sha256=digest,
                          source_url="https://example.org/snap.txt", source_date="2026-12-01")
    second = builder.build(source, tmp_path / "b.gz", expected_sha256=digest,
                           source_url="https://example.org/snap.txt", source_date="2026-12-01")
    assert first == second == (tmp_path / "a.gz").read_bytes()
    assert first[4:8] == b"\x00\x00\x00\x00"  # gzip mtime 0
    assert first[9] == 255  # gzip OS byte pinned to "unknown", whatever the platform
    text = gzip.decompress(first).decode()
    assert "built" not in text and f"# source_sha256: {digest}" in text
    assert text.splitlines()[-2:] == ["ENSG00000141510\tTP53\t", "ENSG00000141736\tERBB2\tNGL|HER2X"]
    with pytest.raises(builder.SnapshotMismatch):
        builder.build(source, tmp_path / "c.gz")  # the pinned digest is the real snapshot's
    assert not (tmp_path / "c.gz").exists()


def test_shipped_mapping_matches_pinned_snapshot_header():
    from src.expression_context.sample_runs import build_ensembl_map as builder

    provenance = ensembl_map_provenance()
    assert provenance["source"] == builder.SNAPSHOT_URL
    assert provenance["source_sha256"] == builder.SNAPSHOT_SHA256
    assert provenance["source_date"] == builder.SNAPSHOT_DATE
    assert provenance["format_version"] == builder.FORMAT_VERSION
    from src.expression_context.sample_runs.gene_map import ENSEMBL_MAP_PATH

    with open(ENSEMBL_MAP_PATH, "rb") as handle:
        header = handle.read(10)
    assert header[4:8] == b"\x00\x00\x00\x00" and header[9] == 255


def test_mapping_os_byte_is_platform_independent(tmp_path, monkeypatch):
    """Whatever OS byte zlib/gzip writes on this platform, the output is the same."""
    import hashlib

    from src.expression_context.sample_runs import build_ensembl_map as builder

    source = tmp_path / "hgnc.txt"
    source.write_text(HGNC_FIXTURE)
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    kw = dict(expected_sha256=digest, source_url="u", source_date="2026-12-01")
    here = builder.build(source, tmp_path / "a.gz", **kw)
    real = gzip.compress

    def other_platform(data, *args, **kwargs):
        packed = bytearray(real(data, *args, **kwargs))
        packed[9] = 0 if packed[9] != 0 else 3  # a different OS (FAT / Unix)
        return bytes(packed)

    monkeypatch.setattr(builder.gzip, "compress", other_platform)
    assert builder.build(source, tmp_path / "b.gz", **kw) == here


# ======================================== round 3: the column / header rules


def with_tp53(n=N):
    """The test bundle plus TP53, as the production bundle / HGNC table has."""
    genes = [(s, 100_000 + i) for i, s in enumerate(symbols(n))] + [("TP53", 7157)]
    return GeneMapper.build("bundle:test", genes, (), {})


# --- A: an explicit TPM label is resolved first and validated strictly


def test_tpm_column_with_invalid_values_never_falls_through_to_counts():
    rows = [(s, "oops" if i < 100 else TPM, 1000 + i) for i, s in enumerate(symbols())]
    report = report_of(table(rows, header=("gene", "TPM", "counts"), sep=","), "s.csv")
    assert report.value_column == "TPM" and report.accepted is False
    assert "non-numeric value 'oops'" in report.errors[0]


def test_tpm_column_mostly_missing_is_still_the_value_column():
    rows = [(s, "" if i % 2 else TPM, 5) for i, s in enumerate(symbols())]
    report = report_of(table(rows, header=("gene", "tpm_value", "count")))
    assert report.value_column == "tpm_value" and "missing" in report.errors[0]


@pytest.mark.parametrize("second", [TPM, "n/a"])
def test_several_tpm_columns_rejected(second):
    rows = [(s, TPM, second) for s in symbols()]
    errors = rejected(table(rows, header=("gene", "TPM", "TPM_rep2")))
    assert "several TPM columns" in errors and "'TPM_rep2'" in errors


def test_tpm_label_wins_over_gene_candidate_ranking():
    # The TPM-labelled column is never considered as a gene column.
    rows = [(s, 100_000 + i, TPM) for i, s in enumerate(symbols())]
    result = parse(table(rows, header=("Hugo_Symbol", "Entrez_Gene_Id", "TPM")))
    assert result.report.value_column == "TPM" and result.report.gene_column == "Hugo_Symbol"


# --- B: row 1 is a header only on affirmative evidence


def test_question_mark_oops_first_row_is_data_and_rejected():
    report = report_of(b"?,oops\n" + table([(s, TPM) for s in symbols()], sep=","), "s.csv")
    assert report.has_header is False
    assert report.errors[0].startswith("line 1: missing or non-numeric value 'oops'")


def test_known_gene_with_text_value_first_row_is_data():
    m = with_tp53()
    for first in (b"TP53,oops\n", b"TP53,NaN\n", b"GENE0,oops\n"):
        report = report_of(first + table([(s, TPM) for s in symbols()], sep=","), "s.csv", m=m)
        assert report.has_header is False and report.errors[0].startswith("line 1:"), first


def test_known_gene_first_row_rejected_with_the_shipped_hgnc_table():
    # The production path: no bundle symbol TP53, but HGNC knows it.
    m = GeneMapper.build("bundle:test", [(s, None) for s in symbols()])
    report = report_of(b"TP53,oops\n" + table([(s, TPM) for s in symbols()], sep=","), "s.csv", m=m)
    assert report.has_header is False and "'oops'" in report.errors[0]


def test_lone_known_gene_first_row_is_data_not_discarded():
    report = report_of(b"TP53\n" + table([(s, TPM) for s in symbols()]), m=with_tp53())
    assert report.has_header is False
    assert report.errors[0].startswith("line 1: expected 2 columns, found 1")


def test_generic_header_probe_sample_1():
    result = parse(table([(s, TPM) for s in symbols()], header=("probe", "sample_1")))
    assert result.report.has_header is True
    assert (result.report.gene_column, result.report.value_column) == ("probe", "sample_1")
    assert "value_column_not_tpm" in codes(result) and len(result.normalized) == N


def test_generic_header_needs_every_field_to_be_a_label():
    # '5' is numeric: no evidence, so row 1 is data ('probe' is not a gene id
    # here, but it is a valid symbol shape and is skipped as unmapped).
    data = table([("probe", "5")] + [(s, TPM) for s in symbols()])
    result = parse(data)
    assert result.report.has_header is False and result.report.n_rows == N + 1


def test_headerless_tpm1_first_row_is_data():
    m = GeneMapper.build("bundle:t", [(s, None) for s in symbols()] + [("TPM1", None)], ensembl={})
    result = parse(table([("TPM1", 7.5)] + [(s, TPM) for s in symbols()]), m=m)
    assert result.report.has_header is False and result.normalized["TPM1"] == 7.5


def test_r_style_header_plausible():
    rows = [(s, TPM) for s in symbols()]
    for label in ("TPM", "sample_1", "P_0000000_T01"):  # (a) a TPM label / (b) a generic label
        result = parse(("%s\n" % label).encode() + table(rows))
        assert result.report.has_header is True, label
        assert result.report.value_column == label and len(result.normalized) == N


def test_r_style_header_implausible_is_data():
    rows = [(s, TPM) for s in symbols()]
    for first in (b"GENE0\n", b"TP53\n", b"12.5\n"):
        report = report_of(first + table(rows), m=with_tp53())
        assert report.has_header is False, first
        assert report.errors[0].startswith("line 1: expected 2 columns, found 1"), first


# --- overrides


def _ambiguous():
    rows = [(s, TPM, 3.0) for s in symbols()]
    return table(rows, header=("id", "a", "b"))


def test_ambiguous_value_column_rejected_without_override():
    assert "Ambiguous value column" in rejected(_ambiguous())


@pytest.mark.parametrize("spec", ["a", "A", "2"])
def test_value_column_override_by_name_or_index(spec):
    result = parse(_ambiguous(), value_column=spec)
    assert result.report.value_column == "a" and result.report.columns_from == "override"
    assert result.report.gene_column == "id" and result.normalized["GENE1"] == TPM


def test_gene_and_value_override_on_headerless_file():
    rows = [(3.0, s, TPM) for s in symbols()]
    result = parse(table(rows), gene_column="2", value_column="3")
    assert result.report.has_header is False
    assert (result.report.gene_column, result.report.value_column) == ("column_2", "column_3")


def test_override_is_validated_strictly():
    rows = [(s, "x" if i == 7 else TPM, 3.0) for i, s in enumerate(symbols())]
    errors = rejected(table(rows, header=("id", "a", "b")), value_column="a")
    assert "line 9: missing or non-numeric value 'x'" in errors


@pytest.mark.parametrize("kw, message", [
    ({"value_column": "9"}, "out of range"),
    ({"value_column": "0"}, "out of range"),
    ({"value_column": "zzz"}, "no header column has that name"),
    ({"gene_column": "b"}, "does not hold HGNC symbols"),
    ({"gene_column": "a", "value_column": "a"}, "must be different"),
])
def test_bad_override_rejected(kw, message):
    assert message in rejected(_ambiguous(), **kw)


# --- C: strict CSV


def test_unterminated_quote_at_end_is_a_validation_report():
    data = table([(s, TPM) for s in symbols()], header=("gene", "TPM"), sep=",") + b'EGFR,"12\n'
    errors = rejected(data, "s.csv")
    assert f"line {N + 2}" in errors and "malformed record" in errors


def test_text_after_closing_quote_is_rejected():
    data = table([(s, TPM) for s in symbols()], header=("gene", "TPM"), sep=",") + b'EGFR,"1"2\n'
    assert "malformed record" in rejected(data, "s.csv")


def test_valid_multiline_quoted_annotation_is_accepted():
    rows = [(s, TPM, "plain") for s in symbols()]
    body = table(rows, header=("gene", "TPM", "note"), sep=",")
    body = body.replace(b"GENE5,100.0,plain\n", b'GENE5,100.0,"two\nlines, with ""quotes"""\n')
    result = parse(body, "s.csv")
    assert result.report.n_rows == N and result.normalized["GENE5"] == TPM


@pytest.mark.parametrize("spec", ["2", "TPM"])
def test_override_selecting_labelled_tpm_validates_first_data_row(spec):
    rows = [(s, "oops" if i == 0 else TPM, 7) for i, s in enumerate(symbols())]
    report = report_of(table(rows, header=("gene", "TPM", "counts")), value_column=spec)
    assert report.value_column == "TPM"
    assert report.errors[0].startswith("line 2: missing or non-numeric value 'oops'")


@pytest.mark.parametrize("overrides", [
    {"gene_column": "probe", "value_column": "sample_1"},
    {"gene_column": "1", "value_column": "sample_1"},
])
def test_named_overrides_accept_independent_generic_header(overrides):
    result = parse(table([(s, TPM) for s in symbols()], header=("probe", "sample_1")), **overrides)
    assert result.report.has_header is True
    assert result.report.value_column == "sample_1"
    assert result.normalized["GENE0"] == TPM


@pytest.mark.parametrize("first", [b"?,oops\n", b"TP53,oops\n", b"TP53\n"])
def test_numbered_overrides_validate_first_headerless_record(first):
    data = first + table([(s, TPM) for s in symbols()], sep=",")
    report = report_of(data, "s.csv", m=with_tp53(), gene_column="1", value_column="2")
    assert report.has_header is False
    assert report.errors[0].startswith("line 1:")


@pytest.mark.parametrize("spec", ["TP53", "2"])
def test_named_gene_override_cannot_discard_known_gene_in_first_row(spec):
    ensembl = {f"ENSG{i:011d}": (f"GENE{i}",) for i in range(N)}
    m = GeneMapper.build(
        "bundle:test", [(s, None) for s in [*symbols(), "TP53"]], ensembl=ensembl
    )
    rows = [(ensg, f"LNC{i}" if i % 20 == 0 else f"GENE{i}", TPM)
            for i, ensg in enumerate(ensembl)]
    data = b"unknown,TP53,oops\n" + table(rows, sep=",")
    report = report_of(data, "s.csv", m=m, gene_column=spec)
    assert report.has_header is False
    if spec == "2":
        assert report.errors[0].startswith("line 1: missing or non-numeric value 'oops' for 'TP53'")
    else:
        assert "identifies a gene in the first row" in report.errors[0]


@pytest.mark.parametrize("spec", ["3", "counts"])
def test_commented_tpm_header_rejects_conflicting_override(spec):
    data = b"# export notes\n#gene,TPM,counts\n" + table([(s, TPM, 7) for s in symbols()], sep=",")
    assert "conflicts with the TPM-labelled column" in rejected(data, "s.csv", value_column=spec)


@pytest.mark.parametrize("spec", [None, "2", "TPM"])
def test_commented_tpm_header_keeps_first_data_row(spec):
    data = b'# "gene","TPM","counts"\n' + table([(s, TPM, 7) for s in symbols()], sep=",")
    result = parse(data, "s.csv", value_column=spec)
    assert result.report.has_header is True and result.report.value_column == "TPM"
    assert result.report.n_rows == N and result.normalized["GENE0"] == TPM


def test_only_last_leading_comment_can_supply_tpm_header():
    data = b"#gene,TPM,counts\n# generated by test\n" + table(
        [(s, TPM, 7) for s in symbols()], sep=","
    )
    result = parse(data, "s.csv", value_column="3")
    assert result.report.has_header is False and result.normalized["GENE0"] == 7


@pytest.mark.parametrize("first", [b"GENE0,oops,7\n", b"?,oops,other\n"])
def test_commented_tpm_header_validates_first_data_row(first):
    data = b"#gene,TPM,counts\n" + first + table(
        [(s, TPM, 7) for s in symbols()[1:]], sep=","
    )
    errors = rejected(data, "s.csv")
    assert "line 2: missing or non-numeric value 'oops'" in errors
    assert "line 1 was read as data" not in errors


@pytest.mark.parametrize("spec", ["2", "TPM"])
@pytest.mark.parametrize("prefix", [b"", b"#", b"#\t"])
def test_gene_override_cannot_select_tpm_column(spec, prefix):
    data = prefix + table([(s, TPM) for s in symbols()], header=("gene", "TPM"))
    assert "must be different columns" in rejected(data, gene_column=spec)


@pytest.mark.parametrize("comment,sep,header", [
    (b"# Units: TPM\n", "\t", ("gene", "TPM")),
    (b"# Normalized to TPM, GRCh38\n", ",", ("gene", "TPM")),
    (b"# TPM values, RSEM\n", ",", ("gene", "TPM", "counts")),
    (b"#gene,TPM\n", ",", ("gene", "TPM")),
    (b"#gene,counts,TPM\n", ",", ("gene", "TPM", "counts")),
])
def test_real_header_takes_precedence_over_leading_comment(comment, sep, header):
    rows = [(s, TPM, 7)[:len(header)] for s in symbols()]
    result = parse(comment + table(rows, header=header, sep=sep), "sample.txt")
    assert result.report.has_header is True
    assert result.report.gene_column == "gene" and result.report.value_column == "TPM"
    assert result.report.n_rows == N and result.normalized["GENE0"] == TPM


@pytest.mark.parametrize("comment", [b"# RSEM, TPM values, hg38\n", b"# gene,TPM\n"])
def test_ineligible_comment_cannot_resolve_ambiguous_value_columns(comment):
    data = comment + table([(s, 7, TPM) for s in symbols()], sep=",")
    assert "Ambiguous value column" in rejected(data, "s.csv")
