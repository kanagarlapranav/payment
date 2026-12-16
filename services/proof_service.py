"""
Payment Screenshot Proof Storage & Delivery Service.

Manages:
1. Safe workspace-isolated local storage of payment screenshots in PROOF_DIR.
2. Staging pending proof screenshots before confirmation or replacement.
3. Finalizing proof links on confirmed/attached transactions and uploading to Azure Blob Storage.
4. Resolving and sending proof images back in Telegram (with automatic Azure Blob fallback).
"""

from __future__ import annotations

import re
import shutil
import uuid
from pathlib import Path
from typing import Any, Optional

import config
from config import logger
from database.queries import (
    attach_proof_to_transaction,
    get_transaction_by_id,
    has_transaction_proof,
    update_transaction_proof_blob,
)
from utils.currency import format_currency

ALLOWED_PROOF_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
_SAFE_SLUG_RE = re.compile(r"[^a-zA-Z0-9_-]")


def safe_workspace_slug(workspace_id: str) -> str:
    """Normalizes a workspace_id into a safe single directory component."""
    raw = str(workspace_id or "default").strip()
    slug = _SAFE_SLUG_RE.sub("_", raw)
    return slug or "default"


def normalize_image_ext(ext: str | None) -> str:
    cleaned = (ext or ".jpg").strip().lower()
    if cleaned and not cleaned.startswith("."):
        cleaned = f".{cleaned}"
    return cleaned if cleaned in ALLOWED_PROOF_EXTENSIONS else ".jpg"


def get_proof_root() -> Path:
    root = Path(getattr(config, "PROOF_DIR")).resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def build_proof_paths(workspace_id: str, tx_id: int, tx_uid: str = "", ext: str = ".jpg") -> tuple[Path, str]:
    """
    Computes the workspace-isolated local file path and Azure Blob object name for a transaction's proof.
    Returns (local_path, blob_name).
    """
    proof_root = get_proof_root()
    ws_slug = safe_workspace_slug(workspace_id)
    ws_dir = (proof_root / ws_slug).resolve()
    if proof_root not in ws_dir.parents and ws_dir != proof_root:
        raise ValueError(f"Unsafe workspace directory resolution for '{workspace_id}'")
    ws_dir.mkdir(parents=True, exist_ok=True)

    clean_ext = normalize_image_ext(ext)
    uid_part = re.sub(r"[^a-zA-Z0-9]", "", str(tx_uid or ""))[:8] or uuid.uuid4().hex[:8]
    filename = f"tx_{int(tx_id)}_{uid_part}{clean_ext}"
    local_path = (ws_dir / filename).resolve()
    if ws_dir not in local_path.parents:
        raise ValueError("Unsafe proof filename resolution")
    blob_name = f"{ws_slug}/{filename}"
    return local_path, blob_name


def stage_pending_proof(src_path: str | Path, token: str, ext: str = ".jpg") -> Optional[Path]:
    """
    Safely copies a temporary OCR/upload image into PROOF_DIR/_pending/ so it survives
    IMAGE_DIR cleanup while awaiting user confirmation or payment selection.
    Returns the staged Path, or None if src_path does not exist.
    """
    src = Path(src_path)
    if not src.exists() or not src.is_file():
        return None

    proof_root = get_proof_root()
    pending_dir = (proof_root / "_pending").resolve()
    pending_dir.mkdir(parents=True, exist_ok=True)

    clean_token = re.sub(r"[^a-zA-Z0-9_-]", "", str(token)) or uuid.uuid4().hex
    clean_ext = normalize_image_ext(ext or src.suffix)
    dest = (pending_dir / f"pending_{clean_token}{clean_ext}").resolve()
    if pending_dir not in dest.parents:
        raise ValueError("Unsafe pending proof path")

    tmp = dest.with_name(f"{dest.name}.tmp.{uuid.uuid4().hex[:6]}")
    try:
        shutil.copy2(src, tmp)
        tmp.replace(dest)
        return dest
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def cleanup_staged_file(file_path: str | Path | None) -> None:
    """Deletes a staged temporary proof file if it resides under PROOF_DIR/_pending."""
    if not file_path:
        return
    try:
        p = Path(file_path).resolve()
        pending_dir = (get_proof_root() / "_pending").resolve()
        if pending_dir in p.parents and p.exists() and p.is_file():
            p.unlink()
    except Exception as e:
        logger.debug(f"Notice cleaning up staged proof file: {e}")


def _remove_old_proof_if_different(old_path_str: str | None, new_path: Path) -> None:
    if not old_path_str:
        return
    try:
        old_p = Path(old_path_str).resolve()
        proof_root = get_proof_root()
        if proof_root in old_p.parents and old_p != new_path.resolve() and old_p.exists() and old_p.is_file():
            old_p.unlink()
    except Exception as e:
        logger.debug(f"Notice removing superseded local proof {old_path_str}: {e}")


def finalize_proof_for_transaction(
    tx_id: int,
    workspace_id: str,
    src_path: str | Path | None = None,
    file_id: str = "",
    ext: str = ".jpg",
    blob_service_client: Any = None,
    drive_service: Any = None,
) -> dict[str, Any]:
    """
    Saves/attaches a screenshot proof to an existing transaction in `workspace_id`,
    replaces any previous local proof link safely, and performs best-effort upload to
    Google Drive (`PaymentTrackerBackup/proofs/<ws_slug>/`) and optional Azure Blob Storage.
    Never fails the transaction if cloud upload fails or is unconfigured.
    """
    tx = get_transaction_by_id(int(tx_id), workspace_id=workspace_id)
    if not tx:
        return {"success": False, "error": "Transaction not found in this workspace."}

    old_proof_path = tx.get("proof_image_path") or ""
    old_blob_name = tx.get("proof_blob_name") or ""
    tx_uid = tx.get("uid") or ""

    local_path_str = ""
    target_blob_name = ""

    if src_path:
        src = Path(src_path)
        if src.exists() and src.is_file():
            resolved_ext = normalize_image_ext(ext or src.suffix)
            dest_path, target_blob_name = build_proof_paths(
                workspace_id=workspace_id,
                tx_id=int(tx_id),
                tx_uid=tx_uid,
                ext=resolved_ext,
            )
            if src.resolve() != dest_path.resolve():
                tmp_dest = dest_path.with_name(f"{dest_path.name}.tmp.{uuid.uuid4().hex[:6]}")
                try:
                    shutil.copy2(src, tmp_dest)
                    tmp_dest.replace(dest_path)
                finally:
                    if tmp_dest.exists():
                        try:
                            tmp_dest.unlink()
                        except OSError:
                            pass
                cleanup_staged_file(src)
            local_path_str = str(dest_path)
            _remove_old_proof_if_different(old_proof_path, dest_path)

    effective_file_id = str(file_id or "")
    if not local_path_str and not effective_file_id:
        return {"success": False, "error": "No proof image file or Telegram file_id available."}

    ok = attach_proof_to_transaction(
        tx_id=int(tx_id),
        workspace_id=workspace_id,
        proof_image_path=local_path_str,
        proof_file_id=effective_file_id,
        proof_blob_name="",
    )
    if not ok:
        return {"success": False, "error": "Failed to update transaction proof record."}

    gdrive_uploaded = False
    azure_uploaded = False
    azure_disabled = True
    uploaded_blob_name = ""

    if local_path_str and target_blob_name:
        ws_slug = safe_workspace_slug(workspace_id)
        remote_fname = Path(local_path_str).name

        # 1. Primary cloud backup: Google Drive (never deletes historical Drive proof evidence)
        from services.gdrive_service import is_gdrive_available, upload_proof_to_drive

        if drive_service is not None or is_gdrive_available():
            gd_res = upload_proof_to_drive(
                local_path=local_path_str,
                ws_slug=ws_slug,
                filename=remote_fname,
                drive_service=drive_service,
            )
            gdrive_uploaded = bool(gd_res.get("success"))
            if gdrive_uploaded:
                uploaded_blob_name = target_blob_name
                update_transaction_proof_blob(int(tx_id), workspace_id, target_blob_name)

        # 2. Optional secondary Azure Blob Storage (short-circuits cleanly when unconfigured)
        from services.azure_backup_service import delete_proof_from_azure, upload_proof_to_azure

        upload_res = upload_proof_to_azure(
            local_path=local_path_str,
            blob_name=target_blob_name,
            blob_service_client=blob_service_client,
        )
        azure_uploaded = bool(upload_res.get("success"))
        azure_disabled = bool(upload_res.get("disabled"))
        if azure_uploaded:
            uploaded_blob_name = target_blob_name
            update_transaction_proof_blob(int(tx_id), workspace_id, target_blob_name)
            if old_blob_name and old_blob_name != target_blob_name:
                delete_proof_from_azure(old_blob_name, blob_service_client=blob_service_client)

    return {
        "success": True,
        "local_path": local_path_str,
        "file_id": effective_file_id,
        "blob_name": uploaded_blob_name,
        "gdrive_uploaded": gdrive_uploaded,
        "azure_uploaded": azure_uploaded,
        "azure_disabled": azure_disabled,
        "cloud_uploaded": bool(gdrive_uploaded or azure_uploaded),
        "replaced": bool(old_proof_path or old_blob_name),
        "error": "",
    }


def resolve_local_proof_path(
    tx: dict,
    fetch_from_azure: bool = True,
    blob_service_client: Any = None,
    drive_service: Any = None,
) -> Optional[Path]:
    """
    Resolves the local filesystem path for a transaction's proof screenshot.
    Always checks local PROOF_DIR first; guards against path traversal, handles migrated VM paths,
    and optionally downloads missing proof files from Google Drive or Azure Blob Storage.
    """
    if not tx:
        return None
    proof_root = get_proof_root()
    ws_id = str(tx.get("workspace_id") or "")
    ws_slug = safe_workspace_slug(ws_id) if ws_id else ""

    candidates: list[Path] = []
    raw_path = tx.get("proof_image_path") or ""
    blob_name = tx.get("proof_blob_name") or ""

    if raw_path:
        p = Path(raw_path)
        try:
            resolved_p = p.resolve()
            if proof_root in resolved_p.parents:
                candidates.append(resolved_p)
        except Exception:
            pass
        # Fallback if the database moved from another VM/path (match by workspace + filename)
        if ws_slug:
            candidates.append((proof_root / ws_slug / p.name).resolve())
        candidates.append((proof_root / p.name).resolve())

    if blob_name:
        clean_blob = str(blob_name).lstrip("/\\")
        if ".." not in Path(clean_blob).parts:
            blob_local = (proof_root / clean_blob).resolve()
            if proof_root in blob_local.parents:
                candidates.append(blob_local)

    for cand in candidates:
        try:
            if proof_root in cand.parents and cand.exists() and cand.is_file():
                return cand
        except Exception:
            continue

    # On-demand restore from Google Drive (primary) or Azure Blob (optional) if local file is missing
    cloud_rel_path = ""
    if blob_name:
        cloud_rel_path = str(blob_name).lstrip("/\\")
    elif raw_path and ws_slug:
        cloud_rel_path = f"{ws_slug}/{Path(raw_path).name}"

    if fetch_from_azure and cloud_rel_path and ".." not in Path(cloud_rel_path).parts:
        dest = (proof_root / cloud_rel_path).resolve()
        if proof_root in dest.parents:
            from services.gdrive_service import download_proof_from_drive, is_gdrive_available

            if drive_service is not None or is_gdrive_available():
                rel_parts = Path(cloud_rel_path).parts
                dl_slug = rel_parts[0] if len(rel_parts) >= 2 else (ws_slug or "default")
                dl_name = rel_parts[-1]
                if download_proof_from_drive(ws_slug=dl_slug, filename=dl_name, dest_path=dest, drive_service=drive_service):
                    return dest

            if blob_name:
                from services.azure_backup_service import download_proof_from_azure

                if download_proof_from_azure(blob_name=blob_name, dest_path=dest, blob_service_client=blob_service_client):
                    return dest

    return None


def format_proof_caption(tx: dict) -> str:
    """Formats an HTML-safe caption for a returned proof screenshot."""
    import html

    tx_id = tx.get("id", "?")
    ttype = tx.get("transaction_type", "SENT")
    arrow = "←" if ttype == "RECEIVED" else ("⇄" if ttype == "TRANSFER" else "→")
    amt = format_currency(tx.get("amount", 0))
    person = html.escape(str(tx.get("person_name") or "Unknown"))
    date_val = html.escape(str(tx.get("transaction_date") or "N/A"))
    ref_val = tx.get("reference_number")
    ref_line = f"\n🔢 <b>Ref:</b> <code>{html.escape(str(ref_val))}</code>" if ref_val else ""
    return (
        f"🧾 <b>Payment Proof #{tx_id}</b>\n"
        f"💸 <b>{html.escape(amt)}</b> {arrow} <b>{person}</b>\n"
        f"📅 {date_val}{ref_line}"
    )


async def send_transaction_proof(
    bot: Any,
    chat_id: int | str,
    tx: dict,
    caption: str = "",
    reply_markup: Any = None,
    parse_mode: str = "HTML",
    blob_service_client: Any = None,
    drive_service: Any = None,
) -> bool:
    """
    Sends the proof screenshot image for `tx` to `chat_id`.
    Prefers verified local file (with Google Drive / Azure fallback download), then Telegram `proof_file_id`.
    """
    if not bot or not chat_id or not tx or not has_transaction_proof(tx):
        return False

    final_caption = caption or format_proof_caption(tx)
    if len(final_caption) > 1024:
        final_caption = final_caption[:1020] + "..."

    local_path = resolve_local_proof_path(
        tx,
        fetch_from_azure=True,
        blob_service_client=blob_service_client,
        drive_service=drive_service,
    )
    if local_path and local_path.exists():
        try:
            with open(local_path, "rb") as photo_file:
                await bot.send_photo(
                    chat_id=chat_id,
                    photo=photo_file,
                    caption=final_caption,
                    reply_markup=reply_markup,
                    parse_mode=parse_mode,
                )
            return True
        except Exception as photo_err:
            logger.warning(f"send_photo with local file failed for tx #{tx.get('id')}: {photo_err}. Trying send_document...")
            try:
                with open(local_path, "rb") as doc_file:
                    await bot.send_document(
                        chat_id=chat_id,
                        document=doc_file,
                        filename=local_path.name,
                        caption=final_caption,
                        reply_markup=reply_markup,
                        parse_mode=parse_mode,
                    )
                return True
            except Exception as doc_err:
                logger.warning(f"send_document fallback failed for tx #{tx.get('id')}: {doc_err}")

    file_id = tx.get("proof_file_id") or ""
    if file_id:
        try:
            await bot.send_photo(
                chat_id=chat_id,
                photo=file_id,
                caption=final_caption,
                reply_markup=reply_markup,
                parse_mode=parse_mode,
            )
            return True
        except Exception as fid_err:
            logger.warning(f"send_photo with proof_file_id failed for tx #{tx.get('id')}: {fid_err}")

    return False
