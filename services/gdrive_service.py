"""
Google Drive Backup & Restore Service for Payment Tracker.

Authentication supported (preserving compatibility with existing code & tests):
1. OAuth 2.0 Refresh Token (RECOMMENDED for personal Google Drive):
   GDRIVE_CLIENT_ID + GDRIVE_CLIENT_SECRET + GDRIVE_REFRESH_TOKEN
2. Service Account JSON (for Google Workspace Shared Drives):
   GDRIVE_SERVICE_ACCOUNT_JSON (file path or raw JSON) or local credentials.json

All backups remain strictly private to the owner's Google Drive account under
`PaymentTrackerBackup/` (`database/` and `proofs/<workspace_slug>/`).
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import config
from config import (
    GDRIVE_CLIENT_ID,
    GDRIVE_CLIENT_SECRET,
    GDRIVE_FOLDER_ID,
    GDRIVE_REFRESH_TOKEN,
    GDRIVE_SERVICE_ACCOUNT_JSON,
    logger,
)

_DB_BACKUP_RE = re.compile(r"^payment-(\d{4}-\d{2}-\d{2}-\d{4})\.db$")
_FOLDER_MIME = "application/vnd.google-apps.folder"
_PROOF_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}

_GDRIVE_PLACEHOLDER_MARKERS = (
    "placeholder",
    "fake",
    "your_",
    "changeme",
    "disabled",
    "example",
)


def _cfg(name: str, default: Any = None) -> Any:
    """Reads config values while respecting `@patch('services.gdrive_service.<VAR>')` in unit tests."""
    mod_val = globals().get(name)
    if mod_val not in (None, ""):
        return mod_val
    return getattr(config, name, default)


def _is_non_placeholder(val: Any) -> bool:
    if not val or not isinstance(val, str):
        return False
    cleaned = val.strip()
    if not cleaned:
        return False
    lowered = cleaned.lower()
    if lowered in ("none", "null", "false"):
        return False
    return not any(marker in lowered for marker in _GDRIVE_PLACEHOLDER_MARKERS)


def _escape_drive_q(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace("'", "\\'")


def is_gdrive_available() -> bool:
    """Checks if non-placeholder Google Drive credentials are configured."""
    sa_json = _cfg("GDRIVE_SERVICE_ACCOUNT_JSON")
    client_id = _cfg("GDRIVE_CLIENT_ID")
    client_secret = _cfg("GDRIVE_CLIENT_SECRET")
    refresh_token = _cfg("GDRIVE_REFRESH_TOKEN")

    has_sa = _is_non_placeholder(sa_json)
    has_oauth = (
        _is_non_placeholder(client_id)
        and _is_non_placeholder(client_secret)
        and _is_non_placeholder(refresh_token)
    )
    has_local_sa_file = os.path.exists("credentials.json")
    return bool(has_sa or has_oauth or has_local_sa_file)


def _get_gdrive_service():
    """Builds and returns an authenticated Google Drive API v3 resource."""
    try:
        from google.oauth2 import credentials, service_account
        from googleapiclient.discovery import build

        sa_json = _cfg("GDRIVE_SERVICE_ACCOUNT_JSON")
        client_id = _cfg("GDRIVE_CLIENT_ID")
        client_secret = _cfg("GDRIVE_CLIENT_SECRET")
        refresh_token = _cfg("GDRIVE_REFRESH_TOKEN")

        # 1. Check OAuth Refresh Token first when configured (best for personal Google Drive quota)
        if _is_non_placeholder(client_id) and _is_non_placeholder(client_secret) and _is_non_placeholder(refresh_token):
            creds = credentials.Credentials(
                token=None,
                refresh_token=str(refresh_token).strip(),
                token_uri="https://oauth2.googleapis.com/token",
                client_id=str(client_id).strip(),
                client_secret=str(client_secret).strip(),
                scopes=["https://www.googleapis.com/auth/drive.file"],
            )
            return build("drive", "v3", credentials=creds, cache_discovery=False)

        # 2. Check Service Account from JSON file path or raw JSON string
        if _is_non_placeholder(sa_json):
            sa_raw = str(sa_json).strip()
            if os.path.exists(sa_raw):
                creds = service_account.Credentials.from_service_account_file(
                    sa_raw,
                    scopes=["https://www.googleapis.com/auth/drive.file", "https://www.googleapis.com/auth/drive"],
                )
                return build("drive", "v3", credentials=creds, cache_discovery=False)
            try:
                info = json.loads(sa_raw)
                creds = service_account.Credentials.from_service_account_info(
                    info,
                    scopes=["https://www.googleapis.com/auth/drive.file", "https://www.googleapis.com/auth/drive"],
                )
                return build("drive", "v3", credentials=creds, cache_discovery=False)
            except Exception as json_err:
                logger.warning(f"Could not parse GDRIVE_SERVICE_ACCOUNT_JSON: {json_err}")

        # 3. Check local credentials.json service account file
        if os.path.exists("credentials.json"):
            creds = service_account.Credentials.from_service_account_file(
                "credentials.json",
                scopes=["https://www.googleapis.com/auth/drive.file", "https://www.googleapis.com/auth/drive"],
            )
            return build("drive", "v3", credentials=creds, cache_discovery=False)

    except Exception as e:
        logger.warning(f"Google Drive authentication failed: {e}")

    return None


def _get_or_create_subfolder(service, folder_name: str, parent_id: str | None = None) -> str | None:
    """Finds or creates a private folder within Google Drive."""
    try:
        safe_name = _escape_drive_q(folder_name)
        q = f"name = '{safe_name}' and mimeType = '{_FOLDER_MIME}' and trashed = false"
        if parent_id:
            q += f" and '{_escape_drive_q(parent_id)}' in parents"
        else:
            q += " and 'root' in parents"

        results = service.files().list(
            q=q,
            spaces="drive",
            fields="files(id, name)",
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        ).execute()
        files = results.get("files", [])
        if files:
            return files[0]["id"]

        file_metadata: dict[str, Any] = {
            "name": folder_name,
            "mimeType": _FOLDER_MIME,
        }
        if parent_id:
            file_metadata["parents"] = [parent_id]

        folder = service.files().create(
            body=file_metadata,
            fields="id",
            supportsAllDrives=True,
        ).execute()
        return folder.get("id")
    except Exception as e:
        logger.error(f"Error creating folder '{folder_name}' on Google Drive: {e}")
        return parent_id or _cfg("GDRIVE_FOLDER_ID")


def _resolve_backup_root_folder(service) -> str | None:
    """
    Uses GDRIVE_FOLDER_ID if explicitly set; otherwise finds or creates
    the private root folder `PaymentTrackerBackup` in My Drive.
    """
    configured_id = _cfg("GDRIVE_FOLDER_ID")
    if _is_non_placeholder(configured_id):
        return str(configured_id).strip()
    root_name = str(_cfg("GDRIVE_BACKUP_ROOT_FOLDER", "PaymentTrackerBackup") or "PaymentTrackerBackup").strip()
    return _get_or_create_subfolder(service, root_name, parent_id=None)


def _resolve_backup_folders(service) -> tuple[str | None, str | None, str | None]:
    """Returns `(root_id, database_folder_id, proofs_folder_id)`."""
    root_id = _resolve_backup_root_folder(service)
    if not root_id:
        return None, None, None
    db_sub = str(_cfg("GDRIVE_BACKUP_SUBFOLDER", "database") or "database").strip()
    proofs_sub = str(_cfg("GDRIVE_PROOF_SUBFOLDER", "proofs") or "proofs").strip()
    db_folder_id = _get_or_create_subfolder(service, db_sub, parent_id=root_id)
    proofs_folder_id = _get_or_create_subfolder(service, proofs_sub, parent_id=root_id)
    return root_id, db_folder_id, proofs_folder_id


def _list_folder_items(
    service,
    folder_id: str,
    mime_filter: str | None = None,
    order_by: str | None = None,
) -> list[dict[str, Any]]:
    """Lists all non-trashed items directly inside `folder_id` across pages."""
    items: list[dict[str, Any]] = []
    q = f"'{_escape_drive_q(folder_id)}' in parents and trashed = false"
    if mime_filter == "folder":
        q += f" and mimeType = '{_FOLDER_MIME}'"
    elif mime_filter == "file":
        q += f" and mimeType != '{_FOLDER_MIME}'"

    page_token = None
    while True:
        kwargs: dict[str, Any] = {
            "q": q,
            "spaces": "drive",
            "fields": "nextPageToken, files(id, name, mimeType, size, createdTime, modifiedTime)",
            "pageSize": 1000,
            "supportsAllDrives": True,
            "includeItemsFromAllDrives": True,
        }
        if order_by:
            kwargs["orderBy"] = order_by
        if page_token:
            kwargs["pageToken"] = page_token
        resp = service.files().list(**kwargs).execute()
        items.extend(resp.get("files", []) or [])
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return items


def _find_child_file_id(service, folder_id: str, filename: str) -> str | None:
    q = (
        f"name = '{_escape_drive_q(filename)}' and "
        f"'{_escape_drive_q(folder_id)}' in parents and "
        f"mimeType != '{_FOLDER_MIME}' and trashed = false"
    )
    resp = service.files().list(
        q=q,
        spaces="drive",
        fields="files(id, name)",
        pageSize=1,
        supportsAllDrives=True,
        includeItemsFromAllDrives=True,
    ).execute()
    files = resp.get("files", []) or []
    return files[0]["id"] if files else None


def _upload_or_replace_in_folder(
    service,
    local_path: str | Path,
    folder_id: str,
    remote_name: str | None = None,
    mimetype: str = "application/octet-stream",
) -> str | None:
    """Uploads a local file into `folder_id`, replacing an existing file of the exact same name."""
    from googleapiclient.http import MediaFileUpload

    src = Path(local_path)
    target_name = remote_name or src.name
    media = MediaFileUpload(str(src), mimetype=mimetype, resumable=True)

    existing_id = _find_child_file_id(service, folder_id, target_name)
    if existing_id:
        updated = service.files().update(
            fileId=existing_id,
            media_body=media,
            fields="id, name",
            supportsAllDrives=True,
        ).execute()
        return updated.get("id") or existing_id

    metadata = {"name": target_name, "parents": [folder_id]}
    created = service.files().create(
        body=metadata,
        media_body=media,
        fields="id, name",
        supportsAllDrives=True,
    ).execute()
    return created.get("id")


def _download_drive_file_to_path(service, file_id: str, dest_path: Path) -> bool:
    """Downloads a Drive file by `file_id` atomically into `dest_path`."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_name(f"{dest_path.name}.dl_tmp.{uuid.uuid4().hex[:8]}")

    try:
        request = service.files().get_media(fileId=file_id, supportsAllDrives=True)
        with open(tmp_path, "wb") as fh:
            if hasattr(request, "execute") and not hasattr(request, "uri"):
                # Simple unit test mock fallback returning raw bytes
                data = request.execute()
                if isinstance(data, str):
                    data = data.encode("utf-8")
                fh.write(data or b"")
            else:
                from googleapiclient.http import MediaIoBaseDownload

                downloader = MediaIoBaseDownload(fh, request)
                done = False
                while not done:
                    _, done = downloader.next_chunk()
            fh.flush()
            os.fsync(fh.fileno())
        tmp_path.replace(dest_path)
        return True
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _is_db_backup_name(name: str) -> bool:
    return bool(name and _DB_BACKUP_RE.match(str(name)))


def _db_backup_sort_key(item: dict[str, Any]) -> tuple[float, str, str]:
    name = str(item.get("name") or "")
    parsed_ts = 0.0
    m = _DB_BACKUP_RE.match(name)
    if m:
        try:
            parsed_ts = datetime.strptime(m.group(1), "%Y-%m-%d-%H%M").replace(tzinfo=timezone.utc).timestamp()
        except Exception:
            parsed_ts = 0.0
    created = str(item.get("createdTime") or item.get("created_time") or "")
    return (parsed_ts, created, name)


def _guess_image_mime(file_path: Path) -> str:
    ext = file_path.suffix.lower()
    if ext == ".png":
        return "image/png"
    if ext == ".webp":
        return "image/webp"
    return "image/jpeg"


# ==============================================================================
# Existing Compatible Helpers (Receipts, Statements, Legacy JSON Backups)
# ==============================================================================


def upload_file_to_drive(file_path: str, destination_folder_name: str = "General") -> str | None:
    """
    Uploads a local file to Google Drive under the specified folder.
    Returns the uploaded file's Google Drive ID or None.
    """
    if not is_gdrive_available():
        return None

    if not os.path.exists(file_path):
        logger.warning(f"File not found for Drive upload: {file_path}")
        return None

    try:
        from googleapiclient.http import MediaFileUpload

        service = _get_gdrive_service()
        if not service:
            return None

        parent_id = _cfg("GDRIVE_FOLDER_ID") or None
        if destination_folder_name:
            target_folder_id = _get_or_create_subfolder(service, destination_folder_name, parent_id=parent_id)
        else:
            target_folder_id = parent_id

        file_name = os.path.basename(file_path)
        file_metadata: dict[str, Any] = {"name": file_name}
        if target_folder_id:
            file_metadata["parents"] = [target_folder_id]

        media = MediaFileUpload(file_path, resumable=True)
        uploaded = service.files().create(
            body=file_metadata,
            media_body=media,
            fields="id, webViewLink",
            supportsAllDrives=True,
        ).execute()

        drive_id = uploaded.get("id")
        logger.info(f"Successfully uploaded {file_name} to Google Drive (ID: {drive_id})")
        return drive_id
    except Exception as e:
        logger.error(f"Google Drive upload failed for {file_path}: {e}", exc_info=True)
        return None


def upload_receipt_to_drive(file_path: str) -> str | None:
    """Uploads a payment receipt to Google Drive."""
    return upload_file_to_drive(file_path, destination_folder_name="Receipts")


def upload_statement_to_drive(file_path: str) -> str | None:
    """Uploads a PDF or Excel statement report to Google Drive."""
    return upload_file_to_drive(file_path, destination_folder_name="Statements")


def rotate_drive_backups(max_retention: int = 7) -> int:
    """
    Rotates old JSON backups in Google Drive 'Backups' subfolder,
    keeping only the newest max_retention files.
    Returns the count of successfully deleted older backup files.
    """
    if not is_gdrive_available():
        return 0

    try:
        service = _get_gdrive_service()
        if not service:
            return 0

        parent_id = _cfg("GDRIVE_FOLDER_ID") or None
        backups_folder_id = _get_or_create_subfolder(service, "Backups", parent_id=parent_id)
        if not backups_folder_id:
            return 0

        q = f"'{_escape_drive_q(backups_folder_id)}' in parents and trashed = false"
        results = service.files().list(
            q=q,
            spaces="drive",
            fields="files(id, name, createdTime)",
            orderBy="createdTime desc",
            pageSize=100,
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        ).execute()

        files = results.get("files", [])
        deleted_count = 0
        if len(files) > max_retention:
            for old_file in files[max_retention:]:
                old_id = old_file.get("id")
                old_name = old_file.get("name")
                try:
                    service.files().delete(fileId=old_id, supportsAllDrives=True).execute()
                    deleted_count += 1
                    logger.info(f"Rotated old Google Drive backup {old_name} (ID: {old_id})")
                except Exception as del_err:
                    logger.warning(f"Could not delete old Google Drive backup {old_id}: {del_err}")

        return deleted_count
    except Exception as e:
        logger.error(f"Error rotating Google Drive backups: {e}", exc_info=True)
        return 0


def _record_gdrive_backup_timestamps() -> None:
    try:
        from database.db import LEDGER_LOCK, get_db_connection
        from services.backup_service import record_confirmed_backup
        from utils.dates import utc_now_iso

        now_utc = utc_now_iso()
        record_confirmed_backup(timestamp_iso=now_utc)
        with LEDGER_LOCK:
            with get_db_connection() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('last_drive_backup_at', ?, ?)",
                    (now_utc, now_utc),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('last_gdrive_backup_at', ?, ?)",
                    (now_utc, now_utc),
                )
                conn.commit()
    except Exception as e:
        logger.debug(f"Notice updating backup settings after Drive upload: {e}")


def upload_backup_to_drive(file_path: str, max_retention: int = 7) -> str | None:
    """
    Uploads a JSON database backup snapshot to Google Drive.
    Upon successful upload, records a confirmed backup (clearing is_dirty),
    updates last_drive_backup_at/last_gdrive_backup_at, and rotates old backups retaining max_retention.
    """
    drive_id = upload_file_to_drive(file_path, destination_folder_name="Backups")
    if drive_id:
        _record_gdrive_backup_timestamps()
        try:
            rotate_drive_backups(max_retention=max_retention)
        except Exception as e:
            logger.debug(f"Notice rotating legacy Drive JSON backups: {e}")
    return drive_id


# ==============================================================================
# Primary Daily SQLite Backup, Proof Image Sync, Retention (14), & Restore
# ==============================================================================


def enforce_drive_db_retention(
    service: Any,
    db_folder_id: str,
    retention_count: int = 14,
) -> list[str]:
    """
    Keeps only the newest `retention_count` `payment-YYYY-MM-DD-HHMM.db` files inside
    `db_folder_id` and deletes older DB backups. Proof images are never deleted here.
    """
    keep = max(1, int(retention_count))
    all_files = _list_folder_items(service, db_folder_id, mime_filter="file")
    db_files = [f for f in all_files if _is_db_backup_name(str(f.get("name") or ""))]
    db_files.sort(key=_db_backup_sort_key, reverse=True)

    deleted_names: list[str] = []
    for old in db_files[keep:]:
        old_id = old.get("id")
        old_name = str(old.get("name") or old_id)
        if not old_id:
            continue
        try:
            service.files().delete(fileId=old_id, supportsAllDrives=True).execute()
            deleted_names.append(old_name)
            logger.info(f"Rotated expired Google Drive DB backup: {old_name} (ID: {old_id})")
        except Exception as del_err:
            logger.warning(f"Could not delete expired Google Drive DB backup '{old_name}': {del_err}")
    return deleted_names


def upload_proof_to_drive(
    local_path: str | Path,
    ws_slug: str,
    filename: str | None = None,
    drive_service: Any = None,
) -> dict[str, Any]:
    """
    Uploads one workspace proof screenshot into `PaymentTrackerBackup/proofs/<ws_slug>/<filename>`.
    Existing proof files in Drive are never deleted automatically.
    """
    src = Path(local_path)
    if not src.exists() or not src.is_file():
        return {"success": False, "disabled": False, "file_id": "", "error": f"Local proof file not found: {src}"}

    if drive_service is None and not is_gdrive_available():
        return {"success": False, "disabled": True, "file_id": "", "error": "Google Drive credentials not configured"}

    try:
        service = drive_service or _get_gdrive_service()
        if not service:
            return {"success": False, "disabled": False, "file_id": "", "error": "Google Drive authentication failed"}

        _, _, proofs_folder_id = _resolve_backup_folders(service)
        if not proofs_folder_id:
            return {"success": False, "disabled": False, "file_id": "", "error": "Could not resolve Drive proofs folder"}

        clean_slug = re.sub(r"[^a-zA-Z0-9_-]", "_", str(ws_slug or "default").strip()) or "default"
        ws_folder_id = _get_or_create_subfolder(service, clean_slug, parent_id=proofs_folder_id)
        if not ws_folder_id:
            return {"success": False, "disabled": False, "file_id": "", "error": f"Could not resolve Drive folder for workspace '{clean_slug}'"}

        remote_name = filename or src.name
        file_id = _upload_or_replace_in_folder(
            service,
            local_path=src,
            folder_id=ws_folder_id,
            remote_name=remote_name,
            mimetype=_guess_image_mime(src),
        )
        logger.info(f"Uploaded proof screenshot '{clean_slug}/{remote_name}' to Google Drive (ID: {file_id}).")
        return {"success": True, "disabled": False, "file_id": file_id or "", "error": ""}
    except Exception as e:
        logger.error(f"Google Drive proof upload failed for '{src}': {e}", exc_info=True)
        return {"success": False, "disabled": False, "file_id": "", "error": str(e)}


def download_proof_from_drive(
    ws_slug: str,
    filename: str,
    dest_path: str | Path,
    drive_service: Any = None,
) -> bool:
    """
    Downloads a single workspace proof screenshot from `PaymentTrackerBackup/proofs/<ws_slug>/<filename>`.
    Guards against path traversal and missing files.
    """
    if drive_service is None and not is_gdrive_available():
        return False

    clean_slug = Path(str(ws_slug or "")).name
    clean_file = Path(str(filename or "")).name
    if not clean_slug or not clean_file or ".." in (clean_slug, clean_file):
        return False

    try:
        service = drive_service or _get_gdrive_service()
        if not service:
            return False
        _, _, proofs_folder_id = _resolve_backup_folders(service)
        if not proofs_folder_id:
            return False

        ws_items = _list_folder_items(service, proofs_folder_id, mime_filter="folder")
        ws_folder = next((f for f in ws_items if f.get("name") == clean_slug), None)
        if not ws_folder or not ws_folder.get("id"):
            return False

        file_id = _find_child_file_id(service, ws_folder["id"], clean_file)
        if not file_id:
            return False

        return _download_drive_file_to_path(service, file_id, Path(dest_path))
    except Exception as e:
        logger.warning(f"Could not download proof '{clean_slug}/{clean_file}' from Google Drive: {e}")
        return False


def sync_proofs_to_drive(
    proof_dir: Optional[Path] = None,
    drive_service: Any = None,
    proofs_folder_id: Optional[str] = None,
) -> dict[str, Any]:
    """
    Incrementally uploads local workspace proof screenshots (`PROOF_DIR/<ws_slug>/<filename>`)
    into `PaymentTrackerBackup/proofs/<ws_slug>/`.
    Skips `_pending/`, temp files, and files already on Drive with identical byte size.
    Never deletes proof images automatically.
    """
    if drive_service is None and not is_gdrive_available():
        return {"success": False, "disabled": True, "uploaded": 0, "skipped": 0, "failed": 0, "error": "Google Drive not configured"}

    root = Path(proof_dir or _cfg("PROOF_DIR", config.PROOF_DIR)).resolve()
    if not root.exists():
        return {"success": True, "disabled": False, "uploaded": 0, "skipped": 0, "failed": 0, "error": ""}

    service = drive_service or _get_gdrive_service()
    if not service:
        return {"success": False, "disabled": False, "uploaded": 0, "skipped": 0, "failed": 0, "error": "Google Drive authentication failed"}

    target_proofs_id = proofs_folder_id
    if not target_proofs_id:
        _, _, target_proofs_id = _resolve_backup_folders(service)
    if not target_proofs_id:
        return {"success": False, "disabled": False, "uploaded": 0, "skipped": 0, "failed": 0, "error": "Could not resolve Drive proofs folder"}

    uploaded = 0
    skipped = 0
    failed = 0

    for ws_entry in sorted(root.iterdir()):
        if not ws_entry.is_dir():
            continue
        if ws_entry.name == "_pending" or ws_entry.name.startswith("."):
            continue

        local_files = [
            f for f in sorted(ws_entry.iterdir())
            if f.is_file()
            and f.name != ".gitkeep"
            and ".tmp." not in f.name
            and f.suffix.lower() in _PROOF_IMAGE_EXTS
        ]
        if not local_files:
            continue

        ws_folder_id = _get_or_create_subfolder(service, ws_entry.name, parent_id=target_proofs_id)
        if not ws_folder_id:
            failed += len(local_files)
            continue

        try:
            existing_remote = _list_folder_items(service, ws_folder_id, mime_filter="file")
            existing_sizes: dict[str, int | None] = {}
            for rf in existing_remote:
                rname = str(rf.get("name") or "")
                rsize_raw = rf.get("size")
                try:
                    existing_sizes[rname] = int(rsize_raw) if rsize_raw is not None else None
                except (TypeError, ValueError):
                    existing_sizes[rname] = None
        except Exception as list_err:
            logger.warning(f"Could not list Drive proofs in '{ws_entry.name}': {list_err}")
            existing_sizes = {}

        for f in local_files:
            local_size = f.stat().st_size
            if f.name in existing_sizes:
                remote_size = existing_sizes[f.name]
                if remote_size is None or remote_size == local_size:
                    skipped += 1
                    continue
            try:
                _upload_or_replace_in_folder(
                    service,
                    local_path=f,
                    folder_id=ws_folder_id,
                    remote_name=f.name,
                    mimetype=_guess_image_mime(f),
                )
                uploaded += 1
            except Exception as up_err:
                failed += 1
                logger.warning(f"Failed syncing proof '{ws_entry.name}/{f.name}' to Google Drive: {up_err}")

    return {"success": failed == 0, "disabled": False, "uploaded": uploaded, "skipped": skipped, "failed": failed, "error": ""}


def backup_database_to_drive(
    db_path: Optional[Path] = None,
    retention_count: Optional[int] = None,
    timestamp: Optional[datetime] = None,
    drive_service: Any = None,
    sync_proofs: bool = True,
) -> dict[str, Any]:
    """
    Runs the full private Google Drive backup safely:
    1. Creates a hot SQLite snapshot via SQLite Online Backup API (`PRAGMA quick_check`).
    2. Uploads `payment-YYYY-MM-DD-HHMM.db` first to `PaymentTrackerBackup/database/`.
    3. Records confirmed backup settings.
    4. Incrementally syncs confirmed workspace proof images to `PaymentTrackerBackup/proofs/<ws_slug>/`.
    5. Only after DB upload succeeds, enforces retention (latest 14 `payment-*.db` files).
    """
    from services.azure_backup_service import build_backup_blob_name, create_safe_sqlite_snapshot

    if drive_service is None and not is_gdrive_available():
        logger.warning("Google Drive backup disabled: Google Drive credentials not configured.")
        return {
            "success": False,
            "disabled": True,
            "file_name": "",
            "file_id": "",
            "size_bytes": 0,
            "deleted_old_backups": [],
            "proofs_synced": 0,
            "error": "Google Drive credentials not configured",
        }

    keep_count = max(1, int(retention_count if retention_count is not None else _cfg("GDRIVE_BACKUP_RETENTION_COUNT", 14)))
    backup_name = build_backup_blob_name(timestamp)
    snapshot_path: Optional[Path] = None

    try:
        service = drive_service or _get_gdrive_service()
        if not service:
            return {
                "success": False,
                "disabled": False,
                "file_name": backup_name,
                "file_id": "",
                "size_bytes": 0,
                "deleted_old_backups": [],
                "proofs_synced": 0,
                "error": "Google Drive authentication failed",
            }

        _, db_folder_id, proofs_folder_id = _resolve_backup_folders(service)
        if not db_folder_id:
            return {
                "success": False,
                "disabled": False,
                "file_name": backup_name,
                "file_id": "",
                "size_bytes": 0,
                "deleted_old_backups": [],
                "proofs_synced": 0,
                "error": "Could not resolve PaymentTrackerBackup/database folder on Google Drive",
            }

        snapshot_path = create_safe_sqlite_snapshot(source_db_path=db_path)
        size_bytes = snapshot_path.stat().st_size

        file_id = _upload_or_replace_in_folder(
            service,
            local_path=snapshot_path,
            folder_id=db_folder_id,
            remote_name=backup_name,
            mimetype="application/x-sqlite3",
        )
        if not file_id:
            return {
                "success": False,
                "disabled": False,
                "file_name": backup_name,
                "file_id": "",
                "size_bytes": 0,
                "deleted_old_backups": [],
                "proofs_synced": 0,
                "error": "Drive upload returned empty file ID",
            }

        _record_gdrive_backup_timestamps()

        proofs_synced = 0
        if sync_proofs and proofs_folder_id:
            sync_res = sync_proofs_to_drive(
                proof_dir=_cfg("PROOF_DIR", config.PROOF_DIR),
                drive_service=service,
                proofs_folder_id=proofs_folder_id,
            )
            proofs_synced = int(sync_res.get("uploaded", 0))

        deleted_old = enforce_drive_db_retention(service, db_folder_id, retention_count=keep_count)
        logger.info(
            f"Google Drive DB backup complete: '{backup_name}' ({size_bytes} bytes, "
            f"proofs_synced={proofs_synced}, pruned={len(deleted_old)})."
        )
        return {
            "success": True,
            "disabled": False,
            "file_name": backup_name,
            "file_id": file_id,
            "size_bytes": size_bytes,
            "deleted_old_backups": deleted_old,
            "proofs_synced": proofs_synced,
            "error": "",
        }
    except Exception as e:
        logger.error(f"Google Drive database backup failed: {e}", exc_info=True)
        return {
            "success": False,
            "disabled": False,
            "file_name": backup_name,
            "file_id": "",
            "size_bytes": 0,
            "deleted_old_backups": [],
            "proofs_synced": 0,
            "error": str(e),
        }
    finally:
        if snapshot_path is not None and snapshot_path.exists():
            try:
                snapshot_path.unlink()
            except OSError:
                pass


def list_drive_backups(drive_service: Any = None) -> list[dict[str, Any]]:
    """Lists SQLite database backups (`payment-*.db`) in Google Drive, newest-first."""
    if drive_service is None and not is_gdrive_available():
        return []

    try:
        service = drive_service or _get_gdrive_service()
        if not service:
            return []
        _, db_folder_id, _ = _resolve_backup_folders(service)
        if not db_folder_id:
            return []

        all_files = _list_folder_items(service, db_folder_id, mime_filter="file")
        db_files = [f for f in all_files if _is_db_backup_name(str(f.get("name") or ""))]
        db_files.sort(key=_db_backup_sort_key, reverse=True)
        return [
            {
                "id": str(f.get("id") or ""),
                "name": str(f.get("name") or ""),
                "size": f.get("size"),
                "created_time": f.get("createdTime"),
                "modified_time": f.get("modifiedTime"),
            }
            for f in db_files
        ]
    except Exception as e:
        logger.error(f"Failed listing Google Drive backups: {e}", exc_info=True)
        return []


def restore_database_from_drive(
    backup_name_or_id: Optional[str] = None,
    target_db_path: Optional[Path] = None,
    force: bool = False,
    drive_service: Any = None,
) -> dict[str, Any]:
    """
    Downloads a SQLite database backup from Google Drive, checks `PRAGMA integrity_check`,
    refuses to overwrite an active DB unless `force=True`, saves a `.pre-restore` backup,
    and restores atomically into `target_db_path` (default `config.DB_PATH`).
    """
    if drive_service is None and not is_gdrive_available():
        return {"success": False, "error": "Google Drive credentials not configured"}

    try:
        service = drive_service or _get_gdrive_service()
        if not service:
            return {"success": False, "error": "Google Drive authentication failed"}

        available = list_drive_backups(drive_service=service)
        if not available:
            return {"success": False, "error": "No SQLite database backups found in Google Drive."}

        target_entry = None
        if backup_name_or_id:
            needle = str(backup_name_or_id).strip()
            target_entry = next(
                (b for b in available if b["name"] == needle or b["id"] == needle),
                None,
            )
            if not target_entry:
                return {"success": False, "error": f"Database backup '{needle}' not found on Google Drive."}
        else:
            target_entry = available[0]

        dest_db = Path(target_db_path or getattr(config, "DB_PATH")).resolve()
        if dest_db.exists() and not force:
            existing_conn = None
            try:
                existing_conn = sqlite3.connect(str(dest_db), timeout=5.0)
                cnt = existing_conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
                if cnt > 0:
                    return {
                        "success": False,
                        "error": (
                            f"Target database {dest_db} already contains {cnt} transaction(s). "
                            "Re-run with --force (or force=True) to overwrite safely."
                        ),
                    }
            except Exception:
                return {
                    "success": False,
                    "error": f"Target database {dest_db} already exists. Re-run with --force to replace it.",
                }
            finally:
                if existing_conn is not None:
                    try:
                        existing_conn.close()
                    except Exception:
                        pass

        dest_db.parent.mkdir(parents=True, exist_ok=True)
        tmp_dl = dest_db.with_name(f"{dest_db.name}.gdrive_restore_{uuid.uuid4().hex[:8]}")

        try:
            _download_drive_file_to_path(service, target_entry["id"], tmp_dl)

            check_conn = sqlite3.connect(str(tmp_dl), timeout=10.0)
            try:
                check_row = check_conn.execute("PRAGMA integrity_check;").fetchone()
                if not check_row or str(check_row[0]).lower() != "ok":
                    return {"success": False, "error": f"Downloaded Drive backup failed integrity check: {check_row}"}
            finally:
                check_conn.close()

            pre_restore_path = None
            if dest_db.exists():
                stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
                pre_restore_path = dest_db.with_name(f"{dest_db.name}.pre-restore-{stamp}")
                shutil.copy2(dest_db, pre_restore_path)

            replaced_via_file = False
            try:
                for suffix in ("-wal", "-shm"):
                    sidecar = Path(str(dest_db) + suffix)
                    if sidecar.exists():
                        sidecar.unlink()
                tmp_dl.replace(dest_db)
                replaced_via_file = True
            except OSError:
                replaced_via_file = False

            if not replaced_via_file:
                # Fallback if OS holds an open WAL handle: overwrite live DB cleanly via Online Backup API
                src_c = None
                dst_c = None
                try:
                    src_c = sqlite3.connect(str(tmp_dl), timeout=10.0)
                    dst_c = sqlite3.connect(str(dest_db), timeout=10.0)
                    src_c.backup(dst_c)
                    dst_c.commit()
                finally:
                    if dst_c is not None:
                        try:
                            dst_c.close()
                        except Exception:
                            pass
                    if src_c is not None:
                        try:
                            src_c.close()
                        except Exception:
                            pass
            logger.info(f"Restored SQLite database from Google Drive '{target_entry['name']}' -> {dest_db}.")
            return {
                "success": True,
                "file_name": target_entry["name"],
                "file_id": target_entry["id"],
                "restored_path": str(dest_db),
                "pre_restore_backup": str(pre_restore_path) if pre_restore_path else "",
            }
        finally:
            if tmp_dl.exists():
                try:
                    tmp_dl.unlink()
                except OSError:
                    pass
    except Exception as e:
        logger.error(f"Failed restoring database from Google Drive: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


def restore_proofs_from_drive(
    target_proof_dir: Optional[Path] = None,
    workspace_slug: Optional[str] = None,
    drive_service: Any = None,
) -> dict[str, Any]:
    """
    Downloads workspace-isolated proof screenshots from `PaymentTrackerBackup/proofs/<ws_slug>/`
    into `target_proof_dir` (default `config.PROOF_DIR`).
    Skips files already present locally with identical size. Never crosses workspace boundaries.
    """
    if drive_service is None and not is_gdrive_available():
        return {"success": False, "downloaded": 0, "skipped": 0, "error": "Google Drive credentials not configured"}

    dest_root = Path(target_proof_dir or _cfg("PROOF_DIR", config.PROOF_DIR)).resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    filter_slug = re.sub(r"[^a-zA-Z0-9_-]", "_", str(workspace_slug).strip()) if workspace_slug else None

    downloaded = 0
    skipped = 0
    try:
        service = drive_service or _get_gdrive_service()
        if not service:
            return {"success": False, "downloaded": 0, "skipped": 0, "error": "Google Drive authentication failed"}

        _, _, proofs_folder_id = _resolve_backup_folders(service)
        if not proofs_folder_id:
            return {"success": False, "downloaded": 0, "skipped": 0, "error": "Drive proofs folder not found"}

        ws_folders = _list_folder_items(service, proofs_folder_id, mime_filter="folder")
        for ws_folder in ws_folders:
            ws_name = str(ws_folder.get("name") or "").strip()
            ws_id = ws_folder.get("id")
            if not ws_name or not ws_id or ws_name == "_pending" or ".." in ws_name or "/" in ws_name or "\\" in ws_name:
                continue
            if filter_slug and ws_name != filter_slug:
                continue

            ws_dest_dir = (dest_root / ws_name).resolve()
            if dest_root not in ws_dest_dir.parents:
                continue
            ws_dest_dir.mkdir(parents=True, exist_ok=True)

            remote_files = _list_folder_items(service, ws_id, mime_filter="file")
            for rf in remote_files:
                fname = str(rf.get("name") or "").strip()
                fid = rf.get("id")
                if not fname or not fid or ".." in fname or "/" in fname or "\\" in fname:
                    skipped += 1
                    continue

                dest_file = (ws_dest_dir / fname).resolve()
                if ws_dest_dir not in dest_file.parents:
                    skipped += 1
                    continue

                if dest_file.exists():
                    try:
                        rsize = int(rf["size"]) if rf.get("size") is not None else None
                    except (TypeError, ValueError):
                        rsize = None
                    if rsize is None or dest_file.stat().st_size == rsize:
                        skipped += 1
                        continue

                try:
                    if _download_drive_file_to_path(service, fid, dest_file):
                        downloaded += 1
                    else:
                        skipped += 1
                except Exception as dl_err:
                    logger.warning(f"Failed downloading proof '{ws_name}/{fname}' from Drive: {dl_err}")
                    skipped += 1

        logger.info(f"Google Drive proof restore completed: downloaded={downloaded}, skipped={skipped}.")
        return {"success": True, "downloaded": downloaded, "skipped": skipped, "error": ""}
    except Exception as e:
        logger.error(f"Failed restoring proof images from Google Drive: {e}", exc_info=True)
        return {"success": False, "downloaded": downloaded, "skipped": skipped, "error": str(e)}
