import io
import json
import os
import time
from pathlib import Path

from google.auth.transport.requests import AuthorizedSession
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
        self.creds = creds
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

    def upload_file_resumable(
        self,
        local_path: Path,
        parent_id: str,
        session_file: Path,
        mime_type: str = "video/mp4",
        drive_name: str | None = None,
        chunk_size: int = 8 * 1024 * 1024,
    ) -> dict:
        """Fast 32MB-chunk resumable upload that persists its session URI to survive restarts."""
        target_name = drive_name or local_path.name
        total_bytes = local_path.stat().st_size
        total_mb = total_bytes / (1024 * 1024)
        authed = AuthorizedSession(self.creds)

        def _load_sessions() -> dict:
            if session_file.exists():
                try:
                    return json.loads(session_file.read_text(encoding="utf-8"))
                except Exception:
                    return {}
            return {}

        def _save_sessions(data: dict) -> None:
            session_file.parent.mkdir(parents=True, exist_ok=True)
            session_file.write_text(json.dumps(data, indent=2), encoding="utf-8")

        def _fmt_eta(sec: float) -> str:
            s = max(0, int(sec))
            m, s = divmod(s, 60)
            h, m = divmod(m, 60)
            if h:
                return f"{h}h{m:02d}m"
            return f"{m}m{s:02d}s" if m else f"{s}s"

        sessions = _load_sessions()
        entry = sessions.get(target_name)
        session_uri = None
        offset = 0

        if entry and entry.get("total_bytes") == total_bytes and entry.get("parent_id") == parent_id and entry.get("uri"):
            probe = authed.put(
                entry["uri"],
                headers={"Content-Length": "0", "Content-Range": f"bytes */{total_bytes}"},
                timeout=30,
            )
            if probe.status_code in (200, 201):
                sessions.pop(target_name, None)
                _save_sessions(sessions)
                print(f"[upload-progress] pct=100.0 speed=done eta=0s label={target_name} ({total_mb:.0f}/{total_mb:.0f} MB)", flush=True)
                return probe.json()
            if probe.status_code == 308:
                session_uri = entry["uri"]
                rng = probe.headers.get("Range", "")
                if "-" in rng:
                    offset = int(rng.split("-")[-1]) + 1
                pct = 100.0 * offset / max(1, total_bytes)
                print(f"[upload-progress] pct={pct:.1f} speed=resuming eta=calculating... label={target_name} ({offset / (1024*1024):.0f}/{total_mb:.0f} MB)", flush=True)

        if not session_uri:
            init_resp = authed.post(
                "https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&fields=id,name,webViewLink",
                json={"name": target_name, "parents": [parent_id]},
                headers={
                    "X-Upload-Content-Type": mime_type,
                    "X-Upload-Content-Length": str(total_bytes),
                },
                timeout=30,
            )
            init_resp.raise_for_status()
            session_uri = init_resp.headers["Location"]
            sessions[target_name] = {
                "uri": session_uri,
                "local_path": str(local_path),
                "parent_id": parent_id,
                "total_bytes": total_bytes,
                "uploaded_bytes": 0,
            }
            _save_sessions(sessions)
            print(f"[upload-progress] pct=0.5 speed=starting eta=calculating... label={target_name} (0/{total_mb:.0f} MB)", flush=True)

        t_start = time.time()
        bytes_this_run = 0
        with open(local_path, "rb") as fh:
            while offset < total_bytes:
                fh.seek(offset)
                chunk = fh.read(chunk_size)
                if not chunk:
                    break
                end = offset + len(chunk) - 1
                resp = None
                for attempt in range(4):
                    try:
                        resp = authed.put(
                            session_uri,
                            data=chunk,
                            headers={
                                "Content-Length": str(len(chunk)),
                                "Content-Range": f"bytes {offset}-{end}/{total_bytes}",
                                "Content-Type": mime_type,
                            },
                            timeout=180,
                        )
                        if resp.status_code in (200, 201, 308):
                            break
                        if resp.status_code in (429, 500, 502, 503, 504):
                            time.sleep(2 ** attempt)
                            continue
                        resp.raise_for_status()
                    except Exception:
                        if attempt == 3:
                            raise
                        time.sleep(2 ** attempt)

                assert resp is not None
                if resp.status_code in (200, 201):
                    sessions = _load_sessions()
                    sessions.pop(target_name, None)
                    _save_sessions(sessions)
                    print(f"[upload-progress] pct=100.0 speed=done eta=0s label={target_name} ({total_mb:.0f}/{total_mb:.0f} MB)", flush=True)
                    return resp.json()

                if resp.status_code == 308:
                    rng = resp.headers.get("Range", "")
                    new_offset = int(rng.split("-")[-1]) + 1 if "-" in rng else (end + 1)
                    bytes_this_run += max(0, new_offset - offset)
                    offset = new_offset
                    sessions = _load_sessions()
                    if target_name in sessions:
                        sessions[target_name]["uploaded_bytes"] = offset
                        _save_sessions(sessions)
                    elapsed = max(0.1, time.time() - t_start)
                    bps = bytes_this_run / elapsed
                    mbps = bps / (1024 * 1024)
                    eta_str = _fmt_eta((total_bytes - offset) / bps) if bps > 0 else "..."
                    pct = 100.0 * offset / max(1, total_bytes)
                    print(
                        f"[upload-progress] pct={pct:.1f} speed={mbps:.1f}MB/s eta={eta_str} "
                        f"label={target_name} ({offset / (1024*1024):.0f}/{total_mb:.0f} MB)",
                        flush=True,
                    )

        raise RuntimeError(f"Resumable upload ended unexpectedly for {target_name}")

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
