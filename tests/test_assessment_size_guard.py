"""The size guard of gene_assessments loads (assessment_store.py, "Size guard").

The load / swap tests run against a real MySQL and skip without one, like
tests/test_assessment_store.py. Every record is SYNTHETIC.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from src.config import Settings, settings
from src.models.gene_assessment import GeneAssessment
from src.pipeline import databricks_files, oncotagger_sync
from src.pipeline import oncotagger_import as oi
from src.pipeline import oncotagger_policy as policy
from src.pipeline.assessment_store import (
    STATUS_DONE,
    STATUS_FAILED,
    STATUS_SUPERSEDED,
    ClassCounts,
    CountChange,
    LargeChangeError,
    StaleExportError,
)
from tests.oncotagger_fixture import build_tarball
from tests.test_assessment_store import _live, _sync_query, store  # noqa: F401
from tests.test_oncotagger_sync import EXPORT_DIR, _client

LIVE = {"Ib": 20, "IIb": 20, "IIIa": 60, "IIIb": 40, "IIIc": 60, "IV": 200}  # 40 / 100 / 260
LIVE_COUNTS = {"total": 400, "strong": 40, "middle": 100, "other": 260}


def _export(date: str, sha: str = "") -> oi.ExportInfo:
    name = f"oncotagger_outputs_{date}"
    return oi.ExportInfo(name, date, f"{name}.tar.gz", (sha or date).rjust(64, "0"))


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    path = build_tarball(tmp_path_factory.mktemp("guard"))
    return next(iter(oi.iter_assessments(path, oi.export_info(path, oi.sha256_file(path)))))


def _records(template, date: str, classes: dict, producer: str = "oncotagger") -> list:
    records = []
    for i, headline in enumerate(c for c, n in classes.items() for _ in range(n)):
        data = template.model_dump(mode="json")
        data["assessment_id"] = f"{producer}:{date}:{i}"
        data["gene"].update(symbol=f"SYNTHG{i}", hgnc_id=f"HGNC:{9_000_000 + i}")
        data["provenance"]["producer"] = producer
        data["decisions"]["bucket"]["subtypes"] = [headline]
        records.append(GeneAssessment.model_validate(data))
    return records


@pytest.fixture
async def live(store, template):  # noqa: F811
    """400 live genes from the 20261101 export."""
    result = await store.load_export(_export("20261101"), _records(template, "20261101", LIVE))
    # First load: nothing was live, so there is nothing to compare with.
    assert result.status == "loaded"
    assert result.counts.as_dict() == {
        "before": {"total": 0, "strong": 0, "middle": 0, "other": 0},
        "after": LIVE_COUNTS,
    }
    return store


async def _assert_refused(store, template, classes, *expected, date="20261201", **kwargs):  # noqa: F811
    before = await _live(store)
    export = _export(date)
    with pytest.raises(LargeChangeError) as caught:
        await store.load_export(export, _records(template, date, classes), **kwargs)
    assert await _live(store) == before
    assert not _sync_query("SHOW TABLES LIKE %s", (store.staging_table,))
    record = await store.get_import(export.export_id)
    assert record.status == STATUS_FAILED and record.finished_at is not None
    for text in expected:
        assert text in record.error
    # The error names the file to accept, and carries every count.
    assert f"--accept-large-change {export.sha256}" in record.error
    assert json.dumps(caught.value.counts.as_dict()) in record.error


# --- which changes are too large (no database) ----------------------------------


def _change(before: tuple, after: tuple) -> CountChange:
    return CountChange(ClassCounts(*before), ClassCounts(*after))


@pytest.mark.parametrize(
    "after, moved",
    [
        ((1000, 100, 200, 700), []),
        ((950, 95, 190, 665), []),  # exactly 5% down everywhere
        ((1050, 105, 210, 735), []),  # exactly 5% up everywhere
        ((949, 100, 200, 649), ["total"]),
        ((1051, 100, 200, 751), ["total"]),
        ((1000, 94, 200, 706), ["strong"]),
        ((1000, 106, 200, 694), ["strong"]),
        ((1000, 100, 189, 711), ["middle"]),
        ((1000, 100, 211, 689), ["middle"]),
        ((500, 0, 0, 500), ["total", "strong", "middle"]),
    ],
)
def test_changes_beyond_the_fraction_are_reported(after, moved):
    problems = _change((1000, 100, 200, 700), after).too_large(0.05)
    assert [p.split()[0] for p in problems] == moved


def test_change_from_an_empty_table_or_group():
    assert _change((0, 0, 0, 0), (100, 50, 50, 0)).too_large(0.05) == []
    assert _change((100, 0, 0, 100), (100, 1, 0, 99)).too_large(0.05) == ["strong 0 -> 1"]


def test_a_change_of_exactly_the_fraction_is_not_a_rounding_victim():
    assert 0.29 * 100 < 29
    assert _change((100, 0, 0, 100), (71, 0, 0, 71)).too_large(0.29) == []


@pytest.mark.parametrize("value", ["1", "0.51", "-0.1", "nan", "inf"])
def test_the_setting_cannot_switch_the_guard_off(monkeypatch, value):
    monkeypatch.setenv("ONCOTAGGER_MAX_CHANGE_FRACTION", value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_the_default_fraction(monkeypatch):
    monkeypatch.delenv("ONCOTAGGER_MAX_CHANGE_FRACTION", raising=False)
    assert Settings(_env_file=None).oncotagger_max_change_fraction == 0.05


# --- load_export on real MySQL --------------------------------------------------


async def test_truncated_export_is_refused_every_time_until_a_good_one(live, template):
    half = {name: n // 2 for name, n in LIVE.items()}
    expected = ("total 400 -> 200 (-50.0%)", "strong 40 -> 20", "middle 100 -> 50")
    for _ in range(2):  # the daily retry is refused again, just as harmlessly
        await _assert_refused(live, template, half, *expected)
    good = await live.load_export(_export("20270101"), _records(template, "20270101", LIVE))
    assert good.status == "loaded"
    assert {export for _, export in await _live(live)} == {"oncotagger_outputs_20270101"}


@pytest.mark.parametrize(
    "shift, expected",
    [
        ({"IIb": 30, "IV": 190}, "strong 40 -> 50 (+25.0%)"),
        ({"IIb": 10, "IV": 210}, "strong 40 -> 30 (-25.0%)"),
        ({"IIIb": 20, "IV": 220}, "middle 100 -> 80 (-20.0%)"),
    ],
)
async def test_class_skew_with_an_unchanged_total_is_refused(live, template, shift, expected):
    await _assert_refused(live, template, {**LIVE, **shift}, expected)


async def test_small_change_loads_with_counts(live, template):
    classes = {**LIVE, "IIb": 21, "IIIb": 37, "IV": 205}
    result = await live.load_export(_export("20261201"), _records(template, "20261201", classes))
    assert result.status == "loaded" and result.n_records == 403
    assert result.counts.as_dict() == {
        "before": LIVE_COUNTS,
        "after": {"total": 403, "strong": 41, "middle": 97, "other": 265},
    }


async def test_the_fraction_is_configurable(live, template, monkeypatch):
    classes = {**LIVE, "IIb": 24}  # strong +10%
    await _assert_refused(live, template, classes, "strong 40 -> 44")
    monkeypatch.setattr(settings, "oncotagger_max_change_fraction", 0.1)
    result = await live.load_export(_export("20261201"), _records(template, "20261201", classes))
    assert result.status == "loaded"


async def test_acceptance_covers_one_file_only(live, template):
    small = {"Ib": 20, "IV": 20}
    # Another file's SHA-256 accepts nothing, even one uploaded under the same name.
    other = _export("20261201", "abc").sha256
    await _assert_refused(live, template, small, "total 400 -> 40", accept_large_change=other)

    accepted = _export("20261201")
    result = await live.load_export(
        accepted, _records(template, "20261201", small), accept_large_change=accepted.sha256
    )
    assert result.status == "loaded" and result.counts.after.total == 40
    assert (await live.get_import(accepted.export_id)).status == STATUS_DONE

    # Not carried over to the next export, not even with the same argument still set.
    tiny = {"Ib": 10, "IV": 10}
    await _assert_refused(live, template, tiny, "total 40 -> 20", date="20270101")
    await _assert_refused(
        live, template, tiny, "total 40 -> 20", date="20270101",
        accept_large_change=accepted.sha256,
    )


async def test_only_the_producers_own_rows_are_compared(live, template):
    """A first load of another producer passes, and its rows never pad the counts."""
    others = _records(template, "20261101", {"IV": 400}, producer="other-assessor")
    other_export = oi.ExportInfo("other-1", "20261101", "other.jsonl", "e" * 64)
    assert (
        await live.load_export(other_export, others, producer="other-assessor")
    ).status == "loaded"
    await _assert_refused(live, template, {**LIVE, "IV": 100}, "total 400 -> 300")
    assert len(await live.fetch_records("other-assessor")) == 400


async def test_classes_are_counted_by_their_exact_spelling(live):
    """The column's collation may ignore case; the class groups must not."""
    _sync_query(f"UPDATE {live.table} SET final_class = 'iiia' WHERE final_class = 'IIIa' LIMIT 25")
    async with live._pool.acquire() as conn:
        async with conn.cursor() as cursor:
            counts = await live._class_counts(cursor, live.table, "oncotagger")
    assert counts == ClassCounts(total=400, strong=40, middle=75, other=285)


async def test_an_older_export_is_superseded_whatever_its_size(live, template):
    old = _export("20261001")
    with pytest.raises(StaleExportError):
        await live.load_export(
            old, _records(template, "20261001", {"IV": 1}), accept_large_change=old.sha256
        )
    assert (await live.get_import(old.export_id)).status == STATUS_SUPERSEDED


# --- the two commands on real MySQL ---------------------------------------------

# The fixture tarball has 4 genes (2 strong, 1 middle, 1 other) against 400 live.
FIXTURE_COUNTS = {"total": 4, "strong": 2, "middle": 1, "other": 1}


@pytest.fixture
def shrunken(live, tmp_path, monkeypatch):
    """A 20261201 tarball with 4 genes, and settings pointing at the test tables."""
    prefix = live.table[: -len("gene_assessments")]
    monkeypatch.setattr(settings, "assessment_db_table_prefix", prefix)
    path = build_tarball(tmp_path / "shrunken", "20261201")
    return SimpleNamespace(path=path, sha256=oi.sha256_file(path), store=live)


async def test_sync_command_refuses_then_accepts_that_file(shrunken, monkeypatch, capsys):
    files = {shrunken.path.name: shrunken.path.read_bytes()}
    monkeypatch.setattr(settings, "oncotagger_sync_enabled", True)
    monkeypatch.setattr(settings, "oncotagger_export_dir", EXPORT_DIR)
    monkeypatch.setattr(settings, "oncotagger_spool_dir", str(shrunken.path.parent))
    monkeypatch.setattr(databricks_files, "workspace_client", lambda: _client(files))
    before = await _live(shrunken.store)

    async def sync(*argv):
        code = await asyncio.to_thread(oncotagger_sync.main, list(argv))
        return code, json.loads(capsys.readouterr().out)

    counts = {"before": LIVE_COUNTS, "after": FIXTURE_COUNTS}
    for argv in ([], [], ["--accept-large-change", "a" * 64]):
        code, summary = await sync(*argv)
        assert code == 1 and summary["status"] == "refused"
        assert summary["counts"] == counts
        assert shrunken.sha256 in summary["load"]["detail"]
        assert await _live(shrunken.store) == before
        record = await shrunken.store.get_import("oncotagger_outputs_20261201")
        assert record.status == STATUS_FAILED

    code, summary = await sync("--accept-large-change", shrunken.sha256.upper())
    assert code == 0 and summary["status"] == "loaded" and summary["counts"] == counts
    assert await shrunken.store.live_export_ids("oncotagger") == ["oncotagger_outputs_20261201"]


async def test_import_command_refuses_then_accepts_that_file(shrunken, tmp_path, capsys):
    out = tmp_path / "out" / "records.jsonl"
    argv = ["--tarball", str(shrunken.path), "--load-mysql", "--out", str(out)]
    before = await _live(shrunken.store)
    assert await asyncio.to_thread(oi.main, argv) == 3
    assert "refused: oncotagger_outputs_20261201: gene counts changed" in capsys.readouterr().err
    assert await _live(shrunken.store) == before and not out.exists()

    argv += ["--accept-large-change", shrunken.sha256]
    assert await asyncio.to_thread(oi.main, argv) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["counts"] == {"before": LIVE_COUNTS, "after": FIXTURE_COUNTS}
    assert len(out.read_text().splitlines()) == 4


# --- the published bytes are the hashed bytes -------------------------------------


def _without_one_gene(relative, data):
    """A consistent export of 3 genes: SYNTHOT3 (class IV) is gone everywhere."""
    if relative.endswith("genes/SYNTHOT3.json"):
        return None
    if relative.endswith(".tsv"):
        return b"".join(x for x in data.splitlines(True) if not x.startswith(b"SYNTHOT3\t"))
    return data


def _other_hgnc_id(relative, data):
    """The same genes and classes, but SYNTHOT1's record has another HGNC ID."""
    return data.replace(b"HGNC:999101", b"HGNC:999901") if relative.endswith(".json") else data


def _replace_file(monkeypatch, path, data: bytes, moment: str, how: str) -> list:
    """Replace ``path`` while oi.main runs; returns a list with one entry once done."""
    done = []

    def replace():
        inode = path.stat().st_ino
        if how == "in_place":
            path.write_bytes(data)
        else:
            other = path.with_name("incoming")
            other.write_bytes(data)
            other.replace(path)
        assert (path.stat().st_ino == inode) == (how == "in_place")
        done.append(True)

    if moment == "after_hashing":
        real_info = oi.export_info

        def info_then_replace(*args, **kwargs):
            info = real_info(*args, **kwargs)
            replace()
            return info

        monkeypatch.setattr(oi, "export_info", info_then_replace)
    else:
        real_members, passes = oi._iter_members, []

        def members(archive_path):
            passes.append(archive_path)
            if len(passes) == 2:
                replace()
            return real_members(archive_path)

        monkeypatch.setattr(oi, "_iter_members", members)
    return done


@pytest.fixture
def spool(tmp_path, monkeypatch):
    path = tmp_path / "spool"
    path.mkdir()
    monkeypatch.setattr(settings, "oncotagger_spool_dir", str(path))
    return path


@pytest.mark.parametrize("how", ["in_place", "rename_over"])
@pytest.mark.parametrize("moment", ["after_hashing", "between_passes"])
async def test_a_replaced_file_never_borrows_the_acceptance(
    shrunken, spool, tmp_path, monkeypatch, moment, how
):
    """MySQL, the JSONL and the scores all come from the file that was accepted."""
    other = build_tarball(tmp_path / "other", "20261201", mutate=_other_hgnc_id).read_bytes()
    done = _replace_file(monkeypatch, shrunken.path, other, moment, how)
    out = tmp_path / "out" / "records.jsonl"
    argv = ["--tarball", str(shrunken.path), "--load-mysql", "--out", str(out), "--write-scores"]
    argv += ["--accept-large-change", shrunken.sha256]
    assert await asyncio.to_thread(oi.main, argv) == 0
    assert done == [True] and oi.sha256_file(shrunken.path) != shrunken.sha256

    ids = {assessment_id for assessment_id, _ in await _live(shrunken.store)}
    assert len(ids) == 4 and "oncotagger:20261201:HGNC:999101" in ids
    assert {json.loads(x)["assessment_id"] for x in out.read_text().splitlines()} == ids
    scores = policy.read_scores(policy.scores_path(out))
    assert set(scores) == ids
    record = await shrunken.store.get_import("oncotagger_outputs_20261201")
    assert record.status == STATUS_DONE and record.sha256 == shrunken.sha256
    assert list(spool.iterdir()) == []


@pytest.mark.parametrize("how", ["in_place", "rename_over"])
async def test_a_refused_file_cannot_be_replaced_by_a_passing_one(
    store, spool, tmp_path, monkeypatch, capsys, how  # noqa: F811
):
    """3 genes over 4 live ones is refused, even if a 4-gene file takes its place
    once it is hashed. Nothing of either file goes live and no copy is left."""
    monkeypatch.setattr(
        settings, "assessment_db_table_prefix", store.table[: -len("gene_assessments")]
    )
    first = build_tarball(tmp_path / "first", "20261101")
    assert await asyncio.to_thread(oi.main, ["--tarball", str(first), "--load-mysql"]) == 0
    before = await _live(store)
    assert len(before) == 4

    path = build_tarball(tmp_path / "new", "20261201", mutate=_without_one_gene)
    sha256 = oi.sha256_file(path)
    passing = build_tarball(tmp_path / "other", "20261201").read_bytes()
    done = _replace_file(monkeypatch, path, passing, "after_hashing", how)
    assert await asyncio.to_thread(oi.main, ["--tarball", str(path), "--load-mysql"]) == 3
    assert done == [True] and "total 4 -> 3" in capsys.readouterr().err
    assert await _live(store) == before
    record = await store.get_import("oncotagger_outputs_20261201")
    assert record.status == STATUS_FAILED and record.sha256 == sha256
    assert list(spool.iterdir()) == []


def test_jsonl_only_output_comes_from_the_hashed_file(spool, tmp_path, monkeypatch):
    path = build_tarball(tmp_path / "new", "20261201")
    other = build_tarball(tmp_path / "other", "20261201", mutate=_other_hgnc_id).read_bytes()
    done = _replace_file(monkeypatch, path, other, "between_passes", "in_place")
    out = tmp_path / "records.jsonl"
    assert oi.main(["--tarball", str(path), "--out", str(out)]) == 0
    assert done == [True] and "HGNC:999101" in out.read_text()
    assert "HGNC:999901" not in out.read_text()
    assert list(spool.iterdir()) == []


def test_a_failed_copy_leaves_nothing_behind(spool, tmp_path, monkeypatch):
    path = build_tarball(tmp_path / "new", "20261201")
    monkeypatch.setattr(oi, "SPOOL_CHUNK_BYTES", 64)

    class DiskFull:
        def __init__(self):
            self.reads = 0

        def sha256(self):
            return self

        def update(self, chunk):
            self.reads += 1
            if self.reads == 3:
                assert len(list(spool.iterdir())) == 1  # the copy is under way
                raise OSError("synthetic: no space left on device")

    monkeypatch.setattr(oi, "hashlib", DiskFull())
    with pytest.raises(OSError, match="no space left"):
        oi.main(["--tarball", str(path), "--out", str(tmp_path / "records.jsonl")])
    assert list(spool.iterdir()) == [] and path.is_file()


@pytest.mark.parametrize("value", ["", "all", "oncotagger_outputs_20261201", "f" * 63])
def test_acceptance_must_be_a_sha256(value, capsys):
    with pytest.raises(SystemExit):
        oncotagger_sync.main(["--accept-large-change", value])
    with pytest.raises(SystemExit):
        oi.main(["--tarball", "x.tar.gz", "--load-mysql", "--accept-large-change", value])
    assert capsys.readouterr().err.count("64 hex digits") == 2


def test_import_acceptance_needs_load_mysql(capsys):
    argv = ["--tarball", "x.tar.gz", "--out", "x.jsonl", "--accept-large-change", "f" * 64]
    with pytest.raises(SystemExit):
        oi.main(argv)
    assert "--accept-large-change needs --load-mysql" in capsys.readouterr().err
