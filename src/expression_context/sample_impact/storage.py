"""The run directory is the lifetime boundary. Never create it during attachment."""

import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from ..sample_runs.storage import SampleStorage
from .models import ImpactRecord


def path_for(storage: SampleStorage, run_id: str) -> Path:
    return storage.resolve(f"{run_id}/impact.json")


def read(storage: SampleStorage, run_id: str) -> ImpactRecord:
    return ImpactRecord.model_validate_json(path_for(storage, run_id).read_bytes())


def replace(storage: SampleStorage, record: ImpactRecord) -> None:
    path = path_for(storage, record.run_id)
    with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        try:
            temp.write(record.model_dump_json().encode())
            temp.flush()
            os.fsync(temp.fileno())
            temp.close()
            os.replace(temp.name, path)
        finally:
            Path(temp.name).unlink(missing_ok=True)
