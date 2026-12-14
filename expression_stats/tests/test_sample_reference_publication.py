"""Regression tests for the PR #204 round-2 review: no-replace publication, atomic and
locked matrix cache entries, timing excluded from bundle identity, HGNC re-download."""

import ctypes
import errno
import json
import os
import shutil
import sys
import threading

import numpy as np
import pytest
from sample_reference_fixtures import SMALL_PARAMS, first_two, synthetic

from sample_reference import atomic, bundle, sources
from sample_reference import build as builds
from sample_reference.build import build_from_matrix

PANEL = ["G0001", "G0030"]


@pytest.fixture(params=["native", "fallback"])
def mode(request, monkeypatch):
    """Run a test with the kernel's exclusive rename and with the portable fallback."""
    if request.param == "native":
        if atomic.NATIVE is None:
            pytest.skip("no exclusive rename on this platform")
    else:
        monkeypatch.setattr(atomic, "NATIVE", None)
    return request.param


def staged(tmp_path, name="staging"):
    staging = tmp_path / name
    staging.mkdir()
    (staging / "data.npz").write_text("data")
    (staging / "manifest.json").write_text("{}")
    return staging


# 1. Atomic no-replace publication.


def test_native_exclusive_rename_is_used_on_supported_platforms():
    if sys.platform == "darwin" or sys.platform.startswith("linux"):
        assert atomic.NATIVE is not None


@pytest.fixture
def native():
    if atomic.NATIVE is None:
        pytest.skip("no exclusive rename on this platform")


def unsupported(code):
    def call(src, dst):
        ctypes.set_errno(code)
        return -1

    return call


def test_rename_noreplace_refuses_an_empty_destination(tmp_path, native):
    staging, out = staged(tmp_path), tmp_path / "out"
    out.mkdir()  # plain os.rename would silently replace this empty directory
    with pytest.raises(FileExistsError):
        atomic.rename_noreplace(staging, out)
    assert list(out.iterdir()) == [] and (staging / "manifest.json").exists()
    out.rmdir()
    atomic.rename_noreplace(staging, out)
    assert sorted(p.name for p in out.iterdir()) == ["data.npz", "manifest.json"]
    assert not staging.exists()


def test_rename_noreplace_files_and_unrelated_errors(tmp_path, mode):
    source, target = tmp_path / "a", tmp_path / "b"
    source.write_text("new")
    target.write_text("old")
    with pytest.raises(FileExistsError):
        atomic.rename_noreplace(source, target)
    assert target.read_text() == "old"
    target.unlink()
    atomic.rename_noreplace(source, target)
    assert target.read_text() == "new" and not source.exists()
    # Errors other than "destination exists" surface unchanged.
    with pytest.raises(FileNotFoundError):
        atomic.rename_noreplace(tmp_path / "missing", tmp_path / "c")


@pytest.mark.parametrize("code", [errno.ENOSYS, errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP])
def test_unsupported_filesystem_refuses_directories_before_touching_destination(
    tmp_path, monkeypatch, code
):
    monkeypatch.setattr(atomic, "NATIVE", unsupported(code))
    staging, out = staged(tmp_path), tmp_path / "out"
    with pytest.raises(atomic.ExclusiveRenameUnsupported, match="atomically without replacing"):
        atomic.rename_noreplace(staging, out)
    assert not out.exists()  # no half-populated destination to block later builds
    assert sorted(p.name for p in staging.iterdir()) == ["data.npz", "manifest.json"]


def test_no_native_call_refuses_directories_but_links_files(tmp_path, monkeypatch):
    monkeypatch.setattr(atomic, "NATIVE", None)
    staging, out = staged(tmp_path), tmp_path / "out"
    with pytest.raises(atomic.ExclusiveRenameUnsupported):
        atomic.rename_noreplace(staging, out)
    assert not out.exists()
    source = tmp_path / "file"
    source.write_text("x")
    atomic.rename_noreplace(source, tmp_path / "linked")  # atomic hard-link fallback
    assert (tmp_path / "linked").read_text() == "x" and not source.exists()


def test_unsupported_native_still_falls_back_for_files(tmp_path, monkeypatch):
    monkeypatch.setattr(atomic, "NATIVE", unsupported(errno.EINVAL))
    source, target = tmp_path / "a", tmp_path / "b"
    source.write_text("new")
    target.write_text("old")
    with pytest.raises(FileExistsError):
        atomic.rename_noreplace(source, target)
    target.unlink()
    atomic.rename_noreplace(source, target)
    assert target.read_text() == "new"


def test_native_errors_other_than_unsupported_propagate(tmp_path, monkeypatch):
    monkeypatch.setattr(atomic, "NATIVE", unsupported(errno.EACCES))
    with pytest.raises(PermissionError):
        atomic.rename_noreplace(staged(tmp_path), tmp_path / "out")


def test_unsupported_filesystem_fails_fast_before_building(tmp_path, monkeypatch):
    monkeypatch.setattr(atomic, "NATIVE", unsupported(errno.ENOTSUP))
    out = tmp_path / "v1"
    embedded = []
    with pytest.raises(atomic.ExclusiveRenameUnsupported):
        build_from_matrix(synthetic(), out, params=SMALL_PARAMS, panel=PANEL,
                          embed=lambda c: embedded.append(1) or first_two(c))  # fmt: skip
    assert embedded == []  # the preflight probe stopped it before any work
    assert list(tmp_path.iterdir()) == []  # no destination, no staging, no probe left


def test_unsupported_rename_at_publication_leaves_no_destination(tmp_path, monkeypatch):
    # The preflight passed (e.g. the filesystem changed under us); publication fails.
    monkeypatch.setattr(builds.atomic, "check_directory_support", lambda parent: None)
    monkeypatch.setattr(atomic, "NATIVE", unsupported(errno.EOPNOTSUPP))
    out = tmp_path / "v1"
    with pytest.raises(atomic.ExclusiveRenameUnsupported):
        build_from_matrix(synthetic(), out, params=SMALL_PARAMS, panel=PANEL, embed=first_two)
    assert not out.exists()
    assert list(tmp_path.iterdir()) == []  # own staging cleaned


def test_empty_destination_appearing_at_publication_fails_and_is_untouched(
    tmp_path, native, monkeypatch
):
    out = tmp_path / "v1"
    exclusive = atomic.rename_noreplace

    def race_then_rename(src, dst, **kwargs):
        out.mkdir()  # appears after every existence check, just before the rename
        return exclusive(src, dst, **kwargs)

    monkeypatch.setattr(builds.atomic, "rename_noreplace", race_then_rename)
    with pytest.raises(FileExistsError, match="appeared during the build"):
        build_from_matrix(synthetic(), out, params=SMALL_PARAMS, panel=PANEL, embed=first_two)
    assert out.is_dir() and list(out.iterdir()) == []
    assert [p.name for p in tmp_path.iterdir()] == ["v1"]  # own staging removed


def test_plain_rename_would_have_replaced_it(tmp_path):
    staging, out = staged(tmp_path), tmp_path / "out"
    out.mkdir()
    os.rename(staging, out)  # the previous publish primitive: silently replaces
    assert (out / "manifest.json").exists()


# 2. Matrix cache: one atomic entry, per-key lock, any defect is a miss.


def matrix_arrays():
    return {key: synthetic()[key] for key in builds.MATRIX_KEYS}


MAPPING = {key: 1 for key in builds.MAPPING_KEYS}


def test_cache_entry_round_trip_is_a_single_directory(tmp_path):
    entry = tmp_path / "key"
    builds.save_cached_matrix(entry, matrix_arrays(), MAPPING, 12.5)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["key"]  # no staging left
    assert sorted(p.name for p in entry.iterdir()) == ["matrix.npz", "meta.json"]
    data, mapping, meta = builds.load_cached_matrix(entry)
    assert np.array_equal(data["x"], synthetic()["x"]) and mapping == MAPPING
    assert meta["parse_seconds"] == 12.5


def test_interrupted_publication_leaves_no_entry(tmp_path, monkeypatch):
    entry = tmp_path / "key"

    def crash(src, dst, **kwargs):
        raise KeyboardInterrupt  # killed between writing the pair and publishing it

    monkeypatch.setattr(builds.atomic, "rename_noreplace", crash)
    with pytest.raises(KeyboardInterrupt):
        builds.save_cached_matrix(entry, matrix_arrays(), MAPPING, 1.0)
    assert list(tmp_path.iterdir()) == []  # neither a half entry nor staging
    assert builds.load_cached_matrix(entry) is None


def corrupt_meta(entry, edit):
    meta = json.loads((entry / "meta.json").read_text())
    edit(meta)
    (entry / "meta.json").write_text(json.dumps(meta))


@pytest.mark.parametrize(
    "damage",
    [
        lambda e: corrupt_meta(e, lambda m: m.pop("mapping")),
        lambda e: corrupt_meta(e, lambda m: m["mapping"].pop("universe_genes")),
        lambda e: corrupt_meta(e, lambda m: m["mapping"].update(rows="many")),
        lambda e: corrupt_meta(e, lambda m: m.update(mapping=[1, 2])),
        lambda e: (e / "meta.json").write_text("{not json"),
        lambda e: (e / "meta.json").unlink(),
        lambda e: (e / "matrix.npz").unlink(),
        lambda e: (e / "matrix.npz").write_bytes(b"x" * (e / "matrix.npz").stat().st_size),
    ],
    ids=["no-mapping", "missing-count", "non-int-count", "mapping-not-dict", "bad-json",
         "no-meta", "no-matrix", "checksum"],  # fmt: skip
)
def test_any_cache_defect_is_a_miss_not_an_exception(tmp_path, damage):
    entry = tmp_path / "key"
    builds.save_cached_matrix(entry, matrix_arrays(), MAPPING, 1.0)
    damage(entry)
    assert builds.load_cached_matrix(entry) is None


def test_checksum_valid_but_unreadable_archive_is_a_miss(tmp_path):
    entry = tmp_path / "key"
    builds.save_cached_matrix(entry, matrix_arrays(), MAPPING, 1.0)
    (entry / "matrix.npz").write_bytes(b"not a zip archive")
    corrupt_meta(entry, lambda m: m.update(
        matrix_sha256=bundle.sha256(entry / "matrix.npz"), matrix_bytes=17))  # fmt: skip
    assert builds.load_cached_matrix(entry) is None


@pytest.fixture
def stub_inputs(tmp_path, monkeypatch):
    """prepare_matrix with pinned inputs stubbed and a counting parser."""
    files = {}
    for name in ("expression", "probemap", "hgnc"):
        files[name] = tmp_path / name
        files[name].write_text(name)
    monkeypatch.setattr(sources, "fetch_pinned", lambda name, cache: files[name])
    monkeypatch.setattr(sources, "fetch_hgnc",
                        lambda cache: (files["hgnc"], dict(url="u", sha256="h")))  # fmt: skip
    monkeypatch.setattr(sources, "fetch_case_lists", lambda commit, cache: {"ACC": ("s", "")})
    calls = []

    def parse(*args):
        calls.append(args)
        return matrix_arrays(), dict(MAPPING), 3.0

    monkeypatch.setattr(builds, "parse_matrix", parse)
    return tmp_path / "cache", calls


def test_regular_file_at_cache_entry_path_is_replaced(stub_inputs):
    cache, calls = stub_inputs
    builds.prepare_matrix(cache, "a" * 40)
    (entry,) = [p for p in (cache / "matrix").iterdir() if p.is_dir()]
    shutil.rmtree(entry)
    entry.write_text("not a directory")  # e.g. a stray file from a manual copy
    _, _, _, timings = builds.prepare_matrix(cache, "a" * 40)
    assert len(calls) == 2 and timings["matrix_cache"] == "miss" and entry.is_dir()
    assert builds.load_cached_matrix(entry) is not None


def test_prepare_matrix_reparses_on_malformed_metadata_and_cleans_stale_staging(stub_inputs):
    cache, calls = stub_inputs
    _, _, mapping, timings = builds.prepare_matrix(cache, "a" * 40)
    assert len(calls) == 1 and timings == dict(matrix_cache="miss", parse_seconds=3.0)
    (entry,) = [p for p in (cache / "matrix").iterdir() if p.is_dir()]
    stale = entry.parent / f".{entry.name}.crashed.tmp"  # a writer killed with SIGKILL
    stale.mkdir()
    corrupt_meta(entry, lambda m: m.pop("mapping"))  # checksum still valid
    _, _, again, timings = builds.prepare_matrix(cache, "a" * 40)
    assert len(calls) == 2 and again == mapping and timings["matrix_cache"] == "miss"
    assert not stale.exists()
    _, _, _, timings = builds.prepare_matrix(cache, "a" * 40)
    assert len(calls) == 2 and timings == dict(matrix_cache="hit", parse_seconds=3.0)


def test_cache_lock_serialises_concurrent_builders(tmp_path):
    lock = tmp_path / "key.lock"
    acquired = threading.Event()

    def second():
        with atomic.locked(lock):
            acquired.set()

    with atomic.locked(lock):
        worker = threading.Thread(target=second)
        worker.start()
        assert not acquired.wait(0.3)  # blocked while the first builder holds the lock
    worker.join(5)
    assert acquired.is_set()


# 3. Timing is excluded build metadata.


def test_parse_timing_does_not_change_bundle_id(tmp_path):
    first = build_from_matrix(synthetic(), tmp_path / "a", params=SMALL_PARAMS, panel=PANEL,
                              embed=first_two, timings=dict(parse_seconds=1.0))  # fmt: skip
    second = build_from_matrix(synthetic(), tmp_path / "b", params=SMALL_PARAMS, panel=PANEL,
                               embed=first_two, timings=dict(parse_seconds=999.0))  # fmt: skip
    assert first["bundle_id"] == second["bundle_id"]
    assert first["files"] == second["files"]  # byte-identical arrays
    assert first["timings"]["parse_seconds"] == 1.0
    assert second["timings"]["parse_seconds"] == 999.0
    assert "parse_seconds" not in json.dumps(first["gene_mapping"])
    bundle.verify(tmp_path / "a")
    bundle.verify(tmp_path / "b")


# HGNC: a corrupt cache is re-downloaded in the same run.


@pytest.fixture
def hgnc_pin(tmp_path, monkeypatch):
    import hashlib

    good = b"hgnc_id\tsymbol\n"
    pin = dict(url="https://example.invalid/hgnc.tsv", sha256=hashlib.sha256(good).hexdigest())
    target = tmp_path / "hgnc" / "pinned.tsv"
    monkeypatch.setattr(sources, "hgnc_pin", lambda: pin)
    monkeypatch.setattr(sources, "hgnc_path", lambda cache: target)
    downloads = []

    def download(url, path, payload=good):
        downloads.append(url)
        path.write_bytes(payload)

    monkeypatch.setattr(sources.http, "download", download)
    return target, good, downloads


def test_corrupt_hgnc_cache_is_redownloaded_in_run(tmp_path, hgnc_pin):
    target, good, downloads = hgnc_pin
    target.parent.mkdir(parents=True)
    target.write_bytes(b"corrupted")
    path, _ = sources.fetch_hgnc(tmp_path)
    assert path == target and target.read_bytes() == good and len(downloads) == 1
    sources.fetch_hgnc(tmp_path)  # valid cache: no further download
    assert len(downloads) == 1


def test_bad_hgnc_download_fails(tmp_path, hgnc_pin, monkeypatch):
    target, _, _ = hgnc_pin
    monkeypatch.setattr(sources.http, "download", lambda url, path: path.write_bytes(b"bad"))
    with pytest.raises(ValueError, match="HGNC snapshot SHA-256 mismatch"):
        sources.fetch_hgnc(tmp_path)
    assert not target.exists()
