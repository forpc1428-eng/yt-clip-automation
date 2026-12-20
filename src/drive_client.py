import io
import os
from pathlib import Path

from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload

from .auth import load_google_credentials
from .utils import retry_call

FOLDER_MIME = "application/vnd.google-apps.folder"


class DriveClient:
    def __init__(self, root_folder_id: str | None = None):
        self.root_folder_id = (root_folder_id or os.getenv("DRIVE_FOLDER_ID", "")).strip()
        if not self.root_folder_id:
            raise RuntimeError("DRIVE_FOLDER_ID is not set in .env / GitHub Secrets.")
        creds = load_google_credentials()
        self.service = build("drive", "v3", credentials=creds, cache_discovery=False)

    def ensure_subfolder(self, name: str, parent_id: str | None = None) -> str:
        parent = parent_id or self.root_folder_id
        safe = name.replace("'", "\\'")
        q = (
            f"'{parent}' in parents and name = '{safe}' "
            f"and mimeType = '{FOLDER_MIME}' and trashed = false"
        )
        resp = self.service.files().list(q=q, fields="files(id, name)", pageSize=5).execute()
        files = resp.get("files", [])
        if files:
            return files[0]["id"]
        meta = {"name": name, "mimeType": FOLDER_MIME, "parents": [parent]}
        created = self.service.files().create(body=meta, fields="id").execute()
        return created["id"]

    def upload_file(self, local_path: Path, parent_id: str, mime_type: str = "video/mp4", drive_name: str | None = None) -> dict:
        def _do():
            meta = {"name": drive_name or local_path.name, "parents": [parent_id]}
            media = MediaFileUpload(str(local_path), mimetype=mime_type, resumable=True, chunksize=32 * 1024 * 1024)
            req = self.service.files().create(body=meta, media_body=media, fields="id, name, webViewLink")
            resp = None
            while resp is None:
                _, resp = req.next_chunk()
            return resp
        return retry_call(_do, retries=3, base_delay=3.0, label=f"Drive upload {local_path.name}")

    def find_file_by_name(self, name: str, parent_id: str) -> dict | None:
        safe = name.replace("'", "\\'")
        q = f"'{parent_id}' in parents and name = '{safe}' and trashed = false"
        resp = self.service.files().list(q=q, fields="files(id, name, size)", pageSize=5).execute()
        files = resp.get("files", [])
        return files[0] if files else None

    def list_files(self, folder_id: str, mime_prefix: str | None = None) -> list[dict]:
        q = f"'{folder_id}' in parents and trashed = false and mimeType != '{FOLDER_MIME}'"
        if mime_prefix:
            q += f" and mimeType contains '{mime_prefix}'"
        resp = self.service.files().list(
            q=q,
            orderBy="createdTime asc",
            fields="files(id, name, mimeType, size, createdTime, description)",
            pageSize=50,
        ).execute()
        return resp.get("files", [])

    def download_file(self, file_id: str, dest_path: Path) -> Path:
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        req = self.service.files().get_media(fileId=file_id)
        with io.FileIO(str(dest_path), "wb") as fh:
            downloader = MediaIoBaseDownload(fh, req, chunksize=8 * 1024 * 1024)
            done = False
            while not done:
                _, done = downloader.next_chunk()
        return dest_path

    def move_file(self, file_id: str, src_folder_id: str, dst_folder_id: str) -> None:
        self.service.files().update(
            fileId=file_id,
            addParents=dst_folder_id,
            removeParents=src_folder_id,
            fields="id, parents",
        ).execute()

    def prune_oldest_files(self, folder_id: str, keep_newest: int = 5) -> int:
        """Trash oldest cached source files so Drive never silently fills up."""
        files = self.list_files(folder_id)  # ordered oldest -> newest by createdTime
        excess = len(files) - max(1, keep_newest)
        removed = 0
        for f in files[:max(0, excess)]:
            try:
                self.service.files().update(fileId=f["id"], body={"trashed": True}).execute()
                print(f"      [drive] Pruned old cache file: {f.get('name')}")
                removed += 1
            except Exception as exc:
                print(f"      [drive] Could not prune {f.get('name')}: {exc}")
        return removed

    def get_folder_link(self, folder_id: str) -> str:
        return f"https://drive.google.com/drive/folders/{folder_id}"
