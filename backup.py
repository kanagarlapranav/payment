#!/usr/bin/env python3
"""
Manual Azure Blob Storage Backup CLI for Payment Tracker.

Creates a safe hot SQLite snapshot using SQLite Online Backup API (without stopping the bot),
uploads it to Azure Blob Storage (e.g., payment-2026-12-16-0200.db), enforces 14-backup retention,
and syncs any local proof screenshots not yet backed up to Azure Blob Storage.

Usage:
    python backup.py
"""

import argparse
import sys

from services.azure_backup_service import backup_database_to_azure, is_azure_configured


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Run an immediate SQLite database & proof backup to Azure Blob Storage."
    )
    parser.add_argument(
        "--skip-proofs",
        action="store_true",
        help="Only back up the SQLite database; skip syncing missing local proof images.",
    )
    args = parser.parse_args(argv)

    if not is_azure_configured():
        print(
            "[DISABLED] AZURE_STORAGE_CONNECTION_STRING is not configured (or is still a placeholder). "
            "Set AZURE_STORAGE_CONNECTION_STRING in .env before running Azure backups."
        )
        return 1

    res = backup_database_to_azure(sync_proofs=not args.skip_proofs)
    if res.get("success"):
        print(
            f"[OK] Uploaded database backup '{res['blob_name']}' "
            f"({res.get('size_bytes', 0)} bytes). "
            f"Pruned old backups: {len(res.get('deleted_old_backups', []))}. "
            f"Proofs synced: {res.get('proofs_synced', 0)}."
        )
        return 0

    print(f"[FAILED] Backup failed: {res.get('error') or 'Unknown error'}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
