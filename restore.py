#!/usr/bin/env python3
"""
Cloud Disaster Recovery & Restore CLI for Payment Tracker.

Primary backend: Google Drive (`PaymentTrackerBackup/database/` & `PaymentTrackerBackup/proofs/`).
Optional backend: Azure Blob Storage (`--azure` or when only Azure is configured).

Verifies downloaded SQLite files with `PRAGMA integrity_check` and refuses to overwrite
an active local database unless `--force` is explicitly provided.

Usage:
    python restore.py --list
    python restore.py --drive --list
    python restore.py
    python restore.py --blob payment-2026-12-16-0200.db --force
"""

import argparse
import sys

import config
from services.azure_backup_service import (
    is_azure_configured,
    list_azure_backups,
    restore_database_from_azure,
    restore_proofs_from_azure,
)
from services.gdrive_service import (
    is_gdrive_available,
    list_drive_backups,
    restore_database_from_drive,
    restore_proofs_from_drive,
)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="List backups and restore SQLite database & payment proof screenshots from Google Drive (or Azure)."
    )
    backend_group = parser.add_mutually_exclusive_group()
    backend_group.add_argument(
        "--drive",
        action="store_true",
        help="Restore from Google Drive (default when configured).",
    )
    backend_group.add_argument(
        "--azure",
        action="store_true",
        help="Restore from Azure Blob Storage instead of Google Drive.",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="List available SQLite database backups in cloud storage and exit.",
    )
    parser.add_argument(
        "--blob",
        "--file",
        dest="backup_target",
        default=None,
        help="Specific database backup filename (e.g. payment-2026-12-16-0200.db) or Drive file ID (defaults to latest).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing non-empty local database (saves a .pre-restore copy first).",
    )
    parser.add_argument(
        "--db-only",
        action="store_true",
        help="Restore only the SQLite database and skip downloading proof images.",
    )
    parser.add_argument(
        "--workspace",
        default=None,
        help="Only restore proof images belonging to this workspace folder slug (Google Drive mode).",
    )
    args = parser.parse_args(argv)

    use_azure = False
    if args.azure:
        use_azure = True
    elif args.drive:
        use_azure = False
    else:
        use_azure = (not is_gdrive_available()) and is_azure_configured()

    if use_azure:
        if not is_azure_configured():
            print(
                "[ERROR] AZURE_STORAGE_CONNECTION_STRING is not configured. "
                "Set it in .env or configure Google Drive."
            )
            return 1

        if args.list:
            backups = list_azure_backups()
            if not backups:
                print(f"No backups found in container '{config.AZURE_BACKUP_CONTAINER}'.")
                return 0
            print(f"Available backups in '{config.AZURE_BACKUP_CONTAINER}' (newest first):")
            for b in backups:
                print(f"  - {b['name']} (size={b.get('size', '?')}, modified={b.get('last_modified', '?')})")
            return 0

        print(f"[*] Restoring SQLite database from Azure Blob to: {config.DB_PATH}")
        db_res = restore_database_from_azure(blob_name=args.backup_target, force=args.force)
        if not db_res.get("success"):
            print(f"[FAILED] Database restore failed: {db_res.get('error')}")
            return 1

        print(f"[OK] Database restored from '{db_res['blob_name']}' -> {db_res['restored_path']}")
        if db_res.get("pre_restore_backup"):
            print(f"     Previous DB saved at: {db_res['pre_restore_backup']}")

        if not args.db_only:
            print(f"[*] Restoring proof screenshots to: {config.PROOF_DIR}")
            proof_res = restore_proofs_from_azure()
            if proof_res.get("success"):
                print(
                    f"[OK] Proof images restored: {proof_res.get('downloaded', 0)} downloaded, "
                    f"{proof_res.get('skipped', 0)} skipped."
                )
            else:
                print(f"[WARN] Proof restore had issues: {proof_res.get('error')}")

        print("\nRestore complete. Start or restart the bot service to use the restored data.")
        return 0

    if not is_gdrive_available():
        print(
            "[ERROR] Google Drive credentials are not configured (and AZURE_STORAGE_CONNECTION_STRING is unset). "
            "Set GDRIVE_CLIENT_ID, GDRIVE_CLIENT_SECRET, and GDRIVE_REFRESH_TOKEN in .env on the VM first."
        )
        return 1

    if args.list:
        backups = list_drive_backups()
        root_name = getattr(config, "GDRIVE_BACKUP_ROOT_FOLDER", "PaymentTrackerBackup")
        if not backups:
            print(f"No database backups found in Google Drive folder '{root_name}/database'.")
            return 0
        print(f"Available backups in Google Drive '{root_name}/database' (newest first):")
        for b in backups:
            print(f"  - {b['name']} (id={b.get('id', '?')}, size={b.get('size', '?')}, created={b.get('created_time', '?')})")
        return 0

    print(f"[*] Restoring SQLite database from Google Drive to: {config.DB_PATH}")
    db_res = restore_database_from_drive(backup_name_or_id=args.backup_target, force=args.force)
    if not db_res.get("success"):
        print(f"[FAILED] Database restore failed: {db_res.get('error')}")
        return 1

    print(f"[OK] Database restored from '{db_res['file_name']}' -> {db_res['restored_path']}")
    if db_res.get("pre_restore_backup"):
        print(f"     Previous DB saved at: {db_res['pre_restore_backup']}")

    if not args.db_only:
        print(f"[*] Restoring proof screenshots from Google Drive to: {config.PROOF_DIR}")
        proof_res = restore_proofs_from_drive(workspace_slug=args.workspace)
        if proof_res.get("success"):
            print(
                f"[OK] Proof images restored: {proof_res.get('downloaded', 0)} downloaded, "
                f"{proof_res.get('skipped', 0)} skipped."
            )
        else:
            print(f"[WARN] Proof restore had issues: {proof_res.get('error')}")

    print("\nRestore complete. Start or restart the bot service to use the restored data.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
