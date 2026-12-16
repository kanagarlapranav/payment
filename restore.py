#!/usr/bin/env python3
"""
Azure Blob Storage Disaster Recovery & Restore CLI for Payment Tracker.

Downloads a verified SQLite database backup and proof images from Azure Blob Storage
to restore the bot safely on a new VM.

Usage:
    python restore.py --list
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


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Restore SQLite database and payment proof screenshots from Azure Blob Storage."
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="List available SQLite database backups in Azure Blob Storage and exit.",
    )
    parser.add_argument(
        "--blob",
        default=None,
        help="Specific database backup blob name to restore (defaults to latest).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing non-empty local database (creates a .pre-restore copy first).",
    )
    parser.add_argument(
        "--db-only",
        action="store_true",
        help="Restore only the SQLite database and skip downloading proof images.",
    )
    args = parser.parse_args(argv)

    if not is_azure_configured():
        print(
            "[ERROR] AZURE_STORAGE_CONNECTION_STRING is not configured. "
            "Set it in .env on the VM first."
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

    print(f"[*] Restoring SQLite database to: {config.DB_PATH}")
    db_res = restore_database_from_azure(blob_name=args.blob, force=args.force)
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


if __name__ == "__main__":
    sys.exit(main())
