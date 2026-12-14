"""Pinned, integrity-verified inputs with a local content-addressed cache."""

import hashlib
import json
from pathlib import Path

from gene_expression_relevance import fetch, http
from gene_expression_relevance.genes import hgnc_path
from gene_expression_relevance.provenance import hgnc_pin

from . import COHORTS

SOURCES = json.loads(Path(__file__).with_name("sources.json").read_text())
STUDY_SUFFIX = "_tcga_pan_can_atlas_2018"


def study_id(cohort):
    return f"{cohort.lower()}{STUDY_SUFFIX}"


def fetch_pinned(name, cache):
    """Download one pinned Xena file into ``cache/objects/<sha256>`` and verify it."""
    pin = SOURCES[name]
    target = Path(cache) / "objects" / pin["sha256"]
    if fetch.verified(target, pin["sha256"], pin["bytes"]):
        return target
    target.unlink(missing_ok=True)
    print(f"Downloading {pin['url']} ({pin['bytes'] / 1e6:.0f} MB)", flush=True)
    http.download(pin["url"], target)
    if not fetch.verified(target, pin["sha256"], pin["bytes"]):
        target.unlink(missing_ok=True)
        raise ValueError(f"Integrity failure for {name}: update the reviewed pin deliberately")
    return target


def fetch_hgnc(cache):
    """Pinned HGNC complete set shared with the Expression Context producer.

    A missing or corrupt cached copy is re-downloaded in the same run; only a fresh
    download that still mismatches the pin fails the build.
    """
    pin = hgnc_pin()
    target = hgnc_path(Path(cache))
    if target.exists() and fetch.digest(target) == pin["sha256"]:
        return target, pin
    target.unlink(missing_ok=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    http.download(pin["url"], target)
    if fetch.digest(target) != pin["sha256"]:
        target.unlink(missing_ok=True)
        raise ValueError("HGNC snapshot SHA-256 mismatch: update the reviewed pin deliberately")
    return target, pin


def fetch_case_lists(commit, cache):
    """{cohort: (sha256, text)} of the pinned datahub RNA-seq case list per study.

    Every file, cached or freshly downloaded, must match its SHA-256 pin in
    ``sources.json``; a corrupt cache entry is re-downloaded once, and a commit other
    than the pinned one is refused (re-pin deliberately).
    """
    fetch.validate_commit(commit)
    pins = SOURCES["case_lists"]
    if commit != pins["datahub_commit"]:
        raise ValueError(
            f"Case lists are pinned for datahub commit {pins['datahub_commit']}, not {commit}; "
            "re-pin sources.json deliberately"
        )
    result = {}
    for cohort in COHORTS:
        expected = pins["sha256"][cohort]
        relative = f"public/{study_id(cohort)}/case_lists/{SOURCES['case_list']}"
        target = Path(cache) / "case_lists" / commit / study_id(cohort) / SOURCES["case_list"]
        data = target.read_bytes() if target.exists() else None
        if data is None or hashlib.sha256(data).hexdigest() != expected:
            data = fetch.pinned_bytes(commit, relative)
            if hashlib.sha256(data).hexdigest() != expected:
                raise ValueError(f"Case-list integrity failure for {cohort}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        result[cohort] = (expected, data.decode())
    return result
