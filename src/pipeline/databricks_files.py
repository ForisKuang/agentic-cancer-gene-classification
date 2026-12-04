"""Read files from a Databricks Unity Catalog volume through the Files API.

Uses the official ``databricks-sdk`` with OAuth machine-to-machine (service
principal) auth from DATABRICKS_HOST, DATABRICKS_CLIENT_ID and
DATABRICKS_CLIENT_SECRET. Only the Files API is used (no SQL warehouse, no
cluster):

- ``WorkspaceClient.files.list_directory_contents(directory_path)`` ->
  iterator of ``DirectoryEntry(name, path, file_size, last_modified, is_directory)``
  (the SDK follows ``next_page_token`` itself);
- ``WorkspaceClient.files.download(file_path)`` -> ``DownloadResponse`` whose
  ``contents`` is a streaming binary file object.

(Names checked against databricks-sdk 0.172.0:
databricks/sdk/service/files.py ``FilesAPI`` and databricks/sdk/mixins/files.py
``FilesExt.download``.)

The service principal needs USE CATALOG, USE SCHEMA and READ VOLUME on the
volume; see README "OncoTagger import". Secrets are never logged.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, BinaryIO, List, Optional

from src.config import settings


class DatabricksConfigError(RuntimeError):
    """Databricks credentials are missing."""


@dataclass(frozen=True)
class RemoteFile:
    name: str
    path: str
    size: Optional[int]
    last_modified: Optional[int]  # epoch milliseconds, as the API returns it


def workspace_client() -> Any:
    """A WorkspaceClient authenticated as the configured service principal (OAuth M2M)."""
    values = {
        "DATABRICKS_HOST": settings.databricks_host,
        "DATABRICKS_CLIENT_ID": settings.databricks_client_id,
        "DATABRICKS_CLIENT_SECRET": settings.databricks_client_secret,
    }
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise DatabricksConfigError(f"Databricks credentials missing: {', '.join(missing)}")
    from databricks.sdk import WorkspaceClient

    return WorkspaceClient(
        host=settings.databricks_host,
        client_id=settings.databricks_client_id,
        client_secret=settings.databricks_client_secret,
        auth_type="oauth-m2m",
    )


def list_files(client: Any, directory: str) -> List[RemoteFile]:
    """Regular files directly inside ``directory`` (not recursive)."""
    files = []
    for entry in client.files.list_directory_contents(directory):
        if entry.is_directory or not entry.name:
            continue
        path = entry.path or f"{directory.rstrip('/')}/{entry.name}"
        files.append(RemoteFile(entry.name, path, entry.file_size, entry.last_modified))
    return files


def open_download(client: Any, path: str) -> BinaryIO:
    """A forward-only binary stream of the file at ``path``; the caller closes it."""
    response = client.files.download(path)
    if response.contents is None:
        raise RuntimeError(f"Databricks returned no content for {path}")
    return response.contents
