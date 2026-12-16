"""
Azure Blob Storage Backup & Restore Service for Payment Tracker.

Handles:
1. Safe hot snapshots of the SQLite database using the SQLite Online Backup API.
2. Uploading timestamped database backups (e.g. payment-2026-12-16-0200.db) to a private container.
3. Automatic retention cleanup keeping only the latest N (default 14) database backups.
4. Uploading, downloading, and syncing payment proof screenshots to a private proof container.
5. Restoring database backups and proof images from Azure Blob Storage onto a new VM.

Gracefully degrades without crashing if AZURE_STORAGE_CONNECTION_STRING is unset or Azure fails.
"""

from __future__ import annotations

import os
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import config
from config import logger
from database.db import LEDGER_LOCK, get_db_connection
from utils.dates import get_current_time_in_tz, utc_now_iso

_BACKUP_NAME_RE = re.compile(r"^payment-(\d{4}-\d{2}-\d{2}-\d{4})\.db$")

_PLACEHOLDER_MARKERS = (
    "your_storage_account_name",
    "your_azure_storage_account_key_placeholder",
    "placeholder",
    "fakestorageaccount",
    "changeme",
    "disabled",
    "none",
    "null",
)


def is_azure_configured(connection_string: Optional[str] = None) -> bool:
    """Returns True if a non-placeholder Azure Storage connection string is configured."""
    conn_str = (
        connection_string
        if connection_string is not None
        else getattr(config, "AZURE_STORAGE_CONNECTION_STRING", "")
    )
    if not conn_str or not isinstance(conn_str, str):
        return False
    cleaned = conn_str.strip()
    if not cleaned:
        return False
    lowered = cleaned.lower()
    if any(marker in lowered for marker in _PLACEHOLDER_MARKERS):
        return False
    return (
        ("accountname=" in lowered and ("accountkey=" in lowered or "sharedaccesssignature=" in lowered))
        or "blobendpoint=" in lowered
        or "usedevelopmentstorage=true" in lowered
    )


def get_blob_service_client(connection_string: Optional[str] = None):
    """Creates an Azure BlobServiceClient from the configured connection string."""
    conn_str = (
        connection_string
        if connection_string is not None
        else getattr(config, "AZURE_STORAGE_CONNECTION_STRING", "")
    )
    if not is_azure_configured(conn_str):
        return None
    from azure.storage.blob import BlobServiceClient

    return BlobServiceClient.from_connection_string(conn_str.strip())


def ensure_private_container(blob_service_client: Any, container_name: str):
    """
    Gets or creates a private Azure Blob container (public access disabled by default).
    Works seamlessly with both the official Azure SDK and mock container/service clients.
    """
    container_client = blob_service_client.get_container_client(container_name)
    try:
        # Omitting public_access ensures the container is strictly Private (no anonymous read).
        container_client.create_container()
    except Exception as err:
        err_name = type(err).__name__
        err_str = str(err).lower()
        status_code = getattr(err, "status_code", None)
        if (
            err_name == "ResourceExistsError"
            or status_code == 409
            or "containeralreadyexists" in err_str
            or "already exists" in err_str
        ):
            pass
        else:
            raise
    return container_client


def create_safe_sqlite_snapshot(
    source_db_path: Optional[Path] = None,
    snapshot_path: Optional[Path] = None,
) -> Path:
    """
    Creates a transactionally consistent, self-contained SQLite copy using SQLite's
    Online Backup API without stopping the running bot or copying a half-written file.
    Verifies the resulting snapshot with PRAGMA quick_check.
    """
    src_path = Path(source_db_path or getattr(config, "DB_PATH")).resolve()
    if not src_path.exists():
        raise FileNotFoundError(f"SQLite database not found at {src_path}")

    if snapshot_path is None:
        snapshot_path = src_path.parent / f".azure_snapshot_{uuid.uuid4().hex[:10]}.db"
    else:
        snapshot_path = Path(snapshot_path).resolve()

    snapshot_path.parent.mkdir(parents=True, exist_ok=True)
    if snapshot_path.exists():
        snapshot_path.unlink()

    with LEDGER_LOCK:
        src_conn = None
        dst_conn = None
        try:
            src_conn = sqlite3.connect(str(src_path), timeout=30.0)
            src_conn.execute("PRAGMA busy_timeout = 30000;")
            dst_conn = sqlite3.connect(str(snapshot_path), timeout=30.0)
            src_conn.backup(dst_conn)
            dst_conn.commit()
            check_row = dst_conn.execute("PRAGMA quick_check;").fetchone()
            if not check_row or str(check_row[0]).lower() != "ok":
                raise RuntimeError(f"Snapshot integrity check failed: {check_row}")
        except Exception:
            if dst_conn is not None:
                try:
                    dst_conn.close()
                except Exception:
                    pass
                dst_conn = None
            if snapshot_path.exists():
                try:
                    snapshot_path.unlink()
                except OSError:
                    pass
            raise
        finally:
            if dst_conn is not None:
                try:
                    dst_conn.close()
                except Exception:
                    pass
            if src_conn is not None:
                try:
                    src_conn.close()
                except Exception:
                    pass

    return snapshot_path


def build_backup_blob_name(now: Optional[datetime] = None) -> str:
    """Generates a deterministic backup filename, e.g. payment-2026-12-16-0200.db."""
    dt = now or get_current_time_in_tz()
    return f"payment-{dt.strftime('%Y-%m-%d-%H%M')}.db"


def _backup_sort_key(blob_item: Any) -> tuple:
    """Sorts backup blobs newest-first using parsed filename timestamp, last_modified, and name."""
    name = getattr(blob_item, "name", None)
    if name is None and isinstance(blob_item, dict):
        name = blob_item.get("name", "")
    name = str(name or "")

    parsed_ts = 0.0
    m = _BACKUP_NAME_RE.match(name)
    if m:
        try:
            parsed_dt = datetime.strptime(m.group(1), "%Y-%m-%d-%H%M").replace(tzinfo=timezone.utc)
            parsed_ts = parsed_dt.timestamp()
        except Exception:
            parsed_ts = 0.0

    last_mod = getattr(blob_item, "last_modified", None)
    if last_mod is None and isinstance(blob_item, dict):
        last_mod = blob_item.get("last_modified")
    mod_ts = 0.0
    if isinstance(last_mod, datetime):
        if last_mod.tzinfo is None:
            last_mod = last_mod.replace(tzinfo=timezone.utc)
        mod_ts = last_mod.timestamp()

    return (parsed_ts, mod_ts, name)


def _is_db_backup_blob(name: str) -> bool:
    return name.startswith("payment-") and name.endswith(".db")


def enforce_backup_retention(container_client: Any, retention_count: int = 14) -> list[str]:
    """
    Keeps only the latest `retention_count` database backup blobs (`payment-*.db`)
    and deletes older backups from the container.
    Returns the list of deleted blob names.
    """
    keep = max(1, int(retention_count))
    blobs = list(container_client.list_blobs(name_starts_with="payment-"))
    db_blobs = []
    for b in blobs:
        b_name = getattr(b, "name", None)
        if b_name is None and isinstance(b, dict):
            b_name = b.get("name", "")
        if b_name and _is_db_backup_blob(str(b_name)):
            db_blobs.append((str(b_name), b))

    db_blobs.sort(key=lambda item: _backup_sort_key(item[1]), reverse=True)
    to_delete = db_blobs[keep:]

    deleted: list[str] = []
    for old_name, _ in to_delete:
        try:
            container_client.delete_blob(old_name)
            deleted.append(old_name)
            logger.info(f"Deleted expired Azure DB backup blob: {old_name}")
        except Exception as del_err:
            logger.warning(f"Failed to delete expired Azure DB backup blob '{old_name}': {del_err}")

    return deleted


def _guess_image_content_type(file_path: Path) -> str:
    ext = file_path.suffix.lower()
    if ext == ".png":
        return "image/png"
    if ext == ".webp":
        return "image/webp"
    return "image/jpeg"


def upload_proof_to_azure(
    local_path: str | Path,
    blob_name: str,
    connection_string: Optional[str] = None,
    container_name: Optional[str] = None,
    blob_service_client: Any = None,
) -> dict[str, Any]:
    """
    Uploads a single proof screenshot image to the private Azure Blob proof container.
    Never raises: returns a result dict and logs clearly on failure or when unconfigured.
    """
    src = Path(local_path)
    if not src.exists() or not src.is_file():
        msg = f"Local proof file does not exist: {src}"
        logger.warning(msg)
        return {"success": False, "disabled": False, "blob_name": "", "error": msg}

    try:
        client = blob_service_client or get_blob_service_client(connection_string=connection_string)
        if client is None:
            logger.info("Azure proof upload skipped: AZURE_STORAGE_CONNECTION_STRING is not configured.")
            return {
                "success": False,
                "disabled": True,
                "blob_name": "",
                "error": "Azure Storage not configured",
            }

        target_container = container_name or getattr(config, "AZURE_PROOF_CONTAINER", "payment-proofs")
        container_client = ensure_private_container(client, target_container)
        blob_client = container_client.get_blob_client(blob_name)

        upload_kwargs: dict[str, Any] = {"overwrite": True}
        try:
            from azure.storage.blob import ContentSettings

            upload_kwargs["content_settings"] = ContentSettings(
                content_type=_guess_image_content_type(src)
            )
        except Exception:
            pass

        with open(src, "rb") as f:
            try:
                blob_client.upload_blob(f, **upload_kwargs)
            except TypeError:
                # Fallback for minimal mock BlobClients that only accept (data, overwrite=True)
                f.seek(0)
                blob_client.upload_blob(f, overwrite=True)

        logger.info(f"Uploaded proof screenshot to Azure Blob '{target_container}/{blob_name}'.")
        return {"success": True, "disabled": False, "blob_name": blob_name, "error": ""}
    except Exception as e:
        logger.error(f"Azure proof upload failed for '{blob_name}': {e}")
        return {"success": False, "disabled": False, "blob_name": "", "error": str(e)}


def download_proof_from_azure(
    blob_name: str,
    dest_path: str | Path,
    connection_string: Optional[str] = None,
    container_name: Optional[str] = None,
    blob_service_client: Any = None,
) -> bool:
    """Downloads a proof image from Azure Blob Storage atomically into `dest_path`."""
    if not blob_name:
        return False
    target = Path(dest_path)
    tmp_path = target.with_name(f"{target.name}.tmp.{uuid.uuid4().hex[:8]}")
    try:
        client = blob_service_client or get_blob_service_client(connection_string=connection_string)
        if client is None:
            return False

        target_container = container_name or getattr(config, "AZURE_PROOF_CONTAINER", "payment-proofs")
        container_client = client.get_container_client(target_container)
        blob_client = container_client.get_blob_client(blob_name)

        target.parent.mkdir(parents=True, exist_ok=True)
        stream = blob_client.download_blob()
        with open(tmp_path, "wb") as f:
            if hasattr(stream, "readinto"):
                stream.readinto(f)
            elif hasattr(stream, "readall"):
                f.write(stream.readall())
            else:
                f.write(bytes(stream))
            f.flush()
            os.fsync(f.fileno())
        tmp_path.replace(target)
        logger.info(f"Downloaded proof screenshot from Azure Blob '{target_container}/{blob_name}' to {target}.")
        return True
    except Exception as e:
        logger.warning(f"Failed to download proof '{blob_name}' from Azure Blob: {e}")
        return False
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def delete_proof_from_azure(
    blob_name: str,
    connection_string: Optional[str] = None,
    container_name: Optional[str] = None,
    blob_service_client: Any = None,
) -> bool:
    """Best-effort deletion of a superseded proof blob from Azure Blob Storage."""
    if not blob_name:
        return False
    try:
        client = blob_service_client or get_blob_service_client(connection_string=connection_string)
        if client is None:
            return False
        target_container = container_name or getattr(config, "AZURE_PROOF_CONTAINER", "payment-proofs")
        container_client = client.get_container_client(target_container)
        container_client.delete_blob(blob_name)
        logger.info(f"Deleted old proof blob '{target_container}/{blob_name}'.")
        return True
    except Exception as e:
        logger.debug(f"Notice deleting old proof blob '{blob_name}': {e}")
        return False


def sync_missing_proofs_to_azure(
    connection_string: Optional[str] = None,
    container_name: Optional[str] = None,
    blob_service_client: Any = None,
) -> dict[str, int]:
    """
    Finds active transactions with local proof files whose proof_blob_name is not yet
    recorded in Azure Blob Storage and uploads them. Safe and idempotent.
    """
    stats = {"checked": 0, "uploaded": 0, "failed": 0}
    try:
        client = blob_service_client or get_blob_service_client(connection_string=connection_string)
        if client is None:
            return stats

        from database.queries import get_transactions_with_local_proofs, update_transaction_proof_blob
        from services.proof_service import build_proof_paths, resolve_local_proof_path

        rows = get_transactions_with_local_proofs()
        for row in rows:
            stats["checked"] += 1
            if row.get("proof_blob_name"):
                continue
            local_file = resolve_local_proof_path(row, fetch_from_azure=False)
            if not local_file or not local_file.exists():
                continue
            ws_id = row.get("workspace_id") or ""
            if not ws_id:
                continue
            _, blob_name = build_proof_paths(
                workspace_id=ws_id,
                tx_id=int(row["id"]),
                tx_uid=row.get("uid") or "",
                ext=local_file.suffix or ".jpg",
            )
            res = upload_proof_to_azure(
                local_file,
                blob_name,
                connection_string=connection_string,
                container_name=container_name,
                blob_service_client=client,
            )
            if res.get("success"):
                update_transaction_proof_blob(int(row["id"]), ws_id, blob_name)
                stats["uploaded"] += 1
            elif not res.get("disabled"):
                stats["failed"] += 1
    except Exception as e:
        logger.error(f"Error syncing missing proofs to Azure Blob: {e}")
    return stats


def backup_database_to_azure(
    db_path: Optional[Path] = None,
    connection_string: Optional[str] = None,
    container_name: Optional[str] = None,
    retention_count: Optional[int] = None,
    timestamp: Optional[datetime] = None,
    blob_service_client: Any = None,
    sync_proofs: bool = True,
) -> dict[str, Any]:
    """
    Creates a safe hot SQLite snapshot, uploads it to Azure Blob Storage with timestamped
    naming (payment-YYYY-MM-DD-HHMM.db), prunes backups older than retention_count (default 14),
    and optionally syncs any local proof images not yet uploaded to Azure Blob.
    """
    client = None
    try:
        client = blob_service_client or get_blob_service_client(connection_string=connection_string)
    except Exception as client_err:
        logger.error(f"Failed to initialize Azure Blob client: {client_err}")
        return {
            "success": False,
            "disabled": False,
            "blob_name": "",
            "deleted_old_backups": [],
            "size_bytes": 0,
            "proofs_synced": 0,
            "error": str(client_err),
        }

    if client is None:
        logger.info("Azure DB backup skipped: AZURE_STORAGE_CONNECTION_STRING is not configured.")
        return {
            "success": False,
            "disabled": True,
            "blob_name": "",
            "deleted_old_backups": [],
            "size_bytes": 0,
            "proofs_synced": 0,
            "error": "Azure Storage not configured",
        }

    target_container = container_name or getattr(config, "AZURE_BACKUP_CONTAINER", "payment-backups")
    keep_count = (
        retention_count
        if retention_count is not None
        else getattr(config, "AZURE_BACKUP_RETENTION_COUNT", 14)
    )
    blob_name = build_backup_blob_name(now=timestamp)
    snapshot_path: Optional[Path] = None

    try:
        snapshot_path = create_safe_sqlite_snapshot(source_db_path=db_path)
        size_bytes = snapshot_path.stat().st_size

        container_client = ensure_private_container(client, target_container)
        blob_client = container_client.get_blob_client(blob_name)
        with open(snapshot_path, "rb") as f:
            blob_client.upload_blob(f, overwrite=True)

        deleted_old = enforce_backup_retention(container_client, retention_count=keep_count)

        # Record timestamp in settings table (best-effort)
        try:
            now_utc = utc_now_iso()
            with LEDGER_LOCK:
                with get_db_connection(db_path=db_path) as conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('last_azure_backup_at', ?, ?)",
                        (now_utc, now_utc),
                    )
                    conn.commit()
        except Exception as db_meta_err:
            logger.debug(f"Notice recording last_azure_backup_at: {db_meta_err}")

        proofs_synced = 0
        if sync_proofs:
            proof_stats = sync_missing_proofs_to_azure(
                connection_string=connection_string,
                blob_service_client=client,
            )
            proofs_synced = proof_stats.get("uploaded", 0)

        logger.info(
            f"Azure Blob database backup succeeded: {target_container}/{blob_name} "
            f"({size_bytes} bytes, pruned={len(deleted_old)}, proofs_synced={proofs_synced})."
        )
        return {
            "success": True,
            "disabled": False,
            "blob_name": blob_name,
            "deleted_old_backups": deleted_old,
            "size_bytes": size_bytes,
            "proofs_synced": proofs_synced,
            "error": "",
        }
    except Exception as e:
        logger.error(f"Azure Blob database backup failed: {e}", exc_info=True)
        return {
            "success": False,
            "disabled": False,
            "blob_name": blob_name,
            "deleted_old_backups": [],
            "size_bytes": 0,
            "proofs_synced": 0,
            "error": str(e),
        }
    finally:
        if snapshot_path and snapshot_path.exists():
            try:
                snapshot_path.unlink()
            except OSError as cleanup_err:
                logger.debug(f"Could not clean up temporary snapshot {snapshot_path}: {cleanup_err}")


def list_azure_backups(
    connection_string: Optional[str] = None,
    container_name: Optional[str] = None,
    blob_service_client: Any = None,
) -> list[dict[str, Any]]:
    """Lists available database backup blobs sorted newest first."""
    client = blob_service_client or get_blob_service_client(connection_string=connection_string)
    if client is None:
        return []

    target_container = container_name or getattr(config, "AZURE_BACKUP_CONTAINER", "payment-backups")
    container_client = client.get_container_client(target_container)
    blobs = list(container_client.list_blobs(name_starts_with="payment-"))
    results = []
    for b in blobs:
        b_name = getattr(b, "name", None)
        if b_name is None and isinstance(b, dict):
            b_name = b.get("name", "")
        if not b_name or not _is_db_backup_blob(str(b_name)):
            continue
        last_mod = getattr(b, "last_modified", None)
        if last_mod is None and isinstance(b, dict):
            last_mod = b.get("last_modified")
        size = getattr(b, "size", None)
        if size is None and isinstance(b, dict):
            size = b.get("size")
        results.append(
            {
                "name": str(b_name),
                "last_modified": last_mod,
                "size": size,
                "_raw": b,
            }
        )
    results.sort(key=lambda r: _backup_sort_key(r["_raw"]), reverse=True)
    for r in results:
        r.pop("_raw", None)
    return results


def restore_database_from_azure(
    blob_name: Optional[str] = None,
    target_db_path: Optional[Path] = None,
    connection_string: Optional[str] = None,
    container_name: Optional[str] = None,
    force: bool = False,
    blob_service_client: Any = None,
) -> dict[str, Any]:
    """
    Downloads a database backup from Azure Blob Storage, verifies SQLite integrity,
    backs up any existing database file, and restores safely to `target_db_path`.
    """
    client = blob_service_client or get_blob_service_client(connection_string=connection_string)
    if client is None:
        return {"success": False, "error": "Azure Storage not configured"}

    target_container = container_name or getattr(config, "AZURE_BACKUP_CONTAINER", "payment-backups")
    dest_db = Path(target_db_path or getattr(config, "DB_PATH")).resolve()

    if not blob_name:
        available = list_azure_backups(
            connection_string=connection_string,
            container_name=target_container,
            blob_service_client=client,
        )
        if not available:
            return {"success": False, "error": f"No database backups found in container '{target_container}'."}
        blob_name = available[0]["name"]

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
                        "Re-run with --force (or force=True) to overwrite (a .pre-restore copy will be saved)."
                    ),
                }
        except Exception:
            if not force:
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
    tmp_dl = dest_db.with_name(f"{dest_db.name}.restore_tmp.{uuid.uuid4().hex[:8]}")

    try:
        container_client = client.get_container_client(target_container)
        blob_client = container_client.get_blob_client(blob_name)
        stream = blob_client.download_blob()
        with open(tmp_dl, "wb") as f:
            if hasattr(stream, "readinto"):
                stream.readinto(f)
            elif hasattr(stream, "readall"):
                f.write(stream.readall())
            else:
                f.write(bytes(stream))
            f.flush()
            os.fsync(f.fileno())

        # Verify SQLite file integrity before replacing destination DB
        check_conn = sqlite3.connect(str(tmp_dl), timeout=10.0)
        try:
            check_row = check_conn.execute("PRAGMA integrity_check;").fetchone()
            if not check_row or str(check_row[0]).lower() != "ok":
                return {"success": False, "error": f"Downloaded backup failed integrity check: {check_row}"}
        finally:
            check_conn.close()

        pre_restore_path = None
        if dest_db.exists():
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
            pre_restore_path = dest_db.with_name(f"{dest_db.name}.pre-restore-{stamp}")
            import shutil

            shutil.copy2(dest_db, pre_restore_path)

        # Remove stale WAL/SHM companions before replacing SQLite DB
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(dest_db) + suffix)
            if sidecar.exists():
                sidecar.unlink()

        tmp_dl.replace(dest_db)
        logger.info(f"Restored SQLite database from '{target_container}/{blob_name}' to {dest_db}.")
        return {
            "success": True,
            "blob_name": blob_name,
            "restored_path": str(dest_db),
            "pre_restore_backup": str(pre_restore_path) if pre_restore_path else "",
        }
    except Exception as e:
        logger.error(f"Failed to restore database from Azure Blob '{blob_name}': {e}", exc_info=True)
        return {"success": False, "error": str(e)}
    finally:
        if tmp_dl.exists():
            try:
                tmp_dl.unlink()
            except OSError:
                pass


def restore_proofs_from_azure(
    target_proof_dir: Optional[Path] = None,
    connection_string: Optional[str] = None,
    container_name: Optional[str] = None,
    blob_service_client: Any = None,
) -> dict[str, Any]:
    """
    Downloads all proof images from Azure Blob Storage into `target_proof_dir` (default config.PROOF_DIR),
    preserving workspace subfolders and guarding against path traversal.
    """
    client = blob_service_client or get_blob_service_client(connection_string=connection_string)
    if client is None:
        return {"success": False, "downloaded": 0, "skipped": 0, "error": "Azure Storage not configured"}

    dest_root = Path(target_proof_dir or getattr(config, "PROOF_DIR")).resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    target_container = container_name or getattr(config, "AZURE_PROOF_CONTAINER", "payment-proofs")

    downloaded = 0
    skipped = 0
    try:
        container_client = client.get_container_client(target_container)
        blobs = list(container_client.list_blobs())
        for b in blobs:
            b_name = getattr(b, "name", None)
            if b_name is None and isinstance(b, dict):
                b_name = b.get("name", "")
            b_name = str(b_name or "").lstrip("/\\")
            if not b_name or ".." in Path(b_name).parts:
                skipped += 1
                continue

            dest_file = (dest_root / b_name).resolve()
            if dest_root not in dest_file.parents:
                logger.warning(f"Skipping unsafe proof blob path: {b_name}")
                skipped += 1
                continue

            ok = download_proof_from_azure(
                blob_name=b_name,
                dest_path=dest_file,
                connection_string=connection_string,
                container_name=target_container,
                blob_service_client=client,
            )
            if ok:
                downloaded += 1
            else:
                skipped += 1

        logger.info(f"Proof restore completed: downloaded={downloaded}, skipped={skipped}.")
        return {"success": True, "downloaded": downloaded, "skipped": skipped, "error": ""}
    except Exception as e:
        logger.error(f"Failed to restore proof images from Azure Blob: {e}", exc_info=True)
        return {"success": False, "downloaded": downloaded, "skipped": skipped, "error": str(e)}
