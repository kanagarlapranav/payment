#!/usr/bin/env python3
"""
Manual Cloud Backup CLI for Payment Tracker.

Creates a safe hot SQLite snapshot (`payment-YYYY-MM-DD-HHMM.db`) using SQLite's
Online Backup API (`PRAGMA quick_check`) without stopping the bot, uploads it to
Google Drive (`PaymentTrackerBackup/database/`), syncs workspace proof images to
`PaymentTrackerBackup/proofs/`, and enforces 14-backup database retention.

Optional Azure Blob Storage fallback/mode remains supported when explicitly configured
or requested with `--azure`.

Usage:
    python backup.py --drive
    python backup.py
"""

import argparse
import sys

from services.azure_backup_service import backup_database_to_azure, is_azure_configured
from services.gdrive_service import backup_database_to_drive, is_gdrive_available


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Run an immediate SQLite database & proof backup to Google Drive (or optional Azure Blob)."
    )
    backend_group = parser.add_mutually_exclusive_group()
    backend_group.add_argument(
        "--drive",
        action="store_true",
        help="Back up to Google Drive (default when configured).",
    )
    backend_group.add_argument(
        "--azure",
        action="store_true",
        help="Back up to Azure Blob Storage instead of Google Drive.",
    )
    parser.add_argument(
        "--skip-proofs",
        action="store_true",
        help="Only back up the SQLite database; skip syncing local proof images.",
    )
    args = parser.parse_args(argv)

    use_azure = False
    if args.azure:
        use_azure = True
    elif args.drive:
        use_azure = False
    else:
        # Primary method: Google Drive; fall back to Azure only if Drive is unconfigured and Azure is set
        use_azure = (not is_gdrive_available()) and is_azure_configured()

    if use_azure:
        if not is_azure_configured():
            print(
                "[DISABLED] AZURE_STORAGE_CONNECTION_STRING is not configured (or is still a placeholder). "
                "Set AZURE_STORAGE_CONNECTION_STRING in .env or use --drive for Google Drive backups."
            )
            return 1

        res = backup_database_to_azure(sync_proofs=not args.skip_proofs)
        if res.get("success"):
            print(
                f"[OK] Uploaded database backup '{res['blob_name']}' to Azure Blob Storage "
                f"({res.get('size_bytes', 0)} bytes). "
                f"Pruned old backups: {len(res.get('deleted_old_backups', []))}. "
                f"Proofs synced: {res.get('proofs_synced', 0)}."
            )
            return 0

        print(f"[FAILED] Azure backup failed: {res.get('error') or 'Unknown error'}")
        return 1

    if not is_gdrive_available():
        print(
            "[DISABLED] Google Drive credentials are not configured (and AZURE_STORAGE_CONNECTION_STRING is unset). "
            "Set GDRIVE_CLIENT_ID, GDRIVE_CLIENT_SECRET, and GDRIVE_REFRESH_TOKEN in .env first."
        )
        return 1

    res = backup_database_to_drive(sync_proofs=not args.skip_proofs)
    if res.get("success"):
        print(
            f"[OK] Uploaded database backup '{res['file_name']}' to Google Drive "
            f"(ID: {res.get('file_id')}, {res.get('size_bytes', 0)} bytes). "
            f"Pruned old backups: {len(res.get('deleted_old_backups', []))}. "
            f"Proofs synced: {res.get('proofs_synced', 0)}."
        )
        return 0

    print(f"[FAILED] Google Drive backup failed: {res.get('error') or 'Unknown error'}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
