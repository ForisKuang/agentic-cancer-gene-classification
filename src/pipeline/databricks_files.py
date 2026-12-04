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

Download path: by default the SDK's ``FilesExt.download`` first tries
presigned cloud-storage URLs ("IO_OFFLOAD"), then the workspace Files API
(databricks/sdk/mixins/files.py ``_default_endpoints``), so the pod would also
need egress to the storage account. The client sets the supported config
``disable_experimental_files_api_client=True`` (env
DATABRICKS_DISABLE_EXPERIMENTAL_FILES_API_CLIENT), which makes ``download``
use the plain ``FilesAPI.download`` (``GET /api/2.0/fs/files`` on the
workspace host, streamed). The 5 GB limit the SDK docs mention for that path
is far above the ~374 MB export.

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
    from databricks.sdk.config import Config

    config = Config(
        host=settings.databricks_host,
        client_id=settings.databricks_client_id,
        client_secret=settings.databricks_client_secret,
        auth_type="oauth-m2m",
        # Download straight from the workspace Files API (GET /api/2.0/fs/files on
        # DATABRICKS_HOST), never via presigned cloud-storage URLs: the workspace
        # IP access list is then the only egress control the job needs.
        disable_experimental_files_api_client=True,
    )
    return WorkspaceClient(config=config)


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
