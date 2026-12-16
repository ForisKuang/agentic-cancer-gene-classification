"""CLI: ``python -m sample_reference {build,verify,place}``."""

import argparse
import csv
import json
import sys
from pathlib import Path

from . import PARAMS
from .build import build_from_matrix, load_matrix, prepare_matrix
from .bundle import sha256, verify
from .placement import load_model, place

ROOT = Path(__file__).resolve().parent.parent


def read_sample(path):
    """Two-column TSV (gene symbol, linear TPM); a non-numeric first row is a header."""
    symbols, tpm = [], []
    with Path(path).open(newline="") as stream:
        for row in csv.reader(stream, delimiter="\t"):
            if not row or row[0].startswith("#"):
                continue
            try:
                value = float(row[1])
            except (IndexError, ValueError):
                if symbols:
                    raise ValueError(f"Malformed sample row: {row!r}") from None
                continue
            symbols.append(row[0])
            tpm.append(value)
    return symbols, tpm


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m sample_reference")
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("build", help="build a reference bundle")
    build.add_argument("--out", required=True, type=Path, help="new bundle directory")
    build.add_argument("--cache", type=Path, default=ROOT / ".cache" / "sample_reference")
    build.add_argument("--datahub-commit", default=None, help="defaults to datahub-commit.txt")
    build.add_argument("--matrix", type=Path, help="prepared matrix .npz (skips downloads)")
    build.add_argument("--k", type=int, default=PARAMS["knn_k"])
    build.add_argument("--components", type=int, default=PARAMS["pca_components"])
    build.add_argument("--top-genes", type=int, default=PARAMS["pca_top_variable_genes"])
    build.add_argument("--perplexity", type=float, default=PARAMS["tsne_perplexity"])
    build.add_argument("--seed", type=int, default=PARAMS["seed"])
    build.add_argument("--n-jobs", type=int, default=1, help="t-SNE threads")
    check = commands.add_parser("verify", help="verify a bundle's digests and arrays")
    check.add_argument("bundle", type=Path)
    placing = commands.add_parser("place", help="place one sample TSV (symbol, TPM)")
    placing.add_argument("bundle", type=Path)
    placing.add_argument("sample", type=Path)
    placing.add_argument("--k", type=int)
    args = parser.parse_args(argv)

    if args.command == "verify":
        manifest = verify(args.bundle)
        print(json.dumps(dict(bundle_id=manifest["bundle_id"], counts=manifest["counts"])))
        return 0
    if args.command == "place":
        verify(args.bundle)  # refuse a tampered or incomplete bundle before placing
        model = load_model(args.bundle / "projection.npz")
        result = place(*read_sample(args.sample), model, k=args.k)
        result.pop("pca")
        print(json.dumps(result, indent=2))
        return 0

    params = dict(
        PARAMS,
        knn_k=args.k,
        pca_components=args.components,
        pca_top_variable_genes=args.top_genes,
        tsne_perplexity=args.perplexity,
        seed=args.seed,
        tsne_seed=args.seed,
    )
    if args.matrix:
        # A caller-supplied matrix has no verifiable source chain: record that and the
        # exact input file instead of claiming the pinned TCGA provenance.
        data, mapping, timings = load_matrix(args.matrix), None, None
        inputs = dict(
            verified=False,
            kind="prepared_matrix",
            matrix_file=args.matrix.name,
            matrix_sha256=sha256(args.matrix),
            matrix_bytes=args.matrix.stat().st_size,
        )
    else:
        commit = args.datahub_commit or (ROOT / "datahub-commit.txt").read_text().strip()
        data, inputs, mapping, timings = prepare_matrix(args.cache, commit, params)
    manifest = build_from_matrix(
        data, args.out, params=params, inputs=inputs, mapping=mapping, n_jobs=args.n_jobs,
        timings=timings,
    )  # fmt: skip
    print(json.dumps(dict(bundle_id=manifest["bundle_id"], counts=manifest["counts"],
                          qc=manifest["qc"]["leave_one_out_knn"]["overall"])))  # fmt: skip
    return 0


if __name__ == "__main__":
    sys.exit(main())
