"""Toil TPM -> HGNC protein-coding, one primary tumour per patient, log2(TPM+1)."""

import gzip
import re

import numpy as np
import pandas as pd

from gene_expression_relevance.alterations import parse_case_list
from gene_expression_relevance.stats import primary_indices

from . import COHORTS
from .placement import normalize_tpm

ENSEMBL = re.compile(r"(ENSG\d{11})\.\d+")
PROTEIN_CODING = "protein-coding gene"


def hgnc_tables(path):
    """({Ensembl gene id: symbol}, {approved protein-coding symbol}) from an HGNC TSV."""
    table = pd.read_csv(path, sep="\t", dtype=str, usecols=lambda c: c in {
        "symbol", "status", "locus_group", "ensembl_gene_id"}).fillna("")  # fmt: skip
    table = table[(table["status"] == "Approved") & (table["locus_group"] == PROTEIN_CODING)]
    symbols = set(table["symbol"].str.upper())
    by_ensembl = {
        ensembl: symbol.upper()
        for ensembl, symbol in zip(table["ensembl_gene_id"], table["symbol"], strict=True)
        if ensembl
    }
    return by_ensembl, symbols


def map_genes(ids, probemap_symbols, by_ensembl, approved):
    """HGNC symbol per Toil row ('' when unmapped) and mapping counts.

    Rule: strip the Ensembl version; PAR_Y copies are dropped; the HGNC Ensembl
    cross-reference wins; otherwise the GENCODE v23 name is used when it is itself an
    approved protein-coding symbol. Non-protein-coding genes are not in the universe.
    """
    result, counts = [], dict(rows=0, by_ensembl=0, by_gencode_name=0, unmapped=0, par_y=0)
    for row_id, name in zip(ids, probemap_symbols, strict=True):
        counts["rows"] += 1
        match = ENSEMBL.fullmatch(row_id)
        if row_id.endswith("_PAR_Y") or not match:
            counts["par_y" if row_id.endswith("_PAR_Y") else "unmapped"] += 1
            result.append("")
            continue
        symbol = by_ensembl.get(match[1])
        if symbol:
            counts["by_ensembl"] += 1
        elif str(name).upper() in approved:
            symbol = str(name).upper()
            counts["by_gencode_name"] += 1
        else:
            counts["unmapped"] += 1
            symbol = ""
        result.append(symbol)
    return result, counts


def select_samples(columns, case_lists):
    """Toil column indices, cohort indices and sample ids, in cohort then id order.

    Cohort membership comes from each study's pinned datahub RNA-seq case list; within
    it, the Expression Context rule keeps one primary sample per patient (type 01, or
    03 for LAML), lexicographically first, chosen once across cohorts in COHORTS order.
    """
    position = {sample: i for i, sample in enumerate(columns)}
    indices, labels, samples, seen = [], [], [], set()
    for cohort_index, cohort in enumerate(COHORTS):
        members = sorted(parse_case_list(case_lists[cohort]) & position.keys())
        for i in primary_indices(members, cohort, seen):
            indices.append(position[members[i]])
            labels.append(cohort_index)
            samples.append(members[i])
    return np.asarray(indices, np.int64), np.asarray(labels, np.int16), samples


def toil_header(path):
    with gzip.open(path, "rt") as stream:
        return stream.readline().rstrip("\n").split("\t")


def read_toil(path, keep_rows, columns, chunksize=4000):
    """Float32 (rows kept, len(columns)) of raw Toil values plus the kept row ids."""
    header = toil_header(path)
    names = [header[0]] + [header[i + 1] for i in columns]
    blocks, ids = [], []
    reader = pd.read_csv(
        path,
        sep="\t",
        usecols=names,
        index_col=0,
        dtype={name: np.float32 for name in names[1:]},
        chunksize=chunksize,
        engine="c",
        compression="gzip",
    )
    for chunk in reader:
        chunk = chunk[chunk.index.isin(keep_rows)]
        if len(chunk):
            blocks.append(chunk[names[1:]].to_numpy(np.float32))
            ids.extend(chunk.index)
    return np.concatenate(blocks), ids


def toil_to_tpm(raw):
    """log2(TPM+0.001) -> linear TPM (rounding can leave tiny negatives).

    No threshold here: rows are summed per symbol first and the shared
    :func:`placement.normalize_tpm` zeroes small values afterwards, exactly as for an
    uploaded sample.
    """
    return np.exp2(raw.astype(np.float64)) - 0.001


def aggregate(tpm, symbols):
    """Sum rows sharing a symbol; returns (sorted unique symbols, genes x samples)."""
    symbols = np.asarray(symbols)
    universe, inverse = np.unique(symbols, return_inverse=True)
    order = np.argsort(inverse, kind="stable")
    starts = np.flatnonzero(np.r_[True, np.diff(inverse[order]) != 0])
    return universe, np.add.reduceat(tpm[order], starts, axis=0)


def normalize(tpm, total, zero_tpm_threshold):
    """Shared normalisation (:func:`placement.normalize_tpm`) stored as float32."""
    return normalize_tpm(tpm, zero_tpm_threshold=zero_tpm_threshold, total=total).astype(
        np.float32
    )
