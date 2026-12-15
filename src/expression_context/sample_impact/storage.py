"""Serialize commits and removals across processes on the existing run directory."""

import fcntl
import os
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from ..sample_runs.storage import SampleStorage
from .models import ImpactRecord


class StaleWrite(Exception):
    pass


def path_for(storage: SampleStorage, run_id: str) -> Path:
    return storage.resolve(f"{run_id}/impact.json")


@contextmanager
def _locked(directory: Path):
    # A directory inode is stable across record replacements. Never create it.
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if not os.path.samestat(os.fstat(fd), directory.stat()):
            raise FileNotFoundError
        yield
    finally:
        os.close(fd)


def delete_run(storage: SampleStorage, run_id: str):
    directory = path_for(storage, run_id).parent
    try:
        with _locked(directory):
            storage.delete(run_id)
    except FileNotFoundError:
        if storage.exists(run_id):
            raise


def read(storage: SampleStorage, run_id: str) -> ImpactRecord:
    raw = path_for(storage, run_id).read_bytes()
    try:
        record = ImpactRecord.model_validate_json(raw)
        if record.run_id != run_id:
            raise ValueError
        return record
    except ValueError:
        # Validation errors can include the entire input document.
        raise OSError("Invalid stored IMPACT record") from None


def _revision(directory: Path) -> bytes:
    try:
        return (directory / ".impact-revision").read_bytes()
    except FileNotFoundError:
        return b""


def revision(storage: SampleStorage, run_id: str) -> bytes:
    directory = path_for(storage, run_id).parent
    with _locked(directory):
        return _revision(directory)


def _write(path: Path, data: bytes):
    with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        try:
            temp.write(data)
            temp.flush()
            os.fsync(temp.fileno())
            temp.close()
            os.replace(temp.name, path)
        finally:
            Path(temp.name).unlink(missing_ok=True)


def remove(storage: SampleStorage, run_id: str):
    path = path_for(storage, run_id)
    with _locked(path.parent):
        path.stat()
        # Leave a tombstone even after the last attachment has gone.
        _write(path.parent / ".impact-revision", uuid4().bytes)
        path.unlink()


def replace(
    storage: SampleStorage, record: ImpactRecord, expected: bytes, *, annotation=False
) -> bytes:
    path = path_for(storage, record.run_id)
    data = record.model_dump_json().encode()
    with _locked(path.parent):
        if expected != _revision(path.parent):
            raise StaleWrite
        if annotation:
            path.stat()
        else:
            # Fence older writers before publishing. Failure can only invalidate
            # pending annotation work, never remove the prior upload.
            expected = uuid4().bytes
            _write(path.parent / ".impact-revision", expected)
        _write(path, data)
        return expected
